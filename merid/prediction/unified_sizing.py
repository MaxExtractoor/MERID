"""Unified order sizing for Kalshi 15m crypto trading.

This module provides a single source of truth for order size computation
under the fixed-exposure-cap model (global slot allocator).  The production cap
is the resolved live config ``fixed_exposure_cap_usd`` ($2.50).

The sizing function:
- Applies Kelly-criterion edge filtering (rejects no-edge trades)
- Reads existing exposure from the global slot allocator (cap authority)
- Allows up to the configured per-order max (6 in production) while staying inside the cap
- Applies the equity-scaled equal-worst-case-dollar-loss budget (default 5%
  of total equity, clamped 25c-500c; static 50c fallback when equity is
  unavailable), so cheaper entries may use more contracts and expensive
  entries fewer contracts
- Returns fractional contract count (centi-contract precision) and notional

2026-07-16: All percentage-based sizing (bankroll_cap_pct, per-asset
max_notional_pct, max_single_order_pct, per_trade_risk_pct) has been PRUNED.
The global slot allocator (merid/risk/global_slot_allocator.py) is the
single source of truth for exposure allocation.

This is the ONLY place where order size is computed for 15m agents.
All other code should use this function or validate against its output.
"""

from __future__ import annotations

import math
import os
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Dict, Optional, Tuple, Union

from utils.logger import get_logger

logger = get_logger("merid.prediction.unified_sizing")

# Kalshi binary crypto-15m contracts are $1.00 par instruments.  A position of
# one full contract creates $1.00 of notional settlement exposure, so sizing
# must cap the number of contracts by position value, not just by the cash
# required to enter.  This is the key value used for the fixed exposure cap.
KALSHI_CONTRACT_PAR_VALUE_USD = Decimal("1.00")

# Precision for fractional contract quantities.  Kalshi V2 count_fp supports
# two decimal places (centi-contracts), which is also the unit the whole stack
# uses for signed YES centi-contract accounting.
CONTRACT_COUNT_QUANTUM = Decimal("0.01")


def shard_stake_cap_usd(shard_cash: Decimal, stake_fraction: Decimal) -> Optional[Decimal]:
    """Conservative premium cap; None means the configured cap is disabled."""
    cash = Decimal(str(shard_cash))
    fraction = Decimal(str(stake_fraction))
    if not cash.is_finite() or cash < 0 or not fraction.is_finite():
        raise ValueError("invalid shard cash or stake fraction")
    if fraction <= 0:
        return None
    return (cash * fraction).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)


def stake_sizing_evidence_is_positive(decision: object, side: str) -> bool:
    """Require selected-side decision-time net EV before releasing a stake resize."""
    try:
        selected = str(getattr(decision, "selected_outcome", "") or "").lower()
        indicators = getattr(decision, "indicators", None) or {}
        ev = Decimal(str(indicators[f"{selected}_ev_net_cents"]))
        probability = Decimal(str(getattr(decision, "p_selected", None)))
        return (
            selected in ("yes", "no")
            and selected == str(side).lower()
            and ev.is_finite() and ev > 0
            and probability.is_finite() and 0 < probability <= 1
        )
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


def stake_sizing_final_ev_is_positive(result: object) -> bool:
    """A permissive lane floor must not turn a stake resize into negative EV."""
    try:
        ev = Decimal(str(getattr(result, "net_ev", None)))
        return ev.is_finite() and ev > 0
    except (TypeError, ValueError, ArithmeticError):
        return False


# Profile integration
try:
    from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
    _PROFILE_AVAILABLE = True
except ImportError:
    _PROFILE_AVAILABLE = False
    logger.warning("[UNIFIED-SIZING] Profile adapter not available, using hardcoded values")

# Fee integration (all-in cost / EV)
try:
    from merid.event_venues.kalshi.fees import calculate_kalshi_fee_per_contract_cents
    _FEES_AVAILABLE = True
except ImportError:
    _FEES_AVAILABLE = False
    calculate_kalshi_fee_per_contract_cents = None  # type: ignore
    logger.warning("[UNIFIED-SIZING] Fee module not available, fee-aware Kelly disabled")

# Regime detection integration
try:
    from ops.regime_detection import get_regime_detector
    _REGIME_DETECTION_AVAILABLE = True
except ImportError:
    _REGIME_DETECTION_AVAILABLE = False
    logger.warning("[UNIFIED-SIZING] Regime detection not available, multipliers not applied")

# TTE regime integration
try:
    from merid.risk.tte_regime import get_tte_classifier
    _TTE_REGIME_AVAILABLE = True
except ImportError:
    _TTE_REGIME_AVAILABLE = False
    logger.warning("[UNIFIED-SIZING] TTE regime not available, multipliers not applied")


def _get_regime_position_size_multiplier() -> float:
    """Get position size multiplier from current regime constraints.
    
    This reads from ops.regime_detection.RegimeConstraints.position_size_multiplier.
    The multiplier reduces position sizes based on market regime risk:
    - TRENDING_BULL: 1.0 (normal)
    - TRENDING_BEAR: 0.7 (reduce in bear markets)
    - MEAN_REVERTING: 0.8 (moderate reduction)
    - HIGH_VOLATILITY: 0.4 (significant reduction)
    - CRISIS: 0.1 (minimal trading)
    - UNKNOWN: 1.0 (FIX: 2026-07-04 - Changed from 0.0 to 1.0 to prevent silent blocking)
    
    CRITICAL FIX: 2026-07-04 - Prevent silent blocking by regime detection
    Previous behavior: UNKNOWN regime returned 0.0 multiplier, blocking ALL trades
    New behavior: UNKNOWN regime returns 1.0 (allow trading with normal sizing)
    This prevents regime detection failures from silently blocking all trading
    
    CRITICAL FIX: 2026-07-06 - Added guard to prevent regime sizing from interfering with risk limits
    Regime sizing is DISABLED to prevent interference with the $1 fixed exposure model.
    If re-enabled in the future, this guard ensures:
    1. Multiplier is never <= 0.0 (would block all trades)
    2. Multiplier is clamped to safe range [0.1, 1.0]
    3. Exception handling prevents regime detection failures from blocking trading
    
    Returns:
        Multiplier between 0.0 and 1.0. Returns 1.0 if regime detection unavailable.
    """
    # CRITICAL: Regime sizing is DISABLED to prevent interference with risk limits
    # DISABLED REASON: Regime-based multipliers could cause oversizing beyond the $1 global slot allocator cap
    # RE-ENABLE RISKS: If re-enabled without updating risk envelope, positions could exceed hard risk limits
    # RE-ENABLE REQUIREMENTS:
    #   1. Update kalshi_crypto_15m_risk_envelope.py to apply regime_multiplier to risk limits
    #   2. Ensure the $1 fixed exposure cap (global slot allocator) is still respected after multiplier
    #   3. Add validation to prevent regime_multiplier > 1.0 from causing oversizing
    #   4. Test with various regime multipliers to verify limits are respected
    return 1.0
    
    # The code below is preserved for future reference if regime sizing is re-enabled
    # It includes comprehensive guards to prevent silent blocking
    """
    if not _REGIME_DETECTION_AVAILABLE:
        return 1.0
    
    try:
        detector = get_regime_detector()
        constraints = detector.get_constraints()
        if constraints:
            multiplier = constraints.position_size_multiplier
            # CRITICAL FIX: Prevent 0.0 multiplier from blocking all trades
            if multiplier <= 0.0:
                logger.warning(
                    "[REGIME-SIZING] CRITICAL: Regime multiplier=%.2f would block all trades, forcing to 1.0",
                    multiplier
                )
                multiplier = 1.0
            # CRITICAL FIX: Clamp multiplier to safe range [0.1, 1.0]
            # This prevents extreme reductions that could interfere with risk limits
            if multiplier < 0.1:
                logger.warning(
                    "[REGIME-SIZING] CRITICAL: Regime multiplier=%.2f below safe minimum 0.1, clamping to 0.1",
                    multiplier
                )
                multiplier = 0.1
            if multiplier > 1.0:
                logger.warning(
                    "[REGIME-SIZING] CRITICAL: Regime multiplier=%.2f above safe maximum 1.0, clamping to 1.0",
                    multiplier
                )
                multiplier = 1.0
            return multiplier
    except Exception as e:
        logger.warning("[REGIME-SIZING] Failed to get regime multiplier: %s", e)
    
    return 1.0
    """


def _get_tte_position_size_multiplier(tte_seconds: Optional[float] = None) -> float:
    """Get position size multiplier from TTE regime.
    
    DISABLED: TTE sizing interferes with the $1 fixed exposure model (global slot allocator).
    Always returns 1.0 to prevent TTE-based scaling from interfering with risk limits.
    
    This reads from merid.risk.tte_regime.TTERegimeConfig size multipliers:
    - NORMAL: 1.0 (normal)
    - APPROACHING: 0.75 (reduce as expiry approaches)
    - CRITICAL: 0.5 (significant reduction near expiry)
    - TERMINAL: 0.25 (minimal trading very close to expiry)
    
    Args:
        tte_seconds: Time to expiry in seconds. If None, returns 1.0.
    
    Returns:
        Multiplier between 0.0 and 1.0. Returns 1.0 if TTE regime unavailable or tte_seconds is None.
    """
    # CRITICAL: TTE sizing is DISABLED to prevent interference with risk limits
    # DISABLED REASON: Time-to-expiry multipliers could cause oversizing beyond the $1 global slot allocator cap
    # RE-ENABLE RISKS: If re-enabled without updating risk envelope, positions could exceed hard risk limits
    # RE-ENABLE REQUIREMENTS:
    #   1. Update kalshi_crypto_15m_risk_envelope.py to apply tte_multiplier to risk limits
    #   2. Ensure the $1 fixed exposure cap (global slot allocator) is still respected after multiplier
    #   3. Add validation to prevent tte_multiplier > 1.0 from causing oversizing
    #   4. Test with various TTE values to verify limits are respected
    return 1.0


def _get_time_of_day_multiplier(asset: str) -> float:
    """
    Get time-of-day risk scaling multiplier.
    
    CURRENT STATUS: DISABLED via profile YAML (time_of_day_risk_scaling.enabled: false)
    This function returns 1.0 (no scaling) when disabled.
    
    FUTURE RE-ENABLEMENT: When re-enabling, must:
      1. Update kalshi_crypto_15m_risk_envelope.py to apply time_of_day_multiplier to risk limits
      2. Ensure the $1 fixed exposure cap (global slot allocator) is still respected after multiplier
      3. Add validation to prevent time_of_day_multiplier > 1.0 from causing oversizing
      4. Test with various time-of-day multipliers to verify limits are respected
    
    Industry Research (LiquidView 2026):
    - Asian session (00:00-08:00 UTC): 15-30% wider spreads, 20-40% lower depth
    - European session (08:00-14:00 UTC): Competitive liquidity, near-daily tight spreads
    - US session (14:00-22:00 UTC): Peak liquidity, deepest books, lowest execution cost
    - Late Asian/early Pacific (22:00-00:00 UTC): Liquidity trough, highest execution costs
    
    Profile YAML multipliers (when enabled):
    - US market: 1.0 (100% risk during peak liquidity)
    - European: 0.9 (90% risk during good liquidity)
    - Asian: 0.8 (80% risk during lower liquidity)
    - Weekend: 0.8 (80% risk during reduced liquidity)
    
    Args:
        asset: Asset symbol (e.g., "BTC", "ETH", "SOL", "XRP", "DOGE")
    
    Returns:
        Multiplier between 0.5 and 1.0. Returns 1.0 if disabled or on error.
    """
    try:
        from merid.risk.profiles.crypto_15m_profile import get_active_profile
        profile_adapter = get_active_profile()
        if not profile_adapter or not profile_adapter._profile:
            return 1.0
        
        profile = profile_adapter._profile
        if not profile.time_of_day_risk_scaling_enabled:
            # DISABLED: Return 1.0 (no scaling) when feature is disabled in YAML
            return 1.0
        
        # If enabled, read from profile and apply session-based logic
        from datetime import datetime, timezone
        current_utc_hour = datetime.now(timezone.utc).hour
        current_utc_minute = datetime.now(timezone.utc).minute
        current_time_utc = current_utc_hour + current_utc_minute / 60.0
        
        # Parse session windows from profile (format: "HH:MM-HH:MM ET")
        # Convert ET to UTC (ET = UTC-4 or UTC-5 depending on DST)
        # For simplicity, assume ET = UTC-4 (daylight time)
        et_offset = 4
        
        def parse_time_range(time_str: str) -> tuple[float, float]:
            """Parse 'HH:MM-HH:MM ET' to UTC hours."""
            # Strip ' ET' suffix if present
            time_str = time_str.replace(' ET', '')
            start_str, end_str = time_str.split('-')
            start_h, start_m = map(int, start_str.split(':'))
            end_h, end_m = map(int, end_str.split(':'))
            start_utc = (start_h + et_offset) % 24
            end_utc = (end_h + et_offset) % 24
            return start_utc + start_m / 60.0, end_utc + end_m / 60.0
        
        us_market_start, us_market_end = parse_time_range(profile.time_of_day_risk_scaling_us_market_hours)
        asian_start, asian_end = parse_time_range(profile.time_of_day_risk_scaling_asian_session)
        european_start, european_end = parse_time_range(profile.time_of_day_risk_scaling_european_session)
        
        # Determine current session
        in_us_market = us_market_start <= current_time_utc < us_market_end
        in_asian = asian_start <= current_time_utc < asian_end
        in_european = european_start <= current_time_utc < european_end
        
        # Check if weekend (Saturday/Sunday in UTC)
        is_weekend = datetime.now(timezone.utc).weekday() >= 5
        
        # Apply multiplier based on session
        if is_weekend:
            multiplier = profile.time_of_day_risk_scaling_weekend_multiplier
        elif in_us_market:
            multiplier = profile.time_of_day_risk_scaling_us_market_multiplier
        elif in_asian:
            multiplier = profile.time_of_day_risk_scaling_asian_multiplier
        elif in_european:
            multiplier = profile.time_of_day_risk_scaling_european_multiplier
        else:
            multiplier = 1.0
        
        # Validate multiplier is within safe bounds (0.5 to 1.0)
        multiplier = max(0.5, min(1.0, multiplier))
        
        logger.info(
            "[TIME-OF-DAY-SCALING] asset=%s time_utc=%.2f multiplier=%.2f",
            asset, current_time_utc, multiplier
        )
        return multiplier
    except Exception as e:
        logger.warning("[TIME-OF-DAY-SCALING] asset=%s failed to get multiplier: %s", asset, e)
        return 1.0


# =============================================================================
# Venue-Aware Minimum Notional
# =============================================================================

def compute_min_notional_for_venue(
    venue: str = "kalshi",
    contract_ticker: Optional[str] = None,
    price_cents: Optional[int] = None,
) -> Decimal:
    """Compute minimum notional requirement from venue/contract metadata.
    
    This function centralizes min_notional calculation to avoid hardcoded constants.
    For Kalshi, the minimum notional is DYNAMIC based on contract price - aligned with
    the 1-contract-per-order rule and the 10c minimum contract price floor.
    
    HARD RULE (2026-07-06): Agents place 1 contract per order. The min_notional
    must be equal to the contract notional itself (price_cents / 100) to ensure
    a single contract always satisfies the minimum notional requirement.
    
    This prevents rejection of low-priced contracts (1c-4c) when they are valid
    entries in the 5c-85c sweet spot range.
    
    Args:
        venue: Venue name (e.g., "kalshi")
        contract_ticker: Optional contract ticker for contract-specific rules
        price_cents: Optional price in cents for dynamic calculation
        
    Returns:
        Minimum notional in USD as Decimal. Returns 0.0 if no constraint.
    """
    # Kalshi-specific rules
    if venue.lower() == "kalshi":
        # CRITICAL FIX: Dynamic min_notional based on actual contract price
        # With 1-contract-per-order rule, min_notional = contract_notional
        # This ensures single contract orders always pass min_notional validation
        if price_cents is not None and price_cents > 0:
            # Min notional = cost of 1 contract at this price
            return Decimal(str(price_cents)) / Decimal("100")
        else:
            # Fallback: use 10c minimum price floor = $0.10
            return Decimal("0.10")
    
    # For other venues or if venue metadata is unavailable, return 0.0 (no constraint)
    # This allows the sizing function to proceed without a min_notional floor
    return Decimal("0.0")


# =============================================================================
# Configuration Sources
# =============================================================================

# 2026-07-16: _get_bankroll_cap_pct and _get_per_asset_risk_pct REMOVED.
# Percentage-based sizing is PRUNED - the $1 global slot allocator
# (merid/risk/global_slot_allocator.py) is the single source of truth.


def _get_fractional_contract_override_threshold() -> float:
    """Get fractional contract override threshold from profile config.
    
    This reads from kalshi_crypto_15m.yaml fractional_contract_override_threshold.
    Controls whether to allow 1 contract when max_notional is close to contract cost.
    
    Returns:
        Threshold as float (e.g., 0.5 for 50%). Returns 0.0 to disable override.
    
    PRODUCTION: If profile is unavailable, returns 0.0 (override disabled).
    """
    if not _PROFILE_AVAILABLE:
        return 0.0  # Disable override if profile unavailable
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            # Read from profile object (fractional_contract_override_threshold)
            if hasattr(profile, 'fractional_contract_override_threshold'):
                return float(profile.fractional_contract_override_threshold)
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read fractional_contract_override_threshold: %s", e)
    
    return 0.0  # Default to disabled


# 2026-07-16: _get_max_single_order_pct REMOVED (percentage-based sizing PRUNED).


def _get_max_contracts_per_asset(asset: str) -> int:
    """Get max contracts per asset from profile config.
    
    This reads from kalshi_crypto_15m.yaml per-asset max_contracts.
    
    Args:
        asset: Asset symbol (e.g., "BTC", "ETH", "SOL", "XRP", "DOGE", or "BTC15M", "ETH15M", etc.)
    
    Returns:
        Max contracts for this asset
    
    Fallback: returns the conservative 6-contract production ceiling if the
    profile is unavailable; production must activate the profile.
    """
    if not _PROFILE_AVAILABLE:
        logger.warning(
            "[UNIFIED-SIZING] Profile adapter not available - using default max_contracts=6"
        )
        return 6
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            
            # CRITICAL FIX (2026-07-21): Use canonical identity helper for asset normalization
            # Profile config uses keys like "BTC", "ETH", "SOL", "XRP", "DOGE"
            # But callers may pass "BTC15M", "ETH15M", etc. or full tickers
            from merid.utils.kalshi_identity import extract_asset
            asset_normalized = extract_asset(asset)
            
            asset_config = profile.asset_configs.get(asset_normalized)
            if asset_config:
                return asset_config.max_contracts
            # If asset not in profile, use a conservative default
            logger.warning("[UNIFIED-SIZING] Asset %s (normalized to %s) not in profile config, using default max_contracts=6", asset, asset_normalized)
            return 6  # Slot model: 6 contracts per order ($2.50 global slot allocator)
        else:
            logger.warning(
                "[UNIFIED-SIZING] Profile not active - using default max_contracts=6"
            )
            return 6  # Slot model default; production must activate profile for real values
    except Exception as e:
        logger.error(
            "[UNIFIED-SIZING] Failed to read max_contracts from profile: %s - "
            "profile read failed, max contracts unavailable",
            e
        )
        raise RuntimeError(f"Profile read failed: {e}")


def _get_kelly_multiplier(edge_pct: Optional[Decimal] = None, asset: Optional[str] = None) -> float:
    """Get Kelly multiplier from profile config based on edge band.
    
    This reads from kalshi_crypto_15m_v2.yaml edge_bands configuration.
    Kelly multipliers are applied to reduce position size based on edge quality:
    - watch band (3% edge): 0.0x Kelly (no trading)
    - small band (3-5% edge): 0.25x Kelly (conservative)
    - standard band (>5% edge): 0.5x Kelly (standard)
    
    2026-07-17: Updated to 3% minimum based on industry research (SimpleFunctions, Market Math, Claw Arbs)
    2026-07-17: Added per-asset edge thresholds based on MQL5 research (asset-specific tuning required)
    
    Args:
        edge_pct: Edge percentage (e.g., 0.02 for 2%). If None, returns 0.5x (standard).
        asset: Asset symbol (e.g., "BTC", "ETH"). If provided, uses per-asset thresholds.
    
    Returns:
        Kelly multiplier as float (e.g., 0.25 for quarter-Kelly).
    
    PRODUCTION: If profile is unavailable, returns 0.5x (standard fractional Kelly).
    """
    if not _PROFILE_AVAILABLE:
        logger.warning("[UNIFIED-SIZING] Profile adapter not available, using default Kelly multiplier 0.5x")
        return 0.5  # Default to 0.5x Kelly if profile unavailable
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            
            # Check if edge_bands are enabled
            if not hasattr(profile, 'edge_bands_enabled') or not profile.edge_bands_enabled:
                return 0.5  # Default to 0.5x Kelly if edge bands disabled
            
            # If edge_pct is not provided, use standard band multiplier
            if edge_pct is None:
                return 0.5
            
            edge_pct_float = float(edge_pct)
            
            # Get per-asset minimum edge if asset is provided
            min_edge_pct = 0.030  # Default 3% minimum
            if asset and hasattr(profile, 'edge_bands_per_asset'):
                per_asset = profile.edge_bands_per_asset
                if asset in per_asset and hasattr(per_asset[asset], 'min_edge_pct'):
                    min_edge_pct = float(per_asset[asset].min_edge_pct)
            
            # Determine edge band based on edge_pct
            # 2026-07-17: Updated to industry standard (3% minimum from SimpleFunctions, Market Math, Claw Arbs)
            # Watch band: 3% edge (0.030) - log only
            if edge_pct_float <= min_edge_pct:
                return 0.0  # No trading in watch band
            # Small band: 3-5% edge (0.030-0.05) - trade with reduced size
            elif edge_pct_float <= 0.05:
                return 0.25  # 0.25x Kelly for small band
            # Standard band: >5% edge (>0.05) - trade with standard size
            else:
                return 0.5  # 0.5x Kelly for standard band
        else:
            logger.warning("[UNIFIED-SIZING] Profile not active, using default Kelly multiplier 0.5x")
            return 0.5
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read Kelly multiplier from profile: %s, using default 0.5x", e)
        return 0.5  # Default to 0.5x Kelly on error from e


def _get_slippage_cents() -> int:
    """Return the configured slippage estimate in cents for all-in cost."""
    if _PROFILE_AVAILABLE and is_profile_active():
        try:
            adapter = get_active_profile()
            profile = adapter.profile
            return int(getattr(profile, "guardrails_max_slippage_cents", 5))
        except Exception as e:
            logger.debug("[UNIFIED-SIZING] Failed to read slippage from profile: %s", e)
    raw = os.getenv("MERID_SIGNAL_SLIPPAGE_CENTS", "5")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 5


def compute_fee_cents(price_cents: float, role: str = "taker") -> float:
    """Exact Kalshi fee per contract in cents for a single-contract fill.

    Uses Kalshi's observed rounding: rate * P * (1-P) rounded UP to $0.0001
    (0.01 cents).  This replaces the legacy whole-cent ceiling which
    over-charged every OTM/ITM price and rejected close-EV trades.
    """
    if price_cents <= 0 or price_cents >= 100:
        return 0.0
    from decimal import Decimal
    from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

    price_dollars = price_cents / 100.0
    return float(kalshi_fee_cents_exact(price_dollars, Decimal("1"), role))


def compute_all_in_cost_cents(
    price_cents: float,
    fee_cents: Optional[float] = None,
    slippage_cents: Optional[int] = None,
) -> float:
    """Realized all-in cost in cents: price + fee (+ optional slippage).

    The canonical cost basis for signal EV and Kelly is the executable quote
    price plus the Kalshi taker fee.  Settlement is free, so hold-to-settle
    trades pay only the entry fee.  ``slippage_cents`` is intentionally opt-in:
    it should only be passed when modeling a worst-case fill, not as the
    default realized cost of a marketable limit order.
    """
    if fee_cents is None:
        fee_cents = compute_fee_cents(price_cents)
    if slippage_cents is None:
        # Default to zero: the 5c limit-price guard is a fill guarantee bound,
        # not a cost you pay every trade.  Callers can still pass it explicitly
        # for stress/robustness calculations.
        slippage_cents = 0
    return float(price_cents) + float(fee_cents) + float(slippage_cents)


def compute_ev_net(
    model_prob: float,
    price_cents: float,
    fee_cents: Optional[float] = None,
    slippage_cents: Optional[int] = None,
) -> float:
    """Expected value in cents net of realized all-in cost.

    EV = p_model*100 - (price + fee) by default.  The ``slippage_cents``
    parameter is opt-in and is only included when a caller explicitly wants to
    stress a worst-case fill; it is not part of the default economic EV gate.
    """
    all_in_cost_cents = compute_all_in_cost_cents(price_cents, fee_cents, slippage_cents)
    return (model_prob * 100.0) - all_in_cost_cents


def risk_scaled_sizing_enabled() -> bool:
    """Whether equal-worst-case-dollar-loss sizing is enabled."""
    return os.environ.get("MERID_RISK_SCALED_SIZING_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _cached_total_equity_usd() -> Optional[float]:
    """Freshness-bounded cached total account equity, or None when untrusted.

    Uses the same canonical cache the router's risk sizing already consumes
    (``get_equity_for_risk_calc_sync_cached``): None when the bankroll snapshot
    is missing, in error, or stale — callers must treat None as
    equity-unavailable and fall back conservatively rather than sizing off a
    phantom number.
    """
    try:
        from merid.event_venues.kalshi.bankroll_service_v2 import _BANKROLL_SERVICE_V2

        svc = _BANKROLL_SERVICE_V2
        if svc is None:
            return None
        fn = getattr(svc, "get_equity_for_risk_calc_sync_cached", None)
        if not callable(fn):
            return None
        val = fn()
        if val is None:
            return None
        out = float(val)
        return out if out > 0 else None
    except Exception:
        return None


def per_trade_loss_budget_cents(equity_usd: Optional[float] = None) -> float:
    """Maximum worst-case cash loss budget for one entry, in cents.

    2026-12-23: equity-scaled budget.  The operative budget is

        clamp(equity_cents x pct_of_equity, floor_cents, ceiling_cents)

    resolved through live config (defaults: 5% of equity, 25c floor, 500c
    ceiling; env may only lower each).  Rationale: the legacy flat 50c
    bounded-tuition ceiling bound at 100% utilization on every entry — at
    90c+ prices positions were capped near 0.5ct regardless of edge, making
    the fractional-Kelly sizing stack dead code and flattening conviction.
    Scaling the worst-case budget with total equity keeps the risk envelope
    proportional as the account grows or shrinks, while Kelly remains the
    sizing engine underneath: positive-edge trades size to the Kelly ceiling
    and only the tail-risk cap lives here.

    When equity is unavailable (cache miss/stale) the budget falls back to
    the legacy static resolved cents value — conservative continuity with the
    audited 50c bounded-tuition envelope.
    """
    pct = 0.05
    floor_c = 25.0
    ceiling_c = 500.0
    static_fallback_c: Optional[float] = None
    try:
        from merid.config.live_config import get_resolved_live_config

        resolved = get_resolved_live_config(allow_unresolved=True)
        if getattr(resolved, "resolved", False):
            static_fallback_c = float(resolved.per_trade_loss_budget_cents)
            pct = float(getattr(resolved, "per_trade_loss_budget_pct_of_equity", pct) or pct)
            floor_c = float(getattr(resolved, "per_trade_loss_budget_floor_cents", floor_c) or floor_c)
            ceiling_c = float(getattr(resolved, "per_trade_loss_budget_ceiling_cents", ceiling_c) or ceiling_c)
    except Exception:
        pass
    if static_fallback_c is None:
        try:
            static_fallback_c = min(50.0, float(os.environ.get("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")))
        except Exception:
            static_fallback_c = 50.0
    # Pre-resolution env clamps: env may lower but never raise the controls,
    # mirroring the resolver's cap semantics.  Re-applying the min after a
    # successful resolution is idempotent (the resolver already applied the
    # same clamp); in the unresolved boot window it is the only enforcement.
    try:
        pct = min(pct, float(os.environ.get("MERID_PER_TRADE_LOSS_BUDGET_PCT_OF_EQUITY", str(pct))))
        floor_c = min(floor_c, float(os.environ.get("MERID_PER_TRADE_LOSS_BUDGET_FLOOR_CENTS", str(floor_c))))
        ceiling_c = min(ceiling_c, float(os.environ.get("MERID_PER_TRADE_LOSS_BUDGET_CEILING_CENTS", str(ceiling_c))))
    except Exception:
        pass

    eq = equity_usd if equity_usd is not None else _cached_total_equity_usd()
    if eq is not None and eq > 0:
        try:
            budget = float(eq) * 100.0 * float(pct)
            return float(min(max(budget, floor_c), ceiling_c))
        except Exception:
            pass
    return float(static_fallback_c)


def risk_scaled_contracts_for_price(
    price_cents: float,
    *,
    fee_cents: Optional[float] = 0.0,
    max_contracts: Optional[float] = None,
    loss_budget_cents: Optional[float] = None,
) -> float:
    """Return the centi-contract count whose entry cost consumes the loss budget.

    Binary worst case for a buy-to-open position is the upfront premium plus
    the entry fee.  Consequently equal-dollar-risk sizing is

        contracts = loss_budget_cents / (price_cents + fee_cents)

    rounded down to the executable 0.01-contract grid.  ``max_contracts`` is
    an additional ceiling (lane cap, approval cap, or requested count); the
    helper never lifts size above it.  Invalid/non-positive economics return
    zero rather than falling back to an unbounded contract count.
    """
    try:
        budget = Decimal(str(
            per_trade_loss_budget_cents()
            if loss_budget_cents is None
            else loss_budget_cents
        ))
        cost_cents = Decimal(str(price_cents)) + Decimal(str(fee_cents or 0.0))
        if not budget.is_finite() or not cost_cents.is_finite() or budget <= 0 or cost_cents <= 0:
            return 0.0
        count = (budget / cost_cents).quantize(CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN)
        if max_contracts is not None:
            cap = Decimal(str(max_contracts))
            if not cap.is_finite() or cap <= 0:
                return 0.0
            count = min(count, cap).quantize(CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN)

        # ``fee_cents`` is a per-contract estimate, while Kalshi rounds the
        # aggregate order fee to centi-cents.  On fractional centi-contract
        # sizes that rounding residual can add up to almost 0.01c to the real
        # entry cost.  Walk the already-conservative grid estimate down until
        # premium + exact aggregate fee is inside the loss budget.  Maker fee
        # is zero on the active crypto schedule; when a nonzero custom maker
        # fee is supplied, using the taker schedule here remains conservative.
        if count > 0 and Decimal(str(fee_cents or 0.0)) > 0:
            try:
                from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

                price_dollars = Decimal(str(price_cents)) / Decimal("100")
                # At most 600 iterations under the production 6-contract cap;
                # the loop normally needs zero or one decrement.
                for _ in range(1000):
                    aggregate_fee_cents = kalshi_fee_cents_exact(
                        price_dollars,
                        count,
                        "taker",
                    )
                    exact_cost_cents = (
                        Decimal(str(price_cents)) * count + aggregate_fee_cents
                    )
                    if exact_cost_cents <= budget:
                        break
                    count = (count - CONTRACT_COUNT_QUANTUM).quantize(
                        CONTRACT_COUNT_QUANTUM,
                        rounding=ROUND_DOWN,
                    )
                    if count <= 0:
                        count = Decimal("0")
                        break
            except Exception:
                # The linear estimate is already rounded down and remains the
                # best available bound if exact fee machinery is unavailable.
                pass
        return float(max(count, Decimal("0")))
    except Exception:
        return 0.0


# 2026-07-16: _get_per_trade_risk_pct REMOVED (percentage-based sizing PRUNED).
# The global slot allocator enforces per-trade exposure under the resolved
# fixed_exposure_cap_usd (production $2.50, up to 6 contracts per order).


def _is_dynamic_sizing_enabled() -> bool:
    """Check if dynamic position sizing is enabled from profile config.
    
    This reads from kalshi_crypto_15m.yaml dynamic_sizing.enabled.
    
    Returns:
        True if dynamic sizing is enabled, False otherwise.
    """
    if not _PROFILE_AVAILABLE:
        return False  # Disable if profile unavailable
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.dynamic_sizing_enabled
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read dynamic_sizing_enabled: %s", e)
    
    return False


def _get_dynamic_sizing_base_contracts() -> int:
    """Get base contracts for dynamic sizing from profile config.
    
    This reads from kalshi_crypto_15m.yaml dynamic_sizing.base_contracts.
    
    Returns:
        Base contracts as int.
    """
    if not _PROFILE_AVAILABLE:
        return 6  # Default
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.dynamic_sizing_base_contracts
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read dynamic_sizing_base_contracts: %s", e)
    
    return 6  # Default


def _get_dynamic_sizing_edge_multiplier() -> float:
    """Get edge multiplier for dynamic sizing from profile config.
    
    This reads from kalshi_crypto_15m.yaml dynamic_sizing.edge_multiplier.
    
    Returns:
        Edge multiplier as float.
    """
    if not _PROFILE_AVAILABLE:
        return 2.0  # 2026-07-05: Updated default from 0.5 to 2.0 based on Turbine research
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.dynamic_sizing_edge_multiplier
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read dynamic_sizing_edge_multiplier: %s", e)
    
    return 2.0  # 2026-07-05: Updated default from 0.5 to 2.0 based on Turbine research


def _get_dynamic_sizing_confidence_multiplier() -> float:
    """Get confidence multiplier for dynamic sizing from profile config.
    
    This reads from kalshi_crypto_15m.yaml dynamic_sizing.confidence_multiplier.
    
    Returns:
        Confidence multiplier as float.
    """
    if not _PROFILE_AVAILABLE:
        return 1.0  # 2026-07-05: Updated default from 0.3 to 1.0 based on Turbine research
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.dynamic_sizing_confidence_multiplier
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read dynamic_sizing_confidence_multiplier: %s", e)
    
    return 1.0  # 2026-07-05: Updated default from 0.3 to 1.0 based on Turbine research


def _get_dynamic_sizing_max_contracts() -> int:
    """Get max contracts for dynamic sizing from profile config.
    
    This reads from kalshi_crypto_15m.yaml dynamic_sizing.max_contracts.
    
    Returns:
        Max contracts as int.
    """
    if not _PROFILE_AVAILABLE:
        return 6  # Slot model: 6 contracts per order ($2.50 global slot allocator)
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.dynamic_sizing_max_contracts
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read dynamic_sizing_max_contracts: %s", e)
    
    return 6  # Slot model: 6 contracts per order ($2.50 global slot allocator)


def _get_dynamic_sizing_min_contracts() -> int:
    """Get min contracts for dynamic sizing from profile config.
    
    This reads from kalshi_crypto_15m.yaml dynamic_sizing.min_contracts.
    
    Returns:
        Min contracts as int.
    """
    if not _PROFILE_AVAILABLE:
        return 1  # Default
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.dynamic_sizing_min_contracts
    except Exception as e:
        logger.warning("[UNIFIED-SIZING] Failed to read dynamic_sizing_min_contracts: %s", e)
    
    return 1  # Default


# =============================================================================
# Kelly Criterion Functions
# =============================================================================

def calculate_kelly_fraction(
    model_prob: float,
    price_cents: int,
    confidence: float = 0.5,
    fractional_kelly: float = 0.50,
    side: str = "yes",
    consider_fee_impact: bool = False,
    fee_cents: Optional[float] = None,
    slippage_cents: Optional[int] = None,
) -> float:
    """Calculate Kelly fraction for a binary option using a single all-in cost.

    The all-in cost includes the contract price, the Kalshi fee, and an
    explicit slippage estimate.  Both the signal-generation EV gate and the
    sizing Kelly calculator now share this cost so they cannot disagree.

    Args:
        model_prob: True probability of winning (0.0-1.0)
        price_cents: Contract price in cents (1-99)
        confidence: Model confidence (0.0-1.0) for weighting
        fractional_kelly: Kelly fraction multiplier (default 0.25 for quarter-Kelly)
        side: "yes" or "no" - informational only, model_prob is side-specific
        consider_fee_impact: If True, include fee and slippage in the cost basis
        fee_cents: Optional per-contract fee in cents (default: compute from Kalshi schedule)
        slippage_cents: Optional slippage in cents (default: profile or env)

    Returns:
        Kelly fraction (0.0 to 1.0). Returns 0.0 if edge is negative.
    """
    # Validate inputs
    if model_prob is None:
        logger.warning("[KELLY] model_prob is None, rejecting")
        return 0.0

    if not (0.0 <= model_prob <= 1.0):
        logger.warning("[KELLY] Invalid model_prob=%.4f, clamping to [0,1]", model_prob)
        model_prob = max(0.0, min(1.0, model_prob))

    if not (0.0 <= confidence <= 1.0):
        logger.warning("[KELLY] Invalid confidence=%.2f, clamping to [0,1]", confidence)
        confidence = max(0.0, min(1.0, confidence))

    price = price_cents / 100.0
    if price <= 0 or price >= 1.0:
        logger.warning("[KELLY] Invalid price=%.2f, cannot calculate Kelly", price)
        return 0.0

    # Single all-in cost basis: price + fee + slippage
    if consider_fee_impact:
        cost = compute_all_in_cost_cents(price_cents, fee_cents, slippage_cents) / 100.0
    else:
        cost = price

    if cost <= 0 or cost >= 1.0:
        logger.warning("[KELLY] Invalid all-in cost=%.4f, cannot calculate Kelly", cost)
        return 0.0

    p = model_prob
    # Kelly for a binary with cost c and payoff 1: f* = (p - c) / (1 - c)
    kelly = (p - cost) / (1.0 - cost)

    # If Kelly is negative, no edge
    if kelly <= 0:
        logger.debug(
            "[KELLY] Negative edge: model_prob=%.4f side=%s price=%.2f cost=%.4f kelly=%.4f",
            model_prob, side, price, cost, kelly
        )
        return 0.0

    # Apply fractional Kelly (quarter-Kelly by default for production)
    fractional = kelly * fractional_kelly

    # 2026-12-03 (Kelly wiring audit): confidence weighting is now
    # shrink-only.  The legacy multiplier (0.5 + 1.5*confidence) ranged up to
    # 2.0x and sat at 1.25x even at the neutral 0.5 default — silently
    # converting the operator-selected quarter-Kelly into up-to-half-Kelly.
    # Kelly theory: the probability input already embodies the estimate, and
    # the fractional multiplier IS the shrinkage for estimation error.
    # Confidence may only shrink size when the estimate is less trusted,
    # never amplify past the chosen fraction — at deep-tail prices (96-99c)
    # the Kelly fraction is hyper-sensitive to the third decimal of p, so
    # amplification here is leverage on top of the noisiest input in the
    # system.
    confidence_multiplier = min(1.0, 0.5 + (confidence * 1.5))
    weighted_kelly = fractional * confidence_multiplier

    # Cap at 1.0 (cannot bet more than 100% of available capital)
    final_kelly = min(1.0, weighted_kelly)

    logger.debug(
        "[KELLY] model_prob=%.4f side=%s price=%.2f cost=%.4f kelly=%.4f "
        "fractional=%.4f confidence=%.2f final=%.4f",
        model_prob, side, price, cost, kelly, fractional, confidence, final_kelly
    )

    return final_kelly


# =============================================================================
# Unified Sizing Function
# =============================================================================


def _shadow_kelly_multiplier() -> float:
    """Intended fractional-Kelly multiplier for shadow targets.

    ``MERID_SHADOW_KELLY_MULTIPLIER`` (default 0.10) is the operator-selected
    policy constant — telemetry only until the validated scalp return model
    authorizes live magnitude.
    """
    try:
        return float(os.environ.get("MERID_SHADOW_KELLY_MULTIPLIER", "0.10"))
    except (TypeError, ValueError):
        return 0.10


def _shadow_kelly_enabled() -> bool:
    return os.environ.get("MERID_SHADOW_KELLY_SIZING", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _kelly_sizing_enabled() -> bool:
    """2026-12-03 (operator directive): fractional-Kelly order sizing.

    ``MERID_KELLY_SIZING_ENABLED`` (default 0 — fail-closed legacy sizing).
    When enabled, the Kelly fraction computed in ``compute_order_size``
    becomes an additional contract-count ceiling: spend = fraction * total
    account equity, contracts = spend / contract_cost.  Free shard cash remains
    a separate collateral feasibility cap.  Every existing cap (lane cap,
    resolved per-order cap, exposure, bankroll, cash) still binds.
    """
    return os.environ.get("MERID_KELLY_SIZING_ENABLED", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def kelly_sizing_enabled() -> bool:
    """Public predicate for cross-module sizing-policy coordination."""
    return _kelly_sizing_enabled()


def _kelly_sizing_fraction() -> float:
    """Fractional-Kelly multiplier for live sizing.

    ``MERID_KELLY_SIZING_FRACTION`` (default 0.25 = quarter-Kelly, the
    research-backed sweet spot for noisy calibrated edges).
    """
    try:
        return float(os.environ.get("MERID_KELLY_SIZING_FRACTION", "0.25"))
    except (TypeError, ValueError):
        return 0.25


def _kelly_sizing_fraction_for_lane(
    lane: Optional[str], tte_seconds: Optional[float] = None
) -> float:
    """Lane-scoped Kelly fraction override.

    ``MERID_KELLY_SIZING_FRACTION_{LANE}`` (lane uppercased, non-alnum ->
    ``_``; e.g. settlement_convergence ->
    ``MERID_KELLY_SIZING_FRACTION_SETTLEMENT_CONVERGENCE``) takes precedence
    over the global ``MERID_KELLY_SIZING_FRACTION``.  Rationale: lanes whose
    probability input is banked-sample arithmetic (settlement_convergence
    in_window) are far better calibrated than model-forecast lanes, so they
    can carry a larger Kelly fraction without the edge-misestimate leverage
    that quarter-Kelly exists to absorb.  Fail-closed: unset/invalid falls
    back to the global fraction.

    2026-12-04 (leverage audit): settlement_convergence pre_window
    admissions (TTE > 60s = outside the banked settlement window) claim a
    Bachelier *forecast*, not banked arithmetic — the documented -496c/4-fill
    overconfidence cohort.  They must NOT inherit the lane's calibrated
    fraction: pre_window resolves
    ``MERID_KELLY_SIZING_FRACTION_{LANE}_PRE_WINDOW`` first, then falls back
    to the GLOBAL fraction (never the lane value).  ``tte_seconds=None``
    is treated as in_window (router callers that cannot supply TTE get the
    lane fraction; the loop's smaller size still wins the router clamp).
    """
    if not lane:
        return _kelly_sizing_fraction()
    _lane_norm = "".join(c if c.isalnum() else "_" for c in str(lane)).upper()
    _lane_low = str(lane).strip().lower()
    _key = f"MERID_KELLY_SIZING_FRACTION_{_lane_norm}"
    if _lane_low == "settlement_convergence":
        try:
            _tte = float(tte_seconds) if tte_seconds is not None else None
        except (TypeError, ValueError):
            _tte = None
        # settlement_distribution._SETTLEMENT_WINDOW_SECONDS = 60 — the
        # in_window phase is exactly TTE <= 60s.
        if _tte is not None and _tte > 60.0:
            _raw_pw = os.environ.get(f"{_key}_PRE_WINDOW")
            if _raw_pw not in (None, ""):
                try:
                    return float(_raw_pw)
                except (TypeError, ValueError):
                    pass
            return _kelly_sizing_fraction()
    _raw = os.environ.get(_key)
    if _raw not in (None, ""):
        try:
            return float(_raw)
        except (TypeError, ValueError):
            pass
    return _kelly_sizing_fraction()


def _kelly_sizing_max_contracts() -> float:
    """Hard ceiling on Kelly-sized contract count.

    ``MERID_KELLY_SIZING_MAX_CONTRACTS`` defaults to the production 6-contract
    ceiling; lane/resolved/exposure caps may still bind lower.
    """
    try:
        return max(0.0, min(float(os.environ.get("MERID_KELLY_SIZING_MAX_CONTRACTS", "6")), 6.0))
    except (TypeError, ValueError):
        return 6.0


def _kelly_dr_kelly_enabled() -> bool:
    """2026-12-04: distributionally-robust Kelly (Sun & Boyd 2018).

    ``MERID_KELLY_DR_KELLY_ENABLED`` (default 0 — fail-closed).  When on,
    the Kelly fraction is computed on a pessimistic probability bound
    ``p_eff = p - z*sigma`` instead of the point estimate — near-optimal
    growth with materially lower drawdown under estimation uncertainty,
    converging to plain Kelly as sigma -> 0.  Sigma is lane/phases-aware:
    banked-sample settlement p gets a small sigma (its uncertainty is
    already priced by MIN_OBSERVED + the tail reserve), forecast/model
    lanes get the larger default.
    """
    return os.environ.get("MERID_KELLY_DR_KELLY_ENABLED", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _kelly_dr_z() -> float:
    """Pessimism multiplier in standard errors.  ``MERID_KELLY_DR_Z``
    (default 1.0 — one-sigma lower bound)."""
    try:
        return float(os.environ.get("MERID_KELLY_DR_Z", "1.0"))
    except (TypeError, ValueError):
        return 1.0


def _kelly_dr_sigma(lane: Optional[str], tte_seconds: Optional[float]) -> float:
    """Probability standard-error estimate for DR-Kelly.

    ``MERID_KELLY_DR_SIGMA_SETTLEMENT_IN_WINDOW`` (default 0.01) applies to
    settlement_convergence in_window admissions (TTE <= 60s — banked
    settlement arithmetic; residual uncertainty is the unsettled tail the
    lane's reserve already prices).  Everything else — settlement
    pre_window forecasts and all model-prob lanes — uses
    ``MERID_KELLY_DR_SIGMA`` (default 0.03).
    """
    _lane_low = str(lane or "").strip().lower()
    try:
        _tte = float(tte_seconds) if tte_seconds is not None else None
    except (TypeError, ValueError):
        _tte = None
    if _lane_low == "settlement_convergence" and _tte is not None and _tte <= 60.0:
        try:
            return float(os.environ.get("MERID_KELLY_DR_SIGMA_SETTLEMENT_IN_WINDOW", "0.01"))
        except (TypeError, ValueError):
            return 0.01
    try:
        return float(os.environ.get("MERID_KELLY_DR_SIGMA", "0.03"))
    except (TypeError, ValueError):
        return 0.03


def _shadow_kelly_metadata(
    *,
    model_prob: float,
    price_cents: int,
    fee_cents: Optional[float],
    existing_exposure_usd: Decimal,
    available_exposure_usd: Decimal,
    final_contracts: float,
) -> Optional[Dict[str, Any]]:
    """Shadow fractional-Kelly target — telemetry only, never order flow.

    Computes the provisional settlement-binary full-Kelly fraction
    ``f* = max(0, (p - c)/(1 - c))`` on the all-in acquisition cost, applies the
    configured fractional multiplier to the strategy capital sleeve, subtracts
    already-committed exposure, and floors to the centi-contract grid.

    PROVISIONAL: settlement economics do not model scalp exits, failed exits,
    or partial fills.  When a validated ``ScalpReturnModel`` is registered the
    ``return_model`` field reports its version; until then the target is
    labeled ``settlement_proxy_provisional`` and must not size live orders.
    """
    if not _shadow_kelly_enabled():
        return None
    try:
        from merid.risk.capital_sleeve import compute_capital_sleeve
        from merid.risk.scalp_return_model import get_active_return_model

        all_in_cost_cents = compute_all_in_cost_cents(price_cents, fee_cents, 0)
        cost_per_contract_usd = Decimal(str(all_in_cost_cents)) / Decimal("100")
        if cost_per_contract_usd <= 0 or cost_per_contract_usd >= Decimal("1"):
            return {"state": "unavailable", "reason": "invalid_acquisition_cost"}

        p = float(model_prob)
        c_acq = float(cost_per_contract_usd)
        f_star = max(0.0, (p - c_acq) / (1.0 - c_acq)) if c_acq < 1.0 else 0.0

        sleeve = compute_capital_sleeve()
        equity = sleeve.effective_equity_usd
        multiplier = _shadow_kelly_multiplier()
        rm = get_active_return_model()

        out: Dict[str, Any] = {
            "policy": "fractional_kelly_shadow",
            "sizing_policy_version": "shadow_v1",
            "fractional_kelly_multiplier": multiplier,
            "return_model": rm.model_version if rm is not None else "settlement_proxy_provisional",
            "empirical_return_model": "registered" if rm is not None else "unavailable",
            "full_kelly_fraction": f_star,
            "equity_state": sleeve.state,
            "equity_sleeve_usd": sleeve.sleeve_equity_usd,
            "equity_backed_usd": sleeve.backed_equity_usd,
            "effective_equity_usd": equity,
            "existing_exposure_usd": float(existing_exposure_usd),
            "available_exposure_usd": float(available_exposure_usd),
            "all_in_cost_cents": all_in_cost_cents,
            "current_sized_contracts": float(final_contracts),
        }

        if equity is None or equity <= 0:
            out["state"] = "unavailable"
            out["reason"] = "equity_unavailable"
            return out

        target_capital = Decimal(str(multiplier)) * Decimal(str(f_star)) * Decimal(str(equity))
        incremental_capital = max(
            Decimal("0"), target_capital - Decimal(str(existing_exposure_usd))
        )
        naive_contracts = (
            (target_capital / cost_per_contract_usd).quantize(
                CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN
            )
            if cost_per_contract_usd > 0 else Decimal("0")
        )
        target_contracts = (
            (incremental_capital / cost_per_contract_usd).quantize(
                CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN
            )
            if cost_per_contract_usd > 0 else Decimal("0")
        )
        # Cap-fit under the same exposure bound the live path uses.
        cap_fit_contracts = (
            (Decimal(str(available_exposure_usd)) / cost_per_contract_usd).quantize(
                CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN
            )
            if cost_per_contract_usd > 0 else Decimal("0")
        )
        shadow_final = min(target_contracts, cap_fit_contracts)

        out.update({
            "state": "ok",
            "target_capital_usd": float(target_capital),
            "incremental_capital_usd": float(incremental_capital),
            "naive_target_contracts": float(naive_contracts),
            "kelly_target_contracts": float(target_contracts),
            "cap_fit_contracts": float(cap_fit_contracts),
            "shadow_final_contracts": float(shadow_final),
            "binding_constraints": [
                c for c, v in (
                    ("exposure_cap", cap_fit_contracts < target_contracts),
                    ("incremental_exhausted", incremental_capital <= 0),
                ) if v
            ],
        })
        return out
    except Exception:
        return {"state": "unavailable", "reason": "shadow_computation_error"}

def compute_order_size(
    bankroll_usd: Decimal,
    price_cents: int,
    asset: str,
    edge_pct: Optional[Decimal] = None,
    confidence: Optional[Decimal] = None,
    consider_fee_impact: bool = False,
    estimated_fee_cents: Optional[float] = None,
    min_notional_usd: Optional[Decimal] = None,
    min_contracts: Optional[float] = None,
    max_notional_usd: Optional[Decimal] = None,  # NEW: explicit max_notional from profile
    time_of_day_multiplier: float = 1.0,  # 2026 Research-Based Risk Management: Time-of-day risk scaling
    tte_seconds: Optional[float] = None,  # Time to expiry in seconds for TTE regime multiplier
    model_prob: Optional[float] = None,  # 2026-07-12: Model probability for Kelly calculation
    side: str = "yes",  # 2026-07-13: Side for Kelly calculation (yes/no)
    metadata: Optional[dict] = None,  # 2026-07-31: Metadata for sweet spot price adjustment tracking
    flb_position_multiplier: float = 1.0,  # 2026-08-01: FLB-aware position sizing multiplier
    stake_cap_usd: Optional[Decimal] = None,
    kelly_reject_on_no_edge: bool = True,
    kelly_no_edge_floor_contracts: Optional[float] = None,
    decision_lane: Optional[str] = None,  # 2026-12-04: lane-scoped Kelly fraction
    liquidity_role: Optional[str] = None,  # maker/taker for exact cash-fit fees
    available_cash_usd: Optional[Union[Decimal, float, int]] = None,  # spendable collateral cash
) -> Tuple[float, Decimal, dict]:
    """Compute order size under the fixed-exposure-cap model with Kelly filtering.

    This is the SINGLE SOURCE OF TRUTH for order sizing in 15m agents.
    All percentage-based sizing has been removed in favor of the resolved
    fixed exposure cap (``fixed_exposure_cap_usd``, production $2.50).

    NEW (2026-07-12): Kelly Criterion integration
    - Uses Kelly fraction to filter trades with no edge
    - Confidence-weighted Kelly for intelligent position sizing
    - Still respects the fixed global cap via slot allocation

    Formula:
        1. Calculate Kelly fraction from model_prob, price, confidence
        2. If Kelly fraction is 0, reject (no edge)
        3. Use the resolved fixed exposure cap (fixed_exposure_cap_usd)
        4. Check existing total exposure from slot allocator
        5. Available exposure = cap - existing_exposure
        6. If available_exposure >= contract_cost, allow up to the configured
           per-order contract max (6 in production)
        7. Clamp to the equity-scaled equal-worst-case-loss budget for the
           entry price (static 50c when equity is unavailable)
        8. Otherwise, reject (no slots available)

    Example with existing_exposure=$0.65, price_cents=35, cap=$2.50:
        available_exposure = $2.50 - $0.65 = $1.85
        contract_cost = $0.35
        max_by_exposure = 5.28 -> then risk-scaled budget caps near 1.4 contracts
    
    Args:
        bankroll_usd: Current bankroll in USD (from Kalshi API) - kept for compatibility
        price_cents: Price per contract in cents (0-99)
        asset: Asset symbol (e.g., "BTC", "ETH", "SOL", "XRP", "DOGE")
        model_prob: Model probability (0.0-1.0) for Kelly calculation
    
    Returns:
        Tuple of (count, notional_usd, metadata_dict)
    
    Raises:
        ValueError: If price_cents <= 0 (invalid price)
    """
    # CRITICAL: Guard against invalid price (price=0 causes notional=0)
    if price_cents <= 0:
        logger.error(
            "[UNIFIED-SIZING] INVALID_PRICE: price_cents=%d for asset=%s - "
            "cannot size order with zero/negative price, order sizing failed",
            price_cents, asset
        )
        raise ValueError(f"Invalid price_cents={price_cents} for asset={asset} - must be > 0")

    # ``side`` is the model/held outcome, not the wire action.  Legacy producers
    # sometimes spell it buy_yes/buy_no; normalize those forms so Kelly and the
    # correlated same-side strip cap cannot be bypassed by vocabulary drift.
    _raw_side = str(side or "").strip().lower()
    if _raw_side in ("yes", "no"):
        side = _raw_side
    elif _raw_side.endswith("_yes"):
        side = "yes"
    elif _raw_side.endswith("_no"):
        side = "no"

    # 2026-07-12: Kelly Criterion filtering
    # CRITICAL FIX 2026-08-08: Always re-run Kelly/sizing against the final repriced
    # price. Previously SWEET-SPOT-EXECUTION set a flag that bypassed Kelly, letting
    # mispriced orders through. Now that repricing is explicit and side-aware, the
    # edge/sizing must be recalculated at the submitted price.
    _kelly_frac: Optional[float] = None
    _kelly_dr_sigma_applied: Optional[float] = None
    _kelly_p_eff: Optional[float] = None
    _fee_cents: Optional[float] = None
    _slippage_cents: Optional[int] = None
    _ev_net: Optional[float] = None
    _all_in_cost_cents: Optional[float] = None
    if model_prob is not None:
        confidence_float = float(confidence) if confidence is not None else 0.5

        # All-in cost is always computed for telemetry, but only used for Kelly
        # gating when consider_fee_impact is True (default False preserves legacy
        # test expectations; production callers pass consider_fee_impact=True).
        if consider_fee_impact or estimated_fee_cents is not None:
            if estimated_fee_cents is not None:
                _fee_cents = float(estimated_fee_cents)
            _all_in_cost_cents = compute_all_in_cost_cents(price_cents, _fee_cents, _slippage_cents)
            _ev_net = (model_prob * 100.0) - _all_in_cost_cents

        # 2026-12-04 (DR-Kelly): size on the pessimistic probability bound
        # p_eff = p - z*sigma(lane, tte) instead of the point estimate when
        # MERID_KELLY_DR_KELLY_ENABLED.  Banked-sample settlement p gets the
        # small in-window sigma; forecast/model lanes the larger default.
        # Only active under Kelly sizing — the legacy reject-filter path is
        # unchanged.  model_prob itself is untouched for telemetry.
        _kelly_model_prob = model_prob
        if _kelly_sizing_enabled() and _kelly_dr_kelly_enabled():
            _dr_sig = _kelly_dr_sigma(decision_lane, tte_seconds)
            if _dr_sig > 0:
                _kelly_p_eff = max(0.0, float(model_prob) - _kelly_dr_z() * _dr_sig)
                _kelly_dr_sigma_applied = _dr_sig
                _kelly_model_prob = _kelly_p_eff

        kelly_fraction = calculate_kelly_fraction(
            model_prob=_kelly_model_prob,
            price_cents=price_cents,
            confidence=confidence_float,
            fractional_kelly=(
                _kelly_sizing_fraction_for_lane(decision_lane, tte_seconds)
                if _kelly_sizing_enabled()
                else 0.50
            ),  # Lane-scoped when sizing enabled; env-tunable
            side=side,
            consider_fee_impact=consider_fee_impact or estimated_fee_cents is not None,
            fee_cents=_fee_cents,
            slippage_cents=_slippage_cents,
        )
        _kelly_frac = kelly_fraction

        # If Kelly fraction is 0, reject (no edge) — unless the caller runs
        # Kelly sizing-only (stamped-economics lanes): a non-positive fraction
        # then floors size downstream instead of rejecting the probe.
        if kelly_fraction <= 0:
            if kelly_reject_on_no_edge:
                logger.info(
                    "[UNIFIED-SIZING] Kelly filter: asset=%s model_prob=%.2f price=%dc kelly=%.4f - NO EDGE, rejecting",
                    asset, model_prob, price_cents, kelly_fraction
                )
                return 0.0, Decimal("0"), {
                    "bankroll_usd": float(bankroll_usd),
                    "price_cents": price_cents,
                    "asset": asset,
                    "reason": "kelly_no_edge",
                    "model_prob": model_prob,
                    "kelly_fraction": kelly_fraction,
                    "all_in_cost_cents": _all_in_cost_cents,
                    "ev_net_cents": _ev_net,
                }
            logger.info(
                "[UNIFIED-SIZING] Kelly non-positive edge (sizing-only): asset=%s model_prob=%.2f price=%dc kelly=%.4f - floor sizing applies",
                asset, model_prob, price_cents, kelly_fraction
            )
        else:
            logger.info(
                "[UNIFIED-SIZING] Kelly filter passed: asset=%s model_prob=%.2f price=%dc kelly=%.4f",
                asset, model_prob, price_cents, kelly_fraction
            )
    
    # Fixed-dollar total exposure model - slot-based position management.
    # All percentage-based sizing has been removed; production cash exposure
    # across all positions is bounded by the resolved $2.50 cap.

    # Step 1: Get fixed exposure cap from the resolved live config.
    # The resolved config is the single source of truth for the cap.
    fixed_exposure_cap_usd = Decimal("2.50")  # Conservative fallback; runtime resolver overrides
    try:
        from merid.risk.global_slot_allocator import get_fixed_exposure_cap_usd

        fixed_exposure_cap_usd = Decimal(str(get_fixed_exposure_cap_usd()))
    except Exception:
        # Fallback to active profile if the runtime resolver itself is unavailable.
        if _PROFILE_AVAILABLE and is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            fixed_exposure_cap_usd = Decimal(str(profile.risk_policy_fixed_exposure_cap_usd))
    
    # Step 2: Get existing total exposure from slot allocator
    # CRITICAL FIX: 2026-07-13 - Use slot_allocator for exposure check
    # Slot allocator is the authoritative source for exposure tracking including allocated slots
    # Position cache only tracks filled positions, not allocated slots
    existing_exposure_usd = Decimal("0")
    try:
        from merid.risk.global_slot_allocator import get_global_slot_allocator
        slot_allocator = get_global_slot_allocator()
        
        # CRITICAL FIX (2026-07-31): Sync slot allocator with position cache before checking exposure
        # This prevents state drift where slots remain allocated even though positions no longer exist
        # This is the root cause of "total_exposure=1.00 when no positions exist" issue
        sync_count = slot_allocator.sync_with_position_cache()
        if sync_count > 0:
            logger.info("[UNIFIED-SIZING] Synced slot allocator with position cache: removed %d orphaned slots", sync_count)
        
        existing_exposure_usd = Decimal(str(slot_allocator.get_total_exposure()))
    except Exception as e:
        logger.error(
            "[UNIFIED-SIZING] Failed to get existing exposure from slot allocator — rejecting fail-closed: %s",
            e,
        )
        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "reason": "exposure_state_untrusted",
            "error": str(e),
        }
    
    # Step 3: Calculate available exposure (cash notional at risk)
    available_exposure_usd = fixed_exposure_cap_usd - existing_exposure_usd
    
    # Step 4: Calculate contract cost and contract par value
    contract_cost_usd = Decimal(str(price_cents)) / Decimal("100")
    contract_par_value_usd = KALSHI_CONTRACT_PAR_VALUE_USD

    # Step 4a: Compute the maximum fractional count that fits under any explicit
    # per-order notional cap (legacy percentage-based fallback), using cash cost.
    max_by_notional: Optional[Decimal] = None
    if max_notional_usd is not None:
        max_by_notional = Decimal(str(max_notional_usd)) / contract_cost_usd
        if max_by_notional < CONTRACT_COUNT_QUANTUM:
            logger.warning(
                "[UNIFIED-SIZING] CAPITAL_INSUFFICIENT: asset=%s price=%dc contract_cost=%.2f "
                "exceeds max_notional_usd=%.2f - rejecting order",
                asset, price_cents, float(contract_cost_usd), float(max_notional_usd)
            )
            return 0.0, Decimal("0"), {
                "bankroll_usd": float(bankroll_usd),
                "price_cents": price_cents,
                "asset": asset,
                "reason": "capital_insufficient_max_notional",
                "contract_cost_usd": float(contract_cost_usd),
                "max_notional_usd": float(max_notional_usd),
            }

    # Step 5: Check if we have enough exposure slot (cash cost, not par value)
    min_position_value_for_trade = CONTRACT_COUNT_QUANTUM * contract_cost_usd
    if available_exposure_usd < min_position_value_for_trade:
        logger.warning(
            "[UNIFIED-SIZING] Insufficient exposure slot: available=%.2f, needed_min=%.2f, existing=%.2f, cap=%.2f asset=%s",
            float(available_exposure_usd), float(min_position_value_for_trade), float(existing_exposure_usd),
            float(fixed_exposure_cap_usd), asset
        )
        # Debug: log slot allocator state for troubleshooting
        try:
            from merid.risk.global_slot_allocator import get_global_slot_allocator
            slot_allocator = get_global_slot_allocator()
            slots = slot_allocator.get_slots_by_asset(asset) if asset else []
            logger.warning(
                "[UNIFIED-SIZING] Slot allocator state: total_slots=%d, asset_slots=%d, total_exposure=%.2f",
                slot_allocator.get_slot_count(), len(slots), slot_allocator.get_total_exposure()
            )
            for slot in slots:
                logger.warning(
                    "[UNIFIED-SIZING] Active slot: slot_id=%s ticker=%s entry_price=%dc exposure=%.2f status=%s",
                    slot.slot_id, slot.ticker, slot.entry_price_cents, slot.exposure_usd, slot.status
                )
        except Exception as e:
            logger.warning("[UNIFIED-SIZING] Failed to log slot allocator state: %s", e)

        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "reason": "insufficient_exposure_slot",
            "available_exposure_usd": float(available_exposure_usd),
            "contract_cost_usd": float(contract_cost_usd),
            "existing_exposure_usd": float(existing_exposure_usd),
        }

    # Step 6: Compute target contract count (fractional allowed, 2 decimals)
    # 2026-08-22: Size up to the configured per-asset max while staying inside the
    # fixed global exposure cap (resolved fixed_exposure_cap_usd, production $2.50).
    if _is_dynamic_sizing_enabled():
        target_contracts = Decimal(str(_get_dynamic_sizing_base_contracts()))
        if target_contracts < CONTRACT_COUNT_QUANTUM:
            target_contracts = CONTRACT_COUNT_QUANTUM
    else:
        target_contracts = Decimal(str(_get_max_contracts_per_asset(asset)))

    # Step 7: Get effective max contracts cap (per-asset, dynamic, and live config)
    max_contracts_cap = Decimal(str(_get_max_contracts_per_asset(asset)))
    if _is_dynamic_sizing_enabled():
        dynamic_max = Decimal(str(_get_dynamic_sizing_max_contracts()))
        if dynamic_max < CONTRACT_COUNT_QUANTUM:
            dynamic_max = CONTRACT_COUNT_QUANTUM
        max_contracts_cap = min(max_contracts_cap, dynamic_max)

    # 2026-08-29: Respect the resolved live-config per-order contract cap.  The
    # canary invariant forces max_contracts_per_order=1 even if the profile's
    # per-asset max_contracts is 2.  Use the allocator's runtime resolver rather
    # than reading only the resolved-config object: before startup resolution
    # (and in focused tests) the operator's lower MERID_MAX_CONTRACTS_PER_ORDER
    # safety cap must still bind.
    try:
        from merid.risk.global_slot_allocator import get_max_contracts_per_order

        resolved_max = Decimal(str(get_max_contracts_per_order()))
        if resolved_max < CONTRACT_COUNT_QUANTUM:
            resolved_max = CONTRACT_COUNT_QUANTUM
        max_contracts_cap = min(max_contracts_cap, resolved_max)
    except Exception as exc:
        logger.warning("[UNIFIED-SIZING] Failed to read resolved max_contracts_per_order: %s", exc)

    # Step 8: Cap by the number of *fractional* contracts that fit in the
    # available fixed exposure (cash notional), the available bankroll, and
    # the cash needed to enter.  Use contract cost, not Kalshi par.
    # 2026-09-14: reserve fee headroom so total cost (notional + fee) does
    # not exceed spendable cash.  The exact reserve is computed below at the
    # venue's fractional-cent precision; there is no whole-cent minimum fee.
    max_by_exposure = available_exposure_usd / contract_cost_usd
    max_by_bankroll = bankroll_usd / contract_cost_usd

    # Kalshi collateralizes entries with spendable cash, not total account
    # equity.  Equity includes open-position value and cannot be recycled as
    # collateral for a new entry.  Callers that have the venue breakdown pass
    # available_cash_usd explicitly; legacy/test callers omit it, in which
    # case bankroll_usd is retained as the backward-compatible conservative
    # input.  The exchange-shard cache can only tighten this bound further.
    try:
        spendable_usd = (
            Decimal(str(available_cash_usd))
            if available_cash_usd is not None
            else bankroll_usd
        )
    except Exception:
        spendable_usd = Decimal("0")
    try:
        from merid.event_venues.kalshi.shard_funding import last_result as _shard_last_result

        _sf = _shard_last_result()
        if _sf is not None and _sf.shard_balances:
            _shard_cash = _sf.shard_balances.get(_sf.trading_shard, Decimal("0"))
            spendable_usd = min(spendable_usd, _shard_cash)
    except Exception:
        pass

    max_by_cash_cost = spendable_usd / contract_cost_usd if spendable_usd > 0 else Decimal("0")

    contract_count = min(target_contracts, max_contracts_cap, max_by_exposure, max_by_bankroll, max_by_cash_cost)
    if max_by_notional is not None:
        contract_count = min(contract_count, max_by_notional)
    # 2026-12-03 (operator directive): fractional-Kelly sizing ceiling.
    # Kelly fractions apply to total account equity, not declining free
    # collateral.  Using spendable cash here double-counts positions already
    # open: each filled entry consumes cash and would mechanically shrink the
    # next Kelly bet even though total wealth is unchanged.  The separate
    # spendable-cash fit below still ensures the order is collateralizable on
    # the correct exchange shard.  Applies strictly as an additional ceiling —
    # lane caps, the resolved per-order cap, exposure, bankroll and cash fits
    # all still bind.
    # Stamped-economics lanes run this sizing-only (kelly_reject_on_no_edge
    # False): positive edge sizes down to Kelly, non-positive edge floors at
    # kelly_no_edge_floor_contracts so deliberate weak probes keep their
    # price-aware equal-dollar validation size.
    kelly_sizing_applied = False
    kelly_contracts_sized: Optional[float] = None
    if _kelly_sizing_enabled() and _kelly_frac is not None:
        if _kelly_frac > 0:
            kelly_spend_usd = Decimal(str(_kelly_frac)) * bankroll_usd
            # The binary-Kelly fraction is defined on TOTAL upfront cost.
            # When fee impact is part of the Kelly cost basis, the contract
            # conversion must divide by that same all-in per-contract cost;
            # dividing by price alone silently overbets by (price+fee)/price.
            kelly_cost_usd = contract_cost_usd
            if (
                (consider_fee_impact or estimated_fee_cents is not None)
                and _all_in_cost_cents is not None
                and _all_in_cost_cents > 0
            ):
                kelly_cost_usd = Decimal(str(_all_in_cost_cents)) / Decimal("100")
            kelly_contracts = kelly_spend_usd / kelly_cost_usd
            _kelly_max_ct = Decimal(str(_kelly_sizing_max_contracts()))
            if _kelly_max_ct > 0:
                kelly_contracts = min(kelly_contracts, _kelly_max_ct)
            kelly_contracts_sized = float(kelly_contracts)
            # 2026-12-07 (inversion fix): if this lane has an authorized probe/floor
            # for non-positive edge, a positive-edge trade must not size smaller
            # than that floor (a better trade should never receive less size
            # than a zero-edge probe in the same lane).
            if kelly_no_edge_floor_contracts is not None:
                _floor_ct = Decimal(str(kelly_no_edge_floor_contracts))
                if kelly_contracts < _floor_ct:
                    kelly_contracts = _floor_ct
            if kelly_contracts < contract_count:
                contract_count = kelly_contracts
                kelly_sizing_applied = True
        elif kelly_no_edge_floor_contracts is not None:
            _kf = Decimal(str(kelly_no_edge_floor_contracts))
            kelly_contracts_sized = float(_kf)
            if _kf < contract_count:
                contract_count = _kf
                kelly_sizing_applied = True

    stake_cap_applied = False
    if stake_cap_usd is not None:
        stake_cap = Decimal(str(stake_cap_usd))
        if not stake_cap.is_finite() or stake_cap < 0:
            raise ValueError("invalid stake cap")
        stake_cost_usd = contract_cost_usd
        _stake_fee_cents = estimated_fee_cents
        if _stake_fee_cents is None:
            try:
                from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

                _stake_role = "maker" if str(liquidity_role or "").strip().lower() == "maker" else "taker"
                _stake_fee_cents = float(
                    kalshi_fee_cents_exact(price_cents / 100.0, Decimal("1.0"), _stake_role)
                )
            except Exception:
                _stake_fee_cents = 0.0
        stake_cost_usd += Decimal(str(_stake_fee_cents or 0.0)) / Decimal("100")
        stake_max_count = stake_cap / stake_cost_usd if stake_cost_usd > 0 else Decimal("0")
        stake_cap_applied = stake_max_count < contract_count
        contract_count = min(contract_count, stake_max_count)

    # 2026-12-21: enforce the equal-worst-case-dollar-loss budget in the
    # single sizing authority, not only in the upstream decision layer.  This
    # keeps direct/router-resubmitted lane orders from bypassing the budget.
    # Fee units are cents per contract and role-aware (maker=0 on the active
    # crypto schedule); the final router pass recomputes at the final mode.
    risk_scaled_applied = False
    risk_scaled_max_contracts: Optional[float] = None
    if risk_scaled_sizing_enabled():
        try:
            _budget_fee_cents = (
                float(estimated_fee_cents)
                if estimated_fee_cents is not None
                else None
            )
            if _budget_fee_cents is None:
                from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

                _budget_role = "maker" if str(liquidity_role or "").strip().lower() == "maker" else "taker"
                _budget_fee_cents = float(
                    kalshi_fee_cents_exact(price_cents / 100.0, Decimal("1.0"), _budget_role)
                )
            risk_scaled_max_contracts = risk_scaled_contracts_for_price(
                float(price_cents),
                fee_cents=_budget_fee_cents,
                loss_budget_cents=per_trade_loss_budget_cents(
                    equity_usd=float(bankroll_usd)
                ),
            )
            _risk_scaled_count = Decimal(str(risk_scaled_max_contracts))
            if _risk_scaled_count < contract_count:
                contract_count = _risk_scaled_count
                risk_scaled_applied = True
        except Exception as _rs_exc:
            # This is a loss-containment control.  If its economics cannot be
            # established, fail closed rather than silently restoring the
            # legacy fixed-contract bias.
            logger.warning(
                "[UNIFIED-SIZING] risk-scaled sizing failed for asset=%s price=%dc: %s — rejecting entry",
                asset, price_cents, _rs_exc,
            )
            return 0.0, Decimal("0"), {
                "bankroll_usd": float(bankroll_usd),
                "price_cents": price_cents,
                "asset": asset,
                "reason": "risk_scaled_sizing_error",
            }

    # Exact fee reserve: Kalshi charges rate*C*P*(1-P) rounded up to $0.0001
    # (verified against V2 fill records; NOT ceil'd to a whole cent).  Shrink
    # the count on the centi-contract grid (ROUND_DOWN) until notional + exact
    # taker fee fits within spendable cash.
    try:
        from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

        # 2026-12-07: using taker economics for a post-only maker order is not
        # a conservative approximation; it is the wrong economic contract and
        # needlessly shrinks viable fractional size.  Solve the exact centi-
        # contract maximum by binary search.  A linear per-one-contract fee
        # estimate is not sufficient here because Kalshi rounds the *aggregate*
        # fee to centi-cents: it can incorrectly reject the boundary size even
        # when premium + exact aggregate fee equals spendable cash.
        _fee_role = "maker" if str(liquidity_role or "").strip().lower() == "maker" else "taker"
        _q = contract_count.quantize(CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN)

        def _cash_cost_units(_units: int) -> Decimal:
            _contracts = Decimal(_units) * CONTRACT_COUNT_QUANTUM
            _fee_usd = kalshi_fee_cents_exact(price_cents / 100.0, _contracts, _fee_role) / 100
            return _contracts * contract_cost_usd + _fee_usd

        _cap_units = int((_q / CONTRACT_COUNT_QUANTUM).to_integral_value(rounding=ROUND_DOWN))
        if spendable_usd > 0 and contract_cost_usd > 0:
            # Fees are non-negative, so the premium-only count is a safe upper
            # bound for the exact monotonic premium+fee cost function.
            _premium_units = int(
                ((spendable_usd / contract_cost_usd) / CONTRACT_COUNT_QUANTUM)
                .to_integral_value(rounding=ROUND_DOWN)
            )
            _hi = max(0, min(_cap_units, _premium_units))
        else:
            _hi = 0
        _lo = 0
        while _lo < _hi:
            _mid = (_lo + _hi + 1) // 2
            if _cash_cost_units(_mid) <= spendable_usd:
                _lo = _mid
            else:
                _hi = _mid - 1
        contract_count = min(contract_count, Decimal(_lo) * CONTRACT_COUNT_QUANTUM)
    except Exception as exc:
        logger.warning(
            "[UNIFIED-SIZING] fee-aware cash fit failed for asset=%s price=%dc: %s — rejecting entry",
            asset, price_cents, exc,
        )
        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "reason": "fee_cash_fit_error",
        }

    # 2026-12-05 (correlation fix): aggregate same-side strip dollar cap.
    # The strip count cap bounds *positions*; with fractional-Kelly sizing
    # each same-side entry can carry an independent Kelly stake, so the
    # cluster silently holds ~N x Kelly on one correlated crypto factor.
    # Cap this order's notional so open_same_side_cost + this_cost stays
    # within MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC x total equity — the cluster
    # counts as ~one Kelly unit.  Free shard cash is the wrong base because it
    # declines as entries consume collateral and recursively tightens the cap
    # without any change in account wealth.  Strip cost is directional premium
    # exposure (price x contracts), deliberately excluding non-refundable
    # entry fees; the independent per-trade loss budget owns premium+fee
    # worst-case cash loss.  Applies to the final count (post Kelly,
    # stake-cap and fee fit) so floors cannot bypass it.  State errors reject
    # fail-closed: unknown correlated exposure is not zero exposure.
    try:
        from merid.prediction import directional_regime as _dr_ss

        _ss_frac = _dr_ss.strip_same_side_cap_frac()
        if _ss_frac > 0 and side in ("yes", "no") and contract_count > 0:
            _ss_open = _dr_ss.open_same_side_cost_usd(side)
            _ss_cap_usd = Decimal(str(_ss_frac)) * bankroll_usd
            _ss_room_usd = _ss_cap_usd - Decimal(str(_ss_open))
            _ss_premium_cost_usd = Decimal(str(price_cents)) / Decimal("100")
            _ss_max_count = (
                _ss_room_usd / _ss_premium_cost_usd
                if _ss_premium_cost_usd > 0
                else Decimal("0")
            )
            if _ss_max_count < contract_count:
                if _ss_max_count < CONTRACT_COUNT_QUANTUM:
                    logger.info(
                        "[UNIFIED-SIZING] strip_same_side_cap: asset=%s side=%s "
                        "open_cost=%.2f cap=%.2f room=%.2f -> reject",
                        asset, side, _ss_open, float(_ss_cap_usd),
                        float(_ss_room_usd),
                    )
                    return 0.0, Decimal("0"), {
                        "bankroll_usd": float(bankroll_usd),
                        "price_cents": price_cents,
                        "asset": asset,
                        "side": side,
                        "reason": "strip_same_side_cap",
                        "open_same_side_cost_usd": _ss_open,
                        "same_side_cap_usd": float(_ss_cap_usd),
                    }
                # Snap the clamped count down to the orderable grid —
                # _ss_max_count is a raw dollar/price quotient that can
                # carry sub-quantum precision the router cannot express.
                contract_count = _ss_max_count.quantize(
                    CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN
                )
                if contract_count < CONTRACT_COUNT_QUANTUM:
                    return 0.0, Decimal("0"), {
                        "bankroll_usd": float(bankroll_usd),
                        "price_cents": price_cents,
                        "asset": asset,
                        "side": side,
                        "reason": "strip_same_side_cap",
                        "open_same_side_cost_usd": _ss_open,
                        "same_side_cap_usd": float(_ss_cap_usd),
                    }
                logger.info(
                    "[UNIFIED-SIZING] strip_same_side_cap clamped: asset=%s "
                    "side=%s open_cost=%.2f cap=%.2f -> count=%.2f",
                    asset, side, _ss_open, float(_ss_cap_usd),
                    float(contract_count),
                )
    except Exception as _ss_exc:
        logger.warning(
            "[UNIFIED-SIZING] same-side strip cap failed for asset=%s side=%s: %s — rejecting entry fail-closed",
            asset, side, _ss_exc,
        )
        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "side": side,
            "reason": "strip_same_side_cap_error",
        }

    # 2026-08-28: Half-Kelly / daily-weekly cap sizing.  The UnifiedRiskManager
    # tracks realized PnL and throttles or blocks new size when the daily or
    # weekly loss cap is approached.  This is a fail-closed companion to the
    # half-Kelly fraction used above.
    # FAIL CLOSED: if the risk manager itself is unavailable, current risk state
    # cannot be established — new entries must size to zero rather than assume
    # the full (unthrottled) scale.
    # 2026-09-27: Operator kill switch.  MERID_DISABLE_LOSS_CAP=1 bypasses the
    # daily/weekly loss throttle entirely (the profile already sets
    # guardrails.daily_loss_enabled=false; this flag aligns the sizing layer).
    loss_cap_disabled = os.getenv(
        "MERID_DISABLE_LOSS_CAP", "0"
    ).strip().lower() in ("1", "true", "yes", "on")
    risk_manager_failed = False
    loss_size_scale = 1.0
    if loss_cap_disabled:
        logger.info(
            "[UNIFIED-SIZING] Daily/weekly loss cap disabled via "
            "MERID_DISABLE_LOSS_CAP; sizing asset=%s on cash/exposure only",
            asset,
        )
    else:
        try:
            from merid.risk.unified_risk_manager import get_unified_risk_manager
            loss_size_scale = get_unified_risk_manager().get_loss_adjusted_size_scale()
        except Exception as _rm_exc:
            logger.critical(
                "[UNIFIED-SIZING] RISK_MANAGER_UNAVAILABLE: cannot establish loss-throttle "
                "state for asset=%s (%s) — fail-closed: new entry size forced to zero",
                asset, _rm_exc, exc_info=True,
            )
            risk_manager_failed = True
            loss_size_scale = 0.0
            # Operator-visible alert + tamper-evident audit record (same convention
            # as strategy.py bankroll-unavailable handling).
            try:
                from core.event_bus import get_event_bus
                get_event_bus().emit("risk.risk_manager_unavailable", {
                    "asset": asset,
                    "reason": "risk_manager_exception",
                    "error": str(_rm_exc),
                    "action": "reject_sizing",
                })
            except Exception:
                pass
            try:
                from core.risk_audit_chain import get_risk_audit_chain
                get_risk_audit_chain().log_event("risk.risk_manager_unavailable", {
                    "asset": asset,
                    "reason": "risk_manager_exception",
                    "error": str(_rm_exc)[:200],
                    "action": "reject_sizing",
                })
            except Exception as _audit_exc:
                logger.debug("Audit log failed (non-critical): %s", _audit_exc)
    if not loss_cap_disabled and loss_size_scale <= 0.0:
        logger.warning(
            "[UNIFIED-SIZING] Daily/weekly loss cap hit; rejecting size for asset=%s",
            asset,
        )
        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "reason": "risk_manager_unavailable" if risk_manager_failed else "daily_weekly_loss_cap",
        }

    # Scale by the loss/heat multiplier and quantize to the Kalshi-supported
    # centi-contract precision (2 decimal places).  Sizes smaller than one
    # centi-contract are treated as zero to avoid sub-minimal submissions.
    scaled = (contract_count * Decimal(str(loss_size_scale))).quantize(CONTRACT_COUNT_QUANTUM, rounding=ROUND_DOWN)
    if scaled < CONTRACT_COUNT_QUANTUM:
        logger.warning(
            "[UNIFIED-SIZING] Insufficient exposure for requested count: "
            "available=$%.2f, price=%dc, target=%s, max_cap=%s, by_exposure=%s, loss_scale=%.4f, asset=%s",
            float(available_exposure_usd), price_cents, target_contracts, max_contracts_cap, max_by_exposure,
            loss_size_scale, asset
        )
        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "reason": "insufficient_exposure_for_requested_count",
            "available_exposure_usd": float(available_exposure_usd),
            "contract_cost_usd": float(contract_cost_usd),
            "existing_exposure_usd": float(existing_exposure_usd),
            "max_contracts_cap": float(max_contracts_cap),
            "target_contracts": float(target_contracts),
            "max_by_exposure": float(max_by_exposure),
            "loss_size_scale": float(loss_size_scale),
        }

    order_notional_usd = scaled * contract_cost_usd

    # 2026-08-01: Apply FLB position sizing multiplier
    # FLB multiplier reduces effective position size based on FLB risk zones
    # Since slot-based model enforces the configured max, we pass this in metadata for downstream use
    # The order router can use this to adjust position sizing or reject high-risk trades
    if flb_position_multiplier != 1.0:
        logger.info(
            "[UNIFIED-SIZING] FLB position multiplier applied: asset=%s price=%dc flb_multiplier=%.2f "
            "(FLB-aware position sizing based on research-backed risk zones)",
            asset, price_cents, flb_position_multiplier
        )

    logger.info(
        "[UNIFIED-SIZING] Slot-based sizing: asset=%s price=%dc cost=$%.2f "
        "existing_exposure=$%.2f available=$%.2f cap=$%.2f contracts=%.2f flb_multiplier=%.2f",
        asset, price_cents, float(contract_cost_usd), float(existing_exposure_usd),
        float(available_exposure_usd), float(fixed_exposure_cap_usd), float(scaled), flb_position_multiplier
    )
    
    # Step 8: Validate min_notional and min_contracts if provided
    #
    # 2026-12-04 (dust-size fix, operator directive + literature-backed):
    # the guard below existed but was never armed — no caller passed
    # min_contracts — so fractional-Kelly ceilings of 0.01-0.24 contracts
    # reached the router and filled.  That is mathematically non-viable on
    # Kalshi: fees round UP so that fee+positionCost lands on a centi-cent,
    # and below ~0.5 contracts the rounding overhead alone exceeds any
    # plausible edge (at 0.02 contracts the position value is ~1c and the
    # rounding distortion approaches 100%).  Kelly best practice is
    # unambiguous: when the optimal size falls below the viable minimum,
    # the correct action is to NOT TRADE — flooring up would overbet a
    # noise-level edge estimate.  When Kelly sizing is enabled and the
    # caller did not specify a floor, arm the guard at
    # MERID_KELLY_SIZING_MIN_CONTRACTS (default 0.25; stamped-lane
    # sizing-only floors are their price-aware equal-dollar probe sizes, while
    # positive-but-tiny ceilings below the viable fractional minimum are
    # correctly rejected).
    if min_contracts is None and _kelly_sizing_enabled():
        try:
            min_contracts = float(os.environ.get(
                "MERID_KELLY_SIZING_MIN_CONTRACTS", "0.25"))
        except Exception:
            min_contracts = 0.25
    if min_notional_usd is not None and order_notional_usd < min_notional_usd:
        logger.info(
            "[UNIFIED-SIZING] Undersized trade: notional=%.2f < min_notional=%.2f. Rejecting.",
            float(order_notional_usd), float(min_notional_usd)
        )
        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "reason": "below_min_notional",
            "order_notional_usd": float(order_notional_usd),
            "min_notional_usd": float(min_notional_usd),
        }
    
    if min_contracts is not None and scaled < Decimal(str(min_contracts)):
        logger.info(
            "[UNIFIED-SIZING] Undersized trade: count=%s < min_contracts=%s. Rejecting.",
            scaled, min_contracts
        )
        return 0.0, Decimal("0"), {
            "bankroll_usd": float(bankroll_usd),
            "price_cents": price_cents,
            "asset": asset,
            "reason": "below_min_contracts",
            "contract_count": float(scaled),
            "min_contracts": min_contracts,
        }
    
    # Return result
    fee_adjusted = bool(
        consider_fee_impact and estimated_fee_cents is not None and float(estimated_fee_cents) > 0
    )

    metadata = {
        "bankroll_usd": float(bankroll_usd),
        "price_cents": price_cents,
        "asset": asset,
        "contract_count": float(scaled),
        "order_notional_usd": float(order_notional_usd),
        "existing_exposure_usd": float(existing_exposure_usd),
        "available_exposure_usd": float(available_exposure_usd),
        "fixed_exposure_cap_usd": float(fixed_exposure_cap_usd),
        "flb_position_multiplier": flb_position_multiplier,  # 2026-08-01: FLB multiplier for downstream use
        "liquidity_role": liquidity_role,
        "consider_fee_impact": bool(consider_fee_impact),
        "fee_adjusted": fee_adjusted,
        "estimated_fee_cents": float(estimated_fee_cents) if estimated_fee_cents is not None else None,
        "stake_cap_applied": stake_cap_applied,
        "stake_cap_usd": str(stake_cap_usd) if stake_cap_usd is not None else None,
        "risk_scaled_sizing_enabled": risk_scaled_sizing_enabled(),
        "risk_scaled_applied": bool(risk_scaled_applied),
        "risk_scaled_max_contracts": risk_scaled_max_contracts,
        "per_trade_loss_budget_cents": per_trade_loss_budget_cents(
            equity_usd=float(bankroll_usd)
        ),
        "kelly_sizing_enabled": _kelly_sizing_enabled(),
        "kelly_sizing_applied": bool(kelly_sizing_applied),
        "kelly_contracts_sized": kelly_contracts_sized,
        "kelly_fraction_sizing": (float(_kelly_frac) if _kelly_frac is not None else None),
        "kelly_bankroll_basis_usd": float(bankroll_usd),
        "available_cash_usd": (
            float(available_cash_usd) if available_cash_usd is not None else None
        ),
        "spendable_cash_usd": float(spendable_usd),
        "kelly_dr_sigma": _kelly_dr_sigma_applied,
        "kelly_p_eff": _kelly_p_eff,
    }
    
    # Add Kelly information if model_prob was provided
    if model_prob is not None:
        confidence_float = float(confidence) if confidence is not None else 0.5
        _fee_cents: Optional[float] = None
        _slippage_cents: Optional[int] = None
        if consider_fee_impact or estimated_fee_cents is not None:
            if estimated_fee_cents is not None:
                _fee_cents = float(estimated_fee_cents)
            _all_in_cost_cents = compute_all_in_cost_cents(price_cents, _fee_cents, _slippage_cents)
            _ev_net = (model_prob * 100.0) - _all_in_cost_cents
            metadata["all_in_cost_cents"] = _all_in_cost_cents
            metadata["ev_net_cents"] = _ev_net
            metadata["fee_cents"] = compute_fee_cents(price_cents) if _fee_cents is None else _fee_cents
            metadata["slippage_cents"] = _slippage_cents if _slippage_cents is not None else _get_slippage_cents()

        # 2026-12-07: record the actual Kelly fraction computed for sizing
        # (_kelly_frac with DR-Kelly and lane overrides) instead of a hardcoded
        # dummy re-calculation.
        if _kelly_frac is not None:
            kelly_fraction = _kelly_frac
        else:
            kelly_fraction = calculate_kelly_fraction(
                model_prob=model_prob,
                price_cents=price_cents,
                confidence=confidence_float,
                fractional_kelly=(
                    _kelly_sizing_fraction_for_lane(decision_lane, tte_seconds)
                    if _kelly_sizing_enabled()
                    else 0.50
                ),
                side=side,
                consider_fee_impact=consider_fee_impact or estimated_fee_cents is not None,
                fee_cents=_fee_cents,
                slippage_cents=_slippage_cents,
            )
        metadata["model_prob"] = model_prob
        metadata["confidence"] = confidence_float
        metadata["kelly_fraction"] = float(kelly_fraction)
        # 2026-11-XX: shadow fractional-Kelly target (telemetry only) —
        # records what a 0.10-Kelly policy on the capital sleeve WOULD size,
        # alongside the cap-driven count actually returned.  Purely additive;
        # never influences the returned count.
        metadata["shadow_kelly"] = _shadow_kelly_metadata(
            model_prob=model_prob,
            price_cents=price_cents,
            fee_cents=_fee_cents,
            existing_exposure_usd=existing_exposure_usd,
            available_exposure_usd=available_exposure_usd,
            final_contracts=float(scaled),
        )

    logger.info(
        "[UNIFIED-SIZING] Final sizing: asset=%s contracts=%.2f notional=$%.2f price=%dc "
        "total_exposure_after=$%.2f",
        asset, float(scaled), float(order_notional_usd), price_cents,
        float(existing_exposure_usd + order_notional_usd)
    )
    
    return float(scaled), order_notional_usd, metadata
