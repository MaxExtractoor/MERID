"""Fractional exit projection regression tests for loop_15m helpers."""

import pytest


def test_estimate_exit_fees_uses_fractional_count_not_whole_contract_ceil():
    from merid.loop_15m import _estimate_exit_fees

    fractional = _estimate_exit_fees(90, 95, 0.75)
    one_contract = _estimate_exit_fees(90, 95, 1.0)

    assert fractional == pytest.approx(0.73)
    assert fractional < one_contract


def test_fvg_count_scaling_floors_without_rounding_up_or_dust_floor():
    from merid.loop_15m import scale_contract_count_down_cc

    assert scale_contract_count_down_cc(0.75, 0.5) == pytest.approx(0.37)
    assert scale_contract_count_down_cc(0.25, 0.5) == pytest.approx(0.12)
    assert scale_contract_count_down_cc(0.01, 0.5) == 0.0


def test_risk_sizing_ceiling_never_exceeds_decision_approved_count():
    from merid.loop_15m import apply_risk_size_ceiling_cc

    # Kelly/risk output is a ceiling: it may shrink the approved request but
    # must never re-inflate it past the decision/window approval.
    assert apply_risk_size_ceiling_cc(0.50, 1.25) == pytest.approx(0.50)
    assert apply_risk_size_ceiling_cc(1.25, 0.50) == pytest.approx(0.50)
    # Legacy placeholder zero means there is no approved request; use cap.
    assert apply_risk_size_ceiling_cc(0.0, 1.25) == pytest.approx(1.25)


def test_strip_cost_uses_final_wire_price_and_fractional_quantity():
    from decimal import Decimal
    from types import SimpleNamespace

    from merid.loop_15m import _strip_cost_usd_from_result

    result = SimpleNamespace(fill={
        "price_cents": 96,
        "count_fp": "0.25",
        "remaining_count_fp": "0.75",
    })

    # Admission/candidate economics were 1.5ct @90c, but the router repriced
    # and resized the actual resting wire to 1.0ct @96c.  The correlated
    # same-side reservation must follow the wire, not the stale candidate.
    assert _strip_cost_usd_from_result(result, 90, 1.5) == pytest.approx(0.96)


def test_risk_sizing_zero_cap_remains_rejected_not_resurrected():
    from merid.loop_15m import apply_risk_size_ceiling_cc

    assert apply_risk_size_ceiling_cc(1.25, 0.0) == 0.0


def test_terminal_strip_cost_prefers_exact_mixed_price_execution_cost():
    from types import SimpleNamespace

    from merid.loop_15m import _terminal_executed_cost_usd_from_result

    result = SimpleNamespace(fill={"executed_cost_usd": "0.61845"})

    # Integer fallback would be 1.5ct x 41c = $0.615; the exact mixed-price
    # execution cost is fractional-cent precise and must win.
    assert _terminal_executed_cost_usd_from_result(result, 0.615) == pytest.approx(0.61845)


def test_terminal_strip_cost_falls_back_when_exact_cost_missing_or_invalid():
    from types import SimpleNamespace

    from merid.loop_15m import _terminal_executed_cost_usd_from_result

    assert _terminal_executed_cost_usd_from_result(SimpleNamespace(fill={}), 0.615) == pytest.approx(0.615)
    assert _terminal_executed_cost_usd_from_result(
        SimpleNamespace(fill={"executed_cost_usd": "not-a-number"}), 0.615,
    ) == pytest.approx(0.615)
