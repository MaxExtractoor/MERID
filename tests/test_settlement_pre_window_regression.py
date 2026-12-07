"""Regression tests for 2026-12-07 SOL/XRP pre-window settlement loss replay.

Ensures that:
1. When MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED=0, pre-window candidates
   (TTE > 60s, 0 banked samples) are rejected and never stamped as settlement_convergence.
2. Even if pre-window is enabled, micro-moneyness candidates (< 1.5% distance to strike)
   with minutes remaining are blocked from settlement_convergence.
3. Trend YES hi vetoes (e.g. trend_yes_hi_btc_r120 or unconfirmed regime) cannot be
   bypassed into the generic path.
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


def test_trend_hi_block_cannot_be_bypassed_into_generic(monkeypatch):
    monkeypatch.setattr(td, "MERID_SETTLEMENT_LANE_ENABLED", False)
    monkeypatch.setenv("MERID_TREND_YES_HI_ENABLED", "1")

    # 92c YES ask with negative BTC return (vetoed by trend_yes_hi)
    decision = compute_trade_decision(
        run_id="test_run",
        decision_id="test_trend_hi_block",
        ticker="KXXRP15M-TEST",
        asset="XRP",
        spot_price=0.79656,
        strike_price=0.7931,
        seconds_to_expiry=480.0,
        yes_bid_cents=91.0,
        yes_ask_cents=92.0,
        no_bid_cents=7.0,
        no_ask_cents=8.0,
        yes_depth_cc=1000.0,
        no_depth_cc=1000.0,
        fee_per_contract_cents=0.5,
        annualized_vol=0.60,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
    )

    # Must NOT qualify or enter
    assert decision.selected_outcome is None or decision.decision == "NO_TRADE"

