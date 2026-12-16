"""Adapter: wrap the production ``KalshiVenueClient`` in the ``KalshiExecutionPort``.

This keeps the HTTP-specific normalization (Kalshi V1/V2 wire formats, cursor
pagination, PlacedOrder/VenueOrder conversions) in one place so the simulator
and tests don't have to reimplement it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from merid.event_venues.base import EventMarket, PlacedOrder, VenueOrder, VenuePosition
from merid.event_venues.kalshi.binary_price_space import v2_to_legacy
from merid.event_venues.kalshi.price_grid import quantize_cents_noise
from utils.logger import get_logger
from merid.event_venues.kalshi.client import get_kalshi_client, KalshiVenueClient
from merid.event_venues.kalshi.port import (
    BalanceResult,
    CancelResult,
    CreateOrderRequest,
    CreateOrderResponse,
    Fill,
    FillsResponse,
    HistoricalFillsResponse,
    HistoricalOrdersResponse,
    HistoricalPositionsResponse,
    KalshiExecutionPort,
    MarketResult,
    Order,
    OrderbookLevel,
    OrderbookResult,
    OrderGroup,
    OrderGroupsResult,
    Position,
    PositionsResponse,
)


logger = get_logger("merid.event_venues.kalshi.venue_client_port")


def _decimal_cents_from_dollars(value: Any) -> Optional[float]:
    """Convert dollar-denominated venue prices to exact decimal cents."""
    if value in (None, ""):
        return None
    try:
        cents = quantize_cents_noise(Decimal(str(value)) * Decimal("100"))
    except Exception:
        return None
    return float(cents) if cents is not None else None


def _decimal_cents_from_cents(value: Any) -> Optional[float]:
    """Normalize a cent-denominated venue price without integer truncation."""
    cents = quantize_cents_noise(value)
    return float(cents) if cents is not None else None


def _failed_create_order_response(result: Any) -> CreateOrderResponse:
    metadata = result.metadata or {}
    status_code = metadata.get("status_code")
    if result.success:
        certainty = "unknown"  # An empty success response is not a pre-send refusal.
    elif not metadata.get("submission_may_have_been_sent"):
        certainty = "pre_submit"
    elif (
        isinstance(status_code, int)
        and 400 <= status_code < 500
        and status_code not in (408, 409, 425, 429)
        and not result.retries
    ):
        certainty = "rejected"
    else:
        certainty = "unknown"
    return CreateOrderResponse(
        success=False, error=str(result.error),
        status_code=status_code, submission_certainty=certainty,
    )


class KalshiVenueClientExecutionPort:
    """Production port implementation backed by ``KalshiVenueClient``."""

    def __init__(self, client: Optional[KalshiVenueClient] = None) -> None:
        self._client = client or get_kalshi_client()

    async def connect(self) -> None:
        await self._client.connect()

    async def close(self) -> None:
        await self._client.close()

    # ------------------------------------------------------------------
    # Order lifecycle
    # ------------------------------------------------------------------

    async def create_order(self, request: CreateOrderRequest) -> CreateOrderResponse:
        firewall_approval_id = request.metadata.get("firewall_decision_id")

        # Enforce ExecutionRiskFirewall approval token for reduce-only / exit orders.
        is_exit = (
            bool(request.reduce_only)
            or request.metadata.get("entry_or_exit") in ("exit", "close")
            or bool(firewall_approval_id)
        )
        order = VenueOrder(
            market_id=request.ticker,
            side=request.side,
            size=request.size,
            price=Decimal(str(request.price_cents)) / Decimal(100) if request.price_cents is not None else None,
            order_type=request.order_type,
            outcome_id=request.outcome,
            client_order_id=request.client_order_id,
            time_in_force=request.time_in_force,
            expiration_ts=request.expiration_ts,
            post_only=request.post_only,
            idempotency_key=request.idempotency_key,
            reduce_only=request.reduce_only,
            source=request.source,
            take_profit_price_cents=request.take_profit_price_cents,
            stop_loss_price_cents=request.stop_loss_price_cents,
            firewall_approval_id=firewall_approval_id,
            exchange_index=request.exchange_index,
            self_trade_prevention_type=request.self_trade_prevention_type,
            max_execution_cost_cents=request.max_execution_cost_cents,
            cancel_order_on_pause=request.cancel_order_on_pause,
            decision_lane=request.metadata.get("decision_lane"),
        )
        # Correlation ids for transport-boundary wire snapshots — the client
        # reads getattr(order, "intent_id"/"order_attempt_id"); stamping here
        # links the persisted wire record back to the order attempt ledger.
        try:
            order.intent_id = request.metadata.get("intent_id")
            order.order_attempt_id = request.metadata.get("order_attempt_id")
        except Exception:
            pass

        if is_exit:
            from merid.event_venues.kalshi.execution_risk_firewall import ExecutionRiskFirewall

            firewall = ExecutionRiskFirewall.get_instance()
            if firewall.is_enforced():
                decision = firewall.get_decision(request.client_order_id) if request.client_order_id else None
                if not decision or decision.decision_id != firewall_approval_id:
                    logger.critical(
                        "[PORT-FIREWALL-REJECT] client_order_id=%s missing/invalid approval token",
                        request.client_order_id,
                    )
                    return CreateOrderResponse(
                        success=False,
                        error="firewall:missing_or_invalid_approval_token",
                        submission_certainty="pre_submit",
                    )
                # The approval covers THIS order — a mutated protected field
                # is rejected here as well as at the client boundary.
                _mm = firewall.approval_mismatches(order, decision)
                if _mm:
                    logger.critical(
                        "[PORT-FIREWALL-REJECT] client_order_id=%s approval-binding mismatch: %s",
                        request.client_order_id, ";".join(_mm),
                    )
                    return CreateOrderResponse(
                        success=False,
                        error=f"firewall:approval_binding_mismatch:{';'.join(_mm)}",
                        submission_certainty="pre_submit",
                    )

        result = await self._client.place_order_result(
            order,
            order_group_id=request.order_group_id,
            self_trade_prevention_type=request.self_trade_prevention_type,
            exchange_index=request.exchange_index,
        )

        if not result.success or result.data is None:
            response = _failed_create_order_response(result)
            try:
                from merid.monitoring.trade_attribution_fact_table import get_trade_attribution_table
                table = get_trade_attribution_table()
                if table is not None:
                    table.record_order(request, response, None)
            except Exception as e:
                logger.warning("[VENUE-CLIENT-PORT] trade attribution record_order failed: %s", e)

            # Event-driven bankroll reconciliation after order rejection.
            try:
                from merid.monitoring.bankroll_reconciler import get_bankroll_reconciler
                reconciler = get_bankroll_reconciler()
                if reconciler is not None:
                    reconciler.record_order(
                        client_order_id=request.client_order_id,
                        ticker=request.ticker,
                        side=request.outcome,
                        action=request.side,
                        quantity_cc=int(request.size * 100) if request.size is not None else None,
                        price_cents=request.price_cents,
                        status=(
                            "submission_unknown"
                            if response.submission_certainty == "unknown"
                            else "rejected"
                        ),
                        error=str(response.error),
                    )
            except Exception as e:
                logger.warning("[VENUE-CLIENT-PORT] bankroll reconciler record_order failed: %s", e)

            return response

        placed: PlacedOrder = result.data
        response = _placed_order_to_response(placed, request.client_order_id)
        try:
            from merid.monitoring.trade_attribution_fact_table import get_trade_attribution_table
            table = get_trade_attribution_table()
            if table is not None:
                table.record_order(request, response, placed)
        except Exception as e:
            logger.warning("[VENUE-CLIENT-PORT] trade attribution record_order failed: %s", e)

        # Event-driven bankroll reconciliation after order placement.
        try:
            from merid.monitoring.bankroll_reconciler import get_bankroll_reconciler
            reconciler = get_bankroll_reconciler()
            if reconciler is not None:
                reconciler.record_order(
                    client_order_id=request.client_order_id,
                    order_id=placed.order_id,
                    ticker=request.ticker,
                    side=request.outcome,
                    action=request.side,
                    quantity_cc=int(request.size * 100) if request.size is not None else None,
                    price_cents=request.price_cents,
                    status=placed.status,
                )
        except Exception as e:
            logger.warning("[VENUE-CLIENT-PORT] bankroll reconciler record_order failed: %s", e)

        return response

    async def get_order(
        self,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
        market_id: Optional[str] = None,
        min_ts: Optional[int] = None,
    ) -> Optional[Order]:
        if client_order_id:
            result = await self._client.get_order_by_client_id_result(
                client_order_id, market_id=market_id, min_ts=min_ts
            )
        elif order_id:
            result = await self._client.get_order_result(order_id, market_id)
        else:
            return None

        if not result.success or result.data is None:
            return None
        return _placed_order_to_order(result.data)

    async def cancel_order(self, order_id: str) -> CancelResult:
        result = await self._client.cancel_order_result(order_id)
        if result.success and result.data:
            return CancelResult(success=True, order_id=order_id, new_status="canceled")
        return CancelResult(success=False, order_id=order_id, error=str(result.error))

    async def get_open_orders(self, ticker: Optional[str] = None) -> List[Order]:
        result = await self._client.get_open_orders_result(ticker)
        if not result.success:
            raise RuntimeError(f"Kalshi open orders lookup failed: {result.error}")
        if result.data is None:
            raise RuntimeError("Kalshi open orders lookup returned no result")
        return [_placed_order_to_order(o) for o in result.data]

    # ------------------------------------------------------------------
    # Positions / fills
    # ------------------------------------------------------------------

    async def get_positions(self) -> PositionsResponse:
        result = await self._client.get_positions_result()
        if not result.success:
            raise RuntimeError(f"Kalshi positions lookup failed: {result.error}")
        if result.data is None:
            raise RuntimeError("Kalshi positions lookup returned no result")
        return PositionsResponse(
            positions=[_venue_position_to_position(p) for p in result.data],
            cursor=result.metadata.get("cursor"),
        )

    async def get_historical_positions(self, cursor: Optional[str] = None) -> HistoricalPositionsResponse:
        # Kalshi does not expose a separate "historical positions" REST endpoint,
        # but the V2 position stream and settled events include closed positions.
        # For now, delegate to get_positions and rely on downstream filtering.
        result = await self._client.get_positions_with_filters(
            filters={"nonzero": None}, limit=200  # type: ignore[arg-type]
        )
        if not result.success or result.data is None:
            return HistoricalPositionsResponse(positions=[], cursor=None)

        positions: List[VenuePosition] = []
        for _, pos_data in result.data.items():
            if isinstance(pos_data, list):
                positions.extend([_venue_position_to_position(p) for p in pos_data if isinstance(p, VenuePosition)])
        return HistoricalPositionsResponse(
            positions=positions,
            cursor=result.metadata.get("cursor"),
        )

    async def get_fills(
        self,
        cursor: Optional[str] = None,
        since_ts: Optional[int] = None,
        limit: int = 200,
        market_id: Optional[str] = None,
        order_id: Optional[str] = None,
    ) -> FillsResponse:
        result = await self._client.get_fills(
            limit=limit, since_ts=since_ts, ticker=market_id, order_id=order_id
        )
        if not result.success:
            raise RuntimeError(f"Kalshi fills lookup failed: {result.error}")
        if result.data is None:
            raise RuntimeError("Kalshi fills lookup returned no result")
        raw_fills = _aggregate_v2_fills(result.data)
        return FillsResponse(
            fills=[_venue_trade_to_fill(t) for t in raw_fills],
            cursor=result.metadata.get("cursor"),
        )

    async def get_historical_fills(
        self,
        cursor: Optional[str] = None,
        since_ts: Optional[int] = None,
        limit: int = 200,
        market_id: Optional[str] = None,
        order_id: Optional[str] = None,
    ) -> HistoricalFillsResponse:
        result = await self._client.get_historical_fills_result(
            ticker=market_id,
            order_id=order_id,
            min_ts=since_ts,
            limit=limit,
        )
        if not result.success:
            raise RuntimeError(f"Kalshi historical fills lookup failed: {result.error}")
        if result.data is None:
            raise RuntimeError("Kalshi historical fills lookup returned no result")
        raw_fills = _aggregate_v2_fills(result.data)
        return HistoricalFillsResponse(
            fills=[_venue_trade_to_fill(t) for t in raw_fills],
            cursor=result.metadata.get("cursor"),
        )

    async def get_historical_orders(
        self,
        cursor: Optional[str] = None,
        since_ts: Optional[int] = None,
        until_ts: Optional[int] = None,
        limit: int = 200,
        market_id: Optional[str] = None,
    ) -> HistoricalOrdersResponse:
        result = await self._client.get_historical_orders_result(
            ticker=market_id,
            min_ts=since_ts,
            max_ts=until_ts,
            limit=limit,
        )
        if not result.success:
            raise RuntimeError(f"Kalshi historical orders lookup failed: {result.error}")
        if result.data is None:
            raise RuntimeError("Kalshi historical orders lookup returned no result")
        orders: List[Order] = []
        for raw in result.data:
            placed = self._client._to_placed_order(raw)
            if placed is not None:
                orders.append(_placed_order_to_order(placed))
        return HistoricalOrdersResponse(
            orders=orders,
            cursor=result.metadata.get("cursor"),
        )

    # ------------------------------------------------------------------
    # Market
    # ------------------------------------------------------------------

    async def get_market(self, ticker: str) -> MarketResult:
        result = await self._client.get_market_result(ticker)
        if not result.success:
            return MarketResult(success=False, error=str(result.error))
        return MarketResult(success=True, market=result.data)

    # ------------------------------------------------------------------
    # Account and market-data reads
    # ------------------------------------------------------------------

    @property
    def is_circuit_open(self) -> bool:
        return getattr(self._client, "is_circuit_open", False)

    async def get_balance(self) -> BalanceResult:
        result = await self._client.get_balance_result()
        if not result.success or result.data is None:
            return BalanceResult(success=False, error=str(result.error))
        return BalanceResult(
            success=True,
            available_usd=result.data.get("USD"),
            locked_usd=result.data.get("locked"),
            raw=result.data,
        )

    async def get_order_groups(self, limit: int = 200) -> OrderGroupsResult:
        result = await self._client.get_order_groups(limit=limit)
        if not result.success or result.data is None:
            return OrderGroupsResult(success=False, error=str(result.error))
        groups = []
        for raw_group in result.data:
            group_id = raw_group.get("id", raw_group.get("order_group_id", ""))
            orders = [
                _dict_to_order(order)
                for order in raw_group.get("orders", [])
            ]
            groups.append(OrderGroup(group_id=group_id, orders=orders, raw=raw_group))
        return OrderGroupsResult(
            success=True,
            groups=groups,
            raw=result.data,
            latency_ms=result.latency_ms or 0.0,
        )

    async def get_orderbook(self, ticker: str) -> OrderbookResult:
        result = await self._client.get_orderbook_result(ticker)
        if not result.success or result.data is None:
            return OrderbookResult(success=False, error=str(result.error))
        ob = result.data
        yes_levels = [
            OrderbookLevel(price_cents=_decimal_cents_from_dollars(price) or 0.0, size=size, side="yes")
            for price, size in ob.bids
        ]
        no_levels = [
            OrderbookLevel(price_cents=_decimal_cents_from_dollars(price) or 0.0, size=size, side="no")
            for price, size in ob.asks
        ]
        _ob_raw = getattr(ob, "raw_data", None)
        return OrderbookResult(
            success=True,
            yes_levels=yes_levels,
            no_levels=no_levels,
            timestamp=ob.timestamp.timestamp() if ob.timestamp else None,
            raw={"venue_orderbook": _ob_raw} if _ob_raw else {},
        )


# ------------------------------------------------------------------
# Conversions
# ------------------------------------------------------------------

def _placed_order_to_response(placed: PlacedOrder, client_order_id: Optional[str]) -> CreateOrderResponse:
    if placed.price is not None:
        # Round to the nearest cent; Kalshi V2 prices can arrive as decimals
        # like 0.0670 (6.7c) and truncation would understate fills.
        price_cents_int = _decimal_cents_from_dollars(placed.price)
    else:
        price_cents_int = None

    # The average fill price reported by Kalshi V2 is in YES space.  Preserve
    # it separately from the user-side price/leg so downstream slippage, PnL
    # and fee math stay in the correct outcome space.
    yes_space_price_dollars = None
    if placed.raw_data:
        yes_space_raw = placed.raw_data.get("merid_yes_space_price_dollars")
        if yes_space_raw:
            try:
                yes_space_price_dollars = Decimal(str(yes_space_raw))
            except Exception:
                yes_space_price_dollars = None
    if yes_space_price_dollars is None and placed.price is not None:
        if placed.outcome_id == "yes":
            yes_space_price_dollars = placed.price
        elif placed.outcome_id == "no":
            yes_space_price_dollars = Decimal("1") - placed.price

    if yes_space_price_dollars is not None:
        average_price_cents = _decimal_cents_from_dollars(yes_space_price_dollars)
    else:
        average_price_cents = None

    return CreateOrderResponse(
        success=True,
        order_id=placed.order_id,
        client_order_id=client_order_id or placed.raw_data.get("client_order_id"),
        status=_normalize_status(placed.status),
        filled_size=placed.filled_size,
        remaining_size=placed.remaining_size,
        price_cents=price_cents_int,
        average_price_cents=average_price_cents,
        raw_data=placed.raw_data or {},
    )


def _dict_to_order(raw: Dict[str, Any]) -> Order:
    """Convert a raw order dict (from order groups) into the normalized ``Order``."""
    price = raw.get("price", raw.get("yes_price", raw.get("no_price")))
    price_cents = _decimal_cents_from_dollars(price)
    return Order(
        order_id=raw.get("order_id", "") or raw.get("id", ""),
        client_order_id=raw.get("client_order_id"),
        ticker=raw.get("market_id", "") or raw.get("ticker", ""),
        side=raw.get("side", "buy"),
        outcome=raw.get("outcome_id", ""),
        size=Decimal(str(raw.get("count", 0))),
        filled_size=Decimal(str(raw.get("filled_count", 0))),
        remaining_size=Decimal(str(raw.get("remaining_count", 0))),
        price_cents=price_cents,
        status=_normalize_status(raw.get("status", "pending")),
        time_in_force=raw.get("time_in_force", "GTC"),
        created_at=None,
        order_group_id=raw.get("order_group_id"),
        raw_data=raw,
    )


def _placed_order_to_order(placed: PlacedOrder) -> Order:
    # PlacedOrder.side is the user action (buy/sell); PlacedOrder.outcome_id is
    # the user held outcome (yes/no); PlacedOrder.price is the user-side price.
    # Fall back to raw_data only for legacy responses that did not set the
    # canonical fields.
    side = placed.side if placed.side in ("buy", "sell") else (
        placed.raw_data.get("side", "buy") if placed.raw_data else "buy"
    )
    outcome = placed.outcome_id or (
        placed.raw_data.get("outcome_id", "yes") if placed.raw_data else "yes"
    )
    return Order(
        order_id=placed.order_id,
        client_order_id=placed.raw_data.get("client_order_id") if placed.raw_data else None,
        ticker=placed.market_id,
        side=side,
        outcome=outcome,
        size=placed.size,
        filled_size=placed.filled_size,
        remaining_size=(
            placed.remaining_size
            if placed.remaining_size is not None
            else max(Decimal("0"), placed.size - placed.filled_size)
        ),
        price_cents=_decimal_cents_from_dollars(placed.price),
        status=_normalize_status(placed.status),
        time_in_force=placed.raw_data.get("time_in_force", "GTC") if placed.raw_data else "GTC",
        created_at=placed.created_at,
        order_group_id=placed.raw_data.get("order_group_id") if placed.raw_data else None,
        raw_data=placed.raw_data or {},
    )


def _venue_position_to_position(pos: VenuePosition) -> Position:
    # Preserve the source side exactly; fail-closed normalization happens at the
    # port -> ledger adapter, not here, so missing/empty outcomes remain detectable.
    _exchange_index = pos.exchange_index
    if _exchange_index is None and pos.raw_data:
        try:
            _exchange_index = int(pos.raw_data.get("exchange_index"))
        except Exception:
            _exchange_index = None
    return Position(
        ticker=pos.market_id,
        outcome=pos.outcome_id or "",
        size=pos.size,
        average_entry_price_cents=_decimal_cents_from_dollars(pos.average_entry_price) or 0.0,
        realized_pnl_usd=pos.realized_pnl,
        unrealized_pnl_usd=pos.unrealized_pnl,
        raw_data={"venue_position": pos.raw_data} if pos.raw_data else {},
        exchange_index=_exchange_index,
    )


def _aggregate_v2_fills(raw_fills: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Aggregate V2 fill records that are split pieces of the same execution.

    Kalshi's ``/portfolio/fills`` can split a single contract execution into
    multiple records (e.g. 0.01 + 0.99) sharing the same ``fill_id``/``trade_id``.
    Grouping by the immutable ``fill_id`` first keeps the ledger position count
    exact while preserving one record per unique fill.  When ``fill_id`` is absent,
    fall back to the execution identity (order, timestamp, price, side).
    """
    groups: Dict[tuple, Dict[str, Any]] = {}
    for raw in raw_fills:
        fill_id = raw.get("fill_id") or raw.get("trade_id") or raw.get("id") or ""
        order_id = raw.get("order_id") or ""
        created = raw.get("created_time") or raw.get("created_at") or ""
        ts = raw.get("ts")
        ticker = raw.get("market_ticker") or raw.get("ticker") or ""
        yes_price = raw.get("yes_price_dollars")
        no_price = raw.get("no_price_dollars")
        action = raw.get("action") or raw.get("taker_action") or ""
        book_side = raw.get("book_side") or ""
        outcome_side = raw.get("outcome_side") or raw.get("side") or ""

        # Group by the immutable fill_id when present.  If an order fills at
        # different times or prices, it remains a separate fill.
        if fill_id:
            key = ("fill_id", fill_id)
        else:
            key = (
                order_id,
                str(created),
                str(ts),
                ticker,
                str(yes_price),
                str(no_price),
                str(action),
                str(book_side),
                str(outcome_side),
            )

        existing = groups.get(key)
        if existing is None:
            groups[key] = dict(raw)
            continue

        # Sum quantity and fee.
        try:
            existing_count = Decimal(str(existing.get("count_fp", "0")))
        except Exception:
            existing_count = Decimal("0")
        try:
            raw_count = Decimal(str(raw.get("count_fp", "0")))
        except Exception:
            raw_count = Decimal("0")
        total_count = existing_count + raw_count
        # Preserve two-decimal fixed-point form.
        existing["count_fp"] = f"{total_count:.2f}"

        try:
            existing_fee = Decimal(str(existing.get("fee_cost", "0")))
        except Exception:
            existing_fee = Decimal("0")
        try:
            raw_fee = Decimal(str(raw.get("fee_cost", "0")))
        except Exception:
            raw_fee = Decimal("0")
        total_fee = existing_fee + raw_fee
        existing["fee_cost"] = str(total_fee)

    return list(groups.values())


def _venue_trade_to_fill(trade: Any) -> Fill:
    from merid.event_venues.base import VenueTrade
    if isinstance(trade, VenueTrade):
        # VenueTrade carries the market price in dollars and the outcome side,
        # but not the user's action.  Best-effort: price in the known side.
        side = (trade.side or "").lower()
        if side in ("buy", "sell"):
            # Action known, outcome unknown — leave outcome empty rather than
            # assume YES (a buy/sell VenueTrade could be either leg).
            action, outcome = side, ""
        elif side in ("yes", "no"):
            action, outcome = "buy", side
        else:
            # Fail closed: leave direction empty rather than fabricate
            # buy/yes — a missing VenueTrade side must not invent a position.
            action, outcome = "", ""
        price_cents = (
            _decimal_cents_from_dollars(trade.price)
            if trade.price is not None else 0.0
        )
        return Fill(
            fill_id=trade.trade_id,
            trade_id=trade.trade_id,
            order_id=trade.order_id,
            client_order_id=None,
            ticker=trade.market_id,
            side=action,
            outcome=outcome,
            size=trade.size or Decimal("0"),
            price_cents=price_cents,
            fee_usd=trade.fee,
            timestamp=trade.timestamp,
            raw_data={},
        )

    # Kalshi V2 /portfolio/fills uses a single YES-space book.
    # Required fields for canonical conversion: action, book_side, outcome_side,
    # yes_price_dollars (or no_price_dollars), count_fp, created_time/ts.
    ticker = (
        trade.get("market_ticker")
        or trade.get("ticker")
        or trade.get("market_id")
        or trade.get("event_ticker")
        or ""
    )
    action = (trade.get("action") or trade.get("taker_action") or "").lower()
    book_side = (trade.get("book_side") or "").lower()
    outcome_side = (trade.get("outcome_side") or trade.get("side") or "").lower()

    def _yes_space_cents() -> float:
        yes_price = trade.get("yes_price_dollars")
        no_price = trade.get("no_price_dollars")
        price = trade.get("price")
        if yes_price not in (None, ""):
            return _decimal_cents_from_dollars(yes_price) or 0.0
        if no_price not in (None, ""):
            no_cents = _decimal_cents_from_dollars(no_price)
            if no_cents is not None:
                comp = quantize_cents_noise(Decimal("100") - Decimal(str(no_cents)))
                return float(comp) if comp is not None else 0.0
        if price not in (None, ""):
            p = float(price)
            if p < 1.0:
                return _decimal_cents_from_dollars(p) or 0.0
            return _decimal_cents_from_cents(p) or 0.0
        return 0.0

    price_cents = 0
    try:
        if (
            action in ("buy", "sell")
            and book_side in ("bid", "ask")
            and outcome_side in ("yes", "no")
        ):
            canonical_action, canonical_outcome, price_cents = v2_to_legacy(
                book_side, _yes_space_cents(), outcome_side, action
            )
            action = canonical_action
            outcome = canonical_outcome
        elif outcome_side in ("yes", "no") and (
            not book_side
            or (
                book_side in ("bid", "ask")
                and (book_side == "bid") == (outcome_side == "yes")
            )
        ):
            # Deprecated ``action`` absent (Kalshi may drop action/side any time
            # after 2026-05-28): ``outcome_side`` alone gives the signed
            # exposure direction, so synthesize the canonical delta form
            # (buy, outcome_side) which always reproduces the exact delta.
            action = "buy"
            outcome = outcome_side
            _ysc = _yes_space_cents()
            if outcome_side == "yes":
                price_cents = _ysc
            else:
                _comp = quantize_cents_noise(Decimal("100") - Decimal(str(_ysc))) if _ysc else None
                price_cents = float(_comp) if _comp is not None else 0.0
        else:
            raise ValueError("missing V2 fill fields")
    except Exception:
        # Fallback for V1 / legacy dicts that expose the user's action/outcome directly.
        outcome = (
            trade.get("outcome_id") or trade.get("outcome") or trade.get("side") or ""
        ).lower()
        if outcome in ("buy", "sell") and not action:
            # The outcome field carried an action, not a leg — keep the
            # outcome empty rather than assume YES.
            action, outcome = outcome, ""
        # Fail closed: leave missing direction empty rather than fabricate
        # yes/buy — the raw execution record must not invent a position side.
        if outcome not in ("yes", "no"):
            outcome = ""
        if action not in ("buy", "sell"):
            action = ""
        legacy_price = trade.get("price", 0)
        if legacy_price not in (None, ""):
            p = float(legacy_price)
            if p < 1.0:
                price_cents = _decimal_cents_from_dollars(p) or 0.0
            else:
                price_cents = _decimal_cents_from_cents(p) or 0.0

    # Size: V2 uses count_fp; legacy used count/size.
    size = Decimal("0")
    for key in ("count_fp", "count", "size", "filled_count", "quantity"):
        val = trade.get(key)
        if val is not None and val != "":
            try:
                size = Decimal(str(val))
                break
            except Exception:
                continue

    # Fee: V2 uses fee_cost (dollars); legacy used fee (cents or dollars).
    fee_usd = None
    if trade.get("fee_cost") not in (None, ""):
        fee_usd = Decimal(str(trade["fee_cost"]))
    elif trade.get("fee") not in (None, ""):
        try:
            f = Decimal(str(trade["fee"]))
            fee_usd = f / Decimal("100") if f > Decimal("1") else f
        except Exception:
            fee_usd = None

    # Timestamp: prefer ISO created_time, then Unix ts (seconds).
    ts = trade.get("created_time") or trade.get("created_at")
    timestamp = None
    if ts:
        try:
            if isinstance(ts, str):
                timestamp = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            elif isinstance(ts, (int, float)):
                timestamp = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        except Exception:
            timestamp = None
    if timestamp is None and trade.get("ts") not in (None, ""):
        try:
            timestamp = datetime.fromtimestamp(float(trade["ts"]), tz=timezone.utc)
        except Exception:
            timestamp = None

    return Fill(
        fill_id=trade.get("fill_id") or trade.get("trade_id") or trade.get("id") or "",
        trade_id=trade.get("trade_id", ""),
        order_id=trade.get("order_id", ""),
        client_order_id=trade.get("client_order_id"),
        ticker=ticker,
        side=action,
        outcome=outcome,
        size=size,
        price_cents=price_cents,
        fee_usd=fee_usd,
        timestamp=timestamp,
        raw_data=trade,
    )


def _normalize_status(status: str) -> str:
    s = (status or "pending").lower()
    if s in ("pending", "open", "live", "resting"):
        return "resting"
    if s in ("partially_filled", "partial"):
        return "partially_filled"
    if s == "unfilled":
        return "unfilled"
    if s in ("cancelled", "canceled"):
        return "canceled"
    if s == "rejected":
        return "rejected"
    if s == "expired":
        return "expired"
    if s == "filled":
        return "filled"
    return s
