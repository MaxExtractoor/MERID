import asyncio
import time
from dataclasses import replace
from decimal import Decimal

import pytest

from merid.position_management.exit_audit import ExitPriceSnapshot
from merid.position_management.position import Position, PositionSide, TrailingType
from merid.position_management.position_monitor import PositionMonitor


MARKET = "KXBTC15M-27DEC312359-00"


def _policy() -> dict:
    return {
        "take_profit_enabled": False,
        "stop_loss_enabled": False,
        "trailing_enabled": True,
        "lifecycle_plan": {
            "policy_id": "pre_settlement_closeout_v2",
            "exit_mode": "PROFIT_TRAIL_ONLY",
            "stop_loss_enabled": False,
            "hold_to_settlement_enabled": False,
            "closeout_seconds_before_expiry": 120,
            "take_profit_enabled": False,
            "take_profit_price_cents": None,
            "profit_trail_enabled": True,
            "trail_activation_price_cents": 68.0,
            "trail_floor_price_cents": 67.0,
            "trail_distance_cents": 2,
            "min_locked_profit_cents": 1,
            "exit_order_ttl_seconds": 480,
            "version": "v1",
        },
    }


def _position(**overrides) -> Position:
    kwargs = {
        "position_id": MARKET,
        "market_id": MARKET,
        "series_ticker": "KXBTC15M",
        "side": PositionSide.NO,
        "size": Decimal("1"),
        "avg_entry_price_cents": 63,
        "entry_fill_price_cents": 63,
        "all_in_entry_basis_cents": 63,
        "risk_params_state": "original_persisted",
        "risk_params_schema_version": 2,
        "client_order_id": "merid_test_contract",
        "entry_fill_id": "fill_test_contract",
        "thesis_side": "no",
        "outcome_side": "no",
        "book_side": "ask",
        "trailing_type": TrailingType.FIXED_CENTS,
        "trailing_param": 5.0,
        "exit_policy": _policy(),
        "decision_lane": "drift_fav",
        "entry_admission_lane": "drift_fav",
        "entry_authorized_net_edge_c": 0.0502395,
        "entry_effective_threshold_c": 0.0,
        "risk_policy_id": "no_edge_salvage_contract",
    }
    kwargs.update(overrides)
    return Position(**kwargs)


def _monitor() -> PositionMonitor:
    mon = PositionMonitor()
    mon._exit_intent_in_flight.clear()
    mon._position_to_client_order.clear()
    mon._recent_exit_submissions.clear()
    mon._is_expired_market = lambda _market: False
    return mon


def _snapshot(bid: int) -> ExitPriceSnapshot:
    return ExitPriceSnapshot(
        market_id=MARKET,
        position_side=PositionSide.NO,
        mid_cents=bid,
        own_side_bid_cents=bid,
        own_side_ask_cents=bid + 1,
        opposite_bid_cents=None,
        opposite_ask_cents=None,
        book_age_ms=0,
        data_source="live_book",
        data_quality="GOOD",
        executable=True,
        has_bid_size=True,
        snapshot_id=f"test:{bid}",
        timestamp=time.monotonic(),
        min_depth_own_side=5,
        seconds_to_expiry=300,
        book_sequence=1,
    )


def test_lifecycle_profit_trail_normalizes_legacy_exit_fields():
    pos = _position(take_profit_price_cents=75.0, take_profit_r_multiple=1.5)

    assert pos.take_profit_price_cents is None
    assert pos.take_profit_r_multiple is None
    assert pos.stop_loss_enabled is False
    assert pos.stop_loss_price_cents is None
    assert pos.trailing_type == TrailingType.FIXED_CENTS
    assert pos.trailing_param == 2.0


@pytest.mark.asyncio
async def test_startup_cache_load_preserves_lifecycle_contract_and_risk_provenance(monkeypatch):
    from merid.event_venues.kalshi.position_cache import CachedPosition
    import merid.event_venues.kalshi.position_cache as position_cache

    cached = CachedPosition(
        market_id=MARKET,
        agent_id="BTC_15M",
        contracts=Decimal("1"),
        quantity_cc=100,
        side="no",
        thesis_side="no",
        avg_price_cents=63,
        risk_params_state="original_persisted",
        risk_params_schema_version=2,
        client_order_id="merid_test_contract",
        entry_fill_id="fill_test_contract",
        entry_intent_id="intent_test_contract",
        exit_policy_id="pre_settlement_closeout_v2",
        exit_policy=_policy(),
        take_profit_price_cents=75.0,
        take_profit_r_multiple=1.5,
        decision_lane="drift_fav",
        entry_admission_lane="drift_fav",
        entry_authorized_net_edge_c=0.0502395,
        entry_effective_threshold_c=0.0,
        risk_policy_id="no_edge_salvage_contract",
    )

    class _Cache:
        def get_all_positions(self, validate_freshness=False):
            return {MARKET: cached}

        def rehydrate_cached_position(self, _cached):
            return None

    monkeypatch.setattr(position_cache, "get_position_cache", lambda: _Cache())
    monkeypatch.setenv("MERID_POSITION_MONITOR_DEDICATED_LOOP", "0")
    mon = _monitor()
    mon._cleanup_stale_exit_in_flight_on_startup = lambda: None

    await mon.start()
    try:
        loaded = mon._open_positions[MARKET]
        assert loaded.exit_policy is not None
        assert loaded.exit_policy["lifecycle_plan"]["trail_activation_price_cents"] == 68.0
        assert loaded.take_profit_price_cents is None
        assert loaded.trailing_type == TrailingType.FIXED_CENTS
        assert loaded.trailing_param == 2.0
        assert loaded.decision_lane == "drift_fav"
        assert loaded.entry_authorized_net_edge_c == pytest.approx(0.0502395)
        assert loaded.entry_effective_threshold_c == 0.0
        assert loaded.risk_policy_id == "no_edge_salvage_contract"
    finally:
        await mon.stop()


def test_equal_trust_upsert_preserves_lifecycle_contract_and_risk_provenance():
    mon = _monitor()
    original = _position()
    mon.upsert_position(original, caller="position_cache")

    rest_like = _position(
        exit_policy=None,
        take_profit_price_cents=75.0,
        trailing_param=5.0,
        decision_lane=None,
        entry_admission_lane=None,
        entry_authorized_net_edge_c=None,
        entry_effective_threshold_c=None,
        risk_policy_id=None,
    )
    mon.upsert_position(rest_like, caller="rest_sync")

    merged = mon._open_positions[MARKET]
    assert merged.exit_policy is not None
    assert merged.exit_policy["lifecycle_plan"]["trail_activation_price_cents"] == 68.0
    assert merged.take_profit_price_cents is None
    assert merged.trailing_type == TrailingType.FIXED_CENTS
    assert merged.trailing_param == 2.0
    assert merged.decision_lane == "drift_fav"
    assert merged.entry_authorized_net_edge_c == pytest.approx(0.0502395)
    assert merged.entry_effective_threshold_c == 0.0
    assert merged.risk_policy_id == "no_edge_salvage_contract"


@pytest.mark.asyncio
async def test_lifecycle_profit_trail_uses_activation_distance_and_executable_bid(monkeypatch):
    monkeypatch.setenv("MERID_HARD_PROFIT_LOCK_ENABLED", "0")
    mon = _monitor()
    pos = _position()
    mon.add_position(pos)
    calls = []

    def _capture(position, reason, price, contracts_to_close=None):
        calls.append((reason, price, contracts_to_close))

    mon._exit_intent_callback = _capture

    await mon._check_position(pos, _snapshot(67), 0)
    assert pos.trailing_activated is False

    await mon._check_position(pos, _snapshot(68), 0)
    assert pos.trailing_activated is True

    await mon._check_position(pos, _snapshot(83), 0)
    assert not calls
    assert pos.max_favorable_price_cents == 83

    await mon._check_position(pos, _snapshot(82), 0)
    assert not calls

    decision = await mon._check_position(pos, _snapshot(81), 0)
    assert decision is not None
    assert decision.reason.value == "trail"
    assert calls == [(decision.reason, 81, None)]


@pytest.mark.asyncio
async def test_hard_lock_fast_path_subscription_and_emit_do_not_require_poll_loop(monkeypatch):
    monkeypatch.setenv("MERID_HARD_LOCK_FAST_PATH", "1")
    monkeypatch.setenv("MERID_HARD_PROFIT_LOCK_ENABLED", "1")
    monkeypatch.setenv("MERID_FAV_LOCK_GAIN_CENTS", "5")

    from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store

    store = get_kalshi_market_state_store()
    subscriptions = []
    monkeypatch.setattr(
        store,
        "subscribe_to_updates",
        lambda ticker, callback: subscriptions.append((ticker, callback)),
    )

    mon = _monitor()
    mon._loop = asyncio.get_running_loop()
    pos = _position()
    mon.upsert_position(pos, caller="rest_sync")

    assert mon._task is None
    assert any(ticker == MARKET for ticker, _ in subscriptions)

    calls = []

    def _capture(position, reason, price, contracts_to_close=None):
        calls.append((reason, price, contracts_to_close))

    mon._exit_intent_callback = _capture
    snapshot = _snapshot(83)
    monkeypatch.setattr(mon, "_get_exit_price_snapshot", lambda state, side, ticker: snapshot)

    mon._on_hard_lock_market_update(MARKET, object())
    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.01)

    assert calls and calls[0][0].value == "hard_profit_lock"
    assert calls[0][1] == 83
    assert pos.hard_lock_pending is not None
    assert pos.hard_lock_pending["threshold_cents"] == 75.0


@pytest.mark.asyncio
async def test_untrusted_hard_lock_latch_schedules_recovery_without_poll_loop(monkeypatch):
    monkeypatch.setenv("MERID_HARD_LOCK_FAST_PATH", "1")
    monkeypatch.setenv("MERID_HARD_PROFIT_LOCK_ENABLED", "1")

    mon = _monitor()
    mon._loop = asyncio.get_running_loop()
    pos = _position()
    mon.upsert_position(pos, caller="position_cache")

    calls = []

    def _capture(position, reason, price, contracts_to_close=None):
        calls.append((reason, price, contracts_to_close))

    mon._exit_intent_callback = _capture
    untrusted = replace(_snapshot(83), executable=False, data_quality="DEGRADED")
    trusted = _snapshot(83)
    monkeypatch.setattr(mon, "_get_exit_price_snapshot", lambda state, side, ticker: untrusted)

    async def _recovered_quote(position):
        return trusted

    monkeypatch.setattr(mon, "_hard_lock_quote_recovery", _recovered_quote)

    mon._on_hard_lock_market_update(MARKET, object())
    assert pos.hard_lock_pending is not None
    assert pos.hard_lock_pending["trusted_at_latch"] is False

    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.01)

    assert calls and calls[0][0].value == "hard_profit_lock"
    assert calls[0][1] == 83
