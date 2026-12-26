"""Frozen drift-aware fair-value calibration shadow (measurement-only).

Why this exists.  The production fair-value model prices 15m crypto binaries
with a driftless lognormal diffusion (Black digital on log-moneyness).  The
2026-12-26 entry-drought dissection showed the consequence: in choppy
low-volatility regimes the market pins favorites at 91-99c on momentum the
driftless model cannot see, the model computes materially lower tail
probabilities, lane attribution fails, and entries stop for days.  The
obvious remediation — make the fair-value model momentum/drift-aware — is
dangerous in both directions and the sign of the correct adjustment is
genuinely uncertain ex-ante:

- Momentum continuation: cross-crypto minute-frequency predictability
  exists up to ~10 minutes (DOI 10.1016/j.jedc.2024.104863), and order-flow
  imbalance linearly predicts contemporaneous price change (Cont/Kukanov/
  Stoikov 2014).
- Mean REVERSION at exactly our horizon: Kitron & Wengrowicz 2026
  (arXiv:2608.21888) measure 90% of 183 Binance pairs with significant
  15-minute directional reversal — concentrated after aggressive-taker-flow
  moves — with gross edge ~1.3bp against ~5bp round-trip cost.  If reversal
  dominates, drift-aware confidence in pins is exactly wrong and the
  driftless model's skepticism is protective.
- Merton (1980): drift-estimation error scales with sigma^2/span regardless
  of sampling frequency — raw trailing-return drift at minute windows is
  noise-dominated.  Variants here therefore include both raw and shrunken
  forms so the horse-race itself measures the noise cost.

This module changes NO admission decision.  It logs, at most once per market
per sampling interval, everything needed to score frozen drift-adjusted
fair-value variants against realized settlement outcomes, plus the driftless
baseline computed from identical inputs.  The analysis question is pure
calibration: does ANY frozen variant predict settlement outcomes better
(log-loss/Brier, clustered by market and day) than driftless?  A positive
calibration result is NOT evidence of tradeable edge by itself — the market
may price the same information — so the analyzer also records the market
mid for the second-stage pricing-gap comparison.

Frozen variant set (plan drift_calibration_shadow_v1_2026-12-26):

  driftless   z baseline from the live model inputs (mu = 0)
  mom10       mu = r10/10s   (per-second log drift, annualized)
  mom60       mu = r60/60s
  mom120      mu = r120/120s
  mom60_half  mu = 0.5 * r60/60s   (crude noise shrinkage)
  rev60       mu = -(r60/60s)      (Kitron-Wengrowicz reversion hypothesis)
  rev120      mu = -(r120/120s)

All variants share the driftless Black-digital form with the physical drift
added linearly to the log-moneyness numerator:

  z_variant = (ln(S/K) + (mu_ann - sigma^2/2) * T) / (sigma * sqrt(T))

equivalently z_driftless + (mu_ann/sigma)*sqrt(T).  No clipping beyond
probability [0,1]; the raw variants are deliberately allowed to be extreme
so the noise cost is measured rather than hidden.
"""
from __future__ import annotations

import math
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from utils.logger import get_logger

logger = get_logger("merid.prediction.drift_calibration_shadow")

PLAN_VERSION = "drift_calibration_shadow_v1_2026-12-26"
SCHEMA_VERSION = 1
UNIVERSE_ASSETS = frozenset(("BTC", "ETH", "SOL", "XRP", "DOGE"))
SECONDS_PER_YEAR = 365.0 * 24.0 * 60.0 * 60.0
SAMPLE_INTERVAL_S = 30.0
VARIANTS = ("driftless", "mom10", "mom60", "mom120", "mom60_half", "rev60", "rev120")

_DEFAULT_PATH = os.path.join("logs", "drift_calibration_shadow.jsonl")

_PLAN_EMITTED_PATHS = set()
_PLAN_LOCK = threading.Lock()
_LAST_EMIT: Dict[str, float] = {}
_LAST_EMIT_LOCK = threading.Lock()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _enabled() -> bool:
    return _env_bool("MERID_DRIFT_CALIBRATION_SHADOW_ENABLED", True)


def _path() -> str:
    return os.environ.get("MERID_DRIFT_CALIBRATION_SHADOW_LOG", _DEFAULT_PATH)


def _writer():
    from utils.async_jsonl_writer import get_async_jsonl_writer

    return get_async_jsonl_writer(
        _path(),
        max_bytes=int(os.environ.get("MERID_DRIFT_CALIBRATION_SHADOW_MAX_BYTES", str(100 * 1024 * 1024))),
        backup_count=int(os.environ.get("MERID_DRIFT_CALIBRATION_SHADOW_BACKUPS", "3")),
    )


def _float_or_none(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def black_digital_p_yes(
    spot_price: float,
    strike_price: float,
    seconds_to_expiry: float,
    annualized_vol: float,
    annualized_drift: float = 0.0,
) -> Optional[float]:
    """P(S_T > K) under dS/S = mu dt + sigma dW with physical drift mu.

    ln S_T ~ N(ln S + (mu - sigma^2/2) T, sigma^2 T), so with the driftless
    form matching the production model exactly when mu=0.
    """
    if not all(
        math.isfinite(x)
        for x in (spot_price, strike_price, seconds_to_expiry, annualized_vol, annualized_drift)
    ):
        return None
    if seconds_to_expiry <= 0 or strike_price <= 0 or annualized_vol <= 0 or spot_price <= 0:
        return None
    t_years = seconds_to_expiry / SECONDS_PER_YEAR
    log_moneyness = math.log(spot_price / strike_price)
    sigma = max(annualized_vol, 1e-6)
    z = (log_moneyness + (annualized_drift - 0.5 * sigma * sigma) * t_years) / (
        sigma * math.sqrt(t_years)
    )
    return max(0.0, min(1.0, 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))))


def variant_drifts_annualized(
    r10: Optional[float],
    r60: Optional[float],
    r120: Optional[float],
) -> Dict[str, Optional[float]]:
    """Frozen trailing-return drift estimators, annualized per-second means."""
    def _per_year(r: Optional[float], window_s: float) -> Optional[float]:
        if r is None or not math.isfinite(r):
            return None
        return (r / window_s) * SECONDS_PER_YEAR

    out: Dict[str, Optional[float]] = {"driftless": 0.0}
    r10_ann = _per_year(r10, 10.0)
    r60_ann = _per_year(r60, 60.0)
    r120_ann = _per_year(r120, 120.0)
    out["mom10"] = r10_ann
    out["mom60"] = r60_ann
    out["mom120"] = r120_ann
    out["mom60_half"] = (0.5 * r60_ann) if r60_ann is not None else None
    out["rev60"] = (-r60_ann) if r60_ann is not None else None
    out["rev120"] = (-r120_ann) if r120_ann is not None else None
    return out


def _emit_plan_once() -> None:
    path = _path()
    with _PLAN_LOCK:
        if path in _PLAN_EMITTED_PATHS:
            return
        _PLAN_EMITTED_PATHS.add(path)
    try:
        _writer().append(
            {
                "type": "drift_calibration_shadow_plan",
                "schema_version": SCHEMA_VERSION,
                "plan_version": PLAN_VERSION,
                "event_ts_utc": datetime.now(timezone.utc).isoformat(),
                "universe_assets": sorted(UNIVERSE_ASSETS),
                "measurement_only": True,
                "question": (
                    "does any frozen drift-adjusted fair-value variant predict "
                    "settlement outcomes better than the driftless baseline, "
                    "scored by log-loss and Brier clustered by market and day"
                ),
                "variants": list(VARIANTS),
                "variant_formula": (
                    "z = (ln(S/K) + (mu_ann - sigma^2/2) T) / (sigma sqrt(T)); "
                    "mu_ann = trailing_log_return / window_seconds * seconds_per_year; "
                    "mom60_half applies 0.5 shrinkage; rev* flips sign"
                ),
                "literature_basis": {
                    "mean_reversion_15m": (
                        "Kitron & Wengrowicz 2026 arXiv:2608.21888: 90% of 183 "
                        "Binance pairs carry significant 15-minute directional "
                        "reversal concentrated after aggressive-taker-flow moves; "
                        "gross edge ~1.3bp vs ~5bp round-trip cost"
                    ),
                    "drift_estimation_bound": (
                        "Merton 1980: drift standard error scales sigma/sqrt(span) "
                        "regardless of sampling frequency; raw trailing drift is "
                        "noise-dominated at minute windows"
                    ),
                    "order_flow": (
                        "Cont/Kukanov/Stoikov 2014: order-flow imbalance linearly "
                        "predicts contemporaneous price change; nowcast not forecast"
                    ),
                    "cross_asset": (
                        "DOI 10.1016/j.jedc.2024.104863: minute-frequency "
                        "cross-crypto predictability up to ~10 minutes"
                    ),
                },
                "cautions": [
                    "calibration improvement is not tradeable edge: the market may price the same information",
                    "second-stage analysis must compare variant-vs-market pricing gaps, not just variant calibration",
                    "multiple-comparison discipline: 6 variants, primary comparison pre-declared as mom60 and rev60 vs driftless",
                    "no post-hoc variant edits; new variants require a new plan version",
                ],
                "sampling": "at most one row per market per 30s across all evaluation passes",
                "primary_comparisons": ["mom60_vs_driftless", "rev60_vs_driftless"],
                "minimum_sample": "30 distinct utc days before any conclusion; interim reads are diagnostic only",
            }
        )
    except Exception as exc:
        logger.debug("[DRIFT-CALIB-SHADOW] plan emission failed: %s", exc)


def maybe_log_from_decision(
    *,
    decision: Any,
    asset: str,
    ticker: str,
    spot_price: Optional[float],
    strike_price: Optional[float],
    seconds_to_expiry: Optional[float],
    annualized_vol: Optional[float],
    p_yes_driftless: Optional[float],
    yes_bid_cents: Optional[float] = None,
    yes_ask_cents: Optional[float] = None,
    rti_returns: Optional[Dict[str, Any]] = None,
    now_epoch: Optional[float] = None,
) -> bool:
    """Log one time-sliced calibration row.  Never raises; never mutates."""
    if not _enabled():
        return False
    try:
        asset_u = str(asset or "").upper()
        if asset_u not in UNIVERSE_ASSETS:
            return False
        spot = _float_or_none(spot_price)
        strike = _float_or_none(strike_price)
        tte = _float_or_none(seconds_to_expiry)
        vol = _float_or_none(annualized_vol)
        p_driftless_input = _float_or_none(p_yes_driftless)
        if (
            spot is None
            or strike is None
            or tte is None
            or tte <= 0.0
            or vol is None
            or vol <= 0.0
        ):
            return False

        ts = float(now_epoch if now_epoch is not None else time.time())
        key = str(ticker or "")
        if not key:
            return False

        returns = rti_returns or {}
        r10 = _float_or_none(returns.get("rti_return_10s"))
        r60 = _float_or_none(returns.get("rti_return_60s"))
        r120 = _float_or_none(returns.get("rti_return_120s"))
        if r60 is None and r120 is None:
            # Drift variants are the point of the measurement; a row without
            # them cannot score in the horse-race.  Checked before the sampling
            # claim so a data-gap tick does not burn the market's time slice.
            return False

        with _LAST_EMIT_LOCK:
            last = _LAST_EMIT.get(key, 0.0)
            if ts - last < SAMPLE_INTERVAL_S:
                return False
            _LAST_EMIT[key] = ts

        drifts = variant_drifts_annualized(r10, r60, r120)
        variant_probs: Dict[str, Optional[float]] = {}
        for name in VARIANTS:
            mu = drifts.get(name)
            if mu is None:
                variant_probs[name] = None
                continue
            variant_probs[name] = black_digital_p_yes(spot, strike, tte, vol, mu)

        # Cross-check: the module's own driftless recomputation should match
        # the production p_yes input closely; large deviations flag input
        # inconsistency in analysis.
        p_driftless_recomputed = variant_probs.get("driftless")

        _emit_plan_once()
        record = {
            "type": "drift_calibration_shadow_eval",
            "schema_version": SCHEMA_VERSION,
            "plan_version": PLAN_VERSION,
            "event_ts_utc": datetime.now(timezone.utc).isoformat(),
            "event_epoch": ts,
            "run_id": getattr(decision, "run_id", None),
            "decision_id": str(getattr(decision, "decision_id", "") or ""),
            "asset": asset_u,
            "ticker": key,
            "spot_price": spot,
            "strike_price": strike,
            "seconds_to_expiry": tte,
            "annualized_vol": vol,
            "log_moneyness": math.log(spot / strike) if strike > 0 else None,
            "moneyness_dist_bp": abs(spot - strike) / strike * 10000.0 if strike else None,
            "spot_above_strike": bool(spot >= strike),
            "rti_return_10s": r10,
            "rti_return_60s": r60,
            "rti_return_120s": r120,
            "drifts_annualized": drifts,
            "variant_probs": variant_probs,
            "p_yes_driftless_production": p_driftless_input,
            "p_yes_driftless_recomputed": p_driftless_recomputed,
            "yes_bid_cents": _float_or_none(yes_bid_cents),
            "yes_ask_cents": _float_or_none(yes_ask_cents),
            "market_yes_mid_frac": (
                (_float_or_none(yes_bid_cents) + _float_or_none(yes_ask_cents)) / 200.0
                if _float_or_none(yes_bid_cents) is not None
                and _float_or_none(yes_ask_cents) is not None
                else None
            ),
        }
        return bool(_writer().append(record))
    except Exception as exc:
        logger.debug("[DRIFT-CALIB-SHADOW] emission failed: %s", exc)
        return False


def reset_for_tests() -> None:
    with _LAST_EMIT_LOCK:
        _LAST_EMIT.clear()
    with _PLAN_LOCK:
        _PLAN_EMITTED_PATHS.clear()
