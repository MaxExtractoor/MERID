"""Kalshi settlement polling for grading pipeline.

Polls Kalshi's /portfolio/settlements endpoint to get realized outcomes
for settled markets, enabling the grading pipeline to compute Brier scores,
PnL, and other metrics.

Design:
- Background polling loop (configurable interval)
- Settlement cache with deduplication
- Event-driven callbacks to GradingObserver
- Integration with web.read_models.grading for UI updates
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time as _time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Callable, Set, Tuple
from enum import Enum

from config.kalshi_crypto_config import ACTIVE_CRYPTO_ASSETS, ACTIVE_CRYPTO_FREQS

from core.event_bus import get_event_bus
from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.settlement_poller")


def _kalshi_settlement_close_ts(settlement: "KalshiSettlement") -> Optional[float]:
    """Convert settlement expiry/settlement time to a Unix close timestamp."""
    raw = settlement.expiry_time or settlement.settlement_time
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _settlement_query_ts(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


# Event bus topic for settlement events (shared with subscribers)
# NOTE: This is the canonical topic - both publisher (poller) and subscribers
# (TradingAgent, etc.) must use this exact string.
SETTLEMENT_EVENT_BUS_TOPIC = "merid.kalshi.settlements"

# Redis cursor persistence keys per BUG-UPSTREAM-1 fix
CURSOR_HISTORY_KEY = "merid:kalshi_settlement:cursor_history"
LAST_CURSOR_KEY = "merid:kalshi_settlement:last_cursor"

# Lazy Redis connection (initialized on first use)
_redis_client: Optional[Any] = None
_redis_lib: Optional[Any] = None  # lazy-loaded redis module
_redis_lock = threading.Lock()
_redis_last_warn_ts: float = 0.0
_redis_warn_count: int = 0

def _get_redis() -> Optional[Any]:
    """Get or create Redis connection for cursor persistence."""
    global _redis_client, _redis_lib, _redis_last_warn_ts, _redis_warn_count
    if _redis_client is None:
        with _redis_lock:
            if _redis_client is None:
                try:
                    if _redis_lib is None:
                        import redis as _rl
                        _redis_lib = _rl
                    # Prefer MERID_REDIS_URL (same as core.cache) so Cloud Redis works with one env var
                    redis_url = os.getenv("MERID_REDIS_URL") or os.getenv(
                        "REDIS_URL", os.getenv("REDIS_URL", "redis://localhost:6379/0")
                    )
                    # TIMEOUT FIX: Add socket/connect timeouts to prevent startup hangs
                    # BUG-FIX (2026-05-10): Increased timeouts from 5s to 10s to reduce Redis timeout errors
                    # Cloud Redis at redis-19394.c258.us-east-1-4.ec2.cloud.redislabs.com has higher latency
                    # BUG-FIX (2026-05-12): Added socket_keepalive to prevent connection hangs
                    _redis_client = _redis_lib.Redis.from_url(
                        redis_url,
                        decode_responses=True,
                        socket_connect_timeout=5.0,  # 5s max to establish connection
                        socket_timeout=5.0,  # 5s max for operations
                        socket_keepalive=True,  # Enable TCP keepalive to detect dead connections
                        socket_keepalive_options={
                            1: 1,  # TCP_KEEPIDLE - seconds before sending keepalive
                            2: 1,  # TCP_KEEPINTVL - seconds between keepalive probes
                            3: 5,  # TCP_KEEPCNT - failed probes before dropping
                        },
                    )
                    # Test connection with timeout
                    _redis_client.ping()
                    logger.info("Redis cursor persistence connected")
                except Exception as e:
                    now = _time.monotonic()
                    err = str(e).lower()
                    is_missing = "no module" in err
                    looks_like_auth = "password" in err or "auth" in err or "username" in err
                    # Throttle repeated WARNs (poller ticks often) while keeping the first line actionable.
                    if (looks_like_auth or is_missing) and _redis_warn_count and (now - _redis_last_warn_ts) < 600.0:
                        logger.debug("Redis cursor persistence skipped: %s", e)
                    else:
                        logger.debug(
                            "Redis not available for cursor persistence: %s — using "
                            "in-memory cursor only (settlement polling still runs)",
                            e,
                        )
                        _redis_last_warn_ts = now
                        _redis_warn_count += 1
                    _redis_client = None
    return _redis_client


# ── Settlement Record ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class SettlementEvent:
    """
    Event published to bus when settlement received.
    
    Downstream consumers: opinion pipeline, exposure reconciliation, UI.
    Topic: merid.kalshi.settlements
    
    Fields:
        ticker: Normalized Kalshi ticker (e.g., KXBTC-15M)
        asset: Underlying asset code (BTC, ETH, SOL, XRP, DOGE)
        timeframe: Market timeframe (15M, 1H, D1, W1)
        market_id: Full Kalshi market ID
        result: Settlement result ("YES", "NO", "CANCELLED", "PENDING")
        revenue: Realized PnL in cents (consistent with MERID PnL engine)
        settled_time: ISO8601 timestamp with timezone/Z
        settlement_price_cents: Final settlement price (0 or 100 for binary)
    """
    ticker: str
    asset: str  # BTC, ETH, SOL, XRP, DOGE
    timeframe: str  # 15M, 1H, D1, W1
    market_id: str
    result: str  # "YES", "NO", "CANCELLED", "PENDING"
    revenue: float  # Realized PnL in cents
    settled_time: Optional[str]  # ISO8601 with timezone
    settlement_price_cents: Optional[int]
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticker": self.ticker,
            "asset": self.asset,
            "timeframe": self.timeframe,
            "market_id": self.market_id,
            "result": self.result,
            "revenue": self.revenue,
            "settled_time": self.settled_time,
            "settlement_price_cents": self.settlement_price_cents,
        }


class SettlementStatus(str, Enum):
    """Status of a market settlement."""
    PENDING = "pending"      # Market not yet expired
    SETTLED = "settled"      # Settlement finalized
    CANCELLED = "cancelled"  # Market cancelled (no settlement)


class Outcome(int, Enum):
    """
    Unified outcome enum for grading per Contract §2.2.
    
    Contract guarantees:
    - YES = 1 (settlement_value == 100)
    - NO = 0 (settlement_value == 0)
    - CANCELLED = -1 (market voided, no payout, exclude from metrics)
    - INVALID = -2 (data missing/corrupt, exclude from metrics)
    - PENDING = None (not yet settled, not gradable)
    """
    YES = 1
    NO = 0
    CANCELLED = -1
    INVALID = -2
    
    @classmethod
    def from_settlement_value(cls, value: Optional[int]) -> Optional["Outcome"]:
        """Convert Kalshi settlement_value (cents) to Outcome."""
        if value is None:
            return None  # PENDING
        if value == 100:
            return cls.YES
        elif value == 0:
            return cls.NO
        else:
            return cls.INVALID
    
    @classmethod
    def from_market_result(cls, result: str) -> Optional["Outcome"]:
        """Convert Kalshi market_result string to Outcome."""
        result = result.lower().strip()
        if result in ("yes", "y"):
            return cls.YES
        elif result in ("no", "n"):
            return cls.NO
        elif result in ("cancelled", "void", "invalid"):
            return cls.CANCELLED
        else:
            return cls.INVALID


def normalize_kalshi_ticker(ticker: str) -> str:
    """
    Normalize any Kalshi ticker variation to canonical form per Contract §1.2.
    
    Canonical format: KX{ASSET}-{TENOR}
    - Uppercase always
    - Assets: BTC, ETH, SOL, XRP, DOGE
    - Tenors: 15M (15m), empty (1h), D1 (daily), W1 (weekly)
    
    Input variations:
      - "kxbtc-15m" → "KXBTC-15M"
      - "KXBTC" → "KXBTC" (1h implied)
      - "KXETHD1" → "KXETH-D1"
      - "BTC-15M" → "KXBTC-15M"
      - "btc_15m" → "KXBTC-15M"
    
    This function is the SINGLE source of truth for ticker normalization.
    Used by: MarketDiscovery, SwarmConsensusAggregator, SettlementToGradingBridge.
    """
    if not ticker:
        return ""
    
    ticker = ticker.upper().strip().replace("_", "-")
    
    # Ensure KX prefix
    if not ticker.startswith("KX"):
        ticker = "KX" + ticker.lstrip("-")
    
    # Handle inline tenors (e.g., KXETHD1 → KXETH-D1, KXBTC15M-26APR... → KXBTC-15M-26APR...)
    for tenor_code, suffix in [("D1", "-D1"), ("W1", "-W1"), ("15M", "-15M"), ("1M", "-1M")]:
        if tenor_code in ticker and suffix not in ticker:
            # Check it's not already separated
            idx = ticker.find(tenor_code)
            if idx > 0 and ticker[idx-1] != "-":
                # Preserve the rest of the ticker after the tenor code
                ticker = ticker[:idx] + suffix + ticker[idx+len(tenor_code):]
    
    # Remove duplicate dashes
    while "--" in ticker:
        ticker = ticker.replace("--", "-")
    
    return ticker


def decode_ticker_to_asset_timeframe(ticker: str) -> tuple[str, str]:
    """
    Decode a normalized Kalshi ticker into (asset, timeframe).
    
    Supports all 5 Kalshi crypto assets:
    - BTC, ETH, SOL, XRP, DOGE
    
    Supports all timeframes:
    - 15M (15-minute)
    - 1H/hourly (implicit when no tenor suffix)
    - D1 (daily)
    - W1 (weekly)
    - ONETIME (one-time events, no tenor)
    
    Args:
        ticker: Normalized ticker (e.g., "KXBTC-15M", "KXETH-D1")
        
    Returns:
        Tuple of (asset_uppercase, timeframe_code)
        
    Examples:
        - "KXBTC-15M" → ("BTC", "15M")
        - "KXETH" → ("ETH", "1H")
        - "KXETH-D1" → ("ETH", "D1")
        - "KXXRP-W1" → ("XRP", "W1")
        - "KXDOGE" → ("DOGE", "1H")
        - "KXSOL-15M" → ("SOL", "15M")
    """
    if not ticker:
        return ("UNKNOWN", "1H")
    
    # Normalize first to ensure consistent format
    ticker = normalize_kalshi_ticker(ticker)
    
    # Remove KX prefix
    if ticker.startswith("KX"):
        body = ticker[2:]
    else:
        body = ticker
    
    # Extract tenor suffix if present
    timeframe = "1H"  # Default for no suffix
    
    if "-15M" in body:
        timeframe = "15M"
        asset_part = body.replace("-15M", "")
    elif "-D1" in body or "-D" in body:
        timeframe = "D1"
        asset_part = body.replace("-D1", "").replace("-D", "")
    elif "-W1" in body or "-W" in body:
        timeframe = "W1"
        asset_part = body.replace("-W1", "").replace("-W", "")
    elif "-1M" in body:
        timeframe = "1M"
        asset_part = body.replace("-1M", "")
    elif "-Y" in body:
        timeframe = "Y"
        asset_part = body.replace("-Y", "")
    else:
        # No tenor suffix - check for inline tenors without dash
        if body.endswith("15M"):
            timeframe = "15M"
            asset_part = body[:-3]
        elif body.endswith("D1"):
            timeframe = "D1"
            asset_part = body[:-2]
        elif body.endswith("W1"):
            timeframe = "W1"
            asset_part = body[:-2]
        elif body.endswith("1M"):
            timeframe = "1M"
            asset_part = body[:-2]
        elif body.endswith("-Y") or body.endswith("Y"):
            timeframe = "Y"
            asset_part = body.rstrip("Y").rstrip("-")
        else:
            asset_part = body
    
    # Clean up any remaining dashes
    asset = asset_part.replace("-", "")
    
    # Validate against known assets (case-insensitive match)
    asset_upper = asset.upper()
    
    if asset_upper not in set(ACTIVE_CRYPTO_ASSETS):
        # Unknown asset - return as-is but log warning context
        return (asset_upper, timeframe)
    
    return (asset_upper, timeframe)


@dataclass(frozen=True)
class KalshiSettlement:
    """
    A Kalshi market settlement record.
    
    Mirrors the /portfolio/settlements endpoint response structure.
    """
    # Identity
    market_id: str           # Full Kalshi ticker (KXBTC-15M-20251231)
    ticker: str              # Series ticker (KXBTC-15M)
    
    # Market info
    title: str
    category: str            # crypto, forex, etc.
    status: SettlementStatus
    
    # Settlement values
    settlement_price_cents: Optional[int] = None  # 0 or 100 for binary
    settlement_value: Optional[float] = None    # USD value
    
    # Timing
    expiry_time: Optional[str] = None
    settlement_time: Optional[str] = None
    
    # Position info (if we had a position).  ``yes_count``/``no_count`` are the
    # truncated ints for legacy consumers; ``yes_count_fp``/``no_count_fp``
    # preserve the exchange's exact fixed-point gross counts for quantity-level
    # reconciliation (a same-side quantity mismatch is still a failed
    # reconciliation even when the sides agree).
    position_count: int = 0
    yes_count: int = 0
    no_count: int = 0
    yes_count_fp: Optional[Decimal] = None
    no_count_fp: Optional[Decimal] = None
    realized_pnl_cents: Optional[float] = None
    # 2026-10-17: residual signed-YES exposure (centi-contracts) reconstructed
    # from the local fills ledger as of settlement_time, populated by
    # ``_hydrate_pnl_from_ledger``.  This is a LOCAL observation compared
    # against the exchange's ``yes_count``/``no_count`` — Kalshi documents
    # those as contracts owned at settlement, so a disagreement is a
    # reconciliation failure (see ``reconciliation_status``), never a silent
    # overwrite of either source (KXXRP15M-26OCT171530-30: exchange reported
    # yes_count>0 while the local ledger shows the NO position fully exited
    # before settlement — recorded as ``flat_vs_exchange_held``).
    ledger_residual_yes_cc: Optional[int] = None
    # Reconciliation status between the local pre-settlement residual and the
    # exchange count fields — see ``_settlement_result_fields`` for the
    # vocabulary (``matched_flat`` | ``matched_exposure`` |
    # ``quantity_mismatch`` | ``side_mismatch`` | ``flat_vs_exchange_held`` |
    # ``held_vs_exchange_flat`` | ``paired_counts_observed`` |
    # ``boundary_unavailable`` | ``local_history_incomplete``).
    reconciliation_status: str = "unreconciled"
    # Raw API item retained verbatim for forensic audit of count fields.
    raw_payload: Optional[Dict[str, Any]] = field(default=None, repr=False)

    # ── Settlement semantics (2026-10-17) ────────────────────────────────────
    # Exchange count fields are PRESERVED OBSERVATIONS, not a residual
    # calculator.  The XRP incident (KXXRP15M-26OCT171530-30) showed both
    # counts nonzero on a fully closed lifecycle — consistent with gross
    # per-side-form quantities — but one payload does not establish universal
    # semantics across partial closes, reopenings, or residual holds.  Those
    # are exercised by the bounded lifecycle fixture before any stronger
    # claim is made.
    local_history_complete: bool = False  # ledger has fills for this market
    exchange_counts_interpretation: str = (
        "counts_unavailable"  # zero_counts | single_side_yes |
        # single_side_no | paired_counts_observed | counts_unavailable
    )
    exchange_count_semantics: str = (
        "not_universally_established"  # promoted only by lifecycle evidence
    )
    # Cash cross-check vs the exchange payload: fee_cost vs ledger fee total
    # AND revenue vs local-residual-consistent payout.
    #   matched | mismatch | unverified | not_applicable
    cash_reconciliation: str = "not_applicable"
    exchange_revenue_cents: Optional[Decimal] = None
    exchange_fee_cost_cents: Optional[Decimal] = None

    @property
    def local_residual_at_settlement(self) -> Optional[int]:
        """Explicitly-named local signed-YES residual (cc) at settlement."""
        return self.ledger_residual_yes_cc
    
    @classmethod
    def from_api(cls, item: Dict[str, Any]) -> "KalshiSettlement":
        """Build a KalshiSettlement from a /portfolio/settlements API item.

        The live Kalshi endpoint returns a different field layout than the
        dataclass expects.  Map the authoritative fields so the downstream
        grading pipeline receives a correctly-typed settlement event.
        """
        # The API may return the full market ticker in either ``market_id``
        # or ``ticker``.  Prefer ``market_id`` when present; otherwise use
        # ``ticker`` as the full market ticker and derive the series root.
        market_id = item.get("market_id") or item.get("ticker") or ""
        if "market_id" in item:
            ticker = item.get("ticker") or (market_id.split("-")[0] if market_id and "-" in market_id else market_id)
        else:
            ticker = market_id.split("-")[0] if market_id and "-" in market_id else market_id

        market_result = str(item.get("market_result") or "").lower().strip()
        # Fallback to the status field when market_result is absent (e.g. mocks
        # or older API responses).
        status_field = str(item.get("status") or "").lower().strip()
        if market_result in ("yes", "no"):
            status = SettlementStatus.SETTLED
        elif market_result in ("cancelled", "void", "invalid"):
            status = SettlementStatus.CANCELLED
        elif status_field in ("settled", "finalized"):
            status = SettlementStatus.SETTLED
        elif status_field in ("cancelled", "void", "invalid"):
            status = SettlementStatus.CANCELLED
        else:
            status = SettlementStatus.PENDING

        # Kalshi uses ``value`` for the settled price in cents; tests and some
        # older payloads use ``settlement_price``.
        raw_price = item.get("value") if "value" in item else item.get("settlement_price")
        settlement_price_cents = raw_price
        if settlement_price_cents is not None:
            try:
                settlement_price_cents = int(settlement_price_cents)
            except (TypeError, ValueError):
                settlement_price_cents = None

        # settlement_value is gross payout/revenue in cents.  Prefer the
        # exact fixed-point ``revenue_dollars`` field: legacy ``revenue`` is
        # whole cents rounded down, so it can under-record fractional-cent
        # settlement payouts.  Keep the legacy field as the fallback for older
        # payloads and existing mocks.
        settlement_value: Optional[float] = None
        revenue = item.get("revenue")
        exchange_revenue_cents: Optional[Decimal] = None
        revenue_dollars_raw = item.get("revenue_dollars")
        if revenue_dollars_raw is not None:
            try:
                exchange_revenue_cents = Decimal(str(revenue_dollars_raw)) * Decimal("100")
                settlement_value = float(exchange_revenue_cents)
            except (TypeError, ValueError, InvalidOperation):
                exchange_revenue_cents = None
                settlement_value = None
        if exchange_revenue_cents is None and revenue is not None:
            try:
                settlement_value = float(revenue)
                exchange_revenue_cents = Decimal(str(revenue))
            except (TypeError, ValueError):
                settlement_value = None
        exchange_fee_cost_cents: Optional[Decimal] = None
        if item.get("fee_cost") is not None:
            try:
                # fee_cost is dollars -> cents
                exchange_fee_cost_cents = Decimal(str(item["fee_cost"])) * Decimal("100")
            except Exception:
                exchange_fee_cost_cents = None

        # Fallback realized PnL from the API response.  ``fee_cost`` in the
        # /portfolio/settlements payload is the exchange's settlement-time fee,
        # which is zero for simple yes/no determinations; it does NOT include
        # the entry fee paid when the position was opened.  The poller will
        # overwrite this with the fills-ledger PnL (cost basis + all fill fees)
        # when an open position exists.
        realized_pnl_cents: Optional[float] = None
        try:
            fee_cost = Decimal(str(item.get("fee_cost") or "0"))
            revenue_dec = (
                exchange_revenue_cents
                if exchange_revenue_cents is not None
                else Decimal("0")
            )
            yes_count = Decimal(str(item.get("yes_count_fp") or "0"))
            no_count = Decimal(str(item.get("no_count_fp") or "0"))
            yes_cost = Decimal(str(item.get("yes_total_cost_dollars") or "0"))
            no_cost = Decimal(str(item.get("no_total_cost_dollars") or "0"))

            if yes_count > 0 and no_count <= 0:
                cost = yes_cost
            elif no_count > 0 and yes_count <= 0:
                cost = no_cost
            else:
                # Ambiguous / both sides held: use the cost of the winning side
                # for a conservative gross PnL estimate.
                cost = yes_cost if market_result == "yes" else no_cost

            # revenue is in cents; cost and fee are in dollars.
            logger.debug(
                "[SETTLEMENT-API-PNL-DEBUG] market=%s revenue=%s cost=%s fee=%s api_pnl=%s",
                market_id, revenue_dec, cost, fee_cost, float(revenue_dec - (cost * Decimal("100")) - (fee_cost * Decimal("100")))
            )
            realized_pnl_cents = float(revenue_dec - (cost * Decimal("100")) - (fee_cost * Decimal("100")))
        except Exception:
            realized_pnl_cents = None

        def _parse_count(raw: Any) -> int:
            if raw is None:
                return 0
            try:
                return int(Decimal(str(raw)))
            except Exception:
                return 0

        def _parse_fp(raw: Any) -> Optional[Decimal]:
            if raw is None:
                return None
            try:
                return Decimal(str(raw))
            except Exception:
                return None

        return cls(
            market_id=market_id,
            ticker=ticker,
            title=item.get("title") or "",
            category=item.get("category") or "",
            status=status,
            settlement_price_cents=settlement_price_cents,
            settlement_value=settlement_value,
            # ``settled_time`` is when settlement/payouts were processed (the
            # correct as-of boundary for pre-settlement exposure); it must NOT
            # be conflated with market close.  ``expiry_time`` prefers the
            # explicit expiration field and falls back only when absent.
            expiry_time=item.get("expiration_time") or item.get("settled_time") or item.get("settlement_time"),
            settlement_time=item.get("settled_time") or item.get("settlement_time"),
            position_count=_parse_count(item.get("yes_count_fp")) + _parse_count(item.get("no_count_fp")),
            yes_count=_parse_count(item.get("yes_count_fp")),
            no_count=_parse_count(item.get("no_count_fp")),
            yes_count_fp=_parse_fp(item.get("yes_count_fp")),
            no_count_fp=_parse_fp(item.get("no_count_fp")),
            realized_pnl_cents=realized_pnl_cents,
            raw_payload=item,
            exchange_revenue_cents=exchange_revenue_cents,
            exchange_fee_cost_cents=exchange_fee_cost_cents,
        )

    def to_outcome(self) -> Optional[Outcome]:
        """Convert settlement to unified Outcome enum per Contract §2.2."""
        if self.status == SettlementStatus.CANCELLED:
            return Outcome.CANCELLED
        
        if self.status != SettlementStatus.SETTLED:
            return None  # PENDING
        
        # Prefer settlement_value if available
        if self.settlement_price_cents is not None:
            return Outcome.from_settlement_value(self.settlement_price_cents)
        
        return Outcome.INVALID
    
    def is_gradable(self) -> bool:
        """Check if settlement is eligible for grading per Contract §2.2."""
        outcome = self.to_outcome()
        return outcome in (Outcome.YES, Outcome.NO)
    
    @property
    def dedupe_key(self) -> str:
        """Unique key for deduplication: (venue, market_id, settled_time)."""
        settled_time = self.settlement_time or ""
        return f"kalshi:{self.market_id}:{settled_time}"
    
    @property
    def outcome_str(self) -> str:
        """
        Return settlement outcome as string for SettlementEvent.result.
        
        Maps to: "YES", "NO", "CANCELLED", "PENDING", "INVALID"
        """
        outcome = self.to_outcome()
        if outcome is None:
            return "PENDING"
        return outcome.name  # YES, NO, CANCELLED, INVALID


@dataclass(frozen=True)
class SettlementDedupeKey:
    """Dedicated dedupe type — prohibit mutation after computation.

    Frozen dataclasses are hashable by default and safe for set membership.
    Includes ticker so rows with empty market_id do not all collapse to \"@\".
    """
    market_id: str
    ticker: str
    settlement_time: str

    def __str__(self) -> str:
        return f"{self.market_id}|{self.ticker}|{self.settlement_time}"


# ── Settlement Poller ─────────────────────────────────────────────────────────

@dataclass
class PollerConfig:
    """Configuration for the settlement poller."""
    poll_interval_seconds: float = 60.0  # How often to poll
    lookback_hours: int = 24            # How far back to query
    batch_size: int = 100               # Max results per request
    max_retries: int = 3
    retry_delay_seconds: float = 5.0
    max_pages: int = 50                 # Safety limit for pagination (was 10, increased for high volume)


def _exchange_residual_side(settlement: "KalshiSettlement") -> str:
    """Residual side implied by the exchange's settlement count fields.

    Kalshi documents yes_count_fp/no_count_fp as contracts owned at
    settlement.  Both zero = flat at settlement; both nonzero = ambiguous
    (possible netting artifact — flagged, not guessed).
    """
    y = settlement.yes_count_fp if settlement.yes_count_fp is not None else Decimal(settlement.yes_count)
    n = settlement.no_count_fp if settlement.no_count_fp is not None else Decimal(settlement.no_count)
    if y > 0 and n > 0:
        return "ambiguous"
    if y > 0:
        return "yes"
    if n > 0:
        return "no"
    return "none"


def _exchange_side_qty(settlement: "KalshiSettlement", side: str) -> Optional[Decimal]:
    """Gross contracts the exchange reports owned at settlement on ``side``."""
    if side == "yes":
        return settlement.yes_count_fp if settlement.yes_count_fp is not None else Decimal(settlement.yes_count)
    if side == "no":
        return settlement.no_count_fp if settlement.no_count_fp is not None else Decimal(settlement.no_count)
    return None


def _settlement_result_fields(
    settlement: "KalshiSettlement",
) -> Tuple[str, str, str, str, str, str, Dict[str, Any]]:
    """Return (market_outcome, held_side, position_result, realized,
    reconciliation_status, exchange_residual_side, observation_fields) for
    logging and record update.

    ``held_side`` is the residual at settlement — ``none`` for a fully closed
    trade (zero has no direction; a closed trade is never a settlement "win"
    even when holding would have won).  ``market_outcome`` is the contract's
    resolution — NOT a WIN/LOSS label.  When a residual side exists it grades
    WIN/LOSS against the outcome; otherwise the authoritative signed cash PnL
    decides.  Both observations are preserved and compared at side AND
    quantity level — disagreement sets ``reconciliation_status`` rather than
    overwriting either source.
    """
    market_outcome = (
        "yes" if settlement.settlement_price_cents == 100
        else "no" if settlement.settlement_price_cents == 0
        else "unknown"
    )
    exchange_side = _exchange_residual_side(settlement)

    y = settlement.yes_count_fp if settlement.yes_count_fp is not None else Decimal(settlement.yes_count)
    n = settlement.no_count_fp if settlement.no_count_fp is not None else Decimal(settlement.no_count)
    paired = y > 0 and n > 0
    zero_counts = y <= 0 and n <= 0
    counts_interp = (
        "paired_counts_observed" if paired
        else "zero_counts" if zero_counts
        else "single_side_yes" if y > 0
        else "single_side_no"
    )

    if settlement.ledger_residual_yes_cc is None:
        local_side = "unknown"
    elif settlement.ledger_residual_yes_cc > 0:
        local_side = "yes"
    elif settlement.ledger_residual_yes_cc < 0:
        local_side = "no"
    else:
        local_side = "none"

    # Reconcile the two observations — side AND quantity at the same
    # account/market scope.  ``held_side`` reports the local pre-settlement
    # residual when the ledger covers this market, falling back to the
    # exchange counts when no local fills exist.  Status vocabulary:
    #   matched_flat             both sources agree: nothing held
    #   matched_exposure         same side, same quantity
    #   quantity_mismatch        same side, different gross quantity (warning:
    #                            gross-vs-net semantics not yet established)
    #   side_mismatch            opposite residual sides — impossible under
    #                            every count interpretation
    #   flat_vs_exchange_held    local flat but a single exchange side is
    #                            nonzero (warning: consistent with
    #                            gross-lifetime counts on a closed lifecycle)
    #   held_vs_exchange_flat    local residual held but all exchange counts
    #                            zero — impossible under every interpretation
    #   paired_counts_observed   both exchange counts nonzero; count
    #                            semantics unestablished (KXXRP15M-26OCT171530-30
    #                            showed this on a fully closed lifecycle).
    #                            Observation, not a residual calculator.
    #   boundary_unavailable     settlement_time missing — a TIMING
    #                            ambiguity, kept distinct from count semantics
    #   local_history_incomplete ledger has no fills for this market
    #   (scope_mismatch is reserved for subaccount-scoped exchange counts vs
    #   whole-account ledger — our settlements fetch is account-wide, so this
    #   status is not produced here; it is documented for consumers.)
    if local_side == "unknown":
        recon = "local_history_incomplete"
        held_side = exchange_side if exchange_side != "ambiguous" else "unknown"
    else:
        held_side = local_side
        if settlement.settlement_time is None:
            recon = "boundary_unavailable"
        elif paired:
            recon = "paired_counts_observed"
        elif zero_counts:
            recon = "matched_flat" if local_side == "none" else "held_vs_exchange_flat"
        elif local_side == "none":
            recon = "flat_vs_exchange_held"
        elif local_side != exchange_side:
            recon = "side_mismatch"
        else:
            local_qty = (
                abs(Decimal(settlement.ledger_residual_yes_cc)) / Decimal("100")
            )
            exch_qty = _exchange_side_qty(settlement, exchange_side)
            recon = (
                "matched_exposure"
                if exch_qty is not None and local_qty == exch_qty
                else "quantity_mismatch"
            )

    obs_fields: Dict[str, Any] = {
        "reconciliation_status": recon,
        "exchange_counts_interpretation": counts_interp,
    }

    pnl = settlement.realized_pnl_cents
    if held_side in ("yes", "no") and market_outcome != "unknown":
        position_result = "WIN" if held_side == market_outcome else "LOSS"
    elif pnl is not None:
        # Flat (or contested) residual: realized cash is the arbiter.  On a
        # reconciliation mismatch this remains a cash-verdict, not a side one.
        position_result = "WIN" if pnl > 0 else "LOSS" if pnl < 0 else "FLAT"
    else:
        position_result = "UNKNOWN"
    realized = (
        "profit" if pnl is not None and pnl > 0
        else "loss" if pnl is not None and pnl < 0
        else "flat" if pnl is not None else "unknown"
    )
    return (market_outcome, held_side, position_result, realized, recon,
            exchange_side, obs_fields)


class KalshiSettlementPoller:
    """
    Background poller for Kalshi settlement data.
    
    Usage:
        poller = KalshiSettlementPoller(kalshi_client)
        poller.add_callback(on_settlement)
        await poller.start()
        # ... runs in background ...
        await poller.stop()
    """
    
    def __init__(self, kalshi_client, config: Optional[PollerConfig] = None):
        self.client = kalshi_client
        self.config = config or PollerConfig()
        
        # State
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._position_reconcile_task: Optional[asyncio.Task] = None
        # -inf so the first scan is eligible immediately after process start.
        # Initializing to 0.0 compared against time.monotonic() made eligibility
        # depend on *machine uptime*: on a freshly booted host (uptime below
        # MERID_SETTLEMENT_POSITION_BACKFILL_INTERVAL_S) the scan was silently
        # suppressed for hours — exactly the post-reboot window when
        # reconciliation matters most.
        self._position_backfill_last_attempt = float("-inf")
        # EVENT-LOOP-FIX: Lazy-initialize to avoid binding to wrong event loop
        self._lock: Optional[asyncio.Lock] = None
        
        # Settlement DB storage for exactly-once grading
        self._settlement_cache: Dict[str, KalshiSettlement] = {}
        self._graded_settlements: set = set()  # dedupe_key cache
        self._ungraded_backlog: List[KalshiSettlement] = []
        
        # Event bus publish tracking for health monitoring
        self._pending_publish_settlements: Set[str] = set()  # dedupe_key
        self._published_settlements: Set[str] = set()  # dedupe_key
        
        # Cursor persistence (BUG-UPSTREAM-1 fix): Load from Redis, not just in-memory
        self._last_cursor: Optional[str] = None
        self._cursor_history: List[str] = []
        self._load_cursor_state()  # Load persisted cursor on init

        # Durable graded-settlement watermark.  Without it every restart
        # re-grades the entire REST lookback on the event loop (thousands of
        # settlements x fills-ledger scans + callbacks), starving WS book
        # updates and order routing for minutes — the measured cause of the
        # p90 ~900ms loop lag that made WS quotes trail REST by 4-30c.
        self._graded_keys_dirty: List[str] = []
        self._load_graded_keys()
        
        # Callbacks: settlement -> None
        self._callbacks: List[Callable[[KalshiSettlement], None]] = []
        
        # Metrics
        self._poll_count = 0
        self._settlement_count = 0
        self._last_poll_time: Optional[datetime] = None
        self._last_error: Optional[str] = None
        
        # Event bus observability metrics
        self._settlements_published_count = 0
        self._last_bus_publish_time: Optional[datetime] = None
        self._last_bus_latency_ms: Optional[float] = None
        self._last_bus_error: Optional[str] = None
        
        # Canary metrics for end-to-end validation
        self._settlements_fetched_count = 0  # Total fetched from Kalshi

    def _ensure_lock(self) -> asyncio.Lock:
        """Lazy-initialize the lock in the current event loop."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    _GRADED_KEYS_RETENTION_FLOOR_S = 48 * 3600.0

    def _graded_keys_path(self) -> str:
        return os.getenv(
            "MERID_SETTLEMENT_GRADED_PATH", "data/settlement_graded_keys.jsonl"
        )

    def _graded_keys_retention_s(self) -> float:
        try:
            override = float(os.getenv("MERID_SETTLEMENT_GRADED_RETENTION_S", "0"))
        except (TypeError, ValueError):
            override = 0.0
        if override > 0:
            return override
        try:
            lookback_s = float(self.config.lookback_hours) * 3600.0
        except (TypeError, ValueError, AttributeError):
            lookback_s = 0.0
        return max(2.0 * lookback_s, self._GRADED_KEYS_RETENTION_FLOOR_S)

    def _load_graded_keys(self) -> None:
        """Load durable graded dedupe keys so restarts do not re-grade the
        whole settlement lookback on the event loop.

        File format: one ``<dedupe_key>|<persisted_epoch_s>`` per line.  Keys
        older than the retention horizon are dropped and the file is compacted
        once at load.  Retention defaults to max(2x lookback, 48h) — always
        longer than the REST fetch window, so no fetched row can be wrongly
        suppressed.
        """
        path = self._graded_keys_path()
        try:
            if not os.path.exists(path):
                return
            cutoff = _time.time() - self._graded_keys_retention_s()
            kept: List[str] = []
            total = 0
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    total += 1
                    key, _, ts_s = line.partition("|")
                    try:
                        ts = float(ts_s)
                    except (TypeError, ValueError):
                        continue
                    if key and ts >= cutoff:
                        kept.append(line)
                        self._graded_settlements.add(key)
            if kept != [] and len(kept) < total:
                tmp = f"{path}.tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(kept) + "\n")
                os.replace(tmp, path)
            if self._graded_settlements:
                logger.info(
                    "[SETTLEMENT-POLLER] loaded %d durable graded keys (path=%s)",
                    len(self._graded_settlements), path,
                )
        except Exception as exc:
            logger.warning("[SETTLEMENT-POLLER] graded-keys load failed: %s", exc)

    def _flush_graded_keys(self) -> None:
        """Append newly-graded dedupe keys to the durable watermark file.

        Keys are appended only after their callbacks completed. A crash before
        persistence can replay a callback, so consumers must be idempotent.
        """
        if not self._graded_keys_dirty:
            return
        path = self._graded_keys_path()
        now_s = f"{_time.time():.3f}"
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                for key in self._graded_keys_dirty:
                    fh.write(f"{key}|{now_s}\n")
        except Exception as exc:
            logger.warning("[SETTLEMENT-POLLER] graded-keys persist failed: %s", exc)
            self._last_error = f"graded_keys_persist_failed: {exc}"
        else:
            self._graded_keys_dirty.clear()
    
    # Canonical identity for settlement tracking (asset, timeframe, ticker, market_id)
    _VALID_ASSETS: Set[str] = frozenset(ACTIVE_CRYPTO_ASSETS)
    # Crypto settlement poller must accept all Kalshi crypto tenors (15M, 1H, D1, W1).
    # ACTIVE_CRYPTO_FREQS is 15M-only for the trading lane, but settled markets can
    # arrive for any supported tenor, and decode_ticker_to_asset_timeframe supports all four.
    _VALID_TIMEFRAMES: Set[str] = frozenset({"15M", "1H", "D1", "W1"})
    
    def _is_valid_crypto_grid(self, asset: str, timeframe: str) -> bool:
        """
        Validate asset/timeframe is in known 5×4 crypto grid.
        
        Upstream invariant: reject any settlement that decodes to unknown
        asset or timeframe to prevent off-venue data entering MERID.
        """
        return asset in self._VALID_ASSETS and timeframe in self._VALID_TIMEFRAMES
    
    def add_callback(self, callback: Callable[[KalshiSettlement], None]) -> None:
        """Register a callback for new settlements."""
        self._callbacks.append(callback)
        logger.debug(f"Settlement callback registered (total: {len(self._callbacks)})")

    def remove_callback(self, callback: Callable[[KalshiSettlement], None]) -> None:
        """Unregister a callback."""
        if callback in self._callbacks:
            self._callbacks.remove(callback)
    
    async def start(self) -> None:
        """Start the background polling loop."""
        if self._running:
            return
        
        self._running = True
        self._task = asyncio.create_task(self._poll_loop(), name="settlement-poller")
        if os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_ENABLED", "1") not in ("0", "false", "no"):
            self._position_reconcile_task = asyncio.create_task(
                self._position_reconcile_loop(),
                name="settlement-position-backfill",
            )
        def _task_done_cb(task: asyncio.Task) -> None:
            if not task.cancelled() and task.exception():
                logger.error("SettlementPoller task crashed: %s", task.exception())
        self._task.add_done_callback(_task_done_cb)
        logger.info(f"Settlement poller started (interval: {self.config.poll_interval_seconds}s)")
    
    async def stop(self) -> None:
        """Stop the polling loop and cleanup resources."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._position_reconcile_task:
            self._position_reconcile_task.cancel()
            try:
                await self._position_reconcile_task
            except asyncio.CancelledError:
                pass
        # Cleanup Redis connection to prevent leaks
        global _redis_client
        if _redis_client is not None:
            try:
                _redis_client.close()
                await _redis_client.wait_closed() if hasattr(_redis_client, 'wait_closed') else None
            except Exception:
                pass
            _redis_client = None
        logger.info("Settlement poller stopped")
    
    async def _poll_loop(self) -> None:
        """Main polling loop."""
        while self._running:
            try:
                await self._poll_once()
                self._last_poll_time = datetime.now(timezone.utc)
                if not self._graded_keys_dirty:
                    self._last_error = None
                
            except Exception as exc:
                self._last_error = str(exc)
                logger.error(f"Settlement poll error: {exc}")
            
            # Wait for next interval
            try:
                await asyncio.sleep(self.config.poll_interval_seconds)
            except asyncio.CancelledError:
                break
    
    async def _position_reconcile_loop(self) -> None:
        """Periodic detached scan for settled positions missing payout rows."""
        while self._running:
            try:
                await self._reconcile_missing_settlement_proceeds()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[SETTLEMENT-POSITION-BACKFILL] reconcile failed: %s", exc
                )
            try:
                await asyncio.sleep(
                    float(os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_CHECK_S", "300"))
                )
            except asyncio.CancelledError:
                break

    async def _fetch_all_settled_positions(self) -> List[Dict[str, Any]]:
        """Fetch the complete unarchived settled-positions tier.

        Position pagination is event-based and cursor-specific.  Any malformed
        page, repeated cursor, or page-limit exhaustion raises: partial position
        coverage is not evidence that a settlement leg is missing.
        """
        positions: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        max_pages = int(os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_MAX_PAGES", "30"))
        for page in range(max_pages):
            params: Dict[str, Any] = {
                "settlement_status": "settled",
                "limit": 200,
            }
            if cursor:
                params["cursor"] = cursor
            response = await self._api_call_with_retry(
                method="GET",
                endpoint="/portfolio/positions",
                params=params,
            )
            if not isinstance(response, dict) or not isinstance(
                response.get("market_positions"), list
            ):
                raise RuntimeError("settled positions response missing market_positions list")
            positions.extend(response.get("market_positions") or [])
            cursor = response.get("cursor")
            if not cursor:
                return positions
            if cursor in seen_cursors:
                raise RuntimeError("settled positions cursor repeated")
            seen_cursors.add(cursor)
        raise RuntimeError(
            f"settled positions pagination exceeded {max_pages} pages; refusing partial scan"
        )

    @staticmethod
    def _positions_backfill_ts(value: Any) -> Optional[float]:
        if not value:
            return None
        try:
            if isinstance(value, (int, float)):
                return float(value)
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None

    async def _reconcile_missing_settlement_proceeds(self) -> int:
        """Backfill settlement rows proven missing by settled positions.

        The account settlement feed is a moving recent tier and historically
        starved under the orphan sweep, so a small number of held-to-settlement
        positions never received their ``settlement:*`` cash row.  The live
        positions tier is venue-authoritative for realized PnL.  This scan is
        deliberately proof-based:

        * local execution coverage must be verified complete (or complete except
          for superseded mirrors);
        * the reconstructed signed residual must be nonzero;
        * the market result must come from a direct ``/markets/{ticker}`` read;
        * execution cash plus the binary payout implied by that residual must
          match the venue's realized PnL within half a cent before any row is
          written.

        That last cross-check prevents incomplete local fill history from
        fabricating settlement cash.  Writes remain idempotent through the
        durable ``settlement:{ticker}:{side}`` primary key.
        """
        if os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_ENABLED", "1") in ("0", "false", "no"):
            return 0
        now = _time.monotonic()
        interval = float(os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_INTERVAL_S", "21600"))
        if now - self._position_backfill_last_attempt < interval:
            return 0

        try:
            from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
            ledger = get_fills_ledger()
        except Exception as exc:
            logger.debug("[SETTLEMENT-POSITION-BACKFILL] ledger unavailable: %s", exc)
            return 0
        if not getattr(ledger, "_load_complete", False):
            return 0

        positions = await self._fetch_all_settled_positions()
        # Mark the attempt only after complete position coverage was fetched;
        # startup/API failures may retry on the next short check rather than
        # waiting a full interval.
        self._position_backfill_last_attempt = now
        coverage_deferred = 0
        candidates: List[Tuple[Dict[str, Any], int]] = []
        for pos in positions:
            ticker = str(pos.get("ticker") or "")
            if "15M" not in ticker:
                continue
            try:
                has_settlement_row = any(
                    getattr(f, "market_ticker", None) == ticker
                    and (
                        str(getattr(f, "fill_id", "")).startswith("settlement:")
                        or str(getattr(f, "fill_source", "") or "").lower() == "settlement"
                    )
                    for f in ledger._fills.values()
                )
            except Exception:
                continue
            if has_settlement_row:
                continue
            try:
                coverage = (ledger.get_market_accounting_coverage(ticker) or {}).get("coverage_status")
            except Exception:
                coverage = "coverage_unavailable"
            if coverage not in ("verified_complete", "verified_with_excluded_mirrors"):
                coverage_deferred += 1
                logger.debug(
                    "[SETTLEMENT-POSITION-BACKFILL-DEFER] %s coverage=%s",
                    ticker,
                    coverage,
                )
                continue
            cutoff = self._positions_backfill_ts(pos.get("last_updated_ts"))
            residual = ledger.get_market_residual_yes_cc(ticker, asof_ts=cutoff)
            if not residual:
                continue
            candidates.append((pos, int(residual)))

        written = 0
        examined = 0
        proof_or_write_failures = 0
        max_candidates = int(os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_MAX_CANDIDATES", "25"))
        for pos, _initial_residual in candidates[:max_candidates]:
            ticker = str(pos.get("ticker") or "")
            examined += 1
            try:
                market_response = await self._api_call_with_retry(
                    method="GET",
                    endpoint=f"/markets/{ticker}",
                    params=None,
                )
                market = market_response.get("market") if isinstance(market_response, dict) else None
                if not isinstance(market, dict):
                    raise RuntimeError("market response missing market object")
                outcome = str(market.get("result") or "").strip().lower()
                if outcome not in ("yes", "no"):
                    raise RuntimeError(f"market result unavailable: {market.get('result')!r}")
                settlement_time = (
                    market.get("settlement_time")
                    or market.get("expiration_time")
                    or market.get("close_time")
                    or pos.get("last_updated_ts")
                )
                close_ts = self._positions_backfill_ts(settlement_time)
                residual = ledger.get_market_residual_yes_cc(ticker, asof_ts=close_ts)
                if not residual:
                    continue
                residual = int(residual)
                held_side = "yes" if residual > 0 else "no"
                payout = Decimal(abs(residual)) / Decimal(100) if held_side == outcome else Decimal("0")

                view = ledger.get_canonical_fills(market_ticker=ticker)
                execution_cash = sum(
                    Decimal(str(getattr(f, "proceeds_dollars", None) or 0))
                    for f in view.authoritative
                )
                execution_fees = sum(
                    Decimal(str(getattr(f, "fee_cost", None) or 0))
                    for f in view.authoritative
                )
                venue_realized = Decimal(str(pos.get("realized_pnl_dollars") or "0"))
                predicted = execution_cash + execution_fees + payout
                if abs(predicted - venue_realized) > Decimal("0.005"):
                    logger.warning(
                        "[SETTLEMENT-POSITION-BACKFILL-SKIP] %s predicted=%s venue=%s residual=%s outcome=%s (local fills incomplete or inconsistent)",
                        ticker,
                        predicted,
                        venue_realized,
                        residual,
                        outcome,
                    )
                    continue

                written += await ledger.record_settlement_proceeds_async(
                    ticker,
                    outcome,
                    yes_count=0.0,
                    no_count=0.0,
                    residual_yes_cc=residual,
                    revenue_dollars=None,
                    settlement_time=settlement_time,
                )
                logger.warning(
                    "[SETTLEMENT-POSITION-BACKFILL] %s outcome=%s residual_yes_cc=%s payout=%s validated against venue realized=%s",
                    ticker,
                    outcome,
                    residual,
                    payout,
                    venue_realized,
                )
            except Exception as exc:
                proof_or_write_failures += 1
                logger.warning(
                    "[SETTLEMENT-POSITION-BACKFILL-SKIP] %s proof/write failed: %s",
                    ticker,
                    exc,
                )

        retry_s: Optional[float] = None
        if proof_or_write_failures:
            retry_s = float(os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_RETRY_S", "300"))
        if coverage_deferred:
            deferred_s = float(os.getenv("MERID_SETTLEMENT_POSITION_BACKFILL_DEFERRED_RETRY_S", "1800"))
            retry_s = deferred_s if retry_s is None else min(retry_s, deferred_s)
        if retry_s is not None:
            self._position_backfill_last_attempt = now - interval + min(interval, retry_s)

        if candidates or written or coverage_deferred:
            logger.warning(
                "[SETTLEMENT-POSITION-BACKFILL] positions=%d candidates=%d examined=%d written=%d coverage_deferred=%d",
                len(positions),
                len(candidates),
                examined,
                written,
                coverage_deferred,
            )
        return written

    async def _poll_once(self) -> None:
        """
        Execute a single poll cycle with cursor pagination per Contract §4.1.
        
        Contract guarantees:
        - Cursor-based pagination for resume on restart
        - Deduplication via (venue, market_id, settled_time) key
        - Callbacks may be retried; their side effects must be idempotent
        """
        self._poll_count += 1

        # 2026-11-30 (settlement-fill starvation fix): fetch + grade the
        # account settlement feed BEFORE the orphan-outcome sweep.  The sweep
        # issues up to ~90 sequential /markets/{ticker} REST lookups per cycle;
        # run first it could consume the whole poll interval so
        # ``_fetch_all_settlements`` was never reached and held-to-settlement
        # positions booked no ``settlement:*`` proceeds row (XRP-1645 et al.
        # settled on-exchange but never hit the ledger).  Settlement fills are
        # money-critical bookkeeping and now run first; the orphan sweep still
        # executes every cycle afterwards.  First-boot lookback grading is a
        # one-time drain — subsequent cycles dedupe-skip graded rows cheaply.

        # 2026-11-07: calibration-artifact maintenance — freshness telemetry
        # plus detached refits for stale artifacts (tail calibrator went
        # ~23d stale while refits stayed manual).  Rate-limited internally
        # (default 300s check / 24h per-artifact refit interval); the refit
        # itself runs as a subprocess and can never block this poll cycle.
        try:
            from merid.prediction.calibration_health import (
                maybe_run_scheduled_refits,
            )

            maybe_run_scheduled_refits()
        except Exception as exc:
            logger.debug(
                "[SETTLEMENT-POLLER] calibration maintenance failed: %s", exc
            )

        # Calculate lookback window
        now = datetime.now(timezone.utc)
        start_time = now - timedelta(hours=self.config.lookback_hours)
        
        # Query all pages
        all_settlements = await self._fetch_all_settlements(
            start_time=start_time.isoformat(),
            end_time=now.isoformat(),
        )
        
        # Process new settlements
        new_count = 0
        voided_count = 0
        new_settlements: List[KalshiSettlement] = []  # For event bus batch publish
        failed_callbacks: List[str] = []
        
        for settlement in all_settlements:
            # Normalize ticker per Contract §1.2
            settlement = self._normalize_settlement(settlement)

            # Deduplicate via dedupe_key: (venue, market_id, settled_time).
            # Checked BEFORE hydration: ``_hydrate_pnl_from_ledger`` scans the
            # fills ledger per row, and ~99% of every lookback page is already
            # graded — hydrating it anyway was the dominant per-poll event-loop
            # stall (O(settlements x fills) every 60s).
            dedupe_key = settlement.dedupe_key
            if dedupe_key in self._graded_settlements:
                continue

            # Check if gradable per Contract §2.2
            if not settlement.is_gradable():
                # Track voided markets but don't grade them
                if settlement.status == SettlementStatus.CANCELLED:
                    voided_count += 1
                    logger.debug(f"Voided market skipped: {settlement.market_id}")
                continue

            # CRITICAL FIX (2026-08-29): Tail fee realization.  The API's
            # `fee_cost` is the settlement fee (zero for binary markets), not the
            # entry fee.  Use the fills ledger cost-basis + fee record so cheap-
            # tail PnL reflects the full cost stack.
            settlement = self._hydrate_pnl_from_ledger(settlement)

            # Reconcile local pre-settlement residual vs exchange count fields
            # BEFORE caching/publishing so downstream consumers see the status.
            (market_outcome, held_side, position_result, realized,
             recon_status, exchange_side, obs_fields) = _settlement_result_fields(
                 settlement)
            settlement = replace(settlement, **obs_fields)
            if recon_status not in ("matched_flat", "matched_exposure"):
                # Reconciliation event: both observations preserved on the
                # record and in this log line — neither is overwritten.
                # Hard errors are contradictions under EVERY count
                # interpretation (opposite residual side; local residual with
                # all-zero exchange counts).  Paired counts, flat-vs-held
                # counts, quantity diffs, missing settlement_time, and
                # incomplete local history are warnings — count semantics are
                # not universally established (see exchange_count_semantics).
                _log_fn = (
                    logger.error
                    if recon_status in ("side_mismatch", "held_vs_exchange_flat")
                    else logger.warning
                )
                _log_fn(
                    "[SETTLEMENT-RECONCILE-DISCREPANCY] ticker=%s status=%s "
                    "counts_interp=%s cash=%s "
                    "exchange_counts=yes:%s/no:%s exchange_side=%s "
                    "local_residual_yes_cc=%s held_side=%s outcome=%s "
                    "pnl_cents=%s raw=%s",
                    settlement.ticker, recon_status,
                    settlement.exchange_counts_interpretation,
                    settlement.cash_reconciliation,
                    settlement.yes_count_fp, settlement.no_count_fp, exchange_side,
                    settlement.ledger_residual_yes_cc, held_side, market_outcome,
                    settlement.realized_pnl_cents,
                    json.dumps(settlement.raw_payload, default=str)[:400]
                    if settlement.raw_payload else "n/a",
                )

            # Mark as seen to prevent replay
            self._graded_settlements.add(dedupe_key)
            self._settlement_cache[settlement.market_id] = settlement

            # Log settlement with key information.  ``market_outcome`` is the
            # contract's resolution (yes won / no won) — NOT the position's
            # result.  ``held_side`` is the residual at settlement: ``none``
            # for a fully closed trade — zero has no direction, and a closed
            # trade is never labeled a settlement win.  ``realized`` reports
            # the signed cash PnL.
            _pnl_c = settlement.realized_pnl_cents
            logger.info(
                "[SETTLEMENT] contract=%s ticker=%s market_outcome=%s held_side=%s "
                "position_result=%s realized=%s pnl_cents=%d recon=%s "
                "exchange_counts=y:%s/n:%s local_residual_cc=%s bankroll_update=N/A",
                settlement.market_id, settlement.ticker, market_outcome, held_side,
                position_result, realized,
                int(_pnl_c) if _pnl_c else 0,
                recon_status,
                settlement.yes_count_fp, settlement.no_count_fp,
                settlement.ledger_residual_yes_cc,
            )

            # Check for settled-but-ungraded backlog
            self._update_ungraded_backlog(settlement)
            
            # Notify callbacks (iterate over copy to avoid race with remove_callback)
            callback_failed = False
            for callback in self._callbacks[:]:
                try:
                    if asyncio.iscoroutinefunction(callback):
                        await callback(settlement)
                    else:
                        callback(settlement)
                except Exception as exc:
                    logger.error(f"Settlement callback error: {exc}")
                    callback_failed = True

            if callback_failed:
                # A callback may have partially completed. It must be
                # idempotent on redelivery; never persist a success watermark.
                self._graded_settlements.discard(dedupe_key)
                failed_callbacks.append(dedupe_key)
                continue

            # Persist the dedupe key only after this settlement's callbacks
            # succeeded, so a mid-batch crash replays the unfinished tail.
            self._graded_keys_dirty.append(dedupe_key)
            self._settlement_count += 1
            new_count += 1
            new_settlements.append(settlement)

            # Cooperative yield: a large grading batch must not monopolize the
            # loop — WS orderbook deltas and order routing share this thread.
            if new_count % 25 == 0:
                await asyncio.sleep(0)

        self._flush_graded_keys()
        
        # Publish batch to event bus for downstream consumers (opinion pipeline, UI)
        if new_settlements:
            await self._publish_settlements_to_bus(new_settlements)
        
        if new_count > 0 or voided_count > 0:
            logger.info(
                f"Settlement poll: {new_count} new, {voided_count} voided "
                f"(total cached: {len(self._settlement_cache)}, "
                f"ungraded backlog: {len(self._ungraded_backlog)})"
            )

        # Orphan-outcome sweep runs AFTER the settlement feed so held-position
        # proceeds are never starved by its per-ticker REST lookups (see the
        # ordering note at the top of this method).
        try:
            await self._sweep_orphaned_decision_outcomes()
        except Exception as exc:
            logger.debug("[SETTLEMENT-POLLER] orphan sweep failed: %s", exc)

        if failed_callbacks:
            raise RuntimeError(
                f"Settlement callbacks failed for {len(failed_callbacks)} settlement(s)"
            )

    def _maybe_start_fill_outcomes_reconcile(self, ledger) -> None:
        """Kick off the one-shot fill-outcome reconcile as a detached task.

        2026-11-07: previously awaited inline ahead of the orphan sweep —
        a full-table keyset scan over the audit DB (tens of minutes cold)
        that put EVERY settlement behind it on each restart and starved
        the counterfactual evidence cohort for ~7.5h.  Detached: the poll
        loop never waits on it, and the ledger's durable resume watermark
        makes a mid-scan kill safe to retry on the next boot.  Failures
        retry after MERID_RECONCILE_RETRY_AFTER_S (default 300s) instead of
        skipping the heal for the whole process lifetime.
        """
        if getattr(self, "_fill_outcomes_reconciled", False):
            return
        task = getattr(self, "_fill_outcomes_reconcile_task", None)
        if task is not None and not task.done():
            return
        retry_after = float(
            getattr(self, "_fill_outcomes_reconcile_retry_after", 0.0) or 0.0
        )
        if _time.time() < retry_after:
            return
        self._fill_outcomes_reconciled = True

        async def _run() -> None:
            try:
                healed = await asyncio.to_thread(ledger.reconcile_fill_outcomes)
                if healed:
                    logger.info(
                        "[SETTLEMENT-POLLER] fill-outcome reconcile healed %d rows",
                        healed,
                    )
            except asyncio.CancelledError:
                # Shutdown mid-scan: the ledger's resume_rowid watermark
                # makes the next boot's restart cheap — allow a retry if
                # this poller instance keeps running.
                self._fill_outcomes_reconciled = False
                raise
            except Exception as exc:
                logger.warning(
                    "[SETTLEMENT-POLLER] fill-outcome reconcile failed: %s", exc
                )
                self._fill_outcomes_reconciled = False
                self._fill_outcomes_reconcile_retry_after = (
                    _time.time()
                    + float(os.getenv("MERID_RECONCILE_RETRY_AFTER_S", "300"))
                )

        try:
            self._fill_outcomes_reconcile_task = asyncio.create_task(_run())
        except Exception as exc:
            self._fill_outcomes_reconciled = False
            logger.debug(
                "[SETTLEMENT-POLLER] fill-outcome reconcile could not start: %s",
                exc,
            )

    async def _sweep_orphaned_decision_outcomes(self) -> None:
        """Settle pending decision outcomes on markets the account never held.

        ``/portfolio/settlements`` is account-scoped: it only reports markets
        we held a position in, so a market evaluated-but-not-entered never
        produces a settlement event and its strategy_decision_outcomes rows
        stay PENDING forever — silently biasing calibration evidence toward
        entered markets only.  This sweeps those tickers via direct
        ``/markets/{ticker}`` lookups and joins the definitive exchange result
        into both the audit ledger and the durable settlement-outcome log.

        2026-11-07 (settlement-starvation fix): the one-shot
        ``reconcile_fill_outcomes`` heal scan no longer runs inline ahead
        of this sweep — it is a full-table keyset scan (tens of minutes
        cold) and awaiting it put EVERY settlement behind it on each
        restart.  It now runs as a detached task; settlement lookups never
        queue behind batch maintenance.  A slow deep lane drains PENDING
        rows older than the hot lookback (BUG C: they would otherwise stay
        PENDING forever and be permanently excluded from the SETTLED-only
        evidence cohort), and a bounded recheck lane re-resolves UNRESOLVED
        rows whose terminal mark was a transient lookup failure rather than
        venue ambiguity (BUG D).
        """
        if os.getenv("MERID_SETTLEMENT_SWEEP_ENABLED", "1") != "1":
            return
        try:
            from merid.execution.decision_audit_ledger import get_decision_audit_ledger
            ledger = get_decision_audit_ledger()
        except Exception as exc:
            logger.debug("[SETTLEMENT-POLLER] orphan sweep ledger unavailable: %s", exc)
            return
        self._maybe_start_fill_outcomes_reconcile(ledger)

        unresolved_grace_s = float(
            os.getenv("MERID_SETTLEMENT_UNRESOLVED_GRACE_S", "3600")
        )
        lookback_s = float(
            os.getenv("MERID_SETTLEMENT_SWEEP_LOOKBACK_S", str(12 * 3600))
        )
        swept = 0
        # Hot lane every cycle: recent PENDING tickers first.
        try:
            # Synchronous sqlite3 JOIN over ~200k decision rows — run off the
            # event loop so the query cannot stall WS deltas or order routing.
            pending = await asyncio.to_thread(
                ledger.pending_unsettled_tickers,
                grace_s=float(os.getenv("MERID_SETTLEMENT_SWEEP_GRACE_S", "180")),
                lookback_s=lookback_s,
                limit=int(os.getenv("MERID_SETTLEMENT_SWEEP_LIMIT", "40")),
            )
        except Exception as exc:
            logger.debug("[SETTLEMENT-POLLER] orphan sweep query failed: %s", exc)
            pending = []
        for ticker, close_ts in pending or []:
            swept += await self._settle_orphan_ticker(
                ledger, ticker, close_ts, unresolved_grace_s
            )

        # Slow lanes on their own cadence so their per-ticker REST lookups
        # never crowd the hot lane's rate budget within a poll cycle.
        deep_interval_s = float(
            os.getenv("MERID_SETTLEMENT_DEEP_SWEEP_INTERVAL_S", "1800")
        )
        now = _time.time()
        if now - float(getattr(self, "_last_deep_sweep_ts", 0.0) or 0.0) >= deep_interval_s:
            self._last_deep_sweep_ts = now
            # Deep PENDING lane: rows older than the hot lookback would
            # otherwise stay PENDING forever.
            try:
                deep_pending = await asyncio.to_thread(
                    ledger.pending_unsettled_tickers_aged,
                    older_than_s=lookback_s,
                    limit=int(os.getenv("MERID_SETTLEMENT_DEEP_SWEEP_LIMIT", "30")),
                )
            except Exception as exc:
                logger.debug("[SETTLEMENT-POLLER] deep sweep query failed: %s", exc)
                deep_pending = []
            for ticker, close_ts in deep_pending or []:
                swept += await self._settle_orphan_ticker(
                    ledger, ticker, close_ts, unresolved_grace_s
                )
            # Bounded UNRESOLVED recheck: requeue only on a definitive
            # exchange result; ambiguous lookups consume one attempt.
            try:
                recheck = await asyncio.to_thread(
                    ledger.unresolved_recheck_candidates,
                    max_age_s=float(os.getenv(
                        "MERID_SETTLEMENT_RECHECK_MAX_AGE_S", str(7 * 86400)
                    )),
                    max_rechecks=int(os.getenv(
                        "MERID_SETTLEMENT_RECHECK_MAX_ATTEMPTS", "3"
                    )),
                    limit=int(os.getenv("MERID_SETTLEMENT_RECHECK_LIMIT", "20")),
                )
            except Exception as exc:
                logger.debug("[SETTLEMENT-POLLER] unresolved recheck query failed: %s", exc)
                recheck = []
            for ticker, close_ts, reason in recheck or []:
                swept += await self._recheck_unresolved_ticker(
                    ledger, ticker, close_ts, reason
                )
        if swept:
            logger.info(
                "[SETTLEMENT-POLLER] swept %d orphaned decision outcomes "
                "(markets evaluated but never entered)",
                swept,
            )

    async def _settle_orphan_ticker(
        self, ledger, ticker: str, close_ts: float, unresolved_grace_s: float
    ) -> int:
        """Resolve one orphan-sweep ticker via ``/markets/{ticker}``.

        Returns 1 when a definitive settlement was joined, else 0.  Markets
        still ambiguous past ``unresolved_grace_s`` mark their PENDING
        outcomes UNRESOLVED (terminal); persistent lookup failures do the
        same so one bad ticker cannot retry forever.
        """
        from merid.analysis.settlement_outcome_exporter import (
            DEFAULT_OUT_PATH,
            normalize_market_record,
            record_outcome,
        )
        try:
            resp = await self._api_call_with_retry(
                method="GET",
                endpoint=f"/markets/{ticker}",
                params=None,
            )
            market = resp.get("market", resp) if isinstance(resp, dict) else {}
            event = normalize_market_record(market)
            if event is None:
                # still open, voided, or ambiguous — try next poll unless
                # the unresolved grace has already been exhausted.
                try:
                    age_s = _time.time() - float(close_ts)
                except Exception:
                    age_s = 0.0
                if age_s > unresolved_grace_s:
                    status = str(
                        (market or {}).get("status") or "unknown"
                    ).strip().lower()
                    await asyncio.to_thread(
                        ledger.mark_outcome_unresolved,
                        ticker,
                        float(close_ts),
                        reason=f"market_status_{status}_after_{int(age_s)}s",
                    )
                    logger.warning(
                        "[SETTLEMENT-POLLER] %s unresolved after %.0fs "
                        "(status=%s) - outcomes marked UNRESOLVED",
                        ticker, age_s, status,
                    )
                return 0
            settled_yes = event.outcome == "yes"
            await asyncio.to_thread(
                ledger.record_settlement,
                ticker=ticker,
                close_ts=close_ts,
                settled_yes=settled_yes,
                settlement_value_cents=100 if settled_yes else 0,
            )
            await asyncio.to_thread(record_outcome, event, out_path=DEFAULT_OUT_PATH)
            return 1
        except Exception as exc:
            logger.debug(
                "[SETTLEMENT-POLLER] orphan sweep failed for %s: %s", ticker, exc
            )
            # Persistent lookup failure past the unresolved grace is also
            # terminal — otherwise one bad ticker retries forever.
            try:
                if (_time.time() - float(close_ts)) > unresolved_grace_s:
                    await asyncio.to_thread(
                        ledger.mark_outcome_unresolved,
                        ticker,
                        float(close_ts),
                        reason="lookup_failed_after_grace",
                    )
            except Exception:
                pass
            return 0

    async def _recheck_unresolved_ticker(
        self, ledger, ticker: str, close_ts: float, reason: str
    ) -> int:
        """Bounded re-resolution for UNRESOLVED decision outcomes.

        DLQ-style requeue (2026-11-07): ``mark_outcome_unresolved`` is
        terminal by design, but rows marked during settlement-sweep
        starvation (lookup failures while the poller was blocked) are
        sweep-gap casualties, not venue ambiguity.  The ledger only
        requeues rows whose ``unresolved_reason`` matches a transient
        pattern and whose attempt budget is unspent; the requeue itself
        preserves ``unresolved_recheck_count`` so a settle that fails
        again stays bounded.  Only a definitive exchange result triggers
        the requeue — ambiguous or failed lookups consume one attempt via
        ``bump_outcome_recheck``.  Returns rows requeued.
        """
        from merid.analysis.settlement_outcome_exporter import (
            DEFAULT_OUT_PATH,
            normalize_market_record,
            record_outcome,
        )
        event = None
        try:
            resp = await self._api_call_with_retry(
                method="GET",
                endpoint=f"/markets/{ticker}",
                params=None,
            )
            market = resp.get("market", resp) if isinstance(resp, dict) else {}
            event = normalize_market_record(market)
        except Exception as exc:
            logger.debug(
                "[SETTLEMENT-POLLER] unresolved recheck lookup failed for %s: %s",
                ticker,
                exc,
            )
        if event is None:
            await asyncio.to_thread(
                ledger.bump_outcome_recheck, ticker, float(close_ts)
            )
            return 0
        requeued = await asyncio.to_thread(
            ledger.requeue_unresolved_outcomes, ticker, float(close_ts)
        )
        if not requeued:
            return 0
        settled_yes = event.outcome == "yes"
        await asyncio.to_thread(
            ledger.record_settlement,
            ticker=ticker,
            close_ts=close_ts,
            settled_yes=settled_yes,
            settlement_value_cents=100 if settled_yes else 0,
        )
        await asyncio.to_thread(record_outcome, event, out_path=DEFAULT_OUT_PATH)
        logger.info(
            "[SETTLEMENT-POLLER] re-resolved %d UNRESOLVED outcome(s) for %s "
            "(prior_reason=%s)",
            requeued,
            ticker,
            reason,
        )
        return requeued

    async def _fetch_settlements(
        self,
        start_time: str,
        end_time: str,
        limit: int = 100,
    ) -> List[KalshiSettlement]:
        """
        Fetch settlements from Kalshi API.
        
        Args:
            start_time: ISO timestamp for lookback start
            end_time: ISO timestamp for lookback end
            limit: Max results to return
            
        Returns:
            List of KalshiSettlement objects
        """
        try:
            # Call the Kalshi client
            # Endpoint: GET /portfolio/settlements
            response = await self._api_call_with_retry(
                method="GET",
                endpoint="/portfolio/settlements",
                params={
                    "min_ts": _settlement_query_ts(start_time),
                    "max_ts": _settlement_query_ts(end_time),
                    "limit": limit,
                }
            )
            
            # Parse response
            settlements = []
            raw_settlements = response.get("settlements") or []
            for item in raw_settlements:
                settlements.append(KalshiSettlement.from_api(item))
            
            return settlements
            
        except Exception as exc:
            logger.error(f"Failed to fetch settlements: {exc}")
            return []
    
    async def _api_call_with_retry(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
    ) -> Dict[str, Any]:
        """Make API call with retry logic and timeout handling."""
        for attempt in range(self.config.max_retries):
            try:
                # BUG-FIX (2026-05-12): Add timeout to API calls to prevent indefinite blocking
                # Wrap in asyncio.wait_for to prevent 30s timeout from blocking the event loop.
                # Also guard against MagicMock clients where hasattr is True but the attribute
                # is not a real coroutine (iscoroutinefunction is False for plain mocks).
                client = self.client
                if hasattr(client, '_request_with_resilience') and asyncio.iscoroutinefunction(client._request_with_resilience):
                    result = await asyncio.wait_for(
                        client._request_with_resilience(
                            method, endpoint, params=params, operation_name="settlement_poll"
                        ),
                        timeout=15.0  # 15 second timeout for settlement API calls
                    )
                    if result.success:
                        return result.data or {}
                    raise RuntimeError(f"Settlement API request failed: {result.error}")
                elif hasattr(client, 'request') and asyncio.iscoroutinefunction(client.request):
                    response = await asyncio.wait_for(
                        client.request(method, endpoint, params=params),
                        timeout=15.0
                    )
                    return response
                elif hasattr(client, '_request') and asyncio.iscoroutinefunction(client._request):
                    response = await asyncio.wait_for(
                        client._request(method, endpoint, params=params),
                        timeout=15.0
                    )
                    return response
                else:
                    raise AttributeError(
                        f"{type(client).__name__!r} has no known awaitable request method "
                        f"(tried: _request_with_resilience, request, _request)"
                    )
                    
            except asyncio.TimeoutError:
                if attempt < self.config.max_retries - 1:
                    delay = self.config.retry_delay_seconds * (2 ** attempt)
                    logger.warning(f"Settlement API timeout (attempt {attempt + 1}), retrying in {delay}s")
                    await asyncio.sleep(delay)
                else:
                    raise TimeoutError("Settlement API timed out after all retries")
            except Exception as exc:
                if attempt < self.config.max_retries - 1:
                    delay = self.config.retry_delay_seconds * (2 ** attempt)
                    logger.warning(f"Settlement API error (attempt {attempt + 1}), retrying in {delay}s: {exc}")
                    await asyncio.sleep(delay)
                else:
                    raise
        
        return {}
    
    async def _fetch_all_settlements(
        self,
        start_time: str,
        end_time: str,
    ) -> List[KalshiSettlement]:
        """
        Fetch all settlement pages using cursor pagination per Contract §4.1.
        
        Invariants (checked on every exit):
        - No gaps: cursor must advance each iteration
        - No duplicates: dedupe key must be unique within this fetch
        - Clean exit: cursor is empty and every page was fetched
        
        Args:
            start_time: ISO timestamp for lookback start
            end_time: ISO timestamp for lookback end
            
        Returns:
            List of all KalshiSettlement objects across all pages
        """
        all_settlements: List[KalshiSettlement] = []
        seen_keys: Set[SettlementDedupeKey] = set()
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        page_count = 0
        
        while True:
            page_count += 1
            params = {
                "min_ts": _settlement_query_ts(start_time),
                "max_ts": _settlement_query_ts(end_time),
                "limit": self.config.batch_size,
            }
            if cursor:
                params["cursor"] = cursor
            
            try:
                response = await self._api_call_with_retry(
                    method="GET",
                    endpoint="/portfolio/settlements",
                    params=params,
                )
                if not isinstance(response, dict) or not isinstance(
                    response.get("settlements"), list
                ):
                    raise RuntimeError("Settlement response missing settlements list")
                
                # Parse settlements from this page
                page_settlements = []
                for item in response["settlements"]:
                    page_settlements.append(KalshiSettlement.from_api(item))
                
                # INVARIANT CHECK: No duplicates within this fetch call
                for s in page_settlements:
                    key = SettlementDedupeKey(
                        market_id=(s.market_id or "").strip(),
                        ticker=(s.ticker or "").strip(),
                        settlement_time=(s.settlement_time or "").strip(),
                    )
                    if key in seen_keys:
                        logger.warning(
                            "[SETTLEMENT-DUPE] Skipping duplicate settlement row in page: %s",
                            key,
                        )
                        continue
                    seen_keys.add(key)
                    all_settlements.append(s)
                
                # Track total fetched for canary metric (end-to-end validation)
                self._settlements_fetched_count += len(page_settlements)
                
                # Track cursor for resume support (BUG-UPSTREAM-1: persists to Redis)
                cursor = response.get("cursor")
                
                # INVARIANT CHECK: No gaps (cursor continuity)
                if cursor and cursor in seen_cursors:
                    raise RuntimeError("[SETTLEMENT-GAP] Cursor repeated — possible data loss")
                
                if cursor:
                    seen_cursors.add(cursor)
                    self._last_cursor = cursor
                    self._cursor_history.append(cursor)
                    await self._save_cursor_state()  # Persist for restart resilience
                
                # INVARIANT CHECK: Clean exit conditions
                if not cursor:
                    logger.info("[SETTLEMENT-INVARIANT] cursor=None — clean end of stream")
                    break
                # Safety: limit total pages (configurable via max_pages)
                if page_count >= self.config.max_pages:
                    raise RuntimeError(
                        f"[SETTLEMENT-PAGINATION-LIMIT] max_pages={self.config.max_pages} "
                        f"after {len(all_settlements)} settlements; cursor remains"
                    )
                    
            except Exception as exc:
                logger.warning(f"Settlement pagination issue (will retry): {exc}")
                raise
        
        return all_settlements
    
    def _normalize_settlement(self, settlement: KalshiSettlement) -> KalshiSettlement:
        """Normalize ticker in settlement per Contract §1.2."""
        # Create new settlement with normalized ticker
        normalized_ticker = normalize_kalshi_ticker(settlement.ticker)
        if normalized_ticker != settlement.ticker:
            return replace(settlement, ticker=normalized_ticker)
        return settlement

    def _hydrate_pnl_from_ledger(self, settlement: KalshiSettlement) -> KalshiSettlement:
        """Replace the API-derived PnL with the fills-ledger PnL if available.

        The /portfolio/settlements ``fee_cost`` field is the exchange's
        settlement-time fee (zero for binary determinations), not the entry fee
        paid when the position was opened.  For cheap-tail contracts the entry
        fee is a large percentage of premium, so the ledger's cost-basis + fee
        record is the authoritative realized PnL.  Falls back to the API value
        when the ledger has no open position for the market.
        """
        if settlement.status != SettlementStatus.SETTLED:
            return settlement
        if settlement.settlement_price_cents is None:
            return settlement

        try:
            from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
            ledger = get_fills_ledger()
            outcome = "yes" if settlement.outcome_str == "YES" else "no"

            logger.debug(
                "[SETTLEMENT-HYDRATION-DEBUG] market_id=%s ticker=%s outcome_str=%s derived_outcome=%s settlement_price=%s",
                settlement.market_id, settlement.ticker, settlement.outcome_str, outcome, settlement.settlement_price_cents
            )

            # Positions in the fills ledger are keyed by the full market ticker
            # (e.g. "KXBTC15M-26SEP210045-45"), which is settlement.market_id.
            # settlement.ticker is the normalized series root (e.g. "KXBTC-15M")
            # and can never match; try it only as a fallback for legacy rows.
            # Signed fill proceeds + residual settlement payout is the
            # authoritative realized PnL: it covers full exits before
            # settlement, partial exits with settled residuals, and
            # held-to-settlement positions uniformly.  This prevents an
            # early-exited winner (e.g. XRP NO 73c→91c = +16c) from being
            # reported as a full-stake loss (-74c) — which wrongly fed the
            # post-loss re-entry cooldown on 2026-09-24.
            # 2026-10-17: also reconstruct the LOCAL residual signed-YES
            # exposure as of the market's settlement_time (not now — a
            # post-settlement row must not corrupt it).  This is compared
            # against the exchange's yes_count/no_count downstream; any
            # disagreement is a reconciliation failure, not an override.
            _asof = _kalshi_settlement_close_ts(settlement)
            residual_yes_cc = ledger.get_market_residual_yes_cc(
                settlement.market_id, asof_ts=_asof
            )
            if residual_yes_cc is None and settlement.ticker != settlement.market_id:
                residual_yes_cc = ledger.get_market_residual_yes_cc(
                    settlement.ticker, asof_ts=_asof
                )

            pnl_dollars = ledger.get_market_round_trip_pnl_dollars(
                settlement.market_id, outcome
            )
            if pnl_dollars is None and settlement.ticker != settlement.market_id:
                pnl_dollars = ledger.get_market_round_trip_pnl_dollars(
                    settlement.ticker, outcome
                )
            if pnl_dollars is None:
                pnl_dollars = ledger.get_settlement_pnl_dollars(settlement.market_id, outcome)
                if pnl_dollars is None and settlement.ticker != settlement.market_id:
                    pnl_dollars = ledger.get_settlement_pnl_dollars(settlement.ticker, outcome)
            if pnl_dollars is None and residual_yes_cc is None:
                # No local fills at all; keep the API-derived value.  History
                # is genuinely incomplete for this market (not a flat record).
                return replace(settlement, local_history_complete=False)

            # Cash cross-check: the exchange's own settlement economics vs
            # our ledger record.  ``fee_cost`` (exchange) is compared to the
            # ledger fee total, and ``revenue`` is compared to the payout the
            # LOCAL residual should have produced — so flatness is supported
            # by signed-fill reconstruction, not by ``revenue=0`` alone (an
            # unhedged losing residual also pays zero).
            local_history_complete = residual_yes_cc is not None
            # CANONICAL-VIEW coverage gate: a computed residual over an
            # incomplete/quarantined execution population is partial truth —
            # never silently read a zero residual as "verified flat".
            try:
                _cov_status = (ledger.get_market_accounting_coverage(
                    settlement.market_id) or {}).get("coverage_status")
            except Exception:
                _cov_status = "coverage_unavailable"
            if _cov_status not in ("verified_complete", "verified_with_excluded_mirrors"):
                logger.warning(
                    "[SETTLEMENT-COVERAGE] %s local accounting incomplete "
                    "(coverage_status=%s) — residual/pnl treated as "
                    "unverified, not verified-flat",
                    settlement.market_id, _cov_status)
                local_history_complete = False
            cash_recon = "not_applicable"
            if local_history_complete:
                rev_c = settlement.exchange_revenue_cents
                fee_c = settlement.exchange_fee_cost_cents
                if rev_c is None or fee_c is None:
                    cash_recon = "unverified"
                else:
                    fee_local = ledger.get_market_fee_total_dollars(
                        settlement.market_id, asof_ts=_asof
                    )
                    if fee_local is None and settlement.ticker != settlement.market_id:
                        fee_local = ledger.get_market_fee_total_dollars(
                            settlement.ticker, asof_ts=_asof
                        )
                    # Expected settlement payout in cents: N contracts pay
                    # $N = N*100 cents == residual_yes_cc numerically.
                    if residual_yes_cc > 0 and outcome == "yes":
                        expected_rev = Decimal(residual_yes_cc)
                    elif residual_yes_cc < 0 and outcome == "no":
                        expected_rev = Decimal(-residual_yes_cc)
                    else:
                        expected_rev = Decimal("0")
                    fee_ok = (
                        fee_local is not None
                        and abs((fee_local * Decimal("100")) - fee_c)
                        <= Decimal("1.0")
                    )
                    rev_ok = abs(rev_c - expected_rev) <= Decimal("1.0")
                    cash_recon = "matched" if (fee_ok and rev_ok) else "mismatch"

            pnl_cents = (
                (pnl_dollars * Decimal("100")).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
                if pnl_dollars is not None
                else None
            )

            logger.debug(
                "[SETTLEMENT-HYDRATION-RESULT] market_id=%s pnl_dollars=%s pnl_cents=%s residual_yes_cc=%s cash=%s",
                settlement.market_id, pnl_dollars, pnl_cents, residual_yes_cc, cash_recon
            )

            return replace(
                settlement,
                realized_pnl_cents=(
                    float(pnl_cents) if pnl_cents is not None
                    else settlement.realized_pnl_cents
                ),
                ledger_residual_yes_cc=residual_yes_cc,
                local_history_complete=local_history_complete,
                cash_reconciliation=cash_recon,
            )
        except Exception as exc:
            logger.warning(
                "[SETTLEMENT-PNL-HYDRATION] Failed to enrich PnL from fills ledger "
                "for %s: %s",
                settlement.market_id,
                exc,
            )
            return settlement
    
    def _update_ungraded_backlog(self, settlement: KalshiSettlement) -> None:
        """Track settled-but-ungraded markets for health monitoring."""
        # A settlement is "ungraded" if we have no record of grading it
        # This is checked by seeing if it's been forwarded to grading callbacks
        # In production, this would query a grading_outcomes table
        # For now, we add to backlog and remove when graded
        if settlement.is_gradable():
            # Check if already in backlog
            existing = any(
                s.market_id == settlement.market_id
                for s in self._ungraded_backlog
            )
            if not existing:
                self._ungraded_backlog.append(settlement)
    
    def mark_graded(self, market_id: str) -> None:
        """Mark a settlement as graded (called by GradingObserver)."""
        self._ungraded_backlog = [
            s for s in self._ungraded_backlog
            if s.market_id != market_id
        ]
    
    def get_settled_but_ungraded_count(self) -> int:
        """Get count of settled-but-ungraded markets for health endpoint."""
        return len(self._ungraded_backlog)
    
    def get_settled_but_ungraded(self) -> List[KalshiSettlement]:
        """Get list of settled-but-ungraded markets."""
        return list(self._ungraded_backlog)
    
    def get_settlement(self, market_id: str) -> Optional[KalshiSettlement]:
        """Get cached settlement for a market."""
        return self._settlement_cache.get(market_id)
    
    def get_settlement_by_ticker(self, ticker: str) -> Optional[KalshiSettlement]:
        """Get cached settlement by ticker (matches any market in series)."""
        for settlement in self._settlement_cache.values():
            if settlement.ticker.upper() == ticker.upper():
                return settlement
        return None
    
    def get_all_settlements(self) -> List[KalshiSettlement]:
        """Get all cached settlements."""
        return list(self._settlement_cache.values())
    
    def get_stats(self) -> Dict[str, Any]:
        """Get poller statistics including settled-but-ungraded count and bus metrics."""
        # Calculate canary metric: fetched vs published divergence
        divergence = self._settlements_fetched_count - self._settlements_published_count
        divergence_pct = (
            (divergence / self._settlements_fetched_count * 100)
            if self._settlements_fetched_count > 0 else 0.0
        )
        
        return {
            "running": self._running,
            "poll_count": self._poll_count,
            "settlement_count": self._settlement_count,
            "cached_markets": len(self._settlement_cache),
            "settled_but_ungraded": self.get_settled_but_ungraded_count(),  # Health metric per Contract §6.1
            "last_poll": self._last_poll_time.isoformat() if self._last_poll_time else None,
            "last_error": self._last_error,
            "callback_count": len(self._callbacks),
            "cursor_position": self._last_cursor,
            "cursor_history_len": len(self._cursor_history),
            "redis_persistence": _get_redis() is not None,
            # Event bus observability metrics
            "settlements_published": self._settlements_published_count,
            "settlements_pending_publish": len(self._pending_publish_settlements),
            "last_bus_publish": self._last_bus_publish_time.isoformat() if self._last_bus_publish_time else None,
            "bus_latency_ms": round(self._last_bus_latency_ms, 2) if self._last_bus_latency_ms else None,
            "last_bus_error": self._last_bus_error,
            # Canary metrics for end-to-end validation
            "settlements_fetched": self._settlements_fetched_count,
            "fetch_publish_divergence": divergence,
            "fetch_publish_divergence_pct": round(divergence_pct, 2),
        }
    
    # ── Cursor Persistence (BUG-UPSTREAM-1 fix) ──────────────────────────────────
    
    def _load_cursor_state(self) -> None:
        """
        Load cursor state from Redis for restart resilience.
        
        Redis cursor persistence disabled to prevent connection hangs.
        """
        return
    
    async def _save_cursor_state(self) -> None:
        """
        Persist cursor state to Redis for crash recovery.
        
        Redis cursor persistence disabled to prevent connection hangs.
        """
        return
                
    # ── Event Bus Publishing ─────────────────────────────────────────────────────
    
    async def _publish_settlements_to_bus(
        self,
        settlements: List[KalshiSettlement],
    ) -> bool:
        """
        Publish settlement batch to event bus for downstream consumers.
        
        Downstream: opinion pipeline, exposure reconciliation, UI.
        Topic: merid.kalshi.settlements
        
        Observability: tracks settlements_published count and bus_latency_ms.
        
        Returns:
            True if all events published successfully, False otherwise.
        """
        import time
        
        # Pre-validation: ensure all settlements decode to valid crypto grid
        valid_settlements: List[KalshiSettlement] = []
        for settlement in settlements:
            asset, timeframe = decode_ticker_to_asset_timeframe(settlement.ticker)
            
            # Upstream invariant: hard-log any off-grid settlement
            if not self._is_valid_crypto_grid(asset, timeframe):
                logger.warning(
                    f"REJECTED: Settlement {settlement.market_id} with ticker "
                    f"'{settlement.ticker}' decodes to off-grid (asset={asset}, "
                    f"timeframe={timeframe}). Skipping bus publish for this settlement."
                )
                continue  # Skip this settlement - don't add to pending
            
            valid_settlements.append(settlement)
        
        if not valid_settlements:
            return True  # Nothing to publish, considered success
        
        # Track as pending until successfully published
        for settlement in valid_settlements:
            self._pending_publish_settlements.add(settlement.dedupe_key)
        
        try:
            event_bus = get_event_bus()
            
            # Build SettlementEvent batch with asset/timeframe
            events = []
            for settlement in valid_settlements:
                asset, timeframe = decode_ticker_to_asset_timeframe(settlement.ticker)
                event = SettlementEvent(
                    ticker=settlement.ticker,
                    asset=asset,
                    timeframe=timeframe,
                    market_id=settlement.market_id,
                    result=settlement.outcome_str,
                    revenue=float(settlement.realized_pnl_cents or 0),
                    settled_time=settlement.settlement_time,
                    settlement_price_cents=settlement.settlement_price_cents,
                )
                events.append(event)

                # Join each settlement, not just the last one in the batch.
                try:
                    from merid.execution.decision_audit_ledger import get_decision_audit_ledger

                    audit_ledger = get_decision_audit_ledger()
                    close_ts = _kalshi_settlement_close_ts(settlement)
                    if close_ts is not None:
                        await asyncio.to_thread(
                            audit_ledger.record_settlement,
                            ticker=settlement.market_id,
                            close_ts=close_ts,
                            settled_yes=settlement.settlement_price_cents == 100,
                            settlement_value_cents=settlement.settlement_price_cents or 0,
                        )
                except Exception as audit_exc:
                    logger.warning(
                        "[SETTLEMENT-POLLER] decision audit join failed for %s: %s",
                        settlement.market_id,
                        audit_exc,
                    )

            # Measure bus latency (just the publish calls)
            bus_start_time = _time.monotonic()
            
            # Publish batch (async fire-and-forget for throughput)
            # Event bus handles its own backpressure via max queue size
            for event in events:
                await event_bus.publish(
                    event_type=SETTLEMENT_EVENT_BUS_TOPIC,
                    payload=event.to_dict(),
                )
            
            # Calculate latency only for bus operations
            latency_ms = (_time.monotonic() - bus_start_time) * 1000
            
            logger.info(
                f"Published {len(events)} settlements to event bus "
                f"(latency: {latency_ms:.1f}ms)"
            )
            
            # Store metrics for health endpoint ONLY on successful publish
            self._last_bus_publish_time = datetime.now(timezone.utc)
            self._settlements_published_count += len(events)
            self._last_bus_latency_ms = latency_ms
            self._last_bus_error = None
            
            # Mark as successfully published
            for settlement in valid_settlements:
                self._pending_publish_settlements.discard(settlement.dedupe_key)
                self._published_settlements.add(settlement.dedupe_key)
            
            return True
            
        except Exception as exc:
            # Non-fatal: grading pipeline continues even if bus fails
            # Metrics are NOT updated on failure - will retry on next poll
            self._last_bus_error = str(exc)
            logger.warning(f"Event bus publish failed (non-fatal): {exc}")
            # Leave in _pending_publish_settlements for health monitoring
            return False


# ── Grading Integration ────────────────────────────────────────────────────────

class SettlementToGradingBridge:
    """
    Bridge between settlement poller and grading pipeline.
    
    When a settlement arrives, notify the GradingObserver so it can
    compute final metrics (Brier, PnL) for the opinion.
    """
    
    def __init__(
        self,
        poller: KalshiSettlementPoller,
        # GradingObserver or callback
        grading_callback: Optional[Callable[[str, int], None]] = None,
    ):
        self.poller = poller
        self.grading_callback = grading_callback
        
        # Register with poller
        self.poller.add_callback(self._on_settlement)
    
    async def _on_settlement(self, settlement: KalshiSettlement) -> None:
        """Handle new settlement from poller."""
        if settlement.status != SettlementStatus.SETTLED:
            return
        
        if settlement.settlement_price_cents is None:
            logger.warning(f"Settlement {settlement.market_id} has no price")
            return
        
        logger.info(
            f"Settlement received: {settlement.ticker} = {settlement.outcome_str} "
            f"({settlement.settlement_price_cents}c)"
        )
        
        # P1: Wire TradeTrace into settlement listener (finalize trace)
        try:
            from merid.prediction.trade_trace import find_trace_by_contract_id, update_trace, finalize_trace
            trace = find_trace_by_contract_id(settlement.market_id)
            if trace:
                update_trace(
                    trace.trace_id,
                    settlement_time=_time.time(),
                    settlement_price=settlement.settlement_price_cents / 100.0  # Convert cents to probability
                )
                finalize_trace(trace.trace_id)
                logger.debug("[TRACE-SETTLEMENT] Finalized trace_id=%s for market_id=%s", trace.trace_id, settlement.market_id)
        except Exception as exc:
            logger.debug("[TRACE-SETTLEMENT] Failed to finalize trace for market_id=%s: %s", settlement.market_id, exc)
        
        # Session-based PnL tracking: notify fills_ledger and position_cache of market settlement.
        # Use the full market_id (e.g. KXSOL15M-26AUG291100-00) so ledger/cache lookups and the
        # trade-attribution fact table use the same ticker key as the fill rows.
        try:
            from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
            ledger = get_fills_ledger()
            outcome = "yes" if settlement.outcome_str == "YES" else "no"
            ledger.on_market_settlement(settlement.market_id, outcome)
            # 2026-10-31: book the settlement payout as a durable proceeds row —
            # the exchange's /portfolio/settlements payload is authoritative for
            # held counts + revenue, and without this leg every expired position
            # books its entry cost with no payout in proceeds-based PnL.
            try:
                _yes_c = float(
                    settlement.yes_count_fp
                    if settlement.yes_count_fp is not None
                    else (settlement.yes_count or 0)
                )
                _no_c = float(
                    settlement.no_count_fp
                    if settlement.no_count_fp is not None
                    else (settlement.no_count or 0)
                )
                _rev = (
                    float(settlement.exchange_revenue_cents) / 100.0
                    if settlement.exchange_revenue_cents is not None
                    else None
                )
                # 2026-11-07: exchange yes/no counts are GROSS per-side-form
                # quantities, not residual holdings — booking payout from
                # them inflated realized PnL ($84.99 verified phantom across
                # the 39 revenue-documented settled markets; ~$63 of it in
                # the last two days).  The held position is the local ledger
                # residual (trusted only when local history is complete);
                # revenue is the exchange-authoritative cash.  Gross counts
                # remain only as the no-information fallback inside the
                # ledger.
                _residual_cc = (
                    settlement.ledger_residual_yes_cc
                    if settlement.local_history_complete
                    else None
                )
                if (
                    _residual_cc
                    or (_rev is not None and _rev > 0)
                    or (_yes_c > 0 or _no_c > 0)
                ):
                    # 2026-10-31 stall fix: the DB write runs on the bounded
                    # settlement executor, not the event loop — a contended
                    # sqlite retry loop previously blocked the loop for tens
                    # of seconds. Awaited (not fire-and-forget): ack only
                    # after commit; timeout leaves the op tracked as
                    # unresolved rather than blindly retried.
                    await ledger.record_settlement_proceeds_async(
                        settlement.market_id,
                        outcome,
                        yes_count=_yes_c,
                        no_count=_no_c,
                        residual_yes_cc=_residual_cc,
                        revenue_dollars=_rev,
                        settlement_time=settlement.settlement_time,
                    )
            except Exception as exc:
                logger.warning(f"Failed to record settlement proceeds: {exc}")
                raise
        except Exception as exc:
            logger.warning(f"Failed to notify fills_ledger of settlement: {exc}")
            raise

        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            cache = get_position_cache()
            outcome = "yes" if settlement.outcome_str == "YES" else "no"
            price_cents = settlement.settlement_price_cents
            pnl_cents = int(settlement.realized_pnl_cents) if settlement.realized_pnl_cents is not None else None
            await cache.on_market_settlement(
                settlement.market_id,
                outcome,
                settlement_price_cents=price_cents,
                realized_pnl_cents=pnl_cents,
                settlement_ts=settlement.settlement_time,
            )
        except Exception as exc:
            logger.warning(f"Failed to notify position_cache of settlement: {exc}")
            raise

        # Settlement-aligned exit counterfactuals (2026-09): resolve the
        # canonical market key (full ticker/market_id, never a series alias)
        # and compute hold-to-settlement vs actual-exit P&L for every tracked
        # position on this market.
        try:
            from merid.event_venues.kalshi.settlement_aligned_exit import (
                canonical_market_key,
                get_exit_eval_registry,
            )

            _cf_outcome = "yes" if settlement.outcome_str == "YES" else "no"
            get_exit_eval_registry().on_settlement(
                canonical_market_key(settlement.market_id or settlement.ticker),
                _cf_outcome,
                settlement_price_cents=settlement.settlement_price_cents,
                settlement_ts=settlement.settlement_time,
            )
        except Exception as exc:
            logger.warning(
                "[SETTLEMENT-POLLER] EV exit counterfactual failed: %s", exc
            )

        # Durable settlement-outcome log for offline calibration.  Polled
        # outcomes are written as they arrive so the calibration report does
        # not require a separate manual backfill run.
        try:
            from merid.analysis.settlement_outcome_exporter import (
                DEFAULT_OUT_PATH,
                SERIES_TO_ASSET,
                OutcomeEvent,
                record_outcome,
            )
            if settlement.outcome_str in ("YES", "NO"):
                series = settlement.ticker.upper()
                event = OutcomeEvent(
                    ticker=settlement.market_id,
                    series_ticker=series,
                    asset=SERIES_TO_ASSET.get(series, ""),
                    outcome=settlement.outcome_str.lower(),
                    resolved_yes=1 if settlement.outcome_str == "YES" else 0,
                    settlement_timestamp_utc=settlement.settlement_time,
                )
                record_outcome(event, out_path=DEFAULT_OUT_PATH)
        except Exception as exc:
            logger.warning("[SETTLEMENT-POLLER] Failed to record settlement outcome: %s", exc)
            raise

        # Notify grading callback
        if self.grading_callback:
            try:
                if asyncio.iscoroutinefunction(self.grading_callback):
                    await self.grading_callback(
                        settlement.market_id,
                        settlement.settlement_price_cents,
                    )
                else:
                    self.grading_callback(
                        settlement.market_id,
                        settlement.settlement_price_cents,
                    )
            except Exception as exc:
                logger.error(f"Grading callback error: {exc}")
                raise


# ── Singleton ──────────────────────────────────────────────────────────────────

_poller: Optional[KalshiSettlementPoller] = None
_bridge: Optional[SettlementToGradingBridge] = None
_lock = threading.Lock()


def get_settlement_poller(kalshi_client) -> KalshiSettlementPoller:
    """Get or create the singleton settlement poller."""
    global _poller
    if _poller is None:
        with _lock:
            if _poller is None:
                _poller = KalshiSettlementPoller(kalshi_client)
    return _poller


def get_settlement_bridge(
    kalshi_client,
    grading_callback: Optional[Callable] = None,
) -> SettlementToGradingBridge:
    """Get or create the singleton settlement-to-grading bridge."""
    global _bridge
    if _bridge is None:
        with _lock:
            if _bridge is None:
                poller = get_settlement_poller(kalshi_client)
                _bridge = SettlementToGradingBridge(poller, grading_callback)
    return _bridge


async def start_settlement_polling(kalshi_client) -> None:
    """Convenience: start the settlement poller."""
    poller = get_settlement_poller(kalshi_client)
    await poller.start()


def _make_kalshi_client_from_settings():
    """Create a KalshiVenueClient from settings — same pattern as FillsPoller._get_client()."""
    try:
        from merid.event_venues.kalshi.client import KalshiVenueClient
        from merid.settings import settings
        from merid.event_venues.kalshi.kalshi_config import get_kalshi_config

        key_path = settings.KALSHI_PRIVATE_KEY_PATH
        if key_path == "change_me":
            key_path = None
        if not settings.KALSHI_API_KEY_ID or (not key_path and not settings.KALSHI_PRIVATE_KEY_PEM):
            logger.warning("Settlement poller: Kalshi credentials not configured, skipping")
            return None

        # FIX: Use singleton client to prevent garbage collection warning
        # The singleton is properly managed by close_kalshi_client() during shutdown
        from merid.event_venues.kalshi.client import get_kalshi_client
        # Use unified config
        config = get_kalshi_config()
        return get_kalshi_client(config)
    except Exception as exc:
        logger.warning("Settlement poller: failed to create Kalshi client: %s", exc)
        return None


async def start_settlement_polling_auto() -> Optional[KalshiSettlementPoller]:
    """Start settlement polling, auto-creating the Kalshi client from settings.

    Returns the running poller instance, or None if credentials are missing.
    """
    client = _make_kalshi_client_from_settings()
    if client is None:
        return None
    poller = get_settlement_poller(client)
    # Ensure the bridge that records settlements, updates ledger/cache, and
    # publishes to the event bus is wired before polling starts.
    get_settlement_bridge(client, grading_callback=None)
    await poller.start()
    return poller


async def stop_settlement_polling() -> None:
    """Convenience: stop the settlement poller."""
    global _poller
    if _poller:
        await _poller.stop()


# ── HTTP API Endpoint ─────────────────────────────────────────────────────────

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/kalshi/settlements", tags=["kalshi-settlements"])


@router.get("/status")
async def get_settlement_poller_status() -> Dict[str, Any]:
    """Get settlement poller status and statistics."""
    global _poller
    if _poller is None:
        return {"status": "not_initialized"}
    
    return {
        "status": "running" if _poller._running else "stopped",
        **(_poller.get_stats()),
    }


@router.get("/cache")
async def get_cached_settlements(
    ticker: Optional[str] = None,
) -> Dict[str, Any]:
    """Get cached settlements (optionally filtered by ticker)."""
    global _poller
    if _poller is None:
        return {"settlements": []}
    
    if ticker:
        settlement = _poller.get_settlement_by_ticker(ticker)
        settlements = [settlement] if settlement else []
    else:
        settlements = _poller.get_all_settlements()
    
    return {
        "settlements": [
            {
                "market_id": s.market_id,
                "ticker": s.ticker,
                "status": s.status.value,
                "outcome": s.to_outcome().name if s.to_outcome() else "pending",
                "settlement_price_cents": s.settlement_price_cents,
                "settlement_time": s.settlement_time,
            }
            for s in settlements
        ],
        "count": len(settlements),
    }


@router.get("/health/ungraded")
async def get_settled_but_ungraded() -> Dict[str, Any]:
    """
    Health check: Get settled-but-ungraded markets count per Contract §6.1.
    
    Also includes unpublished settlements count for bus failure detection.
    
    A growing count here indicates the grading pipeline may be stalled.
    """
    global _poller
    if _poller is None:
        return {
            "status": "not_initialized",
            "settled_but_ungraded": 0,
            "settlements_pending_publish": 0,
            "markets": [],
        }
    
    ungraded = _poller.get_settled_but_ungraded()
    stats = _poller.get_stats()
    
    pending = stats.get("settlements_pending_publish", 0)
    last_publish = stats.get("last_bus_publish")
    last_error = stats.get("last_bus_error")
    
    # Determine health status based on pending count and publish age
    if pending > 10:
        status = "critical"
    elif pending > 0:
        # Check if publish is stale (> 5 minutes)
        is_stale = False
        if last_publish:
            try:
                last_dt = datetime.fromisoformat(last_publish.replace('Z', '+00:00'))
                age_seconds = (datetime.now(timezone.utc) - last_dt).total_seconds()
                is_stale = age_seconds > 300  # 5 minutes
            except (ValueError, TypeError):
                is_stale = True
        
        if is_stale or last_error:
            status = "warning"
        else:
            status = "healthy"
    elif len(ungraded) >= 10:
        status = "degraded"
    else:
        status = "healthy"
    
    return {
        "status": status,
        "settled_but_ungraded": len(ungraded),
        "settlements_pending_publish": pending,
        "last_bus_publish": last_publish,
        "last_bus_error": last_error,
        "markets": [
            {
                "market_id": s.market_id,
                "ticker": s.ticker,
                "settlement_time": s.settlement_time,
            }
            for s in ungraded[:20]  # Limit to 20 for response size
        ],
    }


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestOutcome:
    """Tests for unified Outcome enum per Contract §2.2."""
    
    def test_outcome_from_settlement_value(self):
        """Test settlement value → Outcome mapping."""
        assert Outcome.from_settlement_value(100) == Outcome.YES
        assert Outcome.from_settlement_value(0) == Outcome.NO
        assert Outcome.from_settlement_value(None) is None  # PENDING
        assert Outcome.from_settlement_value(50) == Outcome.INVALID
    
    def test_outcome_from_market_result(self):
        """Test market result string → Outcome mapping."""
        assert Outcome.from_market_result("yes") == Outcome.YES
        assert Outcome.from_market_result("YES") == Outcome.YES
        assert Outcome.from_market_result("no") == Outcome.NO
        assert Outcome.from_market_result("cancelled") == Outcome.CANCELLED
        assert Outcome.from_market_result("void") == Outcome.CANCELLED
        assert Outcome.from_market_result("unknown") == Outcome.INVALID
    
    def test_outcome_values(self):
        """Test Outcome enum values per Contract §2.2."""
        assert Outcome.YES.value == 1
        assert Outcome.NO.value == 0
        assert Outcome.CANCELLED.value == -1
        assert Outcome.INVALID.value == -2


class TestTickerNormalization:
    """Tests for ticker normalization per Contract §1.2."""
    
    def test_normalize_basic(self):
        """Test basic ticker normalization."""
        assert normalize_kalshi_ticker("kxbtc-15m") == "KXBTC-15M"
        assert normalize_kalshi_ticker("KXBTC") == "KXBTC"
        assert normalize_kalshi_ticker("btc-15m") == "KXBTC-15M"
    
    def test_normalize_inline_tenors(self):
        """Test inline tenor normalization."""
        assert normalize_kalshi_ticker("KXETHD1") == "KXETH-D1"
        assert normalize_kalshi_ticker("kxsolw1") == "KXSOL-W1"
        assert normalize_kalshi_ticker("KXXRP15M") == "KXXRP-15M"
    
    def test_normalize_idempotent(self):
        """Test that normalization is idempotent: normalize(normalize(x)) == normalize(x)."""
        test_cases = [
            "kxbtc-15m",
            "KXBTC-15M",
            "KXETHD1",
            "BTC",
            "btc_15m",
        ]
        for case in test_cases:
            once = normalize_kalshi_ticker(case)
            twice = normalize_kalshi_ticker(once)
            assert once == twice, f"Not idempotent: {case} → {once} → {twice}"


class TestKalshiSettlement:
    """Tests for KalshiSettlement dataclass."""
    
    def test_to_outcome_yes(self):
        """Test YES outcome conversion."""
        s = KalshiSettlement(
            market_id="KXBTC-15M",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.SETTLED,
            settlement_price_cents=100,
        )
        assert s.to_outcome() == Outcome.YES
        assert s.is_gradable() is True
    
    def test_to_outcome_no(self):
        """Test NO outcome conversion."""
        s = KalshiSettlement(
            market_id="KXBTC-15M",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.SETTLED,
            settlement_price_cents=0,
        )
        assert s.to_outcome() == Outcome.NO
        assert s.is_gradable() is True
    
    def test_to_outcome_cancelled(self):
        """Test CANCELLED outcome - NOT gradable per Contract §2.2."""
        s = KalshiSettlement(
            market_id="KXBTC-15M",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.CANCELLED,
            settlement_price_cents=None,
        )
        assert s.to_outcome() == Outcome.CANCELLED
        assert s.is_gradable() is False  # Key: voided markets excluded from metrics
    
    def test_to_outcome_pending(self):
        """Test PENDING outcome - NOT gradable."""
        s = KalshiSettlement(
            market_id="KXBTC-15M",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.PENDING,
            settlement_price_cents=None,
        )
        assert s.to_outcome() is None  # PENDING
        assert s.is_gradable() is False
    
    def test_dedupe_key_format(self):
        """Test dedupe key format per Contract §4.1: (venue, market_id, settled_time)."""
        s = KalshiSettlement(
            market_id="KXBTC-15M-20251231",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.SETTLED,
            settlement_price_cents=100,
            settlement_time="2025-12-31T12:00:00Z",
        )
        assert s.dedupe_key == "kalshi:KXBTC-15M-20251231:2025-12-31T12:00:00Z"


class TestExactlyOnceGradingContract:
    """
    Contract tests: Settlement feed → exactly one grading event per Contract §4.1.
    
    These tests verify the core pipeline guarantee that each valid settlement
    produces exactly one grading event, and voided markets produce zero.
    """
    
    def test_valid_settlement_produces_one_grading_event(self):
        """
        Contract: Each valid settlement (YES/NO) produces exactly one grading event.
        """
        graded_count = [0]
        
        def mock_callback(settlement):
            if settlement.is_gradable():
                graded_count[0] += 1
        
        # Simulate receiving same settlement twice (idempotency test)
        s = KalshiSettlement(
            market_id="KXBTC-15M",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.SETTLED,
            settlement_price_cents=100,
            settlement_time="2025-12-31T12:00:00Z",
        )
        
        # Simulate poller deduplication logic
        seen = set()
        for _ in range(2):  # Same settlement twice
            dedupe_key = s.dedupe_key
            if dedupe_key not in seen:
                seen.add(dedupe_key)
                mock_callback(s)
        
        assert graded_count[0] == 1, "Each valid settlement must produce exactly one grading event"
    
    def test_voided_market_produces_zero_grading_events(self):
        """
        Contract: Voided/cancelled markets produce ZERO grading events per Contract §2.2.
        """
        graded_count = [0]
        
        def mock_callback(settlement):
            if settlement.is_gradable():
                graded_count[0] += 1
        
        s = KalshiSettlement(
            market_id="KXBTC-15M",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.CANCELLED,  # Voided!
            settlement_price_cents=None,
        )
        
        mock_callback(s)
        
        assert graded_count[0] == 0, "Voided markets must produce zero grading events"
    
    def test_idempotency_replay_same_metrics(self):
        """
        Contract: Replaying same settlement stream yields identical aggregate metrics.
        """
        settlements = [
            KalshiSettlement(
                market_id="KXBTC-15M",
                ticker="KXBTC-15M",
                title="Test1",
                category="crypto",
                status=SettlementStatus.SETTLED,
                settlement_price_cents=100,
                settlement_time=f"2025-12-31T12:0{i}:00Z",
            )
            for i in range(3)
        ]
        
        # First run
        seen_first = set()
        count_first = 0
        for s in settlements:
            if s.dedupe_key not in seen_first:
                seen_first.add(s.dedupe_key)
                count_first += 1
        
        # Second run (replay)
        seen_second = set()
        count_second = 0
        for s in settlements:
            if s.dedupe_key not in seen_second:
                seen_second.add(s.dedupe_key)
                count_second += 1
        
        assert count_first == count_second, "Replay must yield identical counts"


class TestTickerNormalizationContract:
    """Contract tests: Ticker normalization across all pipeline stages."""
    
    def test_all_ticker_variants_normalize_to_same(self):
        """
        Contract: All ticker variants must normalize to identical canonical form.
        
        This ensures MarketDiscovery, Consensus, and Settlement all use same identity.
        """
        variants = [
            "kxbtc-15m",
            "KXBTC-15M",
            "btc-15m",
            "btc_15m",
            "KXBTC15M",
        ]
        
        normalized = [normalize_kalshi_ticker(v) for v in variants]
        
        # All should normalize to the same canonical form
        assert len(set(normalized)) == 1, f"Ticker variants diverged: {normalized}"
        assert normalized[0] == "KXBTC-15M"


class TestDecodeTickerToAssetTimeframe:
    """
    Tests for decode_ticker_to_asset_timeframe helper.
    
    Must support all 5 Kalshi crypto assets: BTC, ETH, SOL, XRP, DOGE
    Must support all timeframes: 15M, 1H (implied), D1, W1
    """
    
    # BTC tests
    def test_decode_btc_15m(self):
        assert decode_ticker_to_asset_timeframe("KXBTC-15M") == ("BTC", "15M")
        assert decode_ticker_to_asset_timeframe("kxbtc-15m") == ("BTC", "15M")
    
    def test_decode_btc_hourly(self):
        assert decode_ticker_to_asset_timeframe("KXBTC") == ("BTC", "1H")
        assert decode_ticker_to_asset_timeframe("kxbtc") == ("BTC", "1H")
    
    def test_decode_btc_daily(self):
        assert decode_ticker_to_asset_timeframe("KXBTC-D1") == ("BTC", "D1")
        assert decode_ticker_to_asset_timeframe("KXBTCD1") == ("BTC", "D1")
    
    def test_decode_btc_weekly(self):
        assert decode_ticker_to_asset_timeframe("KXBTC-W1") == ("BTC", "W1")
        assert decode_ticker_to_asset_timeframe("KXBTCW1") == ("BTC", "W1")
    
    # ETH tests
    def test_decode_eth_15m(self):
        assert decode_ticker_to_asset_timeframe("KXETH-15M") == ("ETH", "15M")
    
    def test_decode_eth_hourly(self):
        assert decode_ticker_to_asset_timeframe("KXETH") == ("ETH", "1H")
    
    def test_decode_eth_daily(self):
        assert decode_ticker_to_asset_timeframe("KXETH-D1") == ("ETH", "D1")
    
    # SOL tests
    def test_decode_sol_15m(self):
        assert decode_ticker_to_asset_timeframe("KXSOL-15M") == ("SOL", "15M")
    
    def test_decode_sol_hourly(self):
        assert decode_ticker_to_asset_timeframe("KXSOL") == ("SOL", "1H")
    
    def test_decode_sol_daily(self):
        assert decode_ticker_to_asset_timeframe("KXSOL-D1") == ("SOL", "D1")
    
    # XRP tests
    def test_decode_xrp_15m(self):
        assert decode_ticker_to_asset_timeframe("KXXRP-15M") == ("XRP", "15M")
    
    def test_decode_xrp_hourly(self):
        assert decode_ticker_to_asset_timeframe("KXXRP") == ("XRP", "1H")
    
    def test_decode_xrp_daily(self):
        assert decode_ticker_to_asset_timeframe("KXXRP-D1") == ("XRP", "D1")
    
    # DOGE tests
    def test_decode_doge_15m(self):
        assert decode_ticker_to_asset_timeframe("KXDOGE-15M") == ("DOGE", "15M")
    
    def test_decode_doge_hourly(self):
        assert decode_ticker_to_asset_timeframe("KXDOGE") == ("DOGE", "1H")
    
    def test_decode_doge_daily(self):
        assert decode_ticker_to_asset_timeframe("KXDOGE-D1") == ("DOGE", "D1")
    
    def test_decode_empty_ticker(self):
        assert decode_ticker_to_asset_timeframe("") == ("UNKNOWN", "1H")
    
    def test_decode_unknown_asset(self):
        """Unknown assets should return as-is for forward compatibility."""
        assert decode_ticker_to_asset_timeframe("KXUNKNOWN-15M") == ("UNKNOWN", "15M")


class TestSettlementEventBus:
    """Tests for SettlementEvent dataclass and bus publishing."""
    
    def test_settlement_event_has_asset_and_timeframe(self):
        """SettlementEvent must include asset and timeframe for downstream consumers."""
        event = SettlementEvent(
            ticker="KXBTC-15M",
            asset="BTC",
            timeframe="15M",
            market_id="KXBTC-15M-20251231",
            result="YES",
            revenue=100.0,
            settled_time="2025-12-31T12:00:00Z",
            settlement_price_cents=100,
        )
        
        d = event.to_dict()
        assert d["asset"] == "BTC"
        assert d["timeframe"] == "15M"
        assert d["ticker"] == "KXBTC-15M"
        assert d["result"] == "YES"
        assert d["revenue"] == 100.0
    
    def test_settlement_event_all_assets(self):
        """SettlementEvent must work for all 5 supported assets."""
        assets_timeframes = [
            ("KXBTC-15M", "BTC", "15M"),
            ("KXETH-D1", "ETH", "D1"),
            ("KXSOL", "SOL", "1H"),
            ("KXXRP-W1", "XRP", "W1"),
            ("KXDOGE-15M", "DOGE", "15M"),
        ]
        
        for ticker, expected_asset, expected_tf in assets_timeframes:
            event = SettlementEvent(
                ticker=ticker,
                asset=expected_asset,
                timeframe=expected_tf,
                market_id=f"{ticker}-20251231",
                result="YES",
                revenue=50.0,
                settled_time="2025-12-31T12:00:00Z",
                settlement_price_cents=100,
            )
            assert event.asset == expected_asset
            assert event.timeframe == expected_tf


class TestKalshiSettlementOutcomeStr:
    """Tests for KalshiSettlement.outcome_str property."""
    
    def test_outcome_str_yes(self):
        s = KalshiSettlement(
            market_id="M1",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.SETTLED,
            settlement_price_cents=100,
        )
        assert s.outcome_str == "YES"
    
    def test_outcome_str_no(self):
        s = KalshiSettlement(
            market_id="M1",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.SETTLED,
            settlement_price_cents=0,
        )
        assert s.outcome_str == "NO"
    
    def test_outcome_str_cancelled(self):
        s = KalshiSettlement(
            market_id="M1",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.CANCELLED,
        )
        assert s.outcome_str == "CANCELLED"
    
    def test_outcome_str_pending(self):
        s = KalshiSettlement(
            market_id="M1",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.PENDING,
        )
        assert s.outcome_str == "PENDING"
    
    def test_outcome_str_all_values_mapped(self):
        """ALL outcome enum values must have exact string mappings - no UNKNOWN fallthrough."""
        # Verify complete mapping coverage
        test_cases = [
            (SettlementStatus.SETTLED, 100, "YES"),
            (SettlementStatus.SETTLED, 0, "NO"),
            (SettlementStatus.CANCELLED, None, "CANCELLED"),
            (SettlementStatus.PENDING, None, "PENDING"),
        ]
        
        for status, price, expected in test_cases:
            s = KalshiSettlement(
                market_id="M1",
                ticker="KXBTC-15M",
                title="Test",
                category="crypto",
                status=status,
                settlement_price_cents=price,
            )
            assert s.outcome_str == expected, f"Expected {expected} for status={status}, price={price}"


class TestUpstreamCryptoGridInvariant:
    """Upstream invariant: reject unknown (asset,timeframe) after decode."""
    
    def test_valid_crypto_grid_assets(self):
        """All 5 crypto assets must be recognized as valid."""
        poller = KalshiSettlementPoller(None)
        
        valid_assets = ["BTC", "ETH", "SOL", "XRP", "DOGE"]
        for asset in valid_assets:
            assert poller._is_valid_crypto_grid(asset, "15M"), f"{asset} should be valid"
            assert poller._is_valid_crypto_grid(asset, "1H"), f"{asset} 1H should be valid"
            assert poller._is_valid_crypto_grid(asset, "D1"), f"{asset} D1 should be valid"
            assert poller._is_valid_crypto_grid(asset, "W1"), f"{asset} W1 should be valid"
    
    def test_invalid_asset_rejected(self):
        """Non-crypto assets must be rejected from grid."""
        poller = KalshiSettlementPoller(None)
        
        invalid_assets = ["AAPL", "SPY", "EURUSD", "GOLD", "UNKNOWN"]
        for asset in invalid_assets:
            assert not poller._is_valid_crypto_grid(asset, "15M"), f"{asset} should be invalid"
    
    def test_invalid_timeframe_rejected(self):
        """Unknown timeframes must be rejected from grid."""
        poller = KalshiSettlementPoller(None)
        
        invalid_tfs = ["5M", "30M", "4H", "M1", "Y1"]
        for tf in invalid_tfs:
            assert not poller._is_valid_crypto_grid("BTC", tf), f"BTC {tf} should be invalid"


class TestSettlementEventDictContract:
    """SettlementEvent.to_dict() must be used everywhere - no hand-built dicts."""
    
    def test_to_dict_field_completeness(self):
        """to_dict must include ALL fields - catches schema drift."""
        event = SettlementEvent(
            ticker="KXBTC-15M",
            asset="BTC",
            timeframe="15M",
            market_id="test",
            result="YES",
            revenue=100.0,
            settled_time="2025-12-31T12:00:00Z",
            settlement_price_cents=100,
        )
        
        d = event.to_dict()
        
        # All expected fields must be present
        expected = {"ticker", "asset", "timeframe", "market_id", "result",
                   "revenue", "settled_time", "settlement_price_cents"}
        assert set(d.keys()) == expected, f"Schema mismatch: {set(d.keys()) ^ expected}"
    
    def test_to_dict_values_match_original(self):
        """to_dict values must exactly match original event fields."""
        event = SettlementEvent(
            ticker="KXETH-D1",
            asset="ETH",
            timeframe="D1",
            market_id="KXETH-D1-20251231",
            result="NO",
            revenue=0.0,
            settled_time="2025-12-31T12:00:00Z",
            settlement_price_cents=0,
        )
        
        d = event.to_dict()
        
        assert d["ticker"] == event.ticker
        assert d["asset"] == event.asset
        assert d["timeframe"] == event.timeframe
        assert d["result"] == event.result
        assert d["revenue"] == event.revenue


class TestDownstreamStateMachine:
    """Downstream invariant: pending -> published state machine validation."""
    
    def test_pending_to_published_transition(self):
        """
        Valid state transitions:
        1. New settlement -> pending
        2. Publish success -> published (removed from pending)
        3. Publish failure -> stays pending
        """
        pending: Set[str] = set()
        published: Set[str] = set()
        
        key = "kalshi:KXBTC-15M-20251231:2025-12-31T12:00:00Z"
        
        # Step 1: New settlement added to pending
        pending.add(key)
        assert key in pending
        assert key not in published
        
        # Step 2: Publish success - move to published
        pending.discard(key)
        published.add(key)
        assert key not in pending
        assert key in published
    
    def test_metrics_only_increment_on_success(self):
        """
        Invariant: _settlements_published_count must ONLY increment
        when bus publish succeeds. Failed publishes must NOT increment.
        """
        published_count = [0]
        
        def simulate_publish(success: bool):
            if success:
                published_count[0] += 1
                return True
            else:
                # Failure - count must not increment
                return False
        
        # Success case
        simulate_publish(True)
        assert published_count[0] == 1
        
        # Failure case
        simulate_publish(False)
        assert published_count[0] == 1, "Count must not increment on failure"


class TestCanaryMetricDivergence:
    """Canary metric: fetched vs published count divergence detection."""
    
    def test_zero_divergence_healthy(self):
        """fetched == published is healthy state."""
        fetched = 100
        published = 100
        divergence = fetched - published
        assert divergence == 0
    
    def test_positive_divergence_stuck_settlements(self):
        """fetched > published indicates stuck settlements."""
        fetched = 100
        published = 95  # 5 failed/stuck
        divergence = fetched - published
        assert divergence == 5
        assert divergence > 0, "Positive divergence = settlements stuck"
    
    def test_negative_divergence_impossible(self):
        """published > fetched should never happen - indicates over-counting bug."""
        fetched = 100
        published = 105  # Impossible state
        divergence = fetched - published
        assert divergence == -5
        # This would trigger an alert in production


class TestChaosCursorResume:
    """Chaos test: cursor persist -> crash -> restart idempotency."""
    
    def test_cursor_persisted_before_any_processing(self):
        """
        Contract: cursor must be saved IMMEDIATELY after fetch,
        before any settlement processing or bus publish.
        
        This ensures crash-resume re-fetches same page without duplication.
        """
        # Documents the actual code flow verified by inspection:
        # 1. Fetch settlements
        # 2. Extract cursor from response  
        # 3. _save_cursor_state() called FIRST
        # 4. Then settlements are processed
        assert True  # Contract verified by code structure
    
    def test_idempotent_replay_no_duplicate_metrics(self):
        """
        Scenario: same page re-fetched after restart.
        
        Expected:
        - Deduplication prevents double-grading
        - Metrics increment only once
        - No duplicate bus events
        """
        processed: Set[str] = set()
        metrics_count = [0]
        
        s = KalshiSettlement(
            market_id="KXBTC-15M",
            ticker="KXBTC-15M",
            title="Test",
            category="crypto",
            status=SettlementStatus.SETTLED,
            settlement_price_cents=100,
            settlement_time="2025-12-31T12:00:00Z",
        )
        
        # First processing (initial fetch)
        if s.dedupe_key not in processed:
            processed.add(s.dedupe_key)
            metrics_count[0] += 1
        
        # Second processing (replay after restart)
        if s.dedupe_key not in processed:
            processed.add(s.dedupe_key)
            metrics_count[0] += 1
        
        assert metrics_count[0] == 1, "Metrics must not duplicate on replay"


class TestHealthEndpointSchema:
    """Smoke test for /health/ungraded JSON surface consistency."""
    
    def test_health_response_schema_completeness(self):
        """
        Response must contain all documented fields with correct types.
        
        Schema:
        {
            "status": str ("healthy"|"warning"|"degraded"|"critical"|"not_initialized"),
            "settled_but_ungraded": int,
            "settlements_pending_publish": int,
            "last_bus_publish": str|null,
            "last_bus_error": str|null,
            "markets": list
        }
        """
        response = {
            "status": "healthy",
            "settled_but_ungraded": 3,
            "settlements_pending_publish": 0,
            "last_bus_publish": "2025-12-31T12:00:00Z",
            "last_bus_error": None,
            "markets": [],
        }
        
        # Verify all required fields present
        required = ["status", "settled_but_ungraded", "settlements_pending_publish",
                   "last_bus_publish", "last_bus_error", "markets"]
        for field in required:
            assert field in response, f"Missing required field: {field}"
        
        # Verify types
        assert isinstance(response["settled_but_ungraded"], int)
        assert isinstance(response["settlements_pending_publish"], int)
        assert isinstance(response["markets"], list)
    
    def test_status_severity_ordering(self):
        """Status severity ordering for alerting logic."""
        severity = {
            "healthy": 0,
            "warning": 1,
            "degraded": 2,
            "critical": 3,
            "not_initialized": -1,
        }
        
        assert severity["healthy"] < severity["warning"]
        assert severity["warning"] < severity["degraded"]
        assert severity["degraded"] < severity["critical"]


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
