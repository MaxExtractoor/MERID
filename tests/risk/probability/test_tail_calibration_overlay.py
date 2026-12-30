"""Tests for the tail-calibration overlay resolution + integrity contract.

The overlay is the non-gated refit target that ended the structural
boot-gate conflict (2026-12-30): scheduled refits promote here with a
sha256/schema sidecar; readers fail closed to the committed baseline on
any validation failure.
"""

from __future__ import annotations

import hashlib
import json
import os

import pytest


@pytest.fixture()
def overlay_env(tmp_path, monkeypatch):
    baseline = tmp_path / "baseline.json"
    overlay = tmp_path / "overlay.json"
    monkeypatch.setenv("MERID_TAIL_CALIBRATION_PATH", str(baseline))
    monkeypatch.setenv("MERID_TAIL_CALIBRATION_OVERLAY_PATH", str(overlay))
    from merid.risk.probability import tail_calibration_overlay as mod

    mod.reset_validation_cache()
    yield mod, baseline, overlay
    mod.reset_validation_cache()


def _valid_payload():
    return {
        "yes_held_prices": [0.1, 0.5, 0.9],
        "yes_actual_probs": [0.05, 0.45, 0.85],
        "no_held_prices": [0.1, 0.5, 0.9],
        "no_actual_probs": [0.05, 0.45, 0.85],
        "buffer": 0.05,
        "n_trades": 100,
    }


def test_roundtrip_valid_overlay(overlay_env):
    mod, _baseline, overlay = overlay_env
    payload = _valid_payload()
    assert mod.write_overlay_atomic(payload, source="test") is True
    assert overlay.exists()
    assert mod.meta_path_for(overlay).exists()
    out = mod.read_validated_overlay()
    assert out is not None
    assert out[2]["yes_held_prices"] == payload["yes_held_prices"]


def test_hash_mismatch_rejected(overlay_env):
    mod, _baseline, overlay = overlay_env
    assert mod.write_overlay_atomic(_valid_payload(), source="test")
    # Corrupt the payload after the meta was written — simulates a torn write.
    overlay.write_text(json.dumps(_valid_payload()) + " ", encoding="utf-8")
    mod.reset_validation_cache()
    assert mod.read_validated_overlay() is None


def test_missing_meta_rejected(overlay_env):
    mod, _baseline, overlay = overlay_env
    overlay.write_text(json.dumps(_valid_payload()), encoding="utf-8")
    mod.reset_validation_cache()
    assert mod.read_validated_overlay() is None


def test_schema_mismatch_rejected(overlay_env):
    mod, _baseline, overlay = overlay_env
    raw = json.dumps(_valid_payload()).encode("utf-8")
    overlay.write_bytes(raw)
    meta = mod.compute_meta(raw, source="test")
    meta["schema_version"] = 999
    mod.meta_path_for(overlay).write_text(json.dumps(meta), encoding="utf-8")
    mod.reset_validation_cache()
    assert mod.read_validated_overlay() is None


def test_shape_validation_rejects_out_of_range_prob(overlay_env):
    mod = overlay_env[0]
    bad = _valid_payload()
    bad["yes_actual_probs"] = [0.05, 1.4, 0.85]
    assert mod.validate_curve_shape(bad) is not None
    assert mod.validate_curve_shape(_valid_payload()) is None


def test_shape_validation_rejects_empty_and_mismatched(overlay_env):
    mod = overlay_env[0]
    assert mod.validate_curve_shape({}) is not None
    bad = _valid_payload()
    bad["yes_actual_probs"] = [0.05]
    assert mod.validate_curve_shape(bad) is not None


def test_effective_artifact_prefers_overlay_then_falls_back(overlay_env):
    mod, baseline, overlay = overlay_env
    baseline.write_text(json.dumps(_valid_payload()), encoding="utf-8")
    # No overlay yet: baseline wins.
    mod.reset_validation_cache()
    path, _mtime, source = mod.effective_artifact()
    assert source == "baseline"
    assert str(path) == str(baseline)
    # Valid overlay appears: overlay wins.
    assert mod.write_overlay_atomic(_valid_payload(), source="test")
    mod.reset_validation_cache()
    path, _mtime, source = mod.effective_artifact()
    assert source == "overlay"
    # Overlay corrupted: back to baseline.
    overlay.write_text("garbage", encoding="utf-8")
    mod.reset_validation_cache()
    _p, _m, source = mod.effective_artifact()
    assert source == "baseline"


def test_validation_cache_keyed_on_mtime(overlay_env):
    mod, _baseline, overlay = overlay_env
    assert mod.write_overlay_atomic(_valid_payload(), source="test")
    mod.reset_validation_cache()
    first = mod.read_validated_overlay()
    assert first is not None
    # Same mtimes -> cached object returned (same list identity).
    second = mod.read_validated_overlay()
    assert second is first


def test_loader_uses_validated_overlay(tmp_path, monkeypatch):
    """End-to-end: load_tail_calibrator resolves overlay-first."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    baseline = data_dir / "probability_tail_calibration.json"
    overlay = tmp_path / "overlay.json"
    base_payload = _valid_payload()
    base_payload["yes_actual_probs"] = [0.05, 0.45, 0.80]
    baseline.write_text(json.dumps(base_payload), encoding="utf-8")
    # No MERID_TAIL_CALIBRATION_PATH for this test — that env forces the
    # explicit-path legacy branch.  Point the module root at tmp_path so the
    # default baseline resolves inside it.
    monkeypatch.delenv("MERID_TAIL_CALIBRATION_PATH", raising=False)
    monkeypatch.setenv("MERID_TAIL_CALIBRATION_OVERLAY_PATH", str(overlay))
    from merid.risk.probability import tail_calibration_overlay as mod
    from merid.risk.probability import tail_calibrator as tc

    monkeypatch.setattr(mod, "_ROOT", tmp_path)
    mod.reset_validation_cache()
    tc.clear_tail_calibrator_cache()
    try:
        cal = tc.load_tail_calibrator()
        assert cal is not None
        assert max(cal.yes_actual_probs) == pytest.approx(0.80)
        # Overlay with a distinguishable curve.
        ov_payload = _valid_payload()
        ov_payload["yes_actual_probs"] = [0.01, 0.02, 0.03]
        assert mod.write_overlay_atomic(ov_payload, source="test")
        mod.reset_validation_cache()
        cal2 = tc.load_tail_calibrator()
        assert cal2 is not None
        assert max(cal2.yes_actual_probs) == pytest.approx(0.03)
        # Corrupt the overlay -> fail closed to baseline values.
        overlay.write_text("broken", encoding="utf-8")
        mod.reset_validation_cache()
        tc.clear_tail_calibrator_cache()
        cal3 = tc.load_tail_calibrator()
        assert cal3 is not None
        assert max(cal3.yes_actual_probs) == pytest.approx(0.80)
    finally:
        tc.clear_tail_calibrator_cache()
        mod.reset_validation_cache()
