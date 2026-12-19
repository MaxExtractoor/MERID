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


def test_stale_sweep_archives_zombies_but_not_fresh_records(tmp_path, monkeypatch):
    """2026-12-19 zombie audit: records for positions that expired during
    downtime never pass through the monitor's terminal-removal archival path
    and would otherwise pollute the live exit loop forever."""
    path = tmp_path / "exit_state.json"
    stale_updated = time.time() - 90000  # ~25h old — impossible for a live 15m position
    fresh_updated = time.time() - 600
    path.write_text(json.dumps({
        "schema_version": 1,
        "updated_at": time.time(),
        "records": {
            "kalshi/KXBTC15M-OLD|gen-old": {
                "position_key": "kalshi/KXBTC15M-OLD",
                "generation_id": "gen-old",
                "market_id": "KXBTC15M-OLD",
                "archived": False,
                "updated_at": stale_updated,
                "state_version": 3,
            },
            "kalshi/KXBTC15M-NEW|gen-new": {
                "position_key": "kalshi/KXBTC15M-NEW",
                "generation_id": "gen-new",
                "market_id": "KXBTC15M-NEW",
                "archived": False,
                "updated_at": fresh_updated,
                "state_version": 1,
            },
        },
    }), encoding="utf-8")

    store = PositionExitStateStore(path)
    recs = store._records
    old = recs["kalshi/KXBTC15M-OLD|gen-old"]
    new = recs["kalshi/KXBTC15M-NEW|gen-new"]
    assert old["archived"] is True
    assert old["archived_by"] == "stale_sweep"
    # forensic invariant: original updated_at survives the sweep
    assert old["updated_at"] == stale_updated
    assert new["archived"] is False
    assert "archived_by" not in new

    # disable switch: horizon 0 turns the sweep off entirely
    monkeypatch.setenv("MERID_EXIT_STATE_SWEEP_STALE_S", "0")
    path2 = tmp_path / "exit_state2.json"
    path2.write_text(json.dumps({
        "records": {
            "k": {"position_key": "k", "archived": False, "updated_at": stale_updated},
        }
    }), encoding="utf-8")
    store2 = PositionExitStateStore(path2)
    assert store2._records["k"]["archived"] is False
