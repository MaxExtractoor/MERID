"""Canonical Kalshi Fills Ledger — Single source of truth for all executed trades.

This module provides:
- KalshiFill: Data model for a single fill with all Kalshi fields + metadata
- KalshiFillsLedger: Dual-ingestion (HTTP + WebSocket) persistent store
- FillsReconciler: Validates computed positions vs Kalshi-reported positions
- IntentTracker: Tracks order intents and matches them to fills

Design principles:
1. Kalshi is the ONLY source of truth — we never fabricate fills
2. Dual ingestion (HTTP poller + WS) ensures completeness
3. Idempotent upserts prevent duplicates
4. All fills have fill_id from Kalshi — no exceptions
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import copy
import json
import numbers
import os
import sqlite3
import threading
import time
import types
from pathlib import Path

# PostgreSQL support (replaces SQLite)
try:
    import asyncpg
    POSTGRES_AVAILABLE = True
except ImportError:
    POSTGRES_AVAILABLE = False
    asyncpg = None


def _postgres_required() -> bool:
    """Return True when PostgreSQL persistence is mandatory (soak/audit mode)."""
    return os.getenv("MERID_POSTGRES_REQUIRED", "").strip().lower() in ("1", "true")

from merid.event_venues.kalshi.risk_parameters import (
    DEFAULT_KALSHI_PRICE_CENTS,
    DEEP_OTM_THRESHOLD_CENTS,  # DEPRECATED: Use profile when available
    DEEP_ITM_THRESHOLD_CENTS,  # DEPRECATED: Use profile when available
)

# Helper to get deep OTM/ITM thresholds from profile (Task 30: Single source of truth)
def _get_deep_otm_threshold() -> int:
    """Get deep OTM threshold from profile or fallback to deprecated constant."""
    try:
        from merid.risk.profiles.crypto_15m_profile import get_active_profile
        adapter = get_active_profile()
        if adapter is not None and adapter.profile is not None:
            return adapter.profile.venue_invariants_deep_otm_threshold_cents
    except Exception:
        pass
    return DEEP_OTM_THRESHOLD_CENTS  # Fallback

def _get_deep_itm_threshold() -> int:
    """Get deep ITM threshold from profile or fallback to deprecated constant."""
    try:
        from merid.risk.profiles.crypto_15m_profile import get_active_profile
        adapter = get_active_profile()
        if adapter is not None and adapter.profile is not None:
            return adapter.profile.venue_invariants_deep_itm_threshold_cents
    except Exception:
        pass
    return DEEP_ITM_THRESHOLD_CENTS  # Fallback

# Deployment safety metrics (if available)
try:
    from merid.event_venues.kalshi.kalshi_deployment_safety_metrics import (
        inc_deep_otm_fill,
        inc_deep_itm_fill,
    )
    SAFETY_METRICS_AVAILABLE = True
except ImportError:
    SAFETY_METRICS_AVAILABLE = False
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from functools import partial
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple
from enum import Enum

from utils.durable_paths import durable_state_path
from utils.logger import get_logger

if TYPE_CHECKING:
    from merid.event_venues.kalshi.portfolio_models import EODSnapshot

try:
    from merid.event_venues.kalshi.binary_price_space import (
        yes_delta,
        from_signed_yes_exposure,
        fill_to_signed_yes_exposure,
        normalize_rest_position,
        parse_kalshi_side,
        require_consistent_outcome_side,
        held_outcome_from_legacy,
        traded_side_from_held,
        to_signed_yes_exposure,
        v2_to_legacy,
        book_from_outcome,
        SideValidationError,
    )
    BINARY_PRICE_SPACE_AVAILABLE = True
except Exception:
    BINARY_PRICE_SPACE_AVAILABLE = False

logger = get_logger("merid.event_venues.kalshi.fills_ledger")


_CANONICAL_LEDGER_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="kalshi-canonical-ledger"
)


async def run_canonical_ledger_work(func, *args, **kwargs):
    """Run canonical-ledger scans off-loop on an isolated worker pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _CANONICAL_LEDGER_EXECUTOR,
        partial(func, *args, **kwargs),
    )


def _json_default(obj: Any) -> Any:
    """JSON serializer fallback for Decimal and datetime values."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _coerce_datetime(value: Any) -> Optional[datetime]:
    """Coerce an ISO string or datetime to a timezone-aware datetime."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            pass
    return None


def _merge_intent_from_existing(new_intent: OrderIntent, existing: Any) -> None:
    """Copy durable submission/fill state from an existing in-memory or durable record.

    Repeated calls to ``record_intent`` (e.g. pre- and post-submit) may construct
    a fresh ``OrderIntent`` with empty ``order_id``/``status``/``fill_ids``.  This
    helper preserves the fields we have already learned from a previous recording
    so the durable index is not reverted to a stale ``pending`` / ``order_id=None``
    state.  ``existing`` may be an ``OrderIntent`` or a durable dict loaded from
    disk.
    """
    def _get(field: str) -> Any:
        if isinstance(existing, dict):
            return existing.get(field)
        return getattr(existing, field, None)

    # Keep the earliest creation time and the latest update time.
    existing_created = _coerce_datetime(_get("created_at"))
    if existing_created is not None and new_intent.created_at is not None:
        if existing_created < new_intent.created_at:
            new_intent.created_at = existing_created
    existing_updated = _coerce_datetime(_get("last_update"))
    if existing_updated is not None and new_intent.last_update is not None:
        if existing_updated > new_intent.last_update:
            new_intent.last_update = existing_updated

    if not new_intent.order_id:
        new_intent.order_id = _get("order_id")

    if new_intent.status == "pending":
        existing_status = _get("status")
        if existing_status and existing_status != "pending":
            new_intent.status = existing_status

    existing_fill_ids = _get("fill_ids")
    if not new_intent.fill_ids and existing_fill_ids:
        new_intent.fill_ids = list(existing_fill_ids)

    if new_intent.filled_count == 0:
        existing_filled = _get("filled_count")
        if existing_filled:
            try:
                new_intent.filled_count = int(existing_filled)
            except (TypeError, ValueError):
                pass

    if not new_intent.client_order_id:
        new_intent.client_order_id = _get("client_order_id") or ""
    if not new_intent.client_tag:
        new_intent.client_tag = _get("client_tag")


def _fill_sort_ts(raw: Dict[str, Any]) -> float:
    """Return a numeric timestamp for sorting fills chronologically."""
    ts = raw.get("timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    ts = raw.get("ts")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    created = raw.get("created_time") or raw.get("created_at")
    if isinstance(created, str):
        try:
            return datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    return 0.0


def _intent_or_durable(ledger: "KalshiFillsLedger", intent_id: Optional[str]) -> Optional[Any]:
    """Return the full OrderIntent if it exists, otherwise a lightweight durable record."""
    if not intent_id:
        return None
    if intent_id in ledger._intents:
        return ledger._intents[intent_id]
    durable = ledger._durable_intent_index.get(intent_id)
    if durable is None:
        return None
    # JSON-loaded durable records are dicts; present them as a namespace so
    # the rest of the code can use getattr/attribute access uniformly.
    if isinstance(durable, dict):
        return types.SimpleNamespace(**durable)
    return durable


def _intent_to_durable(intent: "OrderIntent") -> Dict[str, Any]:
    """Serialize a lightweight, fill-classifiable view of an OrderIntent.

    The durable index is kept after the full intent object is pruned so that
    HTTP/WebSocket fills arriving later can still resolve side, action, and
    entry/exit classification without resurrecting the full object.
    """
    return {
        "intent_id": intent.intent_id,
        "ticker": intent.ticker,
        "side": intent.side,
        "action": intent.action,
        "client_order_id": getattr(intent, "client_order_id", None),
        "client_tag": getattr(intent, "client_tag", None),
        "liquidity_role": getattr(intent, "liquidity_role", None),
        "estimated_fee_cents": getattr(intent, "estimated_fee_cents", None),
        "order_id": getattr(intent, "order_id", None),
        "entry_or_exit": getattr(intent, "entry_or_exit", None),
        "reduce_only": getattr(intent, "reduce_only", False),
        "original_side": getattr(intent, "original_side", None),
        "original_action": getattr(intent, "original_action", None),
        "created_at": getattr(intent, "created_at", datetime.now(timezone.utc)).isoformat(),
        "status": getattr(intent, "status", "pending"),
        # 2026-08-26: Preserve decision provenance after full-intent pruning.
        "decision_id": getattr(intent, "decision_id", None),
        "decision_trace_id": getattr(intent, "decision_trace_id", None) or getattr(intent, "decision_id", None),
    }


def _deep_json_safe(value: Any) -> Any:
    """Recursively convert Decimal/datetime in a dict/list structure."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _deep_json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_json_safe(v) for v in value]
    return value


def _is_test_ticker(ticker: str) -> bool:
    """Check if a ticker is a test market ticker.

    Test tickers are identified by patterns like:
    - Contains "TEST" or "KXTEST"
    - Short codes like "KX-SK", "KX-DUP", "KX-TK"
    - Timeframe-based test tickers like "KXBTC-15M", "KXETH-15M" (if they are test-related)

    Args:
        ticker: The market ticker to check

    Returns:
        True if the ticker is a test market, False otherwise
    """
    if not ticker:
        return False

    ticker_upper = ticker.upper()

    # Explicit test markers
    if "TEST" in ticker_upper or "KXTEST" in ticker_upper:
        return True

    # Short codes (test development tickers)
    if ticker_upper.startswith("KX-") and len(ticker_upper) <= 6:
        return True

    # Timeframe-based tickers for crypto (may be test-related)
    # These patterns are used for test markets in development
    if ticker_upper.startswith(("KXBTC-", "KXETH-", "KXSOL-", "KXXRP-", "KXDOGE-")):
        parts = ticker_upper.split("-")
        if len(parts) >= 2:
            last_part = parts[-1]
            # Check for timeframe suffixes that indicate test markets
            if last_part in ("15M", "1H", "H", "D", "W", "M", "A"):
                return True

    return False

if TYPE_CHECKING:
    from merid.hedging.pnl_tracker import HedgePnLTracker
    from merid.event_venues.kalshi.fills_persistence import HedgePersistenceManager

# PRODUCTION FIX (2026-05-01): DB configuration from environment
_FILLS_DB_BUSY_TIMEOUT_MS: int = int(os.getenv("MERID_FILLS_DB_BUSY_TIMEOUT_MS", "30000"))  # 30s default
_FILLS_DB_RETRY_ATTEMPTS: int = int(os.getenv("MERID_FILLS_DB_RETRY_ATTEMPTS", "3"))
_FILLS_DB_RETRY_DELAY_INITIAL: float = float(os.getenv("MERID_FILLS_DB_RETRY_DELAY_INITIAL", "0.05"))
_FILLS_DB_RETRY_DELAY_MAX: float = float(os.getenv("MERID_FILLS_DB_RETRY_DELAY_MAX", "0.5"))
_FILLS_WRITER_QUEUE_TIMEOUT: float = float(os.getenv("MERID_FILLS_WRITER_QUEUE_TIMEOUT", "0.5"))
_FILLS_WRITER_ERROR_SLEEP: float = float(os.getenv("MERID_FILLS_WRITER_ERROR_SLEEP", "0.05"))
_FILLS_SHUTDOWN_TIMEOUT: float = float(os.getenv("MERID_FILLS_SHUTDOWN_TIMEOUT", "5.0"))
_FILLS_RESTORE_MAX_ROWS = 10000

# Test fixture fill ID prefixes — never from real Kalshi API
_TEST_FILL_PREFIXES = (
    "fill_integrity_", "fill_a_", "fill_b_", "fill_ghost_",
    "fill_immutable_", "fill_legit_", "fill_test_", "test_fill_",
    "fill_dup_", "fill_stale_", "ws-fill-", "fill-",
)

# Exact match test fill IDs (single IDs like f1, f2, etc.)
_TEST_FILL_EXACT = {"f1", "f2", "f3", "f4", "f5", "test", "mock", "sample"}

def _is_test_fixture_fill(fill_id: str) -> bool:
    """Return True if fill_id looks like a test fixture, not a real Kalshi fill."""
    if not fill_id:
        return True
    if fill_id in _TEST_FILL_EXACT:
        return True
    return any(fill_id.startswith(p) for p in _TEST_FILL_PREFIXES)


class ReconciliationStatus(Enum):
    """Status of fills vs positions reconciliation."""
    OK = "ok"
    DEGRADED = "degraded"  # Minor discrepancies (< 5%)
    BROKEN = "broken"      # Significant divergence
    UNKNOWN = "unknown"    # Haven't run yet


# ═══════════════════════════════════════════════════════════════════════════════
# FEE VALIDATION — "No Surprises" Integration
# Compare pre-trade fee estimates with actual Kalshi fee_cost
# ═══════════════════════════════════════════════════════════════════════════════

# PRODUCTION FIX (2026-05-01): Fee mismatch threshold from environment
FEE_MISMATCH_THRESHOLD_PCT: float = float(os.getenv("MERID_FEE_MISMATCH_THRESHOLD_PCT", "5.0"))  # 5% default


def fee_dollars_to_cents_exact(fee_dollars: Optional[Decimal]) -> Decimal:
    """Convert dollar-denominated fees to exact fractional cents.

    ``fee_dollars_to_cents`` intentionally preserves the legacy integer-cent
    display field.  Cash/PnL accounting must use this exact conversion instead:
    deep-tail 1ct taker fees are commonly tenths of a cent.
    """
    if not fee_dollars:
        return Decimal("0")
    try:
        return Decimal(fee_dollars) * Decimal("100")
    except Exception:
        return Decimal("0")


def fee_dollars_to_cents(fee_dollars: Optional[Decimal]) -> int:
    """Convert a dollar-denominated fee (Kalshi V2 ``fee_cost``) to integer cents.

    Rounding policy (2026-08-16): ROUND_HALF_UP to the nearest cent.  Fees
    below half a cent (e.g. $0.004) therefore record as 0 cents in the
    integer-cent fields; the exact dollar value is always preserved in
    ``KalshiFill.fee_cost`` and the persisted ledger columns.  Never compute
    cents via ``int(fee * 100)`` — that truncates fractional cents toward
    zero and silently drops fee cost from PnL.
    """
    if not fee_dollars:
        return 0
    try:
        return int((Decimal(fee_dollars) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return 0


def _record_entry_fill_in_audit_ledger(fill: "KalshiFill") -> None:
    """Bridge a newly-ingested venue fill to the decision-audit outcome row.

    The order router only records outcomes for fills visible in the
    synchronous submit response; post-only resting orders fill asynchronously
    and arrive here via the fills poller / WebSocket bridge.  The fill's
    ``decision_trace_id`` matches the audit ``decision_id``;
    ``record_entry_fill`` performs the venue-leg -> selected-side price
    conversion and is fail-closed on direction mismatch.
    """
    try:
        trace_id = getattr(fill, "decision_trace_id", None)
        if not trace_id:
            return
        if getattr(fill, "is_exit", None) or getattr(fill, "reduce_only", False):
            return
        if (getattr(fill, "entry_or_exit", None) or "entry").lower() == "exit":
            return
        # Quarantined fills (unmatched correlation or untrusted
        # canonicalization) must not feed lane evidence/promotion; they are
        # stored for reconciliation only.
        if getattr(fill, "unmatched", False):
            return
        if getattr(fill, "canonicalization_state", None) not in TRUSTED_CANONICALIZATION_STATES:
            return
        from merid.execution.decision_audit_ledger import (
            get_decision_audit_ledger,
        )
        _audit = get_decision_audit_ledger()
        _audit.submit_write(
            partial(
                _audit.record_entry_fill,
                decision_id=str(trace_id),
                fill_id=fill.fill_id,
                exchange_order_id=fill.order_id,
                execution_outcome_side=fill.execution_outcome_side or fill.side,
                execution_action=fill.execution_action or fill.action,
                execution_price_cents=fill.execution_price_cents,
                entry_fee_cents=float(fee_dollars_to_cents_exact(fill.fee_cost)),
            ),
            priority="high",
        )
    except Exception as exc:
        logger.debug(
            "[FILLS-LEDGER] audit entry-fill bridge failed for %s: %s",
            getattr(fill, "fill_id", "?"),
            exc,
        )


def validate_fee_vs_estimate(
    actual_fee_cents: Decimal,
    estimated_fee_cents: Optional[Decimal],
    fill_id: str,
    ticker: str,
    contracts: int,
    price_cents: float,
) -> Tuple[bool, Optional[str]]:
    """Validate actual fee against pre-trade estimate.

    Detects:
    - Kalshi fee schedule changes (unexpected tier changes)
    - Incorrect fee estimation in sizing logic
    - Data corruption or API changes

    Args:
        actual_fee_cents: Fee from Kalshi fill (fee_cost field)
        estimated_fee_cents: Our pre-trade estimate (from intent, if available)
        fill_id: For logging context
        ticker: Market ticker for logging
        contracts: Number of contracts (for context)
        price_cents: Fill price in cents (for context)

    Returns:
        (is_valid, alert_message_if_mismatch)
    """
    if estimated_fee_cents is None or estimated_fee_cents <= 0:
        # No estimate to compare against - skip validation
        return True, None

    if actual_fee_cents <= 0:
        # Invalid actual fee - this is a problem
        return False, f"[FEE_INVALID] fill={fill_id} ticker={ticker} actual_fee={actual_fee_cents}"

    # Calculate percentage deviation
    estimated = float(estimated_fee_cents)
    actual = float(actual_fee_cents)

    if estimated == 0:
        return True, None

    deviation_pct = abs(actual - estimated) / estimated * 100

    if deviation_pct > FEE_MISMATCH_THRESHOLD_PCT:
        alert = (
            f"[FEE_MISMATCH] fill={fill_id} ticker={ticker} "
            f"contracts={contracts} price={price_cents}c "
            f"estimated_fee={estimated:.2f}c actual_fee={actual:.2f}c "
            f"deviation={deviation_pct:.1f}% threshold={FEE_MISMATCH_THRESHOLD_PCT}%"
        )
        return False, alert

    return True, None


# 2026-08-13: Schema version for durable fill records.  Version 1 = raw only;
# Version 2 = canonical fields backfilled from raw; Version 3 = execution-derived
# canonical fields with explicit canonicalization_state and strict legacy rules.
# CANONICALIZATION_VERSION 4 = signed-proceeds fix: buy-form fills that net a
# held complement position now CREDIT the opposite leg price instead of always
# debiting the execution leg price (2026-09-23 audit — sell-NO exits reported
# by Kalshi in buy-YES complement form were booked as ~-$1/contract debits).
# CANONICALIZATION_VERSION 5 = coherent V2 direction table: ``outcome_side``
# is the outcome the user is positioned for, so ``outcome_side=no/action=sell``
# is SELL_YES (long-NO exposure), not SELL_NO.  Version-4 rows retained the
# pre-2026-11-01 inversion and must be replayed from their venue raw payloads.
LEDGER_SCHEMA_VERSION: int = 3
CANONICALIZATION_VERSION: int = 5
TRUSTED_CANONICALIZATION_STATES: frozenset = frozenset({"TRUSTED_LIVE_V1", "TRUSTED_BACKFILLED_V1", "TRUSTED_PAPER_V1"})
UNTRUSTED_CANONICALIZATION_STATES: frozenset = frozenset({"UNTRUSTED_LEGACY", "UNTRUSTED_RAW", "UNTRUSTED_SIDE_CONFLICT", "UNTRUSTED_POST_POSITION"})


try:
    from merid.event_venues.kalshi.canonical_fill_view import CANONICAL_CONTRACT_VERSION as _CANONICAL_CONTRACT_VERSION
except Exception:
    _CANONICAL_CONTRACT_VERSION = "canonical-fill-view/1.0"


def _safe_price_to_cents(p) -> Optional[float]:
    """Convert a price (cents or dollars) into exact decimal cents.

    Values whose magnitude is at most 1 are venue dollar prices; larger values
    are already cents.  The result is quantized only to the internal 0.0001c
    representation, so tapered-grid prices such as 95.3c and their exact 4.7c
    complements survive fill ingestion and position accounting.
    """
    if p is None or isinstance(p, bool):
        return None
    try:
        from merid.event_venues.kalshi.price_grid import quantize_cents_noise

        value = Decimal(str(p))
        if not value.is_finite():
            return None
        cents_value = value * Decimal("100") if abs(value) < Decimal("1") else value
        cents = quantize_cents_noise(cents_value)
        if cents is None:
            return None
        return int(cents) if cents == cents.to_integral_value() else float(cents)
    except Exception:
        return None


def _quantize_position_price_cents(value) -> float:
    """Represent volume-weighted position prices at 0.0001c precision."""
    try:
        from merid.event_venues.kalshi.price_grid import quantize_cents_noise

        quantized = quantize_cents_noise(value)
        if quantized is None:
            return 0.0
        return int(quantized) if quantized == quantized.to_integral_value() else float(quantized)
    except Exception:
        return float(value or 0)


def _fill_position_side_price_cents(fill: Any, side: str) -> Optional[float]:
    """Return the price for ``side`` from a fill's stored leg prices.

    Prefers ``yes_price_dollars`` / ``no_price_dollars``, using the stored
    canonical execution-side price to disambiguate swapped per-leg labels.
    Falls back to the canonical/legacy price only if it is already tagged for
    ``side``.  No missing leg is synthesized via 100 - other_side.
    """
    side = (side or "").lower()
    if side not in ("yes", "no"):
        return None

    yes_cents = _safe_price_to_cents(getattr(fill, "yes_price_dollars", None))
    no_cents = _safe_price_to_cents(getattr(fill, "no_price_dollars", None))
    canon = getattr(fill, "canonical_leg_price_cents", None)
    exec_side = (getattr(fill, "canonical_position_side", None) or getattr(fill, "side", None) or "").lower()

    # If both market legs are present, use the canonical execution-side price to
    # orient them.  Kalshi V2 payloads and some of our older records may have the
    # yes/no labels swapped; the canonical leg price tells us which stored value
    # is the actual execution-side price, so the other label is the held side.
    if yes_cents is not None and no_cents is not None and canon is not None and exec_side in ("yes", "no"):
        # Determine the actual market YES/NO prices from the (possibly swapped) labels.
        if exec_side == "yes":
            if abs(yes_cents - canon) <= 1:
                actual_yes, actual_no = yes_cents, no_cents
            elif abs(no_cents - canon) <= 1:
                actual_yes, actual_no = no_cents, yes_cents
            else:
                actual_yes, actual_no = yes_cents, no_cents
        else:  # exec_side == "no"
            if abs(no_cents - canon) <= 1:
                actual_yes, actual_no = yes_cents, no_cents
            elif abs(yes_cents - canon) <= 1:
                actual_yes, actual_no = no_cents, yes_cents
            else:
                actual_yes, actual_no = yes_cents, no_cents
        return actual_yes if side == "yes" else actual_no

    if side == "yes" and yes_cents is not None:
        return yes_cents
    if side == "no" and no_cents is not None:
        return no_cents

    can_side = getattr(fill, "canonical_position_side", None) or getattr(fill, "side", None)
    if can_side and can_side.lower() == side:
        if canon is not None:
            return float(canon)
        prop = getattr(fill, "price_cents", None)
        if prop is not None:
            try:
                return float(prop)
            except Exception:
                return None
    return None


def _derive_liquidity_role(raw: Dict[str, Any], intent: Optional[Any]) -> Optional[str]:
    """Extract the liquidity role from the raw fill or the originating intent.

    Kalshi's HTTP fill payloads expose the role as ``is_taker`` / ``taker``.
    The intent may also record the expected role.  ``None`` means unknown.
    """
    # Direct role fields (legacy / intent)
    for key in ("liquidity_role", "fee_type", "expected_role"):
        role = raw.get(key)
        if role in ("maker", "taker"):
            return role
    if isinstance(raw, dict):
        for key in ("is_taker", "taker"):
            val = raw.get(key)
            if val is not None:
                return "taker" if val else "maker"
        # HTTP fill ingestion normalizes the venue payload one level up but
        # preserves the authoritative row under ``raw_data``.  The incident
        # post-only fill carried ``raw_data.is_taker=false`` while the wrapper
        # had no top-level role; without this lookup the audit fell back to a
        # synthetic taker assumption and corrupted maker fee/evidence telemetry.
        nested = raw.get("raw_data")
        if isinstance(nested, dict):
            for key in ("is_taker", "taker"):
                val = nested.get(key)
                if val is not None:
                    return "taker" if val else "maker"
    if intent is not None:
        role = getattr(intent, "liquidity_role", None) or getattr(intent, "fee_type", None) or getattr(intent, "expected_role", None)
        if role in ("maker", "taker"):
            return role
        val = getattr(intent, "is_taker", None)
        if val is not None:
            return "taker" if val else "maker"
        if getattr(intent, "post_only", None) is True:
            return "maker"
        tif = str(getattr(intent, "time_in_force", "") or "").strip().lower()
        mode = str(getattr(intent, "execution_mode", "") or "").strip().lower()
        if tif in ("ioc", "immediate_or_cancel", "fok", "fill_or_kill") or mode in ("taker", "marketable", "market"):
            return "taker"
    return None


def _derive_client_tag(raw: Dict[str, Any], client_order_id: Optional[str], intent: Optional[Any]) -> Optional[str]:
    """Extract the client tag (idempotency key) from the raw fill or intent."""
    client_tag = raw.get("client_tag")
    if client_tag:
        return client_tag
    if client_order_id:
        return client_order_id
    if intent is not None:
        client_tag = getattr(intent, "client_tag", None)
        if client_tag:
            return client_tag
        client_order_id = getattr(intent, "client_order_id", None)
        if client_order_id:
            return client_order_id
    return None


def _compute_modeled_fee_cents(liquidity_role: Optional[str], count_fp: Decimal, price_cents: Optional[float]) -> Optional[float]:
    """Compute the exact modeled Kalshi fee in fractional cents.

    Active KX*15M series are ``fee_type=quadratic``: taker rate 0.07 and
    maker rate 0.  The raw model fee is intentionally not rounded to whole
    cents — venue fill rows carry centi-cent precision such as 0.4725c.
    """
    if liquidity_role not in ("maker", "taker"):
        return None
    if price_cents is None or not (0 <= price_cents <= 100):
        return None
    try:
        from config.kalshi_fee_schedule import get_active_fee_schedule
        schedule = get_active_fee_schedule()
        rate = schedule.taker_rate if liquidity_role == "taker" else schedule.maker_rate
    except Exception:
        rate = Decimal("0.07") if liquidity_role == "taker" else Decimal("0")
    price = Decimal(str(price_cents)) / Decimal("100")
    try:
        from merid.event_venues.kalshi.parabolic_fees import model_trade_fee_dollars
        fee_dollars = model_trade_fee_dollars(
            float(price), count_fp, liquidity_role,
            schedule=schedule,
        )
    except Exception:
        fee_dollars = (rate * Decimal(str(count_fp)) * price * (Decimal("1") - price)).quantize(
            Decimal("0.000001"), rounding=ROUND_CEILING
        )
    return float(fee_dollars * Decimal("100"))


def derive_position_effect(
    execution_outcome_side: Optional[str],
    execution_action: Optional[str],
    execution_price_cents: Optional[float],
    yes_price_cents: Optional[float] = None,
    no_price_cents: Optional[float] = None,
    quantity_cc: Optional[int] = None,
    is_exit: Optional[bool] = None,
) -> Dict[str, Any]:
    """Derive the MERID canonical position effect from Kalshi execution facts only.

    ``execution_outcome_side`` is the exchange-reported ``outcome_side`` (the
    contract side that was bought or sold).  ``execution_action`` is the
    exchange-reported ``action`` ("buy"/"sell").  The canonical fields preserve
    these raw execution labels:

      - BUY YES  -> side=yes, action=buy
      - SELL NO  -> side=no,  action=sell
      - BUY NO   -> side=no,  action=buy
      - SELL YES -> side=yes, action=sell

    The canonical leg price is the price on that same execution side.  The
    signed-YES exposure is derived from ``yes_delta(action, side, qty)``:
    positive for long YES, negative for long NO.  ``is_exit`` is *not* used to
    mutate the canonical action; it is returned unchanged for the caller.

    Args:
        execution_outcome_side: Exchange-reported ``outcome_side`` (traded side).
        execution_action: Exchange-reported order action ("buy"/"sell").
        execution_price_cents: Price in cents on the execution side, if known.
        yes_price_cents: YES-side price in cents, if known.
        no_price_cents: NO-side price in cents, if known.
        quantity_cc: Fill quantity in centi-contracts.
        is_exit: Whether this fill closes an existing position (passed through).

    Returns:
        Dict with canonical_position_side, canonical_position_action,
        canonical_leg_price_cents, canonical_yes_delta_cc, and
        canonicalization_state ("TRUSTED_LIVE_V1" or "UNTRUSTED_RAW").
    """
    side = (execution_outcome_side or "").lower()
    action = (execution_action or "").lower()

    if side not in ("yes", "no") or action not in ("buy", "sell"):
        return {
            "canonical_position_side": None,
            "canonical_position_action": None,
            "canonical_leg_price_cents": None,
            "canonical_yes_delta_cc": None,
            "canonicalization_state": "UNTRUSTED_RAW",
        }

    # Use the stored leg prices if available.  The canonical leg price is the
    # price on the executed contract side; a missing opposite leg is not
    # synthesized via 100 - side_price.
    _yes = yes_price_cents
    _no = no_price_cents
    if execution_price_cents is not None:
        if _yes is None and side == "yes":
            _yes = execution_price_cents
        if _no is None and side == "no":
            _no = execution_price_cents

    # The canonical leg price is the price on the executed contract side.
    canonical_leg_price_cents = _yes if side == "yes" else _no

    # Signed YES exposure: positive for long YES, negative for long NO.
    canonical_yes_delta_cc: Optional[int] = None
    if quantity_cc:
        try:
            canonical_yes_delta_cc = yes_delta(action, side, int(quantity_cc))
        except Exception:
            canonical_yes_delta_cc = None

    # The held-side price is required for live position accounting.  If the
    # held side differs from the execution side and the exchange did not report
    # the held-side leg, the fill cannot safely contribute to cost basis/PnL.
    held_price_cents: Optional[float] = None
    if canonical_yes_delta_cc is not None:
        try:
            held_side, _ = from_signed_yes_exposure(canonical_yes_delta_cc)
            if held_side == "yes":
                held_price_cents = _yes
            elif held_side == "no":
                held_price_cents = _no
        except Exception:
            held_price_cents = None

    if held_price_cents is None:
        return {
            "canonical_position_side": side,
            "canonical_position_action": action,
            "canonical_leg_price_cents": canonical_leg_price_cents,
            "canonical_yes_delta_cc": canonical_yes_delta_cc,
            "canonicalization_state": "UNTRUSTED_RAW",
        }

    return {
        "canonical_position_side": side,
        "canonical_position_action": action,
        "canonical_leg_price_cents": canonical_leg_price_cents,
        "canonical_yes_delta_cc": canonical_yes_delta_cc,
        "canonicalization_state": "TRUSTED_LIVE_V1",
    }


@dataclass
class KalshiFill:
    """Canonical representation of a Kalshi fill/trade.

    All fields from Kalshi API preserved, plus MERID metadata.
    Primary key: fill_id (from Kalshi — never null for real fills)
    """
    # Kalshi core fields (from /portfolio/fills or WS)
    fill_id: str  # Kalshi's unique fill ID — THE primary key
    trade_id: Optional[str] = None  # May be same as fill_id or different
    order_id: Optional[str] = None  # Parent order ID
    market_id: str = ""  # Kalshi market ID (UUID) for position cache validation
    market_ticker: str = ""  # e.g., "KXBTC-25DEC-ABOVE-100000"
    exchange_index: Optional[int] = None  # Kalshi exchange shard index (e.g. 2 for crypto 15m)
    # 2026-08-12: `side` and `action` are the EXCHANGE'S raw execution report.
    # Local accounting must use `canonical_position_side`,
    # `canonical_position_action`, and `canonical_yes_delta_cc` because the
    # exchange `action` may reflect the taker/counterparty or the opposite leg.
    side: str = ""  # raw exchange outcome_side ("yes" or "no")
    action: str = ""  # raw exchange action ("buy" or "sell")
    count_fp: Decimal = Decimal("0")  # Exact fixed-point contract count
    quantity_cc: int = 0  # Integer centi-contracts; canonical for exposure math
    post_position_cc: Optional[int] = None  # Venue post-fill signed-YES position (centi-contracts), when reported
    yes_price_dollars: Optional[Decimal] = None  # Price if side=yes
    no_price_dollars: Optional[Decimal] = None  # Price if side=no
    fee_cost: Decimal = Decimal("0")  # Fee paid
    proceeds_dollars: Optional[Decimal] = None  # Net proceeds (price * count - fees)
    client_order_id: Optional[str] = None  # Our idempotency key
    client_tag: Optional[str] = None  # Idempotency/dedup key (often client_order_id)
    liquidity_role: Optional[str] = None  # "maker" or "taker"
    subaccount_number: Optional[int] = None
    created_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    # Idempotency and schema metadata (paper fills)
    idempotency_key: Optional[str] = None  # For replay-safety and dedupe
    canonical_hash_version: Optional[str] = None  # Schema version for hash evolution
    hash_preimage: Optional[str] = None  # Forensic debug: hash inputs

    # Raw preservation for debugging
    raw_payload: Optional[Dict[str, Any]] = None  # Original JSON from Kalshi

    # MERID metadata
    ingestion_source: str = ""  # "http_poller", "websocket", "backfill"
    ingested_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    agent_id: Optional[str] = None  # Which MERID agent generated the intent
    intent_id: Optional[str] = None  # Link to our intent record
    decision_trace_id: Optional[str] = None  # End-to-end audit: swarm → sizer → order
    # Phase 5.4: Raw logit for probability calibration
    raw_logit: Optional[float] = None  # Raw model logit for Platt scaling calibration

    # P1-9: Hedge Order Lifecycle Tracking
    fill_source: str = ""  # "alpha", "hedge", "manual" — distinguishes hedge fills
    hedge_reason: Optional[str] = None  # e.g., "cross_asset_SOL_to_BTC", "same_asset_same_horizon"
    hedge_pnl_cents: int = 0  # Separate PnL tracking for hedge positions
    related_alpha_fill_id: Optional[str] = None  # Links hedge to originating alpha position

    # Reconciliation tracking
    reconciled: bool = False  # Has been matched to position ledger
    reconciliation_ts: Optional[datetime] = None

    # Intent correlation tracking
    unmatched: bool = False  # True if this fill could not be durably correlatedto an intent
    unmatched_reason: Optional[str] = None  # Why correlation failed

    # ENTRY/EXIT CLASSIFICATION (CRITICAL 2026-08-09)
    # These fields are authoritative metadata from the originating OrderIntent.
    # A fill is an entry only when entry_or_exit == "entry" and reduce_only is False.
    is_exit: Optional[bool] = None  # None = classification unknown, True = exit, False = entry
    reduce_only: bool = False  # True if the originating order was reduce-only
    entry_or_exit: Optional[str] = None  # "entry" or "exit" as set on the originating intent

    # Slippage tracking (per-coin statistics)
    slippage_cents: Optional[int] = None  # Slippage in cents (actual - expected)
    expected_price_cents: Optional[int] = None  # Expected price at order time
    asset: Optional[str] = None  # Derived from ticker (BTC, ETH, SOL, XRP, DOGE)
    # CRITICAL FIX (2026-08-10): Durable entry-model provenance for exit attribution
    entry_signal_id: Optional[str] = None
    entry_model: Optional[str] = None
    entry_model_version: Optional[str] = None
    entry_model_probability: Optional[float] = None
    entry_market_probability: Optional[float] = None
    entry_edge: Optional[float] = None
    entry_book_snapshot_id: Optional[str] = None
    entry_execution_mode: Optional[str] = None

    # 2026-08-11: Signal economics and settlement telemetry persisted on every fill.
    # These fields survive replay and let post-trade analysis use the same assumptions
    # as the signal that produced the trade.
    all_in_cost_cents: Optional[float] = None
    ev_net_cents: Optional[float] = None
    fee_cents: Optional[float] = None
    slippage_cents: Optional[int] = None
    time_to_expiry_seconds: Optional[float] = None
    settlement_input_price: Optional[float] = None
    cf_rti_basis: Optional[float] = None
    is_counter_trend: bool = False
    thesis_side: Optional[str] = None

    # CANONICAL EXECUTION/EXPOSURE FIELDS (2026-08-12)
    # These separate the exchange's execution report from the agent's canonical
    # exposure so side-inversion bugs can be diagnosed and so downstream consumers
    # have a single signed-YES delta to apply.
    execution_outcome_side: Optional[str] = None  # exchange's reported outcome_side (yes/no)
    execution_action: Optional[str] = None        # exchange's reported action (buy/sell)
    execution_price_cents: Optional[float] = None   # price in cents for execution_outcome_side
    canonical_position_side: Optional[str] = None # MERID canonical outcome side (yes/no)
    canonical_position_action: Optional[str] = None  # MERID canonical order action (buy/sell)
    canonical_leg_price_cents: Optional[float] = None  # price in cents for canonical_position_side
    canonical_yes_delta_cc: Optional[int] = None  # signed YES centi-contract delta from canonical action/side
    # 2026-08-13: Schema/canonicalization provenance for migration safety.
    ledger_schema_version: int = 0                # durable schema version when this fill was written
    canonicalization_version: int = 0             # canonicalization logic version
    canonicalization_state: Optional[str] = None  # "TRUSTED_LIVE_V1", "TRUSTED_BACKFILLED_V1", "UNTRUSTED_LEGACY", "UNTRUSTED_RAW"
    intent_target_side: Optional[str] = None      # expected execution outcome side from the recorded OrderIntent
    intent_action: Optional[str] = None           # expected execution action from the recorded OrderIntent
    intent_yes_delta_cc: Optional[int] = None     # signed YES centi-contract delta implied by intent
    execution_yes_delta_cc: Optional[int] = None  # signed YES centi-contract delta implied by execution
    side_conflict: bool = False                   # True when execution side label disagrees with intent side
    side_conflict_reason: Optional[str] = None
    exposure_mismatch: bool = False               # True when signed-YES exposure diverges from intent

    # Strict mode tracking (production safety)
    derived_id: bool = False  # True if fill_id was synthesized (not from Kalshi)
    confirmed_by_rest: bool = False  # True if this fill was later confirmed by HTTP REST API

    # LIVE vs PAPER tracking (CRITICAL for bankroll reconciliation)
    is_live: Optional[bool] = None  # None means the live/paper provenance is unknown.
    # Note: is_live is determined at ingestion time based on process trade mode
    # In strict mode, live trades MUST have derived_id=False (real Kalshi fill ID)

    # 2026-08-26: Authoritative intent/position-effect/economic-side provenance.
    # These are derived from the canonical side/action and absolute position
    # change so audit joins can distinguish entry, exit, and partial reduce.
    intent: Optional[str] = None  # OPEN, CLOSE, REDUCE, CANCEL_REPLACE
    position_effect: Optional[str] = None  # OPEN or CLOSE
    economic_side: Optional[str] = None  # YES or NO

    # 2026-08-29: Hash of the resolved live config at the time of this fill.
    # Fills are immutable audit records; the config hash links them to the
    # safety policy that was in effect when they were ingested.
    config_hash: Optional[str] = None

    # 2026-10-01: policy epoch the fill was ingested under — separates
    # current-build evidence from legacy evidence for the conditional
    # adverse-selection estimator and streak throttle.
    policy_epoch: Optional[str] = None

    def __post_init__(self) -> None:
        """Fail-closed defaults for trust and canonical quantity.

        - A fill constructed without an explicit ``canonicalization_state`` is
          treated as ``UNTRUSTED_RAW`` and cannot mutate live positions.
        - A fill without a ``canonicalization_version`` is promoted to the
          current schema version, except for legacy DB rows explicitly marked
          ``UNTRUSTED_LEGACY`` (version 0 is a migration marker there).
        - ``quantity_cc`` is derived exactly from ``count_fp`` when the caller
          did not provide it, preserving fractional centi-contracts.
        """
        # Canonical centi-contracts from fixed-point contract count.
        if self.quantity_cc == 0 and self.count_fp and self.count_fp > 0:
            try:
                self.quantity_cc = int(self.count_fp * Decimal("100"))
            except Exception:
                pass

        # Fail-closed: no trust state means untrusted.
        if self.canonicalization_state is None:
            self.canonicalization_state = "UNTRUSTED_RAW"

        # Explicit version for newly generated fills; preserve 0 for legacy rows.
        if self.canonicalization_version == 0 and self.canonicalization_state != "UNTRUSTED_LEGACY":
            self.canonicalization_version = CANONICALIZATION_VERSION

        # Attach the resolved live config hash for audit.  Fills created before
        # resolution (e.g. in tests or replay) are allowed to remain None.
        if self.config_hash is None:
            try:
                from merid.config.live_config import get_resolved_live_config

                resolved = get_resolved_live_config(allow_unresolved=True)
                if resolved.resolved:
                    self.config_hash = resolved.config_hash
            except Exception:
                pass

        # Derive immutable intent/position-effect/economic-side provenance for
        # downstream audit joins.  is_exit is authoritative when set by the
        # originating OrderIntent; economic_side is the held outcome side derived
        # from the signed-YES delta.
        if self.economic_side is None:
            if self.canonical_yes_delta_cc is not None:
                try:
                    _held, _ = from_signed_yes_exposure(self.canonical_yes_delta_cc)
                    self.economic_side = _held.upper() if _held in ("yes", "no") else "NO"
                except Exception:
                    self.economic_side = "NO"
            elif self.canonical_position_side in ("yes", "no"):
                # canonical_position_side is the traded leg, not the exposure
                # direction: a SELL of NO contributes +YES exposure.  Without
                # a signed delta the economic side is the leg for buys and the
                # complement for sells.
                if (self.canonical_position_action or "").lower() == "sell":
                    self.economic_side = (
                        "YES" if self.canonical_position_side == "no" else "NO"
                    )
                else:
                    self.economic_side = self.canonical_position_side.upper()
            else:
                self.economic_side = "NO"
        if self.is_exit is False:
            self.position_effect = "OPEN"
            self.intent = "OPEN"
        elif self.is_exit is True:
            self.position_effect = "CLOSE"
            # We do not have the remaining open quantity here; default to CLOSE
            # and let partial-exit attribution refine via position tracking.
            self.intent = "CLOSE"

    def resolved_asset(self) -> Optional[str]:
        """Crypto asset code (BTC, ETH, …) from market ticker via canonical prefix map."""
        if not self.market_ticker:
            return None
        try:
            from config.kalshi_crypto_config import kalshi_ticker_to_asset
            return kalshi_ticker_to_asset(self.market_ticker)
        except Exception:
            return None

    def is_incomplete(self) -> bool:
        """True when size or price is missing/zero — UI should show placeholder, not fake zeros."""
        if self.quantity_cc <= 0:
            return True
        if self.price_cents <= 0:
            return True
        return False

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dict for API responses."""
        d = asdict(self)
        # Convert Decimal to float for JSON serialization
        for key in ["yes_price_dollars", "no_price_dollars", "fee_cost", "proceeds_dollars"]:
            if d.get(key) is not None:
                d[key] = float(d[key])
        # Convert datetime to ISO string
        for key in ["created_time", "ingested_at", "reconciliation_ts"]:
            if d.get(key) is not None:
                d[key] = d[key].isoformat() if isinstance(d[key], datetime) else d[key]
        # raw_payload may contain Decimals from the Kalshi response; make it JSON-safe
        if d.get("raw_payload") is not None:
            d["raw_payload"] = _deep_json_safe(d["raw_payload"])
        # is_live is already bool, no conversion needed
        return d

    @property
    def price_cents(self) -> float:
        """Get price in cents (0-100) for unified handling.

        Prefers the explicit canonical_leg_price_cents when set by _parse_fill.
        Uses canonical_position_side (falling back to side) to select the leg.
        A missing leg is never synthesized via 100 - other_side, and the wrong
        leg is never used when the side is known.
        """
        if self.canonical_leg_price_cents is not None:
            return self.canonical_leg_price_cents

        _side = self.canonical_position_side or self.side
        if _side == "yes" and self.yes_price_dollars is not None:
            cents = _safe_price_to_cents(self.yes_price_dollars)
            if cents is not None:
                return cents
        if _side == "no" and self.no_price_dollars is not None:
            cents = _safe_price_to_cents(self.no_price_dollars)
            if cents is not None:
                return cents
        # Legacy / WS: side not known and only one leg reported — use it.
        if _side not in ("yes", "no"):
            if self.yes_price_dollars is not None:
                cents = _safe_price_to_cents(self.yes_price_dollars)
                if cents is not None:
                    return cents
            if self.no_price_dollars is not None:
                cents = _safe_price_to_cents(self.no_price_dollars)
                if cents is not None:
                    return cents
        return 0

    @property
    def fee_cost_cents(self) -> int:
        """Actual fee paid in integer cents, rounded half-up (legacy display)."""
        return fee_dollars_to_cents(self.fee_cost)

    @property
    def fee_cost_cents_exact(self) -> Decimal:
        """Actual fee paid in exact fractional cents for cash/PnL accounting."""
        return fee_dollars_to_cents_exact(self.fee_cost)

    @property
    def fee_per_contract_cents(self) -> Decimal:
        """Actual fee per whole contract in exact fractional cents."""
        if self.count_fp and self.count_fp > 0:
            return self.fee_cost_cents_exact / self.count_fp
        return Decimal("0")

    @property
    def net_price_cents(self) -> Decimal:
        """Gross execution price adjusted for fee per contract.

        For a BUY, the all-in cost is price + fee.  For a SELL, the proceeds
        are price - fee.  The sign convention is the same as the price itself:
        positive in both cases, with the fee already backing out of the realized
        PnL in ``proceeds_dollars``.
        """
        gross = Decimal(str(self.price_cents))
        if self.canonical_position_action == "buy":
            return gross + self.fee_per_contract_cents
        if self.canonical_position_action == "sell":
            return gross - self.fee_per_contract_cents
        return gross

    @property
    def notional_usd(self) -> Decimal:
        """Calculate notional value (count * canonical side price)."""
        _side = self.canonical_position_side or self.side
        price = self.yes_price_dollars if _side == "yes" else self.no_price_dollars
        if price is None:
            return Decimal("0")
        return Decimal(str(self.count_fp)) * price

    def position_side_price_cents(self) -> Optional[float]:
        """Return the price in the position's own outcome space (the held side).

        For a long YES position this is the YES-leg price; for a long NO
        position it is the NO-leg price.  This lets counterparty-equivalent
        fills (e.g. SELL_NO vs BUY_YES) be compared on a single price axis.

        The stored yes/no per-leg labels may be swapped; we use the canonical
        execution-side price to orient them.  No missing leg is synthesized
        via 100 - other_side.
        """
        yes_cents = _safe_price_to_cents(self.yes_price_dollars)
        no_cents = _safe_price_to_cents(self.no_price_dollars)

        # 2026-09-01: use the held (economic) side, not the raw execution side.
        # A sell of NO is long YES, so the held side is YES and we need the YES-leg
        # price, not the NO execution price.
        held_side = (self.economic_side or self.canonical_position_side or "").lower()
        exec_side = (self.canonical_position_side or self.side or "").lower()
        canon = self.canonical_leg_price_cents

        if yes_cents is not None and no_cents is not None and canon is not None and exec_side in ("yes", "no"):
            # Orient the two stored legs.  The canonical leg is the execution price.
            if exec_side == "yes":
                if abs(yes_cents - canon) <= 1:
                    actual_yes, actual_no = yes_cents, no_cents
                elif abs(no_cents - canon) <= 1:
                    actual_yes, actual_no = no_cents, yes_cents
                else:
                    actual_yes, actual_no = yes_cents, no_cents
            else:  # exec_side == "no"
                if abs(no_cents - canon) <= 1:
                    actual_yes, actual_no = yes_cents, no_cents
                elif abs(yes_cents - canon) <= 1:
                    actual_yes, actual_no = no_cents, yes_cents
                else:
                    actual_yes, actual_no = yes_cents, no_cents
            return actual_yes if held_side == "yes" else actual_no

        if held_side == "yes" and yes_cents is not None:
            return yes_cents
        if held_side == "no" and no_cents is not None:
            return no_cents

        # No held-side leg price and no execution-side match: do not synthesize
        # or fall back to a potentially wrong-side execution price.
        return None


@dataclass
class CanonicalFillsView:
    """Result of ``KalshiFillsLedger.get_canonical_fills()``.

    ``authoritative`` rows are the only fills allowed to move cash or signed
    exposure in risk, P&L, allocation, dashboard, and audit consumers.
    ``provisional`` rows are unconfirmed router mirrors; ``excluded`` rows are
    superseded mirrors and duplicate ``trade_id`` rows (never counted).
    """
    authoritative: List["KalshiFill"]
    provisional: List["KalshiFill"]
    excluded: List["KalshiFill"]

    @property
    def unresolved_count(self) -> int:
        return len(self.provisional)


@dataclass
class OrderIntent:
    """Record of an order intent before it becomes a fill.

    NOTE: This is NOT a duplicate of order_router.OrderIntent.
    - order_router.OrderIntent: Used for routing orders through risk checks and execution
    - fills_ledger.OrderIntent: Used for tracking fill history and reconciliation

    These serve different purposes and have different fields. Do not consolidate.
    """
    intent_id: str  # Our internal ID
    ticker: str  # Renamed from market_ticker to match order_router.OrderIntent
    side: str  # "yes" or "no"
    action: str  # "buy" or "sell"
    count: int  # Total intended count
    price_cents: int
    client_order_id: str = ""  # The client_order_id we place on the wire (may equal intent_id)
    client_tag: Optional[str] = None  # Idempotency/dedup key; often the Kalshi wire client_order_id
    agent_id: Optional[str] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    status: str = "pending"  # pending, submitted, filled, cancelled, rejected
    order_id: Optional[str] = None  # Kalshi order ID once submitted
    fill_ids: List[str] = field(default_factory=list)  # Linked fills
    last_update: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    # BUG-6 FIX: Partial fill tracking
    # Track filled quantity to handle partial fills correctly
    filled_count: int = 0  # Total contracts filled so far

    # Sizing context for TRADE-TRACE observability
    # Links fill back to original edge/sizing decision
    edgepct: float = 0.0
    netedgecents: float = 0.0
    band: str = ""
    regime: str = ""
    size_contracts: int = 0
    notional_usd: float = 0.0

    # Phase 5.4: Raw logit for probability calibration
    raw_logit: Optional[float] = None  # Raw model logit for Platt scaling calibration

    # INTENT VERIFICATION: Hash chain for signal-to-intent-to-execution audit trail
    source_signal_id: Optional[str] = None  # Signal ID from AgentSignal/SignalSnapshot
    source_signal_hash: Optional[str] = None  # Hash of original signal from SignalSnapshot
    intent_hash: Optional[str] = None  # Deterministic hash over intent's core executable fields
    broker_order_id: Optional[str] = None  # Kalshi order ID for reconciliation
    execution_report_hash: Optional[str] = None  # Hash of execution report from venue
    # CRITICAL FIX (2026-08-10): Durable entry-model provenance for exit attribution
    entry_signal_id: Optional[str] = None
    entry_model: Optional[str] = None
    entry_model_version: Optional[str] = None
    entry_model_probability: Optional[float] = None
    entry_market_probability: Optional[float] = None
    entry_edge: Optional[float] = None
    entry_book_snapshot_id: Optional[str] = None
    entry_execution_mode: Optional[str] = None

    # Liquidity and fee tracking for fill reconciliation
    liquidity_role: Optional[str] = None  # "maker" or "taker"
    expected_fee_role: Optional[str] = None  # Expected fee role
    estimated_fee_cents: Optional[float] = None  # Exact fractional TOTAL-order fee estimate in cents (telemetry/reconciliation; not per-contract sizing economics)
    snapshot_age_ms: float = 0.0  # Age of signal snapshot in milliseconds
    # CRITICAL FIX (2026-07-29): Metadata dict for alpha-hedge pairing and other tracking
    metadata: Optional[Dict[str, Any]] = None

    # ENTRY/EXIT DIRECTION CONTRACT (CRITICAL 2026-08-09)
    # Must be persisted before the order is sent so fills can be authoritatively
    # classified on every ingestion path (WebSocket, HTTP poller, backfill, replay).
    entry_or_exit: Optional[str] = None  # "entry" or "exit"
    reduce_only: bool = False  # True for reduce-only / exit orders

    # Canonical side/action as placed on the wire. These are immutable once recorded
    # and are the reference for cross-leg canonicalization (e.g. SELL_YES == BUY_NO).
    original_side: Optional[str] = None  # Kalshi-format side: BUY_YES, SELL_YES, BUY_NO, SELL_NO
    original_action: Optional[str] = None  # "buy" or "sell"

    # 2026-08-11: Single-source-of-truth economics and settlement telemetry.
    # Carried from the signal through sizing into the fill for post-trade attribution.
    all_in_cost_cents: Optional[float] = None
    ev_net_cents: Optional[float] = None
    fee_cents: Optional[float] = None
    slippage_cents: Optional[int] = None
    time_to_expiry_seconds: Optional[float] = None
    settlement_input_price: Optional[float] = None
    cf_rti_basis: Optional[float] = None
    is_counter_trend: bool = False
    thesis_side: Optional[str] = None

    # 2026-08-26: Decision audit provenance (exact fill ↔ decision linkage)
    decision_id: Optional[str] = None
    decision_trace_id: Optional[str] = None

    # 2026-08-26: Authoritative intent/position-effect/economic-side provenance.
    # Stored on the intent before order submission so every fill inherits them.
    intent: Optional[str] = None  # OPEN, CLOSE, REDUCE, CANCEL_REPLACE
    position_effect: Optional[str] = None  # OPEN or CLOSE
    economic_side: Optional[str] = None  # YES or NO

    def __post_init__(self) -> None:
        """Derive authoritative provenance fields from the canonical side/action
        and the entry/exit metadata.  Callers may override explicitly."""
        if self.original_side is None and self.side:
            self.original_side = self.side

        _can_side: Optional[str] = None
        _can_action: Optional[str] = None
        try:
            _can_side, _can_action = parse_kalshi_side((self.original_side or "").upper())
        except Exception:
            _can_side = self.side.lower() if self.side else None
            _can_action = self.action.lower() if self.action else None

        if self.economic_side is None:
            if _can_side in ("yes", "no") and _can_action in ("buy", "sell"):
                self.economic_side = (
                    "YES"
                    if (_can_side == "yes" and _can_action == "buy")
                    or (_can_side == "no" and _can_action == "sell")
                    else "NO"
                )
            else:
                self.economic_side = "NO"
        if self.position_effect is None:
            if self.entry_or_exit == "exit" or self.reduce_only:
                self.position_effect = "CLOSE"
            else:
                self.position_effect = "OPEN"
        if self.intent is None:
            if self.position_effect == "CLOSE":
                self.intent = "REDUCE" if self.reduce_only else "CLOSE"
            else:
                self.intent = "OPEN"

    def add_fill(self, fill_id: str, fill_count: Any) -> None:
        """Add a fill to this intent and update status.

        This handles partial fills by tracking the cumulative filled quantity.
        Status transitions from 'submitted' -> 'partially_filled' -> 'filled'.

        CRITICAL FIX: Prevent terminal state regression - once filled, cannot regress.
        CRITICAL FIX: Integrate order state machine for strict transition validation.

        Args:
            fill_id: The fill ID to add
            fill_count: Number of contracts in this fill
        """
        # CRITICAL FIX: Integrate order state machine for strict transition validation
        try:
            from merid.event_venues.kalshi.order_state_machine import get_order_state_machine, OrderState, TransitionResult
            state_machine = get_order_state_machine()

            # Map string status to OrderState enum
            status_map = {
                "pending": OrderState.NEW,
                "submitted": OrderState.SUBMITTED,
                "partially_filled": OrderState.PARTIALLY_FILLED,
                "filled": OrderState.FILLED,
                "cancelled": OrderState.CANCELLED,
                "rejected": OrderState.REJECTED
            }

            current_state = status_map.get(self.status, OrderState.NEW)

            # Determine target state based on fill completeness
            new_filled_count = self.filled_count + fill_count
            if new_filled_count >= self.count:
                target_state = OrderState.FILLED
            elif new_filled_count > 0:
                target_state = OrderState.PARTIALLY_FILLED
            else:
                target_state = current_state

            # Attempt state transition
            order_id = self.order_id or self.intent_id
            result = state_machine.attempt_transition(
                order_id=order_id,
                to_state=target_state,
                filled_qty=new_filled_count,
                context={"fill_id": fill_id, "intent_id": self.intent_id}
            )

            if result == TransitionResult.REJECTED:
                logger.error(
                    "[ORDER-STATE-MACHINE] State transition rejected for %s: %s → %s",
                    order_id, current_state.value, target_state.value
                )
                return  # Don't apply fill if transition rejected
            elif result == TransitionResult.LATE_FILL:
                logger.warning(
                    "[ORDER-STATE-MACHINE] Late fill detected for %s: fill_id=%s after terminal state",
                    order_id, fill_id
                )
                # Still apply fill but don't update state (keep terminal state)
        except Exception as sm_err:
            logger.debug("[ORDER-INTENT] Could not check state machine: %s", sm_err)

        # CRITICAL FIX (2026-08-01): Notify global_allocator BEFORE terminal state checks
        # This ensures pending orders are cleared even for terminal-state intents
        # Previously, terminal state checks returned early, skipping global_allocator notification
        # This caused pending orders to persist after fills occurred
        try:
            from merid.risk.profiles.global_allocator import get_global_allocator
            allocator = get_global_allocator()
            if allocator and self.ticker:
                # Extract asset from ticker (e.g., KXBTC15M-26JUL311830-30 -> BTC)
                import re
                asset = self.ticker.split("-")[0][2:] if self.ticker.startswith("KX") else "UNKNOWN"
                asset = re.sub(r'(15M|H1|D1|W1|1M|Y)$', '', asset)

                # Calculate fill notional using quantity_cc and Decimal arithmetic.
                fill_quantity_cc = int(Decimal(str(fill_count)) * Decimal("100")) if fill_count is not None else 0
                fill_notional = Decimal(fill_quantity_cc) * Decimal(str(self.price_cents)) / Decimal("10000")

                allocator.record_order_filled(asset, self.order_id or self.intent_id, fill_notional)
                logger.info(
                    "[FILLS-LEDGER] Notified global_allocator of fill: asset=%s order_id=%s notional=$%.2f fill_id=%s",
                    asset, self.order_id or self.intent_id, fill_notional, fill_id
                )
        except Exception as ga_err:
            logger.warning("[FILLS-LEDGER] Failed to notify global_allocator of fill: %s", ga_err)

        # CRITICAL FIX: Prevent terminal state regression
        if self.status == "filled":
            logger.warning(
                "[ORDER-INTENT-TERMINAL-REGRESSION] intent_id=%s client_order_id=%s status=filled - "
                "rejecting fill_id=%s fill_count=%d to prevent terminal state regression",
                self.intent_id, self.client_order_id, fill_id, fill_count
            )
            return
        if self.status == "cancelled":
            logger.warning(
                "[ORDER-INTENT-TERMINAL-REGRESSION] intent_id=%s client_order_id=%s status=cancelled - "
                "rejecting fill_id=%s fill_count=%d to prevent terminal state regression",
                self.intent_id, self.client_order_id, fill_id, fill_count
            )
            return
        if self.status == "rejected":
            logger.warning(
                "[ORDER-INTENT-TERMINAL-REGRESSION] intent_id=%s client_order_id=%s status=rejected - "
                "rejecting fill_id=%s fill_count=%d to prevent terminal state regression",
                self.intent_id, self.client_order_id, fill_id, fill_count
            )
            return

        if fill_id not in self.fill_ids:
            self.fill_ids.append(fill_id)
            self.filled_count += fill_count
            self.last_update = datetime.now(timezone.utc)

            # Update status based on fill completeness
            if self.filled_count >= self.count:
                self.status = "filled"
            elif self.filled_count > 0:
                self.status = "partially_filled"
            else:
                self.status = "pending"

    @property
    def remaining_count(self) -> int:
        """Number of contracts still to be filled."""
        return max(0, self.count - self.filled_count)

    @property
    def fill_progress_pct(self) -> float:
        """Percentage of the order that has been filled (0-100)."""
        if self.count == 0:
            return 0.0
        return min(100.0, (self.filled_count / self.count) * 100)


class SettlementProceedsWriteError(RuntimeError):
    """Settlement-proceeds DB write exhausted its retry budget.

    Raised by ``_settlement_proceeds_db_write`` so the async caller can
    propagate an explicit failure state instead of a silent zero-write.
    """


_SETTLEMENT_DB_EXECUTOR = None


def _settlement_db_executor():
    """Dedicated bounded executor for settlement-proceeds DB writes.

    2026-10-31 stall incident: ``record_settlement_proceeds`` ran sqlite
    connect/insert/commit plus retry ``time.sleep`` synchronously on the
    uvicorn event loop; under contention a single settlement blocked the
    loop for tens of seconds (cycle-hang dumps captured it sleeping in
    retry backoff).  All settlement DB work now runs on this single-worker
    executor — serialised, off the loop, one in-flight op per market via
    the caller's inflight map.
    """
    global _SETTLEMENT_DB_EXECUTOR
    if _SETTLEMENT_DB_EXECUTOR is None:
        from concurrent.futures import ThreadPoolExecutor

        _SETTLEMENT_DB_EXECUTOR = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="settlement-db"
        )
    return _SETTLEMENT_DB_EXECUTOR


class KalshiFillsLedger:
    """Canonical ledger for all Kalshi fills — dual ingestion, persistent storage.

    Usage:
        ledger = get_fills_ledger()

        # From HTTP poller
        await ledger.ingest_http_fills(fills_list)  # returns (count, new_fill_ids)

        # From WebSocket
        await ledger.ingest_ws_fill(fill_dict)

        # Query
        fills = ledger.get_fills(since=datetime.now(timezone.utc) - timedelta(hours=24))

        # Reconciliation
        status = await ledger.reconcile_with_kalshi_positions()
    """

    def __init__(self):
        if hasattr(self, '_initialized') and self._initialized:
            return

        self._initialized = True

        # TTL cache for summary(): the dashboard/risk endpoints call this on
        # every poll and each call scans every market in _fills_by_market with
        # strptime-based expiry parsing — ~0.5s+ of main-loop blocking per call
        # on this host (py-spy 2026-11-21).  A short TTL collapses repeated
        # calls into one compute; MERID_LEDGER_SUMMARY_CACHE_S=0 disables.
        self._summary_cache_lock = threading.Lock()
        self._summary_cache_ts = 0.0
        self._summary_cache_result: Optional[Dict[str, Any]] = None

        # In-memory cache: fill_id -> KalshiFill
        self._fills: Dict[str, KalshiFill] = {}

        # Order intents: intent_id -> OrderIntent
        self._intents: Dict[str, OrderIntent] = {}

        # Index order_id -> intent_id so fills without client_order_id can still
        # be resolved to their originating intent for canonical side/action.
        self._intents_by_order_id: Dict[str, str] = {}

        # Index client_order_id -> intent_id.  Kalshi echoes the client_order_id
        # placed on the wire, which may differ from our internal intent_id.
        self._intents_by_client_order_id: Dict[str, str] = {}

        # Durable lightweight intent index.  Survives full-intent pruning so that
        # fills arriving via HTTP after the in-memory OrderIntent is evicted can
        # still be classified (entry/exit/side/action) and matched to an order_id.
        self._durable_intent_index: Dict[str, Dict[str, Any]] = {}
        # TEST-ISOLATION: env-overridable so tests can redirect writes away
        # from the production data/ directory (same pattern as MERID_FILLS_DB_PATH).
        self._durable_index_path = durable_state_path(
            "MERID_FILLS_INTENT_INDEX_PATH", "kalshi_fills_intent_index.json"
        )
        self._load_durable_intent_index()

        # Pending orders: recently submitted but not-yet-persisted intents.
        # Used by the circuit breaker to avoid race-condition halts.
        self._pending_orders: Dict[str, Dict[str, Any]] = {}
        self._pending_order_ttl_seconds: float = 30.0

        # Fill IDs that could not be durably correlated to an intent.
        # These are applied for canonical exposure but never attached to bracket/exit policy.
        self._unmatched_fill_ids: Set[str] = set()

        # 2026-08-13: Tickers with at least one UNTRUSTED_LEGACY fill that must be
        # reconciled against a fresh exchange REST snapshot before live entry.
        self._untrusted_legacy_tickers: Set[str] = set()

        # Index by order_id for quick lookup
        self._fills_by_order: Dict[str, List[str]] = {}  # order_id -> [fill_id, ...]
        # Canonical execution dedupe key -> primary fill_id.  Kalshi's unique
        # execution identifier is trade_id; WS rows often use that trade_id as
        # their local fill_id while the later REST row carries a distinct
        # fill_id.  Without this index the REST/WS pair became two rows and the
        # fill bus could apply one economic execution twice to the position cache.
        self._fills_by_trade: Dict[str, str] = {}

        # 2026-08-27: Track provisional live-router fills by exchange order_id so
        # the authoritative HTTP/WS fill can promote them without double-applying
        # state.  Key: order_id, value: provisional fill_id.
        self._live_router_fill_ids: Dict[str, str] = {}
        # CANONICAL-VIEW (P4): mirror rows removed from the authoritative
        # population are retained here for coverage/telemetry — never
        # DB-deleted.  Lets get_market_accounting_coverage distinguish
        # "verified flat" from "flat because evidence was excluded".
        self._superseded_mirror_fills: Dict[str, KalshiFill] = {}

        # Provisional live-router fill_ids that were promoted in memory but may
        # still exist as durable rows.  The next persistence flush deletes them
        # so a replay cannot double-apply the same economic fill.
        self._stale_live_router_db_ids: Set[str] = set()

        # Index by market for position reconstruction
        self._fills_by_market: Dict[str, List[str]] = {}  # ticker -> [fill_id, ...]

        # Reconciliation state
        self._last_reconciliation: Optional[datetime] = None
        self._reconciliation_status = ReconciliationStatus.UNKNOWN
        self._reconciliation_issues: List[Dict[str, Any]] = []

        # Stats
        self._http_ingested = 0
        self._ws_ingested = 0
        self._duplicates_dropped = 0

        # PostgreSQL connection pool (replaces SQLite)
        self._postgres_pool: Optional[asyncpg.Pool] = None
        self._use_postgres = POSTGRES_AVAILABLE and os.getenv("POSTGRES_PASSWORD")
        if _postgres_required() and not self._use_postgres:
            raise RuntimeError(
                "MERID_POSTGRES_REQUIRED is set but PostgreSQL is not configured "
                "(asyncpg unavailable or POSTGRES_PASSWORD missing)"
            )

        # Fallback to SQLite if PostgreSQL not available
        # TEST-ISOLATION FIX (2026-07-19): Path is env-overridable so tests can
        # redirect writes away from the production database.
        self._db_path = str(durable_state_path("MERID_FILLS_DB_PATH", "kalshi_fills.db"))

        # TEST-ISOLATION GUARD (2026-10-09): fail fast at construction too —
        # the same check in _init_db guards the write path, but a test that
        # points the ledger at the production DB must not get that far.
        if os.environ.get("MERID_ENV") == "testing" and not self._use_postgres:
            _repo_data = (
                Path(__file__).resolve().parents[3] / "data"
            ).resolve()
            _resolved = Path(self._db_path).resolve()
            if _resolved == _repo_data / "kalshi_fills.db" or _repo_data in _resolved.parents:
                raise RuntimeError(
                    "MERID_ENV=testing but MERID_FILLS_DB_PATH resolves to the "
                    f"production data dir: {_resolved}. Set MERID_FILLS_DB_PATH "
                    "to a per-test temp path."
                )

        # Async queue for single-writer pattern (prevents DB lock contention)
        # EVENT-LOOP-FIX: Lazy-initialize to avoid binding to wrong event loop
        self._persist_queue: Optional[asyncio.Queue[Optional[KalshiFill]]] = None
        self._writer_task: Optional[asyncio.Task] = None
        self._shutdown_event: Optional[asyncio.Event] = None

        # Lock for thread safety (protects all dict mutations)
        # EVENT-LOOP-FIX: Lazy-initialize to avoid binding to wrong event loop
        self._mutex: Optional[asyncio.Lock] = None

        # Initialize DB with WAL mode on first use
        self._db_initialized = False

        # 2026-08-13: Migration/reload summary for the canonicalization migration.
        self._last_migration_summary: Dict[str, Any] = {}

        # Load persisted fills on startup
        self._loaded_count = 0
        self._load_complete = False
        self._last_load_error: Optional[str] = None
        # In-flight DB restore task shared by ensure_loaded() and the poller's
        # background restore so concurrent callers await ONE load instead of
        # racing two interleaved load_from_db() passes over self._fills.
        self._load_task: Optional["asyncio.Task"] = None

        # DEFENSIVE-FIX-001: Circuit breaker and error tracking
        self._schema_error_count: int = 0
        self._schema_error_window_start: Optional[datetime] = None
        self._circuit_open: bool = False
        self._circuit_reason: Optional[str] = None
        self._circuit_opened_at: Optional[datetime] = None
        self._fills_dropped_count: int = 0

        # DEFENSIVE-FIX-002: Rate-limited logging state
        self._last_schema_error_log: Optional[datetime] = None
        self._schema_error_log_count: int = 0

        # DEFENSIVE-FIX-003: Dead Letter Queue (DLQ) for failed fills
        self._dlq_db_path = str(durable_state_path(
            "MERID_FILLS_DLQ_DB_PATH", "kalshi_fills_dlq.db"
        ))
        self._dlq_buffer: List[Dict[str, Any]] = []
        self._dlq_buffer_max = 50  # Flush buffer at this size

        # Proceeds-repair deferral for bulk ingest/restore.  During a batch load
        # every _index_fill would otherwise trigger a market-wide repair pass
        # (O(n^2) passes over self._fills) and emit transient-corrected warnings
        # as expected proceeds oscillate while the fill set grows.  While
        # deferred, markets are marked dirty and repaired exactly once when the
        # batch drains — the values land final-correct in a single pass.
        self._defer_proceeds_repair: bool = False
        self._proceeds_repair_dirty: set = set()
        self._proceeds_repair_defer_since: float = 0.0

        # Task 4: PnL tracker integration for hedge fill callbacks
        self._pnl_tracker: Optional["HedgePnLTracker"] = None

        # Task 7: Persistence manager for auto-save triggers
        self._persistence_manager: Optional["HedgePersistenceManager"] = None
        self._auto_save_interval_minutes = int(os.getenv("MERID_HEDGE_AUTO_SAVE_MINUTES", "5"))
        self._last_auto_save: Optional[datetime] = None

        # EOD snapshot storage for daily unrealized PnL change calculation
        # Key: account_id -> EODSnapshot
        self._eod_snapshots: Dict[str, EODSnapshot] = {}
        self._last_eod_snapshot_date: Optional[str] = None  # Track last EOD snapshot date

        # Session-based PnL tracking
        self._last_session_start_date: Optional[str] = None
        self._session_realized_pnl: Decimal = Decimal("0")
        self._session_unrealized_pnl: Decimal = Decimal("0")
        self._cumulative_realized_pnl: Decimal = Decimal("0")
        self._open_positions: Dict[str, Dict[str, Any]] = {}  # instrument_key -> position state
        self._processed_fill_ids: Set[str] = set()

        # Load session metadata on startup
        self._load_session_metadata()

        logger.info("KalshiFillsLedger initialized")

    def is_durable_persistence_available(self) -> bool:
        """Return True when live fills can be durably persisted.

        PostgreSQL is preferred, but SQLite is an acceptable fallback when
        MERID_POSTGRES_REQUIRED is not set (the constructor already raises if
        PostgreSQL is required but unavailable). A durable ledger is available
        once the backing DB schema is initialized and, for PostgreSQL, a pool
        exists.
        """
        if self._use_postgres:
            return self._db_initialized and self._postgres_pool is not None
        return self._db_initialized

    def _ensure_persist_queue(self) -> asyncio.Queue[Optional[KalshiFill]]:
        """Lazy-initialize the persist queue in the current event loop."""
        if self._persist_queue is None:
            self._persist_queue = asyncio.Queue(maxsize=10000)
        return self._persist_queue

    def _ensure_shutdown_event(self) -> asyncio.Event:
        """Lazy-initialize the shutdown event in the current event loop."""
        if self._shutdown_event is None:
            self._shutdown_event = asyncio.Event()
        return self._shutdown_event

    def _ensure_mutex(self) -> asyncio.Lock:
        """Lazy-initialize the mutex in the current event loop."""
        if self._mutex is None:
            self._mutex = asyncio.Lock()
        return self._mutex

    def _classify_error(self, error: Exception) -> tuple[str, bool]:
        """Classify error as permanent (no retry) or transient (retry ok).

        Returns:
            Tuple of (error_category: str, is_permanent: bool)
        """
        error_str = str(error).lower()
        error_type = type(error).__name__

        # Permanent errors - retrying will never succeed
        permanent_markers = [
            "no column named",
            "table .* has no column",
            "constraint failed",
            "foreign key constraint",
            "datatype mismatch",
            "syntax error",
            "table not found",
            "no such table",
        ]
        for marker in permanent_markers:
            if marker in error_str:
                return ("schema_permanent", True)

        # Connection errors - may succeed on retry
        transient_markers = [
            "database is locked",
            "busy",
            "timeout",
            "unable to open",
            "disk i/o error",
            "connection",
        ]
        for marker in transient_markers:
            if marker in error_str:
                return ("transient", False)

        # Default: unknown errors treated as transient (safer to retry once)
        return ("unknown", False)

    def _should_log_schema_error(self) -> bool:
        """Rate-limit schema error logging to prevent log spam."""
        now = datetime.now(timezone.utc)

        if self._last_schema_error_log is None:
            self._last_schema_error_log = now
            self._schema_error_log_count = 1
            return True

        # Reset counter every 60 seconds
        if (now - self._last_schema_error_log).total_seconds() > 60:
            self._last_schema_error_log = now
            self._schema_error_log_count = 0
            return True

        # Allow first 5 errors per minute, then suppress
        self._schema_error_log_count += 1
        return self._schema_error_log_count <= 5

    def _check_circuit_breaker(self, error: Exception) -> bool:
        """Check and update circuit breaker state. Returns True if circuit should open."""
        category, is_permanent = self._classify_error(error)

        if not is_permanent:
            return False

        now = datetime.now(timezone.utc)

        # Initialize window if needed
        if self._schema_error_window_start is None:
            self._schema_error_window_start = now
            self._schema_error_count = 1
            return False

        # Reset window after 60 seconds
        if (now - self._schema_error_window_start).total_seconds() > 60:
            self._schema_error_window_start = now
            self._schema_error_count = 1
            return False

        # Increment error count
        self._schema_error_count += 1

        # Open circuit after 10 permanent errors in 60 seconds
        if self._schema_error_count >= 10 and not self._circuit_open:
            self._circuit_open = True
            self._circuit_reason = f"{category}: {str(error)[:100]}"
            self._circuit_opened_at = now
            logger.error(
                "CIRCUIT BREAKER OPEN: kalshi_fills persistence halted due to repeated errors. "
                "Reason: %s. Fills will be queued to DLQ until circuit resets.",
                self._circuit_reason
            )
            return True

        return False

    async def _write_to_dlq(self, fill: KalshiFill, error: Exception, category: str) -> None:
        """Write failed fill to Dead Letter Queue for later replay."""
        try:
            import aiosqlite

            record = {
                "fill_id": fill.fill_id,
                "error_type": type(error).__name__,
                "error_category": category,
                "error_message": str(error)[:500],
                "market_ticker": fill.market_ticker,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "fill_json": json.dumps(fill.to_dict(), default=_json_default) if hasattr(fill, 'to_dict') else str(fill),
            }

            self._dlq_buffer.append(record)

            # Flush buffer if full
            if len(self._dlq_buffer) >= self._dlq_buffer_max:
                await self._flush_dlq_buffer()

        except Exception as dlq_error:
            # Last resort - log but don't fail
            logger.error(f"Failed to write to DLQ: {dlq_error} (original error: {error})")

    async def _flush_dlq_buffer(self) -> None:
        """Flush buffered DLQ records to SQLite."""
        if not self._dlq_buffer:
            return

        try:
            import aiosqlite
            import os

            os.makedirs(os.path.dirname(self._dlq_db_path) if os.path.dirname(self._dlq_db_path) else ".", exist_ok=True)

            async with aiosqlite.connect(self._dlq_db_path) as db:
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS failed_fills (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        fill_id TEXT,
                        error_type TEXT,
                        error_category TEXT,
                        error_message TEXT,
                        market_ticker TEXT,
                        timestamp TEXT,
                        fill_json TEXT,
                        replayed INTEGER DEFAULT 0
                    )
                """)

                records = [
                    (r["fill_id"], r["error_type"], r["error_category"],
                     r["error_message"], r["market_ticker"], r["timestamp"], r["fill_json"])
                    for r in self._dlq_buffer
                ]

                await db.executemany("""
                    INSERT INTO failed_fills
                    (fill_id, error_type, error_category, error_message, market_ticker, timestamp, fill_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, records)
                await db.commit()

            flushed = len(self._dlq_buffer)
            self._dlq_buffer.clear()
            logger.info(f"DLQ flush complete: {flushed} records written")

        except Exception as e:
            logger.error(f"Failed to flush DLQ buffer: {e}")

    async def reset_circuit_breaker(self) -> Dict[str, Any]:
        """Manual reset of circuit breaker and replay eligible DLQ fills.

        Call this after schema migration is applied.
        """
        was_open = self._circuit_open

        # Reset circuit state
        self._circuit_open = False
        self._circuit_reason = None
        self._circuit_opened_at = None
        self._schema_error_count = 0
        self._schema_error_window_start = None

        # Flush any pending DLQ records
        await self._flush_dlq_buffer()

        # Replay eligible fills
        replayed = await self._replay_dlq_fills()

        result = {
            "circuit_was_open": was_open,
            "circuit_now_closed": True,
            "dlq_replayed_count": replayed,
            "fills_dropped_total": self._fills_dropped_count,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

        if was_open:
            logger.info(f"Circuit breaker manually reset: {result}")

        return result

    async def _replay_dlq_fills(self) -> int:
        """Replay fills from DLQ that failed due to schema errors."""
        try:
            import aiosqlite

            replayed = 0
            async with aiosqlite.connect(self._dlq_db_path) as db:
                db.row_factory = aiosqlite.Row

                # Get failed fills that haven't been replayed
                async with db.execute("""
                    SELECT * FROM failed_fills
                    WHERE replayed = 0
                    AND error_category = 'schema_permanent'
                    ORDER BY timestamp ASC
                    LIMIT 1000
                """) as cursor:
                    rows = await cursor.fetchall()

                    for row in rows:
                        try:
                            fill_id = row["fill_id"]
                            fill_json = row["fill_json"]

                            # Parse the fill JSON and re-insert
                            fill_data = json.loads(fill_json)

                            # Check if already in memory
                            if fill_id in self._fills:
                                # Already have it - mark as replayed
                                replayed += 1
                                continue

                            # Re-parse and add to ledger
                            fill = self._parse_fill(fill_data, "dlq_replay")
                            if fill and fill.fill_id:
                                mutex = self._ensure_mutex()
                                async with mutex:
                                    self._fills[fill.fill_id] = fill
                                    self._index_fill(fill)
                                replayed += 1

                        except Exception as replay_error:
                            logger.warning(f"Failed to replay fill {fill_id}: {replay_error}")

                # Mark replayed records
                if replayed > 0:
                    await db.execute("""
                        UPDATE failed_fills
                        SET replayed = 1
                        WHERE replayed = 0
                        AND error_category = 'schema_permanent'
                    """)
                    await db.commit()

            if replayed > 0:
                logger.info(f"Replayed {replayed} fills from DLQ")
                # Trigger persistence
                await self._persist()

            return replayed

        except Exception as e:
            logger.error(f"Failed to replay DLQ fills: {e}")
            return 0

    async def get_dlq_status(self) -> Dict[str, Any]:
        """Get status of the dead letter queue."""
        try:
            import aiosqlite

            await self._flush_dlq_buffer()

            async with aiosqlite.connect(self._dlq_db_path) as db:
                db.row_factory = aiosqlite.Row

                # Count by category
                async with db.execute("""
                    SELECT error_category, COUNT(*) as cnt
                    FROM failed_fills
                    WHERE replayed = 0
                    GROUP BY error_category
                """) as cursor:
                    by_category = {row["error_category"]: row["cnt"] for row in await cursor.fetchall()}

                # Count replayed
                async with db.execute("""
                    SELECT COUNT(*) as cnt FROM failed_fills WHERE replayed = 1
                """) as cursor:
                    replayed = (await cursor.fetchone())["cnt"]

                # Total
                async with db.execute("""
                    SELECT COUNT(*) as cnt FROM failed_fills
                """) as cursor:
                    total = (await cursor.fetchone())["cnt"]

                return {
                    "circuit_open": self._circuit_open,
                    "circuit_reason": self._circuit_reason,
                    "pending_by_category": by_category,
                    "replayed_count": replayed,
                    "total_count": total,
                    "buffered_count": len(self._dlq_buffer),
                    "fills_dropped_count": self._fills_dropped_count,
                }

        except Exception as e:
            return {"error": str(e), "circuit_open": self._circuit_open}

    async def start(self) -> int:
        """Bootstrap ledger by loading persisted fills from SQLite.

        Delegates to ensure_loaded() so a bootstrap races neither the
        poller's restore nor an ingest-triggered load — all share one
        in-flight task.

        Returns:
            Number of fills loaded from database.
        """
        return await self.ensure_loaded()

    async def clear_incomplete_fills(self) -> int:
        """Remove incomplete/false fills from the fills ledger DB.

        Incomplete fills are those with count_fp <= 0 or price_cents <= 0.
        These are phantom fills that should not be counted as positions.

        Returns:
            Number of fills removed.
        """
        try:
            import aiosqlite

            removed = 0
            async with aiosqlite.connect(self._db_path) as db:
                db.row_factory = aiosqlite.Row

                # Delete incomplete fills (quantity_cc <= 0 or price data missing)
                async with db.execute("""
                    DELETE FROM kalshi_fills
                    WHERE (quantity_cc <= 0 OR quantity_cc IS NULL)
                    OR (yes_price_dollars IS NULL AND no_price_dollars IS NULL)
                    OR yes_price_dollars <= 0
                    OR no_price_dollars <= 0
                """) as cursor:
                    removed = cursor.rowcount

                await db.commit()

            if removed > 0:
                logger.warning(f"Cleared {removed} incomplete/false fills from DB (phantom fills)")
                # Clear in-memory cache too
                mutex = self._ensure_mutex()
                async with mutex:
                    to_remove = [fill_id for fill_id, fill in self._fills.items() if fill.is_incomplete()]
                    for fill_id in to_remove:
                        del self._fills[fill_id]
                    logger.info(f"Cleared {len(to_remove)} incomplete fills from in-memory cache")

            return removed

        except Exception as e:
            logger.error(f"Failed to clear incomplete fills: {e}")
            return 0

    async def clear_all_fills(self) -> int:
        """Clear all fills from the fills ledger DB and in-memory cache.

        This is used when REST API returns 0 positions but fills ledger has stale data.
        REST API is the single source of truth - if it says 0 positions, fills ledger should be 0.

        Returns:
            Number of fills removed.
        """
        # 2026-11-02: fail-closed evidence guard.  A wholesale wipe of the raw
        # fills ledger on a REST "0 positions" answer destroys every mirror,
        # conflict, and settlement record the canonical contract exists to
        # preserve (d3ae/da6e quarantine evidence included).  No production
        # path calls this; require an explicit operator opt-in so a future
        # caller cannot wipe evidence through a transient REST failure.
        if os.environ.get("MERID_ALLOW_FILL_LEDGER_WIPE") != "1":
            logger.error(
                "[FILLS-LEDGER] clear_all_fills refused: raw ledger is "
                "evidence; set MERID_ALLOW_FILL_LEDGER_WIPE=1 to override"
            )
            return 0
        try:
            import aiosqlite

            removed = 0
            async with aiosqlite.connect(self._db_path) as db:
                # Get count before deletion
                async with db.execute("SELECT COUNT(*) FROM kalshi_fills") as cursor:
                    count_row = await cursor.fetchone()
                    removed = count_row[0] if count_row else 0

                # Delete all fills
                await db.execute("DELETE FROM kalshi_fills")
                await db.commit()

            if removed > 0:
                logger.warning(f"Cleared {removed} fills from DB (sync with REST API ground truth)")
                # Clear in-memory cache too
                mutex = self._ensure_mutex()
                async with mutex:
                    self._fills.clear()
                    self._fills_by_order.clear()
                    self._fills_by_trade.clear()
                    self._fills_by_market.clear()
                    self._intents.clear()
                    logger.info(f"Cleared all fills from in-memory cache")

            return removed

        except Exception as e:
            logger.error(f"Failed to clear all fills: {e}")
            return 0

    async def ingest_http_fills(self, fills: List[Dict[str, Any]],
                                agent_map: Optional[Dict[str, str]] = None) -> Tuple[int, List[str]]:
        """Ingest fills from HTTP /portfolio/fills endpoint.

        Args:
            fills: List of fill dicts from Kalshi API
            agent_map: Optional mapping of client_order_id -> agent_id

        Returns:
            (new_count, new_fill_ids) — IDs are new rows only (for bus/UI hooks)
        """
        new_count = 0
        new_fill_ids: List[str] = []
        merged_duplicate = False
        promoted_live_router = False

        # Sort chronologically so exit fills are processed after their entry fills.
        # Kalshi returns newest first and backfills can deliver out-of-order batches.
        fills = sorted(fills, key=_fill_sort_ts)

        # Ensure we have already-loaded fills in memory before deciding what is new.
        if self._loaded_count == 0:
            try:
                await self.ensure_loaded()
            except Exception as load_err:
                logger.warning("[FILLS-LEDGER] Could not pre-load fills for HTTP ingest: %s", load_err)

        mutex = self._ensure_mutex()
        async with mutex:
            # Defer per-fill proceeds repair across the batch: each new fill
            # marks its market dirty and a single repair pass per market runs
            # when the batch drains (O(n^2) -> O(markets), no transient-value
            # warning storms or event-loop starvation during big backfills).
            self._defer_proceeds_repair = True
            self._proceeds_repair_defer_since = time.time()
            for raw in fills:
                # 2026-08-12: Avoid re-parsing a fill already known to this ledger.
                # Re-parsing can re-flag the fill as unmatched (if the OrderIntent was
                # pruned) and re-call the circuit breaker.  Parse only new fill_ids.
                _pre_fill_id = raw.get("fill_id") or raw.get("trade_id") or raw.get("id")
                if _pre_fill_id and _pre_fill_id in self._fills:
                    existing = self._fills[_pre_fill_id]
                    if not existing.confirmed_by_rest:
                        existing.confirmed_by_rest = True
                        logger.debug("[FILLS-LEDGER] HTTP confirms existing WS fill: %s", _pre_fill_id)

                    # 2026-08-26: The HTTP record may carry the order_id or
                    # client_order_id that the WebSocket payload omitted.  Merge it
                    # and attempt reclassification so the fill is not stuck as
                    # unmatched when the intent is now durable.
                    _updated_id = False
                    if raw.get("order_id") and not existing.order_id:
                        existing.order_id = raw["order_id"]
                        _updated_id = True
                    if raw.get("client_order_id") and not existing.client_order_id:
                        existing.client_order_id = raw["client_order_id"]
                        _updated_id = True

                    if _updated_id or existing.unmatched:
                        self._maybe_reclassify_unmatched(existing)

                    merged_duplicate = True
                    continue

                fill = self._parse_fill(raw, "http_poller")
                if fill.unmatched:
                    logger.warning(
                        "[UNMATCHED-FILL] fill_id=%s ticker=%s client_order_id=%s order_id=%s reason=%s - "
                        "QUARANTINED. No position/exposure/PnL will be applied; fill is stored in ledger only.",
                        fill.fill_id, fill.market_ticker, fill.client_order_id, fill.order_id, fill.unmatched_reason
                    )
                    await self._maybe_halt_on_unmatched_fill(
                        fill=fill,
                        source="http_poller",
                    )
                if _is_test_fixture_fill(fill.fill_id):
                    continue

                # 2026-08-27: If this HTTP fill matches a provisional live-router fill,
                # promote the existing record and skip creating a duplicate ledger row.
                promoted_id = self._promote_live_router_fill(fill)
                if promoted_id:
                    promoted_live_router = True
                    logger.debug(
                        "[FILLS-LEDGER-HTTP] Promoted provisional live-router fill %s for order_id=%s; skipping duplicate row",
                        promoted_id, fill.order_id,
                    )
                    self._mirror_entry_attempt_fill(fill)
                    continue

                # 2026-08-16: Quarantined fills (side conflict, unknown, untrusted) are
                # stored for audit and reconciliation, but they must not be applied to
                # positions.  Keep them out of the position-applicable validation below.
                _quarantined = fill.unmatched or fill.canonicalization_state not in TRUSTED_CANONICALIZATION_STATES

                # CRITICAL FIX: Validate fill data before ingesting (same as on_fill)
                # This prevents corrupted fill data from entering the ledger via HTTP
                if fill.count_fp is None or fill.count_fp <= 0:
                    # Zero-count fills from /portfolio/fills are open orders that have
                    # not yet filled; they are not invalid, just not true fills.
                    # _action = "settle" sentinel for non-buy/non-sell (zero-count) records.
                    _action = "settle"
                    logger.debug("[FILLS-LEDGER] Skipping zero-count HTTP record: count_fp=%s fill_id=%s action=%s", fill.count_fp, fill.fill_id, _action)
                    continue

                if not fill.fill_id or not fill.fill_id.strip():
                    logger.error("[FILLS-LEDGER] Rejecting invalid HTTP fill: fill_id=%s (must be non-empty)", fill.fill_id)
                    continue

                # 2026-08-12: Validate the CANONICAL position side/action, not the raw
                # exchange action which may be the taker/counterparty view.  Quarantined
                # fills intentionally have no canonical position effect.
                if not _quarantined:
                    if fill.canonical_position_side not in ["yes", "no"]:
                        logger.error("[FILLS-LEDGER] Rejecting invalid HTTP fill: side=%s (must be 'yes' or 'no') fill_id=%s", fill.canonical_position_side, fill.fill_id)
                        continue

                    if fill.canonical_position_action not in ["buy", "sell"]:
                        logger.error("[FILLS-LEDGER] Rejecting invalid HTTP fill: action=%s (must be 'buy' or 'sell') fill_id=%s", fill.canonical_position_action, fill.fill_id)
                        continue

                # CRITICAL FIX: Check global fill_id uniqueness across all sources
                # This prevents false dedupe or missed dedupe across WS, REST, backfill, replay
                try:
                    from merid.event_venues.kalshi.system_invariants import get_system_invariant_checker
                    invariant_checker = get_system_invariant_checker()
                    uniqueness_report = await invariant_checker.check_fill_id_uniqueness(fill.fill_id, "http_poller")
                    if not uniqueness_report.passed:
                        logger.warning(
                            "[FILLS-LEDGER] fill_id=%s already seen in another source - potential identity collision",
                            fill.fill_id
                        )
                except Exception as inv_err:
                    logger.debug("[FILLS-LEDGER] Could not check fill_id uniqueness: %s", inv_err)

                existing_for_upsert = self._fills.get(fill.fill_id)
                _http_trade_key = str(fill.trade_id or "")
                if existing_for_upsert is None and _http_trade_key:
                    _trade_primary_id = self._fills_by_trade.get(_http_trade_key)
                    if _trade_primary_id:
                        existing_for_upsert = self._fills.get(_trade_primary_id)

                if existing_for_upsert is not None:
                    # HTTP upsert over a prior WS row: enrich without zeroing
                    # good data.  The lookup is by canonical execution identity
                    # (trade_id), not only local fill_id, because WS rows often
                    # use trade_id as fill_id while REST carries a distinct id.
                    existing = existing_for_upsert
                    # 2026-08-12: HTTP is authoritative for canonical position effect.
                    # Update the raw execution fields and the canonical fields.
                    if fill.canonical_position_action in ("buy", "sell"):
                        existing.canonical_position_action = fill.canonical_position_action
                        existing.canonical_position_side = fill.canonical_position_side
                        existing.canonical_leg_price_cents = fill.canonical_leg_price_cents
                        existing.canonical_yes_delta_cc = fill.canonical_yes_delta_cc
                    if fill.action in ("buy", "sell"):
                        existing.action = fill.action
                        from merid.event_venues.kalshi.kalshi_ledger_metrics import inc_http_upserts as _incu
                        _incu()
                    if not existing.confirmed_by_rest:
                        existing.confirmed_by_rest = True
                        logger.debug("Fill %s confirmed by REST API", fill.fill_id)
                    # 2026-08-26: HTTP authoritative for audit provenance.
                    if fill.trade_id and not existing.trade_id:
                        existing.trade_id = fill.trade_id
                    if existing.trade_id:
                        self._fills_by_trade[str(existing.trade_id)] = existing.fill_id
                    if fill.decision_trace_id and not existing.decision_trace_id:
                        existing.decision_trace_id = fill.decision_trace_id
                    if fill.agent_id and not existing.agent_id:
                        existing.agent_id = fill.agent_id
                    # Count: never replace positive with zero
                    if fill.count_fp > 0:
                        existing.count_fp = fill.count_fp
                    elif existing.count_fp <= 0:
                        existing.count_fp = fill.count_fp

                    # FIX: Derive count from proceeds if count is missing but proceeds exists
                    # This handles cases where Kalshi API returns proceeds but not count
                    if existing.count_fp <= 0 and fill.proceeds_dollars is not None and fill.proceeds_dollars != 0:
                        # Derive count from proceeds: proceeds = price * count - fees
                        # Approximate: count ≈ proceeds / price (ignoring fees for estimation)
                        price = fill.yes_price_dollars if fill.yes_price_dollars else fill.no_price_dollars
                        if price and price > 0:
                            derived_count = int(abs(float(fill.proceeds_dollars)) / float(price))
                            if derived_count > 0:
                                existing.count_fp = derived_count
                                logger.info(
                                    "Fill %s: derived count_fp=%d from proceeds=%s price=%s",
                                    fill.fill_id, derived_count, fill.proceeds_dollars, price
                                )
                    # Prices: HTTP source is authoritative - upgrade even if existing has value
                    # This ensures WebSocket incomplete fills get completed by HTTP poller
                    if fill.yes_price_dollars is not None and float(fill.yes_price_dollars) > 0:
                        existing.yes_price_dollars = fill.yes_price_dollars
                        logger.debug("Fill %s: upgraded yes_price from HTTP: %s", fill.fill_id, fill.yes_price_dollars)
                    if fill.no_price_dollars is not None and float(fill.no_price_dollars) > 0:
                        existing.no_price_dollars = fill.no_price_dollars
                        logger.debug("Fill %s: upgraded no_price from HTTP: %s", fill.fill_id, fill.no_price_dollars)

                    # 2026-08-12: HTTP is authoritative for prices.  Recompute the
                    # cached canonical leg price from the updated leg prices.
                    if existing.yes_price_dollars is not None or existing.no_price_dollars is not None:
                        existing.canonical_leg_price_cents = None
                        existing.execution_price_cents = None

                    # Log if fill is still incomplete after HTTP upsert
                    if existing.is_incomplete():
                        logger.warning(
                            "Fill %s still incomplete after HTTP upsert: count_fp=%s price_cents=%s yes_price=%s no_price=%s",
                            fill.fill_id, existing.count_fp, existing.price_cents,
                            existing.yes_price_dollars, existing.no_price_dollars
                        )
                    if fill.order_id and not existing.order_id:
                        existing.order_id = fill.order_id
                    if fill.client_order_id and not existing.client_order_id:
                        existing.client_order_id = fill.client_order_id
                    if fill.side and not existing.side:
                        existing.side = fill.side

                    # 2026-08-26: Reclassify an unmatched WebSocket fill once the HTTP
                    # upsert provides the order_id/client_order_id and it resolves to a
                    # known or recently-submitted intent. This prevents a WS→HTTP race
                    # from leaving a fill quarantined indefinitely and tripping/sticking
                    # the trading-circuit-breaker.
                    self._maybe_reclassify_unmatched(existing)

                    merged_duplicate = True
                    self._duplicates_dropped += 1
                    continue

                # Link to intent and resolve action
                if fill.client_order_id and fill.client_order_id in self._intents:
                    intent = self._intents[fill.client_order_id]
                    # CRITICAL FIX: Use add_fill() method to prevent terminal state regression
                    # instead of directly setting intent.status = "filled"
                    intent.add_fill(fill.fill_id, fill.count_fp or 1)
                    intent.last_update = datetime.now(timezone.utc)
                    fill.intent_id = intent.intent_id
                    fill.agent_id = intent.agent_id
                    # Phase 5.4: Copy raw_logit from intent for calibration
                    if hasattr(intent, 'raw_logit') and intent.raw_logit is not None:
                        fill.raw_logit = intent.raw_logit
                    # Resolve canonical/raw action from intent when missing.
                    # Never use the intent to override a quarantined fill.
                    if not _quarantined and intent.action in ("buy", "sell"):
                        if fill.canonical_position_action not in ("buy", "sell"):
                            fill.canonical_position_action = intent.action
                        if fill.action not in ("buy", "sell"):
                            fill.action = intent.action
                    # Task 5: Check intent tags for hedge fills
                    if hasattr(intent, 'tags') and intent.tags:
                        if 'hedge' in intent.tags:
                            fill.fill_source = "hedge"
                            fill.hedge_reason = intent.tags.get('hedge_reason', 'unknown')

                    # CRITICAL FIX (2026-07-29): Extract alpha-hedge pairing metadata from intent
                    # This enables end-to-end tracking of alpha-hedge pairs
                    if intent.metadata and "paired_alpha_id" in intent.metadata:
                        fill.related_alpha_fill_id = intent.metadata.get("paired_alpha_fill_id")
                        # Store pairing metadata in raw_payload for persistence
                        if not fill.raw_payload:
                            fill.raw_payload = {}
                        fill.raw_payload["paired_alpha_id"] = intent.metadata.get("paired_alpha_id")
                        fill.raw_payload["paired_alpha_fill_id"] = intent.metadata.get("paired_alpha_fill_id")
                        fill.raw_payload["paired_alpha_entry_time"] = intent.metadata.get("paired_alpha_entry_time")
                        logger.debug(
                            "[FILL-PAIRING] Extracted alpha-hedge pairing metadata from intent: fill_id=%s paired_alpha_id=%s",
                            fill.fill_id[:8] if fill.fill_id else None,
                            intent.metadata.get("paired_alpha_id", "")[:8] if intent.metadata.get("paired_alpha_id") else None,
                        )
                elif agent_map and fill.client_order_id in agent_map:
                    fill.agent_id = agent_map[fill.client_order_id]

                # Task 5: Detect hedge fills by client_order_id prefix
                if fill.client_order_id and fill.client_order_id.startswith('HEDGE_'):
                    fill.fill_source = "hedge"
                    # Extract hedge reason from client_order_id (format: HEDGE_reason_timestamp)
                    parts = fill.client_order_id.split('_')
                    if len(parts) >= 2:
                        fill.hedge_reason = parts[1]
                elif not fill.fill_source:
                    fill.fill_source = "alpha"  # Default to alpha if not hedge

                self._fills[fill.fill_id] = fill
                self._index_fill(fill)
                new_count += 1
                new_fill_ids.append(fill.fill_id)

                # Record fill in the unified trade attribution fact table.
                try:
                    from merid.monitoring.trade_attribution_fact_table import get_trade_attribution_table
                    table = get_trade_attribution_table()
                    if table is not None:
                        table.record_fill(fill)
                        await table.flush()
                except Exception as e:
                    logger.warning("[FILLS-LEDGER] trade attribution record_fill failed: %s", e)

                # Event-driven bankroll reconciliation after a fill.
                try:
                    from merid.monitoring.bankroll_reconciler import get_bankroll_reconciler
                    reconciler = get_bankroll_reconciler()
                    if reconciler is not None:
                        reconciler.record_fill(
                            client_order_id=fill.client_order_id,
                            order_id=fill.order_id,
                            fill_id=fill.fill_id,
                            ticker=fill.market_ticker,
                            side=fill.canonical_position_side or fill.side,
                            action=fill.canonical_position_action or fill.action,
                            quantity_cc=fill.quantity_cc,
                            price_cents=fill.canonical_leg_price_cents or fill.price_cents,
                            fee_cents=float(fee_dollars_to_cents_exact(fill.fee_cost)),
                        )
                except Exception as e:
                    logger.warning("[FILLS-LEDGER] bankroll reconciler record_fill failed: %s", e)

                # 2026-10-01: Bridge async fills into the decision-audit
                # outcome row (post-only fills never appear in the router's
                # synchronous submit response).
                _record_entry_fill_in_audit_ledger(fill)

                # FILL-INGEST: Log fill with TRADE-TRACE linking to original edge/sizing decision
                intent = self._intents.get(fill.client_order_id) if fill.client_order_id else None
                # 2026-08-12: Log canonical side for accounting traceability.
                _can_side = fill.canonical_position_side or fill.side
                logger.info(
                    "[FILL-INGEST] fill_id=%s ticker=%s side=%s count=%s price_cents=%d notional_usd=%.2f "
                    "edgepct=%.4f netedgecents=%.2f band=%s regime=%s source=%s "
                    "liquidity_role=%s expected_fee_role=%s expected_fee_cents=%.4f snapshot_age_ms=%.0f",
                    fill.fill_id, fill.market_ticker, _can_side, fill.count_fp, fill.price_cents, float(fill.notional_usd),
                    intent.edgepct if intent else 0.0,
                    intent.netedgecents if intent else 0.0,
                    intent.band if intent else "",
                    intent.regime if intent else "",
                    fill.fill_source,
                    intent.liquidity_role if intent else "none",
                    intent.expected_fee_role if intent else "none",
                    (intent.estimated_fee_cents or 0) if intent else 0,
                    intent.snapshot_age_ms if intent else 0.0,
                )

                # CRITICAL FIX: Call on_fill to update position state for HTTP fills
                # Without this, _open_positions is not updated when fills come via HTTP polling
                self.on_fill(fill)

                # Track deep OTM/ITM fills for deployment safety monitoring.
                # Quarantined fills have no usable price; skip these checks.
                if not _quarantined:
                    deep_otm_threshold = _get_deep_otm_threshold()
                    deep_itm_threshold = _get_deep_itm_threshold()
                    # Defensive: Ensure thresholds are ints (profile may return dict in some cases)
                    if isinstance(deep_otm_threshold, dict) and 'value' in deep_otm_threshold:
                        deep_otm_threshold = deep_otm_threshold['value']
                    if not isinstance(deep_otm_threshold, int):
                        logger.warning(
                            "[DEPLOYMENT-SAFETY] Invalid deep_otm_threshold type: type=%s value=%s",
                            type(deep_otm_threshold).__name__, str(deep_otm_threshold)[:100]
                        )
                        deep_otm_threshold = 0  # Safe fallback
                    if isinstance(deep_itm_threshold, dict) and 'value' in deep_itm_threshold:
                        deep_itm_threshold = deep_itm_threshold['value']
                    if not isinstance(deep_itm_threshold, int):
                        logger.warning(
                            "[DEPLOYMENT-SAFETY] Invalid deep_itm_threshold type: type=%s value=%s",
                            type(deep_itm_threshold).__name__, str(deep_itm_threshold)[:100]
                        )
                        deep_itm_threshold = 100  # Safe fallback
                    # Defensive: Ensure price_cents is an int before comparison (API may return dict in some cases)
                    price_cents = fill.price_cents
                    if not isinstance(price_cents, int):
                        logger.warning(
                            "[DEPLOYMENT-SAFETY] Invalid price_cents type for deep OTM/ITM check: ticker=%s price_cents=%s type=%s fill_id=%s",
                            fill.market_ticker, price_cents, type(price_cents).__name__, fill.fill_id
                        )
                    elif price_cents < deep_otm_threshold:
                        logger.warning(
                            "[DEPLOYMENT-SAFETY] Deep OTM fill detected (HTTP): ticker=%s price=%dc threshold=%dc fill_id=%s",
                            fill.market_ticker, price_cents, deep_otm_threshold, fill.fill_id
                        )
                        if SAFETY_METRICS_AVAILABLE:
                            inc_deep_otm_fill(
                                ticker=fill.market_ticker,
                                source="http_poller",
                                price_cents=price_cents,
                            )
                    elif price_cents > deep_itm_threshold:
                        logger.warning(
                            "[DEPLOYMENT-SAFETY] Deep ITM fill detected (HTTP): ticker=%s price=%dc threshold=%dc fill_id=%s",
                            fill.market_ticker, price_cents, deep_itm_threshold, fill.fill_id
                        )
                        if SAFETY_METRICS_AVAILABLE:
                            inc_deep_itm_fill(
                                ticker=fill.market_ticker,
                                source="http_poller",
                                price_cents=price_cents,
                            )

                logger.info(
                    "fills_ledger http_ingest fill_id=%s order_id=%s ticker=%s raw_side=%s raw_action=%s canonical_side=%s canonical_action=%s size=%s src=http_poller",
                    fill.fill_id,
                    fill.order_id,
                    fill.market_ticker,
                    fill.side,
                    fill.action,
                    fill.canonical_position_side,
                    fill.canonical_position_action,
                    fill.count_fp,
                )

            # Drain deferred proceeds repairs once per dirty market while still
            # holding the ingest mutex so no fill ingest interleaves.
            self._flush_deferred_proceeds_repairs()
            self._http_ingested += new_count

        if new_count > 0 or merged_duplicate or promoted_live_router:
            if new_count > 0:
                logger.info(f"Ingested {new_count} new fills from HTTP (total: {len(self._fills)})")
            await self._persist()

            # Task 4: Notify PnL tracker of any new hedge fills
            for fill_id in new_fill_ids:
                fill = self._fills.get(fill_id)
                if fill and fill.fill_source == "hedge":
                    await self._notify_pnl_tracker_of_hedge_fill(fill)

            # Task 7: Trigger auto-save if interval elapsed
            await self._maybe_trigger_auto_save()

            # CRITICAL FIX: Auto-export to CSV after new fills are ingested
            # This ensures trade_history_7days.csv is always up-to-date
            # 2026-12-19: throttle hard.  This export is a full 7-day scan +
            # whole-file rewrite running synchronously on the uvicorn event
            # loop inside ingest — on the 7200rpm spindle under audit-DB
            # write load each export is seconds of main-loop blockage, and
            # it fired on EVERY poll even with zero new fills.  It exists
            # for analysis convenience only; gate on actual new fills and
            # bound the rate (MERID_FILLS_CSV_EXPORT_MIN_INTERVAL_S).
            if new_count > 0:
                _csv_min_interval = float(os.environ.get(
                    "MERID_FILLS_CSV_EXPORT_MIN_INTERVAL_S", "900"))
                _now_mono = time.monotonic()
                _last_export = getattr(self, "_last_csv_export_mono", 0.0)
                if _now_mono - _last_export >= _csv_min_interval:
                    try:
                        self.export_to_csv("trade_history_7days.csv", days=7)
                        self._last_csv_export_mono = _now_mono
                    except Exception as e:
                        logger.warning(f"Failed to auto-export CSV after HTTP ingest: {e}")

            # CRITICAL FIX: Notify position cache of new fills to keep cache in sync with fills ledger
            # This ensures that when fills are ingested via HTTP (through fills ledger),
            # the position cache is also updated. Previously, the position cache only updated
            # when fills arrived via WebSocket directly, causing cache/ledger desync.
            try:
                from merid.event_venues.kalshi.position_cache import get_position_cache
                cache = get_position_cache()

                for fill_id in new_fill_ids:
                    fill = self._fills.get(fill_id)
                    if fill and fill.canonicalization_state in TRUSTED_CANONICALIZATION_STATES:
                        # 2026-08-12: Pass canonical position effect to the cache,
                        # not the raw exchange action.  The cache must apply the
                        # signed-YES delta exactly as the ledger has resolved it.
                        await cache.on_fill(
                            market_id=fill.market_ticker,
                            contracts=fill.count_fp,
                            quantity_cc=fill.quantity_cc,
                            price_cents=fill.price_cents,
                            fee_cents=float(fee_dollars_to_cents_exact(fill.fee_cost)),
                            side=fill.canonical_position_side,
                            client_order_id=fill.client_order_id,
                            fill_id=fill.fill_id,
                            action=fill.canonical_position_action,
                            is_exit=fill.is_exit,
                            canonicalization_state=fill.canonicalization_state,
                            proceeds_dollars=fill.proceeds_dollars,
                        )
                    elif fill:
                        logger.warning(
                            "[FILLS-LEDGER-HTTP] Not notifying position cache for untrusted fill "
                            "fill_id=%s market=%s state=%s",
                            fill.fill_id, fill.market_ticker, fill.canonicalization_state,
                        )
                logger.debug(f"[FILLS-LEDGER] Notified position cache of {len(new_fill_ids)} new fills from HTTP")
            except Exception as cache_err:
                logger.warning(f"[FILLS-LEDGER] Failed to notify position cache of fills: {cache_err}")

        return new_count, new_fill_ids

    async def ingest_ws_fill(self, raw: Dict[str, Any], agent_id: Optional[str] = None) -> bool:
        """Ingest a single fill from WebSocket.

        Args:
            raw: Fill dict from WebSocket trade event
            agent_id: Agent ID if known from context

        Returns:
            True if new fill, False if duplicate
        """
        # Event-driven reconcile wake (before dedupe): a fill observation
        # carrying order/client ids may resolve an unresolved exit attempt.
        # Inputs to durable accounting only — never a truth source.
        try:
            from merid.position_management.exit_reconcile_worker import (
                get_exit_reconcile_worker,
            )
            _w = get_exit_reconcile_worker()
            if _w is not None:
                _w.note_fill_event(
                    order_id=raw.get("order_id"),
                    client_order_id=raw.get("client_order_id"),
                    market_id=raw.get("ticker") or raw.get("market_ticker"),
                    fill_id=(raw.get("fill_id") or raw.get("trade_id")
                             or raw.get("id")),
                )
        except Exception:
            pass

        # Ensure we have already-loaded fills in memory before deciding what is new.
        if self._loaded_count == 0:
            try:
                await self.ensure_loaded()
            except Exception as load_err:
                logger.warning("[FILLS-LEDGER] Could not pre-load fills for WS ingest: %s", load_err)

        mutex = self._ensure_mutex()
        async with mutex:
            # 2026-08-12: Avoid re-parsing a fill already known to this ledger.
            _pre_fill_id = raw.get("fill_id") or raw.get("trade_id") or raw.get("id")
            if _pre_fill_id and _pre_fill_id in self._fills:
                self._duplicates_dropped += 1
                logger.debug("[FILLS-LEDGER] WS duplicate of existing fill: %s", _pre_fill_id)
                return False

            _pre_trade_id = str(raw.get("trade_id") or "")
            if _pre_trade_id:
                _trade_primary_id = self._fills_by_trade.get(_pre_trade_id)
                if _trade_primary_id and _trade_primary_id in self._fills:
                    self._duplicates_dropped += 1
                    logger.debug(
                        "[FILLS-LEDGER] WS duplicate of existing execution trade_id=%s primary_fill=%s",
                        _pre_trade_id, _trade_primary_id,
                    )
                    return False

            fill = self._parse_fill(raw, "websocket")

            if fill.unmatched:
                logger.warning(
                    "[UNMATCHED-FILL-WS] fill_id=%s ticker=%s client_order_id=%s order_id=%s reason=%s - "
                    "QUARANTINED. No position/exposure/PnL will be applied.",
                    fill.fill_id, fill.market_ticker, fill.client_order_id, fill.order_id, fill.unmatched_reason
                )
                await self._maybe_halt_on_unmatched_fill(
                    fill=fill,
                    source="websocket",
                )

            # 2026-08-16: Quarantined fills (side conflict, unknown, untrusted) are
            # stored for audit and reconciliation, but they must not be applied to
            # positions.  Keep them out of the position-applicable validation below.
            _quarantined = fill.unmatched or fill.canonicalization_state not in TRUSTED_CANONICALIZATION_STATES

            # CRITICAL FIX: Validate fill data before ingesting (same as on_fill)
            # This prevents corrupted fill data from entering the ledger via WebSocket
            if fill.count_fp is None or fill.count_fp <= 0:
                logger.error("[FILLS-LEDGER] Rejecting invalid WS fill: count_fp=%s (must be > 0) fill_id=%s", fill.count_fp, fill.fill_id)
                return False

            if not fill.fill_id or not fill.fill_id.strip():
                logger.error("[FILLS-LEDGER] Rejecting invalid WS fill: fill_id=%s (must be non-empty)", fill.fill_id)
                return False

            if fill.fill_id in self._fills:
                self._duplicates_dropped += 1
                return False

            # 2026-10-09: Promotion parity with ingest_http_fills.  A WS fill
            # for an order carrying a provisional live-router row must overlay
            # that row (authoritative fee/proceeds/provenance + idempotent
            # rekey), not merely coexist as a superseding sibling — sibling-only
            # supersession leaves provisional economics in place and loses the
            # merge.  A promotion means the venue twin consumed the provisional
            # record: not a new ledger row.
            promoted_id = self._promote_live_router_fill(fill)
            if promoted_id:
                logger.debug(
                    "[FILLS-LEDGER-WS] Promoted provisional live-router fill %s for order_id=%s; skipping duplicate row",
                    promoted_id, fill.order_id,
                )
                self._mirror_entry_attempt_fill(fill)
                return False

            # 2026-08-12: Validate the canonical position side/action.  The raw
            # exchange action may be the taker/counterparty view and is not used
            # to decide whether this fill is position-applicable.  Quarantined
            # fills intentionally have no canonical position effect.
            if not _quarantined:
                if fill.canonical_position_side not in ["yes", "no"]:
                    logger.error("[FILLS-LEDGER] Rejecting invalid WS fill: side=%s (must be 'yes' or 'no') fill_id=%s", fill.canonical_position_side, fill.fill_id)
                    return False

                if fill.canonical_position_action not in ["buy", "sell"]:
                    logger.error("[FILLS-LEDGER] Rejecting invalid WS fill: action=%s (must be 'buy' or 'sell') fill_id=%s", fill.canonical_position_action, fill.fill_id)
                    return False

            # Reject incomplete WebSocket fills (size or price missing/zero).
            # Even quarantined fills carry no usable position effect when price
            # is absent; do not store them.
            if fill.is_incomplete():
                logger.debug(
                    "fills_ledger ws_fill_incomplete fill_id=%s order_id=%s ticker=%s "
                    "size=%s price_cents=%s (HTTP may complete via upsert)",
                    fill.fill_id,
                    fill.order_id,
                    fill.market_ticker,
                    fill.count_fp,
                    fill.price_cents,
                )
                return False

            # WebSocket may not have all fields - try to enrich
            if not fill.agent_id and agent_id:
                fill.agent_id = agent_id

            # CRITICAL FIX: Check global fill_id uniqueness across all sources
            # This prevents false dedupe or missed dedupe across WS, REST, backfill, replay
            try:
                from merid.event_venues.kalshi.system_invariants import get_system_invariant_checker
                invariant_checker = get_system_invariant_checker()
                uniqueness_report = await invariant_checker.check_fill_id_uniqueness(fill.fill_id, "websocket")
                if not uniqueness_report.passed:
                    logger.warning(
                        "[FILLS-LEDGER] fill_id=%s already seen in another source - potential identity collision",
                        fill.fill_id
                    )
            except Exception as inv_err:
                logger.debug("[FILLS-LEDGER] Could not check fill_id uniqueness: %s", inv_err)

            # Link to intent and resolve action
            if fill.client_order_id and fill.client_order_id in self._intents:
                intent = self._intents[fill.client_order_id]
                # CRITICAL FIX: Use add_fill() method to prevent terminal state regression
                # instead of directly setting intent.status = "filled"
                intent.add_fill(fill.fill_id, fill.count_fp or 1)
                intent.last_update = datetime.now(timezone.utc)
                fill.intent_id = intent.intent_id
                fill.agent_id = intent.agent_id
                # Resolve canonical action from intent when the ledger could not
                # derive one from the exchange payload (e.g. WebSocket without
                # price or action).  Keep the raw `action` separate.  Never use
                # the intent to override a quarantined fill.
                if not _quarantined and intent.action in ("buy", "sell"):
                    if fill.canonical_position_action not in ("buy", "sell"):
                        fill.canonical_position_action = intent.action
                    if fill.action not in ("buy", "sell"):
                        fill.action = intent.action
                # Task 5: Check intent tags for hedge fills
                if hasattr(intent, 'tags') and intent.tags:
                    if 'hedge' in intent.tags:
                        fill.fill_source = "hedge"
                        fill.hedge_reason = intent.tags.get('hedge_reason', 'unknown')

                # CRITICAL FIX (2026-07-29): Extract alpha-hedge pairing metadata from intent
                # This enables end-to-end tracking of alpha-hedge pairs
                if intent.metadata and "paired_alpha_id" in intent.metadata:
                    fill.related_alpha_fill_id = intent.metadata.get("paired_alpha_fill_id")
                    # Store pairing metadata in raw_payload for persistence
                    if not fill.raw_payload:
                        fill.raw_payload = {}
                    fill.raw_payload["paired_alpha_id"] = intent.metadata.get("paired_alpha_id")
                    fill.raw_payload["paired_alpha_fill_id"] = intent.metadata.get("paired_alpha_fill_id")
                    fill.raw_payload["paired_alpha_entry_time"] = intent.metadata.get("paired_alpha_entry_time")
                    logger.debug(
                        "[FILL-PAIRING] Extracted alpha-hedge pairing metadata from intent (WS): fill_id=%s paired_alpha_id=%s",
                        fill.fill_id[:8] if fill.fill_id else None,
                        intent.metadata.get("paired_alpha_id", "")[:8] if intent.metadata.get("paired_alpha_id") else None,
                    )

            # Task 5: Detect hedge fills by client_order_id prefix
            if fill.client_order_id and fill.client_order_id.startswith('HEDGE_'):
                fill.fill_source = "hedge"
                # Extract hedge reason from client_order_id (format: HEDGE_reason_timestamp)
                parts = fill.client_order_id.split('_')
                if len(parts) >= 2:
                    fill.hedge_reason = parts[1]
            elif not fill.fill_source:
                fill.fill_source = "alpha"  # Default to alpha if not hedge

            # Leave action blank when the wire omits it — HTTP ``/portfolio/fills``
            # upserts canonical buy/sell (see ingest_http_fills duplicate branch).

            self._fills[fill.fill_id] = fill
            self._index_fill(fill)
            self._ws_ingested += 1

            # Record fill in the unified trade attribution fact table.
            try:
                from merid.monitoring.trade_attribution_fact_table import get_trade_attribution_table
                table = get_trade_attribution_table()
                if table is not None:
                    table.record_fill(fill)
                    await table.flush()
            except Exception as e:
                logger.warning("[FILLS-LEDGER] trade attribution record_fill failed: %s", e)

            # Event-driven bankroll reconciliation after a fill.
            try:
                from merid.monitoring.bankroll_reconciler import get_bankroll_reconciler
                reconciler = get_bankroll_reconciler()
                if reconciler is not None:
                    reconciler.record_fill(
                        client_order_id=fill.client_order_id,
                        order_id=fill.order_id,
                        fill_id=fill.fill_id,
                        ticker=fill.market_ticker,
                        side=fill.canonical_position_side or fill.side,
                        action=fill.canonical_position_action or fill.action,
                        quantity_cc=fill.quantity_cc,
                        price_cents=fill.canonical_leg_price_cents or fill.price_cents,
                        fee_cents=float(fee_dollars_to_cents_exact(fill.fee_cost)),
                    )
            except Exception as e:
                logger.warning("[FILLS-LEDGER] bankroll reconciler record_fill failed: %s", e)

            # 2026-10-01: Bridge async fills into the decision-audit
            # outcome row (post-only fills never appear in the router's
            # synchronous submit response).
            _record_entry_fill_in_audit_ledger(fill)

            # FILL-INGEST: Log fill with TRADE-TRACE linking to original edge/sizing decision
            intent = self._intents.get(fill.client_order_id) if fill.client_order_id else None
            # 2026-08-12: Log canonical side for accounting traceability.
            _can_side = fill.canonical_position_side or fill.side
            logger.info(
                "[FILL-INGEST] fill_id=%s ticker=%s side=%s count=%s price_cents=%d notional_usd=%.2f "
                "edgepct=%.4f netedgecents=%.2f band=%s regime=%s source=%s",
                fill.fill_id, fill.market_ticker, _can_side, fill.count_fp, fill.price_cents, float(fill.notional_usd),
                intent.edgepct if intent else 0.0,
                intent.netedgecents if intent else 0.0,
                intent.band if intent else "",
                intent.regime if intent else "",
                fill.fill_source
            )

            # Track deep OTM/ITM fills for deployment safety monitoring.
            # Quarantined fills have no usable price; skip these checks.
            if not _quarantined:
                deep_otm_threshold = _get_deep_otm_threshold()
                deep_itm_threshold = _get_deep_itm_threshold()
                # Defensive: Ensure thresholds are ints (profile may return dict in some cases)
                if isinstance(deep_otm_threshold, dict) and 'value' in deep_otm_threshold:
                    deep_otm_threshold = deep_otm_threshold['value']
                if not isinstance(deep_otm_threshold, int):
                    logger.warning(
                        "[DEPLOYMENT-SAFETY] Invalid deep_otm_threshold type: type=%s value=%s",
                        type(deep_otm_threshold).__name__, str(deep_otm_threshold)[:100]
                    )
                    deep_otm_threshold = 0  # Safe fallback
                if isinstance(deep_itm_threshold, dict) and 'value' in deep_itm_threshold:
                    deep_itm_threshold = deep_itm_threshold['value']
                if not isinstance(deep_itm_threshold, int):
                    logger.warning(
                        "[DEPLOYMENT-SAFETY] Invalid deep_itm_threshold type: type=%s value=%s",
                        type(deep_itm_threshold).__name__, str(deep_itm_threshold)[:100]
                    )
                    deep_itm_threshold = 100  # Safe fallback
                # Defensive: Ensure price_cents is an int before comparison (API may return dict in some cases)
                price_cents = fill.price_cents
                if not isinstance(price_cents, int):
                    logger.warning(
                        "[DEPLOYMENT-SAFETY] Invalid price_cents type for deep OTM/ITM check: ticker=%s price_cents=%s type=%s fill_id=%s",
                        fill.market_ticker, price_cents, type(price_cents).__name__, fill.fill_id
                    )
                elif price_cents < deep_otm_threshold:
                    logger.warning(
                        "[DEPLOYMENT-SAFETY] Deep OTM fill detected: ticker=%s price=%dc threshold=%dc fill_id=%s",
                        fill.market_ticker, price_cents, deep_otm_threshold, fill.fill_id
                    )
                    if SAFETY_METRICS_AVAILABLE:
                        inc_deep_otm_fill(
                            ticker=fill.market_ticker,
                            source="websocket",
                            price_cents=price_cents,
                        )
                elif price_cents > deep_itm_threshold:
                    logger.warning(
                        "[DEPLOYMENT-SAFETY] Deep ITM fill detected: ticker=%s price=%dc threshold=%dc fill_id=%s",
                        fill.market_ticker, price_cents, deep_itm_threshold, fill.fill_id
                    )
                    if SAFETY_METRICS_AVAILABLE:
                        inc_deep_itm_fill(
                            ticker=fill.market_ticker,
                            source="websocket",
                            price_cents=price_cents,
                        )

            # Session-based PnL tracking: call on_fill() for new fills
            self.on_fill(fill)

        logger.info(
            "fills_ledger ws_ingest fill_id=%s order_id=%s ticker=%s raw_side=%s raw_action=%s canonical_side=%s canonical_action=%s size=%s asset=%s src=websocket fill_source=%s",
            fill.fill_id,
            fill.order_id,
            fill.market_ticker,
            fill.side,
            fill.action,
            fill.canonical_position_side,
            fill.canonical_position_action,
            fill.count_fp,
            fill.resolved_asset(),
            fill.fill_source or "alpha",
        )
        await self._persist()

        # Task 4: Notify PnL tracker if this is a hedge fill
        if fill.fill_source == "hedge":
            await self._notify_pnl_tracker_of_hedge_fill(fill)

        # Task 7: Trigger auto-save if interval elapsed
        await self._maybe_trigger_auto_save()

        # CRITICAL FIX: Auto-export to CSV after new fills are ingested
        # This ensures trade_history_7days.csv is always up-to-date
        # 2026-12-19: same throttle as the HTTP ingest path — see that
        # comment.  A full-file rewrite per fill is seconds of event-loop
        # blockage on the spindle; the CSV is analysis convenience only.
        _csv_min_interval = float(os.environ.get(
            "MERID_FILLS_CSV_EXPORT_MIN_INTERVAL_S", "900"))
        _now_mono = time.monotonic()
        _last_export = getattr(self, "_last_csv_export_mono", 0.0)
        if _now_mono - _last_export >= _csv_min_interval:
            try:
                self.export_to_csv("trade_history_7days.csv", days=7)
                self._last_csv_export_mono = _now_mono
            except Exception as e:
                logger.warning(f"Failed to auto-export CSV after WS ingest: {e}")

        # Task 5: Validate hedge fill consistency
        if fill.fill_source == "hedge":
            validation_errors = self._validate_hedge_fill(fill)
            if validation_errors:
                logger.warning(
                    "fills_ledger hedge_fill_validation_failed fill_id=%s errors=%s",
                    fill.fill_id,
                    validation_errors
                )

        # A fill consumed by provisional promotion/sibling merge is ledger-only:
        # its signed delta already reached the position cache through the
        # provisional.  Returning False keeps the ws_bridge from publishing it
        # to the fill bus and calling position_cache.on_fill again.
        if getattr(fill, "_consumed_by_provisional", False):
            return False

        return True

    def record_intent(self, intent: OrderIntent) -> None:
        """Record an order intent before submission.

        CRITICAL FIX (2026-07-29): Extract alpha-hedge pairing metadata from intent
        for downstream tracking in hedge fills.

        CRITICAL FIX (2026-08-08): Maintain order_id -> intent_id index so fills
        ingested by Kalshi order_id alone can be canonicalized to their original
        side/action. This prevents cross-leg fill misclassification in the
        position cache (e.g. a taker 'sell no' fill that is actually a MERID
        'buy yes' being recorded as raw side=no, action=sell).

        CRITICAL FIX (2026-09-01): Merge with any existing in-memory or durable
        record so that submission-bound fields (order_id, status, fill_ids) are
        not lost when the intent is re-recorded after the exchange order_id is
        known. The post-submit ``record_intent`` in the order router was
        overwriting the durable index with a fresh ``OrderIntent`` that had no
        order_id, causing HTTP fills to become ``unmatched`` after restarts.
        """
        # Preserve the original wire-form side/action for canonicalization and
        # immutable exit classification across all fill paths.
        if not getattr(intent, "original_side", None):
            intent.original_side = intent.side
        if not getattr(intent, "original_action", None):
            intent.original_action = intent.action

        # Merge with any existing record so we do not regress learned state.
        existing = self._intents.get(intent.intent_id)
        if existing is None:
            existing = self._durable_intent_index.get(intent.intent_id)
        if existing is not None:
            _merge_intent_from_existing(intent, existing)

        self._intents[intent.intent_id] = intent
        if intent.order_id:
            self._intents_by_order_id[intent.order_id] = intent.intent_id
        # Index client_order_id -> intent_id.  The client_order_id is what Kalshi
        # echoes back on fills, so this is the primary correlation boundary.
        client_order_id = getattr(intent, "client_order_id", None) or intent.intent_id
        if client_order_id:
            self._intents_by_client_order_id[client_order_id] = intent.intent_id
        # 2026-08-12: The client_tag (idempotency/dedup key) may differ from the
        # wire client_order_id.  Index it too so order_id -> client_tag recovery
        # resolves correctly.
        client_tag = getattr(intent, "client_tag", None)
        if client_tag and client_tag != client_order_id:
            self._intents_by_client_order_id[client_tag] = intent.intent_id
        # Persist a lightweight durable index so fills arriving after the full
        # intent object is pruned can still be canonicalized and classified.
        self._durable_intent_index[intent.intent_id] = _intent_to_durable(intent)
        self._persist_durable_intent_index()
        # CRITICAL FIX (2026-07-29): Log hedge pairing metadata for debugging
        if intent.metadata and "paired_alpha_id" in intent.metadata:
            logger.debug(
                "[INTENT-PAIRING] Recorded hedge intent with pairing metadata: intent_id=%s paired_alpha_id=%s paired_alpha_fill_id=%s",
                intent.intent_id[:8] if intent.intent_id else None,
                intent.metadata.get("paired_alpha_id", "")[:8] if intent.metadata.get("paired_alpha_id") else None,
                intent.metadata.get("paired_alpha_fill_id", "")[:8] if intent.metadata.get("paired_alpha_fill_id") else None,
            )
        logger.debug(f"Recorded intent: {intent.intent_id} for {intent.ticker}")
        # Prune stale intents to prevent unbounded growth (runs every 100 adds)
        if len(self._intents) % 100 == 0:
            self._prune_stale_intents()

    def _validate_hedge_fill(self, fill: KalshiFill) -> List[str]:
        """Validate a hedge fill for consistency.

        Task 5: Check hedge fill metadata for consistency.

        Args:
            fill: The KalshiFill to validate

        Returns:
            List of validation error messages (empty if valid)
        """
        errors = []

        # Check for missing hedge_reason
        if not fill.hedge_reason:
            errors.append("missing_hedge_reason")

        # Check for invalid hedge_reason format
        if fill.hedge_reason and not any(
            prefix in fill.hedge_reason
            for prefix in ["cross_asset", "direct", "timeframe", "unwind"]
        ):
            errors.append(f"unrecognized_hedge_reason_format: {fill.hedge_reason}")

        # Check client_order_id has HEDGE_ prefix
        if fill.client_order_id and not fill.client_order_id.startswith("HEDGE_"):
            errors.append("client_order_id_missing_HEDGE_prefix")

        # Check for orphaned hedge (no related_alpha_fill_id when expected)
        if fill.hedge_reason and "cross_asset" in fill.hedge_reason:
            # Cross-asset hedges should have a related alpha fill
            if not fill.related_alpha_fill_id:
                # This might be a new hedge, so only warn if it's old
                age_hours = (datetime.now(timezone.utc) - fill.created_time).total_seconds() / 3600
                if age_hours > 1:
                    errors.append(f"orphaned_cross_asset_hedge_age_{age_hours:.1f}h")

        return errors

    # Task 4: PnL tracker integration methods
    def set_pnl_tracker(self, tracker: "HedgePnLTracker") -> None:
        """Set the PnL tracker for hedge fill callbacks.

        Task 4: Enables automatic PnL tracking when hedge fills are recorded.
        """
        self._pnl_tracker = tracker
        logger.info("PnL tracker registered with fills ledger")

    # Task 7: Persistence manager integration methods
    def set_persistence_manager(self, manager: "HedgePersistenceManager") -> None:
        """Set the persistence manager for auto-save triggers.

        Task 7: Enables automatic persistence of hedge fills.
        """
        self._persistence_manager = manager
        logger.info("Persistence manager registered with fills ledger")

    async def _maybe_trigger_auto_save(self) -> None:
        """Trigger auto-save if interval has elapsed.

        Task 7: Periodic auto-save of hedge state for recovery.
        """
        if not self._persistence_manager or not self._pnl_tracker:
            return

        now = datetime.now(timezone.utc)
        if self._last_auto_save is None:
            self._last_auto_save = now
            return

        elapsed_minutes = (now - self._last_auto_save).total_seconds() / 60
        if elapsed_minutes >= self._auto_save_interval_minutes:
            try:
                # Get hedge fills only
                hedge_fills = self.get_hedge_fills(limit=10000)
                # BUG-FIX: Call save_all() instead of non-existent methods
                # HedgePersistenceManager.save_all() handles both fills and tracker
                self._persistence_manager.save_all(hedge_fills, self._pnl_tracker)
                self._last_auto_save = now
                logger.debug(f"Auto-saved {len(hedge_fills)} hedge fills and PnL state")
            except Exception as e:
                logger.warning(f"Auto-save failed: {e}")

    async def _notify_pnl_tracker_of_hedge_fill(self, fill: KalshiFill) -> None:
        """Notify PnL tracker of a new hedge fill.

        Task 4: Creates PnL record when hedge fill is ingested.
        """
        if not self._pnl_tracker:
            return

        try:
            # CRITICAL FIX (2026-07-29): Call confirm_hedge_fill to track fill confirmation and latency
            # This enables the new hedge fill confirmation tracking and latency metrics features
            self._pnl_tracker.confirm_hedge_fill(fill.fill_id)

            # Check if this fill is linked to an alpha fill
            if fill.related_alpha_fill_id:
                # This is a closing hedge fill - record the exit
                # BUG-FIX: Extract price_cents and count from fill, not pass fill object
                self._pnl_tracker.record_hedge_exit(
                    hedge_fill_id=fill.fill_id,
                    exit_price_cents=fill.price_cents,
                    exit_count=float(fill.count_fp),
                )
            else:
                # This is an opening hedge fill - create a new record
                # Need to find the related alpha fill from hedge_reason
                # Format: "cross_asset_SOL_to_BTC" or "direct_BTC"
                alpha_fill_id = None
                if fill.hedge_reason and "cross_asset" in fill.hedge_reason:
                    # Extract source asset from reason
                    parts = fill.hedge_reason.split("_")
                    if len(parts) >= 3:
                        # Find recent alpha fills for that asset
                        source_asset = parts[2]  # e.g., "SOL" from "cross_asset_SOL_to_BTC"
                        alpha_fills = self.get_alpha_fills(limit=100)
                        for alpha_fill in alpha_fills:
                            if source_asset in alpha_fill.market_ticker:
                                alpha_fill_id = alpha_fill.fill_id
                                break

                if alpha_fill_id:
                    # BUG-FIX: Match create_record signature exactly (no notional params)
                    _can_side = fill.canonical_position_side or fill.side
                    self._pnl_tracker.create_record(
                        alpha_fill_id=alpha_fill_id,
                        alpha_ticker=fill.market_ticker,  # Use hedge ticker as proxy for alpha
                        alpha_side=_can_side,
                        alpha_entry_price_cents=fill.price_cents,
                        alpha_entry_count=float(fill.count_fp),
                        hedge_fill_id=fill.fill_id,
                        hedge_ticker=fill.market_ticker,
                        hedge_side=_can_side,
                        hedge_entry_price_cents=fill.price_cents,
                        hedge_entry_count=float(fill.count_fp),
                        hedge_reason=fill.hedge_reason or "unknown",
                    )
        except Exception as e:
            logger.warning(f"Failed to notify PnL tracker of hedge fill {fill.fill_id}: {e}")

    def _prune_stale_intents(self) -> None:
        """Remove full OrderIntent objects that are terminal+old or just very old.

        The order_id and client_order_id -> intent_id correlation indices are
        intentionally kept much longer (up to 24h for terminal intents) because
        Kalshi's HTTP /portfolio/fills poller can deliver a fill confirmation
        minutes or hours after the WebSocket fill already closed the intent.
        Removing the index too early causes the circuit breaker to see an
        unmatched live fill and halt trading.
        """
        now = datetime.now(timezone.utc)
        _terminal = {"filled", "cancelled", "rejected", "expired"}
        # Terminal intents are kept for 24h so late HTTP confirmations can resolve.
        # Non-terminal intents are kept for 1h to cover slow fills/resting orders.
        _terminal_ttl = 86400.0
        _non_terminal_ttl = 3600.0
        to_delete = [
            iid for iid, intent in self._intents.items()
            if (
                (intent.status in _terminal and (now - intent.created_at).total_seconds() > _terminal_ttl)
                or (intent.status not in _terminal and (now - intent.created_at).total_seconds() > _non_terminal_ttl)
            )
        ]
        for iid in to_delete:
            intent = self._intents[iid]
            # Keep the durable lightweight index for fill classification even after
            # the full object is pruned, but only for terminal filled/cancelled
            # intents where a later HTTP confirmation is plausible.
            if intent.status in _terminal:
                self._durable_intent_index[iid] = _intent_to_durable(intent)
            # DO NOT delete the order_id/client_order_id correlation indices here.
            # They are pruned separately when the durable index is evicted.
            del self._intents[iid]
        if to_delete:
            logger.debug("Pruned %d stale full intents (remaining=%d)", len(to_delete), len(self._intents))
        # Evict durable indices older than 7 days to prevent unbounded growth.
        _durable_ttl = 7 * 86400.0
        stale_durable = [
            iid for iid, d in self._durable_intent_index.items()
            if (now - datetime.fromisoformat(d["created_at"])).total_seconds() > _durable_ttl
        ]
        for iid in stale_durable:
            durable = self._durable_intent_index.pop(iid, {})
            order_id = durable.get("order_id")
            client_order_id = durable.get("client_order_id")
            client_tag = durable.get("client_tag")
            if order_id and self._intents_by_order_id.get(order_id) == iid:
                del self._intents_by_order_id[order_id]
            for key in (client_order_id, client_tag):
                if key and self._intents_by_client_order_id.get(key) == iid:
                    del self._intents_by_client_order_id[key]
        if stale_durable:
            self._persist_durable_intent_index()
            logger.debug("Evicted %d durable intent indices", len(stale_durable))

    def _load_durable_intent_index(self) -> None:
        """Load the durable intent index from disk."""
        try:
            if not self._durable_index_path.exists():
                return
            with open(self._durable_index_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if not isinstance(payload, dict):
                return
            for iid, record in payload.items():
                if not isinstance(record, dict):
                    continue
                self._durable_intent_index[iid] = record
                # Rebuild the fast correlation indices.
                order_id = record.get("order_id")
                if order_id:
                    self._intents_by_order_id[order_id] = iid
                client_order_id = record.get("client_order_id")
                if client_order_id:
                    self._intents_by_client_order_id[client_order_id] = iid
                client_tag = record.get("client_tag")
                if client_tag and client_tag != client_order_id:
                    self._intents_by_client_order_id[client_tag] = iid
            logger.debug("Loaded %d durable intent indices", len(self._durable_intent_index))
        except Exception as exc:
            logger.warning("[FILLS-LEDGER] Failed to load durable intent index: %s", exc)

    def _persist_durable_intent_index(self) -> None:
        """Persist the durable intent index to disk."""
        try:
            self._durable_index_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._durable_index_path, "w", encoding="utf-8") as f:
                json.dump(self._durable_intent_index, f, default=_json_default)
        except Exception as exc:
            logger.warning("[FILLS-LEDGER] Failed to persist durable intent index: %s", exc)

    def _maybe_load_fills(self) -> None:
        """Ensure fills are loaded from DB before we make duplicate decisions.

        The HTTP poller and WebSocket paths may be the first callers of the
        ledger in a new process, before ``fills_poller`` has run.  Loading here
        prevents us from treating known fills as new and tripping the circuit
        breaker.
        """
        if self._loaded_count == 0:
            try:
                asyncio.get_running_loop()
                # Async context: schedule load if not already running.
                # We cannot await here, so we set a flag and let the next async
                # caller load.  Synchronous paths can call this before an async
                # loop exists.
            except RuntimeError:
                pass

    async def ensure_loaded(self) -> int:
        """Async public accessor to trigger a DB load exactly once.

        Shares one in-flight task across all callers: without this guard a
        backgrounded startup restore and the first ingest's ensure_loaded()
        spawn two concurrent load_from_db() passes, doubling work and
        interleaving writes into self._fills and its secondary indexes.
        A failed task is cleared so the next caller retries cleanly.
        """
        if self._load_complete:
            return self._loaded_count
        task = self._load_task
        if task is None or task.done():
            task = asyncio.create_task(self.load_from_db(), name="fills-ledger-load")
            self._load_task = task
        try:
            self._loaded_count = await task
        finally:
            if task.done() and task.exception() is not None:
                self._load_task = None
        return self._loaded_count

    def update_intent_status(self, intent_id: str, status: str,
                            order_id: Optional[str] = None,
                            client_order_id: Optional[str] = None) -> None:
        """Update intent status (submitted, rejected, etc.)."""
        if intent_id in self._intents:
            intent = self._intents[intent_id]
            intent.status = status
            if order_id:
                intent.order_id = order_id
                # CRITICAL FIX (2026-08-08): Index order_id once it is known.
                self._intents_by_order_id[order_id] = intent.intent_id
            if client_order_id:
                intent.client_order_id = client_order_id
                self._intents_by_client_order_id[client_order_id] = intent.intent_id
                client_tag = getattr(intent, "client_tag", None)
                if client_tag and client_tag != client_order_id:
                    self._intents_by_client_order_id[client_tag] = intent.intent_id
            intent.last_update = datetime.now(timezone.utc)
            # 2026-08-12: Keep durable index in sync so restarts and pruning do not
            # lose the order_id/client_id -> intent_id mapping.
            self._durable_intent_index[intent_id] = _intent_to_durable(intent)
            self._persist_durable_intent_index()

    def get_fills(self,
                  since: Optional[datetime] = None,
                  market_ticker: Optional[str] = None,
                  agent_id: Optional[str] = None,
                  asset: Optional[str] = None,
                  limit: int = 500) -> List[KalshiFill]:
        """Query fills with filters."""
        # Take snapshot to avoid dict mutation during iteration
        fills = list(self._fills.values())

        if since:
            fills = [f for f in fills if f.created_time >= since]
        if market_ticker:
            fills = [f for f in fills if f.market_ticker == market_ticker]
        if agent_id:
            fills = [f for f in fills if f.agent_id == agent_id]
        if asset:
            fills = [f for f in fills if f.asset == asset]

        # Sort by created_time descending
        fills.sort(key=lambda f: f.created_time, reverse=True)
        return fills[:limit]

    def get_fill_by_id(self, fill_id: str) -> Optional[KalshiFill]:
        """Get a single fill by ID."""
        return self._fills.get(fill_id)

    # ── CANONICAL EXECUTION VIEW (2026-10-08 accounting repair) ────────────
    # One authoritative view for position reconstruction, realized P&L,
    # daily/window loss controls, allocation reservations, dashboards, and
    # audit consumers.  Router intent/mirror rows remain in the ledger for
    # observability but never contribute cash flows or position deltas here.
    #
    # Row classification:
    #   authoritative — venue-evidenced fills: ingestion_source is not a
    #     router mirror, OR the row was promoted/confirmed by REST
    #     (``confirmed_by_rest``).  Deduplicated by ``trade_id`` (Kalshi's
    #     unique per-fill identifier) so a REST+WS pair applies once while
    #     multiple fractional fills on one ``order_id`` all survive.
    #   provisional — ``live_router_*`` / ``order_router`` mirror rows with
    #     no venue twin yet.  Recorded for observability and pending-exposure
    #     tracking; excluded from cash/exposure until a venue fill confirms.
    #   excluded — superseded router mirrors (venue twin exists: counting
    #     them double-applies one economic fill) and duplicate ``trade_id``
    #     rows.
    _VENUE_EVIDENCED_SOURCES = frozenset({
        "http_poller", "websocket", "backfill", "db_restore",
        "manual_operator_close", "settlement", "reconciliation",
    })

    def _build_order_rows_index(self) -> Dict[Any, list]:
        """order_id -> sibling rows, for same-order conflict checks.

        2026-11-04: ``_order_rows_conflict`` scanned the whole ledger per fill
        — O(n²) per ``summary()`` call — which pinned the uvicorn loop for
        seconds per ``/api/kalshi/risk`` request ("backend unreachable").
        """
        idx: Dict[Any, list] = {}
        for row in tuple(self._fills.values()) + tuple(
            self._superseded_mirror_fills.values()
        ):
            oid = getattr(row, "order_id", None)
            if oid:
                idx.setdefault(oid, []).append(row)
        return idx

    def _order_rows_conflict(self, fill: KalshiFill, order_index: Any = None) -> bool:
        """True when authoritative venue rows on one order disagree in direction.

        Router mirrors are locally synthesized intent/ack evidence, not venue
        executions; older mirrors may also be in counterparty form.  They must
        never erase an otherwise authoritative exchange fill from canonical
        accounting.  A genuine conflict is instead limited to incompatible
        venue rows on the same single-sided order (for example two authoritative
        siblings with opposite signed YES deltas), which cannot both be true.
        """
        oid = getattr(fill, "order_id", None)
        if not oid:
            return False
        siblings = (
            order_index.get(oid, ())
            if order_index is not None
            else tuple(self._fills.values()) + tuple(
                self._superseded_mirror_fills.values()
            )
        )
        positive = False
        negative = False
        for other in siblings:
            if getattr(other, "order_id", None) != oid:
                continue
            fid2 = str(getattr(other, "fill_id", "") or "")
            src2 = (getattr(other, "ingestion_source", "") or "").lower()
            if fid2.startswith("live_router_") or src2 == "order_router":
                continue
            d = getattr(other, "canonical_yes_delta_cc", 0) or 0
            if d > 0:
                positive = True
            elif d < 0:
                negative = True
        return positive and negative

    def _canonical_fill_class(
        self,
        fill: KalshiFill,
        order_index: Any = None,
        duplicate_loser_ids: Optional[set] = None,
    ) -> str:
        fid = str(getattr(fill, "fill_id", "") or "")
        lr = (getattr(fill, "liquidity_role", "") or "").lower()
        if lr == "settlement" or fid.startswith("settlement:"):
            return "non_execution"
        if duplicate_loser_ids and fid in duplicate_loser_ids:
            return "excluded"
        src = (getattr(fill, "ingestion_source", "") or "").lower()
        if self._order_rows_conflict(fill, order_index):
            return "excluded"
        # Direction/correlation-untrusted rows are forensic evidence, not
        # executable accounting.  They must not contribute proceeds or signed
        # exposure to canonical totals merely because they arrived over REST;
        # reclassification/backfill is the only path back to authoritative.
        state = getattr(fill, "canonicalization_state", None)
        if state not in TRUSTED_CANONICALIZATION_STATES:
            return "excluded"
        if self._is_superseded_live_router_fill(fill, order_index):
            return "excluded"
        if fid.startswith("live_router_") or src == "order_router":
            return "provisional"
        return "authoritative"

    def _canonical_duplicate_loser_ids(
        self,
        fills: Optional[List[KalshiFill]] = None,
        order_index: Any = None,
    ) -> set:
        """Return duplicate ``trade_id`` rows that must not count economically.

        This uses the same winner ordering as ``get_canonical_fills``: a
        REST-confirmed copy wins over a WS/derived copy, then fill time and
        insertion order break ties.  The loser remains in the raw ledger as
        evidence but is excluded from every cash/exposure reconstruction.
        """
        candidates = []
        for row in list(fills if fills is not None else self._fills.values()):
            if self._canonical_fill_class(row, order_index=order_index) == "authoritative":
                candidates.append(row)
        candidates.sort(key=lambda f: (0 if f.confirmed_by_rest else 1, f.created_time))
        seen: Dict[str, KalshiFill] = {}
        losers = set()
        for row in candidates:
            key = str(getattr(row, "trade_id", None) or getattr(row, "fill_id", "") or "")
            if key and key in seen:
                losers.add(str(getattr(row, "fill_id", "") or ""))
                continue
            if key:
                seen[key] = row
        return losers

    def _canonical_indexes(self, fills: Optional[List[KalshiFill]] = None) -> Tuple[Any, set]:
        order_index = self._build_order_rows_index()
        return order_index, self._canonical_duplicate_loser_ids(fills=fills, order_index=order_index)

    def get_canonical_fills(
        self,
        since: Optional[datetime] = None,
        market_ticker: Optional[str] = None,
        agent_id: Optional[str] = None,
        asset: Optional[str] = None,
    ) -> "CanonicalFillsView":
        """Authoritative execution view; see class contract above."""
        auth, prov, excl = [], [], []
        _gcf_order_idx, _gcf_dup_losers = self._canonical_indexes()
        for f in list(self._fills.values()):
            if since is not None:
                try:
                    if f.created_time < since:
                        continue
                except TypeError:
                    pass  # mixed tz-naive/aware — include rather than drop
            if market_ticker and f.market_ticker != market_ticker:
                continue
            if agent_id and f.agent_id != agent_id:
                continue
            if asset and f.asset != asset:
                continue
            cls = self._canonical_fill_class(
                f,
                order_index=_gcf_order_idx,
                duplicate_loser_ids=_gcf_dup_losers,
            )
            (auth if cls == "authoritative" else
             prov if cls == "provisional" else excl).append(f)

        # Dedup by unique venue fill identifier (trade_id falls back to
        # fill_id).  Venue-confirmed rows win over derived/WS-only copies.
        seen_tids: Dict[str, KalshiFill] = {}
        deduped: List[KalshiFill] = []
        auth.sort(key=lambda f: (0 if f.confirmed_by_rest else 1, f.created_time))
        for f in auth:
            tid = str(getattr(f, "trade_id", None) or getattr(f, "fill_id", "") or "")
            if tid and tid in seen_tids:
                excl.append(f)
                continue
            if tid:
                seen_tids[tid] = f
            deduped.append(f)
        deduped.sort(key=lambda f: f.created_time)
        prov.sort(key=lambda f: f.created_time)
        excl.sort(key=lambda f: f.created_time)
        return CanonicalFillsView(
            authoritative=deduped, provisional=prov, excluded=excl)

    def unresolved_router_fills(
        self,
        since: Optional[datetime] = None,
        min_age_seconds: float = 0.0,
        max_age_seconds: Optional[float] = None,
        live_only: bool = True,
    ) -> List[KalshiFill]:
        """Provisional router-mirror rows still lacking venue confirmation.

        A non-empty result means execution accounting is unresolved for those
        rows: the venue may still deliver the authoritative fill, or the row
        may be a phantom that must be reconciled.  ``min_age_seconds`` gives
        normal confirmation latency a grace window; ``max_age_seconds``
        bounds the window so historical artifacts don't count as live
        accounting ambiguity.
        """
        view = self.get_canonical_fills(since=since)
        now = datetime.now(timezone.utc)
        out = []
        for f in view.provisional:
            if live_only and getattr(f, "is_live", None) is False:
                continue
            try:
                age = (now - f.created_time).total_seconds()
            except Exception:
                age = None
            if min_age_seconds > 0 and age is not None and age < min_age_seconds:
                continue
            if max_age_seconds is not None and age is not None and age > max_age_seconds:
                continue
            out.append(f)
        return out

    def get_fills_by_market(self, market_id: str) -> List[KalshiFill]:
        """Get all fills for a specific market (ticker).

        Args:
            market_id: Market ticker (e.g., "KXBTC15M-26AUG241245-45").

        Returns:
            List of KalshiFill objects for the market, sorted by created_time ascending.
        """
        fill_ids = self._fills_by_market.get(market_id, [])
        fills = [self._fills.get(fid) for fid in fill_ids]
        # Filter out any missing/None entries (should not happen, but guard against races)
        fills = [f for f in fills if f is not None]
        fills.sort(key=lambda f: f.created_time)
        return fills

    def _resolve_intent_id_for_fill(self, fill: KalshiFill) -> Optional[str]:
        """Resolve the originating intent_id for a fill using current indices.

        Mirrors the durable/pending lookup used by ``lookup()``, but returns the
        intent_id so the fill can be reclassified when its identity becomes known.
        """
        client_order_id = fill.client_order_id
        order_id = fill.order_id

        if client_order_id and client_order_id in self._intents:
            return client_order_id
        if client_order_id and client_order_id in self._intents_by_client_order_id:
            return self._intents_by_client_order_id[client_order_id]
        if order_id and order_id in self._intents_by_order_id:
            return self._intents_by_order_id[order_id]

        # Try to recover client_order_id from the position_cache mapping, then
        # re-check the durable indices.
        if order_id and not client_order_id:
            client_order_id = self._recover_client_order_id_for_order_id(order_id)
            if client_order_id:
                if client_order_id in self._intents:
                    return client_order_id
                if client_order_id in self._intents_by_client_order_id:
                    return self._intents_by_client_order_id[client_order_id]

        # Final fallback: the pending-order registry (recent submissions) and the
        # durable intent index.
        for key in (client_order_id, order_id):
            if not key:
                continue
            resolved_intent_id = self._resolve_intent_from_pending_order(key, lookback_seconds=30)
            if resolved_intent_id and (
                resolved_intent_id in self._intents
                or resolved_intent_id in self._durable_intent_index
            ):
                return resolved_intent_id
        return None

    def _maybe_reclassify_unmatched(
        self,
        fill: KalshiFill,
    ) -> bool:
        """Reclassify an unmatched fill when its identity can now be resolved.

        Returns True if the fill was reclassified. This is deliberately
        synchronous: it updates only in-memory state. Persistence is the caller's
        responsibility (HTTP ingest calls ``_persist()`` at the end of the batch).
        """
        if not fill.unmatched:
            return False
        # Identity reclassification is only valid for a fill whose economics
        # were already trusted and whose sole defect was correlation.  Side
        # conflicts, proceeds/count inconsistencies, and venue post-position
        # divergence are economic evidence problems: resolving the intent id
        # does not resolve them, and clearing the quarantine here would launder
        # them into positions/PnL.  Those rows require explicit canonical
        # repair/reconciliation instead.
        if fill.canonicalization_state not in TRUSTED_CANONICALIZATION_STATES:
            logger.warning(
                "[FILLS-LEDGER-RECLASSIFY-REFUSED] fill_id=%s state=%s reason=%s - "
                "identity resolution cannot clear economic quarantine",
                fill.fill_id,
                fill.canonicalization_state,
                fill.unmatched_reason,
            )
            return False
        resolved_intent_id = self._resolve_intent_id_for_fill(fill)
        if not resolved_intent_id:
            return False

        fill.intent_id = resolved_intent_id
        fill.unmatched = False
        fill.unmatched_reason = None

        # Backfill canonical side/action if the original payload left them untrusted.
        _canonical_updated = False
        intent = _intent_or_durable(self, resolved_intent_id)
        if intent:
            _original_side = (getattr(intent, "original_side", None) or "").strip()
            if _original_side:
                try:
                    _intent_target_side, _intent_action = parse_kalshi_side(_original_side)
                except Exception:
                    # CRITICAL FIX (2026-09-21): no "yes" default — a missing intent
                    # side must fail the ("yes","no") membership guard below rather
                    # than stamp a fabricated canonical_position_side.
                    _intent_target_side = (getattr(intent, "side", "") or "").lower()
                    _intent_action = (getattr(intent, "action", "") or "").lower()
            else:
                _intent_target_side = (getattr(intent, "side", "") or "").lower()
                _intent_action = (getattr(intent, "action", "") or "").lower()

            if fill.canonical_position_action not in ("buy", "sell") and _intent_action in ("buy", "sell"):
                fill.canonical_position_action = _intent_action
                _canonical_updated = True
            if fill.canonical_position_side not in ("yes", "no") and _intent_target_side in ("yes", "no"):
                fill.canonical_position_side = _intent_target_side
                _canonical_updated = True

        logger.info(
            "[FILLS-LEDGER-RECLASSIFY] fill_id=%s intent_id=%s "
            "canonical_updated=%s; unmatched=False",
            fill.fill_id, resolved_intent_id, _canonical_updated,
        )
        return True

    async def _resolve_intent_for_unmatched_fill_via_exchange(
        self,
        fill: KalshiFill,
    ) -> Optional[str]:
        """Last-resort lookaside: query Kalshi for the order_id to recover client_order_id.

        Kalshi's HTTP /portfolio/fills payload omits ``client_order_id``.  When the
        order-router timeout or a process restart prevented the local
        ``order_id -> client_order_id`` mapping from being recorded, an unmatched fill
        can be healed by fetching the original order detail and using our durable
        ``OrderAttemptStore`` to recover the ``intent_id``.

        This is intentionally bounded: it makes a single ``GET /portfolio/orders/{id}``
        call and only updates the in-memory/durable correlation indices.  It does not
        place, cancel, or modify any live order.
        """
        if not fill.order_id:
            return None

        # Avoid repeated exchange lookaside for the same fill within a short window.
        _last_attempt = getattr(fill, "_exchange_resolve_attempted_at", 0.0)
        _now = time.time()
        if _now - _last_attempt < 30.0:
            return None
        fill._exchange_resolve_attempted_at = _now

        try:
            from merid.event_venues.kalshi.client import get_kalshi_client
            from merid.event_venues.kalshi.order_attempt_store import OrderAttemptStore
            from merid.event_venues.kalshi.position_cache import get_position_cache

            client = get_kalshi_client()
            _LOOKASIDE_TIMEOUT = float(
                os.environ.get("MERID_FILL_RESOLVE_EXCHANGE_TIMEOUT_SECONDS", "5.0")
            )

            order_result = await asyncio.wait_for(
                client.get_order_result(fill.order_id),
                timeout=_LOOKASIDE_TIMEOUT,
            )
            if not order_result or not order_result.success or not order_result.data:
                return None

            placed = order_result.data
            raw = getattr(placed, "raw_data", {}) or {}
            exchange_client_order_id = raw.get("client_order_id")
            if not exchange_client_order_id:
                return None

            # Recover intent_id from the durable attempt store.
            # Entry attempts live in ``order_attempts``; exit attempts live in
            # ``exit_order_attempts``.  Either may be the source of the client id.
            store = OrderAttemptStore()
            _resolved_intent_id: Optional[str] = None
            _resolved_client_tag: Optional[str] = None
            _is_exit = False

            attempt = store.get_by_client_order_id(exchange_client_order_id)
            if attempt is not None:
                _resolved_intent_id = attempt.intent_id
                _resolved_client_tag = attempt.client_tag

            # The order-identity layer also persists exit_* client_order_ids
            # into order_attempts, so an exit fill can resolve there first.
            # Always consult the exit-attempt table: it owns the exit lifecycle
            # and must be promoted when the exchange confirms the order.
            exit_attempt = store.get_exit_attempt_by_client_order_id(exchange_client_order_id)
            if exit_attempt is not None:
                if _resolved_intent_id is None:
                    _resolved_intent_id = exit_attempt.exit_intent_id
                _resolved_client_tag = exit_attempt.client_order_id
                _is_exit = True
                # The exchange has now confirmed the order existed; promote the
                # durable exit attempt to ACKNOWLEDGED_LATE and record the
                # exchange order id so future HTTP fills resolve locally.
                try:
                    from merid.event_venues.kalshi.order_attempt_store import ExitOrderAttemptState
                    store.transition_exit_attempt(
                        exit_attempt.attempt_id,
                        ExitOrderAttemptState.ACKNOWLEDGED_LATE.value,
                        actor="fills_ledger",
                        reason="exchange_lookaside_confirmed_order",
                        exchange_order_id=fill.order_id,
                    )
                except Exception:
                    logger.debug(
                        "[FILLS-LEDGER-RESOLVE] Failed to promote exit attempt to ACKNOWLEDGED_LATE"
                    )
            elif (
                str(exchange_client_order_id).startswith("exit_")
                or str(_resolved_intent_id or "").startswith("intent_exit")
            ):
                # No durable exit-attempt row, but the identifiers are
                # unambiguous: label the fill as an exit so downstream
                # accounting does not treat it as an entry-side fill.
                _is_exit = True

            if not _resolved_intent_id:
                # We at least know the client_order_id now, so record the order_id
                # mapping for downstream correlation even without the intent.
                self.record_pending_order(
                    client_order_id=exchange_client_order_id,
                    order_id=fill.order_id,
                )
                try:
                    cache = get_position_cache()
                    if cache is not None:
                        cache.register_order_id_mapping(
                            fill.order_id, exchange_client_order_id
                        )
                except Exception:
                    pass
                return None

            # Register all known identity aliases so the fill can be reclassified.
            _client_tag = _resolved_client_tag or exchange_client_order_id
            self.record_pending_order(
                client_order_id=exchange_client_order_id,
                client_order_ids=[exchange_client_order_id, _client_tag],
                order_id=fill.order_id,
                intent_id=_resolved_intent_id,
            )

            try:
                cache = get_position_cache()
                if cache is not None:
                    cache.register_order_id_mapping(
                        fill.order_id,
                        exchange_client_order_id,
                        client_tag=_client_tag,
                    )
            except Exception:
                pass

            logger.info(
                "[FILLS-LEDGER-RESOLVE] Recovered unmatched fill from exchange "
                "fill_id=%s order_id=%s client_order_id=%s intent_id=%s is_exit=%s",
                fill.fill_id,
                fill.order_id,
                exchange_client_order_id,
                _resolved_intent_id,
                _is_exit,
            )
            return _resolved_intent_id

        except asyncio.TimeoutError:
            logger.warning(
                "[FILLS-LEDGER-RESOLVE] Exchange lookaside timeout for fill_id=%s order_id=%s",
                fill.fill_id,
                fill.order_id,
            )
            return None
        except Exception as exc:
            logger.debug(
                "[FILLS-LEDGER-RESOLVE] Exchange lookaside failed for fill_id=%s order_id=%s: %s",
                fill.fill_id,
                fill.order_id,
                exc,
            )
            return None

    async def get_fill_resolution_state(self, fill_id: str) -> Optional[Dict[str, Any]]:
        """Return the resolution state of a fill for the trading-circuit-breaker.

        If the fill is marked ``unmatched`` but its ``client_order_id`` or
        ``order_id`` can now be resolved to a known or recently-submitted intent,
        the ledger is updated and the fill is reclassified as matched.  The
        canonical side/action/price are preserved; only the identity link and
        quarantine flag are corrected.

        As a last resort before declaring a fill unresolved, this method queries the
        exchange for the order detail by ``order_id``.  This heals the common race
        where a create-order response is lost but the order was actually placed and
        filled.
        """
        fill = self._fills.get(fill_id)
        if not fill:
            return None

        if not fill.unmatched:
            return {
                "found": True,
                "resolved": True,
                "unmatched": False,
                "unmatched_reason": None,
                "intent_id": fill.intent_id,
            }

        # AGENTS invariant: before declaring a fill unmatched, perform durable intent
        # lookup and a bounded pending-intent grace lookup.  Extend that with a
        # bounded exchange-order lookaside so that lost-ack fills can be recovered.
        if not fill.client_order_id:
            await self._resolve_intent_for_unmatched_fill_via_exchange(fill)

        resolved = self._maybe_reclassify_unmatched(fill)
        if not resolved:
            return {
                "found": True,
                "resolved": False,
                "unmatched": True,
                "unmatched_reason": fill.unmatched_reason,
                "intent_id": None,
            }

        await self._persist()
        return {
            "found": True,
            "resolved": True,
            "unmatched": False,
            "unmatched_reason": None,
            "intent_id": fill.intent_id,
        }

    def count_unmatched_fills(self, since: Optional[datetime] = None) -> int:
        """Count unresolved unmatched fills, optionally since a timestamp."""
        count = 0
        for fill in self._fills.values():
            if not fill.unmatched:
                continue
            if since is not None and fill.created_time < since:
                continue
            count += 1
        return count

    def get_slippage_stats(self, asset: Optional[str] = None,
                          since: Optional[datetime] = None) -> Dict[str, Dict[str, float]]:
        """Get per-coin slippage statistics.

        Args:
            asset: Optional asset filter (BTC, ETH, SOL, XRP, DOGE)
            since: Optional time filter

        Returns:
            Dict mapping asset -> stats dict with keys:
            - count: number of fills with slippage data
            - mean_slippage_cents: average slippage in cents
            - max_slippage_cents: maximum slippage in cents
            - min_slippage_cents: minimum slippage in cents
            - total_slippage_cents: sum of all slippage
        """
        fills = list(self._fills.values())

        if since:
            fills = [f for f in fills if f.created_time >= since]
        if asset:
            fills = [f for f in fills if f.asset == asset]

        # Group by asset
        stats_by_asset: Dict[str, Dict[str, float]] = {}
        for fill in fills:
            if fill.asset and fill.slippage_cents is not None:
                if fill.asset not in stats_by_asset:
                    stats_by_asset[fill.asset] = {
                        "count": 0,
                        "mean_slippage_cents": 0.0,
                        "max_slippage_cents": float('-inf'),
                        "min_slippage_cents": float('inf'),
                        "total_slippage_cents": 0.0,
                    }

                stats = stats_by_asset[fill.asset]
                stats["count"] += 1
                stats["total_slippage_cents"] += fill.slippage_cents
                stats["max_slippage_cents"] = max(stats["max_slippage_cents"], fill.slippage_cents)
                stats["min_slippage_cents"] = min(stats["min_slippage_cents"], fill.slippage_cents)

        # Compute means
        for asset_stats in stats_by_asset.values():
            if asset_stats["count"] > 0:
                asset_stats["mean_slippage_cents"] = asset_stats["total_slippage_cents"] / asset_stats["count"]
            else:
                asset_stats["mean_slippage_cents"] = 0.0

        return stats_by_asset

    def get_fill_rate_stats(self, asset: Optional[str] = None,
                           since: Optional[datetime] = None) -> Dict[str, Dict[str, float]]:
        """Get per-coin fill rate statistics.

        Fill rate = (number of fills) / (number of order intents)

        Args:
            asset: Optional asset filter (BTC, ETH, SOL, XRP, DOGE)
            since: Optional time filter

        Returns:
            Dict mapping asset -> stats dict with keys:
            - intents: number of order intents
            - fills: number of fills
            - fill_rate: fills / intents (0.0 to 1.0)
            - partial_fills: number of partially filled orders
        """
        intents = list(self._intents.values())
        fills = list(self._fills.values())

        if since:
            intents = [i for i in intents if i.created_at >= since]
            fills = [f for f in fills if f.created_time >= since]

        # Group intents by asset (derive from ticker)
        intents_by_asset: Dict[str, int] = {}
        for intent in intents:
            asset = None
            ticker = intent.ticker.upper() if intent.ticker else ""
            if "KXBTC" in ticker:
                asset = "BTC"
            elif "KXETH" in ticker:
                asset = "ETH"
            elif "KXSOL" in ticker:
                asset = "SOL"
            elif "KXXRP" in ticker:
                asset = "XRP"
            elif "KXDOGE" in ticker:
                asset = "DOGE"

            if asset:
                intents_by_asset[asset] = intents_by_asset.get(asset, 0) + 1

        # Group fills by asset
        fills_by_asset: Dict[str, int] = {}
        partial_fills_by_asset: Dict[str, int] = {}
        for fill in fills:
            if fill.asset:
                fills_by_asset[fill.asset] = fills_by_asset.get(fill.asset, 0) + 1
                # Check if this was a partial fill (count < total intent count)
                if fill.intent_id and fill.intent_id in self._intents:
                    intent = self._intents[fill.intent_id]
                    if fill.count_fp < intent.count:
                        partial_fills_by_asset[fill.asset] = partial_fills_by_asset.get(fill.asset, 0) + 1

        # Compute stats for all assets
        all_assets = set(intents_by_asset.keys()) | set(fills_by_asset.keys())
        stats_by_asset: Dict[str, Dict[str, float]] = {}

        for asset in all_assets:
            intents_count = intents_by_asset.get(asset, 0)
            fills_count = fills_by_asset.get(asset, 0)
            partial_count = partial_fills_by_asset.get(asset, 0)

            fill_rate = fills_count / intents_count if intents_count > 0 else 0.0

            stats_by_asset[asset] = {
                "intents": float(intents_count),
                "fills": float(fills_count),
                "fill_rate": fill_rate,
                "partial_fills": float(partial_count),
            }

        # Apply asset filter if specified
        if asset:
            stats_by_asset = {k: v for k, v in stats_by_asset.items() if k == asset}

        return stats_by_asset

    # Task 9: Optimized hedge fill query methods
    def get_hedge_fills(
        self,
        since: Optional[datetime] = None,
        hedge_reason: Optional[str] = None,
        related_alpha_fill_id: Optional[str] = None,
        limit: int = 500,
    ) -> List[KalshiFill]:
        """Query hedge fills with optimized filtering.

        Task 9: Uses in-memory filter but designed for DB-backed partial indexes.
        With partial indexes, this would query: WHERE fill_source = 'hedge'

        Args:
            since: Only returns fills after this timestamp
            hedge_reason: Filter by specific hedge reason (e.g., "cross_asset_SOL_to_BTC")
            related_alpha_fill_id: Find hedge linked to specific alpha fill
            limit: Maximum results to return

        Returns:
            List of hedge KalshiFill objects
        """
        # Use fill_source index hint: WHERE fill_source = 'hedge'
        hedge_fills = [
            f for f in self._fills.values()
            if f.fill_source == "hedge"
        ]

        if since:
            hedge_fills = [f for f in hedge_fills if f.created_time >= since]
        if hedge_reason:
            hedge_fills = [f for f in hedge_fills if f.hedge_reason == hedge_reason]
        if related_alpha_fill_id:
            hedge_fills = [f for f in hedge_fills if f.related_alpha_fill_id == related_alpha_fill_id]

        # Sort by created_time descending
        hedge_fills.sort(key=lambda f: f.created_time, reverse=True)
        return hedge_fills[:limit]

    def get_alpha_fills(
        self,
        since: Optional[datetime] = None,
        market_ticker: Optional[str] = None,
        limit: int = 500,
    ) -> List[KalshiFill]:
        """Query alpha (non-hedge) fills with optimized filtering.

        Task 9: Uses in-memory filter but designed for DB-backed partial index.
        With partial index: WHERE fill_source = 'alpha' OR fill_source IS NULL

        Args:
            since: Only returns fills after this timestamp
            market_ticker: Filter by market ticker
            limit: Maximum results to return

        Returns:
            List of alpha KalshiFill objects
        """
        # Query where fill_source is 'alpha' or NULL (defaults to alpha)
        alpha_fills = [
            f for f in self._fills.values()
            if f.fill_source in ("alpha", None)
        ]

        if since:
            alpha_fills = [f for f in alpha_fills if f.created_time >= since]
        if market_ticker:
            alpha_fills = [f for f in alpha_fills if f.market_ticker == market_ticker]

        # Sort by created_time descending
        alpha_fills.sort(key=lambda f: f.created_time, reverse=True)
        return alpha_fills[:limit]

    def get_fill_source_stats(self) -> Dict[str, int]:
        """Get counts by fill_source for monitoring.

        Task 9: Quick aggregation for dashboard/analytics.

        Returns:
            Dict with counts: {"alpha": N, "hedge": N, "unknown": N}
        """
        stats = {"alpha": 0, "hedge": 0, "unknown": 0}

        for fill in self._fills.values():
            source = fill.fill_source
            if source == "alpha":
                stats["alpha"] += 1
            elif source == "hedge":
                stats["hedge"] += 1
            else:
                stats["unknown"] += 1

        return stats

    def get_hedge_metrics(self) -> Dict[str, Any]:
        """Get comprehensive hedge metrics for health monitoring.

        Task 2: Quick health check endpoint for hedge system status.

        Returns:
            Dict with hedge system metrics including:
            - fill_counts: alpha/hedge/unknown breakdown
            - recent_hedge_fills: count in last hour
            - hedge_fill_rate: fills per minute
            - unlinked_hedges: fills without related_alpha_fill_id
        """
        from datetime import datetime, timezone, timedelta

        now = datetime.now(timezone.utc)
        one_hour_ago = now - timedelta(hours=1)

        # Basic counts
        stats = self.get_fill_source_stats()

        # Recent hedge fills
        recent_hedge_fills = [
            f for f in self._fills.values()
            if f.fill_source == "hedge" and f.created_time >= one_hour_ago
        ]

        # Unlinked hedge fills (orphaned hedges)
        unlinked_hedges = [
            f for f in self._fills.values()
            if f.fill_source == "hedge" and not f.related_alpha_fill_id
        ]

        # Calculate rate (fills per minute in last hour)
        hedge_fill_rate = len(recent_hedge_fills) / 60.0 if recent_hedge_fills else 0.0

        # Time since last hedge fill
        last_hedge_fill = None
        for fill in self._fills.values():
            if fill.fill_source == "hedge":
                if last_hedge_fill is None or fill.created_time > last_hedge_fill:
                    last_hedge_fill = fill.created_time

        seconds_since_last_hedge = None
        if last_hedge_fill:
            seconds_since_last_hedge = (now - last_hedge_fill).total_seconds()

        return {
            "timestamp": now.isoformat(),
            "fill_counts": stats,
            "recent_hedge_fills_1h": len(recent_hedge_fills),
            "hedge_fill_rate_per_min": round(hedge_fill_rate, 3),
            "unlinked_hedge_fills": len(unlinked_hedges),
            "seconds_since_last_hedge_fill": int(seconds_since_last_hedge) if seconds_since_last_hedge else None,
            "is_healthy": (
                stats["hedge"] > 0 and  # Has hedge fills
                len(unlinked_hedges) < 10 and  # Not too many orphaned hedges
                (seconds_since_last_hedge is None or seconds_since_last_hedge < 3600)  # Recent activity
            ),
        }

    def get_intent(self, intent_id: str) -> Optional[OrderIntent]:
        """Get an intent by ID."""
        return self._intents.get(intent_id)

    def get_unfilled_intents(self, older_than_seconds: int = 60) -> List[OrderIntent]:
        """Get intents that haven't filled within N seconds."""
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
        return [
            intent for intent in self._intents.values()
            if intent.status in ("submitted", "pending")
            and intent.created_at < cutoff
        ]

    def get_orphan_fills(self) -> List[KalshiFill]:
        """Get fills with no linked intent (surprise executions)."""
        # Use list() to avoid dict mutation during iteration
        return [
            fill for fill in list(self._fills.values())
            if fill.intent_id is None and fill.client_order_id is None
        ]

    async def compute_position_from_fills_async(self, market_ticker: str) -> Optional[Dict[str, Any]]:
        """Async wrapper for compute_position_from_fills - runs in thread pool to avoid blocking."""
        import asyncio
        return await asyncio.to_thread(self.compute_position_from_fills, market_ticker)

    async def compute_net_positions_async(self) -> Dict[str, Dict[str, Any]]:
        """Async wrapper for compute_net_positions - runs in thread pool to avoid blocking."""
        import asyncio
        return await asyncio.to_thread(self.compute_net_positions)

    def _market_is_expired_or_quarantined(self, market_ticker: str) -> bool:
        """Return True if the market is expired or quarantined and should be skipped.

        Mirrors the expiry/quarantine check used by ``compute_net_positions`` so
        expired markets do not trigger missing-price warnings or phantom position
        computation.
        """
        from datetime import datetime, timezone

        now_ts = datetime.now(timezone.utc).timestamp()
        try:
            from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker
            expiry_ts = parse_expiry_from_ticker(market_ticker)
            if expiry_ts > 0 and now_ts > expiry_ts + 30:  # 30s settlement buffer
                return True
            from merid.event_venues.kalshi.position_cache import _is_expired_ticker
            if _is_expired_ticker(market_ticker):
                return True
        except Exception as _exp_err:
            logger.debug("[FILLS-LEDGER-COMPUTE] Expiry check failed for %s: %s", market_ticker, _exp_err)
        return False

    def compute_position_from_fills(self, market_ticker: str) -> Optional[Dict[str, Any]]:
        """Recompute position for a market purely from fills ledger using signed YES exposure."""
        if self._market_is_expired_or_quarantined(market_ticker):
            logger.debug(
                "[FILLS-LEDGER-COMPUTE] Skipping position computation for expired/quarantined market: %s",
                market_ticker,
            )
            return None

        fill_ids = self._fills_by_market.get(market_ticker, [])
        if not fill_ids:
            return None
        return self._compute_position_from_fill_ids(market_ticker, fill_ids)

    def _compute_position_from_fill_ids(self, market_ticker: str, fill_ids: List[str]) -> Optional[Dict[str, Any]]:
        """Compute position from a specific list of fill IDs using canonical signed-YES exposure.

        This collapses the four economically-equivalent Kalshi order forms into a
        single signed exposure curve, so that e.g. ``BUY_NO`` and ``SELL_YES``
        produce identical deltas and a full exit returns zero exposure.
        """
        if not fill_ids:
            return None

        if not BINARY_PRICE_SPACE_AVAILABLE:
            raise RuntimeError("binary_price_space is required for canonical position computation")

        signed_yes = 0
        total_fees = Decimal("0")
        avg_price_cents = 0
        excluded_from_live_replay = 0
        # Generation id of the CURRENT exposure episode: the fill that moved
        # exposure off zero (or flipped its sign).  The firewall binds exit
        # emergency authorization to this, so it must survive the replay —
        # discarding it made every ledger-sourced snapshot generationless.
        episode_opener_fill_id: Optional[str] = None
        duplicate_loser_ids = self._canonical_duplicate_loser_ids(
            fills=[self._fills[fid] for fid in fill_ids if fid in self._fills]
        )

        for fill_id in fill_ids:
            fill = self._fills.get(fill_id)
            if not fill:
                continue
            if str(fill.fill_id or "") in duplicate_loser_ids:
                excluded_from_live_replay += 1
                continue

            # 2026-08-13: Untrusted legacy/raw fills and any fill with a missing
            # canonicalization_state are retained for audit but are not allowed to
            # construct, alter, close, or reverse a live position.  `None` is treated
            # as `UNTRUSTED_RAW`.
            if fill.canonicalization_state not in TRUSTED_CANONICALIZATION_STATES:
                excluded_from_live_replay += 1
                logger.warning(
                    "[FILLS-LEDGER-COMPUTE] Excluding untrusted fill from live replay: "
                    "fill_id=%s market=%s state=%s",
                    fill.fill_id, fill.market_ticker, fill.canonicalization_state,
                )
                continue

            # CRITICAL 2026-08-09: Use canonical centi-contracts for exposure math.
            # Fallback to count_fp (whole-contract legacy) when quantity_cc is missing or zero.
            count = fill.quantity_cc or 0
            if count == 0 and fill.count_fp:
                count = int(Decimal(str(fill.count_fp)) * Decimal("100"))
            if count == 0:
                continue

            # Canonical signed-YES delta (BUY_YES/SELL_NO -> +, SELL_YES/BUY_NO -> -).
            # This is the exact same math that position_cache.apply_fill uses.
            # 2026-08-12: Use canonical position action/side, never the raw exchange
            # action which may reflect the taker/counterparty.
            can_action = fill.canonical_position_action or fill.action
            can_side = fill.canonical_position_side or fill.side
            fill_yes = fill_to_signed_yes_exposure(can_action, can_side, count)
            if fill_yes == 0:
                logger.debug(
                    "[FILLS-LEDGER-COMPUTE] Skipping fill with no exposure delta: %s action=%s side=%s count=%s",
                    fill.fill_id, can_action, can_side, count
                )
                continue

            # Classify the fill's effect on exposure before mutating state.
            # Average-cost basis (same model as _update_position_with_fill and
            # position_cache._recompute_position_from_fills, and Kalshi's
            # market_exposure): only exposure-INCREASING fills move
            # avg_price_cents; a pure reduction releases basis at the running
            # average so residual contracts keep their entry price; a flip
            # re-anchors the residual to the flipping fill's price in the NEW
            # side's space.  Blending an exit fill's price into the remaining
            # position's average diverged from the exchange-reported basis by
            # the exit-vs-entry spread on every partial close and halted
            # entries via RECONCILIATION_DIVERGENCE (2026-11-07 incident:
            # 4 NO @69c entry, 3 NO @84c exit -> ledger avg 75c vs Kalshi 69c).
            prev_signed = signed_yes
            is_increase = prev_signed == 0 or (prev_signed > 0) == (fill_yes > 0)
            is_flip = (not is_increase) and abs(fill_yes) > abs(prev_signed)

            # The held-side leg price is required only when the fill moves the
            # cost basis (open/add, or the flip residual's fresh epoch).  A
            # pure reduction never re-prices the remainder, so a missing leg
            # price must not drop its exposure delta from the replay.
            fill_price: Optional[float] = None
            if is_increase or is_flip:
                price_side, _ = from_signed_yes_exposure(fill_yes)
                # Use the stored YES/NO leg prices in the delta's direction;
                # never derive via 100 - side_price and never fall back to the
                # raw execution price for the held side.
                fill_price = _fill_position_side_price_cents(fill, price_side)
                if fill_price is None or fill_price <= 0:
                    logger.warning(
                        "[FILLS-LEDGER-COMPUTE] Cannot determine %s-side price for %s fill_id=%s; skipping fill",
                        price_side, market_ticker, fill.fill_id,
                    )
                    excluded_from_live_replay += 1
                    continue

            total_fees += fill.fee_cost

            if is_increase:
                if prev_signed == 0:
                    avg_price_cents = fill_price
                else:
                    # Weighted average of remaining cost and the new fill's cost.
                    total_cost = Decimal(str(abs(prev_signed))) * Decimal(str(avg_price_cents)) + Decimal(str(count)) * Decimal(str(fill_price))
                    avg_price_cents = _quantize_position_price_cents(total_cost / Decimal(str(abs(prev_signed) + count)))
            elif is_flip:
                avg_price_cents = fill_price

            signed_yes += fill_yes

            # A new exposure episode opens when exposure moves off zero, and
            # restarts when a single fill flips the sign through zero.  Either
            # way the opening fill is the position's generation id.
            if signed_yes != 0 and (
                prev_signed == 0 or (signed_yes > 0) != (prev_signed > 0)
            ):
                episode_opener_fill_id = fill.fill_id

        if signed_yes == 0:
            return None

        side, quantity_cc = from_signed_yes_exposure(signed_yes)
        # Display contracts are fractional whole contracts; signed_yes stays canonical in cc.
        contracts = Decimal(quantity_cc) / Decimal("100") if quantity_cc else Decimal("0")

        return {
            "market_ticker": market_ticker,
            "side": side,
            "contracts": contracts,
            "quantity_cc": quantity_cc,
            "avg_price_dollars": float(avg_price_cents) / 100.0,
            "avg_price_cents": avg_price_cents,
            "total_fees_usd": float(total_fees),
            "computed_from_fills": len(fill_ids),
            "excluded_from_live_replay": excluded_from_live_replay,
            "signed_yes_exposure": signed_yes,
            # The fill that opened this exposure episode — the position's
            # generation id for exit-authorization binding.
            "entry_fill_id": episode_opener_fill_id,
        }

    def compute_net_positions(self, since_hours: int = 24) -> Dict[str, Dict[str, Any]]:
        """Compute positions for all markets from fills ledger.

        PRODUCTION FIX (2026-05-10): Filter out test positions to prevent bleeding into production.
        PRODUCTION FIX (2026-07-03): Filter by time to exclude stale fills from previous sessions.

        Args:
            since_hours: Only include fills from the last N hours (default: 24)

        Returns:
            Dict mapping market_ticker -> position dict (same format as compute_position_from_fills)
        """
        from datetime import datetime, timedelta, timezone

        positions: Dict[str, Dict[str, Any]] = {}
        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=since_hours)
        now_ts = datetime.now(timezone.utc).timestamp()

        # Iterate over all markets that have fills
        for market_ticker in self._fills_by_market.keys():
            # PRODUCTION FIX (2026-05-10): Skip test tickers
            if _is_test_ticker(market_ticker):
                logger.debug(f"Skipping test ticker in compute_net_positions: {market_ticker}")
                continue

            # PRODUCTION FIX (2026-07-19): Skip expired/settled markets.
            # Kalshi settlements do NOT generate closing fills, so net contracts
            # from fills remain non-zero forever after settlement. Positions in
            # expired markets are phantom - they no longer exist on Kalshi.
            # Use a 30s settlement buffer (aligned with _is_expired_ticker) to avoid
            # the 90s window where the ledger still reports a phantom position after
            # the cache and exchange have already moved on to the next 15m window.
            # 2026-08-28: Also call position_cache._is_expired_ticker so closed-but-
            # not-yet-settled markets are not counted as live exposure.
            try:
                from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker
                expiry_ts = parse_expiry_from_ticker(market_ticker)
                if expiry_ts > 0 and now_ts > expiry_ts + 30:  # 30s settlement buffer
                    logger.debug(
                        f"Skipping expired/settled market in compute_net_positions: "
                        f"{market_ticker} (expired {int(now_ts - expiry_ts)}s ago)"
                    )
                    continue
                from merid.event_venues.kalshi.position_cache import _is_expired_ticker
                if _is_expired_ticker(market_ticker):
                    logger.debug(
                        f"Skipping quarantined/expired market in compute_net_positions: {market_ticker}"
                    )
                    continue
            except Exception as _exp_err:
                logger.debug(f"Expiry check failed for {market_ticker}: {_exp_err}")
                continue

            # PRODUCTION FIX (2026-07-03): Time-filter fills to exclude stale data
            fill_ids = self._fills_by_market.get(market_ticker, [])
            recent_fill_ids = [
                fill_id for fill_id in fill_ids
                if self._fills[fill_id].created_time >= cutoff_time
            ]

            if not recent_fill_ids:
                continue

            # Compute position from recent fills only
            pos = self._compute_position_from_fill_ids(market_ticker, recent_fill_ids)
            if pos:  # Only include non-zero positions
                positions[market_ticker] = pos

        return positions

    def get_open_exposure_usd(self) -> float:
        """Compute total open notional exposure in USD from fills ledger.

        CRITICAL for GlobalRiskGuard: Returns sum of all open position notionals
        so the guard can enforce 2% cycle cap across all agents.

        DEPRECATED FOR RISK CALC: Use position_cache.get_all_positions() instead.
        This method includes stale/test fills and manually closed positions which
        incorrectly inflate existing risk beyond actual Kalshi positions.

        Returns:
            Total open exposure in USD (cents / 100)
        """
        try:
            # Filter out manually closed positions (those detected in reconciliation)
            # Use 24-hour filter to exclude stale positions from previous sessions
            positions = self.compute_net_positions(since_hours=24)
            total = 0.0
            for ticker, pos in positions.items():
                # Skip markets marked as manually closed in reconciliation
                if hasattr(self, '_manually_closed_logged') and ticker in self._manually_closed_logged:
                    continue
                contracts = pos.get("contracts", 0)
                # PRODUCTION-FIX: Try to get avg_price_cents from market state if not in position data
                avg_price_cents = pos.get("avg_price_cents")
                if avg_price_cents is None:
                    try:
                        from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
                        state = get_kalshi_market_state_store().get_unified(ticker)
                        if state and state.mid_cents > 0:
                            avg_price_cents = state.mid_cents
                    except Exception as _exc:
                        logger.debug("[FILLS_LEDGER] failed to fetch market state for %s, using 50c fallback: %s", ticker, _exc)
                avg_price_cents = avg_price_cents or DEFAULT_KALSHI_PRICE_CENTS
                total += float(contracts) * (float(avg_price_cents) / 100.0)
            return total
        except Exception as e:
            logger.debug(f"[FILLS_LEDGER] get_open_exposure_usd failed: {e}")
            return 0.0

    async def reconcile_with_kalshi_positions(self,
                                              kalshi_positions: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Compare computed positions from fills vs Kalshi-reported positions.

        PURELY DIAGNOSTIC: Reports facts only, never makes risk decisions.
        The risk engine consumes this report and applies its own thresholds
        based on KalshiRiskConfig to determine trading halts or alerts.

        Returns reconciliation report with divergences (facts only, no severity).
        """
        divergences = []
        matched = 0
        ghost_trade_candidates = 0

        # Track which markets we've checked
        checked_markets: Set[str] = set()

        # Debug: Log fills ledger state for reconciliation diagnostics
        logger.debug(f"Reconciliation starting: {len(kalshi_positions)} Kalshi positions, {len(self._fills)} fills in ledger, {len(self._fills_by_market)} markets with fills")

        for kalshi_pos in kalshi_positions:
            ticker = kalshi_pos.get("market_ticker") or kalshi_pos.get("ticker")
            if not ticker:
                continue

            checked_markets.add(ticker)

            # Kalshi reports positions for closed/determined markets that have not yet
            # finalized settlement. Until settlement completes, the local fills ledger may
            # legitimately have no fill for that position (Kalshi does not emit a closing
            # fill). Treat these as pending-settlement positions, not ghost trades, and
            # do not include them in active-exposure reconciliation.
            try:
                from merid.event_venues.kalshi.position_cache import _is_expired_ticker

                if _is_expired_ticker(ticker):
                    logger.info(
                        "[RECONCILIATION-PENDING-SETTLEMENT] %s: skipping closed-but-not-finalized position from active reconciliation",
                        ticker,
                    )
                    continue
            except Exception:
                pass

            computed = await self.compute_position_from_fills_async(ticker)

            # Fail-closed: missing/inconsistent Kalshi side is a reconciliation
            # data-quality failure, not a YES default.
            try:
                kalshi_side = require_consistent_outcome_side(
                    kalshi_pos,
                    context=f"fills_ledger ticker={ticker}",
                )
            except SideValidationError as side_err:
                logger.error(
                    "[RECONCILIATION-SIDE-INVALID] %s: rejecting Kalshi position from reconciliation: %s",
                    ticker, side_err,
                )
                divergences.append({
                    "type": "invalid_kalshi_side",
                    "market": ticker,
                    "kalshi_contracts": int(kalshi_pos.get("contracts", 0) or kalshi_pos.get("count", 0)),
                    "kalshi_side": None,
                    "ledger_contracts": computed["contracts"] if computed else 0,
                    "ledger_side": computed["side"] if computed else None,
                    "contract_diff": 0,
                    "pct_diff": 100.0,
                })
                continue

            # Debug: Log computed vs Kalshi position for diagnostics (side-aware)
            if computed:
                logger.debug(f"[RECONCILIATION-SIDE-AWARE] {ticker}: Kalshi={kalshi_pos.get('contracts', 0)}@{kalshi_side}, Ledger={computed['contracts']}@{computed['side']}")
            else:
                logger.debug(f"[RECONCILIATION-SIDE-AWARE] {ticker}: Kalshi={kalshi_pos.get('contracts', 0)}@{kalshi_side}, Ledger=None (no fills)")

            # Canonical comparison uses quantity_cc (centi-contracts).  contracts is display-only.
            kalshi_qcc = kalshi_pos.get("quantity_cc")
            if kalshi_qcc is None:
                # Legacy fallback: reconstruct approximate quantity_cc from display contracts.
                try:
                    kalshi_qcc = int(Decimal(str(kalshi_pos.get("contracts", 0) or kalshi_pos.get("count", 0))) * Decimal("100"))
                except Exception:
                    kalshi_qcc = int(kalshi_pos.get("contracts", 0) or kalshi_pos.get("count", 0) or 0) * 100
            kalshi_contracts = Decimal(kalshi_qcc) / Decimal("100")
            kalshi_avg_price_cents = _safe_price_to_cents(kalshi_pos.get("avg_price_cents") or kalshi_pos.get("avg_price") or 0) or 0

            if computed is None:
                # Kalshi has position but we have no fills — ghost trade candidate
                if kalshi_qcc > 0:
                    ghost_trade_candidates += 1
                    divergences.append({
                        "type": "position_without_fills",
                        "market": ticker,
                        "kalshi_contracts": float(kalshi_contracts),
                        "kalshi_quantity_cc": kalshi_qcc,
                        "kalshi_side": kalshi_side,
                        "ledger_contracts": 0,
                        "ledger_quantity_cc": 0,
                        "contract_diff": float(kalshi_contracts),
                        "pct_diff": 100.0,  # 100% divergence
                    })
                continue

            our_qcc = computed.get("quantity_cc", 0)
            our_contracts = Decimal(our_qcc) / Decimal("100")
            our_side = computed["side"]
            our_avg_price_cents = computed["avg_price_cents"]

            # Calculate divergence metrics (facts only, no thresholds)
            qcc_diff = abs(kalshi_qcc - our_qcc)
            contract_diff = Decimal(qcc_diff) / Decimal("100")
            price_diff_cents = abs(kalshi_avg_price_cents - our_avg_price_cents)

            # Percentage diff using Kalshi as reference (avoid div by zero)
            if kalshi_contracts > 0:
                pct_diff = float(contract_diff / kalshi_contracts) * 100.0
            else:
                pct_diff = 100.0 if our_contracts > 0 else 0.0

            # Side mismatch is always reported
            side_mismatch = kalshi_side != our_side

            # Report all divergences > 0 (facts only)
            if qcc_diff > 0 or side_mismatch or price_diff_cents > 1:
                divergences.append({
                    "type": "side_mismatch" if side_mismatch else "contract_divergence",
                    "market": ticker,
                    "kalshi_contracts": float(kalshi_contracts),
                    "kalshi_quantity_cc": kalshi_qcc,
                    "kalshi_side": kalshi_side,
                    "kalshi_avg_price_cents": kalshi_avg_price_cents,
                    "ledger_contracts": float(our_contracts),
                    "ledger_quantity_cc": our_qcc,
                    "ledger_side": our_side,
                    "ledger_avg_price_cents": our_avg_price_cents,
                    "contract_diff": float(contract_diff),
                    "price_diff_cents": price_diff_cents,
                    "pct_diff": round(pct_diff, 2),
                })
            else:
                matched += 1
                # Mark fills as reconciled (data integrity bookkeeping only)
                for fill_id in self._fills_by_market.get(ticker, []):
                    fill = self._fills[fill_id]
                    fill.reconciled = True
                    fill.reconciliation_ts = datetime.now(timezone.utc)

        # Check for fills without positions (unexpected but not necessarily wrong)
        fills_without_positions = 0
        # settled_tickers: markets we hold fills for but Kalshi no longer reports a position.
        # These are candidate settled/closed markets — callers (FillsPoller) use this to
        # fire AgentPerformanceTracker.record_outcome() for wins/losses recording.
        settled_tickers: List[str] = []
        for ticker in self._fills_by_market:
            if ticker not in checked_markets:
                # Skip expired/quarantined markets before computing a phantom
                # settled position. These markets no longer have active exposure
                # and should not trigger missing-price warnings.
                if self._market_is_expired_or_quarantined(ticker):
                    continue

                # We have fills for a market Kalshi didn't report in positions
                # (could be closed position, or settlement, or subaccount filtering)
                fills_without_positions += len(self._fills_by_market[ticker])
                # Only include if we actually have a computed open position for this market
                # (i.e., net long/short > 0 in fills) to avoid counting already-closed markets
                net_pos = self.compute_position_from_fills(ticker)
                if net_pos and net_pos.get("contracts", 0) > 0:
                    settled_tickers.append(ticker)

        self._last_reconciliation = datetime.now(timezone.utc)
        self._reconciliation_issues = divergences  # Store for API access

        # Determine status based ONLY on existence of divergences (not severity)
        # OK = perfect match, DEGRADED = any divergence exists, BROKEN = ghost trades suspected
        if ghost_trade_candidates > 0:
            self._reconciliation_status = ReconciliationStatus.BROKEN
        elif len(divergences) > 0:
            self._reconciliation_status = ReconciliationStatus.DEGRADED
        else:
            self._reconciliation_status = ReconciliationStatus.OK

        # CRITICAL FIX (2026-08-11): fills_ledger is a diagnostic / immutable record.
        # It must not independently mutate the position cache.  The single writer of
        # cache state is the reconciliation coordinator (fills_poller), which calls
        # cache.sync_from_rest() after reviewing this report.  Any required correction
        # is reported here as metadata and applied once upstream.
        auto_corrected = False

        # Compute local positions from fills so paper/canary deployments report
        # their own positions even when Kalshi returns an empty position list.
        positions_from_fills = self.compute_net_positions(since_hours=24)
        paper_positions = [
            {
                "market": ticker,
                "contracts": float(pos.get("contracts", 0)),
                "side": pos.get("side"),
                "avg_price_cents": pos.get("avg_price_cents"),
                "quantity_cc": pos.get("quantity_cc"),
            }
            for ticker, pos in positions_from_fills.items()
            if float(pos.get("contracts", 0)) > 0
        ]

        positions_unmatched = len(kalshi_positions) - matched

        # Determine venue mode for context.
        from merid.prediction.venue_gate import get_venue_gate
        mode = "unknown"
        try:
            from merid.prediction.trading_mode import TradingMode
            gate = get_venue_gate()
            mode = "live" if gate.mode == TradingMode.LIVE else ("paper" if gate.mode == TradingMode.PAPER else "mock")
        except Exception:
            mode = os.environ.get("MERID_PM_TRADING_MODE", "unknown").lower()

        # Purely diagnostic report - all facts, no judgments
        report = {
            "status": self._reconciliation_status.value,
            "mode": mode,
            "timestamp": self._last_reconciliation.isoformat(),
            "positions_checked": len(kalshi_positions),
            "positions_matched": matched,
            "positions_unmatched": positions_unmatched,
            "divergences": divergences,
            "divergence_count": len(divergences),
            "ghost_trade_candidates": ghost_trade_candidates,
            "fills_without_positions": fills_without_positions,
            "settled_tickers": settled_tickers,  # Markets that settled since last reconcile
            "paper_positions": paper_positions,  # Locally computed positions from fills (paper/mock)
            "paper_position_count": len(paper_positions),
            # Ledger metadata
            "fills_total": len(self._fills),
            "fills_from_http": self._http_ingested,
            "fills_from_ws": self._ws_ingested,
            "duplicates_dropped": self._duplicates_dropped,
        }

        # Log facts at appropriate levels (not risk decisions)
        if ghost_trade_candidates > 0:
            logger.error(f"RECONCILIATION: {ghost_trade_candidates} positions exist without fills (ghost trade risk)")
        if divergences:
            logger.warning(f"RECONCILIATION: {len(divergences)} divergences found")
        if mode in ("paper", "mock"):
            logger.info(
                f"RECONCILIATION: mode={mode} exchange_positions_checked={len(kalshi_positions)} "
                f"matched={matched} unmatched={positions_unmatched} "
                f"paper_positions_from_fills={len(paper_positions)}"
            )
        else:
            logger.info(
                f"RECONCILIATION: mode={mode} exchange_positions_checked={len(kalshi_positions)} "
                f"matched={matched} unmatched={positions_unmatched} "
                f"local_positions_from_fills={len(paper_positions)}"
            )

        return report

    def get_reconciliation_status(self) -> Dict[str, Any]:
        """Get current reconciliation status for API/UI.

        Returns diagnostic facts only. Risk engine consumes this and applies
        its own thresholds from KalshiRiskConfig to make trading decisions.
        """
        return {
            "status": self._reconciliation_status.value,
            "last_run": self._last_reconciliation.isoformat() if self._last_reconciliation else None,
            "divergence_count": len(self._reconciliation_issues),
            "divergences": self._reconciliation_issues[:10],  # Limit for API
            # Ghost trade detection metric
            "ghost_trade_candidates": sum(
                1 for d in self._reconciliation_issues
                if d.get("type") == "position_without_fills"
            ),
        }

    def summary(self) -> Dict[str, Any]:
        """Get ledger summary for dashboards.

        Returns keys consumed by ``web/api/kalshi_api.py`` risk endpoint:
        - ``daily_realized_pnl_usd``  — realized PnL from today's fills
        - ``total_realized_pnl_usd``  — realized PnL from all fills
        - ``total_fees_usd``          — sum of all fees
        - ``total_fills``             — fill count
        Plus the original metadata fields.

        STRICT MODE: In production (MERID_STRICT_FILL_ID=1), derived fills
        (those without canonical Kalshi IDs) are excluded from PnL until
        confirmed by REST API reconciliation.

        Prior day close tracking for daily unrealized PnL change is deferred to future work.
        Current implementation tracks daily realized PnL and total unrealized PnL.
        For daily unrealized PnL change, would need: daily_pnl = daily_realized + (current_unrealized - prior_close_unrealized).
        This requires tracking unrealized_pnl_at_prior_close across process restarts.
        """
        _cache_s = float(os.environ.get("MERID_LEDGER_SUMMARY_CACHE_S", "2.0") or 0)
        if _cache_s > 0:
            with self._summary_cache_lock:
                if (
                    self._summary_cache_result is not None
                    and time.monotonic() - self._summary_cache_ts < _cache_s
                ):
                    return copy.deepcopy(self._summary_cache_result)

        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        # Check strict mode
        strict_mode = os.environ.get("MERID_STRICT_FILL_ID", "").strip() == "1"

        total_realized_pnl = Decimal("0")
        daily_realized_pnl = Decimal("0")
        total_unrealized_pnl = Decimal("0")
        total_fees = Decimal("0")

        # LIVE vs PAPER tracking (CRITICAL for bankroll reconciliation)
        live_realized_pnl = Decimal("0")  # Real money trades only
        live_fees = Decimal("0")  # Fees from live trades
        live_fills_count = 0  # Count of live fills
        paper_realized_pnl = Decimal("0")  # Paper/simulated trades
        paper_fills_count = 0  # Count of paper fills

        # Track derived-only fills for reporting
        derived_fills_excluded = 0
        derived_fills_pending = 0

        # Determine which markets have CLOSED positions.
        # BUG-FIX: Use position_cache (which syncs with Kalshi REST) as PRIMARY source
        # instead of compute_position_from_fills(). This ensures manually closed positions
        # and settled markets are correctly identified as closed.
        closed_markets: set = set()
        open_markets: set = set()
        manually_closed_detected: List[str] = []

        # Get current positions from position_cache (Kalshi REST-synced)
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            cache = get_position_cache()
            cached_positions = cache.get_all_positions()

            # Build set of markets with actual positions from Kalshi
            markets_with_kalshi_position: set = set()
            for pos in cached_positions.values():
                ticker = getattr(pos, 'market_id', None) or getattr(pos, 'ticker', None)
                contracts = getattr(pos, 'contracts', 0) or getattr(pos, 'size', 0)
                if ticker and contracts > 0:
                    markets_with_kalshi_position.add(ticker.upper())
                    open_markets.add(ticker.upper())
                    # Track unrealized PnL from cache
                    unrealized = getattr(pos, 'unrealized_pnl_cents', 0) or 0
                    total_unrealized_pnl += Decimal(str(unrealized)) / Decimal("100")

            # Markets with fills but no Kalshi position are CLOSED (manually settled or expired)
            # Track which manually closed positions we've already logged to prevent spam
            if not hasattr(self, '_manually_closed_logged'):
                self._manually_closed_logged: set = set()

            for ticker in self._fills_by_market:
                # PRODUCTION FIX (2026-05-18): Skip test tickers in reconciliation to prevent log spam
                if _is_test_ticker(ticker):
                    logger.debug(f"Skipping test ticker in reconciliation: {ticker}")
                    continue

                if ticker.upper() not in markets_with_kalshi_position:
                    closed_markets.add(ticker.upper())
                    if self.compute_position_from_fills(ticker):
                        # We have fills showing a position, but Kalshi says none - manually closed
                        manually_closed_detected.append(ticker)
                        # Only log once per session to prevent log spam
                        if ticker not in self._manually_closed_logged:
                            logger.info(f"Detected manually closed position: {ticker} (fills show position, Kalshi shows none)")
                            self._manually_closed_logged.add(ticker)

            logger.debug(f"Position cache: {len(open_markets)} open, {len(closed_markets)} closed markets")

        except Exception as e:
            # SINGLE SOURCE OF TRUTH: Do NOT fall back to fills-based computation
            # If position cache is unavailable, return empty sets - Kalshi API is the only source of truth
            logger.debug(f"Position cache unavailable for summary (will retry): {e}")
            # Return empty sets - will retry when position cache is available
            # This prevents phantom positions from fills-based computation

        # Take snapshot under lock to avoid dict mutation during iteration
        fills_snapshot = list(self._fills.values())
        excluded_fill_count = 0
        provisional_fill_count = 0
        non_execution_fill_count = 0
        provisional_fees = Decimal("0")
        _order_idx, _dup_loser_ids = self._canonical_indexes()

        for fill in fills_snapshot:
            # CANONICAL-VIEW: superseded mirrors and conflict-quarantined
            # rows never contribute fees or realized PnL; provisional rows
            # are tracked separately, not folded into verified totals.
            # Settlement pseudo-fills are non-executions: their proceeds
            # (real settlement payouts) still count as cash, tracked under
            # their own count.
            _cls = self._canonical_fill_class(
                fill,
                order_index=_order_idx,
                duplicate_loser_ids=_dup_loser_ids,
            )
            if _cls == "non_execution":
                non_execution_fill_count += 1
            elif _cls == "excluded":
                excluded_fill_count += 1
                continue
            elif _cls == "provisional":
                provisional_fill_count += 1
                provisional_fees += fill.fee_cost or Decimal("0")
                continue
            total_fees += fill.fee_cost

            # SKIP TEST FIXTURE FILLS: These are fake test data that leak into production
            if _is_test_fixture_fill(fill.fill_id):
                continue

            # SKIP INVALID FILLS: Zero count or None notional means corrupted/incomplete data
            if fill.count_fp <= 0 or fill.notional_usd is None or fill.notional_usd <= 0:
                continue

            # STRICT MODE SAFETY: Skip derived fills not confirmed by REST
            if strict_mode and fill.derived_id and not fill.confirmed_by_rest:
                derived_fills_excluded += 1
                continue

            # Count derived fills that are still pending confirmation
            if fill.derived_id and not fill.confirmed_by_rest:
                derived_fills_pending += 1

            # REALIZED PnL: only include fills for CLOSED markets (completed round-trips).
            # Open-position buy fills are excluded — they are UNREALIZED until settlement.
            # This prevents showing the cost basis of open positions as "realized losses".
            if fill.market_ticker and fill.market_ticker not in closed_markets:
                continue

            # FIX: Skip PnL calculation for markets without settlement data
            # Binary options require settlement outcome to calculate true PnL
            # Without settlement data, we cannot determine actual profit/loss
            # For now, only count fills that have proceeds_dollars from Kalshi
            if fill.proceeds_dollars is not None:
                # BUG-FIX: Use proceeds_dollars correctly for PnL (Reddit post pitfall: "counting notional as loss")
                # proceeds_dollars is net cash flow: negative for buys (cost), positive for sells (proceeds)
                # For closed markets with both buys and sells, summing all proceeds gives correct PnL:
                #   Buy at 70¢, 10 contracts: proceeds = -7.00 - fees (cost)
                #   Sell at 60¢, 10 contracts: proceeds = +6.00 - fees (proceeds)
                #   Total PnL = -7.00 + 6.00 = -1.00 (correct)
                # This works because proceeds_dollars already includes fees and proper sign convention
                pnl_contribution = fill.proceeds_dollars
                total_realized_pnl += pnl_contribution
            else:
                # Skip fills without proceeds - they're not settled yet
                continue

            # LIVE vs PAPER split (CRITICAL for bankroll reconciliation)
            if fill.is_live:
                live_realized_pnl += pnl_contribution
                live_fees += fill.fee_cost
                live_fills_count += 1
            else:
                paper_realized_pnl += pnl_contribution
                paper_fills_count += 1

            if fill.created_time >= today_start:
                daily_realized_pnl += pnl_contribution

        # Log strict mode exclusions for observability
        if strict_mode and derived_fills_excluded > 0:
            logger.warning(
                f"STRICT MODE: Excluded {derived_fills_excluded} derived fills from PnL "
                f"(pending REST confirmation: {derived_fills_pending})"
            )

        from merid.event_venues.kalshi.kalshi_ledger_metrics import snapshot as _metrics_snap
        # Calculate daily unrealized change if prior close snapshot exists
        # Formula: daily_pnl = daily_realized + (current_unrealized - prior_close_unrealized)
        daily_unrealized_change_usd = 0.0
        has_prior_snapshot = False
        try:
            # For now, use a default account_id (should be parameterized in production)
            account_id = "default"
            snapshot = self._eod_snapshots.get(account_id)

            if snapshot is None:
                # Edge case: New user or first day - no prior snapshot
                logger.debug("No prior EOD snapshot found for account=%s, using daily_realized only", account_id)
                daily_unrealized_change_usd = 0.0
            else:
                # Check if snapshot is stale (older than 2 days)
                snapshot_date = datetime.fromisoformat(snapshot.snapshot_date)
                current_date = datetime.now(timezone.utc).date()
                snapshot_age = (current_date - snapshot_date.date()).days

                if snapshot_age > 2:
                    # Edge case: Stale snapshot (missed EOD)
                    logger.warning(
                        "Stale EOD snapshot for account=%s (age=%d days), using daily_realized only. "
                        "Consider recording fresh EOD snapshot.",
                        account_id, snapshot_age
                    )
                    daily_unrealized_change_usd = 0.0
                else:
                    # Normal case: Calculate daily unrealized change
                    has_prior_snapshot = True
                    prior_close_unrealized_cents = snapshot.unrealized_pnl_eod_cents
                    current_unrealized_cents = int(total_unrealized_pnl * 100)
                    daily_unrealized_change_cents = current_unrealized_cents - prior_close_unrealized_cents
                    daily_unrealized_change_usd = float(daily_unrealized_change_cents) / 100.0

                    logger.debug(
                        "Daily unrealized change: prior_close=%dc current=%dc change=%dc (%.2f USD) snapshot_age=%d days",
                        prior_close_unrealized_cents, current_unrealized_cents,
                        daily_unrealized_change_cents, daily_unrealized_change_usd, snapshot_age
                    )
        except Exception as e:
            logger.debug("Failed to calculate daily unrealized change: %s", e)
            daily_unrealized_change_usd = 0.0

        # FIX: Use open_markets_count from position_cache as canonical open_positions_count
        # _open_positions internal state may not be synchronized correctly
        canonical_open_positions_count = len(open_markets)

        result = {
            # Keys expected by kalshi_api.py risk endpoint
            "daily_realized_pnl_usd": float(daily_realized_pnl),
            "total_realized_pnl_usd": float(total_realized_pnl),
            "total_unrealized_pnl_usd": float(total_unrealized_pnl),
            "daily_unrealized_change_usd": daily_unrealized_change_usd,  # NEW: change in unrealized PnL since prior close
            # Session-based PnL metrics (NEW)
            # session_total_pnl_usd = session_realized_pnl_usd + session_unrealized_pnl_usd (this session only)
            # cumulative_realized_pnl_usd = sum of all closed trades across all sessions
            "session_realized_pnl_usd": float(self._session_realized_pnl),
            "session_unrealized_pnl_usd": float(self._session_unrealized_pnl),
            "session_total_pnl_usd": float(self._session_realized_pnl + self._session_unrealized_pnl),
            "cumulative_realized_pnl_usd": float(self._cumulative_realized_pnl),
            "session_date": self._last_session_start_date,
            "open_positions_count": canonical_open_positions_count,
            # Original fields
            "open_markets_count": len(open_markets),
            "closed_markets_count": len(closed_markets),
            "total_fees_usd": float(total_fees),
            "total_fills": len(self._fills),
            # LIVE vs PAPER breakdown (CRITICAL for bankroll reconciliation)
            "live_realized_pnl_usd": float(live_realized_pnl),
            "live_fees_usd": float(live_fees),
            "live_fills_count": live_fills_count,
            "paper_realized_pnl_usd": float(paper_realized_pnl),
            "paper_fills_count": paper_fills_count,
            "current_trade_mode": os.getenv("MERID_PM_TRADING_MODE", "unknown"),
            # Original metadata
            "fills_total": len(self._fills),
            "fills_from_http": self._http_ingested,
            "fills_from_ws": self._ws_ingested,
            "duplicates_dropped": self._duplicates_dropped,
            "intents_recorded": len(self._intents),
            "unfilled_intents": len(self.get_unfilled_intents()),
            "orphan_fills": len(self.get_orphan_fills()),
            "reconciliation": self.get_reconciliation_status(),
            # Strict mode tracking
            "strict_mode": strict_mode,
            "derived_fills_excluded": derived_fills_excluded,
            "derived_fills_pending": derived_fills_pending,
            # Position tracking
            "manually_closed_detected": manually_closed_detected,
            "open_markets_list": sorted(list(open_markets)),
            "closed_markets_list": sorted(list(closed_markets)),
            # Canonical-view accounting coverage (P4 contract): verified
            # totals above exclude superseded mirrors and conflict-quarantined
            # rows; provisional rows are reported, not folded in.
            "canonical_contract_version": _CANONICAL_CONTRACT_VERSION,
            "excluded_fill_count": excluded_fill_count + len(self._superseded_mirror_fills),
            "provisional_fill_count": provisional_fill_count,
            "non_execution_fill_count": non_execution_fill_count,
            "provisional_fees_usd": float(provisional_fees),
            # Observability counters from kalshi_ledger_metrics
            **_metrics_snap(),
        }

        if _cache_s > 0:
            with self._summary_cache_lock:
                self._summary_cache_ts = time.monotonic()
                self._summary_cache_result = result
        return copy.deepcopy(result)

    def record_eod_snapshot(self, account_id: str, cash_eod_cents: int,
                           portfolio_value_eod_cents: int, unrealized_pnl_eod_cents: int) -> None:
        """Record end-of-day snapshot for daily PnL change calculation.

        Args:
            account_id: Account identifier
            cash_eod_cents: Cash balance at end of day
            portfolio_value_eod_cents: Portfolio value at end of day
            unrealized_pnl_eod_cents: Unrealized PnL at end of day
        """
        from merid.event_venues.kalshi.portfolio_models import EODSnapshot
        from datetime import datetime, timezone

        snapshot_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        snapshot = EODSnapshot(
            account_id=account_id,
            snapshot_date=snapshot_date,
            cash_eod_cents=cash_eod_cents,
            portfolio_value_eod_cents=portfolio_value_eod_cents,
            unrealized_pnl_eod_cents=unrealized_pnl_eod_cents,
        )
        self._eod_snapshots[account_id] = snapshot
        logger.info(
            "EOD snapshot recorded for account=%s date=%s cash=%dc portfolio=%dc unrealized=%dc",
            account_id, snapshot_date, cash_eod_cents, portfolio_value_eod_cents, unrealized_pnl_eod_cents
        )

    def get_prior_close_unrealized(self, account_id: str) -> int:
        """Get unrealized PnL at prior day close for daily change calculation.

        Args:
            account_id: Account identifier

        Returns:
            Unrealized PnL at prior close in cents, or 0 if no snapshot exists
        """
        snapshot = self._eod_snapshots.get(account_id)
        if snapshot is None:
            return 0
        return snapshot.unrealized_pnl_eod_cents

    def _get_current_session_date(self) -> str:
        """Get current session date (YYYY-MM-DD)."""
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def start_new_session(self, session_date: Optional[str] = None) -> None:
        """Start a new trading session, resetting session state.

        Args:
            session_date: Session date (YYYY-MM-DD), defaults to current date
        """
        if session_date is None:
            session_date = self._get_current_session_date()

        # Only reset if session boundary changed
        if self._last_session_start_date == session_date:
            logger.debug("Session boundary unchanged: %s", session_date)
            return

        logger.info("Starting new session: %s (previous: %s)", session_date, self._last_session_start_date)

        self._last_session_start_date = session_date
        self._session_realized_pnl = Decimal("0")
        self._session_unrealized_pnl = Decimal("0")
        # Note: Do NOT reset cumulative_realized_pnl - it persists across sessions
        # Do NOT reset open_positions or processed_fill_ids - they persist for reconciliation
        # These are cleared only on full system reset

        self._persist_session_metadata(session_date)

    def _persist_session_metadata(self, session_date: str) -> None:
        """Persist session metadata to storage.

        Args:
            session_date: Session date (YYYY-MM-DD)
        """
        try:
            metadata = {
                "session_date": session_date,
                "session_realized_pnl": str(self._session_realized_pnl),
                "session_unrealized_pnl": str(self._session_unrealized_pnl),
                "cumulative_realized_pnl": str(self._cumulative_realized_pnl),
                "processed_fill_ids": list(self._processed_fill_ids),  # Persist for restart safety
                "last_eod_snapshot_date": self._last_eod_snapshot_date,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

            # Store in data directory
            import json
            session_file = durable_state_path(
                "MERID_SESSION_METADATA_PATH", "kalshi_session_metadata.json"
            )
            session_file.parent.mkdir(parents=True, exist_ok=True)

            with open(session_file, "w") as f:
                json.dump(metadata, f, indent=2)

            logger.debug("Session metadata persisted: %s (fills=%d)", session_date, len(self._processed_fill_ids))
        except Exception as e:
            logger.warning("Failed to persist session metadata: %s", e)

    def maybe_record_eod_snapshot(self, account_id: str = "default") -> bool:
        """Record EOD snapshot if day has changed since last snapshot.

        This should be called periodically (e.g., every minute) to automatically
        record EOD snapshots at market close for accurate daily PnL calculation.

        Args:
            account_id: Account identifier

        Returns:
            True if snapshot was recorded, False if already recorded for today
        """
        current_date = self._get_current_session_date()

        # Check if we already recorded a snapshot for today
        if self._last_eod_snapshot_date == current_date:
            return False

        # Get current unrealized PnL from summary
        try:
            s = self.summary()
            unrealized_pnl_cents = int(float(s.get("total_unrealized_pnl_usd", 0)) * 100)

            # Get current balance from bankroll service v2 (single source of truth)
            cash_eod_cents = 0
            portfolio_value_eod_cents = 0
            try:
                # CRITICAL FIX: Use cached bankroll to avoid blocking during initialization
                # get_summary_sync() uses run_coroutine_threadsafe with 30s timeout which blocks
                try:
                    from merid.event_venues.kalshi.bankroll_service_v2 import _BANKROLL_SERVICE_V2
                    # Use cached value from bankroll service if available
                    if _BANKROLL_SERVICE_V2 and _BANKROLL_SERVICE_V2._current and _BANKROLL_SERVICE_V2._current.equity_usd:
                        cash_eod_cents = int(float(_BANKROLL_SERVICE_V2._current.equity_usd) * 100)
                        portfolio_value_eod_cents = cash_eod_cents + unrealized_pnl_cents
                except Exception as bankroll_exc:
                    logger.warning(f"[FILLS-LEDGER] Bankroll service unavailable during initialization: {bankroll_exc}")
            except Exception:
                # Fallback: use unrealized PnL as proxy for portfolio value
                portfolio_value_eod_cents = unrealized_pnl_cents

            # Record the snapshot
            self.record_eod_snapshot(
                account_id=account_id,
                cash_eod_cents=cash_eod_cents,
                portfolio_value_eod_cents=portfolio_value_eod_cents,
                unrealized_pnl_eod_cents=unrealized_pnl_cents
            )

            self._last_eod_snapshot_date = current_date
            self._persist_session_metadata(current_date)

            logger.info(
                "Automatic EOD snapshot recorded for date=%s account=%s unrealized=%dc",
                current_date, account_id, unrealized_pnl_cents
            )
            return True

        except Exception as e:
            logger.warning("Failed to record automatic EOD snapshot: %s", e)
            return False

    def _load_session_metadata(self) -> None:
        """Load session metadata from storage on startup.

        BUG-FIX (2026-05-12): Skip file I/O if called from async context to prevent
        event loop blocking. Session metadata is best-effort for PnL tracking,
        not critical for fill processing.
        """
        try:
            # Check if we're in an async context - if so, skip file I/O
            try:
                asyncio.get_running_loop()
                logger.debug(
                    "Skipping session metadata load in async context to avoid blocking event loop. "
                    "Session PnL tracking will start fresh."
                )
                return
            except RuntimeError:
                # No event loop, safe to do blocking I/O
                pass

            session_file = durable_state_path(
                "MERID_SESSION_METADATA_PATH", "kalshi_session_metadata.json"
            )

            if not session_file.exists():
                logger.debug("No session metadata file found, starting fresh")
                return

            import json
            with open(session_file, "r") as f:
                metadata = json.load(f)

            self._last_session_start_date = metadata.get("session_date")
            self._session_realized_pnl = Decimal(metadata.get("session_realized_pnl", "0"))
            self._session_unrealized_pnl = Decimal(metadata.get("session_unrealized_pnl", "0"))
            self._cumulative_realized_pnl = Decimal(metadata.get("cumulative_realized_pnl", "0"))
            self._last_eod_snapshot_date = metadata.get("last_eod_snapshot_date")

            logger.info(
                "Session metadata loaded: date=%s session_realized=%s cumulative_realized=%s last_eod=%s",
                self._last_session_start_date, self._session_realized_pnl, self._cumulative_realized_pnl, self._last_eod_snapshot_date
            )
        except Exception as e:
            logger.warning("Failed to load session metadata: %s", e)

    def _update_cumulative_realized_pnl(self, trade_pnl: Decimal) -> None:
        """Update cumulative realized PnL when a trade closes.

        Args:
            trade_pnl: Realized PnL from closed trade
        """
        self._cumulative_realized_pnl += trade_pnl
        logger.debug("Cumulative realized PnL updated: %s (trade_pnl=%s)", self._cumulative_realized_pnl, trade_pnl)
        # Persist immediately to avoid loss on crash
        self._persist_session_metadata(self._get_current_session_date())

    def export_to_csv(self, csv_path: str = "trade_history_7days.csv", days: int = 7) -> int:
        """Export fills to CSV file for analysis and audit.

        This writes all fills from the last N days to the specified CSV file,
        maintaining the format expected by analysis scripts.

        Args:
            csv_path: Path to the CSV file to write
            days: Number of days of history to include

        Returns:
            Number of fills written to CSV
        """
        import csv
        from pathlib import Path

        # Calculate cutoff date
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)

        # Get fills within date range
        recent_fills = self.get_fills(since=cutoff_date, limit=10000)

        # Filter out test fixtures
        recent_fills = [f for f in recent_fills if not _is_test_fixture_fill(f.fill_id)]

        # Prepare CSV path
        csv_file = Path(csv_path)
        csv_file.parent.mkdir(parents=True, exist_ok=True)

        # Write CSV
        fieldnames = [
            "fill_id", "order_id", "market_ticker", "side", "action",
            "quantity", "price", "yes_price", "no_price", "total_cost",
            "fee", "net_cost", "created_time", "asset", "is_taker"
        ]

        written_count = 0
        try:
            with open(csv_file, "w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()

                for fill in recent_fills:
                    # Extract asset from ticker
                    asset = fill.resolved_asset() or ""

                    # 2026-08-12: Export canonical side/action/price for accounting.
                    _can_side = fill.canonical_position_side or fill.side
                    _can_action = fill.canonical_position_action or fill.action
                    _price_dollars = fill.yes_price_dollars if _can_side == "yes" else fill.no_price_dollars

                    # Calculate total cost
                    total_cost = fill.count_fp * (_price_dollars or 0)

                    # Net cost includes fees
                    net_cost = total_cost + fill.fee_cost

                    row = {
                        "fill_id": fill.fill_id,
                        "order_id": fill.order_id or "",
                        "market_ticker": fill.market_ticker,
                        "side": _can_side,
                        "action": _can_action,
                        "quantity": fill.count_fp,
                        "price": float(fill.price_cents) / 100.0 if fill.price_cents else 0,
                        "yes_price": float(fill.yes_price_dollars) if fill.yes_price_dollars else 0,
                        "no_price": float(fill.no_price_dollars) if fill.no_price_dollars else 0,
                        "total_cost": float(total_cost),
                        "fee": float(fill.fee_cost),
                        "net_cost": float(net_cost),
                        "created_time": fill.created_time.isoformat() if fill.created_time else "",
                        "asset": asset,
                        "is_taker": "True" if fill.ingestion_source == "websocket" else "False"
                    }
                    writer.writerow(row)
                    written_count += 1

            logger.info(
                "Exported %d fills to CSV: %s (last %d days)",
                written_count, csv_path, days
            )

        except Exception as e:
            logger.error("Failed to export fills to CSV: %s", e)

        return written_count

    def _get_instrument_key(self, fill: KalshiFill) -> str:
        """Position-tracking key — one signed-YES position per market.

        Kalshi reports the same economic position under different canonical
        side/action forms (a BUY_NO entry arrives as ``yes/sell``; its SELL_NO
        exit arrives as ``yes/buy``).  Keying positions by ``ticker:side``
        splits one economic position across two keys and lets complement-form
        fills create phantom opposite-side positions — the accounting
        inversion found in the 2026-09-21 audit.  Signed-YES exposure for a
        market is a scalar, so the correct key is the market ticker alone.
        """
        return fill.market_ticker

    def _fill_signed_yes_delta_cc(self, fill: KalshiFill) -> Optional[int]:
        """Signed YES centi-contract delta for a fill (canonical or derived)."""
        delta = getattr(fill, "canonical_yes_delta_cc", None)
        if delta is not None:
            try:
                return int(delta)
            except (TypeError, ValueError):
                pass
        side = getattr(fill, "canonical_position_side", None)
        action = getattr(fill, "canonical_position_action", None)
        qty_cc = getattr(fill, "quantity_cc", None)
        if qty_cc is None:
            try:
                qty_cc = int(Decimal(str(getattr(fill, "count_fp", 0) or 0)) * 100)
            except Exception:
                qty_cc = 0
        if side in ("yes", "no") and action in ("buy", "sell") and qty_cc:
            try:
                return yes_delta(action, side, qty_cc)
            except Exception:
                return None
        return None

    def _is_superseded_live_router_fill(self, fill: KalshiFill, order_index: Any = None) -> bool:
        """True when a provisional fill's order has an authoritative fill.

        A ``live_router_`` row is a provisional mirror of one economic
        execution.  Promotion normally renames it to the authoritative
        fill_id, but if the strict economic match fails the provisional row
        survives next to the authoritative one.  In that case only the
        authoritative row may mutate positions/PnL — counting both is the
        double-apply bug from the 2026-09-21 audit.
        """
        fid = getattr(fill, "fill_id", "") or ""
        if not fid.startswith("live_router_"):
            return False
        oid = getattr(fill, "order_id", None)
        if not oid:
            return False
        siblings = (
            order_index.get(oid, ())
            if order_index is not None
            else self._fills.values()
        )
        for other in siblings:
            if other is fill:
                continue
            if getattr(other, "order_id", None) != oid:
                continue
            if not str(getattr(other, "fill_id", "") or "").startswith("live_router_"):
                return True
        return False

    def _fill_position_effective(
        self,
        fill: KalshiFill,
        duplicate_loser_ids: Optional[set] = None,
    ) -> bool:
        """True when a ledger fill is allowed to mutate signed-YES exposure.

        ``unmatched`` is intent/lifecycle provenance, not evidence that the
        venue execution did not occur.  A trusted unmatched fill still moves
        account cash and contracts and must count here; directionally unsafe
        rows are already excluded by their untrusted canonicalization state or
        null delta.  Duplicate REST/WS copies of one venue ``trade_id`` count
        once, never twice.
        """
        if duplicate_loser_ids is None:
            duplicate_loser_ids = self._canonical_duplicate_loser_ids()
        if str(getattr(fill, "fill_id", "") or "") in duplicate_loser_ids:
            return False
        state = getattr(fill, "canonicalization_state", None)
        if state not in TRUSTED_CANONICALIZATION_STATES:
            return False
        if self._is_superseded_live_router_fill(fill):
            return False
        return bool(self._fill_signed_yes_delta_cc(fill))

    def _prior_signed_yes_cc(
        self,
        market_ticker: str,
        before_time: Optional[datetime] = None,
        exclude_fill_id: Optional[str] = None,
        exclude_order_id: Optional[str] = None,
        exclude_trade_id: Optional[str] = None,
    ) -> int:
        """Signed YES exposure for a market from fills already in the ledger.

        Superseded ``live_router_`` rows are excluded: they overlay the same
        economic fill as their authoritative counterpart, so counting both
        doubles the prior exposure.  An un-superseded provisional still
        counts — it is the only record of that pending exposure.
        """
        total = 0
        # Tie-break identical created_time values by ledger insertion order:
        # fills inserted before the evaluated fill count as prior, fills at or
        # after its position do not.  ``exclude_seen`` flips when iteration
        # reaches the evaluated fill; when it is absent (initial parse) every
        # same-timestamp fill was necessarily inserted earlier and counts.
        # The previous strict ``ct >= before_time`` exclusion dropped same-
        # timestamp priors, so a closing fill saw zero exposure and booked the
        # pair-mint leg instead of the netting credit — a $1/contract inversion.
        exclude_seen = False
        _order_idx = self._build_order_rows_index()
        _market_rows = [
            row for row in self._fills.values()
            if row.market_ticker == market_ticker
        ]
        _dup_loser_ids = self._canonical_duplicate_loser_ids(
            fills=_market_rows,
            order_index=_order_idx,
        )
        for f in self._fills.values():
            if f.market_ticker != market_ticker:
                continue
            if exclude_trade_id:
                # REST/WS copies of one venue execution can carry different
                # local fill_ids but the same trade_id.  They are not prior
                # exposure for each other; counting one as prior makes the
                # second copy fail the venue post-position check and can invert
                # its signed cash reconstruction.
                existing_trade_key = str(getattr(f, "trade_id", None) or getattr(f, "fill_id", "") or "")
                if existing_trade_key == str(exclude_trade_id):
                    continue
            if exclude_fill_id and f.fill_id == exclude_fill_id:
                exclude_seen = True
                continue
            if exclude_order_id and f.order_id == exclude_order_id:
                # ``exclude_order_id`` exists so a live-router mirror cannot be
                # counted as prior exposure for its own authoritative fill.
                # It must not erase earlier authoritative partial executions of
                # the same order: those are real, sequential position deltas
                # (production XRP-1345 dust-flip regression).  Mirror rows are
                # additionally excluded by the superseded check below once the
                # authoritative row is present.
                _fid = str(getattr(f, "fill_id", "") or "")
                _src = str(getattr(f, "ingestion_source", "") or "").lower()
                if _fid.startswith("live_router_") or _src == "order_router":
                    continue
            if self._is_superseded_live_router_fill(f, order_index=_order_idx):
                continue
            if not self._fill_position_effective(f, duplicate_loser_ids=_dup_loser_ids):
                continue
            if before_time is not None:
                try:
                    ct = getattr(f, "created_time", None)
                    if ct is not None:
                        if ct > before_time or (ct == before_time and exclude_seen):
                            continue
                except Exception:
                    pass
            delta = self._fill_signed_yes_delta_cc(f)
            if delta:
                total += delta
        return total

    def _compute_signed_fill_proceeds(
        self,
        market_ticker: str,
        *,
        execution_action: str,
        proceeds_side: Optional[str],
        proceeds_price: Decimal,
        opposite_price: Optional[Decimal],
        count_fp: Decimal,
        quantity_cc: Optional[int],
        before_time: Optional[datetime] = None,
        exclude_fill_id: Optional[str] = None,
        exclude_order_id: Optional[str] = None,
        exclude_trade_id: Optional[str] = None,
        fee: Decimal = Decimal("0"),
    ) -> Decimal:
        """Signed cash the exchange booked for a fill, net of fee.

        Kalshi's book is YES-normalized, so the cash a fill moves depends on
        what the account held before the fill:

        - sell-form fills CREDIT the execution leg price only for the portion
          covered by a held contract of that side; the uncovered remainder
          acquires the complement via pair-mint and PAYS the opposite leg
          price;
        - buy-form fills are the mirror image: the portion that nets against a
          held complement position CREDITS the opposite leg price (Kalshi nets
          complement holdings at fill time — ``buy yes`` while holding NO
          credits ``no_price``); only the uncovered remainder PAYS the
          execution leg price.

        Verified against live balance snapshots 2026-09-23: ``sell no`` exit
        fills reported by Kalshi in complement ``buy yes`` form moved exchange
        cash by ``+no_price * count`` while the previous unconditional
        ``-exec_price * count`` treatment inverted each such fill's cash by
        exactly $1.00 per contract.
        """
        qty_cc = int(quantity_cc or (count_fp * 100))
        prior_cc = self._prior_signed_yes_cc(
            market_ticker,
            before_time=before_time,
            exclude_fill_id=exclude_fill_id,
            exclude_order_id=exclude_order_id,
            exclude_trade_id=exclude_trade_id,
        )
        held_side = "yes" if prior_cc > 0 else ("no" if prior_cc < 0 else None)
        opposite_side = "no" if proceeds_side == "yes" else "yes"

        if execution_action == "buy":
            covered_cc = (
                min(abs(prior_cc), qty_cc)
                if held_side == opposite_side
                else 0
            )
            covered_fp = Decimal(covered_cc) / Decimal(100)
            minted_fp = count_fp - covered_fp
            return (
                (opposite_price or Decimal("0")) * covered_fp
                - proceeds_price * minted_fp
                - fee
            )

        covered_cc = (
            min(abs(prior_cc), qty_cc) if held_side == proceeds_side else 0
        )
        covered_fp = Decimal(covered_cc) / Decimal(100)
        minted_fp = count_fp - covered_fp
        return (
            proceeds_price * covered_fp
            - (opposite_price or Decimal("0")) * minted_fp
            - fee
        )

    def _repair_stale_proceeds_for_market(self, market_ticker: Optional[str]) -> int:
        """Recompute stored proceeds for a market's fills under the complete fill set.

        Signed fill proceeds depend on the account's signed-YES exposure
        *before* the fill's trade time.  Delivery order across ingestion lanes
        is not guaranteed: a WS/live-router exit fill can land minutes before
        the REST-confirmed entry fill that created the exposure (2026-10-09 ETH
        audit: exit ingested 1.4s after trade time while its entry took +115s
        through http_poller).  Proceeds computed at ingest then saw zero prior
        exposure and booked a covered close as a fresh mint — the $1.00/contract
        cash inversion the signed-proceeds path was built to avoid.

        This pass recomputes each trusted fill's proceeds from its canonical
        side/action (the intent-resolved position effect that produced the
        original proceeds inputs — identical to the execution form for normal
        fills, and equal to the counterparty-form intent substitution for
        counterparty rows) against the now-complete prior exposure.  Only
        divergent rows are rewritten; the ingest-time value is preserved in
        ``raw_payload`` for audit.  Returns the number of repaired rows.
        """
        if not market_ticker:
            return 0
        repaired = 0
        for f in list(self._fills.values()):
            if f.market_ticker != market_ticker:
                continue
            # Settlement pseudo-fills are cash events, not executions.  Their
            # proceeds are the venue's settlement revenue and must not be
            # recomputed with signed trade math; multi-leg settlement rows also
            # share one timestamp, so treating one as prior exposure can reprice
            # the other back to gross-count cash (observed in production).
            if (
                str(getattr(f, "fill_id", "") or "").startswith("settlement:")
                or str(getattr(f, "ingestion_source", "") or "").lower() == "settlement_rest"
                or getattr(f, "fill_source", None) == "settlement"
                or str(getattr(f, "liquidity_role", "") or "").lower() == "settlement"
            ):
                continue
            if getattr(f, "canonicalization_state", None) not in TRUSTED_CANONICALIZATION_STATES:
                continue
            action = getattr(f, "canonical_position_action", None)
            side = getattr(f, "canonical_position_side", None)
            if action not in ("buy", "sell") or side not in ("yes", "no"):
                continue
            leg_price = f.yes_price_dollars if side == "yes" else f.no_price_dollars
            opp_price = f.no_price_dollars if side == "yes" else f.yes_price_dollars
            if leg_price is None:
                continue
            qty_cc = int(getattr(f, "quantity_cc", 0) or 0)
            if qty_cc <= 0:
                continue
            stored = getattr(f, "proceeds_dollars", None)
            if stored is None:
                continue
            try:
                expected = self._compute_signed_fill_proceeds(
                    market_ticker,
                    execution_action=action,
                    proceeds_side=side,
                    proceeds_price=Decimal(str(leg_price)),
                    opposite_price=Decimal(str(opp_price)) if opp_price is not None else None,
                    count_fp=Decimal(str(f.count_fp or 0)),
                    quantity_cc=qty_cc,
                    before_time=getattr(f, "created_time", None),
                    exclude_fill_id=getattr(f, "fill_id", None),
                    exclude_order_id=getattr(f, "order_id", None),
                    exclude_trade_id=getattr(f, "trade_id", None),
                    fee=Decimal(str(getattr(f, "fee_cost", None) or 0)),
                )
            except Exception:
                continue
            if abs(expected - Decimal(str(stored))) <= Decimal("0.005"):
                continue
            old = Decimal(str(stored))
            f.proceeds_dollars = expected
            try:
                payload = f.raw_payload
                if isinstance(payload, str):
                    payload = json.loads(payload)
                if not isinstance(payload, dict):
                    payload = {}
                payload.setdefault("proceeds_dollars_at_ingest", str(old))
                payload["proceeds_repaired_reason"] = "late_prior_fill_arrival"
                f.raw_payload = payload
            except Exception:
                pass
            logger.warning(
                "[FILL-PROCEEDS-REPAIRED] fill_id=%s ticker=%s stored=%s -> corrected=%s "
                "- prior exposure incomplete at ingest (out-of-order fill delivery)",
                getattr(f, "fill_id", None),
                market_ticker,
                str(old),
                str(expected),
            )
            repaired += 1
        if repaired:
            try:
                self._session_realized_pnl = self._recompute_session_realized_pnl()
                self._session_unrealized_pnl = self._recompute_unrealized_pnl()
            except Exception:
                pass
        return repaired

    def _repair_settlement_proceeds_persisted(self) -> int:
        """Correct settlement pseudo-fill proceeds booked from gross counts.

        2026-11-07: ``record_settlement_proceeds`` originally derived payout
        as ``gross_exchange_count * $1`` — but the exchange ``yes_count`` /
        ``no_count`` fields are gross per-side-form quantities, not residual
        holdings ($84.99 verified phantom across the 39 revenue-documented
        settled markets; fully-exited markets booked a full notional payout
        on $0.00 revenue).  Each row's ``raw_payload`` retains the
        venue-authoritative ``exchange_revenue_dollars`` and ``outcome``, so
        the correct proceeds are derivable: the leg whose ``held_side``
        matches the outcome carries the revenue; every other leg carries 0.

        Idempotent — only divergent rows are rewritten — and runs at the top
        of ``load_from_db`` before fills are read, so restored in-memory
        proceeds match the repaired DB and the periodic flush cannot
        re-persist the buggy values.  ``MERID_SETTLEMENT_PROCEEDS_REPAIR=0``
        disables.  Returns rows repaired.
        """
        if os.environ.get("MERID_SETTLEMENT_PROCEEDS_REPAIR", "1") in (
            "0", "false", "no",
        ):
            return 0
        try:
            conn = sqlite3.connect(self._db_path, timeout=15)
            conn.execute("PRAGMA busy_timeout=15000")
            try:
                rows = conn.execute(
                    "SELECT fill_id, market_ticker, side, proceeds_dollars, "
                    "raw_payload FROM kalshi_fills WHERE fill_id LIKE 'settlement:%'"
                ).fetchall()
            except Exception:
                rows = []
            if not rows:
                conn.close()
                return 0
            # Group legs per market; each leg's raw_payload carries the
            # market outcome + venue revenue (identical on both legs).
            per_market: Dict[str, Dict[str, Any]] = {}
            for fill_id, mt, side, proc, raw in rows:
                try:
                    rp = json.loads(raw) if isinstance(raw, str) and raw else {}
                except Exception:
                    rp = {}
                if not isinstance(rp, dict):
                    rp = {}
                outcome = str(rp.get("outcome") or "").strip().lower()
                rev_raw = rp.get("exchange_revenue_dollars")
                try:
                    revenue = float(rev_raw) if rev_raw is not None else None
                except Exception:
                    revenue = None
                m = per_market.setdefault(mt, {"outcome": outcome, "revenue": revenue, "legs": []})
                # Prefer a non-null revenue/outcome if a sibling leg has it.
                if m["revenue"] is None and revenue is not None:
                    m["revenue"] = revenue
                if not m["outcome"] and outcome:
                    m["outcome"] = outcome
                m["legs"].append((fill_id, side, proc, rp))
            repaired = 0
            for mt, m in per_market.items():
                outcome = m["outcome"]
                revenue = m["revenue"]
                if outcome not in ("yes", "no") or revenue is None:
                    continue  # cannot derive truth — leave untouched
                for fill_id, side, proc, rp in m["legs"]:
                    expected = revenue if side == outcome else 0.0
                    try:
                        stored = float(proc) if proc is not None else None
                    except Exception:
                        stored = None
                    if stored is not None and abs(stored - expected) <= 0.005:
                        continue
                    rp = dict(rp)
                    rp["payout_dollars"] = expected
                    rp["proceeds_repaired_reason"] = (
                        "gross_count_booking_corrected_to_exchange_revenue"
                    )
                    conn.execute(
                        "UPDATE kalshi_fills SET proceeds_dollars = ?, "
                        "raw_payload = ? WHERE fill_id = ?",
                        (expected, json.dumps(rp, default=str), fill_id),
                    )
                    mem = self._fills.get(fill_id)
                    if mem is not None:
                        try:
                            mem.proceeds_dollars = Decimal(str(expected))
                            mem.raw_payload = rp
                        except Exception:
                            pass
                    repaired += 1
            conn.commit()
            conn.close()
            if repaired:
                logger.warning(
                    "[SETTLEMENT-PROCEEDS-REPAIR] corrected %d settlement "
                    "pseudo-fill row(s) to exchange revenue (gross-count "
                    "booking inflated realized PnL)",
                    repaired,
                )
            return repaired
        except Exception as exc:
            logger.debug(
                "[SETTLEMENT-PROCEEDS-REPAIR] persisted repair failed: %s", exc
            )
            try:
                conn.close()
            except Exception:
                pass
            return 0

    async def _repair_settlement_rows_after_canonicalization(
        self,
        market_tickers: Set[str],
    ) -> int:
        """Repair legacy settlement pseudo-rows after execution re-canonicalization.

        Pre-V5 settlement rows were synthesized from inverted ledger exposure.
        This pass reconstructs residual signed YES exposure from authoritative
        execution fills only, voids incorrect synthetic legs (while retaining
        the original row/payload as forensic evidence), and inserts the missing
        correct leg.  Conflicting outcome/revenue evidence skips the market
        rather than fabricating settlement cash.
        """
        if os.environ.get("MERID_SETTLEMENT_V5_REPAIR", "1") in ("0", "false", "no"):
            return 0
        changed = 0
        order_index = self._build_order_rows_index()
        duplicate_loser_ids = self._canonical_duplicate_loser_ids(order_index=order_index)

        def _payload(fill: KalshiFill) -> Dict[str, Any]:
            raw = getattr(fill, "raw_payload", None)
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except Exception:
                    raw = {}
            return dict(raw) if isinstance(raw, dict) else {}

        def _dec(value: Any) -> Optional[Decimal]:
            if value is None:
                return None
            try:
                return Decimal(str(value))
            except Exception:
                return None

        for market_ticker in sorted(t for t in market_tickers if t):
            settlement_rows = sorted(
                (
                    f for f in self._fills.values()
                    if f.market_ticker == market_ticker
                    and (
                        str(f.fill_id).startswith("settlement:")
                        or str(getattr(f, "fill_source", "") or "").lower() == "settlement"
                        or str(getattr(f, "liquidity_role", "") or "").lower() == "settlement"
                    )
                ),
                key=lambda f: (getattr(f, "created_time", None) or datetime.min.replace(tzinfo=timezone.utc), f.fill_id),
            )
            if not settlement_rows:
                continue

            # Residual reconstruction is only valid over a verified execution
            # population.  If any untrusted/provisional/conflicting execution
            # evidence exists, rewriting settlement cash from the subset that
            # survived canonicalization would convert partial truth into a
            # false authoritative residual (including voiding a real payout
            # merely because its entry fill was quarantined).
            try:
                _coverage_status = (
                    self.get_market_accounting_coverage(market_ticker) or {}
                ).get("coverage_status")
            except Exception as _cov_exc:
                _coverage_status = f"coverage_unavailable:{type(_cov_exc).__name__}"
            if _coverage_status not in ("verified_complete", "verified_with_excluded_mirrors"):
                logger.warning(
                    "[SETTLEMENT-V5-REPAIR-SKIP] ticker=%s coverage_status=%s - "
                    "not rewriting settlement rows from incomplete execution evidence",
                    market_ticker,
                    _coverage_status,
                )
                continue

            payloads = {f.fill_id: _payload(f) for f in settlement_rows}
            outcomes = {
                str(rp.get("outcome") or "").strip().lower()
                for rp in payloads.values()
                if str(rp.get("outcome") or "").strip().lower()
            }
            if len(outcomes) != 1 or next(iter(outcomes), "") not in ("yes", "no"):
                logger.warning("[SETTLEMENT-V5-REPAIR-SKIP] ticker=%s missing/conflicting outcome evidence", market_ticker)
                continue
            outcome = next(iter(outcomes))

            revenue_values = {
                str(rp.get("exchange_revenue_dollars"))
                for rp in payloads.values()
                if rp.get("exchange_revenue_dollars") is not None
            }
            if len(revenue_values) > 1:
                logger.warning(
                    "[SETTLEMENT-V5-REPAIR-SKIP] ticker=%s conflicting exchange revenue evidence=%s",
                    market_ticker,
                    sorted(revenue_values),
                )
                continue
            revenue = _dec(next(iter(revenue_values))) if revenue_values else None

            cutoff = min(
                (f.created_time for f in settlement_rows if getattr(f, "created_time", None) is not None),
                default=None,
            )
            if cutoff is None:
                continue

            residual_cc = 0
            for fill in self._fills.values():
                if fill.market_ticker != market_ticker:
                    continue
                if str(fill.fill_id).startswith("settlement:"):
                    continue
                if str(getattr(fill, "fill_source", "") or "").lower() == "settlement":
                    continue
                if str(getattr(fill, "liquidity_role", "") or "").lower() == "settlement":
                    continue
                if self._canonical_fill_class(
                    fill,
                    order_index=order_index,
                    duplicate_loser_ids=duplicate_loser_ids,
                ) != "authoritative":
                    continue
                state = getattr(fill, "canonicalization_state", None)
                if state not in TRUSTED_CANONICALIZATION_STATES:
                    continue
                ct = getattr(fill, "created_time", None)
                if ct is None or ct >= cutoff:
                    continue
                residual_cc += int(self._fill_signed_yes_delta_cc(fill) or 0)

            desired: Dict[str, Dict[str, Any]] = {}
            if residual_cc != 0:
                held_side = "yes" if residual_cc > 0 else "no"
                qty_cc = abs(residual_cc)
                if revenue is not None:
                    if held_side == outcome and revenue <= 0:
                        logger.warning(
                            "[SETTLEMENT-V5-REPAIR-SKIP] ticker=%s winner residual=%s contradicts revenue=%s",
                            market_ticker,
                            residual_cc,
                            revenue,
                        )
                        continue
                    if held_side != outcome and revenue > 0:
                        logger.warning(
                            "[SETTLEMENT-V5-REPAIR-SKIP] ticker=%s loser residual=%s contradicts positive revenue=%s (local fills may be incomplete)",
                            market_ticker,
                            residual_cc,
                            revenue,
                        )
                        continue
                    payout = revenue if held_side == outcome else Decimal("0")
                else:
                    payout = (Decimal(qty_cc) / Decimal(100)) if held_side == outcome else Decimal("0")
                desired[held_side] = {
                    "qty_cc": qty_cc,
                    "delta_cc": -residual_cc,
                    "payout": payout,
                    "basis": "ledger_residual",
                }
            elif revenue is not None and revenue > 0:
                qty_cc = int((revenue * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                desired[outcome] = {
                    "qty_cc": qty_cc,
                    "delta_cc": 0,
                    "payout": revenue,
                    "basis": "exchange_revenue_implied",
                }

            settlement_time = None
            for rp in payloads.values():
                if rp.get("settlement_time"):
                    settlement_time = str(rp.get("settlement_time"))
                    break
            if settlement_time is None:
                settlement_time = (cutoff - timedelta(seconds=1)).isoformat()

            def _target_prices(side: str) -> Tuple[Optional[Decimal], Optional[Decimal], int]:
                won = side == outcome
                price_c = 100 if won else 0
                yes_px = (Decimal("1.0") if won else Decimal("0.0")) if side == "yes" else None
                no_px = (Decimal("1.0") if won else Decimal("0.0")) if side == "no" else None
                return yes_px, no_px, price_c

            existing_by_side: Dict[str, KalshiFill] = {}
            for row in settlement_rows:
                side = str(row.fill_id).rsplit(":", 1)[-1].lower()
                if side not in ("yes", "no"):
                    side = str(row.side or "").lower()
                if side in ("yes", "no"):
                    existing_by_side[side] = row

            def _pre_repair_payload(rp: Dict[str, Any], row: KalshiFill) -> Dict[str, Any]:
                if "pre_v5_settlement_repair" not in rp:
                    rp["pre_v5_settlement_repair"] = {
                        "count_fp": str(getattr(row, "count_fp", "")),
                        "quantity_cc": getattr(row, "quantity_cc", None),
                        "canonical_yes_delta_cc": getattr(row, "canonical_yes_delta_cc", None),
                        "proceeds_dollars": str(getattr(row, "proceeds_dollars", "")),
                        "held_side": rp.get("held_side"),
                        "held_contracts": rp.get("held_contracts"),
                        "payout_dollars": rp.get("payout_dollars"),
                    }
                return rp

            for side, row in sorted(existing_by_side.items()):
                rp = dict(payloads.get(row.fill_id) or _payload(row))
                target = desired.get(side)
                if target is None:
                    already_void = (
                        int(getattr(row, "quantity_cc", 0) or 0) == 0
                        and int(getattr(row, "canonical_yes_delta_cc", 0) or 0) == 0
                        and Decimal(str(getattr(row, "proceeds_dollars", None) or 0)) == 0
                    )
                    if already_void and rp.get("settlement_repair_reason") == "v5_residual_reconstruction":
                        continue
                    rp = _pre_repair_payload(rp, row)
                    rp.update({
                        "kind": "settlement",
                        "market_ticker": market_ticker,
                        "outcome": outcome,
                        "settlement_time": settlement_time,
                        "held_side": side,
                        "held_contracts": 0.0,
                        "payout_dollars": 0.0,
                        "held_basis": "voided_incorrect_leg",
                        "settlement_repair_reason": "v5_residual_reconstruction",
                        "settlement_repair_version": 1,
                        "residual_yes_cc": residual_cc,
                    })
                    row.count_fp = Decimal("0")
                    row.quantity_cc = 0
                    row.proceeds_dollars = Decimal("0")
                    row.canonical_yes_delta_cc = 0
                    row.canonical_leg_price_cents = 0
                    row.canonicalization_version = CANONICALIZATION_VERSION
                    row.canonicalization_state = row.canonicalization_state or "TRUSTED_BACKFILLED_V1"
                    row.raw_payload = rp
                    changed += 1
                    continue

                qty_cc = int(target["qty_cc"])
                payout = Decimal(str(target["payout"]))
                delta_cc = int(target["delta_cc"])
                yes_px, no_px, price_c = _target_prices(side)
                matches = (
                    int(getattr(row, "quantity_cc", 0) or 0) == qty_cc
                    and int(getattr(row, "canonical_yes_delta_cc", 0) or 0) == delta_cc
                    and getattr(row, "proceeds_dollars", None) is not None
                    and abs(Decimal(str(row.proceeds_dollars)) - payout) <= Decimal("0.000001")
                )
                if matches and rp.get("settlement_repair_reason") == "v5_residual_reconstruction":
                    continue
                rp = _pre_repair_payload(rp, row)
                rp.update({
                    "kind": "settlement",
                    "market_ticker": market_ticker,
                    "outcome": outcome,
                    "settlement_time": settlement_time,
                    "held_side": side,
                    "held_contracts": float(Decimal(qty_cc) / Decimal(100)),
                    "payout_dollars": float(payout),
                    "exchange_revenue_dollars": float(revenue) if revenue is not None else rp.get("exchange_revenue_dollars"),
                    "held_basis": target["basis"],
                    "settlement_repair_reason": "v5_residual_reconstruction",
                    "settlement_repair_version": 1,
                    "residual_yes_cc": residual_cc,
                })
                row.side = side
                row.action = "sell"
                row.count_fp = Decimal(qty_cc) / Decimal(100)
                row.quantity_cc = qty_cc
                row.yes_price_dollars = yes_px
                row.no_price_dollars = no_px
                row.fee_cost = Decimal("0")
                row.proceeds_dollars = payout
                row.execution_outcome_side = side
                row.execution_action = "sell"
                row.execution_price_cents = price_c
                row.canonical_position_side = side
                row.canonical_position_action = "sell"
                row.canonical_leg_price_cents = price_c
                row.canonical_yes_delta_cc = delta_cc
                row.canonicalization_version = CANONICALIZATION_VERSION
                row.canonicalization_state = row.canonicalization_state or "TRUSTED_BACKFILLED_V1"
                row.raw_payload = rp
                changed += 1

            for side, target in sorted(desired.items()):
                if side in existing_by_side:
                    continue
                qty_cc = int(target["qty_cc"])
                payout = Decimal(str(target["payout"]))
                delta_cc = int(target["delta_cc"])
                yes_px, no_px, price_c = _target_prices(side)
                fill_id = f"settlement:{market_ticker}:{side}"
                rp = {
                    "kind": "settlement",
                    "market_ticker": market_ticker,
                    "outcome": outcome,
                    "settlement_time": settlement_time,
                    "held_side": side,
                    "held_contracts": float(Decimal(qty_cc) / Decimal(100)),
                    "payout_dollars": float(payout),
                    "exchange_revenue_dollars": float(revenue) if revenue is not None else None,
                    "held_basis": target["basis"],
                    "settlement_repair_reason": "v5_residual_reconstruction",
                    "settlement_repair_version": 1,
                    "residual_yes_cc": residual_cc,
                }
                row = KalshiFill(
                    fill_id=fill_id,
                    trade_id=None,
                    order_id=None,
                    market_ticker=market_ticker,
                    side=side,
                    action="sell",
                    count_fp=Decimal(qty_cc) / Decimal(100),
                    quantity_cc=qty_cc,
                    yes_price_dollars=yes_px,
                    no_price_dollars=no_px,
                    fee_cost=Decimal("0"),
                    proceeds_dollars=payout,
                    execution_outcome_side=side,
                    execution_action="sell",
                    execution_price_cents=price_c,
                    canonical_position_side=side,
                    canonical_position_action="sell",
                    canonical_leg_price_cents=price_c,
                    canonical_yes_delta_cc=delta_cc,
                    ledger_schema_version=LEDGER_SCHEMA_VERSION,
                    canonicalization_version=CANONICALIZATION_VERSION,
                    canonicalization_state="TRUSTED_BACKFILLED_V1",
                    liquidity_role="settlement",
                    created_time=cutoff,
                    ingested_at=datetime.now(timezone.utc),
                    ingestion_source="settlement_rest",
                    reconciled=True,
                    raw_payload=rp,
                    fill_source="settlement",
                    is_exit=True,
                    reduce_only=True,
                    entry_or_exit="exit",
                )
                self._fills[fill_id] = row
                try:
                    self._index_fill(row)
                except Exception:
                    pass
                changed += 1

            logger.warning(
                "[SETTLEMENT-V5-REPAIR] ticker=%s residual_yes_cc=%s outcome=%s desired=%s rows=%s",
                market_ticker,
                residual_cc,
                outcome,
                sorted(desired),
                len(settlement_rows),
            )

        if changed:
            logger.warning(
                "[SETTLEMENT-V5-REPAIR] corrected/inserted %d settlement pseudo-fill row(s) after canonicalization",
                changed,
            )
        return changed

    def _replay_market_position(self, market_ticker: str) -> Optional[Dict[str, Any]]:
        """Rebuild the open-position record for a market by replaying its fills.

        Positions are derived state: every trusted fill in ``self._fills`` for
        the ticker is applied in fill-time order through the signed-YES math.
        This makes incremental and replay accounting identical and makes
        provisional-fill promotion naturally idempotent — the promoted row
        carries the same signed delta, so replaying it mutates nothing new.
        """
        def _fill_order_key(f: KalshiFill):
            ct = getattr(f, "created_time", None)
            try:
                ts = ct.timestamp() if ct else 0.0
            except Exception:
                ts = 0.0
            return (ts, f.fill_id or "")

        duplicate_loser_ids = self._canonical_duplicate_loser_ids(
            fills=[row for row in self._fills.values() if row.market_ticker == market_ticker]
        )
        fills = [
            f for f in self._fills.values()
            if f.market_ticker == market_ticker
            and self._fill_position_effective(f, duplicate_loser_ids=duplicate_loser_ids)
        ]
        fills.sort(key=_fill_order_key)

        position: Optional[Dict[str, Any]] = None
        for f in fills:
            if position is None:
                position = self._create_new_position(f)
            else:
                self._update_position_with_fill(position, f)
            if self._position_is_closed(position):
                position = None

        if position is not None:
            # Carry already-credited partial-exit PnL across the rebuild, but
            # only while the rebuilt position continues the same segment
            # (identical opening fill).  A close/reopen boundary resets it.
            prior = self._open_positions.get(market_ticker)
            if (
                prior is not None
                and position.get("fills")
                and prior.get("fills")
                and position["fills"][0] == prior["fills"][0]
            ):
                position["realized_credited"] = prior.get(
                    "realized_credited", Decimal("0")
                )
            self._open_positions[market_ticker] = position
        else:
            self._open_positions.pop(market_ticker, None)
        return position

    def _create_new_position(self, fill: KalshiFill) -> Dict[str, Any]:
        """Create new position state from fill.

        The position's held side and basis come from the fill's signed-YES
        delta and the *held-side* leg price — never the canonical execution
        leg, which is the counterparty leg for complement-form fills.
        """
        delta_cc = self._fill_signed_yes_delta_cc(fill) or 0
        held_side = "yes" if delta_cc > 0 else "no"
        leg_price = _fill_position_side_price_cents(fill, held_side)
        if leg_price is None:
            leg_price = float(fill.price_cents or 0)
        contracts = (
            Decimal(abs(delta_cc)) / Decimal(100)
            if delta_cc
            else Decimal(str(fill.count_fp or 0))
        )
        return {
            "market_ticker": fill.market_ticker,
            "side": held_side,
            "signed_yes_cc": delta_cc,
            "total_contracts": contracts,
            "avg_price_cents": leg_price,
            "total_cost_cents": contracts * Decimal(str(leg_price)),
            # ``fees_cents`` is the acquisition-fee cost basis attributable to
            # the currently open contracts.  It is released proportionally on
            # partial exits; ``total_entry_fees_cents`` preserves the full
            # segment-level acquisition-fee input for counterfactual audit.
            "fees_cents": fee_dollars_to_cents_exact(fill.fee_cost),
            "total_entry_fees_cents": fee_dollars_to_cents_exact(fill.fee_cost),
            "fills": [fill.fill_id],
            "realized_credited": Decimal("0"),
            "created_at": fill.created_time.isoformat(),
        }

    def _update_position_with_fill(self, position: Dict[str, Any], fill: KalshiFill) -> None:
        """Update position state with new fill (signed-YES semantics).

        Acquisitions weighted-average the basis at the fill's held-side leg
        price; reductions release basis at the running average so residual
        contracts keep their entry basis.  A delta that crosses zero closes
        the held side and opens the residual on the opposite side.
        """
        position["fills"].append(fill.fill_id)

        delta_cc = self._fill_signed_yes_delta_cc(fill) or 0
        old_signed = position.get("signed_yes_cc")
        if old_signed is None:
            # Legacy in-memory positions without signed tracking.
            sign = 1 if position.get("side") == "yes" else -1
            old_signed = int(Decimal(str(position.get("total_contracts", 0))) * 100) * sign
        new_signed = old_signed + delta_cc
        old_contracts = Decimal(str(position["total_contracts"]))
        old_cost = Decimal(str(position["total_cost_cents"]))
        old_fee_basis_cents = Decimal(str(position.get("fees_cents") or 0))
        total_entry_fees_cents = Decimal(str(
            position.get("total_entry_fees_cents")
            if position.get("total_entry_fees_cents") is not None
            else old_fee_basis_cents
        ))
        fill_fee_cents = fee_dollars_to_cents_exact(fill.fee_cost)
        held_side = position.get("side") or ("yes" if old_signed > 0 else "no")

        if delta_cc and (old_signed == 0 or (delta_cc > 0) == (old_signed > 0)):
            # Acquiring more of the held side.
            add_fp = Decimal(abs(delta_cc)) / Decimal(100)
            leg_price = _fill_position_side_price_cents(fill, held_side)
            if leg_price is None:
                leg_price = float(fill.price_cents or 0)
            position["total_contracts"] = old_contracts + add_fp
            position["total_cost_cents"] = old_cost + add_fp * Decimal(str(leg_price))
            position["fees_cents"] = old_fee_basis_cents + fill_fee_cents
            position["total_entry_fees_cents"] = total_entry_fees_cents + fill_fee_cents
        elif delta_cc:
            # Reducing the held side — possibly flipping it.  Release cost
            # proportionally from the exact aggregate basis.  Deriving it from
            # the integer-cent display average both mis-prices partial exits
            # and leaves a spurious residual basis after weighted multi-fill
            # entries (e.g. 36c+37c entries averaged to 36c).
            close_fp = Decimal(min(abs(delta_cc), abs(old_signed))) / Decimal(100)
            remaining_fp = max(Decimal("0"), old_contracts - close_fp)
            if old_contracts > 0:
                remaining_cost = old_cost * (remaining_fp / old_contracts)
                residual_fee_basis_cents = old_fee_basis_cents * (remaining_fp / old_contracts)
            else:
                remaining_cost = Decimal("0")
                residual_fee_basis_cents = Decimal("0")
            if abs(delta_cc) > abs(old_signed):
                flip_cc = new_signed
                flip_side = "yes" if flip_cc > 0 else "no"
                flip_price = _fill_position_side_price_cents(fill, flip_side)
                if flip_price is None:
                    flip_price = float(fill.price_cents or 0)
                flip_fp = Decimal(abs(flip_cc)) / Decimal(100)
                total_fill_fp = Decimal(abs(delta_cc)) / Decimal(100)
                flip_fee_basis_cents = (
                    fill_fee_cents * (flip_fp / total_fill_fp)
                    if total_fill_fp > 0 else Decimal("0")
                )
                position["total_contracts"] = flip_fp
                position["total_cost_cents"] = flip_fp * Decimal(str(flip_price))
                # The closing portion of a flip fill is exit cash; only the
                # residual opening portion contributes acquisition-fee basis
                # to the new opposite-side segment.
                position["fees_cents"] = flip_fee_basis_cents
                position["total_entry_fees_cents"] = flip_fee_basis_cents
                held_side = flip_side
                logger.warning(
                    "[FILLS-LEDGER] Exposure reversal: market=%s old_signed_cc=%d delta_cc=%d new_signed_cc=%d",
                    fill.market_ticker, old_signed, delta_cc, new_signed,
                )
            else:
                position["total_contracts"] = old_contracts - Decimal(abs(delta_cc)) / Decimal(100)
                position["total_cost_cents"] = remaining_cost
                # Exit-fill fees are already netted inside the exit fill's
                # authoritative cash proceeds.  Only the proportional entry-fee
                # basis of the residual contracts may remain for settlement;
                # the segment-level total is retained separately for audit.
                position["fees_cents"] = residual_fee_basis_cents
                position["total_entry_fees_cents"] = total_entry_fees_cents

        position["signed_yes_cc"] = new_signed
        if new_signed != 0:
            position["side"] = "yes" if new_signed > 0 else "no"
        total_contracts = Decimal(str(position["total_contracts"]))
        if total_contracts > 0:
            position["avg_price_cents"] = _quantize_position_price_cents(
                Decimal(str(position["total_cost_cents"])) / total_contracts
            )

    def _position_is_closed(self, position: Dict[str, Any]) -> bool:
        """Check if position is closed (net contracts = 0).

        Args:
            position: Position state

        Returns:
            True if position is closed
        """
        return position["total_contracts"] == 0

    def _compute_realized_pnl(self, position: Dict[str, Any]) -> Decimal:
        """Compute realized PnL from closed position.

        Replays the position's fills in order: ``proceeds_dollars`` is the
        signed cash the exchange booked per fill (fee-inclusive).  Kalshi
        nets complement holdings at fill time, so the pair redemption on a
        complement-covering fill is already inside ``proceeds_dollars`` (the
        covered portion credits the opposite leg).  Counting an additional
        $1/contract pair term here double-counted that redemption on every
        complement-form exit (2026-09-23 model, verified against live
        balance deltas).
        """
        cash = Decimal("0")
        for fill_id in position["fills"]:
            fill = self._fills.get(fill_id)
            if not fill:
                continue
            if fill.proceeds_dollars is not None:
                cash += fill.proceeds_dollars
        return cash

    def _replay_market_lifecycle_pnl(self, market_ticker: str) -> Tuple[Decimal, Decimal]:
        """Replay a market's fills and return (closed-segment PnL, open-segment cash).

        Segments split each time signed exposure returns to zero; the open
        tail is returned separately so callers can distinguish realized from
        in-flight economics.
        """
        duplicate_loser_ids = self._canonical_duplicate_loser_ids(
            fills=[row for row in self._fills.values() if row.market_ticker == market_ticker]
        )
        fills = [
            f for f in self._fills.values()
            if f.market_ticker == market_ticker
            and self._fill_position_effective(f, duplicate_loser_ids=duplicate_loser_ids)
        ]
        def _fill_order_key(f: KalshiFill):
            ct = getattr(f, "created_time", None)
            try:
                ts = ct.timestamp() if ct else 0.0
            except Exception:
                ts = 0.0
            return (ts, f.fill_id or "")
        fills.sort(key=_fill_order_key)
        signed_cc = 0
        seg_cash = Decimal("0")
        realized = Decimal("0")
        for f in fills:
            if f.proceeds_dollars is not None:
                seg_cash += f.proceeds_dollars
            signed_cc += self._fill_signed_yes_delta_cc(f) or 0
            if signed_cc == 0:
                realized += seg_cash
                seg_cash = Decimal("0")
        return realized, seg_cash

    def _closing_segment_pnl(self, market_ticker: str) -> Decimal:
        """PnL of the segment that just closed on this market.

        Replays the market's effective fills in order and returns the cash
        accumulated since the last time signed YES exposure
        crossed zero — i.e. exactly the fills of the segment closed by the
        most recent fill.  Unlike ``_compute_realized_pnl(position)`` this
        sees the closing fill itself and is robust to stale position records.
        """
        duplicate_loser_ids = self._canonical_duplicate_loser_ids(
            fills=[row for row in self._fills.values() if row.market_ticker == market_ticker]
        )
        fills = [
            f for f in self._fills.values()
            if f.market_ticker == market_ticker
            and self._fill_position_effective(f, duplicate_loser_ids=duplicate_loser_ids)
        ]
        def _fill_order_key(f: KalshiFill):
            ct = getattr(f, "created_time", None)
            try:
                ts = ct.timestamp() if ct else 0.0
            except Exception:
                ts = 0.0
            return (ts, f.fill_id or "")
        fills.sort(key=_fill_order_key)
        signed_cc = 0
        seg_value = Decimal("0")
        last_closed = Decimal("0")
        for f in fills:
            if f.proceeds_dollars is not None:
                seg_value += f.proceeds_dollars
            signed_cc += self._fill_signed_yes_delta_cc(f) or 0
            if signed_cc == 0:
                last_closed = seg_value
                seg_value = Decimal("0")
        return last_closed

    def _recompute_session_realized_pnl(self) -> Decimal:
        """Recompute session realized PnL by replaying session fills per market."""
        try:
            session_date = self._last_session_start_date or self._get_current_session_date()
            session_start_dt = datetime.fromisoformat(f"{session_date}T00:00:00+00:00")
        except Exception:
            session_start_dt = None
        markets = set()
        duplicate_loser_ids = self._canonical_duplicate_loser_ids()
        for f in self._fills.values():
            if not self._fill_position_effective(f, duplicate_loser_ids=duplicate_loser_ids):
                continue
            if session_start_dt is not None:
                ct = getattr(f, "created_time", None)
                if ct is None or ct < session_start_dt:
                    continue
            markets.add(f.market_ticker)
        total = Decimal("0")
        for market in markets:
            realized, _open_tail = self._replay_market_lifecycle_pnl(market)
            total += realized
            # Partial-exit credits on the still-open segment were already
            # realized into the session; include them so the recompute does
            # not silently drop live partial PnL.
            open_pos = self._open_positions.get(market)
            if open_pos is not None:
                total += Decimal(str(open_pos.get("realized_credited") or 0))
        return total

    def _is_same_economic_fill(self, a: KalshiFill, b: KalshiFill) -> bool:
        """Return True if two fills represent the same economic execution.

        Used to match a provisional live-router fill with the later authoritative
        HTTP/WS fill so the two sources collapse to one state mutation.

        The comparison is on:
          - market ticker,
          - exchange order_id (when present on both),
          - quantity in centi-contracts,
          - canonical signed-YES delta (exposure effect), and
          - the execution price expressed in a single leg (the YES leg by
            preference) so counterparty-equivalent forms (SELL_NO vs BUY_YES,
            BUY_NO vs SELL_YES) compare on the same price axis.

        We compare on the YES leg because Kalshi's V2 payloads report both legs
        and the YES price is the same scalar regardless of which form the taker
        reports.  If only one leg is present, we compute the complement only for
        the purpose of this identity check; the derived value is never used as a
        cost basis.
        """
        if a.market_ticker != b.market_ticker:
            return False
        if a.order_id and b.order_id and a.order_id != b.order_id:
            return False
        if (a.quantity_cc or 0) != (b.quantity_cc or 0):
            return False
        if (a.canonical_yes_delta_cc or 0) != (b.canonical_yes_delta_cc or 0):
            return False

        # Compare the unordered market pair {YES, NO}.  V2 payloads and internal
        # records may label the two legs differently; the sorted pair is
        # invariant under label swaps and collapses counterparty-equivalent fills
        # (BUY_NO vs SELL_YES, SELL_NO vs BUY_YES) onto the same market state.
        a_yes, a_no = self._market_price_pair_for_dedupe(a)
        b_yes, b_no = self._market_price_pair_for_dedupe(b)
        if a_yes is None or b_yes is None:
            return False
        # Check both possible orientations; if either matches within 1c, the
        # two fills represent the same execution state.
        return (
            (abs(a_yes - b_yes) <= 1 and abs(a_no - b_no) <= 1)
            or (abs(a_yes - b_no) <= 1 and abs(a_no - b_yes) <= 1)
        )

    def _yes_price_cents_for_dedupe(self, fill: KalshiFill) -> Optional[int]:
        """Return the YES-leg price in cents for identity comparison.

        Prefer an explicit ``yes_price_dollars``.  When it is missing but the
        NO-leg price is present, compute the YES complement only for deduplication
        (100c - no_cents).  If neither leg is present and the canonical execution
        side is known, use ``canonical_leg_price_cents`` and complement it when the
        canonical side is ``no``.
        """
        yes, no = self._market_price_pair_for_dedupe(fill)
        if yes is None or no is None:
            return None
        return yes

    def _market_price_pair_for_dedupe(self, fill: KalshiFill) -> Tuple[Optional[int], Optional[int]]:
        """Return (yes_cents, no_cents) market prices for identity comparison.

        The pair is canonicalized by sorting the two leg prices.  Kalshi V2
        payloads and our internal records may have ``yes_price_dollars`` and
        ``no_price_dollars`` labels swapped; the unordered market pair is
        invariant under label swaps, so two fills with the same market state
        compare as equal even when their per-leg labels differ.
        """
        yes = _safe_price_to_cents(fill.yes_price_dollars)
        no = _safe_price_to_cents(fill.no_price_dollars)

        if yes is not None and no is not None:
            # Both legs present.  The two values should be complements of a
            # binary market (YES + NO = 100c).  Round-then-sort so swapped
            # labels still match and a one-cent rounding drift is tolerated.
            if abs(yes + no - 100) <= 1:
                low, high = (yes, no) if yes <= no else (no, yes)
                return (low, high)
            # Non-complement drift: orient by which leg matches the canonical
            # execution-side price.
            canon = fill.canonical_leg_price_cents
            side = (fill.canonical_position_side or "").lower()
            if canon is not None and side in ("yes", "no"):
                if side == "yes":
                    if abs(yes - canon) <= 1:
                        return (yes, no)
                    if abs(no - canon) <= 1:
                        return (no, yes)
                else:
                    if abs(no - canon) <= 1:
                        return (yes, no)
                    if abs(yes - canon) <= 1:
                        return (no, yes)
            # Last resort: trust the labels as-is.
            return (yes, no)

        canon = fill.canonical_leg_price_cents
        side = (fill.canonical_position_side or "").lower()

        if yes is not None:
            other = 100 - yes
            # Orient by execution/canonical side when available.
            if side == "yes" and (canon is None or abs(yes - canon) <= 1):
                return (yes, other)
            if side == "no" and (canon is None or abs(other - canon) <= 1):
                return (other, yes)  # yes field is the NO price
            return (yes, other)

        if no is not None:
            other = 100 - no
            if side == "no" and (canon is None or abs(no - canon) <= 1):
                return (other, no)
            if side == "yes" and (canon is None or abs(other - canon) <= 1):
                return (no, other)  # no field is the YES price
            return (other, no)

        if canon is not None:
            if side == "yes":
                return (canon, 100 - canon)
            if side == "no":
                return (100 - canon, canon)

        return (None, None)

    def _reindex_fill_id(self, old_id: str, new_id: str, fill: KalshiFill) -> None:
        """Move secondary indexes from ``old_id`` to ``new_id`` after promotion."""
        if old_id == new_id:
            return

        # Primary fill store
        if old_id in self._fills:
            self._fills[new_id] = self._fills.pop(old_id)

        # trade_id -> primary fill_id (the key itself normally survives the
        # rekey; only the primary row id changes)
        for trade_key, primary_id in list(self._fills_by_trade.items()):
            if primary_id == old_id:
                self._fills_by_trade[trade_key] = new_id
        current_trade_key = str(getattr(fill, "trade_id", None) or "")
        if current_trade_key:
            self._fills_by_trade[current_trade_key] = new_id

        # order_id -> [fill_id, ...]
        order_id = fill.order_id
        if order_id and order_id in self._fills_by_order:
            order_list = self._fills_by_order[order_id]
            if old_id in order_list:
                order_list.remove(old_id)
            if new_id not in order_list:
                order_list.append(new_id)

        # market_ticker -> [fill_id, ...]
        market = fill.market_ticker
        if market and market in self._fills_by_market:
            market_list = self._fills_by_market[market]
            if old_id in market_list:
                market_list.remove(old_id)
            if new_id not in market_list:
                market_list.append(new_id)

        # In-memory position tracking (fills list only; economics are unchanged)
        instrument_key = self._get_instrument_key(fill)
        pos = self._open_positions.get(instrument_key)
        if pos:
            pos_fills = pos.get("fills", [])
            pos["fills"] = [new_id if fid == old_id else fid for fid in pos_fills]

    async def _backfill_canonical_from_raw(self, db=None) -> int:
        """Re-canonicalize persisted rows whose canonicalization version is stale.

        Rows written before the V2 canonicalizer (and any live-router fill that
        leaked into the DB with counterparty-form fields) are replayed through the
        current ``_parse_fill`` using the preserved ``raw_payload``.  This repairs
        stale canonical side/action, leg price, signed proceeds, and fee values on
        the next restart without requiring a manual DB migration.

        When ``db`` is provided the bumped canonicalization version (and any
        corrected canonical economics) is persisted, so repaired/quarantined rows
        are not re-parsed — and re-warned — on every restart.

        Returns the number of rows whose canonical economics changed.
        """
        changed = 0
        _version_bumped_ids: List[str] = []
        _changed_rows: List[KalshiFill] = []
        _changed_markets: Set[str] = set()
        for original in list(self._fills.values()):
            if original.canonicalization_version >= CANONICALIZATION_VERSION:
                continue
            _is_settlement_row = (
                str(original.fill_id).startswith("settlement:")
                or str(getattr(original, "fill_source", "") or "").lower() == "settlement"
                or str(getattr(original, "liquidity_role", "") or "").lower() == "settlement"
            )
            if _is_settlement_row:
                # Settlement rows are locally synthesized cash/position-close
                # records, not exchange execution payloads.  Generic reparse
                # cannot canonicalize them and only emits a restart-long
                # warning storm; residual-aware repair is handled separately.
                original.canonicalization_version = CANONICALIZATION_VERSION
                original.ledger_schema_version = LEDGER_SCHEMA_VERSION
                _version_bumped_ids.append(original.fill_id)
                continue
            if not original.raw_payload:
                continue
            # Repair/audit envelopes are not exchange raws: the proceeds repair
            # writes proceeds_dollars_at_ingest/proceeds_repaired_reason into a
            # raw_payload that may be otherwise empty (router-sourced fills have
            # no exchange payload).  A dict with no fill-identity key cannot be
            # canonicalized — feeding it to _parse_fill manufactures a derived_*
            # id and an UNTRUSTED quarantine every restart.
            _rp = original.raw_payload
            if isinstance(_rp, str):
                try:
                    _rp = json.loads(_rp)
                except Exception:
                    _rp = None
            if isinstance(_rp, dict) and not any(
                _rp.get(k) for k in ("fill_id", "trade_id", "id", "market_ticker", "ticker")
            ):
                original.canonicalization_version = CANONICALIZATION_VERSION
                original.ledger_schema_version = LEDGER_SCHEMA_VERSION
                _version_bumped_ids.append(original.fill_id)
                continue
            try:
                reparsed = self._parse_fill(original.raw_payload, original.ingestion_source or "http_poller")
            except Exception as e:
                logger.warning("[FILLS-LEDGER-BACKFILL] parse failed %s: %s", original.fill_id, e)
                continue
            if reparsed.canonicalization_state not in TRUSTED_CANONICALIZATION_STATES:
                _reparse_reason = str(getattr(reparsed, "unmatched_reason", "") or "")
                _positive_conflict = (
                    reparsed.canonicalization_state in ("UNTRUSTED_SIDE_CONFLICT", "UNTRUSTED_POST_POSITION")
                    or "proceeds_price_count_mismatch" in _reparse_reason
                )
                _quarantined_now = (
                    _positive_conflict
                    and original.canonicalization_state in TRUSTED_CANONICALIZATION_STATES
                )
                if _quarantined_now:
                    # A trusted stale row cannot remain authoritative after the
                    # current canonicalizer finds positive contradictory economic
                    # evidence (side/proceeds/venue-post-position conflict).  Keep
                    # the original economic fields for forensics, but flip the
                    # durable state that every canonical consumer uses as its
                    # fail-closed gate.
                    original.canonicalization_state = reparsed.canonicalization_state
                    original.unmatched = True
                    original.unmatched_reason = (
                        f"canonical_backfill_{_reparse_reason or reparsed.canonicalization_state}"
                    )
                    changed += 1
                    _changed_rows.append(original)
                    if original.market_ticker:
                        _changed_markets.add(original.market_ticker)
                    logger.warning(
                        "[FILLS-LEDGER-BACKFILL-QUARANTINE] %s reparse found %s (%s); "
                        "row excluded from authoritative accounting",
                        original.fill_id,
                        reparsed.canonicalization_state,
                        _reparse_reason,
                    )
                else:
                    logger.info(
                        "[FILLS-LEDGER-BACKFILL] %s reparse untrusted (%s); leaving original",
                        original.fill_id, reparsed.canonicalization_state,
                    )
                # Still stamp the row with the current version: the reparse
                # outcome is deterministic for this canonicalizer, so without the
                # bump the same warnings re-emit on every restart forever.
                original.canonicalization_version = CANONICALIZATION_VERSION
                original.ledger_schema_version = LEDGER_SCHEMA_VERSION
                if not _quarantined_now:
                    _version_bumped_ids.append(original.fill_id)
                continue

            # Only update the canonical economics.  Preserve identity, intent
            # provenance, entry/exit metadata, and the original unmatched flag
            # because the ledger already accepted this fill once.
            _economics_changed = (
                reparsed.side != original.side
                or reparsed.action != original.action
                or reparsed.execution_outcome_side != original.execution_outcome_side
                or reparsed.execution_action != original.execution_action
                or reparsed.execution_price_cents != original.execution_price_cents
                or reparsed.yes_price_dollars != original.yes_price_dollars
                or reparsed.no_price_dollars != original.no_price_dollars
                or reparsed.fee_cost != original.fee_cost
                or reparsed.proceeds_dollars != original.proceeds_dollars
                or reparsed.canonical_position_side != original.canonical_position_side
                or reparsed.canonical_position_action != original.canonical_position_action
                or reparsed.canonical_leg_price_cents != original.canonical_leg_price_cents
                or reparsed.canonical_yes_delta_cc != original.canonical_yes_delta_cc
            )

            if _economics_changed:
                original.side = reparsed.side
                original.action = reparsed.action
                original.execution_outcome_side = reparsed.execution_outcome_side
                original.execution_action = reparsed.execution_action
                original.execution_price_cents = reparsed.execution_price_cents
                original.yes_price_dollars = reparsed.yes_price_dollars
                original.no_price_dollars = reparsed.no_price_dollars
                original.fee_cost = reparsed.fee_cost
                original.proceeds_dollars = reparsed.proceeds_dollars
                original.canonical_position_side = reparsed.canonical_position_side
                original.canonical_position_action = reparsed.canonical_position_action
                original.canonical_leg_price_cents = reparsed.canonical_leg_price_cents
                original.canonical_yes_delta_cc = reparsed.canonical_yes_delta_cc
                original.canonicalization_state = reparsed.canonicalization_state
                changed += 1
                _changed_rows.append(original)
                if original.market_ticker:
                    _changed_markets.add(original.market_ticker)
                logger.info(
                    "[FILLS-LEDGER-BACKFILL] %s re-canonicalized to side=%s action=%s "
                    "canon=%s/%s leg=%s proceeds=%s",
                    original.fill_id, original.side, original.action,
                    original.canonical_position_side, original.canonical_position_action,
                    original.canonical_leg_price_cents, original.proceeds_dollars,
                )

            # Always bump the version so this row is not re-parsed on every restart.
            original.canonicalization_version = CANONICALIZATION_VERSION
            original.ledger_schema_version = LEDGER_SCHEMA_VERSION
            if not _economics_changed:
                _version_bumped_ids.append(original.fill_id)

        # Persist the durable outcome: version stamps for every reparsed row and
        # corrected canonical economics for rows whose re-parse produced trusted
        # changes.  Without this the in-memory bump evaporates on exit and the
        # whole backfill (plus its warning storm) replays on the next restart.
        if db is not None and (_version_bumped_ids or changed):
            for _fid in _version_bumped_ids:
                try:
                    await self._execute_with_retry(
                        db,
                        "UPDATE kalshi_fills SET canonicalization_version=?, ledger_schema_version=? WHERE fill_id=?",
                        (CANONICALIZATION_VERSION, LEDGER_SCHEMA_VERSION, _fid),
                    )
                except Exception as e:
                    logger.debug("[FILLS-LEDGER-BACKFILL] version stamp failed %s: %s", _fid, e)
            for original in _changed_rows:
                try:
                    await self._execute_with_retry(
                        db,
                        "UPDATE kalshi_fills SET side=?, action=?, execution_outcome_side=?, "
                        "execution_action=?, execution_price_cents=?, yes_price_dollars=?, "
                        "no_price_dollars=?, fee_cost=?, proceeds_dollars=?, "
                        "canonical_position_side=?, canonical_position_action=?, "
                        "canonical_leg_price_cents=?, canonical_yes_delta_cc=?, "
                        "canonicalization_state=?, canonicalization_version=?, "
                        "ledger_schema_version=? WHERE fill_id=?",
                        (
                            original.side, original.action,
                            original.execution_outcome_side, original.execution_action,
                            original.execution_price_cents,
                            str(original.yes_price_dollars) if original.yes_price_dollars is not None else None,
                            str(original.no_price_dollars) if original.no_price_dollars is not None else None,
                            str(original.fee_cost) if original.fee_cost is not None else None,
                            str(original.proceeds_dollars) if original.proceeds_dollars is not None else None,
                            original.canonical_position_side, original.canonical_position_action,
                            original.canonical_leg_price_cents, original.canonical_yes_delta_cc,
                            original.canonicalization_state, CANONICALIZATION_VERSION,
                            LEDGER_SCHEMA_VERSION, original.fill_id,
                        ),
                    )
                except Exception as e:
                    logger.debug("[FILLS-LEDGER-BACKFILL] persist failed %s: %s", original.fill_id, e)
            # aiosqlite/sqlite3 does not commit the UPDATE transaction when the
            # load connection merely leaves its context manager.  Without this
            # commit the in-memory repair is rolled back on close and every
            # restart reloads the same stale canonical economics.
            try:
                await db.commit()
            except Exception as e:
                logger.warning("[FILLS-LEDGER-BACKFILL] commit failed; migration is not durable: %s", e)
                raise

        self._last_canonical_backfill_changed_markets = set(_changed_markets)
        return changed

    async def _delete_stale_live_router_rows(self, db) -> int:
        """Remove provisional live-router rows that have an authoritative counterpart.

        These duplicates were previously written to the DB before the router-side
        deduplication was strict; they are never promoted again once an
        authoritative row exists, but they can still be replayed and inflate
        session-realized PnL.  P4: the rows are QUARANTINED (moved to
        ``_superseded_mirror_fills`` for coverage/telemetry), never DB-deleted —
        the raw ledger is evidence and a conflict-mirror must stay inspectable.
        """
        deleted = 0
        for _fill in list(self._fills.values()):
            if not (_fill.fill_id and _fill.fill_id.startswith("live_router_") and _fill.order_id):
                continue
            _order_fills = self._fills_by_order.get(_fill.order_id, [])
            if any(fid and not fid.startswith("live_router_") for fid in _order_fills):
                _fill_id = _fill.fill_id
                self._fills.pop(_fill_id, None)
                self._superseded_mirror_fills[_fill_id] = _fill
                self._processed_fill_ids.discard(_fill_id)
                if _fill.order_id and _fill.order_id in self._fills_by_order:
                    if _fill_id in self._fills_by_order[_fill.order_id]:
                        self._fills_by_order[_fill.order_id].remove(_fill_id)
                if _fill.market_ticker and _fill.market_ticker in self._fills_by_market:
                    if _fill_id in self._fills_by_market[_fill.market_ticker]:
                        self._fills_by_market[_fill.market_ticker].remove(_fill_id)
                self._live_router_fill_ids.pop(_fill.order_id, None)
                deleted += 1
                logger.info("[FILLS-LEDGER-BACKFILL] quarantined stale live-router row %s (DB row retained)", _fill_id)
        return deleted

    def _mirror_entry_attempt_fill(self, fill: KalshiFill) -> None:
        """Best-effort mirror of a trusted entry fill onto ``order_attempts``.

        Entry attempts have no FSM equivalent of ``exit_order_attempts`` —
        without this mirror an order that filled asynchronously stays
        ACKNOWLEDGED forever and keeps capturing fingerprint dedup.  Exit
        fills are owned by the exit FSM and provisional ``live_router_*``
        rows are router estimates (their authoritative twin performs the
        mirror), so both are skipped here.  Never raises: fill processing
        must not depend on bookkeeping.
        """
        try:
            fid = str(fill.fill_id or "")
            if fid.startswith("live_router_") or fid.startswith("settlement:"):
                return
            if (fill.fill_source or "") == "settlement":
                return
            if fill.is_exit or fill.reduce_only or (fill.entry_or_exit or "").lower() == "exit":
                return

            from merid.event_venues.kalshi.order_attempt_store import OrderAttemptStore
            store = OrderAttemptStore()

            coid = fill.client_order_id or fill.client_tag
            attempt = None
            if coid:
                attempt = store.get_by_client_order_id(coid)
            if attempt is None and fill.intent_id:
                def _is_entry_attempt(r) -> bool:
                    try:
                        p = json.loads(r.payload_json or "{}")
                    except Exception:
                        p = {}
                    return not (isinstance(p, dict) and p.get("type") == "exit_order_attempt")
                candidates = [r for r in store.get_by_intent_id(fill.intent_id) if _is_entry_attempt(r)]
                if len(candidates) == 1:
                    attempt = candidates[0]
            if attempt is None:
                return

            # Exit-owned identity rows are mirrored by the exit FSM — skip.
            try:
                attempt_payload = json.loads(attempt.payload_json or "{}")
            except Exception:
                attempt_payload = {}
            if not isinstance(attempt_payload, dict):
                attempt_payload = {}
            if attempt_payload.get("type") == "exit_order_attempt" or attempt_payload.get("entry_or_exit") == "exit":
                return
            wire_coid = attempt.client_order_id or coid
            if wire_coid and store.get_exit_attempt_by_wire_client_order_id(wire_coid):
                return

            qty_cc = int(fill.quantity_cc or 0)
            if qty_cc <= 0 and fill.count_fp:
                qty_cc = int(fill.count_fp * Decimal("100"))
            if qty_cc <= 0:
                return
            store.apply_entry_fill(
                client_order_id=wire_coid,
                fill_id=fill.fill_id,
                quantity_cc=qty_cc,
                exchange_order_id=fill.order_id,
                actor="fills_ledger",
                evidence={
                    "ticker": fill.market_ticker,
                    "side": fill.canonical_position_side,
                    "action": fill.canonical_position_action,
                    "price_cents": fill.price_cents,
                    "source": "fills_ledger",
                },
            )
        except Exception as exc:
            logger.debug(
                "[FILLS-LEDGER] entry attempt fill mirror failed (non-fatal) fill_id=%s: %s",
                getattr(fill, "fill_id", None), exc,
            )

    def _promote_live_router_fill(self, fill: KalshiFill) -> Optional[str]:
        """If ``fill`` matches a provisional live-router fill, promote it.

        The authoritative HTTP/WS fill overlays the provisional record.  The
        provisional record keeps the user's canonical side/action (derived from the
        originating intent), but the authoritative prices, fee, execution audit
        fields, and the authoritative ``fill_id`` replace the provisional values.
        This prevents counterparty-form fills from flipping the position side and
        ensures the ledger's canonical economics match the actual exchange cash flow.

        Returns the promoted (authoritative) ``fill_id`` if a promotion happened,
        otherwise ``None``.
        """
        if not fill.order_id:
            return None
        existing_id = self._live_router_fill_ids.get(fill.order_id)
        if not existing_id or existing_id not in self._fills:
            return None
        existing = self._fills[existing_id]

        # Idempotent re-delivery: a fill id that was already promoted or merged
        # as a sibling is consumed; a transport-level re-delivery must not
        # re-apply or re-merge it.
        if fill.fill_id and fill.fill_id in self._processed_fill_ids:
            return existing_id

        if not str(existing.fill_id or "").startswith("live_router_"):
            # The order's provisional row was already promoted.  Any further
            # authoritative fill for the same order is a sibling partial of the
            # same economic execution — the provisional's signed delta already
            # mutated positions once, so the sibling is ledger-only (audit +
            # replay-derived projection) and must not reach the position cache.
            return self._record_provisional_sibling(existing, fill)

        if not self._is_same_economic_fill(existing, fill):
            # Relaxed identity match for counterparty-form and PARTIAL
            # authoritative fills: same order, same market, same signed
            # exposure direction, and the partial must not exceed the
            # provisional total.  The exchange reports one order's execution as
            # multiple trade records (e.g. 90cc + 10cc against a 100cc
            # provisional), so exact-quantity equality cannot be required —
            # the 2026-09-24 phantom positions came from rejecting these.
            same_market = existing.market_ticker == fill.market_ticker
            prov_delta = self._fill_signed_yes_delta_cc(existing) or 0
            fill_delta = self._fill_signed_yes_delta_cc(fill) or 0
            same_direction = (
                prov_delta != 0
                and fill_delta != 0
                and (prov_delta > 0) == (fill_delta > 0)
            )
            bounded_partial = same_direction and abs(fill_delta) <= abs(prov_delta)
            if not (same_market and bounded_partial):
                logger.warning(
                    "[FILLS-LEDGER-LIVE-PROMOTE] order_id=%s economic mismatch between provisional %s "
                    "(delta=%s qty_cc=%s market=%s) and authoritative %s (delta=%s qty_cc=%s market=%s); not promoting",
                    fill.order_id, existing_id, prov_delta, existing.quantity_cc, existing.market_ticker,
                    fill.fill_id, fill_delta, fill.quantity_cc, fill.market_ticker,
                )
                return None
            logger.info(
                "[FILLS-LEDGER-LIVE-PROMOTE] order_id=%s promoting partial/counterparty-form fill "
                "(provisional %s delta=%s qty_cc=%s -> authoritative %s delta=%s qty_cc=%s)",
                fill.order_id, existing_id, prov_delta, existing.quantity_cc,
                fill.fill_id, fill_delta, fill.quantity_cc,
            )

        # The provisional row recorded the order's expected total; this
        # authoritative fill carries what the exchange actually executed for
        # THIS trade.  Overlay quantity BEFORE the canonical delta/proceeds
        # recomputes below so partial fills cannot leave stale totals behind.
        _prov_qty_cc = existing.quantity_cc
        if fill.quantity_cc is not None:
            existing.quantity_cc = fill.quantity_cc
        if fill.count_fp is not None:
            existing.count_fp = fill.count_fp

        new_id = fill.fill_id

        # Audit / identity fields from the exchange.
        existing.trade_id = fill.trade_id or fill.fill_id or existing.trade_id
        existing.order_id = fill.order_id or existing.order_id
        existing.client_order_id = getattr(fill, "client_order_id", None) or existing.client_order_id
        existing.client_tag = getattr(fill, "client_tag", None) or existing.client_tag
        existing.liquidity_role = fill.liquidity_role or existing.liquidity_role
        existing.ingestion_source = fill.ingestion_source or existing.ingestion_source
        existing.ingested_at = fill.ingested_at or existing.ingested_at
        existing.confirmed_by_rest = True
        if fill.raw_payload:
            existing.raw_payload = fill.raw_payload

        # Track aggregate authoritative coverage vs the provisional total on
        # the canonical row so under-filled orders stay visible to
        # reconciliation (provisional qty may exceed what actually filled).
        try:
            _payload = existing.raw_payload
            if isinstance(_payload, str):
                import json as _json
                _payload = _json.loads(_payload)
            if not isinstance(_payload, dict):
                _payload = {}
            _payload["provisional_quantity_cc"] = _prov_qty_cc
            _payload["authoritative_coverage_cc"] = int(existing.quantity_cc or 0)
            existing.raw_payload = _payload
        except Exception:
            pass

        # Authoritative canonical side/action wins when the fill has a trusted
        # canonicalization.  The live-router provisional may have been written in
        # counterparty wire form (e.g. SELL_NO) while the exchange reports the
        # equivalent held-side form (BUY_YES).  The user's *held outcome side* is the
        # source of truth for cost basis and realized PnL; overwriting the
        # provisional side/action with the authoritative trusted values prevents
        # counterparty-form fills from flipping position cost basis.  We only fall
        # back to the provisional side/action when the authoritative fill is itself
        # not yet trusted.
        if fill.canonicalization_state in TRUSTED_CANONICALIZATION_STATES:
            if fill.canonical_position_side in ("yes", "no"):
                existing.canonical_position_side = fill.canonical_position_side
            if fill.canonical_position_action in ("buy", "sell"):
                existing.canonical_position_action = fill.canonical_position_action
        else:
            # Backfill only if the provisional record is incomplete.
            if existing.canonical_position_side not in ("yes", "no"):
                existing.canonical_position_side = fill.canonical_position_side or fill.side
            if existing.canonical_position_action not in ("buy", "sell"):
                existing.canonical_position_action = fill.canonical_position_action or fill.action

        # Execution-side audit fields from the raw exchange report.
        if fill.execution_outcome_side:
            existing.execution_outcome_side = fill.execution_outcome_side
        if fill.execution_action:
            existing.execution_action = fill.execution_action
        if fill.execution_price_cents is not None:
            existing.execution_price_cents = fill.execution_price_cents

        # Authoritative price legs always overlay the provisional record.  The
        # exchange's yes/no market prices are the source of truth; the ledger then
        # derives the user's own outcome-side price from the preserved canonical side.
        existing.yes_price_dollars = fill.yes_price_dollars
        existing.no_price_dollars = fill.no_price_dollars

        # Authoritative fee overwrites the provisional estimate.
        if fill.fee_cost is not None:
            existing.fee_cost = fill.fee_cost
        elif fill.fee_cents is not None:
            existing.fee_cost = Decimal(str(fill.fee_cents)) / Decimal("100")

        # Recompute the canonical leg price in the user's outcome space using the
        # authoritative legs and the preserved canonical side.
        can_side = existing.canonical_position_side
        yes_cents = _safe_price_to_cents(existing.yes_price_dollars)
        no_cents = _safe_price_to_cents(existing.no_price_dollars)

        if can_side == "yes" and yes_cents is not None:
            existing.canonical_leg_price_cents = yes_cents
        elif can_side == "no" and no_cents is not None:
            existing.canonical_leg_price_cents = no_cents
        elif fill.canonical_leg_price_cents is not None:
            # Fallback to the authoritative leg price only if it is expressed on the
            # same side as the user's canonical form; otherwise complement it.
            auth_canon = fill.canonical_leg_price_cents
            auth_side = fill.canonical_position_side or fill.side
            if auth_side == can_side:
                existing.canonical_leg_price_cents = auth_canon
            else:
                from merid.event_venues.kalshi.binary_price_space import yes_to_no_price
                existing.canonical_leg_price_cents = yes_to_no_price(auth_canon)

        # Recompute the canonical YES delta from the preserved side/action.
        if can_side in ("yes", "no") and existing.canonical_position_action in ("buy", "sell"):
            try:
                existing.canonical_yes_delta_cc = yes_delta(
                    existing.canonical_position_action, can_side, existing.quantity_cc
                )
            except Exception:
                pass

        # Recompute proceeds_dollars from the authoritative legs: the signed
        # cash the exchange booked for this fill, net of fee.  Buy-form fills
        # always pay the execution leg price; sell-form fills only credit it
        # when the account actually holds that side — otherwise the fill
        # acquired the complement via pair-mint and paid the opposite leg.
        try:
            exec_side = (existing.execution_outcome_side or can_side or "").lower()
            exec_price = (
                existing.yes_price_dollars if exec_side == "yes" else existing.no_price_dollars
            )
            opposite_price = (
                existing.no_price_dollars if exec_side == "yes" else existing.yes_price_dollars
            )
            if exec_price is None and existing.canonical_leg_price_cents is not None:
                exec_price = Decimal(str(existing.canonical_leg_price_cents)) / Decimal("100")
            if exec_price is not None and existing.count_fp is not None:
                fee = existing.fee_cost or Decimal("0")
                exec_action = (existing.execution_action or existing.canonical_position_action or "").lower()
                existing.proceeds_dollars = self._compute_signed_fill_proceeds(
                    existing.market_ticker,
                    execution_action=exec_action,
                    proceeds_side=exec_side,
                    proceeds_price=exec_price,
                    opposite_price=opposite_price,
                    count_fp=existing.count_fp,
                    quantity_cc=existing.quantity_cc,
                    before_time=existing.created_time,
                    exclude_fill_id=existing.fill_id,
                    exclude_order_id=existing.order_id,
                    fee=fee,
                )
        except Exception as e:
            logger.warning(
                "[FILLS-LEDGER-LIVE-PROMOTE] could not recompute proceeds for %s: %s",
                existing.fill_id, e,
            )

        if fill.canonicalization_state in TRUSTED_CANONICALIZATION_STATES:
            existing.canonicalization_state = fill.canonicalization_state
        elif existing.canonicalization_state not in TRUSTED_CANONICALIZATION_STATES:
            existing.canonicalization_state = "TRUSTED_LIVE_V1"

        # Merge missing provenance.
        if fill.intent_id and not existing.intent_id:
            existing.intent_id = fill.intent_id
        if fill.agent_id and not existing.agent_id:
            existing.agent_id = fill.agent_id
        if fill.is_exit is not None and existing.is_exit is None:
            existing.is_exit = fill.is_exit
        if fill.entry_or_exit and not existing.entry_or_exit:
            existing.entry_or_exit = fill.entry_or_exit
        if fill.reduce_only is not None and existing.reduce_only is None:
            existing.reduce_only = fill.reduce_only

        # Rewrite the ledger's primary id to the authoritative fill id and
        # re-index all secondary maps.
        old_id = existing.fill_id
        if old_id != new_id:
            existing.fill_id = new_id
            self._reindex_fill_id(old_id, new_id, existing)
            self._live_router_fill_ids[fill.order_id] = new_id
            # The provisional row may already have been flushed under its old
            # id; track it so the persistence flush can log retention.  Under
            # canonical-fill-view/1.0 the retained row replays as a superseded
            # mirror (excluded from economics) — evidence, not a duplicate.
            if old_id.startswith("live_router_"):
                self._stale_live_router_db_ids.add(old_id)

        # Both ids have been applied; idempotency must hold for either one.
        self._processed_fill_ids.add(old_id)
        self._processed_fill_ids.add(new_id)

        # Rewrite the position-cache entry_fill_id to the authoritative id so
        # exit parentage and all downstream idempotency gates use one key.
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            cache = get_position_cache()
            if cache:
                cache.promote_entry_fill_id(
                    market_id=fill.market_ticker,
                    old_fill_id=old_id,
                    new_fill_id=new_id,
                    client_order_id=existing.client_order_id,
                    order_id=existing.order_id,
                    intent_id=existing.intent_id,
                )
        except Exception as cache_err:
            logger.warning(
                "[FILLS-LEDGER-LIVE-PROMOTE] position-cache promotion failed (non-fatal): %s",
                cache_err,
            )

        # Rebuild the ledger's derived position for this market now that the
        # authoritative economics (and possibly a partial quantity) have
        # replaced the provisional values.  The WS on_fill path already does
        # this after promotion; the HTTP ingest path `continue`s before
        # on_fill runs, so it must happen here for parity.
        try:
            if fill.market_ticker:
                self._replay_market_position(fill.market_ticker)
                self._session_realized_pnl = self._recompute_session_realized_pnl()
                self._session_unrealized_pnl = self._recompute_unrealized_pnl()
        except Exception as _promote_replay_err:
            logger.debug(
                "[FILLS-LEDGER] post-promotion replay rebuild failed (non-critical): %s",
                _promote_replay_err,
            )

        logger.info(
            "[FILLS-LEDGER-LIVE-PROMOTE] order_id=%s promoted provisional %s to authoritative fill=%s trade=%s side=%s action=%s leg=%s proceeds=%s",
            fill.order_id, old_id, new_id, existing.trade_id,
            existing.canonical_position_side, existing.canonical_position_action,
            existing.canonical_leg_price_cents, existing.proceeds_dollars,
        )

        # Mutate the caller's fill object so downstream consumers see the
        # authoritative fill id and treat it as the already-applied idempotency key.
        fill.fill_id = new_id
        fill.trade_id = existing.trade_id
        fill.order_id = existing.order_id
        fill.client_order_id = existing.client_order_id
        fill.client_tag = getattr(existing, "client_tag", None)
        fill.liquidity_role = existing.liquidity_role
        fill.canonicalization_state = existing.canonicalization_state
        fill.confirmed_by_rest = True
        return new_id

    def _suppress_fill_from_position_cache(self, fill: KalshiFill) -> None:
        """Mark a fill id as already applied in the position cache.

        Used for ledger-only rows (promotion siblings, suppressed
        provisionals) whose signed delta must never reach the position cache —
        the order's provisional delta already mutated exposure once.
        """
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            from merid.replay import replay_time

            cache = get_position_cache()
            if cache and fill.fill_id and fill.fill_id not in getattr(cache, "_applied_fill_ids", {}):
                cache._applied_fill_ids[fill.fill_id] = replay_time()
                cache._save_applied_fill_ids()
        except Exception:
            pass

    def _record_provisional_sibling(self, existing: KalshiFill, fill: KalshiFill) -> Optional[str]:
        """Record an authoritative partial fill whose order already has a
        promoted provisional row.

        One Kalshi order can execute as multiple trade records (e.g. 90cc +
        10cc against a 100cc provisional).  The provisional's signed delta
        already mutated the position cache once, so every additional
        authoritative partial for the same order is ledger-only: it stays in
        ``self._fills`` for audit and for ``_replay_market_position`` (which
        derives exposure from the full fill set), but it is marked
        ``_consumed_by_provisional`` so no downstream path re-applies it —
        that double-application created the phantom positions seen on
        2026-09-24.

        Returns the canonical (promoted) row's fill_id so callers treat the
        fill as consumed.
        """
        same_market = existing.market_ticker == fill.market_ticker
        existing_delta = self._fill_signed_yes_delta_cc(existing) or 0
        fill_delta = self._fill_signed_yes_delta_cc(fill) or 0
        same_direction = (
            existing_delta != 0
            and fill_delta != 0
            and (existing_delta > 0) == (fill_delta > 0)
        )
        if not (same_market and same_direction):
            # A single Kalshi order cannot fill in both directions; a
            # conflicting sibling means corrupted canonicalization upstream.
            # Quarantine it (unmatched -> never position-effective) so the row
            # survives for audit but cannot mutate positions or the replay
            # projection, and leave the discrepancy to reconciliation.
            logger.critical(
                "[FILLS-LEDGER-LIVE-PROMOTE] order_id=%s sibling fill %s has conflicting "
                "direction/market (row delta=%s market=%s vs fill delta=%s market=%s) - "
                "quarantined, not applied",
                fill.order_id, fill.fill_id, existing_delta, existing.market_ticker,
                fill_delta, fill.market_ticker,
            )
            fill.unmatched = True
            fill.unmatched_reason = "provisional_sibling_direction_conflict"
            if fill.fill_id and fill.fill_id not in self._fills:
                self._fills[fill.fill_id] = fill
                self._index_fill(fill)
            if fill.fill_id:
                self._processed_fill_ids.add(fill.fill_id)
            setattr(fill, "_consumed_by_provisional", True)
            self._suppress_fill_from_position_cache(fill)
            return existing.fill_id

        # Keep the exchange fact as its own durable row (per-trade audit +
        # restart-safe fill_id dedupe), then consume it for position purposes.
        if fill.fill_id and fill.fill_id not in self._fills:
            self._fills[fill.fill_id] = fill
            self._index_fill(fill)
        if fill.fill_id:
            self._processed_fill_ids.add(fill.fill_id)
        setattr(fill, "_consumed_by_provisional", True)
        self._suppress_fill_from_position_cache(fill)

        # The sibling is position-effective in the ledger's derived projection
        # (each authoritative partial contributes its real signed delta), so
        # rebuild it now — the HTTP ingest path `continue`s before on_fill
        # would otherwise run the replay.
        try:
            if fill.market_ticker:
                self._replay_market_position(fill.market_ticker)
                self._session_realized_pnl = self._recompute_session_realized_pnl()
                self._session_unrealized_pnl = self._recompute_unrealized_pnl()
        except Exception as _sibling_replay_err:
            logger.debug(
                "[FILLS-LEDGER] sibling replay rebuild failed (non-critical): %s",
                _sibling_replay_err,
            )

        # Track aggregate authoritative coverage vs the provisional total on
        # the canonical row so under-filled orders stay visible.
        try:
            _payload = existing.raw_payload
            if isinstance(_payload, str):
                import json as _json
                _payload = _json.loads(_payload)
            if not isinstance(_payload, dict):
                _payload = {}
            _coverage = int(_payload.get("authoritative_coverage_cc") or 0) + int(fill.quantity_cc or 0)
            _payload["authoritative_coverage_cc"] = _coverage
            _siblings = _payload.setdefault("sibling_fill_ids", [])
            if fill.fill_id and fill.fill_id not in _siblings:
                _siblings.append(fill.fill_id)
            existing.raw_payload = _payload
            _prov_qty = int(_payload.get("provisional_quantity_cc") or 0)
            if _prov_qty and _coverage != _prov_qty:
                logger.info(
                    "[FILLS-LEDGER-LIVE-PROMOTE] order_id=%s authoritative coverage %dcc vs provisional %dcc",
                    fill.order_id, _coverage, _prov_qty,
                )
        except Exception:
            pass

        logger.info(
            "[FILLS-LEDGER-LIVE-PROMOTE] order_id=%s recorded sibling authoritative fill %s "
            "(ledger-only; provisional exposure already applied)",
            fill.order_id, fill.fill_id,
        )
        return existing.fill_id

    def _emit_fill_fee_audit(self, fill: KalshiFill) -> None:
        """Emit a durable, structured per-fill fee audit record.

        This is the authoritative fill-fee telemetry record used to reconcile
        expected vs. realized economics.  It carries the same canonical fee
        computation that drives take-profit decisions (Fix 4) so the two paths
        can be compared end-to-end.
        """
        try:
            gross_cents = fill.price_cents
            fee_cents = fill.fee_cost_cents
            fee_cents_exact = float(fill.fee_cost_cents_exact)
            fee_per = float(fill.fee_per_contract_cents) if fill.count_fp > 0 else 0.0
            net_cents = float(fill.net_price_cents)

            audit = {
                "fill_id": fill.fill_id,
                "trade_id": fill.trade_id,
                "order_id": fill.order_id,
                "client_order_id": fill.client_order_id,
                "client_tag": fill.client_tag,
                "intent_id": fill.intent_id,
                "decision_trace_id": fill.decision_trace_id,
                "market_ticker": fill.market_ticker,
                "asset": fill.asset,
                "canonical_position_side": fill.canonical_position_side,
                "canonical_position_action": fill.canonical_position_action,
                "position_effect": fill.position_effect,
                "is_exit": fill.is_exit,
                "is_live": fill.is_live,
                "fill_source": fill.fill_source,
                "liquidity_role": fill.liquidity_role,
                "count_fp": str(fill.count_fp),
                "quantity_cc": fill.quantity_cc,
                "gross_price_cents": gross_cents,
                "fee_cost_cents": fee_cents,
                "fee_cost_cents_exact": round(fee_cents_exact, 6),
                "fee_per_contract_cents": round(fee_per, 4),
                "net_price_cents": round(net_cents, 4),
                "proceeds_dollars": float(fill.proceeds_dollars) if fill.proceeds_dollars is not None else None,
                "yes_price_dollars": float(fill.yes_price_dollars) if fill.yes_price_dollars is not None else None,
                "no_price_dollars": float(fill.no_price_dollars) if fill.no_price_dollars is not None else None,
                "canonicalization_state": fill.canonicalization_state,
                "canonicalization_version": fill.canonicalization_version,
                "created_time": fill.created_time.isoformat() if fill.created_time else None,
            }

            logger.info(
                "[FILL-FEE-AUDIT] fill_id=%s ticker=%s gross=%dc fee=%.4fc net=%.4fc role=%s source=%s",
                fill.fill_id,
                fill.market_ticker,
                gross_cents,
                fee_cents_exact,
                net_cents,
                fill.liquidity_role or "none",
                fill.fill_source or "unknown",
                extra={"fill_fee_audit": audit},
            )
        except Exception as exc:
            logger.warning("[FILLS-LEDGER] Failed to emit fill fee audit: %s", exc)

    def _suppress_duplicate_live_router(self, fill: KalshiFill) -> bool:
        """If an authoritative exchange fill already exists for this order,
        suppress the provisional live-router fill and alias its id to the
        authoritative record.  This closes the race where the HTTP/WS fill
        stream delivers the authoritative fill before the router's own
        live-router callback, which previously created duplicate ledger rows.
        """
        if not (fill.fill_id and fill.fill_id.startswith("live_router_") and fill.order_id):
            return False

        order_fills = self._fills_by_order.get(fill.order_id, [])
        auth_ids = [fid for fid in order_fills if fid and not fid.startswith("live_router_")]
        if not auth_ids:
            return False

        auth_id = auth_ids[0]
        auth = self._fills.get(auth_id)
        if not auth:
            return False

        # Enrich the authoritative record with intent provenance carried only on
        # the provisional live-router fill.
        if fill.client_order_id and not auth.client_order_id:
            auth.client_order_id = fill.client_order_id
        if fill.client_tag and not auth.client_tag:
            auth.client_tag = fill.client_tag
        if fill.intent_id and not auth.intent_id:
            auth.intent_id = fill.intent_id
        if fill.agent_id and not auth.agent_id:
            auth.agent_id = fill.agent_id
        if fill.is_exit is not None and auth.is_exit is None:
            auth.is_exit = fill.is_exit
        if fill.entry_or_exit and not auth.entry_or_exit:
            auth.entry_or_exit = fill.entry_or_exit
        if fill.reduce_only and not auth.reduce_only:
            auth.reduce_only = fill.reduce_only

        # Alias the live-router id to the authoritative id for dedupe and promotion.
        self._live_router_fill_ids[fill.order_id] = auth_id
        self._processed_fill_ids.add(auth_id)
        self._processed_fill_ids.add(fill.fill_id)

        # Prevent the position cache from applying the live-router id later.
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            from merid.replay import replay_time

            cache = get_position_cache()
            if cache and fill.fill_id not in getattr(cache, "_applied_fill_ids", {}):
                cache._applied_fill_ids[fill.fill_id] = replay_time()
                cache._save_applied_fill_ids()
        except Exception:
            pass

        # P4: retain the suppressed mirror for coverage/telemetry so
        # get_market_accounting_coverage can report "verified_with_excluded_
        # mirrors" instead of silently complete.
        self._superseded_mirror_fills[fill.fill_id] = fill
        logger.info(
            "[FILLS-LEDGER-LIVE-ROUTER-DEDUP] order_id=%s suppressed provisional %s; authoritative %s already present",
            fill.order_id, fill.fill_id, auth_id,
        )
        return True

    def on_fill(self, fill: KalshiFill) -> None:
        """Handle fill event with position state machine.

        Args:
            fill: KalshiFill object
        """
        # 2026-09-15: If the exchange fill stream arrived before the router's
        # live-router callback, do not create a duplicate ledger/position entry.
        if self._suppress_duplicate_live_router(fill):
            return

        # 2026-08-27: on_fill may be called directly from the order_router for
        # live fills.  Ensure the fill is indexed in the durable ledger before any
        # state-machine mutation so downstream consumers can look it up by id.
        if fill.fill_id and fill.fill_id not in self._fills:
            self._fills[fill.fill_id] = fill
            self._index_fill(fill)

        # Emit the per-fill fee audit record regardless of downstream state
        # machine acceptance; quarantined fills are still part of the audit trail.
        self._emit_fill_fee_audit(fill)

        # 2026-08-13: Fills without an explicit trusted canonicalization state are
        # quarantined.  A `None` state means an unpatched producer, partial
        # deployment, or stale persisted data and must not mutate live positions.
        if fill.canonicalization_state not in TRUSTED_CANONICALIZATION_STATES:
            logger.warning(
                "[FILLS-LEDGER-QUARANTINE] fill_id=%s ticker=%s canonicalization_state=%s - "
                "skipping position/PnL/risk application; retain for audit and reconcile via REST.",
                fill.fill_id, fill.market_ticker, fill.canonicalization_state,
            )
            self._untrusted_legacy_tickers.add(fill.market_ticker)
            self._processed_fill_ids.add(fill.fill_id)
            return

        # CRITICAL FIX (2026-08-01): Validate fill data before recording
        # This prevents corrupted fill data from entering the ledger
        if fill.count_fp is None or fill.count_fp <= 0:
            logger.error("[FILLS-LEDGER] Rejecting invalid fill: count_fp=%s (must be > 0)", fill.count_fp)
            return

        if not fill.fill_id or not fill.fill_id.strip():
            logger.error("[FILLS-LEDGER] Rejecting invalid fill: fill_id=%s (must be non-empty)", fill.fill_id)
            return

        # 2026-08-12: Validate canonical position side/action.  Raw exchange
        # fields may reflect the taker/counterparty and are not authoritative.
        _can_side = fill.canonical_position_side or fill.side
        _can_action = fill.canonical_position_action or fill.action
        if _can_side not in ["yes", "no"]:
            logger.error("[FILLS-LEDGER] Rejecting invalid fill: side=%s (must be 'yes' or 'no')", _can_side)
            return

        if _can_action not in ["buy", "sell"]:
            logger.error("[FILLS-LEDGER] Rejecting invalid fill: action=%s (must be 'buy' or 'sell')", _can_action)
            return

        # CRITICAL FIX (2026-08-10): Unmatched/unknown fills are quarantined per AGENTS.md.
        # They are stored in the ledger but must not create positions, attach TP/SL,
        # consume or release risk, or update PnL.
        if getattr(fill, "unmatched", False):
            logger.warning(
                "[FILLS-LEDGER-QUARANTINE] fill_id=%s ticker=%s unmatched=True reason=%s - "
                "skipping position/PnL/risk application",
                fill.fill_id, fill.market_ticker,
                getattr(fill, "unmatched_reason", "unknown")
            )
            self._processed_fill_ids.add(fill.fill_id)
            return

        # 2026-11-07: Mirror trusted entry fills onto the order_attempts
        # identity row so asynchronously-filled entries reach a terminal
        # status instead of sitting ACKNOWLEDGED forever.  Sits before the
        # promotion early-return so promoted authoritative fills mirror too.
        self._mirror_entry_attempt_fill(fill)

        # 2026-08-27: Live-router provisional fills carry a synthetic id that must
        # be promoted (not duplicated) when the authoritative HTTP/WS fill arrives.
        # This keeps the one-fill-one-mutation invariant while still applying the
        # live fill immediately, before the exchange's fill stream catches up.
        if fill.fill_id and fill.fill_id.startswith("live_router_"):
            if fill.order_id:
                self._live_router_fill_ids[fill.order_id] = fill.fill_id
        else:
            promoted_id = self._promote_live_router_fill(fill)
            if promoted_id:
                # The authoritative fill has been merged into the existing live
                # record.  Do not re-apply the fill's delta — the provisional
                # already mutated exposure once.  Rebuild the market's position
                # from its fill set so the provisional's estimated legs/fee are
                # replaced by the authoritative economics.
                try:
                    self._replay_market_position(fill.market_ticker)
                    self._session_realized_pnl = self._recompute_session_realized_pnl()
                    self._session_unrealized_pnl = self._recompute_unrealized_pnl()
                except Exception as _promote_rebuild_err:
                    logger.debug(
                        "[FILLS-LEDGER] post-promotion position rebuild failed (non-critical): %s",
                        _promote_rebuild_err,
                    )
                return

        # Deduplicate fills
        if fill.fill_id in self._processed_fill_ids:
            return

        self._processed_fill_ids.add(fill.fill_id)

        # 2026-08-12: Use canonical position side/action for downstream tracking.
        _can_side = fill.canonical_position_side or fill.side
        _can_action = fill.canonical_position_action or fill.action

        # CRITICAL FIX: Notify agent_performance_tracker of fill for wins/losses tracking
        if fill.agent_id and _can_action in ("buy", "sell"):
            try:
                from merid.prediction.agent_performance_tracker import get_agent_performance_tracker
                tracker = get_agent_performance_tracker()

                # Look up the original OrderIntent for model provenance.
                # Fall back to fill fields if the intent is not yet indexed.
                _intent = self._intents.get(fill.client_order_id) if fill.client_order_id else None

                p_selected = None
                confidence = 0.5
                velocity = None
                if _intent is not None:
                    p_selected = getattr(_intent, "p_selected", None)
                    confidence = getattr(_intent, "confidence", 0.5) or 0.5
                    velocity = getattr(_intent, "velocity", None)

                # CRITICAL FIX (2026-08-30): predicted edge is p_selected - entry price,
                # not the naive (1 - price) / price heuristic.  This is the same edge
                # used by the trade decision and must be the edge we use for calibration.
                predicted_edge = 0.0
                if p_selected is not None:
                    predicted_edge = p_selected - float(fill.price_cents) / 100.0
                else:
                    # Fallback only when intent provenance is missing.
                    if _can_side == "yes":
                        predicted_edge = (1.0 - float(fill.price_cents) / 100.0)
                    elif _can_side == "no":
                        predicted_edge = float(fill.price_cents) / 100.0

                # Extract velocity from fill if available (from raw_payload or decision_trace)
                if velocity is None:
                    try:
                        if fill.raw_payload:
                            import json
                            payload = json.loads(fill.raw_payload) if isinstance(fill.raw_payload, str) else fill.raw_payload
                            velocity = payload.get('velocity')
                    except Exception:
                        pass

                tracker.record_fill(
                    agent_id=fill.agent_id,
                    market_id=fill.market_ticker,
                    side=_can_side,
                    price_cents=fill.price_cents,
                    contracts=fill.count_fp,
                    predicted_edge=predicted_edge,
                    confidence=confidence,
                    velocity=velocity,
                    p_selected=p_selected,
                )
                logger.debug(
                    "Recorded fill in agent_performance_tracker: agent=%s market=%s side=%s price=%dc contracts=%.2f",
                    fill.agent_id, fill.market_ticker, _can_side, fill.price_cents, fill.count_fp
                )
            except Exception as e:
                logger.debug("Failed to record fill in agent_performance_tracker: %s", e)

        # 2026-08-01: Record FLB metrics for performance tracking
        try:
            from merid.metrics.flb_metrics import record_flb_trade
            # Determine if this is a winning trade (for entry fills only)
            # For now, we'll record all fills and track performance later
            # TODO: Add proper win/loss determination when position closes
            won = None  # Will be determined on position close
            edge_pct = predicted_edge if 'predicted_edge' in locals() else 0.0
            position_multiplier = 1.0  # Default, will be enhanced with actual multiplier from intent
            record_flb_trade(
                side=_can_side,
                price_cents=fill.price_cents,
                edge_pct=edge_pct,
                position_multiplier=position_multiplier,
                pnl_cents=0,  # PnL determined on position close
                won=False  # Placeholder, will be updated on close
            )
            logger.debug(
                "[FLB-METRICS] Recorded fill for FLB tracking: side=%s price=%dc",
                _can_side, fill.price_cents
            )
        except Exception as flb_err:
            logger.debug("[FLB-METRICS] Failed to record FLB metrics: %s", flb_err)

        # CRITICAL FIX: Notify position cache of fill to keep cache in sync with fills ledger
        # This ensures that when fills are ingested via HTTP (through fills ledger),
        # the position cache is also updated. Previously, the position cache only updated
        # when fills arrived via WebSocket directly, causing cache/ledger desync.
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            cache = get_position_cache()
            # Call position cache's on_fill method to update cache state
            # Note: This is a synchronous call, but position_cache.on_fill is async
            # We need to handle this properly - for now, we'll skip this in on_fill
            # and instead add async notification in ingest_http_fills
            logger.debug(
                "[FILLS-LEDGER] Fill ingested, position cache sync deferred to async path: fill_id=%s market=%s",
                fill.fill_id, fill.market_ticker
            )
        except Exception as cache_err:
            logger.debug("[FILLS-LEDGER] Could not notify position cache of fill: %s", cache_err)

        # Position bookkeeping is derived state: the market's signed-YES
        # exposure is rebuilt by replaying its trusted fills in fill order.
        # Kalshi reports the same economic position under different canonical
        # forms (a BUY_NO entry arrives as yes/sell; its SELL_NO exit arrives
        # as yes/buy), so keying a position by the fill's canonical side
        # splits one position across keys, drops entry fills as "naked sells",
        # and lets complement-form exits mint phantom opposite-side
        # positions — the accounting inversion found on 2026-09-21.
        position_before = self._open_positions.get(fill.market_ticker)
        old_contracts = (
            Decimal(str(position_before["total_contracts"])) if position_before else Decimal("0")
        )
        old_signed_cc = (
            int(position_before.get("signed_yes_cc") or 0) if position_before else 0
        )
        if position_before is None and _can_action == "sell":
            # A sell-form fill on a flat book is a complement-form ACQUISITION
            # (e.g. BUY_NO reported as yes/sell): legitimate, but worth an
            # audit line since sell-form entries are not the common case.
            logger.info(
                "[FILLS-LEDGER] Sell-form fill opens a fresh signed position: market=%s "
                "side=%s count=%s price=%dc fill_id=%s",
                fill.market_ticker, _can_side, fill.count_fp, fill.price_cents, fill.fill_id,
            )
        position = self._replay_market_position(fill.market_ticker)
        new_contracts = (
            Decimal(str(position["total_contracts"])) if position else Decimal("0")
        )

        # Any net reduction is an economic exit for the exited portion: feed
        # the settlement-aligned counterfactual and the exit-attempt resolver
        # with the HELD side's economics (entry basis, held-side exit price),
        # never the wire-form leg.
        if position_before is not None and new_contracts < old_contracts:
            exited_contracts = old_contracts - new_contracts
            held_side_before = str(position_before.get("side") or "")
            held_exit_price_cents = _fill_position_side_price_cents(fill, held_side_before)
            if held_exit_price_cents is None:
                held_exit_price_cents = float(fill.price_cents or 0)

            # Realize PnL incrementally only for a true partial exit; a full
            # close is accounted by the lifecycle replay in the close branch.
            if new_contracts > 0:
                partial_pnl = self._compute_partial_exit_pnl(
                    position_before, fill, exited_contracts, old_signed_cc
                )
                if partial_pnl != 0:
                    self._session_realized_pnl += partial_pnl
                    self._update_cumulative_realized_pnl(partial_pnl)
                    # Mark the credit on the rebuilt position so the eventual
                    # close does not count these fills a second time.
                    position["realized_credited"] = position.get(
                        "realized_credited", Decimal("0")
                    ) + partial_pnl
                    logger.debug(
                        "Partial exit realized: %s exited=%s pnl=%s session_realized=%s cumulative_realized=%s",
                        fill.market_ticker, exited_contracts, partial_pnl,
                        self._session_realized_pnl, self._cumulative_realized_pnl
                    )

            # Settlement-aligned exit audit (2026-09): record the exit fill
            # against the canonical market key so settlement can compute the
            # hold-vs-sell counterfactual, and resolve the durable exit
            # attempt (fills may arrive before the route ack).
            try:
                from merid.event_venues.kalshi.settlement_aligned_exit import (
                    canonical_market_key,
                    get_exit_attempt_resolver,
                    get_exit_eval_registry,
                    get_exit_evaluator,
                )

                _cf_key = canonical_market_key(fill.market_ticker)
                get_exit_eval_registry().record_exit_fill(
                    market_key=_cf_key,
                    held_side=held_side_before,
                    quantity=exited_contracts,
                    price_cents=held_exit_price_cents,
                    fee_cents=float(fee_dollars_to_cents_exact(fill.fee_cost)),
                    fill_id=fill.fill_id,
                    client_order_id=getattr(fill, "client_order_id", None),
                    order_id=getattr(fill, "order_id", None),
                    entry_price_cents=position_before.get("avg_price_cents"),
                    entry_fees_cents=position_before.get(
                        "total_entry_fees_cents", position_before.get("fees_cents")
                    ),
                    total_entry_qty=old_contracts,
                )
                get_exit_attempt_resolver().note_fill(
                    market_key=_cf_key,
                    fill_id=fill.fill_id,
                    client_order_id=getattr(fill, "client_order_id", None),
                    order_id=getattr(fill, "order_id", None),
                    quantity=exited_contracts,
                    quantity_cc=getattr(fill, "quantity_cc", None),
                    price_cents=held_exit_price_cents,
                )
                # A reduction resets the EV persistence counter: any future
                # discretionary sell must re-prove persistence on the
                # residual position rather than inheriting a stale streak.
                get_exit_evaluator().reset_persistence(_cf_key)
            except Exception as _cf_exc:
                logger.debug(
                    "[FILLS-LEDGER] exit counterfactual hook failed (non-critical): %s",
                    _cf_exc,
                )

        # Check if position is now closed: a prior position whose signed
        # exposure returned to zero after this fill.
        if position_before is not None and new_contracts == 0:
            # The closing segment is replayed from the market's fill log so it
            # includes THIS fill — position_before["fills"] only covers fills
            # through the previous state and would drop the closing fill's
            # cash and pair lock.  Partial exits inside the segment were
            # already credited when they occurred; subtract that credit so
            # each dollar of the segment is realized exactly once.
            segment_pnl = self._closing_segment_pnl(fill.market_ticker)
            already_credited = Decimal(str(position_before.get("realized_credited") or 0))
            trade_pnl = segment_pnl - already_credited
            self._session_realized_pnl += trade_pnl
            self._update_cumulative_realized_pnl(trade_pnl)

            # Determine exit reason based on fill context
            exit_reason = "EXIT" if getattr(fill, "is_exit", None) else "SETTLEMENT"
            if not getattr(fill, "is_exit", None) and _can_action == "sell":
                # Sells that close the position are manual/TP/SL exits from our side
                exit_reason = "MANUAL"

            # Calculate realized R
            realized_r = 0.0
            avg_price = position_before.get("avg_price_cents", 0)
            if avg_price and avg_price > 0:
                # Risk is the premium paid (held-side price) for both YES and NO.
                # Using 100 - avg_price for NO would incorrectly flip the NO price
                # into YES-space and understate the actual capital at risk.
                risk_cents = avg_price
                total_contracts = position_before.get("total_contracts", 1)
                if risk_cents > 0 and total_contracts > 0:
                    realized_r = float(trade_pnl) / (float(risk_cents) * float(total_contracts))

            logger.info(
                "[EXIT] market=%s side=%s reason=%s realized_R=%.2f asset=N/A confidence=N/A time_in_trade=N/A pnl_cents=%d",
                fill.market_ticker, position_before.get("side", "unknown"), exit_reason, realized_r, int(trade_pnl * 100)
            )

            logger.info(
                "Position closed: %s pnl=%s session_realized=%s cumulative_realized=%s",
                fill.market_ticker, trade_pnl, self._session_realized_pnl, self._cumulative_realized_pnl
            )

            # CRITICAL FIX (2026-07-21): Clear entry window when position is closed
            # This allows re-entry in the same 15m window after position exit
            try:
                # Extract asset from market ticker (BTC, ETH, SOL, XRP, DOGE)
                asset = None
                ticker_upper = fill.market_ticker.upper()
                if "BTC" in ticker_upper:
                    asset = "BTC"
                elif "ETH" in ticker_upper:
                    asset = "ETH"
                elif "SOL" in ticker_upper:
                    asset = "SOL"
                elif "XRP" in ticker_upper:
                    asset = "XRP"
                elif "DOGE" in ticker_upper:
                    asset = "DOGE"

                if asset:
                    # Import and clear the entry window from order_router
                    from merid.event_venues.kalshi.order_router import _asset_entry_windows, _asset_entry_windows_lock
                    import time
                    current_window = int(time.time() // 900) * 900
                    with _asset_entry_windows_lock:
                        if _asset_entry_windows.get(asset) == current_window:
                            del _asset_entry_windows[asset]
                            logger.info(
                                f"[FILLS-LEDGER] Per-asset entry window cleared on position close: {asset} window={current_window}"
                            )
            except Exception as window_clear_err:
                logger.warning("[FILLS-LEDGER] Failed to clear entry window on position close: %s", window_clear_err)

            # CRITICAL FIX: Remove position from PositionMonitor when closed
            # This ensures the monitor doesn't track closed positions
            try:
                from merid.position_management.position_monitor import get_position_monitor
                monitor = get_position_monitor()
                monitor.remove_position(fill.market_ticker)
                logger.info(
                    "[FILLS-LEDGER-POSITION-MONITOR] Removed position from monitor: market=%s",
                    fill.market_ticker
                )
            except Exception as monitor_err:
                logger.warning("[FILLS-LEDGER] Failed to remove position from monitor: %s", monitor_err)

            # CRITICAL FIX: Notify agent_performance_tracker of position close
            if fill.agent_id:
                try:
                    from merid.prediction.agent_performance_tracker import get_agent_performance_tracker
                    tracker = get_agent_performance_tracker()
                    tracker.record_close(
                        agent_id=fill.agent_id,
                        market_id=fill.market_ticker,
                        exit_price_cents=fill.price_cents,
                        profit_usd=trade_pnl
                    )
                    logger.debug(
                        "Recorded close in agent_performance_tracker: agent=%s market=%s pnl=%s",
                        fill.agent_id, fill.market_ticker, trade_pnl
                    )
                except Exception as e:
                    logger.debug("Failed to record close in agent_performance_tracker: %s", e)

        # Recompute unrealized PnL
        self._session_unrealized_pnl = self._recompute_unrealized_pnl()

        # Persist state
        self._persist_session_metadata(self._get_current_session_date())

    def _compute_partial_exit_pnl(
        self,
        position_before: Dict[str, Any],
        fill: KalshiFill,
        exited_contracts: Decimal,
        prior_signed_cc: int,
    ) -> Decimal:
        """Compute realized PnL for the exited portion of a partial close.

        ``proceeds_dollars`` is the signed cash the exchange booked for this
        fill (fee-inclusive).  A complement-acquire exit (SELL_NO booked as a
        YES buy) nets against the held leg at fill time — the pair redemption
        is already inside ``proceeds_dollars`` via the credited opposite leg,
        so no separate pair term is added.  The released cost basis is the
        position's running held-side average for the exited contracts.

        Args:
            position_before: Position state before this fill
            fill: The reducing fill
            exited_contracts: Contracts closed by this fill (fixed-point)
            prior_signed_cc: Signed YES exposure before this fill
        """
        cash = (
            Decimal(str(fill.proceeds_dollars))
            if fill.proceeds_dollars is not None else Decimal("0")
        )

        # Attribute cash proportionally if the fill exceeded
        # the exited amount (oversell edge case).
        fill_qty_fp = Decimal(str(fill.count_fp or 0))
        exited_fp = Decimal(str(exited_contracts))
        if fill_qty_fp > 0 and exited_fp < fill_qty_fp:
            ratio = exited_fp / fill_qty_fp
            cash = cash * ratio

        old_contracts = Decimal(str(position_before.get("total_contracts") or 0))
        total_cost_cents = Decimal(str(position_before.get("total_cost_cents") or 0))
        if old_contracts > 0 and total_cost_cents > 0:
            released_basis = (total_cost_cents / Decimal("100")) * (exited_fp / old_contracts)
        else:
            # Legacy in-memory fallback only; new position state always carries
            # exact aggregate cost in ``total_cost_cents``.
            avg_entry_price = Decimal(str(position_before.get("avg_price_cents") or 0)) / Decimal("100")
            released_basis = avg_entry_price * exited_fp

        entry_fee_basis_cents = Decimal(str(position_before.get("fees_cents") or 0))
        if old_contracts > 0 and entry_fee_basis_cents > 0:
            released_entry_fees = (entry_fee_basis_cents / Decimal("100")) * (exited_fp / old_contracts)
        else:
            released_entry_fees = Decimal("0")
        # ``cash`` is already net of this exit fill's own fee.  The exited
        # portion must additionally carry its proportional share of acquisition
        # fees; otherwise those costs are either mistimed or subtracted again
        # from residual settlement PnL.
        return cash - released_basis - released_entry_fees

    def _recompute_unrealized_pnl(self) -> Decimal:
        """Recompute unrealized PnL from all open positions.

        Returns:
            Total unrealized PnL in USD
        """
        total = Decimal("0")

        # Try to get current market prices from KalshiPositionCache
        try:
            from merid.event_venues.kalshi.position_cache import get_kalshi_position_cache
            position_cache = get_kalshi_position_cache()
        except Exception:
            position_cache = None

        for position in self._open_positions.values():
            contracts = position["total_contracts"]
            if contracts == 0:
                continue

            avg_entry_price_cents = position["avg_price_cents"]

            # Try to get current market price
            current_price_cents = avg_entry_price_cents  # Default to entry price if no current price

            if position_cache:
                try:
                    # Get current price from position cache
                    current_state = position_cache.get(position["market_ticker"])
                    if current_state and hasattr(current_state, "last_yes_price"):
                        if position["side"] == "yes":
                            current_price_cents = _safe_price_to_cents(current_state.last_yes_price) or current_price_cents
                        else:
                            current_price_cents = _safe_price_to_cents(current_state.last_no_price) or current_price_cents
                except Exception:
                    pass

            # Calculate unrealized PnL = (current_price - avg_entry_price) * contracts.
            # Use Decimal operands throughout: fractional weighted averages are
            # valid and must not be truncated or mixed with binary floats.
            price_diff_cents = Decimal(str(current_price_cents)) - Decimal(str(avg_entry_price_cents))
            unrealized_cents = price_diff_cents * Decimal(str(contracts))
            unrealized_usd = unrealized_cents / Decimal("100")
            total += unrealized_usd

        return total

    def on_market_settlement(self, market_ticker: str, outcome: str) -> None:
        """Handle market settlement event for open positions.

        Args:
            market_ticker: Market ticker that settled
            outcome: Settlement outcome ("yes" or "no")
        """
        # Find all open positions for this market
        positions_to_close = []
        for instrument_key, position in list(self._open_positions.items()):
            if position["market_ticker"] == market_ticker:
                positions_to_close.append((instrument_key, position))

        if not positions_to_close:
            return

        logger.info(
            "Market settlement: %s outcome=%s closing %d positions",
            market_ticker, outcome, len(positions_to_close)
        )

        # Close each position and realize PnL based on outcome.  Positions are
        # keyed per instrument, so one market can still carry split/hedged rows
        # even though current admission policy targets one live position.  The
        # risk-controller episode is market-scoped; record the net terminal
        # outcome once, after all rows for the market are closed.
        total_settlement_pnl = Decimal("0")
        for instrument_key, position in positions_to_close:
            # Calculate settlement PnL based on outcome
            settlement_pnl = self._compute_settlement_pnl(position, outcome)

            total_settlement_pnl += settlement_pnl
            self._session_realized_pnl += settlement_pnl
            self._update_cumulative_realized_pnl(settlement_pnl)

            del self._open_positions[instrument_key]

            logger.info(
                "Position settled: %s outcome=%s pnl=%s session_realized=%s cumulative_realized=%s",
                instrument_key, outcome, settlement_pnl, self._session_realized_pnl, self._cumulative_realized_pnl
            )

        # Settlement is a realized PnL event like any exit fill; feed it to
        # the unified daily/weekly loss tracker so the throttle is current.
        # 2026-08-29: Pass the market expiry so stale pre-startup settlements
        # are not treated as today's session loss.  Zero net settlement still
        # terminates the market-scoped consecutive-loss episode because earlier
        # partial exits may already have accumulated non-zero episode PnL.
        if total_settlement_pnl != 0:
            try:
                from merid.risk.unified_risk_manager import get_unified_risk_manager
                from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker

                expiry_ts = parse_expiry_from_ticker(market_ticker)
                get_unified_risk_manager().record_pnl(
                    float(total_settlement_pnl),
                    pnl_ts=expiry_ts if expiry_ts > 0 else None,
                    event_key=f"settlement:{market_ticker}",
                )
            except Exception as exc:
                logger.warning(
                    "[FILLS-LEDGER] Failed to record settlement PnL to UnifiedRiskManager: %s",
                    exc,
                )
        try:
            from merid.risk.kill_switches import risk_controller

            risk_controller.record_pnl(
                float(total_settlement_pnl),
                event_key=f"settlement:{market_ticker}",
                episode_key=market_ticker,
                terminal=True,
            )
        except Exception as exc:
            logger.warning(
                "[FILLS-LEDGER] Failed to record settlement PnL to RiskController: %s",
                exc,
            )

        # Recompute unrealized PnL
        self._session_unrealized_pnl = self._recompute_unrealized_pnl()

        # Persist state
        self._persist_session_metadata(self._get_current_session_date())

    def _compute_settlement_pnl(self, position: Dict[str, Any], outcome: str) -> Decimal:
        """Compute PnL from market settlement.

        Args:
            position: Position state
            outcome: Settlement outcome ("yes" or "no")

        Returns:
            Realized PnL from settlement
        """
        # For Kalshi binary options:
        # YES contracts pay $1 if YES wins, $0 if NO wins
        # NO contracts pay $1 if NO wins, $0 if YES wins
        # Settlement PnL = (payout - cost_basis) - fees

        contracts = position["total_contracts"]
        avg_entry_price_cents = position["avg_price_cents"]
        fees_cents = position["fees_cents"]

        if contracts == 0:
            return Decimal("0")

        # Determine payout based on outcome and side
        if position["side"] == "yes":
            payout_per_contract = 1.0 if outcome == "yes" else 0.0
        else:  # side == "no"
            payout_per_contract = 1.0 if outcome == "no" else 0.0

        total_payout = Decimal(str(payout_per_contract)) * Decimal(str(contracts))
        total_cost_cents = Decimal(str(position.get("total_cost_cents") or 0))
        if total_cost_cents > 0:
            cost_basis = total_cost_cents / Decimal("100")
        else:
            # Legacy fallback for positions hydrated before exact aggregate
            # cost tracking existed.
            cost_basis = (Decimal(str(avg_entry_price_cents)) * Decimal(str(contracts))) / Decimal("100")
        fees = Decimal(str(fees_cents or 0)) / Decimal("100")

        settlement_pnl = total_payout - cost_basis - fees
        
        # DEBUG: Log settlement PnL calculation to diagnose negative WIN bug
        logger.debug(
            "[SETTLEMENT-PNL-DEBUG] side=%s outcome=%s contracts=%s avg_price=%sc fees=%sc payout=$%.6f cost=$%.6f fees=$%.6f pnl=$%.6f",
            position["side"], outcome, contracts, avg_entry_price_cents, fees_cents,
            float(total_payout), float(cost_basis), float(fees), float(settlement_pnl)
        )
        
        return settlement_pnl

    def get_settlement_pnl_dollars(
        self, market_ticker: str, outcome: str
    ) -> Optional[Decimal]:
        """Return the authoritative realized PnL for a market settlement.

        Uses the internal open-position records (cost basis + all recorded fill
        fees) without mutating state.  Returns ``None`` when the ledger has no
        open position for the market, allowing the caller to fall back.
        """
        total = Decimal("0")
        found = False
        for instrument_key, position in list(self._open_positions.items()):
            if position["market_ticker"] == market_ticker:
                found = True
                # DEBUG: Log position data being used for settlement
                logger.debug(
                    "[SETTLEMENT-POSITION-DEBUG] ticker=%s instrument_key=%s outcome=%s side=%s contracts=%s avg_price=%sc fees=%sc",
                    market_ticker, instrument_key, outcome, position.get("side"), position.get("total_contracts"),
                    position.get("avg_price_cents"), position.get("fees_cents")
                )
                total += self._compute_settlement_pnl(position, outcome)
        # Routine case: the settlement poller scans every settled market in its
        # fetch window, most of which never had a local position.  This is a
        # normal miss, not an incident — keep it out of CRITICAL.
        if not found:
            logger.debug(
                "[SETTLEMENT-POSITION-NOT-FOUND] ticker=%s has no open position in ledger (open_positions: %s)",
                market_ticker, list(self._open_positions.keys())
            )
        return total if found else None

    def get_market_round_trip_pnl_dollars(
        self, market_ticker: str, outcome: str
    ) -> Optional[Decimal]:
        """Authoritative realized PnL for a market from signed fill proceeds.

        Unlike ``get_settlement_pnl_dollars`` (open-position records only), this
        covers positions that were EXITED before settlement: realized PnL is
        the sum of signed ``proceeds_dollars`` across every fill (entries are
        negative cost, exits/settlement legs are positive proceeds, all net of
        fees), plus the settlement payout on any residual signed YES exposure::

            residual > 0 (long YES)  pays residual/100 if outcome == yes
            residual < 0 (long NO)   pays |residual|/100 if outcome == no

        Returns ``None`` when the ledger holds no fills for the market so the
        caller can fall back to the API-derived value.  This fixes the
        2026-09-24 misattribution where an early-exited winner (e.g. XRP NO
        bought 73c, sold ~91c → +16c) was reported as a -74c settlement loss,
        wrongly triggering the post-loss re-entry cooldown.
        """
        residual = self._market_fill_totals(market_ticker)
        if residual is None:
            return None
        total, residual_yes_cc = residual
        if residual_yes_cc > 0 and outcome == "yes":
            total += Decimal(residual_yes_cc) / Decimal("100")
        elif residual_yes_cc < 0 and outcome == "no":
            total += Decimal(-residual_yes_cc) / Decimal("100")
        return total

    def _market_fill_totals(
        self,
        market_ticker: str,
        asof_ts: Optional[float] = None,
    ) -> Optional[Tuple[Decimal, int]]:
        """Return ``(sum_signed_proceeds_dollars, residual_signed_yes_cc)`` for
        a market, or ``None`` when the ledger holds no fills for it.

        ``asof_ts`` (epoch seconds) bounds the reconstruction: only fills
        whose ``created_time`` is at or before the boundary count.  Settlement
        reconciliation uses the market's settlement_time so a late-arriving
        or post-settlement ledger row cannot corrupt the pre-settlement
        exposure.  PnL reporting calls it with ``None`` (all fills)."""
        total = Decimal("0")
        residual_yes_cc = 0
        found = False
        _market_rows = [
            row for row in self._fills.values()
            if row.market_ticker == market_ticker
        ]
        _order_idx, _dup_loser_ids = self._canonical_indexes(fills=_market_rows)
        for fill in list(self._fills.values()):
            if fill.market_ticker != market_ticker:
                continue
            # CANONICAL-VIEW: authoritative executions only.  Superseded
            # mirrors, conflict-quarantined rows, and unverified provisional
            # records must not contribute to realized PnL or settled
            # residual exposure; their presence is surfaced separately via
            # get_market_accounting_coverage so a zero residual is never
            # silently read as "verified flat".
            if self._canonical_fill_class(
                fill,
                order_index=_order_idx,
                duplicate_loser_ids=_dup_loser_ids,
            ) != "authoritative":
                continue
            if asof_ts is not None:
                ct = getattr(fill, "created_time", None)
                try:
                    fts = ct.timestamp() if ct is not None else None
                except Exception:
                    fts = None
                if fts is not None and fts > asof_ts:
                    continue
            found = True
            if fill.proceeds_dollars is not None:
                total += fill.proceeds_dollars
            if fill.canonical_yes_delta_cc is not None:
                residual_yes_cc += fill.canonical_yes_delta_cc
        if not found:
            return None
        return total, residual_yes_cc

    def get_market_accounting_coverage(self, market_ticker: str) -> Dict[str, Any]:
        """Coverage metadata for one market's verified accounting.

        A zero residual from ``_market_fill_totals`` is *verified-flat* only
        when ``coverage_status`` is ``verified_complete`` (or
        ``verified_with_excluded_mirrors``).  ``conflict_quarantined`` /
        ``incomplete_coverage`` / ``provisional_unverified`` mean execution
        evidence exists that authoritative totals could not include — the
        residual/PnL for such a market is explicitly partial truth, never
        silently complete.
        """
        counts: Dict[str, int] = {}
        reasons: List[str] = []
        verified = 0
        conflict = False
        untrusted = False
        _market_rows = [
            row for row in self._fills.values()
            if row.market_ticker == market_ticker
        ]
        _order_idx, _dup_loser_ids = self._canonical_indexes(fills=_market_rows)
        for fill in tuple(self._fills.values()) + tuple(
            self._superseded_mirror_fills.values()
        ):
            if getattr(fill, "market_ticker", None) != market_ticker:
                continue
            cls = self._canonical_fill_class(
                fill,
                order_index=_order_idx,
                duplicate_loser_ids=_dup_loser_ids,
            )
            if cls == "authoritative":
                verified += 1
            elif cls == "non_execution":
                counts[cls] = counts.get(cls, 0) + 1
            else:
                counts[cls] = counts.get(cls, 0) + 1
                reasons.append(f"{getattr(fill, 'fill_id', '')}:{cls}")
                if self._order_rows_conflict(fill, order_index=_order_idx):
                    conflict = True
                state = getattr(fill, "canonicalization_state", None)
                if state not in TRUSTED_CANONICALIZATION_STATES:
                    untrusted = True
        if conflict:
            status = "conflict_quarantined"
        elif untrusted:
            status = "incomplete_coverage"
        elif counts.get("provisional"):
            status = "provisional_unverified"
        elif counts.get("excluded"):
            status = "verified_with_excluded_mirrors"
        else:
            status = "verified_complete"
        try:
            from merid.event_venues.kalshi.canonical_fill_view import (
                CANONICAL_CONTRACT_VERSION as _ver,
            )
        except Exception:
            _ver = "canonical-fill-view/1.0"
        return {
            "verified_record_count": verified,
            "coverage_status": status,
            "excluded_record_count": counts.get("excluded", 0),
            "provisional_record_count": counts.get("provisional", 0),
            "non_execution_record_count": counts.get("non_execution", 0),
            "exclusion_reasons": reasons,
            "canonical_contract_version": _ver,
        }

    def record_settlement_proceeds(
        self,
        market_ticker: str,
        outcome: str,
        *,
        yes_count: float = 0.0,
        no_count: float = 0.0,
        residual_yes_cc: Optional[int] = None,
        revenue_dollars: Optional[float] = None,
        settlement_time: Optional[Any] = None,
    ) -> int:
        """Book the exchange settlement payout as a durable cash-flow row.

        ``/portfolio/settlements`` is venue-authoritative: each held contract
        pays $1.00 to the winning side, $0 to the loser.  That payout is a
        real cash movement but NOT a trade, so it never appears in the fills
        feed — leaving ``summary()``'s proceeds-based realized-PnL to book
        every expired position's entry cost with no offsetting payout
        (observed 2026-10-31: top-bar showed -$21.24 of pure entry costs on
        a day whose expired positions had paid out ~$20+).

        One row is written per held side (fill_id ``settlement:{ticker}:{side}``,
        INSERT OR IGNORE so poller re-delivery is idempotent).  Its
        ``canonical_yes_delta_cc`` zeroes the residual signed-YES exposure so
        ``_market_fill_totals``/position reconstruction stay consistent, and
        ``created_time`` is stamped settled_time+1s so the pre-settlement
        residual reconstruction (``asof_ts``) remains uncorrupted.

        2026-11-07: ``yes_count``/``no_count`` exchange fields are GROSS
        per-side-form quantities, not residual holdings — both are nonzero
        on fully closed lifecycles (KXXRP15M-26OCT171530-30; XRP-1145/0745
        runners).  Booking ``gross_count * $1`` inflated realized PnL by
        $84.99 across the 39 revenue-documented settled markets (~$63 in
        the last two days alone).  ``residual_yes_cc`` (local ledger
        reconstruction as of settlement_time) is now the held-position
        source and ``revenue_dollars`` the cash source; gross counts remain
        only as a no-information fallback.
        """
        planned = self._settlement_proceeds_plan(
            market_ticker,
            outcome,
            yes_count=yes_count,
            no_count=no_count,
            residual_yes_cc=residual_yes_cc,
            revenue_dollars=revenue_dollars,
            settlement_time=settlement_time,
        )
        if planned is None:
            return 0
        legs, row_ts, now_iso, outcome_norm, settle_time_str = planned
        try:
            written = self._settlement_proceeds_db_write(
                market_ticker, outcome_norm, legs, row_ts, now_iso,
                revenue_dollars, settle_time_str,
            )
        except SettlementProceedsWriteError as exc:
            logger.warning(
                "[SETTLEMENT-PROCEEDS] %s write failed after retries: %s",
                market_ticker, exc,
            )
            return 0
        self._register_settlement_legs(
            market_ticker, legs, row_ts, now_iso, revenue_dollars,
            outcome_norm, written,
        )
        return written

    async def record_settlement_proceeds_async(
        self,
        market_ticker: str,
        outcome: str,
        *,
        yes_count: float = 0.0,
        no_count: float = 0.0,
        residual_yes_cc: Optional[int] = None,
        revenue_dollars: Optional[float] = None,
        settlement_time: Optional[Any] = None,
        timeout_s: Optional[float] = None,
    ) -> int:
        """Event-loop-safe variant of ``record_settlement_proceeds``.

        The blocking DB write runs on the dedicated single-worker
        settlement executor — the asyncio thread never sleeps inside
        sqlite retry backoff (2026-10-31 stall incident: the loop was
        captured inside ``time.sleep`` between locked-write retries).

        Lifecycle: queued -> running -> committed | failed | unresolved.
        In-flight writes for the same market are coalesced onto one op —
        ``INSERT OR IGNORE`` under the durable ``settlement:{ticker}:{side}``
        fill_id makes redelivery idempotent — and in-memory registration
        always runs on the calling loop thread inside the same task, so a
        caller timeout leaves the op tracked rather than duplicated.
        """
        planned = self._settlement_proceeds_plan(
            market_ticker,
            outcome,
            yes_count=yes_count,
            no_count=no_count,
            residual_yes_cc=residual_yes_cc,
            revenue_dollars=revenue_dollars,
            settlement_time=settlement_time,
        )
        if planned is None:
            return 0
        legs, row_ts, now_iso, outcome_norm, settle_time_str = planned
        if timeout_s is None:
            timeout_s = float(
                os.environ.get("MERID_SETTLEMENT_WRITE_TIMEOUT_S", "90") or 90
            )
        inflight = getattr(self, "_settlement_inflight", None)
        if inflight is None:
            self._settlement_inflight = inflight = {}
        stats = getattr(self, "_settlement_write_stats", None)
        if stats is None:
            self._settlement_write_stats = stats = {
                "committed": 0, "failed": 0, "unresolved": 0, "coalesced": 0,
            }
        task = inflight.get(market_ticker)
        if task is not None and not task.done():
            stats["coalesced"] += 1
        else:
            loop = asyncio.get_running_loop()

            async def _run() -> int:
                try:
                    written = await loop.run_in_executor(
                        _settlement_db_executor(),
                        self._settlement_proceeds_db_write,
                        market_ticker, outcome_norm, legs, row_ts, now_iso,
                        revenue_dollars, settle_time_str,
                    )
                except SettlementProceedsWriteError as exc:
                    stats["failed"] += 1
                    stats["last_failure_mono"] = time.monotonic()
                    failed = getattr(self, "_settlement_failed", None)
                    if failed is None:
                        self._settlement_failed = failed = {}
                    failed[market_ticker] = {
                        "at_mono": time.monotonic(),
                        "error": str(exc),
                    }
                    raise
                stats["committed"] += 1
                stats["last_commit_mono"] = time.monotonic()
                failed = getattr(self, "_settlement_failed", None)
                if failed is not None:
                    # Resolution is per durable operation: a commit for THIS
                    # market clears only its own outstanding failure — an
                    # unrelated market's success cannot hide it.
                    failed.pop(market_ticker, None)
                self._register_settlement_legs(
                    market_ticker, legs, row_ts, now_iso, revenue_dollars,
                    outcome_norm, written,
                )
                return written

            task = asyncio.ensure_future(_run())
            task._merid_created_mono = time.monotonic()
            inflight[market_ticker] = task
            task.add_done_callback(
                lambda _t, k=market_ticker: inflight.pop(k, None)
            )
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout_s)
        except asyncio.TimeoutError:
            stats["unresolved"] += 1
            logger.warning(
                "[SETTLEMENT-PROCEEDS] %s write exceeded %.0fs; outcome "
                "unresolved — worker continues; durable identity "
                "settlement:%s:* reconciles, no blind retry",
                market_ticker, timeout_s, market_ticker,
            )
            raise

    def settlement_write_health(self) -> Dict[str, Any]:
        """Readiness signal for settlement-proceeds persistence.

        Not healthy when (a) any in-flight op has been pending longer than
        ``MERID_SETTLEMENT_UNRESOLVED_MAX_AGE_S`` (default 300s), or (b) a
        durable write failure is outstanding for any market — cleared only
        by a commit for THAT market, never by an unrelated market's
        success.

        Age semantics: the clock starts at operation admission (task
        creation), so it covers executor-queue wait behind the single
        worker, worker execution, and the caller's await — a queued op
        accrues unresolved age the whole time.  The 300s value is a
        provisional operational threshold pending observed settlement
        latency under contention.

        Counters alone are observability; this is the enforcement surface
        the entry gate consumes.
        """
        now = time.monotonic()
        inflight = getattr(self, "_settlement_inflight", None) or {}
        stats = dict(getattr(self, "_settlement_write_stats", None) or {})
        failed = dict(getattr(self, "_settlement_failed", None) or {})
        max_age_s = float(
            os.environ.get("MERID_SETTLEMENT_UNRESOLVED_MAX_AGE_S", "300")
            or 300
        )
        pending = 0
        oldest_age = 0.0
        for t in inflight.values():
            if t is not None and not t.done():
                pending += 1
                created = getattr(t, "_merid_created_mono", None)
                if created is not None:
                    oldest_age = max(oldest_age, now - created)
        base = {
            "pending_unresolved": pending,
            "oldest_unresolved_age_s": oldest_age,
            "failed_markets": sorted(failed),
            "stats": stats,
        }
        if oldest_age > max_age_s:
            return {
                "ok": False,
                "reason": f"settlement_unresolved_age:{oldest_age:.0f}s",
                **base,
            }
        if failed:
            return {
                "ok": False,
                "reason": "settlement_write_failed:" + ",".join(sorted(failed)),
                **base,
            }
        return {"ok": True, "reason": None, **base}

    def _settlement_proceeds_plan(
        self,
        market_ticker: str,
        outcome: str,
        *,
        yes_count: float = 0.0,
        no_count: float = 0.0,
        residual_yes_cc: Optional[int] = None,
        revenue_dollars: Optional[float] = None,
        settlement_time: Optional[Any] = None,
    ):
        """Pure compute for a settlement-proceeds booking — no I/O.

        Returns ``(legs, row_ts, now_iso, outcome_norm, settle_time_str)``
        where each leg is ``(side, contracts, fill_id, won, payout,
        qty_cc, yes_delta_cc, price_c, yes_px, no_px, held_basis)``, or
        ``None`` when there is nothing to book.  Safe to run on the event
        loop.

        Held exposure comes from ``residual_yes_cc`` (the local ledger's
        signed-YES reconstruction as of settlement_time), never from the
        exchange ``yes_count``/``no_count`` fields — those are gross
        per-side-form quantities that stay nonzero on fully closed
        lifecycles.  Cash comes from ``revenue_dollars`` (the exchange's
        own settlement revenue) whenever it is reported; gross counts are
        the last-resort fallback only when neither observation exists.
        """
        outcome_norm = (outcome or "").strip().lower()
        if outcome_norm not in ("yes", "no"):
            return None

        held: List[Tuple[str, float, str]] = []  # (side, contracts, basis)
        if residual_yes_cc is not None and residual_yes_cc != 0:
            _held_side = "yes" if residual_yes_cc > 0 else "no"
            held = [(_held_side, abs(residual_yes_cc) / 100.0, "ledger_residual")]
        elif revenue_dollars is not None and revenue_dollars > 0:
            # Residual unknown or contradicted by cash: book the exchange
            # payout as an implied position on the winning side.  Delta
            # stays 0 — no local exposure is fabricated for a position the
            # ledger cannot reconstruct.
            held = [(outcome_norm, float(revenue_dollars), "exchange_revenue_implied")]
        elif residual_yes_cc is None and revenue_dollars is None:
            held = [
                (s, float(c or 0.0), "exchange_counts_legacy")
                for s, c in (("yes", yes_count), ("no", no_count))
                if float(c or 0.0) > 0
            ]
        # residual == 0 with no revenue, or revenue <= 0: verified flat —
        # nothing was held at settlement and nothing is booked.

        try:
            if isinstance(settlement_time, str) and settlement_time:
                settle_ts = datetime.fromisoformat(
                    settlement_time.replace("Z", "+00:00")
                )
            elif isinstance(settlement_time, (int, float)):
                settle_ts = datetime.fromtimestamp(settlement_time, tz=timezone.utc)
            elif isinstance(settlement_time, datetime):
                settle_ts = settlement_time
            else:
                settle_ts = datetime.now(timezone.utc)
            if settle_ts.tzinfo is None:
                settle_ts = settle_ts.replace(tzinfo=timezone.utc)
        except Exception:
            settle_ts = datetime.now(timezone.utc)
        # +1s so pre-settlement residual reconstruction (asof<=settled_time)
        # still sees the pre-settle exposure this row zeroes out.
        row_ts = settle_ts + timedelta(seconds=1)
        now_iso = datetime.now(timezone.utc).isoformat()

        settle_time_str = (
            settlement_time
            if isinstance(settlement_time, str) and settlement_time
            else row_ts.isoformat()
        )
        revenue_f = (
            float(revenue_dollars) if revenue_dollars is not None else None
        )
        legs = []
        for side, contracts, basis in held:
            won = side == outcome_norm
            # Cash truth: when the exchange reported settlement revenue,
            # the winning leg carries exactly that — never gross_count*$1.
            if won and revenue_f is not None:
                payout = revenue_f
            else:
                payout = contracts * (1.0 if won else 0.0)
            qty_cc = int(round(contracts * 100))
            # Residual legs carry the delta that zeroes the local signed-YES
            # reconstruction; implied/legacy legs do not fabricate exposure.
            yes_delta_cc = (
                (-qty_cc if side == "yes" else qty_cc)
                if basis == "ledger_residual" else 0
            )
            legs.append(
                (
                    side,
                    contracts,
                    f"settlement:{market_ticker}:{side}",
                    won,
                    payout,
                    qty_cc,
                    yes_delta_cc,
                    100 if won else 0,
                    (1.0 if won else 0.0) if side == "yes" else None,
                    (1.0 if won else 0.0) if side == "no" else None,
                    basis,
                )
            )
        if (
            revenue_f is not None
            and revenue_f > 0
            and not any(leg[3] for leg in legs)
        ):
            # Exchange paid out but no held leg covers the winning side
            # (residual pointed at the loser, or was flat): record the cash
            # as an implied leg so proceeds reconcile to revenue.
            legs.append(
                (
                    outcome_norm,
                    revenue_f,
                    f"settlement:{market_ticker}:{outcome_norm}",
                    True,
                    revenue_f,
                    int(round(revenue_f * 100)),
                    0,
                    100,
                    1.0 if outcome_norm == "yes" else None,
                    1.0 if outcome_norm == "no" else None,
                    "exchange_revenue_implied",
                )
            )
        return (legs, row_ts, now_iso, outcome_norm, settle_time_str)

    def _settlement_proceeds_db_write(
        self,
        market_ticker: str,
        outcome: str,
        legs: list,
        row_ts,
        now_iso: str,
        revenue_dollars: Optional[float],
        settle_time_str: str,
    ) -> int:
        """BLOCKING: open the fills DB, INSERT OR IGNORE each leg, commit.

        Retried across several lock windows — the live ledger's batch
        writer can hold the SQLite write lock >10s under load and the
        poller's settlement callback may not re-fire.  Must never run on
        the event loop: the connect/insert/commit plus ``time.sleep``
        backoff can block for tens of seconds.  Raises
        ``SettlementProceedsWriteError`` after the retry budget is spent.
        """
        import json as _json
        import sqlite3 as _sq

        conn = None
        last_exc: Optional[Exception] = None
        for _attempt in range(6):
            try:
                conn = _sq.connect(self._db_path, timeout=15)
                conn.execute("PRAGMA busy_timeout=15000")
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                conn = None
                time.sleep(2.0 + _attempt)
        if conn is None:
            raise SettlementProceedsWriteError(
                f"{market_ticker}: could not open fills db: {last_exc!r}"
            )
        written = 0
        write_ok = False
        for _attempt in range(6):
            try:
                for (side, contracts, fill_id, _won, payout, _q,
                     yes_delta_cc, price_c, yes_px, no_px, basis) in legs:
                    raw = {
                        "kind": "settlement",
                        "market_ticker": market_ticker,
                        "outcome": outcome,
                        "held_side": side,
                        "held_contracts": contracts,
                        "held_basis": basis,
                        "payout_dollars": payout,
                        "exchange_revenue_dollars": revenue_dollars,
                        "settlement_time": settle_time_str,
                    }
                    cur = conn.execute(
                        """INSERT OR IGNORE INTO kalshi_fills (
                            fill_id, trade_id, order_id, market_ticker, side, action,
                            count_fp, quantity_cc, yes_price_dollars, no_price_dollars, fee_cost,
                            proceeds_dollars,
                            execution_outcome_side, execution_action, execution_price_cents,
                            canonical_position_side, canonical_position_action,
                            canonical_leg_price_cents, canonical_yes_delta_cc,
                            ledger_schema_version, canonicalization_version, canonicalization_state,
                            client_order_id, client_tag, liquidity_role, subaccount_number, created_time,
                            created_at,
                            ingestion_source, ingested_at, agent_id, intent_id,
                            reconciled, raw_payload, decision_trace_id, fill_source,
                            hedge_reason, hedge_pnl_cents, related_alpha_fill_id,
                            is_exit, reduce_only, entry_or_exit,
                            policy_epoch
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            fill_id, fill_id, None, market_ticker, side, "sell",
                            str(Decimal(str(contracts))), _q,
                            yes_px, no_px, 0.0,
                            payout,
                            side, "sell", price_c,
                            side, "sell", price_c, yes_delta_cc,
                            LEDGER_SCHEMA_VERSION, CANONICALIZATION_VERSION,
                            "TRUSTED_LIVE_V1",
                            fill_id, fill_id, "settlement", None, row_ts.isoformat(),
                            row_ts.isoformat(),
                            "settlement_rest", now_iso, None, None,
                            1, _json.dumps(raw), None, "settlement",
                            None, 0, None,
                            1, 1, "exit",
                            os.environ.get("MERID_POLICY_EPOCH", "post_drawdown_2026-10-01"),
                        ),
                    )
                    if cur.rowcount > 0:
                        written += 1
                conn.commit()
                write_ok = True
                break
            except Exception as exc:
                last_exc = exc
                try:
                    conn.rollback()
                except Exception:
                    pass
                if _attempt < 5:
                    time.sleep(2.0 + _attempt)
        try:
            conn.close()
        except Exception:
            pass
        if not write_ok:
            raise SettlementProceedsWriteError(
                f"{market_ticker}: write failed after retries: {last_exc!r}"
            )
        return written

    def _register_settlement_legs(
        self,
        market_ticker: str,
        legs: list,
        row_ts,
        now_iso: str,
        revenue_dollars: Optional[float],
        outcome: str,
        written: int,
    ) -> None:
        """Register booked legs in ``_fills`` — owning/loop thread only.

        Must run on the thread that owns the in-memory caches (the asyncio
        loop for the async path), never on the settlement worker.
        """
        for (side, contracts, fill_id, _won, payout, qty_cc,
             yes_delta_cc, price_c, yes_px, no_px, basis) in legs:
            if fill_id in self._fills:
                continue
            try:
                raw = {
                    "kind": "settlement",
                    "market_ticker": market_ticker,
                    "outcome": outcome,
                    "held_side": side,
                    "held_contracts": contracts,
                    "held_basis": basis,
                    "payout_dollars": payout,
                    "exchange_revenue_dollars": revenue_dollars,
                }
                self._fills[fill_id] = KalshiFill(
                    fill_id=fill_id,
                    trade_id=fill_id,
                    order_id=None,
                    market_ticker=market_ticker,
                    side=side,
                    action="sell",
                    count_fp=Decimal(str(contracts)),
                    quantity_cc=qty_cc,
                    yes_price_dollars=(
                        Decimal(str(yes_px)) if yes_px is not None else None
                    ),
                    no_price_dollars=(
                        Decimal(str(no_px)) if no_px is not None else None
                    ),
                    fee_cost=Decimal("0"),
                    proceeds_dollars=Decimal(str(payout)),
                    execution_outcome_side=side,
                    execution_action="sell",
                    execution_price_cents=price_c,
                    canonical_position_side=side,
                    canonical_position_action="sell",
                    canonical_leg_price_cents=price_c,
                    canonical_yes_delta_cc=yes_delta_cc,
                    ledger_schema_version=LEDGER_SCHEMA_VERSION,
                    canonicalization_version=CANONICALIZATION_VERSION,
                    canonicalization_state="TRUSTED_LIVE_V1",
                    client_order_id=fill_id,
                    client_tag=fill_id,
                    liquidity_role="settlement",
                    created_time=row_ts,
                    ingestion_source="settlement_rest",
                    reconciled=True,
                    raw_payload=raw,
                    fill_source="settlement",
                    is_exit=True,
                    reduce_only=True,
                    entry_or_exit="exit",
                )
                self._fills_by_market.setdefault(market_ticker, []).append(fill_id)
                self._processed_fill_ids.add(fill_id)
            except Exception as exc:
                logger.debug(
                    "[SETTLEMENT-PROCEEDS] in-memory register failed %s: %s",
                    fill_id, exc,
                )
        if written:
            logger.info(
                "[SETTLEMENT-PROCEEDS] %s outcome=%s booked %d payout leg(s) "
                "(exchange_revenue=%s)",
                market_ticker, outcome, written, revenue_dollars,
            )

    def get_market_fee_total_dollars(
        self,
        market_ticker: str,
        asof_ts: Optional[float] = None,
    ) -> Optional[Decimal]:
        """Total exchange fees (dollars) across trusted fills for a market as
        of ``asof_ts`` — the local side of the settlement cash cross-check
        against the exchange's ``fee_cost`` field.  ``None`` when the ledger
        holds no fills for the market."""
        total = Decimal("0")
        found = False
        for fill in list(self._fills.values()):
            if fill.market_ticker != market_ticker:
                continue
            if asof_ts is not None:
                ct = getattr(fill, "created_time", None)
                try:
                    fts = ct.timestamp() if ct is not None else None
                except Exception:
                    fts = None
                if fts is not None and fts > asof_ts:
                    continue
            found = True
            if fill.fee_cost is not None:
                total += fill.fee_cost
        return total if found else None

    def get_market_residual_yes_cc(
        self,
        market_ticker: str,
        asof_ts: Optional[float] = None,
    ) -> Optional[int]:
        """Residual signed-YES exposure (centi-contracts) reconstructed from
        trusted fills as of ``asof_ts`` (epoch seconds, ``None`` = all fills).

        ``None`` when the ledger holds no fills for the market.  This is a
        LOCAL reconstruction — it is compared against the exchange's
        settlement count fields by the settlement reconciler; a disagreement
        is a reconciliation failure, not a silent override of either side.
        Pass the market's settlement_time to reconstruct pre-settlement
        exposure."""
        totals = self._market_fill_totals(market_ticker, asof_ts)
        return totals[1] if totals is not None else None

    def on_market_price_update(self, market_ticker: str, last_price_cents: int) -> None:
        """Handle market price update for unrealized PnL recompute.

        Args:
            market_ticker: Market ticker
            last_price_cents: Last price in cents
        """
        # Check if any open positions for this market
        updated = False
        for instrument_key, position in list(self._open_positions.items()):
            if position["market_ticker"] == market_ticker:
                # Mark position to market with new price
                # Placeholder: would update position's mark-to-market value
                updated = True

        if updated:
            self._session_unrealized_pnl = self._recompute_unrealized_pnl()
            self._persist_session_metadata(self._get_current_session_date())
            logger.debug(
                "Market price update: %s price=%dc unrealized_pnl=%s",
                market_ticker, last_price_cents, self._session_unrealized_pnl
            )

    async def clear_open_positions_on_empty_cache(self) -> None:
        """Clear open positions when position cache shows no open positions.

        CRITICAL FIX (2026-07-13): This prevents phantom positions from old fills
        being reported when the actual system has no open positions. Called when
        position cache sync returns zero open positions but fills ledger still has
        _open_positions state from previous sessions.

        THREAD-SAFETY FIX (2026-07-13): Made async with mutex protection to prevent
        race conditions with concurrent on_fill() calls that also modify _open_positions.
        """
        # Ensure mutex is initialized
        if self._mutex is None:
            import asyncio
            self._mutex = asyncio.Lock()

        async with self._mutex:
            if not self._open_positions:
                cleared_markets: List[str] = []
            else:
                cleared_markets = list(self._open_positions.keys())
                count = len(self._open_positions)
                self._open_positions = {}
                logger.warning(
                    "[FILLS-LEDGER] Cleared %d phantom open positions (position cache shows zero open positions)",
                    count
                )

        # CRITICAL FIX (2026-07-19): Also purge phantom positions from PositionMonitor.
        # Previously only ledger state was cleared, leaving the PositionMonitor
        # (which drives the exit policy) tracking phantom positions in settled
        # markets - exit orders would fire against markets that no longer exist.
        try:
            from merid.position_management.position_monitor import get_position_monitor
            monitor = get_position_monitor()
            with monitor._lock:
                monitored_ids = list(monitor._open_positions.keys())
            removed = 0
            for pos_id in monitored_ids:
                monitor.remove_position(pos_id)
                removed += 1
            if removed:
                logger.warning(
                    "[FILLS-LEDGER] Purged %d phantom positions from PositionMonitor "
                    "(REST API confirms zero open positions)",
                    removed
                )
        except Exception as monitor_err:
            logger.warning(
                "[FILLS-LEDGER] Failed to purge PositionMonitor phantom positions: %s",
                monitor_err
            )

    def rebuild_session_pnl_from_fills(self) -> None:
        """Rebuild session PnL from historical fills after restart.

        This is called on system startup to reconcile session state with fill history.
        """
        if self._last_session_start_date is None:
            logger.debug("No prior session date, skipping rebuild")
            return

        # Load fills since last session start
        from datetime import datetime, timezone, timedelta
        session_start_dt = datetime.fromisoformat(f"{self._last_session_start_date}T00:00:00+00:00")

        fills = self.get_fills(since=session_start_dt)
        fills_sorted = sorted(fills, key=lambda f: f.created_time)

        logger.info(
            "Rebuilding session PnL from %d fills since %s",
            len(fills_sorted), self._last_session_start_date
        )

        # Reset session state (but keep cumulative_realized_pnl)
        self._session_realized_pnl = Decimal("0")
        self._session_unrealized_pnl = Decimal("0")
        self._open_positions = {}
        self._processed_fill_ids = set()

        # Replay fills in chronological order
        for fill in fills_sorted:
            if fill.fill_id not in self._processed_fill_ids:
                self.on_fill(fill)

        logger.info(
            "Session PnL rebuilt: session_realized=%s session_unrealized=%s cumulative_realized=%s",
            self._session_realized_pnl, self._session_unrealized_pnl, self._cumulative_realized_pnl
        )

    async def health_check(self) -> Dict[str, Any]:
        """Health check for the fills ledger - consumed by health endpoints.

        Returns health status including:
        - circuit_breaker state
        - DLQ status
        - persistence health
        - event loop impact indicators
        """
        try:
            dlq_status = await self.get_dlq_status()
        except Exception as e:
            dlq_status = {"error": str(e)}

        # Check if writer task is running
        writer_healthy = (
            self._writer_task is not None
            and not self._writer_task.done()
            and not self._writer_task.cancelled()
        )

        # Determine overall status
        if self._circuit_open:
            status = "degraded"
            message = f"Circuit breaker open: {self._circuit_reason}"
        elif dlq_status.get("pending_by_category", {}).get("schema_permanent", 0) > 0:
            status = "degraded"
            message = "Schema errors in DLQ - migration may be needed"
        elif not writer_healthy and self._fills:
            status = "degraded"
            message = "Writer task not running but fills pending"
        else:
            status = "healthy"
            message = "Fills ledger operating normally"

        return {
            "status": status,
            "message": message,
            "circuit_breaker": {
                "open": self._circuit_open,
                "reason": self._circuit_reason,
                "opened_at": self._circuit_opened_at.isoformat() if self._circuit_opened_at else None,
                "error_count_60s": self._schema_error_count,
            },
            "dlq": {
                "pending_total": sum(dlq_status.get("pending_by_category", {}).values()),
                "by_category": dlq_status.get("pending_by_category", {}),
                "replayed": dlq_status.get("replayed_count", 0),
                "buffered": dlq_status.get("buffered_count", 0),
            },
            "persistence": {
                "writer_healthy": writer_healthy,
                "db_initialized": self._db_initialized,
                "fills_in_memory": len(self._fills),
                "fills_dropped": self._fills_dropped_count,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    # ═══════════════════════════════════════════════════════════════════════════
    # OPERATOR MANUAL INTERVENTION — Position Management
    # ═══════════════════════════════════════════════════════════════════════════

    async def mark_position_closed(
        self,
        ticker: str,
        reason: str = "manual_operator_close",
        closed_at: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Mark a position as manually closed by operator.

        This is for when positions are closed outside the system (e.g., via Kalshi website)
        and need to be manually reconciled. Adds a synthetic "close" fill to zero out
        the computed position.

        Args:
            ticker: Market ticker to close (e.g., "KXFED-27APR-T3.25")
            reason: Why the position is being marked closed
            closed_at: When the close occurred (default: now)

        Returns:
            Result dict with status and position before/after
        """
        mutex = self._ensure_mutex()
        async with mutex:
            ticker = ticker.upper()
            closed_at = closed_at or datetime.now(timezone.utc)

            # Compute current position from fills
            current_pos = self.compute_position_from_fills(ticker)
            if not current_pos or current_pos.get("contracts", 0) == 0:
                return {
                    "status": "no_position",
                    "ticker": ticker,
                    "message": f"No open position found for {ticker}",
                }

            contracts = current_pos.get("contracts", 0)

            # Fail-closed: a manual close requires the position's outcome side.
            try:
                close_side = require_consistent_outcome_side(
                    current_pos,
                    context=f"fills_ledger manual_close ticker={ticker}",
                )
            except SideValidationError as side_err:
                logger.error(
                    "[FILLS-LEDGER-MANUAL-CLOSE-SIDE-INVALID] %s: cannot create synthetic close: %s",
                    ticker, side_err,
                )
                return

            # PRODUCTION-FIX: Try to get avg_price_cents from market state for manual close
            avg_price_cents = current_pos.get("avg_price_cents")
            if avg_price_cents is None:
                try:
                    from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
                    state = get_kalshi_market_state_store().get_unified(ticker)
                    if state and state.mid_cents > 0:
                        avg_price_cents = state.mid_cents
                except Exception as _exc:
                    logger.debug("[FILLS_LEDGER] failed to fetch market state for %s, using 50c fallback: %s", ticker, _exc)
            avg_price_cents = avg_price_cents or 50

            # Create synthetic "close" fill to zero out the position
            # This is the OPPOSITE action of the position (if long, create sell)
            close_action = "sell" if contracts > 0 else "buy"
            close_count = abs(contracts)

            synthetic_fill = KalshiFill(
                fill_id=f"manual_close_{ticker}_{int(closed_at.timestamp())}",
                market_id="",  # Empty for synthetic fills
                market_ticker=ticker,
                side=close_side,
                action=close_action,
                count_fp=close_count,
                yes_price_dollars=(Decimal(str(avg_price_cents)) / Decimal("100")) if close_side == "yes" else None,
                no_price_dollars=(Decimal(str(avg_price_cents)) / Decimal("100")) if close_side == "no" else None,
                fee_cost=Decimal("0"),  # No fee for manual reconciliation
                created_time=closed_at,
                ingestion_source="manual_operator_close",
                derived_id=True,  # Mark as synthetic
                is_live=False,  # Not a real trade
            )

            # Add the synthetic fill
            self._fills[synthetic_fill.fill_id] = synthetic_fill
            self._index_fill(synthetic_fill)

            logger.warning(
                f"MANUAL_POSITION_CLOSE: {ticker} closed via operator. "
                f"Contracts: {contracts} -> 0. Reason: {reason}. "
                f"Synthetic fill ID: {synthetic_fill.fill_id}"
            )

            # Persist the change
            await self._persist()

            return {
                "status": "closed",
                "ticker": ticker,
                "previous_contracts": contracts,
                "previous_side": current_pos.get("side"),
                "reason": reason,
                "synthetic_fill_id": synthetic_fill.fill_id,
                "closed_at": closed_at.isoformat(),
            }

    # ═══════════════════════════════════════════════════════════════════════════
    # REST vs WS RECONCILIATION — "No Surprises" Integration
    # ═══════════════════════════════════════════════════════════════════════════

    async def reconcile_ws_vs_rest(
        self,
        rest_fills: List[Dict[str, Any]],
        since: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Reconcile WebSocket fills against REST API fills.

        This is the 5-minute periodic reconciliation check that ensures
        no fills are lost between WS (real-time) and REST (authoritative).

        Args:
            rest_fills: List of fills from REST /portfolio/fills endpoint
            since: Optional time window for reconciliation

        Returns:
            Reconciliation report with mismatches and actions taken

        Log Line (on mismatch):
            [RECON_MISMATCH] ws_fills=47 rest_fills=52 missing=5 tickers=KXBTC...,KXETH...
        """
        if since is None:
            since = datetime.now(timezone.utc) - timedelta(minutes=30)

        # Get WS fills from our ledger within the window
        ws_fill_ids = set()
        ws_fills_by_ticker: Dict[str, List[str]] = {}

        for fill_id, fill in self._fills.items():
            if fill.created_time >= since:
                ws_fill_ids.add(fill_id)
                ticker = fill.market_ticker or "unknown"
                if ticker not in ws_fills_by_ticker:
                    ws_fills_by_ticker[ticker] = []
                ws_fills_by_ticker[ticker].append(fill_id)

        # Get REST fill IDs
        rest_fill_ids = set()
        rest_only_fills: List[Dict[str, Any]] = []

        for raw in rest_fills:
            fill_id = raw.get("fill_id") or raw.get("trade_id") or raw.get("id")
            if fill_id:
                rest_fill_ids.add(fill_id)
                if fill_id not in ws_fill_ids:
                    rest_only_fills.append(raw)

        # Calculate mismatches
        ws_only = ws_fill_ids - rest_fill_ids  # In WS but not REST (should be empty)
        rest_only = rest_fill_ids - ws_fill_ids  # In REST but not WS (need backfill)

        result = {
            "ws_count": len(ws_fill_ids),
            "rest_count": len(rest_fill_ids),
            "ws_only_count": len(ws_only),
            "rest_only_count": len(rest_only),
            "rest_only_fills": rest_only_fills,  # For backfill
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        # Alert on significant mismatches
        if len(rest_only) > 3 or len(ws_only) > 3:
            affected_tickers = set()
            for fill_id in rest_only:
                # Find ticker for missing fill
                for raw in rest_fills:
                    fid = raw.get("fill_id") or raw.get("trade_id") or raw.get("id")
                    if fid == fill_id:
                        ticker = raw.get("market_ticker") or raw.get("ticker") or "unknown"
                        affected_tickers.add(ticker)
                        break

            logger.error(
                "[RECON_MISMATCH] ws_fills=%d rest_fills=%d ws_only=%d rest_only=%d tickers=%s",
                len(ws_fill_ids),
                len(rest_fill_ids),
                len(ws_only),
                len(rest_only),
                ",".join(sorted(affected_tickers)) if affected_tickers else "none"
            )

        return result

    async def reconcile_pnl_vs_portfolio(
        self,
        kalshi_portfolio_pnl: float,
        tolerance_usd: float = 1.0,
    ) -> Dict[str, Any]:
        """Reconcile our computed PnL against Kalshi's portfolio endpoint.

        This is the daily/periodic PnL invariant check that ensures our
        fills-based PnL calculation matches Kalshi's authoritative PnL.

        Args:
            kalshi_portfolio_pnl: PnL from Kalshi /portfolio endpoint (USD)
            tolerance_usd: Max allowed difference (default $1.00 for rounding)

        Returns:
            Reconciliation result with matched/mismatched status

        Log Line (on mismatch):
            [PNL_RECON_ERROR] ledger_pnl=1234.56 kalshi_pnl=1230.00 diff=4.56 tolerance=1.00
        """
        # Get our computed PnL
        pnl_summary = self.get_pnl_summary()
        ledger_pnl = float(pnl_summary.get("total_realized_pnl_usd", 0))

        diff = abs(ledger_pnl - kalshi_portfolio_pnl)
        matched = diff <= tolerance_usd

        result = {
            "ledger_pnl": ledger_pnl,
            "kalshi_pnl": kalshi_portfolio_pnl,
            "diff": diff,
            "tolerance": tolerance_usd,
            "matched": matched,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if not matched:
            logger.error(
                "[PNL_RECON_ERROR] ledger_pnl=%.2f kalshi_pnl=%.2f diff=%.2f tolerance=%.2f",
                ledger_pnl, kalshi_portfolio_pnl, diff, tolerance_usd
            )
        else:
            logger.debug(
                "[PNL_RECON_OK] ledger_pnl=%.2f kalshi_pnl=%.2f diff=%.2f (within tolerance)",
                ledger_pnl, kalshi_portfolio_pnl, diff
            )

        return result

    # ── Private methods ─────────────────────────────────────────────────────

    def record_pending_order(
        self,
        *,
        client_order_id: Optional[str] = None,
        client_order_ids: Optional[List[str]] = None,
        order_id: Optional[str] = None,
        intent_id: Optional[str] = None,
    ) -> None:
        """Record an order that has been submitted but not yet filled/reconciled.

        The circuit breaker uses this registry to avoid halting on a fill that
        raced ahead of durable intent persistence.  Multiple client_order_ids
        (e.g. wire client_order_id and internal client_tag) may be supplied so
        that fills from any identity path resolve to the same intent.

        CRITICAL FIX (2026-09-01): When an ``order_id`` is supplied, also update
        the durable ``kalshi_fills_intent_index.json`` and the in-memory
        ``_intents_by_order_id`` index.  Without this, a process that restarts
        before the HTTP fill arrives cannot correlate the fill to its intent,
        because the ``_pending_orders`` registry is in-memory only.
        """
        keys: List[str] = []
        if client_order_id:
            keys.append(client_order_id)
        if client_order_ids:
            keys.extend(client_order_ids)
        if order_id:
            keys.append(order_id)
        if intent_id:
            keys.append(intent_id)
        if not keys:
            return

        now = time.time()
        record = {
            "client_order_id": client_order_id,
            "order_id": order_id,
            "intent_id": intent_id,
            "submitted_at": now,
        }

        for key in keys:
            self._pending_orders[key] = record

        # Keep the fast in-memory correlation indices in sync with the durable
        # index so that HTTP fills arriving after a restart resolve by order_id.
        if order_id and intent_id:
            self._intents_by_order_id[order_id] = intent_id
        if client_order_id and intent_id:
            self._intents_by_client_order_id[client_order_id] = intent_id
        if client_order_ids and intent_id:
            for _coid in client_order_ids:
                if _coid:
                    self._intents_by_client_order_id[_coid] = intent_id

        # Update the durable lightweight record as soon as the exchange order_id
        # is known, so a new process loading this index can resolve HTTP fills.
        if order_id and intent_id:
            _canonical_coid = client_order_id or (client_order_ids[0] if client_order_ids else None)
            _client_tag = None
            if _canonical_coid:
                _client_tag = self._durable_intent_index.get(intent_id, {}).get("client_tag") or _canonical_coid
            _existing = self._intents.get(intent_id)
            if _existing is not None:
                _existing.order_id = order_id
                if _canonical_coid and not _existing.client_order_id:
                    _existing.client_order_id = _canonical_coid
                if _existing.status == "pending":
                    _existing.status = "submitted"
                _existing.last_update = datetime.now(timezone.utc)
                self._durable_intent_index[intent_id] = _intent_to_durable(_existing)
                self._persist_durable_intent_index()
            else:
                _durable = self._durable_intent_index.get(intent_id)
                if _durable is not None:
                    _durable["order_id"] = order_id
                    if _canonical_coid and not _durable.get("client_order_id"):
                        _durable["client_order_id"] = _canonical_coid
                    if _client_tag and not _durable.get("client_tag"):
                        _durable["client_tag"] = _client_tag
                    if _durable.get("status") == "pending":
                        _durable["status"] = "submitted"
                    _durable["last_update"] = datetime.now(timezone.utc).isoformat()
                    self._durable_intent_index[intent_id] = _durable
                    self._persist_durable_intent_index()

        self._prune_pending_orders()

    def _prune_pending_orders(self) -> None:
        now = time.time()
        cutoff = now - self._pending_order_ttl_seconds
        stale = [k for k, v in self._pending_orders.items() if v["submitted_at"] < cutoff]
        for k in stale:
            del self._pending_orders[k]

    def lookup_pending_order(
        self,
        *,
        client_order_id: Optional[str] = None,
        order_id: Optional[str] = None,
        lookback_seconds: float = 30.0,
    ) -> bool:
        """Return True if the identifiers match a recently submitted intent."""
        self._prune_pending_orders()
        now = time.time()
        cutoff = now - lookback_seconds

        for key in (client_order_id, order_id):
            if not key:
                continue
            record = self._pending_orders.get(key)
            if record and record["submitted_at"] >= cutoff:
                return True
        return False

    def _recover_client_order_id_for_order_id(
        self, order_id: Optional[str]
    ) -> Optional[str]:
        """Recover client_order_id from order_id using the most durable sources.

        Order of authority:
          1. ``position_cache`` mapping, which is updated on every successful ack.
          2. Durable ``exit_order_attempts`` table, which is updated by
             reconciliation for route-timeout cases where the ack never reached
             the router but the exchange accepted the order.
        """
        if not order_id:
            return None
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            cache = get_position_cache()
            if cache is not None:
                _coid = cache.get_client_tag_for_order_id(order_id)
                if _coid:
                    return _coid
        except Exception:
            pass

        try:
            from merid.event_venues.kalshi.order_attempt_store import OrderAttemptStore
            attempt = OrderAttemptStore().get_exit_attempt_by_exchange_order_id(order_id)
            if attempt is not None:
                return attempt.client_order_id
        except Exception:
            pass

        return None

    def _resolve_intent_from_pending_order(
        self,
        key: Optional[str],
        lookback_seconds: float = 30.0,
    ) -> Optional[str]:
        """Return the intent_id for a recently-submitted pending order, if any."""
        if not key:
            return None
        record = self._pending_orders.get(key)
        if not record:
            return None
        now = time.time()
        if record["submitted_at"] < now - lookback_seconds:
            return None
        return record.get("intent_id")

    def lookup(
        self,
        *,
        client_order_id: Optional[str] = None,
        order_id: Optional[str] = None,
        lookback_seconds: float = 30.0,
    ) -> bool:
        """Circuit-breaker compatible lookup (bool result)."""
        # If only order_id is present, try to recover the client_order_id from
        # the position_cache mapping before we fall through to pending orders.
        if order_id and not client_order_id:
            client_order_id = self._recover_client_order_id_for_order_id(order_id)

        # First try durable intent indices.
        if client_order_id and client_order_id in self._intents_by_client_order_id:
            return True
        if order_id and order_id in self._intents_by_order_id:
            return True
        if client_order_id and client_order_id in self._intents:
            return True

        # Then check recently submitted but not-yet-persisted orders.
        if self.lookup_pending_order(
            client_order_id=client_order_id,
            order_id=order_id,
            lookback_seconds=lookback_seconds,
        ):
            return True

        # Final fallback: resolve an intent_id from a pending-order record and
        # verify it exists in the durable intent store.  This catches the race
        # where the HTTP fill arrives before the order_id->intent_id index is
        # populated, but the client_tag was pre-registered as a pending order.
        for key in (client_order_id, order_id):
            if not key:
                continue
            resolved_intent_id = self._resolve_intent_from_pending_order(key, lookback_seconds)
            if resolved_intent_id and (
                resolved_intent_id in self._intents
                or resolved_intent_id in self._durable_intent_index
            ):
                return True
        return False

    async def _maybe_halt_on_unmatched_fill(
        self,
        *,
        fill: KalshiFill,
        source: str,
    ) -> None:
        """Halt trading if a live, unmatched fill cannot be resolved to an intent.

        WebSocket fills are authoritative live events.  HTTP fills are only
        considered live when they are newer than the persisted per-source
        watermark.  This prevents 7-day backfills and CSV exports from tripping
        the breaker while still catching newly observed, unlinked fills.

        Before asking the breaker to halt, perform a bounded exchange lookaside
        for HTTP fills that have an ``order_id`` but no ``client_order_id``.  This
        heals the common race where a create-order ack is lost but the order was
        accepted and filled.
        """
        if fill.fill_id in self._fills:
            logger.debug(
                "[UNMATCHED-FILL-SKIP] fill_id=%s already in ledger; not calling breaker",
                fill.fill_id,
            )
            return

        # AGENTS invariant: try an exchange lookaside before failing closed on a
        # fill that has an exchange order_id but a missing local client_order_id.
        if not fill.client_order_id and fill.order_id:
            await self._resolve_intent_for_unmatched_fill_via_exchange(fill)
            self._maybe_reclassify_unmatched(fill)

        if not fill.unmatched:
            logger.info(
                "[UNMATCHED-FILL-RESOLVED] fill_id=%s resolved via exchange lookaside; "
                "not calling breaker",
                fill.fill_id,
            )
            return

        from merid.governance.trading_circuit_breaker import get_trading_circuit_breaker

        get_trading_circuit_breaker().require_live_fill_identity(
            KalshiFill(
                fill_id=str(fill.fill_id) if fill.fill_id else "",
                market_ticker=fill.market_ticker,
                client_order_id=fill.client_order_id,
                order_id=fill.order_id,
                created_time=fill.created_time,
                ingested_at=datetime.now(timezone.utc),
                ingestion_source=source,
            ),
            intent_lookup=self,
        )

    def _parse_fill(self, raw: Dict[str, Any], source: str) -> KalshiFill:
        """Parse raw fill dict from Kalshi into KalshiFill model."""
        # 2026-08-13: Initialize unmatched state; it may be set later if the fill
        # lacks correlation IDs, usable execution facts, or the canonicalization
        # cannot be derived from the raw exchange report.
        is_unmatched = False
        unmatched_reason: Optional[str] = None

        # Handle both HTTP and WS formats
        fill_id = raw.get("fill_id") or raw.get("trade_id") or raw.get("id")
        derived_id_flag = False
        if not fill_id:
            # Generate deterministic ID from content for safety.  The source is
            # part of the hash material so identical payloads arriving through
            # different lanes do not alias onto one derived id.
            _derived_material = {"_ingestion_source": source, **raw}
            fill_id = f"derived_{int(hashlib.sha256(json.dumps(_derived_material, sort_keys=True, default=_json_default).encode()).hexdigest()[:8], 16)}"
            derived_id_flag = True
            # BUG-FIX: Removed nested 'import os' - os is already imported at module level
            strict_mode = os.environ.get("MERID_STRICT_FILL_ID", "").strip() == "1"

            # Log at DEBUG for non-strict, WARNING for strict - and throttle to every 100th
            ticker = raw.get("market_ticker") or raw.get("ticker")
            if not ticker:
                # Critical: fill without market identifier - always log this
                logger.warning(f"Fill missing BOTH ID and ticker from source='{source}' - potential data integrity issue")

            # Use periodic logging to avoid spam (log every 100th derived fill)
            self._derived_fill_counter = getattr(self, '_derived_fill_counter', 0) + 1
            if self._derived_fill_counter % 100 == 1:
                log_fn = logger.warning if strict_mode else logger.debug
                log_fn(f"Fill missing ID from source='{source}', derived: {fill_id} (ticker={ticker}, action={raw.get('action')}) [showing 1/100]")

        # Parse timestamp
        ts_str = raw.get("created_time") or raw.get("created_at") or raw.get("timestamp")
        created_time = datetime.now(timezone.utc)
        if ts_str:
            try:
                if isinstance(ts_str, numbers.Real) and not isinstance(ts_str, bool):
                    created_time = datetime.fromtimestamp(float(ts_str), tz=timezone.utc)
                elif isinstance(ts_str, str):
                    created_time = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            except Exception as e:
                logger.debug(f"Timestamp parse failed: {e}")

        # Parse price - handle both cents and dollars
        # NEW API FORMAT: yes_price_dollars, no_price_dollars (strings) - these are in dollars already
        yes_dollars_explicit = raw.get("yes_price_dollars") is not None
        no_dollars_explicit = raw.get("no_price_dollars") is not None
        yes_price = raw.get("yes_price_dollars") or raw.get("yes_price")
        no_price = raw.get("no_price_dollars") or raw.get("no_price")
        price = raw.get("price")

        def normalize_price(p) -> Optional[Decimal]:
            if p is None:
                return None
            try:
                if isinstance(p, Decimal):
                    d = p
                elif isinstance(p, str):
                    d = Decimal(p)
                elif isinstance(p, (int, float)):
                    d = Decimal(str(p))
                else:
                    return None
            except Exception:
                return None

            # String inputs that include a decimal point are the new
            # *_dollars fields and should be preserved exactly.
            if isinstance(p, str) and "." in p:
                return d

            # Integer-like or whole-number values in [1, 100] are old-format
            # cents.  Values above 100 or below 1 are dollars (or zero).
            if d >= 1 and d <= 100:
                return d / Decimal("100")
            if d > 100:
                return d / Decimal("100")
            return d

        yes_price_dollars = normalize_price(yes_price) if yes_price else None
        no_price_dollars = normalize_price(no_price) if no_price else None

        if (
            yes_price_dollars is not None
            and no_price_dollars is None
            and yes_dollars_explicit
        ):
            no_price_dollars = Decimal("1") - yes_price_dollars
        elif (
            no_price_dollars is not None
            and yes_price_dollars is None
            and no_dollars_explicit
        ):
            yes_price_dollars = Decimal("1") - no_price_dollars

        # CRITICAL FIX (2026-09-01): Kalshi's ``outcome_side`` is the market/book
        # side of the matched order, not the user's held side.  The user's held
        # side is ``side`` (legacy) or ``purchased_side`` (WS) when available, or
        # derived from ``outcome_side`` + ``action`` using the V2 equivalence table.
        # Reference: https://docs.kalshi.com/getting_started/order_direction
        client_order_id = raw.get("client_order_id")
        order_id = raw.get("order_id")

        # Kalshi's HTTP /portfolio/fills frequently omits client_order_id.  The
        # order_router registers the exchange order_id -> client_tag mapping with
        # position_cache as soon as the order_id is known, so we can recover the
        # idempotency key and link the fill to its intent before the breaker runs.
        if not client_order_id and order_id:
            recovered_client_order_id = self._recover_client_order_id_for_order_id(order_id)
            if recovered_client_order_id:
                client_order_id = recovered_client_order_id

        # Durable intent correlation: resolve in order of authority.
        #   1. order_id (the exchange's canonical order identifier)
        #   2. client_order_id (the idempotency key we placed on the wire)
        #   3. client_order_id as an old-style intent_id
        # If none resolve, the fill is canonicalized by its raw fields but flagged
        # UNMATCHED so no lifecycle/bracket policy is attached to an unrelated intent.
        resolved_intent_id: Optional[str] = None
        if order_id and order_id in self._intents_by_order_id:
            resolved_intent_id = self._intents_by_order_id[order_id]
        if not resolved_intent_id and client_order_id and client_order_id in self._intents_by_client_order_id:
            resolved_intent_id = self._intents_by_client_order_id[client_order_id]
        if not resolved_intent_id and client_order_id and client_order_id in self._intents:
            resolved_intent_id = client_order_id
        # Fallback: the HTTP fill may have raced ahead of the durable intent
        # indices.  The pending-order registry is keyed by client_order_id,
        # client_tag, and order_id, and is populated before submission.
        if not resolved_intent_id:
            for key in (order_id, client_order_id):
                if key:
                    resolved_intent_id = self._resolve_intent_from_pending_order(key)
                    if resolved_intent_id:
                        break

        # Prefer the resolved intent for canonical side/action, but keep the
        # original/recovered client_order_id for the KalshiFill record.
        resolved_client_order_id = client_order_id
        if resolved_intent_id:
            resolved_client_order_id = resolved_intent_id

        # ------------------------------------------------------------------
        # CANONICAL SIDE / ACTION / PRICE DERIVATION (2026-08-30)
        # ------------------------------------------------------------------
        # Kalshi V2+ reports the trade from the book's perspective: `outcome_side`
        # is the contract on the book that was traded, `book_side` is bid/ask, and
        # `action` is the taker's action on that contract.  The user's own contract
        # is in `side` (or `purchased_side`).  When the two contract sides differ,
        # the reported action is on the *other* leg, so we flip it to obtain the
        # user's action on their own contract:
        #
        #   raw: outcome_side=yes, side=no, book_side=bid, action=sell
        #   user: BUY_NO (side=no, action=buy)
        #
        # Legacy payloads may only have side+action; we use those directly.

        # 1. Capture raw fields.
        _raw_traded_side = (raw.get("side") or raw.get("purchased_side") or "").lower()
        if _raw_traded_side not in ("yes", "no"):
            _raw_traded_side = None

        _raw_action = ""
        if isinstance(raw.get("msg"), dict):
            _raw_action = raw["msg"].get("action", "")
        _raw_action = _raw_action or raw.get("action") or raw.get("taker_action") or ""
        _raw_action = _raw_action.lower() if isinstance(_raw_action, str) else ""
        _raw_action = _raw_action if _raw_action in ("buy", "sell") else None

        _market_outcome_side = (raw.get("outcome_side") or raw.get("intent_side") or "").lower()
        _book_side = (raw.get("book_side") or "").lower()
        _ticker_for_identity = (raw.get("market_ticker") or raw.get("ticker") or "").upper()

        # 2. The market's reported traded outcome side is the canonical traded side.
        #    In V2, ``outcome_side`` / ``book_side`` (bid=yes, ask=no) describe the
        #    contract that changed hands; the user's own ``side``/``purchased_side``
        #    may differ when the fill is a cross-leg form (SELL_NO/SELL_YES).
        if _market_outcome_side not in ("yes", "no") and _book_side in ("bid", "ask"):
            _market_outcome_side = "yes" if _book_side == "bid" else "no"

        # 2026-09-01: derive the user s held side and action from the strongest
        # available source.  In V2 ``outcome_side`` is the market/book side of the
        # matched order; the user's held side is ``outcome_side`` for a BUY and
        # the OPPOSITE for a SELL.  Legacy ``side`` + ``action`` are trusted
        # directly because they already describe the user's contract.
        def _opposite_outcome(side: Optional[str]) -> Optional[str]:
            if side == "yes":
                return "no"
            if side == "no":
                return "yes"
            return None

        _execution_outcome_side: Optional[str] = None
        _execution_action: Optional[str] = None
        # 2026-10-19: tracks whether the action came from the explicit action
        # field (trusted) or from a side-agreement/default heuristic (must be
        # re-validated against a live position before it can mutate exposure).
        _action_was_inferred = False
        _v2_pair_inconsistent = False

        if _market_outcome_side in ("yes", "no") and _book_side in ("bid", "ask"):
            # Canonical Kalshi V2 direction (docs.kalshi.com/getting_started/
            # order_direction): ``outcome_side`` is the outcome the fill
            # positioned the *user* for (buy-yes/sell-no -> yes; buy-no/sell-yes
            # -> no) and ``book_side`` is the same bit (bid=yes, ask=no).  The
            # deprecated ``action`` is the book action on the YES book, so the
            # coherent (action, leg) pair places ``outcome_side`` on the BUY
            # side and the opposite leg on the SELL side:
            #   outcome_side=no, action=sell -> SELL_YES (long-NO exposure)
            #   outcome_side=no, action=buy  -> BUY_NO
            #   outcome_side=yes, action=buy -> BUY_YES
            #   outcome_side=yes, action=sell -> SELL_NO
            # 2026-11-01: the previous model treated ``outcome_side`` as the
            # book contract and flipped/kept the deprecated ``side`` field,
            # which sign-flipped sell-form V2 fills (e.g. a maker buy_no resting
            # on the YES ask reported as side=no/action=sell canonicalized to
            # +YES instead of -YES).
            if (_book_side == "bid") != (_market_outcome_side == "yes"):
                # Internally inconsistent V2 report: bid<=>yes, ask<=>no must
                # hold.  Fail closed rather than guess the exposure direction —
                # and do NOT let the legacy fallback below resurrect a
                # direction from the deprecated ``side`` field.
                _v2_pair_inconsistent = True
                _execution_outcome_side = None
                _execution_action = None
                logger.warning(
                    "[FILL-SIDE-CANONICALIZATION] fill_id=%s market=%s - "
                    "inconsistent V2 direction: outcome_side=%s book_side=%s "
                    "(bid<=>yes, ask<=>no must hold); quarantining.",
                    fill_id, _ticker_for_identity or "",
                    _market_outcome_side, _book_side,
                )
            elif _raw_action in ("buy", "sell"):
                _execution_action = _raw_action
                _execution_outcome_side = (
                    _market_outcome_side
                    if _raw_action == "buy"
                    else _opposite_outcome(_market_outcome_side)
                )
            else:
                # Deprecated ``action`` absent: the canonical delta form
                # (buy, outcome_side) reproduces the exact signed exposure.
                _execution_action = "buy"
                _execution_outcome_side = _market_outcome_side
                _action_was_inferred = True
        elif _raw_traded_side and _raw_action:
            # The explicit user-side payload (side / purchased_side) tells us
            # which contract the user traded.  When the exchange's
            # ``outcome_side`` (the book/matched contract) differs from the
            # user's side, the reported ``action`` is on the book side and must
            # be flipped to obtain the user's action on their own contract:
            #   raw: outcome_side=yes, side=no, action=sell  -> user: BUY_NO
            #   raw: outcome_side=no,  side=no, action=sell  -> user: SELL_NO
            _execution_outcome_side = _raw_traded_side
            _execution_action = _raw_action
            if _market_outcome_side and _market_outcome_side != _raw_traded_side:
                _execution_action = "buy" if _raw_action == "sell" else "sell"
        elif _raw_traded_side and _market_outcome_side:
            # User side is known but action is missing; infer action from whether
            # the market side agrees (buy) or opposes (sell) the user's side.
            _execution_outcome_side = _raw_traded_side
            _execution_action = "buy" if _market_outcome_side == _raw_traded_side else "sell"
            _action_was_inferred = True
        elif _market_outcome_side and _raw_action:
            # V2 payload with market side and action.  The executed contract is
            # ``outcome_side`` and the action is the taker's action on that
            # contract (BUY_YES / SELL_YES / BUY_NO / SELL_NO).
            _execution_action = _raw_action
            _execution_outcome_side = _market_outcome_side
        elif _market_outcome_side:
            # Only the market side is known; default to a buy and warn.
            _execution_outcome_side = _market_outcome_side
            _execution_action = "buy"
            _action_was_inferred = True
            logger.warning(
                "[FILL-SIDE-CANONICALIZATION] fill_id=%s market=%s - "
                "Only outcome_side/book_side present; defaulting to BUY %s. "
                "Verify with exchange trade log.",
                fill_id, _ticker_for_identity or "", _execution_outcome_side,
            )

        if _execution_outcome_side is None and not _v2_pair_inconsistent:
            # Legacy fallback: use raw side/action directly.
            _execution_outcome_side = _raw_traded_side
            _execution_action = _execution_action or _raw_action

        # 2. Resolve the agent's intent and keep its original target side/action.
        _intent_target_side: Optional[str] = None
        _intent_action: Optional[str] = None
        _intent_yes_delta_cc: Optional[int] = None
        _execution_yes_delta_cc: Optional[int] = None
        intent: Optional[Any] = None
        if resolved_intent_id:
            intent = _intent_or_durable(self, resolved_intent_id)
            if intent:
                # intent.side is either a Kalshi order form (BUY_YES / SELL_YES /
                # BUY_NO / SELL_NO) or a plain outcome side.  We capture the
                # expected execution outcome side and action for audit and mismatch
                # alerting.  The intent is *never* used to override the exchange's
                # execution-side; it only tells us what side the agent expected to
                # trade so we can detect order-routing or reporting inversions.
                # Derive the user-side action/outcome from the immutable wire
                # form whenever it was captured; fall back to the (action, side)
                # fields.  We do NOT trust `side` alone for SELL_NO/SELL_YES.
                _original_side = (getattr(intent, "original_side", None) or "").strip()
                if _original_side:
                    try:
                        _intent_target_side, _intent_action = parse_kalshi_side(_original_side)
                    except Exception:
                        # CRITICAL FIX (2026-09-21): no "yes" default — a missing intent
                        # side must resolve to None via the sanitizer below, not a
                        # fabricated YES direction.
                        _intent_target_side = (getattr(intent, "side", "") or "").lower()
                        _intent_action = (getattr(intent, "action", "") or "").lower()
                else:
                    _intent_target_side = (getattr(intent, "side", "") or "").lower()
                    _intent_action = (getattr(intent, "original_action", None) or getattr(intent, "action", "") or "").lower()

                if _intent_target_side not in ("yes", "no"):
                    _intent_target_side = "yes" if "yes" in _intent_target_side else "no" if "no" in _intent_target_side else None
                if _intent_action not in ("buy", "sell"):
                    _intent_action = None

                logger.debug(
                    "[FILL-INTENT-DERIVATION] fill_id=%s client_order_id=%s order_id=%s | "
                    "intent_action=%s intent_target_side=%s from original_side=%s",
                    fill_id, client_order_id, order_id,
                    _intent_action, _intent_target_side, _original_side
                )

        # 2a. Authoritative entry/exit classification from the originating intent.
        #     This is needed before the canonical action is chosen.
        fill_is_exit: Optional[bool] = None
        fill_reduce_only = False
        fill_entry_or_exit: Optional[str] = None
        if resolved_intent_id:
            _intent_for_exit = _intent_or_durable(self, resolved_intent_id)
            if _intent_for_exit and getattr(_intent_for_exit, "entry_or_exit", None):
                fill_entry_or_exit = _intent_for_exit.entry_or_exit
                fill_reduce_only = bool(getattr(_intent_for_exit, "reduce_only", False))
                if fill_reduce_only or fill_entry_or_exit == "exit":
                    fill_is_exit = True
                else:
                    fill_is_exit = False
            else:
                # Correlated intent exists but was recorded before the direction
                # contract was enforced. We cannot safely classify this fill.
                fill_entry_or_exit = None
                fill_reduce_only = False
                fill_is_exit = None

        # 3. Choose the canonical side.  Exchange `outcome_side` wins when present;
        #    the intent is used only for mismatch alerting.
        _canonical_side: Optional[str] = _execution_outcome_side if _execution_outcome_side in ("yes", "no") else None
        if _canonical_side is None:
            is_unmatched = True
            if not unmatched_reason:
                unmatched_reason = "unresolvable_side"
            logger.warning(
                "[FILL-SIDE-CANONICALIZATION] fill_id=%s | Unresolvable execution side; canonicalization_state=UNTRUSTED_RAW",
                fill_id
            )

        # 4. Detect side-inversion between intent and exchange execution.
        #    The actual conflict check is performed after we have parsed the
        #    execution action and quantity, because V2 may report the economic
        #    counterparty form (e.g. SELL_YES for a BUY_NO) with a different
        #    outcome_side but the same signed-YES exposure.
        _side_conflict = False
        _side_conflict_reason: Optional[str] = None

        # 5. The user-side _execution_action was already derived above.  The
        #    intent is only used to fill a missing value, never to override an
        #    explicit exchange report.
        if _execution_action is None and _intent_action in ("buy", "sell"):
            _execution_action = _intent_action

        # If we only have a generic price, assign it to the market/book side
        # (outcome_side) first.  For V2 fills the explicit yes/no legs are both
        # present and this path is skipped.  For legacy/WS payloads where the
        # market side is not known, the generic price is in the user's own side.
        _price_side = _market_outcome_side if _market_outcome_side in ("yes", "no") else _execution_outcome_side
        if price and not yes_price_dollars and not no_price_dollars:
            if _price_side == "yes":
                yes_price_dollars = normalize_price(price)
            elif _price_side == "no":
                no_price_dollars = normalize_price(price)

        # 2026-09-02: Do not derive the opposite leg from a single generic
        # price.  Only the execution side is tagged; the held-side price must be
        # an explicit exchange field.

        # Parse fee.  Kalshi V2 ``fee_cost`` / ``fee_paid`` are dollars and are
        # used exactly as Decimal; only the legacy ``fee`` key may be
        # cent-denominated and gets the >1 heuristic conversion.
        if raw.get("fee") is not None:
            try:
                fee_decimal = Decimal(str(raw.get("fee")))
                if fee_decimal > 1:  # Legacy cent-denominated payloads
                    fee_decimal = fee_decimal / 100
            except Exception:
                fee_decimal = Decimal("0")
        else:
            fee_raw = raw.get("fee_cost") if raw.get("fee_cost") is not None else raw.get("fee_paid")
            try:
                fee_decimal = Decimal(str(fee_raw)) if fee_raw is not None else Decimal("0")
            except Exception:
                fee_decimal = Decimal("0")

        # 6. Parse count first so we can compute signed-YES deltas before
        #    choosing the canonical action.
        _count_raw = raw.get("count_fp")  # Check new format first
        if _count_raw is None:
            _count_raw = raw.get("count")
        if _count_raw is None:
            _count_raw = raw.get("contracts")
        if _count_raw is None:
            _count_raw = raw.get("size")
        if _count_raw is None:
            _count_raw = raw.get("filled_count")
        if _count_raw is None:
            _count_raw = raw.get("quantity")
        if _count_raw is None:
            _count_raw = raw.get("amount")
        if _count_raw is not None:
            try:
                _count_fp = Decimal(str(_count_raw))
                _quantity_cc = int(_count_fp * Decimal("100"))
            except Exception:
                _count_fp = Decimal("0")
                _quantity_cc = 0
        else:
            _count_fp = Decimal("0")
            _quantity_cc = 0

        # CRITICAL FIX (2026-08-18): WebSocket fills sometimes omit the action
        # field.  When we have no correlated intent and no existing position for
        # the ticker, a positive-count fill on a valid side can only be an
        # opening buy (it cannot be a reduce-only close with no prior position).
        # Infer ``buy`` so the fill is not quarantined; record the metric.
        #
        # 2026-10-19 hardening: "no prior position" must be proven against the
        # position cache, not just the ledger — after a restart with a live
        # exchange position and a cold ledger, a close could otherwise be
        # mis-recorded as an opening buy (phantom-direction).  The same risk
        # applies to actions set by the side-agreement/default heuristics above
        # (``_action_was_inferred``) — an inferred direction against a live or
        # previously-filled position is unresolvable and must quarantine rather
        # than guess.  When the cache shows a position, clear the inferred
        # action (or leave the missing one unset) -> quarantine path.
        if (
            _execution_outcome_side in ("yes", "no")
            and _quantity_cc > 0
            and not resolved_intent_id
            and (_execution_action is None or _action_was_inferred)
        ):
            existing_fills = self._fills_by_market.get(_ticker_for_identity, [])
            _has_position = False
            try:
                # Consult the live singleton only — instantiating a cache
                # inside fill parsing would create durable state (and in
                # tests pollute data/) purely to answer a lookup.  In
                # production the cache is created at startup preflight, so
                # a missing instance means no position info is available.
                from merid.event_venues.kalshi import position_cache as _pc_mod
                _cache = _pc_mod._position_cache_instance
                if _cache is not None:
                    _pos = _cache.get_position(_ticker_for_identity)
                    _has_position = bool(
                        _pos is not None
                        and int(getattr(_pos, "quantity_cc", 0) or
                                getattr(_pos, "size_cc", 0) or 0) != 0
                    )
            except Exception:
                _has_position = False
            if not existing_fills and not _has_position:
                if _execution_action is None:
                    _execution_action = "buy"
                    try:
                        from merid.event_venues.kalshi.kalshi_ledger_metrics import inc_fills_missing_action
                        inc_fills_missing_action()
                    except Exception:
                        pass
                # else: keep the heuristic inference — a flat book makes the
                # fill an opening by exhaustion, and the heuristic direction
                # is the best available reading of the wire form.
            elif _action_was_inferred:
                logger.warning(
                    "[FILL-ACTION-UNRESOLVED] fill_id=%s ticker=%s - "
                    "inferred action cannot be trusted against existing "
                    "fills/position; leaving action unresolved for quarantine",
                    fill_id, _ticker_for_identity or "",
                )
                _execution_action = None

        # 7. Compute signed-YES deltas for intent and execution.
        # Both the intent and the execution are now canonicalized to the user's
        # contract side and action, so the signed-YES delta is yes_delta(...).
        if _intent_action in ("buy", "sell") and _intent_target_side in ("yes", "no") and _quantity_cc:
            try:
                _intent_yes_delta_cc = yes_delta(_intent_action, _intent_target_side, _quantity_cc)
            except Exception:
                _intent_yes_delta_cc = None

        if _execution_action in ("buy", "sell") and _execution_outcome_side in ("yes", "no") and _quantity_cc:
            try:
                _execution_yes_delta_cc = yes_delta(_execution_action, _execution_outcome_side, _quantity_cc)
            except Exception:
                _execution_yes_delta_cc = None

        # 7a-pre. Counterparty/book-form fill detection.
        #   A single Kalshi order fills in one direction only.  The exchange
        #   may report the same trade in different forms on different
        #   endpoints — e.g. WS reports "sell yes@30" while REST reports
        #   "sell no@70" (book-side encoding: ask->no) for what was an
        #   ask-side BUY_NO entry.  When the execution form's signed-YES
        #   delta disagrees with the recorded intent's, the report is in
        #   counterparty/book form: the canonical position effect and the
        #   signed proceeds must follow the user's intent, not the reported
        #   action.  This check fires on ACTION mismatch even when the
        #   outcome-side labels agree (the 2026-09-24 phantom-position case:
        #   "sell no" on a "buy no" intent canonicalized to +qty instead of
        #   -qty and opened a phantom position on restart).
        _counterparty_form = False
        if (
            _intent_action in ("buy", "sell")
            and _intent_target_side in ("yes", "no")
            and _intent_yes_delta_cc is not None
            and _execution_yes_delta_cc is not None
            and _execution_yes_delta_cc != _intent_yes_delta_cc
        ):
            _counterparty_form = True
            logger.warning(
                "[FILL-COUNTERPARTY-FORM] fill_id=%s order_id=%s ticker=%s | "
                "execution=%s/%s delta=%s != intent=%s/%s delta=%s - "
                "canonicalizing through recorded intent (book/maker-form report)",
                fill_id, order_id, _ticker_for_identity,
                _execution_action, _execution_outcome_side, _execution_yes_delta_cc,
                _intent_action, _intent_target_side, _intent_yes_delta_cc,
            )

        # 7a. Side-conflict detection.
        #     A side *label* conflict is when the exchange's outcome_side does
        #     not match the user's recorded intent target side.  The economic
        #     counterparty form (e.g. SELL_YES for a BUY_NO) has a different
        #     label but the same signed-YES exposure; that is a warning, not a
        #     quarantine.  We quarantine only when the exposure direction also
        #     diverges, which means the fill cannot safely be applied to a
        #     position by ticker alone.
        _side_conflict = False
        _side_conflict_reason: Optional[str] = None
        if _execution_outcome_side and _intent_target_side and _execution_outcome_side != _intent_target_side:
            _side_conflict = True
            _side_conflict_reason = (
                f"execution_outcome_side={_execution_outcome_side} != intent_target_side={_intent_target_side}"
            )

        _exposure_mismatch = False
        if _execution_yes_delta_cc is not None and _intent_yes_delta_cc is not None:
            # 2026-11-01: compare the signed-YES exposure whenever both deltas
            # are known — not only under a label conflict.  A coherent V2
            # report can carry a matching side label with an opposite exposure
            # direction (e.g. BUY_YES intent vs an outcome_side=no/ask/sell
            # report whose coherent pair is sell/yes): the label check alone
            # misses that real inversion.
            _exposure_mismatch = _execution_yes_delta_cc != _intent_yes_delta_cc
        elif _side_conflict:
            # Cannot compare exposure; assume the worst.
            _exposure_mismatch = True

        if _side_conflict:
            _immutable_identity = (
                f"ticker={_ticker_for_identity}:action={_execution_action}:outcome_side={_execution_outcome_side}:"
                f"client_order_id={client_order_id}:exchange_order_id={order_id}:fill_id={fill_id}"
            )
            if _exposure_mismatch:
                logger.critical(
                    "[FILL-SIDE-CONFLICT] %s | %s - "
                    "Exchange outcome side differs from intent target side AND the signed-YES exposure diverges.",
                    _immutable_identity, _side_conflict_reason
                )
            else:
                # 2026-08-19: Text-only side-form mismatch with matching exposure is
                # a counterparty/reporting artifact, not a dangerous fill.  Log at
                # INFO for forensic traceability instead of CRITICAL.
                logger.info(
                    "[FILL-SIDE-FORM-MATCH] %s | %s - "
                    "Exchange outcome side differs from intent target side but the canonical "
                    "signed-YES exposure matches; treating as a counterparty-form/reporting "
                    "artifact, not a conflict.",
                    _immutable_identity, _side_conflict_reason
                )

        # 8/9. Derive the canonical position effect from execution facts only.
        #      The canonical side and action are the exchange's reported
        #      ``outcome_side`` and order ``action``; the intent is used only
        #      for the mismatch check recorded in ``side_conflict``.
        _yes_cents = _safe_price_to_cents(yes_price_dollars)
        _no_cents = _safe_price_to_cents(no_price_dollars)

        if _execution_outcome_side:
            _execution_price_cents = _yes_cents if _execution_outcome_side == "yes" else _no_cents
        else:
            _execution_price_cents = None

        # For counterparty-form reports, the user's canonical side/action comes
        # from the recorded intent; the held-side leg price follows it.
        _effect_side = _execution_outcome_side
        _effect_action = _execution_action
        _effect_price_cents = _execution_price_cents
        if _counterparty_form:
            _effect_side = _intent_target_side
            _effect_action = _intent_action
            _effect_price_cents = _yes_cents if _intent_target_side == "yes" else _no_cents

        _effect = derive_position_effect(
            execution_outcome_side=_effect_side,
            execution_action=_effect_action,
            execution_price_cents=_effect_price_cents,
            yes_price_cents=_yes_cents,
            no_price_cents=_no_cents,
            quantity_cc=_quantity_cc,
            is_exit=fill_is_exit,
        )

        _action = _effect["canonical_position_action"]
        _canonical_side = _effect["canonical_position_side"]
        _canonical_leg_price_cents = _effect["canonical_leg_price_cents"]
        _canonical_yes_delta_cc = _effect["canonical_yes_delta_cc"]
        _canonicalization_state = _effect["canonicalization_state"]

        # An exposure mismatch means the exchange-reported position direction
        # does not match the user's recorded intent.  We must not use the raw
        # report to mutate local positions; quarantine until a human or a REST
        # order/fill reconciliation resolves which side was actually traded.
        if _exposure_mismatch:
            is_unmatched = True
            if not unmatched_reason:
                unmatched_reason = (
                    f"fill_side_conflict:{_side_conflict_reason}"
                    if _side_conflict_reason
                    else "fill_exposure_mismatch"
                )
            _canonicalization_state = "UNTRUSTED_SIDE_CONFLICT"
            _action = None
            _canonical_side = None
            _canonical_leg_price_cents = None
            _canonical_yes_delta_cc = None
            logger.critical(
                "[FILL-SIDE-CONFLICT-QUARANTINE] fill_id=%s client_order_id=%s order_id=%s - "
                "Exposure mismatch with resolved intent; canonical fields cleared.",
                fill_id, client_order_id, order_id
            )

        if _canonicalization_state not in TRUSTED_CANONICALIZATION_STATES and not _exposure_mismatch:
            is_unmatched = True
            if not unmatched_reason:
                unmatched_reason = "untrusted_position_effect"
            logger.warning(
                "[FILL-CANONICALIZATION-UNTRUSTED] fill_id=%s side=%s action=%s price=%s qty=%s - "
                "Quarantining fill; canonical position effect could not be derived from execution facts.",
                fill_id, _execution_outcome_side, _execution_action, _execution_price_cents, _quantity_cc
            )

        # 2026-08-30: Calculate and assert proceeds_dollars (net cash flow after
        # fees).  Kalshi's book is YES-normalized, so the cash a fill moves
        # depends on what the account held, not just the wire-form action:
        #   sell-form fills CREDIT the leg price only for the portion covered
        #   by a held contract of that side — the uncovered remainder acquires
        #   the complement via pair-mint and PAYS the opposite leg price;
        #   buy-form fills are the mirror image — the portion that nets a held
        #   complement position CREDITS the opposite leg price, and only the
        #   uncovered remainder PAYS the execution leg price.
        # Treating every sell-form fill as +price inverted cash by exactly $1
        # per contract on complement-form entries (2026-09-21 audit); treating
        # every buy-form fill as -price inverted cash by $1 per contract on
        # complement-form exits (2026-09-23 audit, verified vs balance deltas).
        proceeds: Optional[Decimal] = None
        _proceeds_side = _execution_outcome_side or _raw_traded_side
        _proceeds_action = _execution_action
        if _counterparty_form:
            # The signed cash belongs to the user's action, not the
            # counterparty/book form the exchange reported.  A "sell no"
            # report on a BUY_NO intent is the user's NO purchase — priced
            # on the NO leg — not a mint-keep-YES sale.
            _proceeds_side = _intent_target_side
            _proceeds_action = _intent_action
        _proceeds_price = (
            yes_price_dollars if _proceeds_side == "yes" else no_price_dollars
        )
        _opposite_price = (
            no_price_dollars if _proceeds_side == "yes" else yes_price_dollars
        )
        if (
            _count_fp > 0
            and _canonicalization_state in TRUSTED_CANONICALIZATION_STATES
            and _proceeds_price is not None
            and _proceeds_action in ("buy", "sell")
        ):
            _expected_proceeds = self._compute_signed_fill_proceeds(
                _ticker_for_identity,
                execution_action=_proceeds_action,
                proceeds_side=_proceeds_side,
                proceeds_price=_proceeds_price,
                opposite_price=_opposite_price,
                count_fp=_count_fp,
                quantity_cc=_quantity_cc,
                before_time=created_time,
                exclude_fill_id=str(fill_id),
                exclude_order_id=order_id,
                exclude_trade_id=raw.get("trade_id"),
                fee=fee_decimal,
            )

            _raw_proceeds = raw.get("proceeds") or raw.get("proceeds_dollars")
            if _raw_proceeds is not None:
                try:
                    _reported_proceeds = Decimal(str(_raw_proceeds))
                    if abs(_reported_proceeds - _expected_proceeds) > Decimal("0.015"):
                        logger.critical(
                            "[FILL-PROCEEDS-MISMATCH] fill_id=%s reported_proceeds=%s "
                            "expected_proceeds=%s side=%s action=%s price=%s count=%s fee=%s - "
                            "Quarantining; count/price/proceeds are inconsistent.",
                            fill_id,
                            str(_reported_proceeds),
                            str(_expected_proceeds),
                            _execution_outcome_side,
                            _execution_action,
                            str(_proceeds_price),
                            str(_count_fp),
                            str(fee_decimal),
                        )
                        is_unmatched = True
                        if not unmatched_reason:
                            unmatched_reason = "proceeds_price_count_mismatch"
                        _canonicalization_state = "UNTRUSTED_RAW"
                        _action = None
                        _canonical_side = None
                        _canonical_leg_price_cents = None
                        _canonical_yes_delta_cc = None
                    else:
                        proceeds = _reported_proceeds
                except Exception:
                    proceeds = _expected_proceeds
            else:
                proceeds = _expected_proceeds

        # 2026-10-08: Post-fill position reconciliation.  Kalshi reports
        # ``post_position_fp`` on fills; when present, the ledger-derived
        # signed-YES exposure (prior fills + this fill's canonical delta) must
        # equal the venue's post-fill position.  A divergence means the delta
        # interpretation or prior-exposure bookkeeping is wrong — quarantine
        # rather than book a divergent position.
        _post_fp_raw = raw.get("post_position_fp") or raw.get("post_position")
        _post_position_cc: Optional[int] = None
        if _post_fp_raw is not None:
            try:
                _post_position_cc = int(Decimal(str(_post_fp_raw)) * Decimal("100"))
            except Exception:
                _post_position_cc = None
        if (
            _post_position_cc is not None
            and _canonical_yes_delta_cc is not None
            and not is_unmatched
        ):
            try:
                _prior_cc = self._prior_signed_yes_cc(
                    _ticker_for_identity,
                    before_time=created_time,
                    exclude_fill_id=str(fill_id),
                    exclude_order_id=order_id,
                    exclude_trade_id=raw.get("trade_id"),
                )
                _expected_post_cc = _prior_cc + _canonical_yes_delta_cc
                if _expected_post_cc != _post_position_cc:
                    is_unmatched = True
                    if not unmatched_reason:
                        unmatched_reason = (
                            f"post_position_mismatch:ledger={_expected_post_cc}:"
                            f"venue={_post_position_cc}"
                        )
                    _canonicalization_state = "UNTRUSTED_POST_POSITION"
                    _action = None
                    _canonical_side = None
                    _canonical_leg_price_cents = None
                    _canonical_yes_delta_cc = None
                    logger.critical(
                        "[FILL-POST-POSITION-MISMATCH] fill_id=%s ticker=%s "
                        "ledger_post=%dcc venue_post=%dcc - Quarantining; "
                        "exposure interpretation diverged from venue.",
                        fill_id, _ticker_for_identity,
                        _expected_post_cc, _post_position_cc,
                    )
            except Exception as _pp_err:
                logger.warning(
                    "[FILL-POST-POSITION-CHECK] fill_id=%s check failed "
                    "(non-fatal): %s", fill_id, _pp_err,
                )

        # Determine if this is a LIVE trade (real money)
        # This is critical for bankroll reconciliation
        # CRITICAL FIX (2026-07-15): Use VenueGate as canonical source of truth for Kalshi venue mode
        # Previously used trading.trade_mode which is a different enum than merid.prediction.trading_mode
        try:
            from merid.prediction.venue_gate import get_venue_gate
            from merid.prediction.trading_mode import TradingMode
            gate = get_venue_gate()
            is_live_trade = (gate.mode == TradingMode.LIVE)
        except Exception:
            # Fallback: check env var directly
            is_live_trade = os.getenv("MERID_PM_TRADING_MODE", "").lower() == "live" and \
                           os.getenv("MERID_ALLOW_LIVE_TRADES", "").lower() in ("1", "true")

        # LIVE SAFETY: In strict mode, live trades MUST have real Kalshi fill IDs
        strict_mode = os.environ.get("MERID_STRICT_FILL_ID", "").strip() == "1"
        if is_live_trade and derived_id_flag and strict_mode:
            # This should never happen in production - log CRITICAL
            logger.critical(
                f"LIVE TRADE WITH DERIVED ID DETECTED: fill_id={fill_id} ticker={raw.get('market_ticker')} "
                f"source={source} - This indicates a serious data integrity issue!"
            )

        # Canonical ticker is needed for logging and the return object.
        ticker = (raw.get("market_ticker") or raw.get("ticker") or "").upper()

        # AUTHORITATIVE ENTRY/EXIT CLASSIFICATION (CRITICAL 2026-08-09)
        # A fill is an exit if and only if the originating intent says so.
        # A fill is an entry only when the originating intent specifies
        # Mark unmatched fills: no durable correlation or no usable side/action.
        # Preserve any unmatched reason already set by canonicalization failures.
        if not is_unmatched:
            if not resolved_intent_id and not (raw.get("client_order_id") or raw.get("order_id")):
                is_unmatched = True
                unmatched_reason = "no_correlation_ids"
            elif not resolved_intent_id and not (_action and _canonical_side in ("yes", "no")):
                is_unmatched = True
                unmatched_reason = "no_correlation_and_no_canonical_fields"
            elif not resolved_intent_id:
                is_unmatched = True
                unmatched_reason = "no_matching_intent"
            elif fill_is_exit is None:
                # We resolved an intent but it lacks the direction contract metadata.
                # The fill is canonicalized but we must not attach entry/exit policy.
                is_unmatched = True
                unmatched_reason = "intent_missing_entry_or_exit_metadata"

        # Resolve exchange shard index from intent or raw payload.
        _fill_exchange_index = None
        if intent is not None:
            _fill_exchange_index = getattr(intent, "exchange_index", None)
        if _fill_exchange_index is None:
            _fill_exchange_index = raw.get("exchange_index")
        if _fill_exchange_index is not None:
            try:
                _fill_exchange_index = int(_fill_exchange_index)
            except Exception:
                _fill_exchange_index = None

        # Extract asset from ticker (BTC, ETH, SOL, XRP, DOGE)
        asset = None
        if ticker:
            if "KXBTC" in ticker:
                asset = "BTC"
            elif "KXETH" in ticker:
                asset = "ETH"
            elif "KXSOL" in ticker:
                asset = "SOL"
            elif "KXXRP" in ticker:
                asset = "XRP"
            elif "KXDOGE" in ticker:
                asset = "DOGE"

        kalshi_fill = KalshiFill(
            fill_id=str(fill_id),
            trade_id=raw.get("trade_id"),
            order_id=raw.get("order_id"),
            market_id=raw.get("market_id", ""),  # CRITICAL FIX: Add market_id for position cache validation
            market_ticker=ticker,
            exchange_index=_fill_exchange_index,
            # 2026-08-12: `side` and `action` are the user s held outcome side
            # and action (the contract that changed the local position).  The
            # `execution_outcome_side` field below preserves the same meaning.
            # The raw exchange outcome_side/book_side are stored in raw_payload.
            side=_execution_outcome_side or _raw_traded_side or "",
            action=_execution_action,
            count_fp=_count_fp,
            quantity_cc=_quantity_cc,
            post_position_cc=_post_position_cc,
            yes_price_dollars=yes_price_dollars,
            no_price_dollars=no_price_dollars,
            fee_cost=fee_decimal,
            proceeds_dollars=proceeds,
            client_order_id=raw.get("client_order_id") or client_order_id or None,  # Use recovered client_order_id if Kalshi omitted it
            client_tag=_derive_client_tag(raw, client_order_id, intent),
            liquidity_role=_derive_liquidity_role(raw, intent),
            subaccount_number=raw.get("subaccount_number"),
            created_time=created_time,
            idempotency_key=raw.get("idempotency_key"),
            canonical_hash_version=raw.get("canonical_hash_version"),
            hash_preimage=raw.get("hash_preimage"),
            raw_payload=raw if source != "websocket" else None,  # Don't store full WS payload
            ingestion_source=source,
            ingested_at=datetime.now(timezone.utc),
            derived_id=derived_id_flag,  # Track if ID was synthesized
            confirmed_by_rest=(source == "http_poller"),  # HTTP fills are canonical
            decision_trace_id=(
                getattr(intent, "decision_trace_id", None)
                or getattr(intent, "decision_id", None)
                or raw.get("decision_trace_id")
            ),
            is_live=is_live_trade,  # CRITICAL: Track if this was a real money trade
            asset=asset,  # Per-coin slippage tracking
            agent_id=(getattr(intent, "agent_id", None) if intent else raw.get("agent_id")),
            intent_id=resolved_intent_id or raw.get("intent_id"),  # Use durable correlation if available
            unmatched=is_unmatched,
            unmatched_reason=unmatched_reason,
            is_exit=fill_is_exit,
            reduce_only=fill_reduce_only,
            entry_or_exit=fill_entry_or_exit,
            # CRITICAL FIX (2026-08-10): Durable entry-model provenance from resolved intent
            entry_signal_id=(getattr(intent, 'entry_signal_id', None) or getattr(intent, 'client_order_id', None) or raw.get("client_order_id")),
            entry_model=getattr(intent, 'entry_model', None) if intent else None,
            entry_model_version=getattr(intent, 'entry_model_version', None) if intent else None,
            entry_model_probability=getattr(intent, 'entry_model_probability', None) if intent else None,
            entry_market_probability=getattr(intent, 'entry_market_probability', None) if intent else None,
            # 2026-10-19: entry_edge drives the exit envelope's probe arm
            # (entry_edge <= 0 => telemetry/no-edge entry => bank wins at
            # 4c lock instead of 10c).  The normal emit path stamps it as
            # model_prob - price, but the window_quota lane sets p_selected
            # while leaving model_prob unset, so quota fills arrived with
            # entry_edge=None and the probe arm was dead code — observed:
            # KXDOGE15M-26OCT191545-45 quota YES@52c (claimed -8.4c) had its
            # take_profit at bid=59c deferred by the full 10c arm because
            # position.entry_edge was None.  Fallback computes the same
            # gross-edge fraction from p_selected/model_prob - price, then
            # net_edge_pretrade (also fraction units).
            entry_edge=(
                _ie
                if (_ie := (getattr(intent, 'entry_edge', None) if intent else None)) is not None
                else (
                    (float(getattr(intent, 'p_selected', None) or getattr(intent, 'model_prob', None)) - float(intent.price_cents) / 100.0)
                    if (
                        intent is not None
                        and (getattr(intent, 'p_selected', None) or getattr(intent, 'model_prob', None)) is not None
                        and getattr(intent, 'price_cents', None)
                    )
                    else (getattr(intent, 'net_edge_pretrade', None) if intent else None)
                )
            ),
            entry_book_snapshot_id=getattr(intent, 'entry_book_snapshot_id', None) if intent else None,
            entry_execution_mode=getattr(intent, 'entry_execution_mode', None) if intent else None,
            # 2026-08-11: Persist signal economics and settlement telemetry on the fill record.
            all_in_cost_cents=getattr(intent, 'all_in_cost_cents', None) if intent else None,
            ev_net_cents=getattr(intent, 'ev_net_cents', None) if intent else None,
            fee_cents=getattr(intent, 'fee_cents', None) if intent else None,
            slippage_cents=getattr(intent, 'slippage_cents', None) if intent else None,
            time_to_expiry_seconds=getattr(intent, 'time_to_expiry_seconds', None) if intent else None,
            settlement_input_price=getattr(intent, 'settlement_input_price', None) if intent else None,
            cf_rti_basis=getattr(intent, 'cf_rti_basis', None) if intent else None,
            is_counter_trend=bool(getattr(intent, 'is_counter_trend', False)) if intent else False,
            thesis_side=getattr(intent, 'thesis_side', None) if intent else None,
            # 2026-08-12: Canonical execution/exposure audit fields.
            execution_outcome_side=_execution_outcome_side,
            execution_action=_execution_action,
            execution_price_cents=_execution_price_cents,
            canonical_position_side=_canonical_side,
            canonical_position_action=_action,
            canonical_leg_price_cents=_canonical_leg_price_cents,
            canonical_yes_delta_cc=_canonical_yes_delta_cc,
            # 2026-08-13: Schema and canonicalization provenance.
            ledger_schema_version=LEDGER_SCHEMA_VERSION,
            canonicalization_version=CANONICALIZATION_VERSION,
            canonicalization_state=_canonicalization_state,
            intent_target_side=_intent_target_side,
            intent_action=_intent_action,
            intent_yes_delta_cc=_intent_yes_delta_cc,
            execution_yes_delta_cc=_execution_yes_delta_cc,
            side_conflict=_side_conflict,
            side_conflict_reason=_side_conflict_reason,
            exposure_mismatch=_exposure_mismatch,
        )

        # Fee audit: log modeled vs. reported fee for every non-zero fill.
        # This is the shadow comparison that drives whether MIN_FEE_CENTS and
        # the slippage reserve can safely be adjusted in live trading.
        if _count_fp > 0:
            try:
                from config.kalshi_fee_schedule import get_active_fee_schedule
                schedule = get_active_fee_schedule()
                series_multiplier = float(schedule.taker_rate)
            except Exception:
                series_multiplier = 0.07

            fill_price_cents = kalshi_fill.price_cents
            limit_price_cents = getattr(intent, 'price_cents', None) if intent else None
            liquidity_role = kalshi_fill.liquidity_role or (getattr(intent, 'liquidity_role', None) if intent else None) or 'taker'
            # Compare like with like: the venue fill fee is per-fill, so model
            # the same quantity/price/role.  ``intent.fee_cents`` is a
            # per-contract decision-economic input and ``estimated_fee_cents``
            # is a total-order estimate; neither is a valid direct comparator
            # for a partial or multi-fill execution.
            modeled_fee_cents = (
                _compute_modeled_fee_cents(liquidity_role, _count_fp, fill_price_cents)
                if fill_price_cents is not None
                else None
            )
            estimated_order_fee_cents = getattr(intent, 'estimated_fee_cents', None) if intent else None
            reported_fee_cents = float(Decimal(str(fee_decimal or 0)) * Decimal("100"))
            fee_delta_cents = (
                (modeled_fee_cents - reported_fee_cents)
                if modeled_fee_cents is not None
                else None
            )
            # ``kalshi_fill.fee_cents`` is the decision-time per-contract
            # economic input, not the executed fill's total fee.  Keep those
            # schemas separate; the authoritative executed fee is ``fee_cost``.

            logger.info(
                "[FILL-FEE-AUDIT] fill_id=%s ticker=%s order_id=%s side=%s action=%s "
                "contracts=%s limit_price_cents=%s fill_price_cents=%s "
                "modeled_fee_cents=%s reported_exchange_fee_cents=%s fee_delta_cents=%s "
                "estimated_order_fee_cents=%s series_fee_multiplier=%.4f liquidity_role=%s",
                fill_id, ticker, raw.get("order_id"), _canonical_side, _action,
                str(_count_fp),
                limit_price_cents if limit_price_cents is not None else "unknown",
                fill_price_cents,
                f"{modeled_fee_cents:.2f}" if modeled_fee_cents is not None else "unknown",
                reported_fee_cents,
                f"{fee_delta_cents:.4f}" if fee_delta_cents is not None else "unknown",
                (
                    f"{float(estimated_order_fee_cents):.4f}"
                    if estimated_order_fee_cents is not None else "unknown"
                ),
                series_multiplier,
                liquidity_role if liquidity_role is not None else "unknown",
            )

        return kalshi_fill

    def _index_fill(self, fill: KalshiFill) -> None:
        """Add fill to secondary indexes (idempotent: no duplicate entries)."""
        # Index by canonical execution identity.  trade_id is the venue's
        # unique fill identifier; fill_id is only the fallback for rows where
        # the wire omitted trade_id.
        trade_key = str(getattr(fill, "trade_id", None) or getattr(fill, "fill_id", "") or "")
        if trade_key and trade_key not in self._fills_by_trade:
            self._fills_by_trade[trade_key] = fill.fill_id

        # Index by order_id
        if fill.order_id:
            _oids = self._fills_by_order.setdefault(fill.order_id, [])
            if fill.fill_id not in _oids:
                _oids.append(fill.fill_id)

        # Index by market
        if fill.market_ticker:
            _mids = self._fills_by_market.setdefault(fill.market_ticker, [])
            if fill.fill_id not in _mids:
                _mids.append(fill.fill_id)

        # 2026-10-09: A newly inserted fill can change the prior signed
        # exposure seen by fills that were ingested BEFORE it (out-of-order
        # delivery across WS/live-router/http_poller lanes).  Their stored
        # proceeds may have been booked against an incomplete position view —
        # the covered-close-vs-mint confusion that inverts cash by $1.00 per
        # contract.  Recompute this market's proceeds whenever a fill lands so
        # stale rows self-repair (idempotent; only divergent rows are touched).
        try:
            _mt = getattr(fill, "market_ticker", None)
            if self._defer_proceeds_repair:
                # Bounded deferral: if a batch died mid-flight without flushing,
                # expire the deferral rather than letting it stick forever.
                if time.time() - self._proceeds_repair_defer_since > 300.0:
                    logger.warning(
                        "[FILLS-LEDGER] deferred proceeds repair exceeded 300s; flushing (batch likely failed mid-flight)"
                    )
                    self._flush_deferred_proceeds_repairs()
                    self._repair_stale_proceeds_for_market(_mt)
                elif _mt:
                    self._proceeds_repair_dirty.add(_mt)
            else:
                self._repair_stale_proceeds_for_market(_mt)
        except Exception as exc:
            logger.debug("[FILLS-LEDGER] proceeds repair pass failed (non-critical): %s", exc)

    def _flush_deferred_proceeds_repairs(self) -> int:
        """Run the deferred per-market proceeds repair once per dirty market.

        Called at the end of a bulk ingest/restore batch while
        ``_defer_proceeds_repair`` was active.  Returns rows repaired.
        """
        dirty = sorted(self._proceeds_repair_dirty)
        self._proceeds_repair_dirty.clear()
        self._defer_proceeds_repair = False
        self._proceeds_repair_defer_since = 0.0
        repaired = 0
        for mt in dirty:
            try:
                repaired += self._repair_stale_proceeds_for_market(mt)
            except Exception as exc:
                logger.debug("[FILLS-LEDGER] deferred proceeds repair failed for %s: %s", mt, exc)
        if dirty:
            logger.info(
                "[FILLS-LEDGER] deferred proceeds repair: markets=%d rows_repaired=%d",
                len(dirty), repaired,
            )
        return repaired

    async def _ensure_postgres_pool(self) -> asyncpg.Pool:
        """Ensure PostgreSQL connection pool is initialized.

        If MERID_POSTGRES_REQUIRED is set, a connection failure is fatal and
        raises instead of silently falling back to SQLite.
        """
        if self._postgres_pool is None and self._use_postgres:
            try:
                from merid.settings import get_settings
                settings = get_settings()

                self._postgres_pool = await asyncpg.create_pool(
                    host=settings.POSTGRES_HOST,
                    port=settings.POSTGRES_PORT,
                    user=settings.POSTGRES_USER,
                    password=settings.POSTGRES_PASSWORD,
                    database=settings.POSTGRES_DB,
                    min_size=5,
                    max_size=20,
                    command_timeout=30.0
                )
                logger.info("PostgreSQL connection pool established")
            except Exception as e:
                logger.error(f"Failed to create PostgreSQL pool: {e}")
                if _postgres_required():
                    raise RuntimeError(f"PostgreSQL required for soak but unavailable: {e}") from e
                self._use_postgres = False
                logger.warning("Falling back to SQLite")

        return self._postgres_pool

    async def _init_db(self) -> None:
        """Initialize database schema (PostgreSQL or SQLite)."""
        if self._use_postgres:
            await self._init_postgres()
        else:
            await self._init_sqlite()

    async def _init_postgres(self) -> None:
        """Initialize PostgreSQL schema.

        If the pool cannot be created and PostgreSQL is not required, fall back
        to SQLite instead of raising a traceback.
        """
        pool = await self._ensure_postgres_pool()
        if not pool:
            if not self._use_postgres:
                # Pool creation already disabled postgres and logged the fallback.
                await self._init_sqlite()
                return
            raise RuntimeError("PostgreSQL pool not available")

        async with pool.acquire() as conn:
            # Check if table exists
            table_exists = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT FROM information_schema.tables
                    WHERE table_name = 'kalshi_fills'
                )
            """)

            if not table_exists:
                logger.warning("PostgreSQL kalshi_fills table not found. Run scripts/init_postgres_schema.py")
                # Create table if not exists (basic schema)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS kalshi_fills (
                        fill_id TEXT PRIMARY KEY,
                        trade_id TEXT,
                        order_id TEXT,
                        market_ticker TEXT NOT NULL,
                        side TEXT NOT NULL CHECK (side IN ('yes', 'no')),
                        action TEXT NOT NULL CHECK (action IN ('buy', 'sell')),
                        count INTEGER NOT NULL,
                        price_cents INTEGER NOT NULL,
                        fee_cost DECIMAL(10, 4),
                        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        client_order_id TEXT,
                        client_tag TEXT,
                        liquidity_role TEXT,
                        intent_id TEXT,
                        agent_id TEXT,
                        fill_source TEXT,
                        raw_response JSONB,
                        is_exit BOOLEAN,
                        reduce_only BOOLEAN DEFAULT FALSE,
                        entry_or_exit TEXT,
                        execution_outcome_side TEXT,
                        execution_action TEXT,
                        execution_price_cents REAL,
                        canonical_position_side TEXT,
                        canonical_position_action TEXT,
                        canonical_leg_price_cents REAL,
                        canonical_yes_delta_cc INTEGER,
                        ledger_schema_version INTEGER DEFAULT 0,
                        canonicalization_version INTEGER DEFAULT 0,
                        canonicalization_state TEXT
                    )
                """)
                logger.info("Created PostgreSQL kalshi_fills table")
            else:
                # Table exists - check for missing columns and migrate
                existing_cols = await conn.fetch("""
                    SELECT column_name FROM information_schema.columns
                    WHERE table_name = 'kalshi_fills'
                """)
                existing_col_names = {row['column_name'] for row in existing_cols}

                # Migrate: created_at column if missing
                if "created_at" not in existing_col_names:
                    try:
                        logger.info("Migrating kalshi_fills: adding created_at column")
                        await conn.execute("ALTER TABLE kalshi_fills ADD COLUMN created_at TIMESTAMP WITH TIME ZONE")
                        logger.info("Migration complete: created_at column added")
                    except Exception as migrate_exc:
                        logger.error(f"Failed to add created_at column: {migrate_exc}")

                # SCHEMA-FIX-009: Migrate entry/exit classification columns (CRITICAL 2026-08-09)
                for col, type_ in (
                    ("is_exit", "BOOLEAN"),
                    ("reduce_only", "BOOLEAN DEFAULT FALSE"),
                    ("entry_or_exit", "TEXT"),
                ):
                    if col not in existing_col_names:
                        try:
                            logger.info("Migrating kalshi_fills: adding %s column", col)
                            await conn.execute(f"ALTER TABLE kalshi_fills ADD COLUMN {col} {type_}")
                            logger.info("Migration complete: %s column added", col)
                        except Exception as migrate_exc:
                            logger.error(f"Failed to add {col} column: {migrate_exc}")

                # 2026-08-12/13: Migrate execution/canonical audit and schema-provenance columns.
                for col, type_ in (
                    ("execution_outcome_side", "TEXT"),
                    ("execution_action", "TEXT"),
                    ("execution_price_cents", "REAL"),
                    ("canonical_position_side", "TEXT"),
                    ("canonical_position_action", "TEXT"),
                    ("canonical_leg_price_cents", "REAL"),
                    ("canonical_yes_delta_cc", "INTEGER"),
                    ("ledger_schema_version", "INTEGER DEFAULT 0"),
                    ("canonicalization_version", "INTEGER DEFAULT 0"),
                    ("canonicalization_state", "TEXT"),
                    # 2026-08-27: Fee/role audit columns.
                    ("client_tag", "TEXT"),
                    ("liquidity_role", "TEXT"),
                ):
                    if col not in existing_col_names:
                        try:
                            logger.info("Migrating kalshi_fills: adding %s column", col)
                            await conn.execute(f"ALTER TABLE kalshi_fills ADD COLUMN {col} {type_}")
                            logger.info("Migration complete: %s column added", col)
                        except Exception as migrate_exc:
                            logger.error(f"Failed to add {col} column: {migrate_exc}")

                # 2026-08-13: Backfill legacy rows and mark any that lack usable raw facts.
                try:
                    await conn.execute("""
                        UPDATE kalshi_fills
                        SET canonical_position_side = side,
                            canonical_position_action = action,
                            canonical_leg_price_cents = COALESCE(price_cents, 0),
                            canonical_yes_delta_cc = (count * 100) * (
                                CASE WHEN action = 'buy' AND side = 'yes' THEN 1
                                     WHEN action = 'buy' AND side = 'no' THEN -1
                                     WHEN action = 'sell' AND side = 'yes' THEN -1
                                     WHEN action = 'sell' AND side = 'no' THEN 1
                                     ELSE 0
                                END
                            ),
                            ledger_schema_version = 2,
                            canonicalization_version = 1,
                            canonicalization_state = 'TRUSTED_BACKFILLED_V1'
                        WHERE canonical_position_side IS NULL
                          AND canonicalization_state IS NULL
                          AND side IS NOT NULL AND action IS NOT NULL
                    """)
                except Exception as backfill_exc:
                    logger.warning("Could not backfill canonical fields in PostgreSQL: %s", backfill_exc)

                try:
                    await conn.execute("""
                        UPDATE kalshi_fills
                        SET canonicalization_state = 'UNTRUSTED_LEGACY',
                            ledger_schema_version = 2,
                            canonicalization_version = 1
                        WHERE canonicalization_state IS NULL
                          AND (side IS NULL OR action IS NULL OR side NOT IN ('yes', 'no') OR action NOT IN ('buy', 'sell'))
                    """)
                except Exception as legacy_mark_exc:
                    logger.warning("Could not mark UNTRUSTED_LEGACY rows in PostgreSQL: %s", legacy_mark_exc)

        self._db_initialized = True
        logger.info("PostgreSQL initialized")

    async def _init_sqlite(self) -> None:
        """Initialize SQLite schema (fallback)."""
        import aiosqlite

        # SQLite-specific initialization
        db = await aiosqlite.connect(self._db_path)
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute(f"PRAGMA busy_timeout={_FILLS_DB_BUSY_TIMEOUT_MS};")
        await db.execute("PRAGMA synchronous=FULL;")

        # Create table if not exists
        # CRITICAL 2026-08-09: SQLite schema matches _flush_to_sqlite exactly.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS kalshi_fills (
                fill_id TEXT PRIMARY KEY,
                trade_id TEXT,
                order_id TEXT,
                market_ticker TEXT NOT NULL,
                side TEXT,
                action TEXT,
                count_fp TEXT,
                quantity_cc INTEGER DEFAULT 0,
                yes_price_dollars REAL,
                no_price_dollars REAL,
                fee_cost REAL,
                proceeds_dollars REAL,
                client_order_id TEXT,
                client_tag TEXT,
                liquidity_role TEXT,
                execution_outcome_side TEXT,
                execution_action TEXT,
                execution_price_cents REAL,
                canonical_position_side TEXT,
                canonical_position_action TEXT,
                canonical_leg_price_cents REAL,
                canonical_yes_delta_cc INTEGER,
                ledger_schema_version INTEGER DEFAULT 0,
                canonicalization_version INTEGER DEFAULT 0,
                canonicalization_state TEXT,
                subaccount_number INTEGER,
                created_time TEXT,
                ingestion_source TEXT,
                ingested_at TEXT,
                agent_id TEXT,
                intent_id TEXT,
                reconciled INTEGER DEFAULT 0,
                raw_payload TEXT,
                decision_trace_id TEXT,
                fill_source TEXT,
                hedge_reason TEXT,
                hedge_pnl_cents INTEGER DEFAULT 0,
                related_alpha_fill_id TEXT,
                is_exit INTEGER,
                reduce_only INTEGER DEFAULT 0,
                entry_or_exit TEXT
            )
        """)

        # Check for missing columns and migrate (similar to PostgreSQL)
        cursor = await db.execute("PRAGMA table_info(kalshi_fills)")
        existing_cols = await cursor.fetchall()
        existing_col_names = {row[1] for row in existing_cols}  # row[1] is column_name

        # Migrate: created_at column if missing
        if "created_at" not in existing_col_names:
            try:
                logger.info("Migrating kalshi_fills (SQLite): adding created_at column")
                await db.execute("ALTER TABLE kalshi_fills ADD COLUMN created_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00Z'")
                logger.info("Migration complete: created_at column added to SQLite")
            except Exception as migrate_exc:
                logger.error(f"Failed to add created_at column to SQLite: {migrate_exc}")

        # 2026-08-12/13: Migrate canonical/execution audit and schema-provenance columns
        for col, type_ in [
            ("execution_outcome_side", "TEXT"),
            ("execution_action", "TEXT"),
            ("execution_price_cents", "REAL"),
            ("canonical_position_side", "TEXT"),
            ("canonical_position_action", "TEXT"),
            ("canonical_leg_price_cents", "REAL"),
            ("canonical_yes_delta_cc", "INTEGER"),
            ("ledger_schema_version", "INTEGER DEFAULT 0"),
            ("canonicalization_version", "INTEGER DEFAULT 0"),
            ("canonicalization_state", "TEXT"),
            # 2026-08-27: Fee/role audit columns.
            ("client_tag", "TEXT"),
            ("liquidity_role", "TEXT"),
            # Nullable for existing rows: unknown provenance is not a negative.
            ("is_live", "INTEGER"),
            ("unmatched", "INTEGER"),
            ("unmatched_reason", "TEXT"),
            ("derived_id", "INTEGER"),
            ("confirmed_by_rest", "INTEGER"),
            ("side_conflict", "INTEGER"),
            ("side_conflict_reason", "TEXT"),
            ("exposure_mismatch", "INTEGER"),
            ("exchange_index", "INTEGER"),
        ]:
            if col not in existing_col_names:
                try:
                    logger.info("Migrating kalshi_fills (SQLite): adding %s column", col)
                    await db.execute(f"ALTER TABLE kalshi_fills ADD COLUMN {col} {type_}")
                    await db.commit()
                    logger.info("Migration complete: %s column added to SQLite", col)
                except Exception as migrate_exc:
                    logger.error(f"Failed to add {col} column to SQLite: {migrate_exc}")

        # Backfill canonical fields from the old canonical side/action columns.
        # 2026-08-13: Mark these rows as backfilled (ledger_schema_version=2,
        # canonicalization_version=1, canonicalization_state='TRUSTED_BACKFILLED_V1').
        # Rows that lack both raw and canonical fields remain UNTRUSTED_LEGACY.
        try:
            await db.execute("""
                UPDATE kalshi_fills
                SET canonical_position_side = side,
                    canonical_position_action = action,
                    canonical_leg_price_cents = COALESCE(
                        CASE WHEN side = 'yes' THEN yes_price_dollars * 100 ELSE no_price_dollars * 100 END,
                        0
                    ),
                    canonical_yes_delta_cc = quantity_cc * (
                        CASE WHEN action = 'buy' AND side = 'yes' THEN 1
                             WHEN action = 'buy' AND side = 'no' THEN -1
                             WHEN action = 'sell' AND side = 'yes' THEN -1
                             WHEN action = 'sell' AND side = 'no' THEN 1
                             ELSE 0
                        END
                    ),
                    ledger_schema_version = 2,
                    canonicalization_version = 1,
                    canonicalization_state = 'TRUSTED_BACKFILLED_V1'
                WHERE canonical_position_side IS NULL
                  AND canonicalization_state IS NULL
                  AND side IS NOT NULL AND action IS NOT NULL
            """)
            await db.commit()
        except Exception as backfill_exc:
            logger.warning("Could not backfill canonical fields in SQLite: %s", backfill_exc)

        # 2026-08-13: Mark any remaining legacy rows that lack usable execution facts.
        try:
            await db.execute("""
                UPDATE kalshi_fills
                SET canonicalization_state = 'UNTRUSTED_LEGACY',
                    ledger_schema_version = 2,
                    canonicalization_version = 1
                WHERE canonicalization_state IS NULL
                  AND (side IS NULL OR action IS NULL OR side NOT IN ('yes', 'no') OR action NOT IN ('buy', 'sell'))
            """)
            await db.commit()
        except Exception as legacy_mark_exc:
            logger.warning("Could not mark UNTRUSTED_LEGACY rows in SQLite: %s", legacy_mark_exc)

        # 2026-08-13: Record migration counts before closing the DB.
        try:
            async with db.execute("SELECT COUNT(*) FROM kalshi_fills") as total_cursor:
                total_row = await total_cursor.fetchone()
                legacy_rows_total = total_row[0] if total_row else 0
            async with db.execute(
                "SELECT COUNT(*) FROM kalshi_fills WHERE canonicalization_state = 'TRUSTED_BACKFILLED_V1'"
            ) as tb_cursor:
                tb_row = await tb_cursor.fetchone()
                trusted_backfilled = tb_row[0] if tb_row else 0
            async with db.execute(
                "SELECT COUNT(*) FROM kalshi_fills WHERE canonicalization_state = 'UNTRUSTED_LEGACY'"
            ) as ul_cursor:
                ul_row = await ul_cursor.fetchone()
                untrusted_legacy = ul_row[0] if ul_row else 0

            async with db.execute(
                "SELECT market_ticker FROM kalshi_fills WHERE canonicalization_state = 'UNTRUSTED_LEGACY'"
            ) as ticker_cursor:
                untrusted_tickers = [row[0] for row in await ticker_cursor.fetchall()]

            self._last_migration_summary = {
                "legacy_rows_total": legacy_rows_total,
                "trusted_backfilled_rows": trusted_backfilled,
                "untrusted_legacy_rows": untrusted_legacy,
                "rows_excluded_from_live_replay": untrusted_legacy,
                "canonicalization_failures": untrusted_legacy,
                "untrusted_legacy_tickers": sorted(set(untrusted_tickers)),
            }
            logger.info(
                "[FILLS-LEDGER-MIGRATION-SUMMARY] total=%d trusted_backfilled=%d "
                "untrusted_legacy=%d excluded_from_replay=%d canonicalization_failures=%d "
                "untrusted_tickers=%s",
                legacy_rows_total,
                trusted_backfilled,
                untrusted_legacy,
                untrusted_legacy,
                untrusted_legacy,
                sorted(set(untrusted_tickers)),
            )
        except Exception as summary_exc:
            logger.warning("Could not compute migration summary: %s", summary_exc)

        # SCHEMA-FIX-009: Migrate entry/exit classification columns (CRITICAL 2026-08-09)
        for col in ("is_exit", "reduce_only", "entry_or_exit"):
            if col not in existing_col_names:
                try:
                    logger.info("Migrating kalshi_fills (SQLite): adding %s column", col)
                    type_ = "TEXT" if col == "entry_or_exit" else "INTEGER"
                    default = " DEFAULT 0" if col == "reduce_only" else ""
                    await db.execute(f"ALTER TABLE kalshi_fills ADD COLUMN {col} {type_}{default}")
                    logger.info("Migration complete: %s column added to SQLite", col)
                except Exception as migrate_exc:
                    logger.error(f"Failed to add {col} column to SQLite: {migrate_exc}")

        # SCHEMA-FIX-010: Migrate to V2 fixed-point columns (CRITICAL 2026-08-09)
        # 2026-08-13: Ensure all core raw/audit fields exist on legacy tables so
        # load_from_db can safely access every column it reads.
        v2_cols = {
            "trade_id": "TEXT",
            "order_id": "TEXT",
            "market_id": "TEXT",
            "market_ticker": "TEXT",
            "side": "TEXT",
            "action": "TEXT",
            "count_fp": "TEXT",
            "quantity_cc": "INTEGER DEFAULT 0",
            "yes_price_dollars": "REAL",
            "no_price_dollars": "REAL",
            "fee_cost": "REAL",
            "proceeds_dollars": "REAL",
            "client_order_id": "TEXT",
            "subaccount_number": "INTEGER",
            "created_time": "TEXT",
            "ingestion_source": "TEXT",
            "ingested_at": "TEXT",
            "agent_id": "TEXT",
            "intent_id": "TEXT",
            "reconciled": "INTEGER DEFAULT 0",
            "raw_payload": "TEXT",
            "decision_trace_id": "TEXT",
            "fill_source": "TEXT",
            "hedge_reason": "TEXT",
            "hedge_pnl_cents": "INTEGER DEFAULT 0",
            "related_alpha_fill_id": "TEXT",
            "policy_epoch": "TEXT",
        }
        for col, type_ in v2_cols.items():
            if col not in existing_col_names:
                try:
                    logger.info("Migrating kalshi_fills (SQLite): adding %s column", col)
                    await db.execute(f"ALTER TABLE kalshi_fills ADD COLUMN {col} {type_}")
                    await db.commit()
                    logger.info("Migration complete: %s column added to SQLite", col)
                except Exception as migrate_exc:
                    logger.error(f"Failed to add {col} column to SQLite: {migrate_exc}")
        # Backfill quantity_cc and count_fp from legacy count/price_cents if present.
        if "quantity_cc" in existing_col_names or "count_fp" in existing_col_names:
            try:
                if "count" in existing_col_names:
                    await db.execute("UPDATE kalshi_fills SET quantity_cc = count * 100, count_fp = CAST(count AS TEXT) WHERE (quantity_cc IS NULL OR quantity_cc = 0) AND count > 0")
                if "price_cents" in existing_col_names:
                    await db.execute("UPDATE kalshi_fills SET yes_price_dollars = price_cents / 100.0 WHERE yes_price_dollars IS NULL AND side = 'yes'")
                    await db.execute("UPDATE kalshi_fills SET no_price_dollars = price_cents / 100.0 WHERE no_price_dollars IS NULL AND side = 'no'")
                await db.commit()
            except Exception as backfill_exc:
                logger.warning(f"Could not backfill V2 columns: {backfill_exc}")

        # Create indexes
        await db.execute("CREATE INDEX IF NOT EXISTS idx_fills_market ON kalshi_fills(market_ticker)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_fills_created ON kalshi_fills(created_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_fills_order ON kalshi_fills(order_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_fills_client_order ON kalshi_fills(client_order_id)")
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_fills_decision_trace
            ON kalshi_fills(decision_trace_id)
        """)

        await db.commit()
        await db.close()

        self._db_initialized = True
        logger.info("SQLite initialized (fallback mode)")

    async def _execute_with_retry(self, db, sql: str, params: tuple = (), retries: int = None) -> None:
        """Execute SQL with retry on database locked errors (SQLite only).

        DEFENSIVE-FIX-004: Reduced retries from 8 to 3, added error classification.
        Permanent errors (schema mismatch) are never retried.
        PostgreSQL does not need retry logic.
        """
        if self._use_postgres:
            # PostgreSQL handles concurrency natively, no retry needed
            await db.execute(sql, params)
            return

        # SQLite retry logic
        if retries is None:
            retries = _FILLS_DB_RETRY_ATTEMPTS
        delay = _FILLS_DB_RETRY_DELAY_INITIAL  # Start with configured delay
        last_error = None

        for i in range(retries):
            try:
                await db.execute(sql, params)
                return
            except sqlite3.OperationalError as e:
                last_error = e
                error_str = str(e).lower()

                # Classify error
                category, is_permanent = self._classify_error(e)

                # Permanent errors: don't retry at all
                if is_permanent:
                    raise

                # Only retry on database locked errors
                if "database is locked" not in error_str and "busy" not in error_str:
                    raise

                if i < retries - 1:
                    # Use shorter backoff to reduce event-loop blocking
                    logger.debug(f"DB locked, retrying in {delay}s (attempt {i+1}/{retries})")
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, _FILLS_DB_RETRY_DELAY_MAX)  # Exponential backoff
            except Exception:
                raise

        # All retries exhausted
        raise last_error if last_error else sqlite3.OperationalError("database is locked after retries")

    async def _persist(self) -> None:
        """Queue a fill for persistence (single-writer pattern).

        Instead of writing directly to DB (which causes lock contention),
        we queue the fill and let the dedicated writer task handle it.
        """
        # Start writer task if not running
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = asyncio.create_task(self._writer_loop(), name="fills_writer")
            def _task_done_cb(task: asyncio.Task) -> None:
                if not task.cancelled() and task.exception():
                    logger.error("FillsLedger writer task crashed: %s", task.exception())
            self._writer_task.add_done_callback(_task_done_cb)

        # Signal that there's work to do (writer will read from queue)
        # We don't actually queue fills here - the writer reads from _fills dict
        # This is a signal-only pattern to wake the writer
        try:
            self._ensure_persist_queue().put_nowait(None)  # Wake signal
        except asyncio.QueueFull:
            pass  # Writer is already processing

    async def _writer_loop(self) -> None:
        """Dedicated writer task that batches and writes to PostgreSQL or SQLite.

        PostgreSQL: Uses connection pool for concurrent writes
        SQLite: Holds a single persistent connection to avoid lock contention
        """
        logger.info(f"Fills writer loop started (PostgreSQL={self._use_postgres})")

        # FIX 3: CRITICAL - Initialize DB schema BEFORE opening persistent connection
        # This ensures migrations run first, so the persistent connection sees the correct schema
        try:
            await self._init_db()
            logger.info("Database schema initialized before writer connection")
        except Exception as e:
            logger.error(f"Fills writer: failed to initialize DB schema: {e}")
            # Continue anyway - will fail gracefully on first write attempt

        _writer_db = None
        if self._use_postgres:
            # PostgreSQL: Use connection pool
            try:
                pool = await self._ensure_postgres_pool()
                if pool:
                    logger.info("Fills writer: PostgreSQL connection pool ready")
                else:
                    logger.warning("Fills writer: PostgreSQL pool not available, falling back to SQLite")
                    self._use_postgres = False
            except Exception as e:
                logger.error(f"Fills writer: failed to get PostgreSQL pool: {e}")
                self._use_postgres = False
        else:
            # SQLite: Use persistent connection
            import aiosqlite
            try:
                _writer_db = await aiosqlite.connect(self._db_path)
                await _writer_db.execute("PRAGMA journal_mode=WAL;")
                await _writer_db.execute(f"PRAGMA busy_timeout={_FILLS_DB_BUSY_TIMEOUT_MS};")
                # 2026-10-14: synchronous=FULL — fills/orders/positions are
                # the trading-critical tier; losing them can corrupt
                # reconciliation.  Writes already run on this dedicated
                # writer task off the order-ack path, so per-commit fsync
                # (~100ms on the production spindle) costs latency nowhere
                # hot.  Audit/telemetry DBs use NORMAL instead.
                await _writer_db.execute("PRAGMA synchronous=FULL;")
                logger.info("Fills writer: persistent SQLite connection established")
            except ImportError:
                logger.warning("aiosqlite not installed — writer loop running in no-op mode")
            except Exception as e:
                logger.error(f"Fills writer: failed to open SQLite connection: {e}")

        # EVENT-LOOP-FIX-001: Track DLQ flush timing
        import time
        _last_dlq_flush = time.monotonic()
        _dlq_flush_interval = 30.0  # Flush DLQ every 30 seconds
        _last_db_flush = time.monotonic()
        _db_flush_interval = float(os.getenv("MERID_FILLS_WRITER_FLUSH_INTERVAL_S", "30.0"))

        while not self._ensure_shutdown_event().is_set():
            try:
                # Wait for work signal.  The queue only carries wake signals;
                # the writer reads the full in-memory ledger on flush.
                _got_signal = False
                try:
                    await asyncio.wait_for(
                        self._ensure_persist_queue().get(),
                        timeout=_FILLS_WRITER_QUEUE_TIMEOUT
                    )
                    _got_signal = True
                except asyncio.TimeoutError:
                    pass

                now = time.monotonic()
                # Flush on a real persist signal, or on the periodic fallback
                # interval.  Previously this flushed the entire in-memory
                # ledger every 0.5s even when idle, which showed up as
                # multi-second event-loop stalls under load.
                if not _got_signal and (now - _last_db_flush) < _db_flush_interval:
                    continue

                # Batch collect any additional signals (with limit to prevent starvation)
                batch_signals = 1 if _got_signal else 0
                max_batch_collect = 50  # Limit to prevent event loop blocking
                if _got_signal:
                    while batch_signals < max_batch_collect and not self._ensure_persist_queue().empty():
                        try:
                            self._ensure_persist_queue().get_nowait()
                            batch_signals += 1
                        except asyncio.QueueEmpty:
                            break
                        except Exception:
                            break

                # Perform the actual persistence with the persistent connection
                await self._flush_to_db(_writer_db)
                _last_db_flush = time.monotonic()

                # Periodic DLQ flush (non-blocking)
                if time.monotonic() - _last_dlq_flush > _dlq_flush_interval:
                    await self._flush_dlq_buffer()
                    _last_dlq_flush = time.monotonic()

            except asyncio.CancelledError:
                logger.info("Fills writer loop cancelled")
                break
            except Exception as e:
                logger.error(f"Writer loop error: {e}")
                await asyncio.sleep(_FILLS_WRITER_ERROR_SLEEP)

        # Final flush on shutdown
        try:
            await self._flush_to_db(_writer_db)
        except Exception as e:
            logger.warning(f"Final flush failed: {e}")

        # Close persistent connection
        if _writer_db is not None:
            try:
                await _writer_db.close()
                logger.info("Fills writer: persistent DB connection closed")
            except Exception as e:
                logger.debug(f"DB close failed: {e}")

        logger.info("Fills writer loop stopped")

    async def _flush_to_db(self, db=None) -> None:
        """Flush current fills to PostgreSQL or SQLite with snapshot iteration.

        Args:
            db: Optional persistent connection from _writer_loop.
                If None, opens a one-shot connection (fallback).
        """
        try:
            # Ensure DB is initialized
            if not self._db_initialized:
                await self._init_db()

            # Take a SNAPSHOT of fills under lock to avoid "dict changed size during iteration"
            fills_snapshot: List[KalshiFill] = []
            mutex = self._ensure_mutex()
            async with mutex:
                fills_snapshot = list(self._fills.values())

            if not fills_snapshot:
                return

            if self._use_postgres:
                await self._flush_to_postgres(fills_snapshot)
            else:
                await self._flush_to_sqlite(fills_snapshot, db)

        except Exception as e:
            logger.error(f"Flush to DB failed: {e}")

    async def _flush_to_postgres(self, fills_snapshot: List[KalshiFill]) -> None:
        """Flush fills to PostgreSQL using connection pool."""
        pool = await self._ensure_postgres_pool()
        if not pool:
            logger.error("PostgreSQL pool not available, cannot flush")
            return

        async with pool.acquire() as conn:
            errors_by_category: Dict[str, int] = {}

            for fill in fills_snapshot:
                try:
                    # PRODUCTION FIX (2026-05-18): Skip test fixture fills at write path
                    if _is_test_fixture_fill(fill.fill_id):
                        logger.debug(f"Skipping test fixture fill at write path: {fill.fill_id}")
                        continue

                    # Check circuit breaker before attempting write
                    if self._circuit_open:
                        self._fills_dropped_count += 1
                        await self._write_to_dlq(fill, Exception(f"Circuit open: {self._circuit_reason}"), "circuit_open")
                        continue

                    # PostgreSQL INSERT with ON CONFLICT
                    # 2026-08-12: Persist raw exchange fields and canonical position effect.
                    # 2026-08-13: Persist schema/canonicalization provenance.
                    await conn.execute("""
                        INSERT INTO kalshi_fills
                        (fill_id, trade_id, order_id, market_ticker, side, action,
                         count, price_cents, fee_cost, created_at, client_order_id,
                         client_tag, liquidity_role,
                         intent_id, agent_id, fill_source, raw_response,
                         is_exit, reduce_only, entry_or_exit,
                         execution_outcome_side, execution_action, execution_price_cents,
                         canonical_position_side, canonical_position_action,
                         canonical_leg_price_cents, canonical_yes_delta_cc,
                         ledger_schema_version, canonicalization_version, canonicalization_state,
                         policy_epoch)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20,
                                $21, $22, $23, $24, $25, $26, $27, $28, $29, $30, $31)
                        ON CONFLICT (fill_id) DO NOTHING
                    """,
                        fill.fill_id,
                        fill.trade_id,
                        fill.order_id,
                        fill.market_ticker,
                        fill.side,
                        fill.action,
                        fill.count_fp,
                        fill.price_cents,
                        float(fill.fee_cost) if fill.fee_cost else None,
                        fill.created_time,
                        fill.client_order_id,
                        fill.client_tag,
                        fill.liquidity_role,
                        fill.intent_id,
                        fill.agent_id,
                        fill.fill_source,
                        json.dumps(fill.raw_payload, default=_json_default) if fill.raw_payload else None,
                        fill.is_exit,
                        fill.reduce_only,
                        fill.entry_or_exit,
                        fill.execution_outcome_side,
                        fill.execution_action,
                        fill.execution_price_cents,
                        fill.canonical_position_side,
                        fill.canonical_position_action,
                        fill.canonical_leg_price_cents,
                        fill.canonical_yes_delta_cc,
                        fill.ledger_schema_version,
                        fill.canonicalization_version,
                        fill.canonicalization_state,
                        fill.policy_epoch
                        or os.environ.get(
                            "MERID_POLICY_EPOCH", "post_drawdown_2026-10-01"
                        ),
                    )
                except Exception as e:
                    # Classify error
                    category, is_permanent = self._classify_error(e)
                    errors_by_category[category] = errors_by_category.get(category, 0) + 1

                    # Update circuit breaker
                    if is_permanent:
                        self._check_circuit_breaker(e)

                    # Write to DLQ
                    await self._write_to_dlq(fill, e, category)

                    # Rate-limited logging
                    if is_permanent and self._should_log_schema_error():
                        logger.error(
                            "kalshi_fills schema error (rate-limited): %s | fill_id=%s ticker=%s",
                            e, fill.fill_id, fill.market_ticker
                        )
                    elif not is_permanent:
                        logger.warning(f"Failed to persist fill {fill.fill_id}: {e}")

            # Provisional live-router rows promoted in memory after they were
            # already flushed were previously DELETEd from the DB so a replay
            # could not double-apply the same economic fill.  2026-11-02:
            # canonical-fill-view/1.0 classifies retained live_router rows as
            # superseded mirrors and excludes them from economics on load —
            # the delete is obsolete and destroys evidence.  Retain the rows;
            # clear the id set so the bookkeeping does not accumulate.
            if self._stale_live_router_db_ids:
                _stale_ids = sorted(self._stale_live_router_db_ids)
                self._stale_live_router_db_ids.clear()
                logger.info(
                    "[FILLS-LEDGER] retained %d promoted live-router rows as "
                    "superseded mirrors post-promotion (no DB delete)",
                    len(_stale_ids),
                )

            # Aggregate logging for schema errors
            if errors_by_category:
                for category, count in errors_by_category.items():
                    if category == "schema_permanent" and count > 0:
                        logger.error(
                            "kalshi_fills batch summary: %d permanent errors (schema mismatch) - "
                            "Fills queued to DLQ. Run migration or reset circuit breaker.",
                            count
                        )

    async def _flush_to_sqlite(self, fills_snapshot: List[KalshiFill], db=None) -> None:
        """Flush fills to SQLite (fallback)."""
        import aiosqlite

        async def _do_flush(_db) -> None:
            # Batch upsert using retry logic with circuit breaker and DLQ
            errors_by_category: Dict[str, int] = {}

            for fill in fills_snapshot:
                try:
                    # PRODUCTION FIX (2026-05-18): Skip test fixture fills at write path
                    if _is_test_fixture_fill(fill.fill_id):
                        logger.debug(f"Skipping test fixture fill at write path: {fill.fill_id}")
                        continue

                    # Check circuit breaker before attempting write
                    if self._circuit_open:
                        self._fills_dropped_count += 1
                        await self._write_to_dlq(fill, Exception(f"Circuit open: {self._circuit_reason}"), "circuit_open")
                        continue

                    await self._execute_with_retry(_db, """
                        INSERT OR REPLACE INTO kalshi_fills (
                            fill_id, trade_id, order_id, market_ticker, side, action,
                            count_fp, quantity_cc, yes_price_dollars, no_price_dollars, fee_cost,
                            proceeds_dollars,
                            execution_outcome_side, execution_action, execution_price_cents,
                            canonical_position_side, canonical_position_action,
                            canonical_leg_price_cents, canonical_yes_delta_cc,
                            ledger_schema_version, canonicalization_version, canonicalization_state,
                            client_order_id, client_tag, liquidity_role, subaccount_number, created_time,
                            created_at,
                            ingestion_source, ingested_at, agent_id, intent_id,
                            reconciled, raw_payload, decision_trace_id, fill_source,
                            hedge_reason, hedge_pnl_cents, related_alpha_fill_id,
                            is_exit, reduce_only, entry_or_exit,
                            policy_epoch, is_live, unmatched, unmatched_reason,
                            derived_id, confirmed_by_rest, side_conflict,
                            side_conflict_reason, exposure_mismatch, exchange_index
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                  ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        fill.fill_id, fill.trade_id, fill.order_id, fill.market_ticker,
                        fill.side, fill.action, str(fill.count_fp), fill.quantity_cc or int(fill.count_fp * 100),
                        float(fill.yes_price_dollars) if fill.yes_price_dollars else None,
                        float(fill.no_price_dollars) if fill.no_price_dollars else None,
                        float(fill.fee_cost),
                        float(fill.proceeds_dollars) if fill.proceeds_dollars is not None else None,
                        fill.execution_outcome_side,
                        fill.execution_action,
                        fill.execution_price_cents,
                        fill.canonical_position_side,
                        fill.canonical_position_action,
                        fill.canonical_leg_price_cents,
                        fill.canonical_yes_delta_cc,
                        fill.ledger_schema_version,
                        fill.canonicalization_version,
                        fill.canonicalization_state,
                        fill.client_order_id, fill.client_tag, fill.liquidity_role,
                        fill.subaccount_number,
                        fill.created_time.isoformat(),
                        fill.created_time.isoformat(),
                        fill.ingestion_source,
                        fill.ingested_at.isoformat(),
                        fill.agent_id, fill.intent_id,
                        1 if fill.reconciled else 0,
                        json.dumps(fill.raw_payload, default=_json_default) if fill.raw_payload else None,
                        fill.decision_trace_id,
                        fill.fill_source,
                        fill.hedge_reason,
                        fill.hedge_pnl_cents,
                        fill.related_alpha_fill_id,
                        1 if fill.is_exit is True else (0 if fill.is_exit is False else None),
                        1 if fill.reduce_only else 0,
                        fill.entry_or_exit,
                        fill.policy_epoch
                        or os.environ.get(
                            "MERID_POLICY_EPOCH", "post_drawdown_2026-10-01"
                        ),
                        None if fill.is_live is None else int(fill.is_live),
                        int(fill.unmatched),
                        fill.unmatched_reason,
                        int(fill.derived_id),
                        int(fill.confirmed_by_rest),
                        int(fill.side_conflict),
                        fill.side_conflict_reason,
                        int(fill.exposure_mismatch),
                        fill.exchange_index,
                    ))
                except Exception as e:
                    # Classify error
                    category, is_permanent = self._classify_error(e)
                    errors_by_category[category] = errors_by_category.get(category, 0) + 1

                    # Update circuit breaker
                    if is_permanent:
                        self._check_circuit_breaker(e)

                    # Write to DLQ
                    await self._write_to_dlq(fill, e, category)

                    # Rate-limited logging
                    if is_permanent and self._should_log_schema_error():
                        logger.error(
                            "kalshi_fills schema error (rate-limited): %s | fill_id=%s ticker=%s",
                            e, fill.fill_id, fill.market_ticker
                        )
                    elif not is_permanent:
                        logger.warning(f"Failed to persist fill {fill.fill_id}: {e}")

            # Provisional live-router rows promoted in memory after they were
            # already flushed were previously DELETEd from the DB so a replay
            # could not double-apply the same economic fill.  2026-11-02:
            # canonical-fill-view/1.0 classifies retained live_router rows as
            # superseded mirrors and excludes them from economics on load —
            # the delete is obsolete and destroys evidence.  Retain the rows.
            if self._stale_live_router_db_ids:
                _stale_ids = sorted(self._stale_live_router_db_ids)
                self._stale_live_router_db_ids.clear()
                logger.info(
                    "[FILLS-LEDGER] retained %d promoted live-router rows as "
                    "superseded mirrors post-promotion (no DB delete)",
                    len(_stale_ids),
                )

            await _db.commit()

            # Aggregate logging for schema errors
            if errors_by_category:
                for category, count in errors_by_category.items():
                    if category == "schema_permanent" and count > 0:
                        logger.error(
                            "kalshi_fills batch summary: %d permanent errors (schema mismatch) - "
                            "Fills queued to DLQ. Run migration or reset circuit breaker.",
                            count
                        )

        if db is not None:
            # Use the persistent writer connection (preferred path)
            await _do_flush(db)
        else:
            # Fallback: open a one-shot connection
            async with aiosqlite.connect(self._db_path) as fallback_db:
                await fallback_db.execute("PRAGMA journal_mode=WAL;")
                await fallback_db.execute(f"PRAGMA busy_timeout={_FILLS_DB_BUSY_TIMEOUT_MS};")
                await _do_flush(fallback_db)

    async def shutdown(self) -> None:
        """Gracefully shutdown the ledger and flush remaining fills."""
        logger.info("Shutting down KalshiFillsLedger...")
        self._ensure_shutdown_event().set()

        # Signal writer to wake and flush
        try:
            await self._ensure_persist_queue().put(None)
        except Exception as e:
            logger.debug(f"Persist queue put failed: {e}")

        # Wait for writer task to complete
        if self._writer_task and not self._writer_task.done():
            try:
                await asyncio.wait_for(self._writer_task, timeout=_FILLS_SHUTDOWN_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning("Writer task did not complete in time, cancelling")
                self._writer_task.cancel()
                try:
                    await self._writer_task
                except asyncio.CancelledError:
                    pass
            except Exception as e:
                logger.warning(f"Error waiting for writer task: {e}")

        # Final DLQ flush
        try:
            await self._flush_dlq_buffer()
        except Exception as e:
            logger.warning(f"Final DLQ flush failed: {e}")

        logger.info("KalshiFillsLedger shutdown complete")

    async def load_from_db(self) -> int:
        """Load fills from SQLite on startup."""
        import time as _time
        _rst: Dict[str, float] = {}
        _rt0 = _time.monotonic()
        self._load_complete = False
        self._last_load_error = None
        try:
            import aiosqlite

            # Ensure DB is initialized first
            if not self._db_initialized:
                await self._init_db()

            # 2026-11-07: repair settlement pseudo-fill proceeds booked from
            # gross exchange counts BEFORE rows are read — restored in-memory
            # fills then carry exchange-revenue proceeds and the periodic
            # flush cannot re-persist the inflated values.
            try:
                self._repair_settlement_proceeds_persisted()
            except Exception as _repair_exc:
                logger.debug(
                    "[SETTLEMENT-PROCEEDS-REPAIR] load-time repair skipped: %s",
                    _repair_exc,
                )

            _rq = _time.monotonic()
            async with aiosqlite.connect(self._db_path) as db:
                await db.execute(f"PRAGMA busy_timeout={_FILLS_DB_BUSY_TIMEOUT_MS};")  # From environment
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT * FROM kalshi_fills ORDER BY created_time DESC LIMIT ?",
                    (_FILLS_RESTORE_MAX_ROWS + 1,),
                ) as cursor:
                    rows = await cursor.fetchall()
                if len(rows) > _FILLS_RESTORE_MAX_ROWS:
                    raise RuntimeError(
                        f"fills restore exceeds {_FILLS_RESTORE_MAX_ROWS} rows; "
                        "complete history was not loaded"
                    )
                _rst["query_s"] = round(_time.monotonic() - _rq, 3)
                _rd = _time.monotonic()

                skipped_test = 0
                legacy_rows_total = len(rows)
                trusted_backfilled = 0
                untrusted_legacy = 0
                rows_excluded = 0
                canonicalization_failures = 0
                # Defer per-fill proceeds repair until the restore + backfill
                # batch completes; each _index_fill marks its market dirty and a
                # single repair pass per market runs at the end.
                self._defer_proceeds_repair = True
                self._proceeds_repair_defer_since = time.time()
                for row in rows:
                    # Skip test fixture fills that leaked into the DB
                    if _is_test_fixture_fill(row["fill_id"]):
                        skipped_test += 1
                        continue
                    raw_payload = None
                    rp = row["raw_payload"] if "raw_payload" in row.keys() else None
                    if rp:
                        try:
                            raw_payload = json.loads(rp) if isinstance(rp, str) else rp
                        except Exception:
                            raw_payload = None
                    dtid = row["decision_trace_id"] if "decision_trace_id" in row.keys() else None
                    if not dtid and raw_payload:
                        dtid = (raw_payload or {}).get("decision_trace_id")
                    # SCHEMA-FIX-002: Handle optional proceeds_dollars for backward compatibility
                    pd_raw = row["proceeds_dollars"] if "proceeds_dollars" in row.keys() else None
                    proceeds_dollars = Decimal(str(pd_raw)) if pd_raw is not None else None

                    # SCHEMA-FIX-009: Load new entry/exit metadata columns with safe defaults
                    is_exit_raw = row["is_exit"] if "is_exit" in row.keys() else None
                    if is_exit_raw is None:
                        is_exit = None
                    else:
                        is_exit = bool(is_exit_raw)

                    reduce_only_raw = row["reduce_only"] if "reduce_only" in row.keys() else 0
                    reduce_only = bool(reduce_only_raw)

                    entry_or_exit = row["entry_or_exit"] if "entry_or_exit" in row.keys() else None

                    count_fp = Decimal(str(row["count_fp"])) if row["count_fp"] is not None else Decimal("0")
                    quantity_cc = row["quantity_cc"] if "quantity_cc" in row.keys() and row["quantity_cc"] is not None else 0
                    if not quantity_cc and count_fp:
                        quantity_cc = int(count_fp * Decimal("100"))

                    # 2026-08-12: Load canonical/execution audit columns if present.
                    # 2026-08-13: Re-derive from raw execution facts when the row's
                    # schema version is below 3 or canonicalization_state indicates
                    # the record is not trusted.  Never fall back to raw side/action
                    # blindly; legacy rows without sufficient facts are marked
                    # UNTRUSTED_LEGACY and quarantined.
                    _row_canonical_side = row["canonical_position_side"] if "canonical_position_side" in row.keys() else None
                    _row_canonical_action = row["canonical_position_action"] if "canonical_position_action" in row.keys() else None
                    _row_canonical_price = row["canonical_leg_price_cents"] if "canonical_leg_price_cents" in row.keys() else None
                    _row_canonical_delta = row["canonical_yes_delta_cc"] if "canonical_yes_delta_cc" in row.keys() else None
                    _row_exec_side = row["execution_outcome_side"] if "execution_outcome_side" in row.keys() else None
                    _row_exec_action = row["execution_action"] if "execution_action" in row.keys() else None
                    _row_exec_price = row["execution_price_cents"] if "execution_price_cents" in row.keys() else None

                    _row_ledger_schema_version = row["ledger_schema_version"] if "ledger_schema_version" in row.keys() else 0
                    _row_canonicalization_version = row["canonicalization_version"] if "canonicalization_version" in row.keys() else 0
                    _row_canonicalization_state = row["canonicalization_state"] if "canonicalization_state" in row.keys() else None

                    _raw_side = row["side"]
                    _raw_action = row["action"]

                    # If stored canonical fields are absent on a row that has not
                    # already been through canonicalization, derive them from the
                    # raw execution facts.  An explicit UNTRUSTED_* state is a
                    # durable quarantine verdict, not merely missing data: those
                    # rows intentionally have canonical fields cleared, and the
                    # raw side/action pair alone cannot repair proceeds, side-
                    # conflict, or venue-post-position evidence.  Only the
                    # evidence-aware canonical backfill/repair path may heal them.
                    _orig_schema_version = _row_ledger_schema_version
                    _orig_canonicalization_state = _row_canonicalization_state
                    _explicitly_quarantined = (
                        _orig_canonicalization_state is not None
                        and _orig_canonicalization_state not in TRUSTED_CANONICALIZATION_STATES
                    )
                    _needs_derive = (
                        not _explicitly_quarantined
                        and (
                            _row_canonicalization_state is None
                            or _row_canonical_side is None
                            or _row_canonical_action is None
                        )
                    )
                    if _needs_derive and _raw_side in ("yes", "no") and _raw_action in ("buy", "sell"):
                        _yes_cents = _safe_price_to_cents(row["yes_price_dollars"]) if row["yes_price_dollars"] is not None else None
                        _no_cents = _safe_price_to_cents(row["no_price_dollars"]) if row["no_price_dollars"] is not None else None
                        # The DB ``side`` column is the TRADED contract side and
                        # the ``action`` column is the user's action.  The
                        # canonicalization uses (traded_side, user_action) so that
                        # ``yes_delta`` produces the correct signed-YES exposure.
                        _exec_price_cents = _yes_cents if _raw_side == "yes" else _no_cents
                        _derived = derive_position_effect(
                            execution_outcome_side=_raw_side,
                            execution_action=_raw_action,
                            execution_price_cents=_exec_price_cents,
                            yes_price_cents=_yes_cents,
                            no_price_cents=_no_cents,
                            quantity_cc=quantity_cc,
                        )
                        _row_canonical_side = _derived["canonical_position_side"]
                        _row_canonical_action = _derived["canonical_position_action"]
                        _row_canonical_price = _derived["canonical_leg_price_cents"]
                        _row_canonical_delta = _derived["canonical_yes_delta_cc"]
                        _row_canonicalization_state = _derived["canonicalization_state"]
                        _row_ledger_schema_version = LEDGER_SCHEMA_VERSION
                        _row_canonicalization_version = CANONICALIZATION_VERSION

                    # A legacy row that cannot be re-derived must remain quarantined
                    # as UNTRUSTED_LEGACY, not promoted to a newer schema/state.
                    if _row_canonicalization_state == "UNTRUSTED_RAW" and (
                        _orig_schema_version < 3 or _orig_canonicalization_state == "UNTRUSTED_LEGACY"
                    ):
                        _row_canonicalization_state = "UNTRUSTED_LEGACY"
                        _row_ledger_schema_version = max(_orig_schema_version, 2)
                        _row_canonicalization_version = CANONICALIZATION_VERSION

                    _is_untrusted = _row_canonicalization_state not in TRUSTED_CANONICALIZATION_STATES

                    def _stored_bool(name: str) -> Optional[bool]:
                        value = row[name] if name in row.keys() else None
                        return bool(value) if value in (0, 1) else None

                    _live = _stored_bool("is_live")
                    _unmatched = _stored_bool("unmatched")
                    _unknown_identity = _unmatched is None
                    _unmatched = _is_untrusted or _unknown_identity or _unmatched

                    fill = KalshiFill(
                        fill_id=row["fill_id"],
                        trade_id=row["trade_id"],
                        order_id=row["order_id"],
                        market_id=row["market_id"] if "market_id" in row.keys() else "",  # CRITICAL FIX: Add market_id for position cache validation
                        market_ticker=row["market_ticker"],
                        side=_raw_side,
                        action=_raw_action,
                        count_fp=count_fp,
                        quantity_cc=quantity_cc,
                        yes_price_dollars=Decimal(str(row["yes_price_dollars"])) if row["yes_price_dollars"] else None,
                        no_price_dollars=Decimal(str(row["no_price_dollars"])) if row["no_price_dollars"] else None,
                        fee_cost=Decimal(str(row["fee_cost"])) if row["fee_cost"] else Decimal("0"),
                        proceeds_dollars=proceeds_dollars,
                        client_order_id=row["client_order_id"],
                        client_tag=row["client_tag"] if "client_tag" in row.keys() else None,
                        liquidity_role=row["liquidity_role"] if "liquidity_role" in row.keys() else None,
                        subaccount_number=row["subaccount_number"],
                        created_time=datetime.fromisoformat(row["created_time"]) if row["created_time"] else datetime.now(timezone.utc),
                        ingestion_source=row["ingestion_source"] or "db_restore",
                        ingested_at=datetime.fromisoformat(row["ingested_at"]) if row["ingested_at"] else datetime.now(timezone.utc),
                        agent_id=row["agent_id"],
                        intent_id=row["intent_id"],
                        reconciled=bool(row["reconciled"]),
                        raw_payload=raw_payload,
                        decision_trace_id=dtid,
                        is_exit=is_exit,
                        reduce_only=reduce_only,
                        entry_or_exit=entry_or_exit,
                        execution_outcome_side=_row_exec_side or _raw_side,
                        execution_action=_row_exec_action or _raw_action,
                        execution_price_cents=_row_exec_price or _row_canonical_price,
                        canonical_position_side=_row_canonical_side,
                        canonical_position_action=_row_canonical_action,
                        canonical_leg_price_cents=_row_canonical_price,
                        canonical_yes_delta_cc=_row_canonical_delta,
                        ledger_schema_version=_row_ledger_schema_version,
                        canonicalization_version=_row_canonicalization_version,
                        canonicalization_state=_row_canonicalization_state,
                        is_live=_live,
                        derived_id=bool(_stored_bool("derived_id")),
                        confirmed_by_rest=bool(_stored_bool("confirmed_by_rest")),
                        side_conflict=bool(_stored_bool("side_conflict")),
                        side_conflict_reason=(
                            row["side_conflict_reason"] if "side_conflict_reason" in row.keys() else None
                        ),
                        exposure_mismatch=bool(_stored_bool("exposure_mismatch")),
                        exchange_index=row["exchange_index"] if "exchange_index" in row.keys() else None,
                        fill_source=(
                            row["fill_source"]
                            if "fill_source" in row.keys()
                            else ""
                        ),
                        unmatched=_unmatched,
                        unmatched_reason=(
                            "untrusted_legacy" if _is_untrusted
                            else "legacy_identity_unverified" if _unknown_identity
                            else row["unmatched_reason"] if "unmatched_reason" in row.keys() else None
                        ),
                    )
                    # Restore must merge, not overwrite: the SELECT snapshot was
                    # taken before this loop ran, so an in-memory row for the
                    # same fill_id is NEWER than the DB copy (e.g. a promotion,
                    # confirmed_by_rest, or field merge that landed mid-restore).
                    # In-memory state wins; the stale row is skipped.
                    if fill.fill_id in self._fills:
                        continue
                    self._fills[fill.fill_id] = fill
                    self._index_fill(fill)

                    # 2026-08-13: Track migration/replay metrics and quarantine untrusted rows.
                    if _row_canonicalization_state == "TRUSTED_BACKFILLED_V1":
                        trusted_backfilled += 1
                    elif _row_canonicalization_state == "UNTRUSTED_LEGACY":
                        untrusted_legacy += 1
                        rows_excluded += 1
                        canonicalization_failures += 1
                        self._untrusted_legacy_tickers.add(fill.market_ticker)
                        try:
                            from merid.event_venues.kalshi.position_cache import get_position_cache
                            get_position_cache().require_rest_reconciliation(
                                fill.market_ticker,
                                reason=f"untrusted_legacy_fill:{fill.fill_id}",
                            )
                        except Exception as recon_err:
                            logger.debug("Could not require REST reconciliation: %s", recon_err)
                        logger.warning(
                            "[FILLS-LEDGER-LOAD] UNTRUSTED_LEGACY fill quarantined: "
                            "fill_id=%s market=%s - excluded from live position replay",
                            fill.fill_id, fill.market_ticker,
                        )
                    elif _row_canonicalization_state == "UNTRUSTED_RAW":
                        rows_excluded += 1
                        canonicalization_failures += 1

                loaded = len(rows) - skipped_test
                _rst["decode_apply_s"] = round(_time.monotonic() - _rd, 3)
                if skipped_test:
                    logger.warning(
                        "Filtered %d test-fixture fills from DB (prefixes: %s)",
                        skipped_test, ", ".join(_TEST_FILL_PREFIXES[:3]) + "..."
                    )

                # 2026-08-27: Rebuild the live-router promotion index after a restart
                # so authoritative HTTP/WS fills that arrive again can be deduplicated
                # against the provisional live-router record persisted to the DB.
                # Prefer the authoritative (non-live_router) fill id when one already
                # exists for the same order; otherwise point to the provisional id.
                for _fill in list(self._fills.values()):
                    if _fill.order_id and _fill.fill_id.startswith("live_router_"):
                        _auth_ids = [
                            fid
                            for fid in self._fills_by_order.get(_fill.order_id, [])
                            if fid and not fid.startswith("live_router_")
                        ]
                        if _auth_ids:
                            self._live_router_fill_ids[_fill.order_id] = _auth_ids[0]
                        else:
                            self._live_router_fill_ids[_fill.order_id] = _fill.fill_id

                # 2026-09-15: Re-canonicalize rows with stale canonicalization version.
                # Live-router fills and rows persisted before the V2 canonicalizer may
                # have been written in counterparty form; replaying them through the
                # current _parse_fill and re-computing proceeds fixes realized PnL and
                # prevents duplicate/phantom position effects on the next restart.
                _backfilled = await self._backfill_canonical_from_raw(db)
                if _backfilled:
                    logger.info("[FILLS-LEDGER-BACKFILL] re-canonicalized %d rows", _backfilled)

                # Quarantine stale live-router provisional rows that already have an
                # authoritative exchange fill.  These rows leak into the DB from older
                # router builds and can inflate realized PnL if left in place.
                # P4: quarantined to _superseded_mirror_fills, never DB-deleted.
                _quarantined = await self._delete_stale_live_router_rows(db)
                if _quarantined:
                    logger.info("[FILLS-LEDGER-BACKFILL] quarantined %d stale live-router rows (DB rows retained)", _quarantined)

                # Drain deferred execution-proceeds repairs before the one-shot
                # settlement flush below so the durable snapshot contains both
                # execution and settlement corrections.
                self._flush_deferred_proceeds_repairs()

                # Repair settlement pseudo-rows whose quantities/payouts were
                # synthesized from the inverted pre-V5 exposure model.  This is
                # residual-aware and runs only for markets whose execution
                # economics actually changed in the canonical backfill.
                _settlement_repaired = 0
                _settlement_markets = set(getattr(self, "_last_canonical_backfill_changed_markets", set()) or set())
                if _settlement_markets:
                    _settlement_repaired = await self._repair_settlement_rows_after_canonicalization(_settlement_markets)
                    if _settlement_repaired:
                        logger.info(
                            "[FILLS-LEDGER-BACKFILL] repaired %d settlement pseudo-fill rows",
                            _settlement_repaired,
                        )
                        try:
                            # The ordinary writer is not yet running during
                            # startup.  Flush once so inserted/voided settlement
                            # economics are durable even if the process dies
                            # before the first periodic writer pass.
                            await self._flush_to_db()
                        except Exception as flush_exc:
                            logger.warning(
                                "[FILLS-LEDGER-BACKFILL] settlement repair flush failed; writer will retry: %s",
                                flush_exc,
                            )

                self._last_migration_summary = {
                    "legacy_rows_total": legacy_rows_total,
                    "trusted_backfilled_rows": trusted_backfilled,
                    "untrusted_legacy_rows": untrusted_legacy,
                    "rows_excluded_from_live_replay": rows_excluded,
                    "canonicalization_failures": canonicalization_failures,
                    "untrusted_legacy_tickers": sorted(self._untrusted_legacy_tickers),
                }
                logger.info(
                    "[FILLS-LEDGER-MIGRATION-SUMMARY] total=%d trusted_backfilled=%d "
                    "untrusted_legacy=%d excluded_from_replay=%d canonicalization_failures=%d "
                    "untrusted_tickers=%s",
                    legacy_rows_total,
                    trusted_backfilled,
                    untrusted_legacy,
                    rows_excluded,
                    canonicalization_failures,
                    sorted(self._untrusted_legacy_tickers),
                )

                # Session-based PnL tracking: rebuild session PnL from loaded fills
                _rp = _time.monotonic()
                self.rebuild_session_pnl_from_fills()
                _rst["pnl_rebuild_s"] = round(_time.monotonic() - _rp, 3)
                _rst["total_s"] = round(_time.monotonic() - _rt0, 3)
                logger.info(
                    "Loaded %d fills from database — restore_stages=%s",
                    loaded, _rst,
                )

                self._load_complete = True
                return loaded
        except Exception as e:
            self._last_load_error = str(e)
            logger.warning(
                "No existing fills DB or load error: %s — restore_stages=%s",
                e, _rst, exc_info=True,
            )
            return 0

    def get_migration_summary(self) -> Dict[str, Any]:
        """Return the most recent canonicalization migration/reload summary.

        Populated by `_init_sqlite` / `_init_postgres` migrations and by
        `load_from_db()`.  Callers should inspect this before re-enabling live
        entries to confirm all active tickers are trusted and reconciled.
        """
        return dict(self._last_migration_summary)

    def get_untrusted_legacy_tickers(self) -> List[str]:
        """Tickers with at least one UNTRUSTED_LEGACY fill loaded from the ledger."""
        return sorted(self._untrusted_legacy_tickers)


# Profile-aware singleton accessor to prevent legacy/production contamination
_ledgers: Dict[str, Optional[KalshiFillsLedger]] = {}
_ledger_lock = threading.Lock()


def get_fills_ledger(profile: Optional[str] = None) -> KalshiFillsLedger:
    """Get the profile-aware singleton KalshiFillsLedger instance.

    Args:
        profile: Optional profile name. If None, uses current MERID_PROFILE env var.
                This ensures legacy and production stacks get separate instances.

    Returns:
        KalshiFillsLedger instance for the specified profile.
    """
    import os
    if profile is None:
        profile = os.getenv("MERID_PROFILE", "default")

    global _ledgers
    if profile not in _ledgers or _ledgers[profile] is None:
        with _ledger_lock:
            # Double-checked: verify ledger is still None inside lock
            if profile not in _ledgers or _ledgers[profile] is None:
                _ledgers[profile] = KalshiFillsLedger()
                # Session-based PnL tracking: load session metadata on first access
                _ledgers[profile]._load_session_metadata()
                # Check if we need to start a new session
                _ledgers[profile].start_new_session()
    return _ledgers[profile]


# Convenience exports
__all__ = [
    "KalshiFill",
    "OrderIntent",
    "KalshiFillsLedger",
    "get_fills_ledger",
    "ReconciliationStatus",
]
