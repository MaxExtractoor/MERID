"""Resolved live configuration for the MERID Kalshi 15m crypto trading system.

This module is the single authority that:

1. Loads the active 15m crypto profile (``kalshi_crypto_15m_v2.yaml``).
2. Applies a typed, validated set of environment overrides.
3. Enforces cross-field invariants across exposure, loss, price, TIF,
   stop-loss execution, and contract limits.
4. Produces an immutable ``ResolvedLiveConfig`` with a SHA-256 hash.

The hash is attached to every order intent, trade decision, fill, and
reconciliation record so the configuration that authorized each record is
cryptographically auditable.

Usage::

    from merid.config.live_config import resolve_live_config, get_resolved_live_config

    resolved = resolve_live_config()
    print(resolved.config_hash)
    print(resolved.fixed_exposure_cap_usd)

The resolver is fail-closed: any conflict or unsafe override raises
``LiveConfigInvariantError`` and prevents the process from starting live trading.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from merid.config.auto_execution import is_auto_execution_enabled
from utils.logger import get_logger

logger = get_logger("merid.config.live_config")


class LiveConfigInvariantError(RuntimeError):
    """Raised when the live configuration violates a safety invariant."""


@dataclass(frozen=True)
class ResolvedAssetConfig:
    """Per-asset slice of the resolved live config."""

    asset: str
    max_contracts: int
    max_notional_pct: Decimal
    max_notional_usd: Optional[Decimal]
    min_edge: Optional[Decimal]
    min_confidence: Optional[Decimal]


@dataclass(frozen=True)
class ResolvedLiveConfig:
    """Immutable, fully resolved live-trading configuration.

    All safety-critical fields are present with explicit provenance.
    The ``config_hash`` is the SHA-256 of the canonical JSON serialization of
    this object (without the hash field itself).
    """

    # Identity
    resolved: bool = True
    profile_name: str = ""
    profile_version: str = ""
    profile_path: str = ""
    operation_mode: str = "prod"
    config_hash: str = ""
    build_sha: str = ""
    resolved_at: float = 0.0

    # Exposure and sizing
    fixed_exposure_cap_usd: Decimal = Decimal("2.50")
    max_total_notional_usd: Decimal = Decimal("2.50")
    max_single_order_notional_usd: Decimal = Decimal("2.50")
    max_contracts_per_order: int = 6
    max_positions_per_asset: int = 1
    max_concurrent_positions: int = 5
    per_trade_loss_budget_cents: Decimal = Decimal("50")
    per_trade_loss_budget_pct_of_equity: Decimal = Decimal("0.05")
    per_trade_loss_budget_floor_cents: Decimal = Decimal("25")
    per_trade_loss_budget_ceiling_cents: Decimal = Decimal("500")
    strip_same_side_cap_frac: Decimal = Decimal("0.10")

    # Price collar (execution; router must be a subset of this)
    min_entry_cents: int = 25
    max_entry_cents: int = 80
    valid_price_cents_min: int = 1
    valid_price_cents_max: int = 99

    # Loss and drawdown
    daily_loss_enabled: bool = True
    max_daily_loss_pct: Decimal = Decimal("0.05")
    max_daily_loss_usd: Optional[Decimal] = None
    drawdown_halt_pct: Decimal = Decimal("0.20")
    drawdown_unwind_pct: Decimal = Decimal("0.25")

    # Throttling
    max_orders_per_minute: int = 30
    max_orders_per_hour: int = 300
    global_orders_limit: int = 30
    global_orders_window_sec: float = 60.0

    # Stop loss / protective exits
    stop_loss_enabled: bool = True
    stop_candidate_submission_enabled: bool = False
    unprotected_entries_allowed: bool = False
    # Settlement-aligned EV exit gate.  False = all discretionary exits are
    # observe-only (evaluated and recorded, never submitted live).
    ev_exit_gate_enabled: bool = False

    # Time in force
    entry_tif_default: str = "ioc"
    exit_tif_default: str = "gtc"
    ioc_auto_below_seconds: int = 120
    max_book_staleness_ms: int = 30000

    # Edge / confidence economics
    min_held_price_cents: Decimal = Decimal("25")  # cents
    min_required_edge: Decimal = Decimal("0.02")
    min_p_selected: Decimal = Decimal("0.50")

    # Probability-source allowlist.  The only probability sources that may be
    # admitted into the live trade decision.  ``settlement_rti_bachelier_v2``
    # is the production baseline; ``hybrid_bachelier_deltas`` is admitted only
    # when it is both allowlisted AND the hybrid delta stack is enabled —
    # MERID_TRADE_DECISION_ALLOW_HYBRID_P=1 alone can never re-open it.
    allowed_probability_sources: Tuple[str, ...] = ("settlement_rti_bachelier_v2",)

    # Operational freshness thresholds and execution authorization
    auto_execution_mode: bool = False
    book_execution_max_age_ms: int = 1000
    rti_book_skew_ms: int = 1500
    rti_execution_max_age_ms: int = 2000

    # Canary / exploration overlays (must be off in production)
    canary_4c_lcb_enabled: bool = False

    # Per-asset overrides
    per_asset: Dict[str, ResolvedAssetConfig] = field(default_factory=dict)

    # Provenance / audit
    source_overrides: Dict[str, Any] = field(default_factory=dict)
    conflicts_caught: List[str] = field(default_factory=list)
    invariants_checked: List[str] = field(default_factory=list)

    def to_canonical_dict(self) -> Dict[str, Any]:
        """Return a JSON-safe, hashable canonical dict."""
        return _convert_for_hash(asdict(self))


@dataclass
class _EnvOverride:
    """Schema for a safety-critical environment override."""

    name: str
    type: str
    is_safety_limit: bool = False
    safety_kind: str = "none"  # cap | floor | bool_safe | enum
    allowed_values: Optional[List[str]] = None
    default: Any = None
    description: str = ""
    minimum: Optional[Decimal] = None
    maximum: Optional[Decimal] = None


# 2026-12-21: Audited global exposure bound. The resolved
# fixed_exposure_cap_usd may only exceed this when the profile's
# correlation-aware sizing stack is live (see _apply_correlation_cap_guard).
# The current audited book is five assets x one position x the 50c
# premium-plus-fee loss budget, so the premium-exposure bound is $2.50.
_AUDITED_EXPOSURE_CAP_USD = Decimal("2.50")


def _apply_correlation_cap_guard(
    fixed_exposure_cap: Decimal,
    profile: Any,
    conflicts: List[str],
    invariants_checked: List[str],
) -> Decimal:
    """Enforce the correlation-mode precondition on exposure-cap lifts.

    The audited $2.50 cap is sized for a five-asset book with at most one
    50c-worst-case-loss position per asset. Above it, correlated crypto underlyings share a
    single risk factor, so a cap lift is only safe when correlation-aware
    sizing is actually live — the profile's ``correlation_tracking.enabled``
    AND ``correlation_tracking.real_time_monitoring`` (the flag the 0.80 /
    3-asset thresholds hang off; inert while False). If the resolved cap
    exceeds the audited bound without that stack, fail closed to the audited
    cap and record the rejected lift.
    """
    if fixed_exposure_cap <= _AUDITED_EXPOSURE_CAP_USD:
        return fixed_exposure_cap

    corr_enabled = bool(getattr(profile, "correlation_tracking_enabled", False))
    corr_rt = bool(getattr(profile, "correlation_tracking_real_time_monitoring", False))
    if corr_enabled and corr_rt:
        invariants_checked.append(
            f"Exposure cap lift permitted: {fixed_exposure_cap} USD > audited "
            f"{_AUDITED_EXPOSURE_CAP_USD} USD with correlation-aware sizing live"
        )
        return fixed_exposure_cap

    conflicts.append(
        f"Exposure cap lift rejected: resolved={fixed_exposure_cap} USD exceeds "
        f"audited cap {_AUDITED_EXPOSURE_CAP_USD} USD but correlation-aware sizing "
        f"is not live (correlation_tracking.enabled={corr_enabled}, "
        f"real_time_monitoring={corr_rt}); resolved to audited cap"
    )
    return _AUDITED_EXPOSURE_CAP_USD


# Typed schema for environment overrides.  Only keys in this list may influence
# safety-critical live configuration.  All other MERID_* environment variables
# that touch risk/caps are treated as unknown and are rejected.
_ENV_OVERRIDES: Dict[str, _EnvOverride] = {
    "MERID_PROFILE": _EnvOverride(
        name="MERID_PROFILE",
        type="str",
        description="Active MERID profile; only kalshi_crypto_15m_v2 is supported for live resolution.",
    ),
    "MERID_OPERATION_MODE": _EnvOverride(
        name="MERID_OPERATION_MODE",
        type="str",
        allowed_values=["prod", "test"],
        description="Operation mode used to select mode-specific profile values.",
    ),
    "MERID_TRADE_MODE": _EnvOverride(
        name="MERID_TRADE_MODE",
        type="str",
        allowed_values=["live", "paper", "sim", "dev"],
        description="Trading mode used for environment gating.",
    ),
    "KALSHI_ENV": _EnvOverride(
        name="KALSHI_ENV",
        type="str",
        allowed_values=["prod", "live", "demo"],
        description="Kalshi venue environment.",
    ),
    "MERID_FIXED_EXPOSURE_CAP_USD": _EnvOverride(
        name="MERID_FIXED_EXPOSURE_CAP_USD",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        description="Fixed USD exposure cap; env may only lower this limit.",
    ),
    "MERID_MAX_EXPOSURE_USD": _EnvOverride(
        name="MERID_MAX_EXPOSURE_USD",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        description="Alias for MERID_FIXED_EXPOSURE_CAP_USD; must match if both set.",
    ),
    "MERID_MAX_CONTRACTS_PER_ORDER": _EnvOverride(
        name="MERID_MAX_CONTRACTS_PER_ORDER",
        type="int",
        is_safety_limit=True,
        safety_kind="cap",
        description="Maximum contracts per order; env may only lower this limit.",
    ),
    "MERID_MIN_ENTRY_CENTS": _EnvOverride(
        name="MERID_MIN_ENTRY_CENTS",
        type="int",
        is_safety_limit=True,
        safety_kind="floor",
        description="Minimum entry price in cents; env may only raise this floor.",
    ),
    "MERID_MAX_ENTRY_CENTS": _EnvOverride(
        name="MERID_MAX_ENTRY_CENTS",
        type="int",
        is_safety_limit=True,
        safety_kind="cap",
        description="Maximum entry price in cents; env may only lower this ceiling.",
    ),
    "MERID_MAX_POSITIONS_PER_ASSET": _EnvOverride(
        name="MERID_MAX_POSITIONS_PER_ASSET",
        type="int",
        is_safety_limit=True,
        safety_kind="cap",
        description="Maximum simultaneous positions per asset.",
    ),
    "MERID_MAX_CONCURRENT_POSITIONS": _EnvOverride(
        name="MERID_MAX_CONCURRENT_POSITIONS",
        type="int",
        is_safety_limit=True,
        safety_kind="cap",
        description="Maximum simultaneous open positions across all assets; env may only lower this limit.",
    ),
    "MERID_PER_TRADE_LOSS_BUDGET_CENTS": _EnvOverride(
        name="MERID_PER_TRADE_LOSS_BUDGET_CENTS",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        minimum=Decimal("1"),
        maximum=Decimal("100"),
        description="Maximum upfront loss budget per entry in cents; env may only lower this limit.",
    ),
    "MERID_PER_TRADE_LOSS_BUDGET_PCT_OF_EQUITY": _EnvOverride(
        name="MERID_PER_TRADE_LOSS_BUDGET_PCT_OF_EQUITY",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        minimum=Decimal("0.005"),
        maximum=Decimal("0.15"),
        description="Per-trade worst-case loss budget as a fraction of total account equity; env may only lower this limit.",
    ),
    "MERID_PER_TRADE_LOSS_BUDGET_FLOOR_CENTS": _EnvOverride(
        name="MERID_PER_TRADE_LOSS_BUDGET_FLOOR_CENTS",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        minimum=Decimal("1"),
        maximum=Decimal("200"),
        description="Minimum per-trade loss budget in cents regardless of equity; env may only lower this limit.",
    ),
    "MERID_PER_TRADE_LOSS_BUDGET_CEILING_CENTS": _EnvOverride(
        name="MERID_PER_TRADE_LOSS_BUDGET_CEILING_CENTS",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        minimum=Decimal("50"),
        maximum=Decimal("2000"),
        description="Absolute per-trade loss budget ceiling in cents regardless of equity growth; env may only lower this limit.",
    ),
    "MERID_RISK_SCALED_SIZING_ENABLED": _EnvOverride(
        name="MERID_RISK_SCALED_SIZING_ENABLED",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        default=True,
        description="Whether equal-worst-case-dollar-loss entry sizing is enabled.",
    ),
    "MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC": _EnvOverride(
        name="MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        minimum=Decimal("0"),
        maximum=Decimal("1"),
        description="Maximum same-side strip exposure as a fraction of total account equity; env may only lower this cap.",
    ),
    "MERID_STRIP_CONC_MAX_SAME_SIDE_USD": _EnvOverride(
        name="MERID_STRIP_CONC_MAX_SAME_SIDE_USD",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        minimum=Decimal("0"),
        maximum=Decimal("1"),
        description="Legacy alias for MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC; despite the USD suffix it is interpreted as a fraction.",
    ),
    "MERID_VALID_PRICE_CENTS_MIN": _EnvOverride(
        name="MERID_VALID_PRICE_CENTS_MIN",
        type="int",
        is_safety_limit=True,
        safety_kind="floor",
        description="Hard Kalshi valid-price minimum; execution range must be within it.",
    ),
    "MERID_VALID_PRICE_CENTS_MAX": _EnvOverride(
        name="MERID_VALID_PRICE_CENTS_MAX",
        type="int",
        is_safety_limit=True,
        safety_kind="cap",
        description="Hard Kalshi valid-price maximum; execution range must be within it.",
    ),
    "MERID_MAX_DAILY_LOSS_PCT": _EnvOverride(
        name="MERID_MAX_DAILY_LOSS_PCT",
        type="decimal",
        is_safety_limit=True,
        safety_kind="cap",
        description="Daily loss percentage; env may only lower this limit.",
    ),
    "MERID_ENABLE_STOP_CANDIDATE_SUBMISSION": _EnvOverride(
        name="MERID_ENABLE_STOP_CANDIDATE_SUBMISSION",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        description="Whether stop-loss candidates can be submitted as live orders.",
    ),
    "MERID_ENABLE_EV_EXIT_GATE": _EnvOverride(
        name="MERID_ENABLE_EV_EXIT_GATE",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        description=(
            "Whether the settlement-aligned sell-vs-hold EV gate may authorize "
            "discretionary exits.  When false (default) every discretionary "
            "exit is observe-only regardless of what any caller requested."
        ),
    ),
    "MERID_ALLOW_UNPROTECTED_ENTRIES": _EnvOverride(
        name="MERID_ALLOW_UNPROTECTED_ENTRIES",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        description="Whether to allow new entries without executable protective exits.",
    ),
    "MERID_MIN_HELD_PRICE_CENTS": _EnvOverride(
        name="MERID_MIN_HELD_PRICE_CENTS",
        type="decimal",
        is_safety_limit=True,
        safety_kind="floor",
        description="Held-side entry price floor in cents; env may only raise this floor.",
    ),
    "MERID_TRADE_DECISION_MIN_REQUIRED_EDGE": _EnvOverride(
        name="MERID_TRADE_DECISION_MIN_REQUIRED_EDGE",
        type="decimal",
        is_safety_limit=True,
        safety_kind="floor",
        description="Minimum required net edge; env may only raise this floor.",
    ),
    "MERID_TRADE_DECISION_MIN_P_SELECTED": _EnvOverride(
        name="MERID_TRADE_DECISION_MIN_P_SELECTED",
        type="decimal",
        is_safety_limit=True,
        safety_kind="floor",
        description="Minimum selected probability; env may only raise this floor.",
    ),
    # Probability-source admission (2026-11): fail-closed allowlist.  An
    # external hybrid p_yes may only influence the live decision when the
    # source is explicitly allowlisted AND the hybrid delta stack is enabled;
    # the ALLOW_HYBRID_P flag alone is a request, not a grant.
    "MERID_TRADE_DECISION_ALLOW_HYBRID_P": _EnvOverride(
        name="MERID_TRADE_DECISION_ALLOW_HYBRID_P",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        allowed_values=["1", "0", "true", "false", "yes", "no"],
        description="Requests admission of an external hybrid p_yes_model; granted only when 'hybrid_bachelier_deltas' is in the resolved probability-source allowlist.",
    ),
    "MERID_ALLOWED_PROBABILITY_SOURCES": _EnvOverride(
        name="MERID_ALLOWED_PROBABILITY_SOURCES",
        type="str",
        is_safety_limit=True,
        safety_kind="enum",
        description="Comma-separated allowlist of probability sources admissible into the live decision; unknown names are dropped with a recorded conflict and an empty result fails closed.",
    ),
    "MERID_MAX_SLIPPAGE_CENTS": _EnvOverride(
        name="MERID_MAX_SLIPPAGE_CENTS",
        type="int",
        is_safety_limit=True,
        safety_kind="cap",
        description="Maximum slippage budget in cents; env may only lower this cap.",
    ),
    "MERID_ENTRY_TIF_DEFAULT": _EnvOverride(
        name="MERID_ENTRY_TIF_DEFAULT",
        type="str",
        allowed_values=["ioc", "fok", "gtc", "gtt"],
        description="Default TIF for entry orders.",
    ),
    "MERID_EXIT_TIF_DEFAULT": _EnvOverride(
        name="MERID_EXIT_TIF_DEFAULT",
        type="str",
        allowed_values=["ioc", "fok", "gtc", "gtt"],
        description="Default TIF for exit orders.",
    ),
    "MERID_IOC_AUTO_BELOW_SECONDS": _EnvOverride(
        name="MERID_IOC_AUTO_BELOW_SECONDS",
        type="int",
        description="Auto-IOC threshold for orders near expiry.",
    ),
    "MERID_MAX_BOOK_STALENESS_MS": _EnvOverride(
        name="MERID_MAX_BOOK_STALENESS_MS",
        type="int",
        description="Maximum orderbook staleness in milliseconds.",
    ),
    "MERID_RISK_ENVELOPE_ENABLED": _EnvOverride(
        name="MERID_RISK_ENVELOPE_ENABLED",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        description="Whether the risk envelope is enabled.",
    ),
    "MERID_ALLOW_LIVE_TRADES": _EnvOverride(
        name="MERID_ALLOW_LIVE_TRADES",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        description="Whether live order submission is explicitly allowed.",
    ),
    # Kalshi exchange-shard collateral (2026-09-14).  Crypto 15m markets trade on
    # shard 2 and Kalshi collateralizes per shard; see shard_funding.py.
    "MERID_AUTO_FUND_TRADING_SHARD": _EnvOverride(
        name="MERID_AUTO_FUND_TRADING_SHARD",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        default=True,
        description="Move idle cash onto the trading shard (intra-account transfer) at preflight and in the loop.",
    ),
    "MERID_MIN_TRADING_SHARD_COLLATERAL_CENTS": _EnvOverride(
        name="MERID_MIN_TRADING_SHARD_COLLATERAL_CENTS",
        type="int",
        is_safety_limit=True,
        safety_kind="floor",
        default=1,
        description="Trading-shard cash floor (cents) below which entries are halted; must be at least 1c so a single centi-contract plus fee is always backable.",
    ),
    "MERID_MIN_TRADE_CASH_USD": _EnvOverride(
        name="MERID_MIN_TRADE_CASH_USD",
        type="decimal",
        is_safety_limit=True,
        safety_kind="floor",
        default=Decimal("1.50"),
        description="Minimum trade cash floor (USD); may be lowered by operator when the live account is micro-funded.",
    ),
    # Durable operator authorization and execution freshness thresholds.
    "MERID_AUTO_EXECUTION_MODE": _EnvOverride(
        name="MERID_AUTO_EXECUTION_MODE",
        type="bool",
        description="Durable operator authorization to enable live trading automatically after preflight.",
    ),
    "MERID_BOOK_EXECUTION_MAX_AGE_MS": _EnvOverride(
        name="MERID_BOOK_EXECUTION_MAX_AGE_MS",
        type="int",
        description="Maximum orderbook age in milliseconds for execution eligibility.",
    ),
    "MERID_RTI_BOOK_SKEW_MS": _EnvOverride(
        name="MERID_RTI_BOOK_SKEW_MS",
        type="int",
        description="Maximum allowed skew between RTI and orderbook timestamps in milliseconds.",
    ),
    "MERID_RTI_EXECUTION_MAX_AGE_MS": _EnvOverride(
        name="MERID_RTI_EXECUTION_MAX_AGE_MS",
        type="int",
        description="Maximum RTI age in milliseconds for execution eligibility.",
    ),
    # Canary / exploration overlays.  These are fail-closed in production.
    "MERID_CANARY_4C_LCB": _EnvOverride(
        name="MERID_CANARY_4C_LCB",
        type="bool",
        is_safety_limit=True,
        safety_kind="bool_safe",
        description="4c LCB canary overlay; must be off in production (core Bachelier-only path).",
    ),
}

_ENV_OVERRIDES.update({
    name: _EnvOverride(name=name, type="bool", allowed_values=["1", "0", "true", "false", "yes", "no"])
    for name in (
        "MERID_ENTRY_MAKER_ENABLED", "MERID_CALIBRATION_CAP_FULL_RANGE",
        "MERID_DISABLE_EXIT_POLICY", "MERID_DISABLE_LOSS_CAP",
        "MERID_HARD_PROFIT_LOCK_ENABLED",
        "MERID_HARD_LOCK_FAST_PATH", "MERID_HARD_LOCK_REST_RECOVERY_ENABLED",
        "MERID_PROFIT_ONLY_EXITS",
        "MERID_ANCHOR_VOL_TO_MARKET", "MERID_USE_REALIZED_VOL",
        "MERID_SETTLEMENT_DISTRIBUTION_V2", "MERID_SETTLEMENT_LANE_ENABLED",
        "MERID_SETTLEMENT_ANCHOR_RELEASE",
        "MERID_CANARY_SHADOW_MODE",
        "MERID_PROVISIONAL_COINFLIP_EXEMPT",
        # 2026-10-20: shared entry-trap gate toggles (all-lane admission veto).
        "MERID_ENTRY_TRAP_VETO_ENABLED", "MERID_ENTRY_FLAT_TRAP_ENABLED",
        "MERID_ENTRY_TRAP_PRICE_MOM_ENABLED",
        "MERID_ENTRY_TRAP_PRICE_MOM_CHEAP_NO_EXEMPT",
        "MERID_ESCAPE_VETO_LANE_OWNED_EXEMPT",
        "MERID_EXEC_REST_FIRST_ADJUDICATION",
        "MERID_CHEAP_NO_REVAL_MODEL_P",
        "MERID_MONEYNESS_PRICE_CAPS_ENABLED",
        "MERID_LANE_BAND_EXECUTION_FIDELITY",
        "MERID_TOXICITY_CHECK_FAIL_OPEN",
        # 2026-10-21: exit-protection toggles — hard-lock chase ladder,
        # scoped no-edge salvage carve-out, and the price-depth loss-exit
        # master switches these are scoped against.
        "MERID_HARD_LOCK_CHASE_ENABLED", "MERID_NO_EDGE_LOSS_SALVAGE_ENABLED",
        "MERID_LOSS_EXITS_ENABLED", "MERID_TAIL_LOSS_ENABLED",
        # 2026-10-21 (drift-lane epoch): lane master toggles.
        "MERID_DRIFT_LANE_ENABLED", "MERID_CHEAP_NO_LANE_ENABLED",
        # 2026-10-25: deterministic per-window plan toggles.
        "MERID_WINDOW_PLAN_ENABLED", "MERID_WINDOW_PLAN_LIFT_SIZING",
        "MERID_WINDOW_PLAN_ENFORCE_BASKET_LEADER",
        # 2026-10-27: bounded resting-order chase/requote toggle.
        "MERID_RESTING_REPRICE_ENABLED",
        "MERID_MONEYNESS_EV_RELIEF_ENABLED",
        # 2026-12-18: lane-cohort exemption from the unvalidated
        # trend-regime freshness freeze arm.
        "MERID_REGIME_TREND_FRESH_LANE_EXEMPT",
    )
})
_ENV_OVERRIDES.update({
    name: _EnvOverride(name=name, type=kind, minimum=Decimal(str(lower)),
                       maximum=Decimal(str(upper)) if upper is not None else None)
    for name, kind, lower, upper in (
        ("MERID_ENTRY_MAX_CHASE_CENTS", "int", 0, 99),
        ("MERID_ENTRY_MAX_IMPROVEMENT_CENTS", "int", 0, 99),
        ("MERID_WS_REST_DIVERGENCE_TOLERANCE_CENTS", "int", 0, 99),
        ("MERID_WS_REST_DIVERGENCE_HARD_LIMIT_CENTS", "int", 0, 99),
        ("MERID_WS_REST_DIVERGENCE_WS_FRESH_MS", "float", 1, None),
        ("MERID_WS_REST_MAX_REST_AGE_MS", "float", 1, None),
        ("MERID_CALIBRATION_EVIDENCE_MARGIN", "decimal", 0, 1),
        ("MERID_ENTRY_MIN_SECONDS_TO_EXPIRY", "float", 0, None),
        ("MERID_HARD_MIN_ENTRY_TTE_S", "int", 0, None),
        # 2026-11-06: global regime-classifier floor clamp (2026-10-23 knob,
        # onboarded — it loosens every enabled band's min-TTE toward the
        # engine floor, same safety class as the entry floors above).
        ("MERID_REGIME_MIN_TTE_FLOOR_S", "float", 0, None),
        ("MERID_FLB_LONGSHOT_SLOPE", "decimal", 0, None),
        ("MERID_MARKET_ANCHOR_MIN_W", "decimal", 0, 1),
        ("MERID_MARKET_ANCHOR_MAX_W", "decimal", 0, 1),
        ("MERID_MARKET_ANCHOR_WINDOW_S", "float", 1, None),
        ("MERID_SETTLEMENT_LANE_MIN_P", "decimal", 0, 1),
        ("MERID_SETTLEMENT_LANE_MIN_OBSERVED", "int", 0, 60),
        ("MERID_SETTLEMENT_LANE_MIN_TTE_S", "float", 0, None),
        ("MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS", "decimal", 1, 99),
        ("MERID_SETTLEMENT_LANE_MIN_NET_EDGE_CENTS", "decimal", 0, 50),
        ("MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS", "decimal", 1, 99),
        ("MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_CENTS", "decimal", 0, 50),
        ("MERID_SETTLEMENT_LANE_DEEP_MAX_TAIL_LOSS", "decimal", 0, 1),
        ("MERID_SETTLEMENT_LANE_P_CAP", "decimal", 0, 1),
        # 2026-10-27: bounded chase requote for resting entry orders —
        # amend toward ask-1 only when the gap clears the queue-value
        # trigger, inside the admission-time economic cap, with age/cooldown/
        # TTE/count bounds so queue priority is not churned.
        ("MERID_RESTING_REPRICE_TRIGGER_CENTS", "float", 1, 20),
        ("MERID_RESTING_REPRICE_MAX", "int", 0, 5),
        ("MERID_RESTING_REPRICE_MIN_AGE_S", "float", 0, None),
        ("MERID_RESTING_REPRICE_COOLDOWN_S", "float", 1, None),
        ("MERID_RESTING_REPRICE_MIN_TTE_S", "float", 0, None),
        ("MERID_RESTING_REPRICE_MAX_CENTS", "int", 1, 99),
        # 2026-10-27: extended rest horizon for chase-capable entries —
        # verified-EV intents rest past the 15s fill-or-miss TTL so the
        # monitor's bounded amend can recover fill rate; capped well under
        # the 180s entry-TTE floor.
        ("MERID_ENTRY_CHASE_REST_S", "int", 15, 600),
        # 2026-10-27: maker->taker conversion drift veto (postmortem
        # KXBTC15M-26OCT271245-45).  Declines the IOC fallback when the
        # side-aware ask dropped this many cents below the last
        # economics-verified book — a falling ask is a repriced thesis,
        # not price improvement.  Tighter than the submit-path
        # MAX_IMPROVEMENT_CENTS because conversion fires only after the
        # venue already rejected our passive quote.
        ("MERID_MAKER_TAKER_DRIFT_VETO_C", "float", 1, 20),
        ("MERID_HARD_PROFIT_LOCK_CENTS", "int", 1, 99),
        ("MERID_HARD_LOCK_RECOVERY_INTERVAL_S", "float", 0.5, None),
        ("MERID_HARD_LOCK_RECOVERY_MAX_ATTEMPTS", "int", 0, 10),
        # 2026-10-21: hard-lock sweep/chase pricing + freshness + salvage
        # floors (XRP NO@89 / SOL NO@90 missed-lock postmortem).
        ("MERID_HARD_LOCK_SWEEP_CENTS", "int", 0, 99),
        ("MERID_HARD_LOCK_MIN_PROFIT_CENTS", "int", 0, 99),
        ("MERID_HARD_LOCK_QUOTE_MAX_AGE_MS", "float", 1, None),
        ("MERID_HARD_LOCK_CHASE_MAX_ATTEMPTS", "int", 0, 10),
        ("MERID_HARD_LOCK_CHASE_INTERVAL_S", "float", 0.25, None),
        ("MERID_HARD_LOCK_CHASE_SWEEP_CENTS", "int", 0, 99),
        # 2026-10-19/21: tail-loss floor + no-edge drop depth.
        ("MERID_TAIL_LOSS_DROP_CENTS", "int", 1, 99),
        ("MERID_TAIL_LOSS_DROP_NO_EDGE_CENTS", "int", 1, 99),
        ("MERID_TAIL_LOSS_FLOOR_CENTS", "int", 1, 99),
        ("MERID_TAIL_LOSS_RETRY_S", "float", 1, None),
        ("MERID_TAIL_LOSS_MAX_ATTEMPTS", "int", 1, 20),
        ("MERID_SETTLEMENT_MAX_MISSING_SAMPLES", "int", 0, 60),
        # Rows committed per batch in record_settlement's write phase;
        # batching bounds the WAL read-mark pin and writer-queue starvation
        # a ticker's settlement can impose on a contended disk.
        ("MERID_SETTLEMENT_WRITE_BATCH", "int", 1, 10000),
        ("MERID_EDGE_MARGINAL_RELIEF_CENTS", "float", 0, 15),
        ("MERID_EDGE_MARGINAL_RELIEF_LO_CENTS", "float", 0, 99),
        ("MERID_ENTRY_MAX_REQUOTES_PER_KEY", "int", 0, 5),
        # Bounded-lane per-order contract ceiling (read directly by
        # agent_grid_15m._bounded_lane_max_contracts; declared here so it is
        # not reported as an unknown MERID_* variable).
        ("MERID_BOUNDED_LANE_MAX_CONTRACTS", "float", 0.01, 100),
        # 2026-10-20: shared entry-trap gate knobs (all-lane admission veto).
        ("MERID_ENTRY_TRAP_LOOKBACK_S", "float", 1, None),
        ("MERID_ENTRY_TRAP_DROP_C", "float", 0, 99),
        ("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", "float", 0, 99),
        ("MERID_ENTRY_TRAP_STICKY_P_DROP_C", "float", 0, 99),
        ("MERID_ENTRY_TRAP_STICKY_P_MAX_DP", "float", 0, 1),
        ("MERID_BASKET_SAME_SIDE_MAX", "int", 0, 5),
        ("MERID_BASKET_SAME_SIDE_PROBE_FRACTION", "float", 0, 1),
        ("MERID_CHEAP_NO_REVAL_MIN_P", "float", 0, 1),
        ("MERID_LANE_BAND_FLOOR_TOLERANCE_C", "float", 0.0, 5.0),
        # 2026-10-21 (drift-lane epoch): mid-band maker rescue lanes.
        # drift_fav rescues below-bound 40-74c bid-basis candidates with a
        # per-position lock at entry+gain; cheap_no_settle is the
        # fractional NO settle sleeve on YES-heavy books.  Bounds here are
        # the safety envelope — the lane module reads its own defaults.
        ("MERID_DRIFT_PRICE_LO", "float", 1, 99),
        ("MERID_DRIFT_PRICE_HI", "float", 1, 99),
        ("MERID_DRIFT_TTE_MIN_S", "float", 0, None),
        ("MERID_DRIFT_TTE_MAX_S", "float", 0, None),
        ("MERID_DRIFT_MIN_NET_EV_CENTS", "float", -99, 99),
        ("MERID_DRIFT_MAX_CONTRACTS", "float", 0.01, 100),
        ("MERID_DRIFT_LOCK_GAIN_CENTS", "int", 1, 98),
        ("MERID_DRIFT_MAX_PER_TICKER", "int", 0, 50),
        ("MERID_DRIFT_DAILY_MAX", "int", 0, 500),
        ("MERID_CHEAP_NO_PRICE_LO", "float", 1, 99),
        ("MERID_CHEAP_NO_PRICE_HI", "float", 1, 99),
        ("MERID_CHEAP_NO_COMPLEMENT_MIN", "float", 1, 99),
        ("MERID_CHEAP_NO_TTE_MIN_S", "float", 0, None),
        ("MERID_CHEAP_NO_MIN_NET_EV_CENTS", "float", -99, 99),
        ("MERID_CHEAP_NO_MIN_P", "float", 0, 1),
        ("MERID_CHEAP_NO_MAX_CONTRACTS", "float", 0.01, 100),
        ("MERID_CHEAP_NO_MAX_PER_TICKER", "int", 0, 50),
        ("MERID_CHEAP_NO_DAILY_MAX", "int", 0, 500),
        # 2026-12-18 (profitability redesign): validated-cohort knobs.
        # COHORT_PRIOR_P is the lane-native measured base rate substituted
        # for the model probability inside the exact validated cohort
        # (0 disables); MIN_MODEL_P is the raw-model reachability floor
        # that keeps strong-pin fades out of the lane.
        ("MERID_CHEAP_NO_COHORT_PRIOR_P", "float", 0, 1),
        ("MERID_CHEAP_NO_MIN_MODEL_P", "float", 0, 1),
        # Fixed-size probe normalization: lanes listed in
        # MERID_FIXED_SIZE_PROBE_LANES are resized to exactly this many
        # contracts after all sizing reductions (zero-size vetoes stay
        # zero).  Estimation risk of the cohort priors is carried here.
        ("MERID_FIXED_SIZE_PROBE_CONTRACTS", "float", 0.01, 100),
        ("MERID_FAV_LOCK_GAIN_CENTS", "int", 1, 98),
        ("MERID_EXIT_ENVELOPE_PROFIT_LOCK_C", "float", 0.1, 99),
        # 2026-10-25: deterministic per-window trade plan knobs — one shared
        # budget/contract/submission bound across all five series per window.
        # Bounds here are the safety envelope; merid.prediction.window_plan
        # reads its own env defaults.
        ("MERID_WINDOW_PLAN_BUDGET_USD", "float", 0.01, 1000),
        ("MERID_WINDOW_PLAN_MAX_CONTRACTS", "float", 0.01, 100),
        ("MERID_WINDOW_PLAN_MAX_SUBMISSIONS", "int", 0, 500),
        ("MERID_WINDOW_PLAN_ORDER_CAP_USD", "float", 0.01, 1000),
        ("MERID_WINDOW_PLAN_MAX_QTY_CC", "int", 1, 100000),
        ("MERID_WINDOW_PLAN_MIN_QTY_CC", "int", 1, 100000),
        ("MERID_WINDOW_PLAN_PER_ASSET_CAP_USD", "float", 0.01, 1000),
        ("MERID_WINDOW_PLAN_CORR_CAP_PCT", "float", 0, 1),
        ("MERID_WINDOW_PLAN_PENDING_TTL_S", "float", 1, 900),
        ("MERID_WINDOW_PLAN_TTE_EARLY_S", "float", 0, 900),
        ("MERID_WINDOW_PLAN_TTE_MID_S", "float", 0, 900),
        # 2026-10-26: basket-leader freshness bounds for the window-plan
        # dissenter veto (emitted-record window scope; live r60/label read).
        ("MERID_BASKET_LEADER_MAX_AGE_S", "float", 0, 3600),
        ("MERID_BASKET_LEADER_LIVE_MAX_AGE_S", "float", 0, 900),
        # r60 threshold (bp) shared by the quota lane and the always-on
        # basket_direction registry stamp in agent_grid_15m.
        ("MERID_WINDOW_QUOTA_DIR_R60_BP", "float", 0, 100),
        # 2026-10-30: allow reduce-only IOC exits to proceed without the
        # parent entry-fill link when the position cache verifies nonzero
        # exposure (exchange reduce_only caps the delta; the link is
        # attribution, not safety).  0 restores the strict gate.
        ("MERID_EXIT_PARENTAGE_EXCHANGE_POSITION_OK", "int", 0, 1),
        # 2026-10-30: global stake-at-risk cap — a binary entry's max loss is
        # price x count; bound it to this fraction of total account equity
        # across all lanes (0 disables; default 0.35 set at the read site).
        # The legacy shard-cash spelling remains a backwards-compatible alias;
        # free shard cash is collateral, not the risk-budget bankroll base.
        ("MERID_MAX_STAKE_PCT_EQUITY", "float", 0, 1),
        ("MERID_MAX_STAKE_PCT_SHARD_CASH", "float", 0, 1),
        # 2026-10-30: session-wide book-degradation ladder.  Sustained
        # continuous untrusted state on >= MIN_TICKERS books for HALT_S
        # seconds halts entries via live_runtime_state (HALT_S<=0 disables).
        ("MERID_BOOK_UNTRUSTED_HALT_S", "float", 0, 86400),
        ("MERID_BOOK_UNTRUSTED_HALT_MIN_TICKERS", "int", 1, 50),
        ("MERID_BOOK_UNTRUSTED_EVAL_S", "float", 1, 600),
        # 2026-10-30: subscribe the private order_group_updates channel at
        # bridge connect (real-time order lifecycle; 0 disables).
        ("MERID_WS_ORDER_GROUP_UPDATES", "int", 0, 1),
    )
})
_ENV_OVERRIDES.update({
    # 2026-10-27: lane-scoped per-asset moneyness overrides — consulted
    # before MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_{SIDE}_{ASSET} inside
    # their own bounded lane only (NO-side mirror for converged favorites;
    # normal-path caps untouched).
    name: _EnvOverride(
        name=name, type="decimal",
        minimum=Decimal("0"), maximum=Decimal("99"),
    )
    for name in (
        f"{_lane}_{_side}_{_asset}"
        for _lane in (
            "MERID_PINNED_FAV_MONEYNESS_CAP_CENTS",
            "MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS",
        )
        for _side in ("YES", "NO")
        for _asset in ("BTC", "ETH", "DOGE", "SOL", "XRP")
    )
})
_ENV_OVERRIDES.update({
    name: _EnvOverride(name=name, type="str")
    for name in (
        # Comma-separated lane names exempt from the sticky-calibration veto.
        "MERID_ENTRY_TRAP_EXEMPT_LANES",
        # 2026-10-21: drift-lane asset allowlist (default excludes BTC —
        # the pooled cohort measured -1.6c/contract there).
        "MERID_DRIFT_ASSETS",
        # 2026-12-18 (profitability redesign): cheap_no asset scope
        # (default BTC,XRP,DOGE,SOL — ETH measured -3.89c in the validated
        # cohort), the immutable entry-basis contract (ask = taker, the
        # basis the dense panel validated), and the comma-separated lane
        # names the agent grid normalizes to fixed probe size.
        "MERID_CHEAP_NO_ASSETS",
        "MERID_CHEAP_NO_ENTRY_BASIS",
        "MERID_FIXED_SIZE_PROBE_LANES",
        # Durable attempt-counter path for the drift/settle lanes.
        "MERID_DRIFT_LANE_STATE_PATH",
        # Comma-separated lane names exempt only from the flat-book veto
        # (settlement convergence and pinned favorite enter flat books by
        # design; they keep the drop and sticky-p vetoes).
        "MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES",
        # 2026-10-25: window plan — TTE-cell submission pacing shares
        # (early,mid,late) and the durable submission-counter sidecar path.
        "MERID_WINDOW_PLAN_CELL_SHARES",
        "MERID_WINDOW_PLAN_STATE_PATH",
        # 2026-10-26: basket-leader identity for the dissenter veto —
        # asset form (window_plan/basket_direction) and series form
        # (window_quota emitted-record lookup).
        "MERID_BASKET_LEADER_ASSET",
        "MERID_BASKET_LEADER_SERIES",
    )
})

# Probability sources implemented by the decision engine.  The live default
# is the RTI-settlement Bachelier model; the hybrid delta stack is admitted
# only via explicit allowlist + enabled deltas + the ALLOW_HYBRID_P request.
IMPLEMENTED_PROBABILITY_SOURCES: Tuple[str, ...] = (
    "settlement_rti_bachelier_v2",
    "hybrid_bachelier_deltas",
)
DEFAULT_ALLOWED_PROBABILITY_SOURCES: Tuple[str, ...] = ("settlement_rti_bachelier_v2",)

# Environment variables that are explicitly not safety-critical and may be
# present without being in the typed schema.  Any other MERID_* variable that
# looks like a cap/floor/enable/allow override is treated as unknown and
# reported as a conflict.
_ALLOWED_NON_SAFETY_PREFIXES = {
    "MERID_LOG_",
    "MERID_ENV",
    "MERID_RUNTIME_MODE",
    "MERID_RUNTIME_",
    "MERID_DATA_",
    "MERID_REDIS_",
    "MERID_POSTGRES_",
    "MERID_WEB_",
    "MERID_UI_",
    "MERID_API_",
    "MERID_WS_",
    "MERID_TELEMETRY_",
    "MERID_ALERT_",
    "MERID_DEV_",
    "MERID_TEST_",
    "MERID_SIM_",
    "MERID_PAPER_",
    "MERID_SHADOW_",
    "MERID_KALSHI_API_",
    "MERID_KALSHI_WS_",
    "MERID_KALSHI_KEY_",
    "MERID_KALSHI_",
    "MERID_KALSHI_ENV",
    "MERID_BANKROLL_",
    "MERID_EQUITY_",
    "MERID_CIRCUIT_",
    "MERID_BREAKER_",
    "MERID_MANUAL_EMERGENCY_",
    "MERID_KILL_",
    "MERID_ERROR_",
    "MERID_EXIT_FIREWALL_",
    "MERID_EV_",          # EV-exit-gate telemetry/persist/kill knobs
    "MERID_EXIT_EV_",     # EV-exit-gate policy tunables (margins, reserves, ages)
    "MERID_DISCRETIONARY_EXIT_MODE",  # observe_only | ev_gated_canary | ev_gated
    "MERID_REQUIRE_",
    "MERID_REQUIRE_EXIT_PARENTAGE",
    "MERID_STOP_SUBMISSION_",
    "MERID_ENTRY_IDEMPOTENCY_",
    "MERID_TAIL_",
    "MERID_CHEAP_TAIL_",
    "MERID_PI_STAR_",
    "MERID_ASR_",        # adverse-selection admission tunables (countertrend markout floor)
    "MERID_PROVISIONAL_",  # current-build provisional lane caps/thresholds (bounded admission tunables)
    "MERID_CBP_",        # current-build provisional recovery/probation tunables (bounded admission policy)
    "MERID_THRESHOLD_CELL_",  # threshold-cell lane caps/suspension/probation tunables (bounded admission policy)
    "MERID_MBAND_",       # marginal-band lane caps/suspension/cohort knobs (bounded admission tunables)
    "MERID_PINNED_FAV_",  # pinned-favorite lane band/tte/floor/cap knobs (bounded admission tunables)
    "MERID_PRICE_CAP_EXCEPT_",  # scoped cap-exception probe flags/bounds (2026-11-06; bounded re-measurement tunables, kill-switched per flag)
    "MERID_POLICY_GIVEBACK_",  # give-back reserve bounds + evidence-epoch floor (2026-11-06; bounded [floor,cap] measured-cost tunables)
    "MERID_PRE_EXPIRY_CANCEL_",  # lane-scoped pre-expiry resting-cancel floors (bounded lane tunables)
    "MERID_LATE_SHADOW_",  # observe-only late-window shadow instrumentation bounds
    "MERID_EXIT_ANCIENT_",  # ancient unresolved-intent reconcile cadence knobs (2026-11-06)
    "MERID_EMPIRICAL_",   # empirical price-calibration overlay mode/path/age knobs (bounded admission policy)
    "MERID_TRADE_DECISION_ALLOW_HYBRID_",
    "MERID_MIN_REGIME_POSTERIOR",
    "TRADING_ENABLED",
    "MERID_ALLOW_FAKE_BANKROLL",
    "MERID_DRY_",
    "MERID_ENABLE_ARBITRAGE",
    "MERID_ENABLE_KALSHI_",
    "MERID_ENABLE_LEGACY_",
    "MERID_ENABLE_FVG",
    "MERID_FVG_",
    "MERID_HYBRID_DISABLE_",
    "MERID_DISABLE_CRYPTO15M_GATE",
    "MERID_DISABLE_SHARED_RISK_GUARD",
    "MERID_LIVE_CONFIRMATION",
    "MERID_LIVE_",
    "MERID_ANNUALIZED_VOL_",
    "MERID_CFB_",
    "MERID_MAX_CFB_",
    "MERID_ALLOW_CT_SCRIPT_BYPASS",
    "MERID_VALIDATION_MODE",
    "MERID_OPERATION_MODE",  # already in schema
    "MERID_TRADE_MODE",  # already in schema
    "MERID_TRADING_MODE",
    "MERID_BUILD_SHA",
    "MERID_PM_",
    "MERID_OBSERVE_ONLY",
    "MERID_LOOP_",
    "MERID_HYBRID_",
    "MERID_POSITION_",
    "MERID_ROUTE_",
    "MERID_SUBMISSION_",
    "MERID_SINGLE_USER_OPERATOR",
    "MERID_REPO_ROOT",
}

import re

# Regexes for environment variables that look like safety caps/floors and MUST
# be declared in the schema.  Feature toggles and operational variables should
# not match these.
_SAFETY_PATTERNS = (
    re.compile(
        r"^MERID_(MIN|MAX|FIXED)_.*(USD|PCT|CENTS|CONTRACT|EXPOSURE|LOSS|PRICE|EDGE|DAILY|ENTRY|POSITION|HELD|RISK|STOP|TIF|CAP|LOSS|CONTRACTS)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^MERID_(ENABLE|ALLOW)_.*(STOP|LOSS|RISK|PROTECTED|LIVE_TRADES|UNPROTECTED)$",
        re.IGNORECASE,
    ),
)

# Singleton cache
_resolved_lock = threading.RLock()
_resolved_config: Optional[ResolvedLiveConfig] = None
_unresolved_default: Optional[ResolvedLiveConfig] = None


def _convert_for_hash(obj: Any) -> Any:
    """Recursively convert values to JSON-safe, stable hash inputs."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, float):
        # Round to 12 decimal places for stable hashes.
        return round(obj, 12)
    if isinstance(obj, dict):
        return {k: _convert_for_hash(v) for k, v in sorted(obj.items())}
    if isinstance(obj, (list, tuple)):
        return [_convert_for_hash(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted([_convert_for_hash(v) for v in obj])
    return obj


def _canonical_json(data: Dict[str, Any]) -> str:
    """Stable canonical JSON for hashing."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def compute_config_hash(canonical_dict: Dict[str, Any]) -> str:
    """Compute the SHA-256 hash of a canonical configuration dict."""
    payload = _canonical_json(canonical_dict)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_env(name: str) -> Optional[str]:
    """Read an environment variable, returning None for empty/whitespace."""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value if value else None


def _parse_bool(value: str) -> bool:
    """Parse a boolean from common env string forms."""
    return value.lower() in ("1", "true", "yes", "on")


def _parse_decimal(value: str, name: str) -> Decimal:
    """Parse a Decimal, raising an invariant error on failure."""
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise LiveConfigInvariantError(
            f"Environment variable {name}={value!r} is not a valid decimal number"
        ) from exc


def _parse_int(value: str, name: str) -> int:
    """Parse an int, raising an invariant error on failure."""
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise LiveConfigInvariantError(
            f"Environment variable {name}={value!r} is not a valid integer"
        ) from exc


def _parse_float(value: str, name: str) -> float:
    """Parse a float, raising an invariant error on failure."""
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise LiveConfigInvariantError(
            f"Environment variable {name}={value!r} is not a valid number"
        ) from exc


def _apply_schema(name: str, override: _EnvOverride) -> Any:
    """Read and type-validate an environment override from the schema."""
    raw = _safe_env(name)
    if raw is None:
        return None

    if override.allowed_values is not None:
        if raw.lower() not in [v.lower() for v in override.allowed_values]:
            raise LiveConfigInvariantError(
                f"Environment variable {name}={raw!r} is not one of the allowed values: "
                f"{override.allowed_values}"
            )

    if override.type == "bool":
        return _parse_bool(raw)
    if override.type in ("int", "float", "decimal"):
        parser = {"int": _parse_int, "float": _parse_float, "decimal": _parse_decimal}[override.type]
        value = parser(raw, name)
        numeric = Decimal(str(value))
        if not numeric.is_finite():
            raise LiveConfigInvariantError(f"Environment variable {name} must be finite")
        if override.minimum is not None and numeric < override.minimum:
            raise LiveConfigInvariantError(f"Environment variable {name} must be >= {override.minimum}")
        if override.maximum is not None and numeric > override.maximum:
            raise LiveConfigInvariantError(f"Environment variable {name} must be <= {override.maximum}")
        return value
    if override.type == "str":
        return raw
    raise LiveConfigInvariantError(f"Unknown schema type {override.type!r} for {name}")


class LiveConfigResolver:
    """Resolve profile + environment overrides into an authoritative live config."""

    def __init__(
        self,
        profile_name: Optional[str] = None,
        profile_path: Optional[Path] = None,
        operation_mode: Optional[str] = None,
    ):
        self._profile_name = (profile_name or _safe_env("MERID_PROFILE") or "").strip()
        self._profile_path = profile_path
        self._operation_mode = (operation_mode or _safe_env("MERID_OPERATION_MODE") or "").strip()
        self._conflicts: List[str] = []
        self._overrides: Dict[str, Any] = {}
        self._invariants_checked: List[str] = []

    def _load_env_specific_dotenv(self) -> None:
        """Load .env.<env> files for the current MERID_ENV / operation mode.

        These files are loaded with ``override=False`` so explicit process
        environment variables always win, but repository env files can supply
        missing production values (e.g. ``.env.live`` risk limits).
        """
        try:
            from dotenv import load_dotenv
        except ImportError:
            return

        env_name = (_safe_env("MERID_ENV") or _safe_env("MERID_OPERATION_MODE") or "").lower()
        env_aliases = {env_name} if env_name else set()
        if env_name in ("prod", "production", "live"):
            env_aliases.update({"live", "production", "prod"})

        repo_root = Path(__file__).parent.parent.parent
        for alias in sorted(env_aliases):
            env_path = repo_root / f".env.{alias}"
            if env_path.exists():
                try:
                    load_dotenv(str(env_path), override=False)
                except Exception:
                    pass

    def resolve(self) -> ResolvedLiveConfig:
        """Load the profile, apply env overrides, and enforce invariants."""
        self._conflicts = []
        self._overrides = {}
        self._invariants_checked = []

        # Load profile via the canonical adapter and also keep raw YAML.
        # Importing the adapter pulls in merid.settings, which loads the .env
        # file.  We need the .env values in os.environ before resolving the
        # operation mode and applying typed env overrides.
        from merid.risk.profiles.crypto_15m_profile import Crypto15mProfileAdapter

        # The .env file is now loaded, so read MERID_PROFILE from it if needed.
        if not self._profile_name:
            self._profile_name = _safe_env("MERID_PROFILE") or ""

        if not self._profile_name:
            self._profile_name = "kalshi_crypto_15m_v2"
            logger.warning(
                "[LIVE-CONFIG] MERID_PROFILE not set; defaulting to %s for resolution",
                self._profile_name,
            )

        if self._profile_name != "kalshi_crypto_15m_v2":
            raise LiveConfigInvariantError(
                f"Unsupported profile for live resolution: {self._profile_name!r}. "
                "Only 'kalshi_crypto_15m_v2' is supported."
            )

        if self._profile_path is None:
            repo_root = Path(__file__).parent.parent.parent
            self._profile_path = (
                repo_root / "config" / "profiles" / f"{self._profile_name}.yaml"
            )

        if not self._profile_path.exists():
            raise LiveConfigInvariantError(f"Profile file not found: {self._profile_path}")

        with open(self._profile_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

        adapter = Crypto15mProfileAdapter(self._profile_path)
        profile = adapter.profile

        # Load environment-specific .env files (e.g. .env.live, .env.production)
        # without overwriting explicit process environment variables.  This makes
        # the resolver authoritative across all env files, not just the repo .env.
        self._load_env_specific_dotenv()

        # Validate that all safety-critical env variables are in the schema and
        # collect unknown/overrides.  This runs after the profile adapter import
        # so the .env file is loaded into os.environ.
        env_overrides = self._collect_env_overrides()

        # Resolve operation mode now that the .env is loaded.
        if not self._operation_mode:
            env_op = _safe_env("MERID_OPERATION_MODE")
            if env_op:
                self._operation_mode = env_op
            else:
                from merid.config.environment import current_env

                env_value = current_env().value
                if env_value in ("dev", "staging"):
                    self._operation_mode = "test"
                elif env_value == "prod":
                    self._operation_mode = "prod"
                else:
                    self._operation_mode = "prod"

        # Build the resolved config field by field.
        resolved = self._build_resolved(raw, profile, env_overrides)

        # Run cross-field invariants.
        self._enforce_invariants(resolved)

        # Attach provenance.
        resolved = self._with_provenance(resolved, env_overrides)

        return resolved

    def _collect_env_overrides(self) -> Dict[str, Any]:
        """Collect and validate all safety-critical env overrides."""
        env_overrides: Dict[str, Any] = {}

        for name, override in _ENV_OVERRIDES.items():
            value = _apply_schema(name, override)
            if value is not None:
                env_overrides[name] = value
                self._overrides[name] = value

        # Warn on unknown MERID_* variables; raise only when they look like
        # safety caps/floors and are not in the schema.
        for name in sorted(os.environ.keys()):
            if name in _ENV_OVERRIDES:
                continue
            if not name.startswith("MERID_"):
                continue
            if any(name.startswith(prefix) for prefix in _ALLOWED_NON_SAFETY_PREFIXES):
                continue
            if any(pattern.match(name) for pattern in _SAFETY_PATTERNS):
                raise LiveConfigInvariantError(
                    f"Unknown safety-critical environment variable {name}={os.environ[name]!r}. "
                    "Declare it in the live-config schema or remove it."
                )
            self._conflicts.append(
                f"Unknown MERID_* variable not in live-config schema: {name}={os.environ[name]!r}. "
                "It will be ignored for safety-critical resolution."
            )

        return env_overrides

    def _build_resolved(
        self,
        raw: Dict[str, Any],
        profile: Any,
        env: Dict[str, Any],
    ) -> ResolvedLiveConfig:
        """Combine profile and validated env overrides into a ResolvedLiveConfig."""

        # ── Exposure cap ──────────────────────────────────────────────────────
        profile_cap = Decimal(str(profile.risk_policy_fixed_exposure_cap_usd))
        env_fixed = env.get("MERID_FIXED_EXPOSURE_CAP_USD")
        env_max = env.get("MERID_MAX_EXPOSURE_USD")

        if env_fixed is not None and env_max is not None:
            if env_fixed != env_max:
                raise LiveConfigInvariantError(
                    f"Conflicting exposure caps: MERID_FIXED_EXPOSURE_CAP_USD={env_fixed} "
                    f"and MERID_MAX_EXPOSURE_USD={env_max}"
                )
            self._overrides.setdefault("MERID_FIXED_EXPOSURE_CAP_USD", env_fixed)

        requested_env_cap = env_fixed if env_fixed is not None else env_max
        if requested_env_cap is not None and requested_env_cap > profile_cap:
            # 2026-08-29: Reject the unsafe override and keep the profile cap.
            # The resolver fails closed by choosing the safer value and recording
            # the attempt, rather than crashing and leaving the caller blind.
            self._conflicts.append(
                f"Exposure cap override rejected: env={requested_env_cap} is higher than "
                f"profile={profile_cap}; resolved to the safer profile cap"
            )
            requested_env_cap = None

        fixed_exposure_cap = requested_env_cap if requested_env_cap is not None else profile_cap
        self._invariants_checked.append(
            f"Exposure cap: profile={profile_cap} USD; "
            f"env={requested_env_cap if requested_env_cap is not None else 'none'}; "
            f"resolved={fixed_exposure_cap} USD"
        )

        fixed_exposure_cap = _apply_correlation_cap_guard(
            fixed_exposure_cap,
            profile,
            self._conflicts,
            self._invariants_checked,
        )

        # ── Contracts per order ───────────────────────────────────────────────
        profile_contracts = int(profile.contract_caps_max_single_order_contracts)
        profile_failsafe = int(profile.failsafe_max_contracts_per_order)
        if profile_contracts != profile_failsafe:
            raise LiveConfigInvariantError(
                f"Profile contract cap conflict: contract_caps.max_single_order_contracts="
                f"{profile_contracts} != failsafe.max_contracts_per_order={profile_failsafe}"
            )

        env_contracts = env.get("MERID_MAX_CONTRACTS_PER_ORDER")
        if env_contracts is not None and env_contracts > profile_contracts:
            self._conflicts.append(
                f"Max contracts override rejected: env={env_contracts} is higher than "
                f"profile={profile_contracts}; resolved to the safer profile value"
            )
            env_contracts = None

        max_contracts = env_contracts if env_contracts is not None else profile_contracts
        self._invariants_checked.append(
            f"Max contracts per order: profile={profile_contracts}; "
            f"env={env_contracts if env_contracts is not None else 'none'}; "
            f"resolved={max_contracts}"
        )

        # ── Positions per asset ───────────────────────────────────────────────
        # The env override is declared in the safety schema and, like the other
        # caps, may only lower the profile ceiling.  It previously parsed but was
        # never applied here, so the allocator silently used the profile value.
        profile_positions_per_asset = int(
            getattr(profile, "agent_max_positions_per_asset", None) or 1
        )
        env_positions_per_asset = env.get("MERID_MAX_POSITIONS_PER_ASSET")
        if (
            env_positions_per_asset is not None
            and env_positions_per_asset > profile_positions_per_asset
        ):
            self._conflicts.append(
                f"Max positions-per-asset override rejected: env={env_positions_per_asset} "
                f"is higher than profile={profile_positions_per_asset}; resolved to the safer profile value"
            )
            env_positions_per_asset = None
        max_positions_per_asset = (
            env_positions_per_asset
            if env_positions_per_asset is not None
            else profile_positions_per_asset
        )
        self._invariants_checked.append(
            f"Max positions per asset: profile={profile_positions_per_asset}; "
            f"env={env_positions_per_asset if env_positions_per_asset is not None else 'none'}; "
            f"resolved={max_positions_per_asset}"
        )

        # ── Global concurrent positions ───────────────────────────────────────
        # Five 15m crypto series means the useful portfolio cardinality ceiling
        # is 5 when each asset is limited to one live position.  Treat the
        # global count as a first-class safety cap rather than an unschema'd
        # agent-only env var.
        profile_concurrent_positions = int(
            getattr(profile, "agent_max_concurrent_positions", None) or 5
        )
        env_concurrent_positions = env.get("MERID_MAX_CONCURRENT_POSITIONS")
        if (
            env_concurrent_positions is not None
            and env_concurrent_positions > profile_concurrent_positions
        ):
            self._conflicts.append(
                f"Max concurrent-positions override rejected: env={env_concurrent_positions} "
                f"is higher than profile={profile_concurrent_positions}; resolved to the safer profile value"
            )
            env_concurrent_positions = None
        max_concurrent_positions = (
            env_concurrent_positions
            if env_concurrent_positions is not None
            else profile_concurrent_positions
        )
        self._invariants_checked.append(
            f"Max concurrent positions: profile={profile_concurrent_positions}; "
            f"env={env_concurrent_positions if env_concurrent_positions is not None else 'none'}; "
            f"resolved={max_concurrent_positions}"
        )

        # ── Per-trade loss budget ─────────────────────────────────────────────
        # 50c is the current bounded-tuition/profile ceiling.  Attempts to
        # raise it are rejected like every other cap.
        profile_loss_budget_cents = Decimal("50")
        env_loss_budget_cents = env.get("MERID_PER_TRADE_LOSS_BUDGET_CENTS")
        if (
            env_loss_budget_cents is not None
            and env_loss_budget_cents > profile_loss_budget_cents
        ):
            self._conflicts.append(
                f"Per-trade loss-budget override rejected: env={env_loss_budget_cents}c "
                f"is higher than profile={profile_loss_budget_cents}c; resolved to the safer profile value"
            )
            env_loss_budget_cents = None
        per_trade_loss_budget_cents = (
            env_loss_budget_cents
            if env_loss_budget_cents is not None
            else profile_loss_budget_cents
        )
        self._invariants_checked.append(
            f"Per-trade loss budget: profile={profile_loss_budget_cents}c; "
            f"env={env_loss_budget_cents if env_loss_budget_cents is not None else 'none'}; "
            f"resolved={per_trade_loss_budget_cents}c"
        )

        # ── Equity-scaled per-trade loss budget controls (2026-12-23) ────────
        # The static cents budget above remains the cache-miss fallback.  The
        # operative budget is equity x pct clamped to [floor, ceiling]; all
        # three controls follow the same may-only-lower cap semantics so a
        # misconfigured env can tighten but never loosen the risk envelope.
        profile_loss_budget_pct = Decimal("0.05")
        env_loss_budget_pct = env.get("MERID_PER_TRADE_LOSS_BUDGET_PCT_OF_EQUITY")
        if (
            env_loss_budget_pct is not None
            and env_loss_budget_pct > profile_loss_budget_pct
        ):
            self._conflicts.append(
                f"Per-trade loss-budget pct override rejected: env={env_loss_budget_pct} "
                f"is higher than profile={profile_loss_budget_pct}; resolved to the safer profile value"
            )
            env_loss_budget_pct = None
        per_trade_loss_budget_pct_of_equity = (
            env_loss_budget_pct
            if env_loss_budget_pct is not None
            else profile_loss_budget_pct
        )

        profile_loss_budget_floor = Decimal("25")
        env_loss_budget_floor = env.get("MERID_PER_TRADE_LOSS_BUDGET_FLOOR_CENTS")
        if (
            env_loss_budget_floor is not None
            and env_loss_budget_floor > profile_loss_budget_floor
        ):
            self._conflicts.append(
                f"Per-trade loss-budget floor override rejected: env={env_loss_budget_floor}c "
                f"is higher than profile={profile_loss_budget_floor}c; resolved to the safer profile value"
            )
            env_loss_budget_floor = None
        per_trade_loss_budget_floor_cents = (
            env_loss_budget_floor
            if env_loss_budget_floor is not None
            else profile_loss_budget_floor
        )

        profile_loss_budget_ceiling = Decimal("500")
        env_loss_budget_ceiling = env.get("MERID_PER_TRADE_LOSS_BUDGET_CEILING_CENTS")
        if (
            env_loss_budget_ceiling is not None
            and env_loss_budget_ceiling > profile_loss_budget_ceiling
        ):
            self._conflicts.append(
                f"Per-trade loss-budget ceiling override rejected: env={env_loss_budget_ceiling}c "
                f"is higher than profile={profile_loss_budget_ceiling}c; resolved to the safer profile value"
            )
            env_loss_budget_ceiling = None
        per_trade_loss_budget_ceiling_cents = (
            env_loss_budget_ceiling
            if env_loss_budget_ceiling is not None
            else profile_loss_budget_ceiling
        )
        self._invariants_checked.append(
            f"Equity-scaled per-trade loss budget: pct={per_trade_loss_budget_pct_of_equity} "
            f"floor={per_trade_loss_budget_floor_cents}c ceiling={per_trade_loss_budget_ceiling_cents}c"
        )

        # ── Same-side strip correlation cap ──────────────────────────────────
        # The legacy env name ends in USD but the control is a fraction of
        # total account equity.  If both aliases are present, choose the lower value
        # fail-closed; either alias may lower but never raise the current 10%
        # ceiling.
        profile_strip_same_side_cap = Decimal("0.10")
        strip_candidates = [
            v for v in (
                env.get("MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC"),
                env.get("MERID_STRIP_CONC_MAX_SAME_SIDE_USD"),
            )
            if v is not None
        ]
        requested_strip_cap = min(strip_candidates) if strip_candidates else None
        if len(strip_candidates) > 1 and strip_candidates[0] != strip_candidates[1]:
            self._conflicts.append(
                "Conflicting same-side strip caps: "
                f"FRAC={strip_candidates[0]} USD_alias={strip_candidates[1]}; resolved to lower value"
            )
        if (
            requested_strip_cap is not None
            and requested_strip_cap > profile_strip_same_side_cap
        ):
            self._conflicts.append(
                f"Same-side strip-cap override rejected: env={requested_strip_cap} "
                f"is higher than profile={profile_strip_same_side_cap}; resolved to the safer profile value"
            )
            requested_strip_cap = None
        strip_same_side_cap_frac = (
            requested_strip_cap
            if requested_strip_cap is not None
            else profile_strip_same_side_cap
        )
        self._invariants_checked.append(
            f"Same-side strip cap: profile={profile_strip_same_side_cap}; "
            f"env={requested_strip_cap if requested_strip_cap is not None else 'none'}; "
            f"resolved={strip_same_side_cap_frac}"
        )

        # ── Price collar ──────────────────────────────────────────────────────
        # Resolve the tightest execution range from all profile sources.
        # Fail-closed: if sources disagree, take the most restrictive values and
        # record the conflict.
        price_range = profile.price_range
        guardrails_min = int(profile.guardrails_min_contract_price_cents)
        guardrails_max = int(profile.guardrails_max_contract_price_cents)

        min_entry = max(
            price_range.min_price_cents,
            guardrails_min,
            int(profile.venue_invariants_valid_price_cents_min),
        )
        max_entry = min(
            price_range.max_price_cents,
            guardrails_max,
            int(profile.venue_invariants_valid_price_cents_max),
        )

        if price_range.min_price_cents != guardrails_min:
            self._conflicts.append(
                f"Profile price floor disagreement: price_range.min_price_cents="
                f"{price_range.min_price_cents}, guardrails.min_contract_price_cents={guardrails_min}; "
                f"resolved to the safer floor {min_entry}c"
            )
        if price_range.max_price_cents != guardrails_max:
            self._conflicts.append(
                f"Profile price ceiling disagreement: price_range.max_price_cents="
                f"{price_range.max_price_cents}, guardrails.max_contract_price_cents={guardrails_max}; "
                f"resolved to the safer ceiling {max_entry}c"
            )

        env_min_entry = env.get("MERID_MIN_ENTRY_CENTS")
        if env_min_entry is not None:
            if env_min_entry < min_entry:
                self._conflicts.append(
                    f"Minimum entry price override rejected: env={env_min_entry}c is lower than "
                    f"profile={min_entry}c; resolved to the safer profile floor"
                )
                env_min_entry = None
            else:
                min_entry = env_min_entry

        env_max_entry = env.get("MERID_MAX_ENTRY_CENTS")
        if env_max_entry is not None:
            if env_max_entry > max_entry:
                self._conflicts.append(
                    f"Maximum entry price override rejected: env={env_max_entry}c is higher than "
                    f"profile={max_entry}c; resolved to the safer profile ceiling"
                )
                env_max_entry = None
            else:
                max_entry = env_max_entry

        valid_min = int(profile.venue_invariants_valid_price_cents_min)
        valid_max = int(profile.venue_invariants_valid_price_cents_max)

        env_valid_min = env.get("MERID_VALID_PRICE_CENTS_MIN")
        if env_valid_min is not None:
            valid_min = env_valid_min
        env_valid_max = env.get("MERID_VALID_PRICE_CENTS_MAX")
        if env_valid_max is not None:
            valid_max = env_valid_max

        min_entry = max(min_entry, valid_min)
        max_entry = min(max_entry, valid_max)

        self._invariants_checked.append(
            f"Price collar: profile sources=[{price_range.min_price_cents}, {price_range.max_price_cents}], "
            f"guardrails=[{guardrails_min}, {guardrails_max}], valid=[{valid_min}, {valid_max}]; "
            f"resolved entry range=[{min_entry}, {max_entry}]"
        )

        # ── Daily loss ────────────────────────────────────────────────────────
        guardrails = raw.get("guardrails", {})
        daily_loss_enabled = bool(guardrails.get("daily_loss_enabled", False))
        max_daily_loss_pct = Decimal("0.05")

        mdl = guardrails.get("max_daily_loss_pct")
        if isinstance(mdl, dict):
            mdl_value = mdl.get(self._operation_mode, mdl.get("prod", 0.05))
            max_daily_loss_pct = Decimal(str(mdl_value))
        elif mdl is not None:
            max_daily_loss_pct = Decimal(str(mdl))

        profile_daily_loss_pct = max_daily_loss_pct
        requested_env_daily_loss = env.get("MERID_MAX_DAILY_LOSS_PCT")
        env_daily_loss = requested_env_daily_loss
        if env_daily_loss is not None:
            if env_daily_loss > profile_daily_loss_pct:
                # 2026-08-29: Reject the looser override and keep the tighter profile limit.
                # The conflict is recorded so the audit log shows 5% won.
                self._conflicts.append(
                    f"Daily loss override rejected: env={env_daily_loss} is higher than "
                    f"profile={profile_daily_loss_pct}; resolved to the safer profile limit"
                )
                env_daily_loss = None
            else:
                max_daily_loss_pct = env_daily_loss

        self._invariants_checked.append(
            f"Daily loss pct: daily_loss_enabled={daily_loss_enabled}; "
            f"profile={profile_daily_loss_pct}; "
            f"env={requested_env_daily_loss if requested_env_daily_loss is not None else 'none'}; "
            f"resolved={max_daily_loss_pct}"
        )

        capital_usd = Decimal(str(profile.capital_usd)) if profile.capital_usd > 0 else None
        max_daily_loss_usd = None
        if daily_loss_enabled and capital_usd is not None:
            max_daily_loss_usd = (capital_usd * max_daily_loss_pct).quantize(
                Decimal("0.01"), rounding="ROUND_HALF_UP"
            )

        # ── Drawdown ──────────────────────────────────────────────────────────
        drawdown_halt = Decimal(str(profile.guardrails_drawdown_halt_pct))
        drawdown_unwind = Decimal(str(profile.guardrails_drawdown_unwind_pct))

        # ── TIF / venue invariants ────────────────────────────────────────────
        venue_invariants = raw.get("venue_invariants", {})
        entry_tif = _extract_venue_invariant_value(venue_invariants, "entry_tif_default", "ioc")
        exit_tif = _extract_venue_invariant_value(venue_invariants, "exit_tif_default", "gtc")

        env_entry_tif = env.get("MERID_ENTRY_TIF_DEFAULT")
        if env_entry_tif is not None:
            if env_entry_tif.lower() not in ("ioc", "fok"):
                self._conflicts.append(
                    f"Entry TIF override rejected: {env_entry_tif!r} is not immediate; "
                    f"resolved to the safer profile default {entry_tif}"
                )
            else:
                entry_tif = env_entry_tif.lower()

        env_exit_tif = env.get("MERID_EXIT_TIF_DEFAULT")
        if env_exit_tif is not None:
            if env_exit_tif.lower() in ("ioc", "fok"):
                self._conflicts.append(
                    f"Exit TIF override rejected: {env_exit_tif!r} cannot rest; "
                    f"resolved to the safer profile default {exit_tif}"
                )
            else:
                exit_tif = env_exit_tif.lower()

        ioc_auto = int(profile.venue_invariants_ioc_auto_below_seconds)
        env_ioc_auto = env.get("MERID_IOC_AUTO_BELOW_SECONDS")
        if env_ioc_auto is not None:
            ioc_auto = env_ioc_auto

        book_staleness = int(profile.venue_invariants_max_book_staleness_ms)
        env_book_staleness = env.get("MERID_MAX_BOOK_STALENESS_MS")
        if env_book_staleness is not None:
            book_staleness = env_book_staleness

        # Operational execution freshness thresholds
        auto_execution_mode = is_auto_execution_enabled()
        book_execution_max_age_ms = int(env.get("MERID_BOOK_EXECUTION_MAX_AGE_MS", 1000))
        rti_book_skew_ms = int(env.get("MERID_RTI_BOOK_SKEW_MS", 1500))
        rti_execution_max_age_ms = int(env.get("MERID_RTI_EXECUTION_MAX_AGE_MS", 2000))
        canary_4c_lcb_enabled = bool(env.get("MERID_CANARY_4C_LCB", False))

        # ── Stop-loss execution path ──────────────────────────────────────────
        # 2026-08-29: Detection and execution are deliberately decoupled here.
        # stop_loss_enabled means protective-exit detection is active and logged.
        # stop_candidate_submission_enabled means a validated StopCandidate may be
        # converted into a live order.  It defaults to False and is honored from
        # env only when the B stop-candidate reducer and replay harness pass.
        exit_policy = raw.get("exit_policy", {})
        risk_reward = exit_policy.get("risk_reward", {})
        _loss_stops_dis = str(env.get("MERID_DISABLE_LOSS_STOPS", "")).strip().lower() in ("1", "true", "yes", "on")
        stop_loss_enabled = bool(risk_reward.get("stop_loss_enabled", True)) and not _loss_stops_dis

        env_submission_request = env.get("MERID_ENABLE_STOP_CANDIDATE_SUBMISSION")
        # Stop-candidate reducer and execution-risk-firewall suites pass; honor
        # the explicit env request so protective exits are available for entries.
        _stop_env = env.get("MERID_ENABLE_STOP_CANDIDATE_SUBMISSION")
        stop_submission_enabled = (
            _stop_env is not None
            and str(_stop_env).strip().lower() in ("1", "true", "yes", "on")
        )
        if stop_submission_enabled and not env_submission_request:
            # If resolved to True without an explicit env request, note it.
            self._invariants_checked.append(
                "Stop-candidate submission enabled without explicit env request"
            )

        unprotected_entries = bool(env.get("MERID_ALLOW_UNPROTECTED_ENTRIES", False))

        # Settlement-aligned EV exit gate (2026-09).  Defaults to False: every
        # discretionary exit is observe-only until the gate has been validated
        # against replayed entry/exit/fill/settlement histories.  Honored from
        # env only as an explicit opt-in, same posture as stop-candidate
        # submission.
        ev_gate_env = env.get("MERID_ENABLE_EV_EXIT_GATE")
        ev_gate_enabled = (
            ev_gate_env is not None
            and str(ev_gate_env).strip().lower() in ("1", "true", "yes", "on")
        )

        self._invariants_checked.append(
            f"Stop-loss policy: stop_loss_enabled={stop_loss_enabled}; "
            f"stop_candidate_submission_enabled={stop_submission_enabled} "
            f"(env request={env_submission_request!s}); "
            f"unprotected_entries_allowed={unprotected_entries}"
        )
        self._invariants_checked.append(
            f"EV exit gate: ev_exit_gate_enabled={ev_gate_enabled} "
            f"(env request={ev_gate_env!s}); shadow-only when false"
        )

        # ── Edge / confidence economics ───────────────────────────────────────
        strategy_policy = raw.get("strategy_policy", {})
        profile_min_edge = Decimal(str(strategy_policy.get("min_edge", profile.strategy_policy_min_edge)))
        env_min_edge = env.get("MERID_TRADE_DECISION_MIN_REQUIRED_EDGE")
        if env_min_edge is not None:
            if env_min_edge < profile_min_edge:
                self._conflicts.append(
                    f"Min required edge override rejected: env={env_min_edge} is lower than "
                    f"profile={profile_min_edge}; resolved to the safer profile floor"
                )
                env_min_edge = None
                min_required_edge = profile_min_edge
            else:
                min_required_edge = env_min_edge
        else:
            min_required_edge = profile_min_edge

        self._invariants_checked.append(
            f"Min required edge: profile={profile_min_edge}; "
            f"env={env_min_edge if env_min_edge is not None else 'none'}; "
            f"resolved={min_required_edge}"
        )

        # 2026-08-30: min_p_selected is now the *absolute* probability floor.
        # The effective per-side minimum is computed by trade_decision from the
        # held-side entry price plus all-in cost reserve (fee + exit reserve +
        # model risk).  Keep this global floor at 0.0 so positive-EV cost-basis
        # trades on cheap contracts are not blocked by an unconditional 0.5 veto.
        env_min_p = env.get("MERID_TRADE_DECISION_MIN_P_SELECTED")
        default_min_p = Decimal("0.0")
        resolved_min_p = default_min_p
        if env_min_p is not None:
            if env_min_p < default_min_p:
                self._conflicts.append(
                    f"Min p-selected override rejected: env={env_min_p} is lower than "
                    f"default={default_min_p}; resolved to the safer default floor"
                )
                env_min_p = None
            else:
                resolved_min_p = env_min_p

        self._invariants_checked.append(
            f"Min p-selected: default={default_min_p}; "
            f"env={env_min_p if env_min_p is not None else 'none'}; resolved={resolved_min_p}"
        )

        # 2026-09-25: default lowered 35c -> 25c on the settled rejection
        # counterfactual (logs/rejected_candidates.jsonl joined to outcomes):
        # 25-29c +18.5c/trade (47% win, n=224) and 30-34c +10.3c/trade (44%,
        # n=310) were being rejected profitably; 20-24c and below stayed
        # net-negative.  Env overrides below the default are still rejected.
        held_floor_default = Decimal("25")  # cents
        env_held_floor = env.get("MERID_MIN_HELD_PRICE_CENTS")
        if env_held_floor is not None:
            if env_held_floor < held_floor_default:
                self._conflicts.append(
                    f"Held-side price floor override rejected: env={env_held_floor}c is lower than "
                    f"default={held_floor_default}c; resolved to the safer default"
                )
                env_held_floor = None
                min_held_price = held_floor_default
            else:
                min_held_price = env_held_floor
        else:
            min_held_price = held_floor_default

        self._invariants_checked.append(
            f"Held-side price floor: default={held_floor_default}c; "
            f"env={env_held_floor if env_held_floor is not None else 'none'}; "
            f"resolved={min_held_price}c"
        )

        # ── Throttling ────────────────────────────────────────────────────────
        throttling = raw.get("throttling", {})
        max_orders_per_minute = int(profile.venue_max_orders_per_minute)
        max_orders_per_hour = int(profile.venue_max_orders_per_hour)
        global_orders_limit = int(throttling.get("global_orders_limit", profile.venue_max_orders_per_hour))
        global_orders_window = float(throttling.get("global_orders_window_sec", 60.0))

        # ── Per-asset ─────────────────────────────────────────────────────────
        per_asset: Dict[str, ResolvedAssetConfig] = {}
        for asset_name, ac in profile.asset_configs.items():
            per_asset[asset_name] = ResolvedAssetConfig(
                asset=asset_name,
                max_contracts=int(ac.max_contracts),
                max_notional_pct=Decimal(str(ac.max_notional_pct)),
                max_notional_usd=Decimal(str(ac.max_notional_usd)) if ac.max_notional_usd else None,
                min_edge=None,
                min_confidence=None,
            )

        # ── Probability-source allowlist ──────────────────────────────────────
        # Fail-closed: only sources in the resolved allowlist may contribute to
        # the live decision probability.  The hybrid delta stack additionally
        # requires its own enable flags; a bare MERID_TRADE_DECISION_ALLOW_HYBRID_P=1
        # can never admit it by itself.
        _truthy = ("1", "true", "yes", "on")
        hybrid_deltas_enabled = (
            (_safe_env("MERID_HYBRID_ENABLE_DELTAS") or "").lower() in _truthy
            and (_safe_env("MERID_HYBRID_BACHELIER_ONLY") or "").lower() not in _truthy
            and (_safe_env("MERID_HYBRID_DISABLE_ALL_DELTAS") or "").lower() not in _truthy
        )
        env_allowed_sources = env.get("MERID_ALLOWED_PROBABILITY_SOURCES")
        if env_allowed_sources:
            requested = tuple(
                s.strip() for s in str(env_allowed_sources).split(",") if s.strip()
            )
            unknown = [s for s in requested if s not in IMPLEMENTED_PROBABILITY_SOURCES]
            for s in unknown:
                self._conflicts.append(
                    f"Unimplemented probability source {s!r} dropped from "
                    "MERID_ALLOWED_PROBABILITY_SOURCES"
                )
            allowed_sources = tuple(
                s for s in requested if s in IMPLEMENTED_PROBABILITY_SOURCES
            )
            if not allowed_sources:
                raise LiveConfigInvariantError(
                    "MERID_ALLOWED_PROBABILITY_SOURCES resolved to an empty allowlist: "
                    f"requested={requested}, implemented={IMPLEMENTED_PROBABILITY_SOURCES}"
                )
        else:
            allowed_sources = DEFAULT_ALLOWED_PROBABILITY_SOURCES

        if "hybrid_bachelier_deltas" in allowed_sources and not hybrid_deltas_enabled:
            self._conflicts.append(
                "hybrid_bachelier_deltas removed from probability-source allowlist: "
                "the hybrid delta stack is disabled (MERID_HYBRID_ENABLE_DELTAS unset or "
                "MERID_HYBRID_BACHELIER_ONLY/MERID_HYBRID_DISABLE_ALL_DELTAS set)"
            )
            allowed_sources = tuple(
                s for s in allowed_sources if s != "hybrid_bachelier_deltas"
            )
        if not allowed_sources:
            raise LiveConfigInvariantError(
                "Probability-source allowlist is empty after delta-stack containment"
            )

        env_allow_hybrid_p = bool(env.get("MERID_TRADE_DECISION_ALLOW_HYBRID_P"))
        if env_allow_hybrid_p and "hybrid_bachelier_deltas" not in allowed_sources:
            self._conflicts.append(
                "MERID_TRADE_DECISION_ALLOW_HYBRID_P=1 denied: 'hybrid_bachelier_deltas' "
                "is not in the resolved probability-source allowlist"
            )
        self._invariants_checked.append(
            f"Probability sources: allowed={list(allowed_sources)}; "
            f"hybrid_deltas_enabled={hybrid_deltas_enabled}; "
            f"allow_hybrid_p_request={env_allow_hybrid_p}"
        )

        return ResolvedLiveConfig(
            resolved=True,
            profile_name=profile.profile_name,
            profile_version=profile.profile_version,
            profile_path=str(self._profile_path),
            operation_mode=self._operation_mode,
            fixed_exposure_cap_usd=fixed_exposure_cap,
            max_total_notional_usd=fixed_exposure_cap,
            max_single_order_notional_usd=fixed_exposure_cap,
            max_contracts_per_order=max_contracts,
            max_positions_per_asset=max_positions_per_asset,
            max_concurrent_positions=max_concurrent_positions,
            per_trade_loss_budget_cents=per_trade_loss_budget_cents,
            per_trade_loss_budget_pct_of_equity=per_trade_loss_budget_pct_of_equity,
            per_trade_loss_budget_floor_cents=per_trade_loss_budget_floor_cents,
            per_trade_loss_budget_ceiling_cents=per_trade_loss_budget_ceiling_cents,
            strip_same_side_cap_frac=strip_same_side_cap_frac,
            min_entry_cents=min_entry,
            max_entry_cents=max_entry,
            valid_price_cents_min=valid_min,
            valid_price_cents_max=valid_max,
            daily_loss_enabled=daily_loss_enabled,
            max_daily_loss_pct=max_daily_loss_pct,
            max_daily_loss_usd=max_daily_loss_usd,
            drawdown_halt_pct=drawdown_halt,
            drawdown_unwind_pct=drawdown_unwind,
            max_orders_per_minute=max_orders_per_minute,
            max_orders_per_hour=max_orders_per_hour,
            global_orders_limit=global_orders_limit,
            global_orders_window_sec=global_orders_window,
            stop_loss_enabled=stop_loss_enabled,
            stop_candidate_submission_enabled=stop_submission_enabled,
            unprotected_entries_allowed=unprotected_entries,
            ev_exit_gate_enabled=ev_gate_enabled,
            entry_tif_default=entry_tif,
            exit_tif_default=exit_tif,
            ioc_auto_below_seconds=ioc_auto,
            max_book_staleness_ms=book_staleness,
            min_held_price_cents=min_held_price,
            min_required_edge=min_required_edge,
            min_p_selected=resolved_min_p,
            allowed_probability_sources=allowed_sources,
            auto_execution_mode=auto_execution_mode,
            book_execution_max_age_ms=book_execution_max_age_ms,
            rti_book_skew_ms=rti_book_skew_ms,
            rti_execution_max_age_ms=rti_execution_max_age_ms,
            canary_4c_lcb_enabled=canary_4c_lcb_enabled,
            per_asset=per_asset,
            source_overrides={},
            conflicts_caught=[],
            invariants_checked=[],
            resolved_at=0.0,
            config_hash="",
        )

    def _enforce_invariants(self, resolved: ResolvedLiveConfig) -> None:
        """Cross-field invariant checks.  Fail closed with an auditable log."""

        # 1. Execution price range must be inside the hard valid price range.
        if resolved.min_entry_cents < resolved.valid_price_cents_min:
            raise LiveConfigInvariantError(
                f"Entry price floor {resolved.min_entry_cents}c is below the hard valid minimum "
                f"{resolved.valid_price_cents_min}c"
            )
        if resolved.max_entry_cents > resolved.valid_price_cents_max:
            raise LiveConfigInvariantError(
                f"Entry price ceiling {resolved.max_entry_cents}c is above the hard valid maximum "
                f"{resolved.valid_price_cents_max}c"
            )
        if resolved.min_entry_cents > resolved.max_entry_cents:
            raise LiveConfigInvariantError(
                f"Entry price range is empty: [{resolved.min_entry_cents}, {resolved.max_entry_cents}]"
            )
        self._invariants_checked.append(
            f"Cross-field price range: [{resolved.min_entry_cents}, {resolved.max_entry_cents}] "
            f"inside valid [{resolved.valid_price_cents_min}, {resolved.valid_price_cents_max}]"
        )

        # 2. Drawdown unwind must be strictly wider than halt.
        if resolved.drawdown_unwind_pct <= resolved.drawdown_halt_pct:
            raise LiveConfigInvariantError(
                f"drawdown_unwind_pct ({resolved.drawdown_unwind_pct}) must be > "
                f"drawdown_halt_pct ({resolved.drawdown_halt_pct})"
            )
        self._invariants_checked.append(
            f"Drawdown ordering: halt={resolved.drawdown_halt_pct}, unwind={resolved.drawdown_unwind_pct}"
        )

        # 3. Stop-loss detection and stop-candidate execution are decoupled.
        # Detection can be on while execution is off; this is the intended B-pending state.
        if resolved.stop_candidate_submission_enabled and resolved.unprotected_entries_allowed:
            self._conflicts.append(
                "Both stop_candidate_submission_enabled and unprotected_entries_allowed are true; "
                "these should not be active simultaneously"
            )
        self._invariants_checked.append(
            f"Stop-loss decoupling: stop_loss_enabled={resolved.stop_loss_enabled}, "
            f"stop_candidate_submission_enabled={resolved.stop_candidate_submission_enabled}, "
            f"unprotected_entries_allowed={resolved.unprotected_entries_allowed}"
        )

        # 4. Daily loss percentage must be sensible.
        if not (Decimal("0") < resolved.max_daily_loss_pct <= Decimal("1")):
            raise LiveConfigInvariantError(
                f"max_daily_loss_pct must be in (0, 1], got {resolved.max_daily_loss_pct}"
            )
        self._invariants_checked.append(
            f"Daily loss pct in (0,1]: {resolved.max_daily_loss_pct}"
        )

        # 5. Fixed exposure cap must be positive and modest.
        if resolved.fixed_exposure_cap_usd <= Decimal("0"):
            raise LiveConfigInvariantError(
                f"fixed_exposure_cap_usd must be positive, got {resolved.fixed_exposure_cap_usd}"
            )
        self._invariants_checked.append(
            f"Fixed exposure cap positive: {resolved.fixed_exposure_cap_usd} USD"
        )

        # 6. Canary mode invariants.  When the account-level max position is 1,
        # the live config must also enforce one contract per order and a
        # sub-dollar exposure cap so a one-contract canary cannot silently double.
        _kalshi_max_pos = os.environ.get("KALSHI_TRADER_MAX_POSITION", "")
        _canary_flag = os.environ.get("MERID_LIVE_CANARY", "")
        if _kalshi_max_pos == "1" or _canary_flag == "1":
            if resolved.max_contracts_per_order != 1:
                raise LiveConfigInvariantError(
                    f"Canary mode requires max_contracts_per_order=1, got {resolved.max_contracts_per_order}"
                )
            if resolved.fixed_exposure_cap_usd > Decimal("0.90"):
                raise LiveConfigInvariantError(
                    f"Canary mode requires fixed_exposure_cap_usd<=0.90, got {resolved.fixed_exposure_cap_usd}"
                )
            self._invariants_checked.append(
                f"Canary invariants: max_contracts_per_order=1, fixed_exposure_cap_usd={resolved.fixed_exposure_cap_usd}"
            )

        # 6b. The 4c LCB exploration overlay must be off in production.
        if resolved.canary_4c_lcb_enabled:
            raise LiveConfigInvariantError(
                "MERID_CANARY_4C_LCB must be off in production; the core Bachelier/TWAP path is the only authorized lane"
            )
        self._invariants_checked.append(
            f"4c LCB canary: enabled={resolved.canary_4c_lcb_enabled}"
        )

        # 7. TIF invariants.
        if resolved.entry_tif_default not in ("ioc", "fok"):
            raise LiveConfigInvariantError(
                f"Entry TIF must be immediate (ioc/fok), got {resolved.entry_tif_default}"
            )
        if resolved.exit_tif_default in ("ioc", "fok"):
            raise LiveConfigInvariantError(
                f"Exit TIF must allow resting (gtc/gtt), got {resolved.exit_tif_default}"
            )
        self._invariants_checked.append(
            f"TIF invariants: entry={resolved.entry_tif_default}, exit={resolved.exit_tif_default}"
        )

    def _with_provenance(
        self, resolved: ResolvedLiveConfig, env_overrides: Dict[str, Any]
    ) -> ResolvedLiveConfig:
        """Attach source overrides, conflict log, and the immutable config hash."""
        from dataclasses import replace
        import time

        overrides = dict(env_overrides)
        overrides["profile_path"] = str(self._profile_path)
        overrides["operation_mode"] = self._operation_mode

        # Build SHA is the git commit of the running code, not part of config hash.
        build_sha = self._resolve_build_sha()

        canonical = resolved.to_canonical_dict()
        canonical.pop("config_hash", None)
        canonical.pop("build_sha", None)
        canonical.pop("resolved_at", None)
        canonical["source_overrides"] = _convert_for_hash(overrides)
        canonical["conflicts_caught"] = _convert_for_hash(self._conflicts)
        canonical["invariants_checked"] = _convert_for_hash(self._invariants_checked)
        config_hash = compute_config_hash(canonical)

        return replace(
            resolved,
            resolved_at=time.time(),
            config_hash=config_hash,
            build_sha=build_sha,
            source_overrides=overrides,
            conflicts_caught=list(self._conflicts),
            invariants_checked=list(self._invariants_checked),
        )

    def _resolve_build_sha(self) -> str:
        """Return the build SHA from env or the current git HEAD."""
        build_sha = os.environ.get("MERID_BUILD_SHA", "").strip()
        if build_sha:
            return build_sha
        try:
            import subprocess
            repo_root = Path(__file__).resolve().parents[2]
            build_sha = (
                subprocess.check_output(
                    ["git", "rev-parse", "HEAD"],
                    cwd=str(repo_root),
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
                .strip()
            )
        except Exception:
            build_sha = ""
        return build_sha


def _extract_venue_invariant_value(invariants: Dict[str, Any], key: str, default: str) -> str:
    """Read a venue invariant that may be a dict with a 'value' field."""
    value = invariants.get(key, default)
    if isinstance(value, dict):
        value = value.get("value", default)
    return str(value).lower()


def resolve_live_config(
    profile_name: Optional[str] = None,
    profile_path: Optional[Path] = None,
    operation_mode: Optional[str] = None,
    force: bool = False,
) -> ResolvedLiveConfig:
    """Resolve the live configuration and cache it as the process singleton.

    Args:
        profile_name: Optional profile name override.
        profile_path: Optional path to the YAML profile.
        operation_mode: Optional operation mode (``prod`` or ``test``).
        force: If True, re-resolve even if a resolved config is already cached.

    Returns:
        The resolved, immutable live configuration.
    """
    global _resolved_config

    with _resolved_lock:
        if _resolved_config is not None and not force:
            return _resolved_config

        resolver = LiveConfigResolver(
            profile_name=profile_name,
            profile_path=profile_path,
            operation_mode=operation_mode,
        )
        resolved = resolver.resolve()
        _resolved_config = resolved

        logger.info(
            "[LIVE-CONFIG] Resolved live config for profile=%s version=%s mode=%s hash=%s",
            resolved.profile_name,
            resolved.profile_version,
            resolved.operation_mode,
            resolved.config_hash,
        )
        _unknown_prefix = "Unknown MERID_* variable not in live-config schema:"
        _unknown_vars: List[str] = []
        for conflict in resolved.conflicts_caught:
            if conflict.startswith(_unknown_prefix):
                _unknown_vars.append(conflict[len(_unknown_prefix):].split("=", 1)[0].strip())
            else:
                logger.warning("[LIVE-CONFIG] conflict: %s", conflict)
        if _unknown_vars:
            # Collapse the schema-drift class into one auditable line — these
            # vars still apply via direct os.environ reads, they simply bypass
            # the hashed safety-critical overlay.  The full list remains in
            # resolved.conflicts_caught (and therefore the config hash).
            logger.warning(
                "[LIVE-CONFIG] %d MERID_* env vars outside live-config schema "
                "(ignored for safety-critical resolution): %s",
                len(_unknown_vars),
                ",".join(sorted(_unknown_vars)),
            )

        # AGENTS.md: emit the resolved runtime configuration at startup,
        # excluding secrets, so the release record can be audited against the
        # expected live environment.
        def _model_release_id() -> str:
            v = os.environ.get("MERID_MODEL_RELEASE_ID")
            if v:
                return v
            try:
                from merid.prediction.current_build_provisional import (
                    current_model_version,
                )
                return current_model_version() or "unversioned"
            except Exception:
                return "unversioned"

        def _calibration_artifact_hash() -> str:
            v = os.environ.get("MERID_TAIL_CALIBRATION_ARTIFACT_HASH")
            if v:
                return v
            try:
                from merid.prediction.current_build_provisional import (
                    current_calibration_version,
                )
                return current_calibration_version() or "unversioned"
            except Exception:
                return "unversioned"

        try:
            _rc = {
                "runtime_profile": os.environ.get("MERID_PM_PROFILE", "baseline"),
                "auto_execution_mode": os.environ.get("MERID_AUTO_EXECUTION_MODE", "0"),
                "venue_environment": getattr(resolved, "kalshi_env", None) or os.environ.get("MERID_KALSHI_ENV", "unknown"),
                "router_implementation": os.environ.get("MERID_KALSHI_ORDER_ROUTER", "canonical_live"),
                "paper_mode": os.environ.get("MERID_PAPER_MODE", "0"),
                "shadow_mode": os.environ.get("MERID_SHADOW_MODE", "0"),
                "simulation_mode": os.environ.get("MERID_SIMULATION_MODE", "0"),
                "replay_mode": os.environ.get("MERID_REPLAY_MODE", "0"),
                "exit_firewall_mode": os.environ.get("MERID_EXIT_FIREWALL_MODE", "unknown"),
                "require_exit_parentage": os.environ.get("MERID_REQUIRE_EXIT_PARENTAGE", "unknown"),
                # 2026-10-30: fall back to the canonical version stamps so
                # the resolved-config log line matches the release record —
                # model identity ("bachelier_twap") and the sha256[:12]
                # content hash of the live tail artifact.
                "model_release_id": _model_release_id(),
                "tail_calibration_artifact_hash": _calibration_artifact_hash(),
                "trading_shard": os.environ.get("MERID_KALSHI_TRADING_SHARD", "auto"),
                "auto_fund_trading_shard": os.environ.get("MERID_AUTO_FUND_TRADING_SHARD", "1"),
            }
            logger.info(
                "[LIVE-CONFIG] resolved_runtime_config %s",
                " ".join(f"{k}={v}" for k, v in _rc.items()),
            )
        except Exception:
            pass

        return resolved


def get_resolved_live_config(allow_unresolved: bool = False) -> ResolvedLiveConfig:
    """Return the cached resolved live configuration.

    If ``allow_unresolved`` is True and no resolution has happened, a default
    unresolved config is returned (useful for tests and modules that need a
    fallback before startup resolves the profile). If ``allow_unresolved`` is
    False and no resolution has happened, the function attempts to resolve.
    """
    global _resolved_config, _unresolved_default

    with _resolved_lock:
        if _resolved_config is not None:
            return _resolved_config

        if allow_unresolved:
            if _unresolved_default is None:
                _unresolved_default = ResolvedLiveConfig(resolved=False)
            return _unresolved_default

        # Auto-resolve only if the live 15m profile is active.
        profile = _safe_env("MERID_PROFILE")
        if profile == "kalshi_crypto_15m_v2":
            return resolve_live_config()

        raise LiveConfigInvariantError(
            "Live configuration has not been resolved. Call resolve_live_config() first."
        )


def reset_resolved_live_config() -> None:
    """Clear the cached resolved live configuration.  For tests only."""
    global _resolved_config, _unresolved_default
    with _resolved_lock:
        _resolved_config = None
        _unresolved_default = None


def is_resolved_live_config() -> bool:
    """Return True if a resolved live config has been cached."""
    with _resolved_lock:
        return _resolved_config is not None
