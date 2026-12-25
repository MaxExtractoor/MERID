#!/usr/bin/env python
"""Measure the incremental cohort harvested by lowering YES/NO edge thresholds.

Input rows come from ``scan_rejected_candidates_veto_cf.py``.  The analysis
uses first qualifying opportunity per market+side, not evaluation frequency,
so a fast-repricing market cannot dominate the answer merely because it was
scored hundreds of times.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

EDGE_GATE_REASONS = {
    "yes_edge_below_threshold",
    "no_edge_below_threshold",
}

ASSETS = ("BTC", "ETH", "SOL", "XRP", "DOGE")
SIDES = ("yes", "no")


def _f(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None:
            return default
        out = float(value)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def load_outcomes(path: str) -> dict[str, int]:
    outcomes: dict[str, int] = {}
    with open(path, "rb") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except Exception:
                continue
            ticker = row.get("ticker")
            resolved = row.get("resolved_yes")
            if ticker and resolved in (0, 1):
                outcomes[str(ticker)] = int(resolved)
    return outcomes


def price_bucket(price: float) -> str:
    if price < 25:
        return "01-24"
    if price < 35:
        return "25-34"
    if price < 50:
        return "35-49"
    if price < 65:
        return "50-64"
    if price < 80:
        return "65-79"
    if price < 90:
        return "80-89"
    return "90-99"


def tte_bucket(tte: float | None) -> str:
    if tte is None:
        return "unknown"
    if tte < 180:
        return "lt180"
    if tte < 300:
        return "180-300"
    if tte < 600:
        return "300-600"
    if tte < 660:
        return "600-660"
    return "660-900"


def edge_bucket(edge_c: float) -> str:
    if edge_c < 0.5:
        return "0.0-0.5"
    if edge_c < 1.0:
        return "0.5-1.0"
    if edge_c < 1.5:
        return "1.0-1.5"
    if edge_c < 2.0:
        return "1.5-2.0"
    return "gte2.0"


def gross_edge_bucket(gross_edge_c: float) -> str:
    if gross_edge_c < 1.0:
        return "lt1.0"
    if gross_edge_c < 2.0:
        return "1.0-2.0"
    if gross_edge_c < 3.0:
        return "2.0-3.0"
    if gross_edge_c < 4.0:
        return "3.0-4.0"
    return "gte4.0"


def shortfall_bucket(shortfall_c: float) -> str:
    if shortfall_c < 0.5:
        return "0.0-0.5"
    if shortfall_c < 1.0:
        return "0.5-1.0"
    if shortfall_c < 1.5:
        return "1.0-1.5"
    if shortfall_c < 2.0:
        return "1.5-2.0"
    return "gte2.0"


def threshold_bucket(threshold_c: float) -> str:
    if threshold_c < 1.25:
        return "1.0"
    if threshold_c < 1.75:
        return "1.5"
    if threshold_c < 2.25:
        return "2.0"
    if threshold_c < 2.75:
        return "2.5"
    if threshold_c < 3.5:
        return "3.0"
    return "4.0+"


def summarize(rows: list[dict[str, Any]], bootstrap_iters: int = 2000) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    cfs = [r["cf_c"] for r in rows]
    wins = sum(1 for r in rows if r["won"])
    by_market: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        by_market[row["ticker"]].append(row["cf_c"])
    market_means = [statistics.mean(vals) for vals in by_market.values()]
    out: dict[str, Any] = {
        "n": len(rows),
        "markets": len(market_means),
        "winrate": round(wins / len(rows), 4),
        "mean_cf_c": round(statistics.mean(cfs), 3),
        "median_cf_c": round(statistics.median(cfs), 3),
        "total_cf_c": round(sum(cfs), 1),
        "mean_price_c": round(statistics.mean(r["price_c"] for r in rows), 2),
        "mean_edge_c": round(statistics.mean(r["edge_c"] for r in rows), 3),
        "mean_gross_edge_c": round(statistics.mean(r["gross_edge_c"] for r in rows), 3),
        "mean_threshold_c": round(statistics.mean(r["threshold_c"] for r in rows), 3),
    }
    if len(market_means) >= 4:
        n = len(market_means)
        try:
            import numpy as np

            arr = np.asarray(market_means, dtype=float)
            rng = np.random.default_rng(42)
            idx = rng.integers(0, n, size=(bootstrap_iters, n))
            means_arr = arr[idx].mean(axis=1)
            means_arr.sort()
            means = means_arr.tolist()
        except Exception:
            rng = random.Random(42)
            means = []
            for _ in range(bootstrap_iters):
                total = 0.0
                for _ in range(n):
                    total += market_means[rng.randrange(n)]
                means.append(total / n)
            means.sort()
        out.update(
            ci_lo=round(means[int(0.025 * bootstrap_iters)], 2),
            ci_hi=round(means[int(0.975 * bootstrap_iters)], 2),
            p_cf_le_0=round(sum(1 for x in means if x <= 0.0) / bootstrap_iters, 3),
        )
    return out


def group_summary(rows: Iterable[dict[str, Any]], keyfn) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(keyfn(row))].append(row)
    return {key: summarize(grouped[key]) for key in sorted(grouped)}


def load_edge_rows(paths: list[str], outcomes: dict[str, int]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    skipped = defaultdict(int)
    total = 0
    min_ts = None
    max_ts = None
    for path in paths:
        with open(path, "rb") as fh:
            for line in fh:
                total += 1
                try:
                    raw = json.loads(line)
                except Exception:
                    skipped["bad_json"] += 1
                    continue
                if raw.get("reject_reason") not in EDGE_GATE_REASONS:
                    skipped["not_edge_gate"] += 1
                    continue
                ticker = raw.get("ticker")
                side = raw.get("side")
                asset = str(raw.get("asset") or "").upper()
                resolved = outcomes.get(ticker)
                if not ticker or side not in SIDES or asset not in ASSETS:
                    skipped["bad_identity"] += 1
                    continue
                if resolved is None:
                    skipped["unsettled"] += 1
                    continue
                price = _f(raw.get("executable_price_cents"), _f(raw.get("held_price_cents")))
                edge = _f(raw.get("net_edge"))
                gross = _f(raw.get("gross_edge"), 0.0)
                threshold = _f(raw.get("dynamic_threshold"), _f(raw.get("edge_threshold")))
                ts = _f(raw.get("ts"))
                if price is None or edge is None or threshold is None or ts is None:
                    skipped["missing_numeric"] += 1
                    continue
                if not (1.0 <= price <= 99.0):
                    skipped["bad_price"] += 1
                    continue
                # Extraction units are dollar fractions for edges/thresholds.
                edge_c = edge * 100.0
                threshold_c = threshold * 100.0
                if edge_c <= 0.0 or edge_c >= threshold_c + 1e-9:
                    skipped["not_incremental_subthreshold"] += 1
                    continue
                won = (side == "yes") == bool(resolved)
                fee = _f(raw.get("fee_cents"), 0.0) or 0.0
                cf = (100.0 if won else 0.0) - price - fee
                tte = _f(raw.get("tte_s"))
                rows.append(
                    {
                        "ticker": ticker,
                        "asset": asset,
                        "side": side,
                        "asset_side": f"{asset}-{side.upper()}",
                        "ts": ts,
                        "price_c": float(price),
                        "edge_c": edge_c,
                        "gross_edge_c": (gross or 0.0) * 100.0,
                        "threshold_c": threshold_c,
                        "shortfall_c": threshold_c - edge_c,
                        "fee_c": fee,
                        "route": raw.get("route") or "unknown",
                        "entry_price_basis": raw.get("entry_price_basis") or "unknown",
                        "tte_s": tte,
                        "price_bucket": price_bucket(float(price)),
                        "tte_bucket": tte_bucket(tte),
                        "edge_bucket": edge_bucket(edge_c),
                        "gross_edge_bucket": gross_edge_bucket((gross or 0.0) * 100.0),
                        "shortfall_bucket": shortfall_bucket(threshold_c - edge_c),
                        "threshold_bucket": threshold_bucket(threshold_c),
                        "won": won,
                        "cf_c": cf,
                    }
                )
                min_ts = ts if min_ts is None else min(min_ts, ts)
                max_ts = ts if max_ts is None else max(max_ts, ts)
    rows.sort(key=lambda r: r["ts"])
    meta = {
        "input_rows": total,
        "edge_gate_settled_rows": len(rows),
        "skipped": dict(skipped),
        "min_ts": min_ts,
        "max_ts": max_ts,
        "min_ts_utc": datetime.fromtimestamp(min_ts, timezone.utc).isoformat() if min_ts else None,
        "max_ts_utc": datetime.fromtimestamp(max_ts, timezone.utc).isoformat() if max_ts else None,
    }
    return rows, meta


def first_qualifying(rows: list[dict[str, Any]], threshold_c: float) -> list[dict[str, Any]]:
    chosen: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if row["edge_c"] + 1e-9 < threshold_c:
            continue
        key = (row["ticker"], row["side"])
        if key not in chosen:
            chosen[key] = row
    return list(chosen.values())


def analyze(rows: list[dict[str, Any]], thresholds: list[float]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for threshold in thresholds:
        cohort = first_qualifying(rows, threshold)
        key = f"{threshold:.2f}"
        out[key] = {
            "overall": summarize(cohort),
            "by_asset_side": group_summary(cohort, lambda r: r["asset_side"]),
            "by_side": group_summary(cohort, lambda r: r["side"]),
            "by_price": group_summary(cohort, lambda r: r["price_bucket"]),
            "by_tte": group_summary(cohort, lambda r: r["tte_bucket"]),
            "by_edge": group_summary(cohort, lambda r: r["edge_bucket"]),
            "by_gross_edge": group_summary(cohort, lambda r: r["gross_edge_bucket"]),
            "by_shortfall": group_summary(cohort, lambda r: r["shortfall_bucket"]),
            "by_threshold": group_summary(cohort, lambda r: r["threshold_bucket"]),
            "by_route": group_summary(cohort, lambda r: r["route"]),
            "by_asset_side_price": group_summary(
                cohort, lambda r: f"{r['asset_side']}|{r['price_bucket']}"
            ),
            "by_asset_side_tte": group_summary(
                cohort, lambda r: f"{r['asset_side']}|{r['tte_bucket']}"
            ),
            "by_asset_side_shortfall": group_summary(
                cohort, lambda r: f"{r['asset_side']}|{r['shortfall_bucket']}"
            ),
            "by_asset_side_threshold": group_summary(
                cohort, lambda r: f"{r['asset_side']}|{r['threshold_bucket']}"
            ),
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", nargs="+", required=True)
    parser.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    parser.add_argument("--out", required=True)
    parser.add_argument("--label", default="unlabeled")
    parser.add_argument(
        "--thresholds",
        default="0,0.25,0.5,0.75,1.0,1.25,1.5,1.75",
        help="Comma-separated candidate positive-net-edge floors in cents.",
    )
    parser.add_argument(
        "--routes",
        default="",
        help=(
            "Optional comma-separated route allowlist (for example 'taker'). "
            "Route mixing is not cosmetic here: maker/maker_bid passes use "
            "different fee economics and their counterfactuals are not "
            "evidence for executable taker threshold relief."
        ),
    )
    parser.add_argument(
        "--min-ts",
        type=float,
        default=None,
        help="Optional epoch-second lower bound applied before first-opportunity selection.",
    )
    parser.add_argument(
        "--max-ts",
        type=float,
        default=None,
        help="Optional epoch-second upper bound applied before first-opportunity selection.",
    )
    args = parser.parse_args()

    started = time.time()
    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    outcomes = load_outcomes(args.settlements)
    rows, meta = load_edge_rows(args.rows, outcomes)
    unfiltered_rows = len(rows)
    route_allowlist = {
        x.strip() for x in args.routes.split(",") if x.strip()
    }
    if route_allowlist:
        rows = [r for r in rows if r["route"] in route_allowlist]
    if args.min_ts is not None:
        rows = [r for r in rows if r["ts"] >= float(args.min_ts)]
    if args.max_ts is not None:
        rows = [r for r in rows if r["ts"] <= float(args.max_ts)]
    result = {
        "meta": {
            **meta,
            "label": args.label,
            "row_files": args.rows,
            "settlements": args.settlements,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "thresholds_c": thresholds,
            "route_allowlist": sorted(route_allowlist),
            "min_ts_filter": args.min_ts,
            "max_ts_filter": args.max_ts,
            "edge_rows_before_analysis_filters": unfiltered_rows,
            "edge_rows_after_analysis_filters": len(rows),
            "unit": "first qualifying subthreshold positive-edge opportunity per ticker+side",
            "counterfactual": "fill at logged executable price, hold to settlement, subtract logged entry fee",
            "elapsed_s": round(time.time() - started, 1),
        },
        "thresholds": analyze(rows, thresholds),
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    print(
        f"wrote {args.out}: edge_rows={len(rows)} thresholds={thresholds} "
        f"elapsed={time.time() - started:.1f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
