import asyncio
import threading
import time

from merid.infra import status_snapshot


def test_fills_summary_runs_off_event_loop(monkeypatch):
    loop_thread_id = threading.get_ident()
    worker_threads = []

    def slow_fills_status():
        worker_threads.append(threading.get_ident())
        time.sleep(0.05)
        return {"available": True, "total_fills": 7}

    for name in (
        "_get_execution_gate_status",
        "_get_kill_switch_status",
        "_get_loop_lag_status",
        "_get_cfb_rti_status",
        "_get_redis_status",
        "_get_portfolio_integrity_status",
        "_get_scheduler_status",
        "_get_asset_inference_status",
        "_calculate_overall_health",
    ):
        monkeypatch.setattr(status_snapshot, name, lambda *args: {})
    monkeypatch.setattr(status_snapshot, "_get_fills_ledger_status", slow_fills_status)

    snapshot = asyncio.run(status_snapshot.get_status_snapshot())

    assert snapshot.fills_ledger == {"available": True, "total_fills": 7}
    assert worker_threads
    assert worker_threads[0] != loop_thread_id
