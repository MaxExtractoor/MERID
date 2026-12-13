"""Canonical allocator exposure must preserve fractional positions/orders."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from merid.prediction.agent_grid_15m import LeanAgentGrid15m


def _grid(position_cache, exchange_positions, open_orders):
    grid = object.__new__(LeanAgentGrid15m)
    grid.position_cache = position_cache
    grid._last_exchange_positions = exchange_positions
    grid._last_open_orders = open_orders
    return grid


def test_open_order_string_count_does_not_crash_and_preserves_fractional_size():
    cache = SimpleNamespace(get_all_positions=lambda validate_freshness=False: {})
    grid = _grid(
        cache,
        [],
        [{
            "market_id": "KXBTC15M-T1",
            "side": "yes",
            "contracts": "0.75",
            "initial_contracts": "0.75",
            "remaining_contracts": "0.75",
            "quantity_cc": 75,
            "remaining_quantity_cc": 75,
            "price_cents": 90,
            "order_id": "o1",
        }],
    )

    positions = grid._build_canonical_live_positions(["BTC"])
    assert len(positions) == 1
    assert positions[0].contracts == pytest.approx(0.75)
    assert positions[0].notional_usd == pytest.approx(0.675)
    assert positions[0].pending_order_open is True


def test_partially_filled_resting_order_counts_position_plus_remaining():
    position = SimpleNamespace(
        contracts=Decimal("0.25"),
        avg_price_cents=90,
        current_price_cents=90,
        thesis_side="yes",
        side="yes",
    )
    cache = SimpleNamespace(
        get_all_positions=lambda validate_freshness=False: {"KXBTC15M-T1": position}
    )
    grid = _grid(
        cache,
        [{"market_id": "KXBTC15M-T1"}],
        [{
            "market_id": "KXBTC15M-T1",
            "side": "yes",
            "contracts": "1.00",
            "initial_contracts": "1.00",
            "remaining_contracts": "0.75",
            "quantity_cc": 100,
            "remaining_quantity_cc": 75,
            "price_cents": 90,
            "order_id": "o1",
        }],
    )

    positions = grid._build_canonical_live_positions(["BTC"])
    assert len(positions) == 1
    # 0.25ct filled + 0.75ct still resting = the original 1ct worst case.
    assert positions[0].contracts == pytest.approx(1.0)
    assert position
