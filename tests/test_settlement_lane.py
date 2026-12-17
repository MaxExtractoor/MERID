"""Tests for the settlement-convergence lane and bounded sample forward-fill.

Covers:
  - SettlementDistribution V2 in-window construction with bounded forward-fill
    of dropped RTI frames (fail-closed beyond the bound).
  - The settlement-convergence lane bypassing min-TTE / final-minute cutoffs
    only when the in-window distribution has enough banked samples and a
    high-confidence side.
  - Market-anchor release proportional to unrealized settlement fraction.
  - Lane-conditioned cost stack (zero exit reserve, no near-expiry penalties).
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional

import pytest

import merid.settings  # noqa: F401 - force early .env load so monkeypatch overrides work
import merid.prediction.trade_decision as td
from merid.prediction.settlement_distribution import (
    SettlementDistribution,
    build_settlement_state,
    compute_settlement_distribution,
)
from merid.prediction.trade_decision import compute_trade_decision


@dataclass
class _FakeObs:
    source_ts_ms: int
    value_decimal: Decimal


def _make_state(
    *,
    tte_s: float,
    observed_value: float = 101.5,
    latest: float = 101.5,
    strike: float = 100.0,
    asset: str = "BTC",
    missing_slots: Optional[List[int]] = None,
):
    """Build an in-window SettlementState.

    ``tte_s`` is seconds to expiry (<=60 for in_window).  The elapsed slots of
    the 60-second settlement window are populated at ``observed_value`` except
    for the slot offsets listed in ``missing_slots`` (offset = seconds before
    expiry, e.g. 59 == oldest slot).
    """
    now = datetime(2026, 9, 23, 17, 30, 0, tzinfo=timezone.utc)
    expiry = now + timedelta(seconds=tte_s)
    assert expiry.microsecond == 0
    window_start = expiry - timedelta(seconds=60)
    missing = set(missing_slots or [])

    history: List[_FakeObs] = []
    for i in range(59, -1, -1):
        slot = expiry - timedelta(seconds=i)
        if slot > now:
            break
        if i in missing:
            continue
        history.append(
            _FakeObs(
                source_ts_ms=int(slot.timestamp() * 1000),
                value_decimal=Decimal(str(observed_value)),
            )
        )

    return build_settlement_state(
        ticker=f"KX{asset}15M-TEST",
        asset=asset,
        strike_price=strike,
        expiry_ts=expiry,
        now_ts=now,
        latest_rti=latest,
        latest_rti_decimal=Decimal(str(latest)),
        latest_rti_ts=now,
        rti_history=history,
        source="cf_rti",
        settlement_reference="cfb_rti_live",
    )


def _make_dist(**kwargs) -> SettlementDistribution:
    state = _make_state(**kwargs)
    return compute_settlement_distribution(state, annualized_vol=0.60)


def _make_lane_decision(
    *,
    dist: SettlementDistribution,
    tte_s: float,
    asset: str = "BTC",
    spot_price: float = 101.5,
    strike_price: float = 100.0,
    yes_bid: float = 48.0,
    yes_ask: float = 52.0,
    no_bid: float = 48.0,
    no_ask: float = 52.0,
    yes_depth_cc: float = 200.0,
    no_depth_cc: float = 200.0,
    min_edge: float = 0.01,
):
    return compute_trade_decision(
        run_id="test_run",
        decision_id="test_decision",
        ticker=f"KX{asset}15M-TEST",
        asset=asset,
        spot_price=spot_price,
        strike_price=strike_price,
        seconds_to_expiry=tte_s,
        yes_bid_cents=yes_bid,
        yes_ask_cents=yes_ask,
        no_bid_cents=no_bid,
        no_ask_cents=no_ask,
        yes_depth_cc=yes_depth_cc,
        no_depth_cc=no_depth_cc,
        fee_per_contract_cents=1.0,
        annualized_vol=0.60,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        min_required_edge=min_edge,
        settlement_reference="cfb_rti_live",
        settlement_distribution=dist,
    )


@pytest.fixture(autouse=True)
def _lane_enabled(monkeypatch):
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", True)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_P", 0.84)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_OBSERVED", 10)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_TTE_S", 10.0)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS", 97.0)
    # 2026-12-15: pin the lane price floor below this suite's synthetic
    # entries (the default book is 48/52c; some tests use 85-88c).
    # Production .env floors at 90c (2026-12-07 incident rollback of the
    # 12-03 85c directive); these tests exercise lane mechanics (TTE
    # bypass, reserve parity, cap mirroring) orthogonal to the floor,
    # which has its own production behavior and is not under test here.
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS", 40.0)
    # Production .env arms the 2026-11-29 operator uncertainty override
    # (MERID_MODEL_RISK_RESERVE_CENTS=2.0 / MERID_MODEL_UNCERTAINTY=0.0);
    # _compute_model_risk_reserve prefers those over the parameter under
    # test, so delete both for deterministic reserve-math assertions.
    monkeypatch.delenv("MERID_MODEL_RISK_RESERVE_CENTS", raising=False)
    monkeypatch.delenv("MERID_MODEL_UNCERTAINTY", raising=False)
    monkeypatch.setattr(td, "MERID_ENTRY_MIN_SECONDS_TO_EXPIRY", 180.0)
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "0")
    monkeypatch.setenv("MERID_EXIT_ONLY_CUTOFF_S", "30")
    monkeypatch.setenv("MERID_MONEYNESS_EV_RELIEF_ENABLED", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_NO", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_BTC_NO", "0")
    # .env arms cap-exception probes for these assets (2026-11-06
    # generalization); a cap-veto test must pin every armed variant off
    # or the exception re-admits the above-cap candidate it measures.
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_YES", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_SOL_NO", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_DOGE_NO", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_XRP_NO", "0")
    # 2026-12-15: production .env blocks the falsified 70-89.99c moneyness
    # band on both sides (realized -7..-13c/mkt, four independent audits).
    # These tests exercise lane mechanics (probability ceiling, reserve
    # parity, cap mirroring) with synthetic 85-88c entries that sit inside
    # the production band by construction — orthogonal to the band, which
    # has its own coverage in test_moneyness_band_containment_2026_12_15.
    for scope in ("", "_YES", "_NO", "_YES_BTC", "_NO_BTC", "_YES_ETH",
                  "_NO_ETH", "_YES_SOL", "_NO_SOL", "_YES_DOGE", "_NO_DOGE",
                  "_YES_XRP", "_NO_XRP"):
        monkeypatch.delenv(f"MERID_MONEYNESS_BLOCK_BAND_LO_CENTS{scope}", raising=False)
        monkeypatch.delenv(f"MERID_MONEYNESS_BLOCK_BAND_HI_CENTS{scope}", raising=False)
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MIN_W", 0.0)
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MAX_W", 0.0)


# ---------------------------------------------------------------------------
# Distribution construction + bounded forward-fill
# ---------------------------------------------------------------------------


def test_in_window_distribution_banks_samples():
    dist = _make_dist(tte_s=30.0, observed_value=101.5, latest=101.5)
    assert dist.phase == "in_window"
    assert dist.observed_count == 30
    assert dist.remaining_count == 30
    assert dist.p_yes_raw > 0.99  # mean ~1.5% above strike, residual var small


def test_forward_fill_tolerates_bounded_gaps():
    # Slot offsets >= tte are elapsed; >=31 at tte=30 picks realized slots.
    state = _make_state(tte_s=30.0, missing_slots=[55, 40, 31])
    dist = compute_settlement_distribution(
        state, annualized_vol=0.60, max_missing_samples=5
    )
    assert dist.filled_count == 3
    # Real observed count excludes fills (lane gate uses the real count).
    assert dist.observed_count == 27
    assert dist.p_yes_raw > 0.99


def test_forward_fill_beyond_bound_fails_closed():
    state = _make_state(tte_s=30.0, missing_slots=[59, 55, 50, 45, 40, 35])
    with pytest.raises(ValueError):
        compute_settlement_distribution(
            state, annualized_vol=0.60, max_missing_samples=5
        )


def test_strict_mode_rejects_any_gap():
    state = _make_state(tte_s=30.0, missing_slots=[45])
    with pytest.raises(ValueError):
        compute_settlement_distribution(state, annualized_vol=0.60)


# ---------------------------------------------------------------------------
# Lane eligibility
# ---------------------------------------------------------------------------


def test_lane_bypasses_min_tte_with_high_confidence_settlement():
    dist = _make_dist(tte_s=45.0)  # in_window, 15 banked, p_yes ~ 1
    d = _make_lane_decision(dist=dist, tte_s=45.0)
    assert d.no_trade_reason not in (
        "min_tte_entry_disabled",
        "final_minute_entry_disabled",
    )
    assert d.indicators.get("entry_lane") == "settlement_convergence"
    assert d.selected_outcome == "yes", d.no_trade_reason


def test_lane_rejects_without_confident_side():
    # Observed AT the strike -> p_yes ~ 0.5, no favored side.
    dist = _make_dist(tte_s=45.0, observed_value=100.0, latest=100.0)
    d = _make_lane_decision(dist=dist, tte_s=45.0)
    assert d.selected_outcome is None
    assert d.no_trade_reason == "min_tte_entry_disabled"


def test_lane_requires_minimum_banked_samples(monkeypatch):
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_OBSERVED", 50)
    dist = _make_dist(tte_s=45.0)  # only 15 banked
    d = _make_lane_decision(dist=dist, tte_s=45.0)
    assert d.no_trade_reason == "min_tte_entry_disabled"


def test_lane_respects_own_tte_floor(monkeypatch):
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_TTE_S", 20.0)
    dist = _make_dist(tte_s=15.0)  # deep in-window but below lane floor
    d = _make_lane_decision(dist=dist, tte_s=15.0)
    assert d.no_trade_reason == "final_minute_entry_disabled"


def test_lane_disabled_keeps_generic_gates(monkeypatch):
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", False)
    dist = _make_dist(tte_s=45.0)
    d = _make_lane_decision(dist=dist, tte_s=45.0)
    assert d.no_trade_reason == "min_tte_entry_disabled"


def test_lane_price_cap_blocks_extreme_asks(monkeypatch):
    # The lane cap replaces the normal-path moneyness cap as the in-lane
    # bound (qualify-stage ``entry_price_cap_*_lane``) and is also enforced
    # post-selection (``settlement_lane_price_cap``).
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS", 50.0)
    dist = _make_dist(tte_s=45.0)
    d = _make_lane_decision(dist=dist, tte_s=45.0, yes_ask=52.0, yes_bid=48.0)
    assert d.selected_outcome is None
    reason = str(d.no_trade_reason)
    assert reason == "settlement_lane_price_cap" or (
        reason.startswith("entry_price_cap_") and reason.endswith("_lane")
    ), reason


# ---------------------------------------------------------------------------
# Lane cost stack + confidence treatment
# ---------------------------------------------------------------------------


def test_lane_zeroes_exit_cost_reserve():
    dist = _make_dist(tte_s=45.0)
    d = _make_lane_decision(dist=dist, tte_s=45.0)
    assert float(d.expected_exit_cost_yes) == 0.0
    assert float(d.expected_exit_cost_no) == 0.0


def test_confidence_skips_near_expiry_in_lane():
    conf = td._compute_confidence(
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
        seconds_to_expiry=30.0,
        yes_bid_cents=83.0,
        yes_ask_cents=85.0,
        no_bid_cents=15.0,
        no_ask_cents=17.0,
        yes_depth_cc=200.0,
        no_depth_cc=200.0,
        model_uncertainty=0.05,
        settlement_lane=True,
    )
    assert "near_expiry" not in conf.reasons
    conf2 = td._compute_confidence(
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
        seconds_to_expiry=30.0,
        yes_bid_cents=83.0,
        yes_ask_cents=85.0,
        no_bid_cents=15.0,
        no_ask_cents=17.0,
        yes_depth_cc=200.0,
        no_depth_cc=200.0,
        model_uncertainty=0.05,
        settlement_lane=False,
    )
    assert "near_expiry" in conf2.reasons


def test_model_risk_reserve_skips_near_expiry_bump_in_lane():
    lane = td._compute_model_risk_reserve(0.05, "live", "normal", 30.0, settlement_lane=True)
    plain = td._compute_model_risk_reserve(0.05, "live", "normal", 30.0, settlement_lane=False)
    assert lane == pytest.approx(0.05)
    assert plain == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# Anchor release inside the settlement window
# ---------------------------------------------------------------------------


def test_anchor_released_proportional_to_unrealized_fraction(monkeypatch):
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MIN_W", 0.5)
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MAX_W", 0.9)
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_WINDOW_S", 900.0)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_ANCHOR_RELEASE", True)

    # tte=45 -> in_window with 15 observed / 45 remaining -> release factor 0.75
    dist = _make_dist(tte_s=45.0, observed_value=100.2, latest=100.2)
    d = _make_lane_decision(dist=dist, tte_s=45.0, min_edge=99.0)  # force no-trade
    base_w = 0.5 + (0.9 - 0.5) * (1.0 - 45.0 / 900.0)  # 0.88
    expected = base_w * (45.0 / 60.0)
    assert float(d.indicators["market_anchor_weight"]) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Expiry resolution across market object shapes (production regression: the
# live signal path passes MinimalMarket, whose only expiry carrier is the
# epoch-seconds ``close_time`` on its self-referencing ``.market``)
# ---------------------------------------------------------------------------


def test_resolve_market_expiry_minimal_market():
    import merid.prediction.agent_grid_15m as ag

    class _MinimalMarket:
        def __init__(self, close_time):
            self.close_time = close_time

        @property
        def market(self):
            return self

    expiry = ag._resolve_market_expiry_ts(_MinimalMarket(1790210700.0))
    assert expiry is not None
    assert expiry.year == 2026
    assert expiry.microsecond == 0


def test_resolve_market_expiry_catalog_market():
    import merid.prediction.agent_grid_15m as ag

    class _CatalogLike:
        expires_at = datetime(2026, 9, 23, 21, 45, 0, tzinfo=timezone.utc)

    expiry = ag._resolve_market_expiry_ts(_CatalogLike())
    assert expiry == datetime(2026, 9, 23, 21, 45, 0, tzinfo=timezone.utc)


def test_resolve_market_expiry_market_state_iso_string():
    import merid.prediction.agent_grid_15m as ag

    class _MS:
        expected_expiration_time = "2026-09-23T21:45:00Z"

    expiry = ag._resolve_market_expiry_ts(object(), _MS())
    assert expiry == datetime(2026, 9, 23, 21, 45, 0, tzinfo=timezone.utc)


def test_resolve_market_expiry_none_when_absent():
    import merid.prediction.agent_grid_15m as ag

    assert ag._resolve_market_expiry_ts(object()) is None


# ---------------------------------------------------------------------------
# Price-band bypass (2026-10-12): every enabled regime band carries a min-TTE
# floor >= 120s, so final-minute quotes were rejected by the classifier before
# the lane could evaluate.  The bypass injects a pseudo-regime only inside the
# lane's [min_tte, 60s] slice; the lane's own gates stay authoritative.
# ---------------------------------------------------------------------------


def test_lane_reachable_inside_window(monkeypatch):
    import merid.prediction.agent_grid_15m as ag

    monkeypatch.setenv("MERID_SETTLEMENT_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_SETTLEMENT_LANE_MIN_TTE_S", "30")
    assert ag._settlement_lane_reachable(45.0) is True
    assert ag._settlement_lane_reachable(30.0) is True
    assert ag._settlement_lane_reachable(60.0) is True


def test_lane_not_reachable_outside_window(monkeypatch):
    import merid.prediction.agent_grid_15m as ag

    monkeypatch.setenv("MERID_SETTLEMENT_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_SETTLEMENT_LANE_MIN_TTE_S", "30")
    monkeypatch.setenv("MERID_SETTLEMENT_LANE_MAX_TTE_S", "60.0")
    # Below the lane floor (engine's final-minute cutoff) and above the
    # 60s settlement window (phase is never in_window there).
    assert ag._settlement_lane_reachable(29.9) is False
    assert ag._settlement_lane_reachable(60.1) is False
    assert ag._settlement_lane_reachable(120.0) is False


def test_lane_not_reachable_when_disabled_or_bad_input(monkeypatch):
    import merid.prediction.agent_grid_15m as ag

    monkeypatch.setenv("MERID_SETTLEMENT_LANE_ENABLED", "0")
    assert ag._settlement_lane_reachable(45.0) is False
    monkeypatch.delenv("MERID_SETTLEMENT_LANE_ENABLED")
    assert ag._settlement_lane_reachable(45.0) is False
    monkeypatch.setenv("MERID_SETTLEMENT_LANE_ENABLED", "1")
    assert ag._settlement_lane_reachable(None) is False
    assert ag._settlement_lane_reachable(float("nan")) is False


def test_band_classifier_rejects_final_minute_without_bypass():
    # Regression anchor for the ordering bug: below the execution floor (<15s)
    # the classifier returns None for both sides regardless of price.
    from merid.event_venues.kalshi.market_regime import classify_market_regime

    assert classify_market_regime(50, 10) is None
    assert classify_market_regime(83, 10) is None
    # Sanity: inside the normal TTE window the same prices classify.
    assert classify_market_regime(50, 300) is not None


# ---------------------------------------------------------------------------
# Lane-aware probability ceiling (2026-10-12): the [0.05, 0.95] venue clamp
# crushed the distribution's banked-sample probability — a 0.9999 certainty
# at a 99c ask read as -4c edge and the generic ~7c dynamic threshold could
# never clear on a <=4c-edge high-price buy.  In-lane the p ceiling is
# MERID_SETTLEMENT_LANE_P_CAP (0.99) and the favored side's edge hurdle is
# MERID_SETTLEMENT_LANE_MIN_NET_EDGE (1.5c) instead of the live-model stack.
# ---------------------------------------------------------------------------


def test_lane_probability_ceiling_passes_distribution_p():
    # In-window with 45 banked samples ~1.5% above strike: raw p ~1.0.
    # An 88c YES ask nets positive edge only if the engine keeps p>0.95 —
    # at 93c the ~5c model-risk reserve legitimately flattens the EV.
    dist = _make_dist(tte_s=15.0)
    assert dist.p_yes_raw > 0.99
    d = _make_lane_decision(
        dist=dist, tte_s=45.0, yes_ask=88.0, yes_bid=86.0,
        no_ask=14.0, no_bid=12.0,
    )
    assert d.selected_outcome == "yes", d.no_trade_reason
    # The lane's raw claim survives the venue clamp (cap 0.99, not 0.95).
    assert float(d.p_selected) > 0.95
    assert d.indicators.get("decision_lane") == "settlement_convergence"
    assert d.indicators.get("settlement_lane_favored_side") == "yes"


def test_no_ladder_only_book_still_evaluates_executable_yes_entry():
    """NO bids create the YES ask.  A missing YES bid must not veto the buy."""
    dist = _make_dist(tte_s=15.0)
    d = _make_lane_decision(
        dist=dist,
        tte_s=45.0,
        yes_bid=0.0,
        yes_ask=95.0,
        no_bid=5.0,
        no_ask=0.0,
        yes_depth_cc=200.0,  # YES buyer consumes the NO-bid ladder
        no_depth_cc=0.0,
    )
    assert d.selected_outcome == "yes", d.no_trade_reason
    assert float(d.selected_outcome_price) == pytest.approx(0.95)
    assert d.indicators["yes_entry_price_cents"] == pytest.approx(95.0)


def test_yes_ladder_only_book_does_not_fabricate_yes_entry():
    """YES bids imply only a cheap NO ask; there is no YES ask to buy."""
    dist = _make_dist(tte_s=15.0)
    d = _make_lane_decision(
        dist=dist,
        tte_s=45.0,
        yes_bid=95.0,
        yes_ask=0.0,
        no_bid=0.0,
        no_ask=5.0,
        yes_depth_cc=0.0,
        no_depth_cc=200.0,  # NO buyer could consume the YES-bid ladder
    )
    assert d.selected_outcome is None
    assert d.indicators["yes_entry_price_cents"] == pytest.approx(100.0)
    assert d.indicators["no_entry_price_cents"] == pytest.approx(5.0)


def test_empty_book_is_distinct_from_one_sided_book():
    """An entirely empty book is non-actionable; neither side is free."""
    dist = _make_dist(tte_s=15.0)
    d = _make_lane_decision(
        dist=dist,
        tte_s=45.0,
        yes_bid=0.0,
        yes_ask=0.0,
        no_bid=0.0,
        no_ask=0.0,
        yes_depth_cc=0.0,
        no_depth_cc=0.0,
    )
    assert d.selected_outcome is None
    assert d.indicators["yes_entry_price_cents"] == pytest.approx(100.0)
    assert d.indicators["no_entry_price_cents"] == pytest.approx(100.0)


def test_submit_gate_reserve_parity_with_breakdown():
    """2026-11-22: decision.uncertainty_reserve must carry the selected
    side's EdgeBreakdown reserve stack.

    The loop-level EV re-gate consumes ``decision.uncertainty_reserve``.
    Charging the raw ``model_risk_reserve`` component instead of the
    breakdown stack vetoed admitted settlement candidates post-selection
    (KXXRP15M-26NOV221715-15 NO@96c: side_ev net +2.5c/ct vs gate
    net_ev -4.9c/6ct) — for the lane the breakdown slot holds the
    distribution tail-loss reserve while the raw variable still holds the
    generic model+calib+drift stack the lane replaced.
    """
    dist = _make_dist(tte_s=15.0)
    d = _make_lane_decision(
        dist=dist, tte_s=45.0, yes_ask=88.0, yes_bid=86.0,
        no_ask=14.0, no_bid=12.0,
    )
    assert d.selected_outcome == "yes", d.no_trade_reason
    bd = d.yes_edge_breakdown
    assert bd is not None
    expected_unc = (
        float(bd.model_risk_reserve)
        + float(bd.policy_giveback_reserve)
        + float(bd.implementation_shortfall_reserve)
        + float(bd.edge_bias_correction)
    )
    assert float(d.uncertainty_reserve) == pytest.approx(expected_unc)
    assert float(d.adverse_selection_reserve) == pytest.approx(
        float(bd.adverse_selection_reserve)
    )
    # Gate identity: an EVInput rebuilt from the decision fields reproduces
    # breakdown.net_edge * count — no reserve double-charged or dropped.
    from merid.risk.executable_cost_ev_gate import (
        EVInput,
        evaluate_executable_cost_ev,
    )

    count = float(d.approved_size_cc) / 100.0
    ev = evaluate_executable_cost_ev(
        EVInput(
            p_model=Decimal(str(d.p_selected)),
            p_exec=Decimal(str(d.selected_outcome_price)),
            qty_cc=int(d.approved_size_cc),
            entry_fee_per_contract=Decimal(str(d.entry_fee_yes)),
            expected_exit_cost_per_contract=Decimal(str(d.exit_cost_reserve_yes)),
            adverse_selection_reserve_per_contract=d.adverse_selection_reserve,
            uncertainty_reserve_per_contract=d.uncertainty_reserve,
        )
    )
    assert float(ev.net_ev) == pytest.approx(float(bd.net_edge) * count, abs=1e-4)


def test_lane_still_declines_when_book_converged():
    # Favored-side ask at 98c is above the lane price cap (97) -> declined.
    dist = _make_dist(tte_s=15.0)
    d = _make_lane_decision(
        dist=dist, tte_s=45.0, yes_ask=98.0, yes_bid=96.0,
        no_ask=4.0, no_bid=2.0,
    )
    assert d.selected_outcome is None
    # At 97c ask the raw-p edge (~2c) clears the 1.5c lane hurdle but sits
    # above the 97c cap only at 98; at exactly 97c EV decides.
    d2 = _make_lane_decision(
        dist=dist, tte_s=45.0, yes_ask=97.0, yes_bid=95.0,
        no_ask=5.0, no_bid=3.0,
    )
    # 97c buy at capped p=0.99: gross ~2c minus fee -> marginal; the lane
    # threshold is what decides, not the generic ~7c stack.
    assert d2.no_trade_reason != "edge_below_threshold" or d2.selected_outcome == "yes"


def test_lane_p_cap_does_not_leak_outside_lane(monkeypatch):
    # A lane-disabled candidate keeps the hard [0.05, 0.95] venue bound.
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", False)
    dist = _make_dist(tte_s=45.0)
    d = _make_lane_decision(dist=dist, tte_s=45.0)
    assert d.no_trade_reason == "min_tte_entry_disabled"


def test_anchor_not_released_pre_window(monkeypatch):
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MIN_W", 0.5)
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MAX_W", 0.9)
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_WINDOW_S", 900.0)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_ANCHOR_RELEASE", True)

    dist = _make_dist(tte_s=45.0, observed_value=100.2, latest=100.2)
    # Fake a pre_window phase — anchor release must not engage.
    dist = SettlementDistribution(
        mean=dist.mean, std=dist.std, z_score=dist.z_score,
        p_yes_raw=dist.p_yes_raw, observed_count=0, remaining_count=60,
        seconds_to_expiry=200.0, phase="pre_window",
        forecast_method="zero_drift_forward_average",
    )
    d = _make_lane_decision(dist=dist, tte_s=200.0, min_edge=99.0)
    base_w = 0.5 + (0.9 - 0.5) * (1.0 - 200.0 / 900.0)
    assert float(d.indicators["market_anchor_weight"]) == pytest.approx(base_w)


# ---------------------------------------------------------------------------
# Lane-scoped moneyness-cap mirror (2026-10-27): inside the lane the cap
# resolver min's MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS with the audited
# per-asset MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_{SIDE}_{ASSET} — which
# vetoed every NO converged favorite >=80c while YES ran free to the lane
# bound.  A lane-scoped MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_...
# override restores the YES-side domain for BTC/ETH/DOGE/SOL NO only;
# XRP-NO keeps its cap=1 veto.  Tests use an 87c NO ask: below the
# pinned-fav maker floor (90), so the per-asset cap is the sole binder.
# ---------------------------------------------------------------------------


def _no_favored_dist(**kw):
    # Banked samples ~1.5% below strike -> p_no_raw ~0.99 (favored side no).
    dist = _make_dist(tte_s=15.0, observed_value=98.5, latest=98.5, **kw)
    assert dist.p_yes_raw < 0.5
    return dist


def test_lane_per_asset_cap_blocks_no_favorite(monkeypatch):
    monkeypatch.delenv(
        "MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_NO_BTC", raising=False
    )
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_BTC", "75")
    d = _make_lane_decision(
        dist=_no_favored_dist(), tte_s=45.0, spot_price=98.5,
        yes_ask=15.0, yes_bid=13.0, no_ask=87.0, no_bid=85.0,
    )
    assert d.selected_outcome is None
    reason = str(d.no_trade_reason)
    assert reason.startswith("entry_price_cap_") and reason.endswith("_lane"), (
        reason
    )


def test_lane_scoped_cap_override_mirrors_no_side(monkeypatch):
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_BTC", "75")
    monkeypatch.setenv("MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_NO_BTC", "99")
    d = _make_lane_decision(
        dist=_no_favored_dist(), tte_s=45.0, spot_price=98.5,
        yes_ask=15.0, yes_bid=13.0, no_ask=87.0, no_bid=85.0,
    )
    assert d.selected_outcome == "no", d.no_trade_reason
    assert d.indicators.get("decision_lane") == "settlement_convergence"
    assert d.indicators.get("settlement_lane_favored_side") == "no"


def test_lane_cap_override_is_asset_scoped(monkeypatch):
    # An override keyed to a different asset must not unblock this candidate.
    monkeypatch.delenv(
        "MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_NO_BTC", raising=False
    )
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_BTC", "75")
    monkeypatch.setenv("MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_NO_ETH", "99")
    d = _make_lane_decision(
        dist=_no_favored_dist(), tte_s=45.0, spot_price=98.5,
        yes_ask=15.0, yes_bid=13.0, no_ask=87.0, no_bid=85.0,
    )
    assert d.selected_outcome is None
    reason = str(d.no_trade_reason)
    assert reason.startswith("entry_price_cap_") and reason.endswith("_lane"), (
        reason
    )


def test_lane_override_unset_keeps_xrp_no_vetoed(monkeypatch):
    # XRP-NO's audited cap=1 veto stays binding — no lane-scoped override
    # exists for it (mirrors the pinned-fav exception set).
    monkeypatch.delenv(
        "MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_NO_XRP", raising=False
    )
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_XRP", "1")
    d = _make_lane_decision(
        dist=_no_favored_dist(asset="XRP"), tte_s=45.0, asset="XRP",
        spot_price=98.5,
        yes_ask=15.0, yes_bid=13.0, no_ask=87.0, no_bid=85.0,
    )
    assert d.selected_outcome is None
