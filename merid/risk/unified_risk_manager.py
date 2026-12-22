"""UnifiedRiskManager — Single Source of Truth for all risk management.

This module consolidates all risk management logic into a single, simple
configuration-driven system. It replaces the over-engineered multi-layer
approach with:

1. Single configuration file (config/risk_limits.yaml)
2. Single entry point for all order checks (check_order())
3. Single calibration method (calibrate_from_balance())
4. Bankroll-based dynamic limits

All risk parameters are percentages of live bankroll, making it trivial
to adjust caps by editing one YAML file.

Usage::

    from merid.risk.unified_risk_manager import get_unified_risk_manager
    
    risk_mgr = get_unified_risk_manager()
    
    # Check order before submission
    allowed, reason = risk_mgr.check_order(
        ticker="KXBTC15M-...",
        contracts=10,
        price_cents=55,
        category="crypto",
        underlying="BTC"
    )
    
    if not allowed:
        logger.error(f"[RISK] Order rejected: {reason}")
        return
    
    # Calibrate limits when bankroll changes
    risk_mgr.calibrate_from_balance(balance_cents=50000)  # $500 bankroll
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

import yaml

from utils.logger import get_logger

logger = get_logger("merid.risk.unified_risk_manager")


def _loss_brakes_enabled() -> bool:
    """2026-10-22 operator directive: MERID_LOSS_BRAKES_ENABLED=0 disables
    every loss-triggered entry block while the 15m stack is tuned for
    per-window execution.  Loss metrics (daily/weekly PnL, drawdown) are
    still tracked and logged; they simply never reject or zero-size an
    entry.  Read live on every call so the flip needs no restart.
    Integrity brakes (emergency halt, bankroll caps, exposure caps,
    rate limits, reconciliation/circuit-breaker halts) are unaffected."""
    return os.environ.get("MERID_LOSS_BRAKES_ENABLED", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


@dataclass
class RiskLimits:
    """Risk limits loaded from config/risk_limits.yaml.
    
    CRITICAL FIX: Defaults aligned with kalshi_crypto_15m_v2 profile YAML
    to ensure single source of truth across all risk components.
    """
    
    # Fixed exposure cap (SINGLE SOURCE OF TRUTH: global slot allocator $2 model)
    # Mirrors MERID_FIXED_EXPOSURE_CAP_USD used by global_slot_allocator and risk envelope.
    fixed_exposure_cap_usd: float = 2.50
    
    # Bankroll-based limits (DISABLED 2026-07-16: pct==0.0 defers to fixed $2.50 exposure cap)
    # Percentage-based allocation contradicts the $1 global slot allocator model.
    max_cycle_risk_pct: float = 0.0  # DISABLED - fixed $2.50 cap via global slot allocator
    max_total_risk_pct: float = 0.0  # DISABLED - fixed $2.50 cap via global slot allocator
    daily_loss_pct: float = 0.20  # 20% (loss guardrail, aligned with drawdown halt - NOT allocation)
    weekly_loss_pct: float = 0.35  # 35% weekly loss guardrail for Half-Kelly/daily-weekly cap sizing
    cluster_stop_pct: float = 0.025
    
    # Category caps (DISABLED 2026-07-16: pct==0.0 defers to fixed $2.50 exposure cap)
    category_crypto_max_notional_pct: float = 0.0  # DISABLED - fixed $2.50 cap via global slot allocator
    category_crypto_min_cap_usd: float = 100.0
    
    # Correlated stack caps
    # 2026-07-08: Fixed $1 total exposure cap - never exceed $1 at any given time
    # This means only 1 active slot total, regardless of correlation
    correlated_stack_max_notional_pct: float = 0.0  # DISABLED - using fixed USD cap instead
    correlated_stack_max_usd: float = 2.5  # Max $2.50 total exposure (hard cap)
    correlated_stack_min_cap_usd: float = 1.0
    
    # Per-asset caps
    per_asset_enabled: bool = False
    per_asset_min_cap_usd: float = 5.0
    
    # Per-trade limits (DISABLED 2026-07-16: pct==0.0 defers to fixed $2.50 exposure cap)
    per_trade_max_notional_pct: float = 0.0  # DISABLED - fixed $2.50 cap via global slot allocator
    per_trade_max_contracts: int = 6  # Matches slot model MAX_CONTRACTS_PER_ORDER=6
    
    # Drawdown limits (aligned with profile YAML)
    drawdown_halt_pct: float = 0.20  # 20% (was 0.10 - aligned with profile)
    drawdown_unwind_pct: float = 0.25  # 25% (was 0.15 - aligned with profile)
    
    # Rate limiting
    rate_limit_max_trades_per_hour: int = 120  # Aligned with 5 assets x 4 windows/hr
    rate_limit_min_time_between_trades: float = 3.0  # Aligned with profile per_asset_cooldown_sec=3s
    
    # Emergency controls
    emergency_halt: bool = False
    emergency_halt_reason: str = ""


@dataclass
class RiskDecision:
    """Decision from unified risk manager."""
    allowed: bool
    reason: str
    current_exposure_usd: float = 0.0
    proposed_exposure_usd: float = 0.0
    limit_usd: float = 0.0
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class UnifiedRiskManager:
    """Unified risk manager — single source of truth for all risk checks.
    
    This is a process-wide singleton that:
    1. Loads risk limits from config/risk_limits.yaml
    2. Enforces all risk checks in one place
    3. Calibrates limits dynamically from bankroll
    4. Tracks exposure across all orders
    
    SAFETY INVARIANTS:
    1. All orders MUST call check_order() before submission
    2. All limits are percentages of live bankroll
    3. Emergency halt immediately blocks all orders
    4. Fail-closed: any error = order blocked
    """
    
    _instance: Optional["UnifiedRiskManager"] = None
    _lock: threading.Lock = threading.Lock()
    
    def __new__(cls) -> "UnifiedRiskManager":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
        
        with self._lock:
            if self._initialized:
                return
            
            self._limits = self._load_config()
            self._bankroll_cents: int = 0
            self._bankroll_usd: float = 0.0
            
            # Exposure tracking
            self._category_exposure: Dict[str, float] = {}  # category -> USD
            self._correlated_exposure: Dict[str, float] = {}  # underlying -> USD
            self._total_exposure_usd: float = 0.0
            self._cycle_exposure_usd: float = 0.0
            # Per-ticker acquisition-cost basis used to release exactly the
            # exposure that was added at entry.  Exit prices are proceeds, not
            # basis; using them directly can over-release aggregate exposure
            # after a profitable close and silently widen the portfolio cap.
            self._ticker_cost_basis: Dict[str, Dict[str, float]] = {}
            
            # Daily/weekly loss tracking for Half-Kelly / daily-weekly cap sizing
            self._daily_loss_usd: float = 0.0
            self._daily_pnl_usd: float = 0.0
            self._daily_start_usd: float = 0.0
            self._last_reset_date: Optional[datetime] = None
            self._weekly_loss_usd: float = 0.0
            self._weekly_pnl_usd: float = 0.0
            self._weekly_start_usd: float = 0.0
            self._last_reset_week: Optional[int] = None
            # Process-local realized-PnL event idempotency.  The kill-switch
            # ledger is durable; this throttle is process-local by design, but
            # it still must not double-count a fill if a non-canonical ingestion
            # path replays it while the process is alive.
            self._pnl_event_keys: OrderedDict[str, None] = OrderedDict()
            
            # Rate limiting
            self._trades_this_hour: int = 0
            self._last_trade_time: float = 0.0
            self._last_hour_reset: float = time.time()
            
            # Telemetry
            self._approvals: int = 0
            self._rejections: int = 0
            
            self._initialized = True
            logger.info("[UNIFIED_RISK] Initialized with limits from config/risk_limits.yaml")
    
    def _load_config(self) -> RiskLimits:
        """Load risk limits from config/risk_limits.yaml."""
        config_path = Path(__file__).parent.parent.parent / "config" / "risk_limits.yaml"
        
        if not config_path.exists():
            logger.warning(f"[UNIFIED_RISK] Config file not found: {config_path}, using defaults")
            return RiskLimits()
        
        try:
            with open(config_path, 'r') as f:
                config = yaml.safe_load(f)
            
            limits = RiskLimits()
            
            # Fixed exposure cap.  Use the allocator's fail-closed resolver so
            # a stale/unsafe env value can lower but never raise the $2.50
            # production ceiling before live-config resolution completes.
            import os
            try:
                from merid.risk.global_slot_allocator import get_fixed_exposure_cap_usd

                limits.fixed_exposure_cap_usd = min(
                    float(get_fixed_exposure_cap_usd()),
                    float(config.get('fixed_exposure_cap_usd', 2.50)),
                )
            except Exception:
                try:
                    env_cap = float(os.getenv('MERID_FIXED_EXPOSURE_CAP_USD', '2.50'))
                except (TypeError, ValueError):
                    env_cap = 2.50
                limits.fixed_exposure_cap_usd = min(
                    env_cap,
                    float(config.get('fixed_exposure_cap_usd', 2.50)),
                    2.50,
                )
            
            # Bankroll limits (DISABLED defaults: 0.0 defers to fixed $2.50 exposure cap)
            if 'bankroll' in config:
                limits.max_cycle_risk_pct = config['bankroll'].get('max_cycle_risk_pct', 0.0)  # DISABLED - fixed $2.50 model
                limits.max_total_risk_pct = config['bankroll'].get('max_total_risk_pct', 0.0)  # DISABLED - fixed $2.50 model
                limits.daily_loss_pct = config['bankroll'].get('daily_loss_pct', 0.20)  # Loss guardrail (not allocation)
                limits.weekly_loss_pct = config['bankroll'].get('weekly_loss_pct', 0.35)
                limits.cluster_stop_pct = config['bankroll'].get('cluster_stop_pct', 0.025)
            
            # Category caps (DISABLED defaults: 0.0 defers to fixed $2.50 exposure cap)
            if 'categories' in config and 'crypto' in config['categories']:
                limits.category_crypto_max_notional_pct = config['categories']['crypto'].get('max_notional_pct', 0.0)
                limits.category_crypto_min_cap_usd = config['categories']['crypto'].get('min_cap_usd', 100.0)
            
            # Correlated stack caps
            if 'correlated_stack' in config:
                limits.correlated_stack_max_notional_pct = config['correlated_stack'].get('max_notional_pct', 0.25)
                limits.correlated_stack_max_usd = config['correlated_stack'].get('max_usd', 2.5)
                limits.correlated_stack_min_cap_usd = config['correlated_stack'].get('min_cap_usd', 10.0)
            
            # Per-asset caps
            if 'per_asset' in config:
                limits.per_asset_enabled = config['per_asset'].get('enabled', False)
                limits.per_asset_min_cap_usd = config['per_asset'].get('min_cap_usd', 5.0)
            
            # Per-trade limits (DISABLED default: 0.0 defers to fixed $2.50 exposure cap)
            if 'per_trade' in config:
                limits.per_trade_max_notional_pct = config['per_trade'].get('max_notional_pct', 0.0)  # DISABLED - fixed $2.50 model
                limits.per_trade_max_contracts = config['per_trade'].get('max_contracts', 6)  # Slot model: 6 contracts per order
            
            # Drawdown limits
            if 'drawdown' in config:
                limits.drawdown_halt_pct = config['drawdown'].get('halt_pct', 0.20)  # CRITICAL FIX: 20% - aligned with profile (was 0.10)
                limits.drawdown_unwind_pct = config['drawdown'].get('unwind_pct', 0.25)  # CRITICAL FIX: 25% - aligned with profile (was 0.15)
            
            # Rate limiting
            if 'rate_limit' in config:
                limits.rate_limit_max_trades_per_hour = config['rate_limit'].get('max_trades_per_hour', 120)
                limits.rate_limit_min_time_between_trades = config['rate_limit'].get('min_time_between_trades', 3.0)
            
            # Emergency controls
            if 'emergency' in config:
                limits.emergency_halt = config['emergency'].get('halt', False)
                limits.emergency_halt_reason = config['emergency'].get('halt_reason', "")
            
            logger.info(f"[UNIFIED_RISK] Loaded config from {config_path}")
            return limits
            
        except Exception as e:
            logger.error(f"[UNIFIED_RISK] Failed to load config: {e}, using defaults")
            return RiskLimits()
    
    def calibrate_from_balance(self, balance_cents: int) -> None:
        """Update risk limits based on live bankroll.
        
        This should be called whenever the Kalshi balance changes significantly
        (e.g., after fills, withdrawals, or deposits).
        
        Args:
            balance_cents: Current balance in cents (e.g., 5000 = $50.00)
        """
        if balance_cents <= 0:
            logger.warning(f"[UNIFIED_RISK] Invalid balance: {balance_cents}, skipping calibration")
            return
        
        with self._lock:
            self._bankroll_cents = balance_cents
            self._bankroll_usd = balance_cents / 100.0
            
            # Reset daily tracking if it's a new day or this is the first
            # calibration of the process (daily_start_usd == 0).  The latter
            # prevents a pre-calibration record_pnl() (e.g. stale settlement
            # replay at startup) from poisoning the session's loss throttle.
            now = datetime.now(timezone.utc)
            if (
                self._last_reset_date is None
                or now.date() != self._last_reset_date.date()
                or self._daily_start_usd == 0.0
            ):
                self._daily_loss_usd = 0.0
                self._daily_pnl_usd = 0.0
                self._daily_start_usd = self._bankroll_usd
                self._last_reset_date = now
                logger.info(f"[UNIFIED_RISK] Daily tracking reset for {now.date()}")

            # Reset weekly tracking if it's a new ISO week or first calibration.
            current_week = now.isocalendar().week
            if (
                self._last_reset_week is None
                or current_week != self._last_reset_week
                or self._weekly_start_usd == 0.0
            ):
                self._weekly_loss_usd = 0.0
                self._weekly_pnl_usd = 0.0
                self._weekly_start_usd = self._bankroll_usd
                self._last_reset_week = current_week
                logger.info(f"[UNIFIED_RISK] Weekly tracking reset for ISO week {current_week}")
            
            # Log calibrated limits
            logger.info(
                f"[UNIFIED_RISK] Calibrated from balance: ${self._bankroll_usd:.2f} | "
                f"Cycle cap: ${self._get_cycle_cap_usd():.2f} (fixed $2.50 model) | "
                f"Total cap: ${self._get_total_cap_usd():.2f} (fixed $2.50 model) | "
                f"Correlated cap: ${self._get_correlated_cap_usd():.2f} (fixed $2.50 model)"
            )

    def record_pnl(
        self,
        pnl_usd: float,
        pnl_ts: Optional[Union[float, datetime]] = None,
        event_key: Optional[str] = None,
    ) -> None:
        """Record realized PnL and update daily/weekly loss trackers.

        Args:
            pnl_usd: Realized PnL in USD.
            pnl_ts: Optional event timestamp.  If provided, PnL realized before
                the current daily/weekly reset (e.g. stale settlement replay at
                startup) is ignored so it does not poison the session's loss
                throttle.  Defaults to the current time for live fills.
            event_key: Optional process-local idempotency key for the fill or
                settlement event.  Repeat deliveries are ignored.
        """
        with self._lock:
            if event_key:
                key = str(event_key)
                if key in self._pnl_event_keys:
                    logger.debug("[UNIFIED-RISK] Ignoring duplicate PnL event key=%s", key)
                    return
                self._pnl_event_keys[key] = None
                while len(self._pnl_event_keys) > 4096:
                    self._pnl_event_keys.popitem(last=False)
            # Make sure day/week tracking is current before booking PnL
            now = datetime.now(timezone.utc)
            if (
                self._last_reset_date is None
                or now.date() != self._last_reset_date.date()
                or self._daily_start_usd == 0.0
            ):
                self._daily_loss_usd = 0.0
                self._daily_pnl_usd = 0.0
                self._daily_start_usd = self._bankroll_usd
                self._last_reset_date = now
            current_week = now.isocalendar().week
            if (
                self._last_reset_week is None
                or current_week != self._last_reset_week
                or self._weekly_start_usd == 0.0
            ):
                self._weekly_loss_usd = 0.0
                self._weekly_pnl_usd = 0.0
                self._weekly_start_usd = self._bankroll_usd
                self._last_reset_week = current_week

            # Ignore PnL for events that pre-date the current session reset.
            # This prevents startup settlement replay of old markets from being
            # treated as today's realized loss.
            if pnl_ts is not None:
                if isinstance(pnl_ts, (int, float)):
                    pnl_dt = datetime.fromtimestamp(float(pnl_ts), tz=timezone.utc)
                else:
                    pnl_dt = pnl_ts
                if pnl_dt < self._last_reset_date:
                    logger.info(
                        "[UNIFIED-RISK] Ignoring stale PnL %.2f (event at %s, before reset at %s)",
                        pnl_usd, pnl_dt, self._last_reset_date
                    )
                    return

            self._daily_pnl_usd += pnl_usd
            self._weekly_pnl_usd += pnl_usd
            self._daily_loss_usd = max(0.0, -self._daily_pnl_usd)
            self._weekly_loss_usd = max(0.0, -self._weekly_pnl_usd)

    def get_loss_adjusted_size_scale(self) -> float:
        """Return a sizing multiplier for daily/weekly cap sizing.

        Half-Kelly is enforced in unified_sizing; this is the loss-throttle
        companion.  Returns 1.0 when no cap is hit, 0.0 when the cap is
        exceeded (reject new trades), and a configurable fraction for the
        warning zone.

        The effective caps are anchored to the per-trade max risk so the throttle
        bites in the 3x-per-trade / 2x-daily ballpark instead of being dominated
        by a loose percentage of a large bankroll.
        """
        # 2026-10-22: loss brakes off during execution-coverage tuning —
        # never throttle size on realized loss (still tracked in _daily/_weekly).
        if not _loss_brakes_enabled():
            return 1.0
        with self._lock:
            if self._bankroll_usd <= 0:
                return 1.0

            # Per-trade max risk is the equal-loss entry budget (worst-case
            # upfront cost for one filled order), not the aggregate portfolio
            # exposure cap.  Daily = 3x, weekly = 2x daily.
            try:
                from merid.prediction.unified_sizing import per_trade_loss_budget_cents

                per_trade_max_risk = max(float(per_trade_loss_budget_cents()) / 100.0, 0.01)
            except Exception:
                per_trade_max_risk = 0.50
            daily_cap = min(
                self._bankroll_usd * self._limits.daily_loss_pct,
                3.0 * per_trade_max_risk,
            )
            weekly_cap = min(
                self._bankroll_usd * self._limits.weekly_loss_pct,
                2.0 * daily_cap,
            )

            if self._daily_loss_usd >= daily_cap or self._weekly_loss_usd >= weekly_cap:
                return 0.0

            # Warning zone: between 50% and 100% of the cap, linearly throttle
            daily_frac = self._daily_loss_usd / daily_cap if daily_cap > 0 else 0.0
            weekly_frac = self._weekly_loss_usd / weekly_cap if weekly_cap > 0 else 0.0
            max_frac = max(daily_frac, weekly_frac)
            if max_frac >= 0.5:
                return max(0.0, 1.0 - (max_frac - 0.5) * 2.0)
            return 1.0

    def _get_fixed_exposure_cap_usd(self) -> float:
        """Return the tighter configured/runtime fixed exposure cap."""
        configured = float(self._limits.fixed_exposure_cap_usd)
        try:
            from merid.risk.global_slot_allocator import get_fixed_exposure_cap_usd
            return min(configured, float(get_fixed_exposure_cap_usd()))
        except Exception:
            return configured

    def _get_cycle_cap_usd(self) -> float:
        """Get cycle cap in USD.

        2026-07-16: Percentage-based cycle cap DISABLED (pct==0.0).
        The $1 global slot allocator is the single source of truth for exposure.
        CRITICAL FIX (2026-08-16): Never let any cap exceed live bankroll; an
        underfunded account cannot allocate more notional than it has.
        """
        if self._limits.max_cycle_risk_pct == 0.0:
            return min(self._get_fixed_exposure_cap_usd(), self._bankroll_usd)
        # Legacy fallback for non-15m profiles that still configure a pct
        return min(
            self._bankroll_usd,
            max(
                self._bankroll_usd * self._limits.max_cycle_risk_pct,
                0.10  # Minimum $0.10 for very small bankrolls
            )
        )
    
    def _get_total_cap_usd(self) -> float:
        """Get total cap in USD.

        2026-07-16: Percentage-based total cap DISABLED (pct==0.0).
        The $1 global slot allocator is the single source of truth for exposure.
        CRITICAL FIX (2026-08-16): Total exposure can never exceed live bankroll.
        """
        if self._limits.max_total_risk_pct == 0.0:
            return min(self._get_fixed_exposure_cap_usd(), self._bankroll_usd)
        # Legacy fallback for non-15m profiles that still configure a pct
        return min(
            self._bankroll_usd,
            max(
                self._bankroll_usd * self._limits.max_total_risk_pct,
                1.0  # Minimum $1
            )
        )
    
    def _get_correlated_cap_usd(self) -> float:
        """Get correlated stack cap in USD.

        2026-07-08: Updated to use fixed $2.50 total exposure cap.
        Never exceed $1 at any given time - only 1 active slot total.
        CRITICAL FIX (2026-08-16): Correlated stack cannot exceed live bankroll.
        """
        # Use the fixed exposure cap for correlated stack (hard cap).  Clamp the
        # YAML value with the live resolver so a stale config cannot widen risk.
        if self._limits.correlated_stack_max_notional_pct == 0.0:
            return min(
                float(self._limits.correlated_stack_max_usd),
                self._get_fixed_exposure_cap_usd(),
                self._bankroll_usd,
            )
        # Fallback to percentage-based calculation if not disabled
        return min(
            self._bankroll_usd,
            max(
                self._bankroll_usd * self._limits.correlated_stack_max_notional_pct,
                self._limits.correlated_stack_min_cap_usd
            )
        )
    
    def _get_category_cap_usd(self, category: str) -> float:
        """Get category cap in USD.

        2026-07-16: Percentage-based category cap DISABLED (pct==0.0).
        Defers to the fixed $2.50 exposure cap (global slot allocator model).
        CRITICAL FIX (2026-08-16): Category cap cannot exceed live bankroll.
        """
        if category == "crypto":
            if self._limits.category_crypto_max_notional_pct == 0.0:
                return min(self._get_fixed_exposure_cap_usd(), self._bankroll_usd)
            # Legacy fallback for non-15m profiles that still configure a pct
            return min(
                self._bankroll_usd,
                max(
                    self._bankroll_usd * self._limits.category_crypto_max_notional_pct,
                    self._limits.category_crypto_min_cap_usd
                )
            )
        return self._get_total_cap_usd()  # Default to total cap
    
    def _position_cache_exposure_snapshot(self) -> Optional[Dict[str, object]]:
        """Read exact live-position acquisition cost from the canonical cache.

        ``UnifiedRiskManager`` exposure is otherwise process-local: a restart
        used to begin at $0 even when the account still held open positions.
        The position cache is rebuilt from fills and venue REST state, so use
        it as an independent floor for exposure checks.  The internal ledger
        still counts fills immediately; checks use ``max(internal, cache)`` so
        a briefly lagging cache can never erase newer in-process exposure.
        """
        try:
            from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker
            from merid.event_venues.kalshi.position_cache import get_position_cache

            positions = get_position_cache().get_all_positions(validate_freshness=False)
        except Exception as exc:
            logger.debug("[UNIFIED_RISK] position-cache exposure snapshot unavailable: %s", exc)
            return None

        try:
            expiry_buffer_s = float(os.environ.get("MERID_SLOT_EXPIRY_BUFFER_SECONDS", "15"))
        except (TypeError, ValueError):
            expiry_buffer_s = 15.0
        now_ts = time.time()
        total = 0.0
        correlated: Dict[str, float] = {}
        counted = 0
        for ticker, pos in (positions or {}).items():
            try:
                qty_cc = int(getattr(pos, "quantity_cc", 0) or 0)
                if qty_cc <= 0:
                    qty_cc = int(abs(float(getattr(pos, "contracts", 0) or 0)) * 100)
                if qty_cc <= 0:
                    continue
                expiry = parse_expiry_from_ticker(ticker)
                # parse failure returns 0.0, not None.  Expired rows are
                # excluded, but unparseable rows must remain counted
                # fail-closed rather than silently erasing restart risk.
                if expiry and float(expiry) > 0 and now_ts > float(expiry) + expiry_buffer_s:
                    continue
                try:
                    cost = float(getattr(pos, "notional_usd", Decimal("0")) or 0)
                except Exception:
                    cost = 0.0
                if cost <= 0:
                    avg_price = getattr(pos, "avg_price_cents", None)
                    if avg_price is not None and float(avg_price) > 0:
                        cost = (qty_cc / 100.0) * float(avg_price) / 100.0
                if cost <= 0:
                    # A live position with unreconstructable cost is not zero
                    # risk.  Reserve the executable worst case until exact
                    # entry-cost evidence returns; restart must fail closed.
                    cost = (qty_cc / 100.0) * 0.99
                total += cost
                counted += 1
                m = re.match(r"^KX([A-Z0-9]+?)15M-", str(ticker or "").upper())
                if m:
                    asset = m.group(1)
                    correlated[asset] = correlated.get(asset, 0.0) + cost
            except Exception as row_exc:
                # One malformed live-cache row is enough to make the restart
                # floor untrustworthy.  Treating that row as zero would fail
                # the independent aggregate cap open; make the whole snapshot
                # unavailable so crypto-15m entries reject fail-closed.
                logger.warning(
                    "[UNIFIED_RISK] malformed position-cache row in exposure snapshot: ticker=%s error=%s",
                    ticker,
                    row_exc,
                )
                return None
        return {"total_usd": total, "correlated_usd": correlated, "positions": counted}

    def check_order(
        self,
        ticker: str,
        contracts: Union[int, float, Decimal],
        price_cents: Union[int, float],
        category: str = "crypto",
        underlying: str = "",
        liquidity_role: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Check if order is allowed under current risk limits.
        
        This is the single entry point for all order risk checks. It enforces:
        1. Emergency halt
        2. Per-trade limits (contracts, notional)
        3. Category exposure caps
        4. Correlated stack caps
        5. Total exposure caps
        6. Daily loss limits
        7. Rate limiting
        
        Args:
            ticker: Market ticker (e.g., "KXBTC15M-...")
            contracts: Number of contracts
            price_cents: Price per contract in cents
            category: Category (e.g., "crypto")
            underlying: Underlying asset (e.g., "BTC")
        
        Returns:
            Tuple of (allowed: bool, reason: str)
        """
        # Preserve fractional contract counts (Kalshi V2 supports 0.01-contract
        # granularity).  Truncating to int here turned 0.15-contract orders into
        # zero and caused local rejection before the order could be submitted.
        contracts = float(contracts) if contracts is not None else 0.0
        price_cents = float(price_cents) if price_cents is not None else 0.0
        # Read cache truth before taking the risk-manager lock.  Position-cache
        # fill accounting can call back into this manager; never nest the locks
        # in the opposite order.
        cache_snapshot = self._position_cache_exposure_snapshot()

        with self._lock:
            # Emergency halt check
            if self._limits.emergency_halt:
                reason = f"EMERGENCY_HALT: {self._limits.emergency_halt_reason}"
                self._rejections += 1
                logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                return False, reason
            
            # Validate bankroll is set
            if self._bankroll_cents <= 0:
                reason = "NO_BANKROLL: Bankroll not calibrated, call calibrate_from_balance() first"
                self._rejections += 1
                logger.error(f"[UNIFIED_RISK] Order rejected: {reason}")
                return False, reason
            
            # Calculate order notional
            notional_usd = (contracts * price_cents) / 100.0
            
            # Per-trade contract limit.  The YAML/default value is the profile
            # ceiling, but MERID_MAX_CONTRACTS_PER_ORDER/resolved live config is
            # a process-wide safety cap that may be lower.  Enforce the tighter
            # value here as well as in sizing/router clamps so this independent
            # risk layer cannot become a downstream bypass.
            per_trade_max_contracts = self._limits.per_trade_max_contracts
            try:
                from merid.risk.global_slot_allocator import get_max_contracts_per_order
                per_trade_max_contracts = min(
                    int(per_trade_max_contracts), int(get_max_contracts_per_order())
                )
            except Exception:
                pass
            if contracts > per_trade_max_contracts:
                reason = f"MAX_CONTRACTS: {contracts} > {per_trade_max_contracts}"
                self._rejections += 1
                logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                return False, reason

            # Independent router-chokepoint enforcement of the 50c equal-
            # worst-case-loss budget.  compute_order_size is the sizing authority,
            # but this manager is a separate risk layer through which every live
            # order passes; it must not permit a direct/resubmitted intent to
            # bypass the budget merely because it is below the aggregate cap.
            if (
                contracts > 0
                and price_cents > 0
                and category.lower() == "crypto"
                and "15M" in ticker.upper()
            ):
                try:
                    from merid.prediction.unified_sizing import (
                        risk_scaled_contracts_for_price,
                        risk_scaled_sizing_enabled,
                    )

                    if risk_scaled_sizing_enabled():
                        role = "maker" if str(liquidity_role or "").strip().lower() == "maker" else "taker"
                        from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

                        fee_cents = float(
                            kalshi_fee_cents_exact(price_cents / 100.0, Decimal("1.0"), role)
                        )
                        loss_budget_max_contracts = risk_scaled_contracts_for_price(
                            float(price_cents),
                            fee_cents=fee_cents,
                        )
                        if contracts > loss_budget_max_contracts + 1e-9:
                            reason = (
                                f"PER_TRADE_LOSS_BUDGET: {contracts:.2f}ct > "
                                f"{loss_budget_max_contracts:.2f}ct at {price_cents:.2f}c"
                            )
                            self._rejections += 1
                            logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                            return False, reason
                except Exception as exc:
                    reason = f"LOSS_BUDGET_CHECK_FAILED: {type(exc).__name__}"
                    self._rejections += 1
                    logger.error(f"[UNIFIED_RISK] Order rejected fail-closed: {reason}: {exc}")
                    return False, reason
            
            # A crypto-15m exposure floor that cannot be read is not evidence
            # of flat exposure.  After restart the process-local ledger is empty
            # by construction, so failing open here would recreate exactly the
            # forgotten-open-position hole the cache floor exists to close.
            if (
                cache_snapshot is None
                and category.lower() == "crypto"
                and "15M" in ticker.upper()
            ):
                reason = "EXPOSURE_CACHE_UNAVAILABLE: cannot verify restart-safe open-position exposure"
                self._rejections += 1
                logger.error(f"[UNIFIED_RISK] Order rejected fail-closed: {reason}")
                return False, reason

            # Per-trade notional limit
            # 2026-07-16: Percentage-based per-trade cap DISABLED (pct==0.0).
            # Defers to the fixed $2.50 exposure cap (global slot allocator model).
            # CRITICAL FIX (2026-08-16): Per-trade cap can never exceed live bankroll.
            if self._limits.per_trade_max_notional_pct == 0.0:
                per_trade_cap = min(self._get_fixed_exposure_cap_usd(), self._bankroll_usd)
            else:
                # Legacy fallback for non-15m profiles that still configure a pct
                per_trade_cap = min(
                    self._bankroll_usd,
                    self._bankroll_usd * self._limits.per_trade_max_notional_pct
                )
            if notional_usd > per_trade_cap:
                reason = f"PER_TRADE_NOTIONAL: ${notional_usd:.2f} > ${per_trade_cap:.2f}"
                self._rejections += 1
                logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                return False, reason
            
            # Category exposure check.  For the Kalshi crypto cache the cache
            # total is the same category sleeve; use it as a floor so restart
            # rehydration cannot make this independent cap forget open risk.
            category_cap = self._get_category_cap_usd(category)
            current_category_exposure = self._category_exposure.get(category, 0.0)
            if cache_snapshot is not None and category.lower() == "crypto":
                current_category_exposure = max(
                    current_category_exposure,
                    float(cache_snapshot.get("total_usd", 0.0) or 0.0),
                )
            if current_category_exposure + notional_usd > category_cap:
                reason = (
                    f"CATEGORY_CAP: {category} current=${current_category_exposure:.2f}+${notional_usd:.2f} "
                    f"> ${category_cap:.2f}"
                )
                self._rejections += 1
                logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                return False, reason
            
            # Correlated stack check (if underlying provided and correlation tracking enabled)
            # CRITICAL FIX (2026-07-08): Only check correlated stack if per_asset_enabled is True
            # This prevents rejecting orders based on a check that has no tracking data
            if underlying and self._limits.per_asset_enabled:
                correlated_cap = self._get_correlated_cap_usd()
                current_correlated_exposure = self._correlated_exposure.get(underlying.upper(), 0.0)
                if cache_snapshot is not None:
                    cache_correlated = cache_snapshot.get("correlated_usd", {}) or {}
                    current_correlated_exposure = max(
                        current_correlated_exposure,
                        float(cache_correlated.get(underlying.upper(), 0.0) or 0.0),
                    )
                if current_correlated_exposure + notional_usd > correlated_cap:
                    reason = (
                        f"CORRELATED_STACK: {underlying.upper()} current=${current_correlated_exposure:.2f}+${notional_usd:.2f} "
                        f"> ${correlated_cap:.2f}"
                    )
                    self._rejections += 1
                    logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                    return False, reason
            
            # Total exposure check.  The cache floor is acquisition-cost
            # premium exposure and survives process restart; the process-local
            # total remains the upper value when it is fresher.
            total_cap = self._get_total_cap_usd()
            current_total_exposure = self._total_exposure_usd
            if cache_snapshot is not None:
                current_total_exposure = max(
                    current_total_exposure,
                    float(cache_snapshot.get("total_usd", 0.0) or 0.0),
                )
            if current_total_exposure + notional_usd > total_cap:
                reason = (
                    f"TOTAL_EXPOSURE: current=${current_total_exposure:.2f}+${notional_usd:.2f} "
                    f"> ${total_cap:.2f}"
                )
                self._rejections += 1
                logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                return False, reason
            
            # Daily/weekly loss check for daily-weekly cap sizing
            # CRITICAL FIX (2026-08-16): New order notional is NOT a realized loss.
            # The loss guard should only trigger on realized PnL, not on open
            # position sizing. Position sizing is bounded by per-trade/total caps above.
            # 2026-10-22: skipped entirely while MERID_LOSS_BRAKES_ENABLED=0 —
            # losses are tracked above but never block an entry (tuning mode).
            if _loss_brakes_enabled():
                daily_loss_cap = self._bankroll_usd * self._limits.daily_loss_pct
                if self._daily_loss_usd > daily_loss_cap:
                    reason = (
                        f"DAILY_LOSS: realized=${self._daily_loss_usd:.2f} "
                        f"> ${daily_loss_cap:.2f}"
                    )
                    self._rejections += 1
                    logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                    return False, reason

                weekly_loss_cap = self._bankroll_usd * self._limits.weekly_loss_pct
                if self._weekly_loss_usd > weekly_loss_cap:
                    reason = (
                        f"WEEKLY_LOSS: realized=${self._weekly_loss_usd:.2f} "
                        f"> ${weekly_loss_cap:.2f}"
                    )
                    self._rejections += 1
                    logger.warning(f"[UNIFIED_RISK] Order rejected: {reason}")
                    return False, reason
            
            # Rate limiting check
            now = time.time()
            if now - self._last_hour_reset > 3600:
                self._trades_this_hour = 0
                self._last_hour_reset = now

            remaining_cap = max(0, self._limits.rate_limit_max_trades_per_hour - self._trades_this_hour)
            seconds_since_last = now - self._last_trade_time
            re_enable_time = self._last_trade_time + self._limits.rate_limit_min_time_between_trades
            rate_log = (
                f"[UNIFIED_RISK] Rate limit scope: max_per_hour={self._limits.rate_limit_max_trades_per_hour} "
                f"trades_this_hour={self._trades_this_hour} remaining_cap={remaining_cap} "
                f"min_spacing_s={self._limits.rate_limit_min_time_between_trades} "
                f"seconds_since_last={seconds_since_last:.1f} "
                f"re_enable_time={re_enable_time:.3f}"
            )
            logger.info(rate_log)

            if self._trades_this_hour >= self._limits.rate_limit_max_trades_per_hour:
                reason = f"RATE_LIMIT: {self._trades_this_hour} trades/hour > {self._limits.rate_limit_max_trades_per_hour}"
                self._rejections += 1
                logger.warning(
                    f"[UNIFIED_RISK] Order rejected: {reason}. "
                    f"rate_limit_scope={self._limits.rate_limit_max_trades_per_hour} "
                    f"re_enable_time={self._last_hour_reset + 3600:.3f}"
                )
                return False, reason

            if now - self._last_trade_time < self._limits.rate_limit_min_time_between_trades:
                reason = (
                    f"RATE_LIMIT: {now - self._last_trade_time:.1f}s since last trade "
                    f"< {self._limits.rate_limit_min_time_between_trades}s"
                )
                self._rejections += 1
                logger.warning(
                    f"[UNIFIED_RISK] Order rejected: {reason}. "
                    f"re_enable_time={re_enable_time:.3f}"
                )
                return False, reason
            
            # All checks passed
            self._approvals += 1
            logger.info(f"[UNIFIED_RISK] Order approved: {ticker} {contracts}x @ {price_cents}¢ = ${notional_usd:.2f}")
            return True, "OK"
    
    def record_fill(
        self,
        ticker: str,
        contracts: Union[int, Decimal],
        price_cents: int,
        category: str = "crypto",
        underlying: str = "",
    ) -> None:
        """Record a confirmed fill and update exposure tracking.

        Call this after order is confirmed filled by Kalshi.

        Args:
            ticker: Market ticker
            contracts: Number of contracts filled (whole or fractional)
            price_cents: Fill price per contract
            category: Category
            underlying: Underlying asset
        """
        if contracts is None:
            contracts_dec = Decimal("0")
        else:
            contracts_dec = Decimal(str(contracts))
        price_cents = float(price_cents) if price_cents is not None else 0.0

        with self._lock:
            notional_usd = float(contracts_dec * Decimal(price_cents) / Decimal("100"))
            
            # Update category exposure
            self._category_exposure[category] = self._category_exposure.get(category, 0.0) + notional_usd
            
            # Update correlated exposure
            if underlying:
                self._correlated_exposure[underlying.upper()] = (
                    self._correlated_exposure.get(underlying.upper(), 0.0) + notional_usd
                )
                # Log correlated exposure for observability
                logger.info(
                    f"[UNIFIED_RISK] Correlated exposure updated: {underlying.upper()}=${self._correlated_exposure[underlying.upper()]:.2f} "
                    f"(cap=${self._get_correlated_cap_usd():.2f}, tracking_enabled={self._limits.per_asset_enabled})"
                )
            
            # Update total exposure
            self._total_exposure_usd += notional_usd
            self._cycle_exposure_usd += notional_usd

            qty = float(contracts_dec)
            if ticker and qty > 0 and notional_usd > 0:
                basis = self._ticker_cost_basis.setdefault(
                    ticker, {"contracts": 0.0, "notional_usd": 0.0}
                )
                basis["contracts"] += qty
                basis["notional_usd"] += notional_usd
            
            # Update rate limiting
            self._trades_this_hour += 1
            self._last_trade_time = time.time()
            
            logger.info(
                f"[UNIFIED_RISK] Fill recorded: {ticker} ${notional_usd:.2f} | "
                f"Category {category}: ${self._category_exposure[category]:.2f} | "
                f"Total: ${self._total_exposure_usd:.2f}"
            )
    
    def release(
        self,
        ticker: str,
        contracts: Union[int, Decimal],
        price_cents: int,
        category: str = "crypto",
        underlying: str = "",
    ) -> None:
        """Release exposure tracking for a closed/cancelled position.

        Call this when a position is closed or order is cancelled.

        Args:
            ticker: Market ticker
            contracts: Number of contracts to release (whole or fractional)
            price_cents: Price per contract
            category: Category
            underlying: Underlying asset
        """
        if contracts is None:
            contracts_dec = Decimal("0")
        else:
            contracts_dec = Decimal(str(contracts))
        price_cents = float(price_cents) if price_cents is not None else 0.0

        with self._lock:
            qty = float(contracts_dec)
            notional_usd = float(contracts_dec * Decimal(price_cents) / Decimal("100"))

            # Release acquisition-cost basis, not exit proceeds.  A binary
            # bought at 25c consumes $0.25/ct of exposure even if it is later
            # sold at 90c; releasing $0.90/ct would erase exposure belonging
            # to other open positions and fail the aggregate cap open.
            basis = self._ticker_cost_basis.get(ticker)
            if basis and basis.get("contracts", 0.0) > 0 and qty > 0:
                open_qty = float(basis["contracts"])
                release_qty = min(qty, open_qty)
                average_cost_usd = float(basis["notional_usd"]) / open_qty if open_qty > 0 else 0.0
                notional_usd = release_qty * average_cost_usd
                remaining_qty = max(open_qty - release_qty, 0.0)
                if remaining_qty <= 1e-9:
                    self._ticker_cost_basis.pop(ticker, None)
                else:
                    basis["contracts"] = remaining_qty
                    basis["notional_usd"] = max(float(basis["notional_usd"]) - notional_usd, 0.0)
            
            # Update category exposure
            self._category_exposure[category] = max(
                self._category_exposure.get(category, 0.0) - notional_usd, 0.0
            )
            
            # Update correlated exposure
            if underlying:
                self._correlated_exposure[underlying.upper()] = max(
                    self._correlated_exposure.get(underlying.upper(), 0.0) - notional_usd, 0.0
                )
            
            # Update total exposure
            self._total_exposure_usd = max(self._total_exposure_usd - notional_usd, 0.0)
            
            logger.info(
                f"[UNIFIED_RISK] Exposure released: {ticker} ${notional_usd:.2f} | "
                f"Total: ${self._total_exposure_usd:.2f}"
            )
    
    def reset_cycle(self) -> None:
        """Reset cycle exposure accumulator.
        
        Call this at the start of each trading cycle.
        """
        with self._lock:
            self._cycle_exposure_usd = 0.0
            logger.info("[UNIFIED_RISK] Cycle exposure reset")
    
    @classmethod
    def reset_for_tests(cls) -> None:
        """Reset the singleton instance for test isolation.

        This clears the module-level singleton so each test gets a fresh
        instance through get_unified_risk_manager().
        """
        global _unified_risk_manager
        with cls._lock:
            cls._instance = None
            _unified_risk_manager = None
            logger.info("[UNIFIED_RISK] Singleton reset for tests")
    
    def reconcile_category_exposure(self, category: str, confirmed_open_notional_usd: float) -> None:
        """Set a category's exposure to the value confirmed by an external source.

        This is used during startup reconciliation when we fetch open orders and
        positions from the venue.  It does NOT blindly zero exposure; it sets the
        tracked exposure equal to the confirmed open notional.  Any difference is
        logged so operators can audit the correction.
        """
        with self._lock:
            old = self._category_exposure.get(category, 0.0)
            delta = confirmed_open_notional_usd - old
            if abs(delta) > 0.001:
                logger.warning(
                    "[UNIFIED_RISK] Reconciling %s exposure: %.2f -> %.2f (delta=%+.2f)",
                    category, old, confirmed_open_notional_usd, delta
                )
            self._category_exposure[category] = max(0.0, confirmed_open_notional_usd)
            # Keep total exposure in sync with the category correction so the
            # TOTAL_EXPOSURE gate does not lag behind the CATEGORY_CAP gate.
            self._total_exposure_usd = max(0.0, self._total_exposure_usd + delta)

    def get_current_exposure(self) -> Dict[str, float]:
        """Get current exposure tracking state.
        
        Returns:
            Dict with current exposure values
        """
        with self._lock:
            return {
                "total_exposure_usd": self._total_exposure_usd,
                "cycle_exposure_usd": self._cycle_exposure_usd,
                "daily_loss_usd": self._daily_loss_usd,
                "category_exposure": dict(self._category_exposure),
                "correlated_exposure": dict(self._correlated_exposure),
                "approvals": self._approvals,
                "rejections": self._rejections,
            }


# ── Singleton ─────────────────────────────────────────────────────────────

_unified_risk_manager: Optional[UnifiedRiskManager] = None
_unified_risk_manager_lock: threading.Lock = threading.Lock()


def get_unified_risk_manager() -> UnifiedRiskManager:
    """Return the process-wide UnifiedRiskManager singleton."""
    global _unified_risk_manager
    if _unified_risk_manager is None:
        with _unified_risk_manager_lock:
            if _unified_risk_manager is None:
                _unified_risk_manager = UnifiedRiskManager()
    return _unified_risk_manager
