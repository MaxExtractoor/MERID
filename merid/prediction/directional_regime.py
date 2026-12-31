"""Cross-asset directional regime + post-drawdown entry controls.

2026-10-01 (policy_epoch ``post_drawdown_2026-10-01``): the 6-win / 7-loss
forensic audit showed the failure was not a side-inversion bug — it was a
regime failure.  The six winners were deep-ITM NO buys (|z| 0.7-2.1, model
p 0.77-0.95) into a flat/falling tape.  Six of the seven losers were
near-money NO buys (|z| < 0.5, model p 0.42-0.82) while cross-asset 60s
breadth was 3-5/5 positive — passive bids adversely selected into a rally.

This module supplies four shared, deterministic controls consumed by
``compute_trade_decision`` (single choke point for every admission lane):

1. ``compute_directional_regime`` — builds ``DirectionalRegime`` from the
   per-tick ``FeatureSnapshot`` (CF-RTI 60s returns = the settlement index).
   ``RALLY_CONFIRMED`` when >= 4 of the 5 assets have positive 60s returns
   and BTC's 60s return is positive; symmetric ``SELL_OFF_CONFIRMED``.

2. ``regime_entry_block`` — countertrend side block.  NO in a rally / YES in
   a selloff is rejected unless the position is already deep-ITM
   (|z| >= ``MERID_REGIME_DEEP_ITM_Z``), because deep-ITM entries are the
   profile that actually won during the episode.

3. ``conviction_block_reason`` — side-aware distance-from-50% floor.
   |p_cal - 0.5| must clear ``MERID_CONVICTION_MIN_DIST_<ASSET>``.  A coin-flip
   read (BTC NO at p=0.501) cannot be a directional trade.

4. ``SideThrottle`` — persisted loss-streak suspension and per-strip
   same-direction concentration cap.  The routine tiers are lane-scoped
   (``{asset}:{side}``): one settled loss cautions the offending lane
   (+margin for one 15-min window), two consecutive same-lane losses inside
   60 minutes suspend that lane for 60 minutes.  The epoch tier stays
   global: three consecutive same-side losses anywhere suspend the whole
   side until manual review or the next policy epoch — that is systemic
   directional evidence, not a lane problem.
   ``data/directional_throttle.json`` is written atomically (tmp + replace).

Adverse-selection conditioning lives in
``current_build_provisional.adverse_selection_reserve_cents`` (regime-aware
signature added in the same change); this module supplies the regime label it
consumes and the min-sample countertrend gate ``countertrend_lane_block``.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import logging

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Policy epoch
# ---------------------------------------------------------------------------

POLICY_EPOCH: str = os.environ.get("MERID_POLICY_EPOCH", "post_drawdown_2026-10-01")

_REGIME_ASSETS = ("BTC", "ETH", "SOL", "XRP", "DOGE")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


def directional_regime_enabled() -> bool:
    return _env_flag("MERID_DIRECTIONAL_REGIME_ENABLED", True)


# ---------------------------------------------------------------------------
# Cross-asset regime state
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DirectionalRegime:
    """Shared cross-asset directional state for one decision tick."""

    label: str  # NEUTRAL | RALLY_CONFIRMED | RALLY_WEAKENING | SELL_OFF_CONFIRMED | SELL_OFF_WEAKENING
    breadth60_pos: int
    breadth60_total: int
    btc_r60: Optional[float]
    asset_r60: Dict[str, Optional[float]]
    ts: float
    reason: str = ""
    score: float = 0.0       # EMA of the instant directional vote [-1, 1]
    up_ticks: int = 0        # consecutive rally-aligned observations
    down_ticks: int = 0      # consecutive selloff-aligned observations
    # Seconds the current label has been in force (ts - label_since_ts).
    # None when the state carries no transition timestamp (cold start or
    # hysteresis disabled) — persistence gates must treat None as unknown,
    # not as a fresh flip.
    label_age_s: Optional[float] = None


def _min_breadth_assets() -> int:
    return _env_int("MERID_REGIME_BREADTH_MIN_ASSETS", 4)


def regime_hysteresis_enabled() -> bool:
    return _env_flag("MERID_REGIME_HYSTERESIS_ENABLED", True)


def _regime_state_path() -> str:
    return os.environ.get(
        "MERID_DIRECTIONAL_REGIME_STATE_PATH",
        "data/directional_regime_state.json",
    )


def _regime_lambda() -> float:
    return _env_float("MERID_REGIME_EMA_LAMBDA", 0.6)


def _regime_confirm_score() -> float:
    return _env_float("MERID_REGIME_CONFIRM_SCORE", 0.5)


def _regime_weaken_score() -> float:
    return _env_float("MERID_REGIME_WEAKEN_SCORE", 0.15)


def _regime_confirm_ticks() -> int:
    # 2026-10-16 audit: 57 label flips/hour with median CONFIRMED dwell of
    # ~22s — 2 ticks (~3s of aligned breadth) confirms mostly noise near the
    # boundary.  Require ~6s of unbroken alignment before calling a regime.
    return _env_int("MERID_REGIME_CONFIRM_TICKS", 4)


def _regime_min_tick_s() -> float:
    return _env_float("MERID_REGIME_MIN_TICK_S", 1.5)


def _regime_min_dwell_s() -> float:
    """Minimum seconds a *_CONFIRMED label must hold before it may collapse
    to NEUTRAL.  Whipsaw hysteresis: while younger than this the label
    demotes to the same-side *_WEAKENING (releasing protective blocks
    immediately) instead of forgetting the trend outright."""
    return _env_float("MERID_REGIME_MIN_DWELL_S", 30.0)


# A confirmed label may never flip directly to the opposite confirmed label —
# a hard reversal must decay through *_WEAKENING first, so one bad tick cannot
# both release the old trend's blocks and arm the opposite side's at once.
_CONFIRMED_TO_WEAKENING = {
    "RALLY_CONFIRMED": "RALLY_WEAKENING",
    "SELL_OFF_CONFIRMED": "SELL_OFF_WEAKENING",
}
_CONFIRMED_OPPOSITE = {
    "RALLY_CONFIRMED": "SELL_OFF_CONFIRMED",
    "SELL_OFF_CONFIRMED": "RALLY_CONFIRMED",
}


def _regime_stale_s() -> float:
    return _env_float("MERID_REGIME_STATE_STALE_S", 600.0)


_REGIME_LOCK = threading.Lock()
_regime_cache: Tuple[float, Dict[str, Any]] = (0.0, {})


def _default_regime_state() -> Dict[str, Any]:
    return {
        "epoch": POLICY_EPOCH,
        "score": 0.0,
        "up_ticks": 0,
        "down_ticks": 0,
        "label": "NEUTRAL",
        "last_ts": 0.0,
        # 0 = "no transition recorded" -> label age is unknown, never fresh.
        "label_since_ts": 0.0,
    }


def _load_regime_state(force: bool = False) -> Dict[str, Any]:
    """Persisted regime EMA state.  Epoch mismatches reset to the neutral
    prior.  Staleness is *not* checked here — the state's ``last_ts`` lives
    in the caller's clock domain (tests drive synthetic timestamps), so only
    ``_update_regime_state`` may compare it against the tick time."""
    global _regime_cache
    now = time.time()
    if not force and now - _regime_cache[0] < _THROTTLE_CACHE_TTL_S:
        return _regime_cache[1]
    path = _regime_state_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception:
        st = {}
    if not isinstance(st, dict) or st.get("epoch") != POLICY_EPOCH:
        st = _default_regime_state()
    for k, v in _default_regime_state().items():
        st.setdefault(k, v)
    _regime_cache = (now, st)
    return st


def _save_regime_state(st: Dict[str, Any]) -> None:
    path = _regime_state_path()
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".regime_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(st, fh, separators=(",", ":"))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        global _regime_cache
        _regime_cache = (time.time(), st)
    except Exception as exc:
        logger.debug("[REGIME] persist failed: %s", exc)


def _update_regime_state(
    instant_dir: int,
    btc_r60: Optional[float],
    ts: float,
) -> Dict[str, Any]:
    """Advance the persisted EMA at most once per ``MERID_REGIME_MIN_TICK_S``.

    ``compute_directional_regime`` is invoked several times inside one loop
    tick (once per asset's decision call plus the loop-level log).  Only the
    first observation inside a tick window may advance the score/counters;
    the rest reuse the stored state so one cycle cannot count as N ticks.
    """
    with _REGIME_LOCK:
        # 2026-11-04: check the tick window against the TTL-cached state
        # before paying for a forced disk read.  This runs once per asset
        # per eval on the uvicorn loop; the unconditional force=True made
        # every call re-read regime_state.json (~5 disk reads/eval cycle).
        st = _load_regime_state()
        if ts - float(st.get("last_ts") or 0.0) < _regime_min_tick_s():
            return st
        st = _load_regime_state(force=True)
        # Stale state (restart gap, clock jump): a hours-old confirmed label
        # must not carry into a fresh session — decay back to the prior.
        if ts - float(st.get("last_ts") or 0.0) > _regime_stale_s():
            st.update(_default_regime_state())
        elif ts - float(st.get("last_ts") or 0.0) < _regime_min_tick_s():
            return st
        lam = _regime_lambda()
        st["score"] = lam * float(st.get("score") or 0.0) + (1.0 - lam) * float(instant_dir)
        if instant_dir > 0:
            st["up_ticks"] = int(st.get("up_ticks") or 0) + 1
            st["down_ticks"] = 0
        elif instant_dir < 0:
            st["down_ticks"] = int(st.get("down_ticks") or 0) + 1
            st["up_ticks"] = 0
        else:
            # 2026-12-14: A neutral (zero-change) tick does NOT break an active
            # directional trend.  Zeroing down_ticks here caused chattering between
            # CONFIRMED and WEAKENING on every pause, repeatedly resetting the
            # 60s persistence timer and deadlocking the trend side.
            pass
        prev_label = str(st.get("label") or "NEUTRAL")
        score = float(st["score"])
        confirm = _regime_confirm_score()
        weaken = _regime_weaken_score()
        ticks = _regime_confirm_ticks()
        if st["up_ticks"] >= ticks and score >= confirm and (btc_r60 or 0.0) > 0:
            label = "RALLY_CONFIRMED"
        elif st["down_ticks"] >= ticks and score <= -confirm and (btc_r60 or 0.0) < 0:
            label = "SELL_OFF_CONFIRMED"
        elif prev_label in ("RALLY_CONFIRMED", "RALLY_WEAKENING") and score >= weaken:
            label = "RALLY_WEAKENING"
        elif prev_label in ("SELL_OFF_CONFIRMED", "SELL_OFF_WEAKENING") and score <= -weaken:
            label = "SELL_OFF_WEAKENING"
        else:
            label = "NEUTRAL"
        if prev_label in _CONFIRMED_TO_WEAKENING:
            weakening = _CONFIRMED_TO_WEAKENING[prev_label]
            label_age = ts - float(st.get("label_since_ts") or 0.0)
            if label == _CONFIRMED_OPPOSITE[prev_label]:
                label = weakening
            elif label == "NEUTRAL" and label_age < _regime_min_dwell_s():
                label = weakening
        if label != prev_label:
            # 2026-12-14: Do not reset the dwell timer on transitions between
            # CONFIRMED and WEAKENING in the same direction.  Doing so restarted
            # the 60s trend_regime_fresh freeze on every micro-wobble inside an
            # ongoing selloff or rally.
            _same_dir = (
                (prev_label in ("SELL_OFF_CONFIRMED", "SELL_OFF_WEAKENING") and label in ("SELL_OFF_CONFIRMED", "SELL_OFF_WEAKENING"))
                or (prev_label in ("RALLY_CONFIRMED", "RALLY_WEAKENING") and label in ("RALLY_CONFIRMED", "RALLY_WEAKENING"))
            )
            if not _same_dir or not float(st.get("label_since_ts") or 0.0):
                st["label_since_ts"] = ts
        st["label"] = label
        st["last_ts"] = ts
        _save_regime_state(st)
        return st


def compute_directional_regime(
    feature_snapshot: Any,
    now: Optional[float] = None,
) -> DirectionalRegime:
    """Build the shared regime state from a per-tick ``FeatureSnapshot``.

    Uses each asset's ``rti_return_60s`` (the CF Benchmarks settlement index,
    the same stream that settles the contract).  Assets with missing or
    ineligible RTI data are excluded from breadth and counted in
    ``breadth60_total`` so the gate degrades honestly instead of blocking on
    missing data.

    With ``MERID_REGIME_HYSTERESIS_ENABLED`` (default on) the label is the
    output of a decayed confidence score ``R_t = λ·R_{t-1} + (1-λ)·vote``
    rather than the per-tick vote alone: a confirmed state requires
    ``MERID_REGIME_CONFIRM_TICKS`` consecutive aligned observations and a
    score beyond ``MERID_REGIME_CONFIRM_SCORE``; it decays through
    ``*_WEAKENING`` before returning to ``NEUTRAL``.  This prevents a single
    breadth flicker from toggling the countertrend prohibition.
    """
    ts = now or time.time()
    asset_r60: Dict[str, Optional[float]] = {}
    n_pos = n_total = 0
    btc_r60: Optional[float] = None
    for asset in _REGIME_ASSETS:
        r60: Optional[float] = None
        try:
            sl = (feature_snapshot.by_asset or {}).get(asset)
        except Exception:
            sl = None
        if sl is not None:
            try:
                r60 = (sl.rti_returns or {}).get("rti_return_60s")
            except Exception:
                r60 = None
            if r60 is not None:
                try:
                    r60 = float(r60)
                    if not math.isfinite(r60):
                        r60 = None
                except (TypeError, ValueError):
                    r60 = None
            if r60 is not None and not getattr(sl, "rti_execution_eligible", True):
                r60 = None
        asset_r60[asset] = r60
        if r60 is not None:
            n_total += 1
            if r60 > 0:
                n_pos += 1
        if asset == "BTC":
            btc_r60 = r60

    min_assets = _min_breadth_assets()
    label = "NEUTRAL"
    reason = "insufficient_rti_breadth" if n_total < min_assets else "mixed"
    instant_dir = 0
    if n_total >= min_assets:
        if n_pos >= 4 and (btc_r60 or 0.0) > 0:
            label = "RALLY_CONFIRMED"
            instant_dir = 1
            reason = f"breadth60={n_pos}/{n_total} btc_r60={btc_r60:+.5f}"
        elif n_pos <= n_total - 4 and (btc_r60 or 0.0) < 0:
            label = "SELL_OFF_CONFIRMED"
            instant_dir = -1
            reason = f"breadth60={n_pos}/{n_total} btc_r60={btc_r60:+.5f}"

    score = 0.0
    up_ticks = down_ticks = 0
    label_age_s: Optional[float] = None
    if regime_hysteresis_enabled():
        st = _update_regime_state(instant_dir, btc_r60, ts)
        label = str(st.get("label") or "NEUTRAL")
        score = float(st.get("score") or 0.0)
        up_ticks = int(st.get("up_ticks") or 0)
        down_ticks = int(st.get("down_ticks") or 0)
        _since = float(st.get("label_since_ts") or 0.0)
        if _since > 0.0 and ts >= _since:
            label_age_s = ts - _since
        reason = (
            f"{reason} score={score:+.3f} up={up_ticks} down={down_ticks}"
            + (
                f" label_age={label_age_s:.0f}s"
                if label_age_s is not None
                else ""
            )
        )

    return DirectionalRegime(
        label=label,
        breadth60_pos=n_pos,
        breadth60_total=n_total,
        btc_r60=btc_r60,
        asset_r60=asset_r60,
        ts=ts,
        reason=reason,
        score=score,
        up_ticks=up_ticks,
        down_ticks=down_ticks,
        label_age_s=label_age_s,
    )


def _deep_itm_z() -> float:
    return _env_float("MERID_REGIME_DEEP_ITM_Z", 0.6)


def regime_entry_block(
    regime: Optional[DirectionalRegime],
    side: str,
    zscore: Optional[float],
    *,
    allow_deep_itm_exemption: bool = True,
) -> Optional[str]:
    """Countertrend side block.

    A countertrend entry (NO into a confirmed rally, YES into a confirmed
    selloff) is rejected unless the contract is already deep-ITM on the held
    side (|z| >= deep_itm_z with the safe sign), which is the only near-money
    exception that survived the loss audit.

    ``allow_deep_itm_exemption=False`` disables the deep-ITM carve-out for
    callers whose fill economics make the exemption unsafe.  The pinned-fav
    lane is the motivating case (2026-12-14 research): at the lane's 10-19:1
    payoff asymmetry, even a modest adverse drift over the remaining window
    shifts the true pin-hold probability below breakeven for any entry the
    market prices inside the lane band, because the market prices pins
    efficiently on average — the apparent edge in countertrend conditions
    is the driftless model's failure to price momentum, not a real
    discrepancy.  The exemption's z>=0.6 threshold (Phi=73%) is also far
    shallower than the lane's own pin filter (p>=0.85, z~1.04), so the
    exempt cohort was never genuinely "aligned with settlement" in the
    lane's own terms.  Documented countertrend pin-breaks (SOL NO@95 in a
    confirmed rally 2026-11-28; DOGE NO@87 settled YES 2026-11-18) were
    both inside the exempt cohort.
    """
    if regime is None or not directional_regime_enabled():
        return None
    deep = _deep_itm_z()
    z = zscore if (zscore is not None and math.isfinite(zscore)) else None
    if regime.label == "RALLY_CONFIRMED" and side == "no":
        if allow_deep_itm_exemption and z is not None and z <= -deep:
            return None  # deep-ITM NO is already aligned with settlement
        return "countertrend_no_rally_regime"
    if regime.label == "SELL_OFF_CONFIRMED" and side == "yes":
        if allow_deep_itm_exemption and z is not None and z >= deep:
            return None
        return "countertrend_yes_selloff_regime"
    return None


# ---------------------------------------------------------------------------
# Trend-side whipsaw guard (2026-10-16)
# ---------------------------------------------------------------------------
#
# The 60s hysteresis proves a regime *changed*; it does not prove the move
# still has room.  Both 2026-10-16 losses bought the trend side after the
# move was done: BTC NO @78c with z=5.9 (SELL_OFF_CONFIRMED, V-bottomed
# 47s later) and ETH NO during a NEUTRAL->SELL_OFF->RALLY->SELL_OFF label
# oscillation.  Three orthogonal, decision-time-only checks — label age,
# extension, and fast-leg divergence:

_TREND_SIDE_BY_LABEL = {
    "RALLY_CONFIRMED": "yes",
    "SELL_OFF_CONFIRMED": "no",
}


def trendside_guard_enabled() -> bool:
    return _env_flag("MERID_REGIME_TREND_GUARD_ENABLED", True)


def _trend_min_label_age_s() -> float:
    """Seconds a confirmed label must persist before trend-side entries."""
    return _env_float("MERID_REGIME_TREND_MIN_AGE_S", 15.0)


def _trend_extreme_z() -> float:
    """|z| beyond which paying a trend premium is exhaustion-buying."""
    return _env_float("MERID_REGIME_EXTREME_Z", 4.0)


def _trend_extreme_price_c() -> float:
    """Trend-side price (cents) above which the extension arm applies."""
    return _env_float("MERID_REGIME_EXTREME_PRICE_C", 60.0)


def _trend_bounce_frac() -> float:
    """Opposite-direction fast-leg return (fraction) that marks a reversal."""
    return _env_float("MERID_REGIME_BOUNCE_BP", 10.0) / 10000.0


def trendside_entry_block(
    regime: Optional[DirectionalRegime],
    side: str,
    zscore: Optional[float],
    price_cents: Optional[float] = None,
    rti_fast: Optional[float] = None,
    is_maker: bool = False,
) -> Optional[str]:
    """Trend-side entry guard — only arms on the *confirmed* trend side.

    Returns a veto reason when buying WITH the confirmed regime is the
    exhaustion/whipsaw case:

    * ``trend_regime_fresh`` — the label changed within
      ``MERID_REGIME_TREND_MIN_AGE_S`` (a just-flipped regime in a whipsaw
      tape is the reversal top/bottom, not the trend).  Resting maker bids
      (post-only/bid basis) provide passive liquidity at favorable prices
      and do not suffer the market-order chase cost, so they are exempt.
    * ``trend_extreme_extension`` — ``|z| >= MERID_REGIME_EXTREME_Z`` while
      paying >= ``MERID_REGIME_EXTREME_PRICE_C`` for the trend side (paying
      78c for a 5.9-sigma move is buying the completed move, not the trend).
    * ``trend_bounce_detected`` — the fastest RTI leg (10s/30s, caller
      supplied) has reversed against the regime direction by at least
      ``MERID_REGIME_BOUNCE_BP``; the driftless model cannot see the
      V-bottom, the tape can.

    Non-confirmed labels and the countertrend side are untouched — those
    are handled by ``regime_entry_block``.  Missing label_age / z / fast
    leg degrade to no-block for that arm only.
    """
    if regime is None or not directional_regime_enabled():
        return None
    if not trendside_guard_enabled():
        return None
    trend_side = _TREND_SIDE_BY_LABEL.get(regime.label)
    if trend_side is None or side != trend_side:
        return None

    # Arm 1 — regime persistence: a just-confirmed label is unproven for taker crosses.
    #
    # 2026-12-18 (lane-cohort exemption): entries priced inside an armed
    # lane's validated band are exempt from the freshness arm.  The arm is
    # an unvalidated texture overlay on lane cohorts whose edge was measured
    # *inclusive* of fresh-regime entries — and its selection is inverted
    # for them: it can only fire in the first ``min_age`` seconds after
    # confirmation, i.e. exactly when the momentum alignment behind a
    # trend-side lane entry is strongest (a selloff-confirmed cheap_no NO
    # entry is transiting the band with the move, not fading it).  Stale
    # confirmed trends — where exhaustion actually lives — never fire it.
    # The confirmation hysteresis (sustained score + consecutive ticks +
    # dwell) already exists to filter false flips; a second unmeasured 60s
    # freeze on top of it double-gates the same whipsaw concern.  Arms 2/3
    # (extreme extension, fast-leg reversal) target disjoint loss patterns
    # and bind lanes unchanged.  Generic non-lane flow keeps the arm.
    # Rollback: MERID_REGIME_TREND_FRESH_LANE_EXEMPT=0.
    age = getattr(regime, "label_age_s", None)
    min_age = _trend_min_label_age_s()
    if not is_maker and age is not None and min_age > 0.0 and age < min_age:
        _lane_owned = False
        if _env_flag("MERID_REGIME_TREND_FRESH_LANE_EXEMPT", True) and price_cents is not None:
            try:
                from merid.prediction import drift_lane as _dl_tf
                _pxf = float(price_cents)
                _lane_owned = bool(
                    (side == "no" and _dl_tf.cheap_no_enabled() and _dl_tf.cheap_no_band_match(_pxf))
                    or (_dl_tf.drift_enabled() and _dl_tf.drift_band_match(_pxf))
                    or (pinned_fav_enabled() and pinned_fav_band_match(_pxf))
                )
            except Exception:
                _lane_owned = False
        if not _lane_owned:
            return (
                f"trend_regime_fresh:{regime.label}:age={age:.0f}s"
                f"<min={min_age:.0f}s"
            )

    # Arm 2 — extreme extension: paying up for an already-exhausted move.
    z = zscore if (zscore is not None and math.isfinite(zscore)) else None
    if (
        z is not None
        and abs(z) >= _trend_extreme_z()
        and price_cents is not None
        and float(price_cents) >= _trend_extreme_price_c()
    ):
        return (
            f"trend_extreme_extension:z={z:+.2f}"
            f" price={float(price_cents):.0f}c"
        )

    # Arm 3 — fast-leg divergence: the short-horizon return has reversed
    # against the 60s regime direction (V-bottom/blow-off-top signature).
    if rti_fast is not None and math.isfinite(rti_fast):
        thr = _trend_bounce_frac()
        if regime.label == "SELL_OFF_CONFIRMED" and rti_fast >= thr:
            return (
                f"trend_bounce_detected:r_fast={rti_fast:+.5f}"
            )
        if regime.label == "RALLY_CONFIRMED" and rti_fast <= -thr:
            return (
                f"trend_bounce_detected:r_fast={rti_fast:+.5f}"
            )
    return None


# ---------------------------------------------------------------------------
# Reversal-scalp lane (2026-11-08)
# ---------------------------------------------------------------------------
#
# The trend-side whipsaw guard above treats the confirmed-regime + opposite
# fast-leg signature purely as a *veto*: a V-bottomed selloff or a
# blow-off-topped rally blocks the exhausted trend side but the countertrend
# side remains vetoed by ``regime_entry_block`` /
# ``countertrend_lane_block`` — so the system sat out exactly the moments
# where momentum had measurably flipped.  External evidence agrees the
# salvage is real but conditional: naive momentum-following loses after
# fees (Windmill 2026-10: -3.35c/contract pooled), while momentum entries
# restricted to a strong confirmed move, a mid-window TTE, and a bounded
# price are the cohort that measured positive.  The lane therefore admits
# the *countertrend* side only when all of:
#
#   * the regime is ``*_CONFIRMED`` and the caller-side is the side the
#     countertrend veto would block (``reversal_scalp_match``),
#   * the fast RTI leg has reversed against the regime by at least
#     ``MERID_REVERSAL_MIN_BOUNCE_BP`` (default 15bp — strictly stronger
#     than the 10bp trend-guard veto arm, so admission requires the bounce
#     to be established, not just present),
#   * the executable own-side price is inside the lane band (defaults
#     5-60c: a reversal candidate still cheap enough to carry the scalp's
#     asymmetric payoff; >=60c means the flip is already priced in),
#   * TTE is inside ``MERID_REVERSAL_TTE_{LO,HI}_S`` (defaults 120-600s —
#     the measured late-convergence window; earlier bounces are noise and
#     sub-2-minute books are liquidity-collapsed), and
#   * reserve-stacked net EV clears ``MERID_REVERSAL_MIN_EV_CENTS``.
#
# The lane exempts ONLY the countertrend regime veto, the countertrend
# cold-start lane, conviction, and the generic price cap (its own band is
# stricter).  Depth, tail guard, evidence, side throttle, book flow, the
# coin-flip veto, the trend-side guard, and the counter-model veto (unless
# explicitly exempted by the caller lane semantics) all still bind.
# ``decision_lane="reversal_scalp"`` keeps its fills/vetoes in a separate
# evidence pool; built OFF (``MERID_REVERSAL_SCALP_ENABLED=0``) so enabling
# stays a measured operator decision.


def reversal_scalp_enabled() -> bool:
    return _env_flag("MERID_REVERSAL_SCALP_ENABLED", False)


def _rev_min_bounce_frac() -> float:
    # Stronger than the 10bp trend-guard veto arm by default: a 10bp bounce
    # vetoes the trend side; >=15bp is the admission-grade flip.
    return _env_float("MERID_REVERSAL_MIN_BOUNCE_BP", 15.0) / 10000.0


def _rev_price_lo() -> float:
    return _env_float("MERID_REVERSAL_PRICE_LO_CENTS", 50.0)


def _rev_price_hi() -> float:
    return _env_float("MERID_REVERSAL_PRICE_HI_CENTS", 60.0)


def _rev_min_tte() -> float:
    return _env_float("MERID_REVERSAL_MIN_TTE_S", 120.0)


def _rev_max_tte() -> float:
    return _env_float("MERID_REVERSAL_MAX_TTE_S", 600.0)


def _rev_min_ev_cents() -> float:
    return _env_float("MERID_REVERSAL_MIN_EV_CENTS", 1.0)


def reversal_scalp_match(
    side: str,
    regime: Optional[DirectionalRegime],
    rti_fast: Optional[float],
) -> bool:
    """Arm condition — flag-independent, like ``pinned_fav_band_match``.

    True when the regime is confirmed AND ``side`` is the countertrend side
    AND the fast RTI leg has reversed against the regime by at least the
    admission bounce.  ``compute_trade_decision`` consults this
    unconditionally so a matched-but-disarmed candidate records the
    ``reversal_scalp_disabled`` label for the near-miss cohort.
    """
    if regime is None or rti_fast is None or not math.isfinite(rti_fast):
        return False
    thr = _rev_min_bounce_frac()
    if regime.label == "SELL_OFF_CONFIRMED" and side == "yes":
        return rti_fast >= thr
    if regime.label == "RALLY_CONFIRMED" and side == "no":
        return rti_fast <= -thr
    return False


def reversal_scalp_block(
    price_cents: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
) -> Optional[str]:
    """Strict economics gate for a matched reversal-scalp candidate.

    Applies only when ``reversal_scalp_match`` already holds; each failure
    names the violated condition.  Missing price/EV/TTE fail closed — a
    momentum scalp with an unmeasurable cost basis is a veto, not a pass.
    """
    if not reversal_scalp_enabled():
        return None
    px = _finite_or_none(price_cents)
    if px is None or not (_rev_price_lo() <= px <= _rev_price_hi()):
        return (
            f"reversal_scalp_price:{px if px is not None else 'none'}"
            f"_outside_{_rev_price_lo():.0f}-{_rev_price_hi():.0f}c"
        )
    tte = _finite_or_none(tte_seconds)
    if tte is None or not (_rev_min_tte() <= tte <= _rev_max_tte()):
        return (
            f"reversal_scalp_tte:{tte if tte is not None else 'none'}"
            f"_outside_{_rev_min_tte():.0f}-{_rev_max_tte():.0f}s"
        )
    ev = _finite_or_none(net_ev_cents)
    if ev is None or ev < _rev_min_ev_cents():
        return (
            f"reversal_scalp_low_ev:{ev if ev is not None else 'none'}"
            f"<{_rev_min_ev_cents():.1f}c"
        )
    return None


_CONVICTION_DEFAULTS = {"BTC": 0.06, "ETH": 0.06, "SOL": 0.07, "XRP": 0.07, "DOGE": 0.08}


def conviction_min_distance(asset: str) -> float:
    default = _CONVICTION_DEFAULTS.get(str(asset).upper(), 0.07)
    return _env_float(f"MERID_CONVICTION_MIN_DIST_{str(asset).upper()}", default)


def conviction_enabled() -> bool:
    return _env_flag("MERID_CONVICTION_GATE_ENABLED", True)


def conviction_block_reason(asset: str, p_selected: Optional[float]) -> Optional[str]:
    """|p_cal - 0.5| must clear the per-asset floor.  A coin-flip read is not
    directional edge — BTC NO at p=0.501 (fill 42c, -42c) is the canonical
    violation."""
    if not conviction_enabled() or p_selected is None:
        return None
    delta = conviction_min_distance(asset)
    dist = abs(float(p_selected) - 0.5)
    if dist < delta:
        return "low_conviction"
    return None


# ---------------------------------------------------------------------------
# Book-flow confirmation for passive entries
# ---------------------------------------------------------------------------

def bookflow_enabled() -> bool:
    return _env_flag("MERID_BOOKFLOW_GATE_ENABLED", True)


def _bookflow_imb_block() -> float:
    return _env_float("MERID_BOOKFLOW_IMB_BLOCK", 0.20)


def _bookflow_exempt_min_price_cents() -> float:
    return _env_float("MERID_BOOKFLOW_EXEMPT_MIN_PRICE_CENTS", 101.0)


def bookflow_block_reason(
    feature_snapshot: Any,
    asset: str,
    side: str,
    held_price_cents: Optional[float] = None,
) -> Optional[str]:
    """Require book-flow confirmation for resting entries.

    A passive NO bid must not rest while YES-side book pressure dominates
    (book_imbalance_yes > imb_block) — that is the signature of being picked
    off into the move.  Missing features degrade to no-block (the regime and
    conviction gates still apply); the feature_missing_reasons telemetry on
    the slice records why.

    2026-10-14 (veto counterfactual): the pick-off signal is measured on a
    ~5s adverse-move horizon, but these entries ride to settlement — at held
    prices >=50c the veto forfeited +2.1..+4.4c/tr over ~4.4k settled
    candidates while it saved -0.7..-7.7c/tr below 50c.  Scope the veto to
    the cheap entries where it actually protects; ``held_price_cents`` >=
    the exempt floor skips it.
    """
    if not bookflow_enabled() or feature_snapshot is None:
        return None
    if (
        held_price_cents is not None
        and math.isfinite(float(held_price_cents))
        and float(held_price_cents) >= _bookflow_exempt_min_price_cents()
    ):
        return None
    try:
        sl = (feature_snapshot.by_asset or {}).get(str(asset).upper())
    except Exception:
        sl = None
    if sl is None:
        return None
    imb = _bookflow_imb_block()
    if side == "no":
        yes_imb = getattr(sl, "book_imbalance_yes", None)
        if yes_imb is not None and math.isfinite(float(yes_imb)) and float(yes_imb) > imb:
            return "bookflow_yes_pressure"
    elif side == "yes":
        no_imb = getattr(sl, "book_imbalance_no", None)
        if no_imb is not None and math.isfinite(float(no_imb)) and float(no_imb) > imb:
            return "bookflow_no_pressure"
    return None


# ---------------------------------------------------------------------------
# Conditional adverse-selection sample gate
# ---------------------------------------------------------------------------

def countertrend_min_markouts() -> int:
    return _env_int("MERID_ASR_COUNTERTREND_MIN_MARKOUTS", 20)


def momentum_countertrend_block(
    side: str,
    rti_returns: Optional[Dict[str, Any]],
    asset: Optional[str] = None,
) -> Optional[str]:
    """Veto entries that fade clear short-horizon spot momentum.

    15m crypto binaries are momentum-dominated: a side that bets against a
    confirmed short-horizon move is the documented losing cohort, and the
    drift-blind Bachelier probability cannot see it (drift is shrunk to
    zero).  The cross-asset ``directional_regime`` is breadth-based, so a
    single asset dumping inside a NEUTRAL tape still produces countertrend
    fills.  This gate reads the asset's OWN RTI returns and vetoes the
    fade side on the normal admission path only — lane-qualified paths
    (pf / drift / cheap / reversal) keep their own momentum contracts.

    Uses the same weighted RTI-return stack as the velocity signal
    (``MERID_MOMENTUM_WEIGHTS`` order over the 10/30/60s windows).  Requires
    the weighted momentum to clear ``MERID_CBP_MOMENTUM_VETO_MIN_MOM`` AND
    at least two of the three windows to agree in sign, so a single-tick
    spike cannot veto.  ``side='yes'`` is vetoed on a down-move, ``'no'``
    on an up-move; the trend-aligned side is never blocked by this gate.
    """
    if not _env_flag("MERID_CBP_MOMENTUM_VETO_ENABLED", True):
        return None
    if not rti_returns:
        return None
    side_l = str(side).lower()
    if side_l not in ("yes", "no"):
        return None

    def _f(key: str) -> Optional[float]:
        v = rti_returns.get(key)
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if math.isfinite(f) else None

    r10, r30, r60 = _f("rti_return_10s"), _f("rti_return_30s"), _f("rti_return_60s")
    vals = [v for v in (r10, r30, r60) if v is not None]
    if len(vals) < 2:
        return None
    wsum = wtot = 0.0
    for w, v in ((0.2, r10), (0.3, r30), (0.5, r60)):
        if v is not None:
            wsum += w * v
            wtot += w
    if wtot <= 0:
        return None
    mom = wsum / wtot
    thr = _env_float("MERID_CBP_MOMENTUM_VETO_MIN_MOM", 0.0010)
    if side_l == "yes" and mom <= -thr:
        agree = sum(1 for v in (r10, r30, r60) if v is not None and v < 0)
        if agree >= 2:
            return f"momentum_countertrend_yes_dump(mom={mom:.5f})"
    if side_l == "no" and mom >= thr:
        agree = sum(1 for v in (r10, r30, r60) if v is not None and v > 0)
        if agree >= 2:
            return f"momentum_countertrend_no_rip(mom={mom:.5f})"
    return None


def strike_orbiter_block(
    asset: Optional[str],
    strike_price: Optional[float],
    price_cents: Optional[float],
    seconds_to_expiry: Optional[float] = None,
) -> Optional[str]:
    """Veto favorite-side entries whose strike is being actively orbited.

    Loss class (2026-12-15 KXDOGE15M-2130 NO@90 x3.94ct settled YES by a
    0.0000026 photo-finish, -$3.55 — the session's largest loss): with 38s
    to close the settlement-convergence lane bought NO at 90c because the
    zero-drift banked-average model computed p_no 0.94-0.97.  The tape
    truth: DOGE had crossed the strike up (~02:26) and back down
    (~02:29:00) inside the prior four minutes — part of at least four
    crossings in seven minutes — and the final settlement minute printed
    a 1.6% high-low range around the strike.  The strike was a magnet,
    not a pin: the binary itself whipsawed 16c -> 98c in sixteen seconds
    before the entry.

    The settlement-averaging variance collapse (Strike15: sigma_eff shrinks
    ~(1-tau/60)^1.5/sqrt(3) as samples bank) is only valid for a diffusion
    that does not straddle the barrier.  When spot orbits the strike the
    contract is a knife-edge gamma coin-flip — and knife-edge NO entries
    are structurally worse than they look because ties settle YES
    ("at least" the strike, per the Kalshi rules).  A z-score computed
    from spot's instantaneous distance to the strike is meaningless in
    this regime: the distance was zero minutes ago and will be zero again.

    The measure is the direct one: count sign changes of (rti - strike)
    over the trailing ``MERID_ORBITER_WINDOW_S`` (default 240s).  A stable
    pin — the profitable final-minute cohort — has zero crossings; a
    failed trend has one; an orbiting strike has two or more.  Vetoes
    entries at or above ``MERID_ORBITER_MIN_PRICE_C`` (default 50c) when
    crossings >= ``MERID_ORBITER_MIN_CROSSINGS`` (default 2).  A second
    independent measure — the near-strike residence fraction (share of
    trailing ticks within ``MERID_ORBITER_NEAR_BP`` of the strike) —
    vetoes the same price zone when it reaches
    ``MERID_ORBITER_NEAR_FRAC_MAX`` even without literal crossings:
    near-strike chop can park on one side of the strike between
    straddles, and the contract is the same knife-edge coin-flip there
    (2026-12-15 XRP NO@60 death replay).  Cheaper entries are owned by
    the coinflip/midband gates; fail-open when tick history or the
    strike is missing.  Reversal/fade entries are exempt by construction
    at the binding site (the reversal lane's thesis IS the oscillation).
    """
    if not _env_flag("MERID_ORBITER_GUARD_ENABLED", True):
        return None
    try:
        price = float(price_cents) if price_cents is not None else float("nan")
    except (TypeError, ValueError):
        price = float("nan")
    try:
        tte = float(seconds_to_expiry) if seconds_to_expiry is not None else None
    except (TypeError, ValueError):
        tte = None

    def _fail_closed_required() -> bool:
        """Deep final-minute favorites may not ride an unverifiable strike path.

        Cheap exploratory entries can fail open when RTI history is absent;
        a >=90c binary inside the last minute cannot.  That is exactly the
        payoff shape where one photo-finish loss erases a long sequence of
        small winners, so missing path evidence is itself a veto.
        """
        if not _env_flag("MERID_ORBITER_FAIL_CLOSED_DEEP", True):
            return False
        if not math.isfinite(price) or price < _env_float(
            "MERID_ORBITER_FAIL_CLOSED_MIN_PRICE_C", 90.0
        ):
            return False
        return tte is not None and math.isfinite(tte) and tte <= _env_float(
            "MERID_ORBITER_FAIL_CLOSED_MAX_TTE_S", 60.0
        )

    fail_closed = _fail_closed_required()
    if not asset or strike_price is None or price_cents is None:
        return "strike_orbiter_unverified(no_strike_or_asset)" if fail_closed else None
    try:
        strike = float(strike_price)
    except (TypeError, ValueError):
        return "strike_orbiter_unverified(bad_strike)" if fail_closed else None
    if not (math.isfinite(strike) and strike > 0 and math.isfinite(price)):
        return "strike_orbiter_unverified(bad_inputs)" if fail_closed else None
    # 50c is the breakeven price of a literal coin flip before costs; the
    # old 55c floor left the 50-54.99c knife-edge pocket unguarded.
    max_tte = _env_float("MERID_ORBITER_MAX_TTE_S", 0.0)
    if max_tte > 0 and tte is not None and math.isfinite(tte) and tte > max_tte:
        return None
    if price < _env_float("MERID_ORBITER_MIN_PRICE_C", 50.0):
        return None
    try:
        from merid.data.cf_rti_adapter import get_rti_history
    except Exception:
        return "strike_orbiter_unverified(no_rti_adapter)" if fail_closed else None
    window_s = _env_float("MERID_ORBITER_WINDOW_S", 240.0)
    try:
        obs = get_rti_history(str(asset).upper(), max_age_s=window_s)
    except Exception:
        return "strike_orbiter_unverified(rti_history_error)" if fail_closed else None
    if not obs or len(obs) < 10:
        return "strike_orbiter_unverified(insufficient_rti_history)" if fail_closed else None
    min_crossings = int(_env_float("MERID_ORBITER_MIN_CROSSINGS", 3.0))
    # 2026-12-15 (XRP knife-edge death replay): near-strike residence
    # fraction.  The crossing counter above only sees literal straddles —
    # but KXXRP15M-26DEC151400-00 (NO@60, settled YES, -60c) died in a
    # window where spot oscillated +-10bp around the strike for minutes
    # WITHOUT necessarily printing literal sign flips on the sampled
    # ticks: the contract whipsawed 33c<->66c while the crossing count
    # stayed low because near-strike ticks cluster on one side between
    # crossings.  A favorite entry whose strike neighborhood is where
    # spot has spent most of the trailing window is buying a contested
    # knife-edge regardless of the literal crossing count — the z-score
    # at the entry instant is noise, not information.  The measure is
    # scale-free: fraction of trailing-window ticks within
    # ``MERID_ORBITER_NEAR_BP`` (default 15bp) of the strike.  Vetoes
    # when that fraction reaches ``MERID_ORBITER_NEAR_FRAC_MAX``
    # (default 0.70).  Stable pins — the profitable converged cohort —
    # sit far from the strike the whole window and score ~0.
    near_bp = _env_float("MERID_ORBITER_NEAR_BP", 15.0)
    near_frac_max = _env_float("MERID_ORBITER_NEAR_FRAC_MAX", 0.70)
    crossings = 0
    last_sign = 0
    near_ticks = 0
    valid_ticks = 0
    first_ts = last_ts = None
    for o in obs:
        v = getattr(o, "value", None)
        try:
            vf = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(vf) or vf <= 0:
            continue
        valid_ticks += 1
        if abs(vf - strike) / strike * 10000.0 <= near_bp:
            near_ticks += 1
        ts = getattr(o, "source_ts_ms", None)
        if ts is not None:
            if first_ts is None:
                first_ts = int(ts)
            last_ts = int(ts)
        diff = vf - strike
        sign = 1 if diff > 0 else (-1 if diff < 0 else 0)
        if sign == 0:
            continue  # exact-strike prints neither reset nor extend a side
        if last_sign == 0:
            last_sign = sign
            continue
        if sign != last_sign:
            crossings += 1
            last_sign = sign
    near_frac = (near_ticks / valid_ticks) if valid_ticks else 0.0
    span_s = ((last_ts - first_ts) / 1000.0) if (first_ts and last_ts) else 0.0
    if crossings >= min_crossings:
        return (
            f"strike_orbiter(crossings={crossings},span={span_s:.0f}s,window={window_s:.0f}s)"
        )
    if valid_ticks >= 10 and near_frac >= near_frac_max:
        return (
            f"strike_orbiter_near(near_frac={near_frac:.2f},near_bp={near_bp:.0f},"
            f"span={span_s:.0f}s,window={window_s:.0f}s)"
        )
    return None


def rti_path_efficiency(
    asset: str,
    window_s: Optional[float] = None,
    sample_s: Optional[float] = None,
) -> Optional[float]:
    """Kaufman-style efficiency ratio of the asset's RTI path.

    ``|net log move| / sum(|log increments|)`` over the trailing
    ``window_s`` seconds, downsampled to ~``sample_s`` increments.  ER near
    1 = the path moved in a straight line (persistent trend); ER near 0 =
    oscillation with no net progress (chop).  Returns ``None`` when the
    tick history is unavailable or too thin — callers must fail open.

    Why this exists (2026-12-14, KXBTC15M-1845 NO@60 settled-0 replay):
    crypto mean-reverts at exactly this product's horizon — 90% of
    high-volume Binance pairs carry significant directional reversal at
    15-minute candles vs 2.7% of US equities (arXiv 2608.21888), with
    larger moves reversing harder (Ledger 2021).  In a no-persistence
    tape the driftless pin model's apparent edge at displacement extremes
    IS the mean-reversion premium the market prices and the model
    ignores.  The cross-asset breadth label cannot detect this: a 30-60s
    burst in chop "confirms" a trend that does not exist — the BTC-1845
    loss entry was admitted under SELL_OFF_CONFIRMED while the NO price
    oscillated 45->64->49->62 inside four minutes.

    Sampling guidance (intraday KER practice): short lookbacks on noisy
    ticks sit low on average, so the chop threshold must be tuned to the
    sampling, not copied from daily-bar lore.  At the defaults (300s
    window, 10s samples -> up to 30 increments) a random walk scores
    ~0.15, sustained trends 0.5+, mean-reverting chop below ~0.10.
    """
    try:
        from merid.data.cf_rti_adapter import get_rti_history
    except Exception:
        return None
    win = float(window_s if window_s is not None else _env_float("MERID_CHOP_ER_WINDOW_S", 300.0))
    step = float(sample_s if sample_s is not None else _env_float("MERID_CHOP_ER_SAMPLE_S", 10.0))
    if win <= 0 or step <= 0:
        return None
    try:
        obs = get_rti_history(str(asset).upper(), max_age_s=win)
    except Exception:
        return None
    if not obs or len(obs) < 4:
        return None
    # Downsample: keep the first observation, then the first observation
    # at least ``step`` seconds after the previously kept one.
    pts: List[Tuple[float, float]] = []
    last_kept_ms: Optional[int] = None
    for o in obs:
        ts = getattr(o, "source_ts_ms", None)
        px = getattr(o, "value", None)
        if ts is None or px is None:
            continue
        try:
            pxf = float(px)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pxf) or pxf <= 0:
            continue
        if last_kept_ms is None or (int(ts) - last_kept_ms) >= int(step * 1000):
            pts.append((float(ts), pxf))
            last_kept_ms = int(ts)
    if len(pts) < 8:
        return None
    logs = [math.log(p) for _, p in pts]
    net = abs(logs[-1] - logs[0])
    gross = 0.0
    for i in range(1, len(logs)):
        gross += abs(logs[i] - logs[i - 1])
    if gross <= 0:
        return None
    return net / gross


def spike_pin_entry_block(
    side: str,
    price_cents: Optional[float],
    rti_returns: Optional[Dict[str, Any]],
    regime: Optional[DirectionalRegime],
    *,
    asset: Optional[str] = None,
) -> Optional[str]:
    """Veto high-price favorite entries whose pin was freshly spike-created
    in an unconfirmed tape.

    Loss class (2026-12-14 KXBTC15M 1730 YES@85c, settled 0, -85c): the
    binary ran 45c -> 85c in six minutes of choppy tape (regime oscillating
    SELL_OFF/RALLY, NEUTRAL at entry), the driftless pin model priced the
    fresh displacement at face value (p_cal 0.885 vs market 85-86c), the
    maker bid filled at the exact peak 11s after posting, and the
    underlying mean-reverted through the strike inside the final 7
    minutes.  The taker path had rejected the same candidate 0.65s
    earlier (-0.23c net at the ask) — the entire admission was 1c of
    maker spread credit on an adversely-conditioned fill.

    The driftless pin probability is only meaningful when the current
    displacement is *stable*.  A pin created by a fast move in the last
    few minutes carries the move's own reversal variance, and the
    asymmetric payoff at >=80c (risking ~5x the reward) cannot tolerate
    it.  The cross-asset regime guard cannot catch this structurally: the
    60s breadth label oscillates back to NEUTRAL exactly at spike peaks —
    the move is too fresh to confirm — which is when reversal risk is
    highest (in the loss window the label flipped SELL_OFF_CONFIRMED ->
    RALLY_CONFIRMED -> NEUTRAL within 90s of entry).

    Veto when ALL of:

      * entry price is in a covered tier:
        - >= ``MERID_SPIKE_PIN_MIN_PRICE_C`` (default 80c) — the
          asymmetric-favorite zone where reversal variance is
          unaffordable at any tape quality; or
        - >= ``MERID_SPIKE_PIN_CHOP_PRICE_LO_C`` (default 55c) when the
          RTI path efficiency is measurably low — the chop tier added
          for the 2026-12-14 KXBTC15M-1845 NO@60 settled-0 loss (-60c):
          same spike-peak anatomy as BTC-1730 but mid-band, in a tape
          where NO oscillated 45->64->49->62 inside four minutes.  The
          entry was exempted from every guard by a SELL_OFF_CONFIRMED
          label that was really a 30-60s noise burst — in chop the
          breadth label "confirms" trends that do not exist.  Crypto
          mean-reverts at exactly this product's horizon (90% of
          high-volume Binance pairs carry significant 15-minute
          directional reversal — arXiv 2608.21888 — and larger moves
          reverse harder, Ledger 2021), so in a no-persistence tape the
          driftless model's apparent edge at a displacement extreme IS
          the mean-reversion premium the market prices and the model
          ignores;
      * the pin-direction fast leg (agreement-weighted 30/60/120s
        momentum in the direction that created the displacement) clears
        ``MERID_SPIKE_PIN_MIN_MOM`` (default 15bp) with at least two of
        the three windows agreeing in sign;
      * the cross-asset regime is NOT confirmed in the pin direction —
        a confirmed trend is the trend_yes_hi / drift lanes' own
        admission contract, where sustained breadth-backed flow
        genuinely supports the pin.  The confirmation is only honored
        when the path efficiency does not contradict it: a "confirmed"
        label sitting on measurably low ER (chop) is hollow and does
        not exempt.

    Quiet-tape pins (small momentum legs), sub-55c entries,
    spike-created entries in measurably persistent tapes (the XRP
    sustained-selloff winners), and countertrend/fade entries (momentum
    against the pin — reversal_scalp included) are structurally
    untouched.  ER is fail-open: no tick history -> no chop-tier veto.
    Applies to maker and taker bases alike: the toxicity is the entry
    itself, not the order type.
    """
    if not _env_flag("MERID_SPIKE_PIN_GUARD_ENABLED", True):
        return None
    if price_cents is None:
        return None
    try:
        price = float(price_cents)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price):
        return None
    asym_lo = _env_float("MERID_SPIKE_PIN_MIN_PRICE_C", 80.0)
    chop_lo = _env_float("MERID_SPIKE_PIN_CHOP_PRICE_LO_C", 55.0)
    if price < chop_lo:
        return None
    if not rti_returns:
        return None
    side_l = str(side).lower()
    if side_l not in ("yes", "no"):
        return None

    def _f(key: str) -> Optional[float]:
        v = rti_returns.get(key)
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if math.isfinite(f) else None

    r30 = _f("rti_return_30s")
    r60 = _f("rti_return_60s")
    r120 = _f("rti_return_120s")
    vals = [v for v in (r30, r60, r120) if v is not None]
    if len(vals) < 2:
        return None
    wsum = wtot = 0.0
    for w, v in ((0.2, r30), (0.3, r60), (0.5, r120)):
        if v is not None:
            wsum += w * v
            wtot += w
    if wtot <= 0:
        return None
    mom = wsum / wtot
    thr = _env_float("MERID_SPIKE_PIN_MIN_MOM", 0.0015)

    # 2026-12-15 (XRP NO@80 mean-reversion death replay): slow-bleed pin
    # signature.  The fast-leg test above only fires when the pin was
    # created by a burst inside the 30/60/120s windows — but
    # KXXRP15M-26DEC151215-15 (NO@80, settled YES, -80c) was created by a
    # PERSISTENT 10-minute bleed: XRP slid ~40bp 16:55->17:05 in a tape
    # whose contract price walked 45c->80c, and at the entry instant the
    # fast momentum had already zeroed at the bottom of the dip.  The
    # system bought the exact local extreme of a completed move; the
    # mean-reversion rally over the next 6 minutes killed the position.
    # Crypto mean-reverts at exactly this horizon (arXiv 2608.21888), so
    # a pin created by cumulative displacement carries the same reversal
    # variance as a spiked one regardless of how fast the move arrived.
    # The measure: cumulative log return over the trailing
    # ``MERID_SPIKE_PIN_BLEED_WINDOW_S`` (default 300s) from the RTI tick
    # history.  When the pin-direction bleed clears
    # ``MERID_SPIKE_PIN_BLEED_MIN_MOVE`` (default 20bp) it substitutes
    # for the fast-leg signature below.  The confirmed-trend exemption
    # still applies — sustained breadth-backed flow is the trend lanes'
    # own contract — and fail-open when tick history is unavailable.
    bleed_window_s = _env_float("MERID_SPIKE_PIN_BLEED_WINDOW_S", 300.0)
    bleed_min = _env_float("MERID_SPIKE_PIN_BLEED_MIN_MOVE", 0.002)
    bleed_ret: Optional[float] = None
    if asset:
        try:
            from merid.data.cf_rti_adapter import get_rti_history as _grh
            _obs = _grh(str(asset).upper(), max_age_s=bleed_window_s)
        except Exception:
            _obs = None
        if _obs and len(_obs) >= 4:
            _first_px = _last_px = None
            for _o in _obs:
                _v = getattr(_o, "value", None)
                try:
                    _vf = float(_v)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(_vf) or _vf <= 0:
                    continue
                if _first_px is None:
                    _first_px = _vf
                _last_px = _vf
            if _first_px and _last_px and _first_px > 0:
                bleed_ret = math.log(_last_px / _first_px)

    label = getattr(regime, "label", None) if regime is not None else None

    # Path efficiency is computed lazily — only once the spike signature
    # is otherwise established — and only when the caller supplied the
    # asset.  ``er=None`` means unknown (fail open everywhere below).
    def _er() -> Optional[float]:
        if not asset:
            return None
        try:
            return rti_path_efficiency(str(asset).upper())
        except Exception:
            return None

    def _veto_tier(er: Optional[float]) -> Optional[str]:
        """Return the tier stem when the entry is covered, else None.

        >= ``asym_lo``: covered unconditionally (asymmetry tier).
        ``chop_lo``..``asym_lo``: covered only when ER is measurably low
        (chop tier) — trending tapes keep their continuation entries.
        """
        if price >= asym_lo:
            return "asym"
        if er is not None and er < _env_float("MERID_CHOP_ER_MAX", 0.25):
            return "chop"
        return None

    def _confirmed_exempts(confirm_label: str, er: Optional[float]) -> bool:
        if label != confirm_label:
            return False
        if price >= asym_lo:
            # At asymmetry-tier prices a "confirmed" label on measurably
            # low path efficiency is hollow — chop confirming noise.
            if er is not None and er < _env_float("MERID_CHOP_ER_MAX", 0.25):
                return False
            return True
        # Chop tier: the veto only fires when ER is measurably low, which
        # already contradicts the confirmation — no exemption.
        return False

    if side_l == "yes":
        # YES pin = up displacement; a strong up-leg created it — either a
        # fast burst (agreement-weighted fast windows) or a cumulative
        # slow bleed over the trailing minutes.
        fast_sig = mom >= thr and sum(
            1 for v in (r30, r60, r120) if v is not None and v > 0
        ) >= 2
        bleed_sig = bleed_ret is not None and bleed_ret >= bleed_min
        if not (fast_sig or bleed_sig):
            return None
        er = _er()
        tier = _veto_tier(er)
        if tier is None:
            return None
        if _confirmed_exempts("RALLY_CONFIRMED", er):
            return None  # confirmed-trend pin — the trend lanes' own contract
        er_txt = f",er={er:.2f}" if er is not None else ""
        sig_txt = "bleed" if (bleed_sig and not fast_sig) else "spike"
        return (
            f"spike_created_yes_pin(mom={mom:+.5f},regime={label or 'none'},tier={tier}{er_txt},sig={sig_txt})"
        )
    # NO pin = down displacement; a strong down-leg created it.
    fast_sig = mom <= -thr and sum(
        1 for v in (r30, r60, r120) if v is not None and v < 0
    ) >= 2
    bleed_sig = bleed_ret is not None and bleed_ret <= -bleed_min
    if not (fast_sig or bleed_sig):
        return None
    er = _er()
    tier = _veto_tier(er)
    if tier is None:
        return None
    if _confirmed_exempts("SELL_OFF_CONFIRMED", er):
        return None  # confirmed-trend pin
    er_txt = f",er={er:.2f}" if er is not None else ""
    sig_txt = "bleed" if (bleed_sig and not fast_sig) else "spike"
    return (
        f"spike_created_no_pin(mom={mom:+.5f},regime={label or 'none'},tier={tier}{er_txt},sig={sig_txt})"
    )


def countertrend_lane_block(
    asset: str,
    side: str,
    regime: Optional[DirectionalRegime],
    zscore: Optional[float] = None,
) -> Optional[str]:
    """No passive countertrend entry until the lane has measured its cost.

    ``MERID_ASR_COUNTERTREND_MIN_MARKOUTS`` (default 20) current-build
    post-only markouts on (asset, side) tagged with the current regime are
    required before a rally-NO / selloff-YES lane opens.  Counts marks
    regardless of fill — an unfilled resting order that never got picked off
    is itself evidence the context is not toxic.

    Deep-ITM countertrend holds are exempt under the same |z| rule
    ``regime_entry_block`` uses: at 82c+ the held side is already aligned
    with settlement, which is the audited-safe class — and markout samples
    only accrue from orders this lane admits, so a cold-start veto on the
    deep-ITM cohort can never clear itself (2026-10-25 forfeiture audit:
    DOGE/ETH/SOL n=0 cohorts settled 89-99% wins at 82-84c, +12.8..+16.3c/tr).
    """
    if regime is None or not directional_regime_enabled():
        return None
    want = None
    if regime.label == "RALLY_CONFIRMED" and side == "no":
        want = "RALLY_CONFIRMED"
    elif regime.label == "SELL_OFF_CONFIRMED" and side == "yes":
        want = "SELL_OFF_CONFIRMED"
    if want is None:
        return None
    z = zscore if (zscore is not None and math.isfinite(zscore)) else None
    if z is not None:
        deep = _deep_itm_z()
        if (
            (want == "RALLY_CONFIRMED" and z <= -deep)
            or (want == "SELL_OFF_CONFIRMED" and z >= deep)
        ):
            return None
    try:
        from merid.prediction import current_build_provisional as _cbp
        n = _cbp.regime_markout_sample_count(asset, side, want)
    except Exception:
        n = 0
    if n < countertrend_min_markouts():
        return f"countertrend_lane_cold_start(n={n})"
    return None


# ---------------------------------------------------------------------------
# Moneyness gate: skip true coin flips and extreme-price entries
# ---------------------------------------------------------------------------

def moneyness_gate_enabled() -> bool:
    return _env_flag("MERID_MONEYNESS_GATE_ENABLED", True)


def _moneyness_min_dist_bp() -> float:
    return _env_float("MERID_MONEYNESS_MIN_DIST_BP", 5.0)


def _moneyness_min_abs_z() -> float:
    return _env_float("MERID_MONEYNESS_MIN_ABS_Z", 0.5)


def moneyness_max_entry_price_cents(
    side: Optional[str] = None,
    asset: Optional[str] = None,
) -> float:
    """Per-side, per-asset entry price cap; falls back to the shared cap.

    2026-10-11 audit (live decision_audit, post-Oct-7 cap): NO entries at
    60-75c ran -9.49 USD on 64 fills (55% win, -15c avg) while NO <60c ran
    +2.06 on 157 — the NO fade tail is left-skewed at 60c+.  YES 60-75c
    ran +1.29 on 14, so the shared cap stays for YES.  XRP-NO loses in
    every sub-75c band (-9.54 on 60 fills, claimed-vs-realized gap 24c vs
    a 0.14c adverse-selection haircut), so per-asset overrides exist:
    ``MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_{SIDE}_{ASSET}``.
    """
    shared = _env_float("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS", 75.0)
    if side in ("yes", "no"):
        side_cap = _env_float(
            f"MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_{side.upper()}", shared
        )
        if asset:
            return _env_float(
                f"MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_{side.upper()}_{asset.upper()}",
                side_cap,
            )
        return side_cap
    return shared


def _finite_or_none(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _price_caps_master_enabled() -> bool:
    """2026-12-18 (operator directive): the blanket moneyness price caps and
    blocked bands are retired — lane cohort definitions, evidence floors,
    and bounded 1ct probe sizing govern admission now.  Default OFF;
    MERID_MONEYNESS_PRICE_CAPS_ENABLED=1 restores the legacy cap/band layer.
    """
    return os.environ.get(
        "MERID_MONEYNESS_PRICE_CAPS_ENABLED", "0"
    ).strip().lower() in ("1", "true", "yes", "on")


def moneyness_blocked_band_cents(
    side: Optional[str] = None,
    asset: Optional[str] = None,
) -> Optional[Tuple[float, float]]:
    """Optional toxic pocket inside the otherwise-allowed price range.

    2026-10-14 veto counterfactual (278k settled rejected candidates): a
    flat cap cannot express the measured structure — for the 50c-capped NO
    assets the 51-64c pocket ran -7.6..-14.7c/tr while 65-79c ran
    +7.0..+10.4c/tr, and the shapes are per-asset asymmetric (BTC-NO 80-84c
    toxic -17.2c/tr, ETH-NO positive through 89c).  The pocket lets the cap
    open over the profitable band while the measured-toxic slice stays
    blocked.  Override chain mirrors ``moneyness_max_entry_price_cents``:
    ``..._{SIDE}_{ASSET}`` -> ``..._{SIDE}`` -> shared.  Returns None when
    unset or degenerate.
    """
    if not _price_caps_master_enabled():
        return None
    side_u = str(side).upper() if side in ("yes", "no") else ""
    asset_u = str(asset).upper() if asset else ""

    def _band_env(part: str) -> Optional[float]:
        keys = []
        if side_u and asset_u:
            keys.append(f"MERID_MONEYNESS_BLOCK_BAND_{part}_CENTS_{side_u}_{asset_u}")
        if side_u:
            keys.append(f"MERID_MONEYNESS_BLOCK_BAND_{part}_CENTS_{side_u}")
        keys.append(f"MERID_MONEYNESS_BLOCK_BAND_{part}_CENTS")
        for k in keys:
            raw = os.environ.get(k)
            if raw in (None, ""):
                continue
            try:
                return float(raw)
            except (TypeError, ValueError):
                continue
        return None

    lo = _band_env("LO")
    hi = _band_env("HI")
    if lo is None or hi is None or hi < lo or hi <= 0.0:
        return None
    return (lo, hi)


def _moneyness_clearance_mode() -> str:
    """Coin-flip clearance semantics; default is volatility-scaled z-primary."""
    mode = os.environ.get("MERID_MONEYNESS_CLEARANCE_MODE", "z_primary").strip().lower()
    return mode if mode in ("z_primary", "either") else "z_primary"


def coin_flip_block_reason(
    distance_to_strike: Optional[float],
    zscore: Optional[float],
) -> Optional[str]:
    """Reject near-strike coin flips.

    Spot pinned to the strike with minutes left is a ~50/50 proposition;
    the claimed model edge there is regime-tilt noise, and under the
    profit_only lifecycle the losing tail rides to settlement.  2026-10-07
    audit (72 reconstructed positions): |dist|<2bp ran 59% wins at -2.5c
    avg, |z|<0.3 ran 61% wins — while |dist|>=10bp went 82%/+4.6c.

    2026-12-17 correction: raw basis-point distance is not an independent
    all-clear.  Whether 6bp is meaningful depends on remaining time and
    realized volatility; that is exactly what the z-score measures.  The
    legacy EITHER leg let high-volatility noise escape the veto (the live
    XRP NO@54 loss had |z|=0.19 but cleared on a mere 6.35bp raw distance).
    Digital-option pricing uses the volatility/time-scaled distance, so
    z-primary is the default: when z is available it is the clearance test;
    raw distance is only the fallback when z is missing.  Set
    ``MERID_MONEYNESS_CLEARANCE_MODE=either`` to restore the legacy OR leg.
    Missing measurements degrade to no-block — the data_state gate owns
    absent spot/strike upstream.
    """
    if not moneyness_gate_enabled():
        return None
    d = _finite_or_none(distance_to_strike)
    z = _finite_or_none(zscore)
    if d is None and z is None:
        return None
    z_clear = z is not None and abs(z) >= _moneyness_min_abs_z()
    d_clear = d is not None and abs(d) >= _moneyness_min_dist_bp() / 10000.0
    if _moneyness_clearance_mode() == "either":
        if z_clear or d_clear:
            return None
    elif z is not None:
        if z_clear:
            return None
    elif d_clear:
        return None
    return "moneyness_coin_flip"


def entry_price_cap_block_reason(
    entry_price_cents: Optional[float],
    side: Optional[str] = None,
    asset: Optional[str] = None,
) -> Optional[str]:
    """Reject extreme-price entries on the normal qualify path.

    2026-10-07 audit: 80-101c entries won 80% yet netted -46.6c — each tail
    loss (-74c..-83c) erases 4-6 ordinary ~+15c wins.  ``<=0`` disables the
    cap.  The trend_yes_hi lane (91-94c YES) is exempt: it keeps its own
    stricter admission (confirmed rally, p>=0.94, net EV>=3c, TTE window),
    so the caller applies this block only on the normal YES path while NO
    applies it unconditionally.  ``side``/``asset`` select the override
    chain ``MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_{YES,NO}_{ASSET}``.
    """
    if not moneyness_gate_enabled():
        return None
    # 2026-12-18 (operator directive — redundant-blocker consolidation):
    # the blanket price caps/bands are disabled.  They were calibrated on
    # realized fills of the legacy system (maker adverse selection +
    # scalp-exit asymmetry) and overlap one another into an incoherent maze
    # — e.g. SOL-NO band-blocked 50-89.99c AND capped >89c left only
    # <50c/>=90c admissible, contradicting the lane architecture where
    # cohort ownership, lane-specific bands, evidence floors, and bounded
    # 1ct probe sizing already govern what may enter.  The system needs
    # full range to execute; measurement now happens through the probe
    # lanes rather than blanket suppression.  Set
    # MERID_MONEYNESS_PRICE_CAPS_ENABLED=1 to restore the cap/band layer.
    if os.environ.get(
        "MERID_MONEYNESS_PRICE_CAPS_ENABLED", "0"
    ).strip().lower() not in ("1", "true", "yes", "on"):
        return None
    cap = moneyness_max_entry_price_cents(side, asset)
    px = _finite_or_none(entry_price_cents)
    if px is None:
        return None
    if cap > 0.0 and px > cap:
        return f"entry_price_cap_{px:.0f}c_gt_{cap:.0f}c"
    band = moneyness_blocked_band_cents(side, asset)
    if band is not None and band[0] <= px <= band[1]:
        return f"entry_price_cap_{px:.0f}c_band_{band[0]:.0f}-{band[1]:.0f}c"
    return None


# ---------------------------------------------------------------------------
# Side throttle: loss streaks + same-direction strip concentration
# ---------------------------------------------------------------------------

_THROTTLE_LOCK = threading.Lock()
_THROTTLE_CACHE_TTL_S = 2.0
_throttle_cache: Tuple[float, Dict[str, Any]] = (0.0, {})


def throttle_state_path() -> str:
    return os.environ.get(
        "MERID_DIRECTIONAL_THROTTLE_PATH", "data/directional_throttle.json"
    )


def _loss_window_s() -> float:
    return _env_float("MERID_SIDE_THROTTLE_LOSS_WINDOW_S", 3600.0)


def _loss_suspend_count() -> int:
    return _env_int("MERID_SIDE_THROTTLE_SUSPEND_COUNT", 2)


def _loss_suspend_seconds() -> float:
    return _env_float("MERID_SIDE_THROTTLE_SUSPEND_S", 3600.0)


def _loss_review_count() -> int:
    return _env_int("MERID_SIDE_THROTTLE_REVIEW_COUNT", 3)


def _strip_ev_margin_cents() -> float:
    return _env_float("MERID_STRIP_CONC_EV_MARGIN_CENTS", 3.0)


def _strip_max_open_same_side() -> int:
    """Max concurrent still-open same-side entries per 15-min strip.

    Default 1 = legacy behaviour (a second entry needs the first closed AND
    a better EV).  Values >1 permit bounded concurrent stacking across
    assets when the new candidate still clears the EV ladder.
    """
    return max(1, _env_int("MERID_STRIP_CONC_MAX_OPEN_SAME_SIDE", 1))


def _catastrophe_scope() -> str:
    """``asset`` = park only the offending ``{asset}:{side}`` lane;
    ``side`` = legacy whole-side stop."""
    v = os.environ.get("MERID_SIDE_CATASTROPHE_SCOPE", "asset").strip().lower()
    return "side" if v == "side" else "asset"


def _catastrophe_ttl_s() -> float:
    """Suspension TTL after a catastrophe; <=0 = until manual review."""
    return _env_float("MERID_SIDE_CATASTROPHE_TTL_S", 21600.0)


def _caution_ttl_s() -> float:
    # One 15-min window by default: the loss is evidence about that lane's
    # current calibration; the next window is a new contract.
    return _env_float("MERID_SIDE_THROTTLE_CAUTION_S", 900.0)


def _caution_ev_margin_cents() -> float:
    return _env_float("MERID_SIDE_THROTTLE_CAUTION_EV_CENTS", 2.0)


def throttle_enabled() -> bool:
    return _env_flag("MERID_SIDE_THROTTLE_ENABLED", True)


def _default_throttle_state() -> Dict[str, Any]:
    return {
        "epoch": POLICY_EPOCH,
        "recent_settlements": [],   # [{ts, side, pnl, decision_id}]
        "suspensions": {},          # side -> {until, reason, triggered_at}
        "cautions": {},             # side -> {until, reason, triggered_at}
        "released_at": {},          # side -> ts of last operator release
        "strip_entries": {},        # strip_key -> [{side, ev, decision_id, open}]
    }


def _load_throttle_state(force: bool = False) -> Dict[str, Any]:
    global _throttle_cache
    now = time.time()
    if not force and now - _throttle_cache[0] < _THROTTLE_CACHE_TTL_S:
        return _throttle_cache[1]
    path = throttle_state_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception:
        st = {}
    if not isinstance(st, dict) or st.get("epoch") != POLICY_EPOCH:
        st = _default_throttle_state()
    for k, v in _default_throttle_state().items():
        st.setdefault(k, v)
    _throttle_cache = (now, st)
    return st


def _save_throttle_state(st: Dict[str, Any]) -> None:
    path = throttle_state_path()
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".throttle_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(st, fh, separators=(",", ":"))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        global _throttle_cache
        _throttle_cache = (time.time(), st)
    except Exception as exc:
        logger.debug("[SIDE-THROTTLE] persist failed: %s", exc)


def _streak(
    settlements: Any,
    side: str,
    now: float,
    window_s: Optional[float],
    since_ts: float = 0.0,
    asset: Optional[str] = None,
) -> int:
    """Trailing consecutive settled losses for ``side`` (optionally one asset).

    A win on that side (same asset when ``asset`` is given) breaks the run;
    other-side outcomes are ignored.  ``window_s=None`` counts the
    epoch-wide run (for the manual-review tier); a finite window bounds the
    60-minute suspension tier — losses older than the window no longer
    count toward it.  ``since_ts`` is the operator release watermark:
    settlements at or before it are review history and do not count toward
    re-suspension (release = fresh-start semantics).
    """
    streak = 0
    for rec in reversed(list(settlements or [])):
        if rec.get("side") != side:
            continue
        if asset is not None and rec.get("asset") != asset:
            continue
        rts = float(rec.get("ts") or 0.0)
        if rts <= since_ts:
            break
        if window_s is not None and now - rts > window_s:
            break
        if float(rec.get("pnl") or 0.0) < 0:
            streak += 1
        else:
            break
    return streak


def _released_ts(st: Dict[str, Any], side: str) -> float:
    try:
        return float((st.get("released_at") or {}).get(side) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def record_side_settlement(
    side: Optional[str],
    pnl_cents: Optional[float],
    ts: Optional[float] = None,
    decision_id: Optional[str] = None,
    asset: Optional[str] = None,
) -> None:
    """Record a settled entry outcome for streak/concentration accounting.

    Called from the audit ledger's settlement attribution (the single funnel
    every settled decision passes through).  Maintains the rolling loss
    streak and applies the graded state machine:

      first post-release settled loss -> ``CAUTION`` on the offending
          ``{asset}:{side}`` lane for ``MERID_SIDE_THROTTLE_CAUTION_S``
          (900s — one 15-min window): the lane stays open but its required
          edge is raised by
          ``MERID_SIDE_THROTTLE_CAUTION_EV_CENTS`` (default 2.0c).  An
          ordinary one-off loss is signal noise about that lane's current
          calibration, not proof of a broken side — one SOL NO loss must
          not tax BTC/ETH/XRP/DOGE NO flow (same scope rule as the
          catastrophe path).  Settlements without asset attribution fall
          back to the legacy whole-side key (fail-closed).
      >= ``MERID_SIDE_THROTTLE_SUSPEND_COUNT`` (2) consecutive losses on the
          same ``{asset}:{side}`` lane inside
          ``MERID_SIDE_THROTTLE_LOSS_WINDOW_S`` (3600s)
          -> suspend that lane for ``MERID_SIDE_THROTTLE_SUSPEND_S``
          (3600s).  Cross-asset losses earn their own lanes' caution but do
          not compound into a suspension.
      >= ``MERID_SIDE_THROTTLE_REVIEW_COUNT`` (3) consecutive same-side
          losses post-release across ANY asset -> suspend the whole side
          until manual review or the next policy epoch.  This is the
          systemic-directional-failure tier and stays global.

    Streaks count only settlements after ``released_at[side]`` — an operator
    release is an explicit reviewed restart, not a continuation of the run
    that produced the suspension.
    """
    if not throttle_enabled() or side not in ("yes", "no"):
        return
    ts = float(ts or time.time())
    asset_key = str(asset).lower() if asset else None
    scope_key = f"{asset_key}:{side}" if asset_key else side
    pnl = float(pnl_cents or 0.0)
    with _THROTTLE_LOCK:
        st = _load_throttle_state(force=True)
        st["recent_settlements"].append(
            {
                "ts": ts,
                "side": side,
                "pnl": pnl,
                "decision_id": decision_id,
                "asset": asset_key,
            }
        )
        st["recent_settlements"] = st["recent_settlements"][-300:]
        # close any open strip entries for this decision
        for entries in (st.get("strip_entries") or {}).values():
            for e in entries:
                if decision_id and e.get("decision_id") == decision_id:
                    e["open"] = False
        window = _loss_window_s()
        released = _released_ts(st, side)
        # Windowed suspension tier counts only the same lane when the loss is
        # asset-attributed; unattributed losses keep the whole-side count.
        streak_window = _streak(
            st["recent_settlements"], side, ts, window,
            since_ts=released, asset=asset_key,
        )
        # The epoch review tier stays global: N consecutive same-side losses
        # anywhere is systemic directional evidence, not a lane problem.
        streak_epoch = _streak(
            st["recent_settlements"], side, ts, None, since_ts=released
        )
        if pnl < 0 and streak_epoch >= _loss_review_count():
            st["suspensions"][side] = {
                "until": None,
                "reason": f"{streak_epoch}_consecutive_losses_manual_review",
                "triggered_at": ts,
            }
            st.setdefault("cautions", {}).pop(side, None)
            logger.warning(
                "[SIDE-THROTTLE] side=%s suspended until manual review "
                "(%d consecutive post-release epoch losses)",
                side, streak_epoch,
            )
        elif pnl < 0 and streak_window >= _loss_suspend_count():
            st["suspensions"][scope_key] = {
                "until": ts + _loss_suspend_seconds(),
                "reason": f"{streak_window}_consecutive_losses",
                "triggered_at": ts,
            }
            st.setdefault("cautions", {}).pop(scope_key, None)
            logger.warning(
                "[SIDE-THROTTLE] scope=%s suspended %.0fs "
                "(%d consecutive losses in %.0fs window)",
                scope_key, _loss_suspend_seconds(), streak_window, window,
            )
        elif pnl < 0:
            st.setdefault("cautions", {})[scope_key] = {
                "until": ts + _caution_ttl_s(),
                "reason": f"{streak_epoch}_post_release_loss",
                "triggered_at": ts,
            }
            logger.info(
                "[SIDE-THROTTLE] scope=%s CAUTION %.0fs — edge floor +%.1fc "
                "(post-release loss streak=%d)",
                scope_key, _caution_ttl_s(), _caution_ev_margin_cents(),
                streak_epoch,
            )
        else:
            # A win/push breaks the run and clears this lane's caution; timed
            # suspensions stay on their clock (deliberate: a fast win does
            # not erase the evidence that produced the suspension).
            (st.get("cautions") or {}).pop(scope_key, None)
        _save_throttle_state(st)


def release_side(side: str, ts: Optional[float] = None) -> None:
    """Operator release from suspension/manual review.

    Clears the suspension and caution, and watermarks ``released_at[side]``
    so streak tiers count only settlements after the release — the reviewed
    history is preserved in ``recent_settlements`` but cannot re-lock the
    side on the very next loss.
    """
    if side not in ("yes", "no"):
        return
    ts = float(ts or time.time())
    with _THROTTLE_LOCK:
        st = _load_throttle_state(force=True)
        (st.get("suspensions") or {}).pop(side, None)
        (st.get("cautions") or {}).pop(side, None)
        # Clear any asset-scoped suspensions/cautions for this side too — an
        # operator release covers the whole side surface.
        for _k in [
            k for k in (st.get("suspensions") or {})
            if k.endswith(f":{side}")
        ]:
            st["suspensions"].pop(_k, None)
        for _k in [
            k for k in (st.get("cautions") or {})
            if k.endswith(f":{side}")
        ]:
            st["cautions"].pop(_k, None)
        st.setdefault("released_at", {})[side] = ts
        _save_throttle_state(st)
    logger.warning(
        "[SIDE-THROTTLE] side=%s released by operator at ts=%.0f — "
        "streak tiers restart from post-release settlements",
        side, ts,
    )


def release_all_sides(ts: Optional[float] = None) -> None:
    for _s in ("yes", "no"):
        release_side(_s, ts=ts)


def record_side_catastrophe(
    side: Optional[str],
    reason: str,
    ts: Optional[float] = None,
    asset: Optional[str] = None,
) -> None:
    """Immediate stop on catastrophic execution evidence.

    Reserved for structural breaches, not performance: wrong-side mapping,
    post-only order filling as taker, fill-time EV <= 0, or a 5s markout at
    or beyond ``MERID_SIDE_CATASTROPHE_M5_CENTS`` (default -5.0c).  These are
    integrity failures — the lane stops rather than earning a graded
    caution.

    Scope (``MERID_SIDE_CATASTROPHE_SCOPE``, default ``asset``): when the
    caller supplies ``asset`` the suspension parks only the
    ``"{asset}:{side}"`` key — a single-cell breach in SOL does not veto
    BTC/ETH/XRP/DOGE on the same side (2026-10-03: one SOL-YES markout
    suspended all YES flow ~19h).  Asset-scoped stops auto-release after
    ``MERID_SIDE_CATASTROPHE_TTL_S`` (default 21600s; ``<=0`` = until
    release).  A whole-side suspension (no asset context, or
    ``MERID_SIDE_CATASTROPHE_SCOPE=side``) stays manual-review — an
    unattributed breach is exactly the case that must not auto-heal.
    """
    if not throttle_enabled() or side not in ("yes", "no"):
        return
    ts = float(ts or time.time())
    scope_key = side
    until = None
    if asset and _catastrophe_scope() == "asset":
        scope_key = f"{str(asset).lower()}:{side}"
        ttl = _catastrophe_ttl_s()
        if ttl > 0:
            until = ts + ttl
    with _THROTTLE_LOCK:
        st = _load_throttle_state(force=True)
        st["suspensions"][scope_key] = {
            "until": until,
            "reason": f"catastrophic:{str(reason)[:120]}",
            "triggered_at": ts,
        }
        _save_throttle_state(st)
    logger.warning(
        "[SIDE-THROTTLE] scope=%s CATASTROPHE -> %s (%s)",
        scope_key,
        (f"suspended {ttl:.0f}s" if until is not None else "manual review"),
        reason,
    )


def _suspension_keys(side: str, asset: Optional[str] = None) -> List[str]:
    keys = [side]
    if asset:
        keys.append(f"{str(asset).lower()}:{side}")
    return keys


def side_throttle_block(
    side: str,
    now: Optional[float] = None,
    asset: Optional[str] = None,
) -> Optional[str]:
    """Return the active suspension reason for ``side``, if any.

    Checks the whole-side key plus the scoped ``"{asset}:{side}"`` key when
    ``asset`` is supplied — an asset-scoped catastrophe blocks only its own
    lane.
    """
    if not throttle_enabled() or side not in ("yes", "no"):
        return None
    now = float(now or time.time())
    st = _load_throttle_state()
    susp = st.get("suspensions") or {}
    for key in _suspension_keys(side, asset):
        sus = susp.get(key)
        if not sus:
            continue
        until = sus.get("until")
        if until is None:
            return f"side_suspended_manual_review:{sus.get('reason')}"
        if now < float(until):
            return f"side_suspended:{sus.get('reason')}"
    return None


def side_caution_margin_cents(
    side: str,
    now: Optional[float] = None,
    asset: Optional[str] = None,
) -> float:
    """Additive edge-floor margin while the lane is in the CAUTION tier.

    CAUTION is not a suspension — the lane keeps trading, but each candidate
    must clear ``min_edge + margin`` until the caution expires or a win
    resets the streak.  Checks the whole-side key plus the scoped
    ``"{asset}:{side}"`` key when ``asset`` is supplied — an asset-scoped
    caution taxes only its own lane.
    """
    if not throttle_enabled() or side not in ("yes", "no"):
        return 0.0
    now = float(now or time.time())
    st = _load_throttle_state()
    cautions = st.get("cautions") or {}
    for key in _suspension_keys(side, asset):
        caution = cautions.get(key)
        if not caution:
            continue
        until = caution.get("until")
        if until is not None and now < float(until):
            return _caution_ev_margin_cents()
    return 0.0


def side_lane_state(
    side: str,
    now: Optional[float] = None,
    asset: Optional[str] = None,
) -> str:
    """Graded lane level for telemetry: OPEN | CAUTION | SUSPENDED | MANUAL_REVIEW."""
    if side not in ("yes", "no"):
        return "OPEN"
    now = float(now or time.time())
    st = _load_throttle_state()
    susp = st.get("suspensions") or {}
    for key in _suspension_keys(side, asset):
        sus = susp.get(key)
        if not sus:
            continue
        until = sus.get("until")
        if until is None:
            return "MANUAL_REVIEW"
        if now < float(until):
            return "SUSPENDED"
    if side_caution_margin_cents(side, now, asset=asset) > 0.0:
        return "CAUTION"
    return "OPEN"


def _strip_key(ts: float) -> str:
    return str(int(ts // 900))


def strip_concentration_block(
    side: str,
    ev_cents: Optional[float],
    ts: Optional[float] = None,
) -> Optional[str]:
    """Same-directional concurrency cap across all five assets per strip.

    Up to ``MERID_STRIP_CONC_MAX_OPEN_SAME_SIDE`` same-side entries may be
    open at once — the open cap is the exposure bound (1 contract each).
    Re-entry after every prior has closed must additionally beat the best
    prior entry's net EV by ``MERID_STRIP_CONC_EV_MARGIN_CENTS`` (negative
    margins relax the ladder).
    """
    if not throttle_enabled() or side not in ("yes", "no"):
        return None
    ts = float(ts or time.time())
    st = _load_throttle_state()
    entries = (st.get("strip_entries") or {}).get(_strip_key(ts)) or []
    same = [e for e in entries if e.get("side") == side]
    if not same:
        return None
    open_same = [e for e in same if e.get("open", True)]
    if open_same:
        # 2026-10-05 relax: while same-side slots remain the cap itself is
        # the bound — up to MERID_STRIP_CONC_MAX_OPEN_SAME_SIDE concurrent
        # 1-contract entries may stack across the five correlated crypto
        # markets.  The EV ladder only gates re-entry once every prior has
        # closed (replacing a finished position).
        if len(open_same) >= _strip_max_open_same_side():
            return f"strip_same_side_open:{side}"
        return None
    margin = _strip_ev_margin_cents()
    best_prior = max(float(e.get("ev") or 0.0) for e in same)
    if ev_cents is None or float(ev_cents) < best_prior + margin:
        return f"strip_same_side_ev:{side}"
    return None


def open_same_side_cost_usd(
    side: str,
    ts: Optional[float] = None,
) -> float:
    """Sum the submitted notional (price x contracts) of still-open
    same-side entries in the current 15-minute strip.

    2026-12-05 (correlation fix): the count cap bounds *positions*, not
    dollars — with fractional-Kelly sizing, N same-side entries can each
    carry an independent Kelly stake, so the strip silently holds ~N x
    Kelly on one correlated crypto factor (BTC/DOGE/SOL/ETH/XRP share
    ~0.7-0.9 beta).  Sizing reads this total and caps the aggregate at
    ``MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC`` x total equity so the cluster
    counts as ~one Kelly unit.  Entries recorded before cost tracking
    carry ``cost_usd=None`` and contribute 0 — the count cap still bounds
    them and they age out within one strip.
    """
    if not throttle_enabled() or side not in ("yes", "no"):
        return 0.0
    ts = float(ts or time.time())
    try:
        st = _load_throttle_state()
        entries = (st.get("strip_entries") or {}).get(_strip_key(ts)) or []
        total = 0.0
        for e in entries:
            if e.get("side") == side and e.get("open", True):
                c = e.get("cost_usd")
                if c is not None:
                    total += float(c)
        return total
    except Exception as exc:
        # Correlation exposure is a portfolio-risk control.  If the throttle
        # state cannot be read, "unknown" must not be treated as zero open
        # same-side cost; return an unbounded value so sizing rejects new
        # same-side entries fail-closed until state is readable again.
        logger.warning(
            "[SIDE-THROTTLE] open same-side cost unreadable; failing closed: %s",
            exc,
        )
        return float("inf")


def strip_same_side_cap_frac() -> float:
    """Aggregate same-side notional cap as a fraction of total account equity.

    ``MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC`` is the canonical name.  The legacy
    ``MERID_STRIP_CONC_MAX_SAME_SIDE_USD`` spelling remains as a backwards-
    compatible alias, but despite its name it has always been interpreted as a
    fraction rather than a fixed dollar amount.  Values <= 0 disable the cap
    (count cap still applies).  The unresolved fallback is fail-closed at
    0.10; before resolution an env value may lower but cannot raise that
    posture.
    """
    try:
        from merid.config.live_config import get_resolved_live_config

        resolved = get_resolved_live_config(allow_unresolved=True)
        if getattr(resolved, "resolved", False):
            return float(resolved.strip_same_side_cap_frac)
    except Exception:
        pass
    legacy = _env_float("MERID_STRIP_CONC_MAX_SAME_SIDE_USD", 0.10)
    canonical = _env_float("MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC", legacy)
    return min(0.10, legacy, canonical)


def record_strip_entry(
    side: Optional[str],
    ev_cents: Optional[float],
    ts: Optional[float] = None,
    decision_id: Optional[str] = None,
    cost_usd: Optional[float] = None,
    ticker: Optional[str] = None,
) -> None:
    """Record a submitted entry's strip for the concentration cap."""
    if not throttle_enabled() or side not in ("yes", "no"):
        return
    ts = float(ts or time.time())
    with _THROTTLE_LOCK:
        st = _load_throttle_state(force=True)
        key = _strip_key(ts)
        entries = st.setdefault("strip_entries", {}).setdefault(key, [])
        entries.append(
            {
                "side": side,
                "ev": float(ev_cents) if ev_cents is not None else None,
                "decision_id": decision_id,
                "cost_usd": float(cost_usd) if cost_usd is not None else None,
                "ticker": str(ticker) if ticker else None,
                "open": True,
            }
        )
        # bound: keep the last 8 strips
        keys = sorted(st["strip_entries"].keys())[-8:]
        st["strip_entries"] = {k: st["strip_entries"][k] for k in keys}
        _save_throttle_state(st)


def adjust_strip_entry_cost(
    decision_id: Optional[str],
    cost_usd: Optional[float],
    ts: Optional[float] = None,
) -> bool:
    """Adjust an open strip entry to its economically real executed cost.

    A working partial fill initially reserves the full submitted notional
    because the remainder can still execute.  When the venue later proves the
    residual terminal, only the filled quantity remains directional exposure.
    The entry itself must stay open until settlement, but its dollar cost has
    to shrink or the correlated same-side Kelly cap overstates live risk by
    the dead remainder.
    """
    if not decision_id:
        return False
    ts = float(ts or time.time())
    adjusted = False
    with _THROTTLE_LOCK:
        st = _load_throttle_state(force=True)
        for entries in (st.get("strip_entries") or {}).values():
            for e in entries:
                if e.get("decision_id") == decision_id and e.get("open", True):
                    e["cost_usd"] = float(cost_usd) if cost_usd is not None else None
                    adjusted = True
        if adjusted:
            _save_throttle_state(st)
    if adjusted:
        logger.info(
            "[SIDE-THROTTLE] strip cost adjusted decision_id=%s cost_usd=%s "
            "(terminal-partial residual released)", decision_id, cost_usd,
        )
    return adjusted


def release_strip_entry(
    decision_id: Optional[str],
    ts: Optional[float] = None,
) -> bool:
    """Mark a strip entry as no longer open when its order died without fills.

    ``record_strip_entry`` runs when an entry order is ACCEPTED (filled or
    resting).  The ``open`` flag is otherwise cleared only by
    ``record_side_settlement`` — i.e. only when a filled position reaches
    settlement.  A resting GTC entry that is cancelled/expired/rejected with
    zero fills never produces a position or a settlement, so without this
    release its same-side slot stayed occupied for the remainder of the
    15-minute strip, suppressing fresh qualifying re-entries across all five
    assets on that side.

    Entry orders whose fills produced a real position keep their slot: the
    caller only invokes this for terminal-zero-fill records, so a filled
    position's exposure still counts until settlement (deliberate — the cap
    bounds live directional exposure, not just working orders).
    """
    if not decision_id:
        return False
    ts = float(ts or time.time())
    released = False
    with _THROTTLE_LOCK:
        st = _load_throttle_state(force=True)
        for entries in (st.get("strip_entries") or {}).values():
            for e in entries:
                if e.get("decision_id") == decision_id and e.get("open", True):
                    e["open"] = False
                    released = True
        if released:
            _save_throttle_state(st)
    if released:
        logger.info(
            "[SIDE-THROTTLE] strip slot released decision_id=%s "
            "(terminal-nonfill order)", decision_id,
        )
    return released


def release_strip_entries_for_ticker(
    ticker: Optional[str],
    ts: Optional[float] = None,
) -> int:
    """Release open strip exposure for a market whose position is flat.

    Settlement attribution clears entries by decision id, but an early full
    exit also ends market risk before settlement.  Position-cache terminal
    closes call this ticker-scoped release so the correlated same-side budget
    reflects live exposure rather than blocking the remainder of the strip.
    Returns the number of entries released.
    """
    if not ticker:
        return 0
    _ticker = str(ticker)
    ts = float(ts or time.time())
    released = 0
    with _THROTTLE_LOCK:
        st = _load_throttle_state(force=True)
        for entries in (st.get("strip_entries") or {}).values():
            for e in entries:
                if e.get("ticker") == _ticker and e.get("open", True):
                    e["open"] = False
                    released += 1
        if released:
            _save_throttle_state(st)
    if released:
        logger.info(
            "[SIDE-THROTTLE] strip slots released ticker=%s count=%d "
            "(terminal flat position)",
            _ticker, released,
        )
    return released


def throttle_status() -> Dict[str, Any]:
    """Observability snapshot for heartbeats/tests."""
    st = _load_throttle_state()
    now = time.time()
    recs = st.get("recent_settlements")
    rel_no = _released_ts(st, "no")
    rel_yes = _released_ts(st, "yes")
    return {
        "epoch": st.get("epoch"),
        "suspensions": st.get("suspensions"),
        "cautions": st.get("cautions"),
        "released_at": st.get("released_at"),
        "yes_lane_state": side_lane_state("yes", now),
        "no_lane_state": side_lane_state("no", now),
        "no_streak_60m": _streak(recs, "no", now, _loss_window_s()),
        "yes_streak_60m": _streak(recs, "yes", now, _loss_window_s()),
        "no_streak_epoch": _streak(recs, "no", now, None),
        "yes_streak_epoch": _streak(recs, "yes", now, None),
        "no_streak_post_release": _streak(recs, "no", now, None, since_ts=rel_no),
        "yes_streak_post_release": _streak(recs, "yes", now, None, since_ts=rel_yes),
    }


# ---------------------------------------------------------------------------
# Trend-aligned high-price YES research lane (built, disabled by default)
# ---------------------------------------------------------------------------
#
# Rationale (2026-10-01 operator directive): in RALLY_CONFIRMED the only
# aligned side is YES, but YES asks frequently sit at 91-94c — outside every
# enabled market_regime band — so the band filter rejects the whole market
# before decision evaluation.  This lane is a *narrow* exception for that
# specific structure: it never re-opens 95-99c, it requires a confirmed
# multi-asset rally, and it is measured under its own ``decision_lane`` tag
# so it cannot contaminate the ordinary 10-90c evidence pools.
#
# Built but OFF: ``MERID_TREND_YES_HI_ENABLED`` defaults false.  Enabling is
# a replay-gated operator decision, not a code change.


def trend_yes_hi_enabled() -> bool:
    return _env_flag("MERID_TREND_YES_HI_ENABLED", False)


def _trend_yes_hi_lo() -> float:
    # 91c, not 90c: 90c is already inside the enabled skewed_high band and
    # trades under normal rules — the lane owns only the disabled region.
    return _env_float("MERID_TREND_YES_HI_PRICE_LO", 91.0)


def _trend_yes_hi_hi() -> float:
    return _env_float("MERID_TREND_YES_HI_PRICE_HI", 94.0)


def _trend_yes_hi_min_tte() -> float:
    return _env_float("MERID_TREND_YES_HI_MIN_TTE_S", 120.0)


def _trend_yes_hi_max_tte() -> float:
    return _env_float("MERID_TREND_YES_HI_MAX_TTE_S", 300.0)


def _trend_yes_hi_min_p() -> float:
    return _env_float("MERID_TREND_YES_HI_MIN_P", 0.94)


def _trend_yes_hi_min_ev_cents() -> float:
    return _env_float("MERID_TREND_YES_HI_MIN_EV_CENTS", 3.0)


def _trend_yes_hi_min_breadth() -> int:
    return _env_int("MERID_TREND_YES_HI_MIN_BREADTH", 4)


def _trend_yes_hi_m5_lookback() -> int:
    return _env_int("MERID_TREND_YES_HI_M5_LOOKBACK", 3)


def trend_yes_hi_band_match(price_cents: Optional[float]) -> bool:
    """True when the executable YES ask sits inside the lane's price window.

    Flag-independent on purpose: ``compute_trade_decision`` uses this to
    disable the *normal* YES-qualify path at 91-94c even when the lane is
    off, so a high-price candidate that somehow reaches the decision engine
    without the band filter cannot slip through the ordinary gates.
    """
    if price_cents is None:
        return False
    try:
        p = float(price_cents)
    except (TypeError, ValueError):
        return False
    return _trend_yes_hi_lo() <= p <= _trend_yes_hi_hi()


def trend_yes_hi_reachable(
    yes_price_cents: Optional[float],
    tte_seconds: Optional[float],
) -> bool:
    """Reachability check for the agent_grid band bypass.

    Lets a 91-94c YES ask pass the disabled-tail reject so
    ``compute_trade_decision`` can apply the strict lane gate.  False unless
    the lane is armed AND price/TTE are inside the lane window.
    """
    if not trend_yes_hi_enabled():
        return False
    if not trend_yes_hi_band_match(yes_price_cents):
        return False
    if tte_seconds is None:
        return False
    try:
        tte = float(tte_seconds)
    except (TypeError, ValueError):
        return False
    return _trend_yes_hi_min_tte() <= tte <= _trend_yes_hi_max_tte()


def _rti_return_at(feature_snapshot: Any, asset: str, key: str) -> Optional[float]:
    try:
        sl = (feature_snapshot.by_asset or {}).get(str(asset).upper())
    except Exception:
        sl = None
    if sl is None:
        return None
    try:
        v = (sl.rti_returns or {}).get(key)
    except Exception:
        v = None
    if v is None:
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def trend_yes_hi_block(
    asset: str,
    yes_price_cents: Optional[float],
    p_yes_cal: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
    regime: Optional[DirectionalRegime],
    feature_snapshot: Any,
) -> Optional[str]:
    """Strict trend-aligned high-price YES admission gate.

    Applies only when the lane is armed and the YES ask is in the lane
    window; returns ``None`` in both the inert case and when every strict
    condition passes.  Each failure names the violated condition so the
    [REGIME-ALIGNED-OPPORTUNITY] telemetry can say *why* an aligned rally
    candidate did not trade.

    Missing momentum inputs fail closed: a 91-94c YES needs positive asset
    30s/60s and BTC 120s returns, and an unverifiable input is a reject, not
    a pass.
    """
    if not trend_yes_hi_enabled():
        return None
    if not trend_yes_hi_band_match(yes_price_cents):
        # Fail closed when armed: a caller that forgot the band pre-check
        # must get a veto, not a pass.  (Inert when disabled so telemetry
        # can consult it unconditionally.)
        return "trend_yes_hi_band"
    if regime is None or regime.label != "RALLY_CONFIRMED":
        return "trend_yes_hi_regime_not_confirmed"
    min_breadth = _trend_yes_hi_min_breadth()
    if regime.breadth60_pos < min_breadth or regime.breadth60_total < min_breadth:
        return "trend_yes_hi_breadth"
    if not (regime.btc_r60 or 0.0) > 0.0:
        return "trend_yes_hi_btc_r60"
    btc_r120 = _rti_return_at(feature_snapshot, "BTC", "rti_return_120s")
    if btc_r120 is None or btc_r120 <= 0.0:
        return "trend_yes_hi_btc_r120"
    a_r30 = _rti_return_at(feature_snapshot, asset, "rti_return_30s")
    a_r60 = (regime.asset_r60 or {}).get(str(asset).upper())
    if a_r30 is None or a_r30 <= 0.0 or a_r60 is None or a_r60 <= 0.0:
        return "trend_yes_hi_asset_momentum"
    if p_yes_cal is None or float(p_yes_cal) < _trend_yes_hi_min_p():
        return "trend_yes_hi_low_conviction"
    if net_ev_cents is None or float(net_ev_cents) < _trend_yes_hi_min_ev_cents():
        return "trend_yes_hi_low_ev"
    if tte_seconds is None or not (
        _trend_yes_hi_min_tte() <= float(tte_seconds) <= _trend_yes_hi_max_tte()
    ):
        return "trend_yes_hi_tte"
    # Lane memory: any negative 5s markout in the asset's YES lane tagged
    # with RALLY_CONFIRMED this epoch closes the lane until the evidence
    # window rolls forward past it.
    try:
        from merid.prediction import current_build_provisional as _cbp

        m5s = _cbp.recent_regime_markout_values(
            asset, "yes", "RALLY_CONFIRMED", limit=_trend_yes_hi_m5_lookback()
        )
    except Exception:
        m5s = []
    if m5s and any(v < 0.0 for v in m5s):
        return "trend_yes_hi_adverse_markout"
    return None


# ---------------------------------------------------------------------------
# Pinned-favorite lane (92-98c own-side price, TTE >= 300s)
# ---------------------------------------------------------------------------
#
# 2026-10-17 (extreme-band counterfactual audit): the market regime
# classifier hard-disables every own-side price >=91c, so ~92% of live
# evals (markets pinned at an extreme) never reach the decision engine.
# The joined rejection/settlement audit shows that veto forfeits the only
# structurally positive cohort on the tape: own-side asks of 92-98c at
# TTE 300-900s settled in the favorite's direction 97.5-98.8% of the time
# across all five assets and both sides — net of exact taker fees
# +1.9..+7.3c per contract (TTE 300-600s: +2.1c avg n=2525; TTE 600-900s:
# +5.5c avg n=322).  The 91c boundary and the 120-300s window are
# break-even, and the <=9c longshot mirror is correctly-priced negative —
# so the lane owns only [92,98]c at TTE >= 300s, never re-opens 99-100c
# (no payoff gap) and never buys the longshot.
#
# The lane removes the three *pre-economics* vetoes for that window
# (classifier disabled-tail, the dormant trend_yes_hi reservation at
# 92-94c YES, and the moneyness entry-price cap); normal economics still
# decides admission — net EV >= the lane floor after the full reserve
# stack, evidence cells, throttle, book-flow, and the measured edge-bias
# correction.  ``decision_lane="pinned_fav"`` keeps its fills/vetoes in a
# separate evidence pool so the 10-90c cells are not contaminated.


def pinned_fav_enabled() -> bool:
    return _env_flag("MERID_PINNED_FAV_ENABLED", False)


def pinned_fav_sides() -> frozenset:
    """Sides owned by the pinned-favorite lane.

    The dense Dec-2026 model-calibration panel shows a large early-pin
    asymmetry: YES-held 91-96c pins at TTE 600-719s settled cleanly while
    the mirror-image NO-held deep pins did not.  Production therefore scopes
    the lane with ``MERID_PINNED_FAV_SIDES`` (default both for backwards
    compatibility in isolated tests); the live .env sets ``yes``.
    """
    raw = os.environ.get("MERID_PINNED_FAV_SIDES", "yes,no")
    out = {
        tok.strip().lower()
        for tok in str(raw).split(",")
        if tok.strip().lower() in ("yes", "no")
    }
    return frozenset(out or ("yes", "no"))


def pinned_fav_tte_floor_exempt() -> bool:
    """2026-11-06: scoped exemption from the generic engine TTE floor.

    The lane's configured window (maker TTE 90-840s) was dead-lettered by
    MERID_ENTRY_MIN_SECONDS_TO_EXPIRY=180 — its 90-180s slice could never
    reach the admission gate that owns it.  When this flag is on (default),
    the engine floor passes an own-side bid inside the maker band so the
    lane's strict gate decides.  ``=0`` restores the generic floor for the
    whole cohort without disabling the lane itself.
    """
    return _env_flag("MERID_PINNED_FAV_TTE_FLOOR_EXEMPT", True)


def pinned_fav_maker_mode() -> bool:
    """Maker-mode switch: the lane rests post-only bids instead of taking asks.

    Taker mode (default off-switch state) measured the 92-98c ask cohort.
    External real-money evidence (Pondletter favorite-maker: +2.07c/contract
    over 1,459 fills vs its unfiltered twin at -0.26c; ask-vs-bid twin test:
    taker -6c/fill on identical signals) shows the same contracts only clear
    costs when bought at the bid in the 80s with a reachability filter.  In
    maker mode every lane bound re-centers on the realizable bid band: the
    band accessors below, the TTE window, the EV floor, and the min-p pin
    filter all apply to the resting-bid cohort, and ``decision_lane`` stays
    ``"pinned_fav"`` so the allocator/slot/loop/router lane-aware bounds
    follow automatically.
    """
    return _env_flag("MERID_PINNED_FAV_MAKER_MODE", False)


def _pinned_fav_lo() -> float:
    # 92c, not 91c: measured edge at 91c/TTE 300-600s is ~0 (-0.05c avg).
    # Maker mode: see the dated note below — the 80s resting-bid cohort
    # thesis was falsified by realized fills and published calibration.
    if pinned_fav_maker_mode():
        return _env_float("MERID_PINNED_FAV_MAKER_LO", 85.0)
    return _env_float("MERID_PINNED_FAV_PRICE_LO", 85.0)


def _pinned_fav_hi() -> float:
    if pinned_fav_maker_mode():
        return _env_float("MERID_PINNED_FAV_MAKER_HI", 99.0)
    return _env_float("MERID_PINNED_FAV_PRICE_HI", 99.0)


def _pinned_fav_min_tte() -> float:
    # 2026-11-18 (external-tape epoch): the pre-expiry cancel floor is 45s
    # and the exit-only cutoff is 30s, so 45s is the shallowest reachable
    # entry.  The verified +EV stretch is the settlement-convergence window
    # (TTE <= ~150s — the 60-print settlement average collapses uncertainty
    # faster than the book prices it); mid-window entries now face the
    # stricter mid-window EV floor instead of a hard TTE ban.
    if pinned_fav_maker_mode():
        return _env_float("MERID_PINNED_FAV_MAKER_MIN_TTE_S", 45.0)
    return _env_float("MERID_PINNED_FAV_MIN_TTE_S", 45.0)


def _pinned_fav_max_tte() -> float:
    if pinned_fav_maker_mode():
        return _env_float("MERID_PINNED_FAV_MAKER_MAX_TTE_S", 840.0)
    return _env_float("MERID_PINNED_FAV_MAX_TTE_S", 840.0)


def _pinned_fav_late_tte_s() -> float:
    """Boundary between the settlement-convergence window and mid-window.

    2026-11-18 external-tape epoch: two independent live-money datasets on
    this exact product disagree with the lane's earlier "edge lives at
    TTE >= 300s" doctrine:

    * PredictionMarketsPicks tape study (1,258 KXBTC15M windows, real
      taker fills, 80-99c favorites): TTE > 150s netted -0.76c/contract
      after fees, 60-150s ~breakeven, final 60s +2.67c/contract — the
      only profitable stretch.  Mechanism: settlement averages 60
      one-second RTI prints, so each second fixes 1/60th of the outcome
      and uncertainty collapses faster than spot-vs-strike pricing
      assumes.
    * moltbook live bot (993 real trades, $11.9k): 90-93c favorites at
      4-8min out -> 91.7% win rate vs ~92-93% breakeven -> -2% net.
      Parity-priced mid-window favorites lose.
    * Internal replay is consistent: the pf cohort at 300-840s is
      ~breakeven including tail (maker fills earn ~1c better than the
      taker tape's -0.76c), and both in-band pin-break losses entered at
      TTE ~330s on negative model edge.
    """
    return _env_float("MERID_PINNED_FAV_LATE_TTE_S", 150.0)


def _pinned_fav_mid_min_ev_cents() -> float:
    """EV floor applied to mid-window (TTE > late boundary) admissions.

    Default 0.0: outside the settlement-convergence window a favorite
    must be genuinely underpriced on the model's own net math — parity
    pricing is the measured -EV cohort, not a probe worth funding.
    """
    return _env_float("MERID_PINNED_FAV_MID_MIN_EV_CENTS", 0.0)


def _pinned_fav_min_ev_cents_at_tte(tte_seconds: Optional[float]) -> float:
    """TTE-conditioned lane floor: probe floor late, edge floor mid-window."""
    floor = _pinned_fav_min_ev_cents()
    try:
        tte = float(tte_seconds) if tte_seconds is not None else None
    except (TypeError, ValueError):
        tte = None
    if tte is not None and math.isfinite(tte) and tte > _pinned_fav_late_tte_s():
        return max(floor, _pinned_fav_mid_min_ev_cents())
    return floor


def _pinned_fav_min_ev_cents() -> float:
    # Maker mode: bounded probe floor.  Measured bid-priced claims on the
    # filtered cohort run roughly -9..-3c under the reserve stack (gross
    # p-bid minus ASR/model-uncertainty/giveback) while the external
    # realized basis for the same configuration was +2.07c/contract — the
    # min-p gate is the discriminator, the floor bounds the probe.
    # 2026-11-18: default -12.0 -> -3.0 after two in-band pin-breaks at
    # parity pricing (edge -5.6c/-5.0c, -$3.18/-$4.92 realized).  At
    # ~19:1 payoff asymmetry the model must see genuine underpricing
    # (gross p-price ~+2.5c), not parity, before spending probe budget.
    # A deeper claim means the pin thesis itself is mispriced.
    if pinned_fav_maker_mode():
        return _env_float("MERID_PINNED_FAV_MAKER_MIN_EV_CENTS", -3.0)
    return _env_float("MERID_PINNED_FAV_MIN_EV_CENTS", 2.0)


def _pinned_fav_maker_min_p() -> float:
    """Min calibrated p_selected for a maker-mode admission (the filter).

    The external winner's edge was not the resting mechanics — it was the
    reachability filter: identical maker quoting without it ran -0.26c over
    3,230 fills.  p_selected is the Bachelier z-distance Phi(d/sigma*sqrt(T))
    — the same "index far enough from strike" gate in our units.
    """
    return _env_float("MERID_PINNED_FAV_MAKER_MIN_P", 0.85)


def _pinned_fav_evidence_bypass_min_p() -> float:
    """Hard reachability floor for the measured-evidence pin bypass.

    ``compute_trade_decision`` lets a ``pinned_fav_maker_low_p`` block be
    waived when the evidence layer admitted the side on measured cell
    evidence (CHALLENGE_ELIGIBLE / CELL_EVIDENCE_PASS).  That substitution
    releases the *pin* (``MAKER_MIN_P``), never reachability itself: a
    candidate whose calibrated claim sits below this floor keeps the veto
    even on measured evidence.  Defaults to 0.80 — below both the live pin
    (0.90) and the test pin (0.85), and near the lowest p at which an
    ~85c favorite still has a coherent settlement story; the -12c EV floor
    remains the binding economic bound above it.
    """
    return _env_float("MERID_PINNED_FAV_EVIDENCE_BYPASS_MIN_P", 0.80)


def pinned_fav_maker_min_spread_cents() -> float:
    """Spread floor for the maker-mode cohort inside the maker_bid pass.

    The generic maker_bid lane requires a >=4c own-side spread; converged
    favorite books run 1-2c, so the floor would exclude exactly the books
    the lane exists to rest in.  A 1c floor still refuses locked books
    where no resting price exists.
    """
    return _env_float("MERID_PINNED_FAV_MAKER_MIN_SPREAD_CENTS", 1.0)


def pinned_fav_taker_probe() -> bool:
    """Whether the lane may emit taker/IOC orders.

    ``MERID_PINNED_FAV_TAKER_PROBE=0`` restores the generic post-only probe
    restriction; maker mode additionally forbids taker emissions entirely —
    a 92-98c ask taker is the measured-losing configuration the mode exists
    to leave behind.
    """
    if pinned_fav_maker_mode():
        return False
    return _env_flag("MERID_PINNED_FAV_TAKER_PROBE", True)


def pinned_fav_band_match(price_cents: Optional[float]) -> bool:
    """True when the own-side executable price sits inside the lane window.

    Flag-independent on purpose: ``compute_trade_decision`` uses this to
    disable the *normal* qualify path at 92-98c even when the lane is off,
    so a high-price candidate that somehow reaches the decision engine
    without the band filter cannot slip through the ordinary gates.
    """
    if price_cents is None:
        return False
    try:
        p = float(price_cents)
    except (TypeError, ValueError):
        return False
    return _pinned_fav_lo() <= p <= _pinned_fav_hi()


def pinned_fav_reachable(
    side_price_cents: Optional[float],
    tte_seconds: Optional[float],
) -> bool:
    """Reachability check for the agent_grid band bypass.

    Lets an own-side 92-98c price pass the disabled-tail reject so
    ``compute_trade_decision`` can apply the strict lane gate.  False
    unless the lane is armed AND price/TTE are inside the lane window.
    """
    if not pinned_fav_enabled():
        return False
    if not pinned_fav_band_match(side_price_cents):
        return False
    if tte_seconds is None:
        return False
    try:
        tte = float(tte_seconds)
    except (TypeError, ValueError):
        return False
    return _pinned_fav_min_tte() <= tte <= _pinned_fav_max_tte()


def pinned_fav_honor_moneyness_caps() -> bool:
    """Whether the pinned-fav lane enforces per-asset moneyness caps.

    2026-10-24: default ON.  KXBTC15M-...2145 buy_no maker @86c and
    KXSOL15M-...1945 buy_no maker @83c filled inside the audited-toxic
    NO-side pockets (BTC-NO cap 79, SOL-NO cap 75) because the lane gate
    never consulted ``MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_*`` — the
    maker band 76-91 deliberately includes those prices, but the
    per-asset caps exist on settled-fill evidence the lane is not
    authorized to override.  Set ``MERID_PINNED_FAV_HONOR_MONEYNESS_CAPS=0``
    to restore the unbounded probe.
    """
    if not _price_caps_master_enabled():
        return False
    return os.getenv("MERID_PINNED_FAV_HONOR_MONEYNESS_CAPS", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _moneyness_max_entry_price_cents(
    held_side: Optional[str], asset: Optional[str]
) -> Optional[float]:
    """Per-asset held-side max entry price — no global fallback by design.

    Only the per-asset overrides (``..._NO_BTC=79``, ``..._NO_SOL=75``,
    ``..._NO_XRP=1``, ``..._YES_XRP=89``, ...) encode settled-fill toxicity
    evidence, so only they bind inside the lane.  The generic side
    globals (NO=50, YES=75) are superseded per-asset where measured and
    would otherwise veto the lane's entire audited 76-98c domain — the
    lane's own cohort evidence came from prices above them.

    2026-10-27 (NO-side mirror): ``MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_
    {SIDE}_{ASSET}`` is a lane-scoped cap consulted before the per-asset
    moneyness cap.  The audited NO caps (79/89/75/75/1) measured the
    <90c normal-path pockets; they never measured the >=90c maker band,
    yet they vetoed the entire NO side of a lane whose admission
    evidence — the >=90c converged-favorite cohort — is side-agnostic.
    Setting the override to the band ceiling restores the YES-side
    semantics (no audited cap inside the lane) without touching the
    normal-path or settlement-lane caps.  Unset assets keep their
    per-asset veto (XRP-NO stays capped, mirroring XRP-YES@89).
    """
    side = (held_side or "").strip().lower()
    if side not in ("yes", "no") or not asset:
        return None
    lane_cap = _env_float(
        f"MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_{side.upper()}_{asset.upper()}",
        None,
    )
    if lane_cap is not None:
        return float(lane_cap)
    per_asset = _env_float(
        f"MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_{side.upper()}_{asset.upper()}",
        None,
    )
    return float(per_asset) if per_asset is not None else None


def moneyness_ev_relief(
    held_side: Optional[str],
    asset: Optional[str],
    side_price_cents: Optional[float],
    net_ev_cents: Optional[float],
) -> bool:
    if not _env_flag("MERID_MONEYNESS_EV_RELIEF_ENABLED", False):
        return False
    if held_side not in ("yes", "no") or (asset or "").upper() not in (
        "BTC", "ETH", "SOL", "XRP", "DOGE",
    ):
        return False
    px = _finite_or_none(side_price_cents)
    ev = _finite_or_none(net_ev_cents)
    return px is not None and ev is not None and 10.0 <= px <= 89.99 and ev >= 2.0


def _cap_except_scoped_float(base: str, asset: str, side: str, default: float) -> float:
    """``{BASE}_{ASSET}_{SIDE}`` > ``{BASE}_{SIDE}`` > ``{BASE}`` > default."""
    for key in (f"{base}_{asset}_{side}", f"{base}_{side}", base):
        raw = os.getenv(key)
        if raw in (None, ""):
            continue
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return default


def _moneyness_cap_exception(
    held_side: Optional[str],
    asset: Optional[str],
    side_price_cents: float,
    net_ev_cents: Optional[float],
) -> bool:
    """Bounded cap-exception probe — Experiment B generalized (2026-11-06).

    An above-cap candidate may pass the moneyness entry-price cap only when:

      1. ``MERID_PRICE_CAP_EXCEPT_{ASSET}_{SIDE}`` or the side-wide
         ``MERID_PRICE_CAP_EXCEPT_{SIDE}`` flag is on (``BTC_NO`` keeps the
         legacy Experiment-B flag name).
      2. The own-side price sits inside the exception window
         ``LO_CENTS < px <= HI_CENTS`` (defaults 75.0 / 89.99 — the stale-
         evidence zone between the audited caps and the >=90c disabled
         tail), via ``MERID_PRICE_CAP_EXCEPT_{LO,HI}_CENTS[_SCOPE]``.
      3. The candidate's reserve-stacked net EV clears
         ``MERID_PRICE_CAP_EXCEPT_MIN_EV_CENTS[_SCOPE]`` (default +2c) —
         the gate that keeps the probe a +EV-only cohort.

    Scope precedence is ``_{ASSET}_{SIDE}`` > ``_{SIDE}`` > global for each
    tunable.  The exception exists to re-measure the stale-evidence cohort
    under the post-2026-11-02 execution stack with bounded, kill-switched
    exposure — it never weakens a veto for candidates that don't carry a
    proven-edge claim.  Fail-closed on any missing input.
    """
    side = (held_side or "").strip().lower()
    if side not in ("yes", "no"):
        return False
    a = (asset or "").strip().upper()
    S = side.upper()
    for flag_key in (
        f"MERID_PRICE_CAP_EXCEPT_{a}_{S}",
        f"MERID_PRICE_CAP_EXCEPT_{S}",
    ):
        raw_flag = os.getenv(flag_key)
        if raw_flag not in (None, ""):
            if raw_flag.strip().lower() not in ("1", "true", "yes", "on"):
                return False
            break
    else:
        return False
    try:
        px = float(side_price_cents)
    except (TypeError, ValueError):
        return False
    lo = _cap_except_scoped_float("MERID_PRICE_CAP_EXCEPT_LO_CENTS", a, S, 75.0)
    hi = _cap_except_scoped_float("MERID_PRICE_CAP_EXCEPT_HI_CENTS", a, S, 89.99)
    if not (lo < px <= hi):
        return False
    ev_req = _cap_except_scoped_float(
        "MERID_PRICE_CAP_EXCEPT_MIN_EV_CENTS", a, S, 2.0
    )
    try:
        ev = float(net_ev_cents)
        return all(math.isfinite(v) for v in (px, lo, hi, ev, ev_req)) and ev >= ev_req
    except (TypeError, ValueError):
        return False


def _pinned_fav_maker_min_p_exception(
    held_side: Optional[str],
    asset: Optional[str],
    p_selected: float,
) -> bool:
    """Bounded probe floor for the maker-mode reachability filter.

    ``MERID_PINNED_FAV_MAKER_MIN_P=0.90`` rests on bug-era fill evidence
    (2026-11-06 vintage matrix, class b) and vetoes ~79% of the 85-91c
    shadow cohort.  This exception — the scoped-flag counterpart of
    ``_moneyness_cap_exception`` — lets a candidate with
    ``probe_floor <= p_selected < min_p`` through instead of vetoing
    ``pinned_fav_maker_low_p`` when armed:

      1. ``MERID_PINNED_FAV_MAKER_MIN_P_EXCEPT_{ASSET}_{SIDE}`` >
         ``_{SIDE}`` > ``MERID_PINNED_FAV_MAKER_MIN_P_EXCEPT`` flag on.
      2. ``p_selected`` clears ``MERID_PINNED_FAV_MAKER_MIN_P_PROBE``
         (scope precedence ``_{ASSET}_{SIDE}`` > ``_{SIDE}`` > global,
         default 0.85) — below the probe floor the veto stands.

    Every other lane gate (band, TTE, moneyness caps, EV floor, daily cap,
    post-only, engine economics) still binds; the exception only widens the
    p floor for the re-measurement cohort.  Disarmed by default — arm
    per asset/side only after the clean-era cap-probe fills land, per the
    audit's sequencing.  Fail-closed on any missing input.
    """
    side = (held_side or "").strip().lower()
    if side not in ("yes", "no"):
        return False
    a = (asset or "").strip().upper()
    S = side.upper()
    for flag_key in (
        f"MERID_PINNED_FAV_MAKER_MIN_P_EXCEPT_{a}_{S}",
        f"MERID_PINNED_FAV_MAKER_MIN_P_EXCEPT_{S}",
        "MERID_PINNED_FAV_MAKER_MIN_P_EXCEPT",
    ):
        if os.getenv(flag_key, "0").strip().lower() in ("1", "true", "yes", "on"):
            break
    else:
        return False
    try:
        pf = float(p_selected)
    except (TypeError, ValueError):
        return False
    floor = _cap_except_scoped_float(
        "MERID_PINNED_FAV_MAKER_MIN_P_PROBE", a, S, 0.85
    )
    return pf >= floor


def pinned_fav_block(
    side_price_cents: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
    p_selected: Optional[float] = None,
    held_side: Optional[str] = None,
    asset: Optional[str] = None,
) -> Optional[str]:
    """Strict pinned-favorite admission gate.

    Applies only when the lane is armed and the own-side price is in the
    lane window; returns ``None`` in both the inert case and when every
    strict condition passes.  Each failure names the violated condition.
    The gate owns band/TTE/EV; the engine's normal economics (reserves,
    evidence, throttle, book-flow, conviction, edge-bias) wrap it — the
    lane's job is to stop the pre-economics vetoes, not to weaken the
    economics that remain.

    Maker mode additionally requires ``p_selected`` (the reachability
    filter): a resting favorite bid without a strong z-distance claim is
    the configuration that measured -0.26c/contract unfiltered.  Fail
    closed when p is unavailable.

    When ``held_side``/``asset`` are supplied and
    ``MERID_PINNED_FAV_HONOR_MONEYNESS_CAPS`` is on, the per-asset
    moneyness cap applies inside the lane: a resting favorite inside the
    maker band but above the audited cap vetoes with
    ``pinned_fav_moneyness_cap``.
    """
    if not pinned_fav_enabled():
        return None
    _pf_side_scope_fail = False
    _pf_sides = pinned_fav_sides()
    if _pf_sides != frozenset(("yes", "no")):
        # Production always passes held_side; fail closed when a scoped lane
        # is asked to admit a missing or out-of-scope side.  The default
        # both-side configuration preserves the legacy/test contract.
        if str(held_side or "").strip().lower() not in _pf_sides:
            _pf_side_scope_fail = True
    if not pinned_fav_band_match(side_price_cents):
        # Fail closed when armed: a caller that forgot the band pre-check
        # must get a veto, not a pass.
        return "pinned_fav_band"
    if _pinned_fav_cell_excluded(held_side, asset):
        # 2026-11-28: settled-fill cohort audit — DOGE yes-favorites
        # -$9.22 (3 losses) and SOL no-favorites -$4.74 (2 losses) while
        # sibling cells stayed positive; cell-level exclusion removes
        # only the measured-losing cohort (MERID_PINNED_FAV_EXCLUDE_CELLS).
        return "pinned_fav_cell_excluded"
    if (
        pinned_fav_honor_moneyness_caps()
        and side_price_cents is not None
        and held_side is not None
    ):
        _cap = _moneyness_max_entry_price_cents(held_side, asset)
        if _cap is not None and float(side_price_cents) > _cap and not (
            moneyness_ev_relief(held_side, asset, side_price_cents, net_ev_cents)
            or _moneyness_cap_exception(
                held_side, asset, float(side_price_cents), net_ev_cents
            )
        ):
            return "pinned_fav_moneyness_cap"
    if tte_seconds is None or not (
        _pinned_fav_min_tte() <= float(tte_seconds) <= _pinned_fav_max_tte()
    ):
        return "pinned_fav_tte"
    if pinned_fav_maker_mode():
        try:
            _p = float(p_selected) if p_selected is not None else None
        except (TypeError, ValueError):
            _p = None
        if _p is None or not math.isfinite(_p):
            return "pinned_fav_maker_no_p"
        if _p < _pinned_fav_maker_min_p() and not _pinned_fav_maker_min_p_exception(
            held_side, asset, _p
        ):
            return "pinned_fav_maker_low_p"
    ev = _finite_or_none(net_ev_cents)
    if ev is None or ev < _pinned_fav_min_ev_cents_at_tte(tte_seconds):
        return "pinned_fav_low_ev"
    if pinned_fav_cap_remaining() <= 0:
        return "pinned_fav_daily_cap"
    if _pf_side_scope_fail:
        # 2026-12-18: every non-scope lane condition passed (band, cells,
        # moneyness, TTE, maker-p, EV, caps).  Zero shadow coverage exists
        # for the NO-side pin cohort and the realized evidence is mixed
        # (SOL no-favorites -$4.74 vs DOGE no-favorites clean) — genuinely
        # uncertain, the exact profile bounded live probes exist to
        # measure.  Probe EV floor (default +2c) is far stricter than the
        # lane's own floor.
        try:
            from merid.prediction import scope_probe as _sp

            if _sp.try_probe_admit(
                "pinned", asset, held_side, net_ev_cents,
                price_cents=side_price_cents,
            ):
                return None
        except Exception:
            pass
        return "pinned_fav_side"
    return None


def _pinned_fav_excluded_cells() -> frozenset:
    """``(asset, side)`` cells banned from pinned-fav admission.

    ``MERID_PINNED_FAV_EXCLUDE_CELLS`` — comma-separated ``ASSET:SIDE``
    pairs (case-insensitive; asset may carry a ``_15M`` suffix).  Added
    2026-11-28 after the settled-fill cohort split showed the lane's
    losses concentrated in specific cells while sibling cells stayed
    positive: DOGE yes-favorites -$9.22 (3 losses, 80% win vs ~94%
    needed at this payoff asymmetry) and SOL no-favorites -$4.74
    (2 losses, 87.5% win vs ~92% needed), while BTC/ETH and the
    opposite-side cells of the same assets ran clean.  A cell exclusion
    is the surgical version of a floor tighten — it removes only the
    measured-losing cohort instead of re-vetoing the whole lane.
    """
    raw = os.environ.get("MERID_PINNED_FAV_EXCLUDE_CELLS", "")
    cells = set()
    for tok in str(raw).split(","):
        tok = tok.strip().lower()
        if ":" not in tok:
            continue
        a, s = tok.split(":", 1)
        a = a.strip()
        if a.endswith("_15m"):
            a = a[:-4]
        s = s.strip()
        if a and s in ("yes", "no"):
            cells.add((a, s))
    return frozenset(cells)


def _pinned_fav_cell_excluded(held_side: Optional[str], asset: Optional[str]) -> bool:
    side = (held_side or "").strip().lower()
    if side not in ("yes", "no") or not asset:
        return False
    a = str(asset).strip().upper()
    if a.endswith("_15M"):
        a = a[:-4]
    return (a.lower(), side) in _pinned_fav_excluded_cells()


def pinned_fav_daily_max() -> int:
    """Per-day cap on pinned-fav lane order submissions (bounded probe).

    The lane is an evidence-buying instrument for a cohort the legacy
    economics have never admitted: its claimed net EV is structurally
    negative under the current reserve stack while the settled-outcome
    counterfactual measured +1.9..+7.3c/contract.  A fixed daily budget
    keeps the probe bounded while its own fills replace the counterfactual
    basis.
    """
    return int(_env_float("MERID_PINNED_FAV_DAILY_MAX", 12.0))


def pinned_fav_state_path() -> str:
    return os.environ.get(
        "MERID_PINNED_FAV_STATE_PATH", "data/pinned_fav_fills.json"
    )


_pinned_fav_counter_lock = threading.RLock()


def _pinned_fav_count_for_day(path: str, day: str) -> int:
    """Read the emission budget, rolling over only to a later UTC day."""
    try:
        from utils.durable_paths import load_json_doc_cached
        rec = load_json_doc_cached(path)
    except FileNotFoundError:
        return 0
    stored_day = rec["date"]
    if not isinstance(stored_day, str) or datetime.strptime(
        stored_day, "%Y-%m-%d"
    ).date().isoformat() != stored_day:
        raise ValueError("invalid pinned-favorite budget date")
    count = rec["count"]
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("invalid pinned-favorite budget count")
    if stored_day > day:
        raise ValueError("pinned-favorite budget date is ahead of host UTC date")
    return count if stored_day == day else 0


def pinned_fav_fills_today(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    """Pinned-fav decision emissions for the current UTC day; fail closed."""
    now = time.time() if now is None else float(now)
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    with _pinned_fav_counter_lock:
        try:
            return _pinned_fav_count_for_day(path or pinned_fav_state_path(), day)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.error("Pinned-favorite budget unavailable; failing closed: %s", exc)
            return max(0, pinned_fav_daily_max())


def pinned_fav_cap_remaining(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    return max(0, pinned_fav_daily_max() - pinned_fav_fills_today(path, now))


def record_pinned_fav_submission(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    """Increment today's pinned-fav decision-emission counter; returns new count.

    Emissions, including those rejected downstream, consume the daily budget.
    """
    now = time.time() if now is None else float(now)
    p = path or pinned_fav_state_path()
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    with _pinned_fav_counter_lock:
        count = _pinned_fav_count_for_day(p, day) + 1
        directory = os.path.dirname(p) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as f:
                tmp = f.name
                json.dump({"date": day, "count": count}, f)
            os.replace(tmp, p)
            from utils.durable_paths import update_json_doc_cache
            update_json_doc_cache(p, {"date": day, "count": count})
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        return count


def refund_pinned_fav_submission(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    """Refund one pinned-fav emission that died before venue submission.

    2026-11-26 (operator-directed): pre-submission rejects — router
    kill-switch, band-floor, slot-allocation, reprice — consumed the daily
    emission budget without ever becoming an order (zero capital at risk,
    zero fill information).  Observed 2026-11-25: 480 emissions -> 8 venue
    submissions -> the lane went dark on rejects, not on trading.  The
    counter now tracks venue-bound orders: the emission increment stays
    race-free at decision time and the router refunds each attempt that
    terminalizes REJECTED without an exchange request ever being sent.
    Clamped at 0; returns the new count.
    """
    now = time.time() if now is None else float(now)
    p = path or pinned_fav_state_path()
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    with _pinned_fav_counter_lock:
        try:
            count = max(0, _pinned_fav_count_for_day(p, day) - 1)
        except (OSError, ValueError, TypeError, KeyError):
            return 0
        directory = os.path.dirname(p) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as f:
                tmp = f.name
                json.dump({"date": day, "count": count}, f)
            os.replace(tmp, p)
            from utils.durable_paths import update_json_doc_cache
            update_json_doc_cache(p, {"date": day, "count": count})
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        return count


# ---------------------------------------------------------------------------
# Late-edge probe (2026-11-13): bounded TTE-floor exception lane
# ---------------------------------------------------------------------------
#
# The generic engine floor ``MERID_ENTRY_MIN_SECONDS_TO_EXPIRY`` (default
# 120s) and the regime classifier's ``MERID_REGIME_MIN_TTE_FLOOR_S`` (90s)
# were set from pre-2026-10 execution data: taker fills inside the final
# two minutes were the most adversely selected cohort on the old stack.
# The current stack is different — maker/bid-priced evaluation, the
# reserve-stacked EV gate, per-asset moneyness caps, tail calibration, and
# the settlement lane all post-date that measurement — but the floor still
# vetoes every ordinary candidate below 120s regardless of claimed edge.
#
# This lane re-opens a *bounded* slice of that window for measurement and
# execution under current-code economics:
#
#   * price band   MERID_LATE_EDGE_PROBE_PRICE_LO/HI_CENTS (default
#                  10.0 / 69.99) — the mid-band where the 2026-11-06 audit
#                  measured the least-toxic late cells; disjoint from the
#                  pinned-fav band (>=92c), the settlement lane (<60s TTE),
#                  and every other lane's TTE floor (>=120s).
#   * TTE window   MERID_LATE_EDGE_PROBE_MIN_TTE_S (default 60s) up to the
#                  generic engine floor itself — above the settlement
#                  lane's domain, below the normal entry floor.
#   * basis        MERID_LATE_EDGE_PROBE_BASIS (default "bid") — maker-only.
#                  Web evidence on 15m crypto binaries is unambiguous that
#                  the late window's edge is a *resting* edge: taker flow
#                  inside the final minutes is the adverse-selection
#                  cohort, while post-only bids at fair value are the
#                  configuration external Kalshi makers measured positive.
#   * EV floor     MERID_LATE_EDGE_PROBE_MIN_EV_CENTS (default +3.0) —
#                  stricter than the ordinary bound: the reserve stack
#                  already charges late-window uncertainty, so the probe
#                  demands clearly-positive claimed edge rather than
#                  relaxing the economics.
#   * scope        MERID_LATE_EDGE_PROBE_SIDES / _ASSETS.
#   * budget       MERID_LATE_EDGE_PROBE_DAILY_MAX durable submissions/day.
#
# The lane is additive, never substitutive: a probe-domain side still must
# clear every ordinary gate (depth, tail, evidence, throttle, bookflow,
# conviction, regime, countertrend, moneyness caps, canonical range).  The
# probe bar is an *extra* veto on top of the normal path for its domain —
# it can only make the late window stricter, never admit what the normal
# gates would reject.  ``MERID_LATE_EDGE_PROBE_ENABLED=0`` disables the
# floor exemption and every probe gate; the generic floor is untouched.


def late_edge_probe_enabled() -> bool:
    return _env_flag("MERID_LATE_EDGE_PROBE_ENABLED", False)


def _late_edge_probe_lo() -> float:
    return _env_float("MERID_LATE_EDGE_PROBE_PRICE_LO_CENTS", 10.0)


def _late_edge_probe_hi() -> float:
    return _env_float("MERID_LATE_EDGE_PROBE_PRICE_HI_CENTS", 69.99)


def _late_edge_probe_min_tte() -> float:
    return _env_float("MERID_LATE_EDGE_PROBE_MIN_TTE_S", 60.0)


def _late_edge_probe_max_tte() -> float:
    """Probe domain tops out at the generic engine entry floor itself.

    Reading the same env the engine floor uses keeps the two consistent:
    raising ``MERID_ENTRY_MIN_SECONDS_TO_EXPIRY`` widens the probe window
    automatically, lowering it shrinks the probe to nothing rather than
    leaving a gap above the floor where the lane still claims domain.
    """
    return _env_float("MERID_ENTRY_MIN_SECONDS_TO_EXPIRY", 120.0)


def late_edge_probe_sides() -> frozenset:
    raw = os.environ.get("MERID_LATE_EDGE_PROBE_SIDES", "yes,no")
    return frozenset(s.strip().lower() for s in raw.split(",") if s.strip())


def late_edge_probe_assets() -> frozenset:
    raw = os.environ.get(
        "MERID_LATE_EDGE_PROBE_ASSETS", "BTC,ETH,SOL,XRP,DOGE"
    )
    return frozenset(a.strip().upper() for a in raw.split(",") if a.strip())


def _late_edge_probe_min_ev_cents() -> float:
    return _env_float("MERID_LATE_EDGE_PROBE_MIN_EV_CENTS", 3.0)


def _late_edge_probe_basis() -> str:
    return os.environ.get("MERID_LATE_EDGE_PROBE_BASIS", "bid").strip().lower()


def late_edge_probe_band_match(price_cents: Optional[float]) -> bool:
    """True when the own-side executable price sits inside the probe band.

    Flag-independent on purpose (same contract as ``pinned_fav_band_match``):
    the decision engine uses it to apply the probe veto to in-band sides
    even on evaluations where the lane flag state is ambiguous, so an
    in-band candidate can never ride ordinary gates below the floor
    unmeasured.
    """
    if price_cents is None:
        return False
    try:
        p = float(price_cents)
    except (TypeError, ValueError):
        return False
    return _late_edge_probe_lo() <= p <= _late_edge_probe_hi()


def late_edge_probe_scope_match(
    side: Optional[str], asset: Optional[str]
) -> bool:
    """Side/asset scope check.  Missing side fails closed; a missing asset
    passes only when it names a scoped asset — an empty scope list scopes
    to nothing (fail closed)."""
    if side is None or str(side).strip().lower() not in late_edge_probe_sides():
        return False
    assets = late_edge_probe_assets()
    if not assets:
        return False
    return str(asset or "").strip().upper() in assets


def late_edge_probe_reachable(
    side_price_cents: Optional[float],
    tte_seconds: Optional[float],
    side: Optional[str] = None,
    asset: Optional[str] = None,
) -> bool:
    """Reachability check for the agent_grid classifier bypass.

    Lets an own-side bid inside the probe band below the regime classifier's
    TTE floor reach ``compute_trade_decision``, which owns the strict lane
    gate.  False unless the lane is armed AND price/TTE/scope are inside
    the lane window.  ``side``/``asset`` are optional for backward
    compatibility; when supplied they must match the scope lists.
    """
    if not late_edge_probe_enabled():
        return False
    if not late_edge_probe_band_match(side_price_cents):
        return False
    if tte_seconds is None:
        return False
    try:
        tte = float(tte_seconds)
    except (TypeError, ValueError):
        return False
    if not (_late_edge_probe_min_tte() <= tte <= _late_edge_probe_max_tte()):
        return False
    if side is not None and not late_edge_probe_scope_match(side, asset):
        return False
    return True


def late_edge_probe_tte_exempt(
    *,
    yes_bid_cents: Optional[float],
    no_bid_cents: Optional[float],
    seconds_to_expiry: Optional[float],
    exit_only_cutoff: float,
    entry_price_basis: Optional[str],
    asset: Optional[str] = None,
) -> bool:
    """Candidate-level engine-floor exemption for the probe lane.

    The generic ``min_tte_entry_disabled`` floor rejects the whole
    candidate; this hands *only* probe-domain candidates to the engine's
    per-side gates.  Requires the lane armed, the configured entry basis
    (maker bid by default — the late window's measured edge is a resting
    edge, not a taker one), TTE inside the probe window and above the
    exit-only cutoff, and at least one own-side bid inside the band whose
    side/asset scope matches.  Fail-closed on any missing input.
    """
    if not late_edge_probe_enabled():
        return False
    if entry_price_basis != _late_edge_probe_basis():
        return False
    if seconds_to_expiry is None:
        return False
    try:
        tte = float(seconds_to_expiry)
    except (TypeError, ValueError):
        return False
    if not (_late_edge_probe_min_tte() <= tte <= _late_edge_probe_max_tte()):
        return False
    if tte <= float(exit_only_cutoff):
        return False
    for side, px in (("yes", yes_bid_cents), ("no", no_bid_cents)):
        if (
            late_edge_probe_band_match(px)
            and late_edge_probe_scope_match(side, asset)
        ):
            return True
    return False


def late_edge_probe_block(
    side_price_cents: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
    side: Optional[str] = None,
    asset: Optional[str] = None,
    entry_price_basis: Optional[str] = None,
) -> Optional[str]:
    """Strict late-edge probe gate — an *additional* veto, never a rescue.

    Returns ``None`` when the lane is inert for this side (disabled, price
    outside the band, TTE outside the probe window, side/asset out of
    scope, or wrong entry basis) AND when every probe condition passes.
    The caller treats a non-``None`` return as a veto on the normal
    qualify path for that side; the ordinary economics, structural gates,
    and lane-owned alternatives are unaffected either way.

    The EV leg reads the same reserve-stacked ``net_edge`` the normal path
    compares — the probe demands *more* claimed edge than the ordinary
    bound, not less, because the late window's fill distribution is the
    least certain on the book.
    """
    if not late_edge_probe_enabled():
        return None
    if not late_edge_probe_band_match(side_price_cents):
        return None
    if (
        entry_price_basis is not None
        and entry_price_basis != _late_edge_probe_basis()
    ):
        return None
    if not late_edge_probe_scope_match(side, asset):
        return None
    # Unlike the band-owning lanes, the probe shares its price band with
    # the ordinary path — outside its TTE window it must be fully inert
    # (None), never a veto, or every in-band side above the floor would
    # be blocked by a lane that does not own them.
    if tte_seconds is None:
        return None
    try:
        tte = float(tte_seconds)
    except (TypeError, ValueError):
        return None
    if not (_late_edge_probe_min_tte() <= tte <= _late_edge_probe_max_tte()):
        return None
    ev = _finite_or_none(net_ev_cents)
    if ev is None or ev < _late_edge_probe_min_ev_cents():
        return "late_edge_probe_low_ev"
    if late_edge_probe_cap_remaining() <= 0:
        return "late_edge_probe_daily_cap"
    return None


def late_edge_probe_admits(
    side_price_cents: Optional[float],
    tte_seconds: Optional[float],
    side: Optional[str] = None,
    asset: Optional[str] = None,
    entry_price_basis: Optional[str] = None,
) -> bool:
    """True when a qualified selection sits inside the probe domain.

    Used to stamp ``decision_lane="late_edge_probe"`` on admissions the
    floor exemption let through — the cohort must stay separable in the
    outcome joins so fill quality (the metric that decides whether this
    window deserves a wider bound) is measurable per lane.
    """
    if not late_edge_probe_enabled():
        return False
    if not late_edge_probe_band_match(side_price_cents):
        return False
    if (
        entry_price_basis is not None
        and entry_price_basis != _late_edge_probe_basis()
    ):
        return False
    if not late_edge_probe_scope_match(side, asset):
        return False
    if tte_seconds is None:
        return False
    try:
        tte = float(tte_seconds)
    except (TypeError, ValueError):
        return False
    return _late_edge_probe_min_tte() <= tte <= _late_edge_probe_max_tte()


def late_edge_probe_daily_max() -> int:
    """Per-day cap on probe lane order submissions (bounded bleed).

    The lane exists to re-measure a cohort the generic floor excluded; a
    fixed daily budget keeps the probe bounded while its own fills replace
    the counterfactual basis.  24/day across five assets is ~5 per asset —
    enough to accumulate settled outcomes within days, small enough that a
    mispriced window cannot bleed the account.
    """
    return int(_env_float("MERID_LATE_EDGE_PROBE_DAILY_MAX", 24.0))


def late_edge_probe_state_path() -> str:
    return os.environ.get(
        "MERID_LATE_EDGE_PROBE_STATE_PATH", "data/late_edge_probe_fills.json"
    )


_late_probe_counter_lock = threading.RLock()


def _late_probe_count_for_day(path: str, day: str) -> int:
    """Read the emission budget, rolling over only to a later UTC day."""
    try:
        from utils.durable_paths import load_json_doc_cached
        rec = load_json_doc_cached(path)
    except FileNotFoundError:
        return 0
    stored_day = rec["date"]
    if not isinstance(stored_day, str) or datetime.strptime(
        stored_day, "%Y-%m-%d"
    ).date().isoformat() != stored_day:
        raise ValueError("invalid late-edge-probe budget date")
    count = rec["count"]
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("invalid late-edge-probe budget count")
    if stored_day > day:
        raise ValueError("late-edge-probe budget date is ahead of host UTC date")
    return count if stored_day == day else 0


def late_edge_probe_fills_today(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    """Probe decision emissions for the current UTC day; fail closed."""
    now = time.time() if now is None else float(now)
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    with _late_probe_counter_lock:
        try:
            return _late_probe_count_for_day(
                path or late_edge_probe_state_path(), day
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.error(
                "Late-edge-probe budget unavailable; failing closed: %s", exc
            )
            return max(0, late_edge_probe_daily_max())


def late_edge_probe_cap_remaining(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    return max(
        0, late_edge_probe_daily_max() - late_edge_probe_fills_today(path, now)
    )


def record_late_edge_probe_submission(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    """Increment today's probe decision-emission counter; returns new count.

    Emissions, including those rejected downstream, consume the daily budget.
    """
    now = time.time() if now is None else float(now)
    p = path or late_edge_probe_state_path()
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    with _late_probe_counter_lock:
        count = _late_probe_count_for_day(p, day) + 1
        directory = os.path.dirname(p) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as f:
                tmp = f.name
                json.dump({"date": day, "count": count}, f)
            os.replace(tmp, p)
            from utils.durable_paths import update_json_doc_cache
            update_json_doc_cache(p, {"date": day, "count": count})
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        return count


# ---------------------------------------------------------------------------
# pinned_fav fade/book submit gates + resting RTI-fade cancel (2026-11-27)
# ---------------------------------------------------------------------------
#
# Postmortem KXDOGE15M-26NOV261915-15: a pf YES@93 maker entry filled ~12s
# after submit into a -0.2%/80s DOGE spot dump (emergency exit @5c, -530c).
# The Kalshi book lagged the CF-RTI settlement index — the same lead-lag the
# FollowSM Polymarket Up/Down study measured at 44-227ms during taker
# sweeps.  The realized-loss mechanism is *resting-fill into an active
# fade*, so the defense has two layers sharing one signal:
#
# 1. ``pinned_fav_fade_return`` — adverse-signed fast-leg RTI return,
#    consumed by the submit-time veto (order_router pre-submit gate) and
#    the resting-order cancel (resting_order_monitor).
# 2. Submit gates (router, pf + post-only only): ``pf_fade`` (shadow
#    default until calibrated), ``pf_locked_book`` (enforce default —
#    book coherence, not an edge claim), ``pf_decision_stale`` (30s).
# 3. Resting cancel (monitor, pf lane only): mode env off|shadow|enforce.


def pinned_fav_fade_return(asset: str, side: str) -> Optional[float]:
    """Adverse-signed settlement-index fast-leg return for a pf held side.

    Returns the CF-RTI log return over the fast leg (10s, falling back to
    30s when the 10s pair is unavailable) signed so that *positive means
    moving against the held side*: a YES entry is hurt by falling spot
    (``-rti_ret``), a NO entry by rising spot (``+rti_ret``).  ``None``
    when RTI history is unavailable — callers fail open, matching every
    other microstructure gate in this module.  Assumes a buy-side entry
    (the only shape the pf lane emits); sell-side callers must flip the
    sign themselves.
    """
    try:
        from merid.data.cf_rti_adapter import get_rti_return
    except Exception:
        return None
    ret: Optional[float] = None
    for _lb in (10.0, 30.0):
        try:
            ret = get_rti_return(str(asset).upper(), _lb)
        except Exception:
            ret = None
        if ret is not None:
            break
    if ret is None:
        return None
    try:
        ret_f = float(ret)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ret_f):
        return None
    _held = str(side or "").lower()
    _held_no = "no" in _held and "yes" not in _held
    return ret_f if _held_no else -ret_f


def pinned_fav_fade_veto_mode() -> str:
    """off|shadow|enforce for the submit-time RTI fade veto (default shadow)."""
    return os.environ.get("MERID_PINNED_FAV_FADE_VETO", "shadow").strip().lower()


def pinned_fav_fade_bp() -> float:
    """Adverse fast-leg magnitude in basis points that trips the fade veto."""
    return _env_float("MERID_PINNED_FAV_FADE_BP", 10.0)


def pinned_fav_locked_book_mode() -> str:
    """off|shadow|enforce for the locked/crossed-book submit veto."""
    return os.environ.get(
        "MERID_PINNED_FAV_LOCKED_BOOK_VETO", "enforce"
    ).strip().lower()


def pinned_fav_locked_book_min_s() -> float:
    """Seconds a locked/crossed BBO must persist across gate evaluations
    before it counts as a *persistent* lock (enforce trigger alongside the
    RTI-fade coincidence).  <=0 disables the persistence trigger."""
    return _env_float("MERID_PINNED_FAV_LOCKED_BOOK_MIN_S", 2.0)


def pinned_fav_max_decision_age_s() -> float:
    """pf-scoped decision->submit age bound in seconds; <=0 disables."""
    return _env_float("MERID_PINNED_FAV_MAX_DECISION_AGE_S", 30.0)


def resting_pf_fade_mode() -> str:
    """off|shadow|enforce for the resting-order RTI fade cancel."""
    return os.environ.get("MERID_RESTING_PF_FADE_MODE", "shadow").strip().lower()


def resting_pf_fade_bp() -> float:
    """Adverse fast-leg magnitude (bp) that trips the resting fade cancel."""
    return _env_float("MERID_RESTING_PF_FADE_BP", 10.0)


# ---------------------------------------------------------------------------
# pf_taker shadow qualification (2026-11-27, post-restart missed-entry audit)
#
# 24h touchability replay: 23/24 unfilled pf resting orders never had their
# side-aware ask reach the limit (min gap 0.4-3.4c) — the favorite ran away
# and the passive bid was never marketable.  Internal calibration (3d, 58
# settled pf fills): 94.8% win rate at avg 94.0c => taker EV is positive
# ONLY at ask <= ~94c (breakeven 94.39% at 94c incl. taker fee); >=95c is
# negative.  DOGE's realized cohort is 77.8% (the -870c pin-break) — taker
# is negative at any price >= 78c there.  The shadow detector logs every pf
# candidate whose taker alternative would have cleared the edge screen so
# the enforce decision is counterfactual-measured, per house rule.
# ---------------------------------------------------------------------------


def pf_taker_shadow_enabled() -> bool:
    """off|on for the pf taker-alternative shadow telemetry (default on —
    pure measurement, no orders)."""
    return _env_flag("MERID_PF_TAKER_SHADOW", True)


def pf_taker_max_ask_cents() -> float:
    """Max side-aware ask (cents) for the taker alternative to qualify."""
    return _env_float("MERID_PF_TAKER_MAX_ASK", 94.0)


def pf_taker_min_edge_cents() -> float:
    """Min taker EV per contract (cents) for the shadow to qualify:
    p_sel*100 - ask - taker_fee >= this."""
    return _env_float("MERID_PF_TAKER_MIN_EDGE_CENTS", 0.5)


def pf_taker_exclude_assets() -> str:
    """Comma-separated assets excluded from the taker shadow (default DOGE —
    77.8% realized win rate makes taker negative at any in-band price)."""
    return os.environ.get("MERID_PF_TAKER_EXCLUDE_ASSETS", "DOGE")


def pf_taker_enforce_enabled() -> bool:
    """off|on for the pf taker enforce lane (default off).  When on, a pf
    buy candidate that qualifies under the same screens as the shadow
    (ask <= MAX_ASK, EV/ct >= MIN_EDGE, asset not excluded, fade gates
    already passed upstream) submits a marketable IOC at the ask INSTEAD
    of the resting maker bid — the 2026-11-28 shadow cohort went 6/6 with
    4/6 total maker misses, so the certain fill is worth the 1c spread
    on qualifying candidates."""
    return _env_flag("MERID_PF_TAKER_ENFORCE", False)


def pf_taker_enforce_max_per_day() -> int:
    """Daily cap on pf taker enforce submissions (pilot bound)."""
    try:
        return max(0, int(os.environ.get("MERID_PF_TAKER_ENFORCE_MAX_PER_DAY", "20")))
    except Exception:
        return 20


def pf_taker_enforce_max_contracts() -> int:
    """Per-order contract cap for pf taker enforce (pilot size bound —
    taker pays full spread+fee, so size stays below the maker 5-6ct)."""
    try:
        return max(1, int(os.environ.get("MERID_PF_TAKER_ENFORCE_MAX_CONTRACTS", "3")))
    except Exception:
        return 3


def cheap_longshot_edge_block(
    side: str,
    price_cents: Optional[float],
    net_ev_cents: Optional[float],
) -> Optional[str]:
    """Veto cheap out-of-the-money entries whose edge cannot overcome the
    favorite-longshot bias documented in short-dated crypto binary markets.

    Loss class (2026-12-15 KXETH15M-2345 NO@35 settled YES — full-stake
    -35c): the driftless Bachelier model computed p_no = 0.386 when spot
    was 15-26bp above the strike with 10 minutes remaining.  The market
    priced NO at 35c.  The system read a phantom +3.6c gross edge
    (38.6 - 35) and entered.  ETH stayed above the strike the entire
    window; the contract expired worthless.

    The phantom edge is structural, not incidental.  Calibration studies
    of Kalshi crypto binary ladders (ContractTax, n=318 settled markets;
    PredictDesks, n=93 daily markets; NBER WP 35845) document that
    contracts priced at 30-39c settle in-the-money only 14.3% of the
    time — a 20.7pp overpricing.  At 40-49c the settle rate is 37%
    (-8pp).  At 20c the true rate is 11-13% (-7-9pp).  Below 10-15c the
    documented win rate is approximately zero (0/110 in one sample).
    The favorite-longshot bias means the market price of a cheap binary
    is ALREADY inflated above the true probability by retail demand for
    lottery tickets.  When a driftless diffusion model says p = 38.6%
    and the market is at 35c, the model is not seeing alpha — it is
    seeing the gap between a continuous-diffusion idealization and a
    market that has already priced in more information than the model
    possesses.

    The magnitude of overpricing far exceeds any plausible model edge:
    even a perfectly calibrated model would need to overcome a 5-20pp
    structural haircut before reaching zero EV.  A claimed edge of
    +1-3c on a sub-45c binary is noise relative to the documented
    mispricing — the entry is a negative-expectation lottery ticket
    purchased at retail-inflated prices.

    Tiers:
      * price < ``MERID_CHEAP_LOTTO_HARD_FLOOR_C`` (default 20c):
        unconditional veto.  The documented win rate approaches zero
        and no model edge can overcome it.
      * ``HARD_FLOOR <= price < MERID_CHEAP_LOTTO_PREMIUM_BELOW_C``
        (default 45c): veto unless net_ev >=
        ``MERID_CHEAP_LOTTO_MIN_EDGE_C`` (default 4.0c).  The 4c
        premium approximates the documented FLB overpricing in the
        20-45c band; anything less is phantom edge.
      * price >= 45c: no additional constraint (the FLB magnitude is
        small enough that normal edge requirements suffice).

    Binds every admission path at the same sites as the spike/orbiter
    guards.  Reversal/fade entries are exempt at the binding site
    (consistent with spike/orbiter treatment) but the sub-20c hard
    floor has no exemptions — even a reversal scalp should never buy
    a contract with a documented ~zero win rate.
    """
    if not _env_flag("MERID_CHEAP_LOTTO_GUARD_ENABLED", True):
        return None
    if price_cents is None or net_ev_cents is None:
        return None
    try:
        px = float(price_cents)
        nev = float(net_ev_cents)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(px) or not math.isfinite(nev):
        return None
    hard_floor = _env_float("MERID_CHEAP_LOTTO_HARD_FLOOR_C", 20.0)
    if px < hard_floor:
        return f"cheap_longshot_hard_floor(px={px:.0f}c<{hard_floor:.0f}c)"
    premium_below = _env_float("MERID_CHEAP_LOTTO_PREMIUM_BELOW_C", 45.0)
    if px < premium_below:
        min_edge = _env_float("MERID_CHEAP_LOTTO_MIN_EDGE_C", 4.0)
        if nev < min_edge:
            return (
                f"cheap_longshot_flb_premium(px={px:.0f}c,"
                f"ev={nev:.1f}c<{min_edge:.1f}c)"
            )
    return None


def cheap_longshot_hard_floor_block(
    price_cents: Optional[float],
) -> Optional[str]:
    """Sub-20c hard floor ONLY — binds admission paths (reversal_scalp)
    that are exempt from the FLB premium tier because fading is their
    structural thesis.  Even a fade thesis cannot justify a contract
    with a documented ~zero win rate (PredictDesks: sub-10c won 0/110;
    ContractTax: 10-19c settles 4.7%)."""
    if not _env_flag("MERID_CHEAP_LOTTO_GUARD_ENABLED", True):
        return None
    if price_cents is None:
        return None
    try:
        px = float(price_cents)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(px):
        return None
    hard_floor = _env_float("MERID_CHEAP_LOTTO_HARD_FLOOR_C", 20.0)
    if px < hard_floor:
        return f"cheap_longshot_hard_floor(px={px:.0f}c<{hard_floor:.0f}c)"
    return None
