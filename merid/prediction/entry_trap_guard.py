"""Shared anti-trap admission guard — applies to EVERY emitted entry lane.

2026-10-20 audit findings this gate exists to stop:

* The window-quota book-drop veto was lane-local, so other lanes kept
  buying into collapsing books.  KXBTC15M-0515 emitted YES@59 while its
  own ask fell 66->59c in 9s; KXETH15M-0515 YES@36 carried a -11.5c/30s
  markout; DOGE/XRP same-window YES emits hit the same pattern.  A
  falling own-side ask is informed flow repricing faster than our lagging
  inputs (r60/regime/calibration) can see — buying it is the measured
  dip-chase failure (Graveyard 15m study: -8.3c/fill).
* Sticky-calibration phantom edge: the candidate's claimed edge appeared
  only because the market moved while p_calibrated did not.  When the
  own-side ask drops materially but the model claim is static, the edge
  is not real — it is staleness.
* Whipsaw / flat regimes: FlatTrapFilter flags chop where any directional
  entry pays spread+fees for noise.  The trap veto applies to every lane;
  the flat veto applies only to spread-crossing (taker) emissions — a
  resting maker bid in a flat book is the one externally-validated edge
  on this product, while a taker buy in a flat book is a guaranteed bleed.
* Correlated-basket stacking: all five 15m crypto series are one move.
  2026-10-20 0515 emitted YES on all five series into a single down leg
  (BTC -59c, ETH -36c, DOGE -26c).  Same-direction emissions across the
  basket are capped per window (MERID_BASKET_SAME_SIDE_MAX, default 2).

Everything here is a pure function of already-collected per-ticker history
plus a small process-local emission registry — no I/O, no venue calls.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Dict, Optional, Tuple

from utils.logger import get_logger

logger = get_logger("merid.prediction.entry_trap_guard")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except Exception:
        return default


def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes")


# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

def trap_veto_enabled() -> bool:
    """Master switch for the shared gate.  Default ON."""
    return _env_flag("MERID_ENTRY_TRAP_VETO_ENABLED", True)


def book_lookback_s() -> float:
    return _env_float("MERID_ENTRY_TRAP_LOOKBACK_S", 45.0)


def book_drop_veto_c() -> float:
    """Own-side ask drop inside the lookback that vetoes the entry."""
    return _env_float("MERID_ENTRY_TRAP_DROP_C", 5.0)


def sticky_p_drop_c() -> float:
    """Smaller ask drop that vetoes when the model claim did not move."""
    return _env_float("MERID_ENTRY_TRAP_STICKY_P_DROP_C", 3.0)


def sticky_p_drop_c_for_lane(lane: Optional[str]) -> float:
    """Lane-aware sticky-p drop threshold.

    pinned_fav's calibrated p is static *by design* — the lane only fires on
    converged favorites, so ordinary 3c ask oscillation is repricing noise,
    not staleness evidence.  Its pin-break bound remains the shared
    ``MERID_ENTRY_TRAP_DROP_C`` hard veto; the sticky-p branch is widened to
    match so it cannot fire below the hard veto for this lane.
    """
    if "pinned_fav" in str(lane or ""):
        return _env_float("MERID_ENTRY_TRAP_STICKY_P_DROP_PINNED_FAV_C", 5.0)
    return sticky_p_drop_c()


def sticky_p_max_dp() -> float:
    """Max |Δp_calibrated| (probability units) tolerated as 'static'."""
    return _env_float("MERID_ENTRY_TRAP_STICKY_P_MAX_DP", 0.02)


def flat_trap_enabled() -> bool:
    return _env_flag("MERID_ENTRY_FLAT_TRAP_ENABLED", True)


def exempt_lanes() -> Tuple[str, ...]:
    """Lanes exempt from the sticky-p veto (banked-sample p is legitimately
    static for the settlement-convergence lane — its edge IS the divergence
    between the banked average and the terminal tick the book quotes).

    2026-12-18: cheap_no_settle joins the default — its p is a fixed
    cohort prior (MERID_CHEAP_NO_COHORT_PRIOR_P) that is static *by design*;
    it makes no microstructure claim that could go stale."""
    raw = os.environ.get(
        "MERID_ENTRY_TRAP_EXEMPT_LANES", "settlement_convergence,cheap_no_settle"
    )
    return tuple(s.strip() for s in raw.split(",") if s.strip())


def book_drop_veto_c_for_lane(lane: Optional[str]) -> float:
    """Lane-aware hard-drop threshold for the own-side-ask collapse veto.

    2026-12-18: cheap_no_settle's validated cohort IS first-touch entries
    into a falling NO ask — the measured +4.19c settle-hold edge was
    measured at exactly those entries, so the post-entry decline
    distribution the guard protects against is already inside the
    measurement.  The generic 5c veto mechanically removes the cohort's
    defining entry texture.  The lane keeps a wide crash-level ceiling
    (default 15c/45s): a collapse of that velocity is a genuine news/flash
    anomaly — precisely when a static population prior is least
    trustworthy.  Rollback: MERID_ENTRY_TRAP_DROP_CHEAP_NO_C=5 restores
    the shared threshold.
    """
    if "cheap_no_settle" in str(lane or ""):
        return _env_float("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", 15.0)
    return book_drop_veto_c()


def flat_exempt_lanes() -> Tuple[str, ...]:
    """Lanes exempt from the flat-book AND whipsaw-trap texture vetoes —
    lanes whose profit comes from settlement convergence, not book movement,
    so their normal entry state IS a quiet in-band book (settlement
    convergence at 95-99c, pinned favorite at 92-98c, cheap_no at 37-39c,
    drift/late-taker inside their measured bands).

    2026-12-18 (texture-inversion fix): the FlatTrapFilter was built for the
    scalper chokepoint — entries whose profit IS book movement over seconds,
    where a flat/whipsawing mid means no harvestable move.  Applied to
    hold-to-settlement lanes the detector is inverted, and the inversion is
    measurable in production vetoes:

    * Integer quantization: the samples fed to the detector are
      ``int(round(mid))`` of half-cent-resolution mids.  A NO book
      oscillating 37.5-38.4 — normal thin-book texture inside the 37-39c
      cheap_no band — rounds to a constant 38, which the detector scores
      as ``flat`` (range 0 <= 2c) and vetoes as ``flat_book_taker_cross``
      for the lane's taker entries.  A book flickering 37.4/38.4 rounds to
      alternating 37/38 — every step a direction "reversal" — scored as
      ``mid_whipsaw_trap``.  Sub-cent spread noise manufactures both
      verdicts.
    * The inversion: a stable-in-band book is the cohort's *validated*
      entry texture (the settle-hold edge was measured on exactly those
      arrivals), while a mid still falling consistently through the band —
      the continuation texture behind the measured out-of-band losses —
      shows zero reversals and a wide range, so it passes every check.
      The detector as applied vetoed the good texture and waved through
      the bad one: 13 ``mid_whipsaw_trap`` vetoes on cheap_no candidates
      in the 2026-12-17/18 production window, all of them band-stable
      entries.
    * The settlement-hold lanes' economics are owned by their lane bands,
      EV floors, the hard-drop crash ceiling above, and execution-time
      band fidelity — none of which depend on second-scale book texture.

    They still face the own-side drop veto; pinned_fav's sticky-p veto is
    widened to the hard-veto level (2026-11-24) since its calibrated p is
    static by design — only a >=5c collapse is a broken pin."""
    raw = os.environ.get(
        "MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES",
        "settlement_convergence,pinned_fav,cheap_no_settle,drift_fav,late_taker_ioc",
    )
    return tuple(s.strip() for s in raw.split(",") if s.strip())


def basket_same_side_max() -> int:
    """Max same-direction emissions per 15m window across the 5 correlated
    crypto series.  2 lets a leader + one follower through; the 2026-10-20
    five-way same-side basket is the pattern this cap removes."""
    return int(_env_float("MERID_BASKET_SAME_SIDE_MAX", 2.0))


def basket_probe_fraction() -> float:
    """Weight a fixed-size probe emission carries in basket accounting.

    2026-12-18: the 2026-10-20 five-way stack this cap removes was
    FULL-SIZE correlated exposure.  A fixed 1ct probe's worst-case
    correlated loss is bounded telemetry budget, not catastrophic
    exposure — counting it as a full emission suppresses the probe
    lanes' measurement flow without a matching risk reduction.  Probe
    emissions count at this fraction (default 0.34: up to 5 probe
    siblings pass cap=2, the 6th vetoes); full-size emissions keep
    weight 1.0.  Set 1.0 to restore count-based semantics.
    """
    return _env_float("MERID_BASKET_SAME_SIDE_PROBE_FRACTION", 0.34)


def emission_weight_for_lane(lane: Optional[str]) -> float:
    """Basket-accounting weight for an emission from ``lane`` — fractional
    for fixed-size probe lanes, full weight otherwise."""
    raw = os.environ.get("MERID_FIXED_SIZE_PROBE_LANES", "")
    probes = {s.strip() for s in raw.split(",") if s.strip()}
    if str(lane or "") in probes:
        return basket_probe_fraction()
    return 1.0


def price_momentum_enabled() -> bool:
    """Gradual-drift momentum veto (2026-12-01, post XRP NO@79 loss).

    The sharp ``own_side_ask_falling`` veto needs a >=``DROP_C`` collapse
    inside ``LOOKBACK_S``; a favorite bleeding ~2-3c/min into a reversal
    never reaches it — the 2026-12-01 KXXRP15M-...0045 BUY_NO@79 maker fill
    rode NO 84->70c over ~10min while the model's drift-blind p stayed ~83%.
    This veto measures the side's own mid drift over a longer window and only
    fires while the decline is still live at the window's end.
    """
    return _env_flag("MERID_ENTRY_TRAP_PRICE_MOM_ENABLED", True)


def price_momentum_lookback_s() -> float:
    return _env_float("MERID_ENTRY_TRAP_PRICE_MOM_LOOKBACK_S", 120.0)


def price_momentum_drop_c() -> float:
    return _env_float("MERID_ENTRY_TRAP_PRICE_MOM_DROP_C", 2.5)


def price_momentum_recent_s() -> float:
    """Confirmation horizon: the decline must still be live over this tail."""
    return _env_float("MERID_ENTRY_TRAP_PRICE_MOM_RECENT_S", 25.0)


def price_momentum_min_consistency() -> float:
    """Min fraction of consecutive down-steps required — filters a single
    jump that happens to sit lower at the window's end (noise, not trend)."""
    return _env_float("MERID_ENTRY_TRAP_PRICE_MOM_MIN_CONSISTENCY", 0.55)


# ---------------------------------------------------------------------------
# Sample layout + accessors
# ---------------------------------------------------------------------------
# History samples are tuples:
#   7-tuple (current): (ts, yes_bid, yes_ask, no_bid, no_ask, p_yes_cal, p_no_cal)
#   3-tuple (legacy):  (ts, yes_ask, no_ask)
# ``p_*`` entries may be None when the decision's calibrated fields were
# unavailable; sticky-p checks skip unrecorded samples.

def side_ask(sample, side: str) -> Optional[float]:
    try:
        if len(sample) >= 7:
            v = sample[2] if side == "yes" else sample[4]
        else:
            v = sample[1] if side == "yes" else sample[2]
        return float(v) if v is not None else None
    except Exception:
        return None


def side_bid(sample, side: str) -> Optional[float]:
    try:
        if len(sample) < 7:
            return None
        v = sample[1] if side == "yes" else sample[3]
        return float(v) if v is not None else None
    except Exception:
        return None


def side_mid_cents(sample, side: str) -> Optional[float]:
    a = side_ask(sample, side)
    b = side_bid(sample, side)
    if a is None:
        return None
    if b is None:
        return a
    return (a + b) / 2.0


def side_p(sample, side: str) -> Optional[float]:
    try:
        if len(sample) < 7:
            return None
        v = sample[5] if side == "yes" else sample[6]
        return float(v) if v is not None else None
    except Exception:
        return None


def record_sample(
    hist: Dict[str, object],
    key: str,
    ts: float,
    yes_bid: Optional[float],
    yes_ask: Optional[float],
    no_bid: Optional[float],
    no_ask: Optional[float],
    p_yes_cal: Optional[float] = None,
    p_no_cal: Optional[float] = None,
    maxlen: int = 240,
) -> None:
    """Append a BBO+model snapshot to ``hist[key]`` (a bounded deque)."""
    from collections import deque

    dq = hist.get(key)
    if dq is None:
        dq = deque(maxlen=maxlen)
        hist[key] = dq
    dq.append((float(ts), yes_bid, yes_ask, no_bid, no_ask, p_yes_cal, p_no_cal))


# ---------------------------------------------------------------------------
# Vetoes
# ---------------------------------------------------------------------------

def _window_samples(history, now: float, lookback_s: float) -> list:
    out = []
    for s in history or ():
        try:
            if s and now - float(s[0]) <= lookback_s:
                out.append(s)
        except Exception:
            continue
    return out


def entry_book_veto(
    history,
    side: str,
    *,
    lane: Optional[str] = None,
    crosses_spread: bool = True,
    now: Optional[float] = None,
) -> Optional[str]:
    """Return a veto reason string, or None when the entry may proceed.

    ``history`` is the per-ticker deque of recorded samples (see module
    docstring for the layout); ``side`` is ``"yes"``/``"no"``;
    ``crosses_spread`` marks emissions that will execute as taker/marketable
    — the flat-book veto only applies to those.
    """
    if not trap_veto_enabled() or side not in ("yes", "no"):
        return None
    now = time.time() if now is None else float(now)
    samples = _window_samples(history, now, book_lookback_s())
    asks = [a for a in (side_ask(s, side) for s in samples) if a is not None]
    if len(asks) >= 3:
        newest = asks[-1]
        peak = max(asks)
        low = min(asks)
        drop = peak - newest
        # 2026-12-14: A drop that has already stabilized or bounced is not an
        # active collapse — it is a repriced base.  Only veto when the newest
        # ask is still near the window low (the collapse is live).
        is_live_drop = newest <= low + 1.0
        if drop >= book_drop_veto_c_for_lane(lane) and is_live_drop:
            return f"own_side_ask_falling:{drop:.0f}c"
        # Sticky-calibration veto: book fell materially but the p claim is
        # static — the apparent edge is staleness, not signal.  Exempt lanes
        # (settlement_convergence) legitimately hold a static banked-sample p.
        # 2026-12-14: Correct asymmetric logic — when the ask drops but the
        # model probability *confirms* the move (ps[-1] < ps[0] - dp), the
        # model is responsive, not stale.  When the model's probability is
        # static or *rises* into the falling book, it is genuinely stale.
        # Blindly vetoing static claims destroys valid mean-reversion/mispricing
        # entries where a liquidity-driven drop does not change fair value.
        _exempt = str(lane or "") in exempt_lanes()
        if drop >= sticky_p_drop_c_for_lane(lane) and not _exempt:
            ps = [
                p for p in (side_p(s, side) for s in samples)
                if p is not None
            ]
            if len(ps) >= 3:
                p_diff = ps[-1] - ps[0]
                if is_live_drop and abs(p_diff) <= sticky_p_max_dp() and p_diff >= 0:
                    return (
                        f"stale_model_divergence:ask_drop={drop:.0f}c "
                        f"dp={p_diff:.3f}"
                    )
    # 2026-12-01: gradual-drift momentum veto.  A favorite bleeding ~2-3c/min
    # into a reversal never trips the >=5c/45s sharp-collapse branch above —
    # the KXXRP15M-...0045 BUY_NO@79 maker fill is the canonical miss.  Uses
    # the side's own mid over a longer window and only fires while the decline
    # is still live (recent segment falling and price still near the low).
    if price_momentum_enabled():
        _mom_reason = _price_momentum_block(history, side, now=now, lane=lane)
        if _mom_reason is not None:
            return _mom_reason
    if flat_trap_enabled() and str(lane or "") not in flat_exempt_lanes():
        # Flat-exempt lanes profit from settlement arithmetic or the pin
        # itself, not book movement — a flat 95-99c book is their normal
        # entry state.
        mids = [
            m for m in (side_mid_cents(s, side) for s in samples)
            if m is not None
        ]
        if len(mids) >= 6:
            try:
                from merid.event_venues.kalshi.flat_trap_filter import (
                    FlatTrapFilter,
                )
                verdict = FlatTrapFilter().evaluate([int(round(m)) for m in mids])
                if not verdict.tradeable:
                    if verdict.reason == "trap":
                        return "mid_whipsaw_trap"
                    if verdict.reason == "flat" and crosses_spread:
                        # Resting maker bids in a flat book are the validated
                        # edge — only a taker cross pays for zero move.
                        return "flat_book_taker_cross"
            except Exception as exc:
                logger.warning(
                    "[ENTRY-TRAP-GUARD] flat/trap check failed: %s", exc
                )
    return None


def _price_momentum_block(
    history,
    side: str,
    now: Optional[float] = None,
    lane: Optional[str] = None,
) -> Optional[str]:
    """Return a veto reason when the side's own mid is in a live downtrend.

    Complements the sharp ``own_side_ask_falling`` collapse veto: that branch
    needs a >=``book_drop_veto_c`` drop inside ``book_lookback_s`` and so
    misses gradual adverse drift (a favorite bleeding a few cents per minute
    into a reversal — the 2026-12-01 XRP NO@79 countertrend fill).  Here the
    side's own mid is measured over ``price_momentum_lookback_s``; the veto
    fires only when the net drop clears ``price_momentum_drop_c`` AND the
    decline is still live — the price ``price_momentum_recent_s`` ago is
    above the newest print (still falling) and the newest print sits near the
    window low (not a completed V-recovery).  Sparse history fails open —
    this is an added guard, never a new hard dependency.

    2026-12-18: cheap_no_settle is exempt — a gradual NO decline into the
    37-39c band IS the lane's validated entry texture (the cohort edge was
    measured at exactly those arrivals), unlike the NO@79 strong-side fade
    this veto was built for.  Truly anomalous velocity remains covered by
    the lane's widened hard-drop ceiling.  Rollback:
    MERID_ENTRY_TRAP_PRICE_MOM_CHEAP_NO_EXEMPT=0.
    """
    try:
        if not price_momentum_enabled() or side not in ("yes", "no"):
            return None
        if "cheap_no_settle" in str(lane or "") and _env_flag(
            "MERID_ENTRY_TRAP_PRICE_MOM_CHEAP_NO_EXEMPT", True
        ):
            return None
        now = time.time() if now is None else float(now)
        lookback = price_momentum_lookback_s()
        samples = _window_samples(history, now, lookback)
        pts = []
        for s in samples:
            m = side_mid_cents(s, side)
            if m is None:
                continue
            try:
                pts.append((float(s[0]), float(m)))
            except Exception:
                continue
        if len(pts) < 4:
            return None
        pts.sort(key=lambda p: p[0])
        # Require the window to actually span most of the lookback so a burst
        # of same-second samples cannot fake a long drift.
        if pts[-1][0] - pts[0][0] < lookback * 0.5:
            return None
        # Drawdown from the window peak to the newest print — robust to the
        # window opening mid-decline (first-to-last would understate it).
        peak = max(m for _, m in pts)
        newest = pts[-1][1]
        drop = peak - newest
        if drop < price_momentum_drop_c():
            return None
        # Consistency: a real downtrend is a majority of down-steps, not one
        # jump that happens to end lower.  Guards against spread/noise ticks.
        diffs = [pts[i + 1][1] - pts[i][1] for i in range(len(pts) - 1)]
        if not diffs:
            return None
        down_frac = sum(1 for d in diffs if d < 0) / len(diffs)
        if down_frac < price_momentum_min_consistency():
            return None
        # Live-decline confirmation: the print ~recent_s ago must be above the
        # newest (still falling), and the newest must sit near the window low.
        recent_s = price_momentum_recent_s()
        ref = None
        for ts, m in pts:
            if ts <= now - recent_s:
                ref = m
            else:
                break
        win_low = min(m for _, m in pts)
        if ref is not None and newest >= ref:
            return None  # recovered above the recent reference — dip over
        if newest > win_low + 1.0:
            return None  # bounced off the low — not an active downtrend
        return (
            f"price_momentum_adverse:{drop:.1f}c/{int(lookback)}s"
            f"_low={win_low:.0f}c"
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Correlated-basket emission registry (process-local)
# ---------------------------------------------------------------------------
# Keyed by the 15-minute window id shared by sibling series tickers; each
# entry records the emitted side per series.  Recording at emission (not
# fill) is deliberate — a cancelled or unfilled same-side intent still
# represents correlated risk the basket must not stack.

_REG_LOCK = threading.RLock()
_WINDOW_EMISSIONS: Dict[str, Dict[str, Tuple[str, float]]] = {}


def _ticker_window_key(ticker: str) -> Optional[str]:
    parts = str(ticker or "").split("-")
    return parts[1] if len(parts) >= 3 else None


def _ticker_series(ticker: str) -> str:
    parts = str(ticker or "").split("-")
    return parts[0].upper() if parts else ""


def record_window_emission(
    ticker: str,
    side: str,
    ts: Optional[float] = None,
    weight: float = 1.0,
) -> None:
    """Record an emitted entry for basket-correlation accounting.

    ``weight`` is the emission's correlated-risk weight (fractional for
    fixed-size probe lanes — see ``emission_weight_for_lane``); sibling
    counting sums weights, so a probe does not shadow the basket like a
    full-size emission."""
    key = _ticker_window_key(ticker)
    series = _ticker_series(ticker)
    if not key or not series or side not in ("yes", "no"):
        return
    ts = time.time() if ts is None else float(ts)
    try:
        weight = float(weight)
    except (TypeError, ValueError):
        weight = 1.0
    with _REG_LOCK:
        # 2026-11-13: window keys roll every 15m and were never evicted —
        # prune windows whose newest emission is >1h old once the registry
        # grows past a bound (avoids an unbounded process-local leak).
        if len(_WINDOW_EMISSIONS) > 512:
            for _wk in [
                k for k, recs in _WINDOW_EMISSIONS.items()
                if not recs or all(ts - float(t2) > 3600.0 for _s, (_sd, t2, *_rest) in recs.items())
            ]:
                _WINDOW_EMISSIONS.pop(_wk, None)
        (_WINDOW_EMISSIONS.setdefault(key, {}))[series] = (side, ts, weight)


def release_window_emission(
    ticker: str, side: str, ts: Optional[float] = None
) -> None:
    """Release an emitted entry when it fails to fill or is rejected/cancelled.
    
    2026-12-14: In the old flow, recording at emission but never releasing meant
    downstream router rejections or unfilled cancels permanently locked out
    sibling assets for the entire 15m window, even though zero contracts were held.
    """
    key = _ticker_window_key(ticker)
    series = _ticker_series(ticker)
    if not key or not series or side not in ("yes", "no"):
        return
    with _REG_LOCK:
        recs = _WINDOW_EMISSIONS.get(key)
        if recs and series in recs and recs[series][0] == side:
            recs.pop(series, None)
            if not recs:
                _WINDOW_EMISSIONS.pop(key, None)


def same_side_sibling_count(
    ticker: str, side: str, now: Optional[float] = None
) -> float:
    """Weighted count of *sibling series* in the same window already emitted
    on ``side`` — fixed-size probe emissions contribute their fractional
    weight rather than a full count (2026-12-18)."""
    key = _ticker_window_key(ticker)
    series = _ticker_series(ticker)
    if not key or not series or side not in ("yes", "no"):
        return 0.0
    with _REG_LOCK:
        recs = _WINDOW_EMISSIONS.get(key) or {}
        total = 0.0
        for s, rec in recs.items():
            try:
                sd = rec[0]
                w = float(rec[2]) if len(rec) >= 3 else 1.0
            except (TypeError, IndexError, ValueError):
                continue
            if s != series and sd == side:
                total += w
        return total


def basket_same_side_veto(
    ticker: str, side: str, now: Optional[float] = None
) -> Optional[str]:
    """Veto reason when this emission would exceed the same-direction basket
    cap for the window — the five-way single-move stack observed 2026-10-20.
    Sibling counts are emission-weighted (2026-12-18): fixed-size probe
    emissions count at ``MERID_BASKET_SAME_SIDE_PROBE_FRACTION``."""
    cap = basket_same_side_max()
    if cap <= 0:
        return None
    n = same_side_sibling_count(ticker, side, now)
    if n >= cap:
        return f"basket_same_side_cap:siblings={n:g}>=cap={cap}"
    return None


def _reset_registry_for_tests() -> None:
    with _REG_LOCK:
        _WINDOW_EMISSIONS.clear()
