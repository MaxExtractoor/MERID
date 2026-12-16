"""Failure provenance must survive the client/port/router boundary."""

from unittest.mock import AsyncMock

import pytest

from merid.event_venues.kalshi.order_router import (
    _create_order_outcome_needs_reconciliation,
)
from merid.event_venues.kalshi.port import CreateOrderRequest, CreateOrderResponse
from merid.event_venues.kalshi.venue_client_port import KalshiVenueClientExecutionPort
from merid.resilience.result import OperationResult


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "retries", "certainty", "needs_reconciliation"),
    [
        ({}, 0, "pre_submit", False),
        ({"submission_may_have_been_sent": True, "status_code": 400}, 0, "rejected", False),
        ({"submission_may_have_been_sent": True, "status_code": 400}, 1, "unknown", True),
        ({"submission_may_have_been_sent": True, "status_code": 500}, 0, "unknown", True),
        ({"submission_may_have_been_sent": True, "status_code": 503}, 2, "unknown", True),
        ({"submission_may_have_been_sent": True, "status_code": 429}, 0, "unknown", True),
        ({"submission_may_have_been_sent": True}, 0, "unknown", True),
        ({"submission_may_have_been_sent": True, "status_code": 409}, 0, "unknown", False),
    ],
)
async def test_failure_provenance_survives_adapter(
    monkeypatch, metadata, retries, certainty, needs_reconciliation
):
    from decimal import Decimal
    from types import SimpleNamespace

    import merid.monitoring.bankroll_reconciler as bankroll
    import merid.monitoring.trade_attribution_fact_table as attribution

    monkeypatch.setattr(bankroll, "get_bankroll_reconciler", lambda: None)
    monkeypatch.setattr(attribution, "get_trade_attribution_table", lambda: None)
    failure = OperationResult.fail(Exception("test failure"), retries=retries, **metadata)
    client = SimpleNamespace(place_order_result=AsyncMock(return_value=failure))
    port = KalshiVenueClientExecutionPort(client)
    response = await port.create_order(
        CreateOrderRequest(ticker="KXTEST", side="buy", outcome="yes", size=Decimal("1"))
    )
    assert response.status_code == metadata.get("status_code")
    assert response.submission_certainty == certainty
    assert _create_order_outcome_needs_reconciliation(response) is needs_reconciliation


@pytest.mark.asyncio
async def test_empty_success_is_ambiguous(monkeypatch):
    from decimal import Decimal
    from types import SimpleNamespace

    import merid.monitoring.bankroll_reconciler as bankroll
    import merid.monitoring.trade_attribution_fact_table as attribution

    monkeypatch.setattr(bankroll, "get_bankroll_reconciler", lambda: None)
    monkeypatch.setattr(attribution, "get_trade_attribution_table", lambda: None)
    client = SimpleNamespace(place_order_result=AsyncMock(return_value=OperationResult.ok(None)))
    response = await KalshiVenueClientExecutionPort(client).create_order(
        CreateOrderRequest(ticker="KXTEST", side="buy", outcome="yes", size=Decimal("1"))
    )
    assert response.submission_certainty == "unknown"
    assert _create_order_outcome_needs_reconciliation(response)
    assert _create_order_outcome_needs_reconciliation(None)


@pytest.mark.parametrize(
    ("response", "needs_reconciliation"),
    [
        (CreateOrderResponse(success=True), True),
        (CreateOrderResponse(success=True, order_id="order-1"), False),
        (CreateOrderResponse(success=True, status="accepted"), False),
        (CreateOrderResponse(success=True, status="resting"), False),
    ],
)
def test_success_requires_venue_acceptance_evidence(response, needs_reconciliation):
    assert _create_order_outcome_needs_reconciliation(response) is needs_reconciliation


class _DummyCircuitBreaker:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _bare_transport_client():
    """Build a KalshiVenueClient shell for _request_with_resilience tests."""
    import threading
    from types import SimpleNamespace

    from merid.event_venues.kalshi.client import KalshiVenueClient

    client = KalshiVenueClient.__new__(KalshiVenueClient)
    client.config = SimpleNamespace(rest_base_url="https://example.test/trade-api/v2")
    client._auth_mode = None
    client._rate_tier = "basic"
    client._rate_limiter = None
    client._request_semaphore = None
    client._async_network_init_lock = threading.Lock()
    client._circuit_breaker = _DummyCircuitBreaker()
    client._circuit_open_log_count = 0
    return client


@pytest.mark.asyncio
async def test_create_order_server_error_is_not_blind_retried(monkeypatch):
    """A 5xx create-order response is ambiguous: the venue may have accepted
    the order before failing the response.  Replaying it can create a second
    live order because client_order_id duplicate protection only applies while
    the first order remains open.  The client must fail unknown and reconcile."""
    from types import SimpleNamespace

    import httpx

    client = _bare_transport_client()
    request = httpx.Request("POST", "https://example.test/trade-api/v2/portfolio/events/orders")
    responses = [
        httpx.Response(500, json={"error": "server error"}, request=request),
        httpx.Response(201, json={"order": {"order_id": "duplicate-risk"}}, request=request),
    ]
    http = SimpleNamespace(request=AsyncMock(side_effect=responses), is_closed=False)
    client._ensure_client = AsyncMock(return_value=http)
    monkeypatch.setattr(client, "_reset_http_client_after_loop_error", AsyncMock())

    result = await client._request_with_resilience(
        "POST",
        "/portfolio/events/orders",
        json_data={"ticker": "KXTEST"},
        operation_name="place_order",
        retry_write_on_server_error=False,
    )

    assert not result.success
    assert http.request.call_count == 1
    assert result.metadata.get("status_code") == 500


@pytest.mark.asyncio
async def test_write_transport_reset_is_not_blind_retried(monkeypatch):
    """A socket reset after a write may mean the request reached Kalshi.
    Transport recovery must not silently replay account-mutating requests."""
    from types import SimpleNamespace

    import httpx

    client = _bare_transport_client()
    request = httpx.Request("POST", "https://example.test/trade-api/v2/portfolio/events/orders")
    outcomes = [
        ConnectionResetError("WinError 10054 connection reset by peer"),
        httpx.Response(201, json={"order": {"order_id": "duplicate-risk"}}, request=request),
    ]
    http = SimpleNamespace(request=AsyncMock(side_effect=outcomes), is_closed=False)
    client._ensure_client = AsyncMock(return_value=http)
    monkeypatch.setattr(client, "_reset_http_client_after_loop_error", AsyncMock())

    result = await client._request_with_resilience(
        "POST",
        "/portfolio/events/orders",
        json_data={"ticker": "KXTEST"},
        operation_name="place_order",
    )

    assert not result.success
    assert http.request.call_count == 1


@pytest.mark.asyncio
async def test_read_server_error_still_retries():
    """The write-safety clamp must not weaken normal idempotent read recovery."""
    from types import SimpleNamespace

    import httpx

    client = _bare_transport_client()
    request = httpx.Request("GET", "https://example.test/trade-api/v2/markets")
    responses = [
        httpx.Response(500, json={"error": "server error"}, request=request),
        httpx.Response(200, json={"markets": []}, request=request),
    ]
    http = SimpleNamespace(request=AsyncMock(side_effect=responses), is_closed=False)
    client._ensure_client = AsyncMock(return_value=http)

    result = await client._request_with_resilience(
        "GET", "/markets", operation_name="list_markets"
    )

    assert result.success
    assert http.request.call_count == 2


@pytest.mark.asyncio
async def test_connect_timeout_exhaustion_is_definitely_pre_submit(monkeypatch):
    """Connect/pool acquisition timeouts occur before bytes are sent.  After
    retry exhaustion the create-order transport must preserve that certainty
    instead of wedging the attempt as SUBMISSION_UNKNOWN."""
    from types import SimpleNamespace

    import httpx

    import merid.event_venues.kalshi.client as client_module

    monkeypatch.setattr(client_module, "KALSHI_MAX_RETRIES", 0)
    client = _bare_transport_client()
    http = SimpleNamespace(
        request=AsyncMock(side_effect=httpx.ConnectTimeout("connect timed out")),
        is_closed=False,
    )
    client._ensure_client = AsyncMock(return_value=http)

    result = await client._request_with_resilience(
        "POST",
        "/portfolio/events/orders",
        json_data={"ticker": "KXTEST"},
        operation_name="place_order",
        retry_write_on_server_error=False,
    )

    assert not result.success
    assert result.metadata.get("submission_definitely_not_sent") is True


@pytest.mark.asyncio
async def test_write_timeout_is_not_definitely_pre_submit(monkeypatch):
    """A write timeout can happen after some or all request bytes reached the
    venue, so it must remain ambiguous."""
    from types import SimpleNamespace

    import httpx

    import merid.event_venues.kalshi.client as client_module

    monkeypatch.setattr(client_module, "KALSHI_MAX_RETRIES", 0)
    client = _bare_transport_client()
    http = SimpleNamespace(
        request=AsyncMock(side_effect=httpx.WriteTimeout("write timed out")),
        is_closed=False,
    )
    client._ensure_client = AsyncMock(return_value=http)

    result = await client._request_with_resilience(
        "POST",
        "/portfolio/events/orders",
        json_data={"ticker": "KXTEST"},
        operation_name="place_order",
        retry_write_on_server_error=False,
    )

    assert not result.success
    assert result.metadata.get("submission_definitely_not_sent") is not True


@pytest.mark.asyncio
async def test_pre_invocation_runtime_error_is_definitely_pre_submit(monkeypatch):
    """Local client construction/loop failures before httpx invocation never
    sent the order and must not consume the unknown-order reconciliation path."""
    import merid.event_venues.kalshi.client as client_module

    monkeypatch.setattr(client_module, "KALSHI_MAX_RETRIES", 0)
    client = _bare_transport_client()
    client._ensure_client = AsyncMock(side_effect=RuntimeError("Event loop is closed"))

    result = await client._request_with_resilience(
        "POST",
        "/portfolio/events/orders",
        json_data={"ticker": "KXTEST"},
        operation_name="place_order",
        retry_write_on_server_error=False,
    )

    assert not result.success
    assert result.metadata.get("submission_definitely_not_sent") is True


@pytest.mark.asyncio
async def test_runtime_error_during_write_invocation_remains_unknown(monkeypatch):
    """The same local RuntimeError is not proof of non-submission once httpx
    has been invoked; conservatively reconcile instead of retrying."""
    from types import SimpleNamespace

    import merid.event_venues.kalshi.client as client_module

    monkeypatch.setattr(client_module, "KALSHI_MAX_RETRIES", 0)
    client = _bare_transport_client()
    http = SimpleNamespace(
        request=AsyncMock(side_effect=RuntimeError("Event loop is closed")),
        is_closed=False,
    )
    client._ensure_client = AsyncMock(return_value=http)

    result = await client._request_with_resilience(
        "POST",
        "/portfolio/events/orders",
        json_data={"ticker": "KXTEST"},
        operation_name="place_order",
        retry_write_on_server_error=False,
    )

    assert not result.success
    assert result.metadata.get("ambiguous_write_transport") is True
    assert result.metadata.get("submission_definitely_not_sent") is not True


@pytest.mark.asyncio
async def test_open_circuit_is_definitely_pre_submit(monkeypatch):
    """A circuit-open refusal happens before any network invocation."""
    from merid.resilience.circuit_breaker import CircuitOpenError

    class _OpenCircuitBreaker:
        async def __aenter__(self):
            raise CircuitOpenError("kalshi-test", 30.0)

        async def __aexit__(self, exc_type, exc, tb):
            return False

    client = _bare_transport_client()
    client._circuit_breaker = _OpenCircuitBreaker()

    result = await client._request_with_resilience(
        "POST",
        "/portfolio/events/orders",
        json_data={"ticker": "KXTEST"},
        operation_name="place_order",
        retry_write_on_server_error=False,
    )

    assert not result.success
    assert result.metadata.get("circuit_open") is True
    assert result.metadata.get("submission_definitely_not_sent") is True


@pytest.mark.asyncio
async def test_client_order_lookup_scans_historical_archive_after_live_miss():
    """Terminal orders age out of /portfolio/orders.  A client-order lookup
    with ticker/time provenance must scan the bounded historical ticker window
    before reporting venue absence."""
    from types import SimpleNamespace

    client = _bare_transport_client()
    raw_order = {"order_id": "archived-order", "client_order_id": "coid-1"}
    client._to_placed_order = lambda raw: SimpleNamespace(
        order_id=raw["order_id"], raw_data=raw
    )
    paths = []

    async def fake_request(method, path, **kwargs):
        paths.append(path)
        if path == "/portfolio/orders":
            return OperationResult.ok({"orders": []})
        if path == "/historical/orders":
            return OperationResult.ok({"orders": [raw_order], "cursor": ""})
        raise AssertionError(path)

    client._request_with_resilience = fake_request
    result = await client.get_order_by_client_id_result(
        "coid-1", market_id="KXTEST", min_ts=1_700_000_000
    )

    assert result.success
    assert result.data.order_id == "archived-order"
    assert result.metadata["historical_lookup"] is True
    assert "/historical/orders" in paths


@pytest.mark.asyncio
async def test_client_order_lookup_historical_failure_is_not_absence_proof():
    """An incomplete/erroring archive scan cannot prove non-transmission.
    The lookup must remain unresolved rather than letting reconciliation
    terminalize a possibly live duplicate."""
    client = _bare_transport_client()

    async def fake_request(method, path, **kwargs):
        if path == "/portfolio/orders":
            return OperationResult.ok({"orders": []})
        if path == "/historical/orders":
            return OperationResult.fail(RuntimeError("archive unavailable"))
        raise AssertionError(path)

    client._request_with_resilience = fake_request
    result = await client.get_order_by_client_id_result(
        "coid-1", market_id="KXTEST", min_ts=1_700_000_000
    )

    assert not result.success
    assert "historical order lookup incomplete" in str(result.error)


@pytest.mark.asyncio
async def test_historical_orders_incomplete_pagination_fails_closed():
    """A repeated cursor means the scan is incomplete.  Partial archive rows
    are not evidence that an unmatched client_order_id is absent."""
    client = _bare_transport_client()

    async def fake_request(method, path, **kwargs):
        assert path == "/historical/orders"
        return OperationResult.ok({"orders": [], "cursor": "same-cursor"})

    client._request_with_resilience = fake_request
    result = await client.get_historical_orders_result(
        ticker="KXTEST", min_ts=1_700_000_000, max_pages=3
    )

    assert not result.success
    assert isinstance(result.error, Exception)
    assert "REPEATED_CURSOR" in str(result.error)


@pytest.mark.asyncio
async def test_client_order_lookup_follows_live_pagination_to_match():
    """client_order_id is not a documented GetOrders filter.  A match beyond
    the first page must still be found; otherwise unrelated newer orders can
    manufacture a false venue-absence proof."""
    from types import SimpleNamespace

    client = _bare_transport_client()
    raw_order = {"order_id": "live-order-page-2", "client_order_id": "coid-1"}
    client._to_placed_order = lambda raw: SimpleNamespace(
        order_id=raw["order_id"], raw_data=raw
    )
    calls = []

    async def fake_request(method, path, **kwargs):
        assert path == "/portfolio/orders"
        params = dict(kwargs.get("params") or {})
        calls.append(params)
        assert params["status"] == "resting"
        assert params["limit"] == 1000
        if "cursor" not in params:
            return OperationResult.ok({
                "orders": [{"order_id": "newer-unrelated", "client_order_id": "other"}],
                "cursor": "resting-page-2",
            })
        assert params["cursor"] == "resting-page-2"
        return OperationResult.ok({"orders": [raw_order], "cursor": ""})

    client._request_with_resilience = fake_request
    result = await client.get_order_by_client_id_result(
        "coid-1", market_id="KXTEST", min_ts=1_700_000_000
    )

    assert result.success
    assert result.data.order_id == "live-order-page-2"
    assert result.metadata["live_lookup"] is True
    assert result.metadata["live_order_status"] == "resting"
    assert len(calls) == 2
    assert calls[1]["cursor"] == "resting-page-2"


@pytest.mark.asyncio
async def test_client_order_lookup_live_repeated_cursor_fails_closed():
    """A malformed live cursor stream is not a successful absence proof."""
    client = _bare_transport_client()

    async def fake_request(method, path, **kwargs):
        assert path == "/portfolio/orders"
        return OperationResult.ok({"orders": [], "cursor": "same-live-cursor"})

    client._request_with_resilience = fake_request
    result = await client.get_order_by_client_id_result(
        "coid-1", market_id="KXTEST", min_ts=1_700_000_000
    )

    assert not result.success
    assert "REPEATED_CURSOR" in str(result.error)


@pytest.mark.asyncio
async def test_client_order_lookup_terminal_status_failure_is_unresolved():
    """The executed/canceled tiers are part of the absence proof.  If either
    cannot be read, absence remains ambiguous even when resting and the
    historical archive scan would return empty."""
    client = _bare_transport_client()
    paths = []

    async def fake_request(method, path, **kwargs):
        paths.append(path)
        params = dict(kwargs.get("params") or {})
        if path == "/portfolio/orders":
            if params.get("status") == "executed":
                return OperationResult.fail(RuntimeError("executed tier unavailable"))
            return OperationResult.ok({"orders": [], "cursor": ""})
        if path == "/historical/orders":
            return OperationResult.ok({"orders": [], "cursor": ""})
        raise AssertionError(path)

    client._request_with_resilience = fake_request
    result = await client.get_order_by_client_id_result(
        "coid-1", market_id="KXTEST", min_ts=1_700_000_000
    )

    assert not result.success
    assert "executed tier unavailable" in str(result.error)
    assert "/historical/orders" not in paths
