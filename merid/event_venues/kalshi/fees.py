"""Kalshi Fee Calculator — Unified fee computation module.

Provides fee calculation for Kalshi binary contracts using the canonical
published schedule (verified against the July 2026 fee schedule PDF and
live V2 fill records — see AGENTS.md):

    fee_dollars = ceil(rate * C * P * (1 - P) -> $0.0001)

with a flat taker ``rate=0.07`` (maker ``rate=0.0175`` on series that
declare maker fees).  The per-fill fee audit compares the venue's
reported fee against this model and remains the drift detector.

Historical note: an earlier version of this module modeled volume tiers
(7%/5%/3%) and a whole-cent ceiling.  Kalshi's schedule has no volume
tiers — the only multiplier is the per-market ``M`` (default 1).  The
tier table is retained inertly for reference but is no longer used:
callers always get the canonical flat schedule.

Usage::

    from merid.event_venues.kalshi.fees import (
        calculate_kalshi_fee_cents,
        calculate_kalshi_fee_per_contract_cents,
        calculate_fee_drag_bps,
        calculate_total_cost_bps,
    )

    fee = calculate_kalshi_fee_cents(contracts=100, price_cents=55)
    drag_bps = calculate_fee_drag_bps(contracts=100, price_cents=55)
    total_cost = calculate_total_cost_bps(
        price_cents=55,
        contracts=100,
        slippage_bps=10
    )
"""

from __future__ import annotations

import math
import os
from decimal import Decimal, ROUND_CEILING
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union

from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.fees")

from merid.event_venues.kalshi.risk_parameters import (
    FEE_TIER_SMALL_MIN,
    FEE_TIER_SMALL_MAX,
    FEE_TIER_MEDIUM_MIN,
    FEE_TIER_MEDIUM_MAX,
    FEE_TIER_LARGE_MIN,
    FEE_TIER_LARGE_MAX,
    FEE_RATE_SMALL,
    FEE_RATE_MEDIUM,
    FEE_RATE_LARGE,
)

# Fee tier configuration (contract_count range -> rate)
TIER_RATES: Dict[Tuple[int, int], Decimal] = {
    (FEE_TIER_SMALL_MIN, FEE_TIER_SMALL_MAX): Decimal(str(FEE_RATE_SMALL)),           # < 100 contracts: 7%
    (FEE_TIER_MEDIUM_MIN, FEE_TIER_MEDIUM_MAX): Decimal(str(FEE_RATE_MEDIUM)),       # 100-999 contracts: 5%
    (FEE_TIER_LARGE_MIN, FEE_TIER_LARGE_MAX): Decimal(str(FEE_RATE_LARGE)), # 1000+: 3%
}

MIN_FEE_CENTS: int = 1
"""Minimum fee per contract in cents (cent-rounding floor).

The parabolic fee formula ceil(rate * C * P * (1-P) * 100) produces the
Kalshi-per-contract fee.  Live API verification (2026-08-17) confirms the
minimum realized fee is the ceiling to the nearest cent (1¢ at OTM/ITM
extremes), not a 2¢ floor.  This constant is kept as a defensive lower bound
so an invalid zero-price input cannot return a sub-cent fee.
"""


def _get_rate_for_contracts(contracts: int) -> Decimal:
    """Return the canonical flat event-contract taker rate.

    Kalshi event contracts have no volume-tier discount.  The historical tier
    table above is retained only as inert documentation of the retired local
    model; compatibility helpers must not resurrect it.
    """
    return Decimal("0.07")


def calculate_kalshi_fee_cents(
    contracts: int,
    price_cents: Union[int, float, Decimal],
    use_decimal: bool = True
) -> int:
    """Calculate Kalshi fee in cents using official formula.
    
    Kalshi Fee Formula:
        fee = ceil(rate * C * P * (1-P) * 100)
    where:
        rate = tiered rate (7%, 5%, or 3%)
        C = number of contracts
        P = price as decimal (cents / 100)
    
    Args:
        contracts: Number of contracts
        price_cents: Price per contract in cents (0-100)
        use_decimal: Use Decimal for precision (recommended, default True)
        
    Returns:
        Fee in cents (>= 1 for valid trades, 0 for invalid/edge cases)
        
    CRITICAL FIX: Added input validation for production safety
        
    Examples:
        >>> calculate_kalshi_fee_cents(10, 55)
        18  # 18 cents fee for 10 contracts at 55 cents
        
        >>> calculate_kalshi_fee_cents(100, 50)
        128  # 128 cents at tier 2 rate (5%)
        
    Reference:
        https://kalshi.com/docs/kalshi-fee-schedule.pdf
    """
    # CRITICAL FIX: Comprehensive input validation for production safety
    # Validate contracts
    if contracts <= 0:
        return 0
    if contracts > 100000:  # Sanity check for extreme values
        raise ValueError(f"contracts={contracts} exceeds maximum allowed (100000)")
    
    # Validate price_cents
    if price_cents <= 0 or price_cents >= 100:
        return 0
    if not isinstance(price_cents, (int, float, Decimal)):
        raise TypeError(f"price_cents must be int, float, or Decimal, got {type(price_cents)}")

    # Additional validation for extreme prices
    if price_cents < 1 or price_cents > 99:
        # Log warning but still calculate (could be valid edge case)
        logger.warning(f"fees.py: Extreme price_cents={price_cents} - verifying calculation accuracy")

    # Canonical flat taker rate (Kalshi 2026): 0.07 * C * P * (1-P).
    # The retired tier table (7%/5%/3%) modeled volume discounts that do
    # not exist in the published schedule — orders >=100 contracts were
    # under-charged ~28%.  This function returns *integer cents* by
    # contract (whole-cent ceiling, MIN_FEE_CENTS floor) so it remains a
    # conservative upper-bound estimate for exit-profitability and
    # net-edge floors; callers needing exact accounting must use
    # merid.event_venues.kalshi.parabolic_fees.kalshi_fee_cents_exact
    # ($0.0001 quantum) instead.
    rate = Decimal("0.07")
    p = Decimal(str(price_cents)) / Decimal("100")
    raw = rate * Decimal(str(contracts)) * p * (Decimal("1") - p)
    fee_cents = (raw * Decimal("100")).quantize(
        Decimal("1"), rounding=ROUND_CEILING
    )
    return max(int(fee_cents), MIN_FEE_CENTS)


def calculate_kalshi_fee_per_contract_cents(
    contracts: int,
    price_cents: Union[int, float, Decimal]
) -> float:
    """Calculate average fee per contract in cents.
    
    Args:
        contracts: Number of contracts
        price_cents: Price per contract in cents
        
    Returns:
        Average fee per contract in cents
    """
    if contracts <= 0:
        return 0.0
    
    total_fee = calculate_kalshi_fee_cents(contracts, price_cents)
    return total_fee / contracts


def calculate_fee_drag_bps(
    contracts: int,
    price_cents: Union[int, float, Decimal],
    position_value_cents: Optional[int] = None
) -> int:
    """Calculate fee drag in basis points relative to position value.
    
    Fee drag = (total_fees / position_value) * 10000
    
    Args:
        contracts: Number of contracts
        price_cents: Price per contract in cents
        position_value_cents: Optional explicit position value (defaults to contracts * price)
        
    Returns:
        Fee drag in basis points
    """
    fee_cents = calculate_kalshi_fee_cents(contracts, price_cents)
    
    if position_value_cents is None:
        position_value_cents = contracts * float(price_cents)
    
    if position_value_cents <= 0:
        return 0
    
    # (fee / value) * 10000 = bps
    return (fee_cents * 10000) // position_value_cents


def calculate_net_edge_bps(
    contracts: int,
    price_cents: Union[int, float, Decimal],
    gross_edge_bps: int,
    slippage_bps: int = 0,
    other_costs_bps: int = 0
) -> int:
    """Calculate net edge after fees, slippage, and other costs.
    
    Net Edge = Gross Edge - Fee Drag - Slippage - Other Costs
    
    Args:
        contracts: Number of contracts
        price_cents: Price per contract in cents
        gross_edge_bps: Gross edge in basis points
        slippage_bps: Expected slippage in basis points
        other_costs_bps: Other costs in basis points
        
    Returns:
        Net edge in basis points
    """
    fee_drag = calculate_fee_drag_bps(contracts, price_cents)
    
    return gross_edge_bps - fee_drag - slippage_bps - other_costs_bps


def calculate_breakeven_edge_bps(
    contracts: int,
    price_cents: Union[int, float, Decimal],
    slippage_bps: int = 0
) -> int:
    """Calculate minimum edge required to break even after fees.
    
    Args:
        contracts: Number of contracts
        price_cents: Price per contract in cents
        slippage_bps: Expected slippage in basis points
        
    Returns:
        Breakeven edge in basis points
    """
    fee_drag = calculate_fee_drag_bps(contracts, price_cents)
    return fee_drag + slippage_bps + 1  # +1 for positive edge


def analyze_fee_structure(
    price_cents: Union[int, float, Decimal],
    max_contracts: int = 1000
) -> Dict[int, Dict[str, Union[int, float]]]:
    """Analyze fee structure across contract tiers.
    
    Useful for debugging and fee optimization.
    
    Args:
        price_cents: Price per contract in cents
        max_contracts: Maximum contracts to analyze
        
    Returns:
        Dict mapping contract count to fee analysis
    """
    results = {}
    
    # Tier boundaries
    test_counts = [1, 10, 50, 99, 100, 250, 500, 999, 1000]
    
    for count in test_counts:
        if count > max_contracts:
            break
            
        fee = calculate_kalshi_fee_cents(count, price_cents)
        fee_per_contract = fee / count
        position_value = count * int(price_cents)
        drag_bps = calculate_fee_drag_bps(count, price_cents, position_value)
        
        results[count] = {
            "total_fee_cents": fee,
            "fee_per_contract_cents": fee_per_contract,
            "position_value_cents": position_value,
            "fee_drag_bps": drag_bps,
        }
    
    return results


def get_tier_info(contracts: int) -> Dict[str, Union[int, str, Decimal]]:
    """Get information about the fee tier for a contract count.
    
    Args:
        contracts: Number of contracts
        
    Returns:
        Tier information dict
    """
    for (low, high), rate in TIER_RATES.items():
        if low <= contracts < high:
            return {
                "tier": 1 if low == 0 else 2 if low == 100 else 3,
                "min_contracts": low,
                "max_contracts": high if high < 999999999 else "unlimited",
                "rate": rate,
                "rate_pct": float(rate) * 100,
            }
    
    return {
        "tier": 3,
        "min_contracts": 1000,
        "max_contracts": "unlimited",
        "rate": Decimal("0.03"),
        "rate_pct": 3.0,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# Fee-aware take-profit / exit economics (canonical taker schedule)
# ═══════════════════════════════════════════════════════════════════════════════

MERID_EXIT_MIN_PROFIT_CENTS = int(os.getenv("MERID_EXIT_MIN_PROFIT_CENTS", "2"))
MERID_TAKE_PROFIT_MIN_GROSS_PROFIT_CENTS = int(
    os.getenv("MERID_TAKE_PROFIT_MIN_PROFIT_CENTS", "5")
)
# Backwards-compatible alias used by position.py / loop_15m.
TAKE_PROFIT_MIN_PROFIT_CENTS = MERID_TAKE_PROFIT_MIN_GROSS_PROFIT_CENTS
MERID_TAKE_PROFIT_FEE_BUFFER_CENTS = int(
    os.getenv("MERID_TAKE_PROFIT_FEE_BUFFER_CENTS", "1")
)
MERID_TP_DEBOUNCE_MS = int(os.getenv("MERID_TP_DEBOUNCE_MS", "0"))


def _quantity_cc_for_size(size: Union[Decimal, int, float, str]) -> Decimal:
    """Convert whole-contract size to centi-contracts (quantity_cc)."""
    if size is None:
        return Decimal("0")
    return Decimal(str(size)) * Decimal("100")


def _taker_fee_cents_for_fill(price_cents: int, quantity_cc: Decimal) -> Decimal:
    """Return total taker fee in Decimal cents using the canonical schedule."""
    from merid.prediction.kalshi_maker_taker_contract import (
        compute_fee_estimate,
        LiquidityRole,
        DEFAULT_FEE_SCHEDULE,
    )

    if quantity_cc <= 0 or not (0 < price_cents < 100):
        return Decimal("0")
    estimate = compute_fee_estimate(
        LiquidityRole.TAKER,
        float(price_cents),
        quantity_cc,
        DEFAULT_FEE_SCHEDULE,
    )
    return Decimal(estimate.fee_cents)


def compute_taker_fee_total_cents(
    price_cents: float,
    size: Union[Decimal, int, float, str],
) -> Decimal:
    """Exact total-order taker fee in fractional cents for ``size`` contracts.

    This is the fee gate/accounting input for fractional exits.  The legacy
    integer helpers are conservative display bounds and must not silently tax
    a sub-contract order as if it were a full contract.
    """
    quantity_cc = _quantity_cc_for_size(size)
    return _taker_fee_cents_for_fill(price_cents, quantity_cc)


def compute_taker_fee_per_contract_cents(
    price_cents: float,
    size: Union[Decimal, int, float, str],
) -> Decimal:
    """Per-contract taker fee for a single fill using the canonical schedule."""
    quantity_cc = _quantity_cc_for_size(size)
    if quantity_cc <= 0 or not (0 < price_cents < 100):
        return Decimal("0")
    fee = _taker_fee_cents_for_fill(price_cents, quantity_cc)
    per_contract = fee / Decimal(str(size))
    # Preserve fractional-cent economics.  The venue fee itself is already
    # ceiled at the total-order centi-cent grid; rounding the average again to
    # a whole cent overstates a 0.5ct 90c fill's cost as 1.00c/contract when
    # the executable truth is 0.64c/contract.  Micro-cent ceiling is only a
    # defensive representation bound, not a policy surcharge.
    return per_contract.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)


def compute_round_trip_taker_fee_per_contract_cents(
    entry_price_cents: float,
    exit_price_cents: float,
    size: Union[Decimal, int, float, str],
) -> Decimal:
    """
    Per-contract round-trip taker fee using the canonical fee schedule.

    The estimate uses the taker coefficient from ``DEFAULT_FEE_SCHEDULE``,
    which is the same schedule used by the order router.  The exact total-order
    fee is already conservative at the venue's centi-cent rounding grid; the
    per-contract average must remain fractional rather than being ceiled again
    to a whole cent.
    """
    quantity_cc = _quantity_cc_for_size(size)
    if quantity_cc <= 0 or not (0 < entry_price_cents < 100) or not (0 < exit_price_cents < 100):
        return Decimal("0")
    entry_fee = _taker_fee_cents_for_fill(entry_price_cents, quantity_cc)
    exit_fee = _taker_fee_cents_for_fill(exit_price_cents, quantity_cc)
    total = entry_fee + exit_fee
    per_contract = total / Decimal(str(size))
    return per_contract.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)


def min_profitable_exit_price_cents(
    entry_price_cents: float,
    size: Union[Decimal, int, float, str],
    gross_min_cents: int = MERID_TAKE_PROFIT_MIN_GROSS_PROFIT_CENTS,
    net_min_cents: int = MERID_EXIT_MIN_PROFIT_CENTS,
    buffer_cents: int = MERID_TAKE_PROFIT_FEE_BUFFER_CENTS,
    max_iterations: int = 5,
    ticker: Optional[str] = None,
) -> Optional[float]:
    """Minimum executable exit price clearing gross and net fee floors.

    The economic requirement is continuous, but the returned price must be
    representable on the market grid.  For tapered-tail crypto 15m markets the
    smallest valid price may be decimal (for example 95.3c); unknown markets
    conservatively remain whole-cent.
    """
    try:
        entry = Decimal(str(entry_price_cents))
    except Exception:
        return None
    if not (Decimal("0") < entry < Decimal("100")) or size is None or Decimal(str(size)) <= 0:
        return None

    from merid.event_venues.kalshi.price_grid import quantize_price_to_grid_cents

    target = entry + Decimal(str(gross_min_cents))
    executable_target: Optional[Decimal] = None
    for _ in range(max_iterations):
        fee_per_contract = compute_round_trip_taker_fee_per_contract_cents(
            float(entry), float(target), size
        )
        net_required = (
            entry
            + Decimal(str(buffer_cents))
            + fee_per_contract
            + Decimal(str(net_min_cents))
        )
        gross_required = entry + Decimal(str(gross_min_cents))
        required = max(gross_required, net_required)
        if target >= required:
            executable_target = quantize_price_to_grid_cents(
                target,
                direction="up",
                ticker=ticker,
            )
            break
        target = required
        if target >= Decimal("100"):
            break

    if executable_target is None:
        executable_target = quantize_price_to_grid_cents(
            target,
            direction="up",
            ticker=ticker,
        )
    if executable_target is None or executable_target >= Decimal("100"):
        return None
    # Preserve the historical whole-cent ceiling for markets without a proven
    # tapered grid, while allowing valid 99.x tail prices on crypto 15m series.
    if ticker is None and executable_target > Decimal("99"):
        executable_target = Decimal("99")
    return (
        int(executable_target)
        if executable_target == executable_target.to_integral_value()
        else float(executable_target)
    )


def is_exit_net_profitable(
    entry_price_cents: float,
    exit_price_cents: float,
    size: Union[Decimal, int, float, str],
    min_net_profit_per_contract_cents: int = MERID_EXIT_MIN_PROFIT_CENTS,
) -> Tuple[bool, Decimal]:
    """Return (profitable, net_cents) for a proposed exit after round-trip taker fees."""
    if (
        not (0 < entry_price_cents < 100)
        or not (0 < exit_price_cents < 100)
        or size is None
        or Decimal(str(size)) <= 0
    ):
        return False, Decimal("0")
    quantity_cc = _quantity_cc_for_size(size)
    entry_fee = _taker_fee_cents_for_fill(entry_price_cents, quantity_cc)
    exit_fee = _taker_fee_cents_for_fill(exit_price_cents, quantity_cc)
    gross = Decimal(str(size)) * (Decimal(str(exit_price_cents)) - Decimal(str(entry_price_cents)))
    net = gross - (entry_fee + exit_fee)
    min_net = Decimal(min_net_profit_per_contract_cents) * Decimal(str(size))
    return net >= min_net, net


@dataclass
class ExitTargetsValidation:
    """Structured result of exit-target validation.

    This is the canonical policy contract for take-profit and stop-loss
    targets: a target is accepted only if it is on the correct side of the
    all-in entry basis, lies inside the valid price range, and (for a take
    profit) yields a non-negative net P&L after round-trip taker fees.
    """

    valid: bool
    take_profit_price_cents: Optional[float] = None
    stop_loss_price_cents: Optional[float] = None
    reason: str = ""
    invalid_reasons: List[str] = field(default_factory=list)


def validate_exit_policy_targets(
    entry_price_cents: float,
    take_profit_price_cents: Optional[float],
    stop_loss_price_cents: Optional[float],
    side: str,
    size: Union[Decimal, int, float, str],
    gross_min_cents: int = MERID_TAKE_PROFIT_MIN_GROSS_PROFIT_CENTS,
    net_min_cents: int = MERID_EXIT_MIN_PROFIT_CENTS,
) -> ExitTargetsValidation:
    """Validate take-profit and stop-loss targets against a canonical basis.

    Prices are in the contract's own side-space (YES cents for long YES,
    NO cents for long NO).  A long position in either side profits when the
    own-side price rises, so the same directional check applies to both.

    Args:
        entry_price_cents: Canonical all-in entry price in cents.
        take_profit_price_cents: Proposed take-profit price, or None.
        stop_loss_price_cents: Proposed stop-loss price, or None.
        side: "yes" or "no"; used for audit/logging, not direction math.
        size: Number of contracts (Decimal/int/float/str).
        gross_min_cents: Minimum gross profit required for a take-profit.
        net_min_cents: Minimum net profit per contract after round-trip fees.

    Returns:
        ExitTargetsValidation with the accepted (possibly cleared) prices and
        a machine-readable reason list.
    """
    reasons: List[str] = []
    valid = True

    if not (0 < entry_price_cents < 100):
        return ExitTargetsValidation(
            False,
            take_profit_price_cents,
            stop_loss_price_cents,
            "INVALID_ENTRY_PRICE",
            ["INVALID_ENTRY_PRICE"],
        )

    if side.lower() not in ("yes", "no"):
        return ExitTargetsValidation(
            False,
            take_profit_price_cents,
            stop_loss_price_cents,
            "INVALID_SIDE",
            ["INVALID_SIDE"],
        )

    if take_profit_price_cents is not None:
        if not (0 < take_profit_price_cents < 100):
            valid = False
            reasons.append("INVALID_TP_OUT_OF_RANGE")
            take_profit_price_cents = None
        elif take_profit_price_cents <= entry_price_cents:
            valid = False
            reasons.append("INVALID_TP_WRONG_SIDE_OF_ENTRY")
            take_profit_price_cents = None
        elif take_profit_price_cents - entry_price_cents < gross_min_cents:
            valid = False
            reasons.append("INVALID_TP_GROSS_INSUFFICIENT")
            take_profit_price_cents = None
        else:
            is_profitable, _ = is_exit_net_profitable(
                entry_price_cents,
                take_profit_price_cents,
                size,
                min_net_profit_per_contract_cents=net_min_cents,
            )
            if not is_profitable:
                valid = False
                reasons.append("INVALID_TP_NET_NEGATIVE")
                take_profit_price_cents = None

    if stop_loss_price_cents is not None:
        if not (0 < stop_loss_price_cents < 100):
            valid = False
            reasons.append("INVALID_SL_OUT_OF_RANGE")
            stop_loss_price_cents = None
        elif stop_loss_price_cents >= entry_price_cents:
            valid = False
            reasons.append("INVALID_SL_WRONG_SIDE_OF_ENTRY")
            stop_loss_price_cents = None

    return ExitTargetsValidation(
        valid,
        take_profit_price_cents,
        stop_loss_price_cents,
        "VALID" if valid else ";".join(reasons),
        reasons,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Backwards compatibility aliases
# ═══════════════════════════════════════════════════════════════════════════════

# These aliases maintain compatibility with existing code while transitioning
def kalshi_fee_cents(contracts: int, price_cents: Union[int, float, Decimal]) -> int:
    """Alias for calculate_kalshi_fee_cents (backwards compatibility)."""
    return calculate_kalshi_fee_cents(contracts, price_cents)


# ═══════════════════════════════════════════════════════════════════════════════
# ORDER-LEVEL FEE CALCULATION WITH CENTICENT ROUNDING (Kalshi 2026 spec)
# ═══════════════════════════════════════════════════════════════════════════════

CENTICENT = Decimal("0.0001")
"""Kalshi fee rounding precision: round up to nearest centicent (0.0001 USD)."""


@dataclass(frozen=True)
class FeeQuote:
    """Structured fee quote for an order.
    
    Used for fee-aware decision making and pre-trade validation.
    """
    liquidity_role: str  # "maker" | "taker"
    multiplier: Decimal
    estimated_total_fee_usd: Decimal
    estimated_fee_per_contract_usd: Decimal
    fee_schedule_version: str = "2026-09"


def kalshi_fee_usd(
    *,
    price_cents: int,
    contracts: Union[int, float, Decimal],
    liquidity_role: str,  # "taker" | "maker"
    fee_multiplier: Decimal = Decimal("1"),
) -> Decimal:
    """Calculate order-level Kalshi fee with centicent rounding (Kalshi 2026 spec).
    
    Official Kalshi fee formula:
        F = roundUp(M * coefficient * C * P * (1-P))
    
    where:
        - M = series-specific fee multiplier (default 1.0)
        - coefficient = active schedule taker/maker rate (plain-quadratic
          crypto 15m series: 0.07 taker, zero maker)
        - C = contract quantity
        - P = execution price in dollars (cents / 100)
        - roundUp to centicent (0.0001 USD) per Kalshi schedule
    
    This is the production-accurate fee calculation that must be used for
    all fee-aware decision making. Do not use static fee_bps or fee_per_contract
    constants, as they do not account for:
    - Order-size dependent rounding effects
    - Series-specific multipliers
    - Maker vs taker fee schedules
    - Parabolic fee curve shape
    
    Args:
        price_cents: Execution price in cents (1-99)
        contracts: Number of contracts (must be positive)
        liquidity_role: "taker" or "maker"
        fee_multiplier: Series-specific multiplier (default 1.0)
        
    Returns:
        Total fee in USD, rounded up to centicent
        
    Raises:
        ValueError: If price_cents not in [1, 99] or contracts <= 0
        
    Examples:
        >>> kalshi_fee_usd(price_cents=50, contracts=100, liquidity_role="taker")
        Decimal('0.0175')  # $1.75 for 100 contracts at 50c
        
        >>> kalshi_fee_usd(price_cents=90, contracts=100, liquidity_role="taker")
        Decimal('0.0063')  # $0.63 for 100 contracts at 90c (lower fee in tail)
        
        >>> kalshi_fee_usd(price_cents=50, contracts=100, liquidity_role="maker")
        Decimal('0.0000')  # active plain-quadratic series charge no maker fee
        
    Reference:
        https://kalshi.com/docs/kalshi-fee-schedule.pdf
        https://help.kalshi.com/en/articles/13823811-limit-orders
    """
    if not 1 <= price_cents <= 99:
        raise ValueError(f"price_cents must be in [1, 99], got {price_cents}")
    if contracts <= 0:
        raise ValueError(f"contracts must be positive, got {contracts}")
    if liquidity_role not in ("taker", "maker"):
        raise ValueError(f"liquidity_role must be 'taker' or 'maker', got {liquidity_role}")

    p = Decimal(price_cents) / Decimal("100")

    try:
        from config.kalshi_fee_schedule import get_active_fee_schedule

        schedule = get_active_fee_schedule()
        coefficient = schedule.taker_rate if liquidity_role == "taker" else schedule.maker_rate
    except Exception:
        coefficient = Decimal("0.07") if liquidity_role == "taker" else Decimal("0.0")

    raw = fee_multiplier * coefficient * Decimal(str(contracts)) * p * (Decimal("1") - p)

    # Per Kalshi schedule: round up to centicent (0.0001 USD)
    return raw.quantize(CENTICENT, rounding=ROUND_CEILING)


def kalshi_fee_per_contract_usd(
    *,
    price_cents: int,
    contracts: int,
    liquidity_role: str = "taker",
    fee_multiplier: Decimal = Decimal("1"),
) -> Decimal:
    """Calculate per-contract fee from order-level total.
    
    Important: Do not compute per-contract fee first and multiply by quantity.
    The rounding is order-level, so per-contract = total_fee / contracts.
    
    Args:
        price_cents: Execution price in cents
        contracts: Number of contracts
        liquidity_role: "taker" or "maker"
        fee_multiplier: Series-specific multiplier
        
    Returns:
        Per-contract fee in USD
    """
    total_fee = kalshi_fee_usd(
        price_cents=price_cents,
        contracts=contracts,
        liquidity_role=liquidity_role,
        fee_multiplier=fee_multiplier,
    )
    return total_fee / Decimal(contracts)


def kalshi_fee_per_contract(contracts: int, price_cents: Union[int, float, Decimal]) -> float:
    """Alias for calculate_kalshi_fee_per_contract_cents (backwards compatibility)."""
    return calculate_kalshi_fee_per_contract_cents(contracts, price_cents)
