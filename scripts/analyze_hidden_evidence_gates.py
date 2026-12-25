#!/usr/bin/env python
"""Counterfactual audit for evidence-gate blocks hidden inside side_verdicts.

The terminal rejected-candidates reason is economics-first.  Consequently a
candidate can be reported as ``yes_edge_below_threshold`` while the side's
own admission verdict simultaneously says ``matching_toxic_cell`` or
``evidence_escape_mid_band_margin``.  The ordinary per-terminal-reason veto
audit therefore under-measures those caps.  This scanner extracts the nested
selected-side verdicts and evaluates the first positive-net opportunity per
market+side+gate, hold-to-settlement at the logged executable price.

Counterfactual caveat: same as the other rejection-stream audits — quoted
executable-price fill, no queue/missed-fill model, entry fee only.  Treat
positive results as a screen for bounded measurement, not proof of live PnL.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

TARGET_REASONS = (
    "evidence_escape_mid_band_margin",
    "evidence_escape_price_below_floor",
    "evidence_escape_knife_edge",
    "evidence_escape_late_window",
    "evidence_escape_counter_move",
    "evidence_escape_bookflow",
    "matching_toxic_cell",
    "soft_penalty_insufficient",
    "challenge_insufficient",
    "evidence_escape_mid_band_margin_yes",
    "evidence_escape_mid_band_margin_no",
)
NEEDLES = tuple(x.encode() for x in TARGET_REASONS)


def load_outcomes(path: str) -> dict[str, int]:
    out: dict[str, int] = {}
    with open(path, "rb") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("ticker") and row.get("resolved_yes") in (0, 1):
                out[str(row["ticker"])] = int(row["resolved_yes"])
    return out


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


def gross_bucket(g: float) -> str:
    if g < 1:
        return "0-1"
    if g < 2:
        return "1-2"
    if g < 4:
        return "2-4"
    return "gte4"


def netmargin_bucket(m: float) -> str:
    """Net edge minus dynamic threshold, in cents."""
    if m < -2:
        return "lt-2"
    if m < -1:
        return "-2--1"
    if m < 0:
        return "-1-0"
    if m < 1:
        return "0-1"
    return "gte1"


def summarize(rows: list[dict], iters: int = 1000) -> dict:
    if not rows:
        return {"n": 0}
    cfs = [r["cf_c"] for r in rows]
    by_market: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        by_market[row["ticker"]].append(row["cf_c"])
    vals = [statistics.mean(v) for v in by_market.values()]
    out = {
        "n": len(rows),
        "markets": len(vals),
        "winrate": round(sum(r["won"] for r in rows) / len(rows), 4),
        "mean_cf_c": round(statistics.mean(cfs), 3),
        "median_cf_c": round(statistics.median(cfs), 3),
        "total_cf_c": round(sum(cfs), 1),
        "mean_price_c": round(statistics.mean(r["price_c"] for r in rows), 2),
        "mean_gross_edge_c": round(statistics.mean(r["gross_edge_c"] for r in rows), 3),
        "mean_net_edge_c": round(statistics.mean(r["net_edge_c"] for r in rows), 3),
        "mean_thr_c": round(statistics.mean(r["thr_c"] for r in rows if r["thr_c"] is not None), 3)
        if any(r["thr_c"] is not None for r in rows)
        else None,
    }
    if len(vals) >= 15:
        try:
            import numpy as np

            arr = np.asarray(vals, dtype=float)
            rng = np.random.default_rng(42)
            idx = rng.integers(0, len(vals), size=(iters, len(vals)))
            means_arr = arr[idx].mean(axis=1)
            means_arr.sort()
            means = means_arr.tolist()
        except Exception:
            rng = random.Random(42)
            means = []
            for _ in range(iters):
                means.append(sum(vals[rng.randrange(len(vals))] for _ in vals) / len(vals))
            means.sort()
        out.update(
            ci_lo=round(means[int(0.025 * iters)], 2),
            ci_hi=round(means[int(0.975 * iters)], 2),
            p_cf_le_0=round(sum(1 for x in means if x <= 0.0) / iters, 3),
        )
    return out


def group_summary(rows: list[dict], keyfn) -> dict[str, dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        groups[str(keyfn(row))].append(row)
    return {key: summarize(groups[key]) for key in sorted(groups)}


def scan(paths: list[str], outcomes: dict[str, int]) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    counts: Counter = Counter()
    total_lines = 0
    min_ts = None
    max_ts = None
    for path in paths:
        with open(path, "rb", buffering=1024 * 1024) as fh:
            for line in fh:
                total_lines += 1
                if not any(n in line for n in NEEDLES):
                    continue
                counts["lines_with_target_needle"] += 1
                try:
                    rec = json.loads(line)
                except Exception:
                    counts["json_error"] += 1
                    continue
                side = rec.get("side")
                svs = rec.get("side_verdicts")
                if side not in ("yes", "no") or not isinstance(svs, dict):
                    continue
                sv = svs.get(side)
                if not isinstance(sv, dict):
                    continue
                reason = str(sv.get("admission_reason") or "")
                if not reason:
                    continue
                base_reason = reason.removesuffix("_yes").removesuffix("_no")
                if base_reason not in {x.removesuffix("_yes").removesuffix("_no") for x in TARGET_REASONS}:
                    continue
                counts[f"reason:{base_reason}"] += 1
                ticker = rec.get("ticker")
                resolved = outcomes.get(ticker)
                price = rec.get("executable_price_cents") or rec.get("held_price_cents")
                if not ticker or resolved is None or price is None or not (1 <= float(price) <= 99):
                    counts["skipped_unsettled_or_bad_price"] += 1
                    continue
                net = float(rec.get("net_edge") or 0.0) * 100.0
                # Relaxing an evidence gate only matters when the economic
                # zero-bound is already clear.  Keep negative-net rows out of
                # the counterfactual cohort but count them for context.
                if net <= 0.0:
                    counts[f"nonpositive_net:{base_reason}"] += 1
                    continue
                gross = float(rec.get("gross_edge") or 0.0) * 100.0
                thr_raw = rec.get("dynamic_threshold") or rec.get("edge_threshold")
                thr = float(thr_raw) * 100.0 if thr_raw is not None else None
                won = (side == "yes") == bool(resolved)
                fee = float(rec.get("fee_cents") or 0.0)
                try:
                    ts = datetime.fromisoformat(str(rec.get("event_ts_utc")).replace("Z", "+00:00")).timestamp()
                except Exception:
                    counts["skipped_bad_ts"] += 1
                    continue
                min_ts = ts if min_ts is None else min(min_ts, ts)
                max_ts = ts if max_ts is None else max(max_ts, ts)
                rows.append({
                    "gate": base_reason,
                    "raw_gate": reason,
                    "terminal_reason": rec.get("reject_reason"),
                    "ticker": ticker,
                    "asset": str(rec.get("asset") or "").upper(),
                    "side": side,
                    "asset_side": f"{str(rec.get('asset') or '').upper()}-{side.upper()}",
                    "ts": ts,
                    "event_ts_utc": rec.get("event_ts_utc"),
                    "price_c": float(price),
                    "gross_edge_c": gross,
                    "net_edge_c": net,
                    "thr_c": thr,
                    "net_minus_thr_c": None if thr is None else net - thr,
                    "central_net_ev_cents": sv.get("central_net_ev_cents"),
                    "conservative_net_ev_cents": sv.get("conservative_net_ev_cents"),
                    "eff_ev_cents": sv.get("eff_ev_cents"),
                    "eff_bound_cents": sv.get("eff_bound_cents"),
                    "economics_verdict": sv.get("economics_verdict"),
                    "evidence_verdict": sv.get("evidence_verdict"),
                    "admission_verdict": sv.get("admission_verdict"),
                    "hard_safety_flag": bool(sv.get("hard_safety_flag")),
                    "route": rec.get("route") or "unknown",
                    "entry_price_basis": rec.get("entry_price_basis") or "unknown",
                    "tte_s": rec.get("tte_seconds"),
                    "price_bucket": price_bucket(float(price)),
                    "tte_bucket": tte_bucket(rec.get("tte_seconds")),
                    "gross_bucket": gross_bucket(gross),
                    "netmargin_bucket": netmargin_bucket(0.0 if thr is None else net - thr),
                    "won": won,
                    "cf_c": (100.0 if won else 0.0) - float(price) - fee,
                })
    rows.sort(key=lambda r: r["ts"])
    return rows, {
        "total_lines": total_lines,
        "counts": dict(counts),
        "rows_positive_net": len(rows),
        "min_ts_utc": datetime.fromtimestamp(min_ts, timezone.utc).isoformat() if min_ts else None,
        "max_ts_utc": datetime.fromtimestamp(max_ts, timezone.utc).isoformat() if max_ts else None,
    }


def analyze(rows: list[dict]) -> dict:
    # First row per market+side within each gate cohort.  This is the entry
    # a relaxation of that gate would actually have taken in that
    # counterfactual world.
    cohorts: dict[str, dict[tuple[str, str], dict]] = defaultdict(dict)
    for row in rows:
        key = (row["ticker"], row["side"])
        cohorts[row["gate"]].setdefault(key, row)
    out: dict[str, dict] = {}
    for gate, cohort in sorted(cohorts.items()):
        first_rows = list(cohort.values())
        adequate = [r for r in first_rows if (r["net_minus_thr_c"] or -999.0) >= 0.0]
        econ_pass = [r for r in first_rows if r.get("economics_verdict") == "PASS"]
        result = {
            "overall": summarize(first_rows),
            "adequate_net_ge_dynamic": summarize(adequate),
            "economics_verdict_pass": summarize(econ_pass),
            "by_asset_side": group_summary(first_rows, lambda r: r["asset_side"]),
            "by_price": group_summary(first_rows, lambda r: r["price_bucket"]),
            "by_tte": group_summary(first_rows, lambda r: r["tte_bucket"]),
            "by_gross": group_summary(first_rows, lambda r: r["gross_bucket"]),
            "by_netmargin": group_summary(first_rows, lambda r: r["netmargin_bucket"]),
            "by_terminal_reason": group_summary(first_rows, lambda r: r["terminal_reason"]),
            "by_route": group_summary(first_rows, lambda r: r["route"]),
        }
        out[gate] = result
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", nargs="+", required=True)
    ap.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    ap.add_argument("--out", required=True)
    ap.add_argument("--rows-out", default=None)
    ap.add_argument("--label", default="unlabeled")
    ap.add_argument(
        "--routes",
        default="",
        help=(
            "Optional comma-separated route allowlist (for example 'taker'). "
            "Do not mix maker/maker_bid counterfactuals with executable taker "
            "decisions without an explicit fill/adverse-selection model."
        ),
    )
    ap.add_argument("--min-ts", type=float, default=None)
    ap.add_argument("--max-ts", type=float, default=None)
    args = ap.parse_args()

    started = time.time()
    outcomes = load_outcomes(args.settlements)
    rows, meta = scan(args.files, outcomes)
    unfiltered_rows = len(rows)
    route_allowlist = {x.strip() for x in args.routes.split(",") if x.strip()}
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
            "files": args.files,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "unit": "first positive-net hidden-gate row per ticker+side+gate",
            "route_allowlist": sorted(route_allowlist),
            "min_ts_filter": args.min_ts,
            "max_ts_filter": args.max_ts,
            "rows_before_analysis_filters": unfiltered_rows,
            "rows_after_analysis_filters": len(rows),
            "counterfactual": "fill at logged executable price, hold to settlement, subtract logged entry fee",
            "elapsed_s": round(time.time() - started, 1),
        },
        "gates": analyze(rows),
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    if args.rows_out:
        with open(args.rows_out, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
    print(f"wrote {args.out}: rows={len(rows)} elapsed={time.time() - started:.1f}s", flush=True)


if __name__ == "__main__":
    main()
