"""Dynamic resting order monitor for coherent risk contract enforcement.

This module periodically re-checks resting/limit orders against current
market signals (regime, volatility, model quality) and cancels or adjusts
orders that no longer satisfy the original risk contract.

Key features:
- Re-evaluates WindowResolution for each resting order
- Cancels orders when regime flips to defensive/halt
- Cancels orders when model quality degrades below threshold
- Cancels orders near expiry (pre-expiry cancel rule)
- Logs all dynamic cancellations for audit trail
- Health monitoring for loop liveness and data quality
"""

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional, Dict, List, Set, Any

# Route through the shared get_logger so records reach the async queue
# handler (full.log + console).  A bare logging.getLogger() under the
# uvicorn root leaves this monitor's INFO telemetry invisible.
from utils.logger import get_logger

logger = get_logger(__name__)

# Market order fallback integration
try:
    from merid.event_venues.kalshi.market_order_fallback import (
        MarketOrderFallbackEngine,
        FallbackConfig,
        get_market_order_fallback_engine
    )
    _FALLBACK_AVAILABLE = True
except ImportError:
    _FALLBACK_AVAILABLE = False
    logger.warning("[RESTING_ORDER_MONITOR] Market order fallback module not available")

# Pre-expiry cancel rule: cancel resting orders when time to expiry below threshold
PRE_EXPIRY_CANCEL_THRESHOLD_MIN = 2  # 2 minutes before settlement

# Max hold time for 15m markets: cancel unfilled limit orders after 2-3 minutes
# This prevents stale orders from resting too long in fast-moving 15m markets
MAX_HOLD_SECONDS_15M = 60  # 1 minute for 15m markets - stale IOC/GTC orders must not persist

# Status constants for Kalshi portfolio endpoint normalization
TERMINAL_STATUSES = {"filled", "canceled", "expired", "rejected", "executed"}
RESTING_STATUSES = {"resting", "open", "partially_filled"}


def _toxic_mid_cross(
    *,
    is_buy: bool,
    limit_cents: int,
    side_mid: float,
    slack_cents: float = 1.0,
) -> tuple:
    """Toxic-mid decision for a resting entry (2026-11-23).

    Returns ``(buy_toxic, sell_toxic)``.  A resting BUY is toxic only when
    the side-aware mid has moved a full ``slack_cents`` adverse distance
    *through* the limit (mid <= limit - slack); a resting SELL is toxic
    when mid >= limit + slack.  Equality (mid == limit) is fair value,
    not toxicity — the previous ``<=``/``>=`` comparison cancelled
    mid-priced entries on the first recheck (~66ms after placement,
    observed live on BUY_NO@37c) and raced already-filled orders.
    """
    if limit_cents <= 0:
        return False, False
    buy_toxic = is_buy and side_mid <= limit_cents - slack_cents
    sell_toxic = (not is_buy) and side_mid >= limit_cents + slack_cents
    return buy_toxic, sell_toxic


def _passive_chase_price_cents(
    *,
    side_ask_cents: float,
    cap_cents: float,
    ceiling_cents: float,
    ticker: Optional[str] = None,
) -> Optional[float]:
    """Highest strictly-passive tapered-grid buy chase inside the admission cap.

    The chase price is one executable tick below the current side-aware ask,
    then clamped by the admission economics.  Both the one-tick step and the
    cap clamp round *down*: a buy must never become crossingly aggressive or
    exceed the edge-preserving ceiling because of nearest-cent rounding.
    """
    from merid.event_venues.kalshi.price_grid import (
        adjacent_grid_price_cents,
        quantize_price_to_grid_cents,
    )

    strict_passive = adjacent_grid_price_cents(
        side_ask_cents, direction="down", ticker=ticker,
    )
    cap_q = quantize_price_to_grid_cents(
        min(float(cap_cents), float(ceiling_cents)),
        direction="down",
        ticker=ticker,
    )
    if strict_passive is None or cap_q is None:
        return None
    chase_q = quantize_price_to_grid_cents(
        min(float(strict_passive), float(cap_q)),
        direction="down",
        ticker=ticker,
    )
    if chase_q is None:
        return None
    return int(chase_q) if chase_q == chase_q.to_integral_value() else float(chase_q)


def _normalize_status(raw_status: str) -> str:
    """Normalize Kalshi API status to internal vocabulary.
    
    Args:
        raw_status: Status string from Kalshi portfolio endpoint
        
    Returns:
        Normalized status string
    """
    status = (raw_status or "").lower()
    
    # Map known Kalshi statuses to internal vocabulary
    status_mapping = {
        "resting": "resting",
        "open": "open",
        "partially_filled": "partially_filled",
        "filled": "filled",
        "executed": "filled",  # Kalshi may use "executed" synonymously with "filled"
        "canceled": "canceled",
        "cancelled": "canceled",  # Handle both spellings
        "expired": "expired",
        "rejected": "rejected",
    }

    return status_mapping.get(status, status)


# ---------------------------------------------------------------------------
# Durable resting-order lifecycle ledger (2026-10-05)
#
# Append-only JSONL at logs/resting_order_lifecycle.jsonl.  Every registered
# passive order gets a durable, attributable trail: registered -> rechecked
# (even when the decision is "keep") -> cancel request/ack or venue terminal
# -> deregistered.  This is the evidence needed to compare TTL expiry,
# policy cancels, fills and adverse selection without trusting console logs.
# ---------------------------------------------------------------------------

import json as _json

_RESTING_LIFECYCLE_PATH = Path("logs") / "resting_order_lifecycle.jsonl"
_RESTING_POLICY_VERSION = os.environ.get("MERID_RESTING_POLICY_VERSION", "resting_monitor_v1")


def _resting_quote_snapshot(ticker: str) -> Dict[str, Any]:
    """Best-effort current book snapshot for ledger rows (never raises)."""
    try:
        from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store

        _store = get_kalshi_market_state_store()
        _st = _store.get(ticker) if _store else None
        if _st is None:
            return {}
        _yb = getattr(_st, "best_bid_cents", None)
        _ya = getattr(_st, "best_ask_cents", None)
        _updated = (
            getattr(_st, "book_updated_ts", None)
            or getattr(_st, "last_book_update_ts", None)
        )
        _age_ms = (
            max(0, int((time.monotonic() - float(_updated)) * 1000))
            if isinstance(_updated, (int, float)) and _updated > 0
            else None
        )
        _mid = ((float(_yb) + float(_ya)) / 2.0) if (_yb is not None and _ya is not None) else None
        return {
            "yes_bid_cents": _yb,
            "yes_ask_cents": _ya,
            "yes_mid_cents": _mid,
            "quote_age_ms": _age_ms,
            "book_sequence": getattr(_st, "book_sequence", None),
        }
    except Exception:
        return {}


def _emit_resting_lifecycle(
    event: str,
    record: Optional["RestingOrderRecord"] = None,
    *,
    ticker: Optional[str] = None,
    **fields: Any,
) -> None:
    """Append one lifecycle row; also mirrors notable events to the logger.

    Never raises - a broken ledger must not break order management.
    """
    try:
        _tkr = ticker or (record.ticker if record is not None else "")
        row: Dict[str, Any] = {
            "ts": datetime.utcnow().isoformat() + "Z",
            "event": event,
            "ticker": _tkr,
            "policy_version": _RESTING_POLICY_VERSION,
            "code_sha": os.environ.get("MERID_BUILD_SHA"),
        }
        if record is not None:
            _age_s = (
                round((datetime.utcnow() - record.created_at).total_seconds(), 3)
                if isinstance(record.created_at, datetime)
                else None
            )
            _tte_s = None
            if record.original_minutes_to_expiry is not None and _age_s is not None:
                _tte_s = round(record.original_minutes_to_expiry * 60.0 - _age_s, 1)
            row.update(
                {
                    "order_id": record.kalshi_order_id,
                    "client_order_id": record.client_order_id,
                    "intent_id": record.intent_id,
                    "asset": record.asset or None,
                    "side": record.side,
                    "action": record.action,
                    "order_price_cents": record.price_cents,
                    "original_size": record.original_size,
                    "filled_size": record.filled_size,
                    "remaining_quantity": record.remaining_size,
                    "time_in_force": record.time_in_force,
                    "order_expiration_ts": record.order_expiration_ts,
                    "order_age_seconds": _age_s,
                    "tte_seconds": _tte_s,
                    "initial_edge_pct": record.original_edge_pct,
                    "status": record.status,
                    "risk_tier": record.risk_tier or None,
                    "window_id": record.window_resolution_id or None,
                }
            )
            row.update(_resting_quote_snapshot(_tkr))
        row.update(fields)
        try:
            _RESTING_LIFECYCLE_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(_RESTING_LIFECYCLE_PATH, "a", encoding="utf-8") as _f:
                _f.write(_json.dumps(row, default=str) + "\n")
        except Exception as _we:
            logger.debug("[RESTING-LIFECYCLE] ledger write failed: %s", _we)
        if event not in ("RESTING_ORDER_RECHECKED",):
            logger.info("[RESTING-LIFECYCLE] %s", _json.dumps(row, default=str))
    except Exception as _e:
        logger.debug("[RESTING-LIFECYCLE] emit failed: %s", _e)


@dataclass
class RestingOrderRecord:
    """Record of a resting order with its original risk contract.
    
    Primary key is (venue, kalshi_order_id) - intent_id is only for diagnostics.
    All state transitions come from Kalshi's portfolio view, not intent inference.
    """
    kalshi_order_id: str  # Server-side order ID from Kalshi (canonical handle)
    venue: str = "kalshi"
    ticker: str = ""
    side: str = ""
    action: str = ""
    # Exact fractional contract quantities on the centi-contract grid
    # (Kalshi count_fp supports 2 decimals; validated to centi precision on
    # sync — beyond-grid values retain the order for reconciliation).
    original_size: float = 0.0
    remaining_size: float = 0.0  # Tracked from portfolio endpoint, not calculated
    filled_size: float = 0.0  # Cumulative filled size (original_size - remaining_size)
    price_cents: float = 0
    created_at: datetime = None
    asset: str = ""
    
    # Risk contract linkage
    window_resolution_id: str = ""
    exit_policy_id: str = ""
    risk_tier: str = ""
    max_hold_seconds: int = 600
    
    # Kalshi API fields for enforcement
    time_in_force: str = "gtc"  # Only "good_till_canceled" orders can rest
    order_expiration_ts: Optional[int] = None  # Unix timestamp from Kalshi
    stp: str = "taker_at_cross"  # Self-trade prevention: "taker_at_cross" or "maker"
    
    # Diagnostic fields (not primary keys)
    intent_id: str = ""  # For reconciling with original OrderIntent
    client_order_id: Optional[str] = None  # Venue-wire idempotency key / canonical identity
    # The pre-trade gate's deterministic local lifecycle key is intentionally
    # different from the venue-wire client_order_id.  Terminal cancellation
    # must use this key or the gate record is left non-terminal and blocks
    # later entries even though the canonical/wire identities were cleaned up.
    gate_client_order_id: Optional[str] = None
    # Durable venue-wire client_order_id.  Canonical order identity and the
    # fills ledger use this key; it is deliberately separate from the gate's
    # deterministic local lifecycle key above.
    wire_client_order_id: Optional[str] = None
    # Durable order-attempt row owned by the wire identity.  Keeping the id
    # avoids depending on client-order-id lookup shape when terminalizing the
    # attempt after a venue-confirmed resting cancel/expiry.
    order_attempt_id: Optional[str] = None
    decision_id: str = ""  # For releasing same-side strip concentration slots
    # Pre-submit global-slot reservation handed off by the router.  A
    # terminal zero-fill resting order must release this reservation; a
    # terminal partial keeps it because the filled portion is a real position.
    slot_id: Optional[str] = None
    
    # Original signal context
    original_minutes_to_expiry: Optional[float] = None
    original_edge_pct: Optional[float] = None
    confidence: Optional[float] = None

    # Bounded post-submit chase contract (2026-10-27): the admission-time
    # execution contract's economic_cap (highest buy price preserving
    # min_required_edge) intersected with the lane band hi and the global
    # reprice ceiling.  A chase amend may never exceed this bound — it is the
    # only EV authority the monitor needs, so a requote cannot silently turn
    # a +EV maker entry into a −EV fill.
    reprice_cap_cents: Optional[float] = None
    reprice_count: int = 0
    last_reprice_monotonic: Optional[float] = None
    decision_lane: str = ""

    # 2026-11-06 (chase economics observability): the admission-time inputs
    # that produced reprice_cap_cents, stamped at registration so every
    # requote can be audited against the economics that bounded it.  These
    # are admission-snapshot values — the monitor does not refresh the model.
    economic_cap_cents: Optional[float] = None  # EV>=required price bound
    lane_band_hi_cents: Optional[float] = None  # lane admission band ceiling
    global_ceil_cents: Optional[float] = None  # MERID_RESTING_REPRICE_MAX_CENTS
    admission_p_selected: Optional[float] = None  # decision-time p (0-1)
    admission_ev_net_cents_per_contract: Optional[float] = None
    admission_min_required_edge: Optional[float] = None

    # Status tracking (from portfolio endpoint)
    status: str = ""  # Set at registration time, not as default
    last_sync_at: Optional[datetime] = None
    missing_data_count: int = 0  # Count consecutive "no data" responses
    
    # Health monitoring
    last_heartbeat: Optional[datetime] = None  # Last successful poll/sync
    consecutive_sync_failures: int = 0  # Count consecutive sync failures
    
    def __post_init__(self):
        if self.created_at is None:
            self.created_at = datetime.utcnow()
        if self.remaining_size == 0:
            self.remaining_size = self.original_size


@dataclass
class RecheckResult:
    """Result of re-checking a resting order."""
    intent_id: str
    ticker: str
    action: str  # "keep", "cancel", "adjust"
    reason: str
    current_regime: Optional[str] = None
    current_vol_tier: Optional[str] = None
    model_quality_good: Optional[bool] = None
    new_price_cents: Optional[float] = None  # set when action == "adjust"


@dataclass
class ExitOrderState:
    """State tracking for exit orders with retry logic.
    
    Exit orders are critical for risk management and must be actively managed
    until filled. This state tracks retry attempts, aggressiveness adjustments,
    and timeout handling for exit orders that don't fill immediately.
    """
    order_id: str  # Kalshi order ID
    asset: str  # Asset ticker (BTC, ETH, SOL, XRP, DOGE)
    side: str  # Order side (yes/no)
    action: str  # Order action (buy/sell)
    base_price_cents: float  # Original exit price
    current_aggressiveness: float  # Current aggressiveness level (0.0-1.0)
    retries_left: int  # Remaining retry attempts
    last_action_ts: float  # Timestamp of last action (Unix time)
    status: str  # "pending", "resting", "rejected", "filled", "cancelled", "gave_up"
    
    # Intent reconstruction for retries
    intent_id: str = ""  # Original intent ID
    client_order_id: str = ""  # Original client_order_id for stable retry identity
    ticker: str = ""  # Market ticker
    count: float = 0.0  # Order size (exact fractional contracts; OrderIntent derives count_fp via Decimal(str(count)))
    exit_reason: str = ""  # Exit reason (tp, sl, 99c, etc.)
    exit_policy_id: str = ""  # Exit policy ID
    
    # Retry tracking
    total_retries: int = 0  # Total retry attempts made
    last_retry_ts: Optional[float] = None  # Timestamp of last retry


class RestingOrderMonitor:
    """Monitors and dynamically re-checks resting orders against current signals.
    
    Primary key is (venue, kalshi_order_id) - all state comes from Kalshi portfolio view.
    """
    
    def __init__(self, recheck_interval_seconds: int = None, poll_interval_seconds: int = None):
        """Initialize the resting order monitor.

        Args:
            recheck_interval_seconds: How often to re-check resting orders against
                signals (default 60s; env MERID_RESTING_RECHECK_SECONDS).
                2026-10-02: 60s is far too coarse for 15-minute binaries — the
                toxic-mid/stale-price cancel must run at seconds cadence to act
                inside a resting order's typical fill window.
            poll_interval_seconds: How often to poll Kalshi portfolio for status
                (default 30s; env MERID_RESTING_POLL_SECONDS).
        """
        self.recheck_interval = int(
            recheck_interval_seconds
            if recheck_interval_seconds is not None
            else os.environ.get("MERID_RESTING_RECHECK_SECONDS", "60")
        )
        self.poll_interval = int(
            poll_interval_seconds
            if poll_interval_seconds is not None
            else os.environ.get("MERID_RESTING_POLL_SECONDS", "30")
        )
        # Primary key is (venue, kalshi_order_id)
        self._resting_orders: Dict[str, RestingOrderRecord] = {}  # kalshi_order_id -> record
        # Secondary index for intent_id lookup
        self._intent_to_order_id: Dict[str, str] = {}  # intent_id -> kalshi_order_id
        # Exit order state tracking (kalshi_order_id -> ExitOrderState)
        self._exit_states: Dict[str, ExitOrderState] = {}
        # Released re-entry slots: (ticker, contract) -> release context.
        # Populated on venue-authoritative terminal release of an unfilled
        # entry; swept each poll until a fresh candidate submits or the
        # market window expires (REENTRY_DECISION_COMPLETED).
        self._released_slots: Dict[tuple, Dict[str, Any]] = {}
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._cancel_count = 0
        self._keep_count = 0
        self._poll_count = 0
        self._reprice_count = 0
        self._last_poll_time: Optional[datetime] = None  # Health monitoring

        # Market order fallback engine
        self._fallback_engine: Optional[MarketOrderFallbackEngine] = None
        self._fallback_enabled: bool = False

        # Exit policy configuration (loaded from profile YAML)
        self._load_exit_policy_config()
        
    def _load_exit_policy_config(self) -> None:
        """Load exit policy configuration from profile YAML.
        
        CRITICAL FIX (2026-07-30): Load from kalshi_crypto_15m_v2.yaml instead of hardcoding.
        Falls back to hardcoded defaults if YAML loading fails.
        """
        try:
            import yaml
            import os
            from merid.risk.profiles.crypto_15m_profile import get_active_profile

            adapter = get_active_profile()
            if adapter is not None:
                config_path = adapter.profile_path
            else:
                profile_name = os.getenv("MERID_PROFILE", "kalshi_crypto_15m_v2")
                config_path = Path(__file__).parent.parent.parent.parent / "config" / "profiles" / f"{profile_name}.yaml"
            
            if config_path.exists():
                with open(config_path, "r", encoding="utf-8") as f:
                    config = yaml.safe_load(f)
                
                exit_policy = config.get("exit_policy", {})
                
                self._exit_policy_enabled = exit_policy.get("enabled", True)
                self._exit_max_retries = exit_policy.get("max_retries", 5)
                self._exit_retry_interval_ms = exit_policy.get("retry_interval_ms", 500)
                self._exit_retry_backoff_multiplier = exit_policy.get("retry_backoff_multiplier", 1.5)
                self._exit_aggressiveness_step = exit_policy.get("aggressiveness_step", 0.05)
                self._exit_max_aggressiveness = exit_policy.get("max_aggressiveness", 1.0)
                
                # CRITICAL FIX (2026-07-30): Increase timeout from 15s to 60s for 15m markets
                # Research shows 15s is too aggressive for 15-minute markets (1.67% of cycle)
                # 60s allows market to move to favorable price before forcing aggressive retry
                self._exit_time_to_give_up_ms = exit_policy.get("time_to_give_up_ms", 60000)
                
                logger.info(
                    f"[RESTING_ORDER_MONITOR] Loaded exit policy config from {config_path.name}: "
                    f"enabled={self._exit_policy_enabled}, max_retries={self._exit_max_retries}, "
                    f"time_to_give_up_ms={self._exit_time_to_give_up_ms}ms"
                )
            else:
                logger.warning(f"[RESTING_ORDER_MONITOR] Config file not found: {config_path}, using defaults")
                self._set_default_exit_policy_config()
        except Exception as e:
            logger.error(f"[RESTING_ORDER_MONITOR] Failed to load exit policy config: {e}, using defaults")
            self._set_default_exit_policy_config()
    
    def _set_default_exit_policy_config(self) -> None:
        """Set default exit policy configuration (fallback if YAML loading fails)."""
        self._exit_policy_enabled = True
        self._exit_max_retries = 5
        self._exit_retry_interval_ms = 500
        self._exit_retry_backoff_multiplier = 1.5
        self._exit_aggressiveness_step = 0.05
        self._exit_max_aggressiveness = 1.0
        # CRITICAL FIX (2026-07-30): Default to 60s instead of 15s for 15m markets
        self._exit_time_to_give_up_ms = 60000
        
    def register_order(self, record: RestingOrderRecord) -> None:
        """Register a resting order for monitoring.
        
        Only registers if:
        - type == "limit"
        - time_in_force == "good_till_canceled"
        
        Args:
            record: RestingOrderRecord with kalshi_order_id and risk contract
        """
        # IOC/FOK filtering: only GTC orders can rest
        tif_lower = (record.time_in_force or "").lower()
        if tif_lower in ("ioc", "immediate_or_cancel", "fok", "fill_or_kill"):
            logger.debug(
                f"[RESTING_ORDER_MONITOR] Skipping IOC/FOK order: kalshi_order_id={record.kalshi_order_id} "
                f"time_in_force={record.time_in_force} - these orders never rest"
            )
            return
        
        # CRITICAL FIX: Convert side/action to Kalshi format for consistency
        # RestingOrderRecord may receive lowercase sides (yes/no) from loop_15m
        # but monitor expects Kalshi format (BUY_YES, BUY_NO, etc.) for duplicate detection
        if record.side and record.action:
            try:
                from merid.event_venues.kalshi.binary_price_space import to_kalshi_side
                record.side = to_kalshi_side(record.side, record.action)
            except ValueError:
                # If conversion fails, keep original side
                pass
        
        # Assert we have the required server-side ID
        if not record.kalshi_order_id:
            logger.warning(
                f"[RESTING_ORDER_MONITOR] Cannot register order without kalshi_order_id: intent_id={record.intent_id}"
            )
            return
        
        # Detect 15m markets and set appropriate max hold time
        # 15m markets have ticker patterns like "KXBTC-15M" or contain "15M"
        if "15M" in record.ticker.upper() or "-15M" in record.ticker.upper():
            record.max_hold_seconds = MAX_HOLD_SECONDS_15M
            logger.info(
                f"[RESTING_ORDER_MONITOR] Set max_hold_seconds={MAX_HOLD_SECONDS_15M}s for 15m market: ticker={record.ticker}"
            )
        
        # Store with kalshi_order_id as primary key
        # Set initial status to "open" at registration time
        if not record.status:
            record.status = "open"
        
        self._resting_orders[record.kalshi_order_id] = record
        if record.intent_id:
            self._intent_to_order_id[record.intent_id] = record.kalshi_order_id

        logger.info(
            f"[RESTING_ORDER_MONITOR] Registered order: kalshi_order_id={record.kalshi_order_id} "
            f"intent_id={record.intent_id} ticker={record.ticker} risk_tier={record.risk_tier} "
            f"original_size={record.original_size} remaining_size={record.remaining_size} status={record.status} "
            f"max_hold_seconds={record.max_hold_seconds}"
        )
        _emit_resting_lifecycle(
            "RESTING_ORDER_REGISTERED", record, trigger="venue_ack_gtc",
        )

    def unregister_order(self, kalshi_order_id: str) -> None:
        """Unregister an order by server-side order_id.

        Args:
            kalshi_order_id: Kalshi server-side order ID to unregister
        """
        if kalshi_order_id in self._resting_orders:
            record = self._resting_orders[kalshi_order_id]
            del self._resting_orders[kalshi_order_id]
            if record.intent_id and record.intent_id in self._intent_to_order_id:
                del self._intent_to_order_id[record.intent_id]
            logger.debug(f"[RESTING_ORDER_MONITOR] Unregistered order: kalshi_order_id={kalshi_order_id}")
            _emit_resting_lifecycle(
                "RESTING_ORDER_DEREGISTERED", record,
                trigger="local_unregister", terminal_state=record.status,
            )
    
    def find_open_order(
        self,
        ticker: str,
        side: Optional[str] = None,
        action: Optional[str] = None,
    ) -> Optional[str]:
        """Find a live (non-terminal, unfilled) resting order matching the given keys.

        Used by the order router's anti-stacking guard to prevent submitting a new
        order while an equivalent one is still resting on the book.

        Args:
            ticker: Market ticker (case-insensitive match, required)
            side: Optional side filter (case-insensitive, e.g. "BUY_YES")
            action: Optional action filter (case-insensitive, e.g. "buy")

        Returns:
            kalshi_order_id of the first matching live order, or None
        """
        ticker_norm = (ticker or "").upper()
        side_norm = (side or "").upper()
        action_norm = (action or "").upper()

        for record in list(self._resting_orders.values()):
            if (record.ticker or "").upper() != ticker_norm:
                continue
            if side_norm and (record.side or "").upper() != side_norm:
                continue
            if action_norm and (record.action or "").upper() != action_norm:
                continue
            if record.status in TERMINAL_STATUSES:
                continue
            if record.remaining_size <= 0:
                continue
            return record.kalshi_order_id

        return None

    def get_all_orders(self) -> List[RestingOrderRecord]:
        """All registered resting orders (heartbeat/liveness metrics read this)."""
        return list(self._resting_orders.values())

    async def _refresh_terminal_fill_evidence(self, record: RestingOrderRecord) -> bool:
        """Refresh cumulative fill evidence immediately after terminal cancel.

        A cancel/fill race is decided in favor of the fill.  The resting
        record's last portfolio sync can lag that fill by seconds, so using
        only ``record.filled_size`` at the cancel ack can misclassify a real
        terminal partial as zero-fill and release canonical/strip/slot state
        for live exposure.  Query the venue order and the trusted fills ledger
        before terminal cleanup; never derive filled size from
        original-minus-remaining because terminal canceled orders report the
        dead residual as zero remaining.

        Returns True only when there is positive evidence or venue-authoritative
        cumulative fill quantity (including an explicit zero).  An unavailable
        venue lookup plus an empty local ledger is *not* zero-fill proof: the
        ledger can lag ingestion, so callers must fail closed rather than
        release exposure reservations.
        """
        venue_filled = None
        try:
            from merid.event_venues.kalshi.client import get_kalshi_client

            client = get_kalshi_client()
            order_data = await client.get_order(record.kalshi_order_id, record.ticker)
            filled_raw = getattr(order_data, "filled_size", None)
            if filled_raw is not None and str(filled_raw) != "":
                try:
                    parsed_filled = float(filled_raw)
                    if parsed_filled >= 0:
                        venue_filled = parsed_filled
                except Exception:
                    venue_filled = None
            remaining_raw = getattr(order_data, "remaining_size", None)
            if remaining_raw is not None and str(remaining_raw) != "":
                try:
                    record.remaining_size = float(remaining_raw)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug(
                "[RESTING-ORDER-TERMINAL-FILL-REFRESH] venue lookup failed for %s: %s",
                record.kalshi_order_id, exc,
            )

        ledger_filled = 0.0
        try:
            from merid.event_venues.kalshi.fills_ledger import get_fills_ledger

            oid = str(record.kalshi_order_id or "")
            coids = {
                str(record.client_order_id or ""),
                str(record.wire_client_order_id or ""),
            } - {""}
            ledger_cc = 0.0
            for fill in get_fills_ledger().get_canonical_fills(
                market_ticker=record.ticker
            ).authoritative:
                if str(getattr(fill, "order_id", "") or "") == oid or (
                    str(getattr(fill, "client_order_id", "") or "") in coids
                ):
                    ledger_cc += float(getattr(fill, "quantity_cc", 0) or 0)
            ledger_filled = ledger_cc / 100.0
        except Exception:
            ledger_filled = 0.0

        if venue_filled is not None:
            record.filled_size = max(float(record.filled_size or 0.0), venue_filled, ledger_filled)
            record.terminal_fill_evidence_source = "venue"
            return True
        if ledger_filled > 0:
            # Positive trusted-fill evidence is sufficient to prove the order
            # is not zero-fill, but it is only a lower bound until the venue
            # snapshot catches up.  Cleanup may retain exposure; exact cost
            # shrinkage is suppressed downstream unless venue evidence exists.
            record.filled_size = max(float(record.filled_size or 0.0), ledger_filled)
            record.terminal_fill_evidence_source = "ledger"
            return True

        record.terminal_fill_evidence_source = "unavailable"
        logger.critical(
            "[RESTING-ORDER-TERMINAL-FILL-UNKNOWN] order=%s ticker=%s — terminal "
            "cancel acknowledged but neither venue nor trusted-fill evidence is "
            "available; retaining exposure/lifecycle reservations fail-closed",
            record.kalshi_order_id, record.ticker,
        )
        return False

    def _release_entry_dedupe_for_terminal(
        self, record: RestingOrderRecord, terminal_status: str
    ) -> None:
        """Release the canonical entry idempotency record for a venue-terminal,
        never-filled entry order so a fresh candidate may re-qualify.

        Safe guards inside release_entry_idempotency(): refuses when the record
        shows has_execution, so a filled-then-cancelled order keeps its dedupe.
        Exit orders are filtered by the caller via self._exit_states.
        """
        side = (record.side or "").upper()
        contract = "yes" if "YES" in side else ("no" if "NO" in side else None)
        if not contract or not record.ticker:
            return
        evidence_source = getattr(record, "terminal_fill_evidence_source", "venue")
        if evidence_source == "unavailable":
            logger.critical(
                "[RESTING-ORDER-TERMINAL-CLEANUP-BLOCKED] order=%s ticker=%s — "
                "fill evidence unavailable; not releasing canonical/gate/strip/slot state",
                record.kalshi_order_id, record.ticker,
            )
            return
        try:
            from merid.event_venues.kalshi.order_intent_contract import (
                release_entry_idempotency,
            )

            # Terminalize the pre-trade gate record as well as canonical
            # entry idempotency.  These are separate authorities: releasing
            # only the canonical record leaves the deterministic gate coid
            # non-terminal, and the next distinct intent is then blocked as
            # in-flight even though the venue order is canceled/expired.
            try:
                from merid.event_venues.kalshi.order_gate import get_pre_trade_gate

                gate_coid = record.gate_client_order_id or record.client_order_id
                if gate_coid:
                    gate = get_pre_trade_gate()
                    if (record.filled_size or 0) > 0:
                        # Preserve cumulative partial-fill evidence before the
                        # terminal cancel transition.  fill_id is deliberately
                        # omitted: this is a cumulative venue snapshot, not one
                        # fill event, and the gate's monotonic quantity guard is
                        # the correct duplicate protection.
                        gate.mark_filled(
                            gate_coid,
                            float(record.filled_size),
                            fill_id=None,
                            filled_qty_cc=int(round(float(record.filled_size) * 100.0)),
                        )
                    gate.mark_canceled(gate_coid)
                    logger.info(
                        "[RESTING-ORDER-GATE-RELEASE] ticker=%s contract=%s order=%s "
                        "terminal=%s gate_coid=%s wire_coid=%s",
                        record.ticker, contract, record.kalshi_order_id,
                        terminal_status, gate_coid[:16], (record.client_order_id or "")[:16],
                    )
            except Exception as _gate_err:
                logger.warning(
                    "[RESTING-ORDER-GATE-RELEASE] failed for %s gate_coid=%s wire_coid=%s: %s",
                    record.kalshi_order_id,
                    ((record.gate_client_order_id or record.client_order_id) or "")[:16],
                    (record.client_order_id or "")[:16],
                    _gate_err,
                )

            # Any venue-terminal order is no longer pending, whether it filled
            # partially or not at all.  Clear the allocator marker before the
            # zero/partial split so a terminal partial cannot suppress a fresh
            # qualified entry while fill processing catches up.  Ownership is
            # enforced inside the allocator by venue/client identity.
            try:
                from config.kalshi_crypto_config import kalshi_ticker_to_asset
                from merid.risk.profiles.global_allocator import get_global_allocator

                allocator = get_global_allocator()
                asset = kalshi_ticker_to_asset(record.ticker)
                if allocator and asset:
                    allocator.clear_pending_order(
                        asset, record.kalshi_order_id, reason="resting_terminal"
                    )
            except Exception as _alloc_err:
                logger.debug(
                    "[RESTING-ORDER-ALLOCATOR-RELEASE] failed for %s: %s",
                    record.kalshi_order_id, _alloc_err,
                )

            zero_fill = (record.filled_size or 0) <= 0

            # Mirror the venue-confirmed terminal state into the durable
            # order-attempt ledger.  ACKNOWLEDGED otherwise remains nonterminal
            # forever for maker orders canceled by this monitor, even though no
            # residual can fill.  Partial terminal attempts are FILLED (the
            # entry lifecycle has no separate terminal-partial state); zero-fill
            # attempts are CANCELED.  The guard inside terminalize_entry_attempt
            # prevents this reconciliation path from downgrading a row already
            # terminalized by fill evidence.
            try:
                from merid.event_venues.kalshi.order_attempt_store import OrderAttemptStore

                wire_coid = record.wire_client_order_id or record.client_order_id
                if record.order_attempt_id or wire_coid:
                    attempt_store = OrderAttemptStore()
                    attempt = (
                        attempt_store.get_by_order_attempt_id(record.order_attempt_id)
                        if record.order_attempt_id
                        else None
                    )
                    if attempt is None and wire_coid:
                        attempt = attempt_store.get_by_client_order_id(wire_coid)
                    if attempt is not None:
                        attempt_store.terminalize_entry_attempt(
                            attempt.order_attempt_id,
                            "CANCELED" if zero_fill else "FILLED",
                            "resting_order_monitor",
                            f"venue_terminal_{terminal_status}",
                            evidence={
                                "ticker": record.ticker,
                                "kalshi_order_id": record.kalshi_order_id,
                                "terminal_status": terminal_status,
                                "filled_size": record.filled_size,
                                "remaining_size": record.remaining_size,
                                "wire_client_order_id": wire_coid,
                                "gate_client_order_id": record.gate_client_order_id or record.client_order_id,
                            },
                        )
            except Exception as _attempt_err:
                logger.debug(
                    "[RESTING-ORDER-ATTEMPT-TERMINALIZE] failed for %s: %s",
                    record.kalshi_order_id, _attempt_err,
                )

            if not zero_fill:
                # A partially filled order is economically real: the canonical
                # entry record and same-side strip exposure must remain until
                # position settlement.  The gate still had to be terminalized
                # above because no order residual is working any longer.  Mark
                # canonical execution as a backstop for fills that arrived
                # after the original create response.
                try:
                    from merid.event_venues.kalshi.order_intent_contract import (
                        mark_entry_idempotency_executed,
                    )

                    mark_entry_idempotency_executed(
                        market_ticker=record.ticker,
                        contract=contract,
                        client_order_id=(
                            record.wire_client_order_id or record.client_order_id
                        ),
                        fill_id=f"{record.kalshi_order_id}-terminal",
                    )
                except Exception as _exec_err:
                    logger.debug(
                        "[RESTING-ORDER-CANONICAL-EXECUTED] failed for %s: %s",
                        record.kalshi_order_id, _exec_err,
                    )
                # Resolve actual weighted execution economics from the trusted
                # fills ledger when available.  The resting limit price is the
                # fallback; price improvement must not overstate the surviving
                # slot/strip exposure.
                _executed_cost = (
                    float(record.filled_size) * float(record.price_cents) / 100.0
                    if record.filled_size and record.price_cents
                    else None
                )
                _executed_price_cents = (
                    float(record.price_cents) if record.price_cents else 0
                )
                try:
                    from merid.event_venues.kalshi.fills_ledger import get_fills_ledger

                    _oid = str(record.kalshi_order_id or "")
                    _coids = {
                        str(record.client_order_id or ""),
                        str(record.wire_client_order_id or ""),
                    } - {""}
                    _qty_cc = 0.0
                    _cost_usd = 0.0
                    for _f in get_fills_ledger().get_canonical_fills(
                        market_ticker=record.ticker
                    ).authoritative:
                        if not (
                            str(getattr(_f, "order_id", "") or "") == _oid
                            or str(getattr(_f, "client_order_id", "") or "") in _coids
                        ):
                            continue
                        _fqty = float(getattr(_f, "quantity_cc", 0) or 0)
                        _fpx = getattr(_f, "canonical_leg_price_cents", None)
                        if _fpx is None:
                            _fpx = getattr(_f, "execution_price_cents", None)
                        if _fpx is None:
                            _fpx = record.price_cents
                        _qty_cc += _fqty
                        _cost_usd += _fqty * float(_fpx or 0) / 10000.0
                    # Ledger cost is authoritative only when it accounts for
                    # the entire terminal cumulative quantity.  A partial
                    # ledger snapshot is a lower bound; blending it with the
                    # venue-complete quantity would understate the surviving
                    # exposure.  In that case retain the conservative resting
                    # limit-price cost computed above.
                    _expected_qty_cc = float(record.filled_size or 0.0) * 100.0
                    if _qty_cc > 0 and abs(_qty_cc - _expected_qty_cc) <= 1e-6:
                        _executed_cost = _cost_usd
                        _avg_px = Decimal(str(_cost_usd)) * Decimal("10000") / Decimal(str(_qty_cc))
                        _executed_price_cents = (
                            int(_avg_px) if _avg_px == _avg_px.to_integral_value() else float(_avg_px)
                        )
                except Exception:
                    pass

                # Likewise, shrink the pre-submit fixed-exposure slot from the
                # full submitted quantity to the cumulative executed quantity.
                # While the order was working, full size was the correct
                # reservation because the residual could fill; once terminal,
                # the dead residual is no longer exposure.
                if evidence_source == "venue":
                    try:
                        from merid.risk.global_slot_allocator import get_global_slot_allocator

                        allocator = get_global_slot_allocator()
                        if record.slot_id:
                            allocator.update_slot_fill_price(
                                slot_id=record.slot_id,
                                fill_price_cents=float(_executed_price_cents or 0),
                                filled_count=float(record.filled_size),
                                exact_cost_usd=_executed_cost,
                            )
                        else:
                            # Restart-recovered orders do not carry the original
                            # process-local slot id.  Fall back to the ticker-owned
                            # reservation reconstructed from the venue snapshot.
                            allocator.update_slot_by_ticker(
                                record.ticker,
                                float(_executed_price_cents or 0),
                                float(record.filled_size),
                                exact_cost_usd=_executed_cost,
                            )
                    except Exception as _slot_adj_err:
                        logger.debug(
                            "[RESTING-ORDER-SLOT-ADJUST] failed for %s slot=%s: %s",
                            record.kalshi_order_id, record.slot_id, _slot_adj_err,
                        )
                else:
                    logger.warning(
                        "[RESTING-ORDER-SLOT-ADJUST] deferred for %s: only lower-bound "
                        "ledger fill evidence is available; retaining full pre-submit reservation",
                        record.kalshi_order_id,
                    )

                # The strip entry stays open because the filled quantity is a
                # real position, but the terminal residual no longer reserves
                # working-order notional.  Shrink the same-side correlated
                # dollar cost to the executed portion.  The monitor only has
                # the resting order price, not a weighted fill average; this
                # is consistent with the submission-time strip cost basis.
                if evidence_source == "venue":
                    try:
                        from merid.prediction import directional_regime as _dr

                        _dr.adjust_strip_entry_cost(record.decision_id, _executed_cost)
                    except Exception as _strip_adj_err:
                        logger.debug(
                            "[STRIP-ENTRY-COST-ADJUST] failed for %s: %s",
                            record.kalshi_order_id, _strip_adj_err,
                        )
                else:
                    logger.warning(
                        "[STRIP-ENTRY-COST-ADJUST] deferred for %s: only lower-bound "
                        "ledger fill evidence is available; retaining full strip reservation",
                        record.kalshi_order_id,
                    )
                logger.info(
                    "[RESTING-ORDER-DEDUPE-RELEASE] skipped for executed terminal order=%s "
                    "filled_size=%s terminal=%s",
                    record.kalshi_order_id, record.filled_size, terminal_status,
                )
                return

            released = release_entry_idempotency(
                market_ticker=record.ticker,
                contract=contract,
                client_order_id=(
                    record.wire_client_order_id or record.client_order_id
                ),
            )
            logger.info(
                "[RESTING-ORDER-DEDUPE-RELEASE] ticker=%s contract=%s order=%s "
                "terminal=%s released=%s - entry slot freed for re-qualification",
                record.ticker, contract, record.kalshi_order_id,
                terminal_status, released,
            )
            _emit_resting_lifecycle(
                "RESTING_ORDER_DEDUPE_RELEASED" if released else "RESTING_ORDER_DEDUPE_RELEASE_SKIPPED",
                record, trigger=f"venue_terminal:{terminal_status}",
                terminal_state=terminal_status, released=released,
            )
            # A terminal-zero-fill entry also holds the same-side strip
            # concentration slot recorded at submission time — release it so
            # the remainder of the 15-min window can re-qualify fresh
            # candidates on that side.
            try:
                from merid.prediction import directional_regime as _dr

                _dr.release_strip_entry(record.decision_id)
            except Exception as _strip_err:
                logger.debug(
                    "[STRIP-ENTRY-RELEASE] failed for %s: %s",
                    record.kalshi_order_id, _strip_err,
                )

            # The router allocates the fixed-exposure slot before submission so
            # concurrent candidates cannot race.  A zero-fill terminal order no
            # longer has either position or working-order exposure, so release
            # that reservation here; partial fills deliberately retain it until
            # the position exit path releases by ticker.
            try:
                from merid.risk.global_slot_allocator import get_global_slot_allocator

                allocator = get_global_slot_allocator()
                if record.slot_id:
                    allocator.release_slot(record.slot_id)
                else:
                    # Restart-recovered orders do not carry the original
                    # process-local slot id.  A terminal zero-fill order owns no
                    # residual exposure, so release the ticker-keyed reservation
                    # reconstructed from the venue-open-order snapshot.
                    allocator.release_slot_by_ticker(record.ticker)
            except Exception as _slot_err:
                logger.debug(
                    "[RESTING-ORDER-SLOT-RELEASE] failed for %s slot=%s: %s",
                    record.kalshi_order_id, record.slot_id, _slot_err,
                )
            if released:
                self._released_slots[(record.ticker, contract)] = {
                    "released_ts": time.time(),
                    "parent_order_id": record.kalshi_order_id,
                    "intent_id": record.intent_id,
                    "client_order_id": record.client_order_id,
                    "price_cents": record.price_cents,
                    "terminal_status": terminal_status,
                }
                _emit_resting_lifecycle(
                    "REENTRY_ELIGIBLE_SLOT_OPENED", record,
                    trigger=f"venue_terminal:{terminal_status}",
                    terminal_state=terminal_status,
                    contract=contract,
                )
        except Exception as e:
            logger.warning(
                "[RESTING-ORDER-DEDUPE-RELEASE] failed for %s: %s",
                record.kalshi_order_id, e,
            )

    def _sweep_released_slots(self) -> None:
        """Complete released re-entry slots with a durable decision outcome.

        For every (ticker, contract) released after a zero-fill venue terminal:
          - a NEW canonical record that reaches ``submitted`` proves a fresh
            fully-gated candidate entered routing -> outcome=SUBMITTED
          - window expiry (or stale tracking) without a new submitted record
            -> outcome=NO_ELIGIBLE_CANDIDATE (economics never re-qualified)
        Re-entry attempts blocked by the budget emit REQUOTE_BUDGET_EXHAUSTED
        from the contract itself.
        """
        if not self._released_slots:
            return
        try:
            from merid.event_venues.kalshi.order_intent_contract import (
                _accepted_entry_intents,
            )
            from merid.event_venues.kalshi.position_cache import _is_expired_ticker
        except Exception:
            return
        now = time.time()
        for (ticker, contract), rel in list(self._released_slots.items()):
            rec = _accepted_entry_intents.get((ticker, contract))
            new_submitted = bool(
                rec is not None
                and rec.get("submitted")
                and rec.get("intent_id")
                and rec.get("intent_id") != rel.get("intent_id")
            )
            if new_submitted:
                _emit_resting_lifecycle(
                    "REENTRY_DECISION_COMPLETED", None, ticker=ticker,
                    outcome="SUBMITTED", attempt_number=2,
                    contract=contract,
                    parent_order_id=rel.get("parent_order_id"),
                    new_intent_id=rec.get("intent_id"),
                    new_client_order_id=rec.get("client_order_id"),
                    reentry_reason="ttl_expired_edge_revalidated",
                )
                del self._released_slots[(ticker, contract)]
                continue
            if _is_expired_ticker(ticker) or now - rel.get("released_ts", now) > 1200:
                _emit_resting_lifecycle(
                    "REENTRY_DECISION_COMPLETED", None, ticker=ticker,
                    outcome="NO_ELIGIBLE_CANDIDATE",
                    contract=contract,
                    parent_order_id=rel.get("parent_order_id"),
                    terminal_reason="window_expired",
                )
                del self._released_slots[(ticker, contract)]

    def get_orders_by_ticker(self, ticker: str) -> List[RestingOrderRecord]:
        """Get all resting orders for a given ticker.

        CRITICAL FIX (2026-07-23): Added for duplicate exit order detection.
        Used by exit order logic to check if a resting exit order already exists
        for a position before placing a new one (one-position-one-exit invariant).

        Args:
            ticker: Market ticker (case-insensitive match, required)

        Returns:
            List of RestingOrderRecord objects matching the ticker
        """
        ticker_norm = (ticker or "").upper()
        matching_orders = []

        for record in list(self._resting_orders.values()):
            if (record.ticker or "").upper() == ticker_norm:
                matching_orders.append(record)

        return matching_orders

    def unregister_by_intent_id(self, intent_id: str) -> None:
        """Unregister an order by intent_id (fallback for legacy code).
        
        Args:
            intent_id: Intent ID to unregister
        """
        if intent_id in self._intent_to_order_id:
            kalshi_order_id = self._intent_to_order_id[intent_id]
            self.unregister_order(kalshi_order_id)
    
    def enable_fallback(self, config: Optional[FallbackConfig] = None) -> None:
        """Enable market order fallback.
        
        Args:
            config: Optional FallbackConfig with custom settings
        """
        if not _FALLBACK_AVAILABLE:
            logger.warning("[RESTING_ORDER_MONITOR] Cannot enable fallback - module not available")
            return
        
        if config:
            self._fallback_engine = MarketOrderFallbackEngine(config)
        else:
            self._fallback_engine = get_market_order_fallback_engine()
        
        self._fallback_enabled = True
        logger.info("[RESTING_ORDER_MONITOR] Market order fallback enabled")
    
    def disable_fallback(self) -> None:
        """Disable market order fallback."""
        self._fallback_enabled = False
        logger.info("[RESTING_ORDER_MONITOR] Market order fallback disabled")
    
    async def _execute_fallback_async(self, decision: Any) -> None:
        """Execute market order fallback asynchronously.
        
        Args:
            decision: FallbackDecision with should_fallback=True
        """
        try:
            if self._fallback_engine:
                result = await self._fallback_engine.execute_fallback(decision)
                logger.info(f"[RESTING_ORDER_MONITOR] Fallback result: {result}")
        except Exception as e:
            logger.error(f"[RESTING_ORDER_MONITOR] Fallback execution failed: {e}")
    
    async def _recheck_order(self, record: RestingOrderRecord) -> RecheckResult:
        """Re-check a single resting order against current signals.
        
        Args:
            record: RestingOrderRecord to re-check
        
        Returns:
            RecheckResult with action and reason
        """
        try:
            # CRITICAL FIX (2026-07-16): Exempt exit orders from cancel rules
            # Exit orders (TP, SL, trailing, etc.) should not be cancelled by regime flips,
            # entry window changes, or other entry-specific conditions. They must be allowed
            # to execute to ensure position exit enforcement.
            from merid.event_venues.kalshi.exit_order_utils import is_exit_order_from_source
            
            # Check if this is an exit order using client_order_id or intent_id as source
            # CRITICAL FIX (2026-08-10): Use canonical signed-YES exposure against
            # the current position, not the raw action string. A SELL that reduces
            # an existing same-side position is an exit; a SELL that opens new
            # exposure is an entry and may be cancelled by entry-specific rules.
            is_exit = False
            if record.client_order_id and is_exit_order_from_source(record.client_order_id):
                is_exit = True
            elif record.intent_id and is_exit_order_from_source(record.intent_id):
                is_exit = True
            elif record.exit_policy_id and is_exit_order_from_source(record.exit_policy_id):
                is_exit = True
            else:
                try:
                    from merid.event_venues.kalshi.position_cache import get_position_cache
                    from merid.event_venues.kalshi.exit_order_utils import (
                        is_exit_order_from_signed_yes,
                    )
                    from merid.event_venues.kalshi.binary_price_space import yes_delta
                    position = get_position_cache().get_position(record.ticker)
                    if position is not None:
                        pre_yes_cc = position._yes_exposure()
                        size_cc = int(getattr(record, "remaining_size", 0) or 0) * 100
                        order_yes_delta_cc = int(yes_delta(
                            (record.action or "").lower(),
                            (record.side or "").lower(),
                            size_cc,
                        ))
                        is_exit = is_exit_order_from_signed_yes(pre_yes_cc, order_yes_delta_cc)
                except Exception:
                    is_exit = False
            
            if is_exit:
                logger.info(
                    "[RESTING-ORDER-MONITOR] Exit order exempted from cancel rules: kalshi_order_id=%s ticker=%s source=%s - allowing execution",
                    record.kalshi_order_id, record.ticker, record.client_order_id or record.intent_id
                )
                return RecheckResult(
                    intent_id=record.intent_id,
                    ticker=record.ticker,
                    action="keep",
                    reason="exit_order_exempt",
                    current_regime=None,
                    current_vol_tier=None,
                    model_quality_good=None,
                )
            
            # CRITICAL FIX (2026-07-17): Resting order sweeper - cancel old orders
            # Check if order has exceeded max hold time (age-based cancellation)
            now = datetime.utcnow()
            if record.created_at:
                age_seconds = (now - record.created_at).total_seconds()
                if age_seconds > record.max_hold_seconds:
                    logger.warning(
                        "[RESTING-ORDER-SWEEPER] Order exceeded max hold time: kalshi_order_id=%s ticker=%s "
                        "age=%.1fs max_hold=%ds - cancelling stale order",
                        record.kalshi_order_id, record.ticker, age_seconds, record.max_hold_seconds
                    )
                    return RecheckResult(
                        intent_id=record.intent_id,
                        ticker=record.ticker,
                        action="cancel",
                        reason=f"max_hold_exceeded:{age_seconds:.1f}s",
                        current_regime=None,
                        current_vol_tier=None,
                        model_quality_good=None,
                    )
            
            # Get current regime
            regime = "normal"  # Default fallback
            try:
                from merid.signals.unified_regime_classifier import get_unified_regime_classifier
                classifier = get_unified_regime_classifier()
                state = classifier.get_current_state()
                if state:
                    regime = state.regime.value
            except Exception as e:
                logger.debug(f"[RESTING_ORDER_MONITOR] Could not get regime: {e}")
            
            # Get model quality.  Tri-state: None means insufficient data —
            # the stores return pessimistic defaults when empty (brier 0.25
            # coin-flip, hit_ratio 0.0 on a cold process), which would make
            # this rule mass-cancel every Tier-A resting entry at its first
            # recheck.  Only a *measured* bad quality may cancel.
            model_quality_good = None
            try:
                from merid.metrics.calibration import get_calibration_store
                from merid.metrics.hit_ratio import get_hit_ratio_tracker

                cal_store = get_calibration_store()
                hit_tracker = get_hit_ratio_tracker()

                brier_stats = cal_store.get_stats("edge_model_v1", "crypto")
                hit_stats = hit_tracker.stats
                n_resolved = int(getattr(brier_stats, "resolved_count", 0) or 0)
                n_hits = int(hit_stats.get("total_records", 0) or 0)
                _min_samples = int(os.environ.get("MERID_MODEL_QUALITY_MIN_SAMPLES", "20"))
                if n_resolved >= _min_samples and n_hits >= _min_samples:
                    model_quality_good = (
                        brier_stats.ewma_brier < 0.20
                        and hit_stats.get("hit_ratio", 0.0) > 0.55
                    )
            except Exception as e:
                logger.debug(f"[RESTING_ORDER_MONITOR] Could not get model quality: {e}")
            
            # Re-resolve entry window
            now = datetime.utcnow()
            minutes_to_expiry = None
            if record.original_minutes_to_expiry:
                # Update based on elapsed time
                elapsed_minutes = (now - record.created_at).total_seconds() / 60.0
                minutes_to_expiry = max(0, record.original_minutes_to_expiry - elapsed_minutes)
            
            # The dynamic_entry_window module no longer exists - this import
            # died silently under the outer except (every non-exempt recheck
            # returned keep/recheck_error, so no cancel rule ever ran).  The
            # canonical replacement is the entry-time policy floor: a resting
            # entry may not outlive the horizon at which a fresh entry would
            # be rejected (MERID_ENTRY_MIN_SECONDS_TO_EXPIRY, default 180s).
            try:
                _min_entry_tte_s = float(os.environ.get(
                    "MERID_ENTRY_MIN_SECONDS_TO_EXPIRY", "120"
                ))
            except Exception:
                _min_entry_tte_s = 120.0
            window_allowed = (
                minutes_to_expiry is None
                or (minutes_to_expiry * 60.0) >= _min_entry_tte_s
            )
            window_reason_value = (
                None if window_allowed
                else f"min_tte_entry:{minutes_to_expiry:.1f}min<{_min_entry_tte_s:.0f}s"
            )
            window_vol_tier = None
            
            # Check if order should be cancelled
            # 1. Defensive regime or halt
            if regime in ("defensive", "halt"):
                return RecheckResult(
                    intent_id=record.intent_id,
                    ticker=record.ticker,
                    action="cancel",
                    reason=f"regime_{regime}",
                    current_regime=regime,
                    current_vol_tier=window_vol_tier,
                    model_quality_good=model_quality_good,
                )
            
            # 2. Entry window no longer allowed
            if not window_allowed:
                return RecheckResult(
                    intent_id=record.intent_id,
                    ticker=record.ticker,
                    action="cancel",
                    reason=f"window_not_allowed:{window_reason_value}",
                    current_regime=regime,
                    current_vol_tier=window_vol_tier,
                    model_quality_good=model_quality_good,
                )
            
            # 3. Model quality degraded and order was Tier A.  Only fires on
            # *measured* bad quality (model_quality_good is False); None means
            # the stores lack enough resolved samples to judge.
            if record.risk_tier == "A" and model_quality_good is False:
                return RecheckResult(
                    intent_id=record.intent_id,
                    ticker=record.ticker,
                    action="cancel",
                    reason="model_quality_degraded",
                    current_regime=regime,
                    current_vol_tier=window_vol_tier,
                    model_quality_good=model_quality_good,
                )
            
            # 4. Pre-expiry cancel rule: cancel resting orders near settlement
            # 2026-11-06: lane-scoped floor.  pinned_fav maker entries are
            # admitted inside the generic 120s floor by design — the lane's
            # converged-favorite cohort settles at expiry, so a fill inside
            # its window is the intended terminal, not a stranded position.
            # Cancelling them at 120s guaranteed the lane's 90-180s entries
            # could never rest long enough to fill.  Their floor is
            # MERID_PRE_EXPIRY_CANCEL_MIN_S_PINNED_FAV (default 45s, safely
            # above the 30s final-minute entry cutoff); every other lane
            # keeps the generic 120s bound.
            _pre_expiry_min = PRE_EXPIRY_CANCEL_THRESHOLD_MIN
            if (record.decision_lane or "") == "pinned_fav":
                try:
                    _pre_expiry_min = float(
                        os.environ.get(
                            "MERID_PRE_EXPIRY_CANCEL_MIN_S_PINNED_FAV", "45"
                        )
                    ) / 60.0
                except (TypeError, ValueError):
                    _pre_expiry_min = PRE_EXPIRY_CANCEL_THRESHOLD_MIN
            elif (record.decision_lane or "") == "late_edge_probe":
                # 2026-11-13: same lane-scoped floor as pinned_fav — probe
                # entries are admitted inside the generic 120s bound by
                # design (TTE window 60-120s), so the generic 120s cancel
                # would kill every resting probe order before it could
                # fill.  Their floor is
                # MERID_PRE_EXPIRY_CANCEL_MIN_S_LATE_EDGE_PROBE (default
                # 45s, safely above the 30s final-minute entry cutoff).
                try:
                    _pre_expiry_min = float(
                        os.environ.get(
                            "MERID_PRE_EXPIRY_CANCEL_MIN_S_LATE_EDGE_PROBE",
                            "45",
                        )
                    ) / 60.0
                except (TypeError, ValueError):
                    _pre_expiry_min = PRE_EXPIRY_CANCEL_THRESHOLD_MIN
            if minutes_to_expiry is not None and minutes_to_expiry < _pre_expiry_min:
                logger.warning(
                    "[RESTING-CANCEL-BEFORE-EXPIRY] ticker=%s kalshi_order_id=%s tte=%.1fmin < %.2fmin - cancelling resting order",
                    record.ticker, record.kalshi_order_id, minutes_to_expiry, _pre_expiry_min
                )
                return RecheckResult(
                    intent_id=record.intent_id,
                    ticker=record.ticker,
                    action="cancel",
                    reason=f"pre_expiry_cancel:{minutes_to_expiry:.1f}min",
                    current_regime=regime,
                    current_vol_tier=window_vol_tier,
                    model_quality_good=model_quality_good,
                )
            
            # 4. Max hold time exceeded
            elapsed_seconds = (now - record.created_at).total_seconds()
            if elapsed_seconds > record.max_hold_seconds:
                return RecheckResult(
                    intent_id=record.intent_id,
                    ticker=record.ticker,
                    action="cancel",
                    reason="max_hold_time_exceeded",
                    current_regime=regime,
                    current_vol_tier=window_vol_tier,
                    model_quality_good=model_quality_good,
                )

            # 4b. Toxic-fill cancel (2026-10-02): a resting entry whose limit is
            # at or through the *side-aware mid* is offering a stale price —
            # fills there are adversely selected (the 2026-10-02 audit found
            # entries filled mid-crash with -2.5..-9.5c 30s markouts).  Cancel
            # when the fresh mid has crossed the limit against the order.
            # Exit orders are exempted above; a missing/stale book keeps the
            # order rather than cancelling on bad data.  Kill switch:
            # MERID_RESTING_TOXIC_MID_CANCEL=0.
            try:
                import os as _os
                if _os.environ.get("MERID_RESTING_TOXIC_MID_CANCEL", "1").strip().lower() in ("1", "true", "yes"):
                    from merid.event_venues.kalshi.market_state import (
                        get_kalshi_market_state_store,
                    )
                    _tox_store = get_kalshi_market_state_store()
                    _tox_state = _tox_store.get(record.ticker) if _tox_store else None
                    if _tox_state is not None:
                        _yb = getattr(_tox_state, "best_bid_cents", None)
                        _ya = getattr(_tox_state, "best_ask_cents", None)
                        _updated = (
                            getattr(_tox_state, "book_updated_ts", None)
                            or getattr(_tox_state, "last_book_update_ts", None)
                        )
                        _book_age_ms = None
                        if isinstance(_updated, (int, float)) and _updated > 0:
                            # 2026-11-23: book_updated_ts is dual-domain —
                            # monotonic on the WS path
                            # (last_book_update_ts = time.monotonic() - age)
                            # but wall-clock where order_router/market_state
                            # fallbacks stamp time.time().  Mirror
                            # UnifiedMarketState.book_age_s: epoch-magnitude
                            # values compare against time.time(), else
                            # monotonic.  The old monotonic-only subtraction
                            # yielded max(0, negative) = 0 for wall-clock
                            # stamps — silently disabling the freshness bound.
                            if float(_updated) > 1e9:
                                _book_age_ms = max(
                                    0, int((time.time() - float(_updated)) * 1000)
                                )
                            else:
                                _book_age_ms = max(
                                    0, int((time.monotonic() - float(_updated)) * 1000)
                                )
                        _max_age_ms = float(
                            _os.environ.get("MERID_RESTING_TOXIC_MID_MAX_AGE_MS", "10000")
                        )
                        if (
                            _yb is not None and _ya is not None
                            and 0 < float(_yb) < 100 and 0 < float(_ya) < 100
                            and _book_age_ms is not None
                            and _book_age_ms <= _max_age_ms
                        ):
                            _side = (record.side or "").upper()
                            _act = (record.action or "").upper()
                            _is_buy = "BUY" in _act or "BUY" in _side
                            _is_no = "NO" in _side
                            _yes_mid = (float(_yb) + float(_ya)) / 2.0
                            _side_mid = 100.0 - _yes_mid if _is_no else _yes_mid
                            _lim = float(record.price_cents or 0)
                            # 2026-11-23: require a real adverse move, not
                            # equality.  ``mid <= limit`` fired on the very
                            # first recheck for any entry resting at the
                            # mid/bid (observed: BUY_NO@37c flagged
                            # toxic_mid_cross:mid=37.0<=limit=37 ~66ms after
                            # placement, cancel racing an already-filled
                            # order).  A mid AT the limit is fair value —
                            # the toxic case is the mid moving a full
                            # adverse tick THROUGH the limit.
                            _tox_slack = float(
                                _os.environ.get(
                                    "MERID_RESTING_TOXIC_MID_SLACK_CENTS", "1.0"
                                )
                            )
                            _buy_toxic, _sell_toxic = _toxic_mid_cross(
                                is_buy=_is_buy,
                                limit_cents=_lim,
                                side_mid=_side_mid,
                                slack_cents=_tox_slack,
                            )
                            # 2026-11-28 near-miss replay: the book-mid cross is
                            # a lagging spread-noise signal for 90-96c pinned-fav
                            # favorites — the lane's fills flagged toxic went
                            # 40W/2L over 11-26..28 (+144c naive settle-CF) and the
                            # venue cancel race lost 27/27 anyway, so realized
                            # behavior was already "fill".  The lane's adverse
                            # detector is the leading RTI-fade guard (4c below).
                            # Exempt pf -> telemetry only; rollback via
                            # MERID_RESTING_TOXIC_MID_PF_EXEMPT=0.
                            if (_buy_toxic or _sell_toxic) and (
                                (record.decision_lane or "") == "pinned_fav"
                                and _os.environ.get(
                                    "MERID_RESTING_TOXIC_MID_PF_EXEMPT", "1"
                                ).strip().lower() in ("1", "true", "yes")
                            ):
                                logger.info(
                                    "[RESTING-TOXIC-MID-PF-EXEMPT] kalshi_order_id=%s "
                                    "ticker=%s side=%s limit=%dc side_mid=%.1fc — "
                                    "pf lane exempt from book-mid toxic cancel",
                                    record.kalshi_order_id, record.ticker,
                                    record.side, _lim, _side_mid,
                                )
                                _buy_toxic = _sell_toxic = False
                            if _buy_toxic:
                                logger.warning(
                                    "[RESTING-TOXIC-MID-CANCEL] kalshi_order_id=%s ticker=%s "
                                    "side=%s limit=%dc side_mid=%.1fc - mid crossed limit, "
                                    "cancelling stale-price entry",
                                    record.kalshi_order_id, record.ticker,
                                    record.side, _lim, _side_mid,
                                )
                                return RecheckResult(
                                    intent_id=record.intent_id,
                                    ticker=record.ticker,
                                    action="cancel",
                                    reason=f"toxic_mid_cross:mid={_side_mid:.1f}<=limit={_lim}",
                                    current_regime=regime,
                                    current_vol_tier=window_vol_tier,
                                    model_quality_good=model_quality_good,
                                )
                            if _sell_toxic:
                                logger.warning(
                                    "[RESTING-TOXIC-MID-CANCEL] kalshi_order_id=%s ticker=%s "
                                    "side=%s limit=%dc side_mid=%.1fc - mid crossed limit, "
                                    "cancelling stale-price entry",
                                    record.kalshi_order_id, record.ticker,
                                    record.side, _lim, _side_mid,
                                )
                                return RecheckResult(
                                    intent_id=record.intent_id,
                                    ticker=record.ticker,
                                    action="cancel",
                                    reason=f"toxic_mid_cross:mid={_side_mid:.1f}>=limit={_lim}",
                                    current_regime=regime,
                                    current_vol_tier=window_vol_tier,
                                    model_quality_good=model_quality_good,
                                )
            except Exception as _tox_exc:
                logger.debug(
                    "[RESTING_ORDER_MONITOR] toxic-mid check failed for %s: %s",
                    record.kalshi_order_id, _tox_exc,
                )

            # 4c. pinned_fav RTI-fade cancel (2026-11-27): the lane's realized
            # losses cluster on resting fills into an active underlying fade —
            # the Kalshi book lags CF-RTI by seconds, so the toxic-mid rule
            # (which needs the mid to break the limit first) fires too late.
            # The settlement-index fast leg leads: cancel the resting pf bid
            # when it moves against the held side beyond
            # MERID_RESTING_PF_FADE_BP.  Mode MERID_RESTING_PF_FADE_MODE =
            # off|shadow|enforce (default shadow until calibrated).
            if (record.decision_lane or "") == "pinned_fav":
                try:
                    import os as _os_pf
                    _pf_mode = _os_pf.environ.get(
                        "MERID_RESTING_PF_FADE_MODE", "shadow"
                    ).strip().lower()
                    if _pf_mode not in ("off", "0", "false", "no"):
                        from merid.prediction.directional_regime import (
                            pinned_fav_fade_return as _pf_fade_ret,
                            resting_pf_fade_bp as _pf_fade_bp_fn,
                        )
                        _pf_asset = (record.asset or "").strip().upper()
                        if not _pf_asset and record.ticker:
                            import re as _re_pf
                            _m_pf = _re_pf.match(
                                r"KX([A-Z]+?)15M", (record.ticker or "").upper()
                            )
                            if _m_pf:
                                _pf_asset = _m_pf.group(1)
                        _pf_side = (
                            (record.side or "") + " " + (record.action or "")
                        ).lower()
                        # pf emits buy-side entries only; anything else keeps
                        # the order (fail-open) rather than guessing direction.
                        _pf_is_buy = "buy" in _pf_side
                        if _pf_asset and _pf_is_buy:
                            _adv = _pf_fade_ret(_pf_asset, record.side or "")
                            _thr = _pf_fade_bp_fn() / 10000.0
                            if (
                                _adv is not None
                                and _thr > 0.0
                                and _adv >= _thr
                            ):
                                _det = (
                                    f"pf_rti_fade:adv_ret={_adv:+.5f}"
                                    f">=thr={_thr:.5f}:asset={_pf_asset}"
                                )
                                if _pf_mode in ("enforce", "1", "true", "yes", "on"):
                                    logger.warning(
                                        "[RESTING-PF-FADE-CANCEL] kalshi_order_id=%s "
                                        "ticker=%s side=%s limit=%dc %s — RTI fast leg "
                                        "adverse, cancelling resting pf entry",
                                        record.kalshi_order_id, record.ticker,
                                        record.side, record.price_cents, _det,
                                    )
                                    return RecheckResult(
                                        intent_id=record.intent_id,
                                        ticker=record.ticker,
                                        action="cancel",
                                        reason=_det,
                                        current_regime=regime,
                                        current_vol_tier=window_vol_tier,
                                        model_quality_good=model_quality_good,
                                    )
                                logger.info(
                                    "[RESTING-PF-FADE-SHADOW] kalshi_order_id=%s "
                                    "ticker=%s side=%s limit=%dc %s — would cancel "
                                    "(mode=shadow)",
                                    record.kalshi_order_id, record.ticker,
                                    record.side, record.price_cents, _det,
                                )
                except Exception as _pf_exc:
                    logger.debug(
                        "[RESTING_ORDER_MONITOR] pf-fade check failed for %s: %s",
                        record.kalshi_order_id, _pf_exc,
                    )

            # 5. Market order fallback check (NEW)
            if self._fallback_enabled and self._fallback_engine and _FALLBACK_AVAILABLE:
                try:
                    from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
                    market_state_store = get_kalshi_market_state_store()
                    market_state = market_state_store.get(record.ticker) if market_state_store else None
                    
                    fallback_decision = self._fallback_engine.evaluate_fallback(record, market_state)
                    
                    if fallback_decision.should_fallback:
                        logger.info(
                            "[RESTING_ORDER_MONITOR] Market order fallback triggered: kalshi_order_id=%s "
                            "ticker=%s reason=%s",
                            record.kalshi_order_id, record.ticker, fallback_decision.reason
                        )
                        # Execute fallback asynchronously (don't block recheck loop)
                        asyncio.create_task(self._execute_fallback_async(fallback_decision))
                        
                        # Unregister order (will be replaced by market order)
                        return RecheckResult(
                            intent_id=record.intent_id,
                            ticker=record.ticker,
                            action="cancel",
                            reason=f"market_order_fallback:{fallback_decision.reason}",
                            current_regime=regime,
                            current_vol_tier=window_vol_tier,
                            model_quality_good=model_quality_good,
                        )
                except Exception as e:
                    logger.error(f"[RESTING_ORDER_MONITOR] Fallback evaluation failed: {e}")

            # 6. Bounded chase requote (2026-10-27): a resting buy whose
            # side-aware ask has drifted >= trigger cents above its limit has
            # near-zero fill probability — the queue at our level will never
            # deplete to us.  Per Kalshi amend semantics a price change
            # forfeits queue position (identical cost to cancel/replace), so
            # research (Moallemi/Yuan queue-value; HFT limit/market switching)
            # says amend ONLY when the fill-probability gain dominates the
            # lost queue value: gap must clear MERID_RESTING_REPRICE_TRIGGER_
            # CENTS, the order must have rested >= min-age (queue needs time
            # to work), and cool >= cooldown since the last amend.  The new
            # price = min(side_ask-1, reprice_cap) is strictly passive by
            # construction and stays inside the admission-time economic cap —
            # the EV contract stamped at registration bounds how far a chase
            # may go; the monitor never re-derives EV itself.  Buys only
            # (sells on entries do not exist; exits are exempted above).
            try:
                import os as _os2
                if _os2.environ.get("MERID_RESTING_REPRICE_ENABLED", "1").strip().lower() in ("1", "true", "yes"):
                    _lim = float(record.price_cents or 0)
                    _act = (record.action or "").lower()
                    _is_buy = "buy" in _act
                    _cap = record.reprice_cap_cents
                    if (
                        _is_buy
                        and _lim > 0
                        and _cap is not None
                        and float(_cap) > _lim
                    ):
                        _trigger = float(_os2.environ.get("MERID_RESTING_REPRICE_TRIGGER_CENTS", "3"))
                        _max_n = int(_os2.environ.get("MERID_RESTING_REPRICE_MAX", "2"))
                        _min_age_s = float(_os2.environ.get("MERID_RESTING_REPRICE_MIN_AGE_S", "15"))
                        _cooldown_s = float(_os2.environ.get("MERID_RESTING_REPRICE_COOLDOWN_S", "25"))
                        _min_tte_s = float(_os2.environ.get("MERID_RESTING_REPRICE_MIN_TTE_S", "240"))
                        _ceil = int(_os2.environ.get("MERID_RESTING_REPRICE_MAX_CENTS", "98"))
                        _age_s = (now - record.created_at).total_seconds() if record.created_at else 0.0
                        _tte_s = (
                            (minutes_to_expiry * 60.0)
                            if minutes_to_expiry is not None else None
                        )
                        _mono = time.monotonic()
                        _since_last = (
                            (_mono - record.last_reprice_monotonic)
                            if record.last_reprice_monotonic is not None else None
                        )
                        if (
                            record.reprice_count < _max_n
                            and _age_s >= _min_age_s
                            and (_since_last is None or _since_last >= _cooldown_s)
                            and (_tte_s is None or _tte_s >= _min_tte_s)
                        ):
                            from merid.event_venues.kalshi.market_state import (
                                get_kalshi_market_state_store,
                            )
                            _rq_store = get_kalshi_market_state_store()
                            _rq_state = _rq_store.get(record.ticker) if _rq_store else None
                            if _rq_state is not None:
                                _yb = getattr(_rq_state, "best_bid_cents", None)
                                _ya = getattr(_rq_state, "best_ask_cents", None)
                                _upd = (
                                    getattr(_rq_state, "book_updated_ts", None)
                                    or getattr(_rq_state, "last_book_update_ts", None)
                                )
                                _age_ms = (
                                    max(0, int((_mono - float(_upd)) * 1000))
                                    if isinstance(_upd, (int, float)) and _upd > 0
                                    else None
                                )
                                _max_age_ms = float(
                                    _os2.environ.get("MERID_RESTING_TOXIC_MID_MAX_AGE_MS", "10000")
                                )
                                if (
                                    _yb is not None and _ya is not None
                                    and 0 < float(_yb) < 100 and 0 < float(_ya) < 100
                                    and _age_ms is not None and _age_ms <= _max_age_ms
                                ):
                                    _is_no = "no" in (record.side or "").lower()
                                    # Side-aware ask: a NO buyer's ask is
                                    # 100 - yes_bid.
                                    if _is_no:
                                        from merid.event_venues.kalshi.binary_price_space import yes_to_no_price
                                        _side_ask = float(yes_to_no_price(_yb))
                                    else:
                                        _side_ask = float(_ya)
                                    _gap = _side_ask - _lim
                                    if _gap >= _trigger:
                                        _new_px = _passive_chase_price_cents(
                                            side_ask_cents=_side_ask,
                                            cap_cents=float(_cap),
                                            ceiling_cents=float(_ceil),
                                            ticker=record.ticker,
                                        )
                                        if _new_px is not None and _new_px > _lim and _new_px < _side_ask:
                                            # 2026-11-06: emit the economics
                                            # that authorized the chase — cap
                                            # decomposition + recomputed edge
                                            # at the new price under the
                                            # ADMISSION probability (the
                                            # monitor does not re-run the
                                            # model; labeled as such).
                                            _cap_src = (
                                                "economic_cap"
                                                if record.economic_cap_cents is not None
                                                and abs(float(record.economic_cap_cents) - float(_cap)) < 0.00001
                                                else (
                                                    "lane_band_hi"
                                                    if record.lane_band_hi_cents is not None
                                                    and abs(float(record.lane_band_hi_cents) - float(_cap)) < 0.00001
                                                    else (
                                                        "global_ceil"
                                                        if record.global_ceil_cents is not None
                                                        and float(record.global_ceil_cents) == float(_cap)
                                                        else "unknown"
                                                    )
                                                )
                                            )
                                            _edge_new_c = (
                                                round(
                                                    float(record.admission_p_selected) * 100.0
                                                    - float(_new_px), 2
                                                )
                                                if record.admission_p_selected is not None
                                                else None
                                            )
                                            logger.info(
                                                "[RESTING-ORDER-CHASE] kalshi_order_id=%s ticker=%s "
                                                "side=%s limit=%sc -> %sc side_ask=%sc gap=%sc "
                                                "cap=%sc cap_src=%s cap_decomp=econ:%s/band:%s/ceil:%s "
                                                "edge_at_new_px_admission_p=%sc auth=%s model_revalidated=%s "
                                                "age=%.1fs reprice#%d lane=%s",
                                                record.kalshi_order_id, record.ticker,
                                                record.side, _lim, _new_px, _side_ask, _gap,
                                                float(_cap), _cap_src,
                                                record.economic_cap_cents,
                                                record.lane_band_hi_cents,
                                                record.global_ceil_cents,
                                                _edge_new_c,
                                                "admission_economic_cap",
                                                False,
                                                _age_s, record.reprice_count + 1,
                                                record.decision_lane or "?",
                                            )
                                            return RecheckResult(
                                                intent_id=record.intent_id,
                                                ticker=record.ticker,
                                                action="adjust",
                                                reason=(
                                                    f"chase_requote:limit={_lim}->new={_new_px}:"
                                                    f"side_ask={_side_ask:.1f}:gap={_gap:.1f}:cap={int(_cap)}"
                                                    f":cap_src={_cap_src}:edge_new_c={_edge_new_c}"
                                                    f":auth=admission_economic_cap:model_revalidated=false"
                                                ),
                                                current_regime=regime,
                                                current_vol_tier=window_vol_tier,
                                                model_quality_good=model_quality_good,
                                                new_price_cents=_new_px,
                                            )
            except Exception as _rq_exc:
                logger.debug(
                    "[RESTING_ORDER_MONITOR] chase-requote check failed for %s: %s",
                    record.kalshi_order_id, _rq_exc,
                )

            # Keep the order
            return RecheckResult(
                intent_id=record.intent_id,
                ticker=record.ticker,
                action="keep",
                reason="still_valid",
                current_regime=regime,
                current_vol_tier=window_vol_tier,
                model_quality_good=model_quality_good,
            )
            
        except Exception as e:
            logger.error(f"[RESTING_ORDER_MONITOR] Re-check failed for {record.intent_id}: {e}")
            # On error, keep order to avoid spurious cancellations
            return RecheckResult(
                intent_id=record.intent_id,
                ticker=record.ticker,
                action="keep",
                reason="recheck_error",
            )
    
    async def _sync_order_status(self, record: RestingOrderRecord) -> bool:
        """Sync order status from Kalshi portfolio endpoint.
        
        This is the source of truth for order state - no state is inferred from intents.
        
        Args:
            record: RestingOrderRecord to sync
        
        Returns:
            True if order should be removed (terminal status), False otherwise
        """
        try:
            from merid.event_venues.kalshi.client import get_kalshi_client
            
            client = get_kalshi_client()
            result = await client.get_order_result(record.kalshi_order_id, record.ticker)
            
            # Handle "no data" case - order may be gone or never existed
            if not result.success or not result.data:
                record.missing_data_count += 1
                logger.warning(
                    f"[RESTING_ORDER_MONITOR] No order data for {record.kalshi_order_id} "
                    f"(missing_count={record.missing_data_count}) - treating as non-terminal for now"
                )
                # Repeated empty or failed lookups do not prove the order is dead.
                if record.missing_data_count >= 3:
                    logger.error(
                        f"[RESTING_ORDER_MONITOR] Order {record.kalshi_order_id} has {record.missing_data_count} "
                        f"consecutive missing data responses - retaining order, manual reconciliation needed"
                    )
                return False
            
            # Reset missing data counter on successful data fetch
            record.missing_data_count = 0
            
            # CRITICAL FIX (2026-07-31): result.data is a PlacedOrder object, not a dict
            # Access attributes directly instead of using .get()
            order_data = result.data
            raw_status = order_data.status if order_data else ""
            try:
                remaining = Decimal(str(order_data.remaining_size))
                _remaining_cc = remaining * Decimal("100")
                if not remaining.is_finite() or remaining < 0:
                    raise ValueError("invalid remaining quantity")
                if _remaining_cc != _remaining_cc.to_integral_value():
                    logger.error(
                        "[RESTING_ORDER_MONITOR] Sub-centi remainder %s for %s "
                        "cannot be tracked safely; retaining order for reconciliation",
                        remaining, record.kalshi_order_id,
                    )
                    return False
                remaining_size = float(remaining)
            except (InvalidOperation, TypeError, ValueError):
                logger.error(
                    "[RESTING_ORDER_MONITOR] Missing or invalid remaining quantity for %s; "
                    "retaining order for reconciliation", record.kalshi_order_id,
                )
                return False
            
            # Normalize status to internal vocabulary
            status = _normalize_status(raw_status)
            if status in TERMINAL_STATUSES:
                try:
                    filled = Decimal(str(getattr(order_data, "filled_size", None)))
                    cc = filled * 100
                    if not filled.is_finite() or filled < 0 or cc != cc.to_integral_value():
                        raise ValueError("invalid filled quantity")
                    record.terminal_fill_evidence_source = "venue"
                except (InvalidOperation, TypeError, ValueError):
                    logger.error(
                        "[RESTING_ORDER_MONITOR] Terminal order %s has missing or invalid "
                        "fill evidence; retaining order for reconciliation",
                        record.kalshi_order_id,
                    )
                    return False
            
            old_status = record.status
            record.status = status
            record.last_sync_at = datetime.utcnow()
            
            # Always keep remaining_size in sync (even for all-at-once fills)
            record_remaining_before = record.remaining_size
            record.remaining_size = remaining_size

            # Cross-check the trusted fills ledger: Kalshi's order-status
            # endpoint can lag a real fill by several seconds (KXSOL15M-
            # 26OCT251445-45, 2026-10-25: http_poller ingested the 100cc fill
            # at 18:37:58 while GET /orders still returned remaining=1,
            # filled=0 at 18:38:02 and 18:38:07).  Authoritative ledger fills
            # are strictly better evidence than the lagging REST snapshot:
            # take the max so a stale poll can never un-report a fill.
            _ledger_filled = 0.0
            try:
                from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
                _oid = str(record.kalshi_order_id or "")
                _coids = {
                    str(record.client_order_id or ""),
                    str(record.wire_client_order_id or ""),
                } - {""}
                _ledger_cc = 0.0
                for _f in get_fills_ledger().get_canonical_fills(
                    market_ticker=record.ticker
                ).authoritative:
                    if str(getattr(_f, "order_id", "") or "") == _oid or (
                        str(getattr(_f, "client_order_id", "") or "") in _coids
                    ):
                        _ledger_cc += float(getattr(_f, "quantity_cc", 0) or 0)
                _ledger_filled = _ledger_cc / 100.0
            except Exception:
                _ledger_filled = 0.0

            # Update filled_size (cumulative filled amount).  Prefer the
            # venue's authoritative fill_count: a canceled order reports
            # remaining_count=0 for an unfilled remainder, so deriving
            # original-remaining would fabricate a full fill on every
            # venue-terminal cancel - and (worse) suppress the
            # _release_entry_dedupe_for_terminal call below, leaving the
            # (ticker, contract) idempotency record stuck "submitted" for
            # its 900s TTL after an unfilled expiry.
            _venue_filled_raw = getattr(order_data, "filled_size", None)
            try:
                _venue_filled = (
                    float(_venue_filled_raw)
                    if _venue_filled_raw is not None and str(_venue_filled_raw) != ""
                    else None
                )
            except Exception:
                _venue_filled = None
            if _venue_filled is not None:
                record.filled_size = max(_venue_filled, _ledger_filled)
            elif _ledger_filled > 0:
                record.filled_size = _ledger_filled
            else:
                record.filled_size = record.original_size - remaining_size

            # If the ledger shows the order (fully) filled while the venue
            # snapshot still reports it resting, trust the ledger: collapse
            # the remainder and treat as terminal-filled now instead of
            # narrating a phantom live order (and sending a spurious cancel)
            # for another poll cycle.
            if _ledger_filled > 0:
                _eff_remaining = max(
                    0.0, float(record.original_size or 0) - _ledger_filled
                )
                if _eff_remaining < remaining_size:
                    remaining_size = _eff_remaining
                    record.remaining_size = remaining_size
                    if _eff_remaining <= 0 and status in RESTING_STATUSES:
                        status = "filled"
                        record.status = status

            if status in RESTING_STATUSES and remaining_size == 0:
                record.remaining_size = record_remaining_before
                logger.warning(
                    "[RESTING_ORDER_MONITOR] Working order %s reports zero remaining; "
                    "retaining prior remainder until reconciled", record.kalshi_order_id,
                )
                return False
            
            # Partial fill detection
            if remaining_size > 0 and record_remaining_before > remaining_size:
                fill_amount = record_remaining_before - remaining_size
                logger.info(
                    f"[RESTING_ORDER_MONITOR] Partial fill: kalshi_order_id={record.kalshi_order_id} "
                    f"ticker={record.ticker} filled={fill_amount} remaining={remaining_size} "
                    f"total_filled={record.filled_size}/{record.original_size}"
                )
                # Emit resting_order_partially_filled event to venue event stream
                logger.info(
                    f"[EVENT] resting_order_partially_filled | kalshi_order_id={record.kalshi_order_id} "
                    f"ticker={record.ticker} fill_amount={fill_amount} remaining={remaining_size} "
                    f"total_filled={record.filled_size}/{record.original_size}"
                )
                _emit_resting_lifecycle(
                    "RESTING_ORDER_PARTIAL_FILL", record,
                    trigger="venue_remaining_decrease", fill_amount=fill_amount,
                )
            
            # Zero remaining alone does not prove a working order is terminal.
            if status in TERMINAL_STATUSES:
                logger.info(
                    f"[RESTING_ORDER_MONITOR] Order terminal: kalshi_order_id={record.kalshi_order_id} "
                    f"status={status} remaining_size={remaining_size} - removing from monitor"
                )
                # Emit filled/canceled/expired/rejected event based on status
                _terminal_event = "RESTING_ORDER_RECONCILED"
                if status == "filled":
                    _terminal_event = "RESTING_ORDER_FILLED"
                    logger.info(
                        f"[EVENT] resting_order_filled | kalshi_order_id={record.kalshi_order_id} "
                        f"ticker={record.ticker} remaining_size={remaining_size}"
                    )
                elif status == "canceled":
                    logger.info(
                        f"[EVENT] resting_order_canceled | kalshi_order_id={record.kalshi_order_id} "
                        f"ticker={record.ticker} remaining_size={remaining_size}"
                    )
                elif status == "expired":
                    _terminal_event = "RESTING_ORDER_EXPIRED_VENUE"
                    logger.info(
                        f"[EVENT] resting_order_expired | kalshi_order_id={record.kalshi_order_id} "
                        f"ticker={record.ticker} remaining_size={remaining_size}"
                    )
                elif status == "rejected":
                    logger.info(
                        f"[EVENT] resting_order_rejected | kalshi_order_id={record.kalshi_order_id} "
                        f"ticker={record.ticker} remaining_size={remaining_size}"
                    )
                _emit_resting_lifecycle(
                    _terminal_event, record,
                    trigger="venue_terminal_status",
                    terminal_state=status,
                    old_status=old_status,
                )
                # 2026-10-05: a venue-authoritative terminal status on an ENTRY
                # order with no fills must release the canonical (ticker,
                # contract) idempotency record.  Without this the record stayed
                # "submitted" for its 900s TTL and every re-entry intent in the
                # window raised duplicate_entry - one-shot-per-window despite
                # the venue having freed the slot.
                if (
                    status in ("canceled", "expired", "rejected")
                    and record.kalshi_order_id not in self._exit_states
                ):
                    self._release_entry_dedupe_for_terminal(record, status)
                return True
            
            # Check expiration discrepancy - check all resting statuses, not just "open"
            if record.order_expiration_ts:
                now = int(datetime.utcnow().timestamp())
                if now >= record.order_expiration_ts and status in RESTING_STATUSES:
                    logger.error(
                        f"[RESTING_ORDER_MONITOR] EXPIRATION DISCREPANCY: kalshi_order_id={record.kalshi_order_id} "
                        f"should be expired but status={status} - manual reconciliation needed"
                    )
                    # Trigger manual reconciliation alert
                    logger.warning(
                        f"[ALERT] manual_reconciliation_needed | kalshi_order_id={record.kalshi_order_id} "
                        f"ticker={record.ticker} status={status} expiration_ts={record.order_expiration_ts} "
                        f"now={now} - expiration discrepancy detected"
                    )
            
            self._poll_count += 1
            return False
            
        except Exception as e:
            logger.error(f"[RESTING_ORDER_MONITOR] Failed to sync order status for {record.kalshi_order_id}: {e}")
            return False
    
    async def _poll_all_orders(self) -> None:
        """Poll all resting orders from Kalshi portfolio endpoint.
        
        Uses round-robin polling with backpressure to avoid rate limits.
        """
        if not self._resting_orders:
            logger.debug("[RESTING_ORDER_MONITOR] No orders to poll")
            return
        
        logger.info(f"[RESTING_ORDER_MONITOR] Polling {len(self._resting_orders)} orders from portfolio")
        
        orders_to_remove = []
        for kalshi_order_id, record in list(self._resting_orders.items()):
            should_remove = await self._sync_order_status(record)
            if should_remove:
                orders_to_remove.append(kalshi_order_id)
        
        # Remove terminal orders
        for kalshi_order_id in orders_to_remove:
            self.unregister_order(kalshi_order_id)

        logger.info(
            f"[RESTING_ORDER_MONITOR] Poll complete: {len(orders_to_remove)} removed, "
            f"{len(self._resting_orders)} still resting (total_polls={self._poll_count})"
        )
    
    async def _recheck_all_orders(self) -> List[RecheckResult]:
        """Re-check all registered resting orders against current signals.
        
        This is separate from portfolio polling - it checks if orders should be
        dynamically cancelled based on regime/volatility/model quality changes.
        
        Returns:
            List of RecheckResult for each order
        """
        results = []
        for record in list(self._resting_orders.values()):
            result = await self._recheck_order(record)
            results.append(result)

            # Durable recheck row for every order every cycle - a "keep" with no
            # row would be indistinguishable from a dead monitor loop.
            _recheck_event = "RESTING_ORDER_RECHECKED"
            if "toxic_mid" in (result.reason or ""):
                _recheck_event = "RESTING_ORDER_TOXIC_MID"
            elif "untrusted" in (result.reason or "") or "no_book" in (result.reason or ""):
                _recheck_event = "RESTING_ORDER_QUOTE_UNTRUSTED"
            elif "edge" in (result.reason or "") and result.action == "cancel":
                _recheck_event = "RESTING_ORDER_EDGE_DECAYED"
            _emit_resting_lifecycle(
                _recheck_event, record,
                recheck_action=result.action,
                trigger=result.reason,
                current_regime=getattr(result, "current_regime", None),
                model_quality_good=getattr(result, "model_quality_good", None),
            )

            if result.action == "cancel":
                self._cancel_count += 1
                logger.warning(
                    f"[RESTING_ORDER_MONITOR] Cancelling order: kalshi_order_id={record.kalshi_order_id} "
                    f"ticker={record.ticker} reason={result.reason}"
                )
                _emit_resting_lifecycle(
                    "RESTING_ORDER_CANCEL_REQUESTED", record, trigger=result.reason,
                )
                # Cancel the order on Kalshi.  cancel_order returns False on
                # a logical refusal (404 = already terminal, not found) — it
                # does not raise — so the result must be checked, not assumed.
                _cancel_ok = False
                try:
                    from merid.event_venues.kalshi.client import get_kalshi_client
                    client = get_kalshi_client()
                    _cancel_ok = bool(
                        await client.cancel_order(record.kalshi_order_id, record.ticker)
                    )
                except Exception as e:
                    logger.error(f"[RESTING_ORDER_MONITOR] Failed to cancel order {record.kalshi_order_id}: {e}")

                # A failed cancel is not evidence the order is gone.  Kalshi
                # cancel is not server-idempotent: a 404 means the order is
                # already terminal (filled/canceled/expired) OR unreachable,
                # and a cancel/fill race is decided in favor of the fill
                # (observed 2026-11-03: 404 treated as ack, order deregistered,
                # then it filled 2.24+1.76cc untracked).  Verify terminal state
                # before unregistering; keep a live/unknown order registered so
                # the next pass retries the cancel and fills stay attributed.
                if not _cancel_ok:
                    try:
                        _verify = await client.get_order(
                            record.kalshi_order_id, record.ticker
                        )
                        _ostatus = (getattr(_verify, "status", None) or "").lower()
                    except Exception:
                        _ostatus = ""
                    if _ostatus in ("canceled", "expired", "filled"):
                        _emit_resting_lifecycle(
                            "RESTING_ORDER_CANCEL_FAILED_TERMINAL",
                            record, trigger=result.reason, verified_status=_ostatus,
                        )
                        _terminal_evidence_ok = await self._refresh_terminal_fill_evidence(record)
                        if not _terminal_evidence_ok:
                            logger.critical(
                                "[RESTING_ORDER_MONITOR] Terminal cancel evidence unavailable; "
                                "keeping order registered for reconciliation: %s",
                                record.kalshi_order_id,
                            )
                        else:
                            self.unregister_order(record.kalshi_order_id)
                            # 2026-11-21: same dedupe-release gap as the ack path —
                            # once unregistered the venue-terminal poll can no
                            # longer observe this order, so an unfilled canceled/
                            # expired ENTRY must free its (ticker, contract)
                            # idempotency record here or re-entries die as
                            # duplicate_entry for the rest of the window.
                            if (
                                _ostatus in ("canceled", "expired")
                                and record.kalshi_order_id not in self._exit_states
                            ):
                                self._release_entry_dedupe_for_terminal(record, _ostatus)
                    else:
                        _emit_resting_lifecycle(
                            "RESTING_ORDER_CANCEL_FAILED",
                            record, trigger=result.reason, verified_status=_ostatus or "unknown",
                        )
                        logger.warning(
                            "[RESTING_ORDER_MONITOR] Cancel unverified — keeping order "
                            "registered: kalshi_order_id=%s ticker=%s status=%s",
                            record.kalshi_order_id, record.ticker, _ostatus or "unknown",
                        )
                else:
                    _emit_resting_lifecycle(
                        "RESTING_ORDER_CANCEL_ACKNOWLEDGED", record, trigger=result.reason,
                    )
                    # Refresh terminal fill evidence before local cleanup.  A
                    # successful cancel can still be a terminal partial because
                    # fills racing the cancel win over the cancel.
                    _terminal_evidence_ok = await self._refresh_terminal_fill_evidence(record)
                    if not _terminal_evidence_ok:
                        logger.critical(
                            "[RESTING_ORDER_MONITOR] Confirmed cancel lacks fill evidence; "
                            "keeping order registered for reconciliation: %s",
                            record.kalshi_order_id,
                        )
                    else:
                        # Unregister only after a confirmed cancel with authoritative
                        # zero/partial fill evidence.
                        self.unregister_order(record.kalshi_order_id)
                        # 2026-11-21: a confirmed cancel of an unfilled ENTRY order
                        # must release the canonical (ticker, contract)
                        # idempotency record.  The venue-terminal poll can no
                        # longer observe this order after unregister_order, so
                        # without this the record stayed "submitted" for its 900s
                        # TTL and every re-entry intent raised duplicate_entry
                        # for the remainder of the 15-min window (live:
                        # settlement_convergence BUY_YES@96c rejected ~90s after
                        # a toxic-mid cancel of the 53c bid, 2026-11-21).
                        # release_entry_idempotency() still refuses when the
                        # record shows has_execution, and the filled_size /
                        # _exit_states guards mirror the venue-terminal path.
                        if (
                            record.kalshi_order_id not in self._exit_states
                        ):
                            self._release_entry_dedupe_for_terminal(record, "canceled")
            elif result.action == "adjust" and result.new_price_cents:
                # Bounded chase requote: amend price in place via the Kalshi
                # amend endpoint (keeps order_id/intent lineage and fill
                # attribution; Kalshi forfeits queue position on a price
                # change — same cost as cancel/replace, without the
                # cancel/submit gap where neither order is live).  A
                # cancel/fill race surfaces as an amend error or a
                # validation failure; the order is kept and the next
                # portfolio poll reconciles the terminal state.
                _new_px = float(result.new_price_cents)
                _old_px = float(record.price_cents or 0)
                self._reprice_count += 1
                _amend_ok = False
                # A price-increasing chase also increases the worst-case cash
                # reserved by the pre-submit exposure slot.  Validate/install
                # that larger reservation before touching the venue; if it
                # cannot be reserved atomically, decline the chase.  The local
                # reservation is intentionally not rolled back on an amend
                # error because the venue mutation may be uncertain and the
                # higher value is the conservative bound.  Price decreases are
                # installed only after venue confirmation.
                _slot_reservation_error = None
                _slot_preupdated_upward = False
                _is_entry_buy = (
                    record.kalshi_order_id not in self._exit_states
                    and (record.action or "").lower() == "buy"
                )
                _slot_count = float(
                    record.original_size or record.remaining_size or 0.0
                )
                if _is_entry_buy and _new_px > _old_px:
                    if _slot_count <= 0:
                        _slot_reservation_error = "unknown_order_quantity"
                    else:
                        try:
                            from merid.risk.global_slot_allocator import get_global_slot_allocator

                            _slot_allocator = get_global_slot_allocator()
                            if record.slot_id:
                                _slot_ok, _slot_reject = _slot_allocator.update_slot_reservation(
                                    record.slot_id, _new_px, _slot_count,
                                )
                            else:
                                _slot_ok, _slot_reject = _slot_allocator.update_slot_reservation_by_ticker(
                                    record.ticker, _new_px, _slot_count,
                                )
                            if _slot_ok:
                                _slot_preupdated_upward = True
                            else:
                                _slot_reservation_error = _slot_reject
                        except Exception as _slot_exc:
                            _slot_reservation_error = str(_slot_exc)
                    if _slot_reservation_error is not None:
                        logger.critical(
                            "[RESTING-ORDER-CHASE-SLOT-VETO] order=%s ticker=%s %dc->%dc "
                            "count=%s reason=%s - declining price-increasing amend",
                            record.kalshi_order_id, record.ticker, _old_px, _new_px,
                            _slot_count, _slot_reservation_error,
                        )
                try:
                    if _slot_reservation_error is None:
                        from merid.event_venues.kalshi.client import get_kalshi_client
                        client = get_kalshi_client()
                        _is_no = "no" in (record.side or "").lower()
                        await client.amend_order_and_validate(
                            order_id=record.kalshi_order_id,
                            expected_ticker=record.ticker,
                            no_price=_new_px if _is_no else None,
                            yes_price=None if _is_no else _new_px,
                        )
                        _amend_ok = True
                except Exception as _amend_exc:
                    logger.warning(
                        "[RESTING-ORDER-CHASE] amend failed: kalshi_order_id=%s "
                        "ticker=%s %dc->%dc error=%s - keeping order, next poll reconciles",
                        record.kalshi_order_id, record.ticker,
                        _old_px, _new_px, _amend_exc,
                    )
                    _err_str = str(_amend_exc).lower()
                    if "404" in _err_str or "not found" in _err_str or "invalid_order" in _err_str:
                        try:
                            _verify = await client.get_order(
                                record.kalshi_order_id, record.ticker
                            )
                            _ostatus = (getattr(_verify, "status", None) or "").lower()
                        except Exception:
                            _ostatus = ""
                        if _ostatus in ("canceled", "expired", "filled", "executed"):
                            _emit_resting_lifecycle(
                                "RESTING_ORDER_CHASE_FAILED_TERMINAL",
                                record, trigger=result.reason, verified_status=_ostatus,
                            )
                            await self._refresh_terminal_fill_evidence(record)
                            self.unregister_order(record.kalshi_order_id)
                            if (
                                _ostatus in ("canceled", "expired")
                                and record.kalshi_order_id not in self._exit_states
                            ):
                                self._release_entry_dedupe_for_terminal(record, _ostatus)
                            logger.info(
                                "[RESTING-ORDER-CHASE] amend 404 verified terminal: kalshi_order_id=%s "
                                "ticker=%s status=%s - unregistered from chase",
                                record.kalshi_order_id, record.ticker, _ostatus,
                            )
                if _amend_ok:
                    if (
                        _is_entry_buy
                        and not _slot_preupdated_upward
                        and _slot_count > 0
                    ):
                        try:
                            from merid.risk.global_slot_allocator import get_global_slot_allocator

                            _slot_allocator = get_global_slot_allocator()
                            if record.slot_id:
                                _slot_ok, _slot_reject = _slot_allocator.update_slot_reservation(
                                    record.slot_id, _new_px, _slot_count,
                                )
                            else:
                                _slot_ok, _slot_reject = _slot_allocator.update_slot_reservation_by_ticker(
                                    record.ticker, _new_px, _slot_count,
                                )
                            if not _slot_ok:
                                logger.critical(
                                    "[RESTING-ORDER-CHASE-SLOT-UPDATE-FAILED] order=%s ticker=%s "
                                    "venue amend confirmed but slot update failed: %s",
                                    record.kalshi_order_id, record.ticker, _slot_reject,
                                )
                        except Exception as _slot_exc:
                            logger.critical(
                                "[RESTING-ORDER-CHASE-SLOT-UPDATE-FAILED] order=%s ticker=%s: %s",
                                record.kalshi_order_id, record.ticker, _slot_exc,
                            )
                    record.price_cents = _new_px
                    record.reprice_count += 1
                    record.last_reprice_monotonic = time.monotonic()
                    logger.info(
                        "[RESTING-ORDER-CHASE] amend acknowledged: kalshi_order_id=%s "
                        "ticker=%s side=%s %dc->%dc reprice#%d",
                        record.kalshi_order_id, record.ticker, record.side,
                        _old_px, _new_px, record.reprice_count,
                    )
                _emit_resting_lifecycle(
                    "RESTING_ORDER_REPRICED" if _amend_ok else "RESTING_ORDER_REPRICE_FAILED",
                    record,
                    trigger=result.reason,
                    old_price_cents=_old_px,
                    new_price_cents=_new_px,
                    reprice_count=record.reprice_count,
                    decision_lane=record.decision_lane or None,
                    # 2026-11-06: the chase is authorized solely by the fixed
                    # admission-time economic cap — the monitor does not
                    # re-run the model.  Stated explicitly so the durable
                    # record cannot be misread as fresh-EV revalidation.
                    reprice_authorization="admission_economic_cap",
                    model_revalidated=False,
                    edge_at_new_px_admission_p_cents=(
                        round(
                            float(record.admission_p_selected) * 100.0
                            - float(_new_px), 2
                        )
                        if record.admission_p_selected is not None else None
                    ),
                    reprice_cap_cents=record.reprice_cap_cents,
                    economic_cap_cents=record.economic_cap_cents,
                    lane_band_hi_cents=record.lane_band_hi_cents,
                    global_ceil_cents=record.global_ceil_cents,
                    admission_p_selected=record.admission_p_selected,
                )
            else:
                self._keep_count += 1

        return results
    
    async def _run_loop(self) -> None:
        """Main monitoring loop for signal-based re-checks.
        
        This is separate from portfolio polling - it checks if orders should be
        dynamically cancelled based on regime/volatility/model quality changes.
        """
        while self._running:
            try:
                logger.debug(
                    f"[RESTING_ORDER_MONITOR] Re-checking {len(self._resting_orders)} orders against signals"
                )
                results = await self._recheck_all_orders()
                
                cancel_count = sum(1 for r in results if r.action == "cancel")
                keep_count = sum(1 for r in results if r.action == "keep")
                
                logger.debug(
                    f"[RESTING_ORDER_MONITOR] Re-check complete: {cancel_count} cancelled, "
                    f"{keep_count} kept (total_cancelled={self._cancel_count}, total_kept={self._keep_count})"
                )
                
            except Exception as e:
                logger.error(f"[RESTING_ORDER_MONITOR] Re-check loop error: {e}")
            
            await asyncio.sleep(self.recheck_interval)
    
    async def _poll_loop(self) -> None:
        """Portfolio polling loop for status sync.
        
        This is the source of truth for order state - polls Kalshi's portfolio
        endpoints to detect fills, cancels, expirations, and partial fills.
        """
        while self._running:
            try:
                self._last_poll_time = datetime.utcnow()
                await self._poll_all_orders()
                self._poll_count += 1
                # Sweep released re-entry slots even when no orders rest - the
                # empty-registry early return must not strand completions.
                self._sweep_released_slots()
            except Exception as e:
                logger.error(f"[RESTING_ORDER_MONITOR] Poll loop error: {e}")

            await asyncio.sleep(self.poll_interval)
    
    async def start(self) -> None:
        """Start the resting order monitor.

        Starts both the portfolio polling loop and the signal re-check loop.
        Before starting the loops, reconciles local risk exposure with the venue
        and cancels stale resting orders so old GTC orders cannot block new IOC
        entries.
        """
        if self._running:
            logger.warning("[RESTING_ORDER_MONITOR] Already running")
            return

        # STARTUP RECONCILIATION: cancel stale resting orders and align local
        # exposure tracking with the venue before any new signals are handled.
        try:
            from merid.event_venues.kalshi.kalshi_risk import reconcile_unified_risk_with_venue
            recon_result = await reconcile_unified_risk_with_venue()
            logger.info(
                "[RESTING_ORDER_MONITOR] Startup reconciliation complete: "
                "canceled=%s quarantined=%s confirmed_open_notional=$%.2f",
                recon_result.get("canceled_order_ids", []),
                recon_result.get("quarantined_order_ids", []),
                recon_result.get("confirmed_open_notional_usd", 0.0),
            )
        except Exception as e:
            logger.error("[RESTING_ORDER_MONITOR] Startup reconciliation failed (proceeding): %s", e)

        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop())
        self._task = asyncio.create_task(self._run_loop())
        logger.info(
            f"[RESTING_ORDER_MONITOR] Started (poll_interval={self.poll_interval}s, "
            f"recheck_interval={self.recheck_interval}s)"
        )
    
    async def stop(self) -> None:
        """Stop the resting order monitor."""
        if not self._running:
            return
        
        self._running = False
        
        # Cancel both tasks
        for task in [self._task, self._poll_task]:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        
        self._task = None
        self._poll_task = None
        
        logger.info("[RESTING_ORDER_MONITOR] Stopped")
    
    def get_stats(self) -> Dict:
        """Get monitor statistics.
        
        Returns:
            Dict with current stats
        """
        return {
            "running": self._running,
            "resting_orders_count": len(self._resting_orders),
            "cancel_count": self._cancel_count,
            "keep_count": self._keep_count,
            "poll_count": self._poll_count,
            "reprice_count": self._reprice_count,
            "recheck_interval_seconds": self.recheck_interval,
            "poll_interval_seconds": self.poll_interval,
            "last_poll_time": self._last_poll_time,
            "orders_with_missing_data": self._count_orders_with_missing_data(),
        }
    
    def _count_orders_with_missing_data(self) -> int:
        """Count orders with missing_data_count exceeding threshold."""
        MISSING_DATA_THRESHOLD = 3  # Alert after 3 consecutive failures
        return sum(
            1 for order in self._resting_orders.values()
            if order.missing_data_count >= MISSING_DATA_THRESHOLD
        )
    
    def check_health(self) -> Dict:
        """Check health of the resting order monitor.
        
        Returns:
            Dict with health status and any issues found
        """
        issues = []
        
        # Check if poll loop is running
        if self._running:
            if self._last_poll_time:
                time_since_last_poll = (datetime.utcnow() - self._last_poll_time).total_seconds()
                # Alert if no poll in 2x the poll interval
                if time_since_last_poll > self.poll_interval * 2:
                    issues.append(
                        f"Poll loop stale: last poll {time_since_last_poll:.0f}s ago "
                        f">(threshold: {self.poll_interval * 2:.0f}s)"
                    )
            else:
                issues.append("Poll loop running but no polls recorded yet")
        else:
            issues.append("Poll loop not running")
        
        # Check for orders with excessive missing data
        missing_data_orders = self._count_orders_with_missing_data()
        if missing_data_orders > 0:
            issues.append(
                f"{missing_data_orders} orders with missing_data_count >= 3 "
                f"(portfolio polling failures)"
            )
        
        # Check for orders with consecutive sync failures
        sync_failure_orders = sum(
            1 for order in self._resting_orders.values()
            if order.consecutive_sync_failures >= 3
        )
        if sync_failure_orders > 0:
            issues.append(
                f"{sync_failure_orders} orders with consecutive_sync_failures >= 3"
            )
        
        healthy = len(issues) == 0
        
        if not healthy:
            for issue in issues:
                logger.error(f"[RESTING_ORDER_MONITOR_HEALTH] {issue}")
        
        return {
            "healthy": healthy,
            "issues": issues,
            "running": self._running,
            "resting_orders_count": len(self._resting_orders),
            "last_poll_time": self._last_poll_time,
        }

    # ── Exit Order Retry Logic (2026-07-29) ───────────────────────────────────────

    def register_exit_state(self, state: ExitOrderState) -> None:
        """Register an exit order state for active management.
        
        Args:
            state: ExitOrderState to track
        """
        self._exit_states[state.order_id] = state
        logger.info(
            f"[EXIT-RETRY] Registered exit state: order_id={state.order_id} asset={state.asset} "
            f"side={state.side} base_price={state.base_price_cents}c retries_left={state.retries_left}"
        )

    def update_exit_state(self, order_id: str, status: str) -> None:
        """Update exit order state based on order status change.
        
        Args:
            order_id: Kalshi order ID
            status: New status (filled, cancelled, rejected, etc.)
        """
        if order_id not in self._exit_states:
            return

        state = self._exit_states[order_id]
        state.last_action_ts = time.time()
        state.status = status

        logger.info(
            f"[EXIT-RETRY] Updated exit state: order_id={order_id} status={status}"
        )

        # Trigger retry logic for rejected orders
        if status == "rejected":
            self._schedule_exit_retry(state, reason="rejected")
        # Trigger timeout for resting orders
        elif status == "resting":
            self._schedule_exit_timeout(state)
        # Clean up terminal states
        elif status in ("filled", "cancelled", "gave_up"):
            logger.info(
                f"[EXIT-RETRY] Cleaning up terminal exit state: order_id={order_id} status={status}"
            )

    def _schedule_exit_retry(self, state: ExitOrderState, reason: str) -> None:
        """Schedule a retry for a rejected or timed-out exit order.
        
        Args:
            state: ExitOrderState to retry
            reason: Reason for retry (rejected, timeout, etc.)
        """
        if not self._exit_policy_enabled or state.retries_left <= 0:
            state.status = "gave_up"
            logger.warning(
                f"[EXIT-RETRY-GAVE-UP] order_id={state.order_id} asset={state.asset} "
                f"reason={reason} total_retries={state.total_retries}"
            )
            return

        # Compute new aggressiveness
        new_agg = min(
            self._exit_max_aggressiveness,
            state.current_aggressiveness + self._exit_aggressiveness_step,
        )

        # Compute new price: for exit, "more aggressive" means:
        # - long exit (sell): lower price -> more likely to hit
        # - short exit (buy): higher price -> more likely to hit
        base = state.base_price_cents
        aggressiveness_delta = new_agg - state.current_aggressiveness

        # CRITICAL FIX (2026-07-30): Same logic for YES and NO contracts
        # More aggressive = more likely to fill:
        # - Sell orders (both YES and NO): lower price
        # - Buy orders (both YES and NO): higher price
        try:
            from merid.event_venues.kalshi.price_grid import quantize_price_to_grid_cents as _qpg_retry
        except Exception:
            _qpg_retry = None
        if state.action == "sell":
            # Sell orders: lower price = more aggressive (more likely to hit bids)
            _raw_px = float(base) * (1.0 - aggressiveness_delta)
            _q = _qpg_retry(_raw_px, direction="sell_floor", ticker=getattr(state, "ticker", None)) if _qpg_retry else None
            new_price_cents = (
                int(_q) if _q is not None and _q == _q.to_integral_value()
                else float(_q) if _q is not None
                else max(1.0, _raw_px)
            )
        else:
            # Buy orders: higher price = more aggressive (more likely to hit asks)
            _raw_px = float(base) * (1.0 + aggressiveness_delta)
            _q = _qpg_retry(_raw_px, direction="buy_cap", ticker=getattr(state, "ticker", None)) if _qpg_retry else None
            new_price_cents = (
                int(_q) if _q is not None and _q == _q.to_integral_value()
                else float(_q) if _q is not None
                else _raw_px
            )

        # Schedule retry after backoff
        delay_ms = self._exit_retry_interval_ms * (
            self._exit_retry_backoff_multiplier ** (self._exit_max_retries - state.retries_left)
        )
        state.retries_left -= 1
        state.current_aggressiveness = new_agg
        state.total_retries += 1
        state.last_retry_ts = time.time()

        logger.info(
            f"[EXIT-RETRY-SCHEDULED] order_id={state.order_id} asset={state.asset} reason={reason} "
            f"retries_left={state.retries_left} new_aggressiveness={new_agg:.2f} "
            f"new_price={new_price_cents}c delay_ms={delay_ms:.0f}"
        )

        # Schedule async retry
        asyncio.create_task(self._retry_exit_order(state, new_price_cents, delay_ms))

    async def _retry_exit_order(self, state: ExitOrderState, new_price_cents: int, delay_ms: int) -> None:
        """Execute a retry for an exit order with adjusted price.
        
        Args:
            state: ExitOrderState to retry
            new_price_cents: New price for retry
            delay_ms: Delay before retry (backoff)
        """
        await asyncio.sleep(delay_ms / 1000.0)

        # Check if state has been resolved (filled/cancelled) during backoff
        if state.status in ("filled", "cancelled", "gave_up"):
            logger.info(
                f"[EXIT-RETRY-SKIPPED] order_id={state.order_id} status={state.status} - already resolved"
            )
            return

        try:
            # Import order router for retry
            from merid.event_venues.kalshi.order_router import OrderIntent, route_order_async

            # Build new exit intent with updated price & aggressiveness.
            # Identity: preserve the original intent lineage and derive a
            # deterministic per-attempt client_order_id, so a re-driven attempt
            # dedups against its own submission while a cancelled order does
            # not shadow the retry at the venue.
            retry_kwargs = {}
            if state.intent_id:
                retry_kwargs["intent_id"] = state.intent_id
            if state.client_order_id:
                retry_kwargs["client_order_id"] = (
                    f"{state.client_order_id[:44]}_r{state.total_retries:02d}"
                )
            new_intent = OrderIntent(
                ticker=state.ticker,
                side=state.side,
                action=state.action,
                price_cents=new_price_cents,
                count=state.count,
                order_type="limit",
                time_in_force="gtc",
                source="position_monitor_exit_retry",
                agent_id="merid.position_management.position_monitor",
                aggressiveness=state.current_aggressiveness,
                entry_or_exit="exit",
                # Kalshi's order endpoint only accepts reduce_only with
                # immediate_or_cancel.  A resting (GTC) exit cannot carry
                # exchange-level reduce-only protection — its inventory bound
                # is the internal expected-position/arbiter controls — so the
                # wire flag must be False here rather than emit a combination
                # the endpoint rejects.
                reduce_only=False,
                exit_reason=state.exit_reason,
                exit_policy_id=state.exit_policy_id,
                **retry_kwargs,
            )

            logger.info(
                f"[EXIT-RETRY-EXECUTING] order_id={state.order_id} new_price={new_price_cents}c "
                f"aggressiveness={state.current_aggressiveness:.2f}"
            )

            # Route the retry order
            result = await route_order_async(new_intent)

            # Exit retries are only successful when they actually execute.
            # A zero-fill IOC or resting order still leaves the original position open.
            if result and result.has_execution:
                # Update tracking with new order ID
                new_order_id = result.order_id
                del self._exit_states[state.order_id]
                state.order_id = new_order_id
                state.status = "pending"
                self._exit_states[new_order_id] = state

                logger.info(
                    f"[EXIT-RETRY-SUCCESS] old_order_id={state.order_id} new_order_id={new_order_id} "
                    f"status={result.status}"
                )
            else:
                result_status = getattr(result, "status", "") or ""
                if result_status in ("submission_unknown", "duplicate_unknown"):
                    # The prior submission may be live at the venue.  Do NOT
                    # stack another order — mark the state for reconciliation
                    # and let the position monitor / reconciliation loop drive
                    # the next exit attempt with a fresh confirmed position.
                    state.status = "pending_reconciliation"
                    logger.critical(
                        f"[EXIT-RETRY-AMBIGUOUS] order_id={state.order_id} status={result_status} "
                        f"coid={state.client_order_id} - prior submission may be live; "
                        f"halting retries pending reconciliation"
                    )
                    return
                logger.error(
                    f"[EXIT-RETRY-FAILED] order_id={state.order_id} reason={result.reason}"
                )
                # Schedule another retry if retries remain
                if state.retries_left > 0:
                    self._schedule_exit_retry(state, reason="retry_failed")

        except Exception as e:
            logger.error(
                f"[EXIT-RETRY-ERROR] order_id={state.order_id} error={e}",
                exc_info=True
            )
            # Schedule another retry if retries remain
            if state.retries_left > 0:
                self._schedule_exit_retry(state, reason="retry_error")

    def _schedule_exit_timeout(self, state: ExitOrderState) -> None:
        """Schedule timeout-based replacement for a resting exit order.
        
        If an exit order is resting but not filling within the configured time,
        cancel it and retry with more aggressive pricing.
        
        Args:
            state: ExitOrderState to monitor for timeout
        """
        if not self._exit_policy_enabled:
            return

        async def timeout_handler():
            await asyncio.sleep(self._exit_time_to_give_up_ms / 1000.0)

            # Check if state is still resting
            if state.status != "resting":
                logger.info(
                    f"[EXIT-TIMEOUT-SKIPPED] order_id={state.order_id} status={state.status} - not resting"
                )
                return

            resting_ms = (time.time() - state.last_action_ts) * 1000
            logger.warning(
                f"[EXIT-TIMEOUT] order_id={state.order_id} asset={state.asset} "
                f"resting_ms={resting_ms:.0f} - cancelling and retrying"
            )

            # Cancel the resting order
            try:
                from merid.event_venues.kalshi.order_router import cancel_order_async
                await cancel_order_async(state.order_id)
            except Exception as cancel_err:
                logger.error(
                    f"[EXIT-TIMEOUT-CANCEL-FAILED] order_id={state.order_id} error={cancel_err}"
                )

            # Schedule retry with more aggressive pricing
            self._schedule_exit_retry(state, reason="timeout")

        asyncio.create_task(timeout_handler())


# Global singleton instance
_monitor_instance: Optional[RestingOrderMonitor] = None


def get_resting_order_monitor() -> RestingOrderMonitor:
    """Get the global resting order monitor singleton.
    
    Returns:
        RestingOrderMonitor instance
    """
    global _monitor_instance
    if _monitor_instance is None:
        _monitor_instance = RestingOrderMonitor()
    return _monitor_instance
