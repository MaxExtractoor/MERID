#!/usr/bin/env python
"""Analyze the frozen favorite-band threshold-relaxation shadow cohort.

The shadow lane is measurement-only.  This report joins first-domain-entry
telemetry to settlement outcomes and quote-persistence probes, then evaluates
only the analysis arms pre-registered in ``favorite_band_shadow.py``.  It is
intentionally conservative about missing persistence probes and restart-time
dedupe duplicates.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

EDGE_BUCKET_ORDER = ("0.0_0.5", "0.5_1.0", "1.0_1.5", "gte1.5")
PLAN_VERSION = "favorite_band_threshold_shadow_v1_2026-12-25"


def _f(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None:
            return default
        out = float(value)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def _event_ts(row: dict[str, Any]) -> float:
    raw = row.get("event_ts_utc")
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    return _f(row.get("created_wall_ts"), 0.0) or 0.0


def utc_day(row: dict[str, Any]) -> str:
    return datetime.fromtimestamp(_event_ts(row), tz=timezone.utc).date().isoformat()


def load_jsonl(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with open(path, "rb") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def load_outcomes(path: str) -> dict[str, int]:
    outcomes: dict[str, int] = {}
    for row in load_jsonl(path):
        ticker = row.get("ticker")
        resolved = row.get("resolved_yes")
        if ticker and resolved in (0, 1):
            outcomes[str(ticker)] = int(resolved)
    return outcomes


def load_shadow_inputs(shadow_path: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    evals: list[dict[str, Any]] = []
    probes: dict[str, dict[str, Any]] = {}
    for row in load_jsonl(shadow_path):
        row_type = row.get("type")
        if row_type == "favorite_band_threshold_shadow_eval":
            evals.append(row)
        elif row_type == "favorite_band_threshold_shadow_quote_persistence":
            decision_id = row.get("decision_id")
            if decision_id:
                probes[str(decision_id)] = row
    return evals, probes


def prepare_rows(
    eval_rows: Iterable[dict[str, Any]],
    probes: dict[str, dict[str, Any]],
    outcomes: dict[str, int],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Join evals to outcomes/probes.

    Runtime dedupe is process-local and arm-specific.  Arm-level restart
    deduplication is applied in ``build_report`` because a raw diagnostic
    episode and an executable primary episode can legitimately be separate
    rows for the same market+side.
    """
    skipped = defaultdict(int)
    candidates: list[dict[str, Any]] = []
    for raw in eval_rows:
        ticker = str(raw.get("ticker") or "")
        side = str(raw.get("side") or "").lower()
        resolved = outcomes.get(ticker)
        if not ticker or side not in ("yes", "no"):
            skipped["bad_identity"] += 1
            continue
        if (
            raw.get("schema_version") != 1
            or raw.get("plan_version") != PLAN_VERSION
            or str(raw.get("route") or "") != "taker"
            or str(raw.get("entry_price_basis") or "") != "ask"
        ):
            skipped["noncompliant_measurement_schema"] += 1
            continue
        if (
            _f(raw.get("effective_gate_edge_cents")) is None
            or _f(raw.get("gate_ev_cents")) is None
        ):
            skipped["missing_effective_gate_fields"] += 1
            continue
        if resolved is None:
            skipped["unsettled"] += 1
            continue
        price = _f(raw.get("held_price_cents"))
        entry_fee = _f(raw.get("entry_fee_cents"))
        if price is None or entry_fee is None or not (1.0 <= price <= 99.0):
            skipped["missing_cost_basis"] += 1
            continue
        won = (side == "yes") == bool(resolved)
        probe = probes.get(str(raw.get("decision_id") or ""))
        row = dict(raw)
        row.update(
            ts=_event_ts(raw),
            utc_day=utc_day(raw),
            resolved_yes=int(resolved),
            won=won,
            cf_c=(100.0 if won else 0.0) - price - float(entry_fee),
            probe_seen=probe is not None,
            quote_persistent_250ms=(probe or {}).get("quote_persistent_250ms"),
            quote_persistent_500ms=(probe or {}).get("quote_persistent_500ms"),
            quote_persistent_1000ms=(probe or {}).get("quote_persistent_1000ms"),
        )
        candidates.append(row)

    rows = sorted(candidates, key=lambda item: (item.get("ts") or 0.0, str(item.get("decision_id") or "")))
    return rows, dict(skipped)


def first_per_episode(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministically keep the first emitted row per market+side."""
    first: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda item: (item.get("ts") or 0.0, str(item.get("decision_id") or ""))):
        key = str(row.get("episode_key") or f"{row.get('ticker')}|{row.get('side')}")
        if key not in first:
            first[key] = row
    return sorted(first.values(), key=lambda item: (item.get("ts") or 0.0, str(item.get("decision_id") or "")))


def summarize(rows: list[dict[str, Any]], bootstrap_iters: int = 5000) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    cfs = [float(row["cf_c"]) for row in rows]
    wins = sum(1 for row in rows if row.get("won"))
    by_market: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        by_market[str(row.get("ticker"))].append(float(row["cf_c"]))
    market_means = [statistics.mean(vals) for vals in by_market.values()]
    out: dict[str, Any] = {
        "n": len(rows),
        "markets": len(market_means),
        "distinct_utc_days": len({row.get("utc_day") for row in rows}),
        "winrate": round(wins / len(rows), 4),
        "mean_cf_c": round(statistics.mean(cfs), 3),
        "median_cf_c": round(statistics.median(cfs), 3),
        "total_cf_c": round(sum(cfs), 1),
        "mean_price_c": round(statistics.mean(float(row.get("held_price_cents") or 0.0) for row in rows), 2),
        "mean_net_edge_c": round(statistics.mean(float(row.get("net_edge_cents") or 0.0) for row in rows), 3),
        "mean_gross_edge_c": round(statistics.mean(float(row.get("gross_edge_cents") or 0.0) for row in rows), 3),
        "mean_required_edge_c": round(statistics.mean(float(row.get("required_edge_cents") or 0.0) for row in rows), 3),
        "probe_coverage": round(sum(1 for row in rows if row.get("probe_seen")) / len(rows), 4),
        "quote_persistent_500ms_fraction": round(
            sum(1 for row in rows if row.get("quote_persistent_500ms") is True) / len(rows), 4
        ),
    }
    if len(market_means) >= 4:
        n = len(market_means)
        try:
            import numpy as np

            arr = np.asarray(market_means, dtype=float)
            rng = np.random.default_rng(42)
            idx = rng.integers(0, n, size=(bootstrap_iters, n))
            boot = arr[idx].mean(axis=1)
            boot.sort()
            means = boot.tolist()
        except Exception:
            rng = random.Random(42)
            means = []
            for _ in range(bootstrap_iters):
                means.append(sum(market_means[rng.randrange(n)] for _ in range(n)) / n)
            means.sort()
        out.update(
            ci_lo=round(means[int(0.025 * bootstrap_iters)], 2),
            ci_hi=round(means[int(0.975 * bootstrap_iters)], 2),
            p_cf_le_0=round(sum(1 for x in means if x <= 0.0) / bootstrap_iters, 4),
        )
    return out


def group_summary(rows: Iterable[dict[str, Any]], keyfn) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(keyfn(row))].append(row)
    return {key: summarize(grouped[key], bootstrap_iters=1000) for key in sorted(grouped)}


def concentration_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = sum(float(row["cf_c"]) for row in rows)
    if total <= 0.0 or not rows:
        return {
            "total_cf_c": round(total, 1),
            "max_single_day_positive_contribution_share": None,
            "max_single_market_positive_contribution_share": None,
            "concentration_pass": False,
        }
    day_net: dict[str, float] = defaultdict(float)
    market_net: dict[str, float] = defaultdict(float)
    for row in rows:
        day_net[str(row.get("utc_day"))] += float(row["cf_c"])
        market_net[str(row.get("ticker"))] += float(row["cf_c"])
    # Positive-contribution semantics are deliberately conservative: losing
    # days/markets reduce total net PnL and therefore inflate the winning
    # share instead of being allowed to cancel concentration away.
    max_day_share = max((max(v, 0.0) / total for v in day_net.values()), default=0.0)
    max_market_share = max((max(v, 0.0) / total for v in market_net.values()), default=0.0)
    return {
        "total_cf_c": round(total, 1),
        "max_single_day_positive_contribution_share": round(max_day_share, 4),
        "max_single_market_positive_contribution_share": round(max_market_share, 4),
        "concentration_pass": bool(max_day_share <= 0.60 and max_market_share <= 0.25),
    }


def edge_inversion(rows: list[dict[str, Any]], min_bucket_n: int = 10) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(row.get("edge_bucket"))].append(row)
    means: dict[str, float] = {}
    ns: dict[str, int] = {}
    for bucket in EDGE_BUCKET_ORDER:
        vals = [float(row["cf_c"]) for row in grouped.get(bucket, [])]
        ns[bucket] = len(vals)
        if len(vals) >= min_bucket_n:
            means[bucket] = statistics.mean(vals)
    ordered = [means[bucket] for bucket in EDGE_BUCKET_ORDER if bucket in means]
    monotonic_decreasing = len(ordered) >= 2 and all(ordered[i + 1] < ordered[i] for i in range(len(ordered) - 1))
    return {
        "bucket_means_cf_c": {key: round(val, 3) for key, val in means.items()},
        "bucket_ns": ns,
        "min_bucket_n": min_bucket_n,
        "monotonic_decreasing": monotonic_decreasing,
        "status": "insufficient_bucket_mass" if len(ordered) < 2 else ("fail" if monotonic_decreasing else "pass"),
    }


def build_report(rows: list[dict[str, Any]], skipped: dict[str, int] | None = None) -> dict[str, Any]:
    raw_candidates = [row for row in rows if row.get("raw_episode_member") is True]
    otherwise_candidates = [row for row in rows if row.get("primary_episode_member") is True]
    raw = first_per_episode(raw_candidates)
    otherwise = first_per_episode(otherwise_candidates)
    execution_adjusted = [
        row
        for row in otherwise
        if row.get("quote_persistent_500ms") is True
    ]
    probe_denominator = len(otherwise)
    persistent_numerator = len(execution_adjusted)
    persistence_fraction = (
        persistent_numerator / probe_denominator if probe_denominator else 0.0
    )
    primary_summary = summarize(execution_adjusted)
    concentration = concentration_metrics(execution_adjusted)
    inversion = edge_inversion(execution_adjusted)
    ci_lo = primary_summary.get("ci_lo")
    promotion_checks = {
        "minimum_independent_market_side_clusters": {
            "required": 150,
            "actual": len(execution_adjusted),
            "pass": len(execution_adjusted) >= 150,
        },
        "minimum_distinct_utc_days": {
            "required": 5,
            "actual": primary_summary.get("distinct_utc_days", 0),
            "pass": int(primary_summary.get("distinct_utc_days", 0) or 0) >= 5,
        },
        "cluster_bootstrap_95pct_lower_bound_positive": {
            "actual_ci_lo": ci_lo,
            "pass": ci_lo is not None and float(ci_lo) > 0.0,
        },
        "minimum_500ms_quote_persistence_fraction": {
            "required": 0.40,
            "actual": round(persistence_fraction, 4),
            "missing_probes_counted_nonpersistent": True,
            "pass": persistence_fraction >= 0.40,
        },
        "concentration": concentration,
        "edge_inversion": inversion,
    }
    promotion_pass = bool(
        promotion_checks["minimum_independent_market_side_clusters"]["pass"]
        and promotion_checks["minimum_distinct_utc_days"]["pass"]
        and promotion_checks["cluster_bootstrap_95pct_lower_bound_positive"]["pass"]
        and promotion_checks["minimum_500ms_quote_persistence_fraction"]["pass"]
        and concentration.get("concentration_pass")
        and inversion.get("status") != "fail"
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "plan_version": PLAN_VERSION,
        "measurement_compliance_filter": {
            "schema_version": 1,
            "route": "taker",
            "entry_price_basis": "ask",
            "requires_effective_gate_fields": True,
            "reason": "rows that predate or fail the corrected instrumentation cannot prove they measure the frozen ask-priced taker estimand",
        },
        "skipped": skipped or {},
        "counts": {
            "settled_emission_rows": len(rows),
            "unique_market_side_episodes": len({f"{row.get('ticker')}|{row.get('side')}" for row in rows}),
            "raw_screen": len(raw),
            "otherwise_admissible_pre_quote": len(otherwise),
            "execution_adjusted_primary": len(execution_adjusted),
            "raw_restart_duplicates_dropped": len(raw_candidates) - len(raw),
            "primary_restart_duplicates_dropped": len(otherwise_candidates) - len(otherwise),
        },
        "arms": {
            "raw_screen_diagnostic": summarize(raw),
            "otherwise_admissible_pre_quote": summarize(otherwise),
            "execution_adjusted_primary": primary_summary,
        },
        "execution_adjusted_breakdowns": {
            "asset": group_summary(execution_adjusted, lambda row: row.get("asset")),
            "side": group_summary(execution_adjusted, lambda row: row.get("side")),
            "asset_side": group_summary(execution_adjusted, lambda row: f"{row.get('asset')}-{row.get('side')}"),
            "price_bucket": group_summary(execution_adjusted, lambda row: row.get("price_bucket")),
            "tte_bucket": group_summary(execution_adjusted, lambda row: row.get("tte_bucket")),
            "edge_bucket": group_summary(execution_adjusted, lambda row: row.get("edge_bucket")),
            "edge_shortfall_bucket": group_summary(execution_adjusted, lambda row: row.get("edge_shortfall_bucket")),
            "fade_shaped_10c": group_summary(execution_adjusted, lambda row: row.get("fade_shaped_10c")),
            "utc_day": group_summary(execution_adjusted, lambda row: row.get("utc_day")),
        },
        "promotion_checks": promotion_checks,
        "promotion_pass": promotion_pass,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow-log", default="logs/favorite_band_threshold_shadow.jsonl")
    parser.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    evals, probes = load_shadow_inputs(args.shadow_log)
    outcomes = load_outcomes(args.settlements)
    rows, skipped = prepare_rows(evals, probes, outcomes)
    report = build_report(rows, skipped)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
