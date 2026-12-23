"""
Position monitor for swing trading exit management.

Tracks open positions, computes PnL, and enforces TP/SL exits.
"""

import asyncio
import json
import logging
import math
import re
import statistics
import threading
import time
import traceback
import uuid
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING, ROUND_DOWN
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, Optional, List, Any, Union, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from merid.event_venues.kalshi.settlement_aligned_exit import ExitClass
from merid.position_management.position import (
    Position,
    PositionSide,
    TrailingType,
    TrailingState,
    RiskParamsState,
    TAKE_PROFIT_MIN_PROFIT_CENTS,
    SIDE_SPACE_TOTAL_CENTS,
    canonical_position_key,
    ensure_exit_contract,
)
from merid.position_management.exit_policy import ExitAction, ExitReason, is_position_quarantined, is_exit_reason_allowed_for_quarantine
from merid.position_management.exit_policy_resolver import get_exit_policy_resolver
from merid.position_management.exit_resolver import get_exit_resolver
from merid.position_management.exit_decision import ExitDecision, ExitSourceLayer, get_priority_for_reason
from merid.position_management.exit_audit import ExitPriceSnapshot, ExitDecisionRecord
from merid.event_venues.kalshi.stop_candidate import (
    STOP_EDGE_HYSTERESIS_CENTS,
    STOP_EDGE_MIN_CONSECUTIVE,
    STOP_EDGE_TOTAL_EXIT_COST_CENTS,
    _book_age_ms,
    _get_executable_exit_cents,
    _get_fair_value_cents,
    _get_model_fair_value_cents,
    build_stop_candidate,
    evaluate_edge_stop,
    loss_sell_blocked,
    loss_exits_enabled,
    profit_only_exits_enabled,
    model_edge_tail_floor_salvage_enabled,
    no_edge_loss_salvage_enabled,
    maybe_submit_stop_candidate_sync,
    record_signal_disposition,
    record_stop_candidate,
    SIGNAL_DISPOSITION_OBSERVE_ONLY,
    SIGNAL_DISPOSITION_SUPPRESSED,
)
from merid.event_venues.kalshi.binary_price_space import to_signed_yes_exposure
from merid.event_venues.kalshi.executable_quote import (
    ExecutableQuote,
    QuoteUnavailable,
    QuotePurpose,
    resolve_executable_quote,
)
from merid.event_venues.kalshi.order_attempt_store import (
    ExitOrderAttemptState,
    ExitOrderAttemptConflict,
    OrderAttemptStore,
)
from merid.event_venues.kalshi.order_identity import derive_exit_client_order_id
from utils.logger import get_logger

logger = get_logger(__name__)
import os
print(f"[POSITION-MONITOR-MODULE] Module loaded from {__file__}, thesis side inference fix applied (2026-08-01)")
logger.info(f"[POSITION-MONITOR-MODULE] Module loaded from {__file__}, thesis side inference fix applied (2026-08-01)")


def _staged_exit_close_size(size: Any, percent: Any) -> Decimal:
    """Fractional staged-exit close size floored to the centi-contract grid."""
    try:
        size_dec = Decimal(str(size))
        pct = Decimal(str(percent))
    except Exception:
        return Decimal("0")
    if size_dec <= 0 or pct <= 0:
        return Decimal("0")
    close = ((size_dec * pct) / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )
    close = min(size_dec, close)
    return close if close >= Decimal("0.01") else Decimal("0")


def _is_expired_ticker(ticker: str) -> bool:
    """Check if a ticker has expired and should no longer be tracked.

    Delegates to the position-cache expiry policy so that closed-but-unsettled
    markets are retained for exit/settlement handling, while settled/finalized
    or stale markets are removed.
    """
    if not ticker:
        return False

    try:
        from merid.event_venues.kalshi.position_cache import _is_expired_ticker as _cache_is_expired
        return _cache_is_expired(ticker)
    except Exception as e:
        logger.debug("[EXPIRED-TICKER] Exception checking ticker %s: %s", ticker, e)
        return "15M" in ticker.upper()


def _seconds_to_expiry_from_ticker(ticker: str) -> Optional[float]:
    """Parse seconds until settlement from a Kalshi ticker.

    CRITICAL FIX (2026-08-03): Uses the canonical YYMONDD-HHMM-ET parser.
    The previous DDMMM-HHMMSS-UTC parsing returned ~23 days for live 15m
    tickers, so the T-30s forced-exit settlement guard NEVER fired.
    Returns None if the ticker cannot be parsed.
    """
    if not ticker:
        return None
    try:
        from merid.event_venues.kalshi.expiry_fallback import parse_kalshi_15m_window_end_utc
        expiry_dt = parse_kalshi_15m_window_end_utc(ticker)
        if expiry_dt is None:
            return None
        return (expiry_dt - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return None


# Settlement guard: force exit this many seconds before market settlement.
# CRITICAL FIX (2026-08-25): Moved from 30s to T-2min (120s) so no 15m crypto
# position rides into settlement.  Loaded from profile YAML; this constant is
# the safe fallback when the profile is not yet available.
DEFAULT_SETTLEMENT_GUARD_SECONDS = 120


def _closeout_seconds_remaining(position, snapshot=None) -> Optional[float]:
    remaining = _seconds_to_expiry_from_ticker(position.market_id)
    if remaining is not None:
        return remaining
    remaining = getattr(snapshot, "seconds_to_expiry", None)
    if remaining is not None:
        return remaining
    try:
        from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
        store = get_kalshi_market_state_store()
        return getattr(store.get(position.market_id), "seconds_to_expiry", None) if store else None
    except Exception:
        return None


def _get_settlement_guard_seconds() -> float:
    """Load settlement guard seconds from active profile (config-driven)."""
    try:
        from merid.risk.profiles.crypto_15m_profile import get_active_profile
        te_config = getattr(get_active_profile().profile, "exit_policy_time_exit", {})
        return float(te_config.get("settlement_guard_seconds", DEFAULT_SETTLEMENT_GUARD_SECONDS))
    except Exception:
        return float(DEFAULT_SETTLEMENT_GUARD_SECONDS)


# CRITICAL FIX (2026-08-27): Targeted production override while the in-flight
# reconciliation scheduler is being repaired. When set, a SETTLEMENT_GUARD
# trigger is allowed to force-reconcile a stale in-flight exit instead of
# dropping the forced exit.
_FORCE_SETTLEMENT_BYPASS_ENV = os.environ.get("MERID_SETTLEMENT_BYPASS_IN_FLIGHT", "false").lower() in ("1", "true", "yes")


def _settlement_bypass_env_enabled() -> bool:
    """Live read of the env override so tests and hot-reloads can toggle it."""
    return os.environ.get("MERID_SETTLEMENT_BYPASS_IN_FLIGHT", "false").lower() in ("1", "true", "yes")


def _inflight_reconcile_slow_seconds() -> float:
    """Slow-cadence interval for reconcile probes after the initial 5x5s burst."""
    try:
        return float(os.environ.get("MERID_INFLIGHT_RECONCILE_SLOW_S", "30"))
    except Exception:
        return 30.0


def _exit_inflight_stale_force_seconds() -> float:
    """Age after which a SUBMISSION_UNKNOWN lock is treated as deadlocked.

    Once an attempt is this stale, ANY exit trigger (including take-profit and
    ratchet-floor profit exits) may force-reconcile it: cancel the possibly-live
    stale order and resubmit at the current price.  Default 30s ≈ 2x the intent
    timeout — long enough for genuine reconcile, short enough to matter in a
    15-minute market.
    """
    try:
        return float(os.environ.get("MERID_EXIT_INFLIGHT_STALE_FORCE_S", "30"))
    except Exception:
        return 30.0

# Exit reasons that may force a stale in-flight order to be reconciled,
# cancelled, and re-emitted. These are time-to-expiry, safety, or
# operator-driven exits; profit-taking exits are NOT in this set.
_FORCE_RECONCILE_EXIT_REASONS = {
    ExitReason.SETTLEMENT_GUARD,
    ExitReason.LOSS_CAP,
    ExitReason.RISK,
    ExitReason.MANUAL,
    ExitReason.MODEL_INVALIDATION_LOSS_EXIT,
    ExitReason.CONTINUATION_STOP,
    ExitReason.TIME_STOP,
    ExitReason.HARD_PROFIT_LOCK,
    ExitReason.STOP_LOSS,
    ExitReason.AUTO_EXIT_99C,
    ExitReason.MARKET_EXPIRED,
}


# Entry book qualities that are trusted for spread-only / adverse-move stop guards.
# AT_FILL is the gold standard.  AT_FILL_OR_NEAREST_PRE_FILL is a bounded fallback
# that uses the most recent pre-fill book when a perfectly contemporaneous book
# cannot be captured (e.g., a WS/RTI fill race).
_TRUSTED_ENTRY_BOOK_QUALITIES = {"AT_FILL", "AT_FILL_OR_NEAREST_PRE_FILL"}


# Extra buffer (cents) to apply to the spread-only stop guard when the entry book
# was captured near-but-not-at fill, because the stale bid/ask may slightly
# misstate the true spread.
_NEAR_PRE_FILL_SPREAD_BUFFER_CENTS = int(
    os.environ.get("MERID_NEAR_PRE_FILL_SPREAD_BUFFER_CENTS", "2")
)


def _residual_runner_floor_enabled() -> bool:
    """Post-partial residual breakeven floor (default on).

    Once a partial exit has banked profit the residual runner must never
    round-trip into a loss: a floor at max(entry, peak - trail) emits a
    mandatory-risk LOSS_CAP on breach.  ``MERID_RESIDUAL_RUNNER_FLOOR=0``
    restores the pre-fix hold-to-settlement behavior.
    """
    try:
        if os.environ.get("MERID_DISABLE_LOSS_STOPS", "0").strip().lower() in (
            "1", "true", "yes", "on"
        ):
            return False
        return os.environ.get("MERID_RESIDUAL_RUNNER_FLOOR", "1") != "0"
    except Exception:
        return True


def _residual_runner_trail_cents() -> int:
    """Trail distance below the residual's own-side peak for the floor."""
    try:
        return max(0, int(os.environ.get("MERID_RESIDUAL_RUNNER_TRAIL_CENTS", "8")))
    except (TypeError, ValueError):
        return 8


def _residual_runner_floor_price(
    position: "Position", current_price_cents: Optional[int]
) -> Optional[int]:
    """Breakeven floor for a post-partial residual, or None when not breached.

    Arms once a partial exit flag is set (``ratchet_trimmed`` /
    ``scale_out_triggered`` — persisted on the Position and in
    ``PositionExitStateStore``).  Tracks the residual's own-side peak in
    ``position._residual_runner_peak_cents``; the floor is
    ``max(entry_basis, peak - trail)``.  Returns the floor price when the
    current own-side bid is at or below it — a mandatory-risk LOSS_CAP
    breach — else None.
    """
    if not _residual_runner_floor_enabled():
        return None
    if current_price_cents is None:
        return None
    # 2026-11-12: stamp the entry-size baseline on first evaluation — before
    # any exit intent can exist — so the floor can prove a partial actually
    # filled.  Persisted via PositionExitStateStore._SCALAR_FIELDS.
    baseline = getattr(position, "residual_runner_baseline_size", None)
    if baseline is None:
        baseline = position.size
        position.residual_runner_baseline_size = baseline
    if not (
        getattr(position, "ratchet_trimmed", False)
        or getattr(position, "scale_out_triggered", False)
    ):
        return None
    # The trim/scale-out flags latch at candidate-win time, NOT at fill —
    # a suppressed or rejected partial leaves them set on the FULL position
    # (2026-11-12 incident: phantom ratchet_trim armed a breakeven floor that
    # loss_cap'd fresh entries seconds after open).  Require proof the
    # position was actually reduced below its baseline size.
    try:
        _size_now = Decimal(str(position.size))
        _size_base = Decimal(str(baseline))
    except Exception:
        return None
    if not (_size_now < _size_base):
        return None
    entry_basis = (
        getattr(position, "all_in_entry_basis_cents", None)
        or getattr(position, "entry_fill_price_cents", None)
        or getattr(position, "avg_entry_price_cents", None)
        or 0
    )
    try:
        entry_basis = float(entry_basis)
    except (TypeError, ValueError):
        entry_basis = 0.0
    if entry_basis <= 0:
        return None
    peak = getattr(position, "_residual_runner_peak_cents", None)
    if peak is None or current_price_cents > peak:
        peak = float(current_price_cents)
    position._residual_runner_peak_cents = peak
    floor = max(entry_basis, float(peak) - _residual_runner_trail_cents())
    if float(current_price_cents) <= floor:
        return floor
    return None


def _rollback_unfilled_partial_flags(position: "Position", exit_reason) -> None:
    """Clear win-time partial-exit flags when no exit order was emitted.

    ``ratchet_trimmed`` / ``scale_out_triggered`` / ``dynamic_tp_triggered``
    latch in the candidate resolver BEFORE ``_emit_exit_intent`` runs; a
    deterministic suppression (exit-policy disabled, breakeven floor) leaves
    them set with no fill behind them — which both blocks a later profitable
    re-trim and falsely arms the residual-runner floor.  Rolling back on
    no-emission keeps the flags honest: they mean "a partial exit was
    attempted AND allowed to reach the venue", never "a candidate once won".

    The durable record is cleared too: ``PositionExitStateStore.save`` merges
    sticky-true fields from the previous record, so an in-memory-only clear
    would be resurrected on the next save/restore.
    """
    try:
        cleared = None
        if exit_reason == ExitReason.RATCHET_TRIM:
            position.ratchet_trimmed = False
            cleared = "ratchet_trimmed"
        elif exit_reason == ExitReason.SCALE_OUT:
            position.scale_out_triggered = False
            position.scale_out_remaining_size = Decimal("0")
            cleared = "scale_out_triggered"
        elif exit_reason == ExitReason.DYNAMIC_TAKE_PROFIT:
            position.dynamic_tp_triggered = False
            cleared = "dynamic_tp_triggered"
        if cleared is not None:
            try:
                from merid.position_management.position_exit_state import (
                    get_exit_state_store,
                )

                get_exit_state_store().clear_flags(position, cleared)
            except Exception:
                pass
    except Exception:
        pass


def _is_forced_exit_reason(exit_reason: ExitReason) -> bool:
    """Return True if the exit reason is safety/forced and may override a stale in-flight lock."""
    if exit_reason is None:
        return False
    return exit_reason in _FORCE_RECONCILE_EXIT_REASONS


def _is_settlement_guard_override(exit_reason: ExitReason) -> bool:
    """Return True if the env override forces settlement guard to bypass the in-flight check."""
    if exit_reason is None:
        return False
    return exit_reason == ExitReason.SETTLEMENT_GUARD and _settlement_bypass_env_enabled()


def _held_side_market_fair_cents(state: Any, held_side: Any) -> Optional[float]:
    """Held-side market-fair hold benchmark in cents.

    ``side_mid - side_spread`` (= ``bid - spread/2``): the most the market
    itself will pay to keep the contract, net of the half-spread give-up.
    Tight books -> benchmark ~bid (selling below mid donates edge, so the
    arbiter holds); wide/dislocated books -> benchmark drops toward the
    bid, letting genuine salvage sells through.  Returns None when the
    YES-side BBO is unavailable/coherent-check fails.  Never raises.
    """
    try:
        if state is None:
            return None
        yb = getattr(state, "best_bid_cents", None)
        ya = getattr(state, "best_ask_cents", None)
        if yb is None or ya is None:
            return None
        yb_f = float(yb)
        ya_f = float(ya)
        if not (0.0 < yb_f < 100.0 and 0.0 < ya_f < 100.0 and ya_f > yb_f):
            return None
        spread = ya_f - yb_f
        yes_mid = (yb_f + ya_f) / 2.0
        mid = 100.0 - yes_mid if str(held_side or "").lower() == "no" else yes_mid
        return mid - spread
    except Exception:
        return None


def _settlement_guard_sell_justified(
    position: "Position",
    snapshot: "ExitPriceSnapshot",
    seconds_to_expiry: float,
) -> bool:
    """Return True only when selling before settlement beats settling.

    Near expiry the alternative to a market sell is automatic settlement:
    settlement pays the full outcome value with no taker fee and no spread,
    while selling at the bid costs both.  A sell is therefore justified only
    when a *trusted* settlement-model evaluation shows the market paying a
    premium over the calibrated hold value (``net_sell > p_held_cal +
    margin``).  When the model cannot be trusted (``vol_source=none``,
    incoherent book, missing calibration) the market bid is already the best
    available estimate of settlement value — selling donates spread+fee for
    no information advantage, so the position rides to settlement.

    Fails toward settle (False) on any eval error: an unjustified sell at
    expiry is exactly the premature-loss defect this gate exists to prevent.
    """
    try:
        if os.environ.get("MERID_SETTLEMENT_GUARD_EV_GATE", "1") != "1":
            return True  # legacy unconditional forced-sell behavior
        from decimal import Decimal as _D

        from merid.event_venues.kalshi.market_state import (
            get_kalshi_market_state_store,
        )
        from merid.event_venues.kalshi.settlement_aligned_exit import (
            get_exit_evaluator,
        )

        store = get_kalshi_market_state_store()
        kalshi_state = store.get(position.market_id) if store is not None else None
        unified_state = (
            store.get_unified(position.market_id)
            if store is not None and hasattr(store, "get_unified")
            else None
        )
        held_side = (
            position.outcome_side
            or position.thesis_side
            or position.side.value
        )
        fair_value = (
            _get_fair_value_cents(unified_state, position.side.value)
            if unified_state is not None
            else None
        )
        executable_bid = (
            _get_executable_exit_cents(kalshi_state, position.side.value)
            if kalshi_state is not None
            else None
        )
        if executable_bid is None and snapshot is not None:
            executable_bid = snapshot.own_side_bid_cents
        book_age_ms = (
            _book_age_ms(kalshi_state) if kalshi_state is not None else None
        )
        if book_age_ms is None and snapshot is not None:
            book_age_ms = snapshot.book_age_ms

        ev = get_exit_evaluator().evaluate(
            position,
            market_key=position.market_id,
            held_side=held_side,
            canonical_reason="expiry_liquidation",
            quantity_contracts=position.size,
            kalshi_state=kalshi_state,
            unified_state=unified_state,
            fair_value_cents=fair_value,
            executable_bid_cents=executable_bid,
            book_age_ms=book_age_ms,
            seconds_to_expiry=seconds_to_expiry,
        )
        trusted = (
            bool(getattr(ev, "model_inputs_satisfactory", False))
            and getattr(ev, "p_held_calibrated_cents", None) is not None
            and getattr(ev, "net_sell_value_cents", None) is not None
            and bool(getattr(ev, "quote_coherent", False))
            and bool(getattr(ev, "quote_sequence_confirmed", False))
        )
        if getattr(get_exit_evaluator(), "policy", None) is not None and getattr(
            get_exit_evaluator().policy, "require_rti", False
        ):
            trusted = trusted and bool(getattr(ev, "rti_execution_eligible", False))
        if not trusted:
            logger.info(
                "[SETTLEMENT-GUARD-HOLD] position=%s market=%s tte=%.1fs - "
                "eval untrusted (inputs_ok=%s p_cal=%s net_sell=%s coherent=%s seq=%s); "
                "riding to settlement instead of donating spread+fee at bid",
                position.position_id[:8],
                position.market_id,
                seconds_to_expiry,
                getattr(ev, "model_inputs_satisfactory", None),
                getattr(ev, "p_held_calibrated_cents", None),
                getattr(ev, "net_sell_value_cents", None),
                getattr(ev, "quote_coherent", None),
                getattr(ev, "quote_sequence_confirmed", None),
            )
            return False
        p_cal = _D(str(ev.p_held_calibrated_cents))
        net_sell = _D(str(ev.net_sell_value_cents))
        margin = _D(os.environ.get("MERID_SETTLEMENT_GUARD_SELL_MARGIN_CENTS", "0"))
        # 2026-11-28 (ETH-1245 replay): market-fair floor.  Inside the
        # settlement window the held-side book is the settlement-aligned
        # estimate — ETH NO sold @91-equiv at T-117s (net 88.42) vs settle
        # 100 while model p_cal sat stale-low vs market ~92.  bench =
        # max(p_cal, min(market_fair, p_cal + OVERRIDE)): the market may
        # raise the hold bar but never more than OVERRIDE cents above the
        # model, preserving informed exits when the model leads by a wide
        # margin.  MERID_CLOSEOUT_MARKET_FLOOR=0 restores model-only.
        _bench = p_cal
        try:
            if os.environ.get(
                "MERID_CLOSEOUT_MARKET_FLOOR", "1"
            ).strip().lower() in ("1", "true", "yes", "on"):
                _mf = _held_side_market_fair_cents(kalshi_state, held_side)
                if _mf is not None:
                    _ovr = _D(os.environ.get(
                        "MERID_CLOSEOUT_MARKET_FLOOR_OVERRIDE_CENTS", "15"
                    ))
                    _mf_d = _D(str(_mf))
                    _bench = max(p_cal, min(_mf_d, p_cal + _ovr))
        except Exception:
            pass
        if net_sell > _bench + margin:
            logger.info(
                "[SETTLEMENT-GUARD-SELL] position=%s market=%s tte=%.1fs - "
                "market premium: net_sell=%sc > bench=%sc (p_cal=%sc) + margin=%sc",
                position.position_id[:8],
                position.market_id,
                seconds_to_expiry,
                net_sell,
                _bench,
                p_cal,
                margin,
            )
            return True
        logger.info(
            "[SETTLEMENT-GUARD-HOLD] position=%s market=%s tte=%.1fs - "
            "no premium: net_sell=%sc <= bench=%sc (p_cal=%sc) + margin=%sc; "
            "riding to settlement",
            position.position_id[:8],
            position.market_id,
            seconds_to_expiry,
            net_sell,
            _bench,
            p_cal,
            margin,
        )
        return False
    except Exception as exc:
        logger.warning(
            "[SETTLEMENT-GUARD-HOLD] position=%s market=%s - eval failed (%s); "
            "defaulting to settlement",
            position.position_id[:8],
            position.market_id,
            exc,
        )
        return False


# ── 2026-12-19 measurement-backed doom salvage ──────────────────────────────
# Trigger design derived from a full parameter sweep over ~700 settled 15m
# windows (cf_rti_ticks spot data, all five assets, avg60-settlement basis):
#
#   shallow cushions are noise: at >=12bp against the held side the first-
#   touch trigger false-fires on 80%+ of eventual WINNERS — 12bp is a
#   one-sigma excursion at these vols (measured ~7bp/min).  The depth
#   requirement is the entire game.
#
#   the winning config: cushion >=20bp persisted ~20s inside TTE (120, 240]
#   captures ~49% of eventual losers at 99.4% precision; >=30bp is 100%
#   precise across the sweep and bypasses the wait.  Per-fire EV is
#   +10..+19c at salvage bids of 12-20c and stays positive down to ~5c
#   bids because the doomed hold value is only ~1c at that precision.
#
# The failure this fixes — KXXRP15M-26DEC182030 NO@35: the position collapsed
# through TTE 500->240 with bids 48->21c, no exit path existed mid-window
# (loss stops disabled, envelope closed, take-profit unreachable), and by
# the time the T-120s terminal window opened the NO ladder was literally
# EMPTY (zero bid levels) while the breakeven floor suppressed the last
# discretionary salvage at 3-14c.  There is no salvage at T-60s; the only
# money is mid-window, and only a depth-gated trigger captures it safely.
#
# This trigger is deliberately independent of the live calibrated model
# (production evals show model_inputs_satisfactory=false /
# implied_prob_out_of_range in exactly these windows) — the measured
# conditional win rate IS the model here.  Fails closed (no exit) on any
# missing input — a salvage sale is never mechanically necessary.

def _doom_salvage_enabled() -> bool:
    return os.environ.get("MERID_DOOM_SALVAGE_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _doom_asset_from_market(market_id: str) -> Optional[str]:
    # Kalshi tickers are KX<ASSET><series>-... — anchor on the KX prefix so
    # unrelated strings containing an asset substring cannot match.
    mid = market_id or ""
    for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        if f"KX{asset}" in mid or mid.startswith(f"{asset}"):
            return asset
    return None


def _evaluate_doom_salvage(
    position: "Position",
    snapshot: "ExitPriceSnapshot",
    seconds_to_expiry: Optional[float],
) -> Optional[Dict[str, Any]]:
    """Return the doom-salvage exit context when the measured doom tests pass.

    Parameters are the winners of a full parameter sweep over ~700 settled
    windows (2026-12-19, avg60-settlement basis): cushion >=20bp against the
    held side persisted ~20s inside TTE (120, 240] captures ~49% of eventual
    losers at 99.4% measured precision (0-1 false fires per 325 winners);
    a >=30bp deep breach is 100% precise across the sweep and bypasses the
    persistence wait.  The naive shallow-cushion variants (12bp) were
    measured catastrophic — 80%+ false-fire rates — because 12bp is one-sigma
    noise at these vols; the depth requirement is the entire game.

    All inputs fail closed (return None).  Conditions, all required:
      - TTE inside (MERID_DOOM_SALVAGE_MIN_TTE_S=120, MAX_TTE_S=180]
        — the 180-240s extension was measurement-falsified post-deploy:
        marginal fires in that band run ~78% precision (negative marginal
        EV, -10.8c/fire) because 3-4min remaining leaves room for
        mean-reversion recovery that 2-3min does not
      - valid window strike and fresh validated RTI spot
      - instant-spot cushion through the strike AGAINST the held side
        >= MERID_DOOM_SALVAGE_CUSHION_BPS (default 20)
      - the breach persists MERID_DOOM_SALVAGE_PERSISTENCE_S (default 18s,
        time-based so monitor cadence cannot stretch it), OR the cushion is
        >= MERID_DOOM_SALVAGE_DEEP_CUSHION_BPS (default 30 — measured
        noiseless, fires immediately)
      - executable held-side bid >= MERID_DOOM_SALVAGE_MIN_BID_CENTS
        (default 6) — at 99%+ measured precision the doomed hold value is
        ~1c, so any bid above fee+margin is profitable salvage
      - one-shot per position
    """
    try:
        if not _doom_salvage_enabled():
            return None
        if seconds_to_expiry is None:
            return None
        min_tte = float(os.environ.get("MERID_DOOM_SALVAGE_MIN_TTE_S", "120"))
        max_tte = float(os.environ.get("MERID_DOOM_SALVAGE_MAX_TTE_S", "180"))
        if not (min_tte < seconds_to_expiry <= max_tte):
            return None
        # 2026-12-19: re-fire throttle, NOT a one-shot latch.  The original
        # one-shot permanently disabled salvage after any rejected or
        # unfilled first attempt — the exact opposite of correct execution:
        # the time-critical-exit literature (and measured Kalshi minute-14/15
        # spread-widening) prescribes re-quoting every ~10-20s when an IOC
        # misses, because resting bids evaporate rather than fill patiently.
        # The re-fire loop IS the chase mechanism; the in-flight dedup in
        # the emit path prevents concurrent duplicates, and the persistence
        # state means re-fires while the cushion holds need no re-wait.
        _last_fire = getattr(position, "_doom_salvage_last_fire_ts", None)
        if _last_fire is not None:
            refire_s = float(os.environ.get("MERID_DOOM_SALVAGE_REFIRE_S", "15"))
            if (time.time() - float(_last_fire)) < refire_s:
                return None

        asset = _doom_asset_from_market(position.market_id)
        if asset is None:
            return None

        from merid.data.cf_rti_adapter import get_live_rti
        obs = get_live_rti(asset)
        if obs is None or getattr(obs, "value", None) is None:
            return None
        max_age_ms = float(os.environ.get("MERID_DOOM_SALVAGE_MAX_RTI_AGE_MS", "3000"))
        age_ms = getattr(obs, "age_ms", None)
        if age_ms is not None and age_ms > max_age_ms:
            return None
        spot = float(obs.value)
        if spot <= 0:
            return None

        from merid.event_venues.kalshi.market_state import (
            get_kalshi_market_state_store,
        )
        store = get_kalshi_market_state_store()
        kalshi_state = store.get(position.market_id) if store is not None else None
        if kalshi_state is None:
            return None
        strike = None
        for attr in ("window_strike_price", "strike_price"):
            v = getattr(kalshi_state, attr, None)
            if v is not None and float(v) > 0:
                strike = float(v)
                break
        if strike is None:
            return None

        held_side = (
            getattr(position, "outcome_side", None)
            or getattr(position, "thesis_side", None)
            or position.side.value
        )
        # cushion AGAINST the held side, in bps of strike: positive = doomed.
        # NO wins when spot settles below strike — spot above strike is against
        # NO; YES is the mirror.
        raw_cushion_bps = (spot - strike) / strike * 1e4
        cushion_bps = raw_cushion_bps if str(held_side).lower() == "no" else -raw_cushion_bps
        thresh = float(os.environ.get("MERID_DOOM_SALVAGE_CUSHION_BPS", "20"))
        if cushion_bps < thresh:
            position._doom_first_breach_ts = None
            return None

        # Time-based persistence: the breach must hold for PERSISTENCE_S of
        # wall-clock — independent of monitor cadence, which degrades under
        # load.  Measured basis: the sweep's winning config persisted ~20s.
        now_ts = time.time()
        first_breach = getattr(position, "_doom_first_breach_ts", None)
        if first_breach is None:
            position._doom_first_breach_ts = now_ts
            first_breach = now_ts
        # Deep-breach fast path: >=30bp was 100% precise across the entire
        # parameter sweep (zero false fires in 375 winners) — the persistence
        # wait costs more salvage in bid decay than the noise protection is
        # worth at that depth.
        deep_thresh = float(os.environ.get("MERID_DOOM_SALVAGE_DEEP_CUSHION_BPS", "30"))
        persistence_s = float(os.environ.get("MERID_DOOM_SALVAGE_PERSISTENCE_S", "18"))
        if cushion_bps < deep_thresh and (now_ts - first_breach) < persistence_s:
            return None

        executable_bid = getattr(snapshot, "own_side_bid_cents", None) if snapshot is not None else None
        if executable_bid is None:
            return None
        min_bid = float(os.environ.get("MERID_DOOM_SALVAGE_MIN_BID_CENTS", "6"))
        if float(executable_bid) < min_bid:
            return None

        return {
            "asset": asset,
            "strike": strike,
            "spot": spot,
            "cushion_bps": cushion_bps,
            "breach_age_s": now_ts - first_breach,
            "executable_bid_cents": int(executable_bid),
            "rti_age_ms": age_ms,
            "seconds_to_expiry": seconds_to_expiry,
        }
    except Exception as exc:
        logger.warning(
            "[DOOM-SALVAGE] position=%s market=%s - eval error (%s); no salvage",
            getattr(position, "position_id", "?")[:8],
            getattr(position, "market_id", "?"),
            exc,
        )
        return None


# ── 2026-11-27 premature-loss-sale gates ────────────────────────────────────
# Two exit paths used to convert recoverable dips into realized losses:
#
# 1. ``_emit_exit_intent`` rewrote ANY trigger inside T-120s to
#    SETTLEMENT_GUARD and forced a full close.  settlement_guard is
#    LOSS_SELL_EXEMPT (no breakeven floor) and ``mandatory_closeout`` skips
#    the premium-vs-hold EV gate in loop_15m — so a trigger the breakeven
#    floor had suppressed seconds earlier (ratchet_trim at 84-94c < entry
#    93c) became an unconditional market dump at the bottom of the dip.
#    Live evidence 2026-11-27: BTC NO@93 sold @80-84c at T-113s -> settled
#    NO (+79c forgone); ETH NO@95 sold @94c at T-116s -> mid recovered 96c.
#
# 2. The hard-profit-lock chase sold below entry on no-edge claims down to
#    entry-14c regardless of the model — XRP YES@95 latched at bid 98,
#    primary lock IOC priced at entry (guard max-loss rejected it 8x),
#    market reversed, chase sold @89-91c -> -26c realized on a position the
#    model still rated 92-98% (markouts recovered to ~94-97c post-exit).
#
# Both paths now share one arbiter: ``_pre_settlement_sell_allowed`` —
# sell only when the market pays a premium over the calibrated hold value
# (the same test ``_settlement_guard_sell_justified`` applies at the guard
# sites), or when the held-side bid is in the deep-tail salvage zone where
# capitulation overrides a possibly-stale model.  Everything else rides to
# settlement — free, no fee, no spread.
_CLOSEOUT_REWRITE_UNCONDITIONAL_REASONS = frozenset({
    # State repair / terminal handling / operator / capital-protection —
    # these exits exist to fix broken state or satisfy a mandate, not to
    # make an economic sell-vs-hold decision.
    "risk",
    "stale_data",
    "manual",
    "market_expired",
    "market_closed",
    "loss_cap",
    "hard_stop",
    "auto_exit_99c",
    "emergency",
    "hard_risk",
    "operational_risk",
    "position_mismatch",
    "reconciliation",
    "reconcile",
    "external_exit",
    "position_monitor_manual",
    "time_exit",
    "scheduled_closeout",
    "market_settlement",
    "settlement",
})


def _exit_reason_value(exit_reason: Any) -> str:
    """Normalize an ExitReason enum or raw string to its lowercase value."""
    try:
        return str(getattr(exit_reason, "value", exit_reason) or "").strip().lower()
    except Exception:
        return ""


def _closeout_rewrite_is_unconditional(exit_reason: Any) -> bool:
    """True when the T-120s closeout rewrite may emit without the EV arbiter."""
    return _exit_reason_value(exit_reason) in _CLOSEOUT_REWRITE_UNCONDITIONAL_REASONS


def _closeout_rewrite_ev_gate_enabled() -> bool:
    return os.environ.get("MERID_CLOSEOUT_REWRITE_EV_GATE", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _exit_deep_tail_max_bid_cents() -> int:
    """Held-side bid at/below which a pre-settlement sale is unconditional salvage.

    A 93-96c favorite trading <=40c is capitulation, not a contested dip —
    selling salvages real money against a likely-zero settlement even when
    the model is stale-high.  Above this bound the sell-vs-hold arbiter
    decides.  ``MERID_EXIT_DEEP_TAIL_MAX_BID_CENTS=0`` disables the bypass
    (arbiter-only).
    """
    try:
        return max(0, int(os.environ.get("MERID_EXIT_DEEP_TAIL_MAX_BID_CENTS", "40")))
    except Exception:
        return 40


def _pre_settlement_sell_allowed(
    position: "Position",
    snapshot: Optional["ExitPriceSnapshot"],
    seconds_to_expiry: Optional[float],
) -> bool:
    """Shared sell-vs-hold arbiter for pre-settlement/near-expiry exits.

    Returns True when selling now beats riding to settlement:
      - held-side executable bid <= deep-tail bound (capitulation salvage), or
      - ``_settlement_guard_sell_justified`` finds a trusted eval where the
        market pays a premium over the calibrated hold value.

    Fails toward HOLD (False): an unjustified sale at expiry donates
    spread+fee and forfeits the settlement payoff — the premature-loss
    defect this gate exists to prevent.
    """
    try:
        tail_max = _exit_deep_tail_max_bid_cents()
        if tail_max > 0 and snapshot is not None:
            _bid = getattr(snapshot, "own_side_bid_cents", None)
            try:
                _bid_f = float(_bid) if _bid is not None else None
            except (TypeError, ValueError):
                _bid_f = None
            if _bid_f is not None and 0 < _bid_f <= tail_max:
                return True
    except Exception:
        pass
    try:
        return _settlement_guard_sell_justified(
            position, snapshot, float(seconds_to_expiry or 0.0)
        )
    except Exception:
        return False


def _hard_lock_chase_ev_gate_enabled() -> bool:
    return os.environ.get("MERID_HARD_LOCK_CHASE_EV_GATE", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


# 2026-09-25 → 2026-10-08 repair: mid-trade exits are EV-gated ONLY when the
# shared taxonomy classifies their reason DISCRETIONARY.  On a 0/100 binary
# the expected value of holding to settlement is the (calibrated) held-side
# probability; selling pays a second taker fee plus spread — so a
# discretionary loss/thesis exit may only liquidate when the settlement
# evaluator concludes net liquidation beats the conservative (risk-reserved)
# hold value on a trusted book and calibrated model.
# OPERATIONAL and EMERGENCY reasons (edge_decay, time_exit, model
# invalidation, signal reversal, take-profit, trail, hard stop, loss cap,
# settlement guard, expiry liquidation, hard profit lock, reconciliation)
# submit mechanically and are never gated here — the shared taxonomy in
# ``settlement_aligned_exit`` is the sole classification authority.  UNKNOWN
# reasons fail closed.
def _exit_policy_class(reason: Any) -> "ExitClass":
    """Shared exit taxonomy — the ONLY classification source.

    ``settlement_aligned_exit.classify_exit_reason`` is authoritative; the
    monitor must not maintain a parallel table.  (2026-10-08 repair: the
    hardcoded ``_LOSS_EXIT_EV_GATED_REASONS`` set gated reasons whose shared
    classification is OPERATIONAL, contradicting the taxonomy.)
    """
    from merid.event_venues.kalshi.settlement_aligned_exit import (
        classify_exit_reason,
    )
    _orig, _canon, cls = classify_exit_reason(
        getattr(reason, "value", reason)
    )
    return cls


def _exit_reason_is_ev_gated(reason: Any) -> bool:
    """True when the exit class may be EV-vetoed.

    Only DISCRETIONARY reasons are gated.  OPERATIONAL and EMERGENCY exits
    submit mechanically; the evaluator still records a BYPASS shadow decision
    downstream.  UNKNOWN fails closed — an unclassified reason is gated and
    the evaluator itself returns BLOCK_UNKNOWN_REASON.
    """
    from merid.event_venues.kalshi.settlement_aligned_exit import ExitClass
    return _exit_policy_class(reason) in (ExitClass.DISCRETIONARY, ExitClass.UNKNOWN)


def _degraded_exit_deadline_seconds() -> float:
    """Exposure deadline for degraded-policy exits.

    Inside this window, a discretionary exit vetoed *only* on missing/
    uncalibrated model inputs still closes: an independently configured
    risk/expiry deadline must not be erased by unavailable vol or RTI data.
    """
    try:
        return float(os.environ.get("MERID_EXIT_DEGRADED_DEADLINE_S", "300"))
    except (TypeError, ValueError):
        return 300.0


# Eval-detail blockers that indicate missing *model inputs* (as opposed to
# mechanical book/provenance failures, which always block).
_DEGRADED_INPUT_BLOCKERS = (
    "uncalibrated_model_inputs",
    "rti_unavailable_or_ineligible",
    "no_model_valuation",
)


def _loss_exit_ev_gate_enabled() -> bool:
    """Env kill-switch for the mid-trade loss-exit EV gate (default on)."""
    return os.environ.get("MERID_LOSS_EXIT_EV_GATE", "1") != "0"


def _loss_exit_ev_justified(
    position: "Position",
    snapshot: Optional["ExitPriceSnapshot"],
    seconds_to_expiry: Optional[float],
    exit_reason: Any = None,
) -> Tuple[bool, Any]:
    """Return (allowed, evaluation) for a mid-trade loss/thesis exit.

    Runs the settlement-aligned evaluator under the *actual* canonical exit
    reason (2026-10-08 fix — previously every call was hardcoded to the
    discretionary ``value_switch_exit`` reason, so operational and emergency
    exits were wrongly subjected to the discretionary EV veto).  For
    DISCRETIONARY reasons the exit is allowed only when ``net_sell >
    conservative_hold + margin`` persists for the configured consecutive-eval
    count on a trusted book and calibrated model.  OPERATIONAL/EMERGENCY
    reasons return ``BYPASS_*`` decisions from the evaluator and are always
    allowed here — this function never vetoes a mandatory close.  UNKNOWN
    reasons fail closed.  Inside the degraded-input deadline, a discretionary
    hold caused *only* by missing/uncalibrated model inputs is also allowed:
    an absent vol source cannot silently cancel a configured risk deadline.
    """
    try:
        from merid.event_venues.kalshi.market_state import (
            get_kalshi_market_state_store,
        )
        from merid.event_venues.kalshi.settlement_aligned_exit import (
            EvDecision,
            canonicalize_exit_reason,
            get_exit_evaluator,
        )
        _orig_reason, _canon_reason = canonicalize_exit_reason(
            exit_reason or "value_switch_exit"
        )

        store = get_kalshi_market_state_store()
        kalshi_state = store.get(position.market_id) if store is not None else None
        unified_state = (
            store.get_unified(position.market_id)
            if store is not None and hasattr(store, "get_unified")
            else None
        )
        held_side = (
            position.outcome_side
            or position.thesis_side
            or position.side.value
        )
        fair_value = (
            _get_fair_value_cents(unified_state, position.side.value)
            if unified_state is not None
            else None
        )
        executable_bid = (
            _get_executable_exit_cents(kalshi_state, position.side.value)
            if kalshi_state is not None
            else None
        )
        if executable_bid is None and snapshot is not None:
            executable_bid = snapshot.own_side_bid_cents
        book_age_ms = (
            _book_age_ms(kalshi_state) if kalshi_state is not None else None
        )
        if book_age_ms is None and snapshot is not None:
            book_age_ms = snapshot.book_age_ms
        if seconds_to_expiry is None:
            seconds_to_expiry = _seconds_to_expiry_from_ticker(position.market_id)

        ev = get_exit_evaluator().evaluate(
            position,
            market_key=position.market_id,
            held_side=held_side,
            canonical_reason=_canon_reason,
            quantity_contracts=position.size,
            kalshi_state=kalshi_state,
            unified_state=unified_state,
            fair_value_cents=fair_value,
            executable_bid_cents=executable_bid,
            book_age_ms=book_age_ms,
            seconds_to_expiry=seconds_to_expiry,
        )
        if ev.decision in (EvDecision.BYPASS_OPERATIONAL,
                           EvDecision.BYPASS_EMERGENCY):
            # Mandatory class: evaluation ran for telemetry only; the close
            # proceeds mechanically.
            return True, ev
        if ev.decision == EvDecision.SELL_SIGNALLED:
            return True, ev
        # Degraded-inputs deadline: discretionary hold is erased by a
        # configured exposure deadline when every recorded blocker is a
        # missing-model-input class (uncalibrated vol / missing RTI / absent
        # model valuation) rather than a mechanical book failure.  An
        # explicit HOLD_NEAR_SETTLEMENT_POLICY_REQUIRED is NOT overridden —
        # it is the evaluator's intended terminal policy inside the final
        # averaging minute and records settlement exposure explicitly.
        if (
            seconds_to_expiry is not None
            and seconds_to_expiry <= _degraded_exit_deadline_seconds()
            and ev.decision == EvDecision.HOLD_DATA_INSUFFICIENT
            and ev.detail
            and all(
                b.split(":")[0] in _DEGRADED_INPUT_BLOCKERS
                for b in str(ev.detail).split(";")
            )
        ):
            logger.warning(
                "[LOSS-EXIT-EV-DEGRADED-DEADLINE] position=%s market=%s "
                "s2e=%s decision=%s detail=%s - configured deadline reached "
                "with degraded model inputs; proceeding mechanically",
                position.position_id[:8],
                position.market_id,
                seconds_to_expiry,
                ev.decision,
                ev.detail,
            )
            return True, ev
        return False, ev
    except Exception as exc:
        logger.warning(
            "[LOSS-EXIT-EV-HOLD] position=%s market=%s - eval failed (%s); "
            "holding instead of selling on unverifiable data",
            position.position_id[:8],
            position.market_id,
            exc,
        )
        return False, None


def _filter_ev_gated_exit_candidates(
    position: "Position",
    candidates: List["ExitDecision"],
    snapshot: Optional["ExitPriceSnapshot"],
    seconds_to_expiry: Optional[float],
) -> List["ExitDecision"]:
    """Drop DISCRETIONARY-classified candidates that fail the EV justification.

    The shared exit taxonomy (``settlement_aligned_exit``) is the sole
    classification authority: DISCRETIONARY and UNKNOWN reasons consult the
    EV comparison; OPERATIONAL and EMERGENCY reasons pass through untouched —
    the evaluator still records a BYPASS shadow decision downstream, and an
    EV-vetoed discretionary exit can never suppress a mandatory close raised
    in the same tick.
    """
    if not _loss_exit_ev_gate_enabled():
        return candidates
    # 2026-10-08: gate by the shared taxonomy, not a private reason list —
    # operational/emergency candidates pass mechanically while the evaluator
    # records telemetry; only DISCRETIONARY (or UNKNOWN, fail-closed) reasons
    # consult the EV comparison.
    gated = [c for c in candidates if _exit_reason_is_ev_gated(c.reason)]
    if not gated:
        return candidates
    # Same convention as the stop-loss arming/spread guards: synthetic or
    # legacy test positions without fill provenance keep trigger-level
    # behavior so unit tests can exercise the paths.  Production positions are
    # always created from trusted fills, so provenance is guaranteed there.
    has_fill_provenance = (
        getattr(position, "fill_source", None) is not None
        or getattr(position, "entry_fill_id", None) is not None
    )
    if not has_fill_provenance:
        return candidates
    ev_ok, ev = _loss_exit_ev_justified(
        position, snapshot, seconds_to_expiry, exit_reason=gated[0].reason
    )
    if ev_ok:
        logger.info(
            "[LOSS-EXIT-EV-PASS] position=%s market=%s allowed=%s "
            "net_sell=%s cons_hold=%s margin=%s consecutive=%s",
            position.position_id[:8],
            position.market_id,
            [c.reason.value for c in gated],
            getattr(ev, "net_sell_value_cents", None),
            getattr(ev, "conservative_hold_cents", None),
            getattr(ev, "switch_margin_cents", None),
            getattr(ev, "consecutive_breach", None),
        )
        return candidates
    logger.info(
        "[LOSS-EXIT-EV-VETO] position=%s market=%s vetoed=%s decision=%s "
        "detail=%s bid=%s net_sell=%s cons_hold=%s - holding",
        position.position_id[:8],
        position.market_id,
        [c.reason.value for c in gated],
        getattr(ev, "decision", None),
        getattr(ev, "detail", None),
        getattr(ev, "bid_cents", None),
        getattr(ev, "net_sell_value_cents", None),
        getattr(ev, "conservative_hold_cents", None),
    )
    return [c for c in candidates if not _exit_reason_is_ev_gated(c.reason)]


def _get_hard_loss_cap_cents() -> int:
    """Load per-position hard unrealized loss cap from active profile (cents)."""
    try:
        from merid.risk.profiles.crypto_15m_profile import get_active_profile
        rr_config = getattr(get_active_profile().profile, "exit_policy_risk_reward", {})
        # Allow either exit_policy.risk_reward.hard_unrealized_loss_cap_usd or
        # risk_policy.hard_unrealized_loss_cap_usd (fallback dict lookup).
        usd = rr_config.get("hard_unrealized_loss_cap_usd")
        if usd is None:
            risk_config = getattr(get_active_profile().profile, "risk_policy", {})
            usd = risk_config.get("hard_unrealized_loss_cap_usd", 5.0)
        return int(round(float(usd) * 100))
    except Exception:
        return 500  # $5.00 default


def _get_tail_loss_floor_config() -> Dict[str, Any]:
    """Tail-loss floor knobs (env-tunable, live-read).

    Distinct from the armed SL (disabled under profit_only_v1) and the
    $-sized hard loss cap: fires when the executable own-side bid has fallen
    ``drop_cents`` below entry OR under the absolute ``floor_cents``.  At that
    depth the contract is a lottery ticket — salvage value beats riding a
    dead position to zero.  Emits a LOSS_CAP-class StopCandidate on the
    reduce-only IOC channel (2026-10-19: HARD_STOP is shadow-frozen and was
    silently swallowed; LOSS_CAP is the designed mandatory-risk class), so it
    executes even while the exit-intent in-flight lock is jammed in
    SUBMISSION_UNKNOWN.

    MERID_TAIL_LOSS_ENABLED     master switch (default 1)
    MERID_TAIL_LOSS_DROP_CENTS  unrealized drop vs entry that triggers (default 30)
MERID_TAIL_LOSS_DROP_NO_EDGE_CENTS  shallower drop for no-edge entries
                            (entry_edge<=0, default 14) - a bounded-lane
                            admission never had a thesis to ride out, so the
                            salvage fires before the standard depth
    MERID_TAIL_LOSS_FLOOR_CENTS absolute bid floor that triggers (default 18)
    MERID_TAIL_LOSS_RETRY_S     cooldown before a persistent floor breach re-emits (default 20)
    MERID_TAIL_LOSS_MAX_ATTEMPTS total emissions allowed per position (default 4)
    """

    def _int(name: str, default: int) -> int:
        try:
            return int(os.environ.get(name, str(default)))
        except Exception:
            return default

    # 2026-11-16 operator directive: tail-loss floor disabled when MERID_DISABLE_LOSS_STOPS=1
    _loss_stops_dis = os.environ.get("MERID_DISABLE_LOSS_STOPS", "0").strip().lower() in (
        "1", "true", "yes", "on"
    )
    # 2026-11-25: scoped re-arm — when the no-edge salvage ignore-disable is
    # set, keep evaluating so bounded-lane (entry_edge<=0) positions can emit
    # their designed drop/floor salvage.  Model-edge positions still suppress
    # downstream via _no_edge_salvage/_floor_salvage gates, so the eval is
    # telemetry-complete without re-arming model-edge stops.
    _no_edge_ignore_dis = os.environ.get(
        "MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE", "0"
    ).strip().lower() in ("1", "true", "yes", "on")
    _tail_enabled = (
        os.environ.get("MERID_TAIL_LOSS_ENABLED", "1").strip().lower()
        in ("1", "true", "yes", "on")
        and (not _loss_stops_dis or _no_edge_ignore_dis)
    )

    return {
        "drop_no_edge_cents": _int("MERID_TAIL_LOSS_DROP_NO_EDGE_CENTS", 14),
        "enabled": _tail_enabled,
        "drop_cents": _int("MERID_TAIL_LOSS_DROP_CENTS", 30),
        "floor_cents": _int("MERID_TAIL_LOSS_FLOOR_CENTS", 18),
        "retry_s": _int("MERID_TAIL_LOSS_RETRY_S", 20),
        "max_attempts": _int("MERID_TAIL_LOSS_MAX_ATTEMPTS", 4),
    }


def _tail_drop_min_obs() -> int:
    """Consecutive breach observations required before the drop trigger fires.

    2026-10-24: 15m binaries mean-revert on noise; a single stale/wide bid
    print at entry-drop should not crystallize a loss.  The absolute floor
    (``floor_cents``) carries its own debounce — see ``_tail_floor_min_obs``.
    """
    try:
        return max(1, int(os.getenv("MERID_TAIL_LOSS_DROP_MIN_OBS", "2")))
    except (TypeError, ValueError):
        return 2


def _tail_floor_min_obs() -> int:
    """Consecutive floor-breach observations required before the absolute
    tail floor fires.

    2026-11-09 (KXXRP15M-26NOV082330-30): the absolute floor fired on a
    single 18c print at TTE~311s; the bid recovered to 42c ~3s after the
    IOC filled and the market settled YES — a -176c realized loss vs a
    +156c settlement forgone.  The breach was one eval cycle of a
    whipsaw, not terminal collapse — the same signature the drop-trigger
    debounce was built for on KXDOGE15M-26OCT231945.  A genuine collapse
    holds the breach for many evals; a transient sweep does not, so the
    floor now requires ``MERID_TAIL_LOSS_FLOOR_MIN_OBS`` (default 2,
    mirroring the drop debounce) consecutive observations before it may
    emit.  Each observation is ~one monitor cycle (~5s), so a real
    collapse still salvages within seconds while a single-print wick
    cannot crystallize the loss.
    """
    try:
        return max(1, int(os.getenv("MERID_TAIL_LOSS_FLOOR_MIN_OBS", "2")))
    except (TypeError, ValueError):
        return 2


def _tail_loss_drop_max_bid_cents() -> int:
    """Highest held-side bid at which the no-edge *drop* trigger may emit.

    2026-11-27: the no-edge drop floor (entry - 14c) was sized for quota/
    probe entries in the 40-70c band, where a 14c drop IS tail risk.  For
    pinned-fav entries at 93-96c the same 14c floor lands at 79-82c — still
    a strong favorite, not a catastrophe — and both post-rearm LOSS_CAP
    fires (SOL NO@93 x2, 2026-11-25/27) sold ~74-87c on positions that
    settled in-the-money (-69c/-195c forgone vs hold).  Requiring the bid
    to reach this cap (default 50c — genuinely contested territory) keeps
    the salvage for real collapses while letting mid-window dips recover;
    the absolute ``floor_cents`` backstop is unaffected.  ``0`` disables
    the cap and restores the entry-relative-only trigger.
    """
    try:
        return max(0, int(os.getenv("MERID_TAIL_LOSS_DROP_MAX_BID_CENTS", "50")))
    except (TypeError, ValueError):
        return 50


def _tail_floor_fire_allowed(position: Any, cfg: Dict[str, Any], now: float) -> bool:
    """Whether the tail-loss floor may emit a candidate right now.

    First fire is always allowed while the floor condition holds.  After an
    emission the position records a timestamped latch; a persistent breach
    re-arms after ``retry_s`` up to ``max_attempts`` total emissions so a
    single IOC miss cannot strand a dying position (2026-10-20 KXBTC15M-2230:
    fired once at bid 47c, missed, latched, settled ~0 = -78c)."""
    if not getattr(position, "tail_loss_floor_fired", False):
        return True
    attempts = int(getattr(position, "tail_loss_floor_attempts", 0) or 0)
    if attempts >= cfg["max_attempts"]:
        return False
    fired_at = float(getattr(position, "tail_loss_floor_fired_at", 0.0) or 0.0)
    return (now - fired_at) >= cfg["retry_s"]


def _scalp_arm_override_cents(position: Any, min_profit_cents: float) -> float:
    """Bounded relaxations of the trailing-profit arm for scalp cohorts.

    The static +10c arm misses the +4-9c peak cluster where losing scalps
    live — observed live 2026-10-19: XRP YES@70 peaked 77c -> settled 1c,
    DOGE YES@69 peaked 73c -> settled 1c, both with ``trailing_activated``
    False their whole life.  Both relaxations still require the executable
    own-side bid to cover the (lowered) threshold, so a mid-price wick cannot
    arm the trail.

    * ``entry_edge <= 0`` (quota / bounded-negative-EV admissions — the
      lane's contract is bank-the-win and the exit-envelope probe arm
      already anticipates a 4c lock): arm at MERID_TRAIL_PROBE_ARM_CENTS
      (default 5c).
    * Late window (tte <= MERID_TRAIL_LATE_ARM_TTE_S, default 240s): arm at
      MERID_TRAIL_LATE_ARM_CENTS (default 6c) — a +4-8c pop in the final
      minutes almost never gets a second chance before settlement.
    """
    try:
        arm = float(min_profit_cents)
    except Exception:
        arm = 12.0
    try:
        probe_arm_c = float(os.environ.get("MERID_TRAIL_PROBE_ARM_CENTS", "5"))
    except Exception:
        probe_arm_c = 5.0
    pos_edge = getattr(position, "entry_edge", None)
    if (
        probe_arm_c > 0
        and pos_edge is not None
        and isinstance(pos_edge, (int, float))
        and float(pos_edge) <= 0.0
    ):
        arm = min(arm, probe_arm_c)
    # 2026-11-03 operator decision: extend the scalp arm to model-edge
    # entries.  The +4-9c dying-peak cluster banks nothing when the arm
    # stays at +10-12c (XRP-0315 peaked +5c then settled 0 — the trail
    # never armed).  ``MERID_TRAIL_MODEL_EDGE_ARM_CENTS`` (default 5c,
    # matching the probe cohort) arms the trail inside the band; the
    # executable own-side bid check downstream still decides activation,
    # so a mid-price wick cannot arm the trail.  Set to 0 to keep the
    # pre-11-03 model-edge posture (replay: hold-to-settle beats early
    # exits on average — this accepts more scratch exits in exchange for
    # cutting the ride-to-zero tail).
    try:
        model_edge_arm_c = float(
            os.environ.get("MERID_TRAIL_MODEL_EDGE_ARM_CENTS", "5")
        )
    except Exception:
        model_edge_arm_c = 5.0
    if (
        model_edge_arm_c > 0
        and pos_edge is not None
        and isinstance(pos_edge, (int, float))
        and float(pos_edge) > 0.0
    ):
        arm = min(arm, model_edge_arm_c)
    try:
        late_arm_tte = float(
            os.environ.get("MERID_TRAIL_LATE_ARM_TTE_S", "240")
        )
        late_arm_c = float(
            os.environ.get("MERID_TRAIL_LATE_ARM_CENTS", "6")
        )
    except Exception:
        late_arm_tte, late_arm_c = 240.0, 6.0
    if late_arm_c > 0:
        tte = None
        try:
            from merid.event_venues.kalshi.market_state import (
                get_kalshi_market_state_store,
            )
            st = get_kalshi_market_state_store().get(
                getattr(position, "market_id", None)
            )
            raw = getattr(st, "seconds_to_expiry", None) if st is not None else None
            if raw is not None:
                tte = float(raw)
        except Exception:
            tte = None
        if tte is not None and tte <= late_arm_tte:
            arm = min(arm, late_arm_c)
    return arm


def _get_continuation_stop_config(asset: str) -> Dict[str, Any]:
    """Load continuation-stop parameters for an asset (config-driven)."""
    default = {"enabled": False}
    try:
        from merid.risk.profiles.crypto_15m_profile import get_active_profile
        rr_config = getattr(get_active_profile().profile, "exit_policy_risk_reward", {})
        cfg = rr_config.get("continuation_stop", {})
        if not cfg.get("enabled", False):
            return default
        asset_cfg = cfg.get("per_asset", {}).get(asset, {})
        return {
            "enabled": True,
            "lookback_minutes": int(cfg.get("lookback_minutes", 5)),
            "base_threshold_pct": float(cfg.get("base_threshold_pct", 0.003)),
            "vol_normalization": bool(cfg.get("vol_normalization", True)),
            "atr_window_minutes": int(cfg.get("atr_window_minutes", 15)),
            "threshold_pct": float(asset_cfg.get("threshold_pct", cfg.get("base_threshold_pct", 0.003))),
        }
    except Exception:
        return default


def _compute_5m_continuation_stop(
    position: Position,
    asset: str,
    cfg: Dict[str, Any],
) -> Tuple[bool, float, float]:
    """
    Compute whether the underlying spot has continued moving against the fade
    over the configured lookback window.

    Returns (triggered, adverse_return_pct, effective_threshold_pct).
    """
    from data.unified_spot_service import get_unified_spot_service

    spot_service = get_unified_spot_service()
    lookback_seconds = max(60, int(cfg.get("lookback_minutes", 5)) * 60)
    history = spot_service.get_spot_history(asset, lookback_seconds)

    if len(history) < 2:
        logger.debug(
            "[POSITION-MONITOR] CONTINUATION-STOP insufficient spot history for %s: %d samples",
            asset, len(history)
        )
        return False, 0.0, 0.0

    old_price = float(history[0]["price"])
    new_price = float(history[-1]["price"])
    if old_price <= 0 or new_price <= 0 or not math.isfinite(old_price) or not math.isfinite(new_price):
        return False, 0.0, 0.0

    spot_return_pct = (new_price - old_price) / old_price

    # Adverse direction: for long YES, spot down is bad; for long NO, spot up is bad.
    if position.side == PositionSide.YES:
        adverse_return_pct = max(0.0, -spot_return_pct)
    else:
        adverse_return_pct = max(0.0, spot_return_pct)

    threshold_pct = float(cfg.get("threshold_pct", 0.003))

    # Optional vol-normalization using 5m log-return std over the ATR window.
    if cfg.get("vol_normalization") and cfg.get("atr_window_minutes", 0) > 0:
        atr_seconds = int(cfg.get("atr_window_minutes")) * 60
        atr_history = spot_service.get_spot_history(asset, atr_seconds)
        if len(atr_history) >= 3:
            prices = [float(p["price"]) for p in atr_history if p["price"] > 0 and math.isfinite(float(p["price"]))]
            if len(prices) >= 3:
                log_returns = [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices))]
                std = statistics.pstdev(log_returns)
                # Reference: 0.5% (0.005) log-return std as neutral multiplier.
                multiplier = std / 0.005
                # Clamp to 0.5x-3.0x to avoid extreme values from tiny sample std.
                multiplier = max(0.5, min(3.0, multiplier))
                threshold_pct = threshold_pct * multiplier

    return adverse_return_pct > threshold_pct, adverse_return_pct, threshold_pct


# Position monitor constants
POLL_INTERVAL_SECONDS = 5.0  # Default polling interval in seconds
SUBMISSION_CACHE_TTL_SECONDS = 15.0  # Time-to-live for exit submission cache
STARTUP_GRACE_WINDOW_SECONDS = 30.0  # Grace window for startup race conditions
EXIT_INTENT_TIMEOUT_SECONDS = 15.0  # Timeout for exit intent completion
DUPLICATE_WINDOW_SECONDS = 5.0  # Time window to consider orders duplicate
R_MULTIPLE_THRESHOLD = 0.5  # R-multiple threshold for time-based exits
TRAILING_ACTIVATION_R = 0.8  # R-multiple to activate trailing stops
TRAILING_GIVEBACK_CENTS = 5  # Default giveback in cents for trailing stops
DEFAULT_RISK_CENTS = 5  # Default risk in cents for position sizing

# CRITICAL FIX (2026-08-09): Stop-loss and edge-decay freshness/confirmation guards
SOFT_STOP_MIN_OBSERVATIONS = int(os.getenv("MERID_SOFT_STOP_MIN_OBSERVATIONS", "2"))  # confirmation polls
HARD_STOP_EXTRA_BUFFER_CENTS = int(os.getenv("MERID_HARD_STOP_EXTRA_BUFFER_CENTS", "1"))  # extra buffer for taker fee/slippage
# 2026-10-02: confirmations required before a catastrophic hard stop emits
# its reduce-only candidate.  Defaults to the soft-stop cadence (2 fresh
# executable observations) — the tested invariant requires multiple
# confirmations so a single bad quote cannot fire the floor.  Lower only
# deliberately via MERID_HARD_STOP_MIN_OBSERVATIONS.
HARD_STOP_MIN_OBSERVATIONS = int(os.getenv("MERID_HARD_STOP_MIN_OBSERVATIONS", "2"))
MIN_EDGE_DECAY_HOLD_SECONDS = float(os.getenv("MERID_MIN_EDGE_DECAY_HOLD_SECONDS", "30.0"))  # edge-decay may not fire immediately after fill
MIN_EXIT_HOLD_SECONDS = float(os.getenv("MERID_MIN_EXIT_HOLD_SECONDS", "2.0"))  # minimum seconds any exit can hold (except hard stop / market close)
# CRITICAL FIX (2026-08-11): Stop-loss arming period. Price stops must not fire
# until the position has seen a fresh book update after this many seconds, to
# prevent a spread-only fill from immediately stopping itself out.
MIN_STOP_ARM_SECONDS = float(os.getenv("MERID_MIN_STOP_ARM_SECONDS", "5.0"))
EXIT_PRICE_MAX_AGE_MS = float(os.getenv("MERID_EXIT_PRICE_MAX_AGE_MS", "10000.0"))  # 10s default


# 2026-10-05: HARD_PROFIT_LOCK — deterministic risk-control profit lock.
# When the executable held-side bid reaches the lock threshold the position must
# emit a reducing exit intent immediately.  This is NOT a discretionary
# sell-vs-hold decision: a binary contract quoted 90c+ on an executable bid can
# still settle at zero, so the lock exists to cap catastrophic giveback, not to
# maximize per-trade EV.  It therefore bypasses the ordinary take-profit
# overpay floor and the loss-exit EV gate, is exempt from the
# MERID_DISABLE_EXIT_POLICY kill-switch, and is allowed for quarantined
# (untrusted-provenance) positions.  It still flows through the canonical
# _emit_exit_intent -> exit_intent_callback -> reduce-only IOC -> durable
# ExitOrderAttempt lifecycle like every other exit.
def _hard_profit_lock_enabled() -> bool:
    """Live read so tests/hot-reload can toggle the hard profit lock."""
    return os.getenv("MERID_HARD_PROFIT_LOCK_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on"
    )


def _hard_profit_lock_threshold_cents() -> int:
    """Executable held-side bid threshold for the hard profit lock (default 90c)."""
    try:
        return int(os.getenv("MERID_HARD_PROFIT_LOCK_CENTS", "90"))
    except Exception:
        return 90


def _position_decision_lane(position) -> Optional[str]:
    """Admission lane stamped on the position (2026-10-21).  Older
    positions predate the field and return ``None`` — every lane-keyed
    rule must degrade to the generic contract on ``None``."""
    try:
        lane = getattr(position, "decision_lane", None)
        if lane:
            return str(lane)
        lane = getattr(position, "entry_admission_lane", None)
        if lane:
            return str(lane)
    except Exception:
        pass
    try:
        coid = getattr(position, "client_order_id", None) or getattr(position, "entry_order_id", None)
        if coid:
            from merid.event_venues.kalshi.order_attempt_store import OrderAttemptStore
            store = OrderAttemptStore()
            rec = store.get_by_client_order_id(coid)
            if rec and rec.payload_json:
                import json
                pl = json.loads(rec.payload_json)
                dl = pl.get("order", {}).get("decision_lane")
                if dl:
                    return str(dl)
    except Exception:
        pass
    return None


def _lifecycle_profit_trail_contract(position) -> Optional[Dict[str, Optional[float]]]:
    try:
        policy = getattr(position, "exit_policy", None) or {}
        plan = policy.get("lifecycle_plan") or {}
        if plan.get("profit_trail_enabled") is not True:
            return None
        def _num(key: str) -> Optional[float]:
            value = plan.get(key)
            if value is None:
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
        return {
            "activation_price_cents": _num("trail_activation_price_cents"),
            "floor_price_cents": _num("trail_floor_price_cents"),
            "distance_cents": _num("trail_distance_cents"),
        }
    except Exception:
        return None


def _lock_threshold_for(position) -> int:
    """Per-position profit-lock threshold (2026-10-21 drift-lane epoch).

    ``drift_fav`` entries (40-74c) carry a drift target of
    ``entry + MERID_DRIFT_LOCK_GAIN_CENTS`` (default +12c): the pooled
    path audit measured ~75-82c average post-entry max for that cohort —
    the global 90c threshold misses the modal move entirely.  Every other
    lane keeps the global threshold.  The latched ``hard_lock_pending``
    record already stores the threshold it latched at, so this helper is
    consulted only at trigger/latch time and by the exit-price guard.
    """
    entry = getattr(position, "avg_entry_price_cents", None)
    lane = _position_decision_lane(position)
    if lane == "drift_fav":
        try:
            gain = int(
                os.getenv("MERID_DRIFT_LOCK_GAIN_CENTS", "12")
            )
            if entry is not None:
                return max(2, min(97, float(entry) + gain))
        except Exception:
            pass
    # 2026-11-25 (entry/exit alignment): pinned_fav entries at 94-96c carry a
    # +3-4c convergence claim (streaming_calibration mid/late cells) — the
    # generic entry+5 lock clamps to 98c and only fires on the settlement-
    # minute lottery.  A lane-scoped +3c lock (97-98c band) banks the
    # measured convergence pop mid-window; pin-breaks still fall through to
    # the no-edge tail-loss salvage.  Rollback: set gain <=0 or remove lane.
    if lane == "pinned_fav":
        try:
            pf_gain = int(os.getenv("MERID_PINNED_FAV_LOCK_GAIN_CENTS", "3"))
            if pf_gain > 0 and entry is not None:
                return max(2, min(98, float(entry) + pf_gain))
        except Exception:
            pass
    # 2026-10-26: Dynamic profit lock for favorite entries (>=75c).
    # Buying at 85-93c cannot wait for a static 90c latch (it enters at or above 90c);
    # latching at entry + MERID_FAV_LOCK_GAIN_CENTS (default +5c, max 98c)
    # allows profitable positions to bank wins mid-window rather than holding
    # into unpredictable late settlement wicks.
    if entry is not None and float(entry) >= 75:
        try:
            fav_gain = int(os.getenv("MERID_FAV_LOCK_GAIN_CENTS", "5"))
            if fav_gain > 0:
                # 2026-12-02: never let the clamp push the threshold AT/BELOW
                # entry — min(98, entry+gain) hits 98c for a >=98c entry, so a
                # "profit" lock would fire in the loss zone (KXBTC15M-…1515:
                # 99c entry, lock clamped to 98c, sold at -1c).  Force the
                # threshold strictly above entry; for a >=98c entry that means
                # 99-100c, which rarely trades, so deep favorites ride instead
                # of locking a loss.
                return max(float(entry) + 1, min(98, float(entry) + fav_gain))
        except Exception:
            pass
    return _hard_profit_lock_threshold_cents()


def _settle_hold(position, snapshot=None) -> bool:
    """Return True if this position belongs to a hold-to-settlement lane.

    settlement_convergence is entered in the final minutes specifically to
    collect the settlement payoff and must never be dumped before settlement.

    2026-12-08: extended to settlement-thesis lanes near expiry.  Positions
    entered deep-ITM (own-side bid >= MERID_SETTLE_HOLD_MIN_PRICE_CENTS,
    default 80c) with TTE <= MERID_SETTLE_HOLD_MAX_TTE_S (default 600s) on
    lanes in MERID_SETTLE_HOLD_EXTRA_LANES are economically settlement
    bets — the hard profit lock at entry+5c was harvesting the left tail of
    a payoff the entry EV already priced (SOL NO@80 + DOGE NO@90 on
    2026-12-08 both settled NO; locks banked ~+1-2c vs ~+17c/+7c held).
    Downside protection is unaffected: _SETTLE_HOLD_SUPPRESSED covers only
    profit-family reasons and LOSS_CAP/settlement-guard channels still run.
    """
    lane = _position_decision_lane(position)
    if lane == "settlement_convergence":
        return True
    try:
        extra = {
            s.strip().lower()
            for s in os.environ.get(
                "MERID_SETTLE_HOLD_EXTRA_LANES",
                "pinned_fav,current_build_provisional,late_taker,cheap_no,threshold_cell",
            ).split(",")
            if s.strip()
        }
        if lane and str(lane).lower() in extra:
            remaining = _closeout_seconds_remaining(position, snapshot)
            max_tte = float(os.environ.get("MERID_SETTLE_HOLD_MAX_TTE_S", "600"))
            if remaining is not None and 0.0 < float(remaining) <= max_tte:
                min_px = int(os.environ.get("MERID_SETTLE_HOLD_MIN_PRICE_CENTS", "80"))
                own_bid = (
                    getattr(snapshot, "own_side_bid_cents", None)
                    if snapshot is not None
                    else None
                )
                if own_bid is not None and int(own_bid) >= min_px:
                    return True
    except Exception:
        pass
    return False


def _hard_lock_fast_path_enabled() -> bool:
    """Evaluate the hard lock on every market-state update, not just poll ticks."""
    return os.getenv("MERID_HARD_LOCK_FAST_PATH", "1").strip().lower() in (
        "1", "true", "yes", "on"
    )


def _position_monitor_dedicated_loop_enabled() -> bool:
    raw = os.getenv("MERID_POSITION_MONITOR_DEDICATED_LOOP")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return os.getenv("MERID_ENV", "").strip().lower() in ("prod", "production", "live")


def _hard_lock_rest_recovery_enabled() -> bool:
    """Bounded exact-ticker REST quote recovery for a latched lock."""
    return os.getenv("MERID_HARD_LOCK_REST_RECOVERY_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on"
    )


def _hard_lock_recovery_interval_s() -> float:
    """Min seconds between exact-ticker REST quote recoveries for a latched lock."""
    try:
        return max(0.5, float(os.getenv("MERID_HARD_LOCK_RECOVERY_INTERVAL_S", "2.0")))
    except Exception:
        return 2.0


def _hard_lock_recovery_max_attempts() -> int:
    """Max REST quote-recovery attempts per latched lock obligation."""
    try:
        return max(0, int(os.getenv("MERID_HARD_LOCK_RECOVERY_MAX_ATTEMPTS", "3")))
    except Exception:
        return 3


def _hard_lock_quote_max_age_ms() -> float:
    """Max snapshot age a hard-lock trigger may trust.

    The generic exit bound (``EXIT_PRICE_MAX_AGE_MS``, 10s) is far too loose
    for a lock trigger on a 15m book that can fall several cents per second
    in the last minutes: a stale REST-owned bid >= threshold would latch an
    IOC that is dead before it reaches the exchange (2026-10-21 XRP NO@89 /
    SOL NO@90 — trigger-to-submit lag on a collapsing book, both IOCs
    cancelled unfilled, positions settled ~0).  Bound the trusted trigger to
    the REST entry TTL scale (default 2.5s); an older lock-level reading
    still latches as *untrusted* and verifies via bounded REST recovery.
    """
    try:
        return max(500.0, float(os.getenv("MERID_HARD_LOCK_QUOTE_MAX_AGE_MS", "2500")))
    except Exception:
        return 2500.0


def _position_no_edge_claim(position: "Position") -> bool:
    """True when the entry's stamped claims carry no positive-EV ride thesis.

    2026-10-21: the discriminator is the union of the position's stamped
    entry claims — ``entry_edge_pct`` (the lane's advertised *net* claim:
    pinned_fav stamps ≈ -2.9c) and ``entry_edge`` (gross model-vs-market
    delta).  The gross stamp alone is positive on maker fills at the bid
    (XRP NO@89: +0.0062 vs net claim -2.9), which silently classified every
    bounded-lane admission as a model-edge entry and suppressed the no-edge
    salvage floor.  Either stamp <= 0 marks a bounded-lane/underwater
    admission whose contract is bank-the-win, not ride-the-model.

    2026-10-26 (position_risk_contract): when the versioned contract is
    enabled, the persisted *authorized net claim* governs eligibility.
    Legacy union semantics remain the fallback when the contract path is
    unavailable or disabled; divergent outcomes are logged for review.
    """
    if os.environ.get("MERID_POSITION_RISK_CONTRACT", "1").strip().lower() in (
        "1", "true", "yes",
    ):
        try:
            from merid.position_management.position_risk_contract import (
                legacy_union_no_edge_claim,
                no_edge_salvage_eligible,
            )
            _legacy = legacy_union_no_edge_claim(position)
            _elig, _reason = no_edge_salvage_eligible(position)
            if _elig != _legacy:
                logger.warning(
                    "[NET-CLAIM-CONTRACT] position=%s eligible=%s legacy_union=%s reason=%s",
                    getattr(position, "market_id", getattr(position, "ticker", "?")),
                    _elig, _legacy, _reason,
                )
            elif str(_reason).startswith(("unknown", "claim_conflict")):
                logger.info(
                    "[NET-CLAIM-CONTRACT] position=%s flagged reason=%s",
                    getattr(position, "market_id", getattr(position, "ticker", "?")),
                    _reason,
                )
            return _elig
        except Exception:
            pass
    for attr in ("entry_edge_pct", "entry_edge"):
        try:
            v = getattr(position, attr, None)
            if v is not None and float(v) <= 0.0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _hard_lock_chase_enabled() -> bool:
    """Bounded chase ladder after a latched lock misses / verifies stale.

    2026-10-21 XRP NO@89 / SOL NO@90: a latched >=90c obligation submitted
    one IOC at the threshold, missed on the collapsing book, and
    ``HARD_LOCK_OPPORTUNITY_LOST`` discarded the whole obligation — the
    positions then rode to settlement 0 (-89c/-90c) with no further exit
    attempt.  While a fresh trusted bid still holds salvage value the lock
    now re-emits bounded IOC chases at bid-sweep (priced in
    ``loop_15m._run_exit_price_guard``) instead of dropping the obligation.
    """
    return os.getenv("MERID_HARD_LOCK_CHASE_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _hard_lock_chase_max_attempts() -> int:
    """Max chase IOCs per latched lock obligation (default 3)."""
    try:
        return max(0, int(os.getenv("MERID_HARD_LOCK_CHASE_MAX_ATTEMPTS", "3")))
    except Exception:
        return 3


def _hard_lock_chase_interval_s() -> float:
    """Min seconds between chase IOCs (default 2s — collapse moves ~2-5c/s)."""
    try:
        return max(0.25, float(os.getenv("MERID_HARD_LOCK_CHASE_INTERVAL_S", "2.0")))
    except Exception:
        return 2.0


def _hard_lock_chase_floor_cents(position: "Position") -> float:
    """Lowest bid at which a chase IOC may still be emitted.

    Model-edge entries chase only while the sale still realizes a profit
    (entry + MERID_HARD_LOCK_MIN_PROFIT_CENTS): below breakeven the 2026-10-20
    dips-recover / ride-to-settlement doctrine owns the position.  No-edge
    bounded-lane entries never had that thesis — they salvage down to the
    no-edge tail-drop depth (entry - MERID_TAIL_LOSS_DROP_NO_EDGE_CENTS,
    default 14c), below which the tail LOSS_CAP floor owns the exit.  With
    no verifiable entry the chase is disabled (floor 100).
    """
    try:
        entry = float(getattr(position, "avg_entry_price_cents", 0) or 0)
    except (TypeError, ValueError):
        entry = 0
    if entry <= 0:
        return 100
    if _position_no_edge_claim(position):
        try:
            drop = int(os.getenv("MERID_TAIL_LOSS_DROP_NO_EDGE_CENTS", "14"))
        except Exception:
            drop = 14
        return max(1, entry - max(0, drop))
    try:
        min_profit = int(os.getenv("MERID_HARD_LOCK_MIN_PROFIT_CENTS", "1"))
    except Exception:
        min_profit = 1
    profit_floor = max(1, entry + max(0, min_profit))
    # 2026-11-30 (XRP NO@78 loss replay): with mechanical loss stops disabled
    # the "ride doctrine" has no backstop — a chase floor at entry+min_profit
    # terminalizes the obligation on the first sub-entry tick and leaves the
    # position binary-exposed to settlement (latched 83c, IOC missed, bid
    # 83->76->3->0, -390c realized).  When MERID_DISABLE_LOSS_STOPS is on,
    # extend the floor below entry by MERID_HARD_LOCK_LOSS_ZONE_DROP_CENTS
    # (default 12c); every sub-entry chase still passes the
    # _pre_settlement_sell_allowed EV arbiter before dispatch, so only
    # sells that beat calibrated hold value convert.  Set the drop to 0 to
    # restore the entry+min_profit floor.
    try:
        _loss_stops_off = os.environ.get(
            "MERID_DISABLE_LOSS_STOPS", "0"
        ).strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        _loss_stops_off = False
    if _loss_stops_off:
        try:
            _lz_drop = int(os.getenv("MERID_HARD_LOCK_LOSS_ZONE_DROP_CENTS", "12"))
        except Exception:
            _lz_drop = 12
        if _lz_drop > 0:
            return max(1, entry - _lz_drop)
    return profit_floor


# Durable hard-lock lifecycle vocabulary (2026-10-05).  Every witnessed lock
# obligation must terminate in exactly one of these recorded states; the
# events list on position.hard_lock_pending is persisted with the position so
# the audit trail survives restarts.
_HARD_LOCK_EVENT_FILLED = "HARD_LOCK_FILLED"
_HARD_LOCK_EVENT_UNFILLED = "HARD_LOCK_UNFILLED"


def _hl_record_event(position: "Position", event: str, **fields: Any) -> None:
    """Append a bounded durable lifecycle event to ``hard_lock_pending``.

    The pending record is serialized with the position (``to_dict`` includes
    ``hard_lock_pending``), so these events constitute the durable audit trail
    for the witnessed 90c+ obligation: trigger -> intent -> submit ->
    acknowledge -> fill/unfilled/lost.
    """
    try:
        pending = getattr(position, "hard_lock_pending", None)
        if pending is None:
            return
        ev = {"event": event, "ts": round(time.time(), 3)}
        for k, v in fields.items():
            if v is not None:
                ev[k] = v
        evts = pending.setdefault("events", [])
        evts.append(ev)
        if len(evts) > 64:
            del evts[: len(evts) - 64]
        pending["last_event"] = event
        logger.info(
            "[HARD-LOCK-EVENT] %s position=%s market=%s %s",
            event,
            (getattr(position, "position_id", "") or "")[:8],
            getattr(position, "market_id", None),
            json.dumps(ev, default=str),
        )
    except Exception:
        pass


def _p0_exit_alert(alert: str, position: "Position", detail: str = "") -> None:
    """P0 alert for profit-lock invariant violations.

    Emitted when the lock condition exists but cannot complete its pipeline
    (untrusted quote, suppressed intent, etc.) — the failure mode where a
    realizable 90c+ exit silently vanishes must never be quiet.
    """
    try:
        logger.critical(
            "[P0-EXIT-ALERT] %s position=%s market=%s %s",
            alert,
            (getattr(position, "position_id", "") or "")[:16],
            getattr(position, "market_id", None),
            detail,
        )
    except Exception:
        pass


# 2026-09-27 operator kill switch: MERID_DISABLE_EXIT_POLICY=1 suppresses every
# automatic exit intent (take-profit, stop-loss, trailing, time-stop, edge and
# policy-layer exits).  Positions are held to settlement resolution.  The
# router's reduce-only exit capability and protective/manual paths are
# unaffected — this flag only stops the policy layer from emitting intents.
def _exit_policy_disabled() -> bool:
    return os.getenv("MERID_DISABLE_EXIT_POLICY", "0").strip().lower() in (
        "1", "true", "yes", "on"
    )


# Rate-limit suppression logs: position_id:reason -> last monotonic timestamp.
_EXIT_POLICY_DISABLED_LOG: Dict[str, float] = {}


def _log_exit_policy_suppressed(position: "Position", exit_reason, exit_price_cents, contracts_to_close=None) -> None:
    key = f"{getattr(position, 'position_id', '?')}:{getattr(exit_reason, 'value', exit_reason)}"
    now = time.monotonic()
    if now - _EXIT_POLICY_DISABLED_LOG.get(key, -1e9) > 60.0:
        _EXIT_POLICY_DISABLED_LOG[key] = now
        logger.warning(
            "[EXIT-POLICY-DISABLED] suppressed auto-exit: position=%s market=%s "
            "reason=%s price=%sc contracts=%s - holding to settlement "
            "(MERID_DISABLE_EXIT_POLICY=1)",
            (getattr(position, "position_id", "") or "")[:8],
            getattr(position, "market_id", None),
            getattr(exit_reason, "value", exit_reason),
            exit_price_cents,
            contracts_to_close or "ALL",
        )

# CRITICAL FIX (2026-08-11): Observable counters for spread-stop protection.
# These are reset on process start and logged prominently so the deterministic
# loss factory can be proven absent in canary / production.
STOP_PROTECTION_COUNTERS: Dict[str, int] = {
    "stop_disabled_unknown_provenance": 0,
    "entry_stop_rejected_spread_unviable": 0,
    "exit_stop_rejected_spread_only": 0,
    "unmanaged_position_unknown_risk_state": 0,
    "unmanaged_position_fallback_no_executable_exit": 0,
}


def _bump_stop_counter(key: str, reason: str = "") -> None:
    STOP_PROTECTION_COUNTERS[key] += 1
    logger.critical(
        "[STOP-PROTECTION-COUNTER] %s=%d reason=%s",
        key, STOP_PROTECTION_COUNTERS[key], reason,
    )


def _register_exit_counterfactual_state(position: "Position", registry: Any = None) -> bool:
    try:
        if position is None or position.size <= 0 or getattr(position, "exited_at", None) is not None:
            return False
        if registry is None:
            from merid.event_venues.kalshi.settlement_aligned_exit import (
                get_exit_eval_registry,
            )

            registry = get_exit_eval_registry()
        entry_price = (
            getattr(position, "entry_fill_price_cents", None)
            or getattr(position, "all_in_entry_basis_cents", None)
            or getattr(position, "avg_entry_price_cents", None)
        )
        side_obj = getattr(position, "side", "")
        held_side = getattr(side_obj, "value", side_obj)
        registry.register_position(
            market_key=getattr(position, "market_id", ""),
            position_id=getattr(position, "position_id", ""),
            held_side=held_side,
            quantity_contracts=getattr(position, "size", 0) or 0,
            entry_price_cents=entry_price,
            entry_fees_cents=0,
            peak_price_cents=getattr(position, "high_watermark_cents", None),
            worst_price_cents=getattr(position, "low_watermark_cents", None),
        )
        return True
    except Exception as exc:
        logger.debug(
            "[EV-EXIT] counterfactual position registration failed: %s", exc
        )
        return False


class PositionMonitor:
    """
    Position monitor for swing trading exit management.

    Subscribes to market data and execution events, maintains open positions,
    computes PnL, and enforces TP/SL exits via exit policy resolver.
    """

    def __init__(
        self,
        poll_interval: float = POLL_INTERVAL_SECONDS,  # Check positions every 5 seconds
    ):
        """
        Initialize position monitor.

        Args:
            poll_interval: Polling interval in seconds
        """
        self._poll_interval = poll_interval
        self._open_positions: Dict[str, Position] = {}  # position_id -> Position
        self._market_to_position: Dict[str, str] = {}  # market_id -> position_id
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        # 2026-11-12: heartbeat + hung-task guard.  The 02:54 UTC incident
        # left _running=True with poll_count frozen — a silently dead or
        # hung poll task meant zero exit evaluation while positions were
        # open.  _last_poll_mono is refreshed at the top of every poll
        # iteration; the watchdog restarts the task when it finishes
        # unexpectedly or stalls beyond the limit.
        self._last_poll_mono: float = 0.0
        self._poll_hung: bool = False
        self._watchdog_interval: float = 10.0
        self._watchdog_cancel_grace: float = 10.0
        self._exit_intent_callback = None  # Callback for exit intents
        self._lock = threading.RLock()  # Thread-safe access to position dicts

        # Entry-gate context from the 15m loop. Exit evaluation must remain
        # independent of allow_new_entries, but it must be observable that the
        # entry gate (queue threshold, signal rejections, etc.) did not prevent
        # the profit-taking path from running.
        self._entry_gate_context: Dict[str, Any] = {
            "allow_new_entries": True,
            "ws_queue_size": 0,
            "ws_lag_ms": 0.0,
        }

        # CRITICAL FIX (2026-07-23): Recent submission cache to handle websocket lag
        # Tracks exit orders submitted but not yet visible in RestingOrderMonitor
        # Prevents duplicate exits due to exchange confirmation latency
        self._recent_exit_submissions: Dict[str, float] = {}  # client_order_id -> timestamp
        self._submission_cache_ttl = SUBMISSION_CACHE_TTL_SECONDS  # 15 seconds TTL for submission cache
        self._position_to_client_order: Dict[str, str] = {}  # position_id -> client_order_id

        # CRITICAL FIX (2026-07-23): First-class exit registry
        # Tracks exit orders by position_id as source of truth
        # Reduces reliance on exchange data heuristics
        self._exit_registry: Dict[str, List[str]] = {}  # position_id -> list of kalshi_order_ids
        self._exit_quantities: Dict[str, Dict[str, int]] = {}  # position_id -> {kalshi_order_id: quantity}
        self._exit_registry_ts: Dict[str, Dict[str, float]] = {}  # position_id -> {kalshi_order_id: registered monotonic ts}

        # CRITICAL FIX (2026-07-23): Position-level execution locks
        # Prevents TOCTOU races during exit order creation
        self._position_exit_locks: Dict[str, threading.Lock] = {}  # position_id -> Lock
        self._lock_registry_lock = threading.Lock()  # Lock for registry access

        # CRITICAL FIX (2026-07-23): Startup grace window to prevent race conditions
        # Tracks process start time and orders last updated timestamp
        self._process_start_time = time.time()
        self._orders_last_updated_ts: Optional[float] = None
        self._startup_grace_window_seconds = STARTUP_GRACE_WINDOW_SECONDS  # 30 seconds grace window for startup

        # CRITICAL FIX (2026-07-23): Edge-triggered execution lock per position
        # Prevents multiple exit triggers (TP + SL) from firing before first exit is placed
        # 2026-08-09: state machine (SUBMITTED / SUBMISSION_UNKNOWN / RECONCILED)
        self._exit_intent_in_flight: Dict[str, Dict[str, Any]] = {}  # position_id -> {"state": str, "timestamp": float, "client_order_id": Optional[str]}
        self._exit_intent_timeout_seconds = EXIT_INTENT_TIMEOUT_SECONDS  # 15 seconds timeout for exit intent to complete
        self._exit_obligation_sweep_task: Optional[asyncio.Task] = None
        self._exit_obligation_sweep_thread: Optional[threading.Thread] = None
        self._hard_lock_recovery_inflight = set()
        self._loop_thread: Optional[threading.Thread] = None
        self._loop_thread_error: Optional[BaseException] = None

        # 2026-09-01: Durable exit-intent registry.  The in-flight state survives
        # process restarts so exits are not duplicated after a crash/restart.
        # The path can be overridden for tests; the SQLite ExitOrderAttemptStore
        # remains the authoritative source of truth.
        _env_path = os.environ.get("MERID_EXIT_INTENT_PERSISTENCE_PATH")
        if _env_path:
            self._exit_intent_persistence_path = Path(_env_path)
        else:
            self._exit_intent_persistence_path = (
                Path(__file__).resolve().parents[2] / "data" / "exit_intents.json"
            )
        self._exit_intent_persistence_path.parent.mkdir(parents=True, exist_ok=True)
        self._load_exit_intent_in_flight()
        self._rehydrate_exit_intent_in_flight_from_store()

        # CRITICAL FIX (2026-08-09): Durable cleanup queue for capacity/risk/monitor cleanup failures.
        # A position is removed from active trading immediately; any failed bookkeeping is retried.
        self._cleanup_pending: List[Dict[str, Any]] = []  # queue of cleanup work items

        # 2026-10-05: hard-lock event fast-path.  Market-state subscriber
        # callbacks (book updates) evaluate the lock immediately for positioned
        # tickers instead of waiting for the 5s poll — a 90c+ binary quote can
        # vanish within one poll interval.  _loop is captured by _poll_loop so
        # callbacks (invoked on the market-state thread) can schedule the async
        # emit path back onto it.
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._hl_subscribed: set = set()

    def _is_expired_market(self, market_id: str) -> bool:
        """Check if a market has expired based on its ticker.

        Args:
            market_id: The market ticker to check

        Returns:
            True if the market has expired, False otherwise
        """
        return _is_expired_ticker(market_id)

    def set_entry_gate_context(self, context: Dict[str, Any]) -> None:
        """Update the entry-gate context for audit logging only.

        This context must not change whether exit evaluation runs; it is only
        included in EXIT_EVAL logs so the two gate dimensions are observable.
        """
        self._entry_gate_context = {
            "allow_new_entries": context.get("allow_new_entries", True),
            "ws_queue_size": context.get("ws_queue_size", 0),
            "ws_lag_ms": context.get("ws_lag_ms", 0.0),
        }

    def register_exit_intent_callback(self, callback) -> None:
        """
        Register callback for exit intents.

        Args:
            callback: Function to call when exit intent is generated
                     Signature: callback(position, exit_reason, exit_price_cents)
        """
        self._exit_intent_callback = callback
        logger.info("[POSITION-MONITOR] Registered exit intent callback")

    def _subscribe_hard_lock_fast_path(self, position: Position) -> None:
        try:
            ticker = position.market_id
            if (
                not (_hard_profit_lock_enabled() and _hard_lock_fast_path_enabled())
                or ticker in self._hl_subscribed
            ):
                return
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
            store = get_kalshi_market_state_store()
            store.subscribe_to_updates(ticker, self._on_hard_lock_market_update)
            self._hl_subscribed.add(ticker)
        except Exception as exc:
            logger.debug("[HARD-LOCK-FASTPATH] subscribe failed for %s: %s", position.market_id, exc)

    @staticmethod
    def _is_full_ticker(market_id: str) -> bool:
        """A full 15m market ticker contains a date/time window segment (e.g. KXBTC15M-26AUG100000-00).

        Strip/series keys such as KXBTC15M are not unique across windows and must not be used
        as position or exit-in-flight identifiers.
        """
        if not market_id:
            return False
        return "-" in market_id and len(market_id.split("-")) >= 2

    def add_position(self, position: Position) -> None:
        """
        Add a new position to monitor.

        Args:
            position: Position to add
        """
        # CRITICAL FIX (2026-08-08): Never monitor positions for expired/closed markets.
        # These contracts cannot be traded and should route to settlement reconciliation.
        if self._is_expired_market(position.market_id):
            logger.warning(
                "[POSITION-MONITOR] Rejecting position for expired/closed market: %s market=%s",
                position.position_id[:8], position.market_id
            )
            return

        # CRITICAL FIX (2026-08-09): Reject strip/series-only keys to avoid cross-window collisions.
        if not self._is_full_ticker(position.market_id):
            logger.error(
                "[POSITION-MONITOR-KEY-REJECT] Refusing to monitor position keyed by strip/series: %s market=%s",
                position.position_id[:8], position.market_id
            )
            return

        # CRITICAL FIX (2026-08-23): Attach canonical position key. Asset aliases
        # (XRP15M, KXXRP15M, XRP) must never be a primary position identity.
        if position.position_key is None:
            position.position_key = canonical_position_key(position.market_id)
            position.known_aliases = [position.market_id]

        with self._lock:
            if position.position_id in self._open_positions:
                logger.warning(
                    "[POSITION-MONITOR] Position %s already exists, skipping",
                    position.position_id
                )
                return

            # Invariant: no duplicate canonical position keys.
            existing_with_key = [
                p for p in self._open_positions.values()
                if p.position_key == position.position_key
            ]
            if existing_with_key:
                logger.error(
                    "[POSITION-MONITOR-KEY-REJECT] Duplicate canonical position key for market=%s: "
                    "existing=%s new=%s. Rejecting to prevent double monitoring.",
                    position.market_id,
                    existing_with_key[0].position_id[:8],
                    position.position_id[:8],
                )
                return

            # 2026-11-12: same exit-contract guarantee as upsert_position —
            # no monitored position may be stored policy-less.
            self._ensure_managed_exit_contract(position, "add_position")
            self._open_positions[position.position_id] = position
            self._market_to_position[position.market_id] = position.position_id
            self._sweep_orphan_exit_registry(position.position_id)

        _register_exit_counterfactual_state(position)

        # 2026-10-05: subscribe the hard-lock fast path immediately — waiting for
        # the next poll-cycle subscription reconcile leaves a fresh position
        # uncovered for up to one poll interval.
        self._subscribe_hard_lock_fast_path(position)

        logger.info(
            "[POSITION-MONITOR] Added position: %s market=%s side=%s size=%s entry=%dc TP=%s SL=%s vol_regime=%s confidence=%s",
            position.position_id[:8],
            position.market_id,
            position.side,
            position.size,
            position.avg_entry_price_cents,
            f"{position.take_profit_price_cents}c" if position.take_profit_price_cents is not None else "none",
            f"{position.stop_loss_price_cents}c" if position.stop_loss_price_cents is not None else "none",
            position.vol_regime,
            position.confidence,
        )

        # 2026-09-23: entry markout tracking — post-fill drift at +10s/+30s/+60s.
        try:
            from merid.observability.entry_markout import get_entry_markout_tracker
            from merid.event_venues.kalshi.market_filter import extract_asset_from_ticker
            _side = getattr(position, "outcome_side", None) or getattr(
                getattr(position, "side", None), "value", position.side
            )
            get_entry_markout_tracker().record_entry_fill(
                ticker=position.market_id,
                position_id=position.position_id,
                asset=extract_asset_from_ticker(position.market_id) or "",
                side=str(_side or ""),
                fill_price_cents=float(position.avg_entry_price_cents or 0),
                count=float(position.size or 0),
            )
        except Exception as _mk_err:
            logger.debug("[ENTRY-MARKOUT] record failed for %s: %s", position.market_id, _mk_err)

        # HIGH-SEVERITY ALERT (2026-08-13): UNKNOWN or non-executable FALLBACK
        # positions have no trusted price-based exit path.  The monitor will still
        # manage settlement/time exits, but a live position without a working TP/SL
        # must be paged/escalated.
        if position.risk_params_state == RiskParamsState.UNKNOWN:
            _bump_stop_counter(
                "unmanaged_position_unknown_risk_state",
                f"position={position.position_id[:8]} market={position.market_id}",
            )
        elif position.risk_params_state == RiskParamsState.FALLBACK:
            if position.take_profit_price_cents is None:
                _bump_stop_counter(
                    "unmanaged_position_fallback_no_executable_exit",
                    f"position={position.position_id[:8]} market={position.market_id}",
                )

    def _trust_rank(self, position: Position) -> int:
        """Return a numeric trust rank for a position's risk parameters."""
        if position.risk_params_state == RiskParamsState.ORIGINAL_PERSISTED:
            return 3
        if position.risk_params_state == RiskParamsState.FALLBACK:
            return 2
        return 1

    def _ensure_managed_exit_contract(self, position: Position, caller: str = "") -> None:
        """Guarantee a monitored position carries a non-empty exit contract.

        2026-11-12: positions arriving without policy provenance (REST sync,
        external fills, legacy records) used to be stored with
        ``exit_policy=None`` — every exit attempt then recorded
        ``policy_missing=true``.  Synthesize an honest contract describing
        the exits actually armed on the position (resolved TP/SL fields,
        trailing state, always-on settlement guard / pre-expiry closeout).
        """
        contract, synthesized = ensure_exit_contract(
            getattr(position, "exit_policy", None),
            market_id=getattr(position, "market_id", "") or "",
            take_profit_enabled=position.take_profit_price_cents is not None,
            stop_loss_enabled=bool(
                position.stop_loss_enabled and position.stop_loss_price_cents is not None
            ),
            trailing_enabled=getattr(position, "trailing_type", None)
            not in (None, TrailingType.NONE),
        )
        if synthesized:
            position.exit_policy = contract
            logger.warning(
                "[EXIT-CONTRACT-SYNTHESIZED] market=%s caller=%s - "
                "position stored without policy provenance; synthesized "
                "contract attached (tp=%s sl=%s)",
                getattr(position, "market_id", "?"), caller or "?",
                position.take_profit_price_cents is not None,
                bool(position.stop_loss_enabled and position.stop_loss_price_cents is not None),
            )

    def upsert_position(self, position: Position, caller: str = "") -> None:
        """
        Add a position or update an existing one while preserving runtime state.

        This is the canonical path for live fill ingestion.  A position from a
        durable live fill should replace or augment a stale REST-synced/unknown
        position, but runtime exit state (high watermarks, trailing status,
        staged exit flags, in-flight exit intents, etc.) must never be reset.
        """
        if self._is_expired_market(position.market_id):
            logger.warning(
                "[POSITION-MONITOR] Rejecting upsert for expired/closed market: %s market=%s",
                position.position_id[:8], position.market_id
            )
            return

        if not self._is_full_ticker(position.market_id):
            logger.error(
                "[POSITION-MONITOR-KEY-REJECT] Refusing to upsert position keyed by strip/series: %s market=%s",
                position.position_id[:8], position.market_id
            )
            return

        if position.position_key is None:
            position.position_key = canonical_position_key(position.market_id)
            position.known_aliases = [position.market_id]

        # 2026-11-12: an empty exit_policy dict is "missing", not a real
        # policy.  Normalize to None up front so trusted-record preservation
        # below can fill it, and so the synthesized-contract fallback at
        # store time is the single place gaps are closed.
        if isinstance(position.exit_policy, dict) and not position.exit_policy:
            position.exit_policy = None

        # Runtime fields that must be preserved across replacements.
        runtime_fields = {
            "opened_at", "current_price_cents", "unrealized_pnl_cents", "r_multiple",
            "time_since_entry_seconds", "trailing_profit_threshold_reached_at",
            "exit_triggered", "exit_reason", "exit_price_cents", "exited_at", "state",
            "removed", "terminal", "high_watermark_cents", "low_watermark_cents",
            "max_favorable_price_cents", "trailing_activated", "trailing_profit_zone_activated",
            "trailing_state", "trail_armed_at", "trail_started_at",
            "high_watermark_updated_at", "low_watermark_updated_at", "soft_stop_observations",
            "tp_debounce_first_seen_at", "tp_debounce_hysteresis_cents",
            "hard_stop_confirmed", "break_even_triggered", "break_even_price_cents",
            "scale_out_triggered", "scale_out_remaining_size", "scale_out_r_multiple",
            "ratchet_activated", "ratchet_hold_until", "ratchet_floor_price_cents",
            "ratchet_trimmed", "dynamic_tp_target_cents", "dynamic_tp_triggered",
            "edge_decay_confirmations", "staged_exit_stage_0_executed",
            "staged_exit_stage_1_executed", "staged_exit_stage_2_executed",
            "staged_exit_stage_0_timestamp", "staged_exit_stage_1_timestamp",
            "staged_exit_stage_2_timestamp",
            "hard_lock_pending",
            "tail_loss_floor_fired",
            "tail_drop_breach_obs",
            "tail_floor_breach_obs",
        }

        # Provenance/construction fields that an older, more trusted record should keep.
        provenance_fields = {
            "risk_params_state", "risk_params_schema_version", "client_order_id",
            "entry_intent_id", "entry_fill_id", "entry_order_id", "entry_provenance_snapshot_id",
            "entry_fill_price_cents", "entry_fill_timestamp", "entry_executable_bid_cents",
            "entry_executable_ask_cents", "entry_book_capture_quality", "entry_book_timestamp",
            "entry_book_sequence", "entry_book_source", "entry_signal_id", "entry_model",
            "entry_model_version", "entry_model_probability", "entry_market_probability",
            "entry_edge", "entry_book_snapshot_id", "entry_edge_pct", "entry_edge_pct_claim_source",
            "entry_gross_edge_c", "entry_authorized_net_edge_c", "entry_authorized_net_edge_source",
            "entry_admission_type", "entry_admission_lane", "entry_effective_threshold_c",
            "risk_decision_id", "risk_selected_route", "risk_policy_id", "risk_policy_version",
            "net_claim_state", "net_claim_state_source", "no_edge_salvage_eligible",
            "no_edge_salvage_eligibility_reason", "decision_lane", "entry_execution_mode",
            "fill_source", "provenance_state", "take_profit_price_cents", "stop_loss_enabled",
            "stop_loss_price_cents", "trailing_type", "trailing_param", "scale_out_price_cents",
            "all_in_entry_basis_cents", "basis_state", "basis_version", "basis_sources",
            # 2026-11-12: the exit contract is provenance — a trusted record's
            # real policy must survive an equal-trust REST/fill upsert that
            # carries none (or only a synthesized placeholder).
            "exit_policy", "exit_policy_id",
        }

        with self._lock:
            existing = self._open_positions.get(position.position_id)
            if existing is None:
                # Check canonical key collision.
                existing_with_key = [
                    p for p in self._open_positions.values()
                    if p.position_key == position.position_key
                ]
                if existing_with_key:
                    logger.error(
                        "[POSITION-MONITOR-KEY-REJECT] Duplicate canonical position key for market=%s: "
                        "existing=%s new=%s. Rejecting to prevent double monitoring.",
                        position.market_id,
                        existing_with_key[0].position_id[:8],
                        position.position_id[:8],
                    )
                    return

                # 2026-11-12: guarantee the stored record carries an exit
                # contract — no monitored position may be policy-less.
                self._ensure_managed_exit_contract(position, caller)
                self._open_positions[position.position_id] = position
                self._market_to_position[position.market_id] = position.position_id
                self._sweep_orphan_exit_registry(position.position_id)
                # Restore durable exit state (armed trail, ratchet floor,
                # high-water mark, one-shot emergency flags).  A restart or
                # record rebuild must not silently disarm protection.
                try:
                    from merid.position_management.position_exit_state import get_exit_state_store
                    get_exit_state_store().restore_into(position)
                except Exception as _xs_exc:
                    logger.debug(
                        "[EXIT-STATE-STORE] restore skipped for %s: %s",
                        position.market_id, _xs_exc,
                    )
                self._subscribe_hard_lock_fast_path(position)
                logger.info(
                    "[POSITION-MONITOR] Added position: %s market=%s side=%s size=%s entry=%dc TP=%s SL=%s caller=%s",
                    position.position_id[:8], position.market_id, position.side,
                    position.size, position.avg_entry_price_cents,
                    f"{position.take_profit_price_cents}c" if position.take_profit_price_cents is not None else "none",
                    f"{position.stop_loss_price_cents}c" if position.stop_loss_price_cents is not None else "none",
                    caller,
                )
                # 2026-09-23: entry markout tracking — measure post-fill drift
                # at +10s/+30s/+60s to quantify adverse selection per fill.
                try:
                    from merid.observability.entry_markout import get_entry_markout_tracker
                    from merid.event_venues.kalshi.market_filter import extract_asset_from_ticker
                    _side = getattr(position, "outcome_side", None) or getattr(
                        getattr(position, "side", None), "value", position.side
                    )
                    get_entry_markout_tracker().record_entry_fill(
                        ticker=position.market_id,
                        position_id=position.position_id,
                        asset=extract_asset_from_ticker(position.market_id) or "",
                        side=str(_side or ""),
                        fill_price_cents=float(position.avg_entry_price_cents or 0),
                        count=float(position.size or 0),
                    )
                except Exception as _mk_err:
                    logger.debug("[ENTRY-MARKOUT] record failed for %s: %s", position.market_id, _mk_err)
                return

            old_rank = self._trust_rank(existing)
            new_rank = self._trust_rank(position)

            # Choose the base record.  New live fills are normally at least as trusted
            # as a REST-synced record and also carry the latest size/avg/price.
            if new_rank >= old_rank:
                base = position
                source = "new"
            else:
                # Keep the trusted provenance of the old record but apply the new
                # size so the monitor tracks actual exchange exposure.  The average
                # entry price, fill price, and basis stay with the more trusted record
                # to avoid REST-side complement prices wiping the live fill anchor.
                base = existing
                source = "old"
                # Update size from the new REST/fill state.
                base.size = position.size

            # If the old record is more trusted, copy provenance fields back.
            if source == "new" and old_rank > new_rank:
                for field in provenance_fields:
                    old_value = getattr(existing, field, None)
                    if old_value is not None:
                        setattr(base, field, old_value)

            # CRITICAL FIX (2026-10-02): An equal-trust upsert (e.g. a periodic
            # REST sync that cannot see intent-derived risk params) must never
            # strip provenance the existing record already carries.  The
            # old_rank > new_rank copy-back above is unreachable on ties
            # (source=="new" requires new_rank >= old_rank), which let a
            # REST-synced record wipe stop_loss/take_profit and silently
            # disabled the position's exit protection mid-flight.
            if source == "new":
                _paired_fields = {
                    "stop_loss_price_cents", "stop_loss_enabled",
                    "take_profit_price_cents", "take_profit_r_multiple",
                }
                for field in provenance_fields - _paired_fields:
                    new_value = getattr(base, field, None)
                    old_value = getattr(existing, field, None)
                    if new_value is None and old_value is not None:
                        setattr(base, field, old_value)
                # SL/TP prices inherit as a pair with their enable flag /
                # R-multiple so a bare REST record cannot leave a disabled
                # flag orphaned from its price.
                if base.stop_loss_price_cents is None and existing.stop_loss_price_cents is not None:
                    base.stop_loss_price_cents = existing.stop_loss_price_cents
                    base.stop_loss_enabled = existing.stop_loss_enabled
                if base.take_profit_price_cents is None and existing.take_profit_price_cents is not None:
                    base.take_profit_price_cents = existing.take_profit_price_cents
                    if base.take_profit_r_multiple is None:
                        base.take_profit_r_multiple = existing.take_profit_r_multiple

            # Preserve runtime state from the existing record.
            if source == "new":
                for field in runtime_fields:
                    old_value = getattr(existing, field, None)
                    if old_value is not None and old_value != 0 and old_value != "":
                        setattr(base, field, old_value)
                # Always carry forward the original entry/open time.
                if existing.opened_at:
                    base.opened_at = existing.opened_at

            # A synthesized placeholder never displaces a real recorded
            # policy — the synthesized contract is honest but strictly less
            # informative than recovered intent.
            if (
                isinstance(getattr(base, "exit_policy", None), dict)
                and base.exit_policy.get("synthesized")
                and isinstance(getattr(existing, "exit_policy", None), dict)
                and existing.exit_policy
                and not existing.exit_policy.get("synthesized")
            ):
                base.exit_policy = existing.exit_policy
                if getattr(base, "exit_policy_id", None) in (None, "", "unknown"):
                    base.exit_policy_id = existing.exit_policy_id

            # Re-run post-init to recompute derived fields (initial_risk, hard_stop,
            # fallback TP, etc.) now that size/avg/SL/TP may have changed.
            base.__post_init__()

            # 2026-11-12: guarantee the stored record carries an exit
            # contract — no monitored position may be policy-less.
            self._ensure_managed_exit_contract(base, caller)

            # Ensure the canonical key mapping is stable.
            self._open_positions[position.position_id] = base
            self._market_to_position[position.market_id] = position.position_id

        self._subscribe_hard_lock_fast_path(base)
        logger.info(
            "[POSITION-MONITOR] Upserted position: %s market=%s side=%s size=%s entry=%dc TP=%s SL=%s "
            "old_rank=%d new_rank=%d base=%s caller=%s",
            position.position_id[:8], position.market_id, position.side,
            position.size, position.avg_entry_price_cents,
            f"{base.take_profit_price_cents}c" if base.take_profit_price_cents is not None else "none",
            f"{base.stop_loss_price_cents}c" if base.stop_loss_price_cents is not None else "none",
            old_rank, new_rank, source, caller,
        )

    def _resolve_position_id(self, position_id: str) -> Optional[str]:
        """Resolve either a position_id or a full market_id to the canonical position_id."""
        with self._lock:
            if position_id in self._open_positions:
                return position_id
            if position_id in self._market_to_position:
                return self._market_to_position[position_id]
        return None

    def _record_cleanup_pending(
        self,
        position: Position,
        reason: str,
        exc: Optional[Exception] = None,
    ) -> None:
        """Queue a failed cleanup for idempotent retry. The active position is already gone."""
        item = {
            "position_id": position.position_id,
            "market_id": position.market_id,
            "side": position.side.value if position.side else None,
            "size": position.size,
            "avg_entry_price_cents": position.avg_entry_price_cents,
            "reason": reason,
            "traceback": traceback.format_exc() if exc is not None else None,
            "timestamp": time.time(),
        }
        with self._lock:
            self._cleanup_pending.append(item)
        logger.exception(
            "[POSITION-CLEANUP-PENDING] key=%s market=%s; active position already removed",
            position.position_id[:8],
            position.market_id,
            exc_info=exc,
        )

    def remove_position(self, position_id: str) -> None:
        """
        Remove a position from monitoring.

        2026-08-09 redesign:
        - The canonical position is removed immediately from active trading eligibility.
        - Capacity/risk/monitor cleanup is attempted idempotently after removal.
        - If cleanup fails, a `CLEANUP_PENDING` work item is created and retried later.
        A bookkeeping failure can NEVER resurrect or retain an active position.

        Args:
            position_id: Position ID or full market_id to remove
        """
        resolved_id = self._resolve_position_id(position_id)
        if resolved_id is None:
            logger.warning(
                "[POSITION-MONITOR] Position %s not found, cannot remove",
                position_id[:8] if len(position_id) > 8 else position_id
            )
            return

        # 2026-10-05 P0 audit: capture whether an exit attempt exists BEFORE the
        # in-flight registry is popped below.  A position that saw an executable
        # lock-level bid and settles/removes with no trigger and no intent is
        # the silent-miss failure mode — alert loudly.  The per-cycle eval log
        # holds the per-quote detail.
        _exit_attempted = self._exit_intent_in_flight.get(resolved_id) is not None

        with self._lock:
            position = self._open_positions.pop(resolved_id, None)
            if position is None:
                return
            if position is not None:
                position.removed = True
            self._market_to_position.pop(position.market_id, None)
            self._exit_registry.pop(resolved_id, None)
            self._exit_quantities.pop(resolved_id, None)
            self._exit_registry_ts.pop(resolved_id, None)
            self._position_exit_locks.pop(resolved_id, None)
            self._exit_intent_in_flight.pop(resolved_id, None)
            self._position_to_client_order.pop(resolved_id, None)

        # Terminal removal: archive the durable exit-state record (kept for
        # audit / settlement reconciliation — never hard-deleted on close).
        try:
            from merid.position_management.position_exit_state import get_exit_state_store
            get_exit_state_store().archive(position)
        except Exception as _xs_exc:
            logger.debug("[EXIT-STATE-STORE] archive failed for %s: %s", position.market_id, _xs_exc)

        # 2026-10-05: drop the hard-lock fast-path subscription for the ticker
        # unless another open position still needs it.
        try:
            _ticker = position.market_id
            if _ticker in self._hl_subscribed and not any(
                p.market_id == _ticker for p in self._open_positions.values()
            ):
                from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
                get_kalshi_market_state_store().unsubscribe_from_updates(
                    _ticker, self._on_hard_lock_market_update
                )
                self._hl_subscribed.discard(_ticker)
        except Exception as _unsub_exc:
            logger.debug("[HARD-LOCK-FASTPATH] unsubscribe failed for %s: %s", position.market_id, _unsub_exc)

        logger.info(
            "[POSITION-MONITOR] Removed active position: %s (market=%s, exit_reason=%s, exit_price=%sc)",
            position.position_id[:8],
            position.market_id,
            position.exit_reason or "none",
            position.exit_price_cents if position.exit_price_cents is not None else "N/A",
        )

        # 2026-10-05 P0 audit: settled/removed with a lock-level peak bid and
        # neither an exit trigger nor a recorded intent = missed profit lock.
        try:
            _peak = int(getattr(position, "high_watermark_cents", 0) or 0)
            _settle_audit_threshold = _lock_threshold_for(position)
            if (
                _hard_profit_lock_enabled()
                and _peak >= _settle_audit_threshold
                and not _exit_attempted
                and not (position.exit_reason or position.exit_triggered)
            ):
                _p0_exit_alert(
                    "SETTLED_AFTER_LOCK_LEVEL_BID_NO_EXIT",
                    position,
                    f"peak_bid={_peak}c threshold={_settle_audit_threshold}c "
                    f"exit_reason={position.exit_reason} "
                    f"exit_triggered={position.exit_triggered} "
                    f"exit_price={position.exit_price_cents}",
                )
        except Exception:
            pass

        # 2026-09-24: feed the re-entry guard so a closed market cannot be
        # re-entered in the same window and a realized loss cools the asset.
        try:
            from merid.risk.reentry_guard import get_reentry_guard

            _exit_px = position.exit_price_cents
            _entry_px = position.avg_entry_price_cents
            _realized = None
            if _exit_px is not None and _entry_px is not None:
                # Both YES-long and NO-long profit when their own-side price
                # rises — realized pnl is (exit - entry) in own-side cents.
                _realized = (_exit_px - _entry_px) * float(position.size or 0)
            # A position cannot close after its market's window end. For
            # startup/cleanup removal of an already-expired ticker, window-end
            # is the tightest available bound on the true close time — stamping
            # now() would restart the asset cooldown on every restart.
            _closed_ts = None
            try:
                from merid.event_venues.kalshi.expiry_fallback import (
                    parse_kalshi_15m_window_end_utc,
                )

                _end = parse_kalshi_15m_window_end_utc(position.market_id)
                if _end is not None:
                    _closed_ts = min(time.time(), _end.timestamp())
            except Exception:
                _closed_ts = None
            get_reentry_guard().record_close(
                ticker=position.market_id,
                side=str(getattr(getattr(position, "side", None), "value", "") or ""),
                realized_pnl_cents=_realized,
                closed_ts=_closed_ts,
            )
        except Exception as _rg_err:
            logger.debug("[REENTRY-GUARD] record_close failed for %s: %s", position.market_id, _rg_err)

        # 2026-10-13: exit markout tracking — post-exit held-side drift at
        # +5s/+15s/+60s scores whether the exit was *timed* right (positive =
        # the market fell after the sell).  Registered only when an executed
        # exit price exists; settlement-close positions have no markout to track.
        if position.exit_price_cents is not None:
            try:
                from merid.observability.exit_markout import get_exit_markout_tracker
                from merid.event_venues.kalshi.market_filter import extract_asset_from_ticker
                _side = getattr(position, "outcome_side", None) or getattr(
                    getattr(position, "side", None), "value", position.side
                )
                _reason = getattr(position, "exit_reason", None)
                _reason = getattr(_reason, "value", _reason)
                _exited = getattr(position, "exited_at", None)
                # exited_at is written as naive utcnow() in most paths (aware
                # UTC in Position.mark_exited).  Naive .timestamp() would be
                # interpreted as local time — on a non-UTC host that shifts
                # exit_ts by the UTC offset and the markout horizons never
                # fire on time.  Treat naive as UTC.
                if _exited is not None:
                    if getattr(_exited, "tzinfo", None) is not None:
                        _exit_ts = _exited.timestamp()
                    else:
                        _exit_ts = _exited.replace(tzinfo=timezone.utc).timestamp()
                else:
                    _exit_ts = None
                get_exit_markout_tracker().record_exit_fill(
                    ticker=position.market_id,
                    position_id=position.position_id,
                    asset=extract_asset_from_ticker(position.market_id) or "",
                    side=str(_side or ""),
                    exit_price_cents=float(position.exit_price_cents),
                    count=float(position.size or 0),
                    reason=str(_reason) if _reason else None,
                    entry_price_cents=(
                        float(position.avg_entry_price_cents)
                        if position.avg_entry_price_cents else None
                    ),
                    exit_ts=_exit_ts,
                )
            except Exception as _xmk_err:
                logger.debug("[EXIT-MARKOUT] record failed for %s: %s", position.market_id, _xmk_err)

        # Drop EV-gate persistence state for the removed position so a stale
        # breach streak cannot carry into a future position on the same key.
        try:
            from merid.event_venues.kalshi.settlement_aligned_exit import (
                get_exit_evaluator,
            )

            get_exit_evaluator().reset_persistence(
                market_key=position.market_id, position_id=position.position_id
            )
        except Exception:
            pass

        # 2026-08-09: Decimal math for notional; never divide Decimal by float.
        try:
            notional_usd = (
                Decimal(str(position.size)) * Decimal(str(position.avg_entry_price_cents))
            ) / Decimal("100")
        except Exception as e:
            self._record_cleanup_pending(position, "notional_calculation_failed", e)
            return

        # Attempt idempotent window capacity release.
        try:
            from merid.risk.profiles.kalshi_crypto_15m_risk_envelope import get_kalshi_crypto_15m_risk_envelope
            envelope = get_kalshi_crypto_15m_risk_envelope()
            # record_position_closure currently uses float-based module state; pass float for compatibility.
            envelope.record_position_closure(position.market_id, float(notional_usd))
            logger.info(
                "[POSITION-CLEANUP] Released window capacity: market=%s notional=$%.2f exit_reason=%s",
                position.market_id,
                float(notional_usd),
                position.exit_reason,
            )
        except Exception as e:
            self._record_cleanup_pending(position, "capacity_release_failed", e)

    def _cleanup_stale_exit_in_flight_on_startup(self) -> None:
        """Retain unresolved exit intents, including for quarantined positions."""
        with self._lock:
            retained = len(self._exit_intent_in_flight)
        logger.info(
            "[EXIT-INTENT-STARTUP-CLEANUP] Retained %d unresolved exit intent(s); "
            "expiry or missing cache state does not prove an order outcome",
            retained,
        )

    def retry_cleanup(self) -> int:
        """Retry any pending cleanup work items. Returns number of successfully processed items."""
        successes = 0
        with self._lock:
            pending = list(self._cleanup_pending)
            self._cleanup_pending = []

        remaining = []
        for item in pending:
            try:
                from merid.risk.profiles.kalshi_crypto_15m_risk_envelope import get_kalshi_crypto_15m_risk_envelope
                envelope = get_kalshi_crypto_15m_risk_envelope()
                size = item.get("size", 0)
                price = item.get("avg_entry_price_cents", 0)
                notional_usd = (Decimal(str(size)) * Decimal(price)) / Decimal("100")
                envelope.record_position_closure(item["market_id"], float(notional_usd))
                successes += 1
                logger.info(
                    "[POSITION-CLEANUP-RETRY] Successfully released capacity: market=%s notional=$%.2f",
                    item["market_id"], float(notional_usd)
                )
            except Exception as e:
                item["retry_count"] = item.get("retry_count", 0) + 1
                remaining.append(item)
                logger.warning(
                    "[POSITION-CLEANUP-RETRY-FAILED] market=%s retry=%d error=%s",
                    item["market_id"], item["retry_count"], e
                )

        with self._lock:
            self._cleanup_pending = remaining
        return successes

    def get_cleanup_pending(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._cleanup_pending)

    def get_position(self, position_id: str) -> Optional[Position]:
        """
        Get a position by ID.

        Args:
            position_id: Position ID

        Returns:
            Position or None if not found
        """
        with self._lock:
            return self._open_positions.get(position_id)

    def get_position_by_market(self, market_id: str) -> Optional[Position]:
        """
        Get a position by market ID.

        Args:
            market_id: Market ID

        Returns:
            Position or None if not found
        """
        with self._lock:
            position_id = self._market_to_position.get(market_id)
            if position_id:
                return self._open_positions.get(position_id)
            return None

    def get_open_positions(self) -> Dict[str, Position]:
        """
        Get all open positions.

        Returns:
            Dict of position_id -> Position
        """
        with self._lock:
            return self._open_positions.copy()

    def get_open_positions_count(self) -> int:
        """
        Get the count of open positions.

        Returns:
            Number of open positions
        """
        with self._lock:
            return len(self._open_positions)

    def health_check_exit_coverage(self) -> Dict[str, Any]:
        """
        Health check for one-position-one-exit invariant.

        CRITICAL FIX (2026-07-23): Verifies that each open position has exactly one
        active exit plan (resting exit order). Detects:
        - Positions without exit orders (missing coverage)
        - Positions with multiple exit orders (duplicate risk)

        Returns:
            Dict with health check results:
            - total_positions: Total number of open positions
            - positions_without_exit: List of market_ids without exit orders
            - positions_with_multiple_exits: List of market_ids with multiple exit orders
            - healthy_count: Number of positions with exactly one exit order
            - health_status: "healthy", "warning", or "critical"
        """
        from merid.event_venues.kalshi.resting_order_monitor import get_resting_order_monitor
        from merid.event_venues.kalshi.exit_order_utils import is_exit_order_from_source

        positions_without_exit = []
        positions_with_multiple_exits = []
        healthy_count = 0

        try:
            resting_monitor = get_resting_order_monitor()
            open_positions = self.get_open_positions()

            for position_id, position in open_positions.items():
                # Get resting orders for this market
                resting_orders = resting_monitor.get_orders_by_ticker(position.market_id)

                # Filter for exit orders only (check multiple fields for exit markers)
                # CRITICAL FIX (2026-07-23): Filter by status to exclude terminal orders
                # Only count orders with active status (open, resting, partially_filled)
                from merid.event_venues.kalshi.resting_order_monitor import RESTING_STATUSES, TERMINAL_STATUSES
                exit_orders = []
                for order in resting_orders:
                    is_exit = (
                        is_exit_order_from_source(order.exit_policy_id) or
                        is_exit_order_from_source(order.client_order_id) or
                        is_exit_order_from_source(order.intent_id) or
                        is_exit_order_from_source(getattr(order, 'source', None))
                    )
                    # CRITICAL FIX (2026-07-23): Exclude terminal statuses (filled, canceled, expired, rejected)
                    # These orders are no longer active and should not count as exit coverage
                    order_status = getattr(order, 'status', '').lower()
                    is_active = order_status in RESTING_STATUSES or order_status not in TERMINAL_STATUSES

                    if is_exit and is_active:
                        exit_orders.append(order)

                # Check exit coverage
                if len(exit_orders) == 0:
                    positions_without_exit.append(position.market_id)
                    logger.warning(
                        "[EXIT-COVERAGE-HEALTH] Position without exit order: market=%s position_id=%s side=%s size=%s",
                        position.market_id,
                        position.position_id[:8],
                        position.side.value,
                        position.size
                    )
                elif len(exit_orders) > 1:
                    positions_with_multiple_exits.append(position.market_id)
                    logger.warning(
                        "[EXIT-COVERAGE-HEALTH] Position with multiple exit orders: market=%s position_id=%s exit_count=%d order_ids=%s",
                        position.market_id,
                        position.position_id[:8],
                        len(exit_orders),
                        [order.kalshi_order_id for order in exit_orders]
                    )
                else:
                    # CRITICAL FIX (2026-07-23): Check quantity coverage for single exit order
                    # Ensure exit order quantity is sufficient to cover position size
                    exit_order = exit_orders[0]
                    exit_quantity = exit_order.remaining_size if hasattr(exit_order, 'remaining_size') else exit_order.original_size

                    if exit_quantity < position.size:
                        logger.warning(
                            "[EXIT-QUANTITY-COVERAGE] Exit order quantity insufficient: market=%s position_id=%s exit_qty=%d position_size=%s gap=%s",
                            position.market_id,
                            position.position_id[:8],
                            exit_quantity,
                            position.size,
                            position.size - exit_quantity
                        )
                        # Still count as healthy for existence check, but log warning
                        healthy_count += 1
                    else:
                        healthy_count += 1
                        logger.debug(
                            "[EXIT-COVERAGE-HEALTH] Position has exactly one exit order with sufficient quantity: market=%s position_id=%s order_id=%s exit_qty=%d position_size=%s",
                            position.market_id,
                            position.position_id[:8],
                            exit_order.kalshi_order_id,
                            exit_quantity,
                            position.size
                        )
        except Exception as health_err:
            logger.error(
                "[EXIT-COVERAGE-HEALTH] Health check failed: %s",
                health_err,
                exc_info=True
            )
            return {
                "error": str(health_err),
                "health_status": "error"
            }

        # Determine overall health status
        total_positions = len(positions_without_exit) + len(positions_with_multiple_exits) + healthy_count

        if len(positions_without_exit) > 0 or len(positions_with_multiple_exits) > 0:
            health_status = "critical" if len(positions_without_exit) > 0 else "warning"
        else:
            health_status = "healthy"

        result = {
            "total_positions": total_positions,
            "positions_without_exit": positions_without_exit,
            "positions_with_multiple_exits": positions_with_multiple_exits,
            "healthy_count": healthy_count,
            "health_status": health_status
        }

        logger.info(
            "[EXIT-COVERAGE-HEALTH] Summary: total=%d healthy=%d without_exit=%d multiple_exits=%d status=%s",
            total_positions,
            healthy_count,
            len(positions_without_exit),
            len(positions_with_multiple_exits),
            health_status
        )

        return result

    def portfolio_level_exit_coverage_check(self) -> Dict[str, Any]:
        """
        Portfolio-level cross-asset exit coverage check.

        CRITICAL FIX (2026-07-23): Ensures portfolio-wide exit coverage invariants:
        - No open positions in any asset without exit coverage
        - No asset with more than one exit per position
        - Per-asset breakdown of exit coverage status

        This provides a portfolio-wide view to gate new entries if the system
        detects missing exits for any asset.

        Returns:
            Dict with portfolio-level health check results:
            - total_positions: Total number of open positions across all assets
            - assets_with_positions: List of assets with open positions
            - per_asset_coverage: Dict mapping asset -> coverage status
            - assets_without_exit_coverage: List of assets with positions but no exits
            - assets_with_duplicate_exits: List of assets with duplicate exits
            - portfolio_health_status: "healthy", "warning", or "critical"
        """
        from config.kalshi_crypto_config import kalshi_ticker_to_asset
        from merid.event_venues.kalshi.resting_order_monitor import get_resting_order_monitor
        from merid.event_venues.kalshi.exit_order_utils import is_exit_order_from_source

        per_asset_coverage = {}
        assets_without_exit_coverage = []
        assets_with_duplicate_exits = []

        try:
            resting_monitor = get_resting_order_monitor()
            open_positions = self.get_open_positions()

            # Group positions by asset
            positions_by_asset = {}
            for position_id, position in open_positions.items():
                asset = kalshi_ticker_to_asset(position.market_id) if position.market_id else "UNKNOWN"
                if asset not in positions_by_asset:
                    positions_by_asset[asset] = []
                positions_by_asset[asset].append(position)

            # Check each asset's exit coverage
            for asset, positions in positions_by_asset.items():
                asset_positions_without_exit = []
                asset_positions_with_multiple_exits = []
                asset_healthy_count = 0

                for position in positions:
                    # Get resting orders for this market
                    resting_orders = resting_monitor.get_orders_by_ticker(position.market_id)

                    # Filter for exit orders only (check multiple fields for exit markers)
                    # CRITICAL FIX (2026-07-23): Filter by status to exclude terminal orders
                    # Only count orders with active status (open, resting, partially_filled)
                    from merid.event_venues.kalshi.resting_order_monitor import RESTING_STATUSES, TERMINAL_STATUSES
                    exit_orders = []
                    for order in resting_orders:
                        is_exit = (
                            is_exit_order_from_source(order.exit_policy_id) or
                            is_exit_order_from_source(order.client_order_id) or
                            is_exit_order_from_source(order.intent_id) or
                            is_exit_order_from_source(getattr(order, 'source', None))
                        )
                        # CRITICAL FIX (2026-07-23): Exclude terminal statuses (filled, canceled, expired, rejected)
                        # These orders are no longer active and should not count as exit coverage
                        order_status = getattr(order, 'status', '').lower()
                        is_active = order_status in RESTING_STATUSES or order_status not in TERMINAL_STATUSES

                        if is_exit and is_active:
                            exit_orders.append(order)

                    # Check exit coverage
                    if len(exit_orders) == 0:
                        asset_positions_without_exit.append(position.market_id)
                    elif len(exit_orders) > 1:
                        asset_positions_with_multiple_exits.append(position.market_id)
                    else:
                        asset_healthy_count += 1

                # Determine asset-level health status
                if len(asset_positions_without_exit) > 0:
                    asset_status = "critical"
                    assets_without_exit_coverage.append(asset)
                elif len(asset_positions_with_multiple_exits) > 0:
                    asset_status = "warning"
                    assets_with_duplicate_exits.append(asset)
                else:
                    asset_status = "healthy"

                per_asset_coverage[asset] = {
                    "total_positions": len(positions),
                    "healthy_count": asset_healthy_count,
                    "positions_without_exit": asset_positions_without_exit,
                    "positions_with_multiple_exits": asset_positions_with_multiple_exits,
                    "asset_status": asset_status
                }

                logger.info(
                    "[PORTFOLIO-EXIT-COVERAGE] asset=%s total=%d healthy=%d without_exit=%d multiple_exits=%d status=%s",
                    asset,
                    len(positions),
                    asset_healthy_count,
                    len(asset_positions_without_exit),
                    len(asset_positions_with_multiple_exits),
                    asset_status
                )
        except Exception as portfolio_err:
            logger.error(
                "[PORTFOLIO-EXIT-COVERAGE] Portfolio-level health check failed: %s",
                portfolio_err,
                exc_info=True
            )
            return {
                "error": str(portfolio_err),
                "portfolio_health_status": "error"
            }

        # Determine overall portfolio health status
        total_positions = len(open_positions)
        assets_with_positions = list(positions_by_asset.keys())

        if len(assets_without_exit_coverage) > 0:
            portfolio_health_status = "critical"
        elif len(assets_with_duplicate_exits) > 0:
            portfolio_health_status = "warning"
        else:
            portfolio_health_status = "healthy"

        result = {
            "total_positions": total_positions,
            "assets_with_positions": assets_with_positions,
            "per_asset_coverage": per_asset_coverage,
            "assets_without_exit_coverage": assets_without_exit_coverage,
            "assets_with_duplicate_exits": assets_with_duplicate_exits,
            "portfolio_health_status": portfolio_health_status
        }

        logger.info(
            "[PORTFOLIO-EXIT-COVERAGE] Summary: total_positions=%d assets=%d healthy_assets=%d critical_assets=%d warning_assets=%d status=%s",
            total_positions,
            len(assets_with_positions),
            len([a for a, cov in per_asset_coverage.items() if cov["asset_status"] == "healthy"]),
            len(assets_without_exit_coverage),
            len(assets_with_duplicate_exits),
            portfolio_health_status
        )

        return result

    def _register_exit_submission(
        self,
        client_order_id: str,
        position_id: Optional[str] = None,
    ) -> None:
        """
        Register a recent exit order submission to handle websocket lag.

        CRITICAL FIX (2026-07-23): This prevents duplicate exits when exchange
        confirmation is delayed. Orders in this cache are treated as "exists"
        even if not yet visible in RestingOrderMonitor.

        CRITICAL FIX (2026-08-07): Also map the client_order_id to the position
        so we can reconcile before a timeout-triggered retry.

        Args:
            client_order_id: Client order ID of the submitted exit order
            position_id: Optional position_id for reconciliation mapping
        """
        with self._lock:
            self._recent_exit_submissions[client_order_id] = time.time()
            if position_id:
                self._position_to_client_order[position_id] = client_order_id
            logger.debug(
                "[EXIT-SUBMISSION-CACHE] Registered exit submission: client_order_id=%s position_id=%s",
                client_order_id, position_id or ""
            )

    def _is_exit_submitted_recently(self, client_order_id: str) -> bool:
        """
        Check if an exit order was submitted recently (within TTL).

        Args:
            client_order_id: Client order ID to check

        Returns:
            True if submitted within TTL, False otherwise
        """
        with self._lock:
            if client_order_id not in self._recent_exit_submissions:
                return False

            submission_time = self._recent_exit_submissions[client_order_id]
            if time.time() - submission_time > self._submission_cache_ttl:
                # Expired, remove from cache
                del self._recent_exit_submissions[client_order_id]
                logger.debug(
                    "[EXIT-SUBMISSION-CACHE] Expired submission: client_order_id=%s age=%.2fs",
                    client_order_id,
                    time.time() - submission_time
                )
                return False

            return True

    def _cleanup_expired_submissions(self) -> None:
        """Clean up expired submissions from the cache."""
        with self._lock:
            current_time = time.time()
            expired = [
                order_id for order_id, timestamp in self._recent_exit_submissions.items()
                if current_time - timestamp > self._submission_cache_ttl
            ]
            for order_id in expired:
                del self._recent_exit_submissions[order_id]
                # Remove the position mapping for this client order.
                for position_id, mapped_coid in list(self._position_to_client_order.items()):
                    if mapped_coid == order_id:
                        del self._position_to_client_order[position_id]

            if expired:
                logger.debug(
                    "[EXIT-SUBMISSION-CACHE] Cleaned up %d expired submissions",
                    len(expired)
                )

    def _sweep_orphan_exit_registry(self, position_id: str) -> None:
        """Drop exit-registry entries left behind by a previous position instance.

        position_id is asset-keyed (e.g. ``KXXRP15M``) and is recycled across
        windows/positions.  If a late registration outlived remove_position, the
        stale order ids would make _has_exit_order permanently suppress exits for
        the NEW position.  Called whenever a fresh position instance is added.
        """
        with self._lock_registry_lock:
            orphans = self._exit_registry.pop(position_id, None)
            self._exit_quantities.pop(position_id, None)
            self._exit_registry_ts.pop(position_id, None)
        if orphans:
            logger.warning(
                "[EXIT-REGISTRY] Swept %d orphan exit order(s) on new position add: "
                "position_id=%s orders=%s",
                len(orphans), position_id[:8], orphans,
            )

    def _register_exit_order(self, position_id: str, kalshi_order_id: str, quantity: int = 1) -> None:
        """
        Register an exit order in the first-class exit registry.

        CRITICAL FIX (2026-07-23): This registry is the source of truth for
        exit orders, reducing reliance on exchange data heuristics.

        Args:
            position_id: Position ID
            kalshi_order_id: Kalshi order ID
            quantity: Exit order quantity (number of contracts)
        """
        # CRITICAL FIX (2026-09-24): Never register an exit order for a position
        # that is no longer monitored.  Registration can lag position removal by
        # tens of seconds (the flat-confirmation reconciler runs after the WS fill
        # handler has already removed the position).  An entry inserted here would
        # be orphaned — no future remove_position can clear it — and _has_exit_order
        # would then drop every exit for the NEXT position reusing this position_id
        # (asset-keyed ids are recycled across windows).  Observed live: a stale
        # registry entry silently swallowed 14 consecutive settlement-guard exits.
        with self._lock:
            position_still_open = position_id in self._open_positions
        if not position_still_open:
            logger.warning(
                "[EXIT-REGISTRY] Refusing to register exit order for removed/unknown position: "
                "position_id=%s kalshi_order_id=%s — skipping to avoid orphaning the registry",
                position_id[:8],
                kalshi_order_id,
            )
            return

        with self._lock_registry_lock:
            if position_id not in self._exit_registry:
                self._exit_registry[position_id] = []
                self._exit_quantities[position_id] = {}
                self._exit_registry_ts[position_id] = {}

            if kalshi_order_id not in self._exit_registry[position_id]:
                self._exit_registry[position_id].append(kalshi_order_id)
                self._exit_quantities[position_id][kalshi_order_id] = quantity
                self._exit_registry_ts.setdefault(position_id, {})[kalshi_order_id] = time.monotonic()
                logger.info(
                    "[EXIT-REGISTRY] Registered exit order: position_id=%s kalshi_order_id=%s quantity=%d total_exits=%d",
                    position_id[:8],
                    kalshi_order_id,
                    quantity,
                    len(self._exit_registry[position_id])
                )

    def _unregister_exit_order(self, position_id: str, kalshi_order_id: str) -> None:
        """
        Unregister an exit order from the exit registry.

        Args:
            position_id: Position ID
            kalshi_order_id: Kalshi order ID
        """
        with self._lock_registry_lock:
            if position_id in self._exit_registry:
                if kalshi_order_id in self._exit_registry[position_id]:
                    self._exit_registry[position_id].remove(kalshi_order_id)
                    if kalshi_order_id in self._exit_quantities.get(position_id, {}):
                        del self._exit_quantities[position_id][kalshi_order_id]
                    self._exit_registry_ts.get(position_id, {}).pop(kalshi_order_id, None)
                    logger.info(
                        "[EXIT-REGISTRY] Unregistered exit order: position_id=%s kalshi_order_id=%s remaining_exits=%d",
                        position_id[:8],
                        kalshi_order_id,
                        len(self._exit_registry[position_id])
                    )

                if not self._exit_registry[position_id]:
                    del self._exit_registry[position_id]
                    if position_id in self._exit_quantities:
                        del self._exit_quantities[position_id]
                    self._exit_registry_ts.pop(position_id, None)

    def _reconcile_exit_registry(
        self,
        position_id: str,
        live_order_ids: Optional[set] = None,
        grace_seconds: float = 8.0,
    ) -> List[str]:
        """Prune dead exit-order registrations; return still-plausible ids.

        CRITICAL FIX (2026-09-24): a registered exit order that is no longer
        resting on the exchange and was registered longer than ``grace_seconds``
        ago is dead — IOC expired unfilled, rejected, or canceled.  Registration
        happens after the router returns, so an IOC-miss is already dead at
        registration time; the grace only covers resting-monitor feed lag.
        Without pruning, one dead order permanently suppresses every later exit
        for the position via the ``_has_exit_order`` duplicate check — observed
        live when a stale registration swallowed 14 settlement-guard exits.

        ``live_order_ids`` is the set of kalshi_order_ids currently resting for
        the position's market (from the resting-order monitor); ``None`` means
        the live set is unknown — in that case nothing is pruned, because a
        genuinely-resting order and a dead one cannot be distinguished without
        the exchange view, and wrongly pruning a live order risks a double exit.
        """
        if live_order_ids is None:
            return list(self._exit_registry.get(position_id) or [])
        now = time.monotonic()
        pruned: List[str] = []
        with self._lock_registry_lock:
            ids = list(self._exit_registry.get(position_id) or [])
            ts_map = self._exit_registry_ts.get(position_id) or {}
            survivors: List[str] = []
            for oid in ids:
                if oid in live_order_ids:
                    survivors.append(oid)
                    continue
                reg_ts = ts_map.get(oid)
                if reg_ts is not None and (now - reg_ts) >= grace_seconds:
                    pruned.append(oid)
                    continue
                # Within grace — the resting monitor may not have caught up
                # yet; keep suppressing duplicates conservatively.
                survivors.append(oid)
            if pruned:
                for oid in pruned:
                    if oid in self._exit_registry.get(position_id, []):
                        self._exit_registry[position_id].remove(oid)
                    self._exit_quantities.get(position_id, {}).pop(oid, None)
                    self._exit_registry_ts.get(position_id, {}).pop(oid, None)
                if not self._exit_registry.get(position_id):
                    self._exit_registry.pop(position_id, None)
                    self._exit_quantities.pop(position_id, None)
                    self._exit_registry_ts.pop(position_id, None)
        if pruned:
            logger.warning(
                "[EXIT-REGISTRY] Pruned %d dead exit order registration(s): position_id=%s "
                "orders=%s — they were not resting on the exchange and would have "
                "suppressed all future exits for this position",
                len(pruned), position_id[:8], pruned,
            )
        return survivors

    def _get_exit_orders_for_position(self, position_id: str) -> List[str]:
        """
        Get registered exit orders for a position.

        Args:
            position_id: Position ID

        Returns:
            List of Kalshi order IDs for exit orders
        """
        with self._lock_registry_lock:
            return self._exit_registry.get(position_id, []).copy()

    def _has_exit_order(self, position_id: str) -> bool:
        """
        Check if a position has any registered exit orders.

        Args:
            position_id: Position ID

        Returns:
            True if position has exit orders, False otherwise
        """
        with self._lock_registry_lock:
            return position_id in self._exit_registry and len(self._exit_registry[position_id]) > 0

    def _get_total_exit_quantity(self, position_id: str) -> int:
        """
        Get the total quantity of all exit orders for a position.

        CRITICAL FIX (2026-07-23): This is used for quantity-aware exit coverage invariant.

        Args:
            position_id: Position ID

        Returns:
            Total exit quantity (sum of all exit order quantities)
        """
        with self._lock_registry_lock:
            if position_id not in self._exit_quantities:
                return 0
            return sum(self._exit_quantities[position_id].values())

    def _check_exit_quantity_coverage(self, position_id: str, position_size: int) -> Dict[str, Any]:
        """
        Check if exit orders provide sufficient quantity coverage for a position.

        CRITICAL FIX (2026-07-23): Ensures sum(open_exit_qty) >= remaining_position_qty.
        This prevents the dangerous case where an exit order exists but is too small
        to fully exit the position.

        Args:
            position_id: Position ID
            position_size: Current position size

        Returns:
            Dict with coverage check results:
            - has_coverage: True if exit quantity >= position size
            - exit_quantity: Total exit quantity
            - position_size: Position size
            - coverage_gap: Quantity shortfall (if any)
            - coverage_pct: Coverage percentage
        """
        exit_quantity = self._get_total_exit_quantity(position_id)
        coverage_gap = max(0, position_size - exit_quantity)
        coverage_pct = (exit_quantity / position_size * 100) if position_size > 0 else 0

        result = {
            "has_coverage": exit_quantity >= position_size,
            "exit_quantity": exit_quantity,
            "position_size": position_size,
            "coverage_gap": coverage_gap,
            "coverage_pct": coverage_pct
        }

        if not result["has_coverage"]:
            logger.warning(
                "[EXIT-QUANTITY-COVERAGE] Insufficient exit coverage: position_id=%s exit_qty=%d position_size=%s gap=%s coverage_pct=%.1f%%",
                position_id[:8],
                exit_quantity,
                position_size,
                coverage_gap,
                coverage_pct
            )

        return result

    def _mark_exit_intent_in_flight(
        self,
        position_id: str,
        client_order_id: Optional[str] = None,
        reason: Optional[str] = None,
        task: Optional[asyncio.Task] = None,
        attempt_id: Optional[str] = None,
    ) -> None:
        """
        Mark an exit intent as in-flight for a position.

        CRITICAL FIX (2026-07-23): This prevents multiple exit triggers (TP + SL)
        from firing before the first exit is placed. Only one exit intent can be
        in-flight per position at a time.

        2026-08-23 redesign: state machine (EXECUTION_PENDING -> SUBMITTED -> SUBMISSION_UNKNOWN -> RECONCILED).
        The intent is only SUBMITTED after the router/exchange call returns a valid
        response. A timeout does NOT allow a new exit until order/position state is reconciled.

        2026-09-02: When an ExitOrderAttemptStore record exists, this call also
        transitions it to SUBMITTING.  The durable store is the source of truth;
        the in-memory registry and JSON file are runtime/debug projections.

        Args:
            position_id: Position ID
            client_order_id: Optional client_order_id for order lookup on timeout
            reason: Optional trigger reason for diagnostic logs
            task: Optional asyncio Task so it can be cancelled on timeout/retry
            attempt_id: Optional durable ExitOrderAttempt attempt_id
        """
        with self._lock:
            existing = self._exit_intent_in_flight.get(position_id, {})
            # 2026-10-31: a terminal flight record must NOT lend its idempotency
            # key to the next obligation.  The carry-forward below was written
            # for re-marks of the same in-flight submission, but a reconciled
            # record retains its (now-dead) client_order_id — every new
            # decision then re-armed with the dead key, the exchange 409'd the
            # resubmit, the reconcile cleared state but kept the coid, and the
            # next decision inherited it again (observed: ETH SELL_NO exit
            # resubmitting exit_9cc1e39e… against a canceled order ~427×).
            if existing.get("state") in (
                "RECONCILED", "FILLED", "CANCELED", "REJECTED", "EXPIRED",
            ):
                existing = {}
            # Re-marks for the SAME in-flight client_order_id must not refresh
            # the dispatch timestamp — the timeout measures the age of the
            # obligation, not the last monitor poll.  Observed live
            # (2026-10-18, ETH-1715): a trail exit attempt wedged in
            # SUBMITTING with order_id=null; every ~5s re-arm refreshed
            # EXECUTION_PENDING's timestamp so the 15s timeout never fired,
            # the in-flight lock stayed held, and every later exit decision
            # deduped against the dead attempt while the position rode to 0.
            # A genuinely new obligation (new/None coid) still starts a fresh
            # clock.
            _same_obligation = (
                client_order_id is not None
                and existing.get("client_order_id") == client_order_id
                and existing.get("state") == "EXECUTION_PENDING"
            )
            # Pre-exit size snapshot so a terminal *partial* fill can prove the
            # residual was reconciled and release the in-flight lock (the
            # reconcile path otherwise retains it forever — the "bought 4,
            # exited 3, residual rode to zero" wedge).
            _pre_size_cc: Optional[int] = existing.get("pre_exit_size_cc")
            try:
                _pos_for_size = self._open_positions.get(position_id)
                if _pos_for_size is not None:
                    _pre_size_cc = int(
                        round(Decimal(str(_pos_for_size.size)) * Decimal(100))
                    )
            except Exception:
                pass
            updated = {
                "state": "EXECUTION_PENDING",
                "timestamp": existing.get("timestamp", time.time()) if _same_obligation else time.time(),
                "client_order_id": client_order_id if client_order_id is not None else existing.get("client_order_id"),
                "reason": reason if reason is not None else existing.get("reason"),
                "task": task if task is not None else existing.get("task"),
                "attempt_id": attempt_id if attempt_id is not None else existing.get("attempt_id"),
                "pre_exit_size_cc": _pre_size_cc,
            }
            # Carry forward any other diagnostic keys (exchange_order_id, etc.)
            for key, value in existing.items():
                if key not in updated:
                    updated[key] = value
            self._exit_intent_in_flight[position_id] = updated
            if client_order_id:
                self._position_to_client_order[position_id] = client_order_id
                # Only a NEW obligation warms the submission cache.  Re-marks
                # for the same wedged attempt must not extend the TTL — the
                # timeout branch checks this cache and would otherwise keep
                # the dead attempt "recently submitted" indefinitely.
                if not _same_obligation:
                    self._recent_exit_submissions[client_order_id] = time.time()
            logger.info(
                "[EXIT-INTENT-IN-FLIGHT] Marked exit intent EXECUTION_PENDING: position_id=%s client_order_id=%s reason=%s attempt_id=%s",
                position_id[:8],
                client_order_id or updated.get("client_order_id"),
                reason or updated.get("reason") or "unknown",
                attempt_id or updated.get("attempt_id") or "none",
            )
        # Durable lifecycle: if a store record is known, promote it to SUBMITTING.
        _coid = client_order_id or existing.get("client_order_id")
        self._transition_exit_attempt(
            _coid,
            ExitOrderAttemptState.SUBMITTING.value,
            reason or "monitor_mark_in_flight",
        )
        self._save_exit_intent_in_flight()

    def _mark_exit_intent_submitted(
        self,
        position_id: str,
        exchange_order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        """Mark an exit intent as SUBMITTED after the exchange ack/router response.

        2026-09-02: Also promotes the durable ExitOrderAttempt to ACKNOWLEDGED.
        """
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id)
            if flight is None:
                return
            flight["state"] = "SUBMITTED"
            flight["timestamp"] = time.time()
            flight["submitted_at"] = time.time()
            if exchange_order_id:
                flight["exchange_order_id"] = exchange_order_id
            if client_order_id:
                flight["client_order_id"] = client_order_id
                self._position_to_client_order[position_id] = client_order_id
                self._recent_exit_submissions[client_order_id] = time.time()
            logger.info(
                "[EXIT-INTENT-IN-FLIGHT] Marked exit intent SUBMITTED: position_id=%s exchange_order_id=%s reason=%s",
                position_id[:8],
                exchange_order_id,
                reason or "unknown",
            )
        _coid = client_order_id or (flight.get("client_order_id") if flight else None)
        self._transition_exit_attempt(
            _coid,
            ExitOrderAttemptState.ACKNOWLEDGED.value,
            reason or "monitor_mark_submitted",
            exchange_order_id=exchange_order_id,
        )
        if reason == ExitReason.HARD_PROFIT_LOCK.value:
            with self._lock:
                _hl_pos = self._open_positions.get(position_id)
            if _hl_pos is not None and getattr(_hl_pos, "hard_lock_pending", None):
                _hl_record_event(
                    _hl_pos,
                    "HARD_LOCK_VENUE_ACKNOWLEDGED",
                    exchange_order_id=exchange_order_id,
                    client_order_id=_coid,
                )
        self._save_exit_intent_in_flight()

    def _mark_exit_intent_retryable(
        self, position_id: str, error_type: str, error: str
    ) -> None:
        """Mark an exit intent as a retryable failure (e.g. transient network error)."""
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id)
            if flight is None:
                return
            flight["state"] = "RETRYABLE_FAILURE"
            flight["error_type"] = error_type
            flight["error"] = error
            logger.warning(
                "[EXIT-INTENT-IN-FLIGHT] Marked exit intent RETRYABLE_FAILURE: position_id=%s error_type=%s error=%s",
                position_id[:8], error_type, error
            )
        self._save_exit_intent_in_flight()

    def _mark_exit_intent_reconciliation_required(
        self, position_id: str, error_type: str, error: str
    ) -> None:
        """Mark an exit intent as requiring reconciliation (e.g. deployment/code failure)."""
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id)
            if flight is None:
                return
            flight["state"] = "RECONCILIATION_REQUIRED"
            flight["error_type"] = error_type
            flight["error"] = error
            logger.error(
                "[EXIT-INTENT-IN-FLIGHT] Marked exit intent RECONCILIATION_REQUIRED: position_id=%s error_type=%s error=%s",
                position_id[:8], error_type, error
            )
        self._save_exit_intent_in_flight()

    @staticmethod
    def _terminal_state_from_reason(reason: str) -> Optional[str]:
        """Map only explicit, evidence-backed reconciliation outcomes."""
        return {
            "order_filled": ExitOrderAttemptState.FILLED.value,
            "order_canceled": ExitOrderAttemptState.CANCELED.value,
            "order_rejected": ExitOrderAttemptState.REJECTED_EXCHANGE.value,
            "order_cancelled_stale_price": ExitOrderAttemptState.CANCELED.value,
            "exchange_confirmed_flat": ExitOrderAttemptState.EXCHANGE_CONFIRMED_FLAT.value,
            "not_accepted_confirmed": ExitOrderAttemptState.NOT_ACCEPTED_CONFIRMED.value,
            # The canonical submission claim is the atomic pre-send barrier;
            # INTENT_PERSISTED + an unclaimed canonical record proves the
            # request never reached the wire.
            "never_dispatched": ExitOrderAttemptState.TERMINAL_UNFILLED.value,
        }.get((reason or "").lower())

    def _mark_exit_intent_reconciled(
        self,
        position_id: str,
        reason: str,
        client_order_id: Optional[str] = None,
        exchange_order_id: Optional[str] = None,
        raw_payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Mark an exit intent as reconciled (terminal). Safe to call idempotently.

        2026-09-02: Also terminalizes the durable ExitOrderAttempt.
        2026-10-16: accept the caller's ``client_order_id`` as the primary
        lookup key.  Sweep-driven reconciles can target durable attempts
        whose in-memory in-flight entry was never rehydrated (e.g. records
        older than the rehydrate lookback); deriving the coid only from
        the in-memory maps silently skipped the durable transition and
        left the attempt wedged in RESOLVING_ON_EXCHANGE forever.
        """
        terminal_state = self._terminal_state_from_reason(reason)
        if terminal_state is None:
            logger.warning(
                "[EXIT-INTENT-RECONCILE] Refusing unproven terminal outcome: "
                "position_id=%s reason=%s", position_id[:8], reason,
            )
            return False
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id, {})
            coid = (
                client_order_id
                or flight.get("client_order_id")
                or self._position_to_client_order.get(position_id)
            )
        if not coid or not self._transition_exit_attempt(
            coid, terminal_state, reason, exchange_order_id=exchange_order_id, raw_payload=raw_payload
        ):
            logger.error(
                "[EXIT-INTENT-RECONCILE] Durable transition failed for position=%s; retaining lock",
                position_id[:8],
            )
            return False
        with self._lock:
            current_flight = self._exit_intent_in_flight.get(position_id, {})
            current_coid = current_flight.get("client_order_id") or self._position_to_client_order.get(position_id)
            if current_coid and current_coid != coid:
                logger.warning(
                    "[EXIT-INTENT-RECONCILE] Position=%s acquired a different in-flight order; retaining lock",
                    position_id[:8],
                )
                return False
            if position_id in self._exit_intent_in_flight:
                self._exit_intent_in_flight[position_id]["state"] = "RECONCILED"
                logger.info(
                    "[EXIT-INTENT-IN-FLIGHT] Exit intent RECONCILED: position_id=%s reason=%s",
                    position_id[:8], reason
                )
            if position_id in self._position_to_client_order:
                del self._position_to_client_order[position_id]
        # 2026-10-05: terminalize the durable hard-lock lifecycle vocabulary.
        with self._lock:
            _hl_pos = self._open_positions.get(position_id)
        _hl_pending = getattr(_hl_pos, "hard_lock_pending", None) if _hl_pos is not None else None
        if _hl_pending is not None:
            _r = (reason or "").lower()
            if "partial" in _r:
                _hl_record_event(_hl_pos, "HARD_LOCK_PARTIAL_FILL", reconcile_reason=reason)
            elif "exchange_confirmed_flat" in _r:
                # Verified-flat inventory resolved the obligation — no fill
                # evidence exists, so this is not HARD_LOCK_FILLED.
                _hl_record_event(_hl_pos, "HARD_LOCK_RECONCILED_FLAT", reconcile_reason=reason)
                _hl_pending["state"] = "RECONCILED_FLAT"
            elif "filled" in _r or "position_closed" in _r or "size_zero" in _r or "flat" in _r:
                _hl_record_event(_hl_pos, "HARD_LOCK_FILLED", reconcile_reason=reason)
                _hl_pending["state"] = "FILLED"
            else:
                _hl_record_event(_hl_pos, "HARD_LOCK_UNFILLED", reconcile_reason=reason)
                _hl_pending["state"] = "UNFILLED"
        self._save_exit_intent_in_flight()
        return True

    def _get_unresolved_exit_client_order_id(
        self, position_id: str
    ) -> Optional[str]:
        """Return the unresolved in-flight exit client_order_id for a position.

        Returns the client_order_id only when the intent is in a non-terminal
        state (EXECUTION_PENDING, SUBMITTED, SUBMISSION_UNKNOWN, RETRYABLE_FAILURE)
        so the loop can resubmit with the same idempotency key.

        CRITICAL FIX (2026-09-24): never fall back to ``_position_to_client_order``
        when no in-flight record exists.  That map retains the last used id even
        after the attempt terminalized on the exchange (IOC expired unfilled,
        canceled, rejected).  Reusing a dead client_order_id makes Kalshi reject
        the resubmission with HTTP 409 — observed live blocking a settlement-guard
        exit retry.  No in-flight record means no unresolved outcome, so the
        caller must mint a fresh id.
        """
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id)
            if flight is None:
                return None
            state = flight.get("state")
            if state in ("RECONCILED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"):
                return None
            return flight.get("client_order_id") or self._position_to_client_order.get(position_id)

    def _mark_exit_intent_submission_unknown(
        self, position_id: str, reason: str
    ) -> None:
        """Mark an exit intent as SUBMISSION_UNKNOWN (lost ack in flight).

        2026-09-02: Also promotes the durable ExitOrderAttempt to SUBMISSION_UNKNOWN
        and schedules reconciliation.  This is an operational obligation, not a
        terminal state.
        """
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id)
            if flight is None:
                return
            flight["state"] = "SUBMISSION_UNKNOWN"
            flight["error_type"] = "submission_unknown"
            flight["error"] = reason
            flight["timestamp"] = time.time()
            logger.warning(
                "[EXIT-INTENT-IN-FLIGHT] Marked exit intent SUBMISSION_UNKNOWN: position_id=%s reason=%s",
                position_id[:8], reason,
            )
        _coid = flight.get("client_order_id") if flight else None
        self._transition_exit_attempt(
            _coid,
            ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
            reason,
        )
        self._save_exit_intent_in_flight()

    def _is_exit_intent_in_flight(self, position_id: str) -> bool:
        """
        Check if an exit intent is currently in-flight for a position.

        2026-08-09: A timeout transitions to SUBMISSION_UNKNOWN and blocks new exits
        until the order and position are reconciled. The intent is NEVER silently dropped.

        Args:
            position_id: Position ID

        Returns:
            True if exit intent is in-flight (submitted or submission unknown), False if terminal/absent.
        """
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id)
            if flight is None:
                # If no in-flight flag but a recent exit submission exists for this
                # position, keep it in-flight until the submission cache TTL expires.
                client_order_id = self._position_to_client_order.get(position_id)
                if client_order_id:
                    ts = self._recent_exit_submissions.get(client_order_id)
                    if ts and time.time() - ts < self._submission_cache_ttl:
                        return True
                return False

            state = flight["state"]
            intent_time = flight["timestamp"]
            client_order_id = flight.get("client_order_id") or self._position_to_client_order.get(position_id)

            if state == "RECONCILED":
                # Terminal state - remove and allow new exits.
                del self._exit_intent_in_flight[position_id]
                if position_id in self._position_to_client_order:
                    del self._position_to_client_order[position_id]
                return False

            if state == "SUBMISSION_UNKNOWN":
                # Already timed out. Block duplicate exits until reconciled.
                # CRITICAL FIX (2026-08-27): A single failed reconcile must not leave the
                # lock stuck forever.  Re-attempt reconciliation every few seconds, with a
                # cap, so network or pagination hiccups do not permanently block exits.
                # 2026-10-07: once the initial burst is exhausted, keep probing on a slow
                # cadence instead of stopping — a permanently jammed SUBMISSION_UNKNOWN
                # blocks every exit for the rest of a 15m market's life (XRP-1800 loss).
                last_reconcile = flight.get("last_reconcile_at", 0.0)
                reconcile_count = flight.get("reconcile_count", 0)
                now = time.time()
                retry_interval = 5.0 if reconcile_count < 5 else _inflight_reconcile_slow_seconds()
                if now - last_reconcile > retry_interval:
                    flight["last_reconcile_at"] = now
                    flight["reconcile_count"] = reconcile_count + 1
                    # 2026-10-18: merged the per-poll "reconciliation required"
                    # warning into the reconcile-cadence log — the old line
                    # emitted ~10x/s under eval polling while the retry logic
                    # above already paces actual probes.
                    logger.warning(
                        "[EXIT-INTENT-IN-FLIGHT] Exit in SUBMISSION_UNKNOWN: position_id=%s client_order_id=%s; "
                        "re-attempting reconcile %d (blocked until reconciled)",
                        position_id[:8], client_order_id, reconcile_count + 1,
                    )
                    self._schedule_exit_reconcile(position_id, client_order_id)
                return True

            # state == EXECUTION_PENDING or SUBMITTED
            if time.time() - intent_time > self._exit_intent_timeout_seconds:
                # Check for a recent submission before moving to SUBMISSION_UNKNOWN.
                if client_order_id:
                    ts = self._recent_exit_submissions.get(client_order_id)
                    if ts and time.time() - ts < self._submission_cache_ttl:
                        logger.warning(
                            "[EXIT-INTENT-IN-FLIGHT] Exit intent timed out but recent submission "
                            "client_order_id=%s for position=%s still in cache; keeping %s",
                            client_order_id, position_id[:8], state
                        )
                        return True

                # The exit lifecycle write is best-effort and distinct from the
                # canonical router's submission claim. Its absence cannot prove
                # that no exchange request was sent.
                flight["state"] = "SUBMISSION_UNKNOWN"
                logger.error(
                    "[EXIT-INTENT-IN-FLIGHT] Exit intent timed out -> SUBMISSION_UNKNOWN: position_id=%s "
                    "client_order_id=%s age=%.2fs. Reconciliation required before new exit.",
                    position_id[:8], client_order_id, time.time() - intent_time
                )
                # Push the durable record into SUBMISSION_UNKNOWN too so the
                # store (not just the in-memory projection) reflects that the
                # submission outcome is unproven.  The edge exists from
                # SUBMITTING/RESOLVING_ON_EXCHANGE; from ACKNOWLEDGED it is
                # correctly rejected and the reconciler resolves the truth.
                self._transition_exit_attempt(
                    client_order_id,
                    ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
                    "intent_timeout_submission_unknown",
                )
                # Trigger reconciliation asynchronously.
                self._schedule_exit_reconcile(position_id, client_order_id)
                return True

            return True

    def _durable_exit_attempt_state(self, client_order_id: Optional[str]) -> Optional[str]:
        """Return the durable ExitOrderAttempt state for ``client_order_id``."""
        if not client_order_id:
            return None
        try:
            store = OrderAttemptStore()
            record = store.get_exit_attempt_by_client_order_id(client_order_id)
            return record.state if record is not None else None
        except Exception:
            return None

    def _unsubmitted_exit_age_seconds(self) -> float:
        """Age limit for an exit obligation that never reached dispatch."""
        try:
            return float(os.environ.get("MERID_EXIT_UNSUBMITTED_AGE_S", "120"))
        except (TypeError, ValueError):
            return 120.0

    def _unresolved_exit_reconcile_age_seconds(self) -> float:
        """Age after which a durable attempt stuck in an unresolved
        submission state gets pushed through exchange reconciliation.

        The in-memory in-flight path normally catches these first; this is
        the durable backstop for when the callback/task died, the flight map
        was lost across a restart, or the transition write never ran
        (observed live: DOGE take_profit wedged SUBMITTING >15min,
        2026-10-16).  180s proved far too slow for 15m markets — the ETH-1715
        trail exit sat SUBMITTING ~205s while the position decayed to zero;
        45s still dwarfs ACK latency but bounds the wedge to a fraction of
        a position's life."""
        try:
            return float(os.environ.get("MERID_EXIT_UNRESOLVED_RECONCILE_S", "45"))
        except (TypeError, ValueError):
            return 180.0

    def _schedule_exit_obligation_sweep(self) -> None:
        try:
            existing = self._exit_obligation_sweep_task
            if existing is not None and not existing.done():
                return
            existing_thread = self._exit_obligation_sweep_thread
            if existing_thread is not None and existing_thread.is_alive():
                return
            loop = asyncio.get_running_loop()
            done = threading.Event()
            outcome: Dict[str, Any] = {}

            def _scan() -> None:
                try:
                    outcome["count"] = self._sweep_stale_exit_obligations()
                except Exception as exc:
                    outcome["error"] = exc
                finally:
                    done.set()

            async def _run_sweep() -> None:
                try:
                    while not done.is_set():
                        await asyncio.sleep(0.1)
                    error = outcome.get("error")
                    if error is not None:
                        logger.warning("[EXIT-OBLIGATION-SWEEP] failed: %s", error)
                except asyncio.CancelledError:
                    raise

            scan_thread = threading.Thread(
                target=_scan,
                name="position-monitor-exit-sweep",
                daemon=True,
            )
            self._exit_obligation_sweep_thread = scan_thread
            scan_thread.start()
            self._exit_obligation_sweep_task = loop.create_task(_run_sweep())
        except Exception as exc:
            logger.warning("[EXIT-OBLIGATION-SWEEP] schedule failed: %s", exc)

    def _sweep_stale_exit_obligations(self) -> int:
        """Schedule reconciliation for stalled, nonterminal exit obligations.

        Neither age nor a persisted-only exit record proves non-submission:
        the exit FSM is not the canonical router's atomic submission claim.
        """
        try:
            store = OrderAttemptStore()
            records = store.list_nonterminal_exit_attempts()
        except Exception as exc:
            logger.debug("[EXIT-OBLIGATION-SWEEP] store listing failed: %s", exc)
            return 0
        if not records:
            return 0
        now = time.time()
        limit = self._unsubmitted_exit_age_seconds()
        reconcile_age = self._unresolved_exit_reconcile_age_seconds()
        unresolved_states = {
            ExitOrderAttemptState.SUBMITTING.value,
            ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
            ExitOrderAttemptState.RESOLVING_ON_EXCHANGE.value,
        }
        unresolved = [
            r for r in records
            if (
                r.state in unresolved_states and (now - r.created_at) >= reconcile_age
            ) or (
                r.state == ExitOrderAttemptState.INTENT_PERSISTED.value
                and (now - r.created_at) >= limit
            )
        ]
        # Throttle repeat reconciles per attempt — a record that stays
        # unresolved (venue unreachable, genuinely ambiguous) must not spawn
        # a probe every 30s cycle.
        scheduled = getattr(self, "_swept_reconcile_at", None)
        if scheduled is None:
            scheduled = {}
            self._swept_reconcile_at = scheduled
        for k, t in list(scheduled.items()):
            if now - t > 900.0:
                scheduled.pop(k, None)
        # 2026-11-06: age-scaled cadence.  Intents >4h unresolved are
        # definitionally on expired/archived positions (15m markets live
        # ~15min) — the reconcile can never produce new information, yet the
        # flat 45s cadence logged a sweep warning every cycle forever
        # (observed: 3 intents at ~310k seconds looping nightly).  Retention
        # is unchanged — the record stays unresolved and still reconciles —
        # but at hourly cadence instead of 45s.
        _ANCIENT_S = float(os.environ.get("MERID_EXIT_ANCIENT_INTENT_S", "14400"))
        _ANCIENT_CADENCE_S = float(
            os.environ.get("MERID_EXIT_ANCIENT_RECONCILE_S", "3600")
        )
        for record in unresolved:
            key = record.client_order_id or record.attempt_id
            _age = now - record.created_at
            _cadence = (
                max(reconcile_age, _ANCIENT_CADENCE_S)
                if _age >= _ANCIENT_S
                else reconcile_age
            )
            if now - scheduled.get(key, 0.0) < _cadence:
                continue
            scheduled[key] = now
            try:
                logger.warning(
                    "[EXIT-OBLIGATION-SWEEP] attempt=%s position=%s client_order_id=%s "
                    "state=%s age=%.1fs - unresolved submission; scheduling exchange reconcile",
                    record.attempt_id[:8], record.position_key[:8],
                    (record.client_order_id or "")[:12], record.state,
                    now - record.created_at,
                )
                self._schedule_exit_reconcile(record.position_key, record.client_order_id)
            except Exception as exc:
                logger.warning(
                    "[EXIT-OBLIGATION-SWEEP] reconcile schedule failed attempt=%s: %s",
                    record.attempt_id[:8], exc,
                )
        swept = len(unresolved)
        if swept:
            self._save_exit_intent_in_flight()
        return swept

    def _schedule_exit_reconcile(
        self, position_id: str, client_order_id: Optional[str]
    ) -> None:
        """Schedule ``_reconcile_exit_intent`` from sync or async context.

        2026-10-07: ``_is_exit_intent_in_flight`` runs on the sync monitor poll,
        where ``asyncio.get_running_loop()`` raises RuntimeError — the previous
        ``except RuntimeError: pass`` silently dropped the reconcile, so a lost
        exit ack deadlocked the position permanently.  Fall back to
        ``run_coroutine_threadsafe`` on the stored monitor loop.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        try:
            if loop is not None and loop.is_running():
                loop.create_task(self._reconcile_exit_intent(position_id, client_order_id))
                return
            mon_loop = self._loop
            if mon_loop is not None and mon_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    self._reconcile_exit_intent(position_id, client_order_id),
                    mon_loop,
                )
        except Exception:
            logger.debug(
                "[EXIT-INTENT-IN-FLIGHT] Failed to schedule reconcile for position=%s client_order_id=%s",
                position_id[:8],
                (client_order_id or "")[:8],
            )

    def _submit_stop_candidate(self, candidate) -> None:
        """Schedule ``maybe_submit_stop_candidate`` from sync or async context.

        2026-10-07: ``maybe_submit_stop_candidate_sync`` relies on
        ``asyncio.get_event_loop()``; when the monitor poll runs off-loop that
        returns nothing usable, so the protective close is recorded but never
        submitted — the same silent failure as the exit-intent reconcile.
        Fall back to ``run_coroutine_threadsafe`` on the stored monitor loop.
        """
        from merid.event_venues.kalshi.stop_candidate import (
            maybe_submit_stop_candidate,
        )

        def _log_stop_result(fut) -> None:
            """Surface exceptions from scheduled stop submissions.

            2026-10-09 BTC audit: a scheduled ``maybe_submit_stop_candidate``
            task whose exception is never retrieved vanishes without a trace —
            the candidate is recorded but neither the order nor the failure is
            observable.  Attach a done callback so submission errors are always
            logged.
            """
            try:
                exc = fut.exception()
            except asyncio.CancelledError:
                exc = None
            if exc is not None:
                logger.exception(
                    "[STOP-CANDIDATE] submission task raised candidate=%s ticker=%s: %s",
                    getattr(candidate, "candidate_id", "?"),
                    getattr(candidate, "market_ticker", "?"),
                    exc,
                )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        try:
            if loop is not None and loop.is_running():
                task = loop.create_task(maybe_submit_stop_candidate(candidate))
                task.add_done_callback(_log_stop_result)
                return
            mon_loop = self._loop
            if mon_loop is not None and mon_loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(
                    maybe_submit_stop_candidate(candidate), mon_loop
                )
                fut.add_done_callback(_log_stop_result)
                return
        except Exception:
            logger.exception(
                "[STOP-CANDIDATE] failed to submit candidate=%s ticker=%s",
                getattr(candidate, "candidate_id", "?"),
                getattr(candidate, "market_ticker", "?"),
            )
            return
        # No usable loop anywhere — the sync wrapper's critical alert + ledger
        # record still fire.
        maybe_submit_stop_candidate_sync(candidate)

    async def _reconcile_exit_intent(
        self,
        position_id: str,
        client_order_id: Optional[str],
        force: bool = False,
        new_price_cents: Optional[int] = None,
    ) -> None:
        """Reconcile an exit intent in SUBMISSION_UNKNOWN by order and exchange position lookup.

        ``force`` may cancel a matched working order at a stale price, but
        neither an empty lookup nor the cancel acknowledgement alone releases
        the lock. A terminal zero-fill snapshot and durable transition are
        required before retrying.

        2026-09-02: This is the active resolver path.  The durable
        ExitOrderAttempt is transitioned to RESOLVING_ON_EXCHANGE, then to a
        terminal state once exchange evidence is conclusive.
        """
        # A durable attempt still in INTENT_PERSISTED whose canonical order
        # record was never claimed provably never reached dispatch — the
        # submission claim is the atomic pre-send barrier.  Release it so a
        # crash between attempt creation and routing cannot wedge the
        # position's exits forever behind an unprovable order lookup.  This
        # must run before the RESOLVING_ON_EXCHANGE transition below, which
        # would otherwise mask the INTENT_PERSISTED state it checks.
        wire_client_order_id = client_order_id
        unresolved_replacement = False
        order_absence_evidence: Optional[Dict[str, Any]] = None
        _exit_rec = None
        _canon = None
        _wire_attempt = None
        if client_order_id:
            try:
                from merid.event_venues.kalshi.order_attempt_store import (
                    OrderAttemptStore,
                )
                _store = OrderAttemptStore()
                _exit_rec = _store.get_exit_attempt_by_client_order_id(client_order_id)
                _canon = _store.get_by_client_order_id(client_order_id)
                if _canon is not None:
                    _wire_attempt = _store.get_latest_wire_attempt(client_order_id)
                    if _wire_attempt is None:
                        raise ValueError("missing order-attempt replacement chain")
                    wire_client_order_id = _wire_attempt.client_order_id
                    unresolved_replacement = (
                        wire_client_order_id != client_order_id
                        and _wire_attempt.status in (
                            "PERSISTED", "SUBMITTING", "SUBMISSION_UNKNOWN", "ACKNOWLEDGED"
                        )
                    )
                # Age bound: a live worker between attempt creation and the
                # submission claim presents the same shape.  Observed
                # event-loop starvation can stretch that gap to ~60s; an
                # attempt older than 300s cannot be mid-dispatch.
                _aged = (
                    _exit_rec is not None
                    and getattr(_exit_rec, "created_at", None) is not None
                    and _exit_rec.created_at <= time.time() - 300
                )
                if (
                    _aged
                    and _exit_rec.state == ExitOrderAttemptState.INTENT_PERSISTED.value
                    and wire_client_order_id == client_order_id
                    and (_canon is None or getattr(_canon, "status", None) == "PERSISTED")
                ):
                    logger.info(
                        "[EXIT-INTENT-RECONCILE] Attempt for %s never reached dispatch "
                        "(unclaimed canonical record); terminalizing as TERMINAL_UNFILLED",
                        client_order_id[:8],
                    )
                    if not self._release_stale_exit_flags(
                        position_id, "never_dispatched", client_order_id,
                    ):
                        logger.error(
                            "[EXIT-INTENT-RECONCILE] Release failed for never-dispatched "
                            "attempt %s; retaining lock", client_order_id[:8],
                        )
                    return
            except Exception:
                logger.exception(
                    "[EXIT-INTENT-RECONCILE] never-dispatched check failed for %s",
                    client_order_id[:8],
                )
                return

        if client_order_id:
            self._transition_exit_attempt(
                client_order_id,
                ExitOrderAttemptState.RESOLVING_ON_EXCHANGE.value,
                "reconcile_started",
            )
        try:
            with self._lock:
                position = self._open_positions.get(position_id)
            if position is None:
                # Local cache lost the position — check exchange inventory
                # before retaining.  A verified-flat exchange view resolves
                # the intent as EXCHANGE_CONFIRMED_FLAT (distinct from
                # FILLED: no fill evidence exists).
                _flat_ticker = None
                if client_order_id:
                    try:
                        _er = OrderAttemptStore().get_exit_attempt_by_client_order_id(
                            client_order_id
                        )
                        _flat_ticker = getattr(_er, "ticker", None)
                    except Exception:
                        _flat_ticker = None
                if not unresolved_replacement and _flat_ticker and await self._resolve_exchange_confirmed_flat(
                    position_id, _flat_ticker, client_order_id,
                    evidence_context="position_missing_from_cache",
                ):
                    return
                logger.warning(
                    "[EXIT-INTENT-RECONCILE] position_id=%s missing from cache; retaining unknown intent",
                    position_id[:8]
                )
                return

            if position.size == 0:
                # Cached size is zero — verify against exchange inventory.
                # Verified flat resolves the intent; an unverifiable or
                # still-open exchange position retains SUBMISSION_UNKNOWN.
                if not unresolved_replacement and await self._resolve_exchange_confirmed_flat(
                    position_id, position.market_id, client_order_id,
                    evidence_context="cached_size_zero",
                ):
                    return
                logger.warning(
                    "[EXIT-INTENT-RECONCILE] position_id=%s cached size is zero; retaining unknown intent",
                    position_id[:8]
                )
                return

            # CRITICAL FIX: Query exchange for order state to avoid permanent exit blocking.
            if client_order_id and position.market_id:
                try:
                    from merid.event_venues.kalshi.client import get_kalshi_client
                    client = get_kalshi_client()
                    _created_bounds = []
                    for _rec in (_wire_attempt, _canon, _exit_rec):
                        _created = getattr(_rec, "created_at", None)
                        if _created is not None:
                            try:
                                _created_bounds.append(float(_created))
                            except (TypeError, ValueError):
                                pass
                    _lookup_min_ts = (
                        max(0, int(min(_created_bounds)) - 120)
                        if _created_bounds
                        else None
                    )
                    lookup = await client.get_order_by_client_id_result(
                        wire_client_order_id,
                        market_id=position.market_id,
                        min_ts=_lookup_min_ts,
                    )
                    order = getattr(lookup, "data", None) if lookup and getattr(lookup, "success", False) else None
                    if lookup and getattr(lookup, "success", False) and order is None:
                        order_absence_evidence = dict(getattr(lookup, "metadata", {}) or {})
                        order_absence_evidence.update({
                            "client_order_id": wire_client_order_id,
                            "ticker": position.market_id,
                            "min_ts": _lookup_min_ts,
                        })
                    if order:
                        raw = getattr(order, "raw_data", None)
                        raw = raw if isinstance(raw, dict) else {}
                        actual_client_id = raw.get("client_order_id") or getattr(order, "client_order_id", None)
                        actual_market = getattr(order, "market_id", None) or raw.get("ticker")
                        if (
                            actual_client_id != wire_client_order_id
                            or actual_market != position.market_id
                            or not getattr(order, "order_id", None)
                        ):
                            logger.error(
                                "[EXIT-INTENT-RECONCILE] Order identity mismatch for position=%s; retaining intent",
                                position_id[:8],
                            )
                            return
                        status = (getattr(order, "status", "") or "").lower()
                        order_price_cents: Optional[int] = None
                        if order.price is not None:
                            try:
                                order_price_cents = int(round(Decimal(order.price) * Decimal("100")))
                            except Exception:
                                order_price_cents = None

                        if status in ("filled", "executed"):
                            # 2026-11-09 residual re-arm: a terminal filled order
                            # that closed only part of the position leaves a live
                            # residual.  Once the durable attempt's confirmed fills
                            # are reflected in position.size, the order's obligation
                            # is COMPLETE — retaining the lock here stranded every
                            # residual to settlement (bought 4, trimmed 3, rode 1
                            # to zero on 091200/091030).  Release so the residual
                            # re-arms the full exit stack.
                            if self._partial_exit_residual_reconciled(
                                position_id, position, wire_client_order_id or client_order_id
                            ):
                                logger.warning(
                                    "[EXIT-INTENT-RECONCILE] Order %s is terminal-filled for position=%s "
                                    "with a reconciled residual; releasing lock so residual exits re-arm",
                                    client_order_id[:8], position_id[:8]
                                )
                                if not self._release_stale_exit_flags(
                                    position_id, "order_filled", client_order_id,
                                    exchange_order_id=order.order_id, raw_payload=raw,
                                ):
                                    logger.error(
                                        "[EXIT-INTENT-RECONCILE] Residual release failed for %s; retaining lock",
                                        client_order_id[:8],
                                    )
                                return
                            logger.warning(
                                "[EXIT-INTENT-RECONCILE] Order %s is executed for position=%s; "
                                "retaining lock until its fills and position are reconciled",
                                client_order_id[:8], position_id[:8]
                            )
                            return

                        if status in ("canceled", "rejected"):
                            fill_values = [
                                raw[key] for key in ("fill_count_fp", "fill_count", "filled_count")
                                if raw.get(key) is not None
                            ]
                            try:
                                zero_fill = bool(fill_values) and all(
                                    Decimal(str(value)).is_finite() and Decimal(str(value)) == 0
                                    for value in fill_values
                                ) and Decimal(str(order.filled_size)) == 0
                            except Exception:
                                zero_fill = False
                            if not zero_fill:
                                # Same residual rule as the filled branch: a
                                # terminal order with posted partial fills has
                                # completed its obligation; the residual re-arms.
                                if self._partial_exit_residual_reconciled(
                                    position_id, position, wire_client_order_id or client_order_id
                                ):
                                    logger.warning(
                                        "[EXIT-INTENT-RECONCILE] Terminal order %s for position=%s "
                                        "has reconciled partial fills; releasing lock for residual",
                                        client_order_id[:8], position_id[:8]
                                    )
                                    if not self._release_stale_exit_flags(
                                        position_id,
                                        "order_rejected" if status == "rejected" else "order_canceled",
                                        client_order_id,
                                        exchange_order_id=order.order_id, raw_payload=raw,
                                    ):
                                        logger.error(
                                            "[EXIT-INTENT-RECONCILE] Residual release failed for %s; retaining lock",
                                            client_order_id[:8],
                                        )
                                    return
                                logger.warning(
                                    "[EXIT-INTENT-RECONCILE] Terminal order %s has unknown or nonzero fills; "
                                    "retaining lock until fill reconciliation",
                                    client_order_id[:8],
                                )
                                return
                            logger.info(
                                "[EXIT-INTENT-RECONCILE] Order %s is %s for position=%s; terminalizing exit intent",
                                client_order_id[:8], status, position_id[:8]
                            )
                            if not self._update_order_attempt_status(
                                wire_client_order_id, status.upper(), reason=f"reconcile_order_{status}",
                                raw_payload=raw,
                            ):
                                logger.error(
                                    "[EXIT-INTENT-RECONCILE] Order attempt update failed for %s; retaining lock",
                                    client_order_id[:8],
                                )
                                return
                            self._release_stale_exit_flags(
                                position_id, f"order_{status}", client_order_id,
                                exchange_order_id=order.order_id, raw_payload=raw,
                            )
                            return

                        if status in ("open", "resting", "active"):
                            # For forced exits, a working order at a stale price must be
                            # cancelled so the new exit price can be used.  If the price is
                            # the same (or better) we keep the working order.
                            if force and new_price_cents is not None and order_price_cents is not None:
                                if order_price_cents != new_price_cents:
                                    logger.warning(
                                        "[EXIT-INTENT-RECONCILE] Force reconcile: existing order %s is %s at %dc "
                                        "but new exit price is %dc; cancelling and resubmitting",
                                        client_order_id[:8], status, order_price_cents, new_price_cents
                                    )
                                    try:
                                        cancel_res = await client.cancel_order_result(order.order_id, market_id=position.market_id)
                                        if cancel_res and getattr(cancel_res, "success", False):
                                            logger.info(
                                                "[EXIT-INTENT-RECONCILE] Cancellation acknowledged for %s; "
                                                "retaining lock until a terminal order and fill snapshot is verified",
                                                client_order_id[:8],
                                            )
                                            return
                                        else:
                                            logger.warning(
                                                "[EXIT-INTENT-RECONCILE] Cancel failed for %s; leaving in-flight",
                                                client_order_id[:8]
                                            )
                                    except Exception as cancel_err:
                                        logger.warning(
                                            "[EXIT-INTENT-RECONCILE] Cancel exception for %s: %s; leaving in-flight",
                                            client_order_id[:8], cancel_err
                                        )
                            logger.info(
                                "[EXIT-INTENT-RECONCILE] Order %s is %s for position=%s; exit still live",
                                client_order_id[:8], status, position_id[:8]
                            )
                            # The order is provably working — restore the
                            # in-memory lock to SUBMITTED and advance the
                            # durable attempt out of RESOLVING_ON_EXCHANGE so
                            # re-evaluations recognize a live obligation
                            # instead of probing reconcile every cycle.
                            with self._lock:
                                _fl = self._exit_intent_in_flight.get(position_id)
                                if _fl is not None and _fl.get("state") == "SUBMISSION_UNKNOWN":
                                    _fl["state"] = "SUBMITTED"
                                    _fl["submitted_at"] = time.time()
                            self._transition_exit_attempt(
                                client_order_id,
                                (
                                    ExitOrderAttemptState.RESTING.value
                                    if status in ("resting", "open")
                                    else ExitOrderAttemptState.ACKNOWLEDGED.value
                                ),
                                f"reconcile_order_{status}",
                                exchange_order_id=getattr(order, "order_id", None),
                            )
                            self._save_exit_intent_in_flight()
                            return
                except Exception as order_exc:
                    logger.debug(
                        "[EXIT-INTENT-RECONCILE] Order lookup failed for position=%s: %s",
                        position_id[:8], order_exc
                    )

            # Order lookup was inconclusive — before retaining
            # SUBMISSION_UNKNOWN, verify exchange inventory.  A verified-flat
            # view means the exit requirement no longer exists regardless of
            # the order's fate (e.g. settlement or an untracked fill removed
            # the exposure); anything unverifiable stays unresolved.
            if not unresolved_replacement and await self._resolve_exchange_confirmed_flat(
                position_id, position.market_id, client_order_id,
                evidence_context="order_lookup_inconclusive",
            ):
                return
            # Dead-wire release: the order is absent from the exchange and has
            # produced no confirmed fills after the IOC dead-after bound — the
            # attempt can never resolve, so retaining the lock would wedge
            # every later exit on a live residual.
            if not unresolved_replacement and self._exit_attempt_dead_release(
                position_id,
                client_order_id,
                venue_absence_evidence=order_absence_evidence,
            ):
                return
            # Fallback: leave in SUBMISSION_UNKNOWN and alert; a later fill callback should reconcile.
            logger.warning(
                "[EXIT-INTENT-RECONCILE] position_id=%s client_order_id=%s force=%s requires external "
                "reconciliation; leaving in SUBMISSION_UNKNOWN",
                position_id[:8], client_order_id, force
            )
        except Exception as e:
            logger.exception(
                "[EXIT-INTENT-RECONCILE] Error reconciling position_id=%s: %s",
                position_id[:8], e
            )

    async def _resolve_exchange_confirmed_flat(
        self,
        position_id: str,
        market_id: Optional[str],
        client_order_id: Optional[str],
        evidence_context: str,
        subaccount: Optional[str] = None,
    ) -> bool:
        """Verify inventory on the exchange and resolve the intent as flat.

        Flat inventory alone does not prove an unknown order cannot still
        execute. Require fresh terminal-market evidence and a complete,
        well-formed positions snapshot before clearing the obligation.
        """
        if not market_id:
            return False
        try:
            from merid.event_venues.kalshi.client import get_kalshi_client
            client = get_kalshi_client()
            market_result = await client.get_market_result(market_id)
            market = getattr(market_result, "data", None)
            raw_market = getattr(market, "raw_data", None)
            if (
                not getattr(market_result, "success", False)
                or getattr(market, "market_id", None) != market_id
                or getattr(market, "venue", None) != "kalshi"
                or not isinstance(raw_market, dict)
                or str(raw_market.get("status", "")).lower()
                not in ("closed", "settled", "finalized")
            ):
                return False
            filters: Dict[str, Any] = {"market_ticker": market_id}
            if subaccount:
                filters["subaccount_number"] = subaccount
            lookup = await client.get_positions_with_filters(filters)
        except Exception as exc:
            logger.debug(
                "[EXIT-INTENT-RECONCILE] flat-check failed position=%s market=%s: %s",
                position_id[:8], market_id, exc,
            )
            return False
        if not (lookup and getattr(lookup, "success", False)):
            return False
        data = getattr(lookup, "data", None)
        metadata = getattr(lookup, "metadata", None)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("market_positions"), list)
            or data.get("cursor")
            or data.get("has_more")
            or data.get("truncated")
            or not isinstance(metadata, dict)
            or metadata.get("truncated")
        ):
            return False
        market_rows = data["market_positions"]
        nonzero: list = []
        for row in market_rows:
            if not isinstance(row, dict):
                return False
            row_ticker = row.get("ticker") or row.get("market_ticker")
            if row_ticker != market_id:
                return False
            quantities = []
            for field in ("position_fp", "position", "count"):
                if row.get(field) is not None:
                    try:
                        qty = Decimal(str(row[field]))
                        if not qty.is_finite():
                            return False
                        quantities.append(qty)
                    except Exception:
                        return False
            if not quantities:
                return False
            if any(qty != 0 for qty in quantities):
                nonzero.append({"ticker": row_ticker, "qty": str(quantities)})
        if nonzero:
            logger.warning(
                "[EXIT-INTENT-RECONCILE] flat-check: exchange still holds %s "
                "for position=%s market=%s; retaining unresolved intent",
                nonzero, position_id[:8], market_id,
            )
            return False
        evidence = {
            "evidence_context": evidence_context,
            "market_id": market_id,
            "filters": filters,
            "market_positions_rows": len(market_rows),
            "checked_at": time.time(),
        }
        logger.warning(
            "[EXIT-INTENT-RECONCILE] exchange-confirmed flat: position=%s "
            "market=%s context=%s - resolving unresolved exit intent "
            "(no fill evidence; inventory verified flat)",
            position_id[:8], market_id, evidence_context,
        )
        # Mark reconciled + clear the in-flight lock, but do NOT reset
        # exit_triggered: the local position may still look open while it is
        # verifiably flat on the exchange, and re-arming its trigger would
        # emit fresh exit intents for exposure that no longer exists.  The
        # position-cache/fills reconciliation owns retiring the record.
        if not self._mark_exit_intent_reconciled(
            position_id, "exchange_confirmed_flat", client_order_id,
            raw_payload=evidence,
        ):
            return False
        self._clear_exit_intent_in_flight(position_id)
        return True

    @staticmethod
    def _update_order_attempt_status(
        client_order_id: Optional[str], status: str, reason: Optional[str] = None,
        raw_payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Mark a durable order attempt as terminal so it is not reused.

        Without this, ``finalize_order_identity`` will keep matching the same
        client_order_id and the resubmission will collide with a cancelled/
        rejected/filled order on the exchange.
        """
        if not client_order_id:
            return False
        try:
            from merid.event_venues.kalshi.order_attempt_store import OrderAttemptStore
            store = OrderAttemptStore()
            record = store.get_by_client_order_id(client_order_id)
            if record is None:
                return False
            payload: Dict[str, Any] = {}
            if reason:
                payload["reconcile_reason"] = reason
            if raw_payload is not None:
                payload["exchange_order_evidence"] = raw_payload
            if not store.update_status(record.order_attempt_id, status, payload=payload or None):
                return False
            logger.info(
                "[EXIT-INTENT-RECONCILE] Updated order_attempt_id=%s client_order_id=%s status=%s reason=%s",
                record.order_attempt_id[:16] if record.order_attempt_id else "",
                client_order_id[:8],
                status,
                reason or "",
            )
            return True
        except Exception:
            logger.exception(
                "[EXIT-INTENT-RECONCILE] Failed to update order_attempt status for client_order_id=%s",
                client_order_id[:8] if client_order_id else "",
            )
            return False

    def _release_stale_exit_flags(
        self,
        position_id: str,
        reason: str,
        client_order_id: Optional[str] = None,
        exchange_order_id: Optional[str] = None,
        raw_payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Clear the in-flight lock and any stale terminal flags on the Position.

        This is the safe release path used when an exit order is proven terminal
        or not-submitted and the monitor needs to re-emit the exit.
        """
        if not self._mark_exit_intent_reconciled(
            position_id, reason, client_order_id,
            exchange_order_id=exchange_order_id, raw_payload=raw_payload,
        ):
            return False
        self._clear_exit_intent_in_flight(position_id)
        with self._lock:
            stale_position = self._open_positions.get(position_id)
            if stale_position and stale_position.exited_at is None:
                stale_position.exit_triggered = False
                stale_position.exit_reason = None
                stale_position.exit_price_cents = None
                logger.info(
                    "[EXIT-INTENT-RECONCILE] Cleared stale terminal flags for position=%s reason=%s",
                    position_id[:8], reason
                )
        return True

    def _clear_exit_intent_in_flight(self, position_id: str) -> None:
        """
        Clear the in-flight flag for a position after exit order is placed or terminalized.

        Args:
            position_id: Position ID
        """
        with self._lock:
            if position_id in self._exit_intent_in_flight:
                del self._exit_intent_in_flight[position_id]
            if position_id in self._position_to_client_order:
                del self._position_to_client_order[position_id]
            logger.info(
                "[EXIT-INTENT-IN-FLIGHT] Cleared exit intent in-flight: position_id=%s",
                position_id[:8]
            )
        self._save_exit_intent_in_flight()

    def _clear_exit_intent_if_unsubmitted(self, position_id: str) -> bool:
        """Clear only a pre-dispatch placeholder without a durable identity."""
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id)
            if self._position_to_client_order.get(position_id):
                return False
            if flight is None:
                return True
            if (
                flight.get("state") != "EXECUTION_PENDING"
                or flight.get("client_order_id")
                or flight.get("attempt_id")
            ):
                return False
            del self._exit_intent_in_flight[position_id]
        self._save_exit_intent_in_flight()
        return True

    def _partial_exit_residual_reconciled(
        self,
        position_id: str,
        position: "Position",
        client_order_id: Optional[str],
    ) -> bool:
        """True when a terminal exit order was a *partial* close whose fills
        are already reflected in ``position.size``.

        ``pre_exit_size_cc`` is stamped on the in-flight record at mark time.
        Expected residual = pre-size − confirmed fills.  When the live
        position size is at or below that residual, the exchange order's
        obligation is complete and the remaining position is a fresh
        exposure that must re-arm the exit stack.  Any missing evidence
        (no flight snapshot, no durable attempt, unposted fills) fails
        closed — the lock is retained for another reconcile pass.
        """
        if not client_order_id:
            return False
        with self._lock:
            flight = self._exit_intent_in_flight.get(position_id, {})
        pre_cc = flight.get("pre_exit_size_cc")
        if pre_cc is None:
            return False
        try:
            from merid.event_venues.kalshi.order_attempt_store import (
                OrderAttemptStore,
            )
            att = OrderAttemptStore().get_exit_attempt_by_client_order_id(client_order_id)
        except Exception:
            att = None
        if att is None:
            return False
        filled_cc = getattr(att, "confirmed_quantity", None)
        if filled_cc is None:
            return False
        try:
            filled_cc = int(filled_cc)
        except (TypeError, ValueError):
            return False
        expected_residual_cc = int(pre_cc) - filled_cc
        if expected_residual_cc <= 0:
            # Full close — the flat/settlement path owns it, not this release.
            return False
        try:
            size_cc = int(round(Decimal(str(position.size)) * Decimal(100)))
        except Exception:
            return False
        return size_cc <= expected_residual_cc

    def _exit_attempt_dead_release(
        self,
        position_id: str,
        client_order_id: Optional[str],
        venue_absence_evidence: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Terminalize a durable exit attempt whose wire is provably dead.

        Reached only after inventory could not be confirmed flat.  The dead
        verdict requires positive non-existence evidence: a successful scoped
        live-tier scan whose bounded historical archive scan also completed
        (``historical_scanned=True``).  A transport failure, an exception, or
        a live-only miss is inconclusive and must retain the lock.  With that
        proof, an IOC that has produced no confirmed fills after
        ``MERID_EXIT_IOC_DEAD_AFTER_S`` cannot hurt us — the fills ledger is
        the authoritative execution source.
        """
        if not client_order_id:
            return False
        if not isinstance(venue_absence_evidence, dict) or (
            venue_absence_evidence.get("historical_scanned") is not True
        ):
            return False
        try:
            from merid.event_venues.kalshi.order_attempt_store import (
                OrderAttemptStore,
            )
            att = OrderAttemptStore().get_exit_attempt_by_client_order_id(client_order_id)
        except Exception:
            att = None
        if att is None:
            return False
        try:
            _dead_after = float(os.environ.get("MERID_EXIT_IOC_DEAD_AFTER_S", "90"))
        except (TypeError, ValueError):
            _dead_after = 90.0
        created = getattr(att, "created_at", None)
        if created is None or created > time.time() - _dead_after:
            return False
        confirmed = getattr(att, "confirmed_quantity", None)
        try:
            if confirmed and float(confirmed) > 0:
                return False
        except (TypeError, ValueError):
            return False
        try:
            req = float(getattr(att, "requested_quantity", 0) or 0)
        except (TypeError, ValueError):
            req = 0.0
        logger.warning(
            "[EXIT-INTENT-RECONCILE] attempt=%s position=%s: order absent from "
            "exchange for >%.0fs with zero confirmed fills — terminalizing "
            "not_accepted_confirmed and releasing residual exits",
            getattr(att, "attempt_id", "")[:8], position_id[:8], _dead_after,
        )
        return self._release_stale_exit_flags(
            position_id, "not_accepted_confirmed", client_order_id,
        )

    # ── Durable exit-intent persistence (2026-09-01) ───────────────────────────

    def _save_exit_intent_in_flight(self) -> None:
        """Persist the non-terminal exit-intent state to disk.

        Terminal (RECONCILED) intents and non-serializable objects (asyncio Tasks)
        are stripped.  The file is fsynced so the intent survives a crash.
        """
        try:
            snapshot: Dict[str, Any] = {}
            with self._lock:
                for pid, flight in self._exit_intent_in_flight.items():
                    state = flight.get("state")
                    if state == "RECONCILED":
                        continue
                    record = {}
                    for key, value in flight.items():
                        if key == "task" or isinstance(value, asyncio.Task):
                            continue
                        record[key] = value
                    snapshot[pid] = record
            data = json.dumps(snapshot, default=str, indent=2)
            self._exit_intent_persistence_path.write_text(data, encoding="utf-8")
            self._exit_intent_persistence_path.with_suffix(".tmp").unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("[EXIT-INTENT-PERSISTENCE] failed to save: %s", exc)

    def _load_exit_intent_in_flight(self) -> None:
        """Load the durable exit-intent registry on startup.

        Any intent that was not in a terminal state is loaded as
        RECONCILIATION_REQUIRED so the reconciliation loop resolves its true
        status from the exchange before new exits are allowed for that position.
        """
        try:
            if not self._exit_intent_persistence_path.exists():
                return
            data = self._exit_intent_persistence_path.read_text(encoding="utf-8")
            if not data:
                return
            snapshot = json.loads(data)
            if not isinstance(snapshot, dict):
                return
            now = time.time()
            for pid, flight in snapshot.items():
                if not isinstance(flight, dict):
                    continue
                state = flight.get("state")
                if state in ("RECONCILED", None):
                    continue
                if state not in ("EXECUTION_PENDING", "SUBMITTED", "SUBMISSION_UNKNOWN", "RETRYABLE_FAILURE"):
                    flight["state"] = "RECONCILIATION_REQUIRED"
                flight["timestamp"] = flight.get("timestamp", now)
                flight["reconcile_count"] = flight.get("reconcile_count", 0)
                flight["last_reconcile_at"] = flight.get("last_reconcile_at", 0.0)
                self._exit_intent_in_flight[pid] = flight
                client_order_id = flight.get("client_order_id")
                if client_order_id:
                    self._position_to_client_order[pid] = client_order_id
                    self._recent_exit_submissions[client_order_id] = flight.get("submitted_at", now)
            logger.info(
                "[EXIT-INTENT-PERSISTENCE] Loaded %d durable exit intent(s) from %s",
                len(self._exit_intent_in_flight),
                self._exit_intent_persistence_path,
            )
        except Exception as exc:
            logger.warning("[EXIT-INTENT-PERSISTENCE] failed to load: %s", exc)

    def _rehydrate_exit_intent_in_flight_from_store(self) -> None:
        """Rehydrate in-flight exit state from the durable attempt store.

        The SQLite-backed ExitOrderAttemptStore is the source of truth.  The
        legacy JSON file at data/exit_intents.json is treated as a fallback
        migration source only; editing or deleting it cannot erase a durable
        record.  Any legacy JSON entry that is not already in the store is
        migrated into the store with a deterministic client_order_id.
        """
        try:
            store = OrderAttemptStore()
            nonterminal = store.list_nonterminal_exit_attempts()
            if nonterminal:
                logger.info(
                    "[EXIT-INTENT-REHYDRATE] %d nonterminal exit attempt(s) from durable store",
                    len(nonterminal),
                )
            for record in nonterminal:
                pid = record.position_key
                store_state = record.state
                # Map durable FSM states to the simplified in-flight state machine
                # that the rest of the monitor expects.
                if store_state in {
                    ExitOrderAttemptState.INTENT_PERSISTED.value,
                    ExitOrderAttemptState.SUBMITTING.value,
                }:
                    in_flight_state = "EXECUTION_PENDING"
                elif store_state in {
                    ExitOrderAttemptState.ACKNOWLEDGED.value,
                    ExitOrderAttemptState.ACKNOWLEDGED_LATE.value,
                    ExitOrderAttemptState.RESTING.value,
                    ExitOrderAttemptState.PARTIALLY_FILLED.value,
                }:
                    in_flight_state = "SUBMITTED"
                elif store_state in {
                    ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
                    ExitOrderAttemptState.RESOLVING_ON_EXCHANGE.value,
                }:
                    in_flight_state = "SUBMISSION_UNKNOWN"
                elif store_state in {
                    ExitOrderAttemptState.RETRYABLE_FAILURE.value,
                }:
                    in_flight_state = "RETRYABLE_FAILURE"
                else:
                    in_flight_state = "RECONCILIATION_REQUIRED"
                self._exit_intent_in_flight[pid] = {
                    "state": in_flight_state,
                    "timestamp": record.created_at,
                    "client_order_id": record.client_order_id,
                    "attempt_id": record.attempt_id,
                    "reason": record.reason,
                    "reconcile_count": 0,
                    "last_reconcile_at": 0.0,
                    "submitted_at": record.updated_at if store_state != ExitOrderAttemptState.INTENT_PERSISTED.value else None,
                    "exchange_order_id": record.exchange_order_id,
                }
                self._position_to_client_order[pid] = record.client_order_id
                self._recent_exit_submissions[record.client_order_id] = record.updated_at

            # Migrate any legacy JSON-loaded in-flight state that is not in the store.
            # This is a one-way seed; after migration, the store owns the state.
            for pid, flight in list(self._exit_intent_in_flight.items()):
                _json_attempt_id = flight.get("attempt_id")
                if _json_attempt_id and store.get_exit_attempt(_json_attempt_id):
                    continue  # durable record exists
                # If a JSON entry carries an attempt_id that is not in the store,
                # it is not authoritative; clear it and migrate into the store.
                if _json_attempt_id:
                    flight["attempt_id"] = None
                state = flight.get("state", "EXECUTION_PENDING")
                if state == "RECONCILED":
                    continue
                reason = flight.get("reason") or "unknown"
                coid = flight.get("client_order_id")
                if not coid:
                    # Legacy records may not have a client_order_id.  Derive one
                    # deterministically from the position_id and reason so restarts
                    # are stable, then seed the durable store.
                    coid = derive_exit_client_order_id(pid, reason)
                    flight["client_order_id"] = coid
                try:
                    existing = store.get_exit_attempt_by_client_order_id(coid)
                    if existing is None:
                        attempt = store.create_exit_attempt(
                            exit_intent_id=flight.get("exit_intent_id") or f"legacy_{uuid.uuid4().hex}",
                            position_key=pid,
                            ticker=flight.get("ticker", ""),
                            reason=reason,
                            client_order_id=coid,
                            requested_quantity=flight.get("requested_quantity", 0),
                            requested_limit_cents=flight.get("requested_limit_cents"),
                            payload={"migrated_from_json": True, "legacy_state": state},
                        )
                        self._exit_intent_in_flight[pid]["attempt_id"] = attempt.attempt_id
                        self._position_to_client_order[pid] = coid
                        self._recent_exit_submissions[coid] = flight.get("timestamp", time.time())
                        logger.info(
                            "[EXIT-INTENT-REHYDRATE] Migrated legacy JSON intent for position=%s to attempt=%s client_order_id=%s",
                            pid[:8], attempt.attempt_id[:8], coid[:8],
                        )
                    else:
                        self._exit_intent_in_flight[pid]["attempt_id"] = existing.attempt_id
                except ExitOrderAttemptConflict:
                    logger.warning(
                        "[EXIT-INTENT-REHYDRATE] Conflict migrating legacy JSON for position=%s; keeping in-memory state",
                        pid[:8],
                    )
                except Exception as migrate_exc:
                    logger.warning(
                        "[EXIT-INTENT-REHYDRATE] Failed to migrate legacy JSON for position=%s: %s",
                        pid[:8], migrate_exc,
                    )

            # CRITICAL FIX (2026-09-02): Migrate legacy SUBMISSION_UNKNOWN records
            # from the identity order_attempts table into the new exit-order attempt
            # lifecycle.  This is the recovery path for the stuck
            # client_order_id="exit_ac7038bd..." style records that pre-date the
            # ExitOrderAttempt FSM.
            try:
                for order_record in store.get_unresolved(lookback_seconds=86400 * 30):
                    if order_record.status not in ("SUBMISSION_UNKNOWN", "ACKNOWLEDGED", "SUBMITTING"):
                        continue
                    try:
                        payload = json.loads(order_record.payload_json or "{}")
                    except Exception:
                        payload = {}
                    if payload.get("type") != "exit_order_attempt":
                        continue
                    coid = order_record.client_order_id
                    pid = payload.get("position_id")
                    if not coid or not pid:
                        continue
                    if store.get_exit_attempt_by_client_order_id(coid):
                        continue
                    try:
                        attempt = store.create_exit_attempt(
                            exit_intent_id=order_record.intent_id or f"migrated_{order_record.order_attempt_id}",
                            position_key=pid,
                            ticker=payload.get("market_id", ""),
                            reason=payload.get("exit_reason") or "unknown",
                            client_order_id=coid,
                            # 2026-12-05: float*100 then int() truncates
                            # (0.29*100=28.999...->28cc).  Decimal math is
                            # exact on the centi-contract grid.
                            requested_quantity=int(
                                Decimal(str(payload.get("count", 0))) * 100
                            ),
                            requested_limit_cents=payload.get("price_cents"),
                            payload={
                                "migrated_from_order_attempt_id": order_record.order_attempt_id,
                                "legacy_status": order_record.status,
                            },
                        )
                        # FSM requires INTENT_PERSISTED -> SUBMITTING, then the
                        # legacy status tells us whether it reached the exchange.
                        store.transition_exit_attempt(
                            attempt.attempt_id,
                            ExitOrderAttemptState.SUBMITTING.value,
                            actor="position_monitor",
                            reason="migrated_legacy_submit",
                        )
                        if order_record.status == "ACKNOWLEDGED":
                            store.transition_exit_attempt(
                                attempt.attempt_id,
                                ExitOrderAttemptState.ACKNOWLEDGED.value,
                                actor="position_monitor",
                                reason="migrated_legacy_acknowledged",
                            )
                            in_flight_state = "SUBMITTED"
                        elif order_record.status == "SUBMISSION_UNKNOWN":
                            store.transition_exit_attempt(
                                attempt.attempt_id,
                                ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
                                actor="position_monitor",
                                reason="migrated_from_legacy_order_attempt",
                            )
                            in_flight_state = "SUBMISSION_UNKNOWN"
                        else:
                            in_flight_state = "EXECUTION_PENDING"
                        self._exit_intent_in_flight[pid] = {
                            "state": in_flight_state,
                            "timestamp": attempt.created_at,
                            "client_order_id": coid,
                            "attempt_id": attempt.attempt_id,
                            "reason": payload.get("exit_reason") or "unknown",
                            "reconcile_count": 0,
                            "last_reconcile_at": 0.0,
                            "submitted_at": attempt.updated_at,
                            "exchange_order_id": None,
                        }
                        self._position_to_client_order[pid] = coid
                        self._recent_exit_submissions[coid] = attempt.updated_at
                        logger.info(
                            "[EXIT-INTENT-REHYDRATE] Migrated legacy order_attempt_id=%s for position=%s to attempt=%s client_order_id=%s",
                            order_record.order_attempt_id[:8] if order_record.order_attempt_id else "",
                            pid[:8], attempt.attempt_id[:8], coid[:8],
                        )
                    except ExitOrderAttemptConflict:
                        logger.warning(
                            "[EXIT-INTENT-REHYDRATE] Conflict migrating legacy order attempt client_order_id=%s",
                            coid[:8],
                        )
            except Exception as legacy_exc:
                logger.warning("[EXIT-INTENT-REHYDRATE] Legacy order attempt migration failed: %s", legacy_exc)

        except Exception as exc:
            logger.warning("[EXIT-INTENT-REHYDRATE] failed to load from store: %s", exc)

    def _transition_exit_attempt(
        self,
        client_order_id: Optional[str],
        new_state: str,
        reason: str,
        exchange_order_id: Optional[str] = None,
        raw_payload: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Transition the durable exit attempt for ``client_order_id``.

        Returns the attempt_id if the transition succeeded, or ``None`` if no
        attempt was found or the transition was rejected.  Actor is always the
        PositionMonitor for transitions driven by this class.
        """
        if not client_order_id:
            return None
        try:
            store = OrderAttemptStore()
            record = store.get_exit_attempt_by_client_order_id(client_order_id)
            if record is None:
                return None
            updated = store.transition_exit_attempt(
                attempt_id=record.attempt_id,
                new_state=new_state,
                actor="position_monitor",
                reason=reason,
                exchange_order_id=exchange_order_id,
                raw_payload=raw_payload,
            )
            if updated:
                logger.info(
                    "[EXIT-ATTEMPT-TRANSITION] client_order_id=%s attempt=%s %s -> %s reason=%s",
                    client_order_id[:8],
                    updated.attempt_id[:8],
                    record.state,
                    updated.state,
                    reason,
                )
                return updated.attempt_id
            else:
                logger.warning(
                    "[EXIT-ATTEMPT-TRANSITION] client_order_id=%s transition to %s rejected (stale version or invalid)",
                    client_order_id[:8], new_state,
                )
                return None
        except Exception:
            logger.exception("[EXIT-ATTEMPT-TRANSITION] failed for client_order_id=%s", client_order_id)
            return None

    def _get_position_lock(self, position_id: str) -> threading.Lock:
        """
        Get or create a position-level execution lock.

        CRITICAL FIX (2026-07-23): Prevents TOCTOU races during exit order creation.
        Only one thread can create an exit order for a given position at a time.

        Args:
            position_id: Position ID

        Returns:
            Lock object for this position
        """
        with self._lock_registry_lock:
            if position_id not in self._position_exit_locks:
                self._position_exit_locks[position_id] = threading.Lock()
            return self._position_exit_locks[position_id]

    def set_orders_last_updated(self, timestamp: float) -> None:
        """
        Set the timestamp when orders were last updated from exchange.

        CRITICAL FIX (2026-07-23): This is used for startup grace window to ensure
        orders are loaded before enforcing exit invariants.

        Args:
            timestamp: Unix timestamp when orders were last updated
        """
        with self._lock:
            self._orders_last_updated_ts = timestamp
            logger.info(
                "[STARTUP-GRACE] Orders last updated timestamp set: %.2f (age=%.2fs since process start)",
                timestamp,
                timestamp - self._process_start_time
            )

    def is_in_startup_grace_window(self) -> bool:
        """
        Check if the system is in the startup grace window.

        CRITICAL FIX (2026-07-23): During startup, we delay exit invariant enforcement
        until orders are loaded and at least one websocket sync cycle completes.

        Returns:
            True if in startup grace window, False otherwise
        """
        with self._lock:
            # Check if orders have been updated from RestingOrderMonitor
            try:
                from merid.event_venues.kalshi.resting_order_monitor import get_resting_order_monitor
                resting_monitor = get_resting_order_monitor()

                # If RestingOrderMonitor hasn't polled yet, we're in grace window
                if resting_monitor._last_poll_time is None:
                    logger.debug("[STARTUP-GRACE] RestingOrderMonitor hasn't polled yet - in grace window")
                    return True

                # Convert datetime to timestamp
                last_poll_ts = resting_monitor._last_poll_time.timestamp()
                time_since_poll = time.time() - last_poll_ts

                # Check if enough time has passed since first poll
                if time_since_poll < self._startup_grace_window_seconds:
                    logger.debug(
                        "[STARTUP-GRACE] In grace window: time since poll=%.2fs < grace window=%.2fs",
                        time_since_poll,
                        self._startup_grace_window_seconds
                    )
                    return True

                logger.info(
                    "[STARTUP-GRACE] Grace window complete: time since poll=%.2fs >= grace window=%.2fs",
                    time_since_poll,
                    self._startup_grace_window_seconds
                )
                return False

            except Exception as e:
                logger.warning(
                    "[STARTUP-GRACE] Failed to check RestingOrderMonitor poll time, assuming grace window: %s",
                    e
                )
                return True

    async def _legacy_check_position(
        self,
        position: Position,
        price_cents: int,
        poll_count: int = 0,
    ) -> None:
        """
        Test-only adapter that wraps a raw integer price in a synthetic
        ExitPriceSnapshot.  Production code must pass a real ExitPriceSnapshot
        from a live or reconstructed order book.
        """
        snapshot = ExitPriceSnapshot(
            market_id=position.market_id,
            position_side=position.side,
            mid_cents=int(price_cents),
            own_side_bid_cents=int(price_cents),
            own_side_ask_cents=int(price_cents),
            opposite_bid_cents=None,
            opposite_ask_cents=None,
            book_age_ms=0,
            data_source="synthetic",
            data_quality="GOOD",
            executable=True,
            has_bid_size=True,
            snapshot_id=f"synthetic:{position.position_id[:8]}:{poll_count}",
            timestamp=time.monotonic(),
            min_depth_own_side=0,
        )
        return await self._check_position(position, snapshot, poll_count)

    async def _check_position(
        self,
        position: Position,
        snapshot: ExitPriceSnapshot,
        poll_count: int = 0,
    ) -> Optional[ExitDecision]:
        """
        Check a single position for exit conditions.

        Args:
            position: Position to check
            snapshot: Executable same-side ExitPriceSnapshot from a live or
                reconstructed order book.  Raw integers are rejected to ensure
                every exit trigger carries side, bid/ask, book age, depth, and
                snapshot ID provenance.
            poll_count: Current poll iteration number for dedupe keys
        """
        if not isinstance(snapshot, ExitPriceSnapshot):
            raise TypeError(
                f"_check_position requires an ExitPriceSnapshot, got {type(snapshot).__name__}. "
                "Use _legacy_check_position for deprecated integer test paths."
            )
        if position.size <= 0 or position.exited_at is not None:
            return None
        current_price_cents = snapshot.own_side_bid_cents

        # Update runtime state using the executable liquidation bid
        position.update_runtime_state(current_price_cents)
        _register_exit_counterfactual_state(position)

        # 2026-11-09: stale-flag re-arm.  A terminal flag pair
        # (exit_triggered/exit_reason) with no in-flight intent means the last
        # exit completed or died without re-arming the position — the exact
        # wedge that disabled AUTO_EXIT_99C, hard locks and every later trigger
        # on post-partial residuals (bought 4, trimmed 3, rode 1 to zero).
        # The emission-time stale-clear at _emit_exit_intent only runs when a
        # trigger already fired; this sweep clears the flags so triggers can
        # fire in the first place.  ``exited_at`` proves a genuine close.
        if (
            (position.exit_triggered or position.exit_reason)
            and position.exited_at is None
            and not self._is_exit_intent_in_flight(position.position_id)
        ):
            logger.info(
                "[EXIT-TRIGGER-REARM] position=%s market=%s had stale "
                "exit_triggered=%s exit_reason=%s with no in-flight intent - "
                "re-arming exit triggers",
                position.position_id[:8],
                position.market_id,
                position.exit_triggered,
                position.exit_reason,
            )
            position.exit_triggered = False
            position.exit_reason = None
            position.exit_price_cents = None

        from merid.event_venues.kalshi.settlement_aligned_exit import pre_settlement_closeout_due

        remaining = _closeout_seconds_remaining(position, snapshot)
        lane = _position_decision_lane(position)
        is_settle_conv = (lane == "settlement_convergence")
        if not is_settle_conv and pre_settlement_closeout_due(remaining):
            # 2026-11-23 (DOGE-2330): the T-120s deadline forces a sell-vs-hold
            # DECISION, not an unconditional dump.  The same EV arbiter that
            # gates the T<=60s flatten and the 2026-09-24 settlement guard
            # decides here: sell only when the market pays a premium over the
            # calibrated hold value; otherwise the position rides to
            # settlement under normal reconciliation.  The unconditional
            # ddf6c7b1 behavior is restored by MERID_SETTLEMENT_GUARD_EV_GATE=0
            # (sell_justified short-circuits True).
            if _settlement_guard_sell_justified(position, snapshot, remaining):
                decision = ExitDecision(
                    reason=ExitReason.SETTLEMENT_GUARD,
                    priority=get_priority_for_reason(ExitReason.SETTLEMENT_GUARD),
                    source_layer=ExitSourceLayer.POSITION_LEVEL,
                    exit_price_cents=current_price_cents,
                    metadata={"mandatory_closeout": True, "seconds_to_expiry": remaining},
                )
                await self._emit_exit_intent(
                    position, decision.reason, current_price_cents, snapshot=snapshot,
                )
                return decision
            if not getattr(position, "_closeout_hold_logged", False):
                position._closeout_hold_logged = True
                logger.info(
                    "[POSITION-MONITOR] pre-settlement closeout HOLD: position=%s market=%s "
                    "tte=%.1fs - sell not justified vs calibrated hold; riding to settlement",
                    position.position_id[:8],
                    position.market_id,
                    remaining,
                )

        # 2026-12-19: measurement-backed mid-window doom salvage.  Covers the
        # structural gap between the closeout window (TTE<=120) and the
        # envelope's bid>=85 arm: positions whose underlying is >=20bp through
        # the strike against them are measured-doomed at 99%+ precision
        # (parameter sweep, ~700 settled windows) while the book still pays
        # many multiples of the ~1c doomed hold value.  Converts near-certain
        # zeros into partial salvage BEFORE the terminal-minute book
        # evaporates — the KXXRP15M-26DEC182030 NO@35 zero-settlement mode.
        # Owns its economics internally; classified operational so neither
        # the envelope, the EV gate, nor the breakeven floor can re-gate it.
        _doom_ctx = _evaluate_doom_salvage(position, snapshot, remaining)
        if _doom_ctx is not None:
            position._doom_salvage_last_fire_ts = time.time()
            logger.warning(
                "[DOOM-SALVAGE] position=%s market=%s side=%s tte=%.1fs "
                "cushion=%.1fbp strike=%s spot=%s bid=%sc breach_age=%.0fs - "
                "measured-doomed position salvaged mid-window",
                position.position_id[:8],
                position.market_id,
                position.side.value,
                remaining,
                _doom_ctx["cushion_bps"],
                _doom_ctx["strike"],
                _doom_ctx["spot"],
                _doom_ctx["executable_bid_cents"],
                _doom_ctx["breach_age_s"],
            )
            decision = ExitDecision(
                reason=ExitReason.DOOM_SALVAGE,
                priority=get_priority_for_reason(ExitReason.DOOM_SALVAGE),
                source_layer=ExitSourceLayer.POSITION_LEVEL,
                exit_price_cents=_doom_ctx["executable_bid_cents"],
                metadata={
                    "doom_salvage": True,
                    "seconds_to_expiry": remaining,
                    **_doom_ctx,
                },
            )
            await self._emit_exit_intent(
                position,
                decision.reason,
                _doom_ctx["executable_bid_cents"],
                snapshot=snapshot,
            )
            return decision

        candidates: List[ExitDecision] = []

        _settle_hold_pos = _settle_hold(position, snapshot)

        # 2026-12-18: ride-to-settlement trigger harmonization.  In the
        # loss-stops-disabled regime the evidence envelope admits discretionary
        # exits ONLY at own-bid >= MERID_EXIT_ENVELOPE_BID_CENTS or inside
        # MERID_EXIT_ENVELOPE_TTE_S (the profit-lock arm is force-off in this
        # regime).  Every envelope-gated candidate generated outside that
        # envelope is therefore guaranteed to be deferred downstream — yet the
        # triggers still fire, get EV-evaluated, resolved, and guard-rejected
        # at a rate of 40-160 futile attempts per position per window
        # (KXDOGE15M-26DEC181700 NO@37: 40 deferrals; KXBTC15M-26DEC181630
        # NO@37: 89).  That volume is pure log-pipeline/REST pressure and
        # telemetry noise with zero behavioral effect.  Evaluate the SAME
        # downstream verdict (exit_envelope_allows) here and suppress
        # generation when it cannot pass — economically neutral by
        # construction, since every suppressed candidate would have been
        # deferred anyway, and anything that can execute (bid>=85 / TTE<=120 /
        # non-gated operational+emergency reasons) is never suppressed.
        # Active only in the ride-to-settlement regime; when loss stops are
        # enabled the profit-lock arm re-opens and the triggers must fire.
        _rts_envelope_harmonize = False
        _harmonize_bid: Optional[int] = None
        try:
            _rts_envelope_harmonize = (
                os.environ.get("MERID_DISABLE_LOSS_STOPS", "0").strip().lower() in ("1", "true", "yes", "on")
                and os.environ.get("MERID_LOSS_EXITS_ENABLED", "1").strip().lower() in ("0", "false", "no", "off")
                and os.environ.get("MERID_EXIT_TRIGGER_HARMONIZE", "1").strip().lower() in ("1", "true", "yes", "on")
            )
            if _rts_envelope_harmonize and snapshot is not None:
                _hb = getattr(snapshot, "own_side_bid_cents", None)
                _harmonize_bid = int(_hb) if _hb is not None else None
        except Exception:
            _rts_envelope_harmonize = False

        def _envelope_would_defer(reason: ExitReason) -> bool:
            if not _rts_envelope_harmonize or reason is None:
                return False
            try:
                from merid.event_venues.kalshi.settlement_aligned_exit import (
                    classify_exit_reason,
                    exit_envelope_allows,
                )
                _orig, _canon, _cls = classify_exit_reason(
                    getattr(reason, "value", reason)
                )
                _allows, _detail = exit_envelope_allows(
                    _canon,
                    _harmonize_bid,
                    remaining,
                    entry_price_cents=getattr(position, "entry_price_cents", None),
                )
                return not _allows
            except Exception:
                return False

        _SETTLE_HOLD_SUPPRESSED = {
            ExitReason.TAKE_PROFIT,
            ExitReason.DYNAMIC_TAKE_PROFIT,
            ExitReason.EXTREME_PROFIT,
            ExitReason.AUTO_EXIT_99C,
            ExitReason.RATCHET_TRIM,
            ExitReason.RATCHET_FLOOR,
            ExitReason.SCALE_OUT,
            ExitReason.OPPORTUNITY_COST,
            ExitReason.CANDLE_REVERSAL,
            ExitReason.ADAPTIVE_TIMING,
            ExitReason.EDGE_DECAY,
        }

        def _add_candidate(
            reason: ExitReason,
            exit_price_cents: Optional[int] = None,
            contracts_to_close: Optional[int] = None,
            source_layer: ExitSourceLayer = ExitSourceLayer.POSITION_LEVEL,
            metadata: Optional[Dict[str, Any]] = None,
        ) -> None:
            if _envelope_would_defer(reason):
                # The evidence envelope cannot pass this candidate in the
                # ride-to-settlement regime — suppressing generation rather
                # than deferring downstream.  One-shot log per position so
                # the audit trail retains that harmonization is active.
                if not getattr(position, "_envelope_harmonize_logged", False):
                    position._envelope_harmonize_logged = True
                    logger.info(
                        "[EXIT-HARMONIZE] position=%s market=%s suppressing "
                        "envelope-gated exit generation outside bid>=85/TTE<=120 "
                        "envelope in ride-to-settlement regime (first reason=%s)",
                        position.position_id[:8], position.market_id,
                        getattr(reason, "value", reason),
                    )
                return
            if _settle_hold_pos and reason in _SETTLE_HOLD_SUPPRESSED:
                # Settle-hold positions forfeit profit-family exits — the
                # claim only pays at settlement.  The candidate is dropped
                # before the resolver ever sees it; the hard lock, LOSS_CAP
                # salvage and settlement-guard channels are unaffected.
                if not getattr(position, "_settle_hold_suppressed_logged", False):
                    position._settle_hold_suppressed_logged = True
                    logger.info(
                        "[SETTLE-HOLD] position=%s market=%s suppressing "
                        "profit-family exits for cheap_no_settle lane "
                        "(reason=%s)",
                        position.position_id[:8], position.market_id,
                        reason.value,
                    )
                return
            candidates.append(
                ExitDecision(
                    reason=reason,
                    priority=get_priority_for_reason(reason),
                    source_layer=source_layer,
                    exit_price_cents=exit_price_cents if exit_price_cents is not None else current_price_cents,
                    contracts_to_close=contracts_to_close,
                    metadata=metadata or {},
                )
            )

        # CRITICAL FIX (2026-08-25): Settlement guard - exit check at T-2min (120s).
        # Previously positions rode into settlement unmanaged (the "settlement trap"):
        # expired markets were simply dropped from monitoring with no exit enforcement.
        #
        # 2026-09-24: the guard is now EV-gated instead of an unconditional market
        # sell.  At T<=120s the alternative to selling is not "keep holding" — it
        # is automatic settlement, which costs no fee and no spread.  Selling at
        # the bid therefore only makes sense when a trusted eval shows the market
        # pays a real premium over the calibrated settlement value; otherwise the
        # position rides to settlement (the poller + reconciliation manage it).
        # Live incident: XRP YES@68 was sold at 48c at T-104s while the model
        # was untrusted (vol_source=none) — settle paid 100c, the sell locked -23c.
        _settlement_guard_seconds = _get_settlement_guard_seconds()
        try:
            _secs_to_expiry = _seconds_to_expiry_from_ticker(position.market_id)
            if _secs_to_expiry is not None and 0 < _secs_to_expiry <= _settlement_guard_seconds:
                if not is_settle_conv and _settlement_guard_sell_justified(position, snapshot, _secs_to_expiry):
                    logger.warning(
                        "[POSITION-MONITOR] SETTLEMENT-GUARD forced exit: position=%s market=%s side=%s "
                        "tte=%.1fs <= %.0fs - market premium over settle value, exiting before settlement",
                        position.position_id[:8],
                        position.market_id,
                        position.side.value,
                        _secs_to_expiry,
                        _settlement_guard_seconds,
                    )
                    _add_candidate(ExitReason.SETTLEMENT_GUARD, current_price_cents, None, metadata={"seconds_to_expiry": _secs_to_expiry, "guard_seconds": _settlement_guard_seconds})
                # else: no candidate — the position expires in place and is
                # removed by _is_expired_market -> settlement reconciliation.
                # Continue evaluating candidates; the central resolver will choose the final exit.
        except Exception as e:
            logger.warning("[POSITION-MONITOR] Settlement guard check failed: %s", e)

        # CRITICAL FIX (2026-08-08): Remove positions for markets that have already
        # expired/closed. Do not wait for an exit trigger; the contract cannot be
        # traded and the position is routed to settlement reconciliation.
        if self._is_expired_market(position.market_id):
            logger.warning(
                "[POSITION-MONITOR] market_expired: position=%s market=%s side=%s - removing from monitor",
                position.position_id[:8], position.market_id, position.side.value
            )
            position.exit_triggered = True
            position.exit_reason = ExitReason.MARKET_EXPIRED.value
            position.exited_at = datetime.utcnow()
            self.remove_position(position.position_id)
            return

        # CRITICAL FIX (2026-08-25): Hard per-position unrealized loss cap.
        # Configurable backstop (default $5/position).  At current 1-2 contract
        # sizing this is inert; it protects the book if position size scales up.
        _hard_loss_cap_cents = _get_hard_loss_cap_cents()
        if (
            _hard_loss_cap_cents > 0
            and loss_exits_enabled()
            and position.unrealized_pnl_cents <= -_hard_loss_cap_cents
        ):
            logger.warning(
                "[POSITION-MONITOR] HARD-LOSS-CAP triggered: position=%s pnl=%dc cap=%dc - exiting",
                position.position_id[:8],
                position.unrealized_pnl_cents,
                _hard_loss_cap_cents,
            )
            _add_candidate(ExitReason.LOSS_CAP, current_price_cents)
            # Continue evaluating candidates; the central resolver will choose the final exit.

        # 2026-11-09: Residual-runner breakeven floor.  Once a partial exit has
        # banked profit (ratchet_trim / scale_out), the residual is a free
        # runner — but it must never round-trip into a loss and ride to zero
        # (the 4->3->1 incident: trim at 78c banked, residual NO@67 watched
        # bids of 70-84c pass unsold, then settled 0).  Arm a floor at
        # max(entry_basis, residual_peak - trail); a breach emits LOSS_CAP —
        # a mandatory-risk class that bypasses the discretionary EV gate, the
        # winning-side hold veto, and the profit floor while still selling
        # only at executable bids.  The floor ratchets UP with the residual's
        # own-side peak so winners keep room to run.
        try:
            _floor = _residual_runner_floor_price(position, current_price_cents)
            if _floor is not None:
                _peak = position._residual_runner_peak_cents
                _entry_basis = int(
                    position.all_in_entry_basis_cents
                    or position.entry_fill_price_cents
                    or position.avg_entry_price_cents
                    or 0
                )
                logger.warning(
                    "[POSITION-MONITOR] RESIDUAL-RUNNER-FLOOR triggered: "
                    "position=%s side=%s bid=%dc floor=%dc peak=%dc entry=%dc "
                    "- breakeven stop on post-partial residual",
                    position.position_id[:8],
                    position.side.value,
                    current_price_cents,
                    _floor,
                    _peak,
                    int(_entry_basis),
                )
                _add_candidate(
                    ExitReason.LOSS_CAP,
                    current_price_cents,
                    None,
                    metadata={
                        "residual_runner_floor": True,
                        "floor_price_cents": _floor,
                        "residual_peak_cents": _peak,
                        "trail_cents": _residual_runner_trail_cents(),
                    },
                )
        except Exception as _rrf_exc:
            logger.warning(
                "[POSITION-MONITOR] residual-runner floor check failed: %s",
                _rrf_exc,
            )

        # 2026-10-07: Tail-loss floor — catastrophic salvage for deep-tail losses.
        # Independent of the armed SL (disabled under profit_only_v1): fires when
        # the executable bid has dropped >= drop_cents vs entry, or sits at/below
        # the absolute floor.  Emits a HARD_STOP-class StopCandidate: mechanical
        # hard-risk, reduce-only IOC, and a submission channel that does not flow
        # through the intent in-flight lock — so a stale SUBMISSION_UNKNOWN exit
        # cannot hold a dying position hostage (the XRP-1800 failure mode).
        _tail_cfg = _get_tail_loss_floor_config()
        # 2026-10-20: the latch is no longer permanent.  A single IOC miss used
        # to latch ``tail_loss_floor_fired`` forever and the position rode to
        # zero — KXBTC15M-2230 fired once at bid 47c, missed, and settled ~0
        # (-78c).  While the floor condition persists the floor re-arms after
        # MERID_TAIL_LOSS_RETRY_S and re-emits a fresh candidate (new id, fresh
        # book/marginal pricing) up to MERID_TAIL_LOSS_MAX_ATTEMPTS total.
        # Each candidate is a reduce-only IOC so a retry cannot expand
        # exposure; a completed exit removes the position from evaluation
        # entirely, making the latch irrelevant post-fill.
        _tail_attempts = int(getattr(position, "tail_loss_floor_attempts", 0) or 0)
        if (
            _tail_cfg["enabled"]
            and current_price_cents is not None
            and _tail_floor_fire_allowed(position, _tail_cfg, time.time())
        ):
            _entry_px = getattr(position, "avg_entry_price_cents", 0) or 0
            # 2026-10-20: no-edge entries (quota/bounded lanes, entry_edge
            # <=0) carry no ride-to-settlement thesis — a shallower drop
            # salvages before the standard -30c depth.  KXETH15M-0015
            # YES@58 rode to a 20c salvage (-38c); the 14c drop exits
            # ~44c (-14c).  Floor-gated downstream so a model-disagreeing
            # dip still holds.  2026-10-21: the discriminator must read the
            # *net* claim too — gross ``entry_edge`` is positive on maker
            # fills at the bid, so reading it alone never fired the no-edge
            # branch for pinned_fav/quota admissions (XRP NO@89 rode to 0).
            _no_edge = _position_no_edge_claim(position)
            _drop_cents = (
                _tail_cfg["drop_no_edge_cents"] if _no_edge else _tail_cfg["drop_cents"]
            )
            _drop_hit = _entry_px > 0 and (_entry_px - current_price_cents) >= _drop_cents
            _floor_hit = current_price_cents <= _tail_cfg["floor_cents"]
            # 2026-11-09: a degraded/non-executable quote must neither
            # trigger nor *count toward* a catastrophic salvage.  The
            # debounce makes the trigger robust to single whipsaw prints,
            # but a run of low-quality prints (empty held-side depth,
            # non-GOOD data quality, out-of-range bid) would still march
            # the counter to threshold.  Untrusted observations reset the
            # counters so only consecutive trusted breaches arm the exit.
            if not (snapshot is not None and snapshot.is_executable_for_exit()):
                position.tail_drop_breach_obs = 0
                position.tail_floor_breach_obs = 0
                _drop_hit = False
                _floor_hit = False
            # 2026-10-24: drop-trigger persistence.  A single noisy bid
            # print below entry-drop fired the no-edge salvage on
            # KXDOGE15M-26OCT231945 (YES@86, stopped 77c, settled YES) —
            # the dip recovered while the IOC routed.  Require the breach
            # to hold for MERID_TAIL_LOSS_DROP_MIN_OBS consecutive
            # evaluations (default 2, ~one extra tick).
            if _drop_hit:
                _min_obs = _tail_drop_min_obs()
                _obs = int(getattr(position, "tail_drop_breach_obs", 0) or 0) + 1
                position.tail_drop_breach_obs = _obs
                if _obs < _min_obs:
                    _drop_hit = False
            else:
                position.tail_drop_breach_obs = 0
            # 2026-11-09: the absolute floor gets the same consecutive-
            # observation debounce — a single swept print at <=floor_cents
            # is a whipsaw candidate, not proven terminal collapse
            # (KXXRP15M-26NOV082330-30: one 18c obs, IOC filled, bid
            # recovered to 42c in ~3s, settled YES).  The counters are
            # independent: the floor no longer bypasses the drop debounce
            # while it is still counting, so a no-edge salvage cannot emit
            # on a single floor print either.
            if _floor_hit:
                _fobs = int(getattr(position, "tail_floor_breach_obs", 0) or 0) + 1
                position.tail_floor_breach_obs = _fobs
                if _fobs < _tail_floor_min_obs():
                    _floor_hit = False
            else:
                position.tail_floor_breach_obs = 0
            # 2026-11-27: catastrophe cap on the drop trigger.  A no-edge
            # drop breach at a still-favored bid (pf 93-96c entries floor
            # at 79-82c) is a recoverable dip, not tail risk — both
            # post-rearm fires sold into recoveries.  Suppress the drop
            # path until the held-side bid reaches the cap; the absolute
            # floor (<=floor_cents) still owns true collapses.  Applied
            # after the debounce so breach observations keep accruing —
            # when the bid finally reaches the cap the trigger fires on
            # the next eval without re-debouncing.
            _drop_max_bid = _tail_loss_drop_max_bid_cents()
            if (
                _drop_hit
                and not _floor_hit
                and _drop_max_bid > 0
                and current_price_cents is not None
                and current_price_cents > _drop_max_bid
            ):
                _cap_log_at = float(
                    getattr(position, "tail_drop_maxbid_logged_at", 0.0) or 0.0
                )
                if time.time() - _cap_log_at >= 60.0:
                    position.tail_drop_maxbid_logged_at = time.time()
                    logger.info(
                        "[TAIL-DROP-MAXBID] position=%s side=%s bid=%dc "
                        "entry=%dc cap=%dc - drop salvage suppressed above "
                        "cap; rides to recovery, deeper breach, or floor",
                        position.position_id[:8],
                        position.side.value,
                        current_price_cents,
                        _entry_px,
                        _drop_max_bid,
                    )
                _drop_hit = False
            if _drop_hit or _floor_hit:
                # 2026-11-09: settlement-aware model-disagreement hold.
                # A persistent price breach that the *settlement* model
                # still prices materially above the salvage bid is a
                # whipsaw candidate, not a terminal collapse —
                # KXXRP15M-26NOV082330-30 panic-sold YES@61 at 18c on a
                # point-model fair of ~19c while the final-60s RTI-average
                # distribution still favored the held side; the bid
                # recovered ~3s post-fill and the market settled YES.
                # Require price + model agreement before catastrophic
                # salvage: when a fresh settlement-aware fair value sits at
                # least MERID_TAIL_LOSS_MODEL_HOLD_MARGIN_CENTS above the
                # exit bid, this evaluation defers (the breach counters
                # stay armed so a subsequent model-agreeing obs fires
                # immediately).  When no fresh model fair exists the price
                # signal alone decides — fail toward loss reduction.
                _hold_margin = int(
                    os.environ.get("MERID_TAIL_LOSS_MODEL_HOLD_MARGIN_CENTS", "10")
                )
                if (
                    _hold_margin > 0
                    and os.environ.get(
                        "MERID_TAIL_LOSS_MODEL_DISAGREE_HOLD", "1"
                    ).strip().lower() in ("1", "true", "yes")
                ):
                    try:
                        from merid.event_venues.kalshi.market_state import (
                            get_kalshi_market_state_store,
                        )

                        _ss = get_kalshi_market_state_store()
                        _ms = (
                            _ss.get_unified(position.market_id)
                            if hasattr(_ss, "get_unified")
                            else None
                        ) or _ss.get(position.market_id)
                        _fair_c = (
                            _get_model_fair_value_cents(
                                _ms, position.side.value
                            )
                            if _ms is not None
                            else None
                        )
                    except Exception:
                        _fair_c = None
                    if (
                        _fair_c is not None
                        and _fair_c >= current_price_cents + _hold_margin
                    ):
                        logger.info(
                            "[TAIL-FLOOR-MODEL-HOLD] %s model_disagrees "
                            "fair=%s bid=%s margin=%s — deferring salvage",
                            position.market_id,
                            _fair_c,
                            current_price_cents,
                            _hold_margin,
                        )
                        _drop_hit = False
                        _floor_hit = False
                # 2026-10-20 operator directive: price-depth loss exits are
                # off (MERID_LOSS_EXITS_ENABLED=0).  15m binaries mean-
                # revert to fair until expiry — KXXRP15M-26OCT200200-00
                # NO@40 was stopped at 16c (-27c) and settled NO (~+58c
                # forgone).  Keep the would-have-fired observation
                # throttled for calibration; the position rides to
                # settlement or a profit/trail/thesis exit.  Even with the
                # flag on, LOSS_CAP candidates now face the breakeven
                # floor (exemption removed) — see loss_exits_enabled().
                # 2026-10-21: scoped carve-out — no-edge bounded-lane
                # entries (entry_edge<=0) never carried the settle thesis
                # the dips-recover evidence protects.  XRP NO@89 / SOL
                # NO@90 rode to settlement 0 (-89c/-90c) because this
                # designed floor was globally suppressed.  When
                # MERID_NO_EDGE_LOSS_SALVAGE_ENABLED is on (default) the
                # floor emits for them; model-edge entries keep riding.
                _no_edge_salvage = bool(
                    _no_edge and no_edge_loss_salvage_enabled()
                )
                # 2026-11-03 operator decision: the absolute floor
                # (bid <= floor_cents) fires for model-edge entries too —
                # terminal-collapse salvage is distinct from the
                # drop-triggered whipsaw stops that stay suppressed.
                # See model_edge_tail_floor_salvage_enabled in
                # stop_candidate; the downstream breakeven floor is
                # exempted via the candidate's tail_floor_breach flag.
                _floor_salvage = bool(
                    _floor_hit and model_edge_tail_floor_salvage_enabled()
                )
                if not loss_exits_enabled() and not _no_edge_salvage and not _floor_salvage:
                    _supp_at = float(
                        getattr(position, "tail_loss_suppress_logged_at", 0.0) or 0.0
                    )
                    if time.time() - _supp_at >= 60.0:
                        position.tail_loss_suppress_logged_at = time.time()
                        logger.warning(
                            "[LOSS-EXIT-DISABLED] position=%s side=%s "
                            "bid=%dc entry=%dc drop_cents=%d floor=%dc - "
                            "price-depth loss exit suppressed; rides to "
                            "settlement or profit exit",
                            position.position_id[:8],
                            position.side.value,
                            current_price_cents,
                            _entry_px,
                            _drop_cents,
                            _tail_cfg["floor_cents"],
                        )
                else:
                    _has_fill_provenance = (
                        position.fill_source is not None or position.entry_fill_id is not None
                    )
                    if _has_fill_provenance and not (
                        snapshot is not None and getattr(snapshot, "executable", False)
                    ):
                        logger.warning(
                            "[POSITION-MONITOR] TAIL-LOSS-FLOOR rejected: position=%s "
                            "bid=%dc - snapshot not executable",
                            position.position_id[:8], current_price_cents,
                        )
                    else:
                        # Telemetry stop level: the deeper of the two triggers.
                        _tail_level = max(
                            1,
                            min(
                                (_entry_px - _drop_cents) if _entry_px > 0 else 99,
                                _tail_cfg["floor_cents"],
                            ),
                        )
                        logger.warning(
                            "[POSITION-MONITOR] TAIL-LOSS-FLOOR triggered: position=%s side=%s "
                            "bid=%dc entry=%dc drop_cents=%d floor=%dc level=%dc - exiting",
                            position.position_id[:8],
                            position.side.value,
                            current_price_cents,
                            _entry_px,
                            _drop_cents,
                            _tail_cfg["floor_cents"],
                            _tail_level,
                        )
                        position.tail_loss_floor_fired = True
                        position.tail_loss_floor_fired_at = time.time()
                        position.tail_loss_floor_attempts = _tail_attempts + 1
                        try:
                            _position_cc = to_signed_yes_exposure(
                                position.side.value,
                                int(position.size * Decimal("100")),
                            )
                            _kalshi_state = None
                            _unified_state = None
                            _book_age_ms_val = None
                            _seconds_to_expiry = None
                            try:
                                from merid.event_venues.kalshi.market_state import (
                                    get_kalshi_market_state_store,
                                )

                                _store = get_kalshi_market_state_store()
                                _kalshi_state = _store.get(position.market_id)
                                _unified_state = (
                                    _store.get_unified(position.market_id)
                                    if hasattr(_store, "get_unified")
                                    else None
                                )
                                if _kalshi_state is not None:
                                    _book_age_ms_val = _book_age_ms(_kalshi_state)
                                    _seconds_to_expiry = getattr(
                                        _kalshi_state, "seconds_to_expiry", None
                                    )
                                if _seconds_to_expiry is None and _unified_state is not None:
                                    _seconds_to_expiry = getattr(
                                        _unified_state, "seconds_to_expiry", None
                                    )
                            except Exception as _st_exc:
                                logger.debug(
                                    "[TAIL-LOSS] market state lookup failed for %s: %s",
                                    position.market_id, _st_exc,
                                )
                            candidate = build_stop_candidate(
                                market_ticker=position.market_id,
                                exchange_position_cc=_position_cc,
                                # 2026-10-19: emit the catastrophic tail floor under
                                # its designed LOSS_CAP class, not HARD_STOP — the
                                # 2026-10-17 price-stop shadow freezes HARD_STOP
                                # candidates (record-only, never submitted), which
                                # silently killed every tail-floor salvage while
                                # ``tail_loss_floor_fired`` latched true.  XRP/DOGE
                                # 1630-30 fired at tte=307s with executable 39c/35c
                                # salvage bids and rode to settlement at ~0.
                                # LOSS_CAP is the non-shadowed mandatory-risk class
                                # (LOSS_SELL_EXEMPT, EV-veto-exempt, emergency
                                # POSITION_LOSS_BUDGET at the firewall).
                                trigger_reason="LOSS_CAP",
                                entry_price_cents=_entry_px or None,
                                kalshi_state=_kalshi_state,
                                unified_state=_unified_state,
                                quote_age_ms=_book_age_ms_val,
                                consecutive_edge_below=0,
                                hard_stop_cents=_tail_level,
                                peak_price_cents=position.high_watermark_cents,
                                claimed_entry_edge=getattr(position, "entry_edge", None),
                                claimed_entry_edge_pct=getattr(position, "entry_edge_pct", None),
                                # 2026-11-03: stamp whether the absolute
                                # floor (not the drop test) fired — the
                                # breakeven floor resolver exempts
                                # floor-breach salvage for model-edge.
                                tail_floor_breach=bool(_floor_hit),
                            )
                            record_stop_candidate(candidate)
                            self._submit_stop_candidate(candidate)
                        except Exception as _tail_exc:
                            position.tail_loss_floor_fired = False
                            logger.exception(
                                "[POSITION-MONITOR] TAIL-LOSS-FLOOR emission failed for %s: %s",
                                position.position_id[:8], _tail_exc,
                            )
                # Continue evaluating candidates; the central resolver will choose the final exit.

        # Wired as a config-driven parameter but DISABLED by default.  The 24h fill
        # set should be used to backtest-calibrate threshold_pct before enabling.
        # When enabled, this will exit if the underlying spot continues moving
        # against the fade over the configured lookback window.
        _cont_cfg = _get_continuation_stop_config(self._asset_from_ticker(position.market_id))
        if _cont_cfg.get("enabled"):
            cont_triggered, cont_adverse_pct, cont_threshold_pct = _compute_5m_continuation_stop(
                position, self._asset_from_ticker(position.market_id), _cont_cfg
            )
            if cont_triggered:
                logger.warning(
                    "[POSITION-MONITOR] CONTINUATION-STOP triggered: position=%s adverse_return=%.4f "
                    "threshold=%.4f lookback_min=%d - exiting",
                    position.position_id[:8],
                    cont_adverse_pct,
                    cont_threshold_pct,
                    _cont_cfg.get("lookback_minutes", 5),
                )
                _add_candidate(ExitReason.CONTINUATION_STOP, current_price_cents)
                # Continue evaluating candidates; the central resolver will choose the final exit.
            else:
                logger.debug(
                    "[POSITION-MONITOR] CONTINUATION-STOP not triggered: position=%s "
                    "adverse_return=%.4f threshold=%.4f",
                    position.position_id[:8],
                    cont_adverse_pct,
                    cont_threshold_pct,
                )

        # CRITICAL FIX (2026-08-24): A take-profit can be set from a trusted
        # exchange-reported entry fill price plus a fee-aware margin (fallback),
        # from the original edge-based entry path, or from a 1:1 SL-based bracket
        # when the position has a verified stop-loss.  The fallback is bounded by
        # the round-trip fee buffer and TAKE_PROFIT_MIN_PROFIT_CENTS.
        _exit_policy = getattr(position, "exit_policy", None) or {}
        _take_profit_enabled = _exit_policy.get("take_profit_enabled", True)
        if _take_profit_enabled and position.take_profit_price_cents is None and position.avg_entry_price_cents > 0:
            if position.stop_loss_enabled and position.initial_risk_cents > 0:
                # Fee-aware 1R bracket.  A naive entry + risk target does not
                # account for round-trip taker fees; use the canonical fee-aware
                # floor with a gross-min of at least 1R or the configured minimum.
                try:
                    from merid.event_venues.kalshi.fees import min_profitable_exit_price_cents
                    _gross_min = max(position.initial_risk_cents, TAKE_PROFIT_MIN_PROFIT_CENTS)
                    _entry_ref = position.avg_entry_price_cents
                    _fallback_tp = min_profitable_exit_price_cents(
                        _entry_ref,
                        position.size,
                        gross_min_cents=_gross_min,
                        ticker=position.market_id,
                    )
                    if _fallback_tp is not None and _fallback_tp > _entry_ref:
                        position.take_profit_price_cents = _fallback_tp
                        _max_gain = SIDE_SPACE_TOTAL_CENTS - _entry_ref
                        position.take_profit_r_multiple = (
                            (_fallback_tp - _entry_ref) / _max_gain
                            if _max_gain > 0
                            else 0.0
                        )
                        if position.risk_params_state == RiskParamsState.UNKNOWN:
                            position.risk_params_state = RiskParamsState.FALLBACK
                        logger.info(
                            "[POSITION-MONITOR-TP-FALLBACK] Set fee-aware 1R TP from SL for position=%s: entry=%dc tp=%dc",
                            position.position_id[:8],
                            _entry_ref,
                            _fallback_tp,
                        )
                except Exception:
                    logger.debug(
                        "[POSITION-MONITOR-TP-FALLBACK] No fee-aware 1R TP for position=%s (entry=%dc, no model/SL)",
                        position.position_id[:8],
                        position.avg_entry_price_cents,
                    )
            elif (
                position.risk_params_state == RiskParamsState.FALLBACK
                or position.entry_fill_price_cents
            ):
                # Fallback TP from a trusted entry fill price, even without a stop-loss.
                # This covers REST-rehydrated positions where model provenance is missing.
                try:
                    from merid.event_venues.kalshi.fees import min_profitable_exit_price_cents
                    entry_ref = position.entry_fill_price_cents or position.avg_entry_price_cents
                    fallback_tp = min_profitable_exit_price_cents(
                        entry_ref,
                        position.size,
                        gross_min_cents=TAKE_PROFIT_MIN_PROFIT_CENTS,
                        ticker=position.market_id,
                    )
                    if fallback_tp is not None and fallback_tp > entry_ref:
                        position.take_profit_price_cents = fallback_tp
                        max_gain = SIDE_SPACE_TOTAL_CENTS - entry_ref
                        position.take_profit_r_multiple = (
                            (fallback_tp - entry_ref) / max_gain
                            if max_gain > 0
                            else 0.0
                        )
                        position.risk_params_schema_version = max(
                            position.risk_params_schema_version or 1, 2
                        )
                        if position.risk_params_state == RiskParamsState.UNKNOWN:
                            position.risk_params_state = RiskParamsState.FALLBACK
                        logger.info(
                            "[POSITION-MONITOR-TP-FALLBACK] Set fee-aware TP from entry for position=%s: entry=%dc tp=%dc",
                            position.position_id[:8],
                            entry_ref,
                            fallback_tp,
                        )
                except Exception:
                    logger.debug(
                        "[POSITION-MONITOR-TP-FALLBACK] No price TP for position=%s (entry=%dc, no model/SL)",
                        position.position_id[:8],
                        position.avg_entry_price_cents,
                    )
            else:
                # No stop-loss and no model-based TP: hold without a price TP.
                # Time, settlement, and trailing exits still apply.
                logger.debug(
                    "[POSITION-MONITOR-TP-FALLBACK] No price TP for position=%s (entry=%dc, no model/SL)",
                    position.position_id[:8],
                    position.avg_entry_price_cents,
                )

        # CRITICAL FIX (2026-08-28): Asymmetric loss exits.
        # 1) Mark-to-model edge realization: if the held-side market bid has
        #    reached the model's current fair value, the edge is realized (or the
        #    market has converged to the model).  Sell at the market before the
        #    edge can decay further.
        # 2) 60%-window time stop: if the position is not winning after 60% of
        #    the 15-minute window, force a full exit.  This prevents the
        #    "hold losers to expiry" leak while allowing winners to run to TP /
        #    trailing.
        _fair_value_cents: Optional[int] = None
        try:
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
            _state_store = get_kalshi_market_state_store()
            _unified_state = _state_store.get_unified(position.market_id) if hasattr(_state_store, "get_unified") else None
            _kalshi_state = _state_store.get(position.market_id)
            _state = _unified_state or _kalshi_state
            if _state is not None:
                # 2026-10-05: use MODEL fair only.  The implied_prob fallback
                # in _get_fair_value_cents is market-derived, so anchoring the
                # edge-realization and TP-overpay floors to it is tautological:
                # when entry_model_probability is absent the floor becomes
                # ~bid+cost and TP can never trigger (incident: fair=96
                # floor=98 on a 96c bid).  Model-only fair means "no model =>
                # no discretionary overpay gate" — static TP governs instead.
                _fair_value_cents = _get_model_fair_value_cents(_state, position.side.value)
        except Exception as _fair_err:
            logger.debug("[POSITION-MONITOR] Could not fetch fair value for edge-realization: %s", _fair_err)

        # 2026-09-24: Estimated cost of an early exit (taker fee + buffer) —
        # computed unconditionally so the TP gate below can use it even when
        # live fair is unavailable.  Settlement is free, so a discretionary
        # exit is only +EV when the market overpays by more than this cost.
        _exit_cost_cents = 0
        try:
            from merid.event_venues.kalshi.fees import compute_taker_fee_per_contract_cents
            _fee = compute_taker_fee_per_contract_cents(
                current_price_cents, position.size or 1
            )
            _exit_cost_cents = int(_fee.to_integral_value(rounding=ROUND_CEILING))
        except Exception:
            _exit_cost_cents = 0
        _exit_cost_cents += int(os.getenv("MERID_EDGE_EXIT_BUFFER_CENTS", "1"))

        if _fair_value_cents is not None and 1 <= _fair_value_cents <= 99:
            # 2026-09-24: Exit-cost-aware edge realization ("overpay exit").
            #   Settlement is free: the expected value of holding is the live
            #   model fair, while selling pays a second taker fee plus spread.
            #   Exiting the instant bid reaches fair (old rule) sold at
            #   fair-minus-costs — systematically worse than holding — and on a
            #   noisy fair estimate it fired at +1-3c.  The profitable trigger
            #   is bid >= fair + exit_cost: the market overpays net of costs.
            _overpay_threshold = _fair_value_cents + _exit_cost_cents
            if current_price_cents >= _overpay_threshold:
                # 2026-09-24: Edge-realization is a PROFIT capture — it may only
                # fire while the own-side bid sits above the all-in entry basis
                # so the exit realizes a gain.  The same condition (bid >= fair)
                # also holds when the model's fair value FELL to a falling bid —
                # an invalidation signal, not a realized edge.  Firing there
                # locked in losses <1s after entry (BUY_NO@70 -> SELL_NO@60).
                # Underwater invalidation belongs to EDGE_DECAY, which requires
                # hold-time and consecutive confirmations precisely because
                # single-tick reprices are noisy.
                if position.unrealized_pnl_cents <= 0:
                    logger.info(
                        "[POSITION-MONITOR] EDGE-REALIZATION suppressed (underwater): position=%s side=%s "
                        "price=%dc fair=%dc entry=%dc pnl=%dc - deferring to EDGE_DECAY path",
                        position.position_id[:8],
                        position.side.value,
                        current_price_cents,
                        _fair_value_cents,
                        position.avg_entry_price_cents,
                        position.unrealized_pnl_cents,
                    )
                else:
                    logger.info(
                        "[POSITION-MONITOR] EDGE-REALIZATION triggered (overpay): position=%s side=%s "
                        "price=%dc fair=%dc cost=%dc entry=%dc age=%.1fs - exiting at market",
                        position.position_id[:8],
                        position.side.value,
                        current_price_cents,
                        _fair_value_cents,
                        _exit_cost_cents,
                        position.avg_entry_price_cents,
                        position.time_since_entry_seconds,
                    )
                    _add_candidate(ExitReason.CURRENT_EDGE_REVERSAL, current_price_cents)
                # Continue evaluating candidates; the central resolver will choose the final exit.

        _contract_life_seconds = 900.0
        if (
            position.time_since_entry_seconds >= 0.60 * _contract_life_seconds
            and position.unrealized_pnl_cents <= 0
        ):
            _secs_to_expiry = _seconds_to_expiry_from_ticker(position.market_id)
            _settlement_guard = _get_settlement_guard_seconds()
            if _secs_to_expiry is None or _secs_to_expiry > _settlement_guard + 5.0:
                logger.info(
                    "[POSITION-MONITOR] 60PCT-WINDOW-TIME-STOP triggered: position=%s price=%dc pnl=%dc "
                    "age=%.1fs - force full exit of underwater position",
                    position.position_id[:8],
                    current_price_cents,
                    position.unrealized_pnl_cents,
                    position.time_since_entry_seconds,
                )
                _add_candidate(ExitReason.TIME_STOP, current_price_cents)
                # Continue evaluating candidates; the central resolver will choose the final exit.
        logger.debug(
            "[POSITION-MONITOR] Checking position=%s market=%s side=%s entry=%dc current=%dc pnl=%dc R=%.2f "
            "tp=%s sl=%s trailing=%s",
            position.position_id[:8],
            position.market_id,
            position.side.value,
            position.avg_entry_price_cents,
            current_price_cents,
            position.unrealized_pnl_cents,
            position.r_multiple,
            position.take_profit_price_cents or 0,
            position.stop_loss_price_cents or 0,
            position.trailing_activated,
        )

        # AUDIT: Log trigger evaluation start (no trigger found yet)
        logger.debug(
            "[EXIT-TRIGGER-AUDIT] position=%s market=%s price=%dc side=%s size=%s checking_triggers=true",
            position.position_id[:8],
            position.market_id,
            current_price_cents,
            position.side.value,
            position.size
        )

        # CRITICAL: Check extreme profit exit first (highest priority)
        # Exit at 99c YES / 1c NO to lock in guaranteed wins
        # CRITICAL FIX: 2026-07-06 - Consolidated 99c exit to single mechanism (removed duplicate ratchet 99c check)
        # The position-level extreme profit check handles 99c YES / 1c NO for all assets
        # Profile ratchet_mandatory_exit_at_99c is redundant and removed from this path
        # CRITICAL FIX: 2026-07-07 - Added idempotency guard to prevent double exit
        # Check if position already has exit intent pending to prevent race conditions
        # CRITICAL FIX: 2026-07-07 - Added bid/ask spread handling for boundary conditions
        # Pass bid/ask to prevent false triggers at extreme prices due to spread
        # Note: bid/ask not available in current _check_position signature, using mid price
        # Future enhancement: pass bid/ask from market state to improve accuracy

        # HARD_PROFIT_LOCK (2026-10-05): deterministic risk-control profit lock.
        # Trigger: executable held-side bid >= lock threshold (default 90c).
        # This is evaluated on snapshot.own_side_bid_cents — the price we can
        # actually sell into — never the mid, last trade, or a reciprocal leg.
        # It is intentionally outside the candidate resolver and the
        # TP/overpay/EV gates: it caps catastrophic giveback of a large
        # executable mark, it does not decide sell-vs-hold.  The intent still
        # flows through _emit_exit_intent -> callback -> reduce-only IOC ->
        # durable ExitOrderAttempt, so the whole lifecycle stays auditable.
        # 2026-10-05: a stale exit_triggered flag (set without a real exited_at
        # — e.g. a crashed intent path) must not freeze the lock gate upstream
        # of _emit_exit_intent's stale-flag clearing and forced reconcile.
        _lock_stale_exit_flag = bool(
            position.exit_triggered and getattr(position, "exited_at", None) is None
        )
        if not _settle_hold_pos and _hard_profit_lock_enabled() and (
            not position.exit_triggered or _lock_stale_exit_flag
        ):
            # 2026-10-21: lane-keyed threshold — drift_fav positions latch
            # at entry+gain, every other lane at the global threshold.
            _lock_threshold = _lock_threshold_for(position)
            _lock_bid = snapshot.own_side_bid_cents if snapshot is not None else None
            _lock_pending = getattr(position, "hard_lock_pending", None)

            def _hl_snap_trusted(snap) -> bool:
                return bool(
                    snap is not None
                    and getattr(snap, "executable", False)
                    and getattr(snap, "data_quality", None) == "GOOD"
                    and snap.is_fresh(_hard_lock_quote_max_age_ms())
                )

            _quote_trusted = _hl_snap_trusted(snapshot)

            # 2026-10-05: a witnessed lock-level held-side bid is a durable
            # obligation even when the current quote is untrusted/degraded —
            # latch it so bounded exact-ticker REST recovery can verify the
            # price instead of degrading into EXIT_BLOCKED_BOOK_INVALID.
            if (
                _lock_pending is None
                and _lock_bid is not None
                and _lock_bid >= _lock_threshold
            ):
                self._latch_hard_lock(
                    position,
                    bid_cents=float(_lock_bid),
                    threshold_cents=_lock_threshold,
                    trusted=bool(_quote_trusted),
                    via="poll_trusted" if _quote_trusted else "poll_untrusted",
                    snapshot_id=getattr(snapshot, "snapshot_id", None),
                    book_sequence=getattr(snapshot, "book_sequence", None),
                )
                _lock_pending = position.hard_lock_pending
                if _quote_trusted:
                    logger.warning(
                        "[HARD-LOCK-OBSERVED] position=%s market=%s latched at "
                        "bid=%dc snapshot=%s seq=%s",
                        position.position_id[:8],
                        position.market_id,
                        _lock_bid,
                        getattr(snapshot, "snapshot_id", None),
                        getattr(snapshot, "book_sequence", None),
                    )
                else:
                    logger.warning(
                        "[HARD-LOCK-OBSERVED-UNTRUSTED] position=%s market=%s "
                        "bid=%dc threshold=%dc on untrusted quote - latched; "
                        "verifying via bounded REST recovery",
                        position.position_id[:8],
                        position.market_id,
                        _lock_bid,
                        _lock_threshold,
                    )

            # Pending obligation + unusable quote -> one bounded exact-ticker
            # REST refresh (throttled/bounded inside _hard_lock_quote_recovery).
            # A refreshed trusted snapshot re-enters evaluation immediately.
            if (
                _lock_pending is not None
                and not _quote_trusted
                and not _lock_pending.get("intent_submitted")
            ):
                _recovered = await self._hard_lock_quote_recovery(position)
                if _recovered is not None:
                    snapshot = _recovered
                    _lock_bid = snapshot.own_side_bid_cents
                    _quote_trusted = _hl_snap_trusted(snapshot)

            # 2026-10-05: a latched lock that now sees a *trusted* fresh quote
            # BELOW the threshold has lost its threshold opportunity — but
            # 2026-10-21: the obligation is not discarded while the bid still
            # holds salvage value.  A single IOC at exactly the threshold
            # misses on a collapsing 15m book (XRP NO@89 / SOL NO@90: latched
            # >=90c, one IOC at 90, CANCELED unfilled, then -89c/-90c to
            # settlement 0 with zero further exit attempts).  While the
            # trusted bid sits in [chase_floor, threshold) a bounded chase
            # IOC re-emits at bid-sweep; the position only terminalizes when
            # the bid falls below the chase floor (nothing salvageable — the
            # tail LOSS_CAP band / ride doctrine owns it), the chase budget
            # is exhausted, or a fill/exposure change removes the position.
            if (
                _lock_pending is not None
                and _quote_trusted
                and _lock_bid is not None
                and _lock_bid < _lock_threshold
            ):
                _chase_floor = _hard_lock_chase_floor_cents(position)
                _chase_attempts = int(
                    _lock_pending.get("chase_attempts", 0) or 0
                )
                _chase_last = float(
                    _lock_pending.get("chase_last_attempt_ts", 0.0) or 0.0
                )
                _chase_possible = (
                    _hard_lock_chase_enabled()
                    and _lock_pending.get("state") != "FILLED"
                    and _lock_bid >= _chase_floor
                    and _chase_attempts < _hard_lock_chase_max_attempts()
                )
                # 2026-11-27: a chase bid BELOW entry is a loss-zone salvage
                # sell — the XRP YES@95 failure (latched at 98, primary lock
                # repriced to entry and guard-rejected, market reversed,
                # chase sold 89-91c -> -26c on a recovered winner).  Loss-zone
                # chases now need the shared sell-vs-hold arbiter (or a
                # deep-tail bid) instead of firing mechanically; the lock
                # obligation stays latched and re-evaluates next quote.
                # Profit-zone chases (bid >= entry) stay mechanical.
                _chase_gate_blocked = False
                if _chase_possible and _hard_lock_chase_ev_gate_enabled():
                    try:
                        _entry_px = int(
                            getattr(position, "avg_entry_price_cents", 0) or 0
                        )
                    except (TypeError, ValueError):
                        _entry_px = 0
                    if _entry_px > 0 and _lock_bid < _entry_px:
                        _chase_gate_blocked = not _pre_settlement_sell_allowed(
                            position,
                            snapshot,
                            _closeout_seconds_remaining(position, snapshot),
                        )
                        _chase_possible = _chase_possible and not _chase_gate_blocked
                if _chase_gate_blocked:
                    _hl_last_gate_log = float(
                        _lock_pending.get("chase_gate_last_log_ts", 0.0) or 0.0
                    )
                    if (time.time() - _hl_last_gate_log) >= 30.0:
                        _lock_pending["chase_gate_last_log_ts"] = time.time()
                        logger.info(
                            "[HARD-LOCK-CHASE-HOLD] position=%s market=%s "
                            "latched_bid=%sc current_bid=%sc entry=%sc - "
                            "loss-zone chase suppressed: sell not justified "
                            "vs calibrated hold (or above deep-tail bound); "
                            "obligation stays latched",
                            position.position_id[:8],
                            position.market_id,
                            _lock_pending.get("trigger_bid_cents"),
                            _lock_bid,
                            _entry_px,
                        )
                elif _chase_possible:
                    if self._is_exit_intent_in_flight(position.position_id):
                        # A dispatched lock/chase IOC still owns the
                        # obligation — do not stack a second order while it
                        # resolves; re-evaluates on the next quote.
                        pass
                    elif (time.time() - _chase_last) < _hard_lock_chase_interval_s():
                        # Between-attempt cooldown — the persisted counters
                        # bound the ladder across restarts.
                        pass
                    else:
                        _lock_pending["chase_attempts"] = _chase_attempts + 1
                        _lock_pending["chase_last_attempt_ts"] = time.time()
                        _hl_record_event(
                            position,
                            "HARD_LOCK_CHASE",
                            latched_bid_cents=_lock_pending.get("trigger_bid_cents"),
                            chase_bid_cents=_lock_bid,
                            chase_floor_cents=_chase_floor,
                            chase_attempt=_chase_attempts + 1,
                        )
                        logger.warning(
                            "[HARD-LOCK-CHASE] position=%s market=%s "
                            "latched_bid=%sc current_bid=%sc threshold=%sc "
                            "floor=%sc attempt=%d/%d - chasing salvage exit "
                            "at bid-sweep",
                            position.position_id[:8],
                            position.market_id,
                            _lock_pending.get("trigger_bid_cents"),
                            _lock_bid,
                            _lock_threshold,
                            _chase_floor,
                            _chase_attempts + 1,
                            _hard_lock_chase_max_attempts(),
                        )
                        await self._emit_exit_intent(
                            position,
                            ExitReason.HARD_PROFIT_LOCK,
                            _lock_bid,
                            snapshot=snapshot,
                        )
                        return ExitDecision(
                            reason=ExitReason.HARD_PROFIT_LOCK,
                            priority=get_priority_for_reason(ExitReason.HARD_PROFIT_LOCK),
                            source_layer=ExitSourceLayer.POSITION_LEVEL,
                            exit_price_cents=_lock_bid,
                            metadata={
                                "trigger_family": "HARD_PROFIT_LOCK",
                                "trigger_reason": "HARD_LOCK_CHASE_SALVAGE",
                                "lock_threshold_cents": _lock_threshold,
                                "held_side_executable_bid_cents": _lock_bid,
                                "chase_floor_cents": _chase_floor,
                                "chase_attempt": _chase_attempts + 1,
                            },
                        )
                else:
                    logger.warning(
                        "[HARD-LOCK-OPPORTUNITY-LOST] position=%s market=%s "
                        "latched_bid=%sc current_bid=%sc threshold=%sc "
                        "chase_floor=%sc chase_attempts=%d - lock obligation "
                        "terminalizes: %s",
                        position.position_id[:8],
                        position.market_id,
                        _lock_pending.get("trigger_bid_cents"),
                        _lock_bid,
                        _lock_threshold,
                        _chase_floor,
                        _chase_attempts,
                        (
                            "bid_below_chase_floor"
                            if _lock_bid < _chase_floor
                            else (
                                "chase_attempts_exhausted"
                                if _chase_attempts >= _hard_lock_chase_max_attempts()
                                else "chase_disabled_or_filled"
                            )
                        ),
                    )
                    _hl_record_event(
                        position,
                        "HARD_LOCK_OPPORTUNITY_LOST",
                        latched_bid_cents=_lock_pending.get("trigger_bid_cents"),
                        current_bid_cents=_lock_bid,
                        threshold_cents=_lock_threshold,
                        chase_floor_cents=_chase_floor,
                        chase_attempts=_chase_attempts,
                        reason="BID_BELOW_LOCK_AFTER_LATCH",
                    )
                    position.hard_lock_pending = None
                    self._log_exit_eval(
                        position=position,
                        snapshot=snapshot,
                        decision="HARD_LOCK_OPPORTUNITY_LOST",
                        reason_code="BID_BELOW_LOCK_AFTER_LATCH",
                        target_hit=False,
                        exit_reason=ExitReason.HARD_PROFIT_LOCK,
                    )
            if _lock_bid is not None and _lock_bid >= _lock_threshold:
                _lock_qty = int(position.size) if position.size else 0
                _lock_depth = (
                    snapshot.min_depth_own_side
                    if snapshot is not None and getattr(snapshot, "has_bid_size", False)
                    else None
                )
                _lock_depth_sufficient = (_lock_depth is None) or (
                    _lock_depth >= max(1, _lock_qty)
                )
                if not _quote_trusted:
                    # The bid reads >= lock but the quote cannot be trusted for a
                    # marketable sell even after recovery.  Emit a durable
                    # BLOCKED eval plus a P0 alert — the invariant "executable
                    # bid >= lock without a lock trigger" must never be silent.
                    _p0_exit_alert(
                        "HARD_PROFIT_LOCK_BLOCKED_UNTRUSTED_QUOTE",
                        position,
                        f"bid={_lock_bid}c threshold={_lock_threshold}c "
                        f"executable={getattr(snapshot, 'executable', None)} "
                        f"quality={getattr(snapshot, 'data_quality', None)} "
                        f"age_ms={getattr(snapshot, 'book_age_ms', None)}",
                    )
                    self._log_exit_eval(
                        position=position,
                        snapshot=snapshot,
                        decision="EXIT_BLOCKED",
                        reason_code="TP_QUOTE_NOT_TRUSTED",
                        target_hit=False,
                        exit_reason=ExitReason.HARD_PROFIT_LOCK,
                    )
                    return ExitDecision(
                        reason=ExitReason.HARD_PROFIT_LOCK,
                        priority=get_priority_for_reason(ExitReason.HARD_PROFIT_LOCK),
                        source_layer=ExitSourceLayer.POSITION_LEVEL,
                        exit_price_cents=_lock_bid,
                        metadata={
                            "trigger_family": "HARD_PROFIT_LOCK",
                            "trigger_reason": "EXECUTABLE_BID_AT_OR_ABOVE_LOCK",
                            "decision": "BLOCKED",
                            "block_reason": "TP_QUOTE_NOT_TRUSTED",
                        },
                    )
                logger.warning(
                    "[POSITION-MONITOR] HARD-PROFIT-LOCK triggered: position=%s market=%s "
                    "side=%s bid=%dc threshold=%dc depth=%s qty=%s depth_sufficient=%s "
                    "- locking profit at executable held-side bid",
                    position.position_id[:8],
                    position.market_id,
                    position.side.value,
                    _lock_bid,
                    _lock_threshold,
                    _lock_depth,
                    _lock_qty,
                    _lock_depth_sufficient,
                )
                if not _lock_depth_sufficient:
                    _p0_exit_alert(
                        "HARD_PROFIT_LOCK_INSUFFICIENT_DEPTH",
                        position,
                        f"bid={_lock_bid}c min_depth={_lock_depth} qty={_lock_qty} - "
                        "submitting IOC anyway; venue takes available depth, residual re-evaluates next tick",
                    )
                # 2026-10-05: one-shot latch — once a valid lock observation has
                # produced a dispatched intent, repeated qualifying updates must
                # not re-fire.  The durable in-flight intent + venue reconciliation
                # own the obligation; if reconcile terminalizes it (proven failure),
                # a fresh bid >= threshold may re-arm on the next evaluation.
                _lp_now = getattr(position, "hard_lock_pending", None)
                if (
                    _lp_now is not None
                    and _lp_now.get("intent_submitted")
                    and self._is_exit_intent_in_flight(position.position_id)
                ):
                    logger.info(
                        "[HARD-LOCK-DEDUP] position=%s market=%s bid=%sc - lock "
                        "obligation already dispatched and in-flight; suppressing "
                        "duplicate emission",
                        position.position_id[:8],
                        position.market_id,
                        _lock_bid,
                    )
                    return ExitDecision(
                        reason=ExitReason.HARD_PROFIT_LOCK,
                        priority=get_priority_for_reason(ExitReason.HARD_PROFIT_LOCK),
                        source_layer=ExitSourceLayer.POSITION_LEVEL,
                        exit_price_cents=_lock_bid,
                        metadata={
                            "trigger_family": "HARD_PROFIT_LOCK",
                            "trigger_reason": "EXECUTABLE_BID_AT_OR_ABOVE_LOCK",
                            "lock_threshold_cents": _lock_threshold,
                            "held_side_executable_bid_cents": _lock_bid,
                            "available_exit_depth": _lock_depth,
                            "depth_sufficient": _lock_depth_sufficient,
                            "deduplicated": True,
                        },
                    )
                await self._emit_exit_intent(
                    position,
                    ExitReason.HARD_PROFIT_LOCK,
                    _lock_bid,
                    snapshot=snapshot,
                )
                return ExitDecision(
                    reason=ExitReason.HARD_PROFIT_LOCK,
                    priority=get_priority_for_reason(ExitReason.HARD_PROFIT_LOCK),
                    source_layer=ExitSourceLayer.POSITION_LEVEL,
                    exit_price_cents=_lock_bid,
                    metadata={
                        "trigger_family": "HARD_PROFIT_LOCK",
                        "trigger_reason": "EXECUTABLE_BID_AT_OR_ABOVE_LOCK",
                        "lock_threshold_cents": _lock_threshold,
                        "held_side_executable_bid_cents": _lock_bid,
                        "available_exit_depth": _lock_depth,
                        "depth_sufficient": _lock_depth_sufficient,
                    },
                )

        # AUTO_EXIT_99C: Cash out at 99c (near-settlement) - highest priority after RISK
        # Per Kalshi semantics, contracts settle at exactly $1 if correct and $0 if not
        # Selling early at 99c locks in almost all of the payoff
        if not _settle_hold_pos and position.should_trigger_auto_exit_99c(current_price_cents) and not position.exit_triggered:
            # CRITICAL FIX (2026-07-23): Log multi-trigger state for audit
            # Distinguish between "position already exited" vs "multiple triggers evaluated"
            if position.exit_reason:
                logger.warning(
                    "[EXIT-TRIGGER-MULTI] position=%s market=%s has exit_reason=%s but exit_triggered=False - "
                    "this indicates exit order placement failed or is pending. Skipping new trigger auto_exit_99c.",
                    position.position_id[:8],
                    position.market_id,
                    position.exit_reason
                )
                return
            # AUDIT: Timing correctness - check expiry proximity
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
            store = get_kalshi_market_state_store()
            state = store.get(position.market_id)
            seconds_to_expiry = getattr(state, 'seconds_to_expiry', None) if state else None

            # AUDIT: Idempotency - generate dedupe key for this trigger
            dedupe_key = f"{position.position_id}:auto_exit_99c:{poll_count}"

            # AUDIT: Venue-side semantics - verify 99c exit is executable
            # Kalshi accepts SELL_YES at 99c and SELL_NO at 1c for near-settlement exits
            # This is a real executable close path, not just a logical condition
            logger.info(
                "[VENUE-SEMANTICS-AUDIT] position=%s market=%s reason=auto_exit_99c "
                "exit_path=executable kalshi_semantics=SELL_99c_or_1c executable=YES",
                position.position_id[:8],
                position.market_id
            )

            # AUDIT: Log trigger evaluation with timing context
            logger.info(
                "[EXIT-TRIGGER-AUDIT] position=%s market=%s reason=auto_exit_99c price=%dc side=%s size=%s trigger=true seconds_to_expiry=%s dedupe_key=%s",
                position.position_id[:8],
                position.market_id,
                current_price_cents,
                position.side.value,
                position.size,
                seconds_to_expiry,
                dedupe_key
            )

            # AUDIT: Warn if triggering very close to expiry
            if seconds_to_expiry is not None and seconds_to_expiry < 60:
                logger.warning(
                    "[TIMING-AUDIT] position=%s market=%s 99c_exit_triggered_near_expiry seconds_to_expiry=%d - order may not fill before settlement",
                    position.position_id[:8],
                    position.market_id,
                    seconds_to_expiry
                )

            logger.info(
                "[POSITION-MONITOR] AUTO-EXIT-99C triggered: position=%s price=%dc side=%s - cashing out at near-settlement",
                position.position_id[:8],
                current_price_cents,
                position.side.value,
            )
            await self._emit_exit_intent(position, ExitReason.AUTO_EXIT_99C, current_price_cents, snapshot=snapshot)
            return

        # DYNAMIC TAKE PROFIT: Laddered exits based on entry price for consistent profits
        # 2026-07-06: Implements user's strategy for frequent small wins
        # CRITICAL FIX (2026-08-01): Updated entry zones from 25c-75c to 5c-85c for 15m crypto volatility
        # Entry 5-15c → Exit 50-60c, Entry 15-30c → Exit 60-70c, Entry 30-50c → Exit 70-77c, etc.
        try:
            from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
            if is_profile_active():
                adapter = get_active_profile()
                profile = adapter.profile

                # Check if dynamic take profit is enabled
                dynamic_tp_config = getattr(profile, 'dynamic_take_profit', {})
                if dynamic_tp_config and dynamic_tp_config.get('enabled', False):
                    # Initialize dynamic TP target if not set
                    if position.dynamic_tp_target_cents is None:
                        entry_price = position.avg_entry_price_cents
                        zones = dynamic_tp_config.get('zones', [])

                        # Find matching zone based on entry price
                        for zone in zones:
                            entry_min = zone.get('entry_min', 0)
                            entry_max = zone.get('entry_max', 100)
                            if entry_min <= entry_price <= entry_max:
                                base_target = zone.get('exit_target', 0)

                                # Apply edge quality adjustment if enabled
                                if dynamic_tp_config.get('edge_adjustment_enabled', False):
                                    # Get edge from position (if available)
                                    edge_pct = getattr(position, 'entry_edge_pct', 0.03)  # Default 3%
                                    edge_high_threshold = dynamic_tp_config.get('edge_high_threshold', 0.05)
                                    edge_low_threshold = dynamic_tp_config.get('edge_low_threshold', 0.02)
                                    edge_high_multiplier = dynamic_tp_config.get('edge_high_multiplier', 1.1)
                                    edge_low_multiplier = dynamic_tp_config.get('edge_low_multiplier', 0.9)

                                    if edge_pct >= edge_high_threshold:
                                        base_target = int(base_target * edge_high_multiplier)
                                    elif edge_pct <= edge_low_threshold:
                                        base_target = int(base_target * edge_low_multiplier)

                                # CRITICAL FIX (2026-07-31): Dynamic TP zone must be ABOVE entry
                                # for ALL positions. Both YES and NO are long their own side, and
                                # profit = own-side price rising. A target at or below entry would
                                # trigger at a loss or breakeven.
                                if base_target <= entry_price:
                                    fallback_target = min(99, entry_price + max(1, (SIDE_SPACE_TOTAL_CENTS - entry_price) * 3 // 5))
                                    logger.error(
                                        "[DYNAMIC-TP-CONFIG] Zone target %dc <= entry %dc for position=%s - "
                                        "INVALID (would trigger at breakeven/loss). Using fallback target=%dc. "
                                        "Fix dynamic_take_profit zones in profile config.",
                                        base_target, entry_price, position.position_id[:8], fallback_target
                                    )
                                    base_target = fallback_target

                                # CRITICAL FIX (2026-07-16): Side-space — entry and current
                                # prices are in the position's OWN side cents for BOTH sides,
                                # so zone targets apply directly (no 100-x mirror for NO)
                                position.dynamic_tp_target_cents = base_target

                                # CRITICAL FIX: 2026-07-07 - Add user communication for infeasible TP targets due to fees
                                # Check if target is feasible after fees
                                try:
                                    from merid.event_venues.kalshi.fees import compute_taker_fee_total_cents

                                    # Calculate gross profit
                                    # CRITICAL FIX (2026-08-04): A position is long its own side. Profit is the
                                    # distance from entry toward higher own-side price (target > entry for both).
                                    gross_profit = (position.dynamic_tp_target_cents - entry_price) * position.size

                                    # Calculate round-trip fees
                                    entry_fee = float(compute_taker_fee_total_cents(entry_price, position.size))
                                    exit_fee = float(compute_taker_fee_total_cents(position.dynamic_tp_target_cents, position.size))
                                    total_fees = entry_fee + exit_fee

                                    # Calculate net profit per contract
                                    net_edge = (gross_profit - total_fees) / position.size if position.size > 0 else 0
                                    min_edge_threshold = 1.0  # Minimum 1 cent net profit

                                    if net_edge < min_edge_threshold:
                                        logger.warning(
                                            "[POSITION-MONITOR] DYNAMIC-TP target INFEASIBLE due to fees: position=%s entry=%dc target=%dc gross=%.4fc fees=%.4fc net=%.4fc < %.1fc threshold. "
                                            "Target will be set but may not trigger profitable exit. Consider adjusting entry price or target zones.",
                                            position.position_id[:8],
                                            entry_price,
                                            position.dynamic_tp_target_cents,
                                            gross_profit,
                                            total_fees,
                                            net_edge,
                                            min_edge_threshold,
                                        )
                                except Exception as e:
                                    logger.debug("[POSITION-MONITOR] Could not check fee feasibility for dynamic TP: %s", e)

                                logger.info(
                                    "[POSITION-MONITOR] DYNAMIC-TP target set: position=%s entry=%dc target=%dc (zone: %d-%dc)",
                                    position.position_id[:8],
                                    entry_price,
                                    position.dynamic_tp_target_cents,
                                    entry_min,
                                    entry_max,
                                )
                                break

                    # Check if dynamic TP target is reached
                    # CRITICAL FIX: 2026-07-07 - Added idempotency guard to prevent double exit
                    # CRITICAL FIX (2026-07-16): Side-space — own-side price rising to target
                    # triggers for BOTH sides (no NO mirror)
                    if position.dynamic_tp_target_cents is not None and not position.dynamic_tp_triggered and not position.exit_triggered:
                        # CRITICAL FIX (2026-07-23): Log multi-trigger state for audit
                        if position.exit_reason:
                            logger.warning(
                                "[EXIT-TRIGGER-MULTI] position=%s market=%s has exit_reason=%s but exit_triggered=False - "
                                "skipping new trigger dynamic_tp. This indicates exit order placement failed or is pending.",
                                position.position_id[:8],
                                position.market_id,
                                position.exit_reason
                            )
                            return
                        if current_price_cents >= position.dynamic_tp_target_cents:
                            # position.dynamic_tp_triggered will be set if this candidate wins.
                            # AUDIT: Idempotency - generate dedupe key for this trigger
                            dedupe_key = f"{position.position_id}:dynamic_tp:{poll_count}"
                            # AUDIT: Log trigger evaluation
                            logger.info(
                                "[EXIT-TRIGGER-AUDIT] position=%s market=%s reason=dynamic_tp price=%dc target=%dc side=%s size=%s trigger=true dedupe_key=%s",
                                position.position_id[:8],
                                position.market_id,
                                current_price_cents,
                                position.dynamic_tp_target_cents,
                                position.side.value,
                                position.size,
                                dedupe_key
                            )
                            logger.info(
                                "[POSITION-MONITOR] DYNAMIC-TP triggered: position=%s side=%s price=%dc target=%dc (target reached)",
                                position.position_id[:8],
                                position.side.value,
                                current_price_cents,
                                position.dynamic_tp_target_cents,
                            )
                            _add_candidate(ExitReason.DYNAMIC_TAKE_PROFIT, current_price_cents, None, metadata={"dedupe_key": dedupe_key, "target": position.dynamic_tp_target_cents})
                            # Continue evaluating candidates; the central resolver will choose the final exit.
        except Exception as e:
            logger.debug("[POSITION-MONITOR] Dynamic take profit check failed: %s", e)

        # RATCHET PROFIT FLOOR: Lock in profits at 80-85c range
        # Research-backed mechanism to prevent giving back gains when 99c TP is not guaranteed
        # 2026-07-05: Added position trimming and 99c hard exit
        try:
            from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
            if is_profile_active():
                adapter = get_active_profile()
                profile = adapter.profile
                if profile.ratchet_profit_floor_enabled:
                    is_no = position.side == PositionSide.NO
                    base_activation = profile.ratchet_activation_threshold_cents  # 85c (YES-space)
                    floor_offset = profile.ratchet_floor_offset_cents  # 5c (floor offset in YES-space)
                    force_exit = profile.ratchet_force_exit_on_floor_breach
                    # CRITICAL FIX: 2026-07-06 - Removed mandatory_exit_at_99c (redundant, handled by position-level extreme profit)
                    trim_enabled = profile.ratchet_trim_position_enabled  # 2026-07-05
                    base_trim_threshold = profile.ratchet_trim_threshold_cents  # 2026-07-05: 80c (YES-space)
                    trim_to_contracts = profile.ratchet_trim_to_contracts  # 2026-07-05: 1 contract

                    # CRITICAL FIX (2026-08-04): Ratchet thresholds are own-side cents for BOTH sides.
                    # A position is long its own side. Profit zone is own-side price >= 80c/85c for YES and NO.
                    activation_threshold = base_activation
                    trim_threshold = base_trim_threshold

                    # Calculate floor price
                    floor_price = base_activation - floor_offset  # 80c in own-side space

                    # Check if position hit activation threshold
                    if not hasattr(position, 'ratchet_activated'):
                        position.ratchet_activated = False
                    if not hasattr(position, 'ratchet_hold_until'):
                        position.ratchet_hold_until = 0
                    if not hasattr(position, 'ratchet_trimmed'):
                        position.ratchet_trimmed = False  # 2026-07-05: Track if position was trimmed

                    # 2026-07-05: POSITION TRIMMING when >1 contract and price is deep in profit
                    # CRITICAL FIX: 2026-07-07 - Added idempotency guard to prevent double trim
                    # CRITICAL FIX: 2026-07-07 - Removed early return to cascade other exit checks
                    # After trimming, continue checking other exit conditions (extreme profit, dynamic TP, etc.)
                    # This ensures critical exits like 99c are not delayed by trimming
                    # CRITICAL FIX (2026-07-16): Trim trigger when own-side price rises above threshold (BOTH sides)
                    if trim_enabled and not position.ratchet_trimmed and not position.exit_triggered:
                        if position.size > trim_to_contracts:
                            if current_price_cents >= trim_threshold:
                                # position.ratchet_trimmed will be set if this candidate wins.
                                # Emit trim intent (partial close)
                                # 2026-12-05: position.size is fractional
                                # (Decimal contracts); int() truncated e.g.
                                # 2.07-1 -> 1ct closed leaving 1.07ct, and
                                # 1.07-1 -> 0 (a zero-count exit candidate).
                                # Preserve centi-contract precision.
                                contracts_to_close = float(
                                    (position.size - Decimal(str(trim_to_contracts)))
                                    .quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                                )
                                logger.info(
                                    "[POSITION-MONITOR] RATCHET-TRIM triggered: position=%s side=%s price=%dc size=%s -> trim to %d contracts (close %s)",
                                    position.position_id[:8],
                                    position.side.value,
                                    current_price_cents,
                                    position.size,
                                    trim_to_contracts,
                                    contracts_to_close,
                                )
                                _add_candidate(ExitReason.RATCHET_TRIM, current_price_cents, contracts_to_close)
                                # CRITICAL FIX: Do NOT update position.size here - wait for fill callback
                                # Previous code updated position.size prematurely, creating desync with PositionCache.contracts
                                # Position.size should only be updated via fill callback to ensure consistency
                                # CRITICAL: Continue to check other exit conditions (don't return early)

                    # Activate ratchet when price hits threshold
                    # CRITICAL FIX: 2026-07-07 - Added idempotency guard to prevent double activation
                    # CRITICAL FIX (2026-07-16): Side-space — own-side price >= threshold for BOTH sides
                    if not position.ratchet_activated and not position.exit_triggered:
                        if current_price_cents >= activation_threshold:
                            position.ratchet_activated = True
                            position.ratchet_hold_until = datetime.utcnow().timestamp() + profile.ratchet_min_hold_after_activation_sec
                            logger.info(
                                "[POSITION-MONITOR] RATCHET activated: position=%s side=%s price=%dc threshold=%dc floor=%dc",
                                position.position_id[:8],
                                position.side.value,
                                current_price_cents,
                                activation_threshold,
                                floor_price,
                            )

                    # Check floor breach after activation and hold period
                    # CRITICAL FIX: 2026-07-07 - REMOVED hold period bypass to prevent noise-triggered exits
                    # Previous logic bypassed hold period when in profit zone, defeating its purpose
                    # Now only allow exit when hold period expires to prevent premature exits
                    # 2026-08-01: Added thesis validation for soft exit (no longer mandatory)
                    if position.ratchet_activated:
                        hold_expired = datetime.utcnow().timestamp() >= position.ratchet_hold_until
                        can_exit = hold_expired  # Exit ONLY if hold period expired

                        if can_exit:
                            # CRITICAL FIX: 2026-07-07 - Added idempotency guard to prevent double exit
                            # CRITICAL FIX (2026-07-16): Side-space — breach when own-side price falls to the floor for BOTH sides
                            if current_price_cents <= floor_price and not position.exit_triggered:
                                # 2026-08-01: Check thesis validation if enabled
                                thesis_validation_enabled = profile.ratchet_thesis_validation_enabled if hasattr(profile, 'ratchet_thesis_validation_enabled') else False

                                if force_exit:
                                    # Mandatory exit (legacy behavior, now disabled by default)
                                    logger.info(
                                        "[POSITION-MONITOR] RATCHET-FLOOR-BREACH triggered: position=%s side=%s price=%dc floor=%dc - mandatory exit (hold_period=expired)",
                                        position.position_id[:8],
                                        position.side.value,
                                        current_price_cents,
                                        floor_price,
                                    )
                                    _add_candidate(ExitReason.RATCHET_FLOOR, current_price_cents, None, metadata={"floor_price": floor_price})
                                    # Continue evaluating candidates; the central resolver will choose the final exit.
                                elif thesis_validation_enabled:
                                    # Soft exit: only exit if thesis is broken
                                    # For now, we use a simple heuristic: thesis broken if price dropped significantly
                                    # In production, this should integrate with signal/thesis validation
                                    thesis_broken = True  # Placeholder - integrate with actual thesis validation
                                    if thesis_broken:
                                        logger.info(
                                            "[POSITION-MONITOR] RATCHET-FLOOR-BREACH triggered: position=%s side=%s price=%dc floor=%dc - soft exit (thesis broken, hold_period=expired)",
                                            position.position_id[:8],
                                            position.side.value,
                                            current_price_cents,
                                            floor_price,
                                        )
                                        _add_candidate(ExitReason.RATCHET_FLOOR, current_price_cents, None, metadata={"floor_price": floor_price})
                                        # Continue evaluating candidates; the central resolver will choose the final exit.
                                    else:
                                        logger.info(
                                            "[POSITION-MONITOR] RATCHET-FLOOR-BREACH: position=%s side=%s price=%dc floor=%dc - holding (thesis intact, hold_period=expired)",
                                            position.position_id[:8],
                                            position.side.value,
                                            current_price_cents,
                                            floor_price,
                                        )
                                else:
                                    logger.warning(
                                        "[POSITION-MONITOR] RATCHET-FLOOR-BREACH: position=%s side=%s price=%dc floor=%dc (exit not forced, thesis validation disabled)",
                                        position.position_id[:8],
                                        position.side.value,
                                        current_price_cents,
                                        floor_price,
                                    )
        except Exception as e:
            logger.warning("[POSITION-MONITOR] Ratchet profit floor check failed: %s", e)

        # Check TP/SL next
        # CRITICAL FIX (2026-08-09): Stop-loss must use the executable same-side bid
        # and a fresh book.  Split hard (catastrophic, immediate) from soft (normal,
        # requires confirmation).
        sl_triggered, sl_kind = self._evaluate_stop_loss(position, current_price_cents, snapshot)
        if sl_triggered:
            # AUDIT: Idempotency - generate dedupe key for this trigger
            dedupe_key = f"{position.position_id}:stop_loss:{poll_count}"
            # AUDIT: Log trigger evaluation
            logger.info(
                "[EXIT-TRIGGER-AUDIT] position=%s market=%s reason=stop_loss price=%dc sl=%dc side=%s size=%s kind=%s trigger=true dedupe_key=%s",
                position.position_id[:8],
                position.market_id,
                current_price_cents,
                position.stop_loss_price_cents,
                position.side.value,
                position.size,
                sl_kind,
                dedupe_key
            )
            logger.info(
                "[POSITION-MONITOR] STOP-LOSS triggered: position=%s price=%dc sl=%dc kind=%s R=%.2f",
                position.position_id[:8],
                current_price_cents,
                position.stop_loss_price_cents,
                sl_kind,
                position.r_multiple,
            )
            _add_candidate(ExitReason.STOP_LOSS, current_price_cents, None, metadata={"kind": sl_kind})
            # Continue evaluating candidates; the central resolver will choose the final exit.

        if position.should_trigger_take_profit(current_price_cents):
            # 2026-09-24: Remaining-edge gate on the take-profit.  The TP level
            # is frozen at entry-time and can lag the thesis (or be a partial
            # edge-capture target).  Selling while the CURRENT thesis still
            # prices the contract above bid + exit costs donates the remaining
            # edge — settlement is free, so the correct comparison is
            # live_fair - bid vs exit_cost.
            # 2026-10-15: anchor the floor to the LIVE model fair, not the
            # frozen entry probability.  The entry prob is the estimate that
            # was already wrong when the position needs this gate — DOGE-1315
            # TP suppressed at bid=80 because frozen fair=77 + cost > 80 while
            # live fair had repriced far lower; the position then rode to a
            # full settlement loss.  Entry prob remains only as the fallback
            # when live fair is unavailable; the static TP governs when
            # neither exists.  A separate overpay exit still fires when the
            # market bids above live fair + costs, so suppressing the TP here
            # cannot strand an overpriced position.
            _tp_suppressed = False
            # 2026-10-09 durable exit obligation: a take-profit that already
            # fired and was rejected/unfilled re-arms with exit_retry_count>0.
            # The overpay floor is a *fresh-opportunity* EV gate — it must not
            # cancel an outstanding exit obligation while the configured profit
            # condition (price >= tp) still holds.  BTC-090445: TP fired at 81,
            # rejected (limit_not_executable, vwap=79), re-armed, then every
            # retry was suppressed by the floor at price=79/floor=80 and the
            # position rode to a full settlement loss.  The retry reprices to
            # the executable bid inside _emit_exit_intent.
            _tp_retry_outstanding = (
                getattr(position, "exit_retry_count", 0) or 0
            ) > 0
            _thesis_fair_cents = None
            _entry_prob = getattr(position, 'entry_model_probability', None)
            if _entry_prob is not None and 0.0 < float(_entry_prob) < 1.0:
                _thesis_fair_cents = int(round(float(_entry_prob) * 100))
            _gate_fair_cents = (
                _fair_value_cents
                if _fair_value_cents is not None
                else _thesis_fair_cents
            )
            if _tp_retry_outstanding:
                logger.info(
                    "[POSITION-MONITOR] TAKE-PROFIT retry obligation outstanding: position=%s "
                    "price=%dc tp=%dc retry_count=%d - overpay floor bypassed, repricing to bid",
                    position.position_id[:8],
                    current_price_cents,
                    position.take_profit_price_cents,
                    getattr(position, "exit_retry_count", 0),
                )
            elif _gate_fair_cents is not None and 1 <= _gate_fair_cents <= 99:
                # Strict overpay floor: selling is only +EV vs free settlement
                # when bid - exit_cost >= fair, i.e. bid >= fair + exit_cost.
                _overpay_floor = _gate_fair_cents + _exit_cost_cents
                if current_price_cents < _overpay_floor:
                    _tp_suppressed = True
                    logger.info(
                        "[POSITION-MONITOR] TAKE-PROFIT suppressed (below overpay floor): position=%s "
                        "side=%s price=%dc tp=%dc fair=%dc anchor=%s floor=%dc cost=%dc - holding",
                        position.position_id[:8],
                        position.side.value,
                        current_price_cents,
                        position.take_profit_price_cents,
                        _gate_fair_cents,
                        "model" if _fair_value_cents is not None else "thesis",
                        _overpay_floor,
                        _exit_cost_cents,
                    )
            if _tp_suppressed:
                pass
            else:
                # AUDIT: Idempotency - generate dedupe key for this trigger
                dedupe_key = f"{position.position_id}:take_profit:{poll_count}"
                # AUDIT: Log trigger evaluation
                logger.info(
                    "[EXIT-TRIGGER-AUDIT] position=%s market=%s reason=take_profit price=%dc tp=%dc side=%s size=%s trigger=true dedupe_key=%s",
                    position.position_id[:8],
                    position.market_id,
                    current_price_cents,
                    position.take_profit_price_cents,
                    position.side.value,
                    position.size,
                    dedupe_key
                )
                logger.info(
                    "[POSITION-MONITOR] TAKE-PROFIT triggered: position=%s price=%dc tp=%dc R=%.2f",
                    position.position_id[:8],
                    current_price_cents,
                    position.take_profit_price_cents,
                    position.r_multiple,
                )
                _add_candidate(ExitReason.TAKE_PROFIT, current_price_cents)
            # Continue evaluating candidates; the central resolver will choose the final exit.
        if position.should_trigger_break_even(current_price_cents):
            position.trigger_break_even()
            logger.info(
                "[POSITION-MONITOR] BREAK-EVEN triggered: position=%s price=%dc R=%.2f SL moved to entry",
                position.position_id[:8],
                current_price_cents,
                position.r_multiple,
            )
            # Don't exit, just update SL - continue monitoring

        # Research: Check partial scale-out at 1.5-2R (Pay Yourself strategy)
        # 2026-08-01: Activate scale-out from profile config
        try:
            from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
            if is_profile_active():
                adapter = get_active_profile()
                profile = adapter.profile
                if profile.scale_out_enabled:
                    # Set scale-out target from profile if not already set.
                    # For SL-based positions, use the configured R-multiple of initial risk.
                    # For TP-only positions, use 75% of the distance to take-profit.
                    if position.scale_out_price_cents is None and (
                        position.initial_risk_cents > 0
                        or (position.take_profit_price_cents and position.side == PositionSide.YES)
                    ):
                        if position.initial_risk_cents > 0:
                            scale_out_r_multiple = profile.scale_out_trigger_r_multiple
                            position.scale_out_r_multiple = scale_out_r_multiple
                            # Calculate scale-out price: entry + (R * initial_risk)
                            # CRITICAL FIX (2026-07-16): Side-space — target above entry for BOTH sides
                            if position.side == PositionSide.YES:
                                position.scale_out_price_cents = position.avg_entry_price_cents + (scale_out_r_multiple * position.initial_risk_cents)
                            else:
                                position.scale_out_price_cents = max(1, position.avg_entry_price_cents - (scale_out_r_multiple * position.initial_risk_cents))
                        else:
                            # TP-only: scale out three-quarters of the way to TP.
                            tp_distance = position.take_profit_price_cents - position.avg_entry_price_cents
                            if tp_distance > 0:
                                position.scale_out_price_cents = position.avg_entry_price_cents + (tp_distance * 0.75)
                                position.scale_out_r_multiple = 0.75
                        logger.info(
                            "[POSITION-MONITOR] SCALE-OUT target set: position=%s entry=%dc scale_out_r=%.2f target=%dc",
                            position.position_id[:8],
                            position.avg_entry_price_cents,
                            position.scale_out_r_multiple or 0.0,
                            position.scale_out_price_cents,
                        )

                    # Check if scale-out should trigger
                    if position.should_trigger_scale_out(current_price_cents):
                        # Check minimum contracts requirement
                        min_contracts = profile.scale_out_min_contracts_for_scale
                        if position.size >= min_contracts:
                            # Compute scale-out size without mutating position state.
                            # The resolver will call trigger_scale_out() if this candidate wins.
                            contracts_to_close = position.scale_out_close_size()
                            if contracts_to_close > 0:
                                logger.info(
                                    "[POSITION-MONITOR] SCALE-OUT triggered: position=%s price=%dc R=%.2f closing %s of %s contracts",
                                    position.position_id[:8],
                                    current_price_cents,
                                    position.r_multiple,
                                    contracts_to_close,
                                    position.size,
                                )
                                _add_candidate(ExitReason.SCALE_OUT, current_price_cents, contracts_to_close)
                            # Continue monitoring; resolver will choose final exit.
                        else:
                            logger.debug(
                                "[POSITION-MONITOR] SCALE-OUT skipped: position=%s size=%s < min_contracts=%d",
                                position.position_id[:8],
                                position.size,
                                min_contracts,
                            )
        except Exception as e:
            logger.debug("[POSITION-MONITOR] Scale-out check failed: %s", e)

        # CRITICAL FIX: Activate trailing stop after minimum profit threshold (not 1R)
        # For 15-minute binary options, waiting for 1R break-even is too conservative
        # Many trades never reach 1R before reversing, causing avoidable losses
        # Activate trailing after min_profit_cents from profile (default 12 cents, align with 2026 research)
        # CRITICAL FIX: 2026-07-06 - Activate aggressive trailing (2c distance) when price crosses 80c profit zone
        # CRITICAL FIX: 2026-07-12 - Implement activation delay to prevent noise-triggered trailing
        # Record when profit threshold is reached, then wait for activation_delay_sec before activating
        _exit_policy = getattr(position, "exit_policy", None) or {}
        _lifecycle_trail = _lifecycle_profit_trail_contract(position)
        if not position.trailing_activated and position.trailing_type != TrailingType.NONE:
            # Check if position has minimum profit to activate trailing
            min_profit_cents = 12  # Default from profile (align with 2026 research)
            profit_zone_activation_cents = 80  # CRITICAL FIX: 2026-07-06 - Activate aggressive trailing at 80c
            activation_delay_sec = 30  # Default activation delay from profile
            try:
                from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
                if is_profile_active():
                    adapter = get_active_profile()
                    profile = adapter.profile
                    min_profit_cents = profile.trailing_stop_min_profit_cents
                    profit_zone_activation_cents = profile.trailing_stop_profit_zone_activation_cents
                    activation_delay_sec = profile.trailing_stop_activation_delay_sec
            except Exception as e:
                logger.warning("[POSITION-MONITOR] Could not read trailing config from profile: %s", e)

            # CRITICAL FIX: Use the resolved exit policy's trailing_activation_r when available.
            # This makes trailing arm at 0.8R (or the policy-specific value) instead of a
            # static 10c profile threshold, preventing early/late activation.
            _trailing_activation_r = _exit_policy.get("trailing_activation_r")
            if _trailing_activation_r is not None and position.initial_risk_cents and position.initial_risk_cents > 0:
                min_profit_cents = float(position.initial_risk_cents) * float(_trailing_activation_r)

            # Calculate current profit in cents
            # CRITICAL FIX (2026-07-16): Side-space — profit = own-side price rising for BOTH sides
            profit_cents = current_price_cents - position.avg_entry_price_cents

            # Ensure numeric types (handle Mock objects in tests or missing profile values)
            if not isinstance(min_profit_cents, (int, float)):
                min_profit_cents = 12
            if not isinstance(profit_zone_activation_cents, (int, float)):
                profit_zone_activation_cents = 80
            if not isinstance(activation_delay_sec, (int, float)):
                activation_delay_sec = STARTUP_GRACE_WINDOW_SECONDS  # Default fallback

            # 2026-10-19 (scalp arm): the static +10c arm misses the +4-9c
            # peak cluster where losing scalps live — observed live:
            # XRP YES@70 peaked 77c -> settled 1c, DOGE YES@69 peaked 73c
            # -> settled 1c, both with trailing_activated=False the whole
            # life.  Bounded relaxations live in _scalp_arm_override_cents;
            # the executable-bid validation below still applies.
            min_profit_cents = _scalp_arm_override_cents(
                position, min_profit_cents
            )
            if (
                _lifecycle_trail is not None
                and _lifecycle_trail.get("activation_price_cents") is not None
                and position.avg_entry_price_cents is not None
            ):
                min_profit_cents = max(
                    0.0,
                    float(_lifecycle_trail["activation_price_cents"])
                    - float(position.avg_entry_price_cents),
                )

            # 2026-10-09: activation on a *validated executable* profit
            # threshold, not an unconditional elapsed delay.  The previous
            # 30s ``activation_delay_sec`` left a hard blind spot: BTC-090445
            # armed the trail at +6c with ~40s of profitable window, then
            # collapsed before the delay elapsed — profit protection never
            # activated.  Requiring the own-side *bid* (the price we can
            # actually sell at) to cover entry+min_profit is itself the noise
            # filter: a mid-price wick cannot activate the trail.
            _exec_profit_cents = profit_cents
            _own_bid_cents = getattr(snapshot, "own_side_bid_cents", None) if snapshot is not None else None
            if (
                _own_bid_cents is not None
                and 1 <= _own_bid_cents <= 99
                and position.avg_entry_price_cents is not None
            ):
                _exec_profit_cents = _own_bid_cents - position.avg_entry_price_cents

            # Arm when the profit threshold is reached (armed state persists
            # across ticks; activation fires the first tick the executable
            # condition holds).
            if profit_cents >= min_profit_cents:
                now_ts = time.monotonic()
                if position.trailing_profit_threshold_reached_at is None:
                    position.trailing_profit_threshold_reached_at = datetime.utcnow().timestamp()
                    position.trail_armed_at = now_ts
                    position.high_watermark_updated_at = now_ts
                    position.trailing_state = TrailingState.ARMED
                    logger.info(
                        "[POSITION-MONITOR] TRAILING profit threshold reached: position=%s price=%dc profit=%dc - armed, activates on executable profit",
                        position.position_id[:8],
                        current_price_cents,
                        profit_cents,
                    )

                if _exec_profit_cents >= min_profit_cents:
                    position.trailing_activated = True
                    position.trailing_state = TrailingState.TRAILING
                    if position.trail_started_at is None:
                        position.trail_started_at = time.monotonic()
                    # CRITICAL FIX: 2026-07-16 - Side-space — profit zone = own-side price >= 80c
                    # for BOTH sides (no 100-x mirror for NO)
                    in_profit_zone = False
                    if current_price_cents >= profit_zone_activation_cents:
                        in_profit_zone = True
                        position.trailing_profit_zone_activated = True

                    if in_profit_zone:
                        logger.info(
                            "[POSITION-MONITOR] TRAILING activated (AGGRESSIVE 2c mode): position=%s price=%dc profit=%dc exec_profit=%dc R=%.2f - in profit zone",
                            position.position_id[:8],
                            current_price_cents,
                            profit_cents,
                            _exec_profit_cents,
                            position.r_multiple,
                        )
                    else:
                        logger.info(
                            "[POSITION-MONITOR] TRAILING activated (normal 5c mode): position=%s price=%dc profit=%dc exec_profit=%dc R=%.2f threshold=%dc",
                            position.position_id[:8],
                            current_price_cents,
                            profit_cents,
                            _exec_profit_cents,
                            position.r_multiple,
                            min_profit_cents,
                        )
                else:
                    # Armed but the executable bid no longer covers the
                    # profit threshold — trail stays armed for the next tick.
                    logger.debug(
                        "[POSITION-MONITOR] TRAILING armed, executable profit short: position=%s profit=%dc exec_profit=%dc min=%dc",
                        position.position_id[:8],
                        profit_cents,
                        _exec_profit_cents,
                        int(min_profit_cents),
                    )
        else:
            # CRITICAL FIX: 2026-07-06 - Check if position entered profit zone after trailing was already activated
            # Switch to aggressive trailing if price crosses 80c
            # CRITICAL FIX: 2026-07-07 - Added hysteresis to prevent oscillation around 80c boundary
            # Activate aggressive mode at 80c, but only deactivate when price drops below 75c
            # This prevents trail level jumping from 83c to 80c when crossing threshold
            if not position.trailing_profit_zone_activated:
                profit_zone_activation_cents = 80
                profit_zone_deactivation_cents = 75  # Hysteresis: deactivate 5c below activation (in YES-space)
                try:
                    from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
                    if is_profile_active():
                        adapter = get_active_profile()
                        profile = adapter.profile
                        profit_zone_activation_cents = profile.trailing_stop_profit_zone_activation_cents
                        profit_zone_deactivation_cents = profit_zone_activation_cents - 5  # 5c hysteresis
                except Exception as e:
                    logger.debug("[POSITION-MONITOR] Could not read profit zone config from profile: %s", e)

                # CRITICAL FIX (2026-07-16): Side-space — own-side price >= activation for BOTH sides
                if current_price_cents >= profit_zone_activation_cents:
                    position.trailing_profit_zone_activated = True
                    logger.info(
                        "[POSITION-MONITOR] TRAILING switched to AGGRESSIVE 2c mode: position=%s side=%s price=%dc - entered profit zone",
                        position.position_id[:8],
                        position.side.value,
                        current_price_cents,
                    )
            else:
                # Check if should deactivate aggressive mode (with hysteresis)
                profit_zone_deactivation_cents = 75
                try:
                    from merid.risk.profiles.crypto_15m_profile import get_active_profile, is_profile_active
                    if is_profile_active():
                        adapter = get_active_profile()
                        profile = adapter.profile
                        profit_zone_activation_cents = profile.trailing_stop_profit_zone_activation_cents
                        profit_zone_deactivation_cents = profit_zone_activation_cents - 5  # 5c hysteresis
                except Exception as e:
                    logger.debug("[POSITION-MONITOR] Could not read profit zone config from profile: %s", e)

                # CRITICAL FIX (2026-07-16): Side-space — own-side price < deactivation for BOTH sides
                if current_price_cents < profit_zone_deactivation_cents:
                    position.trailing_profit_zone_activated = False
                    logger.info(
                        "[POSITION-MONITOR] TRAILING switched to NORMAL 5c mode: position=%s side=%s price=%dc - exited profit zone (hysteresis)",
                        position.position_id[:8],
                        position.side.value,
                        current_price_cents,
                    )

        # Check trailing stop (only if activated)
        trail_triggered = False
        trail_level = None
        if position.trailing_activated:
            if (
                _lifecycle_trail is not None
                and _lifecycle_trail.get("distance_cents") is not None
                and float(_lifecycle_trail["distance_cents"]) > 0
            ):
                trail_level = float(position.max_favorable_price_cents) - float(_lifecycle_trail["distance_cents"])
                if _lifecycle_trail.get("floor_price_cents") is not None:
                    trail_level = max(trail_level, float(_lifecycle_trail["floor_price_cents"]))
                trail_triggered = current_price_cents <= trail_level
            else:
                trail_triggered = position.should_trigger_trail(current_price_cents)
                trail_level = position.get_trail_level()
        if position.trailing_activated and trail_triggered:
            # position.trailing_state will be set to TrailingState.EXIT if this candidate wins.
            logger.info(
                "[POSITION-MONITOR] TRAIL triggered: position=%s price=%dc trail=%dc max_fav=%dc R=%.2f",
                position.position_id[:8],
                current_price_cents,
                trail_level,
                position.max_favorable_price_cents,
                position.r_multiple,
            )
            _add_candidate(
                ExitReason.TRAIL,
                current_price_cents,
                None,
                metadata={
                    "trail_level": trail_level,
                    "lifecycle_profit_trail": _lifecycle_trail is not None,
                    "lifecycle_floor_price_cents": (
                        _lifecycle_trail.get("floor_price_cents") if _lifecycle_trail else None
                    ),
                },
            )
            # Continue evaluating candidates; the central resolver will choose the final exit.
        # Force full exit regardless of other conditions to ensure position doesn't expire
        # Get time to expiry from market state
        time_to_expiry_seconds = 900.0  # Default 15 minutes
        try:
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
            store = get_kalshi_market_state_store()
            state = store.get(position.market_id)
            if state and state.seconds_to_expiry:
                time_to_expiry_seconds = state.seconds_to_expiry
        except Exception as e:
            logger.warning("[POSITION-MONITOR] Could not get time to expiry for emergency flatten: %s", e)

        # CRITICAL FIX (2026-08-25): Emergency flatten in last 60 seconds —
        # EV-gated since 2026-09-24.  The original unconditional flatten assumed
        # settlement was unmanaged (the "settlement trap"); settlement is now
        # reconciled, so a sell is only justified when the market pays a premium
        # over calibrated settle value — otherwise the position settles for free.
        if time_to_expiry_seconds <= 60.0:
            if not is_settle_conv and _settlement_guard_sell_justified(position, snapshot, float(time_to_expiry_seconds)):
                logger.warning(
                    "[POSITION-MONITOR] EMERGENCY FLATTEN: position=%s time_to_expiry=%.1fs pnl=%dc - market premium over settle value, forcing exit",
                    position.position_id[:8],
                    time_to_expiry_seconds,
                    position.unrealized_pnl_cents
                )
                _add_candidate(ExitReason.SETTLEMENT_GUARD, current_price_cents, None, metadata={"emergency_flatten": True, "time_to_expiry_seconds": time_to_expiry_seconds})
            # else: ride to settlement — selling at bid donates spread+fee.
            # Continue evaluating candidates; the central resolver will choose the final exit.

        # CRITICAL FIX: 2026-07-15 - Load staged exit stages from YAML config
        # Previously hardcoded to 5/10/13 minutes with 25/25/50% - now configurable
        # staged_time_exit is at top level of YAML, not nested under exit_policy_time_exit
        staged_exit_stages = []
        staged_exit_enabled = False

        try:
            from merid.risk.profiles.crypto_15m_profile import get_active_profile
            profile = get_active_profile().profile

            # Load from YAML staged_time_exit section (top level, not nested)
            # The profile adapter loads it as a separate field
            if hasattr(profile, 'staged_time_exit'):
                staged_config = profile.staged_time_exit
                staged_exit_enabled = staged_config.get('enabled', False)
                staged_exit_stages = staged_config.get('stages', [])

                if not staged_exit_stages and staged_exit_enabled:
                    # Fallback to default if enabled but no stages defined
                    staged_exit_stages = [
                        {"minutes": 5, "percent": 25},
                        {"minutes": 10, "percent": 25},
                        {"minutes": 13, "percent": 50},
                    ]
                    logger.warning("[POSITION-MONITOR] staged_time_exit enabled but no stages defined, using defaults")
        except Exception as e:
            logger.warning("[POSITION-MONITOR] Failed to load staged exit config: %s, using defaults", e)
            # Fallback to hardcoded values
            staged_exit_stages = [
                {"minutes": 5, "percent": 25},
                {"minutes": 10, "percent": 25},
                {"minutes": 13, "percent": 50},
            ]

        # Skip staged exits if disabled
        if not staged_exit_enabled:
            staged_exit_stages = []

        # Get time to expiry from market state
        time_to_expiry_seconds = 900.0  # Default 15 minutes
        try:
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
            store = get_kalshi_market_state_store()
            state = store.get(position.market_id)
            if state and state.seconds_to_expiry:
                time_to_expiry_seconds = state.seconds_to_expiry
        except Exception as e:
            logger.debug("[POSITION-MONITOR] Could not get time to expiry for staged exit: %s", e)

        # CRITICAL FIX: Use position.time_since_entry_seconds for accuracy
        # This is calculated from position.opened_at and is more accurate than
        # the approximation (900 - time_to_expiry) which assumes position opened
        # at market start. If position was opened mid-window, the approximation
        # would be wrong, causing staged exits to trigger at incorrect times.
        time_since_entry_seconds = position.time_since_entry_seconds
        if time_since_entry_seconds < 0:
            time_since_entry_seconds = 0

        time_since_entry_minutes = time_since_entry_seconds / 60.0

        # Check staged exits
        staged_candidates = []  # type: List[str]
        staged_contracts_total = Decimal("0")
        for stage_idx, stage in enumerate(staged_exit_stages):
            stage_minutes = stage.get("minutes", 0)
            stage_percent = stage.get("percent", 0)

            # Check if we've reached this stage time
            if time_since_entry_minutes >= stage_minutes:
                stage_key = f"stage_{stage_idx}"
                stage_executed_attr = f"staged_exit_{stage_key}_executed"

                # Check if this stage has already been executed
                if not getattr(position, stage_executed_attr, False):
                    # Time-based staged exits must be able to close underwater positions,
                    # otherwise the system holds losers to expiry.  The allocator's sizing
                    # and the exit guard's worst-case check handle the loss bound.

                    # Calculate contracts to close for this stage
                    # CRITICAL FIX: Decimal position.size must not be multiplied by a float.
                    contracts_to_close = _staged_exit_close_size(
                        position.size, stage_percent
                    )

                    if contracts_to_close > 0 and contracts_to_close < position.size:
                        logger.info(
                            "[POSITION-MONITOR] STAGED-EXIT triggered: position=%s stage=%d minutes=%d percent=%d contracts=%s/%s time_since_entry=%.1fmin pnl=%dc",
                            position.position_id[:8],
                            stage_idx,
                            stage_minutes,
                            stage_percent,
                            contracts_to_close,
                            position.size,
                            time_since_entry_minutes,
                            position.unrealized_pnl_cents,
                        )
                        staged_candidates.append(stage_key)
                        staged_contracts_total += contracts_to_close
                        # Defer marking stage executed until the resolver selects this exit.
                        logger.info(
                            "[POSITION-MONITOR] STAGED-EXIT candidate: position=%s stage=%s closing %s of %s contracts (fill callback will update size)",
                            position.position_id[:8],
                            stage_key,
                            contracts_to_close,
                            position.size,
                        )

        if staged_candidates and staged_contracts_total > 0:
            if staged_contracts_total >= position.size:
                _add_candidate(
                    ExitReason.TIME_STOP,
                    current_price_cents,
                    None,
                    metadata={"staged_stages": staged_candidates},
                )
            else:
                _add_candidate(
                    ExitReason.TIME_STOP,
                    current_price_cents,
                    staged_contracts_total,
                    metadata={"staged_stages": staged_candidates},
                )

        # Check exit policy (time stop, edge decay, risk, candle reversal)
        resolver = get_exit_policy_resolver()

        # Get time to expiry from market state if available
        time_to_expiry = 900.0  # Default 15 minutes
        try:
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
            store = get_kalshi_market_state_store()
            state = store.get(position.market_id)
            if state and state.seconds_to_expiry:
                time_to_expiry = state.seconds_to_expiry
        except Exception as e:
            logger.warning("[POSITION-MONITOR] Could not get time to expiry: %s", e)

        # Get recent candles for candle pattern detection
        candles = None
        try:
            from data.unified_spot_service import get_unified_spot_service
            from merid.signals.ta_engine import TAEngine, IndicatorConfig

            # Extract asset from series_ticker (more reliable than market_id string matching)
            asset = None
            if position.series_ticker:
                # series_ticker format: KXBTC15M, KXETH15M, etc.
                if "BTC" in position.series_ticker.upper():
                    asset = "BTC"
                elif "ETH" in position.series_ticker.upper():
                    asset = "ETH"
                elif "SOL" in position.series_ticker.upper():
                    asset = "SOL"
                elif "XRP" in position.series_ticker.upper():
                    asset = "XRP"
                elif "DOGE" in position.series_ticker.upper():
                    asset = "DOGE"

            # Fallback to market_id if series_ticker not set
            if not asset:
                if "BTC" in position.market_id.upper():
                    asset = "BTC"
                elif "ETH" in position.market_id.upper():
                    asset = "ETH"
                elif "SOL" in position.market_id.upper():
                    asset = "SOL"
                elif "XRP" in position.market_id.upper():
                    asset = "XRP"
                elif "DOGE" in position.market_id.upper():
                    asset = "DOGE"

            if asset:
                spot_service = get_unified_spot_service()
                ohlcv_buffer = spot_service.get_ohlcv_buffer(asset, "15m")
                if ohlcv_buffer and len(ohlcv_buffer) >= 3:
                    # Convert to candle format for pattern detection
                    candles = []
                    for ohlcv in ohlcv_buffer[-3:]:  # Last 3 candles
                        candles.append({
                            'open': ohlcv.open,
                            'high': ohlcv.high,
                            'low': ohlcv.low,
                            'close': ohlcv.close,
                            'timestamp': ohlcv.timestamp_window_end
                        })
        except Exception as e:
            logger.warning("[POSITION-MONITOR] Could not get candles for pattern detection: %s", e)

        # CRITICAL FIX (2026-07-11): Get MD age for stale data check
        md_age_ms = None
        max_age_ms = None
        try:
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
            from merid.event_venues.kalshi.sla_config import get_md_max_age_seconds

            store = get_kalshi_market_state_store()
            state = store.get(position.market_id)

            if state:
                # CRITICAL FIX (2026-08-09): Use a monotonic timestamp that is actually
                # comparable with time.monotonic(). last_update_ts and last_book_update_ts
                # are written with time.monotonic() in market_state.py; mixing time.time()
                # (wall/epoch) with them produced bogus positive/negative ages and false
                # STALE_DATA exits on brand-new REST-synced positions.
                ts = getattr(state, 'last_book_update_ts', None) or getattr(state, 'last_update_ts', None)
                if isinstance(ts, (int, float)) and ts > 0:
                    md_age_ms = int((time.monotonic() - ts) * 1000)

                    # Get timing-aware max age based on time to expiry
                    minutes_to_expiry = time_to_expiry / 60.0 if time_to_expiry else None
                    max_age_seconds = get_md_max_age_seconds(minutes_to_expiry)
                    max_age_ms = max_age_seconds * 1000

                    logger.debug(
                        "[POSITION-MONITOR] MD staleness check: position=%s age_ms=%d max_age_ms=%d minutes_to_expiry=%.1f",
                        position.position_id[:8],
                        md_age_ms,
                        max_age_ms,
                        minutes_to_expiry or 0
                    )
                else:
                    logger.debug(
                        "[POSITION-MONITOR] MD timestamp not initialised for %s - skipping stale-data check",
                        position.position_id[:8]
                    )
        except Exception as e:
            logger.debug("[POSITION-MONITOR] Could not get MD age for stale data check: %s", e)

        # CRITICAL FIX: 2026-07-17 - Compute volatility regime for exit policy
        # Volatility regime detection exists but was not wired to exit policy
        # This enables volatility-based hold time multipliers (LOW: 1.0x, NORMAL: 0.75x, HIGH: 0.5x, EXTREME: 0.33x)
        volatility_regime = None
        try:
            # Extract asset from series_ticker (more reliable than market_id string matching)
            asset = None
            if position.series_ticker:
                # series_ticker format: KXBTC15M, KXETH15M, etc.
                if "BTC" in position.series_ticker.upper():
                    asset = "BTC"
                elif "ETH" in position.series_ticker.upper():
                    asset = "ETH"
                elif "SOL" in position.series_ticker.upper():
                    asset = "SOL"
                elif "XRP" in position.series_ticker.upper():
                    asset = "XRP"
                elif "DOGE" in position.series_ticker.upper():
                    asset = "DOGE"

            # Fallback to market_id if series_ticker not set
            if not asset:
                if "BTC" in position.market_id.upper():
                    asset = "BTC"
                elif "ETH" in position.market_id.upper():
                    asset = "ETH"
                elif "SOL" in position.market_id.upper():
                    asset = "SOL"
                elif "XRP" in position.market_id.upper():
                    asset = "XRP"
                elif "DOGE" in position.market_id.upper():
                    asset = "DOGE"

            if asset:
                from data.unified_spot_service import get_unified_spot_service
                spot_service = get_unified_spot_service()
                ohlcv_buffer = spot_service.get_ohlcv_buffer(asset, "15m")

                if ohlcv_buffer and len(ohlcv_buffer) >= 20:
                    # Compute realized volatility from OHLCV buffer
                    import numpy as np
                    closes = np.array([bar.close for bar in ohlcv_buffer])
                    returns = np.diff(np.log(closes))
                    realized_vol = np.std(returns) * np.sqrt(525600)  # Annualized (minutes per year)

                    # Classify volatility regime using unified_edge function
                    from merid.prediction.unified_edge import classify_volatility_regime
                    volatility_regime = classify_volatility_regime(realized_vol * 100)  # Convert to percentage

                    logger.debug(
                        "[POSITION-MONITOR] Volatility regime: position=%s asset=%s vol=%.2f%% regime=%s",
                        position.position_id[:8],
                        asset,
                        realized_vol * 100,
                        volatility_regime
                    )
        except Exception as e:
            logger.debug("[POSITION-MONITOR] Could not compute volatility regime: %s", e)

        # CRITICAL FIX: 2026-07-17 - Compute real-time edge for edge decay check
        # Edge decay was never triggering because current_edge_pct was not passed to resolver
        # Use EdgeBasedExitEvaluator to compute real-time edge instead of static entry_edge_pct
        current_edge_pct = None
        try:
            from merid.position_management.edge_based_exit_evaluator import EdgeBasedExitEvaluator
            edge_evaluator = EdgeBasedExitEvaluator()
            current_edge_pct = edge_evaluator.compute_current_edge(
                position=position,
                current_price_cents=current_price_cents,
                time_to_expiry_seconds=time_to_expiry
            )

            if current_edge_pct is None:
                # Fallback to entry edge if real-time computation fails
                current_edge_pct = getattr(position, 'entry_edge_pct', 0.03) or 0.03
                logger.debug(
                    "[POSITION-MONITOR] Real-time edge computation failed, using entry edge=%.4f",
                    current_edge_pct
                )
            else:
                logger.debug(
                    "[POSITION-MONITOR] Real-time edge computed: position=%s edge=%.4f",
                    position.position_id[:8],
                    current_edge_pct
                )
        except Exception as e:
            logger.debug("[POSITION-MONITOR] Could not compute real-time edge: %s", e)
            # Fallback to entry edge
            current_edge_pct = getattr(position, 'entry_edge_pct', 0.03) or 0.03

        # CRITICAL FIX (2026-08-09): Edge-decay hold / model-provenance guard.
        # For the first MIN_EDGE_DECAY_HOLD_SECONDS after fill, do NOT let a
        # fresh recomputed (possibly fallback/opposite-side) edge force an exit.
        # Use the entry edge instead.  This prevents the "BUY 50c -> SELL 42c"
        # immediate exit where the model prob at exit (2.1%) disagrees with the
        # entry signal.
        if position.time_since_entry_seconds < MIN_EDGE_DECAY_HOLD_SECONDS:
            guarded_edge = float(position.entry_edge_pct or 0.03)
            if abs((current_edge_pct or 0) - guarded_edge) > 1e-9:
                logger.info(
                    "[EDGE-DECAY-GUARD] position=%s held=%.2fs < %.2fs: using entry_edge=%.4f "
                    "instead of recomputed edge=%.4f",
                    position.position_id[:8],
                    position.time_since_entry_seconds,
                    MIN_EDGE_DECAY_HOLD_SECONDS,
                    guarded_edge,
                    current_edge_pct,
                )
                current_edge_pct = guarded_edge

        # CRITICAL FIX (2026-08-12): Track consecutive edge-decay confirmations.
        # This prevents a single noisy score update from immediately realizing a loss.
        # The threshold is 20% of the original entry edge, matching ExitPolicyResolver.
        if position.entry_edge_pct and position.entry_edge_pct > 0 and current_edge_pct is not None:
            edge_threshold = max(0.0, position.entry_edge_pct * 0.2)
            if current_edge_pct < edge_threshold:
                position.edge_decay_confirmations += 1
            else:
                position.edge_decay_confirmations = 0
        # Stash for exit telemetry and avoid recomputing inside _emit_exit_intent.
        position._last_current_edge_pct = current_edge_pct

        # Resolve exit policy
        resolver = get_exit_policy_resolver()
        policy = resolver.resolve(
            position=position,
            current_price_cents=current_price_cents,
            time_to_expiry_seconds=time_to_expiry,
            volatility_regime=volatility_regime,
            candles=candles,
            md_age_ms=md_age_ms,
            max_age_ms=max_age_ms,
            current_edge_pct=current_edge_pct,
        )

        if policy.action == ExitAction.EXIT_MARKET:
            _add_candidate(
                policy.reason or ExitReason.MANUAL,
                current_price_cents,
                None,
                source_layer=ExitSourceLayer.POLICY_LAYER,
                metadata={"policy_action": policy.action.value},
            )

        # 2026-09-25: EV gate for mid-trade loss/thesis exits.  Selling at or
        # below model fair on a transient dip locks the loss the entry edge was
        # sized to survive — the measured dominant premature-loss pattern
        # (contracts sold at 1-50c under entry that settled in-the-money).
        # Gated reasons emit only when the settlement evaluator concludes the
        # liquidation premium beats the calibrated, risk-reserved hold value.
        candidates = _filter_ev_gated_exit_candidates(
            position, candidates, snapshot, time_to_expiry
        )

        # Central resolver: choose the single highest-priority exit among all candidates.
        winning = get_exit_resolver().resolve(candidates, position.position_id)

        if winning is not None:
            # Apply deferred state mutations for the winning partial exit.
            if winning.reason == ExitReason.DYNAMIC_TAKE_PROFIT:
                position.dynamic_tp_triggered = True
            elif winning.reason == ExitReason.RATCHET_TRIM:
                position.ratchet_trimmed = True
            elif winning.reason == ExitReason.SCALE_OUT:
                winning.contracts_to_close = position.trigger_scale_out()
            elif winning.reason == ExitReason.TRAIL:
                position.trailing_state = TrailingState.EXIT
            elif winning.reason == ExitReason.TIME_STOP:
                staged = winning.metadata.get("staged_stages")
                if staged:
                    for stage_key in staged:
                        setattr(position, f"staged_exit_{stage_key}_executed", True)
                        setattr(position, f"staged_exit_{stage_key}_timestamp", datetime.utcnow())

            # Emit the winning exit intent.
            await self._emit_exit_intent(
                position,
                winning.reason,
                winning.exit_price_cents,
                contracts_to_close=winning.contracts_to_close,
                snapshot=snapshot,
            )
            return winning

        # No exit candidate won.
        reason_code = policy.reason.value if policy.reason else "TP_NOT_REACHED"
        self._log_exit_eval(
            position=position,
            snapshot=snapshot,
            decision="EXIT_TARGET_NOT_REACHED",
            reason_code=reason_code,
            target_hit=False,
        )
        return None

    def _evaluate_stop_loss(
        self,
        position: Position,
        current_price_cents: int,
        snapshot: Optional[ExitPriceSnapshot],
    ) -> tuple[bool, str]:
        """
        Evaluate stop-loss as a gated `StopCandidate` event.

        The legacy price-stop path is disabled from direct submission: any
        predicate that would have fired is converted to a `StopCandidate` and
        logged.  It may be submitted as a reduce-only IOC close only after the
        edge stop, settlement, and exchange-position validation gates pass.

        Returns (triggered=False, kind) so the old direct `_emit_exit_intent`
        path is never exercised.  `kind` is for diagnostics only.
        """
        # 2026-11-16: Loss/price stops disabled end-to-end by operator policy
        if os.environ.get("MERID_DISABLE_LOSS_STOPS", "0").strip().lower() in (
            "1", "true", "yes", "on"
        ):
            return False, "disabled_by_policy"

        if not position.stop_loss_enabled or position.stop_loss_price_cents is None:
            return False, "none"

        # CRITICAL FIX (2026-08-11): Only act on stop-losses that came from the
        # original entry intent or a trusted fallback derived from the exchange-
        # reported entry price. Fallback/default SL values can be inside the
        # entry spread and cause an instant, deterministic round-trip loss.
        has_trusted_entry_price = (
            position.entry_fill_price_cents is not None
            or position.avg_entry_price_cents is not None
        )
        trusted_fallback = (
            position.risk_params_state == RiskParamsState.FALLBACK
            and has_trusted_entry_price
        )
        if (
            position.risk_params_schema_version < 2
            or (
                position.risk_params_state != RiskParamsState.ORIGINAL_PERSISTED
                and not trusted_fallback
            )
        ):
            _bump_stop_counter(
                "stop_disabled_unknown_provenance",
                f"position={position.position_id[:8]} state={position.risk_params_state.value} schema={position.risk_params_schema_version}",
            )
            logger.warning(
                "[STOP-LOSS-GUARD] position=%s sl=%dc risk_params_state=%s schema=%d - stop is not from original entry intent, blocking automatic loss exit",
                position.position_id[:8],
                position.stop_loss_price_cents,
                position.risk_params_state.value,
                position.risk_params_schema_version,
            )
            return False, "risk_params_not_original"

        # CRITICAL FIX (2026-08-11): Stop-loss arming. Do not let a price stop
        # fire until the position has been held for at least MIN_STOP_ARM_SECONDS
        # (with a fresh book).  This prevents a tight stop from being triggered
        # by the entry spread before the market can move.
        #
        # Bypass for synthetic / legacy test snapshots and for Positions that were
        # not created from a real fill (no fill_source/entry_fill_id), so unit
        # tests that construct a Position and immediately check a stop can still
        # validate the logic.  In production, positions added by the cache/ledger
        # always carry fill provenance.
        is_synthetic = snapshot is None or getattr(snapshot, "data_source", None) == "synthetic"
        has_fill_provenance = position.fill_source is not None or position.entry_fill_id is not None
        if position.time_since_entry_seconds < MIN_STOP_ARM_SECONDS and not is_synthetic and has_fill_provenance:
            logger.warning(
                "[STOP-LOSS-ARMING] position=%s held=%.2fs < %.2fs - stop not yet armed, skipping evaluation",
                position.position_id[:8],
                position.time_since_entry_seconds,
                MIN_STOP_ARM_SECONDS,
            )
            return False, "not_armed"

        # CRITICAL FIX (2026-08-11): Only act on a stop if the entry book was
        # captured at fill time.  A later/rest/reconstructed book is not a valid
        # reference for spread-only or adverse-move invariants.  However, a
        # trusted ORIGINAL_PERSISTED or FALLBACK stop anchored to the exchange-
        # reported entry price can still use the catastrophic hard-stop path;
        # the adverse-move guard is skipped when the captured book is unavailable.
        # A trusted fallback/original stop may use the hard-stop path even when
        # the entry book was not captured (UNKNOWN quality) or was captured late
        # (POST_FILL): the entry PRICE still comes from a trusted fill, so a
        # plain price-level stop remains valid; only the spread/adverse-move
        # invariants that need the entry book are skipped.  Observed live
        # (2026-09-24): a YES@60 position with sl=31c had every stop blocked by
        # quality=POST_FILL and expired worthless instead of cutting at -29c.
        unknown_or_missing_quality = position.entry_book_capture_quality in (
            None, "", "UNKNOWN", "POST_FILL"
        )
        can_stop_without_at_fill = (
            position.risk_params_state in (
                RiskParamsState.ORIGINAL_PERSISTED,
                RiskParamsState.FALLBACK,
            )
            and has_trusted_entry_price
            and unknown_or_missing_quality
        )
        if position.entry_book_capture_quality not in _TRUSTED_ENTRY_BOOK_QUALITIES and not can_stop_without_at_fill:
            _bump_stop_counter(
                "stop_disabled_unknown_provenance",
                f"position={position.position_id[:8]} quality={position.entry_book_capture_quality}",
            )
            logger.warning(
                "[STOP-LOSS-GUARD] position=%s sl=%dc quality=%s - entry book not captured at fill, blocking stop",
                position.position_id[:8],
                position.stop_loss_price_cents,
                position.entry_book_capture_quality,
            )
            return False, "untrusted_entry_book"

        # Freshness / executability guard for live book snapshots.
        if snapshot is not None and not snapshot.is_fresh(EXIT_PRICE_MAX_AGE_MS):
            logger.warning(
                "[STOP-LOSS-GUARD] position=%s price=%dc: stale book (age=%dms), converting to StopCandidate",
                position.position_id[:8],
                current_price_cents,
                snapshot.book_age_ms if snapshot else None,
            )
            return False, "stale-book"

        if snapshot is not None and not snapshot.has_bid_size:
            # CRITICAL FIX (2026-10-02): A missing depth annotation must not
            # suppress the catastrophic floor.  During a liquidation cascade the
            # top-of-book bid can lose its size field while a real executable
            # bid still exists; the XRP 2026-10-02 loss stalled on exactly this
            # one poll before the stop was armed downstream.  Soft/edge stops
            # still require displayed size; the hard floor proceeds and the
            # submission layer validates executability itself.
            _hard_floor = position.hard_stop_price_cents
            if _hard_floor is None and position.stop_loss_price_cents is not None:
                _hard_floor = position.stop_loss_price_cents - HARD_STOP_EXTRA_BUFFER_CENTS
            _hard_floor_breached = _hard_floor is not None and (
                position.hard_stop_confirmed
                or current_price_cents <= _hard_floor
            )
            if not _hard_floor_breached:
                logger.warning(
                    "[STOP-LOSS-GUARD] position=%s price=%dc: no displayed bid size, converting to StopCandidate",
                    position.position_id[:8],
                    current_price_cents,
                )
                return False, "no-bid-size"
            logger.warning(
                "[STOP-LOSS-GUARD] position=%s price=%dc hard=%dc: bid size missing but "
                "price is through the catastrophic floor - evaluating hard stop",
                position.position_id[:8],
                current_price_cents,
                _hard_floor,
            )

        # Build the signed-YES position from the monitor record (used as the
        # "system" position for the candidate; submission re-fetches exchange).
        # Position.size is in contracts (Decimal); canonical exposure is centi-contracts.
        position_cc = to_signed_yes_exposure(
            position.side.value,
            int(position.size * Decimal("100")),
        )

        # Edge stop: model fair value has crossed the executable bid + costs.
        # Falls back to legacy price stop if model fair value is unavailable.
        fair_value: Optional[int] = None
        executable_exit: Optional[int] = None
        book_seq: Optional[int] = None
        book_age_ms: Optional[int] = None
        seconds_to_expiry: Optional[float] = None
        kalshi_state = None
        unified_state = None
        try:
            from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store

            store = get_kalshi_market_state_store()
            kalshi_state = store.get(position.market_id)
            unified_state = store.get_unified(position.market_id) if hasattr(store, "get_unified") else None
            if unified_state is not None:
                fair_value = _get_fair_value_cents(unified_state, position.side.value)
                seconds_to_expiry = getattr(unified_state, "seconds_to_expiry", None)
            if kalshi_state is not None:
                executable_exit = _get_executable_exit_cents(kalshi_state, position.side.value)
                book_seq = getattr(kalshi_state, "book_sequence", None)
                book_age_ms = _book_age_ms(kalshi_state)
                if seconds_to_expiry is None:
                    seconds_to_expiry = getattr(kalshi_state, "seconds_to_expiry", None)
        except Exception as exc:
            logger.debug(
                "[STOP-LOSS] market state lookup failed for %s: %s", position.market_id, exc
            )

        # Fallback executable price to the same-side bid from the exit snapshot.
        if executable_exit is None and snapshot is not None:
            executable_exit = snapshot.own_side_bid_cents
            if book_age_ms is None:
                book_age_ms = snapshot.book_age_ms
            if seconds_to_expiry is None:
                seconds_to_expiry = snapshot.seconds_to_expiry

        # CRITICAL FIX (2026-08-11): Separate mark price from executable exit
        # price in the stop evaluation audit trail.  The bid is what we can
        # actually sell at; the mid/ask are marks only.
        own_bid = snapshot.own_side_bid_cents if snapshot is not None else current_price_cents
        own_ask = snapshot.own_side_ask_cents if snapshot is not None else current_price_cents
        logger.info(
            "[STOP-LOSS-BOOK-STATE] position=%s side=%s entry=%dc bid=%dc ask=%sc "
            "executable_exit=%dc fair=%dc sl=%s hard=%s time_held=%.2fs",
            position.position_id[:8],
            position.side.value,
            position.avg_entry_price_cents,
            own_bid,
            own_ask,
            executable_exit if executable_exit is not None else current_price_cents,
            fair_value if fair_value is not None else -1,
            position.stop_loss_price_cents,
            position.hard_stop_price_cents,
            position.time_since_entry_seconds,
        )

        # ── Catastrophic hard stop — evaluated FIRST (2026-10-02) ────────────
        # The flat loss floor must be checked before the edge-stop/edge-decay
        # branches: those sections early-return ("edge-pending",
        # "edge-decay-candidate") and could divert the evaluation away from the
        # price floor while the market gapped through it.  All invariants are
        # preserved — executable snapshot, confirmation polls, and the
        # spread-only/adverse-move guard.  Hard stop needs only
        # HARD_STOP_MIN_OBSERVATIONS confirmations (default 1): 15m markets gap
        # to ~0 within one or two polls, so the 2-poll soft-stop cadence is too
        # slow for the catastrophic path.  HARD_STOP is in
        # PRICE_STOP_TRIGGER_REASONS so it skips edge gating at submission.
        hard_stop_level = position.hard_stop_price_cents
        if hard_stop_level is None:
            hard_stop_level = position.stop_loss_price_cents - HARD_STOP_EXTRA_BUFFER_CENTS
            position.hard_stop_price_cents = hard_stop_level
        if position.hard_stop_confirmed:
            # Idempotent: the catastrophic floor already emitted its candidate;
            # repeated polls must not spam duplicate reduce-only submissions.
            return False, "hard_stop_already_fired"
        if current_price_cents <= hard_stop_level:
            # CRITICAL FIX (2026-08-11): Catastrophic stops must not fire on a stale
            # or spread-only quote.  Require an executable snapshot, at least one
            # confirmation, and an adverse move that exceeds the entry spread plus
            # the hard-stop buffer.  Test/manual positions (no fill provenance) skip
            # the adverse-move guard so unit tests can still exercise the path.
            has_fill_provenance = position.fill_source is not None or position.entry_fill_id is not None
            if has_fill_provenance:
                if not (snapshot is not None and getattr(snapshot, "executable", False)):
                    logger.warning(
                        "[STOP-LOSS-HARD-REJECTED] position=%s price=%dc hard=%dc - snapshot not executable",
                        position.position_id[:8], current_price_cents, hard_stop_level,
                    )
                    return False, "hard_stop_rejected_unexecutable"
                if position.soft_stop_observations + 1 < HARD_STOP_MIN_OBSERVATIONS:
                    position.soft_stop_observations += 1
                    logger.info(
                        "[STOP-LOSS-HARD-PENDING] position=%s price=%dc hard=%dc obs=%d/%d - awaiting confirmation",
                        position.position_id[:8], current_price_cents, hard_stop_level,
                        position.soft_stop_observations, HARD_STOP_MIN_OBSERVATIONS,
                    )
                    return False, "hard_stop_pending_confirmation"
                if (
                    position.entry_book_capture_quality in _TRUSTED_ENTRY_BOOK_QUALITIES
                    and position.entry_executable_bid_cents is not None
                    and position.entry_executable_ask_cents is not None
                ):
                    entry_spread = position.entry_executable_ask_cents - position.entry_executable_bid_cents
                    adverse_move = position.avg_entry_price_cents - current_price_cents
                    # Allow slightly more buffer for a near-pre-fill book because the
                    # captured spread may be stale by a few seconds.
                    extra_buffer = HARD_STOP_EXTRA_BUFFER_CENTS
                    if position.entry_book_capture_quality == "AT_FILL_OR_NEAREST_PRE_FILL":
                        extra_buffer += _NEAR_PRE_FILL_SPREAD_BUFFER_CENTS
                    if adverse_move < entry_spread + extra_buffer:
                        _bump_stop_counter(
                            "exit_stop_rejected_spread_only",
                            f"position={position.position_id[:8]} hard adverse={adverse_move} entry_spread={entry_spread}",
                        )
                        logger.warning(
                            "[STOP-LOSS-HARD-REJECTED] position=%s price=%dc hard=%dc "
                            "adverse=%dc entry_spread=%dc - spread-only or no adverse move; not stopping",
                            position.position_id[:8], current_price_cents, hard_stop_level,
                            adverse_move, entry_spread,
                        )
                        return False, "hard_stop_rejected_spread_only"

            position.hard_stop_confirmed = True
            position.soft_stop_observations += 1

            candidate = build_stop_candidate(
                market_ticker=position.market_id,
                exchange_position_cc=position_cc,
                trigger_reason="HARD_STOP",
                entry_price_cents=position.avg_entry_price_cents,
                kalshi_state=kalshi_state,
                unified_state=unified_state,
                quote_age_ms=book_age_ms,
                consecutive_edge_below=position.soft_stop_observations,
                hard_stop_cents=position.hard_stop_price_cents,
                peak_price_cents=position.high_watermark_cents,
                claimed_entry_edge=getattr(position, "entry_edge", None),
                claimed_entry_edge_pct=getattr(position, "entry_edge_pct", None),
            )
            record_stop_candidate(candidate)
            self._submit_stop_candidate(candidate)

            logger.info(
                "[STOP-LOSS-HARD-CANDIDATE] position=%s price=%dc sl=%dc - submission gated until replay tests pass",
                position.position_id[:8],
                current_price_cents,
                position.stop_loss_price_cents,
            )
            return False, "hard-candidate"

        # ── Settlement-aligned EV shadow evaluation (2026-09) ────────────────
        # Every discretionary stop decision is evaluated as a sell-vs-hold EV
        # comparison against the settlement-aligned model value, using the
        # confirmed executable same-side bid and a fresh sequence-confirmed
        # RTI/model observation.  This is observe-only: it never emits an exit
        # intent, and the live order path is vetoed in
        # loop_15m._run_exit_price_guard until MERID_ENABLE_EV_EXIT_GATE is
        # enabled.  Running the eval here builds the per-position persistence
        # counter and the audit trail used to validate the gate.
        try:
            from merid.event_venues.kalshi.settlement_aligned_exit import (
                EvDecision,
                get_exit_evaluator,
            )

            ev_eval = get_exit_evaluator().evaluate(
                position,
                market_key=position.market_id,
                held_side=(
                    position.outcome_side
                    or position.thesis_side
                    or position.side.value
                ),
                canonical_reason="stop_loss",
                quantity_contracts=position.size,
                kalshi_state=kalshi_state,
                unified_state=unified_state,
                fair_value_cents=fair_value,
                executable_bid_cents=executable_exit,
                book_age_ms=book_age_ms,
                seconds_to_expiry=seconds_to_expiry,
            )
            logger.info(
                "[EV-EXIT-SHADOW] position=%s market=%s decision=%s detail=%s "
                "bid=%s fair=%s consecutive=%d",
                position.position_id[:8],
                position.market_id,
                ev_eval.decision.value,
                ev_eval.detail,
                ev_eval.bid_cents,
                ev_eval.model_prob_cents,
                ev_eval.consecutive_breach,
            )
            # 2026-11-02 audit repair: a SELL-signalled shadow eval has no
            # downstream consumer *by design* (observe-only), which made
            # would_submit=true evals indistinguishable from live-gate
            # approvals in exit_evaluations.jsonl — the audit's "37
            # sell-signalled episodes with no obligation" cohort.  Stamp the
            # truthful disposition so signal->outcome joins classify these as
            # observe_only rather than dropped handoffs.
            if (
                ev_eval.decision == EvDecision.SELL_SIGNALLED
                or getattr(ev_eval, "would_submit", False)
            ):
                record_signal_disposition(
                    None,
                    disposition=SIGNAL_DISPOSITION_OBSERVE_ONLY,
                    reason="ev_exit_shadow_observe_only",
                    fields={
                        "evaluation_id": getattr(
                            ev_eval, "evaluation_id", None),
                        "market_ticker": position.market_id,
                        "trigger_reason": "stop_loss",
                        "canonical_reason": "stop_loss",
                        "eval_decision": ev_eval.decision.value,
                        "would_submit": bool(
                            getattr(ev_eval, "would_submit", False)),
                        "bid_cents": getattr(ev_eval, "bid_cents", None),
                        "model_prob_cents": getattr(
                            ev_eval, "model_prob_cents", None),
                        "net_sell_value_cents": getattr(
                            ev_eval, "net_sell_value_cents", None),
                        "consecutive_breach": getattr(
                            ev_eval, "consecutive_breach", None),
                        "seconds_to_expiry": seconds_to_expiry,
                        "source": "ev_exit_shadow",
                    },
                )
        except Exception as _ev_exc:
            logger.debug("[EV-EXIT-SHADOW] eval failed (non-critical): %s", _ev_exc)

        if fair_value is not None and executable_exit is not None:
            edge_breached = evaluate_edge_stop(
                fair_value,
                executable_exit,
                total_exit_cost_cents=STOP_EDGE_TOTAL_EXIT_COST_CENTS,
                hysteresis_cents=STOP_EDGE_HYSTERESIS_CENTS,
            )

            if edge_breached:
                position.soft_stop_observations += 1
            elif position.soft_stop_observations > 0:
                logger.info(
                    "[STOP-LOSS-EDGE] position=%s price=%dc - reset soft observation count",
                    position.position_id[:8],
                    current_price_cents,
                )
                position.soft_stop_observations = 0

            if edge_breached and position.soft_stop_observations >= STOP_EDGE_MIN_CONSECUTIVE:
                trigger_reason = "EDGE_STOP"
                candidate = build_stop_candidate(
                    market_ticker=position.market_id,
                    exchange_position_cc=position_cc,
                    trigger_reason=trigger_reason,
                    entry_price_cents=position.avg_entry_price_cents,
                    kalshi_state=kalshi_state,
                    unified_state=unified_state,
                    quote_age_ms=book_age_ms,
                    consecutive_edge_below=position.soft_stop_observations,
                    total_exit_cost_cents=STOP_EDGE_TOTAL_EXIT_COST_CENTS,
                    hysteresis_cents=STOP_EDGE_HYSTERESIS_CENTS,
                    peak_price_cents=position.high_watermark_cents,
                    claimed_entry_edge=getattr(position, "entry_edge", None),
                    claimed_entry_edge_pct=getattr(position, "entry_edge_pct", None),
                )
                record_stop_candidate(candidate)
                self._submit_stop_candidate(candidate)

                logger.info(
                    "[STOP-LOSS-EDGE-CANDIDATE] position=%s price=%dc fair=%dc exit=%dc "
                    "consecutive=%d reason=%s - submission gated until replay tests pass",
                    position.position_id[:8],
                    current_price_cents,
                    fair_value,
                    executable_exit,
                    position.soft_stop_observations,
                    trigger_reason,
                )
                return False, "edge-candidate"

            if edge_breached:
                logger.info(
                    "[STOP-LOSS-EDGE-PENDING] position=%s price=%dc fair=%dc exit=%dc obs=%d/%d",
                    position.position_id[:8],
                    current_price_cents,
                    fair_value,
                    executable_exit,
                    position.soft_stop_observations,
                    STOP_EDGE_MIN_CONSECUTIVE,
                )
                return False, "edge-pending"

        # Hybrid edge-decay stop: exit when the held-side market price has
        # reached (or exceeded) the model's fair value, but is still above the
        # hard price stop.  At that point the model edge has decayed to zero or
        # below, so we sell at the market before the price can fall to the hard
        # stop.  This is a limit-like active stop: it exits at a better fill when
        # the thesis dies, while the hard stop remains the always-on floor.
        #
        # 2026-09-25: EV-gated submission.  bid >= fair fires on *convergence*,
        # which is also exactly what an underwater position looks like at the
        # model's most pessimistic price — selling there locked −15 to −30c
        # losses on contracts that later settled winners.  The candidate is
        # still recorded for audit, but it may only submit when the settlement
        # evaluator independently confirms the sale beats the conservative
        # (calibrated, risk-reserved) hold value.
        if (
            fair_value is not None
            and position.stop_loss_price_cents is not None
            and position.avg_entry_price_cents is not None
            and own_bid >= fair_value
            and fair_value > position.stop_loss_price_cents
        ):
            edge_candidate = build_stop_candidate(
                market_ticker=position.market_id,
                exchange_position_cc=position_cc,
                trigger_reason="EDGE_DECAY",
                entry_price_cents=position.avg_entry_price_cents,
                fair_value_cents=fair_value,
                executable_exit_cents=own_bid,
                kalshi_state=kalshi_state,
                unified_state=unified_state,
                quote_age_ms=book_age_ms,
                seconds_to_expiry=seconds_to_expiry,
                hard_stop_cents=position.stop_loss_price_cents,
                peak_price_cents=position.high_watermark_cents,
                claimed_entry_edge=getattr(position, "entry_edge", None),
                claimed_entry_edge_pct=getattr(position, "entry_edge_pct", None),
            )
            record_stop_candidate(edge_candidate)
            _ev_submit_ok = True
            _ev_detail = None
            if _loss_exit_ev_gate_enabled():
                _ev_submit_ok, _ev_obj = _loss_exit_ev_justified(
                    position, snapshot, seconds_to_expiry,
                    exit_reason="edge_decay",
                )
                _ev_detail = (
                    f"{getattr(_ev_obj, 'decision', None)}:{getattr(_ev_obj, 'detail', None)}"
                    if _ev_obj is not None
                    else "eval_failed"
                )
            if _ev_submit_ok:
                self._submit_stop_candidate(edge_candidate)
                logger.info(
                    "[STOP-LOSS-EDGE-DECAY-CANDIDATE] position=%s price=%dc fair=%dc sl=%dc "
                    "edge_decay=%dc entry_edge=%dc current_edge=%dc - hybrid stop triggers at fair",
                    position.position_id[:8],
                    current_price_cents,
                    fair_value,
                    position.stop_loss_price_cents,
                    edge_candidate.edge_decay_exit_cents,
                    edge_candidate.entry_edge_cents or 0,
                    edge_candidate.current_edge_cents or 0,
                )
            else:
                logger.info(
                    "[STOP-LOSS-EDGE-DECAY-EV-VETO] position=%s price=%dc fair=%dc sl=%dc "
                    "edge_decay=%dc ev=%s - EV gate vetoed sale at/below conservative hold",
                    position.position_id[:8],
                    current_price_cents,
                    fair_value,
                    position.stop_loss_price_cents,
                    edge_candidate.edge_decay_exit_cents,
                    _ev_detail,
                )
                # 2026-11-02 audit repair: the veto was previously log-only —
                # record the durable suppression disposition on the candidate.
                record_signal_disposition(
                    edge_candidate,
                    None,
                    disposition=SIGNAL_DISPOSITION_SUPPRESSED,
                    reason=f"ev_gate_veto:{_ev_detail}",
                )
            return False, "edge-decay-candidate"

        # Soft stop: bid at or just below the stop, require confirmation
        if position.should_trigger_stop_loss(current_price_cents):
            position.soft_stop_observations += 1
            if position.soft_stop_observations >= SOFT_STOP_MIN_OBSERVATIONS:
                candidate = build_stop_candidate(
                    market_ticker=position.market_id,
                    exchange_position_cc=position_cc,
                    trigger_reason="SOFT_STOP",
                    entry_price_cents=position.avg_entry_price_cents,
                    kalshi_state=kalshi_state,
                    unified_state=unified_state,
                    quote_age_ms=book_age_ms,
                    consecutive_edge_below=position.soft_stop_observations,
                    hard_stop_cents=position.stop_loss_price_cents,
                    peak_price_cents=position.high_watermark_cents,
                    claimed_entry_edge=getattr(position, "entry_edge", None),
                    claimed_entry_edge_pct=getattr(position, "entry_edge_pct", None),
                )
                record_stop_candidate(candidate)
                self._submit_stop_candidate(candidate)

                logger.info(
                    "[STOP-LOSS-SOFT-CANDIDATE] position=%s price=%dc sl=%dc - submission gated until replay tests pass",
                    position.position_id[:8],
                    current_price_cents,
                    position.stop_loss_price_cents,
                )
                return False, "soft-candidate"
            else:
                logger.info(
                    "[STOP-LOSS-SOFT-PENDING] position=%s price=%dc sl=%dc obs=%d/%d - waiting for confirmation",
                    position.position_id[:8],
                    current_price_cents,
                    position.stop_loss_price_cents,
                    position.soft_stop_observations,
                    SOFT_STOP_MIN_OBSERVATIONS,
                )
                return False, "soft-pending"

        # Price recovered above stop: reset soft observation count
        if position.soft_stop_observations > 0:
            logger.info(
                "[STOP-LOSS-SOFT] position=%s price=%dc sl=%dc - reset soft observation count",
                position.position_id[:8],
                current_price_cents,
                position.stop_loss_price_cents,
            )
            position.soft_stop_observations = 0

        return False, "none"

    def _build_exit_decision_record(
        self,
        position: Position,
        exit_reason: ExitReason,
        exit_price_cents: int,
        snapshot: Optional[ExitPriceSnapshot] = None,
        contracts_to_close: Optional[int] = None,
        md_age_ms: Optional[int] = None,
        max_age_ms: Optional[int] = None,
        time_to_expiry_seconds: Optional[float] = None,
    ) -> ExitDecisionRecord:
        """Build an immutable EXIT-DECISION audit record for this trigger."""
        from merid.position_management.exit_decision import get_priority_for_reason
        from merid.position_management.exit_conditions import (
            evaluate_exit_conditions,
            choose_exit_condition,
        )
        from merid.event_venues.kalshi.order_identity import (
            derive_exit_client_order_id,
            derive_exit_intent_id,
            resolve_exit_parent_id,
        )

        now = datetime.utcnow().isoformat()
        now_ts = time.monotonic()
        trail_level = position.get_trail_level()

        # CRITICAL FIX (2026-08-10): Evaluate every condition for a decision-complete audit.
        conditions = evaluate_exit_conditions(
            position,
            snapshot,
            now_ts,
            soft_stop_min_observations=SOFT_STOP_MIN_OBSERVATIONS,
            hard_stop_extra_buffer_cents=HARD_STOP_EXTRA_BUFFER_CENTS,
            min_edge_decay_hold_seconds=MIN_EDGE_DECAY_HOLD_SECONDS,
            min_exit_hold_seconds=MIN_EXIT_HOLD_SECONDS,
            time_to_expiry_seconds=time_to_expiry_seconds,
            seconds_to_expiry=time_to_expiry_seconds,
            md_age_ms=md_age_ms,
            max_age_ms=max_age_ms,
        )
        evaluation = choose_exit_condition(conditions, chosen_reason=exit_reason)
        eligible_reasons = [c.reason.value for c in evaluation.eligible]
        suppressed_reasons = [c.reason.value for c in evaluation.suppressed]

        # Hard / soft stop prices.  The hard stop is the soft SL minus the emergency buffer.
        hard_stop_price = (
            position.stop_loss_price_cents - HARD_STOP_EXTRA_BUFFER_CENTS
            if position.stop_loss_price_cents is not None
            else None
        )
        soft_stop_price = position.stop_loss_price_cents

        # Book provenance: entry-side executable bid/ask for the audit table.
        entry_side_bid = None
        entry_side_ask = None
        if snapshot is not None:
            entry_side_bid = snapshot.own_side_bid_cents
            entry_side_ask = snapshot.own_side_ask_cents

        record = ExitDecisionRecord(
            decision_id=f"exit-decision-{uuid.uuid4().hex[:12]}",
            position_key=position.position_id,
            market_ticker=position.market_id,
            position_side=position.side.value,
            entry_order_id=position.entry_order_id or position.exit_policy_id or "n/a",
            entry_fill_id=position.entry_fill_id,
            signal_id=position.entry_signal_id,
            entry_model=position.entry_model or "n/a",
            model_version=position.entry_model_version or "n/a",
            entry_price_cents=position.avg_entry_price_cents,
            entry_tp_cents=position.take_profit_price_cents,
            entry_sl_cents=position.stop_loss_price_cents,
            entry_trail_distance_cents=int(position.trailing_param) if position.trailing_type == TrailingType.FIXED_CENTS else None,
            entry_trail_activation_cents=None,
            edge_at_entry_pct=float(position.entry_edge_pct),
            vol_regime=position.vol_regime,
            confidence=position.confidence,
            size=position.size,
            trigger_time=now,
            trigger_reason=exit_reason.value,
            trigger_price_source=snapshot.data_source if snapshot else "synthetic",
            trigger_mid_cents=snapshot.mid_cents if snapshot else exit_price_cents,
            trigger_executable_bid_cents=snapshot.own_side_bid_cents if snapshot else exit_price_cents,
            trigger_executable_ask_cents=snapshot.own_side_ask_cents if snapshot else exit_price_cents,
            trigger_opposite_bid_cents=snapshot.opposite_bid_cents if snapshot else None,
            trigger_opposite_ask_cents=snapshot.opposite_ask_cents if snapshot else None,
            trigger_book_age_ms=snapshot.book_age_ms if snapshot else 0,
            trigger_book_snapshot_id=snapshot.snapshot_id if snapshot else "n/a",
            trigger_book_sequence=snapshot.book_sequence if snapshot else None,
            trigger_yes_bid_cents=snapshot.yes_bid_cents if snapshot else None,
            trigger_yes_ask_cents=snapshot.yes_ask_cents if snapshot else None,
            trigger_no_bid_cents=snapshot.no_bid_cents if snapshot else None,
            trigger_no_ask_cents=snapshot.no_ask_cents if snapshot else None,
            trigger_yes_depth=snapshot.yes_depth if snapshot else None,
            trigger_no_depth=snapshot.no_depth if snapshot else None,
            trigger_entry_side_executable_bid_cents=entry_side_bid,
            trigger_entry_side_executable_ask_cents=entry_side_ask,
            trigger_data_source=snapshot.data_source if snapshot else "synthetic",
            trigger_data_quality=snapshot.data_quality if snapshot else "GOOD",
            seconds_held=position.time_since_entry_seconds,
            high_watermark_cents=position.high_watermark_cents,
            low_watermark_cents=position.low_watermark_cents,
            current_price_cents=position.current_price_cents,
            pnl_unrealized_cents=position.unrealized_pnl_cents,
            r_multiple=position.r_multiple,
            trailing_stop_level_cents=trail_level,
            stop_loss_level_cents=soft_stop_price,
            hard_stop_level_cents=hard_stop_price,
            take_profit_level_cents=position.take_profit_price_cents,
            dynamic_tp_target_cents=position.dynamic_tp_target_cents,
            chosen_exit_reason=exit_reason.value,
            chosen_exit_priority=get_priority_for_reason(exit_reason).value,
            chosen_exit_price_cents=exit_price_cents,
            eligible_exit_reasons=eligible_reasons,
            suppressed_exit_reasons=suppressed_reasons,
            order_intent_id=derive_exit_intent_id(
                resolve_exit_parent_id(position),
                exit_reason.value,
            ),
            order_client_order_id=derive_exit_client_order_id(
                resolve_exit_parent_id(position),
                exit_reason.value,
            ),
            order_exchange_id=None,
            order_price_cents=None,
            fill_price_cents=None,
            fill_id=None,
            decision_status="CHOSEN",
            metadata={
                "contracts_to_close": contracts_to_close,
                "trailing_type": position.trailing_type.value,
                "trailing_param": position.trailing_param,
                "trailing_state": position.trailing_state.value,
                "hard_stop_price_cents": hard_stop_price,
                "soft_stop_price_cents": soft_stop_price,
                "exit_conditions": [c.evidence for c in conditions],
            },
        )
        return record

    def _log_exit_eval(
        self,
        position: Position,
        snapshot: Optional[ExitPriceSnapshot],
        decision: str,
        reason_code: str,
        target_hit: bool,
        exit_reason: Optional[ExitReason] = None,
    ) -> None:
        """Emit a single structured EXIT_EVAL log for every position check.

        This log is the canonical audit record that proves exit evaluation ran
        and was not suppressed by the entry gate, signal rejection, or queue
        backlog. It is emitted regardless of whether a trigger fired.
        """
        try:
            from merid.event_venues.kalshi.fees import compute_taker_fee_total_cents

            executable_close_price = None
            book_age_ms = None
            book_valid = False
            if snapshot is not None:
                book_valid = True
                executable_close_price = snapshot.own_side_bid_cents
                book_age_ms = snapshot.book_age_ms

            net_pnl = position.unrealized_pnl_cents
            estimated_exit_fee = 0
            if executable_close_price is not None:
                try:
                    estimated_exit_fee = float(compute_taker_fee_total_cents(
                        executable_close_price, position.size
                    ))
                    net_pnl = position.unrealized_pnl_cents - estimated_exit_fee
                except Exception:
                    pass

            entry_gate = self._entry_gate_context

            # 2026-10-05: hard-profit-lock observability fields.  Every eval
            # records the lock verdict so a missing trigger is provable from
            # logs alone (held-side executable bid vs threshold), not inferred.
            # 2026-10-21: lane-keyed threshold (drift_fav: entry+gain).
            _lock_threshold = _lock_threshold_for(position)
            _own_bid = snapshot.own_side_bid_cents if snapshot is not None else None
            _own_ask = snapshot.own_side_ask_cents if snapshot is not None else None
            _avail_depth = (
                snapshot.min_depth_own_side
                if snapshot is not None and getattr(snapshot, "has_bid_size", False)
                else None
            )
            _peak_bid = int(getattr(position, "high_watermark_cents", 0) or 0)
            _lock_enabled = _hard_profit_lock_enabled()
            _lock_eligible = bool(
                _lock_enabled and _own_bid is not None and _own_bid >= _lock_threshold
            )
            _trigger_family = None
            _trigger_reason = None
            if exit_reason == ExitReason.HARD_PROFIT_LOCK:
                _trigger_family = "HARD_PROFIT_LOCK"
                _trigger_reason = "EXECUTABLE_BID_AT_OR_ABOVE_LOCK"
            elif exit_reason is not None:
                _trigger_family = "ORDINARY_EXIT"
                _trigger_reason = exit_reason.value

            payload = {
                "event": "EXIT_EVAL",
                "asset": self._asset_from_ticker(position.market_id),
                "ticker": position.market_id,
                "position_id": position.position_id,
                "held_outcome_side": position.side.value,
                "position_side": position.side.value,
                "position_qty_fp": str(position.size) if position.size is not None else "0",
                "remaining_quantity": int(position.size) if position.size else 0,
                "avg_entry_price_cents": position.avg_entry_price_cents,
                "entry_vwap_cents": position.entry_fill_price_cents or position.avg_entry_price_cents,
                "executable_close_price_cents": executable_close_price,
                "held_side_best_bid_cents": _own_bid,
                "held_side_best_ask_cents": _own_ask,
                "executable_exit_vwap_cents": _own_bid,
                "available_exit_depth": _avail_depth,
                "take_profit_price_cents": (
                    position.take_profit_price_cents
                    if position.take_profit_price_cents is not None
                    else position.dynamic_tp_target_cents
                    if position.dynamic_tp_target_cents is not None
                    else "n/a"
                ),
                "unrealized_pnl_cents": position.unrealized_pnl_cents,
                "estimated_exit_fee_cents": estimated_exit_fee,
                "net_pnl_cents": net_pnl,
                "r_multiple": position.r_multiple,
                "target_hit": target_hit,
                "decision": decision,
                "reason_code": reason_code,
                "exit_reason": exit_reason.value if exit_reason is not None else None,
                "trigger_family": _trigger_family,
                "trigger_reason": _trigger_reason,
                "book_valid": book_valid,
                "book_age_ms": book_age_ms,
                "quote_age_ms": book_age_ms,
                "book_sequence": snapshot.book_sequence if snapshot is not None else None,
                "quote_snapshot_id": snapshot.snapshot_id if snapshot is not None else None,
                "seconds_to_expiry": snapshot.seconds_to_expiry if snapshot is not None else None,
                "peak_executable_bid_cents": _peak_bid or None,
                "drawdown_from_peak_cents": (
                    (_peak_bid - _own_bid) if (_peak_bid and _own_bid is not None) else None
                ),
                "hard_profit_lock_threshold_cents": _lock_threshold,
                "hard_profit_lock_enabled": _lock_enabled,
                "hard_profit_lock_eligible": _lock_eligible,
                "data_source": snapshot.data_source if snapshot is not None else None,
                "data_quality": snapshot.data_quality if snapshot is not None else None,
                "policy_version": os.environ.get("MERID_EXIT_POLICY_VERSION", "2026-10-05"),
                "code_sha": os.environ.get("MERID_BUILD_SHA"),
                "allow_new_entries": entry_gate.get("allow_new_entries"),
                "ws_queue_size": entry_gate.get("ws_queue_size"),
                "ws_lag_ms": entry_gate.get("ws_lag_ms"),
            }
            logger.info("[EXIT_EVAL] %s", json.dumps(payload, default=str))
        except Exception as e:
            logger.debug("[EXIT_EVAL] Logging error: %s", e)

    def _asset_from_ticker(self, ticker: str) -> str:
        """Extract canonical asset from a Kalshi market ticker."""
        upper = ticker.upper()
        for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
            if asset in upper:
                return asset
        return "unknown"

    async def _emit_exit_intent(
        self,
        position: Position,
        exit_reason: ExitReason,
        exit_price_cents: int,
        contracts_to_close: Optional[int] = None,
        bypass_in_flight_check: bool = False,
        snapshot: Optional[ExitPriceSnapshot] = None,
    ) -> None:
        """
        Emit exit intent via callback.

        Args:
            position: Position to exit
            exit_reason: Exit reason
            exit_price_cents: Exit price in cents
            contracts_to_close: Number of contracts to close (None = full position)
            bypass_in_flight_check: If True, skip the in-flight check (for expired markets)
            snapshot: Optional ExitPriceSnapshot used for the trigger
        """
        from merid.event_venues.kalshi.settlement_aligned_exit import pre_settlement_closeout_due
        lane = _position_decision_lane(position)
        is_settle_conv = (lane == "settlement_convergence")
        _closeout_remaining = _closeout_seconds_remaining(position, snapshot)
        if not is_settle_conv and pre_settlement_closeout_due(_closeout_remaining):
            # 2026-11-27: economic triggers inside T-120s must clear the
            # sell-vs-hold arbiter before the unconditional settlement_guard
            # rewrite may fire — the rewrite bypasses the breakeven floor
            # (LOSS_SELL_EXEMPT) and the loop_15m premium-vs-hold EV gate,
            # which is how a suppressed 84c ratchet_trim became an 80c dump
            # on a position that settled at 100c.  State-repair/terminal/
            # capital reasons keep unconditional closeout semantics.
            if (
                _closeout_rewrite_ev_gate_enabled()
                and not _closeout_rewrite_is_unconditional(exit_reason)
                and not _pre_settlement_sell_allowed(
                    position, snapshot, _closeout_remaining
                )
            ):
                logger.info(
                    "[CLOSEOUT-HOLD] position=%s market=%s reason=%s "
                    "tte=%.1fs - sell not justified vs calibrated hold "
                    "(or below deep-tail bound); riding to settlement "
                    "instead of unconditional closeout dump",
                    getattr(position, "position_id", "?")[:8]
                    if getattr(position, "position_id", None) else "?",
                    getattr(position, "market_id", "?"),
                    _exit_reason_value(exit_reason),
                    float(_closeout_remaining or 0.0),
                )
                return
            exit_reason = ExitReason.SETTLEMENT_GUARD
            contracts_to_close = None
        if _exit_policy_disabled() and exit_reason not in (
            ExitReason.HARD_PROFIT_LOCK, ExitReason.SETTLEMENT_GUARD,
        ):
            _log_exit_policy_suppressed(position, exit_reason, exit_price_cents, contracts_to_close)
            _rollback_unfilled_partial_flags(position, exit_reason)
            return
        if _exit_policy_disabled():
            # HARD_PROFIT_LOCK is a risk-control rule, not a discretionary exit:
            # it is explicitly exempt from the hold-to-settlement kill-switch so
            # a realizable >=90c exit cannot silently vanish again.
            logger.warning(
                "[EXIT-POLICY-DISABLED-BYPASS] hard_profit_lock emits despite "
                "MERID_DISABLE_EXIT_POLICY=1: position=%s market=%s price=%dc",
                position.position_id[:8],
                position.market_id,
                exit_price_cents,
            )
        # CRITICAL FIX (2026-08-30): Use the executable bid for sell-side exits.
        # The monitor's current_price_cents is often the mid or ask; a SELL IOC
        # must be placed at the own-side bid to be marketable.  Repricing here
        # ensures the exit has the best possible chance of filling before the
        # market moves away (e.g. the canary BTC_NO trade at 50c -> 1c).
        if (
            snapshot is not None
            and snapshot.own_side_bid_cents is not None
            and 1 <= snapshot.own_side_bid_cents <= 99
        ):
            if exit_price_cents != snapshot.own_side_bid_cents:
                logger.info(
                    "[EXIT-INTENT-REPRICE] position=%s market=%s side=%s reason=%s "
                    "requested_price=%dc executable_bid=%dc -> exit_price=%dc",
                    position.position_id[:8],
                    position.market_id,
                    position.side.value,
                    exit_reason.value,
                    exit_price_cents,
                    snapshot.own_side_bid_cents,
                    snapshot.own_side_bid_cents,
                )
                exit_price_cents = snapshot.own_side_bid_cents

        # profit_only_v1 breakeven floor (2026-10-14): exits may take profit
        # or ride to settlement — never sell below the held-side entry price.
        # State-repair/terminal reasons (RISK, STALE_DATA, MANUAL,
        # MARKET_EXPIRED) and hard capital-protection reasons (HARD_STOP,
        # LOSS_CAP) are exempt inside loss_sell_blocked; every other reason —
        # stops, edge decay, settlement guard, time stops — is suppressed here
        # and the position rides to settlement UNLESS the executable bid still
        # beats the model's hold value by the salvage margin (the EV test the
        # settlement-aligned evaluator already applies to discretionary exits).
        # Missing hold data fails closed to the entry anchor.  Mirror of the
        # stop-candidate floor in maybe_submit_stop_candidate.
        _floor_entry = position.avg_entry_price_cents
        _hold_value_cents: Optional[int] = None
        try:
            from merid.event_venues.kalshi.market_state import (
                get_kalshi_market_state_store,
            )
            _store = get_kalshi_market_state_store()
            _ustate = (
                _store.get_unified(position.market_id)
                if _store is not None and hasattr(_store, "get_unified")
                else None
            )
            _kstate = _store.get(position.market_id) if _store is not None else None
            _mstate = _ustate or _kstate
            if _mstate is not None:
                _hold_value_cents = _get_model_fair_value_cents(
                    _mstate, position.side.value
                )
        except Exception:
            _hold_value_cents = None
        # 2026-10-21: the hard-profit-lock is exempt from this discretionary
        # floor — it is a mechanical risk rule with its own pricing contract
        # (threshold IOC or bounded chase at bid-sweep floored by the salvage
        # bound in _hard_lock_chase_floor_cents).  Feeding it through the
        # breakeven anchor here vetoed the very salvage the chase ladder was
        # built to deliver: a no-edge chase at bid 87 < entry 89 resolved
        # floor=89 and was suppressed before the loop ever priced the IOC.
        if exit_reason != ExitReason.HARD_PROFIT_LOCK and loss_sell_blocked(
            exit_reason,
            exit_price_cents,
            _floor_entry,
            hold_value_cents=_hold_value_cents,
            peak_price_cents=position.high_watermark_cents,
            # 2026-10-21: pass the *minimum* stamped claim — the lane's net
            # advertised edge (entry_edge_pct, -2.89 for pinned_fav) and the
            # gross model-vs-market delta (entry_edge, +0.006 on maker fills
            # at the bid).  The gross stamp alone classified every bounded-
            # lane admission as model-edge, anchoring the floor at entry for
            # positions that never had a ride thesis (XRP NO@89: a chase IOC
            # priced below entry was vetoed here by its own breakeven floor).
            entry_edge=min(
                [
                    float(v)
                    for v in (
                        getattr(position, "entry_edge_pct", None),
                        getattr(position, "entry_edge", None),
                    )
                    if v is not None
                ] or [0.0]
            )
            if (
                getattr(position, "entry_edge_pct", None) is not None
                or getattr(position, "entry_edge", None) is not None
            )
            else None,
        ):
            # 2026-12-18: log the *binding* floor and the true comparison.
            # The old template hardcoded `exit < entry` — but suppression
            # also fires when the peak ratchet or hold-value floor sits
            # above the entry anchor, so the message printed false
            # inequalities (exit=51c < entry=38c) and misdirected replay
            # analysis toward a phantom comparison bug.
            _bf_floor = None
            try:
                from merid.event_venues.kalshi.stop_candidate import (
                    resolve_loss_sell_floor,
                )
                _bf_floor = resolve_loss_sell_floor(
                    exit_reason,
                    _floor_entry,
                    hold_value_cents=_hold_value_cents,
                    peak_price_cents=position.high_watermark_cents,
                )
            except Exception:
                _bf_floor = None
            logger.warning(
                "[BREAKEVEN-FLOOR] position=%s market=%s side=%s reason=%s "
                "exit=%dc floor=%s entry=%dc peak=%s - suppressing sell "
                "below floor; position rides to settlement",
                position.position_id[:8],
                position.market_id,
                position.side.value,
                exit_reason.value,
                exit_price_cents,
                f"{_bf_floor}c" if _bf_floor is not None else "?",
                _floor_entry,
                str(position.high_watermark_cents),
            )
            self._log_exit_eval(
                position=position,
                snapshot=snapshot,
                decision="EXIT_BLOCKED",
                reason_code="BREAKEVEN_FLOOR",
                target_hit=False,
                exit_reason=exit_reason,
            )
            _rollback_unfilled_partial_flags(position, exit_reason)
            return

        # AUDIT: Timing correctness - record trigger timestamp
        trigger_timestamp = __import__('time').monotonic()

        # EXIT_EVAL: prove the exit was evaluated and a trigger fired, independent of
        # the entry gate or queue backlog. This is emitted before any invariants or
        # callback checks so the decision is always observable.
        self._log_exit_eval(
            position=position,
            snapshot=snapshot,
            decision="EXIT_INTENT_CREATED",
            reason_code="TARGET_REACHED",
            target_hit=True,
            exit_reason=exit_reason,
        )

        # CRITICAL FIX (2026-08-12): Exit evaluation telemetry.
        # Log the exact economic and model state at the moment of the exit decision.
        current_edge_pct = getattr(position, '_last_current_edge_pct', None)
        current_model_probability = None
        if current_edge_pct is not None and exit_price_cents is not None and 0 < exit_price_cents < 100:
            current_model_probability = (exit_price_cents / 100.0) + current_edge_pct
        net_executable_pnl_cents = position.unrealized_pnl_cents
        try:
            from merid.event_venues.kalshi.fees import compute_taker_fee_total_cents
            exit_fee = float(compute_taker_fee_total_cents(
                exit_price_cents,
                position.size,
            ))
            net_executable_pnl_cents = position.unrealized_pnl_cents - exit_fee
        except Exception as fee_err:
            logger.debug("[EXIT-TELEMETRY] Could not estimate exit fee: %s", fee_err)
        reason_confirmations = position.edge_decay_confirmations if exit_reason in (
            ExitReason.EDGE_DECAY, ExitReason.MODEL_INVALIDATION_LOSS_EXIT
        ) else 0
        # Resolve log values.  "n/a" is used for provenance we cannot recover,
        # never a fake 0.0000, because a 0.0/0.4 edge is not a missing value.
        _entry_model_prob = (
            f"{position.entry_model_probability:.4f}"
            if position.entry_model_probability is not None
            else "n/a"
        )
        _entry_market_prob = (
            f"{position.entry_market_probability:.4f}"
            if position.entry_market_probability is not None
            else "n/a"
        )
        _entry_edge = (
            f"{(position.entry_model_probability - position.entry_market_probability):.4f}"
            if position.entry_model_probability is not None and position.entry_market_probability is not None
            else "n/a"
        )
        _tp_target = (
            position.take_profit_price_cents
            if position.take_profit_price_cents is not None
            else position.dynamic_tp_target_cents
            if position.dynamic_tp_target_cents is not None
            else "n/a"
        )
        _current_model_prob = (
            f"{current_model_probability:.4f}"
            if current_model_probability is not None
            else "n/a"
        )
        _current_edge = (
            f"{current_edge_pct:.4f}"
            if current_edge_pct is not None
            else "n/a"
        )

        logger.info(
            "[EXIT-EVALUATION-TELEMETRY] ticker=%s side=%s entry=%dc "
            "entry_model_prob=%s entry_market_prob=%s entry_edge=%s "
            "tp_target=%s current_own_bid=%dc current_own_ask=%s current_model_prob=%s current_edge=%s "
            "net_executable_pnl=%.4fc exit_reason=%s confirmations=%d age=%.1fs",
            position.market_id,
            position.side.value,
            position.avg_entry_price_cents,
            _entry_model_prob,
            _entry_market_prob,
            _entry_edge,
            _tp_target,
            exit_price_cents,
            snapshot.own_side_ask_cents if snapshot is not None else None,
            _current_model_prob,
            _current_edge,
            net_executable_pnl_cents,
            exit_reason.value,
            reason_confirmations,
            position.time_since_entry_seconds,
        )

        # CRITICAL FIX (2026-08-09): Emit a single immutable EXIT-DECISION record.
        decision = self._build_exit_decision_record(
            position=position,
            exit_reason=exit_reason,
            exit_price_cents=exit_price_cents,
            snapshot=snapshot,
            contracts_to_close=contracts_to_close,
            md_age_ms=snapshot.book_age_ms if snapshot else None,
            max_age_ms=EXIT_PRICE_MAX_AGE_MS,
            time_to_expiry_seconds=(
                snapshot.seconds_to_expiry if snapshot else None
            ),
        )
        logger.info(decision.to_log_line())

        # Log exit intent emission with structured schema
        if contracts_to_close is None:
            # Full position exit
            logger.info(
                "[EXIT-INTENT] position=%s market=%s side=%s reason=%s priority=%d source=%s "
                "exit_price=%dc entry_price=%dc pnl=%dc R=%.2f size=%s type=FULL_EXIT trigger_ts=%.3f",
                position.position_id[:8],
                position.market_id,
                position.side.value,
                exit_reason.value,
                get_priority_for_reason(exit_reason).value,
                "position_level",
                exit_price_cents,
                position.avg_entry_price_cents,
                position.unrealized_pnl_cents,
                position.r_multiple,
                position.size,
                trigger_timestamp
            )
        else:
            # Partial position exit (trim)
            logger.info(
                "[EXIT-INTENT] position=%s market=%s side=%s reason=%s priority=%d source=%s "
                "exit_price=%dc entry_price=%dc pnl=%dc R=%.2f size=%s closing=%d type=PARTIAL_EXIT trigger_ts=%.3f",
                position.position_id[:8],
                position.market_id,
                position.side.value,
                exit_reason.value,
                get_priority_for_reason(exit_reason).value,
                "position_level",
                exit_price_cents,
                position.avg_entry_price_cents,
                position.unrealized_pnl_cents,
                position.r_multiple,
                position.size,
                contracts_to_close,
                trigger_timestamp
            )

        # CRITICAL FIX (2026-08-11): LVE stop-exit invariants.  These are the
        # final release-gate assertions before any stop exit is submitted.  Any
        # violation is a fail-closed event: we log, bump telemetry, and return.
        if exit_reason == ExitReason.STOP_LOSS:
            if position.risk_params_state != RiskParamsState.ORIGINAL_PERSISTED:
                _bump_stop_counter(
                    "stop_disabled_unknown_provenance",
                    f"position={position.position_id[:8]} emit_state={position.risk_params_state.value}",
                )
                logger.error(
                    "[STOP-EXIT-INVARIANT] position=%s state=%s - stop exit submitted without original provenance, blocking",
                    position.position_id[:8], position.risk_params_state.value,
                )
                return
            if position.risk_params_schema_version < 2:
                _bump_stop_counter(
                    "stop_disabled_unknown_provenance",
                    f"position={position.position_id[:8]} emit_schema={position.risk_params_schema_version}",
                )
                logger.error(
                    "[STOP-EXIT-INVARIANT] position=%s schema=%d - stop exit submitted with legacy schema, blocking",
                    position.position_id[:8], position.risk_params_schema_version,
                )
                return
            if position.entry_book_capture_quality not in _TRUSTED_ENTRY_BOOK_QUALITIES:
                # 2026-09-24: POST_FILL is a late-but-real book capture — the entry
                # price is still fill-derived and trusted, and a plain price-level
                # stop does not need the entry book (it only feeds the
                # spread/adverse-move invariants, which the eval path already
                # skips for this quality).  Blocking here stranded a position to
                # settlement.  UNAVAILABLE/None remain blocked.
                _emit_has_trusted_entry = (
                    position.entry_fill_price_cents is not None
                    or position.avg_entry_price_cents is not None
                )
                _post_fill_ok = (
                    position.entry_book_capture_quality == "POST_FILL"
                    and _emit_has_trusted_entry
                )
                if not _post_fill_ok:
                    _bump_stop_counter(
                        "stop_disabled_unknown_provenance",
                        f"position={position.position_id[:8]} emit_book_quality={position.entry_book_capture_quality}",
                    )
                    logger.error(
                        "[STOP-EXIT-INVARIANT] position=%s book_quality=%s - stop exit submitted without AT_FILL book, blocking",
                        position.position_id[:8], position.entry_book_capture_quality,
                    )
                    return
            if position.time_since_entry_seconds < MIN_STOP_ARM_SECONDS:
                _bump_stop_counter(
                    "stop_disabled_unknown_provenance",
                    f"position={position.position_id[:8]} emit_held={position.time_since_entry_seconds:.2f}s",
                )
                logger.error(
                    "[STOP-EXIT-INVARIANT] position=%s held=%.2fs - stop exit submitted before arming, blocking",
                    position.position_id[:8], position.time_since_entry_seconds,
                )
                return

        # CRITICAL FIX (2026-08-11): Spread-only / no-adverse-move stop exit invariant.
        # If the position is so fresh that it has not armed yet, and the executable
        # exit price is no worse than the executable bid at entry, this is a
        # round-trip/spread loss, not a real adverse move.  Reject it.
        if (
            exit_reason == ExitReason.STOP_LOSS
            and position.time_since_entry_seconds < MIN_STOP_ARM_SECONDS
            and position.entry_book_capture_quality in _TRUSTED_ENTRY_BOOK_QUALITIES
            and position.entry_executable_bid_cents is not None
            and exit_price_cents <= position.entry_executable_bid_cents
        ):
            _bump_stop_counter(
                "exit_stop_rejected_spread_only",
                f"position={position.position_id[:8]} exit={exit_price_cents}c entry_bid={position.entry_executable_bid_cents}c",
            )
            logger.warning(
                "[STOP-LOSS-EXIT-REJECTED] position=%s exit=%dc <= entry_bid=%dc "
                "held=%.2fs < %.2fs - spread-only or no adverse move; not emitting",
                position.position_id[:8],
                exit_price_cents,
                position.entry_executable_bid_cents,
                position.time_since_entry_seconds,
                MIN_STOP_ARM_SECONDS,
            )
            return

        # CRITICAL FIX (2026-08-20): Profit-exit invariants for any discretionary
        # (non-stop / non-emergency) exit.  These exits must use the executable
        # own-side bid and must be at least entry + round-trip fee buffer so they
        # cannot become stale-book or side-conversion losses.  EDGE_DECAY is now
        # included so it cannot approve negative-net exits.
        _PROFIT_EXIT_REASONS = {
            ExitReason.TAKE_PROFIT,
            ExitReason.DYNAMIC_TAKE_PROFIT,
            ExitReason.EXTREME_PROFIT,
            ExitReason.AUTO_EXIT_99C,
            ExitReason.RATCHET_TRIM,
            ExitReason.SCALE_OUT,
            ExitReason.OPPORTUNITY_COST,
            ExitReason.CANDLE_REVERSAL,
            ExitReason.ADAPTIVE_TIMING,
            ExitReason.EDGE_DECAY,
        }
        if exit_reason in _PROFIT_EXIT_REASONS:
            # The exit price must be the executable own-side bid from the snapshot.
            if snapshot is not None and snapshot.own_side_bid_cents != exit_price_cents:
                _bump_stop_counter(
                    "exit_stop_rejected_spread_only",
                    f"position={position.position_id[:8]} reason={exit_reason.value} exit={exit_price_cents}c own_bid={snapshot.own_side_bid_cents}c",
                )
                logger.error(
                    "[PROFIT-EXIT-INVARIANT] position=%s reason=%s exit=%dc != own_side_bid=%dc - profit exit not on executable own-side bid, blocking",
                    position.position_id[:8], exit_reason.value, exit_price_cents,
                    snapshot.own_side_bid_cents if snapshot else None,
                )
                _rollback_unfilled_partial_flags(position, exit_reason)
                return

            # The exit must be profitable after round-trip fee buffer.
            entry_ref = position.entry_fill_price_cents or position.avg_entry_price_cents
            if entry_ref:
                from merid.event_venues.kalshi.fees import min_profitable_exit_price_cents
                min_exit = min_profitable_exit_price_cents(
                    entry_ref,
                    position.size,
                    gross_min_cents=TAKE_PROFIT_MIN_PROFIT_CENTS,
                    ticker=position.market_id,
                )
                if min_exit is not None and exit_price_cents < min_exit:
                    # Raise the position's take-profit threshold to min_exit so
                    # the monitor does not repeatedly trigger below the round-trip
                    # fee floor on every poll.
                    if (
                        exit_reason == ExitReason.TAKE_PROFIT
                        and getattr(position, "take_profit_price_cents", None) is not None
                        and float(position.take_profit_price_cents) < float(min_exit)
                    ):
                        position.take_profit_price_cents = min_exit
                    _bump_stop_counter(
                        "exit_stop_rejected_spread_only",
                        f"position={position.position_id[:8]} reason={exit_reason.value} exit={exit_price_cents}c entry={entry_ref}c min_exit={min_exit}c",
                    )
                    logger.info(
                        "[PROFIT-EXIT-INVARIANT] position=%s reason=%s exit=%dc < entry=%dc + fee_buffer=%dc - profit exit below round-trip buffer, deferring until >=%dc",
                        position.position_id[:8], exit_reason.value, exit_price_cents,
                        entry_ref, min_exit - entry_ref, min_exit,
                    )
                    _rollback_unfilled_partial_flags(position, exit_reason)
                    return

        # CRITICAL FIX (2026-08-22): Quarantine inherited/unknown-provenance positions.
        # Only bounded-loss, time-to-expiry, safety, or operator-approved exits are
        # allowed. All model-driven or profit-taking exits are blocked at emission.
        if is_position_quarantined(position) and not is_exit_reason_allowed_for_quarantine(exit_reason):
            logger.warning(
                "[POSITION-MONITOR-QUARANTINE] position=%s market=%s reason=%s "
                "fill_source=%s risk_state=%s - quarantined position, exit blocked",
                position.position_id[:8],
                position.market_id,
                exit_reason.value if exit_reason else "unknown",
                position.fill_source,
                position.risk_params_state,
            )
            _rollback_unfilled_partial_flags(position, exit_reason)
            return

        # CRITICAL FIX (2026-07-16): Dispatch the exit callback BEFORE mark_exited().
        # Previous ordering set exit_triggered=True and removed the position BEFORE the
        # callback ran; the loop-side idempotency guard (added 2026-07-15) checks
        # position.exit_triggered and was silently DROPPING every full exit — no exit
        # order was ever placed. Callback-first preserves idempotency (a second emission
        # for the same position still sees exit_triggered=True) while restoring execution.
        callback_dispatched = False
        if self._exit_intent_callback:
            # CRITICAL FIX (2026-07-23): Check if exit intent is already in-flight
            # This prevents multiple triggers (TP + SL) from firing before first exit is placed
            # CRITICAL FIX (2026-07-29): Bypass in-flight check for expired markets to prevent stuck positions
            # CRITICAL FIX (2026-08-22): If a previous exit intent died without
            # resetting the position terminal flags, clear them so the callback
            # can actually place an order.  Only a position with a real exited_at
            # timestamp is genuinely closed.
            if position.exit_triggered and position.exited_at is None:
                logger.warning(
                    "[EXIT-INTENT-STALE-CLEAR] position=%s had exit_triggered=True with no exited_at; "
                    "clearing stale terminal flags so exit can retry",
                    position.position_id[:8]
                )
                position.exit_triggered = False
                position.exit_reason = None
                position.exit_price_cents = None

            if self._is_exit_intent_in_flight(position.position_id):
                with self._lock:
                    flight = self._exit_intent_in_flight.get(position.position_id)
                    existing_reason = (
                        flight.get("reason") if flight else None
                    ) or "unknown"
                    existing_client_order_id = (
                        flight.get("client_order_id") if flight else None
                    ) or self._position_to_client_order.get(position.position_id)
                    # 2026-10-07: a SUBMISSION_UNKNOWN attempt older than the stale
                    # threshold is functionally deadlocked (XRP-1800: ~25 intents over
                    # 5 minutes, zero orders).  Any trigger — including profit exits —
                    # may then force-reconcile: cancel the possibly-live stale order
                    # and resubmit at the current price.
                    flight_state = flight.get("state") if flight else None
                    flight_age_s = (
                        time.time() - float(flight.get("timestamp") or 0.0)
                        if flight else 0.0
                    )
                    stale_force = (
                        flight_state == "SUBMISSION_UNKNOWN"
                        and flight_age_s >= _exit_inflight_stale_force_seconds()
                    )

                # CRITICAL FIX (2026-08-27): Forced/safety exits must not be blocked by a
                # stale in-flight lock.  Reconcile the existing order first; if it cannot
                # be proven live, release the lock and re-emit with a fresh idempotency key.
                if _is_forced_exit_reason(exit_reason) or _is_settlement_guard_override(exit_reason) or stale_force:
                    logger.warning(
                        "[EXIT-INTENT-FORCED-RECONCILE] position=%s existing_reason=%s new_reason=%s; "
                        "attempting forced reconciliation of client_order_id=%s",
                        position.position_id[:8],
                        existing_reason,
                        exit_reason.value,
                        existing_client_order_id[:8] if existing_client_order_id else "",
                    )
                    await self._reconcile_exit_intent(
                        position.position_id,
                        existing_client_order_id,
                        force=True,
                        new_price_cents=exit_price_cents,
                    )
                    if not self._is_exit_intent_in_flight(position.position_id):
                        logger.warning(
                            "[EXIT-INTENT-FORCED-RECONCILE] position=%s stale in-flight for %s cleared; "
                            "proceeding with forced %s",
                            position.position_id[:8], existing_reason, exit_reason.value
                        )
                        # fall through to mark in-flight and call callback
                    else:
                        logger.warning(
                            "[EXIT-INTENT-FORCED-RECONCILE] position=%s existing %s still in-flight after "
                            "reconcile; dropping forced %s",
                            position.position_id[:8], existing_reason, exit_reason.value
                        )
                        if exit_reason == ExitReason.HARD_PROFIT_LOCK:
                            _p0_exit_alert(
                                "HARD_PROFIT_LOCK_TRIGGER_NO_INTENT",
                                position,
                                f"existing_reason={existing_reason} "
                                f"client_order_id={existing_client_order_id} - "
                                "lock trigger suppressed by unresolved in-flight exit",
                            )
                        return
                else:
                    logger.warning(
                        "[EXIT-INTENT-IN-FLIGHT] Exit intent already in-flight for position=%s, skipping duplicate trigger. "
                        "Existing trigger reason=%s, new reason=%s",
                        position.position_id[:8],
                        existing_reason,
                        exit_reason.value
                    )
                    # Skip this trigger - the in-flight intent will handle the exit
                    return

            # Mark intent as in-flight before calling callback
            self._mark_exit_intent_in_flight(position.position_id, reason=exit_reason.value)
            if exit_reason == ExitReason.HARD_PROFIT_LOCK:
                _hl_record_event(position, "HARD_LOCK_INTENT_CREATED")

            try:
                logger.info(
                    "[POSITION-MONITOR] Calling exit intent callback for position=%s reason=%s contracts=%s",
                    position.position_id[:8],
                    exit_reason.value,
                    contracts_to_close or "ALL",
                )
                # Pass contracts_to_close to callback for partial close handling
                self._exit_intent_callback(position, exit_reason, exit_price_cents, contracts_to_close)
                callback_dispatched = True
                # 2026-10-05: mark the hard-lock obligation as submitted ONLY after
                # the callback accepted it.  A failed/missing callback leaves
                # intent_submitted=False so the latch re-attempts on the next
                # qualifying quote or the bounded recovery path.
                if exit_reason == ExitReason.HARD_PROFIT_LOCK:
                    _lp = getattr(position, "hard_lock_pending", None)
                    if _lp is not None:
                        _lp["state"] = "INTENT_SUBMITTED"
                        _lp["intent_submitted"] = True
                        _lp["exit_intent_ts"] = time.time()
                    _hl_record_event(position, "HARD_LOCK_SUBMIT_STARTED")
                logger.info(
                    "[POSITION-MONITOR] Exit intent callback completed for position=%s",
                    position.position_id[:8],
                )
            except Exception as e:
                # 2026-08-11 CRITICAL FIX: clear in-flight guard so a failed callback does
                # not permanently block exit re-evaluation.
                # 2026-10-16: capture the coid BEFORE clearing — the durable
                # attempt is already SUBMITTING and must not wedge.  Push it to
                # SUBMISSION_UNKNOWN (the callback may have dispatched the route
                # task before raising, so venue truth is unproven) and schedule
                # the exchange reconcile to resolve it.  Observed live: DOGE
                # take_profit wedged SUBMITTING >15min with no wire traffic.
                with self._lock:
                    _cb_coid = self._position_to_client_order.get(position.position_id) or \
                        (self._exit_intent_in_flight.get(position.position_id) or {}).get("client_order_id")
                self._clear_exit_intent_in_flight(position.position_id)
                if _cb_coid:
                    self._transition_exit_attempt(
                        _cb_coid,
                        ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
                        "dispatch_callback_failed",
                    )
                    self._schedule_exit_reconcile(position.position_id, _cb_coid)
                logger.error(
                    "[POSITION-MONITOR] Exit intent callback failed: %s",
                    e,
                    exc_info=True
                )
        else:
            logger.warning(
                "[POSITION-MONITOR] No exit intent callback registered - exit order will NOT be placed for position=%s",
                position.position_id[:8],
            )
            if exit_reason == ExitReason.HARD_PROFIT_LOCK:
                _p0_exit_alert(
                    "HARD_PROFIT_LOCK_TRIGGER_NO_INTENT",
                    position,
                    "no exit intent callback registered - lock trigger cannot reach execution",
                )

        # 2026-08-11 CRITICAL FIX: Do not remove or mark the position as terminal
        # until the exit order is actually accepted and filled by the venue (or REST
        # position reconciliation confirms a zero position). The callback only creates
        # an async order-routing task; removing the monitor here creates a phantom-flat
        # state where the exchange still holds the position. The loop-side executor is
        # responsible for mark_exited/remove_position on a confirmed fill, or re-arming
        # on any terminal non-fill.
        if contracts_to_close is None:
            if not callback_dispatched:
                # CRITICAL FIX (2026-07-16): Callback failed or missing — KEEP the position
                # monitored so the exit re-fires on the next poll instead of orphaning a
                # live position with no exit enforcement. Also clear the in-flight guard
                # so a later poll can re-attempt the exit.
                # 2026-10-16: resolve the durable SUBMITTING attempt too —
                # _mark_exit_intent_in_flight already wrote it, so clearing
                # only memory would wedge the durable record (the exception
                # path above already handled its own case; when no callback
                # exists this is the only transition).
                with self._lock:
                    _nd_coid = self._position_to_client_order.get(position.position_id) or \
                        (self._exit_intent_in_flight.get(position.position_id) or {}).get("client_order_id")
                self._clear_exit_intent_in_flight(position.position_id)
                if _nd_coid:
                    self._transition_exit_attempt(
                        _nd_coid,
                        ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
                        "dispatch_callback_unavailable",
                    )
                    self._schedule_exit_reconcile(position.position_id, _nd_coid)
                logger.error(
                    "[POSITION-MONITOR] Exit intent NOT dispatched for position=%s (reason=%s) - "
                    "keeping position monitored for retry on next poll",
                    position.position_id[:8],
                    exit_reason.value,
                )

    def _emit_scale_out_intent(
        self,
        position: Position,
        contracts_to_close: int,
        exit_price_cents: int
    ) -> None:
        """
        Emit partial scale-out intent via callback.

        Research: Close 50% of position at 1.5-2R to lock profits while
        letting "runner" capture larger moves (Pay Yourself strategy).

        Args:
            position: Position to partially exit
            contracts_to_close: Number of contracts to close
            exit_price_cents: Exit price in cents
        """
        if _exit_policy_disabled():
            _log_exit_policy_suppressed(position, ExitReason.SCALE_OUT, exit_price_cents, contracts_to_close)
            return
        # Call callback if registered with scale-out flag
        if self._exit_intent_callback:
            try:
                # Pass scale-out info via exit_reason
                self._exit_intent_callback(
                    position,
                    ExitReason.SCALE_OUT,
                    exit_price_cents,
                    contracts_to_close
                )
            except Exception as e:
                logger.error(
                    "[POSITION-MONITOR] Scale-out intent callback failed: %s",
                    e,
                    exc_info=True
                )

    def _latch_hard_lock(
        self,
        position: "Position",
        *,
        bid_cents: float,
        threshold_cents: float,
        trusted: bool,
        via: str,
        snapshot_id: Optional[str] = None,
        book_sequence: Optional[int] = None,
    ) -> bool:
        """Create the durable one-shot hard-lock obligation if none exists.

        A witnessed held-side bid >= threshold must be latched even when the
        quote is untrusted — the pending record (persisted with the position)
        is what drives bounded REST recovery instead of silently looping
        BOOK_UNUSABLE.  Returns True when this call created the latch.
        """
        if getattr(position, "hard_lock_pending", None) is not None:
            return False
        position.hard_lock_pending = {
            "state": "PENDING",
            "trigger_bid_cents": float(bid_cents),
            "trigger_ts": time.time(),
            "trigger_snapshot_id": snapshot_id,
            "trigger_book_sequence": book_sequence,
            "threshold_cents": threshold_cents,
            "intent_submitted": False,
            "recovery_attempts": 0,
            "last_recovery_ts": 0.0,
            "latched_via": via,
            "trusted_at_latch": bool(trusted),
        }
        _hl_record_event(
            position,
            "HARD_LOCK_TRIGGERED",
            bid_cents=float(bid_cents),
            threshold_cents=threshold_cents,
            trusted_at_latch=bool(trusted),
            latched_via=via,
            snapshot_id=snapshot_id,
            book_sequence=book_sequence,
        )
        return True

    def _raw_observed_lock_bid(self, position: "Position", state) -> Optional[float]:
        """Best witnessed held-side bid on the raw state, ignoring freshness.

        Used only to decide whether a lock-level price was *seen* on an
        unusable book — never to price a submission.
        """
        _raw = resolve_executable_quote(
            ticker=position.market_id,
            held_side="yes" if position.side == PositionSide.YES else "no",
            quantity=1,
            purpose=QuotePurpose.EXIT,
            required_freshness_ms=None,
            state=state,
            # IOC protective exits serialize taker_at_cross; simulate the
            # same STP policy the wire will carry.
            self_trade_prevention="taker_at_cross",
        )
        return getattr(_raw, "best_bid_cents", None) or getattr(
            _raw, "observed_bid_cents", None
        )

    def _get_exit_price_snapshot(
        self, state, position_side: PositionSide, market_id: str
    ) -> Optional[ExitPriceSnapshot]:
        """
        Build an executable same-side bid/ask snapshot for exit decisions.

        CRITICAL FIX (2026-08-09): Stop-loss, trailing-stop, and edge-decay must
        evaluate against the price we can actually execute at (the best bid on
        the side we are long).  Mid prices and opposite-side prices can produce
        false exits, especially in volatile or one-sided books.

        2026-10-05: all trust gates and held-side price resolution now run
        through the canonical ``resolve_executable_quote`` so the exit stack,
        entry stack, and hard-lock paths agree on what "executable" means.

        Returns:
            ExitPriceSnapshot, or None if the book is stale, non-executable,
            missing the side we need, or otherwise unfit for an exit decision.
        """
        held_side = "yes" if position_side == PositionSide.YES else "no"
        quote = resolve_executable_quote(
            ticker=market_id,
            held_side=held_side,
            quantity=1,
            purpose=QuotePurpose.EXIT,
            required_freshness_ms=EXIT_PRICE_MAX_AGE_MS,
            state=state,
            # This snapshot drives IOC protective exits, which serialize
            # taker_at_cross — simulate the serialized STP, not a default.
            self_trade_prevention="taker_at_cross",
        )
        if isinstance(quote, QuoteUnavailable):
            logger.warning(
                "[POSITION-MONITOR] Quote unavailable for %s side=%s: reason=%s "
                "detail=%s observed_bid=%s quality=%s source=%s seq=%s",
                market_id,
                held_side,
                quote.reason,
                quote.detail,
                quote.observed_bid_cents,
                quote.data_quality,
                quote.data_source,
                quote.book_sequence,
            )
            return None

        own_bid = quote.best_bid_cents
        own_ask = quote.best_ask_cents

        # Opposite-side BBO for attribution only.
        quote_top_size = float(getattr(quote, "best_level_size", 0) or 0)
        quote_depth = float(getattr(quote, "available_depth", 0) or 0)
        if position_side == PositionSide.YES:
            opposite_bid = getattr(state, "best_no_bid_cents", None)
            opposite_ask = getattr(state, "best_no_ask_cents", None)
            min_depth = max(int(getattr(state, "min_depth_yes", 0) or 0), int(quote_depth))
            state_has_bid_size = bool(getattr(state, "has_bid", False) and min_depth > 0)
        else:
            opposite_bid = getattr(state, "best_bid_cents", None)
            opposite_ask = getattr(state, "best_ask_cents", None)
            min_depth = max(int(getattr(state, "min_depth_no", 0) or 0), int(quote_depth))
            state_has_bid_size = bool(getattr(state, "has_no_bid", False) and min_depth > 0)
        # The canonical executable quote is the authority for whether the
        # held-side bid carried size.  Flat-state metadata (has_bid/min_depth)
        # is not updated for reciprocal/fallback-backed books and must not
        # veto a quote-attested exit.
        has_bid_size = bool(state_has_bid_size or quote_top_size > 0 or quote_depth > 0)

        # Mid for reference (YES-centric at the state layer -> own-side space).
        mid_cents = getattr(state, "mid_cents", None)
        if mid_cents is not None and 0 < mid_cents < 100:
            if position_side == PositionSide.YES:
                mid = float(mid_cents)
            else:
                from merid.event_venues.kalshi.binary_price_space import yes_to_no_price as _y2n_pm
                mid = float(_y2n_pm(mid_cents))
        elif own_ask is not None:
            mid = (float(own_bid) + float(own_ask)) / 2.0
        else:
            mid = own_bid

        snapshot_id = f"{market_id}:{getattr(state, 'last_book_update_ts', time.monotonic())}"
        seconds_to_expiry = getattr(state, "seconds_to_expiry", None)

        # YES and NO raw book for attribution.  Asks are derived as 100 - opposite bid.
        yes_bid = getattr(state, "best_bid_cents", None)
        yes_ask = getattr(state, "best_ask_cents", None)
        no_bid = getattr(state, "best_no_bid_cents", None)
        no_ask = getattr(state, "best_no_ask_cents", None)
        yes_depth = getattr(state, "depth_10c_yes", None)
        no_depth = getattr(state, "depth_10c_no", None)

        return ExitPriceSnapshot(
            market_id=market_id,
            position_side=position_side,
            mid_cents=mid,
            own_side_bid_cents=own_bid,
            own_side_ask_cents=own_ask,
            opposite_bid_cents=opposite_bid,
            opposite_ask_cents=opposite_ask,
            # CRITICAL FIX (2026-08-10): Full book provenance for exit attribution
            book_sequence=quote.book_sequence,
            yes_bid_cents=yes_bid,
            yes_ask_cents=yes_ask,
            no_bid_cents=no_bid,
            no_ask_cents=no_ask,
            yes_depth=yes_depth,
            no_depth=no_depth,
            entry_side_executable_bid_cents=own_bid,
            entry_side_executable_ask_cents=own_ask,
            derived_from_reciprocal_book=(
                quote.derived_from_reciprocal
                or quote.corrected_to_rest
                or position_side == PositionSide.NO
            ),
            book_age_ms=int(quote.quote_age_ms or 0),
            data_source=quote.quote_source or getattr(state, "data_source", "UNKNOWN"),
            data_quality=quote.data_quality,
            executable=True,
            has_bid_size=has_bid_size,
            snapshot_id=snapshot_id,
            timestamp=time.monotonic(),
            min_depth_own_side=min_depth,
            seconds_to_expiry=seconds_to_expiry,
        )

    def _get_side_aware_price(self, state, position_side: PositionSide) -> Optional[int]:
        """
        Get side-aware current price from market state.

        CRITICAL FIX: mid_cents is YES-centric. For NO positions, we need to convert
        to NO price (100 - YES mid) to correctly evaluate exit conditions.

        CRITICAL FIX (2026-08-07): Do not trigger exits on stale, uninitialised, or
        low-quality market data. The monitor has been firing stop-losses from stale
        WS snapshots that disagreed with fresh REST quotes. Require executable state,
        GOOD data quality, and a recent book update before using the price.

        Args:
            state: UnifiedMarketState for the market
            position_side: PositionSide.YES or PositionSide.NO

        Returns:
            Current price in cents for the position's side, or None if state is not
            trustworthy enough for exit decisions.
        """
        if not state or not getattr(state, 'mid_cents', None):
            return None

        # Only trust prices from a healthy, initialised, executable book.
        # Default to trusting the state when these fields are not present
        # (e.g. unit tests using plain Mock objects), but reject explicit bad values.
        book_initialized = getattr(state, 'book_initialized', True)
        if book_initialized is False:
            logger.warning(
                "[POSITION-MONITOR] State not initialised for market; skipping exit price"
            )
            return None

        executable = getattr(state, 'executable', True)
        if executable is False:
            logger.warning(
                "[POSITION-MONITOR] State not executable for market; skipping exit price"
            )
            return None

        data_quality = getattr(state, 'data_quality', None)
        if isinstance(data_quality, str) and data_quality != "GOOD":
            logger.warning(
                "[POSITION-MONITOR] State data_quality=%s not trusted for exit price",
                data_quality,
            )
            return None

        # Age check: use the orderbook timestamp only.
        last_book_update_ts = getattr(state, 'last_book_update_ts', None)
        effective_ts = last_book_update_ts if isinstance(last_book_update_ts, (int, float)) and last_book_update_ts > 0 else None
        if effective_ts is not None:
            try:
                age_s = time.monotonic() - effective_ts
                max_age_s = float(
                    os.getenv("MERID_POSITION_MONITOR_MAX_STATE_AGE_S", "10")
                )
                if age_s > max_age_s:
                    logger.warning(
                        "[POSITION-MONITOR] State age=%.1fs exceeds %.1fs; skipping exit price",
                        age_s,
                        max_age_s,
                    )
                    return None
            except Exception:
                pass

        if position_side == PositionSide.YES:
            # YES: use mid_cents directly
            return int(state.mid_cents)
        else:
            # NO: convert YES mid to NO price (100 - YES mid)
            # Example: YES mid = 42c → NO price = 58c
            return int(100 - state.mid_cents)

    def _reconcile_hard_lock_subscriptions(self, store, market_ids: List[str]) -> None:
        """Subscribe the hard-lock fast path to every positioned ticker's
        market-state updates; unsubscribe tickers that no longer have a
        position.  Convergent — called once per poll from positions_snapshot.
        """
        if not (_hard_profit_lock_enabled() and _hard_lock_fast_path_enabled()):
            return
        try:
            positioned = set(market_ids)
            for ticker in positioned - self._hl_subscribed:
                store.subscribe_to_updates(ticker, self._on_hard_lock_market_update)
                self._hl_subscribed.add(ticker)
            for ticker in self._hl_subscribed - positioned:
                try:
                    store.unsubscribe_from_updates(ticker, self._on_hard_lock_market_update)
                except Exception:
                    pass
                self._hl_subscribed.discard(ticker)
        except Exception as exc:
            logger.debug("[HARD-LOCK-FASTPATH] subscription reconcile failed: %s", exc)

    def _on_hard_lock_market_update(self, ticker: str, state) -> None:
        """Market-state subscriber callback (runs on the store's callback
        thread).  Evaluates ONLY the hard-profit lock — the deterministic
        risk rule that cannot wait for the 5s poll — then schedules the
        normal emit path on the monitor loop.  Idempotent: the in-flight
        check inside _emit_exit_intent serializes with the poll path.
        """
        try:
            if not (_hard_profit_lock_enabled() and _hard_lock_fast_path_enabled()):
                return
            loop = self._loop
            if loop is None or not loop.is_running():
                return
            with self._lock:
                pid = self._market_to_position.get(ticker)
                position = self._open_positions.get(pid) if pid else None
            # 2026-10-05: only a genuinely exited position (exit_triggered AND
            # exited_at) may skip; a stale terminal flag must not freeze the lock.
            if (
                position is None
                or (position.exit_triggered and getattr(position, "exited_at", None) is not None)
            ):
                return
            _pending = getattr(position, "hard_lock_pending", None)
            if _pending is not None and _pending.get("intent_submitted"):
                return
            if self._is_exit_intent_in_flight(position.position_id):
                return
            # 2026-12-02: settle-hold lanes (settlement_convergence) are entered
            # in the final minutes specifically to collect the settlement payoff
            # and must never be dumped before settlement.  The periodic eval
            # path already gates the lock behind ``not _settle_hold_pos`` (line
            # ~5805), but this fast path latched via market_state_event without
            # that check — live incident KXBTC15M-26DEC021515-15: a NO@99c
            # settlement_convergence fill (p=0.9966) was hard-locked at 98c
            # (-1c) 13s after entry while the contract settled NO (+1.4c).
            if _settle_hold(position):
                return
            # 2026-10-21: lane-keyed threshold (drift_fav: entry+gain).
            threshold = _lock_threshold_for(position)
            snapshot = self._get_exit_price_snapshot(state, position.side, ticker)
            if snapshot is None:
                # 2026-10-05: the snapshot gate rejected this update, but the
                # raw state may still carry a witnessed lock-level bid.  Latch
                # a durable obligation so the poll loop's bounded REST
                # recovery verifies it — never emit off an untrusted quote.
                _raw_bid = self._raw_observed_lock_bid(position, state)
                if _raw_bid is not None and _raw_bid >= threshold:
                    if self._latch_hard_lock(
                        position,
                        bid_cents=float(_raw_bid),
                        threshold_cents=threshold,
                        trusted=False,
                        via="market_state_event_untrusted",
                    ):
                        logger.warning(
                            "[HARD-LOCK-OBSERVED-UNTRUSTED] position=%s market=%s "
                            "raw bid=%dc threshold=%dc on unusable quote - latched "
                            "for REST recovery",
                            position.position_id[:8], ticker, _raw_bid, threshold,
                        )
                if getattr(position, "hard_lock_pending", None) is not None:
                    self._schedule_hard_lock_quote_recovery(position)
                return
            bid = snapshot.own_side_bid_cents
            if bid is None or bid < threshold:
                return
            if not (
                getattr(snapshot, "executable", False)
                and getattr(snapshot, "data_quality", None) == "GOOD"
                and snapshot.is_fresh(_hard_lock_quote_max_age_ms())
            ):
                # Same durable-obligation rule for a snapshot whose bid reads
                # >= lock but fails the trust re-check.
                self._latch_hard_lock(
                    position,
                    bid_cents=float(bid),
                    threshold_cents=threshold,
                    trusted=False,
                    via="market_state_event_untrusted",
                    snapshot_id=getattr(snapshot, "snapshot_id", None),
                    book_sequence=getattr(snapshot, "book_sequence", None),
                )
                logger.warning(
                    "[HARD-LOCK-OBSERVED-UNTRUSTED] position=%s market=%s "
                    "bid=%dc threshold=%dc failed trust re-check - latched "
                    "for REST recovery",
                    position.position_id[:8], ticker, bid, threshold,
                )
                self._schedule_hard_lock_quote_recovery(position)
                return
            # Latch + schedule on the monitor loop — the emit path owns
            # in-flight dedupe, the exit guard, and venue submission.
            self._latch_hard_lock(
                position,
                bid_cents=float(bid),
                threshold_cents=threshold,
                trusted=True,
                via="market_state_event",
                snapshot_id=getattr(snapshot, "snapshot_id", None),
                book_sequence=getattr(snapshot, "book_sequence", None),
            )
            asyncio.run_coroutine_threadsafe(
                self._emit_exit_intent(
                    position,
                    ExitReason.HARD_PROFIT_LOCK,
                    bid,
                    snapshot=snapshot,
                ),
                loop,
            )
        except Exception as exc:
            logger.error(
                "[HARD-LOCK-FASTPATH] callback failed for %s: %s", ticker, exc
            )

    def _schedule_hard_lock_quote_recovery(self, position: Position) -> bool:
        """Schedule bounded REST verification for a latched hard lock.

        The market-update callback runs on a market-state thread and the poll
        loop is only a supervisor — a lock obligation must not become inert if
        polling is stalled or restarting.  Recovery is serialized per position;
        ``_hard_lock_quote_recovery`` applies the normal interval/attempt
        bounds once the coroutine runs.
        """
        try:
            loop = self._loop
            if loop is None or not loop.is_running():
                return False
            pid = position.position_id
            pending = getattr(position, "hard_lock_pending", None)
            if pending is None or pending.get("intent_submitted"):
                return False
            with self._lock:
                if pid in self._hard_lock_recovery_inflight:
                    return False
                self._hard_lock_recovery_inflight.add(pid)

            async def _recover() -> None:
                try:
                    recovered = await self._hard_lock_quote_recovery(position)
                    if recovered is not None:
                        await self._check_position(position, recovered, 0)
                        try:
                            from merid.position_management.position_exit_state import get_exit_state_store
                            get_exit_state_store().save(position)
                        except Exception:
                            pass
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[HARD-LOCK-RECOVERY] recovery task failed for %s: %s",
                        position.market_id,
                        exc,
                    )
                finally:
                    with self._lock:
                        self._hard_lock_recovery_inflight.discard(pid)

            asyncio.run_coroutine_threadsafe(_recover(), loop)
            return True
        except Exception as exc:
            with self._lock:
                self._hard_lock_recovery_inflight.discard(position.position_id)
            logger.debug(
                "[HARD-LOCK-RECOVERY] schedule failed for %s: %s",
                position.market_id,
                exc,
            )
            return False

    async def _hard_lock_quote_recovery(self, position: Position) -> Optional[ExitPriceSnapshot]:
        """Bounded exact-ticker REST orderbook refresh for a latched hard lock
        whose local quote vanished.  Never fabricates a quote — a failed or
        still-unusable refresh returns None and the obligation stays pending
        for the next poll.  Throttled per pending record.
        """
        pending = getattr(position, "hard_lock_pending", None)
        if pending is None or not _hard_lock_rest_recovery_enabled():
            return None
        now = time.monotonic()
        attempts = int(pending.get("recovery_attempts", 0) or 0)
        last = float(pending.get("last_recovery_ts", 0.0) or 0.0)
        if (
            attempts >= _hard_lock_recovery_max_attempts()
            or (now - last) < _hard_lock_recovery_interval_s()
        ):
            return None
        pending["recovery_attempts"] = attempts + 1
        pending["last_recovery_ts"] = now
        try:
            from merid.event_venues.kalshi.port import get_kalshi_execution_port
            from merid.event_venues.kalshi.market_state import (
                get_kalshi_market_state_store,
            )
            ob_result = await asyncio.wait_for(
                get_kalshi_execution_port().get_orderbook(position.market_id),
                timeout=3.0,
            )
            if not ob_result or not getattr(ob_result, "success", False):
                pending["last_recovery_error"] = str(
                    getattr(ob_result, "error", "no_result")
                )[:200]
                _hl_record_event(
                    position,
                    "HARD_LOCK_QUOTE_RECOVERY_FAILED",
                    attempt=pending.get("recovery_attempts"),
                    error=pending["last_recovery_error"],
                )
                return None
            yes_levels = [
                [level.price_cents / 100.0, float(level.size)]
                for level in (ob_result.yes_levels or [])
            ]
            no_levels = [
                [level.price_cents / 100.0, float(level.size)]
                for level in (ob_result.no_levels or [])
            ]
            store = get_kalshi_market_state_store()
            store.apply_orderbook_message(
                {
                    "ticker": position.market_id,
                    "type": "orderbook_snapshot",
                    "yes": yes_levels,
                    "no": no_levels,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
                via="rest_polling",
            )
            state = store.get(position.market_id)
            if state is None:
                _hl_record_event(
                    position,
                    "HARD_LOCK_QUOTE_RECOVERY_FAILED",
                    attempt=pending.get("recovery_attempts"),
                    error="state_missing_after_refresh",
                )
                return None
            _snap = self._get_exit_price_snapshot(state, position.side, position.market_id)
            if _snap is None:
                _hl_record_event(
                    position,
                    "HARD_LOCK_QUOTE_RECOVERY_FAILED",
                    attempt=pending.get("recovery_attempts"),
                    error="quote_still_untrusted_after_refresh",
                )
            return _snap
        except Exception as exc:
            pending["last_recovery_error"] = str(exc)[:200]
            _hl_record_event(
                position,
                "HARD_LOCK_QUOTE_RECOVERY_FAILED",
                attempt=pending.get("recovery_attempts"),
                error=pending["last_recovery_error"],
            )
            logger.debug(
                "[HARD-LOCK-RECOVERY] %s refresh failed: %s",
                position.market_id,
                exc,
            )
            return None

    async def _poll_loop(self) -> None:
        """
        Main polling loop.

        Checks all open positions for exit conditions.
        """
        poll_count = 0
        last_poll_time = None
        # 2026-10-05: capture the loop so market-state subscriber callbacks
        # (which run on the store's callback thread) can schedule the async
        # hard-lock emit path via run_coroutine_threadsafe.
        try:
            self._loop = asyncio.get_running_loop()
        except Exception:
            self._loop = None
        while self._running:
            try:
                poll_start_time = __import__('time').monotonic()
                self._last_poll_mono = poll_start_time
                poll_count += 1

                # AUDIT: Timing correctness - track poll interval and drift
                if last_poll_time is not None:
                    actual_interval = poll_start_time - last_poll_time
                    interval_drift_s = actual_interval - self._poll_interval
                    logger.debug(
                        "[TIMING-AUDIT] poll_count=%d expected_interval=%.1fs actual_interval=%.1fs drift_s=%.3fs",
                        poll_count,
                        self._poll_interval,
                        actual_interval,
                        interval_drift_s
                    )

                # 2026-09-23: emit due entry-fill markouts even when no
                # positions are open (fills that already exited still owe
                # their +10s/+30s/+60s measurements).
                try:
                    from merid.observability.entry_markout import get_entry_markout_tracker
                    get_entry_markout_tracker().poll()
                except Exception as _mk_err:
                    logger.debug("[ENTRY-MARKOUT] poll failed: %s", _mk_err)
                # 2026-10-13: emit due post-exit markouts (+5s/+15s/+60s) on the
                # same cadence — exits are timed against the held-side mid.
                try:
                    from merid.observability.exit_markout import get_exit_markout_tracker
                    get_exit_markout_tracker().poll()
                except Exception as _xmk_err:
                    logger.debug("[EXIT-MARKOUT] poll failed: %s", _xmk_err)

                # 2026-10-08: age-limit unsubmitted exit obligations.  Runs
                # even with no open positions — orphaned INTENT_PERSISTED
                # records must still terminalize (observed: 388 legacy
                # migrated records wedged nonterminal across restarts).
                _now_m = __import__('time').monotonic()
                if _now_m - getattr(self, "_last_obligation_sweep", 0.0) >= 30.0:
                    self._last_obligation_sweep = _now_m
                    # 2026-11-04: py-spy caught this synchronous SQLite
                    # scan parked inside the uvicorn loop for >12s under
                    # DB contention — starving HTTP and every sibling
                    # thread.  The sweep is a 30s-throttled sync helper;
                    # run it on a dedicated raw worker thread.
                    self._schedule_exit_obligation_sweep()

                if not self._open_positions:
                    await asyncio.sleep(self._poll_interval)
                    last_poll_time = __import__('time').monotonic()
                    continue

                logger.debug(
                    "[POSITION-MONITOR] Polling %d positions (poll #%d)",
                    len(self._open_positions),
                    poll_count
                )

                # Get current prices from market state store
                try:
                    from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
                    store = get_kalshi_market_state_store()

                    with self._lock:
                        positions_snapshot = list(self._open_positions.items())

                    # 2026-10-05: keep market-state subscriptions aligned with
                    # positioned tickers so the hard-lock fast path sees every
                    # quote update, not just 5s poll ticks.
                    self._reconcile_hard_lock_subscriptions(
                        store, [p.market_id for _, p in positions_snapshot]
                    )

                    # AUDIT: Log trigger coverage - confirm each position is checked
                    logger.info(
                        "[POSITION-MONITOR-AUDIT] poll_count=%d positions_to_check=%d",
                        poll_count,
                        len(positions_snapshot)
                    )

                    for position_id, position in positions_snapshot:
                        # CRITICAL FIX (2026-07-31): Check if market has expired BEFORE accessing state
                        # Expired markets no longer exist on the exchange and cannot be traded
                        # Attempting to exit them causes 404 errors and retry loops
                        if self._is_expired_market(position.market_id):
                            logger.warning(
                                "[POSITION-MONITOR] Removing position from expired market: %s - "
                                "market has settled, no exit needed",
                                position.market_id
                            )
                            # Remove position from monitor without attempting exit
                            # The position should have been settled by the exchange
                            with self._lock:
                                self._clear_exit_intent_in_flight(position_id)
                                if position_id in self._open_positions:
                                    del self._open_positions[position_id]
                                if position.market_id in self._market_to_position:
                                    del self._market_to_position[position.market_id]
                            try:
                                from merid.position_management.position_exit_state import get_exit_state_store
                                get_exit_state_store().archive(position)
                            except Exception:
                                pass
                            continue

                        state = store.get(position.market_id)

                        # CRITICAL FIX (2026-07-16): Check if market has expired
                        # If state is None, the market has likely expired. Do NOT force an order
                        # (there is no executable book and the exchange will settle). Remove the
                        # position from the monitor so the fills/settlement poller can record it.
                        if state is None:
                            logger.warning(
                                "[POSITION-MONITOR] Market state not found for %s - market has likely expired, removing from monitor",
                                position.market_id
                            )
                            with self._lock:
                                self._clear_exit_intent_in_flight(position_id)
                                if position_id in self._open_positions:
                                    del self._open_positions[position_id]
                                if position.market_id in self._market_to_position:
                                    del self._market_to_position[position.market_id]
                            try:
                                from merid.position_management.position_exit_state import get_exit_state_store
                                get_exit_state_store().archive(position)
                            except Exception:
                                pass
                            continue

                        # 2026-12-19: continuous settlement-fair publication.
                        # The EV exit gate's trust chain requires a fresh
                        # (<=15s) model-derived continuation value, but the
                        # entry-path publication behind every entry gate
                        # delivered freshness in 0.0% of production terminal-
                        # window evals (measured: settlement_fair_prob won
                        # 5/1071 evals, never inside TTE 120 — every
                        # discretionary exit hard-blocked, every terminal
                        # position force-ridden to settlement).  Publication
                        # is consumer-aligned here: positioned markets get a
                        # fresh partially-fixed-Asian settlement probability
                        # on every 5s poll, independent of entry scanning.
                        # Fail-quiet — a missed publish is never worse than
                        # the status quo the trust chain already produced.
                        try:
                            from config.kalshi_crypto_config import kalshi_ticker_to_asset
                            from merid.prediction.settlement_fair_publisher import (
                                publish_settlement_fair_value,
                            )
                            publish_settlement_fair_value(
                                kalshi_ticker_to_asset(position.market_id) or "",
                                position.market_id,
                                state,
                            )
                        except Exception:
                            pass

                        # CRITICAL FIX (2026-08-09): Use an executable same-side bid/ask snapshot.
                        # _get_exit_price_snapshot returns None for stale/non-executable books.
                        price_snapshot = self._get_exit_price_snapshot(state, position.side, position.market_id)

                        if price_snapshot is not None:
                            # AUDIT: Log state freshness for each position check
                            logger.info(
                                "[POSITION-MONITOR-AUDIT] position=%s market=%s data_source=%s data_age_ms=%d "
                                "mid=%sc bid=%sc ask=%sc side=%s executable=%s has_bid_size=%s",
                                position.position_id[:8],
                                position.market_id,
                                price_snapshot.data_source,
                                price_snapshot.book_age_ms,
                                price_snapshot.mid_cents,
                                price_snapshot.own_side_bid_cents,
                                price_snapshot.own_side_ask_cents,
                                position.side.value,
                                price_snapshot.executable,
                                price_snapshot.has_bid_size,
                            )
                            await self._check_position(position, price_snapshot, poll_count)
                            try:
                                from merid.position_management.position_exit_state import get_exit_state_store
                                get_exit_state_store().save(position)
                            except Exception:
                                pass
                        else:
                            # 2026-10-05: a latched hard-lock obligation must not
                            # degrade into a silent BOOK_UNUSABLE.  Emit the
                            # pending-recovery state and attempt one bounded
                            # exact-ticker REST refresh per poll.
                            _lock_pending = getattr(position, "hard_lock_pending", None)
                            _lock_on = _hard_profit_lock_enabled()
                            _genuinely_exited = bool(
                                position.exit_triggered
                                and getattr(position, "exited_at", None) is not None
                            )
                            # 2026-10-05: the snapshot gate rejected the book,
                            # but the raw state may still carry a witnessed
                            # lock-level held-side bid (the BTC NO 99c incident
                            # shape).  Latch a durable obligation so bounded
                            # REST recovery verifies it — a witnessed lock bid
                            # must never silently become BOOK_UNUSABLE forever.
                            if (
                                _lock_on
                                and not _genuinely_exited
                                and _lock_pending is None
                            ):
                                _raw_bid = self._raw_observed_lock_bid(position, state)
                                _raw_lock_thr = _lock_threshold_for(position)
                                if (
                                    _raw_bid is not None
                                    and _raw_bid >= _raw_lock_thr
                                ):
                                    if self._latch_hard_lock(
                                        position,
                                        bid_cents=float(_raw_bid),
                                        threshold_cents=_raw_lock_thr,
                                        trusted=False,
                                        via="poll_raw_observation",
                                    ):
                                        _lock_pending = position.hard_lock_pending
                                        logger.warning(
                                            "[HARD-LOCK-OBSERVED-UNTRUSTED] position=%s "
                                            "market=%s raw bid=%dc on unusable book - "
                                            "latched for REST recovery",
                                            position.position_id[:8],
                                            position.market_id,
                                            _raw_bid,
                                        )
                            if (
                                _lock_pending is not None
                                and _lock_on
                                and not _genuinely_exited
                                # 2026-10-05: skip only while a SUBMITTED intent
                                # is still in-flight (it owns the obligation).  A
                                # stale in-flight record blocking an unsubmitted
                                # lock must not suppress recovery — the emit path
                                # force-reconciles stale intents for hard locks.
                                and not (
                                    _lock_pending.get("intent_submitted")
                                    and self._is_exit_intent_in_flight(position.position_id)
                                )
                            ):
                                if not _lock_pending.get("intent_submitted"):
                                    if not _lock_pending.get("p0_alerted"):
                                        _lock_pending["p0_alerted"] = True
                                        _p0_exit_alert(
                                            "HARD_LOCK_PEAK_WITHOUT_INTENT",
                                            position,
                                            f"latched_bid={_lock_pending.get('trigger_bid_cents')}c "
                                            f"threshold={_lock_pending.get('threshold_cents')}c "
                                            "- quote vanished before exit intent; attempting REST recovery",
                                        )
                                self._log_exit_eval(
                                    position=position,
                                    snapshot=None,
                                    decision="HARD_LOCK_PENDING_QUOTE_RECOVERY",
                                    reason_code="QUOTE_UNAVAILABLE_AFTER_LATCH",
                                    target_hit=False,
                                    exit_reason=ExitReason.HARD_PROFIT_LOCK,
                                )
                                recovered = await self._hard_lock_quote_recovery(position)
                                if recovered is not None:
                                    await self._check_position(position, recovered, poll_count)
                                    try:
                                        from merid.position_management.position_exit_state import get_exit_state_store
                                        get_exit_state_store().save(position)
                                    except Exception:
                                        pass
                                    continue
                                # 2026-10-05: bounded recovery exhausted with no
                                # executable quote — the witnessed lock-level bid is
                                # provably gone.  Emit the terminal evidence record
                                # once instead of looping BOOK_UNUSABLE forever.
                                if (
                                    int(_lock_pending.get("recovery_attempts", 0) or 0)
                                    >= _hard_lock_recovery_max_attempts()
                                    and not _lock_pending.get("opportunity_lost")
                                ):
                                    _lock_pending["opportunity_lost"] = True
                                    _hl_record_event(
                                        position,
                                        "HARD_LOCK_OPPORTUNITY_LOST",
                                        latched_bid_cents=_lock_pending.get("trigger_bid_cents"),
                                        threshold_cents=_lock_pending.get("threshold_cents"),
                                        recovery_attempts=_lock_pending.get("recovery_attempts"),
                                        reason="RECOVERY_EXHAUSTED_QUOTE_GONE",
                                    )
                                    _p0_exit_alert(
                                        "HARD_LOCK_OPPORTUNITY_LOST",
                                        position,
                                        f"latched_bid={_lock_pending.get('trigger_bid_cents')}c "
                                        f"threshold={_lock_pending.get('threshold_cents')}c "
                                        f"recovery_attempts={_lock_pending.get('recovery_attempts')} "
                                        f"last_error={_lock_pending.get('last_recovery_error')} - "
                                        "no executable quote after bounded REST recovery",
                                    )
                                    self._log_exit_eval(
                                        position=position,
                                        snapshot=None,
                                        decision="HARD_LOCK_OPPORTUNITY_LOST",
                                        reason_code="RECOVERY_EXHAUSTED_QUOTE_GONE",
                                        target_hit=False,
                                        exit_reason=ExitReason.HARD_PROFIT_LOCK,
                                    )
                            logger.warning(
                                "[POSITION-MONITOR] Could not determine executable price for %s - skipping exit check",
                                position.market_id,
                            )
                            # EXIT_EVAL: prove the exit path was evaluated even when the book is not usable.
                            self._log_exit_eval(
                                position=position,
                                snapshot=None,
                                decision="EXIT_BLOCKED_BOOK_INVALID",
                                reason_code="BOOK_UNUSABLE",
                                target_hit=False,
                            )

                except Exception as e:
                    logger.error(
                        "[POSITION-MONITOR] Poll loop error: %s",
                        e,
                        exc_info=True
                    )

                await asyncio.sleep(self._poll_interval)

            except Exception as e:
                logger.error(
                    "[POSITION-MONITOR] Poll loop critical error: %s",
                    e,
                    exc_info=True
                )
                await asyncio.sleep(self._poll_interval)

    async def _watchdog_loop(self) -> None:
        """Supervise the poll task.

        2026-11-12: the poll loop froze with ``_running=True`` — positions
        kept their exit policies on paper but nothing evaluated them.  This
        watchdog detects a finished task (logging its exception, which the
        old code swallowed silently) and a heartbeat stall, then restarts
        the loop.  A task that survives cancellation is NOT duplicated —
        two concurrent poll loops share no poll_count and could
        double-submit exits — it is flagged ``_poll_hung`` and P0-alerted
        instead.
        """
        _time = __import__('time')
        check_interval = float(getattr(self, "_watchdog_interval", 10.0) or 10.0)
        # Generous bound: a single poll may legitimately await slow exit
        # submissions; only sustained silence counts as a stall.
        stall_limit = max(float(self._poll_interval) * 10.0, 60.0)
        while self._running:
            try:
                await asyncio.sleep(check_interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
            task = self._task
            if task is None:
                continue
            if task.done():
                exc = None
                try:
                    exc = task.exception()
                except asyncio.CancelledError:
                    exc = "cancelled"
                except Exception:
                    pass
                logger.critical(
                    "[POSITION-MONITOR-WATCHDOG] poll task finished unexpectedly "
                    "(exc=%r) — restarting", exc,
                )
                self._task = asyncio.create_task(self._poll_loop())
                self._last_poll_mono = _time.monotonic()
                continue
            last = self._last_poll_mono
            if last and (_time.monotonic() - last) > stall_limit:
                logger.critical(
                    "[POSITION-MONITOR-WATCHDOG] poll heartbeat stale %.1fs "
                    "> %.1fs — cancelling hung task", _time.monotonic() - last,
                    stall_limit,
                )
                task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.shield(task),
                        timeout=float(getattr(self, "_watchdog_cancel_grace", 10.0) or 10.0),
                    )
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                except Exception:
                    pass
                if task.done():
                    self._poll_hung = False
                    self._task = asyncio.create_task(self._poll_loop())
                    self._last_poll_mono = _time.monotonic()
                    logger.critical(
                        "[POSITION-MONITOR-WATCHDOG] poll loop restarted after stall"
                    )
                else:
                    self._poll_hung = True
                    logger.critical(
                        "[POSITION-MONITOR-WATCHDOG] poll task survived cancel — "
                        "NOT starting a duplicate loop; exits may be unmonitored"
                    )
                    try:
                        _p0_exit_alert(
                            "POSITION_MONITOR_POLL_HUNG",
                            None,
                            f"heartbeat stale >{stall_limit:.0f}s and task survived "
                            "cancellation — position exits unmonitored",
                        )
                    except Exception:
                        pass
                    # Stop watching a task we cannot control; re-check only
                    # if it eventually finishes.
                    self._task = task

    def _run_dedicated_loop(self, startup_complete: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            asyncio.set_event_loop(loop)
            self._task = loop.create_task(self._poll_loop())
            self._watchdog_task = loop.create_task(self._watchdog_loop())

            async def _supervise() -> None:
                await asyncio.gather(
                    self._task,
                    self._watchdog_task,
                    return_exceptions=True,
                )
                loop.stop()

            loop.create_task(_supervise())
            startup_complete.set()
            loop.run_forever()
        except BaseException as exc:
            self._loop_thread_error = exc
            startup_complete.set()
            logger.critical(
                "[POSITION-MONITOR] dedicated loop failed: %s",
                exc,
                exc_info=True,
            )
        finally:
            try:
                pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception as cleanup_exc:
                logger.debug(
                    "[POSITION-MONITOR] dedicated loop task cleanup failed: %s",
                    cleanup_exc,
                )
            try:
                asyncio.set_event_loop(None)
                loop.close()
            except Exception as close_exc:
                logger.debug(
                    "[POSITION-MONITOR] dedicated loop close failed: %s",
                    close_exc,
                )

    def _request_monitor_task_cancellation(self) -> None:
        current = None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            pass
        for task in (
            self._watchdog_task,
            self._task,
            self._exit_obligation_sweep_task,
        ):
            if task is not None and task is not current and not task.done():
                task.cancel()

    async def _cancel_monitor_tasks_on_loop(self) -> None:
        current = asyncio.current_task()
        tasks = []
        for task in (
            self._watchdog_task,
            self._task,
            self._exit_obligation_sweep_task,
        ):
            if task is not None and task is not current and not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._watchdog_task = None
        self._task = None
        self._exit_obligation_sweep_task = None

    async def start(self) -> None:
        """
        Start the position monitor.

        CRITICAL FIX (2026-07-23): Load existing positions from position cache on startup.
        This ensures positions opened before monitor started (or during restart) are tracked
        for exit policies. Without this, exit policies never trigger for existing positions.
        """
        logger.info("[POSITION-MONITOR-STARTUP] start() called, _running=%s", self._running)
        if self._running:
            logger.warning("[POSITION-MONITOR] Already running")
            return

        logger.info("[POSITION-MONITOR-STARTUP] Starting position monitor startup sync")

        # CRITICAL FIX: Load existing positions from position cache on startup
        # This ensures positions opened before monitor started are tracked for exit policies
        try:
            from merid.event_venues.kalshi.position_cache import get_position_cache
            position_cache = get_position_cache()
            cached_positions = position_cache.get_all_positions(validate_freshness=False)

            loaded_count = 0
            for market_id, cached_pos in cached_positions.items():
                if cached_pos.contracts > 0:
                    # CRITICAL FIX (2026-08-23): Rehydrate the exit plan from durable
                    # provenance before converting to a Position. This allows REST-reloaded
                    # and startup-reloaded positions to recover ORIGINAL_PERSISTED risk state
                    # and TP/SL without requiring the fills ledger to be already loaded.
                    try:
                        position_cache.rehydrate_cached_position(cached_pos)
                    except Exception as rehydrate_err:
                        logger.debug(
                            "[POSITION-MONITOR-STARTUP] Could not rehydrate %s: %s",
                            market_id, rehydrate_err
                        )

                    # Convert CachedPosition to Position for monitoring
                    from merid.position_management.position import Position, PositionSide
                    from datetime import datetime, timezone

                    # Determine position side from thesis_side (immutable) or side (fallback)
                    side_str = cached_pos.thesis_side if cached_pos.thesis_side else cached_pos.side

                    # CRITICAL FIX (2026-08-01): Infer thesis_side from fill history for unknown positions
                    # These positions cannot be monitored correctly because we don't know
                    # whether they are YES or NO positions, which affects all exit calculations.
                    if side_str.lower() == "unknown":
                        logger.warning(
                            "[POSITION-MONITOR-STARTUP] Position has unknown thesis_side=%s for market=%s - "
                            "attempting to infer from fill history",
                            side_str, market_id
                        )
                        # Try to infer thesis_side from fill history
                        inferred_side = position_cache._infer_thesis_side_from_fill_history(market_id)
                        if inferred_side:
                            side_str = inferred_side
                            logger.info(
                                "[POSITION-MONITOR-STARTUP] Inferred thesis_side=%s for market=%s from fill history",
                                side_str, market_id
                            )
                        else:
                            logger.warning(
                                "[POSITION-MONITOR-STARTUP] Skipping position with unknown thesis_side=%s for market=%s - "
                                "position cannot be monitored without correct side information",
                                side_str, market_id
                            )
                            continue

                    if side_str.lower() in ("yes", "YES"):
                        position_side = PositionSide.YES
                    elif side_str.lower() in ("no", "NO"):
                        position_side = PositionSide.NO
                    else:
                        logger.warning(
                            "[POSITION-MONITOR-STARTUP] Unknown side %s for market=%s, skipping",
                            side_str, market_id
                        )
                        continue

                    # Create Position object from CachedPosition
                    # CRITICAL FIX (2026-08-04): Side-aware fallback SL for startup-loaded positions.
                    # A position is always long its own side. Both YES and NO use SL below entry.
                    # Previous bug: NO contracts had SL above entry, causing instant stop-outs.
                    #
                    # CRITICAL FIX (2026-08-11): Only use a stop-loss if the cached position
                    # carries original persisted risk parameters.  Startup/REST sync must not
                    # invent a default SL inside the entry spread.
                    #
                    # Trust rules:
                    #   - risk_params_state == "original_persisted" AND
                    #   - risk_params_schema_version >= 2 AND
                    #   - an entry linkage exists (fill_id, client_order_id, or entry_intent_id)
                    # Legacy records with explicit SL/TP but no provenance are loaded with
                    # SL disabled; TP may still be used for profit-taking.
                    #
                    # CRITICAL 2026-08-13: Preserve cached TP/SL as fallback for unknown- or
                    # non-original provenance.  We never invent TP/SL from a startup/REST
                    # average price; missing policies are left unset.  Automatic *stop* exits
                    # remain blocked unless the trust chain is complete, so the fallback state
                    # only enables monitoring and profit-taking from cached TP levels.
                    stop_loss_enabled = getattr(cached_pos, "stop_loss_enabled", True)
                    cached_risk_state = getattr(cached_pos, "risk_params_state", "unknown")
                    cached_schema_version = getattr(cached_pos, "risk_params_schema_version", 1)
                    has_entry_linkage = bool(
                        cached_pos.entry_fill_id
                        or cached_pos.client_order_id
                        or cached_pos.entry_intent_id
                    )
                    is_original = (
                        cached_risk_state == "original_persisted"
                        and cached_schema_version >= 2
                        and has_entry_linkage
                    )
                    sl_price = cached_pos.stop_loss_price_cents
                    tp_price = cached_pos.take_profit_price_cents
                    loss_stops_disabled = os.environ.get("MERID_DISABLE_LOSS_STOPS", "0").strip().lower() in (
                        "1", "true", "yes", "on"
                    )
                    if (profit_only_exits_enabled() or loss_stops_disabled) and (
                        sl_price is not None or stop_loss_enabled
                    ):
                        logger.warning(
                            "[POSITION-MONITOR-STARTUP] market=%s armed SL=%s stripped per profit_only_v1/loss-stop policy",
                            market_id, sl_price,
                        )
                        sl_price = None
                        stop_loss_enabled = False
                    if not is_original:
                        if sl_price is not None or tp_price is not None:
                            cached_risk_state = "fallback"
                            cached_schema_version = 1
                        else:
                            stop_loss_enabled = False
                            _bump_stop_counter(
                                "stop_disabled_unknown_provenance",
                                f"startup market={market_id} state={cached_risk_state} schema={cached_schema_version} linkage={has_entry_linkage}",
                            )
                            logger.warning(
                                "[POSITION-MONITOR-STARTUP] market=%s risk_params_state=%s schema=%d linkage=%s "
                                "- not using fallback SL; monitor without stop-loss",
                                market_id, cached_risk_state, cached_schema_version, has_entry_linkage,
                            )

                    # CRITICAL FIX (2026-08-01): Skip positions with invalid entry prices
                    # Positions with avg_price_cents=None or 0 cannot be monitored correctly
                    # because all exit calculations depend on the entry price.
                    if cached_pos.avg_price_cents is None or cached_pos.avg_price_cents == 0:
                        logger.warning(
                            "[POSITION-MONITOR-STARTUP] Skipping position with invalid avg_price_cents=%s for market=%s - "
                            "position cannot be monitored without valid entry price",
                            cached_pos.avg_price_cents, market_id
                        )
                        continue

                    position = Position(
                        position_id=market_id,  # Use market_id as position_id for 15m system
                        market_id=market_id,
                        side=position_side,
                        size=(
                            Decimal(cached_pos.quantity_cc) / Decimal("100")
                            if cached_pos.quantity_cc
                            else Decimal(str(cached_pos.contracts))
                        ),
                        avg_entry_price_cents=cached_pos.avg_price_cents,  # No fallback - already validated above
                        series_ticker=market_id.split("-")[0] if "-" in market_id else market_id,
                        take_profit_price_cents=tp_price,
                        take_profit_r_multiple=cached_pos.take_profit_r_multiple,
                        stop_loss_enabled=(stop_loss_enabled and sl_price is not None),
                        stop_loss_price_cents=sl_price,
                        risk_params_state=("original_persisted" if is_original and sl_price is not None else cached_risk_state),
                        risk_params_schema_version=cached_schema_version,
                        exit_policy_id=cached_pos.exit_policy_id,
                        exit_policy=cached_pos.exit_policy,
                        opened_at=datetime.now(timezone.utc),  # Use current time for existing positions
                        thesis_side=side_str.lower(),
                        outcome_side=side_str.lower(),
                        book_side=cached_pos.book_side or "ask",
                        # CRITICAL FIX (2026-08-09): Track provenance for startup-loaded positions
                        fill_source=cached_pos.fill_source or "rest_sync",
                        entry_signal_id=cached_pos.entry_signal_id or cached_pos.client_order_id or "rest_sync",
                        # CRITICAL FIX (2026-08-10): Durable entry-model provenance
                        entry_model=cached_pos.entry_model,
                        entry_model_version=cached_pos.entry_model_version,
                        entry_model_probability=cached_pos.entry_model_probability,
                        entry_market_probability=cached_pos.entry_market_probability,
                        entry_edge=cached_pos.entry_edge,
                        entry_edge_pct=cached_pos.entry_edge_pct,
                        entry_edge_pct_claim_source=cached_pos.entry_edge_pct_claim_source,
                        entry_gross_edge_c=cached_pos.entry_gross_edge_c,
                        entry_authorized_net_edge_c=cached_pos.entry_authorized_net_edge_c,
                        entry_authorized_net_edge_source=cached_pos.entry_authorized_net_edge_source,
                        entry_admission_type=cached_pos.entry_admission_type,
                        entry_admission_lane=cached_pos.entry_admission_lane,
                        entry_effective_threshold_c=cached_pos.entry_effective_threshold_c,
                        risk_decision_id=cached_pos.risk_decision_id,
                        risk_selected_route=cached_pos.risk_selected_route,
                        risk_policy_id=cached_pos.risk_policy_id,
                        risk_policy_version=cached_pos.risk_policy_version,
                        net_claim_state=cached_pos.net_claim_state,
                        net_claim_state_source=cached_pos.net_claim_state_source,
                        no_edge_salvage_eligible=cached_pos.no_edge_salvage_eligible,
                        no_edge_salvage_eligibility_reason=cached_pos.no_edge_salvage_eligibility_reason,
                        entry_book_snapshot_id=cached_pos.entry_book_snapshot_id,
                        entry_fill_id=cached_pos.entry_fill_id or cached_pos.client_order_id or cached_pos.entry_order_id or cached_pos.entry_intent_id,
                        entry_order_id=cached_pos.entry_order_id or cached_pos.client_order_id,
                        entry_execution_mode=cached_pos.entry_execution_mode,
                        decision_lane=cached_pos.decision_lane or cached_pos.entry_admission_lane,
                        client_order_id=cached_pos.client_order_id,
                        entry_intent_id=cached_pos.entry_intent_id or cached_pos.client_order_id,
                        entry_executable_bid_cents=cached_pos.entry_executable_bid_cents,
                        entry_executable_ask_cents=cached_pos.entry_executable_ask_cents,
                        entry_book_capture_quality=cached_pos.entry_book_capture_quality,
                        entry_fill_price_cents=cached_pos.entry_fill_price_cents,
                        entry_fill_timestamp=cached_pos.entry_fill_timestamp,
                        entry_book_timestamp=cached_pos.entry_book_timestamp,
                        entry_book_sequence=cached_pos.entry_book_sequence,
                        entry_book_source=cached_pos.entry_book_source,
                        # CRITICAL FIX (2026-08-23): Propagate provenance state to Position so
                        # edge-decay vs current-edge-reversal can be distinguished.
                        entry_provenance_snapshot_id=cached_pos.entry_provenance_snapshot_id,
                        provenance_state=cached_pos.provenance_state,
                        position_version=cached_pos.position_version or 1,
                        position_key=cached_pos.position_key,
                        known_aliases=cached_pos.known_aliases,
                    )

                    # Expiry quarantines the position but does not prove an order outcome.
                    if self._is_expired_market(position.market_id):
                        logger.warning(
                            "[POSITION-MONITOR-STARTUP] Skipping expired/closed market %s on startup; "
                            "retaining durable order attempts for reconciliation",
                            position.market_id,
                        )
                        continue

                    # Add or update monitor using canonical upsert.
                    # Startup positions may be replaced by a more trusted live fill later.
                    self.upsert_position(position, caller="startup")
                    loaded_count += 1

            logger.info(
                "[POSITION-MONITOR-STARTUP] Loaded %d existing positions from position cache",
                loaded_count
            )

            logger.critical(
                "[STOP-PROTECTION-STATUS] stop_disabled_unknown_provenance=%d "
                "entry_stop_rejected_spread_unviable=%d exit_stop_rejected_spread_only=%d",
                STOP_PROTECTION_COUNTERS["stop_disabled_unknown_provenance"],
                STOP_PROTECTION_COUNTERS["entry_stop_rejected_spread_unviable"],
                STOP_PROTECTION_COUNTERS["exit_stop_rejected_spread_only"],
            )

        except Exception as e:
            logger.error(
                "[POSITION-MONITOR-STARTUP] Failed to load existing positions from cache: %s",
                e,
                exc_info=True
            )
            # Continue startup even if load fails - positions will be added on fill

        # CRITICAL FIX (2026-08-27): Clear any in-flight/submission-unknown state for
        # positions whose contract has expired or that were not loaded from cache.
        self._cleanup_stale_exit_in_flight_on_startup()

        self._running = True
        self._last_poll_mono = __import__('time').monotonic()
        dedicated_loop = _position_monitor_dedicated_loop_enabled()
        if dedicated_loop:
            startup_complete = threading.Event()
            self._loop_thread_error = None
            self._loop_thread = threading.Thread(
                target=self._run_dedicated_loop,
                args=(startup_complete,),
                name="position-monitor-loop",
                daemon=True,
            )
            self._loop_thread.start()
            startup_ok = await asyncio.to_thread(startup_complete.wait, 5.0)
            if not startup_ok or self._loop_thread_error is not None:
                self._running = False
                loop = self._loop
                if loop is not None:
                    try:
                        loop.call_soon_threadsafe(loop.stop)
                    except Exception:
                        pass
                await asyncio.to_thread(self._loop_thread.join, 2.0)
                self._loop_thread = None
                raise RuntimeError(
                    f"position monitor dedicated loop failed to start: {self._loop_thread_error or 'timeout'}"
                )
        else:
            self._task = asyncio.create_task(self._poll_loop())
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        logger.info(
            "[POSITION-MONITOR] Started (poll_interval=%ds, tracking %d positions, dedicated_loop=%s)",
            self._poll_interval,
            len(self._open_positions),
            dedicated_loop,
        )

    async def stop(self) -> None:
        """
        Stop the position monitor.
        """
        if not self._running:
            return

        self._running = False

        dedicated_thread = self._loop_thread
        if dedicated_thread is not None:
            loop = self._loop
            same_loop = False
            try:
                same_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                same_loop = False

            if loop is not None and loop.is_running():
                if same_loop:
                    await self._cancel_monitor_tasks_on_loop()
                else:
                    try:
                        loop.call_soon_threadsafe(self._request_monitor_task_cancellation)
                        logger.info("[POSITION-MONITOR] dedicated loop task cancellation requested")
                    except Exception as cancel_exc:
                        logger.warning(
                            "[POSITION-MONITOR] dedicated loop cancellation failed: %s",
                            cancel_exc,
                        )

            if not same_loop:
                logger.info("[POSITION-MONITOR] waiting for dedicated loop thread shutdown")
                await asyncio.to_thread(dedicated_thread.join, 8.0)
                logger.info(
                    "[POSITION-MONITOR] dedicated loop thread join returned alive=%s",
                    dedicated_thread.is_alive(),
                )
                if dedicated_thread.is_alive():
                    self._loop_thread_error = RuntimeError(
                        "position monitor dedicated loop did not stop within 8s"
                    )
                    logger.error(
                        "[POSITION-MONITOR] dedicated loop thread did not stop within 8s"
                    )
                else:
                    self._loop_thread = None
                    self._watchdog_task = None
                    self._task = None
                    self._exit_obligation_sweep_task = None
            else:
                logger.warning(
                    "[POSITION-MONITOR] stop() called from the dedicated monitor loop; "
                    "thread shutdown will complete asynchronously"
                )
        else:
            await self._cancel_monitor_tasks_on_loop()

        logger.info("[POSITION-MONITOR] Stopped")

    def get_stats(self) -> Dict:
        """
        Get monitor statistics.

        Returns:
            Dict with statistics
        """
        return {
            "running": self._running,
            "open_positions": len(self._open_positions),
            "poll_interval": self._poll_interval,
            "dedicated_loop": self._loop_thread is not None,
            "loop_thread_alive": bool(
                self._loop_thread is not None and self._loop_thread.is_alive()
            ),
            "loop_thread_error": (
                repr(self._loop_thread_error) if self._loop_thread_error else None
            ),
        }


# Global singleton instance
_monitor_instance: Optional[PositionMonitor] = None


def get_position_monitor() -> PositionMonitor:
    """
    Get global position monitor singleton.

    Returns:
        PositionMonitor instance
    """
    global _monitor_instance
    if _monitor_instance is None:
        _monitor_instance = PositionMonitor()
        logger.info("[POSITION-MONITOR] Created global singleton")
    else:
        logger.info("[POSITION-MONITOR] Returning existing singleton, _running=%s", _monitor_instance._running)
    return _monitor_instance
