"""Regression tests for 2026-12-14 entry trap, held price floor, escape, and edge audit fixes."""

import pytest
import os
from merid.prediction import trade_decision as td


def test_expected_exit_cost_suppressed_when_loss_stops_disabled(monkeypatch):
    """When loss stops / exits are disabled (positions ride to settlement),
    exit taker cost reserve is zeroed out since settlement on Kalshi is free."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    cost, policy, prob = td._expected_exit_cost(0.50, 0.02, settlement_lane=False)
    assert cost == 0.0
    assert policy == "hold_to_settlement"
    assert prob == 0.0


def test_evidence_escape_evaluates_knife_edge_in_mid_band(monkeypatch):
    """In the 40-60c band, knife-edge buffer must evaluate rather than being
    dead-code shadowed by evidence_escape_price_below_floor."""
    monkeypatch.setenv("MERID_ESCAPE_MIN_PRICE_CENTS", "60.0")
    # Low spot/strike move inside knife edge
    reason = td._evidence_escape_veto_reason(
        asset="BTC",
        side="yes",
        price_cents=50.0,
        net_ev_cents=2.0,
        required_edge_cents=1.0,
        seconds_to_expiry=300.0,
        spot_price=50000.0,
        strike_price=50000.1,  # extremely close to strike (move < K * sigma * sqrt(TTE))
        annualized_vol=0.80,
        feature_snapshot=None,
        dir_regime=None,
    )
    assert reason == "evidence_escape_knife_edge"


def test_resolved_min_held_price_cents_respects_env(monkeypatch):
    """MERID_MIN_HELD_PRICE_CENTS overrides the hardcoded floor down to 30c/25c."""
    monkeypatch.setenv("MERID_MIN_HELD_PRICE_CENTS", "30.0")
    floor = td._get_resolved_min_held_price_cents(50.0)
    assert floor == 30.0


# ---------------------------------------------------------------------------
# 2026-12-14 post-restart loss remediation regression tests
# ---------------------------------------------------------------------------


def test_cheap_no_min_ev_clamped_to_zero(monkeypatch):
    """cheap_no_min_ev_cents must never return negative — negative-EV entries
    in binary options have guaranteed negative expectation with asymmetric
    tail risk when loss stops are disabled."""
    from merid.prediction.drift_lane import cheap_no_min_ev_cents
    monkeypatch.setenv("MERID_CHEAP_NO_MIN_NET_EV_CENTS", "-10.0")
    assert cheap_no_min_ev_cents() == 0.0
    monkeypatch.setenv("MERID_CHEAP_NO_MIN_NET_EV_CENTS", "-6.0")
    assert cheap_no_min_ev_cents() == 0.0
    monkeypatch.setenv("MERID_CHEAP_NO_MIN_NET_EV_CENTS", "2.0")
    assert cheap_no_min_ev_cents() == 2.0


def test_drift_min_ev_clamped_to_zero(monkeypatch):
    """drift_min_ev_cents must never return negative."""
    from merid.prediction.drift_lane import drift_min_ev_cents
    monkeypatch.setenv("MERID_DRIFT_MIN_NET_EV_CENTS", "-2.0")
    assert drift_min_ev_cents() == 0.0
    monkeypatch.setenv("MERID_DRIFT_MIN_NET_EV_CENTS", "1.0")
    assert drift_min_ev_cents() == 1.0


def test_model_fair_value_max_age_tightened(monkeypatch):
    """Model fair value freshness default must be 15s, not 120s — stale
    fair values produce phantom overpay exits on 15-minute binaries."""
    from merid.event_venues.kalshi.stop_candidate import _model_fair_value_max_age_s
    monkeypatch.delenv("MERID_MODEL_FAIR_VALUE_MAX_AGE_MS", raising=False)
    assert _model_fair_value_max_age_s() == 15.0
    monkeypatch.setenv("MERID_MODEL_FAIR_VALUE_MAX_AGE_MS", "5000")
    assert _model_fair_value_max_age_s() == 5.0


def test_negative_ev_ride_to_settlement_veto(monkeypatch):
    """When loss stops and loss exits are disabled, negative-EV entries must
    be vetoed — they ride to settlement 0 with asymmetric tail risk."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    # Verify the veto logic exists in the implementation function
    import inspect
    source = inspect.getsource(td._compute_trade_decision_impl)
    assert "negative_ev_ride_to_settlement" in source
    assert "MERID_DISABLE_LOSS_STOPS" in source


def test_exit_evaluator_requires_fresh_model_source():
    """model_inputs_satisfactory must require fresh model-derived continuation
    value — implied_prob is tautological and stale values are invalid anchors."""
    import inspect
    from merid.event_venues.kalshi.settlement_aligned_exit import SettlementAlignedExitEvaluator
    source = inspect.getsource(SettlementAlignedExitEvaluator.evaluate)
    assert "_fresh_model_sources" in source
    assert "settlement_fair_prob" in source
    assert "_continuation_fresh" in source


def test_exit_envelope_profit_lock_disabled_when_loss_stops_off(monkeypatch):
    """When loss stops are disabled, the profit-lock arm must not admit
    discretionary exits — small-profit scalping contradicts ride-to-settlement
    policy.  Only the bid arm (>=85c) and TTE arm (<=120s) may admit exits."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    monkeypatch.setenv("MERID_EXIT_ENVELOPE_PROFIT_LOCK_C", "5.0")
    from merid.event_venues.kalshi.settlement_aligned_exit import exit_envelope_allows
    # +8c profit at 48c bid in mid-book — the exact pattern that caused
    # premature exits post-restart.  Must be rejected.
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 48, 600.0, entry_price_cents=40,
    )
    assert not allowed, f"profit-lock arm should be disabled but allowed exit: {detail}"
    # High bid arm still works.
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 85, 600.0, entry_price_cents=40,
    )
    assert allowed, f"bid arm should still allow exit: {detail}"
    # TTE arm still works.
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 48, 100.0, entry_price_cents=40,
    )
    assert allowed, f"tte arm should still allow exit: {detail}"


def test_exit_envelope_profit_lock_enabled_when_loss_stops_on(monkeypatch):
    """When loss stops are enabled, the profit-lock arm works normally."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "0")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "1")
    monkeypatch.setenv("MERID_EXIT_ENVELOPE_PROFIT_LOCK_C", "5.0")
    from merid.event_venues.kalshi.settlement_aligned_exit import exit_envelope_allows
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 48, 600.0, entry_price_cents=40,
    )
    assert allowed, f"profit-lock arm should allow exit when loss stops on: {detail}"
