"""Frozen favorite-band threshold-relaxation shadow cohort telemetry.

The lane is measurement-only: it never changes a trade decision.  It exists
because the strict 2026-12-18..25 taker-only counterfactual recut found one
economically coherent bucket that was positive in both non-overlapping
windows — selected-side entries priced 65-79c with TTE 300-600s — while the
same evidence was still too small and too asymmetric for live promotion.
Records are written for arm-specific first entries into that pre-registered
domain — the first raw terminal-edge row for diagnostics, and separately the
first otherwise-admissible terminal-edge row for the executable primary
estimand — so post-settlement analysis can cluster market/side episodes
rather than weighting repeated evaluation frequency.

Primary question: if the *current effective* edge bound were relaxed only
for this narrow taker cohort, would otherwise-admissible positive-net
candidates have been profitable after realistic costs and quote persistence?
"""
from __future__ import annotations

import heapq
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from utils.logger import get_logger

logger = get_logger("merid.prediction.favorite_band_shadow")

PLAN_VERSION = "favorite_band_threshold_shadow_v1_2026-12-25"
SCHEMA_VERSION = 1
UNIVERSE_ASSETS = frozenset(("BTC", "ETH", "SOL", "XRP", "DOGE"))
PRICE_LO_CENTS = 65.0
PRICE_HI_CENTS = 80.0  # exclusive, matching the audit's 65-79c bucket
TTE_MIN_SECONDS = 300.0
TTE_MAX_SECONDS = 600.0  # exclusive, matching the audit's 300-600s bucket
MIN_GROSS_EDGE_CENTS = 2.0
PERSISTENCE_HORIZONS_MS = (250, 500, 1000)

PROMOTION_BAR = {
    "effect_metric": "first_otherwise_admissible_terminal_edge_entry_hold_to_settlement_mean_cents_per_contract_after_realistic_entry_costs",
    "independence_unit": "first_otherwise_admissible_terminal_edge_entry_per_market_side_clustered_by_market",
    "minimum_independent_market_side_clusters": 150,
    "minimum_distinct_utc_days": 5,
    "bootstrap": "cluster_by_market",
    "pass_condition": "cluster_bootstrap_95pct_lower_bound_positive_after_realistic_costs",
    "primary_arm": "otherwise_admissible_terminal_edge_gate_with_500ms_quote_persistence",
    "raw_screen_arm": "terminal_edge_gate_before_hidden_gate_filters_diagnostic_only",
    "minimum_500ms_quote_persistence_fraction": 0.40,
    "missing_quote_probes_count_as_nonpersistent": True,
    "max_single_day_pnl_share": 0.60,
    "max_single_market_pnl_share": 0.25,
    "concentration_share_semantics": "positive_day_or_market_net_contribution_divided_by_positive_total_net_pnl; losing_episodes_inflate_shares",
    "dominance_tests_apply_to_multi_asset_cohorts_only": True,
    "edge_inversion_fail_condition": "realized_mean_cents decreases monotonically as claimed_edge_bucket rises",
    "preimplementation_review_required": "stratify fade-shaped rows and review downstream portfolio/router/fade-gate attrition before any live threshold change",
    "walkforward": "out-of-sample data after 2026-12-25 only; no post-hoc cohort edits",
}

_DEFAULT_PATH = os.path.join("logs", "favorite_band_threshold_shadow.jsonl")
_EPSILON_CENTS = 1e-6


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _enabled() -> bool:
    return _env_bool("MERID_FAVORITE_BAND_SHADOW_ENABLED", True)


def _persistence_enabled() -> bool:
    return _env_bool("MERID_FAVORITE_BAND_SHADOW_PERSISTENCE_ENABLED", True)


def _path() -> str:
    return os.environ.get("MERID_FAVORITE_BAND_SHADOW_LOG", _DEFAULT_PATH)


def _writer():
    from utils.async_jsonl_writer import get_async_jsonl_writer

    return get_async_jsonl_writer(
        _path(),
        max_bytes=int(os.environ.get("MERID_FAVORITE_BAND_SHADOW_MAX_BYTES", str(100 * 1024 * 1024))),
        backup_count=int(os.environ.get("MERID_FAVORITE_BAND_SHADOW_BACKUPS", "3")),
    )


_PLAN_EMITTED_PATHS = set()
_PLAN_LOCK = threading.Lock()


def _emit_plan_once() -> None:
    path = _path()
    with _PLAN_LOCK:
        if path in _PLAN_EMITTED_PATHS:
            return
        _PLAN_EMITTED_PATHS.add(path)
    try:
        _writer().append(
            {
                "type": "favorite_band_threshold_shadow_plan",
                "schema_version": SCHEMA_VERSION,
                "plan_version": PLAN_VERSION,
                "event_ts_utc": datetime.now(timezone.utc).isoformat(),
                "universe_assets": sorted(UNIVERSE_ASSETS),
                "route": "taker",
                "entry_price_basis": "ask",
                "price_domain_cents": [PRICE_LO_CENTS, PRICE_HI_CENTS],
                "price_domain_semantics": "inclusive_lower_exclusive_upper",
                "tte_domain_seconds": [TTE_MIN_SECONDS, TTE_MAX_SECONDS],
                "tte_domain_semantics": "inclusive_lower_exclusive_upper",
                "min_gross_edge_cents": MIN_GROSS_EDGE_CENTS,
                "net_edge_domain": "positive_conservative_net_edge",
                "required_edge_semantics": "effective_gate_edge_cents_after_marginal_band_and_midwin_relief compared with gate_ev_cents; route_required_edge_cents_and_raw_net_shortfall_retained_for_diagnostics",
                "downstream_gate_scope": "decision-internal gates only; fade/portfolio/router/risk-allocator attrition is not simulated and must be reviewed before promotion",
                "edge_bucket_boundaries_cents": [0.0, 0.5, 1.0, 1.5],
                "persistence_horizons_ms": list(PERSISTENCE_HORIZONS_MS),
                "persistence_semantics": "executable_same_or_better_side_ask_with_positive_touch_depth_at_horizon",
                "emission_unit": "arm_specific_first_terminal_or_admissible_entry_per_market_side_process_local",
                "analysis_arms": {
                    "raw_screen": "first terminal edge-gate row per market+side before hidden structural/evidence filters; diagnostic continuity with the historical counterfactual screen",
                    "otherwise_admissible": "first terminal edge-gate row per market+side with economics PASS, evidence_ok, no hard safety block, no measured structural block, and visible/touch depth >= 1 contract",
                    "execution_adjusted": "first otherwise-admissible rows whose side ask remains executable at the same or a better price with positive touch depth after 500ms",
                },
                "promotion_bar": PROMOTION_BAR,
            }
        )
    except Exception as exc:
        logger.debug("[FAVORITE-BAND-SHADOW] plan emission failed: %s", exc)


def edge_bucket(edge_cents: Optional[float]) -> Optional[str]:
    try:
        edge = float(edge_cents)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(edge) or edge <= 0.0:
        return None
    if edge < 0.5:
        return "0.0_0.5"
    if edge < 1.0:
        return "0.5_1.0"
    if edge < 1.5:
        return "1.0_1.5"
    return "gte1.5"


def edge_shortfall_bucket(shortfall_cents: Optional[float]) -> Optional[str]:
    try:
        shortfall = float(shortfall_cents)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(shortfall):
        return None
    if shortfall <= 0.0:
        return "clears_current_bound"
    if shortfall < 0.5:
        return "0.0_0.5"
    if shortfall < 1.0:
        return "0.5_1.0"
    if shortfall < 1.5:
        return "1.0_1.5"
    if shortfall < 2.0:
        return "1.5_2.0"
    return "gte2.0"


def tte_bucket(tte_seconds: Optional[float]) -> Optional[str]:
    try:
        tte = float(tte_seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(tte) or tte < TTE_MIN_SECONDS or tte >= TTE_MAX_SECONDS:
        return None
    if tte < 450.0:
        return "300_450"
    return "450_600"


def price_bucket(price_cents: Optional[float]) -> Optional[str]:
    try:
        price = float(price_cents)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price < PRICE_LO_CENTS or price >= PRICE_HI_CENTS:
        return None
    if price < 70.0:
        return "65_70"
    if price < 75.0:
        return "70_75"
    return "75_80"


class _EpisodeDeduper:
    def __init__(self, max_age_s: float = 7200.0, max_keys: int = 4096) -> None:
        self.max_age_s = float(max_age_s)
        self.max_keys = int(max_keys)
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()

    def claim(self, key: str, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._lock:
            if len(self._seen) >= self.max_keys:
                cutoff = ts - self.max_age_s
                for old_key, old_ts in list(self._seen.items()):
                    if old_ts < cutoff:
                        self._seen.pop(old_key, None)
            prior = self._seen.get(key)
            if prior is not None and ts - prior < self.max_age_s:
                return False
            if len(self._seen) >= self.max_keys:
                return False
            self._seen[key] = ts
            return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


_DEDUPER = _EpisodeDeduper()


def _float_or_none(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _spot_feed_fields(asset: str, rti_age_ms: Optional[float]) -> Dict[str, Any]:
    binance_age = None
    binance_price = None
    feed_enabled = None
    feed_running = None
    try:
        from merid.data.binance_spot_ws import spot_feed_health

        health = spot_feed_health()
        feed_enabled = bool(health.get("enabled"))
        feed_running = bool(health.get("running"))
        asset_health = (health.get("assets") or {}).get(str(asset or "").upper()) or {}
        binance_age = _float_or_none(asset_health.get("age_ms"))
        binance_price = _float_or_none(asset_health.get("price"))
    except Exception:
        pass
    return {
        "spot_feed_source": "cf_rti" if rti_age_ms is not None else "unknown",
        "spot_feed_age_ms": rti_age_ms,
        "binance_spot_age_ms": binance_age,
        "binance_spot_price": binance_price,
        "binance_spot_feed_enabled": feed_enabled,
        "binance_spot_feed_running": feed_running,
    }


def side_ask_snapshot(market_state: Any, side: str) -> Tuple[Optional[float], Optional[float]]:
    if market_state is None:
        return None, None
    if str(side).lower() == "yes":
        price = _float_or_none(getattr(market_state, "best_ask_cents", None))
        depth = _float_or_none(getattr(market_state, "min_depth_no", None))
    else:
        price = _float_or_none(getattr(market_state, "best_no_ask_cents", None))
        if price is None:
            yes_bid = _float_or_none(getattr(market_state, "best_bid_cents", None))
            price = 100.0 - yes_bid if yes_bid is not None else None
        depth = _float_or_none(getattr(market_state, "min_depth_yes", None))
    return price, depth


def _market_book_age_ms(market_state: Any, now_mono: Optional[float] = None) -> Optional[float]:
    if market_state is None:
        return None
    last = _float_or_none(getattr(market_state, "last_book_update_ts", None))
    if last is None or last <= 0:
        return None
    now = time.monotonic() if now_mono is None else float(now_mono)
    return max(0.0, (now - last) * 1000.0)


def evaluate_persistence_sample(
    *,
    market_state: Any,
    side: str,
    initial_ask_cents: float,
    horizon_ms: int,
    created_mono: float,
    now_mono: Optional[float] = None,
) -> Dict[str, Any]:
    now = time.monotonic() if now_mono is None else float(now_mono)
    current_ask, current_depth = side_ask_snapshot(market_state, side)
    initial = float(initial_ask_cents)
    same_price = (
        current_ask is not None
        and abs(float(current_ask) - initial) <= _EPSILON_CENTS
    )
    same_or_better = (
        current_ask is not None
        and float(current_ask) <= initial + _EPSILON_CENTS
    )
    depth_available = current_depth is not None and float(current_depth) >= 1.0
    executable_same_or_better = bool(same_or_better and depth_available)
    return {
        "horizon_ms": int(horizon_ms),
        "actual_delay_ms": round(max(0.0, (now - float(created_mono)) * 1000.0), 3),
        "initial_ask_cents": initial,
        "current_ask_cents": current_ask,
        "ask_change_cents": (
            round(float(current_ask) - initial, 6)
            if current_ask is not None
            else None
        ),
        "same_price": bool(same_price),
        "same_or_better": bool(same_or_better),
        "depth_available": bool(depth_available),
        "executable_same_or_better": executable_same_or_better,
        "current_touch_depth_contracts": current_depth,
        "quote_age_ms": _market_book_age_ms(market_state, now),
        "quote_owner": getattr(market_state, "quote_owner", None),
        "book_initialized": getattr(market_state, "book_initialized", None),
        "book_sequence_confirmed": getattr(market_state, "live_sequence_confirmed", None),
    }


@dataclass
class _PersistenceProbe:
    probe_id: str
    decision_id: str
    candidate_id: str
    dedupe_key: str
    asset: str
    ticker: str
    side: str
    initial_ask_cents: float
    initial_touch_depth_contracts: Optional[float]
    market_state: Any
    created_mono: float
    created_wall_ts: float
    horizons_ms: Tuple[int, ...] = PERSISTENCE_HORIZONS_MS
    horizon_index: int = 0
    results: Dict[str, Dict[str, Any]] = field(default_factory=dict)


_PROBE_HEAP: List[Tuple[float, int, _PersistenceProbe]] = []
_PROBE_CV = threading.Condition()
_PROBE_SEQ = 0
_PROBE_THREAD_STARTED = False


def _max_pending_probes() -> int:
    try:
        return max(1, int(os.environ.get("MERID_FAVORITE_BAND_SHADOW_MAX_PROBES", "512")))
    except (TypeError, ValueError):
        return 512


def _emit_persistence_result(probe: _PersistenceProbe) -> None:
    record = {
        "type": "favorite_band_threshold_shadow_quote_persistence",
        "schema_version": SCHEMA_VERSION,
        "plan_version": PLAN_VERSION,
        "event_ts_utc": datetime.now(timezone.utc).isoformat(),
        "probe_id": probe.probe_id,
        "decision_id": probe.decision_id,
        "candidate_id": probe.candidate_id,
        "dedupe_key": probe.dedupe_key,
        "asset": probe.asset,
        "ticker": probe.ticker,
        "side": probe.side,
        "initial_ask_cents": probe.initial_ask_cents,
        "initial_touch_depth_contracts": probe.initial_touch_depth_contracts,
        "created_wall_ts": probe.created_wall_ts,
        "persistence_semantics": "executable_same_or_better_side_ask_with_positive_touch_depth_at_horizon",
        "horizons": probe.results,
    }
    for horizon in PERSISTENCE_HORIZONS_MS:
        sample = probe.results.get(str(horizon)) or {}
        record[f"quote_persistent_{horizon}ms"] = bool(sample.get("executable_same_or_better"))
        record[f"quote_same_price_{horizon}ms"] = bool(sample.get("same_price"))
        record[f"quote_depth_available_{horizon}ms"] = bool(sample.get("depth_available"))
    try:
        _writer().append(record)
    except Exception as exc:
        logger.debug("[FAVORITE-BAND-SHADOW] persistence write failed: %s", exc)


def _persistence_worker() -> None:
    global _PROBE_SEQ
    while True:
        with _PROBE_CV:
            while not _PROBE_HEAP:
                _PROBE_CV.wait()
            now = time.monotonic()
            due, _, probe = _PROBE_HEAP[0]
            wait_s = due - now
            if wait_s > 0:
                _PROBE_CV.wait(timeout=wait_s)
                continue
            heapq.heappop(_PROBE_HEAP)
        try:
            horizon = probe.horizons_ms[probe.horizon_index]
            probe.results[str(horizon)] = evaluate_persistence_sample(
                market_state=probe.market_state,
                side=probe.side,
                initial_ask_cents=probe.initial_ask_cents,
                horizon_ms=horizon,
                created_mono=probe.created_mono,
            )
            probe.horizon_index += 1
            if probe.horizon_index < len(probe.horizons_ms):
                next_horizon = probe.horizons_ms[probe.horizon_index]
                with _PROBE_CV:
                    _PROBE_SEQ += 1
                    heapq.heappush(
                        _PROBE_HEAP,
                        (
                            probe.created_mono + next_horizon / 1000.0,
                            _PROBE_SEQ,
                            probe,
                        ),
                    )
                    _PROBE_CV.notify()
            else:
                _emit_persistence_result(probe)
        except Exception as exc:
            logger.debug("[FAVORITE-BAND-SHADOW] persistence probe failed: %s", exc)


def _ensure_persistence_thread() -> None:
    global _PROBE_THREAD_STARTED
    if _PROBE_THREAD_STARTED:
        return
    with _PROBE_CV:
        if not _PROBE_THREAD_STARTED:
            threading.Thread(
                target=_persistence_worker,
                name="favorite-band-shadow-persistence",
                daemon=True,
            ).start()
            _PROBE_THREAD_STARTED = True


def schedule_quote_persistence_probe(
    *,
    probe_id: str,
    decision_id: str,
    candidate_id: str,
    dedupe_key: str,
    asset: str,
    ticker: str,
    side: str,
    initial_ask_cents: float,
    initial_touch_depth_contracts: Optional[float],
    market_state: Any,
    horizons_ms: Tuple[int, ...] = PERSISTENCE_HORIZONS_MS,
) -> Optional[str]:
    global _PROBE_SEQ
    if market_state is None or not _persistence_enabled():
        return None
    try:
        created_mono = time.monotonic()
        probe = _PersistenceProbe(
            probe_id=probe_id,
            decision_id=decision_id,
            candidate_id=candidate_id,
            dedupe_key=dedupe_key,
            asset=asset,
            ticker=ticker,
            side=side,
            initial_ask_cents=float(initial_ask_cents),
            initial_touch_depth_contracts=initial_touch_depth_contracts,
            market_state=market_state,
            created_mono=created_mono,
            created_wall_ts=time.time(),
            horizons_ms=tuple(int(h) for h in horizons_ms),
        )
        if not probe.horizons_ms:
            return None
        _ensure_persistence_thread()
        with _PROBE_CV:
            if len(_PROBE_HEAP) >= _max_pending_probes():
                return None
            _PROBE_SEQ += 1
            heapq.heappush(
                _PROBE_HEAP,
                (
                    created_mono + probe.horizons_ms[0] / 1000.0,
                    _PROBE_SEQ,
                    probe,
                ),
            )
            _PROBE_CV.notify()
        return probe_id
    except Exception as exc:
        logger.debug("[FAVORITE-BAND-SHADOW] probe schedule failed: %s", exc)
        return None


def _candidate_id_from_decision(decision_id: str) -> str:
    text = str(decision_id or "")
    if ":" in text:
        return text.rsplit(":", 1)[0]
    return text


def _structural_blocks(indicators: Dict[str, Any], side: str) -> Dict[str, Any]:
    return {
        "regime": indicators.get(f"{side}_regime_block"),
        "conviction": indicators.get(f"{side}_conviction_block"),
        "throttle": indicators.get(f"{side}_throttle_block"),
        "countertrend_lane": indicators.get(f"{side}_ct_lane_block"),
        "trendside": indicators.get(f"{side}_trendside_block"),
        "directional_invariant": indicators.get(f"directional_veto_{side}"),
        "momentum_countertrend": indicators.get(f"{side}_momentum_block"),
        "spike_created": indicators.get(f"{side}_spike_pin_block"),
        "orbiter": indicators.get(f"{side}_orbiter_block"),
        "bookflow": indicators.get(f"{side}_bookflow_block"),
        "coinflip": indicators.get(f"{side}_coinflip_block"),
        "price_cap": indicators.get(f"{side}_price_cap_block"),
        "deadzone": indicators.get(f"{side}_deadzone_block"),
        "late_window": indicators.get(f"{side}_late_probe_block"),
        "cheap_lotto": indicators.get(f"{side}_cheap_lotto_block"),
        "tail_guard": bool(indicators.get(f"tail_guard_violation_{side}")),
    }


def maybe_log_from_decision(
    *,
    decision: Any,
    route: str,
    price_basis: str = "ask",
    market_state: Any = None,
    yes_bid_cents: Optional[float] = None,
    yes_ask_cents: Optional[float] = None,
    no_bid_cents: Optional[float] = None,
    no_ask_cents: Optional[float] = None,
    yes_depth_visible_contracts: Optional[float] = None,
    no_depth_visible_contracts: Optional[float] = None,
    quote_age_ms: Optional[float] = None,
    rti_age_ms: Optional[float] = None,
    rti_book_skew_ms: Optional[float] = None,
    book_sequence_confirmed: Optional[bool] = None,
    book_initialized: Optional[bool] = None,
    cfb_execution_eligible: Optional[bool] = None,
) -> bool:
    if (
        not _enabled()
        or str(route or "") != "taker"
        or str(price_basis or "ask").lower() != "ask"
    ):
        return False
    try:
        indicators = getattr(decision, "indicators", None) or {}
        asset = str(getattr(decision, "asset", "") or "").upper()
        if asset not in UNIVERSE_ASSETS:
            return False
        tte = _float_or_none(getattr(decision, "seconds_to_expiry", None))
        tte_bucket_name = tte_bucket(tte)
        if tte is None or tte_bucket_name is None:
            return False
        side = str(getattr(decision, "best_side", None) or getattr(decision, "selected_outcome", "") or "").lower()
        if side not in ("yes", "no"):
            return False
        breakdown = getattr(decision, f"{side}_edge_breakdown", None)
        if breakdown is None:
            return False
        net_edge_cents = _float_or_none(getattr(breakdown, "net_edge", None))
        net_edge_cents = net_edge_cents * 100.0 if net_edge_cents is not None else None
        gross_edge_cents = _float_or_none(getattr(breakdown, "gross_edge", None))
        gross_edge_cents = gross_edge_cents * 100.0 if gross_edge_cents is not None else None
        price_cents = _float_or_none(getattr(breakdown, "executable_entry_price", None))
        price_cents = price_cents * 100.0 if price_cents is not None else None
        price_bucket_name = price_bucket(price_cents)
        edge_bucket_name = edge_bucket(net_edge_cents)
        if (
            price_cents is None
            or price_bucket_name is None
            or net_edge_cents is None
            or net_edge_cents <= 0.0
            or gross_edge_cents is None
            or gross_edge_cents < MIN_GROSS_EDGE_CENTS
            or edge_bucket_name is None
        ):
            return False

        route_required_edge_cents = _float_or_none(indicators.get(f"{side}_route_required_edge_cents"))
        effective_required_edge_cents = _float_or_none(indicators.get(f"{side}_effective_required_edge_cents"))
        effective_gate_edge_cents = _float_or_none(indicators.get(f"{side}_effective_gate_edge_cents"))
        # ``route_required`` is the unslackened post-caution policy bound.
        # The admission comparison itself uses ``effective_gate_edge`` after
        # marginal-band/midwin relief; measuring shortfall against the former
        # would overstate the incremental relaxation cohort whenever those
        # reliefs already apply.
        required_edge_cents = effective_gate_edge_cents
        if required_edge_cents is None:
            required_edge_cents = effective_required_edge_cents
        if required_edge_cents is None:
            required_edge_cents = route_required_edge_cents
        if required_edge_cents is None:
            required_edge_cents = _float_or_none(getattr(decision, "edge_threshold", None))
            required_edge_cents = required_edge_cents * 100.0 if required_edge_cents is not None else None
        gate_ev_cents = _float_or_none(indicators.get(f"{side}_gate_ev_cents"))
        if gate_ev_cents is None:
            gate_ev_cents = _float_or_none(indicators.get(f"{side}_epc_eff_edge_cents"))
        if gate_ev_cents is None:
            gate_ev_cents = net_edge_cents
        threshold_shortfall_cents = (
            required_edge_cents - gate_ev_cents
            if required_edge_cents is not None and gate_ev_cents is not None
            else None
        )
        raw_net_threshold_shortfall_cents = (
            required_edge_cents - net_edge_cents
            if required_edge_cents is not None
            else None
        )
        edge_gate_below_current_bound = bool(
            threshold_shortfall_cents is not None and threshold_shortfall_cents > 0.0
        )
        selected_outcome = getattr(decision, "selected_outcome", None)
        no_trade_reason = getattr(decision, "no_trade_reason", None)
        terminal_edge_gate = bool(no_trade_reason == f"{side}_edge_below_threshold")
        # The estimand is the first point at which the edge threshold itself
        # is the binding terminal gate.  A structural block that precedes the
        # edge gate in the no-trade cascade must not consume the episode: if
        # that block clears later while the edge shortfall remains, a relaxed
        # threshold could still have entered there.  Hidden concurrent blocks
        # are still recorded below and exclude the row from the primary arm.
        if not terminal_edge_gate:
            return False

        ticker = str(getattr(decision, "ticker", "") or "")
        decision_id = str(getattr(decision, "decision_id", "") or "")
        candidate_id = _candidate_id_from_decision(decision_id)
        episode_key = f"{ticker}|{side}"
        dedupe_key = episode_key
        yes_ask_touch_depth = _float_or_none(getattr(market_state, "min_depth_no", None))
        no_ask_touch_depth = _float_or_none(getattr(market_state, "min_depth_yes", None))
        side_touch_depth = yes_ask_touch_depth if side == "yes" else no_ask_touch_depth
        side_visible_depth = yes_depth_visible_contracts if side == "yes" else no_depth_visible_contracts
        side_ask_input = yes_ask_cents if side == "yes" else no_ask_cents
        side_bid_input = yes_bid_cents if side == "yes" else no_bid_cents

        side_verdicts = indicators.get("side_verdicts") or {}
        side_verdict = side_verdicts.get(side) or {}
        admission_verdict = side_verdict.get("admission_verdict") or indicators.get(f"{side}_admission_verdict")
        economics_verdict = side_verdict.get("economics_verdict") or indicators.get(f"{side}_economics_verdict")
        evidence_verdict = side_verdict.get("evidence_verdict") or indicators.get(f"{side}_evidence_verdict")
        exploration_verdict = side_verdict.get("exploration_verdict") or indicators.get(f"{side}_exploration_verdict")
        evidence_ok = bool(indicators.get(f"{side}_evidence_ok"))
        hard_safety_block = bool(
            admission_verdict == "HARD_SAFETY_BLOCK"
            or evidence_verdict == "HARD_BLOCK"
            or indicators.get(f"{side}_legacy_risk_hard_block")
        )
        structural_block_values = _structural_blocks(indicators, side)
        concurrent_structural_blocks = [
            name for name, value in structural_block_values.items() if value
        ]
        depth_ok = bool(
            (_float_or_none(side_visible_depth) or 0.0) >= 1.0
            or (_float_or_none(side_touch_depth) or 0.0) >= 1.0
        )
        selected_live = bool(selected_outcome == side)
        otherwise_admissible = bool(
            terminal_edge_gate
            and not selected_live
            and economics_verdict == "PASS"
            and evidence_ok
            and not hard_safety_block
            and not concurrent_structural_blocks
            and depth_ok
        )

        # Keep the historical raw screen and the executable primary arm as
        # separate episode clocks.  A first terminal-edge row with hidden
        # evidence/structural blocks is useful diagnostics, but it is not the
        # moment a relaxed-threshold live system would have entered.  The
        # primary clock therefore waits for the first terminal-edge row whose
        # other measured admission gates are clear.  Each arm still has at
        # most one row per market+side.
        raw_dedupe_key = f"{episode_key}|raw_terminal"
        primary_dedupe_key = f"{episode_key}|primary_admissible"
        raw_episode_member = _DEDUPER.claim(raw_dedupe_key)
        primary_episode_member = bool(
            otherwise_admissible and _DEDUPER.claim(primary_dedupe_key)
        )
        if not raw_episode_member and not primary_episode_member:
            return False
        if raw_episode_member and primary_episode_member:
            episode_role = "raw_and_primary_first"
        elif raw_episode_member:
            episode_role = "raw_first_terminal"
        else:
            episode_role = "primary_first_admissible"

        _emit_plan_once()
        if selected_live:
            shadow_resolution = "selected_live"
        elif terminal_edge_gate:
            shadow_resolution = "terminal_edge_gate"
        elif no_trade_reason:
            shadow_resolution = "blocked_by_other_reason"
        elif edge_gate_below_current_bound:
            shadow_resolution = "below_current_bound_unresolved"
        else:
            shadow_resolution = "clears_current_bound"

        probe_id = None
        if primary_episode_member:
            probe_id = schedule_quote_persistence_probe(
                probe_id=f"fbp-{uuid.uuid4().hex[:16]}",
                decision_id=decision_id,
                candidate_id=candidate_id,
                dedupe_key=dedupe_key,
                asset=asset,
                ticker=ticker,
                side=side,
                initial_ask_cents=price_cents,
                initial_touch_depth_contracts=side_touch_depth,
                market_state=market_state,
            )

        spread = None
        if side_ask_input is not None and side_bid_input is not None:
            spread = float(side_ask_input) - float(side_bid_input)
        market_lean_cents = _float_or_none(indicators.get("market_lean_cents"))
        fade_shaped = None
        if market_lean_cents is not None:
            opposing = (
                (side == "yes" and market_lean_cents < 0.0)
                or (side == "no" and market_lean_cents > 0.0)
            )
            fade_shaped = bool(opposing and abs(market_lean_cents) >= 10.0)
        spot_fields = _spot_feed_fields(asset, _float_or_none(rti_age_ms))
        record = {
            "type": "favorite_band_threshold_shadow_eval",
            "schema_version": SCHEMA_VERSION,
            "plan_version": PLAN_VERSION,
            "event_ts_utc": datetime.now(timezone.utc).isoformat(),
            "run_id": getattr(decision, "run_id", None),
            "decision_id": decision_id,
            "candidate_id": candidate_id,
            "parent_decision_id": decision_id,
            "parent_joined_inline": True,
            "dedupe_key": dedupe_key,
            "episode_key": episode_key,
            "episode_role": episode_role,
            "raw_dedupe_key": raw_dedupe_key,
            "primary_dedupe_key": primary_dedupe_key,
            "raw_episode_member": raw_episode_member,
            "primary_episode_member": primary_episode_member,
            "dedupe_scope": "arm_specific_first_terminal_or_admissible_entry_per_market_side_process_local",
            "asset": asset,
            "ticker": ticker,
            "route": route,
            "entry_price_basis": str(price_basis or "ask").lower(),
            "side": side,
            "decision_selected_outcome": selected_outcome,
            "decision_no_trade_reason": no_trade_reason,
            "shadow_resolution": shadow_resolution,
            "terminal_edge_gate": terminal_edge_gate,
            "otherwise_admissible_pre_quote": otherwise_admissible,
            "raw_screen_member": raw_episode_member,
            "economics_verdict": economics_verdict,
            "evidence_verdict": evidence_verdict,
            "exploration_verdict": exploration_verdict,
            "admission_verdict": admission_verdict,
            "evidence_ok": evidence_ok,
            "hard_safety_block": hard_safety_block,
            "structural_blocks": structural_block_values,
            "concurrent_structural_blocks": concurrent_structural_blocks,
            "concurrent_structural_block_count": len(concurrent_structural_blocks),
            "depth_ok": depth_ok,
            "moneyness_dist_frac": _float_or_none(indicators.get("moneyness_dist_frac")),
            "moneyness_dist_bp": (
                _float_or_none(indicators.get("moneyness_dist_frac")) * 10000.0
                if _float_or_none(indicators.get("moneyness_dist_frac")) is not None
                else None
            ),
            "z_score": _float_or_none(indicators.get("z_score")),
            "market_lean_cents": market_lean_cents,
            "fade_shaped_10c": fade_shaped,
            "spot_price": _float_or_none(indicators.get("bachelier_spot")),
            "strike_price": _float_or_none(indicators.get("strike")),
            "seconds_to_expiry": tte,
            "tte_bucket": tte_bucket_name,
            "yes_bid_cents": _float_or_none(yes_bid_cents),
            "yes_ask_cents": _float_or_none(yes_ask_cents),
            "no_bid_cents": _float_or_none(no_bid_cents),
            "no_ask_cents": _float_or_none(no_ask_cents),
            "side_bid_cents": _float_or_none(side_bid_input),
            "side_ask_cents": _float_or_none(side_ask_input),
            "side_spread_cents": spread,
            "model_p_selected": _float_or_none(getattr(breakdown, "p_selected", None)),
            "model_p_opposite": _float_or_none(getattr(breakdown, "p_opposite", None)),
            "held_price_cents": price_cents,
            "price_bucket": price_bucket_name,
            "gross_edge_cents": gross_edge_cents,
            "net_edge_cents": net_edge_cents,
            "edge_bucket": edge_bucket_name,
            "required_edge_cents": required_edge_cents,
            "route_required_edge_cents": route_required_edge_cents,
            "effective_required_edge_cents": effective_required_edge_cents,
            "effective_gate_edge_cents": effective_gate_edge_cents,
            "gate_ev_cents": gate_ev_cents,
            "threshold_shortfall_cents": threshold_shortfall_cents,
            "raw_net_threshold_shortfall_cents": raw_net_threshold_shortfall_cents,
            "edge_shortfall_bucket": edge_shortfall_bucket(threshold_shortfall_cents),
            "edge_gate_below_current_bound": edge_gate_below_current_bound,
            "entry_fee_cents": (
                _float_or_none(getattr(breakdown, "entry_fee", None)) * 100.0
                if _float_or_none(getattr(breakdown, "entry_fee", None)) is not None
                else None
            ),
            "exit_cost_reserve_cents": (
                _float_or_none(getattr(breakdown, "exit_cost_reserve", None)) * 100.0
                if _float_or_none(getattr(breakdown, "exit_cost_reserve", None)) is not None
                else None
            ),
            "model_risk_reserve_cents": (
                _float_or_none(getattr(breakdown, "model_risk_reserve", None)) * 100.0
                if _float_or_none(getattr(breakdown, "model_risk_reserve", None)) is not None
                else None
            ),
            "adverse_selection_reserve_cents": (
                _float_or_none(getattr(breakdown, "adverse_selection_reserve", None)) * 100.0
                if _float_or_none(getattr(breakdown, "adverse_selection_reserve", None)) is not None
                else None
            ),
            "depth_visible_contracts": _float_or_none(side_visible_depth),
            "depth_touch_contracts": side_touch_depth,
            "yes_depth_visible_contracts": _float_or_none(yes_depth_visible_contracts),
            "no_depth_visible_contracts": _float_or_none(no_depth_visible_contracts),
            "yes_ask_touch_depth_contracts": yes_ask_touch_depth,
            "no_ask_touch_depth_contracts": no_ask_touch_depth,
            "quote_age_ms": _float_or_none(quote_age_ms),
            "rti_age_ms": _float_or_none(rti_age_ms),
            "rti_book_skew_ms": _float_or_none(rti_book_skew_ms),
            "quote_owner": indicators.get("quote_owner") or getattr(market_state, "quote_owner", None),
            "quote_degraded_mode": bool(
                indicators.get("quote_degraded_mode")
                or getattr(market_state, "degraded_mode", False)
            ),
            "ws_last_event_age_ms": indicators.get("ws_last_event_age_ms"),
            "ws_last_queue_wait_ms": indicators.get("ws_last_queue_wait_ms"),
            "ws_rest_bid_diff_ticks": indicators.get("ws_rest_bid_diff_ticks"),
            "ws_rest_ask_diff_ticks": indicators.get("ws_rest_ask_diff_ticks"),
            "ws_parity_healthy": indicators.get("ws_parity_healthy"),
            "book_sequence_confirmed": book_sequence_confirmed,
            "book_initialized": book_initialized,
            "cfb_execution_eligible": cfb_execution_eligible,
            "settlement_used_fast_spot": indicators.get("settlement_used_fast_spot"),
            "persistence_probe_id": probe_id,
            "persistence_probe_scheduled": probe_id is not None,
        }
        record.update(spot_fields)
        return bool(_writer().append(record))
    except Exception as exc:
        logger.debug("[FAVORITE-BAND-SHADOW] emission failed: %s", exc)
        return False


def probe_stats() -> Dict[str, Any]:
    with _PROBE_CV:
        pending = len(_PROBE_HEAP)
    return {
        "pending_probes": pending,
        "thread_started": _PROBE_THREAD_STARTED,
        "dedupe_keys": len(_DEDUPER._seen),
    }


def reset_for_tests() -> None:
    global _PROBE_SEQ
    _DEDUPER.clear()
    with _PROBE_CV:
        _PROBE_HEAP.clear()
        _PROBE_SEQ = 0
        # Deliberately do not flip _PROBE_THREAD_STARTED back to False.  The
        # daemon thread is process-scoped; resetting the flag while it is
        # alive would spawn a duplicate consumer in a later test.
    with _PLAN_LOCK:
        _PLAN_EMITTED_PATHS.clear()
