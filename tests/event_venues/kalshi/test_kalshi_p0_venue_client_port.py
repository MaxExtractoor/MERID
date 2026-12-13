"""
P0 tests for the normalized ``KalshiExecutionPort`` contract.

These tests drive ``DeterministicKalshiClient`` through the port boundary
(``set_kalshi_execution_port`` / ``get_kalshi_execution_port``) to verify
order entry, lookup, cancellation, positions, fills, and market state.

All calls are async; no respx / no real network.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

import pytest

from merid.event_venues.base import VenuePosition
from merid.event_venues.kalshi.port import (
    CreateOrderRequest,
    get_kalshi_execution_port,
    reset_kalshi_execution_port_for_testing,
    set_kalshi_execution_port,
)
from tests.event_venues.kalshi.deterministic_kalshi_client import (
    DeterministicKalshiClient,
)

TICKER = "KXBTC15M-TEST-50000"
SETTLED_TICKER = "KXBTC15M-TEST-SETTLED"
EXPIRED_TICKER = "KXBTC15M-TEST-EXPIRED"


@pytest.fixture
def client() -> DeterministicKalshiClient:
    """Fresh deterministic simulator injected as the global KalshiExecutionPort."""
    c = DeterministicKalshiClient()
    c.set_time(1_700_000_000)
    c.set_balance(Decimal("10000"), locked=Decimal("0"))
    set_kalshi_execution_port(c)
    yield c
    reset_kalshi_execution_port_for_testing()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_order_request(
    client_order_id: str,
    size: int = 2,
    price_cents: Optional[int] = 50,
    tif: str = "GTC",
    ticker: str = TICKER,
    side: str = "buy",
    outcome: str = "yes",
) -> CreateOrderRequest:
    return CreateOrderRequest(
        ticker=ticker,
        side=side,
        outcome=outcome,
        size=Decimal(size),
        price_cents=price_cents,
        time_in_force=tif,
        client_order_id=client_order_id,
    )


# ---------------------------------------------------------------------------
# Normalized port contract coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_port_create_order_returns_order_id_and_status(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()
    client.set_orderbook(
        TICKER,
        best_bid_cents=40,
        best_ask_cents=60,
        bid_size=Decimal("10"),
        ask_size=Decimal("10"),
    )

    req = _create_order_request("port-create", size=4, price_cents=50)
    resp = await port.create_order(req)

    assert resp.success
    assert resp.order_id is not None
    assert resp.order_id.startswith("ord-")
    assert resp.client_order_id == "port-create"
    assert resp.status == "resting"
    assert resp.filled_size == Decimal("0")
    assert resp.remaining_size == Decimal("4")
    assert resp.average_price_cents == 50


@pytest.mark.asyncio
async def test_port_get_order_by_client_order_id(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()
    client.set_orderbook(
        TICKER,
        best_bid_cents=40,
        best_ask_cents=60,
        bid_size=Decimal("10"),
        ask_size=Decimal("10"),
    )

    req = _create_order_request("port-lookup", size=2, price_cents=50)
    resp = await port.create_order(req)
    assert resp.success

    order = await port.get_order(client_order_id="port-lookup")
    assert order is not None
    assert order.client_order_id == "port-lookup"
    assert order.ticker == TICKER
    assert order.side == "buy"
    assert order.outcome == "yes"
    assert order.status == "resting"
    assert order.price_cents == 50
    assert order.order_id == resp.order_id


@pytest.mark.asyncio
async def test_port_cancel_order_returns_cancel_result(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()
    client.set_orderbook(
        TICKER,
        best_bid_cents=40,
        best_ask_cents=60,
        bid_size=Decimal("10"),
        ask_size=Decimal("10"),
    )

    req = _create_order_request("port-cancel", size=2, price_cents=50)
    create = await port.create_order(req)
    assert create.success

    cancel = await port.cancel_order(create.order_id)
    assert cancel.success
    assert cancel.order_id == create.order_id
    assert cancel.new_status == "canceled"

    order = await port.get_order(create.order_id)
    assert order is not None
    assert order.status == "canceled"


@pytest.mark.asyncio
async def test_port_get_open_orders_filters_terminal(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()
    client.set_orderbook(
        TICKER,
        best_bid_cents=40,
        best_ask_cents=60,
        bid_size=Decimal("10"),
        ask_size=Decimal("10"),
    )

    # Resting GTC — should remain open.
    resting = _create_order_request("port-open", size=2, price_cents=50)
    await port.create_order(resting)

    # IOC no-fill — terminal.
    ioc_unfilled = _create_order_request(
        "port-ioc-unfilled", size=2, price_cents=50, tif="IOC"
    )
    await port.create_order(ioc_unfilled)

    # IOC full fill — terminal.
    ioc_filled = _create_order_request(
        "port-ioc-filled", size=2, price_cents=60, tif="IOC"
    )
    await port.create_order(ioc_filled)

    # GTC then canceled — terminal.
    to_cancel = _create_order_request("port-canceled", size=2, price_cents=50)
    created = await port.create_order(to_cancel)
    assert created.success
    await port.cancel_order(created.order_id)

    open_orders = await port.get_open_orders()
    assert len(open_orders) == 1
    assert open_orders[0].client_order_id == "port-open"
    assert open_orders[0].status == "resting"

    open_client_ids = {o.client_order_id for o in open_orders}
    assert "port-ioc-unfilled" not in open_client_ids
    assert "port-ioc-filled" not in open_client_ids
    assert "port-canceled" not in open_client_ids


@pytest.mark.asyncio
async def test_port_get_positions_returns_live_positions(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()

    # Set live positions directly.
    client.set_live_positions(
        market_positions=[
            {
                "ticker": TICKER,
                "side": "yes",
                "count": 7,
                "avg_price_dollars": Decimal("0.55"),
            },
        ],
        event_positions=[],
    )

    # Historical / settled positions must not appear in the live endpoint.
    client.set_historical_positions(
        [
            VenuePosition(
                market_id=SETTLED_TICKER,
                outcome_id="yes",
                size=Decimal("10"),
                average_entry_price=Decimal("0.60"),
                venue="kalshi",
            ),
        ]
    )

    response = await port.get_positions()
    assert len(response.positions) == 1

    pos = response.positions[0]
    assert pos.ticker == TICKER
    assert pos.outcome == "yes"
    assert pos.size == Decimal("7")
    assert pos.average_entry_price_cents == 55


@pytest.mark.asyncio
async def test_port_get_historical_positions_returns_settled_positions(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()

    client.set_live_positions(market_positions=[], event_positions=[])
    client.set_historical_positions(
        [
            VenuePosition(
                market_id=SETTLED_TICKER,
                outcome_id="yes",
                size=Decimal("12"),
                average_entry_price=Decimal("0.60"),
                venue="kalshi",
            ),
        ]
    )

    response = await port.get_historical_positions()
    assert len(response.positions) == 1

    pos = response.positions[0]
    assert pos.ticker == SETTLED_TICKER
    assert pos.outcome == "yes"
    assert pos.size == Decimal("12")
    assert pos.average_entry_price_cents == 60

    # Live endpoint stays empty.
    live = await port.get_positions()
    assert len(live.positions) == 0


@pytest.mark.asyncio
async def test_port_get_fills_pagination_and_since_ts(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()
    base = client.get_time()

    for i in range(5):
        fill = {
            "trade_id": f"trade-{i}",
            "order_id": f"ord-{i}",
            "market_ticker": TICKER,
            "side": "yes",
            "action": "buy",
            "count": 1,
            "yes_price": 50,
            "no_price": 50,
            "price": "0.50",
            "fee": "0",
            "created_time": datetime.fromtimestamp(
                base + i, tz=timezone.utc
            ).isoformat(),
        }
        client.inject_fill(fill)

    # since_ts filtering: include base+2 and later (3 fills)
    since_response = await port.get_fills(since_ts=base + 2)
    assert len(since_response.fills) == 3
    fill_ids = [f.fill_id for f in since_response.fills]
    assert fill_ids == ["trade-2", "trade-3", "trade-4"]

    # pagination by limit: only first 2 fills
    limit_response = await port.get_fills(limit=2)
    assert len(limit_response.fills) == 2
    assert limit_response.fills[0].fill_id == "trade-0"
    assert limit_response.fills[1].fill_id == "trade-1"


@pytest.mark.asyncio
async def test_port_get_market_resolved_state(
    client: DeterministicKalshiClient,
) -> None:
    port = get_kalshi_execution_port()

    client.set_market_expired(EXPIRED_TICKER)
    expired = await port.get_market(EXPIRED_TICKER)
    assert expired.success
    assert expired.market is not None
    assert expired.market.resolved is True
    assert expired.market.active is False
    assert expired.market.resolution == "expired"

    client.set_market(TICKER)
    active = await port.get_market(TICKER)
    assert active.success
    assert active.market is not None
    assert active.market.resolved is False
    assert active.market.active is True


def test_placed_order_parser_preserves_missing_vs_explicit_zero_remaining() -> None:
    """Absent remainder evidence is unknown; explicit zero is terminal evidence."""
    from merid.event_venues.kalshi.client import KalshiVenueClient

    client = object.__new__(KalshiVenueClient)
    base = {
        "order_id": "venue-order-parse",
        "ticker": TICKER,
        "book_side": "ask",
        "action": "buy",
        "status": "accepted",
        "fill_count": "0.00",
        "yes_price_dollars": "0.96",
    }

    missing = client._to_placed_order(dict(base))
    assert missing is not None
    assert missing.remaining_size is None

    explicit_zero = client._to_placed_order(dict(base, remaining_count_fp="0.00"))
    assert explicit_zero is not None
    assert explicit_zero.remaining_size == Decimal("0.00")

    legacy_total_fallback = client._to_placed_order(dict(base, initial_count_fp="1.00"))
    assert legacy_total_fallback is not None
    assert legacy_total_fallback.remaining_size == Decimal("1.00")


def test_port_order_lookup_missing_remainder_falls_back_conservatively() -> None:
    """Normalized snapshots must not convert unknown remainder into terminal zero."""
    from merid.event_venues.base import PlacedOrder
    from merid.event_venues.kalshi.venue_client_port import _placed_order_to_order

    placed = PlacedOrder(
        order_id="venue-order-missing-remainder",
        market_id=TICKER,
        side="buy",
        outcome_id="yes",
        size=Decimal("2.00"),
        filled_size=Decimal("0.50"),
        remaining_size=None,
        price=Decimal("0.96"),
        status="accepted",
        raw_data={"time_in_force": "GTC"},
    )

    normalized = _placed_order_to_order(placed)
    assert normalized.remaining_size == Decimal("1.50")


@pytest.mark.asyncio
async def test_live_client_cancel_derives_shard_market_ticker_from_order_lookup() -> None:
    """A cancel without an explicit ticker must not default shard-2 orders to shard 0."""
    import threading

    from merid.event_venues.base import PlacedOrder
    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_market_hints = {}
    client._order_market_hints_lock = threading.Lock()
    client._order_market_hints_max = 10000

    async def _get_order_result(order_id, market_id=None):
        return OperationResult.ok(
            PlacedOrder(
                order_id=order_id,
                market_id=TICKER,
                side="buy",
                outcome_id="yes",
                size=Decimal("1"),
                price=Decimal("0.50"),
                status="resting",
            )
        )

    captured = {}

    async def _request(method, path, params=None, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["params"] = params
        return OperationResult.ok({"order_id": "ord-shard2", "reduced_by": "1.00"})

    client.get_order_result = _get_order_result
    client._request_with_resilience = _request

    result = await client.cancel_order_result("ord-shard2")

    assert result.success
    assert captured["method"] == "DELETE"
    assert captured["path"] == "/portfolio/events/orders/ord-shard2"
    assert captured["params"] == {"market_ticker": TICKER, "exchange_index": -1}


@pytest.mark.asyncio
async def test_live_client_cancel_uses_local_market_hint_when_order_read_lags() -> None:
    """Read-after-write lag must not defeat shard auto-routing for a just-placed order."""
    import threading

    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_market_hints = {}
    client._order_market_hints_lock = threading.Lock()
    client._order_market_hints_max = 10000
    client._remember_order_market("ord-shard2", TICKER)

    async def _get_order_result(order_id, market_id=None):
        return OperationResult.ok(None)

    captured = {}

    async def _request(method, path, params=None, **kwargs):
        captured["params"] = params
        return OperationResult.ok({"order_id": "ord-shard2", "reduced_by": "1.00"})

    client.get_order_result = _get_order_result
    client._request_with_resilience = _request

    result = await client.cancel_order_result("ord-shard2")

    assert result.success
    assert captured["params"] == {"market_ticker": TICKER, "exchange_index": -1}


@pytest.mark.asyncio
async def test_live_client_batch_cancel_chunks_and_uses_market_hints() -> None:
    """Emergency batch cancel must cover all inputs and shard-route non-shard-0 orders."""
    import threading

    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_market_hints = {}
    client._order_market_hints_lock = threading.Lock()
    client._order_market_hints_max = 10000

    order_ids = [f"ord-{i}" for i in range(21)]
    for oid in order_ids:
        client._remember_order_market(oid, TICKER)

    calls = []

    async def _request(method, path, json_data=None, **kwargs):
        calls.append({"method": method, "path": path, "json_data": json_data})
        return OperationResult.ok({
            "orders": [
                {"order_id": item["order_id"], "reduced_by": "1.00"}
                for item in json_data["orders"]
            ]
        })

    client._request_with_resilience = _request

    result = await client.batch_cancel_orders(order_ids)

    assert result["count"] == 21
    assert result["failed"] == []
    assert result["batches"] == 2
    assert len(calls) == 2
    assert len(calls[0]["json_data"]["orders"]) == 20
    assert len(calls[1]["json_data"]["orders"]) == 1
    for call in calls:
        assert call["method"] == "DELETE"
        assert call["path"] == "/portfolio/events/orders/batched"
        assert all(
            item.get("market_ticker") == TICKER
            for item in call["json_data"]["orders"]
        )


@pytest.mark.asyncio
async def test_live_client_decrease_uses_market_ticker_auto_routing() -> None:
    """Decrease is a sharded write and must carry market_ticker + exchange_index=-1."""
    import threading

    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_market_hints = {}
    client._order_market_hints_lock = threading.Lock()
    client._order_market_hints_max = 10000
    client._remember_order_market("ord-shard2", TICKER)

    captured = {}

    async def _request(method, path, json_data=None, **kwargs):
        captured["json_data"] = json_data
        return OperationResult.ok({"order_id": "ord-shard2", "remaining_count": "0.50"})

    client._request_with_resilience = _request

    result = await client.decrease_order("ord-shard2", reduce_by=1)

    assert result.success
    assert captured["json_data"]["market_ticker"] == TICKER
    assert captured["json_data"]["exchange_index"] == -1


@pytest.mark.asyncio
async def test_live_client_amend_validate_forces_ticker_auto_routing() -> None:
    """The resting-order chase amend path must not fall back to shard 0."""
    import threading

    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_market_hints = {}
    client._order_market_hints_lock = threading.Lock()
    client._order_market_hints_max = 10000

    captured = {}

    async def _request(method, path, json_data=None, **kwargs):
        if method == "GET":
            return OperationResult.ok({
                "order": {
                    "order_id": "ord-shard2",
                    "ticker": TICKER,
                    "action": "buy",
                    "outcome_side": "yes",
                    "fill_count_fp": "0.00",
                    "remaining_count_fp": "1.00",
                    "client_order_id": "client-ord-shard2",
                }
            })
        captured["json_data"] = json_data
        return OperationResult.ok({"order_id": "ord-shard2", "remaining_count": "1.00"})

    client._request_with_resilience = _request

    amended = await client.amend_order_and_validate(
        order_id="ord-shard2",
        expected_ticker=TICKER,
        yes_price=51,
    )

    assert amended["order_id"] == "ord-shard2"
    assert captured["json_data"]["ticker"] == TICKER
    assert captured["json_data"]["exchange_index"] == -1
    assert captured["json_data"]["count"] == "1.00"


@pytest.mark.asyncio
async def test_live_client_cancel_attempts_despite_async_read_404_when_ticker_known() -> None:
    """Kalshi order reads can 404 briefly after writes; that must not suppress cancel."""
    import threading

    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_market_hints = {}
    client._order_market_hints_lock = threading.Lock()
    client._order_market_hints_max = 10000
    client._remember_order_market("ord-shard2", TICKER)

    async def _get_order_result(order_id, market_id=None):
        return OperationResult.fail(Exception("404 not_found"))

    captured = {}

    async def _request(method, path, params=None, **kwargs):
        captured["params"] = params
        return OperationResult.ok({"order_id": "ord-shard2", "reduced_by": "1.00"})

    client.get_order_result = _get_order_result
    client._request_with_resilience = _request

    result = await client.cancel_order_result("ord-shard2")

    assert result.success
    assert captured["params"] == {"market_ticker": TICKER, "exchange_index": -1}


@pytest.mark.asyncio
async def test_live_client_create_order_group_uses_current_contract_schema() -> None:
    """Order-group creation must use /create and contracts_limit, not legacy name/max_cost."""
    import threading

    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_group_exchange_hints = {}
    client._order_group_exchange_hints_lock = threading.Lock()
    client._order_group_exchange_hints_max = 10000

    captured = {}

    async def _request(method, path, json_data=None, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["json_data"] = json_data
        return OperationResult.ok({"order_group_id": "og-shard2", "subaccount": 0, "exchange_index": 2})

    client._request_with_resilience = _request

    result = await client.create_order_group(
        "legacy-label",
        100000,
        contracts_limit=100,
        exchange_index=2,
    )

    assert result.success
    assert result.data == "og-shard2"
    assert captured["method"] == "POST"
    assert captured["path"] == "/portfolio/order_groups/create"
    assert captured["json_data"] == {"contracts_limit": 100, "exchange_index": 2}
    assert client._order_group_exchange_hint("og-shard2") == 2


@pytest.mark.asyncio
async def test_live_client_order_group_mutation_resolves_shard_before_write() -> None:
    """Limit/reset/trigger/delete writes must not silently default shard-2 groups to shard 0."""
    import threading

    from merid.event_venues.kalshi.client import KalshiVenueClient
    from merid.resilience import OperationResult

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client._order_group_exchange_hints = {}
    client._order_group_exchange_hints_lock = threading.Lock()
    client._order_group_exchange_hints_max = 10000

    async def _get_order_group(group_id):
        return OperationResult.ok({"order_group_id": group_id, "exchange_index": 2})

    captured = {}

    async def _request(method, path, params=None, json_data=None, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["params"] = params
        captured["json_data"] = json_data
        return OperationResult.ok({})

    client.get_order_group = _get_order_group
    client._request_with_resilience = _request

    result = await client.set_order_group_limit("og-shard2", contracts_limit=25)

    assert result.success
    assert captured["method"] == "PUT"
    assert captured["path"] == "/portfolio/order_groups/og-shard2/limit"
    assert captured["params"] == {"exchange_index": 2}
    assert captured["json_data"] == {"contracts_limit": 25}
    assert client._order_group_exchange_hint("og-shard2") == 2
