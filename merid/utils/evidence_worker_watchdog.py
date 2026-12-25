"""Continuous supervision for the external evidence-refresh worker.

Boot-time process launches cannot notice a mid-session worker death.  This
watchdog is deliberately conservative: respawn on process absence, or on a
stale heartbeat combined with a hung/stale refresh outcome.  A live worker
heartbeat suppresses time-only kills because long spindle IO is legitimate.
It never interferes with trading startup or order routing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

try:
    import psutil
except Exception:  # pragma: no cover - defensive only; psutil is production-installed
    psutil = None

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_WORKER_SCRIPT = _REPO_ROOT / "scripts" / "evidence_refresh_worker.py"
_LOG_PATH = _REPO_ROOT / "logs" / "evidence_refresh_worker_console.log"

_thread = None
_stop = threading.Event()


def worker_enabled() -> bool:
    return os.environ.get(
        "MERID_LIVE_EVIDENCE_WORKER_ENABLED", "0"
    ).strip().lower() in ("1", "true", "yes", "on")


def _cfg(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return default


def _log(logger, msg: str) -> None:
    try:
        logger.warning(f"[EVIDENCE-WORKER-WATCHDOG] {msg}")
    except Exception:
        pass


def _repo_path(raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else _REPO_ROOT / path


def artifact_path() -> Path:
    return _repo_path(os.environ.get(
        "MERID_LIVE_EVIDENCE_PATH", "data/live_entry_evidence.json"
    ))


def status_path() -> Path:
    override = os.environ.get("MERID_LIVE_EVIDENCE_STATUS_PATH", "").strip()
    if override:
        return _repo_path(override)
    return artifact_path().with_suffix(".refresh.json")


def heartbeat_path() -> Path:
    return _repo_path(os.environ.get(
        "MERID_EVIDENCE_WORKER_HEARTBEAT_PATH",
        "data/evidence_refresh_worker.heartbeat.json",
    ))


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def refresh_observability(now: Optional[float] = None) -> Dict[str, Any]:
    """Small pure snapshot used by the watchdog and unit tests."""
    now = time.time() if now is None else float(now)
    status = _read_json(status_path()) or {}
    artifact = _read_json(artifact_path()) or {}
    heartbeat = _read_json(heartbeat_path()) or {}
    try:
        artifact_mtime = artifact_path().stat().st_mtime
    except OSError:
        artifact_mtime = None

    def _float_key(mapping: Dict[str, Any], key: str) -> Optional[float]:
        try:
            value = float(mapping.get(key) or 0.0)
            return value if value > 0 else None
        except Exception:
            return None

    attempt_at = _float_key(status, "attempt_at")
    finished_at = _float_key(status, "finished_at")
    generated_at = _float_key(artifact, "generated_at")
    heartbeat_at = _float_key(heartbeat, "ts")
    freshness_basis = generated_at or artifact_mtime
    activity_basis = finished_at or attempt_at or freshness_basis
    return {
        "status_event": status.get("event"),
        "status_ok": status.get("ok"),
        "attempt_at": attempt_at,
        "finished_at": finished_at,
        "attempt_age_s": (now - attempt_at) if attempt_at else None,
        "artifact_age_s": (now - freshness_basis) if freshness_basis else None,
        "activity_age_s": (now - activity_basis) if activity_basis else None,
        "pid": status.get("pid"),
        "heartbeat_at": heartbeat_at,
        "heartbeat_age_s": (now - heartbeat_at) if heartbeat_at else None,
        "heartbeat_pid": heartbeat.get("pid"),
        "heartbeat_phase": heartbeat.get("phase"),
    }


def _base_python() -> str:
    base_exe = Path(sys.base_prefix) / "python.exe"
    if base_exe.is_file():
        return str(base_exe)
    return sys.executable


def is_worker_script_arg(part: Any) -> bool:
    """True only for the worker script argument itself.

    Substring matching is not safe here: pytest invocations of
    ``tests/test_evidence_refresh_worker.py`` and shell command lines about
    the worker also contain the worker filename, and ``respawn_worker`` must
    never terminate those unrelated processes.
    """
    text = str(part).strip().strip('"').replace("/", "\\").lower()
    if (
        not text.endswith("\\evidence_refresh_worker.py")
        and text != "evidence_refresh_worker.py"
    ):
        return False
    return (
        text == "evidence_refresh_worker.py"
        or text == "scripts\\evidence_refresh_worker.py"
        or "\\scripts\\evidence_refresh_worker.py" in text
    )


def worker_processes() -> list:
    procs = []
    if psutil is None:
        return procs
    for proc in psutil.process_iter(attrs=["pid", "cmdline"]):
        try:
            cmdline = proc.info.get("cmdline") or []
            if any(is_worker_script_arg(part) for part in cmdline):
                procs.append(proc)
        except Exception:
            continue
    return procs


def status_pid_is_worker(status_pid: Any, procs: list) -> bool:
    """True only when a refresh-status pid belongs to a live worker process.

    The in-process fallback and an older crashed worker can both leave an
    ``attempt`` sidecar behind.  That stale row is not evidence that the
    current replacement worker is hung, so hang detection must be pid-scoped.
    """
    try:
        pid = int(status_pid)
    except Exception:
        return False
    for proc in procs:
        try:
            if int(proc.pid) == pid:
                return True
        except Exception:
            continue
    return False


def respawn_worker(logger) -> bool:
    """Terminate any worker copies and launch exactly one replacement."""
    killed = []
    procs = worker_processes()
    for proc in procs:
        try:
            proc.terminate()
            killed.append(proc.pid)
        except Exception:
            pass
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    if killed:
        time.sleep(1.0)
    out_fh = None
    err_fh = None
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        out_fh = open(_LOG_PATH, "ab", buffering=0)
        err_fh = open(str(_LOG_PATH) + ".err", "ab", buffering=0)
        proc = subprocess.Popen(
            [_base_python(), str(_WORKER_SCRIPT)],
            cwd=str(_REPO_ROOT),
            stdout=out_fh,
            stderr=err_fh,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _log(logger, f"respawned evidence worker pid={proc.pid} (killed={killed})")
        return True
    except Exception as exc:
        _log(logger, f"respawn FAILED: {exc}")
        return False
    finally:
        for fh in (out_fh, err_fh):
            try:
                if fh is not None:
                    fh.close()
            except Exception:
                pass


def _watchdog_loop(logger) -> None:
    scan_s = _cfg("MERID_EVIDENCE_WORKER_SCAN_S", 60.0)
    grace_s = _cfg("MERID_EVIDENCE_WORKER_GRACE_S", 180.0)
    hung_s = _cfg("MERID_EVIDENCE_WORKER_ATTEMPT_HUNG_S", 900.0)
    stale_s = _cfg("MERID_EVIDENCE_WORKER_STALE_S", 1800.0)
    heartbeat_stale_s = _cfg("MERID_EVIDENCE_WORKER_HEARTBEAT_STALE_S", 120.0)
    started = time.monotonic()
    last_respawn = 0.0
    missing_strikes = 0
    stale_strikes = 0
    while not _stop.is_set():
        try:
            now_mono = time.monotonic()
            in_grace = (
                now_mono - started < grace_s
                or (last_respawn and now_mono - last_respawn < grace_s)
            )
            if not in_grace:
                procs = worker_processes()
                if not procs:
                    missing_strikes += 1
                else:
                    missing_strikes = 0
                if missing_strikes >= 2:
                    _log(logger, "worker process absent on consecutive scans; respawning")
                    if respawn_worker(logger):
                        last_respawn = time.monotonic()
                    missing_strikes = 0
                elif procs:
                    obs = refresh_observability()
                    attempt_age = obs.get("attempt_age_s")
                    artifact_age = obs.get("artifact_age_s")
                    activity_age = obs.get("activity_age_s")
                    heartbeat_age = obs.get("heartbeat_age_s")
                    heartbeat_live = (
                        heartbeat_age is not None
                        and heartbeat_age <= heartbeat_stale_s
                        and status_pid_is_worker(obs.get("heartbeat_pid"), procs)
                    )
                    if heartbeat_live:
                        # A long refresh is not proof of a hang: on the
                        # production spindle the companion-store read can
                        # legitimately exceed the artifact freshness tiers.
                        # While the worker heartbeats, killing it would only
                        # restart the same IO-bound work from scratch.
                        stale_strikes = 0
                        if len(procs) > 1:
                            _log(logger, f"duplicate evidence workers detected: pids={[p.pid for p in procs]}")
                    elif (
                        obs.get("status_event") == "attempt"
                        and attempt_age is not None
                        and attempt_age > hung_s
                        and status_pid_is_worker(obs.get("pid"), procs)
                    ):
                        _log(
                            logger,
                            f"refresh attempt hung ({attempt_age:.0f}s > {hung_s:.0f}s, heartbeat_age={heartbeat_age}); respawning pid={obs.get('pid')}",
                        )
                        if respawn_worker(logger):
                            last_respawn = time.monotonic()
                        stale_strikes = 0
                    else:
                        artifact_stale = (
                            artifact_age is None or artifact_age > stale_s
                        )
                        activity_stale = (
                            activity_age is None or activity_age > stale_s
                        )
                        if artifact_stale and activity_stale:
                            stale_strikes += 1
                        else:
                            stale_strikes = 0
                        if stale_strikes >= 2:
                            _log(
                                logger,
                                "worker process exists but artifact/activity are persistently stale "
                                f"(artifact_age={artifact_age}, activity_age={activity_age}, heartbeat_age={heartbeat_age}); respawning",
                            )
                            if respawn_worker(logger):
                                last_respawn = time.monotonic()
                            stale_strikes = 0

                        elif len(procs) > 1:
                            _log(logger, f"duplicate evidence workers detected: pids={[p.pid for p in procs]}")
        except Exception as exc:
            _log(logger, f"scan error: {exc}")
        _stop.wait(scan_s)


def start_evidence_worker_watchdog(logger) -> threading.Thread | None:
    """Start the daemon watchdog when externalization is enabled."""
    global _thread
    if not worker_enabled():
        try:
            logger.info("[EVIDENCE-WORKER-WATCHDOG] disabled by env")
        except Exception:
            pass
        return None
    if os.environ.get("MERID_EVIDENCE_WORKER_WATCHDOG", "1").strip().lower() not in (
        "1", "true", "yes", "on"
    ):
        try:
            logger.info("[EVIDENCE-WORKER-WATCHDOG] watchdog disabled by env")
        except Exception:
            pass
        return None
    if _thread is not None and _thread.is_alive():
        return _thread
    _stop.clear()
    _thread = threading.Thread(
        target=_watchdog_loop,
        args=(logger,),
        name="evidence-worker-watchdog",
        daemon=True,
    )
    _thread.start()
    try:
        logger.info("[EVIDENCE-WORKER-WATCHDOG] started")
    except Exception:
        pass
    return _thread


def stop_evidence_worker_watchdog() -> None:
    _stop.set()
