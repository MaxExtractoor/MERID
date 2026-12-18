"""Regression coverage for the pinned-favorite lane (2026-10-17).

The extreme-band audit found the market-regime classifier hard-disabled
both sides at >=91c / <=9c before economics ran — yet the measured
counterfactual showed 92-98c favorites at TTE 300-900s realizing
+1.9..+7.3c/contract (97.5-98.8% win, all five assets, both sides).

The lane removes only the *pre-economics* vetoes for that window; normal
economics (net-EV floor, reserves, evidence, throttle, book-flow,
edge-bias correction, model-edge floor) still decide admission.  These
tests pin the lane's window, terminal codes, precedence, and the
single-charge tail-LCB semantics — and confirm non-pinned candidates keep
the generic bounds.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import merid.prediction.trade_decision as _td
from merid.prediction import directional_regime as dr
from merid.prediction.trade_decision import compute_trade_decision


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    """Isolated durable-state + evidence env per test."""
    monkeypatch.setenv(
        "MERID_EVIDENCE_ESCAPE_STATE_PATH", str(tmp_path / "escape.json")
    )
    monkeypatch.setenv(
        "MERID_DIRECTIONAL_THROTTLE_PATH", str(tmp_path / "throttle.json")
    )
    # The lane's own durable daily counter must never read production state.
    monkeypatch.setenv(
        "MERID_PINNED_FAV_STATE_PATH", str(tmp_path / "pinned_fav.json")
    )
    # The repo .env arms maker mode for live; this file pins the taker-mode
    # semantics explicitly so the suite is .env-independent.
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MODE", "0")
    # 2026-12-14: .env leaks the cheap-tail canary (20-34c band authority)
    # and maker spread floor into tests.  The canary intercepts NO-side
    # entries in the 20-34c band (ALLOWED_SIDES defaults to yes-only) and
    # downgrades them regardless of normal-path economics.  The spread
    # floor leaks 0.05 from production where the test expects the 1.0
    # code default.  Pin both off/to-default so the suite is truly
    # .env-independent.
    monkeypatch.setattr(_td, "MERID_CHEAP_TAIL_CANARY_ENABLED", False)
    # 2026-12-18: the lane-mechanics contracts in this file were written
    # against raw-model economics (the tail artifact was stale/inactive
    # then).  The 2026-12-18 fresh-artifact refit made calibration active
    # and shifted every fixture's net edge; the contracts under test are
    # orthogonal to calibration, so pin it off for determinism.  The
    # production prior-driven economics are covered by the redesign
    # probe harness (tmp/probe_lane_decisions.py) and dedicated tests.
    monkeypatch.setattr(_td, "MERID_TAIL_CALIBRATION_ENABLED", False)
    for key, value in {
        "MERID_PINNED_FAV_ENABLED": "0",
        "MERID_PINNED_FAV_PRICE_LO": "92",
        "MERID_PINNED_FAV_PRICE_HI": "98",
        "MERID_PINNED_FAV_MIN_TTE_S": "300",
        "MERID_PINNED_FAV_MAX_TTE_S": "840",
        "MERID_PINNED_FAV_MIN_EV_CENTS": "2",
        # 2026-11-18: production sets the mid-window floor to 0.0 (TTE-
        # conditioned policy); this suite pins legacy single-floor
        # semantics so each test exercises the floor it names.  The
        # conditioned-floor tests below override this pin explicitly.
        "MERID_PINNED_FAV_MID_MIN_EV_CENTS": "-999",
        "MERID_MONEYNESS_EV_RELIEF_ENABLED": "0",
        "MERID_MONEYNESS_GATE_ENABLED": "0",
        "MERID_CONVICTION_GATE_ENABLED": "0",
        "MERID_EVIDENCE_CHALLENGE_MIN_RECENT_N": "3",
        "MERID_STREAM_CAL_ENABLED": "0",
        "MERID_EMPIRICAL_CAL_MODE": "off",
        # 2026-12-18: .env now arms the YES-only scoped side contract and
        # the lane cohort prior for production; lane-mechanics tests pin
        # the legacy both-sides contract and disable the prior so each
        # test exercises the semantics it names.  Dedicated coverage for
        # the scoped/prior behavior lives in the redesign tests below.
        "MERID_PINNED_FAV_SIDES": "yes,no",
        # 2026-12-18: production arms the cohort prior at 0.97 — it is now
        # integral to the lane's admission economics, so lane-mechanics
        # tests run with the production value.  Tests for pre-prior
        # machinery override per-case.
        "MERID_PINNED_FAV_COHORT_PRIOR_P": "0.97",
    }.items():
        monkeypatch.setenv(key, value)
    for side in ("YES", "NO"):
        monkeypatch.setenv(f"MERID_PRICE_CAP_EXCEPT_{side}", "0")
        for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
            monkeypatch.delenv(f"MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_{side}_{asset}", raising=False)
            monkeypatch.setenv(f"MERID_PRICE_CAP_EXCEPT_{asset}_{side}", "0")
    monkeypatch.setenv("MERID_PROVISIONAL_STATE_PATH", str(tmp_path / "provisional.json"))
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {}))
    monkeypatch.setattr(_td, "MERID_MARKET_ANCHOR_MIN_W", 0)
    monkeypatch.setattr(_td, "MERID_MARKET_ANCHOR_MAX_W", 0)
    monkeypatch.setattr(_td, "MERID_USE_REALIZED_VOL", False)
    monkeypatch.setattr(_td, "MERID_ANCHOR_VOL_TO_MARKET", False)
    # 2026-12-15: isolate lane-mechanics tests from the cheap-longshot FLB
    # guard, the restored escape-lane price floor, and the re-enabled
    # counter-model gate.  Several rescue-path tests construct synthetic
    # cheap entries (NO@30) whose admission exercised the escape probe —
    # the new production guards correctly veto that shape.  The guards
    # carry dedicated coverage in tests/test_audit_fixes_2026_12_14.py
    # and tests/test_counter_model_lotto_fixes_2026_12_15.py.
    monkeypatch.setenv("MERID_CHEAP_LOTTO_GUARD_ENABLED", "0")
    monkeypatch.setenv("MERID_ESCAPE_MIN_PRICE_CENTS", "1")
    monkeypatch.setattr(_td, "MERID_COUNTER_MODEL_GATE", False)
    yield


def _decision(asset: str = "ETH", **over):
    """Decision for a strongly pinned market: YES ask 93c, spot well clear
    of strike (raw Bachelier p_yes ~0.9999 -> capped at the lane p-cap)."""
    args = dict(
        run_id="pf_test",
        decision_id=f"pf_{asset}",
        ticker=f"KX{asset}15M-TEST",
        asset=asset,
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


# ------------------------------------------------------------ gate unit ----

def test_band_match_flag_independent():
    """Band match is flag-independent: the engine uses it to disable the
    normal qualify path at 92-98c even with the lane off."""
    assert dr.pinned_fav_band_match(92.0) is True
    assert dr.pinned_fav_band_match(98.0) is True
    assert dr.pinned_fav_band_match(95.5) is True
    assert dr.pinned_fav_band_match(91.9) is False   # 91c is break-even
    assert dr.pinned_fav_band_match(99.0) is False   # no payoff headroom
    assert dr.pinned_fav_band_match(None) is False
    assert dr.pinned_fav_band_match(50.0) is False


def test_reachable_requires_armed_band_tte(monkeypatch):
    monkeypatch.delenv("MERID_PINNED_FAV_ENABLED", raising=False)
    assert dr.pinned_fav_reachable(93.0, 600.0) is False
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    assert dr.pinned_fav_reachable(93.0, 600.0) is True
    assert dr.pinned_fav_reachable(93.0, 299.0) is False   # below lane TTE
    assert dr.pinned_fav_reachable(93.0, 841.0) is False   # above live bound
    assert dr.pinned_fav_reachable(90.0, 600.0) is False   # out of band
    assert dr.pinned_fav_reachable(93.0, None) is False


def test_block_inert_when_disabled():
    blk = dr.pinned_fav_block(side_price_cents=93.0, net_ev_cents=5.0,
                              tte_seconds=600.0)
    assert blk is None


def test_pinned_fav_side_scope_is_fail_closed_when_restricted(monkeypatch):
    """The live early-pin cohort is YES-only; a scoped lane must not admit
    the mirror-image NO pin merely because it shares the same price band."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "2.0")
    monkeypatch.setenv("MERID_PINNED_FAV_SIDES", "yes")
    assert dr.pinned_fav_block(93.0, 5.0, 600.0, held_side="yes") is None
    assert dr.pinned_fav_block(93.0, 5.0, 600.0, held_side="no") == "pinned_fav_side"
    assert dr.pinned_fav_block(93.0, 5.0, 600.0, held_side=None) == "pinned_fav_side"


def test_block_each_failure_named(monkeypatch):
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "2.0")
    assert dr.pinned_fav_block(91.0, 5.0, 600.0) == "pinned_fav_band"
    assert dr.pinned_fav_block(99.0, 5.0, 600.0) == "pinned_fav_band"
    assert dr.pinned_fav_block(93.0, 5.0, 200.0) == "pinned_fav_tte"
    assert dr.pinned_fav_block(93.0, 5.0, None) == "pinned_fav_tte"
    assert dr.pinned_fav_block(93.0, 1.5, 600.0) == "pinned_fav_low_ev"
    assert dr.pinned_fav_block(93.0, None, 600.0) == "pinned_fav_low_ev"
    assert dr.pinned_fav_block(93.0, 2.5, 600.0) is None


def test_block_negative_floor_probe(monkeypatch):
    """Bounded-probe semantics: a negative lane floor admits negative-net
    candidates down to the floor (the probe domain), vetoes below it."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    assert dr.pinned_fav_block(93.0, -4.0, 600.0) is None
    assert dr.pinned_fav_block(93.0, -6.0, 600.0) is None
    assert dr.pinned_fav_block(93.0, -6.5, 600.0) == "pinned_fav_low_ev"


def test_mid_window_requires_nonnegative_ev(monkeypatch):
    """2026-11-18 external-tape epoch: parity-priced mid-window favorites
    are the measured -EV cohort (PMP tape: -0.76c/contract at TTE>150s on
    1,258 KXBTC15M windows; moltbook live bot: -2% on 993 trades at
    4-8min).  Past the late boundary the lane requires non-negative model
    net edge; the bounded probe floor only binds inside the
    settlement-convergence window where the 60-print settlement average
    makes the pin structurally stronger than its price."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-3.0")
    monkeypatch.setenv("MERID_PINNED_FAV_MID_MIN_EV_CENTS", "0.0")
    monkeypatch.setenv("MERID_PINNED_FAV_LATE_TTE_S", "150")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_TTE_S", "45")
    # Mid-window: parity/negative model edge vetoes — both 2026-11-18
    # pin-break losses (edge -5.6c / -5.0c at TTE ~330s) sit here.
    assert dr.pinned_fav_block(93.0, -0.5, 300.0) == "pinned_fav_low_ev"
    assert dr.pinned_fav_block(93.0, -5.6, 330.0) == "pinned_fav_low_ev"
    # Mid-window with genuine model edge still admits.
    assert dr.pinned_fav_block(93.0, 0.0, 300.0) is None
    assert dr.pinned_fav_block(93.0, 0.5, 300.0) is None
    # Settlement-convergence window: the bounded probe floor still binds.
    assert dr.pinned_fav_block(93.0, -3.0, 120.0) is None
    assert dr.pinned_fav_block(93.0, -3.5, 120.0) == "pinned_fav_low_ev"


def test_late_tte_at_max_disables_mid_floor(monkeypatch):
    """Rollback key: pushing the late boundary to the window max disables
    the mid-window floor entirely — the flat probe floor then applies
    everywhere as before the split."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-3.0")
    monkeypatch.setenv("MERID_PINNED_FAV_MID_MIN_EV_CENTS", "0.0")
    monkeypatch.setenv("MERID_PINNED_FAV_LATE_TTE_S", "840")
    assert dr.pinned_fav_block(93.0, -3.0, 300.0) is None
    assert dr.pinned_fav_block(93.0, -3.5, 300.0) == "pinned_fav_low_ev"


def test_mid_floor_never_widens_past_probe_floor(monkeypatch):
    """A mid floor looser than the base floor cannot widen admission:
    the effective bound is max(base, mid)."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-3.0")
    monkeypatch.setenv("MERID_PINNED_FAV_MID_MIN_EV_CENTS", "-20.0")
    assert dr.pinned_fav_block(93.0, -3.5, 300.0) == "pinned_fav_low_ev"
    assert dr.pinned_fav_block(93.0, -3.0, 300.0) is None


def test_block_daily_cap(monkeypatch):
    """The lane's own durable daily cap: an otherwise-clean gate reports
    pinned_fav_daily_cap once the submission counter reaches the max."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_DAILY_MAX", "3")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    import os as _os
    _p = _os.environ["MERID_PINNED_FAV_STATE_PATH"]
    for _ in range(3):
        dr.record_pinned_fav_submission(_p)
    assert dr.pinned_fav_fills_today(_p) == 3
    assert dr.pinned_fav_cap_remaining(_p) == 0
    assert dr.pinned_fav_block(95.0, 5.0, 600.0) == "pinned_fav_daily_cap"
    # Counter resets on a new UTC day.
    import time as _t
    _tomorrow = _t.time() + 90000.0
    assert dr.pinned_fav_cap_remaining(_p, now=_tomorrow) == 3


def test_lane_in_bounded_set():
    """Bounded sizing is non-negotiable for a probe lane whose claimed edge
    can be negative — membership gives the 1-contract cap + probe
    restriction (post-only when evidence-refused or LCB<=0)."""
    assert "pinned_fav" in _td.BOUNDED_POST_ONLY_LANES


# ------------------------------------------------------- engine admission ----

def test_lane_disabled_owns_terminal_reason():
    """conftest pins the lane off — a 92-98c candidate still reports the
    lane's reserved-window label, never an ordinary-gate reason."""
    d = _decision()
    assert d.selected_outcome is None
    assert d.indicators.get("yes_block") == "pinned_fav_disabled"


# ------------------------------------------------- rescue-lane semantics ----
# 2026-11-17: ``pinned_fav_band_match`` is flag-independent, but it must
# suppress the ordinary qualify path only when the lane actually claims the
# side (``_X_pf_qualifies``), not merely because the price sits in-band.  A
# band price that fails the lane's own gates — disarmed, or a strict-gate
# rejection — stays reachable by the normal path on genuine positive edge;
# a disabled lane can no longer dead-zone its window.  A synthetic 65-75c
# band exercises the semantic: real-band (92-98c) favorites cannot clear the
# ordinary path's near-certainty min_p (~0.997), so the rescue is verified at
# a price where the ordinary gates can actually pass.

def _boost_side_edge(monkeypatch, side="yes", p_selected=0.90):
    """Simulate a genuine model/market divergence on one breakdown so the
    ordinary path sees real positive edge.  ``compute_edge`` is the single
    funnel both breakdowns pass through; boosting only the requested side
    keeps the opposite side honest."""
    orig = _td.compute_edge
    # For YES, p_selected == p_yes; for NO, p_selected == 1 - p_yes.
    p_yes_arg = p_selected if side == "yes" else 1.0 - p_selected

    def _wrap(p_yes, selected_side, **kw):
        if selected_side == side:
            p_yes = p_yes_arg
        return orig(p_yes=p_yes, selected_side=selected_side, **kw)

    monkeypatch.setattr(_td, "compute_edge", _wrap)


def _rescue_decision(ask=70.0):
    return _decision(
        spot_price=105.0,
        yes_bid_cents=ask - 2.0, yes_ask_cents=ask,
        no_bid_cents=100.0 - ask, no_ask_cents=100.0 - ask + 2.0,
    )


def test_rescue_disabled_lane_normal_path_admits(tmp_path, monkeypatch):
    """pf disarmed + in-band + positive edge -> the ordinary path admits; the
    flag-independent band match alone no longer dead-zones the window."""
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_LO", "65")
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_HI", "75")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    _boost_side_edge(monkeypatch, "yes")
    d = _rescue_decision()
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"), getattr(d, "no_trade_reason", None),
    )
    assert d.indicators.get("yes_pinned_fav_price") is True    # in-band
    assert d.indicators.get("yes_pinned_fav_qualifies") is False  # lane did not claim
    # Admitted via the ordinary path, never stamped as the pf lane.
    assert d.indicators.get("decision_lane") != "pinned_fav"
    assert d.indicators.get("entry_lane") != "pinned_fav"


def test_rescue_lane_gate_fail_normal_path_admits(tmp_path, monkeypatch):
    """pf armed but its strict gate rejects (impossible EV floor) -> the side
    is not lane-owned, so the ordinary path still admits on genuine edge."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_LO", "65")
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_HI", "75")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "50")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    _boost_side_edge(monkeypatch, "yes")
    d = _rescue_decision()
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"), getattr(d, "no_trade_reason", None),
    )
    assert d.indicators.get("yes_pinned_fav_block") == "pinned_fav_low_ev"
    assert d.indicators.get("yes_pinned_fav_qualifies") is False
    assert d.indicators.get("decision_lane") != "pinned_fav"
    assert d.indicators.get("entry_lane") != "pinned_fav"


def test_rescue_no_side_symmetric(tmp_path, monkeypatch):
    """The NO side rescues identically: an in-band NO price whose pf gate
    fails still reaches the ordinary path on positive edge."""
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_LO", "25")
    monkeypatch.setenv("MERID_PINNED_FAV_PRICE_HI", "35")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    # NO-favored book: NO ask ~30c inside the synthetic 25-35 band.
    _boost_side_edge(monkeypatch, "no", 0.90)
    d = _decision(
        spot_price=95.0,                       # spot below strike -> NO fav
        yes_bid_cents=68.0, yes_ask_cents=70.0,
        no_bid_cents=28.0, no_ask_cents=30.0,
    )
    assert d.selected_outcome == "no", (
        d.indicators.get("no_block"), getattr(d, "no_trade_reason", None),
    )
    assert d.indicators.get("no_pinned_fav_price") is True
    assert d.indicators.get("no_pinned_fav_qualifies") is False
    assert d.indicators.get("decision_lane") != "pinned_fav"
    assert d.indicators.get("entry_lane") != "pinned_fav"


def test_rescue_pf_owned_admission_unchanged(tmp_path, monkeypatch):
    """When the lane DOES qualify, ownership is unchanged: the decision is
    stamped pinned_fav and the ordinary path is not double-admitted."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision()   # strong 93c YES pin, pf band 92-98 (fixture default)
    assert d.selected_outcome == "yes"
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("entry_lane") == "pinned_fav"
    assert d.indicators.get("yes_pinned_fav_qualifies") is True


def _write_live_evidence(tmp_path, cells):
    """Minimal live-evidence artifact so the evidence loop runs in tests."""
    import json, time
    p = tmp_path / "live_evidence.json"
    p.write_text(json.dumps({
        "version": 2,
        "generated_at": time.time(),
        "halflife_days_primary": 7,
        "cells": {"7": cells},
    }))
    return str(p)


def test_lane_admits_strong_pin(tmp_path, monkeypatch):
    """Armed lane + strong pin (spot >> strike): the 93c YES ask admits,
    stamps both lane fields, and survives the tail-LCB bounded-domain gate
    (single model-risk charge).  The claimed net is negative under the
    legacy reserve stack (~-4c) — the bounded negative floor is exactly
    the probe domain the lane exists to evaluate."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision()
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"), d.no_trade_reason,
        d.indicators.get("bounded_domain_gate"),
        d.indicators.get("yes_admission_reason"),
        d.indicators.get("evidence_yes"),
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("entry_lane") == "pinned_fav"
    assert d.indicators.get("yes_pinned_fav_qualifies") is True
    bdg = d.indicators.get("bounded_domain_gate") or {}
    # Single-charge LCB: basis is net_edge, not net_edge - model_risk.
    assert bdg.get("lcb_basis") == "pinned_fav_net_edge"
    # Lane admission owner must attribute to pinned_fav, not the shared
    # escape lane.
    assert d.indicators.get("yes_admission_owner") == "pinned_fav"


def test_lane_probe_floor_still_binds(monkeypatch):
    """Floor above the redesigned net: the same strong pin stays vetoed.
    Post-redesign the cohort prior lifts the 93c YES pin to ~+3.7c net in
    this fixture, so the binding-floor contract is exercised with a floor
    strictly above that claim — the mechanism (net < floor -> veto) is
    what is pinned here."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "4.5")
    d = _decision()
    ind = d.indicators
    # The lane floor mechanism itself: qualification denied, veto recorded.
    assert ind.get("yes_pinned_fav_qualifies") is False
    assert ind.get("yes_block") == "pinned_fav_low_ev"
    # 2026-12-18 redesign note: this test previously asserted full
    # non-admission.  That contract was an artifact of the pre-redesign
    # negative-EV probe world (net ~= -4c — nothing could admit it).  With
    # the cohort prior the 93c pin claim is genuinely positive (~+4c), so
    # the generic positive-edge probe path may still own the admission
    # when the operator floor denies lane qualification — the floor bounds
    # lane ownership, not positive-EV trading.  Production runs the
    # evidence-backed -3c floor under which the cohort qualifies outright
    # (probe harness: 92c +3.48c / 93c +2.54c / 95c +0.66c net).
    if d.selected_outcome is not None:
        assert "pinned_fav" in str(ind.get("yes_admission_reason") or "")


def test_lane_rejects_short_tte(monkeypatch):
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    d = _decision(seconds_to_expiry=200.0)
    assert d.selected_outcome is None
    assert d.indicators.get("yes_block") == "pinned_fav_tte"


def test_lane_rejects_weak_ev(monkeypatch):
    """A pin where the model barely clears the ask fails the lane's own
    net-EV floor — spot barely above strike keeps p ~0.95-0.96 so the
    claimed net edge is below 2c."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    d = _decision(spot_price=100.05)   # p_yes ~0.5-0.6: no edge at 93c
    assert d.selected_outcome is None
    assert d.indicators.get("yes_block") in (
        "pinned_fav_low_ev", "edge_below_threshold_yes",
        "model_edge_floor", "evidence_soft_penalty_insufficient_yes",
        "evidence_challenge_insufficient_yes",
    )


def test_no_side_mirror(monkeypatch):
    """NO at 93c (yes_bid=7 -> no_price=93) uses the same lane machinery."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    # 2026-10-24: the lane now honors audited per-asset moneyness caps
    # (.env ETH-NO=89 would veto 93c); pin above the price to keep this
    # test about the mirror machinery, not the cap gate.
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_ETH", "95")
    d = _decision(
        spot_price=99.0,              # spot well below strike: p_no ~0.99
        yes_bid_cents=7.0, yes_ask_cents=9.0,
        no_bid_cents=91.0, no_ask_cents=93.0,
    )
    assert d.selected_outcome == "no", (
        d.indicators.get("no_block"), d.no_trade_reason,
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("no_pinned_fav_qualifies") is True


# ------------------------------------------- NO-side mirror cap override ----
#
# 2026-10-27: ``MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_{SIDE}_{ASSET}`` is the
# lane-scoped cap.  The audited per-asset NO caps (79/89/75/75/1) measured
# the <90c normal-path pockets — they were never measured on the >=90c
# maker band but vetoed the entire NO side of the lane, leaving 90-98c
# entries structurally YES-only.  The override restores the YES-side
# in-lane semantics for explicitly un-capped assets without touching the
# normal-path or settlement-lane caps.

def test_no_side_lane_cap_veto_without_override(monkeypatch):
    """With the audited cap live and no lane override, NO@93 is the exact
    veto the 2026-10-27 YES-skew audit measured: the in-band side dies as
    pinned_fav_moneyness_cap and the normal path is reserved by the band."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    monkeypatch.setenv("MERID_MONEYNESS_PRICE_CAPS_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_SIDES", "yes,no")
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_ETH", "89")
    monkeypatch.delenv("MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_NO_ETH",
                       raising=False)
    blk = dr.pinned_fav_block(
        side_price_cents=93.0, net_ev_cents=5.0, tte_seconds=600.0,
        held_side="no", asset="ETH",
    )
    assert blk == "pinned_fav_moneyness_cap"
    d = _decision(
        spot_price=99.0,
        yes_bid_cents=7.0, yes_ask_cents=9.0,
        no_bid_cents=91.0, no_ask_cents=93.0,
    )
    assert d.selected_outcome is None
    assert d.indicators.get("no_block") == "pinned_fav_moneyness_cap"
    assert d.indicators.get("no_pinned_fav_qualifies") is False


def test_no_side_lane_cap_override_mirrors_yes(tmp_path, monkeypatch):
    """The lane-scoped override admits the NO favorite exactly like YES:
    same band, same strict gate, same lane stamp — the audited <90c cap
    no longer reaches into a domain it never measured."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_ETH", "89")
    monkeypatch.setenv("MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_NO_ETH", "98")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(
        spot_price=99.0,              # spot well below strike: p_no ~0.99
        yes_bid_cents=7.0, yes_ask_cents=9.0,
        no_bid_cents=91.0, no_ask_cents=93.0,
    )
    assert d.selected_outcome == "no", (
        d.indicators.get("no_block"), d.no_trade_reason,
        d.indicators.get("no_admission_reason"),
        d.indicators.get("evidence_no"),
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("entry_lane") == "pinned_fav"
    assert d.indicators.get("no_pinned_fav_qualifies") is True


def test_lane_cap_override_is_lane_scoped(monkeypatch):
    """The override must not leak into the normal path or the settlement
    lane: both keep consulting the audited per-asset cap."""
    monkeypatch.setenv("MERID_MONEYNESS_GATE_ENABLED", "1")
    monkeypatch.setenv("MERID_MONEYNESS_PRICE_CAPS_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_SIDES", "yes,no")
    monkeypatch.setenv("MERID_PINNED_FAV_LATE_TTE_S", "840")
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_ETH", "89")
    monkeypatch.setenv("MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_NO_ETH", "98")
    # Normal-path gate still vetoes the audited domain.
    assert (
        dr.entry_price_cap_block_reason(95.0, side="no", asset="ETH")
        == "entry_price_cap_95c_gt_89c"
    )
    # Lane resolver sees the override instead.
    assert dr._moneyness_max_entry_price_cents("no", "ETH") == 98.0
    # Unset assets keep the audited veto (XRP mirror of XRP-YES@89).
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_XRP", "1")
    assert (
        dr.pinned_fav_block(
            side_price_cents=93.0, net_ev_cents=5.0, tte_seconds=600.0,
            held_side="no", asset="XRP",
        )
        == "pinned_fav_moneyness_cap"
    )


def _refused_cells():
    """Scored-level refusal shaped like the live DOGE@92c observation:
    the matched price cell is sparse-but-winning while the cross-price
    side prior drags the pooled posterior far below the 93c breakeven —
    CELL_EVIDENCE_INSUFFICIENT, non-toxic."""
    return {
        # Scored price-matched cell: the cohort's own record is winning
        # (~95.5% like the live DOGE@92 cell) but thin.
        "ETH|yes|90-100|mid": {"w": 10.0, "l": 0.5, "n_eff": 10.5,
                               "n_raw": 60},
        # Dense cheap-side losers: drag the LOO `side` parent mean toward
        # ~0.3 so the sparse pinned cell's posterior lands far below its
        # own cost basis (the pooled-prior contamination observed live).
        "ETH|yes|40-60|mid": {"w": 20.0, "l": 40.0, "n_eff": 60.0,
                              "n_raw": 300},
        "BTC|yes|40-60|mid": {"w": 8.0, "l": 22.0, "n_eff": 30.0,
                              "n_raw": 150},
    }


def test_refused_evidence_demotes_to_probe(tmp_path, monkeypatch):
    """Inside the armed band a non-toxic evidence refusal demotes to the
    lane's bounded probe (commit 3ef44817 design): admission owner is
    pinned_fav, the refusal is recorded as an override label, and the
    decision still clears the lane gate (floor/TTE/cap)."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-8.0")
    monkeypatch.setenv("MERID_EVIDENCE_MIN_CELL_NEFF", "4")
    monkeypatch.setenv("MERID_EVIDENCE_MIN_PARENT_NEFF", "8")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH",
        _write_live_evidence(tmp_path, _refused_cells()),
    )
    d = _decision()
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"), d.no_trade_reason,
        d.indicators.get("yes_admission_reason"),
        d.indicators.get("evidence_yes"),
    )
    assert d.indicators.get("yes_admission_owner") == "pinned_fav"
    assert d.indicators.get("yes_admission_decision") == "allowed"
    assert str(
        d.indicators.get("yes_admission_reason") or ""
    ).startswith("pinned_fav_probe:")
    assert (
        d.indicators.get("yes_evidence_override")
        == "pinned_fav_refused_probe"
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("entry_lane") == "pinned_fav"


def test_refused_evidence_demotion_lane_disabled(tmp_path, monkeypatch):
    """Same refused cell with the lane OFF stays a hard block owned by
    evidence_escape — the demotion is lane-scoped, not a global evidence
    bypass."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "0")
    monkeypatch.setenv("MERID_EVIDENCE_MIN_CELL_NEFF", "4")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH",
        _write_live_evidence(tmp_path, _refused_cells()),
    )
    d = _decision()
    assert d.selected_outcome is None
    assert d.indicators.get("yes_admission_owner") != "pinned_fav"
    assert "pinned_fav_probe" not in str(
        d.indicators.get("yes_admission_reason") or ""
    )


def test_refused_evidence_hard_block_not_demoted(tmp_path, monkeypatch):
    """A dense toxic cell (matching_hard_block) must NOT demote — the lane
    probes unproven cohorts, never measured losers.

    2026-12-18: the veto machinery is exercised with the cohort prior
    disabled.  In production the prior makes in-cohort edge positive, and
    the 2026-11-18 self-sealing amendment (``net_ev < 0`` condition)
    deliberately does not veto positive-edge claims: the cell record is
    population-mixed (dominated by the old mid-window/late toxic entries
    the redesign's TTE window excludes) and cannot refute the exact
    first-touch cohort the prior prices.  Live validation of the cohort
    is the fixed-1ct probe measurement loop's job, not the mixed cell
    record's.  The negative-edge veto path tested here still binds every
    claim the prior does not carry."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_COHORT_PRIOR_P", "0")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-8.0")
    monkeypatch.setenv("MERID_EVIDENCE_HARD_BLOCK_MODE", "veto")
    monkeypatch.setenv("MERID_EVIDENCE_MIN_CELL_NEFF", "4")
    toxic = {
        # Dense measured loser at the candidate's own price bucket.
        "ETH|yes|90-100|mid": {"w": 15.0, "l": 45.0, "n_eff": 60.0,
                               "n_raw": 400},
    }
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH",
        _write_live_evidence(tmp_path, toxic),
    )
    d = _decision()
    assert d.selected_outcome is None
    # The lane owns the terminal reason: the scored level's own measured
    # win rate (25% at a ~93c breakeven) is a demonstrated loss, so the
    # refusal is NOT demoted to a probe — reported as the lane's measured
    # -loss veto (or the toxic-cell veto if the hard block fired first).
    assert d.indicators.get("yes_admission_reason") in (
        "pinned_fav_measured_loss",
        "matching_toxic_cell",
    )
    assert "pinned_fav_probe" not in str(
        d.indicators.get("yes_admission_reason") or ""
    )


def test_refused_probe_still_hits_lane_floor(tmp_path, monkeypatch):
    """The demotion lifts only the evidence veto — a weak pin whose claim
    misses the lane floor is still vetoed by pinned_fav_low_ev."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-8.0")
    monkeypatch.setenv("MERID_EVIDENCE_MIN_CELL_NEFF", "4")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH",
        _write_live_evidence(tmp_path, _refused_cells()),
    )
    d = _decision(spot_price=100.02)  # p_yes ~ coin flip: deeply negative claim
    assert d.selected_outcome is None
    assert d.indicators.get("yes_block") == "pinned_fav_low_ev"


def test_normal_band_candidates_unaffected(monkeypatch):
    """A balanced-market candidate keeps the generic p-cap and formula
    lane — the pinned lane's machinery never touches 10-75c prices."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    d = _decision(
        spot_price=100.05,
        yes_bid_cents=40.0, yes_ask_cents=42.0,
        no_bid_cents=58.0, no_ask_cents=60.0,
    )
    # Whatever the economics decide, the pinned lane fields must be absent.
    assert d.indicators.get("decision_lane") != "pinned_fav"
    assert d.indicators.get("entry_lane") != "pinned_fav"
    assert d.indicators.get("yes_pinned_fav_price") is False
    assert d.indicators.get("no_pinned_fav_price") is False


def test_pcap_headroom_only_in_band(monkeypatch):
    """The lane p-cap applies only inside the band: a pinned YES admits
    p_selected > 0.95 while a normal-band decision never exceeds 0.95."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    d = _decision()
    yes_bd = d.yes_edge_breakdown
    assert yes_bd is not None and yes_bd.p_selected > 0.95
    d2 = _decision(
        spot_price=100.05,
        yes_bid_cents=40.0, yes_ask_cents=42.0,
        no_bid_cents=58.0, no_ask_cents=60.0,
    )
    for bd in (d2.yes_edge_breakdown, d2.no_edge_breakdown):
        if bd is not None:
            assert bd.p_selected <= 0.95 + 1e-9


# ------------------------------------------------- escape-path plumbing ----

class _Slice:
    def __init__(self, yes_imb=None, no_imb=None):
        self.rti_returns = {}
        self.book_imbalance_yes = yes_imb
        self.book_imbalance_no = no_imb


class _Snap:
    def __init__(self, slices):
        self.by_asset = slices


def test_escape_bookflow_respects_price_exemption(monkeypatch):
    """2026-10-17: the escape path omitted ``held_price_cents`` when calling
    ``bookflow_block_reason``, silently dropping the measured >=50c
    exemption the main gate applies (SOL no@92c/TTE339 vetoed
    evidence_escape_bookflow).  In-band pinned candidates must see the
    exemption; below-floor candidates keep the veto."""
    monkeypatch.setenv("MERID_BOOKFLOW_EXEMPT_MIN_PRICE_CENTS", "50")
    monkeypatch.setenv("MERID_BOOKFLOW_IMB_BLOCK", "0.45")
    snap = _Snap({"SOL": _Slice(yes_imb=0.60)})
    kw = dict(
        asset="SOL", side="no",
        net_ev_cents=-6.0, required_edge_cents=-8.0,
        seconds_to_expiry=339.0,       # outside escape late-window 120-240
        spot_price=None, strike_price=None, annualized_vol=None,
        feature_snapshot=snap, dir_regime=None,
    )
    # In the pinned band (92c >= 50c floor): exempt, no bookflow veto.
    assert _td._evidence_escape_veto_reason(price_cents=92.0, **kw) is None
    # Below the exemption floor (35c < 50c, outside the 40-60c knife band):
    # the measured-protective veto still applies.
    assert (
        _td._evidence_escape_veto_reason(price_cents=35.0, **kw)
        == "evidence_escape_bookflow"
    )


def test_pf_admission_stamps_lane_bound_pair(tmp_path, monkeypatch):
    """2026-10-17: a lane-admitted side must stamp the pair it was actually
    enforced on — (net_ev, lane floor) — into the fields the allocator's
    EDGE re-check compares.  Stamping the generic route bound + EPC-LCB
    re-vetoed the emitted cohort live (SOL no@93: cap consumed, then
    EXPECTED_VALUE_BELOW_MINIMUM with gate_ev=-1.9c vs bound=+4.0c)."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-8.0")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision()
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"), d.no_trade_reason,
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    # Allocator-facing pair: bound is the lane floor, compared quantity is
    # the net_ev the lane's pinned_fav_block enforced — not the generic
    # route bound and not the EPC-LCB.
    assert d.indicators.get("yes_effective_required_edge_cents") == -8.0
    yes_bd = d.yes_edge_breakdown
    assert yes_bd is not None
    assert d.indicators.get("yes_gate_ev_cents") == pytest.approx(
        float(yes_bd.net_edge) * 100.0, abs=1e-6
    )
    assert d.indicators.get("yes_effective_gate_edge_cents") == -8.0
    assert d.indicators.get("yes_true_shortfall_cents") == pytest.approx(
        max(0.0, -8.0 - float(yes_bd.net_edge) * 100.0), abs=1e-6
    )


def test_non_pf_side_keeps_generic_stamps(tmp_path, monkeypatch):
    """The lane stamp substitution is lane-scoped: a normal-band decision's
    effective bound stays the generic post-caution bound."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(
        spot_price=100.05,
        yes_bid_cents=40.0, yes_ask_cents=42.0,
        no_bid_cents=58.0, no_ask_cents=60.0,
    )
    assert d.indicators.get("decision_lane") != "pinned_fav"
    # Neither side sits in the lane band, so the lane floor must not leak
    # into the allocator-facing bound: generic bounds are non-negative.
    assert d.indicators.get("yes_pinned_fav_qualifies") is False
    assert d.indicators.get("no_pinned_fav_qualifies") is False
    for pfx in ("yes", "no"):
        bound = d.indicators.get(f"{pfx}_effective_required_edge_cents")
        if bound is not None:
            assert bound >= 0.0


def test_selected_decision_stamps_lane_floor_into_min_required_edge(
    tmp_path, monkeypatch
):
    """Router submit-time revalidation derives the permitted limit from
    intent.min_required_edge (max_price = p_held - fee - reserves -
    required_edge).  Stamping the positive formula threshold capped
    max_price at ~85c and rejected every live pinned emit
    (``limit=92 > max_price=85`` on the 2026-10-20 live XRP YES@92
    reprice).  The lane floor is the honest admission bound and must
    reach the intent."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision()
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"), d.no_trade_reason,
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    # min_required_edge is a probability fraction: -6c floor -> -0.06.
    # The formula threshold is always positive, so a negative stamp
    # proves the lane floor flowed through to the intent.
    assert float(d.min_required_edge) == pytest.approx(-0.06, abs=1e-9)


def test_non_pinned_selection_keeps_positive_min_required_edge(
    tmp_path, monkeypatch
):
    """A vetoed/no-trade decision must not carry the negative lane floor:
    the stamp is selection-scoped, not lane-armed-global."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-6.0")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(seconds_to_expiry=200.0)  # outside the lane TTE window
    assert d.selected_outcome is None
    assert float(d.min_required_edge) >= 0.0

# ------------------------------------------------- maker mode (2026-10-20) ----
# External real-money evidence converted the lane from ask-taker to resting
# bid: the same favorite contracts clear costs only at the bid in the 80s
# with a reachability filter (Pondletter filtered favorite maker +2.07c/
# contract over 1,459 fills vs -0.26c unfiltered; taker-vs-bid twin -6c/fill
# on identical signals).  These tests pin the mode-aware bounds, the min-p
# pin filter, the taker-probe lockout, and the bid-basis lane stamp.


@pytest.fixture
def _maker_mode(monkeypatch):
    """Arm maker mode with the live band/window/filter settings."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MODE", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_LO", "82")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_HI", "91")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MIN_TTE_S", "121")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MAX_TTE_S", "420")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MIN_EV_CENTS", "-12")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MIN_P", "0.85")
    # 2026-12-14: .env leaks 0.05 for the spread floor; pin the code
    # default the tests were written against.
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MIN_SPREAD_CENTS", "1.0")
    # Legacy single-floor semantics; the conditioned-floor tests pin their
    # own mid-window bound explicitly.
    monkeypatch.setenv("MERID_PINNED_FAV_MID_MIN_EV_CENTS", "-999")
    yield


def test_maker_mode_band_recentered_on_bid_window(_maker_mode):
    assert dr.pinned_fav_band_match(82.0) is True
    assert dr.pinned_fav_band_match(85.0) is True
    assert dr.pinned_fav_band_match(91.0) is True
    # The taker band is gone: an in-band resting bid cannot exist at the ask.
    assert dr.pinned_fav_band_match(92.0) is False
    assert dr.pinned_fav_band_match(98.0) is False
    assert dr.pinned_fav_band_match(81.0) is False


def test_maker_mode_tte_window(_maker_mode):
    # 121-420s: is_late swallows <=120s, early-window pins are not the cohort.
    assert dr.pinned_fav_reachable(85.0, 200.0) is True
    assert dr.pinned_fav_reachable(85.0, 121.0) is True
    assert dr.pinned_fav_reachable(85.0, 420.0) is True
    assert dr.pinned_fav_reachable(85.0, 120.0) is False
    assert dr.pinned_fav_reachable(85.0, 500.0) is False


def test_maker_mode_min_p_is_the_filter(_maker_mode):
    """The reachability filter is the whole edge: identical favorite
    quoting without it measured -0.26c over 3,230 fills.  p is the
    Bachelier z-distance Phi(d/sigma*sqrt(T)) in our units."""
    assert dr.pinned_fav_block(85.0, -1.0, 200.0, p_selected=0.90) is None
    assert dr.pinned_fav_block(
        85.0, -1.0, 200.0, p_selected=0.80
    ) == "pinned_fav_maker_low_p"
    # Fail closed when the claim is unavailable — an unpriced pin is not
    # a filtered pin.
    assert dr.pinned_fav_block(
        85.0, -1.0, 200.0, p_selected=None
    ) == "pinned_fav_maker_no_p"


def test_maker_mode_min_ev_floor_bounded(_maker_mode):
    # -12c bounded probe floor: admits the measured claim distribution
    # (-9..-3c under the reserve stack), rejects mispriced pins.  The
    # min-p gate is the discriminator; the floor bounds the probe.
    assert dr._pinned_fav_min_ev_cents() == pytest.approx(-12.0)
    assert dr.pinned_fav_block(
        85.0, -13.0, 200.0, p_selected=0.90
    ) == "pinned_fav_low_ev"
    assert dr.pinned_fav_block(85.0, -10.0, 200.0, p_selected=0.90) is None


def test_maker_mode_taker_probe_off(monkeypatch, _maker_mode):
    """No taker emissions in maker mode even if the probe flag is set —
    the 92-98c ask-taker is the measured-losing configuration."""
    monkeypatch.setenv("MERID_PINNED_FAV_TAKER_PROBE", "1")
    assert dr.pinned_fav_taker_probe() is False


def test_taker_mode_taker_probe_flag_still_honored(monkeypatch):
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MODE", "0")
    monkeypatch.setenv("MERID_PINNED_FAV_TAKER_PROBE", "0")
    assert dr.pinned_fav_taker_probe() is False
    monkeypatch.setenv("MERID_PINNED_FAV_TAKER_PROBE", "1")
    assert dr.pinned_fav_taker_probe() is True


def test_maker_mode_min_spread_floor(_maker_mode):
    # Converged favorite books run 1-2c spreads; the floor only refuses
    # locked books where no resting price exists.
    assert dr.pinned_fav_maker_min_spread_cents() == pytest.approx(1.0)


def test_maker_mode_bid_priced_selection_stamps_lane(
    tmp_path, monkeypatch, _maker_mode
):
    """The bid-priced maker_bid pass is the lane's vehicle: an in-band
    own-side bid at 85c stamps decision_lane=pinned_fav so the
    allocator/slot/loop/router lane-aware bounds follow the mode."""
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(
        seconds_to_expiry=200.0,
        spot_price=101.0,
        yes_bid_cents=85.0,
        yes_ask_cents=87.0,
        no_bid_cents=13.0,
        no_ask_cents=15.0,
        entry_price_basis="bid",
        adverse_selection_reserve=0.04,
        route="maker_bid",
    )
    assert d.selected_outcome == "yes", (
        d.indicators.get("yes_block"),
        d.no_trade_reason,
        d.indicators.get("yes_pinned_fav_block"),
    )
    assert d.indicators.get("decision_lane") == "pinned_fav"
    assert d.indicators.get("yes_pinned_fav_qualifies") is True


def test_maker_mode_low_p_bid_does_not_select(
    tmp_path, monkeypatch, _maker_mode
):
    """A resting favorite bid without a strong pin claim is the
    unfiltered configuration that measured -0.26c — it must not admit."""
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(
        seconds_to_expiry=200.0,
        spot_price=100.02,  # nearly on strike -> weak z-distance claim
        yes_bid_cents=85.0,
        yes_ask_cents=87.0,
        no_bid_cents=13.0,
        no_ask_cents=15.0,
        entry_price_basis="bid",
        adverse_selection_reserve=0.04,
        route="maker_bid",
    )
    assert d.selected_outcome != "yes" or (
        d.indicators.get("decision_lane") != "pinned_fav"
    ), (
        d.indicators.get("yes_pinned_fav_block"),
        d.selected_outcome,
        d.selected_outcome_price,
    )


# ------------------------------------------- low-p measured-evidence bypass ----
# 2026-10-21 catch-22: the lane's min-p pin is a model reachability filter
# for *zero-evidence* probes.  When the evidence layer has already admitted
# the side on measured cell evidence — CHALLENGE_ELIGIBLE (recent matched
# outcomes at/above the entry's break-even) or CELL_EVIDENCE_PASS (a scored
# cohort that is not a measured loser), both tested on the lane floor — the
# pin double-gates the exact admissions the challenge mechanism exists to
# release.  ``pinned_fav_block`` returns ``pinned_fav_maker_low_p`` before
# the min-EV floor is evaluated, so the bypass re-asserts net_ev >= floor.
# Sparse/empty passes and ``pinned_fav_probe:*`` demotions are model-edge
# admissions and must keep the pin.


def _challenge_cells():
    """Stale posterior that cannot clear margin, contradicted by a recent
    matched run at/above the ~83c break-even -> CHALLENGE_ELIGIBLE."""
    return {
        "ETH|yes|75-89|late": {"w": 3.0, "l": 3.0, "n_eff": 6.0,
                               "n_raw": 30, "recent_w": 4.0,
                               "recent_l": 0.5, "recent_n": 4},
    }


def _low_p_decision(tmp_path, monkeypatch, cells, **over):
    """Maker-band candidate whose calibrated pin claim sits just under the
    0.85 pin (p_yes ~0.85) with net_ev ~ -10.3c, above the -12c floor."""
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH",
        _write_live_evidence(tmp_path, cells),
    )
    # Live .env values: the stale 4c code default makes the -12c floor
    # unreachable for any p<0.85 claim by construction.
    monkeypatch.setenv("MERID_MAKER_BID_ADV_SEL_CENTS", "1.5")
    monkeypatch.setenv("MERID_MAKER_BID_MIN_SPREAD_CENTS", "1.0")
    args = dict(
        seconds_to_expiry=300.0,
        spot_price=100.17,
        model_uncertainty=0.02,
        yes_bid_cents=84.0,
        yes_ask_cents=86.0,
        no_bid_cents=14.0,
        no_ask_cents=16.0,
        entry_price_basis="bid",
        adverse_selection_reserve=0.015,
        route="maker_bid",
    )
    args.update(over)
    return _decision(**args)


def test_maker_low_p_bypass_measured_challenge_admits(
    tmp_path, monkeypatch, _maker_mode
):
    """Measured evidence substitutes for the pin: CHALLENGE_ELIGIBLE
    admission + net_ev above the lane floor qualifies despite p<0.85."""
    d = _low_p_decision(tmp_path, monkeypatch, _challenge_cells())
    ind = d.indicators
    assert ind.get("yes_pf_block_reason") == "pinned_fav_maker_low_p"
    assert ind.get("yes_evidence_binding_gate") == "CHALLENGE_ELIGIBLE"
    assert ind.get("yes_admission_decision") == "allowed"
    assert ind.get("yes_pinned_fav_qualifies") is True
    assert d.selected_outcome == "yes", (
        ind.get("yes_block"), d.no_trade_reason,
    )
    assert ind.get("decision_lane") == "pinned_fav"
    assert ind.get("entry_lane") == "pinned_fav"


def test_maker_low_p_bypass_reasserts_lane_floor(
    tmp_path, monkeypatch, _maker_mode
):
    """``pinned_fav_block`` returns ``pinned_fav_maker_low_p`` before the
    min-EV floor runs — the bypass must re-assert net_ev >= -12c so the
    pin release cannot admit claims the lane itself bounds out.  A dense
    measured not-losing cell yields CELL_EVIDENCE_PASS (the _pf path
    checks ``lcb_ev >= 0``, no net-EV floor), so the only thing between
    this candidate and the lane is the re-asserted floor."""
    winning = {
        "ETH|yes|75-89|late": {"w": 100.0, "l": 5.0, "n_eff": 105.0,
                               "n_raw": 500},
    }
    d = _low_p_decision(
        tmp_path, monkeypatch, winning,
        spot_price=100.14,   # p_yes ~0.78 -> net_ev < -12c floor
    )
    ind = d.indicators
    assert ind.get("yes_pf_block_reason") == "pinned_fav_maker_low_p"
    yes_bd = d.yes_edge_breakdown
    assert yes_bd is not None
    assert float(yes_bd.net_edge) * 100.0 < -12.0
    assert ind.get("yes_pinned_fav_qualifies") is False
    assert d.selected_outcome is None
    assert ind.get("decision_lane") != "pinned_fav"


def test_maker_low_p_pin_holds_on_sparse_pass(
    tmp_path, monkeypatch, _maker_mode
):
    """SPARSE_MATCHED_PASS is a model-edge admission (no adequately
    sampled price-matched cell) — not measured evidence.  The pin must
    keep filtering it."""
    d = _low_p_decision(
        tmp_path, monkeypatch,
        {"ETH|yes|75-89|late": {"w": 2.0, "l": 0.0, "n_eff": 2.0,
                                "n_raw": 2}},
    )
    ind = d.indicators
    assert ind.get("yes_evidence_binding_gate") == "SPARSE_MATCHED_PASS"
    assert ind.get("yes_admission_decision") == "allowed"
    assert ind.get("yes_pf_block_reason") == "pinned_fav_maker_low_p"
    assert ind.get("yes_pinned_fav_qualifies") is False
    assert d.selected_outcome is None


def test_maker_low_p_pin_holds_on_probe_admission(
    tmp_path, monkeypatch, _maker_mode
):
    """A refused cell demoted to the lane's zero-evidence probe
    (``pinned_fav_probe:*``) is exactly the cohort the pin exists for —
    the bypass must not fire."""
    refused = {
        "ETH|yes|75-89|late": {"w": 10.0, "l": 0.5, "n_eff": 10.5,
                               "n_raw": 60},
        "ETH|yes|50-74|late": {"w": 20.0, "l": 40.0, "n_eff": 60.0,
                               "n_raw": 300},
        "BTC|yes|50-74|late": {"w": 8.0, "l": 22.0, "n_eff": 30.0,
                               "n_raw": 150},
    }
    d = _low_p_decision(tmp_path, monkeypatch, refused)
    ind = d.indicators
    assert ind.get("yes_pf_block_reason") == "pinned_fav_maker_low_p"
    assert ind.get("yes_pinned_fav_qualifies") is False
    assert d.selected_outcome is None
    reason = str(ind.get("yes_admission_reason") or "")
    if ind.get("yes_admission_decision") == "allowed":
        # Probe admissions exist but never satisfy the measured-evidence
        # condition.
        assert reason.startswith("pinned_fav_probe:")


def test_maker_low_p_bypass_hard_block_still_binds(
    tmp_path, monkeypatch, _maker_mode
):
    """A dense measured loser (toxic cell) stays a hard block — measured
    evidence substitutes for the pin only when it *admits* the side."""
    toxic = {
        "ETH|yes|75-89|late": {"w": 15.0, "l": 45.0, "n_eff": 60.0,
                               "n_raw": 400},
    }
    monkeypatch.setenv("MERID_EVIDENCE_HARD_BLOCK_MODE", "veto")
    d = _low_p_decision(tmp_path, monkeypatch, toxic)
    ind = d.indicators
    assert ind.get("yes_pinned_fav_qualifies") is False
    assert d.selected_outcome is None


# --------------------------------- 2026-11-18 bypass hardening -------------
# DOGE NO@87c replay (KXDOGE15M-26NOV172130-30, -$4.94): a CHALLENGE_ELIGIBLE
# cell on a regime-hot streak waived the 0.90 pin for p_cal=0.8999 inside
# the since-quarantined <94c floor pocket, and the bypass path never
# re-asserted the lane's daily cap (``pinned_fav_block`` returns
# ``pinned_fav_maker_low_p`` before both the EV floor and the cap run).
# These tests pin the two repairs: a hard reachability floor the evidence
# cannot waive, and the daily-cap re-assertion.


def test_maker_low_p_bypass_respects_reachability_floor(
    tmp_path, monkeypatch, _maker_mode
):
    """Measured evidence substitutes for the *pin*, never for reachability:
    a calibrated claim below MERID_PINNED_FAV_EVIDENCE_BYPASS_MIN_P keeps
    ``pinned_fav_maker_low_p`` even on CHALLENGE_ELIGIBLE evidence that
    clears the EV floor."""
    monkeypatch.setenv("MERID_PINNED_FAV_EVIDENCE_BYPASS_MIN_P", "0.87")
    d = _low_p_decision(tmp_path, monkeypatch, _challenge_cells())
    ind = d.indicators
    assert ind.get("yes_pf_block_reason") == "pinned_fav_maker_low_p"
    assert ind.get("yes_evidence_binding_gate") == "CHALLENGE_ELIGIBLE"
    assert ind.get("yes_pinned_fav_qualifies") is False
    assert d.selected_outcome is None
    assert ind.get("decision_lane") != "pinned_fav"


def test_maker_low_p_bypass_default_floor_admits_marginal_pin(
    tmp_path, monkeypatch, _maker_mode
):
    """The default 0.80 floor still releases the pin for marginal-pin
    claims (p~0.85 vs the 0.85 test pin): the bypass keeps working for
    the cohort it was built for."""
    d = _low_p_decision(tmp_path, monkeypatch, _challenge_cells())
    ind = d.indicators
    assert ind.get("yes_evidence_binding_gate") == "CHALLENGE_ELIGIBLE"
    assert ind.get("yes_pinned_fav_qualifies") is True
    assert d.selected_outcome == "yes"
    assert ind.get("decision_lane") == "pinned_fav"


def test_maker_low_p_bypass_respects_daily_cap(
    tmp_path, monkeypatch, _maker_mode
):
    """Cap exhaustion must bind on the bypass path end-to-end.

    ``pinned_fav_block`` returns ``pinned_fav_maker_low_p`` before the
    daily-cap check runs, so the bypass re-asserts
    ``pinned_fav_cap_remaining()`` itself (defense-in-depth).  In practice
    the evidence layer stamps ``PINNED_FAV_CAP_EXHAUSTED`` first, so the
    observable invariant is simply: an exhausted lane budget never admits
    a low-p evidence-bypass candidate."""
    monkeypatch.setenv("MERID_PINNED_FAV_DAILY_MAX", "0")
    d = _low_p_decision(tmp_path, monkeypatch, _challenge_cells())
    ind = d.indicators
    assert ind.get("yes_pf_block_reason") == "pinned_fav_maker_low_p"
    assert ind.get("yes_pinned_fav_qualifies") is False
    assert d.selected_outcome is None
    assert ind.get("decision_lane") != "pinned_fav"


# --------------------------------- escape late-window vs measured pf cohort ----
# 2026-10-21: ``evidence_escape_late_window`` (BTC/SOL/DOGE @ TTE 120-240s)
# was measured on the GENERIC escape probe cohort (-15c/fill realized), but
# fired price-blind on in-band pinned-fav sides at the same TTE — live
# DOGE no@85-90 challenge_eligible admissions were vetoed even though the
# artifact's own favorite/late cells measure 0.85-1.00 WR over hundreds of
# fills (SOL|no|75-89|late n=84 wr=1.0; DOGE|yes|75-89|late n=41 wr=1.0).
# Measured pf admissions now skip it (the cell evidence is the guard);
# probes, model-edge passes, and non-pf sides keep it.


def test_escape_late_window_unit_flag(monkeypatch):
    kw = dict(
        asset="DOGE", side="no",
        net_ev_cents=-8.0, required_edge_cents=-12.0,
        seconds_to_expiry=200.0,  # inside 120-240s veto window
        spot_price=None, strike_price=None, annualized_vol=None,
        feature_snapshot=_Snap({"DOGE": _Slice()}), dir_regime=None,
    )
    assert (
        _td._evidence_escape_veto_reason(price_cents=89.0, **kw)
        == "evidence_escape_late_window"
    )
    assert (
        _td._evidence_escape_veto_reason(
            price_cents=89.0, skip_late_window=True, **kw
        )
        is None
    )
    # Non-listed assets are never inside the veto to begin with.
    kw_xrp = dict(kw, asset="XRP")
    assert (
        _td._evidence_escape_veto_reason(price_cents=89.0, **kw_xrp) is None
    )


def _doge_no_fav_decision(tmp_path, monkeypatch, cells, **over):
    """DOGE NO-side resting bid ~87c at TTE 200s — the exact live shape that
    hit evidence_escape_late_window (DOGE is in ESCAPE_LATE_ASSETS)."""
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH",
        _write_live_evidence(tmp_path, cells),
    )
    monkeypatch.setenv("MERID_MAKER_BID_ADV_SEL_CENTS", "1.5")
    monkeypatch.setenv("MERID_MAKER_BID_MIN_SPREAD_CENTS", "1.0")
    args = dict(
        asset="DOGE",
        seconds_to_expiry=200.0,
        spot_price=99.60,
        strike_price=100.0,
        yes_bid_cents=11.0,
        yes_ask_cents=13.0,
        no_bid_cents=87.0,
        no_ask_cents=89.0,
        entry_price_basis="bid",
        adverse_selection_reserve=0.015,
        model_uncertainty=0.02,
        route="maker_bid",
    )
    args.update(over)
    return _decision(**args)


def _doge_no_challenge_cells():
    """DOGE|no|75-89|late: stale posterior contradicted by a recent matched
    winning run -> CHALLENGE_ELIGIBLE (escape_required admission)."""
    return {
        "DOGE|no|75-89|late": {"w": 3.0, "l": 3.0, "n_eff": 6.0,
                               "n_raw": 30, "recent_w": 6.0,
                               "recent_l": 0.0, "recent_n": 6},
    }


def test_measured_pf_admission_skips_late_window(
    tmp_path, monkeypatch, _maker_mode
):
    """Live 05:27 shape: DOGE no@87 TTE~200 challenge_eligible.  Before the
    fix the side was blocked evidence_escape_late_window; now the measured
    admission reaches the lane and the side qualifies."""
    # 2026-10-24: the lane honors per-asset moneyness caps; DOGE-NO=75 in
    # .env would veto no@87.  Pin above to keep this test about the
    # late-window exemption, not the cap gate.
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO_DOGE", "95")
    d = _doge_no_fav_decision(
        tmp_path, monkeypatch, _doge_no_challenge_cells()
    )
    ind = d.indicators
    reason = str(ind.get("no_admission_reason") or "")
    assert not reason.startswith("evidence_escape_late_window"), reason
    assert ind.get("no_admission_decision") == "allowed", (
        ind.get("no_admission_owner"),
        ind.get("no_admission_decision"),
        reason,
        ind.get("no_evidence_binding_gate"),
        (d.no_edge_breakdown.net_edge, d.no_edge_breakdown.model_risk_reserve,
         d.no_edge_breakdown.exit_cost_reserve, d.no_edge_breakdown.adverse_selection_reserve),
        dr._pinned_fav_min_ev_cents(),
    )
    assert ind.get("no_pinned_fav_qualifies") is True, (
        ind.get("no_pinned_fav_block"), ind.get("no_pf_block_reason")
    )
    assert d.selected_outcome == "no", (
        d.selected_outcome, ind.get("no_block"), d.no_trade_reason
    )
    assert ind.get("decision_lane") == "pinned_fav"


def test_sparse_pf_pass_keeps_late_window_veto(
    tmp_path, monkeypatch, _maker_mode
):
    """The exemption is scoped to MEASURED admission codes.  The same DOGE
    book with empty evidence (model-edge sparse pass) must still trip the
    blind late-window veto — the evidence gate binds via no_evidence_ok
    even when the lane's own economics block passes."""
    d = _doge_no_fav_decision(tmp_path, monkeypatch, {})
    ind = d.indicators
    assert ind.get("no_evidence_ok") is not True, (
        ind.get("no_admission_owner"),
        ind.get("no_admission_decision"),
        ind.get("no_admission_reason"),
    )
    assert d.selected_outcome != "no", (
        ind.get("no_admission_owner"),
        ind.get("no_admission_reason"),
        d.selected_outcome,
    )


# ------------------------------------------- 2026-12-18 cohort prior redesign ----
# The lane's admission economics are now driven by the lane-native cohort
# prior: inside the exact armed cohort (band, TTE window, YES scope,
# taker basis, raw-model pin agreement) the measured first-touch base
# rate replaces the model-blind point-in-time probability.  These tests
# pin the prior's application, suppression, and reserve-parity semantics.


def test_cohort_prior_lifts_and_admits_strong_pin(tmp_path, monkeypatch):
    """Production config: prior 0.97 inside the armed cohort.  The lift is
    recorded, the model-form reserve is waived (parity telemetry), and the
    93c YES pin admits with positive net edge."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "0.5")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    # spot 100.35: raw model ~0.91 — below the prior, so the lift is
    # exercised rather than shadowed by an already-confident model.
    d = _decision(spot_price=100.35)
    ind = d.indicators
    prior = ind.get("pinned_cohort_prior")
    assert prior is not None, (
        ind.get("yes_block"), d.no_trade_reason,
        ind.get("pinned_cohort_prior_suppressed"),
    )
    assert prior["prior_p"] == pytest.approx(0.97)
    assert float(ind.get("fe_final_p_yes")) == pytest.approx(0.97)
    assert ind.get("cohort_prior_mrr_waived_yes_cents") is not None
    assert d.selected_outcome == "yes"
    assert ind.get("decision_lane") == "pinned_fav"
    assert float(d.yes_edge_breakdown.net_edge) > 0.0


def test_cohort_prior_suppressed_on_knife_edge(tmp_path, monkeypatch):
    """A 93c market with spot 2bp off strike is not a pin — the raw-model
    agreement floor (0.75) suppresses the prior and the candidate dies on
    the lane floor exactly as a pre-prior coin flip would."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-8.0")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(spot_price=100.02)
    ind = d.indicators
    assert ind.get("pinned_cohort_prior") is None
    sup = ind.get("pinned_cohort_prior_suppressed")
    assert sup is not None and sup["reason"] == "knife_edge_not_pin"
    assert d.selected_outcome is None or (
        ind.get("decision_lane") != "pinned_fav"
    )


def test_cohort_prior_taker_only(tmp_path, monkeypatch):
    """The first-touch evidence measured the executable ask; resting-bid
    maker admissions are a different distribution and must not inherit
    the prior."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "-8.0")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(entry_price_basis="bid", route="maker")
    assert d.indicators.get("pinned_cohort_prior") is None


def test_cohort_prior_disabled_by_zero(tmp_path, monkeypatch):
    """Rollback key: prior 0 removes the lift entirely — the strong pin
    reverts to pre-prior economics (no admission on positive floors)."""
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_COHORT_PRIOR_P", "0")
    monkeypatch.setenv("MERID_PINNED_FAV_MIN_EV_CENTS", "0.5")
    monkeypatch.setenv(
        "MERID_LIVE_EVIDENCE_PATH", _write_live_evidence(tmp_path, {})
    )
    d = _decision(spot_price=100.35)
    assert d.indicators.get("pinned_cohort_prior") is None
    assert float(d.indicators.get("fe_final_p_yes") or 0) < 0.97
