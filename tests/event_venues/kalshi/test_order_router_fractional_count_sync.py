"""Fractional count synchronization helpers for the order router."""

from decimal import Decimal

import pytest

from merid.event_venues.kalshi.order_router import (
    OrderIntent,
    _count_fp_for_notional_usd,
    _set_intent_count_fp,
)


def test_set_intent_count_fp_keeps_legacy_and_fixed_point_counts_in_sync():
    intent = OrderIntent(ticker="KXBTC15M-T", price_cents=90, count=0.75)
    _set_intent_count_fp(intent, Decimal("0.42"))

    assert intent.count_fp == Decimal("0.42")
    assert intent.count == pytest.approx(0.42)


def test_notional_cap_converts_to_floor_aligned_centi_contracts():
    # $0.40 at a 90c contract affords 0.444... contracts; the executable
    # centi-contract grid floors to 0.44 rather than truncating to zero or
    # rounding up beyond the cap.
    assert _count_fp_for_notional_usd(0.40, 90) == Decimal("0.44")
    assert _count_fp_for_notional_usd(0.005, 90) == Decimal("0.00")


def test_profit_trail_floor_uses_fractional_order_size_for_fee_reserve(monkeypatch):
    """The trail fee helper must receive the real fractional position size."""
    import merid.event_venues.kalshi.fees as fee_mod
    from merid.event_venues.kalshi.order_router import _profit_trail_params

    seen = []

    def fake_fee(price_cents, size):
        seen.append((price_cents, Decimal(str(size))))
        return Decimal("1")

    monkeypatch.setattr(
        fee_mod, "compute_taker_fee_per_contract_cents", fake_fee
    )
    params = _profit_trail_params("BTC", 50, size=Decimal("0.37"))

    assert seen == [(54, Decimal("0.37"))]
    assert params["floor_price_cents"] == 52
