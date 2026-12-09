import json
import time
from types import SimpleNamespace

from merid.position_management.position_exit_state import PositionExitStateStore


def test_unchanged_exit_state_skips_full_store_flush(tmp_path, monkeypatch):
    store = PositionExitStateStore(tmp_path / "exit_state.json")
    flush_count = 0
    original_flush = store._flush

    def count_flush():
        nonlocal flush_count
        flush_count += 1
        original_flush()

    monkeypatch.setattr(store, "_flush", count_flush)
    position = SimpleNamespace(
        position_key="KXDOGE15M-TEST",
        market_id="KXDOGE15M-TEST",
        position_id="position-1",
        side="yes",
        avg_entry_price_cents=81,
        size_cc=100,
        trail_armed_at=time.monotonic(),
        trail_started_at=time.monotonic(),
        high_watermark_updated_at=time.monotonic(),
        low_watermark_updated_at=time.monotonic(),
    )

    store.save(position)
    first = json.loads((tmp_path / "exit_state.json").read_text(encoding="utf-8"))
    first_record = next(iter(first["records"].values()))
    time.sleep(0.02)
    store.save(position)
    unchanged = json.loads((tmp_path / "exit_state.json").read_text(encoding="utf-8"))

    assert flush_count == 1
    assert (
        next(iter(unchanged["records"].values()))["state_version"]
        == first_record["state_version"]
    )

    position.high_watermark_cents = 84
    store.save(position)
    changed = json.loads((tmp_path / "exit_state.json").read_text(encoding="utf-8"))

    assert flush_count == 2
    changed_record = next(iter(changed["records"].values()))
    assert changed_record["state_version"] == first_record["state_version"] + 1
    assert changed_record["high_watermark_cents"] == 84
