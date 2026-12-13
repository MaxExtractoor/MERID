"""Canonical edge computation for Kalshi binary contracts.

This module provides a single source of truth for YES/NO edge computation
to ensure symmetric, mathematically consistent edge calculations across the
entire 15m trading stack.

Canonical formulas:
- YES implied fair price: p_yes = model_prob_yes
- NO implied fair price: p_no = 1 - model_prob_yes
- Edge on YES: edge_yes = p_yes - market_price_yes
- Edge on NO: edge_no = p_no - market_price_no

Reference: pillarlabai.com/blog/how-kalshi-contracts-work
"""

from typing import Tuple, Optional, Union
import logging
import math
import os

logger = logging.getLogger(__name__)


# 2026-08-26: Cents-based, fee-aware edge threshold for Kalshi 15m crypto.
# A flat fractional threshold is the wrong instrument for tick-quantized
# contracts where 1% = 1 cent and the taker fee is price-dependent.
#
# Maker fee assumption: the 15m crypto markets currently carry no maker fee
# (post-only), but this can change.  Set MERID_MAKER_FEE_CENTS to override.
DEFAULT_MAKER_FEE_CENTS = float(os.environ.get("MERID_MAKER_FEE_CENTS", "0.0"))

# Per-asset adverse-selection / liquidity buffer.  BTC is the only 15m crypto
# with enough maker volume that resting orders can be hit without excessive
# adverse selection; the smaller strips behave as taker-only, thin books.
DEFAULT_ADVERSITY_BUFFER_CENTS = 1
ASSET_ADVERSITY_BUFFER_CENTS = {
    "BTC": 0,
    "ETH": 1,
    "SOL": 1,
    "XRP": 1,
    "DOGE": 1,
}

# Emergency revert: set MERID_ENABLE_CENTS_EDGE_GATE=0 to restore the legacy
# flat-fraction gates.
CENTS_EDGE_GATE_ENABLED = os.environ.get("MERID_ENABLE_CENTS_EDGE_GATE", "1").lower() in ("1", "true", "yes")


def required_edge_cents(
    price_cents: Union[int, float],
    liquidity_role: Optional[str] = None,
    asset: Optional[str] = None,
    *,
    spread_cents: Optional[Union[int, float]] = None,
    fee_per_contract_cents: Optional[float] = None,
) -> int:
    """Minimum gross edge (in cents) an entry must clear.

    The edge must cover the liquidity cost, the per-contract fee, and a one-cent
    tick buffer plus an asset-specific adverse-selection allowance.

    Args:
        price_cents: Expected entry price for the selected outcome (1-99).
        liquidity_role: "maker" or "taker".  Defaults to taker.
        asset: Canonical asset (BTC, ETH, SOL, XRP, DOGE).
        spread_cents: Observable bid-ask spread in cents for this outcome.
            If None, a conservative default is used.
        fee_per_contract_cents: Explicit per-contract fee in cents.  If None,
            the Kalshi fee schedule is used for taker; maker uses
            DEFAULT_MAKER_FEE_CENTS.

    Returns:
        Minimum edge in whole cents (>= 1).
    """
    price_cents = float(price_cents)
    if price_cents <= 0 or price_cents >= 100:
        return 1

    role = (liquidity_role or "taker").lower()
    if role not in ("maker", "taker"):
        role = "taker"

    resolved_asset = (asset or "UNKNOWN").upper()
    adversity = ASSET_ADVERSITY_BUFFER_CENTS.get(resolved_asset, DEFAULT_ADVERSITY_BUFFER_CENTS)

    # Fee per contract (exact, sub-cent resolution)
    if fee_per_contract_cents is not None:
        fee = float(fee_per_contract_cents)
    else:
        from decimal import Decimal
        from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

        fee = float(kalshi_fee_cents_exact(price_cents / 100.0, Decimal("1"), role))
        if role == "maker" and DEFAULT_MAKER_FEE_CENTS > 0:
            fee = max(fee, DEFAULT_MAKER_FEE_CENTS)

    # Spread cost: full for taker, half (rounded up) for maker.
    if spread_cents is None:
        default_spread = 2 if role == "taker" else 1
        raw_spread = default_spread
    else:
        raw_spread = float(spread_cents)
    spread_cost = math.ceil(raw_spread / 2.0) if role == "maker" else raw_spread

    # Buffers: at least one cent (the tick) plus adverse selection.
    required = fee + spread_cost + 1 + adversity
    return max(1, math.ceil(required))


def compute_canonical_edges(
    model_prob_yes: float,
    market_price_yes: Optional[float],
    market_price_no: Optional[float],
) -> Tuple[float, float]:
    """Compute YES and NO edges using canonical formula.
    
    Args:
        model_prob_yes: Model's probability of YES outcome (0.0-1.0)
        market_price_yes: Market price for YES contracts (0.0-1.0)
        market_price_no: Market price for NO contracts (0.0-1.0)
        
    Returns:
        Tuple of (edge_yes, edge_no) as fractions (0.0-1.0)
        Returns (0.0, 0.0) if prices are missing
        
    Edge formulas:
        edge_yes = model_prob_yes - market_price_yes
        edge_no = (1 - model_prob_yes) - market_price_no
    """
    if market_price_yes is None and market_price_no is None:
        logger.warning("[CANONICAL-EDGE] Both market prices None, returning zero edges")
        return 0.0, 0.0
    
    # Compute YES edge
    if market_price_yes is not None:
        edge_yes = model_prob_yes - market_price_yes
    else:
        # Derive YES price from NO price if available (binary parity: yes + no = 1)
        if market_price_no is not None:
            market_price_yes = 1.0 - market_price_no
            edge_yes = model_prob_yes - market_price_yes
        else:
            edge_yes = 0.0
    
    # Compute NO edge
    if market_price_no is not None:
        edge_no = (1.0 - model_prob_yes) - market_price_no
    else:
        # Derive NO price from YES price if available (binary parity: yes + no = 1)
        if market_price_yes is not None:
            market_price_no = 1.0 - market_price_yes
            edge_no = (1.0 - model_prob_yes) - market_price_no
        else:
            edge_no = 0.0
    
    logger.debug(
        "[CANONICAL-EDGE] model_prob_yes=%.4f market_yes=%.4f market_no=%.4f -> edge_yes=%.4f edge_no=%.4f",
        model_prob_yes, market_price_yes, market_price_no, edge_yes, edge_no
    )
    
    return edge_yes, edge_no


def select_winner_side(
    edge_yes: float,
    edge_no: float,
    min_edge: float = 0.0,
    min_edge_yes: Optional[float] = None,
    min_edge_no: Optional[float] = None,
    epsilon: float = 1e-6,
) -> str:
    """Select winning side based on edge comparison.

    Args:
        edge_yes: Edge on YES contracts (fraction)
        edge_no: Edge on NO contracts (fraction)
        min_edge: Minimum positive edge threshold (fraction)
        min_edge_yes: Optional per-side threshold for YES (fraction).
            Falls back to ``min_edge`` if not supplied.
        min_edge_no: Optional per-side threshold for NO (fraction).
            Falls back to ``min_edge`` if not supplied.
        epsilon: Tolerance for edge comparison (fraction)

    Returns:
        "yes", "no", or "none"

    Rules:
        - If both edges < 0, return "none"
        - If edge_yes > edge_no + epsilon and edge_yes >= min_yes - epsilon, return "yes"
        - If edge_no > edge_yes + epsilon and edge_no >= min_no - epsilon, return "no"
        - If edges are within epsilon, return "none" (tie)

    CRITICAL FIX: Use epsilon-based threshold comparison to avoid boundary-condition bugs.
    Changed from >= min_edge to >= min_edge - epsilon to handle floating-point precision.
    """
    # Per-side thresholds allow fee-aware gates: YES and NO can have different
    # costs because their market prices (and therefore fees and spreads) differ.
    min_yes = min_edge if min_edge_yes is None else min_edge_yes
    min_no = min_edge if min_edge_no is None else min_edge_no

    # Both edges negative (not just below threshold)
    if edge_yes < 0 and edge_no < 0:
        logger.debug(
            "[WINNER-SELECTION] Both edges negative: edge_yes=%.4f edge_no=%.4f -> none",
            edge_yes, edge_no
        )
        return "none"

    # Check if YES wins
    if edge_yes > edge_no + epsilon and edge_yes >= min_yes - epsilon:
        logger.debug(
            "[WINNER-SELECTION] YES wins: edge_yes=%.4f > edge_no=%.4f (diff=%.4f) >= min_yes-epsilon=%.4f",
            edge_yes, edge_no, edge_yes - edge_no, min_yes - epsilon
        )
        return "yes"

    # Check if NO wins
    if edge_no > edge_yes + epsilon and edge_no >= min_no - epsilon:
        logger.debug(
            "[WINNER-SELECTION] NO wins: edge_no=%.4f > edge_yes=%.4f (diff=%.4f) >= min_no-epsilon=%.4f",
            edge_no, edge_yes, edge_no - edge_yes, min_no - epsilon
        )
        return "no"

    # Tie or too close to call
    logger.debug(
        "[WINNER-SELECTION] Tie/too close: edge_yes=%.4f edge_no=%.4f diff=%.4f < epsilon=%.4f -> none",
        edge_yes, edge_no, abs(edge_yes - edge_no), epsilon
    )
    return "none"


def resolve_gate_side(
    recomputed_side: str,
    decision_side: Optional[str],
    decision_lane_bounded: bool,
) -> Tuple[str, bool]:
    """Resolve which side downstream parity/integrity checks should evaluate.

    Bounded post-only lanes enforce lane-specific, executable-price net EV in
    the decision engine (executable ask, exact fees, depth, reserves) and are
    re-gated at the submitted price downstream.  Re-deriving a threshold
    verdict from orderbook *midpoints* with a second fee table is an
    inconsistent double-gate for them, so their decision side is authoritative.

    Args:
        recomputed_side: Verdict from select_winner_side on midpoint edges.
        decision_side:   The candidate's order side ("yes"/"no").
        decision_lane_bounded: True when the candidate belongs to a bounded
            post-only lane whose economics were already enforced upstream.

    Returns:
        (side, deferred) — the side to use for integrity checks, and whether
        the midpoint verdict was overridden by the decision's authority.
        Non-bounded candidates and unresolvable decision sides keep the
        recomputed verdict (fail closed).
    """
    side = (decision_side or "").strip().lower()
    if decision_lane_bounded and side in ("yes", "no"):
        return side, side != recomputed_side
    return recomputed_side, False


def repriced_parity_edges(
    chosen_side: Optional[str],
    model_prob_yes: Optional[float],
    limit_price_frac: Optional[float],
    yes_bid_cents: Optional[float],
    yes_ask_cents: Optional[float],
    no_bid_cents: Optional[float],
    no_ask_cents: Optional[float],
    liquidity_role: Optional[str],
    fallback_edge_yes: Optional[float],
    fallback_edge_no: Optional[float],
) -> Tuple[Optional[float], Optional[float]]:
    """Reprice YES/NO edges into the bounded lane's executable price space.

    Midpoint edges are exact mirrors by construction (edge_no == -edge_yes),
    so a midpoint argmax vetoes any bounded post-only pick whose executable
    edge disagrees with the mid sign — e.g. a resting 54c NO bid when the book
    is 34/35 x 65/66 and the model's mid-edge leans YES.  The parity
    WINNER_MISMATCH check needs each side's edge at the price that side would
    actually pay:

    - chosen side: its submitted limit price,
    - alternate side: its maker-postable bid (maker role) or the ask
      (taker role — the price to get the alternate exposure immediately).

    A genuine side inversion still fails: the wrong side's edge is deeply
    negative at any executable price.  When inputs are missing the caller's
    fallback edges are returned unchanged (fail closed to prior behavior).
    """
    if (
        chosen_side not in ("yes", "no")
        or model_prob_yes is None
        or limit_price_frac is None
    ):
        return fallback_edge_yes, fallback_edge_no

    p_yes = float(model_prob_yes)
    p_no = 1.0 - p_yes
    lim = float(limit_price_frac)
    is_maker = liquidity_role == "maker"

    if chosen_side == "no":
        alt_px_cents = yes_bid_cents if is_maker else yes_ask_cents
        chosen_edge = p_no - lim
        alt_edge = (p_yes - float(alt_px_cents) / 100.0) if alt_px_cents is not None else None
        if alt_edge is None:
            return fallback_edge_yes, fallback_edge_no
        return alt_edge, chosen_edge

    alt_px_cents = no_bid_cents if is_maker else no_ask_cents
    chosen_edge = p_yes - lim
    alt_edge = (p_no - float(alt_px_cents) / 100.0) if alt_px_cents is not None else None
    if alt_edge is None:
        return fallback_edge_yes, fallback_edge_no
    return chosen_edge, alt_edge


def validate_price_parity(
    market_price_yes: Optional[float],
    market_price_no: Optional[float],
    epsilon: float = 0.01,
) -> bool:
    """Validate that YES and NO prices obey binary parity (yes + no ≈ 1).
    
    Args:
        market_price_yes: Market price for YES contracts (0.0-1.0)
        market_price_no: Market price for NO contracts (0.0-1.0)
        epsilon: Tolerance for parity check (default 1 cent)
        
    Returns:
        True if prices obey parity, False otherwise
    """
    if market_price_yes is None or market_price_no is None:
        logger.debug("[PRICE-PARITY] One or both prices None, skipping validation")
        return True  # Can't validate with missing data
    
    combined = market_price_yes + market_price_no
    parity_ok = abs(combined - 1.0) <= epsilon
    
    if not parity_ok:
        logger.warning(
            "[PRICE-PARITY] VIOLATION: yes=%.4f + no=%.4f = %.4f (expected 1.0, diff=%.4f)",
            market_price_yes, market_price_no, combined, abs(combined - 1.0)
        )
    else:
        logger.debug(
            "[PRICE-PARITY] OK: yes=%.4f + no=%.4f = %.4f (within epsilon=%.4f)",
            market_price_yes, market_price_no, combined, epsilon
        )
    
    return parity_ok


# =============================================================================
# Edge Unit Conversion Helpers
# =============================================================================

def edge_frac_to_pct(edge_frac: float) -> float:
    """Convert edge from fraction to percentage.
    
    Args:
        edge_frac: Edge as fraction (e.g., 0.025 for 2.5%)
        
    Returns:
        Edge as percentage (e.g., 2.5 for 2.5%)
    """
    return edge_frac * 100.0


def edge_pct_to_frac(edge_pct: float) -> float:
    """Convert edge from percentage to fraction.
    
    Args:
        edge_pct: Edge as percentage (e.g., 2.5 for 2.5%)
        
    Returns:
        Edge as fraction (e.g., 0.025 for 2.5%)
    """
    return edge_pct / 100.0


def edge_frac_to_cents(edge_frac: float) -> float:
    """Convert edge from fraction to cents (probability points).
    
    For binary options, 1 cent = 1% probability point.
    
    Args:
        edge_frac: Edge as fraction (e.g., 0.01 for 1%)
        
    Returns:
        Edge in cents (e.g., 1.0 for 1%)
    """
    return edge_frac * 100.0


def edge_cents_to_frac(edge_cents: float) -> float:
    """Convert edge from cents to fraction.
    
    For binary options, 1 cent = 1% probability point.
    
    Args:
        edge_cents: Edge in cents (e.g., 1.0 for 1%)
        
    Returns:
        Edge as fraction (e.g., 0.01 for 1%)
    """
    return edge_cents / 100.0


def model_prob_to_cents(model_prob: float) -> float:
    """Convert model probability to cents (probability points).
    
    Args:
        model_prob: Model probability as fraction (0.0-1.0)
        
    Returns:
        Probability in cents (0-100)
    """
    return model_prob * 100.0


def model_prob_from_cents(prob_cents: float) -> float:
    """Convert probability from cents to fraction.
    
    Args:
        prob_cents: Probability in cents (0-100)
        
    Returns:
        Probability as fraction (0.0-1.0)
    """
    return prob_cents / 100.0
