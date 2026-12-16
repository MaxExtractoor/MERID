"""Regression coverage for tapered deci-cent crypto-15m wire prices."""

from decimal import Decimal

import pytest

from merid.event_venues.base import VenueOrder
from merid.event_venues.kalshi.client import KalshiVenueClient
from merid.resilience import OperationResult


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,expected_side,expected_wire_price",
    [
        ("yes", "bid", "0.9530"),  # YES 95.3c is already YES-space
        ("no", "ask", "0.0470"),   # NO 95.3c complements to YES 4.7c exactly
    ],
)
async def test_v2_wire_preserves_deci_cent_price_and_exact_no_complement(
    monkeypatch,
    outcome,
    expected_side,
    expected_wire_price,
):
    client = object.__new__(KalshiVenueClient)
    captured = {}

    async def fake_request(method, path, json_data=None, operation_name=None, headers=None, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["json"] = json_data
        return OperationResult.ok(
            {
                "order": {
                    "order_id": "venue-order-deci-cent",
                    "status": "accepted",
                    "fill_count_fp": "0.00",
                    "remaining_count_fp": "0.00",
                }
            },
            latency_ms=1.0,
            retries=0,
        )

    client._request_with_resilience = fake_request
    monkeypatch.setattr(
        "merid.event_venues.kalshi.client._persist_wire_snapshot",
        lambda record: None,
    )

    order = VenueOrder(
        market_id="KXBTC15M-26DEC121645-45",
        side="buy",
        outcome_id=outcome,
        size=Decimal("1.00"),
        price=Decimal("0.953"),
        order_type="limit",
        time_in_force="IOC",
        client_order_id=f"coid-deci-{outcome}",
        source="agent_grid",
        decision_lane="pinned_fav",
        exchange_index=2,
    )

    result = await client.place_order_result(order, exchange_index=2)

    assert result.success, result.error
    body = captured["json"]
    assert captured["path"] == "/portfolio/events/orders"
    assert body["side"] == expected_side
    assert body["price"] == expected_wire_price
    assert body["count_fp"] == "1"
    assert body["exchange_index"] == 2


@pytest.mark.asyncio
async def test_router_fill_application_preserves_fractional_price_in_ledger_and_cache(monkeypatch):
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        OrderResult,
        TradingMode,
        _apply_order_result_to_canonical_state,
    )

    captured_fill = {}
    cache_kwargs = {}

    class Ledger:
        def on_fill(self, fill):
            captured_fill["fill"] = fill

    class Cache:
        def get_position(self, ticker):
            return None

        async def on_fill(self, **kwargs):
            cache_kwargs.update(kwargs)

    monkeypatch.setattr(
        "merid.event_venues.kalshi.fills_ledger.get_fills_ledger",
        lambda: Ledger(),
    )
    monkeypatch.setattr(
        "merid.event_venues.kalshi.position_cache.get_position_cache",
        lambda: Cache(),
    )

    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="yes",
        action="buy",
        price_cents=95.3,
        count=1,
        count_fp=Decimal("1.5"),
        time_in_force="ioc",
        source="fractional_test",
        agent_id="test_agent",
    )
    result = OrderResult(
        status="filled_live",
        mode=TradingMode.LIVE,
        order_id="venue-order-fractional-fill",
        fill={
            "price_cents": 95.3,
            "count_fp": "1.5",
            "quantity_cc": 150,
            "fee_cents": 0.07,
        },
    )

    await _apply_order_result_to_canonical_state(intent, result)

    fill = captured_fill["fill"]
    assert fill.yes_price_dollars == Decimal("0.953")
    assert fill.no_price_dollars == Decimal("0.047")
    assert fill.canonical_leg_price_cents == pytest.approx(95.3)
    assert fill.execution_price_cents == pytest.approx(95.3)
    assert cache_kwargs["price_cents"] == pytest.approx(95.3)
    assert cache_kwargs["yes_price_cents"] == pytest.approx(95.3)
    assert cache_kwargs["no_price_cents"] == pytest.approx(4.7)


def test_local_orderbook_preserves_tapered_tail_decimal_levels():
    from merid.event_venues.kalshi.orderbook import LocalOrderbook

    book = LocalOrderbook("KXBTC15M-26DEC121645-45")
    book.apply_snapshot({
        "ticker": "KXBTC15M-26DEC121645-45",
        "yes": [[0.9530, 2.5]],
        "no": [[0.0460, 1.0]],
    })

    assert 95.3 in book.yes_levels
    assert 4.6 in book.no_levels
    assert book.get_best_bid()[0] == pytest.approx(95.3)
    assert book.get_best_ask()[0] == pytest.approx(95.4)
    assert book.get_spread() == pytest.approx(0.1)
    assert book.get_midpoint() == pytest.approx(95.35)

    book.apply_delta({
        "ticker": "KXBTC15M-26DEC121645-45",
        "side": "yes",
        "price_dollars": "0.9540",
        "delta_fp": "1.25",
    })
    assert book.yes_levels[95.4] == pytest.approx(1.25)


def test_unified_orderbook_complements_fractional_tail_prices_exactly():
    from merid.event_venues.kalshi.unified_market_state import OrderbookLevel, OrderbookSnapshot

    book = OrderbookSnapshot(
        ticker="KXBTC15M-26DEC121645-45",
        yes_bids=(OrderbookLevel(price_cents=95.3, size=1.0),),
        no_bids=(OrderbookLevel(price_cents=4.7, size=1.0),),
    )
    assert book.best_no_ask == pytest.approx(4.7)
    assert book.best_yes_ask == pytest.approx(95.3)


def test_local_orderbook_unit_contract_at_exact_one_boundary():
    """Integer cents and wire dollar fractions remain distinct at 1.

    ``1`` is a local 1c level; wire ``1.0``/``"1.0000"`` is 100c and must
    never be downgraded into a 1c level by a magnitude heuristic.
    """
    from merid.event_venues.kalshi.orderbook import LocalOrderbook

    wire = LocalOrderbook("KXBTC15M-BOUNDARY-WIRE")
    wire.apply_snapshot({"ticker": "KXBTC15M-BOUNDARY-WIRE", "yes": [[1.0, 1.0]], "no": []})
    assert 1.0 not in wire.yes_levels

    local = LocalOrderbook("KXBTC15M-BOUNDARY-LOCAL")
    local.apply_snapshot({"ticker": "KXBTC15M-BOUNDARY-LOCAL", "yes": [[1, 1.0]], "no": []})
    assert wire.yes_levels == {}
    assert local.yes_levels[1.0] == 1.0
