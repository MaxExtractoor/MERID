#!/usr/bin/env python
"""Analyze the frozen YES-side strike-orbiter relaxation shadow cohort.

The shadow lane is measurement-only.  This report joins first-episode
telemetry to settlement outcomes and quote-persistence probes, then evaluates
only the analysis arms and execution estimands pre-registered in
``orbiter_yes_shadow.py`` (plan ``orbiter_yes_shadow_v1_2026-12-26``).

Execution estimands (frozen):

- ``optimistic_upper``: immediate fill at the original logged ask for every
  row.  Diagnostic continuity with the retrospective audit; not evidence.
- ``strict``: fill at the original ask only when the same-side ask is
  same-or-better with positive touch depth at the horizon; otherwise the
  episode scores zero (missed fill).  Missing probes/samples count as zero.
- ``chase``: fill at the horizon ask (capped at initial+2c, improvement
  never credited) when touch depth is available; otherwise zero.  This is
  the pessimistic adverse-selection bound — router revalidation rejects
  some adverse-decayed orders in reality, so truth lies between strict and
  chase.

The cluster bootstrap resamples whole markets with replacement and pools
the rows inside each resampled cluster, preserving within-cluster row
counts (the corrected implementation from the veto audit).
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

PLAN_VERSION = "orbiter_yes_shadow_v1_2026-12-26"
PLAN_VERSION_V2 = "orbiter_yes_shadow_v2_2026-12-26"
SCHEMA_VERSION = 1
HORIZONS_MS = (250, 500, 1000, 1500, 2000, 3500)
PRIMARY_HORIZON_MS = 2000
STRESS_HORIZON_MS = 3500
MIN_CLUSTERS = 150
MIN_DISTINCT_DAYS = 5
MAX_SINGLE_DAY_SHARE = 0.60
MAX_SINGLE_MARKET_SHARE = 0.25


def clopper_pearson_upper_loss_rate(losses: int, n: int, alpha: float = 0.05) -> float | None:
    """One-sided (1-alpha) upper confidence bound on a binomial loss rate.

    Frozen v2 tail-honesty machinery.  Exact Clopper-Pearson: the smallest
    loss rate q such that observing ``losses`` or fewer losses in n trials
    has probability <= alpha under q.  Solved by bisection on the binomial
    tail; handles the zero-loss case exactly (q = 1 - alpha^(1/n)).
    """
    if n <= 0:
        return None
    if losses >= n:
        return 1.0

    def cdf_at_most(k: int, nn: int, q: float) -> float:
        # P(X <= k) for X ~ Bin(nn, q), computed via recurrence on the pmf.
        if q <= 0.0:
            return 1.0
        if q >= 1.0:
            return 0.0
        pmf = (1.0 - q) ** nn
        total = pmf if k >= 0 else 0.0
        for i in range(1, k + 1):
            pmf *= (nn - i + 1) / i * q / (1.0 - q)
            total += pmf
        return total

    lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if cdf_at_most(losses, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def tail_honesty_gate(rows: list[dict[str, Any]], value_key: str, alpha: float = 0.05) -> dict[str, Any]:
    """Frozen v2 gate: worst-case mean CF at the CP upper loss-rate bound.

    At 90c+ entries the payoff is asymmetric: a win gains ~(100-price-fee)
    while a loss costs -(price+fee).  A zero-loss small sample is statistically
    consistent with zero or negative edge, and a row-resampled bootstrap
    cannot express that tail.  This gate instead inverts the binomial: take
    the one-sided 95% upper bound U on the true loss rate from observed
    win/loss counts, then score every row's per-row worst-case CF as
    (1-U)*cf_win + U*cf_loss using that row's own entry economics.  The gate
    passes only if the mean of those worst-case CFs is positive.
    """
    if not rows:
        return {"n": 0, "applicable": False, "pass": False}
    # Loss incidence is execution-independent: a filled position either
    # settles or it doesn't.  Fills are detected from the persistence probe
    # matching the horizon encoded in value_key — a missed fill scores zero
    # and carries no tail even when the underlying market resolved in the
    # row's favor, so zero-CF rows must not be mistaken for losses or wins.
    horizon_token = ""
    for horizon in HORIZONS_MS:
        if f"_{horizon}ms_" in str(value_key):
            horizon_token = str(horizon)
            break
    fills = [
        row
        for row in rows
        if row.get(f"quote_persistent_{horizon_token}ms") is True
    ]
    n_fills = len(fills)
    if n_fills == 0:
        return {"n": len(rows), "fills": 0, "applicable": False, "pass": False}
    losses = sum(1 for row in fills if not row.get("won"))
    upper = clopper_pearson_upper_loss_rate(losses, n_fills, alpha=alpha)
    worst_case_cfs: list[float] = []
    for row in fills:
        price = float(row.get("held_price_cents") or 0.0)
        fee = float(row.get("entry_fee_cents") or 0.0)
        cf_win = 100.0 - price - fee
        cf_loss = -(price + fee)
        worst_case_cfs.append((1.0 - (upper or 1.0)) * cf_win + (upper or 1.0) * cf_loss)
    mean_worst = statistics.mean(worst_case_cfs)
    return {
        "n": len(rows),
        "fills": n_fills,
        "observed_losses": losses,
        "applicable": True,
        "alpha": alpha,
        "cp_upper_loss_rate_bound": round(upper, 5) if upper is not None else None,
        "mean_worst_case_cf_c": round(mean_worst, 3),
        "pass": bool(mean_worst > 0.0),
    }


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
        if row_type == "orbiter_yes_shadow_eval":
            evals.append(row)
        elif row_type == "orbiter_yes_shadow_quote_persistence":
            decision_id = row.get("decision_id")
            if decision_id:
                probes[str(decision_id)] = row
    return evals, probes


def prepare_rows(
    eval_rows: Iterable[dict[str, Any]],
    probes: dict[str, dict[str, Any]],
    outcomes: dict[str, int],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Join evals to outcomes/probes and compute execution-scenario CFs."""
    skipped = defaultdict(int)
    candidates: list[dict[str, Any]] = []
    for raw in eval_rows:
        ticker = str(raw.get("ticker") or "")
        side = str(raw.get("side") or "").lower()
        resolved = outcomes.get(ticker)
        if not ticker or side != "yes":
            skipped["bad_identity"] += 1
            continue
        if (
            raw.get("schema_version") != SCHEMA_VERSION
            or raw.get("plan_version") != PLAN_VERSION
            or str(raw.get("route") or "") != "taker"
            or str(raw.get("entry_price_basis") or "") != "ask"
            or raw.get("terminal_orbiter") is not True
            or str(raw.get("orbiter_family") or "") not in ("exact", "near")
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
        won = bool(resolved)  # side is always YES in this cohort
        optimistic_cf = (100.0 if won else 0.0) - price - float(entry_fee)
        probe = probes.get(str(raw.get("decision_id") or ""))
        row = dict(raw)
        row.update(
            ts=_event_ts(raw),
            utc_day=utc_day(raw),
            resolved_yes=int(resolved),
            won=won,
            cf_optimistic_c=optimistic_cf,
            probe_seen=probe is not None,
        )
        horizons = (probe or {}).get("horizons") or {}
        for horizon in HORIZONS_MS:
            sample = horizons.get(str(horizon)) or {}
            persistent = bool(sample.get("executable_same_or_better"))
            chase_executable = bool(sample.get("chase_executable"))
            chase_price = _f(sample.get("chase_fill_price_cents"))
            row[f"quote_persistent_{horizon}ms"] = persistent if probe else None
            # Strict: fill at original ask iff persistent; else zero.
            row[f"cf_strict_{horizon}ms_c"] = optimistic_cf if persistent else 0.0
            # Chase: fill at horizon ask (capped, improvement never credited)
            # iff depth available within the cap; else zero.
            if chase_executable and chase_price is not None:
                row[f"cf_chase_{horizon}ms_c"] = (
                    (100.0 if won else 0.0) - float(chase_price) - float(entry_fee)
                )
            else:
                row[f"cf_chase_{horizon}ms_c"] = 0.0
            row[f"ask_change_{horizon}ms_c"] = _f(sample.get("ask_change_cents"))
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


def cluster_bootstrap_means(
    rows: list[dict[str, Any]],
    value_key: str,
    bootstrap_iters: int = 5000,
) -> tuple[list[float], int]:
    """Resample whole market clusters; pool rows within resampled clusters.

    Returns the sorted bootstrap mean distribution and the number of
    clusters.  Preserves within-cluster row counts so heavy markets carry
    their correct weight in each replicate.
    """
    by_market: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        by_market[str(row.get("ticker"))].append(float(row[value_key]))
    clusters = list(by_market.values())
    if len(clusters) < 4:
        return [], len(clusters)
    n = len(clusters)
    rng = random.Random(42)
    means: list[float] = []
    for _ in range(bootstrap_iters):
        pooled: list[float] = []
        for _ in range(n):
            pooled.extend(clusters[rng.randrange(n)])
        means.append(sum(pooled) / len(pooled))
    means.sort()
    return means, n


def summarize(
    rows: list[dict[str, Any]],
    value_key: str = "cf_optimistic_c",
    bootstrap_iters: int = 5000,
) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    cfs = [float(row[value_key]) for row in rows]
    wins = sum(1 for row in rows if row.get("won"))
    out: dict[str, Any] = {
        "n": len(rows),
        "markets": len({row.get("ticker") for row in rows}),
        "distinct_utc_days": len({row.get("utc_day") for row in rows}),
        "winrate": round(wins / len(rows), 4),
        "mean_cf_c": round(statistics.mean(cfs), 3),
        "median_cf_c": round(statistics.median(cfs), 3),
        "total_cf_c": round(sum(cfs), 1),
        "mean_price_c": round(statistics.mean(float(row.get("held_price_cents") or 0.0) for row in rows), 2),
        "mean_net_edge_c": round(statistics.mean(float(row.get("net_edge_cents") or 0.0) for row in rows), 3),
        "mean_gate_surplus_c": round(
            statistics.mean(float(row.get("edge_ev_surplus_cents") or 0.0) for row in rows), 3
        ),
        "value_key": value_key,
    }
    means, nclusters = cluster_bootstrap_means(rows, value_key, bootstrap_iters)
    if means:
        out.update(
            ci_lo=round(means[int(0.025 * bootstrap_iters)], 2),
            ci_hi=round(means[int(0.975 * bootstrap_iters)], 2),
            p_cf_le_0=round(sum(1 for x in means if x <= 0.0) / bootstrap_iters, 4),
            bootstrap_clusters=nclusters,
        )
    return out


def group_summary(rows: Iterable[dict[str, Any]], keyfn, value_key: str = "cf_optimistic_c") -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(keyfn(row))].append(row)
    return {
        key: summarize(grouped[key], value_key=value_key, bootstrap_iters=1000)
        for key in sorted(grouped)
    }


def concentration_metrics(rows: list[dict[str, Any]], value_key: str) -> dict[str, Any]:
    total = sum(float(row[value_key]) for row in rows)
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
        day_net[str(row.get("utc_day"))] += float(row[value_key])
        market_net[str(row.get("ticker"))] += float(row[value_key])
    # Positive-contribution semantics are deliberately conservative: losing
    # days/markets reduce total net PnL and therefore inflate the winning
    # share instead of being allowed to cancel concentration away.
    max_day_share = max((max(v, 0.0) / total for v in day_net.values()), default=0.0)
    max_market_share = max((max(v, 0.0) / total for v in market_net.values()), default=0.0)
    return {
        "total_cf_c": round(total, 1),
        "max_single_day_positive_contribution_share": round(max_day_share, 4),
        "max_single_market_positive_contribution_share": round(max_market_share, 4),
        "concentration_pass": bool(max_day_share <= MAX_SINGLE_DAY_SHARE and max_market_share <= MAX_SINGLE_MARKET_SHARE),
    }


def persistence_curve(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Persistence/chase-executable fractions per horizon over primary rows."""
    curve: dict[str, Any] = {}
    n = len(rows)
    for horizon in HORIZONS_MS:
        persistent = sum(1 for row in rows if row.get(f"quote_persistent_{horizon}ms") is True)
        probe_seen = sum(1 for row in rows if row.get("probe_seen"))
        changes = [
            float(row[f"ask_change_{horizon}ms_c"])
            for row in rows
            if row.get(f"ask_change_{horizon}ms_c") is not None
        ]
        curve[str(horizon)] = {
            "persistent_fraction_of_primary": round(persistent / n, 4) if n else 0.0,
            "persistent_n": persistent,
            "probe_coverage": round(probe_seen / n, 4) if n else 0.0,
            "mean_ask_change_c": round(statistics.mean(changes), 3) if changes else None,
            "median_ask_change_c": round(statistics.median(changes), 3) if changes else None,
            "adverse_move_fraction": (
                round(sum(1 for c in changes if c > 0.0) / len(changes), 4) if changes else None
            ),
        }
    return curve


def build_report(rows: list[dict[str, Any]], skipped: dict[str, int] | None = None) -> dict[str, Any]:
    raw_candidates = [row for row in rows if row.get("raw_episode_member") is True]
    primary_candidates = [row for row in rows if row.get("primary_episode_member") is True]
    raw = first_per_episode(raw_candidates)
    primary = first_per_episode(primary_candidates)

    strict_key = f"cf_strict_{PRIMARY_HORIZON_MS}ms_c"
    chase_key = f"cf_chase_{PRIMARY_HORIZON_MS}ms_c"
    strict_stress_key = f"cf_strict_{STRESS_HORIZON_MS}ms_c"

    primary_strict_summary = summarize(primary, value_key=strict_key)
    primary_chase_summary = summarize(primary, value_key=chase_key)
    stress_summary = summarize(primary, value_key=strict_stress_key)
    concentration = concentration_metrics(primary, strict_key)

    ci_lo = primary_strict_summary.get("ci_lo")
    promotion_checks = {
        "minimum_independent_market_side_clusters": {
            "required": MIN_CLUSTERS,
            "actual": len(primary),
            "pass": len(primary) >= MIN_CLUSTERS,
        },
        "minimum_distinct_utc_days": {
            "required": MIN_DISTINCT_DAYS,
            "actual": primary_strict_summary.get("distinct_utc_days", 0),
            "pass": int(primary_strict_summary.get("distinct_utc_days", 0) or 0) >= MIN_DISTINCT_DAYS,
        },
        "primary_endpoint_strict_2000ms_ci_lo_positive": {
            "actual_ci_lo": ci_lo,
            "pass": ci_lo is not None and float(ci_lo) > 0.0,
        },
        "adverse_selection_robustness_chase_2000ms_mean_positive": {
            "actual_mean": primary_chase_summary.get("mean_cf_c"),
            "pass": bool((primary_chase_summary.get("mean_cf_c") or 0.0) > 0.0),
        },
        "latency_stress_strict_3500ms_mean_positive": {
            "actual_mean": stress_summary.get("mean_cf_c"),
            "pass": bool((stress_summary.get("mean_cf_c") or 0.0) > 0.0),
        },
        "concentration": concentration,
    }
    promotion_pass = bool(
        promotion_checks["minimum_independent_market_side_clusters"]["pass"]
        and promotion_checks["minimum_distinct_utc_days"]["pass"]
        and promotion_checks["primary_endpoint_strict_2000ms_ci_lo_positive"]["pass"]
        and promotion_checks["adverse_selection_robustness_chase_2000ms_mean_positive"]["pass"]
        and promotion_checks["latency_stress_strict_3500ms_mean_positive"]["pass"]
        and concentration.get("concentration_pass")
    )

    horizon_execution: dict[str, Any] = {}
    for horizon in HORIZONS_MS:
        horizon_execution[str(horizon)] = {
            "strict": summarize(primary, value_key=f"cf_strict_{horizon}ms_c", bootstrap_iters=1000),
            "chase": summarize(primary, value_key=f"cf_chase_{horizon}ms_c", bootstrap_iters=1000),
        }

    # --- v2 deep-favorite cohort (pre-registered amendment) ---
    # Rows emitted before the v2 amendment deployed carry no deepfav episode
    # fields at all, so they can never enter these arms — the membership
    # flags are the measurement-compliance boundary for the cohort.
    deepfav_raw_candidates = [row for row in rows if row.get("deepfav_raw_episode_member") is True]
    deepfav_primary_candidates = [row for row in rows if row.get("deepfav_primary_episode_member") is True]
    deepfav_raw = first_per_episode(deepfav_raw_candidates)
    deepfav_primary = first_per_episode(deepfav_primary_candidates)

    deepfav_strict_summary = summarize(deepfav_primary, value_key=strict_key)
    deepfav_chase_summary = summarize(deepfav_primary, value_key=chase_key)
    deepfav_stress_summary = summarize(deepfav_primary, value_key=strict_stress_key)
    deepfav_concentration = concentration_metrics(deepfav_primary, strict_key)
    deepfav_tail = tail_honesty_gate(deepfav_primary, strict_key)

    deepfav_ci_lo = deepfav_strict_summary.get("ci_lo")
    deepfav_promotion_checks = {
        "minimum_independent_market_side_clusters": {
            "required": MIN_CLUSTERS,
            "actual": len(deepfav_primary),
            "pass": len(deepfav_primary) >= MIN_CLUSTERS,
        },
        "minimum_distinct_utc_days": {
            "required": MIN_DISTINCT_DAYS,
            "actual": deepfav_strict_summary.get("distinct_utc_days", 0),
            "pass": int(deepfav_strict_summary.get("distinct_utc_days", 0) or 0) >= MIN_DISTINCT_DAYS,
        },
        "primary_endpoint_strict_2000ms_ci_lo_positive": {
            "actual_ci_lo": deepfav_ci_lo,
            "pass": deepfav_ci_lo is not None and float(deepfav_ci_lo) > 0.0,
        },
        "adverse_selection_robustness_chase_2000ms_mean_positive": {
            "actual_mean": deepfav_chase_summary.get("mean_cf_c"),
            "pass": bool((deepfav_chase_summary.get("mean_cf_c") or 0.0) > 0.0),
        },
        "latency_stress_strict_3500ms_mean_positive": {
            "actual_mean": deepfav_stress_summary.get("mean_cf_c"),
            "pass": bool((deepfav_stress_summary.get("mean_cf_c") or 0.0) > 0.0),
        },
        "tail_honesty_gate": deepfav_tail,
        "concentration": deepfav_concentration,
    }
    deepfav_promotion_pass = bool(
        deepfav_promotion_checks["minimum_independent_market_side_clusters"]["pass"]
        and deepfav_promotion_checks["minimum_distinct_utc_days"]["pass"]
        and deepfav_promotion_checks["primary_endpoint_strict_2000ms_ci_lo_positive"]["pass"]
        and deepfav_promotion_checks["adverse_selection_robustness_chase_2000ms_mean_positive"]["pass"]
        and deepfav_promotion_checks["latency_stress_strict_3500ms_mean_positive"]["pass"]
        and deepfav_tail.get("pass")
        and deepfav_concentration.get("concentration_pass")
    )

    deepfav_horizon_execution: dict[str, Any] = {}
    for horizon in HORIZONS_MS:
        deepfav_horizon_execution[str(horizon)] = {
            "strict": summarize(deepfav_primary, value_key=f"cf_strict_{horizon}ms_c", bootstrap_iters=1000),
            "chase": summarize(deepfav_primary, value_key=f"cf_chase_{horizon}ms_c", bootstrap_iters=1000),
        }

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "plan_version": PLAN_VERSION,
        "measurement_compliance_filter": {
            "schema_version": SCHEMA_VERSION,
            "route": "taker",
            "entry_price_basis": "ask",
            "terminal_orbiter_exact_or_near_only": True,
            "requires_effective_gate_fields": True,
            "reason": "rows that predate or fail the frozen instrumentation cannot prove they measure the pre-registered orbiter-relaxation estimand",
        },
        "skipped": skipped or {},
        "counts": {
            "settled_emission_rows": len(rows),
            "unique_market_side_episodes": len({f"{row.get('ticker')}|{row.get('side')}" for row in rows}),
            "raw_screen": len(raw),
            "otherwise_admissible_primary": len(primary),
            "raw_restart_duplicates_dropped": len(raw_candidates) - len(raw),
            "primary_restart_duplicates_dropped": len(primary_candidates) - len(primary),
        },
        "arms": {
            "raw_screen_optimistic_upper_diagnostic": summarize(raw),
            "otherwise_admissible_optimistic_upper_diagnostic": summarize(primary),
            "primary_strict_2000ms": primary_strict_summary,
            "primary_chase_2000ms": primary_chase_summary,
            "stress_strict_3500ms": stress_summary,
        },
        "execution_by_horizon": horizon_execution,
        "persistence_curve": persistence_curve(primary),
        "primary_breakdowns_strict_2000ms": {
            "orbiter_family": group_summary(primary, lambda row: row.get("orbiter_family"), value_key=strict_key),
            "price_bucket": group_summary(primary, lambda row: row.get("price_bucket"), value_key=strict_key),
            "tte_bucket": group_summary(primary, lambda row: row.get("tte_bucket"), value_key=strict_key),
            "asset": group_summary(primary, lambda row: row.get("asset"), value_key=strict_key),
            "edge_bucket": group_summary(primary, lambda row: row.get("edge_bucket"), value_key=strict_key),
            "utc_day": group_summary(primary, lambda row: row.get("utc_day"), value_key=strict_key),
        },
        "raw_breakdowns_optimistic": {
            "orbiter_family": group_summary(raw, lambda row: row.get("orbiter_family")),
            "price_bucket": group_summary(raw, lambda row: row.get("price_bucket")),
            "excluded_from_primary_reason": group_summary(
                raw,
                lambda row: (
                    "primary_admissible"
                    if row.get("otherwise_admissible_pre_quote") is True
                    else (
                        "outside_primary_price_band"
                        if row.get("primary_price_band") is not True
                        else (
                            "evidence_or_hard_block"
                            if (row.get("evidence_ok") is not True or row.get("hard_safety_block") is True)
                            else (
                                "concurrent_non_orbiter_structural"
                                if row.get("concurrent_non_orbiter_block_count")
                                else "other_not_admissible"
                            )
                        )
                    )
                ),
            ),
        },
        "promotion_checks": promotion_checks,
        "promotion_pass": promotion_pass,
        "deepfav_v2": {
            "plan_version": PLAN_VERSION_V2,
            "amendment_note": (
                "deep-favorite 88-99c cohort pre-registered 2026-12-26 after v1 "
                "forward rows migrated deep-favorite; rows predating the v2 "
                "deployment carry no deepfav episode fields and never enter "
                "these arms"
            ),
            "counts": {
                "raw_screen": len(deepfav_raw),
                "otherwise_admissible_primary": len(deepfav_primary),
            },
            "arms": {
                "raw_screen_optimistic_upper_diagnostic": summarize(deepfav_raw),
                "primary_strict_2000ms": deepfav_strict_summary,
                "primary_chase_2000ms": deepfav_chase_summary,
                "stress_strict_3500ms": deepfav_stress_summary,
            },
            "execution_by_horizon": deepfav_horizon_execution,
            "persistence_curve": persistence_curve(deepfav_primary),
            "tail_honesty_gate": deepfav_tail,
            "primary_breakdowns_strict_2000ms": {
                "orbiter_family": group_summary(deepfav_primary, lambda row: row.get("orbiter_family"), value_key=strict_key),
                "asset": group_summary(deepfav_primary, lambda row: row.get("asset"), value_key=strict_key),
                "utc_day": group_summary(deepfav_primary, lambda row: row.get("utc_day"), value_key=strict_key),
            },
            "promotion_checks": deepfav_promotion_checks,
            "promotion_pass": deepfav_promotion_pass,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow-log", default="logs/orbiter_yes_shadow.jsonl")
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
