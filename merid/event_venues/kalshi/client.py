"""Kalshi REST client - Implements EventVenueClient interface.

This is the **canonical resilient venue client** implementation.
Pattern: circuit breaker per venue, retry with backoff on I/O,
explicit OperationResult returns instead of silent fallbacks.
"""

from __future__ import annotations

import os
import threading
import asyncio
import base64
import hashlib
import json
import random
import time as _time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR

try:
    from merid.prediction.unified_sizing import compute_fee_cents
    UNIFIED_SIZING_AVAILABLE = True
except Exception:
    UNIFIED_SIZING_AVAILABLE = False

from typing import Any, Dict, List, Optional, Set, Tuple, TypeVar

import uuid

import httpx

from merid.event_venues.base import (
    EventMarket,
    EventOutcome,
    EventVenueClient,
    MarketFilter,
    PlacedOrder,
    VenueOrder,
    VenueOrderBook,
    VenuePosition,
    VenueTrade,
)
from merid.event_venues.kalshi.models import (
    KalshiBalance,
    KalshiConfig,
    KalshiMarket,
    KalshiOrder,
    KalshiOrderBook,
    KalshiOutcome,
    KalshiPosition,
    KalshiTrade,
)
from merid.event_venues.kalshi.kalshi_config import get_kalshi_config
from merid.data.ingress_recorder import record_ingress, SOURCE_KALSHI_REST
from merid.data.ingress_replay import (
    is_replay_active,
    get_replay_dispatcher,
    build_httpx_response,
    replay_random,
    replay_time,
)
from merid.event_venues.kalshi.api_metrics import emit_api_metrics
from merid.event_venues.kalshi.binary_price_space import legacy_to_v2, require_consistent_outcome_side, SideValidationError
from merid.event_venues.kalshi.canonical_portfolio import PaginationIncomplete
from merid.event_venues.kalshi.price_grid import quantize_cents_noise, quantize_price_to_grid_cents
from merid.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    OperationResult,
    get_circuit_breaker,
)
from utils.http_client import get_shared_ssl_context
from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.client")


def _entry_price_in_range(order: Any, price_cents: int, outcome: str) -> bool:
    """Admission-band entry guard for the wire boundary.

    Lane-owned orders are valid only inside their own lane band; ordinary
    orders use the resolved generic profile collar.  The 1-99c venue envelope
    is not permission to submit an entry.
    """
    try:
        from merid.risk.global_slot_allocator import entry_price_band_cents

        lo, hi = entry_price_band_cents(
            getattr(order, "decision_lane", None) or getattr(order, "entry_lane", None)
        )
        try:
            return float(lo) <= float(price_cents) <= float(hi)
        except (TypeError, ValueError):
            return False
    except Exception as e:
        logger.warning(
            "[KALSHI_CLIENT_BLOCKED] entry price-band resolution failed ticker=%s lane=%s: %s",
            getattr(order, "ticker", None),
            getattr(order, "decision_lane", None) or getattr(order, "entry_lane", None),
            e,
        )
        return False


async def _validate_ticker_exists(ticker: str) -> tuple[bool, Optional[str]]:
    """Validate that a ticker exists in the Kalshi market catalog.

    Args:
        ticker: The Kalshi market ticker to validate (e.g., KXETH15M-26APR192030-30)

    Returns:
        Tuple of (exists: bool, error_message: Optional[str])
        If exists is False, error_message explains why.
    """
    if not ticker:
        return False, "Empty ticker"

    # Basic format validation - Kalshi tickers should start with KX
    if not ticker.startswith("KX"):
        return False, f"Invalid ticker format (must start with KX): {ticker}"

    # NOTE: Catalog check disabled to allow orders for newly created tickers
    # that haven't been refreshed in internal catalog yet (30s refresh cycle).
    # Kalshi API will reject invalid tickers with 404, which is acceptable.
    # The catalog check was causing false rejections for valid tickers.
    return True, None


def merid_time_in_force_to_kalshi_api(tif: Optional[str]) -> str:
    """Map internal/MERID time-in-force labels to Kalshi Trade API v2 strings.

    ``CreateOrderRequest.time_in_force`` accepts only:
    ``fill_or_kill``, ``good_till_canceled``, ``immediate_or_cancel`` (OpenAPI oneof).
    Legacy short forms ``gtc`` / ``ioc`` / ``fok`` and ``GTC`` / ``IOC`` / ``FOK`` are accepted.
    """
    if tif is None:
        return "good_till_canceled"
    s = str(tif).strip()
    if not s:
        return "good_till_canceled"
    upper = s.upper()
    if upper == "GTC":
        return "good_till_canceled"
    if upper == "IOC":
        return "immediate_or_cancel"
    if upper == "FOK":
        return "fill_or_kill"
    lower = s.lower()
    if lower in ("gtc", "good_till_canceled"):
        return "good_till_canceled"
    if lower in ("ioc", "immediate_or_cancel"):
        return "immediate_or_cancel"
    if lower in ("fok", "fill_or_kill"):
        return "fill_or_kill"
    logger.warning(
        "[kalshi] unknown time_in_force=%r — using good_till_canceled",
        tif,
    )
    return "good_till_canceled"


# Kalshi order-endpoint capability matrix (Create Order V2 documented
# constraints; applied to both the V1-legacy and V2 payload builders):
#   * reduce_only=true requires time_in_force=immediate_or_cancel — the
#     exchange cannot express resting reduce-only protection.
#   * immediate_or_cancel / fill_or_kill reject expiration_time — they never
#     rest, so an expiry is meaningless.
#   * expiration_time is only valid on good_till_canceled.
#   * post_only rejects immediate_or_cancel / fill_or_kill (guarded at the
#     call sites as well).
def validate_kalshi_wire_compat(kalshi_order: Dict[str, Any]) -> Optional[str]:
    """Return a machine-readable rejection reason when a serialized order
    violates the endpoint capability matrix, else ``None``.

    This is a fail-closed assertion on the *final payload*; it never mutates
    the order or relaxes policy.  Callers must reject on a non-None return.
    """
    tif = str(kalshi_order.get("time_in_force") or "")
    if kalshi_order.get("reduce_only") and tif != "immediate_or_cancel":
        return f"reduce_only_requires_ioc:tif={tif or 'unset'}"
    if (
        kalshi_order.get("expiration_time") is not None
        or kalshi_order.get("expiration_ts") is not None
    ) and tif in ("immediate_or_cancel", "fill_or_kill"):
        return f"tif_with_expiration:tif={tif}"
    if kalshi_order.get("post_only") and tif in (
        "immediate_or_cancel",
        "fill_or_kill",
    ):
        return f"post_only_incompatible_with_tif:tif={tif}"
    return None


# ═══════════════════════════════════════════════════════════════════════════
# Order Group Status Enum
# ═══════════════════════════════════════════════════════════════════════════

class OrderGroupStatus:
    """Order group lifecycle status constants.

    Used for monitoring order group state via REST polling or WS updates.
    """
    PENDING = "pending"
    ACTIVE = "active"
    TRIGGERED = "triggered"
    COMPLETED = "completed"
    CANCELED = "canceled"

T = TypeVar("T")

# BUG-1: Load resilience constants from settings so they can be tuned via env vars
# without a redeploy.  Fall back to hardcoded defaults if settings are unavailable
# (e.g. during unit tests that don't load .env).
# DETOX FIX: Moved to lazy initialization function to avoid import-time blocking
_KALSHI_SETTINGS_LOADED = False
_KALSHI_SETTINGS_LOCK = threading.Lock()

def _load_kalshi_settings() -> None:
    """Load Kalshi settings from merid.settings if available.
    
    This is called lazily on first use to avoid import-time blocking.
    CRITICAL FIX: Defer settings import to prevent circular import during startup.
    """
    global _KALSHI_SETTINGS_LOADED, KALSHI_MAX_RETRIES, KALSHI_BACKOFF_BASE
    global KALSHI_CIRCUIT_FAILURE_THRESHOLD, KALSHI_CIRCUIT_RECOVERY_TIMEOUT
    global KALSHI_MAX_CONCURRENT_REQUESTS, _KALSHI_CONNECT_TIMEOUT
    global _KALSHI_READ_TIMEOUT, _KALSHI_WRITE_TIMEOUT, _KALSHI_POOL_TIMEOUT
    
    if _KALSHI_SETTINGS_LOADED:
        return
    
    with _KALSHI_SETTINGS_LOCK:
        if _KALSHI_SETTINGS_LOADED:
            return
        
        # CRITICAL FIX: Defer settings import to first use to avoid circular
        # import during startup. Fall back to literals if settings unavailable.
        try:
            from merid.settings import settings as _s
            KALSHI_MAX_RETRIES = _s.KALSHI_MAX_RETRIES
            KALSHI_BACKOFF_BASE = _s.KALSHI_BACKOFF_BASE
            KALSHI_CIRCUIT_FAILURE_THRESHOLD = _s.KALSHI_CIRCUIT_FAILURE_THRESHOLD
            KALSHI_CIRCUIT_RECOVERY_TIMEOUT = _s.KALSHI_CIRCUIT_RECOVERY_TIMEOUT
            KALSHI_MAX_CONCURRENT_REQUESTS = _s.KALSHI_MAX_CONCURRENT_REQUESTS
            _KALSHI_CONNECT_TIMEOUT = _s.KALSHI_CONNECT_TIMEOUT
            _KALSHI_READ_TIMEOUT = _s.KALSHI_READ_TIMEOUT
            KALSHI_WRITE_TIMEOUT = _s.KALSHI_WRITE_TIMEOUT
            _KALSHI_POOL_TIMEOUT = _s.KALSHI_POOL_TIMEOUT
        except Exception:
            KALSHI_MAX_RETRIES = 3
            KALSHI_BACKOFF_BASE = 2.0
            KALSHI_CIRCUIT_FAILURE_THRESHOLD = 20  # was 10, now 20
            KALSHI_CIRCUIT_RECOVERY_TIMEOUT = 60.0  # was 30, now 60
            KALSHI_MAX_CONCURRENT_REQUESTS = 10  # BUG-FIX (2026-05-07): Added missing fallback
            _KALSHI_CONNECT_TIMEOUT = 15.0  # was 10, now 15 - BUG-FIX (2026-05-07)
            _KALSHI_READ_TIMEOUT = 45.0  # was 30, now 45 - BUG-FIX (2026-05-07)
            KALSHI_WRITE_TIMEOUT = 30.0  # was 20, now 30 - BUG-FIX (2026-05-07)
            _KALSHI_POOL_TIMEOUT = 15.0  # was 10, now 15 - BUG-FIX (2026-05-07)
        
        _KALSHI_SETTINGS_LOADED = True

# Initialize with fallback defaults (will be overridden by settings if available)
KALSHI_MAX_RETRIES = 3
KALSHI_BACKOFF_BASE = 2.0
KALSHI_CIRCUIT_FAILURE_THRESHOLD = 20
KALSHI_CIRCUIT_RECOVERY_TIMEOUT = 60.0
KALSHI_MAX_CONCURRENT_REQUESTS = 10
_KALSHI_CONNECT_TIMEOUT = 15.0
_KALSHI_READ_TIMEOUT = 45.0
_KALSHI_WRITE_TIMEOUT = 30.0
_KALSHI_POOL_TIMEOUT = 15.0
# Grace period before an orphaned (popped-from-registry) httpx client is
# actually aclose()d.  In-flight requests still hold the orphan; closing it
# immediately turns ONE timeout into ~KALSHI_MAX_CONCURRENT_REQUESTS circuit
# failures (observed 2026-11-14: kalshi_live OPEN + entry halt after a single
# slow Kalshi response during a REST burst).  New requests already get a
# fresh client; the orphan only needs to outlive the longest in-flight
# attempt (~connect+read worst case well under 90s).
_KALSHI_POOL_DRAIN_DELAY_S = float(os.getenv("MERID_KALSHI_POOL_DRAIN_DELAY_S", "90"))

# Strong refs for deferred orphan-client close tasks (asyncio tasks are GC'd
# if unreferenced while pending).
_pending_client_closes: "Set[asyncio.Task]" = set()


def _schedule_orphaned_client_close(client: "httpx.AsyncClient") -> None:
    """Close an orphaned per-loop httpx client after in-flight requests drain.

    Must be called from the event loop the client is bound to.  If no loop is
    running the client is simply dropped (process/loop teardown reclaims it).
    """
    async def _close() -> None:
        try:
            await asyncio.sleep(_KALSHI_POOL_DRAIN_DELAY_S)
            if not client.is_closed:
                await client.aclose()
        except Exception:
            pass

    try:
        task = asyncio.get_running_loop().create_task(_close())
    except RuntimeError:
        return
    _pending_client_closes.add(task)
    task.add_done_callback(_pending_client_closes.discard)

# Circuit breaker for event loop resets (prevents reset storms)
KALSHI_LOOP_RESET_THRESHOLD = 5  # Max resets in time window
KALSHI_LOOP_RESET_WINDOW_S = 60.0  # Time window for reset counting
KALSHI_LOOP_RESET_COOLDOWN_S = 30.0  # Cooldown when circuit breaker trips

# Maximum total retry duration to prevent indefinite retries
KALSHI_MAX_TOTAL_RETRY_DURATION_S = 120.0  # Max total time spent retrying (2 minutes)

KALSHI_RETRY_STATUSES = {429, 500, 502, 503, 504}


def _format_count_fp(size) -> str:
    """Format a Decimal/float size as a fixed-point string with 0-2 decimals.

    V2 ``count_fp`` must be a fixed-point decimal string with 0-2 decimal places.
    If a legacy caller carries sub-centi dust, floor it rather than rounding up
    and inventing exposure the sizing/risk stack never authorized.
    """
    try:
        size_decimal = Decimal(str(size)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
    except Exception:
        size_decimal = Decimal(0)
    if size_decimal == size_decimal.to_integral_value():
        return str(int(size_decimal))
    return f"{size_decimal:.2f}"


def _persist_wire_snapshot(record: Dict[str, Any]) -> None:
    """Bounded, credential-free final-request snapshot at the transport boundary.

    Written AFTER every price/quantity transform and immediately before the
    HTTP call, so a process crash mid-flight still leaves the exact wire body
    (the BTC LOSS_CAP discrepancy — local 61c, venue 93c — was only resolvable
    from the exchange record because no such capture existed).  The order body
    contains no credentials (auth lives in headers, which are never persisted).
    A diagnostic write failure must never block an exit submission.
    """
    try:
        _dir = os.environ.get("MERID_WIRE_SNAPSHOT_DIR") or "logs"
        os.makedirs(_dir, exist_ok=True)
        _is_test = os.environ.get("PYTEST_CURRENT_TEST") is not None
        _fname = "wire_requests_test.jsonl" if _is_test else "wire_requests.jsonl"
        with open(os.path.join(_dir, _fname), "a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    except Exception as _exc:
        logger.debug("[WIRE-SNAPSHOT] persist failed (non-blocking): %s", _exc)


# ── Kalshi-specific exceptions ───────────────────────────────────────────

class KalshiSessionError(Exception):
    """Auth / session-level error (401, 403, 503) or FIX SessionReject (35=3).

    Attributes:
        reason_code: Optional FIX SessionRejectReason (tag 373)
        text: Error description
        status_code: HTTP status if from REST (401/403/503), None if from FIX
    """

    def __init__(
        self,
        text: str,
        *,
        reason_code: Optional[int] = None,
        status_code: Optional[int] = None,
    ):
        self.reason_code = reason_code
        self.text = text
        self.status_code = status_code
        parts = []
        if status_code is not None:
            parts.append(f"{status_code}")
        if reason_code is not None:
            parts.append(f"reason={reason_code}")
        parts.append(text)
        super().__init__(" ".join(parts))


class KalshiBusinessError(Exception):
    """Business-level error (400, 422) — bad params, invalid ticker, etc.

    Attributes:
        status_code: HTTP status (400 or 422)
        reason_code: Optional FIX-style BusinessRejectReason (tag 380)
        text: Error body / description
        ref_msg_type: Optional FIX MsgType that was rejected (tag 372)
    """

    def __init__(
        self,
        text: str,
        *,
        status_code: int = 400,
        reason_code: Optional[int] = None,
        ref_msg_type: Optional[str] = None,
    ):
        self.status_code = status_code
        self.reason_code = reason_code
        self.text = text
        self.ref_msg_type = ref_msg_type
        parts = [f"{status_code}"]
        if reason_code is not None:
            parts.append(f"reason={reason_code}")
        if ref_msg_type:
            parts.append(f"ref={ref_msg_type}")
        parts.append(text)
        super().__init__(" ".join(parts))


# Alias for FIX-style usage
KalshiBusinessReject = KalshiBusinessError


# ── Rate limit tiers ─────────────────────────────────────────────────────
# Kalshi tiers: Basic 20r/10w, Advanced 30/30, Premier 100/100, Prime 400/400

KALSHI_RATE_TIERS = {
    "basic":    {"read": 20, "write": 10},
    "advanced": {"read": 30, "write": 30},
    "premier":  {"read": 100, "write": 100},
    "prime":    {"read": 400, "write": 400},
}


def _resurrect_default_executor() -> bool:
    """Clear a shut-down default executor on the running event loop.

    ``loop.run_in_executor(None, ...)`` reuses ``loop._default_executor``.
    If that pool was shut down — e.g. ``asyncio.Runner.close()`` or
    ``loop.shutdown_default_executor()`` ran against a loop object that is
    still in service — every subsequent submit raises
    ``RuntimeError('cannot schedule new futures after shutdown')`` forever,
    permanently wedging DNS/HTTP on an otherwise-live loop.  Clearing the
    reference lets ``run_in_executor`` lazily mint a fresh pool on the next
    call.  Returns True when a dead executor was cleared.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    executor = getattr(loop, "_default_executor", None)
    if executor is not None and getattr(executor, "_shutdown", False):
        try:
            loop._default_executor = None
        except Exception:
            return False
        logger.warning(
            "[kalshi] resurrected dead default executor on running loop %s",
            id(loop),
        )
        return True
    return False


class KalshiTokenBucket:
    """Token-bucket rate limiter — self-limit before hitting 429s.

    Tracks read and write tokens separately per the Kalshi tier system.
    Tokens refill at the tier's per-second rate.
    
    NOTE: Lazily initializes asyncio.Lock to avoid event loop binding issues
    when the bucket is created in one loop but used in another (e.g., via run_in_executor).
    """

    def __init__(self, tier: str = "basic") -> None:
        limits = KALSHI_RATE_TIERS.get(tier, KALSHI_RATE_TIERS["basic"])
        self.tier = tier
        self.read_rate: float = limits["read"]
        self.write_rate: float = limits["write"]
        self._read_tokens: float = self.read_rate
        self._write_tokens: float = self.write_rate
        self._last_refill: float = _time.monotonic()
        # Lazy-init the lock to avoid event loop binding issues
        self._lock: Optional[asyncio.Lock] = None
        self._lock_init_lock = threading.Lock()

    def _refill(self) -> None:
        now = _time.monotonic()
        elapsed = now - self._last_refill
        self._read_tokens = min(self.read_rate, self._read_tokens + elapsed * self.read_rate)
        self._write_tokens = min(self.write_rate, self._write_tokens + elapsed * self.write_rate)
        self._last_refill = now

    def _is_lock_bound_to_current_loop(self, lock: Optional[asyncio.Lock]) -> bool:
        """Check if an asyncio.Lock is bound to the current event loop."""
        if lock is None:
            return False
        try:
            lock_loop = getattr(lock, '_loop', None)
            if lock_loop is None:
                lock_loop = getattr(lock, '_Lock__loop', None)
            if lock_loop is not None:
                try:
                    current_loop = asyncio.get_running_loop()
                    return lock_loop is current_loop
                except RuntimeError:
                    return False
            return True
        except Exception:
            return False

    def _ensure_lock(self) -> asyncio.Lock:
        """Lazy-initialize the asyncio.Lock in the current event loop.
        
        CRITICAL FIX: Also reset lock if bound to a different event loop.
        """
        if self._lock is None or not self._is_lock_bound_to_current_loop(self._lock):
            with self._lock_init_lock:
                if self._lock is None or not self._is_lock_bound_to_current_loop(self._lock):
                    self._lock = asyncio.Lock()
        return self._lock

    async def acquire(self, is_write: bool = False) -> float:
        """Acquire a token, sleeping if necessary. Returns wait time in seconds."""
        lock = self._ensure_lock()
        async with lock:
            self._refill()
            tokens = self._write_tokens if is_write else self._read_tokens
            if tokens >= 1.0:
                if is_write:
                    self._write_tokens -= 1.0
                else:
                    self._read_tokens -= 1.0
                return 0.0

            # Need to wait for a token
            rate = self.write_rate if is_write else self.read_rate
            wait = (1.0 - tokens) / rate if rate > 0 else 1.0
        # Sleep outside the lock so other coroutines can proceed
        await asyncio.sleep(wait)
        lock = self._ensure_lock()
        async with lock:
            self._refill()
            if is_write:
                self._write_tokens = max(0, self._write_tokens - 1.0)
            else:
                self._read_tokens = max(0, self._read_tokens - 1.0)
        return wait

    @property
    def read_tokens_available(self) -> float:
        self._refill()
        return self._read_tokens

    @property
    def write_tokens_available(self) -> float:
        self._refill()
        return self._write_tokens

    def get_stats(self) -> Dict[str, Any]:
        """Return current token levels for observability."""
        self._refill()
        return {
            "tier": self.tier,
            "read_tokens": round(self._read_tokens, 2),
            "write_tokens": round(self._write_tokens, 2),
            "read_rate": self.read_rate,
            "write_rate": self.write_rate,
        }


class KalshiVenueClient(EventVenueClient):
    """
    Kalshi implementation of EventVenueClient.
    
    Uses Kalshi REST API (v2) for trading operations.
    Supports both email/password auth and RSA key auth.
    
    Resilience features:
    - Circuit breaker: Opens after KALSHI_CIRCUIT_FAILURE_THRESHOLD failures, recovers after KALSHI_CIRCUIT_RECOVERY_TIMEOUT s
    - Retry with backoff: KALSHI_MAX_RETRIES retries with exponential backoff
    - Explicit results: All methods return OperationResult for clear error handling
    """
    
    def __init__(self, config: Optional[Any] = None, rate_tier: str = "basic"):
        # DETOX FIX: Load settings lazily to avoid import-time blocking
        _load_kalshi_settings()
        
        # Use unified config by default
        self.config = config or get_kalshi_config()
        self._http_client: Optional[httpx.AsyncClient] = None
        self._auth_token: Optional[str] = None
        self._member_id: Optional[str] = None

        # NEW: inject public data client for series discovery and market data
        from .client_public import KalshiPublicDataClient
        self._public = KalshiPublicDataClient(self.config)

        # BUG-3: instance-level RSA key cache — prevents cross-instance contamination
        # when demo and live clients coexist in the same process.
        self._private_key: Optional[Any] = None
        self._cached_key_source: Optional[str] = None
        self._auth_mode: Optional[str] = None

        # BUG-5: stable circuit breaker name keyed on env (demo vs live) so the
        # breaker survives client reinstantiation and is queryable by name.
        # Support both legacy use_demo and unified env field
        if hasattr(self.config, 'env'):
            _env = self.config.env
            # CRITICAL FIX: Normalize "prod" back to "live" for circuit breaker naming
            # kalshi_config.py normalizes "live" to "prod", but circuit breakers use "live"/"demo"
            if _env == "prod":
                _env = "live"
        elif hasattr(self.config, 'use_demo'):
            _env = "demo" if self.config.use_demo else "live"
        else:
            _env = "live"  # Default to live
        self._circuit_breaker = get_circuit_breaker(
            f"kalshi_{_env}",
            failure_threshold=KALSHI_CIRCUIT_FAILURE_THRESHOLD,
            recovery_timeout=KALSHI_CIRCUIT_RECOVERY_TIMEOUT,
        )

        # Token bucket + semaphore are bound to the running event loop; create lazily
        # on first request so importing/instantiating the client on another loop never
        # trips "bound to a different event loop."
        self._rate_tier = rate_tier
        self._rate_limiter: Optional[KalshiTokenBucket] = None
        self._request_semaphore: Optional[asyncio.Semaphore] = None
        self._async_network_init_lock = threading.Lock()

        # CRITICAL FIX (2026-08-13): keep one httpx.AsyncClient per event loop.
        # Sharing/closing a client across the main loop and the catalog daemon
        # thread's loop causes Windows IocpProactor InvalidStateError crashes.
        self._clients_by_loop: Dict[int, httpx.AsyncClient] = {}
        self._clients_loop_refs: Dict[int, asyncio.AbstractEventLoop] = {}
        self._client_init_locks: Dict[int, asyncio.Lock] = {}
        self._clients_lock = threading.Lock()

        # Event-loop tracking for auto-reset on loop mismatch (Windows startup optimization)
        self._client_loop_id: Optional[int] = None
        self._loop_check_lock = threading.Lock()
        self._client_init_lock: Optional[asyncio.Lock] = None  # Async lock for thread-safe client init

        # Circuit breaker for event loop resets (prevents reset storms)
        self._loop_reset_history: List[float] = []  # Timestamps of recent resets
        self._loop_reset_circuit_tripped: bool = False
        self._loop_reset_circuit_reset_ts: Optional[float] = None

        # Circuit-open log suppression: avoid flooding logs when many callers
        # hit an open circuit simultaneously (e.g. 20+ agents per tick)
        self._circuit_open_log_count: int = 0
        self._circuit_open_first_ts: float = 0.0

        # Order-id -> market-ticker hints for shard-aware mutations.  Kalshi
        # cancel/amend/decrease writes cannot infer the exchange shard from an
        # order id alone; create/order reads often can.  Keep a small bounded
        # local hint cache so a read-after-write lag does not silently route a
        # shard-2 (15m) cancel to shard 0.
        self._order_market_hints: Dict[str, str] = {}
        self._order_market_hints_lock = threading.Lock()
        self._order_market_hints_max = 10000

        # Order-group-id -> exchange-index hints for shard-aware group mutations.
        # Group ids do not encode their shard; current REST reads do return
        # exchange_index, so cache it for the subsequent limit/reset/trigger/
        # delete write, which otherwise defaults to shard 0.
        self._order_group_exchange_hints: Dict[str, int] = {}
        self._order_group_exchange_hints_lock = threading.Lock()
        self._order_group_exchange_hints_max = 10000

    def _remember_order_group_exchange(self, group_id: Optional[str], exchange_index: Optional[Any]) -> None:
        """Remember which exchange shard an order group belongs to."""
        gid = str(group_id or "").strip()
        if not gid or exchange_index is None:
            return
        try:
            shard = int(exchange_index)
        except (TypeError, ValueError):
            return
        lock = getattr(self, "_order_group_exchange_hints_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._order_group_exchange_hints_lock = lock
        hints = getattr(self, "_order_group_exchange_hints", None)
        if hints is None:
            hints = {}
            self._order_group_exchange_hints = hints
        max_hints = int(getattr(self, "_order_group_exchange_hints_max", 10000) or 10000)
        with lock:
            hints[gid] = shard
            while len(hints) > max_hints:
                hints.pop(next(iter(hints)))

    def _order_group_exchange_hint(self, group_id: Optional[str]) -> Optional[int]:
        """Return a locally cached exchange shard for an order group id."""
        gid = str(group_id or "").strip()
        if not gid:
            return None
        lock = getattr(self, "_order_group_exchange_hints_lock", None)
        hints = getattr(self, "_order_group_exchange_hints", None) or {}
        if lock is None:
            return hints.get(gid)
        with lock:
            return hints.get(gid)

    async def _resolve_order_group_exchange_index(self, group_id: str) -> Optional[int]:
        """Resolve a group's shard from cache or a global group read.

        Mutating group endpoints accept ``exchange_index`` as a query parameter
        and default to shard 0 when omitted.  A wrong-shard write can miss the
        target group, so use the group read (which is global and returns the
        shard) before falling back to Kalshi's default.
        """
        hint = self._order_group_exchange_hint(group_id)
        if hint is not None:
            return hint
        try:
            result = await self.get_order_group(group_id)
            if result.success and isinstance(result.data, dict):
                exchange_index = result.data.get("exchange_index")
                if exchange_index is not None:
                    shard = int(exchange_index)
                    self._remember_order_group_exchange(group_id, shard)
                    return shard
        except Exception as exc:
            logger.debug("Order-group shard lookup failed for %s: %s", group_id, exc)
        return None

    async def _order_group_mutation_params(self, group_id: str) -> Dict[str, Any]:
        """Build shard-aware query params for an order-group mutation."""
        shard = await self._resolve_order_group_exchange_index(group_id)
        if shard is None:
            logger.warning(
                "Order-group shard routing unavailable: group %s has no exchange_index hint; "
                "request will use Kalshi's shard-0 default",
                group_id,
            )
            return {}
        return {"exchange_index": shard}

    def _remember_order_market(self, order_id: Optional[str], market_id: Optional[str]) -> None:
        """Remember which market an order belongs to for shard auto-routing."""
        oid = str(order_id or "").strip()
        ticker = str(market_id or "").strip()
        if not oid or not ticker:
            return
        lock = getattr(self, "_order_market_hints_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._order_market_hints_lock = lock
        hints = getattr(self, "_order_market_hints", None)
        if hints is None:
            hints = {}
            self._order_market_hints = hints
        max_hints = int(getattr(self, "_order_market_hints_max", 10000) or 10000)
        with lock:
            hints[oid] = ticker
            while len(hints) > max_hints:
                hints.pop(next(iter(hints)))

    def _order_market_hint(self, order_id: Optional[str]) -> Optional[str]:
        """Return a locally known market ticker for an order id, if any."""
        oid = str(order_id or "").strip()
        if not oid:
            return None
        lock = getattr(self, "_order_market_hints_lock", None)
        if lock is None:
            return (getattr(self, "_order_market_hints", None) or {}).get(oid)
        with lock:
            return (getattr(self, "_order_market_hints", None) or {}).get(oid)
        
    @property
    def is_demo(self) -> bool:
        """Explicit mode flag: True if using demo Kalshi environment."""
        return self.config.use_demo
    
    @property
    def is_live(self) -> bool:
        """Explicit mode flag: True if using live Kalshi environment."""
        return not self.config.use_demo
    
    @property
    def venue_name(self) -> str:
        return "kalshi"

    def _is_semaphore_bound_to_current_loop(self, sem: Optional[asyncio.Semaphore]) -> bool:
        """Check if an asyncio.Semaphore is bound to the current event loop."""
        if sem is None:
            return False
        try:
            sem_loop = getattr(sem, '_loop', None)
            if sem_loop is None:
                sem_loop = getattr(sem, '_Semaphore__loop', None)
            if sem_loop is not None:
                try:
                    current_loop = asyncio.get_running_loop()
                    return sem_loop is current_loop
                except RuntimeError:
                    return False
            return True
        except Exception:
            return False

    def _ensure_async_network_resources(self) -> None:
        # CRITICAL FIX: Check if resources are bound to current loop, not just exist
        needs_init = (
            self._rate_limiter is None or 
            self._request_semaphore is None or
            not self._is_semaphore_bound_to_current_loop(self._request_semaphore)
        )
        if not needs_init:
            return
        with self._async_network_init_lock:
            # Double-check after acquiring lock
            needs_init = (
                self._rate_limiter is None or 
                self._request_semaphore is None or
                not self._is_semaphore_bound_to_current_loop(self._request_semaphore)
            )
            if not needs_init:
                return
            asyncio.get_running_loop()
            self._rate_limiter = KalshiTokenBucket(tier=self._rate_tier)
            self._request_semaphore = asyncio.Semaphore(KALSHI_MAX_CONCURRENT_REQUESTS)
    
    async def _reset_http_client_after_loop_error(self) -> None:
        """Drop the current event loop's httpx client after a recoverable error.

        CRITICAL: Never aclose() a client that was created in a different event
        loop.  Calling aclose() across loops on Windows cancels pending I/O in the
        other loop and triggers a fatal asyncio.exceptions.InvalidStateError in the
        IocpProactor.  We only close a client from the loop it was bound to.
        """
        # 2026-10-22: resurrect the running loop's default executor first —
        # "cannot schedule new futures after shutdown" means the loop's
        # _default_executor pool was shut down while the loop stayed alive
        # (e.g. a reused loop after asyncio.Runner.close() /
        # loop.shutdown_default_executor()).  Resetting only the httpx client
        # leaves DNS dead: getaddrinfo -> run_in_executor(None) -> the same
        # dead pool forever.  Clearing the reference lets the loop lazily mint
        # a fresh pool on the next submit.
        _resurrect_default_executor()
        current_loop_id = self._get_current_loop_id()

        # Remove this loop's client from the per-loop registry.
        if current_loop_id is not None:
            with self._clients_lock:
                client = self._clients_by_loop.pop(current_loop_id, None)
                self._clients_loop_refs.pop(current_loop_id, None)
        else:
            client = self._http_client
            self._http_client = None

        if client is not None:
            try:
                if not client.is_closed:
                    if current_loop_id is not None:
                        # The client we popped was bound to the current loop.
                        # 2026-11-14: do NOT aclose() immediately — sibling
                        # requests still in flight on this shared client would
                        # all fail, turning one timeout into a circuit-opening
                        # failure burst.  Popping already isolates NEW requests
                        # onto a fresh client; close the orphan after the
                        # in-flight attempts have had time to finish.
                        _schedule_orphaned_client_close(client)
                    else:
                        # No running loop; we cannot safely close from here.
                        logger.debug("[kalshi] Dropping client without aclose() because no running loop")
            except Exception as _close_err:
                logger.debug("[kalshi] HTTP client close error during reset: %s", _close_err)

        # Reset the cached current-loop pointer only if it matched the loop we
        # just dropped.  Clients for other loops stay in _clients_by_loop.
        if self._client_loop_id == current_loop_id:
            self._client_loop_id = None
            self._http_client = None

    async def reset_http_client(self) -> None:
        """Public wrapper: drop the current loop's pooled HTTP client.

        Called by the order router after a submission timeout — a hung request
        on a reused keep-alive socket means the pool may hold dead connections
        that httpx cannot detect until read. Rebuilding gives the next attempt
        fresh TCP+TLS.
        """
        await self._reset_http_client_after_loop_error()

    def _get_current_loop_id(self) -> Optional[int]:
        """Get ID of current event loop, or None if no loop running."""
        try:
            loop = asyncio.get_running_loop()
            return id(loop)
        except RuntimeError:
            return None

    def _get_current_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """Get the current running event loop, or None if no loop running."""
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _is_loop_mismatch(self) -> bool:
        """Check if client was created in a different event loop."""
        if self._client_loop_id is None:
            return False  # No client created yet
        current_loop_id = self._get_current_loop_id()
        if current_loop_id is None:
            return False  # Not in async context
        return current_loop_id != self._client_loop_id

    def _is_recoverable_windows_error(self, exc: Exception) -> bool:
        """Check if exception is a recoverable Windows I/O error.

        Recoverable errors (WinError 995, 10038, 10054, 10060) can often be
        resolved by retrying with a fresh connection. This prevents unnecessary
        full system shutdowns due to transient Windows networking issues.
        """
        import sys

        if sys.platform != "win32":
            return False

        # Check for ConnectionResetError (always recoverable on retry)
        if isinstance(exc, ConnectionResetError):
            return True

        # Check for specific WinError codes in string representation
        exc_str = str(exc)
        win_errors = ["WinError 995", "WinError 10038", "WinError 10054", "WinError 10060"]
        if any(code in exc_str for code in win_errors):
            return True

        # Check OSError winerror attribute
        if isinstance(exc, OSError) and hasattr(exc, 'winerror'):
            if exc.winerror in {995, 10038, 10054, 10060}:
                return True

        return False

    def _is_lock_bound_to_current_loop(self, lock: Optional[asyncio.Lock]) -> bool:
        """Check if an asyncio.Lock is bound to the current event loop."""
        if lock is None:
            return False
        try:
            # Try to acquire with timeout=0 - if it raises RuntimeError about different loop, it's bound elsewhere
            # We use _get_loop() internal attribute to check binding (available in Python 3.8+)
            lock_loop = getattr(lock, '_loop', None)
            if lock_loop is None:
                # Try alternative attribute names
                lock_loop = getattr(lock, '_Lock__loop', None)
            if lock_loop is not None:
                try:
                    current_loop = asyncio.get_running_loop()
                    return lock_loop is current_loop
                except RuntimeError:
                    return False  # No loop running
            # Fallback: try to acquire and immediately release
            return True
        except Exception:
            return False

    def _is_healthy_client_for_loop(
        self,
        current_loop: asyncio.AbstractEventLoop,
        current_loop_id: int,
    ) -> bool:
        """Check if the cached client is still bound to the current live loop.

        The event-loop object id can be reused after a loop is garbage-collected.
        We compare the actual loop object and refuse to reuse clients bound to a
        closed loop to avoid "cannot schedule new futures after shutdown" errors.
        """
        with self._clients_lock:
            stored_loop = self._clients_loop_refs.get(current_loop_id)
            existing_client = self._clients_by_loop.get(current_loop_id)
        if existing_client is None:
            return False
        if existing_client.is_closed:
            return False
        if stored_loop is not current_loop:
            return False
        if stored_loop is not None and getattr(stored_loop, 'is_closed', lambda: False)():
            return False
        return True

    async def _ensure_client(self) -> httpx.AsyncClient:
        """Return an HTTP client bound to the current event loop.

        CRITICAL FIX (2026-08-13): Each event loop keeps its own httpx.AsyncClient.
        The previous singleton shared one client across the main loop and the catalog
        refresh thread; cross-loop aclose() cancelled pending I/O and caused a fatal
        asyncio.exceptions.InvalidStateError in the Windows IocpProactor.
        """
        current_loop = self._get_current_loop()
        if current_loop is None:
            raise RuntimeError("[kalshi] _ensure_client called with no running event loop")
        current_loop_id = id(current_loop)

        # Make sure this loop has its own asyncio.Lock.
        with self._clients_lock:
            if current_loop_id not in self._client_init_locks:
                self._client_init_locks[current_loop_id] = asyncio.Lock()
            self._client_init_lock = self._client_init_locks[current_loop_id]

        # Backward-compatible / test fixture path: honor an externally-injected
        # client (AsyncMock or httpx.AsyncClient) if it claims to be on the
        # current loop.  Register it so the fast path works next time.
        if (self._http_client is not None and
            not self._http_client.is_closed and
            (self._client_loop_id is None or self._client_loop_id == current_loop_id)):
            with self._clients_lock:
                self._clients_by_loop[current_loop_id] = self._http_client
                self._clients_loop_refs[current_loop_id] = current_loop
            self._client_loop_id = current_loop_id
            self._ensure_async_network_resources()
            return self._http_client

        # Fast path: healthy client for this loop.
        if self._is_healthy_client_for_loop(current_loop, current_loop_id):
            with self._clients_lock:
                existing_client = self._clients_by_loop[current_loop_id]
            self._http_client = existing_client
            self._client_loop_id = current_loop_id
            self._ensure_async_network_resources()
            return existing_client

        # Slow path: create a new client for this loop.
        async with self._client_init_lock:
            # Re-check under lock in case another coroutine created it.
            if self._is_healthy_client_for_loop(current_loop, current_loop_id):
                with self._clients_lock:
                    existing_client = self._clients_by_loop[current_loop_id]
                self._http_client = existing_client
                self._client_loop_id = current_loop_id
                self._ensure_async_network_resources()
                return existing_client

            # If there is a stale entry for this loop id (e.g. reused loop id of a
            # closed loop), remove it before creating a fresh client.
            with self._clients_lock:
                stale_client = self._clients_by_loop.get(current_loop_id)
                if stale_client is not None:
                    self._clients_by_loop.pop(current_loop_id, None)
                    self._clients_loop_refs.pop(current_loop_id, None)

            logger.debug("[kalshi] Initializing new HTTP client for loop %s", current_loop_id)
            new_client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    connect=_KALSHI_CONNECT_TIMEOUT,
                    read=_KALSHI_READ_TIMEOUT,
                    write=_KALSHI_WRITE_TIMEOUT,
                    pool=_KALSHI_POOL_TIMEOUT,
                ),
                limits=httpx.Limits(
                    max_connections=200,
                    max_keepalive_connections=50,
                    # Short keepalive: Kalshi's LB half-closes idle sockets and
                    # httpx can't detect a CLOSE_WAIT conn as dead until read,
                    # so POSTs reused dead sockets and hung (2026-09-25 wedge).
                    keepalive_expiry=10.0,
                ),
                headers={
                    "User-Agent": "MERID-Kalshi-Client/1.0",
                    "Content-Type": "application/json"
                },
                verify=get_shared_ssl_context(),
            )

            with self._clients_lock:
                self._clients_by_loop[current_loop_id] = new_client
                self._clients_loop_refs[current_loop_id] = current_loop

            self._http_client = new_client
            self._client_loop_id = current_loop_id
            self._ensure_async_network_resources()
            await self._authenticate()
            return new_client

    async def connect(self) -> None:
        """Initialize HTTP client and authenticate."""
        await self._ensure_client()
        # CRITICAL FIX (2026-08-22): Start the canonical portfolio reconciler
        # once we have an authenticated client.  It publishes the authoritative
        # exposure snapshot that the entry gate and all telemetry consumers use.
        try:
            from merid.event_venues.kalshi.canonical_portfolio_reconciler import (
                get_canonical_portfolio_reconciler,
            )
            await get_canonical_portfolio_reconciler().start()
        except Exception as e:
            logger.warning("[kalshi-client] Failed to start canonical portfolio reconciler: %s", e)
    
    async def _authenticate(self) -> None:
        """Authenticate with Kalshi API."""
        if self._http_client is None:
            raise RuntimeError("HTTP client not initialized before authentication")

        # Support both unified api_key_id and legacy api_key
        api_key = getattr(self.config, 'api_key_id', None) or getattr(self.config, 'api_key', None)
        if api_key and (self.config.private_key_path or getattr(self.config, "private_key_pem", None)):
            # RSA key authentication
            await self._authenticate_rsa()
        elif self.config.email and self.config.password:
            # Email/password authentication
            await self._authenticate_password()
        else:
            logger.debug("No Kalshi credentials provided, operations will fail")
    
    async def _authenticate_password(self) -> None:
        """Authenticate with email/password."""
        try:
            # Support both legacy base_url and unified rest_base_url
            base_url = getattr(self.config, 'rest_base_url', None) or getattr(self.config, 'base_url', None)
            url = f"{base_url}/login"
            response = await self._http_client.post(
                url,
                json={"email": self.config.email, "password": self.config.password}
            )
            response.raise_for_status()
            data = response.json()
            
            self._auth_token = data.get("token")
            self._member_id = data.get("member_id")

            # Update client with auth header
            self._http_client.headers["Authorization"] = f"Bearer {self._auth_token}"

            logger.info(f"Authenticated with Kalshi (member: {self._member_id})")
            self._assert_account_identity()

        except (ConnectionError, RuntimeError, ValueError, httpx.HTTPStatusError) as e:
            # BUG-2: httpx.HTTPStatusError (raised by raise_for_status()) was not caught.
            # STARTUP FIX: Do NOT record auth failures against the circuit breaker.
            # During startup, 10+ agents all call _ensure_client() → _authenticate()
            # simultaneously. If auth fails (network not ready, loop mismatch, etc.),
            # recording 10 failures opens the circuit for 30s, blocking ALL trading.
            # Auth is already retried by _ensure_client() and the per-request retry loop.
            logger.error("[kalshi] Authentication failed (%s): %s", type(e).__name__, e)
            raise

    def _assert_account_identity(self) -> None:
        """Verify the authenticated account matches the configured live account.

        AGENTS.md requires that the account identity match the configured
        intended live account.  When ``MERID_KALSHI_EXPECTED_MEMBER_ID`` (or the
        legacy ``MERID_KALSHI_ACCOUNT_ID``) is configured and the exchange
        reports a different member, fail closed — trading against an unexpected
        account is an environment-safety violation.  When no expectation is
        configured the observed member is only logged (identity is recorded in
        the startup release record via live_runtime_state telemetry).
        """
        expected = (
            os.environ.get("MERID_KALSHI_EXPECTED_MEMBER_ID")
            or os.environ.get("MERID_KALSHI_ACCOUNT_ID")
            or ""
        ).strip()
        # 2026-10-28: member_id is only returned by the password-login
        # endpoint; RSA-signed requests never expose it.  Under RSA the
        # account-bound identity anchor is the API key ID itself — pin it
        # via MERID_KALSHI_EXPECTED_API_KEY_ID so a drifted or wrong-account
        # credential fails closed at startup instead of only logging.
        expected_key = (
            os.environ.get("MERID_KALSHI_EXPECTED_API_KEY_ID") or ""
        ).strip()
        if expected_key:
            api_key = getattr(self.config, "api_key_id", None) or getattr(
                self.config, "api_key", None
            )
            if api_key and api_key != expected_key:
                logger.critical(
                    "[ACCOUNT-IDENTITY-MISMATCH] configured api_key_id does not "
                    "match MERID_KALSHI_EXPECTED_API_KEY_ID — refusing to continue",
                )
                raise RuntimeError(
                    "kalshi account identity mismatch: configured API key does "
                    "not match MERID_KALSHI_EXPECTED_API_KEY_ID"
                )
        if not expected:
            if self._member_id:
                logger.info(
                    "[ACCOUNT-IDENTITY] member_id=%s (no expected account configured; "
                    "set MERID_KALSHI_EXPECTED_MEMBER_ID to enforce)",
                    self._member_id,
                )
            elif expected_key:
                logger.info(
                    "[ACCOUNT-IDENTITY] member_id not exposed by this auth path "
                    "(RSA); identity enforced via MERID_KALSHI_EXPECTED_API_KEY_ID"
                )
            else:
                logger.info(
                    "[ACCOUNT-IDENTITY] member_id not exposed by this auth path "
                    "(RSA); set MERID_KALSHI_EXPECTED_API_KEY_ID to enforce identity"
                )
            return
        if self._member_id and self._member_id != expected:
            logger.critical(
                "[ACCOUNT-IDENTITY-MISMATCH] authenticated member_id=%s does not match "
                "configured MERID_KALSHI_EXPECTED_MEMBER_ID — refusing to continue",
                self._member_id,
            )
            raise RuntimeError(
                "kalshi account identity mismatch: authenticated account does not "
                "match the configured intended live account"
            )
        if not self._member_id:
            if expected_key:
                logger.info(
                    "[ACCOUNT-IDENTITY] member_id not exposed by this auth path "
                    "(RSA); identity enforced via MERID_KALSHI_EXPECTED_API_KEY_ID"
                )
            else:
                logger.warning(
                    "[ACCOUNT-IDENTITY] MERID_KALSHI_EXPECTED_MEMBER_ID configured but "
                    "member_id is not exposed by this auth path; identity unverified — "
                    "set MERID_KALSHI_EXPECTED_API_KEY_ID to enforce under RSA"
                )

    async def _authenticate_rsa(self) -> None:
        """Load RSA private key for per-request signing.

        Kalshi RSA auth signs every request: timestamp_ms + METHOD + path.
        Signature uses PSS padding with SHA-256.

        Key loading priority:
          1. private_key_path (file on disk)
          2. private_key_pem  (inline PEM string from env/settings)

        BUG-3: Uses instance-level cache (self._private_key / self._cached_key_source)
        to prevent demo and live instances from sharing a key object.  No silent
        fallback to password auth — if RSA is configured and fails, raise immediately
        so the operator is forced to fix credentials rather than silently downgrading.
        """
        _this_cache_key = self.config.private_key_path or ("pem" if getattr(self.config, "private_key_pem", None) else "")
        try:
            # Fast path: reuse instance-cached key if same source
            if self._private_key is not None and self._cached_key_source == _this_cache_key:
                self._auth_mode = "rsa"
                logger.debug("Kalshi RSA auth ready (cached)")
                return

            from cryptography.hazmat.primitives import serialization

            pem_bytes: Optional[bytes] = None
            if self.config.private_key_path:
                with open(self.config.private_key_path, "rb") as f:
                    pem_bytes = f.read()
                logger.info("Loaded Kalshi RSA key from file")
            elif getattr(self.config, "private_key_pem", None):
                pem_bytes = self.config.private_key_pem.encode()
                logger.info("Loaded Kalshi RSA key from inline PEM")

            if pem_bytes is None:
                raise ValueError("No RSA key source: set private_key_path or KALSHI_PRIVATE_KEY_PEM")

            self._private_key = serialization.load_pem_private_key(pem_bytes, password=None)
            self._auth_mode = "rsa"
            self._cached_key_source = _this_cache_key
            logger.info("Kalshi RSA auth ready")
            # RSA auth learns member_id lazily (first signed response); still run
            # the identity assertion so a configured expectation is logged/enforced
            # as soon as a member_id is present on this client.
            self._assert_account_identity()
        except ImportError as e:
            # BUG-3: no silent fallback — cryptography is a required dependency for RSA auth
            raise RuntimeError(
                "cryptography package not installed — cannot use RSA auth. "
                "Run: pip install cryptography"
            ) from e
        except (FileNotFoundError, ValueError, OSError) as e:
            # BUG-3: raise unconditionally; do not silently downgrade to password auth
            logger.error("[kalshi] Failed to load RSA key: %s", e)
            raise

    def _sign_headers(self, method: str, path: str) -> Dict[str, str]:
        """
        Generate RSA authentication headers for Kalshi API v2.

        Args:
            method: HTTP method (GET, POST, DELETE)
            path: Full API path (e.g. /trade-api/v2/portfolio/orders)

        Returns:
            Dict with KALSHI-ACCESS-KEY, KALSHI-ACCESS-TIMESTAMP, KALSHI-ACCESS-SIGNATURE

        Note: Kalshi v2 signs timestamp + METHOD + path only (no request body).
        """
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        if not hasattr(self, "_private_key") or self._private_key is None:
            raise RuntimeError("RSA private key not loaded. Check credentials and private_key_path.")

        # Timestamp in milliseconds (Kalshi requires this)
        ts_ms = str(int(replay_time() * 1000))
        # Kalshi signs only the path, never query parameters.
        signing_path = path.split("?")[0]
        message = ts_ms + method.upper() + signing_path
        signature = self._private_key.sign(
            message.encode(),
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        # Support both unified api_key_id and legacy api_key
        api_key = getattr(self.config, 'api_key_id', None) or getattr(self.config, 'api_key', None)
        return {
            "KALSHI-ACCESS-KEY": api_key,
            "KALSHI-ACCESS-TIMESTAMP": ts_ms,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
            "Content-Type": "application/json",
        }
    
    async def close(self) -> None:
        """Close the current event loop's HTTP client and clear auth state.

        Safe to call multiple times (idempotent).  Clients bound to other event
        loops are left for their own teardown to avoid cross-loop aclose() crashes.
        """
        current_loop_id = self._get_current_loop_id()
        if current_loop_id is not None:
            with self._clients_lock:
                client = self._clients_by_loop.pop(current_loop_id, None)
                self._clients_loop_refs.pop(current_loop_id, None)
        else:
            client = self._http_client

        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass

        self._http_client = None
        self._auth_token = None

        if getattr(self, "_public", None) is not None:
            try:
                await self._public.close()
            except Exception:
                pass

    def __del__(self) -> None:
        """CRITICAL FIX: Auto-close client to prevent resource leaks."""
        # Use getattr to handle case where __init__ wasn't fully called
        http_client = getattr(self, '_http_client', None)
        if http_client is not None and not http_client.is_closed:
            # Don't warn for singleton - it has a dedicated cleanup path via close_kalshi_client()
            if getattr(self, '_is_singleton', False):
                return

            # CRITICAL FIX: Attempt to close the client to prevent resource leaks.
            # In __del__ we cannot await, so only call close() when it is a plain
            # synchronous method.  Async clients (httpx.AsyncClient, AsyncMock) must
            # be closed by the caller with await/aclose() or via the singleton path.
            try:
                import inspect
                close_fn = getattr(http_client, 'close', None)
                if close_fn is not None and not inspect.iscoroutinefunction(close_fn):
                    close_fn()
                # Only log once per process to reduce noise
                if not hasattr(self.__class__, '_del_logged'):
                    logger.info(
                        "KalshiVenueClient auto-closed in __del__ to prevent resource leaks. "
                        "Consider using 'async with client:' or call 'await client.close()' explicitly."
                    )
                    self.__class__._del_logged = True
            except Exception as e:
                # Only log errors once per process to reduce noise
                if not hasattr(self.__class__, '_del_error_logged'):
                    logger.warning(f"KalshiVenueClient failed to auto-close in __del__: {e}")
                    self.__class__._del_error_logged = True

    async def __aenter__(self) -> "KalshiVenueClient":
        """Enter async context manager."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Exit async context manager - ensures client is properly closed."""
        await self.close()

    # ------------------------------------------------------------------------
    # Resilient Request Infrastructure
    # ------------------------------------------------------------------------
    
    async def _request_with_resilience(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        operation_name: str = "request",
        headers: Optional[Dict[str, str]] = None,
        retry_write_on_server_error: bool = True,
    ) -> OperationResult[Dict[str, Any]]:
        """
        Execute HTTP request with circuit breaker and retry logic.
        
        This is the core resilient I/O method. All public methods should use this.
        
        Args:
            method: HTTP method (GET, POST, DELETE, etc.)
            path: URL path (appended to base_url)
            params: Query parameters
            json_data: JSON body for POST/PUT
            operation_name: Human-readable name for logging
            headers: Optional additional headers (e.g., Idempotency-Key)
            retry_write_on_server_error: Whether a write that receives a 5xx
                response may be replayed automatically.  Order creation must
                pass False: a 5xx after venue acceptance is ambiguous, and a
                blind replay can open a second live order because
                client_order_id duplicate protection is only guaranteed while
                the original order is open.
            
        Returns:
            OperationResult with parsed JSON data or error
        """
        # Support both legacy base_url and unified rest_base_url
        base_url = getattr(self.config, 'rest_base_url', None) or getattr(self.config, 'base_url', None)
        url = f"{base_url}{path}"
        start_time = replay_time()
        last_error: Optional[Exception] = None
        total_retry_start_time = replay_time()  # Track total retry duration
        # Hoisted out of the loop: exception handlers below need it even when an
        # early failure skipped the per-attempt computation.
        is_write = method.upper() in ("POST", "PUT", "DELETE", "PATCH")
        # In no-blind-replay write mode (order creation), every uncertain
        # post-write outcome returns immediately.  The only retried transport
        # failures are therefore provably pre-send connect/acquire failures or
        # local pre-invocation lifecycle failures.  Track that distinction so
        # order submission does not wedge forever as UNKNOWN when the venue
        # demonstrably never saw the client_order_id.
        submission_safety_mode = bool(is_write and not retry_write_on_server_error)
        write_uncertainty_seen = False
        last_error_definitely_pre_submit = False

        for attempt in range(KALSHI_MAX_RETRIES + 1):
            write_call_invoked = False
            try:
                # CRITICAL FIX: Check if event loop is still running before scheduling work
                # This prevents "cannot schedule new futures after shutdown" errors during shutdown
                try:
                    loop = asyncio.get_running_loop()
                    if loop.is_closed():
                        logger.warning("[kalshi] Event loop is closed - skipping %s request to %s", operation_name, path)
                        return OperationResult.fail(
                            RuntimeError("Event loop is closed"),
                            latency_ms=0,
                            retries=attempt,
                            operation=operation_name,
                            status_code=None,
                            submission_definitely_not_sent=bool(
                                submission_safety_mode and not write_uncertainty_seen
                            ),
                        )
                except RuntimeError:
                    # No running loop - skip the call
                    logger.warning("[kalshi] No running event loop - skipping %s request to %s", operation_name, path)
                    return OperationResult.fail(
                        RuntimeError("No running event loop"),
                        latency_ms=0,
                        retries=attempt,
                        operation=operation_name,
                        status_code=None,
                        submission_definitely_not_sent=bool(
                            submission_safety_mode and not write_uncertainty_seen
                        ),
                    )
                
                # Initialize network resources FIRST - they may have been cleared by
                # event loop mismatch errors or other coroutines
                self._ensure_async_network_resources()
                
                # Token bucket: self-limit before hitting 429s
                if self._rate_limiter is None or self._request_semaphore is None:
                    raise RuntimeError("Rate limiter or request semaphore not initialized")
                await self._rate_limiter.acquire(is_write=is_write)

                # Check circuit breaker before making request
                # Also apply concurrency semaphore to limit in-flight requests
                async with self._request_semaphore:
                    async with self._circuit_breaker:
                        # FIX: Move client acquisition inside semaphore to prevent race
                        # where client gets closed by another coroutine after we get it
                        client = await self._ensure_client()
                        # RSA per-request signing: generate timestamp as late as
                        # possible so it doesn't expire while queued behind the
                        # semaphore or circuit breaker.
                        extra_headers: Dict[str, str] = {}
                        if getattr(self, "_auth_mode", None) == "rsa":
                            full_path = f"/trade-api/v2{path}"
                            extra_headers = self._sign_headers(method.upper(), full_path)

                        # Merge extra headers with custom headers (e.g., Idempotency-Key)
                        merged_headers = extra_headers.copy() if extra_headers else {}
                        if headers:
                            merged_headers.update(headers)
                        
                        if is_replay_active():
                            record = await get_replay_dispatcher().aget(SOURCE_KALSHI_REST)
                            request = httpx.Request(
                                method=method,
                                url=url,
                                params=params,
                                headers=merged_headers if merged_headers else None,
                            )
                            response = build_httpx_response(record, request)
                        else:
                            if is_write:
                                write_call_invoked = True
                            response = await client.request(
                                method=method,
                                url=url,
                                params=params,
                                json=json_data,
                                headers=merged_headers if merged_headers else None,
                            )
                            if is_write:
                                # Any HTTP response means the request reached
                                # the venue edge.  Even when a particular status
                                # is normally pre-processing, later local failures
                                # must not rewrite this submission into a proven
                                # pre-send event after retries.
                                write_uncertainty_seen = True
                            # Capture raw response bytes at the boundary for replay.
                            record_ingress(
                                SOURCE_KALSHI_REST,
                                response.content,
                                metadata={
                                    "method": method,
                                    "path": path,
                                    "url": str(response.request.url) if response.request else url,
                                    "status_code": response.status_code,
                                },
                            )
                    
                    latency_ms = (replay_time() - start_time) * 1000
                    
                    # Check for retryable status codes
                    if response.status_code in KALSHI_RETRY_STATUSES:
                        # A 5xx response to an exposure-increasing write is not
                        # proof of non-acceptance: the venue may have accepted
                        # the order and then failed while producing the
                        # response.  Replaying that request can create a second
                        # live order when the first one filled immediately (the
                        # client_order_id is no longer duplicate-protected once
                        # the original is closed).  Surface the ambiguity for
                        # client_order_id readback instead.  429 remains safe
                        # to retry because it is a pre-processing rate-limit
                        # rejection.
                        if (
                            is_write
                            and not retry_write_on_server_error
                            and response.status_code != 429
                        ):
                            error = httpx.HTTPStatusError(
                                f"Ambiguous write server response: {response.status_code}",
                                request=response.request,
                                response=response,
                            )
                            logger.warning(
                                f"[kalshi] {operation_name} ambiguous write response "
                                f"{response.status_code} — NOT retrying; outcome must be reconciled"
                            )
                            emit_api_metrics(
                                endpoint=path,
                                method=method,
                                duration_seconds=latency_ms / 1000,
                                status_code=response.status_code,
                                success=False,
                            )
                            return OperationResult.fail(
                                error,
                                latency_ms=latency_ms,
                                retries=attempt,
                                operation=operation_name,
                                status_code=response.status_code,
                                ambiguous_write_response=True,
                            )

                        if attempt < KALSHI_MAX_RETRIES:
                            # Check total retry duration to prevent indefinite retries
                            total_retry_duration = replay_time() - total_retry_start_time
                            if total_retry_duration >= KALSHI_MAX_TOTAL_RETRY_DURATION_S:
                                logger.error(
                                    f"[kalshi] {operation_name} exceeded max total retry duration "
                                    f"({KALSHI_MAX_TOTAL_RETRY_DURATION_S}s). Giving up after {attempt + 1} attempts."
                                )
                                error = httpx.HTTPStatusError(
                                    f"Max total retry duration exceeded: {KALSHI_MAX_TOTAL_RETRY_DURATION_S}s",
                                    request=response.request,
                                    response=response,
                                )
                                # Emit API metrics for failed request
                                emit_api_metrics(
                                    endpoint=path,
                                    method=method,
                                    duration_seconds=latency_ms / 1000,
                                    status_code=response.status_code,
                                    success=False,
                                )
                                return OperationResult.fail(
                                    error,
                                    latency_ms=latency_ms,
                                    retries=attempt,
                                    operation=operation_name,
                                    status_code=response.status_code,
                                )
                            
                            # Jittered exponential backoff: base^attempt * [1.0, 2.0)
                            # Prevents thundering herd when services recover
                            base_wait = KALSHI_BACKOFF_BASE ** attempt
                            jitter = 1.0 + replay_random()  # Uniform [1.0, 2.0)
                            
                            # For 429, honour Retry-After header if present and larger
                            if response.status_code == 429:
                                retry_after = response.headers.get("Retry-After")
                                try:
                                    ra_seconds = float(retry_after) if retry_after else 0
                                    wait_time = max(base_wait * jitter, ra_seconds)
                                except (ValueError, TypeError):
                                    wait_time = base_wait * jitter
                                logger.warning(
                                    f"[kalshi] {operation_name} rate-limited (429), "
                                    f"Retry-After={retry_after}, sleeping {wait_time:.2f}s (attempt {attempt + 1})"
                                )
                            else:
                                wait_time = base_wait * jitter
                                logger.debug(
                                    f"[kalshi] {operation_name} returned {response.status_code}, "
                                    f"retrying in {wait_time:.2f}s (attempt {attempt + 1})"
                                )
                            await asyncio.sleep(wait_time)
                            continue
                        else:
                            error = httpx.HTTPStatusError(
                                f"Max retries exceeded: {response.status_code}",
                                request=response.request,
                                response=response,
                            )
                            
                            # Emit API metrics for failed request
                            emit_api_metrics(
                                endpoint=path,
                                method=method,
                                duration_seconds=latency_ms / 1000,
                                status_code=response.status_code,
                                success=False,
                            )
                            
                            return OperationResult.fail(
                                error,
                                latency_ms=latency_ms,
                                retries=attempt,
                                operation=operation_name,
                                status_code=response.status_code,
                            )
                    
                    # Auth errors — log details and attempt re-auth once
                    if response.status_code in (401, 403):
                        body_text = response.text[:200] if response.text else ""
                        # 2026-09-27: header_timestamp_expired means the signed
                        # request aged out while queued in the HTTP pool / in
                        # flight before reaching Kalshi's auth layer.  The
                        # credentials are fine — no _authenticate() needed; the
                        # loop re-signs with a fresh timestamp on the next
                        # attempt before the request is sent.
                        if (
                            response.status_code == 401
                            and "timestamp_expired" in body_text
                            and attempt < KALSHI_MAX_RETRIES
                        ):
                            logger.warning(
                                f"[kalshi] {operation_name} header_timestamp_expired — "
                                f"re-signing with fresh timestamp and retrying "
                                f"(attempt {attempt + 1}/{KALSHI_MAX_RETRIES + 1})"
                            )
                            await asyncio.sleep(0.5)
                            continue
                        if not getattr(self, '_auth_warned', False):
                            logger.warning(
                                f"[kalshi] {operation_name} auth error "
                                f"{response.status_code}: {body_text}. "
                                f"Check: key ID, private key path, timestamp (ms), "
                                f"signed path starts with /trade-api/v2/"
                            )
                            self._auth_warned = True
                        else:
                            logger.debug(f"[kalshi] {operation_name} auth error {response.status_code} (suppressed)")
                        # Try re-auth once on first 401
                        if response.status_code == 401 and attempt == 0:
                            try:
                                await self._authenticate()
                                logger.debug("[kalshi] Re-authenticated after 401, retrying")
                                continue
                            except Exception as auth_exc:
                                logger.debug(f"[kalshi] Re-auth failed: {auth_exc}")

                        error = httpx.HTTPStatusError(
                            f"Auth error: {response.status_code}",
                            request=response.request,
                            response=response,
                        )
                        
                        # Emit API metrics for auth error
                        emit_api_metrics(
                            endpoint=path,
                            method=method,
                            duration_seconds=latency_ms / 1000,
                            status_code=response.status_code,
                            success=False,
                        )
                        
                        return OperationResult.fail(
                            error,
                            latency_ms=latency_ms,
                            retries=attempt,
                            operation=operation_name,
                            status_code=response.status_code,
                        )

                    # Business errors (400, 422) — bad params, invalid ticker
                    if response.status_code in (400, 422):
                        body_text = response.text[:300] if response.text else ""
                        logger.warning(
                            f"[kalshi] {operation_name} business error "
                            f"{response.status_code}: {body_text}"
                        )
                        error = KalshiBusinessError(
                            body_text,
                            status_code=response.status_code,
                        )
                        
                        # Emit API metrics for business error
                        emit_api_metrics(
                            endpoint=path,
                            method=method,
                            duration_seconds=latency_ms / 1000,
                            status_code=response.status_code,
                            success=False,
                        )
                        
                        return OperationResult.fail(
                            error,
                            latency_ms=latency_ms,
                            retries=attempt,
                            operation=operation_name,
                            status_code=response.status_code,
                        )

                    # Other client errors (4xx) - don't retry
                    if 400 <= response.status_code < 500:
                        # Log the actual error response from Kalshi for debugging
                        error_body = response.text[:500] if response.text else "empty"
                        logger.error(f"[{operation_name}] Client error: {response.status_code} - Response body: {error_body}")
                        error = httpx.HTTPStatusError(
                            f"Client error: {response.status_code}",
                            request=response.request,
                            response=response,
                        )
                        
                        # Emit API metrics for client error
                        emit_api_metrics(
                            endpoint=path,
                            method=method,
                            duration_seconds=latency_ms / 1000,
                            status_code=response.status_code,
                            success=False,
                        )
                        
                        return OperationResult.fail(
                            error,
                            latency_ms=latency_ms,
                            retries=attempt,
                            operation=operation_name,
                            status_code=response.status_code,
                        )
                    
                    # Success
                    response.raise_for_status()
                    data = response.json()
                    
                    # Emit API metrics for successful request
                    emit_api_metrics(
                        endpoint=path,
                        method=method,
                        duration_seconds=latency_ms / 1000,
                        status_code=response.status_code,
                        success=True,
                    )
                    
                    # Reset circuit-open log suppression on success
                    if self._circuit_open_log_count > 0:
                        logger.info(
                            f"[kalshi] Circuit recovered — {self._circuit_open_log_count} calls were blocked"
                        )
                        self._circuit_open_log_count = 0
                    
                    return OperationResult.ok(
                        data,
                        latency_ms=latency_ms,
                        retries=attempt,
                        operation=operation_name,
                    )
                    
            except CircuitOpenError as e:
                # Circuit is open - fail fast
                latency_ms = (replay_time() - start_time) * 1000
                self._circuit_open_log_count += 1
                if self._circuit_open_log_count == 1:
                    self._circuit_open_first_ts = replay_time()
                    logger.warning(f"[kalshi] Circuit OPEN — blocking {operation_name} (retry in {e.time_until_retry:.1f}s)")
                elif self._circuit_open_log_count == 10:
                    elapsed = replay_time() - self._circuit_open_first_ts
                    logger.warning(
                        f"[kalshi] Circuit still OPEN — suppressed {self._circuit_open_log_count} blocked calls in {elapsed:.1f}s"
                    )
                else:
                    logger.debug(f"[kalshi] Circuit open for {operation_name} (suppressed #{self._circuit_open_log_count})")
                
                # Emit API metrics for circuit open
                emit_api_metrics(
                    endpoint=path,
                    method=method,
                    duration_seconds=latency_ms / 1000,
                    status_code=503,  # Service Unavailable for circuit open
                    success=False,
                )
                
                return OperationResult.fail(
                    e,
                    latency_ms=latency_ms,
                    retries=attempt,
                    operation=operation_name,
                    circuit_open=True,
                    submission_definitely_not_sent=bool(
                        submission_safety_mode and not write_uncertainty_seen
                    ),
                )
                
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
                # Connection/acquire failure: the request provably never
                # reached Kalshi, so retrying is safe for reads AND writes.
                # Keep this ahead of the generic TimeoutException handler —
                # Read/Write timeouts are ambiguous for writes, but connect and
                # pool timeouts happen before any request bytes are sent.
                last_error = e
                last_error_definitely_pre_submit = submission_safety_mode
                if attempt < KALSHI_MAX_RETRIES:
                    try:
                        await self._reset_http_client_after_loop_error()
                    except Exception:
                        pass
                    # Jittered exponential backoff
                    wait_time = (KALSHI_BACKOFF_BASE ** attempt) * (1.0 + replay_random())
                    logger.warning(
                        f"[kalshi] {operation_name} connection error, HTTP pool reset, retrying in {wait_time:.2f}s "
                        f"(attempt {attempt + 1}): {e}"
                    )
                    await asyncio.sleep(wait_time)
                    continue

            except httpx.TimeoutException as e:
                last_error = e
                last_error_definitely_pre_submit = False
                if is_write:
                    # A timed-out write may have been accepted server-side —
                    # ambiguous outcome. Surface it for client_order_id
                    # reconciliation instead of blind-retrying.
                    latency_ms = (replay_time() - start_time) * 1000
                    logger.warning(
                        f"[kalshi] {operation_name} ambiguous write timeout "
                        f"({type(e).__name__}) — NOT retrying; outcome must be reconciled"
                    )
                    return OperationResult.fail(
                        e,
                        latency_ms=latency_ms,
                        retries=attempt,
                        operation=operation_name,
                    )
                if attempt < KALSHI_MAX_RETRIES:
                    # A timed-out request on a reused keep-alive connection is
                    # the dead-socket signature (peer FIN/RST invisible to httpx
                    # until read, esp. Windows proactor). Drop the pool so the
                    # retry opens a fresh connection instead of re-hanging.
                    try:
                        await self._reset_http_client_after_loop_error()
                    except Exception:
                        pass
                    # Jittered exponential backoff
                    wait_time = (KALSHI_BACKOFF_BASE ** attempt) * (1.0 + replay_random())
                    logger.warning(
                        f"[kalshi] {operation_name} timeout, HTTP pool reset, retrying in {wait_time:.2f}s "
                        f"(attempt {attempt + 1})"
                    )
                    await asyncio.sleep(wait_time)
                    continue

            except (httpx.ReadError, httpx.RemoteProtocolError) as e:
                # RemoteProtocolError/ReadError is the dead-keep-alive signature:
                # the peer dropped the socket without sending a response.  For
                # READS the pool reset forces the retry onto a fresh connection.
                # For WRITES the submission outcome is ambiguous — the order may
                # have been accepted before the drop — so we must NOT blind-retry;
                # surface the failure and let the router reconcile by
                # client_order_id / exchange order lookup instead.
                last_error = e
                last_error_definitely_pre_submit = False
                if is_write:
                    latency_ms = (replay_time() - start_time) * 1000
                    logger.warning(
                        f"[kalshi] {operation_name} ambiguous write transport error "
                        f"({type(e).__name__}) — NOT retrying; outcome must be reconciled"
                    )
                    return OperationResult.fail(
                        e,
                        latency_ms=latency_ms,
                        retries=attempt,
                        operation=operation_name,
                    )
                if attempt < KALSHI_MAX_RETRIES:
                    try:
                        await self._reset_http_client_after_loop_error()
                    except Exception:
                        pass
                    wait_time = (KALSHI_BACKOFF_BASE ** attempt) * (1.0 + replay_random())
                    logger.warning(
                        f"[kalshi] {operation_name} connection error, HTTP pool reset, retrying in {wait_time:.2f}s "
                        f"(attempt {attempt + 1}): {e}"
                    )
                    await asyncio.sleep(wait_time)
                    continue

            except RuntimeError as e:
                msg = str(e).lower()
                runtime_pre_submit = bool(
                    submission_safety_mode
                    and not write_call_invoked
                    and not write_uncertainty_seen
                )
                last_error = e
                last_error_definitely_pre_submit = runtime_pre_submit
                # Treat any event-loop/executor lifecycle error as a client lifecycle
                # issue.  On Windows/ProactorEventLoop, closed/reused loops raise
                # "cannot schedule new futures after shutdown" or "interpreter shutdown".
                if ("event loop is closed" in msg or
                    "different event loop" in msg or
                    "client has been closed" in msg or
                    "cannot schedule new futures" in msg):
                    if submission_safety_mode and write_call_invoked:
                        # Once httpx has been invoked, the same local runtime
                        # failure is no longer proof that bytes never left the
                        # host.  It is rare, but correctness demands UNKNOWN.
                        latency_ms = (replay_time() - start_time) * 1000
                        logger.warning(
                            f"[kalshi] {operation_name} ambiguous write runtime error "
                            f"({e}) — NOT retrying; outcome must be reconciled"
                        )
                        return OperationResult.fail(
                            e,
                            latency_ms=latency_ms,
                            retries=attempt,
                            operation=operation_name,
                            ambiguous_write_transport=True,
                        )
                    if attempt < KALSHI_MAX_RETRIES:
                        await self._reset_http_client_after_loop_error()
                        logger.warning(
                            "[kalshi] %s event-loop/executor mismatch (%s), HTTP client reset; retry %s/%s",
                            operation_name,
                            e,
                            attempt + 1,
                            KALSHI_MAX_RETRIES + 1,
                        )
                        await asyncio.sleep(0.05)
                        continue
                latency_ms = (replay_time() - start_time) * 1000
                logger.warning(f"[kalshi] {operation_name} RuntimeError after retries: {e}")
                return OperationResult.fail(
                    e,
                    latency_ms=latency_ms,
                    retries=attempt,
                    operation=operation_name,
                    submission_definitely_not_sent=runtime_pre_submit,
                )

            except (OSError, ConnectionResetError, asyncio.InvalidStateError) as e:
                # Windows I/O error recovery (WinError 995, 10038, 10054, etc.)
                # These errors can occur under high load and are often recoverable
                last_error = e
                last_error_definitely_pre_submit = False
                if is_write:
                    # These raw socket errors do not prove whether the request
                    # bytes reached Kalshi.  Replaying a write can duplicate a
                    # create or over-apply a mutation; surface the ambiguous
                    # outcome for deliberate order/fill reconciliation instead.
                    latency_ms = (replay_time() - start_time) * 1000
                    logger.warning(
                        f"[kalshi] {operation_name} ambiguous write transport error "
                        f"({type(e).__name__}) — NOT retrying; outcome must be reconciled"
                    )
                    return OperationResult.fail(
                        e,
                        latency_ms=latency_ms,
                        retries=attempt,
                        operation=operation_name,
                        ambiguous_write_transport=True,
                    )
                exc_str = str(e)
                is_recoverable = False

                # Check for specific Windows error codes
                import sys
                if sys.platform == "win32":
                    win_errors = ["WinError 995", "WinError 10038", "WinError 10054", "WinError 10060"]
                    if any(code in exc_str for code in win_errors):
                        is_recoverable = True
                    # Also check winerror attribute on OSError
                    if isinstance(e, OSError) and hasattr(e, 'winerror'):
                        if e.winerror in {995, 10038, 10054, 10060}:
                            is_recoverable = True

                # InvalidStateError from asyncio is often recoverable
                if isinstance(e, asyncio.InvalidStateError):
                    is_recoverable = True

                if is_recoverable and attempt < KALSHI_MAX_RETRIES:
                    # Use longer backoff for Windows errors - they may need more time
                    wait_time = (KALSHI_BACKOFF_BASE ** attempt) * (1.0 + replay_random()) * 2.0
                    logger.warning(
                        "[kalshi] %s Windows/async I/O error, retrying in %.2fs "
                        "(attempt %s/%s): %s",
                        operation_name,
                        wait_time,
                        attempt + 1,
                        KALSHI_MAX_RETRIES + 1,
                        e,
                    )
                    # Reset client to ensure clean state for retry
                    await self._reset_http_client_after_loop_error()
                    await asyncio.sleep(wait_time)
                    continue

                # Not recoverable or max retries exhausted
                latency_ms = (replay_time() - start_time) * 1000
                logger.error(
                    "[kalshi] %s Windows/async I/O error not recoverable: %s",
                    operation_name,
                    e,
                )
                return OperationResult.fail(
                    e,
                    latency_ms=latency_ms,
                    retries=attempt,
                    operation=operation_name,
                )

            except Exception as e:
                # Unexpected error - don't retry
                latency_ms = (replay_time() - start_time) * 1000
                # Include exception type and first 100 chars of repr for debugging
                error_type = type(e).__name__
                error_detail = repr(e)[:200]
                logger.warning(
                    f"[kalshi] {operation_name} unexpected error: {error_type}: {error_detail}"
                )
                
                # Emit API metrics for unexpected error
                emit_api_metrics(
                    endpoint=path,
                    method=method,
                    duration_seconds=latency_ms / 1000,
                    status_code=500,  # Internal server error for unexpected errors
                    success=False,
                )
                
                return OperationResult.fail(
                    e,
                    latency_ms=latency_ms,
                    retries=attempt,
                    operation=operation_name,
                )
        
        # Max retries exhausted
        latency_ms = (replay_time() - start_time) * 1000
        
        # Emit API metrics for max retries exhausted
        emit_api_metrics(
            endpoint=path,
            method=method,
            duration_seconds=latency_ms / 1000,
            status_code=503,  # Service Unavailable
            success=False,
        )
        latency_ms = (replay_time() - start_time) * 1000
        error = last_error or RuntimeError(f"Max retries exceeded for {operation_name}")
        return OperationResult.fail(
            error,
            latency_ms=latency_ms,
            retries=KALSHI_MAX_RETRIES,
            operation=operation_name,
            submission_definitely_not_sent=bool(
                submission_safety_mode
                and last_error_definitely_pre_submit
                and not write_uncertainty_seen
            ),
        )
    
    @property
    def is_circuit_open(self) -> bool:
        """True if the circuit breaker is currently open (blocking calls).

        Callers can use this to skip batches of requests that would all fail
        immediately, avoiding log noise and wasted latency.
        """
        return self._circuit_breaker.is_open

    def get_circuit_status(self) -> Dict[str, Any]:
        """Get circuit breaker status for monitoring."""
        return self._circuit_breaker.get_stats()
    
    # ------------------------------------------------------------------------
    # Market Data
    # ------------------------------------------------------------------------
    
    # --- NEW helper: convert PublicMarketInfo → EventMarket via existing parsers ---
    def _from_public_market(self, m) -> Optional[EventMarket]:
        """Convert PublicMarketInfo to EventMarket using existing parsers.
        
        DEBUGGING: This method now fails loud with detailed logging to diagnose
        why Kalshi API returns markets_count=1 but catalog reports count=0.
        """
        from .client_public import PublicMarketInfo
        
        # Log the raw payload for debugging
        ticker = getattr(m, 'market_id', 'UNKNOWN') if hasattr(m, 'market_id') else 'UNKNOWN'
        series_ticker = getattr(m, 'series_ticker', 'UNKNOWN') if hasattr(m, 'series_ticker') else 'UNKNOWN'
        logger.debug(
            "[PUBLIC-MARKET-PARSE-ENTRY] ticker=%s series_ticker=%s payload=%s",
            ticker,
            series_ticker,
            m.raw if hasattr(m, 'raw') else str(m)
        )
        
        # Validate required fields before parsing
        if not hasattr(m, 'raw') or not m.raw:
            logger.error(
                "[PUBLIC-MARKET-PARSE-ERROR] ticker=%s series_ticker=%s reason='missing raw payload' payload=%s",
                ticker,
                series_ticker,
                str(m)
            )
            return None
        
        raw = m.raw
        # Kalshi API returns 'ticker' (not 'market_ticker') and 'close_time' (ISO string, not 'close_ts')
        required_fields = ['ticker', 'close_time', 'status']
        missing_fields = [f for f in required_fields if f not in raw or raw[f] is None]
        if missing_fields:
            logger.error(
                "[PUBLIC-MARKET-PARSE-ERROR] ticker=%s series_ticker=%s reason='missing required fields: %s' payload=%s",
                ticker,
                series_ticker,
                missing_fields,
                raw
            )
            return None
        
        # Reuse existing _parse_market / _to_event_market
        try:
            parsed = self._parse_market(raw)
            if not parsed:
                logger.error(
                    "[PUBLIC-MARKET-PARSE-ERROR] ticker=%s series_ticker=%s reason='_parse_market returned None' payload=%s",
                    ticker,
                    series_ticker,
                    raw
                )
                return None
        except Exception as exc:
            logger.error(
                "[PUBLIC-MARKET-PARSE-ERROR] ticker=%s series_ticker=%s reason='_parse_market raised exception: %s' payload=%s",
                ticker,
                series_ticker,
                exc,
                raw,
                exc_info=True
            )
            raise  # Re-raise to surface the error
        
        # Force series_ticker from market_id (existing fix), but only if needed.
        try:
            em = self._to_event_market(parsed)
            if not em:
                logger.error(
                    "[PUBLIC-MARKET-PARSE-ERROR] ticker=%s series_ticker=%s reason='_to_event_market returned None' parsed=%s",
                    ticker,
                    series_ticker,
                    parsed
                )
                return None
        except Exception as exc:
            logger.error(
                "[PUBLIC-MARKET-PARSE-ERROR] ticker=%s series_ticker=%s reason='_to_event_market raised exception: %s' parsed=%s",
                ticker,
                series_ticker,
                exc,
                parsed,
                exc_info=True
            )
            raise  # Re-raise to surface the error
        
        # Apply series_ticker override from market_id
        if hasattr(em, "raw_data") and em.raw_data:
            import re
            mid = em.market_id.upper()
            series_match = re.match(
                r"^(KX[A-Z]+15M|KX[A-Z]+H1|KX[A-Z]+D1|KX[A-Z]+W1|KX[A-Z]+1M|KX[A-Z]+Y|KX[A-Z]+)",
                mid,
            )
            if series_match:
                extracted_series = series_match.group(1)
                em.raw_data["series_ticker"] = extracted_series
                logger.debug(
                    "[SERIES-TICKER-OVERRIDE] market_id=%s extracted_series=%s",
                    em.market_id,
                    extracted_series
                )
            else:
                logger.warning(
                    "[SERIES-TICKER-OVERRIDE-FAILED] market_id=%s no series match",
                    em.market_id
                )
        
        logger.info(
            "[PUBLIC-MARKET-PARSE-SUCCESS] ticker=%s series_ticker=%s market_id=%s",
            ticker,
            em.raw_data.get("series_ticker") if hasattr(em, "raw_data") and em.raw_data else series_ticker,
            em.market_id
        )
        return em
    
    async def list_markets(self, filter_params: Optional[MarketFilter] = None) -> List[EventMarket]:
        """List Kalshi markets.
        
        Returns empty list on failure for backward compatibility.
        Use list_markets_result() for explicit error handling.
        """
        result = await self.list_markets_result(filter_params)
        return result.unwrap_or([])
    
    async def list_markets_result(
        self,
        filter_params: Optional[MarketFilter] = None
    ) -> OperationResult[List[EventMarket]]:
        """List Kalshi markets (public discovery path, hardened)."""
        filter_params = filter_params or MarketFilter()
        desired = filter_params.limit

        # Discovery only supports `search` as series_ticker + active_only (status=open).
        if not filter_params.search:
            return OperationResult.fail(
                "list_markets_result requires search=series_ticker for public discovery",
                latency_ms=0.0,
                retries=0,
            )

        series_ticker = filter_params.search

        # Freshness cutoff: configurable via settings, disabled by default
        # Only apply if KALSHI_MIN_CLOSE_SECONDS_AGO is set in config
        from merid.settings import settings as _settings
        min_close_ts = None
        if _settings.KALSHI_MIN_CLOSE_SECONDS_AGO is not None and _settings.KALSHI_MIN_CLOSE_SECONDS_AGO > 0:
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(seconds=_settings.KALSHI_MIN_CLOSE_SECONDS_AGO)
            min_close_ts = int(cutoff.timestamp())
            logger.info(
                "list_markets_result: applying freshness cutoff series=%s min_close_ts=%s (KALSHI_MIN_CLOSE_SECONDS_AGO=%s)",
                series_ticker,
                min_close_ts,
                _settings.KALSHI_MIN_CLOSE_SECONDS_AGO
            )
        else:
            logger.info(
                "list_markets_result: freshness cutoff disabled series=%s (KALSHI_MIN_CLOSE_SECONDS_AGO=%s)",
                series_ticker,
                _settings.KALSHI_MIN_CLOSE_SECONDS_AGO
            )

        try:
            public_markets = await self._public.list_open_markets_for_series(
                series_ticker=series_ticker,
                min_close_ts=min_close_ts,
            )
        except Exception as exc:
            return OperationResult.fail(str(exc), latency_ms=0.0, retries=0)

        total = len(public_markets)

        # Adapt to your EventMarket type.
        event_markets: List[EventMarket] = []
        for m in public_markets:
            em = self._from_public_market(m)
            if em:
                event_markets.append(em)

        # Respect desired limit.
        return OperationResult.ok(
            event_markets[:desired],
            latency_ms=0.0,
            retries=0,
        )
    
    async def get_market(self, market_id: str) -> Optional[EventMarket]:
        """Get market details by ticker.
        
        Returns None on failure for backward compatibility.
        Use get_market_result() for explicit error handling.
        """
        result = await self.get_market_result(market_id)
        return result.unwrap_or(None)
    
    async def get_market_result(self, market_id: str) -> OperationResult[Optional[EventMarket]]:
        """Get market details with explicit result."""
        result = await self._request_with_resilience(
            "GET", f"/markets/{market_id}", operation_name=f"get_market({market_id})"
        )
        
        # LAG CLASSIFICATION: Track REST latency for lag detection
        if result.success and result.latency_ms > 0:
            try:
                from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
                store = get_kalshi_market_state_store()
                if store:
                    store._update_rest_latency_tracking(result.latency_ms)
            except Exception as e:
                # Don't fail the request if lag tracking fails
                pass
        
        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )
        
        market = self._parse_market(result.data.get("market", result.data))
        return OperationResult.ok(
            self._to_event_market(market) if market else None,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )
    
    async def get_orderbook(self, market_id: str, outcome_id: Optional[str] = None) -> Optional[VenueOrderBook]:
        """Get order book for a market.
        
        Returns None on failure for backward compatibility.
        Use get_orderbook_result() for explicit error handling.
        """
        result = await self.get_orderbook_result(market_id, outcome_id)
        return result.unwrap_or(None)
    
    async def get_orderbook_result(
        self, market_id: str, outcome_id: Optional[str] = None
    ) -> OperationResult[Optional[VenueOrderBook]]:
        """Get order book with explicit result."""
        result = await self._request_with_resilience(
            "GET", f"/markets/{market_id}/orderbook", operation_name=f"get_orderbook({market_id})"
        )
        
        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )
        
        return OperationResult.ok(
            self._to_venue_orderbook(result.data, market_id),
            latency_ms=result.latency_ms,
            retries=result.retries,
        )
    
    async def list_events(
        self, series_ticker: Optional[str] = None, limit: int = 100
    ) -> OperationResult[List[Dict[str, Any]]]:
        """List Kalshi events with cursor-based pagination.

        Supports filtering by series_ticker and automatically pages through
        all results up to the specified limit.

        Args:
            series_ticker: Optional series ticker to filter events
            limit: Maximum number of events to fetch (default 100)

        Returns:
            OperationResult containing list of event dictionaries
        """
        all_events: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        page_size = min(limit, 200)  # Kalshi max per page
        max_pages = max(1, (limit + page_size - 1) // page_size)

        for _ in range(max_pages):
            params: Dict[str, Any] = {"limit": page_size}
            if series_ticker:
                params["series_ticker"] = series_ticker
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/events", params=params, operation_name="list_events"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if all_events:
                    logger.warning(f"list_events: Partial failure, returning {len(all_events)} events")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            events = result.data.get("events", [])
            all_events.extend(events)

            cursor = result.data.get("cursor")
            if not cursor or len(all_events) >= limit:
                break

        return OperationResult.ok(
            all_events[:limit],
            latency_ms=total_latency,
            retries=total_retries,
        )

    # ------------------------------------------------------------------------
    # Trading
    # ------------------------------------------------------------------------

    async def list_series(
        self, limit: int = 200
    ) -> OperationResult[List[Dict[str, Any]]]:
        """List all series with cursor-based pagination.

        Args:
            limit: Maximum number of series to fetch (default 200)

        Returns:
            OperationResult containing list of series dictionaries
        """
        all_series: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        page_size = min(limit, 200)
        max_pages = max(1, (limit + page_size - 1) // page_size)

        for _ in range(max_pages):
            params: Dict[str, Any] = {"limit": page_size}
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/series", params=params, operation_name="list_series"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if all_series:
                    logger.warning(f"list_series: Partial failure, returning {len(all_series)} series")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            series_list = result.data.get("series", [])
            all_series.extend(series_list)

            cursor = result.data.get("cursor")
            if not cursor or len(all_series) >= limit:
                break

        return OperationResult.ok(
            all_series[:limit],
            latency_ms=total_latency,
            retries=total_retries,
        )

    async def get_series(self, series_ticker: str) -> OperationResult[Optional[Dict[str, Any]]]:
        """Get a single series by ticker.

        Args:
            series_ticker: The series ticker identifier

        Returns:
            OperationResult containing series dict or None if not found
        """
        result = await self._request_with_resilience(
            "GET", f"/series/{series_ticker}", operation_name=f"get_series({series_ticker})"
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        return OperationResult.ok(
            result.data.get("series", result.data),
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def list_multivariate_events(
        self,
        series_ticker: Optional[str] = None,
        collection_ticker: Optional[str] = None,
        limit: int = 200,
    ) -> OperationResult[List[Dict[str, Any]]]:
        """List multivariate events with cursor-based pagination.

        Supports filtering by series_ticker and collection_ticker.

        Args:
            series_ticker: Optional series ticker to filter events
            collection_ticker: Optional collection ticker to filter events
            limit: Maximum number of events to fetch (default 200, max 200)

        Returns:
            OperationResult containing list of multivariate event dicts
        """
        all_events: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        page_size = min(limit, 200)
        max_pages = max(1, (limit + page_size - 1) // page_size)

        for _ in range(max_pages):
            params: Dict[str, Any] = {"limit": page_size}
            if series_ticker:
                params["series_ticker"] = series_ticker
            if collection_ticker:
                params["collection_ticker"] = collection_ticker
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/multivariate/events", params=params, operation_name="list_multivariate_events"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if all_events:
                    logger.warning(f"list_multivariate_events: Partial failure, returning {len(all_events)} events")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            events = result.data.get("events", [])
            all_events.extend(events)

            cursor = result.data.get("cursor")
            if not cursor or len(all_events) >= limit:
                break

        return OperationResult.ok(
            all_events[:limit],
            latency_ms=total_latency,
            retries=total_retries,
        )

    async def get_portfolio_history(
        self, limit: int = 200
    ) -> OperationResult[Dict[str, Any]]:
        """Get portfolio history for PnL calculation.

        Paginates through portfolio history and aggregates realized PnL and fees.

        Args:
            limit: Maximum number of history entries per page

        Returns:
            OperationResult containing dict with realized_pnl, fees_paid, net_pnl
        """
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        realized_pnl = Decimal("0")
        fees_paid = Decimal("0")
        entries_count = 0
        max_pages = 50  # P0-4 FIX: Prevent unbounded pagination
        page = 0

        while page < max_pages:
            params: Dict[str, Any] = {"limit": limit}
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/portfolio/history", params=params, operation_name="get_portfolio_history"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if entries_count > 0:
                    logger.warning(f"get_portfolio_history: Partial failure, returning {entries_count} entries")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            data = result.data or {}
            history = data.get("history", [])

            for entry in history:
                realized_pnl += Decimal(str(entry.get("realized_pnl", 0)))
                fees_paid += Decimal(str(entry.get("fees_paid", 0)))
                entries_count += 1

            cursor = data.get("cursor")
            if not cursor:
                break
            page += 1

        if cursor:
            logger.warning(f"get_portfolio_history: Hit max_pages limit ({max_pages}), returning partial data")

        net_pnl = realized_pnl - fees_paid

        return OperationResult.ok(
            {
                "realized_pnl": realized_pnl,
                "fees_paid": fees_paid,
                "net_pnl": net_pnl,
                "entries_count": entries_count,
            },
            latency_ms=total_latency,
            retries=total_retries,
        )
    
    async def place_order(self, order: VenueOrder) -> Optional[PlacedOrder]:
        """Place order on Kalshi.
        
        Returns None on failure for backward compatibility.
        Use place_order_result() for explicit error handling.
        """
        result = await self.place_order_result(order)
        return result.unwrap_or(None)
    
    async def place_order_result(
        self,
        order: VenueOrder,
        order_group_id: Optional[str] = None,
        self_trade_prevention_type: Optional[str] = None,
        exchange_index: Optional[int] = None,
    ) -> OperationResult[Optional[PlacedOrder]]:
        """Place order with explicit result.

        Kalshi V2 order format:
          POST /portfolio/events/orders
          {ticker, side, count, price, time_in_force, self_trade_prevention_type, client_order_id, exchange_index}

        Args:
            order: VenueOrder to place
            order_group_id: Optional order group ID for aggregate limits
            self_trade_prevention_type: Optional STP mode (e.g., "taker_at_cross")
            exchange_index: Optional Kalshi exchange shard index (e.g. 2 for crypto 15m)
        """
        # PRODUCTION SAFETY: Block manual test order pathways unless explicitly allowed
        # Orders should flow through agent grid → risk manager → order router pipeline
        # Direct client order placement is for testing only
        _allow_manual = os.getenv("DEBUG_ALLOW_MANUAL_ORDERS", "false").strip().lower() in ("true", "1", "yes")
        if not _allow_manual:
            # Check if this is a manual order (not from order_router)
            # Order router sets source to one of the known automated pipeline sources;
            # manual orders typically don't set a known source.
            _allowed_sources = frozenset({
                "agent_grid",
                "merid.prediction.agent_grid_15m",
                "position_monitor_exit",
                "position_monitor_exit_retry",
                "market_maker_15m",
                "resting_bracket_take_profit",
                "resting_bracket_stop_loss",
                "stop_candidate",
                "stop_candidate_reducer",
            })
            _is_manual = True
            if hasattr(order, "source") and getattr(order, "source") in _allowed_sources:
                _is_manual = False

            if _is_manual:
                logger.warning(
                    "[MANUAL-ORDER-BLOCKED] Direct client order placement blocked. "
                    "Set DEBUG_ALLOW_MANUAL_ORDERS=true to enable for testing. "
                    "Production orders should flow through agent grid → risk manager → order router. "
                    "ticker=%s side=%s size=%s source=%s",
                    order.market_id, order.side, order.size, getattr(order, "source", None)
                )
                return OperationResult.fail(
                    "Manual order placement blocked - use agent grid pipeline or set DEBUG_ALLOW_MANUAL_ORDERS=true",
                    latency_ms=0.0,
                    retries=0,
                )

        # EXECUTION RISK FIREWALL TOKEN: reduce-only / exit orders must carry
        # a valid firewall approval token in production. Unapproved direct client
        # bypasses are rejected even if the source guard passed.
        if getattr(order, "reduce_only", False) or order.side == "sell":
            try:
                from merid.event_venues.kalshi.execution_risk_firewall import ExecutionRiskFirewall
                from merid.settings import settings

                fw = ExecutionRiskFirewall.get_instance()
                _observe_only = (
                    os.getenv("MERID_EXIT_FIREWALL_OBSERVE_ONLY", "").strip().lower()
                    in ("true", "1", "yes")
                )
                if settings.is_production and not _observe_only and not _allow_manual:
                    approval = getattr(order, "firewall_approval_id", None)
                    if not approval:
                        logger.critical(
                            "[CLIENT-FIREWALL-REJECT] ticker=%s client_order_id=%s "
                            "reduce_only/exit order missing firewall approval token",
                            order.market_id, getattr(order, "client_order_id", None)
                        )
                        return OperationResult.fail(
                            "firewall:missing_approval_token",
                            latency_ms=0.0,
                            retries=0,
                        )
                    decision = fw.get_decision(getattr(order, "client_order_id", None) or "")
                    if not decision or decision.decision_id != approval:
                        logger.critical(
                            "[CLIENT-FIREWALL-REJECT] ticker=%s client_order_id=%s "
                            "invalid firewall approval token",
                            order.market_id, getattr(order, "client_order_id", None)
                        )
                        return OperationResult.fail(
                            "firewall:invalid_approval_token",
                            latency_ms=0.0,
                            retries=0,
                        )
                    # APPROVAL BINDING (2026-10-17): the token approves a
                    # specific order, not a reusable capability.  Any
                    # post-approval mutation of a protected field is a
                    # rejection — the economics transmitted must equal the
                    # economics approved.  (Account scope is bound by the
                    # authenticated client credential; orders carry no
                    # per-order account field.)
                    _mismatches = fw.approval_mismatches(order, decision)
                    if _mismatches:
                        logger.critical(
                            "[CLIENT-FIREWALL-REJECT] ticker=%s client_order_id=%s "
                            "approval-binding mismatch: %s",
                            order.market_id, getattr(order, "client_order_id", None),
                            ";".join(_mismatches),
                        )
                        return OperationResult.fail(
                            f"firewall:approval_binding_mismatch:{';'.join(_mismatches)}",
                            latency_ms=0.0,
                            retries=0,
                        )
            except Exception as exc:
                logger.critical("[CLIENT-FIREWALL-ERROR] %s", exc, exc_info=True)
                return OperationResult.fail(
                    f"firewall:client_check_error:{exc}",
                    latency_ms=0.0,
                    retries=0,
                )
        
        # FINAL SAFETY NET: GlobalExecutionGuard at lowest level
        # CRITICAL FIX: Disabled deprecated GlobalExecutionGuard check
        # Production stack uses UnifiedRiskManager (called from order_router.py)
        # GlobalExecutionGuard is deprecated and was using incorrect 0.5% cycle cap
        # instead of 5% from profile, causing all orders to be rejected
        # Risk checks are now handled by UnifiedRiskManager in order_router.py

        # Use market_id directly as the ticker - it should already be in Kalshi's format
        # from the market catalog. DO NOT normalize here - normalization is for internal
        # grouping only and can break the actual Kalshi ticker format.
        # Example: KXETH15M-26APR192030-30 is VALID from Kalshi catalog
        #          KXETH-15M-26APR192030-30 is INVALID (normalization incorrectly adds dash)
        ticker = order.market_id

        # Pre-send validation: verify ticker exists in catalog to prevent 404s
        valid, error_msg = await _validate_ticker_exists(ticker)
        if not valid:
            logger.error(f"[KALSHI_PRE_SEND_VALIDATION] Rejecting order for invalid ticker: {error_msg}")
            return OperationResult.fail(
                error_msg or f"Invalid ticker: {ticker}",
                latency_ms=0.0,
                retries=0,
            )

        # CRITICAL FIX (2026-08-07): Kalshi V2 uses a single book (bid/ask) and
        # cannot express "buy no" / "sell no" as the user's action. A V2 "ask"
        # order is the counterparty's "sell yes", so notifications/positions
        # always show the inverted counterparty label. The legacy V1 endpoint
        # still accepts action/side directly and shows the user's intended
        # direction. Opt-in via KALSHI_ORDER_API_VERSION=legacy; default is v2.
        order_api_version = os.getenv("KALSHI_ORDER_API_VERSION", "v2").strip().lower()
        if order_api_version in ("legacy", "v1"):
            return await self._place_order_legacy(
                order,
                order_group_id=order_group_id,
                self_trade_prevention_type=self_trade_prevention_type,
                exchange_index=exchange_index,
            )

        # CRITICAL FIX (2026-09-21): Missing outcome/side must fail closed.  The
        # previous ``or "yes"`` / ``or "buy"`` defaults silently converted an
        # undirected order into BUY_YES — a fabricated directional exposure.
        # An order without a canonical outcome and action is semantically
        # undefined; it must be rejected, never defaulted.
        _raw_outcome = (order.outcome_id or "").strip().lower()
        _raw_action = (order.side or "").strip().lower()
        if _raw_outcome not in ("yes", "no"):
            logger.critical(
                "[KALSHI_CLIENT_BLOCKED] Missing/invalid outcome_id=%r for order on %s - "
                "refusing to fabricate a YES/NO direction",
                getattr(order, "outcome_id", None), order.market_id,
            )
            return OperationResult.fail(
                f"Missing or invalid outcome_id: {getattr(order, 'outcome_id', None)!r} (must be 'yes' or 'no')",
                latency_ms=0.0,
                retries=0,
            )
        if _raw_action not in ("buy", "sell"):
            logger.critical(
                "[KALSHI_CLIENT_BLOCKED] Missing/invalid action=%r for order on %s - "
                "refusing to fabricate a buy/sell action",
                getattr(order, "side", None), order.market_id,
            )
            return OperationResult.fail(
                f"Missing or invalid action: {getattr(order, 'side', None)!r} (must be 'buy' or 'sell')",
                latency_ms=0.0,
                retries=0,
            )
        outcome = _raw_outcome
        action = _raw_action

        # ── Resolve raw price in the intent's own price space ──────────────────
        # CRITICAL FIX (2026-08-04): Round dollar prices to nearest cent before
        # converting to cents and again before building the wire string.  Float
        # noise from earlier paths (e.g. sweet-spot math) would otherwise produce
        # wire prices like 0.49060000000000004.
        if order.price is not None:
            _raw_price_decimal = quantize_cents_noise(Decimal(str(order.price)) * Decimal("100"))
            if _raw_price_decimal is None:
                logger.error(
                    "[KALSHI_ORDER_VALIDATION] Non-numeric price for order: %r | ticker=%s outcome=%s type=%s",
                    order.price, ticker, outcome, order.order_type,
                )
                return OperationResult.fail(
                    f"Invalid order price: {order.price!r} (not numeric)",
                    latency_ms=0.0,
                    retries=0,
                )
            _price_direction = "buy_cap" if action == "buy" else "sell_floor"
            _grid_price_decimal = quantize_price_to_grid_cents(
                _raw_price_decimal,
                direction=_price_direction,
                ticker=ticker,
            )
            if _grid_price_decimal is None:
                logger.error(
                    "[KALSHI_ORDER_VALIDATION] Off-grid/out-of-range price for order: %s cents | "
                    "ticker=%s outcome=%s type=%s",
                    _raw_price_decimal, ticker, outcome, order.order_type,
                )
                return OperationResult.fail(
                    f"Invalid order price: {_raw_price_decimal} cents (off executable grid)",
                    latency_ms=0.0,
                    retries=0,
                )
            if _grid_price_decimal != _raw_price_decimal:
                logger.info(
                    "[KALSHI-CLIENT-PRICE-GRID] ticker=%s action=%s outcome=%s price_cents %s -> %s direction=%s",
                    ticker, action, outcome, _raw_price_decimal, _grid_price_decimal, _price_direction,
                )
            raw_price_cents = float(_grid_price_decimal)
            price_source = "order.price"
        else:
            # CRITICAL FIX (2026-09-21): A missing limit price is a missing
            # economic coordinate, not a market order.  The previous default
            # fabricated an arbitrary price that passed the canonical range
            # check, so a price-less intent could submit at a made-up level.
            logger.critical(
                "[KALSHI_CLIENT_BLOCKED] No price provided for %s order on %s - "
                "refusing to fabricate an entry price",
                order.order_type, ticker
            )
            return OperationResult.fail(
                "Missing order price (limit price is required)",
                latency_ms=0.0,
                retries=0,
            )

        # CRITICAL: Reject zero or negative prices
        if raw_price_cents <= 0:
            logger.error(
                "[KALSHI_ORDER_VALIDATION] Invalid price for order: %s cents | "
                "ticker=%s outcome=%s type=%s source=%s",
                raw_price_cents, ticker, outcome, order.order_type, price_source
            )
            return OperationResult.fail(
                f"Invalid order price: {raw_price_cents} cents (must be > 0)",
                latency_ms=0.0,
                retries=0,
            )

        # CRITICAL: Price guard - side-aware canonical entry range.
        # This is the FINAL safety net before API call and applies in the
        # order's own price space (YES or NO) per binary_price_space invariants.
        # Bounded admission lanes apply their own verified band instead.
        if not (getattr(order, "reduce_only", False) or str(getattr(order, "entry_or_exit", "") or "").lower() in ("exit", "close")):
            if not _entry_price_in_range(order, raw_price_cents, outcome):
                logger.critical(
                    "[KALSHI_CLIENT_BLOCKED] Price outside side-aware canonical range: price=%dc side=%s | ticker=%s outcome=%s lane=%s",
                    raw_price_cents, outcome, ticker, outcome,
                    getattr(order, "decision_lane", None),
                )
                return OperationResult.fail(
                    f"Price outside canonical range: price={raw_price_cents}c side={outcome}",
                    latency_ms=0.0,
                    retries=0,
                )

        # ── Single canonical legacy-to-V2 conversion ───────────────────────────
        # Kalshi V2 /portfolio/events/orders uses BookSide only: "bid" or "ask".
        # The wire price is always quoted in YES-space cents.  The mapping is:
        #   BUY_YES  @ Y -> bid @ Y
        #   SELL_YES @ Y -> ask @ Y
        #   BUY_NO   @ N -> ask @ (100 - N)
        #   SELL_NO  @ N -> bid @ (100 - N)
        try:
            kalshi_side, yes_space_price_cents = legacy_to_v2(action, outcome, raw_price_cents)
        except ValueError as e:
            logger.error(
                "[KALSHI-LEGACY-TO-V2] Invalid legacy direction for ticker=%s: %s",
                ticker, e
            )
            return OperationResult.fail(
                f"Invalid legacy direction: action={action}, outcome={outcome}",
                latency_ms=0.0,
                retries=0,
            )

        # Decisive invariant: the only allowed transformation is the 100-p complement
        # for NO-side orders.  Log the full intent-to-wire audit record here.
        _raw_price_decimal_exact = quantize_cents_noise(raw_price_cents)
        if outcome == "no" and _raw_price_decimal_exact is not None:
            expected_yes_price_decimal = Decimal("100") - _raw_price_decimal_exact
        else:
            expected_yes_price_decimal = _raw_price_decimal_exact
        yes_space_price_decimal = quantize_cents_noise(yes_space_price_cents)
        if (
            yes_space_price_decimal is None
            or expected_yes_price_decimal is None
            or yes_space_price_decimal != expected_yes_price_decimal
        ):
            logger.critical(
                "[KALSHI-PRICE-SPACE-INVARIANT] ticker=%s action=%s outcome=%s "
                "raw_price=%sc yes_space_price=%sc expected=%sc",
                ticker, action, outcome, raw_price_cents, yes_space_price_cents, expected_yes_price_decimal
            )
            return OperationResult.fail(
                f"Price-space invariant violation: yes_space_price={yes_space_price_cents} "
                f"expected={expected_yes_price_decimal}",
                latency_ms=0.0,
                retries=0,
            )

        yes_space_price_cents = float(yes_space_price_decimal)
        _price_dollars = yes_space_price_decimal / Decimal("100")
        wire_price = f"{_price_dollars:.4f}"

        canonical_coid = getattr(order, "client_order_id", None) or getattr(order, "idempotency_key", None)
        if not canonical_coid:
            # In manual/test mode a VenueOrder may reach the client without a
            # pre-finalized client_order_id. Generate a durable UUID and attach it
            # to the order so retries reuse the same idempotency key.
            if _allow_manual:
                canonical_coid = f"merid_{uuid.uuid4().hex[:20]}"
                order.client_order_id = canonical_coid
                logger.warning(
                    "[KALSHI-V2-WIRE] auto-generated client_order_id=%s for ticker=%s (manual mode)",
                    canonical_coid,
                    ticker,
                )
            else:
                logger.critical(
                    "[KALSHI-V2-WIRE] client_order_id missing for ticker=%s; failing closed",
                    ticker,
                )
                return OperationResult.fail(
                    "client_order_id missing",
                    latency_ms=0.0,
                    retries=0,
                )

        # count_fp is the canonical fixed-point quantity.  Both ``count`` and
        # ``count_fp`` are sent as fixed-point strings so they always agree; the
        # API documents that both fields must match when both are supplied.
        count_fp_str = _format_count_fp(order.size)
        count_str = count_fp_str

        # Resolve exchange shard from explicit argument or the order itself.
        # Kalshi crypto 15m markets live on exchange_index=2; routing without it
        # lands on the default shard and produces a 404 market_not_found.
        _wire_exchange_index = exchange_index if exchange_index is not None else getattr(order, "exchange_index", None)

        # ── Self-Trade Prevention (STP) ───────────────────────────────────────
        # Resolve deliberately: explicit argument > order attribute > default.
        # Kalshi V2 valid values are "taker_at_cross" and "maker"; never leave it unset.
        _stp = (self_trade_prevention_type or getattr(order, "self_trade_prevention_type", None) or "taker_at_cross").lower()
        if _stp not in ("taker_at_cross", "maker"):
            logger.critical(
                "[KALSHI-CLIENT-BLOCKED] Invalid STP mode for ticker=%s: %s",
                ticker, _stp
            )
            return OperationResult.fail(
                f"Invalid self_trade_prevention_type: {_stp}",
                latency_ms=0.0,
                retries=0,
            )

        # ── Max Execution Cost guard (marketable orders only) ──────────────────
        # The cap is derived from fee-aware EV math (all_in_cost + ev_net = break-even).
        # For limit orders this is a redundant bound; for marketable IOC/FOK orders it
        # is the worst total cost we are willing to accept before the trade becomes
        # negative EV due to slippage.
        tif = (getattr(order, "time_in_force", None) or "GTC").strip().upper()
        is_marketable = tif in ("IOC", "FOK", "IMMEDIATE_OR_CANCEL", "FILL_OR_KILL") or order.order_type == "market"
        _max_cost_cents = getattr(order, "max_execution_cost_cents", None)
        if is_marketable and _max_cost_cents is not None:
            if UNIFIED_SIZING_AVAILABLE:
                try:
                    _fee_cents = compute_fee_cents(raw_price_cents)
                except Exception:
                    _fee_cents = 0.0
            else:
                _fee_cents = 0.0
            _all_in_per_contract = float(raw_price_cents) + float(_fee_cents)
            _total_cost_cents = float(order.size) * _all_in_per_contract
            if _total_cost_cents > _max_cost_cents:
                logger.critical(
                    "[MAX-EXECUTION-COST-BLOCKED] ticker=%s cost=%.2fc cap=%sc size=%s price=%sc fee=%sc",
                    ticker, _total_cost_cents, _max_cost_cents,
                    order.size, raw_price_cents, _fee_cents,
                )
                return OperationResult.fail(
                    f"max_execution_cost_exceeded: estimated={_total_cost_cents:.2f}c cap={_max_cost_cents}c",
                    latency_ms=0.0,
                    retries=0,
                )
            logger.info(
                "[MAX-EXECUTION-COST-OK] ticker=%s cost=%.2fc cap=%sc size=%s price=%sc fee=%sc",
                ticker, _total_cost_cents, _max_cost_cents,
                order.size, raw_price_cents, _fee_cents,
            )

        kalshi_order: Dict[str, Any] = {
            "ticker": ticker,
            "side": kalshi_side,           # V2 BookSide: "bid" (outcome=yes) or "ask" (outcome=no)
            "count": count_str,            # V2 API requires count as string
            "type": order.order_type,       # "limit" or "market" (legacy helper, V2 ignores it)
            "client_order_id": canonical_coid,
            "self_trade_prevention_type": _stp,  # V2 API required field (valid values: taker_at_cross, maker)
            "reduce_only": getattr(order, "reduce_only", False),
            "price": wire_price,
        }
        if _wire_exchange_index is not None:
            kalshi_order["exchange_index"] = _wire_exchange_index

        kalshi_order["count_fp"] = count_fp_str

        # Kalshi Trade API v2: enum is good_till_canceled | immediate_or_cancel | fill_or_kill
        kalshi_order["time_in_force"] = merid_time_in_force_to_kalshi_api(
            getattr(order, "time_in_force", None) or "GTC"
        )

        # CRITICAL FIX (2026-08-19): Kalshi V2 CreateOrderRequest uses the field name
        # ``expiration_time`` (an absolute timestamp), not ``expiration_ts``.  The
        # live API currently expects a Unix-epoch *seconds* integer; passing
        # nanoseconds causes a 400 "expiration_time must be in seconds" rejection.
        # IOC/FOK never carry an expiration.
        if kalshi_order["time_in_force"] == "good_till_canceled":
            exp_ts = getattr(order, "expiration_ts", None)
            if exp_ts is not None:
                try:
                    kalshi_order["expiration_time"] = int(exp_ts)
                except (ValueError, TypeError):
                    logger.warning(
                        "[KALSHI-V2-WIRE] Invalid expiration_ts=%r for ticker=%s; omitting expiration_time",
                        exp_ts, ticker
                    )

        # Add optional STP and order group
        if order_group_id:
            kalshi_order["order_group_id"] = order_group_id
        # Note: SelfTradePreventionType is already set in the initial kalshi_order dict (line 1926)
        # This conditional override is removed to ensure the V2-required field is always present
        
        # Add post_only if specified
        if getattr(order, "post_only", False):
            kalshi_order["post_only"] = True

        # CRITICAL GUARD: Kalshi V2 rejects post_only=True with time_in_force in
        # {immediate_or_cancel, fill_or_kill} with "Post_only_but_execution_type_can't_rest",
        # and reduce_only=True with any resting TIF.  This is a fail-closed
        # last-line-of-defense; the order router should never emit such a
        # combination, but if it does we abort the wire call cleanly rather
        # than send a request the endpoint must reject.
        _wire_incompat = validate_kalshi_wire_compat(kalshi_order)
        if _wire_incompat is not None:
            logger.critical(
                "[CLIENT-WIRE-COMPAT-INVARIANT] ticker=%s client_order_id=%s "
                "incompatible order combination: %s; rejecting",
                ticker,
                kalshi_order.get("client_order_id", "N/A"),
                _wire_incompat,
            )
            return OperationResult.fail(
                _wire_incompat,
                latency_ms=0.0,
                retries=0,
            )

        # Add cancel_order_on_pause if specified (default True for fail-closed safety)
        _cancel_on_pause = getattr(order, "cancel_order_on_pause", None)
        if _cancel_on_pause is not None:
            kalshi_order["cancel_order_on_pause"] = bool(_cancel_on_pause)

        # Canonical V2 wire mapping: book_side is the *only* direction field in the
        # CreateOrderV2 request.  Log it explicitly so the human-readable intent is
        # unambiguous (e.g. "SELL_NO" -> bid, "BUY_NO" -> ask).
        logger.info(
            "[KALSHI-V2-WIRE] canonical=%s_%s book_side=%s price=%s yes_space_cents=%s ticker=%s size=%s exchange_index=%s",
            action, outcome, kalshi_side,
            kalshi_order.get("price", "N/A"),
            yes_space_price_cents,
            ticker, order.size,
            _wire_exchange_index,
        )

        # DEBUG: Log kalshi_order dict before sending to API to verify self_trade_prevention_type is present
        logger.info(f"[ORDER-SUBMIT-DEBUG] kalshi_order keys: {list(kalshi_order.keys())}")
        logger.info(f"[ORDER-SUBMIT-DEBUG] self_trade_prevention_type present: {'self_trade_prevention_type' in kalshi_order}, value: {kalshi_order.get('self_trade_prevention_type', 'MISSING')}")
        logger.info(f"[ORDER-SUBMIT-DEBUG] Full kalshi_order JSON: {kalshi_order}")

        # ── Decisive audit trace (submit-time fields) ───────────────────────────
        # This is the single correlated record the audit requires.  Fill-time
        # fields are logged later in a matching record keyed by client_order_id.
        tif = getattr(order, "time_in_force", None) or "GTC"
        trace_record = {
            "event": "submit",
            "intent_id": getattr(order, "intent_id", None),
            "client_order_id": kalshi_order["client_order_id"],
            "ticker": ticker,
            "strategy_thesis": getattr(order, "thesis_side", None),
            "strategy_leg": getattr(order, "entry_or_exit", None),
            "legacy_action": action,
            "legacy_outcome_side": outcome,
            "legacy_price_cents": raw_price_cents,
            "canonical_exposure_before": None,  # filled by position_cache after fill
            "v2_book_side": kalshi_side,
            "v2_yes_price_cents": yes_space_price_cents,
            "reduce_only": kalshi_order.get("reduce_only"),
            "time_in_force": tif,
            "exchange_index": _wire_exchange_index,
            "raw_http_request_body": json.dumps(kalshi_order, sort_keys=True),
        }
        # Invariant: for every BUY_NO / SELL_NO the YES-space price is the 100-p complement.
        if outcome == "no":
            _raw_exact = quantize_cents_noise(raw_price_cents)
            _yes_exact = quantize_cents_noise(yes_space_price_cents)
            expected = (
                Decimal("100") - _raw_exact
                if _raw_exact is not None else None
            )
            if (
                _raw_exact is None
                or _yes_exact is None
                or expected is None
                or _yes_exact != expected
            ):
                logger.critical(
                    "[ORDER-TRACE-INVARIANT-FAIL] client_order_id=%s outcome=no "
                    "legacy_price=%sc v2_yes_price=%sc expected=%sc",
                    kalshi_order["client_order_id"], raw_price_cents,
                    yes_space_price_cents, expected
                )
        logger.info(
            "[ORDER-TRACE-SUBMIT] %s",
            json.dumps(trace_record, default=str, sort_keys=True)
        )

        # Log order submission with key metadata
        logger.info(
            "[ORDER-SUBMIT] client_order_id=%s asset=%s ticker=%s side=%s size=%s price=%s tp=N/A sl=N/A intent=%s",
            kalshi_order.get("client_order_id", "N/A"),
            ticker.split("-")[0] if "-" in ticker else "N/A",  # Extract asset from ticker
            ticker,
            kalshi_order.get("side", "N/A"),
            kalshi_order.get("count_fp", kalshi_order.get("count", "0")),  # fixed-point string (fractional contracts)
            kalshi_order.get("price", "N/A"),  # V2 API uses "price" field
            kalshi_order.get("type", "N/A")
        )

        # CRITICAL FIX (2026-07-17): Add Idempotency-Key header to prevent duplicate orders on retry
        headers = {}
        if hasattr(order, "idempotency_key") and order.idempotency_key:
            headers["Idempotency-Key"] = order.idempotency_key
            logger.info(f"[IDEMPOTENCY-KEY] Using idempotency_key={order.idempotency_key} for order")

        # ── Transport-boundary final-request snapshot (2026-10-26) ──────────
        # Persist the exact serialized body (with the firewall decision's
        # requested-vs-resolved price attribution) immediately before the wire
        # call.  Bounded, credential-free, nonblocking — a snapshot failure
        # cannot prevent submission.
        _request_sent_at = _time.time()
        try:
            _fw_decision = None
            try:
                from merid.event_venues.kalshi.execution_risk_firewall import (
                    ExecutionRiskFirewall,
                )
                _fw_decision = ExecutionRiskFirewall.get_instance().get_decision(
                    canonical_coid
                )
            except Exception:
                _fw_decision = None
            _persist_wire_snapshot({
                "phase": "request",
                "attempt_id": getattr(order, "order_attempt_id", None),
                "intent_id": getattr(order, "intent_id", None),
                "client_order_id": canonical_coid,
                "endpoint_version": "v2",
                "endpoint": "POST /portfolio/events/orders",
                "request_body": kalshi_order,
                "request_body_hash": hashlib.sha256(
                    json.dumps(kalshi_order, sort_keys=True, default=str).encode()
                ).hexdigest(),
                "request_sent_at": _request_sent_at,
                "requested_limit_cents": getattr(
                    _fw_decision, "requested_limit_cents", None
                ),
                "resolved_limit_cents": raw_price_cents,
                "serialized_price": wire_price,
                "serialized_side": kalshi_order.get("side"),
                "serialized_quantity": count_fp_str,
                "execution_mode": getattr(_fw_decision, "execution_mode", None),
                "marketable_at_snapshot": getattr(
                    _fw_decision, "marketable_at_snapshot", None
                ),
                "nonmarketable_reason": getattr(
                    _fw_decision, "nonmarketable_reason", None
                ),
                "price_transforms": getattr(
                    _fw_decision, "price_transforms", None
                ),
            })
        except Exception:
            pass

        result = await self._request_with_resilience(
            "POST", "/portfolio/events/orders", json_data=kalshi_order, operation_name="place_order", headers=headers,
            retry_write_on_server_error=False,
        )

        try:
            _resp_raw = {}
            if result.success and result.data is not None:
                _rd = getattr(result.data, "raw_data", None)
                if isinstance(_rd, dict):
                    _resp_raw = _rd
            _persist_wire_snapshot({
                "phase": "response",
                "client_order_id": canonical_coid,
                "attempt_id": getattr(order, "order_attempt_id", None),
                "intent_id": getattr(order, "intent_id", None),
                "response_received_at": _time.time(),
                "success": bool(result.success),
                "error": (str(result.error)[:500] if result.error else None),
                "latency_ms": getattr(result, "latency_ms", None),
                "exchange_order_id": (
                    getattr(result.data, "order_id", None) if result.data else None
                ),
                "status": getattr(result.data, "status", None) if result.data else None,
                "filled_quantity": (
                    getattr(result.data, "filled_size", None) if result.data else None
                ),
                "remaining_quantity": (
                    getattr(result.data, "remaining_size", None) if result.data else None
                ),
                "exchange_processed_at": (
                    _resp_raw.get("created_time") or _resp_raw.get("updated_time")
                ),
            })
        except Exception:
            pass

        if not result.success:
            failure_metadata = dict(result.metadata)
            if not failure_metadata.get("submission_definitely_not_sent"):
                failure_metadata["submission_may_have_been_sent"] = True
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
                **failure_metadata,
            )

        # Kalshi's create-order response omits action/book_side, which sends
        # _to_placed_order down the degraded path (side='buy' on every order,
        # including sells — [ORDER-PARSE-DEGRADED] x18 in the 2026-10-20
        # session).  The request body we just sent is authoritative for our
        # own order's direction; fill only the fields the response lacks so
        # any venue-provided direction still takes precedence.
        _resp_order = result.data.get("order", result.data)
        if isinstance(_resp_order, dict):
            _resp_order = dict(_resp_order)
            _resp_order.setdefault("ticker", ticker)
            _resp_order.setdefault("book_side", kalshi_side)
            _resp_order.setdefault("action", action)
        placed = self._to_placed_order(_resp_order)
        if placed is not None:
            self._remember_order_market(placed.order_id, ticker)

        # ── Decisive audit trace (fill/response-time fields) ────────────────────
        response_data = result.data.get("order", result.data) or {}
        _avg_fill_price_raw = response_data.get("average_fill_price")
        try:
            avg_fill_price = Decimal(str(_avg_fill_price_raw)) if _avg_fill_price_raw not in (None, "") else None
        except (ValueError, TypeError):
            avg_fill_price = None
        if avg_fill_price is not None:
            try:
                from merid.event_venues.kalshi.price_grid import quantize_cents_noise as _qcn_afp
                _afp_q = _qcn_afp(avg_fill_price * Decimal("100"))
                avg_fill_yes_price_cents = (
                    int(_afp_q) if _afp_q is not None and _afp_q == _afp_q.to_integral_value()
                    else float(_afp_q) if _afp_q is not None else None
                )
            except Exception:
                avg_fill_yes_price_cents = float(avg_fill_price) * 100.0
        else:
            avg_fill_yes_price_cents = None
        fill_count = (
            response_data.get("fill_count_fp")
            or response_data.get("fill_count")
            or response_data.get("filled_count")
        )
        try:
            immediate_fill_count = str(Decimal(str(fill_count))) if fill_count is not None else None
        except (ValueError, TypeError, ArithmeticError):
            immediate_fill_count = None

        fill_trace = {
            "event": "fill",
            "client_order_id": kalshi_order["client_order_id"],
            "kalshi_order_id": placed.order_id if placed else response_data.get("order_id") or response_data.get("id"),
            "immediate_fill_count": immediate_fill_count,
            "average_fill_yes_price_cents": avg_fill_yes_price_cents,
            "confirmed_exposure_after": None,  # updated by position_cache after reconciliation
            "realized_pnl_cents": None,        # updated by position_cache after reconciliation
        }
        logger.info(
            "[ORDER-TRACE-FILL] %s",
            json.dumps(fill_trace, default=str, sort_keys=True)
        )

        return OperationResult.ok(
            placed,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )
    
    async def _place_order_legacy(
        self,
        order: VenueOrder,
        order_group_id: Optional[str] = None,
        self_trade_prevention_type: Optional[str] = None,
        exchange_index: Optional[int] = None,
    ) -> OperationResult[Optional[PlacedOrder]]:
        """Place order using the legacy V1 ``POST /portfolio/orders`` endpoint.

        Kalshi's V2 order endpoint models the unified order book with a single
        ``book_side`` (``bid``/``ask``) and a single ``price``.  That means an
        internally-canonical ``buy no`` must be wired as an ``ask`` (``sell
        yes`` to the counterparty).  The user's Kalshi feed therefore shows the
        *counterparty's* action, not MERID's intended action.

        The legacy V1 endpoint still accepts explicit ``action`` (``buy``/
        ``sell``) and ``side`` (``yes``/``no``) and returns an ``Order`` object
        with those fields, so ``buy no``/``sell no`` orders appear with the
        user's intended labels.  It is deprecated and rate-limited, but is the
        only way to make NO-side entries/exits display correctly.

        Price handling: ``order.price`` is in the selected outcome's own price
        space (NO-space for NO orders, YES-space for YES orders).  V1 expects
        the matching ``*_price_dollars`` field, so we send it directly without
        the YES-space inversion required by V2.
        """
        # PRODUCTION SAFETY: Block manual test order pathways unless explicitly allowed
        _allow_manual = (
            os.getenv("DEBUG_ALLOW_MANUAL_ORDERS", "false").strip().lower()
            in ("true", "1", "yes")
        )
        if not _allow_manual:
            _allowed_sources = frozenset({
                "agent_grid",
                "merid.prediction.agent_grid_15m",
                "position_monitor_exit",
                "position_monitor_exit_retry",
                "market_maker_15m",
                "resting_bracket_take_profit",
                "resting_bracket_stop_loss",
                "stop_candidate",
                "stop_candidate_reducer",
            })
            _is_manual = True
            if hasattr(order, "source") and getattr(order, "source") in _allowed_sources:
                _is_manual = False

            if _is_manual:
                logger.warning(
                    "[MANUAL-ORDER-BLOCKED] Direct client order placement blocked. "
                    "Set DEBUG_ALLOW_MANUAL_ORDERS=true to enable for testing. "
                    "Production orders should flow through agent grid → risk manager → order router. "
                    "ticker=%s side=%s size=%s source=%s",
                    order.market_id, order.side, order.size, getattr(order, "source", None),
                )
                return OperationResult.fail(
                    "Manual order placement blocked - use agent grid pipeline or set DEBUG_ALLOW_MANUAL_ORDERS=true",
                    latency_ms=0.0,
                    retries=0,
                )

        ticker = order.market_id

        # Pre-send validation: verify ticker exists in catalog to prevent 404s
        valid, error_msg = await _validate_ticker_exists(ticker)
        if not valid:
            logger.error("[KALSHI_PRE_SEND_VALIDATION] Rejecting order for invalid ticker: %s", error_msg)
            return OperationResult.fail(
                error_msg or f"Invalid ticker: {ticker}",
                latency_ms=0.0,
                retries=0,
            )

        # CRITICAL FIX (2026-09-21): Validate the raw fields, not the defaulted
        # copies — the previous ``or "yes"``/``or "buy"`` defaults made a missing
        # outcome/action pass the membership check below and silently submit a
        # fabricated BUY_YES.
        outcome = (order.outcome_id or "").strip().lower()
        action = (order.side or "").strip().lower()

        if outcome not in ("yes", "no"):
            return OperationResult.fail(
                f"Missing or invalid outcome_id: {getattr(order, 'outcome_id', None)!r}",
                latency_ms=0.0,
                retries=0,
            )
        if action not in ("buy", "sell"):
            return OperationResult.fail(
                f"Missing or invalid side (action): {getattr(order, 'side', None)!r}",
                latency_ms=0.0,
                retries=0,
            )

        # client_order_id is the V1 idempotency mechanism.
        client_order_id = (
            order.client_order_id
            or order.idempotency_key
            or f"merid_{datetime.now(timezone.utc).timestamp()}"
        )

        # Format count_fp as fixed-point decimal with 0-2 decimal places.
        if order.size == int(order.size):
            count_fp_str = str(int(order.size))
        else:
            count_fp_str = f"{order.size:.2f}"

        kalshi_order: Dict[str, Any] = {
            "ticker": ticker,
            "action": action,
            "side": outcome,
            "client_order_id": client_order_id,
            "count_fp": count_fp_str,
            "type": order.order_type,
            "time_in_force": merid_time_in_force_to_kalshi_api(
                getattr(order, "time_in_force", None) or "GTC"
            ),
            "self_trade_prevention_type": self_trade_prevention_type or "taker_at_cross",
        }
        if exchange_index is not None:
            kalshi_order["exchange_index"] = exchange_index

        if order_group_id:
            kalshi_order["order_group_id"] = order_group_id
        if getattr(order, "post_only", False):
            kalshi_order["post_only"] = True
        if getattr(order, "reduce_only", False):
            kalshi_order["reduce_only"] = True
        if getattr(order, "expiration_ts", None) is not None:
            kalshi_order["expiration_ts"] = int(order.expiration_ts)

        # Endpoint capability matrix (same assert as the V2 builder): reject
        # reduce_only+resting-TIF, IOC+expiration, and post_only+IOC locally
        # instead of sending a request the venue must refuse.
        _wire_incompat = validate_kalshi_wire_compat(kalshi_order)
        if _wire_incompat is not None:
            logger.critical(
                "[KALSHI-V1-WIRE-COMPAT] ticker=%s client_order_id=%s "
                "incompatible order combination: %s; rejecting",
                ticker,
                kalshi_order.get("client_order_id", "N/A"),
                _wire_incompat,
            )
            return OperationResult.fail(
                _wire_incompat,
                latency_ms=0.0,
                retries=0,
            )

        if order.price is not None:
            # CRITICAL: V1 uses side-appropriate *_price_dollars fields. The
            # internal order.price is already in the selected outcome's own
            # price space, so no YES-space inversion is required.  Preserve
            # tapered deci-cent tail prices and quantize only in the economic-
            # limit-safe direction.
            _raw_price_decimal = quantize_cents_noise(Decimal(str(order.price)) * Decimal("100"))
            _price_direction = "buy_cap" if action == "buy" else "sell_floor"
            _grid_price_decimal = (
                quantize_price_to_grid_cents(
                    _raw_price_decimal,
                    direction=_price_direction,
                    ticker=ticker,
                )
                if _raw_price_decimal is not None
                else None
            )
            if _grid_price_decimal is None:
                logger.error(
                    "[KALSHI_ORDER_VALIDATION] Invalid/off-grid price for order: %r | ticker=%s outcome=%s type=%s",
                    order.price, ticker, outcome, order.order_type,
                )
                return OperationResult.fail(
                    f"Invalid order price: {order.price!r} (off executable grid)",
                    latency_ms=0.0,
                    retries=0,
                )
            _price_cents = float(_grid_price_decimal)

            # CRITICAL: Price guard - side-aware canonical entry range (entries only).
            # Exits/reduce-only orders may cross the book at any valid 1c-99c
            # price to close a position.  Bounded admission lanes apply their
            # own verified band instead of the generic canonical range.
            if not (getattr(order, "reduce_only", False) or str(getattr(order, "entry_or_exit", "") or "").lower() in ("exit", "close")):
                if not _entry_price_in_range(order, _price_cents, outcome):
                    logger.critical(
                        "[KALSHI_CLIENT_BLOCKED] Price outside side-aware canonical range: price=%dc side=%s | ticker=%s outcome=%s lane=%s",
                        _price_cents, outcome, ticker, outcome,
                        getattr(order, "decision_lane", None),
                    )
                    return OperationResult.fail(
                        f"Price outside canonical range: price={_price_cents}c side={outcome}",
                        latency_ms=0.0,
                        retries=0,
                    )

            _price_dollars = _grid_price_decimal / Decimal("100")
            # Kalshi V1 limit payload uses the {outcome}_price field (yes_price / no_price).
            if outcome == "yes":
                kalshi_order["yes_price_dollars"] = f"{_price_dollars:.4f}"
            else:
                kalshi_order["no_price_dollars"] = f"{_price_dollars:.4f}"
        else:
            # CRITICAL FIX (2026-09-21): Missing limit price must fail closed.
            # The previous default fabricated a midpoint price for an order that
            # carried no economic coordinate.
            logger.critical(
                "[KALSHI_CLIENT_BLOCKED] No price provided for %s order on %s - "
                "refusing to fabricate a limit price",
                order.order_type, ticker,
            )
            return OperationResult.fail(
                "Missing order price (limit price is required)",
                latency_ms=0.0,
                retries=0,
            )

        price_field = "yes_price_dollars" if outcome == "yes" else "no_price_dollars"
        logger.info(
            "[KALSHI-V1-WIRE] canonical=%s_%s action=%s side=%s %s=%s ticker=%s size=%s",
            action, outcome,
            action, outcome,
            price_field,
            kalshi_order.get(price_field, "N/A"),
            ticker,
            count_fp_str,
        )

        # Transport-boundary final-request snapshot (bounded, credential-free,
        # nonblocking) — see the V2 path for the full contract.
        _request_sent_at = _time.time()
        try:
            _persist_wire_snapshot({
                "phase": "request",
                "attempt_id": getattr(order, "order_attempt_id", None),
                "intent_id": getattr(order, "intent_id", None),
                "client_order_id": client_order_id,
                "endpoint_version": "legacy",
                "endpoint": "POST /portfolio/orders",
                "request_body": kalshi_order,
                "request_body_hash": hashlib.sha256(
                    json.dumps(kalshi_order, sort_keys=True, default=str).encode()
                ).hexdigest(),
                "request_sent_at": _request_sent_at,
                "resolved_limit_cents": _price_cents
                if order.price is not None else None,
                "serialized_price": kalshi_order.get(price_field),
                "serialized_side": outcome,
                "serialized_quantity": count_fp_str,
            })
        except Exception:
            pass

        result = await self._request_with_resilience(
            "POST", "/portfolio/orders", json_data=kalshi_order, operation_name="place_order_legacy"
        )

        try:
            _resp_order_l = {}
            if result.success and isinstance(result.data, dict):
                _resp_order_l = result.data.get("order", result.data) or {}
            _persist_wire_snapshot({
                "phase": "response",
                "client_order_id": client_order_id,
                "attempt_id": getattr(order, "order_attempt_id", None),
                "intent_id": getattr(order, "intent_id", None),
                "response_received_at": _time.time(),
                "success": bool(result.success),
                "error": (str(result.error)[:500] if result.error else None),
                "latency_ms": getattr(result, "latency_ms", None),
                "exchange_order_id": _resp_order_l.get("order_id"),
                "status": _resp_order_l.get("status"),
                "filled_quantity": _resp_order_l.get("fill_count_fp"),
                "remaining_quantity": _resp_order_l.get("remaining_count_fp"),
                "exchange_processed_at": (
                    _resp_order_l.get("created_time")
                    or _resp_order_l.get("updated_time")
                ),
            })
        except Exception:
            pass

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        _resp_order = result.data.get("order", result.data)
        if isinstance(_resp_order, dict):
            _resp_order = dict(_resp_order)
            _resp_order.setdefault("ticker", ticker)
            _resp_order.setdefault("action", action)
            _resp_order.setdefault("side", outcome)
        placed_legacy = self._to_placed_order(_resp_order)
        if placed_legacy is not None:
            self._remember_order_market(placed_legacy.order_id, ticker)
        return OperationResult.ok(
            placed_legacy,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def cancel_order(self, order_id: str, market_id: Optional[str] = None) -> bool:
        """Cancel an order.
        
        Returns False on failure for backward compatibility.
        Use cancel_order_result() for explicit error handling.
        """
        result = await self.cancel_order_result(order_id, market_id)
        return result.success
    
    async def cancel_order_result(
        self, order_id: str, market_id: Optional[str] = None
    ) -> OperationResult[bool]:
        """Cancel order with explicit result and idempotency.

        Uses Kalshi's cancel endpoint: POST /portfolio/orders/{order_id}/cancel
        
        Idempotency:
        - Checks order status before canceling
        - Returns success if order already canceled (idempotent)
        - Returns specific error if order already filled
        - Returns specific error if order not found
        """
        # Step 1: Query order status for idempotency check.  Order reads are
        # asynchronous after writes, so a read-time 404 is not conclusive
        # evidence that a just-created order cannot be cancelled.
        order_result = await self.get_order_result(order_id, market_id)
        precheck_market_id = market_id or self._order_market_hint(order_id)
        
        if order_result.success and order_result.data:
            order = order_result.data
            # Check if order is already in a terminal state
            if order.status in ("canceled", "expired", "filled"):
                if order.status == "canceled":
                    logger.info(
                        "Cancel idempotent: order %s already canceled (status=%s)",
                        order_id, order.status
                    )
                    return OperationResult.ok(
                        True,
                        latency_ms=order_result.latency_ms,
                        retries=0,
                    )
                elif order.status == "filled":
                    logger.warning(
                        "Cancel failed: order %s already filled (status=%s)",
                        order_id, order.status
                    )
                    return OperationResult.fail(
                        f"Order already filled (status={order.status})",
                        latency_ms=order_result.latency_ms,
                        retries=0,
                    )
                else:  # expired
                    logger.warning(
                        "Cancel failed: order %s already expired (status=%s)",
                        order_id, order.status
                    )
                    return OperationResult.fail(
                        f"Order already expired (status={order.status})",
                        latency_ms=order_result.latency_ms,
                        retries=0,
                    )
        elif not order_result.success:
            # If get_order failed, check if it's a "not found" error
            error_str = str(order_result.error).lower()
            if "not found" in error_str or "does not exist" in error_str:
                if precheck_market_id:
                    logger.info(
                        "Cancel precheck read miss for order %s; proceeding because "
                        "market_ticker=%s is known and order reads are asynchronous",
                        order_id, precheck_market_id,
                    )
                else:
                    logger.warning(
                        "Cancel failed: order %s not found (error=%s)",
                        order_id, order_result.error
                    )
                    return OperationResult.fail(
                        f"Order not found: {order_result.error}",
                        latency_ms=order_result.latency_ms,
                        retries=order_result.retries,
                    )
            # For other errors, proceed with cancel attempt (may be transient)
            logger.debug(
                "Cancel: order status check failed, proceeding with cancel (error=%s)",
                order_result.error
            )
        
        # Step 2: Attempt cancel — V2 (DELETE /portfolio/events/orders/{id}).
        # market_ticker is required for shard auto-routing (15m markets are on
        # shard 2; omitting it defaults to shard 0 and 404s).  Callers often
        # know only the order id, so recover the ticker from the order read or
        # the local placement/read hint cache before falling back to Kalshi's
        # shard-0 default for truly unknown shard-0 orders.
        cancel_market_id = market_id
        if not cancel_market_id and order_result.success and order_result.data:
            cancel_market_id = getattr(order_result.data, "market_id", None)
        if not cancel_market_id:
            cancel_market_id = self._order_market_hint(order_id)
        if cancel_market_id:
            params = {"market_ticker": cancel_market_id, "exchange_index": -1}
        else:
            logger.warning(
                "Cancel shard routing unavailable: order %s has no market_ticker hint; "
                "request will use Kalshi's shard-0 default",
                order_id,
            )
            params = {}
        result = await self._request_with_resilience(
            "DELETE",
            f"/portfolio/events/orders/{order_id}",
            params=params,
            operation_name=f"cancel_order({order_id})",
        )

        if not result.success:
            # Parse error message for specific scenarios
            error_str = str(result.error).lower()
            if "already canceled" in error_str or "already been canceled" in error_str:
                logger.info(
                    "Cancel idempotent: order %s already canceled (API response)",
                    order_id
                )
                return OperationResult.ok(
                    True,
                    latency_ms=result.latency_ms,
                    retries=result.retries,
                )
            elif "filled" in error_str or "already filled" in error_str:
                logger.warning(
                    "Cancel failed: order %s already filled (API response)",
                    order_id
                )
                return OperationResult.fail(
                    f"Order already filled: {result.error}",
                    latency_ms=result.latency_ms,
                    retries=result.retries,
                )
            elif "not found" in error_str or "does not exist" in error_str:
                logger.warning(
                    "Cancel failed: order %s not found (API response)",
                    order_id
                )
                return OperationResult.fail(
                    f"Order not found: {result.error}",
                    latency_ms=result.latency_ms,
                    retries=result.retries,
                )
            # Generic error
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        return OperationResult.ok(
            True,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def batch_cancel_orders(
        self,
        order_ids: List[str],
        market_tickers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Batch cancel orders in Kalshi-sized chunks of at most 20.

        Kalshi V2 batch cancel: DELETE /portfolio/events/orders/batched with
        per-item {order_id, market_ticker?}.  market_ticker enables shard
        auto-routing — required for non-shard-0 (e.g. 15m shard-2) orders.
        Inputs larger than one batch are chunked rather than truncated so an
        emergency flatten cannot silently leave the tail resting.

        Args:
            order_ids: List of order IDs to cancel
            market_tickers: Optional {order_id: ticker} map for shard routing

        Returns:
            Dict with canceled, failed, and not_found order IDs
        """
        if not order_ids:
            return {"canceled": [], "failed": [], "not_found": [], "message": "No orders provided"}

        if len(order_ids) > 20:
            logger.info(
                "batch_cancel_orders: chunking %d orders into batches of 20",
                len(order_ids),
            )

        canceled: List[str] = []
        failed: List[str] = []
        not_found: List[str] = []
        batches = 0

        for start in range(0, len(order_ids), 20):
            chunk = order_ids[start:start + 20]
            batches += 1
            items = []
            for oid in chunk:
                item = {"order_id": oid}
                tkr = (market_tickers or {}).get(oid) if market_tickers else None
                if not tkr:
                    tkr = self._order_market_hint(oid)
                if tkr:
                    item["market_ticker"] = tkr
                else:
                    logger.warning(
                        "Batch cancel shard routing unavailable: order %s has no "
                        "market_ticker hint; item will use Kalshi's shard-0 default",
                        oid,
                    )
                items.append(item)

            result = await self._request_with_resilience(
                "DELETE",
                "/portfolio/events/orders/batched",
                json_data={"orders": items},
                operation_name=f"batch_cancel_orders({len(chunk)})",
            )

            if not result.success:
                logger.warning(f"Batch cancel failed: {result.error}")
                failed.extend(chunk)
                continue

            # V2 response: {orders: [{order_id, client_order_id?, reduced_by,
            # ts_ms?, error?}]} — per-item error entries fail individually.
            data = result.data or {}
            resp_orders = data.get("orders", [])
            chunk_canceled: List[str] = []
            chunk_failed: List[str] = []
            chunk_not_found: List[str] = []
            for o in resp_orders:
                oid = o.get("order_id")
                if not oid:
                    continue
                err = o.get("error")
                if err:
                    if "not found" in str(err).lower() or "does not exist" in str(err).lower():
                        chunk_not_found.append(oid)
                    else:
                        chunk_failed.append(oid)
                else:
                    chunk_canceled.append(oid)

            canceled.extend(chunk_canceled)
            failed.extend(chunk_failed)
            not_found.extend(chunk_not_found)

            # Any input order not in this chunk's response is considered failed.
            missing = (
                set(chunk)
                - set(chunk_canceled)
                - set(chunk_failed)
                - set(chunk_not_found)
            )
            if missing:
                failed.extend(list(missing))

        return {
            "canceled": canceled,
            "failed": failed,
            "not_found": not_found,
            "count": len(canceled),
            "batches": batches,
        }

    async def cancel_all_open_orders(self, dry_run: bool = True) -> Dict[str, Any]:
        """Cancel all currently open orders, or return the list in dry-run mode.

        Safety: ``dry_run=True`` is the default.  It fetches open orders but does
        not submit any cancel request, making it safe to call during preflight
        or health checks.  Set ``dry_run=False`` only during an actual emergency
        halt or flatten workflow.
        """
        open_orders = await self.get_open_orders()
        order_ids = [o.order_id for o in open_orders if getattr(o, "order_id", None)]
        if not order_ids:
            return {"canceled": [], "failed": [], "not_found": [], "dry_run": dry_run, "count": 0}
        if dry_run:
            return {
                "canceled": [],
                "failed": [],
                "not_found": [],
                "dry_run": True,
                "would_cancel": order_ids,
                "count": 0,
            }
        return await self.batch_cancel_orders(order_ids)

    async def batch_place_orders(
        self,
        order_specs: List[Dict[str, Any]],
    ) -> OperationResult[List[Dict[str, Any]]]:
        """Batch place up to 20 orders in a single API call.

        Kalshi supports batch order creation via POST /portfolio/orders/batched
        with a list of orders. This is more efficient than individual orders
        and reduces rate limit pressure.

        Args:
            order_specs: List of order specification dicts, each containing:
                - ticker: Market ticker (required)
                - side: "yes" or "no" (required)
                - action: "buy" or "sell" (default: "buy")
                - type: "limit" or "market" (default: "limit")
                - count: Number of contracts (required)
                - yes_price: Price in cents for yes side (optional)
                - no_price: Price in cents for no side (optional)
                - subaccount: Subaccount number (optional)
                - time_in_force: API v2 (good_till_canceled, …) or legacy gtc/ioc/fok
                - client_order_id: Optional client order ID (auto-generated if not provided)
                - order_group_id: Optional order group ID for aggregate limits
                - self_trade_prevention_type: Optional STP mode (e.g., "taker_at_cross")

        Returns:
            OperationResult with list of created order responses

        Raises:
            ValueError: If more than 20 orders provided
        """
        if not order_specs:
            return OperationResult.ok(
                [],
                latency_ms=0.0,
                retries=0,
            )

        if len(order_specs) > 20:
            raise ValueError(f"Max 20 orders per batch, received {len(order_specs)}")

        # Build order payloads
        body_orders = []
        for spec in order_specs:
            # Never fabricate direction: a missing/invalid action or side must
            # skip the order, not submit a default "buy".
            _spec_action = str(spec.get("action") or "").lower()
            _spec_side = str(spec.get("side") or "").lower()
            if _spec_action not in ("buy", "sell") or _spec_side not in ("yes", "no"):
                logger.error(
                    "[KALSHI_BATCH_ORDER_VALIDATION] Missing/invalid direction: "
                    "action=%r side=%r | ticker=%s - skipping order",
                    spec.get("action"), spec.get("side"), spec.get("ticker"),
                )
                continue
            # V2 item shape: {ticker, side(bid|ask YES-leg), count, price
            # (dollars), time_in_force, self_trade_prevention_type}.  Convert
            # legacy action/outcome/cents via the canonical converter — same
            # mapping as place_order (BUY_NO@N -> ask@(100-N)).
            _price_cents = spec.get("yesprice") or spec.get("yes_price") \
                if _spec_side == "yes" \
                else spec.get("noprice") or spec.get("no_price")
            if _price_cents is None:
                logger.error(
                    "[KALSHI_BATCH_ORDER_VALIDATION] Missing price for side=%s "
                    "ticker=%s - skipping order", _spec_side, spec.get("ticker")
                )
                continue
            try:
                kalshi_side, yes_space_cents = legacy_to_v2(
                    _spec_action, _spec_side, float(_price_cents)
                )
            except ValueError as exc:
                logger.error(
                    "[KALSHI_BATCH_ORDER_VALIDATION] legacy_to_v2 failed: %s "
                    "ticker=%s - skipping order", exc, spec.get("ticker")
                )
                continue
            order = {
                "client_order_id": spec.get("client_order_id", str(uuid.uuid4())),
                "ticker": spec["ticker"],
                "side": kalshi_side,
                "price": f"{yes_space_cents / 100.0:.4f}",
                "count": f"{float(spec['count']):.2f}",
                "time_in_force": merid_time_in_force_to_kalshi_api(
                    spec["time_in_force"]
                ) if "time_in_force" in spec else "good_till_canceled",
                "self_trade_prevention_type": spec.get(
                    "self_trade_prevention_type", "maker"
                ),
            }
            if "subaccount" in spec:
                order["subaccount"] = spec["subaccount"]
            if "post_only" in spec:
                order["post_only"] = spec["post_only"]
            if "reduce_only" in spec:
                order["reduce_only"] = spec["reduce_only"]
            if "order_group_id" in spec:
                order["order_group_id"] = spec["order_group_id"]

            body_orders.append(order)

        payload = {"orders": body_orders}

        result = await self._request_with_resilience(
            "POST",
            "/portfolio/events/orders/batched",
            json_data=payload,
            operation_name=f"batch_place_orders({len(order_specs)})",
            retry_write_on_server_error=False,
        )

        if not result.success:
            failure_metadata = dict(result.metadata)
            if not failure_metadata.get("submission_definitely_not_sent"):
                failure_metadata["submission_may_have_been_sent"] = True
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
                **failure_metadata,
            )

        data = result.data or {}
        orders = data.get("orders", [])

        return OperationResult.ok(
            orders,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def amend_order(
        self,
        order_id: str,
        yes_price: Optional[float] = None,
        no_price: Optional[float] = None,
        new_count: Optional[int] = None,
        market_id: Optional[str] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Amend an existing order's price and/or quantity.

        Uses Kalshi's amend endpoint: POST /portfolio/orders/{order_id}/amend
        Only resting orders can be amended.

        Args:
            order_id: The order ID to amend
            yes_price: New yes price in cents (optional)
            no_price: New no price in cents (optional)
            new_count: New contract count (optional)

        Returns:
            OperationResult with amended order details

        Raises:
            ValueError: If no amendments provided
        """
        # V2 migration (2026-11-03): legacy /portfolio/orders mutations are
        # deprecated (410 deprecated_v1_order_endpoint).  Amend V2 requires
        # {ticker, side(bid|ask on the YES leg), price(dollars), count(total
        # fillable = filled + remaining)} — so fetch the order for its
        # action/side/counts when callers only supply a legacy price field.
        order_d: Dict[str, Any] = {}
        try:
            oinfo = await self._request_with_resilience(
                "GET", f"/portfolio/orders/{order_id}",
                operation_name=f"get_order_for_amend({order_id})",
            )
            if oinfo.success and isinstance(oinfo.data, dict):
                order_d = oinfo.data.get("order") or oinfo.data
        except Exception:
            order_d = {}

        action = order_d.get("action") or "buy"
        outcome = order_d.get("side")
        if outcome not in ("yes", "no"):
            outcome = "yes" if yes_price is not None else "no"
        price_cents = yes_price if outcome == "yes" else no_price
        if price_cents is None:
            price_cents = yes_price if yes_price is not None else no_price
        ticker = (
            market_id
            or order_d.get("ticker")
            or order_d.get("market_ticker")
            or self._order_market_hint(order_id)
        )

        body: Dict[str, Any] = {}
        if price_cents is not None:
            kalshi_side, yes_space_cents = legacy_to_v2(action, outcome, float(price_cents))
            body["side"] = kalshi_side
            body["price"] = f"{yes_space_cents / 100.0:.4f}"
        if new_count is not None:
            body["count"] = str(new_count)
        elif order_d:
            _filled = float(order_d.get("fill_count_fp") or order_d.get("fill_count") or 0)
            _resting = float(
                order_d.get("remaining_count_fp") or order_d.get("remaining_count")
                or order_d.get("count_fp") or order_d.get("count") or 0
            )
            if _filled or _resting:
                body["count"] = f"{_filled + _resting:.2f}"
        if ticker:
            body["ticker"] = ticker
            body["exchange_index"] = -1
        if order_d.get("client_order_id"):
            body["client_order_id"] = order_d["client_order_id"]

        if "price" not in body and "count" not in body:
            raise ValueError("Nothing to amend - provide yes_price, no_price, or new_count")
        if "ticker" not in body or "side" not in body or "price" not in body or "count" not in body:
            raise ValueError(
                f"V2 amend requires ticker+side+price+count; got {sorted(body.keys())}"
            )

        result = await self._request_with_resilience(
            "POST",
            f"/portfolio/events/orders/{order_id}/amend",
            json_data=body,
            operation_name=f"amend_order({order_id})",
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        data = result.data or {}
        order = data.get("order", data)

        return OperationResult.ok(
            order,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def amend_order_and_validate(
        self,
        order_id: str,
        expected_ticker: str,
        yes_price: Optional[float] = None,
        no_price: Optional[float] = None,
        new_count: Optional[int] = None,
        validate_status: bool = True,
    ) -> Dict[str, Any]:
        """Amend an order and validate the response matches intent.

        Ensures the amended order reflects the requested changes and
        validates critical fields like order_id, ticker, and status.

        Args:
            order_id: The order ID to amend
            expected_ticker: Expected ticker for validation
            yes_price: New yes price in cents (optional)
            no_price: New no price in cents (optional)
            new_count: New contract count (optional)
            validate_status: If True, ensure status remains "resting"

        Returns:
            Dict containing the validated order data

        Raises:
            KalshiValidationError: If response doesn't match expected values
        """
        from merid.event_venues.kalshi.order_errors import KalshiValidationError

        # Perform the amend
        result = await self.amend_order(
            order_id=order_id,
            yes_price=yes_price,
            no_price=no_price,
            new_count=new_count,
            market_id=expected_ticker,
        )

        if not result.success:
            raise KalshiValidationError(
                f"Amend failed: {result.error}",
                details={"field": "amend_operation"},
            )

        new_order = result.data
        if not isinstance(new_order, dict):
            raise KalshiValidationError(
                "Invalid order response format",
                details={"field": "response_format"},
            )

        # Validate order_id matches (present in both v1 full-order and V2 thin-ack)
        if new_order.get("order_id") not in (None, order_id):
            raise KalshiValidationError(
                f"Order ID mismatch: expected {order_id}, got {new_order.get('order_id')}",
                details={"field": "order_id"},
            )

        # V2 thin acks omit ticker/price/status — validate only fields present.
        if new_order.get("ticker") is not None and new_order.get("ticker") != expected_ticker:
            raise KalshiValidationError(
                f"Ticker mismatch: expected {expected_ticker}, got {new_order.get('ticker')}",
                details={"field": "ticker"},
            )

        if yes_price is not None and new_order.get("yes_price") is not None:
            actual_yes = new_order.get("yes_price")
            if actual_yes != yes_price:
                raise KalshiValidationError(
                    f"yes_price not updated: expected {yes_price}, got {actual_yes}",
                    details={"field": "yes_price"},
                )

        if no_price is not None and new_order.get("no_price") is not None:
            actual_no = new_order.get("no_price")
            if actual_no != no_price:
                raise KalshiValidationError(
                    f"no_price not updated: expected {no_price}, got {actual_no}",
                    details={"field": "no_price"},
                )

        # Validate count update via remaining_count (V2 emits fp string)
        if new_count is not None and new_order.get("remaining_count") is not None:
            remaining = new_order.get("remaining_count")
            if str(remaining) not in (str(new_count), f"{float(new_count):.2f}"):
                raise KalshiValidationError(
                    f"remaining_count mismatch: expected {new_count}, got {remaining}",
                    details={"field": "remaining_count"},
                )

        # Validate status only when present (V2 thin ack omits it)
        if validate_status and new_order.get("status") not in (None, "resting"):
            raise KalshiValidationError(
                f"Unexpected status after amend: {new_order.get('status')}",
                details={"field": "status"},
            )

        return new_order

    async def batch_amend_orders(
        self,
        amends: List[Dict[str, Any]],
        delay_ms: float = 100.0,
    ) -> List[Dict[str, Any]]:
        """Amend multiple orders sequentially with rate limiting.

        There is no dedicated batch amend endpoint, so we fan out
        individual amend calls with optional delay between requests.

        Args:
            amends: List of amend specifications, each containing:
                - order_id: Order ID to amend (required)
                - expected_ticker: Expected ticker for validation (required)
                - yes_price: New yes price in cents (optional)
                - no_price: New no price in cents (optional)
                - new_count: New contract count (optional)
            delay_ms: Milliseconds to wait between amends (default 100ms)

        Returns:
            List of amended order responses

        Note:
            Each amend counts against your per-second order limit.
            The client-side rate limiter should ensure compliance.
        """
        results = []

        for i, spec in enumerate(amends):
            order_id = spec["order_id"]
            expected_ticker = spec["expected_ticker"]
            yes_price = spec.get("yes_price")
            no_price = spec.get("no_price")
            new_count = spec.get("new_count")

            try:
                updated = await self.amend_order_and_validate(
                    order_id=order_id,
                    expected_ticker=expected_ticker,
                    yes_price=yes_price,
                    no_price=no_price,
                    new_count=new_count,
                )
                results.append({
                    "success": True,
                    "order_id": order_id,
                    "order": updated,
                })
            except Exception as e:
                # Classify error for better handling
                error_str = str(e).lower()
                error_code = None
                remediation = None

                if "invalid_order_size" in error_str:
                    error_code = "invalid_order_size"
                    remediation = "clamp count to remaining quantity"
                elif "available_balance_too_low" in error_str or "insufficient" in error_str:
                    error_code = "available_balance_too_low"
                    remediation = "reduce order size"
                elif "post only cross" in error_str or "post-only" in error_str:
                    error_code = "post_only_cross"
                    remediation = "back off price and resubmit"
                elif "unknown order" in error_str or "too late" in error_str:
                    error_code = "order_not_found"
                    remediation = "order already filled or canceled"
                elif "ticker mismatch" in error_str:
                    error_code = "ticker_mismatch"
                    remediation = "verify order metadata"

                results.append({
                    "success": False,
                    "order_id": order_id,
                    "error": str(e),
                    "error_code": error_code,
                    "remediation": remediation,
                })

            # Rate limiting delay between amends (except after last)
            if i < len(amends) - 1 and delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)

        return results

    async def safe_decrease_order(
        self,
        order: Dict[str, Any],
        reduce_by: Optional[int] = None,
        reduce_to: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Safely decrease an order with pre-validation and error handling.

        Pre-validates parameters against order state and handles common
        error scenarios gracefully.

        Args:
            order: Order dict with at least order_id, remaining_count, ticker
            reduce_by: Number of contracts to reduce by (relative)
            reduce_to: Target remaining contract count (absolute)

        Returns:
            Decreased order dict, or original order if no-op

        Raises:
            KalshiValidationError: For invalid parameters
            KalshiOrderError: For API-level errors (order not found, etc.)
        """
        from merid.event_venues.kalshi.order_errors import KalshiValidationError, KalshiOrderError

        order_id = order.get("order_id")
        remaining = order.get("remaining_count", 0)

        # Nothing to do
        if remaining <= 0:
            return order

        # Validate parameters
        if reduce_by is None and reduce_to is None:
            raise KalshiValidationError(
                "Must provide reduce_by or reduce_to",
                field="reduce_params",
            )

        if reduce_by is not None and reduce_to is not None:
            raise KalshiValidationError(
                "Cannot specify both reduce_by and reduce_to",
                field="reduce_params",
            )

        # Adjust reduce_by if exceeds remaining
        if reduce_by is not None:
            if reduce_by > remaining:
                reduce_by = remaining
            if reduce_by <= 0:
                return order  # No-op

        # Adjust reduce_to if out of bounds
        if reduce_to is not None:
            if reduce_to < 0:
                reduce_to = 0
            if reduce_to >= remaining:
                # Already at or below target
                return order

        try:
            result = await self.decrease_order(
                order_id=order_id,
                reduce_by=reduce_by,
                reduce_to=reduce_to,
                market_id=order.get("ticker") or order.get("market_ticker"),
            )

            if not result.success:
                # Classify error
                error_str = str(result.error).lower()
                if "unknown order" in error_str or "too late" in error_str:
                    raise KalshiOrderError(
                        f"Order {order_id} not found or already filled/canceled",
                        order_id=order_id,
                    )
                raise KalshiOrderError(
                    f"Decrease failed: {result.error}",
                    order_id=order_id,
                )

            return result.data

        except Exception as e:
            # Re-raise if already our exception type
            if isinstance(e, (KalshiValidationError, KalshiOrderError)):
                raise
            # Wrap unexpected errors
            raise KalshiOrderError(
                f"Unexpected error during decrease: {e}",
                order_id=order_id,
            )

    async def decrease_order(
        self,
        order_id: str,
        reduce_by: Optional[int] = None,
        reduce_to: Optional[int] = None,
        market_id: Optional[str] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Decrease a resting order's contract count.

        Uses Kalshi's decrease endpoint: POST /portfolio/orders/{order_id}/decrease
        Reduces contracts by reduce_by or to reduce_to (mutually exclusive).

        Args:
            order_id: The order ID to decrease
            reduce_by: Number of contracts to reduce by (relative)
            reduce_to: Target remaining contract count (absolute)

        Returns:
            OperationResult with updated order details

        Raises:
            ValueError: If neither reduce_by nor reduce_to provided, or both provided
        """
        if reduce_by is not None and reduce_to is not None:
            raise ValueError("Cannot specify both reduce_by and reduce_to - choose one")
        if reduce_by is None and reduce_to is None:
            raise ValueError("Must provide reduce_by or reduce_to")

        body: Dict[str, Any] = {}
        if reduce_by is not None:
            body["reduce_by"] = reduce_by
        if reduce_to is not None:
            body["reduce_to"] = reduce_to

        decrease_market_id = market_id or self._order_market_hint(order_id)
        if decrease_market_id:
            body["market_ticker"] = decrease_market_id
            body["exchange_index"] = -1
        else:
            logger.warning(
                "Decrease shard routing unavailable: order %s has no market_ticker hint; "
                "request will use Kalshi's shard-0 default",
                order_id,
            )

        result = await self._request_with_resilience(
            "POST",
            f"/portfolio/events/orders/{order_id}/decrease",
            json_data=body,
            operation_name=f"decrease_order({order_id})",
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        data = result.data or {}
        order = data.get("order", data)

        return OperationResult.ok(
            order,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def create_order_group(
        self,
        name: str,
        max_cost_cents: int,
        contracts_limit: Optional[int] = None,
        contracts_limit_fp: Optional[str] = None,
        exchange_index: Optional[int] = None,
        subaccount: Optional[int] = None,
    ) -> OperationResult[str]:
        """Create an order group using Kalshi's current rolling-limit API.

        ``name``/``max_cost_cents`` are retained for legacy callers but are not
        fields in the current venue schema.  When no explicit contracts limit is
        supplied, the legacy cost ceiling is converted conservatively at the
        worst-case $1/contract boundary (100 cents per contract).

        Args:
            name: Legacy local label (not sent to Kalshi)
            max_cost_cents: Legacy cost ceiling used only as a fallback
            contracts_limit: Whole-contract rolling-window limit
            contracts_limit_fp: Fixed-point whole-contract limit (e.g. "100.00")
            exchange_index: Exchange shard that owns the group
            subaccount: Optional subaccount number

        Returns:
            OperationResult containing the new order_group_id
        """
        if contracts_limit is None and contracts_limit_fp is None:
            contracts_limit = max(1, int(max_cost_cents or 0) // 100)
        if contracts_limit is not None and contracts_limit < 1:
            raise ValueError("contracts_limit must be >= 1")

        body: Dict[str, Any] = {}
        if contracts_limit is not None:
            body["contracts_limit"] = int(contracts_limit)
        if contracts_limit_fp is not None:
            body["contracts_limit_fp"] = str(contracts_limit_fp)
        if exchange_index is not None:
            body["exchange_index"] = int(exchange_index)
        if subaccount is not None:
            body["subaccount"] = int(subaccount)

        result = await self._request_with_resilience(
            "POST",
            "/portfolio/order_groups/create",
            json_data=body,
            operation_name=f"create_order_group({name})",
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        data = result.data or {}
        group_id = data.get("order_group_id", data.get("id", ""))
        self._remember_order_group_exchange(
            group_id,
            data.get("exchange_index", exchange_index),
        )

        return OperationResult.ok(
            group_id,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def set_order_group_limit(
        self,
        group_id: str,
        max_cost_cents: Optional[int] = None,
        contracts_limit: Optional[int] = None,
        contracts_limit_fp: Optional[str] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Update the cost/contracts limit for an order group.

        Args:
            group_id: Order group ID
            max_cost_cents: New maximum cost in cents (legacy param)
            contracts_limit: Contracts limit for rolling 15-second window
            contracts_limit_fp: Contracts limit as string (e.g., "10.00")

        Returns:
            OperationResult with updated group details

        Raises:
            ValueError: If no limit parameters provided or if both contracts_limit
                       and contracts_limit_fp provided but don't match
        """
        # Validate at least one limit is provided
        if max_cost_cents is None and contracts_limit is None and contracts_limit_fp is None:
            raise ValueError("Provide max_cost_cents, contracts_limit, or contracts_limit_fp")

        # Validate contracts_limit range
        if contracts_limit is not None:
            if contracts_limit < 1:
                raise ValueError("contracts_limit must be >= 1")
            if contracts_limit > 1_000_000:
                raise ValueError("contracts_limit must be <= 1,000,000")

        # Build request body.  Current Kalshi accepts only contracts_limit /
        # contracts_limit_fp.  Convert the legacy cost ceiling conservatively
        # at the worst-case $1/contract boundary rather than sending a stale
        # schema field that the venue now rejects.
        if max_cost_cents is not None and contracts_limit is None and contracts_limit_fp is None:
            contracts_limit = max(1, int(max_cost_cents) // 100)
            if contracts_limit > 1_000_000:
                contracts_limit = 1_000_000

        body: Dict[str, Any] = {}
        if contracts_limit is not None:
            body["contracts_limit"] = contracts_limit
        if contracts_limit_fp is not None:
            body["contracts_limit_fp"] = contracts_limit_fp

        result = await self._request_with_resilience(
            "PUT",
            f"/portfolio/order_groups/{group_id}/limit",
            params=await self._order_group_mutation_params(group_id),
            json_data=body,
            operation_name=f"set_order_group_limit({group_id})",
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        return OperationResult.ok(
            result.data or {},
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def safe_update_group_limit(
        self,
        group_id: str,
        new_limit: int,
    ) -> OperationResult[Dict[str, Any]]:
        """Safely update order group contracts limit with validation.

        Clamps limit to valid range [1, 1_000_000] before updating.

        Args:
            group_id: Order group ID
            new_limit: Desired contracts limit

        Returns:
            OperationResult with updated group details
        """
        # Clamp to valid range
        clamped_limit = max(1, min(new_limit, 1_000_000))
        if clamped_limit != new_limit:
            logger.warning(f"Clamped contracts_limit from {new_limit} to {clamped_limit}")

        return await self.set_order_group_limit(
            group_id=group_id,
            contracts_limit=clamped_limit,
        )

    async def trigger_order_group(
        self,
        group_id: str,
    ) -> OperationResult[Dict[str, Any]]:
        """Trigger an order group (e.g., for OCO or conditional orders).

        Args:
            group_id: Order group ID to trigger

        Returns:
            OperationResult with trigger result
        """
        result = await self._request_with_resilience(
            "PUT",
            f"/portfolio/order_groups/{group_id}/trigger",
            params=await self._order_group_mutation_params(group_id),
            operation_name=f"trigger_order_group({group_id})",
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        return OperationResult.ok(
            result.data or {},
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def get_order_groups(
        self,
        limit: int = 200,
    ) -> OperationResult[List[Dict[str, Any]]]:
        """Get all order groups with pagination.

        Args:
            limit: Maximum groups per page

        Returns:
            OperationResult with list of order group dicts
        """
        all_groups: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        max_pages = 10

        for page in range(max_pages):
            params: Dict[str, Any] = {"limit": limit}
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET",
                "/portfolio/order_groups",
                params=params,
                operation_name="get_order_groups",
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if all_groups:
                    logger.warning(f"get_order_groups: Partial failure on page {page}, returning {len(all_groups)} groups")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            data = result.data or {}
            groups = data.get("order_groups", [])
            for group in groups:
                if isinstance(group, dict):
                    self._remember_order_group_exchange(
                        group.get("order_group_id") or group.get("id"),
                        group.get("exchange_index"),
                    )
            all_groups.extend(groups)

            cursor = data.get("cursor")
            if not cursor:
                break

            if page >= max_pages - 1:
                logger.warning(f"get_order_groups: Hit max_pages limit ({max_pages}), returning {len(all_groups)} groups")
                break

        return OperationResult.ok(
            all_groups,
            latency_ms=total_latency,
            retries=total_retries,
        )

    async def get_order_group(
        self,
        group_id: str,
    ) -> OperationResult[Dict[str, Any]]:
        """Get a single order group by ID.

        Args:
            group_id: Order group ID

        Returns:
            OperationResult with order group details
        """
        result = await self._request_with_resilience(
            "GET",
            f"/portfolio/order_groups/{group_id}",
            operation_name=f"get_order_group({group_id})",
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        data = result.data or {}
        if isinstance(data, dict):
            self._remember_order_group_exchange(
                data.get("order_group_id") or data.get("id") or group_id,
                data.get("exchange_index"),
            )

        return OperationResult.ok(
            data,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def delete_order_group(
        self,
        group_id: str,
    ) -> OperationResult[bool]:
        """Delete an order group and cancel all orders within it.

        Args:
            group_id: Order group ID to delete

        Returns:
            OperationResult with True if deleted, False if not found

        Note:
            404 is treated as "already deleted/unknown" and returns False
            without error. 200/204 returns True.
        """
        from merid.event_venues.kalshi.order_errors import KalshiOrderGroupDeleteError

        result = await self._request_with_resilience(
            "DELETE",
            f"/portfolio/order_groups/{group_id}",
            params=await self._order_group_mutation_params(group_id),
            operation_name=f"delete_order_group({group_id})",
        )

        if result.success:
            # 200 or 204 - success
            return OperationResult.ok(
                True,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        # Check for 404 - treat as already deleted
        error_str = str(result.error).lower()
        if "404" in error_str or "not found" in error_str:
            return OperationResult.ok(
                False,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        # Other errors - fail
        return OperationResult.fail(
            KalshiOrderGroupDeleteError(
                f"Failed to delete order group {group_id}: {result.error}",
                group_id=group_id,
            ),
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def reset_order_group(
        self,
        group_id: str,
        new_max_cost_cents: Optional[int] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Reset an order group by updating its cost limit.

        This effectively clears/resets the group for reuse. If no new cost
        is specified, sets max_cost to 0 (disabled).

        Args:
            group_id: Order group ID to reset
            new_max_cost_cents: New maximum cost in cents (None = 0)

        Returns:
            OperationResult with updated group details
        """
        max_cost = new_max_cost_cents if new_max_cost_cents is not None else 0
        return await self.set_order_group_limit(group_id, max_cost)

    async def reset_order_group_endpoint(
        self,
        group_id: str,
    ) -> OperationResult[bool]:
        """Reset order group matched contracts counter via dedicated endpoint.

        Uses Kalshi's reset endpoint: PUT /portfolio/order_groups/{group_id}/reset
        This resets the matched contracts counter so the group can trade again.

        Args:
            group_id: Order group ID to reset

        Returns:
            OperationResult with True if reset successful
        """
        result = await self._request_with_resilience(
            "PUT",
            f"/portfolio/order_groups/{group_id}/reset",
            params=await self._order_group_mutation_params(group_id),
            operation_name=f"reset_order_group_endpoint({group_id})",
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        # Empty body on success (200/204)
        return OperationResult.ok(
            True,
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def delete_order_group_and_sync(
        self,
        group_id: str,
    ) -> Dict[str, Any]:
        """Delete order group and sync portfolio state.

        Deletes the group (cancels all orders within it), then fetches
        current orders and positions to ensure local state matches.

        Args:
            group_id: Order group ID to delete

        Returns:
            Dict with deleted status, orders, and positions
        """
        # Delete the group
        delete_result = await self.delete_order_group(group_id)

        if not delete_result.success:
            return {
                "deleted": False,
                "error": str(delete_result.error),
                "orders": [],
                "positions": [],
            }

        # Sync portfolio state
        orders_result = await self.get_open_orders_result()
        positions_result = await self.get_positions_result()

        return {
            "deleted": delete_result.data,  # True if deleted, False if not found
            "orders": orders_result.unwrap_or([]),
            "positions": positions_result.unwrap_or([]),
        }

    async def get_order(self, order_id: str, market_id: Optional[str] = None) -> Optional[PlacedOrder]:
        """Get order status.
        
        Returns None on failure for backward compatibility.
        Use get_order_result() for explicit error handling.
        """
        result = await self.get_order_result(order_id, market_id)
        return result.unwrap_or(None)
    
    async def get_order_result(
        self, order_id: str, market_id: Optional[str] = None
    ) -> OperationResult[Optional[PlacedOrder]]:
        """Get order status with explicit result."""
        result = await self._request_with_resilience(
            "GET", f"/portfolio/orders/{order_id}", operation_name=f"get_order({order_id})"
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        return OperationResult.ok(
            self._to_placed_order(result.data.get("order", result.data)),
            latency_ms=result.latency_ms,
            retries=result.retries,
        )
    
    async def get_order_by_client_id_result(
        self, client_order_id: str, market_id: Optional[str] = None,
        min_ts: Optional[int] = None,
    ) -> OperationResult[Optional[PlacedOrder]]:
        """Get order by client_order_id with explicit result.

        Used for idempotency: when we receive a duplicate error, we can look up
        the order to confirm it was accepted and get its current state.

        Query shape: ``GET /portfolio/orders?client_order_id=<id>&ticker=<market>&limit=1000``.
        ``client_order_id`` is the Kalshi idempotency key.  It is not part of
        Kalshi's documented GetOrders query schema, so the scan never relies on
        server-side filtering: every live status page is locally filtered by
        ``client_order_id`` and pagination must be complete before absence is
        meaningful.  The previous limit-10/first-page-only lookup could miss an
        order merely because unrelated newer orders filled the first page.

        Kalshi's documented live order statuses are exactly ``resting``,
        ``executed``, and ``canceled``.  A terminal IOC — filled or canceled
        within ~1s of submit — is invisible if only resting orders are scanned,
        which wedged attempts in RECONCILING forever and suppressed every later
        protective exit (KXBTC15M-26OCT200015 rode −53c to settlement while a
        dead IOC's attempt stayed ``inconclusive_lookup_still_unresolved`` ×7).
        All three explicit status views are therefore scanned.  A transport or
        pagination failure in any one of them makes the whole lookup unresolved;
        it is never treated as evidence of absence.
        """
        params: Dict[str, Any] = {"client_order_id": client_order_id, "limit": 1000}
        if market_id:
            params["ticker"] = market_id
        if min_ts is not None:
            ts = int(min_ts)
            params["min_ts"] = ts // 1000 if ts >= 100_000_000_000 else ts

        total_latency = 0.0
        total_retries = 0
        live_orders_scanned = 0
        live_pages_fetched = 0
        live_max_pages = 20

        async def _scan_live_status(status: str) -> Optional[Dict[str, Any]]:
            """Scan one complete live-status tier, locally matching the coid."""
            nonlocal total_latency, total_retries, live_orders_scanned, live_pages_fetched
            cursor: Optional[str] = None
            seen_cursors: Set[str] = set()
            for page in range(live_max_pages):
                q = dict(params)
                q["status"] = status
                if cursor:
                    q["cursor"] = cursor
                result = await self._request_with_resilience(
                    "GET", "/portfolio/orders",
                    params=q,
                    operation_name=f"get_order_by_client_id({client_order_id[:16]}...)"
                )
                total_latency += result.latency_ms or 0
                total_retries += result.retries or 0
                if not result.success:
                    raise RuntimeError(
                        f"live {status} order lookup failed: {result.error or result.error_message or result}"
                    )
                data = result.data
                if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
                    raise RuntimeError(f"live {status} order response missing orders list")
                live_pages_fetched += 1
                orders = data["orders"]
                live_orders_scanned += len(orders)
                match = next(
                    (
                        o for o in orders
                        if o.get("client_order_id") == client_order_id
                    ),
                    None,
                )
                if match is not None:
                    return match
                cursor = data.get("cursor")
                if not cursor:
                    return None
                if cursor in seen_cursors:
                    raise PaginationIncomplete(f"REPEATED_CURSOR live {status}")
                seen_cursors.add(cursor)
            raise PaginationIncomplete(f"MAX_PAGES_EXCEEDED live {status}")

        try:
            for _status in ("resting", "executed", "canceled"):
                match = await _scan_live_status(_status)
                if match is not None:
                    return OperationResult.ok(
                        self._to_placed_order(match),
                        latency_ms=total_latency,
                        retries=total_retries,
                        live_lookup=True,
                        live_order_status=_status,
                        live_orders_scanned=live_orders_scanned,
                        live_pages_fetched=live_pages_fetched,
                    )
        except Exception as _live_exc:
            return OperationResult.fail(
                _live_exc,
                latency_ms=total_latency,
                retries=total_retries,
                live_orders_scanned=live_orders_scanned,
                live_pages_fetched=live_pages_fetched,
            )

        # Terminal orders eventually leave the live tier.  When the caller
        # supplies the attempt's ticker/time provenance, scan the bounded
        # historical ticker window before treating absence as evidence.  The
        # historical endpoint has no client_order_id filter, so filter locally.
        historical_scanned = False
        historical_count = 0
        historical_error = None
        if market_id and min_ts is not None:
            scan_min_ts = int(min_ts)
            if scan_min_ts >= 100_000_000_000:
                scan_min_ts //= 1000
            hist = await self.get_historical_orders_result(
                ticker=market_id,
                min_ts=max(0, scan_min_ts - 120),
                limit=1000,
            )
            total_latency += hist.latency_ms or 0
            total_retries += hist.retries or 0
            if hist.success and hist.data is not None:
                historical_scanned = True
                historical_count = len(hist.data)
                match = next(
                    (
                        o for o in hist.data
                        if o.get("client_order_id") == client_order_id
                    ),
                    None,
                )
                if match is not None:
                    return OperationResult.ok(
                        self._to_placed_order(match),
                        latency_ms=total_latency,
                        retries=total_retries,
                        historical_lookup=True,
                        historical_orders_scanned=historical_count,
                    )
            else:
                historical_error = str(hist.error or hist.error_message or "historical lookup failed")

        if historical_error is not None:
            return OperationResult.fail(
                RuntimeError(f"historical order lookup incomplete: {historical_error}"),
                latency_ms=total_latency,
                retries=total_retries,
                historical_scanned=False,
                historical_orders_scanned=historical_count,
            )

        # Order not found in the live resting/executed/canceled views (and the
        # bounded historical scan, when its required provenance was available).
        # Return None but success; callers decide whether absence is meaningful.
        return OperationResult.ok(
            None,
            latency_ms=total_latency,
            retries=total_retries,
            historical_scanned=historical_scanned,
            historical_orders_scanned=historical_count,
            historical_error=historical_error,
        )

    async def get_historical_orders_result(
        self,
        *,
        ticker: Optional[str] = None,
        min_ts: Optional[int] = None,
        max_ts: Optional[int] = None,
        limit: int = 1000,
        max_pages: int = 20,
    ) -> OperationResult[List[Dict[str, Any]]]:
        """Fetch archived orders from ``GET /historical/orders``.

        Kalshi moves terminal orders from the live tier to this archive at the
        published ``orders_updated_ts`` cutoff.  There is no server-side
        ``client_order_id`` filter; callers must bound the scan by ticker/time
        and match client IDs locally.  Any incomplete page sequence is a
        failure, never a successful partial absence proof.
        """
        all_orders: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        total_latency = 0.0
        total_retries = 0

        for page in range(max_pages):
            params: Dict[str, Any] = {"limit": min(max(int(limit), 1), 1000)}
            if ticker:
                params["ticker"] = ticker
            if min_ts is not None:
                ts = int(min_ts)
                params["min_ts"] = ts // 1000 if ts >= 100_000_000_000 else ts
            if max_ts is not None:
                ts = int(max_ts)
                params["max_ts"] = ts // 1000 if ts >= 100_000_000_000 else ts
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/historical/orders", params=params,
                operation_name="get_historical_orders",
            )
            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0
            if not result.success:
                return OperationResult.fail(
                    result.error or RuntimeError("historical orders request failed"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page,
                    records_fetched=len(all_orders),
                )
            data = result.data
            if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
                return OperationResult.fail(
                    ValueError("historical orders response missing orders list"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page,
                    records_fetched=len(all_orders),
                )
            all_orders.extend(data["orders"])
            cursor = data.get("cursor")
            if not cursor:
                return OperationResult.ok(
                    all_orders,
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page + 1,
                    records_fetched=len(all_orders),
                    complete=True,
                )
            if cursor in seen_cursors:
                return OperationResult.fail(
                    PaginationIncomplete("REPEATED_CURSOR"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page + 1,
                    records_fetched=len(all_orders),
                )
            seen_cursors.add(cursor)

        return OperationResult.fail(
            PaginationIncomplete("MAX_PAGES_EXCEEDED"),
            latency_ms=total_latency,
            retries=total_retries,
            pages_fetched=max_pages,
            records_fetched=len(all_orders),
        )

    async def get_historical_fills_result(
        self,
        *,
        ticker: Optional[str] = None,
        order_id: Optional[str] = None,
        min_ts: Optional[int] = None,
        max_ts: Optional[int] = None,
        limit: int = 1000,
        max_pages: int = 20,
    ) -> OperationResult[List[Dict[str, Any]]]:
        """Fetch archived user fills from ``GET /historical/fills``.

        Live ``/portfolio/fills`` stops returning rows older than the
        ``trades_created_ts`` cutoff.  As with historical orders, incomplete
        pagination is a failure rather than a partial absence proof.
        """
        all_fills: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        total_latency = 0.0
        total_retries = 0

        for page in range(max_pages):
            params: Dict[str, Any] = {"limit": min(max(int(limit), 1), 1000)}
            if ticker:
                params["ticker"] = ticker
            if order_id:
                params["order_id"] = order_id
            if min_ts is not None:
                ts = int(min_ts)
                params["min_ts"] = ts // 1000 if ts >= 100_000_000_000 else ts
            if max_ts is not None:
                ts = int(max_ts)
                params["max_ts"] = ts // 1000 if ts >= 100_000_000_000 else ts
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/historical/fills", params=params,
                operation_name="get_historical_fills",
            )
            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0
            if not result.success:
                return OperationResult.fail(
                    result.error or RuntimeError("historical fills request failed"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page,
                    records_fetched=len(all_fills),
                )
            data = result.data
            if not isinstance(data, dict) or not isinstance(data.get("fills"), list):
                return OperationResult.fail(
                    ValueError("historical fills response missing fills list"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page,
                    records_fetched=len(all_fills),
                )
            all_fills.extend(data["fills"])
            cursor = data.get("cursor")
            if not cursor:
                return OperationResult.ok(
                    all_fills,
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page + 1,
                    records_fetched=len(all_fills),
                    complete=True,
                )
            if cursor in seen_cursors:
                return OperationResult.fail(
                    PaginationIncomplete("REPEATED_CURSOR"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page + 1,
                    records_fetched=len(all_fills),
                )
            seen_cursors.add(cursor)

        return OperationResult.fail(
            PaginationIncomplete("MAX_PAGES_EXCEEDED"),
            latency_ms=total_latency,
            retries=total_retries,
            pages_fetched=max_pages,
            records_fetched=len(all_fills),
        )

    async def get_historical_cutoff_result(self) -> OperationResult[Dict[str, Any]]:
        """Fetch the live/historical partition cutoffs."""
        return await self._request_with_resilience(
            "GET", "/historical/cutoff", operation_name="get_historical_cutoff"
        )

    async def get_open_orders(self, market_id: Optional[str] = None) -> List[PlacedOrder]:
        """Get open orders. Returns empty list on failure."""
        result = await self.get_open_orders_result(market_id)
        return result.unwrap_or([])
    
    async def get_open_orders_result(
        self, market_id: Optional[str] = None
    ) -> OperationResult[List[PlacedOrder]]:
        """Get open orders with explicit result.

        Supports cursor-based pagination to fetch all open orders across multiple pages.
        This is critical for active trading accounts with many orders.
        """
        all_orders: List[PlacedOrder] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        max_pages = 10  # Safety limit to prevent runaway pagination

        for page in range(max_pages):
            params: Dict[str, Any] = {"status": "resting", "limit": 100}
            if market_id:
                params["ticker"] = market_id
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/portfolio/orders", params=params, operation_name="get_open_orders"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if all_orders:
                    # Return what we have so far on partial failure
                    logger.warning(f"get_open_orders: Partial failure on page {page}, returning {len(all_orders)} orders")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            for order_data in result.data.get("orders", []):
                order = self._to_placed_order(order_data)
                if order:
                    all_orders.append(order)

            cursor = result.data.get("cursor")
            if not cursor:
                break

            if page >= max_pages - 1:
                logger.warning(f"get_open_orders: Hit max_pages limit ({max_pages}), returning {len(all_orders)} orders")
                break

        if cursor:
            return OperationResult.fail(
                PaginationIncomplete("MAX_PAGES"),
                latency_ms=total_latency,
                retries=total_retries,
                data=all_orders,
                metadata={"truncated": True, "pages_fetched": page + 1, "records_fetched": len(all_orders)},
            )

        return OperationResult.ok(
            all_orders,
            latency_ms=total_latency,
            retries=total_retries,
        )
    
    # ------------------------------------------------------------------------
    # Account Data
    # ------------------------------------------------------------------------
    
    async def get_positions(self) -> List[VenuePosition]:
        """Get positions. Returns empty list on failure."""
        result = await self.get_positions_result()
        return result.unwrap_or([])
    
    async def get_positions_result(self) -> OperationResult[List[VenuePosition]]:
        """Get positions with explicit result.

        Supports cursor-based pagination to fetch all positions across multiple pages.
        Handles both market_positions and event_positions from Kalshi API.
        This is critical for accounts with many open positions.
        """
        all_positions: List[VenuePosition] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        max_pages = 10  # Safety limit to prevent runaway pagination

        for page in range(max_pages):
            params: Dict[str, Any] = {"limit": 100}
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/portfolio/positions", params=params, operation_name="get_positions"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if all_positions:
                    # Return what we have so far on partial failure
                    logger.warning(f"get_positions: Partial failure on page {page}, returning {len(all_positions)} positions")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            # Parse market_positions (if present)
            for pos_data in result.data.get("market_positions", []):
                position = self._parse_position(pos_data)
                if position:
                    venue_position = self._to_venue_position(position, raw_data=pos_data)
                    if venue_position:
                        all_positions.append(venue_position)

            # Parse event_positions (if present)
            for pos_data in result.data.get("event_positions", []):
                position = self._parse_position(pos_data)
                if position:
                    venue_position = self._to_venue_position(position, raw_data=pos_data)
                    if venue_position:
                        all_positions.append(venue_position)

            # Fallback to legacy "positions" field if present
            if "positions" in result.data:
                for pos_data in result.data.get("positions", []):
                    position = self._parse_position(pos_data)
                    if position:
                        venue_position = self._to_venue_position(position, raw_data=pos_data)
                        if venue_position:
                            all_positions.append(venue_position)

            cursor = result.data.get("cursor")
            if not cursor:
                break

            # P1-HARDENING: Yield between pages to prevent event loop blocking
            await asyncio.sleep(0)

            if page >= max_pages - 1:
                logger.warning(f"get_positions: Hit max_pages limit ({max_pages}), returning {len(all_positions)} positions")
                break

        if cursor:
            # Pagination was truncated.  Do not return a partial list as complete.
            return OperationResult.fail(
                PaginationIncomplete("MAX_PAGES"),
                latency_ms=total_latency,
                retries=total_retries,
                data=all_positions,
                metadata={"truncated": True, "pages_fetched": page + 1, "records_fetched": len(all_positions)},
            )

        return OperationResult.ok(
            all_positions,
            latency_ms=total_latency,
            retries=total_retries,
        )
    
    async def get_trades(self, limit: int = 100) -> List[VenueTrade]:
        """Get trade history. Returns empty list on failure."""
        result = await self.get_trades_result(limit)
        return result.unwrap_or([])
    
    async def get_trades_result(self, limit: int = 100) -> OperationResult[List[VenueTrade]]:
        """Get trade history with explicit result.

        Supports cursor-based pagination to fetch all trades up to the limit.
        Uses 100-item pages with cursor chaining.
        """
        all_trades: List[VenueTrade] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        remaining = limit
        max_pages = max(1, (limit + 99) // 100)  # Ceiling division

        for page in range(max_pages):
            page_size = min(remaining, 100)
            if page_size <= 0:
                break

            params: Dict[str, Any] = {"limit": page_size}
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/portfolio/trades", params=params, operation_name="get_trades"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if all_trades:
                    # Return what we have so far on partial failure
                    logger.warning(f"get_trades: Partial failure on page {page}, returning {len(all_trades)} trades")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            for trade_data in result.data.get("trades", []):
                trade = self._parse_trade(trade_data)
                if trade:
                    all_trades.append(self._to_venue_trade(trade, raw_data=trade_data))
                    remaining -= 1

            cursor = result.data.get("cursor")
            if not cursor or remaining <= 0:
                break

        return OperationResult.ok(
            all_trades[:limit],
            latency_ms=total_latency,
            retries=total_retries,
        )
    
    async def get_balance(self) -> Dict[str, Decimal]:
        """Get account balance. Returns zeros on failure."""
        result = await self.get_balance_result()
        if not result.success:
            logger.warning(
                "get_balance: API fetch failed, returning zero fallback (error=%s)",
                result.error
            )
        return result.unwrap_or({"USD": Decimal("0"), "locked": Decimal("0")})
    
    async def get_balance_result(self) -> OperationResult[Dict[str, Decimal]]:
        """Get account balance with explicit result."""
        result = await self._request_with_resilience(
            "GET", "/portfolio/balance", operation_name="get_balance"
        )
        
        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )
        
        raw = result.data or {}
        balance_cents = raw.get("balance", 0)
        locked_cents = raw.get("locked_balance", 0)
        
        # Reject nested/unknown formats - Kalshi API returns flat format
        if isinstance(balance_cents, dict):
            raise ValueError(
                f"Unexpected nested balance format. Expected flat format with 'balance' and 'locked_balance' keys. "
                f"Got: {list(balance_cents.keys())}"
            )
        
        # Balance validation: ensure numeric and non-negative
        try:
            balance_usd = Decimal(str(balance_cents)) / 100
            # Prefer Kalshi's exact dollar string (sub-cent precision) when present.
            if raw.get("balance_dollars") is not None:
                balance_usd = Decimal(str(raw["balance_dollars"]))
            locked_usd = Decimal(str(locked_cents)) / 100
            
            if balance_usd < 0:
                raise ValueError(
                    f"Negative balance detected: ${balance_usd}. "
                    f"This indicates an API error or data corruption. "
                    f"Trading halted until resolved."
                )
            if locked_usd < 0:
                raise ValueError(
                    f"Negative locked balance detected: ${locked_usd}. "
                    f"This indicates an API error or data corruption. "
                    f"Trading halted until resolved."
                )
                
        except (ValueError, TypeError) as e:
            raise ValueError(
                f"Invalid balance format (balance_cents={balance_cents}, locked_cents={locked_cents}): {e}"
            )
        
        return OperationResult.ok(
            {
                "USD": balance_usd,
                "locked": locked_usd
            },
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def get_shard_balances(self) -> OperationResult[Dict[int, Decimal]]:
        """Return spendable cash (USD) per Kalshi exchange shard.

        Kalshi splits collateral across matching-engine shards (crypto = 2).
        Orders are collateralized on the shard hosting the market, so this is
        the balance that actually gates a 15m crypto entry.
        """
        from merid.event_venues.kalshi.types import RawVenueBalance

        result = await self._request_with_resilience(
            "GET", "/portfolio/balance", operation_name="get_shard_balances"
        )
        if not result.success:
            return OperationResult.fail(
                result.error, latency_ms=result.latency_ms, retries=result.retries
            )
        raw = result.data or {}
        shards = RawVenueBalance.parse_shard_balances(raw)
        if not shards:
            # Unsharded response: everything lives on shard 0.
            shards = {0: Decimal(str(raw.get("balance", 0) or 0)) / 100}
        return OperationResult.ok(shards, latency_ms=result.latency_ms, retries=result.retries)

    async def transfer_between_shards(
        self,
        source_shard: int,
        destination_shard: int,
        amount_cents: int,
        client_transfer_id: Optional[str] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Move cash between exchange shards within this account.

        Uses ``POST /portfolio/intra_exchange_instance_transfer``.  The wire
        ``amount`` is in centicents.  This never withdraws funds or changes
        positions; it only relocates collateral inside the same Kalshi account.
        """
        import uuid

        if amount_cents <= 0:
            return OperationResult.fail(ValueError("amount_cents must be positive"))
        if source_shard == destination_shard:
            return OperationResult.fail(ValueError("source and destination shard are identical"))
        body = {
            "source": "event_contract",
            "destination": "event_contract",
            "source_exchange_shard": int(source_shard),
            "destination_exchange_shard": int(destination_shard),
            "source_subaccount": 0,
            "destination_subaccount": 0,
            "amount": int(amount_cents) * 100,
            "client_transfer_id": client_transfer_id or str(uuid.uuid4()),
        }
        logger.warning(
            "[SHARD-TRANSFER] requesting %d -> %d amount_cents=%d client_transfer_id=%s",
            source_shard, destination_shard, amount_cents, body["client_transfer_id"],
        )
        return await self._request_with_resilience(
            "POST",
            "/portfolio/intra_exchange_instance_transfer",
            json_data=body,
            operation_name="transfer_between_shards",
        )
    
    async def get_positions_aggregated_by_event(
        self, limit: int = 200
    ) -> OperationResult[Dict[str, Dict[str, Any]]]:
        """Aggregate portfolio positions by event_ticker.

        Fetches all positions via cursor pagination and aggregates
        event_positions and market_positions by their event_ticker,
        summing exposure, cost, PnL, and fees.

        Args:
            limit: Maximum number of positions to fetch per page

        Returns:
            OperationResult containing dict mapping event_ticker -> aggregated stats
        """
        from collections import defaultdict

        agg: Dict[str, Dict[str, Any]] = defaultdict(lambda: {
            "event_exposure": Decimal("0"),
            "total_cost": Decimal("0"),
            "realized_pnl": Decimal("0"),
            "fees_paid": Decimal("0"),
            "market_positions": [],
        })

        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        max_pages = 10

        for page in range(max_pages):
            params: Dict[str, Any] = {"limit": limit}
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/portfolio/positions", params=params, operation_name="get_positions_aggregated"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                if agg:
                    logger.warning(f"get_positions_aggregated: Partial failure on page {page}")
                    break
                return OperationResult.fail(
                    result.error,
                    latency_ms=total_latency,
                    retries=total_retries,
                )

            data = result.data or {}

            # Aggregate event_positions (event-level exposure)
            for ep in data.get("event_positions", []):
                et = ep.get("event_ticker")
                if not et:
                    continue
                a = agg[et]
                a["event_exposure"] += Decimal(str(ep.get("event_exposure", 0)))
                a["total_cost"] += Decimal(str(ep.get("total_cost", 0)))
                a["realized_pnl"] += Decimal(str(ep.get("realized_pnl", 0)))
                a["fees_paid"] += Decimal(str(ep.get("fees_paid", 0)))

            # Aggregate market_positions (roll up into events if event_ticker present)
            for mp in data.get("market_positions", []):
                et = mp.get("event_ticker")
                if not et:
                    # Skip market positions without event context
                    continue
                a = agg[et]
                # Use market_exposure or fallback to position value
                exposure = mp.get("market_exposure") or (mp.get("count", 0) * mp.get("avg_price", 0) / 100)
                a["event_exposure"] += Decimal(str(exposure))
                a["total_cost"] += Decimal(str(mp.get("total_cost", 0)))
                a["realized_pnl"] += Decimal(str(mp.get("realized_pnl", 0)))
                a["fees_paid"] += Decimal(str(mp.get("fees_paid", 0)))
                a["market_positions"].append(mp.get("ticker", ""))

            cursor = data.get("cursor")
            if not cursor:
                break

        return OperationResult.ok(
            dict(agg),
            latency_ms=total_latency,
            retries=total_retries,
        )

    async def get_positions_with_filters(
        self,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 200,
    ) -> OperationResult[Dict[str, List[Dict[str, Any]]]]:
        """Get positions with optional filters and full pagination.

        Supports filters: event_ticker, market_ticker, subaccount_number,
        nonzero (position,total_traded)

        Args:
            filters: Optional dict of filter parameters
            limit: Maximum positions per page (max 200)

        Returns:
            OperationResult with market_positions and event_positions lists
        """
        filters = filters or {}
        all_market: List[Dict[str, Any]] = []
        all_event: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        max_pages = 50  # P0-4 FIX: Prevent unbounded pagination
        page = 0

        while page < max_pages:
            params: Dict[str, Any] = {"limit": min(limit, 200), **filters}
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/portfolio/positions", params=params, operation_name="get_positions_filtered"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0

            if not result.success:
                return OperationResult.fail(
                    result.error or RuntimeError("filtered positions request failed"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    truncated=bool(cursor),
                )

            data = result.data
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("market_positions"), list)
                or not isinstance(data.get("event_positions", []), list)
            ):
                return OperationResult.fail(
                    ValueError("invalid filtered positions response"),
                    latency_ms=total_latency,
                    retries=total_retries,
                    truncated=bool(cursor),
                )
            all_market.extend(data.get("market_positions", []))
            all_event.extend(data.get("event_positions", []))

            cursor = data.get("cursor")
            if not cursor:
                break
            page += 1

        if cursor:
            return OperationResult.fail(
                RuntimeError(f"filtered positions exceeded {max_pages} pages"),
                latency_ms=total_latency,
                retries=total_retries,
                truncated=True,
            )

        return OperationResult.ok(
            {"market_positions": all_market, "event_positions": all_event},
            latency_ms=total_latency,
            retries=total_retries,
        )

    async def get_subaccount_balances(
        self,
    ) -> OperationResult[Dict[str, Any]]:
        """Get all subaccount balances and aggregate totals.

        Returns:
            OperationResult with total_balance and by_subaccount breakdown
        """
        result = await self._request_with_resilience(
            "GET", "/portfolio/subaccounts/balances", operation_name="get_subaccount_balances"
        )

        if not result.success:
            return OperationResult.fail(
                result.error,
                latency_ms=result.latency_ms,
                retries=result.retries,
            )

        data = result.data or {}
        balances = data.get("subaccount_balances", [])

        total_balance = Decimal("0")
        by_subaccount: Dict[str, Decimal] = {}

        for b in balances:
            sub = str(b.get("subaccount_number", "unknown"))
            # Balance may be in cents or decimal dollars depending on API version
            bal_raw = b.get("balance", 0)
            if isinstance(bal_raw, str):
                bal = Decimal(bal_raw)
            else:
                bal = Decimal(str(bal_raw)) / 100  # Assume cents if numeric
            by_subaccount[sub] = bal
            total_balance += bal

        return OperationResult.ok(
            {
                "total_balance": total_balance,
                "by_subaccount": by_subaccount,
                "subaccount_count": len(balances),
            },
            latency_ms=result.latency_ms,
            retries=result.retries,
        )

    async def get_fills(
        self,
        limit: int = 200,
        since_ts: Optional[int] = None,
        ticker: Optional[str] = None,
        order_id: Optional[str] = None,
    ) -> OperationResult[List[Dict[str, Any]]]:
        """Get paginated fills with optional time, ticker and order filters.

        Args:
            limit: Maximum fills per page
            since_ts: Optional minimum timestamp in Unix seconds or milliseconds
            ticker: Optional market ticker filter
            order_id: Optional order ID filter

        Returns:
            OperationResult containing list of fill dicts
        """
        all_fills: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        total_latency = 0.0
        total_retries = 0
        max_pages = 50  # P0-4 FIX: Prevent unbounded pagination
        page = 0
        seen_cursors: Set[str] = set()

        while page < max_pages:
            params: Dict[str, Any] = {"limit": min(limit, 200)}
            if cursor:
                params["cursor"] = cursor
            if since_ts is not None:
                # Internal callers historically use milliseconds, while the
                # Kalshi REST API expects Unix seconds.
                ts = int(since_ts)
                params["min_ts"] = ts // 1000 if ts >= 100_000_000_000 else ts
            if ticker:
                params["ticker"] = ticker
            if order_id:
                params["order_id"] = order_id

            result = await self._request_with_resilience(
                "GET", "/portfolio/fills", params=params, operation_name="get_fills"
            )

            total_latency += result.latency_ms or 0
            total_retries += result.retries or 0
            page += 1

            if not result.success:
                error = result.error or RuntimeError("fills request failed")
                return OperationResult(
                    success=False,
                    data=all_fills,
                    error=error,
                    error_message=str(error),
                    latency_ms=total_latency,
                    retries=total_retries,
                    metadata={"truncated": True, "pages_fetched": page, "records_fetched": len(all_fills)},
                )

            data = result.data
            if not isinstance(data, dict) or not isinstance(data.get("fills"), list):
                error = ValueError("fills response missing fills list")
                return OperationResult(
                    success=False,
                    data=all_fills,
                    error=error,
                    error_message=str(error),
                    latency_ms=total_latency,
                    retries=total_retries,
                    metadata={"truncated": True, "pages_fetched": page, "records_fetched": len(all_fills)},
                )
            fills = data["fills"]
            all_fills.extend(fills)

            cursor = data.get("cursor")
            if not cursor:
                return OperationResult.ok(
                    all_fills,
                    latency_ms=total_latency,
                    retries=total_retries,
                    pages_fetched=page,
                    records_fetched=len(all_fills),
                )
            if cursor in seen_cursors:
                error = PaginationIncomplete("REPEATED_CURSOR")
                return OperationResult(
                    success=False,
                    data=all_fills,
                    error=error,
                    error_message=str(error),
                    latency_ms=total_latency,
                    retries=total_retries,
                    metadata={"truncated": True, "pages_fetched": page, "records_fetched": len(all_fills)},
                )
            seen_cursors.add(cursor)

        error = PaginationIncomplete("MAX_PAGES")
        return OperationResult(
            success=False,
            data=all_fills,
            error=error,
            error_message=str(error),
            latency_ms=total_latency,
            retries=total_retries,
            metadata={"truncated": True, "pages_fetched": page, "records_fetched": len(all_fills)},
        )

    async def compute_portfolio_risk(
        self,
        filters: Optional[Dict[str, Any]] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Compute portfolio risk metrics from positions.

        Calculates per-event exposure, realized PnL, and fees.
        Returns aggregated risk metrics suitable for risk monitoring.

        Args:
            filters: Optional filters for position query (nonzero, etc.)

        Returns:
            OperationResult with by_event breakdown and totals
        """
        from collections import defaultdict

        # Get filtered positions
        pos_result = await self.get_positions_with_filters(filters)
        if not pos_result.success:
            return OperationResult.fail(
                pos_result.error,
                latency_ms=pos_result.latency_ms,
                retries=pos_result.retries,
            )

        pos_data = pos_result.data or {}
        risk: Dict[str, Dict[str, Any]] = defaultdict(lambda: {
            "exposure": Decimal("0"),
            "realized_pnl": Decimal("0"),
            "fees": Decimal("0"),
        })

        # Aggregate event_positions
        for ep in pos_data.get("event_positions", []):
            et = ep.get("event_ticker")
            if not et:
                continue
            r = risk[et]
            r["exposure"] += Decimal(str(ep.get("event_exposure", 0)))
            r["realized_pnl"] += Decimal(str(ep.get("realized_pnl", 0)))
            r["fees"] += Decimal(str(ep.get("fees_paid", 0)))

        # Aggregate market_positions
        for mp in pos_data.get("market_positions", []):
            et = mp.get("event_ticker")
            if not et:
                continue
            r = risk[et]
            exposure = mp.get("market_exposure") or (mp.get("count", 0) * mp.get("avg_price", 0) / 100)
            r["exposure"] += Decimal(str(exposure))
            r["realized_pnl"] += Decimal(str(mp.get("realized_pnl", 0)))
            r["fees"] += Decimal(str(mp.get("fees_paid", 0)))

        # Calculate totals
        total_exposure = sum(v["exposure"] for v in risk.values())
        total_realized = sum(v["realized_pnl"] for v in risk.values())
        total_fees = sum(v["fees"] for v in risk.values())

        return OperationResult.ok(
            {
                "by_event": dict(risk),
                "total_exposure": total_exposure,
                "total_realized_pnl": total_realized,
                "total_fees": total_fees,
                "net_realized_pnl": total_realized - total_fees,
                "event_count": len(risk),
            },
            latency_ms=pos_result.latency_ms,
            retries=pos_result.retries,
        )

    async def compute_var(
        self,
        alpha: float = 0.1,
        filters: Optional[Dict[str, Any]] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Compute simple delta-style VaR from event positions.

        Uses per-event exposure and an assumed shock fraction (alpha) to
        estimate Value at Risk. This is a toy approximation - real VaR would
        use historical shocks or Monte Carlo simulation.

        Args:
            alpha: Shock fraction (e.g., 0.1 = 10% probability change)
            filters: Optional filters for position query

        Returns:
            OperationResult with VaR breakdown by event and portfolio total
        """
        # Get filtered positions
        pos_result = await self.get_positions_with_filters(
            filters={**(filters or {}), "nonzero": "position"}
        )
        if not pos_result.success:
            return OperationResult.fail(
                pos_result.error,
                latency_ms=pos_result.latency_ms,
                retries=pos_result.retries,
            )

        pos_data = pos_result.data or {}
        var_by_event: Dict[str, Decimal] = {}
        total_var = Decimal("0")

        for ep in pos_data.get("event_positions", []):
            exposure_cents = Decimal(str(ep.get("event_exposure", 0)))
            var_cents = abs(exposure_cents) * Decimal(str(alpha))
            et = ep.get("event_ticker")
            if et:
                var_by_event[et] = var_cents
                total_var += var_cents

        return OperationResult.ok(
            {
                "var_by_event_cents": var_by_event,
                "portfolio_var_cents": total_var,
                "portfolio_var_usd": total_var / 100,
                "alpha": alpha,
            },
            latency_ms=pos_result.latency_ms,
            retries=pos_result.retries,
        )

    async def compute_market_pnl(
        self,
        tickers: Optional[List[str]] = None,
    ) -> OperationResult[Dict[str, Any]]:
        """Compute market-level PnL using current mark prices.

        Fetches positions and current market prices to calculate mark-to-market
        PnL for each market position.

        Args:
            tickers: Optional list of tickers to filter (if None, uses all positions)

        Returns:
            OperationResult with total_pnl and per_market breakdown
        """
        # Get positions
        pos_result = await self.get_positions_with_filters(
            filters={"nonzero": "position"} if tickers is None else {"nonzero": "position"}
        )
        if not pos_result.success:
            return OperationResult.fail(
                pos_result.error,
                latency_ms=pos_result.latency_ms,
                retries=pos_result.retries,
            )

        pos_data = pos_result.data or {}
        mps = pos_data.get("market_positions", [])

        # Filter by tickers if specified
        if tickers:
            ticker_set = set(tickers)
            mps = [mp for mp in mps if mp.get("market_ticker") in ticker_set]

        if not mps:
            return OperationResult.ok(
                {"total_pnl_cents": Decimal("0"), "pnl_by_market_cents": {}},
                latency_ms=pos_result.latency_ms,
                retries=pos_result.retries,
            )

        # Fetch marks for all tickers
        market_tickers = [mp.get("market_ticker") for mp in mps if mp.get("market_ticker")]
        marks: Dict[str, int] = {}

        for ticker in market_tickers:
            market_result = await self._request_with_resilience(
                "GET", f"/markets/{ticker}", operation_name=f"get_market_for_pnl({ticker})"
            )
            if market_result.success:
                market_data = market_result.data or {}
                market = market_data.get("market", market_data)
                marks[ticker] = market.get("last_price", 0) or market.get("yes_price", 0)

        # Calculate PnL
        total_pnl = Decimal("0")
        pnl_by_market: Dict[str, Decimal] = {}

        for mp in mps:
            t = mp.get("market_ticker")

            # Quarantine positions with missing or inconsistent side data.
            try:
                side = require_consistent_outcome_side(
                    mp,
                    context=f"kalshi_client pnl ticker={t}",
                )
            except SideValidationError as side_err:
                logger.error(
                    "[PNL-SIDE-INVALID] %s: excluding position from PnL calculation: %s",
                    t, side_err,
                )
                continue

            contracts = int(mp.get("contracts", 0) or mp.get("count", 0))
            avg_price = Decimal(str(mp.get("avg_price", 0)))
            mark = marks.get(t)

            if mark is None:
                continue

            mark_val = Decimal(mark) if side == "yes" else Decimal(100 - mark)
            pos_val = contracts * mark_val
            cost = contracts * avg_price
            pnl = pos_val - cost

            total_pnl += pnl
            pnl_by_market[t] = pnl

        return OperationResult.ok(
            {
                "total_pnl_cents": total_pnl,
                "total_pnl_usd": total_pnl / 100,
                "pnl_by_market_cents": pnl_by_market,
            },
            latency_ms=pos_result.latency_ms,
            retries=pos_result.retries,
        )

    async def aggregate_positions_by_subaccount(
        self,
        subaccount_range: range = range(0, 33),
    ) -> OperationResult[Dict[str, Any]]:
        """Aggregate positions by subaccount number.

        Iterates through subaccount numbers and aggregates exposure,
        cost, realized PnL, and fees for each.

        Args:
            subaccount_range: Range of subaccount numbers to query (default 0-32)

        Returns:
            OperationResult with aggregated data per subaccount
        """
        from collections import defaultdict

        result: Dict[int, Dict[str, Any]] = defaultdict(lambda: {
            "event_exposure": Decimal("0"),
            "total_cost": Decimal("0"),
            "realized_pnl": Decimal("0"),
            "fees_paid": Decimal("0"),
            "market_count": 0,
            "event_count": 0,
        })

        total_latency = 0.0
        total_retries = 0

        for sub in subaccount_range:
            pos_result = await self._request_with_resilience(
                "GET",
                "/portfolio/positions",
                params={"limit": 200, "nonzero": "position", "subaccount_number": sub},
                operation_name=f"get_positions_subaccount_{sub}",
            )

            total_latency += pos_result.latency_ms or 0
            total_retries += pos_result.retries or 0

            if not pos_result.success:
                continue

            data = pos_result.data or {}
            if not data.get("market_positions") and not data.get("event_positions"):
                continue

            agg = result[sub]
            for ep in data.get("event_positions", []):
                agg["event_exposure"] += Decimal(str(ep.get("event_exposure", 0)))
                agg["total_cost"] += Decimal(str(ep.get("total_cost", 0)))
                agg["realized_pnl"] += Decimal(str(ep.get("realized_pnl", 0)))
                agg["fees_paid"] += Decimal(str(ep.get("fees_paid", 0)))
                agg["event_count"] += 1

            for mp in data.get("market_positions", []):
                agg["total_cost"] += Decimal(str(mp.get("total_cost", 0)))
                agg["realized_pnl"] += Decimal(str(mp.get("realized_pnl", 0)))
                agg["fees_paid"] += Decimal(str(mp.get("fees_paid", 0)))
                agg["market_count"] += 1

        # Convert to regular dict with string keys for JSON serialization
        return OperationResult.ok(
            {str(k): dict(v) for k, v in result.items()},
            latency_ms=total_latency,
            retries=total_retries,
        )

    async def get_portfolio_summary(
        self, position_limit: int = 200
    ) -> OperationResult[Dict[str, Any]]:
        """Get comprehensive portfolio summary combining balance and positions.

        Fetches both balance and aggregated positions in parallel for efficiency,
        returning a unified view of account state.

        Args:
            position_limit: Maximum positions per page for aggregation

        Returns:
            OperationResult containing balance, portfolio_value, and by_event breakdown
        """
        from collections import defaultdict

        # Fetch balance and positions in parallel
        balance_result, positions_result = await asyncio.gather(
            self._request_with_resilience("GET", "/portfolio/balance", operation_name="get_balance"),
            self._request_with_resilience(
                "GET", "/portfolio/positions", params={"limit": position_limit}, operation_name="get_positions_summary"
            ),
        )

        # Process balance
        if not balance_result.success:
            return OperationResult.fail(
                balance_result.error,
                latency_ms=balance_result.latency_ms,
                retries=balance_result.retries,
            )

        bal_data = balance_result.data or {}
        balance_cents = bal_data.get("balance", 0)
        
        # FIX: Kalshi API doesn't return portfolio_value field
        # Calculate portfolio value from position cache instead
        portfolio_value_cents = 0
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            cache = get_position_cache()
            positions = cache.get_all_positions(validate_freshness=False)
            
            total_portfolio_cents = 0
            for pos in positions.values():
                if pos.contracts > 0:
                    # 2026-12-18: Decimal(contracts) x float(avg_price) raised
                    # TypeError and silently zeroed portfolio valuation for
                    # every held position; coerce explicitly (None price -> 0).
                    try:
                        _avg = float(pos.avg_price_cents) if pos.avg_price_cents is not None else 0.0
                        cost_basis = float(pos.contracts) * _avg
                    except (TypeError, ValueError):
                        cost_basis = 0.0
                    unrealized_cents = int(float(pos.unrealized_pnl_usd or 0) * 100)
                    total_portfolio_cents += cost_basis + unrealized_cents
            
            if total_portfolio_cents > 0:
                portfolio_value_cents = total_portfolio_cents
        except Exception as exc:
            logger.warning("[client] Failed to fetch portfolio value from cache: %s", exc)
            # Fallback to balance_cents if cache unavailable
            portfolio_value_cents = balance_cents

        if isinstance(balance_cents, dict):
            balance_cents = balance_cents.get("balance", 0)

        # Process positions aggregation
        by_event: Dict[str, Dict[str, Any]] = defaultdict(lambda: {
            "exposure": Decimal("0"),
            "realized_pnl": Decimal("0"),
            "fees": Decimal("0"),
        })

        if positions_result.success:
            pos_data = positions_result.data or {}

            # Aggregate event_positions
            for ep in pos_data.get("event_positions", []):
                et = ep.get("event_ticker")
                if not et:
                    continue
                a = by_event[et]
                a["exposure"] += Decimal(str(ep.get("event_exposure", 0)))
                a["realized_pnl"] += Decimal(str(ep.get("realized_pnl", 0)))
                a["fees"] += Decimal(str(ep.get("fees_paid", 0)))

            # Aggregate market_positions
            for mp in pos_data.get("market_positions", []):
                et = mp.get("event_ticker")
                if not et:
                    continue
                a = by_event[et]
                exposure = mp.get("market_exposure") or (mp.get("count", 0) * mp.get("avg_price", 0) / 100)
                a["exposure"] += Decimal(str(exposure))
                a["realized_pnl"] += Decimal(str(mp.get("realized_pnl", 0)))
                a["fees"] += Decimal(str(mp.get("fees_paid", 0)))

        total_latency = balance_result.latency_ms + (positions_result.latency_ms or 0)
        total_retries = balance_result.retries + (positions_result.retries or 0)

        return OperationResult.ok(
            {
                "balance": Decimal(str(balance_cents)) / 100,
                "portfolio_value": Decimal(str(portfolio_value_cents)) / 100,
                "by_event": dict(by_event),
            },
            latency_ms=total_latency,
            retries=total_retries,
        )

    # ------------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------------
    
    def _parse_market(self, data: Dict[str, Any]) -> Optional[KalshiMarket]:
        """Parse market from API response."""
        try:
            outcomes = []
            
            # Kalshi markets typically have Yes/No outcomes
            # Prefer last_price, then yes_price, then yes_ask.
            # BUGFIX: Use explicit None checks — Python's `or` treats 0 as falsy,
            # causing valid 0-cent prices to fall through incorrectly.
            yes_price_raw = data.get("last_price")
            if yes_price_raw is None:
                yes_price_raw = data.get("yes_price")
            if yes_price_raw is None:
                yes_price_raw = data.get("yes_ask", 0)
            yes_price = Decimal(str(yes_price_raw))

            # For NO, we might not have a direct last_price if it's YES-focused.
            # Use explicit check yes_price > 0 (Decimal(0) is falsy).
            no_price_raw = data.get("no_price") or data.get("no_ask")
            if no_price_raw is None and yes_price > 0:
                no_price = Decimal("100") - yes_price
            elif no_price_raw is None:
                no_price = Decimal("0")
            else:
                no_price = Decimal(str(no_price_raw))

            # Extract bid/ask if available
            yes_bid = Decimal(str(data.get("yes_bid"))) if data.get("yes_bid") is not None else None
            yes_ask = Decimal(str(data.get("yes_ask"))) if data.get("yes_ask") is not None else None
            no_bid = Decimal(str(data.get("no_bid"))) if data.get("no_bid") is not None else None
            no_ask = Decimal(str(data.get("no_ask"))) if data.get("no_ask") is not None else None

            # BUGFIX: Always create outcomes even if price is 0.
            # Price=0 is valid (no trades yet), not "no outcome".
            # Downstream phantom_pricing gate handles degenerate markets.
            outcomes.append(KalshiOutcome(
                outcome_id="yes",
                name="Yes",
                price=yes_price,
                probability=yes_price / Decimal("100"),
                best_bid=yes_bid,
                best_ask=yes_ask
            ))

            outcomes.append(KalshiOutcome(
                outcome_id="no",
                name="No",
                price=no_price,
                probability=no_price / Decimal("100"),
                best_bid=no_bid,
                best_ask=no_ask
            ))
            
            # Kalshi may use "subtitle" instead of "category"
            category = data.get("category") or data.get("subtitle")
            
            # Preserve strike metadata from the raw market record so it flows
            # into EventMarket.raw_data and the catalog enrich step.
            floor = data.get("floor_strike")
            cap = data.get("cap_strike")
            strike = data.get("strike_price")
            custom = data.get("custom_strike")

            def _to_float(v):
                if v is None:
                    return None
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None

            return KalshiMarket(
                ticker=data.get("ticker", ""),
                event_ticker=data.get("event_ticker", ""),
                title=data.get("title", data.get("question", "")),
                description=data.get("description", ""),
                outcomes=outcomes,
                category=category,
                series_ticker=data.get("series_ticker"),
                open_time=self._parse_datetime(data.get("open_time")),
                close_time=self._parse_datetime(data.get("close_time")),
                expiration_time=self._parse_datetime(data.get("expiration_time")),
                settlement_time=self._parse_datetime(data.get("settlement_time")),
                active=data.get("status") in ("open", "active"),  # Kalshi reports live markets as "open" (v1) or "active" (v2)
                status=data.get("status", "open"),
                volume=Decimal(str(data.get("volume", 0))),
                volume_24h=Decimal(str(data.get("volume_24h", 0))) if data.get("volume_24h") is not None else None,
                open_interest=Decimal(str(data.get("open_interest", 0))),
                liquidity=Decimal(str(data.get("liquidity", 0))),
                rules_primary=data.get("rules_primary"),
                rules_secondary=data.get("rules_secondary"),
                resolution_source=data.get("resolution_source"),
                fee_type=data.get("fee_type"),
                fee_multiplier=_to_float(data.get("fee_multiplier")),
                fee_waiver_expiration_time_ms=(
                    int(data["fee_waiver_expiration_time_ms"])
                    if data.get("fee_waiver_expiration_time_ms") not in (None, "")
                    else None
                ),
                tags=data.get("tags", []),
                can_close_position=data.get("can_close_position", True),
                created_at=self._parse_datetime(data.get("created_at")),
                strike_price=_to_float(strike),
                floor_strike=_to_float(floor),
                cap_strike=_to_float(cap),
                custom_strike=custom if isinstance(custom, dict) else None,
                exchange_index=int(data["exchange_index"]) if data.get("exchange_index") not in (None, "") else None,
            )
            
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Failed to parse Kalshi market: {e}")
            return None
    
    def _parse_datetime(self, value: Any) -> Optional[datetime]:
        """Parse datetime from various formats.

        CRITICAL FIX (2026-08-03): parse failures were silently swallowed with a
        generic debug log, dropping critical timing fields (expiration_time,
        close_time, created_at) with no trace. Now logs value + error at WARNING.
        Also: int timestamps were assumed milliseconds - values < 1e12 are
        seconds (1.7e9 range), otherwise ms (1.7e12 range).
        """
        if not value:
            return None
        try:
            if isinstance(value, (int, float)):
                # Unix timestamp: heuristic ms vs s (now ~1.75e9 s / ~1.75e12 ms)
                ts = value / 1000 if value > 1e12 else float(value)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            elif isinstance(value, str):
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            else:
                logger.warning("[PARSE-DATETIME] Unsupported type %s value=%r - returning None",
                               type(value).__name__, value)
        except (ValueError, TypeError, OverflowError, OSError) as e:
            logger.warning("[PARSE-DATETIME] Failed to parse %r: %s - timing field dropped", value, e)
        return None
    
    def _to_event_market(self, market: KalshiMarket) -> EventMarket:
        """Convert to venue-agnostic EventMarket."""
        def _to_outcome(o):
            price_d = o.price / Decimal("100")  # cents -> dollars
            # Use actual bid/ask from API if available; otherwise fallback to price.
            best_bid = (o.best_bid / Decimal("100")) if o.best_bid is not None else price_d
            best_ask = (o.best_ask / Decimal("100")) if o.best_ask is not None else price_d
            return EventOutcome(
                outcome_id=o.outcome_id,
                outcome_name=o.name,
                price=price_d,
                probability=o.probability,
                best_bid=best_bid,
                best_ask=best_ask,
            )

        return EventMarket(
            market_id=market.ticker,
            venue="kalshi",
            question=market.title,
            description=market.description,
            outcomes=[_to_outcome(o) for o in market.outcomes],
            category=market.category,
            tags=market.tags,
            open_time=market.open_time,
            end_date=market.close_time or market.expiration_time,
            active=market.active,
            volume=market.volume,
            open_interest=market.open_interest,
            liquidity=market.liquidity,
            created_at=market.created_at,
            resolved=market.status == "settled",
            resolution=None,
            resolved_at=market.settlement_time,
            raw_data={
                "series_ticker": market.series_ticker,
                "event_ticker": market.event_ticker,
                "volume": int(market.volume) if market.volume is not None else None,
                "status": market.status,
                "close_time": market.close_time.isoformat() if market.close_time else None,
                "strike_price": market.strike_price,
                "floor_strike": market.floor_strike,
                "cap_strike": market.cap_strike,
                "custom_strike": market.custom_strike,
                "rules_primary": market.rules_primary,
                "rules_secondary": market.rules_secondary,
                "resolution_source": market.resolution_source,
                "fee_type": market.fee_type,
                "fee_multiplier": market.fee_multiplier,
                "fee_waiver_expiration_time_ms": market.fee_waiver_expiration_time_ms,
                "yes_bid_dollars": (
                    float(market.outcomes[0].best_bid) / 100
                    if market.outcomes and market.outcomes[0].best_bid is not None
                    else None
                ),
                "yes_ask_dollars": (
                    float(market.outcomes[0].best_ask) / 100
                    if market.outcomes and market.outcomes[0].best_ask is not None
                    else None
                ),
                "exchange_index": market.exchange_index,
            }
        )
    
    def _to_venue_orderbook(self, data: Dict[str, Any], market_id: str) -> VenueOrderBook:
        """Convert to VenueOrderBook.
        
        Kalshi REST API returns orderbook in format:
        {
          "orderbook_fp": {
            "yes_dollars": [["0.0010", "4613.25"], ...],  # [price, size] - YES bids (buying YES)
            "no_dollars": [["0.0010", "4413.00"], ...]   # [price, size] - NO bids (buying NO)
          }
        }
        
        Note: In Kalshi's market model:
        - YES bids = buying YES contracts (bids)
        - NO bids = buying NO contracts (equivalent to YES asks)
        """
        bids = []
        asks = []
        
        # Parse orderbook_fp format (actual API response)
        if "orderbook_fp" in data:
            orderbook_fp = data["orderbook_fp"]
            
            # yes_dollars: YES bids (buying YES contracts) -> goes to bids
            if "yes_dollars" in orderbook_fp and orderbook_fp["yes_dollars"]:
                for price_str, size_str in orderbook_fp["yes_dollars"]:
                    try:
                        price = Decimal(str(price_str))
                        size = Decimal(str(size_str))
                        bids.append((price, size))
                    except (ValueError, TypeError):
                        continue
            
            # no_dollars: NO bids (buying NO contracts) -> goes to asks (equivalent to YES asks)
            if "no_dollars" in orderbook_fp and orderbook_fp["no_dollars"]:
                for price_str, size_str in orderbook_fp["no_dollars"]:
                    try:
                        price = Decimal(str(price_str))
                        size = Decimal(str(size_str))
                        asks.append((price, size))
                    except (ValueError, TypeError):
                        continue
        else:
            # Legacy format fallback (yes_bid, no_bid, yes_ask, no_ask)
            if "yes_bid" in data and data["yes_bid"]:
                bids.append((Decimal(str(data["yes_bid"])) / 100, Decimal("1")))
            if "no_bid" in data and data["no_bid"]:
                bids.append((Decimal(str(data["no_bid"])) / 100, Decimal("1")))
            if "yes_ask" in data and data["yes_ask"]:
                asks.append((Decimal(str(data["yes_ask"])) / 100, Decimal("1")))
            if "no_ask" in data and data["no_ask"]:
                asks.append((Decimal(str(data["no_ask"])) / 100, Decimal("1")))
        
        return VenueOrderBook(
            market_id=market_id,
            outcome_id=None,
            bids=bids,
            asks=asks,
            timestamp=datetime.now(timezone.utc),
            venue="kalshi",
            raw_data=data,
        )
    
    def _to_placed_order(self, data: Dict[str, Any]) -> Optional[PlacedOrder]:
        """Convert a Kalshi order response (V1 or V2) to PlacedOrder.

        V1 ``Order`` objects expose ``action``, ``side``, ``*_price_dollars``
        and ``*_count_fp`` fields.  V2 ``CreateOrderV2Response`` objects are
        smaller and expose ``fill_count`` / ``remaining_count`` fixed-point
        strings and ``average_fill_price`` in dollars.  This parser handles
        both shapes and a number of legacy variants.

        Canonicalization performed here:
        - ``PlacedOrder.side`` is the user action (buy/sell).
        - ``PlacedOrder.outcome_id`` is the user's held outcome (yes/no).
        - ``PlacedOrder.price`` is the market price of that held outcome in
          dollars (the user's own-side price/leg), not the YES-space V2 price.
        - ``raw_data`` is annotated with ``merid_user_outcome`` and
          ``merid_yes_space_price_dollars`` so downstream adapters can recover
          both spaces without re-deriving them.
        """

        def _safe_decimal(value: Any) -> Optional[Decimal]:
            if value is None or value == "":
                return None
            try:
                return Decimal(str(value))
            except (ValueError, TypeError):
                return None

        def _fp_count(*keys: str) -> Decimal:
            for key in keys:
                value = data.get(key)
                if value is not None and value != "":
                    dec = _safe_decimal(value)
                    if dec is not None:
                        return dec
            return Decimal("0")

        def _fp_count_or_none(*keys: str) -> Optional[Decimal]:
            """Parse a quantity while preserving 'field absent' from explicit zero.

            Terminality depends on this distinction: an absent remainder is
            unknown evidence and must fall back to requested-minus-filled;
            an explicit zero remainder is terminal evidence.
            """
            for key in keys:
                value = data.get(key)
                if value is not None and value != "":
                    dec = _safe_decimal(value)
                    if dec is not None:
                        return dec
            return None

        def _derive_user_outcome() -> Optional[str]:
            """Return the user's held outcome (yes/no) from V1/V2 fields."""
            book_side = (data.get("book_side") or "").lower()
            action = (data.get("action") or "").lower()
            outcome_side = (data.get("outcome_side") or "").lower()
            legacy_side = (data.get("side") or "").lower()

            # V2 create-order responses carry book_side.  The user's book side
            # and action together unambiguously identify the held outcome:
            #   bid + buy  = BUY_YES  -> yes
            #   bid + sell = SELL_NO  -> no
            #   ask + buy  = BUY_NO   -> no
            #   ask + sell = SELL_YES -> yes
            if book_side in ("bid", "ask") and action in ("buy", "sell"):
                if book_side == "bid":
                    return "yes" if action == "buy" else "no"
                return "no" if action == "buy" else "yes"

            # V1 user-form responses carry the outcome directly.
            if outcome_side in ("yes", "no") and action in ("buy", "sell"):
                # If the response is the counterparty view the outcome label is
                # still the traded contract; the action is opposite.  The book
                # inference above is preferred; without a book_side, trust the
                # outcome and action pair as the user form if it is internally
                # consistent with a Kalshi order.  BUY_NO is an unusual but
                # economically valid user label in V1.
                return outcome_side

            if legacy_side in ("yes", "no"):
                return legacy_side

            return None

        def _derive_user_action(outcome: Optional[str]) -> str:
            """Return the user action (buy/sell) from V1/V2 fields."""
            action = (data.get("action") or "").lower()
            if action in ("buy", "sell"):
                return action

            book_side = (data.get("book_side") or "").lower()
            outcome_side = (data.get("outcome_side") or data.get("side") or "").lower()
            if outcome == "yes":
                if book_side == "bid":
                    return "buy"
                if book_side == "ask":
                    return "sell"
                # Fallback: infer from raw action if present and consistent.
                if outcome_side == "yes" and action in ("buy", "sell"):
                    return action
            elif outcome == "no":
                if book_side == "ask":
                    return "buy"
                if book_side == "bid":
                    return "sell"
                if outcome_side == "no" and action in ("buy", "sell"):
                    return action

            # 2026-10-19: last-resort default.  Only reachable when the payload
            # has no action, no book_side, and no usable outcome label — the
            # parsed order is already untrusted for direction.  Keep the "buy"
            # placeholder (consumers key on buy/sell; a third value would
            # silently flip sign math in e.g. bracket_risk) but surface it so
            # the degraded payload is visible in audit rather than invisible.
            logger.warning(
                "[ORDER-PARSE-DEGRADED] order_id=%s ticker=%s has no action/"
                "book_side/outcome fields - defaulting side='buy'; verify "
                "against exchange before trusting direction",
                data.get("order_id", data.get("id", "")),
                data.get("ticker", ""),
            )
            return "buy"

        def _market_leg_prices() -> Tuple[Optional[Decimal], Optional[Decimal], Optional[Decimal]]:
            """Return (yes_price, no_price, yes_space_price) as decimals.

            The third value is the YES-space price when it can be determined
            unambiguously (average_fill_price / V2 price); otherwise None.
            """
            yes_dollars = _safe_decimal(data.get("yes_price_dollars"))
            no_dollars = _safe_decimal(data.get("no_price_dollars"))
            avg_fill = _safe_decimal(data.get("average_fill_price"))

            if yes_dollars is not None and no_dollars is not None:
                return yes_dollars, no_dollars, yes_dollars

            if yes_dollars is not None:
                return yes_dollars, (Decimal("1") - yes_dollars), yes_dollars

            if no_dollars is not None:
                yes_p = Decimal("1") - no_dollars
                return yes_p, no_dollars, yes_p

            if avg_fill is not None:
                return avg_fill, (Decimal("1") - avg_fill), avg_fill

            # Legacy integer-cents fields and the catch-all ``price`` field.
            # ``price`` in V2 is YES-space; in V1 it is the user's own-side
            # price.  We use it only as a last resort and do not claim it is
            # YES-space (return None for yes_space).
            for field in ("yes_price", "no_price", "price"):
                value = data.get(field)
                if value is not None and value != "":
                    dec = _safe_decimal(value)
                    if dec is not None:
                        if dec > Decimal("1.0"):
                            dec = dec / Decimal("100")
                        if field == "yes_price":
                            return dec, (Decimal("1") - dec), dec
                        if field == "no_price":
                            yes_p = Decimal("1") - dec
                            return yes_p, dec, yes_p
                        # Generic ``price`` - we cannot distinguish space, so
                        # it is treated as the only known leg and the
                        # complement is synthesized only for display math.
                        return None, None, None

            return None, None, None

        def _order_price() -> Optional[Decimal]:
            # V1 order response: side-specific dollar price strings.
            for field in ("yes_price_dollars", "no_price_dollars"):
                value = data.get(field)
                if value is not None and value != "":
                    return _safe_decimal(value)

            # V2 create response and some fills: average fill price in dollars.
            avg = data.get("average_fill_price")
            if avg is not None and avg != "":
                return _safe_decimal(avg)

            # Legacy V1 integer cents fields.
            for field in ("yes_price", "no_price", "price"):
                value = data.get(field)
                if value is not None and value != "":
                    dec = _safe_decimal(value)
                    if dec is not None:
                        # These are usually in cents when they are integer > 1.
                        if dec > Decimal("1.0"):
                            return dec / 100
                        return dec
            return None

        try:
            # size: prefer initial/remaining/fill fixed-point strings.
            size = _fp_count("initial_count_fp", "count_fp", "count")
            if size == Decimal("0"):
                # V2 create response only has fill_count + remaining_count;
                # derive the initial size from those.
                filled = _fp_count("fill_count", "filled_count")
                remaining = _fp_count("remaining_count")
                size = filled + remaining

            filled_size = _fp_count("fill_count_fp", "fill_count", "filled_count")
            remaining_size = _fp_count_or_none("remaining_count_fp", "remaining_count", "initial_count_fp", "count_fp", "count")

            outcome_id = _derive_user_outcome()
            side = _derive_user_action(outcome_id)

            yes_price, no_price, yes_space_price = _market_leg_prices()

            # Default to the raw best-effort price if our canonical market legs
            # could not be reconstructed.
            if outcome_id == "yes" and yes_price is not None:
                price = yes_price
            elif outcome_id == "no" and no_price is not None:
                price = no_price
            else:
                price = _order_price()

            # Annotate raw_data so port-ledger adapters can recover both spaces.
            annotated = dict(data) if data else {}
            if outcome_id:
                annotated["merid_user_outcome"] = outcome_id
            if yes_space_price is not None:
                annotated["merid_yes_space_price_dollars"] = str(yes_space_price)
            if yes_price is not None:
                annotated["merid_yes_price_dollars"] = str(yes_price)
            if no_price is not None:
                annotated["merid_no_price_dollars"] = str(no_price)

            placed = PlacedOrder(
                order_id=data.get("order_id", data.get("id", "")),
                market_id=data.get("ticker", ""),
                side=side,
                outcome_id=outcome_id,
                size=size,
                price=price,
                filled_size=filled_size,
                remaining_size=remaining_size,
                status=data.get("status", "pending"),
                venue="kalshi",
                created_at=self._parse_datetime(data.get("created_at")),
                raw_data=annotated,
            )
            self._remember_order_market(placed.order_id, placed.market_id)
            return placed
        except (ValueError, TypeError, KeyError) as e:
            logger.warning("Failed to parse Kalshi order: %s", e)
            return None
    
    def _parse_position(self, data: Dict[str, Any]) -> Optional[KalshiPosition]:
        """Parse position from API.
        
        API format (2026): market_positions uses position_fp (fixed-point) for count
        Legacy format: uses count field
        """
        try:
            # Handle both new API format (position_fp) and legacy format (count).
            # Kalshi V2 supports fractional contracts (0.01 granularity); preserve
            # the fixed-point value as Decimal, never truncate to an integer.
            count = Decimal("0")
            if "position_fp" in data:
                count = Decimal(str(data.get("position_fp", "0")))
            elif "count" in data:
                count = Decimal(str(data.get("count", 0)))

            # CRITICAL FIX (2026-08-04): Kalshi REST may express positions as negative
            # `position_fp` values with an empty or missing `side` field. In the V2 API a
            # negative position_fp conventionally means the position is on the NO side
            # (short YES / long NO). Convert the sign into an explicit side so downstream
            # components do not treat the position as invalid and wipe the cache.
            side = data.get("side", "")
            if count < 0:
                count = -count
                if side == "yes":
                    side = "no"
                elif side == "no":
                    side = "yes"
                else:
                    side = "no"  # Fallback: negative position_fp convention = NO
                logger.info(
                    "[KALSHI-POSITION-PARSE] Negative position_fp for %s: normalized to side=%s count=%s",
                    data.get("ticker") or data.get("market_ticker", "unknown"),
                    side,
                    str(count),
                )
            elif not side:
                side = "yes"  # Default for legacy positive positions

            ticker = data.get("ticker") or data.get("market_ticker") or data.get("market_id") or data.get("event_ticker", "")

            # Handle both new format (realized_pnl_dollars) and legacy format (realized_pnl)
            # CRITICAL FIX (2026-08-03): *_dollars fields are DOLLARS; internal convention
            # is CENTS (legacy fields were cents). Convert at parse time so
            # _to_venue_position's /100 is correct for both paths (was 100x shrink).
            realized_pnl = None
            if "realized_pnl_dollars" in data:
                realized_pnl = Decimal(str(data.get("realized_pnl_dollars", 0))) * 100
            elif "realized_pnl" in data:
                realized_pnl = Decimal(str(data.get("realized_pnl", 0)))

            # Handle both new format (market_exposure_dollars) and legacy format (unrealized_pnl)
            unrealized_pnl = None
            if "market_exposure_dollars" in data:
                # New format: market_exposure_dollars is exposure, not unrealized PnL
                # For now, treat as unrealized PnL for compatibility
                unrealized_pnl = Decimal(str(data.get("market_exposure_dollars", 0))) * 100
            elif "unrealized_pnl" in data:
                unrealized_pnl = Decimal(str(data.get("unrealized_pnl", 0)))

            # Handle avg_price - derive from the Kalshi MarketPosition cost fields.
            # CRITICAL FIX (2026-08-27): `market_exposure_dollars` (or `total_traded_dollars`)
            # is the cost paid for the position in the position's own outcome space. Dividing
            # by the absolute position size yields the average entry price in cents. The
            # legacy `avg_price` field is treated as a fallback only; when it is the
            # complement of the cost-derived price (e.g. 42c vs 58c) it is rejected.
            avg_price = Decimal("0")
            avg_price_cents = None

            for exposure_field in ("market_exposure_dollars", "total_traded_dollars"):
                if exposure_field in data:
                    try:
                        exposure = Decimal(str(data.get(exposure_field, 0)))
                        if exposure > 0 and count > 0:
                            avg_price_cents = (exposure / Decimal(count)) * 100
                            break
                    except Exception:
                        pass

            if "avg_price" in data:
                try:
                    raw_avg = Decimal(str(data.get("avg_price", 0)))
                    if raw_avg > 0 and avg_price_cents is not None:
                        # Reject an avg_price that is the YES-complement of the cost basis.
                        if abs(raw_avg + avg_price_cents - Decimal("100")) <= Decimal("1"):
                            logger.warning(
                                "[KALSHI-POSITION-AVG-COMPLEMENT] ticker=%s raw_avg=%s cost_avg=%s - "
                                "ignoring API avg_price because it is the complement of the cost-derived price",
                                ticker, raw_avg, avg_price_cents
                            )
                        elif abs(raw_avg - avg_price_cents) <= Decimal("1"):
                            # API avg_price is consistent with cost; use it.
                            avg_price_cents = raw_avg
                        # else keep the cost-derived value.
                    elif raw_avg > 0:
                        avg_price_cents = raw_avg
                except Exception:
                    pass

            if avg_price_cents is not None and avg_price_cents > 0:
                avg_price = avg_price_cents

            # Handle total_cost - new format uses total_traded_dollars or total_cost_dollars
            total_cost = Decimal("0")
            if "total_cost" in data:
                total_cost = Decimal(str(data.get("total_cost", 0)))
            elif "total_traded_dollars" in data:
                total_cost = Decimal(str(data.get("total_traded_dollars", 0)))
            elif "total_cost_dollars" in data:
                total_cost = Decimal(str(data.get("total_cost_dollars", 0)))

            # CRITICAL FIX (2026-08-13): Do NOT invert the average price for NO positions.
            # `market_exposure_dollars` / `total_traded_dollars` are positive costs in the
            # position's own outcome space, and `position_fp` is signed (positive=YES,
            # negative=NO). Dividing cost by the absolute position size yields the correct
            # own-side average entry price.
            pass

            return KalshiPosition(
                ticker=ticker,
                side=side,
                count=count,
                avg_price=avg_price,
                total_cost=total_cost,
                unrealized_pnl=unrealized_pnl,
                realized_pnl=realized_pnl,
                created_at=self._parse_datetime(data.get("created_at"))
            )
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Failed to parse Kalshi position: {e} data={data}")
            return None
    
    def _to_venue_position(self, pos: KalshiPosition, raw_data: Optional[Dict[str, Any]] = None) -> Optional[VenuePosition]:
        """Convert to VenuePosition.

        Returns None for zero-size or unidentifiable positions so the port
        does not feed closed/aggregate event positions into the ledger.
        """
        if not pos.ticker:
            return None
        if pos.count <= 0:
            return None
        _raw_exchange_index = raw_data.get("exchange_index") if raw_data else None
        if _raw_exchange_index is not None:
            try:
                _raw_exchange_index = int(_raw_exchange_index)
            except Exception:
                _raw_exchange_index = None
        return VenuePosition(
            market_id=pos.ticker,
            outcome_id=pos.side,
            size=Decimal(pos.count),
            average_entry_price=pos.avg_price / 100,  # Convert cents to dollars
            unrealized_pnl=pos.unrealized_pnl / 100 if pos.unrealized_pnl else None,
            realized_pnl=pos.realized_pnl / 100 if pos.realized_pnl else None,
            venue="kalshi",
            created_at=pos.created_at,
            raw_data=raw_data,
            exchange_index=_raw_exchange_index,
        )
    
    def _parse_trade(self, data: Dict[str, Any]) -> Optional[KalshiTrade]:
        """Parse trade from API."""
        try:
            # Preserve fractional contract count from V2 count_fp if available.
            if "count_fp" in data:
                count = Decimal(str(data.get("count_fp", "0")))
            else:
                count = Decimal(str(data.get("count", 0)))
            return KalshiTrade(
                trade_id=data.get("trade_id", data.get("id", "")),
                ticker=data.get("ticker", ""),
                order_id=data.get("order_id", ""),
                side=data.get("side", ""),
                count=count,
                price=Decimal(str(data.get("price", 0))),
                fee=Decimal(str(data.get("fee", 0))),
                timestamp=self._parse_datetime(data.get("created_at")) or datetime.now(timezone.utc)
            )
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Failed to parse Kalshi trade: {e}")
            return None
    
    def _to_venue_trade(self, trade: KalshiTrade, raw_data: Optional[Dict[str, Any]] = None) -> VenueTrade:
        """Convert to VenueTrade."""
        return VenueTrade(
            trade_id=trade.trade_id,
            market_id=trade.ticker,
            order_id=trade.order_id,
            side=trade.side,
            size=Decimal(trade.count),
            price=trade.price / 100,  # Convert cents to dollars
            fee=trade.fee / 100,
            timestamp=trade.timestamp,
            venue="kalshi",
            raw_data=raw_data,
        )

    # ------------------------------------------------------------------------
    # Trades-based volume aggregation
    # ------------------------------------------------------------------------

    async def get_volume_for_window(
        self,
        ticker: str,
        start: datetime,
        end: datetime,
    ) -> OperationResult[Dict[str, Any]]:
        """Aggregate trade volume for a ticker in a time window.

        Paginates through ``GET /trades`` and sums both contract counts
        and price-weighted notional volume.

        Returns dict with:
            - ``total_contracts``: sum of trade counts
            - ``notional_usd``: sum of count × (price_cents / 100)

        Args:
            ticker: Market ticker
            start: Window start (UTC)
            end: Window end (UTC)
        """
        start_ts = int(start.replace(tzinfo=timezone.utc).timestamp())
        end_ts = int(end.replace(tzinfo=timezone.utc).timestamp())
        cursor: Optional[str] = None
        total_contracts = 0
        notional_usd = 0.0
        max_pages = 50  # P0-4 FIX: Prevent unbounded pagination
        pages = 0

        while pages < max_pages:
            params: Dict[str, Any] = {
                "ticker": ticker,
                "limit": 1000,
                "start_ts": start_ts,
                "end_ts": end_ts,
            }
            if cursor:
                params["cursor"] = cursor

            result = await self._request_with_resilience(
                "GET", "/trades", params=params,
                operation_name="get_volume_for_window",
            )
            if not result.success:
                return OperationResult.fail(
                    result.error,
                    latency_ms=result.latency_ms,
                    retries=result.retries,
                    operation="get_volume_for_window",
                )

            for tr in result.data.get("trades", []):
                count = tr.get("count", 0)
                price_cents = tr.get("price", 0)
                total_contracts += count
                notional_usd += count * (price_cents / 100.0)

            cursor = result.data.get("cursor")
            pages += 1
            if not cursor:
                break

        if cursor:
            logger.warning(f"get_volume_for_window: Hit max_pages limit ({max_pages}), returning partial data")

        return OperationResult.ok(
            {
                "total_contracts": total_contracts,
                "notional_usd": round(notional_usd, 2),
            },
            latency_ms=result.latency_ms,
            retries=result.retries,
            operation="get_volume_for_window",
        )


# ═══════════════════════════════════════════════════════════════════════════
# FIX message parsing utilities
# ═══════════════════════════════════════════════════════════════════════════

# BusinessRejectReason codes (FIX tag 380) from Kalshi FIX docs
KALSHI_REJECT_REASONS: Dict[int, str] = {
    0: "Other",
    1: "Unknown ID",
    2: "Unknown Security",
    3: "Unsupported Message Type",
    4: "Application not available",
    5: "Conditionally required field missing",
    6: "Not authorized",
    7: "DeliverTo firm not available at this time",
    18: "Invalid price increment",
}

# Common business reject descriptions for logging
KALSHI_BUSINESS_REJECT_CAUSES: Dict[str, str] = {
    "unknown_security": "Invalid or delisted market ticker (reason 2)",
    "exchange_closed": "Order sent outside trading hours or after market expired",
    "order_exceeds_limit": "Position or order-size limit violated, or insufficient balance",
    "unsupported_msg_type": "Unsupported order type/flag or message type (reason 3)",
    "invalid_quantity": "Negative/zero size, invalid size increments, or missing fields",
}


def parse_fix(msg_str: str) -> Dict[str, str]:
    """Parse a FIX message string into a tag→value dict.

    FIX fields are delimited by SOH (``\\x01``).
    Example: ``'8=FIX.4.4\\x019=...\\x0135=D\\x01'``
    """
    fields = msg_str.strip().split("\x01")
    out: Dict[str, str] = {}
    for f in fields:
        if "=" not in f:
            continue
        tag, val = f.split("=", 1)
        out[tag] = val
    return out


def handle_fix_reject(msg: Dict[str, str]) -> Optional[Exception]:
    """Inspect a parsed FIX message for Reject (35=3) or BusinessMessageReject (35=j).

    Returns:
        KalshiSessionError for session rejects,
        KalshiBusinessError for business rejects,
        None if the message is not a reject.
    """
    msg_type = msg.get("35")

    if msg_type == "3":
        # Session-level Reject
        reason = msg.get("373")
        text = msg.get("58", "")
        ref_tag = msg.get("371")
        ref_type = msg.get("372")
        logger.error(
            f"[kalshi-fix] Session Reject: reason={reason} text={text} "
            f"ref_tag={ref_tag} ref_type={ref_type}"
        )
        try:
            rc = int(reason) if reason is not None else None
        except (ValueError, TypeError):
            rc = None
        return KalshiSessionError(
            text or f"FIX Session Reject",
            reason_code=rc,
        )

    if msg_type == "j":
        # BusinessMessageReject
        code_str = msg.get("380", "0")
        text = msg.get("58", "")
        ref_type = msg.get("372")
        try:
            code = int(code_str)
        except (ValueError, TypeError):
            code = 0
        desc = KALSHI_REJECT_REASONS.get(code, "Unknown")
        logger.error(
            f"[kalshi-fix] BusinessMessageReject: code={code} ({desc}) "
            f"text={text} ref_type={ref_type}"
        )
        return KalshiBusinessError(
            text or desc,
            status_code=400,
            reason_code=code,
            ref_msg_type=ref_type,
        )

    return None

    async def close(self) -> None:
        """Close HTTP client and cleanup resources with Windows error handling.

        Handles Windows-specific asyncio errors gracefully during shutdown
        to prevent ERROR_OPERATION_ABORTED (WinError 995) from propagating.
        """
        if self._http_client is not None:
            try:
                await self._http_client.aclose()
            except asyncio.CancelledError:
                # Normal during shutdown - don't log as error
                pass
            except OSError as e:
                # Handle Windows-specific errors silently
                if self._is_windows_recoverable_error(e):
                    logger.debug("[kalshi] close() suppressed Windows error: %r", e)
                else:
                    logger.warning("[kalshi] close() got OSError: %r", e)
            except Exception as e:
                logger.debug("[kalshi] close() error (non-fatal): %r", e)
            finally:
                self._http_client = None


# ── Singleton ────────────────────────────────────────────────────────────

_client: Optional[KalshiVenueClient] = None
_client_lock = threading.Lock()
_client_shutting_down: bool = False  # SHUTDOWN-FIX: Prevent new client creation after shutdown starts


def get_kalshi_client(config: Optional[KalshiConfig] = None) -> KalshiVenueClient:
    """Get or create the singleton KalshiVenueClient.

    Rate tier is read from KALSHI_RATE_TIER env var (default "basic").
    Set to "advanced", "premier", or "prime" to lift the self-imposed throttle.
    """
    global _client, _client_shutting_down
    
    # MODE CONSISTENCY CHECK: Ensure config matches TradeMode before creating client
    # CRITICAL FIX: Defer mode validation to prevent import-time hang during startup
# ModeResolver import and validation will happen when actually needed, not during import
    try:
        # Only validate mode if config is provided (not during import)
        if config is not None:
            from merid.mode_resolver import ModeResolver, KalshiEnvironment
            ModeResolver.assert_mode_consistency()
            # Additional validation: if config provided, verify use_demo matches mode
            kalshi_env = ModeResolver.get_kalshi_environment()
            # Support both legacy use_demo and new env field
            config_is_demo = False
            if hasattr(config, 'env'):
                config_is_demo = config.env == "demo"
            elif hasattr(config, 'use_demo'):
                config_is_demo = config.use_demo
            else:
                # Default to live if neither field is present
                config_is_demo = False
            
            if kalshi_env == KalshiEnvironment.LIVE and config_is_demo:
                raise RuntimeError(
                    f"MODE_MISMATCH: KalshiEnvironment=LIVE but config indicates demo mode. "
                    f"Set env='live' or use_demo=False for live trading."
                )
            elif kalshi_env == KalshiEnvironment.DEMO and not config_is_demo:
                raise RuntimeError(
                    f"MODE_MISMATCH: KalshiEnvironment=DEMO but config indicates live mode. "
                    f"Set env='demo' or use_demo=True for demo trading."
                )
    except Exception as mode_exc:
        logger.error("get_kalshi_client mode validation failed: %s", mode_exc)
        raise
    
    # SHUTDOWN-FIX: Don't create new client if shutdown has started
    if _client_shutting_down:
        raise RuntimeError("Cannot create KalshiVenueClient: shutdown in progress")
    if _client is None:
        with _client_lock:
            if _client_shutting_down:
                raise RuntimeError("Cannot create KalshiVenueClient: shutdown in progress")
            if _client is None:
                import os as _os
                _rate_tier = _os.getenv("KALSHI_RATE_TIER", "basic")
                _client = KalshiVenueClient(config, rate_tier=_rate_tier)
                # Mark singleton so __del__ doesn't warn about garbage collection
                _client._is_singleton = True
    return _client


async def close_kalshi_client() -> None:
    """Close the singleton KalshiVenueClient — call at shutdown to prevent GC warning.

    This should be called during application shutdown (e.g., in lifespan cleanup)
    to properly close the HTTP client and prevent the garbage-collection warning.
    """
    global _client, _client_shutting_down
    with _client_lock:
        _client_shutting_down = True  # SHUTDOWN-FIX: Prevent any new client creation
        if _client is not None:
            try:
                await _client.close()
            except Exception:
                pass  # Suppress errors during shutdown
            _client = None
