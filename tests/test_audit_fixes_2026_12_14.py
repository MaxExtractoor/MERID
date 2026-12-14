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
