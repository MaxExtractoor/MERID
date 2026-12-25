import json
import time

import pytest

from merid.execution.decision_audit_ledger import DecisionAuditLedger
from merid.evidence_refresh_worker import (
    backoff_interval_s,
    configured_io_priority,
    lower_process_priority,
    refresh_once,
    make_server_backpressure_hook,
    server_audit_queue_depth,
    server_startup_completed,
    write_worker_heartbeat,
)
from merid.utils.evidence_worker_watchdog import (
    is_worker_script_arg,
    refresh_observability,
    status_pid_is_worker,
)
from merid.utils.process_lock import ProcessLock, ProcessLockError


def test_process_lock_is_exclusive_and_releases(tmp_path):
    path = tmp_path / "worker.lock"
    first = ProcessLock(path).acquire()
    with pytest.raises(ProcessLockError):
        ProcessLock(path).acquire()
    first.release()
    second = ProcessLock(path).acquire()
    assert second.acquired
    second.release()


def test_worker_backoff_matches_in_process_schedule():
    assert backoff_interval_s(300, 0, 480) == 300
    assert backoff_interval_s(300, 1, 480) == 480
    assert backoff_interval_s(120, 2, 480) == 480
    assert backoff_interval_s(120, 4, 480) == 480


class _FakePriorityProcess:
    def __init__(self):
        self.nice_values = []
        self.ionice_values = []

    def nice(self, value):
        self.nice_values.append(value)

    def ionice(self, value):
        self.ionice_values.append(value)


def test_worker_io_priority_defaults_to_normal(monkeypatch):
    import psutil

    monkeypatch.delenv("MERID_EVIDENCE_WORKER_IO_PRIORITY", raising=False)
    proc = _FakePriorityProcess()
    monkeypatch.setattr(psutil, "Process", lambda: proc)
    assert configured_io_priority() == "normal"
    assert lower_process_priority() is True
    assert proc.nice_values
    assert proc.ionice_values == []


def test_worker_io_priority_low_remains_opt_in(monkeypatch):
    import psutil

    monkeypatch.setenv("MERID_EVIDENCE_WORKER_IO_PRIORITY", "low")
    proc = _FakePriorityProcess()
    monkeypatch.setattr(psutil, "Process", lambda: proc)
    assert configured_io_priority() == "low"
    assert lower_process_priority() is True
    assert len(proc.ionice_values) == 1


def test_worker_heartbeat_write_is_atomic_json(tmp_path):
    path = tmp_path / "worker.heartbeat.json"
    write_worker_heartbeat(path, {"phase": "refreshing"})
    data = json.loads(path.read_text())
    assert data["phase"] == "refreshing"
    assert data["pid"] > 0
    assert data["ts"] > 0


def test_refresh_once_preserves_outer_failure_status_contract():
    class FakeLedger:
        def __init__(self):
            self._evidence_refresh_strikes = 0
            self.statuses = []

        def _refresh_live_entry_evidence(self, now, window_hours):
            raise RuntimeError("aggregate exploded")

        def _write_evidence_refresh_status(self, **fields):
            self.statuses.append(fields)

    ledger = FakeLedger()
    result = refresh_once(ledger, 24.0)
    assert result["duration_s"] >= 0
    assert ledger._evidence_refresh_strikes == 1
    assert len(ledger.statuses) == 1
    status = ledger.statuses[0]
    assert status["event"] == "failure"
    assert status["ok"] is False
    assert status["fail_streak"] == 1
    assert "aggregate exploded" in status["error"]


def _patch_refresh_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_PATH", str(tmp_path / "evidence.json"))
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH", "1")
    monkeypatch.setenv(
        "MERID_EVIDENCE_WORKER_LOCK_PATH", str(tmp_path / "worker.lock")
    )
    monkeypatch.setenv(
        "MERID_EVIDENCE_WORKER_HEARTBEAT_PATH",
        str(tmp_path / "worker.heartbeat.json"),
    )


def test_in_process_refresh_can_be_disabled(monkeypatch, tmp_path):
    _patch_refresh_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH", "0")
    ledger = DecisionAuditLedger(db_path=tmp_path / "audit.db")
    called = []
    monkeypatch.setattr(
        ledger,
        "_refresh_live_entry_evidence",
        lambda now, window_hours: called.append((now, window_hours)),
    )
    ledger._maybe_refresh_live_entry_evidence(background=False)
    assert called == []


def test_in_process_refresh_skips_while_external_worker_holds_lock(monkeypatch, tmp_path):
    _patch_refresh_environment(monkeypatch, tmp_path)
    ledger = DecisionAuditLedger(db_path=tmp_path / "audit.db")
    called = []
    monkeypatch.setattr(
        ledger,
        "_refresh_live_entry_evidence",
        lambda now, window_hours: called.append((now, window_hours)),
    )
    external = ProcessLock(tmp_path / "worker.lock").acquire()
    try:
        ledger._maybe_refresh_live_entry_evidence(background=False)
    finally:
        external.release()
    assert called == []


def test_in_process_refresh_skips_while_external_worker_heartbeat_live(
    monkeypatch, tmp_path
):
    _patch_refresh_environment(monkeypatch, tmp_path)
    hb = tmp_path / "worker.heartbeat.json"
    hb.write_text(json.dumps({"ts": time.time(), "pid": 9999, "phase": "waiting_for_lock"}))
    ledger = DecisionAuditLedger(db_path=tmp_path / "audit.db")
    called = []
    monkeypatch.setattr(
        ledger,
        "_refresh_live_entry_evidence",
        lambda now, window_hours: called.append((now, window_hours)),
    )
    ledger._maybe_refresh_live_entry_evidence(background=False)
    assert called == []


def test_in_process_fallback_releases_singleton_lock(monkeypatch, tmp_path):
    _patch_refresh_environment(monkeypatch, tmp_path)
    ledger = DecisionAuditLedger(db_path=tmp_path / "audit.db")
    called = []
    monkeypatch.setattr(
        ledger,
        "_refresh_live_entry_evidence",
        lambda now, window_hours: called.append((now, window_hours)),
    )
    ledger._maybe_refresh_live_entry_evidence(background=False)
    assert len(called) == 1
    probe = ProcessLock(tmp_path / "worker.lock").acquire()
    assert probe.acquired
    probe.release()


def test_worker_server_probes_use_lightweight_endpoints(monkeypatch):
    import urllib.request

    class Resp:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def fake_urlopen(url, timeout):
        if url.endswith("/api/v1/startup"):
            return Resp({"startup_completed": True})
        if url.endswith("/api/v1/audit-writer-health"):
            return Resp({"queue_depth": 17})
        raise AssertionError(f"unexpected probe url: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert server_startup_completed() is True
    assert server_audit_queue_depth() == 17


def test_worker_io_backpressure_hook_waits_for_audit_drain(monkeypatch):
    import merid.evidence_refresh_worker as worker_mod

    monkeypatch.setenv("MERID_EVIDENCE_WORKER_BACKPRESSURE_DEPTH", "100")
    monkeypatch.setenv("MERID_EVIDENCE_WORKER_BACKPRESSURE_OLDEST_S", "50")
    monkeypatch.setenv("MERID_EVIDENCE_WORKER_BACKPRESSURE_RESUME_DEPTH", "40")
    monkeypatch.setenv("MERID_EVIDENCE_WORKER_BACKPRESSURE_RESUME_OLDEST_S", "20")
    monkeypatch.setenv("MERID_EVIDENCE_WORKER_BACKPRESSURE_POLL_S", "1")
    responses = [
        {"queue_depth": 150, "oldest_required_age_s": 10.0, "unhealthy": False},
        {"queue_depth": 20, "oldest_required_age_s": 5.0, "unhealthy": False},
    ]
    monkeypatch.setattr(
        worker_mod,
        "server_audit_writer_health",
        lambda: responses.pop(0),
    )
    sleeps = []
    monkeypatch.setattr(worker_mod.time, "sleep", lambda s: sleeps.append(s))
    heartbeat = {"phase": "refreshing"}

    hook = make_server_backpressure_hook(heartbeat)
    hook()

    assert sleeps == [1.0]
    assert heartbeat["phase"] == "refreshing"
    assert responses == []


def test_watchdog_refresh_observability_reads_sidecar_and_artifact(monkeypatch, tmp_path):
    artifact = tmp_path / "evidence.json"
    status = tmp_path / "evidence.refresh.json"
    heartbeat = tmp_path / "worker.heartbeat.json"
    artifact.write_text(json.dumps({"generated_at": 1000.0}))
    status.write_text(json.dumps({
        "event": "success", "ok": True,
        "attempt_at": 990.0, "finished_at": 1010.0, "pid": 123,
    }))
    heartbeat.write_text(json.dumps({
        "ts": 1005.0, "pid": 123, "phase": "sleeping",
    }))
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_PATH", str(artifact))
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_STATUS_PATH", str(status))
    monkeypatch.setenv("MERID_EVIDENCE_WORKER_HEARTBEAT_PATH", str(heartbeat))
    obs = refresh_observability(now=1030.0)
    assert obs["status_event"] == "success"
    assert obs["attempt_age_s"] == pytest.approx(40.0)
    assert obs["artifact_age_s"] == pytest.approx(30.0)
    assert obs["activity_age_s"] == pytest.approx(20.0)
    assert obs["pid"] == 123
    assert obs["heartbeat_age_s"] == pytest.approx(25.0)
    assert obs["heartbeat_pid"] == 123
    assert obs["heartbeat_phase"] == "sleeping"


def test_watchdog_worker_process_match_excludes_tests_and_shell_text():
    assert is_worker_script_arg(r"scripts\evidence_refresh_worker.py")
    assert is_worker_script_arg(r"C:\Dev\MERID\scripts\evidence_refresh_worker.py")
    assert is_worker_script_arg("scripts/evidence_refresh_worker.py")
    assert not is_worker_script_arg(r"tests\test_evidence_refresh_worker.py")
    assert not is_worker_script_arg(
        "python -m pytest tests/test_evidence_refresh_worker.py"
    )


def test_watchdog_hang_detection_is_scoped_to_live_worker_pid():
    class Proc:
        def __init__(self, pid):
            self.pid = pid

    workers = [Proc(2222)]
    assert status_pid_is_worker(2222, workers)
    assert status_pid_is_worker("2222", workers)
    # A stale attempt row left by the in-process fallback or a dead worker
    # must not cause the watchdog to kill its healthy replacement.
    assert not status_pid_is_worker(14780, workers)
    assert not status_pid_is_worker(None, workers)


def test_canonical_startup_and_lifespan_wire_external_worker():
    start_src = open("start_15m.ps1", encoding="utf-8").read()
    assert "evidence_refresh_worker.py" in start_src
    assert "MERID_LIVE_EVIDENCE_WORKER_ENABLED" in start_src
    assert "MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH" in start_src
    lifespan_src = open("web/main_15m_lean.py", encoding="utf-8").read()
    assert "start_evidence_worker_watchdog" in lifespan_src
    assert "/api/v1/audit-writer-health" in lifespan_src
    one_shot_src = open("scripts/live_evidence_refresh.py", encoding="utf-8").read()
    assert "ProcessLock" in one_shot_src
    assert "MERID_EVIDENCE_WORKER_LOCK_PATH" in one_shot_src
