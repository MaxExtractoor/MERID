"""Tests for the frozen drift-aware fair-value calibration shadow."""

import json
import math
from types import SimpleNamespace

import pytest

from merid.prediction import drift_calibration_shadow as shadow


def _configure(monkeypatch, tmp_path):
    path = tmp_path / "drift_calibration_shadow.jsonl"
    monkeypatch.setenv("MERID_DRIFT_CALIBRATION_SHADOW_LOG", str(path))
    monkeypatch.setenv("MERID_DRIFT_CALIBRATION_SHADOW_ENABLED", "1")
    shadow.reset_for_tests()
    return path


def _rows(path, row_type=None):
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row_type is None or row.get("type") == row_type:
            out.append(row)
    return out


def _decision():
    return SimpleNamespace(decision_id="cand-1:taker", run_id="run-1")


def _emit(path, **overrides):
    kwargs = dict(
        decision=_decision(),
        asset="BTC",
        ticker="KXBTC15M-26DEC261200-00",
        spot_price=50050.0,
        strike_price=50000.0,
        seconds_to_expiry=450.0,
        annualized_vol=0.55,
        p_yes_driftless=0.62,
        yes_bid_cents=70.0,
        yes_ask_cents=72.0,
        rti_returns={"rti_return_10s": 0.0004, "rti_return_60s": 0.0012, "rti_return_120s": 0.0018},
        now_epoch=1000.0,
    )
    kwargs.update(overrides)
    return shadow.maybe_log_from_decision(**kwargs)


def test_black_digital_driftless_matches_production_formula():
    """At mu=0 the variant formula must reproduce the production digital."""
    spot, strike, tte, vol = 1580.0, 1576.0, 600.0, 0.6
    got = shadow.black_digital_p_yes(spot, strike, tte, vol, 0.0)
    t_years = tte / shadow.SECONDS_PER_YEAR
    log_m = math.log(spot / strike)
    z = (log_m - 0.5 * vol * vol * t_years) / (vol * math.sqrt(t_years))
    expected = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    assert got == pytest.approx(expected, abs=1e-12)


def test_positive_drift_raises_p_yes_negative_lowers():
    args = (1580.0, 1576.0, 600.0, 0.6)
    base = shadow.black_digital_p_yes(*args, 0.0)
    up = shadow.black_digital_p_yes(*args, 2.0)
    down = shadow.black_digital_p_yes(*args, -2.0)
    assert up > base > down


def test_variant_drifts_annualization_and_signs():
    drifts = shadow.variant_drifts_annualized(0.001, 0.002, 0.003)
    assert drifts["driftless"] == 0.0
    assert drifts["mom60"] == pytest.approx(0.002 / 60.0 * shadow.SECONDS_PER_YEAR)
    assert drifts["mom60_half"] == pytest.approx(drifts["mom60"] * 0.5)
    assert drifts["rev60"] == pytest.approx(-drifts["mom60"])
    assert drifts["rev120"] == pytest.approx(-drifts["mom120"])
    assert drifts["mom10"] == pytest.approx(0.001 / 10.0 * shadow.SECONDS_PER_YEAR)


def test_emission_writes_all_variant_probs(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert _emit(path) is True
    rows = _rows(path, "drift_calibration_shadow_eval")
    assert len(rows) == 1
    row = rows[0]
    assert row["plan_version"] == shadow.PLAN_VERSION
    assert row["asset"] == "BTC"
    probs = row["variant_probs"]
    for name in shadow.VARIANTS:
        assert name in probs
        assert probs[name] is not None
    # positive trailing momentum -> mom variants above driftless, rev below
    assert probs["mom60"] > probs["driftless"]
    assert probs["rev60"] < probs["driftless"]
    assert probs["mom60_half"] < probs["mom60"]
    assert probs["mom60_half"] > probs["driftless"]
    assert row["market_yes_mid_frac"] == pytest.approx(0.71)
    assert row["rti_return_60s"] == pytest.approx(0.0012)


def test_sampling_dedupes_within_interval(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert _emit(path, now_epoch=1000.0) is True
    assert _emit(path, now_epoch=1010.0) is False  # within 30s
    assert _emit(path, now_epoch=1031.0) is True  # after interval
    assert len(_rows(path, "drift_calibration_shadow_eval")) == 2


def test_sampling_is_per_market(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert _emit(path, now_epoch=1000.0) is True
    assert _emit(path, ticker="KXETH15M-X-00", asset="ETH", now_epoch=1001.0) is True
    assert len(_rows(path, "drift_calibration_shadow_eval")) == 2


def test_rows_without_trailing_returns_not_emitted(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert _emit(path, rti_returns={}) is False
    assert _emit(path, rti_returns=None) is False
    assert _rows(path, "drift_calibration_shadow_eval") == []


def test_invalid_inputs_never_emit(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert _emit(path, spot_price=None) is False
    assert _emit(path, seconds_to_expiry=0.0) is False
    assert _emit(path, annualized_vol=0.0) is False
    assert _emit(path, asset="DOGEUSDT") is False  # not in universe
    assert _rows(path, "drift_calibration_shadow_eval") == []


def test_plan_row_emitted_once(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    _emit(path, now_epoch=1000.0)
    _emit(path, now_epoch=1040.0)
    plans = _rows(path, "drift_calibration_shadow_plan")
    assert len(plans) == 1
    plan = plans[0]
    assert plan["plan_version"] == shadow.PLAN_VERSION
    assert plan["measurement_only"] is True
    assert plan["primary_comparisons"] == ["mom60_vs_driftless", "rev60_vs_driftless"]
    assert "mean_reversion_15m" in plan["literature_basis"]


def test_disabled_env_blocks_emission(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("MERID_DRIFT_CALIBRATION_SHADOW_ENABLED", "0")
    assert _emit(path) is False
    assert _rows(path, "drift_calibration_shadow_eval") == []


def test_emission_never_raises_on_garbage(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(
        decision=None,
        asset="BTC",
        ticker="KXBTC15M-T-00",
        spot_price=float("nan"),
        strike_price=50000.0,
        seconds_to_expiry=450.0,
        annualized_vol=0.55,
        p_yes_driftless=0.62,
        rti_returns={"rti_return_60s": "garbage"},
    ) is False
    assert _rows(path, "drift_calibration_shadow_eval") == []
