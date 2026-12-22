"""Canary shadow containment regression (2026-12-22).

The DOGE NO@14 and XRP NO@70 losses were both sub-threshold canary tuition
fills.  The lane may still emit shadow candidates for counterfactual evidence,
but production must not route them live unless shadow mode is explicitly
turned off, and any future live experiment must keep the structural vetoes.
"""
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TD_SRC = os.path.join(_ROOT, "merid", "prediction", "trade_decision.py")
_GRID_SRC = os.path.join(_ROOT, "merid", "prediction", "agent_grid_15m.py")
_LIVE_CFG_SRC = os.path.join(_ROOT, "merid", "config", "live_config.py")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_canary_shadow_mode_defaults_on_and_suppresses_before_dispatch():
    src = _read(_GRID_SRC)
    assert 'MERID_CANARY_SHADOW_MODE", "1"' in src
    assert '"canary_shadow_mode" if _canary_shadow' in src
    assert "_shadow_count = _record_canary_submission" in src
    assert "reason_code=_suppress_reason" in src
    assert "no_trade_reason=_suppress_reason" in src
    assert '"shadow_mode": _canary_shadow' in src


def test_canary_core_gates_include_structural_vetoes():
    src = _read(_TD_SRC)
    yes_anchor = src.index('if _cs == "yes":')
    yes_start = src.index("_core_gates_ok = (", yes_anchor)
    yes_end = src.index("_measurement_gates_ok", yes_start)
    yes_core = src[yes_start:yes_end]
    for term in (
        "_yes_regime_ok",
        "_yes_mom_block is None",
        "_yes_spike_pin_block is None",
        "_yes_orbiter_block is None",
        "_yes_lotto_block is None",
    ):
        assert term in yes_core

    no_anchor = src.index("else:", yes_end)
    no_start = src.index("_core_gates_ok = (", no_anchor)
    no_end = src.index("_measurement_gates_ok", no_start)
    no_core = src[no_start:no_end]
    for term in (
        "_no_regime_ok",
        "_no_mom_block is None",
        "_no_spike_pin_block is None",
        "_no_orbiter_block is None",
        "_no_lotto_block is None",
    ):
        assert term in no_core


def test_canary_noise_floor_default_is_two_cents():
    src = _read(_TD_SRC)
    assert 'MERID_CANARY_MIN_EDGE_CENTS", "2.0"' in src


def test_canary_shadow_mode_is_live_config_schema_known():
    src = _read(_LIVE_CFG_SRC)
    assert '"MERID_CANARY_SHADOW_MODE"' in src


def test_canary_block_attribution_includes_structural_vetoes():
    src = _read(_TD_SRC)
    block_start = src.index('_gate_fails = [')
    block_end = src.index(') if not ok', block_start)
    block = src[block_start:block_end]
    for term in ('"momentum"', '"spike_pin"', '"orbiter"', '"lotto"'):
        assert term in block
