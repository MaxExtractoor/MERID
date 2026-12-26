"""Tests for the drift-calibration shadow report builder."""

import math

import pytest

from scripts import analyze_drift_calibration_shadow as analyzer


def _eval(
    *,
    ticker="KXBTC15M-26DEC261200-00",
    event_ts="2026-12-26T12:00:00+00:00",
    p_driftless=0.6,
    p_mom60=0.65,
    p_rev60=0.55,
    market_mid=0.62,
):
    probs = {
        "driftless": p_driftless,
        "mom10": p_mom60,
        "mom60": p_mom60,
        "mom120": p_mom60,
        "mom60_half": (p_driftless + p_mom60) / 2.0,
        "rev60": p_rev60,
        "rev120": p_rev60,
    }
    return {
        "type": "drift_calibration_shadow_eval",
        "schema_version": 1,
        "plan_version": analyzer.PLAN_VERSION,
        "event_ts_utc": event_ts,
        "ticker": ticker,
        "asset": "BTC",
        "variant_probs": probs,
        "market_yes_mid_frac": market_mid,
        "moneyness_dist_bp": 25.0,
        "seconds_to_expiry": 450.0,
    }


def test_logloss_and_brier_math():
    # clipping to [eps, 1-eps] makes the perfect score ~1e-6, not exactly 0
    assert analyzer.logloss(1.0, 1) == pytest.approx(0.0, abs=2e-6)
    assert analyzer.logloss(0.5, 1) == pytest.approx(math.log(2.0), abs=1e-9)
    assert analyzer.brier(1.0, 1) == 0.0
    assert analyzer.brier(0.0, 1) == 1.0
    # clipping keeps extreme probs finite
    assert math.isfinite(analyzer.logloss(0.0, 1))
    assert math.isfinite(analyzer.logloss(1.0, 0))


def test_prepare_rows_joins_and_scores():
    rows, skipped = analyzer.prepare_rows(
        [_eval()], {"KXBTC15M-26DEC261200-00": 1}
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["resolved_yes"] == 1
    assert "driftless" in row["scored"]
    assert row["scored"]["driftless"]["logloss"] == pytest.approx(-math.log(0.6), abs=1e-9)
    assert row["market_scored"]["logloss"] == pytest.approx(-math.log(0.62), abs=1e-9)


def test_unsettled_rows_skipped():
    rows, skipped = analyzer.prepare_rows([_eval()], {})
    assert rows == []
    assert skipped.get("unsettled") == 1


def test_schema_mismatch_skipped():
    bad = _eval()
    bad["plan_version"] = "wrong"
    rows, skipped = analyzer.prepare_rows([bad], {"KXBTC15M-26DEC261200-00": 1})
    assert rows == []
    assert skipped.get("noncompliant_schema") == 1


def _clustered_rows(n_markets=6, rows_per_market=30, mom_better=True):
    """Synthetic panel where mom60 is systematically better/worse than driftless."""
    evals = []
    outcomes = {}
    for m in range(n_markets):
        ticker = f"KXBTC15M-M{m}-00"
        outcomes[ticker] = 1
        for i in range(rows_per_market):
            # resolved yes=1; a better forecaster is one with higher prob
            ev = _eval(
                ticker=ticker,
                event_ts=f"2026-12-{10 + (m % 15):02d}T12:{i % 60:02d}:00+00:00",
                p_driftless=0.55,
                p_mom60=0.9 if mom_better else 0.2,
                p_rev60=0.5,
            )
            evals.append(ev)
    return evals, outcomes


def test_paired_bootstrap_detects_better_variant():
    evals, outcomes = _clustered_rows(mom_better=True)
    rows, _ = analyzer.prepare_rows(evals, outcomes)
    result = analyzer.cluster_bootstrap_diff(rows, "mom60", "driftless", bootstrap_iters=200)
    assert result["applicable"] is True
    assert result["mean_diff"] < 0.0  # mom60 loss lower
    assert result["ci_hi"] < 0.0
    assert result["variant_better"] is True


def test_paired_bootstrap_detects_worse_variant():
    evals, outcomes = _clustered_rows(mom_better=False)
    rows, _ = analyzer.prepare_rows(evals, outcomes)
    result = analyzer.cluster_bootstrap_diff(rows, "mom60", "driftless", bootstrap_iters=200)
    assert result["mean_diff"] > 0.0
    assert result["variant_better"] is False


def test_report_structure_and_maturity():
    evals, outcomes = _clustered_rows()
    rows, skipped = analyzer.prepare_rows(evals, outcomes)
    report = analyzer.build_report(rows, skipped)
    assert report["plan_version"] == analyzer.PLAN_VERSION
    assert report["measurement_only"] is True
    assert report["counts"]["sample_maturity"] == "diagnostic_only"  # < 30 days
    assert "mom60_vs_driftless" in report["primary_paired_comparisons_logloss"]
    assert "rev60_vs_driftless" in report["primary_paired_comparisons_logloss"]
    assert "driftless_vs_market_mid" in report["vs_market_mid_benchmark_logloss"]
    assert report["score_tables"]["logloss"]["driftless"]["n"] > 0
    assert "market_mid_benchmark" in report["score_tables"]["logloss"]
