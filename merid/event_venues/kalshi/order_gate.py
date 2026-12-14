"""Pre-Trade Order Gate — Idempotent order store + centralized pre-trade checks.

Enforces three non-negotiable invariants before ANY order leaves the process:

1. **Idempotency** — Every order has a deterministic ``client_order_id``
   derived from (agent_id, strategy_group, contract_id, side, target_qty,
   decision_ts_bucket).  If that ID already exists as PENDING/LIVE/FILLED,
   the order is rejected (duplicate).

2. **Fill awareness** — If the current position for (contract, strategy)
   already satisfies the desired net quantity, the order is rejected as
   "already_satisfied".

3. **Single risk module** — ``PreTradeGate.check()`` is the ONE synchronous
   call that the order router and CT must invoke before any external API call.
   It runs: lease check → dedup → fill awareness → caps (delegates to
   KalshiRiskManager).

Usage::

    from merid.event_venues.kalshi.order_gate import get_pre_trade_gate

    gate = get_pre_trade_gate()
    verdict = gate.check(intent)
    if not verdict.allowed:
        return reject(verdict.reason)
    # … proceed to venue submission …
    gate.mark_submitted(verdict.client_order_id)
    # … on fill …
    gate.mark_filled(verdict.client_order_id, fill_count)
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

from utils.logger import get_logger
from merid.event_venues.kalshi.binary_price_space import (
    is_price_in_canonical_range,
    parse_kalshi_side,
)

logger = get_logger("merid.event_venues.kalshi.order_gate")


def _lane_band_match(decision_lane: Optional[str], price_cents: int) -> bool:
    """Banded-lane escape for the canonical entry-range cap.

    The canonical side-aware range (YES 1-85, NO 15-99) predates the bounded
    admission lanes whose own bands sit above it: pinned_fav maker band
    (MAKER_LO..MAKER_HI, currently 90-98c) and window_quota (5-97c).  An
    intent admitted by one of those lanes must not be price_guard-rejected
    for exceeding the legacy ceiling — observed live 2026-10-25 as
    ``price_guard:price=98c outside side-aware range`` on a pinned_fav YES.
    """
    try:
        if decision_lane == "pinned_fav":
            from merid.prediction import directional_regime as _dr
            return bool(_dr.pinned_fav_band_match(float(price_cents)))
        if decision_lane == "window_quota":
            from merid.prediction import window_quota as _wq
            return bool(_wq.quota_band_match(price_cents))
        # 2026-11-08: every other bounded lane resolves through the shared
        # lane-band map (global_slot_allocator._lane_entry_band_cents) —
        # settlement_convergence (<=97c), current_build_provisional
        # (20-89c), threshold_cell (registered-cell union), evidence_cell_
        # escape, marginal_band (50-89c), trend_yes_hi.  Previously only
        # pinned_fav/window_quota escaped the canonical range here, so
        # lane-admitted orders outside YES 10-95 / NO 25-95 died as
        # price_guard rejects after clearing their own gates (e.g. a
        # doge_no_20_30 cell NO@20-24c, or settlement NO@96-97c).
        from merid.risk.global_slot_allocator import _lane_entry_band_cents
        _band = _lane_entry_band_cents(decision_lane)
        if _band is not None:
            return float(_band[0]) <= float(price_cents) <= float(_band[1])
    except Exception:
        pass
    return False


# SEV-1 FIX: Track envelope failure count for alerting
_envelope_failure_count = 0
_envelope_failure_window_start = _time.time()
_envelope_failure_lock = threading.Lock()


# ── Order status enum ────────────────────────────────────────────────────────

class OrderStatus(str, Enum):
    """Lifecycle states for an idempotent order record."""
    PENDING = "pending"       # Intent created, not yet submitted to venue
    SUBMITTED = "submitted"   # Sent to venue, awaiting ack
    SUBMISSION_UNKNOWN = "submission_unknown"  # Ack lost in flight; not terminal, must recover
    LIVE = "live"             # Resting on venue order book
    PARTIAL = "partial"       # Partially filled
    FILLED = "filled"         # Fully filled
    CANCELED = "canceled"     # Canceled (by us or venue)
    REJECTED = "rejected"     # Rejected by venue or risk gate
    EXPIRED = "expired"       # TTL expired without fill


# Terminal states — no further venue interaction expected
_TERMINAL_STATES = frozenset({
    OrderStatus.FILLED,
    OrderStatus.CANCELED,
    OrderStatus.REJECTED,
    OrderStatus.EXPIRED,
})

# States where a duplicate intent should be blocked
_BLOCK_DUPLICATE_STATES = frozenset({
    OrderStatus.PENDING,
    OrderStatus.SUBMITTED,
    OrderStatus.SUBMISSION_UNKNOWN,
    OrderStatus.LIVE,
    OrderStatus.PARTIAL,
    OrderStatus.FILLED,
})


# ── Data models ──────────────────────────────────────────────────────────────

@dataclass
class OrderRecord:
    """Durable record for an idempotent order."""
    client_order_id: str
    agent_id: str
    strategy_group: str
    contract_id: str
    side: str                    # "yes" or "no"
    action: str                  # "buy" or "sell"
    target_count: int            # display/floor contracts (legacy, kept for logging)
    price_cents: int
    status: OrderStatus = OrderStatus.PENDING
    venue_order_id: Optional[str] = None
    filled_count: float = 0.0    # display/legacy contracts; fractional fills preserved
    target_qty_cc: int = 0       # canonical centi-contracts for this order
    filled_qty_cc: int = 0       # canonical centi-contracts filled so far
    created_at: float = field(default_factory=_time.time)
    updated_at: float = field(default_factory=_time.time)
    decision_ts_bucket: str = ""
    intent_id: Optional[str] = None
    # Direction/exposure metadata for fill-awareness and risk gating
    entry_or_exit: Optional[str] = None
    reduce_only: bool = False
    # Track fill IDs to make duplicate fill updates idempotent
    seen_fill_ids: Set[str] = field(default_factory=set)


@dataclass
class GateVerdict:
    """Result of PreTradeGate.check()."""
    allowed: bool
    client_order_id: str
    reason: str = ""
    is_duplicate: bool = False
    existing_status: Optional[str] = None


@dataclass
class GateMetrics:
    """Observable counters for the pre-trade gate."""
    checks: int = 0
    allowed: int = 0
    blocked_duplicate: int = 0
    blocked_already_satisfied: int = 0
    blocked_lease_conflict: int = 0
    blocked_risk: int = 0
    blocked_stale_data: int = 0
    blocked_invalid_transition: int = 0  # PHASE1-DUP-5: Invalid state transitions
    blocked_price_guard: int = 0  # Price guard rejections (deep OTM or high price)
    blocked_price_repeat: int = 0  # CRITICAL: Block repeat price execution (same ticker+side+price)
    blocked_window_limit: int = 0  # CRITICAL: Block slot-based risk limit violations (fixed $1 exposure cap)
    blocked_window_limit_entry: int = 0  # Track entry order slot limit blocks
    blocked_window_limit_exit: int = 0  # Track exit order slot limit blocks
    blocked_exit_policy: int = 0  # CRITICAL: Block orders without exit policy metadata (2026-07-06)
    blocked_exit_policy_invalid: int = 0  # CRITICAL: Block orders with invalid exit policy values (2026-07-08)
    blocked_sequential_trading: int = 0  # CRITICAL: Block new entries when positions exist (2026-07-08)
    submitted: int = 0
    filled: int = 0
    canceled: int = 0


# ── Deterministic client_order_id ────────────────────────────────────────────

# Decision timestamp bucket width in seconds.  Two decisions within the same
# bucket for the same (agent, contract, side, qty) map to the same
# client_order_id, making retries safe.
DECISION_BUCKET_WIDTH_S: int = 60

# Market makers need shorter buckets to refresh quotes frequently (issue #2 fix).
# MMs quote both sides every cycle; 60s bucket causes "duplicate:pending" blocks.
MM_DECISION_BUCKET_WIDTH_S: int = 5


def _is_market_maker_agent(agent_id: str) -> bool:
    """Detect market maker agents by ID pattern for bucket width selection."""
    if not agent_id:
        return False
    aid = agent_id.lower()
    return (
        "mm" in aid
        or "market_maker" in aid
        or aid == "crypto_15m_mm"
        or aid.startswith("kalshi-crypto_15m_mm")
    )


def _is_15m_crypto_agent(agent_id: str) -> bool:
    """Detect 15m crypto agents for shorter bucket width (5s cadence)."""
    if not agent_id:
        return False
    aid = agent_id.lower()
    return aid.endswith("_15m") or aid in ("btc_15m", "eth_15m", "sol_15m", "xrp_15m", "doge_15m")


def deterministic_client_order_id(
    agent_id: str,
    strategy_group: str,
    contract_id: str,
    side: str,
    target_qty: int,
    decision_ts: float,
    price_cents: int = 0,
    bucket_width_s: Optional[int] = None,
) -> str:
    """Generate a deterministic, collision-resistant client_order_id.

    The ID is a truncated SHA-256 hex digest of the canonical key components.
    Two calls with the same logical decision (within the same time bucket)
    will always produce the same ID → safe to retry.

    Args:
        price_cents: Limit price in cents (1-99). Included in preimage to
            distinguish orders at different prices (BUG-0312 fix).
        bucket_width_s: Override bucket width. If None, auto-detects MM agents
            and uses MM_DECISION_BUCKET_WIDTH_S (5s) vs DECISION_BUCKET_WIDTH_S (60s).
    """
    # Auto-detect market makers and 15m crypto agents for shorter bucket width
    # 15m crypto agents run at 5s cadence, need 5s bucket to avoid duplicate rejection
    if bucket_width_s is None:
        if _is_market_maker_agent(agent_id):
            bucket_width_s = MM_DECISION_BUCKET_WIDTH_S  # 5s for MMs
        elif _is_15m_crypto_agent(agent_id):
            bucket_width_s = 5  # 5s for 15m crypto agents (matches cadence)
        else:
            bucket_width_s = DECISION_BUCKET_WIDTH_S  # 60s default

    bucket = int(decision_ts) // bucket_width_s
    preimage = f"{agent_id}|{strategy_group}|{contract_id}|{side}|{target_qty}|{price_cents}|{bucket}"
    digest = hashlib.sha256(preimage.encode()).hexdigest()[:32]
    return f"merid-{digest}"


# ── Idempotent Order Store ───────────────────────────────────────────────────

class IdempotentOrderStore:
    """In-memory idempotent order store keyed by ``client_order_id``.

    Thread-safe and async-safe.  Entries are pruned after a configurable TTL so the store
    doesn't grow unbounded.
    
    PHASE1-DUP-4: Added asyncio.Lock for async dedup to prevent concurrent duplicate
    submissions in async contexts (e.g., route_order_async).
    """

    # Records older than this are eligible for pruning (24 hours).
    PRUNE_TTL_S: float = 86400.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # EVENT-LOOP-FIX: Lazy-initialize to avoid binding to wrong event loop
        self._async_lock: Optional[asyncio.Lock] = None  # PHASE1-DUP-4: Async lock for concurrent async submissions
        self._orders: Dict[str, OrderRecord] = {}
        self._metrics = GateMetrics()
        # CRITICAL: Track price execution history to prevent repeat price execution
        # Key: (contract_id, side, price_cents), Value: timestamp of last execution
        self._price_execution_history: Dict[Tuple[str, str, int], float] = {}
        # Time window for price repeat check
        # CRITICAL FIX (2026-07-12): Reduced from 900s (15 min) to 60s (1 min)
        # The 15-minute window was blocking legitimate re-executions at the same price
        # after market moves and returns. 60s allows for short-term duplicate prevention
        # while enabling legitimate trading activity in 15m cycles
        self._price_repeat_window_s: float = 60.0

    def _ensure_async_lock(self) -> asyncio.Lock:
        """Lazy-initialize the async lock in the current event loop."""
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    # ── Lookup / insert ──────────────────────────────────────────────────

    def lookup(self, client_order_id: str) -> Optional[OrderRecord]:
        """Return the existing record for this ID, or None."""
        with self._lock:
            return self._orders.get(client_order_id)

    def insert_if_absent(self, record: OrderRecord) -> Tuple[bool, Optional[OrderRecord]]:
        """Insert a new record if the ``client_order_id`` is not yet present.

        Returns:
            (inserted, existing_or_none) — ``inserted`` is True if the record
            was stored; False if a record already existed (returned as second
            element).
        """
        with self._lock:
            existing = self._orders.get(record.client_order_id)
            if existing is not None:
                # The gate coid is a local lifecycle key, not the venue wire
                # client_order_id.  Once a zero-fill/rejected/expired order is
                # terminal there is no venue object left to be idempotent with,
                # so retaining the dead key would block a legitimate retry.
                # FILLED is different: it is terminal but economically real and
                # must continue to suppress a blind replay of the same logical
                # entry; position/scaling gates govern any deliberate add.
                if (
                    existing.status in (
                        OrderStatus.CANCELED,
                        OrderStatus.REJECTED,
                        OrderStatus.EXPIRED,
                    )
                    and int(existing.filled_qty_cc or 0) <= 0
                    and int(existing.filled_count or 0) <= 0
                ):
                    self._orders[record.client_order_id] = record
                    return True, None
                return False, existing
            self._orders[record.client_order_id] = record
            return True, None

    async def async_insert_if_absent(self, record: OrderRecord) -> Tuple[bool, Optional[OrderRecord]]:
        """Async version of insert_if_absent using asyncio.Lock.

        PHASE1-DUP-4: Prevents concurrent duplicate submissions in async contexts
        (e.g., route_order_async) by using an async lock instead of the threading lock.

        Returns:
            (inserted, existing_or_none) — ``inserted`` is True if the record
            was stored; False if a record already existed (returned as second
            element).
        """
        # The critical section is synchronous and tiny; use the same
        # threading lock as the sync path.  An asyncio.Lock would bind to the
        # first contended loop and can deadlock/raise when entries and exits
        # route from different event loops.
        with self._lock:
            existing = self._orders.get(record.client_order_id)
            if existing is not None:
                if (
                    existing.status in (
                        OrderStatus.CANCELED,
                        OrderStatus.REJECTED,
                        OrderStatus.EXPIRED,
                    )
                    and int(existing.filled_qty_cc or 0) <= 0
                    and int(existing.filled_count or 0) <= 0
                ):
                    self._orders[record.client_order_id] = record
                    return True, None
                return False, existing
            self._orders[record.client_order_id] = record
            return True, None

    # ── Status transitions ───────────────────────────────────────────────

    def _check_transition_allowed(
        self,
        rec: OrderRecord,
        new_status: OrderStatus,
        method_name: str
    ) -> bool:
        """PHASE1-DUP-5: Validate order state transition invariants.
        
        Enforces:
        1. No status regressions (e.g., FILLED → SUBMITTED blocked)
        2. Terminal state immutability (no transitions from FILLED/CANCELED/REJECTED/EXPIRED)
        
        Returns True if transition is allowed, False otherwise.
        Logs violations for monitoring.
        """
        # Terminal state immutability: cannot transition from terminal states
        if rec.status in _TERMINAL_STATES:
            logger.error(
                "[ORDER-STATE-INVARIANT] Terminal state transition blocked | "
                "coid=%s current=%s attempted=%s method=%s | "
                "Terminal states are immutable",
                rec.client_order_id, rec.status.value, new_status.value, method_name
            )
            self._metrics.blocked_invalid_transition += 1
            return False
        
        # No status regressions: block backward transitions
        # Define valid forward transitions
        valid_transitions = {
            OrderStatus.PENDING: {OrderStatus.SUBMITTED, OrderStatus.LIVE, OrderStatus.REJECTED, OrderStatus.CANCELED},
            OrderStatus.SUBMITTED: {OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.LIVE, OrderStatus.PARTIAL, OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.CANCELED},
            OrderStatus.SUBMISSION_UNKNOWN: {OrderStatus.SUBMITTED, OrderStatus.LIVE, OrderStatus.PARTIAL, OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.CANCELED},
            OrderStatus.LIVE: {OrderStatus.PARTIAL, OrderStatus.FILLED, OrderStatus.CANCELED},
            OrderStatus.PARTIAL: {OrderStatus.FILLED, OrderStatus.CANCELED},
        }
        
        if rec.status in valid_transitions and new_status not in valid_transitions[rec.status]:
            logger.error(
                "[ORDER-STATE-INVARIANT] Invalid status transition blocked | "
                "coid=%s current=%s attempted=%s method=%s | "
                "Valid transitions from %s: %s",
                rec.client_order_id, rec.status.value, new_status.value, method_name,
                rec.status.value, [s.value for s in valid_transitions[rec.status]]
            )
            self._metrics.blocked_invalid_transition += 1
            return False
        
        return True

    def mark_submitted(self, client_order_id: str, venue_order_id: Optional[str] = None) -> None:
        with self._lock:
            rec = self._orders.get(client_order_id)
            if not rec:
                return
            # Idempotent: multiple ack paths may report the same order as submitted.
            if rec.status == OrderStatus.SUBMITTED:
                if venue_order_id and not rec.venue_order_id:
                    rec.venue_order_id = venue_order_id
                    rec.updated_at = _time.time()
                return
            # PHASE1-DUP-5: Check transition invariants
            if not self._check_transition_allowed(rec, OrderStatus.SUBMITTED, "mark_submitted"):
                return
            if rec.status in (OrderStatus.PENDING, OrderStatus.SUBMISSION_UNKNOWN):
                rec.status = OrderStatus.SUBMITTED
                rec.venue_order_id = venue_order_id
                rec.updated_at = _time.time()
                self._metrics.submitted += 1

    def mark_submission_unknown(self, client_order_id: str) -> None:
        """Acknowledge a submit call that timed out or was otherwise unacknowledged.

        The record stays in ``SUBMISSION_UNKNOWN`` until a subsequent lookup by
        ``client_order_id`` or ``order_id`` resolves it to ``LIVE``, ``PARTIAL``,
        ``FILLED``, ``CANCELED``, or ``REJECTED``.
        """
        with self._lock:
            rec = self._orders.get(client_order_id)
            if rec:
                if not self._check_transition_allowed(rec, OrderStatus.SUBMISSION_UNKNOWN, "mark_submission_unknown"):
                    return
                if rec.status == OrderStatus.SUBMITTED:
                    rec.status = OrderStatus.SUBMISSION_UNKNOWN
                    rec.updated_at = _time.time()

    def mark_live(self, client_order_id: str, venue_order_id: Optional[str] = None) -> None:
        with self._lock:
            rec = self._orders.get(client_order_id)
            if not rec:
                return
            # Idempotent: multiple ack paths may report the same order as live.
            if rec.status == OrderStatus.LIVE:
                if venue_order_id and not rec.venue_order_id:
                    rec.venue_order_id = venue_order_id
                    rec.updated_at = _time.time()
                return
            # PHASE1-DUP-5: Check transition invariants
            if not self._check_transition_allowed(rec, OrderStatus.LIVE, "mark_live"):
                return
            if rec.status in (OrderStatus.PENDING, OrderStatus.SUBMITTED, OrderStatus.SUBMISSION_UNKNOWN):
                rec.status = OrderStatus.LIVE
                if venue_order_id:
                    rec.venue_order_id = venue_order_id
                rec.updated_at = _time.time()

    def mark_filled(
        self,
        client_order_id: str,
        filled_count: float,
        fill_id: Optional[str] = None,
        filled_qty_cc: Optional[int] = None,
    ) -> None:
        with self._lock:
            rec = self._orders.get(client_order_id)
            if rec:
                # CRITICAL FIX (2026-08-18): canonical centi-contracts; fall back to contracts*100
                _filled_qty_cc = filled_qty_cc if filled_qty_cc is not None else filled_count * 100

                # Monotonic fill quantity: never decrease filled_count.
                if _filled_qty_cc < rec.filled_qty_cc:
                    logger.warning(
                        "[ORDER-FILL-INVARIANT] Non-monotonic fill ignored | coid=%s current=%d attempted=%d",
                        client_order_id, rec.filled_qty_cc, _filled_qty_cc,
                    )
                    return

                # Duplicate fill ID: no-op.
                if fill_id and fill_id in rec.seen_fill_ids:
                    logger.debug(
                        "[ORDER-FILL-INVARIANT] Duplicate fill_id ignored | coid=%s fill_id=%s",
                        client_order_id, fill_id,
                    )
                    return

                # PHASE1-DUP-5: Check transition invariants (allow PARTIAL → FILLED)
                target_status = OrderStatus.FILLED if _filled_qty_cc >= rec.target_qty_cc else OrderStatus.PARTIAL
                if not self._check_transition_allowed(rec, target_status, "mark_filled"):
                    return
                if rec.status not in _TERMINAL_STATES:
                    if fill_id:
                        rec.seen_fill_ids.add(fill_id)
                    rec.filled_count = filled_count
                    rec.filled_qty_cc = _filled_qty_cc
                    if _filled_qty_cc >= rec.target_qty_cc:
                        rec.status = OrderStatus.FILLED
                    else:
                        rec.status = OrderStatus.PARTIAL
                    rec.updated_at = _time.time()
                    self._metrics.filled += 1

                    # FIX 2: Window exposure recording centralized in position_cache.on_fill()
                    # Removed from here to prevent duplicate recording and ensure consistency
                    # across all fill paths (WebSocket and HTTP). All fills now go through
                    # position_cache.on_fill() which records window exposure once.

    def mark_canceled(self, client_order_id: str) -> None:
        with self._lock:
            rec = self._orders.get(client_order_id)
            if not rec:
                return
            # Idempotent: multiple ack paths may report the same order as canceled.
            if rec.status == OrderStatus.CANCELED:
                return
            # PHASE1-DUP-5: Check transition invariants
            if not self._check_transition_allowed(rec, OrderStatus.CANCELED, "mark_canceled"):
                return
            if rec.status not in _TERMINAL_STATES:
                rec.status = OrderStatus.CANCELED
                rec.updated_at = _time.time()
                self._metrics.canceled += 1

                # CRITICAL FIX (2026-07-08): Release resting order exposure on cancel
                # Resting exposure was recorded at placement time in check()
                # When order is canceled, we must release the resting exposure
                try:
                    from merid.risk.profiles.kalshi_crypto_15m_risk_envelope import get_kalshi_crypto_15m_risk_envelope
                    envelope = get_kalshi_crypto_15m_risk_envelope()
                    if envelope:
                        # Release only the unexecuted residual.  A partial-fill
                        # cancel still has real position exposure for the filled
                        # quantity; releasing the full original target would
                        # understate window exposure.
                        _target_qty_cc = int(rec.target_qty_cc or round(float(rec.target_count or 0) * 100.0))
                        _residual_qty_cc = max(0, _target_qty_cc - int(rec.filled_qty_cc or 0))
                        order_notional_usd = (
                            Decimal(_residual_qty_cc) * Decimal(str(float(rec.price_cents or 0))) / Decimal("10000")
                        )
                        envelope.release_resting_order_exposure(
                            agent_id=rec.agent_id,
                            order_notional_usd=order_notional_usd
                        )
                        logger.info(
                            "[order-gate-WINDOW-RELEASE] Released resting exposure on cancel: coid=%s agent=%s notional=$%.2f",
                            client_order_id[:16], rec.agent_id, order_notional_usd
                        )
                except Exception as e:
                    logger.warning("[order-gate-WINDOW-RELEASE] Failed to release resting exposure on cancel: %s", e)

    def mark_rejected(self, client_order_id: str, reason: str = "") -> None:
        # CRITICAL FIX (2026-07-07): Window exposure no longer recorded optimistically
        # No refund needed since exposure is only recorded on fills
        # CRITICAL FIX (2026-07-08): Release resting order exposure on reject
        # Resting exposure was recorded at placement time in check()
        # When order is rejected, we must release the resting exposure
        with self._lock:
            rec = self._orders.get(client_order_id)
            if not rec:
                return
            # Idempotent: multiple ack paths may report the same order as rejected.
            if rec.status == OrderStatus.REJECTED:
                return
            # PHASE1-DUP-5: Check transition invariants
            if not self._check_transition_allowed(rec, OrderStatus.REJECTED, "mark_rejected"):
                return
            if rec.status in (OrderStatus.PENDING, OrderStatus.SUBMITTED, OrderStatus.SUBMISSION_UNKNOWN):
                rec.status = OrderStatus.REJECTED
                rec.updated_at = _time.time()

                # Release resting exposure on reject
                try:
                    from merid.risk.profiles.kalshi_crypto_15m_risk_envelope import get_kalshi_crypto_15m_risk_envelope
                    envelope = get_kalshi_crypto_15m_risk_envelope()
                    if envelope:
                        order_notional_usd = (rec.target_count * rec.price_cents) / 100.0
                        envelope.release_resting_order_exposure(
                            agent_id=rec.agent_id,
                            order_notional_usd=order_notional_usd
                        )
                        logger.info(
                            "[order-gate-WINDOW-RELEASE] Released resting exposure on reject: coid=%s agent=%s notional=$%.2f reason=%s",
                            client_order_id[:16], rec.agent_id, order_notional_usd, reason
                        )
                except Exception as e:
                    logger.warning("[order-gate-WINDOW-RELEASE] Failed to release resting exposure on reject: %s", e)

    # ── Query helpers ────────────────────────────────────────────────────

    def filled_count_for_contract(self, contract_id: str, side: str, strategy_group: str) -> int:
        """Total filled centi-contracts for (contract, side, strategy_group).

        CRITICAL FIX (2026-08-18): Return canonical filled_qty_cc for fractional sizing.
        Callers must treat the returned value as quantity in centi-contracts.
        """
        with self._lock:
            total = 0
            for rec in self._orders.values():
                if (
                    rec.contract_id == contract_id
                    and rec.side == side
                    and rec.strategy_group == strategy_group
                    and rec.filled_qty_cc > 0
                ):
                    # Filled quantity is economic truth even when the residual
                    # order later terminalized as CANCELED/EXPIRED.  Counting
                    # only FILLED/PARTIAL erased partial-fill evidence and
                    # weakened the already-satisfied guard.
                    total += rec.filled_qty_cc
            return total

    def find_resting_duplicate(
        self,
        contract_id: str,
        side: str,
        action: str,
        price_cents: int,
        target_qty_cc: int,
        exclude_coid: Optional[str] = None,
    ) -> Optional[OrderRecord]:
        """Find an identical resting order (same contract, side, action, price, count).
        
        This prevents duplicate resting orders even when they have different
        client_order_ids due to different 5-second time buckets.
        
        CRITICAL FIX: Exclude stale PENDING orders from duplicate check to prevent
        blocking new orders when old orders failed to transition properly.
        PENDING orders older than 30 seconds are considered stale and ignored.
        
        CRITICAL FIX 2026-07-09: Added target_count to duplicate detection to prevent
        multiple orders with different quantities from bypassing duplicate checks.
        
        CRITICAL FIX (2026-08-18): target_qty_cc is canonical centi-contracts for fractional sizing.
        
        Args:
            contract_id: Market ticker
            side: "yes" or "no"
            action: "buy" or "sell"
            price_cents: Limit price in cents
            target_qty_cc: Canonical centi-contracts requested
            exclude_coid: Optional client_order_id to exclude (current order)
            
        Returns:
            OrderRecord if duplicate found, None otherwise
        """
        with self._lock:
            now = _time.time()
            for rec in self._orders.values():
                # Skip if this is the current order we're checking
                if exclude_coid and rec.client_order_id == exclude_coid:
                    continue
                # Check for identical resting order (including count)
                if (
                    rec.contract_id == contract_id
                    and rec.side == side
                    and rec.action == action
                    and rec.price_cents == price_cents
                    and rec.target_qty_cc == target_qty_cc  # CRITICAL: Check count to prevent multi-contract bypass
                    and rec.status in (
                        OrderStatus.PENDING, OrderStatus.SUBMITTED,
                        OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.LIVE,
                        OrderStatus.PARTIAL,
                    )
                ):
                    age_seconds = now - rec.updated_at
                    # Only identity-free pending records may be treated as stale.
                    # Age cannot prove that a sent or working order is dead.
                    if rec.status == OrderStatus.PENDING and age_seconds > self.ORPHAN_PENDING_TTL_S:
                        logger.warning(
                            "[find_resting_duplicate] Skipping stale PENDING order coid=%s age=%.1fs (threshold=%.0fs)",
                            rec.client_order_id, age_seconds, self.ORPHAN_PENDING_TTL_S
                        )
                        continue
                    return rec
            return None

    def has_live_order(self, contract_id: str, side: str, strategy_group: str) -> bool:
        """Check if there's an active (non-terminal) order for this combo."""
        with self._lock:
            for rec in self._orders.values():
                if (
                    rec.contract_id == contract_id
                    and rec.side == side
                    and rec.strategy_group == strategy_group
                    and rec.status not in _TERMINAL_STATES
                ):
                    return True
            return False

    def has_in_flight_order_for_side(self, contract_id: str, side: str) -> bool:
        """Check for any in-flight (non-terminal, not yet FILLED) order on contract+side.

        Unlike ``has_live_order``, this ignores ``strategy_group`` and excludes
        terminal states (including FILLED) so it only matches orders that are
        still unresolved (PENDING/SUBMITTED/LIVE/PARTIAL).  Used to close the
        race where a second entry intent on the same contract+side is submitted
        before the first order's fill/resting state has settled.  Once the first
        order is FILLED (terminal), this returns False and the normal
        position/scaling gates govern re-entry.
        """
        with self._lock:
            for rec in self._orders.values():
                if (
                    rec.contract_id == contract_id
                    and rec.side == side
                    and rec.status not in _TERMINAL_STATES
                ):
                    return True
            return False

    def check_price_repeat(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
        allow_lower_price: bool = True,
    ) -> tuple[bool, Optional[str], Optional[int]]:
        """Check if this (contract, side, price) was executed recently.
        
        CRITICAL FIX: Prevent agents from executing the same price multiple times.
        Forces scaling in at lower prices - if same price was executed before,
        reject unless new price is strictly lower (cheaper entry).
        
        Args:
            contract_id: Market ticker
            side: "yes" or "no"
            price_cents: Limit price in cents
            allow_lower_price: If True, allow execution at lower price (scaling in)
            
        Returns:
            Tuple of (allowed, reason, last_price_cents)
            - allowed: True if price is allowed, False if blocked
            - reason: Reason string if blocked, None otherwise
            - last_price_cents: Last executed price for this (contract, side), None if none
        """
        with self._lock:
            now = _time.time()
            price_key = (contract_id, side, price_cents)
            
            # Check if this exact price was executed recently
            if price_key in self._price_execution_history:
                last_execution_ts = self._price_execution_history[price_key]
                age_seconds = now - last_execution_ts
                
                # If within the 15-minute window, block repeat execution
                if age_seconds < self._price_repeat_window_s:
                    self._metrics.blocked_price_repeat += 1
                    logger.warning(
                        "[PRICE-REPEAT-BLOCK] contract=%s side=%s price=%dc executed %.1fs ago (window=%.1fs) - BLOCKED",
                        contract_id, side, price_cents, age_seconds, self._price_repeat_window_s
                    )
                    return False, f"price_repeat:executed_{age_seconds:.0f}s_ago", price_cents
            
            # Check if any price for this (contract, side) was executed recently
            # to enforce scaling in at lower prices (cheaper entry)
            if allow_lower_price:
                for (hist_contract, hist_side, hist_price), hist_ts in self._price_execution_history.items():
                    if hist_contract == contract_id and hist_side == side:
                        age_seconds = now - hist_ts
                        if age_seconds < self._price_repeat_window_s:
                            # Only allow strictly lower prices (scale in at cheaper price)
                            # This forces agents to get better entry prices
                            if price_cents >= hist_price:
                                self._metrics.blocked_price_repeat += 1
                                logger.warning(
                                    "[PRICE-SCALE-IN-BLOCK] contract=%s side=%s price=%dc >= last_price=%dc (window=%.1fs) - BLOCKED (must scale in at lower price)",
                                    contract_id, side, price_cents, hist_price, self._price_repeat_window_s
                                )
                                return False, f"price_scale_in:price_{price_cents}c >= last_{hist_price}c", hist_price
            
            return True, None, None

    def record_price_execution(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
    ) -> None:
        """Record that this (contract, side, price) was executed.
        
        This is called after successful order execution to update the
        price execution history for future repeat checks.
        
        Args:
            contract_id: Market ticker
            side: "yes" or "no"
            price_cents: Executed price in cents
        """
        with self._lock:
            price_key = (contract_id, side, price_cents)
            self._price_execution_history[price_key] = _time.time()
            logger.debug(
                "[PRICE-EXECUTION-RECORDED] contract=%s side=%s price=%dc",
                contract_id, side, price_cents
            )

    # ── Duplicate Race Detection ─────────────────────────────────────────
    # NOTE: This method is UNUSED LEGACY CODE. It has zero call sites in the codebase.
    # Actual duplicate protection is handled via client_order_id in PreTradeGate.check()
    # which uses IdempotentOrderStore.lookup() to block replays of the exact same intent.
    # This method is kept for reference but should not be used.

    def check_duplicate_race(
        self,
        contract_id: str,
        side: str,
        strategy_group: str,
        race_window_seconds: float = 2.0,
    ) -> tuple[bool, str]:
        """Prevent same-asset duplicate orders within time window.
        
        DEPRECATED: This method is unused. Duplicate protection is handled via
        client_order_id in PreTradeGate.check() using IdempotentOrderStore.
        
        MICRO-SCALPING FIX: Allow multiple orders IF they're on different sides
        (YES vs NO) or different assets. Block only true duplicates within
        the race window.
        
        Args:
            contract_id: Market ticker
            side: "yes" or "no"
            strategy_group: Logical strategy group
            race_window_seconds: Time window for duplicate detection (default 2s)
            
        Returns:
            Tuple of (allowed, reason). allowed=True if no duplicate race detected.
        """
        with self._lock:
            now = _time.time()
            
            for rec in self._orders.values():
                # Check for pending/submitted orders on same contract+side+strategy
                if (
                    rec.contract_id == contract_id
                    and rec.side == side
                    and rec.strategy_group == strategy_group
                    and rec.status in (OrderStatus.PENDING, OrderStatus.SUBMITTED, OrderStatus.LIVE)
                ):
                    time_since = now - rec.created_at
                    if time_since < race_window_seconds:
                        return False, (
                            f"duplicate_race:rejected — {contract_id}:{side} "
                            f"already has {rec.status.value} order within {time_since:.1f}s "
                            f"(window: {race_window_seconds}s)"
                        )
            
            return True, "approved"

    # ── Maintenance ──────────────────────────────────────────────────────

    def prune_old(self, ttl_s: Optional[float] = None) -> int:
        """Remove terminal records older than *ttl_s*."""
        cutoff = _time.time() - (ttl_s or self.PRUNE_TTL_S)
        with self._lock:
            stale = [
                k for k, v in self._orders.items()
                if v.status in _TERMINAL_STATES and v.updated_at < cutoff
            ]
            for k in stale:
                del self._orders[k]
        return len(stale)

    # Non-terminal TTLs for the orphan sweep.  A PENDING record that never
    # transitions to SUBMITTED is almost always the result of an upstream
    # crash between ``PreTradeGate.check`` and ``route_order_async`` (or an
    # unhandled exception inside the router *before* ``mark_submitted``).
    # Submitted and unknown records may have reached the venue. Only an
    # authoritative reconciliation can release them.
    # 2026 FIX: Reduced ORPHAN_PENDING_TTL_S from 300s to 15s for 15m crypto trading
    # 15m markets move fast - 5 minutes is too long for orphan cleanup
    ORPHAN_PENDING_TTL_S: float = 15.0        # 15 seconds (was 5 minutes - too slow for 15m crypto)
    ORPHAN_SUBMITTED_TTL_S: float = 60.0      # 1 minute (was 1 hour - too slow for 15m crypto)
    ORPHAN_SUBMISSION_UNKNOWN_TTL_S: float = 120.0  # 2 minutes (broker-reconcile window)

    def prune_stale_pending(
        self,
        pending_ttl_s: Optional[float] = None,
        submitted_ttl_s: Optional[float] = None,
        submission_unknown_ttl_s: Optional[float] = None,
    ) -> Dict[str, int]:
        """Mark orphaned pre-submission PENDING records as REJECTED.

        This is the GC complement to :meth:`prune_old`.  Without it, a PENDING
        record produced by an upstream caller that crashes *before* calling
        ``route_order_async`` leaks forever — ``prune_old`` never touches it
        (by design: in-flight orders must not be swept) but neither does
        anything else in the system.

        Submitted and unknown records remain reserved regardless of age.
        Their TTL parameters are retained for backwards-compatible callers.

        Returns a small dict of counts for observability.
        """
        pending_cutoff = _time.time() - (
            pending_ttl_s if pending_ttl_s is not None else self.ORPHAN_PENDING_TTL_S
        )
        result = {
            "orphaned_pending": 0,
            "orphaned_submitted": 0,
            "orphaned_submission_unknown": 0,
        }
        now = _time.time()
        with self._lock:
            for rec in self._orders.values():
                if rec.status == OrderStatus.PENDING and rec.updated_at < pending_cutoff:
                    rec.status = OrderStatus.REJECTED
                    rec.updated_at = now
                    result["orphaned_pending"] += 1
        return result

    def snapshot(self) -> List[OrderRecord]:
        with self._lock:
            return list(self._orders.values())

    def get_metrics(self) -> Dict[str, int]:
        m = self._metrics
        return {
            "checks": m.checks,
            "allowed": m.allowed,
            "blocked_duplicate": m.blocked_duplicate,
            "blocked_already_satisfied": m.blocked_already_satisfied,
            "blocked_lease_conflict": m.blocked_lease_conflict,
            "blocked_risk": m.blocked_risk,
            "blocked_stale_data": m.blocked_stale_data,
            "submitted": m.submitted,
            "filled": m.filled,
            "canceled": m.canceled,
            "total_records": len(self._orders),
        }


# ── Pre-Trade Gate ───────────────────────────────────────────────────────────

class PreTradeGate:
    """Centralized pre-trade check — the ONE function all order paths must call.

    Pipeline: lease → dedup → fill-awareness → (external risk checks delegated
    to caller via ``allowed`` flag so this module stays dependency-light).
    """

    def __init__(
        self,
        order_store: Optional[IdempotentOrderStore] = None,
    ) -> None:
        self._store = order_store or IdempotentOrderStore()

    @property
    def store(self) -> IdempotentOrderStore:
        return self._store

    def check(
        self,
        agent_id: str,
        strategy_group: str,
        contract_id: str,
        side: str,
        action: str,
        target_count: int,
        price_cents: int,
        decision_ts: float,
        intent_id: Optional[str] = None,
        existing_filled: Optional[int] = None,
        # CRITICAL FIX: Exit policy metadata parameters (2026-07-06)
        exit_policy_id: Optional[str] = None,
        window_resolution_id: Optional[str] = None,
        risk_tier: Optional[str] = None,
        max_hold_seconds: Optional[int] = None,
        # CRITICAL FIX: Entry/exit direction classification (2026-07-20)
        entry_or_exit: Optional[str] = None,
        # CRITICAL FIX: Explicit exit/reduce-only flag (2026-08-09)
        reduce_only: bool = False,
        # CRITICAL FIX (2026-08-18): canonical fractional quantity in centi-contracts
        target_qty_cc: Optional[int] = None,
        # 2026-10-25: admission lane so banded lanes (pinned_fav 90-98c,
        # window_quota 5-97c) aren't rejected by the canonical range cap
        # that predates them.
        decision_lane: Optional[str] = None,
    ) -> GateVerdict:
        """Run pre-trade gate checks.

        Args:
            agent_id:        Agent placing the order.
            strategy_group:  Logical strategy group (e.g. "btc_15m").
            contract_id:     Market ticker.
            side:            "yes" or "no".
            action:          "buy" or "sell".
            target_count:    Contracts requested.
            price_cents:     Limit price.
            decision_ts:     Wall-clock epoch of the decision.
            intent_id:       Optional intent_id for tracing.
            existing_filled: Caller-provided filled count for this (contract,
                             side, strategy) if known; otherwise the store's
                             own tally is used.
            exit_policy_id:  Optional exit policy ID for crypto 15m markets.
            window_resolution_id: Optional window resolution ID for crypto 15m markets.
            risk_tier:       Optional risk tier for crypto 15m markets.
            max_hold_seconds: Optional max hold seconds for crypto 15m markets.
            entry_or_exit:   Optional "entry" or "exit" direction classification.

        Returns:
            :class:`GateVerdict` with ``allowed``, ``client_order_id``, and
            ``reason`` (empty string if allowed).
        """
        self._store._metrics.checks += 1

        # CRITICAL FIX (2026-08-18): canonical fractional quantity in centi-contracts
        qty_cc = target_qty_cc if target_qty_cc is not None else target_count * 100

        # 1. Deterministic client_order_id
        coid = deterministic_client_order_id(
            agent_id=agent_id,
            strategy_group=strategy_group,
            contract_id=contract_id,
            side=side,
            target_qty=qty_cc,
            decision_ts=decision_ts,
            price_cents=price_cents,
        )

        # 2. Lease check (done by caller before this — we trust the lease
        #    was acquired; if not, the caller sets lease_ok=False and we
        #    still provide the coid for logging).

        # 3. Idempotency / dedup check
        existing = self._store.lookup(coid)
        if existing is not None and existing.status in _BLOCK_DUPLICATE_STATES:
            self._store._metrics.blocked_duplicate += 1
            # PHASE1-DUP-9: Alert for duplicate order attempts (warning level + metric)
            # ENHANCED LOGGING: Include full context for debugging
            logger.warning(
                "[GATE-ALERT] duplicate_order_attempt_blocked coid=%s status=%s contract=%s agent=%s strategy=%s "
                "side=%s action=%s count=%d price=%dc intent_id=%s (metric: blocked_duplicate=%d)",
                coid, existing.status.value, contract_id, agent_id, strategy_group,
                side, action, target_count, price_cents, intent_id,
                self._store._metrics.blocked_duplicate,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"duplicate:{existing.status.value}",
                is_duplicate=True,
                existing_status=existing.status.value,
            )

        # 3b. Resting order deduplication (across time buckets)
        # Prevent identical resting orders even with different client_order_ids
        # This catches duplicates when the 5s time bucket changes between submissions
        # CRITICAL FIX (2026-08-18): use canonical centi-contracts for fractional sizing
        resting_duplicate = self._store.find_resting_duplicate(
            contract_id=contract_id,
            side=side,
            action=action,
            price_cents=price_cents,
            target_qty_cc=qty_cc,  # CRITICAL: Include count to prevent multi-contract bypass
            exclude_coid=coid,  # Exclude the current order we just checked
        )
        if resting_duplicate is not None:
            self._store._metrics.blocked_duplicate += 1
            # ENHANCED LOGGING: Include full context for debugging
            logger.warning(
                "[GATE-ALERT] resting_order_duplicate_blocked contract=%s side=%s action=%s price=%dc "
                "existing_coid=%s new_coid=%s agent=%s strategy=%s count=%d intent_id=%s (metric: blocked_duplicate=%d)",
                contract_id, side, action, price_cents, resting_duplicate.client_order_id, coid, agent_id, strategy_group,
                target_count, intent_id, self._store._metrics.blocked_duplicate,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"resting_duplicate:{resting_duplicate.client_order_id}",
                is_duplicate=True,
                existing_status=resting_duplicate.status.value,
            )

        # 3b-ii. In-flight entry race guard: block a second ENTRY intent on the same
        # contract+side while a prior entry is still unresolved (PENDING/SUBMITTED/
        # LIVE/PARTIAL).  position_cache only reflects fills, and resting_order_monitor
        # only tracks GTC orders, so an aggressive IOC entry is invisible to both
        # during its in-flight window - a trailing intent a few seconds later would
        # otherwise pass all gates and double-enter.  FILLED is terminal, so once the
        # first entry fills this check no longer blocks and the normal position /
        # scaling gates govern re-entry.  Exits (reduce_only / entry_or_exit="exit")
        # are never blocked here.
        is_entry = (
            entry_or_exit == "entry"
            or (entry_or_exit is None and action == "buy" and not reduce_only)
        )
        if is_entry and self._store.has_in_flight_order_for_side(contract_id, side):
            self._store._metrics.blocked_duplicate += 1
            logger.warning(
                "[GATE-ALERT] in_flight_entry_blocked contract=%s side=%s action=%s price=%dc "
                "coid=%s agent=%s strategy=%s intent_id=%s",
                contract_id, side, action, price_cents, coid, agent_id, strategy_group, intent_id,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason="in_flight_entry_exists",
                is_duplicate=True,
            )

        # 3c. CRITICAL: Price repeat check - prevent executing same price multiple times
        # Forces scaling in at lower prices - if same price was executed before, reject
        # unless new price is lower (for buy) or higher (for sell)
        if is_entry:
            price_allowed, price_reason, last_price = self._store.check_price_repeat(
                contract_id=contract_id,
                side=side,
                price_cents=price_cents,
                allow_lower_price=True,  # Allow scaling in at lower prices
            )
            if not price_allowed:
                self._store._metrics.blocked_price_repeat += 1
                # ENHANCED LOGGING: Include full context for debugging
                logger.warning(
                    "[GATE-ALERT] price_repeat_blocked contract=%s side=%s price=%dc reason=%s last_price=%s "
                    "agent=%s strategy=%s action=%s count=%d intent_id=%s (metric: blocked_price_repeat=%d)",
                    contract_id, side, price_cents, price_reason, last_price, agent_id, strategy_group,
                    action, target_count, intent_id, self._store._metrics.blocked_price_repeat,
                )
                return GateVerdict(
                    allowed=False,
                    client_order_id=coid,
                    reason=f"price_repeat:{price_reason}",
                )

        # 3c.5. CRITICAL FIX: Position existence validation for exit orders (2026-07-08)
        # Prevents exit orders from executing as new entry trades when no position exists
        # This is the root cause of agents placing multiple orders at different prices
        # Exit orders (SELL) must have an existing position to close
        # MOVED BEFORE window limit check for logical ordering and testability
        # CRITICAL FIX (2026-07-13): DISABLED position check in gate.check()
        # The gate.check() function doesn't have access to the source field, which is required
        # to properly detect exit orders using _is_exit_order. Without source info, we can't
        # distinguish between true exit orders (take_profit, stop_loss) and entry orders.
        # Position validation is now handled in order_router where source is available.
        # This prevents false rejections of entry orders that have exit_policy_id set.

        # 3d. CRITICAL FIX: 2026-07-09 - Updated sequential trading to use slot allocator
        # OLD: No new entries until ALL positions exit (too restrictive)
        # NEW: Allow new entries when slot allocator has available exposure
        # This enables sequential trading with early exits: close profitable positions, free up slots, enter new positions
        # Only applies to entry orders, not exit orders
        # CRITICAL FIX (2026-07-13): DISABLED sequential trading check in gate.check()
        # The gate.check() function doesn't have access to the source field, which is required
        # to properly detect exit orders using _is_exit_order. Without source info, we can't
        # distinguish between true exit orders and entry orders.
        # CRITICAL FIX (2026-07-30): Sequential trading is now handled by side-aware asset-window check in order_router
        # The side-aware check provides better protection: blocks same-side duplicates while allowing opposite-side hedging
        # This is more nuanced than binary sequential trading and better fits the 15m crypto use case
        try:
            from merid.risk.profiles.crypto_15m_profile import get_active_profile
            profile = get_active_profile()
            if profile and hasattr(profile, 'risk_policy_sequential_trading') and profile.risk_policy_sequential_trading:
                # DISABLED: Sequential trading replaced by side-aware check in order_router
                # See order_router.py lines 2641-2691 for side-aware asset-window check
                pass
        except Exception as e:
            logger.warning("[GATE] Sequential trading check failed: %s", e)
            # Continue with other checks if validation fails (non-critical)

        # 3e. 2026-07-08 UPDATE: Window-based risk limit check DISABLED in favor of fixed $1 exposure model
        # Percentage-based window limits (3% per agent, 5% total venue) DISABLED
        # Risk is now enforced via:
        # - Sequential trading (blocks new entries until positions exit)
        # - Slot-based position management (sum of contract prices ≤ $1)
        # - Fixed $1 exposure cap (risk_policy.fixed_exposure_cap_usd: 1.00)
        # Window-based limits were redundant with sequential trading and slot-based model

        # 3.7. CRITICAL FIX: Exit policy validation for crypto 15m markets (2026-07-06)
        # Enforces "no trade without exit" invariant by requiring exit policy metadata
        # This ensures all trades have attached, valid, and enforceable exit policies
        try:
            from merid.event_venues.kalshi.order_router import _is_crypto_15m_market
            
            if _is_crypto_15m_market(contract_id):
                if action == "buy":  # Entry order requires full risk contract linkage
                    missing_fields = []
                    invalid_fields = []
                    
                    if not exit_policy_id:
                        missing_fields.append("exit_policy_id")
                    if not window_resolution_id:
                        missing_fields.append("window_resolution_id")
                    if not risk_tier:
                        missing_fields.append("risk_tier")
                    if not max_hold_seconds:
                        missing_fields.append("max_hold_seconds")
                    
                    # CRITICAL FIX (2026-07-08): Validate exit policy metadata values
                    # Extract TP/SL from metadata if available (stored in intent metadata)
                    tp_price_cents = None
                    sl_price_cents = None
                    entry_price_cents = price_cents
                    
                    # Check if metadata dict is provided and contains TP/SL
                    # Note: exit_policy_metadata is not currently passed to check(), but we can
                    # add it as a parameter in the future. For now, we validate what we can.
                    # If metadata is added later, uncomment the following:
                    # if isinstance(exit_policy_metadata, dict):
                    #     tp_price_cents = exit_policy_metadata.get("tp_price_cents")
                    #     sl_price_cents = exit_policy_metadata.get("sl_price_cents")
                    
                    # Validate max_hold_seconds is reasonable
                    if max_hold_seconds and max_hold_seconds < 60:
                        invalid_fields.append(f"max_hold_seconds_invalid:{max_hold_seconds}s < 60s minimum")
                    if max_hold_seconds and max_hold_seconds > 3600:
                        invalid_fields.append(f"max_hold_seconds_invalid:{max_hold_seconds}s > 3600s maximum")
                    
                    # Validate TP price if provided (future enhancement when metadata is passed)
                    if tp_price_cents is not None:
                        if tp_price_cents <= entry_price_cents:
                            invalid_fields.append(f"tp_price_cents_invalid:{tp_price_cents}c <= entry_{entry_price_cents}c")
                        if tp_price_cents > 99:
                            invalid_fields.append(f"tp_price_cents_invalid:{tp_price_cents}c > 99c")
                    
                    # Validate SL price if provided (future enhancement when metadata is passed)
                    if sl_price_cents is not None:
                        if sl_price_cents >= entry_price_cents:
                            invalid_fields.append(f"sl_price_cents_invalid:{sl_price_cents}c >= entry_{entry_price_cents}c")
                        if sl_price_cents < 1:
                            invalid_fields.append(f"sl_price_cents_invalid:{sl_price_cents}c < 1c")
                    
                    if missing_fields:
                        self._store._metrics.blocked_exit_policy += 1
                        # ENHANCED LOGGING: Include full context for debugging
                        logger.error(
                            "[GATE-ALERT] exit_policy_metadata_missing contract=%s side=%s agent=%s strategy=%s "
                            "action=%s count=%d price=%dc intent_id=%s missing_fields=%s (metric: blocked_exit_policy=%d)",
                            contract_id, side, agent_id, strategy_group,
                            action, target_count, price_cents, intent_id, ", ".join(missing_fields),
                            self._store._metrics.blocked_exit_policy,
                        )
                        return GateVerdict(
                            allowed=False,
                            client_order_id=coid,
                            reason=f"exit_policy_metadata_missing:{', '.join(missing_fields)}",
                        )
                    
                    if invalid_fields:
                        self._store._metrics.blocked_exit_policy_invalid += 1
                        # ENHANCED LOGGING: Include full context for debugging
                        logger.error(
                            "[GATE-ALERT] exit_policy_metadata_invalid contract=%s side=%s agent=%s strategy=%s "
                            "action=%s count=%d price=%dc intent_id=%s invalid_fields=%s (metric: blocked_exit_policy_invalid=%d)",
                            contract_id, side, agent_id, strategy_group,
                            action, target_count, price_cents, intent_id, ", ".join(invalid_fields),
                            self._store._metrics.blocked_exit_policy_invalid,
                        )
                        return GateVerdict(
                            allowed=False,
                            client_order_id=coid,
                            reason=f"exit_policy_metadata_invalid:{', '.join(invalid_fields)}",
                        )
                else:  # Exit order requires exit_policy_id for tracking
                    if not exit_policy_id:
                        self._store._metrics.blocked_exit_policy += 1
                        # ENHANCED LOGGING: Include full context for debugging
                        logger.error(
                            "[GATE-ALERT] exit_policy_id_missing contract=%s side=%s agent=%s strategy=%s "
                            "action=%s count=%d price=%dc intent_id=%s (metric: blocked_exit_policy=%d)",
                            contract_id, side, agent_id, strategy_group,
                            action, target_count, price_cents, intent_id,
                            self._store._metrics.blocked_exit_policy,
                        )
                        return GateVerdict(
                            allowed=False,
                            client_order_id=coid,
                            reason="exit_policy_id_missing",
                        )
        except Exception as e:
            logger.warning("[GATE] Exit policy validation check failed: %s", e)
            # Continue with other checks if validation fails (non-critical)

        # 3.5. Price guard: prevent deep OTM longshots and high-price low-profit trades (critical guardrail)
        # Load min_contract_price_cents from profile with fallback to 5 cents
        # CRITICAL FIX (2026-08-01): Updated fallback from 10c-75c to 5c-85c for 15m crypto volatility
        min_price_cents = 5  # CRITICAL FIX (2026-08-01): Default fallback 5c to match profile (was 10c)
        max_price_cents = 85  # CRITICAL FIX (2026-08-01): Default fallback 85c to match profile (was 75c)
        try:
            from merid.risk.profiles.crypto_15m_profile import get_active_profile
            profile_adapter = get_active_profile()
            if profile_adapter and hasattr(profile_adapter.profile, 'guardrails_min_contract_price_cents'):
                min_price_cents = profile_adapter.profile.guardrails_min_contract_price_cents
            if profile_adapter and hasattr(profile_adapter.profile, 'guardrails_max_contract_price_cents'):
                max_price_cents = profile_adapter.profile.guardrails_max_contract_price_cents
        except Exception as e:
            logger.debug("[GATE] Failed to load contract price limits from profile: %s, using defaults", e)

        # CRITICAL FIX: Use side-aware executable range (YES 1-75, NO 25-99) to match
        # agent_grid and avoid false rejection of late-expiry one-sided markets.
        _canonical_side = side
        if _canonical_side.upper() in ("BUY_YES", "SELL_YES", "BUY_NO", "SELL_NO"):
            _canonical_side, _ = parse_kalshi_side(_canonical_side)
        _canonical_side = _canonical_side.lower()

        _is_exit = (entry_or_exit == "exit") or reduce_only
        _in_range = is_price_in_canonical_range(price_cents, _canonical_side)
        if not _in_range and not _is_exit:
            _in_range = _lane_band_match(decision_lane, price_cents)
        if not _is_exit and not _in_range:
            self._store._metrics.blocked_price_guard += 1
            logger.warning(
                "[GATE-ALERT] price_guard_blocked coid=%s contract=%s side=%s price=%dc outside side-aware executable range (rejected)",
                coid, contract_id, side, price_cents,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"price_guard:price={price_cents}c outside side-aware range for side={_canonical_side}",
            )

        # 4. Fill-awareness: is the buy target already satisfied?
        # CRITICAL FIX (2026-08-09): Apply only to true entry orders. Exit permission is
        # driven by explicit ``entry_or_exit`` and ``reduce_only`` metadata, not merely
        # ``action == "buy"``. A ``buy`` order with ``reduce_only=True`` or
        # ``entry_or_exit="exit"`` must be allowed to close a short/NO position.
        # CRITICAL FIX (2026-08-18): Use canonical centi-contracts for fractional sizing.
        is_entry = (
            entry_or_exit == "entry"
            or (entry_or_exit is None and action == "buy" and not reduce_only)
        )
        if is_entry:
            # ``existing_filled`` is in whole contracts (display units); convert to
            # canonical centi-contracts before comparing with ``qty_cc``.
            already_filled = (
                existing_filled * 100
                if existing_filled is not None
                else self._store.filled_count_for_contract(contract_id, side, strategy_group)
            )
            if already_filled >= qty_cc:
                self._store._metrics.blocked_already_satisfied += 1
                logger.info(
                    "[GATE] already_satisfied coid=%s contract=%s filled_cc=%d target_cc=%d action=%s entry_or_exit=%s reduce_only=%s",
                    coid, contract_id, already_filled, qty_cc, action,
                    entry_or_exit or "entry", reduce_only,
                )
                return GateVerdict(
                    allowed=False,
                    client_order_id=coid,
                    reason=f"already_satisfied:filled_cc={already_filled}>=target_cc={qty_cc}",
                )

        # 4b. CRYPTO15M Timeframe Budget + Expiry Cap Check (hard gate)
        # NOTE: This gate is DISABLED for lean 15m mode because the allocator (crypto15mallocator.py)
        # is archived. The priority queue + budget/cooldown + edge thresholds provide the
        # risk envelope instead. Set MERID_DISABLE_CRYPTO15M_GATE=1 to disable.
        # Skip check if env disables it (emergency override for lean stack)
        if os.getenv("MERID_DISABLE_CRYPTO15M_GATE", "").lower() in ("1", "true", "yes"):
            logger.debug("[CRYPTO15M-GATE] Skipped (disabled by MERID_DISABLE_CRYPTO15M_GATE) for %s", contract_id)
        else:
            try:
                from merid.prediction.crypto15mallocator import (
                    is_15m_crypto_ticker,
                    check_timeframe_budget,
                    check_expiry_open_cap,
                    is_increasing_exposure_check,
                    get_crypto15m_allocator,
                )
                
                if is_15m_crypto_ticker(contract_id):
                    # Determine if this increases exposure
                    is_increasing = is_increasing_exposure_check(
                        ticker=contract_id,
                        side=side,
                        requested_contracts=target_count,
                        existing_position_contracts=existing_filled or 0,
                    )
                    
                    # Only check caps for increasing exposure (reductions always allowed)
                    if is_increasing:
                        allocator = get_crypto15m_allocator()
                        phase = allocator.config.rollout_phase
                        
                        # Check timeframe budget
                        tf_allowed, tf_approved, tf_reason = check_timeframe_budget(
                            ticker=contract_id,
                            requested_contracts=target_count,
                            bankroll_equity_usd=0.0,  # Will use default budget
                        )
                        
                        # Check expiry cap
                        expiry_allowed, expiry_approved, expiry_reason = check_expiry_open_cap(
                            ticker=contract_id,
                            requested_contracts=target_count,
                            is_increasing_exposure=True,
                        )
                        
                        # In hard_gate phase, enforce strictly
                        if phase == "hard_gate":
                            if not tf_allowed:
                                self._store._metrics.blocked_risk += 1
                                logger.warning(
                                    "[GATE] [TFBUDGET] BLOCKED hard_gate coid=%s contract=%s "
                                    "reason=timeframe_budget_exhausted agent=%s",
                                    coid, contract_id, agent_id
                                )
                                return GateVerdict(
                                    allowed=False,
                                    client_order_id=coid,
                                    reason="timeframe_budget_exhausted",
                                )
                            
                            if not expiry_allowed:
                                self._store._metrics.blocked_risk += 1
                                logger.warning(
                                    "[GATE] [EXPIRYLIMIT] BLOCKED hard_gate coid=%s contract=%s "
                                    "reason=expiry_limit_exhausted agent=%s",
                                    coid, contract_id, agent_id
                                )
                                return GateVerdict(
                                    allowed=False,
                                    client_order_id=coid,
                                    reason="expiry_limit_exhausted",
                                )
                            
                            # Check if slicing is needed
                            min_approved = min(tf_approved, expiry_approved)
                            if min_approved < target_count:
                                logger.info(
                                    "[GATE] [CRYPTO15M] CAPPED coid=%s contract=%s "
                                    "requested=%d approved=%d (tf=%d, expiry=%d) agent=%s",
                                    coid, contract_id, target_count, min_approved,
                                    tf_approved, expiry_approved, agent_id
                                )
                                # Note: We don't return here; the slicing happens at caller
                        
                        # In soft_gate/dry_run, log but allow
                        elif phase in ("soft_gate", "dry_run"):
                            if not tf_allowed:
                                logger.debug(
                                    "[GATE] [TFBUDGET] would_block phase=%s coid=%s contract=%s agent=%s",
                                    phase, coid, contract_id, agent_id
                                )
                            if not expiry_allowed:
                                logger.debug(
                                    "[GATE] [EXPIRYLIMIT] would_block phase=%s coid=%s contract=%s agent=%s",
                                    phase, coid, contract_id, agent_id
                                )
            except Exception as exc:
                # Fail-closed: block trade if CRYPTO15M check fails
                logger.warning("[GATE] CRYPTO15M check failed (fail-closed): %s - blocking trade", exc)
                return GateVerdict(
                    allowed=False,
                    client_order_id=coid,
                    reason=f"crypto15m_check_failed:{type(exc).__name__}",
                )

        # 5. Insert new record (PENDING)
        record = OrderRecord(
            client_order_id=coid,
            agent_id=agent_id,
            strategy_group=strategy_group,
            contract_id=contract_id,
            side=side,
            action=action,
            target_count=target_count,
            target_qty_cc=qty_cc,
            price_cents=price_cents,
            decision_ts_bucket=str(int(decision_ts) // DECISION_BUCKET_WIDTH_S),
            intent_id=intent_id,
            entry_or_exit=entry_or_exit,
            reduce_only=reduce_only,
        )
        inserted, conflict = self._store.insert_if_absent(record)
        if not inserted and conflict is not None:
            # 2026 IDEMPOTENCY STANDARD (Stripe model): a duplicate deterministic
            # client_order_id means this exact logical order is already known. Do NOT
            # reject as an error and do NOT blindly resubmit — return an idempotent
            # verdict carrying the existing order's status so the router can skip the
            # redundant venue call (avoids duplicate API calls / 409 storms).
            self._store._metrics.blocked_duplicate += 1
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"idempotent_duplicate:{conflict.status.value}",
                is_duplicate=True,
                existing_status=conflict.status.value,
            )

        self._store._metrics.allowed += 1
        logger.info(
            "[GATE] allowed coid=%s contract=%s agent=%s count=%d price=%d¢",
            coid, contract_id, agent_id, target_count, price_cents,
        )
        return GateVerdict(allowed=True, client_order_id=coid)

    async def async_check(
        self,
        agent_id: str,
        strategy_group: str,
        contract_id: str,
        side: str,
        action: str,
        target_count: int,
        price_cents: int,
        decision_ts: float,
        intent_id: Optional[str] = None,
        existing_filled: Optional[int] = None,
        entry_or_exit: Optional[str] = None,
        reduce_only: bool = False,
        # CRITICAL FIX (2026-08-18): canonical fractional quantity in centi-contracts
        target_qty_cc: Optional[int] = None,
        # 2026-10-25: admission lane so banded lanes (pinned_fav 90-98c,
        # window_quota 5-97c) aren't rejected by the canonical range cap
        # that predates them.
        decision_lane: Optional[str] = None,
    ) -> GateVerdict:
        """Async version of pre-trade gate check using asyncio.Lock.

        PHASE1-DUP-4: Prevents concurrent duplicate submissions in async contexts
        (e.g., route_order_async) by using async_insert_if_absent with asyncio.Lock.

        Args:
            agent_id:        Agent placing the order.
            strategy_group:  Logical strategy group (e.g. "btc_15m").
            contract_id:     Market ticker.
            side:            "yes" or "no".
            action:          "buy" or "sell".
            target_count:    Contracts requested.
            price_cents:     Limit price.
            decision_ts:     Wall-clock epoch of the decision.
            intent_id:       Optional intent_id for tracing.
            existing_filled: Caller-provided filled count for this (contract,
                             side, strategy) if known; otherwise the store's
                             own tally is used.

        Returns:
            :class:`GateVerdict` with ``allowed``, ``client_order_id``, and
            ``reason`` (empty string if allowed).
        """
        self._store._metrics.checks += 1

        # CRITICAL FIX (2026-08-18): canonical fractional quantity in centi-contracts
        qty_cc = target_qty_cc if target_qty_cc is not None else target_count * 100

        # 1. Deterministic client_order_id
        coid = deterministic_client_order_id(
            agent_id=agent_id,
            strategy_group=strategy_group,
            contract_id=contract_id,
            side=side,
            target_qty=qty_cc,
            decision_ts=decision_ts,
            price_cents=price_cents,
        )

        # 2. Lease check (done by caller before this — we trust the lease
        #    was acquired; if not, the caller sets lease_ok=False and we
        #    still provide the coid for logging).

        # 3. Idempotency / dedup check
        existing = self._store.lookup(coid)
        if existing is not None and existing.status in _BLOCK_DUPLICATE_STATES:
            self._store._metrics.blocked_duplicate += 1
            # PHASE1-DUP-9: Alert for duplicate order attempts (warning level + metric)
            # ENHANCED LOGGING: Include full context for debugging
            logger.warning(
                "[GATE-ALERT] duplicate_order_attempt_blocked coid=%s status=%s contract=%s agent=%s strategy=%s "
                "side=%s action=%s count=%d price=%dc intent_id=%s (metric: blocked_duplicate=%d)",
                coid, existing.status.value, contract_id, agent_id, strategy_group,
                side, action, target_count, price_cents, intent_id,
                self._store._metrics.blocked_duplicate,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"duplicate:{existing.status.value}",
                is_duplicate=True,
                existing_status=existing.status.value,
            )

        # 3b. Resting order deduplication (across time buckets)
        # Prevent identical resting orders even with different client_order_ids
        # This catches duplicates when the 5s time bucket changes between submissions
        # CRITICAL FIX (2026-08-18): use canonical centi-contracts for fractional sizing
        resting_duplicate = self._store.find_resting_duplicate(
            contract_id=contract_id,
            side=side,
            action=action,
            price_cents=price_cents,
            target_qty_cc=qty_cc,  # CRITICAL: Include count to prevent multi-contract bypass
            exclude_coid=coid,  # Exclude the current order we just checked
        )
        if resting_duplicate is not None:
            self._store._metrics.blocked_duplicate += 1
            # ENHANCED LOGGING: Include full context for debugging
            logger.warning(
                "[GATE-ALERT] resting_order_duplicate_blocked contract=%s side=%s action=%s price=%dc "
                "existing_coid=%s new_coid=%s agent=%s strategy=%s count=%d intent_id=%s (metric: blocked_duplicate=%d)",
                contract_id, side, action, price_cents, resting_duplicate.client_order_id, coid, agent_id, strategy_group,
                target_count, intent_id, self._store._metrics.blocked_duplicate,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"resting_duplicate:{resting_duplicate.client_order_id}",
                is_duplicate=True,
                existing_status=resting_duplicate.status.value,
            )

        # 3b-ii. In-flight entry race guard: block a second ENTRY intent on the same
        # contract+side while a prior entry is still unresolved (PENDING/SUBMITTED/
        # LIVE/PARTIAL).  position_cache only reflects fills, and resting_order_monitor
        # only tracks GTC orders, so an aggressive IOC entry is invisible to both
        # during its in-flight window - a trailing intent a few seconds later would
        # otherwise pass all gates and double-enter.  FILLED is terminal, so once the
        # first entry fills this check no longer blocks and the normal position /
        # scaling gates govern re-entry.  Exits (reduce_only / entry_or_exit="exit")
        # are never blocked here.
        is_entry = (
            entry_or_exit == "entry"
            or (entry_or_exit is None and action == "buy" and not reduce_only)
        )
        if is_entry and self._store.has_in_flight_order_for_side(contract_id, side):
            self._store._metrics.blocked_duplicate += 1
            logger.warning(
                "[GATE-ALERT] in_flight_entry_blocked contract=%s side=%s action=%s price=%dc "
                "coid=%s agent=%s strategy=%s intent_id=%s",
                contract_id, side, action, price_cents, coid, agent_id, strategy_group, intent_id,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason="in_flight_entry_exists",
                is_duplicate=True,
            )

        # 3c. CRITICAL: Price repeat check - prevent executing same price multiple times
        # Forces scaling in at lower prices - if same price was executed before, reject
        # unless new price is lower (for buy) or higher (for sell)
        if is_entry:
            price_allowed, price_reason, last_price = self._store.check_price_repeat(
                contract_id=contract_id,
                side=side,
                price_cents=price_cents,
                allow_lower_price=True,  # Allow scaling in at lower prices
            )
            if not price_allowed:
                self._store._metrics.blocked_price_repeat += 1
                # ENHANCED LOGGING: Include full context for debugging
                logger.warning(
                    "[GATE-ALERT] price_repeat_blocked contract=%s side=%s price=%dc reason=%s last_price=%s "
                    "agent=%s strategy=%s action=%s count=%d intent_id=%s (metric: blocked_price_repeat=%d)",
                    contract_id, side, price_cents, price_reason, last_price, agent_id, strategy_group,
                    action, target_count, intent_id, self._store._metrics.blocked_price_repeat,
                )
                return GateVerdict(
                    allowed=False,
                    client_order_id=coid,
                    reason=f"price_repeat:{price_reason}",
                )

        # 3.5. Price guard: prevent deep OTM longshots and high-price low-profit trades (critical guardrail)
        # Load min_contract_price_cents from profile with fallback to 5 cents
        # CRITICAL FIX (2026-08-01): Updated fallback from 10c-75c to 5c-85c for 15m crypto volatility
        min_price_cents = 5  # CRITICAL FIX (2026-08-01): Default fallback 5c to match profile (was 10c)
        max_price_cents = 85  # CRITICAL FIX (2026-08-01): Default fallback 85c to match profile (was 75c)
        try:
            from merid.risk.profiles.crypto_15m_profile import get_active_profile
            profile_adapter = get_active_profile()
            if profile_adapter and hasattr(profile_adapter.profile, 'guardrails_min_contract_price_cents'):
                min_price_cents = profile_adapter.profile.guardrails_min_contract_price_cents
            if profile_adapter and hasattr(profile_adapter.profile, 'guardrails_max_contract_price_cents'):
                max_price_cents = profile_adapter.profile.guardrails_max_contract_price_cents
        except Exception as e:
            logger.debug("[GATE] Failed to load contract price limits from profile: %s, using defaults", e)

        # CRITICAL FIX: Use side-aware executable range (YES 1-75, NO 25-99) to match
        # agent_grid and avoid false rejection of late-expiry one-sided markets.
        _canonical_side = side
        if _canonical_side.upper() in ("BUY_YES", "SELL_YES", "BUY_NO", "SELL_NO"):
            _canonical_side, _ = parse_kalshi_side(_canonical_side)
        _canonical_side = _canonical_side.lower()

        _is_exit = (entry_or_exit == "exit") or reduce_only
        _in_range = is_price_in_canonical_range(price_cents, _canonical_side)
        if not _in_range and not _is_exit:
            _in_range = _lane_band_match(decision_lane, price_cents)
        if not _is_exit and not _in_range:
            self._store._metrics.blocked_price_guard += 1
            logger.warning(
                "[GATE-ALERT] price_guard_blocked coid=%s contract=%s side=%s price=%dc outside side-aware executable range (rejected)",
                coid, contract_id, side, price_cents,
            )
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"price_guard:price={price_cents}c outside side-aware range for side={_canonical_side}",
            )

        # 4. Fill-awareness: is the buy target already satisfied?
        # CRITICAL FIX (2026-08-09): Apply only to true entry orders. Exit permission is
        # driven by explicit ``entry_or_exit`` and ``reduce_only`` metadata, not merely
        # ``action == "buy"``. A ``buy`` order with ``reduce_only=True`` or
        # ``entry_or_exit="exit"`` must be allowed to close a short/NO position.
        # CRITICAL FIX (2026-08-18): Use canonical centi-contracts for fractional sizing.
        is_entry = (
            entry_or_exit == "entry"
            or (entry_or_exit is None and action == "buy" and not reduce_only)
        )
        if is_entry:
            # ``existing_filled`` is in whole contracts (display units); convert to
            # canonical centi-contracts before comparing with ``qty_cc``.
            already_filled = (
                existing_filled * 100
                if existing_filled is not None
                else self._store.filled_count_for_contract(contract_id, side, strategy_group)
            )
            if already_filled >= qty_cc:
                self._store._metrics.blocked_already_satisfied += 1
                logger.info(
                    "[GATE] already_satisfied coid=%s contract=%s filled_cc=%d target_cc=%d action=%s entry_or_exit=%s reduce_only=%s",
                    coid, contract_id, already_filled, qty_cc, action,
                    entry_or_exit or "entry", reduce_only,
                )
                return GateVerdict(
                    allowed=False,
                    client_order_id=coid,
                    reason=f"already_satisfied:filled_cc={already_filled}>=target_cc={qty_cc}",
                )

        # 5. Insert new record (PENDING) using async lock
        record = OrderRecord(
            client_order_id=coid,
            agent_id=agent_id,
            strategy_group=strategy_group,
            contract_id=contract_id,
            side=side,
            action=action,
            target_count=target_count,
            target_qty_cc=qty_cc,
            price_cents=price_cents,
            decision_ts_bucket=str(int(decision_ts) // DECISION_BUCKET_WIDTH_S),
            intent_id=intent_id,
            entry_or_exit=entry_or_exit,
            reduce_only=reduce_only,
        )
        inserted, conflict = await self._store.async_insert_if_absent(record)
        if not inserted and conflict is not None:
            # 2026 IDEMPOTENCY STANDARD (Stripe model): duplicate deterministic
            # client_order_id → return idempotent verdict with the existing order's
            # status instead of erroring. The router treats is_duplicate as a graceful
            # no-op (the order is already working), avoiding duplicate venue calls.
            self._store._metrics.blocked_duplicate += 1
            return GateVerdict(
                allowed=False,
                client_order_id=coid,
                reason=f"idempotent_duplicate:{conflict.status.value}",
                is_duplicate=True,
                existing_status=conflict.status.value,
            )

        self._store._metrics.allowed += 1
        logger.info(
            "[GATE] allowed coid=%s contract=%s agent=%s count=%d price=%d¢",
            coid, contract_id, agent_id, target_count, price_cents,
        )
        return GateVerdict(allowed=True, client_order_id=coid)

    def lookup(self, client_order_id: str) -> Optional[OrderRecord]:
        """Return the existing record for this ID, or None."""
        return self._store.lookup(client_order_id)

    def mark_submitted(self, client_order_id: str, venue_order_id: Optional[str] = None) -> None:
        """Transition order to SUBMITTED after successful venue dispatch."""
        self._store.mark_submitted(client_order_id, venue_order_id)

    def mark_filled(self, client_order_id: str, filled_count: int, fill_id: Optional[str] = None, filled_qty_cc: Optional[int] = None) -> None:
        """Update fill count from reconciliation / venue ack."""
        self._store.mark_filled(client_order_id, filled_count, fill_id, filled_qty_cc=filled_qty_cc)

    def mark_submission_unknown(self, client_order_id: str) -> None:
        """Transition SUBMITTED -> SUBMISSION_UNKNOWN when the ack is lost in flight."""
        self._store.mark_submission_unknown(client_order_id)

    def mark_canceled(self, client_order_id: str) -> None:
        self._store.mark_canceled(client_order_id)

    def mark_rejected(self, client_order_id: str, reason: str = "") -> None:
        self._store.mark_rejected(client_order_id, reason)

    def get_metrics(self) -> Dict[str, int]:
        return self._store.get_metrics()

    def cleanup_stale(
        self,
        ttl_s: Optional[float] = None,
        pending_ttl_s: Optional[float] = None,
        submitted_ttl_s: Optional[float] = None,
        submission_unknown_ttl_s: Optional[float] = None,
    ) -> Dict[str, int]:
        """Run both the terminal prune and the orphan sweep.

        Two distinct cleanups live under one operator-facing entry point so
        the maintenance scheduler only has to call one method:

        * :meth:`IdempotentOrderStore.prune_old` — deletes terminal records
          (FILLED / REJECTED / CANCELED) older than ``ttl_s`` (default
          24h).  This is the long-TTL GC that keeps the dict bounded.
        * :meth:`IdempotentOrderStore.prune_stale_pending` — marks orphaned
          PENDING / SUBMITTED / SUBMISSION_UNKNOWN records as REJECTED so
          the terminal prune can eventually sweep them.

        Returns a dict with counts for observability.
        """
        # Mark orphans BEFORE running the terminal prune so the records
        # marked in this tick don't have to wait until the next one to be
        # candidates (they still have to age past ``ttl_s`` of course, but
        # operators get a single consistent snapshot of "what happened").
        orphans = self._store.prune_stale_pending(
            pending_ttl_s,
            submitted_ttl_s,
            submission_unknown_ttl_s,
        )
        pruned = self._store.prune_old(ttl_s)

        if pruned > 0 or any(orphans.values()):
            logger.info(
                "[GATE] cleanup_stale: pruned_terminal=%d orphaned_pending=%d "
                "orphaned_submitted=%d orphaned_submission_unknown=%d",
                pruned,
                orphans.get("orphaned_pending", 0),
                orphans.get("orphaned_submitted", 0),
                orphans.get("orphaned_submission_unknown", 0),
            )

        return {
            "pruned_terminal": pruned,
            **orphans,
        }


# ── Global singleton ─────────────────────────────────────────────────────────

_gate: Optional[PreTradeGate] = None
_gate_lock = threading.Lock()
_maintenance_thread: Optional[threading.Thread] = None
_maintenance_stop_event = threading.Event()


def get_pre_trade_gate() -> PreTradeGate:
    """Get the process-wide pre-trade gate singleton."""
    global _gate
    if _gate is not None:
        return _gate
    with _gate_lock:
        if _gate is None:
            _gate = PreTradeGate()
            # P2-3 FIX: Start maintenance scheduler to prevent memory leak
            _start_maintenance_scheduler()
        return _gate


def _maintenance_loop() -> None:
    """Background thread that periodically cleans up stale order records."""
    logger.info("[GATE] Maintenance scheduler started (cleanup every 5 minutes)")
    while not _maintenance_stop_event.is_set():
        try:
            if _gate is not None:
                _gate.cleanup_stale()
        except Exception as e:
            logger.warning("[GATE] Maintenance cleanup error: %s", e)
        # Wait 5 minutes or until stop signal
        _maintenance_stop_event.wait(timeout=300)


def _start_maintenance_scheduler() -> None:
    """Start the background maintenance thread if not already running."""
    global _maintenance_thread
    if _maintenance_thread is not None and _maintenance_thread.is_alive():
        return
    _maintenance_stop_event.clear()
    _maintenance_thread = threading.Thread(target=_maintenance_loop, name="order-gate-maintenance", daemon=True)
    _maintenance_thread.start()


def stop_maintenance_scheduler() -> None:
    """Stop the background maintenance thread (for graceful shutdown)."""
    global _maintenance_thread
    _maintenance_stop_event.set()
    if _maintenance_thread is not None:
        _maintenance_thread.join(timeout=5)
        logger.info("[GATE] Maintenance scheduler stopped")


def reset_pre_trade_gate_for_testing() -> None:
    """Reset the global singleton (tests only)."""
    global _gate
    with _gate_lock:
        _gate = None
