#!/usr/bin/env python
"""Score the frozen drift-aware fair-value calibration shadow variants.

Measurement-only companion to ``merid/prediction/drift_calibration_shadow.py``
(plan ``drift_calibration_shadow_v1_2026-12-26``).  Joins time-sliced shadow
rows to settlement outcomes and scores every frozen variant — driftless
baseline, momentum, shrunk momentum, and reversion — by log-loss and Brier
score against realized settlement.

Statistical discipline (frozen):

- Proper scoring rules only: log-loss (primary) and Brier (secondary).
- Paired comparison: the estimand is the per-row loss DIFFERENCE between a
  variant and the driftless baseline on the same rows, cluster-bootstrapped
  by market.  Unpaired score tables are descriptive; only the paired
  difference carries inferential weight.
- Primary comparisons pre-declared: mom60 vs driftless, rev60 vs driftless.
  All other variants are secondary; with 6 variants the family-wise
  multiple-comparison burden is real and unadjusted secondary positives do
  not support action.
- The market mid is scored as a benchmark forecaster.  A variant that beats
  driftless but loses to the market mid has no obvious tradeable value —
  the pricing-gap second-stage question is separate from calibration.
- Minimum 30 distinct UTC days before any conclusion; fewer is diagnostic.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

PLAN_VERSION = "drift_calibration_shadow_v1_2026-12-26"
SCHEMA_VERSION = 1
VARIANTS = ("driftless", "mom10", "mom60", "mom120", "mom60_half", "rev60", "rev120")
PRIMARY_COMPARISONS = (("mom60", "driftless"), ("rev60", "driftless"))
EPS = 1e-6
MIN_DISTINCT_DAYS = 30


def _f(value: Any) -> float | None:
    try:
        if value is None:
            return None
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _event_ts(row: dict[str, Any]) -> float:
    raw = row.get("event_ts_utc")
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    return float(row.get("event_epoch") or 0.0)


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


def logloss(p: float, y: int) -> float:
    p = min(1.0 - EPS, max(EPS, p))
    return -(y * math.log(p) + (1 - y) * math.log(1.0 - p))


def brier(p: float, y: int) -> float:
    return (p - y) ** 2


def prepare_rows(
    eval_rows: Iterable[dict[str, Any]],
    outcomes: dict[str, int],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    skipped = defaultdict(int)
    rows: list[dict[str, Any]] = []
    for raw in eval_rows:
        if raw.get("type") != "drift_calibration_shadow_eval":
            continue
        if raw.get("schema_version") != SCHEMA_VERSION or raw.get("plan_version") != PLAN_VERSION:
            skipped["noncompliant_schema"] += 1
            continue
        ticker = str(raw.get("ticker") or "")
        resolved = outcomes.get(ticker)
        if not ticker:
            skipped["bad_identity"] += 1
            continue
        if resolved is None:
            skipped["unsettled"] += 1
            continue
        variant_probs = raw.get("variant_probs") or {}
        scored: dict[str, dict[str, float]] = {}
        for name in VARIANTS:
            p = _f(variant_probs.get(name))
            if p is None:
                continue
            scored[name] = {
                "p": p,
                "logloss": logloss(p, resolved),
                "brier": brier(p, resolved),
            }
        if "driftless" not in scored:
            skipped["missing_driftless_baseline"] += 1
            continue
        market_mid = _f(raw.get("market_yes_mid_frac"))
        market_scored = None
        if market_mid is not None and 0.0 < market_mid < 1.0:
            market_scored = {
                "p": market_mid,
                "logloss": logloss(market_mid, resolved),
                "brier": brier(market_mid, resolved),
            }
        row = dict(raw)
        row.update(
            ts=_event_ts(raw),
            utc_day=utc_day(raw),
            resolved_yes=int(resolved),
            scored=scored,
            market_scored=market_scored,
        )
        rows.append(row)
    rows.sort(key=lambda r: (r.get("ts") or 0.0, str(r.get("ticker") or "")))
    return rows, dict(skipped)


def cluster_bootstrap_diff(
    rows: list[dict[str, Any]],
    variant: str,
    baseline: str,
    metric: str = "logloss",
    bootstrap_iters: int = 2000,
) -> dict[str, Any]:
    """Paired cluster bootstrap of mean(per-row loss difference).

    Negative mean difference means ``variant`` beats ``baseline`` (lower
    loss).  Clusters are whole markets; rows within a resampled market pool
    with their natural counts.
    """
    paired = [
        row
        for row in rows
        if variant in row.get("scored", {}) and baseline in row.get("scored", {})
    ]
    if len(paired) < 20:
        return {"n_paired": len(paired), "applicable": False}
    by_market: dict[str, list[float]] = defaultdict(list)
    for row in paired:
        diff = row["scored"][variant][metric] - row["scored"][baseline][metric]
        by_market[str(row.get("ticker"))].append(diff)
    clusters = list(by_market.values())
    if len(clusters) < 4:
        return {"n_paired": len(paired), "n_clusters": len(clusters), "applicable": False}
    n = len(clusters)
    rng = random.Random(42)
    means: list[float] = []
    for _ in range(bootstrap_iters):
        pooled: list[float] = []
        for _ in range(n):
            pooled.extend(clusters[rng.randrange(n)])
        means.append(sum(pooled) / len(pooled))
    means.sort()
    raw_diffs = [d for values in clusters for d in values]
    return {
        "n_paired": len(paired),
        "n_clusters": len(clusters),
        "applicable": True,
        "metric": metric,
        "mean_diff": round(statistics.mean(raw_diffs), 6),
        "ci_lo": round(means[int(0.025 * bootstrap_iters)], 6),
        "ci_hi": round(means[int(0.975 * bootstrap_iters)], 6),
        "p_diff_ge_0": round(sum(1 for x in means if x >= 0.0) / bootstrap_iters, 4),
        "variant_better": means[int(0.975 * bootstrap_iters)] < 0.0,
        "interpretation": "negative mean_diff = variant loss lower than baseline",
    }


def score_table(rows: list[dict[str, Any]], metric: str = "logloss") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in VARIANTS:
        vals = [row["scored"][name][metric] for row in rows if name in row.get("scored", {})]
        if vals:
            out[name] = {"n": len(vals), f"mean_{metric}": round(statistics.mean(vals), 6)}
    market_vals = [
        row["market_scored"][metric] for row in rows if row.get("market_scored") is not None
    ]
    if market_vals:
        out["market_mid_benchmark"] = {"n": len(market_vals), f"mean_{metric}": round(statistics.mean(market_vals), 6)}
    return out


def bucket_dist_bp(row: dict[str, Any]) -> str:
    d = _f(row.get("moneyness_dist_bp"))
    if d is None:
        return "unknown"
    if d < 15:
        return "lt15bp"
    if d < 40:
        return "15_40bp"
    if d < 100:
        return "40_100bp"
    return "ge100bp"


def bucket_tte(row: dict[str, Any]) -> str:
    t = _f(row.get("seconds_to_expiry"))
    if t is None:
        return "unknown"
    if t < 120:
        return "lt120s"
    if t < 300:
        return "120_300s"
    if t < 600:
        return "300_600s"
    return "ge600s"


def breakdown_diffs(rows: list[dict[str, Any]], keyfn, variant: str, metric: str = "logloss") -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(keyfn(row))].append(row)
    out: dict[str, Any] = {}
    for key in sorted(grouped):
        diffs = [
            row["scored"][variant][metric] - row["scored"]["driftless"][metric]
            for row in grouped[key]
            if variant in row.get("scored", {}) and "driftless" in row.get("scored", {})
        ]
        if len(diffs) >= 10:
            out[key] = {
                "n": len(diffs),
                "mean_diff": round(statistics.mean(diffs), 6),
                "interpretation": "negative = variant better than driftless",
            }
    return out


def build_report(rows: list[dict[str, Any]], skipped: dict[str, int] | None = None) -> dict[str, Any]:
    days = len({row.get("utc_day") for row in rows})
    paired_logloss = {
        f"{v}_vs_{b}": cluster_bootstrap_diff(rows, v, b, metric="logloss")
        for v, b in PRIMARY_COMPARISONS
    }
    paired_logloss_vs_market = {
        f"{v}_vs_market_mid": cluster_bootstrap_diff(
            [
                dict(row, scored={**row.get("scored", {}), "market_mid": row["market_scored"]})
                for row in rows
                if row.get("market_scored") is not None
            ],
            v,
            "market_mid",
            metric="logloss",
        )
        for v in ("driftless", "mom60", "rev60")
    }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "plan_version": PLAN_VERSION,
        "measurement_only": True,
        "skipped": skipped or {},
        "counts": {
            "settled_rows": len(rows),
            "unique_markets": len({row.get("ticker") for row in rows}),
            "distinct_utc_days": days,
            "minimum_days_for_conclusion": MIN_DISTINCT_DAYS,
            "sample_maturity": "diagnostic_only" if days < MIN_DISTINCT_DAYS else "mature",
        },
        "score_tables": {
            "logloss": score_table(rows, metric="logloss"),
            "brier": score_table(rows, metric="brier"),
        },
        "primary_paired_comparisons_logloss": paired_logloss,
        "vs_market_mid_benchmark_logloss": paired_logloss_vs_market,
        "breakdowns_mean_diff_vs_driftless_logloss": {
            "mom60_by_asset": breakdown_diffs(rows, lambda r: r.get("asset"), "mom60"),
            "mom60_by_moneyness_dist": breakdown_diffs(rows, bucket_dist_bp, "mom60"),
            "mom60_by_tte": breakdown_diffs(rows, bucket_tte, "mom60"),
            "rev60_by_asset": breakdown_diffs(rows, lambda r: r.get("asset"), "rev60"),
            "rev60_by_moneyness_dist": breakdown_diffs(rows, bucket_dist_bp, "rev60"),
            "rev60_by_tte": breakdown_diffs(rows, bucket_tte, "rev60"),
        },
        "secondary_paired_comparisons_logloss": {
            f"{v}_vs_driftless": cluster_bootstrap_diff(rows, v, "driftless", metric="logloss", bootstrap_iters=1000)
            for v in ("mom10", "mom120", "mom60_half", "rev120")
        },
        "cautions": [
            "calibration improvement is not tradeable edge — the market may price the same information",
            "primary comparisons are mom60/rev60 vs driftless; secondary positives are hypothesis-generating only",
            "drift estimates at minute windows are noise-dominated per Merton 1980 — the shrunk and reversion variants exist to measure that cost",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow-log", default="logs/drift_calibration_shadow.jsonl")
    parser.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    evals = load_jsonl(args.shadow_log)
    outcomes = load_outcomes(args.settlements)
    rows, skipped = prepare_rows(evals, outcomes)
    report = build_report(rows, skipped)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
