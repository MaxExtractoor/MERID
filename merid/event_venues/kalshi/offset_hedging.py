"""Offset Hedging Manager for Kalshi 15m Crypto Trading.

Implements offset hedging strategy: when holding YES, buy NO in same market
to cap downside while preserving upside.

Configuration:
- hedge_ratio: 30% hedge, 70% conviction
- min_edge_for_hedge: Only hedge when edge >= 3%
- max_hedge_notional_pct: Max 2% of equity for hedge
- rebalance_threshold: Rebalance when probability drifts > 5%
"""

from __future__ import annotations

import asyncio
import time as _time
from decimal import Decimal, ROUND_FLOOR
from typing import Optional, Tuple

from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.offset_hedging")

_CENTI_CONTRACT = Decimal("0.01")


def _decimal(value, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(default)


def _floor_contracts(value) -> Decimal:
    """Floor a positive contract quantity to Kalshi's 0.01-contract grid."""
    qty = _decimal(value)
    if qty <= 0:
        return Decimal("0.00")
    return qty.quantize(_CENTI_CONTRACT, rounding=ROUND_FLOOR)


# Profile integration
try:
    from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
    _PROFILE_AVAILABLE = True
except ImportError:
    _PROFILE_AVAILABLE = False
    logger.warning("[OFFSET-HEDGING] Profile adapter not available, hedging disabled")


def _is_offset_hedging_enabled() -> bool:
    """Check if offset hedging is enabled from profile config."""
    if not _PROFILE_AVAILABLE:
        return False
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.offset_hedging_enabled
    except Exception as e:
        logger.warning("[OFFSET-HEDGING] Failed to read offset_hedging_enabled: %s", e)
    
    return False


def _get_hedge_ratio() -> float:
    """Get hedge ratio from profile config."""
    if not _PROFILE_AVAILABLE:
        return 0.30  # Default
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.offset_hedging_hedge_ratio
    except Exception as e:
        logger.warning("[OFFSET-HEDGING] Failed to read hedge_ratio: %s", e)
    
    return 0.30  # Default


def _get_min_edge_for_hedge() -> float:
    """Get minimum edge for hedge from profile config."""
    if not _PROFILE_AVAILABLE:
        return 0.03  # Default
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.offset_hedging_min_edge_for_hedge
    except Exception as e:
        logger.warning("[OFFSET-HEDGING] Failed to read min_edge_for_hedge: %s", e)
    
    return 0.03  # Default


def _get_max_hedge_notional_pct() -> float:
    """Get max hedge notional percentage from profile config."""
    if not _PROFILE_AVAILABLE:
        return 0.02  # Default
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.offset_hedging_max_hedge_notional_pct
    except Exception as e:
        logger.warning("[OFFSET-HEDGING] Failed to read max_hedge_notional_pct: %s", e)
    
    return 0.02  # Default


def _get_min_hedge_contracts() -> int:
    """Get minimum hedge contracts from profile config."""
    if not _PROFILE_AVAILABLE:
        return 1  # Default
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.offset_hedging_min_hedge_contracts
    except Exception as e:
        logger.warning("[OFFSET-HEDGING] Failed to read min_hedge_contracts: %s", e)
    
    return 1  # Default


def _get_max_hedge_contracts() -> int:
    """Get maximum hedge contracts from profile config."""
    if not _PROFILE_AVAILABLE:
        return 3  # Default
    
    try:
        if is_profile_active():
            adapter = get_active_profile()
            profile = adapter.profile
            return profile.offset_hedging_max_hedge_contracts
    except Exception as e:
        logger.warning("[OFFSET-HEDGING] Failed to read max_hedge_contracts: %s", e)
    
    return 3  # Default


async def should_hedge_position(
    ticker: str,
    side: str,
    edge_pct: float,
    fill_price_cents: int,
    fill_count: float,
    bankroll_usd: float,
) -> Tuple[bool, Optional[float], Optional[str]]:
    """Determine if a position should be hedged and calculate hedge size.

    Contract quantities are fractional on Kalshi's centi-contract grid.  Ratio,
    max-count, and notional caps are ceilings and are always floored to the
    executable grid.  ``min_hedge_contracts`` is a no-trade threshold: it must
    never floor a smaller hedge upward into extra opposite-side exposure.
    """
    # Check if offset hedging is enabled
    if not _is_offset_hedging_enabled():
        return False, None, "offset_hedging_disabled"
    
    # Check if edge meets minimum threshold
    min_edge = _get_min_edge_for_hedge()
    if edge_pct < min_edge:
        return False, None, f"edge_below_threshold:{edge_pct:.4f}<{min_edge:.4f}"

    fill_count_fp = _decimal(fill_count)
    if fill_count_fp <= 0 or not (0 < float(fill_price_cents) < 100):
        return False, None, f"invalid_fill_economics:count={fill_count}:price={fill_price_cents}"
    
    # Calculate hedge notional cap
    max_hedge_notional_pct = _get_max_hedge_notional_pct()
    max_hedge_notional_usd = bankroll_usd * max_hedge_notional_pct
    
    # Calculate hedge ratio and floor the resulting quantity to centi-contracts.
    hedge_ratio = _get_hedge_ratio()
    hedge_count_fp = _floor_contracts(fill_count_fp * _decimal(hedge_ratio))
    uncapped_count_fp = hedge_count_fp
    
    # Max count and max notional are ceilings.  Never clamp upward.
    min_contracts_fp = _decimal(_get_min_hedge_contracts())
    max_contracts_fp = _floor_contracts(_get_max_hedge_contracts())
    if hedge_count_fp > max_contracts_fp:
        hedge_count_fp = max_contracts_fp

    # Cap the cash cost of the opposite leg actually purchased.  If a YES
    # contract filled at 10c, the offsetting NO leg is priced near 90c; using
    # the original 10c fill price understates hedge cash consumption by 9x.
    from merid.event_venues.kalshi.binary_price_space import yes_to_no_price as _y2n_hedge
    _hedge_px_exact = _y2n_hedge(fill_price_cents)
    hedge_price_dec = Decimal(str(_hedge_px_exact))
    hedge_notional_usd = float((hedge_count_fp * hedge_price_dec) / Decimal("100"))
    if hedge_notional_usd > max_hedge_notional_usd:
        notional_cap_fp = _floor_contracts(
            (_decimal(max_hedge_notional_usd) * Decimal("100")) / hedge_price_dec
        )
        hedge_count_fp = min(hedge_count_fp, notional_cap_fp)
        hedge_notional_usd = float((hedge_count_fp * hedge_price_dec) / Decimal("100"))
        logger.info(
            "[OFFSET-HEDGING] Hedge notional capped: original=$%.2f cap=$%.2f contracts=%.2f",
            float((uncapped_count_fp * hedge_price_dec) / Decimal("100")),
            max_hedge_notional_usd,
            float(hedge_count_fp),
        )

    if hedge_count_fp < _CENTI_CONTRACT or hedge_count_fp < min_contracts_fp:
        return False, None, (
            f"below_min_executable:hedge={hedge_count_fp}:min={min_contracts_fp}"
        )
    
    logger.info(
        "[OFFSET-HEDGING] Hedge check: ticker=%s side=%s edge=%.4f fill_count=%.4f "
        "hedge_contracts=%.2f hedge_notional=%.4f bankroll=%.2f",
        ticker, side, edge_pct, float(fill_count_fp), float(hedge_count_fp),
        hedge_notional_usd, bankroll_usd
    )
    
    return True, float(hedge_count_fp), "hedge_approved"


def _is_master_hedge_entries_enabled() -> bool:
    """Return True only when the shared hedge-entry gate explicitly allows entries.

    Offset hedging is a risk-increasing opposite-side buy producer, so it is
    subject to the same master ``entries_enabled`` gate as CryptoHedgeEngine.
    Fail closed when the hedge config cannot be read.
    """
    try:
        from merid.hedging.config import get_hedge_config

        cfg = get_hedge_config()
        return bool(cfg.enabled and cfg.entries_enabled)
    except Exception as exc:
        logger.warning("[OFFSET-HEDGING] hedge-entry gate unreadable, fail closed: %s", exc)
        return False


async def place_hedge_order(
    ticker: str,
    hedge_side: str,
    hedge_contracts: float,
    fill_price_cents: int,
) -> bool:
    """Place a hedge order in the opposite side.
    
    Args:
        ticker: Market ticker
        hedge_side: Opposite side to hedge ("no" if original was "yes", vice versa)
        hedge_contracts: Number of contracts to hedge
        fill_price_cents: Reference price for limit order
        
    Returns:
        True if hedge order placed successfully, False otherwise
    """
    hedge_count_fp = _floor_contracts(hedge_contracts)
    if hedge_count_fp < _CENTI_CONTRACT:
        logger.warning(
            "[OFFSET-HEDGING] Hedge entry rejected below executable centi-contract: ticker=%s side=%s count=%s",
            ticker, hedge_side, hedge_contracts,
        )
        return False

    if not _is_master_hedge_entries_enabled():
        logger.warning(
            "[OFFSET-HEDGING] Hedge entry blocked by master entries gate: ticker=%s side=%s count=%s",
            ticker, hedge_side, hedge_count_fp,
        )
        return False

    try:
        from merid.event_venues.kalshi.order_router import OrderIntent, route_order_async
        from merid.prediction.trading_mode import TradingMode
        
        # Determine hedge action (always buy for hedge)
        hedge_action = "buy"
        
        # Price the opposite leg on its own side.  If a YES contract filled at
        # 10c, the economically corresponding NO leg is near 90c, not 10c.
        # Reusing the original numeric price either creates an impossible cheap
        # bid or crosses catastrophically depending on which side filled.  This
        # complement is only a fallback approximation because this dormant
        # producer does not currently receive book state.
        from merid.event_venues.kalshi.binary_price_space import yes_to_no_price as _y2n_place_hedge
        _hedge_px_exact = _y2n_place_hedge(fill_price_cents)
        hedge_price_cents = (
            int(_hedge_px_exact)
            if Decimal(str(_hedge_px_exact)) == Decimal(str(_hedge_px_exact)).to_integral_value()
            else float(_hedge_px_exact)
        )
        
        # Create hedge intent
        hedge_intent = OrderIntent(
            ticker=ticker,
            side=hedge_side,
            action=hedge_action,
            price_cents=hedge_price_cents,
            count=float(hedge_count_fp),
            count_fp=hedge_count_fp,
            mode=TradingMode.LIVE,
            edge_pct=0.0,  # Hedge orders have no edge requirement
            source="offset_hedging",
            decision_trace_id="hedge",
            sentiment_driven=False,
            # CRITICAL FIX (2026-08-01): Hedge orders reduce net exposure and should be treated as exit orders
            entry_or_exit="exit",
            exit_reason="OFFSET_HEDGE",
        )
        
        logger.info(
            "[OFFSET-HEDGING] Placing hedge order: ticker=%s side=%s count=%.2f price=%dc",
            ticker, hedge_side, float(hedge_count_fp), hedge_price_cents
        )
        
        # Route hedge order
        result = await route_order_async(hedge_intent)
        
        if result.has_execution or (result.request_completed and not result.is_terminal):
            logger.info(
                "[OFFSET-HEDGING] Hedge order placed successfully: ticker=%s side=%s count=%.2f status=%s",
                ticker, hedge_side, float(hedge_count_fp), result.status
            )
            return True
        else:
            logger.warning(
                "[OFFSET-HEDGING] Hedge order failed: ticker=%s side=%s count=%.2f status=%s reason=%s",
                ticker, hedge_side, float(hedge_count_fp), result.status, result.reason
            )
            return False
            
    except Exception as e:
        logger.error("[OFFSET-HEDGING] Failed to place hedge order: %s", e, exc_info=True)
        return False


async def handle_fill_for_hedging(
    ticker: str,
    side: str,
    edge_pct: float,
    fill_price_cents: int,
    fill_count: float,
    bankroll_usd: float,
) -> bool:
    """Handle a fill and potentially place a hedge order.
    
    This is called after a successful fill to determine if hedging is needed
    and place the hedge order if appropriate.
    
    Args:
        ticker: Market ticker
        side: Side of the filled order
        edge_pct: Edge percentage of the original trade
        fill_price_cents: Fill price in cents
        fill_count: Number of contracts filled
        bankroll_usd: Current bankroll in USD
        
    Returns:
        True if hedge was placed or not needed, False if hedge failed
    """
    # Determine if hedging is needed
    should_hedge, hedge_contracts, reason = await should_hedge_position(
        ticker, side, edge_pct, fill_price_cents, fill_count, bankroll_usd
    )
    
    if not should_hedge:
        logger.debug("[OFFSET-HEDGING] No hedge needed: ticker=%s reason=%s", ticker, reason)
        return True
    
    # Determine hedge side (opposite of fill side)
    hedge_side = "no" if side == "yes" else "yes"
    
    # Place hedge order
    hedge_success = await place_hedge_order(
        ticker, hedge_side, hedge_contracts, fill_price_cents
    )
    
    if hedge_success:
        logger.info(
            "[OFFSET-HEDGING] Hedge placed successfully: ticker=%s original_side=%s hedge_side=%s contracts=%.2f",
            ticker, side, hedge_side, hedge_contracts
        )
    else:
        logger.warning(
            "[OFFSET-HEDGING] Hedge placement failed: ticker=%s original_side=%s hedge_side=%s contracts=%.2f",
            ticker, side, hedge_side, hedge_contracts
        )
    
    return hedge_success
