"""Order Scaling Engine for Limit Order Execution.

Implements institutional-grade scaling strategies:
- TWAP (Time-Weighted Average Price)
- VWAP (Volume-Weighted Average Price)  
- Iceberg (hidden size display)
- Adaptive scaling based on edge and market conditions

This module answers: "How do we scale into high-edge contracts without signaling?"
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

from merid.data.ingress_replay import replay_random
from enum import Enum
from typing import List, Optional, Tuple
from decimal import Decimal, ROUND_FLOOR

from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.order_scaler")


def _contracts_to_cc(value) -> int:
    """Convert contracts to integer centi-contracts, flooring non-aligned dust.

    Parent execution quantities should already be aligned to Kalshi's 0.01ct
    grid.  If a legacy caller passes extra precision, scaling must drop the
    dust rather than invent exposure by rounding upward.
    """
    try:
        scaled = Decimal(str(value)) * Decimal("100")
    except Exception:
        return 0
    if scaled <= 0:
        return 0
    return int(scaled.to_integral_value(rounding=ROUND_FLOOR))


def _contracts_from_cc(quantity_cc: int) -> float:
    return int(quantity_cc) / 100.0


def _even_split_cc(total_cc: int, n_orders: int) -> List[int]:
    base, remainder = divmod(int(total_cc), int(n_orders))
    return [base + (1 if i < remainder else 0) for i in range(int(n_orders))]


def _weighted_split_cc(total_cc: int, weights: List[float]) -> List[int]:
    """Split integer centi-contracts by weights with exact conservation."""
    if not weights:
        return []
    try:
        weight_dec = [Decimal(str(w)) for w in weights]
    except Exception:
        return _even_split_cc(total_cc, len(weights))
    weight_total = sum(weight_dec)
    if weight_total <= 0:
        return _even_split_cc(total_cc, len(weights))

    raw = [(Decimal(int(total_cc)) * w) / weight_total for w in weight_dec]
    counts = [int(x.to_integral_value(rounding=ROUND_FLOOR)) for x in raw]
    remaining = int(total_cc) - sum(counts)
    fractional_order = sorted(
        range(len(weights)), key=lambda i: raw[i] - counts[i], reverse=True
    )
    idx = 0
    while remaining > 0 and fractional_order:
        counts[fractional_order[idx % len(fractional_order)]] += 1
        remaining -= 1
        idx += 1
    return counts


class ScalingStrategy(Enum):
    """Order scaling strategy types."""
    NONE = "none"  # Single order (current behavior)
    TWAP = "twap"  # Time-weighted average price
    VWAP = "vwap"  # Volume-weighted average price
    ICEBERG = "iceberg"  # Hidden size display
    ADAPTIVE = "adaptive"  # Edge-based adaptive scaling


@dataclass
class ScalingConfig:
    """Configuration for order scaling."""
    strategy: ScalingStrategy = ScalingStrategy.NONE
    min_child_orders: int = 1  # Minimum number of child orders
    max_child_orders: int = 5  # Maximum number of child orders
    time_window_seconds: float = 300.0  # Time window for execution (5 min default)
    participation_rate: float = 0.10  # Max 10% of market volume
    visible_pct: float = 0.10  # Iceberg: 10% visible
    time_jitter_pct: float = 0.10  # ±10% timing randomization
    size_jitter_pct: float = 0.10  # ±10% size randomization
    edge_threshold: float = 0.02  # 2% edge minimum for scaling
    size_threshold_contracts: int = 3  # Scale only if size >= 3 contracts


@dataclass
class ChildOrder:
    """A child order in a scaled execution plan."""
    ticker: str
    side: str
    action: str
    price_cents: int
    count: float
    delay_seconds: float  # Delay from parent order submission
    order_type: str = "limit"
    time_in_force: str = "gtc"
    visible_count: Optional[float] = None  # For iceberg orders


@dataclass
class ScalingPlan:
    """Complete scaling plan for a parent order."""
    parent_intent_id: str
    strategy: ScalingStrategy
    total_contracts: float
    child_orders: List[ChildOrder] = field(default_factory=list)
    expected_duration_seconds: float = 0.0
    rationale: str = ""


class OrderScaler:
    """
    Scales orders into child orders using institutional strategies.
    
    Strategies:
    1. TWAP: Equal-sized orders at regular time intervals
    2. VWAP: Size proportional to expected volume (U-shaped profile)
    3. Iceberg: Display small tip, hide bulk
    4. Adaptive: Scale based on edge and market conditions
    """
    
    def __init__(self, config: Optional[ScalingConfig] = None):
        self.config = config or ScalingConfig()
        logger.info("[ORDER-SCALER] Initialized with strategy=%s", self.config.strategy)
    
    def should_scale(
        self,
        contracts: float,
        edge_pct: float,
        market_depth: int,
    ) -> bool:
        """
        Determine if an order should be scaled.
        
        Args:
            contracts: Total contract count
            edge_pct: Edge percentage (0-1)
            market_depth: Market depth at target price
            
        Returns:
            True if scaling is recommended
        """
        # PRODUCTION SAFETY: Don't scale if contracts would exceed per-order limit
        # Kalshi max_single_order_contracts is typically 2 in production
        # Scaling is only useful if we can actually place larger orders
        if contracts <= self.config.size_threshold_contracts:
            logger.debug(
                "[ORDER-SCALER] Skip scaling: contracts=%.2f <= threshold=%d (too small to benefit)",
                float(contracts), self.config.size_threshold_contracts
            )
            return False
        
        # Don't scale low-edge orders
        if edge_pct < self.config.edge_threshold:
            logger.debug(
                "[ORDER-SCALER] Skip scaling: edge=%.4f < threshold=%.4f (insufficient edge)",
                edge_pct, self.config.edge_threshold
            )
            return False
        
        # Don't scale in thin markets (risk of slippage)
        if market_depth < 20:
            logger.debug(
                "[ORDER-SCALER] Skip scaling: depth=%d < 20 (thin market, slippage risk)",
                market_depth
            )
            return False
        
        # PRODUCTION SAFETY: Cap max child orders to prevent position explosion
        if self.config.max_child_orders > 10:
            logger.warning(
                "[ORDER-SCALER] PRODUCTION SAFETY: max_child_orders=%d > 10, capping to 10",
                self.config.max_child_orders
            )
            self.config.max_child_orders = 10
        
        return True
    
    def create_scaling_plan(
        self,
        ticker: str,
        side: str,
        action: str,
        price_cents: int,
        total_contracts: float,
        edge_pct: float,
        market_depth: int,
        parent_intent_id: str,
    ) -> Optional[ScalingPlan]:
        """
        Create a scaling plan for the order.
        
        Args:
            ticker: Market ticker
            side: "yes" or "no"
            action: "buy" or "sell"
            price_cents: Limit price in cents
            total_contracts: Total contract count
            edge_pct: Edge percentage
            market_depth: Market depth
            parent_intent_id: Parent order intent ID
            
        Returns:
            ScalingPlan or None if scaling not recommended
        """
        if not self.should_scale(total_contracts, edge_pct, market_depth):
            return None
        
        strategy = self.config.strategy
        
        if strategy == ScalingStrategy.TWAP:
            plan = self._create_twap_plan(
                ticker, side, action, price_cents, total_contracts, parent_intent_id
            )
        elif strategy == ScalingStrategy.ICEBERG:
            plan = self._create_iceberg_plan(
                ticker, side, action, price_cents, total_contracts, parent_intent_id
            )
        elif strategy == ScalingStrategy.ADAPTIVE:
            plan = self._create_adaptive_plan(
                ticker, side, action, price_cents, total_contracts, edge_pct, parent_intent_id
            )
        else:
            # Default to TWAP
            plan = self._create_twap_plan(
                ticker, side, action, price_cents, total_contracts, parent_intent_id
            )
        
        logger.info(
            "[ORDER-SCALER] Created %s plan: %.2f contracts -> %d child orders over %.1fs",
            strategy.value, total_contracts, len(plan.child_orders), plan.expected_duration_seconds
        )
        
        return plan
    
    def _create_twap_plan(
        self,
        ticker: str,
        side: str,
        action: str,
        price_cents: int,
        total_contracts: float,
        parent_intent_id: str,
    ) -> ScalingPlan:
        """Create TWAP scaling plan (equal-sized, time-distributed)."""
        total_cc = _contracts_to_cc(total_contracts)
        executable_total = _contracts_from_cc(total_cc)

        # Determine number of child orders.  The historical heuristic scales
        # the order count with whole-contract size; keep that shape while all
        # actual quantity splitting happens in integer centi-contracts.
        n_orders = min(
            self.config.max_child_orders,
            max(self.config.min_child_orders, int(executable_total))
        )
        n_orders = max(1, min(int(n_orders), total_cc))
        count_ccs = _even_split_cc(total_cc, n_orders)
        
        # Time interval between orders
        interval = self.config.time_window_seconds / n_orders
        
        child_orders = []
        for i, count_cc in enumerate(count_ccs):
            # Add timing jitter (±10%)
            jitter = interval * self.config.time_jitter_pct * (replay_random() * 2 - 1)
            delay = (i * interval) + jitter
            
            child_orders.append(ChildOrder(
                ticker=ticker,
                side=side,
                action=action,
                price_cents=price_cents,
                count=_contracts_from_cc(count_cc),
                delay_seconds=max(0, delay),
            ))
        
        return ScalingPlan(
            parent_intent_id=parent_intent_id,
            strategy=ScalingStrategy.TWAP,
            total_contracts=executable_total,
            child_orders=child_orders,
            expected_duration_seconds=self.config.time_window_seconds,
            rationale=f"TWAP: {n_orders} equal orders over {self.config.time_window_seconds}s"
        )
    
    def _create_iceberg_plan(
        self,
        ticker: str,
        side: str,
        action: str,
        price_cents: int,
        total_contracts: float,
        parent_intent_id: str,
    ) -> ScalingPlan:
        """Create iceberg scaling plan (hidden size, small visible tip)."""
        total_cc = _contracts_to_cc(total_contracts)
        executable_total = _contracts_from_cc(total_cc)

        # Visible portion on the executable centi-contract grid.  Child counts
        # repeat that visible tip until the residual, so the plan always
        # conserves the parent quantity exactly (including fractional totals).
        try:
            visible_cc = int(
                (Decimal(total_cc) * Decimal(str(self.config.visible_pct))).to_integral_value(
                    rounding=ROUND_FLOOR
                )
            )
        except Exception:
            visible_cc = 0
        visible_cc = max(1, min(total_cc, visible_cc or 1))

        count_ccs = []
        remaining_cc = total_cc
        while remaining_cc > 0:
            count_cc = min(visible_cc, remaining_cc)
            count_ccs.append(count_cc)
            remaining_cc -= count_cc

        visible_count = _contracts_from_cc(visible_cc)
        hidden_count = max(0.0, executable_total - visible_count)
        n_refreshes = max(1, len(count_ccs) - 1)
        
        child_orders = []
        for i, count_cc in enumerate(count_ccs):
            # Randomize timing between refreshes
            if i == 0:
                delay = 0.0
            else:
                interval = self.config.time_window_seconds / n_refreshes
                jitter = interval * self.config.time_jitter_pct * (replay_random() * 2 - 1)
                delay = (i * interval) + jitter
            
            child_orders.append(ChildOrder(
                ticker=ticker,
                side=side,
                action=action,
                price_cents=price_cents,
                count=_contracts_from_cc(count_cc),
                delay_seconds=max(0, delay),
                visible_count=visible_count,  # Iceberg: visible tip
            ))
        
        return ScalingPlan(
            parent_intent_id=parent_intent_id,
            strategy=ScalingStrategy.ICEBERG,
            total_contracts=executable_total,
            child_orders=child_orders,
            expected_duration_seconds=self.config.time_window_seconds,
            rationale=f"Iceberg: {visible_count:.2f} visible, {hidden_count:.2f} hidden over {n_refreshes} refreshes"
        )
    
    def _create_adaptive_plan(
        self,
        ticker: str,
        side: str,
        action: str,
        price_cents: int,
        total_contracts: float,
        edge_pct: float,
        parent_intent_id: str,
    ) -> ScalingPlan:
        """Create adaptive scaling plan based on edge."""
        # Higher edge = more aggressive (fewer, larger orders)
        # Lower edge = more conservative (more, smaller orders)
        
        if edge_pct >= 0.05:  # 5%+ edge: very aggressive
            n_orders = 2
        elif edge_pct >= 0.03:  # 3-5% edge: aggressive
            n_orders = 3
        elif edge_pct >= 0.02:  # 2-3% edge: moderate
            n_orders = 4
        else:  # 1-2% edge: conservative
            n_orders = 5
        
        total_cc = _contracts_to_cc(total_contracts)
        executable_total = _contracts_from_cc(total_cc)
        n_orders = min(n_orders, self.config.max_child_orders)
        n_orders = max(n_orders, self.config.min_child_orders)
        n_orders = max(1, min(int(n_orders), total_cc))
        
        # Front-load orders for high edge (capture quickly)
        if edge_pct >= 0.03 and n_orders > 1:
            # 60% in first order, 40% spread over rest
            weights = [0.60] + [(0.40 / (n_orders - 1)) for _ in range(n_orders - 1)]
        else:
            weights = [1.0 / n_orders for _ in range(n_orders)]
        count_ccs = _weighted_split_cc(total_cc, weights)
        
        child_orders = []
        interval = self.config.time_window_seconds / n_orders
        
        for i, count_cc in enumerate(count_ccs):
            # Add timing jitter
            jitter = interval * self.config.time_jitter_pct * (replay_random() * 2 - 1)
            delay = (i * interval) + jitter
            
            child_orders.append(ChildOrder(
                ticker=ticker,
                side=side,
                action=action,
                price_cents=price_cents,
                count=_contracts_from_cc(count_cc),
                delay_seconds=max(0, delay),
            ))
        
        return ScalingPlan(
            parent_intent_id=parent_intent_id,
            strategy=ScalingStrategy.ADAPTIVE,
            total_contracts=executable_total,
            child_orders=child_orders,
            expected_duration_seconds=self.config.time_window_seconds,
            rationale=f"Adaptive: {n_orders} orders based on edge={edge_pct:.2%}"
        )


# Module-level singleton
_scaler: Optional[OrderScaler] = None


def get_order_scaler(config: Optional[ScalingConfig] = None) -> OrderScaler:
    """Get the order scaler singleton."""
    global _scaler
    if _scaler is None:
        _scaler = OrderScaler(config)
    return _scaler
