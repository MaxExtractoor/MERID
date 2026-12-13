"""Kalshi Order Group Manager - Full lifecycle management with WS tracking.

Combines REST operations with WebSocket real-time updates for complete
order group state management.
"""

import asyncio
import json
import sys
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from merid.event_venues.kalshi.client import KalshiVenueClient
from merid.event_venues.kalshi.ws import KalshiWebSocket
from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.order_group_manager")


def _canonical_contract_count(value: Any) -> float:
    """Return a centi-contract-safe float without binary arithmetic dust.

    Kalshi fractional contract quantities are centi-contracts.  Local order-group
    accounting repeatedly moves the same quantity between reservation and rolling
    matched buckets; unrounded binary float arithmetic can leave ~1e-17 positive
    residue in ``used_contracts`` forever.  Eight decimal places is far below the
    venue's 0.01-contract quantum while preserving exact centi-contract values.
    """
    try:
        return round(float(value or 0.0), 8)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class OrderGroupState:
    """Order group state from WebSocket or REST update.

    Tracks limit usage and group lifecycle status.
    """
    order_group_id: str
    status: str = "active"
    contracts_limit: float = 0.0
    matched_contracts: float = 0.0
    used_contracts: float = 0.0
    subaccount: int = 0
    exchange_index: Optional[int] = None
    rolling_window_seconds: float = 15.0
    _matched_events: Deque[Tuple[float, float]] = field(default_factory=deque, repr=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "OrderGroupState":
        """Create OrderGroupState from a current Kalshi REST/WS payload.

        Kalshi's current REST schema exposes ``contracts_limit_fp`` and
        ``is_auto_cancel_enabled``; it does not expose rolling usage.  Older
        local fixtures used integer ``contracts_limit``/``status`` fields, so
        both shapes are accepted.  Usage remains locally tracked because the
        venue is authoritative but does not publish the rolling counter.
        """
        def _float_or_none(value: Any) -> Optional[float]:
            try:
                if value is None or value == "":
                    return None
                return float(value)
            except (TypeError, ValueError):
                return None

        contracts_limit = _float_or_none(data.get("contracts_limit_fp"))
        if contracts_limit is None:
            contracts_limit = _float_or_none(data.get("contracts_limit")) or 0.0

        if "status" in data:
            status = str(data.get("status") or "unknown")
        elif data.get("is_auto_cancel_enabled") is True:
            # The misleadingly named REST field is true when the group is
            # triggered/auto-canceled, not when it is merely configured.
            status = "triggered"
        elif data.get("is_auto_cancel_enabled") is False:
            status = "active"
        else:
            status = "unknown"

        exchange_index = data.get("exchange_index")
        try:
            exchange_index = int(exchange_index) if exchange_index is not None else None
        except (TypeError, ValueError):
            exchange_index = None

        return cls(
            order_group_id=data.get("order_group_id") or data.get("id", ""),
            status=status,
            contracts_limit=contracts_limit,
            matched_contracts=float(data.get("matched_contracts", 0) or 0),
            used_contracts=float(data.get("used_contracts", 0) or 0),
            subaccount=int(data.get("subaccount", 0) or 0),
            exchange_index=exchange_index,
            # exchange_index 4 uses a 3s window in both prod and demo; other
            # production groups use 15s.  Default to the production window.
            rolling_window_seconds=3.0 if exchange_index == 4 else 15.0,
        )

    def _prune_matched_events(self, now: Optional[float] = None) -> None:
        """Drop matched contracts outside the rolling server window."""
        now = time.time() if now is None else now
        cutoff = now - float(self.rolling_window_seconds or 15.0)
        while self._matched_events and self._matched_events[0][0] < cutoff:
            self._matched_events.popleft()
        self.matched_contracts = _canonical_contract_count(sum(qty for _, qty in self._matched_events))

    def _seed_matched_if_untracked(self) -> None:
        """Represent legacy/injected matched state as current rolling usage.

        Current Kalshi REST does not expose usage, so this matters mainly for
        tests and legacy payloads.  Treat unknown-age input as current usage:
        it is conservative for at most one rolling window and never understates
        the server-side trigger risk.
        """
        if self.matched_contracts > 0 and not self._matched_events:
            self._matched_events.append((time.time(), float(self.matched_contracts)))

    def can_add_contracts(self, new_contracts: float) -> bool:
        """Check if adding contracts stays within limit.

        Args:
            new_contracts: Number of contracts to add

        Returns:
            True if within limit or no limit set
        """
        if not self.is_active():
            return False
        if self.contracts_limit <= 0:
            return True  # No limit set
        self._seed_matched_if_untracked()
        self._prune_matched_events()
        # ``used_contracts`` is the still-unresolved worst-case quantity that
        # may become a future match; ``matched_contracts`` is the portion that
        # already matched inside the venue's rolling window.  A fill moves
        # quantity from the first bucket to the second, so both must count.
        projected = self.used_contracts + self.matched_contracts + new_contracts
        return projected <= self.contracts_limit

    @property
    def remaining_contracts(self) -> float:
        """Remaining worst-case contracts before hitting the rolling limit."""
        if self.contracts_limit <= 0:
            return float(sys.maxsize)  # No limit set — return sentinel max
        self._seed_matched_if_untracked()
        self._prune_matched_events()
        return max(0.0, self.contracts_limit - self.used_contracts - self.matched_contracts)

    @property
    def utilization_pct(self) -> float:
        """Return worst-case rolling usage as a percentage of the limit."""
        if not self.contracts_limit:
            return 0.0
        self._seed_matched_if_untracked()
        self._prune_matched_events()
        return 100.0 * (self.used_contracts + self.matched_contracts) / self.contracts_limit

    def is_active(self) -> bool:
        """Check if group is active (not triggered/canceled)."""
        return self.status not in ("triggered", "canceled", "completed")

    def record_new_order(self, contracts: float) -> None:
        """Optimistically record a new order (increases used_contracts)."""
        contracts = _canonical_contract_count(contracts)
        self.used_contracts = _canonical_contract_count(self.used_contracts + contracts)

    def record_fill(self, contracts: float) -> None:
        """Record a fill as rolling matched usage and release its reservation."""
        contracts = _canonical_contract_count(contracts)
        if contracts <= 0:
            return
        self.used_contracts = _canonical_contract_count(max(0.0, self.used_contracts - contracts))
        self._seed_matched_if_untracked()
        self._prune_matched_events()
        self._matched_events.append((time.time(), contracts))
        self.matched_contracts = _canonical_contract_count(sum(qty for _, qty in self._matched_events))

    def reset_matched_window(self) -> None:
        """Clear local rolling matched usage after a venue reset event."""
        self._matched_events.clear()
        self.matched_contracts = 0.0

    def release_reservation(self, contracts: float) -> None:
        """Release reserved contracts on failure/rejection.

        This ONLY decrements used_contracts and NEVER touches matched_contracts.
        Use this (not record_fill) when an order fails or is rejected.

        Args:
            contracts: Number of reserved contracts to release
        """
        contracts = _canonical_contract_count(contracts)
        self.used_contracts = _canonical_contract_count(max(0.0, self.used_contracts - contracts))
        # Note: matched_contracts is NOT incremented - no match occurred


class OrderGroupRiskManager:
    """Tracks order group limit usage and provides risk checks.

    Combines REST polling with WS updates for accurate usage tracking.
    """

    def __init__(self, client: KalshiVenueClient):
        self.client = client
        self.groups: Dict[str, OrderGroupState] = {}
        self._ws_callback: Optional[Callable[[OrderGroupState], None]] = None

    async def refresh_all(self) -> Dict[str, OrderGroupState]:
        """Refresh all order groups from REST API.

        Returns:
            Dict mapping group_id -> OrderGroupState
        """
        result = await self.client.get_order_groups(limit=200)
        if not result.success:
            raise RuntimeError(f"Failed to fetch groups: {result.error}")

        groups = result.data or []
        merged: Dict[str, OrderGroupState] = {}
        for og in groups:
            og_id = og.get("order_group_id") or og.get("id")
            if not og_id:
                continue
            incoming = OrderGroupState.from_dict(og)
            existing = self.groups.get(og_id)
            if existing is not None:
                # REST does not publish rolling usage.  Preserve local
                # reservation/match evidence instead of wiping it on every
                # refresh (the router refreshes immediately before placement).
                incoming.used_contracts = existing.used_contracts
                incoming._matched_events = existing._matched_events
                incoming._prune_matched_events()
                if incoming.status == "triggered":
                    # Triggering cancels every resting order in the group, so
                    # unresolved reservations can no longer become matches.
                    incoming.used_contracts = 0.0
            elif incoming.matched_contracts > 0:
                incoming._seed_matched_if_untracked()
            merged[og_id] = incoming
        self.groups = merged
        return dict(self.groups)

    def get_group(self, og_id: str) -> Optional[OrderGroupState]:
        """Get order group state from cache.

        Args:
            og_id: Group ID

        Returns:
            OrderGroupState or None if not in cache (call refresh_all to populate)
        """
        return self.groups.get(og_id)

    def can_add_contracts(self, og_id: str, new_contracts: float) -> bool:
        """Check if we can add contracts to this group.

        BUG-7 fix: on a cache miss we previously returned False unconditionally,
        blocking ALL group-assigned orders after a restart or after refresh_all()
        cleared the cache.  We now return True (permissive default) and schedule
        an async refresh so the next call will have real data.  This avoids a
        full minute of phantom rejections during the 60-second sync interval.

        Args:
            og_id: Group ID
            new_contracts: Number of contracts to add

        Returns:
            True if within limit (or if group is not yet in cache)
        """
        state = self.groups.get(og_id)
        if not state:
            # Unknown group — schedule a background refresh and allow optimistically.
            # The next call (after refresh completes) will have accurate state.
            import asyncio as _asyncio
            try:
                loop = _asyncio.get_event_loop()
                if loop.is_running():
                    _refresh_task = loop.create_task(self.refresh_all())
                    def _on_refresh_done(t):
                        if not t.cancelled() and t.exception():
                            logger.error("Order group refresh task failed: %s", t.exception())
                    _refresh_task.add_done_callback(_on_refresh_done)
            except Exception as e:
                logger.debug(f"Refresh scheduling failed: {e}")
            logger.debug(
                "[order-group-risk] group %s not in cache, scheduling refresh; "
                "allowing optimistically",
                og_id,
            )
            return True
        return state.can_add_contracts(new_contracts)

    def record_new_order(self, og_id: str, contracts: float) -> None:
        """Record a new order locally (optimistic update).

        Args:
            og_id: Group ID
            contracts: Number of contracts in the order
        """
        state = self.groups.get(og_id)
        if state:
            state.record_new_order(contracts)

    def record_fill(self, og_id: str, matched_contracts: float) -> None:
        """Record a fill (decreases used_contracts, increases matched_contracts).

        Args:
            og_id: Group ID
            matched_contracts: Number of contracts filled
        """
        state = self.groups.get(og_id)
        if state:
            state.record_fill(matched_contracts)

    def release_reservation(self, og_id: str, contracts: float) -> None:
        """Release reserved contracts on failure/rejection.

        This ONLY decrements used_contracts and NEVER increments matched_contracts.
        Use this (not record_fill) when an order fails or is rejected.

        Args:
            og_id: Group ID
            contracts: Number of reserved contracts to release
        """
        state = self.groups.get(og_id)
        if state:
            state.release_reservation(contracts)
            logger.debug(
                "[order-group-risk] Released reservation for %s: %s contracts",
                og_id, contracts
            )

    def apply_ws_update(self, msg: Dict[str, Any]) -> Optional[OrderGroupState]:
        """Apply WebSocket update to local state.

        Args:
            msg: WebSocket message dict

        Returns:
            Updated OrderGroupState or None
        """
        # Current Kalshi WS shape is {"type": "order_group_updates",
        # "msg": {"event_type": ..., "order_group_id": ...}}.  Accept the
        # older data-wrapped and bare shapes used by existing tests/fixtures.
        data = msg.get("msg") or msg.get("data") or msg
        og_id = data.get("order_group_id") or data.get("group_id")
        if not og_id:
            return None

        event_type = str(data.get("event_type") or "").lower()
        if event_type:
            if "status" not in data:
                data = dict(data)
                if event_type == "triggered":
                    data["status"] = "triggered"
                elif event_type == "deleted":
                    data["status"] = "canceled"
                elif event_type in ("created", "reset"):
                    data["status"] = "active"

        # Update existing or create new
        if og_id in self.groups:
            state = self.groups[og_id]
            # Update fields from message
            if "status" in data:
                state.status = data["status"]
            if "contracts_limit_fp" in data:
                try:
                    state.contracts_limit = float(data["contracts_limit_fp"])
                except (TypeError, ValueError):
                    pass
            elif "contracts_limit" in data:
                state.contracts_limit = float(data["contracts_limit"])
            if "subaccount" in data:
                state.subaccount = int(data["subaccount"])
            if "exchange_index" in data:
                try:
                    state.exchange_index = int(data["exchange_index"])
                    state.rolling_window_seconds = 3.0 if state.exchange_index == 4 else 15.0
                except (TypeError, ValueError):
                    pass
        else:
            state = OrderGroupState.from_dict(data)
            self.groups[og_id] = state

        if event_type == "reset":
            state.reset_matched_window()
        elif event_type in ("triggered", "deleted"):
            # Trigger/delete cancels resting group orders, so unresolved local
            # reservations can no longer become rolling matched contracts.
            state.used_contracts = 0.0

        # Log triggered status
        if state.status == "triggered":
            logger.warning(f"Order group {og_id} triggered; usage exceeded limit.")

        # Call callback if set
        if self._ws_callback:
            try:
                self._ws_callback(state)
            except Exception as e:
                logger.error(f"Error in WS callback: {e}")

        return state

    def set_ws_callback(self, callback: Callable[[OrderGroupState], None]) -> None:
        """Set callback for WS updates.

        Args:
            callback: Function(state) called on each WS update
        """
        self._ws_callback = callback

    def get_usage_summary(self, og_id: str) -> Dict[str, Any]:
        """Get usage summary for a group.

        Args:
            og_id: Group ID

        Returns:
            Dict with limit, used, remaining, status
        """
        state = self.groups.get(og_id)
        if not state:
            return {
                "order_group_id": og_id,
                "status": "unknown",
                "contracts_limit": 0,
                "used_contracts": 0,
                "remaining": 0,
                "available": False,
            }

        return {
            "order_group_id": og_id,
            "status": state.status,
            "contracts_limit": state.contracts_limit,
            "used_contracts": state.used_contracts,
            "matched_contracts": state.matched_contracts,
            "remaining": state.remaining_contracts,
            "utilization_pct": state.utilization_pct,
            "available": state.is_active() and state.remaining_contracts > 0,
        }


_ORDER_GROUP_RISK_MANAGER: Optional[OrderGroupRiskManager] = None
_ORDER_GROUP_RISK_MANAGER_LOCK = threading.Lock()


def get_order_group_risk_manager(client: KalshiVenueClient) -> OrderGroupRiskManager:
    """Return the process-local rolling-usage tracker for this client.

    The router previously constructed a fresh manager for every order.  Since
    Kalshi does not expose the rolling matched counter in REST, that discarded
    all local fill/reservation evidence before it could protect the next order.
    The server-side group remains authoritative; this singleton merely preserves
    the conservative local precheck across placements in one process.
    """
    global _ORDER_GROUP_RISK_MANAGER
    with _ORDER_GROUP_RISK_MANAGER_LOCK:
        if _ORDER_GROUP_RISK_MANAGER is None or _ORDER_GROUP_RISK_MANAGER.client is not client:
            _ORDER_GROUP_RISK_MANAGER = OrderGroupRiskManager(client)
        return _ORDER_GROUP_RISK_MANAGER


def reset_order_group_risk_manager_for_tests() -> None:
    """Clear the process-local tracker singleton (test isolation hook)."""
    global _ORDER_GROUP_RISK_MANAGER
    with _ORDER_GROUP_RISK_MANAGER_LOCK:
        _ORDER_GROUP_RISK_MANAGER = None


class KalshiOrderGroupManager:
    """Manager for Kalshi order groups with REST + WS integration.

    Provides:
    - REST operations: create, update, trigger, reset, delete
    - WS tracking: real-time updates via order_group_updates channel
    - State management: local cache of group states
    - Auto-reconciliation: sync on trigger/delete events
    """

    def __init__(self, client: KalshiVenueClient, ws: Optional[KalshiWebSocket] = None):
        self.client = client
        self.ws = ws
        self.groups: Dict[str, Dict[str, Any]] = defaultdict(dict)
        # Lazy-init lock to avoid event loop binding issues
        self._lock: Optional[asyncio.Lock] = None
        self._lock_init_lock = threading.Lock()
        self._ws_task: Optional[asyncio.Task] = None
        self._watched_groups: Set[str] = set()
        self._on_triggered: Optional[Callable[[str, Dict[str, Any]], None]] = None

    def _ensure_lock(self) -> asyncio.Lock:
        """Lazy-initialize the asyncio.Lock in the current event loop."""
        if self._lock is None:
            with self._lock_init_lock:
                if self._lock is None:
                    self._lock = asyncio.Lock()
        return self._lock

    # ═══════════════════════════════════════════════════════════════════════════
    # REST Operations
    # ═══════════════════════════════════════════════════════════════════════════

    async def create_group(
        self,
        name: str,
        max_cost_cents: int,
        subaccount: int = 0,
        contracts_limit: Optional[int] = None,
        contracts_limit_fp: Optional[str] = None,
        exchange_index: Optional[int] = None,
    ) -> str:
        """Create a new order group.

        Args:
            name: Group name
            max_cost_cents: Maximum cost in cents
            subaccount: Subaccount number (default 0)
            contracts_limit: Contracts limit for rolling 15s window
            contracts_limit_fp: Contracts limit as string (e.g., "10.00")

        Returns:
            order_group_id
        """
        result = await self.client.create_order_group(
            name,
            max_cost_cents,
            contracts_limit=contracts_limit,
            contracts_limit_fp=contracts_limit_fp,
            exchange_index=exchange_index,
            subaccount=subaccount,
        )
        if not result.success:
            raise RuntimeError(f"Failed to create order group: {result.error}")

        og_id = result.data
        lock = self._ensure_lock()
        async with lock:
            self.groups[og_id]["id"] = og_id
            self.groups[og_id]["name"] = name
            self.groups[og_id]["max_cost"] = max_cost_cents
            if contracts_limit is not None:
                self.groups[og_id]["contracts_limit"] = contracts_limit
            if contracts_limit_fp is not None:
                self.groups[og_id]["contracts_limit_fp"] = contracts_limit_fp
            if exchange_index is not None:
                self.groups[og_id]["exchange_index"] = exchange_index

        return og_id

    async def update_limit(
        self,
        order_group_id: str,
        contracts_limit: Optional[int] = None,
        contracts_limit_fp: Optional[str] = None,
    ) -> bool:
        """Update order group contracts limit.

        Args:
            order_group_id: Group ID to update
            contracts_limit: Contracts limit (int)
            contracts_limit_fp: Contracts limit as string

        Returns:
            True if successful
        """
        if contracts_limit is None and contracts_limit_fp is None:
            raise ValueError("Provide contracts_limit or contracts_limit_fp")

        result = await self.client.set_order_group_limit(
            group_id=order_group_id,
            contracts_limit=contracts_limit,
            contracts_limit_fp=contracts_limit_fp,
        )

        if not result.success:
            raise RuntimeError(f"Failed to update limit: {result.error}")

        # Update local cache
        lock = self._ensure_lock()
        async with lock:
            if contracts_limit is not None:
                self.groups[order_group_id]["contracts_limit"] = contracts_limit
            if contracts_limit_fp is not None:
                self.groups[order_group_id]["contracts_limit_fp"] = contracts_limit_fp

        return True

    async def safe_update_limit(
        self,
        order_group_id: str,
        new_limit: int,
    ) -> bool:
        """Safely update limit with validation and clamping.

        Args:
            order_group_id: Group ID
            new_limit: Desired limit (will be clamped to [1, 1_000_000])

        Returns:
            True if successful
        """
        result = await self.client.safe_update_group_limit(order_group_id, new_limit)
        if not result.success:
            raise RuntimeError(f"Failed to update limit: {result.error}")

        lock = self._ensure_lock()
        async with lock:
            self.groups[order_group_id]["contracts_limit"] = min(max(new_limit, 1), 1_000_000)
        return True

    async def reset(self, order_group_id: str) -> bool:
        """Reset order group matched contracts counter.

        Args:
            order_group_id: Group ID to reset

        Returns:
            True if successful
        """
        result = await self.client.reset_order_group_endpoint(order_group_id)
        if not result.success:
            raise RuntimeError(f"Failed to reset group: {result.error}")

        lock = self._ensure_lock()
        async with lock:
            self.groups[order_group_id]["status"] = "active"
        return True

    async def trigger(self, order_group_id: str) -> bool:
        """Trigger order group (cancels all orders, blocks new ones).

        Args:
            order_group_id: Group ID to trigger

        Returns:
            True if successful
        """
        result = await self.client.trigger_order_group(order_group_id)
        if not result.success:
            raise RuntimeError(f"Failed to trigger group: {result.error}")

        lock = self._ensure_lock()
        async with lock:
            self.groups[order_group_id]["status"] = "triggered"
        return True

    async def delete(self, order_group_id: str) -> bool:
        """Delete order group and cancel all its orders.

        Args:
            order_group_id: Group ID to delete

        Returns:
            True if deleted, False if not found
        """
        result = await self.client.delete_order_group(order_group_id)
        if not result.success:
            raise RuntimeError(f"Failed to delete group: {result.error}")

        deleted = result.data  # True if deleted, False if 404
        lock = self._ensure_lock()
        async with lock:
            if deleted:
                self.groups.pop(order_group_id, None)
        return deleted

    async def refresh_all(self) -> Dict[str, Dict[str, Any]]:
        """Refresh all order groups from API.

        Returns:
            Dict mapping group_id -> group data
        """
        result = await self.client.get_order_groups(limit=200)
        if not result.success:
            raise RuntimeError(f"Failed to fetch groups: {result.error}")

        groups = result.data or []
        lock = self._ensure_lock()
        async with lock:
            self.groups.clear()
            for og in groups:
                og_id = og.get("order_group_id") or og.get("id")
                if og_id:
                    self.groups[og_id] = og
            return dict(self.groups)

    async def get_group(self, order_group_id: str) -> Optional[Dict[str, Any]]:
        """Get single order group details.

        Args:
            order_group_id: Group ID

        Returns:
            Group data or None if not found
        """
        # Check cache first
        if order_group_id in self.groups:
            return self.groups[order_group_id]

        # Fetch from API
        result = await self.client.get_order_group(order_group_id)
        if not result.success:
            return None

        data = result.data or {}
        lock = self._ensure_lock()
        async with lock:
            self.groups[order_group_id].update(data)
        return data

    # ═══════════════════════════════════════════════════════════════════════════
    # WebSocket Tracking
    # ═══════════════════════════════════════════════════════════════════════════

    def set_on_triggered(self, callback: Callable[[str, Dict[str, Any]], None]) -> None:
        """Set callback for when a group is triggered.

        Args:
            callback: Function(group_id, group_data) to call on trigger
        """
        self._on_triggered = callback

    def set_watched_groups(self, group_ids: List[str]) -> None:
        """Set which groups to watch for updates.

        Args:
            group_ids: List of group IDs to watch
        """
        self._watched_groups = set(group_ids)
        if self.ws:
            self.ws.set_watched_groups(group_ids)

    def is_group_watched(self, group_id: str) -> bool:
        """Check if a group is in the watched set.

        Args:
            group_id: Group ID

        Returns:
            True if watched (or no filter set)
        """
        if not self._watched_groups:
            return True
        return group_id in self._watched_groups

    async def start_ws(self) -> None:
        """Start WebSocket listener for order_group_updates."""
        if not self.ws:
            raise RuntimeError("WebSocket client not provided")

        await self.ws.subscribe_order_group_updates()
        self._ws_task = asyncio.create_task(self._ws_loop(), name="order-group-ws")
        def _task_done_cb(task: asyncio.Task) -> None:
            if not task.cancelled() and task.exception():
                logger.error("OrderGroupManager WS task crashed: %s", task.exception())
        self._ws_task.add_done_callback(_task_done_cb)
        logger.info("Started order group WebSocket tracking")

    async def stop_ws(self) -> None:
        """Stop WebSocket listener."""
        if self._ws_task:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
            self._ws_task = None
            logger.info("Stopped order group WebSocket tracking")

    async def _ws_loop(self) -> None:
        """WebSocket message loop."""
        if not self.ws:
            return

        # Use the WS client's listen method with our handler
        await self.ws.listen(self._handle_ws_message)

    async def _handle_ws_message(self, msg: Dict[str, Any]) -> None:
        """Handle WebSocket message.

        Args:
            msg: WebSocket message dict
        """
        channel = msg.get("channel") or msg.get("type")
        if channel != "order_group_updates":
            return

        data = msg.get("data", msg)
        og_id = data.get("order_group_id") or data.get("group_id")
        if not og_id:
            return

        # Check watched groups filter
        if not self.is_group_watched(og_id):
            return

        # Update local state (lock protects against concurrent refresh_all)
        lock = self._ensure_lock()
        async with lock:
            self.groups[og_id].update(data)
            snapshot = dict(self.groups[og_id])

        status = data.get("status")
        update_type = data.get("_update_type", "delta")

        logger.debug(f"Order group {og_id} update: status={status}, type={update_type}")

        # Handle triggered status
        if status == "triggered":
            logger.warning(f"Order group {og_id} triggered - orders auto-canceled")
            if self._on_triggered:
                try:
                    self._on_triggered(og_id, snapshot)
                except Exception as e:
                    logger.error(f"Error in on_triggered callback: {e}")

    # ═══════════════════════════════════════════════════════════════════════════
    # Utility Methods
    # ═══════════════════════════════════════════════════════════════════════════

    def get_group_summary(self, order_group_id: str) -> Optional[Dict[str, Any]]:
        """Get summary of order group state.

        Args:
            order_group_id: Group ID

        Returns:
            Summary dict with key fields
        """
        data = self.groups.get(order_group_id)
        if not data:
            return None

        return {
            "order_group_id": order_group_id,
            "status": data.get("status"),
            "name": data.get("name"),
            "contracts_limit": data.get("contracts_limit"),
            "matched_contracts": data.get("matched_contracts"),
            "filled_cost": data.get("filled_cost"),
            "remaining_cost": data.get("remaining_cost"),
            "max_cost": data.get("max_cost"),
        }

    def get_all_groups(self) -> Dict[str, Dict[str, Any]]:
        """Get all cached order groups.

        Returns:
            Dict mapping group_id -> group data
        """
        return dict(self.groups)

    def is_group_active(self, order_group_id: str) -> bool:
        """Check if a group is active (not triggered/canceled).

        Args:
            order_group_id: Group ID

        Returns:
            True if group is active and can receive orders
        """
        data = self.groups.get(order_group_id, {})
        status = data.get("status", "active")
        return status not in ("triggered", "canceled", "completed")

    async def sync_on_trigger(self, order_group_id: str) -> Dict[str, Any]:
        """Sync portfolio state after group trigger.

        Fetches current orders and positions to ensure local state
        matches the exchange after auto-cancel.

        Args:
            order_group_id: Group ID that was triggered

        Returns:
            Dict with orders and positions
        """
        # Refresh the specific group
        await self.get_group(order_group_id)

        # Sync portfolio
        orders_result = await self.client.get_open_orders_result()
        positions_result = await self.client.get_positions_result()

        return {
            "group": self.groups.get(order_group_id, {}),
            "orders": orders_result.unwrap_or([]),
            "positions": positions_result.unwrap_or([]),
        }

    async def update_from_ws(self, order_group_id: str, group_data: Dict[str, Any]) -> None:
        """Update order group cache from WebSocket real-time event.

        Args:
            order_group_id: Group ID
            group_data: Latest group data from WebSocket
        """
        lock = self._ensure_lock()
        async with lock:
            if order_group_id in self.groups:
                # Update existing group with latest data
                self.groups[order_group_id].update(group_data)
            else:
                # Add new group from WS (shouldn't normally happen but handle it)
                self.groups[order_group_id] = OrderGroupState.from_dict(group_data)

        logger.debug(f"Order group {order_group_id} updated from WebSocket")


# Singleton accessor
_order_group_manager_instance: Optional[KalshiOrderGroupManager] = None


def get_order_group_manager() -> Optional[KalshiOrderGroupManager]:
    """Get the global order group manager singleton (if initialized)."""
    return _order_group_manager_instance


def set_order_group_manager(manager: KalshiOrderGroupManager) -> None:
    """Set the global order group manager singleton."""
    global _order_group_manager_instance
    _order_group_manager_instance = manager
