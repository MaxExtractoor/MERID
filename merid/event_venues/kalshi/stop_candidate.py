"""Stop-candidate event and gated submission for Kalshi 15-minute crypto markets.

This module replaces the legacy "strategy signal -> stop trigger -> direct
sell/buy submission" path with an audited `StopCandidate` event.  A stop
candidate is **not** an order; it is a durable, immutable record of the
predicate and market state at the moment a stop *would* have fired.  It may be
converted into a reduce-only IOC/FOK close order only after all execution
gate invariants pass.

Invariants:
- `reduce_only` is True.
- `time_in_force` is IOC or FOK.
- The order's signed YES delta exactly offsets the confirmed exchange position.
- Action/contract are derived from the *confirmed* exchange position sign.
- The order is outside the market close cutoff window.
- Book and position snapshots are fresh.
- Edge stops (when enabled) require the model fair value to have crossed the
  executable liquidation value by a fee/spread/hysteresis buffer on at least
  `MERID_STOP_EDGE_MIN_CONSECUTIVE` consecutive observations.

The stop-candidate path is disabled for automatic submission by default until
it passes replay tests.  Set `MERID_ENABLE_STOP_CANDIDATE_SUBMISSION=true` to
allow a validated candidate to call `route_order_async`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from merid.event_venues.kalshi.binary_price_space import yes_to_no_price
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from utils.logger import get_logger
from merid.event_venues.kalshi.binary_price_space import (
    from_signed_yes_exposure,
    to_kalshi_side,
    yes_delta,
)

logger = get_logger("merid.event_venues.kalshi.stop_candidate")


# ── Environment-driven gates ──────────────────────────────────────────────────
def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name, "").lower()
    return val in ("1", "true", "yes") if val else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def loss_stops_disabled() -> bool:
    """2026-11-16 operator directive: all price/loss stop exits disabled.

    Stop-loss exits keep converting recoverable drawdowns into realized
    losses on 15m binaries — live evidence 2026-11-16: a SOL NO position
    was sold by the LOSS_CAP tail floor at 52c (-$1.58) on a contract that
    would have settled in-the-money.  ``MERID_DISABLE_LOSS_STOPS=1``
    suppresses every loss/thesis stop trigger end-to-end: the monitor's
    stop evaluation, the tail-loss floor, the residual-runner floor, the
    loss-exit/salvage exemptions, and stop-candidate submission for the
    loss-trigger set below.  Operational/safety triggers
    (POSITION_MISMATCH, STALE_DATA, OPERATIONAL_RISK), settlement/expiry
    exits, profit exits, and manual closes are unaffected — they fix
    state or bank wins, they are not price stops.
    """
    return _env_bool("MERID_DISABLE_LOSS_STOPS", False)


# Trigger reasons that are price/loss or thesis stops — suppressed while
# ``loss_stops_disabled()`` is set.  Operational triggers
# (POSITION_MISMATCH, STALE_DATA, OPERATIONAL_RISK) and profit/settlement
# triggers are deliberately absent.
LOSS_STOP_TRIGGER_REASONS = frozenset({
    "LOSS_CAP",
    "HARD_STOP",
    "SOFT_STOP",
    "TRAILING_STOP",
    "POSITION_MONITOR_STOP",
    "STOP_LOSS",
    "LOSS_CUT",
    "LOSS_CUT_40PCT",
    "EDGE_STOP",
    "EDGE_DECAY",
    "UNIFIED_POLICY_STOP",
})


# Default: stop candidates are logged but never submitted automatically.
ENABLE_STOP_CANDIDATE_SUBMISSION = _env_bool(
    "MERID_ENABLE_STOP_CANDIDATE_SUBMISSION", False
)


def stop_submission_enabled() -> bool:
    """Return True when stop candidates may be converted into live orders.

    The resolved live config is the authority once it is available; until then
    the legacy ``MERID_ENABLE_STOP_CANDIDATE_SUBMISSION`` env var is used so
    existing replay and unit tests continue to work.  ``MERID_STOP_SUBMISSION_KILL=1``
    is an emergency kill switch that overrides both.
    """
    if _env_bool("MERID_STOP_SUBMISSION_KILL", False):
        return False

    try:
        from merid.config.live_config import get_resolved_live_config

        resolved = get_resolved_live_config(allow_unresolved=True)
        if resolved.resolved:
            return resolved.stop_candidate_submission_enabled
    except Exception:
        pass

    # Default to False (fail-closed) so monkeypatch.delenv() in tests and
    # missing env both disable automatic submission.
    return _env_bool(
        "MERID_ENABLE_STOP_CANDIDATE_SUBMISSION", False
    )


# Bounded liquidation policy: stop exits are submitted at
# ``best executable bid - STOP_MAX_SLIPPAGE_CENTS`` (floor 1c) so a stale
# trigger price cannot sweep a thin book to an unbounded low.
STOP_MAX_SLIPPAGE_CENTS = _env_int("MERID_STOP_MAX_SLIPPAGE_CENTS", 3)

# Trigger reasons that are explicit price/operational stops.  They do not
# require a model fair value or edge persistence to be submitted.
PRICE_STOP_TRIGGER_REASONS = frozenset({
    "POSITION_MONITOR_STOP",
    "STOP_LOSS",
    "HARD_STOP",
    "SOFT_STOP",
    "TRAILING_STOP",
    "EDGE_DECAY",
    "OPERATIONAL_RISK",
    "STALE_DATA",
    "POSITION_MISMATCH",
    # 2026-10-19: LOSS_CAP is the tail-loss floor's explicit price trigger —
    # it must take the unconditional price-stop branch in
    # ``settlement_phase_allows_stop`` (emissions carry no edge persistence)
    # and count as ``is_price_stop`` so no fair value is required.  It is
    # deliberately NOT in SHADOWED_PRICE_STOP_TRIGGERS: catastrophic salvage
    # is a mandatory-risk control, not an ordinary price stop.
    "LOSS_CAP",
})

# Map a stop-candidate trigger reason to a canonical safety exit-reason so the
# order-router and execution-risk-firewall treat the close as a protective exit
# (parentage may be backfilled from cache, but safety classification lets it
# proceed even when the cache entry-fill linkage is temporarily unavailable).
_STOP_TRIGGER_TO_EXIT_REASON = {
    "HARD_STOP": "HARD_STOP",
    "SOFT_STOP": "SOFT_STOP",
    "TRAILING_STOP": "TRAILING_STOP",
    "POSITION_MONITOR_STOP": "STOP_LOSS",
    "STOP_LOSS": "STOP_LOSS",
    "OPERATIONAL_RISK": "RISK",
    "STALE_DATA": "STALE_DATA",
    "POSITION_MISMATCH": "RISK",
    "UNIFIED_POLICY_STOP": "STOP_LOSS",
    "EDGE_STOP": "STOP_LOSS",
    "EDGE_DECAY": "EDGE_DECAY",
    # 2026-10-19: without this mapping a LOSS_CAP candidate fell back to
    # "STOP_LOSS" -> canonical stop_loss -> DISCRETIONARY/EV-gated, defeating
    # the mandatory-risk classification the trigger carries.
    "LOSS_CAP": "LOSS_CAP",
}

# Cutoff and freshness constants (seconds / ms).
EXIT_CUTOFF_SECONDS = _env_int("MERID_EXIT_CUTOFF_SECONDS", 60)
MAX_EXIT_QUOTE_AGE_MS = _env_int("MERID_MAX_EXIT_QUOTE_AGE_MS", 10_000)
MAX_POSITION_AGE_MS = _env_int("MERID_MAX_POSITION_AGE_MS", 10_000)
MIN_HOLD_MS = _env_int("MERID_MIN_HOLD_MS", 2_000)

# Edge-stop persistence and buffers.
STOP_EDGE_MIN_CONSECUTIVE = _env_int("MERID_STOP_EDGE_MIN_CONSECUTIVE", 3)
STOP_EDGE_HYSTERESIS_CENTS = _env_int("MERID_STOP_EDGE_HYSTERESIS_CENTS", 1)
STOP_EDGE_TOTAL_EXIT_COST_CENTS = _env_int(
    "MERID_STOP_EDGE_TOTAL_EXIT_COST_CENTS", 2
)

# ── Degraded-exit reevaluation (2026-10-04) ──────────────────────────────────
# A rejected protective exit must not be the terminal state of a protective
# exit.  When the execution firewall refuses a stop IOC because the stated
# limit cannot fill at available depth (``limit_not_executable``), the
# position is still live binary tail risk.  The residual branch reevaluates
# hold-vs-exit against the *actual* depth-weighted VWAP and either submits
# one bounded degraded IOC or durably records an explicit hold-to-settlement
# decision.  Submission stays env-gated; the decision event is always
# recorded so observe-only mode still produces replayable telemetry.
STOP_DEGRADED_RESIDUAL_SLIP_CENTS = _env_int(
    "MERID_STOP_DEGRADED_RESIDUAL_SLIP_C", 2
)


def degraded_exit_enabled() -> bool:
    return _env_bool("MERID_STOP_DEGRADED_EXIT_ENABLED", False)


_NON_EXECUTABLE_VWAP_RE = re.compile(r"vwap=(\d+)")


def parse_non_executable_vwap_cents(reason: Any) -> Optional[int]:
    """Return the firewall's depth-weighted VWAP from a
    ``limit_not_executable`` rejection reason, else None."""
    r = str(reason or "").lower()
    if "limit_not_executable" not in r:
        return None
    m = _NON_EXECUTABLE_VWAP_RE.search(r)
    return int(m.group(1)) if m else None

# Mandatory hard-risk triggers (2026-10-09): these represent configured
# maximum-loss / expiry obligations, not profit-management discretion.  In the
# residual-exit branch a discretionary fair-value comparison
# ("model fair > executable vwap -> hold to settlement") must never veto them —
# that veto is exactly the regime a hard stop exists for.  They still honor
# data-availability guards, the settlement-close window, fresh-book checks,
# and the degraded attempt budget; they skip only the EV-hold override.
_MANDATORY_RISK_TRIGGER_REASONS = frozenset({
    "HARD_STOP",
    "LOSS_CAP",
    "HARD_RISK",
    "EMERGENCY",
    "EXPIRY_LIQUIDATION",
    "MARKET_EXPIRED",
    "HARD_PROFIT_LOCK",
    # NOTE: SETTLEMENT_GUARD and AUTO_EXIT_99C stay discretionary here — their
    # own policy IS the fair-vs-executable comparison (sell only when the
    # market premium beats the settle value), so the EV hold must still apply.
})

# ── profit_only_v1 breakeven floor (2026-10-14) ─────────────────────────────
# Operator directive: exits may take profit or ride to settlement — they may
# never sell below the position's held-side entry price.  profit_only_v1
# already strips the *armed* stop-loss from entry brackets; this floor is the
# reactive counterpart, applied at the two places an exit can still become an
# order: here (stop candidates) and in ``_emit_exit_intent`` (policy exits).
# State-repair / emergency / terminal triggers are exempt — they fix broken
# state or the position resolves anyway; they are not economic exits.
# HARD_STOP and LOSS_CAP are exempt too: they are operational capital-
# protection triggers in the settlement-aligned taxonomy, and anchoring them
# to the entry price converts a mandated risk exit into a ride to zero.
LOSS_SELL_EXEMPT_TRIGGERS = frozenset({
    "OPERATIONAL_RISK",
    "RISK",
    "POSITION_MISMATCH",
    "STALE_DATA",
    "RECONCILIATION",
    "RECONCILE",
    "MANUAL",
    "POSITION_MONITOR_MANUAL",
    "EXTERNAL_EXIT",
    "MARKET_EXPIRED",
    "MARKET_CLOSED",
    "EMERGENCY",
    "HARD_RISK",
    "EXPIRY_LIQUIDATION",
    "SETTLEMENT_GUARD",
    "HARD_STOP",
    "LOSS_CAP",
    # 2026-12-19: doom salvage is a loss sale BY DESIGN — its internal test
    # (measured conditional settle-loss reliability + salvage floor vs the
    # doomed hold value) is the correct economics; anchoring it to the entry
    # price would recreate the XRP-2030 trapped-to-zero failure it exists to
    # fix.
    "DOOM_SALVAGE",
})


def profit_only_exits_enabled() -> bool:
    return _env_bool("MERID_PROFIT_ONLY_EXITS", True)


def loss_exits_enabled() -> bool:
    """2026-10-20 operator directive: price-depth loss exits are disabled.
    15m binaries mean-revert around fair value until expiry — a stop
    converts book noise into a realized loss and forfeits settlement.
    Live evidence: KXXRP15M-26OCT200200-00 NO@40 was stopped at 16c
    (-27c) and settled NO (would have paid ~+58c); same failure as the
    2026-10-17 XRP NO stop (-64c vs +199c settlement).  External evidence
    concurs: ~18,000 settled 15m markets show stopping a dipped favorite
    costs ~20c EV vs holding (dips recover ~70%); "the only exit is
    settlement" is the documented winning posture for event binaries.

    Default OFF: HARD_STOP/LOSS_CAP lose their LOSS_SELL_EXEMPT status
    and every below-entry sell routes through ``resolve_loss_sell_floor``
    like discretionary triggers (breakeven floor for model entries,
    hold-value probe floor for no-edge/quota entries).  Operational /
    state-repair triggers (RISK, STALE_DATA, POSITION_MISMATCH, MANUAL,
    MARKET_EXPIRED, EXPIRY_LIQUIDATION, EMERGENCY, RECONCILE) stay
    exempt — they fix broken state, they are not economic stops.
    ``MERID_LOSS_EXITS_ENABLED=1`` restores the prior behavior.
    ``MERID_DISABLE_LOSS_STOPS=1`` (2026-11-16) force-disables regardless.
    """
    return _env_bool("MERID_LOSS_EXITS_ENABLED", False) and not loss_stops_disabled()


def no_edge_loss_salvage_enabled() -> bool:
    """2026-10-21: scoped salvage carve-out for no-edge admissions.

    ``MERID_LOSS_EXITS_ENABLED=0`` rests on evidence that dipped favorites
    recover ~70% of the time — evidence measured on model-edge entries whose
    admission carried a positive settle thesis.  A bounded-lane entry
    (``entry_edge <= 0``: pinned_fav / quota / probe cohorts) never had that
    thesis — its admission rests on measured cell evidence, and when the bid
    collapses past the tail floor the position is pure tail risk with no
    model claim to ride on.  Live evidence 2026-10-21: XRP NO@89 and SOL
    NO@90 missed their hard-lock IOCs and rode to settlement 0 (-89c/-90c)
    because the designed 14c no-edge drop floor was suppressed by the
    global flag.

    With this flag on (default), ``LOSS_CAP``/``HARD_STOP`` candidates
    carrying a non-positive claimed entry edge regain LOSS_SELL_EXEMPT
    status inside ``resolve_loss_sell_floor`` so the tail-loss floor can
    actually submit its swept IOC.  The discriminator is the *minimum* of
    the position's stamped entry claims (net ``entry_edge_pct`` and gross
    ``entry_edge``) — the net claim is what distinguishes a bounded-lane
    admission (pinned_fav stamped -2.9c) from a genuine model-edge entry;
    the gross stamp alone is positive on maker fills at the bid and would
    misclassify the whole cohort.  Model-edge positions (all claims > 0)
    keep the 2026-10-20 ride-to-settlement posture.
    ``MERID_NO_EDGE_LOSS_SALVAGE_ENABLED=0`` restores the full disable.
    ``MERID_DISABLE_LOSS_STOPS=1`` (2026-11-16) force-disables regardless —
    unless ``MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE=1`` re-arms this
    scoped carve-out (2026-11-25: bounded-lane pin breaks rode unbounded —
    DOGE YES@94 -156c, XRP NO@92-equiv -474c — while the designed 14c
    no-edge drop floor stayed suppressed; model-edge entries keep the
    ride-to-settlement posture either way).
    """
    return _env_bool(
        "MERID_NO_EDGE_LOSS_SALVAGE_ENABLED", True
    ) and (
        not loss_stops_disabled()
        or _env_bool("MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE", False)
    )


def model_edge_tail_floor_salvage_enabled() -> bool:
    """2026-11-03 operator decision: absolute tail floor fires for model-edge.

    The 2026-10-20 directive suppressed every price-depth loss exit for
    model-edge entries, including the catastrophic absolute floor — so
    XRP-0315 (YES@77) rode to settlement 0 for -308c while armed machinery
    watched.  The directive's evidence was measured on shallow dips (its own
    example, NO@40 stopped at 16c -> settled NO, is an absolute-floor breach
    that recovered), but the operator reviewed the trade-off on 2026-11-03
    and chose terminal-collapse salvage: a bid <= floor_cents (default 18c)
    on a 15m binary is deep-tail risk where salvage value is real, distinct
    from the drop-triggered whipsaw stops that stay suppressed.

    With this flag on (default), ``LOSS_CAP``/``HARD_STOP`` candidates
    carrying ``tail_floor_breach=True`` (set only when the monitor's
    absolute-floor test fired, not the drop test) regain LOSS_SELL_EXEMPT
    status inside ``resolve_loss_sell_floor`` regardless of entry edge —
    mirroring the no-edge carve-out.  Drop-triggered and all other
    price-depth exits keep the ride-to-settlement posture for model-edge.
    ``MERID_MODEL_EDGE_TAIL_FLOOR_SALVAGE_ENABLED=0`` restores full
    suppression.  ``MERID_DISABLE_LOSS_STOPS=1`` (2026-11-16)
    force-disables regardless.
    """
    return _env_bool(
        "MERID_MODEL_EDGE_TAIL_FLOOR_SALVAGE_ENABLED", True
    ) and not loss_stops_disabled()


# Price-depth loss triggers: capital-protection exits keyed on how far the
# held-side price fell.  Exempt from the breakeven floor only while
# ``MERID_LOSS_EXITS_ENABLED=1``; with the flag off they face the same
# below-entry suppression as every other economic exit.
_PRICE_DEPTH_LOSS_TRIGGERS = frozenset({"HARD_STOP", "LOSS_CAP"})


def _trigger_emergency_type(trigger_reason: Any) -> Optional[str]:
    """Map a candidate trigger to its structured emergency-authorization
    type (the producer's declared classification; the firewall validates it
    alongside exit_class, authorization_source, and generation)."""
    try:
        from merid.event_venues.kalshi.order_intent_contract import (
            _REASON_TO_EMERGENCY_TYPE,
        )
        return _REASON_TO_EMERGENCY_TYPE.get(
            str(trigger_reason or "").lower().replace("exit_", "")
        )
    except Exception:
        return None


# ── Ordinary price-stop shadow (2026-10-17) ─────────────────────────────────
# The entry-relative hard-stop executor is under repair: it conflates
# entry-relative loss cutting with exit arbitration, races ahead of the armed
# profit trail and the settlement-aligned model exit, bypasses the intent
# in-flight lock, and is exempt from the breakeven floor (LOSS_SELL_EXEMPT).
# In the 2026-10-17 XRP incident it sold 3 NO at 13c (bid <= floor 18c) on a
# market that settled NO — a −64c realized loss vs a +199c settlement — while
# the armed trail never saw an executable held-side bid above its 37c arm.
#
# While the exit policy is rebuilt into a single position-owned controller,
# these trigger reasons are recorded with full shadow telemetry but never
# submitted.  Emergency / loss-budget / operational triggers (LOSS_CAP,
# OPERATIONAL_RISK, STALE_DATA, POSITION_MISMATCH, EXPIRY_LIQUIDATION,
# MARKET_EXPIRED, EMERGENCY, HARD_RISK, HARD_PROFIT_LOCK) are unaffected —
# they are portfolio or state-integrity controls, not ordinary price stops.
# Discretionary stops (SOFT_STOP, STOP_LOSS, POSITION_MONITOR_STOP) are
# already observe-only unless the EV-exit gate is enabled; listing them here
# makes the repair freeze explicit and independent of that gate.  The shadow
# has NO caller-side escape hatch: ``force`` bypasses only the
# submission-enable check, never this gate.  An authorized emergency uses a
# distinct trigger class (LOSS_CAP / OPERATIONAL_RISK / EMERGENCY / ...), not
# a boolean on a shadowed reason.
SHADOWED_PRICE_STOP_TRIGGERS = frozenset({
    "HARD_STOP",
    "SOFT_STOP",
    "STOP_LOSS",
    "POSITION_MONITOR_STOP",
})


def price_stop_shadow_enabled() -> bool:
    """True while the ordinary entry-relative price-stop executor is shadowed.

    Default ON: the defective price-stop is shadow-only until the
    position-owned exit controller is validated.  Set
    ``MERID_PRICE_STOP_SHADOW=0`` to re-enable live submission.
    """
    return _env_bool("MERID_PRICE_STOP_SHADOW", True)


# 2026-10-16: bid-vs-hold-EV salvage.  The entry-price anchor alone made every
# below-entry bid unthinkable, so positions watched 70c->44c->27c salvage bids
# pass and settled at zero (DOGE-1315).  When a trustworthy hold value exists,
# a below-entry sell that still beats ``hold_value + margin`` is +EV vs the
# ride and is allowed.  Missing hold data fails closed to the anchor floor.
# Breakeven ratchet: once the executable bid has traded ARM cents above entry,
# the floor rises to ``peak - TRAIL`` so a winner cannot round-trip into a
# loss through a discretionary exit.  The ratchet only raises the floor; the
# EV-salvage check still overrides when the bid beats the hold value.
# All three knobs are read per call so operators can retune without a restart.
def loss_sell_blocked(
    trigger_reason: Any,
    exit_price_cents: Optional[int],
    entry_price_cents: Optional[int],
    *,
    hold_value_cents: Optional[int] = None,
    peak_price_cents: Optional[int] = None,
    entry_edge: Optional[float] = None,
    tail_floor_breach: Optional[bool] = None,
) -> bool:
    """True when profit-only exits are armed and this candidate would realize
    a loss at ``exit_price_cents`` vs the held-side ``entry_price_cents``.

    Exempt triggers and missing prices fail open — a state-repair exit or an
    exit whose breakeven cannot be established is never silently held.

    ``hold_value_cents`` replaces the pure entry anchor with the same
    bid-vs-calibrated-hold-EV test the settlement-aligned evaluator uses:
    a below-floor bid that still pays ``hold + margin`` is worth more than
    holding, so the sell is allowed.  ``peak_price_cents`` arms the
    breakeven ratchet (floor = max(entry, peak - trail)).

    ``entry_edge`` is the position's stamped claimed edge (sign only).  A
    non-positive claimed edge marks a bounded-lane/telemetry entry: the
    entry anchor and peak ratchet encode a "trust the model, ride to
    settlement" thesis the lane never had, so the floor drops to
    ``hold_value - MERID_LOSS_SELL_PROBE_MARGIN_CENTS`` (default 2c) —
    a protective trigger may sell at ≈fair value instead of being forced
    into a binary all-or-nothing ride.  2026-10-19 KXXRP15M-26OCT190130-30:
    a -5c quota entry peaked at 68c then had ~60 trail sells suppressed by
    the ratcheted 56c floor down to settlement at zero.  When no
    ``hold_value_cents`` is available the entry anchor still applies
    (fail closed).
    """
    floor = resolve_loss_sell_floor(
        trigger_reason,
        entry_price_cents,
        hold_value_cents=hold_value_cents,
        peak_price_cents=peak_price_cents,
        entry_edge=entry_edge,
        tail_floor_breach=tail_floor_breach,
    )
    if floor is None or exit_price_cents is None:
        return False
    exit_price = float(exit_price_cents)
    if exit_price >= floor:
        return False
    if (
        hold_value_cents is not None
        and _env_bool("MERID_LOSS_SELL_EV_SALVAGE", True)
        and exit_price
        >= float(hold_value_cents)
        + _env_int("MERID_LOSS_SELL_SALVAGE_MARGIN_CENTS", 5)
    ):
        return False
    return True


def resolve_loss_sell_floor(
    trigger_reason: Any,
    entry_price_cents: Optional[int],
    *,
    hold_value_cents: Optional[int] = None,
    peak_price_cents: Optional[int] = None,
    entry_edge: Optional[float] = None,
    tail_floor_breach: Optional[bool] = None,
) -> Optional[int]:
    """The breakeven floor a loss-sale may not cross, or None when no floor
    applies (exits disabled, exempt trigger, or no entry price to anchor).

    Returned separately from the blocked check so the pricing path can
    *clamp* a swept limit at the floor instead of suppressing the whole
    candidate — an IOC at limit=floor can only fill at >= floor, which
    preserves the floor's intent while converting exits whose worst-case
    bound dipped below it (2026-10-20 KXXRP15M-2315: three EDGE_DECAY
    profit-takers missed on a falling book and the position rode -40c)."""
    if not profit_only_exits_enabled():
        return None
    _tr = getattr(trigger_reason, "value", trigger_reason)
    _exempt = LOSS_SELL_EXEMPT_TRIGGERS
    if not loss_exits_enabled():
        _exempt = _exempt - _PRICE_DEPTH_LOSS_TRIGGERS
        # 2026-10-21: no-edge salvage carve-out — a bounded-lane entry
        # (claimed entry_edge <= 0) regains exempt status for price-depth
        # loss triggers so the tail floor's swept IOC is not pinned to a
        # breakeven/hold-value floor it never had a thesis for.  See
        # no_edge_loss_salvage_enabled.
        if (
            str(_tr).upper() in _PRICE_DEPTH_LOSS_TRIGGERS
            and no_edge_loss_salvage_enabled()
        ):
            try:
                if entry_edge is not None and float(entry_edge) <= 0.0:
                    return None
            except (TypeError, ValueError):
                pass
        # 2026-11-03: absolute-floor salvage for model-edge entries.
        # ``tail_floor_breach`` is set only when the monitor's absolute
        # floor test (bid <= floor_cents, not the drop test) fired —
        # see model_edge_tail_floor_salvage_enabled.
        if (
            str(_tr).upper() in _PRICE_DEPTH_LOSS_TRIGGERS
            and tail_floor_breach
            and model_edge_tail_floor_salvage_enabled()
        ):
            return None
    if str(_tr).upper() in _exempt:
        return None
    if entry_price_cents is None:
        return None
    entry_price = float(entry_price_cents)
    _no_edge_entry = False
    try:
        _no_edge_entry = entry_edge is not None and float(entry_edge) <= 0.0
    except (TypeError, ValueError):
        _no_edge_entry = False
    floor = entry_price
    if (
        _no_edge_entry
        and hold_value_cents is not None
    ):
        floor = max(
            1,
            min(
                entry_price,
                float(hold_value_cents)
                - _env_int("MERID_LOSS_SELL_PROBE_MARGIN_CENTS", 2),
            ),
        )
    elif peak_price_cents is not None:
        peak = float(peak_price_cents)
        arm = _env_int("MERID_BREAKEVEN_RATCET_ARM_CENTS", 8)
        if peak >= entry_price + arm:
            floor = max(
                entry_price,
                peak - _env_int("MERID_BREAKEVEN_RATCET_TRAIL_CENTS", 12),
            )
    return floor


def _stop_sweep_cents(trigger_reason: Any) -> int:
    """Permitted below-bid sweep for the exit limit, in cents.

    A sell limit below the observed bid still fills at the best bid — the
    sweep depth only bounds how far the book may slide during submit latency
    before the order stops converting.  Catastrophic salvage (LOSS_CAP) is
    allowed a deeper sweep (``MERID_LOSS_CAP_SWEEP_CENTS``, default 6c):
    2026-10-20 KXBTC15M-2230 priced limit=44 vs bid=47, the book fell below
    44 in ~1.5s, the IOC missed, and the position settled ~0 (-78c).  A 6c
    sweep converts books that fall ~2x as far in transit while still filling
    at best bid when the book holds.
    """
    _name = str(getattr(trigger_reason, "value", trigger_reason) or "").upper()
    if _name == "LOSS_CAP":
        return max(
            STOP_MAX_SLIPPAGE_CENTS,
            _env_int("MERID_LOSS_CAP_SWEEP_CENTS", 6),
        )
    if _name == "EDGE_DECAY":
        # Thesis-death exits get the same deeper sweep as salvage:
        # 2026-10-20 KXXRP15M-2315 fired three profit-takers at limits
        # 63-67 into a falling book — all missed at the 3c cap, and the
        # position rode to a 21c dump (-40c).  The limit is a bound, not
        # the price; deeper converts more on a moving book.
        return max(
            STOP_MAX_SLIPPAGE_CENTS,
            _env_int("MERID_EDGE_DECAY_SWEEP_CENTS", 6),
        )
    return STOP_MAX_SLIPPAGE_CENTS


def _candidate_floor_entry_edge(candidate: "StopCandidate") -> Optional[float]:
    """Entry-edge signal for the breakeven floor, combining the stamped
    entry-time claims (``claimed_entry_edge_pct`` — the lane's advertised
    *net* edge; ``claimed_entry_edge`` — the gross model-vs-market delta the
    exit resolver passes from the position record) and falling back to the
    candidate's model-fair-vs-entry delta.  Only the sign is consumed
    downstream, so the *minimum* of the available claims is returned: any
    non-positive stamp marks a no-edge / underwater entry where the "trust
    the model, ride to settlement" thesis does not apply, and the floor
    drops to ~fair value instead of pinning to entry.  2026-10-20
    KXBTC15M-2230: entry_edge was stamped but never wired here — EDGE_DECAY
    at bid 74c vs entry 78c was suppressed and the position rode to ~0
    (-78c).  2026-10-21 XRP NO@89 / SOL NO@90: gross ``entry_edge`` was
    positive (+0.006) on a maker fill at the bid while the lane's net claim
    was -2.9c — reading the gross stamp alone classified a bounded-lane
    admission as model-edge and suppressed every salvage."""
    claims = [
        v
        for v in (
            getattr(candidate, "claimed_entry_edge_pct", None),
            getattr(candidate, "claimed_entry_edge", None),
        )
        if v is not None
    ]
    if claims:
        try:
            return min(float(v) for v in claims)
        except (TypeError, ValueError):
            pass
    return getattr(candidate, "entry_edge_cents", None)


def _candidate_no_edge_claim(candidate: "StopCandidate") -> bool:
    """True when the candidate's *stamped entry claims* are non-positive —
    a bounded-lane (pinned_fav / quota / probe) admission that never carried
    a ride-to-settlement thesis.

    2026-11-25: unlike ``_candidate_floor_entry_edge`` this deliberately
    ignores the ``entry_edge_cents`` current-edge fallback — the bypass must
    identify the admission cohort, not a temporarily-underwater model-edge
    entry (the dips-recover evidence ``MERID_DISABLE_LOSS_STOPS`` protects).
    """
    claims = [
        v
        for v in (
            getattr(candidate, "claimed_entry_edge_pct", None),
            getattr(candidate, "claimed_entry_edge", None),
        )
        if v is not None
    ]
    if not claims:
        return False
    try:
        return min(float(v) for v in claims) <= 0.0
    except (TypeError, ValueError):
        return False


def _candidate_no_edge_salvage_armed(candidate: "StopCandidate") -> bool:
    """True when this candidate is a re-armable no-edge price-depth salvage:
    LOSS_CAP/HARD_STOP trigger + salvage carve-out enabled + stamped
    non-positive entry claims.  Consulted at every ``loss_stops_disabled``
    choke point so the scoped bypass stays consistent."""
    return (
        str(getattr(candidate, "trigger_reason", "") or "").upper()
        in _PRICE_DEPTH_LOSS_TRIGGERS
        and no_edge_loss_salvage_enabled()
        and _candidate_no_edge_claim(candidate)
    )


# Settlement-aware phase constants (seconds).
SETTLEMENT_CLOSE_BUFFER_SECONDS = _env_int(
    "MERID_SETTLEMENT_CLOSE_BUFFER_SECONDS", 60
)
STOP_NO_NORMAL_STOP_BELOW_SECONDS = _env_int(
    "MERID_STOP_NO_NORMAL_STOP_BELOW_SECONDS", 90
)
STOP_STRONG_INVALIDATION_BELOW_SECONDS = _env_int(
    "MERID_STOP_STRONG_INVALIDATION_BELOW_SECONDS", 300
)


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class StopCandidate:
    """Immutable stop-candidate event.

    All size/position fields use signed-YES centi-contracts (positive = long
    YES, negative = long NO).  `held_contract` is derived from the sign.
    """

    market_ticker: str
    trigger_reason: str
    position_from_exchange_cc: int
    source_book_sequence: Optional[int] = None
    source_book_age_ms: Optional[int] = None
    fair_value_cents: Optional[int] = None
    executable_exit_cents: Optional[int] = None
    predicted_net_pnl_cents: Optional[float] = None
    total_exit_cost_cents: Optional[int] = None
    hysteresis_cents: Optional[int] = None
    consecutive_edge_below: int = 0
    quote_age_ms: Optional[int] = None
    position_snapshot_age_ms: Optional[int] = None
    seconds_to_expiry: Optional[float] = None
    candidate_id: str = field(default_factory=lambda: f"sc-{uuid.uuid4().hex[:12]}")
    created_at: float = field(default_factory=time.time)
    model_fair_value_cents: Optional[int] = None  # P(YES) from external/model, in cents
    entry_price_cents: Optional[int] = None
    held_contract: Optional[Literal["yes", "no"]] = None

    # Edge-decay telemetry (2026-08-25): record entry/current edge and the
    # derived hybrid stop level so the 7-day backtest can replay the decision.
    entry_edge_cents: Optional[int] = None
    current_edge_cents: Optional[int] = None
    edge_decay_exit_cents: Optional[int] = None
    stop_level_cents: Optional[int] = None
    # 2026-10-20: breakeven-floor inputs the submission path was missing.
    # ``peak_price_cents`` is the held-side high watermark (own-side price
    # space) so the ratchet arm can raise the floor on round-tripping
    # winners.  ``claimed_entry_edge`` is the position's stamped entry-time
    # claim (the lane's advertised edge, sign only) — distinct from
    # ``entry_edge_cents`` which is model-fair minus entry at candidate time.
    peak_price_cents: Optional[int] = None
    claimed_entry_edge: Optional[float] = None
    # 2026-10-21: the lane's advertised *net* entry claim
    # (``Position.entry_edge_pct`` — negative for bounded-negative-EV
    # admissions such as pinned_fav/quota).  ``claimed_entry_edge`` alone is
    # the gross model-vs-market delta, which is positive for maker fills
    # executed at the bid even when the admission's net claim was negative —
    # XRP NO@89 (entry_edge=+0.0062, entry_edge_pct=-2.89) read as a
    # model-edge position and the no-edge salvage floor never applied.
    claimed_entry_edge_pct: Optional[float] = None
    # 2026-11-03: set only when the monitor's absolute tail-floor test
    # (bid <= floor_cents, not the drop test) fired this candidate.  The
    # floor resolver uses it to exempt terminal-collapse salvage from the
    # breakeven floor for model-edge entries — see
    # model_edge_tail_floor_salvage_enabled.
    tail_floor_breach: Optional[bool] = None
    # 2026-10-17: issuing controller identity for structured emergency
    # authorization (validated by the execution firewall; never the reason
    # text).  Defaults to the position monitor, which builds all current
    # candidates.
    authorization_source: Optional[str] = None

    def __post_init__(self) -> None:
        # Derive the held contract deterministically from the signed position.
        if self.held_contract is None and self.position_from_exchange_cc is not None:
            side, _ = from_signed_yes_exposure(self.position_from_exchange_cc)
            object.__setattr__(self, "held_contract", side)

    @property
    def held_contracts_cc(self) -> int:
        return abs(self.position_from_exchange_cc)

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "candidate_id": self.candidate_id,
            "created_at": self.created_at,
            "market_ticker": self.market_ticker,
            "trigger_reason": self.trigger_reason,
            "position_from_exchange_cc": self.position_from_exchange_cc,
            "held_contract": self.held_contract,
            "source_book_sequence": self.source_book_sequence,
            "source_book_age_ms": self.source_book_age_ms,
            "fair_value_cents": self.fair_value_cents,
            "model_fair_value_cents": self.model_fair_value_cents,
            "executable_exit_cents": self.executable_exit_cents,
            "predicted_net_pnl_cents": self.predicted_net_pnl_cents,
            "total_exit_cost_cents": self.total_exit_cost_cents,
            "hysteresis_cents": self.hysteresis_cents,
            "consecutive_edge_below": self.consecutive_edge_below,
            "quote_age_ms": self.quote_age_ms,
            "position_snapshot_age_ms": self.position_snapshot_age_ms,
            "seconds_to_expiry": self.seconds_to_expiry,
            "entry_price_cents": self.entry_price_cents,
            "entry_edge_cents": self.entry_edge_cents,
            "current_edge_cents": self.current_edge_cents,
            "edge_decay_exit_cents": self.edge_decay_exit_cents,
            "stop_level_cents": self.stop_level_cents,
            "peak_price_cents": self.peak_price_cents,
            "claimed_entry_edge": self.claimed_entry_edge,
            "claimed_entry_edge_pct": self.claimed_entry_edge_pct,
            "tail_floor_breach": self.tail_floor_breach,
            "authorization_source": self.authorization_source,
        }
        return d

    def to_log_line(self) -> str:
        return json.dumps(self.to_dict(), default=str)


# ── Ledger ────────────────────────────────────────────────────────────────────

@dataclass
class StopCandidateLedger:
    """In-memory ledger of stop candidates.  Not a durable store; logs persist."""

    _candidates: List[StopCandidate] = field(default_factory=list)
    _submissions: List[Dict[str, Any]] = field(default_factory=list)

    def record(self, candidate: StopCandidate) -> None:
        self._candidates.append(candidate)
        logger.warning(
            "[STOP-CANDIDATE] %s (submission gated by stop_submission_enabled())",
            candidate.to_log_line(),
        )
        try:
            self._persist(candidate)
        except Exception as exc:
            logger.debug("[STOP-CANDIDATE] failed to persist: %s", exc)

    def record_submission(
        self,
        candidate: StopCandidate,
        result: Any,
        *,
        submitted_price_cents: Optional[int] = None,
        reference_bid_cents: Optional[int] = None,
    ) -> None:
        fill_price_cents = None
        for attr in ("avg_fill_price_cents", "fill_price_cents", "price_cents"):
            val = getattr(result, attr, None)
            if val is not None:
                try:
                    fill_price_cents = float(val)
                    break
                except (TypeError, ValueError):
                    pass
        realized_slippage_cents = (
            reference_bid_cents - fill_price_cents
            if (reference_bid_cents is not None and fill_price_cents is not None)
            else None
        )
        record = {
            "candidate_id": candidate.candidate_id,
            "submitted_at": time.time(),
            "trigger_price_cents": candidate.executable_exit_cents,
            "reference_bid_cents": reference_bid_cents,
            "submitted_price_cents": submitted_price_cents,
            "fill_price_cents": fill_price_cents,
            "realized_slippage_cents": realized_slippage_cents,
            "result": _serialize_result(result),
        }
        self._submissions.append(record)
        logger.info(
            "[STOP-CANDIDATE-SUBMISSION] candidate=%s status=%s submitted=%sc fill=%sc slippage=%sc",
            candidate.candidate_id,
            getattr(result, "status", "unknown"),
            submitted_price_cents,
            fill_price_cents,
            realized_slippage_cents,
        )

    def record_residual_decision(
        self, candidate: StopCandidate, record: Dict[str, Any]
    ) -> None:
        """Persist a post-rejection residual-exposure decision.

        Every rejected protective exit ends in exactly one durable state:
        ``DEGRADED_EXIT_APPROVED`` (submitted / observe-only), or
        ``HOLD_TO_SETTLEMENT_APPROVED`` / ``RESIDUAL_RISK_BREACH``.  The
        record keeps the trigger, fair value, executable VWAP, both price
        bounds, and the submitted limit so stop-to-settlement counterfactuals
        can score the decision ex post.
        """
        entry = {
            "record_type": "residual_decision",
            "candidate_id": candidate.candidate_id,
            "recorded_at": time.time(),
            **record,
        }
        self._submissions.append(entry)
        log = logger.warning
        if record.get("decision") == "RESIDUAL_RISK_BREACH":
            log = logger.critical
        log(
            "[STOP-RESIDUAL-%s] candidate=%s ticker=%s trigger=%s "
            "fair=%sc vwap=%sc basis=%s",
            record.get("decision", "UNKNOWN"),
            candidate.candidate_id,
            candidate.market_ticker,
            candidate.trigger_reason,
            record.get("fair_value_cents"),
            record.get("degraded_vwap_cents"),
            record.get("basis"),
        )
        try:
            log_dir = Path(__file__).resolve().parents[3] / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / "stop_candidates.jsonl"
            from utils.async_jsonl_writer import get_async_jsonl_writer
            get_async_jsonl_writer(log_file).append(entry)
        except Exception as exc:
            logger.debug("[STOP-CANDIDATE] failed to persist residual decision: %s", exc)

    def recent(self, n: int = 100) -> List[StopCandidate]:
        return self._candidates[-n:]

    def _persist(self, candidate: StopCandidate) -> None:
        """Append to a dedicated stop-candidate log for replay analysis."""
        log_dir = Path(__file__).resolve().parents[3] / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "stop_candidates.jsonl"
        record = candidate.to_dict()
        record["_recorded_at"] = time.time()
        from utils.async_jsonl_writer import get_async_jsonl_writer
        get_async_jsonl_writer(log_file).append(record)


_ledger = StopCandidateLedger()


def get_stop_candidate_ledger() -> StopCandidateLedger:
    return _ledger


def record_stop_candidate(candidate: StopCandidate) -> None:
    get_stop_candidate_ledger().record(candidate)


# ── Signal dispositions (2026-11-02 audit repair) ────────────────────────────
# The candidate record proves a sell signal existed; this record proves what
# the system did with it.  Audit finding: suppression reasons lived only in
# the returned OrderResult + a log line, so SELL_SIGNALLED evaluations had no
# joinable downstream outcome.  ``intent_id``/``client_order_id`` reproduce the
# deterministic identities used at order construction so the disposition joins
# ``exit_order_attempts.exit_intent_id`` and router rows without new plumbing.

SIGNAL_DISPOSITION_APPROVED = "approved"
SIGNAL_DISPOSITION_SUPPRESSED = "suppressed"
SIGNAL_DISPOSITION_UNRESOLVED = "unresolved"
SIGNAL_DISPOSITION_ERROR = "error"
# A SELL-signalled evaluation whose consumer is observe-only by design (the
# settlement-aligned shadow eval inside _evaluate_stop_loss).  The eval record
# exists in exit_evaluations.jsonl with would_submit=true; this disposition
# records that no dispatch was *expected*, preventing shadow approvals from
# being misread as dropped handoffs.
SIGNAL_DISPOSITION_OBSERVE_ONLY = "observe_only"

# Persistence-failure diagnostic: recording is best-effort and never alters
# the execution result.  A failed write is NOT silent — it increments this
# counter and logs a warning.  `approved` means the candidate passed into the
# execution path (e.g. unfilled_ioc is approved with zero fill), not that the
# position exited.
signal_disposition_persist_failures = {"count": 0}


def _signal_disposition_for_result(
    result: Any, error: Optional[BaseException] = None
) -> str:
    if error is not None:
        return SIGNAL_DISPOSITION_ERROR
    status = str(getattr(result, "status", "") or "").lower()
    if status == "rejected":
        return SIGNAL_DISPOSITION_SUPPRESSED
    if status == "submission_unknown":
        return SIGNAL_DISPOSITION_UNRESOLVED
    return SIGNAL_DISPOSITION_APPROVED


def record_signal_disposition(
    candidate: Optional[StopCandidate],
    result: Any = None,
    *,
    disposition: Optional[str] = None,
    reason: Optional[str] = None,
    error: Optional[BaseException] = None,
    fields: Optional[Dict[str, Any]] = None,
) -> None:
    """Append the durable downstream disposition for a stop-candidate signal.

    ``candidate`` may be ``None`` for dispositions that predate candidate
    construction (e.g. observe-only shadow evaluations); ``fields`` then
    carries the identity/inputs directly.  Never raises — observability must
    never block or alter the exit path.
    """
    try:
        _cid = getattr(candidate, "candidate_id", None)
        record = {
            "record_type": "signal_disposition",
            "candidate_id": _cid,
            "recorded_at": time.time(),
            "market_ticker": getattr(candidate, "market_ticker", None),
            "trigger_reason": getattr(candidate, "trigger_reason", None),
            "held_contract": getattr(candidate, "held_contract", None),
            "position_from_exchange_cc": getattr(
                candidate, "position_from_exchange_cc", None),
            "executable_exit_cents": getattr(
                candidate, "executable_exit_cents", None),
            "entry_price_cents": getattr(candidate, "entry_price_cents", None),
            "fair_value_cents": getattr(candidate, "fair_value_cents", None),
            "seconds_to_expiry": getattr(candidate, "seconds_to_expiry", None),
            "intent_id": f"stop_candidate:{_cid}" if _cid else None,
            "client_order_id": f"stopcand_{_cid}"[:64] if _cid else None,
            "disposition": disposition
            or _signal_disposition_for_result(result, error=error),
            "result_status": (
                str(getattr(result, "status", "") or "") or None
            ),
            "reason": reason
            or getattr(result, "reason", None)
            or (str(error) if error is not None else None),
            "error_class": type(error).__name__ if error is not None else None,
        }
        if fields:
            record.update({k: v for k, v in fields.items() if v is not None})
        logger.info(
            "[STOP-SIGNAL-DISPOSITION] candidate=%s ticker=%s trigger=%s "
            "disposition=%s status=%s reason=%s",
            _cid,
            record.get("market_ticker"),
            record.get("trigger_reason"),
            record["disposition"],
            record["result_status"],
            record["reason"],
        )
        log_dir = Path(__file__).resolve().parents[3] / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "stop_candidates.jsonl"
        from utils.async_jsonl_writer import get_async_jsonl_writer
        get_async_jsonl_writer(log_file).append(record)
    except Exception as _disp_exc:
        # Best-effort contract: a recording failure must never replace or mask
        # the execution result, but it is visible — counter + warning, not a
        # silent debug line or a fabricated success record.
        try:
            signal_disposition_persist_failures["count"] += 1
        except Exception:
            pass
        logger.warning(
            "[STOP-SIGNAL-DISPOSITION-FAIL] persist failed for candidate=%s "
            "ticker=%s disposition=%s reason=%s (%s) — signal outcome NOT "
            "durably recorded this attempt",
            getattr(candidate, "candidate_id", "?"),
            getattr(candidate, "market_ticker", "?"),
            disposition,
            reason,
            _disp_exc,
        )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _serialize_result(result: Any) -> Dict[str, Any]:
    if result is None:
        return {}
    if hasattr(result, "to_dict"):
        return result.to_dict()
    if hasattr(result, "__dict__"):
        return {k: v for k, v in result.__dict__.items() if not k.startswith("_")}
    return {"repr": repr(result)}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _safe_int_cents(value: Any) -> Optional[float]:
    """Parse a cent-denominated price without rejecting tapered-tail decimals.

    The historical name is retained for the local call sites; the return is
    exact decimal cents normalized only to the internal 0.0001c representation.
    """
    if value is None:
        return None
    try:
        from merid.event_venues.kalshi.price_grid import quantize_cents_noise

        d = quantize_cents_noise(value)
        if d is None or d <= 0 or d >= 100:
            return None
        return int(d) if d == d.to_integral_value() else float(d)
    except Exception:
        return None


def _kalshi_taker_fee_cents(qty_cc: int, price_cents: int) -> float:
    """Exact active-schedule taker fee in cents for a centi-contract quantity."""
    qty_cc = int(qty_cc)
    price_cents = float(price_cents)
    if qty_cc <= 0 or not (0 < price_cents < 100):
        return 0.0
    from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

    contracts = Decimal(qty_cc) / Decimal("100")
    return float(kalshi_fee_cents_exact(
        Decimal(str(price_cents)) / Decimal("100"), contracts, "taker"
    ))


# ── Edge stop evaluation ──────────────────────────────────────────────────────

def evaluate_edge_stop(
    fair_value_cents: Optional[int],
    executable_exit_cents: Optional[int],
    total_exit_cost_cents: Optional[int] = None,
    hysteresis_cents: Optional[int] = None,
) -> bool:
    """Return True when the model fair value no longer supports holding.

    For a long YES position:
        close_long_yes = fair_yes_cents + total_exit_cost + hysteresis <= best_yes_bid

    For a long NO position the caller must supply the executable NO bid in
    ``executable_exit_cents`` and the NO-side fair value in ``fair_value_cents``.
    """
    if fair_value_cents is None or executable_exit_cents is None:
        return False

    costs = total_exit_cost_cents if total_exit_cost_cents is not None else STOP_EDGE_TOTAL_EXIT_COST_CENTS
    hyst = hysteresis_cents if hysteresis_cents is not None else STOP_EDGE_HYSTERESIS_CENTS

    if not (1 <= executable_exit_cents <= 99):
        return False

    return fair_value_cents + costs + hyst <= executable_exit_cents


def settlement_phase_allows_stop(
    seconds_to_expiry: Optional[float],
    trigger_reason: str,
    consecutive_edge_below: int = 0,
) -> Tuple[bool, str]:
    """Return (allowed, reason) for a stop candidate based on time-to-expiry.

    Time remaining:
    - > 5 min: model/edge stop allowed, requiring persistence.
    - 1-5 min: require stronger invalidation (more consecutive observations).
    - < 60-90 sec: no automatic "normal" stop; only explicit model invalidation
      or operational-risk exit.
    - Within close window: block.
    """
    if seconds_to_expiry is None:
        return True, "no_expiry_info"

    if seconds_to_expiry <= SETTLEMENT_CLOSE_BUFFER_SECONDS:
        return False, f"settlement_close_window:seconds_to_expiry={seconds_to_expiry:.1f}"

    # Explicit price/operational stops do not need edge persistence; they are
    # an unconditional invalidation of the position outside the close window.
    if trigger_reason in PRICE_STOP_TRIGGER_REASONS:
        return True, f"price_stop_allowed:trigger={trigger_reason}"

    if seconds_to_expiry <= STOP_NO_NORMAL_STOP_BELOW_SECONDS:
        if trigger_reason in ("OPERATIONAL_RISK", "STALE_DATA", "POSITION_MISMATCH"):
            return True, f"operational_exit_allowed:seconds_to_expiry={seconds_to_expiry:.1f}"
        return False, f"no_normal_stop_near_expiry:seconds_to_expiry={seconds_to_expiry:.1f}"

    if seconds_to_expiry <= STOP_STRONG_INVALIDATION_BELOW_SECONDS:
        if consecutive_edge_below >= STOP_EDGE_MIN_CONSECUTIVE + 2:
            return True, f"strong_invalidations_sufficient:consecutive={consecutive_edge_below}"
        return False, (
            f"needs_stronger_invalidations_near_expiry:"
            f"consecutive={consecutive_edge_below}"
        )

    if consecutive_edge_below < STOP_EDGE_MIN_CONSECUTIVE:
        return False, f"insufficient_edge_persistence:consecutive={consecutive_edge_below}"

    return True, "model_edge_stop_allowed"


# ── Stop-order invariants ─────────────────────────────────────────────────────

class StopOrderInvariantError(ValueError):
    """A stop-generated order violated a non-negotiable execution invariant."""


def validate_stop_order_invariants(
    order: Any,
    exchange_position_cc: int,
    market_close_time: Optional[datetime] = None,
    quote_age_ms: Optional[int] = None,
    position_snapshot_age_ms: Optional[int] = None,
    now: Optional[datetime] = None,
    seconds_to_expiry: Optional[float] = None,
) -> None:
    """Hard-reject a stop-generated close order that violates invariants.

    ``order`` may be a `CanonicalOrderIntent` or any duck-typed object with the
    required attributes (`market_ticker`, `contract`, `action`, `qty_cc`,
    `reduce_only`, `time_in_force`, `expected_position_before`,
    `expected_position_after`).
    """
    if now is None:
        now = _now_utc()

    market_ticker = getattr(order, "market_ticker", "")

    if not getattr(order, "reduce_only", False):
        raise StopOrderInvariantError(
            f"stop_order_not_reduce_only:ticker={market_ticker}"
        )

    tif = (getattr(order, "time_in_force", "") or "").lower()
    if tif not in {"ioc", "fok", "immediate_or_cancel", "fill_or_kill"}:
        raise StopOrderInvariantError(
            f"stop_order_invalid_tif:ticker={market_ticker}:tif={tif}"
        )

    if exchange_position_cc == 0:
        raise StopOrderInvariantError(
            f"stop_order_flat_position:ticker={market_ticker}"
        )

    qty_cc = int(getattr(order, "qty_cc", 0) or 0)
    if qty_cc <= 0:
        raise StopOrderInvariantError(
            f"stop_order_non_positive_qty:ticker={market_ticker}:qty_cc={qty_cc}"
        )
    if qty_cc > abs(exchange_position_cc):
        raise StopOrderInvariantError(
            f"stop_order_over_close:ticker={market_ticker}:qty={qty_cc}:position={exchange_position_cc}"
        )

    expected_before = int(getattr(order, "expected_position_before", 0) or 0)
    if expected_before != exchange_position_cc:
        raise StopOrderInvariantError(
            f"stop_order_position_before_mismatch:ticker={market_ticker}:"
            f"expected={expected_before}:exchange={exchange_position_cc}"
        )

    expected_after = int(getattr(order, "expected_position_after", 0) or 0)
    if expected_after == 0:
        # Full close: the order must exactly offset the position.
        if qty_cc != abs(exchange_position_cc):
            raise StopOrderInvariantError(
                f"stop_order_partial_full_close:ticker={market_ticker}:qty={qty_cc}:position={exchange_position_cc}"
            )
    elif abs(expected_after) >= abs(exchange_position_cc):
        raise StopOrderInvariantError(
            f"stop_order_did_not_reduce:ticker={market_ticker}:after={expected_after}"
        )
    elif expected_after * exchange_position_cc < 0:
        raise StopOrderInvariantError(
            f"stop_order_flipped_position:ticker={market_ticker}:after={expected_after}"
        )

    # Contract / action must close the held side.  The canonical mapping is:
    #   long YES -> SELL_YES   (contract=yes, action=sell)
    #   long NO  -> SELL_NO    (contract=no,  action=sell)
    held_side, _ = from_signed_yes_exposure(exchange_position_cc)
    order_contract = (getattr(order, "contract", "") or "").lower()
    order_action = (getattr(order, "action", "") or "").lower()

    if order_action != "sell" or order_contract != held_side:
        raise StopOrderInvariantError(
            f"stop_order_wrong_side:ticker={market_ticker}:"
            f"contract={order_contract}:action={order_action}:held={held_side}"
        )

    # Market-close cutoff.
    cutoff_seconds = _env_int("MERID_EXIT_CUTOFF_SECONDS", 60)
    if market_close_time is not None:
        if market_close_time.tzinfo is None:
            market_close_time = market_close_time.replace(tzinfo=timezone.utc)
        if now >= market_close_time - timedelta(seconds=cutoff_seconds):
            raise StopOrderInvariantError(
                f"stop_order_inside_close_cutoff:ticker={market_ticker}:"
                f"time_to_close={(market_close_time - now).total_seconds():.1f}s"
            )
    elif seconds_to_expiry is not None and seconds_to_expiry <= cutoff_seconds:
        raise StopOrderInvariantError(
            f"stop_order_inside_close_cutoff:ticker={market_ticker}:seconds_to_expiry={seconds_to_expiry:.1f}s"
        )

    # Freshness guards.
    if quote_age_ms is not None and quote_age_ms > MAX_EXIT_QUOTE_AGE_MS:
        raise StopOrderInvariantError(
            f"stop_order_stale_quote:ticker={market_ticker}:age_ms={quote_age_ms}"
        )
    if position_snapshot_age_ms is not None and position_snapshot_age_ms > MAX_POSITION_AGE_MS:
        raise StopOrderInvariantError(
            f"stop_order_stale_position_snapshot:ticker={market_ticker}:age_ms={position_snapshot_age_ms}"
        )


def _get_market_state(ticker: str) -> Tuple[Optional[Any], Optional[Any]]:
    """Return (kalshi_state, unified_state) for ``ticker`` if available."""
    try:
        from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
        store = get_kalshi_market_state_store()
        kalshi = store.get(ticker)
        unified = store.get_unified(ticker) if hasattr(store, "get_unified") else None
        return kalshi, unified
    except Exception as exc:
        logger.debug("[STOP-CANDIDATE] market state lookup failed for %s: %s", ticker, exc)
        return None, None


def _get_executable_exit_cents(
    state: Any, held_contract: Literal["yes", "no"]
) -> Optional[int]:
    """Return the best bid for the held contract from market state.

    Divergence-aware: when the WS top-of-book is internally locked
    (bid >= ask) and a fresh REST quote diverges materially, the WS bid is a
    phantom — an exit limit priced off it can never fill (the order asks for
    bids that no longer exist).  A locked top that disagrees with a
    just-fetched REST book is a split-tape artifact, so the fresh REST side
    becomes the executable reference for the held contract's bid.
    """
    if state is None:
        return None

    book = getattr(state, "book", None)

    bid: Optional[int] = None
    if held_contract == "yes":
        # Prefer KalshiMarketState.best_bid_cents (YES bid) or OrderbookSnapshot.
        bid = getattr(state, "best_bid_cents", None)
        if bid is not None:
            bid = _safe_int_cents(bid)
        elif book is not None:
            if hasattr(book, "best_yes_bid"):
                bid = _safe_int_cents(getattr(book, "best_yes_bid"))
            elif getattr(book, "yes_bids", None):
                bid = _safe_int_cents(book.yes_bids[0].price_cents)
    else:
        # Prefer explicit NO bid; otherwise derive from opposing YES ask.
        no_bid = getattr(state, "no_bid_cents", None)
        if no_bid is not None:
            bid = _safe_int_cents(no_bid)
        elif book is not None:
            if getattr(book, "no_bids", None):
                bid = _safe_int_cents(book.no_bids[0].price_cents)
            elif hasattr(book, "best_no_bid"):
                bid = _safe_int_cents(getattr(book, "best_no_bid"))
        if bid is None:
            yes_ask = getattr(state, "best_ask_cents", None) or (
                getattr(book, "best_yes_ask", None)
                if book
                else None
            )
            if yes_ask is not None:
                from merid.event_venues.kalshi.binary_price_space import yes_to_no_price
                bid = _safe_int_cents(yes_to_no_price(yes_ask))

    corrected = _locked_ws_divergent_rest_bid(state, held_contract)
    if corrected is not None and bid is not None and corrected != bid:
        logger.warning(
            "[EXIT-QUOTE-DIVERGENT] held=%s ws_bid=%sc rest_bid=%sc — "
            "locked WS top diverges from fresh REST; pricing exit off REST",
            held_contract, bid, corrected,
        )
        return corrected
    if corrected is not None and bid is None:
        return corrected
    return bid


def _get_depth_marginal_exit_cents(
    state: Any,
    held_contract: Literal["yes", "no"],
    qty_cc: int,
) -> Optional[int]:
    """Price of the deepest held-side bid level needed to fill ``qty_cc``.

    2026-10-16 (loss audit): ``bid - STOP_MAX_SLIPPAGE_CENTS`` anchors the
    limit to top-of-book only — a BTC hard stop at limit=44 was rejected by
    the execution firewall as ``limit_not_executable:limit=44:vwap=43`` and
    filled ~15s later at 40c, materially worsening the loss.  Walking the
    actual depth tells the submit path the price an aggressive IOC must
    reach to consume the full quantity: the deepest walked level.  Returns
    None when the level ladder is unreadable or insufficient (the firewall
    independently rejects insufficient depth either way).
    """
    if state is None or qty_cc <= 0:
        return None
    book = getattr(state, "book", None)
    raw_levels = None
    if book is not None:
        raw_levels = getattr(book, f"{held_contract}_bids", None) or None
    if raw_levels is None:
        raw_levels = getattr(state, f"{held_contract}_bids", None) or None
    if not raw_levels:
        return None
    remaining = Decimal(qty_cc) / Decimal("100")
    for lvl in raw_levels:
        try:
            if isinstance(lvl, (tuple, list)) and len(lvl) >= 2:
                price, size = float(lvl[0]), float(lvl[1])
            elif hasattr(lvl, "price_cents") and hasattr(lvl, "size"):
                price, size = float(lvl.price_cents), float(lvl.size)
            else:
                continue
        except (TypeError, ValueError):
            continue
        if size <= 0 or price <= 0:
            continue
        remaining -= Decimal(size)
        if remaining <= 0:
            return price
    return None


def _locked_ws_divergent_rest_bid(
    state: Any, held_contract: Literal["yes", "no"]
) -> Optional[int]:
    """Return the fresh REST-derived bid for the held contract when the WS
    top-of-book is locked AND diverges from a fresh REST quote beyond
    ``MERID_EXIT_QUOTE_DIVERGENCE_CENTS`` (default 3c); else ``None``.

    A locked WS top (bid >= ask) that disagrees with a just-fetched REST book
    means the local ladder lost a repricing burst — the same corruption class
    the entry router treats as a split-tape artifact.  For exits the failure
    is asymmetric: pricing a reduce-only sell off a phantom bid produces an
    IOC that asks for prices no longer on the exchange and can never fill.
    """
    try:
        ws_bid = getattr(state, "last_ws_bid_cents", None)
        ws_ask = getattr(state, "last_ws_ask_cents", None)
        if ws_bid is None or ws_ask is None or float(ws_bid) < float(ws_ask):
            return None  # unlocked or absent WS top — not the locked-book case

        rest_bid = getattr(state, "last_rest_bid_cents", None)
        rest_ask = getattr(state, "last_rest_ask_cents", None)
        rest_ts = float(getattr(state, "last_rest_quote_update_ts", 0.0) or 0.0)
        max_rest_age_s = float(os.environ.get("MERID_EXIT_QUOTE_REST_MAX_AGE_S", "5.0"))
        if (
            rest_bid is None
            or rest_ask is None
            or rest_ts <= 0
            or (time.monotonic() - rest_ts) > max_rest_age_s
        ):
            return None

        from merid.event_venues.kalshi.binary_price_space import yes_to_no_price
        ws_held_bid = float(ws_bid) if held_contract == "yes" else float(yes_to_no_price(ws_ask))
        rest_held_bid = float(rest_bid) if held_contract == "yes" else float(yes_to_no_price(rest_ask))
        div_cap = int(os.environ.get("MERID_EXIT_QUOTE_DIVERGENCE_CENTS", "3"))
        if abs(ws_held_bid - rest_held_bid) <= div_cap:
            return None
        return rest_held_bid
    except Exception:
        return None


def _model_fair_value_max_age_s() -> float:
    # 2026-12-14: tighten default from 120s to 15s — model fair values older than this
    # are structurally stale for 15-minute binaries and produce phantom overpay exits.
    try:
        return max(1.0, float(os.environ.get("MERID_MODEL_FAIR_VALUE_MAX_AGE_MS", "15000")) / 1000.0)
    except Exception:
        return 15.0


# Volatility sources that mean "no real volatility estimate was resolved" —
# a probability built on a default/requested/fallback vol is a prior, not a
# settlement-aligned valuation, and cannot anchor a sell-vs-hold comparison.
# Mirrors settlement_aligned_exit._UNTRUSTED_VOL_SOURCES (kept local to avoid
# a circular import through the exit-pipeline module).
_UNTRUSTED_MODEL_VOL_SOURCES = frozenset({
    "",
    "default",
    "requested",
    "fallback",
    "unknown",
    "n/a",
    "none",
})


def _model_vol_source_trusted(state: Any) -> bool:
    """True when the state's vol provenance describes a resolved estimate.

    ``realized``/``market_implied``/``env_override`` (and their ``_clamped``
    variants) count as resolved; missing, default, requested, or fallback
    sources do not.  A state that never received a model publish has no
    provenance at all — that is untrusted, not neutral.
    """
    source = getattr(state, "annualized_vol_source", None)
    if source is None:
        source = getattr(state, "vol_source", None)
    if source is None:
        source = getattr(state, "model_vol_source", None)
    base = str(source or "").lower()
    if base.endswith("_clamped"):
        base = base[: -len("_clamped")]
    return base not in _UNTRUSTED_MODEL_VOL_SOURCES


def _fresh_model_prob(state: Any, prob_attr: str, ts_attr: str) -> Optional[float]:
    """Return a fresh, in-range model probability publication or None."""
    prob = getattr(state, prob_attr, None)
    if prob is None:
        return None
    try:
        prob_ts = float(getattr(state, ts_attr, 0.0) or 0.0)
        age_s = time.time() - prob_ts if prob_ts > 0 else float("inf")
        if age_s > _model_fair_value_max_age_s():
            return None
        p = float(prob)
        if not 0.0 < p < 1.0:
            return None
        return p
    except Exception:
        return None


def _get_model_fair_value_cents(state: Any, held_contract: Literal["yes", "no"]) -> Optional[int]:
    """Return *model-derived* fair value in the held contract's price space.

    Like ``_get_fair_value_cents`` but deliberately skips the ``implied_prob``
    fallback: implied probability is market-derived, so anchoring a
    sell-vs-hold comparison to it is tautological (bid ~= implied implies the
    "overpay" threshold is unreachable or arbitrary).  Only genuinely
    independent model outputs are valid fair anchors for take-profit and
    edge-realization gates.

    Precedence:

      1. ``settlement_fair_prob`` — the final-60-second RTI-average
         distribution published when ``MERID_SETTLEMENT_DISTRIBUTION_V2``
         is enabled; this is the same fair reference that authorized the
         entry, so exit math stays contract-true (banked samples included).
      2. ``model_fair_prob`` — point-expiry Bachelier probability.
      3. ``external_fair_value`` — independently produced model output.

    Model-derived values are only trusted when the state's resolved
    volatility provenance is a real estimate (``_model_vol_source_trusted``)
    — the same bar the EV exit gate applies via ``model_inputs_ok``.
    """
    unified = state
    if _model_vol_source_trusted(unified):
        for prob_attr, ts_attr in (
            ("settlement_fair_prob", "settlement_fair_prob_ts"),
            ("model_fair_prob", "model_fair_prob_ts"),
        ):
            p = _fresh_model_prob(unified, prob_attr, ts_attr)
            if p is not None:
                yes_fair = float(Decimal(str(p)) * Decimal("100"))
                if 1 <= yes_fair <= 99:
                    return yes_fair if held_contract == "yes" else float(yes_to_no_price(yes_fair))

    if hasattr(unified, "external_fair_value") and unified.external_fair_value is not None:
        try:
            yes_fair = float(Decimal(str(unified.external_fair_value)) * Decimal("100"))
            if not 1 <= yes_fair <= 99:
                return None
            if held_contract == "yes":
                return yes_fair
            return float(yes_to_no_price(yes_fair))
        except Exception:
            pass

    return None


def _get_fair_value_provenance(state: Any, held_contract: Literal["yes", "no"]) -> Dict[str, Any]:
    """Resolve the continuation fair value plus which source supplied it.

    Same precedence and short-circuit semantics as ``_get_fair_value_cents`` —
    that function is now a thin wrapper so the two cannot drift:

      1. ``settlement_fair_prob`` fresh within ``_model_fair_value_max_age_s()``
         — the final-60-second RTI-average distribution fair that authorized
         the entry under ``MERID_SETTLEMENT_DISTRIBUTION_V2``.
      2. ``model_fair_prob`` fresh within ``_model_fair_value_max_age_s()``
         (stale/out-of-range falls through).  Both model-derived branches
         additionally require ``_model_vol_source_trusted`` — a probability
         built on an unresolved vol is a prior, not a valuation.
      3. ``external_fair_value`` (present-but-out-of-range stops resolution).
      4. ``implied_prob`` — book mid (present-but-out-of-range stops).

    Reporting only — identical return values.  Provenance fields: ``source``
    (``settlement_fair_prob`` | ``model_fair_prob`` | ``external_fair_value`` |
    ``implied_prob`` | ``none``), ``model_available``/``model_fresh``
    (publication presence and staleness, independent of whether it won),
    ``model_asof_ts`` / ``model_age_ms`` where a publication timestamp
    exists, and ``fallback_reason`` for why a higher-precedence source did
    not win.
    """
    out: Dict[str, Any] = {
        "value_cents": None,
        "source": "none",
        "model_available": False,
        "model_fresh": False,
        "model_asof_ts": None,
        "model_age_ms": None,
        "fallback_reason": None,
    }
    unified = state

    vol_trusted = _model_vol_source_trusted(unified)
    for prob_attr, ts_attr in (
        ("settlement_fair_prob", "settlement_fair_prob_ts"),
        ("model_fair_prob", "model_fair_prob_ts"),
    ):
        model_val = getattr(unified, prob_attr, None)
        if model_val is None:
            continue
        try:
            prob_ts = float(getattr(unified, ts_attr, 0.0) or 0.0)
            age_s = time.time() - prob_ts if prob_ts > 0 else float("inf")
            out["model_available"] = True
            if out["model_asof_ts"] is None and prob_ts > 0:
                out["model_asof_ts"] = prob_ts
                out["model_age_ms"] = int(age_s * 1000) if age_s != float("inf") else None
            if not vol_trusted:
                if out["fallback_reason"] is None:
                    out["fallback_reason"] = "model_vol_source_untrusted"
                continue
            if age_s <= _model_fair_value_max_age_s():
                out["model_fresh"] = True
                yes_fair = float(Decimal(str(model_val)) * Decimal("100"))
                if 1 <= yes_fair <= 99:
                    out["value_cents"] = yes_fair if held_contract == "yes" else float(yes_to_no_price(yes_fair))
                    out["source"] = prob_attr
                    return out
                if out["fallback_reason"] is None:
                    out["fallback_reason"] = f"{prob_attr}_out_of_range"
            else:
                if out["fallback_reason"] is None:
                    out["fallback_reason"] = f"{prob_attr}_stale"
        except Exception:
            if out["fallback_reason"] is None:
                out["fallback_reason"] = f"{prob_attr}_invalid"
    if out["fallback_reason"] is None and not out["model_available"]:
        out["fallback_reason"] = "model_fair_prob_absent"

    # Unified market state carries external_fair_value as P(YES).
    ext_val = getattr(unified, "external_fair_value", None)
    if ext_val is not None:
        try:
            yes_fair = float(Decimal(str(ext_val)) * Decimal("100"))
            if not 1 <= yes_fair <= 99:
                out["fallback_reason"] = "external_fair_value_out_of_range"
                return out
            out["value_cents"] = yes_fair if held_contract == "yes" else float(yes_to_no_price(yes_fair))
            out["source"] = "external_fair_value"
            return out
        except Exception:
            out["fallback_reason"] = "external_fair_value_invalid"

    # Fall back to implied probability.
    implied_val = getattr(unified, "implied_prob", None)
    if implied_val is not None:
        try:
            yes_fair = float(Decimal(str(implied_val)) * Decimal("100"))
            if not 1 <= yes_fair <= 99:
                out["fallback_reason"] = "implied_prob_out_of_range"
                return out
            out["value_cents"] = yes_fair if held_contract == "yes" else float(yes_to_no_price(yes_fair))
            out["source"] = "implied_prob"
            return out
        except Exception:
            out["fallback_reason"] = "implied_prob_invalid"

    if out["fallback_reason"] is None:
        out["fallback_reason"] = "no_fair_value_source"
    return out


def _get_fair_value_cents(state: Any, held_contract: Literal["yes", "no"]) -> Optional[int]:
    """Return model fair value in the held contract's price space."""
    return _get_fair_value_provenance(state, held_contract)["value_cents"]


def _seconds_to_expiry(state: Any) -> Optional[float]:
    return getattr(state, "seconds_to_expiry", None)


def _book_age_ms(state: Any) -> Optional[int]:
    updated = getattr(state, "book_updated_ts", None) or getattr(state, "last_book_update_ts", None)
    if not isinstance(updated, (int, float)) or updated <= 0:
        return None
    age_s = time.monotonic() - updated
    return max(0, int(age_s * 1000))


def _book_sequence(state: Any) -> Optional[int]:
    return getattr(state, "book_sequence", None)


# ── Building a stop candidate from position / market state ────────────────────

def build_stop_candidate(
    market_ticker: str,
    exchange_position_cc: int,
    trigger_reason: str,
    *,
    entry_price_cents: Optional[int] = None,
    fair_value_cents: Optional[int] = None,
    executable_exit_cents: Optional[int] = None,
    kalshi_state: Optional[Any] = None,
    unified_state: Optional[Any] = None,
    quote_age_ms: Optional[int] = None,
    position_snapshot_age_ms: Optional[int] = None,
    consecutive_edge_below: int = 0,
    total_exit_cost_cents: Optional[int] = None,
    hysteresis_cents: Optional[int] = None,
    seconds_to_expiry: Optional[float] = None,
    source_book_sequence: Optional[int] = None,
    hard_stop_cents: Optional[int] = None,
    peak_price_cents: Optional[int] = None,
    claimed_entry_edge: Optional[float] = None,
    claimed_entry_edge_pct: Optional[float] = None,
    tail_floor_breach: Optional[bool] = None,
) -> StopCandidate:
    """Build a `StopCandidate` from live market and position state."""
    # Canonical exposure is always an integer number of centi-contracts.
    exchange_position_cc = int(exchange_position_cc)
    side, qty = from_signed_yes_exposure(exchange_position_cc)
    qty = int(qty)

    # Fair value comes from the unified/model state if available; executable
    # exit comes from the venue order book (kalshi_state) if available.
    fair = fair_value_cents if fair_value_cents is not None else (
        _get_fair_value_cents(unified_state, side) if unified_state
        else (_get_fair_value_cents(kalshi_state, side) if kalshi_state else None)
    )
    executable = executable_exit_cents if executable_exit_cents is not None else (
        _get_executable_exit_cents(kalshi_state, side) if kalshi_state
        else (_get_executable_exit_cents(unified_state, side) if unified_state else None)
    )
    state = unified_state or kalshi_state
    seconds = seconds_to_expiry if seconds_to_expiry is not None else (_seconds_to_expiry(state) if state else None)
    book_age = quote_age_ms if quote_age_ms is not None else (_book_age_ms(state) if state else None)
    book_seq = source_book_sequence if source_book_sequence is not None else (_book_sequence(state) if state else None)

    predicted_pnl = None
    if entry_price_cents is not None and executable is not None and qty > 0:
        # PnL in the held contract's price space, in cents.
        pnl_per = executable - entry_price_cents
        gross_cents = Decimal(qty) * Decimal(pnl_per) / Decimal(100)
        fee_cents = _kalshi_taker_fee_cents(qty, executable)
        predicted_pnl = float(gross_cents - Decimal(str(fee_cents)))

    if total_exit_cost_cents is None:
        total_exit_cost_cents = STOP_EDGE_TOTAL_EXIT_COST_CENTS
    if hysteresis_cents is None:
        hysteresis_cents = STOP_EDGE_HYSTERESIS_CENTS

    # Edge-decay telemetry.  Entry/current edge are in the held contract's price
    # space: positive means the model thought the position had an edge, negative
    # means the model has flipped against the position.  edge_decay_exit is the
    # price at which current edge would be zero (model fair = market price).
    entry_edge = None
    current_edge = None
    edge_decay_exit = None
    stop_level = None
    if fair is not None and entry_price_cents is not None:
        entry_edge = fair - entry_price_cents
    if fair is not None and executable is not None:
        current_edge = fair - executable
        edge_decay_exit = fair
    if hard_stop_cents is not None and edge_decay_exit is not None:
        stop_level = max(hard_stop_cents, edge_decay_exit)
    elif hard_stop_cents is not None:
        stop_level = hard_stop_cents
    elif edge_decay_exit is not None:
        stop_level = edge_decay_exit

    return StopCandidate(
        market_ticker=market_ticker,
        trigger_reason=trigger_reason,
        position_from_exchange_cc=exchange_position_cc,
        held_contract=side,
        source_book_sequence=book_seq,
        source_book_age_ms=book_age,
        fair_value_cents=fair,
        model_fair_value_cents=fair,
        executable_exit_cents=executable,
        predicted_net_pnl_cents=predicted_pnl,
        total_exit_cost_cents=total_exit_cost_cents,
        hysteresis_cents=hysteresis_cents,
        consecutive_edge_below=consecutive_edge_below,
        quote_age_ms=book_age,
        position_snapshot_age_ms=position_snapshot_age_ms,
        seconds_to_expiry=seconds,
        entry_price_cents=entry_price_cents,
        entry_edge_cents=entry_edge,
        current_edge_cents=current_edge,
        edge_decay_exit_cents=edge_decay_exit,
        stop_level_cents=stop_level,
        peak_price_cents=peak_price_cents,
        claimed_entry_edge=claimed_entry_edge,
        claimed_entry_edge_pct=claimed_entry_edge_pct,
        tail_floor_breach=tail_floor_breach,
    )


# ── Submission ────────────────────────────────────────────────────────────────

def _resolve_position_epoch(ticker: str) -> Optional[str]:
    """Best-effort position-epoch identity: entry fill/order id when the
    local position cache can link it.  Falls back to None (the tracker then
    keys on ticker+side, which still dedupes retries of the same exposure)."""
    try:
        from merid.event_venues.kalshi.position_cache import get_position_cache

        cache = get_position_cache()
        if cache is None:
            return None
        pos = cache.get_position(ticker)
        if pos is None:
            return None
        return (
            getattr(pos, "entry_fill_id", None)
            or getattr(pos, "entry_order_id", None)
            or getattr(pos, "client_order_id", None)
        )
    except Exception:
        return None


def _residual_policy_version(candidate: StopCandidate) -> Dict[str, Any]:
    """Version every input to the degraded-exit decision so counterfactual
    comparisons stay honest across later knob changes."""
    from merid.event_venues.kalshi.residual_exit import (
        DEGRADED_MAX_ATTEMPTS,
        DEGRADED_MAX_VWAP_DIVERGENCE_CENTS,
    )

    return {
        "code": "residual_exit_v1",
        "stop_max_slippage_c": STOP_MAX_SLIPPAGE_CENTS,
        "degraded_residual_slip_c": STOP_DEGRADED_RESIDUAL_SLIP_CENTS,
        "degraded_max_attempts": DEGRADED_MAX_ATTEMPTS,
        "degraded_max_vwap_divergence_c": DEGRADED_MAX_VWAP_DIVERGENCE_CENTS,
        "edge_exit_cost_c": (
            candidate.total_exit_cost_cents
            if candidate.total_exit_cost_cents is not None
            else STOP_EDGE_TOTAL_EXIT_COST_CENTS
        ),
        "edge_hysteresis_c": (
            candidate.hysteresis_cents
            if candidate.hysteresis_cents is not None
            else STOP_EDGE_HYSTERESIS_CENTS
        ),
        "degraded_live_enabled": degraded_exit_enabled(),
        "stop_submission_enabled": stop_submission_enabled(),
    }


def _normalize_venue_limit(raw_cents: float, side: str, ticker: Optional[str] = None) -> float:
    """Normalize a computed limit to venue tick bounds.  Kalshi 15m binaries
    price in whole cents on [1, 99]; the degraded bound can never expand the
    permitted loss envelope past the executable range.  ``side`` is the held
    outcome side (``yes``/``no``); the residual exit is always a reduce-only
    *sell* of that side, so the limit is a minimum acceptable price and any
    sub-cent residue must round *up* (a tighter bound).  A plain ``round()``
    could accept a fill up to ~0.5c/contract worse than the computed
    envelope."""
    import math
    del side  # kept for call-site readability; both held sides sell.
    from merid.event_venues.kalshi.price_grid import quantize_price_to_grid_cents
    q = quantize_price_to_grid_cents(raw_cents, direction="up", ticker=ticker)
    if q is None:
        return max(0.1, min(99.9, float(math.ceil(float(raw_cents) - 1e-9))))
    return int(q) if q == q.to_integral_value() else float(q)


async def _maybe_degraded_stop_exit(
    candidate: StopCandidate,
    primary_result: Any,
    *,
    held_side: str,
    held_qty_cc: int,
    parent_entry_fill_id: Optional[str] = None,
) -> None:
    """Residual-exposure branch for a non-executable protective exit.

    A ``limit_not_executable`` rejection is not a terminal state — but a
    decision must be *possible*, not just attempted.  HOLD_APPROVED is
    reserved for the positive case ``fair + costs + hyst <= vwap`` failing;
    missing/unsafe inputs resolve to RESIDUAL_EXIT_DATA_UNAVAILABLE so the
    dashboard never counts a could-not-decide as a chose-to-hold.

    The durable ResidualExitTracker record (ticker:side:epoch) carries
    idempotency: repeated monitor cycles join the same residual, the
    degraded attempt budget is enforced, and exactly one ``dgN`` IOC can
    ever be live per residual.
    """
    reason_str = str(getattr(primary_result, "reason", "") or "")
    is_non_exec = "limit_not_executable" in reason_str.lower()
    vwap_cents = parse_non_executable_vwap_cents(reason_str)
    if not is_non_exec or held_qty_cc <= 0:
        return

    from merid.event_venues.kalshi.residual_exit import (
        DEGRADED_MAX_VWAP_DIVERGENCE_CENTS,
        ResidualStatus,
        get_residual_exit_tracker,
    )

    tracker = get_residual_exit_tracker()
    residual = tracker.get_or_create(
        candidate.market_ticker,
        held_side,
        _resolve_position_epoch(candidate.market_ticker)
        or f"unlinked:{candidate.candidate_id}",
        trigger_id=candidate.candidate_id,
        trigger_reason=candidate.trigger_reason,
        quantity_cc=held_qty_cc,
        settlement_deadline=(
            time.time() + candidate.seconds_to_expiry
            if candidate.seconds_to_expiry is not None
            else None
        ),
    )
    # A held execution lease (degraded IOC awaiting reconciliation) must not
    # be overwritten by a re-entry evaluation.
    if residual.status != ResidualStatus.DEGRADED_EXIT_SUBMITTED.value:
        tracker.transition(
            residual, ResidualStatus.REEVALUATING, reason="post_reject_reeval"
        )

    fair = candidate.fair_value_cents
    enabled = degraded_exit_enabled()
    record: Dict[str, Any] = {
        "ticker": candidate.market_ticker,
        "residual_id": residual.residual_id,
        "trigger_reason": candidate.trigger_reason,
        "held_qty_cc": held_qty_cc,
        "fair_value_cents": fair,
        "degraded_vwap_cents": vwap_cents,
        "primary_reject_reason": reason_str,
        "submitted_limit_cents": getattr(primary_result, "price_cents", None),
        "degraded_exit_enabled": enabled,
        "seconds_to_expiry": candidate.seconds_to_expiry,
        "policy": _residual_policy_version(candidate),
    }

    if residual.status == ResidualStatus.DEGRADED_EXIT_SUBMITTED.value:
        # A prior degraded IOC is still awaiting venue acknowledgement /
        # position reconciliation.  Never issue or relabel on top of an
        # unconfirmed order — record and wait for reconciliation.
        record["decision"] = "DEGRADED_EXIT_PENDING_RECONCILIATION"
        record["basis"] = "degraded_already_submitted"
        get_stop_candidate_ledger().record_residual_decision(candidate, record)
        return

    def _finish(decision: str, basis: str, status: ResidualStatus) -> None:
        record["decision"] = decision
        record["basis"] = basis
        tracker.transition(
            residual, status, reason=basis,
            model_fair_value_cents=fair,
            firewall_vwap_cents=vwap_cents,
            normal_stop_limit_cents=getattr(primary_result, "price_cents", None),
            fresh_bid_cents=record.get("fresh_bid_cents"),
            selected_degraded_limit_cents=record.get("degraded_limit_cents"),
            policy=record["policy"],
        )
        get_stop_candidate_ledger().record_residual_decision(candidate, record)

    # 1. Could-not-decide cases first — a hold label must mean the system
    #    positively concluded hold > exit, never "inputs were untrustworthy".
    if vwap_cents is None or not (1 <= vwap_cents <= 99):
        _finish(
            "RESIDUAL_EXIT_DATA_UNAVAILABLE",
            "firewall_vwap_missing_or_out_of_range",
            ResidualStatus.DATA_UNAVAILABLE,
        )
        return

    if fair is None:
        _finish(
            "RESIDUAL_EXIT_DATA_UNAVAILABLE",
            "no_fair_value",
            ResidualStatus.DATA_UNAVAILABLE,
        )
        return

    # 2. Settlement boundary — no new order attempts inside the close
    #    window; the residual rides to settlement under explicit policy.
    if (
        candidate.seconds_to_expiry is not None
        and candidate.seconds_to_expiry <= SETTLEMENT_CLOSE_BUFFER_SECONDS
    ):
        _finish(
            "HOLD_TO_SETTLEMENT_APPROVED",
            "settlement_close_window",
            ResidualStatus.HOLD_APPROVED,
        )
        return

    # 3. Genuine hold decision: model fair value still above the
    #    depth-weighted exit proceeds net of costs and hysteresis.
    #
    #    2026-10-09 precedence fix: this EV comparison is discretionary and may
    #    only veto discretionary/profit-management triggers.  Mandatory
    #    hard-risk triggers (hard stop, loss cap, expiry liquidation,
    #    emergency flattening) exist precisely for the regime where model fair
    #    value is lagging the book — letting "fair > bid" cancel them converts
    #    a bounded loss into a full-premium settlement loss (BTC-090445 rode
    #    fair=46/bid=38 to 0).  Mandatory triggers skip the hold; the book
    #    checks and attempt budget below still apply.
    if candidate.trigger_reason in _MANDATORY_RISK_TRIGGER_REASONS:
        record["mandatory_fair_bypass"] = True
    elif not evaluate_edge_stop(
        fair,
        vwap_cents,
        candidate.total_exit_cost_cents,
        candidate.hysteresis_cents,
    ):
        _finish(
            "HOLD_TO_SETTLEMENT_APPROVED",
            "fair_above_degraded_exit_value",
            ResidualStatus.HOLD_APPROVED,
        )
        return

    # 4. Degraded exit is economically justified — verify the book is still
    #    describable before spending the attempt budget.
    kalshi2, unified2 = _get_market_state(candidate.market_ticker)
    fresh_bid = _get_executable_exit_cents(unified2 or kalshi2, held_side)
    record["fresh_bid_cents"] = fresh_bid
    if fresh_bid is None or not (1 <= fresh_bid <= 99):
        _finish(
            "RESIDUAL_EXIT_DATA_UNAVAILABLE",
            "no_executable_depth",
            ResidualStatus.DATA_UNAVAILABLE,
        )
        return

    if abs(fresh_bid - vwap_cents) > DEGRADED_MAX_VWAP_DIVERGENCE_CENTS:
        # The rejection-time VWAP no longer describes the live book — the
        # comparison just made is stale evidence, not a decision input.
        _finish(
            "RESIDUAL_EXIT_DATA_UNAVAILABLE",
            "vwap_stale_vs_fresh_book",
            ResidualStatus.DATA_UNAVAILABLE,
        )
        return

    allowed, gate = tracker.may_attempt_degraded(residual)
    if not allowed:
        _finish(
            "RESIDUAL_RISK_BREACH",
            gate,
            ResidualStatus.RISK_BREACH,
        )
        return

    raw_limit = min(vwap_cents, fresh_bid) - STOP_DEGRADED_RESIDUAL_SLIP_CENTS
    degraded_limit = _normalize_venue_limit(raw_limit, held_side, ticker=candidate.market_ticker)
    record["degraded_limit_raw"] = raw_limit
    record["degraded_limit_cents"] = degraded_limit

    # profit_only_v1 breakeven floor: a degraded IOC below the held-side entry
    # still realizes a loss — same suppression as the primary path.  Recorded
    # as an explicit hold so the decision stays auditable.
    if loss_sell_blocked(
        candidate.trigger_reason, degraded_limit, candidate.entry_price_cents,
        hold_value_cents=candidate.fair_value_cents,
        peak_price_cents=candidate.peak_price_cents,
        entry_edge=_candidate_floor_entry_edge(candidate),
        tail_floor_breach=getattr(candidate, "tail_floor_breach", None),
    ):
        _finish(
            "HOLD_TO_SETTLEMENT_APPROVED",
            "breakeven_floor_loss_sell_suppressed",
            ResidualStatus.HOLD_APPROVED,
        )
        return

    if not enabled:
        _finish(
            "DEGRADED_EXIT_APPROVED",
            "observe_only_submission_disabled",
            ResidualStatus.DEGRADED_EXIT_SIMULATED,
        )
        return

    # Last-moment settlement re-check: remaining time may have crossed the
    # close window while this evaluation ran.
    if residual.settlement_deadline is not None and (
        residual.settlement_deadline - time.time() <= SETTLEMENT_CLOSE_BUFFER_SECONDS
    ):
        _finish(
            "HOLD_TO_SETTLEMENT_APPROVED",
            "settlement_close_window_at_submit",
            ResidualStatus.HOLD_APPROVED,
        )
        return

    # Execution lease: claim the attempt durably BEFORE routing so a
    # concurrent cycle or a crash-restart cannot emit a duplicate intent.
    claimed, claim_reason, coid = tracker.claim_degraded_attempt(
        residual,
        client_order_id_prefix=f"stopcand_{candidate.candidate_id}",
        limit_cents=degraded_limit,
    )
    if not claimed:
        _finish("RESIDUAL_RISK_BREACH", claim_reason, ResidualStatus.RISK_BREACH)
        return

    from merid.event_venues.kalshi.order_router import OrderIntent, route_order_async
    from merid.event_venues.kalshi.settlement_aligned_exit import (
        classify_trigger_reason,
    )

    kalshi_side = to_kalshi_side(held_side, "sell")
    attempt_no = residual.degraded_attempt_number
    _dg_qty_fp = Decimal(held_qty_cc) / Decimal("100")
    intent = OrderIntent(
        ticker=candidate.market_ticker,
        side=held_side,
        action="sell",
        price_cents=degraded_limit,
        count=float(_dg_qty_fp),
        count_fp=_dg_qty_fp,
        order_type="limit",
        time_in_force="ioc",
        source="stop_candidate_degraded",
        agent_id="stop_candidate",
        # Distinct identity per attempt — venue-consumed coids cannot repeat,
        # and the residual tracker caps attempt_number at the budget.
        intent_id=(
            f"stop_candidate:{candidate.candidate_id}:dg{attempt_no}"
        ),
        client_order_id=coid,
        kalshi_side=kalshi_side,
        reduce_only=True,
        entry_or_exit="exit",
        exit_reason=_STOP_TRIGGER_TO_EXIT_REASON.get(
            candidate.trigger_reason, "STOP_LOSS"
        ),
        exit_policy_id=f"stop_candidate:{candidate.candidate_id}:degraded",
        reason=(
            f"degraded_stop_exit:{candidate.trigger_reason}:{candidate.candidate_id}"
        ),
        rationale=(
            f"degraded_exit:vwap={vwap_cents}:fair={fair}:{candidate.candidate_id}"
        ),
        snapshot_age_ms=float(candidate.quote_age_ms or 0),
        pre_position_fp=held_qty_cc,
        expected_post_position_fp=0,
        # Same structured authorization as the primary path — a residual
        # degraded exit is the same candidate's retry and must carry the
        # tuple the firewall validates (class/type/source/generation).
        exit_class=classify_trigger_reason(candidate.trigger_reason).value,
        emergency_type=_trigger_emergency_type(candidate.trigger_reason),
        authorization_source=(
            candidate.authorization_source or "position_monitor"
        ),
        position_generation_id=parent_entry_fill_id,
    )
    logger.info(
        "[STOP-DEGRADED-SUBMIT] candidate=%s ticker=%s attempt=%d "
        "vwap=%dc fresh_bid=%dc raw_limit=%.1f limit=%dc qty_cc=%d",
        candidate.candidate_id,
        candidate.market_ticker,
        attempt_no,
        vwap_cents,
        fresh_bid,
        raw_limit,
        degraded_limit,
        held_qty_cc,
    )
    # POSITION-OWNED ARBITER (fail-closed): degraded residual exits are
    # proposals for the same generation — never a parallel submit path.
    from merid.position_management.exit_pipeline import (
        approve_intent, post_route_update,
    )
    from merid.position_management.exit_arbiter import ExitBook as _ExitBook
    from merid.position_management.exit_pipeline import (
        ExitContext as _ExitContext,
        breakeven_floor_cents_for_entry as _breakeven_floor_cents_for_entry,
    )
    _arb_pk = None
    if parent_entry_fill_id:
        _arb_ctx = _ExitContext(
            market_id=candidate.market_ticker,
            generation_id=str(parent_entry_fill_id),
            held_side=str(held_side).lower(),
            remaining_cc=int(held_qty_cc),
            breakeven_floor_cents=_breakeven_floor_cents_for_entry(
                candidate.entry_price_cents or 0,
                Decimal(held_qty_cc) / Decimal("100"),
                ticker=candidate.market_ticker,
            ),
            book=_ExitBook(
                held_side=str(held_side).lower(),
                liquidation_cents=float(
                    vwap_cents or fresh_bid or degraded_limit),
                qty_cc=int(held_qty_cc),
                age_ms=int(candidate.quote_age_ms or 0),
            ),
        )
        _prepared = approve_intent(
            intent, _arb_ctx, issuer="stop_candidate",
        )
        if not _prepared.approved:
            logger.warning(
                "[STOP-ARBITER-DG] candidate=%s ticker=%s degraded exit "
                "suppressed: status=%s detail=%s",
                candidate.candidate_id, candidate.market_ticker,
                _prepared.result.status, _prepared.denial,
            )
            _finish(
                "ARBITER_REJECTED",
                f"{_prepared.result.status}:{_prepared.denial}",
                # Not terminal — the residual stays live for the next
                # re-evaluation cycle (e.g. after the in-flight attempt
                # reconciles or the book changes).
                ResidualStatus.REEVALUATING,
            )
            return
        _arb_pk = f"{_arb_ctx.market_id}|{_arb_ctx.generation_id}"
    else:
        logger.critical(
            "[STOP-ARBITER-DG] candidate=%s ticker=%s: no generation - "
            "router gate will reject degraded exit",
            candidate.candidate_id, candidate.market_ticker,
        )

    # Bound the route call — an unbounded hang or a raised exception leaves
    # the arbiter attempt SUBMITTING (suppressing every later exit for the
    # generation) and the residual lease ambiguous.  On timeout/exception
    # mark the attempt ACK_UNKNOWN and record the ambiguous outcome so
    # reconcile-by-coid decides before the residual re-arms.
    _dg_route_timeout_s = float(
        os.environ.get("MERID_EXIT_ROUTE_TIMEOUT_S", "20"))
    try:
        result = await asyncio.wait_for(
            route_order_async(intent), timeout=_dg_route_timeout_s)
    except asyncio.TimeoutError:
        logger.warning(
            "[STOP-DEGRADED] route_order_async exceeded %.0fs; marking "
            "submission unknown for reconcile: candidate=%s ticker=%s coid=%s",
            _dg_route_timeout_s, candidate.candidate_id,
            candidate.market_ticker, intent.client_order_id,
        )
        if _arb_pk is not None:
            try:
                from merid.position_management.exit_arbiter import (
                    get_exit_arbiter as _get_arb,
                )
                _get_arb().mark_ack_unknown(
                    _arb_pk,
                    note=f"route_timeout_{_dg_route_timeout_s:.0f}s",
                )
            except Exception:
                pass
        record["decision"] = "DEGRADED_EXIT_APPROVED"
        record["basis"] = (
            "degraded_ioc_ambiguous_awaiting_reconciliation:route_timeout")
        get_stop_candidate_ledger().record_residual_decision(candidate, record)
        return
    except Exception as _dg_route_exc:
        logger.warning(
            "[STOP-DEGRADED] route_order_async raised; marking submission "
            "unknown for reconcile: candidate=%s ticker=%s coid=%s error=%s",
            candidate.candidate_id, candidate.market_ticker,
            intent.client_order_id, _dg_route_exc,
        )
        if _arb_pk is not None:
            try:
                from merid.position_management.exit_arbiter import (
                    get_exit_arbiter as _get_arb,
                )
                _get_arb().mark_ack_unknown(
                    _arb_pk, note=f"route_exception:{_dg_route_exc}")
            except Exception:
                pass
        record["decision"] = "DEGRADED_EXIT_APPROVED"
        record["basis"] = (
            "degraded_ioc_ambiguous_awaiting_reconciliation:"
            f"route_exception:{_dg_route_exc}")
        get_stop_candidate_ledger().record_residual_decision(candidate, record)
        return
    if _arb_pk is not None:
        try:
            _dg_fill_cc = int(
                getattr(result, "executed_quantity_cc", 0) or 0)
            _dg_fill = getattr(result, "fill", None) or {}
            post_route_update(
                _arb_pk, result, fill_cc=_dg_fill_cc,
                fill_id=_dg_fill.get("fill_id") or _dg_fill.get("id"),
            )
        except Exception as _arb_post_err:
            logger.debug(
                "[STOP-ARBITER-DG] post_route_update: %s", _arb_post_err)
    record["decision"] = "DEGRADED_EXIT_APPROVED"
    record["basis"] = "degraded_ioc_submitted"
    record["result"] = _serialize_result(result)

    fill = getattr(result, "fill", None) or {}
    # Exact centi-contract fill accounting: a fractional fill (e.g. 0.75) must
    # never be int()-truncated to zero, which would misclassify a real partial
    # close as an unfilled IOC and drop the residual from tracking.
    filled_qty_cc = 0
    _eqc = getattr(result, "executed_quantity_cc", None)
    if _eqc:
        filled_qty_cc = int(_eqc)
    elif isinstance(fill, dict):
        for k in ("quantity_cc", "executed_quantity_cc", "filled_quantity_cc"):
            v = fill.get(k)
            if v is not None:
                try:
                    filled_qty_cc = int(v)
                    break
                except (TypeError, ValueError):
                    pass
        else:
            for k in ("filled_count_fp", "count_fp"):
                v = fill.get(k)
                if v is not None:
                    try:
                        filled_qty_cc = int(Decimal(str(v)) * Decimal("100"))
                        break
                    except Exception:
                        pass
            else:
                for k in ("filled_count", "count"):
                    v = fill.get(k)
                    if v is not None:
                        try:
                            filled_qty_cc = int(Decimal(str(v)) * Decimal("100"))
                            break
                        except Exception:
                            pass
    certainty = str(getattr(result, "submission_certainty", "") or "")
    status = str(getattr(result, "status", "") or "").lower()
    record["filled_qty_cc"] = filled_qty_cc
    record["submission_certainty"] = certainty

    if status == "unknown" or certainty in ("in_flight", "unknown"):
        # Ambiguous outcome: the lease stays held (DEGRADED_EXIT_SUBMITTED)
        # so no further degraded order can be issued until reconciliation
        # observes the true position.
        record["basis"] = "degraded_ioc_ambiguous_awaiting_reconciliation"
    elif filled_qty_cc >= held_qty_cc:
        tracker.transition(
            residual,
            ResidualStatus.CLOSED,
            reason="degraded_ioc_filled",
            remaining_quantity_cc=0,
            venue_acknowledged_quantity=filled_qty_cc,
        )
    elif filled_qty_cc > 0:
        tracker.transition(
            residual,
            ResidualStatus.PARTIALLY_FILLED,
            reason="partial_degraded_fill",
            remaining_quantity_cc=held_qty_cc - filled_qty_cc,
            venue_acknowledged_quantity=filled_qty_cc,
        )
    else:
        # Venue processed the IOC with zero execution (or rejected it): the
        # attempt is spent; the residual is unprotected live risk.
        tracker.transition(
            residual,
            ResidualStatus.RISK_BREACH,
            reason=f"degraded_ioc_unfilled:{status}",
        )
        record["basis"] = f"degraded_ioc_unfilled:{status}"
    get_stop_candidate_ledger().record_residual_decision(candidate, record)


async def _maybe_submit_stop_candidate_impl(
    candidate: StopCandidate,
    *,
    force: bool = False,
) -> Optional[Any]:
    """Convert a validated `StopCandidate` to a reduce-only IOC close order.

    By default this only logs the candidate.  Automatic submission is gated by
    ``MERID_ENABLE_STOP_CANDIDATE_SUBMISSION=true`` or ``force=True``.

    Returns the `OrderResult` if submitted, otherwise an ``OrderResult`` with
    status ``rejected`` and a diagnostic reason.
    """
    # 2026-11-16 operator directive: stop losses disabled.  When
    # ``MERID_DISABLE_LOSS_STOPS=1`` is set, price/loss/thesis stop triggers
    # are suppressed entirely — returning None so the position is never sold
    # by a loss stop and may ride to settlement or exit at profit.  Operational
    # triggers (POSITION_MISMATCH, STALE_DATA, OPERATIONAL_RISK) stay active.
    if loss_stops_disabled() and str(candidate.trigger_reason).upper() in LOSS_STOP_TRIGGER_REASONS:
        # 2026-11-25: scoped re-arm — a no-edge (bounded-lane) price-depth
        # salvage carries stamped non-positive entry claims and bypasses the
        # global disable when MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE=1.
        # Model-edge stops and every other trigger stay suppressed.
        if _candidate_no_edge_salvage_armed(candidate):
            logger.warning(
                "[STOP-CANDIDATE-NO-EDGE-SALVAGE] candidate=%s ticker=%s "
                "trigger=%s - no-edge loss salvage re-armed under "
                "MERID_DISABLE_LOSS_STOPS (bounded-lane admission)",
                candidate.candidate_id,
                candidate.market_ticker,
                candidate.trigger_reason,
            )
        else:
            logger.info(
                "[STOP-CANDIDATE-SUPPRESSED] candidate=%s ticker=%s trigger=%s "
                "- loss/thesis stop suppressed by MERID_DISABLE_LOSS_STOPS; rides to settlement or profit exit",
                candidate.candidate_id,
                candidate.market_ticker,
                candidate.trigger_reason,
            )
            record_stop_candidate(candidate)
            return None

    if not (stop_submission_enabled() or force) or _env_bool("MERID_STOP_SUBMISSION_KILL", False):
        kill = _env_bool("MERID_STOP_SUBMISSION_KILL", False)
        reason = (
            "stop_candidate_submission_kill_switch" if kill
            else "stop_candidate_submission_disabled_until_replay_tests"
        )
        # High-severity alert: a stop fired but no protective exit was sent.
        logger.critical(
            "[ALERT][STOP-CANDIDATE-NOT-SUBMITTED] candidate=%s ticker=%s "
            "trigger=%s position_cc=%d executable_exit_cents=%s reason=%s",
            candidate.candidate_id,
            candidate.market_ticker,
            candidate.trigger_reason,
            candidate.position_from_exchange_cc,
            candidate.executable_exit_cents,
            reason,
        )
        record_stop_candidate(candidate)
        # Return a synthetic rejected result so callers do not misinterpret.
        try:
            from merid.event_venues.kalshi.order_router import OrderResult, TradingMode
            return OrderResult(
                status="rejected",
                mode=TradingMode.PAPER,
                reason=reason,
            )
        except Exception:
            return None

    from merid.event_venues.kalshi.order_intent_contract import (
        OrderIntentValidationError,
        fetch_fresh_signed_yes_exposure,
        normalize_order,
        validate_canonical_intent,
    )
    from merid.event_venues.kalshi.order_router import OrderIntent, OrderResult, TradingMode

    # ── Discretionary trigger classification (2026-09) ───────────────────────
    # A candidate that passes the submission flag is still not authorized to
    # trade live when its trigger is discretionary: all discretionary exits
    # are observe-only until the settlement-aligned EV gate is enabled and
    # validated.  Operational/emergency triggers (reconciliation, expiry
    # liquidation, manual, hard risk) keep their mechanical path.  Unknown
    # triggers fail closed.
    from merid.event_venues.kalshi.settlement_aligned_exit import (
        ExitClass,
        classify_trigger_reason,
        ev_exit_gate_enabled,
    )

    trigger_class = classify_trigger_reason(candidate.trigger_reason)
    if trigger_class == ExitClass.UNKNOWN or (
        trigger_class == ExitClass.DISCRETIONARY and not ev_exit_gate_enabled()
    ):
        reason = (
            "trigger_reason_unclassified"
            if trigger_class == ExitClass.UNKNOWN
            else "discretionary_trigger_observe_only"
        )
        logger.critical(
            "[ALERT][STOP-CANDIDATE-OBSERVE-ONLY] candidate=%s ticker=%s "
            "trigger=%s class=%s - candidate not submitted (reason=%s)",
            candidate.candidate_id,
            candidate.market_ticker,
            candidate.trigger_reason,
            trigger_class.value,
            reason,
        )
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason=reason,
        )

    # ── Ordinary price-stop shadow (2026-10-17) ────────────────────────────
    # HARD_STOP-class price stops are shadow-only while the entry-relative
    # executor is being rebuilt (see SHADOWED_PRICE_STOP_TRIGGERS).  The
    # candidate is durably recorded with everything needed to reconstruct the
    # would-be order — trigger, signed position, entry, executable exit bid,
    # model fair value, TTE — so cohort replay can score what it would have
    # done.  Deliberately NOT conditional on ``force``: a generic boolean must
    # not turn a disabled strategy policy into a live submission.  Emergency
    # liquidation is a separate, explicitly-classified trigger, not a flag.
    if (
        candidate.trigger_reason in SHADOWED_PRICE_STOP_TRIGGERS
        and price_stop_shadow_enabled()
    ):
        logger.warning(
            "[PRICE-STOP-SHADOW] candidate=%s ticker=%s trigger=%s "
            "position_cc=%d entry=%sc exec_exit=%sc fair=%sc tte=%ss - "
            "shadowed; no order submitted",
            candidate.candidate_id,
            candidate.market_ticker,
            candidate.trigger_reason,
            candidate.position_from_exchange_cc,
            candidate.entry_price_cents,
            candidate.executable_exit_cents,
            candidate.fair_value_cents,
            candidate.seconds_to_expiry,
        )
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason=f"price_stop_shadowed:{candidate.trigger_reason}",
        )

    # profit_only_v1 breakeven floor (early stage): the trigger-time executable
    # bid is the ceiling of the exit limit (limit = bid - slippage), so if it
    # is already below entry this candidate can only lock a loss.  Block here
    # before the fresh-exposure REST fetch; a second check at order
    # construction catches limits that cross below entry after repricing.
    if loss_sell_blocked(
        candidate.trigger_reason,
        candidate.executable_exit_cents,
        candidate.entry_price_cents,
        hold_value_cents=candidate.fair_value_cents,
        peak_price_cents=candidate.peak_price_cents,
        entry_edge=_candidate_floor_entry_edge(candidate),
        tail_floor_breach=getattr(candidate, "tail_floor_breach", None),
    ):
        logger.warning(
            "[BREAKEVEN-FLOOR] candidate=%s ticker=%s trigger=%s "
            "exit_bid=%sc < entry=%sc - suppressing loss-sell; "
            "position rides to settlement",
            candidate.candidate_id,
            candidate.market_ticker,
            candidate.trigger_reason,
            candidate.executable_exit_cents,
            candidate.entry_price_cents,
        )
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason="breakeven_floor_loss_sell_suppressed",
        )

    # 1. Fresh exchange position snapshot.
    t0 = time.monotonic()
    exchange_position_cc, position_avg_price_cents, position_side = (
        await fetch_fresh_signed_yes_exposure(
            candidate.market_ticker, timeout=1.0, fallback_to_cache=True
        )
    )

    # 1b. Unknown exposure must FAIL CLOSED.  ``None`` means neither the REST
    # snapshot nor the position cache could establish the venue position —
    # it does NOT mean the account is flat.  Coercing None→0 here silently
    # cancelled protective stops on live positions (2026-10-09 BTC audit:
    # HARD_STOP candidates recorded then dropped via the "flat" branch while
    # -100cc NO rode to a 0 settlement).
    if exchange_position_cc is None:
        logger.critical(
            "[ALERT][STOP-CANDIDATE-POSITION-UNKNOWN] candidate=%s ticker=%s "
            "trigger=%s candidate_position_cc=%d executable_exit_cents=%s - "
            "exchange position unverifiable (REST+cache failed); blocking submission",
            candidate.candidate_id,
            candidate.market_ticker,
            candidate.trigger_reason,
            candidate.position_from_exchange_cc,
            candidate.executable_exit_cents,
        )
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason="stop_candidate_exchange_position_unknown",
        )

    position_snapshot_age_ms = int((time.monotonic() - t0) * 1000)

    # 2. Reconcile against the candidate.
    if exchange_position_cc == 0:
        record_stop_candidate(candidate)
        # Position is flat on the venue — any residual workflow on this
        # ticker has ended (exited, filled elsewhere, or settled).
        try:
            from merid.event_venues.kalshi.residual_exit import get_residual_exit_tracker

            get_residual_exit_tracker().close_for_ticker(candidate.market_ticker)
        except Exception as exc:
            logger.debug("[STOP-CANDIDATE] residual close failed: %s", exc)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason="stop_candidate_exchange_position_flat",
        )

    if exchange_position_cc != candidate.position_from_exchange_cc:
        logger.critical(
            "[STOP-CANDIDATE-RECONCILIATION] ticker=%s system_position=%d exchange_position=%d - "
            "CRITICAL mismatch, blocking stop submission",
            candidate.market_ticker,
            candidate.position_from_exchange_cc,
            exchange_position_cc,
        )
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason="stop_candidate_position_reconciliation_mismatch",
        )

    # 3. Settlement / edge gating.
    allowed, gate_reason = settlement_phase_allows_stop(
        candidate.seconds_to_expiry,
        candidate.trigger_reason,
        candidate.consecutive_edge_below,
    )
    if not allowed:
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason=f"stop_candidate_settlement_gate:{gate_reason}",
        )

    # Edge stops require a model fair value that has crossed the executable
    # liquidation value.  Explicit price/operational stops (e.g.
    # POSITION_MONITOR_STOP) are their own invalidation and skip this gate.
    is_price_stop = candidate.trigger_reason in PRICE_STOP_TRIGGER_REASONS
    if not is_price_stop:
        if candidate.fair_value_cents is None:
            record_stop_candidate(candidate)
            return OrderResult(
                status="rejected",
                mode=TradingMode.PAPER,
                reason="stop_candidate_no_fair_value",
            )

        edge_fired = evaluate_edge_stop(
            candidate.fair_value_cents,
            candidate.executable_exit_cents,
            candidate.total_exit_cost_cents,
            candidate.hysteresis_cents,
        )
        if not edge_fired:
            record_stop_candidate(candidate)
            return OrderResult(
                status="rejected",
                mode=TradingMode.PAPER,
                reason="stop_candidate_edge_not_breached",
            )

    # 4. Build the canonical close order.
    held_side, held_qty_cc = from_signed_yes_exposure(exchange_position_cc)
    if held_qty_cc <= 0:
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason="stop_candidate_no_held_position",
        )

    # Fractional centi-contract positions are first-class exposure: the close
    # order must target the exact remaining quantity via OrderIntent.count_fp.
    # A sub-one-contract position is not dust — it must never be skipped merely
    # because it cannot be expressed in the legacy whole-contract count field.
    qty_cc = min(candidate.held_contracts_cc, held_qty_cc)
    if qty_cc <= 0:
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason="stop_candidate_no_closeable_qty",
        )

    exit_bid = candidate.executable_exit_cents
    if exit_bid is None or not (1 <= exit_bid <= 99):
        # Fall back to best bid on the held side.
        kalshi, unified = _get_market_state(candidate.market_ticker)
        exit_bid = _get_executable_exit_cents(unified or kalshi, held_side)
        if exit_bid is None or not (1 <= exit_bid <= 99):
            record_stop_candidate(candidate)
            return OrderResult(
                status="rejected",
                mode=TradingMode.PAPER,
                reason="stop_candidate_no_executable_price",
            )

    # Bounded liquidation: cross at most STOP_MAX_SLIPPAGE_CENTS through the
    # observed best bid so a stale trigger cannot sweep the book to the floor.
    # 2026-10-16: also cap the limit at the depth-aware marginal level — the
    # deepest bid level the full quantity consumes.  A limit that sits above
    # that level is guaranteed to be rejected by the execution firewall as
    # limit_not_executable, costing one reject->resubmit round-trip while the
    # book falls (BTC stop: limit=44 vs vwap=43 -> -4c and ~15s).  Pricing at
    # the marginal level submits executable on the first attempt; the VWAP
    # fill is no worse than the marginal bound, and the firewall still
    # enforces vwap-vs-best_bid slippage independently.
    _marginal_c: Optional[int] = None
    try:
        _kalshi_st, _unified_st = _get_market_state(candidate.market_ticker)
        _marginal_c = _get_depth_marginal_exit_cents(
            _unified_st or _kalshi_st, held_side, qty_cc
        )
    except Exception:
        _marginal_c = None
    # 2026-10-20: catastrophic salvage sweeps deeper than discretionary stops.
    # A sell limit below the observed bid still fills at the best bid — the
    # extra depth only permits conversion when the book slides through the
    # marginal level during submit latency.  KXBTC15M-2230: LOSS_CAP priced
    # limit=44 vs bid=47, the book fell <44 in ~1.5s, the IOC missed, the
    # floor latched, and the position settled ~0 (-78c).  Deepening the
    # permitted sweep buys fill probability, not worse price.
    _sweep_c = _stop_sweep_cents(candidate.trigger_reason)
    if _marginal_c is not None:
        exit_price = max(1, min(exit_bid - _sweep_c, _marginal_c))
    else:
        exit_price = max(1, exit_bid - _sweep_c)
    _floor_entry = candidate.entry_price_cents
    if _floor_entry is None:
        _floor_entry = position_avg_price_cents
    # 2026-10-20: clamp the swept limit at the resolved floor instead of
    # letting the sweep push it below.  A deeper sweep (LOSS_CAP/
    # EDGE_DECAY) can price the worst-case bound under the floor while the
    # executable bid is still at/above it — an IOC at limit=floor can only
    # fill at >= floor, so clamping converts the exit at the live bid
    # without weakening the floor.  Suppression remains for the real case:
    # the observed bid itself already below the floor.
    _resolved_floor = resolve_loss_sell_floor(
        candidate.trigger_reason,
        _floor_entry,
        hold_value_cents=candidate.fair_value_cents,
        peak_price_cents=candidate.peak_price_cents,
        entry_edge=_candidate_floor_entry_edge(candidate),
        tail_floor_breach=getattr(candidate, "tail_floor_breach", None),
    )
    if (
        _resolved_floor is not None
        and exit_price < _resolved_floor
        and exit_bid >= _resolved_floor
    ):
        exit_price = _resolved_floor
    _cdisp = lambda v: "n/a" if v is None else f"{v}c"
    logger.info(
        "[STOP-CANDIDATE-PRICING] candidate=%s ticker=%s trigger=%s "
        "entry=%s bid=%dc marginal=%s fair=%s entry_edge=%s current_edge=%s "
        "stop_level=%s submitted_limit=%dc slippage_cap=%dc tte=%.1fs",
        candidate.candidate_id,
        candidate.market_ticker,
        candidate.trigger_reason,
        _cdisp(candidate.entry_price_cents),
        exit_bid,
        str(_marginal_c) if _marginal_c is not None else "n/a",
        _cdisp(candidate.fair_value_cents),
        _cdisp(candidate.entry_edge_cents),
        _cdisp(candidate.current_edge_cents),
        _cdisp(candidate.stop_level_cents),
        exit_price,
        STOP_MAX_SLIPPAGE_CENTS,
        candidate.seconds_to_expiry or -1.0,
    )

    # profit_only_v1 breakeven floor: the exit limit is the realized price.
    # If it is below the held-side entry, this candidate would lock a loss —
    # suppress it and let the position ride to settlement.  The candidate is
    # still recorded so the suppression is auditable.
    if loss_sell_blocked(
        candidate.trigger_reason, exit_price, _floor_entry,
        hold_value_cents=candidate.fair_value_cents,
        peak_price_cents=candidate.peak_price_cents,
        entry_edge=_candidate_floor_entry_edge(candidate),
        tail_floor_breach=getattr(candidate, "tail_floor_breach", None),
    ):
        logger.warning(
            "[BREAKEVEN-FLOOR] candidate=%s ticker=%s trigger=%s "
            "exit_limit=%dc < entry=%dc - suppressing loss-sell; "
            "position rides to settlement",
            candidate.candidate_id,
            candidate.market_ticker,
            candidate.trigger_reason,
            exit_price,
            _floor_entry,
        )
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason="breakeven_floor_loss_sell_suppressed",
        )

    kalshi_side = to_kalshi_side(held_side, "sell")

    qty_fp = Decimal(qty_cc) / Decimal("100")
    # Legacy whole-contract fields floor for display only; *_fp fields carry
    # the exact centi-contract quantity into the canonical contract.
    pre_contracts = held_qty_cc // 100
    held_contracts = qty_cc // 100

    # Resolve durable parentage from the local cache so the exit is linked to
    # its entry fill/order.  If the cache is unavailable, the safety exit-reason
    # below still lets the protective close proceed.
    parentage_status = "UNKNOWN"
    parent_entry_fill_id: Optional[str] = None
    parent_entry_order_id: Optional[str] = None
    parent_entry_signal_id: Optional[str] = None
    exit_policy_id = f"stop_candidate:{candidate.candidate_id}"
    cached_position = None
    try:
        from merid.event_venues.kalshi.position_cache import get_position_cache

        cache = get_position_cache()
        if cache is not None:
            cached_position = cache.get_position(candidate.market_ticker)
    except Exception as cache_exc:
        logger.debug("[STOP-CANDIDATE] could not fetch local position for parentage: %s", cache_exc)

    if cached_position is not None:
        if getattr(cached_position, "exit_policy_id", None):
            exit_policy_id = cached_position.exit_policy_id
        if getattr(cached_position, "entry_fill_id", None):
            parent_entry_fill_id = cached_position.entry_fill_id
            parentage_status = "CANONICAL_FILL"
        if getattr(cached_position, "entry_order_id", None):
            parent_entry_order_id = cached_position.entry_order_id
            if parentage_status == "UNKNOWN":
                parentage_status = "ORDER_LINKED"
                parent_entry_fill_id = parent_entry_fill_id or cached_position.entry_order_id
        elif getattr(cached_position, "client_order_id", None):
            parent_entry_order_id = cached_position.client_order_id
            if parentage_status == "UNKNOWN":
                parentage_status = "ORDER_LINKED"
                parent_entry_fill_id = parent_entry_fill_id or cached_position.client_order_id
        if getattr(cached_position, "entry_signal_id", None):
            parent_entry_signal_id = cached_position.entry_signal_id

    exit_reason = _STOP_TRIGGER_TO_EXIT_REASON.get(
        candidate.trigger_reason, "STOP_LOSS"
    )

    # 2026-11-25: mark re-armed no-edge salvages so the order-router's
    # MERID_DISABLE_LOSS_STOPS veto can exempt exactly this cohort.
    _no_edge_salvage_marker = _candidate_no_edge_salvage_armed(candidate)

    intent = OrderIntent(
        ticker=candidate.market_ticker,
        side=held_side,
        action="sell",
        price_cents=exit_price,
        count=float(qty_fp),
        count_fp=qty_fp,
        order_type="limit",
        time_in_force="ioc",
        source="stop_candidate",
        agent_id="stop_candidate",
        # Stable identity per candidate: retries of the same stop candidate reuse
        # the same intent/client_order_id so router + venue dedup prevents a
        # second live order after an ambiguous submission outcome.
        intent_id=f"stop_candidate:{candidate.candidate_id}",
        client_order_id=f"stopcand_{candidate.candidate_id}"[:64],
        kalshi_side=kalshi_side,
        reduce_only=True,
        entry_or_exit="exit",
        exit_reason=exit_reason,
        exit_policy_id=exit_policy_id,
        pre_position_size=pre_contracts,
        expected_post_position_size=max(0, pre_contracts - held_contracts),
        # Exact centi-contract position-delta fields (authoritative for
        # fractional exposure; the *_size fields above are display floors).
        pre_position_fp=held_qty_cc,
        expected_post_position_fp=max(0, held_qty_cc - qty_cc),
        reason=f"stop_loss:{candidate.trigger_reason}:{candidate.candidate_id}",
        rationale=f"stop_candidate:{candidate.trigger_reason}:{candidate.candidate_id}",
        parentage_status=parentage_status,
        parent_entry_fill_id=parent_entry_fill_id,
        parent_entry_order_id=parent_entry_order_id,
        parent_entry_signal_id=parent_entry_signal_id,
        snapshot_age_ms=float(candidate.quote_age_ms or 0),
        metadata=(
            {"no_edge_salvage": True} if _no_edge_salvage_marker else None
        ),
        # Structured emergency authorization: the classification computed at
        # the top of this function plus the issuing controller identity.
        # The firewall validates these fields — not ``reason`` — before
        # allowing a below-floor exit.  ``position_generation_id`` binds the
        # authorization to this acquisition lifecycle.
        exit_class=trigger_class.value,
        emergency_type=_trigger_emergency_type(candidate.trigger_reason),
        authorization_source=(
            candidate.authorization_source or "position_monitor"
        ),
        position_generation_id=parent_entry_fill_id,
    )

    # 5. Canonical contract validation (fetches fresh position again, but the
    #    above snapshot is already fresh so this is effectively idempotent).
    try:
        canonical = normalize_order(
            intent,
            exchange_position_cc=exchange_position_cc,
            position_avg_price_cents=position_avg_price_cents,
            position_side=position_side,
        )
        validate_canonical_intent(
            canonical,
            exchange_position_cc=exchange_position_cc,
            position_avg_price_cents=position_avg_price_cents,
        )
    except OrderIntentValidationError as exc:
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason=f"stop_candidate_canonical_validation_failed:{exc}",
        )

    # 6. Stop-specific invariants.
    try:
        kalshi, unified = _get_market_state(candidate.market_ticker)
        market_close_time = None
        if kalshi and getattr(kalshi, "expected_expiration_time", None):
            try:
                market_close_time = datetime.fromisoformat(
                    str(kalshi.expected_expiration_time)
                )
                if market_close_time.tzinfo is None:
                    market_close_time = market_close_time.replace(tzinfo=timezone.utc)
            except Exception:
                pass
        validate_stop_order_invariants(
            canonical,
            exchange_position_cc=exchange_position_cc,
            market_close_time=market_close_time,
            quote_age_ms=candidate.quote_age_ms,
            position_snapshot_age_ms=position_snapshot_age_ms,
            seconds_to_expiry=candidate.seconds_to_expiry,
        )
    except StopOrderInvariantError as exc:
        record_stop_candidate(candidate)
        return OrderResult(
            status="rejected",
            mode=TradingMode.PAPER,
            reason=f"stop_candidate_invariant_violation:{exc}",
        )

    # 7. Route the reduce-only IOC close.
    # 2026-10-16: persist the attempt chain BEFORE routing — durable
    # exit_order_attempts row + in-memory EV resolver registration.  Without
    # these the fill resolved as EV-EXIT-FILL-UNMATCHED /
    # POSITION-CACHE-EXTERNAL-TRADE (no attempt owned the client_order_id).
    # Retries reuse the same intent/client_order_id, so the durable row is
    # recovered rather than duplicated (client_order_id is UNIQUE).
    _ev_attempt_id: Optional[str] = None
    _exit_attempt = None
    try:
        from merid.event_venues.kalshi.order_attempt_store import (
            OrderAttemptStore,
            ExitOrderAttemptState,
            ExitOrderAttemptConflict,
        )
        _attempt_store = OrderAttemptStore()
        _pos_key = (
            getattr(cached_position, "position_key", None)
            or getattr(cached_position, "position_id", None)
            or candidate.market_ticker
        )
        _exit_attempt = _attempt_store.get_exit_attempt_by_client_order_id(
            intent.client_order_id
        )
        if _exit_attempt is None:
            try:
                _exit_attempt = _attempt_store.create_exit_attempt(
                    exit_intent_id=intent.intent_id,
                    position_key=str(_pos_key),
                    ticker=candidate.market_ticker,
                    reason=str(exit_reason),
                    client_order_id=intent.client_order_id,
                    requested_quantity=qty_cc,
                    requested_limit_cents=float(exit_price),
                    payload={
                        "source": "stop_candidate",
                        "candidate_id": candidate.candidate_id,
                        "trigger_reason": candidate.trigger_reason,
                        "exit_bid_cents": exit_bid,
                        "marginal_depth_cents": _marginal_c,
                        "parentage_status": parentage_status,
                        "parent_entry_fill_id": parent_entry_fill_id,
                        "parent_entry_order_id": parent_entry_order_id,
                        "entry_or_exit": "exit",
                        # Immediate-only marker: the reconcile path treats a
                        # bounded-age unfindable IOC as terminal (it cannot
                        # rest).  Stop-candidate orders are IOC by the
                        # submit-time invariant — stamp it for audit too.
                        "time_in_force": str(
                            getattr(intent, "time_in_force", "") or "ioc"),
                    },
                )
            except ExitOrderAttemptConflict:
                # An active attempt already exists for this position (e.g. a
                # guard-path exit is in flight) — the fill still resolves via
                # our order_attempts identity row; log and continue.
                logger.warning(
                    "[STOP-ATTEMPT-CONFLICT] candidate=%s ticker=%s - active "
                    "exit attempt exists for position_key=%s",
                    candidate.candidate_id,
                    candidate.market_ticker,
                    _pos_key,
                )
        if _exit_attempt is not None:
            _attempt_store.transition_exit_attempt(
                _exit_attempt.attempt_id,
                ExitOrderAttemptState.SUBMITTING.value,
                actor="stop_candidate",
                reason="submit_ioc",
            )
            _ev_attempt_id = _exit_attempt.attempt_id
    except Exception as _att_exc:
        # Attempt persistence must never block a protective exit.
        logger.warning(
            "[STOP-ATTEMPT-PERSIST] candidate=%s ticker=%s failed "
            "(non-blocking): %s",
            candidate.candidate_id,
            candidate.market_ticker,
            _att_exc,
        )
    try:
        from merid.event_venues.kalshi.settlement_aligned_exit import (
            get_exit_attempt_resolver,
        )
        # The resolver matches fills by client_order_id/order_id on open
        # attempts — register under the durable attempt id when we have one.
        _ev_attempt_id = get_exit_attempt_resolver().begin_attempt(
            attempt_id=_ev_attempt_id,
            market_key=candidate.market_ticker,
            position_id=str(
                getattr(cached_position, "position_id", "") or ""
            ),
            intent_id=intent.intent_id,
            client_order_id=intent.client_order_id,
        )
    except Exception as _res_exc:
        logger.warning(
            "[STOP-ATTEMPT-RESOLVER] candidate=%s ticker=%s failed "
            "(non-blocking): %s",
            candidate.candidate_id,
            candidate.market_ticker,
            _res_exc,
        )

    # POSITION-OWNED ARBITER (fail-closed): the candidate becomes a proposal;
    # only an arbiter-approved attempt may reach the router.
    from merid.position_management.exit_pipeline import (
        approve_intent, context_from_position, post_route_update,
    )
    _arb_ctx = context_from_position(
        cached_position,
        remaining_cc=int(qty_cc),
        generation_id=parent_entry_fill_id,
    )
    _arb_pk = None
    if _arb_ctx is not None:
        _prepared = approve_intent(
            intent, _arb_ctx, issuer="stop_candidate",
        )
        if not _prepared.approved:
            logger.warning(
                "[STOP-ARBITER] candidate=%s ticker=%s suppressed: "
                "status=%s detail=%s",
                candidate.candidate_id, candidate.market_ticker,
                _prepared.result.status, _prepared.denial,
            )
            record_stop_candidate(candidate)
            return OrderResult(
                status="rejected",
                mode=TradingMode.PAPER,
                reason=(
                    f"exit_arbiter:{_prepared.result.status}:"
                    f"{_prepared.denial}"
                ),
            )
        _arb_pk = f"{_arb_ctx.market_id}|{_arb_ctx.generation_id}"
    else:
        logger.critical(
            "[STOP-ARBITER] candidate=%s ticker=%s: no exit context "
            "(missing generation) - router gate will reject",
            candidate.candidate_id, candidate.market_ticker,
        )

    from merid.event_venues.kalshi.order_router import route_order_async
    # 2026-10-18: bound the route call.  Starved stop-candidate submits sat
    # SUBMITTING ~50-60s until the reconcile sweep terminal'd them
    # position_closed with no exchange_order_id — the whole collapse window
    # went by unprotected.  On timeout mark the durable attempt
    # SUBMISSION_UNKNOWN so reconcile-by-client_order_id resolves the true
    # outcome before any re-arm (Kalshi dedups on coid).
    _route_timeout_s = float(
        os.environ.get("MERID_EXIT_ROUTE_TIMEOUT_S", "20"))
    try:
        result = await asyncio.wait_for(
            route_order_async(intent), timeout=_route_timeout_s)
    except asyncio.TimeoutError:
        logger.warning(
            "[STOP-CANDIDATE] route_order_async exceeded %.0fs; marking "
            "submission unknown for reconcile: candidate=%s ticker=%s coid=%s",
            _route_timeout_s, candidate.candidate_id,
            candidate.market_ticker, intent.client_order_id,
        )
        if _exit_attempt is not None:
            try:
                from merid.event_venues.kalshi.order_attempt_store import (
                    OrderAttemptStore as _OAStore,
                    ExitOrderAttemptState as _EAS,
                )
                _OAStore().transition_exit_attempt(
                    _exit_attempt.attempt_id,
                    _EAS.SUBMISSION_UNKNOWN.value,
                    actor="stop_candidate",
                    reason=f"route_timeout_{_route_timeout_s:.0f}s",
                )
            except Exception:
                pass
        if _arb_pk is not None:
            try:
                from merid.position_management.exit_arbiter import (
                    get_exit_arbiter as _get_arb,
                )
                _get_arb().mark_ack_unknown(
                    _arb_pk,
                    note=f"route_timeout_{_route_timeout_s:.0f}s",
                )
            except Exception:
                pass
        return OrderResult(
            status="submission_unknown",
            mode=TradingMode.PAPER,
            reason=f"route_timeout_{_route_timeout_s:.0f}s",
        )
    except Exception as _route_exc:
        # A raised route call leaves the submission outcome unknown — the
        # request may or may not have reached the wire.  Mirror the timeout
        # contract (durable SUBMISSION_UNKNOWN + arbiter ACK_UNKNOWN) so
        # reconcile-by-coid decides; returning here without a mark left the
        # arbiter attempt SUBMITTING and suppressed every later exit.
        logger.warning(
            "[STOP-CANDIDATE] route_order_async raised; marking submission "
            "unknown for reconcile: candidate=%s ticker=%s coid=%s error=%s",
            candidate.candidate_id, candidate.market_ticker,
            intent.client_order_id, _route_exc,
        )
        if _exit_attempt is not None:
            try:
                from merid.event_venues.kalshi.order_attempt_store import (
                    OrderAttemptStore as _OAStore,
                    ExitOrderAttemptState as _EAS,
                )
                _OAStore().transition_exit_attempt(
                    _exit_attempt.attempt_id,
                    _EAS.SUBMISSION_UNKNOWN.value,
                    actor="stop_candidate",
                    reason=f"route_exception:{_route_exc}",
                )
            except Exception:
                pass
        if _arb_pk is not None:
            try:
                from merid.position_management.exit_arbiter import (
                    get_exit_arbiter as _get_arb,
                )
                _get_arb().mark_ack_unknown(
                    _arb_pk, note=f"route_exception:{_route_exc}")
            except Exception:
                pass
        return OrderResult(
            status="submission_unknown",
            mode=TradingMode.PAPER,
            reason=f"route_exception:{_route_exc}",
        )
    if _arb_pk is not None:
        try:
            _fill_cc = int(
                getattr(result, "executed_quantity_cc", 0) or 0)
            _fill = getattr(result, "fill", None) or {}
            post_route_update(
                _arb_pk, result, fill_cc=_fill_cc,
                fill_id=_fill.get("fill_id") or _fill.get("id"),
            )
        except Exception as _arb_post_err:
            logger.debug("[STOP-ARBITER] post_route_update: %s", _arb_post_err)
    get_stop_candidate_ledger().record_submission(
        candidate,
        result,
        submitted_price_cents=exit_price,
        reference_bid_cents=exit_bid,
    )

    # Post-submit: land the exchange order_id on the durable attempt so fills
    # that quote only order_id still resolve, and reflect the route outcome.
    if _exit_attempt is not None:
        try:
            from merid.event_venues.kalshi.order_attempt_store import (
                OrderAttemptStore as _OAStore,
                ExitOrderAttemptState as _EAS,
            )
            _oid = getattr(result, "order_id", None)
            _rstatus = str(getattr(result, "status", "") or "").lower()
            if _oid:
                # 2026-10-26: bounded exchange-ack capture for exit-order
                # forensics (BTC LOSS_CAP unfilled-IOC audit).  Whitelisted
                # scalar fields only, credentials excluded, nonblocking —
                # a diagnostic failure must never abort an exit submission.
                _ack_payload = None
                try:
                    _res_fill = getattr(result, "fill", None) or {}
                    _ack_payload = {
                        "route_status": _rstatus or None,
                        "reason": getattr(result, "reason", None),
                        "exchange_order_id": _oid,
                        "client_order_id": getattr(result, "client_order_id", None),
                        "executed_quantity_cc": getattr(result, "executed_quantity_cc", None),
                        "remaining_quantity_cc": getattr(result, "remaining_quantity_cc", None),
                        "latency_ms": getattr(result, "latency_ms", None),
                        "fill_keys": sorted(_res_fill.keys())[:24] if isinstance(_res_fill, dict) else None,
                    }
                except Exception:
                    _ack_payload = None
                _OAStore().transition_exit_attempt(
                    _exit_attempt.attempt_id,
                    _EAS.ACKNOWLEDGED.value,
                    actor="stop_candidate",
                    reason=f"route_ack:{_rstatus}",
                    exchange_order_id=_oid,
                    raw_payload=_ack_payload,
                )
            elif _rstatus in ("rejected", "error"):
                _OAStore().transition_exit_attempt(
                    _exit_attempt.attempt_id,
                    _EAS.REJECTED_EXCHANGE.value,
                    actor="stop_candidate",
                    reason=f"route_rejected:{getattr(result, 'reason', '')}",
                )
            elif _rstatus in ("submission_unknown", "not_submitted"):
                _OAStore().transition_exit_attempt(
                    _exit_attempt.attempt_id,
                    _EAS.SUBMISSION_UNKNOWN.value,
                    actor="stop_candidate",
                    reason=f"route_unknown:{getattr(result, 'reason', '')}",
                )
        except Exception:
            pass
    # 8. Residual-exposure branch: a non-executable protective exit is not a
    #    terminal state — reevaluate hold-vs-exit at the firewall's actual
    #    depth VWAP and record an explicit downstream decision.
    try:
        await _maybe_degraded_stop_exit(
            candidate,
            result,
            held_side=held_side,
            held_qty_cc=qty_cc,
            parent_entry_fill_id=parent_entry_fill_id,
        )
    except Exception as exc:
        logger.critical(
            "[STOP-DEGRADED-ERROR] candidate=%s ticker=%s error=%s",
            candidate.candidate_id,
            candidate.market_ticker,
            exc,
            exc_info=True,
        )
    return result


async def maybe_submit_stop_candidate(
    candidate: StopCandidate,
    *,
    force: bool = False,
) -> Optional[Any]:
    """Submit a stop candidate and durably record the signal's disposition.

    Thin observability wrapper over ``_maybe_submit_stop_candidate_impl``:
    every return path — gate suppression, arbiter denial, router result,
    ambiguous submission, or a raised exception — yields exactly one
    ``signal_disposition`` record in ``stop_candidates.jsonl`` keyed by
    ``candidate_id`` + ``intent_id``.  Behavior is unchanged; disposition
    recording is observability-only and never raises.
    """
    try:
        result = await _maybe_submit_stop_candidate_impl(candidate, force=force)
    except Exception as exc:
        record_signal_disposition(candidate, None, error=exc)
        raise
    record_signal_disposition(candidate, result)
    return result


def maybe_submit_stop_candidate_sync(
    candidate: StopCandidate,
    *,
    force: bool = False,
) -> Optional[Any]:
    """Synchronous wrapper that schedules ``maybe_submit_stop_candidate``.

    Use this from synchronous exit evaluators (e.g. `KalshiStrategy.evaluate_exits`)
    when an event loop is available.
    """
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            return asyncio.create_task(maybe_submit_stop_candidate(candidate, force=force))
    except Exception:
        pass
    logger.critical(
        "[ALERT][STOP-CANDIDATE-NOT-SUBMITTED] candidate=%s ticker=%s "
        "trigger=%s reason=no_running_event_loop",
        candidate.candidate_id, candidate.market_ticker, candidate.trigger_reason,
    )
    record_stop_candidate(candidate)
    record_signal_disposition(
        candidate,
        None,
        disposition=SIGNAL_DISPOSITION_ERROR,
        reason="no_running_event_loop",
    )
    return None
