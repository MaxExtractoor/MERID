"""
Global Slot Allocator for 15m Kalshi Crypto Trading

Enforces the hard $2.50 exposure cap across all 5 assets with slot-based position management.
Each contract consumes its entry price from the cap, and slots free up on exit.

Key Rules:
- Max 6 contracts per order (hard cap, still bounded by the $2.50 exposure cap)
- Entry price must be 25-80c for ordinary candidates (hard enforcement; env-overridable via
  MERID_MIN_ENTRY_CENTS / MERID_MAX_ENTRY_CENTS)
- Total exposure across all 5 assets ≤ $2.50 (hard enforcement)
- At most 1 live position per asset and 5 live positions globally
- Re-entry allowed when positions close (slot recycling)
- Portfolio-level optimization using numerical methods for optimal allocation
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_FLOOR
from typing import Any, Dict, List, Optional, Tuple
from enum import Enum
import numpy as np

from utils.logger import get_logger

logger = get_logger("merid.risk.global_slot_allocator")


def _get_resolved_or_default() -> Optional[Any]:
    """Return the resolved live config if available, otherwise None."""
    try:
        from merid.config.live_config import get_resolved_live_config

        resolved = get_resolved_live_config(allow_unresolved=True)
        if resolved.resolved:
            return resolved
    except Exception:
        pass
    return None


# Maximum contracts per order under the fixed $2.50 exposure cap.
# Runtime clamps must call get_max_contracts_per_order() so resolved live
# config and env-lowered safety caps cannot be bypassed through a stale import alias.
MAX_CONTRACTS_PER_ORDER = 6


def get_fixed_exposure_cap_usd() -> float:
    """Return the authoritative resolved fixed exposure cap in USD.

    The profile ceiling is $2.50.  Env safety overrides may lower it before the
    startup resolver completes, but must never raise it merely because live
    config resolution has not run yet.  If both historical aliases are present,
    use the lower value fail-closed.
    """
    profile_cap = 2.50
    unresolved_fallback_cap = 2.50
    resolved = _get_resolved_or_default()
    if resolved is not None and getattr(resolved, "fixed_exposure_cap_usd", None) is not None:
        return float(resolved.fixed_exposure_cap_usd)

    env_caps = []
    for key in ("MERID_FIXED_EXPOSURE_CAP_USD", "MERID_MAX_EXPOSURE_USD"):
        try:
            raw = os.getenv(key)
            if raw not in (None, ""):
                env_caps.append(float(raw))
        except (TypeError, ValueError):
            continue
    cap = min(env_caps) if env_caps else unresolved_fallback_cap
    return max(0.0, min(float(cap), unresolved_fallback_cap, profile_cap))


def get_max_contracts_per_order() -> int:
    """Return the authoritative resolved per-order contract cap."""
    resolved = _get_resolved_or_default()
    if resolved is not None and getattr(resolved, "max_contracts_per_order", None) is not None:
        return int(resolved.max_contracts_per_order)
    try:
        # The profile ceiling is fail-closed when live config has not resolved:
        # env may lower the safety cap early, but must never raise it merely
        # because startup ordering left the resolver unavailable.
        env_cap = int(os.getenv("MERID_MAX_CONTRACTS_PER_ORDER", str(MAX_CONTRACTS_PER_ORDER)))
        return min(env_cap, int(MAX_CONTRACTS_PER_ORDER))
    except (TypeError, ValueError):
        return int(MAX_CONTRACTS_PER_ORDER)


def get_max_positions_per_asset() -> int:
    """Return the authoritative resolved per-asset position cap.

    Position-count limits are safety constraints, not sizing targets.  The
    one-position-per-asset invariant is the conservative fallback before live
    config resolution; env may lower or explicitly confirm it, but may never
    raise the profile ceiling.
    """
    resolved = _get_resolved_or_default()
    if resolved is not None and getattr(resolved, "max_positions_per_asset", None) is not None:
        return max(1, int(resolved.max_positions_per_asset))
    try:
        env_cap = int(os.getenv("MERID_MAX_POSITIONS_PER_ASSET", "1"))
        return max(1, min(env_cap, 1))
    except (TypeError, ValueError):
        return 1


def get_max_concurrent_positions() -> int:
    """Return the authoritative global live-position cardinality cap.

    Five crypto series x one position per asset implies five, but the global
    cap is enforced independently at the allocator chokepoint so a future
    per-asset increase or an unexpected asset cannot silently expand portfolio
    cardinality.  Pre-resolution defaults fail closed at five.
    """
    resolved = _get_resolved_or_default()
    if resolved is not None and getattr(resolved, "max_concurrent_positions", None) is not None:
        return max(1, int(resolved.max_concurrent_positions))
    try:
        env_cap = int(os.getenv("MERID_MAX_CONCURRENT_POSITIONS", "5"))
        return max(1, min(env_cap, 5))
    except (TypeError, ValueError):
        return 5


class SlotStatus(Enum):
    """Status of a position slot."""
    AVAILABLE = "available"
    OCCUPIED = "occupied"
    PENDING_EXIT = "pending_exit"


_EXPOSURE_USD_QUANTUM = Decimal("0.000001")


def _exact_exposure_usd(value: Any) -> float:
    """Round exposure to the executable cash quantum ($0.000001).

    Kalshi quantities are centi-contracts and fixed-point dollar prices may
    carry up to 4 decimal places on sub-cent markets.  One centi-contract at a
    $0.0001 price increment is therefore $0.000001 of cash exposure.  The older
    $0.0001 quantum implicitly assumed integer-cent execution prices and
    requantized real mixed/sub-cent fills by up to half a centi-cent per slot.
    """
    return float(
        Decimal(str(value)).quantize(_EXPOSURE_USD_QUANTUM)
    )




def _exact_price_cents(value: Any) -> Optional[float]:
    """Normalize a decimal-cent price without integer-cents truncation."""
    try:
        price = Decimal(str(value))
    except Exception:
        return None
    if not price.is_finite():
        return None
    return float(price.quantize(Decimal("0.0001")))


def _is_centi_contract_grid(value: Any) -> bool:
    """Return True only for positive quantities on Kalshi's 0.01ct grid."""
    try:
        count = Decimal(str(value))
    except Exception:
        return False
    if not count.is_finite() or count <= 0:
        return False
    centi = count * Decimal("100")
    return centi == centi.to_integral_value()


@dataclass
class PositionSlot:
    """A single position slot in the global allocator."""
    slot_id: str
    agent_id: str
    asset: str
    ticker: str
    entry_price_cents: float
    entry_time: float
    status: SlotStatus = SlotStatus.OCCUPIED
    count: float = 1.0  # number of contracts represented by this slot
    # Terminal fill economics may be volume-weighted across mixed execution
    # prices.  The integer limit-price fields cannot represent that exact cash
    # basis; while the slot is still a pre-fill/working reservation this stays
    # None and exposure remains the worst-case count*limit reservation.
    cost_basis_usd: Optional[float] = None
    decision_lane: Optional[str] = None

    @property
    def exposure_usd(self) -> float:
        """Kalshi position value in USD (cash notional, not par).

        The global exposure cap tracks cash at risk for a position.  Before
        terminal fill evidence exists that is the worst-case reservation
        (count × limit price); after terminal execution it is the exact
        executed/residual cost basis when available.
        """
        if self.cost_basis_usd is not None:
            return _exact_exposure_usd(self.cost_basis_usd)
        return _exact_exposure_usd(
            Decimal(str(self.count)) * Decimal(str(self.entry_price_cents)) / Decimal("100")
        )


# Backwards-compatible alias used by legacy test suites.
Slot = PositionSlot

# Lane price domains are defined on the executable ASK; a post-only bid
# rests up to the spread below it.  Ten cents covers the widest observed
# own-side spread on these books while still bounding the sanity check.
_LANE_BID_SPREAD_ALLOWANCE_CENTS = 10


def _lane_entry_band_cents(decision_lane: Optional[str]) -> Optional[Tuple[float, float]]:
    """Bounded admission lanes carry their own verified price band, wider
    than the profile entry range (25-80c).  A lane-stamped request was
    admitted inside that band by its own gate; re-checking it against the
    generic profile range would reject canonical-valid lane orders (e.g.
    a pinned_fav 92-98c intent died as ``slot_allocation_error`` once the
    submit-time EV revalidation was fixed, 2026-10-20).  Returns None for
    ordinary candidates, which keep the profile band."""
    if not decision_lane:
        return None
    decision_lane = str(decision_lane).strip().lower()
    if not decision_lane:
        return None
    try:
        if decision_lane == "pinned_fav":
            from merid.prediction import directional_regime as _dr
            return float(_dr._pinned_fav_lo()), float(_dr._pinned_fav_hi())
        if decision_lane == "window_quota":
            from merid.prediction import window_quota as _wq
            return float(_wq.quota_price_lo()), float(_wq.quota_price_hi())
        if decision_lane == "settlement_convergence":
            from merid.prediction.trade_decision import (
                MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS,
            )
            # 2026-12-04: floor the band at the lane's own minimum price
            # (MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS, 90) instead of the
            # global 25c floor — defense-in-depth mirroring the admission
            # gate; a sub-90 "settlement" intent reaching the allocator is
            # already evidence of an upstream leak and should die here too.
            try:
                _sz_lo = int(float(os.environ.get(
                    "MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS", "90")))
            except Exception:
                _sz_lo = 90
            return (
                max(GlobalSlotAllocator.MIN_ENTRY_CENTS, _sz_lo),
                float(MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS),
            )
        if decision_lane == "current_build_provisional":
            # 2026-11-08: the provisional lane's approved domain is
            # 20-89c executable ask — wider than the profile 25-80c band.
            # Lane-owned admissions above 80c were dying here as
            # slot_allocation_failed despite clearing their own gates.
            # The domain bounds the ASK; a bid-priced (post-only) order
            # rests below it, so the lower bound carries a spread
            # allowance — admission already enforced the ask domain.
            from merid.prediction.current_build_provisional import (
                domain_price_max_cents,
                domain_price_min_cents,
            )
            return (
                max(1, float(domain_price_min_cents()) - _LANE_BID_SPREAD_ALLOWANCE_CENTS),
                float(domain_price_max_cents()) - 1,
            )
        if decision_lane == "threshold_cell":
            # Union of the registered cell price bands (half-open max, so
            # the allocator bound is max-1) minus the same bid-basis
            # spread allowance.  The specific cell's own [min,max) band
            # was already enforced at admission; this is the lane-domain
            # sanity bound, same trust model as the settlement lane's
            # MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS.
            from merid.prediction.threshold_cells import THRESHOLD_CELLS
            if not THRESHOLD_CELLS:
                return None
            return (
                max(
                    1,
                    min(float(c.price_min_cents) for c in THRESHOLD_CELLS)
                    - _LANE_BID_SPREAD_ALLOWANCE_CENTS,
                ),
                max(float(c.price_max_cents) for c in THRESHOLD_CELLS) - 1,
            )
        if decision_lane == "evidence_cell_escape":
            # Escape admissions live inside the same bounded live-entry
            # domain as the provisional lane (20-89c ask); they carry no
            # narrower verified band of their own.
            from merid.prediction.current_build_provisional import (
                domain_price_max_cents,
                domain_price_min_cents,
            )
            return (
                max(1, float(domain_price_min_cents()) - _LANE_BID_SPREAD_ALLOWANCE_CENTS),
                float(domain_price_max_cents()) - 1,
            )
        if decision_lane in ("canary_taker", "canary_maker"):
            # 2026-12-21 (operator directive): the canary measurement probe
            # spans the full 1-99c executable range.  Without this entry the
            # canonical side-aware collar (YES 10-95 / NO 25-95) re-vetoed
            # lane-owned admissions at every enforcement layer — mid-window
            # 75c+ and sub-floor admissions died pre-wire, which is why the
            # lane's fills concentrated in the late-window deep tail (the
            # objective settlement-zone clause was the only thing saving
            # them).  The probe's edge window (net >= 0.25c after fees,
            # below the dynamic threshold), core safety gates, per-window
            # dedupe, 1-contract sizing, and the daily cap are the bounds —
            # the price collar is not one of them.
            return (1, 99)
        if decision_lane == "marginal_band":
            # 50-89c executable (ask) band per the rescue contract; the
            # emm route rests at the bid below it.
            return (50 - _LANE_BID_SPREAD_ALLOWANCE_CENTS, 89)
        if decision_lane == "empirical_marginal_maker":
            # Experiment-A domain is 50<=p<90c executable ask, bid-priced
            # post-only — the same shape as marginal_band's band.  Without
            # this entry the lane's 80-89c admissions fell through to the
            # profile band (max 80c) and died at the allocator.
            from merid.prediction.trade_decision import (
                EMM_PRICE_HI_CENTS,
                EMM_PRICE_LO_CENTS,
            )
            return (
                max(
                    1,
                    float(EMM_PRICE_LO_CENTS) - _LANE_BID_SPREAD_ALLOWANCE_CENTS,
                ),
                float(EMM_PRICE_HI_CENTS) - 1,
            )
        if decision_lane == "late_edge_probe":
            # Lane domain is 10-69.99c own-side bid, TTE 60-120s, post-only —
            # bids rest below the ask-domain floor, so the lower bound
            # carries the same spread allowance the other bid-basis lanes
            # use.  Without this entry the 10-24c sliver fell through to
            # the profile band (min 25c) and died at the allocator.
            from merid.prediction import directional_regime as _dr_lep
            return (
                max(
                    1,
                    float(_dr_lep._late_edge_probe_lo())
                    - _LANE_BID_SPREAD_ALLOWANCE_CENTS,
                ),
                float(_dr_lep._late_edge_probe_hi()),
            )
        if decision_lane == "trend_yes_hi":
            from merid.prediction import directional_regime as _dr_tcb
            return (
                max(
                    1,
                    float(_dr_tcb._trend_yes_hi_lo())
                    - _LANE_BID_SPREAD_ALLOWANCE_CENTS,
                ),
                float(_dr_tcb._trend_yes_hi_hi()),
            )
        if decision_lane == "cheap_tail_canary":
            return (
                float(os.environ.get("MERID_CHEAP_TAIL_CANARY_MIN_PRICE_CENTS", "20")),
                float(os.environ.get("MERID_CHEAP_TAIL_CANARY_MAX_PRICE_CENTS", "34")),
            )
        if decision_lane == "drift_fav":
            from merid.prediction import drift_lane as _dl_alloc
            return float(_dl_alloc.drift_price_lo()), float(_dl_alloc.drift_price_hi())
        if decision_lane == "cheap_no_settle":
            from merid.prediction import drift_lane as _dl_alloc
            return float(_dl_alloc.cheap_no_price_lo()), float(_dl_alloc.cheap_no_price_hi())
        if decision_lane == "late_taker_ioc":
            from merid.prediction import drift_lane as _dl_alloc
            return float(_dl_alloc.late_taker_price_lo()), float(_dl_alloc.late_taker_price_hi())
        if decision_lane == "reversal_scalp":
            from merid.prediction import directional_regime as _dr_rev_alloc
            return float(_dr_rev_alloc._rev_price_lo()), float(_dr_rev_alloc._rev_price_hi())
        if decision_lane == "momentum_band":
            return 50, 79
        if decision_lane == "maker_bid":
            from merid.prediction import directional_regime as _dr_mb_alloc
            _resolved = _get_resolved_or_default()
            _generic_lo = (
                float(_resolved.min_entry_cents)
                if _resolved is not None
                else float(GlobalSlotAllocator.MIN_ENTRY_CENTS)
            )
            return (
                _generic_lo,
                float(_dr_mb_alloc.moneyness_max_entry_price_cents()),
            )
    except Exception:
        return None
    return None


def has_lane_entry_band(decision_lane: Optional[str]) -> bool:
    """Return True when ``decision_lane`` is a registered lane-owned price domain."""
    return _lane_entry_band_cents(decision_lane) is not None


def entry_price_band_cents(decision_lane: Optional[str] = None) -> Tuple[float, float]:
    """Resolve the authoritative admission-price band for an entry.

    Lane-owned orders use their lane band *exclusively*; ordinary/unlaned
    entries use the resolved generic profile band (25-80c in production), with
    the conservative pre-resolution allocator collar as fallback.  The legacy
    ``formula`` provenance label denotes ordinary unlaned flow.  Unknown
    non-empty lane labels fail closed through an empty band rather than being
    silently treated as ordinary flow.  This helper is the shared replacement
    for the historical canonical-collar-plus-lane-fallback pattern, which
    incorrectly let a lane order inside the generic range bypass its own
    narrower band.
    """
    lane_band = _lane_entry_band_cents(decision_lane)
    if lane_band is not None:
        return float(lane_band[0]), float(lane_band[1])
    # ``formula`` is the legacy threshold-provenance label for ordinary,
    # unlaned flow; it is not a lane-ownership claim.  Treat it as unlaned
    # here while every other non-empty unknown label remains fail-closed.
    if decision_lane and str(decision_lane).strip().lower() != "formula":
        # A non-empty lane label is an ownership claim.  If it is not in the
        # lane-band registry, treating it as an ordinary candidate would fail
        # open across the generic collar and could over-widen a typo or a new
        # lane deployed before its registry entry.  Return an empty band so
        # every caller rejects fail-closed until the lane is registered.
        return (1, 0)
    resolved = _get_resolved_or_default()
    if resolved is not None:
        return float(resolved.min_entry_cents), float(resolved.max_entry_cents)
    return float(GlobalSlotAllocator.MIN_ENTRY_CENTS), float(GlobalSlotAllocator.MAX_ENTRY_CENTS)


@dataclass
class AllocationRequest:
    """Request for slot allocation."""
    agent_id: str
    asset: str
    ticker: str
    entry_price_cents: float
    edge_pct: float
    spread_cents: int
    confidence: float = 0.5  # Model confidence (0.0-1.0) for priority/tiebreaker
    is_exit_order: bool = False  # CRITICAL: Exit orders bypass slot allocation
    count: float = 1.0  # Contract count (default 1.0, used for validation)
    request_time: float = field(default_factory=time.time)
    decision_lane: Optional[str] = None  # bounded lanes carry their own price band

    def __post_init__(self):
        """Validate request parameters."""
        max_contracts = get_max_contracts_per_order()
        min_entry_cents, max_entry_cents = entry_price_band_cents(self.decision_lane)

        # Kalshi V2 supports fractional contracts down to 0.01 (one centi-contract).
        # Reject sub-minimal or non-positive sizes, but allow sub-one-contract entries
        # when the fixed exposure cap only permits a fractional position.
        _count_dec = Decimal(str(self.count))
        _quantum = Decimal("0.01")
        if _count_dec < _quantum:
            raise ValueError(f"count>=0.01 required, got count={self.count}")
        if not _is_centi_contract_grid(self.count):
            raise ValueError(
                f"count must be on the 0.01-contract executable grid, got count={self.count}"
            )
        # Only validate entry price and per-order count cap for entry orders.
        # Exit orders can be at any price and may exceed 2 contracts to close a position.
        if not self.is_exit_order:
            if not (_quantum <= _count_dec <= max_contracts):
                raise ValueError(
                    f"Entry orders must have count between 0.01 and {max_contracts}, got count={self.count}"
                )
            if self.entry_price_cents < min_entry_cents or self.entry_price_cents > max_entry_cents:
                raise ValueError(
                    f"Entry price {self.entry_price_cents}c outside allowed range [{min_entry_cents}, {max_entry_cents}]"
                )
            # Validate confidence range
            if not 0.0 <= self.confidence <= 1.0:
                raise ValueError(
                    f"Confidence {self.confidence} outside allowed range [0.0, 1.0]"
                )


def _env_int_or_default(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        return int(default)


class GlobalSlotAllocator:
    """
    Global slot allocator for 15m Kalshi crypto trading.

    Manages an exposure cap across all 5 assets using slot-based allocation.
    Each position consumes its entry price from the cap, and slots are recycled
    when positions exit.

    Thread-safe for concurrent access from multiple agents.

    Pre-resolution class defaults are fail-closed compatibility aliases only:
    env may tighten them, never loosen the production ceiling/collar.  Runtime
    enforcement uses the resolver-backed helpers above.
    """

    # Hard limits (env-overridable only in the safer direction)
    MAX_EXPOSURE_USD = float(get_fixed_exposure_cap_usd())
    MIN_ENTRY_CENTS = max(25, _env_int_or_default("MERID_MIN_ENTRY_CENTS", 25))
    MAX_ENTRY_CENTS = min(80, _env_int_or_default("MERID_MAX_ENTRY_CENTS", 80))
    MAX_CONTRACTS_PER_ORDER = int(get_max_contracts_per_order())
    MAX_POSITIONS_PER_ASSET = int(get_max_positions_per_asset())

    def __init__(self):
        self._lock = threading.RLock()  # Use reentrant lock to prevent deadlock

        # Active position slots
        self._slots: Dict[str, PositionSlot] = {}  # slot_id -> PositionSlot

        # Allocation statistics
        self._total_requests = 0
        self._total_allocations = 0
        self._total_rejections = 0
        self._total_releases = 0

        # Prefer the resolved live config; fall back to class defaults.
        resolved = _get_resolved_or_default()
        if resolved is not None:
            self.max_exposure_usd = float(resolved.fixed_exposure_cap_usd)
            self.min_entry_cents = int(resolved.min_entry_cents)
            self.max_entry_cents = int(resolved.max_entry_cents)
            self.max_contracts_per_order = int(resolved.max_contracts_per_order)
            self.max_positions_per_asset = int(resolved.max_positions_per_asset)
            self.max_concurrent_positions = int(resolved.max_concurrent_positions)
        else:
            self.max_exposure_usd = get_fixed_exposure_cap_usd()
            self.min_entry_cents = self.MIN_ENTRY_CENTS
            self.max_entry_cents = self.MAX_ENTRY_CENTS
            self.max_contracts_per_order = get_max_contracts_per_order()
            self.max_positions_per_asset = get_max_positions_per_asset()
            self.max_concurrent_positions = get_max_concurrent_positions()

        logger.info(
            "[SLOT-ALLOCATOR] Initialized with max_exposure=$%.2f, "
            "entry_range=[%dc-%dc], max_contracts=%d",
            self.max_exposure_usd, self.min_entry_cents,
            self.max_entry_cents, self.max_contracts_per_order
        )
    
    def get_available_exposure(self) -> float:
        """Get available exposure in USD."""
        with self._lock:
            total_exposure = _exact_exposure_usd(sum(slot.exposure_usd for slot in self._slots.values()))
            available = _exact_exposure_usd(self.max_exposure_usd - total_exposure)
            return max(0.0, available)
    
    def get_total_exposure(self) -> float:
        """Get total current exposure in USD."""
        with self._lock:
            return _exact_exposure_usd(sum(slot.exposure_usd for slot in self._slots.values()))
    
    def get_slot_count(self) -> int:
        """Get number of active position slots."""
        with self._lock:
            return len(self._slots)
    
    def sync_with_position_cache(self) -> int:
        """
        Sync slot allocator with the canonical position cache.

        This method does three things:
        1. Removes slots for positions that no longer exist (orphans).
        2. Updates existing slots to the actual fill price / contract count.
        3. Creates new slots for positions that exist but have no slot.

        Keeping slot exposure in sync with real position notional is the only
        way the hard $1 cap can be enforced on filled, not requested, prices.

        Returns:
            Number of slots changed (added + updated + removed)
        """
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            from merid.event_venues.kalshi.market_filter import (
                extract_asset_from_ticker,
                parse_expiry_from_ticker,
            )

            position_cache = get_position_cache()
            actual_positions = position_cache.get_all_positions()
            now = time.time()
            # 2026-08-22: Allow a bounded buffer after a 15m market's parsed expiry
            # before treating a slot as stale.  This prevents us from holding
            # exposure for contracts that should have settled/closed.
            # 2026-11-09: 600s held the per-asset slot ~10min into the NEXT 15m
            # window after settlement (~3s post-close), starving that asset's
            # next entries.  2026-12-21: 120s still consumed 13% of the next
            # window even though expiry fixes the settlement outcome and ends
            # market risk.  The default is now 15s for clock/boundary skew only;
            # cash-lock is handled by collateral checks, not exposure cardinality.
            EXPIRY_BUFFER_SECONDS = float(
                os.environ.get("MERID_SLOT_EXPIRY_BUFFER_SECONDS", "15")
            )

            def _slot_market_expired(ticker: str) -> bool:
                expiry_ts = parse_expiry_from_ticker(ticker)
                return expiry_ts > 0.0 and now > expiry_ts + EXPIRY_BUFFER_SECONDS

            with self._lock:
                changed = 0

                # Map actual positions by ticker for slot matching.
                # Defensive: position_cache.get_all_positions() returns either a dict
                # mapping market_id -> position, or a list of positions.
                if actual_positions is None:
                    actual_positions = []
                if isinstance(actual_positions, dict):
                    position_list = list(actual_positions.values())
                else:
                    position_list = list(actual_positions)

                position_by_ticker = {
                    pos.market_id: pos for pos in position_list
                }

                # Track which positions have a matching slot.
                tickers_with_slot = set()

                # 1. Reconcile / remove existing slots.
                for slot_id, slot in list(self._slots.items()):
                    pos = position_by_ticker.get(slot.ticker)

                    # CRITICAL FIX (2026-08-22): Remove slots for markets that have
                    # already expired and passed the settlement buffer.  15m crypto
                    # contracts should not leave exposure allocated after expiry; the
                    # fills_ledger and position cache alone cannot always clean these
                    # up because settlement does not generate a closing fill.  This
                    # prevents phantom exposure from blocking new entries.
                    if _slot_market_expired(slot.ticker):
                        logger.warning(
                            "[SLOT-ALLOCATOR] Removed expired-market slot: slot_id=%s "
                            "ticker=%s agent=%s age=%.0fs",
                            slot_id, slot.ticker, slot.agent_id,
                            now - slot.entry_time
                        )
                        del self._slots[slot_id]
                        self._total_releases += 1
                        changed += 1
                        continue

                    if pos is None or abs(float(getattr(pos, "contracts", 0) or 0)) <= 0:
                        # A missing position is NOT proof that the slot is
                        # orphaned.  Slots are deliberately allocated before
                        # submission to close allocation races, and a resting
                        # order may have no fills for minutes while still
                        # representing executable exposure.  Terminal zero-fill
                        # orders are released explicitly by the router/resting
                        # monitor; position-close paths release by ticker.
                        # Treating absence from the position cache as terminal
                        # evidence silently erased every pre-fill/working
                        # reservation on the next sizing pass and reopened the
                        # fixed-exposure cap.  Retain the reservation unless
                        # the market expiry rule above terminalizes it.
                        logger.debug(
                            "[SLOT-ALLOCATOR] Retaining pre-fill/working slot without position evidence: "
                            "slot_id=%s ticker=%s agent=%s",
                            slot_id, slot.ticker, slot.agent_id,
                        )
                        continue

                    tickers_with_slot.add(pos.market_id)

                    # Derive the actual fill price from position cache.
                    # Keep centi-contract precision: truncating to int both
                    # undercounts multi-contract positions (2.5 -> 2, understates
                    # cap usage) and over-counts fractional ones (0.5 -> 1).
                    pos_count = max(round(abs(float(pos.contracts)), 2), 0.01)
                    if pos.avg_price_cents is not None and pos.avg_price_cents > 0:
                        fill_price_cents = float(pos.avg_price_cents)
                    elif pos.notional_usd and pos_count > 0:
                        fill_price_cents = float(pos.notional_usd) * 100.0 / pos_count
                    else:
                        fill_price_cents = slot.entry_price_cents

                    # Position-cache quantity is filled quantity only.  It cannot
                    # prove that the unfilled residual of a working order is dead,
                    # so a partial position must not shrink the original reservation
                    # and reopen cap capacity that the residual may still consume.
                    # Terminal partials are shrunk explicitly by the router/resting
                    # monitor through update_slot_fill_price().  Once position size
                    # covers the full reserved count, however, the residual is
                    # necessarily dead/filled and the slot can move to actual fill
                    # economics.  Until then retain the reserved count/price; only
                    # upward evidence (larger position or worse observed cost) may
                    # increase the reservation.
                    terminal_cost_basis = slot.cost_basis_usd is not None
                    prorated_cost_basis = slot.cost_basis_usd
                    if pos_count + 1e-9 >= slot.count:
                        synced_count = pos_count
                        synced_price_cents = fill_price_cents
                        if pos_count > slot.count + 1e-9 and slot.cost_basis_usd is not None:
                            # Exact terminal basis was measured for the old smaller
                            # quantity.  If inventory somehow grows beyond it, that
                            # basis no longer represents the position; fall back to
                            # worst-case count×price rather than under-reserving.
                            prorated_cost_basis = None
                    elif terminal_cost_basis:
                        # Once terminal fill economics are known, the residual of
                        # the original order is already dead.  A smaller position
                        # here is therefore a real partial close, not an ambiguous
                        # still-working residual: release cost basis pro-rata.
                        synced_count = pos_count
                        synced_price_cents = fill_price_cents
                        if slot.count > 0 and slot.cost_basis_usd is not None:
                            prorated_cost_basis = float(_exact_exposure_usd(
                                Decimal(str(slot.cost_basis_usd))
                                * Decimal(str(pos_count))
                                / Decimal(str(slot.count))
                            ))
                    else:
                        synced_count = slot.count
                        synced_price_cents = max(slot.entry_price_cents, fill_price_cents)

                    if (slot.entry_price_cents != synced_price_cents or
                            slot.count != synced_count or
                            slot.cost_basis_usd != prorated_cost_basis):
                        old_price = slot.entry_price_cents
                        old_count = slot.count
                        old_cost_basis = slot.cost_basis_usd
                        slot.entry_price_cents = synced_price_cents
                        slot.count = synced_count
                        slot.cost_basis_usd = prorated_cost_basis
                        logger.info(
                            "[SLOT-ALLOCATOR] Updated slot from position cache: "
                            "slot_id=%s ticker=%s old_price=%dc old_count=%s "
                            "old_cost_basis=%s new_price=%dc new_count=%s new_cost_basis=%s",
                            slot_id, slot.ticker, old_price, old_count,
                            old_cost_basis, synced_price_cents, synced_count,
                            prorated_cost_basis,
                        )
                        changed += 1

                # 2. Create slots for positions that do not have one.
                for ticker, pos in position_by_ticker.items():
                    if ticker in tickers_with_slot:
                        continue

                    # Do not allocate slots for closed (zero-contract) positions.
                    if abs(float(getattr(pos, "contracts", 0) or 0)) <= 0:
                        continue

                    # Do not allocate slots for positions in already-expired markets.
                    # The position cache may still hold a settled/phantom position;
                    # creating a slot for it would consume the $1 cap unnecessarily.
                    if _slot_market_expired(ticker):
                        logger.warning(
                            "[SLOT-ALLOCATOR] Skipping expired-market position: ticker=%s agent=%s",
                            ticker, pos.agent_id if pos else "unknown"
                        )
                        continue

                    pos_count = max(round(abs(float(pos.contracts)), 2), 0.01)
                    if pos.avg_price_cents is not None and pos.avg_price_cents > 0:
                        fill_price_cents = float(pos.avg_price_cents)
                    elif pos.notional_usd and pos_count > 0:
                        fill_price_cents = float(pos.notional_usd) * 100.0 / pos_count
                    else:
                        # Restart reconstruction with a live position but no
                        # usable cost evidence must not under-reserve an
                        # expensive favorite at the legacy 50c midpoint.  The
                        # conservative executable worst case is 99c until the
                        # cache/fills ledger republishes exact cost evidence.
                        fill_price_cents = 99.0

                    asset = extract_asset_from_ticker(ticker) or "UNKNOWN"
                    new_slot_id = (
                        f"{pos.agent_id or asset}_{asset}_{int(time.time() * 1000)}"
                    )
                    # A cache-reconstructed position is terminal executed
                    # inventory, not a pre-fill reservation.  Preserve its exact
                    # residual entry cost when available; the integer average
                    # price is display/fallback evidence and cannot represent
                    # sub-cent or mixed-price executions.
                    exact_cost_basis = None
                    try:
                        _pos_cost = Decimal(str(
                            getattr(pos, "entry_price_cost_usd", 0) or 0
                        ))
                        if _pos_cost.is_finite() and _pos_cost > 0:
                            exact_cost_basis = float(_exact_exposure_usd(_pos_cost))
                    except Exception:
                        exact_cost_basis = None
                    new_slot = PositionSlot(
                        slot_id=new_slot_id,
                        agent_id=pos.agent_id or f"{asset}_15M",
                        asset=asset,
                        ticker=ticker,
                        entry_price_cents=fill_price_cents,
                        entry_time=time.time(),
                        status=SlotStatus.OCCUPIED,
                        count=pos_count,
                        cost_basis_usd=exact_cost_basis,
                    )
                    self._slots[new_slot_id] = new_slot
                    self._total_allocations += 1
                    logger.info(
                        "[SLOT-ALLOCATOR] Created slot from position cache: "
                        "slot_id=%s ticker=%s agent=%s price=%dc count=%s",
                        new_slot_id, ticker, new_slot.agent_id,
                        fill_price_cents, pos_count
                    )
                    changed += 1

                if changed > 0:
                    total_exposure = self.get_total_exposure()
                    available = self.get_available_exposure()
                    logger.info(
                        "[SLOT-ALLOCATOR] sync_with_position_cache: %d slot changes, "
                        "total_exposure=$%.2f available=$%.2f slot_count=%d",
                        changed, total_exposure, available, len(self._slots)
                    )

                return changed

        except Exception as e:
            logger.warning(
                "[SLOT-ALLOCATOR] sync_with_position_cache failed: %s",
                e
            )
            return 0

    def sync_with_open_orders(self, open_orders: List[Dict[str, Any]]) -> int:
        """Reconstruct/raise slot reservations from venue-open entry orders.

        Slots are process-local, but fixed-cap exposure is venue-real.  After a
        restart there can be a resting buy order with no fill yet: no position
        exists for ``sync_with_position_cache`` to reconstruct, so without this
        pass the fixed cap silently forgets the working order and can admit a
        second entry.  This method is deliberately conservative:

        * only non-terminal BUY orders create exposure (SELL orders reduce it);
        * the original order quantity is reserved, not just the remaining
          quantity, because filled quantity plus the still-working residual is
          bounded by the original order and both are economic exposure;
        * existing slots are never shrunk here — terminal/fill evidence owns
          shrinkage.  Restart reconciliation can only raise a forgotten or
          under-reserved slot.

        Returns the number of slots created or updated.
        """
        if not open_orders:
            return 0
        try:
            from merid.event_venues.kalshi.market_filter import (
                extract_asset_from_ticker,
                parse_expiry_from_ticker,
            )
        except Exception:
            extract_asset_from_ticker = None
            parse_expiry_from_ticker = None

        terminal_statuses = {
            "filled", "executed", "cancelled", "canceled", "rejected",
            "expired", "complete", "closed",
        }
        now = time.time()
        changed = 0

        def _order_terminal(order: Dict[str, Any]) -> bool:
            status = str(order.get("status") or "").strip().lower()
            if status in terminal_statuses:
                return True
            try:
                remaining_cc = order.get("remaining_quantity_cc")
                if remaining_cc is not None and float(remaining_cc) <= 0.0:
                    return True
                remaining_contracts = order.get("remaining_contracts")
                if remaining_contracts is not None and float(remaining_contracts) <= 0.0:
                    return True
            except (TypeError, ValueError):
                pass
            return False

        def _order_count(order: Dict[str, Any]) -> float:
            try:
                qty_cc = order.get("quantity_cc")
                if qty_cc is not None and float(qty_cc) > 0:
                    return max(round(float(qty_cc) / 100.0, 2), 0.01)
            except (TypeError, ValueError):
                pass
            for key in ("initial_contracts", "contracts", "count", "size"):
                try:
                    raw = order.get(key)
                    if raw is not None and float(raw) > 0:
                        return max(round(float(raw), 2), 0.01)
                except (TypeError, ValueError):
                    continue
            return 0.0

        def _order_price_cents(order: Dict[str, Any]) -> int:
            try:
                raw_cents = order.get("price_cents")
                if raw_cents is not None and float(raw_cents) > 0:
                    return int(round(float(raw_cents)))
            except (TypeError, ValueError):
                pass
            try:
                raw_price = order.get("price")
                if raw_price is not None and float(raw_price) > 0:
                    price = float(raw_price)
                    return _exact_price_cents(price * 100.0 if price <= 1.0 else price) or 0.0
            except (TypeError, ValueError):
                pass
            return 0

        with self._lock:
            slots_by_ticker = {
                (slot.ticker or "").strip().upper(): slot
                for slot in self._slots.values()
                if slot.ticker
            }
            for order in open_orders:
                if not isinstance(order, dict):
                    continue
                ticker = str(
                    order.get("market_id") or order.get("ticker") or ""
                ).strip()
                if not ticker or _order_terminal(order):
                    continue
                action = str(order.get("action") or "").strip().lower()
                if action and action != "buy":
                    continue
                if parse_expiry_from_ticker is not None:
                    try:
                        expiry_ts = parse_expiry_from_ticker(ticker)
                        if expiry_ts > 0 and now > expiry_ts:
                            continue
                    except Exception:
                        pass

                count = _order_count(order)
                price_cents = _order_price_cents(order)
                if count < 0.01 or not (0.0 < price_cents < 100.0):
                    logger.warning(
                        "[SLOT-ALLOCATOR] Unable to reconstruct open-order reservation: "
                        "ticker=%s order_id=%s count=%s price_cents=%s",
                        ticker, order.get("order_id"), count, price_cents,
                    )
                    continue

                existing = slots_by_ticker.get(ticker.upper())
                if existing is not None:
                    # A non-terminal open order contradicts terminal fill
                    # economics: the unfilled residual may still consume cash.
                    # Discard exact terminal cost evidence and return to the
                    # conservative worst-case reservation before raising it.
                    if existing.cost_basis_usd is not None:
                        existing.cost_basis_usd = None
                        changed += 1
                        logger.info(
                            "[SLOT-ALLOCATOR] Open-order snapshot restored worst-case reservation: "
                            "slot_id=%s ticker=%s",
                            existing.slot_id, ticker,
                        )
                    new_count = max(float(existing.count), count)
                    new_price = max(float(existing.entry_price_cents), float(price_cents))
                    if new_count != float(existing.count) or new_price != float(existing.entry_price_cents):
                        old_count = existing.count
                        old_price = existing.entry_price_cents
                        existing.count = new_count
                        existing.entry_price_cents = new_price
                        changed += 1
                        logger.info(
                            "[SLOT-ALLOCATOR] Raised slot from open-order snapshot: "
                            "slot_id=%s ticker=%s old_price=%dc old_count=%s "
                            "new_price=%dc new_count=%s",
                            existing.slot_id, ticker, old_price, old_count,
                            new_price, new_count,
                        )
                    continue

                asset = (
                    extract_asset_from_ticker(ticker)
                    if extract_asset_from_ticker is not None else None
                ) or "UNKNOWN"
                order_id = str(order.get("order_id") or "unknown")
                slot_id = f"restored_open_order_{asset}_{order_id[:24]}"
                # Guard against a duplicate order-id collision in the unlikely
                # event two snapshots are stitched together in one process.
                if slot_id in self._slots:
                    slot_id = f"{slot_id}_{int(now * 1000)}"
                slot = PositionSlot(
                    slot_id=slot_id,
                    agent_id=f"{asset}_15M",
                    asset=asset,
                    ticker=ticker,
                    entry_price_cents=price_cents,
                    entry_time=now,
                    status=SlotStatus.OCCUPIED,
                    count=count,
                )
                self._slots[slot_id] = slot
                slots_by_ticker[ticker.upper()] = slot
                changed += 1
                logger.warning(
                    "[SLOT-ALLOCATOR] Restored missing open-order reservation: "
                    "slot_id=%s ticker=%s asset=%s price=%dc count=%s order_id=%s",
                    slot_id, ticker, asset, price_cents, count, order_id,
                )

            if changed:
                logger.info(
                    "[SLOT-ALLOCATOR] sync_with_open_orders: %d slot changes, "
                    "total_exposure=$%.4f available=$%.4f slot_count=%d",
                    changed, self.get_total_exposure(), self.get_available_exposure(),
                    len(self._slots),
                )
        return changed

    def clear_stale_slots(self, max_age_seconds: float = 1800.0) -> int:
        """
        Remove slots that have been occupied longer than ``max_age_seconds``.

        This is a safety net for slots that were not released when a position
        closed (e.g. crashed orders, network failures, partial fills). Removing
        stale slots frees exposure budget for new entries.

        Args:
            max_age_seconds: Maximum age in seconds before a slot is considered stale.

        Returns:
            Number of stale slots removed.
        """
        with self._lock:
            now = time.time()
            cleared = 0
            for slot_id in list(self._slots.keys()):
                slot = self._slots[slot_id]
                if now - slot.entry_time > max_age_seconds:
                    logger.warning(
                        "[SLOT-ALLOCATOR] Removed stale slot: slot_id=%s ticker=%s "
                        "agent=%s age=%.0fs",
                        slot_id, slot.ticker, slot.agent_id,
                        now - slot.entry_time
                    )
                    del self._slots[slot_id]
                    self._total_releases += 1
                    cleared += 1

            if cleared > 0:
                total_exposure = self.get_total_exposure()
                available = self.get_available_exposure()
                logger.info(
                    "[SLOT-ALLOCATOR] clear_stale_slots: removed %d stale slots, "
                    "total_exposure=$%.2f available=$%.2f slot_count=%d",
                    cleared, total_exposure, available, len(self._slots)
                )

            return cleared

    def get_slots_by_asset(self, asset: str) -> List[PositionSlot]:
        """Get all slots for a specific asset."""
        with self._lock:
            return [slot for slot in self._slots.values() if slot.asset == asset]
    
    def _purge_expired_slots_locked(self) -> int:
        """Remove expired-market reservations before cardinality/exposure checks.

        ``sync_with_position_cache`` performs the fuller reconciliation, but the
        allocator is a chokepoint for direct callers too.  Admission checks must
        not depend on that external sync having run first.  Unparseable tickers
        remain reserved fail-closed.
        """
        try:
            from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker

            now = time.time()
            try:
                expiry_buffer_s = float(os.environ.get("MERID_SLOT_EXPIRY_BUFFER_SECONDS", "15"))
            except (TypeError, ValueError):
                expiry_buffer_s = 15.0
            expired_ids = []
            for slot_id, slot in list(self._slots.items()):
                try:
                    expiry_ts = parse_expiry_from_ticker(slot.ticker)
                except Exception:
                    expiry_ts = 0.0
                if expiry_ts > 0 and now > float(expiry_ts) + expiry_buffer_s:
                    expired_ids.append(slot_id)
            for slot_id in expired_ids:
                slot = self._slots.pop(slot_id, None)
                if slot is not None:
                    self._total_releases += 1
                    logger.info(
                        "[SLOT-ALLOCATOR] Purged expired-market slot before allocation: "
                        "slot_id=%s ticker=%s asset=%s",
                        slot_id, slot.ticker, slot.asset,
                    )
            return len(expired_ids)
        except Exception as exc:
            logger.debug("[SLOT-ALLOCATOR] expired-slot purge skipped: %s", exc)
            return 0

    def can_allocate(
        self,
        entry_price_cents: float,
        asset: Optional[str] = None,
        count: float = 1.0,
        decision_lane: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Check if a slot can be allocated for the given entry price.

        Args:
            entry_price_cents: Entry price in cents
            asset: Optional asset symbol for per-asset checks
            count: Number of contracts (default 1.0)
            decision_lane: bounded lanes validate against their own band

        Returns:
            Tuple of (allowed, reason)
        """
        # Direct allocator callers are still chokepoint callers: expired-market
        # reservations cannot consume asset/global cardinality merely because a
        # background sync has not run yet.
        with self._lock:
            self._purge_expired_slots_locked()

        # Check entry price range through the shared authority.  In
        # particular, unknown non-empty lane labels resolve to an empty band
        # and fail closed instead of silently widening to the generic collar.
        _min_entry, _max_entry = entry_price_band_cents(decision_lane)
        if entry_price_cents < _min_entry:
            return False, f"Entry price {entry_price_cents}c below minimum {_min_entry}c"

        if entry_price_cents > _max_entry:
            return False, f"Entry price {entry_price_cents}c above maximum {_max_entry}c"

        if not _is_centi_contract_grid(count):
            return False, f"Contract count {count} is not on the 0.01-contract grid"

        if count > self.max_contracts_per_order:
            return False, (
                f"Contract count {count} exceeds max {self.max_contracts_per_order} "
                f"per order"
            )

        # Check per-asset position limit (2026-07-13: Only 1 position per asset)
        if asset is not None:
            existing_asset_slots = self.get_slots_by_asset(asset)
            if len(existing_asset_slots) >= self.max_positions_per_asset:
                return False, (
                    f"Asset {asset} already has {len(existing_asset_slots)} position(s), "
                    f"max {self.max_positions_per_asset} allowed"
                )

        # Check global concurrent-position cardinality at the allocator itself.
        # The agent grid normally rejects first, but router submissions are the
        # final chokepoint and must enforce the same invariant even if a future
        # caller bypasses the grid.
        active_slot_count = self.get_slot_count()
        if active_slot_count >= int(getattr(self, "max_concurrent_positions", 5)):
            return False, (
                f"Global concurrent position limit reached: {active_slot_count} position(s), "
                f"max {int(getattr(self, 'max_concurrent_positions', 5))} allowed"
            )

        # Check available exposure.  Use cash notional (entry cost) so a one-
        # contract canary fits under a sub-dollar cap and the cap tracks cash
        # at risk, not Kalshi par value.
        # CRITICAL FIX (2026-08-24): Round to 2 decimals to avoid floating-point
        # epsilon causing false "Insufficient exposure" rejections when
        # required and available are equal to the cent.
        required_exposure = _exact_exposure_usd(
            Decimal(str(count)) * Decimal(str(entry_price_cents)) / Decimal("100")
        )
        available = _exact_exposure_usd(self.get_available_exposure())

        if required_exposure > available:
            return False, (
                f"Insufficient exposure: required ${required_exposure:.2f}, "
                f"available ${available:.2f}, total ${self.get_total_exposure():.2f}"
            )

        # 2026-07-13: DISABLED correlation discount to simplify multi-asset position management
        # The correlation discount was causing excessive rejections and interfering with
        # the per-asset position limit and cheapest-price-first selection logic.
        # Re-enable if needed with proper configuration and testing.

        # Check if enough room for one centi-contract after this trade
        if _exact_exposure_usd(available - required_exposure) < 0.01:
            # This is OK - we just won't be able to add another position after this one
            logger.debug(
                "[SLOT-ALLOCATOR] Allocation would leave <$0.01 available: "
                "this is the last possible slot"
            )

        return True, ""
    
    def request_allocation(
        self,
        request: AllocationRequest
    ) -> Tuple[bool, str, Optional[str]]:
        """Atomically validate and reserve a slot allocation.

        The exposure-cap check and insertion must be one critical section.
        Taking the lock only inside each individual operation leaves a
        check-then-act race in which two concurrent entries can both observe
        the same pre-allocation available exposure and collectively exceed the
        fixed cap.  The allocator uses an RLock, so the inner helper may safely
        call the public predicate and acquire the nested insertion lock.
        """
        with self._lock:
            return self._request_allocation_inner(request)

    def _request_allocation_inner(
        self,
        request: AllocationRequest
    ) -> Tuple[bool, str, Optional[str]]:
        """
        Request a slot allocation.

        Args:
            request: AllocationRequest with trade details

        Returns:
            Tuple of (allocated, reason, slot_id)
        """
        self._total_requests += 1
        
        # CRITICAL: Exit orders bypass slot allocation entirely
        # Exit orders reduce exposure, so they should always be allowed
        # This ensures positions can be closed to lock in profits even at full capacity
        if request.is_exit_order:
            logger.info(
                "[SLOT-ALLOCATOR] Exit order bypasses allocation: agent=%s asset=%s ticker=%s",
                request.agent_id, request.asset, request.ticker
            )
            # Return success without allocating a slot
            # Exit orders don't consume slots, they free them
            return True, "EXIT_ORDER_BYPASS", None
        
        # Validate request for entry orders through the same shared authority
        # used by every downstream enforcement layer.
        _min_entry, _max_entry = entry_price_band_cents(getattr(request, "decision_lane", None))
        try:
            if request.entry_price_cents < _min_entry:
                self._total_rejections += 1
                return False, f"Entry price {request.entry_price_cents}c below minimum", None

            if request.entry_price_cents > _max_entry:
                self._total_rejections += 1
                return False, f"Entry price {request.entry_price_cents}c above maximum", None
        except ValueError as e:
            self._total_rejections += 1
            return False, str(e), None

        # Check if allocation is possible
        can_allocate, reason = self.can_allocate(
            request.entry_price_cents, request.asset, count=request.count,
            decision_lane=getattr(request, "decision_lane", None),
        )

        if not can_allocate:
            self._total_rejections += 1
            logger.info(
                "[SLOT-ALLOCATOR] Rejected allocation: agent=%s asset=%s "
                "price=%dc count=%s edge=%.2f%% spread=%dc confidence=%.2f - %s",
                request.agent_id, request.asset, request.entry_price_cents,
                request.count, request.edge_pct, request.spread_cents,
                request.confidence, reason
            )
            return False, reason, None

        # Allocate slot
        # CRITICAL FIX (2026-08-01): Add try-finally to ensure slot cleanup on exceptions
        slot_id = None
        with self._lock:
            try:
                slot_id = f"{request.agent_id}_{request.asset}_{int(time.time() * 1000)}"

                slot = PositionSlot(
                    slot_id=slot_id,
                    agent_id=request.agent_id,
                    asset=request.asset,
                    ticker=request.ticker,
                    entry_price_cents=request.entry_price_cents,
                    entry_time=request.request_time,
                    status=SlotStatus.OCCUPIED,
                    count=request.count,
                    decision_lane=getattr(request, "decision_lane", None),
                )

                self._slots[slot_id] = slot
                self._total_allocations += 1
                
                total_exposure = self.get_total_exposure()
                available = self.get_available_exposure()
                
                logger.info(
                    "[SLOT-ALLOCATOR] Allocated slot: slot_id=%s agent=%s asset=%s "
                    "ticker=%s price=%dc count=%s edge=%.2f%% spread=%dc confidence=%.2f "
                    "total_exposure=$%.2f available=$%.2f slot_count=%d",
                    slot_id, request.agent_id, request.asset, request.ticker,
                    request.entry_price_cents, request.count, request.edge_pct,
                    request.spread_cents, request.confidence, total_exposure, available,
                    len(self._slots)
                )
                
                return True, "", slot_id
                
            except Exception as e:
                # CRITICAL FIX (2026-08-01): Ensure slot cleanup on exception
                logger.error("[SLOT-ALLOCATOR] Exception during allocation: %s", e)
                if slot_id and slot_id in self._slots:
                    del self._slots[slot_id]
                    logger.warning("[SLOT-ALLOCATOR] Cleaned up partially allocated slot: %s", slot_id)
                return False, f"Allocation failed: {str(e)}", None
    
    def release_slot(self, slot_id: str, exit_price_cents: Optional[int] = None) -> bool:
        """
        Release a slot (position closed).
        
        Args:
            slot_id: Slot identifier
            exit_price_cents: Optional exit price for PnL tracking
            
        Returns:
            True if slot was released, False if not found
        """
        with self._lock:
            if slot_id not in self._slots:
                logger.warning("[SLOT-ALLOCATOR] Slot not found for release: %s", slot_id)
                return False
            
            slot = self._slots.pop(slot_id)
            self._total_releases += 1
            
            total_exposure = self.get_total_exposure()
            available = self.get_available_exposure()
            
            pnl_cents = None
            if exit_price_cents is not None:
                pnl_cents = (exit_price_cents - slot.entry_price_cents) * slot.count
            
            logger.info(
                "[SLOT-ALLOCATOR] Released slot: slot_id=%s agent=%s asset=%s "
                "ticker=%s entry=%dc exit=%s pnl=%s "
                "total_exposure=$%.2f available=$%.2f slot_count=%d",
                slot_id, slot.agent_id, slot.asset, slot.ticker,
                slot.entry_price_cents,
                f"{exit_price_cents}c" if exit_price_cents else "N/A",
                f"{pnl_cents}c" if pnl_cents is not None else "N/A",
                total_exposure, available, len(self._slots)
            )

            return True

    def update_slot_fill_price(
        self,
        slot_id: str,
        fill_price_cents: float,
        filled_count: float = 1.0,
        exact_cost_usd: Optional[float] = None,
    ) -> bool:
        """
        Update an allocated slot to the actual fill price and filled count.

        The slot is created at request time using the intended limit price, but
        the actual notional consumed by a position is ``filled_count *
        fill_price_cents``.  If the slot is not updated after a fill, the $1
        exposure cap is enforced on stale (too low) prices and the account can
        end up with more than $1 of real exposure.

        Args:
            slot_id: Slot identifier returned by request_allocation.
            fill_price_cents: Confirmed fill price in cents.
            filled_count: Number of contracts actually filled (default 1).

        Returns:
            True if the slot was updated, False if not found or evidence invalid.
        """
        try:
            fill_price_cents = float(fill_price_cents)
            filled_count = float(filled_count)
        except (TypeError, ValueError):
            return False
        if (
            not (0.0 < fill_price_cents < 100.0)
            or not (0.0 < filled_count)
            or not _is_centi_contract_grid(filled_count)
        ):
            return False

        exact_cost_decimal: Optional[Decimal] = None
        if exact_cost_usd is not None:
            try:
                exact_cost_decimal = Decimal(str(exact_cost_usd))
            except Exception:
                return False
            if not exact_cost_decimal.is_finite() or exact_cost_decimal < 0:
                return False

        with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                logger.debug(
                    "[SLOT-ALLOCATOR] update_slot_fill_price: slot_id=%s not found",
                    slot_id
                )
                return False

            old_price = slot.entry_price_cents
            old_count = float(slot.count)
            if exact_cost_decimal is not None:
                new_cost_basis = exact_cost_decimal
            elif (
                slot.cost_basis_usd is not None
                and old_count > 0
                and filled_count < old_count
            ):
                # A partial close of a terminal position releases cost basis
                # pro-rata.  This preserves exact mixed-price execution
                # economics instead of re-quantizing the residual to integer
                # cents per contract.
                new_cost_basis = Decimal(str(slot.cost_basis_usd)) * (
                    Decimal(str(filled_count)) / Decimal(str(old_count))
                )
            else:
                new_cost_basis = (
                    Decimal(str(filled_count)) * Decimal(str(fill_price_cents))
                    / Decimal("100")
                )
            slot.entry_price_cents = fill_price_cents
            slot.count = float(filled_count)
            slot.cost_basis_usd = float(_exact_exposure_usd(new_cost_basis))

            total_exposure = self.get_total_exposure()
            available = self.get_available_exposure()
            logger.info(
                "[SLOT-ALLOCATOR] Updated slot to fill economics: slot_id=%s "
                "ticker=%s old_price=%dc old_count=%s new_price=%dc new_count=%s "
                "cost_basis=$%.4f total_exposure=$%.4f available=$%.4f slot_count=%d",
                slot_id, slot.ticker, old_price, old_count,
                slot.entry_price_cents, slot.count, slot.cost_basis_usd,
                total_exposure, available, len(self._slots)
            )
            return True

    def update_slot_reservation(
        self,
        slot_id: str,
        entry_price_cents: float,
        count: float,
    ) -> Tuple[bool, str]:
        """Atomically revalidate and update a pre-fill wire reservation.

        Slots are reserved before submission at the then-current limit price.
        Last-moment wire mutations (passivity repricing, pinned-fav taker
        enforcement, maker→taker conversion) can change the maximum cash the
        order may consume before the first fill.  Simply mutating the slot
        after the fact would let the fixed cap be breached; this method
        re-checks total exposure excluding the existing reservation, installs
        the new reservation only if it fits, and leaves the old reservation
        untouched on rejection.
        """
        try:
            price_cents = float(entry_price_cents)
            count_fp = Decimal(str(count))
        except Exception:
            return False, "invalid reservation economics"
        if (
            not (0.0 < price_cents < 100.0)
            or count_fp < Decimal("0.01")
            or not _is_centi_contract_grid(count_fp)
        ):
            return False, "invalid reservation economics"
        if float(count_fp) > float(self.max_contracts_per_order):
            return False, (
                f"contract count {float(count_fp)} exceeds max "
                f"{self.max_contracts_per_order} per order after wire mutation"
            )

        with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                return False, "slot not found"

            band_min, band_max = entry_price_band_cents(getattr(slot, "decision_lane", None))
            if price_cents < band_min or price_cents > band_max:
                return False, (
                    f"admission price band violated after wire mutation: "
                    f"{price_cents}c outside [{band_min}, {band_max}] "
                    f"for lane={slot.decision_lane or 'ordinary'}"
                )

            new_exposure = _exact_exposure_usd(
                count_fp * Decimal(str(price_cents)) / Decimal("100")
            )
            other_exposure = _exact_exposure_usd(sum(
                other.exposure_usd
                for other_id, other in self._slots.items()
                if other_id != slot_id
            ))
            prospective_total = _exact_exposure_usd(other_exposure + new_exposure)
            if prospective_total > float(self.max_exposure_usd) + 1e-9:
                return False, (
                    f"fixed exposure cap exceeded after wire mutation: "
                    f"prospective=${prospective_total:.4f} cap=${float(self.max_exposure_usd):.4f}"
                )

            old_price = slot.entry_price_cents
            old_count = slot.count
            slot.entry_price_cents = price_cents
            slot.count = float(count_fp)
            slot.cost_basis_usd = None
            logger.info(
                "[SLOT-ALLOCATOR] Updated pre-fill wire reservation: slot_id=%s "
                "ticker=%s old_price=%dc old_count=%s new_price=%dc new_count=%s "
                "total_exposure=$%.4f",
                slot_id, slot.ticker, old_price, old_count,
                price_cents, float(count_fp), prospective_total,
            )
            return True, ""

    def update_slot_reservation_by_ticker(
        self,
        ticker: str,
        entry_price_cents: float,
        count: float,
    ) -> Tuple[bool, str]:
        """Atomically update the first matching pre-fill reservation by ticker.

        Resting-order amend paths often recover the order from the venue and
        may not carry the process-local slot id.  The ticker fallback mirrors
        ``update_slot_by_ticker`` and is safe because the venue/position model
        permits at most one live entry reservation per market ticker.
        """
        if not ticker:
            return False, "empty ticker"
        normalized = ticker.strip().upper()
        with self._lock:
            for slot_id, slot in list(self._slots.items()):
                slot_ticker = (slot.ticker or "").strip().upper()
                if slot_ticker == normalized or slot_ticker.startswith(normalized + "-"):
                    return self.update_slot_reservation(
                        slot_id, entry_price_cents, count,
                    )
        return False, "slot not found"

    def update_slot_by_ticker(
        self,
        ticker: str,
        fill_price_cents: float,
        filled_count: float = 1.0,
        exact_cost_usd: Optional[float] = None,
    ) -> bool:
        """
        Update the first matching slot by ticker to the actual fill price.

        Used when a fill arrives without the original slot_id (e.g. via WS/HTTP
        fill pollers) or as a defensive fallback for order-router updates.

        Args:
            ticker: Market ticker.
            fill_price_cents: Confirmed fill price in cents.
            filled_count: Number of contracts actually filled (default 1).

        Returns:
            True if a matching slot was updated, False otherwise.
        """
        if not ticker:
            logger.debug(
                "[SLOT-ALLOCATOR] update_slot_by_ticker called with empty ticker; ignoring"
            )
            return False

        normalized = ticker.strip().upper()
        with self._lock:
            for slot_id, slot in list(self._slots.items()):
                slot_ticker = (slot.ticker or "").strip().upper()
                if slot_ticker == normalized or slot_ticker.startswith(normalized + "-"):
                    return self.update_slot_fill_price(
                        slot_id, fill_price_cents, filled_count,
                        exact_cost_usd=exact_cost_usd,
                    )

        logger.debug(
            "[SLOT-ALLOCATOR] update_slot_by_ticker: no slot for ticker=%s", ticker
        )
        return False

    def release_by_agent(self, agent_id: str) -> int:
        """
        Release all slots for a specific agent.
        
        Args:
            agent_id: Agent identifier
            
        Returns:
            Number of slots released
        """
        with self._lock:
            slots_to_release = [
                slot_id for slot_id, slot in self._slots.items()
                if slot.agent_id == agent_id
            ]
            
            for slot_id in slots_to_release:
                self._slots.pop(slot_id)
                self._total_releases += 1
            
            if slots_to_release:
                logger.info(
                    "[SLOT-ALLOCATOR] Released %d slots for agent=%s",
                    len(slots_to_release), agent_id
                )
            
            return len(slots_to_release)
    
    def release_by_asset(self, asset: str) -> int:
        """
        Release all slots for a specific asset.
        
        Args:
            asset: Asset symbol (e.g., "BTC", "ETH")
            
        Returns:
            Number of slots released
        """
        with self._lock:
            slots_to_release = [
                slot_id for slot_id, slot in self._slots.items()
                if slot.asset == asset
            ]
            
            for slot_id in slots_to_release:
                self._slots.pop(slot_id)
                self._total_releases += 1
            
            if slots_to_release:
                logger.info(
                    "[SLOT-ALLOCATOR] Released %d slots for asset=%s",
                    len(slots_to_release), asset
                )
            
            return len(slots_to_release)
    
    def release_slot_by_ticker(self, ticker: Optional[str], exit_price_cents: Optional[int] = None) -> bool:
        """
        Release a slot by ticker (for exit orders).

        This method is used by exit orders to release the original entry slot
        when the exit order fills and closes the position. It finds the slot
        by ticker and releases it, tracking PnL if exit price is provided.

        Args:
            ticker: Market ticker (e.g., "KXBTC15M-26JUL312200-00")
            exit_price_cents: Optional exit price for PnL tracking

        Returns:
            True if slot was released, False if not found
        """
        # CRITICAL FIX (2026-08-21): Guard against empty/None tickers.  Callers such
        # as the order-router cleanup path were passing ``None`` for exits that had
        # no ticker, producing noisy "Failed to release slot by ticker:" warnings
        # and leaking slots because the lookup never matched.
        if not ticker:
            logger.debug(
                "[SLOT-ALLOCATOR] release_slot_by_ticker called with empty ticker; ignoring"
            )
            return False

        # Normalize full-ticker vs. strip.  A slot is always keyed by the full
        # market ticker used at entry, but some callers pass a series strip.
        normalized = ticker.strip().upper()

        with self._lock:
            for slot_id, slot in list(self._slots.items()):
                slot_ticker = (slot.ticker or "").strip().upper()
                if slot_ticker == normalized or slot_ticker.startswith(normalized + "-"):
                    # Calculate PnL if exit price provided
                    pnl_cents = None
                    if exit_price_cents is not None:
                        pnl_cents = (exit_price_cents - slot.entry_price_cents) * slot.count

                    # Log the release
                    total_exposure = sum(s.exposure_usd for s in self._slots.values())
                    available = self.max_exposure_usd - total_exposure

                    logger.info(
                        "[SLOT-ALLOCATOR] Released slot by ticker: slot_id=%s agent=%s asset=%s ticker=%s "
                        "entry_price=%dc exit_price=%s pnl=%s total_exposure=$%.2f available=$%.2f slot_count=%d",
                        slot_id, slot.agent_id, slot.asset, slot.ticker,
                        slot.entry_price_cents,
                        f"{exit_price_cents}c" if exit_price_cents else "N/A",
                        f"{pnl_cents}c" if pnl_cents is not None else "N/A",
                        total_exposure, available, len(self._slots)
                    )

                    # Remove the slot
                    del self._slots[slot_id]
                    self._total_releases += 1
                    return True

            # Ticker not found
            logger.warning(
                "[SLOT-ALLOCATOR] Failed to release slot by ticker: ticker=%s not found in %d slots",
                ticker, len(self._slots)
            )
            return False
    
    def reset_all(self) -> None:
        """Reset all slots (emergency recovery)."""
        with self._lock:
            count = len(self._slots)
            self._slots.clear()
            logger.warning(
                "[SLOT-ALLOCATOR] Emergency reset: released %d slots", count
            )
    
    def clear_slots_on_empty_positions(self, position_count: int) -> None:
        """Clear all slots when position cache shows no open positions.
        
        CRITICAL FIX (2026-07-13): This prevents phantom exposure from previous sessions
        when slots were not properly released (e.g., shutdown before closure events).
        Should be called when position cache sync returns zero open positions.
        
        Args:
            position_count: Number of open positions from position cache
        """
        if position_count > 0:
            return  # Don't clear if there are actual positions
        
        with self._lock:
            if not self._slots:
                return  # Nothing to clear
            
            count = len(self._slots)
            total_exposure = self.get_total_exposure()
            self._slots.clear()
            logger.warning(
                "[SLOT-ALLOCATOR] Cleared %d phantom slots (position_count=%d, phantom_exposure=$%.2f)",
                count, position_count, total_exposure
            )
    
    def get_summary(self) -> Dict:
        """Get allocator summary statistics."""
        with self._lock:
            return {
                "total_exposure_usd": self.get_total_exposure(),
                "available_exposure_usd": self.get_available_exposure(),
                "slot_count": len(self._slots),
                "total_requests": self._total_requests,
                "total_allocations": self._total_allocations,
                "total_rejections": self._total_rejections,
                "total_releases": self._total_releases,
                "slots": [
                    {
                        "slot_id": slot.slot_id,
                        "agent_id": slot.agent_id,
                        "asset": slot.asset,
                        "ticker": slot.ticker,
                        "entry_price_cents": slot.entry_price_cents,
                        "count": slot.count,
                        "exposure_usd": slot.exposure_usd,
                        "status": slot.status.value,
                        "entry_time": slot.entry_time,
                    }
                    for slot in self._slots.values()
                ]
            }
    
    def optimize_portfolio_allocation(
        self,
        opportunities: List[Dict[str, any]],
        correlation_matrix: Optional[Dict[str, Dict[str, float]]] = None
    ) -> Dict[str, float]:
        """
        Calculate optimal portfolio allocation using numerical optimization.
        
        Uses mean-variance optimization with correlation-adjusted risk to find
        the optimal allocation across available opportunities within the $1 cap.
        
        Args:
            opportunities: List of opportunity dicts with keys:
                - asset: Asset symbol (e.g., "BTC")
                - entry_price_cents: Entry price in cents
                - edge_pct: Expected edge percentage
                - confidence: Model confidence (0.0-1.0)
            correlation_matrix: Optional correlation matrix for risk adjustment
        
        Returns:
            Dict mapping asset symbols to optimal exposure in USD
        """
        if not opportunities:
            return {}
        
        # Use default correlation matrix if not provided
        if correlation_matrix is None:
            try:
                from merid.risk.correlation_matrix import get_correlation_matrix
                correlation_matrix = get_correlation_matrix()
            except Exception as e:
                logger.warning("[SLOT-ALLOCATOR] Failed to get correlation matrix: %s", e)
                # Fall back to identity matrix (no correlation)
                assets = [opp["asset"] for opp in opportunities]
                correlation_matrix = {asset: {a: 1.0 if asset == a else 0.0 for a in assets} for asset in assets}
        
        # Extract assets and expected returns
        assets = [opp["asset"] for opp in opportunities]
        n = len(assets)
        
        # Expected returns based on edge and confidence
        expected_returns = np.array([
            opp["edge_pct"] * opp["confidence"] for opp in opportunities
        ])
        
        # Build correlation matrix as numpy array
        corr_matrix = np.zeros((n, n))
        for i, asset_i in enumerate(assets):
            for j, asset_j in enumerate(assets):
                corr_matrix[i, j] = correlation_matrix.get(asset_i, {}).get(asset_j, 0.0)
        
        # Portfolio variance: w^T * Sigma * w
        # Using correlation matrix as proxy for covariance (simplified)
        def portfolio_variance(weights):
            return np.sqrt(weights.T @ corr_matrix @ weights)
        
        # Portfolio return: w^T * mu
        def portfolio_return(weights):
            return np.sum(weights * expected_returns)
        
        # Objective: Maximize Sharpe ratio (return / risk)
        def negative_sharpe_ratio(weights):
            portfolio_vol = portfolio_variance(weights)
            if portfolio_vol < 1e-6:
                return -portfolio_return(weights)  # Avoid division by zero
            return -portfolio_return(weights) / portfolio_vol
        
        # Constraints
        constraints = [
            # Sum of weights = 1 (full allocation of available capital)
            {"type": "eq", "fun": lambda w: np.sum(w) - 1.0},
            # Each weight >= 0 (no short selling)
            {"type": "ineq", "fun": lambda w: w}
        ]
        
        # Initial guess: equal weights
        initial_weights = np.ones(n) / n
        
        # Bounds: 0 <= weight <= 1
        bounds = [(0.0, 1.0) for _ in range(n)]
        
        try:
            from scipy.optimize import minimize
            
            result = minimize(
                negative_sharpe_ratio,
                initial_weights,
                method="SLSQP",
                bounds=bounds,
                constraints=constraints,
                options={"maxiter": 100, "ftol": 1e-6}
            )
            
            if result.success:
                optimal_weights = result.x
            else:
                logger.warning(
                    "[SLOT-ALLOCATOR] Optimization failed: %s, using equal weights",
                    result.message
                )
                optimal_weights = initial_weights
        except ImportError:
            logger.warning("[SLOT-ALLOCATOR] scipy not available, using equal weights")
            optimal_weights = initial_weights
        except Exception as e:
            logger.warning("[SLOT-ALLOCATOR] Optimization error: %s, using equal weights", e)
            optimal_weights = initial_weights
        
        # Convert weights to USD exposure based on available capital
        available_capital = self.get_available_exposure()
        optimal_exposure = {}
        
        for i, asset in enumerate(assets):
            # Exposure = weight * available_capital
            # But cap at opportunity's entry price (max 1 contract per trade)
            entry_price_usd = opportunities[i]["entry_price_cents"] / 100.0
            max_for_asset = min(optimal_weights[i] * available_capital, entry_price_usd)
            optimal_exposure[asset] = max_for_asset
        
        logger.info(
            "[SLOT-ALLOCATOR] Portfolio optimization: %d opportunities, "
            "available_capital=$%.2f, optimal_allocation=%s",
            n, available_capital, optimal_exposure
        )
        
        return optimal_exposure
    
    def suggest_allocations(
        self,
        opportunities: List[Dict[str, any]]
    ) -> List[Tuple[str, float, str]]:
        """
        Suggest which allocations to make based on portfolio optimization.
        
        Args:
            opportunities: List of opportunity dicts with keys:
                - asset: Asset symbol
                - entry_price_cents: Entry price in cents
                - edge_pct: Expected edge percentage
                - confidence: Model confidence
        
        Returns:
            List of (asset, suggested_exposure_usd, reason) tuples sorted by priority
        """
        if not opportunities:
            return []
        
        # Get optimal portfolio allocation
        optimal_exposure = self.optimize_portfolio_allocation(opportunities)
        
        # Build suggestions with priority based on edge * confidence
        suggestions = []
        for opp in opportunities:
            asset = opp["asset"]
            suggested = optimal_exposure.get(asset, 0.0)
            entry_price_usd = opp["entry_price_cents"] / 100.0
            
            # Priority score: edge * confidence
            priority = opp["edge_pct"] * opp["confidence"]
            
            if suggested >= entry_price_usd * 0.5:  # At least 50% of entry price
                reason = f"High priority (edge={opp['edge_pct']:.1%}, conf={opp['confidence']:.2f})"
                suggestions.append((asset, suggested, reason, priority))
            elif suggested > 0:
                reason = f"Medium priority (edge={opp['edge_pct']:.1%}, conf={opp['confidence']:.2f})"
                suggestions.append((asset, suggested, reason, priority))
        
        # Sort by priority (descending)
        suggestions.sort(key=lambda x: x[3], reverse=True)
        
        # Return without priority score
        return [(asset, exposure, reason) for asset, exposure, reason, _ in suggestions]


# Singleton instance
_global_slot_allocator: Optional[GlobalSlotAllocator] = None
_allocator_lock = threading.Lock()


def get_global_slot_allocator() -> GlobalSlotAllocator:
    """Get the global slot allocator singleton."""
    global _global_slot_allocator
    
    with _allocator_lock:
        if _global_slot_allocator is None:
            _global_slot_allocator = GlobalSlotAllocator()
            logger.info("[SLOT-ALLOCATOR] Singleton created")
    
    return _global_slot_allocator


def reset_global_slot_allocator() -> None:
    """Reset the global slot allocator (testing/recovery only)."""
    global _global_slot_allocator
    
    with _allocator_lock:
        if _global_slot_allocator is not None:
            _global_slot_allocator.reset_all()
        _global_slot_allocator = None
        logger.info("[SLOT-ALLOCATOR] Singleton reset")
