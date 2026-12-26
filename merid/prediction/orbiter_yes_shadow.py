"""Frozen YES-side strike-orbiter relaxation shadow cohort telemetry.

The lane is measurement-only: it never changes a trade decision.  It exists
because the 2026-12-25/26 executable-taker veto audit found the orbiter veto
slightly protective overall (net -396.7c across n=172 first entries) but with
a large side asymmetry: YES-side first entries netted +483.1c (n=71, CI
-1.60..+14.20) while NO-side netted -879.8c.  That YES result is borderline,
was discovered on the same data, and assumes impossible immediate fills at
the logged ask.  It cannot be validated retrospectively — this shadow is the
forward, pre-registered, execution-aware measurement.

Primary question: if the orbiter guard were relaxed ONLY for YES-side taker
entries priced 50-79c whose other admission gates are clear, would the
resulting entries have been profitable after realistic entry costs, honest
decision-to-submit latency, and adverse-selection bounds?

Design notes frozen at registration (2026-12-26):

- Terminal-cascade ordering means a terminal ``strike_orbiter*`` rejection
  already proves the effective edge gate PASSED and every earlier cascade
  gate (deadzone/depth/tail/cost-basis/regime/trendside/conviction/throttle/
  countertrend/bookflow/coinflip/momentum/spike) was clear.  The estimand is
  therefore a clean orbiter-only relaxation: hidden orbiter rows behind
  earlier terminal reasons never count, matching the audit contract.
- ``strike_orbiter_unverified`` rows are excluded entirely: that is a
  fail-closed data-quality veto for deep final-minute favorites, not orbiter
  evidence, and relaxing it is a separate question.
- Latency honesty comes from the production router contract, not wishful
  thinking: the order pipeline documents ~2-4s decision-to-submit latency,
  economics revalidation beyond 1500ms, and a 2c entry chase cap
  (MERID_ENTRY_MAX_CHASE_CENTS=2 in production).  Quote-persistence probes
  therefore span 250/500/1000/1500/2000/3500ms, with 2000ms as the
  pre-registered primary horizon (lower end of the typical latency band) and
  3500ms as the stress horizon.
- Two bounding execution estimands are pre-registered.  STRICT: fill at the
  original ask only if the same-side ask is same-or-better with positive
  touch depth at the horizon, otherwise zero (missed fill) — this ignores
  adverse fills and is the optimistic-realistic bound.  CHASE: fill at the
  horizon ask (capped at initial+2c, never credited for improvement) when
  depth is available, otherwise zero — this assumes every adverse move
  within the chase cap fills and is the pessimistic bound.  Router
  revalidation rejects some adverse-decayed orders in reality, so truth lies
  between the two.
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

logger = get_logger("merid.prediction.orbiter_yes_shadow")

PLAN_VERSION = "orbiter_yes_shadow_v1_2026-12-26"
PLAN_VERSION_V2 = "orbiter_yes_shadow_v2_2026-12-26"
SCHEMA_VERSION = 1
UNIVERSE_ASSETS = frozenset(("BTC", "ETH", "SOL", "XRP", "DOGE"))
SIDE = "yes"
# Broad emission domain: any YES-side terminal orbiter row at >=50c (the
# orbiter guard cannot fire below 50c by construction).  The primary band is
# the pre-registered forward validation of the retrospectively discovered
# 50-79c YES concentration.
BROAD_PRICE_LO_CENTS = 50.0
BROAD_PRICE_HI_CENTS = 100.0  # exclusive
PRIMARY_PRICE_LO_CENTS = 50.0
PRIMARY_PRICE_HI_CENTS = 80.0  # exclusive — forward test of the 50-79c band
# v2 amendment (pre-registered 2026-12-26 before any v2-cohort analysis):
# the first ~18h of v1 forward rows landed overwhelmingly at 90c+ (17 rows
# 91-93.7c, 5 rows 98.5-99.5c, 6 rows pinned exactly at the 79c v1 boundary,
# 1 knife-edge row at 51c) rather than inside the retrospectively discovered
# 50-79c primary band.  That migration is itself regime evidence: in the
# post-Christmas vol collapse, orbiter-terminal YES rows concentrate in the
# deep-favorite zone.  v2 adds a parallel measurement cohort for the
# deep-favorite domain WITHOUT altering the frozen v1 cohorts, and extends
# quote-persistence probes to every emitted row (raw screens included),
# because the execution-feasibility question the latency literature raises
# applies to the whole diagnostic screen, not only otherwise-admissible
# rows.  Rows emitted before this amendment deployed are excluded from v2
# analysis by the analyzer's plan-version gate.
DEEPFAV_PRICE_LO_CENTS = 88.0
DEEPFAV_PRICE_HI_CENTS = 100.0  # exclusive
PERSISTENCE_HORIZONS_MS = (250, 500, 1000, 1500, 2000, 3500)
PRIMARY_HORIZON_MS = 2000
STRESS_HORIZON_MS = 3500
# Production .env sets MERID_ENTRY_MAX_CHASE_CENTS=2.  Frozen into the plan
# so the analyzer does not silently follow a future config change.
CHASE_CAP_CENTS = 2.0

PROMOTION_BAR = {
    "effect_metric": (
        "first_otherwise_admissible_terminal_orbiter_yes_entry_"
        "hold_to_settlement_mean_cents_per_contract_after_realistic_entry_costs"
    ),
    "independence_unit": "first_otherwise_admissible_entry_per_market_side_clustered_by_market",
    "minimum_independent_market_side_clusters": 150,
    "minimum_distinct_utc_days": 5,
    "bootstrap": "cluster_by_market_rows_weighted_within_cluster",
    "primary_endpoint": (
        "strict_persistence_execution_adjusted_mean_cf_at_2000ms_"
        "cluster_bootstrap_95pct_lower_bound_positive; "
        "nonpersistent_or_missing_probes_score_zero_in_denominator"
    ),
    "adverse_selection_robustness_gate": (
        "chase_fill_pessimistic_mean_cf_at_2000ms_positive_point_estimate"
    ),
    "latency_stress_gate": (
        "strict_persistence_mean_cf_at_3500ms_positive_point_estimate"
    ),
    "raw_screen_arm": "terminal_orbiter_yes_before_hidden_gate_filters_diagnostic_only",
    "optimistic_upper_bound_arm": "immediate_fill_at_original_ask_no_latency_diagnostic_only",
    "missing_quote_probes_count_as_nonpersistent_zero": True,
    "max_single_day_pnl_share": 0.60,
    "max_single_market_pnl_share": 0.25,
    "concentration_share_semantics": "positive_day_or_market_net_contribution_divided_by_positive_total_net_pnl; losing_episodes_inflate_shares",
    "preimplementation_review_required": (
        "stratify exact-vs-near orbiter family, price sub-bands, tte buckets, "
        "and asset mix; review downstream portfolio/router/risk-allocator "
        "attrition before any live orbiter change; no post-hoc cohort edits"
    ),
    "walkforward": "out-of-sample data after 2026-12-26 only; no post-hoc cohort edits",
    "failure_conditions": [
        "strict primary ci_lo <= 0 after minimum sample accrual",
        "chase pessimistic mean <= 0 at primary horizon",
        "strict mean <= 0 at 3500ms stress horizon",
        "single day or market concentration breach",
    ],
}

# v2 deep-favorite cohort promotion bar.  Everything inherited from v1 plus
# the tail-honesty gate the 90c+ price domain demands: at 90c+ entries the
# win/loss asymmetry (win ~5-9c, lose ~90c+) means a zero-loss sample is
# statistically consistent with zero or negative edge — under the
# market-accurate null, 19/19 wins occurs with probability ~25%.  A plain
# row-resampled bootstrap cannot express that tail when no loss has been
# observed yet, so v2 adds a frozen Clopper-Pearson worst-case gate: compute
# the one-sided 95% upper confidence bound on the true loss rate from the
# observed win/loss counts, then require the implied worst-case mean cf
# (wins paying the observed mean win, losses costing the observed mean loss)
# to remain positive.  With zero losses the bound is exact and
# sample-driven, so promotion remains possible but only after enough
# independent zero-loss rows accrue to pin the tail.
PROMOTION_BAR_V2 = dict(
    PROMOTION_BAR,
    plan_version=PLAN_VERSION_V2,
    cohort_price_domain_cents=[DEEPFAV_PRICE_LO_CENTS, DEEPFAV_PRICE_HI_CENTS],
    cohort_description=(
        "YES-side terminal orbiter rows priced 88-99c; parallel measurement "
        "cohort added 2026-12-26 after v1 forward rows migrated deep-favorite; "
        "v1 50-79c cohort continues frozen and unchanged"
    ),
    tail_honesty_gate=(
        "clopper_pearson_one_sided_95pct_upper_bound_on_loss_rate; "
        "worst_case_mean_cf_at_that_bound_must_be_positive_using_observed_"
        "mean_win_and_mean_loss_magnitudes; applied to the strict primary "
        "execution-adjusted cohort"
    ),
    probe_coverage_note=(
        "v2 amendment extends quote-persistence probes to every emitted row "
        "(raw screens included); rows emitted before v2 deployed carry no "
        "probe coverage and are excluded from v2 analysis regardless"
    ),
)

_DEFAULT_PATH = os.path.join("logs", "orbiter_yes_shadow.jsonl")
_EPSILON_CENTS = 1e-6


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _enabled() -> bool:
    return _env_bool("MERID_ORBITER_YES_SHADOW_ENABLED", True)


def _persistence_enabled() -> bool:
    return _env_bool("MERID_ORBITER_YES_SHADOW_PERSISTENCE_ENABLED", True)


def _path() -> str:
    return os.environ.get("MERID_ORBITER_YES_SHADOW_LOG", _DEFAULT_PATH)


def _writer():
    from utils.async_jsonl_writer import get_async_jsonl_writer

    return get_async_jsonl_writer(
        _path(),
        max_bytes=int(os.environ.get("MERID_ORBITER_YES_SHADOW_MAX_BYTES", str(100 * 1024 * 1024))),
        backup_count=int(os.environ.get("MERID_ORBITER_YES_SHADOW_BACKUPS", "3")),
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
                "type": "orbiter_yes_shadow_plan",
                "schema_version": SCHEMA_VERSION,
                "plan_version": PLAN_VERSION,
                "event_ts_utc": datetime.now(timezone.utc).isoformat(),
                "universe_assets": sorted(UNIVERSE_ASSETS),
                "side": SIDE,
                "route": "taker",
                "entry_price_basis": "ask",
                "broad_price_domain_cents": [BROAD_PRICE_LO_CENTS, BROAD_PRICE_HI_CENTS],
                "primary_price_domain_cents": [PRIMARY_PRICE_LO_CENTS, PRIMARY_PRICE_HI_CENTS],
                "price_domain_semantics": "inclusive_lower_exclusive_upper",
                "tte_domain": "unrestricted; stratified diagnostically",
                "net_edge_domain": "positive_conservative_net_edge",
                "orbiter_family_domain": [
                    "strike_orbiter(exact_crossings)",
                    "strike_orbiter_near(near_strike_residence)",
                ],
                "orbiter_unverified_excluded": (
                    "strike_orbiter_unverified is a fail-closed data-quality veto "
                    "for deep final-minute favorites, not orbiter evidence; excluded "
                    "from emission entirely"
                ),
                "terminal_cascade_note": (
                    "a terminal strike_orbiter rejection already proves the effective "
                    "edge gate passed and all earlier cascade gates cleared; hidden "
                    "orbiter rows behind earlier terminal reasons never count"
                ),
                "edge_gate_requirement": (
                    "satisfied by cascade construction for terminal rows; "
                    "yes_effective_edge_gate_passed/gate_ev/bound recorded for verification"
                ),
                "persistence_horizons_ms": list(PERSISTENCE_HORIZONS_MS),
                "primary_horizon_ms": PRIMARY_HORIZON_MS,
                "stress_horizon_ms": STRESS_HORIZON_MS,
                "horizon_justification": (
                    "production router documents ~2-4s decision-to-submit pipeline "
                    "latency, economics revalidation beyond 1500ms; 2000ms is the "
                    "lower end of the typical band, 3500ms stresses the aged tail"
                ),
                "chase_cap_cents": CHASE_CAP_CENTS,
                "execution_estimands": {
                    "strict": (
                        "fill at original ask iff same-side ask same-or-better with "
                        "positive touch depth at horizon, else zero; no credit for "
                        "improvement; optimistic-realistic bound"
                    ),
                    "chase": (
                        "fill at horizon ask capped at initial+chase_cap when depth "
                        "available, never credited for improvement, else zero; "
                        "pessimistic adverse-selection bound"
                    ),
                    "optimistic_upper": (
                        "immediate fill at original ask for all rows; continuity "
                        "with the retrospective audit; diagnostic only"
                    ),
                },
                "persistence_semantics": "executable_same_or_better_side_ask_with_positive_touch_depth_at_horizon",
                "emission_unit": "arm_specific_first_terminal_or_admissible_entry_per_market_side_process_local",
                "analysis_arms": {
                    "raw_screen": "first terminal orbiter YES row per market+side in the broad 50-99c domain before hidden structural/evidence filters; diagnostic continuity with the retrospective audit",
                    "otherwise_admissible": "first terminal orbiter YES row per market+side in the primary 50-79c band with economics PASS, evidence_ok, no hard safety block, no concurrent non-orbiter measured structural block, and visible/touch depth >= 1 contract",
                    "execution_adjusted": "otherwise-admissible rows scored under the strict/chase execution estimands at the pre-registered horizons",
                },
                "promotion_bar": PROMOTION_BAR,
            }
        )
        _writer().append(
            {
                "type": "orbiter_yes_shadow_plan_v2",
                "schema_version": SCHEMA_VERSION,
                "plan_version": PLAN_VERSION_V2,
                "event_ts_utc": datetime.now(timezone.utc).isoformat(),
                "amendment": (
                    "deep-favorite cohort added after v1 forward rows migrated "
                    "to 90c+ in the post-Christmas low-vol regime; pre-registered "
                    "before any v2-cohort analysis; v1 cohorts unchanged"
                ),
                "universe_assets": sorted(UNIVERSE_ASSETS),
                "side": SIDE,
                "route": "taker",
                "entry_price_basis": "ask",
                "deepfav_price_domain_cents": [DEEPFAV_PRICE_LO_CENTS, DEEPFAV_PRICE_HI_CENTS],
                "price_domain_semantics": "inclusive_lower_exclusive_upper",
                "deepfav_raw_arm": (
                    "first terminal orbiter YES row per market+side priced "
                    "88-99c, diagnostic continuity arm, probes attached"
                ),
                "deepfav_primary_arm": (
                    "first otherwise-admissible terminal orbiter YES row per "
                    "market+side priced 88-99c: economics PASS, evidence_ok, "
                    "no hard safety block, no concurrent non-orbiter measured "
                    "structural block, depth >= 1 contract; strict/chase "
                    "execution estimands at the frozen horizons apply"
                ),
                "probe_coverage_change": (
                    "from v2 deployment onward, quote-persistence probes attach "
                    "to every emitted row (all arms, both price bands); the "
                    "execution-feasibility question applies to the whole "
                    "diagnostic screen"
                ),
                "asymmetric_payoff_warning": (
                    "at 90c+ entries wins pay ~5-9c and losses cost ~90c; "
                    "zero-loss small samples are statistically consistent with "
                    "zero or negative edge (under market-accurate null 19/19 "
                    "wins has probability ~25%); the Clopper-Pearson tail gate "
                    "is a hard promotion requirement, not a diagnostic"
                ),
                "promotion_bar": PROMOTION_BAR_V2,
            }
        )
    except Exception as exc:
        logger.debug("[ORBITER-YES-SHADOW] plan emission failed: %s", exc)


def orbiter_family(block_reason: Any) -> Optional[str]:
    """Classify an orbiter block string; None when not an exact/near block."""
    text = str(block_reason or "")
    if text.startswith("strike_orbiter_near("):
        return "near"
    if text.startswith("strike_orbiter("):
        return "exact"
    return None


def tte_bucket(tte_seconds: Optional[float]) -> Optional[str]:
    try:
        tte = float(tte_seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(tte) or tte < 0.0:
        return None
    if tte < 60.0:
        return "0_60"
    if tte < 300.0:
        return "60_300"
    if tte < 600.0:
        return "300_600"
    return "600_900"


def price_bucket(price_cents: Optional[float]) -> Optional[str]:
    try:
        price = float(price_cents)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price < BROAD_PRICE_LO_CENTS or price >= BROAD_PRICE_HI_CENTS:
        return None
    if price < 65.0:
        return "50_65"
    if price < 80.0:
        return "65_80"
    if price < 90.0:
        return "80_90"
    return "90_100"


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
    if edge < 2.0:
        return "1.0_2.0"
    return "gte2.0"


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
    within_chase_cap = bool(
        current_ask is not None
        and float(current_ask) <= initial + CHASE_CAP_CENTS + _EPSILON_CENTS
    )
    chase_executable = bool(
        current_ask is not None
        and within_chase_cap
        and depth_available
    )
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
        "within_chase_cap": within_chase_cap,
        "chase_cap_cents": CHASE_CAP_CENTS,
        "chase_executable": chase_executable,
        # Conservative chase accounting: improvement is never credited (fill
        # priced at the original ask when the book improved), while adverse
        # moves within the cap are charged in full at the horizon ask.
        "chase_fill_price_cents": (
            round(max(initial, float(current_ask)), 6)
            if chase_executable
            else None
        ),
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
        return max(1, int(os.environ.get("MERID_ORBITER_YES_SHADOW_MAX_PROBES", "512")))
    except (TypeError, ValueError):
        return 512


def _emit_persistence_result(probe: _PersistenceProbe) -> None:
    record = {
        "type": "orbiter_yes_shadow_quote_persistence",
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
        "chase_cap_cents": CHASE_CAP_CENTS,
        "horizons": probe.results,
    }
    for horizon in PERSISTENCE_HORIZONS_MS:
        sample = probe.results.get(str(horizon)) or {}
        record[f"quote_persistent_{horizon}ms"] = bool(sample.get("executable_same_or_better"))
        record[f"quote_same_price_{horizon}ms"] = bool(sample.get("same_price"))
        record[f"quote_depth_available_{horizon}ms"] = bool(sample.get("depth_available"))
        record[f"chase_executable_{horizon}ms"] = bool(sample.get("chase_executable"))
    try:
        _writer().append(record)
    except Exception as exc:
        logger.debug("[ORBITER-YES-SHADOW] persistence write failed: %s", exc)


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
            logger.debug("[ORBITER-YES-SHADOW] persistence probe failed: %s", exc)


def _ensure_persistence_thread() -> None:
    global _PROBE_THREAD_STARTED
    if _PROBE_THREAD_STARTED:
        return
    with _PROBE_CV:
        if not _PROBE_THREAD_STARTED:
            threading.Thread(
                target=_persistence_worker,
                name="orbiter-yes-shadow-persistence",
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
        logger.debug("[ORBITER-YES-SHADOW] probe schedule failed: %s", exc)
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
        side = str(getattr(decision, "best_side", None) or getattr(decision, "selected_outcome", "") or "").lower()
        if side != SIDE:
            return False
        # The estimand is a clean orbiter-only relaxation: the orbiter guard
        # must be the terminal binding gate.  Rows where orbiter hides behind
        # an earlier terminal reason (edge/throttle/regime/...) would not be
        # admitted by relaxing orbiter alone and never count — matching the
        # retrospective audit contract.
        no_trade_reason = str(getattr(decision, "no_trade_reason", None) or "")
        terminal_orbiter_family = orbiter_family(no_trade_reason)
        if terminal_orbiter_family is None:
            return False
        indicator_family = orbiter_family(indicators.get("yes_orbiter_block"))
        if indicator_family is None:
            # Terminal string is authoritative but the per-side indicator is
            # the binding-site measurement; disagreeing rows are ambiguous
            # and not part of the frozen estimand.
            return False

        tte = _float_or_none(getattr(decision, "seconds_to_expiry", None))
        breakdown = getattr(decision, "yes_edge_breakdown", None)
        if breakdown is None or tte is None:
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
            or edge_bucket_name is None
        ):
            return False

        primary_price_band = bool(
            PRIMARY_PRICE_LO_CENTS <= price_cents < PRIMARY_PRICE_HI_CENTS
        )

        route_required_edge_cents = _float_or_none(indicators.get("yes_route_required_edge_cents"))
        effective_required_edge_cents = _float_or_none(indicators.get("yes_effective_required_edge_cents"))
        effective_gate_edge_cents = _float_or_none(indicators.get("yes_effective_gate_edge_cents"))
        gate_ev_cents = _float_or_none(indicators.get("yes_gate_ev_cents"))
        effective_edge_gate_passed = indicators.get("yes_effective_edge_gate_passed")
        effective_edge_gate_passed = (
            bool(effective_edge_gate_passed) if effective_edge_gate_passed is not None else None
        )

        selected_outcome = getattr(decision, "selected_outcome", None)
        ticker = str(getattr(decision, "ticker", "") or "")
        decision_id = str(getattr(decision, "decision_id", "") or "")
        candidate_id = _candidate_id_from_decision(decision_id)
        episode_key = f"{ticker}|{side}"
        dedupe_key = episode_key
        yes_ask_touch_depth = _float_or_none(getattr(market_state, "min_depth_no", None))
        side_touch_depth = yes_ask_touch_depth
        side_visible_depth = yes_depth_visible_contracts
        side_ask_input = yes_ask_cents
        side_bid_input = yes_bid_cents

        side_verdicts = indicators.get("side_verdicts") or {}
        side_verdict = side_verdicts.get(side) or {}
        admission_verdict = side_verdict.get("admission_verdict") or indicators.get("yes_admission_verdict")
        economics_verdict = side_verdict.get("economics_verdict") or indicators.get("yes_economics_verdict")
        evidence_verdict = side_verdict.get("evidence_verdict") or indicators.get("yes_evidence_verdict")
        exploration_verdict = side_verdict.get("exploration_verdict") or indicators.get("yes_exploration_verdict")
        evidence_ok = bool(indicators.get("yes_evidence_ok"))
        hard_safety_block = bool(
            admission_verdict == "HARD_SAFETY_BLOCK"
            or evidence_verdict == "HARD_BLOCK"
            or indicators.get("yes_legacy_risk_hard_block")
        )
        structural_block_values = _structural_blocks(indicators, side)
        # Orbiter itself is the veto under measurement — the concurrent-block
        # exclusion covers every OTHER measured structural gate.  Gates that
        # precede orbiter in the terminal cascade are already proven clear by
        # the terminal reason, but blocks that follow it (lotto/late/
        # price_cap/lane-terminal) can co-fire and are visible here.
        concurrent_non_orbiter_blocks = [
            name
            for name, value in structural_block_values.items()
            if value and name != "orbiter"
        ]
        depth_ok = bool(
            (_float_or_none(side_visible_depth) or 0.0) >= 1.0
            or (_float_or_none(side_touch_depth) or 0.0) >= 1.0
        )
        selected_live = bool(selected_outcome == side)
        # Gate profile shared by both price cohorts; the price band is applied
        # per-cohort so deepfav rows are not excluded by the frozen v1 band.
        gates_clear = bool(
            not selected_live
            and economics_verdict == "PASS"
            and evidence_ok
            and not hard_safety_block
            and not concurrent_non_orbiter_blocks
            and depth_ok
        )
        deepfav_in_band = bool(
            DEEPFAV_PRICE_LO_CENTS <= price_cents < DEEPFAV_PRICE_HI_CENTS
        )
        otherwise_admissible = bool(primary_price_band and gates_clear)
        deepfav_otherwise_admissible = bool(deepfav_in_band and gates_clear)

        # Separate episode clocks, same pattern as the favorite-band shadow:
        # the raw terminal screen is diagnostic continuity with the audit,
        # while the primary clock waits for the first row a relaxed-orbiter
        # live system could actually have entered.  v2 adds parallel deep-
        # favorite episode clocks for the 88-99c cohort; v1 clocks unchanged.
        deepfav_price_band = deepfav_in_band
        raw_dedupe_key = f"{episode_key}|raw_terminal"
        primary_dedupe_key = f"{episode_key}|primary_admissible"
        deepfav_raw_dedupe_key = f"{episode_key}|deepfav_raw_terminal"
        deepfav_primary_dedupe_key = f"{episode_key}|deepfav_primary_admissible"
        raw_episode_member = _DEDUPER.claim(raw_dedupe_key)
        primary_episode_member = bool(
            otherwise_admissible and _DEDUPER.claim(primary_dedupe_key)
        )
        deepfav_raw_episode_member = bool(
            deepfav_price_band and _DEDUPER.claim(deepfav_raw_dedupe_key)
        )
        deepfav_primary_episode_member = bool(
            deepfav_otherwise_admissible
            and _DEDUPER.claim(deepfav_primary_dedupe_key)
        )
        if not (
            raw_episode_member
            or primary_episode_member
            or deepfav_raw_episode_member
            or deepfav_primary_episode_member
        ):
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
        else:
            shadow_resolution = "terminal_orbiter"

        # v2 amendment: probes attach to every emitted row regardless of arm.
        # The execution-feasibility measurement is a property of the market at
        # emission time, not of admissibility — raw-screen rows are exactly
        # where the latency/adverse-selection question bites hardest.
        probe_id = schedule_quote_persistence_probe(
            probe_id=f"orbp-{uuid.uuid4().hex[:16]}",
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
        spot_fields = _spot_feed_fields(asset, _float_or_none(rti_age_ms))
        record = {
            "type": "orbiter_yes_shadow_eval",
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
            "terminal_orbiter": True,
            "orbiter_family": terminal_orbiter_family,
            "orbiter_family_agrees": terminal_orbiter_family == indicator_family,
            "orbiter_block_string": indicators.get("yes_orbiter_block"),
            "primary_price_band": primary_price_band,
            "otherwise_admissible_pre_quote": otherwise_admissible,
            "raw_screen_member": raw_episode_member,
            "deepfav_price_band": deepfav_price_band,
            "deepfav_otherwise_admissible_pre_quote": deepfav_otherwise_admissible,
            "deepfav_raw_episode_member": deepfav_raw_episode_member,
            "deepfav_primary_episode_member": deepfav_primary_episode_member,
            "deepfav_raw_dedupe_key": deepfav_raw_dedupe_key,
            "deepfav_primary_dedupe_key": deepfav_primary_dedupe_key,
            "plan_version_v2": PLAN_VERSION_V2,
            "economics_verdict": economics_verdict,
            "evidence_verdict": evidence_verdict,
            "exploration_verdict": exploration_verdict,
            "admission_verdict": admission_verdict,
            "evidence_ok": evidence_ok,
            "hard_safety_block": hard_safety_block,
            "structural_blocks": structural_block_values,
            "concurrent_non_orbiter_blocks": concurrent_non_orbiter_blocks,
            "concurrent_non_orbiter_block_count": len(concurrent_non_orbiter_blocks),
            "depth_ok": depth_ok,
            "moneyness_dist_frac": _float_or_none(indicators.get("moneyness_dist_frac")),
            "moneyness_dist_bp": (
                _float_or_none(indicators.get("moneyness_dist_frac")) * 10000.0
                if _float_or_none(indicators.get("moneyness_dist_frac")) is not None
                else None
            ),
            "z_score": _float_or_none(indicators.get("z_score")),
            "market_lean_cents": market_lean_cents,
            "spot_price": _float_or_none(indicators.get("bachelier_spot")),
            "strike_price": _float_or_none(indicators.get("strike")),
            "spot_strike_dist_bp": (
                abs(
                    (_float_or_none(indicators.get("bachelier_spot")) or 0.0)
                    - (_float_or_none(indicators.get("strike")) or 0.0)
                )
                / (_float_or_none(indicators.get("strike")) or 1.0)
                * 10000.0
                if _float_or_none(indicators.get("bachelier_spot")) is not None
                and _float_or_none(indicators.get("strike")) not in (None, 0.0)
                else None
            ),
            "seconds_to_expiry": tte,
            "tte_bucket": tte_bucket(tte),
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
            "route_required_edge_cents": route_required_edge_cents,
            "effective_required_edge_cents": effective_required_edge_cents,
            "effective_gate_edge_cents": effective_gate_edge_cents,
            "gate_ev_cents": gate_ev_cents,
            "effective_edge_gate_passed": effective_edge_gate_passed,
            "edge_ev_surplus_cents": (
                round(gate_ev_cents - effective_gate_edge_cents, 6)
                if gate_ev_cents is not None and effective_gate_edge_cents is not None
                else None
            ),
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
        logger.debug("[ORBITER-YES-SHADOW] emission failed: %s", exc)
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
