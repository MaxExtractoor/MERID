"""Canonical trade decision contract for 15-minute crypto binaries.

A TradeDecision is the single source of truth for whether an asset has a
tradable edge.  It is produced once per asset per cycle by the hybrid decision
engine and consumed by the candidate selector, risk manager, order router, and
monitor.  Price-only rules must never produce a candidate; they may only be
inputs to the decision engine.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import statistics
import threading
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Tuple

from merid.risk.probability.tail_calibrator import load_tail_calibrator
from merid.prediction import evidence_policy
from merid.prediction import evidence_health
from merid.prediction import current_build_provisional as _cbp
from merid.prediction.threshold_cells import (
    THRESHOLD_CELLS,
    bump_cell_funnel,
    cell_admission,
    cell_region_registered,
    cell_fills_today,
    emit_cell_lifecycle,
    explain_cell_miss,
    get_cell_state,
    threshold_cell_admission_allowed,
    resolve_threshold_cell,
    SOFT_EVIDENCE_CODES,
)
from merid.prediction.rejection_counterfactual import log_rejected_candidate
from merid.prediction import fade_gate as _fade_gate
from merid.prediction import empirical_price_calibration as _epc
from merid.prediction import model_calibration_log as _mcl
from merid.prediction import forecast_event as _fe
from merid.prediction.settlement_distribution import SettlementDistribution
from merid.data.ingress_replay import replay_time
from merid.event_venues.kalshi.price_grid import quantize_cents_noise
from merid.audit.replay_state_diff import (
    record_state_checksum,
    state_checksum_capture_enabled,
)
from utils.logger import get_logger

logger = get_logger("merid.prediction.trade_decision")


# Minimum posterior for a regime classification to be usable.
MIN_REGIME_POSTERIOR = Decimal(os.environ.get("MERID_MIN_REGIME_POSTERIOR", "0.5"))

# Absolute minimum model probability for a side to be considered.  The
# effective per-side floor is computed in _min_p_for_side and is
# price-aware: p_selected must exceed executable_entry_price + all-in cost
# reserve (entry_fee + exit_cost_reserve + model_risk_reserve).  This
# preserves positive-EV cost-basis trades on cheap contracts without the
# old unconditional 0.5 directional-confidence veto.
TRADE_DECISION_MIN_P_SELECTED = float(os.environ.get("MERID_TRADE_DECISION_MIN_P_SELECTED", "0.0"))
# 2026-10-15: Counter-model directional gate (last-96 fill alignment audit).
# The economic argmax may select the side the model scores as the underdog
# (p_selected < 0.5) whenever its executable price sits below model fair.
# Realized over the last 96 fills: 14 opposite-side executions, 11 of them
# model-right/exec-wrong (~-$5.5 combined); underdog fills won 22% vs a ~35%
# average breakeven.  The gate makes a counter-model side eligible only under
# an explicit premium rather than banning it outright:
#   p_selected < MERID_COUNTER_MODEL_P_FLOOR   -> side ineligible outright
#   0.45 <= p < 0.5 and eff_edge < bound + MERID_COUNTER_MODEL_EDGE_MIN
#                                              -> ineligible
# The 8c premium default covers the measured 2-5pp underdog calibration
# inflation plus the normal margin.  Disable with MERID_COUNTER_MODEL_GATE=0
# (restores the pre-gate pure-argmax behavior).
MERID_COUNTER_MODEL_GATE = os.environ.get(
    "MERID_COUNTER_MODEL_GATE", "1"
).strip().lower() in ("1", "true", "yes")
MERID_COUNTER_MODEL_P_FLOOR = float(
    os.environ.get("MERID_COUNTER_MODEL_P_FLOOR", "0.45")
)
MERID_COUNTER_MODEL_EDGE_MIN = float(
    os.environ.get("MERID_COUNTER_MODEL_EDGE_MIN", "0.08")
)

# Minimum net edge (as a fraction of notional) for a side to be selected.
# 2026-08-30: Lowered to 0.02 (2%) as the hard global floor.  The actual
# threshold used at decision time is computed by ``_compute_dynamic_min_required_edge``,
# which adds an asset-tier base, a price-convexity term (halved on >=50c held
# prices), and the FLB longshot premium below 50c.  The bid/ask spread is not
# added again here: the taker-ask entry price and the pi* cost stack already
# charge it once each.  The resolved live config may raise this floor further,
# but never below the hard 0.02 floor.
TRADE_DECISION_MIN_REQUIRED_EDGE = float(os.environ.get("MERID_TRADE_DECISION_MIN_REQUIRED_EDGE", "0.02"))

# 2026-10-02: Marginal-band threshold relief.  The settled-rejection
# counterfactual (541k rejected candidates, joined to outcomes) shows the
# 0-1c and 1-2c bands *below* the gate are net profitable (+3.76c and
# +2.96c per trade) — but only at held prices 50-89c; the <50c and >=90c
# cohorts rejected at the margin were correctly blocked.  The formula
# threshold in that band is therefore reduced by a bounded constant,
# floored at the global hard floor.  Approved threshold-cell and
# provisional-cell values are untouched (they replace the formula output).
# Override with MERID_EDGE_MID_BAND_RELIEF_CENTS; set 0 to disable.
MERID_EDGE_MID_BAND_RELIEF_CENTS = max(
    0.0, float(os.environ.get("MERID_EDGE_MID_BAND_RELIEF_CENTS", "1.5"))
)
MERID_EDGE_MID_BAND_LO_CENTS = float(
    os.environ.get("MERID_EDGE_MID_BAND_LO_CENTS", "50")
)


def _risk_scaled_sizing_enabled() -> bool:
    """Whether equal-worst-case-dollar-loss entry sizing is enabled."""
    try:
        from merid.prediction.unified_sizing import risk_scaled_sizing_enabled

        return risk_scaled_sizing_enabled()
    except Exception:
        return os.environ.get("MERID_RISK_SCALED_SIZING_ENABLED", "1").strip().lower() in (
            "1", "true", "yes", "on",
        )


def _per_trade_loss_budget_cents() -> float:
    """Max worst-case upfront loss per entry, in cents."""
    try:
        from merid.prediction.unified_sizing import per_trade_loss_budget_cents

        return per_trade_loss_budget_cents()
    except Exception:
        try:
            return min(50.0, float(os.environ.get("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")))
        except Exception:
            return 50.0


def _fav_settle_align_enabled() -> bool:
    """2026-10-22: MERID_FAV_SETTLE_ALIGN_ENABLED=1 vetoes expensive
    favorite entries whose settlement reference (spot vs strike) is
    currently against the held side.  Read live."""
    return os.environ.get("MERID_FAV_SETTLE_ALIGN_ENABLED", "0").strip().lower() in (
        "1", "true", "yes",
    )


def _fav_settle_align_min_price_cents() -> float:
    """Entry price (cents) at/above which the alignment gate applies.
    Below this the contract is cheap enough that adverse-reference buys
    are positive-skew tail plays rather than stale-favorite mistakes."""
    try:
        return float(os.environ.get("MERID_FAV_SETTLE_ALIGN_MIN_PRICE_CENTS", "80"))
    except Exception:
        return 80.0
MERID_EDGE_MID_BAND_HI_CENTS = float(
    os.environ.get("MERID_EDGE_MID_BAND_HI_CENTS", "89")
)

# 2026-10-12: marginal near-miss unlock (operator-directed).  Additional
# bound relief for the cohort missing the gate by <=3c, scoped to held
# prices >= MERID_EDGE_MARGINAL_RELIEF_LO_CENTS — the range where the
# settled counterfactual (n=20,744 rejected candidates) showed the
# below-gate marginal cohort profitable (+2.5c..+10c/trade).  Sub-35c is
# excluded: the same join showed the marginal cohort toxic there
# (-0.4c..-0.9c).  When the relief applies, the post-formula clamp floor
# drops from 0.02 to 0.0 so the relief is not absorbed by the clamp;
# claimed-negative-edge candidates are still vetoed downstream by
# cost_basis / no_positive_executable_edge.  Formula path only —
# threshold-cell, provisional-cell, and settlement-lane bounds untouched.
# Default 0 (disabled).  2026-10-14: superseded in production by the
# bounded marginal-band lane (merid/prediction/marginal_band_lane.py) —
# the global relief is an uncapped version of the same relaxation, so a
# nonzero value shadows the bounded lane (warning below).
MERID_EDGE_MARGINAL_RELIEF_CENTS = max(
    0.0, float(os.environ.get("MERID_EDGE_MARGINAL_RELIEF_CENTS", "0"))
)
MERID_EDGE_MARGINAL_RELIEF_LO_CENTS = float(
    os.environ.get("MERID_EDGE_MARGINAL_RELIEF_LO_CENTS", "35")
)

# Deployment guard: the bounded marginal-band lane rescues the same
# near-miss population this relief admits unconditionally.  If both are
# active the relief wins silently and the lane records nothing — warn at
# startup so a future .env edit cannot shadow the lane unnoticed.
if MERID_EDGE_MARGINAL_RELIEF_CENTS > 0.0 and os.environ.get(
    "MERID_MBAND_LANE_ENABLED", "1"
).strip().lower() in ("1", "true", "yes"):
    logger.warning(
        "[MBAND-LANE] MERID_EDGE_MARGINAL_RELIEF_CENTS=%.2f is active while "
        "the bounded marginal-band lane is enabled — the global relief "
        "admits near-misses first, so decision_lane=marginal_band stays "
        "dormant. Set the relief to 0 to evaluate the bounded lane.",
        MERID_EDGE_MARGINAL_RELIEF_CENTS,
    )

def _counter_model_prov_exempt() -> bool:
    """``MERID_COUNTER_MODEL_PROV_EXEMPT=1`` lifts the directional gate for
    current_build_provisional-owned sides only — the same operator opt-in
    pattern as ``MERID_PROVISIONAL_COINFLIP_EXEMPT`` for the moneyness veto.
    Default off: the probe's pinned-to-strike mandate does not silently
    re-open the counter-model loss class for the rest of the book."""
    return os.environ.get(
        "MERID_COUNTER_MODEL_PROV_EXEMPT", "0"
    ).strip().lower() in ("1", "true", "yes", "on")


def _provisional_coinflip_exempt() -> bool:
    """2026-10-12 operator directive: current_build_provisional lanes carry
    explicit paid-telemetry negative-EV floors (ETH/SOL/XRP-YES -4.0c)
    whose purpose is buying settlement data in unqualified regions —
    which includes pinned-to-strike cells the coinflip veto otherwise
    suppresses.  Exempt provisional-owned sides only; formula and
    threshold-cell paths keep the veto.  Default off."""
    return os.environ.get("MERID_PROVISIONAL_COINFLIP_EXEMPT", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )

# Hard entry-price floor for the held side.  Contracts with a held-side price
# below this (in cents) are rejected because the 7-day data showed 0/16 wins in
# the 0-19c tail.  Override with MERID_MIN_HELD_PRICE_CENTS to raise/lower.
# 2026-08-28: raised to 35c to match the cheap-tail filter.
# 2026-09-25: lowered to 25c on the settled rejection counterfactual (390k
# classified candidates): rejected 25-29c entries netted +18.5c/trade (47% win)
# and 30-34c +10.3c/trade (44% win) after fees, while 15-19c (-2.4c/trade) and
# 20-24c (-3.4c/trade) stayed net-negative.  25c is the empirical boundary.
# Trades below this floor are only allowed when the model probability is
# exceptionally high (see MERID_CHEAP_TAIL_P_EXCEPTION).
MERID_MIN_HELD_PRICE_CENTS = max(0.0, float(os.environ.get("MERID_MIN_HELD_PRICE_CENTS", "25")))

# Low-price policy is shadow-only by default. It records the proposed policy
# without changing live admission until replay and calibration evidence support
# a separately authorized canary.
MERID_ENTRY_POLICY_MODE = os.environ.get("MERID_ENTRY_POLICY_MODE", "shadow_compare").strip().lower()
MERID_SHADOW_MIN_HELD_PRICE_CENTS = float(
    os.environ.get("MERID_SHADOW_MIN_HELD_PRICE_CENTS", "10")
)
MERID_SHADOW_LOW_PRICE_MAX_CENTS = float(
    os.environ.get("MERID_SHADOW_LOW_PRICE_MAX_CENTS", "34")
)
MERID_SHADOW_MIN_NET_EDGE = float(
    os.environ.get("MERID_SHADOW_MIN_NET_EDGE", "0.08")
)
MERID_SHADOW_DEFAULT_MIN_NET_EDGE = float(
    os.environ.get("MERID_SHADOW_DEFAULT_MIN_NET_EDGE", "0.06")
)
MERID_SHADOW_UNCERTAINTY_MULTIPLIER = float(
    os.environ.get("MERID_SHADOW_UNCERTAINTY_MULTIPLIER", "2.0")
)
MERID_LOW_PRICE_CANARY_ASSETS = {
    value.strip().upper()
    for value in os.environ.get("MERID_LOW_PRICE_CANARY_ASSETS", "BTC,SOL").split(",")
    if value.strip()
}
MERID_LOW_PRICE_CANARY_SIDES = {
    value.strip().lower()
    for value in os.environ.get("MERID_LOW_PRICE_CANARY_SIDES", "no").split(",")
    if value.strip()
}

# Very high-confidence cheap-tail exception.  DISABLED by default (threshold 1.0)
# because 7-day data showed the cheap tail (0-19c held) has a near-zero realized
# win rate and the model is overconfident there.  The per-side isotonic
# recalibration must be proven out-of-sample before re-enabling any value < 1.0.
# 2026-09-10: Clamp to 1.0 because the separate cheap-tail canary lane is the
# only authorized path for 20-34c entries; the main lane must not be weakened.
MERID_CHEAP_TAIL_P_EXCEPTION = max(1.0, float(os.environ.get("MERID_CHEAP_TAIL_P_EXCEPTION", "1.0")))

# Tail calibration applies the isotonic correction from
# data/probability_tail_calibration.json (produced by scripts/calibrate_tail_probability.py).
# It caps model probability at historical actual_win_rate + buffer.
MERID_TAIL_CALIBRATION_ENABLED = os.environ.get("MERID_TAIL_CALIBRATION_ENABLED", "1").lower() in ("1", "true", "yes")
MERID_TAIL_CALIBRATION_BUFFER = float(os.environ.get("MERID_TAIL_CALIBRATION_BUFFER", "0.05"))
MERID_TAIL_CALIBRATION_PRICE_FLOOR = float(os.environ.get("MERID_TAIL_CALIBRATION_PRICE_FLOOR", "0.35"))
# 2026-08-30: When the NO tail curve is still the YES dual (not re-fit on
# real NO-held records), only apply the dual tail cap if the raw NO model
# probability is itself in the cheap-tail region.  Capping a moderate or
# high raw p_no down to 0.05 based on a derived dual is an over-correction
# that structurally suppresses the NO side.  This is a stop-gap until the
# real NO curve is fit.
MERID_TAIL_CALIBRATION_NO_DUAL_RAW_FLOOR = float(
    os.environ.get("MERID_TAIL_CALIBRATION_NO_DUAL_RAW_FLOOR", "0.20")
)
MERID_TAIL_CALIBRATION_NO_DUAL_TRANSITION = float(
    os.environ.get("MERID_TAIL_CALIBRATION_NO_DUAL_TRANSITION", "0.05")
)

# 2026-09-25: Full-range calibration cap.  The realized bucket join (324
# settled entries, 2026-08-25..2026-09-25) showed the model's unverified edge
# is the loss source at EVERY price, not just the cheap tail: NO 30-39c won
# 30.9% (-343c) and YES 50-59c won 42.9% (-253c).  The PAVA artifact covers
# 5-99c on both sides, so apply the observed win-rate cap at any held price,
# not only below the tail floor.  Disable with MERID_CALIBRATION_CAP_FULL_RANGE=0
# to revert to tail-only caps.
MERID_CALIBRATION_CAP_FULL_RANGE = os.environ.get(
    "MERID_CALIBRATION_CAP_FULL_RANGE", "1"
).strip().lower() in ("1", "true", "yes")

# 2026-09-25: Evidence floor.  A price cell is only tradeable when the
# historically observed win rate at that held-side price clears the entry
# cost by an explicit margin.  This is a static, model-independent
# eligibility check: the model's own probability still has to clear its own
# EV/min-edge gates, but no amount of model confidence can open a cell whose
# observed bucket rate does not cover price + fee + margin.
MERID_CALIBRATION_EVIDENCE_MARGIN = float(
    os.environ.get("MERID_CALIBRATION_EVIDENCE_MARGIN", "0.01")
)

# 2026-09-28: Live rolling entry-evidence gate.  The static calibration
# artifact above is only refit offline, so a regime break keeps passing the
# frozen evidence floor for days — BTC NO-side entries decayed 77% -> 45%
# win rate over 2026-09-26..28 (~300 settled entries) while the static floor
# kept admitting the same cells.  The decision audit ledger rebuilds
# data/live_entry_evidence.json on every settlement with trailing-window
# win rates per (asset, side) and per (asset, side, 10c price bucket).  A
# cell fails closed when its *recent* observed win rate no longer clears
# entry price + fee + margin, and an asset+side fails entirely when the
# cohort's trailing win rate no longer covers its mean entry price.
# Fail-open when the artifact is absent or a cohort has too few samples —
# the static floor still applies.  Disable with MERID_LIVE_EVIDENCE_GATE=0.
MERID_LIVE_EVIDENCE_GATE = os.environ.get(
    "MERID_LIVE_EVIDENCE_GATE", "1"
).strip().lower() in ("1", "true", "yes")
MERID_LIVE_EVIDENCE_MARGIN = float(
    os.environ.get("MERID_LIVE_EVIDENCE_MARGIN", "0.03")
)
MERID_LIVE_EVIDENCE_MIN_ASSET_SAMPLES = int(
    os.environ.get("MERID_LIVE_EVIDENCE_MIN_ASSET_SAMPLES", "30")
)
MERID_LIVE_EVIDENCE_MIN_CELL_SAMPLES = int(
    os.environ.get("MERID_LIVE_EVIDENCE_MIN_CELL_SAMPLES", "15")
)

# Fail-closed gate for externally supplied hybrid p_yes.  Bachelier-only is the
# live baseline; a hybrid probability is only accepted when this flag is
# explicitly enabled, and still subject to tail calibration / π* / floor gates.
MERID_TRADE_DECISION_ALLOW_HYBRID_P = os.environ.get("MERID_TRADE_DECISION_ALLOW_HYBRID_P", "").strip().lower() in ("1", "true", "yes")

# Per-bucket π* EV gate.  The minimum required p_selected for a positive
# risk-adjusted EV is (held_price + fee + risk_premium) / 100.  The risk
# premium is tiered by held price to reflect the observed tail overconfidence:
# cheap-tail contracts need a much larger safety margin than high-price ones.
MERID_PI_STAR_TIERED = os.environ.get("MERID_PI_STAR_TIERED", "1").lower() in ("1", "true", "yes")
MERID_PI_STAR_FLAT_PREMIUM_CENTS = int(os.environ.get("MERID_PI_STAR_FLAT_PREMIUM_CENTS", "0"))
MERID_PI_STAR_TIERS_CENTS = os.environ.get("MERID_PI_STAR_TIERS_CENTS", "0:40,20:25,40:10,60:0")

# 2026-09-23: Favorite-longshot-bias reserve.  Kalshi microstructure research
# (Burgi et al. 2025 / CEPR DP20631, 300k+ contracts) shows contracts priced
# below ~50c win less often than break-even while >50c contracts earn a small
# positive return.  The slope scales an additional required net edge that grows
# linearly as the held price falls below 0.50: slope * (0.5 - price).
MERID_FLB_LONGSHOT_SLOPE = float(os.environ.get("MERID_FLB_LONGSHOT_SLOPE", "0.15"))

# 2026-09-27: Market-lean fade gate.  Settled-fill cohort analysis
# (scripts/_fade_vs_aligned_analysis.py, 75 filled entries) showed entries
# that trade AGAINST a meaningful market lean are toxic for some assets and
# profitable for others:
#   BTC fades: n=14, 36% WR, -5.7c/trade   (blocked)
#   XRP fades: n=5,  40% WR, -13.8c/trade  (blocked)
#   DOGE fades:n=2,  0% WR,  -42c/trade    (blocked)
#   ETH fades: n=5,  100% WR, +45c/trade   (allowed)
#   SOL fades: n=5,  80% WR, +35.4c/trade  (allowed)
# The toxic anatomy is always the same: market leans +12..24c, the model's
# lean agrees in DIRECTION but is weaker in magnitude, so the relative-price
# EV diff selects the opposite side and we systematically sell into the
# prevailing move.  Fading leans below ~10c was net-positive (+19c/trade),
# so only meaningful leans are gated.
#
# 2026-11-12: the static allowlist is RETIRED as the default.  A 24,389-
# candidate counterfactual audit against settlement_outcomes showed the
# blocked NO-fade cohorts were net POSITIVE on current maker routes
# (BTC +3.5c, DOGE +3.2c per window; XRP-YES fades remained toxic at
# -9.2c), and the allowlist could never release an asset whose cohort
# recovered.  fade_gate.py now gates per (asset, side) on a rolling
# settled-counterfactual window with hysteresis — blocks form only on
# proven-toxic trailing cohorts and release automatically on recovery or
# stale evidence.  MERID_FADE_GATE_MODE=allowlist restores this static
# list; =off disables the gate entirely.
MERID_FADE_BLOCK_MIN_LEAN_CENTS = float(
    os.environ.get("MERID_FADE_BLOCK_MIN_LEAN_CENTS", "10.0")
)
MERID_FADE_ALLOWED_ASSETS = {
    s.strip().upper()
    for s in os.environ.get("MERID_FADE_ALLOWED_ASSETS", "ETH,SOL").split(",")
    if s.strip()
}

# 2026-09-29: Walk-forward asset x TTE canonical-probability calibration.
# scripts/build_walkforward_calibrator.py fits C_{asset,tte}(p_yes_raw) on
# first-observation-per-(market,tte_bucket) settled records and ships
# "identity" for any cell whose OOS Brier/log-loss does not improve, so
# loading the artifact is safe: unproven cells are literal no-ops.
# Applied once to the canonical (anchored) p_yes BEFORE the per-side
# evidence caps, preserving p_no = 1 - p_yes coherence while caps remain
# safety bounds.  Disable with MERID_WALKFWD_CAL_ENABLED=0.
MERID_WALKFWD_CAL_ENABLED = os.environ.get(
    "MERID_WALKFWD_CAL_ENABLED", "1"
).strip().lower() in ("1", "true", "yes")
_WALKFWD_CAL_DEFAULT_PATH = os.path.join(
    "data", "calibration", "walkforward_calibrator.json"
)
_WALKFWD_CAL_PATH = os.environ.get(
    "MERID_WALKFWD_CAL_PATH", _WALKFWD_CAL_DEFAULT_PATH
)
_walkfwd_cal_cache: Dict[str, Any] = {"mtime": None, "artifact": None}


def _walkforward_tte_bucket(seconds_to_expiry: float) -> str:
    if seconds_to_expiry > 600.0:
        return "early"
    if seconds_to_expiry >= 300.0:
        return "mid"
    return "late"


def _load_walkforward_calibrator() -> Optional[Dict[str, Any]]:
    """Load the walk-forward calibration artifact (mtime-cached).

    Hermetic-test guard (same convention as ``_load_live_evidence``): under
    pytest the machine-local default artifact is ignored so a live-rebuilt
    calibrator can never change unrelated test outcomes.  Tests opt in by
    setting ``MERID_WALKFWD_CAL_PATH`` or monkeypatching ``_WALKFWD_CAL_PATH``.
    """
    if not MERID_WALKFWD_CAL_ENABLED:
        return None
    if (
        _WALKFWD_CAL_PATH == _WALKFWD_CAL_DEFAULT_PATH
        and "MERID_WALKFWD_CAL_PATH" not in os.environ
        and (
            "PYTEST_CURRENT_TEST" in os.environ
            or os.environ.get("MERID_ENV", "").strip().lower() in ("test", "ci")
        )
    ):
        return None
    try:
        mtime = os.path.getmtime(_WALKFWD_CAL_PATH)
        if _walkfwd_cal_cache["artifact"] is not None and _walkfwd_cal_cache["mtime"] == mtime:
            return _walkfwd_cal_cache["artifact"]
        with open(_WALKFWD_CAL_PATH, "r", encoding="utf-8") as f:
            artifact = json.load(f)
        if artifact.get("version") != "walkforward_v1":
            return None
        _walkfwd_cal_cache["mtime"] = mtime
        _walkfwd_cal_cache["artifact"] = artifact
        return artifact
    except Exception:
        return None


def _walkforward_calibrate_p_yes(asset: str, seconds_to_expiry: float, p_yes: float) -> Optional[float]:
    """Map canonical p_yes through the fitted (asset, tte) corrector.

    Returns None when the artifact is missing/disabled or the cell is
    identity — the caller leaves p_yes unchanged.  Output is clamped to
    [0.01, 0.99]; the caller's [0.05, 0.95] venue clamp still applies.
    """
    artifact = _load_walkforward_calibrator()
    if artifact is None:
        return None
    cell = (artifact.get("cells") or {}).get(
        f"{str(asset).upper()}:{_walkforward_tte_bucket(float(seconds_to_expiry))}"
    )
    if not cell:
        return None
    method = cell.get("method")
    if method == "isotonic":
        xs, ys = cell.get("x") or [], cell.get("y") or []
        if len(xs) < 2 or len(xs) != len(ys):
            return None
        p = float(p_yes)
        if p <= xs[0]:
            out = ys[0]
        elif p >= xs[-1]:
            out = ys[-1]
        else:
            lo, hi = 0, len(xs) - 1
            while hi - lo > 1:
                mid_i = (lo + hi) // 2
                if xs[mid_i] <= p:
                    lo = mid_i
                else:
                    hi = mid_i
            x0, x1, y0, y1 = xs[lo], xs[hi], ys[lo], ys[hi]
            out = y0 + (y1 - y0) * (p - x0) / max(x1 - x0, 1e-12)
        return max(0.01, min(0.99, float(out)))
    if method in ("platt", "pooled_platt"):
        a, b = float(cell.get("a", 0.0)), float(cell.get("b", 1.0))
        x = max(1e-6, min(1.0 - 1e-6, float(p_yes)))
        z = a + b * math.log(x / (1.0 - x))
        return max(0.01, min(0.99, 1.0 / (1.0 + math.exp(-z))))
    return None

# 2026-09-23: Minimum time-to-expiry for new entries.  Late-window fills were
# empirically the most adversely selected (momentum dominates the last minutes
# of a 15m window and the market is most efficient there).  New entries must
# have at least this many seconds remaining; exits are unaffected.
MERID_ENTRY_MIN_SECONDS_TO_EXPIRY = float(
    os.environ.get("MERID_ENTRY_MIN_SECONDS_TO_EXPIRY", "120")
)

# 2026-09-27: Operator kill switch — when the automatic exit policy is
# disabled, every entry necessarily holds to settlement.  Kalshi charges no
# fee on settlement, so charging an exit-cost reserve inside net_edge is a
# phantom cost that understates true hold-to-settlement EV.  The flag is
# module-level like the other env knobs; flag changes take effect on restart.
MERID_DISABLE_EXIT_POLICY = os.environ.get(
    "MERID_DISABLE_EXIT_POLICY", "0"
).strip().lower() in ("1", "true", "yes")

# 2026-10-05 (entry-throughput canary): policy-aware expected exit cost.
# The old reserve charged a full taker exit fee at 100% probability on every
# entry.  Under the current ``ev_gated`` discretionary mode only a fraction
# of positions ever submit an exit order — fills-ledger counts since the
# 2026-09-28 exit hardening show ~10% of entries, concentrated in
# hard_profit_lock on tail-priced positions — and settlement itself is
# fee-free on Kalshi.  The reserve is therefore ``p_trigger * taker_fee``
# rather than ``1.0 * taker_fee``:
#   * settlement lane / exits disabled          -> 0  ("hold_to_settlement")
#   * entries priced >= MERID_EXPECTED_EXIT_LOCK_PROXIMITY_CENTS can
#     plausibly print the MERID_HARD_PROFIT_LOCK_CENTS bid inside the window
#                                                -> MERID_EXPECTED_EXIT_PROB_TAIL
#   * every other entry                          -> MERID_EXPECTED_EXIT_PROB
# Exit orders are always IOC/taker when they fire, so the conditional cost
# stays the full taker fee; only the trigger probability is modeled.
# ``MERID_EXPECTED_EXIT_COST=0`` restores the legacy unconditional reserve.
MERID_EXPECTED_EXIT_COST = os.environ.get(
    "MERID_EXPECTED_EXIT_COST", "1"
).strip().lower() in ("1", "true", "yes")
MERID_EXPECTED_EXIT_PROB = float(
    os.environ.get("MERID_EXPECTED_EXIT_PROB", "0.10")
)
MERID_EXPECTED_EXIT_PROB_TAIL = float(
    os.environ.get("MERID_EXPECTED_EXIT_PROB_TAIL", "0.30")
)
MERID_EXPECTED_EXIT_LOCK_PROXIMITY_CENTS = float(
    os.environ.get("MERID_EXPECTED_EXIT_LOCK_PROXIMITY_CENTS", "60")
)

# 2026-10-05 (entry-throughput canary): counter-regime admission.  The
# categorical countertrend veto closed half the side-space whenever the
# tick-run regime was confirmed — including genuinely large, independently
# supported reversal edges.  In "penalty" mode the veto becomes an elevated
# absolute net-edge floor for the counter-regime side (default 8c — far
# above the ordinary dynamic bound) plus a degraded-quote ban; the deep-ITM
# exception inside ``regime_entry_block`` is unchanged, and ``veto``
# restores the categorical block.
MERID_COUNTER_REGIME_MODE = os.environ.get(
    "MERID_COUNTER_REGIME_MODE", "penalty"
).strip().lower()
MERID_COUNTER_REGIME_MIN_EDGE = float(
    os.environ.get("MERID_COUNTER_REGIME_MIN_EDGE_CENTS", "8.0")
) / 100.0
# 2026-10-14 (veto counterfactual): the countertrend veto is asymmetric —
# countertrend_no_rally_regime forfeited +5.48c/tr (n=2775) while
# countertrend_yes_selloff_regime saved -3.32c/tr (n=2320).  A per-side
# floor lets the NO side clear at a lower hurdle; unset falls back to the
# shared floor.
MERID_COUNTER_REGIME_MIN_EDGE_NO = float(
    os.environ.get(
        "MERID_COUNTER_REGIME_MIN_EDGE_NO_CENTS",
        os.environ.get("MERID_COUNTER_REGIME_MIN_EDGE_CENTS", "8.0"),
    )
) / 100.0
# 2026-10-14: penalty mode also required a non-degraded quote owner — on a
# host whose books are perpetually REST_VERIFIED_DEGRADED that clause makes
# the countertrend block a de-facto veto regardless of edge.  REST-owned
# quotes are already freshness/parity-gated upstream, so the ban is a
# double-gate; env opt-out keeps the veto semantics available.
MERID_COUNTER_REGIME_ALLOW_DEGRADED = os.environ.get(
    "MERID_COUNTER_REGIME_ALLOW_DEGRADED", "0"
).strip().lower() in ("1", "true", "yes")
# 2026-10-15 (FIX 8): per-side counter-regime mode.  The veto counterfactual
# measured the directions asymmetrically — countertrend YES into a confirmed
# selloff cohort ran -3.32c/tr (a categorical veto is the honest policy for
# that side) while countertrend NO into a rally forfeited +5.48c/tr (bounded
# penalty-mode admission is honest).  Each override falls back to the shared
# mode; "veto" restores the categorical block for that side only.
MERID_COUNTER_REGIME_MODE_YES = os.environ.get(
    "MERID_COUNTER_REGIME_MODE_YES", MERID_COUNTER_REGIME_MODE
).strip().lower()
MERID_COUNTER_REGIME_MODE_NO = os.environ.get(
    "MERID_COUNTER_REGIME_MODE_NO", MERID_COUNTER_REGIME_MODE
).strip().lower()

# 2026-11-16: bind the pinned-favorite lane to the directional-regime guard.
# The pf qualify path previously skipped ``_yes_regime_ok``/``_no_regime_ok``
# entirely (those checks live only in the normal-path branch of
# ``yes_qualifies``/``no_qualifies``), so a pf-band favorite could enter
# against a confirmed adverse regime signal — observed live as a SOL NO fill
# during ``RALLY_CONFIRMED`` that reversed to a loss.  When enabled, an
# in-band pf side must clear a categorical countertrend regime veto —
# unlike the normal path there is no deep-ITM exemption for this lane
# (2026-12-14; see the guard site for the full research rationale).
# Default on; set 0 to restore the regime-free probe.
MERID_PINNED_FAV_REGIME_GUARD = os.environ.get(
    "MERID_PINNED_FAV_REGIME_GUARD", "1"
).strip().lower() in ("1", "true", "yes", "on")

# 2026-11-17: sibling rescue-lane regime guard.  The drift_fav,
# cheap_no_settle, late_taker and trend_yes_hi qualifiers are OR-branches
# inside yes_qualifies/no_qualifies alongside the normal path, so — like
# pinned_fav before 206e5541 — they never consulted ``_X_regime_ok`` and
# could qualify against a confirmed adverse regime.  Observed live
# 2026-11-17: five cheap_no_settle NO fills went 0/5 (-$9.08), including
# RALLY_CONFIRMED entries on ETH and DOGE that regime_entry_block would
# have vetoed on the normal path.  Rebind the same way as pf; the
# deep-ITM exception and per-side penalty mode still apply through
# ``_X_regime_ok``.  reversal_scalp lanes are exempt by design — they are
# bounded countertrend instruments gated by their own regime+bounce
# match.  Default on; set 0 to restore regime-free lane admission.
MERID_RESCUE_LANE_REGIME_GUARD = os.environ.get(
    "MERID_RESCUE_LANE_REGIME_GUARD", "1"
).strip().lower() in ("1", "true", "yes", "on")

# 2026-10-05 (entry-throughput canary): evidence "transferrable" tier.  A
# sparse exact cell whose price-matched pooled level already cleared its
# posterior-LCB margin check is supported evidence, not blind exploration —
# it skips the escape vetoes (which were built for zero-evidence trials)
# but must clear an extra margin premium over its active edge bound.
MERID_EVIDENCE_TRANSFER_EXTRA_C = float(
    os.environ.get("MERID_EVIDENCE_TRANSFER_EXTRA_CENTS", "1.0")
)

# 2026-10-05 (entry-throughput canary): top-edge IOC canary lane.  When the
# full bound rejects the taker pass on edge alone, the side may still
# qualify at a reduced floor — but only on a pristine verified quote with
# adequate depth, fresh book state, and no WS/REST divergence, and only
# through the bounded ``canary_taker`` lane (1 contract, IOC, daily cap).
MERID_CANARY_LANE_ENABLED = os.environ.get(
    "MERID_CANARY_LANE_ENABLED", "1"
).strip().lower() in ("1", "true", "yes")
MERID_CANARY_MIN_EDGE = float(
    os.environ.get("MERID_CANARY_MIN_EDGE_CENTS", "2.0")
) / 100.0
MERID_CANARY_DAILY_MAX = int(
    os.environ.get("MERID_CANARY_DAILY_MAX", "8")
)
# 2026-12-21: tuition-capped coin-flip exemption for the canary lane.  The
# moneyness veto is self-concealing for the marginal cohort — vetoed
# candidates die pre-selection and never reach the evidence store, so no
# measurement of the zone can ever accrue while the canary core-gates
# enforce it.  The veto zone (|z|<0.5) spans probability 31-69% — far
# wider than a true coin flip — and the marginal-edge cohort the canary
# exists to measure concentrates exactly there.  The exemption mirrors the
# provisional lane's tuition cap: below 50c the information is cheap
# (1-50c risk/contract at 1-ct sizing); above it the veto binds because
# the measured-toxic cohort (2026-10-07: negative despite 59-61% win
# rates) was entries paying 60c+ for directional edge — and directional
# existence is answered cheaply before the expensive-side question is
# even worth asking.  Kill switch: MERID_CANARY_COINFLIP_EXEMPT=0.
MERID_CANARY_COINFLIP_EXEMPT = os.environ.get(
    "MERID_CANARY_COINFLIP_EXEMPT", "1"
).strip().lower() in ("1", "true", "yes")
MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C = float(
    os.environ.get("MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C", "50")
)

# 2026-09-23: Market-anchor shrinkage.  Kalshi short-dated crypto binaries are
# arbitraged tick-for-tick against spot and are essentially perfectly
# calibrated inside the last minutes (prediction-market-efficiency audits show
# every price band's implied probability inside the CI of realized frequency).
# The raw model probability is therefore shrunk toward the market-implied
# probability in logit space, with weight ramping from
# MERID_MARKET_ANCHOR_MIN_W at window open to MERID_MARKET_ANCHOR_MAX_W at
# expiry over MERID_MARKET_ANCHOR_WINDOW_S seconds.  A model that still shows
# edge after shrinkage has a defensible disagreement with the market; a model
# whose edge only exists pre-shrinkage does not.
MERID_MARKET_ANCHOR_MIN_W = float(os.environ.get("MERID_MARKET_ANCHOR_MIN_W", "0.25"))
MERID_MARKET_ANCHOR_MAX_W = float(os.environ.get("MERID_MARKET_ANCHOR_MAX_W", "0.85"))
MERID_MARKET_ANCHOR_WINDOW_S = float(os.environ.get("MERID_MARKET_ANCHOR_WINDOW_S", "900"))


# 2026-11-19: staleness-conditioned market precision.  The anchor premise
# ("arbitraged book = calibrated") holds only while the quote is fresh and
# price discovery is tight.  A stale quote or wide spread means the book
# has not repriced to current spot — exactly when raw-model deviation is
# signal rather than noise (forensics 2026-11-18: tail deviations beat the
# market +3.8% realized).  Scale market authority multiplicatively:
# quote age halves weight each MERID_ANCHOR_STALENESS_HALFLIFE_MS;
# spread wider than MERID_ANCHOR_SPREAD_REF_C scales linearly.  Never below
# MERID_ANCHOR_STALENESS_FLOOR — a stale prior still beats none.
# Mode (MERID_ANCHOR_STALENESS_MODE): off | shadow (default — indicators
# only, no behavior change) | live.
def _anchor_staleness_mode() -> str:
    m = os.environ.get("MERID_ANCHOR_STALENESS_MODE", "shadow").strip().lower()
    return m if m in ("off", "shadow", "live") else "off"


def _anchor_staleness_factor(
    quote_age_ms: Optional[float],
    spread_c: Optional[float],
) -> float:
    f = 1.0
    if quote_age_ms is not None:
        try:
            age = max(0.0, float(quote_age_ms))
        except (TypeError, ValueError):
            age = 0.0
        half_ms = max(
            float(os.environ.get("MERID_ANCHOR_STALENESS_HALFLIFE_MS", "3000")),
            1.0,
        )
        f *= 0.5 ** (age / half_ms)
    if spread_c is not None:
        try:
            spr = float(spread_c)
        except (TypeError, ValueError):
            spr = 0.0
        if spr > 0:
            ref = max(
                float(os.environ.get("MERID_ANCHOR_SPREAD_REF_C", "4.0")), 0.1
            )
            f *= min(1.0, ref / max(spr, ref))
    floor = float(os.environ.get("MERID_ANCHOR_STALENESS_FLOOR", "0.25"))
    return max(floor, min(1.0, f))

# 2026-09-23: Settlement-convergence lane.  Kalshi crypto 15m binaries settle
# on the mean of 60 one-second CF RTI samples in the final minute.  Once most
# of those samples are banked the outcome is near-determined while the order
# book still quotes the terminal price as live — that divergence is the
# structural edge (research: TWAP-settled binaries keep pricing ~0.50 while
# ~45/60 samples are already realized).  When a settlement-aware distribution
# is supplied and its favored side clears MERID_SETTLEMENT_LANE_MIN_P, entries
# are allowed inside the min-TTE/final-minute cutoffs down to
# MERID_SETTLEMENT_LANE_MIN_TTE_S.  Requires a minimum count of banked samples
# so the confidence claim is grounded in realized settlement data.
MERID_SETTLEMENT_LANE_ENABLED = os.environ.get(
    "MERID_SETTLEMENT_LANE_ENABLED", ""
).strip().lower() in ("1", "true", "yes")
MERID_SETTLEMENT_LANE_MIN_P = float(os.environ.get("MERID_SETTLEMENT_LANE_MIN_P", "0.84"))
MERID_SETTLEMENT_LANE_MIN_OBSERVED = int(os.environ.get("MERID_SETTLEMENT_LANE_MIN_OBSERVED", "10"))
MERID_SETTLEMENT_LANE_MIN_TTE_S = float(os.environ.get("MERID_SETTLEMENT_LANE_MIN_TTE_S", "30"))
MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS = float(os.environ.get("MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS", "97"))
# 2026-12-03 (post DOGE YES@84 -84c replay): settlement-lane price floor.
# The lane's economic premise is the convergence sweep — settlement already
# locked, collecting the last few cents.  Below the floor there IS no
# convergence cushion: at 84c the contract risks 84 to make 16 and needs an
# 84%+ true win rate just to break even.  External settled-tape calibration
# (Kalshi BTC 15m favorites, defirate Nov-2026): 85c favorites at TTE~60s
# win only ~88% — roughly breakeven for the MOST efficient asset before
# fees, worse for jumpier alts — and 1.6% of >=85c favorites at 1 minute
# still lose outright.  When the market prices 84c inside the settlement
# window it is reporting genuine unresolved uncertainty; the lane trusting
# its own distribution claim against that is a model-vs-market fight the
# realized evidence says the model loses.  90c aligns with the pinned_fav
# band bottom: sub-90 entries are not tail-convergence trades under any
# lane (the ev_probe owns the sub-90 experimental space on its own assets).
MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS = float(os.environ.get("MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS", "90"))
# 2026-10-12: the lane's probability claim is banked-sample arithmetic, not a
# live-price forecast, so the generic [0.05, 0.95] venue clamp must not crush
# it — a 0.9999 settlement probability at a 96c ask is exactly the edge the
# lane exists to capture.  The ceiling stays below 1.0 so the EV gate still
# prices residual model/feed error.  The router and intent contract apply the
# same lane-aware bound to intents stamped decision_lane="settlement_convergence".
MERID_SETTLEMENT_LANE_P_CAP = float(os.environ.get("MERID_SETTLEMENT_LANE_P_CAP", "0.99"))
# Lane-specific net-edge floor (probability fraction): the dynamic threshold
# charges live-model uncertainty reserves that double-count the distribution's
# own bridge-variance term, so the favored side uses this fixed hurdle instead.
MERID_SETTLEMENT_LANE_MIN_NET_EDGE = float(
    os.environ.get("MERID_SETTLEMENT_LANE_MIN_NET_EDGE_CENTS", "1.5")
) / 100.0
# 2026-11-22: price-conditioned deep-band floor.  Settled-eval counterfactual
# (decision_audit_evidence_outcomes, ~231 px>=98c tail-window evals over
# ~3.5d, buy-at-ask): +1.0-1.14c/contract realized at ~99.6% wins, while the
# 94-97c cohorts were negative (84-96% win vs ~95-98c breakeven).  At >=98c
# the gross-edge ceiling is ~2c so the 0.75c base floor is unreachable even
# when the banked-sample distribution is at maximum confidence; the deep
# floor still requires ~0.3c net edge after fee+reserves.  Same edge-fraction
# units as MERID_SETTLEMENT_LANE_MIN_NET_EDGE (0.01 = 1c).
MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS = float(
    os.environ.get("MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS", "90")
)
MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE = float(
    os.environ.get("MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_CENTS", "0.30")
) / 100.0
# 2026-12-08 (operator directive, realized-fill evidence): the settlement
# lane's deep-band floor is side-asymmetric in realized PnL — pooled
# fill_realized_bias shows NO 90-94c at +5.45c/contract realized (n=70,
# WR 97.6%, claimed +1.46c -> realized exceeds claimed by ~4c) while YES
# 90-94c realized -2.15c (n=59, claimed +1.44c) and YES 95+ -1.47c (n=58).
# The NO side's claim->realized gap means sub-floor evals (claimed edge
# 0.10-0.30c) still realize positive; the YES side's gap is negative, so
# its floor must NOT follow.  Defaults to the shared deep floor — lowering
# requires the explicit _NO_CENTS override.
MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_NO = float(
    os.environ.get(
        "MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_NO_CENTS",
        os.environ.get("MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_CENTS", "0.30"),
    )
) / 100.0
# Empirical break-rate cap for the deep band's tail-loss reserve: settled-
# eval counterfactual measured ~0.4% at px>=98c; 1% keeps >2x margin over
# the observed rate while still charging real pin-break risk.
MERID_SETTLEMENT_LANE_DEEP_MAX_TAIL_LOSS = float(
    os.environ.get("MERID_SETTLEMENT_LANE_DEEP_MAX_TAIL_LOSS", "0.01")
)


def settlement_lane_min_edge(price_cents, side=None) -> float:
    """Settlement-lane net-edge floor in edge-fraction units (0.01 = 1c).

    Returns the deep-band floor when the held-side executable price is at or
    above MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS, else the base floor.
    Non-numeric/missing prices fall back to the base floor (fail-closed).
    ``side`` selects the deep-band floor variant: "no" uses the
    side-conditioned NO floor (realized-fill evidence: the NO-favored deep
    cohort out-realizes its claim while the YES-favored cohort does not);
    anything else — including None — keeps the shared deep floor.
    """
    try:
        if float(price_cents) >= MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS:
            if str(side or "").lower() == "no":
                return MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_NO
            return MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE
    except (TypeError, ValueError):
        pass
    return MERID_SETTLEMENT_LANE_MIN_NET_EDGE


# 2026-11-20 (operator-directed late-favorite canary): pre-window settlement
# admission.  The lane previously required phase=="in_window" (TTE<=60s) plus
# banked samples — but by then the book has converged to ~p and net EV is
# ~0/negative.  The unmeasured window is TTE in (60, MAX_TTE_S]: the market
# has made its move (85-95c favorites) while the 60-sample settlement window
# has not started, so p_yes_raw is the Bachelier forecast with full residual
# variance — the lane's own economics (favored-side tail reserve, fixed
# MIN_NET_EDGE hurdle, p_cap, ASR=0) still price it honestly.  Admission here
# only hands the candidate to those same gates; every downstream veto still
# binds.  ``MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED=0`` restores the
# in-window-only behavior.  MIN_P defaults higher than the in-window floor
# because the claim is forecast-based, not banked-sample arithmetic.
MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED = os.environ.get(
    "MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED", ""
).strip().lower() in ("1", "true", "yes")
MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_P = float(
    os.environ.get("MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_P", "0.90")
)
MERID_SETTLEMENT_LANE_PRE_WINDOW_MAX_TTE_S = float(
    os.environ.get(
        "MERID_SETTLEMENT_LANE_PRE_WINDOW_MAX_TTE_S",
        os.environ.get("MERID_SETTLEMENT_LANE_MAX_TTE_S", "150"),
    )
)
# 2026-11-20: inside the pre-window admission band the lane's claim IS the
# settlement forecast — the market anchor must not re-collapse p_selected to
# the book mid or the lane's own economics can never express an edge.  Keep a
# small anchor fraction as a model-overconfidence guard; every downstream
# reserve/evidence/wire gate still binds.  0.0 = full release (pure p_raw).
MERID_SETTLEMENT_LANE_PRE_WINDOW_ANCHOR_KEEP = float(
    os.environ.get("MERID_SETTLEMENT_LANE_PRE_WINDOW_ANCHOR_KEEP", "0.20")
)
# 2026-12-09: confidence-scaled pre-window moneyness floor.  The flat 1.5%
# separation floor dead-lettered the lane — observed 15m spot-strike
# separations at TTE 60-150s run 0.1-0.3% while the Bachelier forecast
# already prices residual variance through p_side/z_score (e.g. p_side=1.00
# at z=3.31 with 0.21% separation was vetoed).  When the forecast is
# extreme — p_side >= HI_P AND |z| >= HI_P_MIN_ABS_Z — the required
# separation drops to HI_P_MIN_MONEYNESS; every other eval keeps the base
# MIN_MONEYNESS.  Env-reversible; fail-closed on non-finite inputs.
MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_MONEYNESS = float(
    os.environ.get("MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_MONEYNESS", "0.015")
)
MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P = float(
    os.environ.get("MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P", "0.97")
)
MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P_MIN_MONEYNESS = float(
    os.environ.get("MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P_MIN_MONEYNESS", "0.001")
)
MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P_MIN_ABS_Z = float(
    os.environ.get("MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P_MIN_ABS_Z", "1.75")
)


def _settlement_pre_window_moneyness_ok(
    dist: Any, spot_price: Any, strike_price: Any, p_side: float
) -> bool:
    """Pre-window moneyness gate with a confidence-scaled floor.

    Base requirement is ``MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_MONEYNESS``
    (1.5%).  When the settlement forecast is extreme — ``p_side`` at or above
    ``..._HI_P`` with ``|z_score|`` at or above ``..._HI_P_MIN_ABS_Z`` — the
    floor relaxes to ``..._HI_P_MIN_MONEYNESS`` because the Bachelier
    z-score already encodes the residual-variance confidence the flat floor
    was double-guarding.  Fail-closed on any non-finite input.
    """
    try:
        strike = float(strike_price)
        spot = float(spot_price)
        if not (math.isfinite(strike) and math.isfinite(spot)) or strike <= 0:
            return False
        mny = abs(spot - strike) / strike
        floor = MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_MONEYNESS
        if float(p_side) >= MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P:
            try:
                _z = getattr(dist, "z_score", None)
                abs_z = abs(float(_z)) if _z is not None else 0.0
            except (TypeError, ValueError):
                abs_z = 0.0
            if math.isfinite(abs_z) and abs_z >= MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P_MIN_ABS_Z:
                floor = MERID_SETTLEMENT_LANE_PRE_WINDOW_HI_P_MIN_MONEYNESS
        return bool(mny >= floor)
    except (TypeError, ValueError):
        return False

# In the settlement window the book prices the *terminal tick* while the
# settlement distribution prices the *banked average* — the model is strictly
# better informed there, so the market anchor is released in proportion to the
# share of settlement samples still unrealized (n_rem / 60).
MERID_SETTLEMENT_ANCHOR_RELEASE = os.environ.get(
    "MERID_SETTLEMENT_ANCHOR_RELEASE", "1"
).strip().lower() in ("1", "true", "yes")
# 2026-11-22: inside the settlement window the same deep-band full release
# already used pre-window must apply — banked samples make the distribution
# strictly better informed than the book mid, and the ~1-2c sure-bet gross
# cannot survive even a partial anchor pull.  Rollback: =0 restores the
# proportional remaining_count/60 shrink for every in-window candidate.
MERID_SETTLEMENT_LANE_IN_WINDOW_DEEP_ANCHOR_RELEASE = os.environ.get(
    "MERID_SETTLEMENT_LANE_IN_WINDOW_DEEP_ANCHOR_RELEASE", "1"
).strip().lower() in ("1", "true", "yes")

# 2026-08-29: Executable-cost EV gate becomes the final entry authority.
# When enabled, the gate is evaluated after the existing edge/π* computation
# and can overrule a selected side if the net dollar EV or EV/tail-risk ratio
# does not clear the configured thresholds.  The old edge-%/p_selected gates
# remain visible in the decision as telemetry, but the EV gate is the sole
# authority for live entries.
MERID_EV_GATE_AUTHORITATIVE = os.environ.get("MERID_EV_GATE_AUTHORITATIVE", "1").lower() in ("1", "true", "yes")

# 2026-08-29: Order decision ledger collection.  When enabled, every trade
# decision is persisted before any order is submitted.
MERID_ORDER_DECISION_LEDGER_ENABLED = os.environ.get("MERID_ORDER_DECISION_LEDGER_ENABLED", "1").lower() in ("1", "true", "yes")

# 2026-08-30: Annualized-volatility sanity controls.  The Bachelier baseline is
# only defensible when sigma is in a TWAP-appropriate band for the asset.
# Values below the band produce overconfident p_yes (e.g. 0.95 for a 30-80c
# spot-strike move) and can create false edges.  Values above the band are
# economically implausible for 15m crypto.  Env vars override the band per asset
# or globally; MERID_ANNUALIZED_VOL_{ASSET} is still the primary requested value
# when set, but it is clamped to this band unless an explicit override is given.
# 2026-09-27: floors re-fit against 25,412 deduped settled decisions whose
# vol_source was 'realized_clamped' (scripts/_vol_floor_analysis.py).
# Brier-loss minimizers on that population were BTC 0.175, ETH 0.20,
# SOL 0.25, XRP 0.30, DOGE 0.30 — the old floors over-clamped every asset
# by 1.4-1.7x, pushing p toward 0.5 and shrinking model edge ~2x exactly
# when the tape is quiet (the moments the floor was most often binding).
# Counterfactual join at exact taker fees + production edge thresholds:
# entries unlocked by lower floors were net-positive at every grid level
# (peak +4.4c/trade at a 0.15 floor vs +5.2c/trade on 60% fewer trades at
# 0.30).  The calibration-evidence gate remains the empirical backstop for
# cells whose observed win rate never cleared cost; the vol floor only
# guards against genuinely pathological estimator readings.
# 2026-12-03 (crash-regime cap refit, post quantum-scare selloff): the cap
# side of the bands was calibrated on normal-regime samples where realized
# vol rarely exceeds 0.7-0.8 — the comment below about values being
# "economically implausible" is empirically false in genuine crash regimes.
# Documented realized measurements: BTC 1-month realized hit 117-187% in
# Mar-2020 (10-day measure 315%), ETH 142%; short-maturity implied exceeded
# 200%; the 2026-12-03 session printed BTC -13% in 6h with implied spiking
# 47->80% in a day.  In those regimes the old caps (0.9-1.2) clamp sigma to
# HALF or a third of reality — and since Bachelier reversal probability near
# the strike is exponential in sigma, the convergence math becomes
# systematically overconfident exactly when tail entries are most dangerous
# (the DOGE YES@84c full loss happened inside this mismatch).  Raising the
# caps costs nothing in quiet tape — normal-regime EWMA readings of 0.4-0.8
# sit far below both old and new caps — while in violent regimes the wider
# sigma correctly suppresses marginal convergence entries.  Floor side
# unchanged: the 2026-09-27 Brier-refit analysis remains valid.
_ANNUALIZED_VOL_BANDS = {
    "BTC": (0.18, 1.60),
    "ETH": (0.20, 1.75),
    "SOL": (0.25, 1.85),
    "XRP": (0.30, 1.85),
    "DOGE": (0.30, 2.00),
}
# Global min must sit below the lowest asset floor or it re-binds them
# (applied as max(asset_floor, GLOBAL_MIN)).
_ANNUALIZED_VOL_GLOBAL_MIN = float(os.environ.get("MERID_MIN_ANNUALIZED_VOL", "0.15"))
_ANNUALIZED_VOL_GLOBAL_MAX = float(os.environ.get("MERID_MAX_ANNUALIZED_VOL", "2.00"))
# 365-day year used by the vol estimator, endpoint model, and settlement
# distribution alike (realized_vol.SECONDS_PER_YEAR).  One audit exception:
# the evidence_escape knife-edge veto uses a 365.25-day year (31557600).
_SECONDS_PER_YEAR_CONST = 365.0 * 24.0 * 60.0 * 60.0

# Optional vol sources (off by default).  Realized vol is preferred when fresh;
# market-implied vol is a cross-check against the Kalshi price.  Both are sanity
# clamped before use.
MERID_USE_REALIZED_VOL = os.environ.get("MERID_USE_REALIZED_VOL", "1").strip().lower() in ("1", "true", "yes")
MERID_REALIZED_VOL_MAX_AGE_S = float(os.environ.get("MERID_REALIZED_VOL_MAX_AGE_S", "300"))
MERID_REALIZED_VOL_MIN_CONFIDENCE = float(os.environ.get("MERID_REALIZED_VOL_MIN_CONFIDENCE", "0.5"))
MERID_ANCHOR_VOL_TO_MARKET = os.environ.get("MERID_ANCHOR_VOL_TO_MARKET", "").strip().lower() in ("1", "true", "yes")

# 4c LCB(EV_net) canary threshold experiment.
MERID_CANARY_4C_LCB = os.environ.get("MERID_CANARY_4C_LCB", "").strip().lower() in ("1", "true", "yes")
MERID_CANARY_LCB_BASE_CENTS = float(os.environ.get("MERID_CANARY_LCB_BASE_CENTS", "4.0"))

# Cheap-tail canary lane: bounded exploration for 20-34c contracts.
# This is a separate lane from the core 35c+ policy; it does not lower global
# held-price or π* gates for the main lane.  It is intentionally narrow:
# one contract, YES-only by default, post-only/maker, strict EV and gap rules.
MERID_CHEAP_TAIL_CANARY_ENABLED = os.environ.get("MERID_CHEAP_TAIL_CANARY_ENABLED", "0").strip().lower() in ("1", "true", "yes")
MERID_CHEAP_TAIL_CANARY_MIN_PRICE_CENTS = int(os.environ.get("MERID_CHEAP_TAIL_CANARY_MIN_PRICE_CENTS", "20"))
MERID_CHEAP_TAIL_CANARY_MAX_PRICE_CENTS = int(os.environ.get("MERID_CHEAP_TAIL_CANARY_MAX_PRICE_CENTS", "34"))
MERID_CHEAP_TAIL_CANARY_ALLOWED_SIDES = [
    s.strip().lower()
    for s in os.environ.get("MERID_CHEAP_TAIL_CANARY_ALLOWED_SIDES", "yes").split(",")
    if s.strip()
]
MERID_CHEAP_TAIL_CANARY_ALLOWED_ASSETS = [
    s.strip().upper()
    for s in os.environ.get("MERID_CHEAP_TAIL_CANARY_ALLOWED_ASSETS", "ETH").split(",")
    if s.strip()
]
MERID_CHEAP_TAIL_CANARY_MIN_NET_EDGE_PCT = float(
    os.environ.get("MERID_CHEAP_TAIL_CANARY_MIN_NET_EDGE_PCT", "8.0")
)
MERID_CHEAP_TAIL_CANARY_MIN_PROB_GAP_PCT = float(
    os.environ.get("MERID_CHEAP_TAIL_CANARY_MIN_PROB_GAP_PCT", "9.0")
)
MERID_CHEAP_TAIL_CANARY_MIN_EV_TO_TAIL_RATIO = float(
    os.environ.get("MERID_CHEAP_TAIL_CANARY_MIN_EV_TO_TAIL_RATIO", "0.10")
)
MERID_CHEAP_TAIL_CANARY_MIN_TTE_S = float(
    os.environ.get("MERID_CHEAP_TAIL_CANARY_MIN_TTE_S", "120.0")
)
MERID_CHEAP_TAIL_CANARY_MAX_TTE_S = float(
    os.environ.get("MERID_CHEAP_TAIL_CANARY_MAX_TTE_S", "900.0")
)
MERID_CHEAP_TAIL_CANARY_MAX_DAILY = int(
    os.environ.get("MERID_CHEAP_TAIL_CANARY_MAX_DAILY", "3")
)
MERID_CHEAP_TAIL_CANARY_DAILY_FILE = os.environ.get(
    "MERID_CHEAP_TAIL_CANARY_DAILY_FILE",
    "data/cheap_tail_canary_daily.json",
)

# Bounded post-only lanes: every lane whose decision contract is one-contract
# post-only maker regardless of the primary lane's execution posture.  These
# lanes carry authoritative executable-price economics from this decision
# engine (executable ask, exact fees, depth, adverse-selection reserve), so
# downstream gates must not re-derive an approval verdict from orderbook
# midpoints or silently substitute a taker/IOC order style — they keep their
# own admission thresholds and fail closed instead.
BOUNDED_POST_ONLY_LANES = frozenset({
    "cheap_tail_canary",
    "evidence_cell_escape",
    "threshold_cell",
    "current_build_provisional",
    "trend_yes_hi",
    # 2026-10-02: queue-priced maker lane — admitted on bid-side economics
    # with an explicit adverse-selection reserve; stays 1-contract post-only.
    "maker_bid",
    # 2026-10-05 (Experiment A): empirical marginal-maker lane — bounded
    # δ-slack below the active maker bound, bid-priced, 1-contract post-only,
    # short resting life.  Cohort measured separately vs current policy.
    "empirical_marginal_maker",
    # 2026-10-05: top-edge IOC canary — taker route, so the bounded-lane
    # execution policy converts it to IOC at taker fee rather than resting
    # post-only.  1-contract, per-day submission cap.
    "canary_taker",
    # 2026-10-05: maker-route canary — marginal positive net edge that only
    # exists at maker fees.  Rests post-only GTC at the bounded 1-contract
    # size; shares the canary daily cap and per-window dedupe.
    "canary_maker",
    # 2026-10-12: marginal-band release lane — cohort-restricted 1c slack on
    # the EDGE_BELOW_DYNAMIC_THRESHOLD near-miss (NO-side SOL/DOGE/XRP,
    # taker or empirical-marginal-maker route, outside the final TTE tail).
    # Admitted on authoritative executable economics like every bounded
    # lane: 1-contract, lane-bound EV re-gate, lane-budget enforced by
    # marginal_band_lane.py (daily caps + loss/coherence self-suspension).
    "marginal_band",
    # 2026-10-17: pinned-favorite lane (92-98c own-side, TTE 300-840s) —
    # bounded probe for the classifier-vetoed favorite cohort whose settled
    # counterfactual measured +1.9..+7.3c/contract while the legacy reserve
    # stack claims -3..-7c.  Bounded sizing is non-negotiable: claimed edge
    # can be negative, so every admission caps at the bounded lane size and
    # probe-restricted ones (evidence-refused or non-positive LCB) cap at
    # the probe size and stay post-only.  Positive-LCB admissions may cross
    # as taker IOC under MERID_BOUNDED_TAKER_CROSS.
    "pinned_fav",
    # 2026-11-13: late-taker IOC lane — ask-priced taker rescue for the
    # counterfactual-positive ETH-NO 50-59c / TTE 120-240s cell (+4.57c
    # settle, +4.69c markout over the late_taker_shadow cohort).  Bounded
    # 1-contract sizing, durable per-ticker/daily caps; taker-evaluated so
    # the bounded execution policy crosses as IOC at the ask.
    "late_taker_ioc",
    # 2026-11-13: late-edge probe lane (10-69.99c own-side bid, TTE
    # 60-120s) — bounded re-measurement of the window the generic entry
    # floor excludes under current-code maker economics.  Maker-only by
    # construction (bid basis), stricter-than-normal EV floor, durable
    # daily emission cap; stays 1-contract post-only so fill quality — the
    # metric that decides whether the window widens — is measured per fill.
    "late_edge_probe",
    # 2026-10-17: window-quota lane — paid-telemetry fallback that emits
    # the ungated best side as a 1-contract taker IOC when every upstream
    # lane declined the window.  Bounded by durable per-ticker/daily caps
    # (window_quota.py), lane-floor EV re-gate (-25c claim sanity, not an
    # edge bar), and its own price band [5,97c]/TTE [120,600s].  Always
    # taker: the quota claim is evaluated at the ask.
    "window_quota",
    # 2026-10-21 (drift-lane epoch): mid-band maker rescue lanes — both
    # admit only on the bid basis (taker fees exceed the measured edge at
    # 40-55c), sized under MERID_DRIFT_MAX_CONTRACTS /
    # MERID_CHEAP_NO_MAX_CONTRACTS, and bounded by the drift_lane durable
    # attempt counter.  Post-only is the measured edge itself.
    "drift_fav",
    "cheap_no_settle",
    # 2026-11-08: reversal-scalp lane — bounded countertrend admission on a
    # confirmed-regime + opposite fast-leg momentum flip.  Stamped-floor
    # economics like every bounded lane; follows the evaluated route (a
    # taker-evaluated bounce crosses as IOC — post-only would rest a
    # countertrend bid that fills exactly when the flip fails).
    "reversal_scalp",
})

# 2026-11-24 (settlement-convergence unblocking): superset of
# BOUNDED_POST_ONLY_LANES for *pure-economics* deferral only.  Lanes in
# this set are admitted under their own stamped floors inside
# ``compute_trade_decision`` — the generic 2.5% edge floor, Kelly
# positive-edge sizing requirement, and window-plan lift allowance are
# structurally unreachable or duplicative for them and must defer to the
# lane's own gates.  ``settlement_convergence`` qualifies: it is a
# near-certain-favorite taker lane whose net edge (~0.6-2% after fees) can
# never reach the generic 2.5% abs floor, and whose strict admission
# (p>=0.84 banked-sample majority, MIN_NET_EDGE_CENTS, TTE 15-150s,
# MAX_PRICE<=99) already ran upstream.  Execution-mode coercion
# (post-only/maker enforcement) must keep keying off
# BOUNDED_POST_ONLY_LANES alone — settlement orders are taker-IOC and
# must NOT be coerced to post-only.
LANE_STAMPED_ECONOMICS_LANES = frozenset(set(BOUNDED_POST_ONLY_LANES) | {"settlement_convergence", "momentum_band"})


def _midband_rescue_required_edge_c(
    route_required_edge_c: float,
    lane_floor_c: float,
) -> float:
    """Required edge for the mid-band maker rescue lanes.

    The lane floor is additive headroom on top of the canonical route floor,
    never a replacement for it.  ``legacy_replace`` restores the pre-incident
    semantics for measurement only.
    """
    mode = os.environ.get(
        "MERID_MIDBAND_RESCUE_EDGE_FLOOR_MODE", "additive"
    ).strip().lower()
    if mode in ("legacy_replace", "replace", "lane_floor"):
        return float(lane_floor_c)
    lane_floor = float(lane_floor_c)
    return max(
        lane_floor,
        float(route_required_edge_c) + min(0.0, lane_floor),
    )

# 2026-11-18 (anti-directional hold guard): lanes that may legitimately
# emit a selected side whose calibrated p is below 0.5 — i.e. a hold on
# the side the model itself calls less likely than not.  Replay of the
# DOGE NO@27c cheap_no_settle loss (model p_yes=0.721 while the system
# bought NO at p_no=0.279, settled YES, -$1.44) showed the stack can hold
# the minority side through a lane designed to buy cheap underpriced
# contracts — coherent behavior, but indistinguishable from a side-mapping
# inversion without an explicit contract.  ``held_side_minority`` is
# stamped on every selection for audit joins; an admission below
# MERID_ANTI_DIRECTIONAL_P_FLOOR from a lane NOT in this set vetoes with
# ``anti_directional_<side>`` — the formula path, maker_bid, pinned_fav,
# settlement_convergence, trend_yes_hi and late_taker must always hold
# the side the model calls more likely than not.  Probe lanes that are
# minority-hold by construction stay registered here so the veto remains
# a deliberate, auditable choice rather than an emergent one; falsified
# lanes (cheap_no_settle) are dropped so re-enabling them is a two-key
# operator decision.
def _minority_hold_lanes() -> frozenset:
    # cheap_no_settle is deliberately absent: the lane is disabled and
    # falsified on the ledger (-$9.08 0/5 cluster; -$5.75/18 since Nov 1).
    # Re-enabling it requires BOTH MERID_CHEAP_NO_LANE_ENABLED=1 and
    # re-registering it here — a two-key decision, not a one-flag flip.
    # 2026-12-20: canary_taker/canary_maker registered.  The canary lanes admit
    # marginal positive-edge candidates below the stacked threshold — a cohort
    # that is minority-hold by construction (the edge claim exists precisely
    # because the model disagrees with market pricing).  Without registration
    # the downstream anti-directional veto stripped every canary admission at
    # p_selected < 0.5 — a lane conflict that silently nullified the bounded
    # probe.  The hard floor (p < 0.10) still binds all lanes.
    raw = os.environ.get(
        "MERID_MINORITY_HOLD_LANES",
        "drift_fav,reversal_scalp,threshold_cell,"
        "current_build_provisional,evidence_cell_escape,marginal_band,momentum_band,"
        "late_edge_probe,canary_taker,canary_maker",
    )
    return frozenset(s.strip().lower() for s in raw.split(",") if s.strip())


def _anti_directional_p_floor() -> float:
    try:
        return float(os.environ.get("MERID_ANTI_DIRECTIONAL_P_FLOOR", "0.5"))
    except (TypeError, ValueError):
        return 0.5


def _anti_directional_hard_floor() -> float:
    # Absolute bound: no lane — registered minority-hold or not — may
    # hold a side the calibrated model prices below this floor.  The
    # 23k-sample audit shows the model *overstates* longshot p (FLB), so
    # realized odds at p<0.10 are worse than priced; there is no
    # coherent entry whose held side loses >90% of the time on the
    # model's own read.
    try:
        return float(
            os.environ.get("MERID_ANTI_DIRECTIONAL_HARD_FLOOR", "0.10"))
    except (TypeError, ValueError):
        return 0.10

# Bounded live-entry domain + tail LCB admission gate (2026-10-01).
#
# The controlled dual-side rollout restricts *live* entries to the bounded
# domain (20-89c executable ask, 120-600s TTE).  The cbp/threshold cell grids
# bound their own admission, but the residual formula lane could still emit
# live orders outside the box — observed live: XRP NO@75 entered at TTE 823s
# and lost -75c on a toxic fill.  ``MERID_LIVE_ENTRY_MAX_TTE_S`` is the
# emit-side ceiling; decisions outside remain audited as no-trade so the band
# stays measurable.  The lower bound is untouched: per-band regime TTE floors
# and the settlement-convergence lane own it.
#
# The tail LCB gate addresses the second observed failure mode: entries at
# >=70c passed the point-EV bar while their lower confidence bound
# (net_edge - model_risk_reserve) sat below the required edge — the claimed
# edge did not survive the model's own uncertainty charge (BTC YES@77:
# lcb 1.68c < 2.5c required; XRP NO@75: lcb 1.11c < 2.85c — both lost).  In
# the 70-89c band one miss costs 70-89c against an 11-30c win, so admission
# there requires LCB >= the threshold the side was admitted on.
MERID_LIVE_ENTRY_MAX_TTE_S = float(
    os.environ.get("MERID_LIVE_ENTRY_MAX_TTE_S", "600")
)
MERID_TAIL_LCB_GATE_ENABLED = os.environ.get(
    "MERID_TAIL_LCB_GATE_ENABLED", "1"
).strip().lower() in ("1", "true", "yes")
MERID_TAIL_LCB_MIN_PRICE_CENTS = int(
    os.environ.get("MERID_TAIL_LCB_MIN_PRICE_CENTS", "70")
)
# 2026-10-14 (model calibration audit, 2,121 settled ticker-sides): realized
# net edge vs the model's claimed gross edge (p_model - executable price,
# p_model before EPC substitution) was negative for every claim below ~4c
# (0..2c: -4.0c, 2..4c: -0.4c net of taker fee) and +12.5c above it (95% LCB
# +6.5c, t=4.1, positive in both halves and all assets).  Lanes with negative
# EV floors still admitted sub-4c claims.  Final admission floor on the raw
# model claim for every lane except settlement convergence (its probability
# is the banked settlement average, not the model).  0 disables.
MERID_MODEL_EDGE_FLOOR_CENTS = float(
    os.environ.get("MERID_MODEL_EDGE_FLOOR_CENTS", "0")
)

# 2026-10-24 (EPC reconciliation): substitute bound for floors that were
# fitted on *raw model claims*.  When a validated empirical cell supplied
# the selected side's probability (`{side}_epc_applied`), the raw pre-EPC
# model gap is ~0 by construction — the overlay fires exactly where the
# market's own price is wrong — so a raw-gap floor rejects the entire EPC
# cohort without measuring it.  The EPC analogue of the floor is the cell's
# own conservative bound, price-adjusted to the executable price
# (`{side}_epc_adj_lcb_cents`): the candidate bypasses the raw-gap floor
# and the held-price floor only when that bound still clears this floor at
# the actual price.  Same category argument as the settlement_convergence /
# pinned_fav lane exemptions already in the floor gate.  0.0 accepts any
# non-negative validated bound.
MERID_EPC_FLOOR_MIN_LCB_CENTS = float(
    os.environ.get("MERID_EPC_FLOOR_MIN_LCB_CENTS", "0.0")
)


def _epc_floor_lcb_cents(indicators: Dict[str, Any], side: str) -> Optional[float]:
    """Price-adjusted empirical LCB for a side whose p came from a validated
    EPC cell, else None."""
    if not indicators.get(f"{side}_epc_applied"):
        return None
    _lcb = indicators.get(f"{side}_epc_adj_lcb_cents")
    if _lcb is None:
        return None
    try:
        return float(_lcb)
    except (TypeError, ValueError):
        return None

# 2026-10-04 (counterfactual audit): marginal-band edge rescue.  The settled
# counterfactual join over logs/rejected_candidates.jsonl shows candidates
# whose net edge fell <=1c short of the stacked dynamic threshold were
# net-profitable ONLY inside the 50-89c executable-price band
# (n=6,268, 76.8% counterfactual win rate, +3.75c/contract net of fees;
# <50c: +0.50c; 90c+: -3.76c — the >89c tail stays hard-gated).  The slack
# relaxes ONLY the edge-threshold leg of qualification: depth, tail-guard,
# evidence, regime, conviction, throttle, countertrend and bookflow vetoes
# are unchanged, and p_selected must still clear its cost-basis floor.
# Rescued decisions carry a per-side indicator so routing can prefer the
# ask-priced (taker) realization the counterfactual actually measured.
MERID_MARGINAL_BAND_ENABLED = os.environ.get(
    "MERID_MARGINAL_BAND_RESCUE_ENABLED", "1"
).strip().lower() in ("1", "true", "yes")
MERID_MARGINAL_BAND_SLACK = float(
    os.environ.get("MERID_MARGINAL_BAND_SLACK_CENTS", "1.0")
) / 100.0
MERID_MARGINAL_BAND_MIN_CENTS = int(
    os.environ.get("MERID_MARGINAL_BAND_MIN_CENTS", "50")
)
MERID_MARGINAL_BAND_MAX_CENTS = int(
    os.environ.get("MERID_MARGINAL_BAND_MAX_CENTS", "89")
)
# 2026-11-29 (post-fix near-miss recut): the 1-2c-short cohort below 75c
# settled +15.8c/tr (n=62, 90.3% wr; 50c +38c, 70c +22c cells) while the
# same depth at 75-89c ran -2.9c — the profitable near-miss band extends
# one cent deeper only in the lower half.  Tiered slack: SLACK2 below
# SLACK2_HI_CENTS, flat SLACK above.  2-3c short is toxic everywhere
# (-15.6c, n=126) — do not widen past 2c.
MERID_MARGINAL_BAND_SLACK2_CENTS = float(
    os.environ.get("MERID_MARGINAL_BAND_SLACK2_CENTS", "0")
)
MERID_MARGINAL_BAND_SLACK2_HI_CENTS = float(
    os.environ.get("MERID_MARGINAL_BAND_SLACK2_HI_CENTS", "75")
)

# 2026-10-12 (post-reject-counterfactual): cohort restriction on the release
# band.  The 2026-10-11 window showed EDGE_BELOW_DYNAMIC_THRESHOLD rejects at
# +2,043c counterfactual — but the profitable rejects concentrated in NO-side
# SOL/DOGE/XRP near-misses during a 14/15-NO tape, while the YES control
# (ETH-2045) proved YES-side rejects still need their own evidence.  The
# release band therefore admits only ``MERID_MARGINAL_BAND_SIDES`` on
# ``MERID_MARGINAL_BAND_LIVE_ASSETS``; every other cohort computes the
# identical near-miss as *shadow* telemetry (never admitted) so BTC/ETH and
# YES-side outcomes accrue evidence out-of-sample before promotion.
# ``MERID_MARGINAL_BAND_MIN_TTE_S`` keeps the release out of the final tail —
# entries below the normal entry-TTE floor (settlement-lane-bypassed
# evaluations) are not rescued.
MERID_MARGINAL_BAND_SIDES = frozenset(
    s.strip().lower()
    for s in os.environ.get("MERID_MARGINAL_BAND_SIDES", "yes,no").split(",")
    if s.strip()
)
MERID_MARGINAL_BAND_LIVE_ASSETS = frozenset(
    s.strip().upper()
    for s in os.environ.get(
        "MERID_MARGINAL_BAND_LIVE_ASSETS", "BTC,ETH,SOL,XRP,DOGE"
    ).split(",")
    if s.strip()
)

# 2026-11-29: Bayesian LCB Edge Gating
# Replaces arbitrary static reserve stacking with statistically principled
# lower confidence bound (LCB = Net Edge - z * sigma).
MERID_ENABLE_BAYESIAN_LCB = os.environ.get("MERID_ENABLE_BAYESIAN_LCB", "1").strip().lower() in ("1", "true", "yes")
MERID_BAYESIAN_LCB_Z = float(os.environ.get("MERID_BAYESIAN_LCB_Z", "1.645"))
MERID_MOMENTUM_BAND_ENABLED = os.environ.get("MERID_MOMENTUM_BAND_ENABLED", "1").strip().lower() in ("1", "true", "yes")
# Every cohort not in LIVE_ASSETS is shadow by construction (BTC/ETH and any
# side not in SIDES record the would-be rescue but are never admitted).
MERID_MARGINAL_BAND_MIN_TTE_S = float(
    os.environ.get("MERID_MARGINAL_BAND_MIN_TTE_S", "180")
)

# 2026-11-06 (counterfactual-verified negative-floor probe): every existing
# relief mechanism floors the effective bound at max(0.0, ...) — the
# no_positive_executable_edge check (edge <= 0) still kills marginal
# candidates no matter how much slack/relief is armed.  The settle-joined
# near-miss cohort inside 70-89.99c ran +16..+23c counterfactual net across
# both sides (logs/nearmiss_cf_monitor.jsonl; bounded-MFE check: in-window
# excursions +17..+37c the exit policy captures) while 50-60c averaged
# -11.6c — reserve-stacked net~0 under-prices favorites in this band.
# Inside the armed window the side floor becomes
# -MERID_EV_PROBE_NEG_FLOOR_CENTS (bounded-lane semantics: the honest miss
# label is edge_below_lane_floor; min_p, evidence, moneyness caps,
# structural gates, and router economics all unchanged).  Requires a real
# model claim (gross edge >= MIN_GROSS) and MIN_TTE — no tail-lottery
# admissions.  Outside the window or ENABLED=0 the floor is untouched;
# settlement lane keeps its own economics.  Kill via flag -> 0.
MERID_EV_PROBE_ENABLED = os.environ.get(
    "MERID_EV_PROBE_ENABLED", "0"
).strip().lower() in ("1", "true", "yes")
MERID_EV_PROBE_BAND_LO_CENTS = float(
    os.environ.get("MERID_EV_PROBE_BAND_LO_CENTS", "70")
)
MERID_EV_PROBE_BAND_HI_CENTS = float(
    os.environ.get("MERID_EV_PROBE_BAND_HI_CENTS", "89.99")
)
MERID_EV_PROBE_NEG_FLOOR_CENTS = float(
    os.environ.get("MERID_EV_PROBE_NEG_FLOOR_CENTS", "1.5")
)
MERID_EV_PROBE_MIN_GROSS_CENTS = float(
    os.environ.get("MERID_EV_PROBE_MIN_GROSS_CENTS", "2.0")
)
MERID_EV_PROBE_SIDES = frozenset(
    s.strip().lower()
    for s in os.environ.get("MERID_EV_PROBE_SIDES", "yes,no").split(",")
    if s.strip()
)
MERID_EV_PROBE_ASSETS = frozenset(
    s.strip().upper()
    for s in os.environ.get(
        "MERID_EV_PROBE_ASSETS", "BTC,ETH,SOL,XRP,DOGE"
    ).split(",")
    if s.strip()
)
MERID_EV_PROBE_MIN_TTE_S = float(
    os.environ.get("MERID_EV_PROBE_MIN_TTE_S", "180")
)

# 2026-12-03 (operator-directed live experiment): signed probe floor.  The
# legacy behavior is a negative floor (-NEG_FLOOR_CENTS) — a measurement
# probe that admits slightly-negative-net-edge candidates.  The live
# positive-edge experiment needs a positive floor instead: entries only when
# net edge clears a small positive buffer.  MERID_EV_PROBE_FLOOR_CENTS, when
# set, overrides the legacy negative default with a signed value in cents
# (e.g. +0.5 = require net edge >= +0.5c).  Exactly 0.0 is unavailable (0.0
# is the not-armed sentinel); use 0.01 for practical-zero.
_ev_probe_floor_env = os.environ.get("MERID_EV_PROBE_FLOOR_CENTS", "").strip()
MERID_EV_PROBE_FLOOR_CENTS = float(
    _ev_probe_floor_env
    if _ev_probe_floor_env
    else -MERID_EV_PROBE_NEG_FLOOR_CENTS
)


def _ev_probe_neg_floor_prob(
    side: str,
    asset: str,
    price_cents: float,
    seconds_to_expiry: float,
    gross_edge_cents: float,
) -> float:
    """Signed min-edge floor (prob units) inside the armed probe window;
    0.0 elsewhere (not-armed sentinel)."""
    if not MERID_EV_PROBE_ENABLED:
        return 0.0
    if side not in MERID_EV_PROBE_SIDES:
        return 0.0
    if str(asset).upper() not in MERID_EV_PROBE_ASSETS:
        return 0.0
    if not (
        MERID_EV_PROBE_BAND_LO_CENTS
        <= float(price_cents)
        <= MERID_EV_PROBE_BAND_HI_CENTS
    ):
        return 0.0
    if float(seconds_to_expiry) < MERID_EV_PROBE_MIN_TTE_S:
        return 0.0
    if float(gross_edge_cents) < MERID_EV_PROBE_MIN_GROSS_CENTS:
        return 0.0
    return MERID_EV_PROBE_FLOOR_CENTS / 100.0


# 2026-10-14 (veto counterfactual, TTE×miss-depth split): the dynamic bound
# itself — not just the 0-1c marginal band — over-rejects NO-side mid-window.
# Settled counterfactual on ~22.3k `no_edge_below_threshold` rejects:
#   TTE 180-420s: +7.8c/tr   TTE 420-660s: +5.2c/tr   (all miss depths
#   0-8c, all routes maker/taker).  TTE >660s misses LOST -1.2c/tr.
#   Mid-window-only, floored at the FLB boundary (sub-35c stays
#   premium-priced).  NPEE remains the economic floor below the bound.
# 2026-10-20 (authoritative recut): the earlier -2.9c YES figure did not
# reproduce.  Joining the full rejected_candidates log to settlement
# outcomes (first edge-miss per ticker+side, positive net edge, >=35c,
# TTE 180-660s, claim>=4c - the exact released domain):
#   NO:  +5.83c/tr (n=4257, all 5 assets positive)
#   YES: +3.68c/tr (n=2043) - DOGE+4.1 ETH+4.5 SOL+5.0 XRP+5.0, BTC -0.3c;
#   every price bucket positive; stable Sep +2.5c / Oct +9.9c.
# YES relief is therefore enabled on the identical domain with BTC
# excluded: BTC runs the deepest/most efficient 15m book, and its YES
# miss cohort is the only asset-side cell measured flat-to-negative.
MERID_EDGE_MIDWIN_RELIEF_CENTS_NO = float(
    os.environ.get("MERID_EDGE_MIDWIN_RELIEF_CENTS_NO", "0")
)
MERID_EDGE_MIDWIN_RELIEF_CENTS_YES = float(
    os.environ.get("MERID_EDGE_MIDWIN_RELIEF_CENTS_YES", "0")
)
MERID_EDGE_MIDWIN_TTE_LO_S = float(
    os.environ.get("MERID_EDGE_MIDWIN_TTE_LO_S", "180")
)
MERID_EDGE_MIDWIN_TTE_HI_S = float(
    os.environ.get("MERID_EDGE_MIDWIN_TTE_HI_S", "660")
)
MERID_EDGE_MIDWIN_MIN_PRICE_CENTS_NO = float(
    os.environ.get("MERID_EDGE_MIDWIN_MIN_PRICE_CENTS_NO", "35")
)
# 2026-12-15 (ETH-2345 NO@35 settled-YES replay): the midwin relief's
# documented safety composition requires "the model-edge floor (raw claim
# >=4c) gates every released candidate" (.env comment 2026-10-20) — but
# no claim floor existed in code, so an 8c relief silently zeroed the
# edge bound for ANY positive-edge candidate in the 180-660s window,
# including +1.27c thin-edge noise entries.  The relief now requires
# the candidate's gross edge (the raw model-vs-market claim before
# cost/reserve haircuts) to clear this floor, restoring the documented
# composition: relief decides which strong-claim near-misses emit;
# it never rescues a thin claim.
MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS = float(
    os.environ.get("MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS", "4.0")
)
MERID_EDGE_MIDWIN_MIN_PRICE_CENTS_YES = float(
    os.environ.get("MERID_EDGE_MIDWIN_MIN_PRICE_CENTS_YES", "35")
)
# Assets whose YES mid-window miss cohort measured non-positive
# (BTC: -0.3c/tr, n=389, claim>=4c) stay bound - measured-losing cells do
# not get relief regardless of the side-level average.
MERID_EDGE_MIDWIN_EXCLUDED_ASSETS_YES = frozenset(
    s.strip().upper()
    for s in os.environ.get(
        "MERID_EDGE_MIDWIN_EXCLUDED_ASSETS_YES", ""
    ).split(",")
    if s.strip()
)


def _marginal_band_slack(entry_price_cents: Optional[float]) -> float:
    """Edge-threshold slack (probability units) for the profitable near-miss
    band.  Zero outside [50, 89]c — the 90c+ tail cohort lost money even at
    86.8% counterfactual win rate (fee + asymmetric payout), and sub-50c
    near-misses are only +0.50c/trade — not worth the added flow."""
    if not MERID_MARGINAL_BAND_ENABLED or entry_price_cents is None:
        return 0.0
    try:
        p = float(entry_price_cents)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(p):
        return 0.0
    # Upper bound is exclusive-ish: executable_entry_price*100 is a float that
    # can carry epsilon above an integer-cent ask, so admit [MIN, MAX+1).
    if not (MERID_MARGINAL_BAND_MIN_CENTS <= p < MERID_MARGINAL_BAND_MAX_CENTS + 1.0):
        return 0.0
    if (
        MERID_MARGINAL_BAND_SLACK2_CENTS > 0.0
        and p < MERID_MARGINAL_BAND_SLACK2_HI_CENTS
    ):
        return max(MERID_MARGINAL_BAND_SLACK, MERID_MARGINAL_BAND_SLACK2_CENTS / 100.0)
    return MERID_MARGINAL_BAND_SLACK


# 2026-10-05 (SOL post-mortem): evidence_escape admission narrowing.  The
# lane is a discretionary override over thin evidence — its fills include the
# knife-edge 206s-TTE SOL NO@52 loss where the book went one-sided and the
# position never saw a salvageable exit.  Escape admissions now carry their
# own vetoes on top of the escape budget:
#   * no BTC/SOL/DOGE admission in the 120-240s TTE window — the realized
#     toxic maker cohort (-461c over 31 fills, -15c/fill, 2026-10 audit);
#   * knife-edge buffer: inside the 40-60c price band the spot must sit at
#     least K * sigma*sqrt(TTE) from the strike, else the contract is a pure
#     gamma coin-flip the evidence lane has no basis to override;
#   * mid-band extra margin: 40-60c escape admissions require net EV >=
#     required_edge + MERID_ESCAPE_MID_EXTRA_CENTS;
#   * one-sided bookflow veto: opposing-side book pressure above the shared
#     imbalance block (applied on every route — resting OR crossing into a
#     one-sided book is the same pick-off signature);
#   * counter-move veto: the trailing 60s underlying return must not
#     contradict the selected side beyond MERID_ESCAPE_COUNTER_BPS.
# Every veto is env-gated and degrades open on missing inputs (the evidence
# gate itself remains the hard block).
MERID_ESCAPE_LATE_ASSETS = frozenset(
    a.strip().upper()
    for a in os.environ.get("MERID_ESCAPE_LATE_ASSETS", "BTC,SOL,DOGE").split(",")
    if a.strip()
)
MERID_ESCAPE_LATE_TTE_LO_S = float(
    os.environ.get("MERID_ESCAPE_LATE_TTE_LO_S", "120")
)
MERID_ESCAPE_LATE_TTE_HI_S = float(
    os.environ.get("MERID_ESCAPE_LATE_TTE_HI_S", "240")
)
MERID_ESCAPE_KNIFE_LO_C = float(os.environ.get("MERID_ESCAPE_KNIFE_LO_C", "40"))
MERID_ESCAPE_KNIFE_HI_C = float(os.environ.get("MERID_ESCAPE_KNIFE_HI_C", "60"))
MERID_ESCAPE_KNIFE_K = float(os.environ.get("MERID_ESCAPE_KNIFE_K", "0.5"))
MERID_ESCAPE_MID_EXTRA_C = float(
    os.environ.get("MERID_ESCAPE_MID_EXTRA_CENTS", "1.0")
)
MERID_ESCAPE_BOOKFLOW_VETO = os.environ.get(
    "MERID_ESCAPE_BOOKFLOW_VETO", "1"
).strip().lower() in ("1", "true", "yes")
MERID_ESCAPE_COUNTER_BPS = float(
    os.environ.get("MERID_ESCAPE_COUNTER_BPS", "10.0")
)


def _evidence_escape_veto_reason(
    *,
    asset: str,
    side: str,
    price_cents: float,
    net_ev_cents: float,
    required_edge_cents: float,
    seconds_to_expiry: Optional[float],
    spot_price: Optional[float],
    strike_price: Optional[float],
    annualized_vol: Optional[float],
    feature_snapshot: Any,
    dir_regime: Any,
    skip_late_window: bool = False,
) -> Optional[str]:
    """Additional vetoes for evidence_escape admissions (see block above).

    Returns a snake_case reason stem (``evidence_escape_<cause>``) or None
    when the escape admission is clean.  Fail-open on missing inputs — each
    check only fires on data it can actually evaluate.
    """
    tte = float(seconds_to_expiry or 0.0)
    # Late-window maker/taker cohort veto — the realized -15c/fill bucket.
    # 2026-10-21: ``skip_late_window`` lifts this veto for pf-band sides
    # admitted on MEASURED cell evidence (CHALLENGE_ELIGIBLE /
    # CELL_EVIDENCE_PASS).  The veto was measured on the generic escape
    # probe cohort; the artifact's own favorite/late cells (75-100c x
    # late/final on SOL/DOGE/XRP/ETH) run 0.85-1.00 win rates over
    # hundreds of fills — the blind TTE veto was blocking the strongest
    # measured cohort on the board.  The cell evidence is the guard for
    # that cohort (it stops admitting the moment recent matched WR drops
    # below break-even); knife-edge / bookflow / counter-move vetoes
    # still apply, and probes plus model-edge passes keep this veto.
    if (
        not skip_late_window
        and asset.upper() in MERID_ESCAPE_LATE_ASSETS
        and MERID_ESCAPE_LATE_TTE_LO_S <= tte <= MERID_ESCAPE_LATE_TTE_HI_S
    ):
        return "evidence_escape_late_window"
    _px = float(price_cents or 0.0)
    # 2026-12-14: Evaluate knife-edge buffer and mid-band extra margin before
    # the price floor check so the 40-60c gamma checks actually evaluate.
    if MERID_ESCAPE_KNIFE_LO_C <= _px <= MERID_ESCAPE_KNIFE_HI_C:
        # Mid-band extra margin: knife-edge prices carry the most model risk.
        if net_ev_cents < required_edge_cents + MERID_ESCAPE_MID_EXTRA_C:
            return "evidence_escape_mid_band_margin"
        # Distance-to-strike buffer normalized by sigma*sqrt(TTE).
        try:
            if (
                spot_price is not None
                and strike_price is not None
                and spot_price > 0
                and strike_price > 0
                and annualized_vol is not None
                and float(annualized_vol) > 0
                and tte > 0
            ):
                move = abs(math.log(float(spot_price) / float(strike_price)))
                sigma_t = float(annualized_vol) * math.sqrt(tte / 31557600.0)
                if sigma_t > 0 and move < MERID_ESCAPE_KNIFE_K * sigma_t:
                    return "evidence_escape_knife_edge"
        except (TypeError, ValueError):
            pass
    # 2026-12-06 (quarantine mid-band coinflips): Floor unproven escape admissions
    # below MERID_ESCAPE_MIN_PRICE_CENTS (default 60c).
    # 2026-12-18: the cheap_no_settle lane owns its armed band — the
    # sub-60c floor exists to refuse *unowned* cheap exploration.  Inside
    # the lane's exact domain (band + TTE window, ask-basis taker) the
    # lane's own route-matched first-touch evidence is the admission
    # basis, and the floor would veto precisely the entries the lane was
    # re-validated to take.  The lane's own econ gate still binds.
    min_escape_px = float(os.environ.get("MERID_ESCAPE_MIN_PRICE_CENTS", "60.0"))
    _cheap_owned = False
    if side == "no" and _px < min_escape_px:
        try:
            from merid.prediction import drift_lane as _dl_esc
            _cheap_owned = bool(
                _dl_esc.cheap_no_enabled()
                and str(asset).upper() in _dl_esc.cheap_no_assets()
                and _dl_esc.cheap_no_entry_basis() == "ask"
                and _dl_esc.cheap_no_band_match(_px)
                and seconds_to_expiry is not None
                and float(seconds_to_expiry) >= _dl_esc.cheap_no_tte_min_s()
            )
        except Exception:
            _cheap_owned = False
    if _px < min_escape_px and not _cheap_owned:
        return "evidence_escape_price_below_floor"
    # One-sided book pressure opposite the held side.  ``held_price_cents``
    # carries the measured >=50c exemption into the escape path — the main
    # gate already passes it, and the 2026-10-14 counterfactual showed the
    # veto forfeiting +2.1..+4.4c/tr above the floor.  Without this the
    # pinned-fav band (92-98c) was vetoed by a protection measured
    # net-negative in its entire domain.
    if MERID_ESCAPE_BOOKFLOW_VETO:
        try:
            from merid.prediction import directional_regime as _dreg

            _bf = _dreg.bookflow_block_reason(
                feature_snapshot, asset, side, held_price_cents=_px
            )
        except Exception:
            _bf = None
        if _bf is not None:
            return "evidence_escape_bookflow"
    # Trailing-60s underlying move contradicts the held side.
    try:
        _r60 = None
        if dir_regime is not None:
            _r60 = (getattr(dir_regime, "asset_r60", None) or {}).get(
                str(asset).upper()
            )
        if _r60 is not None and math.isfinite(float(_r60)):
            tol = MERID_ESCAPE_COUNTER_BPS / 10000.0
            if side == "no" and float(_r60) > tol:
                return "evidence_escape_counter_move"
            if side == "yes" and float(_r60) < -tol:
                return "evidence_escape_counter_move"
    except (TypeError, ValueError):
        pass
    return None


# ── Experiment A: empirical_marginal_maker lane (2026-10-05) ───────────────
# The controlled minimum-opportunity experiment: a bounded δ-slack below the
# active maker requirement, evaluated at the BID (truly non-marketable),
# inside a declared admission domain (50-89c entry, 240-600s TTE).  The
# domain itself encodes the exclusions: TTE<240s keeps the lane out of the
# toxic 2-4min passive-maker bucket, and evidence-escape-owned sides are
# denied the slack per-side below.  Route "empirical_marginal_maker" only —
# never widened into the generic taker marginal band.
# δ in edge units (probability/dollars, same convention as
# MERID_MARGINAL_BAND_SLACK — 0.005 = 0.5¢ of edge).
EMM_SLACK = float(os.environ.get("MERID_EMM_SLACK", "0.005"))
EMM_PRICE_LO_CENTS = float(os.environ.get("MERID_EMM_PRICE_LO_CENTS", "50"))
EMM_PRICE_HI_CENTS = float(os.environ.get("MERID_EMM_PRICE_HI_CENTS", "90"))
EMM_TTE_LO_SECONDS = int(os.environ.get("MERID_EMM_TTE_LO_SECONDS", "240"))
EMM_TTE_HI_SECONDS = int(os.environ.get("MERID_EMM_TTE_HI_SECONDS", "600"))


def _marginal_maker_slack(
    entry_price_cents: float, seconds_to_expiry: Optional[float]
) -> float:
    """Bounded marginal-maker slack: δ inside the declared admission domain,
    zero outside — the near-miss cohort is measured, not widened."""
    if seconds_to_expiry is None:
        return 0.0
    if (
        EMM_PRICE_LO_CENTS <= entry_price_cents < EMM_PRICE_HI_CENTS
        and EMM_TTE_LO_SECONDS <= float(seconds_to_expiry) <= EMM_TTE_HI_SECONDS
    ):
        return EMM_SLACK
    return 0.0


# In-memory and persisted daily canary attempt accounting.
_cheap_tail_canary_daily_lock = threading.RLock()
_cheap_tail_canary_daily_state: Dict[str, Any] = {}


def _load_cheap_tail_canary_daily_state() -> Dict[str, Any]:
    """Load or initialize the persisted cheap-tail canary daily counter."""
    global _cheap_tail_canary_daily_state
    with _cheap_tail_canary_daily_lock:
        if _cheap_tail_canary_daily_state:
            return dict(_cheap_tail_canary_daily_state)
        try:
            path = Path(MERID_CHEAP_TAIL_CANARY_DAILY_FILE)
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
            else:
                data = {}
        except Exception:
            data = {}
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if "date" not in data or data.get("date") != today:
            data = {"date": today, "count": 0, "assets": {}}
        _cheap_tail_canary_daily_state = data
        return dict(data)


def _canary_daily_count(asset: Optional[str] = None) -> int:
    with _cheap_tail_canary_daily_lock:
        state = _load_cheap_tail_canary_daily_state()
        if asset:
            return int(state.get("assets", {}).get(asset, 0))
        return int(state.get("count", 0))


def _increment_canary_daily_count(asset: str) -> None:
    with _cheap_tail_canary_daily_lock:
        state = _load_cheap_tail_canary_daily_state()
        state["count"] = int(state.get("count", 0)) + 1
        assets = state.setdefault("assets", {})
        assets[asset] = int(assets.get(asset, 0)) + 1
        _cheap_tail_canary_daily_state = state
        try:
            Path(MERID_CHEAP_TAIL_CANARY_DAILY_FILE).parent.mkdir(parents=True, exist_ok=True)
            Path(MERID_CHEAP_TAIL_CANARY_DAILY_FILE).write_text(
                json.dumps(state, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning("[CHEAP-TAIL-CANARY] failed to persist daily count: %s", exc)


def _inverse_normal_cdf(p: float) -> float:
    """Return the inverse CDF of the standard normal distribution.

    Uses the standard-library ``statistics.NormalDist`` so no external
    dependencies are required.  Values are clamped to (epsilon, 1-epsilon) to
    avoid divergence at the tails.
    """
    p = max(1e-9, min(1.0 - 1e-9, p))
    return statistics.NormalDist().inv_cdf(p)


def _compute_bachelier_components(
    spot_price: float,
    strike_price: float,
    seconds_to_expiry: float,
    annualized_vol: float,
) -> Optional[Dict[str, float]]:
    """Return Bachelier z-score, log-moneyness, and raw p_yes.

    ``p_yes_raw`` is not clipped to the [0.05, 0.95] venue band so callers can
    see the model's unclipped opinion.
    """
    if not all(math.isfinite(x) for x in (spot_price, strike_price, seconds_to_expiry, annualized_vol)):
        return None
    if seconds_to_expiry <= 0 or strike_price <= 0 or annualized_vol <= 0:
        return None
    t_years = seconds_to_expiry / (365.0 * 24.0 * 60.0 * 60.0)
    log_moneyness = math.log(spot_price / strike_price) if strike_price > 0 else 0.0
    sigma = max(annualized_vol, 1e-6)
    # Black-model digital call: P(S_T > K) = N(d2) with
    # d2 = (ln(S/K) - sigma^2 T / 2) / (sigma * sqrt(T)).
    # The -sigma^2 T/2 Ito correction was previously omitted; at 15-minute
    # horizons it is small (~1e-5) but including it keeps the z-score
    # consistent with the standard risk-neutral digital used by the market.
    z = (log_moneyness - 0.5 * sigma * sigma * t_years) / (sigma * math.sqrt(t_years))
    p_yes_raw = max(0.0, min(1.0, 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))))
    return {
        "log_moneyness": log_moneyness,
        "z_score": z,
        "p_yes_raw": p_yes_raw,
        "t_years": t_years,
        "sigma": sigma,
    }


def market_implied_prob_from_bbo_cents(
    yes_bid_cents: Optional[float],
    yes_ask_cents: Optional[float],
) -> Optional[float]:
    """Return a defensible YES market probability for implied-vol inversion.

    Implied-vol inversion needs a consensus fair price.  A two-sided BBO mid
    is a defensible approximation; a one-sided touch is only an executable
    bound (bid lower bound / ask upper bound), not a consensus probability.
    Using the touch — or fabricating a 50c midpoint — in a converged terminal
    book injects large phantom volatility into the Bachelier/settlement
    models.  Crossed or incomplete books therefore return ``None`` and the
    vol resolver falls back to realized/configured volatility.
    """
    try:
        if yes_bid_cents is None or yes_ask_cents is None:
            return None
        bid = float(yes_bid_cents)
        ask = float(yes_ask_cents)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(bid) and math.isfinite(ask)):
        return None
    if bid <= 0.0 or ask <= 0.0 or bid > ask:
        return None
    mid = (bid + ask) / 2.0
    if not (0.0 < mid < 100.0):
        return None
    return mid / 100.0


def _compute_market_implied_vol(
    spot_price: float,
    strike_price: float,
    seconds_to_expiry: float,
    market_prob: float,
) -> Optional[float]:
    """Back out annualized vol from the Kalshi market price via the Bachelier model.

    This is a diagnostic/anchor, not the primary p_yes.  Returns None when the
    market is at-the-money, the price is too close to 0/1, or spot and market
    disagree on direction, in which case the caller falls back to the configured
    default.
    """
    if not all(math.isfinite(x) for x in (spot_price, strike_price, seconds_to_expiry, market_prob)):
        return None
    if seconds_to_expiry <= 0 or strike_price <= 0:
        return None
    if market_prob <= 1e-4 or market_prob >= 1.0 - 1e-4:
        return None
    t_years = seconds_to_expiry / (365.0 * 24.0 * 60.0 * 60.0)
    if t_years <= 0:
        return None
    log_moneyness = math.log(spot_price / strike_price)
    if abs(log_moneyness) < 1e-9:
        return None
    z_target = _inverse_normal_cdf(market_prob)
    if z_target == 0.0:
        return None
    # Market price and spot must agree on direction.  If they disagree, the
    # quoted price is stale or the strike is stale; do not trust the implied vol.
    if log_moneyness * z_target <= 0:
        return None

    # Invert the same lognormal digital used by `_compute_bachelier_components`:
    #   z = (ln(S/K) - sigma^2 T / 2) / (sigma sqrt(T)).
    # With x = sigma sqrt(T), x solves x^2 + 2 z x - 2 ln(S/K) = 0.
    # The older inversion omitted the -sigma^2 T/2 term, so feeding its output
    # back into the corrected forward model systematically failed to reproduce
    # the market probability.  The algebra has two positive roots in the
    # negative-moneyness case; choose the smaller root, which is continuous
    # with the low-volatility/no-Ito solution.  The larger root is a high-vol
    # artifact in which the downside drift correction, not uncertainty around
    # the strike, dominates the digital price.  Evaluate both algebraic roots
    # explicitly; simply rationalizing one branch silently selects the large
    # high-vol root for negative moneyness.
    discriminant = z_target * z_target + 2.0 * log_moneyness
    if discriminant < 0.0:
        return None
    root = math.sqrt(discriminant)
    positive_roots = [
        x for x in (-z_target + root, -z_target - root)
        if math.isfinite(x) and x > 0.0
    ]
    if not positive_roots:
        return None
    x = min(positive_roots)
    sigma = x / math.sqrt(t_years)
    if not math.isfinite(sigma) or sigma <= 0:
        return None
    return sigma


_VOL_CLAMP_LOG_INTERVAL_S = 300.0
_vol_clamp_last_log: Dict[tuple, float] = {}
_vol_clamp_suppressed: Dict[tuple, int] = {}


def _vol_clamp_log(signature: tuple, msg: str, *args) -> None:
    """Rate-limit VOL-SANITY-CLAMP warnings per (asset, source, direction).

    The clamp fires on every decision evaluation for out-of-band inputs — a
    persistent sub-band market vol produced ~150 warnings per 3 minutes at the
    2026-10-27 restart.  Emit immediately on a new signature, then at most once
    per interval with the suppressed count appended so drift stays auditable.
    """
    import time as _t
    now = _t.monotonic()
    last = _vol_clamp_last_log.get(signature, 0.0)
    if now - last < _VOL_CLAMP_LOG_INTERVAL_S:
        _vol_clamp_suppressed[signature] = _vol_clamp_suppressed.get(signature, 0) + 1
        return
    _vol_clamp_last_log[signature] = now
    suppressed = _vol_clamp_suppressed.pop(signature, 0)
    if suppressed:
        msg = msg + " (suppressed %d repeats in last %.0fs)"
        args = args + (suppressed, _VOL_CLAMP_LOG_INTERVAL_S)
    logger.warning(msg, *args)


def _clamp_annualized_vol(asset: str, vol: float, source: str = "default") -> float:
    """Clamp annualized vol to the per-asset sanity band and log drift.

    A value outside the band is a config/input-drift red flag.  The band can be
    widened via ``MERID_MIN_ANNUALIZED_VOL`` / ``MERID_MAX_ANNUALIZED_VOL`` or
    per-asset env overrides.  Non-finite or non-positive values fallback to the
    band minimum.
    """
    asset = asset.upper() if asset else ""
    band = _ANNUALIZED_VOL_BANDS.get(asset, (_ANNUALIZED_VOL_GLOBAL_MIN, _ANNUALIZED_VOL_GLOBAL_MAX))
    env_min = os.environ.get(f"MERID_MIN_ANNUALIZED_VOL_{asset}")
    env_max = os.environ.get(f"MERID_MAX_ANNUALIZED_VOL_{asset}")
    if env_min is not None:
        try:
            band = (float(env_min), band[1])
        except ValueError:
            pass
    if env_max is not None:
        try:
            band = (band[0], float(env_max))
        except ValueError:
            pass
    mn, mx = band
    mn = max(mn, _ANNUALIZED_VOL_GLOBAL_MIN)
    mx = min(mx, _ANNUALIZED_VOL_GLOBAL_MAX)

    if not math.isfinite(vol) or vol <= 0:
        _vol_clamp_log(
            (asset, source, "nonfinite"),
            "[VOL-SANITY-CLAMP] asset=%s source=%s vol=%s is non-finite or non-positive; falling back to %.4f",
            asset, source, vol, mn,
        )
        return mn
    if vol < mn:
        _vol_clamp_log(
            (asset, source, "below"),
            "[VOL-SANITY-CLAMP] asset=%s source=%s vol=%.4f below band [%.4f, %.4f]; clamping to %.4f",
            asset, source, vol, mn, mx, mn,
        )
        return mn
    if vol > mx:
        _vol_clamp_log(
            (asset, source, "above"),
            "[VOL-SANITY-CLAMP] asset=%s source=%s vol=%.4f above band [%.4f, %.4f]; clamping to %.4f",
            asset, source, vol, mn, mx, mx,
        )
        return mx
    return vol


def _fetch_realized_vol(asset: str) -> Optional[float]:
    """Return the canonical realized vol if it is fresh and confident.

    Sources an EWMA realized-volatility estimate built from the live RTI/spot
    tick stream (see ``merid.prediction.realized_vol``).  Returns ``None`` when
    the estimator has insufficient samples or the last tick is stale — callers
    then fall back to the next vol source in ``_resolve_annualized_vol``.
    """
    if not MERID_USE_REALIZED_VOL:
        return None
    try:
        from merid.prediction.realized_vol import get_realized_vol_tracker

        estimate = get_realized_vol_tracker().annualized_vol(asset)
        if estimate is None:
            return None
        return float(estimate.value)
    except Exception as exc:
        logger.warning("[VOL-REALIZED] asset=%s failed to fetch realized vol: %s", asset, exc)
        return None


def _resolve_annualized_vol(
    asset: str,
    requested_vol: float,
    spot_price: Optional[float] = None,
    strike_price: Optional[float] = None,
    seconds_to_expiry: Optional[float] = None,
    market_prob: Optional[float] = None,
) -> Tuple[float, str, float, float, Optional[Dict[str, float]]]:
    """Resolve the final annualized vol for the Bachelier model.

    Priority:
      1. Explicit env override ``MERID_ANNUALIZED_VOL_{ASSET}`` (legacy).
      2. Realized vol from SentimentVolService (if ``MERID_USE_REALIZED_VOL=1`` and fresh).
      3. Market-implied vol backed out of the Kalshi price (if ``MERID_ANCHOR_VOL_TO_MARKET=1``).
      4. The caller-supplied ``requested_vol`` (usually the code default).

    The chosen value is sanity-clamped and returned along with the source, the
    band min/max, and the Bachelier components computed with the clamped vol.
    If spot/strike/TTE are not supplied, the Bachelier components are None.
    """
    asset = asset.upper() if asset else ""
    source = "requested"
    env_override = os.environ.get(f"MERID_ANNUALIZED_VOL_{asset}")
    if env_override is not None:
        try:
            requested_vol = float(env_override)
            source = "env_override"
        except ValueError:
            logger.warning("[VOL-RESOLVE] asset=%s invalid MERID_ANNUALIZED_VOL_%s=%s; ignoring", asset, asset, env_override)

    resolved_vol: Optional[float] = None
    tried: List[str] = []

    realized = _fetch_realized_vol(asset)
    if realized is not None:
        resolved_vol = realized
        source = "realized"
        tried.append("realized")

    if resolved_vol is None and MERID_ANCHOR_VOL_TO_MARKET:
        if market_prob is not None and spot_price is not None and strike_price is not None and seconds_to_expiry is not None:
            implied = _compute_market_implied_vol(spot_price, strike_price, seconds_to_expiry, market_prob)
            if implied is not None:
                resolved_vol = implied
                source = "market_implied"
            tried.append("market_implied")

    if resolved_vol is None:
        resolved_vol = requested_vol
        source = source if source != "requested" else "default"

    band = _ANNUALIZED_VOL_BANDS.get(asset, (_ANNUALIZED_VOL_GLOBAL_MIN, _ANNUALIZED_VOL_GLOBAL_MAX))
    env_min = os.environ.get(f"MERID_MIN_ANNUALIZED_VOL_{asset}")
    env_max = os.environ.get(f"MERID_MAX_ANNUALIZED_VOL_{asset}")
    if env_min is not None:
        try:
            band = (float(env_min), band[1])
        except ValueError:
            pass
    if env_max is not None:
        try:
            band = (band[0], float(env_max))
        except ValueError:
            pass
    mn, mx = band
    mn = max(mn, _ANNUALIZED_VOL_GLOBAL_MIN)
    mx = min(mx, _ANNUALIZED_VOL_GLOBAL_MAX)

    clamped = _clamp_annualized_vol(asset, resolved_vol, source)
    if clamped != resolved_vol:
        source = f"{source}_clamped"

    components: Optional[Dict[str, float]] = None
    if spot_price is not None and strike_price is not None and seconds_to_expiry is not None:
        components = _compute_bachelier_components(spot_price, strike_price, seconds_to_expiry, clamped)

    return clamped, source, mn, mx, components


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _get_resolved_live_config() -> Optional[Any]:
    """Return the resolved live config if available, otherwise None."""
    try:
        from merid.config.live_config import get_resolved_live_config

        resolved = get_resolved_live_config(allow_unresolved=True)
        if resolved.resolved:
            return resolved
    except Exception:
        pass
    return None


def _get_resolved_min_required_edge(default: float) -> float:
    """Use the resolved live config edge floor if it is stricter."""
    resolved = _get_resolved_live_config()
    if resolved is None:
        return default
    resolved_edge = float(resolved.min_required_edge)
    return max(default, resolved_edge)


class EdgeThresholdDecomposition(NamedTuple):
    """Component breakdown of the dynamic min-required-edge threshold.

    Every value is in probability points (0-1 scale); multiply by 100 for
    cents.  ``total`` is the clamped value actually compared against
    ``net_edge``.
    """
    total: float
    base_floor: float          # max(global floor, asset tier floor)
    global_floor: float        # floor_min_required_edge input
    asset_base: float          # asset liquidity tier floor
    convexity: float           # K * p*(1-p) adverse-selection term
    flb_premium: float         # favorite-longshot-bias premium (p < 0.35)
    clamped_floor: bool        # True if the 0.02 floor bound
    clamped_ceiling: bool      # True if the 0.15 ceiling bound
    convexity_k: float = 0.0   # coefficient applied (K_LO below 50c, K_HI at/above)
    band_relief: float = 0.0   # 50-89c marginal-band threshold relief (subtracted)
    cell_id: Optional[str] = None       # threshold-cell override id
    cell_min_ev_cents: Optional[float] = None  # cell threshold, cents
    cell_cap_exhausted: bool = False    # cell matched but daily lane cap hit
    formula_total: Optional[float] = None     # formula output before cell replace
    cell_block_reason: Optional[str] = None   # matched-but-suppressed reason
    provisional_cell_id: Optional[str] = None       # current-build provisional cell
    provisional_min_ev_cents: Optional[float] = None
    provisional_cap_exhausted: bool = False         # cell matched but lane cap/state blocked
    provisional_block_reason: Optional[str] = None


def _compute_dynamic_min_required_edge(
    asset: str,
    price_cents: int,
    side: Literal["yes", "no"],
    yes_bid_cents: float,
    yes_ask_cents: float,
    no_bid_cents: float,
    no_ask_cents: float,
    floor_min_required_edge: float,
    seconds_to_expiry: Optional[float] = None,
) -> float:
    """Compute a fee-aware, asset-tiered edge threshold (total only).

    Returns ``_decompose_dynamic_min_required_edge(...).total``; call sites
    that need the component breakdown use the decompose variant directly.
    """
    return _decompose_dynamic_min_required_edge(
        asset=asset,
        price_cents=price_cents,
        side=side,
        yes_bid_cents=yes_bid_cents,
        yes_ask_cents=yes_ask_cents,
        no_bid_cents=no_bid_cents,
        no_ask_cents=no_ask_cents,
        floor_min_required_edge=floor_min_required_edge,
        seconds_to_expiry=seconds_to_expiry,
    ).total


def _decompose_dynamic_min_required_edge(
    asset: str,
    price_cents: int,
    side: Literal["yes", "no"],
    yes_bid_cents: float,
    yes_ask_cents: float,
    no_bid_cents: float,
    no_ask_cents: float,
    floor_min_required_edge: float,
    seconds_to_expiry: Optional[float] = None,
) -> EdgeThresholdDecomposition:
    """Compute a fee-aware, asset-tiered edge threshold with decomposition.

    The threshold is applied to ``net_edge`` (after Kalshi fees, exit-cost
    reserve, and model-risk reserve).  It therefore represents the required
    *pure edge* profit floor, not the full cost stack.

    Components:
      - Asset-tier base floor (BTC most liquid, DOGE/XRP least).
      - Convex price-risk term: ``K * p * (1-p)`` peaks at 50c where taker
        fee and adverse-selection risk are largest and shrinks in the tails.
        Halved for held prices >=50c: the taker fee is already deducted inside
        net_edge and the counterfactual rejection join (390k settled
        candidates, 2026-09) showed the marginal 0-2c-below-gate band on
        favorites was net profitable (+9.7c/trade, 75% win rate) -- the full
        convexity term was over-rejecting favorites.
      - FLB longshot premium for held prices below 35c.

    The bid/ask spread is deliberately NOT added here: ``executable_entry_price``
    is the taker ask, so the full spread is already charged inside gross_edge,
    and the pi* cost stack charges ``spread_slippage_prob`` again.  Adding a
    third half-spread term was double-charging the same cost.

    The final value is clamped to the global floor and a 15% sanity ceiling.

    2026-09-27 threshold refit (scripts/_gate_cost_analysis.py): 20,744
    settled candidates the model scored net-positive but the edge gate
    rejected realized this at expiry, net of fees at the decision-time ask:

        <25c:  -0.41c   25-34c: -0.93c   (FLB premium remains justified)
        35-44c:+2.51c   45-49c: +7.00c   50-64c: +10.04c (all 5 assets
        +8.5c..+13.7c)  65-74c: +8.01c   75+c: +4.66c

    The old floors (BTC 3c / ETH,SOL 4c / XRP,DOGE 5c) + FLB premium from
    50c rejected ~700 model-liked candidates/day in the 35c+ band that
    realized +2.5c..+10c per trade.  Floors halved; FLB premium now starts
    below 35c where the realized data actually turns toxic.
    """
    asset_base = {
        "BTC": 0.015,
        "ETH": 0.02,
        "SOL": 0.02,
        "XRP": 0.025,
        "DOGE": 0.025,
    }.get(asset.upper(), 0.025)

    base = max(float(floor_min_required_edge), asset_base)

    # Price-adj convexity term.  At 50c, p*(1-p) = 0.25 -> 0.01 (1 point).
    # At 10c/90c, p*(1-p) = 0.09 -> 0.0036 (0.36 points).
    # 2026-10-24: K values are env-readable (defaults unchanged) so the
    # all-gates shadow auditor can replay SYMMETRIC_CONVEXITY_K variants
    # through this same function instead of a copied formula.
    p = float(price_cents) / 100.0
    p = max(0.01, min(0.99, p))
    convexity_k = (
        _env_float("MERID_EDGE_CONVEXITY_K_LO", 0.04)
        if p < 0.5
        else _env_float("MERID_EDGE_CONVEXITY_K_HI", 0.02)
    )
    price_adj = convexity_k * p * (1.0 - p)

    # Favorite-longshot bias reserve.  Our own settled-candidate join
    # (2026-09-27, n=20,744 model-liked rejects) shows the realized turn only
    # below 35c: 25-34c nets -0.93c, sub-25c -0.41c, while 35-44c is +2.51c
    # and 45-49c +7.0c.  The premium therefore starts below 35c, not 50c
    # (Burgi-style sub-50c research holds for unconditional base rates, but
    # our model-conditioned 35-50c cells clear fees).
    flb_adj = MERID_FLB_LONGSHOT_SLOPE * max(0.0, 0.35 - p)

    # 2026-10-02: marginal-band relief — the settled counterfactual shows the
    # 0-2c-below-gate cohort is net profitable only at held prices 50-89c.
    # Subtracted before the clamp; the 0.02 hard floor still binds.
    band_relief = 0.0
    if (
        MERID_EDGE_MID_BAND_RELIEF_CENTS > 0.0
        and MERID_EDGE_MID_BAND_LO_CENTS <= float(price_cents) <= MERID_EDGE_MID_BAND_HI_CENTS
    ):
        band_relief = MERID_EDGE_MID_BAND_RELIEF_CENTS / 100.0

    # 2026-10-12: operator-directed marginal unlock — an extra bounded
    # relief at held prices >= the evidence floor (35c).  The 0.02 hard
    # floor is scoped out for eligible prices so the relief reaches the
    # bound; the clamp ceiling and formula composition are unchanged.
    _marginal_eligible = (
        MERID_EDGE_MARGINAL_RELIEF_CENTS > 0.0
        and float(price_cents) >= MERID_EDGE_MARGINAL_RELIEF_LO_CENTS
    )
    marginal_relief = (
        MERID_EDGE_MARGINAL_RELIEF_CENTS / 100.0 if _marginal_eligible else 0.0
    )

    dynamic = base + price_adj + flb_adj - band_relief - marginal_relief
    # 2026-11-24: operator-directed formula ceiling — the FLB longshot premium
    # (slope 0.15 below 35c) + convexity stacked to a 5-7.6c required edge in
    # already-uncertain regimes, a tail that only fires where the model is
    # least reliable.  Cap the formula path at MERID_EDGE_THRESHOLD_MAX_CENTS
    # (default 4c); threshold/provisional cells keep their empirically
    # qualified values (they override ``total`` below regardless).
    _formula_ceiling = min(
        0.15, _env_float("MERID_EDGE_THRESHOLD_MAX_CENTS", 4.0) / 100.0
    )
    total = max(
        0.0 if _marginal_eligible else 0.02, min(dynamic, _formula_ceiling)
    )

    # 2026-09-30: conditional threshold cells (merid.prediction.threshold_cells)
    # replace the formula output inside the empirically-qualified
    # asset x side x price x TTE regions from the settled counterfactual
    # frontier.  The cell value is the single source of truth there — the
    # 0.02 floor clamp intentionally does NOT apply (SOL-NO mid band is
    # qualified at 1.5c).  Formula components are still returned for audit.
    cell = resolve_threshold_cell(asset, side, price_cents, seconds_to_expiry)
    formula_total = total
    cell_cap_hit = False
    cell_block_reason: Optional[str] = None
    prov_cell = None
    prov_cap_hit = False
    prov_block_reason: Optional[str] = None
    if cell is not None:
        bump_cell_funnel("matched", cell.cell_id)
        _allowed, _block = cell_admission(cell.cell_id)
        if not _allowed:
            # Lane not admitting (suspended / caps / kill switch): fail closed
            # to the legacy formula and surface the suppression in telemetry.
            cell_cap_hit = True
            cell_block_reason = _block or "cell_admission_blocked"
            cell = None
    if cell is None and cell_block_reason is None and not cell_region_registered(
        asset, side, price_cents, seconds_to_expiry
    ):
        # Current-build dual-side provisional lane: owns only regions with no
        # configured registry cell.  A SUSPENDED, cap-blocked, or lane-disabled
        # registered cell keeps sole authority over its band — never re-opened
        # here.
        prov_cell = _cbp.resolve_provisional_cell(
            asset, side, price_cents, seconds_to_expiry
        )
        if prov_cell is not None:
            _cbp.bump_provisional_funnel("matched", prov_cell.cell_id)
            _p_ok, _p_block = _cbp.provisional_cell_admission(prov_cell.cell_id)
            if not _p_ok:
                prov_cap_hit = True
                prov_block_reason = _p_block or "provisional_admission_blocked"
                prov_cell = None
    if cell is not None:
        total = max(0.0, min(cell.min_net_ev_cents / 100.0, 0.15))
    elif prov_cell is not None:
        # Provisional cells may carry a negative min-EV (env-bounded by
        # MERID_PROVISIONAL_MIN_EV_FLOOR_C, default 0.0) — that admits
        # shallow-negative-EV candidates into the capped bootstrap lane so
        # its own fills can settle whether the cell is truly underpriced.
        _pc_min = _cbp.cell_min_ev_cents(prov_cell) / 100.0
        _pc_floor = _cbp.provisional_min_ev_floor_cents() / 100.0
        total = max(_pc_floor, min(_pc_min, 0.15))

    return EdgeThresholdDecomposition(
        total=total,
        base_floor=base,
        global_floor=float(floor_min_required_edge),
        asset_base=asset_base,
        convexity=price_adj,
        convexity_k=convexity_k,
        flb_premium=flb_adj,
        band_relief=band_relief,
        clamped_floor=(cell is None and total == 0.02 and dynamic < 0.02),
        clamped_ceiling=(
            cell is None
            and total == _formula_ceiling
            and dynamic > _formula_ceiling
        ),
        cell_id=cell.cell_id if cell is not None else None,
        cell_min_ev_cents=(
            float(cell.min_net_ev_cents) if cell is not None else None
        ),
        cell_cap_exhausted=cell_cap_hit,
        formula_total=formula_total,
        cell_block_reason=cell_block_reason,
        provisional_cell_id=(
            prov_cell.cell_id if prov_cell is not None else None
        ),
        provisional_min_ev_cents=(
            float(_cbp.cell_min_ev_cents(prov_cell))
            if prov_cell is not None else None
        ),
        provisional_cap_exhausted=prov_cap_hit,
        provisional_block_reason=prov_block_reason,
    )


def _get_resolved_min_p_selected(default: float) -> float:
    """Use the resolved live config p_selected floor if it is stricter."""
    resolved = _get_resolved_live_config()
    if resolved is None:
        return float(default)
    resolved_p = float(resolved.min_p_selected)
    return max(float(default), resolved_p)


def _probability_source_allowed(source: str) -> bool:
    """Fail-closed allowlist for probability sources admitted into the decision.

    When an immutable live config has been resolved, only sources in
    ``resolved.allowed_probability_sources`` may contribute to the live
    decision probability; the legacy module flag alone cannot admit a source.
    Before resolution (dev/test), the legacy ``MERID_TRADE_DECISION_ALLOW_HYBRID_P``
    flag is the fallback so existing non-prod behavior is preserved.
    """
    resolved = _get_resolved_live_config()
    if resolved is not None:
        allowed = getattr(resolved, "allowed_probability_sources", None)
        if not allowed:
            allowed = ("settlement_rti_bachelier_v2",)
        return source in allowed
    if source == "hybrid_bachelier_deltas":
        return bool(MERID_TRADE_DECISION_ALLOW_HYBRID_P)
    return True


def _min_p_for_side(breakdown: EdgeBreakdown, floor: float) -> float:
    """Return the side-aware minimum p_selected for a positive-EV trade.

    The model probability must exceed the all-in cost basis of the held
    side: executable entry price plus entry fee, expected exit cost,
    model-risk reserve, and the adverse-selection reserve.  The absolute
    ``floor`` (from env / live config) is applied as an additional hard
    minimum.  This must match the authoritative EV gate's cost stack —
    ``p_selected > min_p`` is the same check as ``net_ev > 0`` there.
    """
    cost_basis = (
        breakdown.executable_entry_price
        + breakdown.entry_fee
        + breakdown.exit_cost_reserve
        + breakdown.model_risk_reserve
        + breakdown.adverse_selection_reserve
        + getattr(breakdown, "policy_giveback_reserve", 0.0)
        + getattr(breakdown, "implementation_shortfall_reserve", 0.0)
    )
    return max(floor, cost_basis)


def _get_resolved_min_held_price_cents(default: float) -> float:
    """Use the resolved live config held-price floor if it is stricter."""
    env_floor = os.environ.get("MERID_MIN_HELD_PRICE_CENTS")
    if env_floor is not None:
        try:
            return max(0.0, float(env_floor))
        except ValueError:
            pass
    resolved = _get_resolved_live_config()
    if resolved is None:
        return default
    resolved_floor = float(resolved.min_held_price_cents)
    return max(default, resolved_floor)


def _get_resolved_config_hash() -> Optional[str]:
    """Return the resolved live config hash if available."""
    resolved = _get_resolved_live_config()
    return resolved.config_hash if resolved is not None else None


def _get_resolved_max_contracts() -> int:
    """Return the resolved per-order contract cap, falling back to env/default.

    In 4c LCB canary mode the per-order cap is always one contract.  The canary
    is intentionally tiny and one contract is the minimum non-zero exposure.
    """
    if MERID_CANARY_4C_LCB:
        return 1
    resolved = _get_resolved_live_config()
    if resolved is not None and resolved.max_contracts_per_order is not None:
        return int(resolved.max_contracts_per_order)
    try:
        return min(int(os.environ.get("MERID_MAX_CONTRACTS_PER_ORDER", "6")), 6)
    except Exception:
        return 6


def _canary_lcb_threshold_cents(
    asset: str,
    price_cents: int,
    vol_source: str,
    settlement_reference: str,
) -> float:
    """Return the required LCB(EV_net) threshold in cents for the 4c canary.

    The threshold is a function of asset liquidity, price bucket, volatility
    source, and settlement-reference quality.  It is *never* a single global 4c
    floor; the floor is 4c for the safest domain (BTC/ETH, 30-70c, validated
    vol, live RTI settlement reference) and higher everywhere else.
    """
    if vol_source in ("default", "requested", "fallback", "unknown"):
        return float("inf")
    if settlement_reference != "cfb_rti_live":
        return float("inf")
    if price_cents < 10 or price_cents > 75:
        return float("inf")

    threshold = MERID_CANARY_LCB_BASE_CENTS

    asset_premium = {
        "BTC": 0.0,
        "ETH": 0.0,
        "SOL": 1.0,
        "XRP": 1.0,
        "DOGE": 2.0,
    }.get(asset.upper(), 2.0)
    threshold += asset_premium

    if 10 <= price_cents <= 19 or 66 <= price_cents <= 75:
        threshold += 3.0
    elif 20 <= price_cents <= 29 or 56 <= price_cents <= 65:
        threshold += 1.0

    return threshold


def _dollar_price_to_decimal_cents(value: Any) -> float:
    """Convert a dollar-denominated binary price to noise-free decimal cents."""
    cents = quantize_cents_noise(Decimal(str(value)) * Decimal("100"))
    if cents is None:
        return -1.0
    return float(cents)


def _cents_noise_free(value: Any) -> float:
    """Normalize a value already denominated in cents without integer truncation."""
    cents = quantize_cents_noise(value)
    if cents is None:
        return -1.0
    return float(cents)


def _threshold_json(threshold: float) -> Any:
    return threshold if math.isfinite(threshold) else "inf"


def apply_canary_lcb_gate(
    decision: TradeDecision,
    asset: str,
    annualized_vol_source: str,
    settlement_reference: str,
) -> TradeDecision:
    """Apply the 4c LCB(EV_net) canary threshold to a TradeDecision.

    This is a fail-closed overlay: if MERID_CANARY_4C_LCB is not set, the
    decision is returned unchanged.  When set, the selected side must clear the
    conditional LCB threshold; otherwise the decision is downgraded to a
    no-trade with a structured shadow-cohort record.  Sizing is capped at one
    contract for the canary.
    """
    if not MERID_CANARY_4C_LCB:
        return decision

    # 2026-12-22: the legacy 4c LCB overlay predates the bounded canary lanes.
    # Its historical 10-75c bucket map must not re-impose a price collar on
    # lane-stamped canary admissions: the active canary contract is the full
    # venue-valid 1-99c measurement domain, bounded by EV, core safety gates,
    # sizing, dedupe, and daily caps.  If this legacy overlay is re-enabled
    # for ordinary/non-lane research, it may still apply there, but it is not
    # a second admission authority over canary_taker/canary_maker.
    _legacy_overlay_lane = str(
        decision.indicators.get("decision_lane")
        or decision.indicators.get("entry_lane")
        or ""
    ).strip().lower()
    if _legacy_overlay_lane in ("canary_taker", "canary_maker"):
        return decision

    original_selected = decision.selected_outcome

    def _lcb_cents(side: str) -> float:
        net_edge = float(getattr(decision, f"{side}_net_edge", Decimal("0")))
        risk_reserve = float(getattr(decision, f"model_risk_reserve_{side}", Decimal("0")))
        return (net_edge - risk_reserve) * 100.0

    def _price_cents(side: str) -> float:
        entry = getattr(decision, f"{side}_entry_vwap", Decimal("0"))
        if entry is None:
            return -1
        return _dollar_price_to_decimal_cents(entry)

    yes_price = _price_cents("yes")
    no_price = _price_cents("no")
    yes_lcb = _lcb_cents("yes")
    no_lcb = _lcb_cents("no")

    yes_threshold = _canary_lcb_threshold_cents(asset, yes_price, annualized_vol_source, settlement_reference)
    no_threshold = _canary_lcb_threshold_cents(asset, no_price, annualized_vol_source, settlement_reference)

    yes_selected = (
        float(decision.yes_net_edge) > 0
        and yes_lcb >= yes_threshold - 1e-9
        and original_selected == "yes"
    )
    no_selected = (
        float(decision.no_net_edge) > 0
        and no_lcb >= no_threshold - 1e-9
        and original_selected == "no"
    )

    would_enter_at_canary = bool(yes_selected or no_selected)
    would_enter_at_prior = original_selected is not None

    shadow_cohort = {
        "canary_enabled": True,
        "canary_base_cents": MERID_CANARY_LCB_BASE_CENTS,
        "annualized_vol_source": annualized_vol_source,
        "settlement_reference": settlement_reference,
        "yes_price_cents": yes_price,
        "yes_lcb_cents": yes_lcb,
        "yes_threshold_cents": _threshold_json(yes_threshold),
        "yes_would_enter": yes_selected,
        "no_price_cents": no_price,
        "no_lcb_cents": no_lcb,
        "no_threshold_cents": _threshold_json(no_threshold),
        "no_would_enter": no_selected,
        "would_enter_at_canary": would_enter_at_canary,
        "would_enter_at_prior_threshold": would_enter_at_prior,
        "delta_reason": None,
    }

    new_indicators = dict(decision.indicators or {})
    new_indicators["shadow_cohort"] = shadow_cohort

    if would_enter_at_canary:
        size_cc = min(int(decision.approved_size_cc or 0), 100)
        return replace(
            decision,
            indicators=new_indicators,
            approved_size_cc=Decimal(str(size_cc)) if size_cc > 0 else Decimal("0"),
        )

    if would_enter_at_prior:
        shadow_cohort["delta_reason"] = "lcb_below_canary_threshold"
        new_indicators["shadow_cohort"] = shadow_cohort

    return replace(
        decision,
        selected_outcome=None,
        selected_action=None,
        selected_side_pre_edge=None,
        selected_outcome_price=None,
        gross_edge=None,
        net_edge=None,
        p_selected=None,
        p_opposite=None,
        approved_size_cc=Decimal("0"),
        no_trade_reason=shadow_cohort["delta_reason"] or decision.no_trade_reason or "lcb_canary_no_trade",
        indicators=new_indicators,
    )


def _downgrade_live_selection(
    decision: TradeDecision,
    reason: str,
    gate_record: Dict[str, Any],
) -> TradeDecision:
    """Downgrade a selected decision to no-trade under a bounded-domain gate.

    The selection fields are cleared exactly as the canary overlays do; the
    per-side breakdowns stay attached so audit rows keep the measured EV, and
    ``indicators["bounded_domain_gate"]`` records why the live emit was vetoed.
    """
    new_indicators = dict(decision.indicators or {})
    new_indicators["bounded_domain_gate"] = gate_record
    return replace(
        decision,
        selected_outcome=None,
        selected_action=None,
        selected_side_pre_edge=None,
        selected_outcome_price=None,
        p_selected=None,
        p_opposite=None,
        gross_edge=None,
        net_edge=None,
        edge_breakdown=None,
        approved_size_cc=Decimal("0"),
        no_trade_reason=reason,
        ev_gate_allowed=False,
        indicators=new_indicators,
    )


def apply_model_edge_floor_gate(decision: TradeDecision) -> TradeDecision:
    """Veto selections whose raw model edge is below MERID_MODEL_EDGE_FLOOR_CENTS.

    Raw model edge = ``p_{side}_model_raw`` (post market-anchor and
    walk-forward calibration, pre EPC substitution / tail caps) minus the
    selected breakdown's executable entry price.  Fails open when either
    input is missing so a telemetry gap cannot halt trading.
    """
    if MERID_MODEL_EDGE_FLOOR_CENTS <= 0.0 or decision.selected_outcome is None:
        return decision
    sel = str(decision.selected_outcome)
    ind = decision.indicators or {}
    _floor_lane = ind.get("entry_lane")
    if _floor_lane == "settlement_convergence":
        return decision
    if _floor_lane == "pinned_fav":
        # 2026-10-18: pinned-fav exemption.  The lane's own band is 92-98c,
        # where the raw model gap is mathematically capped at ~2-8c (price
        # cannot exceed 100c), so the universal 4c raw-edge floor was an
        # effective ban across most of the lane's domain - every observed
        # veto (@92-97c, raw 0.9-1.8c) was structural, not informational.
        # The lane's bound is its own net-EV floor (PINNED_FAV_MIN_EV_CENTS)
        # plus daily cap and 1-contract post-only probe sizing; the cohort's
        # settled counterfactual (+1.9..+7.3c) is the measured evidence.
        return decision
    if _floor_lane in ("drift_fav", "cheap_no_settle"):
        # 2026-10-21 (drift-lane epoch): the lane's own net-EV floor bounds
        # the rescued cohort (drift/cheap admissions carry raw model gaps
        # below the universal 4c floor by construction).  Same exemption
        # contract as pinned_fav.
        return decision
    if _floor_lane in ("canary_taker", "canary_maker"):
        # 2026-12-21: same circularity class as the lanes below — the
        # canary's admission window is marginal edge BELOW the dynamic
        # threshold by construction, so a universal raw-edge floor is an
        # effective ban on the exact cohort the lane exists to measure,
        # not an information check.  The lane's own edge window (net >=
        # MERID_CANARY_MIN_EDGE after fees) is the admission bound.
        # Currently latent (MERID_MODEL_EDGE_FLOOR_CENTS=0.0 in .env) —
        # lands so a future floor re-enable cannot silently re-starve
        # the lane.
        return decision
    if _floor_lane in (
        "threshold_cell",
        "current_build_provisional",
        "evidence_cell_escape",
        "trend_yes_hi",
    ):
        # 2026-11-08: cell/evidence-owned lanes carry their own audited
        # admission bound (cell min_net_ev, provisional per-cell floor,
        # escape budget) — the same contract as the EPC-LCB substitute
        # below, which already bounds empirical-cell probability claims
        # at the executable price.  The raw pre-EPC model gap is ~0 by
        # construction on these cohorts, so the formula-fitted 4c floor
        # was an effective ban, not an information check (identical
        # failure mode documented for pinned_fav above).  Generic
        # maker_bid/empirical_marginal_maker/marginal_band selections
        # keep the floor: their admission is the formula path's raw
        # claim, where the 4c bound remains the fitted evidence bar.
        return decision
    # 2026-10-24 (EPC reconciliation): a validated empirical cell supplied
    # this side's probability — bound the cell's price-adjusted LCB instead
    # of the raw pre-EPC model gap (which is ~0 by construction here).  The
    # 4c floor was fitted on raw model claims; the empirical bound is the
    # same kind of evidence the floor encodes (fee-net, half-stable,
    # conservative), evaluated at the actual executable price.
    _epc_lcb_c = _epc_floor_lcb_cents(ind, sel)
    if _epc_lcb_c is not None:
        if _epc_lcb_c >= MERID_EPC_FLOOR_MIN_LCB_CENTS - 1e-9:
            new_ind = dict(ind)
            new_ind["model_edge_floor"] = {
                "edge_c": None,
                "epc_lcb_c": round(_epc_lcb_c, 3),
                "floor_c": MERID_EPC_FLOOR_MIN_LCB_CENTS,
                "passed": True,
                "basis": "epc_cell_lcb",
            }
            return replace(decision, indicators=new_ind)
        record = {
            "gate": "model_edge_floor",
            "basis": "epc_cell_lcb",
            "epc_lcb_c": round(_epc_lcb_c, 3),
            "floor_c": MERID_EPC_FLOOR_MIN_LCB_CENTS,
            "would_enter_at_prior": True,
        }
        _reason = (
            f"model_edge_floor:epc_lcb={_epc_lcb_c:.2f}c<"
            f"{MERID_EPC_FLOOR_MIN_LCB_CENTS:.2f}c"
        )
        _log_bounded_domain_reject(decision, _reason)
        return _downgrade_live_selection(decision, _reason, record)
    breakdown = decision.edge_breakdown or (
        decision.yes_edge_breakdown if sel == "yes" else decision.no_edge_breakdown
    )
    p_raw = ind.get(f"p_{sel}_model_raw")
    if breakdown is None or p_raw is None:
        return decision
    price_c = float(breakdown.executable_entry_price) * 100.0
    edge_c = float(p_raw) * 100.0 - price_c
    if edge_c >= MERID_MODEL_EDGE_FLOOR_CENTS - 1e-9:
        new_ind = dict(ind)
        new_ind["model_edge_floor"] = {"edge_c": round(edge_c, 3), "floor_c": MERID_MODEL_EDGE_FLOOR_CENTS, "passed": True}
        return replace(decision, indicators=new_ind)
    record = {
        "gate": "model_edge_floor",
        "p_model_raw": round(float(p_raw), 5),
        "price_cents": round(price_c, 2),
        "model_edge_c": round(edge_c, 3),
        "floor_c": MERID_MODEL_EDGE_FLOOR_CENTS,
        "would_enter_at_prior": True,
    }
    _reason = f"model_edge_floor:{edge_c:.2f}c<{MERID_MODEL_EDGE_FLOOR_CENTS:.2f}c@{price_c:.0f}c"
    _log_bounded_domain_reject(decision, _reason)
    return _downgrade_live_selection(decision, _reason, record)


def _log_bounded_domain_reject(decision: TradeDecision, reason: str) -> None:
    """Emit a settlement-counterfactual record for a bounded-domain veto.

    These downgrades previously produced no counterfactual row, so the TTE
    ceiling and tail-LCB gate had zero outcome feedback.  All values are the
    pre-downgrade selection economics, exactly what would have traded.
    """
    try:
        sel = str(decision.selected_outcome or "").lower()
        breakdown = decision.edge_breakdown or (
            decision.yes_edge_breakdown
            if sel == "yes"
            else decision.no_edge_breakdown
        )
        _ind = decision.indicators or {}
        log_rejected_candidate(
            reason=reason,
            run_id=str(decision.run_id or ""),
            decision_id=str(decision.decision_id or ""),
            asset=str(decision.asset or ""),
            ticker=decision.ticker,
            side=sel or None,
            model_p_selected=(
                float(breakdown.p_selected) if breakdown is not None else None
            ),
            held_price_cents=(
                float(breakdown.executable_entry_price) * 100.0
                if breakdown is not None
                else None
            ),
            gross_edge=(
                float(breakdown.gross_edge) if breakdown is not None else None
            ),
            net_edge=(
                float(breakdown.net_edge) if breakdown is not None else None
            ),
            # Indicator is in cents; the record's edge_threshold is a
            # probability like net_edge (shortfall = (thr - net) * 100).
            edge_threshold=(
                float(_ind[f"{sel}_effective_required_edge_cents"]) / 100.0
                if _ind.get(f"{sel}_effective_required_edge_cents") is not None
                else None
            ),
            tte_seconds=(
                float(decision.seconds_to_expiry)
                if decision.seconds_to_expiry is not None
                else None
            ),
            fee_cents=(
                float(breakdown.entry_fee) * 100.0
                if breakdown is not None
                else None
            ),
            route=_ind.get("order_route") or "unknown",
            depth_for_quantity_cc=(
                float(getattr(decision, f"{sel}_depth_cc", 0) or 0) if sel else None
            ),
            risk_reserve_cents=(
                float(breakdown.model_risk_reserve) * 100.0
                if breakdown is not None
                else None
            ),
            exit_cost_reserve_cents=(
                float(breakdown.exit_cost_reserve) * 100.0
                if breakdown is not None
                else None
            ),
            adverse_selection_reserve_cents=(
                float(breakdown.adverse_selection_reserve) * 100.0
                if breakdown is not None
                else None
            ),
            cap_shadow=_ind.get("cap_shadow"),
            side_verdicts=_ind.get("side_verdicts"),
            yes_price_cents=(
                float(_ind["yes_price_cents"])
                if _ind.get("yes_price_cents") is not None else None
            ),
            no_price_cents=(
                float(_ind["no_price_cents"])
                if _ind.get("no_price_cents") is not None else None
            ),
            entry_price_basis=_ind.get("entry_price_basis"),
        )
    except Exception:
        pass


def apply_bounded_live_domain_gate(
    decision: TradeDecision,
    *,
    yes_threshold: Optional[EdgeThresholdDecomposition] = None,
    no_threshold: Optional[EdgeThresholdDecomposition] = None,
) -> TradeDecision:
    """Final bounded-domain admission gate for live selections.

    Runs after all selection overlays.  Two independent checks:

      1. TTE ceiling — selections past ``MERID_LIVE_ENTRY_MAX_TTE_S``
         (default 600s, the rollout's bounded live domain) are downgraded.
         The lower bound is intentionally left to the per-band regime TTE
         floors and the settlement-convergence lane.
      2. Tail LCB — at executable prices >= ``MERID_TAIL_LCB_MIN_PRICE_CENTS``
         (default 70c) the selected side's lower confidence bound
         (``net_edge - model_risk_reserve``) must clear the edge threshold it
         was admitted on.  Point-EV passes with sub-threshold LCB in the
         loss-asymmetric tail were the common signature of the 2026-09-30
         losing entries (BTC YES@77, XRP NO@75).

    Downgraded decisions carry a ``bounded_domain_gate`` indicator record;
    evaluated-and-passed tail selections are stamped too, so current-build
    evidence shows the gate ran.
    """
    if decision.selected_outcome is None:
        return decision

    sel = str(decision.selected_outcome)

    tte = float(decision.seconds_to_expiry) if decision.seconds_to_expiry is not None else None
    # 2026-10-17: the pinned-fav lane owns its TTE window (300-840s — the
    # measured-edge band; its strongest cohort is 600-900s which the shared
    # 600s ceiling would clip).  The ceiling stays fail-closed against the
    # lane's own max, not the formula domain's.
    _lane = str((decision.indicators or {}).get("decision_lane") or "")
    if _lane == "pinned_fav":
        from merid.prediction import directional_regime as _dr_g
        _max_tte_s = _dr_g._pinned_fav_max_tte()
    else:
        _max_tte_s = MERID_LIVE_ENTRY_MAX_TTE_S
    if tte is not None and tte > _max_tte_s:
        record = {
            "gate": "tte_ceiling",
            "seconds_to_expiry": tte,
            "max_tte_s": _max_tte_s,
            "would_enter_at_prior": True,
        }
        _reason = (
            f"bounded_domain_tte:{tte:.0f}s>{_max_tte_s:.0f}s"
        )
        _log_bounded_domain_reject(decision, _reason)
        return _downgrade_live_selection(decision, _reason, record)

    breakdown = decision.edge_breakdown or (
        decision.yes_edge_breakdown if sel == "yes" else decision.no_edge_breakdown
    )
    if not MERID_TAIL_LCB_GATE_ENABLED or breakdown is None:
        return decision

    price_cents = _dollar_price_to_decimal_cents(breakdown.executable_entry_price)
    if price_cents < MERID_TAIL_LCB_MIN_PRICE_CENTS:
        return decision

    thr = yes_threshold if sel == "yes" else no_threshold
    required_cents = float(thr.total) * 100.0 if thr is not None else 0.0
    _entry_lane = (decision.indicators or {}).get("entry_lane")
    _is_settlement_lane = _entry_lane == "settlement_convergence"
    _is_pinned_fav = _entry_lane == "pinned_fav"
    if _is_settlement_lane:
        # Lane selections are admitted against the lane's own net-edge bound
        # (default 1.5c), not the formula threshold the normal path uses —
        # only when the selected side is the lane's favored side.
        _favored = (decision.indicators or {}).get(
            "settlement_lane_favored_side"
        )
        if _favored is None or sel == _favored:
            # MERID_SETTLEMENT_LANE_MIN_NET_EDGE is edge-fraction
            # (env _CENTS / 100 at module load); required_cents/lcb_cents
            # are cents — convert back with *100 and apply the
            # price-conditioned deep-band floor (px>=98c -> ~0.3c).
            required_cents = (
                settlement_lane_min_edge(price_cents, sel) * 100.0
            )
    _is_canary_lane = _entry_lane in ("canary_taker", "canary_maker")
    if _is_canary_lane:
        # 2026-12-20: same single-charge rule as the other probe lanes.
        # The canary admits against its own positive-edge floor
        # (MERID_CANARY_MIN_EDGE, default 2.0c) with model_risk_reserve
        # already charged once inside net_edge.  The generic path was both
        # mis-floored (required = the full formula threshold the candidate
        # under-cleared by construction) and double-charging (model risk
        # subtracted twice) — a mathematical guarantee of killing every
        # marginal-tail admission, confirmed live: XRP YES@94.8 net+1.84c
        # died at lcb<required=2.60c within minutes of the weeding deploy.
        # Lane floor is the honest bound; the probe stays bounded at
        # 1-contract sizing + the lane daily cap.
        required_cents = MERID_CANARY_MIN_EDGE * 100.0
    if _is_pinned_fav:
        # 2026-10-17: same single-charge rule as the settlement lane — the
        # pinned-favorite lane was admitted against its own 2c net-edge
        # floor with model_risk_reserve already inside net_edge.  Charging
        # the reserve a second time needs net_edge >= ~5c, unreachable at
        # 92-98c (gross caps at 8c minus the reserve stack) — the double
        # charge would silently disable the lane.  The lane floor is the
        # honest bound; model_edge_floor still requires raw gap >= 4c.
        try:
            from merid.prediction import directional_regime as _dr_tail
            required_cents = float(
                _dr_tail._pinned_fav_min_ev_cents_at_tte(tte)
            )
        except Exception:
            required_cents = 200.0
    # 2026-12-03: ev_probe lane — same single-charge rule.  Probe candidates
    # are admitted against the probe's own signed floor with reserves already
    # inside net_edge; the generic path was subtracting model_risk_reserve a
    # second time (driving lcb negative on admitted candidates) while the
    # required floor fell through to a zero default because no lane
    # substitution existed — the gate was both mis-floored and double-charging
    # for exactly the probe cohort.  The stamped probe floor is the honest
    # bound; detection via the floor stamp the admission override writes.
    #
    # 2026-12-14: lane-specific floors (pinned_fav, settlement_convergence)
    # must take precedence over the generic probe floor.  The probe floor
    # stamp is written during the evidence-admission pass before the lane
    # ownership is decided; when a specific lane later claims the selection,
    # the probe stamp lingers in the indicators.  Without this guard the
    # probe floor (e.g. 0.5c) silently overwrites the lane floor (e.g. -12c
    # for pf maker mode), making the tail LCB gate far stricter than the
    # lane's own admission bound — a contradiction that blocks every
    # lane-admitted entry.
    _probe_floor_c = (decision.indicators or {}).get(
        f"{sel}_ev_probe_floor_cents"
    )
    _is_ev_probe = (
        _probe_floor_c is not None
        and not _is_settlement_lane
        and not _is_pinned_fav
        and not _is_canary_lane
    )
    if _is_ev_probe:
        try:
            required_cents = float(_probe_floor_c)
        except (TypeError, ValueError):
            pass
    if _is_settlement_lane or _is_pinned_fav or _is_ev_probe or _is_canary_lane:
        # 2026-10-12: in-lane the probability claim is the banked-sample
        # settlement distribution — its remaining-window variance is already
        # priced into p_sel, and model_risk_reserve was already charged once
        # inside net_edge.  A second reserve subtraction double-charges the
        # same tail risk the distribution quantifies; the lane LCB is the
        # net edge itself against the same required bound.
        lcb_cents = float(breakdown.net_edge) * 100.0
    else:
        lcb_cents = (
            float(breakdown.net_edge) - float(breakdown.model_risk_reserve)
        ) * 100.0
    # 2026-10-04 (EPC): when a validated empirical cell supplied the
    # probability, the model-side risk reserve double-charges estimation
    # uncertainty the cell's walk-forward LCB already encodes.  The gate
    # then takes the better of the model LCB and the price-adjusted
    # empirical LCB (fee-net, half-sample-stable) — still bounded by the
    # required edge.
    _ind = decision.indicators or {}
    _epc_lcb_used = None
    if _ind.get(f"{sel}_epc_applied"):
        _epc_lcb = _ind.get(f"{sel}_epc_adj_lcb_cents")
        if _epc_lcb is not None and float(_epc_lcb) > lcb_cents:
            lcb_cents = float(_epc_lcb)
            _epc_lcb_used = float(_epc_lcb)
    record = {
        "gate": "tail_lcb",
        "price_cents": price_cents,
        "lcb_cents": round(lcb_cents, 3),
        "required_cents": round(required_cents, 3),
        "epc_lcb_cents": _epc_lcb_used,
        "epc_cell": _ind.get(f"{sel}_epc_cell"),
        "lcb_basis": (
            "settlement_lane_net_edge" if _is_settlement_lane
            else "pinned_fav_net_edge" if _is_pinned_fav
            else "canary_lane_net_edge" if _is_canary_lane
            else "net_edge_minus_model_risk_reserve"
        ),
        "would_enter_at_prior": True,
    }
    if lcb_cents < required_cents - 1e-9:
        _reason = (
            f"tail_lcb_gate:lcb={lcb_cents:.2f}c"
            f"<required={required_cents:.2f}c@{price_cents}c"
        )
        _log_bounded_domain_reject(decision, _reason)
        return _downgrade_live_selection(decision, _reason, record)

    record["would_enter_at_prior"] = True
    record["passed"] = True
    new_indicators = dict(decision.indicators or {})
    new_indicators["bounded_domain_gate"] = record
    return replace(decision, indicators=new_indicators)


def _log_canary_rejected(
    decision: TradeDecision,
    canary_side: str,
    canary_breakdown: EdgeBreakdown,
    ev_result: Any,
    reason: str,
) -> TradeDecision:
    """Return the decision with a structured canary rejection record."""
    new_indicators = dict(decision.indicators or {})
    new_indicators["cheap_tail_canary"] = {
        "eligible_side": canary_side,
        "eligible_price_cents": _dollar_price_to_decimal_cents(canary_breakdown.executable_entry_price),
        "gross_edge": round(float(canary_breakdown.gross_edge), 4),
        "net_edge": round(float(canary_breakdown.net_edge), 4),
        "ev_gate_allowed": False,
        "ev_gate_result": ev_result.to_dict() if hasattr(ev_result, "to_dict") else ev_result,
        "reason": reason,
    }
    return replace(decision, indicators=new_indicators)


def _downgrade_to_canary_no_trade(decision: TradeDecision, reason: str) -> TradeDecision:
    """Downgrade a selected core decision to no-trade because the canary lane rejected it."""
    new_indicators = dict(decision.indicators or {})
    new_indicators["cheap_tail_canary"] = {
        "eligible_side": decision.selected_outcome,
        "eligible_price_cents": (
            _dollar_price_to_decimal_cents(decision.edge_breakdown.executable_entry_price)
            if decision.edge_breakdown else None
        ),
        "gross_edge": (
            round(float(decision.edge_breakdown.gross_edge), 4)
            if decision.edge_breakdown else None
        ),
        "net_edge": (
            round(float(decision.edge_breakdown.net_edge), 4)
            if decision.edge_breakdown else None
        ),
        "ev_gate_allowed": False,
        "reason": reason,
    }
    return replace(
        decision,
        selected_outcome=None,
        selected_action=None,
        selected_outcome_price=None,
        p_selected=None,
        p_opposite=None,
        gross_edge=None,
        net_edge=None,
        edge_breakdown=None,
        approved_size_cc=Decimal("0"),
        no_trade_reason=f"cheap_tail_canary:{reason}",
        ev_gate_allowed=False,
        ev_gate_result=None,
        indicators=new_indicators,
    )


def _canary_breakdown_passes(breakdown: EdgeBreakdown, side: str) -> bool:
    """Check a single side's edge breakdown against canary thresholds."""
    if side not in MERID_CHEAP_TAIL_CANARY_ALLOWED_SIDES:
        return False
    price_cents = _dollar_price_to_decimal_cents(breakdown.executable_entry_price)
    if price_cents < MERID_CHEAP_TAIL_CANARY_MIN_PRICE_CENTS:
        return False
    if price_cents > MERID_CHEAP_TAIL_CANARY_MAX_PRICE_CENTS:
        return False
    gross_edge = float(breakdown.gross_edge)
    if gross_edge < (MERID_CHEAP_TAIL_CANARY_MIN_PROB_GAP_PCT / 100.0) - 1e-9:
        return False
    net_edge = float(breakdown.net_edge)
    if net_edge < (MERID_CHEAP_TAIL_CANARY_MIN_NET_EDGE_PCT / 100.0) - 1e-9:
        return False
    return True


def _apply_cheap_tail_canary_lane(
    decision: TradeDecision,
    quote_age_ms: Optional[int],
) -> TradeDecision:
    """Bounded cheap-tail canary overlay for 20-34c held-side contracts.

    This lane is separate from the core 35c+ policy.  It does not lower the
    global held-price floor or the π* premium.  It is the *only* authorized
    entry path for 20-34c held-side contracts.  If the core lane has selected
    a cheap-tail contract that fails the canary thresholds, this overlay
    downgrades it to no-trade.

    Defaults are fail-closed: disabled, YES-only, one contract, ETH-only,
    post-only/maker, strict net edge and probability-gap requirements.
    """
    from merid.risk.executable_cost_ev_gate import (
        evaluate_executable_cost_ev,
        EVInput,
    )
    if not MERID_CHEAP_TAIL_CANARY_ENABLED:
        return decision
    if decision.data_state != "healthy":
        return decision
    if decision.regime_label == "unknown" or float(decision.regime_probability) < float(MIN_REGIME_POSTERIOR):
        return decision
    if not decision.confidence_valid:
        return decision
    if decision.seconds_to_expiry is None:
        return decision
    tte = float(decision.seconds_to_expiry)
    if tte < MERID_CHEAP_TAIL_CANARY_MIN_TTE_S or tte > MERID_CHEAP_TAIL_CANARY_MAX_TTE_S:
        return decision
    if _canary_daily_count(decision.asset) >= MERID_CHEAP_TAIL_CANARY_MAX_DAILY:
        return decision

    # Asset scope guard: the canary is restricted to an explicit allow-list
    # (ETH-only by default) so the experiment is narrow and auditable.
    if decision.asset.upper() not in MERID_CHEAP_TAIL_CANARY_ALLOWED_ASSETS:
        logger.info(
            "[CHEAP-TAIL-CANARY] asset=%s not in allowed canary asset list %s",
            decision.asset, MERID_CHEAP_TAIL_CANARY_ALLOWED_ASSETS,
        )
        # If the core lane selected a non-allowed-asset cheap-tail contract,
        # downgrade it.  Non-cheap-tail core selections are untouched.
        if (
            decision.selected_outcome is not None
            and decision.edge_breakdown is not None
        ):
            price_cents = _dollar_price_to_decimal_cents(decision.edge_breakdown.executable_entry_price)
            if MERID_CHEAP_TAIL_CANARY_MIN_PRICE_CENTS <= price_cents <= MERID_CHEAP_TAIL_CANARY_MAX_PRICE_CENTS:
                return _downgrade_to_canary_no_trade(decision, "canary_asset_not_allowed")
        return decision

    # If the core lane has already selected a side, treat the canary as the
    # final authority for the 20-34c band.  A core selection in that band must
    # survive the canary thresholds; otherwise it is downgraded.
    if decision.selected_outcome is not None and decision.edge_breakdown is not None:
        price_cents = _dollar_price_to_decimal_cents(decision.edge_breakdown.executable_entry_price)
        if price_cents < MERID_CHEAP_TAIL_CANARY_MIN_PRICE_CENTS:
            return decision
        if price_cents > MERID_CHEAP_TAIL_CANARY_MAX_PRICE_CENTS:
            return decision
        if not _canary_breakdown_passes(decision.edge_breakdown, decision.selected_outcome):
            return _downgrade_to_canary_no_trade(decision, "canary_thresholds_not_met")
        # Core selected a canary-eligible side; keep the same side but force
        # one contract and canary labeling after EV-gate confirmation.
        canary_side = decision.selected_outcome
        canary_breakdown = decision.edge_breakdown
    else:
        # Core rejected; look for a canary-eligible side from the side
        # breakdowns.  We no longer require a tail-calibration artifact to be
        # present; the canary's stricter EV/gap gates and one-contract sizing
        # are the compensating controls when calibration is missing.
        canary_side = None
        canary_breakdown = None
        for side, breakdown in (
            ("yes", decision.yes_edge_breakdown),
            ("no", decision.no_edge_breakdown),
        ):
            if breakdown is None:
                continue
            if not _canary_breakdown_passes(breakdown, side):
                continue
            if canary_breakdown is None or float(breakdown.net_edge) > float(canary_breakdown.net_edge):
                canary_side = side
                canary_breakdown = breakdown

    if canary_side is None or canary_breakdown is None:
        return decision

    # Re-evaluate the executable-cost EV gate with canary-specific thresholds.
    entry_fee = Decimal(str(canary_breakdown.entry_fee))
    exit_cost = Decimal(str(canary_breakdown.exit_cost_reserve))
    uncertainty_reserve = Decimal(str(canary_breakdown.model_risk_reserve))
    adverse_selection_reserve = Decimal(str(decision.adverse_selection_reserve or "0"))

    ev_input = EVInput(
        p_model=Decimal(str(canary_breakdown.p_selected)),
        p_exec=Decimal(str(canary_breakdown.executable_entry_price)),
        qty_cc=100,
        entry_fee_per_contract=entry_fee,
        expected_exit_cost_per_contract=exit_cost,
        adverse_selection_reserve_per_contract=adverse_selection_reserve,
        uncertainty_reserve_per_contract=uncertainty_reserve,
        quote_age_ms=quote_age_ms,
        ticker=decision.ticker,
        decision_id=decision.decision_id,
        min_dollar_ev=Decimal(str(MERID_CHEAP_TAIL_CANARY_MIN_NET_EDGE_PCT / 100.0)),
        min_ev_to_tail_ratio=Decimal(str(MERID_CHEAP_TAIL_CANARY_MIN_EV_TO_TAIL_RATIO)),
    )
    ev_result = evaluate_executable_cost_ev(ev_input)
    if not ev_result.allowed:
        return _log_canary_rejected(decision, canary_side, canary_breakdown, ev_result, "canary_ev_gate_rejected")

    if not _fe.side_effects_suppressed():
        _increment_canary_daily_count(decision.asset)
    logger.info(
        "[CHEAP-TAIL-CANARY-SELECTED] asset=%s ticker=%s side=%s "
        "price_cents=%d p_selected=%.3f gross_edge=%.4f net_edge=%.4f "
        "decision_id=%s daily_count=%d",
        decision.asset,
        decision.ticker,
        canary_side,
        _dollar_price_to_decimal_cents(canary_breakdown.executable_entry_price),
        canary_breakdown.p_selected,
        canary_breakdown.gross_edge,
        canary_breakdown.net_edge,
        decision.decision_id,
        _canary_daily_count(decision.asset),
    )

    new_indicators = dict(decision.indicators or {})
    new_indicators["decision_lane"] = "cheap_tail_canary"
    new_indicators["cheap_tail_canary"] = {
        "eligible_side": canary_side,
        "eligible_price_cents": _dollar_price_to_decimal_cents(canary_breakdown.executable_entry_price),
        "gross_edge": round(float(canary_breakdown.gross_edge), 4),
        "net_edge": round(float(canary_breakdown.net_edge), 4),
        "min_net_edge_pct": MERID_CHEAP_TAIL_CANARY_MIN_NET_EDGE_PCT,
        "min_prob_gap_pct": MERID_CHEAP_TAIL_CANARY_MIN_PROB_GAP_PCT,
        "ev_gate_allowed": True,
        "ev_gate_result": ev_result.to_dict(),
    }

    return replace(
        decision,
        selected_outcome=canary_side,
        selected_action="buy",
        selected_outcome_price=Decimal(str(canary_breakdown.executable_entry_price)),
        p_selected=Decimal(str(canary_breakdown.p_selected)),
        p_opposite=Decimal(str(canary_breakdown.p_opposite)),
        gross_edge=Decimal(str(canary_breakdown.gross_edge)),
        net_edge=Decimal(str(canary_breakdown.net_edge)),
        edge_breakdown=canary_breakdown,
        approved_size_cc=Decimal("100"),
        no_trade_reason=None,
        ev_gate_allowed=True,
        ev_gate_result=ev_result.to_dict(),
        indicators=new_indicators,
    )


def _parse_pi_star_tiers() -> List[Tuple[int, int]]:
    tiers: List[Tuple[int, int]] = []
    for part in MERID_PI_STAR_TIERS_CENTS.split(","):
        if not part:
            continue
        price, premium = part.split(":")
        tiers.append((int(price), int(premium)))
    tiers.sort(key=lambda x: x[0])
    return tiers

def _pi_star_risk_premium(held_price_cents: int) -> int:
    if not MERID_PI_STAR_TIERED:
        return MERID_PI_STAR_FLAT_PREMIUM_CENTS
    tiers = _parse_pi_star_tiers()
    premium = 0
    for price_threshold, tier_premium in tiers:
        if held_price_cents >= price_threshold:
            premium = tier_premium
    return premium


def _dual_tail_shrinkage_weight(raw_probability: float) -> float:
    """Return a continuous provisional-NO calibration weight in [0, 1]."""
    width = max(1e-9, MERID_TAIL_CALIBRATION_NO_DUAL_TRANSITION)
    lower = MERID_TAIL_CALIBRATION_NO_DUAL_RAW_FLOOR - width
    upper = MERID_TAIL_CALIBRATION_NO_DUAL_RAW_FLOOR + width
    if raw_probability <= lower:
        return 1.0
    if raw_probability >= upper:
        return 0.0
    normalized = (upper - raw_probability) / (upper - lower)
    # Smoothstep avoids a slope discontinuity at either transition boundary.
    return normalized * normalized * (3.0 - 2.0 * normalized)

# Allowed data-state and regime-label values.
# `unknown` is a data-quality state; it must never be an economic regime.
ALLOWED_DATA_STATES = frozenset({"warming_up", "healthy", "stale", "degraded", "invalid"})
ALLOWED_REGIME_LABELS = frozenset({
    "unknown",
    "low_vol", "normal", "high_vol", "trend_up", "trend_down", "transition",
    "both_sides", "one_sided_yes", "one_sided_no", "no_liquidity",
})


@dataclass(frozen=True)
class EdgeBreakdown:
    """Explicit, side-aware EV decomposition for a single candidate side.

    Every field is in fractional units (0.0-1.0) so that:

        gross_edge = p_selected - executable_entry_price
        net_edge   = gross_edge - entry_fee - exit_cost_reserve
                     - model_risk_reserve - adverse_selection_reserve
                     - policy_giveback_reserve
                     - implementation_shortfall_reserve

    No hidden constants are permitted.  If a cost cannot be explained, the
    decision must be ``no_trade``.
    """
    p_yes: float
    p_no: float
    selected_side: Literal["yes", "no"]
    p_selected: float
    p_opposite: float
    executable_entry_price: float
    entry_fee: float
    exit_cost_reserve: float
    model_risk_reserve: float
    gross_edge: float
    net_edge: float
    adverse_selection_reserve: float = 0.0
    # 2026-10-15 (FIX 11): measured policy give-back.  gross_edge prices a
    # {0,100} settlement but the armed exit policy pays {0,TP,100} — profit
    # exits leave a measured ~4-9c on the table (exit_markouts.jsonl, 60s).
    # The reserve is p_trigger * E[giveback | trigger]; see
    # merid/prediction/exit_giveback.py.
    policy_giveback_reserve: float = 0.0
    # 2026-10-15 (FIX 13): measured implementation shortfall — the realized
    # gap between the executable price this EV assumed and the price the
    # exchange actually filled at (live_entry_evidence.implementation_
    # shortfall, per asset x side x price-basis).  Positive-only.
    implementation_shortfall_reserve: float = 0.0
    # 2026-10-16: signed claim-vs-realized correction measured per
    # asset x side x entry-source cohort (live_entry_evidence.edge_bias).
    # Positive = the cohort historically over-claims (extra reserve);
    # negative = measured under-claim (bounded rebate into net edge so the
    # argmax stops ranking it below over-claiming siblings).
    edge_bias_correction: float = 0.0
    # 2026-12-02: mid-window dead-zone reserve.  The settled round-trip
    # cohort (Nov28-Dec2) shows entries at TTE ~120-600s are net-negative
    # while <120s (settlement-bank tailwind) and >600s are positive.  The
    # charge is market-level reversal risk applied to both sides so thin-
    # edge mid-window candidates fail their lane floors, not only the
    # generic edge bound.
    tte_deadzone_reserve: float = 0.0


@dataclass(frozen=True)
class EntryCostStack:
    """Single probability-space acceptance hurdle for one executable side.

    Canonical contract (settlement-horizon EV):

        net_edge = p_selected - executable_price
                   - venue_fee - spread_slippage - model_uncertainty
                   - adverse_selection
        pi_star  = executable_price + all costs + required_net_edge
                   = break-even probability + required margin
        p_selected - pi_star == net_edge - required_net_edge   (identity)

    ``adverse_selection_prob`` is the resting-fill pick-off reserve; it is
    part of ``pi_star`` so the identity above holds exactly (previously the
    stack silently omitted it, making ``pi_star_identity_difference``
    equal the adverse-selection reserve by construction).
    """

    executable_price_prob: float
    venue_fee_prob: float
    spread_slippage_prob: float
    model_uncertainty_prob: float
    required_net_edge_prob: float
    adverse_selection_prob: float = 0.0
    # 2026-10-15 (FIX 11): measured policy give-back (trigger prob x
    # per-trigger exit give-back).  Part of pi_star so the
    # p_selected - pi_star == net_edge - required_net_edge identity holds.
    policy_giveback_prob: float = 0.0
    # 2026-10-15 (FIX 13): measured implementation shortfall reserve.
    implementation_shortfall_prob: float = 0.0
    # 2026-10-16: signed edge-bias correction (positive = measured
    # over-claim charge, negative = measured under-claim rebate).  Part of
    # pi_star so the p_selected - pi_star == net_edge - required identity
    # holds in both directions.
    edge_bias_prob: float = 0.0

    @property
    def pi_star(self) -> float:
        return (
            self.executable_price_prob
            + self.venue_fee_prob
            + self.spread_slippage_prob
            + self.model_uncertainty_prob
            + self.adverse_selection_prob
            + self.policy_giveback_prob
            + self.implementation_shortfall_prob
            + self.edge_bias_prob
            + self.required_net_edge_prob
        )

    def net_edge_before_required(self, p_selected: float) -> float:
        return p_selected - (
            self.executable_price_prob
            + self.venue_fee_prob
            + self.spread_slippage_prob
            + self.model_uncertainty_prob
            + self.adverse_selection_prob
            + self.policy_giveback_prob
            + self.implementation_shortfall_prob
            + self.edge_bias_prob
        )

    def net_edge_after_required(self, p_selected: float) -> float:
        return p_selected - self.pi_star


@dataclass(frozen=True)
class ConfidenceResult:
    """Confidence must carry provenance and a validity flag.

    A confidence value without an uncertainty engine is not a valid trading
    input.  Invalid confidence always blocks entry.  Component penalties are
    the additive uncertainty terms that produced ``value``.
    """
    value: Optional[float]
    valid: bool
    source: str
    reasons: List[str] = field(default_factory=list)
    data_penalty: float = 0.0
    book_penalty: float = 0.0
    model_penalty: float = 0.0
    regime_penalty: float = 0.0


@dataclass(frozen=True)
class TradeDecision:
    """Immutable per-asset trade decision produced by the hybrid engine.

    Required fields
    ---------------
    If any required field is missing, non-finite, or logically inconsistent,
    the decision is ``no_trade`` and downstream must not emit an order.
    """
    run_id: str
    decision_id: str
    ticker: str
    asset: str
    timestamp_utc: datetime

    # Probability (raw -> calibrated) with explicit side semantics
    p_yes_raw: Decimal
    p_yes_calibrated: Decimal
    p_yes_uncertainty: Decimal
    p_no_calibrated: Decimal
    p_selected: Optional[Decimal] = None
    p_opposite: Optional[Decimal] = None

    # Evidence
    indicators: Dict[str, Any] = field(default_factory=dict)
    regime: str = "unknown"
    data_quality: str = "unknown"
    data_state: str = "unknown"
    regime_label: str = "unknown"
    regime_probability: Decimal = Decimal("0")
    regime_warmup_samples: int = 0
    seconds_to_expiry: Decimal = Decimal("0")
    settlement_reference: str = "unknown"

    # Executable economics (depth-weighted)
    yes_entry_vwap: Decimal = Decimal("0")
    no_entry_vwap: Decimal = Decimal("0")
    yes_depth_cc: Decimal = Decimal("0")
    no_depth_cc: Decimal = Decimal("0")
    fee_yes: Decimal = Decimal("0")
    fee_no: Decimal = Decimal("0")
    expected_exit_cost_yes: Decimal = Decimal("0")
    expected_exit_cost_no: Decimal = Decimal("0")

    # Upstream signal / vote provenance
    yes_score: Optional[Decimal] = None
    no_score: Optional[Decimal] = None
    yes_vote_count: int = 0
    no_vote_count: int = 0
    selected_side_pre_edge: Optional[Literal["yes", "no"]] = None
    selection_reason: str = "unknown"

    # Per-side edge / cost / reserve decomposition
    gross_edge_yes: Optional[Decimal] = None
    gross_edge_no: Optional[Decimal] = None
    net_edge_yes: Decimal = Decimal("0")
    net_edge_no: Decimal = Decimal("0")
    yes_net_edge: Decimal = Decimal("0")
    no_net_edge: Decimal = Decimal("0")
    best_side: Optional[Literal["yes", "no"]] = None
    best_net_edge: Optional[Decimal] = None
    edge_threshold: Decimal = Decimal("0")
    entry_fee_yes: Decimal = Decimal("0")
    entry_fee_no: Decimal = Decimal("0")
    exit_cost_reserve_yes: Decimal = Decimal("0")
    exit_cost_reserve_no: Decimal = Decimal("0")
    model_risk_reserve_yes: Decimal = Decimal("0")
    model_risk_reserve_no: Decimal = Decimal("0")
    selected_outcome: Optional[Literal["yes", "no"]] = None
    selected_action: Optional[Literal["buy"]] = None
    selected_outcome_price: Optional[Decimal] = None
    gross_edge: Optional[Decimal] = None
    net_edge: Optional[Decimal] = None
    no_trade_reason: Optional[str] = None

    # Explicit edge and confidence provenance
    edge_breakdown: Optional[EdgeBreakdown] = None
    yes_edge_breakdown: Optional[EdgeBreakdown] = None
    no_edge_breakdown: Optional[EdgeBreakdown] = None
    confidence: Optional[Decimal] = None
    confidence_valid: bool = False
    confidence_source: str = "missing"
    confidence_reasons: List[str] = field(default_factory=list)
    confidence_data_penalty: Optional[Decimal] = None
    confidence_book_penalty: Optional[Decimal] = None
    confidence_model_penalty: Optional[Decimal] = None
    confidence_regime_penalty: Optional[Decimal] = None
    model_risk_reserve: Decimal = Decimal("0")
    min_required_edge: Decimal = Decimal("0")
    approved_size_cc: Decimal = Decimal("0")
    policy_version: str = "trade_decision_v2"

    # 2026-08-29: Executable-cost EV gate state.
    # The EV gate is the final entry authority; these fields carry its economics
    # and its allow/reject outcome for audit and ledger provenance.
    adverse_selection_reserve: Decimal = Decimal("0")
    uncertainty_reserve: Decimal = Decimal("0")
    ev_gate_allowed: bool = False
    ev_gate_result: Optional[Dict[str, Any]] = None

    # 2026-08-29: Hash of the resolved live config that authorized this decision.
    config_hash: Optional[str] = None
    build_sha: Optional[str] = None

    @property
    def side(self) -> Optional[Literal["yes", "no"]]:
        """Alias for the selected (consumed) side used by downstream paths."""
        return self.selected_outcome

    @property
    def evaluated_side(self) -> Optional[Literal["yes", "no"]]:
        """Alias for the dual-side evaluator's unconstrained best side."""
        return self.best_side

    def __post_init__(self) -> None:
        if not (Decimal("0") <= self.p_yes_raw <= Decimal("1")):
            raise ValueError(f"p_yes_raw out of [0,1]: {self.p_yes_raw}")
        if not (Decimal("0") <= self.p_yes_calibrated <= Decimal("1")):
            raise ValueError(f"p_yes_calibrated out of [0,1]: {self.p_yes_calibrated}")
        if not (Decimal("0") <= self.p_yes_uncertainty <= Decimal("1")):
            raise ValueError(f"p_yes_uncertainty out of [0,1]: {self.p_yes_uncertainty}")
        if not (Decimal("0") <= self.p_no_calibrated <= Decimal("1")):
            raise ValueError(f"p_no_calibrated out of [0,1]: {self.p_no_calibrated}")
        if self.selected_outcome is not None and self.selected_action is None:
            raise ValueError("selected_action required when selected_outcome is set")
        if self.selected_outcome is None and self.selected_action is not None:
            raise ValueError("selected_outcome required when selected_action is set")
        if self.selected_outcome is not None and self.no_trade_reason is not None:
            raise ValueError("no_trade_reason must be None when a side is selected")

        # Data-state and regime are data-quality gates; they cannot co-exist with a trade.
        if self.data_state not in ALLOWED_DATA_STATES:
            raise ValueError(f"data_state not in {ALLOWED_DATA_STATES}: {self.data_state}")
        if self.data_state != "healthy" and self.selected_outcome is not None:
            raise ValueError(f"data_state={self.data_state} cannot produce selected_outcome")
        if self.regime_label not in ALLOWED_REGIME_LABELS:
            raise ValueError(f"regime_label not in {ALLOWED_REGIME_LABELS}: {self.regime_label}")
        if self.regime_label == "unknown" and self.selected_outcome is not None:
            raise ValueError("regime_label=unknown cannot produce selected_outcome")

        # Score finiteness
        for score in (self.yes_score, self.no_score):
            if score is not None and not score.is_finite():
                raise ValueError(f"non-finite score: {score}")
        for edge in (self.yes_net_edge, self.no_net_edge, self.best_net_edge or Decimal("0"), self.net_edge or Decimal("0")):
            if edge is not None and not edge.is_finite():
                raise ValueError(f"non-finite edge: {edge}")


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _data_quality_to_data_state(data_quality: str) -> str:
    """Map legacy data_quality string to data_state."""
    dq = (data_quality or "unknown").strip().lower()
    if dq in ("good", "live", "healthy"):
        return "healthy"
    if dq in ("stale", "degraded"):
        return dq
    if dq == "bad":
        return "degraded"
    return "invalid"


def _regime_to_regime_label(regime: str) -> str:
    """Coerce a raw regime string to an allowed regime_label."""
    rl = (regime or "unknown").strip().lower()
    if rl in ALLOWED_REGIME_LABELS:
        return rl
    if rl == "insufficient_data":
        return "no_liquidity"
    if rl in ("calm", "elevated", "violent"):
        return rl  # volatility regime labels are intentionally allowed
    return "unknown"


def _resolve_data_state(
    *,
    data_state: Optional[str],
    data_quality: str,
) -> str:
    if data_state is not None:
        return data_state
    return _data_quality_to_data_state(data_quality)


def _resolve_regime_label(
    *,
    regime_label: Optional[str],
    regime: str,
) -> str:
    if regime_label is not None:
        return regime_label
    return _regime_to_regime_label(regime)


def _resolve_regime_probability(
    *,
    regime_probability: Optional[float],
    regime_label: str,
) -> Decimal:
    if regime_probability is not None:
        return Decimal(str(regime_probability))
    if regime_label == "unknown":
        return Decimal("0")
    return Decimal("1")


def compute_edge(
    p_yes: float,
    selected_side: Literal["yes", "no"],
    entry_price: float,
    entry_fee: float,
    exit_cost_reserve: float,
    model_risk_reserve: float,
    adverse_selection_reserve: float = 0.0,
    policy_giveback_reserve: float = 0.0,
    implementation_shortfall_reserve: float = 0.0,
    edge_bias_correction: float = 0.0,
    tte_deadzone_reserve: float = 0.0,
) -> EdgeBreakdown:
    """Compute a fully explained net edge for one side.

    ``p_yes`` is the model probability of YES.  The selected side's probability
    is derived from it so that ``p_yes + p_no == 1`` is invariant.

    ``adverse_selection_reserve`` is an explicit haircut for resting (maker)
    fills: a queue-priced order executes preferentially when the market moves
    through its price, so the conditional fill is worth less than the quoted
    edge.  Zero by default — only the maker-bid lane carries it.
    """
    if not (0.0 <= p_yes <= 1.0):
        raise ValueError(f"p_yes must be in [0,1]: {p_yes}")
    if selected_side not in ("yes", "no"):
        raise ValueError(f"selected_side must be 'yes' or 'no': {selected_side}")
    if not (0.0 <= entry_price <= 1.0):
        raise ValueError(f"entry_price must be in [0,1]: {entry_price}")

    p_no = 1.0 - p_yes
    p_selected = p_yes if selected_side == "yes" else p_no
    p_opposite = p_no if selected_side == "yes" else p_yes
    gross_edge = p_selected - entry_price
    net_edge = (
        gross_edge
        - entry_fee
        - exit_cost_reserve
        - model_risk_reserve
        - adverse_selection_reserve
        - policy_giveback_reserve
        - implementation_shortfall_reserve
        - edge_bias_correction
        - tte_deadzone_reserve
    )

    return EdgeBreakdown(
        p_yes=p_yes,
        p_no=p_no,
        selected_side=selected_side,
        p_selected=p_selected,
        p_opposite=p_opposite,
        executable_entry_price=entry_price,
        entry_fee=entry_fee,
        exit_cost_reserve=exit_cost_reserve,
        model_risk_reserve=model_risk_reserve,
        gross_edge=gross_edge,
        net_edge=net_edge,
        adverse_selection_reserve=adverse_selection_reserve,
        policy_giveback_reserve=policy_giveback_reserve,
        implementation_shortfall_reserve=implementation_shortfall_reserve,
        edge_bias_correction=edge_bias_correction,
        tte_deadzone_reserve=tte_deadzone_reserve,
    )


def entry_cost_stack_from_breakdown(
    breakdown: EdgeBreakdown,
    required_net_edge: float,
) -> EntryCostStack:
    """Translate an edge breakdown into the canonical probability hurdle."""
    return EntryCostStack(
        executable_price_prob=breakdown.executable_entry_price,
        venue_fee_prob=breakdown.entry_fee,
        spread_slippage_prob=breakdown.exit_cost_reserve,
        model_uncertainty_prob=breakdown.model_risk_reserve,
        required_net_edge_prob=required_net_edge,
        adverse_selection_prob=breakdown.adverse_selection_reserve,
        policy_giveback_prob=breakdown.policy_giveback_reserve,
        implementation_shortfall_prob=breakdown.implementation_shortfall_reserve,
        edge_bias_prob=breakdown.edge_bias_correction,
    )


def _expected_exit_cost(
    entry_price_frac: float,
    fee_frac: float,
    settlement_lane: bool,
) -> Tuple[float, str, float]:
    """Policy-aware expected liquidation cost — see MERID_EXPECTED_EXIT_*.

    Returns ``(expected_cost, exit_policy_class, trigger_prob)`` in
    probability-fraction units.  ``hold_to_settlement`` (settlement lane or
    exits disabled) reserves nothing; ``legacy_full_taker_reserve`` is the
    pre-2026-10-05 unconditional fee; ``expected_ev_gated`` charges
    ``p_trigger * fee`` where p_trigger is higher for tail-priced entries
    that can realistically print the hard-profit-lock bid in-window.
    """
    if settlement_lane or MERID_DISABLE_EXIT_POLICY:
        return 0.0, "hold_to_settlement", 0.0
    # 2026-12-14: When loss stops and loss exits are disabled by policy
    # (MERID_DISABLE_LOSS_STOPS=1, MERID_LOSS_EXITS_ENABLED=0), positions ride
    # to settlement where Kalshi charges no liquidation spread or exit fee.
    # Charging an exit taker reserve understates hold-to-settlement EV.
    if (
        os.environ.get("MERID_DISABLE_LOSS_STOPS", "0").strip().lower() in ("1", "true", "yes")
        and os.environ.get("MERID_LOSS_EXITS_ENABLED", "1").strip().lower() in ("0", "false", "no")
    ):
        return 0.0, "hold_to_settlement", 0.0
    if not MERID_EXPECTED_EXIT_COST:
        return float(fee_frac), "legacy_full_taker_reserve", 1.0
    tail = float(entry_price_frac) * 100.0 >= MERID_EXPECTED_EXIT_LOCK_PROXIMITY_CENTS
    p = MERID_EXPECTED_EXIT_PROB_TAIL if tail else MERID_EXPECTED_EXIT_PROB
    p = min(1.0, max(0.0, float(p)))
    return float(fee_frac) * p, "expected_ev_gated", p


def _compute_model_risk_reserve(
    model_uncertainty: float,
    data_quality: str,
    regime: str,
    seconds_to_expiry: float,
    settlement_lane: bool = False,
) -> float:
    """Observable uncertainty reserve used in the edge calculation."""
    # 2026-11-29: allow explicit operator override via MERID_MODEL_RISK_RESERVE_CENTS
    # (in cents, e.g. 2.0 = 0.02) or MERID_MODEL_UNCERTAINTY (fractional, e.g. 0.02)
    _env_cents = os.environ.get("MERID_MODEL_RISK_RESERVE_CENTS")
    if _env_cents is not None:
        try:
            model_uncertainty = max(0.0, float(_env_cents) / 100.0)
        except ValueError:
            pass
    else:
        _env_frac = os.environ.get("MERID_MODEL_UNCERTAINTY")
        if _env_frac is not None:
            try:
                model_uncertainty = max(0.0, float(_env_frac))
            except ValueError:
                pass
    reserve = max(0.0, min(1.0, model_uncertainty))
    if data_quality in ("stale", "bad", "unknown"):
        reserve = min(1.0, reserve + 0.15)
    # The flat +0.20 near-expiry bump prices the contract as if the terminal
    # tick settles it.  In the settlement-convergence lane the distribution's
    # own std already encodes the unrealized fraction, so the bump would
    # double-count the same uncertainty.
    if seconds_to_expiry < 60.0 and not settlement_lane:
        reserve = min(1.0, reserve + 0.20)
    if regime in ("unknown", "insufficient_data"):
        reserve = min(1.0, reserve + 0.05)
    return reserve


def _compute_confidence(
    data_quality: str,
    regime: str,
    settlement_reference: str,
    seconds_to_expiry: float,
    yes_bid_cents: float,
    yes_ask_cents: float,
    no_bid_cents: float,
    no_ask_cents: float,
    yes_depth_cc: float,
    no_depth_cc: float,
    model_uncertainty: float,
    *,
    rti_age_ms: Optional[int] = None,
    quote_age_ms: Optional[int] = None,
    rti_book_skew_ms: Optional[int] = None,
    book_sequence_confirmed: Optional[bool] = None,
    book_initialized: Optional[bool] = None,
    cfb_execution_eligible: Optional[bool] = None,
    rti_execution_max_age_ms: Optional[int] = None,
    book_execution_max_age_ms: Optional[int] = None,
    rti_book_skew_max_ms: Optional[int] = None,
    settlement_lane: bool = False,
    entry_price_basis: str = "ask",
) -> ConfidenceResult:
    """Derive confidence from observable uncertainty sources.

    Confidence is not a magic number.  It is produced only when every trust
    input is present and within bounds.  Missing or degraded inputs produce
    ``valid=False`` and block entry.

    2026-10-02: ``entry_price_basis="bid"`` demotes the >5c-spread hard
    blocks to non-blocking.  A resting post-only order captures the spread
    instead of paying it; its fill-time pickoff cost is charged explicitly
    through the adverse-selection reserve in net edge and the EV gate.
    """
    # 2026-12-19 (plumbing repair): the freshness thresholds default to the
    # resolved live config, not to hardcoded constants.  Production .env
    # widened MERID_BOOK_EXECUTION_MAX_AGE_MS=5000 / MERID_RTI_BOOK_SKEW_MS=
    # 5000 / MERID_RTI_EXECUTION_MAX_AGE_MS=3000, but this gate's thresholds
    # existed only as hardcoded parameter defaults that no caller passed —
    # the operator-directed widening was silently a no-op here while every
    # other consumer (validate_trade_snapshot, the EV gate) honored it.
    # Measured consequence: book_age_ms in production decision snapshots
    # runs p50=601ms p90=1269ms max~4.3s (the REST-poll cadence floor), so
    # the hardcoded 1000ms line exposed 17.7% of all evaluations to
    # orderbook_stale in perfectly healthy flow.
    if (
        rti_execution_max_age_ms is None
        or book_execution_max_age_ms is None
        or rti_book_skew_max_ms is None
    ):
        try:
            from merid.config.live_config import get_resolved_live_config
            _live_cfg = get_resolved_live_config(allow_unresolved=True)
        except Exception:
            _live_cfg = None
        if rti_execution_max_age_ms is None:
            rti_execution_max_age_ms = int(
                getattr(_live_cfg, "rti_execution_max_age_ms", None) or 2000
            )
        if book_execution_max_age_ms is None:
            book_execution_max_age_ms = int(
                getattr(_live_cfg, "book_execution_max_age_ms", None) or 1000
            )
        if rti_book_skew_max_ms is None:
            rti_book_skew_max_ms = int(
                getattr(_live_cfg, "rti_book_skew_ms", None) or 1500
            )
    reasons: List[str] = []

    if data_quality in ("stale", "bad", "unknown"):
        reasons.append(f"data_quality={data_quality}")
    if regime in ("unknown", "insufficient_data"):
        reasons.append(f"regime={regime}")
    if settlement_reference != "cfb_rti_live":
        reasons.append(f"settlement_reference={settlement_reference}")
    # ``near_expiry`` treats the contract as a terminal-tick bet; in the
    # settlement-convergence lane the probability claim comes from banked
    # settlement samples, so proximity to expiry is the feature, not a risk.
    if seconds_to_expiry < 60.0 and not settlement_lane:
        reasons.append("near_expiry")

    # 2026-09-08: P0 freshness/skew/sequence gates become confidence blockers.
    if cfb_execution_eligible is False:
        reasons.append("rti_not_execution_eligible")
    if rti_age_ms is not None and rti_age_ms > rti_execution_max_age_ms:
        reasons.append(f"rti_stale:{rti_age_ms}ms")
    if quote_age_ms is not None and quote_age_ms > book_execution_max_age_ms:
        reasons.append(f"orderbook_stale:{quote_age_ms}ms")
    if rti_age_ms is not None and quote_age_ms is not None:
        skew = abs(rti_age_ms - quote_age_ms)
        if skew > rti_book_skew_max_ms:
            reasons.append(f"rti_book_skew:{skew}ms")
    if book_initialized is False:
        reasons.append("orderbook_not_initialized")
    if book_sequence_confirmed is False:
        reasons.append("orderbook_sequence_gap")

    # Spread and depth checks: a wide spread or thin book reduces confidence.
    # Under the maker (bid) basis a wide own-side spread is the opportunity
    # being captured, not a cost — only a taker entry crosses it.
    yes_spread = yes_ask_cents - yes_bid_cents
    no_spread = no_ask_cents - no_bid_cents
    if entry_price_basis != "bid":
        if yes_bid_cents > 0 and yes_ask_cents > 0 and yes_spread > 5.0:
            reasons.append(f"yes_spread={yes_spread:.1f}c")
        if no_bid_cents > 0 and no_ask_cents > 0 and no_spread > 5.0:
            reasons.append(f"no_spread={no_spread:.1f}c")
    if yes_depth_cc < 100.0 and no_depth_cc < 100.0:
        reasons.append(
            f"no_executable_depth:yes={yes_depth_cc:.0f},no={no_depth_cc:.0f}"
        )

    if reasons:
        return ConfidenceResult(
            value=None,
            valid=False,
            source="uncertainty_engine",
            reasons=reasons,
        )

    yes_spread = max(0.0, yes_ask_cents - yes_bid_cents)
    no_spread = max(0.0, no_ask_cents - no_bid_cents)
    avg_spread = (yes_spread + no_spread) / 2.0
    spread_penalty = min(0.08, avg_spread / 50.0)

    min_depth = max(1.0, min(yes_depth_cc, no_depth_cc, 1.0))
    depth_penalty = max(0.0, 0.05 - (min_depth / 5000.0))

    time_penalty = 0.05 if (seconds_to_expiry < 120.0 and not settlement_lane) else 0.0

    # Decompose uncertainty into four explicit additive terms.
    # Data: data-quality + near-expiry time penalty.
    data_penalty = 0.0
    if data_quality in ("stale", "bad", "unknown"):
        data_penalty += 0.15
    if seconds_to_expiry < 60.0:
        data_penalty += 0.20
    data_penalty += time_penalty
    data_penalty = min(1.0, data_penalty)

    # Book: spread + depth.
    book_penalty = min(1.0, spread_penalty + depth_penalty)

    # Model: base model uncertainty.
    model_penalty = max(0.0, min(1.0, model_uncertainty))

    # Regime: unclassified or insufficient-data.
    regime_penalty = 0.05 if regime in ("unknown", "insufficient_data") else 0.0

    total_uncertainty = min(0.99, data_penalty + book_penalty + model_penalty + regime_penalty)
    value = max(0.0, min(1.0, 1.0 - total_uncertainty))
    return ConfidenceResult(
        value=value,
        valid=True,
        source="uncertainty_engine",
        data_penalty=data_penalty,
        book_penalty=book_penalty,
        model_penalty=model_penalty,
        regime_penalty=regime_penalty,
    )


# mtime-cached view of data/live_entry_evidence.json, rebuilt on each
# settlement by the decision audit ledger.  See MERID_LIVE_EVIDENCE_GATE.
# ``sha256``/``path`` fingerprint the exact artifact bytes each decision
# consumed so a mutable-file cohort can be reconstructed from durable audit
# fields rather than a later regenerated artifact.
_live_evidence_cache: Dict[str, Any] = {
    "mtime": None, "data": None, "sha256": None, "path": None,
}


def _load_live_evidence() -> Optional[Dict[str, Any]]:
    """Load the rolling entry-evidence artifact, re-reading only on mtime change.

    Hermetic-test guard: under pytest the machine-local default artifact is
    ignored so a stale local file can never change unrelated test outcomes;
    tests opt in by setting MERID_LIVE_EVIDENCE_PATH explicitly.
    """
    if "MERID_LIVE_EVIDENCE_PATH" not in os.environ and (
        "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("MERID_ENV", "").strip().lower() in ("test", "ci")
    ):
        return None
    path = os.environ.get("MERID_LIVE_EVIDENCE_PATH", "data/live_entry_evidence.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        # 2026-10-09: an absent artifact is an explicit insufficient-evidence
        # state, never a silent pass — the caller maps this sentinel to a
        # synthetic bounded-lane-only decision per side.
        return {"artifact_missing": True, "generated_at": 0.0}
    if _live_evidence_cache["mtime"] == mtime and _live_evidence_cache["data"] is not None:
        return _live_evidence_cache["data"]
    try:
        with open(path, "rb") as f:
            raw = f.read()
        data = json.loads(raw)
    except Exception:
        # Unreadable/corrupt artifact = same fail-closed missing state.
        return {"artifact_missing": True, "generated_at": 0.0}
    _live_evidence_cache["mtime"] = mtime
    _live_evidence_cache["data"] = data
    _live_evidence_cache["sha256"] = hashlib.sha256(raw).hexdigest()
    _live_evidence_cache["path"] = path
    return data


def _live_evidence_mtime() -> Optional[float]:
    try:
        return os.path.getmtime(
            os.environ.get("MERID_LIVE_EVIDENCE_PATH", "data/live_entry_evidence.json")
        )
    except OSError:
        return None


def _live_evidence_identity() -> Dict[str, Any]:
    """Fingerprint of the artifact bytes the cached view was loaded from.

    ``{"path", "mtime", "sha256"}`` — all ``None`` when nothing has been
    loaded this process.  Reporting metadata only.
    """
    return {
        "path": _live_evidence_cache.get("path"),
        "mtime": _live_evidence_cache.get("mtime"),
        "sha256": _live_evidence_cache.get("sha256"),
    }


def _clear_live_evidence_cache() -> None:
    _live_evidence_cache["mtime"] = None
    _live_evidence_cache["data"] = None
    _live_evidence_cache["sha256"] = None
    _live_evidence_cache["path"] = None


def _wilson_lower_bound(wr: float, n: int, z: float) -> float:
    """One-sided Wilson score lower bound for a binomial proportion.

    A raw win rate ``k/n`` is a point estimate; on sparse cohorts it materially
    overstates confidence.  The Wilson LCB is the conservative statistic the
    evidence gate compares against the cost floor: a cohort is only trusted to
    cover its cost basis when the *lower* credible bound on its true win rate
    still clears it.
    """
    if n <= 0:
        return 0.0
    phat = max(0.0, min(1.0, wr))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = phat + z2 / (2.0 * n)
    margin = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * n)) / n)
    return max(0.0, (center - margin) / denom)


MERID_LIVE_EVIDENCE_Z = float(
    os.environ.get("MERID_LIVE_EVIDENCE_Z", "1.645")  # one-sided ~95%
)


def _live_evidence_allows(
    evidence: Dict[str, Any],
    asset: str,
    side: str,
    entry_price_cents: int,
    fee_frac: float,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Return (allowed, detail).  Fails closed only on positive live evidence:

    - asset level: trailing settled WR for this asset+side no longer covers
      mean entry price + fee + margin (regime break across the whole cohort);
    - cell level: trailing WR in this 10c held-price bucket no longer covers
      entry price + fee + margin.

    The comparison uses the Wilson score lower bound of the win rate, not the
    point estimate, so a cohort must clear its cost floor *conservatively*.
    Missing/under-sampled cohorts defer to the caller (static floor still applies).
    """
    rec = ((evidence.get("assets") or {}).get(str(asset).upper()) or {}).get(side)
    if not isinstance(rec, dict):
        return True, None
    n = int(rec.get("n") or 0)
    if n >= MERID_LIVE_EVIDENCE_MIN_ASSET_SAMPLES:
        wr = float(rec.get("wr") or 0.0)
        wr_lcb = _wilson_lower_bound(wr, n, MERID_LIVE_EVIDENCE_Z)
        avg_entry_cents = float(rec.get("avg_entry_cents") or 0.0)
        floor = avg_entry_cents / 100.0 + fee_frac + MERID_LIVE_EVIDENCE_MARGIN
        if wr_lcb < floor:
            return False, {
                "level": "asset",
                "n": n,
                "wr": wr,
                "wr_lcb": wr_lcb,
                "avg_entry_cents": avg_entry_cents,
                "floor": floor,
            }
    bucket = str(min(int(entry_price_cents) // 10 * 10, 90))
    b = (rec.get("buckets") or {}).get(bucket)
    if isinstance(b, dict) and int(b.get("n") or 0) >= MERID_LIVE_EVIDENCE_MIN_CELL_SAMPLES:
        n_cell = int(b["n"])
        wr = float(b.get("wr") or 0.0)
        wr_lcb = _wilson_lower_bound(wr, n_cell, MERID_LIVE_EVIDENCE_Z)
        floor = entry_price_cents / 100.0 + fee_frac + MERID_LIVE_EVIDENCE_MARGIN
        if wr_lcb < floor:
            return False, {
                "level": "cell",
                "bucket": bucket,
                "n": n_cell,
                "wr": wr,
                "wr_lcb": wr_lcb,
                "floor": floor,
            }
    return True, None


def _provisional_evidence_probe(
    _d: Optional["EdgeThresholdDecomposition"],
    side: str,
    net_ev_cents: Optional[float],
    evidence_code: Optional[str],
    matching_hard_block: bool,
    indicators: Dict[str, Any],
) -> bool:
    """Demote a legacy evidence verdict to a live-monitoring label when the
    current-build provisional lane owns this region.

    A verdict produced by a *pre-change* build (any cell-aware code, the v1
    rolling win-rate block, or ``matching_hard_block``) is never by itself an
    execution veto for a current-build candidate inside the bounded
    provisional domain: it becomes ``legacy_risk_label`` + monitoring
    metadata, and the candidate proceeds when its current net EV clears the
    cell's provisional threshold and the lane has capacity.  Current-build
    operational hard blocks (stale book, negative EV, post-only construction,
    tail/timing) are enforced elsewhere and are untouched here.

    Returns True when the side's admission is rescued by this lane.
    """
    if _d is None or _d.provisional_cell_id is None:
        return False
    ok, _reason = _cbp.provisional_admission_allowed(
        cell_id=_d.provisional_cell_id,
        evidence_code=evidence_code,
        matching_hard_block=matching_hard_block,
        net_ev_cents=net_ev_cents,
        effective_required_edge_cents=_d.total * 100.0,
    )
    if not ok:
        return False
    _cbp.bump_provisional_funnel(
        "legacy_evidence_labelled", _d.provisional_cell_id
    )
    indicators[f"{side}_admission_owner"] = "current_build_provisional"
    indicators[f"{side}_admission_decision"] = "allowed"
    indicators[f"{side}_admission_reason"] = "cbp_legacy_evidence_labelled"
    indicators[f"{side}_legacy_risk_label"] = str(evidence_code or "legacy")
    indicators[f"{side}_legacy_risk_hard_block"] = bool(matching_hard_block)
    return True


def _select_best_side(
    yes_breakdown: EdgeBreakdown,
    no_breakdown: EdgeBreakdown,
    tie_epsilon: float = 1e-9,
) -> Tuple[Optional[Literal["yes", "no"]], float, str]:
    """Return (best_side, best_net_edge, selection_reason).

    Ties are explicit no-trade events to avoid hidden directional bias.
    """
    yes_edge = yes_breakdown.net_edge
    no_edge = no_breakdown.net_edge
    if abs(yes_edge - no_edge) <= tie_epsilon:
        return None, (yes_edge + no_edge) / 2.0, "directional_tie"
    if yes_edge > no_edge:
        return "yes", yes_edge, "best_executable_edge_yes"
    return "no", no_edge, "best_executable_edge_no"


def _counter_model_veto(
    breakdown: EdgeBreakdown,
    eff_edge: float,
    eff_bound: float,
) -> Optional[str]:
    """Return the directional-gate veto reason for one side, or None.

    A side the model scores below 0.5 is the *counter-model* side: the
    model's own probability says it is less likely to win.  It may still be
    selected only when its effective (EPC-adjusted) edge clears the larger of
    the lane bound and the counter-model premium — plain "cheap vs fair" is
    not sufficient evidence the model is wrong.  Below the hard p floor no
    edge size admits the side.
    """
    if not MERID_COUNTER_MODEL_GATE:
        return None
    p = float(breakdown.p_selected)
    if p >= 0.5:
        return None
    if p < MERID_COUNTER_MODEL_P_FLOOR:
        return "counter_model_below_p_floor"
    if float(eff_edge) < max(float(eff_bound), MERID_COUNTER_MODEL_EDGE_MIN):
        return "counter_model_edge_below_premium"
    return None


# ---------------------------------------------------------------------------
# Three-axis admission verdicts (2026-10-09 evidence-policy audit)
# ---------------------------------------------------------------------------
# Admission previously collapsed into yes_evidence_ok / *_qualifies booleans,
# which made a bounded-exploration admit indistinguishable from a profitable
# production admit.  These axes are deliberately independent:
#
#   economics_verdict   - PASS iff p_selected clears the full cost basis
#                         (net_edge > 0 after entry fee + expected-exit +
#                         model-risk + adverse-selection reserves).  A
#                         negative provisional floor does NOT turn a FAIL
#                         into a PASS.
#   evidence_verdict    - the cell-aware policy's standalone answer:
#                         SUFFICIENT / SPARSE_PASS / INSUFFICIENT:<code> /
#                         STALE:<code> / HARD_BLOCK / NOT_EVALUATED.
#   exploration_verdict - whether a *separately budgeted* bounded lane
#                         (provisional cell, escape lane, threshold-cell
#                         soft override, pooled transfer) authorizes the
#                         trial, or why it cannot (CAP_EXHAUSTED /
#                         LANE_DISABLED / FLOOR_FAIL / NONE).
#
# ``admission_verdict`` collapses the three axes into the required
# mutually-exclusive terminal vocabulary:
#   HARD_SAFETY_BLOCK                       - a matched toxic cell actually
#                                           bound (not demoted to a label by
#                                           a current-build lane).
#   PRODUCTION_ECONOMICS_AND_EVIDENCE_PASS  - positive net EV AND a dense,
#                                           non-escape evidence pass.
#   EXPLORATION_AUTHORIZED                  - an explicit bounded lane
#                                           permits the candidate (economics
#                                           may be non-positive — that is
#                                           the point of the experiment).
#   ECONOMICS_PASS_EVIDENCE_INSUFFICIENT    - profitable-looking but the
#                                           cohort has no adequate evidence
#                                           and no lane authorizes a trial.
#   ECONOMICS_FAIL                          - negative conservative net EV
#                                           and no exploration lane admits.
#
# A candidate that qualifies only through a negative floor therefore reads
# ``economics_verdict=FAIL, admission_verdict=EXPLORATION_AUTHORIZED`` —
# "permitted by this exploration rule", never "profitable".

_BOUNDED_ADMISSION_OWNERS = frozenset({
    "current_build_provisional",
    "evidence_escape",
    "threshold_cell",
    "evidence_pooled_transfer",
})

ADMISSION_VERDICT_PRODUCTION = "PRODUCTION_ECONOMICS_AND_EVIDENCE_PASS"
ADMISSION_VERDICT_ECON_PASS_EV_INSUFF = "ECONOMICS_PASS_EVIDENCE_INSUFFICIENT"
ADMISSION_VERDICT_EXPLORATION = "EXPLORATION_AUTHORIZED"
ADMISSION_VERDICT_ECONOMICS_FAIL = "ECONOMICS_FAIL"
ADMISSION_VERDICT_HARD_BLOCK = "HARD_SAFETY_BLOCK"


def _assemble_side_verdict(
    *,
    side: str,
    p_selected: Optional[float],
    min_p_selected: Optional[float],
    eff_edge_cents: Optional[float],
    eff_bound_cents: Optional[float],
    cbp_neg_floor: bool,
    evidence_detail: Optional[Dict[str, Any]],
    admission_owner: Optional[str],
    admission_decision: Optional[str],
    admission_reason: Optional[str],
    gross_edge_cents: Optional[float] = None,
    net_edge_cents: Optional[float] = None,
    model_risk_reserve_cents: Optional[float] = None,
    exit_cost_reserve_cents: Optional[float] = None,
    adverse_selection_reserve_cents: Optional[float] = None,
    entry_fee_cents: Optional[float] = None,
) -> Dict[str, Any]:
    """Classify one side on the economics / evidence / exploration axes.

    Pure function over already-computed decision locals — changes no
    admission semantics, telemetry only.  See the module block above for the
    axis definitions.
    """
    ev = evidence_detail if isinstance(evidence_detail, dict) else {}
    ev_code = str(ev.get("code") or "")
    ev_allowed = bool(ev.get("allowed"))
    ev_escape = bool(ev.get("escape_required"))
    ev_stale = bool(ev.get("evidence_stale"))
    ev_hard = bool(
        ev.get("matching_hard_block") or ev_code == "MATCHING_TOXIC_CELL"
    )

    # --- economics axis -----------------------------------------------------
    econ_pass = bool(
        p_selected is not None
        and min_p_selected is not None
        and float(p_selected) > float(min_p_selected)
    )
    economics_verdict = "PASS" if econ_pass else "FAIL"
    net_c = float(net_edge_cents) if net_edge_cents is not None else None
    # central EV = reserve-stacked net EV with the *uncertainty* reserves
    # (model-risk + adverse-selection) added back; entry fee and the
    # policy-weighted expected exit cost remain charged.
    central_net_c = (
        net_c + float(model_risk_reserve_cents or 0.0)
        + float(adverse_selection_reserve_cents or 0.0)
        if net_c is not None
        else None
    )

    # --- evidence axis ------------------------------------------------------
    if not ev:
        evidence_verdict = "NOT_EVALUATED"
    elif ev_hard:
        evidence_verdict = "HARD_BLOCK"
    elif ev_stale:
        evidence_verdict = f"STALE:{ev_code or 'unknown'}"
    elif ev_allowed and not ev_escape:
        evidence_verdict = "SUFFICIENT"
    elif ev_allowed and ev_escape:
        # Passed the LCB test only on a sparse/pooled level — real support
        # but not dense-cell evidence; admission rides a bounded lane.
        evidence_verdict = "SPARSE_PASS"
    else:
        evidence_verdict = f"INSUFFICIENT:{ev_code or 'unknown'}"

    # --- exploration axis ---------------------------------------------------
    owner_bounded = admission_owner in _BOUNDED_ADMISSION_OWNERS
    owner_allowed = bool(owner_bounded and admission_decision == "allowed")
    floor_rule_ok = bool(
        cbp_neg_floor
        and eff_edge_cents is not None
        and eff_bound_cents is not None
        and float(eff_edge_cents) >= float(eff_bound_cents)
    )
    if owner_allowed:
        exploration_verdict = f"AUTHORIZED:{admission_owner}"
    elif floor_rule_ok:
        # The negative-floor rule itself permits the trial even when another
        # gate (depth, throttle, cap) still binds the candidate.
        exploration_verdict = "AUTHORIZED:provisional_neg_floor"
    elif ev_code in ("ESCAPE_CAP_EXHAUSTED", "CHALLENGE_CAP_EXHAUSTED"):
        exploration_verdict = "CAP_EXHAUSTED"
    elif ev_code in (
        "ESCAPE_LANE_DISABLED",
        "CHALLENGE_LANE_DISABLED",
        "SOFT_PENALTY_LANE_DISABLED",
    ):
        exploration_verdict = "LANE_DISABLED"
    elif cbp_neg_floor:
        exploration_verdict = "FLOOR_FAIL"
    else:
        exploration_verdict = "NONE"

    # --- terminal verdict ---------------------------------------------------
    hard_binding = bool(
        ev_hard
        and not owner_allowed
        and admission_decision != "allowed"
    )
    if hard_binding:
        admission_verdict = ADMISSION_VERDICT_HARD_BLOCK
    elif not econ_pass:
        admission_verdict = (
            ADMISSION_VERDICT_EXPLORATION
            if exploration_verdict.startswith("AUTHORIZED")
            else ADMISSION_VERDICT_ECONOMICS_FAIL
        )
    elif evidence_verdict == "SUFFICIENT":
        admission_verdict = ADMISSION_VERDICT_PRODUCTION
    elif exploration_verdict.startswith("AUTHORIZED"):
        admission_verdict = ADMISSION_VERDICT_EXPLORATION
    else:
        admission_verdict = ADMISSION_VERDICT_ECON_PASS_EV_INSUFF

    return {
        "side": side,
        "admission_verdict": admission_verdict,
        "economics_verdict": economics_verdict,
        "evidence_verdict": evidence_verdict,
        "exploration_verdict": exploration_verdict,
        "admission_owner": admission_owner,
        "admission_decision": admission_decision,
        "admission_reason": admission_reason,
        "central_net_ev_cents": (
            round(central_net_c, 2) if central_net_c is not None else None
        ),
        "conservative_net_ev_cents": (
            round(net_c, 2) if net_c is not None else None
        ),
        "eff_ev_cents": (
            round(float(eff_edge_cents), 2)
            if eff_edge_cents is not None
            else None
        ),
        "eff_bound_cents": (
            round(float(eff_bound_cents), 2)
            if eff_bound_cents is not None
            else None
        ),
        "gross_edge_cents": (
            round(float(gross_edge_cents), 2)
            if gross_edge_cents is not None
            else None
        ),
        "reserves_cents": (
            round(
                float(model_risk_reserve_cents or 0.0)
                + float(exit_cost_reserve_cents or 0.0)
                + float(adverse_selection_reserve_cents or 0.0),
                2,
            )
        ),
        "negative_floor_lane": bool(cbp_neg_floor),
        "hard_safety_flag": ev_hard,
    }


# ── Cap-exception probes (generalized 2026-11-06) ──────────────────────────
# Above-cap candidates may pass the moneyness entry-price cap ONLY under a
# scoped flag — MERID_PRICE_CAP_EXCEPT_{ASSET}_{SIDE} (BTC_NO keeps the
# legacy Experiment-B name) or the side-wide MERID_PRICE_CAP_EXCEPT_{SIDE}
# — and only when the individual candidate's reserve-stacked net EV at the
# fresh executable price clears MERID_PRICE_CAP_EXCEPT_MIN_EV_CENTS[_SCOPE]
# (default +2.0c) inside the LO/HI window (default 75 < px <= 89.99).  This
# is exploration authorization, not production promotion: every other veto
# (depth, tail, regime, conviction, throttle, strip, bookflow, coinflip,
# evidence, blocked bands) is untouched.  Off unless explicitly enabled;
# the resolver lives in directional_regime._moneyness_cap_exception.


def _strike_doom_ceiling_cents(tte_s: float) -> float:
    """Measured disfavored-side settle-win rate ceiling (percent) by TTE —
    the maximum fair price for a contract bought >=20bp through the strike
    against it.  Source: ~785 settled windows, avg60 basis, 2026-12-19:
    TTE 500-700: 26.8% / 300-500: 13.6% / 240-300: 7.9% / 180-240: 7.2% /
    120-180: 4.8% (>=40bp deep: 0/150) / <120: 0.6%.
    """
    if tte_s > 500.0:
        return 26.8
    if tte_s > 300.0:
        return 13.6
    if tte_s > 240.0:
        return 7.9
    if tte_s > 180.0:
        return 7.2
    if tte_s > 120.0:
        return 4.8
    return 0.6


def _strike_doom_veto_applies(
    cushion_adverse_bps: float,
    tte_s: float,
    price_cents: float,
    margin_cents: float,
    min_cushion_bps: float,
) -> bool:
    """True when an entry at ``price_cents`` is measured-negative-EV because
    the spot is too deep through the strike against the candidate side.

    Price-aware by design: a 3-6c lottery ticket under the recovery ceiling
    can be fair and must survive; a 30-40c cheap_no/pinned-style entry above
    it cannot (breakeven win rate at those prices exceeds every measured
    recovery rate at depth).  Depth-aware inside the terminal band: at >=40bp
    adverse with TTE <= 180s the measured recovery is literally zero
    (0/150 windows) — the ceiling collapses to zero there because even a 2c
    ticket is buying a measured-zero asset.
    """
    if cushion_adverse_bps < min_cushion_bps:
        return False
    ceiling = _strike_doom_ceiling_cents(tte_s)
    if cushion_adverse_bps >= 40.0 and tte_s <= 180.0:
        ceiling = 0.0
    return price_cents > ceiling + margin_cents


def compute_trade_decision(
    *,
    forecast_event_source: str = "production",
    scheduled_horizon_s: Optional[int] = None,
    scheduled_target_ts: Optional[float] = None,
    forecast_opportunity_id: Optional[str] = None,
    evaluation_id: Optional[str] = None,
    attempt_index: int = 0,
    execution_inputs: Optional[str] = None,
    max_delay_s: Optional[float] = None,
    forecast_arms_fn: Optional[Any] = None,
    **kwargs,
) -> TradeDecision:
    """Same-event telemetry wrapper around ``_compute_trade_decision_impl``.

    Mints one ``forecast_event_id`` at evaluation entry and emits exactly one
    forecast-event envelope on every exit path — completed, early-returned
    (``_no_trade``), or raised.  The event's ``opportunity_id`` is the
    ``decision_id``, which joins it to the decision ledger without
    modifying the returned decision — telemetry on/off produces identical
    return values.  ``MERID_FORECAST_EVENT_LOG_ENABLED=0`` makes the wrapper
    a transparent pass-through; it never alters arguments, return values,
    or exceptions.
    """
    event = _fe.begin_event(
        kwargs,
        evaluation_source=forecast_event_source,
        scheduled_horizon_s=scheduled_horizon_s,
        scheduled_target_ts=scheduled_target_ts,
        opportunity_id=forecast_opportunity_id,
        evaluation_id=evaluation_id,
        attempt_index=attempt_index,
        execution_inputs=execution_inputs,
        max_delay_s=max_delay_s,
        artifact_paths=_forecast_artifact_paths(),
    )
    if event is not None:
        # Same clock as decision_ts so event/decision timestamps reconcile
        # under replay (ingress_replay.replay_time is wall-clock in live).
        event["evaluation_start_ts"] = float(replay_time())
    try:
        decision = _compute_trade_decision_impl(**kwargs)
    except Exception as exc:
        _fe.finalize_exception(event, exc)
        raise
    if event is not None and forecast_arms_fn is not None:
        try:
            event["arms"] = forecast_arms_fn(decision)
        except Exception:
            event["arms"] = None
    _fe.finalize_from_decision(event, decision)
    return decision


def _forecast_artifact_paths() -> Dict[str, Optional[str]]:
    """Resolve the artifact files that fed this evaluation (for hashing)."""
    try:
        tail_path = os.environ.get("MERID_TAIL_CALIBRATION_PATH") or str(
            __import__(
                "merid.risk.probability.tail_calibrator", fromlist=["x"]
            )._default_calibration_path()
        )
    except Exception:
        tail_path = os.environ.get("MERID_TAIL_CALIBRATION_PATH")
    try:
        epc_path = str(_epc.artifact_path())
    except Exception:
        epc_path = None
    return {
        "walkforward": _WALKFWD_CAL_PATH,
        "epc": epc_path,
        "tail": tail_path,
        "q0": os.environ.get("MERID_Q0_CALIBRATOR_PATH"),
    }


def _compute_trade_decision_impl(
    *,
    run_id: str,
    decision_id: str,
    ticker: str,
    asset: str,
    spot_price: float,
    strike_price: float,
    seconds_to_expiry: float,
    yes_bid_cents: float,
    yes_ask_cents: float,
    no_bid_cents: float,
    no_ask_cents: float,
    yes_depth_cc: float = 0.0,
    no_depth_cc: float = 0.0,
    fee_per_contract_cents: float = 0.0,
    annualized_vol: float = 0.60,
    model_uncertainty: float = 0.05,
    data_quality: str = "unknown",
    data_state: Optional[str] = None,
    regime: str = "unknown",
    regime_label: Optional[str] = None,
    regime_probability: Optional[float] = None,
    regime_warmup_samples: int = 0,
    yes_score: Optional[float] = None,
    no_score: Optional[float] = None,
    p_yes_model: Optional[float] = None,
    p_no_model: Optional[float] = None,
    settlement_distribution: Optional[SettlementDistribution] = None,
    yes_vote_count: int = 0,
    no_vote_count: int = 0,
    selected_side_pre_edge: Optional[Literal["yes", "no"]] = None,
    selection_reason: str = "best_executable_edge",
    indicators: Optional[Dict[str, Any]] = None,
    min_required_edge: float = TRADE_DECISION_MIN_REQUIRED_EDGE,
    settlement_reference: str = "unknown",
    policy_version: str = "trade_decision_v2",
    quote_age_ms: Optional[int] = None,
    rti_age_ms: Optional[int] = None,
    rti_book_skew_ms: Optional[int] = None,
    book_sequence_confirmed: Optional[bool] = None,
    book_initialized: Optional[bool] = None,
    cfb_execution_eligible: Optional[bool] = None,
    build_sha: Optional[str] = None,
    directional_regime: Optional[Any] = None,
    feature_snapshot: Optional[Any] = None,
    entry_price_basis: str = "ask",
    adverse_selection_reserve: float = 0.0,
    route: str = "taker",
) -> TradeDecision:
    """Compute a calibrated, cost-aware trade decision for a 15m binary market.

    The default raw probability uses a log-moneyness Bachelier baseline.  When a
    ``settlement_distribution`` is supplied, it is treated as the authoritative
    distribution of the final 60-second CF RTI settlement average and is used
    directly for p_yes_raw.  Drift is shrunk to zero because 15-minute drift
    estimates are unreliable.

    A trade is emitted only when:
      1. The data_state is healthy.
      2. The regime_label is known and its posterior is high enough.
      3. The selected side's calibrated probability is > its all-in cost basis
         (entry price + fee + exit reserve + model-risk reserve).
      4. Its net edge exceeds ``min_required_edge``.
      5. Confidence is valid (produced by the uncertainty engine, not a default).
    """
    now = datetime.fromtimestamp(replay_time(), tz=timezone.utc)
    _data_state = _resolve_data_state(data_state=data_state, data_quality=data_quality)
    _regime_label = _resolve_regime_label(regime_label=regime_label, regime=regime)
    _regime_probability = _resolve_regime_probability(
        regime_probability=regime_probability, regime_label=_regime_label
    )

    # Layer-0: Resolve live config overrides.  When a resolved live config is
    # active, use its stricter safety floors for edge, p_selected, and the
    # held-side price floor.  Attach its hash to the decision for audit.
    _resolved = _get_resolved_live_config()
    _config_hash = _get_resolved_config_hash() if _resolved is not None else None
    _build_sha = getattr(_resolved, "build_sha", None) if _resolved is not None else None
    if _resolved is not None:
        min_required_edge = _get_resolved_min_required_edge(min_required_edge)
    min_p_selected = _get_resolved_min_p_selected(TRADE_DECISION_MIN_P_SELECTED)
    min_held_price_cents = _get_resolved_min_held_price_cents(MERID_MIN_HELD_PRICE_CENTS)

    # Initialize mutable indicators dict for provenance/telemetry.  Vol and
    # z-score are attached below after the quote and vol resolution.
    indicators = dict(indicators) if indicators else {}
    indicators.setdefault("annualized_vol_requested", float(annualized_vol))
    # Executable quotes are stamped up-front so every downstream no-trade
    # (including Layer-1/2 gates) carries the prices that were evaluated.
    # Under the bid basis the evaluated entry is the own-side bid.
    if entry_price_basis == "bid":
        _yes_entry_c = yes_bid_cents if yes_bid_cents > 0 else 100.0
        _no_entry_c = no_bid_cents if no_bid_cents > 0 else 100.0
    else:
        _yes_entry_c = yes_ask_cents if yes_ask_cents > 0 else (100.0 - no_bid_cents)
        _no_entry_c = no_ask_cents if no_ask_cents > 0 else (100.0 - yes_bid_cents)
    indicators.update({
        "yes_bid_cents": yes_bid_cents,
        "yes_ask_cents": yes_ask_cents,
        "no_bid_cents": no_bid_cents,
        "no_ask_cents": no_ask_cents,
        "yes_entry_price_cents": _cents_noise_free(_yes_entry_c),
        "no_entry_price_cents": _cents_noise_free(_no_entry_c),
    })

    def _no_trade(reason: str) -> TradeDecision:
        decision = TradeDecision(
            run_id=run_id,
            decision_id=decision_id,
            ticker=ticker,
            asset=asset,
            timestamp_utc=now,
            p_yes_raw=Decimal("0.5"),
            p_yes_calibrated=Decimal("0.5"),
            p_yes_uncertainty=Decimal("1.0"),
            p_no_calibrated=Decimal("0.5"),
            data_state=_data_state,
            regime_label=_regime_label,
            regime_probability=_regime_probability,
            regime_warmup_samples=regime_warmup_samples,
            data_quality=data_quality,
            regime=regime,
            no_trade_reason=reason,
            confidence_valid=False,
            confidence_source="pre_trade_gate",
            confidence_reasons=[reason],
            settlement_reference=settlement_reference,
            min_required_edge=Decimal(str(min_required_edge)),
            yes_score=Decimal(str(yes_score)) if yes_score is not None else None,
            no_score=Decimal(str(no_score)) if no_score is not None else None,
            yes_vote_count=yes_vote_count,
            no_vote_count=no_vote_count,
            selected_side_pre_edge=selected_side_pre_edge,
            selection_reason=selection_reason,
            policy_version=policy_version,
            config_hash=_config_hash,
            build_sha=_build_sha,
            indicators=dict(indicators),
        )
        if not _fe.side_effects_suppressed() and state_checksum_capture_enabled():
            record_state_checksum(decision_id, asdict(decision), kind="trade_decision")
        return decision

    # Layer-1: market / time gates.
    # Missing, non-finite, or non-positive TTE is a fail-closed no-trade for
    # new entries.  Exits are routed through the execution firewall which has
    # its own reduce-only fallback for stale snapshots.
    if seconds_to_expiry is None or not math.isfinite(seconds_to_expiry) or seconds_to_expiry <= 0:
        return _no_trade("expired_or_no_time")

    # 2026-09-23: settlement-convergence lane eligibility.  Inside the final
    # settlement minute, a settlement-aware distribution with enough banked
    # samples and a high-confidence side may bypass the generic TTE cutoffs:
    # the contract's outcome is largely realized arithmetic at that point, not
    # a live price guess.  The lane still fails closed when the distribution
    # is absent, has too few banked samples, is not clearly resolved, or the
    # remaining time is below the lane's own execution floor.
    settlement_lane = False
    if (
        MERID_SETTLEMENT_LANE_ENABLED
        and settlement_distribution is not None
        and float(seconds_to_expiry) >= MERID_SETTLEMENT_LANE_MIN_TTE_S
    ):
        _sd_phase = getattr(settlement_distribution, "phase", None)
        _sd_obs = int(getattr(settlement_distribution, "observed_count", 0) or 0)
        _sd_p = getattr(settlement_distribution, "p_yes_raw", None)
        _sd_p_side = 0.0
        if _sd_p is not None and math.isfinite(_sd_p):
            _sd_p_side = max(float(_sd_p), 1.0 - float(_sd_p))
        if (
            _sd_phase == "in_window"
            and _sd_obs >= MERID_SETTLEMENT_LANE_MIN_OBSERVED
            and _sd_p_side >= MERID_SETTLEMENT_LANE_MIN_P
        ):
            settlement_lane = True
            indicators["entry_lane"] = "settlement_convergence"
            indicators["settlement_lane_p_side"] = _sd_p_side
            indicators["settlement_lane_observed"] = _sd_obs
            indicators["settlement_lane_filled"] = int(getattr(settlement_distribution, "filled_count", 0) or 0)
        elif (
            MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED
            and _sd_phase == "pre_window"
            and float(seconds_to_expiry) <= min(150.0, MERID_SETTLEMENT_LANE_PRE_WINDOW_MAX_TTE_S)
            and _sd_p_side >= MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_P
            and _settlement_pre_window_moneyness_ok(
                settlement_distribution, spot_price, strike_price, _sd_p_side
            )
        ):
            # Forecast-phase admission: no banked samples exist yet (the
            # 60s settlement window has not started), so MIN_OBSERVED does
            # not apply — the claim is the Bachelier forecast itself and the
            # lane's favored-side tail reserve prices its residual variance.
            settlement_lane = True
            indicators["entry_lane"] = "settlement_convergence"
            indicators["settlement_lane_pre_window"] = True
            indicators["settlement_lane_p_side"] = _sd_p_side
            indicators["settlement_lane_observed"] = _sd_obs

    # EXIT_ONLY window: no new entries inside the pre-close cutoff.
    # Exits (take-profit, stop, manual close) remain enabled.
    exit_only_cutoff = float(
        os.environ.get(
            "MERID_EXIT_ONLY_CUTOFF_S",
            os.environ.get("MERID_FINAL_MINUTE_CUTOFF_S", "30"),
        )
    )
    if seconds_to_expiry <= exit_only_cutoff and not settlement_lane:
        return _no_trade("final_minute_entry_disabled")

    # 2026-09-23: minimum time-to-expiry for new entries.  Post-restart audit
    # showed entries landing in the final 2-7 minutes were the most adversely
    # selected cohort (momentum dominates and the market is most efficient
    # there); MERID_ENTRY_MIN_SECONDS_TO_EXPIRY (default 120s) keeps entries
    # out of that tail.  Exits are unaffected.  The settlement-convergence
    # lane is exempt because its probability claim rests on banked settlement
    # samples rather than on a live-price forecast.
    #
    # 2026-11-06: pinned-favorite maker TTE-floor exemption.  The lane's
    # configured window (maker TTE 90-840s) was dead-lettered by this floor:
    # its 90-180s slice could never reach admission.  The measured-positive
    # late cohort is the resting-bid converged favorite — an own-side bid
    # inside the lane band.  The exemption only hands the candidate to the
    # lane's own strict gates (band, lane TTE, min_p, min EV, moneyness
    # caps, daily budget) plus every downstream veto; it is not a generic
    # relaxation.  ``MERID_PINNED_FAV_TTE_FLOOR_EXEMPT=0`` restores the
    # floor for the whole cohort.  Fail-closed on any missing input.
    _pf_maker_tte_exempt = False
    if seconds_to_expiry <= MERID_ENTRY_MIN_SECONDS_TO_EXPIRY:
        try:
            from merid.prediction import directional_regime as _dr_pf_tte
            _pf_maker_tte_exempt = (
                _dr_pf_tte.pinned_fav_tte_floor_exempt()
                and _dr_pf_tte.pinned_fav_enabled()
                and _dr_pf_tte.pinned_fav_maker_mode()
                and seconds_to_expiry > exit_only_cutoff
                and (
                    _dr_pf_tte.pinned_fav_band_match(yes_bid_cents)
                    or _dr_pf_tte.pinned_fav_band_match(no_bid_cents)
                )
            )
        except Exception:
            _pf_maker_tte_exempt = False
        if _pf_maker_tte_exempt:
            indicators["pf_maker_tte_exempt"] = True
    # 2026-11-13 (late-edge probe): bounded TTE-floor exception lane.  The
    # generic floor predates the current maker-priced/reserve-stacked stack
    # and vetoes every ordinary candidate below 120s regardless of claimed
    # edge.  The probe hands only its scoped domain — own-side bid inside
    # the configured price band, TTE inside [probe_min, floor], matching
    # side/asset scope, configured entry basis — to the engine's per-side
    # gates, where ``late_edge_probe_block`` adds a stricter EV floor on
    # top of every ordinary gate.  It is not a generic relaxation:
    # ``MERID_LATE_EDGE_PROBE_ENABLED=0`` restores the floor untouched.
    # Fail-closed on any missing input.
    _late_probe_tte_exempt = False
    if seconds_to_expiry <= MERID_ENTRY_MIN_SECONDS_TO_EXPIRY:
        try:
            from merid.prediction import directional_regime as _dr_lep_tte
            _late_probe_tte_exempt = _dr_lep_tte.late_edge_probe_tte_exempt(
                yes_bid_cents=yes_bid_cents,
                no_bid_cents=no_bid_cents,
                seconds_to_expiry=seconds_to_expiry,
                exit_only_cutoff=exit_only_cutoff,
                entry_price_basis=entry_price_basis,
                asset=asset,
            )
        except Exception:
            _late_probe_tte_exempt = False
        if _late_probe_tte_exempt:
            indicators["late_probe_tte_exempt"] = True
    if (
        seconds_to_expiry <= MERID_ENTRY_MIN_SECONDS_TO_EXPIRY
        and not settlement_lane
        and not _pf_maker_tte_exempt
        and not _late_probe_tte_exempt
    ):
        return _no_trade("min_tte_entry_disabled")

    # Layer-2: data and regime gates.
    if _data_state != "healthy":
        return _no_trade("data_state_not_healthy")
    if _regime_label == "unknown":
        return _no_trade("regime_unclassified")
    if _regime_probability < MIN_REGIME_POSTERIOR:
        return _no_trade("regime_uncertain")

    # Layer-3: score finiteness assertions (fail-closed).
    if yes_score is not None and not math.isfinite(yes_score):
        return _no_trade("non_finite_yes_score")
    if no_score is not None and not math.isfinite(no_score):
        return _no_trade("non_finite_no_score")
    if p_yes_model is not None and not math.isfinite(p_yes_model):
        return _no_trade("non_finite_p_yes_model")
    if p_no_model is not None and not math.isfinite(p_no_model):
        return _no_trade("non_finite_p_no_model")

    # Kalshi duality: YES ask = 100 - NO bid; NO ask = 100 - YES bid.
    # Prefer the explicit ask if present; otherwise derive it.
    #
    # 2026-10-02: ``entry_price_basis="bid"`` evaluates queue-priced maker
    # economics — a resting post-only buy actually pays the own-side BID,
    # not the ask.  Pricing the maker pass at the ask systematically
    # understated resting-order edge by the full spread and left the maker
    # lane unable to admit anything the taker lane had not already cleared.
    # A side with no bid cannot host a resting order: charge it 100% entry
    # so it fails the edge gate naturally instead of being silently priced.
    if entry_price_basis == "bid":
        yes_entry = (yes_bid_cents / 100.0) if yes_bid_cents > 0 else 1.0
        no_entry = (no_bid_cents / 100.0) if no_bid_cents > 0 else 1.0
    else:
        yes_entry = yes_ask_cents / 100.0
        no_entry = no_ask_cents / 100.0
        if yes_ask_cents <= 0 and (1.0 <= no_bid_cents <= 99.0):
            yes_entry = (100.0 - no_bid_cents) / 100.0
        if no_ask_cents <= 0 and (1.0 <= yes_bid_cents <= 99.0):
            no_entry = (100.0 - yes_bid_cents) / 100.0
        # 2026-12-05 (vacuous-validation fix): when neither the explicit ask
        # nor the complement derivation yields a price, the raw expression
        # leaves entry at exactly 0.0 — and the validation below
        # (0.0 <= x <= 1.0) PASSES it, because zero is inside the interval.
        # The guard was therefore vacuous: it could never fire, and zeroed
        # prices flowed into the edge math as free contracts (phantom edge)
        # whenever a book emptied at convergence.  Mirror the bid-basis
        # contract documented above: an unquotable side is charged 100%
        # entry so it fails the edge gate naturally, WITHOUT vetoing the
        # other side — one-sided books must still trade their liquid side.
        if yes_ask_cents <= 0 and not (1.0 <= no_bid_cents <= 99.0):
            yes_entry = 1.0
        if no_ask_cents <= 0 and not (1.0 <= yes_bid_cents <= 99.0):
            no_entry = 1.0
    indicators["entry_price_basis"] = entry_price_basis
    indicators["adverse_selection_reserve_cents"] = (
        float(adverse_selection_reserve) * 100.0
    )

    # Validate executable asks are inside [0,1]; a bad quote is a no-trade.
    if not (0.0 <= yes_entry <= 1.0 and 0.0 <= no_entry <= 1.0):
        return _no_trade("invalid_executable_asks")

    # 2026-08-30: resolve and sanity-clamp the Bachelier volatility.  The
    # mid-market price is used only as an optional implied-vol cross-check, never
    # as the p_yes estimate.  Resolved vol, source, band, and z-score are
    # recorded in indicators for telemetry and audit.
    # Implied-vol inversion needs a consensus fair price.  A one-sided touch
    # is only an executable bound (bid lower bound / ask upper bound), not a
    # midpoint; a synthetic 50c fallback is even less defensible in a
    # converged terminal book.  When the BBO is incomplete or crossed, pass
    # None so the resolver uses realized/configured volatility instead of
    # manufacturing phantom market-implied vol.  The market-anchor shrinker
    # below already requires a valid two-sided BBO before consuming this.
    market_prob = market_implied_prob_from_bbo_cents(
        yes_bid_cents,
        yes_ask_cents,
    )

    resolved_vol, vol_source, band_min, band_max, components = _resolve_annualized_vol(
        asset=asset,
        requested_vol=float(annualized_vol),
        spot_price=float(spot_price),
        strike_price=float(strike_price),
        seconds_to_expiry=float(seconds_to_expiry),
        market_prob=market_prob,
    )
    if components is None:
        return _no_trade("bachelier_vol_resolution_failed")
    log_moneyness = components["log_moneyness"]
    z = components["z_score"]
    # Spot-displacement z (Bachelier, current spot vs strike) preserved before
    # the settlement-distribution override below.  The coin-flip/moneyness
    # veto must gate on *current market structure* — a settlement forecast can
    # be confidently wrong on a strike-pinned market and would otherwise
    # self-exempt the veto via |z|>=floor (observed 2026-12-02: SOL NO@62c
    # coin-flip entry, dist~2.5bp, settled YES, -$3.72).
    _coinflip_spot_z = float(z)
    p_yes_raw = components["p_yes_raw"]
    indicators.update({
        "annualized_vol": resolved_vol,
        "annualized_vol_source": vol_source,
        "annualized_vol_band_min": band_min,
        "annualized_vol_band_max": band_max,
        # Reporting-only sigma metadata: explicit units + time basis so an
        # audit can distinguish relative vs absolute vol without reading code.
        "sigma_value": resolved_vol,
        "sigma_units": "relative_log_return_annualized",
        "sigma_time_basis_seconds_per_year": _SECONDS_PER_YEAR_CONST,
        "sigma_source": vol_source,
        "endpoint_model_family": "black_lognormal_digital",
        "log_moneyness": log_moneyness,
        "z_score": z,
        "market_prob_for_implied_vol": market_prob,
        "bachelier_spot": float(spot_price),
        "strike": float(strike_price),
    })
    # Vol-estimate as-of/lookback provenance when the resolver consumed the
    # realized-vol tracker; other sources carry no lookback to report.
    if str(vol_source).startswith("realized"):
        try:
            from merid.prediction.realized_vol import get_realized_vol_tracker

            _rv_est = get_realized_vol_tracker().annualized_vol(asset)
            if _rv_est is not None:
                indicators["sigma_asof"] = float(_rv_est.last_tick_ts)
                indicators["sigma_lookback_samples"] = int(_rv_est.samples)
                indicators["sigma_lookback_span_s"] = float(_rv_est.span_s)
        except Exception:
            pass

    # If a settlement-aware distribution is supplied, use it as the canonical
    # distribution of the final 60-second settlement average.  This overrides
    # the legacy point-price Bachelier p_yes for probability but preserves the
    # same cost/edge/tail gates.
    if settlement_distribution is not None and math.isfinite(settlement_distribution.p_yes_raw):
        # 2026-10-26 lineage stamps (reporting only): preserve the pre-override
        # endpoint baseline so ``p_yes_raw`` no longer silently collapses the
        # two candidate raw sources into one field.
        indicators["endpoint_p_yes_raw"] = float(p_yes_raw)
        p_yes_raw = float(settlement_distribution.p_yes_raw)
        log_moneyness = (float(settlement_distribution.mean) - float(strike_price)) / max(abs(float(strike_price)), 1e-12)
        z = float(settlement_distribution.z_score)
        indicators.update({
            "settlement_override_applied": True,
            "settlement_raw_probability": float(p_yes_raw),
            "selected_raw_probability_source": "settlement_rti_bachelier_v2",
            "settlement_forecast_mean": float(settlement_distribution.mean),
            "settlement_forecast_std": float(settlement_distribution.std),
            "settlement_observed_count": int(settlement_distribution.observed_count),
            "settlement_remaining_count": int(settlement_distribution.remaining_count),
            "settlement_phase": settlement_distribution.phase,
            "settlement_forecast_method": settlement_distribution.forecast_method,
            "settlement_model_version": settlement_distribution.model_version,
            "settlement_used_fast_spot": bool(getattr(settlement_distribution, "used_fast_spot", False)),
            "settlement_forecast_level": (
                float(settlement_distribution.forecast_level)
                if getattr(settlement_distribution, "forecast_level", None) is not None
                else None
            ),
            # sigma rel->abs conversion provenance (reporting-only):
            # sigma_abs = sigma_rel * latest_rti, reference = decision-time spot.
            "sigma_conversion_expression": "sigma_abs=sigma_rel*latest_rti",
            "sigma_conversion_reference_price": float(spot_price),
            "sigma_abs_value": resolved_vol * float(spot_price),
            "settlement_mean_units": "price",
            "settlement_variance_units": "price_squared",
            "log_moneyness": log_moneyness,
            "z_score": z,
            "p_yes_raw": p_yes_raw,
        })
    else:
        # No usable settlement distribution reached the decision: the raw is
        # the point-expiry Bachelier baseline.  Recorded explicitly so the
        # endpoint-vs-settlement lineage is a persisted fact, not an inference.
        indicators["settlement_override_applied"] = False
        indicators["selected_raw_probability_source"] = (
            "endpoint_bachelier_dist_unavailable"
            if settlement_distribution is not None
            else "endpoint_bachelier"
        )

    # 2026-08-30: Per-side tail calibration.  The YES and NO held-side
    # probabilities are calibrated independently from their own tail curves,
    # then the opposite side is derived for logical consistency.  This fixes
    # the dual-inflation bug where capping cheap-YES p_yes forced p_no = 0.95,
    # fabricating large NO edges on expensive NO contracts.
    p_no_raw = 1.0 - p_yes_raw
    indicators["p_yes_raw"] = float(p_yes_raw)
    indicators["p_no_raw"] = float(p_no_raw)

    # 2026-08-28: accept externally supplied p_yes_model only when hybrid
    # probabilities are explicitly enabled.  Bachelier-only is the live default.
    # 2026-11: admission now consults the resolved probability-source allowlist —
    # MERID_TRADE_DECISION_ALLOW_HYBRID_P alone can no longer admit a source that
    # the resolved config has not granted (see live_config.py allowlist).
    p_yes_for_yes = float(p_yes_raw)
    p_no_for_no = float(p_no_raw)
    if _probability_source_allowed("hybrid_bachelier_deltas") and p_yes_model is not None and math.isfinite(p_yes_model):
        p_yes_for_yes = max(0.0, min(1.0, p_yes_model))
        p_no_for_no = 1.0 - p_yes_for_yes

    # 2026-09-23: Market-anchor shrinkage.  The Kalshi 15m book is arbitraged
    # against live spot and is near-perfectly calibrated at the horizons we
    # trade, so the market mid is the strongest available prior.  Shrink the
    # model probability toward the market-implied probability in logit space
    # with a weight that ramps from MERID_MARKET_ANCHOR_MIN_W (window open) to
    # MERID_MARKET_ANCHOR_MAX_W (expiry).  Only a two-sided book qualifies as
    # an anchor; without one the model keeps full authority.
    p_yes_pre_anchor = p_yes_for_yes
    market_anchor_weight = 0.0
    if yes_bid_cents > 0 and yes_ask_cents > yes_bid_cents:
        anchor_window = max(MERID_MARKET_ANCHOR_WINDOW_S, 1.0)
        frac_elapsed = max(0.0, min(1.0, 1.0 - float(seconds_to_expiry) / anchor_window))
        market_anchor_weight = MERID_MARKET_ANCHOR_MIN_W + (
            MERID_MARKET_ANCHOR_MAX_W - MERID_MARKET_ANCHOR_MIN_W
        ) * frac_elapsed
        market_anchor_weight = max(0.0, min(0.98, market_anchor_weight))
        # 2026-09-23: anchor release in the settlement window.  The book quotes
        # the terminal price while the settlement distribution prices the
        # banked 60-sample average — with k of 60 samples realized, the model
        # is strictly better informed, so the market's authority scales with
        # the unrealized fraction rather than the wall-clock ramp.
        if (
            MERID_SETTLEMENT_ANCHOR_RELEASE
            and settlement_distribution is not None
            and getattr(settlement_distribution, "phase", None) == "in_window"
        ):
            if settlement_lane and MERID_SETTLEMENT_LANE_IN_WINDOW_DEEP_ANCHOR_RELEASE:
                _fav_yes_iw = float(p_yes_raw) >= 0.5
                _fav_entry_iw = yes_entry if _fav_yes_iw else no_entry
                if (
                    float(_fav_entry_iw) * 100.0
                    >= MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS
                ):
                    market_anchor_weight = 0.0
                    indicators["settlement_lane_deep_anchor_release_in_window"] = True
            if market_anchor_weight > 0.0:
                _n_rem = float(getattr(settlement_distribution, "remaining_count", 60) or 0)
                market_anchor_weight *= max(0.0, min(1.0, _n_rem / 60.0))
        elif (
            settlement_lane
            and settlement_distribution is not None
            and getattr(settlement_distribution, "phase", None) == "pre_window"
            and float(seconds_to_expiry) <= MERID_SETTLEMENT_LANE_PRE_WINDOW_MAX_TTE_S
        ):
            # Pre-window settlement-lane candidate: release most of the market
            # anchor so the lane's settlement-forecast claim reaches the
            # economics instead of collapsing to the book mid.  In the
            # evidence-backed deep band (favored-side px >=
            # MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS) the sure-bet edge is
            # only ~1-2c gross, so even the small keep can erase it; release
            # the anchor fully there and keep the guarded shrink below it.
            _fav_yes = float(p_yes_raw) >= 0.5
            _fav_entry = yes_entry if _fav_yes else no_entry
            if float(_fav_entry) * 100.0 >= MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS:
                market_anchor_weight = 0.0
                indicators["settlement_lane_deep_anchor_release"] = True
            else:
                market_anchor_weight *= max(
                    0.0, min(1.0, MERID_SETTLEMENT_LANE_PRE_WINDOW_ANCHOR_KEEP)
                )
        # Staleness-conditioned precision (see _anchor_staleness_factor).
        # shadow mode (default) records the factor without applying it so the
        # counterfactual weight can be audited before going live.
        _stale_f = _anchor_staleness_factor(
            quote_age_ms=quote_age_ms,
            spread_c=(yes_ask_cents - yes_bid_cents),
        )
        indicators["anchor_staleness_factor"] = _stale_f
        indicators["anchor_staleness_mode"] = _anchor_staleness_mode()
        indicators["anchor_weight_pre_staleness"] = market_anchor_weight
        if _anchor_staleness_mode() == "live":
            market_anchor_weight *= _stale_f
        if market_anchor_weight > 0.0:
            def _logit(x: float) -> float:
                x = max(1e-6, min(1.0 - 1e-6, x))
                return math.log(x / (1.0 - x))

            blended = (1.0 - market_anchor_weight) * _logit(p_yes_for_yes) + (
                market_anchor_weight * _logit(market_prob)
            )
            p_yes_for_yes = max(0.0, min(1.0, 1.0 / (1.0 + math.exp(-blended))))
            p_no_for_no = 1.0 - p_yes_for_yes
    indicators.update({
        "market_anchor_weight": market_anchor_weight,
        "market_anchor_prob": market_prob,
        "p_yes_pre_anchor": p_yes_pre_anchor,
        "p_yes_post_anchor": p_yes_for_yes,
    })

    # Walk-forward asset x TTE canonical calibration (2026-09-29).  One
    # correction on the anchored p_yes; the NO lane derives the complement so
    # YES and NO remain coherent.  Per-side evidence caps below still bind as
    # safety bounds on whichever lane is evaluated.
    # Settlement lane: p_yes_for_yes is the settlement-distribution claim, not
    # the point-expiry model p_yes.  The asset x TTE walk-forward corrector is
    # fitted on point-expiry outcomes and clamps output to [0.01,0.99], which
    # would cap a >0.99 banked-sample certainty before the lane's own P_CAP.
    _p_yes_wf = (
        None
        if settlement_lane
        else _walkforward_calibrate_p_yes(asset, seconds_to_expiry, p_yes_for_yes)
    )
    if _p_yes_wf is not None:
        indicators["p_yes_pre_walkforward"] = p_yes_for_yes
        indicators["walkforward_cal_applied"] = True
        p_yes_for_yes = _p_yes_wf
        p_no_for_no = 1.0 - p_yes_for_yes
    else:
        indicators["walkforward_cal_applied"] = False
        indicators["walkforward_cal_skipped_settlement_lane"] = bool(settlement_lane)
    indicators["fe_post_walkforward_p_yes"] = p_yes_for_yes

    # 2026-10-14: model-probability telemetry independent of the EPC
    # artifact (see merid/prediction/model_calibration_log.py).  The raw
    # values also feed apply_model_edge_floor_gate.
    indicators["p_yes_model_raw"] = p_yes_for_yes
    indicators["p_no_model_raw"] = p_no_for_no
    for _mc_side, _mc_p, _mc_entry in (
        ("yes", p_yes_for_yes, yes_entry),
        ("no", p_no_for_no, no_entry),
    ):
        if (
            _mc_entry is not None
            and seconds_to_expiry is not None
            and not _fe.side_effects_suppressed()
        ):
            _mcl.log_model_observation(
                ticker=ticker, asset=asset, side=_mc_side, p_model=float(_mc_p),
                entry_price_cents=float(_mc_entry) * 100.0,
                seconds_to_expiry=float(seconds_to_expiry),
                fee_cents=float(fee_per_contract_cents) if fee_per_contract_cents is not None else None,
                decision_id=decision_id,
            )

    # 2026-10-04: empirical price-calibration overlay (favorite-longshot).
    # The market anchor above assumes the book is calibrated; the settled
    # record says it is not in specific (side, price, TTE) cells.  In a
    # validated cell the shrunk empirical win rate replaces the side's
    # probability (live mode, upward only — the cells are validated as
    # under-priced).  The tail caps and deviation guard below still bind.
    _epc_mode = _epc.mode()
    indicators["epc_mode"] = _epc_mode
    if _epc_mode != "off":
        for _epc_side, _epc_entry in (("yes", yes_entry), ("no", no_entry)):
            _epc_est = _epc.lookup(_epc_side, float(_epc_entry) * 100.0, float(seconds_to_expiry))
            if _epc_est is None:
                continue
            _epc_cur = p_yes_for_yes if _epc_side == "yes" else p_no_for_no
            indicators[f"{_epc_side}_epc_cell"] = _epc_est.cell_id
            indicators[f"{_epc_side}_epc_p"] = _epc_est.p
            indicators[f"{_epc_side}_epc_p_model"] = _epc_cur
            indicators[f"{_epc_side}_epc_cell_n"] = _epc_est.n
            indicators[f"{_epc_side}_epc_cell_edge_lcb_c"] = _epc_est.edge_lcb_c
            # Price-adjusted empirical LCB: the cell's walk-forward-validated
            # lower-bound edge is measured at the cell's average fill price;
            # entering above that average reduces realized edge cent-for-cent.
            indicators[f"{_epc_side}_epc_adj_lcb_cents"] = (
                _epc_est.edge_lcb_c
                - (float(_epc_entry) * 100.0 - _epc_est.avg_price_c)
            )
            _epc_apply = _epc_mode == "live" and _epc_est.p > _epc_cur
            indicators[f"{_epc_side}_epc_applied"] = _epc_apply
            if _epc_apply:
                if _epc_side == "no":
                    p_no_for_no = _epc_est.p
                    p_yes_for_yes = min(p_yes_for_yes, 1.0 - _epc_est.p)
                else:
                    p_yes_for_yes = _epc_est.p
                    p_no_for_no = min(p_no_for_no, 1.0 - _epc_est.p)
            if not _fe.side_effects_suppressed():
                _epc.log_observation(
                    ticker=ticker, asset=asset, side=_epc_side, mode=_epc_mode,
                    held_price_cents=float(_epc_entry) * 100.0,
                    seconds_to_expiry=float(seconds_to_expiry), est=_epc_est,
                    p_model=float(_epc_cur), applied=_epc_apply,
                    fee_cents=float(fee_per_contract_cents) if fee_per_contract_cents is not None else None,
                )
    indicators["fe_post_epc_p_yes"] = p_yes_for_yes
    indicators["fe_post_epc_p_no_for_no"] = p_no_for_no

    # YES-held curve: calibrate p_yes when the artifact has support at the held
    # price.  2026-09-25: extended from tail-only (<35c) to the full fitted
    # range — the model may never claim more than observed_win_rate + buffer
    # at any price.
    p_yes_for_yes_pre_cap = p_yes_for_yes
    tail_cap_yes_reason = "none"
    tail_calibration_yes_configured = False
    tail_calibration_yes_applied = False
    tail_calibrator = None
    if MERID_TAIL_CALIBRATION_ENABLED and not settlement_lane:
        tail_calibrator = load_tail_calibrator()
        if tail_calibrator is not None and (
            MERID_CALIBRATION_CAP_FULL_RANGE
            or yes_entry < MERID_TAIL_CALIBRATION_PRICE_FLOOR
        ):
            tail_calibration_yes_configured = True
            tail_cap_yes_reason = "real_curve"
            # Two-sided recalibration: caps over-confidence and, only when the
            # bucket clears the evidence gates, lifts under-confidence.  Falls
            # back to cap-only when MERID_RECAL_TWO_SIDED is off or the bucket
            # lacks per-knot counts.  The 0.15 deviation guard below still
            # binds any upward move (lift cap is 0.10).
            p_yes_for_yes = tail_calibrator.adjust_p_yes(p_yes_for_yes, yes_entry, asset=asset)
            if abs(p_yes_for_yes - p_yes_for_yes_pre_cap) > 1e-9:
                tail_calibration_yes_applied = True
    # Kalshi venue-invariant [0.05, 0.95] so the downstream order router does
    # not reject high-confidence signals as invalid_model_prob.  Settlement
    # lane: the distribution's banked-sample probability is the honest claim —
    # the 0.95 cap made a 0.9999 in-window certainty read as -4c edge at a 99c
    # ask — so the lane applies its own ceiling (still <1.0).
    _lane_p_hi = MERID_SETTLEMENT_LANE_P_CAP if settlement_lane else 0.95
    # 2026-10-17: pinned-favorite window needs headroom above 0.95 — a 92-98c
    # entry requires p_selected >= price + reserves, unreachable under the
    # flat 0.95 cap (max claimable gross at 92c = 3c < reserve stack).  The
    # router validates the lane-aware cap for decision_lane=pinned_fav.
    try:
        from merid.prediction import directional_regime as _dr_pf_cap
        if not settlement_lane and _dr_pf_cap.pinned_fav_enabled() and (
            _dr_pf_cap.pinned_fav_band_match(yes_entry * 100.0)
            or _dr_pf_cap.pinned_fav_band_match(no_entry * 100.0)
        ):
            _lane_p_hi = max(
                _lane_p_hi,
                float(os.environ.get("MERID_PINNED_FAV_P_CAP", "0.99")),
            )
    except Exception:
        pass
    _lane_p_lo = 1.0 - _lane_p_hi
    p_yes_for_yes = max(_lane_p_lo, min(_lane_p_hi, p_yes_for_yes))
    p_no_for_yes = 1.0 - p_yes_for_yes
    indicators["fe_post_tail_p_yes"] = p_yes_for_yes

    # NO-held curve: calibrate p_no if NO is in the cheap tail.
    # The NO curve in the calibration file is currently a dual, so this is a
    # stop-gap until a real NO tail curve is refit from NO-held records.
    # 2026-08-30: To avoid over-correcting moderate NO beliefs, only apply the
    # dual NO cap when the raw NO model probability is itself in the cheap-tail
    # region (below MERID_TAIL_CALIBRATION_NO_DUAL_RAW_FLOOR).  A real NO curve
    # (no_curve_is_dual=False) is applied unconditionally in the cheap-price tail.
    p_no_for_no_pre_cap = p_no_for_no
    tail_cap_no_reason = "none"
    tail_calibration_no_configured = False
    tail_calibration_no_applied = False
    tail_calibration_no_weight = 0.0
    if MERID_TAIL_CALIBRATION_ENABLED and not settlement_lane:
        tail_calibrator = load_tail_calibrator()
        # 2026-09-25: the real NO curve (non-dual) applies at any held price;
        # a dual NO curve remains a tail-only stop-gap.
        _no_cap_in_scope = tail_calibrator is not None and (
            no_entry < MERID_TAIL_CALIBRATION_PRICE_FLOOR
            or (
                MERID_CALIBRATION_CAP_FULL_RANGE
                and not tail_calibrator.no_curve_is_dual
            )
        )
        if _no_cap_in_scope:
            tail_calibration_no_configured = True
            if tail_calibrator.no_curve_is_dual:
                tail_calibration_no_weight = _dual_tail_shrinkage_weight(p_no_for_no)
                calibrated_no = tail_calibrator.cap_p_no(p_no_for_no, no_entry, asset=asset)
                p_no_for_no = p_no_for_no + tail_calibration_no_weight * (
                    calibrated_no - p_no_for_no
                )
                tail_cap_no_reason = "dual_continuous_shrinkage"
                if abs(p_no_for_no - p_no_for_no_pre_cap) > 1e-9:
                    tail_calibration_no_applied = True
                logger.info(
                    "[TAIL-CALIBRATION-NO-DUAL] asset=%s ticker=%s no_entry=%.3f "
                    "raw_p_no=%.3f weight=%.4f calibrated_p_no=%.3f",
                    asset, ticker, no_entry, p_no_for_no_pre_cap,
                    tail_calibration_no_weight, p_no_for_no,
                )
            else:
                tail_cap_no_reason = "real_curve"
                # Real (non-dual) NO curve: two-sided adjust.  The provisional
                # dual path above stays cap-only — it is a derived mirror, not
                # real NO-held evidence, so it must not lift.
                p_no_for_no = tail_calibrator.adjust_p_no(p_no_for_no, no_entry, asset=asset)
                if abs(p_no_for_no - p_no_for_no_pre_cap) > 1e-9:
                    tail_calibration_no_applied = True
    p_no_for_no = max(_lane_p_lo, min(_lane_p_hi, p_no_for_no))
    p_yes_for_no = 1.0 - p_no_for_no
    indicators["fe_post_tail_p_no_for_no"] = p_no_for_no


    # 2026-10-15 (FIX 14): streaming calibration overlay.  The artifact cap
    # is only as fresh as its last manual refit; the streaming state updates
    # on every settlement from the merged fill+veto cohort.  Applied as a
    # tighten-only bound on the artifact-capped claim (never inflates, so
    # the deviation guard's semantics are preserved), per asset x side x
    # price x TTE with PAV monotonicity over the price axis.  The settlement
    # lane keeps its own in-window probability ceiling.
    _stream_bound_yes = None
    _stream_bound_no = None
    _stream_bound_src_yes = None
    _stream_bound_src_no = None
    if not settlement_lane:
        try:
            from merid.prediction import streaming_calibration as _sc
            _bnd_yes = _sc.streaming_bound_detail(
                asset, "yes", yes_entry * 100.0, seconds_to_expiry
            )
            _bnd_no = _sc.streaming_bound_detail(
                asset, "no", no_entry * 100.0, seconds_to_expiry
            )
            _stream_bound_yes = (_bnd_yes or {}).get("bound")
            _stream_bound_no = (_bnd_no or {}).get("bound")
            _stream_bound_src_yes = (_bnd_yes or {}).get("source")
            _stream_bound_src_no = (_bnd_no or {}).get("source")
            if _stream_bound_yes is not None and p_yes_for_yes > _stream_bound_yes:
                p_yes_for_yes = _stream_bound_yes
                p_no_for_yes = 1.0 - p_yes_for_yes
            if _stream_bound_no is not None and p_no_for_no > _stream_bound_no:
                p_no_for_no = _stream_bound_no
                p_yes_for_no = 1.0 - p_no_for_no
        except Exception:
            _stream_bound_yes = _stream_bound_no = None
            _stream_bound_src_yes = _stream_bound_src_no = None
    indicators["streaming_cal_bound_yes"] = _stream_bound_yes
    indicators["streaming_cal_bound_no"] = _stream_bound_no
    indicators["streaming_cal_bound_source_yes"] = _stream_bound_src_yes
    indicators["streaming_cal_bound_source_no"] = _stream_bound_src_no
    indicators["streaming_cal_applied"] = bool(
        _stream_bound_yes is not None or _stream_bound_no is not None
    )

    # 2026-12-18: pinned-fav early-cohort probability floor.  The pooled
    # tail artifact blends every TTE, so it cannot represent the exact
    # cohort the lane now owns: YES 91-96c first-touched at TTE 600-719s,
    # which the dense Dec-2026 route-matched first-touch panel measured at
    # 150/151 wins (99.3%, +5.6c mean net edge at the executable ask,
    # positive in every asset and on every day but one).  The point-in-time
    # model cannot see this edge — pin-formed markets are volatility-
    # selected, so production evals price the cohort at p ~= price and veto
    # every candidate no_positive_executable_edge (rejected_candidates
    # 2026-12-18T00:03: BTC YES@94.1 p=0.946 netev -1.7c).  Inside the exact
    # armed cohort — env band, env TTE window, YES side scope, not cell-
    # excluded — the measured base rate is the honest prior; 0.97 is the
    # conservative 95% binomial lower bound of 150/151 further discounted
    # for the pin-reformation caveat (a market that broke and re-formed the
    # pin is not the first-touch distribution).  Applied AFTER the streaming
    # overlay: within the exact cohort the first-touch measurement is the
    # authoritative evidence — the pooled streaming cells blend mid/late-
    # window entries outside the cohort, and once the lane trades they fill
    # with the lane's own fills, which cannot independently validate it.
    # Outside the cohort the tighten-only streaming invariant is untouched.
    # Downstream layers still bind: the lane EV floor gates admission and
    # orbiter/momentum/spike guards veto oscillating pins.
    # Taker/ask basis only: the first-touch panel measured the executable
    # ask — resting-bid maker fills are a different (adversely selected)
    # distribution the evidence does not speak for.  Outside the exact
    # cohort nothing changes.  0 disables (default).
    try:
        _pf_cohort_prior = float(
            os.environ.get("MERID_PINNED_FAV_COHORT_PRIOR_P", "0") or 0.0
        )
    except Exception:
        _pf_cohort_prior = 0.0
    if (
        _pf_cohort_prior > 0.0
        and not settlement_lane
        and yes_entry > 0
        and entry_price_basis != "bid"
    ):
        try:
            from merid.prediction import directional_regime as _dr_cohort

            _pf_in_cohort = (
                _dr_cohort.pinned_fav_enabled()
                and "yes" in _dr_cohort.pinned_fav_sides()
                and _dr_cohort.pinned_fav_band_match(yes_entry * 100.0)
                and seconds_to_expiry is not None
                and _dr_cohort._pinned_fav_min_tte()
                <= float(seconds_to_expiry)
                <= _dr_cohort._pinned_fav_max_tte()
                and not _dr_cohort._pinned_fav_cell_excluded("yes", asset)
            )
        except Exception:
            _pf_in_cohort = False
        # Raw-model agreement floor: a market priced 91-96c while the
        # point-in-time model reads a coin flip is not a pin — it is a
        # knife-edge the market has not repriced yet.  The evidence base
        # decomposes clean down to raw p 0.8-0.9 (n=46, 100% win, +7.14c),
        # so 0.75 keeps every validated cell while refusing the
        # masquerading coin flip.  0 disables the floor.
        try:
            _pf_prior_min_raw = float(
                os.environ.get(
                    "MERID_PINNED_FAV_COHORT_PRIOR_MIN_RAW_P", "0.75"
                ) or 0.0
            )
        except Exception:
            _pf_prior_min_raw = 0.0
        if (
            _pf_in_cohort
            and p_yes_raw is not None
            and float(p_yes_raw) < _pf_prior_min_raw
        ):
            indicators["pinned_cohort_prior_suppressed"] = {
                "raw_p": round(float(p_yes_raw), 5),
                "floor": _pf_prior_min_raw,
                "reason": "knife_edge_not_pin",
            }
            _pf_in_cohort = False
        if _pf_in_cohort:
            # Membership is recorded independent of whether the lift was
            # needed: the reserve-parity waiver and evidence exemptions
            # key on cohort membership, not on the direction of the
            # adjustment — the empirical base rate governs the exact
            # cohort either way.
            indicators["pinned_cohort_member"] = True
        if _pf_in_cohort and p_yes_for_yes < _pf_cohort_prior:
            indicators["pinned_cohort_prior"] = {
                "pre_p": round(float(p_yes_for_yes), 5),
                "prior_p": _pf_cohort_prior,
                "basis": "yes91-96_tte600-719_firsttouch_150w/151",
            }
            p_yes_for_yes = _pf_cohort_prior
            p_no_for_yes = 1.0 - p_yes_for_yes

    # 2026-12-18: cheap-NO weak-favorite-fade cohort probability floor.
    # Mirror of the pinned prior above, for the lane's exact validated
    # cohort: NO 37-39c first-touched at TTE 600-899s with raw model
    # p_no >= 0.35 (the favorite is weak, not a strong pin).  Dense-panel
    # first-touch evidence: n=837, 44.0% win vs 38.1c mean ask, +4.19c/ct
    # CI[+0.82,+7.55] at the executable ask, train +4.14 / oos +4.31,
    # positive in every minute 10-14.  The pooled tail artifact dilutes
    # this TTE-conditional edge across the toxic late/mid-window entries
    # (its all-TTE observed rate at 38c is only ~0.40-0.42), and the raw
    # model is structurally blind: it prices the fade near fair because
    # the behavioral overpricing of weak early favorites is not a
    # diffusion phenomenon.  0.41 is the Wilson 95% lower bound of the
    # 44.0%/n=837 base rate — estimation uncertainty is priced into the
    # probability itself rather than charged again as a model-form
    # reserve.  Applied after the streaming overlay for the same reason
    # as the pinned prior: the pooled streaming cells mix out-of-cohort
    # populations and cannot independently validate a cohort whose only
    # fills are the lane's own.  Per-asset graduation is measured by the
    # probe itself.  0 disables (default).
    try:
        _cn_cohort_prior = float(
            os.environ.get("MERID_CHEAP_NO_COHORT_PRIOR_P", "0") or 0.0
        )
    except Exception:
        _cn_cohort_prior = 0.0
    if _cn_cohort_prior > 0.0 and not settlement_lane and no_entry > 0:
        try:
            from merid.prediction import drift_lane as _dl_cohort

            _cn_raw_no = 1.0 - float(p_yes_raw)
            _cn_in_cohort = (
                _dl_cohort.cheap_no_enabled()
                and str(asset).upper() in _dl_cohort.cheap_no_assets()
                and _dl_cohort.cheap_no_band_match(no_entry * 100.0)
                and seconds_to_expiry is not None
                and float(seconds_to_expiry) >= _dl_cohort.cheap_no_tte_min_s()
                and _cn_raw_no >= _dl_cohort.cheap_no_min_model_p()
            )
        except Exception:
            _cn_in_cohort = False
        if _cn_in_cohort:
            indicators["cheap_no_cohort_member"] = True
        if _cn_in_cohort and p_no_for_no < _cn_cohort_prior:
            indicators["cheap_no_cohort_prior"] = {
                "pre_p": round(float(p_no_for_no), 5),
                "prior_p": _cn_cohort_prior,
                "basis": "no37-39_tte600-899_pm035_firsttouch_n837",
            }
            p_no_for_no = _cn_cohort_prior
            p_yes_for_no = 1.0 - p_no_for_no
    indicators["fe_post_stream_p_yes"] = p_yes_for_yes
    indicators["fe_post_stream_p_no_for_no"] = p_no_for_no
    # Final canonical pre-admission probabilities: the drift reserve,
    # deviation guard, and edge gates below never modify them again.
    indicators["fe_final_p_yes"] = p_yes_for_yes
    indicators["fe_final_p_no_for_no"] = p_no_for_no
    # 2026-11-19 (coherence telemetry): the per-side calibration stack —
    # independent tail curves plus tighten-only streaming bounds applied
    # after EPC — can leave the two candidates' final probabilities
    # non-complementary.  Record the residual and label the semantics:
    # these are side-calibrated bounded estimates, not a guaranteed
    # coherent forecast pair.
    indicators["probability_complement_residual"] = (
        float(p_yes_for_yes) + float(p_no_for_no) - 1.0
    )
    indicators["probability_semantics"] = "side_calibrated_bounds"

    # 2026-10-15 (FIX 15): calibration-drift alarm.  A cell whose CUSUM of
    # (claim - outcome) trips the threshold carries systematic overconfidence
    # — charge an extra risk reserve on the drifted side until fresh
    # agreement lets the accumulator decay back below the threshold.
    _drift_alarm_yes = None
    _drift_alarm_no = None
    _drift_reserve = float(
        os.environ.get("MERID_DRIFT_ALARM_RESERVE_CENTS", "2.0")
    ) / 100.0
    if not settlement_lane and _drift_reserve > 0.0:
        try:
            from merid.prediction import streaming_calibration as _sc_d
            _drift_alarm_yes = _sc_d.drift_alarm(
                asset, "yes", yes_entry * 100.0, seconds_to_expiry
            )
            _drift_alarm_no = _sc_d.drift_alarm(
                asset, "no", no_entry * 100.0, seconds_to_expiry
            )
        except Exception:
            _drift_alarm_yes = _drift_alarm_no = None
    # 2026-10-16 (no-trade audit): when the streaming bound came from the
    # candidate's OWN exact slice, an "over" alarm on that cell was already
    # priced twice upstream — the alarmed cell contributes its shrunk mean
    # with NO honesty buffer and drags the isotonic cap down.  Charging the
    # flat reserve on top triple-counts the same residual evidence.  The
    # reserve remains for the pooled/unmeasured paths, where the bound is
    # alarm-blind (pooled aggregates carry no cusum_hi).
    _drift_res_yes = (
        _drift_reserve
        if (_drift_alarm_yes or {}).get("direction") == "over"
        and _stream_bound_src_yes != "exact"
        else 0.0
    )
    _drift_res_no = (
        _drift_reserve
        if (_drift_alarm_no or {}).get("direction") == "over"
        and _stream_bound_src_no != "exact"
        else 0.0
    )
    indicators["yes_drift_alarm"] = _drift_alarm_yes
    indicators["no_drift_alarm"] = _drift_alarm_no
    indicators["yes_drift_reserve_cents"] = _drift_res_yes * 100.0
    indicators["no_drift_reserve_cents"] = _drift_res_no * 100.0

    # Deviation guard: fail-closed on probability INFLATION only, outside the
    # cheap tail.  A large upward move from the raw model probability on a
    # non-tail held side is a calibration-inflation red flag (model-market
    # divergence the anchor must not silently override).  Downward moves are
    # data-driven (market anchor and the observed-rate cap, now applied at all
    # prices) and are legitimate.  In the tail the observed-rate cap already
    # bounds the final value, so large moves remain exempt as before.
    # The threshold is configurable; default 0.15.
    tail_calibration_deviation_guard = float(
        os.environ.get("MERID_TAIL_CALIBRATION_DEVIATION_GUARD", "0.15")
    )
    yes_deviation = abs(p_yes_for_yes - p_yes_raw)
    no_deviation = abs(p_no_for_no - p_no_raw)
    yes_in_tail = yes_entry < MERID_TAIL_CALIBRATION_PRICE_FLOOR
    no_in_tail = no_entry < MERID_TAIL_CALIBRATION_PRICE_FLOOR

    tail_guard_violation_yes = False
    tail_guard_violation_no = False
    # 2026-12-18: cohort-prior exemption.  When a lane cohort prior supplies
    # the side's probability, the lift over the raw model is a deliberate,
    # evidence-based replacement — the exact phenomenon this guard exists to
    # catch is silent calibration inflation of a *model* claim, and the
    # cohort prior is not a model claim.  The guard still binds everywhere
    # the prior does not apply.
    _cohort_prior_yes = bool(indicators.get("pinned_cohort_member"))
    _cohort_prior_no = bool(indicators.get("cheap_no_cohort_member"))
    if (
        yes_entry > 0
        and (p_yes_for_yes - p_yes_raw) > tail_calibration_deviation_guard
        and not yes_in_tail
        and not _cohort_prior_yes
    ):
        tail_guard_violation_yes = True
        logger.warning(
            "[TAIL-CALIBRATION-GUARD] asset=%s ticker=%s YES held_price=%.2f not in tail; "
            "p_yes inflated %.3f beyond guard %.3f (raw_p_yes=%.3f, final_p_yes=%.3f)",
            asset, ticker, yes_entry, p_yes_for_yes - p_yes_raw,
            tail_calibration_deviation_guard, p_yes_raw, p_yes_for_yes,
        )
    if (
        no_entry > 0
        and (p_no_for_no - p_no_raw) > tail_calibration_deviation_guard
        and not no_in_tail
        and not _cohort_prior_no
    ):
        tail_guard_violation_no = True
        logger.warning(
            "[TAIL-CALIBRATION-GUARD] asset=%s ticker=%s NO held_price=%.2f not in tail; "
            "p_no inflated %.3f beyond guard %.3f (raw_p_no=%.3f, final_p_no=%.3f)",
            asset, ticker, no_entry, p_no_for_no - p_no_raw,
            tail_calibration_deviation_guard, p_no_raw, p_no_for_no,
        )

    indicators.update({
        "p_yes_raw": p_yes_raw,
        "p_no_raw": p_no_raw,
        "p_yes_for_yes": p_yes_for_yes,
        "p_no_for_yes": p_no_for_yes,
        "p_yes_for_no": p_yes_for_no,
        "p_no_for_no": p_no_for_no,
        "p_yes_for_yes_pre_cap": p_yes_for_yes_pre_cap,
        "p_no_for_no_pre_cap": p_no_for_no_pre_cap,
        "tail_cap_yes": tail_calibration_yes_applied,
        "tail_cap_no": tail_calibration_no_applied,
        "tail_cap_yes_reason": tail_cap_yes_reason,
        "tail_cap_no_reason": tail_cap_no_reason,
        "tail_calibration_yes_configured": tail_calibration_yes_configured,
        "tail_calibration_yes_applied": tail_calibration_yes_applied,
        "tail_calibration_no_configured": tail_calibration_no_configured,
        "tail_calibration_no_applied": tail_calibration_no_applied,
        "tail_calibration_yes_reason": tail_cap_yes_reason,
        "tail_calibration_no_reason": tail_cap_no_reason,
        "tail_deviation_yes": yes_deviation,
        "tail_deviation_no": no_deviation,
        "tail_deviation_guard": tail_calibration_deviation_guard,
        "tail_guard_violation_yes": tail_guard_violation_yes,
        "tail_guard_violation_no": tail_guard_violation_no,
        "tail_calibration_no_dual_raw_floor": MERID_TAIL_CALIBRATION_NO_DUAL_RAW_FLOOR,
        "tail_calibration_no_dual_transition": MERID_TAIL_CALIBRATION_NO_DUAL_TRANSITION,
        "tail_calibration_no_weight": tail_calibration_no_weight,
        "tail_calibration_provenance": (
            {
                "n_trades": int(getattr(tail_calibrator, "n_trades", 0)),
                "buffer": float(getattr(tail_calibrator, "buffer", 0.0)),
                "metadata": dict(getattr(tail_calibrator, "metadata", {}) or {}),
                "no_curve_is_dual": bool(getattr(tail_calibrator, "no_curve_is_dual", False)),
                "yes_bucket_count": len(getattr(tail_calibrator, "yes_held_prices", []) or []),
                "no_bucket_count": len(getattr(tail_calibrator, "no_held_prices", []) or []),
            }
            if tail_calibrator is not None
            else None
        ),
    })

    fee = fee_per_contract_cents / 100.0

    # 2026-09-25: Calibration evidence floor.  A held-side price cell is only
    # tradeable when the observed win rate at that price clears
    # price + entry_fee + margin.  This gate depends only on the artifact and
    # the executable quote — no model inputs — so cell eligibility is static
    # between refits.  A dual NO curve carries no independent evidence and
    # does not gate.
    yes_evidence_ok = True
    no_evidence_ok = True
    yes_evidence_reason: Optional[str] = None
    no_evidence_reason: Optional[str] = None
    if tail_calibrator is not None and MERID_CALIBRATION_CAP_FULL_RANGE and not settlement_lane:
        _ev_floor_yes = yes_entry + fee + MERID_CALIBRATION_EVIDENCE_MARGIN
        _ev_floor_no = no_entry + fee + MERID_CALIBRATION_EVIDENCE_MARGIN
        yes_evidence_ok = yes_entry <= 0 or (
            tail_calibrator.p_yes(yes_entry, asset=asset) >= _ev_floor_yes
        )
        no_evidence_ok = no_entry <= 0 or (
            tail_calibrator.no_curve_is_dual
            or tail_calibrator.p_no(no_entry, asset=asset) >= _ev_floor_no
        )
        # 2026-10-17: pinned-fav window exemption.  The static artifact
        # blends every TTE — including the sub-300s tail where pinned
        # favorites genuinely lose (settlement-approaching stale pins) —
        # so its pooled 92-94c curve reads adverse (obs ~0.91 vs price
        # 0.93) even though the TTE>=300s cohort the lane admits measured
        # +1.9..+7.3c/contract.  Inside the armed lane window this gate's
        # pooled-stale basis is exactly what the bounded probe exists to
        # re-measure at the right TTE granularity; the fresh TTE-keyed
        # cell evidence in evidence_policy.evaluate() still blocks
        # measured-adverse posteriors (lcb_ev < 0), and the curve still
        # caps p_selected conservatively.  Telemetry keeps both the
        # observed rate and the would-be verdict.
        try:
            from merid.prediction import directional_regime as _dr_cal
            _pf_yes = (
                _dr_cal.pinned_fav_enabled()
                and _dr_cal.pinned_fav_band_match(yes_entry * 100.0)
            )
            _pf_no = (
                _dr_cal.pinned_fav_enabled()
                and _dr_cal.pinned_fav_band_match(no_entry * 100.0)
            )
        except Exception:
            _pf_yes = _pf_no = False
        if _pf_yes and not yes_evidence_ok:
            indicators["calibration_evidence_pinned_bypass_yes"] = {
                "obs": tail_calibrator.p_yes(yes_entry, asset=asset),
                "floor": _ev_floor_yes,
            }
            yes_evidence_ok = True
            yes_evidence_reason = None
        if _pf_no and not no_evidence_ok:
            indicators["calibration_evidence_pinned_bypass_no"] = {
                "obs": tail_calibrator.p_no(no_entry, asset=asset),
                "floor": _ev_floor_no,
            }
            no_evidence_ok = True
            no_evidence_reason = None
        # 2026-12-18: cheap-NO cohort mirror of the pinned exemption above.
        # The static artifact's pooled NO curve at 37-39c blends every TTE
        # and entry type — including the toxic mid-window first touches —
        # so its all-TTE observed rate (~0.40-0.42) straddles the floor
        # even though the TTE 600-899s weak-pin cohort the lane admits
        # measured 44.0%/+4.19c CI-positive at the executable ask.  Same
        # remedy: inside the exact armed cohort the lane's route-matched
        # first-touch evidence is the admission basis; TTE-keyed cell
        # evidence and the curve cap still bind.  Telemetry keeps the
        # would-be verdict.
        _cn_no = False
        try:
            from merid.prediction import drift_lane as _dl_cal
            _cn_no = bool(
                _dl_cal.cheap_no_enabled()
                and str(asset).upper() in _dl_cal.cheap_no_assets()
                and _dl_cal.cheap_no_entry_basis() == "ask"
                and _dl_cal.cheap_no_band_match(no_entry * 100.0)
                and seconds_to_expiry is not None
                and float(seconds_to_expiry) >= _dl_cal.cheap_no_tte_min_s()
            )
        except Exception:
            _cn_no = False
        if _cn_no and not no_evidence_ok:
            indicators["calibration_evidence_cheap_no_bypass"] = {
                "obs": tail_calibrator.p_no(no_entry, asset=asset),
                "floor": _ev_floor_no,
            }
            no_evidence_ok = True
            no_evidence_reason = None
        indicators.update({
            "calibration_evidence_floor_yes": _ev_floor_yes,
            "calibration_evidence_floor_no": _ev_floor_no,
            "calibration_evidence_obs_yes": tail_calibrator.p_yes(yes_entry, asset=asset),
            "calibration_evidence_obs_no": tail_calibrator.p_no(no_entry, asset=asset),
            "calibration_evidence_scope": (
                "asset" if tail_calibrator.has_asset_curve(asset) else "pooled"
            ),
            "calibration_evidence_yes": yes_evidence_ok,
            "calibration_evidence_no": no_evidence_ok,
        })
        if not yes_evidence_ok:
            yes_evidence_reason = "calibration_evidence_yes"
        if not no_evidence_ok:
            no_evidence_reason = "calibration_evidence_no"

    # 2026-09-23: settlement-convergence entries hold to settlement — there is
    # no exit order and no exit fee inside the final minute, so the reserve is
    # zero rather than a phantom taker exit.  (Dataset: hold-to-settlement
    # beats any timed exit on this product; charging an exit that cannot
    # happen suppresses real edge.)
    # 2026-09-27: identical reasoning when the operator disabled the exit
    # policy outright — every entry holds to settlement, so no exit fee can
    # ever be incurred.  Charging it understates net edge by ~1.6c/contract.
    # 2026-10-05: the exit reserve is the *expected* liquidation cost under
    # the active exit policy, not a full taker fee charged at certainty.
    # Settlement-lane / exit-disabled entries still reserve zero; ev_gated
    # entries reserve p_trigger * fee (see MERID_EXPECTED_EXIT_* constants).
    expected_exit_cost_yes, _exit_class_yes, _exit_p_yes = _expected_exit_cost(
        yes_entry, fee, settlement_lane
    )
    expected_exit_cost_no, _exit_class_no, _exit_p_no = _expected_exit_cost(
        no_entry, fee, settlement_lane
    )
    indicators.update({
        "yes_exit_policy_class": _exit_class_yes,
        "no_exit_policy_class": _exit_class_no,
        "yes_exit_trigger_prob": _exit_p_yes,
        "no_exit_trigger_prob": _exit_p_no,
        "yes_exit_cost_method": (
            "p_trigger_x_taker_fee" if _exit_p_yes > 0.0 else "none"
        ),
        "no_exit_cost_method": (
            "p_trigger_x_taker_fee" if _exit_p_no > 0.0 else "none"
        ),
    })

    model_risk_reserve = _compute_model_risk_reserve(
        model_uncertainty, data_quality, regime, seconds_to_expiry,
        settlement_lane=settlement_lane,
    )

    # 2026-10-15 (FIX 12): measured calibration gap.  The heuristic bumps
    # above cover *input* quality; the artifact's calibration_monitor bins
    # measure the residual output error per asset x calibrated-p decile on
    # the merged fill+veto cohort.  Charge the demonstrated overconfidence
    # of the exact bin each side quotes into that side's reserve — the 2-5pp
    # underdog inflation is what manufactured the phantom edge the
    # directional gate now also vetoes.
    _calib_gap_yes = 0.0
    _calib_gap_no = 0.0
    try:
        _cal_ev = _load_live_evidence()
    except Exception:
        _cal_ev = None
    _calib_gap_yes = evidence_policy.calibration_gap_frac(
        _cal_ev, asset, p_yes_for_yes
    )
    _calib_gap_no = evidence_policy.calibration_gap_frac(
        _cal_ev, asset, p_no_for_no
    )
    indicators["yes_calibration_gap_cents"] = _calib_gap_yes * 100.0
    indicators["no_calibration_gap_cents"] = _calib_gap_no * 100.0

    # 2026-10-25 (EV-reconciliation provenance): fingerprint the exact
    # artifact bytes the reserve stack consumed.  The artifact is rebuilt in
    # place on each settlement, so a decision later than a settlement reads a
    # *different* cohort — mtime+sha256 snapshot identity is the only way a
    # durable audit row can name which measured population produced each
    # charge.  Metadata only; consumed values still come from EdgeBreakdown.
    _ev_ident = _live_evidence_identity()
    _ev_mtime = _ev_ident.get("mtime") or _live_evidence_mtime()
    _ev_sha = _ev_ident.get("sha256")
    indicators["reserve_artifact_hash"] = _ev_sha
    indicators["reserve_artifact_asof"] = (
        (_cal_ev or {}).get("generated_at") or _ev_mtime
    )
    indicators["reserve_snapshot_id"] = (
        f"live_entry_evidence@{_ev_mtime}:{str(_ev_sha)[:16]}"
        if _ev_mtime is not None
        else None
    )
    indicators["reserve_estimator_version"] = (
        f"{evidence_policy.EVIDENCE_POLICY_VERSION}|giveback:exit_markouts_v1|"
        f"impl:evidence_q75+fq_q75|bias:shrunk_gap_v1"
    )

    # 2026-10-06 (EV reconciliation): the adverse-selection reserve is the
    # realized pick-off cost of a *resting* fill — measured from the
    # provisional lane's post-only markouts.  It therefore applies only to
    # the bid-priced (maker) basis; ask-priced taker candidates never carry
    # it.  It is charged exactly once, here inside each side's EdgeBreakdown
    # (max of the caller's lane prior and the measured estimate), so the
    # margin gate, the p_selected cost-basis floor, the pi* hurdle, the
    # authoritative EV gate and the audit side_ev rows all consume the same
    # number.  Previously the EV gate recomputed it post-selection for every
    # route, silently vetoing ask-priced candidates whose recorded economics
    # had never carried the charge.
    _asr_param = float(adverse_selection_reserve or 0.0)
    _asr_meas_yes = 0.0
    _asr_meas_no = 0.0
    if entry_price_basis == "bid" and seconds_to_expiry is not None:
        try:
            from merid.prediction import (
                current_build_provisional as _cbp_asr,
            )
            _asr_regime_label = getattr(directional_regime, "label", None)
            _asr_meas_yes = float(
                _cbp_asr.adverse_selection_reserve_cents(
                    asset, "yes", float(yes_entry) * 100.0,
                    float(seconds_to_expiry), regime_label=_asr_regime_label,
                )
            ) / 100.0
            _asr_meas_no = float(
                _cbp_asr.adverse_selection_reserve_cents(
                    asset, "no", float(no_entry) * 100.0,
                    float(seconds_to_expiry), regime_label=_asr_regime_label,
                )
            ) / 100.0
        except Exception:
            _asr_meas_yes = _asr_meas_no = 0.0
    if settlement_lane:
        # 2026-10-27: Settlement convergence risk is pure distribution tail loss
        # (charged downstream via _lane_mrr); markout pick-off cost does not
        # apply to arithmetic banked samples converging to $1 or $0.
        _asr_yes = 0.0
        _asr_no = 0.0
    else:
        _asr_yes = max(_asr_param, _asr_meas_yes)
        _asr_no = max(_asr_param, _asr_meas_no)
    indicators["yes_adverse_selection_measured_cents"] = _asr_meas_yes * 100.0
    indicators["no_adverse_selection_measured_cents"] = _asr_meas_no * 100.0

    # 2026-10-15 (FIX 11): policy-aware EV — measured profit-exit give-back.
    # The {0,100} settlement edge overstates what the armed exit policy can
    # return: a triggered TP/lock sells below the settlement payoff.  Charge
    # each side p_trigger * E[max(0,-markout_60s) | profit exit], measured
    # from logs/exit_markouts.jsonl per asset (global fallback).
    _giveback_per_trigger = 0.0
    _gb_prov: Dict[str, Any] = {"key": None, "n": 0, "mean_cents": None}
    try:
        from merid.prediction import exit_giveback as _xg
        _giveback_per_trigger = float(_xg.giveback_per_trigger_cents(asset)) / 100.0
        try:
            _gb_prov = _xg.giveback_provenance(asset)
        except Exception:
            _gb_prov = {"key": None, "n": 0, "mean_cents": None}
    except Exception:
        _giveback_per_trigger = 0.0
    _policy_gb_yes = _exit_p_yes * _giveback_per_trigger
    _policy_gb_no = _exit_p_no * _giveback_per_trigger
    indicators["yes_policy_giveback_cents"] = _policy_gb_yes * 100.0
    indicators["no_policy_giveback_cents"] = _policy_gb_no * 100.0
    indicators["policy_giveback_per_trigger_cents"] = _giveback_per_trigger * 100.0

    # 2026-10-15 (FIX 13): implementation shortfall — the realized gap
    # between the executable price the EV assumed and the price the
    # exchange actually filled at, per asset x side x price-basis.  The
    # ASR charges *post-fill* markout drift on resting fills; this charges
    # the decision->fill leg itself (taker latency slippage on the ask
    # basis, quote drift between decision and order landing on the bid
    # basis) — a disjoint, previously uncharged cost.
    _impl_sf_yes = 0.0
    _impl_sf_no = 0.0
    _impl_prov_yes: Dict[str, Any] = {"key": None, "n": 0, "q75_cents": None}
    _impl_prov_no: Dict[str, Any] = {"key": None, "n": 0, "q75_cents": None}
    _fq_prov_yes: Dict[str, Any] = {"key": None, "n": 0, "q75": None}
    _fq_prov_no: Dict[str, Any] = {"key": None, "n": 0, "q75": None}
    try:
        # fill_quality.jsonl only observes post-only (bid-basis) fills; on
        # that basis its near-real-time Q75 merges with the audit cohort.
        _impl_log_yes = _impl_log_no = None
        if entry_price_basis == "bid":
            try:
                from merid.execution.fill_quality_tracker import (
                    measured_impl_shortfall_cents as _fq_impl,
                    measured_impl_shortfall_provenance as _fq_prov,
                )
                _impl_log_yes = _fq_impl(asset, "yes", "bid")
                _impl_log_no = _fq_impl(asset, "no", "bid")
                try:
                    _fq_prov_yes = _fq_prov(asset, "yes", "bid")
                    _fq_prov_no = _fq_prov(asset, "no", "bid")
                except Exception:
                    pass
            except Exception:
                _impl_log_yes = _impl_log_no = None
        _impl_prov_yes = evidence_policy.implementation_shortfall_provenance(
            _cal_ev, asset, "yes", entry_price_basis
        )
        _impl_prov_no = evidence_policy.implementation_shortfall_provenance(
            _cal_ev, asset, "no", entry_price_basis
        )
        _impl_sf_yes = evidence_policy.implementation_shortfall_cents(
            _cal_ev, asset, "yes", entry_price_basis,
            fill_quality_meas=_impl_log_yes,
        ) / 100.0
        _impl_sf_no = evidence_policy.implementation_shortfall_cents(
            _cal_ev, asset, "no", entry_price_basis,
            fill_quality_meas=_impl_log_no,
        ) / 100.0
    except Exception:
        _impl_sf_yes = _impl_sf_no = 0.0
    indicators["yes_impl_shortfall_cents"] = _impl_sf_yes * 100.0
    indicators["no_impl_shortfall_cents"] = _impl_sf_no * 100.0

    # 2026-10-16: measured claim-vs-realized edge bias.  The artifact's
    # edge_bias block tracks ``expected_net_ev - cf_pnl`` per
    # asset x side x entry-source on fills *and* vetoed evals — the honest
    # selection-bias term a flat reserve cannot express: over-claiming
    # cohorts (SOL, ETH-no, DOGE-no measured +6..+19c) get charged extra,
    # confidently under-claiming cohorts (ETH-yes -29c, XRP -10..-19c,
    # maker-basis DOGE-no -54c) get a bounded rebate so the argmax stops
    # ranking them beneath their over-claiming siblings.  Signed: positive
    # subtracts from net edge, negative adds back.
    _bias_yes = 0.0
    _bias_no = 0.0
    _bias_prov_yes: Dict[str, Any] = {"key": None, "n_eff": 0.0, "gap_wsum": None}
    _bias_prov_no: Dict[str, Any] = {"key": None, "n_eff": 0.0, "gap_wsum": None}
    try:
        # 2026-11-22: pass the side's executable price so the lookup can
        # prefer price-banded edge_bias cohorts when
        # MERID_EDGE_BIAS_PRICE_BANDS is on (pooled keys remain the
        # fallback; flag off = byte-identical legacy behavior).
        _bias_yes = evidence_policy.edge_bias_correction_cents(
            _cal_ev, asset, "yes", entry_price_basis,
            price_cents=yes_entry * 100.0,
        ) / 100.0
        _bias_no = evidence_policy.edge_bias_correction_cents(
            _cal_ev, asset, "no", entry_price_basis,
            price_cents=no_entry * 100.0,
        ) / 100.0
        try:
            _bias_prov_yes = evidence_policy.edge_bias_provenance(
                _cal_ev, asset, "yes", entry_price_basis,
                price_cents=yes_entry * 100.0,
            )
            _bias_prov_no = evidence_policy.edge_bias_provenance(
                _cal_ev, asset, "no", entry_price_basis,
                price_cents=no_entry * 100.0,
            )
        except Exception:
            pass
    except Exception:
        _bias_yes = _bias_no = 0.0
    indicators["yes_edge_bias_correction_cents"] = _bias_yes * 100.0
    indicators["no_edge_bias_correction_cents"] = _bias_no * 100.0

    if settlement_lane:
        # 2026-11-22 (settlement-lane reserve parity): the lane claims the
        # banked-sample settlement distribution and holds to expiry — it
        # never pays an active-trading exit, never eats a resting-fill
        # markout, and never makes a live-model EV claim.  implementation_
        # shortfall and edge_bias are measured on exactly those cohorts
        # (taker latency slippage, live-model claim-vs-realized bias of
        # +6..+19c on over-claiming assets) and double-charge costs the
        # lane's own empirical bound + tail-loss reserve already price.
        # Charging them pushed every favored-side candidate net_edge<=0 ->
        # no_positive_executable_edge.  Indicators above still record the
        # would-be charges for audit; only the breakdown inputs are zeroed.
        _impl_sf_yes = _impl_sf_no = 0.0
        _bias_yes = _bias_no = 0.0
        indicators["settlement_lane_impl_sf_zeroed"] = True
        indicators["settlement_lane_edge_bias_zeroed"] = True

    # 2026-10-25 (EV-reconciliation provenance): name the exact measured
    # cohorts each hidden reserve consumed — the missing 2.92c class of bug
    # only reconstructs when giveback/impl/bias each carry their source key
    # and sample size.  Metadata only; breakdown values are unchanged.
    for _pfx, _gbp, _ip, _fp, _bp in (
        ("yes", _gb_prov, _impl_prov_yes, _fq_prov_yes, _bias_prov_yes),
        ("no", _gb_prov, _impl_prov_no, _fq_prov_no, _bias_prov_no),
    ):
        indicators[f"{_pfx}_reserve_cohort_key"] = json.dumps({
            "giveback": _gbp.get("key"),
            "impl_evidence": _ip.get("key"),
            "impl_fill_quality": _fp.get("key"),
            "edge_bias": _bp.get("key"),
        })
        indicators[f"{_pfx}_reserve_cohort_sample_count"] = json.dumps({
            "giveback_n": _gbp.get("n"),
            "impl_evidence_n": _ip.get("n"),
            "impl_fill_quality_n": _fp.get("n"),
            "edge_bias_n_eff": _bp.get("n_eff"),
        })

    # 2026-10-19 (settlement-lane reserve): the generic model_uncertainty +
    # calibration-gap + drift stack prices *model-form* uncertainty — but the
    # lane's claim is banked-sample arithmetic whose residual risk is the
    # favored side's expected tail loss, (1 - p_side) * entry_price.  The
    # generic stack is what silently disabled the lane live: KXXRP15M-1745
    # at tte=34s admitted NO@99c with p=0.999 (+0.9c gross) then ate a 4.17c
    # model_risk_reserve -> -4.34c net vs the lane's 0.75c bound, and every
    # settlement admission dies the same way.  For the favored side only,
    # replace the stack with the distribution's own tail loss.
    # 2026-11-29 (Bayesian LCB mode): replace static reserve stacking with
    # statistically principled lower confidence bound penalty (z * sigma) + calib gap.
    if MERID_ENABLE_BAYESIAN_LCB:
        _sigma_yes = max(0.005, float(model_uncertainty))
        _sigma_no = max(0.005, float(model_uncertainty))
        _lcb_res_yes = MERID_BAYESIAN_LCB_Z * _sigma_yes
        _lcb_res_no = MERID_BAYESIAN_LCB_Z * _sigma_no
        _mrr_yes = min(1.0, _lcb_res_yes + _calib_gap_yes)
        _mrr_no = min(1.0, _lcb_res_no + _calib_gap_no)
        indicators["bayesian_lcb_enabled"] = True
        indicators["yes_lcb_reserve_cents"] = round(_lcb_res_yes * 100.0, 2)
        indicators["no_lcb_reserve_cents"] = round(_lcb_res_no * 100.0, 2)
    else:
        _mrr_yes = min(1.0, model_risk_reserve + _calib_gap_yes + _drift_res_yes)
        _mrr_no = min(1.0, model_risk_reserve + _calib_gap_no + _drift_res_no)
    if settlement_lane and settlement_distribution is not None:
        try:
            _lp_raw = getattr(settlement_distribution, "p_yes_raw", None)
            # ``or 0.5`` would corrupt a legitimate p_yes_raw=0.0 (NO-favored
            # banked average) into 0.5 — flipping the favored side and the
            # tail-loss reserve onto the wrong breakdown.
            _lp = (
                float(_lp_raw)
                if _lp_raw is not None and math.isfinite(float(_lp_raw))
                else 0.5
            )
            _fav_yes = _lp >= 0.5
            _fav_p = _lp if _fav_yes else 1.0 - _lp
            _fav_entry = float(yes_entry if _fav_yes else no_entry)
            _lane_mrr = max(0.0, (1.0 - _fav_p) * _fav_entry)
            # 2026-11-22 deep-band empirical cap: the counterfactual on
            # settled evals (px>=98c, TTE<=150s, n~231/~3.5d) realized a
            # ~0.4% break rate — the banked-sample distribution's point p
            # (0.977-0.999) overstates residual risk 3-5x at the extreme
            # tail and the (1-p)*px reserve eats the entire ~1-2c gross
            # edge.  Cap the implied loss rate at the empirical band rate
            # (+>2x margin) so the reserve prices measured outcomes, not
            # model tail pessimism.  Every other gate still binds.
            if _fav_entry * 100.0 >= MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS:
                _lane_mrr = min(
                    _lane_mrr,
                    _fav_entry * MERID_SETTLEMENT_LANE_DEEP_MAX_TAIL_LOSS,
                )
            if _fav_yes:
                _mrr_yes = _lane_mrr
            else:
                _mrr_no = _lane_mrr
            indicators["settlement_lane_tail_reserve_cents"] = _lane_mrr * 100.0
        except Exception:
            pass

    # 2026-12-18 (cohort-prior reserve parity): when a lane cohort prior
    # supplies the side's probability, that prior IS the Wilson 95% lower
    # confidence bound of the exact validated cohort — estimation
    # uncertainty is already priced into the probability itself.  Charging
    # the model-form stack on top (Bayesian-LCB z*sigma, or the flat
    # model_risk_reserve, plus the calibration gap measured on the live
    # model's own output bins) double-counts the same uncertainty and
    # zeroed every validated admission in the 2026-12-18 decision probe
    # (pinned YES@92 gross +5c -> net -0.29c).  Mirrors the settlement-lane
    # parity precedent directly above: within the exact cohort the lane's
    # own empirical bound prices the risk.  Measured real costs still bind:
    # entry fee, implementation shortfall, exit giveback, edge-bias
    # correction, drift alarm, and the TTE dead-zone reserve.  Telemetry
    # records the waived amount per side.
    if not settlement_lane:
        if indicators.get("pinned_cohort_member") and _mrr_yes > 0.0:
            _waived_yes = (
                _mrr_yes if MERID_ENABLE_BAYESIAN_LCB
                else max(0.0, _mrr_yes - _drift_res_yes)
            )
            indicators["cohort_prior_mrr_waived_yes_cents"] = round(
                _waived_yes * 100.0, 3
            )
            _mrr_yes = _mrr_yes - _waived_yes
        if indicators.get("cheap_no_cohort_member") and _mrr_no > 0.0:
            _waived_no = (
                _mrr_no if MERID_ENABLE_BAYESIAN_LCB
                else max(0.0, _mrr_no - _drift_res_no)
            )
            indicators["cohort_prior_mrr_waived_no_cents"] = round(
                _waived_no * 100.0, 3
            )
            _mrr_no = _mrr_no - _waived_no

    # 2026-12-02: mid-window dead-zone reserve — settled round-trip cohort
    # (Nov28-Dec2) shows TTE ~120-600s entries are net-negative while <120s
    # and >600s are positive.  Charged as a net_edge reserve on BOTH sides
    # so thin-edge mid-window candidates fail every lane floor, not only
    # the generic bound (lane-rescue admissions bypass that bound).  Applies
    # to both sides symmetrically so argmax side-selection is unchanged.
    # Rollback: MERID_EDGE_TTE_DEADZONE_PREMIUM_CENTS=0.
    _tte_deadzone_reserve = 0.0
    if seconds_to_expiry is not None and not settlement_lane:
        try:
            _tte_s = float(seconds_to_expiry)
            if (
                _env_float("MERID_EDGE_TTE_DEADZONE_LO_S", 120.0)
                <= _tte_s
                <= _env_float("MERID_EDGE_TTE_DEADZONE_HI_S", 600.0)
            ):
                _tte_deadzone_reserve = (
                    _env_float("MERID_EDGE_TTE_DEADZONE_PREMIUM_CENTS", 2.0)
                    / 100.0
                )
        except (TypeError, ValueError):
            _tte_deadzone_reserve = 0.0
    indicators["tte_deadzone_reserve_cents"] = round(
        _tte_deadzone_reserve * 100.0, 2
    )

    yes_breakdown = compute_edge(
        p_yes=p_yes_for_yes,
        selected_side="yes",
        entry_price=yes_entry,
        entry_fee=fee,
        exit_cost_reserve=expected_exit_cost_yes,
        model_risk_reserve=_mrr_yes,
        adverse_selection_reserve=_asr_yes,
        policy_giveback_reserve=_policy_gb_yes,
        implementation_shortfall_reserve=_impl_sf_yes,
        edge_bias_correction=_bias_yes,
        tte_deadzone_reserve=_tte_deadzone_reserve,
    )
    no_breakdown = compute_edge(
        p_yes=p_yes_for_no,
        selected_side="no",
        entry_price=no_entry,
        entry_fee=fee,
        exit_cost_reserve=expected_exit_cost_no,
        adverse_selection_reserve=_asr_no,
        model_risk_reserve=_mrr_no,
        policy_giveback_reserve=_policy_gb_no,
        implementation_shortfall_reserve=_impl_sf_no,
        edge_bias_correction=_bias_no,
        tte_deadzone_reserve=_tte_deadzone_reserve,
    )

    # 2026-08-30: Fee-aware, asset-tiered, spread-aware edge threshold.
    # The threshold is evaluated per side because each side has a different
    # price and spread.  ``min_required_edge`` remains the hard global floor.
    yes_price_cents = _dollar_price_to_decimal_cents(yes_entry)
    no_price_cents = _dollar_price_to_decimal_cents(no_entry)
    _yes_edge_thr = _decompose_dynamic_min_required_edge(
        asset=asset,
        price_cents=yes_price_cents,
        side="yes",
        yes_bid_cents=yes_bid_cents,
        yes_ask_cents=yes_ask_cents,
        no_bid_cents=no_bid_cents,
        no_ask_cents=no_ask_cents,
        floor_min_required_edge=min_required_edge,
        seconds_to_expiry=seconds_to_expiry,
    )
    _no_edge_thr = _decompose_dynamic_min_required_edge(
        asset=asset,
        price_cents=no_price_cents,
        side="no",
        yes_bid_cents=yes_bid_cents,
        yes_ask_cents=yes_ask_cents,
        no_bid_cents=no_bid_cents,
        no_ask_cents=no_ask_cents,
        floor_min_required_edge=min_required_edge,
        seconds_to_expiry=seconds_to_expiry,
    )
    yes_min_edge = _yes_edge_thr.total
    no_min_edge = _no_edge_thr.total
    if settlement_lane:
        # The dynamic threshold prices live-model uncertainty; in-window the
        # distribution's own bridge variance already encodes it, so the
        # favored side pays the fixed lane hurdle instead (a 5-7c generic
        # threshold can never clear on a <=4c-max-edge high-price buy even
        # when the settlement claim is near-certain).  The unfavored side
        # keeps its dynamic bound; its ~1-p claim fails edge regardless.
        _lane_favored = "yes" if float(p_yes_raw) >= 0.5 else "no"
        # yes_min_edge/no_min_edge are dollar-denominated edge fractions
        # (thr.total, caution bumps add cents/100) — the same units
        # settlement_lane_min_edge returns, so assign directly with the
        # price-conditioned deep-band floor on the favored side's price.
        _fav_px_cents = (
            float(yes_price_cents)
            if _lane_favored == "yes"
            else float(no_price_cents)
        )
        _fav_min_edge = settlement_lane_min_edge(_fav_px_cents, _lane_favored)
        if _lane_favored == "yes":
            yes_min_edge = _fav_min_edge
        else:
            no_min_edge = _fav_min_edge
        indicators["settlement_lane_favored_side"] = _lane_favored
        indicators["settlement_lane_min_edge"] = _fav_min_edge
    if not settlement_lane and entry_price_basis == "bid":
        # 2026-11-06 counterfactual probe: inside the armed 70-89.99c window
        # the side floor goes negative (bounded-lane semantics downstream —
        # min_p, evidence, caps, structural gates all still bind).  Maker
        # basis only — the measured near-miss cohort was bid-priced; taker
        # economics at these prices were never evidenced.  A side already
        # owned by a negative-floor lane keeps its own bound.
        _yes_ev_probe = _ev_probe_neg_floor_prob(
            "yes", asset, float(yes_price_cents), float(seconds_to_expiry),
            (float(yes_breakdown.p_selected)
             - float(yes_breakdown.executable_entry_price)) * 100.0,
        )
        _no_ev_probe = _ev_probe_neg_floor_prob(
            "no", asset, float(no_price_cents), float(seconds_to_expiry),
            (float(no_breakdown.p_selected)
             - float(no_breakdown.executable_entry_price)) * 100.0,
        )
        if _yes_ev_probe != 0.0 and yes_min_edge > _yes_ev_probe:
            yes_min_edge = _yes_ev_probe
            indicators["yes_ev_probe_floor_cents"] = _yes_ev_probe * 100.0
        if _no_ev_probe != 0.0 and no_min_edge > _no_ev_probe:
            no_min_edge = _no_ev_probe
            indicators["no_ev_probe_floor_cents"] = _no_ev_probe * 100.0
    indicators["yes_min_edge"] = yes_min_edge
    indicators["no_min_edge"] = no_min_edge
    # Threshold decomposition (probability points) — lets the audit answer
    # "what reserve blocked this candidate" rather than just the total.
    for _pfx, _d in (("yes", _yes_edge_thr), ("no", _no_edge_thr)):
        indicators[f"{_pfx}_thr_base_floor_cents"] = _d.base_floor * 100.0
        indicators[f"{_pfx}_thr_global_floor_cents"] = _d.global_floor * 100.0
        indicators[f"{_pfx}_thr_asset_base_cents"] = _d.asset_base * 100.0
        indicators[f"{_pfx}_thr_convexity_cents"] = _d.convexity * 100.0
        indicators[f"{_pfx}_thr_flb_premium_cents"] = _d.flb_premium * 100.0
        indicators[f"{_pfx}_thr_band_relief_cents"] = _d.band_relief * 100.0
        indicators[f"{_pfx}_thr_clamped_floor"] = _d.clamped_floor
        indicators[f"{_pfx}_thr_clamped_ceiling"] = _d.clamped_ceiling
        indicators[f"{_pfx}_thr_cell_id"] = _d.cell_id
        indicators[f"{_pfx}_thr_cell_min_ev_cents"] = _d.cell_min_ev_cents
        indicators[f"{_pfx}_thr_cell_cap_exhausted"] = _d.cell_cap_exhausted
        # Unambiguous threshold-source fields: the formula output, the cell's
        # value, the effective enforced value, and which one authorized.
        _formula_c = (
            _d.formula_total * 100.0 if _d.formula_total is not None
            else _d.total * 100.0
        )
        indicators[f"{_pfx}_formula_required_edge_cents"] = _formula_c
        indicators[f"{_pfx}_cell_required_edge_cents"] = _d.cell_min_ev_cents
        indicators[f"{_pfx}_provisional_required_edge_cents"] = (
            _d.provisional_min_ev_cents
        )
        indicators[f"{_pfx}_effective_required_edge_cents"] = _d.total * 100.0
        indicators[f"{_pfx}_threshold_source"] = (
            "threshold_cell" if _d.cell_id is not None
            else "current_build_provisional" if _d.provisional_cell_id is not None
            else "formula"
        )
        indicators[f"{_pfx}_thr_cell_block_reason"] = _d.cell_block_reason
        indicators[f"{_pfx}_thr_prov_cell_id"] = _d.provisional_cell_id
        indicators[f"{_pfx}_thr_prov_cap_exhausted"] = (
            _d.provisional_cap_exhausted
        )
        indicators[f"{_pfx}_thr_prov_block_reason"] = _d.provisional_block_reason
        # Boundary-miss attribution: when the (asset, side) pair has cells but
        # none matched, name the exact boundary that excluded this quote so a
        # near-miss never silently falls through to the generic formula.
        if _d.cell_id is None:
            _miss_px = yes_price_cents if _pfx == "yes" else no_price_cents
            _miss = explain_cell_miss(asset, _pfx, _miss_px, seconds_to_expiry)
            if _miss and _miss != "no_cells_for_asset_side":
                indicators[f"{_pfx}_thr_cell_miss_reason"] = _miss
            if _d.provisional_cell_id is None and not cell_region_registered(
                asset, _pfx, _miss_px, seconds_to_expiry
            ):
                _pmiss = _cbp.explain_provisional_miss(
                    asset, _pfx, _miss_px, seconds_to_expiry
                )
                if _pmiss and _pmiss != "provisional_lane_disabled":
                    indicators[f"{_pfx}_prov_cell_miss_reason"] = _pmiss
                    if _pmiss in (
                        "provisional_price_below_min",
                        "provisional_price_above_max",
                        "provisional_tte_below_min",
                        "provisional_tte_above_max",
                        "provisional_cell_gap",
                    ):
                        _cbp.bump_provisional_funnel("blocked_by_price_band")

    # 2026-09-28: Live rolling entry-evidence gate.  See MERID_LIVE_EVIDENCE_GATE
    # notes at module level — applies the evidence-floor semantics to the
    # trailing settled-outcome window the audit ledger rebuilds per settlement.
    # Fail-open on absent/under-sampled cohorts (static floor above still applies).
    # 2026-09-29: cell-aware policy (evidence_policy.py / artifact v2) replaces
    # the price-blind asset-side veto: hierarchical Beta-binomial posterior at
    # asset x side x price-bucket x TTE-bucket with partial pooling to the
    # nearest adequately-sampled ancestor, scored as an LCB net-EV check at the
    # candidate's own executable price.  Only a dense, matched, non-contradicted
    # toxic cell hard-blocks; sparse cells raise the required margin via an
    # uncertainty uplift and route through the bounded escape lane.
    if MERID_LIVE_EVIDENCE_GATE:
        _live_ev = _load_live_evidence()
        if _live_ev is not None:
            indicators["live_evidence_evaluated"] = True
            _artifact_missing = bool((_live_ev or {}).get("artifact_missing"))
            # 2026-10-13: tiered evidence health.  Artifact age decides
            # whether cells are scored (FRESH/DEGRADED), replaced by the
            # bounded missing-artifact fallback (STALE), or fail closed for
            # evidence-dependent admission (UNUSABLE).  See evidence_health.
            _ev_health = evidence_health.assess(
                _live_ev, artifact_mtime=_live_evidence_mtime()
            )
            _ev_state = _ev_health.state
            indicators["evidence_health"] = _ev_health.detail()
            _cells_usable = (
                not _artifact_missing
                and _ev_health.score_cells
                and isinstance(_live_ev.get("cells"), dict)
                and bool(_live_ev.get("cells"))
            )
            _ev_margin = MERID_LIVE_EVIDENCE_MARGIN + _ev_health.margin_uplift_frac
            _ev_artifact_state = (
                "unusable" if _ev_state == evidence_health.UNUSABLE
                else "missing" if _artifact_missing
                else "stale" if _ev_state == evidence_health.STALE
                else "empty"
            )
            # 2026-10-09: a missing/empty artifact is an explicit
            # insufficient-evidence state — both sides get a synthetic
            # bounded-lane-only decision instead of a silent pass.
            if evidence_policy.enabled() and not _cells_usable:
                indicators["evidence_artifact_state"] = _ev_artifact_state
            if evidence_policy.enabled() and (_cells_usable or _artifact_missing
                                            or isinstance(_live_ev.get("cells"), dict)):
                indicators["evidence_policy_version"] = (
                    evidence_policy.EVIDENCE_POLICY_VERSION
                )
                for _side, _px, _ne_c in (
                    ("yes", yes_price_cents, float(yes_breakdown.net_edge) * 100.0),
                    ("no", no_price_cents, float(no_breakdown.net_edge) * 100.0),
                ):
                    if _ev_state == evidence_health.UNUSABLE:
                        _ed = evidence_policy.evaluate_unusable(
                            asset,
                            _side,
                            _px,
                            seconds_to_expiry,
                            age_s=_ev_health.age_s,
                            reason=(
                                f"evidence UNUSABLE (age_s={_ev_health.age_s}, "
                                f"parse_ok={_ev_health.artifact_parse_ok}, "
                                f"mode={_ev_health.mode}); evidence-dependent "
                                "admission fails closed"
                            ),
                        )
                    elif _cells_usable:
                        _ed = evidence_policy.evaluate(
                            _live_ev,
                            asset,
                            _side,
                            _px,
                            seconds_to_expiry,
                            fee,
                            _ev_margin,
                            _ne_c,
                        )
                    else:
                        _ed = evidence_policy.evaluate_missing_artifact(
                            asset,
                            _side,
                            _px,
                            seconds_to_expiry,
                            fee,
                            _ev_margin,
                            _ne_c,
                            artifact_state=_ev_artifact_state,
                        )
                    indicators[f"evidence_{_side}"] = _ed.detail()
                    indicators[f"{_side}_evidence_state"] = _ev_state
                    indicators[f"{_side}_evidence_age_s"] = _ev_health.age_s
                    indicators[f"{_side}_evidence_binding_gate"] = _ed.code
                    # allow / downsize / fallback by state; "block" when the
                    # evidence verdict itself refused (a downstream lane may
                    # still admit — see {side}_admission_owner).
                    indicators[f"{_side}_evidence_action"] = (
                        _ev_health.decision_action if _ed.allowed else "block"
                    )
                    if _ed.escape_required:
                        indicators[f"evidence_escape_{_side}"] = True
                    if settlement_lane:
                        # 2026-10-12: no evidence cells exist at TTE<=60s by
                        # design — the lane's claim is banked RTI settlement
                        # samples + executable EV, not cohort history.  The
                        # cell verdict stays in ``evidence_{side}`` as a
                        # label; neither the evidence veto nor the generic
                        # escape budget applies.  Admission is owned by the
                        # lane gates (in_window phase, observed>=MIN_OBSERVED,
                        # p>=MIN_P, <=MAX_PRICE, positive net EV).
                        indicators[f"{_side}_admission_owner"] = (
                            "settlement_convergence"
                        )
                        indicators[f"{_side}_admission_decision"] = "allowed"
                        indicators[f"{_side}_admission_reason"] = (
                            "settlement_lane_banked_samples"
                            if not _ed.allowed
                            else _ed.code.lower()
                        )
                        indicators[f"{_side}_evidence_override"] = (
                            "settlement_lane"
                        )
                        indicators[f"{_side}_evidence_override_detail"] = (
                            _ed.detail()
                        )
                        continue
                    if not _ed.allowed:
                        # 2026-09-30: bounded soft-evidence override for the
                        # threshold-cell lane.  A matched, historically
                        # qualified cell whose current net EV already clears
                        # its own effective threshold owns its admission —
                        # soft verdicts (SOFT_EVIDENCE_CODES, incl. the
                        # generic escape-lane budget) route through the cell
                        # lane's own caps/suspension instead of the shared
                        # escape budget.  Hard blocks, non-soft codes,
                        # low-EV candidates, and suspended/capped lanes keep
                        # their original rejection.
                        _d = _yes_edge_thr if _side == "yes" else _no_edge_thr
                        _ovr_ok, _ovr_reason = threshold_cell_admission_allowed(
                            cell_id=_d.cell_id,
                            evidence_code=_ed.code,
                            matching_hard_block=bool(_ed.matching_hard_block),
                            net_ev_cents=_ne_c,
                            effective_required_edge_cents=(
                                _d.total * 100.0 if _d.cell_id is not None else None
                            ),
                        )
                        # Current-build provisional lane: when no registered
                        # cell owns the region, a *legacy* verdict (including
                        # a legacy hard block) is a label, not a veto — the
                        # probe enforces current EV >= provisional threshold,
                        # lane state, and all cbp caps.
                        _ovr_via_cbp = False
                        if not _ovr_ok and _d.provisional_cell_id is not None:
                            _ovr_via_cbp = _provisional_evidence_probe(
                                _d,
                                _side,
                                _ne_c,
                                _ed.code,
                                bool(_ed.matching_hard_block),
                                indicators,
                            )
                        if _ovr_ok:
                            bump_cell_funnel("soft_evidence_override", _d.cell_id)
                            indicators[f"{_side}_admission_owner"] = "threshold_cell"
                            indicators[f"{_side}_admission_decision"] = "allowed"
                            indicators[f"{_side}_admission_reason"] = (
                                "qualified_cell_soft_evidence_override"
                            )
                            indicators[f"{_side}_evidence_override"] = (
                                "threshold_cell_soft_evidence_provisional"
                            )
                            indicators[f"{_side}_evidence_override_detail"] = (
                                _ed.detail()
                            )
                            try:
                                _cell = next(
                                    (c for c in THRESHOLD_CELLS
                                     if c.cell_id == _d.cell_id),
                                    None,
                                )
                                _decay = evidence_policy.decayed_evidence_report(
                                    _live_ev, asset, _side, _px,
                                    seconds_to_expiry,
                                )
                                emit_cell_lifecycle(
                                    "soft_evidence_override",
                                    event="threshold_cell_soft_evidence_override",
                                    threshold_cell_id=_d.cell_id,
                                    asset=asset,
                                    side=_side.upper(),
                                    lane_state_before=get_cell_state(_d.cell_id),
                                    evidence_code=_ed.code,
                                    matching_hard_block=bool(
                                        _ed.matching_hard_block
                                    ),
                                    historical_counterfactual_lcb10_cents=(
                                        _cell.historical_lcb10_cents
                                        if _cell else None
                                    ),
                                    live_fill_count_before=cell_fills_today(
                                        _d.cell_id
                                    ),
                                    cell_required_edge_cents=_d.total * 100.0,
                                    candidate_net_ev_cents=_ne_c,
                                    formula_required_edge_cents=(
                                        _d.formula_total * 100.0
                                        if _d.formula_total is not None
                                        else None
                                    ),
                                    override_reason=(
                                        "bounded_live_execution_validation"
                                    ),
                                    quantity=1,
                                    post_only=True,
                                    tte_seconds=seconds_to_expiry,
                                    price_cents=_px,
                                    decision_id=decision_id,
                                    admission_owner="threshold_cell",
                                    decayed_evidence=_decay,
                                    terminal_state="override_admitted",
                                )
                            except Exception:
                                pass
                        elif _ovr_via_cbp:
                            # Legacy evidence demoted to a monitoring label;
                            # the provisional lane admitted on current-build
                            # economics alone.  Lift the side's evidence flag —
                            # inside the provisional domain a legacy verdict
                            # (static calibration floor or cell-policy block)
                            # is a label, not a veto.
                            if _side == "yes":
                                yes_evidence_ok = True
                                yes_evidence_reason = None
                            else:
                                no_evidence_ok = True
                                no_evidence_reason = None
                            indicators[f"{_side}_evidence_override"] = (
                                "current_build_provisional_lane"
                            )
                            indicators[f"{_side}_legacy_risk_detail"] = (
                                _ed.detail()
                            )
                            try:
                                _pcell = _cbp.provisional_cell_for_id(
                                    _d.provisional_cell_id
                                )
                                _cbp.emit_provisional_lifecycle(
                                    "legacy_evidence_labelled",
                                    provisional_cell_id=_d.provisional_cell_id,
                                    asset=asset,
                                    side=_side.upper(),
                                    lane_state_before=_cbp.get_cell_state(
                                        _d.provisional_cell_id
                                    ),
                                    legacy_risk_label=_ed.code,
                                    matching_hard_block=bool(
                                        _ed.matching_hard_block
                                    ),
                                    provisional_required_ev_cents=(
                                        _d.total * 100.0
                                    ),
                                    candidate_net_ev_cents=_ne_c,
                                    formula_required_edge_cents=(
                                        _d.formula_total * 100.0
                                        if _d.formula_total is not None
                                        else None
                                    ),
                                    quantity=1,
                                    post_only=True,
                                    tte_seconds=seconds_to_expiry,
                                    price_cents=_px,
                                    price_bucket=(
                                        _cbp.price_band_label(_pcell)
                                        if _pcell else None
                                    ),
                                    tte_bucket=(
                                        _cbp.tte_band_label(_pcell)
                                        if _pcell else None
                                    ),
                                    decision_id=decision_id,
                                    admission_owner=(
                                        "current_build_provisional"
                                    ),
                                    build_sha=_cbp.current_build_sha(),
                                    model_version=(
                                        _cbp.current_model_version(indicators)
                                    ),
                                    calibration_version=(
                                        _cbp.current_calibration_version()
                                    ),
                                    evidence_generation=(
                                        (_live_ev or {}).get("generated_at")
                                    ),
                                    terminal_state="override_admitted",
                                )
                            except Exception:
                                pass
                        else:
                            # 2026-10-12: marginal-relief evidence bypass
                            # (operator-directed).  A formula-path candidate
                            # that clears its relieved bound at a held price
                            # >=35c carries the settled counterfactual
                            # (n=20,744 below-gate rejects; +2.5..+10c/trade
                            # at >=35c) as its evidence basis — a soft or
                            # insufficient cell verdict is a telemetry label
                            # for this cohort, not a veto.  Registered cells
                            # and provisional cells keep sole authority over
                            # their bands (this path requires neither owner);
                            # hard verdicts (dense adverse posterior,
                            # MATCHING_TOXIC_CELL, matching_hard_block) keep
                            # the veto.  Every downstream gate — cost_basis,
                            # caps, depth, bookflow, coinflip, throttle,
                            # regime — still applies unchanged.
                            _mr_ok = (
                                MERID_EDGE_MARGINAL_RELIEF_CENTS > 0.0
                                and _d.cell_id is None
                                and _d.provisional_cell_id is None
                                and not _ed.matching_hard_block
                                and _ed.code in SOFT_EVIDENCE_CODES
                                and float(_px) >= MERID_EDGE_MARGINAL_RELIEF_LO_CENTS
                                and _ne_c >= _d.total * 100.0
                            )
                            _lane_admit = False
                            _in_rescue_band = False
                            try:
                                from merid.prediction import directional_regime as _dr_pf_chk
                                from merid.prediction import drift_lane as _dl_chk
                                _in_rescue_band = bool(
                                    (_dr_pf_chk.pinned_fav_enabled() and _dr_pf_chk.pinned_fav_band_match(float(_px)))
                                    or (_dl_chk.drift_enabled() and _dl_chk.drift_band_match(float(_px)))
                                    or (_side == "no" and _dl_chk.cheap_no_enabled() and _dl_chk.cheap_no_band_match(float(_px)))
                                )
                            except Exception:
                                _in_rescue_band = False

                            if _mr_ok:
                                indicators[f"{_side}_admission_owner"] = (
                                    "marginal_relief"
                                )
                                indicators[f"{_side}_admission_decision"] = (
                                    "allowed"
                                )
                                indicators[f"{_side}_admission_reason"] = (
                                    "marginal_relief_soft_evidence_bypass:"
                                    + _ed.code.lower()
                                )
                                indicators[f"{_side}_evidence_override"] = (
                                    "marginal_relief"
                                )
                                indicators[
                                    f"{_side}_evidence_override_detail"
                                ] = _ed.detail()
                            elif _d.cell_id is not None and not _in_rescue_band:
                                indicators[f"{_side}_admission_owner"] = (
                                    "hard_block"
                                    if _ed.matching_hard_block
                                    or _ed.code == "MATCHING_TOXIC_CELL"
                                    else "threshold_cell"
                                )
                                indicators[f"{_side}_admission_decision"] = (
                                    "blocked"
                                )
                                indicators[f"{_side}_admission_reason"] = (
                                    _ovr_reason or _ed.code.lower()
                                )
                                indicators[
                                    f"{_side}_evidence_override_denied"
                                ] = _ovr_reason
                            elif _d.provisional_cell_id is not None and not _in_rescue_band:
                                _cbp.bump_provisional_funnel(
                                    "blocked_by_evidence", _d.provisional_cell_id
                                )
                                indicators[f"{_side}_admission_owner"] = (
                                    "current_build_provisional"
                                )
                                indicators[f"{_side}_admission_decision"] = (
                                    "blocked"
                                )
                                indicators[f"{_side}_admission_reason"] = (
                                    _d.provisional_block_reason or _ed.code.lower()
                                )
                                indicators[
                                    f"{_side}_evidence_override_denied"
                                ] = _d.provisional_block_reason or _ed.code
                            else:
                                # 2026-10-17 (pinned-fav refused-evidence
                                # probe): inside the armed lane window the
                                # cohort was classifier-vetoed for its entire
                                # history, so a non-toxic refusal
                                # (CELL_EVIDENCE_INSUFFICIENT et al.) is the
                                # steady-state label the lane exists to
                                # measure — per commit 3ef44817 it demotes
                                # to the lane's bounded probe instead of a
                                # veto.  Admission then belongs to the
                                # lane's own gates (``pinned_fav_block``:
                                # floor/TTE/daily cap, evaluated below) and
                                # the escape lane's *structural* vetoes
                                # (bookflow, counter-move, knife, late
                                # window) still run here.  Hard/toxic blocks
                                # and EVIDENCE_UNUSABLE keep vetoing.
                                _pf_reach = False
                                try:
                                    from merid.prediction import (
                                        directional_regime as _dr_pf,
                                    )
                                    _pf_reach = bool(
                                        _dr_pf.pinned_fav_reachable(
                                            float(_px), seconds_to_expiry
                                        )
                                    )
                                except Exception:
                                    _dr_pf = None  # type: ignore[assignment]
                                # 2026-10-22: drift/cheap refused-evidence
                                # probes — same demote semantics as pf.
                                # These lanes do NOT own their window, so
                                # reach requires the lane's own admission
                                # gate to fully pass (``*_block() is None``:
                                # EV floor/TTE/asset/basis/p-floor/per-ticker
                                # cap); a generic candidate sitting in-band
                                # keeps the normal evidence veto.  The
                                # measured-loss + structural-escape veto
                                # stack below then bounds the admission
                                # exactly as the pf probe does.
                                _drift_reach = False
                                _cheap_reach = False
                                _lane_floor_c: Optional[float] = None
                                if _pf_reach:
                                    _lane_floor_c = (
                                        _dr_pf._pinned_fav_min_ev_cents_at_tte(
                                            seconds_to_expiry
                                        )
                                    )
                                if not _pf_reach:
                                    try:
                                        from merid.prediction import (
                                            drift_lane as _dl_pr,
                                        )
                                        if (
                                            _dl_pr.drift_enabled()
                                            and _dl_pr.drift_band_match(
                                                float(_px)
                                            )
                                        ):
                                            _drift_reach = (
                                                _dl_pr.drift_block(
                                                    side_price_cents=float(
                                                        _px
                                                    ),
                                                    net_ev_cents=float(
                                                        _ne_c
                                                    ),
                                                    side=_side,
                                                    tte_seconds=(
                                                        float(
                                                            seconds_to_expiry
                                                        )
                                                        if seconds_to_expiry
                                                        is not None
                                                        else None
                                                    ),
                                                    asset=asset,
                                                    entry_price_basis=(
                                                        entry_price_basis
                                                    ),
                                                    ticker=ticker,
                                                )
                                                is None
                                            )
                                            if _drift_reach:
                                                _lane_floor_c = float(
                                                    _dl_pr.drift_min_ev_cents()
                                                )
                                        if (
                                            not _drift_reach
                                            and _side == "no"
                                            and _dl_pr.cheap_no_enabled()
                                            and _dl_pr.cheap_no_band_match(
                                                float(_px)
                                            )
                                        ):
                                            _cheap_reach = (
                                                _dl_pr.cheap_no_block(
                                                    side="no",
                                                    side_price_cents=float(
                                                        _px
                                                    ),
                                                    complement_price_cents=(
                                                        float(
                                                            yes_price_cents
                                                        )
                                                        if yes_price_cents
                                                        else None
                                                    ),
                                                    net_ev_cents=float(
                                                        _ne_c
                                                    ),
                                                    tte_seconds=(
                                                        float(
                                                            seconds_to_expiry
                                                        )
                                                        if seconds_to_expiry
                                                        is not None
                                                        else None
                                                    ),
                                                    p_selected=(
                                                        float(
                                                            no_breakdown.p_selected
                                                        )
                                                        if no_breakdown.p_selected
                                                        is not None
                                                        else None
                                                    ),
                                                    entry_price_basis=(
                                                        entry_price_basis
                                                    ),
                                                    ticker=ticker,
                                                    p_model_raw=(
                                                        1.0 - float(p_yes_raw)
                                                        if p_yes_raw is not None
                                                        else None
                                                    ),
                                                    asset=asset,
                                                )
                                                is None
                                            )
                                            if _cheap_reach:
                                                _lane_floor_c = float(
                                                    _dl_pr.cheap_no_min_ev_cents()
                                                )
                                    except Exception:
                                        pass
                                _lane_reach = bool(
                                    _pf_reach or _drift_reach or _cheap_reach
                                )
                                _lane_name = (
                                    "pinned_fav"
                                    if _pf_reach
                                    else (
                                        "drift_fav"
                                        if _drift_reach
                                        else (
                                            "cheap_no_settle"
                                            if _cheap_reach
                                            else None
                                        )
                                    )
                                )
                                _lane_veto = None
                                if _lane_reach:
                                    # Measured-loser check on the scored
                                    # level's *own* weighted win rate, not
                                    # the pooled posterior: a sparse 92-98c
                                    # cell's posterior is shrunk toward the
                                    # cross-price parent (~0.50), so the
                                    # lane's lcb_ev test can never pass —
                                    # the contamination that turned the
                                    # 95.5%-win DOGE@92 cohort into a
                                    # "-44.8c measured loss" verdict.  The
                                    # honest discriminator is the level's
                                    # own w/l vs the entry's breakeven.
                                    _pf_wn = float(
                                        _ed.wins_weighted or 0.0
                                    ) + float(_ed.losses_weighted or 0.0)
                                    _pf_measured_loss = (
                                        _pf_wn > 0.0
                                        and (
                                            float(_ed.wins_weighted or 0.0)
                                            / _pf_wn
                                        )
                                        < float(_px) / 100.0 + float(fee)
                                        # 2026-11-18: config-scoped veto.
                                        # The cell's loss record was built
                                        # by negative-edge probe admits
                                        # (parity-priced favorites).  A
                                        # candidate carrying non-negative
                                        # model net edge is a different
                                        # claim the record does not
                                        # refute — without this the veto
                                        # is self-sealing: every admit is
                                        # blocked by losses of admits the
                                        # tightened floor can no longer
                                        # make, so the lane can never
                                        # re-measure.  Negative-edge probe
                                        # admits in toxic cells still
                                        # veto exactly as before.
                                        and float(_ne_c) < 0.0
                                    )
                                    if _pf_measured_loss:
                                        _lane_veto = f"{_lane_name}_measured_loss"
                                    elif _ed.matching_hard_block or _ed.code in (
                                        "MATCHING_TOXIC_CELL",
                                        "EVIDENCE_UNUSABLE",
                                        "PINNED_FAV_CAP_EXHAUSTED",
                                    ):
                                        _lane_veto = _ed.code.lower()
                                    else:
                                        _lane_veto = _evidence_escape_veto_reason(
                                            asset=asset,
                                            side=_side,
                                            price_cents=float(_px),
                                            net_ev_cents=float(_ne_c),
                                            required_edge_cents=float(
                                                _lane_floor_c
                                                if _lane_floor_c is not None
                                                else 0.0
                                            ),
                                            seconds_to_expiry=seconds_to_expiry,
                                            spot_price=spot_price,
                                            strike_price=strike_price,
                                            annualized_vol=resolved_vol,
                                            feature_snapshot=feature_snapshot,
                                            dir_regime=directional_regime,
                                            # 2026-10-22: when the cell's
                                            # own measured WR clears
                                            # break-even on an adequate
                                            # sample the blind TTE veto
                                            # (measured on a different
                                            # cohort) does not apply —
                                            # CHALLENGE_ELIGIBLE parity.
                                            skip_late_window=(
                                                _pf_wn
                                                >= evidence_policy.min_cell_neff()
                                                and not _pf_measured_loss
                                            ),
                                        )
                                _lane_admit = bool(_lane_reach and _lane_veto is None)
                                if _lane_admit:
                                    if _side == "yes":
                                        yes_evidence_ok = True
                                        yes_evidence_reason = None
                                    else:
                                        no_evidence_ok = True
                                        no_evidence_reason = None
                                    indicators[f"{_side}_admission_owner"] = (
                                        _lane_name or "pinned_fav"
                                    )
                                    indicators[
                                        f"{_side}_admission_decision"
                                    ] = "allowed"
                                    indicators[f"{_side}_admission_reason"] = (
                                        f"{_lane_name or 'pinned_fav'}"
                                        f"_probe:{_ed.code.lower()}"
                                    )
                                    indicators[
                                        f"{_side}_evidence_override"
                                    ] = (
                                        f"{_lane_name or 'pinned_fav'}"
                                        "_refused_probe"
                                    )
                                    indicators[
                                        f"{_side}_evidence_override_detail"
                                    ] = _ed.detail()
                                else:
                                    indicators[f"{_side}_admission_owner"] = (
                                        _lane_name
                                        if _lane_reach
                                        else "evidence_escape"
                                    )
                                    indicators[
                                        f"{_side}_admission_decision"
                                    ] = "blocked"
                                    indicators[f"{_side}_admission_reason"] = (
                                        _lane_veto
                                        or (
                                            "generic_escape_budget_exhausted"
                                            if _ed.code
                                            in (
                                                "ESCAPE_CAP_EXHAUSTED",
                                                "CHALLENGE_CAP_EXHAUSTED",
                                            )
                                            else _ed.code.lower()
                                        )
                                    )
                            if not _mr_ok and not _lane_admit:
                                _reason_stem = {
                                    "CELL_EVIDENCE_INSUFFICIENT": "evidence_cell_insufficient",
                                    "SPARSE_MATCHED_INSUFFICIENT": "evidence_sparse_matched",
                                    "MATCHING_TOXIC_CELL": "evidence_toxic_cell",
                                    "EVIDENCE_EMPTY_INSUFFICIENT": "evidence_empty_insufficient",
                                    "ESCAPE_CAP_EXHAUSTED": "evidence_escape_cap",
                                    "ESCAPE_LANE_DISABLED": "evidence_escape_disabled",
                                    "CHALLENGE_INSUFFICIENT": "evidence_challenge_insufficient",
                                    "CHALLENGE_LANE_DISABLED": "evidence_escape_disabled",
                                    "CHALLENGE_CAP_EXHAUSTED": "evidence_escape_cap",
                                    "SOFT_PENALTY_INSUFFICIENT": "evidence_soft_penalty_insufficient",
                                    "SOFT_PENALTY_LANE_DISABLED": "evidence_escape_disabled",
                                    "EVIDENCE_ARTIFACT_MISSING": "evidence_artifact_missing",
                                    "EVIDENCE_ARTIFACT_EMPTY": "evidence_artifact_empty",
                                }.get(_ed.code, f"evidence_{_ed.code.lower()}")
                                if _side == "yes" and yes_evidence_ok:
                                    yes_evidence_ok = False
                                    yes_evidence_reason = f"{_reason_stem}_yes"
                                    indicators[yes_evidence_reason] = _ed.detail()
                                elif _side == "no" and no_evidence_ok:
                                    no_evidence_ok = False
                                    no_evidence_reason = f"{_reason_stem}_no"
                                    indicators[no_evidence_reason] = _ed.detail()
                    else:
                        # Evidence passed cleanly — name the owner so the
                        # admission lineage is explicit either way.
                        _d = _yes_edge_thr if _side == "yes" else _no_edge_thr
                        # 2026-10-17: inside the pinned-fav window the lane's
                        # own floor is the side's active edge bound — the
                        # formula bound (~+2c) would re-veto the cohort the
                        # lane exists to evaluate.  The bound only relaxes
                        # the *margin* checks; the escape lane's structural
                        # vetoes (late-window, knife-edge, book-flow,
                        # counter-move) apply unchanged.
                        from merid.prediction import (
                            directional_regime as _dr_bound,
                        )
                        _pf_bound = (
                            _dr_bound.pinned_fav_enabled()
                            and _dr_bound.pinned_fav_band_match(float(_px))
                        )
                        # 2026-10-21 (drift-lane epoch): same substitution
                        # for the rescue lanes — inside an armed lane's
                        # window its own floor is the side's active bound;
                        # the formula bound would re-veto the cohort.
                        from merid.prediction import (
                            drift_lane as _dl_bound,
                        )
                        _drift_bound = (
                            _dl_bound.drift_enabled()
                            and _dl_bound.drift_band_match(float(_px))
                        )
                        _cheap_bound = (
                            _side == "no"
                            and _dl_bound.cheap_no_enabled()
                            and _dl_bound.cheap_no_band_match(float(_px))
                        )
                        _side_bound_c = (
                            _dr_bound._pinned_fav_min_ev_cents_at_tte(
                                seconds_to_expiry
                            )
                            if _pf_bound
                            else (
                                _dl_bound.drift_min_ev_cents()
                                if _drift_bound
                                else (
                                    _dl_bound.cheap_no_min_ev_cents()
                                    if _cheap_bound
                                    else float(_d.total) * 100.0
                                )
                            )
                        )
                        # 2026-10-05 (pooled-transfer tier): a sparse exact
                        # cell backed by an adequately-sampled price-matched
                        # pooled level (CELL_EVIDENCE_PASS on a scored level)
                        # is *transferrable* evidence, not blind exploration.
                        # It skips the escape vetoes — those were built for
                        # zero-evidence trials — but must clear an extra
                        # margin premium over the side's active edge bound.
                        _transfer = (
                            _ed.escape_required
                            and _ed.code == "CELL_EVIDENCE_PASS"
                            and _ed.evidence_level_used not in (None, "none")
                            and _ed.effective_independent_n
                            >= evidence_policy.min_cell_neff()
                        )
                        _escape_veto = None
                        if _transfer:
                            if (
                                float(_ne_c)
                                < _side_bound_c + MERID_EVIDENCE_TRANSFER_EXTRA_C
                            ):
                                _escape_veto = "evidence_transfer_margin"
                            else:
                                indicators[f"{_side}_evidence_mode"] = (
                                    "pooled_transfer"
                                )
                        elif _ed.escape_required:
                            # 2026-12-18 (live audit): the escape vetoes are
                            # quality gates for zero-evidence exploration —
                            # they must not be final for a candidate a
                            # validated-cohort lane claims.  cheap_no's
                            # admission instruments are its own cohort
                            # measurement, lane floor, caps, and the regime
                            # guard upstream; subjecting it to the generic
                            # escape gates (counter_move/bookflow/knife_edge)
                            # double-gates the cohort with unvalidated
                            # pooled heuristics and misattributes the death
                            # to evidence_escape ownership.  Reachability is
                            # tested through the lane's own block function —
                            # the single source of truth — so the exemption
                            # can never exceed the cohort definition.  The
                            # skip is not an admission: the lane floor,
                            # composite required edge, and regime cascade
                            # downstream still decide.  Rollback:
                            # MERID_ESCAPE_VETO_LANE_OWNED_EXEMPT=0.
                            _lane_claims_escape_candidate = False
                            if _cheap_bound and os.environ.get(
                                "MERID_ESCAPE_VETO_LANE_OWNED_EXEMPT", "1"
                            ).strip().lower() in ("1", "true", "yes", "on"):
                                try:
                                    _lane_claims_escape_candidate = (
                                        _dl_bound.cheap_no_block(
                                            side="no",
                                            side_price_cents=float(_px),
                                            complement_price_cents=(
                                                float(yes_price_cents)
                                                if yes_price_cents
                                                else None
                                            ),
                                            net_ev_cents=float(_ne_c),
                                            tte_seconds=(
                                                float(seconds_to_expiry)
                                                if seconds_to_expiry is not None
                                                else None
                                            ),
                                            p_selected=(
                                                float(no_breakdown.p_selected)
                                                if no_breakdown.p_selected
                                                is not None
                                                else None
                                            ),
                                            entry_price_basis=entry_price_basis,
                                            ticker=ticker,
                                            p_model_raw=(
                                                1.0 - float(p_yes_raw)
                                                if p_yes_raw is not None
                                                else None
                                            ),
                                            asset=asset,
                                        )
                                        is None
                                    )
                                except Exception:
                                    _lane_claims_escape_candidate = False
                            if _lane_claims_escape_candidate:
                                indicators[
                                    f"{_side}_escape_veto_lane_owned"
                                ] = True
                                _escape_veto = None
                            else:
                                _escape_veto = _evidence_escape_veto_reason(
                                    asset=asset,
                                    side=_side,
                                    price_cents=float(_px),
                                    net_ev_cents=float(_ne_c),
                                    required_edge_cents=_side_bound_c,
                                    seconds_to_expiry=seconds_to_expiry,
                                    spot_price=spot_price,
                                    strike_price=strike_price,
                                    annualized_vol=resolved_vol,
                                    feature_snapshot=feature_snapshot,
                                    dir_regime=directional_regime,
                                    skip_late_window=(
                                        _pf_bound
                                        and _ed.code
                                        in ("CHALLENGE_ELIGIBLE", "CELL_EVIDENCE_PASS")
                                    ),
                                )
                        if _escape_veto is not None:
                            indicators[f"{_side}_admission_owner"] = (
                                "evidence_escape"
                            )
                            indicators[f"{_side}_admission_decision"] = (
                                "blocked"
                            )
                            indicators[f"{_side}_admission_reason"] = (
                                _escape_veto
                            )
                            if _side == "yes" and yes_evidence_ok:
                                yes_evidence_ok = False
                                yes_evidence_reason = f"{_escape_veto}_yes"
                                indicators[yes_evidence_reason] = _ed.detail()
                            elif _side == "no" and no_evidence_ok:
                                no_evidence_ok = False
                                no_evidence_reason = f"{_escape_veto}_no"
                                indicators[no_evidence_reason] = _ed.detail()
                        else:
                            indicators[f"{_side}_admission_owner"] = (
                                "threshold_cell" if _d.cell_id is not None
                                else "current_build_provisional"
                                if _d.provisional_cell_id is not None
                                else "pinned_fav" if _pf_bound
                                else "evidence_pooled_transfer" if _transfer
                                else "evidence_escape" if _ed.escape_required
                                else "formula"
                            )
                            indicators[f"{_side}_admission_decision"] = "allowed"
                            indicators[f"{_side}_admission_reason"] = _ed.code.lower()
                        # 2026-10-02: inside the provisional domain the static
                        # calibration floor is a legacy verdict like the live
                        # gate — a clean live pass lifts it (caps/state were
                        # already verified when the cell id was assigned).
                        # An evidence_escape veto above is final — the lift
                        # must not re-admit a side the escape vetoes denied.
                        if _d.provisional_cell_id is not None and _escape_veto is None:
                            if _side == "yes" and not yes_evidence_ok:
                                yes_evidence_ok = True
                                yes_evidence_reason = None
                            elif _side == "no" and not no_evidence_ok:
                                no_evidence_ok = True
                                no_evidence_reason = None
            elif (
                _ev_state == evidence_health.UNUSABLE
                and not settlement_lane
            ):
                # Legacy (non-cell-policy) path: same fail-closed semantics,
                # with the provisional lane's label-not-veto exemption.
                for _side, _d, _ne_c in (
                    ("yes", _yes_edge_thr, float(yes_breakdown.net_edge) * 100.0),
                    ("no", _no_edge_thr, float(no_breakdown.net_edge) * 100.0),
                ):
                    if _provisional_evidence_probe(
                        _d, _side, _ne_c, "EVIDENCE_UNUSABLE", False, indicators,
                    ):
                        continue
                    if _side == "yes" and yes_evidence_ok:
                        yes_evidence_ok = False
                        yes_evidence_reason = "evidence_unusable_yes"
                    elif _side == "no" and no_evidence_ok:
                        no_evidence_ok = False
                        no_evidence_reason = "evidence_unusable_no"
            elif (
                not _artifact_missing
                and not settlement_lane
                and _ev_health.score_cells
            ):
                _yes_live_ok, _yes_live_det = _live_evidence_allows(
                    _live_ev, asset, "yes", yes_price_cents, fee
                )
                _no_live_ok, _no_live_det = _live_evidence_allows(
                    _live_ev, asset, "no", no_price_cents, fee
                )
                # The v1 rolling-win-rate block is itself pre-change legacy
                # evidence — inside the provisional domain it labels rather
                # than vetoes, subject to the same EV + lane-capacity checks.
                if not _yes_live_ok and yes_evidence_ok:
                    if _provisional_evidence_probe(
                        _yes_edge_thr, "yes",
                        float(yes_breakdown.net_edge) * 100.0,
                        "LEGACY_V1_BLOCK", False, indicators,
                    ):
                        indicators["legacy_risk_label_yes_v1"] = _yes_live_det
                    else:
                        yes_evidence_ok = False
                        yes_evidence_reason = f"live_evidence_{_yes_live_det['level']}_yes"
                        indicators[yes_evidence_reason] = _yes_live_det
                if not _no_live_ok and no_evidence_ok:
                    if _provisional_evidence_probe(
                        _no_edge_thr, "no",
                        float(no_breakdown.net_edge) * 100.0,
                        "LEGACY_V1_BLOCK", False, indicators,
                    ):
                        indicators["legacy_risk_label_no_v1"] = _no_live_det
                    else:
                        no_evidence_ok = False
                        no_evidence_reason = f"live_evidence_{_no_live_det['level']}_no"
                        indicators[no_evidence_reason] = _no_live_det

    # Funnel: a cell that matched (and survived lane admission) but loses its
    # side to an evidence hard block is a distinct cohort from unmatched
    # quotes — count it so blocked_by_evidence is measurable per cell.
    for _pfx, _d, _ev_ok in (
        ("yes", _yes_edge_thr, yes_evidence_ok),
        ("no", _no_edge_thr, no_evidence_ok),
    ):
        if _d.cell_id is not None and not _ev_ok:
            bump_cell_funnel("blocked_by_evidence", _d.cell_id)
        if _d.provisional_cell_id is not None and not _ev_ok:
            _cbp.bump_provisional_funnel(
                "blocked_by_evidence", _d.provisional_cell_id
            )

    best_side, best_net_edge, best_reason = _select_best_side(yes_breakdown, no_breakdown)
    # 2026-11-19 (coherence telemetry): flag evaluations where BOTH sides
    # cleared positive net edge — possible only under non-complementary
    # per-side probability claims or inconsistent quote/cost inputs.
    indicators["both_sides_positive_net_edge"] = bool(
        float(yes_breakdown.net_edge) > 0.0
        and float(no_breakdown.net_edge) > 0.0
    )
    # Best-side executable economics snapshot: the single line that separates
    # "no positive edge exists" from "edge exists but the reserve ate it".
    if best_side is not None:
        _best_min_edge = yes_min_edge if best_side == "yes" else no_min_edge
        _best_ev_c = float(best_net_edge) * 100.0
        _best_thr_c = float(_best_min_edge) * 100.0
        indicators["best_executable_side"] = best_side
        indicators["best_executable_ev_cents"] = _best_ev_c
        indicators["best_required_edge_cents"] = _best_thr_c
        indicators["edge_shortfall_cents"] = max(0.0, _best_thr_c - _best_ev_c)
    if selected_side_pre_edge is None and best_side is not None:
        selected_side_pre_edge = best_side
    if selection_reason == "best_executable_edge" and best_reason:
        selection_reason = best_reason

    # Confidence must be valid before any trade can be emitted.
    confidence_result = _compute_confidence(
        data_quality=data_quality,
        regime=regime,
        settlement_reference=settlement_reference,
        seconds_to_expiry=seconds_to_expiry,
        yes_bid_cents=yes_bid_cents,
        yes_ask_cents=yes_ask_cents,
        no_bid_cents=no_bid_cents,
        no_ask_cents=no_ask_cents,
        yes_depth_cc=yes_depth_cc,
        no_depth_cc=no_depth_cc,
        model_uncertainty=model_uncertainty,
        rti_age_ms=rti_age_ms,
        quote_age_ms=quote_age_ms,
        rti_book_skew_ms=rti_book_skew_ms,
        book_sequence_confirmed=book_sequence_confirmed,
        book_initialized=book_initialized,
        cfb_execution_eligible=cfb_execution_eligible,
        settlement_lane=settlement_lane,
        entry_price_basis=entry_price_basis,
    )

    # Selection: prefer the side with the higher *qualifying* net edge.
    # A side qualifies only when its model probability clears the side-aware
    # positive-EV floor (entry + all-in cost reserve) and its net edge clears
    # the threshold.  Ties are no-trade.
    selected_outcome: Optional[Literal["yes", "no"]] = None
    selected_action: Optional[Literal["buy"]] = None
    no_trade_reason: Optional[str] = None
    approved_size_cc = Decimal("0")
    edge_breakdown: Optional[EdgeBreakdown] = None
    p_selected: Optional[Decimal] = None
    p_opposite: Optional[Decimal] = None
    selected_outcome_price: Optional[Decimal] = None
    gross_edge: Optional[Decimal] = None
    net_edge: Optional[Decimal] = None

    yes_min_p = _min_p_for_side(yes_breakdown, min_p_selected)
    no_min_p = _min_p_for_side(no_breakdown, min_p_selected)

    # 2026-10-01 (post_drawdown epoch): directional-regime, conviction,
    # book-flow, countertrend cold-start and same-side throttle gates.
    # All five are evaluated unconditionally so every gate's verdict is
    # stamped on the decision even when economics own the terminal reason.
    from merid.prediction import directional_regime as _dr

    _dir_reg = directional_regime
    indicators["policy_epoch"] = _dr.POLICY_EPOCH
    if _dir_reg is not None:
        indicators["dir_regime"] = _dir_reg.label
        indicators["dir_regime_score"] = _dir_reg.score
        indicators["dir_regime_label_age_s"] = _dir_reg.label_age_s
        indicators["breadth60_pos"] = _dir_reg.breadth60_pos
        indicators["breadth60_total"] = _dir_reg.breadth60_total
        indicators["btc_r60"] = _dir_reg.btc_r60

    # CAUTION tier: a post-release same-side loss tightens the edge floor
    # rather than blocking the lane (graded state machine replaces the old
    # one-loss -> manual-review relock).  The margin is added to the side's
    # effective min edge so downstream threshold fields record what was
    # actually enforced.
    _yes_caution_c = _dr.side_caution_margin_cents(
        "yes", now.timestamp(), asset=asset
    )
    _no_caution_c = _dr.side_caution_margin_cents(
        "no", now.timestamp(), asset=asset
    )
    if _yes_caution_c > 0.0:
        yes_min_edge = float(yes_min_edge) + _yes_caution_c / 100.0
    if _no_caution_c > 0.0:
        no_min_edge = float(no_min_edge) + _no_caution_c / 100.0
    # Re-stamp: the indicator set earlier predates the CAUTION bump.
    indicators["yes_min_edge"] = yes_min_edge
    indicators["no_min_edge"] = no_min_edge
    indicators["yes_caution_ev_margin_cents"] = _yes_caution_c
    indicators["no_caution_ev_margin_cents"] = _no_caution_c
    indicators["yes_lane_state"] = _dr.side_lane_state("yes", now.timestamp(), asset=asset)
    indicators["no_lane_state"] = _dr.side_lane_state("no", now.timestamp(), asset=asset)

    # Trend-aligned high-price YES lane (91-94c): armed only via
    # MERID_TREND_YES_HI_ENABLED.  ``_yes_hi_price`` is flag-independent —
    # while the price sits in the lane window the *normal* qualify path is
    # disabled, so a >90c candidate can never ride ordinary gates through an
    # admission path that skipped the upstream band filter.
    _yes_hi_price = _dr.trend_yes_hi_band_match(yes_price_cents)
    _yes_trend_hi_block = _dr.trend_yes_hi_block(
        asset=asset,
        yes_price_cents=float(yes_price_cents) if yes_price_cents else None,
        p_yes_cal=float(yes_breakdown.p_selected),
        net_ev_cents=float(yes_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        regime=_dir_reg,
        feature_snapshot=feature_snapshot,
    )
    _yes_trend_hi_qualifies = (
        _yes_hi_price
        and _dr.trend_yes_hi_enabled()
        and _yes_trend_hi_block is None
    )

    # 2026-10-17: pinned-favorite lane (92-98c own-side price, TTE 300-840s).
    # The disabled-tail classifier vetoed this whole cohort before economics;
    # the settled-outcome counterfactual shows it is the only structurally
    # positive band on the tape (+1.9..+7.3c/contract, 97.5-98.8% realized
    # win).  ``_pf_*_price`` is flag-independent — while the own-side price
    # sits in the lane window the *normal* qualify path is disabled, so a
    # >=92c candidate can never ride ordinary gates through an admission
    # path that skipped the upstream band filter.  The lane owns the full
    # 92-98c window when armed, including the 92-94c YES overlap with the
    # dormant trend_yes_hi reservation.
    _yes_pf_price = _dr.pinned_fav_band_match(yes_price_cents)
    _no_pf_price = _dr.pinned_fav_band_match(no_price_cents)
    _yes_pf_block = _dr.pinned_fav_block(
        side_price_cents=float(yes_price_cents) if yes_price_cents else None,
        net_ev_cents=float(yes_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        held_side="yes",
        asset=asset,
        p_selected=(
            float(yes_breakdown.p_selected)
            if yes_breakdown.p_selected is not None
            else None
        ),
    ) if _yes_pf_price else None
    _no_pf_block = _dr.pinned_fav_block(
        side_price_cents=float(no_price_cents) if no_price_cents else None,
        net_ev_cents=float(no_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        held_side="no",
        asset=asset,
        p_selected=(
            float(no_breakdown.p_selected)
            if no_breakdown.p_selected is not None
            else None
        ),
    ) if _no_pf_price else None
    # 2026-10-21 (maker mode): the lane's min-p pin is a *model*
    # reachability filter — it exists for zero-evidence probes where no
    # measured cell record can substitute (the external cohort that made
    # the pin necessary was unfiltered resting bids).  When the evidence
    # layer has already admitted the side as a pinned-fav candidate on
    # measured cell evidence — CHALLENGE_ELIGIBLE (recent matched outcomes
    # at/above the entry's break-even) or CELL_EVIDENCE_PASS (a scored
    # cohort that is not a measured loser), both tested on the lane floor —
    # the model pin double-gates the exact admissions the challenge
    # mechanism exists to release: the measured record *is* the
    # reachability discriminator the pin approximates.  Model-edge
    # admissions (SPARSE_MATCHED_PASS, EVIDENCE_EMPTY_PASS, soft-penalty
    # passes) and zero-evidence ``pinned_fav_probe:*`` demotions still
    # require the pin.
    # Every other lane gate stays enforced: band and TTE via
    # ``pinned_fav_block``'s other reasons, the min-EV floor via the
    # lane's own tail_lcb substitution, the daily cap, the per-cell
    # measured-loss veto, and the escape structural vetoes — all of which
    # already ran before an admission_decision="allowed" stamp exists.
    def _pf_evidence_admitted(_s: str) -> bool:
        # Measured cell evidence admitted the side on the lane's own floor:
        # CHALLENGE_ELIGIBLE requires recent matched outcomes at/above the
        # entry's break-even, CELL_EVIDENCE_PASS a scored cohort that is not
        # a measured loser.  Sparse/empty passes and zero-evidence probes are
        # model-edge admissions — they do not substitute for the p-pin.
        return (
            indicators.get(f"{_s}_admission_decision") == "allowed"
            and str(
                indicators.get(f"{_s}_evidence_binding_gate") or ""
            ).upper()
            in ("CHALLENGE_ELIGIBLE", "CELL_EVIDENCE_PASS")
        )

    def _pf_low_p_bypass(_blk: Optional[str], _bd, _s: str) -> bool:
        # ``pinned_fav_block`` returns ``pinned_fav_maker_low_p`` before the
        # min-EV floor and the daily cap are evaluated, so a bypassed side
        # must re-assert both here or the pin release would admit claims
        # the lane itself bounds out — including submissions past
        # ``pinned_fav_daily_max``.
        # 2026-11-18 (DOGE NO@87c -$4.94 replay): the bypass also carries a
        # hard reachability floor — measured cell evidence substitutes for
        # the *pin*, never for reachability itself.  A calibrated claim
        # below ``_pinned_fav_evidence_bypass_min_p`` keeps the veto even
        # on CHALLENGE_ELIGIBLE/CELL_EVIDENCE_PASS evidence.
        if _blk != "pinned_fav_maker_low_p" or not _pf_evidence_admitted(_s):
            return False
        _p = getattr(_bd, "p_selected", None)
        try:
            _pf = float(_p) if _p is not None else None
        except (TypeError, ValueError):
            _pf = None
        if _pf is None or not math.isfinite(_pf):
            return False
        if _pf < _dr._pinned_fav_evidence_bypass_min_p():
            return False
        _ne = getattr(_bd, "net_edge", None)
        if _ne is None:
            return False
        try:
            _nev = float(_ne) * 100.0
        except (TypeError, ValueError):
            return False
        if not math.isfinite(_nev) or _nev < _dr._pinned_fav_min_ev_cents_at_tte(
            seconds_to_expiry
        ):
            return False
        try:
            if _dr.pinned_fav_cap_remaining() <= 0:
                return False
        except Exception:
            return False
        return True

    indicators["yes_pf_block_reason"] = _yes_pf_block
    indicators["no_pf_block_reason"] = _no_pf_block
    _yes_pf_qualifies = (
        _yes_pf_price
        and _dr.pinned_fav_enabled()
        and (
            _yes_pf_block is None
            or _pf_low_p_bypass(_yes_pf_block, yes_breakdown, "yes")
        )
    )
    _no_pf_qualifies = (
        _no_pf_price
        and _dr.pinned_fav_enabled()
        and (
            _no_pf_block is None
            or _pf_low_p_bypass(_no_pf_block, no_breakdown, "no")
        )
    )

    # 2026-11-13 (late-edge probe): bounded TTE-floor exception lane.  Own-
    # side prices inside the probe band below the generic entry floor reach
    # this point only via the candidate-level floor exemption; the probe
    # gate is an *additional* veto on the normal qualify path — it can
    # only restrict the late window, never rescue a candidate the ordinary
    # gates reject.  ``_late_price`` is flag-independent (same contract as
    # ``_yes_pf_price``): an in-band side below the floor that fails the
    # probe bar reports the lane's own reason instead of a generic label.
    # Settlement-lane evaluations are exempt from the probe veto — that
    # lane's banked-sample gates own its cohort end-to-end.
    _yes_late_price = _dr.late_edge_probe_band_match(yes_price_cents)
    _no_late_price = _dr.late_edge_probe_band_match(no_price_cents)
    _late_tte_s = (
        float(seconds_to_expiry) if seconds_to_expiry is not None else None
    )
    _yes_late_block = (
        _dr.late_edge_probe_block(
            side_price_cents=(
                float(yes_price_cents) if yes_price_cents else None
            ),
            net_ev_cents=float(yes_breakdown.net_edge) * 100.0,
            tte_seconds=_late_tte_s,
            side="yes",
            asset=asset,
            entry_price_basis=entry_price_basis,
        )
        if _yes_late_price and not settlement_lane
        else None
    )
    _no_late_block = (
        _dr.late_edge_probe_block(
            side_price_cents=(
                float(no_price_cents) if no_price_cents else None
            ),
            net_ev_cents=float(no_breakdown.net_edge) * 100.0,
            tte_seconds=_late_tte_s,
            side="no",
            asset=asset,
            entry_price_basis=entry_price_basis,
        )
        if _no_late_price and not settlement_lane
        else None
    )
    indicators["yes_late_probe_price"] = _yes_late_price
    indicators["no_late_probe_price"] = _no_late_price
    indicators["yes_late_probe_block"] = _yes_late_block
    indicators["no_late_probe_block"] = _no_late_block

    # 2026-10-21 (drift-lane epoch): mid-band maker rescue lanes.
    # The pooled 15,637-sample audit measured NO-side 40-74c drift
    # entries at +0.6..+3.0c/contract under a buy-at-bid -> +12c lock ->
    # -14c salvage rule, and cheap NO (10-40c) on YES-heavy books at
    # +7..+15c settle EV — both cohorts unreachable under the generic
    # >=+2.5c formula bound, so they rescue only the below-bound
    # population.  Unlike pinned_fav these lanes do NOT own their window:
    # normal admissions in-band keep their normal stamps, and every
    # shared structural gate (depth/tail/evidence/throttle/bookflow/
    # coinflip/trendside) still binds the rescue path.  Maker-only by
    # construction: taker fees at 40-55c exceed the measured edge.
    from merid.prediction import drift_lane as _dl

    _yes_drift_price = _dl.drift_band_match(yes_price_cents)
    _no_drift_price = _dl.drift_band_match(no_price_cents)
    _yes_drift_block = _dl.drift_block(
        side_price_cents=float(yes_price_cents) if yes_price_cents else None,
        net_ev_cents=float(yes_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        asset=asset,
        entry_price_basis=entry_price_basis,
        ticker=ticker,
        side="yes",
    ) if _yes_drift_price else None
    _no_drift_block = _dl.drift_block(
        side_price_cents=float(no_price_cents) if no_price_cents else None,
        net_ev_cents=float(no_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        asset=asset,
        entry_price_basis=entry_price_basis,
        ticker=ticker,
        side="no",
    ) if _no_drift_price else None
    _no_cheap_price = _dl.cheap_no_band_match(no_price_cents)
    _no_cheap_block = _dl.cheap_no_block(
        side="no",
        side_price_cents=float(no_price_cents) if no_price_cents else None,
        complement_price_cents=(
            float(yes_price_cents) if yes_price_cents else None
        ),
        net_ev_cents=float(no_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        p_selected=(
            float(no_breakdown.p_selected)
            if no_breakdown.p_selected is not None
            else None
        ),
        entry_price_basis=entry_price_basis,
        ticker=ticker,
        p_model_raw=(
            1.0 - float(p_yes_raw) if p_yes_raw is not None else None
        ),
        asset=asset,
    ) if _no_cheap_price else None
    indicators["yes_drift_block_reason"] = _yes_drift_block
    indicators["no_drift_block_reason"] = _no_drift_block
    indicators["no_cheap_no_block_reason"] = _no_cheap_block
    _yes_drift_required_c = _midband_rescue_required_edge_c(
        float(yes_min_edge) * 100.0, _dl.drift_min_ev_cents()
    )
    _no_drift_required_c = _midband_rescue_required_edge_c(
        float(no_min_edge) * 100.0, _dl.drift_min_ev_cents()
    )
    _no_cheap_required_c = _midband_rescue_required_edge_c(
        float(no_min_edge) * 100.0, _dl.cheap_no_min_ev_cents()
    )
    _yes_drift_econ_ok = (
        float(yes_breakdown.net_edge) * 100.0 >= _yes_drift_required_c
    )
    _no_drift_econ_ok = (
        float(no_breakdown.net_edge) * 100.0 >= _no_drift_required_c
    )
    _no_cheap_econ_ok = (
        float(no_breakdown.net_edge) * 100.0 >= _no_cheap_required_c
    )
    indicators.update({
        "yes_drift_required_edge_cents": _yes_drift_required_c,
        "no_drift_required_edge_cents": _no_drift_required_c,
        "no_cheap_required_edge_cents": _no_cheap_required_c,
        "yes_drift_econ_ok": bool(_yes_drift_econ_ok),
        "no_drift_econ_ok": bool(_no_drift_econ_ok),
        "no_cheap_econ_ok": bool(_no_cheap_econ_ok),
    })
    _yes_drift_qualifies = (
        _yes_drift_price and _yes_drift_block is None and _dl.drift_enabled()
        and _yes_drift_econ_ok
    )
    _no_drift_qualifies = (
        _no_drift_price and _no_drift_block is None and _dl.drift_enabled()
        and _no_drift_econ_ok
    )
    _no_cheap_qualifies = (
        _no_cheap_price and _no_cheap_block is None and _dl.cheap_no_enabled()
        and _no_cheap_econ_ok
    )
    _cheap_validated_taker_cohort = (
        _dl.cheap_no_entry_basis() == "ask"
        and float(_dl.cheap_no_price_lo()) >= 37.0
        and float(_dl.cheap_no_price_hi()) <= 39.0
    )

    # 2026-11-13 (late-taker lane): taker/ask-priced rescue for the one
    # counterfactual-positive cell the late_taker_shadow cohort measured —
    # ETH NO ask 50-59c at TTE 120-240s (+4.57c settle mean, +4.69c mean
    # markout, n~89).  Same lane-floor substitution discipline as
    # drift/cheap_no: the lane only rescues candidates the generic bound
    # rejects, every shared structural gate still binds, and the basis
    # check inside late_taker_block keeps bid-priced passes inert.
    _yes_late_taker_price = _dl.late_taker_band_match(yes_price_cents)
    _no_late_taker_price = _dl.late_taker_band_match(no_price_cents)
    _yes_late_taker_block = _dl.late_taker_block(
        side="yes",
        side_price_cents=float(yes_price_cents) if yes_price_cents else None,
        net_ev_cents=float(yes_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        asset=asset,
        entry_price_basis=entry_price_basis,
        ticker=ticker,
    ) if _yes_late_taker_price else None
    _no_late_taker_block = _dl.late_taker_block(
        side="no",
        side_price_cents=float(no_price_cents) if no_price_cents else None,
        net_ev_cents=float(no_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
        asset=asset,
        entry_price_basis=entry_price_basis,
        ticker=ticker,
    ) if _no_late_taker_price else None
    _yes_late_taker_qualifies = (
        _yes_late_taker_price
        and _yes_late_taker_block is None
        and _dl.late_taker_enabled()
    )
    _no_late_taker_qualifies = (
        _no_late_taker_price
        and _no_late_taker_block is None
        and _dl.late_taker_enabled()
    )
    indicators["yes_late_taker_block"] = _yes_late_taker_block
    indicators["no_late_taker_block"] = _no_late_taker_block

    _yes_regime_block = _dr.regime_entry_block(_dir_reg, "yes", z)
    _no_regime_block = _dr.regime_entry_block(_dir_reg, "no", z)
    # 2026-10-16 (whipsaw audit): trend-side exhaustion guard — fresh-label
    # persistence, extreme-extension, and fast-leg reversal.  The fast leg
    # is this asset's own 10s (fallback 30s) RTI return: a V-bottom shows
    # there minutes before the 60s regime label turns.
    _rti_fast = None
    try:
        _sl = (feature_snapshot.by_asset or {}).get(str(asset).upper())
        if _sl is not None:
            _rets = getattr(_sl, "rti_returns", None) or {}
            for _lb in ("rti_return_10s", "rti_return_30s", "rti_return_3s"):
                _v = _rets.get(_lb)
                if _v is not None:
                    _rti_fast = float(_v)
                    break
    except Exception:
        _rti_fast = None
    _is_maker_entry = entry_price_basis == "bid"
    _yes_trendside_block = _dr.trendside_entry_block(
        _dir_reg, "yes", z, yes_price_cents, _rti_fast, is_maker=_is_maker_entry
    )
    _no_trendside_block = _dr.trendside_entry_block(
        _dir_reg, "no", z, no_price_cents, _rti_fast, is_maker=_is_maker_entry
    )
    if _yes_trendside_block is not None:
        indicators["yes_trendside_block"] = _yes_trendside_block
    if _no_trendside_block is not None:
        indicators["no_trendside_block"] = _no_trendside_block
    _yes_conv_block = _dr.conviction_block_reason(asset, float(yes_breakdown.p_selected))
    _no_conv_block = _dr.conviction_block_reason(asset, float(no_breakdown.p_selected))
    _yes_throttle_block = _dr.side_throttle_block("yes", now.timestamp(), asset=asset) or _dr.strip_concentration_block(
        "yes", float(yes_breakdown.net_edge) * 100.0, ts=now.timestamp()
    )
    _no_throttle_block = _dr.side_throttle_block("no", now.timestamp(), asset=asset) or _dr.strip_concentration_block(
        "no", float(no_breakdown.net_edge) * 100.0, ts=now.timestamp()
    )
    _yes_ct_lane_block = _dr.countertrend_lane_block(asset, "yes", _dir_reg, z)
    _no_ct_lane_block = _dr.countertrend_lane_block(asset, "no", _dir_reg, z)
    # 2026-11-30 (post-loss audit): per-asset momentum countertrend veto for
    # the normal admission path.  The drift-blind probability cannot see a
    # single asset dumping inside a NEUTRAL cross-asset tape, so cbp/generic
    # entries were buying the fade side (YES into dumps) and settling wrong.
    # Reads the same feature_snapshot RTI returns as the velocity stack.
    _yes_mom_block = None
    _no_mom_block = None
    _yes_spike_pin_block = None
    _no_spike_pin_block = None
    try:
        _mom_sl = (feature_snapshot.by_asset or {}).get(str(asset).upper())
        _mom_rets = getattr(_mom_sl, "rti_returns", None) if _mom_sl is not None else None
        if _mom_rets:
            _yes_mom_block = _dr.momentum_countertrend_block("yes", _mom_rets, asset)
            _no_mom_block = _dr.momentum_countertrend_block("no", _mom_rets, asset)
            # 2026-12-14 (BTC-1730 YES@85 settled-0 replay): spike-created
            # pin guard.  The momentum veto above only catches fading —
            # it structurally cannot fire at a spike PEAK, where the fast
            # momentum is in the pin direction.  High-price favorites whose
            # displacement was created by a fast leg in an unconfirmed tape
            # carry the move's reversal variance at ~5:1 payoff asymmetry;
            # the driftless model prices the fresh displacement at face
            # value.  Binds every admission path like the momentum veto.
            _yes_spike_pin_block = _dr.spike_pin_entry_block(
                "yes", yes_price_cents, _mom_rets, _dir_reg, asset=asset
            )
            _no_spike_pin_block = _dr.spike_pin_entry_block(
                "no", no_price_cents, _mom_rets, _dir_reg, asset=asset
            )
    except Exception:
        _yes_mom_block = _no_mom_block = None
        _yes_spike_pin_block = _no_spike_pin_block = None
    # 2026-12-15 (KXDOGE15M-2130 NO@90 settled-YES photo-finish replay):
    # strike-orbiter guard.  The settlement banked-average model computes
    # extreme confidence from spot's instantaneous strike distance, but
    # when spot orbits the strike the contract is a knife-edge gamma
    # coin-flip — the distance was zero minutes ago and will be again.
    # Strike-crossing count is the direct measure; binds the same paths
    # as the spike guard (reversal/fade entries structurally exempt —
    # oscillation IS their thesis).  Side-agnostic: orbiting is equally
    # toxic for YES and NO favorites.
    try:
        _yes_orbiter_block = _dr.strike_orbiter_block(
            asset, strike_price, yes_price_cents, seconds_to_expiry=seconds_to_expiry
        )
        _no_orbiter_block = _dr.strike_orbiter_block(
            asset, strike_price, no_price_cents, seconds_to_expiry=seconds_to_expiry
        )
    except Exception:
        _yes_orbiter_block = _no_orbiter_block = None
    if _yes_orbiter_block is not None:
        indicators["yes_orbiter_block"] = _yes_orbiter_block
    if _no_orbiter_block is not None:
        indicators["no_orbiter_block"] = _no_orbiter_block
    # 2026-12-15 (KXETH15M-2345 NO@35 settled-YES replay): cheap-longshot
    # FLB guard.  The driftless model priced NO at 38.6% while spot sat
    # 15-26bp above the strike — the market's 35c already embeds the
    # favorite-longshot overpricing documented at 20-49c in Kalshi
    # crypto ladders (ContractTax: 30-39c settles 14.3%, -20.7pp;
    # NBER WP 35845: 20c settles 11-13%).  Claimed edges of +1-3c in
    # this band are phantom — the gap between a driftless idealization
    # and a market that prices more information than the model has.
    # Binds the same paths as the orbiter guard above.
    try:
        _yes_lotto_block = _dr.cheap_longshot_edge_block(
            "yes", yes_price_cents,
            float(yes_breakdown.net_edge) * 100.0,
        )
        _no_lotto_block = _dr.cheap_longshot_edge_block(
            "no", no_price_cents,
            float(no_breakdown.net_edge) * 100.0,
        )
    except Exception:
        _yes_lotto_block = _no_lotto_block = None
    if _yes_lotto_block is not None:
        indicators["yes_cheap_lotto_block"] = _yes_lotto_block
    if _no_lotto_block is not None:
        indicators["no_cheap_lotto_block"] = _no_lotto_block
    # 2026-11-08 (reversal-scalp lane): the same confirmed-regime +
    # opposite fast-leg signature that vetoes the exhausted trend side is
    # the momentum-flip signature that admits the countertrend side — the
    # whipsaw the defense layer detects is monetized, not just dodged.
    # ``*_rev_match`` is flag-independent (near-miss cohort telemetry); the
    # lane's own band/TTE/EV gate is the admission bound, and every shared
    # integrity gate still wraps the qualify clause.
    _yes_rev_match = _dr.reversal_scalp_match("yes", _dir_reg, _rti_fast)
    _no_rev_match = _dr.reversal_scalp_match("no", _dir_reg, _rti_fast)
    _yes_rev_block = _dr.reversal_scalp_block(
        price_cents=float(yes_price_cents) if yes_price_cents else None,
        net_ev_cents=float(yes_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
    ) if _yes_rev_match else None
    _no_rev_block = _dr.reversal_scalp_block(
        price_cents=float(no_price_cents) if no_price_cents else None,
        net_ev_cents=float(no_breakdown.net_edge) * 100.0,
        tte_seconds=(
            float(seconds_to_expiry) if seconds_to_expiry is not None else None
        ),
    ) if _no_rev_match else None
    _yes_rev_qualifies = (
        _yes_rev_match and _dr.reversal_scalp_enabled() and _yes_rev_block is None
        # 2026-12-15: reversal entries are exempt from the FLB premium
        # tier (fading is the thesis) but NOT the sub-20c hard floor —
        # even a fade cannot justify a documented ~zero-win-rate tail.
        and _dr.cheap_longshot_hard_floor_block(
            float(yes_price_cents) if yes_price_cents else None
        ) is None
    )
    _no_rev_qualifies = (
        _no_rev_match and _dr.reversal_scalp_enabled() and _no_rev_block is None
        and _dr.cheap_longshot_hard_floor_block(
            float(no_price_cents) if no_price_cents else None
        ) is None
    )
    indicators["yes_reversal_scalp_match"] = bool(_yes_rev_match)
    indicators["no_reversal_scalp_match"] = bool(_no_rev_match)
    indicators["yes_reversal_scalp_block"] = _yes_rev_block
    indicators["no_reversal_scalp_block"] = _no_rev_block
    # 2026-10-04: the book-flow confirmation gate exists to protect RESTING
    # (passive) entries from being picked off into adverse flow — an IOC
    # taker pays the ask once and never rests in the book, so the veto does
    # not apply to taker evaluations.  Counterfactual evidence agrees:
    # bookflow_* vetoes blocked 134 winners vs 74 losers at imb>=0.20.
    _bookflow_applies = route != "taker"
    _yes_bookflow_block = (
        _dr.bookflow_block_reason(feature_snapshot, asset, "yes", yes_price_cents)
        if _bookflow_applies else None
    )
    _no_bookflow_block = (
        _dr.bookflow_block_reason(feature_snapshot, asset, "no", no_price_cents)
        if _bookflow_applies else None
    )
    # 2026-10-07 (moneyness audit): a candidate pinned to the strike is a
    # coin flip — claimed edge there is regime-tilt noise, and the losing
    # tail rides to settlement under profit_only_v1.  Gate on market
    # structure (|dist| or |z| displacement), NOT on the model's own edge
    # claim: the counterfactual showed edge>=6c entries were net-negative
    # while |dist|>=10bp entries ran +78c.  dist is (spot-strike)/strike,
    # the same basis the audit ledger persists as distance_to_strike.
    _dist_frac = None
    try:
        if spot_price is not None and strike_price:
            _dist_frac = (float(spot_price) - float(strike_price)) / float(strike_price)
    except Exception:
        _dist_frac = None
    _coinflip_block = _dr.coin_flip_block_reason(_dist_frac, _coinflip_spot_z)
    # 2026-10-12 (operator directive): provisional-owned sides are exempt
    # from the coinflip veto — the cbp lanes exist to buy settlement data
    # in unqualified regions, pinned-to-strike cells included.  Formula
    # and threshold-cell paths keep the veto; the raw block stays in
    # telemetry via *_coinflip_exempt.
    _yes_coinflip_eff = _coinflip_block
    _no_coinflip_eff = _coinflip_block
    if _coinflip_block is not None:
        if _provisional_coinflip_exempt():
            # 2026-12-15 (XRP NO@60 knife-edge death replay): the paid-
            # telemetry exemption is price-capped.  Buying settlement data
            # in unqualified pinned-to-strike cells is cheap tuition at
            # 25-45c, but KXXRP15M-26DEC151400-00 paid 60c for a contract
            # whose spot sat ~3bp from the strike (z~0.05) — a pure coin
            # flip at favorite prices — and settled YES for the full
            # -60c.  The exemption's purpose (data acquisition) does not
            # scale with price: a coin-flip cell's information content is
            # the same at 60c as at 35c while the tuition doubles.
            # Above ``MERID_PROVISIONAL_COINFLIP_EXEMPT_MAX_PRICE_C``
            # (default 50c) the veto binds even provisional-owned cells.
            _cf_exempt_cap = float(os.environ.get(
                "MERID_PROVISIONAL_COINFLIP_EXEMPT_MAX_PRICE_C", "50"
            ))
            if (
                _yes_edge_thr is not None
                and _yes_edge_thr.provisional_cell_id is not None
                and (yes_price_cents is None or float(yes_price_cents) < _cf_exempt_cap)
            ):
                _yes_coinflip_eff = None
                indicators["yes_coinflip_exempt"] = _coinflip_block
            elif (
                _yes_edge_thr is not None
                and _yes_edge_thr.provisional_cell_id is not None
            ):
                indicators["yes_coinflip_exempt_price_capped"] = _coinflip_block
            if (
                _no_edge_thr is not None
                and _no_edge_thr.provisional_cell_id is not None
                and (no_price_cents is None or float(no_price_cents) < _cf_exempt_cap)
            ):
                _no_coinflip_eff = None
                indicators["no_coinflip_exempt"] = _coinflip_block
            elif (
                _no_edge_thr is not None
                and _no_edge_thr.provisional_cell_id is not None
            ):
                indicators["no_coinflip_exempt_price_capped"] = _coinflip_block
        if _no_cheap_qualifies:
            _no_coinflip_eff = None
            indicators["no_coinflip_cheap_exempt"] = _coinflip_block
        # 2026-12-09 (live near-miss audit): in_window settlement-lane evals
        # were dying on moneyness_coin_flip despite carrying the lane's own
        # edge floor (0.75c) — XRP NO@~88c p_side=0.966 +8.1c edge at TTE=22s
        # rejected 2026-12-08T23:29:39Z.  The veto exists for forecast-phase
        # coin flips (2026-12-02 SOL NO@62c -$3.72, mid-window Bachelier),
        # but in_window p_side is computed from >=MIN_OBSERVED banked CF RTI
        # prints — measurement, not forecast — so spot-pinned structure
        # cannot make the claim "regime-tilt noise".  Pre-window evals keep
        # the veto (no banked samples yet).
        if settlement_lane and not indicators.get("settlement_lane_pre_window"):
            _yes_coinflip_eff = None
            _no_coinflip_eff = None
            indicators["coinflip_settlement_lane_exempt"] = _coinflip_block
    # 2026-12-06 (24h loss replay): mid-price dead-zone guard.  Entries
    # whose effective cost sits in [LO, HI) are the thrice-falsified
    # disagreement cohort — coin-flip-zone prices where no lane owns a
    # structural edge and the market, not the model, is usually right.
    # Replay evidence: the only two entries in the zone across the last
    # 24h (NO@55c/57c effective, TTE ~600-720s, maker fills) both lost;
    # all 73 deep-tail in-band entries produced the session's net profit.
    # Binds EVERY admission path — a lane that wants mid-price entries
    # must be explicitly exempted and bring counterfactual evidence.
    _dz_lo = float(os.environ.get("MERID_DEAD_ZONE_LO_CENTS", "30"))
    _dz_hi = float(os.environ.get("MERID_DEAD_ZONE_HI_CENTS", "80"))
    _dz_on = os.environ.get("MERID_DEAD_ZONE_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on"
    )
    _dz_exempt_rev = "reversal_scalp" in os.environ.get(
        "MERID_DEAD_ZONE_EXEMPT_LANES", ""
    ).lower()

    def _deadzone_block(px_cents, side):
        if not _dz_on or px_cents is None:
            return None
        try:
            p = float(px_cents)
        except (TypeError, ValueError):
            return None
        if _dz_lo <= p < _dz_hi:
            return f"mid_price_dead_zone_{side}"
        return None

    _yes_deadzone_block = _deadzone_block(yes_price_cents, "yes")
    _no_deadzone_block = _deadzone_block(no_price_cents, "no")
    if _dz_exempt_rev:
        if _yes_rev_qualifies:
            _yes_deadzone_block = None
        if _no_rev_qualifies:
            _no_deadzone_block = None
    if _yes_deadzone_block is not None:
        indicators["yes_deadzone_block"] = _yes_deadzone_block
    if _no_deadzone_block is not None:
        indicators["no_deadzone_block"] = _no_deadzone_block

    # Price cap applies to NO unconditionally; YES applies it only on the
    # normal path — the trend_yes_hi lane (91-94c) is separately gated.
    _yes_price_cap_block = _dr.entry_price_cap_block_reason(
        yes_price_cents, side="yes", asset=asset
    )
    _no_price_cap_block = _dr.entry_price_cap_block_reason(
        no_price_cents, side="no", asset=asset
    )
    if settlement_lane:
        # 2026-10-12: the moneyness cap encodes normal-path cohort losses
        # (model-vs-book divergence).  The settlement lane's claim is
        # banked-sample arithmetic, not the live model — its own bound is
        # MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS (also enforced post-selection
        # as settlement_lane_price_cap).  An explicit per-asset override
        # (e.g. MERID_..._NO_XRP=1) still applies in-lane: that veto came
        # from realized asset-specific losses, not a price-band argument.
        # 2026-10-27 (NO-side mirror): a lane-scoped override
        # MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_{SIDE}_{ASSET} is
        # consulted before the normal-path per-asset cap — the bounded
        # exception that restores the YES-side in-lane domain for NO
        # converged favorites on BTC/ETH/DOGE/SOL.  XRP-NO has no override:
        # its audited cap=1 veto stays binding.
        _lane_px_cap = float(MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS)
        for _cap_side, _cap_px in (
            ("yes", yes_price_cents),
            ("no", no_price_cents),
        ):
            _asset_key = (
                "MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_"
                f"{_cap_side.upper()}_{str(asset).upper()}"
            )
            _asset_raw = os.environ.get(_asset_key)
            if _asset_raw in (None, ""):
                _asset_raw = os.environ.get(
                    "MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_"
                    f"{_cap_side.upper()}_{str(asset).upper()}"
                )
            _cap_c = _lane_px_cap
            if _asset_raw not in (None, ""):
                try:
                    _cap_c = min(_cap_c, float(_asset_raw))
                except (TypeError, ValueError):
                    pass
            _cap_blk = None
            if _cap_px is not None and _cap_c > 0.0 and float(_cap_px) > _cap_c:
                _cap_blk = f"entry_price_cap_{float(_cap_px):.0f}c_gt_{_cap_c:.0f}c_lane"
            elif _cap_px is not None:
                # 2026-10-14: the measured toxic pocket is a settlement-
                # outcome finding — same evidence class as the per-asset
                # overrides this lane already honors, so it applies in-lane.
                _band = _dr.moneyness_blocked_band_cents(_cap_side, asset)
                if _band is not None and _band[0] <= float(_cap_px) <= _band[1]:
                    _cap_blk = (
                        f"entry_price_cap_{float(_cap_px):.0f}c_band_"
                        f"{_band[0]:.0f}-{_band[1]:.0f}c_lane"
                    )
            if _cap_side == "yes":
                _yes_price_cap_block = _cap_blk
            else:
                _no_price_cap_block = _cap_blk
    # Cap-exception probes (2026-11-06 generalization of Experiment B): a
    # scoped flag (MERID_PRICE_CAP_EXCEPT_{ASSET}_{SIDE} or the side-wide
    # _{SIDE}) lets an above-cap candidate through only when its
    # reserve-stacked net EV at the fresh executable price clears the
    # configured floor (default +2.0c).  Blocked-band vetoes ('_band_'
    # reasons) are never cleared and the side's throttle suspension still
    # binds.  Every other veto is untouched — exploration authorization
    # for the stale-evidence cohort, not production promotion.
    for _exc_side in ("yes", "no"):
        _exc_px = yes_price_cents if _exc_side == "yes" else no_price_cents
        _exc_bd = yes_breakdown if _exc_side == "yes" else no_breakdown
        _exc_thr = (
            _yes_throttle_block if _exc_side == "yes" else _no_throttle_block
        )
        _exc_blk = (
            _yes_price_cap_block if _exc_side == "yes" else _no_price_cap_block
        )
        if (
            _exc_blk is not None
            and "_band_" not in str(_exc_blk)
            and _exc_px is not None
            and _exc_bd is not None
            and _exc_thr is None
            and _dr._moneyness_cap_exception(
                _exc_side,
                asset,
                float(_exc_px),
                (
                    float(_exc_bd.net_edge) * 100.0
                    if _exc_bd.net_edge is not None
                    else None
                ),
            )
        ):
            indicators[f"{_exc_side}_price_cap_exception"] = (
                "%s_%s_cons_ev>=%.1f"
                % (str(asset).lower(), _exc_side, float(_exc_bd.net_edge) * 100.0)
            )
            if _exc_side == "yes":
                _yes_price_cap_block = None
            else:
                _no_price_cap_block = None
    if not settlement_lane:
        for _relief_side, _relief_px, _relief_bd, _relief_block in (
            ("yes", yes_price_cents, yes_breakdown, _yes_price_cap_block),
            ("no", no_price_cents, no_breakdown, _no_price_cap_block),
        ):
            # 2026-12-15: blocked-band vetoes are never cleared by the EV
            # relief — same rule as the cap-except probes.  The band is a
            # realized-fill falsification (70-89.99c ran -7..-13c/mkt four
            # independent times); every band entry claims >=2c edge by
            # construction, so a relief keyed on the edge claim re-opens
            # the exact cohort the band exists to close.
            if (
                _relief_block is not None
                and "_band_" not in str(_relief_block)
                and _relief_bd is not None and _dr.moneyness_ev_relief(
                    _relief_side, asset, _relief_px,
                    float(_relief_bd.net_edge) * 100.0 if _relief_bd.net_edge is not None else None,
                )
            ):
                indicators[f"{_relief_side}_legacy_price_veto"] = _relief_block
                indicators[f"{_relief_side}_moneyness_ev_relief"] = True
                if _relief_side == "yes":
                    _yes_price_cap_block = None
                else:
                    _no_price_cap_block = None
    # 91-94c YES window: the lane's strict-gate failure (armed) or the
    # reserved-window price with the lane off both own the terminal reason.
    # trend_yes_hi_block() deliberately returns its band sentinel for
    # out-of-band prices when armed (fail-closed for direct callers); that
    # sentinel is not a terminal veto for ordinary-price YES candidates.
    _yes_lane_terminal = (
        (
            _yes_trend_hi_block
            or (
                "trend_yes_hi_disabled"
                if not _dr.trend_yes_hi_enabled()
                else None
            )
        )
        if _yes_hi_price
        else None
    )
    indicators.update({
        "yes_regime_block": _yes_regime_block,
        "no_regime_block": _no_regime_block,
        "yes_conviction_block": _yes_conv_block,
        "no_conviction_block": _no_conv_block,
        "yes_throttle_block": _yes_throttle_block,
        "no_throttle_block": _no_throttle_block,
        "yes_ct_lane_block": _yes_ct_lane_block,
        "no_ct_lane_block": _no_ct_lane_block,
        "yes_momentum_block": _yes_mom_block,
        "no_momentum_block": _no_mom_block,
        "yes_spike_pin_block": _yes_spike_pin_block,
        "no_spike_pin_block": _no_spike_pin_block,
        "yes_orbiter_block": _yes_orbiter_block,
        "no_orbiter_block": _no_orbiter_block,
        "yes_bookflow_block": _yes_bookflow_block,
        "no_bookflow_block": _no_bookflow_block,
        "yes_coinflip_block": _yes_coinflip_eff,
        "no_coinflip_block": _no_coinflip_eff,
        "coinflip_block_raw": _coinflip_block,
        "coinflip_spot_z": _coinflip_spot_z,
        "yes_price_cap_block": _yes_price_cap_block,
        "no_price_cap_block": _no_price_cap_block,
        "moneyness_dist_frac": _dist_frac,
        "yes_trend_hi_price": _yes_hi_price,
        "yes_trend_hi_block": _yes_trend_hi_block,
        "yes_trend_hi_qualifies": bool(_yes_trend_hi_qualifies),
        "yes_pinned_fav_price": _yes_pf_price,
        "no_pinned_fav_price": _no_pf_price,
        "yes_pinned_fav_block": _yes_pf_block,
        "no_pinned_fav_block": _no_pf_block,
        "yes_pinned_fav_qualifies": bool(_yes_pf_qualifies),
        "no_pinned_fav_qualifies": bool(_no_pf_qualifies),
        "no_cheap_qualifies": bool(_no_cheap_qualifies),
    })

    # 2026-09-30: side-specific depth eligibility.  A side whose executable
    # book cannot absorb one contract is ineligible on its own; it must not
    # poison the opposite side via the (now both-empty-only) confidence floor.
    # 2026-10-16 (no-trade audit): ``yes_depth_cc``/``no_depth_cc`` measure
    # the ask-side liquidity a TAKER consumes when crossing the spread.
    # Post-only routes (maker/maker_bid/empirical_marginal_maker) rest a
    # limit order at their price and ADD liquidity — requiring own-side
    # ask depth for them is a category error that rejected otherwise
    # eligible resting candidates on thin asks while the bid queue they
    # would join was healthy.  Book non-emptiness is still enforced by the
    # confidence floor (either side >= 1 contract) and quote-coherence
    # gates upstream; fill risk stays priced via the ASR/fill-prob terms.
    _posts_liquidity = route in (
        "maker",
        "maker_bid",
        "empirical_marginal_maker",
    )
    yes_depth_ok = _posts_liquidity or yes_depth_cc >= 100.0
    no_depth_ok = _posts_liquidity or no_depth_cc >= 100.0
    if _posts_liquidity and (yes_depth_cc < 100.0 or no_depth_cc < 100.0):
        indicators["depth_gate_post_only_bypass"] = {
            "route": route,
            "yes_depth_cc": float(yes_depth_cc),
            "no_depth_cc": float(no_depth_cc),
        }
    # Audit vector: stamp every primitive gate flag so the decision-audit
    # ledger can persist the complete gate evaluation (not just the first
    # live blocker).  Purely additive — no gate reads these keys.
    indicators.update({
        "yes_depth_ok": bool(yes_depth_ok),
        "no_depth_ok": bool(no_depth_ok),
        "yes_evidence_ok": bool(yes_evidence_ok),
        "no_evidence_ok": bool(no_evidence_ok),
        "yes_evidence_reason": locals().get("yes_evidence_reason"),
        "no_evidence_reason": locals().get("no_evidence_reason"),
        "tail_guard_violation_yes": bool(tail_guard_violation_yes),
        "tail_guard_violation_no": bool(tail_guard_violation_no),
        "yes_min_p_selected": float(yes_min_p),
        "no_min_p_selected": float(no_min_p),
    })
    # Two mutually exclusive YES qualification paths: the normal cell/formula
    # gates (inert while the ask sits in the 91-94c hi-price window) and the
    # armed trend-aligned hi-price lane (stricter: confirmed rally, breadth,
    # BTC/asset momentum, p>=0.94, net EV>=3c, TTE 120-300s, no recent adverse
    # m5 in the lane).  Integrity gates — depth, tail guard, evidence,
    # throttle, book-flow — wrap both paths.
    # 2026-10-04: a provisional cell with a NEGATIVE min-EV floor admits
    # shallow-negative-EV candidates as bounded evidence buys (env-bounded
    # by MERID_PROVISIONAL_MIN_EV_FLOOR_C / per-side overrides).  The
    # ``p_selected > cost_basis`` gate is the positive-EV requirement stated
    # a second time — applied unconditionally it makes every negative floor
    # unreachable by construction (~95 floor-clearing rescued candidates
    # vetoed in one run under no_positive_executable_edge).  Inside a
    # negative-floor provisional domain the cell floor is the sole economics
    # gate; depth/tail/evidence/throttle/bookflow/regime/conviction/
    # countertrend and the lane's own caps still apply unchanged.
    _yes_cbp_neg_floor = (
        _yes_edge_thr.provisional_cell_id is not None and yes_min_edge < 0.0
    )
    _no_cbp_neg_floor = (
        _no_edge_thr.provisional_cell_id is not None and no_min_edge < 0.0
    )
    indicators["yes_cbp_neg_floor_p_bypass"] = bool(_yes_cbp_neg_floor)
    indicators["no_cbp_neg_floor_p_bypass"] = bool(_no_cbp_neg_floor)

    # 2026-10-04 (EPC double-count fix): when a validated empirical cell
    # supplied the side's probability, the reserve-stacked net_edge still
    # carries the model's own FLB/uncertainty charges — uncertainty the
    # cell's walk-forward LCB already encodes.  The economics leg accepts
    # max(reserve-stacked edge, price-adjusted empirical LCB): the cell's
    # conservative bound may satisfy the threshold but never clears a bar
    # it doesn't reach.
    def _epc_eff_edge(side: str, bd: EdgeBreakdown) -> float:
        if not indicators.get(f"{side}_epc_applied"):
            return float(bd.net_edge)
        _lcb = indicators.get(f"{side}_epc_adj_lcb_cents")
        if _lcb is None:
            return float(bd.net_edge)
        return max(float(bd.net_edge), float(_lcb) / 100.0)

    _yes_eff_edge = _epc_eff_edge("yes", yes_breakdown)
    _no_eff_edge = _epc_eff_edge("no", no_breakdown)
    indicators["yes_epc_eff_edge_cents"] = _yes_eff_edge * 100.0
    indicators["no_epc_eff_edge_cents"] = _no_eff_edge * 100.0

    # 2026-12-08 (operator directive): dead-zone taker exemption — the
    # in-zone block exists for maker adverse selection (NO 50-69 maker
    # realized -34.8c, NO 75-79 maker -41.2c), but the same band's TAKER
    # cohort measured +5.67c realized (n=6, cf_unfilled +6.3c) — paying the
    # ask once carries none of the resting-quote pick-off risk.  A taker
    # eval in-zone may therefore qualify when effective net edge clears
    # the elevated floor; maker routes stay blocked and every other gate
    # (depth, evidence, regime, caps, router revalidation) still applies.
    # 2026-12-09: band cap — the 70-79c slice is toxic on BOTH routes
    # (maker -41.1c n=7, taker -29.2c n=3) so the exemption only reaches
    # below MERID_DEAD_ZONE_TAKER_MAX_PRICE_CENTS; that slice stays fully
    # dead-zoned for every route.
    _dz_taker_min_edge = (
        float(os.environ.get("MERID_DEAD_ZONE_TAKER_MIN_EDGE_CENTS", "4.0")) / 100.0
    )
    _dz_taker_max_px = float(
        os.environ.get("MERID_DEAD_ZONE_TAKER_MAX_PRICE_CENTS", "70")
    )
    if route == "taker" and _dz_taker_min_edge > 0:
        if (
            _yes_deadzone_block is not None
            and _yes_eff_edge >= _dz_taker_min_edge
            and (yes_price_cents is None or float(yes_price_cents) < _dz_taker_max_px)
        ):
            indicators["yes_deadzone_block_was"] = _yes_deadzone_block
            _yes_deadzone_block = None
            indicators["yes_deadzone_block"] = None
            indicators["yes_deadzone_taker_exempt"] = True
        if (
            _no_deadzone_block is not None
            and _no_eff_edge >= _dz_taker_min_edge
            and (no_price_cents is None or float(no_price_cents) < _dz_taker_max_px)
        ):
            indicators["no_deadzone_block_was"] = _no_deadzone_block
            _no_deadzone_block = None
            indicators["no_deadzone_block"] = None
            indicators["no_deadzone_taker_exempt"] = True

    # 2026-10-05 (canary): the countertrend regime block is an elevated
    # floor, not a categorical veto, under MERID_COUNTER_REGIME_MODE=penalty.
    # A counter-regime side may qualify only when its effective net edge
    # clears the absolute floor AND the quote owner is not degraded; the
    # ordinary economics bound still applies on top.  Same-direction and
    # deep-ITM sides are unaffected (``regime_entry_block`` returns None).
    _yes_cr_penalty = MERID_COUNTER_REGIME_MODE_YES == "penalty"
    _no_cr_penalty = MERID_COUNTER_REGIME_MODE_NO == "penalty"
    _yes_regime_ok = _yes_regime_block is None or (
        _yes_cr_penalty
        and _yes_eff_edge >= MERID_COUNTER_REGIME_MIN_EDGE
        and (MERID_COUNTER_REGIME_ALLOW_DEGRADED or not indicators.get("quote_degraded_mode"))
    )
    _no_regime_ok = _no_regime_block is None or (
        _no_cr_penalty
        and _no_eff_edge >= MERID_COUNTER_REGIME_MIN_EDGE_NO
        and (MERID_COUNTER_REGIME_ALLOW_DEGRADED or not indicators.get("quote_degraded_mode"))
    )
    indicators.update({
        "counter_regime_mode": MERID_COUNTER_REGIME_MODE,
        "counter_regime_mode_yes": MERID_COUNTER_REGIME_MODE_YES,
        "counter_regime_mode_no": MERID_COUNTER_REGIME_MODE_NO,
        "counter_regime_min_edge_cents": MERID_COUNTER_REGIME_MIN_EDGE * 100.0,
        "yes_counter_regime_admitted": bool(
            _yes_regime_block is not None and _yes_regime_ok
        ),
        "no_counter_regime_admitted": bool(
            _no_regime_block is not None and _no_regime_ok
        ),
    })

    # 2026-11-16: pinned-fav regime guard.  ``_yes_pf_qualifies`` /
    # ``_no_pf_qualifies`` were computed upstream of ``_yes_regime_ok`` /
    # ``_no_regime_ok`` and never consulted them, so an in-band favorite
    # could qualify against a confirmed adverse regime.  Re-bind the pf
    # qualifiers now that the regime verdict is known.  Rebinding the
    # variables (not just the yes/no_qualifies expression) keeps every
    # downstream consumer — selection, lane stamping, per-side block
    # reasons — consistent.
    #
    # 2026-12-14: categorical countertrend veto, deep-ITM exemption removed
    # for this lane.  The prior binding had two compounding flaws:
    #
    #   1. Penalty-mode circularity — the soft ``_X_regime_ok`` check admits
    #      countertrend entries when measured edge exceeds the penalty
    #      threshold, but the edge is measured against the SAME driftless
    #      model whose pin probability is upward-biased countertrend.  The
    #      apparent edge IS the bias; no positive penalty threshold can
    #      compensate for it.
    #   2. The deep-ITM exemption swallowed the guard for exactly the
    #      lane's loss cohort.  z>=0.6 (Phi=73%) is shallower than the
    #      lane's own pin filter (p>=0.85, z~1.04), so "exempt" entries
    #      were never genuinely settlement-aligned in the lane's own
    #      terms.  Both documented countertrend pin-breaks (SOL NO@95 in
    #      RALLY_CONFIRMED 2026-11-28, -$1.90; DOGE NO@87 settled YES
    #      2026-11-18, -$4.94) sat inside the exempt cohort.
    #
    # External evidence (2026-12-14 review): crypto intraday momentum
    # continuation is documented (Shen 2022; Wen et al. 2022); first-
    # passage theory makes driftless pin probabilities upward-biased
    # under adverse drift; resting binary bids fill ~99% of the time
    # when the market moves against them (Mettu 2026) and one-sided
    # informed flow predicts maker losses (Bartlett & O'Hara, 41.6M
    # Kalshi trades); 0DTE pin behavior is regime-dependent — pins
    # break in trend regimes and accelerate once broken.  At the lane's
    # 10-19:1 payoff asymmetry, a 90c countertrend entry needs true
    # hold-probability above ~91% to clear breakeven; under even 0.5
    # sigma of adverse drift that requires driftless z>1.84 — a pin the
    # market would price at 96-97c, never inside the lane band.  The
    # edge signal in countertrend conditions is therefore anti-correlated
    # with truth exactly when it looks strongest.  Trend-aligned and
    # NEUTRAL-regime pins are unaffected: the block only fires for
    # CONFIRMED adverse regimes.
    if MERID_PINNED_FAV_REGIME_GUARD:
        _yes_pf_regime_block = _dr.regime_entry_block(
            _dir_reg, "yes", z, allow_deep_itm_exemption=False
        )
        _no_pf_regime_block = _dr.regime_entry_block(
            _dir_reg, "no", z, allow_deep_itm_exemption=False
        )
        if _yes_pf_qualifies and _yes_pf_regime_block is not None:
            _yes_pf_qualifies = False
            indicators["yes_pf_regime_blocked"] = _yes_pf_regime_block
            indicators["yes_pinned_fav_qualifies"] = False
        if _no_pf_qualifies and _no_pf_regime_block is not None:
            _no_pf_qualifies = False
            indicators["no_pf_regime_blocked"] = _no_pf_regime_block
            indicators["no_pinned_fav_qualifies"] = False

    # 2026-11-17: extend the same regime binding to the sibling rescue
    # lanes.  Each qualifier was computed upstream of ``_X_regime_ok``;
    # rebinding the variable (not just the yes/no_qualifies expression)
    # keeps selection, lane stamping and block reasons consistent, exactly
    # as the pf guard above.  ``regime_entry_block`` returns None for
    # trend-aligned and deep-ITM sides, so this only restricts genuine
    # countertrend admission; NEUTRAL-regime lane probes are unaffected.
    #
    # 2026-12-14: hard veto for rescue lanes.  The original binding used
    # ``_X_regime_ok`` which incorporates the counter-regime penalty mode —
    # for NO the default is "penalty" with min_edge 0.0, so ANY positive
    # edge overrode the regime block.  Rescue lanes are thin-edge bounded
    # probes by design; they lack the model confidence margin to justify
    # penalty-mode countertrend admission.  The 2026-11-17 incident (0/5
    # cheap_no losses in rallies) and the 2026-12-14 post-restart losses
    # (3/4 settlement losses were countertrend cheap_no in RALLY_CONFIRMED)
    # both trace to this gap.  The guard now checks ``_X_regime_block``
    # directly — a non-None block is a categorical veto for rescue lanes,
    # regardless of penalty mode or edge magnitude.  Normal-path entries
    # keep the soft penalty-mode behavior through ``_X_regime_ok``.
    if MERID_RESCUE_LANE_REGIME_GUARD:
        if _yes_trend_hi_qualifies and _yes_regime_block is not None:
            _yes_trend_hi_qualifies = False
            indicators["yes_trend_hi_regime_blocked"] = _yes_regime_block
            indicators["yes_trend_hi_qualifies"] = False
        if _yes_drift_qualifies and _yes_regime_block is not None:
            _yes_drift_qualifies = False
            indicators["yes_drift_regime_blocked"] = _yes_regime_block
        if _no_drift_qualifies and _no_regime_block is not None:
            _no_drift_qualifies = False
            indicators["no_drift_regime_blocked"] = _no_regime_block
        if _no_cheap_qualifies and _no_regime_block is not None:
            _no_cheap_qualifies = False
            indicators["no_cheap_regime_blocked"] = _no_regime_block
            indicators["no_cheap_qualifies"] = False
        if _yes_late_taker_qualifies and _yes_regime_block is not None:
            _yes_late_taker_qualifies = False
            indicators["yes_late_taker_regime_blocked"] = _yes_regime_block
        if _no_late_taker_qualifies and _no_regime_block is not None:
            _no_late_taker_qualifies = False
            indicators["no_late_taker_regime_blocked"] = _no_regime_block

    # 2026-10-04: marginal-band rescue slack.  Only positive thresholds in the
    # 50-89c executable band relax; bounded negative-floor lanes keep their own
    # edge bound, and >89c/<50c near-misses are counterfactually unprofitable.
    # Taker-route evaluations only: the counterfactual was measured on ask-price
    # fills; a resting-bid (maker) fill is a different, adverse-selected
    # distribution and must not inherit the slack.
    _mb_on_route = route == "taker"
    # Experiment A: the empirical_marginal_maker route gets its own bounded
    # slack — δ=0.5c, bid-priced (non-marketable) entry, inside the declared
    # 4-10min / 50-89c domain, and denied to evidence-escape-owned sides
    # (an escape override already consumed the side's evidence budget).
    _emm_on_route = route == "empirical_marginal_maker"
    # 2026-10-12 cohort release rule (see MERID_MARGINAL_BAND_SIDES block):
    #   allow_live = side in SIDES and asset in LIVE_ASSETS
    #              and 0 < threshold - net_edge <= slack
    #              and tte outside the final tail
    #              and route in {taker, empirical_marginal_maker}.
    # Denied cohorts keep computing the identical near-miss as shadow
    # telemetry — recorded, never admitted — so BTC/ETH and YES-side
    # outcomes accumulate out-of-sample evidence.
    _mb_tte_ok = float(seconds_to_expiry) >= MERID_MARGINAL_BAND_MIN_TTE_S

    def _mb_live(side: str) -> bool:
        return (
            side in MERID_MARGINAL_BAND_SIDES
            and str(asset).upper() in MERID_MARGINAL_BAND_LIVE_ASSETS
            and _mb_tte_ok
        )

    # Domain slack (price band + positive threshold + TTE floor) — computed
    # for every side on a slack route so denied cohorts record the would-be
    # rescue as shadow telemetry.
    _yes_band_slack = (
        _marginal_band_slack(float(yes_breakdown.executable_entry_price) * 100.0)
        if (_mb_on_route and _mb_tte_ok and yes_min_edge > 0.0)
        else 0.0
    )
    _no_band_slack = (
        _marginal_band_slack(float(no_breakdown.executable_entry_price) * 100.0)
        if (_mb_on_route and _mb_tte_ok and no_min_edge > 0.0)
        else 0.0
    )
    if _emm_on_route:
        # The EMM slack is its own domain (TTE 240-600s already clears the
        # final-tail floor); the cohort restriction applies identically.
        _yes_band_slack = (
            _marginal_maker_slack(
                float(yes_breakdown.executable_entry_price) * 100.0,
                seconds_to_expiry,
            )
            if (
                yes_min_edge > 0.0
                and _mb_tte_ok
                and indicators.get("yes_admission_owner") != "evidence_escape"
            )
            else 0.0
        )
        _no_band_slack = (
            _marginal_maker_slack(
                float(no_breakdown.executable_entry_price) * 100.0,
                seconds_to_expiry,
            )
            if (
                no_min_edge > 0.0
                and _mb_tte_ok
                and indicators.get("no_admission_owner") != "evidence_escape"
            )
            else 0.0
        )
    _mb_yes_slack = _yes_band_slack if _mb_live("yes") else 0.0
    _mb_no_slack = _no_band_slack if _mb_live("no") else 0.0
    # 2026-10-14 (veto counterfactual, TTE split): NO-side sub-threshold
    # misses settled +4.5..+5.1c/tr at every miss depth on every route in
    # the mid-window (TTE 180-660s) — the dynamic bound over-rejects there.
    # Early-window misses (TTE>660s) LOST -1.2c/tr, so the relief is
    # TTE-scoped to the measured mid-window and price-scoped above the
    # FLB-toxic sub-35c region.  The 0.0 floor keeps NPEE as the economic
    # boundary.
    _mw_no_relief = 0.0
    if (
        MERID_EDGE_MIDWIN_RELIEF_CENTS_NO > 0.0
        and no_min_edge > 0.0
        and MERID_EDGE_MIDWIN_TTE_LO_S <= float(seconds_to_expiry) <= MERID_EDGE_MIDWIN_TTE_HI_S
        and no_breakdown.executable_entry_price * 100.0 >= MERID_EDGE_MIDWIN_MIN_PRICE_CENTS_NO
        # 2026-12-15: raw-claim floor — see MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS.
        and float(no_breakdown.gross_edge) * 100.0 >= MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS
    ):
        _mw_no_relief = MERID_EDGE_MIDWIN_RELIEF_CENTS_NO / 100.0
        indicators["no_midwin_relief_cents"] = _mw_no_relief * 100.0
    # 2026-10-20 (full-log settled recut): YES mid-window misses measured
    # +3.68c/tr on the released domain (+4.63c ex-BTC) — the earlier -2.9c
    # figure did not reproduce on the authoritative join.  Same domain,
    # same NPEE floor; MERID_EDGE_MIDWIN_EXCLUDED_ASSETS_YES keeps the
    # measured-flat BTC cell bound.
    _mw_yes_relief = 0.0
    if (
        MERID_EDGE_MIDWIN_RELIEF_CENTS_YES > 0.0
        and yes_min_edge > 0.0
        and MERID_EDGE_MIDWIN_TTE_LO_S <= float(seconds_to_expiry) <= MERID_EDGE_MIDWIN_TTE_HI_S
        and yes_breakdown.executable_entry_price * 100.0 >= MERID_EDGE_MIDWIN_MIN_PRICE_CENTS_YES
        and str(asset).upper() not in MERID_EDGE_MIDWIN_EXCLUDED_ASSETS_YES
        # 2026-12-15: raw-claim floor — symmetric with the NO side.
        and float(yes_breakdown.gross_edge) * 100.0 >= MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS
    ):
        _mw_yes_relief = MERID_EDGE_MIDWIN_RELIEF_CENTS_YES / 100.0
        indicators["yes_midwin_relief_cents"] = _mw_yes_relief * 100.0
    # Negative-floor lanes own their bound — relief may lower a positive
    # bound to 0.0 but must never raise a paid-exploration floor.
    _yes_edge_eff_bound = (
        max(0.0, yes_min_edge - _mb_yes_slack - _mw_yes_relief)
        if yes_min_edge >= 0.0
        else yes_min_edge
    )
    _no_edge_eff_bound = (
        max(0.0, no_min_edge - _mb_no_slack - _mw_no_relief)
        if no_min_edge >= 0.0
        else no_min_edge
    )
    # A "rescued" side is one that would have failed without the slack —
    # stamped so routing can realize the ask-priced fill the counterfactual
    # measured, and so the rescue lane has its own outcome cohort.
    _yes_mb_rescued = (
        _mb_yes_slack > 0.0
        and _yes_eff_edge > 0.0
        and _yes_eff_edge >= _yes_edge_eff_bound
        and _yes_eff_edge < yes_min_edge
    )
    _no_mb_rescued = (
        _mb_no_slack > 0.0
        and _no_eff_edge > 0.0
        # Slack-only bound: with midwin relief also lowering the effective
        # bound, a >1c miss admitted by relief alone must NOT claim the
        # marginal_band cohort stamp - attribution stays honest.
        and _no_eff_edge >= max(0.0, no_min_edge - _mb_no_slack)
        and _no_eff_edge < no_min_edge
    )
    # Mid-window relief admitted this side: it clears only because the
    # relief lowered the bound.  Stamped so the relieved bound — not the
    # pre-relief one — flows to min_required_edge / submit-time
    # revalidation, and so outcome joins can isolate the released cohort.
    _no_mw_rescued = (
        _mw_no_relief > 0.0
        and _no_eff_edge > 0.0
        and _no_eff_edge >= _no_edge_eff_bound
        and _no_eff_edge < no_min_edge
    )
    _yes_mw_rescued = (
        _mw_yes_relief > 0.0
        and _yes_eff_edge > 0.0
        and _yes_eff_edge >= _yes_edge_eff_bound
        and _yes_eff_edge < yes_min_edge
    )
    # Shadow rescue: a denied-cohort side that would have been admitted under
    # the unrestricted slack rule.  Never lowers the bound — the record is
    # the out-of-sample evidence BTC/ETH and YES-side cohorts must produce
    # before any promotion.
    _yes_mb_shadow_rescued = (
        _yes_band_slack > 0.0
        and not _mb_live("yes")
        and _yes_eff_edge > 0.0
        and _yes_eff_edge >= (yes_min_edge - _yes_band_slack)
        and _yes_eff_edge < yes_min_edge
    )
    _no_mb_shadow_rescued = (
        _no_band_slack > 0.0
        and not _mb_live("no")
        and _no_eff_edge > 0.0
        and _no_eff_edge >= (no_min_edge - _no_band_slack)
        and _no_eff_edge < no_min_edge
    )
    if (
        _mb_yes_slack > 0.0
        or _mb_no_slack > 0.0
        or _yes_band_slack > 0.0
        or _no_band_slack > 0.0
    ):
        indicators["marginal_band"] = {
            "enabled": True,
            "route": route,
            "asset": str(asset).upper(),
            "slack_cents": (
                EMM_SLACK if _emm_on_route else MERID_MARGINAL_BAND_SLACK
            ) * 100.0,
            "yes_slack_cents": _mb_yes_slack * 100.0,
            "no_slack_cents": _mb_no_slack * 100.0,
            "yes_rescued": bool(_yes_mb_rescued),
            "no_rescued": bool(_no_mb_rescued),
            "yes_live": bool(_mb_live("yes")),
            "no_live": bool(_mb_live("no")),
            "tte_floor_s": MERID_MARGINAL_BAND_MIN_TTE_S,
            "yes_shadow_rescued": bool(_yes_mb_shadow_rescued),
            "no_shadow_rescued": bool(_no_mb_shadow_rescued),
        }
    # A rescued side's admission bound IS the slackened threshold — every
    # downstream re-gate (loop lane-EV floor, router stale-decision check)
    # must compare against it, not the un-slackened policy threshold.
    if _yes_mb_rescued:
        indicators["yes_effective_required_edge_cents"] = (
            _yes_edge_eff_bound * 100.0
        )
    if _no_mb_rescued:
        indicators["no_effective_required_edge_cents"] = (
            _no_edge_eff_bound * 100.0
        )

    # 2026-10-05 (post-audit): restamp the enforced edge-bound surface AFTER
    # every mutation is complete.  The decomposition stamps at ~3195 and the
    # best-side stamps at ~3590 predate the CAUTION-margin bump (3664) and the
    # marginal-band slack (3832) — observed live: effective_required_edge=2.0c
    # recorded while 4.0c was actually enforced, so rejects read as
    # "shortfall 0.0" against the true bound.  Fields below are the
    # post-mutation truth the gate applied:
    #   *_route_required_edge_cents   post-caution policy bound for this route
    #   *_effective_gate_edge_cents   the bound actually compared (post-slack)
    #   *_gate_ev_cents               the quantity compared (EPC-LCB adjusted)
    #   *_true_shortfall_cents        max(0, gate_bound - gate_ev)
    for _pfx, _bd, _bnd, _eff in (
        ("yes", yes_breakdown, _yes_edge_eff_bound, _yes_eff_edge),
        ("no", no_breakdown, _no_edge_eff_bound, _no_eff_edge),
    ):
        _min_e = yes_min_edge if _pfx == "yes" else no_min_edge
        # mb- and mw-rescued sides alike were admitted under the relaxed
        # bound — the stamped required edge must be the relieved bound or
        # downstream re-gates compare against a bound the side never had
        # to clear.
        _rescued = (
            (_yes_mb_rescued or _yes_mw_rescued)
            if _pfx == "yes"
            else (_no_mb_rescued or _no_mw_rescued)
        )
        _pf_admitted_s = (
            _yes_pf_qualifies if _pfx == "yes" else _no_pf_qualifies
        )
        _midband_lane_admitted_s = bool(
            (_yes_drift_qualifies if _pfx == "yes" else _no_drift_qualifies)
            or (_pfx == "no" and _no_cheap_qualifies)
        )
        # 2026-10-21 (drift-lane epoch): a drift_fav / cheap_no_settle
        # admission was enforced on the lane's own pair — net_ev >= lane
        # floor — so the downstream stamps must carry that pair too, the
        # same re-veto hazard as the pinned_fav substitution above.
        if _pfx == "yes":
            _lane_admitted_s = (
                _pf_admitted_s
                or _yes_drift_qualifies
                or _yes_late_taker_qualifies
            )
            _lane_floor_s = (
                _dr._pinned_fav_min_ev_cents_at_tte(seconds_to_expiry)
                if _pf_admitted_s
                else (
                    _dl.drift_min_ev_cents()
                    if _yes_drift_qualifies
                    else _dl.late_taker_min_ev_cents()
                )
            )
        else:
            _lane_admitted_s = (
                _pf_admitted_s
                or _no_drift_qualifies
                or _no_cheap_qualifies
                or _no_late_taker_qualifies
            )
            _lane_floor_s = (
                _dr._pinned_fav_min_ev_cents_at_tte(seconds_to_expiry)
                if _pf_admitted_s
                else (
                    _dl.drift_min_ev_cents()
                    if _no_drift_qualifies
                    else (
                        _dl.cheap_no_min_ev_cents()
                        if _no_cheap_qualifies
                        else _dl.late_taker_min_ev_cents()
                    )
                )
            )
        # effective_required_edge is the admission bound downstream re-gates
        # must keep comparing against: slackened iff this side was rescued,
        # else the full post-caution route bound.  The gate-comparison bound
        # (always slack-adjusted) is exposed separately as *_gate_edge.
        # 2026-10-17 (pinned-fav): a lane-admitted side was enforced on the
        # lane's own pair — net_ev >= lane floor — so the downstream stamps
        # must carry that pair.  Stamping the generic bound + EPC-LCB here
        # re-vetoed the exact cohort the lane admitted (observed live
        # 2026-10-17 11:22 UTC: SOL no@93 emitted, daily cap consumed, then
        # the allocator EDGE stage rejected gate_ev=-1.9c against the
        # un-substituted +4.0c route bound).
        if _lane_admitted_s:
            _base_route_req_c = (_bnd if _rescued else _min_e) * 100.0
            _req_c = (
                _midband_rescue_required_edge_c(_base_route_req_c, _lane_floor_s)
                if _midband_lane_admitted_s
                else _lane_floor_s
            )
            _gev_c = float(_bd.net_edge) * 100.0
        else:
            _req_c = (_bnd if _rescued else _min_e) * 100.0
            _gev_c = _eff * 100.0
        indicators[f"{_pfx}_effective_required_edge_cents"] = _req_c
        indicators[f"{_pfx}_route_required_edge_cents"] = _min_e * 100.0
        indicators[f"{_pfx}_effective_gate_edge_cents"] = (
            _req_c if _lane_admitted_s else _bnd * 100.0
        )
        indicators[f"{_pfx}_gate_ev_cents"] = _gev_c
        indicators[f"{_pfx}_true_shortfall_cents"] = max(
            0.0,
            (_req_c if _lane_admitted_s else _bnd * 100.0) - _gev_c,
        )
        # 2026-10-25 (EV-reconciliation): split the two gate verdicts that
        # passed_edge_gate was collapsing — the ordinary formula comparison
        # (net EV vs formula required edge) and the effective comparison the
        # admission actually enforced (gate EV vs the post-substitution
        # bound), plus which bound source was enforced.  Reporting only.
        try:
            _formula_req_c_s = float(
                indicators[f"{_pfx}_formula_required_edge_cents"]
            )
        except (KeyError, TypeError, ValueError):
            _formula_req_c_s = None
        indicators[f"{_pfx}_formula_gate_passed"] = bool(
            _formula_req_c_s is not None
            and float(_bd.net_edge) * 100.0 >= _formula_req_c_s - 1e-9
        )
        indicators[f"{_pfx}_effective_edge_gate_passed"] = bool(
            math.isfinite(_gev_c)
            and _gev_c
            >= indicators[f"{_pfx}_effective_gate_edge_cents"] - 1e-9
        )
        _lane_name_s = None
        if _lane_admitted_s:
            _lane_name_s = (
                "pinned_fav"
                if _pf_admitted_s
                else (
                    "drift_fav"
                    if (
                        (_yes_drift_qualifies if _pfx == "yes" else _no_drift_qualifies)
                    )
                    else (
                        "cheap_no_settle"
                        if (
                            _pfx == "no" and _no_cheap_qualifies
                        )
                        else (
                            "late_taker_ioc"
                            if (
                                (_yes_late_taker_qualifies if _pfx == "yes"
                                 else _no_late_taker_qualifies)
                            )
                            else "cheap_no_settle"
                        )
                    )
                )
            )
        indicators[f"{_pfx}_effective_required_source"] = (
            (
                f"canonical_plus_lane_floor:{_lane_name_s}"
                if _midband_lane_admitted_s
                else f"lane_floor:{_lane_name_s}"
            )
            if _lane_admitted_s
            else ("rescued_route_bound" if _rescued else "route_bound")
        )
        indicators[f"{_pfx}_fee_reserve_cents"] = float(_bd.entry_fee) * 100.0
        indicators[f"{_pfx}_impact_reserve_cents"] = (
            float(_bd.exit_cost_reserve) * 100.0
        )
        indicators[f"{_pfx}_model_uncertainty_reserve_cents"] = (
            float(_bd.model_risk_reserve) * 100.0
        )
        indicators[f"{_pfx}_adverse_selection_reserve_cents"] = (
            float(_bd.adverse_selection_reserve) * 100.0
        )
    indicators["order_route"] = route
    indicators["entry_price_basis"] = entry_price_basis
    if best_side is not None:
        _gb = _yes_edge_eff_bound if best_side == "yes" else _no_edge_eff_bound
        _ge = _yes_eff_edge if best_side == "yes" else _no_eff_edge
        _gbd = yes_breakdown if best_side == "yes" else no_breakdown
        indicators["best_required_edge_cents"] = _gb * 100.0
        indicators["effective_gate_edge_cents"] = _gb * 100.0
        indicators["edge_shortfall_cents"] = max(0.0, (_gb - _ge) * 100.0)
        indicators["true_shortfall_to_active_requirement_cents"] = indicators[
            "edge_shortfall_cents"
        ]
        _sbid, _sask = (
            (yes_bid_cents, yes_ask_cents)
            if best_side == "yes"
            else (no_bid_cents, no_ask_cents)
        )
        indicators["selected_side_best_bid_cents"] = _sbid
        indicators["selected_side_best_ask_cents"] = _sask
        _entry_px_c = float(_gbd.executable_entry_price) * 100.0
        indicators["order_would_cross"] = bool(
            _sask is not None and _entry_px_c >= float(_sask)
        )
        # Which bound owned this side's requirement — deterministic reject
        # attribution (cell override > caution margin > floor clamp > formula)
        # so a threshold reject never needs reverse-engineering.
        _sel_d = _yes_edge_thr if best_side == "yes" else _no_edge_thr
        _min_e_sel = yes_min_edge if best_side == "yes" else no_min_edge
        _best_rescued = (
            _yes_mb_rescued if best_side == "yes" else _no_mb_rescued
        )
        if _best_rescued:
            _bsrc = (
                "empirical_marginal_maker" if _emm_on_route
                else "marginal_band_rescue"
            )
        elif _sel_d.cell_id is not None:
            _bsrc = "threshold_cell"
        elif _sel_d.provisional_cell_id is not None:
            _bsrc = "provisional_cell"
        elif _min_e_sel > float(_sel_d.total) + 1e-9:
            _bsrc = "caution_margin"
        elif _sel_d.clamped_floor:
            _bsrc = "base_floor"
        else:
            _bsrc = "dynamic_formula"
        indicators["edge_gate_bound_source"] = _bsrc
        if _ge < _gb:
            indicators["reject_reason_code"] = (
                "NO_EDGE_BASE_FLOOR"
                if _bsrc == "base_floor"
                else (
                    "NO_EDGE_CAUTION_MARGIN"
                    if _bsrc == "caution_margin"
                    else "NO_EDGE_DYNAMIC_THRESHOLD"
                )
            )

    # 2026-10-14 (veto counterfactual): EPC-cell ownership exempts a side
    # from the raw p_selected cost-basis floor.  When the cell's
    # price-adjusted edge LCB independently clears the effective bound, the
    # settled-history estimator — which already nets realized costs — is the
    # admission basis; re-checking raw p against the reserve stack vetoes the
    # admission with the weaker estimator.  The cost_basis_override cohort
    # forfeited +4.5..+8.3c/tr on every route (n=2,540).  Non-EPC candidates
    # keep the floor (edge clears bound but p fails reserves = thin-edge).
    def _cb_epc_exempt(side: str, bd, bound_s: float, min_p_s: float) -> bool:
        if not indicators.get(f"{side}_epc_applied"):
            return False
        if not (float(bd.p_selected) <= float(min_p_s)):
            return False
        _lcb = float(indicators.get(f"{side}_epc_adj_lcb_cents") or 0.0) / 100.0
        return _lcb >= bound_s

    _yes_cb_epc_exempt = _cb_epc_exempt(
        "yes", yes_breakdown, _yes_edge_eff_bound, yes_min_p
    )
    _no_cb_epc_exempt = _cb_epc_exempt(
        "no", no_breakdown, _no_edge_eff_bound, no_min_p
    )
    if _yes_cb_epc_exempt:
        indicators["cost_basis_epc_overridden_yes"] = True
    if _no_cb_epc_exempt:
        indicators["cost_basis_epc_overridden_no"] = True

    # 2026-11-13 (cost-basis veto audit): the unconditional p_selected <=
    # min_p floor measured net value-destroying on settled counterfactuals —
    # the NO cohort forfeited +6.4c/trade (BTC-NO +17.4c n=34, SOL-NO
    # +7.7c) while XRP-NO stayed toxic (-36c).  Per-(asset,side) evidence
    # release via the shared veto-release store: the floor stands unless
    # the cohort's settled trailing EV proves the veto wrong (n>=20,
    # EV>=+2c — clears the ~1-3c maker-fill adverse-selection haircut).
    # Memoized per side; only invoked on the generic-path branch below —
    # i.e. non-lane side, edge cleared, p_selected <= min_p — which is
    # exactly the veto-eligible cohort the samples must measure.
    _cb_release_cache: Dict[str, bool] = {}
    _cb_release_evaluated: set = set()

    def _cb_evidence_release(side: str) -> bool:
        if side in _cb_release_cache:
            return _cb_release_cache[side]
        if side not in ("yes", "no"):
            return False
        released = False
        try:
            _bd = yes_breakdown if side == "yes" else no_breakdown
            _px = float(_bd.executable_entry_price) * 100.0
            released, _det = _fade_gate.veto_release_check(
                gate="cost_basis",
                asset=asset,
                side=side,
                ticker=ticker,
                px=_px,
                route=route,
            )
            _cb_release_evaluated.add(side)
            indicators[f"cost_basis_release_{side}"] = _det.get("outcome")
            _co = _det.get("cohort") or {}
            indicators[f"cost_basis_release_n_{side}"] = _co.get("n")
            indicators[f"cost_basis_release_ev_c_{side}"] = _co.get("ev_c")
        except Exception:
            released = False
        _cb_release_cache[side] = released
        return released

    def _cb_release_known(side: str) -> bool:
        """Release verdict for telemetry labels — True only when the generic
        path actually evaluated the cohort (never triggers sampling here)."""
        return bool(
            side in _cb_release_evaluated and _cb_release_cache.get(side)
        )

    # 2026-10-15: counter-model directional gate.  A side the model itself
    # scores below 0.5 needs the counter-model premium edge (or clears the
    # hard floor at all); applied on the same effective edge the lane gates
    # consume so EPC/cbp edge adjustments count toward the premium.
    _yes_dir_veto = _counter_model_veto(
        yes_breakdown, _yes_eff_edge, _yes_edge_eff_bound
    )
    _no_dir_veto = _counter_model_veto(
        no_breakdown, _no_eff_edge, _no_edge_eff_bound
    )
    # current_build_provisional-owned sides may opt out of the directional
    # gate under MERID_COUNTER_MODEL_PROV_EXEMPT: the lane is a bounded
    # paid-telemetry probe whose per-cell min-EV (operator-set, possibly
    # negative) is the precise instrument — a hard p floor would dead-zone
    # every pinned-to-strike underdog cell it exists to explore, and its
    # fills are the execution-cost data the streaming calibrator needs for
    # exactly these buckets.  Default OFF: the gate binds every lane unless
    # the operator explicitly authorizes counter-model probing.  The
    # would-be veto reason is preserved under {side}_counter_model_exempt
    # for counterfactual scoring (label-not-veto, same shape as the
    # coinflip exemption).
    for _pfx, _d in (("yes", _yes_edge_thr), ("no", _no_edge_thr)):
        if _d.cell_id is None and _d.provisional_cell_id is not None:
            _dv = _yes_dir_veto if _pfx == "yes" else _no_dir_veto
            if _dv is not None:
                if _counter_model_prov_exempt():
                    indicators[f"{_pfx}_counter_model_exempt"] = _dv
                    if _pfx == "yes":
                        _yes_dir_veto = None
                    else:
                        _no_dir_veto = None
                else:
                    indicators[f"{_pfx}_counter_model_probe_blocked"] = _dv
    # 2026-10-25: cheap_no_settle and drift_fav rescue lanes are designed for
    # underpriced NO on YES-heavy / balanced books (p_no in [0.12, 0.50]).
    # The generic counter-model gate (p < 0.45 floor) would unconditionally
    # veto cheap_no candidates; when the lane's own gate passes, exempt it.
    if _no_cheap_qualifies and _no_dir_veto is not None:
        indicators["no_counter_model_cheap_exempt"] = _no_dir_veto
        _no_dir_veto = None
    if _no_drift_qualifies and _no_dir_veto is not None:
        indicators["no_counter_model_drift_exempt"] = _no_dir_veto
        _no_dir_veto = None
    # 2026-11-08: a lane-admitted reversal scalp is countertrend by
    # construction — its p_selected sits below the counter-model floor for
    # the same reason cheap_no's does.  The measured bounce + lane EV floor
    # is the admission instrument; the would-be veto stays in telemetry.
    if _yes_rev_qualifies and _yes_dir_veto is not None:
        indicators["yes_counter_model_reversal_exempt"] = _yes_dir_veto
        _yes_dir_veto = None
    if _no_rev_qualifies and _no_dir_veto is not None:
        indicators["no_counter_model_reversal_exempt"] = _no_dir_veto
        _no_dir_veto = None
    if _yes_dir_veto is not None:
        indicators["directional_veto_yes"] = _yes_dir_veto
    if _no_dir_veto is not None:
        indicators["directional_veto_no"] = _no_dir_veto

    # 2026-12-07: distinguish banked-sample convergence (in_window: the 60s
    # settlement window has started and CF RTI ticks are realized arithmetic)
    # from forecast-phase pre_window admission (zero banked samples — the
    # claim is the Bachelier forecast itself).  Only genuine convergence may
    # lift the lane-ownership suppressions in the generic qualify path below;
    # a forecast-phase claim must satisfy the same suppression rules as every
    # other candidate.  (2026-12-07 regression: requiring
    # ``_yes_trend_hi_block is None`` here dead-zoned ALL generic YES entries —
    # the block returns the "trend_yes_hi_band" sentinel for every out-of-band
    # price while the lane is armed.)
    _settle_converged = bool(settlement_lane) and not indicators.get(
        "settlement_lane_pre_window"
    )

    # 2026-12-21: Counterfactual cohort scan on n=21,641 settled coin-flip vetoed
    # candidates proved the adequate-edge cohort realized +2.97c/ct (+4.23c at 55-70c).
    # When a candidate clears its dynamic edge threshold and entry price is <= 65c,
    # lift the coin-flip veto so adequate-edge candidates are not vetoed on standard lanes.
    if os.environ.get("MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT", "1").strip().lower() in ("1", "true", "yes"):
        # 2026-12-21: decoupled from the canary probe cap.  The adequate-edge
        # exemption is evidence-backed (n=21,641 settled CF scan) while the
        # canary cap governs the *marginal* probe cohort — widening one must
        # not silently widen the other.  Falls back to the canary var so
        # existing deployments keep their resolved behavior unless the
        # dedicated var is set explicitly.
        _cf_adequate_cap = float(os.environ.get(
            "MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_MAX_PRICE_C",
            os.environ.get("MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C", "65"),
        ))
        # 2026-12-21 bounded-probe gates (verdict report
        # reports/veto_relaxation_verdicts_2026-12-21.md): the positive CF
        # evidence for reopening the 50-65c pocket is asset- and TTE-
        # stratified — BTC/SOL/DOGE and TTE>=300s positive in the long-run
        # scan, ETH/XRP and sub-300s negative.  Both filters default
        # permissive (empty asset set = all assets; floor 0 = no TTE gate)
        # so existing resolved behavior is unchanged unless .env narrows
        # them deliberately.
        _cf_adequate_assets = {
            a.strip().upper()
            for a in os.environ.get(
                "MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_ASSETS", ""
            ).split(",")
            if a.strip()
        }
        _cf_adequate_min_tte = float(os.environ.get(
            "MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_MIN_TTE_S", "0"
        ) or 0)
        _cf_asset_ok = (
            not _cf_adequate_assets
            or str(asset or "").upper() in _cf_adequate_assets
        )
        try:
            _cf_tte_ok = _cf_adequate_min_tte <= 0 or (
                seconds_to_expiry is not None
                and float(seconds_to_expiry) >= _cf_adequate_min_tte
            )
        except (TypeError, ValueError):
            _cf_tte_ok = False
        _cf_probe_ok = _cf_asset_ok and _cf_tte_ok
        if (
            _yes_coinflip_eff is not None
            and _yes_eff_edge is not None
            and _yes_edge_eff_bound is not None
            and _yes_eff_edge >= _yes_edge_eff_bound
            and (yes_price_cents is None or float(yes_price_cents) <= _cf_adequate_cap)
            and _cf_probe_ok
        ):
            _yes_coinflip_eff = None
            indicators["yes_coinflip_adequate_edge_exempt"] = _coinflip_block
        if (
            _no_coinflip_eff is not None
            and _no_eff_edge is not None
            and _no_edge_eff_bound is not None
            and _no_eff_edge >= _no_edge_eff_bound
            and (no_price_cents is None or float(no_price_cents) <= _cf_adequate_cap)
            and _cf_probe_ok
        ):
            _no_coinflip_eff = None
            indicators["no_coinflip_adequate_edge_exempt"] = _coinflip_block

    yes_qualifies = (
        yes_depth_ok
        and _yes_deadzone_block is None
        and _yes_dir_veto is None
        and not tail_guard_violation_yes
        and yes_evidence_ok
        and _yes_throttle_block is None
        and _yes_bookflow_block is None
        and _yes_coinflip_eff is None
        # Trend-side whipsaw guard binds ALL yes-admission paths, including
        # the 91-94c trend_yes_hi window — paying the extreme trend premium
        # in a fresh/extending rally is precisely what this gate exists for.
        and _yes_trendside_block is None
        and (
            # 2026-12-01: momentum countertrend veto extended to the
            # non-countertrend lane paths (pf/trend_hi/drift).  Buying the
            # fade side into confirmed spot momentum is adverse for every
            # lane except reversal_scalp, whose whipsaw-fade IS the thesis —
            # it stays exempt.  The contract-price momentum veto in
            # entry_book_veto remains the universal downstream backstop.
            # 2026-12-14: spike-created pin guard binds the same paths —
            # a reversal-scalp entry fades the move, so its momentum is
            # structurally against the pin and it can never trigger the
            # guard; no exemption needed.
            (_yes_pf_qualifies and _yes_mom_block is None and _yes_spike_pin_block is None and _yes_orbiter_block is None and _yes_lotto_block is None)
            or (_yes_trend_hi_qualifies and _yes_mom_block is None and _yes_spike_pin_block is None and _yes_orbiter_block is None and _yes_lotto_block is None)
            or (_yes_drift_qualifies and _yes_mom_block is None and _yes_spike_pin_block is None and _yes_orbiter_block is None and _yes_lotto_block is None)
            or _yes_rev_qualifies
            or (
                # 2026-11-17 rescue-lane: suppress the normal path only
                # when the owning lane actually qualified the side, not
                # merely because the price is in-band (flag-independent).
                # A pf/hi-band price that fails lane economics can still
                # trade here on pure positive edge; a disabled lane no
                # longer dead-zones its window.  2026-12-07: the bypass is
                # earned by banked-sample convergence only — a forecast-phase
                # pre_window claim does not lift lane-ownership suppression.
                (_settle_converged or not _yes_pf_qualifies)
                and (_settle_converged or not _yes_trend_hi_qualifies)
                and _yes_eff_edge >= _yes_edge_eff_bound
                and (
                    _yes_cbp_neg_floor
                    or _yes_cb_epc_exempt
                    or yes_breakdown.p_selected > yes_min_p
                    or _cb_evidence_release("yes")
                    # 2026-11-22: settlement favored side — lane eff_ev
                    # bound above is the authoritative economics; generic
                    # p_selected understates settlement-distribution p.
                    or (settlement_lane and float(p_yes_raw) >= 0.5)
                )
                and _yes_regime_ok
                and _yes_conv_block is None
                and _yes_ct_lane_block is None
                and _yes_mom_block is None
                and _yes_spike_pin_block is None
                and _yes_orbiter_block is None
                and _yes_lotto_block is None
                and _yes_price_cap_block is None
                # 2026-11-13 (late-edge probe): the probe bar is an extra
                # veto on the normal path for its TTE-floor domain — it
                # only ever restricts, never rescues.
                and _yes_late_block is None
            )
        )
    )
    no_qualifies = (
        no_depth_ok
        and _no_deadzone_block is None
        and _no_dir_veto is None
        and not tail_guard_violation_no
        and no_evidence_ok
        and _no_throttle_block is None
        and _no_bookflow_block is None
        and _no_coinflip_eff is None
        and _no_trendside_block is None
        and (
            # 2026-12-01: momentum countertrend veto extended to the
            # non-countertrend lane paths (pf/drift/cheap); reversal_scalp
            # stays exempt (fade is its thesis).  See YES branch above.
            # 2026-12-14: spike-created pin guard binds the same paths.
            (_no_pf_qualifies and _no_mom_block is None and _no_spike_pin_block is None and _no_orbiter_block is None and _no_lotto_block is None)
            or (_no_drift_qualifies and _no_mom_block is None and _no_spike_pin_block is None and _no_orbiter_block is None and _no_lotto_block is None)
            # cheap_no_settle is deliberately exempt from the generic FLB
            # premium tier: the lane's live band is the state/time-validated
            # 37-39c weak-favorite fade, not the unconditional cheap-tail
            # population the external 30-39c calibration studies describe.
            # Momentum/spike/orbiter state guards still bind it, and its
            # positive net-EV floor remains mandatory.
            or (
                _no_cheap_qualifies
                and _no_mom_block is None
                and _no_spike_pin_block is None
                and _no_orbiter_block is None
                and (_no_lotto_block is None or _cheap_validated_taker_cohort)
            )
            or _no_rev_qualifies
            or (
                # 2026-11-17 rescue-lane: same qualify-keyed suppression
                # as YES (see above) - pf-band NO prices that fail lane
                # economics remain reachable by the normal path on edge.
                # 2026-12-07: bypass earned by banked-sample convergence
                # only; forecast-phase pre_window does not lift it.
                (_settle_converged or not _no_pf_qualifies)
                and _no_eff_edge >= _no_edge_eff_bound
                and (
                    _no_cbp_neg_floor
                    or _no_cb_epc_exempt
                    or no_breakdown.p_selected > no_min_p
                    or _cb_evidence_release("no")
                    # 2026-11-22: settlement favored side (NO-favored).
                    or (settlement_lane and float(p_yes_raw) < 0.5)
                )
                and _no_regime_ok
                and _no_conv_block is None
                and _no_ct_lane_block is None
                and _no_mom_block is None
                and _no_spike_pin_block is None
                and _no_orbiter_block is None
                and _no_lotto_block is None
                and _no_price_cap_block is None
                # 2026-11-13 (late-edge probe): same additive veto as YES.
                and _no_late_block is None
            )
        )
    )

    # Candidate-surface export: per-side executable economics and the first
    # failing condition per side, so a rejected evaluation is auditable from
    # telemetry alone (no side's state is lost when the other side wins or
    # when both fail).
    def _side_block_reason(
        side: str,
        bd: EdgeBreakdown,
        min_edge_s: float,
        min_p_s: float,
        evidence_ok_s: bool,
        tail_violation_s: bool,
        depth_ok_s: bool = True,
        regime_block_s: Optional[str] = None,
        conv_block_s: Optional[str] = None,
        throttle_block_s: Optional[str] = None,
        ct_lane_block_s: Optional[str] = None,
        bookflow_block_s: Optional[str] = None,
        coinflip_block_s: Optional[str] = None,
        price_cap_block_s: Optional[str] = None,
        hi_price_applies_s: bool = False,
        trend_hi_block_s: Optional[str] = None,
        pf_price_applies_s: bool = False,
        pinned_block_s: Optional[str] = None,
        trendside_block_s: Optional[str] = None,
        eff_edge_s: Optional[float] = None,
        cb_epc_exempt_s: bool = False,
        cb_release_s: bool = False,
        dir_veto_s: Optional[str] = None,
        drift_price_applies_s: bool = False,
        drift_block_s: Optional[str] = None,
        cheap_price_applies_s: bool = False,
        cheap_block_s: Optional[str] = None,
        rev_match_s: bool = False,
        rev_block_s: Optional[str] = None,
        late_price_applies_s: bool = False,
        late_block_s: Optional[str] = None,
        settle_favored_s: bool = False,
    ) -> Optional[str]:
        _edge_s = float(eff_edge_s) if eff_edge_s is not None else float(bd.net_edge)
        # 2026-11-08 (reversal-scalp): a matched candidate is owned by the
        # lane's gate — a lane-blocked one reports the lane's specific
        # failure, a disarmed one the disabled label (the near-miss cohort
        # the enable/disable counterfactual measures), and an admitted one
        # skips the generic economics labels (the lane's own EV floor is
        # its bound).  Unlike pinned_fav the lane does not own the price
        # window, so only a MATCH arms this branch.
        _rev_rescued_s = (
            rev_match_s
            and rev_block_s is None
            and _dr.reversal_scalp_enabled()
        )
        if not depth_ok_s:
            return f"insufficient_depth_{side}"
        if tail_violation_s:
            return f"tail_guard_{side}"
        # 92-98c window (either side): the pinned-favorite lane owns the
        # terminal reason before the economics cascade — when armed, its
        # strict gate's specific failure (its own net-EV floor is the
        # honest EV label); when off, the reserved-window label.  Without
        # the lane's p-cap headroom the generic economics read ~-2c on a
        # strong pin, so EV labels here would misreport a structural veto
        # as an economic one.  Checked before the trend_yes_hi window so
        # the armed lane also owns the 92-94c YES overlap.
        if pf_price_applies_s:
            if pinned_block_s:
                return pinned_block_s
            if not _dr.pinned_fav_enabled():
                return "pinned_fav_disabled"
            # Lane gate passed — skip the formula-bound economics labels
            # (the lane's own 2c floor is its bound, not thr.total) and
            # continue to the structural gates below.
        elif rev_match_s and not _rev_rescued_s:
            # Lane-blocked (specific reason) or lane-disarmed near-miss.
            return rev_block_s or "reversal_scalp_disabled"
        elif not _rev_rescued_s:
            # 2026-11-13 (late-edge probe): a probe-domain side below the
            # generic entry floor that failed the lane's own bar owns the
            # terminal label — its specific failure (EV floor, basis, daily
            # cap) is the honest reason the late window stayed closed,
            # checked before the generic economics labels.  A probe pass
            # (block None) falls through to the ordinary labels unchanged.
            if late_price_applies_s and late_block_s is not None:
                return late_block_s
            # 2026-09-30: economics first — a side that never had positive
            # executable EV is an EV rejection, not an evidence-policy block.
            # Evidence only owns the terminal code when the economics cleared.
            # 2026-10-04: a NEGATIVE min_edge means the side lives in a
            # bounded evidence-buying lane — non-positive EV is the domain,
            # not the failure.  The honest labels are edge_below_lane_floor
            # (missed the lane's own bound) and the structural gates; the
            # positive-EV / cost-basis labels only apply on >=0 floors.
            # 2026-10-21 (drift-lane epoch): a below-bound candidate inside
            # an armed rescue lane's window is owned by the lane's own gate,
            # not by the generic EV label — a pass on ANY applicable lane
            # rescues the admission (falls through to the structural gates);
            # when every applicable lane gate fails, the lane's specific
            # reason is the honest label.
            _lane_window_s = drift_price_applies_s or cheap_price_applies_s
            _lane_rescued_s = (
                (drift_price_applies_s and drift_block_s is None)
                or (cheap_price_applies_s and cheap_block_s is None)
            )
            if _lane_window_s and not _lane_rescued_s:
                return drift_block_s or cheap_block_s
            _rescue_lane_floor_c = 0.0
            if _lane_rescued_s:
                _floor_candidates = []
                if drift_price_applies_s and drift_block_s is None:
                    try:
                        _floor_candidates.append(float(_dl.drift_min_ev_cents()))
                    except Exception:
                        pass
                if cheap_price_applies_s and cheap_block_s is None:
                    try:
                        _floor_candidates.append(float(_dl.cheap_no_min_ev_cents()))
                    except Exception:
                        pass
                if _floor_candidates:
                    _rescue_lane_floor_c = max(_floor_candidates)
            _effective_min_edge_s = min_edge_s
            if _lane_rescued_s:
                _effective_min_edge_s = _midband_rescue_required_edge_c(
                    float(min_edge_s) * 100.0,
                    _rescue_lane_floor_c,
                ) / 100.0
            if _effective_min_edge_s >= 0.0 and _edge_s <= 0:
                return f"no_positive_executable_edge_{side}"
            if _edge_s < _effective_min_edge_s:
                return (
                    f"edge_below_lane_floor_{side}"
                    if _effective_min_edge_s < 0.0
                    else f"edge_below_threshold_{side}"
                )
            if (
                _effective_min_edge_s >= 0.0
                and bd.p_selected <= min_p_s
                and not cb_epc_exempt_s
                and not cb_release_s
                and not settle_favored_s
            ):
                return f"cost_basis_{side}"
        # 91-94c YES window: the lane owns the terminal reason — the strict
        # gate's specific failure when armed, or `trend_yes_hi_disabled` when
        # the price sits in the reserved window with the lane off.  Skipped
        # inside the pinned window: pinned_fav owns 92-98c including the
        # 92-94c overlap, so a pinned-gate pass must not relabel.
        if not pf_price_applies_s and hi_price_applies_s:
            if trend_hi_block_s:
                return trend_hi_block_s
            if not _dr.trend_yes_hi_enabled():
                return "trend_yes_hi_disabled"
        # 2026-10-01 (post_drawdown): structural safety gates own the
        # terminal code when the economics cleared — countertrend regime,
        # coin-flip conviction, side-streak suspension, cold-start
        # countertrend lane, and adverse book flow.
        if regime_block_s:
            return regime_block_s
        if trendside_block_s:
            return trendside_block_s
        if conv_block_s:
            return f"{conv_block_s}_{side}"
        if throttle_block_s:
            return throttle_block_s
        if ct_lane_block_s:
            return ct_lane_block_s
        if bookflow_block_s:
            return bookflow_block_s
        if coinflip_block_s:
            return f"{coinflip_block_s}_{side}"
        if price_cap_block_s:
            return price_cap_block_s
        # 2026-10-15: the counter-model veto labels a side that cleared every
        # structural gate — "would have traded but for the directional
        # invariant" — keeping the marginal veto cohort greppable.
        if dir_veto_s:
            return f"{dir_veto_s}_{side}"
        if not evidence_ok_s:
            return (
                yes_evidence_reason if side == "yes" else no_evidence_reason
            ) or f"evidence_{side}"
        return None

    # 2026-11-22 (settlement-lane cost-basis): the favored side's claim is
    # banked-sample settlement arithmetic, not the generic calibrated
    # p_selected — p_yes_raw IS settlement_distribution.p_yes_raw here, and
    # the lane's eff_ev gate (checked above before this cascade reaches
    # cost_basis) already proved the distribution's p covers entry+fee+
    # tail reserve.  p_selected is a shrunk generic estimate that
    # systematically understates the tail conviction (ETH-YES@98 measured
    # p_selected=0.987 vs settlement p~0.995 -> min_p 1.0014, an
    # unsatisfiable floor).  Exempt ONLY the favored side and ONLY after
    # the lane edge bound cleared; the unfavored side and every structural
    # gate below still bind.
    _settle_favored_side = (
        ("yes" if float(p_yes_raw) >= 0.5 else "no") if settlement_lane else None
    )

    indicators.update({
        "yes_bid_cents": yes_bid_cents,
        "yes_ask_cents": yes_ask_cents,
        "no_bid_cents": no_bid_cents,
        "no_ask_cents": no_ask_cents,
        "yes_entry_price_cents": yes_price_cents,
        "no_entry_price_cents": no_price_cents,
        "yes_ev_net_cents": float(yes_breakdown.net_edge) * 100.0,
        "no_ev_net_cents": float(no_breakdown.net_edge) * 100.0,
        "yes_gross_edge_cents": float(yes_breakdown.gross_edge) * 100.0,
        "no_gross_edge_cents": float(no_breakdown.gross_edge) * 100.0,
        "yes_p_selected": float(yes_breakdown.p_selected),
        "no_p_selected": float(no_breakdown.p_selected),
        # 2026-10-24 (Phase-A ledger): full EdgeBreakdown cost components so
        # net_edge = gross - Σcomponents reconciles exactly downstream.
        "yes_entry_fee_cents": float(yes_breakdown.entry_fee) * 100.0,
        "no_entry_fee_cents": float(no_breakdown.entry_fee) * 100.0,
        "yes_exit_cost_reserve_cents": float(yes_breakdown.exit_cost_reserve) * 100.0,
        "no_exit_cost_reserve_cents": float(no_breakdown.exit_cost_reserve) * 100.0,
        "yes_model_risk_reserve_cents": float(yes_breakdown.model_risk_reserve) * 100.0,
        "no_model_risk_reserve_cents": float(no_breakdown.model_risk_reserve) * 100.0,
        "yes_policy_giveback_reserve_cents": float(yes_breakdown.policy_giveback_reserve) * 100.0,
        "no_policy_giveback_reserve_cents": float(no_breakdown.policy_giveback_reserve) * 100.0,
        "yes_impl_shortfall_reserve_cents": float(yes_breakdown.implementation_shortfall_reserve) * 100.0,
        "no_impl_shortfall_reserve_cents": float(no_breakdown.implementation_shortfall_reserve) * 100.0,
        "yes_edge_bias_correction_cents": float(yes_breakdown.edge_bias_correction) * 100.0,
        "no_edge_bias_correction_cents": float(no_breakdown.edge_bias_correction) * 100.0,
        "yes_min_p_selected": float(yes_min_p),
        "no_min_p_selected": float(no_min_p),
        "yes_qualifies": bool(yes_qualifies),
        "no_qualifies": bool(no_qualifies),
        "yes_block": _side_block_reason(
            "yes", yes_breakdown, yes_min_edge, yes_min_p,
            yes_evidence_ok, tail_guard_violation_yes, yes_depth_ok,
            regime_block_s=_yes_regime_block if not _yes_regime_ok else None,
            conv_block_s=_yes_conv_block,
            throttle_block_s=_yes_throttle_block,
            ct_lane_block_s=_yes_ct_lane_block,
            bookflow_block_s=_yes_bookflow_block,
            coinflip_block_s=_yes_coinflip_eff,
            price_cap_block_s=(
                None
                if (_yes_trend_hi_qualifies or _yes_pf_qualifies)
                else _yes_price_cap_block
            ),
            hi_price_applies_s=_yes_hi_price,
            trend_hi_block_s=_yes_trend_hi_block,
            pf_price_applies_s=_yes_pf_price,
            pinned_block_s=_yes_pf_block,
            trendside_block_s=_yes_trendside_block,
            eff_edge_s=_yes_eff_edge,
            cb_epc_exempt_s=_yes_cb_epc_exempt,
            cb_release_s=_cb_release_known("yes"),
            dir_veto_s=_yes_dir_veto,
            drift_price_applies_s=_yes_drift_price,
            drift_block_s=_yes_drift_block,
            rev_match_s=bool(_yes_rev_match),
            rev_block_s=_yes_rev_block,
            late_price_applies_s=_yes_late_price,
            late_block_s=_yes_late_block,
            settle_favored_s=(_settle_favored_side == "yes"),
        ),
        "no_block": _side_block_reason(
            "no", no_breakdown, no_min_edge, no_min_p,
            no_evidence_ok, tail_guard_violation_no, no_depth_ok,
            regime_block_s=_no_regime_block if not _no_regime_ok else None,
            conv_block_s=_no_conv_block,
            throttle_block_s=_no_throttle_block,
            ct_lane_block_s=_no_ct_lane_block,
            bookflow_block_s=_no_bookflow_block,
            coinflip_block_s=_no_coinflip_eff,
            price_cap_block_s=(
                None if _no_pf_qualifies else _no_price_cap_block
            ),
            pf_price_applies_s=_no_pf_price,
            pinned_block_s=_no_pf_block,
            trendside_block_s=_no_trendside_block,
            eff_edge_s=_no_eff_edge,
            cb_epc_exempt_s=_no_cb_epc_exempt,
            cb_release_s=_cb_release_known("no"),
            dir_veto_s=_no_dir_veto,
            drift_price_applies_s=_no_drift_price,
            drift_block_s=_no_drift_block,
            cheap_price_applies_s=_no_cheap_price,
            cheap_block_s=_no_cheap_block,
            rev_match_s=bool(_no_rev_match),
            rev_block_s=_no_rev_block,
            late_price_applies_s=_no_late_price,
            late_block_s=_no_late_block,
            settle_favored_s=(_settle_favored_side == "no"),
        ),
    })

    # ── Three-axis admission verdicts (2026-10-09 evidence audit) ────────
    # Economics (positive net EV at the executable price), evidence (cohort
    # support for that estimate), and exploration (explicit bounded-lane
    # authorization) are reported as independent axes so a bounded
    # negative-floor admit can never masquerade as a profitable production
    # admit in telemetry.  Verdicts classify the *cohort admission*; which
    # structural gate additionally binds this candidate stays in
    # ``{side}_block``.
    _side_verdicts: Dict[str, Dict[str, Any]] = {}
    for _vs, _vbd, _vminp, _veff, _vbound, _vneg in (
        (
            "yes", yes_breakdown, yes_min_p, _yes_eff_edge,
            _yes_edge_eff_bound, _yes_cbp_neg_floor,
        ),
        (
            "no", no_breakdown, no_min_p, _no_eff_edge,
            _no_edge_eff_bound, _no_cbp_neg_floor,
        ),
    ):
        _side_verdicts[_vs] = _assemble_side_verdict(
            side=_vs,
            p_selected=(
                float(_vbd.p_selected) if _vbd is not None else None
            ),
            min_p_selected=float(_vminp) if _vminp is not None else None,
            eff_edge_cents=(
                float(_veff) * 100.0 if _veff is not None else None
            ),
            eff_bound_cents=(
                float(_vbound) * 100.0 if _vbound is not None else None
            ),
            cbp_neg_floor=bool(_vneg),
            evidence_detail=indicators.get(f"evidence_{_vs}"),
            admission_owner=indicators.get(f"{_vs}_admission_owner"),
            admission_decision=indicators.get(f"{_vs}_admission_decision"),
            admission_reason=indicators.get(f"{_vs}_admission_reason"),
            gross_edge_cents=(
                float(_vbd.gross_edge) * 100.0 if _vbd is not None else None
            ),
            net_edge_cents=(
                float(_vbd.net_edge) * 100.0 if _vbd is not None else None
            ),
            model_risk_reserve_cents=(
                float(_vbd.model_risk_reserve) * 100.0
                if _vbd is not None
                else None
            ),
            exit_cost_reserve_cents=(
                float(_vbd.exit_cost_reserve) * 100.0
                if _vbd is not None
                else None
            ),
            adverse_selection_reserve_cents=(
                float(_vbd.adverse_selection_reserve) * 100.0
                if _vbd is not None
                else None
            ),
            entry_fee_cents=(
                float(_vbd.entry_fee) * 100.0 if _vbd is not None else None
            ),
        )
    indicators["side_verdicts"] = _side_verdicts
    for _vs, _vv in _side_verdicts.items():
        indicators[f"{_vs}_admission_verdict"] = _vv["admission_verdict"]
        indicators[f"{_vs}_economics_verdict"] = _vv["economics_verdict"]
        indicators[f"{_vs}_evidence_verdict"] = _vv["evidence_verdict"]
        indicators[f"{_vs}_exploration_verdict"] = _vv["exploration_verdict"]

    # ── 75c entry-cap shadow evaluation (2026-10-09) ─────────────────────
    # When the fixed selected-side cap is *a* blocker, evaluate every other
    # gate as though it did not exist and record the complete verdict set.
    # Observational only — the cap still owns its rejections; this tells us
    # how many cap-blocked candidates pass everything else, banded by price,
    # without submitting anything.
    def _cap_band_lbl(px: Optional[float]) -> Optional[str]:
        if px is None:
            return None
        for _lo, _hi in ((75.0, 80.0), (80.0, 85.0), (85.0, 90.0), (90.0, 95.0)):
            if _lo < px <= _hi:
                return f"{int(_lo)}-{int(_hi)}c"
        return "95c+" if px > 95.0 else "<=75c"

    def _cap_shadow_side(side: str) -> Dict[str, Any]:
        """Verdict of every gate EXCEPT the fixed entry-price cap."""
        if side == "yes":
            fails = {
                "depth": not yes_depth_ok,
                "tail_guard": bool(tail_guard_violation_yes),
                "evidence": not yes_evidence_ok,
                "throttle": _yes_throttle_block is not None,
                "bookflow": _yes_bookflow_block is not None,
                "coinflip": _yes_coinflip_eff is not None,
                "edge": not (_yes_eff_edge >= _yes_edge_eff_bound),
                "cost_basis": not (
                    _yes_cbp_neg_floor
                    or _yes_cb_epc_exempt
                    or float(yes_breakdown.p_selected) > yes_min_p
                ),
                "regime": not _yes_regime_ok,
                "conviction": _yes_conv_block is not None,
                "countertrend_lane": _yes_ct_lane_block is not None,
            }
            qualified = bool(_yes_trend_hi_qualifies) or (
                not _yes_hi_price and not any(fails.values())
            )
            px = yes_price_cents
            bd = yes_breakdown
            eff_edge = _yes_eff_edge
            eff_bound = _yes_edge_eff_bound
            min_p_s = yes_min_p
            depth = yes_depth_cc
        else:
            fails = {
                "depth": not no_depth_ok,
                "tail_guard": bool(tail_guard_violation_no),
                "evidence": not no_evidence_ok,
                "throttle": _no_throttle_block is not None,
                "bookflow": _no_bookflow_block is not None,
                "coinflip": _no_coinflip_eff is not None,
                "edge": not (_no_eff_edge >= _no_edge_eff_bound),
                "cost_basis": not (
                    _no_cbp_neg_floor
                    or _no_cb_epc_exempt
                    or float(no_breakdown.p_selected) > no_min_p
                ),
                "regime": not _no_regime_ok,
                "conviction": _no_conv_block is not None,
                "countertrend_lane": _no_ct_lane_block is not None,
            }
            qualified = not any(fails.values())
            px = no_price_cents
            bd = no_breakdown
            eff_edge = _no_eff_edge
            eff_bound = _no_edge_eff_bound
            min_p_s = no_min_p
            depth = no_depth_cc
        _verdict = _side_verdicts.get(side) or {}
        return {
            "entry_price_cents": float(px) if px is not None else None,
            "price_band": _cap_band_lbl(float(px) if px is not None else None),
            "qualified_ex_cap": bool(qualified),
            # qualified_ex_cap merely says every non-cap gate passed — on a
            # negative-floor lane that means "exploration authorized", NOT
            # profitable.  The verdict axes carry the honest classification.
            "admission_verdict": _verdict.get("admission_verdict"),
            "economics_verdict": _verdict.get("economics_verdict"),
            "evidence_verdict": _verdict.get("evidence_verdict"),
            "exploration_verdict": _verdict.get("exploration_verdict"),
            "central_net_ev_cents": _verdict.get("central_net_ev_cents"),
            "conservative_net_ev_cents": _verdict.get(
                "conservative_net_ev_cents"
            ),
            "negative_floor_lane": _verdict.get("negative_floor_lane"),
            "other_failures": sorted(k for k, v in fails.items() if v),
            "p_selected": float(bd.p_selected),
            "eff_net_ev_cents": eff_edge * 100.0,
            "gate_edge_bound_cents": eff_bound * 100.0,
            "min_p_selected": float(min_p_s),
            "depth_cc": float(depth),
        }

    _yes_cap_blocked = _yes_price_cap_block is not None and not yes_qualifies
    _no_cap_blocked = _no_price_cap_block is not None and not no_qualifies
    if _yes_cap_blocked or _no_cap_blocked:
        _cap_shadow: Dict[str, Any] = {
            "cap_cents": _dr.moneyness_max_entry_price_cents(),
            "route": route,
            "tte_s": float(seconds_to_expiry) if seconds_to_expiry is not None else None,
        }
        if _yes_cap_blocked:
            _cap_shadow["yes"] = _cap_shadow_side("yes")
        if _no_cap_blocked:
            _cap_shadow["no"] = _cap_shadow_side("no")
        indicators["cap_shadow"] = _cap_shadow
        for _s in ("yes", "no"):
            _sv = _cap_shadow.get(_s)
            if _sv is not None:
                logger.info(
                    "[CAP-SHADOW] asset=%s ticker=%s side=%s route=%s px=%.0fc "
                    "band=%s qualified_ex_cap=%s other_failures=%s "
                    "p_sel=%.3f eff_ev=%.1fc bound=%.1fc tte=%.0fs",
                    asset, ticker, _s, route,
                    _sv["entry_price_cents"] or -1.0,
                    _sv["price_band"], _sv["qualified_ex_cap"],
                    _sv["other_failures"], _sv["p_selected"],
                    _sv["eff_net_ev_cents"], _sv["gate_edge_bound_cents"],
                    _cap_shadow["tte_s"] or -1.0,
                )

    # 2026-10-05 (top-edge IOC canary): a side that failed ONLY the edge
    # bound — every structural gate passed, the executable quote is the
    # WS-verified canonical book — may still be selected at the reduced
    # canary floor.  Since the 2026-12-22 containment amendment these
    # selections default to shadow measurement: the grid records the
    # lane-suppression event and clears the selection before router dispatch
    # unless MERID_CANARY_SHADOW_MODE is explicitly disabled.
    # ``net_edge > 0`` is preserved via the p_selected > cost-basis leg.
    _canary_side: Optional[str] = None
    _canary_edge = 0.0
    # 2026-10-05: the canary accepts either attested quote owner — a
    # REST-owned effective quote is already a verified exchange snapshot,
    # and the router re-verifies a fresh REST pull at submit time for any
    # intent (the relaxed ws_resync fallback).  Requiring WS ownership here
    # starved the lane every time books cycled DEGRADED.
    # Same change: the lane also runs on the maker route — most marginal
    # positive edges only exist at maker fees, so a taker-only canary
    # starved whenever the ~1.75c fee delta pushed a +EV signal below the
    # floor.  canary_maker rests post-only at the bounded 1-contract size.
    _canary_route_lane = {"taker": "canary_taker", "maker": "canary_maker"}.get(route)
    _canary_pristine = (
        MERID_CANARY_LANE_ENABLED
        and _canary_route_lane is not None
        and indicators.get("quote_owner") in (
            "WS_FRESH_VERIFIED",
            "REST_VERIFIED_DEGRADED",
        )
    )
    # Only the best-side edge is canary-eligible — the lane exists for the
    # top-ranked candidate, and the dual-side assertion below requires
    # selected_outcome == best_side.
    if (
        _canary_pristine
        and not yes_qualifies
        and not no_qualifies
        and best_side is not None
    ):
        _cs = best_side
        _ce = _yes_eff_edge if _cs == "yes" else _no_eff_edge
        _cb = _yes_edge_eff_bound if _cs == "yes" else _no_edge_eff_bound
        # 2026-12-21/22 (amended containment): the canary measurement probe
        # spans the full 1-99c evaluation range — no price-floor pre-filter —
        # but real-money dispatch is shadow-suppressed downstream by default.
        # The sub-floor skip added 2026-12-20 assumed the downstream
        # held-price floor would veto every sub-30c admission anyway; the
        # floor is lane-exempt for canary lanes (see the held-floor veto), so
        # marginal-edge candidates at any price still evaluate here.  That
        # evaluation is now primarily counterfactual measurement: the audit
        # spine plus settlement outcomes measure the cohort without paying
        # tuition for marginal edge that latency and adverse selection can
        # erase.  Evidence-backed structural vetoes still bind below; the
        # edge window, pristine-quote requirement, per-window dedupe, and
        # daily cap are unchanged.
        _centry_px_c = _dollar_price_to_decimal_cents(
            yes_breakdown.executable_entry_price
            if _cs == "yes" else no_breakdown.executable_entry_price
        )
        if (
            _cb >= 0.0
            and MERID_CANARY_MIN_EDGE <= _ce < _cb
        ):
            if _cs == "yes":
                # 2026-12-20: canary gate weeding — the lane exists to measure
                # marginal cohorts where evidence is missing. Requiring evidence
                # before admission is circular and starves the lane. Core safety
                # gates (depth, direction, tail, coinflip, cost-basis) are kept;
                # measurement-redundant gates (evidence, conviction, throttle,
                # ct_lane, bookflow, price_cap) are bypassed for canary.
                # 2026-12-22 containment amendment: regime, momentum, spike-pin,
                # strike-orbiter, and cheap-longshot are independent structural
                # adverse-selection guards rather than measurement metadata, so
                # they are core canary gates too.  This matters only as defense
                # in depth while shadow mode normally prevents dispatch.
                # 2026-12-20 (cost-basis dedup): the cost-basis floor is
                # algebraically identical to positive net edge within the same
                # cost context (min_p = price + the exact reserve stack that
                # net_edge subtracts; the gate's own docstring states the
                # equivalence).  It failed 1136/1359 marginal-cohort decisions
                # in the first post-weeding hour because it re-charges the raw
                # cost stack against p_selected while the lane admits on
                # effective edge — a second inconsistent edge check, not a
                # safety gate.  The canary window itself enforces positive
                # edge (MERID_CANARY_MIN_EDGE floor); core gates are now the
                # genuinely independent safety checks only.
                # 2026-12-20 (counter-model dedup): _yes_dir_veto demands
                # eff_edge >= max(eff_bound, premium) for any p<0.5 side —
                # but canary candidates are below eff_bound by construction,
                # so the veto is mathematically guaranteed to fire on the
                # entire marginal underdog cohort the lane exists to measure
                # (including the real-money-positive 20-25c YES cell, +4.09c
                # n=46 — every one of those fills was an underdog pick the
                # veto would have blocked).  The anti-directional HARD floor
                # (p<0.10) still binds downstream for all lanes.
                # 2026-12-21: tuition-capped coin-flip exemption, lane-
                # scoped by construction — this variable is consumed only
                # by the canary core-gates expression; the generic path's
                # ``_yes_coinflip_eff`` enforcement is untouched.  See the
                # module constants for the rationale.
                _yes_coinflip_canary = _yes_coinflip_eff
                if (
                    _yes_coinflip_eff is not None
                    and MERID_CANARY_COINFLIP_EXEMPT
                    and yes_price_cents is not None
                    and float(yes_price_cents) < MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C
                ):
                    indicators["yes_coinflip_canary_exempt"] = _yes_coinflip_eff
                    _yes_coinflip_canary = None
                _core_gates_ok = (
                    yes_depth_ok
                    and not tail_guard_violation_yes
                    and _yes_coinflip_canary is None
                    and not _yes_hi_price
                    and _yes_regime_ok
                    and _yes_mom_block is None
                    and _yes_spike_pin_block is None
                    and _yes_orbiter_block is None
                    and _yes_lotto_block is None
                )
                _measurement_gates_ok = (
                    yes_evidence_ok
                    and _yes_regime_ok
                    and _yes_conv_block is None
                    and _yes_throttle_block is None
                    and _yes_ct_lane_block is None
                    and _yes_bookflow_block is None
                    and _yes_price_cap_block is None
                )
                # Canary admits when core gates pass; measurement gates are
                # preferred but not required (the lane generates that evidence).
                _gates_ok = _core_gates_ok
                if not _measurement_gates_ok and _core_gates_ok:
                    indicators["canary_measurement_gates_bypassed"] = True
            else:
                # 2026-12-21: same tuition-capped exemption as the yes side —
                # lane-scoped by construction (see module constants).
                _no_coinflip_canary = _no_coinflip_eff
                if (
                    _no_coinflip_eff is not None
                    and MERID_CANARY_COINFLIP_EXEMPT
                    and no_price_cents is not None
                    and float(no_price_cents) < MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C
                ):
                    indicators["no_coinflip_canary_exempt"] = _no_coinflip_eff
                    _no_coinflip_canary = None
                _core_gates_ok = (
                    no_depth_ok
                    and not tail_guard_violation_no
                    and _no_coinflip_canary is None
                    and _no_regime_ok
                    and _no_mom_block is None
                    and _no_spike_pin_block is None
                    and _no_orbiter_block is None
                    and _no_lotto_block is None
                )
                _measurement_gates_ok = (
                    no_evidence_ok
                    and _no_regime_ok
                    and _no_conv_block is None
                    and _no_throttle_block is None
                    and _no_ct_lane_block is None
                    and _no_bookflow_block is None
                    and _no_price_cap_block is None
                )
                _gates_ok = _core_gates_ok
                if not _measurement_gates_ok and _core_gates_ok:
                    indicators["canary_measurement_gates_bypassed"] = True
            if _gates_ok:
                _canary_side = _cs
                _canary_edge = _ce
            else:
                _gate_fails = [
                    n for n, ok in (
                        ("depth", yes_depth_ok if _cs == "yes" else no_depth_ok),
                        ("tail", not tail_guard_violation_yes if _cs == "yes" else not tail_guard_violation_no),
                        ("evidence", yes_evidence_ok if _cs == "yes" else no_evidence_ok),
                        ("regime", _yes_regime_ok if _cs == "yes" else _no_regime_ok),
                        ("conviction", _yes_conv_block is None if _cs == "yes" else _no_conv_block is None),
                        ("throttle", _yes_throttle_block is None if _cs == "yes" else _no_throttle_block is None),
                        ("ct_lane", _yes_ct_lane_block is None if _cs == "yes" else _no_ct_lane_block is None),
                        ("bookflow", _yes_bookflow_block is None if _cs == "yes" else _no_bookflow_block is None),
                        ("momentum", _yes_mom_block is None if _cs == "yes" else _no_mom_block is None),
                        ("spike_pin", _yes_spike_pin_block is None if _cs == "yes" else _no_spike_pin_block is None),
                        ("orbiter", _yes_orbiter_block is None if _cs == "yes" else _no_orbiter_block is None),
                        ("lotto", _yes_lotto_block is None if _cs == "yes" else _no_lotto_block is None),
                        ("moneyness", (_yes_coinflip_eff if _cs == "yes" else _no_coinflip_eff) is None),
                        ("price_cap", _yes_price_cap_block is None if _cs == "yes" else _no_price_cap_block is None),
                        ("hi_price", not _yes_hi_price if _cs == "yes" else True),
                        ("cost_basis", (
                            (_yes_cbp_neg_floor or yes_breakdown.p_selected > yes_min_p)
                            if _cs == "yes" else
                            (_no_cbp_neg_floor or no_breakdown.p_selected > no_min_p)
                        )),
                    ) if not ok
                ]
                indicators["canary_taker_blocked"] = {
                    "side": _cs,
                    "gate_ev_cents": _ce * 100.0,
                    "failed_gates": _gate_fails,
                    "quote_owner": indicators.get("quote_owner"),
                }
        if _canary_side is not None:
            indicators["canary_taker"] = {
                # The record key predates the maker-route canary; the lane
                # name inside disambiguates canary_taker vs canary_maker.
                "lane": _canary_route_lane,
                "side": _canary_side,
                "gate_ev_cents": _canary_edge * 100.0,
                "full_bound_cents": (
                    _yes_edge_eff_bound if _canary_side == "yes"
                    else _no_edge_eff_bound
                ) * 100.0,
                "canary_floor_cents": MERID_CANARY_MIN_EDGE * 100.0,
                "quote_owner": indicators.get("quote_owner"),
            }
    elif (
        # Edge in the canary window but the quote isn't WS-verified — stamp
        # the blocker so the lane's starvation is measurable, not silent.
        MERID_CANARY_LANE_ENABLED
        and _canary_route_lane is not None
        and not yes_qualifies
        and not no_qualifies
        and best_side is not None
    ):
        _ce2 = _yes_eff_edge if best_side == "yes" else _no_eff_edge
        _cb2 = (
            _yes_edge_eff_bound if best_side == "yes"
            else _no_edge_eff_bound
        )
        if _cb2 >= 0.0 and MERID_CANARY_MIN_EDGE <= _ce2 < _cb2:
            indicators["canary_taker_blocked"] = {
                "side": best_side,
                "gate_ev_cents": _ce2 * 100.0,
                "failed_gates": ["quote_not_verified"],
                "quote_owner": indicators.get("quote_owner"),
                "degraded": bool(indicators.get("quote_degraded_mode")),
            }

    if yes_qualifies and no_qualifies:
        # This should not happen because of duality, but handle explicitly.
        if yes_breakdown.net_edge >= no_breakdown.net_edge:
            selected_outcome = "yes"
            edge_breakdown = yes_breakdown
        else:
            selected_outcome = "no"
            edge_breakdown = no_breakdown
    elif yes_qualifies:
        selected_outcome = "yes"
        edge_breakdown = yes_breakdown
    elif no_qualifies:
        selected_outcome = "no"
        edge_breakdown = no_breakdown
    elif _canary_side is not None:
        selected_outcome = _canary_side
        edge_breakdown = (
            yes_breakdown if _canary_side == "yes" else no_breakdown
        )
        indicators["decision_lane"] = _canary_route_lane
        # 2026-12-20: entry_lane must be stamped alongside decision_lane —
        # the bounded-domain tail-LCB gate and the canonical-range check
        # resolve lane ownership through entry_lane, and the canary lane
        # was invisible to them without it (the tail-LCB gate then applied
        # the generic double-charge + formula-floor path guaranteed to
        # kill every marginal admission).
        indicators["entry_lane"] = _canary_route_lane
        # 2026-10-06: a canary admission is enforced against the lane's own
        # floor, not the route bound it under-cleared.  Restamp the admission
        # bound so the allocator's lane-bound re-check and the loop's
        # executable-cost re-gate compare against the floor the candidate was
        # actually admitted under.  Without this the stamp stayed at the
        # post-caution route bound and every canary selection was guaranteed
        # to die downstream as EXPECTED_VALUE_BELOW_MINIMUM — a dead lane
        # that still emitted selected=1 telemetry.  The superseded route
        # bound remains recorded under indicators[f"canary_*"]["full_bound_cents"]
        # and the gate-verdict columns still show the enforced-route verdict.
        indicators[f"{_canary_side}_effective_required_edge_cents"] = (
            MERID_CANARY_MIN_EDGE * 100.0
        )
        # 2026-12-21: the source stamp is required for the floor to actually
        # propagate — the generic lane-floor propagation at decision build
        # (``_eff_src_mre.startswith("lane_floor:")``) keys on it, and
        # without it ``selected_threshold`` stays at the full dynamic
        # threshold the candidate under-cleared BY CONSTRUCTION.  The
        # intent then carries that threshold into the router's signal-
        # validation gate, which rejects every marginal canary order as
        # edge_pct_too_low — confirmed live minutes after the full-range
        # widening deploy: ETH YES@90c canary IOC rejected at
        # edge_pct=0.0072 against the ~2-3c formula floor.  Deep-tail
        # fills survived pre-fix only because the deep-band threshold
        # (~0.3-0.75c) is coincidentally smaller than typical canary edge.
        indicators[f"{_canary_side}_effective_required_source"] = (
            f"lane_floor:{_canary_route_lane}"
        )
    else:
        # No side qualifies.  Determine the most informative rejection reason.
        if best_side is None:
            no_trade_reason = "directional_tie"
        else:
            _best_dz = (
                _yes_deadzone_block if best_side == "yes" else _no_deadzone_block
            )
            best_threshold = yes_min_edge if best_side == "yes" else no_min_edge
            best_min_p = yes_min_p if best_side == "yes" else no_min_p
            best_evidence_ok = yes_evidence_ok if best_side == "yes" else no_evidence_ok
            # 2026-10-05: label with the same quantities the qualification gate
            # compared (EPC-adjusted edge vs post-slack bound).  The raw
            # reserve-stacked net edge mislabeled EPC-cleared sides (gate EV
            # +4.8c) as no_positive_executable_edge, hiding the real blocker.
            _best_gate_ev = _yes_eff_edge if best_side == "yes" else _no_eff_edge
            _best_gate_bound = (
                _yes_edge_eff_bound if best_side == "yes" else _no_edge_eff_bound
            )
            _cb_p = (
                yes_breakdown.p_selected if best_side == "yes" else no_breakdown.p_selected
            )
            _lane_admitted_best = (
                (_yes_drift_qualifies or _yes_pf_qualifies) if best_side == "yes"
                else (_no_drift_qualifies or _no_cheap_qualifies or _no_pf_qualifies)
            )
            _cb_epc_overrides = (
                best_threshold >= 0
                and _cb_p <= best_min_p
                and (
                    (_yes_cb_epc_exempt if best_side == "yes" else _no_cb_epc_exempt)
                    or _lane_admitted_best
                )
            )
            if _cb_epc_overrides and _lane_admitted_best:
                indicators[f"cost_basis_lane_overridden_{best_side}"] = True
            if _best_dz is not None:
                no_trade_reason = _best_dz
            elif _best_gate_ev <= 0 and best_threshold >= 0:
                # 2026-09-30: both legs uneconomic is an EV rejection, not an
                # evidence-policy veto.  Label it honestly so the funnel can
                # separate "no edge right now" from "historically censored".
                # 2026-10-04: a negative floor means the lane admits
                # non-positive EV — the EV-zero label would mask whichever
                # structural gate or lane floor actually vetoed.
                no_trade_reason = "no_positive_executable_edge"
            elif _best_gate_ev < _best_gate_bound:
                if best_threshold < 0:
                    no_trade_reason = f"{best_side}_edge_below_lane_floor"
                elif best_side == "yes":
                    no_trade_reason = "yes_edge_below_threshold"
                else:
                    no_trade_reason = "no_edge_below_threshold"
            elif not (yes_depth_ok if best_side == "yes" else no_depth_ok):
                # Edge and evidence cleared but the held side's book cannot
                # absorb a contract — label it a liquidity rejection.
                no_trade_reason = f"insufficient_depth_{best_side}"
            elif (
                tail_guard_violation_yes
                if best_side == "yes"
                else tail_guard_violation_no
            ):
                # 2026-10-16: mirrors _side_block_reason's ordering — the
                # held-side tail-calibration veto owns the rejection.  Was
                # previously unnamed and surfaced as no_qualifying_side.
                no_trade_reason = f"tail_guard_{best_side}"
            elif (
                best_threshold >= 0
                and _cb_p <= best_min_p
                and not _cb_epc_overrides
                and not _cb_evidence_release(best_side)
            ):
                # p_selected does not clear the side-aware positive-EV floor
                # (entry + all-in cost reserve).  Checked before the
                # structural safety gates to match _side_block_reason's
                # ordering — a below-floor price is the deeper rejection.
                # 2026-11-13: evidence-proven cohorts release (veto_release_check).
                no_trade_reason = f"cost_basis_override_{best_side}"
                indicators[f"cost_basis_override_{best_side}_p"] = _cb_p
                indicators[f"cost_basis_override_{best_side}_floor"] = best_min_p
            elif (
                # Under counter-regime *penalty* mode a cleared side is not a
                # regime rejection — report the effective block only.
                (_yes_regime_block if best_side == "yes" and not _yes_regime_ok
                 else _no_regime_block if best_side == "no" and not _no_regime_ok
                 else None)
                if best_side is not None else None
            ) or (
                _yes_trendside_block
                if best_side == "yes"
                else _no_trendside_block
            ) or (
                _yes_conv_block if best_side == "yes" else _no_conv_block
            ) or (
                _yes_throttle_block if best_side == "yes" else _no_throttle_block
            ) or (
                _yes_ct_lane_block if best_side == "yes" else _no_ct_lane_block
            ) or (
                _yes_bookflow_block if best_side == "yes" else _no_bookflow_block
            ) or (
                (_yes_coinflip_eff if best_side == "yes" else _no_coinflip_eff)
                if best_side is not None else None
            ) or (
                _yes_price_cap_block
                if best_side == "yes" and not _yes_trend_hi_qualifies
                else _no_price_cap_block if best_side == "no" else None
            ) or (
                # 2026-12-19: the momentum/spike-pin/orbiter/lotto guards and
                # the late-window probe bar bind every non-reversal qualify
                # path (see yes_qualifies/no_qualifies) but were never
                # registered in this cascade — a side they uniquely vetoed
                # fell through to the "unreachable" no_qualifying_side
                # catch-all (measured: 154 deaths in 6h, 95% with a
                # framework-clean side), hiding the guards' true suppression
                # rates from the audit funnel.
                _yes_mom_block if best_side == "yes" else _no_mom_block
            ) or (
                _yes_spike_pin_block if best_side == "yes" else _no_spike_pin_block
            ) or (
                _yes_orbiter_block if best_side == "yes" else _no_orbiter_block
            ) or (
                _yes_lotto_block if best_side == "yes" else _no_lotto_block
            ) or (
                _yes_late_block if best_side == "yes" else _no_late_block
            ) or (
                best_side == "yes" and _yes_lane_terminal
            ):
                # 2026-10-01: edge cleared the floor but a structural safety
                # gate owns the rejection — report the gate, not evidence.
                _eff_regime_yes = _yes_regime_block if not _yes_regime_ok else None
                _eff_regime_no = _no_regime_block if not _no_regime_ok else None
                # 2026-10-16: ``*_trendside_block`` joins the cascade —
                # _side_block_reason already names it after regime, but the
                # terminal tuple dropped it, so whipsaw-guard vetoes surfaced
                # as the no_qualifying_side catch-all and hid the guard's
                # true suppression rate from the audit funnel.
                # 2026-11-08 (reversal-scalp): a matched-but-blocked/disarmed
                # lane candidate owns its lane reason, not the countertrend
                # veto it exists to bypass; a lane-ADMITTED side that still
                # fails an integrity gate skips the exempted vetoes entirely
                # so the honest failure (evidence/depth/tail) surfaces.
                _rev_yes_reason = (
                    (_yes_rev_block or "reversal_scalp_disabled")
                    if (_yes_rev_match and not _yes_rev_qualifies) else None
                )
                _rev_no_reason = (
                    (_no_rev_block or "reversal_scalp_disabled")
                    if (_no_rev_match and not _no_rev_qualifies) else None
                )
                _gate_blocks = (
                    (
                        _rev_yes_reason,
                        _eff_regime_yes if not _yes_rev_qualifies else None,
                        _yes_trendside_block,
                        _yes_conv_block if not _yes_rev_qualifies else None,
                        _yes_throttle_block,
                        _yes_ct_lane_block if not _yes_rev_qualifies else None,
                        _yes_bookflow_block,
                        _yes_coinflip_eff,
                        _yes_mom_block,
                        _yes_spike_pin_block,
                        _yes_orbiter_block,
                        _yes_lotto_block,
                        _yes_late_block,
                        None if (_yes_trend_hi_qualifies or _yes_rev_qualifies) else _yes_price_cap_block,
                        _yes_lane_terminal,
                    )
                    if best_side == "yes"
                    else (
                        _rev_no_reason,
                        _eff_regime_no if not _no_rev_qualifies else None,
                        _no_trendside_block,
                        _no_conv_block if not _no_rev_qualifies else None,
                        _no_throttle_block,
                        _no_ct_lane_block if not _no_rev_qualifies else None,
                        _no_bookflow_block,
                        _no_coinflip_eff,
                        _no_mom_block,
                        _no_spike_pin_block,
                        _no_orbiter_block,
                        _no_lotto_block,
                        _no_late_block,
                        None if _no_rev_qualifies else _no_price_cap_block,
                        None,
                    )
                )
                _first_gate = next((b for b in _gate_blocks if b), None)
                no_trade_reason = (
                    f"{_first_gate}_{best_side}"
                    if _first_gate in ("low_conviction", "moneyness_coin_flip")
                    else _first_gate
                )
            elif (
                # 2026-10-15: the economic argmax picked the model's underdog
                # side and it failed the counter-model premium.  Ordered after
                # the structural safety gates so `counter_model_*` labels only
                # candidates that would otherwise have traded — the marginal
                # veto cohort for the counterfactual join.
                _yes_dir_veto if best_side == "yes" else _no_dir_veto
            ) is not None:
                _dir_v = _yes_dir_veto if best_side == "yes" else _no_dir_veto
                no_trade_reason = f"{_dir_v}_{best_side}"
            elif not best_evidence_ok:
                # The observed win-rate evidence at this held-side price does
                # not clear price + fee + margin: the cell is unprofitable for
                # our signal population regardless of what the model claims.
                # Prefer the specific reason (live-rolling vs static-artifact).
                no_trade_reason = (
                    yes_evidence_reason if best_side == "yes" else no_evidence_reason
                ) or f"calibration_evidence_{best_side}"
            else:
                # Edge cleared, depth is fine, p clears the cost floor, no
                # structural gate fired, evidence passed — yet the side did
                # not qualify.  Defensive catch-all; should be unreachable.
                no_trade_reason = "no_qualifying_side"

            # Counterfactual logging: record the rejected candidate so a
            # post-settlement join can classify saved/missed/flat per bucket.
            _rej_bd = yes_breakdown if best_side == "yes" else no_breakdown
            log_rejected_candidate(
                reason=no_trade_reason,
                run_id=run_id,
                decision_id=decision_id,
                asset=asset,
                ticker=ticker,
                side=best_side,
                model_p_selected=float(_rej_bd.p_selected),
                held_price_cents=float(_rej_bd.executable_entry_price) * 100.0,
                gross_edge=float(_rej_bd.gross_edge),
                net_edge=float(_rej_bd.net_edge),
                edge_threshold=float(best_threshold),
                min_p_selected=float(best_min_p),
                tte_seconds=float(seconds_to_expiry),
                spot_price=float(spot_price),
                strike_price=float(strike_price),
                fee_cents=float(fee) * 100.0,
                route=route,
                depth_for_quantity_cc=float(
                    yes_depth_cc if best_side == "yes" else no_depth_cc
                ),
                risk_reserve_cents=float(_rej_bd.model_risk_reserve) * 100.0,
                exit_cost_reserve_cents=float(_rej_bd.exit_cost_reserve) * 100.0,
                adverse_selection_reserve_cents=float(_rej_bd.adverse_selection_reserve) * 100.0,
                # Quote provenance bound to the rejection so a canary-eligible
                # pass can be told apart from a degraded-quote denial.
                quote_state=indicators.get("quote_owner"),
                quote_age_ms=(
                    float(quote_age_ms) if quote_age_ms is not None else None
                ),
                book_sequence=(
                    int(book_sequence_confirmed)
                    if book_sequence_confirmed is not None
                    else None
                ),
                cap_shadow=indicators.get("cap_shadow"),
                side_verdicts=indicators.get("side_verdicts"),
                band_shadow=indicators.get("marginal_band"),
                yes_price_cents=(
                    float(yes_price_cents) if yes_price_cents is not None else None
                ),
                no_price_cents=(
                    float(no_price_cents) if no_price_cents is not None else None
                ),
                entry_price_basis=entry_price_basis,
            )

    # 2026-09-27: Market-lean fade gate.  Reject entries that trade AGAINST a
    # meaningful market lean on assets whose historical fade cohort is
    # toxic.  See the cohort table next to MERID_FADE_BLOCK_MIN_LEAN_CENTS.
    if selected_outcome is not None:
        if yes_bid_cents > 0 and yes_ask_cents > 0:
            _mkt_mid = (float(yes_bid_cents) + float(yes_ask_cents)) / 200.0
        elif yes_bid_cents > 0:
            _mkt_mid = float(yes_bid_cents) / 100.0
        elif yes_ask_cents > 0:
            _mkt_mid = float(yes_ask_cents) / 100.0
        elif no_bid_cents > 0:
            _mkt_mid = (100.0 - float(no_bid_cents)) / 100.0
        else:
            _mkt_mid = None
        _mkt_lean_c = (
            (_mkt_mid - 0.5) * 100.0 if _mkt_mid is not None else 0.0
        )
        indicators["market_lean_cents"] = (
            _mkt_lean_c if _mkt_mid is not None else None
        )
        _fade = bool(
            _mkt_mid is not None
            and (
                (selected_outcome == "yes" and _mkt_lean_c < -MERID_FADE_BLOCK_MIN_LEAN_CENTS)
                or (selected_outcome == "no" and _mkt_lean_c > MERID_FADE_BLOCK_MIN_LEAN_CENTS)
            )
        )
        if _fade:
            indicators["fade_gate_evaluated"] = True
            # 2026-11-12: evidence-decay gate (fade_gate.py).  ``auto`` mode
            # (default) samples every fade-shaped candidate and blocks only
            # per-(asset, side) cohorts whose trailing settled counterfactual
            # EV is toxic — self-resetting via rolling window + hysteresis.
            # ``allowlist`` preserves the legacy static cohort; ``off`` never
            # blocks.  All modes fail open.
            _fg_mode = _fade_gate.gate_mode()
            if _fg_mode == "allowlist":
                _fg_allow = asset.upper() in MERID_FADE_ALLOWED_ASSETS
                indicators["fade_gate_outcome"] = (
                    "allowed_by_cohort" if _fg_allow else "blocked_static_cohort"
                )
            elif _fg_mode == "off":
                _fg_allow = True
                indicators["fade_gate_outcome"] = "disabled"
            else:
                _fg_allow, _fg_detail = _fade_gate.fade_gate_check(
                    asset=asset,
                    side=selected_outcome,
                    ticker=ticker,
                    lean_cents=_mkt_lean_c,
                    entry_price_cents=float(
                        edge_breakdown.executable_entry_price
                    )
                    * 100.0,
                    route=route,
                )
                indicators["fade_gate_outcome"] = _fg_detail.get("outcome")
                if _fg_detail.get("cohort"):
                    indicators["fade_gate_cohort"] = _fg_detail["cohort"]
            if not _fg_allow:
                _fg_cohort = indicators.get("fade_gate_cohort") or {}
                logger.info(
                    "[TRADE-DECISION] asset=%s ticker=%s route=%s FADE GATE blocked %s entry: "
                    "market lean %.1fc opposes trade side (cohort n=%s ev=%sc)",
                    asset, ticker, route, selected_outcome.upper(), _mkt_lean_c,
                    _fg_cohort.get("n"), _fg_cohort.get("ev_c"),
                )
                no_trade_reason = f"market_fade_blocked_{selected_outcome}"
                log_rejected_candidate(
                    reason=no_trade_reason,
                    run_id=run_id,
                    decision_id=decision_id,
                    asset=asset,
                    ticker=ticker,
                    side=selected_outcome,
                    model_p_selected=float(edge_breakdown.p_selected),
                    held_price_cents=float(edge_breakdown.executable_entry_price) * 100.0,
                    gross_edge=float(edge_breakdown.gross_edge),
                    net_edge=float(edge_breakdown.net_edge),
                    edge_threshold=float(yes_min_edge if selected_outcome == "yes" else no_min_edge),
                    min_p_selected=float(yes_min_p if selected_outcome == "yes" else no_min_p),
                    tte_seconds=float(seconds_to_expiry),
                    spot_price=float(spot_price),
                    strike_price=float(strike_price),
                    fee_cents=float(fee) * 100.0,
                    route=route,
                    depth_for_quantity_cc=float(
                        yes_depth_cc if selected_outcome == "yes" else no_depth_cc
                    ),
                    risk_reserve_cents=float(edge_breakdown.model_risk_reserve) * 100.0,
                    exit_cost_reserve_cents=float(edge_breakdown.exit_cost_reserve) * 100.0,
                    adverse_selection_reserve_cents=float(edge_breakdown.adverse_selection_reserve) * 100.0,
                    yes_price_cents=(
                        float(yes_price_cents) if yes_price_cents is not None else None
                    ),
                    no_price_cents=(
                        float(no_price_cents) if no_price_cents is not None else None
                    ),
                    entry_price_basis=entry_price_basis,
                    band_shadow=indicators.get("marginal_band"),
                )
                selected_outcome = None
                edge_breakdown = None

    if selected_outcome is not None:
        selected_action = "buy"
        # 2026-10-22: settlement-alignment gate for expensive favorites.
        # Turbine's 40/40-variant favorite recipe requires spot direction to
        # confirm the held side.  Buying a >=80c contract while the
        # settlement reference is AGAINST it means buying a stale or
        # dislodged favorite — the 2026-10-23 BTC NO@83 (settled YES, -$2.49)
        # and DOGE NO@85 (-$2.13) tails.  Cheap entries carry positive skew
        # and are exempt; missing spot/strike skips the gate (fail-open).
        if (
            _fav_settle_align_enabled()
            and edge_breakdown is not None
            and spot_price is not None
            and strike_price
        ):
            _fav_entry_px_c = float(edge_breakdown.executable_entry_price) * 100.0
            _fav_align_min = _fav_settle_align_min_price_cents()
            if _fav_entry_px_c >= _fav_align_min:
                _spot_above = float(spot_price) > float(strike_price)
                _side_is_yes = selected_outcome == "yes"
                if _spot_above != _side_is_yes:
                    logger.info(
                        "[FAV-ALIGN-GATE] asset=%s ticker=%s vetoed %s@%.1fc: "
                        "spot=%s %s strike=%s — settlement reference opposes "
                        "the held side at a >=%dc entry price",
                        asset, ticker, selected_outcome.upper(), _fav_entry_px_c,
                        spot_price, ">" if _spot_above else "<=", strike_price,
                        _fav_align_min,
                    )
                    no_trade_reason = f"fav_settle_misaligned_{selected_outcome}"
                    selected_outcome = None
                    edge_breakdown = None

    if selected_outcome is not None:
        # 2026-08-29: Use the resolved live-config per-order contract cap as the
        # default approved size.  In canary mode this is one contract (100 cc).
        _max_contracts = _get_resolved_max_contracts()
        # 2026-10-13: evidence-health size cap (DEGRADED/STALE/UNUSABLE).
        _evh = indicators.get("evidence_health") or {}
        _evh_state = _evh.get("evidence_state")
        if _evh_state and _evh_state != evidence_health.FRESH:
            _evh_cap = (
                evidence_health.degraded_max_contracts()
                if _evh_state == evidence_health.DEGRADED
                else 1
            )
            if _max_contracts > _evh_cap:
                indicators["evidence_size_cap"] = {
                    "evidence_state": _evh_state,
                    "requested_contracts": _max_contracts,
                    "capped_contracts": _evh_cap,
                }
                _max_contracts = _evh_cap
        approved_size_cc = Decimal(str(_max_contracts * 100))
        # 2026-10-22: risk-scaled sizing — equal worst-case loss per trade.
        # contracts = budget_cents / price_cents: an 85c favorite gets ~1/3
        # the size of a 25c entry at identical dollar risk.  Full-cap sizing
        # at every price put 17% of equity on one 15m tail (x300 @83c =
        # -$2.49 on $14.86).  Only ever shrinks approved size; env-budgeted.
        if _risk_scaled_sizing_enabled() and edge_breakdown is not None:
            _rs_px_c = float(edge_breakdown.executable_entry_price) * 100.0
            _rs_fee_c = float(edge_breakdown.entry_fee) * 100.0
            _rs_budget_c = _per_trade_loss_budget_cents()
            if _rs_px_c > 0 and _rs_budget_c > 0:
                try:
                    from merid.prediction.unified_sizing import (
                        risk_scaled_contracts_for_price,
                    )

                    _risk_contracts = risk_scaled_contracts_for_price(
                        _rs_px_c,
                        fee_cents=_rs_fee_c,
                        loss_budget_cents=_rs_budget_c,
                    )
                    _risk_cc = int(
                        (Decimal(str(_risk_contracts)) * Decimal("100")).to_integral_value()
                    )
                except Exception:
                    _risk_cc = 0
                if _risk_cc < int(approved_size_cc):
                    indicators["risk_scaled_size"] = {
                        "budget_cents": _rs_budget_c,
                        "entry_price_cents": _rs_px_c,
                        "entry_fee_cents": _rs_fee_c,
                        "cost_basis_cents": _rs_px_c + _rs_fee_c,
                        "requested_cc": int(approved_size_cc),
                        "approved_cc": _risk_cc,
                    }
                    approved_size_cc = Decimal(str(max(_risk_cc, 0)))
        p_selected = Decimal(str(edge_breakdown.p_selected))
        p_opposite = Decimal(str(edge_breakdown.p_opposite))
        selected_outcome_price = Decimal(str(edge_breakdown.executable_entry_price))
        gross_edge = Decimal(str(edge_breakdown.gross_edge))
        net_edge = Decimal(str(edge_breakdown.net_edge))

        # The probability hurdle is an algebraic view of the same final
        # net-edge policy. It must not be a second independent veto.  The
        # required term is the bound the gate actually compared against
        # (post-slack enforced bound), so net_edge_after_required reports
        # surplus vs the enforced margin; with the adverse-selection
        # component now inside the stack, pi_star_identity_difference is a
        # true float-noise assertion (~0), not a hidden reserve.
        _required_edge = (
            _yes_edge_eff_bound
            if selected_outcome == "yes"
            else _no_edge_eff_bound
        )
        _entry_cost_stack = entry_cost_stack_from_breakdown(edge_breakdown, _required_edge)
        _pi_star = _entry_cost_stack.pi_star
        _net_edge_before_required = _entry_cost_stack.net_edge_before_required(
            edge_breakdown.p_selected
        )
        _net_edge_after_required = _entry_cost_stack.net_edge_after_required(
            edge_breakdown.p_selected
        )
        indicators.update({
            "pi_star": _pi_star,
            "net_edge_before_required": _net_edge_before_required,
            "net_edge_after_required": _net_edge_after_required,
            "pi_star_identity_difference": (
                _net_edge_after_required
                - (edge_breakdown.net_edge - _required_edge)
            ),
            "entry_cost_stack": {
                "executable_price_prob": _entry_cost_stack.executable_price_prob,
                "venue_fee_prob": _entry_cost_stack.venue_fee_prob,
                "spread_slippage_prob": _entry_cost_stack.spread_slippage_prob,
                "model_uncertainty_prob": _entry_cost_stack.model_uncertainty_prob,
                "adverse_selection_prob": _entry_cost_stack.adverse_selection_prob,
                "required_net_edge_prob": _entry_cost_stack.required_net_edge_prob,
            },
        })
        logger.info(
            "[ENTRY-ECONOMICS] asset=%s ticker=%s side=%s best_ask_cents=%.4f "
            "model_prob=%0.4f pi_star=%0.4f net_edge_before_required=%0.4f "
            "net_edge_after_required=%0.4f identity_difference=%0.8f "
            "raw_economics=POSITIVE terminal_decision=PENDING",
            asset,
            ticker,
            selected_outcome.upper(),
            _entry_cost_stack.executable_price_prob * 100.0,
            edge_breakdown.p_selected,
            _pi_star,
            _net_edge_before_required,
            _net_edge_after_required,
            _net_edge_after_required - (edge_breakdown.net_edge - _required_edge),
        )

    if selected_outcome is not None:
        # 2026-08-28: Held-side entry price floor.  Cheap-tail contracts have a
        # near-zero realized win rate; we block entries below 35c unless the
        # model is extremely confident (p_selected >= MERID_CHEAP_TAIL_P_EXCEPTION).
        min_held_price_dollars = min_held_price_cents / 100.0
        held_price = float(selected_outcome_price)
        # 2026-10-24 (EPC reconciliation): the 25c floor was fitted on the
        # settled counterfactual of *model-claimed* cheap entries (15-24c
        # claims lost -2.4..-3.4c/trade).  A validated EPC cell is the
        # price-specific empirical evidence the generic floor substitutes
        # for — when the cell's price-adjusted LCB still clears
        # MERID_EPC_FLOOR_MIN_LCB_CENTS at this held price, the validated
        # cohort (e.g. epc_no_10_19_m3: n=625, +5.3c, LCB +2.1) supersedes
        # the pooled model-claim counterfactual.  Non-EPC candidates keep
        # the floor unchanged.
        _epc_lcb_c = _epc_floor_lcb_cents(indicators, selected_outcome)
        _epc_held_floor_exempt = (
            _epc_lcb_c is not None
            and _epc_lcb_c >= MERID_EPC_FLOOR_MIN_LCB_CENTS - 1e-9
        )
        if _epc_held_floor_exempt:
            indicators["held_price_floor_epc_exempt"] = {
                "epc_lcb_c": round(_epc_lcb_c, 3),
                "held_price_cents": round(held_price * 100.0, 6),
                "floor_cents": min_held_price_cents,
            }
        # 2026-12-21 (operator directive): canary-lane-owned admissions are
        # exempt from the held-price floor.  The floor substitutes pooled
        # model-claim evidence for measurement — but the canary probe IS the
        # measurement, and its tuition in the sub-25c zone is the cheapest
        # in the system (max loss 1-25c/contract at 1-contract sizing).
        # The floor's evidence base (0/16 wins 0-19c; -2.4/-3.4c per trade
        # 15-24c) is model-claim counterfactual, and the one real-money
        # measurement in the zone (20-25c YES, +4.09c n=46) contradicts it —
        # resolving that contradiction is the lane's purpose.  The floor
        # still binds every non-canary path unchanged.  Kill switch:
        # MERID_CANARY_HELD_FLOOR_EXEMPT=0 restores the floor for canaries.
        _canary_held_floor_exempt = (
            os.environ.get("MERID_CANARY_HELD_FLOOR_EXEMPT", "1").strip().lower()
            in ("1", "true", "yes", "on")
            and indicators.get("entry_lane") in ("canary_taker", "canary_maker")
        )
        if _canary_held_floor_exempt and held_price < min_held_price_dollars:
            indicators["held_price_floor_canary_exempt"] = {
                "held_price_cents": round(held_price * 100.0, 6),
                "floor_cents": min_held_price_cents,
            }
        if (
            held_price < min_held_price_dollars
            and edge_breakdown.p_selected < MERID_CHEAP_TAIL_P_EXCEPTION - 1e-9
            and not _epc_held_floor_exempt
            and not _canary_held_floor_exempt
        ):
            _floor_p = edge_breakdown.p_selected
            _held_price_cents = round(held_price * 100.0, 6)
            _shadow_low_price = (
                MERID_SHADOW_MIN_HELD_PRICE_CENTS
                <= _held_price_cents
                <= MERID_SHADOW_LOW_PRICE_MAX_CENTS
            )
            _shadow_min_edge = (
                MERID_SHADOW_MIN_NET_EDGE
                if _shadow_low_price
                else MERID_SHADOW_DEFAULT_MIN_NET_EDGE
            )
            _shadow_uncertainty = (
                edge_breakdown.model_risk_reserve
                * MERID_SHADOW_UNCERTAINTY_MULTIPLIER
            )
            _shadow_required_edge = _shadow_min_edge + max(
                0.0,
                _shadow_uncertainty - edge_breakdown.model_risk_reserve,
            )
            _shadow_rules = [
                {
                    "rule": "shadow_min_entry_price",
                    "passed": _held_price_cents >= MERID_SHADOW_MIN_HELD_PRICE_CENTS,
                    "value": _held_price_cents,
                    "threshold": MERID_SHADOW_MIN_HELD_PRICE_CENTS,
                },
                {
                    "rule": "shadow_required_net_edge",
                    "passed": edge_breakdown.net_edge >= _shadow_required_edge,
                    "value": edge_breakdown.net_edge,
                    "threshold": _shadow_required_edge,
                },
            ]
            _shadow_passed = all(rule["passed"] for rule in _shadow_rules)
            indicators["shadow_policy"] = {
                "mode": MERID_ENTRY_POLICY_MODE,
                "decision": "ACCEPT" if _shadow_passed else "REJECT",
                "terminal_reason": None
                if _shadow_passed
                else next(
                    rule["rule"]
                    for rule in _shadow_rules
                    if not rule["passed"]
                ),
                "side": selected_outcome,
                "price_cents": _held_price_cents,
                "model_probability": _floor_p,
                "net_edge": edge_breakdown.net_edge,
                "uncertainty_reserve": _shadow_uncertainty,
                "required_net_edge": _shadow_required_edge,
                "rules": _shadow_rules,
            }
            indicators["terminal_decision"] = "REJECT"
            indicators["terminal_reason"] = (
                f"held_entry_price_below_floor:{held_price:.2f}<"
                f"{min_held_price_cents / 100.0:.2f}"
            )
            _canary_allowed = (
                MERID_ENTRY_POLICY_MODE == "canary"
                and asset.upper() in MERID_LOW_PRICE_CANARY_ASSETS
                and selected_outcome in MERID_LOW_PRICE_CANARY_SIDES
                and _shadow_low_price
                and _shadow_passed
            )
            if _canary_allowed:
                approved_size_cc = min(approved_size_cc, Decimal("100"))
                indicators["canary_policy"] = {
                    "version": "low_price_v1",
                    "decision": "ACCEPT",
                    "asset_allowlisted": True,
                    "side_allowlisted": True,
                    "max_contracts_per_order": 1,
                    "price_cents": _held_price_cents,
                }
                indicators["terminal_decision"] = "PENDING_DOWNSTREAM_GATES"
                indicators["terminal_reason"] = "low_price_canary_shadow_accept"
                logger.warning(
                    "[ENTRY-POLICY-CANARY] asset=%s ticker=%s side=%s price_cents=%.2f "
                    "contracts=1 decision=ACCEPT downstream_gates=pending",
                    asset,
                    ticker,
                    selected_outcome.upper(),
                    _held_price_cents,
                )
            else:
                log_rejected_candidate(
                    reason=f"held_entry_price_below_floor:{held_price:.2f}<{min_held_price_cents/100.0:.2f}|p={_floor_p:.3f}",
                    run_id=run_id,
                    decision_id=decision_id,
                    asset=asset,
                    ticker=ticker,
                    side=selected_outcome,
                    model_p_selected=float(_floor_p),
                    held_price_cents=held_price * 100.0,
                    gross_edge=float(edge_breakdown.gross_edge),
                    net_edge=float(edge_breakdown.net_edge),
                    edge_threshold=float(yes_min_edge if selected_outcome == "yes" else no_min_edge),
                    tte_seconds=float(seconds_to_expiry),
                    spot_price=float(spot_price),
                    strike_price=float(strike_price),
                    fee_cents=float(fee) * 100.0,
                    route=route,
                    depth_for_quantity_cc=float(
                        yes_depth_cc if selected_outcome == "yes" else no_depth_cc
                    ),
                    risk_reserve_cents=float(edge_breakdown.model_risk_reserve) * 100.0,
                    exit_cost_reserve_cents=float(edge_breakdown.exit_cost_reserve) * 100.0,
                    adverse_selection_reserve_cents=float(edge_breakdown.adverse_selection_reserve) * 100.0,
                    yes_price_cents=(
                        float(yes_price_cents) if yes_price_cents is not None else None
                    ),
                    no_price_cents=(
                        float(no_price_cents) if no_price_cents is not None else None
                    ),
                    entry_price_basis=entry_price_basis,
                    band_shadow=indicators.get("marginal_band"),
                )
                logger.info(
                    "[ENTRY-POLICY-SHADOW] asset=%s ticker=%s side=%s price_cents=%.2f "
                    "decision=%s terminal_reason=%s net_edge=%.4f required_net_edge=%.4f",
                    asset,
                    ticker,
                    selected_outcome.upper(),
                    _held_price_cents,
                    indicators["shadow_policy"]["decision"],
                    indicators["shadow_policy"]["terminal_reason"],
                    edge_breakdown.net_edge,
                    _shadow_required_edge,
                )
                indicators["held_price_floor_rejected_candidate"] = {
                    "side": selected_outcome,
                    "held_price_cents": _held_price_cents,
                    "gross_edge": float(edge_breakdown.gross_edge),
                    "net_edge": float(edge_breakdown.net_edge),
                    "model_p_selected": float(_floor_p),
                    "floor_cents": min_held_price_cents,
                }
                selected_outcome = None
                selected_action = None
                approved_size_cc = Decimal("0")
                p_selected = None
                p_opposite = None
                selected_outcome_price = None
                gross_edge = None
                net_edge = None
                edge_breakdown = None
                no_trade_reason = (
                    f"held_entry_price_below_floor:{held_price:.2f}<"
                    f"{min_held_price_cents/100.0:.2f}|p={_floor_p:.3f}"
                )

    # Final confidence gate: even if a side qualifies, an invalid confidence
    # blocks the trade.  This is the hard no-trade rule for missing/fallback
    # confidence.
    if selected_outcome is not None and not confidence_result.valid:
        selected_outcome = None
        selected_action = None
        approved_size_cc = Decimal("0")
        p_selected = None
        p_opposite = None
        selected_outcome_price = None
        gross_edge = None
        net_edge = None
        edge_breakdown = None
        no_trade_reason = "invalid_confidence"

    # 2026-09-23: settlement-lane price cap.  Buying a near-certain outcome at
    # > MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS leaves no room for the entry fee,
    # let alone edge — the fee curve collapses to zero only below ~97c.
    if (
        settlement_lane
        and selected_outcome is not None
        and selected_outcome_price is not None
        and float(selected_outcome_price) * 100.0 > MERID_SETTLEMENT_LANE_MAX_PRICE_CENTS
    ):
        selected_outcome = None
        selected_action = None
        approved_size_cc = Decimal("0")
        p_selected = None
        p_opposite = None
        selected_outcome_price = None
        gross_edge = None
        net_edge = None
        edge_breakdown = None
        no_trade_reason = "settlement_lane_price_cap"

    # 2026-12-03: settlement-lane price floor — symmetric counterpart to the
    # cap.  Sub-floor entries lack the convergence cushion the lane's edge
    # premise requires; see the constant's comment for the calibration
    # evidence.  Applies to the selected side's executable price regardless
    # of YES/NO (an 84c NO is the same broken economics mirrored).
    if (
        settlement_lane
        and selected_outcome is not None
        and selected_outcome_price is not None
        and float(selected_outcome_price) * 100.0 < MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS
    ):
        selected_outcome = None
        selected_action = None
        approved_size_cc = Decimal("0")
        p_selected = None
        p_opposite = None
        selected_outcome_price = None
        gross_edge = None
        net_edge = None
        edge_breakdown = None
        no_trade_reason = "settlement_lane_price_floor"

    # 2026-08-29: Executable-cost EV gate.  This is the final entry authority.
    # It is evaluated with the executable price, not the midpoint, and it
    # enforces a minimum dollar EV and a minimum EV/tail-risk ratio.  When it
    # rejects, the selected side is cleared and ``no_trade_reason`` is set to
    # the gate's reason.  The old edge-% and π* outputs remain in the decision
    # record as telemetry.
    ev_gate_allowed = False
    ev_gate_result: Optional[Dict[str, Any]] = None
    # 2026-10-01: adverse-selection reserve is now measured, not hardcoded.
    # Post-only fills are picked off when the market moves through them —
    # the provisional lane's rolling 5s markouts are the realized cost for
    # this (asset, side, price, tte) bucket, floored so cold cells still
    # carry a prior.  2026-10-06 (EV reconciliation): the reserve is charged
    # once, inside the selected side's EdgeBreakdown (bid-priced lanes only —
    # see the breakdown construction above) — the gate consumes that value
    # so the recorded economics and the enforced verdict share one cost
    # stack instead of recomputing a different reserve post-selection.
    adverse_selection_reserve = Decimal("0")
    uncertainty_reserve = Decimal(str(model_risk_reserve))
    if selected_outcome is not None and edge_breakdown is not None:
        adverse_selection_reserve = Decimal(
            str(getattr(edge_breakdown, "adverse_selection_reserve", 0.0) or 0.0)
        )
        # 2026-11-22 (submit-gate reserve parity): the loop-level EV re-gate
        # consumes decision.uncertainty_reserve, so it must carry the SAME
        # cost stack the selected side's EdgeBreakdown charged — not the
        # raw model_risk_reserve component.  For settlement_convergence the
        # breakdown's model-risk slot holds the distribution tail-loss
        # reserve (~0.4c, deep-band capped) while the raw variable still
        # holds the generic model+calib+drift stack the lane deliberately
        # replaced (~2.3c); charging it post-selection vetoed admitted
        # candidates (KXXRP15M-26NOV221715-15 NO@96c: side_ev net +2.5c/ct
        # vs gate net_ev -4.9c/6ct).  giveback / impl-shortfall / edge-bias
        # ride the same breakdown and fold in here so gate net_ev ==
        # breakdown.net_edge * count — the recorded economics and the
        # enforced verdict finally share one cost stack.
        uncertainty_reserve = Decimal(str(
            float(getattr(edge_breakdown, "model_risk_reserve", 0.0) or 0.0)
            + float(getattr(edge_breakdown, "policy_giveback_reserve", 0.0) or 0.0)
            + float(getattr(edge_breakdown, "implementation_shortfall_reserve", 0.0) or 0.0)
            + float(getattr(edge_breakdown, "edge_bias_correction", 0.0) or 0.0)
        ))

    if selected_outcome is not None:
        from merid.risk.executable_cost_ev_gate import evaluate_executable_cost_ev, EVInput

        entry_fee = (
            Decimal(str(yes_breakdown.entry_fee))
            if selected_outcome == "yes"
            else Decimal(str(no_breakdown.entry_fee))
        )
        exit_cost = (
            Decimal(str(yes_breakdown.exit_cost_reserve))
            if selected_outcome == "yes"
            else Decimal(str(no_breakdown.exit_cost_reserve))
        )

        # Bounded-lane floors: provisional cells may carry a configured
        # negative EV floor (evidence-buying lanes).  The gate defaults to
        # min_dollar_ev=0.0, which would veto every candidate those lanes
        # exist to admit, so the selected side's floor is passed through
        # when it is negative.  Positive thresholds keep the gate's
        # canonical "> 0 net EV" sanity check — the qualification layer
        # already enforced the side's positive threshold.
        _side_min_edge = (
            yes_min_edge if selected_outcome == "yes" else no_min_edge
        )
        # 2026-10-17: a pinned-fav selection's bound is the lane's own
        # floor (bounded negative probe) — the formula threshold total
        # (~+2c) would re-veto the exact cohort the lane exists to
        # evaluate.  The EV gate's negative-floor passthrough then bounds
        # the spend at the lane floor and vacates the EV/tail ratio.
        _sel_pf_lane = (
            _yes_pf_qualifies if selected_outcome == "yes"
            else _no_pf_qualifies
        )
        if _sel_pf_lane:
            from merid.prediction import directional_regime as _dr_evg
            _side_min_edge = (
                _dr_evg._pinned_fav_min_ev_cents_at_tte(seconds_to_expiry)
                / 100.0
            )
        # 2026-10-21 (drift-lane epoch): a drift_fav / cheap_no_settle
        # selection's bound is its own lane floor — same re-veto hazard as
        # pinned_fav; the EV gate's negative-floor passthrough bounds the
        # spend at the lane floor and vacates the EV/tail ratio.
        elif (
            _yes_drift_qualifies if selected_outcome == "yes"
            else (_no_drift_qualifies or _no_cheap_qualifies)
        ):
            _side_min_edge = (
                _dl.drift_min_ev_cents()
                if (selected_outcome == "yes" and _yes_drift_qualifies)
                or (selected_outcome == "no" and _no_drift_qualifies)
                else _dl.cheap_no_min_ev_cents()
            ) / 100.0
        # 2026-10-18: scale the per-contract lane floor to this order's size.
        # min_dollar_ev is an ORDER-level dollar bound; passing the bare
        # per-contract floor silently tightened a -10c/contract lane to
        # -10c/order at qty>1 contract, rejecting candidates the lane had
        # admitted at its own bound.  Matches the submit-time re-gate in
        # loop_15m which already multiplies by count.
        _ev_gate_min_dollar = (
            Decimal(str(_side_min_edge))
            * (Decimal(str(int(approved_size_cc))) / Decimal("100"))
            if float(_side_min_edge) < 0.0 else None
        )
        # A negative dollar floor makes the EV/tail ratio check vacuous —
        # the ratio is negative for every candidate the lane exists to
        # admit, and the dollar floor already bounds the spend.
        # 2026-10-18: bound the ratio at the lane floor expressed per unit
        # of tail risk instead of a flat -1.  At deep-ITM prices the tail
        # (1-p) is ~1-8c, so a -1 ratio floor vetoed admissions the lane's
        # own -10..-15c floor explicitly allows (XRP: ratio -1.03 on a -15c
        # floor at p=0.98).  floor/(1-p) admits exactly the dollar-floor
        # envelope and still blocks EV worse than the lane bound.
        _ev_gate_min_ratio = (
            (
                Decimal(str(_side_min_edge))
                / max(Decimal("1") - p_selected, Decimal("0.005"))
            )
            if _ev_gate_min_dollar is not None else None
        )
        ev_input = EVInput(
            p_model=p_selected,
            p_exec=selected_outcome_price,
            qty_cc=int(approved_size_cc),
            entry_fee_per_contract=entry_fee,
            expected_exit_cost_per_contract=exit_cost,
            adverse_selection_reserve_per_contract=adverse_selection_reserve,
            uncertainty_reserve_per_contract=uncertainty_reserve,
            quote_age_ms=quote_age_ms,
            ticker=ticker,
            decision_id=decision_id,
            min_dollar_ev=_ev_gate_min_dollar,
            min_ev_to_tail_ratio=_ev_gate_min_ratio,
        )
        ev_result = evaluate_executable_cost_ev(ev_input)
        ev_gate_allowed = ev_result.allowed
        ev_gate_result = ev_result.to_dict()

        if MERID_EV_GATE_AUTHORITATIVE and not ev_result.allowed:
            selected_outcome = None
            selected_action = None
            approved_size_cc = Decimal("0")
            p_selected = None
            p_opposite = None
            selected_outcome_price = None
            gross_edge = None
            net_edge = None
            edge_breakdown = None
            no_trade_reason = ev_result.reasons[0] if ev_result.reasons else "ev_gate_rejected"

    # CRITICAL FIX (2026-08-27): Fail fast on dual-side contradiction.
    # The consumed side must equal the dual-side evaluator's output whenever
    # both are non-None.  A mismatch means the candidate generator would use the
    # wrong side.
    # 2026-10-14: narrowed — selected_outcome is the side that passed all
    # gates; best_side is the ungated net-edge argmax.  They legitimately
    # diverge when the argmax side failed a non-edge gate (depth, regime,
    # evidence, lane rules) while the other side qualified: ~270 qualified
    # candidates/day were being destroyed here.  The selected side is the
    # correct route because edge_breakdown carries its economics.  Fail
    # closed only on genuine incoherence — economics describing a different
    # side than the one selected.
    if selected_outcome is not None and best_side is not None:
        if selected_outcome != best_side:
            _bd_side = getattr(edge_breakdown, "selected_side", None)
            if _bd_side != selected_outcome:
                raise ValueError(
                    f"DUAL-SIDE-CONTRADICTION: selected_outcome={selected_outcome} "
                    f"best_side={best_side} breakdown_side={_bd_side} "
                    f"decision_id={decision_id}"
                )
            logger.warning(
                "[DUAL-SIDE-DIVERGENCE] routing qualified side=%s over "
                "ungated argmax=%s net_edge=%.4f decision_id=%s",
                selected_outcome, best_side,
                float(edge_breakdown.net_edge), decision_id,
            )

    # Use the selected side's dynamic threshold for telemetry; fall back to the
    # global floor when no side was selected.
    if selected_outcome == "yes" or (selected_outcome is None and best_side == "yes"):
        selected_threshold = yes_min_edge
    elif selected_outcome == "no" or (selected_outcome is None and best_side == "no"):
        selected_threshold = no_min_edge
    else:
        selected_threshold = min_required_edge

    # Calibrated p_yes/p_no are now side-specific.  Export the selected side's
    # probabilities; for no-trade telemetry use the best-side (most plausible)
    # pair so p_yes_calibrated reflects the tail cap on a cheap YES candidate.
    _probability_side = selected_outcome or best_side
    if _probability_side == "yes":
        p_yes_calibrated = p_yes_for_yes
        p_no_calibrated = p_no_for_yes
    elif _probability_side == "no":
        p_yes_calibrated = p_yes_for_no
        p_no_calibrated = p_no_for_no
    else:
        p_yes_calibrated = max(0.05, min(0.95, float(p_yes_raw)))
        p_no_calibrated = 1.0 - p_yes_calibrated

    # Lane precedence (2026-09-30): a qualified threshold cell owns its
    # candidate end-to-end — the generic evidence escape lane (and its
    # shared daily budget) applies only to non-cell candidates.  A
    # cell-matched selection is stamped ``threshold_cell`` first; the escape
    # stamp is considered only when no cell matched the selected side.
    if selected_outcome is not None:
        # Settlement-convergence admissions carry their own lane id so the
        # router's model-prob bound and the intent contract's price bound can
        # apply lane-aware limits, and so the audit join can separate lane
        # fills from formula traffic.  Not in BOUNDED_POST_ONLY_LANES — lane
        # entries are taker IOCs (a resting order cannot fill in-window).
        if settlement_lane and not indicators.get("decision_lane"):
            indicators["decision_lane"] = "settlement_convergence"
        # Trend-aligned hi-price YES lane owns its region (91-94c): measured
        # separately so it cannot contaminate ordinary YES cell evidence.
        # 2026-10-17: pinned-favorite lane owns its window (92-98c either
        # side): measured separately so it cannot contaminate ordinary
        # 10-90c cell evidence.  Precedence over trend_yes_hi in the 92-94c
        # YES overlap when both qualify — the pinned gate is the wider,
        # economics-driven admission for that region.
        _sel_pf = (
            _yes_pf_qualifies if selected_outcome == "yes"
            else _no_pf_qualifies
        )
        if _sel_pf and not indicators.get("decision_lane"):
            indicators["decision_lane"] = "pinned_fav"
            # entry_lane marks the selection for the bounded-domain tail_LCB
            # gate (single model-risk charge) and the pre-allocation
            # canonical-range check (92-98c is outside the 10-75c range).
            indicators["entry_lane"] = "pinned_fav"
        if (
            selected_outcome == "yes"
            and _yes_trend_hi_qualifies
            and not indicators.get("decision_lane")
        ):
            indicators["decision_lane"] = "trend_yes_hi"
            indicators["entry_lane"] = "trend_yes_hi"
        _sel_thr = _yes_edge_thr if selected_outcome == "yes" else _no_edge_thr
        _admitting_source = indicators.get(f"{selected_outcome}_effective_required_source", "")
        _admitting_lane = _admitting_source.removeprefix("lane_floor:").removeprefix("canonical_plus_lane_floor:")
        if (
            _admitting_lane in ("drift_fav", "cheap_no_settle")
            and not indicators.get("decision_lane")
        ):
            indicators["decision_lane"] = _admitting_lane
            indicators["entry_lane"] = _admitting_lane
            indicators[f"{selected_outcome}_admission_owner"] = _admitting_lane
        if _sel_thr.cell_id is not None and not indicators.get("decision_lane"):
            indicators["decision_lane"] = "threshold_cell"
            indicators["entry_lane"] = "threshold_cell"
            indicators["threshold_cell_id"] = _sel_thr.cell_id
            indicators["threshold_cell_min_ev_cents"] = _sel_thr.cell_min_ev_cents
        elif (
            _sel_thr.provisional_cell_id is not None
            and not indicators.get("decision_lane")
        ):
            # Current-build dual-side provisional lane: stamps only when it
            # actually admitted (caps/state checked during decomposition) —
            # an unregistered region with no provisional admission falls
            # through to the formula lane.
            indicators["decision_lane"] = "current_build_provisional"
            indicators["entry_lane"] = "current_build_provisional"
            indicators["provisional_cell_id"] = _sel_thr.provisional_cell_id
            indicators["provisional_cell_min_ev_cents"] = (
                _sel_thr.provisional_min_ev_cents
            )

        # 2026-10-21 (drift-lane epoch): the rescue lanes stamp AFTER every
        # cell-owning lane (a normal/cell/provisional admission inside a
        # rescue window keeps its own identity) but BEFORE the generic
        # evidence-escape and maker labels — lane ownership is the specific
        # economics-driven admission and drives the per-position lock
        # target and settle-hold exit contract downstream.
        if selected_outcome == "yes" and _yes_drift_qualifies:
            if not indicators.get("decision_lane"):
                indicators["decision_lane"] = "drift_fav"
                indicators["entry_lane"] = "drift_fav"
        if selected_outcome == "no":
            if _no_drift_qualifies and not indicators.get("decision_lane"):
                indicators["decision_lane"] = "drift_fav"
                indicators["entry_lane"] = "drift_fav"
            elif _no_cheap_qualifies and not indicators.get("decision_lane"):
                indicators["decision_lane"] = "cheap_no_settle"
                indicators["entry_lane"] = "cheap_no_settle"

        # 2026-11-13 (late-taker lane): stamps after the maker rescue lanes
        # — a drift/cheap/pf admission inside the taker window keeps its
        # own identity; the lane owns only the residual ask-priced rescue
        # its floor substitution admitted.  Bounded sizing via
        # BOUNDED_POST_ONLY_LANES; durable per-ticker/daily budget consumed
        # in agent_grid with the same consume-then-suppress discipline.
        _sel_lt = (
            _yes_late_taker_qualifies
            if selected_outcome == "yes"
            else _no_late_taker_qualifies
        )
        if _sel_lt and not indicators.get("decision_lane"):
            indicators["decision_lane"] = "late_taker_ioc"
            indicators["entry_lane"] = "late_taker_ioc"

        # 2026-11-08: reversal-scalp admissions stamp AFTER every
        # cell/lane owner — a normal admission inside the bounce window
        # keeps its own identity — so the lane's fills/vetoes stay in a
        # separate evidence pool and cannot contaminate the other lanes.
        _sel_rev = (
            _yes_rev_qualifies if selected_outcome == "yes" else _no_rev_qualifies
        )
        if _sel_rev and not indicators.get("decision_lane"):
            indicators["decision_lane"] = "reversal_scalp"
            indicators["entry_lane"] = "reversal_scalp"

        # 2026-11-13 (late-edge probe): the TTE-floor exception lane stamps
        # after every lane owner — cell/lane identities keep precedence and
        # the probe owns only the residual late-window admission its floor
        # exemption let through.  Bounded post-only sizing applies via
        # BOUNDED_POST_ONLY_LANES; the daily emission budget is consumed
        # in agent_grid at the same consume-then-suppress discipline as
        # pinned_fav/window_quota.
        _sel_late_px = (
            (float(yes_price_cents) if yes_price_cents else None)
            if selected_outcome == "yes"
            else (float(no_price_cents) if no_price_cents else None)
        )
        if (
            _dr.late_edge_probe_admits(
                side_price_cents=_sel_late_px,
                tte_seconds=(
                    float(seconds_to_expiry)
                    if seconds_to_expiry is not None
                    else None
                ),
                side=selected_outcome,
                asset=asset,
                entry_price_basis=entry_price_basis,
            )
            and not indicators.get("decision_lane")
        ):
            indicators["decision_lane"] = "late_edge_probe"
            indicators["entry_lane"] = "late_edge_probe"

        # Generic evidence escape lane: a pass resting on sparse/pooled cell
        # evidence is admissible only as a bounded post-only canary entry —
        # and only for candidates owned by no cell lane.  A provisional
        # cell (or a cap-blocked one) owns its region's evidence treatment,
        # so the shared escape budget must not double-dip it.
        _sel_ev = indicators.get(f"evidence_{selected_outcome}") or {}
        if (
            isinstance(_sel_ev, dict)
            and _sel_ev.get("allowed")
            and _sel_ev.get("escape_required")
            and not indicators.get("decision_lane")
            and _sel_thr.provisional_cell_id is None
            and not _sel_thr.provisional_cap_exhausted
        ):
            indicators["decision_lane"] = "evidence_cell_escape"
            indicators["entry_lane"] = "evidence_cell_escape"

        # 2026-10-02: a bid-priced (queue-maker) decision is its own lane —
        # it was admitted on resting economics the ask-priced passes never
        # evaluated, so it must carry the bounded post-only contract.  Cell
        # ids are kept as secondary indicators for research joins.  The
        # empirical_marginal_maker route gets its own lane id so its cohort
        # (bounded δ-slack admissions) stays separable from full-bound
        # maker_bid fills in the outcome joins.
        if entry_price_basis == "bid":
            # 2026-10-20 (pinned-fav maker mode): an in-band bid-priced
            # pinned_fav admission keeps its lane id — downstream bounds,
            # the daily cap, the measured-loss cell guard, and the
            # maker_bid spread-floor exemption all key on it, and the
            # post-only contract still applies via BOUNDED_POST_ONLY_LANES.
            # 2026-10-21: drift_fav/cheap_no_settle keep their stamps the
            # same way — the lane drives the per-position lock target and
            # the settle-hold exit contract downstream.
            # 2026-11-08: EVERY lane-owned admission keeps its lane id on
            # the bid-priced routes — threshold_cell,
            # current_build_provisional, evidence_cell_escape,
            # trend_yes_hi included.  agent_grid_15m treats only
            # unstamped/maker_bid-stamped selections as generic maker_bid
            # budget; clobbering a lane-owned candidate here burned the
            # generic cap, skipped the lane's own emission/counter stage
            # (candidate_emitted never fired), and misattributed fills to
            # the maker_bid cohort.  2026-12-09: settlement_convergence
            # joins the keep-list — 6cad127f made the resting maker bid the
            # lane's *preferred* in-window vehicle (banked-sample arithmetic
            # does not need queue position; the bid is already in the book
            # when the dislocation prints), so a bid-priced settlement
            # admission must keep its lane identity for the allocator's
            # lane-aware price/edge bounds, the router's settlement price
            # cap + anchor release, and lane-scoped Kelly sizing.  Order
            # posture is unaffected — agent_grid stamps post_only/GTC
            # explicitly at emission and settlement stays out of
            # BOUNDED_POST_ONLY_LANES.  Pre-window forecast selections
            # never reach this pass (the divert requires observed>0).
            _lane_s = indicators.get("decision_lane")
            _keep_bid_lane = bool(_lane_s)
            if _lane_s == "pinned_fav":
                try:
                    _keep_bid_lane = bool(_dr.pinned_fav_maker_mode())
                except Exception:
                    _keep_bid_lane = False
            if not _keep_bid_lane:
                indicators["decision_lane"] = (
                    "empirical_marginal_maker"
                    if route == "empirical_marginal_maker"
                    else "maker_bid"
                )

        if _sel_thr.cell_id is not None and indicators.get("decision_lane") == "threshold_cell":
            indicators["threshold_cell_id"] = _sel_thr.cell_id
            indicators["threshold_cell_min_ev_cents"] = _sel_thr.cell_min_ev_cents
        if (
            _sel_thr.provisional_cell_id is not None
            and indicators.get("decision_lane") == "current_build_provisional"
        ):
            indicators["provisional_cell_id"] = _sel_thr.provisional_cell_id
            indicators["provisional_cell_min_ev_cents"] = (
                _sel_thr.provisional_min_ev_cents
            )
            _sel_pcell = _cbp.provisional_cell_for_id(
                _sel_thr.provisional_cell_id
            )
            if _sel_pcell is not None:
                indicators["provisional_price_bucket"] = _cbp.price_band_label(
                    _sel_pcell
                )
                indicators["provisional_tte_bucket"] = _cbp.tte_band_label(
                    _sel_pcell
                )

        # Top-level admission owner mirrors the selected side's per-side
        # fields (set in the evidence gate above) for audit readability.
        for _f in ("admission_owner", "admission_decision", "admission_reason"):
            _v = indicators.get(f"{selected_outcome}_{_f}")
            if _v is not None:
                indicators[_f] = _v

        # Marginal-band rescue: the selected side cleared the edge leg only
        # through the 50-89c near-miss slack.  Routing must realize the
        # ask-priced fill the counterfactual measured — a resting bid fill is
        # a different, adverse-selected distribution — so downstream prefers
        # taker/IOC for rescued candidates regardless of maker preference.
        if (selected_outcome == "yes" and _yes_mb_rescued) or (
            selected_outcome == "no" and _no_mb_rescued
        ):
            indicators["marginal_band_rescue"] = True
            # 2026-10-12: rescued candidates carry their own lane id so the
            # audit ledger (admission_lane), the intent contract, and the
            # router's pre-wire accounting can attribute fills/coherence
            # rejects to the release cohort.  Only stamps when no bounded
            # lane already owns the candidate (cell lanes and the EMM lane
            # keep their own identity + accounting).
            if not indicators.get("decision_lane"):
                indicators["decision_lane"] = "marginal_band"
            if _emm_on_route:
                indicators["empirical_marginal_maker"] = True
            # The admission bound carried downstream (intent.min_required_edge
            # → router stale-decision revalidation; edge_threshold audit field)
            # is the slackened bound the side actually cleared — otherwise
            # every rescued intent dies at submit-time as "edge decayed".
            _sel_slack = (
                _mb_yes_slack if selected_outcome == "yes" else _mb_no_slack
            )
            selected_threshold = selected_threshold - _sel_slack
            indicators["marginal_band_admission_bound_cents"] = (
                float(selected_threshold) * 100.0
            )
        # 2026-10-20: mid-window relief admitted this side under the
        # relief-lowered bound — the same bound-stamp contract as
        # marginal_band applies, else submit-time revalidation re-derives
        # max_price under the pre-relief bound and rejects the candidate.
        _mw_resc_sel = (
            _no_mw_rescued
            if selected_outcome == "no"
            else _yes_mw_rescued
        )
        if _mw_resc_sel:
            _mw_rel = (
                _mw_no_relief
                if selected_outcome == "no"
                else _mw_yes_relief
            )
            indicators[f"midwin_{selected_outcome}_relief"] = True
            selected_threshold = max(0.0, selected_threshold - _mw_rel)
            indicators[f"midwin_{selected_outcome}_admission_bound_cents"] = (
                float(selected_threshold) * 100.0
            )

        # 2026-11-29 (momentum-band lane): directional entries in the 50-79c
        # sweet spot during the 180-600s mid-window.  Counterfactual audit
        # showed +1.2c to +3.0c net edge.  Stamps LAST — after every lane
        # owner (cells, drift/cheap/late_taker/reversal, late_edge_probe,
        # evidence_escape, maker_bid/EMM, marginal_band) — so it labels only
        # the residual generic formula-path admissions in its domain and
        # never steals a bounded lane's identity, cap, or post-only contract.
        _sel_px = float(
            yes_price_cents if selected_outcome == "yes" else (no_price_cents or 0.0)
        )
        _sel_bd = yes_breakdown if selected_outcome == "yes" else no_breakdown
        _sel_p = float(_sel_bd.p_selected or 0.0) if _sel_bd is not None else 0.0
        if (
            _sel_bd is not None
            and not indicators.get("decision_lane")
            and 50.0 <= _sel_px <= 79.0
            and 180.0 <= float(seconds_to_expiry) <= 600.0
            and (_sel_bd.net_edge > 0.0 or float(indicators.get(f"{selected_outcome}_lcb_cents", 0.0)) > 0.0)
            and _sel_p >= 0.52
            and MERID_MOMENTUM_BAND_ENABLED
        ):
            indicators["decision_lane"] = "momentum_band"
            indicators["entry_lane"] = "momentum_band"

        # 2026-11-18 (anti-directional hold guard): every selection now
        # carries ``held_side_minority`` — whether the held side's
        # calibrated p sits below the anti-directional floor (default
        # 0.5, i.e. the model calls the *other* side more likely).  A
        # minority hold is coherent only for lanes registered in
        # ``_minority_hold_lanes()`` (drift_fav and the cell-research
        # lanes are minority-hold by construction); any
        # other owner — including the unstamped formula path — emitting
        # p_selected below the floor means either an upstream
        # side-mapping/direction break or an unregistered minority-hold
        # lane.  Veto rather than ship an inverted-looking hold.  Trigger
        # for this repair: KXDOGE15M-26NOV172330-30 held NO at p_no=0.279
        # while the model called p_yes=0.721 — settled YES.
        if edge_breakdown is not None:
            try:
                _held_p_adr = float(edge_breakdown.p_selected)
            except (TypeError, ValueError):
                _held_p_adr = None
            if _held_p_adr is not None and math.isfinite(_held_p_adr):
                _adr_floor = _anti_directional_p_floor()
                _adr_hard = _anti_directional_hard_floor()
                _adr_minority = _held_p_adr < _adr_floor
                indicators["held_side_minority"] = _adr_minority
                _adr_lane = str(indicators.get("decision_lane") or "").lower()
                if _held_p_adr < _adr_hard:
                    logger.info(
                        "[ANTI-DIR-VETO] asset=%s ticker=%s vetoed %s@%.1fc: "
                        "held-side p=%.3f < hard floor=%.2f (lane=%s) — no "
                        "lane may hold a side the model prices this low",
                        asset, ticker, selected_outcome.upper(),
                        float(edge_breakdown.executable_entry_price) * 100.0,
                        _held_p_adr, _adr_hard, _adr_lane or "(unstamped)",
                    )
                    no_trade_reason = f"anti_directional_hard_{selected_outcome}"
                    indicators["anti_directional_veto"] = True
                    indicators["anti_directional_hard_veto"] = True
                    selected_outcome = None
                    selected_action = None
                    edge_breakdown = None
                elif _adr_minority and _adr_lane not in _minority_hold_lanes():
                    logger.info(
                        "[ANTI-DIR-VETO] asset=%s ticker=%s vetoed %s@%.1fc: "
                        "held-side p=%.3f < floor=%.2f and lane=%s is not a "
                        "registered minority-hold lane",
                        asset, ticker, selected_outcome.upper(),
                        float(edge_breakdown.executable_entry_price) * 100.0,
                        _held_p_adr, _adr_floor, _adr_lane or "(unstamped)",
                    )
                    no_trade_reason = f"anti_directional_{selected_outcome}"
                    indicators["anti_directional_veto"] = True
                    selected_outcome = None
                    selected_action = None
                    edge_breakdown = None

    # 2026-12-14: negative-EV ride-to-settlement invariant.
    # When loss stops and loss exits are disabled, positions ride to settlement
    # with zero salvage.  Entering materially negative-EV binary contracts in
    # this regime is guaranteed negative expectation with asymmetric tail risk
    # — losers go to settlement 0 (full stake loss) while winners pay only the
    # residual.  Observed 2026-12-14: 3/4 cheap_no_settle losses had negative
    # EV at entry (-1.5c to -4.5c), admitted by the lane's -10c floor while
    # loss stops were disabled.
    #
    # The materiality threshold (default -1c) accounts for calibration error:
    # small negative edges within ±1c are inside the model's own uncertainty
    # band at binary prices and may reflect systematic model underestimation
    # (e.g. pinned_fav settlement convergence).  Entries beyond the threshold
    # are material adverse selection that no lane floor or probe budget can
    # justify under ride-to-settlement.
    if selected_outcome is not None and edge_breakdown is not None:
        try:
            _loss_stops_off = os.environ.get(
                "MERID_DISABLE_LOSS_STOPS", "0"
            ).strip().lower() in ("1", "true", "yes", "on")
            _loss_exits_off = os.environ.get(
                "MERID_LOSS_EXITS_ENABLED", "1"
            ).strip().lower() in ("0", "false", "no", "off")
            if _loss_stops_off and _loss_exits_off:
                _neg_ev_threshold = float(
                    os.environ.get(
                        "MERID_NEG_EV_RIDE_TO_SETTLEMENT_THRESHOLD", "-0.01"
                    )
                )
                _net_edge = float(edge_breakdown.net_edge)
                if math.isfinite(_net_edge) and _net_edge < _neg_ev_threshold:
                    logger.info(
                        "[NEG-EV-RIDE-TO-SETTLE-VETO] asset=%s ticker=%s vetoed %s@%.1fc: "
                        "net_edge=%.4f < threshold=%.4f with loss stops disabled — "
                        "materially negative-EV entries ride to settlement 0 with "
                        "asymmetric tail risk (lane=%s)",
                        asset, ticker, selected_outcome.upper(),
                        float(edge_breakdown.executable_entry_price) * 100.0,
                        _net_edge, _neg_ev_threshold,
                        str(indicators.get("decision_lane") or "(unstamped)"),
                    )
                    no_trade_reason = "negative_ev_ride_to_settlement"
                    indicators["negative_ev_ride_to_settlement_veto"] = True
                    selected_outcome = None
                    selected_action = None
                    edge_breakdown = None
        except Exception:
            pass  # fail-open on evaluation errors; the edge gate already rejected

    # ── Strike-doom cushion veto (2026-12-19) ───────────────────────────────
    # Measured over ~785 settled windows (avg60 settlement basis): when the
    # spot is >=20bp through the strike AGAINST the candidate side at decision
    # time, the settle-win rate collapses far below any price the lanes pay:
    #   TTE 500-700: 26.8% recovery   TTE 300-500: 13.6%
    #   TTE 240-300:  7.9%            TTE 180-240:  7.2%
    #   TTE 120-180:  4.8% (>=40bp: literally 0/150)   TTE <120: 0.6%
    # Realized-fill confirmation (Dec 9-10 sample): entries at >=15bp adverse
    # cushion went 1/15 for net -128c; every positive-cushion bucket showed
    # negative ride-EV.  The lanes are blind to physical strike distance —
    # their model claims are systematically overconfident in exactly these
    # states because the same market lag the doom-salvage exit exploits
    # inflates the apparent recovery odds.  The physical measurement IS the
    # model at these depths, so the veto compares the executable price
    # against the measured recovery ceiling + a small margin, and is
    # deliberately price-aware: a 3-6c lottery ticket at a 13% recovery
    # ceiling early in the window can be fair and must survive.
    # Fail-open on missing inputs — entries are availability-critical and
    # the screen is a refinement, not a prerequisite.
    if (
        selected_outcome is not None
        and edge_breakdown is not None
        and os.environ.get("MERID_ENTRY_CUSHION_VETO_ENABLED", "1").strip().lower()
        in ("1", "true", "yes", "on")
    ):
        try:
            _cv_spot = float(spot_price) if spot_price is not None else None
            _cv_strike = float(strike_price) if strike_price is not None else None
            _cv_tte = float(seconds_to_expiry) if seconds_to_expiry is not None else None
            _cv_price_c = float(edge_breakdown.executable_entry_price) * 100.0
            if (
                _cv_spot and _cv_strike and _cv_strike > 0 and _cv_tte is not None
                and math.isfinite(_cv_price_c) and _cv_price_c > 0
            ):
                _cv_min_bps = float(os.environ.get("MERID_ENTRY_CUSHION_MIN_BPS", "20"))
                _cv_margin = float(os.environ.get("MERID_ENTRY_CUSHION_MARGIN_CENTS", "4"))
                _cv_raw = (_cv_spot - _cv_strike) / _cv_strike * 1e4
                # adverse-against-candidate depth: NO suffers when spot > strike
                _cv_cushion = _cv_raw if str(selected_outcome).lower() == "no" else -_cv_raw
                if _strike_doom_veto_applies(
                    _cv_cushion, _cv_tte, _cv_price_c, _cv_margin, _cv_min_bps
                ):
                    _cv_ceiling = _strike_doom_ceiling_cents(_cv_tte)
                    logger.warning(
                        "[STRIKE-DOOM-ENTRY-VETO] asset=%s ticker=%s vetoed %s@%.1fc: "
                        "cushion=%.1fbp adverse at tte=%.0fs — measured recovery "
                        "ceiling %.1f%% + margin %.1fc < price (lane=%s)",
                        asset, ticker, selected_outcome.upper(), _cv_price_c,
                        _cv_cushion, _cv_tte, _cv_ceiling, _cv_margin,
                        str(indicators.get("decision_lane") or "(unstamped)"),
                    )
                    no_trade_reason = "strike_doomed_entry"
                    indicators["strike_doomed_entry_veto"] = True
                    indicators["strike_doomed_cushion_bps"] = round(_cv_cushion, 2)
                    selected_outcome = None
                    selected_action = None
                    edge_breakdown = None
        except Exception:
            pass  # fail-open: never block entries on screen evaluation errors

    # 2026-10-20: bounded-lane admission bound must flow into
    # decision.min_required_edge -> intent.min_required_edge -> the
    # router's submit-time revalidation bound.  Without this the positive
    # formula threshold is stamped instead, and revalidation caps
    # max_price at p_held - fee - reserves - (+edge) — every emitted
    # 92-98c pinned_fav order died as submit_reapproval_required
    # (XRP YES@92 limit>max_price=85, 2026-10-20).  Mirrors the
    # marginal_band slack stamp above and the quota lane's explicit
    # min_required_edge override in agent_grid_15m.  The stamped value is
    # the exact bound the selected lane actually cleared.
    _mre_lane = indicators.get("decision_lane") if selected_outcome else None
    # 2026-11-01 (cheap_no_settle 33>31): propagate the bound generically
    # from the admission telemetry instead of per-lane exceptions — the
    # effective_required_source pair is already stamped for every
    # lane-admitted side (lane_floor:<lane>).  cheap_no_settle was absent
    # from the explicit list above and its -10c floor never reached the
    # intent, so submit revalidation capped at the +3.18c formula bound.
    _sel_pfx_mre = str(selected_outcome or "").lower()
    _eff_src_mre = str(
        indicators.get(f"{_sel_pfx_mre}_effective_required_source") or "")
    _eff_bound_mre: Optional[float] = None
    try:
        _eff_bound_mre = float(
            indicators[f"{_sel_pfx_mre}_effective_required_edge_cents"])
    except (KeyError, TypeError, ValueError):
        _eff_bound_mre = None
    if _eff_bound_mre is not None and _eff_src_mre.startswith(("lane_floor:", "canonical_plus_lane_floor:")):
        selected_threshold = float(_eff_bound_mre) / 100.0
    elif _mre_lane == "settlement_convergence":
        try:
            # selected_threshold is dollar-denominated edge fraction — the
            # same units settlement_lane_min_edge returns — so assign the
            # conditioned floor directly (base 0.75c, deep-band ~0.3c at
            # px>=98c).  This keeps intent.min_required_edge honest so the
            # router's edge-preserving cap prices against the floor the
            # lane was actually admitted under.
            _sel_lane_px = None
            if edge_breakdown is not None:
                _sel_lane_px = (
                    float(edge_breakdown.executable_entry_price) * 100.0
                )
            selected_threshold = min(
                float(selected_threshold),
                settlement_lane_min_edge(_sel_lane_px, selected_outcome),
            )
        except Exception:
            pass

    decision = TradeDecision(
        run_id=run_id,
        decision_id=decision_id,
        ticker=ticker,
        asset=asset,
        timestamp_utc=now,
        p_yes_raw=Decimal(str(p_yes_raw)),
        p_yes_calibrated=Decimal(str(p_yes_calibrated)),
        p_yes_uncertainty=Decimal(str(model_risk_reserve)),
        p_no_calibrated=Decimal(str(p_no_calibrated)),
        p_selected=p_selected,
        p_opposite=p_opposite,
        indicators=dict(indicators) if indicators else {},
        regime=regime,
        data_quality=data_quality,
        data_state=_data_state,
        regime_label=_regime_label,
        regime_probability=_regime_probability,
        regime_warmup_samples=regime_warmup_samples,
        seconds_to_expiry=Decimal(str(seconds_to_expiry)),
        settlement_reference=settlement_reference,
        yes_entry_vwap=Decimal(str(yes_entry)),
        no_entry_vwap=Decimal(str(no_entry)),
        yes_depth_cc=Decimal(str(yes_depth_cc)),
        no_depth_cc=Decimal(str(no_depth_cc)),
        fee_yes=Decimal(str(fee)),
        fee_no=Decimal(str(fee)),
        expected_exit_cost_yes=Decimal(str(expected_exit_cost_yes)),
        expected_exit_cost_no=Decimal(str(expected_exit_cost_no)),
        yes_score=Decimal(str(
            yes_score if yes_score is not None else p_yes_calibrated
        )),
        no_score=Decimal(str(
            no_score if no_score is not None else p_no_calibrated
        )),
        yes_vote_count=yes_vote_count,
        no_vote_count=no_vote_count,
        selected_side_pre_edge=selected_side_pre_edge,
        selection_reason=selection_reason,
        yes_net_edge=Decimal(str(yes_breakdown.net_edge)),
        no_net_edge=Decimal(str(no_breakdown.net_edge)),
        best_side=best_side,
        best_net_edge=Decimal(str(best_net_edge)) if best_net_edge is not None else None,
        edge_threshold=Decimal(str(selected_threshold)),
        gross_edge_yes=Decimal(str(yes_breakdown.gross_edge)),
        gross_edge_no=Decimal(str(no_breakdown.gross_edge)),
        net_edge_yes=Decimal(str(yes_breakdown.net_edge)),
        net_edge_no=Decimal(str(no_breakdown.net_edge)),
        entry_fee_yes=Decimal(str(yes_breakdown.entry_fee)),
        entry_fee_no=Decimal(str(no_breakdown.entry_fee)),
        exit_cost_reserve_yes=Decimal(str(yes_breakdown.exit_cost_reserve)),
        exit_cost_reserve_no=Decimal(str(no_breakdown.exit_cost_reserve)),
        model_risk_reserve_yes=Decimal(str(yes_breakdown.model_risk_reserve)),
        model_risk_reserve_no=Decimal(str(no_breakdown.model_risk_reserve)),
        selected_outcome=selected_outcome,
        selected_action=selected_action,
        selected_outcome_price=selected_outcome_price,
        gross_edge=gross_edge,
        net_edge=net_edge,
        no_trade_reason=no_trade_reason,
        edge_breakdown=edge_breakdown,
        yes_edge_breakdown=yes_breakdown,
        no_edge_breakdown=no_breakdown,
        confidence=Decimal(str(confidence_result.value)) if confidence_result.value is not None else None,
        confidence_valid=confidence_result.valid,
        confidence_source=confidence_result.source,
        confidence_reasons=confidence_result.reasons,
        confidence_data_penalty=Decimal(str(confidence_result.data_penalty)),
        confidence_book_penalty=Decimal(str(confidence_result.book_penalty)),
        confidence_model_penalty=Decimal(str(confidence_result.model_penalty)),
        confidence_regime_penalty=Decimal(str(confidence_result.regime_penalty)),
        model_risk_reserve=Decimal(str(model_risk_reserve)),
        min_required_edge=Decimal(str(selected_threshold)),
        approved_size_cc=approved_size_cc,
        policy_version=policy_version,
        adverse_selection_reserve=adverse_selection_reserve,
        uncertainty_reserve=uncertainty_reserve,
        ev_gate_allowed=ev_gate_allowed,
        ev_gate_result=ev_gate_result,
        config_hash=_config_hash,
        build_sha=_build_sha,
    )

    # 4c LCB(EV_net) canary overlay.  When enabled this is the final authority
    # for the canary cohort; it may downgrade a selected side to no-trade and
    # records the shadow-cohort comparison in decision indicators.
    if MERID_CANARY_4C_LCB:
        _vol_source_for_canary = indicators.get("annualized_vol_source", "unknown")
        decision = apply_canary_lcb_gate(
            decision,
            asset=asset,
            annualized_vol_source=_vol_source_for_canary,
            settlement_reference=settlement_reference,
        )

    # Cheap-tail canary overlay (20-34c).  This is the narrow, bounded lane
    # configured by MERID_CHEAP_TAIL_CANARY_* environment variables.  It runs
    # after the 4c LCB overlay and may select a side the core lane rejected.
    if MERID_CHEAP_TAIL_CANARY_ENABLED:
        decision = _apply_cheap_tail_canary_lane(decision, quote_age_ms=quote_age_ms)

    # Bounded live-entry domain: the rollout restricts live admission to
    # TTE <= MERID_LIVE_ENTRY_MAX_TTE_S and, in the >=70c tail, requires the
    # claimed edge to survive the model-risk reserve (LCB).  Selections
    # outside are downgraded to no-trade with a shadow record; measurement
    # and per-side audit rows continue unaffected.
    decision = apply_bounded_live_domain_gate(
        decision,
        yes_threshold=_yes_edge_thr,
        no_threshold=_no_edge_thr,
    )
    decision = apply_model_edge_floor_gate(decision)

    if not _fe.side_effects_suppressed() and state_checksum_capture_enabled():
        record_state_checksum(decision_id, asdict(decision), kind="trade_decision")

    # 2026-08-29: Write the decision-time ledger snapshot before any order is
    # submitted.  The ledger is append-only; subsequent fills/exit events are
    # recorded by the order lifecycle.
    if MERID_ORDER_DECISION_LEDGER_ENABLED and not _fe.side_effects_suppressed():
        from merid.execution.order_decision_ledger import (
            build_order_decision_record_from_trade_decision,
            get_order_decision_ledger,
        )
        try:
            ledger = get_order_decision_ledger()
            record = build_order_decision_record_from_trade_decision(
                decision,
                ev_gate_result=ev_gate_result,
                build_sha=_build_sha,
            )
            ledger.start(record)
        except Exception as exc:
            logger.warning(
                "[TRADE-DECISION] failed to write decision ledger for %s: %s",
                decision_id,
                exc,
            )

    return decision
