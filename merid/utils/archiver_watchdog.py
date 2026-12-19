"""RTI archiver continuous watchdog (2026-12-19).

Why this exists: `start_15m.ps1` supervises `scripts/rti_archiver.py` at
server boot, but boot-time supervision cannot notice mid-session death —
the archiver silently died for 8 days once (2026-12-11, nothing restarted
it) and died twice more within hours on 2026-12-19 (one venv-redirector
job-object silent kill, one zombie stall).  The production server is the
only always-on entity in the system, so it carries the continuous watchdog.

Design choices:

- **Outcome-based, not process-based.**  Liveness is tick freshness in
  `data/cf_rti_ticks.db` — a zombie process that exists but writes nothing
  is dead for every purpose that matters, and process-existence checks
  cannot see it.  This catches both crash-death and stall-death.
- **Enforce exactly-one.**  When a respawn is needed, ALL archiver
  processes are terminated first and exactly one is launched — duplicate
  instances (observed in production) waste websocket connections and disk.
- **Base-python resolution.**  Respawns use `sys.base_prefix`'s
  interpreter, matching the launcher's resolution, so the child does not
  inherit the venv-redirector job-object kill chain.
- **Bounded.**  Startup/relaunch grace before acting, max one respawn per
  grace window — no crash-loop thrash.  A failed respawn is a measurement
  problem, never a trading problem: every exception inside the loop is
  caught and logged at most once per minute.

Config:
  MERID_RTI_ARCHIVER_WATCHDOG       0 disables (default on)
  MERID_RTI_ARCHIVER_STALE_S        freshness fail threshold (default 300)
  MERID_RTI_ARCHIVER_SCAN_S         scan cadence (default 60)
  MERID_RTI_ARCHIVER_GRACE_S        grace after boot/respawn (default 180)
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import psutil
except Exception:  # pragma: no cover - psutil is in the venv; defensive only
    psutil = None

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_ARCHIVER_SCRIPT = _REPO_ROOT / "scripts" / "rti_archiver.py"
_DB_PATH = _REPO_ROOT / "data" / "cf_rti_ticks.db"
_LOG_PATH = _REPO_ROOT / "logs" / "rti_archiver_console.log"

_thread = None
_stop = threading.Event()


def _cfg(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return default


def _log(logger, msg: str) -> None:
    try:
        logger.warning(f"[RTI-ARCHIVER-WATCHDOG] {msg}")
    except Exception:
        pass


def _tick_freshness_s() -> float:
    """Seconds since the newest archived tick; +inf if unknown/unreadable.

    Uses `ORDER BY id DESC LIMIT 1` — MAX(recv_ts_ms) without an index on
    recv_ts_ms would be a full table scan on every scan tick.
    """
    try:
        con = sqlite3.connect(f"file:{_DB_PATH}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute(
                "SELECT recv_ts_ms FROM rti_ticks ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            con.close()
        if not row or row[0] is None:
            return float("inf")
        return time.time() - (float(row[0]) / 1000.0)
    except Exception:
        return float("inf")


def _base_python() -> str:
    # Inside the production venv, sys.base_prefix is the base installation
    # root (python.exe at its root on Windows).  When already running the
    # base interpreter, sys.executable IS the base interpreter.
    base_exe = Path(sys.base_prefix) / "python.exe"
    if base_exe.is_file():
        return str(base_exe)
    return sys.executable


def _archiver_processes() -> list:
    procs = []
    if psutil is None:
        return procs
    for p in psutil.process_iter(attrs=["pid", "cmdline"]):
        try:
            cmd = p.info.get("cmdline") or []
            if any("rti_archiver.py" in str(c) for c in cmd):
                procs.append(p)
        except Exception:
            continue
    return procs


def _respawn(logger) -> bool:
    """Kill all archiver processes, launch exactly one. Returns success."""
    killed = []
    for p in _archiver_processes():
        try:
            p.terminate()
            killed.append(p.pid)
        except Exception:
            pass
    if killed:
        time.sleep(2.0)  # let file handles release before the child opens the db
    try:
        log_fh = open(_LOG_PATH, "ab", buffering=0)
        err_fh = open(str(_LOG_PATH) + ".err", "ab", buffering=0)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            [_base_python(), str(_ARCHIVER_SCRIPT)],
            cwd=str(_REPO_ROOT),
            stdout=log_fh,
            stderr=err_fh,
            creationflags=creationflags,
        )
        _log(logger, f"respawned rti_archiver pid={proc.pid} (killed={killed})")
        return True
    except Exception as exc:
        _log(logger, f"respawn FAILED: {exc}")
        return False


def _watchdog_loop(logger) -> None:
    stale_s = _cfg("MERID_RTI_ARCHIVER_STALE_S", 300.0)
    scan_s = _cfg("MERID_RTI_ARCHIVER_SCAN_S", 60.0)
    grace_s = _cfg("MERID_RTI_ARCHIVER_GRACE_S", 180.0)
    started = time.monotonic()
    last_respawn = 0.0
    stale_strikes = 0
    while not _stop.is_set():
        try:
            now = time.monotonic()
            in_grace = (now - started < grace_s) or (now - last_respawn < grace_s)
            if not in_grace:
                fresh = _tick_freshness_s()
                if fresh > stale_s:
                    stale_strikes += 1
                else:
                    stale_strikes = 0
                # Two consecutive stale readings required: a single transient
                # db lock/read error returns +inf and must not trigger a
                # respawn of a healthy archiver.
                if stale_strikes >= 2:
                    _log(
                        logger,
                        f"ticks stale ({fresh:.0f}s > {stale_s:.0f}s, {stale_strikes} strikes) — enforcing single live archiver",
                    )
                    if _respawn(logger):
                        last_respawn = time.monotonic()
                    stale_strikes = 0
                elif fresh <= stale_s:
                    procs = _archiver_processes()
                    if len(procs) > 1:
                        # duplicates don't corrupt (insert dedup) but waste
                        # connections + disk — note it; the next staleness
                        # respawn collapses them organically.
                        _log(logger, f"duplicate archivers detected: pids={[p.pid for p in procs]}")
        except Exception as exc:
            _log(logger, f"scan error: {exc}")
        _stop.wait(scan_s)


def start_archiver_watchdog(logger) -> threading.Thread | None:
    """Start the daemon watchdog thread. Idempotent; returns the thread."""
    global _thread
    if os.environ.get("MERID_RTI_ARCHIVER_WATCHDOG", "1").lower() not in ("1", "true", "yes"):
        try:
            logger.info("[RTI-ARCHIVER-WATCHDOG] disabled by env")
        except Exception:
            pass
        return None
    if _thread is not None and _thread.is_alive():
        return _thread
    _stop.clear()
    _thread = threading.Thread(
        target=_watchdog_loop,
        args=(logger,),
        name="rti-archiver-watchdog",
        daemon=True,
    )
    _thread.start()
    try:
        logger.info("[RTI-ARCHIVER-WATCHDOG] started (outcome-based, outcome=tick freshness)")
    except Exception:
        pass
    return _thread


def stop_archiver_watchdog() -> None:
    _stop.set()
