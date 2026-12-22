"""MERID Risk Kill Switches.

Hard safety controls that halt trading when triggered.

Kill Switches:
1. Global Kill Switch - Immediately halts all trading
2. Daily Loss Kill - Halts when daily P&L limit breached

Usage:
    from merid.risk.kill_switches import risk_controller
    
    # Check before any trade
    if not risk_controller.can_trade():
        return  # Trading halted
    
    # Record P&L after trades
    risk_controller.record_pnl(-50.0)
    
    # Emergency stop
    risk_controller.emergency_stop("Manual operator intervention")

[AGENT_AUDIT: Section 7.3 - PROTECT phase]
[AGENT_AUDIT: Section 10.4 - This module implements HARD KILL criteria
(not graduated drawdown tiers). Hard kills are immediate circuit breakers
for catastrophic scenarios (daily loss limits, error thresholds). Graduated
drawdown tiers (from merid.formulas) implement 5%/8%/12% warning/tight/halt
progressions for normal risk management. These are intentionally separate patterns.]
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from utils.durable_paths import durable_state_path
from utils.logger import get_logger

# Import version constants from formulas module for TRACE logging
try:
    from merid.formulas import FORMULAS_VERSION, AUDIT_SPEC_VERSION
except ImportError:
    # Fallback if formulas module not available
    FORMULAS_VERSION = "unknown"
    AUDIT_SPEC_VERSION = "unknown"

# Prometheus metrics for daily loss limit tracking
try:
    from prometheus_client import Counter, REGISTRY

    def _get_or_create_counter(name: str, doc: str, labelnames: list):
        try:
            return Counter(name, doc, labelnames)
        except ValueError:
            # Already registered (e.g. module reloaded in tests) — reuse existing.
            existing = REGISTRY._names_to_collectors.get(name)
            if existing is not None:
                return existing
            raise

    daily_loss_limit_hits_total = _get_or_create_counter(
        'merid_daily_loss_limit_hits_total',
        'Total daily loss limit hits by operation mode',
        ['mode']  # mode: test, prod
    )
    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False
    class _DummyCounter:
        def inc(self, **kwargs): pass
    daily_loss_limit_hits_total = _DummyCounter()

# Optional Path/str override for tests; if None, MERID_RISK_KS_FILE is read on each persist/load.
_KILL_SWITCH_FILE: Optional[Union[Path, str]] = None


def _get_kill_switch_path() -> Path:
    """Return path to persisted kill-switch JSON.

    Evaluated on each call so ``MERID_RISK_KS_FILE`` can be set before constructing
    ``RiskController`` in tests without re-importing this module. Tests may also assign
    ``merid.risk.kill_switches._KILL_SWITCH_FILE`` to a temp path.
    """
    if _KILL_SWITCH_FILE is not None:
        return Path(_KILL_SWITCH_FILE)
    return durable_state_path("MERID_RISK_KS_FILE", "risk_kill_switch.json")


logger = get_logger("merid.risk.kill_switches")


def get_profile_daily_loss_limit() -> tuple[Optional[float], bool]:
    """Get daily loss limit and enabled flag from active profile for kalshi_crypto_15m_v2.
    
    Returns:
        Tuple of (daily_loss_limit_usd, daily_loss_enabled)
        Returns (None, False) if not a profile with dynamic limits
    """
    import os
    profile = os.getenv("MERID_PROFILE", "").lower()
    if profile != "kalshi_crypto_15m_v2":
        return None, False
    
    # CRITICAL FIX: Skip profile envelope loading during import time to prevent bankroll service initialization
    # The envelope will be loaded during startup after bankroll service is ready
    logger.info("[PROFILE-LIMIT] Skipping import-time envelope load - will load during startup")
    return None, False


def get_profile_drawdown_state() -> tuple[Optional[float], Optional[float], bool]:
    """Get drawdown state from active profile for kalshi_crypto_15m_v2.
    
    Returns:
        Tuple of (current_drawdown_pct, drawdown_halt_pct, is_halted)
        Returns (None, None, False) if not a profile with drawdown tracking or envelope disabled
    """
    import os
    profile = os.getenv("MERID_PROFILE", "").lower()
    if profile != "kalshi_crypto_15m_v2":
        return None, None, False
    
    # Check if envelope is enabled via feature flag
    try:
        from merid.risk.profiles.kalshi_crypto_15m_risk_envelope import is_risk_envelope_enabled
        if not is_risk_envelope_enabled():
            logger.warning(
                "[PROFILE-DRAWDOWN] Risk envelope disabled via MERID_RISK_ENVELOPE_ENABLED flag. "
                "Using legacy behavior for profile %s", profile
            )
            return None, None, False
    except ImportError:
        logger.warning("[PROFILE-DRAWDOWN] Failed to import envelope feature flag check")
        return None, None, False
    
    # CRITICAL FIX: Skip envelope loading during import time to prevent bankroll service initialization
    # The envelope will be loaded during startup after bankroll service is ready
    logger.info("[PROFILE-DRAWDOWN] Skipping import-time envelope load - will load during startup")
    return None, None, False


def get_profile_max_position_value() -> tuple[Optional[float], bool]:
    """Get max position value from active profile for kalshi_crypto_15m_v2.
    
    Returns:
        Tuple of (max_position_value_usd, is_profile_driven)
        Returns (None, False) if not a profile with position limit configuration
    """
    import os
    profile = os.getenv("MERID_PROFILE", "").lower()
    if profile != "kalshi_crypto_15m_v2":
        return None, False
    
    try:
        from merid.risk.profiles.crypto_15m_profile import get_active_profile
        adapter = get_active_profile()
        if adapter and hasattr(adapter, 'profile'):
            profile_obj = adapter.profile
            if hasattr(profile_obj, 'guardrails_max_position_value_usd'):
                max_pos = profile_obj.guardrails_max_position_value_usd
                logger.info(f"[PROFILE-POSITION-LIMIT] Using profile max_position_value_usd: ${max_pos:.2f}")
                return max_pos, True
    except Exception as e:
        logger.warning(f"[PROFILE-POSITION-LIMIT] Failed to load profile max_position_value: {e}")
    
    return None, False


class KillSwitchState(str, Enum):
    """Kill switch states."""
    ACTIVE = "active"        # Trading allowed
    TRIGGERED = "triggered"  # Trading halted


class KillSwitchReason(str, Enum):
    """Reasons for kill switch activation."""
    MANUAL = "manual"                    # Operator triggered (sticky, requires explicit reset)
    DAILY_LOSS = "daily_loss"            # Daily loss limit hit (derived, auto-resets when PnL recovers)
    POSITION_LIMIT = "position_limit"    # Position limit exceeded (derived, auto-resets when position drops)
    ERROR_THRESHOLD = "error_threshold"  # Too many errors
    CIRCUIT_BREAKER = "circuit_breaker"  # All venues circuit-broken
    DEPENDENCY_HEALTH = "dependency_health"  # Critical dependency down
    RTI_FEED_STALE = "rti_feed_stale"     # CF Benchmarks RTI feed stale / divergent
    LOOP_LAG_HALT = "loop_lag_halt"       # Event loop latency critical
    PORTFOLIO_INTEGRITY = "portfolio_integrity"  # Cross-system consistency failure
    BANKROLL_DRAWDOWN = "bankroll_drawdown"  # Trailing bankroll watermark breached (Fix 5)
    CONSECUTIVE_LOSS = "consecutive_loss"  # N consecutive losing recorded trade outcomes (env-gated financial brake)


@dataclass
class KillSwitchEvent:
    """Record of a kill switch state change."""
    timestamp: datetime
    old_state: KillSwitchState
    new_state: KillSwitchState
    reason: KillSwitchReason
    details: Optional[str] = None


@dataclass 
class RiskController:
    """
    Central risk controller with kill switches.
    
    Thread-safe singleton that integrates with:
    - Settings (config validation)
    - Circuit breakers (venue health)
    - Trading engine (P&L tracking)
    - Distributed agent propagation (P0 fix)
    """
    
    # ALIGNED: Daily loss now percentage-based like rest of system (15% of equity)
    # Was: daily_loss_limit = 500.0 (legacy hardcoded value)
    daily_loss_limit: float = 0.0  # 0 means "derive from settings/equity"
    daily_loss_enabled: bool = False  # Default disabled, profile controls this
    error_threshold: int = 500  # FIXED: Was 50, now 500 - only truly catastrophic errors should halt trading
    max_position_value: float = 0.0  # 0 means "derive from profile/settings" (PROFILE-DRIVEN)

    def __post_init__(self):
        # R-1, R-5: Override with env vars if set AND value still equals default.
        # This allows explicit constructor arguments to win over env vars.
        env_daily_loss = os.getenv("MERID_MAX_DAILY_LOSS_USD")
        if env_daily_loss and self.daily_loss_limit == 0.0:
            try:
                self.daily_loss_limit = float(env_daily_loss)
            except (ValueError, TypeError):
                pass

        env_error_thresh = os.getenv("MERID_ERROR_THRESHOLD")
        if env_error_thresh and self.error_threshold == 500:
            try:
                self.error_threshold = int(env_error_thresh)
            except (ValueError, TypeError):
                pass

        env_max_pos = os.getenv("MERID_MAX_POSITION_VALUE_USD")
        if env_max_pos and self.max_position_value == 0.0:
            try:
                self.max_position_value = float(env_max_pos)
            except (ValueError, TypeError):
                pass

        # Financial brakes (2026-11-19): the only loss-magnitude entry halts in
        # the stack, deliberately env-gated and OFF by default to preserve the
        # operator-directed loss-brake-free posture (AGENTS.md 2026-11-16
        # reconciliation).  Both are derived/auto-reset like the daily-loss
        # check: they halt NEW entries via can_trade() (exits always pass the
        # order-router kill-switch gate) and clear when the condition recovers.
        #   MERID_KS_TRAILING_EQUITY_HALT_PCT: halt when equity falls this
        #     fraction below its persisted peak (e.g. 0.25 = -25% from peak).
        #   MERID_KS_CONSECUTIVE_LOSS_HALT: halt after this many consecutive
        #     losing record_pnl() outcomes (e.g. 8).
        try:
            self._trail_equity_halt_pct = float(
                os.getenv("MERID_KS_TRAILING_EQUITY_HALT_PCT", "0") or 0
            )
        except (ValueError, TypeError):
            self._trail_equity_halt_pct = 0.0
        try:
            self._consec_loss_halt = int(
                float(os.getenv("MERID_KS_CONSECUTIVE_LOSS_HALT", "0") or 0)
            )
        except (ValueError, TypeError):
            self._consec_loss_halt = 0

        # PROFILE-KILL-SWITCH: Use profile daily loss limit and enabled flag for kalshi_crypto_15m_v2
        if self.daily_loss_limit == 0.0:
            profile_limit, profile_enabled = get_profile_daily_loss_limit()
            if profile_limit is not None:
                self.daily_loss_limit = profile_limit
                self.daily_loss_enabled = profile_enabled
                if profile_enabled:
                    logger.info(f"[PROFILE-KILL-SWITCH] Using profile daily loss limit: ${profile_limit:.2f}")
                else:
                    logger.info(f"[PROFILE-KILL-SWITCH] Daily loss DISABLED (drawdown is primary guardrail)")

        # PROFILE-POSITION-LIMIT: Use profile max_position_value for kalshi_crypto_15m_v2
        if self.max_position_value == 0.0:
            profile_max_pos, is_profile_driven = get_profile_max_position_value()
            if profile_max_pos is not None and is_profile_driven:
                self.max_position_value = profile_max_pos
                logger.info(f"[PROFILE-POSITION-LIMIT] Using profile max_position_value: ${profile_max_pos:.2f}")

        # Also try to read from settings if available (takes precedence after env vars)
        try:
            from merid.settings import settings
            # Only override if still at default (not explicitly set via env/constructor)
            if self.error_threshold == 50:
                self.error_threshold = settings.MERID_ERROR_THRESHOLD
            # ALIGNED: If daily_loss_limit is 0, derive from percentage-based settings
            if self.daily_loss_limit == 0.0:
                self.daily_loss_limit = settings.effective_pm_max_daily_loss
        except Exception:
            pass  # Settings not available, use env/constructor/default
            
        # Fallback: if still 0, use legacy default for safety
        if self.daily_loss_limit == 0.0:
            # CRITICAL FIX: Use 20% as default - aligned with drawdown halt (was 5.0)
            # Note: Without bankroll context, we use a conservative fixed value
            # In production, this should be overridden by settings or env var
            self.daily_loss_limit = 20.0  # 20% as placeholder, aligned with drawdown_halt_pct
        
        self._global_kill: bool = False
        self._manual_emergency_halt: bool = False  # Separate sticky flag for manual stops
        self._kill_reason: Optional[KillSwitchReason] = None
        self._kill_details: Optional[str] = None
        self._kill_timestamp: Optional[datetime] = None
        
        self._daily_pnl: float = 0.0
        self._daily_pnl_reset_date: str = self._today()
        self._total_position_value: float = 0.0

        # Financial-brake state (restored from disk by _load_persisted_kill_switch).
        self._peak_equity_usd: Optional[float] = None
        self._consecutive_losses: int = 0
        # Bounded dedupe ledger for realized-PnL events.  Settlement pollers
        # intentionally replay recent settlements after restart; without this,
        # an already-counted loss could advance the consecutive-loss brake a
        # second time merely because the process rebooted.
        self._processed_pnl_event_keys: List[str] = []
        self._processed_pnl_event_key_set = set()
        # Open market-level realized-PnL episodes.  Partial exits accumulate
        # here until a terminal close/settlement determines whether the single
        # economic trade won or lost.
        self._episode_realized_pnl_usd: Dict[str, float] = {}
        
        self._error_count: int = 0
        self._weighted_error_count: float = 0.0
        self._error_window_start: float = time.time()
        # ERROR_THRESHOLD startup grace: suppress hard kill during cold-start / venue wobble.
        self._process_start_time: float = time.time()
        self._error_threshold_execution_warm: bool = False

        self._events: List[KillSwitchEvent] = []
        self._callbacks: List[Callable[[KillSwitchEvent], None]] = []
        # P0 fix: Distributed kill switch propagation
        self._agent_kill_handlers: Dict[str, Callable[[KillSwitchEvent], None]] = {}
        self._lock = threading.Lock()  # ZT3-01: protects all mutable state

        # T-063: Auto circuit breaker tracking
        self._consecutive_rejections: int = 0
        self._auto_halt_until: float = 0.0
        self._auto_halt_cooldown: float = 300.0  # 5 min default
        
        # P0 fix: Per-agent circuit breaker state
        self._agent_circuit_states: Dict[str, Dict[str, Any]] = {}
        self._agent_circuit_threshold: int = 3  # Failures before opening
        self._agent_circuit_cooldown: float = 300.0  # 5 min cooldown

        # Load from settings if available
        self._load_from_settings()
        # Restore persisted kill state so a restart does not silently re-enable trading
        self._load_persisted_kill_switch()
    
    def _load_from_settings(self):
        """Load limits from settings module if env vars and explicit args did not override them."""
        _env_limit = float(os.getenv("MERID_MAX_DAILY_LOSS_USD", "0"))
        _env_pos = float(os.getenv("MERID_MAX_POSITION_VALUE_USD", "0"))
        # Only apply settings if NEITHER env var is set AND values are still defaults.
        if _env_limit > 0 or _env_pos > 0:
            return
        # Only load from settings if values are still at defaults (not explicitly overridden)
        # Updated default for max_position_value from 100000.0 to 0.0 (profile-driven)
        if self.daily_loss_limit != 500.0 or self.max_position_value != 0.0:
            return
        try:
            from merid.settings import settings
            # Use USD limit if set, otherwise compute from percentage * bankroll
            _usd_limit = settings.MERID_MAX_DAILY_LOSS_USD
            if _usd_limit > 0:
                self.daily_loss_limit = _usd_limit
            else:
                # Compute from percentage - use live bankroll from bankroll_service_v2
                # CRITICAL FIX: Defer bankroll fetch to avoid import-time initialization
                # Set to 0 initially, will be updated during startup
                _bankroll = getattr(settings, 'MERID_TOTAL_CAPITAL_USD', 0.0)
                _pct = getattr(settings, 'MERID_MAX_DAILY_LOSS_PCT', 0.15)
                self.daily_loss_limit = _bankroll * _pct
            self.max_position_value = settings.MERID_MAX_POSITION_SIZE_USD
        except (ImportError, AttributeError):
            pass

        # Fallback: if max_position_value is still 0, use legacy default for safety
        if self.max_position_value == 0.0:
            self.max_position_value = 100000.0
            logger.warning("[PROFILE-POSITION-LIMIT] Using fallback max_position_value=$100k (profile not available)")

    def _persist_kill_switch(self) -> None:
        """Write kill-switch state to disk atomically (temp + rename).

        Atomic write ensures that if the process is killed mid-write,
        the file is either the old complete version or the new complete version,
        never a partial/corrupted state.
        
        Only persists manual emergency halt (sticky), not derived daily loss state.
        """
        try:
            ks_path = _get_kill_switch_path()
            ks_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "active": self._global_kill,
                "manual_emergency_halt": self._manual_emergency_halt,  # Only persist manual stops
                "reason": self._kill_reason.value if self._kill_reason else None,
                "details": self._kill_details,
                "activated_at": self._kill_timestamp.isoformat() if self._kill_timestamp else None,
                # Financial-brake state: peak equity and loss streak must survive
                # restarts or the brakes silently reset their reference points.
                "peak_equity_usd": self._peak_equity_usd,
                "consecutive_losses": self._consecutive_losses,
                "processed_pnl_event_keys": list(self._processed_pnl_event_keys)[-1000:],
                "episode_realized_pnl_usd": dict(self._episode_realized_pnl_usd),
            }
            _tmp = ks_path.with_suffix(".tmp")
            _tmp.write_text(json.dumps(payload, indent=2))
            _tmp.replace(ks_path)  # atomic on POSIX and Windows (same volume)
        except Exception as exc:
            logger.error("[risk] Failed to persist kill switch state: %s", exc)

    def _load_persisted_kill_switch(self) -> None:
        """Reload kill-switch state from disk on startup.
        
        Only restores manual emergency halt (sticky), not derived daily loss state.
        If a manual halt is persisted from a prior run, it requires explicit
        human acknowledgment before trading can resume (fail-safe behavior).
        """
        try:
            ks_path = _get_kill_switch_path()
            if ks_path.exists():
                raw = ks_path.read_text(encoding="utf-8").strip()
                if not raw:
                    logger.info("[risk] Kill switch persistence file is empty; treating as no persisted state.")
                    return
                data = json.loads(raw)
                logger.info(
                    "[risk] Kill switch persistence file found: %s | active=%s | manual_halt=%s | reason=%s",
                    ks_path, data.get("active"), data.get("manual_emergency_halt"), data.get("reason")
                )
                # Financial-brake state restores regardless of halt type —
                # a manual halt must not wipe the equity peak or loss streak.
                try:
                    _pk = data.get("peak_equity_usd")
                    if _pk is not None:
                        self._peak_equity_usd = float(_pk)
                    _cl = data.get("consecutive_losses")
                    if _cl is not None:
                        self._consecutive_losses = int(_cl)
                    _keys = data.get("processed_pnl_event_keys") or []
                    if isinstance(_keys, list):
                        self._processed_pnl_event_keys = [str(k) for k in _keys[-1000:]]
                        self._processed_pnl_event_key_set = set(self._processed_pnl_event_keys)
                    _episodes = data.get("episode_realized_pnl_usd") or {}
                    if isinstance(_episodes, dict):
                        self._episode_realized_pnl_usd = {
                            str(k): float(v)
                            for k, v in list(_episodes.items())[-100:]
                            if isinstance(v, (int, float))
                        }
                except (TypeError, ValueError):
                    pass
                # Only restore if it was a manual emergency halt (sticky)
                if data.get("manual_emergency_halt"):
                    self._manual_emergency_halt = True
                    self._global_kill = True
                    raw_reason = data.get("reason", "persisted")
                    try:
                        self._kill_reason = KillSwitchReason(raw_reason)
                    except ValueError:
                        self._kill_reason = KillSwitchReason.MANUAL
                    self._kill_details = data.get("details", "restored from disk - REQUIRES HUMAN ACKNOWLEDGMENT")
                    logger.critical(
                        "[risk] Manual emergency halt RESTORED from prior run: %s — %s. "
                        "EXPLICIT RESET REQUIRED before trading can resume.",
                        self._kill_reason, self._kill_details,
                    )
                    logger.info(
                        "[risk] Execution gate will stay BLOCKED until kill_switch is cleared "
                        "(not a venue reconciliation mismatch).",
                    )
                    
                    # P0: Record to session log for operator visibility
                    try:
                        from core.session_log import record_event
                        record_event(
                            category="kill_switch",
                            severity="critical",
                            title="Manual emergency halt restored from disk - TRADING BLOCKED",
                            detail=f"Prior manual halt ({self._kill_reason}) restored. "
                                   f"Operator must explicitly reset via dashboard before trading resumes.",
                            hint="Navigate to Mode & Safety panel and click 'Reset Kill Switch' after reviewing cause.",
                            metadata={
                                "reason": self._kill_reason.value,
                                "persisted_at": data.get("activated_at"),
                                "requires_ack": True,
                            },
                        )
                    except Exception as _se_exc:
                        logger.debug("[risk] kill_switch persistence session log failed: %s", _se_exc)
                else:
                    # Not a manual halt - ignore persisted state (derived daily loss will recompute)
                    logger.info(
                        "[risk] Ignoring non-manual persisted kill state (derived state will recompute): reason=%s",
                        data.get("reason")
                    )
        except Exception as exc:
            logger.critical(
                "[risk] CORRUPT kill-switch state file — defaulting to BLOCKED: %s", exc
            )
            self._global_kill = True
            self._manual_emergency_halt = True
            self._kill_reason = KillSwitchReason.MANUAL
            self._kill_details = f"Fail-closed: corrupt state file ({exc})"
    
    @staticmethod
    def _today() -> str:
        """Get today's date string (UTC)."""
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    
    @staticmethod
    def _now() -> datetime:
        """Get current UTC timestamp."""
        return datetime.now(timezone.utc)
    
    def _compute_bankroll_aware_daily_loss_limit(self) -> float:
        """Compute daily loss limit as percentage of equity (bankroll-aware).
        
        This makes limits scale with bankroll instead of being hardcoded.
        Falls back to self.daily_loss_limit if bankroll unavailable.
        
        Returns:
            Daily loss limit in USD
        """
        # CRITICAL FIX: Skip bankroll fetch during import time to prevent bankroll service initialization
        # This method is called during module import, before bankroll service is ready
        # Defer to runtime - will be updated during startup after bankroll service is ready
        return self.daily_loss_limit
    
    # -------------------------------------------------------------------------
    # Core API
    # -------------------------------------------------------------------------
    
    def can_trade(self) -> bool:
        """
        Check if trading is allowed.
        
        Call this before every trade attempt.
        Returns False if any kill switch is triggered.
        
        Kill switch behavior:
        - MANUAL: Sticky, requires explicit reset via reset()
        - DAILY_LOSS: Derived, auto-resets when PnL recovers or on restart
        - Other reasons: Sticky, requires explicit reset
        """
        with self._lock:
            # Initialize daily loss start timestamp if not set
            if not hasattr(self, '_daily_loss_start_ts'):
                self._daily_loss_start_ts = None
            
            # Reset daily loss window on new day
            today = self._today()
            if self._daily_pnl_reset_date != today:
                if self._daily_pnl != 0.0:
                    logger.warning(
                        "[DAILY-LOSS-WINDOW-RESET] date=%s → %s final_pnl=%.4f — resetting window",
                        self._daily_pnl_reset_date, today, self._daily_pnl,
                    )
                self._daily_pnl_reset_date = today
                self._daily_pnl = 0.0
                # Reset daily loss start timestamp to today's midnight
                from datetime import datetime, timezone
                self._daily_loss_start_ts = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
                logger.info("[DAILY-LOSS-WINDOW-RESET] Daily loss start timestamp reset to midnight UTC: %s", self._daily_loss_start_ts)

            # Try to get session-based PnL from agent grid snapshot (preferred)
            # This uses session_start_ts from LeanAgentGrid15m for accurate windowing
            daily_pnl_dollars = self._daily_pnl  # Fallback to existing value
            pnl_source = "legacy"
            
            try:
                from merid.prediction.agent_grid_15m import get_pnl_snapshot
                pnl_snapshot = get_pnl_snapshot()
                if pnl_snapshot and pnl_snapshot.timestamp > 0:
                    daily_pnl_dollars = pnl_snapshot.session_realized_pnl_dollars
                    pnl_source = "session_snapshot"
                    logger.debug(
                        "[DAILY-LOSS-SNAPSHOT] Using session PnL: $%.2f (source=%s, timestamp=%.0f)",
                        daily_pnl_dollars, pnl_source, pnl_snapshot.timestamp
                    )
            except Exception as e:
                logger.debug("[DAILY-LOSS-SNAPSHOT] Failed to get session snapshot: %s", e)
            
            # If snapshot unavailable, compute from fills ledger using daily loss start timestamp
            if pnl_source == "legacy" and self._daily_loss_start_ts:
                try:
                    from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
                    from datetime import datetime, timezone, timedelta
                    ledger = get_fills_ledger()
                    
                    # Get fills since daily loss start timestamp
                    since_ts = self._daily_loss_start_ts
                    # CANONICAL EXECUTION VIEW (2026-10-08): only venue-evidenced
                    # fills may contribute to realized P&L.  Synthetic
                    # ``live_router_*`` mirror rows are excluded (previously
                    # double-counted or fabricated phantom proceeds) and
                    # unconfirmed router rows are tracked as unresolved so the
                    # guard can distinguish "no losses" from "losses not yet
                    # authoritatively established".
                    view = ledger.get_canonical_fills(since=since_ts)
                    fills = view.authoritative
                    unresolved = ledger.unresolved_router_fills(since=since_ts)
                    self._unresolved_fill_rows = len(unresolved)
                    
                    # Aggregate proceeds_dollars from authoritative fills only
                    daily_pnl_dollars = sum(
                        float(f.proceeds_dollars or 0) 
                        for f in fills 
                        if f.is_live
                    )
                    
                    pnl_source = "fills_canonical"
                    logger.info(
                        "[DAILY-LOSS-CALC] Computed from canonical fills: since=%s "
                        "authoritative=%d unresolved_router=%d excluded=%d pnl=$%.2f",
                        since_ts.isoformat() if since_ts else "None",
                        len(fills), len(unresolved), len(view.excluded),
                        daily_pnl_dollars
                    )
                except Exception as e:
                    logger.warning("[DAILY-LOSS-CALC] Failed to compute from fills: %s", e)
            
            # Update internal daily PnL state only if a live source provided a value;
            # otherwise keep the value recorded by record_pnl()/ledger sync.
            if pnl_source != "legacy":
                self._daily_pnl = daily_pnl_dollars

            # Compute bankroll-aware daily loss limit (percentage of equity)
            # This makes limits scale with bankroll instead of being hardcoded
            daily_loss_limit_usd = self._compute_bankroll_aware_daily_loss_limit()
            
            # Get equity for logging - skip during import time
            equity_usd = 0.0

            # DERIVED daily-loss check: compute kill state from current PnL (not sticky)
            # Auto-resets when PnL recovers or on restart
            # Skip check if daily loss is disabled (drawdown is primary guardrail)
            if self.daily_loss_enabled:
                daily_loss_dollars = -min(daily_pnl_dollars, 0)  # Only count downside
                
                logger.info(
                    "[DAILY-LOSS-CHECK] source=%s pnl=$%.2f loss=$%.2f equity=$%.2f limit=$%.2f",
                    pnl_source, daily_pnl_dollars, daily_loss_dollars, equity_usd, daily_loss_limit_usd
                )
                
                if daily_loss_dollars >= daily_loss_limit_usd:
                    # Set derived kill state (not persisted, auto-resets)
                    self._global_kill = True
                    self._kill_reason = KillSwitchReason.DAILY_LOSS
                    self._kill_details = f"Daily loss ${daily_loss_dollars:.2f} exceeds limit ${daily_loss_limit_usd:.2f} (derived, auto-resets, source={pnl_source})"
                    self._kill_timestamp = self._now()
                    
                    # Track operation mode for metrics
                    operation_mode = os.getenv('MERID_OPERATION_MODE', 'prod').lower()
                    daily_loss_limit_hits_total.labels(mode=operation_mode).inc()
                    
                    logger.warning(
                        "[DAILY-LOSS-KILL] Trading blocked (derived state): source=%s loss=$%.2f limit=$%.2f equity=$%.2f mode=%s",
                        pnl_source, daily_loss_dollars, daily_loss_limit_usd, equity_usd, operation_mode
                    )
                elif self._kill_reason == KillSwitchReason.DAILY_LOSS and not self._manual_emergency_halt:
                    # Auto-reset when PnL recovers (only if not manually halted)
                    if daily_loss_dollars < daily_loss_limit_usd:
                        self._global_kill = False
                        self._kill_reason = None
                        self._kill_details = None
                        self._kill_timestamp = None
                        logger.info(
                            "[DAILY-LOSS-RESET] Auto-resumed: source=%s loss recovered to $%.2f (limit=$%.2f)",
                            pnl_source, daily_loss_dollars, daily_loss_limit_usd
                        )
            
            # PROFILE-DRAWDOWN: Check drawdown halt for kalshi_crypto_15m_v2
            current_drawdown, drawdown_halt, is_halted = get_profile_drawdown_state()
            if is_halted:
                self._trigger_kill_locked(
                    KillSwitchReason.DAILY_LOSS,  # Reuse or add new KillSwitchReason.DRAWDOWN_HALT
                    f"Drawdown halt: {current_drawdown:.2%} >= {drawdown_halt:.2%} (detected in can_trade)",
                )

            # DERIVED position-limit check: compute kill state from current position (not sticky)
            # Auto-resets when position drops below limit (similar to daily loss behavior)
            if self._total_position_value > self.max_position_value:
                self._global_kill = True
                self._kill_reason = KillSwitchReason.POSITION_LIMIT
                self._kill_details = f"Position value ${self._total_position_value:.2f} exceeds limit ${self.max_position_value:.2f} (derived, auto-resets)"
                self._kill_timestamp = self._now()
                logger.warning(
                    "[POSITION-LIMIT-KILL] Trading blocked (derived state): position=$%.2f limit=$%.2f",
                    self._total_position_value, self.max_position_value
                )
            elif self._kill_reason == KillSwitchReason.POSITION_LIMIT and not self._manual_emergency_halt:
                # Auto-reset when position drops below limit (only if not manually halted)
                if self._total_position_value < self.max_position_value:
                    self._global_kill = False
                    self._kill_reason = None
                    self._kill_details = None
                    self._kill_timestamp = None
                    logger.info(
                        "[POSITION-LIMIT-RESET] Auto-resumed: position recovered to $%.2f (limit=$%.2f)",
                        self._total_position_value, self.max_position_value
                    )

            # Financial brakes (2026-11-19): env-gated, OFF by default.  These
            # are the only loss-magnitude entry halts; both are derived and
            # auto-reset like the daily-loss check.  Exits are unaffected —
            # the order router lets exit orders through kill switches.
            _trail_breached = False
            _trail_evaluated = False
            if self._trail_equity_halt_pct > 0:
                _eq = self._read_brake_equity_usd()
                if _eq is not None and _eq > 0:
                    _trail_evaluated = True
                    if self._peak_equity_usd is None or _eq > self._peak_equity_usd:
                        self._peak_equity_usd = _eq
                        self._persist_kill_switch()
                    _dd = 1.0 - (_eq / self._peak_equity_usd)
                    _trail_breached = _dd >= self._trail_equity_halt_pct
                    if _trail_breached and not self._manual_emergency_halt:
                        self._global_kill = True
                        if self._kill_reason in (None, KillSwitchReason.BANKROLL_DRAWDOWN):
                            self._kill_reason = KillSwitchReason.BANKROLL_DRAWDOWN
                            self._kill_details = (
                                f"Trailing equity halt: equity ${_eq:.2f} is {_dd:.1%} below "
                                f"peak ${self._peak_equity_usd:.2f} (limit {self._trail_equity_halt_pct:.1%})"
                            )
                            self._kill_timestamp = self._now()
                        logger.warning(
                            "[TRAILING-EQUITY-KILL] Trading blocked: equity=$%.2f peak=$%.2f dd=%.1f%% limit=%.1f%%",
                            _eq, self._peak_equity_usd, _dd * 100.0, self._trail_equity_halt_pct * 100.0,
                        )
            if (
                self._kill_reason == KillSwitchReason.BANKROLL_DRAWDOWN
                and not self._manual_emergency_halt
                and (not _trail_evaluated or not _trail_breached)
            ):
                self._global_kill = False
                self._kill_reason = None
                self._kill_details = None
                self._kill_timestamp = None
                logger.info("[TRAILING-EQUITY-RESET] Auto-resumed: equity inside halt band or brake disarmed")

            _loss_breached = (
                self._consec_loss_halt > 0
                and self._consecutive_losses >= self._consec_loss_halt
            )
            if _loss_breached and not self._manual_emergency_halt:
                self._global_kill = True
                if self._kill_reason in (None, KillSwitchReason.CONSECUTIVE_LOSS):
                    self._kill_reason = KillSwitchReason.CONSECUTIVE_LOSS
                    self._kill_details = (
                        f"Consecutive-loss halt: {self._consecutive_losses} consecutive losing "
                        f"outcomes >= {self._consec_loss_halt}"
                    )
                    self._kill_timestamp = self._now()
                logger.warning(
                    "[CONSECUTIVE-LOSS-KILL] Trading blocked: %d consecutive losses >= %d",
                    self._consecutive_losses, self._consec_loss_halt,
                )
            if (
                self._kill_reason == KillSwitchReason.CONSECUTIVE_LOSS
                and not self._manual_emergency_halt
                and not _loss_breached
            ):
                self._global_kill = False
                self._kill_reason = None
                self._kill_details = None
                self._kill_timestamp = None
                logger.info("[CONSECUTIVE-LOSS-RESET] Auto-resumed: loss streak below halt threshold or brake disarmed")

            return not self._global_kill
    
    def get_state(self) -> KillSwitchState:
        """Get current kill switch state."""
        return KillSwitchState.TRIGGERED if self._global_kill else KillSwitchState.ACTIVE
    
    def state(self) -> str:
        """Get current state as string."""
        return self.get_state().value
    
    def get_kill_reason(self) -> Optional[str]:
        """Get the reason for kill switch activation, if any."""
        if self._kill_reason:
            return f"{self._kill_reason.value}: {self._kill_details}" if self._kill_details else self._kill_reason.value
        return None
    
    @staticmethod
    def _parse_error_threshold_startup_grace_seconds() -> int:
        """Rolling window after process start where ERROR_THRESHOLD kill may be suppressed.

        ``MERID_ERROR_THRESHOLD_STARTUP_GRACE_SECONDS`` (default 600): 0 disables grace
        (immediate kill at threshold, previous behavior).
        """
        raw = os.getenv("MERID_ERROR_THRESHOLD_STARTUP_GRACE_SECONDS", "600")
        try:
            return max(0, int(raw.strip()))
        except ValueError:
            return 600

    def _in_error_threshold_startup_grace_locked(self) -> bool:
        """Caller must hold ``self._lock``."""
        grace = self._parse_error_threshold_startup_grace_seconds()
        if grace <= 0:
            return False
        if self._error_threshold_execution_warm:
            return False
        return (time.time() - self._process_start_time) < float(grace)

    def mark_execution_warm(self, source: str = "unspecified") -> None:
        """End ERROR_THRESHOLD startup grace early (e.g. first live Kalshi success).

        Idempotent. Safe to call from hot paths.
        """
        with self._lock:
            if self._error_threshold_execution_warm:
                return
            self._error_threshold_execution_warm = True
        logger.info(
            "[risk] ERROR_THRESHOLD startup grace cleared (%s) — steady-state threshold kills enabled",
            source,
        )

    def get_status(self) -> dict:
        """
        Get full risk controller status.
        
        Useful for dashboards and monitoring.
        """
        # BUG-70 fix: get_status should NOT call can_trade() (has side-effect of resetting daily PnL)
        # Instead, read the state directly.
        # All mutable fields must be read inside the lock to avoid TOCTOU races with
        # record_pnl(), record_error(), and trigger_kill() on other threads.
        with self._lock:
            _today = self._today()
            _is_new_day = self._daily_pnl_reset_date != _today
            grace_sec = self._parse_error_threshold_startup_grace_seconds()
            warm = self._error_threshold_execution_warm
            elapsed = time.time() - self._process_start_time
            in_grace = grace_sec > 0 and not warm and elapsed < float(grace_sec)
            grace_remaining = max(0.0, float(grace_sec) - elapsed) if in_grace else 0.0
            err_phase = "startup_grace" if in_grace else "steady"
            # Capture all fields used in the return dict while lock is held.
            _global_kill = self._global_kill
            _state_val = self.get_state().value  # calls _get_state_locked() — safe inside lock
            _kill_reason_val = self._kill_reason.value if self._kill_reason else None
            _kill_details = self._kill_details
            _kill_ts = self._kill_timestamp.isoformat() if self._kill_timestamp else None
            _position_value = self._total_position_value
            
            # Pull daily P&L from fills_ledger (canonical source) instead of self._daily_pnl
            # This fixes the discrepancy where fills_ledger tracked real P&L but
            # risk_controller had stale value because record_pnl() was never called
            _daily_pnl = self._daily_pnl  # fallback default
            _peak_equity = self._peak_equity_usd
            _consec_losses = self._consecutive_losses
            _trail_halt = self._trail_equity_halt_pct
            _consec_halt = self._consec_loss_halt
            try:
                from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
                _ledger = get_fills_ledger()
                _ledger_summary = _ledger.summary()
                _ledger_daily_pnl = _ledger_summary.get("daily_realized_pnl_usd", 0.0)
                # Sync the internal value to match canonical source
                _daily_pnl = float(_ledger_daily_pnl)
                self._daily_pnl = _daily_pnl
            except Exception:
                # If fills_ledger unavailable, use internal value (may be stale)
                pass
            
            _error_count = self._error_count
            _events_count = len(self._events)

        _all_pm_spot = True
        try:
            from merid.prediction.pm_spot_health import get_operator_pm_spot_block

            _all_pm_spot = bool(
                get_operator_pm_spot_block().get("summary", {}).get("all_pm_assets_have_spot", True)
            )
        except Exception:
            _all_pm_spot = False
        return {
            "state": _state_val,
            "can_trade": not _global_kill,
            "daily_pnl_stale": _is_new_day,
            "kill_reason": _kill_reason_val,
            "kill_details": _kill_details,
            "kill_timestamp": _kill_ts,
            "daily_pnl": _daily_pnl,
            "daily_loss_limit": self.daily_loss_limit,
            "daily_loss_enabled": self.daily_loss_enabled,
            "financial_brakes": {
                "trailing_equity_halt_pct": _trail_halt,
                "consecutive_loss_halt": _consec_halt,
                "peak_equity_usd": _peak_equity,
                "consecutive_losses": _consec_losses,
            },
            "daily_pnl_pct": (abs(_daily_pnl) / self.daily_loss_limit * 100) if self.daily_loss_limit > 0 and self.daily_loss_enabled else 0,
            "position_value": _position_value,
            "max_position_value": self.max_position_value,
            "error_count": _error_count,
            "error_threshold": self.error_threshold,
            "error_threshold_phase": err_phase,
            "error_threshold_execution_warm": warm,
            "error_threshold_startup_grace_seconds": grace_sec,
            "error_threshold_grace_seconds_remaining": round(grace_remaining, 1),
            "events_count": _events_count,
            # Data-feed health (orthogonal to ERROR_THRESHOLD) — see pm_spot_health / CRYPTO_15M_MM gate
            "all_pm_assets_have_spot": _all_pm_spot,
        }
    
    # -------------------------------------------------------------------------
    # Kill Switch Triggers
    # -------------------------------------------------------------------------
    
    # T-063: Transient rejection reasons that should NOT count toward circuit breaker.
    _TRANSIENT_REJECTIONS: frozenset[str] = frozenset({
        "rate_limit", "429", "too_many_requests", "api_temporary",
        "timeout", "connection_error", "service_unavailable",
    })

    def record_order_rejection(self, reason: str = "unknown") -> None:
        """T-063: Track consecutive order rejections for auto circuit breaker.

        Transient API errors (rate limits, timeouts) are skipped so a burst of
        429s does not permanently kill the session.
        """
        reason_lower = reason.lower()
        if any(t in reason_lower for t in self._TRANSIENT_REJECTIONS):
            logger.debug(
                "[risk] Transient rejection '%s' skipped — not counted toward circuit breaker",
                reason,
            )
            return
        with self._lock:
            self._consecutive_rejections += 1
            if self._consecutive_rejections >= 5:
                logger.critical(
                    "AUTO CIRCUIT BREAKER: %d consecutive rejections — halting for %.0fs",
                    self._consecutive_rejections, self._auto_halt_cooldown,
                )
                self._auto_halt_until = time.time() + self._auto_halt_cooldown
                self._trigger_kill_locked(
                    KillSwitchReason.CIRCUIT_BREAKER,
                    f"{self._consecutive_rejections} consecutive order rejections (last: {reason})",
                )

    def record_order_success(self) -> None:
        """T-063: Reset consecutive rejection counter on success."""
        with self._lock:
            self._consecutive_rejections = 0

    def is_auto_halted(self) -> bool:
        """T-063: Check if auto-halt cooldown is active."""
        with self._lock:
            if self._auto_halt_until > 0 and time.time() < self._auto_halt_until:
                return True
            if self._auto_halt_until > 0 and time.time() >= self._auto_halt_until:
                self._auto_halt_until = 0.0
                logger.info("Auto-halt cooldown expired — allowing test request")
            return False

    def emergency_stop(self, reason: str = "Manual stop") -> None:
        """
        Trigger global kill switch immediately (sticky, requires explicit reset).
        
        Use for manual intervention or automated safety triggers.
        This sets the manual emergency halt flag which persists across restarts.
        """
        with self._lock:
            if self._global_kill and self._manual_emergency_halt:
                logger.warning(f"[risk] Manual emergency halt already triggered, ignoring: {reason}")
                return
            self._manual_emergency_halt = True  # Set sticky flag
            self._trigger_kill_locked(KillSwitchReason.MANUAL, reason)
        logger.critical(f"[risk] EMERGENCY STOP (manual): {reason}")

    def trigger_rti_feed_stale(self, details: str) -> None:
        """Engage kill when CFB RTI is unavailable or operationally unsafe."""
        with self._lock:
            if self._global_kill:
                return
            self._trigger_kill_locked(KillSwitchReason.RTI_FEED_STALE, details)
        logger.critical("[risk] RTI_FEED_STALE kill: %s", details)

    def trigger_loop_lag_halt(self, lag_ms: float, threshold_ms: float) -> None:
        """Engage kill when event loop latency exceeds critical threshold in live mode.
        
        This is a safety mechanism for infrastructure degradation that could
        cause order execution delays or stale decisions.
        """
        # Loop lag is an observability signal; it must not hard-block trading by default.
        # Keep the hook for operators, but only enable kill behavior if explicitly requested.
        if os.getenv("MERID_LOOP_LAG_KILL_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
            logger.warning(
                "[risk] LOOP_LAG_HALT suppressed (non-blocking): %.1fms > %.1fms",
                lag_ms,
                threshold_ms,
            )
            return
        with self._lock:
            if self._global_kill:
                return
            details = f"Loop lag {lag_ms:.1f}ms exceeded halt threshold {threshold_ms:.1f}ms"
            self._trigger_kill_locked(KillSwitchReason.LOOP_LAG_HALT, details)
        logger.critical("[risk] LOOP_LAG_HALT kill: %.1fms > %.1fms", lag_ms, threshold_ms)

    def trigger_portfolio_integrity(self, issues: str) -> None:
        """Engage kill when portfolio integrity check fails in live mode.

        Cross-system consistency failures (fills vs positions, risk state
        mismatches) indicate potential data corruption or reconciliation
        failures that make trading unsafe.
        """
        with self._lock:
            if self._global_kill:
                return
            self._trigger_kill_locked(KillSwitchReason.PORTFOLIO_INTEGRITY, issues)
        logger.critical("[risk] PORTFOLIO_INTEGRITY kill: %s", issues)

    def trigger_dependency_health(self, details: str) -> None:
        """Engage kill when a critical system dependency is unavailable.

        Use for: swarm consensus down > wall-clock limit, external data feed
        permanently gone, or any structural dependency failure that makes
        producing safe trading decisions impossible.

        Guarded by MERID_DEPENDENCY_HEALTH_KILL_ENABLED (default: false) so
        the kill is opt-in until operators have validated the trigger path in
        their environment.
        """
        if os.getenv("MERID_DEPENDENCY_HEALTH_KILL_ENABLED", "").strip().lower() not in (
            "1", "true", "yes", "on"
        ):
            logger.warning(
                "[risk] DEPENDENCY_HEALTH kill suppressed (set MERID_DEPENDENCY_HEALTH_KILL_ENABLED=true to enable): %s",
                details,
            )
            return
        with self._lock:
            if self._global_kill:
                return
            self._trigger_kill_locked(KillSwitchReason.DEPENDENCY_HEALTH, details)
        logger.critical("[risk] DEPENDENCY_HEALTH kill: %s", details)

    def _trigger_kill(self, reason: KillSwitchReason, details: str) -> None:
        """Acquire lock then trigger kill switch (external callers)."""
        with self._lock:
            self._trigger_kill_locked(reason, details)

    @staticmethod
    def _read_brake_equity_usd() -> Optional[float]:
        """Best-effort synchronous equity read for the financial brakes.

        Returns None when the bankroll cache is unavailable — callers treat
        None as 'cannot evaluate' and skip the brake (bankroll freshness
        gates elsewhere already halt entries on stale equity).
        """
        try:
            from merid.event_venues.kalshi.bankroll_service_v2 import (
                get_equity_for_risk_calc_sync,
            )
            eq = get_equity_for_risk_calc_sync()
            return float(eq) if eq is not None else None
        except Exception:
            return None

    def _trigger_kill_locked(self, reason: KillSwitchReason, details: str) -> None:
        """Internal: trigger kill switch. Caller MUST hold self._lock."""
        old_state = self.get_state()
        
        self._global_kill = True
        self._kill_reason = reason
        self._kill_details = details
        self._kill_timestamp = self._now()
        self._persist_kill_switch()

        # [TRACE] PROTECT_DECISION — kill switch triggered (drawdown/risk halt)
        # P2-1 FIX: Upgraded from info to warning — kill switch is critical
        logger.warning(
            "[TRACE] PROTECT_DECISION | reason=%s | details=%s | daily_pnl=%.2f | daily_limit=%.2f | formulas=%s | audit_spec=%s",
            reason.value if hasattr(reason, 'value') else str(reason),
            details[:100],
            self._daily_pnl,
            self.daily_loss_limit,
            FORMULAS_VERSION,
            AUDIT_SPEC_VERSION,
        )

        event = KillSwitchEvent(
            timestamp=self._kill_timestamp,
            old_state=old_state,
            new_state=KillSwitchState.TRIGGERED,
            reason=reason,
            details=details,
        )
        self._events.append(event)

        # P0 fix: Propagate to all registered agents
        self._propagate_kill_to_agents(event)

        # Record session event
        try:
            from core.session_log import record_event
            record_event(
                category="kill_switch",
                severity="critical",
                title="Kill switch TRIGGERED",
                detail=details,
                hint="Reset via Mode & Safety panel after investigating the trigger cause.",
                metadata={"reason": reason.value if hasattr(reason, 'value') else str(reason)},
            )
        except Exception as _se_exc:
            logger.debug("[risk] kill_switch session log failed: %s", _se_exc)
        
        # Telegram alert — kill switch is the most critical event
        try:
            import asyncio as _aio
            from merid.alerts.webhook_client import tg_send

            def _on_tg_done(_t: _aio.Task) -> None:
                if not _t.cancelled() and _t.exception():
                    # P2-1 FIX: Upgraded from debug to warning — kill switch notifications are critical
                    logger.warning("[risk] kill_switch tg_send failed: %s", _t.exception())

            _loop = _aio.get_running_loop()
            _tg_task = _loop.create_task(
                tg_send(f"\U0001f6a8 [KILL SWITCH] <b>{reason.value.upper()}</b>\n{details}"),
                name="kill-switch-tg",
            )
            _tg_task.add_done_callback(_on_tg_done)
        except RuntimeError:
            logger.debug("[risk] kill_switch Telegram skipped — no running loop")
        except Exception as _tg_exc:
            logger.debug("[risk] kill_switch Telegram failed: %s", _tg_exc)

        # Notify callbacks — copy list first to prevent mutation-during-iteration
        # if another thread unregisters a callback while we're iterating.
        for callback in list(self._callbacks):
            try:
                callback(event)
            except Exception as e:
                logger.error(f"[risk] Callback error: {e}")
    
    def reset(self, operator: str = "system") -> bool:
        """
        Reset kill switch to allow trading.
        
        Requires explicit operator acknowledgment.
        Returns True if reset successful.
        
        Clears manual emergency halt (sticky) but not derived daily loss state
        (which auto-resets when PnL recovers).
        """
        with self._lock:
            if not self._global_kill:
                # Clear stale auto-circuit state so a prior run cannot wedge local
                # checks (e.g. consecutive-rejection counter) while already disarmed.
                self._error_count = 0
                self._weighted_error_count = 0.0
                self._consecutive_rejections = 0
                self._auto_halt_until = 0.0
                self._persist_kill_switch()
                logger.info("[risk] Kill switch not triggered; cleared error/circuit counters")
                return True

            old_reason = self._kill_reason
            old_details = self._kill_details

            self._global_kill = False
            self._manual_emergency_halt = False  # Clear manual halt flag
            self._kill_reason = None
            self._kill_details = None
            self._kill_timestamp = None
            self._persist_kill_switch()

            # Don't reset daily P&L - that persists
            self._error_count = 0
            self._weighted_error_count = 0.0
            # After operator ack, steady-state ERROR_THRESHOLD rules apply (no startup grace).
            self._error_threshold_execution_warm = True
            # L1 fix: reset consecutive rejections so circuit breaker
            # doesn't immediately re-trigger after operator reset.
            self._consecutive_rejections = 0

            # P2-5 FIX: Force drawdown recovery check on kill switch reset.
            # This ensures sizing is restored if capital recovered, regardless of kill reason.
            try:
                from merid.risk.capital_engine import get_capital_engine
                _engine = get_capital_engine()
                for _asset in ["BTC", "ETH", "SOL", "XRP", "DOGE"]:
                    _engine.check_drawdown_recovery(_asset)
            except Exception as _rec_exc:
                logger.debug("[risk] drawdown recovery check on reset skipped: %s", _rec_exc)

            event = KillSwitchEvent(
                timestamp=self._now(),
                old_state=KillSwitchState.TRIGGERED,
                new_state=KillSwitchState.ACTIVE,
                reason=KillSwitchReason.MANUAL,
                details=f"Reset by {operator} (was: {old_reason} - {old_details})",
            )
            self._events.append(event)

        # Record session event
        try:
            from core.session_log import record_event
            record_event(
                category="kill_switch",
                severity="info",
                title="Kill switch RESET",
                detail=f"Reset by {operator} (was: {old_reason} - {old_details})",
                hint="Monitor for recurrence. If the trigger was automatic, check risk thresholds.",
                metadata={"operator": operator},
            )
        except Exception as _se_exc:
            # P2-1 FIX: Upgraded from debug to error — session logging is critical for audit trail
            logger.error("[risk] kill_switch reset session log failed: %s", _se_exc)
        
        logger.warning(f"[risk] Kill switch RESET by {operator}")
        return True
    
    # -------------------------------------------------------------------------
    # P&L Tracking
    # -------------------------------------------------------------------------
    
    def _validate_fills_ledger_data(self, summary: dict) -> tuple[bool, str]:
        """
        Validate fills_ledger data for structurally inconsistent state.

        Returns: (is_valid, warning_message).  Zero fills with non-zero PnL is
        treated as ledger corruption; real loss magnitudes are never rejected
        merely because they resemble a test fixture.
        """
        daily_pnl = float(summary.get("daily_realized_pnl_usd", 0.0))
        total_fills = int(summary.get("total_fills", 0))

        # Detect stale data: non-zero PnL but no fills (ledger corruption)
        # NOTE: "zero fills AND zero PnL" is VALID (fresh start), not stale data.
        if abs(daily_pnl) > 0 and total_fills == 0:
            return False, f"STALE DATA: Non-zero PnL ${daily_pnl:.2f} but zero fills — ledger may be corrupted"

        return True, ""

    def record_pnl(
        self,
        pnl: float,
        event_key: Optional[str] = None,
        episode_key: Optional[str] = None,
        terminal: bool = False,
    ) -> bool:
        """
        Record P&L from a realized outcome.

        ``event_key`` is an optional durable idempotency key (fill id or
        settlement market key).  Poller replay after restart must not advance
        the consecutive-loss streak twice for the same economic outcome.

        When ``episode_key`` is supplied, partial exits accumulate into one
        market-level economic episode and the consecutive-loss streak updates
        only when ``terminal`` is true.  This prevents a partial loss followed
        by a partial win from masquerading as one loss plus one win (or as two
        independent losses) when the position was a single trade.

        Automatically triggers daily loss kill if limit exceeded.
        Returns True if trading can continue, False if killed.
        """
        with self._lock:
            if event_key:
                _event_key = str(event_key)
                if _event_key in self._processed_pnl_event_key_set:
                    logger.info(
                        "[risk] duplicate realized-PnL event ignored: key=%s pnl=%.4f",
                        _event_key,
                        pnl,
                    )
                    return not self._global_kill
            else:
                _event_key = ""

            _episode_key = str(episode_key) if episode_key else ""
            _terminal_key = f"episode-terminal:{_episode_key}" if (_episode_key and terminal) else ""
            if _terminal_key and _terminal_key in self._processed_pnl_event_key_set:
                logger.info(
                    "[risk] duplicate terminal realized-PnL episode ignored: episode=%s key=%s pnl=%.4f",
                    _episode_key,
                    _event_key,
                    pnl,
                )
                return not self._global_kill

            # Accumulate the reported PnL; can_trade() reconciles with
            # fills_ledger using the canonical source on its next check.
            # We only read the ledger here to detect stale/corrupted data
            # that would poison the running daily PnL total.
            try:
                from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
                _ledger = get_fills_ledger()
                _s = _ledger.summary()

                # Validate fills_ledger data to detect stale/test data pollution
                is_valid, warning = self._validate_fills_ledger_data(_s)
                if not is_valid:
                    logger.warning(f"[VALIDATION] Rejecting fills_ledger data: {warning}")
                    # CRITICAL FIX: Reset to 0 when stale data detected, then add new PnL
                    if self._daily_pnl != 0.0:
                        logger.warning(f"[VALIDATION] Resetting corrupted daily_pnl from {self._daily_pnl:.2f} to 0.0 before recording new PnL")
                        self._daily_pnl = 0.0
                elif warning:
                    logger.info(f"[VALIDATION] {warning}")
            except Exception:
                pass
            self._daily_pnl += pnl

            # Financial brake: track consecutive losing economic outcomes.  The
            # streak is cheap state; persisted only while the brake is armed so
            # a disarmed system pays no extra disk writes per settlement.
            _prev_streak = self._consecutive_losses
            _episode_state_changed = False
            if _episode_key:
                _episode_pnl = float(self._episode_realized_pnl_usd.get(_episode_key, 0.0)) + float(pnl)
                if terminal:
                    self._episode_realized_pnl_usd.pop(_episode_key, None)
                    if _episode_pnl < 0:
                        self._consecutive_losses += 1
                    elif _episode_pnl > 0:
                        self._consecutive_losses = 0
                else:
                    self._episode_realized_pnl_usd[_episode_key] = _episode_pnl
                    while len(self._episode_realized_pnl_usd) > 100:
                        self._episode_realized_pnl_usd.pop(next(iter(self._episode_realized_pnl_usd)))
                _episode_state_changed = True
            elif pnl < 0:
                self._consecutive_losses += 1
            elif pnl > 0:
                self._consecutive_losses = 0

            _event_key_added = False
            _keys_to_add = []
            if _event_key:
                _keys_to_add.append(_event_key)
            if _terminal_key and _terminal_key != _event_key:
                _keys_to_add.append(_terminal_key)
            for _key in _keys_to_add:
                self._processed_pnl_event_keys.append(_key)
                self._processed_pnl_event_key_set.add(_key)
                _event_key_added = True
            if len(self._processed_pnl_event_keys) > 1000:
                _overflow = len(self._processed_pnl_event_keys) - 1000
                for _old_key in self._processed_pnl_event_keys[:_overflow]:
                    self._processed_pnl_event_key_set.discard(_old_key)
                del self._processed_pnl_event_keys[:_overflow]

            if self._consec_loss_halt > 0 and (
                self._consecutive_losses != _prev_streak or _event_key_added or _episode_state_changed
            ):
                self._persist_kill_switch()
            if (
                self.daily_loss_enabled
                and self._daily_pnl < 0
                and abs(self._daily_pnl) >= self.daily_loss_limit
            ):
                self._trigger_kill_locked(
                    KillSwitchReason.DAILY_LOSS,
                    f"Daily loss ${abs(self._daily_pnl):.2f} exceeds limit ${self.daily_loss_limit:.2f}"
                )
                logger.critical(
                    f"[risk] DAILY LOSS KILL: ${abs(self._daily_pnl):.2f} >= ${self.daily_loss_limit:.2f}"
                )
                return False
            return True
    
    
    # -------------------------------------------------------------------------
    # Error Tracking (Legacy - counts all errors equally)
    # -------------------------------------------------------------------------

    def record_error(self, error_hint: str = "") -> bool:
        """
        Record an error occurrence for observability only.

        PRODUCTION FIX: Error counts NEVER trigger kill switches. This method
        only logs errors for metrics and debugging. Only risk/drawdown violations
        and manual kills can halt trading.

        If error_hint is provided, the error classification system is used
        to determine the appropriate log level. Budget-exempt errors are logged
        at lower severity.

        For full classified error tracking with deduplication, use
        record_error_classified() instead.

        Returns True always (trading can continue - errors never kill).
        """
        # Check if we should use classification based on error hint
        if error_hint:
            try:
                from merid.risk.error_classification import (
                    classify_error,
                    ErrorSeverity,
                    _BUDGET_EXEMPT_CLASSES,
                )

                classification = classify_error(error_hint, context="legacy_record_error")

                # If error is budget-exempt, log at appropriate level but don't count
                if classification.error_class in _BUDGET_EXEMPT_CLASSES:
                    if classification.severity == ErrorSeverity.CRITICAL:
                        logger.debug(
                            "[risk] record_error: %s classified as %s (budget-exempt, not counted)",
                            error_hint,
                            classification.error_class.value,
                        )
                    else:
                        logger.debug(
                            "[risk] record_error: %s classified as %s (budget-exempt)",
                            error_hint,
                            classification.error_class.value,
                        )
                    # Still return True (trading can continue) without incrementing counter
                    return True

                # Error counts toward budget - fall through to normal counting
                logger.debug(
                    "[risk] record_error: %s classified as %s (counts toward budget)",
                    error_hint,
                    classification.error_class.value,
                )
            except Exception as _exc:
                # If classification fails, fall through to legacy behavior
                logger.debug("[risk] record_error: classification failed for %s: %s", error_hint, _exc)

        # PRODUCTION FIX: Error counting is DISABLED - errors never trigger kill switches
        # Only risk/drawdown violations and manual kills can halt trading
        logger.debug(
            "[risk] record_error: error from %s - NOT counting toward threshold (error-count kills disabled)",
            error_hint or "unknown"
        )
        return True

    # -------------------------------------------------------------------------
    # Classified Error Tracking (P0 Audit Fix)
    # -------------------------------------------------------------------------

    def record_error_classified(
        self,
        error_code: str,
        context: Optional[str] = None,
        details: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Record a classified error for observability only.
        
        PRODUCTION FIX: Error counts NEVER trigger kill switches. This method
        tracks errors for metrics, logging, and dashboards only. Only 
        risk/drawdown violations and manual kills can halt trading.
        
        Error classification is used for:
        - Appropriate log levels (CRITICAL->error, HIGH->warning, etc.)
        - Deduplication within time windows
        - Metrics and dashboard visibility
        
        Args:
            error_code: Error code string (e.g., "auth_failed", "gate_blocked")
            context: Optional context for dedup (e.g., "kalshi_api", "btc_15m")
            details: Human-readable details for logging
            
        Returns:
            (can_trade, metadata_dict) — can_trade is always True
        """
        from merid.risk.error_classification import (
            should_count_error,
            ErrorClassification,
            ErrorClass,
            compute_kill_tier,
            KillSwitchTier,
        )
        
        # Classify and check dedup
        should_count, classification = should_count_error(error_code, context)
        
        # Build structured log entry
        # counts_toward_budget = whether this error CLASS counts toward budget (CRITICAL/HIGH)
        # dedup_filtered = whether this specific occurrence was filtered
        log_data = {
            "error_class": classification.error_class.value,
            "severity": classification.severity.value,
            "counts_toward_budget": classification.counts_toward_budget,
            "context": context,
            "dedup_filtered": not should_count,
            "is_transient": classification.is_transient,
        }
        
        # Log with appropriate level
        log_msg = f"[{classification.error_class.value}] {details or classification.description}"
        if classification.is_critical:
            if should_count:
                logger.error(f"[risk] {log_msg} [BUDGET+]")
            else:
                logger.warning(f"[risk] {log_msg} [DEDUP]")
        elif classification.severity.value == "high":
            logger.warning(f"[risk] {log_msg}")
        else:
            logger.info(f"[risk] {log_msg} [BUDGET-EXEMPT]")
        
        with self._lock:
            # PRODUCTION FIX: Track errors for observability only - NEVER trigger kills
            # Only risk/drawdown violations and manual kills can halt trading
            now = time.time()
            if now - self._error_window_start > 3600:
                self._error_count = 0
                self._weighted_error_count = 0.0
                self._error_window_start = now
            
            # Track for observability/metrics only (no kill switch triggering)
            if classification.counts_toward_budget and should_count:
                weighted_increment = classification.severity_weight
                self._weighted_error_count += weighted_increment
                self._error_count += 1
                log_data["weighted_increment"] = weighted_increment
                log_data["weighted_total"] = self._weighted_error_count
            
            # Log tier for observability but DO NOT act on it
            tier, pct = self._check_error_tier_locked()
            log_data["tier"] = tier.value
            log_data["pct_of_threshold"] = round(pct * 100, 1)
            
            # CRITICAL: Error counts can NEVER trigger kill switches
            # Only risk/drawdown/manual kills are allowed
            return True, log_data

    def _check_error_tier_locked(self) -> Tuple[Any, float]:
        """Check current error tier. Caller must hold self._lock."""
        from merid.risk.error_classification import compute_kill_tier, KillSwitchTier
        
        # Use weighted count if available, else integer count
        error_count = getattr(self, '_weighted_error_count', float(self._error_count))
        return compute_kill_tier(error_count, self.error_threshold)

    def _handle_triggered_escalation_locked(
        self,
        log_data: Dict[str, Any],
    ) -> Tuple[bool, Dict[str, Any]]:
        """Handle escalation to TRIGGERED tier. Caller must hold self._lock."""
        from merid.risk.error_classification import check_multi_signal_condition
        
        # Per audit: TRIGGERED requires either:
        # 1. Error count >= threshold AND multi-signal condition, OR
        # 2. Error count >= threshold AND runaway condition
        
        # For simplicity, we consider multi-signal as:
        # - Multiple error classes seen, OR
        # - Very rapid error accumulation (runaway)
        
        # Check if kill is disabled
        _kill_disabled = os.getenv("MERID_ERROR_THRESHOLD_KILL_ENABLED", "true").strip().lower() in (
            "0", "false", "no", "off",
        )
        if _kill_disabled:
            details = f"{self._error_count} errors exceeds threshold {self.error_threshold}"
            _live = os.getenv("MERID_TRADE_MODE", "").lower() == "live"
            if _live:
                logger.critical(
                    "[risk] EMERGENCY STOP: ERROR_THRESHOLD (metric=errors/hr, count=%d, threshold=%d, top_classes=[%s]) — SUPPRESSED IN LIVE",
                    self._error_count,
                    self.error_threshold,
                    log_data.get("error_class", "unknown"),
                )
            return True, {**log_data, "kill_suppressed": True}
        
        # Check startup grace
        if self._in_error_threshold_startup_grace_locked():
            g = float(self._parse_error_threshold_startup_grace_seconds())
            left = max(0.0, g - (time.time() - self._process_start_time))
            logger.critical(
                "[risk] EMERGENCY STOP: ERROR_THRESHOLD (metric=errors/hr, count=%d, threshold=%d) — suppressed (startup grace %.0fs)",
                self._error_count,
                self.error_threshold,
                left,
            )
            return True, {**log_data, "kill_suppressed_grace": True, "grace_left": left}
        
        # TRIGGER the kill switch with structured reason
        details = (
            f"ERROR_THRESHOLD (metric=errors/hr, count={self._error_count}, "
            f"threshold={self.error_threshold}, top_classes=[{log_data.get('error_class', 'unknown')}])"
        )
        self._trigger_kill_locked(KillSwitchReason.ERROR_THRESHOLD, details)
        logger.critical(
            "[risk] EMERGENCY STOP: %s",
            details,
        )
        return False, {**log_data, "kill_triggered": True}

    def get_error_budget_status(self) -> Dict[str, Any]:
        """Get current error budget status for operator visibility."""
        from merid.risk.error_classification import compute_kill_tier, get_dedup_tracker
        
        with self._lock:
            error_count = getattr(self, '_weighted_error_count', float(self._error_count))
            tier, pct = compute_kill_tier(error_count, self.error_threshold)
            
            return {
                "tier": tier.value,
                "error_count": self._error_count,
                "weighted_error_count": round(error_count, 2),
                "threshold": self.error_threshold,
                "pct_of_threshold": round(pct * 100, 1),
                "window_start": self._error_window_start,
                "window_remaining_sec": max(0, 3600 - (time.time() - self._error_window_start)),
                "dedup_stats": get_dedup_tracker().get_stats(),
            }
    
    # -------------------------------------------------------------------------
    # Callbacks
    # -------------------------------------------------------------------------
    
    def update_position_value(self, total_value: float) -> bool:
        """Update total position value. Triggers kill if limit exceeded."""
        with self._lock:
            self._total_position_value = total_value
            if total_value > self.max_position_value:
                self._trigger_kill_locked(
                    KillSwitchReason.POSITION_LIMIT,
                    f"Position value ${total_value:.2f} exceeds limit ${self.max_position_value:.2f}"
                )
                logger.critical(
                    f"[risk] POSITION LIMIT KILL: ${total_value:.2f} > ${self.max_position_value:.2f}"
                )
                return False
            return True

    def reset_daily_counters(self) -> None:
        """Zero transient PnL / error counters for a fresh start.

        Kill-switch state (_global_kill, _kill_reason, etc.) is
        deliberately **preserved** so a reset cannot silently
        re-enable trading.
        """
        with self._lock:
            self._daily_pnl = 0.0
            self._daily_pnl_reset_date = self._today()
            self._total_position_value = 0.0
            self._error_count = 0
            self._weighted_error_count = 0.0
            self._error_window_start = time.time()
            self._events.clear()
        logger.info("[risk] Daily counters reset (kill-switch state preserved)")

    def on_kill(self, callback: Callable[[KillSwitchEvent], None]) -> None:
        """Register callback for kill switch events."""
        self._callbacks.append(callback)
    
    # P0 fix: Distributed kill switch propagation methods
    def register_agent_kill_handler(
        self, agent_id: str, handler: Callable[[KillSwitchEvent], None]
    ) -> None:
        """Register an agent to receive kill switch events.
        
        When the global kill switch triggers, all registered agents
        will be notified via their handler callback.
        """
        with self._lock:
            self._agent_kill_handlers[agent_id] = handler
            logger.info("[risk] Agent %s registered for kill switch propagation", agent_id)
    
    def unregister_agent_kill_handler(self, agent_id: str) -> None:
        """Unregister an agent from kill switch propagation."""
        with self._lock:
            self._agent_kill_handlers.pop(agent_id, None)
    
    def _propagate_kill_to_agents(self, event: KillSwitchEvent) -> None:
        """Propagate kill switch event to all registered agents.
        
        Caller MUST hold self._lock before calling this method.
        """
        # Copy handlers list while holding lock, then release before calling
        handlers = list(self._agent_kill_handlers.items())
        
        for agent_id, handler in handlers:
            try:
                handler(event)
                logger.debug("[risk] Kill switch propagated to agent %s", agent_id)
            except Exception as _exc:
                logger.warning("[risk] Failed to propagate kill to agent %s: %s", agent_id, _exc)
    
    def get_events(self, limit: int = 10) -> List[KillSwitchEvent]:
        """Get recent kill switch events."""
        return self._events[-limit:]
    
    # -------------------------------------------------------------------------
    # P0 Fix: Per-Agent Circuit Breaker Methods
    # -------------------------------------------------------------------------
    
    def record_agent_failure(self, agent_id: str, reason: str = "unknown") -> bool:
        """Record a failure for an agent and check if circuit should open.
        
        Returns True if agent can continue, False if circuit is now open.
        """
        with self._lock:
            now = time.time()
            
            if agent_id not in self._agent_circuit_states:
                self._agent_circuit_states[agent_id] = {
                    "failures": 0,
                    "last_failure": 0.0,
                    "opened_at": None,
                    "reasons": [],
                }
            
            state = self._agent_circuit_states[agent_id]
            
            # Check if circuit is currently open
            if state["opened_at"] is not None:
                elapsed = now - state["opened_at"]
                if elapsed < self._agent_circuit_cooldown:
                    # Circuit still open
                    return False
                else:
                    # Cooldown expired, reset circuit
                    state["opened_at"] = None
                    state["failures"] = 0
                    state["reasons"] = []
                    logger.info("[risk] Agent %s circuit breaker cooldown expired - resetting", agent_id)
            
            # Record failure
            state["failures"] += 1
            state["last_failure"] = now
            state["reasons"].append(reason)
            
            # Check if threshold reached
            if state["failures"] >= self._agent_circuit_threshold:
                state["opened_at"] = now
                logger.critical(
                    "[risk] Agent %s CIRCUIT BREAKER OPENED after %d failures",
                    agent_id, state["failures"]
                )
                # Notify via Telegram
                try:
                    import asyncio as _aio
                    from merid.alerts.webhook_client import tg_send
                    _loop = _aio.get_running_loop()
                    _loop.create_task(
                        tg_send(f"⚡ [AGENT CB] <b>{agent_id}</b> circuit opened after {state['failures']} failures")
                    )
                except Exception:
                    pass
                return False
            
            return True
    
    def record_agent_success(self, agent_id: str) -> None:
        """Record a success for an agent, resetting failure count."""
        with self._lock:
            if agent_id in self._agent_circuit_states:
                state = self._agent_circuit_states[agent_id]
                if state["failures"] > 0:
                    logger.debug("[risk] Agent %s success - resetting failure count", agent_id)
                state["failures"] = 0
                state["reasons"] = []
    
    def is_agent_circuit_open(self, agent_id: str) -> bool:
        """Check if an agent's circuit breaker is currently open."""
        with self._lock:
            if agent_id not in self._agent_circuit_states:
                return False
            
            state = self._agent_circuit_states[agent_id]
            if state["opened_at"] is None:
                return False
            
            # Check if cooldown has expired
            now = time.time()
            elapsed = now - state["opened_at"]
            if elapsed >= self._agent_circuit_cooldown:
                # Auto-reset
                state["opened_at"] = None
                state["failures"] = 0
                state["reasons"] = []
                return False
            
            return True
    
    def get_agent_circuit_status(self, agent_id: str) -> Dict[str, Any]:
        """Get circuit breaker status for an agent."""
        with self._lock:
            state = self._agent_circuit_states.get(agent_id, {
                "failures": 0,
                "last_failure": 0.0,
                "opened_at": None,
                "reasons": [],
            })
            
            is_open = state["opened_at"] is not None and (
                time.time() - state["opened_at"] < self._agent_circuit_cooldown
            )
            
            remaining = 0.0
            if is_open:
                remaining = self._agent_circuit_cooldown - (time.time() - state["opened_at"])
            
            return {
                "agent_id": agent_id,
                "circuit_open": is_open,
                "failures": state["failures"],
                "threshold": self._agent_circuit_threshold,
                "cooldown_remaining_s": max(0.0, remaining),
                "last_failure_ago_s": time.time() - state["last_failure"] if state["last_failure"] > 0 else None,
            }
    
    def reset_agent_circuit(self, agent_id: str, operator: str = "system") -> bool:
        """Manually reset an agent's circuit breaker."""
        with self._lock:
            if agent_id in self._agent_circuit_states:
                state = self._agent_circuit_states[agent_id]
                was_open = state["opened_at"] is not None
                state["opened_at"] = None
                state["failures"] = 0
                state["reasons"] = []
                if was_open:
                    logger.warning("[risk] Agent %s circuit breaker manually reset by %s", agent_id, operator)
                    return True
            return False

    def halt_strategy(self, strategy_id: str, reason: str = "Strategy halted") -> bool:
        """
        Halt a specific strategy while keeping global trading active.
        
        Used for per-strategy kill on sanity violations, preventing
        further orders from a compromised strategy without affecting
        other strategies.
        
        Args:
            strategy_id: The strategy/agent identifier to halt
            reason: Human-readable reason for the halt
            
        Returns:
            True if strategy was newly halted, False if already halted
        """
        with self._lock:
            # Use agent circuit states for per-strategy halting
            state = self._agent_circuit_states.get(strategy_id, {
                "failures": 0,
                "last_failure": 0.0,
                "opened_at": None,
                "reasons": [],
            })
            
            # Check if already halted
            if state["opened_at"] is not None:
                return False
            
            # Open the circuit for this strategy
            state["opened_at"] = time.time()
            state["failures"] = 999  # Force open
            state["reasons"].append(f"HALT: {reason}")
            self._agent_circuit_states[strategy_id] = state
            
            logger.critical(
                "[risk] STRATEGY HALT: strategy=%s reason=%s — "
                "strategy will be blocked for %.0fs",
                strategy_id, reason, self._agent_circuit_cooldown
            )
            return True


def invalidate_promotion_cache(event: KillSwitchEvent) -> None:
    """P-1: Clear promotion report cache when kill switch triggers.

    Prevents stale promotion eligibility from being used after a kill switch
    event that may have been caused by a gauntlet failure.
    """
    try:
        from merid.execution_guard import get_execution_guard
        guard = get_execution_guard()
        # Reset promotion eligibility to force re-check
        guard._promotion_eligible_domains = None
        guard._promotion_blocked_agents = None
        guard._promotion_report_ts = 0.0
        logger.info("[risk] Promotion cache invalidated due to kill switch: %s", event.reason)
    except Exception as exc:
        logger.debug("[risk] Failed to invalidate promotion cache: %s", exc)


# Global singleton instance with cache invalidation callback
risk_controller = RiskController()
risk_controller.on_kill(invalidate_promotion_cache)


def can_trade() -> bool:
    """Convenience function to check if trading is allowed."""
    return risk_controller.can_trade()


def emergency_stop(reason: str = "Manual stop") -> None:
    """Convenience function for emergency stop."""
    risk_controller.emergency_stop(reason)


def get_risk_status() -> dict:
    """Convenience function to get risk status."""
    return risk_controller.get_status()
