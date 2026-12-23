"""Regression tests for the 2026-12-21 risk/sizing audit.

Covers the price-aware equal-dollar-loss sizing contract, probe-floor sizing,
canary price-tier caps, live-position counting, and first-class resolution of
position-count safety limits.
"""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from merid.prediction.unified_sizing import (
    compute_order_size,
    risk_scaled_contracts_for_price,
)


def test_risk_scaled_contracts_are_price_inverse_and_grid_rounded():
    """Equal dollar risk means cheap entries get more contracts, expensive fewer."""
    cheap = risk_scaled_contracts_for_price(25, fee_cents=1.3125, loss_budget_cents=50)
    mid = risk_scaled_contracts_for_price(50, fee_cents=1.75, loss_budget_cents=50)
    expensive = risk_scaled_contracts_for_price(90, fee_cents=0.63, loss_budget_cents=50)

    assert cheap == pytest.approx(1.90)
    assert mid == pytest.approx(0.96)
    assert expensive == pytest.approx(0.55)
    assert cheap > mid > expensive


def test_risk_scaled_contracts_never_exceeds_lane_cap():
    assert risk_scaled_contracts_for_price(
        25,
        fee_cents=0.0,
        max_contracts=1.0,
        loss_budget_cents=50,
    ) == pytest.approx(1.0)


def test_kelly_max_contracts_env_cannot_raise_audited_ceiling(monkeypatch):
    """Kelly env configuration may lower but never resurrect the retired 11ct ceiling."""
    import merid.prediction.unified_sizing as us

    monkeypatch.setenv("MERID_KELLY_SIZING_MAX_CONTRACTS", "11")
    assert us._kelly_sizing_max_contracts() == pytest.approx(6.0)

    monkeypatch.setenv("MERID_KELLY_SIZING_MAX_CONTRACTS", "3.5")
    assert us._kelly_sizing_max_contracts() == pytest.approx(3.5)

    monkeypatch.setenv("MERID_KELLY_SIZING_MAX_CONTRACTS", "not-a-number")
    assert us._kelly_sizing_max_contracts() == pytest.approx(6.0)


def test_canary_caps_are_price_tiered(monkeypatch):
    from merid.prediction.agent_grid_15m import _canary_lane_max_contracts

    monkeypatch.setenv("MERID_CANARY_LANE_MAX_CONTRACTS", "1")
    monkeypatch.setenv("MERID_CANARY_CHEAP_MAX_CONTRACTS", "2")
    monkeypatch.setenv("MERID_CANARY_CHEAP_2CT_ENABLED", "1")

    assert _canary_lane_max_contracts(50) == pytest.approx(1.0)
    assert _canary_lane_max_contracts(25) == pytest.approx(2.0)

    # The cheap tier is independently lowerable; it must not leak into
    # expensive entries.
    monkeypatch.setenv("MERID_CANARY_CHEAP_MAX_CONTRACTS", "1")
    assert _canary_lane_max_contracts(25) == pytest.approx(1.0)
    assert _canary_lane_max_contracts(50) == pytest.approx(1.0)

    # A lower cheap-tier value is a ceiling too; it must not be masked by the
    # ordinary lane ceiling.
    monkeypatch.setenv("MERID_CANARY_CHEAP_MAX_CONTRACTS", "0.5")
    assert _canary_lane_max_contracts(25) == pytest.approx(0.5)
    assert _canary_lane_max_contracts(50) == pytest.approx(1.0)


class _EmptyAllocator:
    def sync_with_position_cache(self):
        return 0

    def get_total_exposure(self):
        return 0.0

    def get_slot_count(self):
        return 0

    def get_slots_by_asset(self, asset):
        return []


def _isolate_compute_order_size(monkeypatch):
    import merid.prediction.unified_sizing as us
    import merid.risk.global_slot_allocator as gsa
    from merid.event_venues.kalshi import shard_funding as sf

    monkeypatch.setattr(us, "_is_dynamic_sizing_enabled", lambda: False)
    monkeypatch.setattr(us, "_get_max_contracts_per_asset", lambda asset: 6)
    monkeypatch.setattr(gsa, "get_fixed_exposure_cap_usd", lambda: 2.50)
    monkeypatch.setattr(gsa, "get_max_contracts_per_order", lambda: 6)
    monkeypatch.setattr(gsa, "get_global_slot_allocator", lambda: _EmptyAllocator())
    monkeypatch.setattr(sf, "last_result", lambda: None)
    monkeypatch.setenv("MERID_DISABLE_LOSS_CAP", "1")
    monkeypatch.setenv("MERID_STRIP_CONC_MAX_SAME_SIDE_USD", "0")
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "1")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")
    # 2026-12-23: the loss budget is equity-scaled in production
    # (equity x pct clamped to [floor, ceiling]).  These tests predate the
    # scaling and assert the 50c math specifically; pinning the ceiling at
    # 50c reproduces that contract exactly since every scenario's scaled
    # budget exceeds it.
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_FLOOR_CENTS", "50")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CEILING_CENTS", "50")
    monkeypatch.setenv("MERID_KELLY_DR_KELLY_ENABLED", "0")


def test_compute_order_size_enforces_loss_budget_without_model_prob(monkeypatch):
    """The central sizing authority cannot be bypassed by direct/router orders."""
    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")

    count, notional, metadata = compute_order_size(
        bankroll_usd=Decimal("100.00"),
        price_cents=90,
        asset="BTC",
        model_prob=None,
        side="yes",
        liquidity_role="taker",
    )

    assert count == pytest.approx(0.55)
    assert notional == pytest.approx(Decimal("0.495"))
    assert metadata["risk_scaled_applied"] is True
    assert metadata["risk_scaled_max_contracts"] == pytest.approx(0.55)


def test_negative_edge_probe_floor_is_price_aware_not_one_contract(monkeypatch):
    """A 94c probe must risk about 50c, not a fixed 94c one-contract loss."""
    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "1")
    monkeypatch.setenv("MERID_KELLY_SIZING_MAX_CONTRACTS", "6")
    monkeypatch.setenv("MERID_KELLY_SIZING_MIN_CONTRACTS", "0.25")

    floor = risk_scaled_contracts_for_price(
        94,
        fee_cents=0.60,
        max_contracts=1.0,
        loss_budget_cents=50,
    )
    assert floor == pytest.approx(0.52)

    count, notional, metadata = compute_order_size(
        bankroll_usd=Decimal("20.64"),
        price_cents=94,
        asset="BTC",
        model_prob=0.94,  # below the ~94.6c all-in cost: non-positive edge
        confidence=Decimal("0.5"),
        consider_fee_impact=True,
        estimated_fee_cents=0.60,
        side="yes",
        kelly_reject_on_no_edge=False,
        kelly_no_edge_floor_contracts=floor,
        liquidity_role="taker",
    )

    assert count == pytest.approx(0.52)
    assert notional == pytest.approx(Decimal("0.4888"))
    assert metadata["kelly_sizing_applied"] is True
    assert metadata["risk_scaled_max_contracts"] == pytest.approx(0.52)


def test_positive_edge_probe_floor_cannot_exceed_loss_budget(monkeypatch):
    """The anti-inversion floor may lift tiny positive Kelly only to equal-risk size."""
    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "1")
    monkeypatch.setenv("MERID_KELLY_SIZING_MAX_CONTRACTS", "6")
    monkeypatch.setenv("MERID_KELLY_SIZING_MIN_CONTRACTS", "0.25")

    floor = risk_scaled_contracts_for_price(
        94,
        fee_cents=0.60,
        max_contracts=1.0,
        loss_budget_cents=50,
    )
    count, notional, metadata = compute_order_size(
        bankroll_usd=Decimal("20.64"),
        price_cents=94,
        asset="BTC",
        model_prob=0.947,  # barely positive versus ~94.6c all-in cost
        confidence=Decimal("0.5"),
        consider_fee_impact=True,
        estimated_fee_cents=0.60,
        side="yes",
        kelly_reject_on_no_edge=False,
        kelly_no_edge_floor_contracts=floor,
        liquidity_role="taker",
    )

    assert count == pytest.approx(0.52)
    assert notional == pytest.approx(Decimal("0.4888"))
    assert count <= metadata["risk_scaled_max_contracts"] + 1e-9


def test_kelly_sizes_against_equity_not_declining_free_cash(monkeypatch):
    """Open positions consume shard cash, but they do not reduce total wealth.

    Kelly fractions must therefore apply to account equity.  The free shard
    balance remains a separate collateral feasibility cap.
    """
    import merid.prediction.unified_sizing as us
    from merid.event_venues.kalshi import shard_funding as sf

    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "1")
    monkeypatch.setenv("MERID_KELLY_SIZING_MAX_CONTRACTS", "6")
    monkeypatch.setenv("MERID_KELLY_SIZING_MIN_CONTRACTS", "0.25")
    monkeypatch.setattr(us, "calculate_kelly_fraction", lambda **kwargs: 0.02)
    monkeypatch.setattr(
        sf,
        "last_result",
        lambda: SimpleNamespace(
            shard_balances={2: Decimal("10.00")},
            trading_shard=2,
        ),
    )

    count, notional, metadata = compute_order_size(
        bankroll_usd=Decimal("20.00"),
        price_cents=25,
        asset="BTC",
        model_prob=0.55,
        confidence=Decimal("0.5"),
        consider_fee_impact=True,
        estimated_fee_cents=1.3125,
        side="yes",
        liquidity_role="taker",
    )

    # 2% x $20 equity = $0.40 Kelly spend; at a 26.3125c all-in cost this is
    # 1.52ct.  Using the $10 free-cash balance as the Kelly base would halve it.
    assert count == pytest.approx(1.52)
    assert notional == pytest.approx(Decimal("0.38"))
    assert metadata["kelly_bankroll_basis_usd"] == pytest.approx(20.0)
    assert metadata["spendable_cash_usd"] == pytest.approx(10.0)


def test_same_side_strip_cap_uses_equity_not_declining_free_cash(monkeypatch):
    """The correlation budget must not recursively tighten as positions open."""
    import merid.prediction.directional_regime as dr
    from merid.event_venues.kalshi import shard_funding as sf

    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")
    monkeypatch.setattr(dr, "strip_same_side_cap_frac", lambda: 0.10)
    monkeypatch.setattr(dr, "open_same_side_cost_usd", lambda side: 1.50)
    monkeypatch.setattr(
        sf,
        "last_result",
        lambda: SimpleNamespace(
            shard_balances={2: Decimal("10.00")},
            trading_shard=2,
        ),
    )

    count, notional, metadata = compute_order_size(
        bankroll_usd=Decimal("20.00"),
        price_cents=50,
        asset="BTC",
        model_prob=None,
        side="yes",
        liquidity_role="taker",
    )

    # 10% x $20 equity = $2.00 same-side budget.  With $1.50 already open the
    # remaining $0.50 still admits the 0.96ct equal-dollar-risk size.  A free-
    # cash base would instead use 10% x $10 = $1.00 and reject outright.
    assert count == pytest.approx(0.96)
    assert notional == pytest.approx(Decimal("0.48"))
    assert metadata["spendable_cash_usd"] == pytest.approx(10.0)


def test_same_side_strip_cap_is_premium_exposure_not_fee_inclusive_loss(monkeypatch):
    """Open and candidate strip cost must use the same premium-only unit."""
    import merid.prediction.directional_regime as dr

    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "0")
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")
    monkeypatch.setattr(dr, "strip_same_side_cap_frac", lambda: 0.10)
    monkeypatch.setattr(dr, "open_same_side_cost_usd", lambda side: 1.50)

    count, _, metadata = compute_order_size(
        bankroll_usd=Decimal("20.00"),
        price_cents=50,
        asset="BTC",
        model_prob=None,
        side="yes",
        liquidity_role="taker",
    )

    # 10% x $20 = $2.00; with $1.50 already open there is exactly $0.50 of
    # premium room.  At a 50c premium that is 1.00ct.  Using the 51.75c
    # fee-inclusive loss unit here would clamp to 0.96ct and mix two different
    # risk concepts inside one correlation cap.
    assert count == pytest.approx(1.0)
    assert metadata.get("reason") != "strip_same_side_cap"


def test_live_position_partition_excludes_zero_and_expired_rows(monkeypatch):
    from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker
    from merid.prediction.agent_grid_15m import _partition_live_positions_for_limits

    monkeypatch.setenv("MERID_SLOT_EXPIRY_BUFFER_SECONDS", "15")
    btc = "KXBTC15M-26DEC211200-00"
    xrp = "KXXRP15M-26DEC211200-00"
    sol = "KXSOL15M-26DEC211200-00"
    expiry = parse_expiry_from_ticker(btc)
    positions = {
        btc: SimpleNamespace(contracts=1.0),
        xrp: SimpleNamespace(contracts=0.5),
        sol: SimpleNamespace(contracts=0.0),
    }

    active, asset_positions, open_positions = _partition_live_positions_for_limits(
        positions,
        "BTC",
        btc,
        now_ts=expiry + 10,
    )
    assert set(active) == {btc, xrp}
    assert set(asset_positions) == {btc}
    assert set(open_positions) == {btc}

    active, asset_positions, open_positions = _partition_live_positions_for_limits(
        positions,
        "BTC",
        btc,
        now_ts=expiry + 16,
    )
    assert active == {}
    assert asset_positions == {}
    assert open_positions == {}


def test_position_count_limits_are_live_config_schema_keys():
    from merid.config.live_config import _ENV_OVERRIDES

    assert "MERID_MAX_POSITIONS_PER_ASSET" in _ENV_OVERRIDES
    assert "MERID_MAX_CONCURRENT_POSITIONS" in _ENV_OVERRIDES
    assert _ENV_OVERRIDES["MERID_MAX_POSITIONS_PER_ASSET"].is_safety_limit
    assert _ENV_OVERRIDES["MERID_MAX_CONCURRENT_POSITIONS"].is_safety_limit


def test_global_slot_allocator_enforces_concurrent_cardinality_at_router_chokepoint():
    """Agent-grid counting is upstream policy; the allocator must enforce it too."""
    from merid.risk.global_slot_allocator import AllocationRequest, GlobalSlotAllocator

    allocator = GlobalSlotAllocator()
    allocator.max_exposure_usd = 100.0
    allocator.min_entry_cents = 1
    allocator.max_entry_cents = 99
    allocator.max_contracts_per_order = 6
    allocator.max_positions_per_asset = 1
    allocator.max_concurrent_positions = 2

    def _request(asset: str) -> AllocationRequest:
        return AllocationRequest(
            agent_id=f"{asset}_15M",
            asset=asset,
            ticker=f"KX{asset}15M-TEST",
            entry_price_cents=50,
            edge_pct=1.0,
            spread_cents=1,
            count=0.10,
        )

    assert allocator.request_allocation(_request("BTC"))[0] is True
    assert allocator.request_allocation(_request("ETH"))[0] is True
    allowed, reason, slot_id = allocator.request_allocation(_request("SOL"))

    assert allowed is False
    assert slot_id is None
    assert "Global concurrent position limit" in reason


def _calibrated_unified_risk_manager():
    from merid.risk.unified_risk_manager import UnifiedRiskManager

    manager = UnifiedRiskManager()
    manager.calibrate_from_balance(100000)  # $1,000: bankroll caps do not bind
    return manager


def test_unified_risk_manager_enforces_loss_budget_at_router_chokepoint(monkeypatch):
    """A direct/resubmitted router intent cannot bypass the 50c loss budget."""
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "1")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")
    manager = _calibrated_unified_risk_manager()

    allowed, reason = manager.check_order(
        ticker="KXBTC15M-26DEC211200-00",
        contracts=1.0,
        price_cents=90,
        category="crypto",
        underlying="BTC",
        liquidity_role="taker",
    )
    assert allowed is False
    assert "PER_TRADE_LOSS_BUDGET" in reason

    allowed, reason = manager.check_order(
        ticker="KXBTC15M-26DEC211200-00",
        contracts=0.55,
        price_cents=90,
        category="crypto",
        underlying="BTC",
        liquidity_role="taker",
    )
    assert allowed is True, reason


def test_unified_risk_manager_loss_budget_is_fee_role_aware(monkeypatch):
    """A 50c maker contract risks exactly 50c; the same taker risks 51.75c."""
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "1")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")
    manager = _calibrated_unified_risk_manager()

    allowed, reason = manager.check_order(
        ticker="KXETH15M-26DEC211200-00",
        contracts=1.0,
        price_cents=50,
        category="crypto",
        underlying="ETH",
        liquidity_role="taker",
    )
    assert allowed is False
    assert "PER_TRADE_LOSS_BUDGET" in reason

    allowed, reason = manager.check_order(
        ticker="KXETH15M-26DEC211200-00",
        contracts=1.0,
        price_cents=50,
        category="crypto",
        underlying="ETH",
        liquidity_role="maker",
    )
    assert allowed is True, reason


def test_unified_risk_total_cap_uses_rehydrated_position_cache_after_restart(monkeypatch):
    """A process restart must not make the independent total cap forget open risk."""
    from merid.risk.unified_risk_manager import UnifiedRiskManager
    import merid.event_venues.kalshi.position_cache as pc
    import merid.event_venues.kalshi.market_filter as mf

    UnifiedRiskManager.reset_for_tests()
    future_expiry = 4_000_000_000  # far future: the row is live exposure
    monkeypatch.setattr(mf, "parse_expiry_from_ticker", lambda ticker: future_expiry)
    fake_position = SimpleNamespace(
        quantity_cc=100,
        contracts=Decimal("1"),
        avg_price_cents=90,
        entry_price_cost_usd=Decimal("2.00"),
        notional_usd=Decimal("2.00"),
    )
    fake_cache = SimpleNamespace(
        get_all_positions=lambda validate_freshness=True: {
            "KXBTC15M-FUTURE-00": fake_position
        }
    )
    monkeypatch.setattr(pc, "get_position_cache", lambda: fake_cache)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "2.50")
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "0")

    manager = UnifiedRiskManager()
    manager.calibrate_from_balance(100000)  # $1,000: only the fixed cap binds
    assert manager._total_exposure_usd == pytest.approx(0.0)  # restart-local state

    allowed, reason = manager.check_order(
        ticker="KXETH15M-FUTURE-00",
        contracts=1.0,
        price_cents=90,
        category="crypto",
        underlying="ETH",
        liquidity_role="taker",
    )

    assert allowed is False
    assert "TOTAL_EXPOSURE" in reason or "CATEGORY_CAP" in reason
    UnifiedRiskManager.reset_for_tests()


def test_unified_risk_releases_entry_cost_basis_not_exit_proceeds():
    """Profitable exits must not over-release exposure belonging to other positions."""
    manager = _calibrated_unified_risk_manager()

    manager.record_fill(
        ticker="KXBTC15M-26DEC211200-00",
        contracts=1.0,
        price_cents=25,
        category="crypto",
        underlying="BTC",
    )
    manager.record_fill(
        ticker="KXETH15M-26DEC211200-00",
        contracts=1.0,
        price_cents=50,
        category="crypto",
        underlying="ETH",
    )
    manager.release(
        ticker="KXBTC15M-26DEC211200-00",
        contracts=1.0,
        price_cents=90,
        category="crypto",
        underlying="BTC",
    )

    assert manager._total_exposure_usd == pytest.approx(0.50)
    assert manager._category_exposure["crypto"] == pytest.approx(0.50)
    assert manager._correlated_exposure["ETH"] == pytest.approx(0.50)
    assert manager._correlated_exposure["BTC"] == pytest.approx(0.0)


def test_loss_throttle_daily_cap_uses_per_trade_loss_budget_not_aggregate_cap(monkeypatch):
    """Dormant loss brakes must align with 3x the 50c entry budget if re-enabled."""
    monkeypatch.setenv("MERID_LOSS_BRAKES_ENABLED", "1")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")
    manager = _calibrated_unified_risk_manager()
    manager._bankroll_usd = 20.0
    manager._weekly_loss_usd = 0.0

    manager._daily_loss_usd = 1.49
    assert manager.get_loss_adjusted_size_scale() > 0.0

    manager._daily_loss_usd = 1.50
    assert manager.get_loss_adjusted_size_scale() == 0.0


def test_stake_cap_fraction_prefers_equity_key_and_legacy_alias(monkeypatch):
    from merid.event_venues.kalshi.order_router import _stake_at_risk_cap_fraction

    monkeypatch.setenv("MERID_MAX_STAKE_PCT_EQUITY", "0.025")
    monkeypatch.setenv("MERID_MAX_STAKE_PCT_SHARD_CASH", "0.90")
    assert _stake_at_risk_cap_fraction() == 0.025

    monkeypatch.delenv("MERID_MAX_STAKE_PCT_EQUITY")
    assert _stake_at_risk_cap_fraction() == 0.90

    monkeypatch.delenv("MERID_MAX_STAKE_PCT_SHARD_CASH")
    assert _stake_at_risk_cap_fraction() == 0.35


def test_available_cash_not_equity_bounds_entry_collateral(monkeypatch):
    """Open-position equity cannot be recycled as collateral for the next entry."""
    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")

    count, notional, metadata = compute_order_size(
        bankroll_usd=Decimal("20.00"),
        available_cash_usd=Decimal("0.40"),
        price_cents=25,
        asset="BTC",
        model_prob=None,
        side="yes",
        liquidity_role="taker",
    )

    # Equal-dollar-risk sizing alone would admit 1.90ct, but only $0.40 of
    # collateral cash is spendable.  On the centi-contract grid, 1.52ct costs
    # $0.38 premium plus about $0.01995 taker fees; 1.53ct exceeds the cash.
    assert count == pytest.approx(1.52)
    assert notional == pytest.approx(Decimal("0.38"))
    assert metadata["available_cash_usd"] == pytest.approx(0.40)
    assert metadata["spendable_cash_usd"] == pytest.approx(0.40)


def test_available_cash_shard_cache_can_only_tighten_collateral_fit(monkeypatch):
    """The exchange-shard cache is an additional ceiling, never a cash override."""
    from merid.event_venues.kalshi import shard_funding as sf

    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")
    monkeypatch.setattr(
        sf,
        "last_result",
        lambda: SimpleNamespace(
            shard_balances={2: Decimal("0.30")},
            trading_shard=2,
        ),
    )

    count, notional, metadata = compute_order_size(
        bankroll_usd=Decimal("20.00"),
        available_cash_usd=Decimal("0.40"),
        price_cents=25,
        asset="BTC",
        model_prob=None,
        side="yes",
        liquidity_role="taker",
    )

    # 1.14ct costs $0.285 premium plus about $0.01498 taker fees; the shard
    # cache's $0.30 balance binds below the account-wide $0.40 available cash.
    assert count == pytest.approx(1.14)
    assert notional == pytest.approx(Decimal("0.285"))
    assert metadata["available_cash_usd"] == pytest.approx(0.40)
    assert metadata["spendable_cash_usd"] == pytest.approx(0.30)


@pytest.mark.parametrize(
    "side,action,wire_price,expected_cost",
    [
        ("yes", "buy", 10.0, 0.10),
        ("no", "buy", 10.0, 0.10),
        ("yes", "sell", 10.0, 0.90),  # SELL_YES@10 acquires NO at 90c
        ("no", "sell", 10.0, 0.90),   # SELL_NO@10 acquires YES at 90c
    ],
)
def test_strip_cost_uses_held_outcome_complement_for_cross_lots(
    side, action, wire_price, expected_cost
):
    """Cross-leg wire prices must not understate acquired inventory cost."""
    from merid.loop_15m import _strip_cost_usd_from_result

    result = SimpleNamespace(
        fill={
            "side": side,
            "action": action,
            "price_cents": wire_price,
            "requested_count_fp": "1.0",
            "count_fp": "0.0",
            "remaining_count_fp": "1.0",
        }
    )
    assert _strip_cost_usd_from_result(result, wire_price, 1.0) == pytest.approx(expected_cost)


@pytest.mark.parametrize(
    "side,action,wire_price,expected_held_side,expected_cost_cents",
    [
        ("yes", "buy", 10.0, "yes", 10.0),
        ("no", "buy", 10.0, "no", 10.0),
        ("yes", "sell", 10.0, "no", 90.0),
        ("no", "sell", 10.0, "yes", 90.0),
        ("SELL_YES", "sell", 10.0, "no", 90.0),
        ("SELL_NO", "sell", 10.0, "yes", 90.0),
    ],
)
def test_router_cross_leg_inventory_semantics(
    side, action, wire_price, expected_held_side, expected_cost_cents
):
    """Cross-leg entries acquire the complement outcome at complement cost."""
    from merid.event_venues.kalshi.order_router import (
        _entry_held_outcome_price_cents,
        _held_outcome_side_for_sizing,
    )

    intent = SimpleNamespace(side=side, action=action)
    assert _held_outcome_side_for_sizing(side, action) == expected_held_side
    assert _entry_held_outcome_price_cents(intent, wire_price) == pytest.approx(
        expected_cost_cents
    )


def test_filter_position_map_live_for_risk_preserves_live_rows_and_drops_expired(monkeypatch):
    """Expired cache rows must not consume cardinality; unparseable rows fail closed."""
    import merid.event_venues.kalshi.order_router as orm
    from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker

    live_ticker = "KXBTC15M-26DEC211200-00"
    expiry = parse_expiry_from_ticker(live_ticker)
    live_pos = SimpleNamespace(contracts=1.0)
    expired_pos = SimpleNamespace(contracts=1.0)
    unknown_pos = SimpleNamespace(contracts=1.0)
    zero_pos = SimpleNamespace(contracts=0.0)

    class _Clock:
        @staticmethod
        def time():
            return expiry + 10.0

    monkeypatch.setattr(orm, "_time", _Clock())
    rows = {
        live_ticker: live_pos,
        "KXETH15M-26DEC211200-00": expired_pos,
        "UNPARSEABLE": unknown_pos,
        "KXSOL15M-26DEC211200-00": zero_pos,
    }

    # KXETH shares the same nominal expiry as the live BTC row in this fixture;
    # move the clock just beyond the buffer to verify only genuinely live rows
    # and fail-closed unparseable rows remain.
    filtered = orm._filter_position_map_live_for_risk(rows)
    assert set(filtered) == {
        live_ticker,
        "KXETH15M-26DEC211200-00",
        "UNPARSEABLE",
    }

    class _ExpiredClock:
        @staticmethod
        def time():
            return expiry + 16.0

    monkeypatch.setattr(orm, "_time", _ExpiredClock())
    filtered = orm._filter_position_map_live_for_risk(rows)
    assert set(filtered) == {"UNPARSEABLE"}


def test_unified_risk_cross_leg_entry_must_record_not_release():
    """Guard the accounting invariant this audit depends on.

    The router-owned integration path is hard to invoke in a unit test, but the
    economic invariant is simple: a SELL_YES cross-leg entry is risk-opening
    inventory, while only a canonically classified exit may release exposure.
    """
    from merid.event_venues.kalshi.order_router import (
        _entry_held_outcome_price_cents,
        _held_outcome_side_for_sizing,
    )

    intent = SimpleNamespace(side="SELL_YES", action="sell", price_cents=10.0)
    assert _held_outcome_side_for_sizing(intent.side, intent.action) == "no"
    assert _entry_held_outcome_price_cents(intent, intent.price_cents) == pytest.approx(90.0)


def test_live_position_partition_counts_negative_legacy_no_inventory():
    """Cardinality is position magnitude, not signed YES exposure."""
    from merid.prediction.agent_grid_15m import _partition_live_positions_for_limits

    btc = "KXBTC15M-TEST-NEGATIVE-NO"
    positions = {btc: SimpleNamespace(contracts=-0.50)}

    active, asset_positions, open_positions = _partition_live_positions_for_limits(
        positions,
        "BTC",
        btc,
    )

    assert set(active) == {btc}
    assert set(asset_positions) == {btc}
    assert set(open_positions) == {btc}


def test_allocator_reconstructs_negative_legacy_position_at_fail_closed_cost(monkeypatch):
    """Restart reconstruction must not forget negative NO rows or under-price unknown cost."""
    import merid.event_venues.kalshi.position_cache as pc
    from merid.risk.global_slot_allocator import GlobalSlotAllocator

    ticker = "KXBTC15M-TEST-UNKNOWN-COST"
    position = SimpleNamespace(
        market_id=ticker,
        agent_id="BTC_15M",
        contracts=-1.0,
        avg_price_cents=None,
        notional_usd=0,
        entry_price_cost_usd=0,
    )
    cache = SimpleNamespace(
        get_all_positions=lambda validate_freshness=False: [position]
    )
    monkeypatch.setattr(pc, "get_position_cache", lambda: cache)

    allocator = GlobalSlotAllocator()
    allocator.max_exposure_usd = 10.0
    changed = allocator.sync_with_position_cache()

    assert changed == 1
    assert allocator.get_slot_count() == 1
    assert allocator.get_total_exposure() == pytest.approx(0.99)


def test_unified_risk_snapshot_counts_negative_rows_and_unknown_cost_fail_closed(monkeypatch):
    """The independent restart floor uses magnitude and worst-case cost, never zero risk."""
    import merid.event_venues.kalshi.market_filter as mf
    import merid.event_venues.kalshi.position_cache as pc
    from merid.risk.unified_risk_manager import UnifiedRiskManager

    monkeypatch.setattr(mf, "parse_expiry_from_ticker", lambda ticker: 4_000_000_000)
    position = SimpleNamespace(
        quantity_cc=0,
        contracts=-1.0,
        avg_price_cents=None,
        notional_usd=0,
    )
    cache = SimpleNamespace(
        get_all_positions=lambda validate_freshness=False: {"KXBTC15M-FUTURE-00": position}
    )
    monkeypatch.setattr(pc, "get_position_cache", lambda: cache)

    manager = UnifiedRiskManager()
    snapshot = manager._position_cache_exposure_snapshot()

    assert snapshot is not None
    assert snapshot["positions"] == 1
    assert snapshot["total_usd"] == pytest.approx(0.99)
    assert snapshot["correlated_usd"]["BTC"] == pytest.approx(0.99)


def test_unified_risk_snapshot_malformed_live_row_is_fail_closed(monkeypatch):
    """A malformed cache row cannot be treated as zero restart exposure."""
    import merid.event_venues.kalshi.market_filter as mf
    import merid.event_venues.kalshi.position_cache as pc
    from merid.risk.unified_risk_manager import UnifiedRiskManager

    monkeypatch.setattr(mf, "parse_expiry_from_ticker", lambda ticker: 4_000_000_000)
    malformed = SimpleNamespace(quantity_cc=0, contracts=object())
    cache = SimpleNamespace(
        get_all_positions=lambda validate_freshness=False: {"KXBTC15M-FUTURE-00": malformed}
    )
    monkeypatch.setattr(pc, "get_position_cache", lambda: cache)

    manager = UnifiedRiskManager()
    assert manager._position_cache_exposure_snapshot() is None


def test_open_same_side_cost_read_failure_is_fail_closed(monkeypatch):
    """Correlation-state corruption is unknown exposure, not zero exposure."""
    import math

    import merid.prediction.directional_regime as dr

    monkeypatch.setattr(dr, "throttle_enabled", lambda: True)
    def _raise_state(force=False):
        raise RuntimeError("corrupt throttle state")
    monkeypatch.setattr(dr, "_load_throttle_state", _raise_state)

    assert math.isinf(dr.open_same_side_cost_usd("yes"))


def test_same_side_strip_cap_evaluation_error_rejects_fail_closed(monkeypatch):
    """A broken correlation control cannot be bypassed as zero-size impact."""
    import merid.prediction.directional_regime as dr

    _isolate_compute_order_size(monkeypatch)
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")
    monkeypatch.setattr(dr, "strip_same_side_cap_frac", lambda: 0.10)
    def _raise_open_cost(side):
        raise RuntimeError("strip state unavailable")
    monkeypatch.setattr(dr, "open_same_side_cost_usd", _raise_open_cost)

    count, _, metadata = compute_order_size(
        bankroll_usd=Decimal("20.00"),
        price_cents=50,
        asset="BTC",
        model_prob=None,
        side="yes",
        liquidity_role="taker",
    )

    assert count == 0.0
    # directional_regime.open_same_side_cost_usd itself converts state read
    # failure into unbounded exposure, so the cap rejection is the contract;
    # any lower-level evaluation exception must likewise fail closed.
    assert metadata["reason"] in {"strip_same_side_cap", "strip_same_side_cap_error"}


def test_core_settings_fixed_cap_aliases_cannot_raise_production_ceiling(monkeypatch):
    """The legacy core settings fallback must not remain at the obsolete $11 cap."""
    import core.settings as core_settings

    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "11.00")
    monkeypatch.delenv("FIXED_EXPOSURE_CAP_USD", raising=False)
    assert core_settings._resolve_fixed_exposure_cap_usd() == pytest.approx(2.50)

    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "1.25")
    monkeypatch.setenv("FIXED_EXPOSURE_CAP_USD", "11.00")
    assert core_settings._resolve_fixed_exposure_cap_usd() == pytest.approx(1.25)


def test_portfolio_risk_monitor_uses_current_fixed_exposure_cap(monkeypatch):
    """Portfolio defense-in-depth must trip at $2.50, not the stale $11 fallback."""
    from datetime import datetime, timezone

    import merid.event_venues.kalshi.bankroll_service_v2 as bankroll_service
    from merid.prediction.portfolio_risk_agent import (
        PortfolioRiskAgent,
        PortfolioRiskConfig,
        PortfolioSnapshot,
    )

    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "11.00")
    monkeypatch.setattr(
        bankroll_service,
        "get_equity_for_risk_calc_sync",
        lambda: 20.0,
    )
    agent = PortfolioRiskAgent(PortfolioRiskConfig())
    snapshot = PortfolioSnapshot(
        timestamp=datetime.now(timezone.utc),
        total_notional_usd=Decimal("2.51"),
        notional_per_asset={"BTC": Decimal("2.51")},
    )

    breaches = agent._check_limits(snapshot)

    assert any("Total notional" in breach for breach in breaches)
    assert any("BTC notional" in breach for breach in breaches)


def test_unified_risk_config_cannot_restore_obsolete_eleven_dollar_cap(monkeypatch):
    """The independent risk manager's configured cap follows the same one-way ceiling."""
    from merid.risk.unified_risk_manager import UnifiedRiskManager

    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "11.00")
    manager = UnifiedRiskManager()
    limits = manager._load_config()

    assert limits.fixed_exposure_cap_usd == pytest.approx(2.50)


def test_entry_price_band_is_lane_exclusive_not_canonical_fallback(monkeypatch):
    """A lane order inside the generic 25-80c collar is still invalid outside its lane."""
    from merid.risk.global_slot_allocator import entry_price_band_cents

    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_LO", "90")
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_HI", "96")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_LO", "90")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_HI", "96")

    assert entry_price_band_cents(None) == (25, 80)
    assert entry_price_band_cents("pinned_fav") == (90, 96)


def test_allocation_request_enforces_lane_band_exclusively(monkeypatch):
    """Lane containment must reject both directions of band violation."""
    from merid.risk.global_slot_allocator import AllocationRequest

    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_LO", "90")
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_HI", "96")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_LO", "90")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_HI", "96")

    base = dict(
        agent_id="BTC_15M",
        asset="BTC",
        ticker="KXBTC15M-TEST",
        edge_pct=1.0,
        spread_cents=1,
        count=0.10,
    )

    AllocationRequest(entry_price_cents=94, decision_lane="pinned_fav", **base)
    with pytest.raises(ValueError, match="outside allowed range"):
        AllocationRequest(entry_price_cents=50, decision_lane="pinned_fav", **base)
    with pytest.raises(ValueError, match="outside allowed range"):
        AllocationRequest(entry_price_cents=97, decision_lane="pinned_fav", **base)

    AllocationRequest(entry_price_cents=50, decision_lane=None, **base)
    with pytest.raises(ValueError, match="outside allowed range"):
        AllocationRequest(entry_price_cents=90, decision_lane=None, **base)


def test_allocator_entry_lane_fallback_preserves_unknown_lane_for_fail_closed():
    from merid.risk.profiles.global_allocator import _effective_decision_lane

    assert _effective_decision_lane(SimpleNamespace(
        decision_lane=None,
        entry_lane="settlement_convergence",
    )) == "settlement_convergence"
    assert _effective_decision_lane(SimpleNamespace(
        decision_lane=None,
        entry_lane="pinned_fav",
    )) == "pinned_fav"
    assert _effective_decision_lane(SimpleNamespace(
        decision_lane=None,
        entry_lane="typo_or_unknown_lane",
    )) == "typo_or_unknown_lane"
    assert _effective_decision_lane(SimpleNamespace(
        decision_lane="window_quota",
        entry_lane="pinned_fav",
    )) == "window_quota"


def test_unknown_lane_label_fails_closed_not_generic():
    from merid.risk.global_slot_allocator import AllocationRequest, entry_price_band_cents

    assert entry_price_band_cents("typo_or_unknown_lane") == (1, 0)
    with pytest.raises(ValueError, match="outside allowed range"):
        AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=50,
            edge_pct=1.0,
            spread_cents=1,
            count=0.10,
            decision_lane="typo_or_unknown_lane",
        )


def test_agent_grid_execution_pricing_is_not_a_second_admission_authority():
    """Signal-price construction may span the venue envelope only.

    The dynamic-threshold 10-95c sweet spot used to suppress exactly the
    canary/probe tail candidates the lane-owned admission contract is meant
    to measure.  Lane/generic acceptance belongs downstream.
    """
    src = open("merid/prediction/agent_grid_15m.py", encoding="utf-8").read()
    assert "ENTRY_MIN_PRICE_CENTS = 1" in src
    assert "ENTRY_MAX_PRICE_CENTS = 99" in src
    assert "threshold_manager.get_price_range()" not in src
    assert "min_entry_prices" not in src


def test_router_late_price_validation_uses_shared_admission_band():
    """Late router validation must not re-impose flat 5-95c plus exceptions."""
    src = open("merid/event_venues/kalshi/order_router.py", encoding="utf-8").read()
    idx = src.index("invalid_order_params:price=")
    window = src[max(0, idx - 3000): idx + 500]
    assert "entry_price_band_cents" in window
    assert "MERID_PINNED_FAV_PRICE_HI" not in window
    assert "_max_price = 95" not in window
    assert "_min_price = 1 if _is_reduce else 5" not in window
    assert "price_too_low:price=" not in src
    assert "min=5c" not in src


def test_loop_market_price_fallback_rejects_instead_of_clamping():
    """An out-of-band market coordinate must not be silently repriced in-band."""
    src = open("merid/loop_15m.py", encoding="utf-8").read()
    assert "price_outside_admission_band" in src
    assert "max(min_price_cents, min(max_price_cents, raw_price_cents))" not in src


def test_agent_grid_no_book_rejects_instead_of_fabricating_midpoint_price():
    """A missing order book is a data outage, not a 42c executable quote."""
    src = open("merid/prediction/agent_grid_15m.py", encoding="utf-8").read()
    assert "no_executable_bid_ask" in src
    assert "price_cents = 42" not in src
    assert "No market data - use neutral price" not in src


def test_profile_allocator_enforces_global_position_cardinality(monkeypatch):
    """The selection allocator must not choose a sixth position for the router to reject."""
    from merid.risk.profiles.global_allocator import (
        CanonicalLivePosition,
        GlobalAllocator,
        OrderCandidate,
    )

    monkeypatch.setenv("MERID_MAX_CONCURRENT_POSITIONS", "5")
    existing = [
        CanonicalLivePosition(
            asset=asset,
            ticker=f"KX{asset}15M-EXISTING",
            side="yes",
            contracts=0.20,
            avg_price_cents=50,
            notional_usd=0.10,
            exchange_confirmed_open=True,
        )
        for asset in ("X1", "X2", "X3", "X4")
    ]
    candidates = [
        OrderCandidate(
            asset=asset,
            ticker=f"KX{asset}15M-NEW",
            side="yes",
            action="buy",
            price_cents=50,
            count=0.10,
            edge_pct=5.0,
            confidence=0.90,
            model_prob=0.55,
            agent_name=f"{asset}_15M",
            candidate_id=f"cand-{asset}",
        )
        for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE")
    ]

    allocator = GlobalAllocator(venue_cap_usd=2.50)
    chosen = allocator.allocate(
        candidates,
        canonical_live_positions=existing,
        cycle_id="cardinality-test",
    )
    assert len(chosen) == 1


def test_profile_allocator_blocks_overlapping_same_asset_position():
    """One-position-per-asset applies across overlapping 15m windows, not just same ticker."""
    from merid.risk.profiles.global_allocator import (
        CanonicalLivePosition,
        GlobalAllocator,
        OrderCandidate,
    )

    existing = [CanonicalLivePosition(
        asset="BTC",
        ticker="KXBTC15M-OLD-WINDOW",
        side="yes",
        contracts=0.20,
        avg_price_cents=50,
        notional_usd=0.10,
        exchange_confirmed_open=True,
    )]

    def _candidate(asset: str) -> OrderCandidate:
        return OrderCandidate(
            asset=asset,
            ticker=f"KX{asset}15M-NEW-WINDOW",
            side="yes",
            action="buy",
            price_cents=50,
            count=0.10,
            edge_pct=5.0,
            confidence=0.90,
            model_prob=0.55,
            agent_name=f"{asset}_15M",
            candidate_id=f"cand-{asset}",
        )

    allocator = GlobalAllocator(venue_cap_usd=2.50)
    chosen = allocator.allocate(
        [_candidate("BTC"), _candidate("ETH")],
        canonical_live_positions=existing,
        cycle_id="same-asset-test",
    )
    assert [c.asset for c in chosen] == ["ETH"]


def test_deployment_safety_rejects_extreme_model_market_probability_inversion(monkeypatch):
    """The loose last-line units/sign guard must remain executable, not dead config."""
    import merid.event_venues.kalshi.risk_parameters as rp
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _validate_deployment_safety,
    )

    monkeypatch.setattr(rp, "ENFORCE_DEEP_OTM_POLICY", True)
    intent = OrderIntent(
        ticker="KXBTC15M-26DEC211200-00",
        price_cents=30,
        count=0.10,
        side="yes",
        action="buy",
        entry_or_exit="entry",
        model_prob=0.95,
    )

    reason = _validate_deployment_safety(intent)
    assert reason is not None
    assert "model_prob_distance_exceeded" in reason

    intent.model_prob = 0.65
    assert _validate_deployment_safety(intent) is None


def test_deployment_safety_model_distance_uses_cross_leg_held_outcome_cost(monkeypatch):
    """A SELL_YES cross-leg entry acquires NO at complement cost, not YES cost."""
    import merid.event_venues.kalshi.risk_parameters as rp
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _validate_deployment_safety,
    )

    monkeypatch.setattr(rp, "ENFORCE_DEEP_OTM_POLICY", True)
    intent = OrderIntent(
        ticker="KXBTC15M-26DEC211200-00",
        price_cents=30,
        count=0.10,
        side="SELL_YES",
        action="sell",
        entry_or_exit="entry",
        model_prob=0.95,  # probability of the acquired NO outcome; NO cost is 70c
    )
    assert _validate_deployment_safety(intent) is None

    intent.model_prob = 0.19  # 51 points away from the 70c held-outcome cost
    reason = _validate_deployment_safety(intent)
    assert reason is not None
    assert "model_prob_distance_exceeded" in reason



def test_loss_budget_scales_with_equity(monkeypatch):
    """2026-12-23: the operative per-trade loss budget is equity x pct
    clamped to [floor, ceiling] — the flat 50c tuition ceiling is gone."""
    from merid.prediction.unified_sizing import per_trade_loss_budget_cents

    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_PCT_OF_EQUITY", "0.05")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_FLOOR_CENTS", "25")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CEILING_CENTS", "500")

    # $19.90 production-scale equity: 1990c x 5% = 99.5c — roughly double the
    # legacy flat 50c tuition budget.
    assert per_trade_loss_budget_cents(equity_usd=19.90) == pytest.approx(99.5)
    # Growth scales linearly until the ceiling rail.
    assert per_trade_loss_budget_cents(equity_usd=40.0) == pytest.approx(200.0)
    assert per_trade_loss_budget_cents(equity_usd=200.0) == pytest.approx(500.0)
    # Tiny equity is floored so sizing stays meaningful but bounded.
    assert per_trade_loss_budget_cents(equity_usd=2.0) == pytest.approx(25.0)


def test_loss_budget_falls_back_static_when_equity_unavailable(monkeypatch):
    """Equity-unavailable must not produce a phantom scaled budget."""
    from merid.prediction.unified_sizing import per_trade_loss_budget_cents

    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_PCT_OF_EQUITY", "0.05")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")
    monkeypatch.setattr(
        "merid.prediction.unified_sizing._cached_total_equity_usd", lambda: None
    )
    # None equity (no override arg, cache miss) -> static continuity fallback.
    assert per_trade_loss_budget_cents() <= 50.0
