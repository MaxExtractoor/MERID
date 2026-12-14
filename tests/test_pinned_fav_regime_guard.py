"""Regression coverage for the pinned-fav countertrend regime veto (2026-12-14).

The 2026-12-14 research review established that countertrend pinned-fav
entries in confirmed adverse regimes cannot be systematically positive-EV:

  * The lane's driftless pin probability is upward-biased under adverse
    drift (first-passage theory; crypto intraday momentum is documented —
    Shen 2022, Wen et al. 2022).
  * At the lane's 10-19:1 payoff asymmetry, a 90c countertrend entry needs
    true hold-probability above ~91%; under even 0.5 sigma of adverse drift
    that requires driftless z>1.84 — a pin the market would price at 96-97c,
    never inside the lane band.  The apparent edge IS the model's failure
    to price momentum.
  * Resting binary bids fill ~99% of the time when the market moves against
    them (Mettu 2026); one-sided informed flow predicts maker losses
    (Bartlett & O'Hara, 41.6M Kalshi trades).
  * Both documented countertrend pin-breaks (SOL NO@95 in RALLY_CONFIRMED
    2026-11-28; DOGE NO@87 settled YES 2026-11-18) sat inside the OLD
    deep-ITM exempt cohort — the exemption (z>=0.6, Phi=73%) was shallower
    than the lane's own pin filter (p>=0.85, z~1.04).

The veto is categorical for CONFIRMED adverse regimes and bypasses the
deep-ITM exemption; trend-aligned and NEUTRAL-regime pins are unaffected.
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import merid.prediction.trade_decision as _td
from merid.prediction import directional_regime as dr
from merid.prediction.trade_decision import compute_trade_decision


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    """Isolated durable-state + evidence env per test (mirrors pf suite)."""
    monkeypatch.setenv(
        "MERID_EVIDENCE_ESCAPE_STATE_PATH", str(tmp_path / "escape.json")
    )
    monkeypatch.setenv(
        "MERID_DIRECTIONAL_THROTTLE_PATH", str(tmp_path / "throttle.json")
    )
    monkeypatch.setenv(
        "MERID_PINNED_FAV_STATE_PATH", str(tmp_path / "pinned_fav.json")
    )
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MODE", "0")
    monkeypatch.setattr(_td, "MERID_CHEAP_TAIL_CANARY_ENABLED", False)
    # Import-time constant — monkeypatch.setenv cannot re-freeze it.
    monkeypatch.setattr(_td, "MERID_PINNED_FAV_REGIME_GUARD", True)
    for key, value in {
        "MERID_PINNED_FAV_ENABLED": "1",
        "MERID_PINNED_FAV_PRICE_LO": "90",
        "MERID_PINNED_FAV_PRICE_HI": "96",
        "MERID_PINNED_FAV_MIN_TTE_S": "300",
        "MERID_PINNED_FAV_MAX_TTE_S": "840",
        # Negative probe floor so the lane admits on the pin thesis
        # (the lane's designed probe domain), matching production.
        "MERID_PINNED_FAV_MIN_EV_CENTS": "-6.0",
        "MERID_PINNED_FAV_MID_MIN_EV_CENTS": "-999",
        "MERID_PINNED_FAV_REGIME_GUARD": "1",
        "MERID_MONEYNESS_EV_RELIEF_ENABLED": "0",
        "MERID_MONEYNESS_GATE_ENABLED": "0",
        "MERID_CONVICTION_GATE_ENABLED": "0",
        "MERID_EVIDENCE_CHALLENGE_MIN_RECENT_N": "3",
        "MERID_STREAM_CAL_ENABLED": "0",
        "MERID_EMPIRICAL_CAL_MODE": "off",
        "MERID_DRIFT_LANE_ENABLED": "0",
        "MERID_CHEAP_NO_LANE_ENABLED": "0",
        # .env leaks the production cell exclusions (DOGE:yes,SOL:no —
        # the 2026-11-28 measured-loss cohorts).  Pin empty so the suite
        # is .env-independent; the regime veto, not cell exclusion, is
        # the behavior under test.
        "MERID_PINNED_FAV_EXCLUDE_CELLS": "",
    }.items():
        monkeypatch.setenv(key, value)
    for side in ("YES", "NO"):
        monkeypatch.setenv(f"MERID_PRICE_CAP_EXCEPT_{side}", "0")
        for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
            monkeypatch.delenv(
                f"MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_{side}_{asset}",
                raising=False,
            )
            monkeypatch.setenv(f"MERID_PRICE_CAP_EXCEPT_{asset}_{side}", "0")
    monkeypatch.setenv(
        "MERID_PROVISIONAL_STATE_PATH", str(tmp_path / "provisional.json")
    )
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    monkeypatch.setattr(_td, "MERID_MARKET_ANCHOR_MIN_W", 0)
    monkeypatch.setattr(_td, "MERID_MARKET_ANCHOR_MAX_W", 0)
    monkeypatch.setattr(_td, "MERID_USE_REALIZED_VOL", False)
    monkeypatch.setattr(_td, "MERID_ANCHOR_VOL_TO_MARKET", False)
    yield


def _write_live_evidence(tmp_path, cells):
    p = tmp_path / "live_evidence.json"
    p.write_text(json.dumps({
        "version": 2,
        "generated_at": time.time(),
        "halflife_days_primary": 7,
        "cells": {"7": cells},
    }))
    return str(p)


def _regime(label: str, age_s: float = 30.0) -> "dr.DirectionalRegime":
    sign = 1.0 if "RALLY" in label else (-1.0 if "SELL" in label else 0.0)
    return dr.DirectionalRegime(
        label=label,
        breadth60_pos=5 if sign > 0 else 0,
        breadth60_total=5,
        btc_r60=0.001 * sign,
        asset_r60={a: 0.001 * sign for a in ("BTC", "ETH", "SOL", "XRP", "DOGE")},
        ts=time.time(),
        score=0.8 * sign,
        label_age_s=age_s,
    )


def _yes_pin_decision(**over):
    """Strong YES pin: yes ask 93c, spot 101 vs strike 100 (z ~ +2.85 —
    deep ITM, WOULD be exempt under the universal z>=0.6 carve-out)."""
    args = dict(
        run_id="pfrg_test",
        decision_id="pfrg_ETH",
        ticker="KXETH15M-PFRG",
        asset="ETH",
        spot_price=101.0,
        strike_price=100.0,
        seconds_to_expiry=600.0,
        yes_bid_cents=91.0,
        yes_ask_cents=93.0,
        no_bid_cents=7.0,
        no_ask_cents=9.0,
        yes_depth_cc=200.0,
        no_depth_cc=200.0,
        fee_per_contract_cents=1.0,
        annualized_vol=0.60,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        min_required_edge=0.02,
        settlement_reference="cfb_rti_live",
        route="taker",
    )
    args.update(over)
    return compute_trade_decision(**args)


def _no_pin_decision(**over):
    """Strong NO pin: no ask 93c, spot 99 vs strike 100 (z ~ -2.86 — deep
    ITM, WOULD be exempt under the universal z>=0.6 carve-out).  This is
    the exact shape of the documented SOL NO@95 / DOGE NO@87 losses."""
    args = dict(
        run_id="pfrg_test",
        decision_id="pfrg_SOL",
        ticker="KXSOL15M-PFRG",
        asset="SOL",
        spot_price=99.0,
        strike_price=100.0,
        seconds_to_expiry=600.0,
        yes_bid_cents=7.0,
        yes_ask_cents=9.0,
        no_bid_cents=91.0,
        no_ask_cents=93.0,
        yes_depth_cc=200.0,
        no_depth_cc=200.0,
        fee_per_contract_cents=1.0,
        annualized_vol=0.60,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        min_required_edge=0.02,
        settlement_reference="cfb_rti_live",
        route="taker",
    )
    args.update(over)
    return compute_trade_decision(**args)


# ------------------------------------------------------------ unit -------


def test_regime_entry_block_exemption_toggle():
    """allow_deep_itm_exemption=False must block deep-ITM countertrend;
    default True preserves the legacy carve-out (backward compat)."""
    rally = _regime("RALLY_CONFIRMED")
    # Deep-ITM NO (z=-2.0, well beyond the 0.6 universal threshold).
    assert dr.regime_entry_block(rally, "no", -2.0) is None           # legacy exempt
    assert dr.regime_entry_block(
        rally, "no", -2.0, allow_deep_itm_exemption=False
    ) == "countertrend_no_rally_regime"
    selloff = _regime("SELL_OFF_CONFIRMED")
    assert dr.regime_entry_block(selloff, "yes", 2.0) is None         # legacy exempt
    assert dr.regime_entry_block(
        selloff, "yes", 2.0, allow_deep_itm_exemption=False
    ) == "countertrend_yes_selloff_regime"
    # Shallow countertrend blocks identically under both modes.
    assert dr.regime_entry_block(rally, "no", -0.3) == "countertrend_no_rally_regime"
    assert dr.regime_entry_block(
        rally, "no", -0.3, allow_deep_itm_exemption=False
    ) == "countertrend_no_rally_regime"
    # Trend-aligned and NEUTRAL are never blocked.
    assert dr.regime_entry_block(rally, "yes", 0.5) is None
    assert dr.regime_entry_block(selloff, "no", -0.5) is None
    assert dr.regime_entry_block(_regime("NEUTRAL"), "no", -0.1) is None


# -------------------------------------------------------- integration ----


def test_no_pin_vetoed_in_rally_even_deep_itm():
    """The exact documented loss class: deep-ITM NO pin in RALLY_CONFIRMED
    (SOL NO@95 2026-11-28).  Under the OLD guard the z~-2.86 depth made
    this exempt; the categorical veto must now block it."""
    d = _no_pin_decision(directional_regime=_regime("RALLY_CONFIRMED"))
    assert d.indicators.get("no_pf_regime_blocked") == (
        "countertrend_no_rally_regime"
    ), d.indicators.get("no_pf_regime_blocked")
    assert d.indicators.get("no_pinned_fav_qualifies") is False
    assert d.indicators.get("decision_lane") != "pinned_fav" or (
        d.selected_outcome != "no"
    )


def test_yes_pin_vetoed_in_selloff_even_deep_itm():
    """Mirror image: deep-ITM YES pin in SELL_OFF_CONFIRMED."""
    d = _yes_pin_decision(directional_regime=_regime("SELL_OFF_CONFIRMED"))
    assert d.indicators.get("yes_pf_regime_blocked") == (
        "countertrend_yes_selloff_regime"
    ), d.indicators.get("yes_pf_regime_blocked")
    assert d.indicators.get("yes_pinned_fav_qualifies") is False
    assert d.indicators.get("decision_lane") != "pinned_fav" or (
        d.selected_outcome != "yes"
    )


def test_yes_pin_admits_in_rally_trend_aligned():
    """Trend-aligned pins are unaffected: YES pin in RALLY_CONFIRMED is
    with-trend and must still admit through the lane.  The label is aged
    past the trendside fresh-label arm (60s) — a just-flipped regime in a
    whipsaw tape is itself a block signature for taker entries."""
    d = _yes_pin_decision(directional_regime=_regime("RALLY_CONFIRMED", age_s=120.0))
    assert d.indicators.get("yes_pf_regime_blocked") is None
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"), d.no_trade_reason,
        d.indicators.get("bounded_domain_gate"),
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("yes_pinned_fav_qualifies") is True


def test_no_pin_admits_in_selloff_trend_aligned():
    """NO pin in SELL_OFF_CONFIRMED is with-trend and must still admit.
    Label aged past the trendside fresh-label arm as above."""
    d = _no_pin_decision(directional_regime=_regime("SELL_OFF_CONFIRMED", age_s=120.0))
    assert d.indicators.get("no_pf_regime_blocked") is None
    assert d.selected_outcome == "no", (
        d.indicators.get("no_block"), d.no_trade_reason,
        d.indicators.get("bounded_domain_gate"),
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("no_pinned_fav_qualifies") is True


def test_no_pin_admits_in_neutral_regime():
    """NEUTRAL regimes produce no countertrend block at all — lane probes
    are unaffected."""
    d = _no_pin_decision(directional_regime=_regime("NEUTRAL"))
    assert d.indicators.get("no_pf_regime_blocked") is None
    assert d.selected_outcome == "no", (
        d.indicators.get("no_block"), d.no_trade_reason,
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"


def test_no_pin_admits_without_regime():
    """No directional regime payload -> no veto (fail-open for missing
    regime, consistent with the normal path)."""
    d = _no_pin_decision(directional_regime=None)
    assert d.indicators.get("no_pf_regime_blocked") is None
    assert d.selected_outcome == "no", (
        d.indicators.get("no_block"), d.no_trade_reason,
    )


def test_guard_disable_restores_countertrend_admission(monkeypatch):
    """Kill switch: MERID_PINNED_FAV_REGIME_GUARD=0 restores the legacy
    behavior — countertrend deep-ITM pins admit again."""
    monkeypatch.setenv("MERID_PINNED_FAV_REGIME_GUARD", "0")
    monkeypatch.setattr(_td, "MERID_PINNED_FAV_REGIME_GUARD", False)
    d = _no_pin_decision(directional_regime=_regime("RALLY_CONFIRMED"))
    assert d.indicators.get("no_pf_regime_blocked") is None
    assert d.selected_outcome == "no", (
        d.indicators.get("no_block"), d.no_trade_reason,
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
