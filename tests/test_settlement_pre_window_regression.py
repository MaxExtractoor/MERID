"""Regression tests for 2026-12-07 SOL/XRP pre-window settlement loss replay.

Ensures that:
1. When MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED=0, pre-window candidates
   (TTE > 60s, 0 banked samples) are rejected and never stamped as settlement_convergence.
2. Even if pre-window is enabled, micro-moneyness candidates (< 1.5% distance to strike)
   with minutes remaining are blocked from settlement_convergence.
3. The generic qualify path is NOT dead-zoned by the ``trend_yes_hi_band``
   sentinel (2026-12-07 zero-trade regression: the block returns a non-None
   veto string for every out-of-band price while the lane is armed, so
   requiring ``_yes_trend_hi_block is None`` killed all normal entries).
4. Genuine in_window convergence (banked CF RTI samples, TTE <= 60s) still
   admits via settlement_convergence.
"""
import os
import pytest

import merid.prediction.trade_decision as td
from merid.prediction.settlement_distribution import SettlementDistribution
from merid.prediction.trade_decision import compute_trade_decision


def test_pre_window_disabled_rejects_settlement_admission(monkeypatch):
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", True)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED", False)

    fake_dist = SettlementDistribution(
        mean=61.93,
        std=0.5,
        z_score=1.5,
        p_yes_raw=0.95,
        observed_count=0,
        remaining_count=60,
        seconds_to_expiry=465.0,
        phase="pre_window",
        forecast_method="bachelier",
    )

    decision = compute_trade_decision(
        run_id="test_run",
        decision_id="test_pre_window_disabled",
        ticker="KXSOL15M-TEST",
        asset="SOL",
        spot_price=61.93,
        strike_price=61.6822,
        seconds_to_expiry=465.0,  # ~7.75 min
        yes_bid_cents=89.0,
        yes_ask_cents=90.0,
        no_bid_cents=9.0,
        no_ask_cents=11.0,
        yes_depth_cc=1000.0,
        no_depth_cc=1000.0,
        fee_per_contract_cents=0.6,
        annualized_vol=0.75,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
        settlement_distribution=fake_dist,
    )

    # Must NOT be stamped as settlement_convergence
    assert decision.indicators.get("entry_lane") != "settlement_convergence"


def test_pre_window_micro_moneyness_blocked(monkeypatch):
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", True)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED", True)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_PRE_WINDOW_MAX_TTE_S", 150.0)

    # 0.4% moneyness (SOL replay case: 61.93 vs 61.6822 = 0.40% distance)
    fake_dist = SettlementDistribution(
        mean=61.93,
        std=0.5,
        z_score=1.5,
        p_yes_raw=0.95,
        observed_count=0,
        remaining_count=60,
        seconds_to_expiry=120.0,
        phase="pre_window",
        forecast_method="bachelier",
    )

    decision = compute_trade_decision(
        run_id="test_run",
        decision_id="test_micro_moneyness",
        ticker="KXSOL15M-TEST",
        asset="SOL",
        spot_price=61.93,
        strike_price=61.6822,
        seconds_to_expiry=120.0,
        yes_bid_cents=89.0,
        yes_ask_cents=90.0,
        no_bid_cents=9.0,
        no_ask_cents=11.0,
        yes_depth_cc=1000.0,
        no_depth_cc=1000.0,
        fee_per_contract_cents=0.6,
        annualized_vol=0.75,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
        settlement_distribution=fake_dist,
    )

    # 0.40% distance < 1.5% minimum required distance in pre-window
    assert decision.indicators.get("entry_lane") != "settlement_convergence"


def _generic_path_env(monkeypatch):
    """Isolate the generic qualify path from lane/cap env noise.

    Calibration artifacts (tail calibrator, EPC overlay, live-evidence gate)
    are data-dependent and would mask the qualify-path invariant under test;
    disable them so edge/gate mechanics decide.
    """
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", False)
    monkeypatch.setattr(td, "MERID_TAIL_CALIBRATION_ENABLED", False)
    monkeypatch.setattr(td, "MERID_LIVE_EVIDENCE_GATE", False)
    monkeypatch.setenv("MERID_EMPIRICAL_CAL_MODE", "off")
    # Reserve stack reads the live-evidence artifact; point it at a missing
    # file so cell reserves fail open instead of masking the qualify path.
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_PATH", "C:/nonexistent_evidence.json")
    monkeypatch.setenv("MERID_TREND_YES_HI_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "0")
    monkeypatch.setenv("MERID_EXIT_ONLY_CUTOFF_S", "30")
    monkeypatch.setenv("MERID_MONEYNESS_EV_RELIEF_ENABLED", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_YES", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_NO", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_BTC_NO", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_SOL_NO", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_DOGE_NO", "0")
    monkeypatch.setenv("MERID_PRICE_CAP_EXCEPT_XRP_NO", "0")
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MIN_W", 0.0)
    monkeypatch.setattr(td, "MERID_MARKET_ANCHOR_MAX_W", 0.0)


def test_generic_path_not_dead_zoned_by_trend_hi_band_sentinel(monkeypatch):
    """2026-12-07 zero-trade regression.

    With MERID_TREND_YES_HI_ENABLED=1, ``trend_yes_hi_block()`` returns the
    non-None sentinel ``"trend_yes_hi_band"`` for EVERY yes price outside the
    91-94c band.  Requiring ``_yes_trend_hi_block is None`` on the generic
    path therefore dead-zoned every normal YES entry.  A failed/absent lane
    block must not suppress the generic path — only a *qualified* lane owns
    the side.
    """
    _generic_path_env(monkeypatch)

    decision = compute_trade_decision(
        run_id="test_run",
        decision_id="test_generic_not_dead_zoned",
        ticker="KXXRP15M-TEST",
        asset="XRP",
        spot_price=0.8400,
        strike_price=0.8000,
        seconds_to_expiry=300.0,
        yes_bid_cents=81.0,
        yes_ask_cents=82.0,
        no_bid_cents=17.0,
        no_ask_cents=19.0,
        yes_depth_cc=500.0,
        no_depth_cc=500.0,
        fee_per_contract_cents=0.5,
        annualized_vol=0.60,
        model_uncertainty=0.0,
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
    )

    assert decision.selected_outcome == "yes"


def test_in_window_settlement_still_admits(monkeypatch):
    """Genuine convergence (banked samples, TTE <= 60s) keeps lane bypass."""
    _generic_path_env(monkeypatch)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", True)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_OBSERVED", 10)
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_MIN_TTE_S", 10.0)

    fake_dist = SettlementDistribution(
        mean=0.8150,
        std=0.0008,
        z_score=3.0,
        p_yes_raw=0.97,
        observed_count=20,
        remaining_count=40,
        seconds_to_expiry=45.0,
        phase="in_window",
        forecast_method="banked_mean",
    )

    decision = compute_trade_decision(
        run_id="test_run",
        decision_id="test_in_window_admits",
        ticker="KXXRP15M-TEST",
        asset="XRP",
        spot_price=0.8150,
        strike_price=0.8000,
        seconds_to_expiry=45.0,
        yes_bid_cents=91.0,
        yes_ask_cents=92.0,
        no_bid_cents=7.0,
        no_ask_cents=8.0,
        yes_depth_cc=500.0,
        no_depth_cc=500.0,
        fee_per_contract_cents=0.5,
        annualized_vol=0.60,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
        settlement_distribution=fake_dist,
    )

    assert decision.indicators.get("entry_lane") == "settlement_convergence"

