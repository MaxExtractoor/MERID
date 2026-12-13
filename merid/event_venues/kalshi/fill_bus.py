"""Canonical ``kalshi:order_filled`` emissions tied to ledger fills.

Prevents duplicate social/UI notifications when the same fill arrives via
HTTP poller and private WebSocket ``fill`` channel.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from decimal import Decimal
from typing import TYPE_CHECKING, Set

from utils.logger import get_logger

if TYPE_CHECKING:
    from merid.event_venues.kalshi.fills_ledger import KalshiFill

logger = get_logger("merid.event_venues.kalshi.fill_bus")

# Recent fill_ids already announced (dedupe HTTP + WS ingestion)
# BUG FIX: Changed from set to OrderedDict to track insertion order for proper LRU eviction
_recent_order_filled_ids: OrderedDict[str, float] = OrderedDict()
_MAX_DEDUPE: int = 2000


def _remember(fill_id: str) -> bool:
    """Return True if this is the first announcement for fill_id in-process."""
    if fill_id in _recent_order_filled_ids:
        return False
    _recent_order_filled_ids[fill_id] = time.time()
    if len(_recent_order_filled_ids) > _MAX_DEDUPE:
        # Evict oldest half by insertion order (OrderedDict maintains order)
        evict_count = len(_recent_order_filled_ids) // 2
        for _ in range(evict_count):
            _recent_order_filled_ids.popitem(last=False)
    return True


async def publish_order_filled_for_ledger_fill(fill: "KalshiFill") -> None:
    """Publish one bus event for a verified ledger fill (user-owned trade).

    Skips zero-size fills, incomplete price rows, and duplicate fill_ids.
    
    Task 1: Also notifies position_cache for hedge fill handling.
    """
    if not fill.fill_id or fill.count_fp <= 0:
        return
    if fill.is_incomplete():
        logger.debug(
            "fill_bus skip_incomplete fill_id=%s ticker=%s price_cents=%s",
            fill.fill_id,
            fill.market_ticker,
            fill.price_cents,
        )
        return
    if not _remember(fill.fill_id):
        return

    try:
        from core.event_bus import event_stream

        price_cents = fill.price_cents
        asset = fill.resolved_asset() or ""
        # 2026-08-12: Publish canonical position effect to the bus; raw exchange
        # fields remain available on the KalshiFill for audit.
        _can_side = fill.canonical_position_side or fill.side
        _can_action = fill.canonical_position_action or fill.action
        from merid.event_venues.kalshi.fills_ledger import (
            fee_dollars_to_cents,
            fee_dollars_to_cents_exact,
        )
        _exact_fee_cents = float(fee_dollars_to_cents_exact(fill.fee_cost))

        def _leg_cents(value):
            if value is None:
                return None
            cents = Decimal(str(value)) * Decimal("100")
            return int(cents) if cents == cents.to_integral_value() else float(cents)

        _yes_price_cents = _leg_cents(fill.yes_price_dollars)
        _no_price_cents = _leg_cents(fill.no_price_dollars)
        payload = {
            "fill_id": fill.fill_id,
            "venue_fill_id": fill.trade_id or fill.fill_id,
            "order_id": fill.order_id or "",
            "market_id": fill.market_ticker,
            "asset": asset,
            "side": _can_side,
            "action": (_can_action or "").lower(),
            # Exact fractional quantity is authoritative; int(count_fp) would
            # report a 0.75 fill as 0 contracts to every subscriber.
            "contracts": float(fill.count_fp),
            "count_fp": str(fill.count_fp),
            "quantity_cc": getattr(fill, "quantity_cc", None)
            if getattr(fill, "quantity_cc", None) is not None
            else int(Decimal(str(fill.count_fp)) * Decimal("100")),
            "price_cents": float(price_cents),
            "fee_cents": fee_dollars_to_cents(fill.fee_cost),
            "fee_cents_exact": _exact_fee_cents,
            "simulated": False,
            "agent": fill.agent_id or "",
            "timestamp": fill.created_time.isoformat() if fill.created_time else "",
            "source": "fills_ledger",
            "ingestion_source": fill.ingestion_source,
            "fill_source": fill.fill_source or "alpha",  # Task 1: Include fill_source
            "execution_outcome_side": fill.side,
            "execution_action": fill.action,
            "canonical_position_side": _can_side,
            "canonical_position_action": _can_action,
        }
        await event_stream.publish("kalshi:order_filled", payload)
        logger.debug(
            "fill_bus order_filled fill_id=%s order_id=%s ticker=%s asset=%s action=%s size=%s source=%s",
            fill.fill_id,
            fill.order_id,
            fill.market_ticker,
            asset,
            payload["action"],
            fill.count_fp,
            fill.fill_source or "alpha",
        )
        
        # Task 1: Notify position_cache for hedge fill tracking
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            cache = get_position_cache()
            # 2026-08-12/13: Notify cache with canonical position side/action and
            # explicit canonicalization state.  None or UNTRUSTED_* is fail-closed.
            await cache.on_fill(
                market_id=fill.market_ticker,
                contracts=float(fill.count_fp),
                quantity_cc=getattr(fill, 'quantity_cc', None),
                price_cents=float(price_cents),
                fee_cents=_exact_fee_cents,
                side=_can_side,
                client_order_id=fill.client_order_id,
                fill_id=fill.fill_id,  # Task 1: Pass fill_id for ledger lookup
                action=(_can_action or "").lower(),
                is_exit=getattr(fill, 'is_exit', None),
                canonicalization_state=getattr(fill, 'canonicalization_state', None),
                yes_price_cents=_yes_price_cents,
                no_price_cents=_no_price_cents,
                proceeds_dollars=getattr(fill, 'proceeds_dollars', None),
            )
            if fill.fill_source == "hedge":
                logger.debug("fill_bus notified position_cache of hedge fill %s", fill.fill_id)
        except Exception as e:
            logger.debug(f"fill_bus position_cache notification error: {e}")
        
        # BUG-016: record per-cell fill metric (asset × timeframe)
        try:
            from merid.metrics.cell_metrics import record_fill as _cm_fill
            # Infer timeframe from ticker suffix (e.g. "BTC-1H-..." → "1h", "BTC-15M-..." → "15m")
            _ticker_upper = (fill.market_ticker or "").upper()
            _tf = "unknown"
            for _candidate in ("1H", "15M", "1D", "4H", "30M", "5M"):
                if _candidate in _ticker_upper:
                    _tf = _candidate.lower()
                    break
            _fill_cents = int(
                Decimal(str(fill.price_cents)) * Decimal(str(fill.count_fp))
            )
            _cm_fill(asset or "unknown", _tf, _fill_cents, 0)
        except Exception as e:
            logger.debug(f"fill_bus cell_metrics error: {e}")
    except Exception as exc:
        logger.warning("fill_bus publish failed: %s", exc)
