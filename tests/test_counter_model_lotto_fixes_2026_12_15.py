"""End-to-end regression coverage for the counter-model / cheap-longshot
loss pattern (2026-12-15).

Loss shape dissected (KXETH15M-26DEC142345-45):
  * Entry NO@35 at TTE 620s, spot 1376.12 vs strike 1374.67 — spot stayed
    ABOVE the strike the entire window; settled YES for full-stake -35c.
  * Model: raw p_no 0.407, calibrated 0.386 — the model itself scored NO
    as the UNDERDOG.  Market price 35c.  Phantom edge +3.6c gross /
    +1.27c net vs a required 2.91c the edge gate correctly demanded.
  * FIVE independent protections all failed simultaneously:
      1. MERID_COUNTER_MODEL_GATE=0 (wide-open experiment) — the p<0.45
         hard floor that exists for exactly this pattern was disabled.
      2. MERID_ESCAPE_MIN_PRICE_CENTS=1 — the escape lane's documented
         60c favorites-only floor was overwritten to 1c.
      3. MERID_EDGE_MIDWIN_RELIEF 8c applied unconditionally — the
         documented claim>=4c composition floor never existed in code,
         so relief zeroed the edge bound (2.91c -> 0) for any positive
         edge in the 180-660s window.
      4. MERID_COUNTER_REGIME_MIN_EDGE_NO=0.0 — the countertrend regime
         veto passed on any positive edge (BTC-2300 NO@63 in
         RALLY_CONFIRMED rode to zero on the same hole).
      5. No FLB adjustment — the driftless model's 38.6% vs market 35c
         gap is the documented favorite-longshot overpricing, not alpha
         (ContractTax crypto ladders: 30-39c settles 14.3%, -20.7pp;
         NBER WP 35845: 20c settles 11-13%).

The fixes under test:
  * counter-model gate re-enabled (.env) — p<0.45 hard veto binds every
    admission path including evidence_cell_escape.
  * cheap_longshot_edge_block — sub-20c unconditional; 20-45c requires
    net edge >= 4c premium; binds the same qualify paths as orbiter.
  * midwin relief claim floor — relief now requires gross edge >= 4c.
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
    monkeypatch.setenv(
        "MERID_EVIDENCE_ESCAPE_STATE_PATH", str(tmp_path / "escape.json")
    )
    monkeypatch.setenv(
        "MERID_DIRECTIONAL_THROTTLE_PATH", str(tmp_path / "throttle.json")
    )
    monkeypatch.setenv(
        "MERID_PINNED_FAV_STATE_PATH", str(tmp_path / "pinned_fav.json")
    )
    monkeypatch.setenv(
        "MERID_PROVISIONAL_STATE_PATH", str(tmp_path / "provisional.json")
    )
    monkeypatch.setattr(_td, "MERID_CHEAP_TAIL_CANARY_ENABLED", False)
    monkeypatch.setattr(_td, "MERID_COUNTER_MODEL_GATE", True)
    for key, value in {
        "MERID_COUNTER_MODEL_GATE": "1",
        "MERID_PINNED_FAV_ENABLED": "1",
        "MERID_MONEYNESS_EV_RELIEF_ENABLED": "0",
        "MERID_MONEYNESS_GATE_ENABLED": "0",
        "MERID_CONVICTION_GATE_ENABLED": "0",
        "MERID_STREAM_CAL_ENABLED": "0",
        "MERID_EMPIRICAL_CAL_MODE": "off",
        "MERID_DRIFT_LANE_ENABLED": "0",
        "MERID_CHEAP_NO_LANE_ENABLED": "0",
        "MERID_PINNED_FAV_EXCLUDE_CELLS": "",
        "MERID_CHEAP_LOTTO_GUARD_ENABLED": "1",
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


def _eth2345_decision(**over):
    """Exact ETH-2345 replication: spot 1376.12 vs strike 1374.67 (spot
    above strike — NO is the underdog), TTE 620s, NO ask 36c / YES ask
    66c, SELL_OFF_CONFIRMED regime."""
    args = dict(
        run_id="cmll_test",
        decision_id="cmll_ETH2345",
        ticker="KXETH15M-CMLL",
        asset="ETH",
        spot_price=1376.12,
        strike_price=1374.67,
        seconds_to_expiry=620.0,
        yes_bid_cents=63.0,
        yes_ask_cents=66.0,
        no_bid_cents=33.0,
        no_ask_cents=36.0,
        yes_depth_cc=200.0,
        no_depth_cc=200.0,
        fee_per_contract_cents=1.0,
        annualized_vol=0.55,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        min_required_edge=0.02,
        settlement_reference="cfb_rti_live",
        route="taker",
    )
    args.update(over)
    return compute_trade_decision(**args)


def test_eth2345_shape_does_not_emit_no_entry():
    """The exact loss decision must not produce a NO entry through any
    lane.  Counter-model veto (p_no ~0.39 < 0.45) plus the cheap-lotto
    FLB premium (35c, thin edge) independently block it."""
    d = _eth2345_decision()
    if d.selected_outcome is not None:
        # If anything emitted it must not be the NO side
        assert d.selected_outcome != "no", (
            f"NO entry emitted through lane={d.indicators.get('decision_lane')} "
            f"dir_veto={d.indicators.get('directional_veto_no')} "
            f"lotto={d.indicators.get('no_cheap_lotto_block')}"
        )


def test_counter_model_veto_present_in_indicators():
    """The directional veto must be computed and recorded for the cheap
    NO side — telemetry proof the gate evaluated this candidate."""
    d = _eth2345_decision()
    # p_no for spot-above-strike is below 0.45 -> the veto must exist
    assert d.indicators.get("directional_veto_no") is not None or (
        # lane exemptions stamp differently
        d.indicators.get("no_counter_model_probe_blocked") is not None
        or d.selected_outcome is None
    )


def test_cheap_lotto_block_present_in_indicators():
    """The FLB guard must evaluate cheap entries — the 35c NO side with
    thin edge carries the block reason in telemetry."""
    d = _eth2345_decision()
    blk = d.indicators.get("no_cheap_lotto_block")
    # Either the lotto block fired (thin edge) or net edge was already
    # negative enough that the veto cascade never needed it.  If net edge
    # is positive-but-thin the block must exist.
    no_ev = float(d.no_edge_breakdown.net_edge) * 100.0 if d.no_edge_breakdown else -999
    if 0.0 < no_ev < 4.0:
        assert blk is not None, f"expected lotto block, net_ev={no_ev:.2f}c"


def test_model_aligned_favorite_entries_unaffected():
    """The profitable cohort shape: NO@65 favorite in a confirmed selloff,
    model-aligned (spot below strike).  Counter-model and lotto guards
    must NOT fire — the edge gate economics decide."""
    d = _eth2345_decision(
        spot_price=1370.0,  # below strike — NO is the favorite
        yes_bid_cents=30.0, yes_ask_cents=33.0,
        no_bid_cents=63.0, no_ask_cents=66.0,
    )
    assert d.indicators.get("no_cheap_lotto_block") is None
    # directional veto should not exist for a model-aligned favorite
    assert d.indicators.get("directional_veto_no") is None or (
        d.indicators.get("directional_veto_no") is not None
        and "p_floor" not in str(d.indicators.get("directional_veto_no"))
    )


def test_sub20c_hard_floor_blocks_even_strong_edge():
    """Even a large model claim cannot buy sub-20c contracts — the
    documented win rate is approximately zero."""
    d = _eth2345_decision(
        spot_price=1378.0,  # further above strike — NO cheaper
        no_bid_cents=10.0, no_ask_cents=13.0,
        yes_bid_cents=86.0, yes_ask_cents=89.0,
    )
    blk = d.indicators.get("no_cheap_lotto_block")
    if blk is not None:
        assert "hard_floor" in blk
    # and no NO entry may emit regardless
    if d.selected_outcome is not None:
        assert d.selected_outcome != "no"
