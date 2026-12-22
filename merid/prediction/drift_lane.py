"""Drift-favorite and cheap-NO-settle lanes: bounded mid-band maker
admissions for the 15-minute crypto grid.

2026-10-21 audit (15,637 settled market samples in kalshi_15m_features):

- From 40-74c entries, only ~25-34% of contracts ever quote >=90c before
  expiry, but the average post-entry max own-side bid is ~75-82c — the
  exploitable move is the *drift*, not the 90c hard-lock.  Under a
  buy-at-bid -> exit at entry+G -> salvage at entry-14c simulation, the
  NO-side 40-74c cohort measured +0.6..+3.0c/contract (SOL/DOGE/ETH/XRP
  positive, BTC marginal) while every YES cohort was thin or negative.
- Cheap NO (10-40c own-side) is systematically *underpriced* on YES-heavy
  books — realized settle win-rates 27-48% vs 17-33c sticker (+7..+15c
  settle EV pooled).  Under every scalp exit rule the same cohort is
  *negative*: the edge exists only as a hold-to-settlement claim, so the
  lane is a micro-sized settle sleeve, not a scalper.
- External checks (237-live-trade autopsy; SSRN maker/taker study):
  taker fees at 40-55c (~1.5-1.75c) exceed the measured edge — both lanes
  admit ONLY on the bid basis (resting post-only, fee ~0) and every lane
  bound is env-bounded so the cohort stays a measured probe until its own
  fills replace the pooled evidence.

Lane contracts:

- ``decision_lane="drift_fav"``: rescue-admission when the own-side bid
  sits in [DRIFT_LO, DRIFT_HI] with TTE in [DRIFT_TTE_LO, DRIFT_TTE_HI]
  and the claimed net EV clears DRIFT_MIN_NET_EV (default -2c — the
  pooled EV is ~0 under the reserve stack; a mild negative buffer for
  reserve noise, much tighter than pinned_fav's -12c probe floor).  The
  generic economics path still owns normal admissions in the band — the
  lane only rescues candidates the formula bound rejects.  Positions
  stamped with the lane carry a per-position profit-lock target of
  entry + MERID_DRIFT_LOCK_GAIN_CENTS (default 12c) instead of the global
  90c threshold.  2026-11-23: the lane is DISABLED by default
  (.env MERID_DRIFT_LANE_ENABLED=0) — its pooled-audit economics assumed
  the entry-14c salvage floor, but MERID_DISABLE_LOSS_STOPS=1 removed
  every downside exit on 2026-11-16, so losers ride to settlement 0.
  Realized replay: -894c/14d (65.5% WR, full-stake losers vs +6-12c lock
  winners).  Re-enable only with a settled-fill audit priced under
  ride-to-settlement semantics.  2026-11-28 audit COMPLETE (kalshi_fills
  canonical accounting: proceeds_dollars + canonical_yes_delta_cc +
  settlement_outcomes, banded by held-side entry cost): all-history
  sub-90 realized = -3053c; every positive pocket (65-69c +927c, 30-34c,
  40-44c) was earned pre-2026-11-16 under loss-stop salvage semantics —
  post-11/14 every band is negative or noise-n.  drift_fav matched fills:
  pre-11/16 65-69c +924c (n=10) vs post-11/16 all bands -894c.  Verdict:
  NO sub-90 band clears an EV floor under ride-to-settlement; lane stays
  disabled.  See AGENTS.md 2026-11-28 sub-90 band evidence audit.
- ``decision_lane="cheap_no_settle"``: NO-side-only settle sleeve for
  10-40c books on YES-heavy markets (complement >=55c).  Bounded claim
  floor (default -6c, matching the window-quota premium bound), p_no
  sanity floor, fractional size cap (default 0.75 contracts), and a
  per-ticker/daily attempt budget.  The position is stamped settle_hold —
  the monitor emits NO take-profit / trail / hard-lock exits for it.  The
  no-edge LOSS_CAP salvage floor was designed as the catastrophe
  protection but is suppressed under MERID_DISABLE_LOSS_STOPS=1
  (2026-11-16) — the lane is disabled by default for exactly this
  reason (.env MERID_CHEAP_NO_LANE_ENABLED=0).

Bounds (env-tunable):

  MERID_DRIFT_LANE_ENABLED            default 0 (explicit opt-in)
  MERID_DRIFT_PRICE_LO / _HI          40 / 74  own-side bid band
  MERID_DRIFT_TTE_MIN_S / _MAX_S      180 / 840  needs drift runway
  MERID_DRIFT_MIN_NET_EV_CENTS        -2.0     claimed-EV floor
  MERID_DRIFT_ASSETS                  SOL,ETH,DOGE,XRP  (BTC excluded —
                                      the pooled cohort measured -1.6c)
  MERID_DRIFT_MAX_CONTRACTS           3.0      production lane ceiling;
                                      EV/TTE/depth/daily gates still decide
  MERID_DRIFT_LOCK_GAIN_CENTS         12       per-position lock offset
  MERID_DRIFT_MAX_PER_TICKER          2        emission attempts/window
  MERID_DRIFT_DAILY_MAX               96       catastrophic-bleed bound

  MERID_CHEAP_NO_LANE_ENABLED         default 0
  MERID_CHEAP_NO_PRICE_LO / _HI       25 / 40  NO bid band — the canonical
                                      NO entry floor is 25c and it binds
                                      in the intent contract / router /
                                      client, so a lower band here would
                                      only produce downstream vetoes.
  MERID_CHEAP_NO_COMPLEMENT_MIN       55       min opposite YES ask —
                                      the sleeve only exists on
                                      YES-leaning books
  MERID_CHEAP_NO_TTE_MIN_S            240      settle runway
  MERID_CHEAP_NO_MIN_NET_EV_CENTS     -6.0     premium-bound floor
  MERID_CHEAP_NO_MIN_P                0.12     anti-degenerate claim gate
  MERID_CHEAP_NO_MAX_CONTRACTS        1.0      production micro-probe ceiling;
                                      the 25-40c band bounds notional
  MERID_CHEAP_NO_MAX_PER_TICKER       1
  MERID_CHEAP_NO_DAILY_MAX            24       a sleeve is a lottery,
                                      not a volume lane

Durable attempt state lives at MERID_DRIFT_LANE_STATE_PATH (default
``data/drift_lane_state.json``), same consume-then-suppress discipline as
window_quota.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Optional, Tuple


def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except Exception:
        return default


DRIFT_LANE_ID = "drift_fav"
CHEAP_NO_LANE_ID = "cheap_no_settle"
LATE_TAKER_LANE_ID = "late_taker_ioc"
SALVAGE_BOUNDED_LANES = frozenset({DRIFT_LANE_ID, CHEAP_NO_LANE_ID})


# ---------------------------------------------------------------------------
# drift_fav lane
# ---------------------------------------------------------------------------

def drift_enabled() -> bool:
    return _env_flag("MERID_DRIFT_LANE_ENABLED", False)


def drift_price_lo() -> float:
    return _env_float("MERID_DRIFT_PRICE_LO", 40.0)


def drift_price_hi() -> float:
    return _env_float("MERID_DRIFT_PRICE_HI", 74.0)


def drift_tte_min_s() -> float:
    return _env_float("MERID_DRIFT_TTE_MIN_S", 180.0)


def drift_tte_max_s() -> float:
    return _env_float("MERID_DRIFT_TTE_MAX_S", 840.0)


def drift_min_ev_cents() -> float:
    # 2026-12-13/14: clamp default and floor to 0.0 — negative-EV admissions (-2c) in
    # binary options suffer severe adverse selection and guaranteed negative expectation.
    return max(0.0, _env_float("MERID_DRIFT_MIN_NET_EV_CENTS", 0.0))


def drift_assets() -> frozenset:
    raw = os.environ.get("MERID_DRIFT_ASSETS", "SOL,ETH,DOGE,XRP")
    return frozenset(a.strip().upper() for a in raw.split(",") if a.strip())


def drift_sides() -> frozenset:
    """Outcome sides the lane may admit.  The 2026-10-21 pooled audit
    measured the drift edge only on the NO-side 40-74c cohort (+0.6..+3.0c
    per contract, SOL/DOGE/ETH/XRP positive); every YES cohort was thin or
    negative.  2026-11-12 incident: two YES-side drift_fav admissions
    (SOL yes@72-76c, XRP yes@79c, both net-EV negative rescued by the lane
    floor) collapsed to ~0c within minutes — the exact negative-evidence
    cohort.  Default is therefore NO-only; widen via
    ``MERID_DRIFT_SIDES`` only with settled-fill evidence for the added
    side."""
    raw = os.environ.get("MERID_DRIFT_SIDES", "no")
    return frozenset(s.strip().lower() for s in raw.split(",") if s.strip())


def drift_max_contracts() -> float:
    return _env_float("MERID_DRIFT_MAX_CONTRACTS", 3.0)


def drift_lock_gain_cents() -> int:
    """Per-position profit-lock offset from entry.  The pooled path data
    measured ~75-82c average post-entry max for 40-74c entries — a +12c
    lock monetizes the modal drift that the global 90c threshold misses."""
    return int(_env_float("MERID_DRIFT_LOCK_GAIN_CENTS", 12.0))


def drift_max_per_ticker() -> int:
    return int(_env_float("MERID_DRIFT_MAX_PER_TICKER", 2.0))


def drift_daily_max() -> int:
    return int(_env_float("MERID_DRIFT_DAILY_MAX", 96.0))


def drift_band_match(price_cents: Optional[float]) -> bool:
    if price_cents is None:
        return False
    try:
        p = float(price_cents)
    except (TypeError, ValueError):
        return False
    return drift_price_lo() <= p <= drift_price_hi()


def _drift_nonscope_conds_pass(
    side_price_cents: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
    entry_price_basis: Optional[str],
    ticker: Optional[str],
) -> bool:
    """Every drift-lane condition EXCEPT the asset/side scope lists.

    Used to identify candidates that are drift-qualified but for the
    static scope exclusion — the exact cohort the evidence gate measures.
    """
    return (
        drift_band_match(side_price_cents)
        and tte_seconds is not None
        and drift_tte_min_s() <= float(tte_seconds) <= drift_tte_max_s()
        and net_ev_cents is not None
        and float(net_ev_cents) >= drift_min_ev_cents()
        and entry_price_basis == "bid"
        and not (ticker and lane_attempts_exhausted(DRIFT_LANE_ID, ticker))
    )


def _drift_scope_eval(
    *,
    asset: Optional[str],
    side: Optional[str],
    ticker: Optional[str],
    px: Optional[float],
) -> None:
    """Emit a counterfactual sample for a scope-excluded drift candidate.

    The win leg is capped at the lane's profit-lock gain
    (``MERID_DRIFT_LOCK_GAIN_CENTS``): every released candidate is stamped
    ``drift_fav`` and banks entry+gain on winners, not the full settlement
    payoff — settle-hold counterfactuals overstated realized EV by ~5-6c
    on the 2026-11 XRP-YES bleed and re-admitted the exact cohort the
    2026-10-21 audit excluded.
    """
    try:
        from merid.prediction import fade_gate as _fg

        # 2026-12-18: the win-cap models the lane's profit-lock exit — but in
        # the ride-to-settlement regime (loss stops disabled) the envelope
        # blocks mid-window lock exits and positions ride to settlement.
        # Scoring shadows with the cap then understates settle-win payoffs
        # by 30-50c and mis-measures the cohort for the regime it would
        # actually trade in (drift-YES shadow EVs of -16..-24c are an
        # artifact of the cap: the same cohorts carry 46-62% settle-win
        # rates, i.e. mixed/marginal under ride-to-settlement).  Score
        # uncapped when the regime rides; cap remains when locks are live.
        _rts = (
            os.environ.get("MERID_DISABLE_LOSS_STOPS", "0").strip().lower() in ("1", "true", "yes", "on")
            and os.environ.get("MERID_LOSS_EXITS_ENABLED", "1").strip().lower() in ("0", "false", "no", "off")
        )
        _fg.record_shadow_sample(
            gate="drift",
            asset=str(asset or ""),
            side=str(side or ""),
            ticker=str(ticker or ""),
            px=float(px or 0.0),
            route=DRIFT_LANE_ID,
            win_cap_cents=(None if _rts else float(drift_lock_gain_cents())),
        )
    except Exception:
        pass


def _drift_scope_released(asset: Optional[str], side: Optional[str]) -> bool:
    """True when the (drift, asset, side) counterfactual cohort proves the
    excluded scope profitable — trailing settled EV at/above the release
    bound with the minimum sample.  Fail-closed: no evidence -> no release.
    """
    try:
        from merid.prediction import fade_gate as _fg

        min_n = int(_env_float("MERID_DRIFT_SCOPE_RELEASE_MIN_N", 20.0))
        min_ev = _env_float("MERID_DRIFT_SCOPE_RELEASE_MIN_EV_C", 1.0)
        st = _fg.cohort_stats(
            "drift", str(asset or "").upper(), str(side or "").lower()
        )
        return (
            int(st.get("n") or 0) >= min_n
            and st.get("ev_c") is not None
            and float(st["ev_c"]) >= min_ev
        )
    except Exception:
        return False


def drift_block(
    side_price_cents: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
    asset: Optional[str] = None,
    entry_price_basis: Optional[str] = None,
    ticker: Optional[str] = None,
    side: Optional[str] = None,
) -> Optional[str]:
    """Strict drift-lane admission gate.  Returns a block reason on
    failure, ``None`` when every lane condition passes (or the lane is
    inert — callers gate on band_match + enabled before consulting this).

    2026-11-12: the asset/side scope lists are no longer permanent.  A
    scope-excluded candidate that passes every other lane condition emits
    a counterfactual sample (fade_gate ``drift`` cohort) and is admitted
    once that cohort's settled EV proves positive — self-resetting scope
    with the same hysteresis/evidence discipline as the fade gate.
    """
    if not drift_enabled():
        return "drift_disabled"
    side_fail = side is not None and str(side).lower() not in drift_sides()
    band_fail = not drift_band_match(side_price_cents)
    asset_fail = (
        asset is not None and str(asset).upper() not in drift_assets()
    )
    if side_fail:
        scope_reason = "drift_side"
    elif band_fail:
        return "drift_band"
    elif asset_fail:
        scope_reason = "drift_asset"
    else:
        scope_reason = None
    if scope_reason is not None:
        # First-failure semantics preserved: a scope reason only surfaces
        # when no earlier check failed (side > band > asset ordering).
        # When every NON-scope lane condition still passes, the candidate
        # is drift-qualified but for the static scope list — emit
        # counterfactual evidence and admit on proven cohort release.
        if _drift_nonscope_conds_pass(
            side_price_cents, net_ev_cents, tte_seconds, entry_price_basis, ticker
        ):
            _drift_scope_eval(
                asset=asset, side=side, ticker=ticker, px=side_price_cents
            )
            if _drift_scope_released(asset, side):
                return None
            # 2026-12-18: bounded live-probe admission (scope_probe).  The
            # shadow channel measures counterfactual texture for free; the
            # probe measures realized fill economics end-to-end at bounded
            # cost.  Production excludes drift-YES by default via
            # MERID_SCOPE_PROBE_EXCLUDE_CELLS because its shadow cohorts
            # are already dense/fresh — the free never-zero channel is
            # sufficient there.
            try:
                from merid.prediction import scope_probe as _sp

                if _sp.try_probe_admit(
                    "drift", asset, side, net_ev_cents,
                    ticker=ticker, price_cents=side_price_cents,
                ):
                    return None
            except Exception:
                pass
        return scope_reason
    if tte_seconds is None or not (
        drift_tte_min_s() <= float(tte_seconds) <= drift_tte_max_s()
    ):
        return "drift_tte"
    if net_ev_cents is None or float(net_ev_cents) < drift_min_ev_cents():
        return "drift_low_ev"
    if entry_price_basis != "bid":
        return "drift_basis_not_bid"
    if ticker and lane_attempts_exhausted(DRIFT_LANE_ID, ticker):
        return "drift_attempts_exhausted"
    return None


# ---------------------------------------------------------------------------
# cheap_no_settle lane
# ---------------------------------------------------------------------------

def cheap_no_enabled() -> bool:
    return _env_flag("MERID_CHEAP_NO_LANE_ENABLED", False)


def cheap_no_assets() -> frozenset:
    # 2026-12-18: per-asset scope from the route-matched first-touch panel.
    # The validated 37-39c/TTE 600-899/p_model>=0.35 cohort decomposed
    # positive on BTC (+6.68), XRP (+9.49), DOGE (+6.87), SOL (+3.06) but
    # NEGATIVE on ETH (-3.89c) — the fade does not transfer to ETH's
    # weak-pin population.  ETH stays out until the probe's own settled
    # measurement says otherwise; graduation is per-asset, not blanket.
    raw = os.environ.get("MERID_CHEAP_NO_ASSETS", "BTC,XRP,DOGE,SOL")
    return frozenset(a.strip().upper() for a in raw.split(",") if a.strip())


def cheap_no_price_lo() -> float:
    return _env_float("MERID_CHEAP_NO_PRICE_LO", 25.0)


def cheap_no_price_hi() -> float:
    return _env_float("MERID_CHEAP_NO_PRICE_HI", 40.0)


def cheap_no_complement_min() -> float:
    return _env_float("MERID_CHEAP_NO_COMPLEMENT_MIN", 55.0)


def cheap_no_tte_min_s() -> float:
    return _env_float("MERID_CHEAP_NO_TTE_MIN_S", 240.0)


def cheap_no_min_ev_cents() -> float:
    # 2026-12-14: clamp default and floor to 0.0 — negative-EV admissions (-10c in .env)
    # in binary options suffer severe adverse selection and guaranteed negative expectation,
    # directly causing 3/4 cheap_no_settle losses post-restart.
    return max(0.0, _env_float("MERID_CHEAP_NO_MIN_NET_EV_CENTS", 0.0))


def cheap_no_min_p() -> float:
    return _env_float("MERID_CHEAP_NO_MIN_P", 0.12)


def cheap_no_min_model_p() -> float:
    """Raw-model reachability floor for the weak-favorite fade.

    Dense-panel decomposition of NO 37-39c / TTE 600-899s shows the toxic
    subset is the strong-pin case: raw p_model below ~0.35 ran negative,
    while the contested weak-favorite cohort at 0.35-0.45 was positive.
    The empirical overlay must not rescue entries the underlying state says
    are true strong pins; fade edge exists only when the favorite is weak.
    """
    return _env_float("MERID_CHEAP_NO_MIN_MODEL_P", 0.0)


def cheap_no_entry_basis() -> str:
    """Execution basis the cheap-NO cohort was validated on.

    The legacy 25-40c lane was bid/maker-only and its fills were adversely
    selected.  The dense Dec-2026 route-matched panel instead validates the
    narrow 37-39c weak-favorite-fade cohort at the executable ask.  Live
    config sets ``MERID_CHEAP_NO_ENTRY_BASIS=ask``; ``bid`` preserves the
    legacy maker probe semantics for tests/rollback.
    """
    basis = os.environ.get("MERID_CHEAP_NO_ENTRY_BASIS", "bid").strip().lower()
    return basis if basis in ("bid", "ask") else "bid"


def cheap_no_max_contracts() -> float:
    return _env_float("MERID_CHEAP_NO_MAX_CONTRACTS", 1.0)


def cheap_no_max_per_ticker() -> int:
    return int(_env_float("MERID_CHEAP_NO_MAX_PER_TICKER", 1.0))


def cheap_no_daily_max() -> int:
    return int(_env_float("MERID_CHEAP_NO_DAILY_MAX", 24.0))


def cheap_no_band_match(price_cents: Optional[float]) -> bool:
    if price_cents is None:
        return False
    try:
        p = float(price_cents)
    except (TypeError, ValueError):
        return False
    return cheap_no_price_lo() <= p <= cheap_no_price_hi()


def cheap_no_block(
    side: Optional[str],
    side_price_cents: Optional[float],
    complement_price_cents: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
    p_selected: Optional[float] = None,
    entry_price_basis: Optional[str] = None,
    ticker: Optional[str] = None,
    p_model_raw: Optional[float] = None,
    asset: Optional[str] = None,
) -> Optional[str]:
    """Strict cheap-NO-settle admission gate.  NO side only — the pooled
    YES-side cheap cohort measured flat-to-negative while cheap NO on
    YES-heavy books carried the underpricing."""
    if not cheap_no_enabled():
        return "cheap_no_disabled"
    scope_fail = None
    if asset and str(asset).upper() not in cheap_no_assets():
        scope_fail = "cheap_no_asset_scope"
    elif str(side or "").lower() != "no":
        scope_fail = "cheap_no_side"
    if scope_fail is not None:
        # Legacy first-failure ordering preserved: the scope reason surfaces
        # regardless of downstream conditions.  Probe admission requires
        # every NON-scope condition passing, evaluated by re-invoking with
        # an in-scope asset/side (the remaining checks are scope-independent:
        # complement/p_selected arrive pre-computed for the actual side).
        _verdict = cheap_no_block(
            side="no",
            side_price_cents=side_price_cents,
            complement_price_cents=complement_price_cents,
            net_ev_cents=net_ev_cents,
            tte_seconds=tte_seconds,
            p_selected=p_selected,
            entry_price_basis=entry_price_basis,
            ticker=ticker,
            p_model_raw=p_model_raw,
            asset=next(iter(sorted(cheap_no_assets())), None),
        )
        if _verdict is None:
            # 2026-12-18: probe cells — YES-side mirror and ETH asset scope.
            try:
                from merid.prediction import scope_probe as _sp

                if _sp.try_probe_admit(
                    "cheap_no", asset, side, net_ev_cents,
                    ticker=ticker, price_cents=side_price_cents,
                ):
                    return None
            except Exception:
                pass
        return scope_fail
    if not cheap_no_band_match(side_price_cents):
        return "cheap_no_band"
    if complement_price_cents is not None and float(
        complement_price_cents
    ) < cheap_no_complement_min():
        return "cheap_no_complement"
    if tte_seconds is None or float(tte_seconds) < cheap_no_tte_min_s():
        return "cheap_no_tte"
    if net_ev_cents is None or float(net_ev_cents) < cheap_no_min_ev_cents():
        return "cheap_no_low_ev"
    try:
        _p = float(p_selected) if p_selected is not None else None
    except (TypeError, ValueError):
        _p = None
    if _p is None or _p < cheap_no_min_p():
        return "cheap_no_low_p"
    try:
        _pm = float(p_model_raw) if p_model_raw is not None else None
    except (TypeError, ValueError):
        _pm = None
    _pm_floor = cheap_no_min_model_p()
    if _pm_floor > 0.0 and (_pm is None or _pm < _pm_floor):
        return "cheap_no_low_model_p"
    required_basis = cheap_no_entry_basis()
    if entry_price_basis != required_basis:
        return f"cheap_no_basis_not_{required_basis}"
    if ticker and lane_attempts_exhausted(CHEAP_NO_LANE_ID, ticker):
        return "cheap_no_attempts_exhausted"
    return None


# ---------------------------------------------------------------------------
# late_taker_ioc lane (2026-11-13 counterfactual audit)
# ---------------------------------------------------------------------------
#
# Evidence: logs/late_taker_shadow.jsonl evaluated every TTE 120-240s
# two-sided book against calibrated p minus ask minus taker fee minus
# regime reserves.  Joining fee_inclusive_edge>0 candidates to
# settlement_outcomes + same-ticker markouts measured ONE positive cell:
# ETH NO ask 50-59c — settle +4.57c mean (n~89, 60% win) and +4.69c mean
# 30-60s markout (66% positive, no taker adverse-selection bleed).  Every
# other asset NO 50-59c settled negative (BTC -3.26, SOL -3.18, XRP -2.13,
# DOGE +0.64) and YES cells were noise — the lane is therefore scoped
# ETH+NO only by default; widen via env only with equivalent settled
# evidence.  The generic effective-required bound (~7.5c observed) vetoes
# this cohort as no_positive_executable_edge while realized economics
# clear the lane floor — same re-veto hazard the drift/cheap lanes were
# built to fix, on the taker/ask basis this time.

def late_taker_enabled() -> bool:
    return _env_flag("MERID_LATE_TAKER_LANE_ENABLED", False)


def late_taker_price_lo() -> float:
    return _env_float("MERID_LATE_TAKER_PRICE_LO", 50.0)


def late_taker_price_hi() -> float:
    return _env_float("MERID_LATE_TAKER_PRICE_HI", 59.99)


def late_taker_tte_min_s() -> float:
    return _env_float("MERID_LATE_TAKER_TTE_MIN_S", 120.0)


def late_taker_tte_max_s() -> float:
    return _env_float("MERID_LATE_TAKER_TTE_MAX_S", 240.0)


def late_taker_min_ev_cents() -> float:
    return _env_float("MERID_LATE_TAKER_MIN_NET_EV_CENTS", 1.0)


def late_taker_assets() -> frozenset:
    raw = os.environ.get("MERID_LATE_TAKER_ASSETS", "ETH")
    return frozenset(a.strip().upper() for a in raw.split(",") if a.strip())


def late_taker_sides() -> frozenset:
    raw = os.environ.get("MERID_LATE_TAKER_SIDES", "no")
    return frozenset(s.strip().lower() for s in raw.split(",") if s.strip())


def late_taker_max_per_ticker() -> int:
    return int(_env_float("MERID_LATE_TAKER_MAX_PER_TICKER", 1.0))


def late_taker_daily_max() -> int:
    return int(_env_float("MERID_LATE_TAKER_DAILY_MAX", 24.0))


def late_taker_max_contracts() -> float:
    return _env_float("MERID_LATE_TAKER_MAX_CONTRACTS", 2.0)


def late_taker_band_match(price_cents: Optional[float]) -> bool:
    if price_cents is None:
        return False
    try:
        p = float(price_cents)
    except (TypeError, ValueError):
        return False
    return late_taker_price_lo() <= p <= late_taker_price_hi()


def late_taker_block(
    side: Optional[str],
    side_price_cents: Optional[float],
    net_ev_cents: Optional[float],
    tte_seconds: Optional[float],
    asset: Optional[str] = None,
    entry_price_basis: Optional[str] = None,
    ticker: Optional[str] = None,
) -> Optional[str]:
    """Strict late-taker admission gate.  Returns a block reason on
    failure, ``None`` when every lane condition passes.  Callers gate on
    band_match + enabled before consulting this (same contract as
    ``drift_block``/``cheap_no_block``).  The lane is taker-only: the
    measured cohort is the executable-ask distribution, so a bid-priced
    evaluation must never inherit the lane floor."""
    if not late_taker_enabled():
        return "late_taker_disabled"
    scope_fail = None
    if str(side or "").lower() not in late_taker_sides():
        scope_fail = "late_taker_side"
    elif asset is not None and str(asset).upper() not in late_taker_assets():
        scope_fail = "late_taker_asset"
    if scope_fail is not None:
        # Legacy first-failure ordering preserved: the scope reason
        # surfaces regardless of downstream conditions.  Probe admission
        # requires every NON-scope condition passing, evaluated by
        # re-invoking with in-scope asset/side (the remaining checks are
        # scope-independent).  Zero shadow coverage exists for these
        # cells, so the fail-closed release machinery starves; the
        # bounded live probe is the measurement channel.
        _lt_sides = sorted(late_taker_sides())
        _lt_assets = sorted(late_taker_assets())
        _verdict = late_taker_block(
            side=_lt_sides[0] if _lt_sides else "no",
            side_price_cents=side_price_cents,
            net_ev_cents=net_ev_cents,
            tte_seconds=tte_seconds,
            asset=(_lt_assets[0] if _lt_assets else None),
            entry_price_basis=entry_price_basis,
            ticker=ticker,
        )
        if _verdict is None:
            try:
                from merid.prediction import scope_probe as _sp

                if _sp.try_probe_admit(
                    "late_taker", asset, side, net_ev_cents,
                    ticker=ticker, price_cents=side_price_cents,
                ):
                    return None
            except Exception:
                pass
        return scope_fail
    if not late_taker_band_match(side_price_cents):
        return "late_taker_band"
    if tte_seconds is None or not (
        late_taker_tte_min_s() <= float(tte_seconds) <= late_taker_tte_max_s()
    ):
        return "late_taker_tte"
    if net_ev_cents is None or float(net_ev_cents) < late_taker_min_ev_cents():
        return "late_taker_low_ev"
    if entry_price_basis != "ask":
        return "late_taker_basis_not_ask"
    if ticker and lane_attempts_exhausted(LATE_TAKER_LANE_ID, ticker):
        return "late_taker_attempts_exhausted"
    return None


# ---------------------------------------------------------------------------
# Durable attempt counter (shared by all lanes; lane-scoped records)
# ---------------------------------------------------------------------------

def lane_state_path() -> str:
    return os.environ.get(
        "MERID_DRIFT_LANE_STATE_PATH", "data/drift_lane_state.json"
    )


def _load_state(path: Optional[str] = None, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else float(now)
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    st = {"date": day, "lanes": {}}
    try:
        from utils.durable_paths import load_json_doc_cached
        rec = load_json_doc_cached(path or lane_state_path())
        if rec.get("date") == day and isinstance(rec.get("lanes"), dict):
            st["lanes"] = rec["lanes"]
    except Exception:
        pass
    return st


def _lane_rec(st: dict, lane: str) -> dict:
    lanes = st.setdefault("lanes", {})
    return lanes.setdefault(lane, {"count": 0, "tickers": {}})


def lane_attempts_exhausted(
    lane: str,
    ticker: str,
    path: Optional[str] = None,
    now: Optional[float] = None,
) -> bool:
    """Fast pre-check so the decision layer skips instead of emitting
    into a spent slot (per-ticker bound + daily bound + min gap)."""
    if not ticker:
        return True
    now = time.time() if now is None else float(now)
    st = _load_state(path, now)
    rec = _lane_rec(st, lane)
    if lane == DRIFT_LANE_ID:
        per_ticker, daily = drift_max_per_ticker(), drift_daily_max()
    elif lane == LATE_TAKER_LANE_ID:
        per_ticker, daily = (
            late_taker_max_per_ticker(), late_taker_daily_max()
        )
    else:
        per_ticker, daily = cheap_no_max_per_ticker(), cheap_no_daily_max()
    if int(rec.get("count") or 0) >= daily:
        return True
    trec = (rec.get("tickers") or {}).get(ticker) or {}
    return int(trec.get("n") or 0) >= per_ticker


def record_lane_attempt(
    lane: str,
    ticker: str,
    path: Optional[str] = None,
    now: Optional[float] = None,
) -> Tuple[int, int]:
    """Consume an attempt slot; returns (per_ticker_n, lane_day_count)."""
    now = time.time() if now is None else float(now)
    p = path or lane_state_path()
    st = _load_state(p, now)
    rec = _lane_rec(st, lane)
    rec["count"] = int(rec.get("count") or 0) + 1
    tickers = rec.setdefault("tickers", {})
    trec = tickers.setdefault(ticker, {"n": 0, "first_ts": now})
    trec["n"] = int(trec.get("n") or 0) + 1
    trec["last_ts"] = now
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(st, separators=(",", ":")))
        os.replace(tmp, p)
        from utils.durable_paths import update_json_doc_cache
        update_json_doc_cache(p, st)
    except Exception:
        pass
    return int(trec["n"]), int(rec["count"])
