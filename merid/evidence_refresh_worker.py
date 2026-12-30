"""Standalone live-entry-evidence refresh worker.

The trading process owns market-data ingestion, model evaluation, and order
routing on one Python GIL.  Evidence extraction/aggregation is deliberately
moved here: this process performs the audit-DB extraction, companion-store
maintenance, streaming-calibration fold, and atomic evidence-artifact rebuild,
while the trading process only reads the resulting files.

The module is import-safe; no ledger connection or refresh starts until
``main()`` is called.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from merid.utils.process_lock import ProcessLock, ProcessLockError

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_LOCK_PATH = _REPO_ROOT / "data" / "evidence_refresh_worker.lock"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def backoff_interval_s(
    refresh_s: float,
    fail_streak: int,
    max_backoff_s: float,
) -> float:
    """Start-to-start retry interval matching the in-process exporter."""
    refresh_s = max(1.0, float(refresh_s))
    if fail_streak <= 0:
        return refresh_s
    return min(
        refresh_s * (2 ** int(fail_streak)),
        max(refresh_s, float(max_backoff_s)),
    )


def configured_io_priority() -> str:
    return os.environ.get(
        "MERID_EVIDENCE_WORKER_IO_PRIORITY", "normal"
    ).strip().lower() or "normal"


def lower_process_priority() -> bool:
    """Lower CPU priority; IO stays normal unless explicitly configured low."""
    lowered = False
    try:
        import psutil

        proc = psutil.Process()
        try:
            if sys.platform.startswith("win"):
                proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            else:
                proc.nice(10)
            lowered = True
        except Exception:
            pass
        io_priority = configured_io_priority()
        if io_priority in ("low", "idle"):
            try:
                if sys.platform.startswith("win") and hasattr(psutil, "IOPRIO_LOW"):
                    proc.ionice(psutil.IOPRIO_LOW)
                    lowered = True
                elif hasattr(psutil, "IOPRIO_CLASS_IDLE"):
                    proc.ionice(psutil.IOPRIO_CLASS_IDLE)
                    lowered = True
            except Exception:
                pass
    except Exception:
        pass
    return lowered



def server_startup_completed(timeout_s: float = 2.0) -> Optional[bool]:
    """Best-effort server readiness probe for refresh-time coordination.

    The worker starts beside uvicorn, not after it.  Running a multi-minute
    extraction during boot/WAL recovery would recreate the spindle contention
    this process isolation is meant to reduce, so cycles wait until the
    trading server reports startup completion.  None means the server is
    unreachable or the response could not be interpreted.
    """
    try:
        import json
        import urllib.error
        import urllib.request

        host = os.environ.get("MERID_SERVER_HOST", "127.0.0.1")
        port = int(os.environ.get("MERID_HTTP_PORT", "8011"))
        url = f"http://{host}:{port}/api/v1/startup"
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8"))
            except Exception:
                return None
        except Exception:
            return None
        return bool(data.get("startup_completed"))
    except Exception:
        return None


def server_audit_writer_health(timeout_s: float = 1.0) -> Optional[Dict[str, Any]]:
    """Best-effort read of the trading server's audit-writer health."""
    try:
        import json
        import urllib.request

        host = os.environ.get("MERID_SERVER_HOST", "127.0.0.1")
        port = int(os.environ.get("MERID_HTTP_PORT", "8011"))
        url = f"http://{host}:{port}/api/v1/audit-writer-health"
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:
            writer = json.loads(resp.read().decode("utf-8"))
        return writer if isinstance(writer, dict) else None
    except Exception:
        return None


def server_audit_queue_depth(timeout_s: float = 1.0) -> Optional[int]:
    """Best-effort read of the trading server's audit-writer backlog.

    Externalizing the refresh removes direct access to the in-process write
    queue.  The queue-depth defer remains necessary because extraction still
    shares the same spindle/WAL with the audit writer even though it no longer
    shares the trading process GIL.  None means unavailable; after startup has
    completed the worker treats that as a transient congestion signal and
    defers rather than adding disk pressure blind.
    """
    writer = server_audit_writer_health(timeout_s)
    if writer is None:
        return None
    try:
        depth = writer.get("queue_depth")
        return int(depth) if depth is not None else None
    except Exception:
        return None


def make_server_backpressure_hook(
    heartbeat_state: Optional[Dict[str, Any]] = None,
) -> Any:
    """Return an IO hook that yields while the server audit writer is behind.

    SQLite store writes and large artifact reads do not become harmless merely
    because they run in another process: they still share the production
    spindle with the audit writer.  The worker therefore treats evidence
    maintenance as strictly lower priority than decision durability.  This
    hook is invoked at store batch/read boundaries and waits with hysteresis
    until the server's required-write backlog is safely below its lag budget.
    """
    pause_depth = int(_env_float(
        "MERID_EVIDENCE_WORKER_BACKPRESSURE_DEPTH", 200.0))
    pause_oldest_s = _env_float(
        "MERID_EVIDENCE_WORKER_BACKPRESSURE_OLDEST_S", 60.0)
    resume_depth = int(_env_float(
        "MERID_EVIDENCE_WORKER_BACKPRESSURE_RESUME_DEPTH", 100.0))
    resume_oldest_s = _env_float(
        "MERID_EVIDENCE_WORKER_BACKPRESSURE_RESUME_OLDEST_S", 30.0)
    poll_s = max(1.0, _env_float(
        "MERID_EVIDENCE_WORKER_BACKPRESSURE_POLL_S", 5.0))
    pressured = False
    next_probe_at = 0.0

    def _set_phase(phase: str) -> None:
        if heartbeat_state is not None:
            heartbeat_state["phase"] = phase

    def hook() -> None:
        nonlocal pressured, next_probe_at
        if not pressured and time.monotonic() < next_probe_at:
            return
        while True:
            writer = server_audit_writer_health()
            next_probe_at = time.monotonic() + poll_s
            if writer is None:
                # After startup the lightweight probe being unreachable is
                # treated as congestion: do not add blind spindle pressure
                # while the server may be restarting or event-loop starved.
                _set_phase("io_backpressure_probe_unavailable")
                time.sleep(poll_s)
                continue
            try:
                depth = int(writer.get("queue_depth") or 0)
            except Exception:
                depth = 0
            try:
                oldest = float(writer.get("oldest_required_age_s") or 0.0)
            except Exception:
                oldest = 0.0
            unhealthy = bool(writer.get("unhealthy"))
            if pressured:
                pressured = (
                    unhealthy or depth >= resume_depth or oldest >= resume_oldest_s
                )
            else:
                pressured = (
                    unhealthy or depth >= pause_depth or oldest >= pause_oldest_s
                )
            if not pressured:
                if heartbeat_state is not None and str(
                    heartbeat_state.get("phase", "")
                ).startswith("io_backpressure"):
                    _set_phase("refreshing")
                return
            _set_phase("io_backpressure")
            time.sleep(poll_s)

    return hook


def refresh_once(
    ledger: Any,
    window_hours: float,
    io_hook: Optional[Any] = None,
) -> Dict[str, float]:
    """Run one refresh and preserve the in-process outer failure contract.

    ``DecisionAuditLedger._refresh_live_entry_evidence`` internally catches
    query/write failures.  This wrapper covers unexpected aggregation/runtime
    escapes exactly like the trading process's former background thread did:
    increment the strike count and persist a failure sidecar so diagnostics do
    not confuse a dead refresh with a healthy idle worker.
    """
    started = time.time()
    try:
        if io_hook is None:
            ledger._refresh_live_entry_evidence(started, window_hours)
        else:
            ledger._refresh_live_entry_evidence(
                started, window_hours, io_hook=io_hook
            )
    except Exception as exc:
        finished = time.time()
        strikes = int(getattr(ledger, "_evidence_refresh_strikes", 0) or 0) + 1
        try:
            ledger._evidence_refresh_strikes = strikes
        except Exception:
            pass
        logger.warning("evidence refresh escaped with unexpected error: %s", exc)
        try:
            ledger._write_evidence_refresh_status(
                event="failure",
                ok=False,
                attempt_at=started,
                finished_at=finished,
                duration_s=finished - started,
                error=f"refresh: {exc}",
                fail_streak=strikes,
                pid=os.getpid(),
            )
        except Exception:
            pass
    finally:
        try:
            ledger.wal_checkpoint("PASSIVE")
        except Exception:
            pass
    finished = time.time()
    return {
        "started_at": started,
        "finished_at": finished,
        "duration_s": finished - started,
    }


def _print_line(message: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"[evidence-worker] {stamp} {message}", flush=True)


def worker_heartbeat_path() -> Path:
    return Path(os.environ.get(
        "MERID_EVIDENCE_WORKER_HEARTBEAT_PATH",
        str(_REPO_ROOT / "data" / "evidence_refresh_worker.heartbeat.json"),
    ))


def write_worker_heartbeat(path: Path, state: Dict[str, Any]) -> None:
    payload = {
        "ts": time.time(),
        "pid": os.getpid(),
        "phase": state.get("phase", "unknown"),
    }
    if state.get("rss_mb") is not None:
        payload["rss_mb"] = state["rss_mb"]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)
    except Exception:
        pass


def start_worker_heartbeat(path: Path, state: Dict[str, Any]) -> threading.Event:
    """Start best-effort worker liveness heartbeat; returns its stop event."""
    stop = threading.Event()

    def _beat() -> None:
        while not stop.is_set():
            write_worker_heartbeat(path, state)
            stop.wait(15.0)

    try:
        threading.Thread(
            target=_beat, name="evidence-worker-heartbeat", daemon=True
        ).start()
    except Exception:
        pass
    return stop


def main() -> int:
    # The launcher/worker supervisor owns the default-off rollout.  An explicit
    # invocation of this worker defaults to running; setting the env var to 0 is
    # still a hard stop so an operator can keep a stray copy from starting.
    if not _env_bool("MERID_LIVE_EVIDENCE_WORKER_ENABLED", True):
        _print_line("disabled by MERID_LIVE_EVIDENCE_WORKER_ENABLED=0")
        return 0

    heartbeat_state: Dict[str, Any] = {"phase": "waiting_for_lock"}
    heartbeat_stop = start_worker_heartbeat(
        worker_heartbeat_path(), heartbeat_state
    )
    lock_path = Path(os.environ.get(
        "MERID_EVIDENCE_WORKER_LOCK_PATH", str(_DEFAULT_LOCK_PATH)
    ))
    # A fallback/one-shot refresh can legitimately occupy the lock for longer
    # than ten minutes on the spindle.  Waiting workers are almost free and
    # their heartbeat tells the watchdog/fallback that a replacement exists;
    # exiting too early only creates respawn churn in exactly that window.
    lock_wait_s = _env_float("MERID_EVIDENCE_WORKER_LOCK_WAIT_S", 1800.0)
    lock = ProcessLock(lock_path)
    lock_wait_started = time.monotonic()
    while True:
        try:
            lock.acquire()
            break
        except ProcessLockError:
            if time.monotonic() - lock_wait_started >= lock_wait_s:
                _print_line(f"another worker holds {lock_path}; exiting")
                heartbeat_state["phase"] = "exiting_lock_wait"
                write_worker_heartbeat(worker_heartbeat_path(), heartbeat_state)
                heartbeat_stop.set()
                return 0
            _print_line(f"waiting for evidence refresh lock {lock_path}")
            time.sleep(5.0)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    priority_lowered = lower_process_priority()
    heartbeat_state["phase"] = "starting"

    refresh_s = _env_float("MERID_LIVE_EVIDENCE_REFRESH_S", 120.0)
    window_hours = _env_float("MERID_LIVE_EVIDENCE_WINDOW_HOURS", 48.0)
    max_backoff_s = _env_float("MERID_LIVE_EVIDENCE_MAX_BACKOFF_S", 480.0)
    defer_depth = int(_env_float("MERID_LIVE_EVIDENCE_DEFER_QUEUE_DEPTH", 4000.0))
    # 2026-12-30 worker cycling (post-livelock memory containment): this
    # process grew 470 -> 602MB across 5 days — slow unbounded growth on a
    # 16GB host, one of the measured drivers of the 2026-12-29 paging
    # collapse.  Graceful self-exit after the current refresh completes when
    # either bound trips: age past MERID_EVIDENCE_WORKER_MAX_AGE_S or RSS past
    # MERID_EVIDENCE_WORKER_MAX_RSS_MB.  Extraction cursors/artifact state are
    # durable on disk, so a restart loses nothing; the watchdog's worker
    # supervision relaunches it.  0 disables either bound.
    worker_max_age_s = _env_float("MERID_EVIDENCE_WORKER_MAX_AGE_S", 21600.0)
    worker_max_rss_bytes = int(
        _env_float("MERID_EVIDENCE_WORKER_MAX_RSS_MB", 800.0) * 1024 * 1024
    )
    worker_started_mono = time.monotonic()

    def _cycle_exit_reason() -> Optional[str]:
        if worker_max_age_s > 0 and (
            time.monotonic() - worker_started_mono >= worker_max_age_s
        ):
            return "max age %.0fs reached" % worker_max_age_s
        if worker_max_rss_bytes > 0:
            try:
                import psutil

                rss = psutil.Process(os.getpid()).memory_info().rss
                heartbeat_state["rss_mb"] = round(rss / 1e6, 1)
                if rss > worker_max_rss_bytes:
                    return "RSS %.1fMB exceeds ceiling %.0fMB" % (
                        rss / 1e6, worker_max_rss_bytes / 1e6,
                    )
            except Exception:
                pass
        return None

    _print_line(
        "started pid=%d refresh_s=%.1f window_h=%.1f lock=%s priority_lowered=%s io_priority=%s"
        % (
            os.getpid(), refresh_s, window_hours, lock_path,
            priority_lowered, configured_io_priority(),
        )
    )
    try:
        last_server_wait_log = 0.0
        ledger = None
        while True:
            exit_reason = _cycle_exit_reason()
            if exit_reason is not None:
                # Graceful cycle exit: checked only between refreshes, so the
                # in-flight extraction always completes and its cursor/batch
                # commits stay durable.  The watchdog worker supervision
                # relaunches a fresh process; coverage gap is one poll cycle.
                _print_line("worker cycling: %s — exiting for relaunch" % exit_reason)
                heartbeat_state["phase"] = "cycling_exit"
                return 0
            if server_startup_completed() is not True:
                heartbeat_state["phase"] = "waiting_for_server"
                now_mono = time.monotonic()
                if now_mono - last_server_wait_log >= 60.0:
                    _print_line("waiting for trading server startup/health before evidence refresh")
                    last_server_wait_log = now_mono
                time.sleep(min(refresh_s, 30.0))
                continue
            if ledger is None:
                # The ledger import chain is intentionally heavy (execution,
                # scipy/statistics, venue adapters).  Do not pay that disk/CPU
                # cost while uvicorn itself is recovering the WAL and running
                # preflight; initialize only after the server reports startup.
                heartbeat_state["phase"] = "initializing_ledger"
                from merid.execution.decision_audit_ledger import DecisionAuditLedger

                ledger = DecisionAuditLedger()
                _print_line("ledger initialized after trading server startup")
            queue_depth = server_audit_queue_depth()
            defer_sleep_s = min(refresh_s, 60.0)
            if queue_depth is None:
                heartbeat_state["phase"] = "deferred_writer_health_unavailable"
                _print_line(
                    "refresh deferred: audit-writer health unavailable; retry in %.1fs"
                    % defer_sleep_s
                )
                time.sleep(defer_sleep_s)
                continue
            if queue_depth >= defer_depth:
                heartbeat_state["phase"] = "deferred_writer_backlog"
                _print_line(
                    "refresh deferred: server audit queue depth=%d >= %d; retry in %.1fs"
                    % (queue_depth, defer_depth, defer_sleep_s)
                )
                time.sleep(defer_sleep_s)
                continue
            heartbeat_state["phase"] = "refreshing"
            io_hook = make_server_backpressure_hook(heartbeat_state)
            result = refresh_once(ledger, window_hours, io_hook=io_hook)
            strikes = int(getattr(ledger, "_evidence_refresh_strikes", 0) or 0)
            interval = backoff_interval_s(refresh_s, strikes, max_backoff_s)
            sleep_s = max(0.0, interval - float(result["duration_s"]))
            _print_line(
                "cycle duration=%.1fs strikes=%d interval=%.1fs sleep=%.1fs"
                % (result["duration_s"], strikes, interval, sleep_s)
            )
            heartbeat_state["phase"] = "sleeping"
            time.sleep(sleep_s)
    except KeyboardInterrupt:
        _print_line("keyboard interrupt; exiting")
        return 0
    finally:
        heartbeat_state["phase"] = "exiting"
        write_worker_heartbeat(worker_heartbeat_path(), heartbeat_state)
        heartbeat_stop.set()
        lock.release()


if __name__ == "__main__":  # pragma: no cover - scripts/evidence_refresh_worker.py invokes this
    raise SystemExit(main())
