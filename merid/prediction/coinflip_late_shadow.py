"""Frozen late-window moneyness-coinflip shadow cohort telemetry.

The lane is measurement-only: it never changes a trade decision.  Records are
written for first entries into pre-registered edge buckets so post-settlement
analysis can cluster market/side episodes rather than weighting repeated
evaluation frequency.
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

logger = get_logger("merid.prediction.coinflip_late_shadow")

PLAN_VERSION = "late_coinflip_shadow_v1_2026-12-23"
SCHEMA_VERSION = 1
UNIVERSE_ASSETS = frozenset(("BTC", "SOL", "DOGE"))
HARD_NET_EDGE_FLOOR_CENTS = 4.0
TTE_MAX_SECONDS = 300.0
CORE_PRICE_LO_CENTS = 50.0
CORE_PRICE_HI_CENTS = 65.0
DOGE_PRICE_LO_CENTS = 55.0
PERSISTENCE_HORIZONS_MS = (250, 500, 1000)

PROMOTION_BAR = {
    "effect_metric": "first_entry_hold_to_settlement_mean_cents_per_contract_after_realistic_entry_costs",
    "independence_unit": "first_entry_per_market_side_edge_bucket_clustered_by_market",
    "minimum_independent_market_side_clusters": 150,
    "minimum_distinct_utc_days": 5,
    "bootstrap": "cluster_by_market",
    "pass_condition": "cluster_bootstrap_95pct_lower_bound_positive_after_realistic_costs",
    "max_single_day_pnl_share": 0.60,
    "max_single_market_pnl_share": 0.25,
    "dominance_tests_apply_to_multi_asset_cohorts_only": True,
    "edge_inversion_fail_condition": "realized_mean_cents decreases monotonically as claimed_edge_bucket rises",
    "walkforward": "out-of-sample data after 2026-12-23 only; no post-hoc cohort edits",
}

_DEFAULT_PATH = os.path.join("logs", "coinflip_late_shadow.jsonl")
_EPSILON_CENTS = 1e-6


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _enabled() -> bool:
    return _env_bool("MERID_COINFLIP_LATE_SHADOW_ENABLED", True)


def _persistence_enabled() -> bool:
    return _env_bool("MERID_COINFLIP_LATE_SHADOW_PERSISTENCE_ENABLED", True)


def _path() -> str:
    return os.environ.get("MERID_COINFLIP_LATE_SHADOW_LOG", _DEFAULT_PATH)


def _writer():
    from utils.async_jsonl_writer import get_async_jsonl_writer

    return get_async_jsonl_writer(
        _path(),
        max_bytes=int(os.environ.get("MERID_COINFLIP_LATE_SHADOW_MAX_BYTES", str(100 * 1024 * 1024))),
        backup_count=int(os.environ.get("MERID_COINFLIP_LATE_SHADOW_BACKUPS", "3")),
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
                "type": "coinflip_late_shadow_plan",
                "schema_version": SCHEMA_VERSION,
                "plan_version": PLAN_VERSION,
                "event_ts_utc": datetime.now(timezone.utc).isoformat(),
                "universe_assets": sorted(UNIVERSE_ASSETS),
                "tte_max_seconds": TTE_MAX_SECONDS,
                "tte_buckets": ["lt180", "180_300"],
                "price_cohorts": ["core_50_65", "doge_55_65", "cheap_tail_lt50"],
                "edge_buckets": [
                    "1.0_2.0",
                    "2.0_3.0",
                    "3.0_4.0",
                    "4.0_4.5",
                    "4.5_5.0",
                    "5.0_6.0",
                    "gte6.0",
                ],
                "hard_net_edge_floor_cents": HARD_NET_EDGE_FLOOR_CENTS,
                "persistence_horizons_ms": list(PERSISTENCE_HORIZONS_MS),
                "persistence_semantics": "executable_same_or_better_side_ask_with_positive_touch_depth_at_horizon",
                "promotion_bar": PROMOTION_BAR,
            }
        )
    except Exception as exc:
        logger.debug("[COINFLIP-LATE-SHADOW] plan emission failed: %s", exc)


def edge_bucket(edge_cents: Optional[float]) -> Optional[str]:
    try:
        edge = float(edge_cents)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(edge) or edge < 1.0:
        return None
    if edge < 2.0:
        return "1.0_2.0"
    if edge < 3.0:
        return "2.0_3.0"
    if edge < 4.0:
        return "3.0_4.0"
    if edge < 4.5:
        return "4.0_4.5"
    if edge < 5.0:
        return "4.5_5.0"
    if edge < 6.0:
        return "5.0_6.0"
    return "gte6.0"


def tte_bucket(tte_seconds: Optional[float]) -> Optional[str]:
    try:
        tte = float(tte_seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(tte) or tte <= 0 or tte >= TTE_MAX_SECONDS:
        return None
    return "lt180" if tte < 180.0 else "180_300"


def price_cohorts(asset: str, price_cents: Optional[float]) -> List[str]:
    try:
        price = float(price_cents)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return []
    if not math.isfinite(price):
        return []
    cohorts: List[str] = []
    if CORE_PRICE_LO_CENTS <= price <= CORE_PRICE_HI_CENTS:
        cohorts.append("core_50_65")
    if (
        str(asset or "").upper() == "DOGE"
        and DOGE_PRICE_LO_CENTS <= price <= CORE_PRICE_HI_CENTS
    ):
        cohorts.append("doge_55_65")
    if price < CORE_PRICE_LO_CENTS:
        cohorts.append("cheap_tail_lt50")
    return cohorts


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


def _raw_coinflip_block(indicators: Dict[str, Any]) -> Optional[str]:
    direct = indicators.get("coinflip_block_raw")
    if direct:
        return str(direct)
    for key in (
        "yes_coinflip_block",
        "no_coinflip_block",
        "yes_coinflip_adequate_edge_exempt",
        "no_coinflip_adequate_edge_exempt",
        "yes_coinflip_exempt",
        "no_coinflip_exempt",
        "yes_coinflip_exempt_price_capped",
        "no_coinflip_exempt_price_capped",
        "yes_coinflip_canary_exempt",
        "no_coinflip_canary_exempt",
        "no_coinflip_cheap_exempt",
        "coinflip_settlement_lane_exempt",
    ):
        value = indicators.get(key)
        if value:
            return str(value)
    return None


def _coinflip_exemption(indicators: Dict[str, Any], side: str) -> Optional[str]:
    for key in (
        f"{side}_coinflip_adequate_edge_exempt",
        f"{side}_coinflip_exempt",
        f"{side}_coinflip_exempt_price_capped",
        f"{side}_coinflip_canary_exempt",
        f"{side}_coinflip_cheap_exempt",
        "coinflip_settlement_lane_exempt",
    ):
        value = indicators.get(key)
        if value:
            return key
    return None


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
        return max(1, int(os.environ.get("MERID_COINFLIP_LATE_SHADOW_MAX_PROBES", "512")))
    except (TypeError, ValueError):
        return 512


def _emit_persistence_result(probe: _PersistenceProbe) -> None:
    record = {
        "type": "coinflip_late_shadow_quote_persistence",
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
        logger.debug("[COINFLIP-LATE-SHADOW] persistence write failed: %s", exc)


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
            logger.debug("[COINFLIP-LATE-SHADOW] persistence probe failed: %s", exc)


def _ensure_persistence_thread() -> None:
    global _PROBE_THREAD_STARTED
    if _PROBE_THREAD_STARTED:
        return
    with _PROBE_CV:
        if not _PROBE_THREAD_STARTED:
            threading.Thread(
                target=_persistence_worker,
                name="coinflip-late-shadow-persistence",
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
        logger.debug("[COINFLIP-LATE-SHADOW] probe schedule failed: %s", exc)
        return None


def _candidate_id_from_decision(decision_id: str) -> str:
    text = str(decision_id or "")
    if ":" in text:
        return text.rsplit(":", 1)[0]
    return text


def maybe_log_from_decision(
    *,
    decision: Any,
    route: str,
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
    if not _enabled() or str(route or "") != "taker":
        return False
    try:
        indicators = dict(getattr(decision, "indicators", None) or {})
        raw_block = _raw_coinflip_block(indicators)
        if raw_block is None:
            return False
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
        edge_bucket_name = edge_bucket(net_edge_cents)
        if net_edge_cents is None or edge_bucket_name is None:
            return False

        price_cents = _float_or_none(getattr(breakdown, "executable_entry_price", None))
        price_cents = price_cents * 100.0 if price_cents is not None else None
        cohorts = price_cohorts(asset, price_cents)
        hard_edge_pass = bool(
            net_edge_cents is not None
            and net_edge_cents >= HARD_NET_EDGE_FLOOR_CENTS - 1e-9
        )
        promotion_eligible = bool(
            hard_edge_pass
            and price_cents is not None
            and 1.0 <= price_cents <= CORE_PRICE_HI_CENTS
            and tte < TTE_MAX_SECONDS
        )
        ticker = str(getattr(decision, "ticker", "") or "")
        decision_id = str(getattr(decision, "decision_id", "") or "")
        candidate_id = _candidate_id_from_decision(decision_id)
        episode_key = f"{ticker}|{side}"
        dedupe_key = f"{episode_key}|{edge_bucket_name}"
        if not _DEDUPER.claim(dedupe_key):
            return False

        _emit_plan_once()
        yes_ask_touch_depth = _float_or_none(getattr(market_state, "min_depth_no", None))
        no_ask_touch_depth = _float_or_none(getattr(market_state, "min_depth_yes", None))
        side_touch_depth = yes_ask_touch_depth if side == "yes" else no_ask_touch_depth
        side_visible_depth = yes_depth_visible_contracts if side == "yes" else no_depth_visible_contracts
        side_ask_input = yes_ask_cents if side == "yes" else no_ask_cents
        side_bid_input = yes_bid_cents if side == "yes" else no_bid_cents
        effective_edge = _float_or_none(indicators.get(f"{side}_epc_eff_edge_cents"))
        if effective_edge is None:
            effective_edge = net_edge_cents
        spot_fields = _spot_feed_fields(asset, _float_or_none(rti_age_ms))
        probe_id = None
        if promotion_eligible and price_cents is not None:
            probe_id = schedule_quote_persistence_probe(
                probe_id=f"cfp-{uuid.uuid4().hex[:16]}",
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

        no_trade_reason = getattr(decision, "no_trade_reason", None)
        selected_outcome = getattr(decision, "selected_outcome", None)
        spread = None
        if side_ask_input is not None and side_bid_input is not None:
            spread = float(side_ask_input) - float(side_bid_input)
        exemption_key = _coinflip_exemption(indicators, side)
        structural_block_values = {
            "coinflip": indicators.get(f"{side}_coinflip_block") or raw_block,
            "orbiter": indicators.get(f"{side}_orbiter_block"),
            "momentum_countertrend": indicators.get(f"{side}_momentum_block"),
            "spike_created": indicators.get(f"{side}_spike_pin_block"),
            "bookflow": indicators.get(f"{side}_bookflow_block"),
        }
        concurrent_structural_blocks = [
            name for name, value in structural_block_values.items() if value
        ]
        live_terminal_veto = bool(
            no_trade_reason and str(no_trade_reason).startswith("moneyness_coin_flip")
        )
        if live_terminal_veto:
            coinflip_resolution = "terminal_veto"
        elif exemption_key:
            coinflip_resolution = "exempted"
        elif selected_outcome == side:
            coinflip_resolution = "selected"
        elif no_trade_reason:
            coinflip_resolution = "blocked_by_other_reason"
        else:
            coinflip_resolution = "unresolved"
        record = {
            "type": "coinflip_late_shadow_eval",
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
            "dedupe_scope": "first_entry_per_market_side_edge_bucket_process_local",
            "asset": asset,
            "ticker": ticker,
            "route": route,
            "side": side,
            "decision_selected_outcome": selected_outcome,
            "decision_no_trade_reason": no_trade_reason,
            "live_coinflip_terminal_veto": live_terminal_veto,
            "coinflip_resolution": coinflip_resolution,
            "coinflip_block_raw": raw_block,
            "coinflip_block_effective": indicators.get(f"{side}_coinflip_block"),
            "coinflip_exemption_key": exemption_key,
            "orbiter_block": structural_block_values["orbiter"],
            "momentum_countertrend_block": structural_block_values["momentum_countertrend"],
            "spike_created_block": structural_block_values["spike_created"],
            "bookflow_block": structural_block_values["bookflow"],
            "concurrent_structural_blocks": concurrent_structural_blocks,
            "concurrent_structural_block_count": len(concurrent_structural_blocks),
            "coinflip_only_structural_block": concurrent_structural_blocks == ["coinflip"],
            "moneyness_dist_frac": _float_or_none(indicators.get("moneyness_dist_frac")),
            "moneyness_dist_bp": (
                _float_or_none(indicators.get("moneyness_dist_frac")) * 10000.0
                if _float_or_none(indicators.get("moneyness_dist_frac")) is not None
                else None
            ),
            "coinflip_spot_z": _float_or_none(indicators.get("coinflip_spot_z")),
            "z_score": _float_or_none(indicators.get("z_score")),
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
            "gross_edge_cents": (
                _float_or_none(getattr(breakdown, "gross_edge", None)) * 100.0
                if _float_or_none(getattr(breakdown, "gross_edge", None)) is not None
                else None
            ),
            "net_edge_cents": net_edge_cents,
            "effective_net_edge_cents": effective_edge,
            "edge_bucket": edge_bucket_name,
            "hard_net_edge_floor_cents": HARD_NET_EDGE_FLOOR_CENTS,
            "hard_net_edge_4c_pass": hard_edge_pass,
            "dynamic_required_edge_cents": _float_or_none(indicators.get(f"{side}_route_required_edge_cents")),
            "effective_required_edge_cents": _float_or_none(indicators.get(f"{side}_effective_required_edge_cents")),
            "effective_gate_edge_cents": _float_or_none(indicators.get(f"{side}_effective_gate_edge_cents")),
            "effective_edge_gate_passed": indicators.get(f"{side}_effective_edge_gate_passed"),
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
            "price_cohorts": cohorts,
            "promotion_eligible_pre_quote": promotion_eligible,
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
        logger.debug("[COINFLIP-LATE-SHADOW] emission failed: %s", exc)
        return False


def probe_stats() -> Dict[str, Any]:
    with _PROBE_CV:
        pending = len(_PROBE_HEAP)
    return {
        "pending_probes": pending,
        "thread_started": _PROBE_THREAD_STARTED,
        "dedupe_keys": len(_DEDUPER._seen),
    }
