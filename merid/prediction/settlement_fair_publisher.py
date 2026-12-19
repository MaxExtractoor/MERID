"""Continuous settlement-fair-value publisher for exit-side consumers.

2026-12-19: root-caused production failure — the EV exit gate's trust chain
(``model_inputs_satisfactory``) requires a fresh (<=15s) model-derived
continuation value, and ``settlement_fair_prob`` — the physically-correct
partially-fixed-Asian settlement probability — was published only as a side
effect of the ENTRY decision path deep inside
``agent_grid_15m._generate_trade_decision_signal``.  Entry pre-gates
(cooldowns, caps, reentry guards, scope) reject most ticks before signal
generation, and market validation stops entry evaluation entirely inside
TTE 300s (``MIN_TIME_TO_EXPIRY_FOR_ENTRY_MIN``).  Measured on 2 days of
production exit evals: continuation source was ``settlement_fair_prob`` in
5/1071 evals (never inside TTE 120), the rest fell back to tautological
book-mid ``implied_prob`` or nothing — ``model_inputs_satisfactory`` was
true in 0.0% of terminal-window evals, so every discretionary exit was
hard-blocked and every terminal position rode to settlement regardless of
what the market was paying.

The fix is architectural: publication must be decoupled from entry
scanning.  This module publishes ``settlement_fair_prob`` (+ timestamp and
vol provenance) onto the canonical market state for every positioned
market on the position monitor's 5s poll cadence — the consumer-aligned
scope, since exit consumers are positions.  The write semantics are
identical to the entry path's inline publication, so consumers need no
changes; the unified-state mirror already copies the fields.

Kill switch: ``MERID_SETTLEMENT_FAIR_PUBLISHER_ENABLED=0``.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, Optional

from utils.logger import get_logger

logger = get_logger("merid.prediction.settlement_fair_publisher")

_VOL_DEFAULTS = {
    "BTC": 0.60,
    "ETH": 0.80,
    "SOL": 1.00,
    "XRP": 1.00,
    "DOGE": 1.20,
}


def _publisher_enabled() -> bool:
    return os.environ.get(
        "MERID_SETTLEMENT_FAIR_PUBLISHER_ENABLED", "1"
    ).strip().lower() in ("1", "true", "yes", "on")


def _resolve_expiry_dt(kalshi_state: Any, seconds_to_expiry: Optional[float]) -> Any:
    """Resolve expiry as a tz-aware datetime from state carriers.

    ``expected_expiration_time`` (ISO or epoch) wins; otherwise derive from
    the continuously-updated ``seconds_to_expiry`` — same clock basis the
    exit consumers use, so the distribution and the guard never disagree
    about the window boundary.
    """
    raw = getattr(kalshi_state, "expected_expiration_time", None)
    if raw is not None:
        try:
            if isinstance(raw, str):
                return datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if isinstance(raw, (int, float)) and raw > 0:
                return datetime.fromtimestamp(float(raw), tz=timezone.utc)
            if isinstance(raw, datetime):
                return raw
        except Exception:
            pass
    if seconds_to_expiry is not None and seconds_to_expiry > 0:
        # Whole-second floor: compute_settlement_distribution rejects
        # microsecond-precision expiries, and true market expiries are
        # whole-second quarter-hour boundaries.
        import math as _math
        return datetime.fromtimestamp(
            _math.floor(time.time() + float(seconds_to_expiry)), tz=timezone.utc
        )
    return None


def publish_settlement_fair_value(
    asset: str,
    ticker: str,
    kalshi_state: Any,
    *,
    seconds_to_expiry: Optional[float] = None,
) -> Optional[float]:
    """Build the settlement distribution for a positioned market and publish
    ``settlement_fair_prob``/``settlement_fair_prob_ts`` plus vol provenance
    onto the canonical market state.

    Returns the published P(yes) or None on any failure.  Fail-quiet by
    design: publication is best-effort and the trust chain already fails
    toward hold — a missing publication is never worse than the status quo.
    Publication is skipped outside (0, 900]s to expiry: no position in a
    15-minute market can live beyond it, and the distribution is the
    terminal-window object.
    """
    try:
        if not _publisher_enabled():
            return None
        if kalshi_state is None or not asset or not ticker:
            return None

        tte = seconds_to_expiry
        if tte is None:
            tte = getattr(kalshi_state, "seconds_to_expiry", None)
        if tte is None:
            return None
        try:
            tte = float(tte)
        except Exception:
            return None
        if not (0.0 < tte <= 900.0):
            return None

        strike = None
        for attr in ("window_strike_price", "strike_price"):
            v = getattr(kalshi_state, attr, None)
            if v is not None:
                try:
                    fv = float(v)
                    if fv > 0:
                        strike = fv
                        break
                except Exception:
                    continue
        if strike is None:
            return None

        expiry_dt = _resolve_expiry_dt(kalshi_state, tte)
        if expiry_dt is None:
            return None

        from merid.data.cf_rti_adapter import get_live_rti, get_rti_history
        from merid.prediction.settlement_distribution import (
            AuthoritativeSettlementWindow,
            build_settlement_state,
            compute_settlement_distribution,
        )

        obs = get_live_rti(asset)
        if obs is None or getattr(obs, "value", None) is None:
            return None
        try:
            spot = float(obs.value)
        except Exception:
            return None
        if spot <= 0:
            return None

        rti_history = get_rti_history(asset, max_age_s=90.0) or []

        latest_rti_ts = None
        _ts_ms = getattr(obs, "source_ts_ms", None)
        if _ts_ms is not None:
            try:
                latest_rti_ts = datetime.fromtimestamp(_ts_ms / 1000.0, tz=timezone.utc)
            except Exception:
                latest_rti_ts = None

        # Kalshi's own final-minute settlement accumulator when present —
        # same construction as the entry path.
        auth_window = None
        if (
            getattr(obs, "settle_window_avg_decimal", None) is not None
            and getattr(obs, "settle_window_count", None) is not None
            and getattr(obs, "settle_window_end_ms", None) is not None
        ):
            try:
                auth_window = AuthoritativeSettlementWindow(
                    observed_avg=obs.settle_window_avg_decimal,
                    observed_count=int(obs.settle_window_count),
                    window_end_ms=int(obs.settle_window_end_ms),
                    window_start_ms=int(getattr(obs, "settle_window_start_ms", 0) or 0),
                )
            except Exception:
                auth_window = None

        # Fast-spot forecast for un-banked samples (the helper is internally
        # gated by MERID_SETTLEMENT_FAST_SPOT, same as the entry path).
        fast_spot_level = None
        try:
            from merid.data.binance_spot_ws import settlement_forecast_level

            fast_spot_level = settlement_forecast_level(
                asset, spot, getattr(obs, "observed_ts_ms", None)
            )
        except Exception:
            fast_spot_level = None

        try:
            max_missing = max(0, int(os.environ.get("MERID_SETTLEMENT_MAX_MISSING_SAMPLES", "5")))
        except Exception:
            max_missing = 5

        now_dt = datetime.now(timezone.utc)
        sd_state = build_settlement_state(
            ticker=ticker,
            asset=asset,
            strike_price=strike,
            expiry_ts=expiry_dt,
            now_ts=now_dt,
            latest_rti=spot,
            latest_rti_decimal=getattr(obs, "value_decimal", None),
            latest_rti_ts=latest_rti_ts,
            rti_history=rti_history,
            source="cf_rti",
            settlement_reference="cfb_rti_live",
            authoritative_window=auth_window,
            fast_spot_forecast_level=fast_spot_level,
        )

        # Vol resolution identical to the entry path: env override, realized,
        # market-implied, then the per-asset default.  Terminal one-sided
        # books cannot identify a consensus mid, so no market_prob is passed
        # — the realized/configured resolution governs, matching the entry
        # path's terminal behavior.
        from merid.prediction.trade_decision import _resolve_annualized_vol

        requested_vol = float(
            os.environ.get(f"MERID_ANNUALIZED_VOL_{asset.upper()}")
            or _VOL_DEFAULTS.get(asset.upper(), 0.80)
        )
        resolved_vol, vol_source, _, _, _ = _resolve_annualized_vol(
            asset=asset,
            requested_vol=requested_vol,
            spot_price=spot,
            strike_price=strike,
            seconds_to_expiry=tte,
            market_prob=None,
        )

        distribution = compute_settlement_distribution(
            sd_state,
            annualized_vol=resolved_vol,
            max_missing_samples=max_missing,
        )
        _p_yes_raw = getattr(distribution, "p_yes_raw", None)
        if _p_yes_raw is None:
            return None
        try:
            p_yes = float(_p_yes_raw)
        except Exception:
            return None
        if not (0.0 <= p_yes <= 1.0):
            return None
        # The consumer trust chain represents continuation values in [1, 99]c;
        # exact 0/1 arises legitimately in near-fully-banked terminal windows
        # (deterministic settlement), which is exactly where the settlement
        # guard most needs the signal.  Clamp to the nearest representable
        # certainty instead of dropping the publication.
        p_yes = min(0.99, max(0.01, p_yes))

        kalshi_state.settlement_fair_prob = p_yes
        kalshi_state.settlement_fair_prob_ts = time.time()
        try:
            kalshi_state.annualized_vol = float(resolved_vol)
            kalshi_state.annualized_vol_source = str(vol_source)
        except Exception:
            pass
        return p_yes
    except Exception as exc:
        logger.debug("[SETTLEMENT-FAIR-PUB] asset=%s ticker=%s publish failed: %s", asset, ticker, exc)
        if os.environ.get("MERID_SETTLEMENT_FAIR_PUBLISHER_DEBUG_RAISE", "") == "1":
            raise
        return None
