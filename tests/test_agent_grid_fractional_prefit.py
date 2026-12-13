"""Fractional sizing helpers in the agent-grid allocation seam."""

from decimal import Decimal

import pytest

from merid.prediction.agent_grid_15m import (
    _approved_cc_to_contracts,
    _cap_fit_count,
    _depth_floor_cc,
    _scale_approved_size_cc,
)


def test_approved_centi_contracts_become_exact_fractional_contracts():
    assert _approved_cc_to_contracts(Decimal("75")) == pytest.approx(0.75)
    assert _approved_cc_to_contracts(Decimal("155")) == pytest.approx(1.55)


def test_cap_fit_uses_centi_contract_floor_not_whole_contracts():
    assert _cap_fit_count(price_cents=90, cap_usd=0.40) == pytest.approx(0.44)
    assert _cap_fit_count(price_cents=90, cap_usd=2.47) == pytest.approx(2.74)
    assert _cap_fit_count(price_cents=90, cap_usd=0.005) == 0.0


def test_size_scale_floor_is_one_centi_contract_not_one_contract():
    assert _scale_approved_size_cc(0.5, Decimal("75")) == 37
    assert _scale_approved_size_cc(0.0, Decimal("75")) == 1
    assert _scale_approved_size_cc(0.5, Decimal("0")) == 0


def test_depth_floor_cc_preserves_fractional_centigrid():
    assert _depth_floor_cc(275) == 275
    assert _depth_floor_cc(275.9) == 275
    assert _depth_floor_cc(75) == 75
    assert _depth_floor_cc(0) == 0


def test_fractional_contract_caps_floor_to_centi_grid():
    from merid.prediction.agent_grid_15m import _contract_cap_to_cc

    assert _contract_cap_to_cc(0.755) == 75
    assert _contract_cap_to_cc(1.999) == 199
    assert _contract_cap_to_cc(0.004) == 0


def test_role_fee_pair_preserves_zero_maker_fee_on_quadratic_series():
    """Zero is the real maker fee, not a failed-computation sentinel."""
    from merid.prediction.agent_grid_15m import _role_fee_pair_cents

    taker_fee, maker_fee = _role_fee_pair_cents(60, 40)
    assert taker_fee > 0
    assert maker_fee == 0.0
