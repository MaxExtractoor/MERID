#!/usr/bin/env python
"""Measure counterfactual opportunity cost of orbiter/evidence vetoes.

Primary cohort: positive-net taker/ask rejected candidates.  The
counterfactual is deliberately simple and conservative in route selection but
optimistic in execution: one contract, immediate fill at the logged executable
price, hold to settlement, subtract the logged entry fee.  It is a measurement
screen, not a promise of realized live PnL.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

EVIDENCE_REASON_EXACT = {
    "challenge_insufficient",
    "soft_penalty_insufficient",
    "matching_toxic_cell",
}
ORBITER_NEEDLE = b"strike_orbiter"
EVIDENCE_NEEDLES = tuple(
    x.encode() for x in sorted(EVIDENCE_REASON_EXACT)
) + (b"evidence_escape_",)


def parse_ts(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def iso_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()


def fnum(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_reason(reason: Any) -> str:
    text = str(reason or "")
    return text.removesuffix("_yes").removesuffix("_no")


def evidence_family(reason: Any) -> str | None:
    base = normalize_reason(reason)
    if base in EVIDENCE_REASON_EXACT:
        return base
    if base.startswith("evidence_escape_"):
        return base
    return None


def orbiter_family(reject_reason: Any) -> str | None:
    text = str(reject_reason or "")
    if not text.startswith("strike_orbiter"):
        return None
    return text.split("(", 1)[0]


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


def percentile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    xs = sorted(vals)
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return xs[lo] * (1.0 - frac) + xs[hi] * frac


def dist_stats(values: Iterable[Any]) -> dict[str, Any]:
    vals = sorted(float(v) for v in (fnum(x) for x in values) if v is not None)
    if not vals:
        return {"n": 0}
    return {
        "n": len(vals),
        "mean": round(statistics.mean(vals), 2),
        "median": round(statistics.median(vals), 2),
        "p25": round(percentile(vals, 0.25) or 0.0, 2),
        "p75": round(percentile(vals, 0.75) or 0.0, 2),
        "p10": round(percentile(vals, 0.10) or 0.0, 2),
        "p90": round(percentile(vals, 0.90) or 0.0, 2),
        "min": round(vals[0], 2),
        "max": round(vals[-1], 2),
    }


def bootstrap_market_ci(rows: list[dict[str, Any]], iters: int = 2000) -> dict[str, Any]:
    by_market: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        by_market[str(row["ticker"])].append(float(row["cf_c"]))
    groups = list(by_market.values())
    if len(groups) < 15:
        return {}
    sums = [sum(group) for group in groups]
    counts = [len(group) for group in groups]
    try:
        import numpy as np

        sums_arr = np.asarray(sums, dtype=float)
        counts_arr = np.asarray(counts, dtype=float)
        rng = np.random.default_rng(42)
        idx = rng.integers(0, len(groups), size=(iters, len(groups)))
        means_arr = sums_arr[idx].sum(axis=1) / counts_arr[idx].sum(axis=1)
        means_arr.sort()
        means = means_arr.tolist()
    except Exception:
        rng = random.Random(42)
        means = []
        for _ in range(iters):
            sampled = [rng.randrange(len(groups)) for _ in groups]
            means.append(
                sum(sums[i] for i in sampled) / sum(counts[i] for i in sampled)
            )
        means.sort()
    return {
        "ci_lo": round(means[int(0.025 * iters)], 2),
        "ci_hi": round(means[int(0.975 * iters)], 2),
        "p_cf_le_0": round(sum(1 for x in means if x <= 0.0) / iters, 3),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    cfs = [float(r["cf_c"]) for r in rows]
    positive = [x for x in cfs if x > 0.0]
    negative = [x for x in cfs if x < 0.0]
    out: dict[str, Any] = {
        "n": len(rows),
        "markets": len({r["ticker"] for r in rows}),
        "distinct_utc_days": len({iso_day(float(r["ts"])) for r in rows}),
        "wins": len(positive),
        "losses": len(negative),
        "winrate": round(len(positive) / len(rows), 4),
        "missed_win_pnl_c": round(sum(positive), 1),
        "prevented_loss_c": round(-sum(negative), 1),
        "net_cf_c": round(sum(cfs), 1),
        "mean_cf_c": round(statistics.mean(cfs), 3),
        "median_cf_c": round(statistics.median(cfs), 3),
        "mean_price_c": round(statistics.mean(float(r["price_c"]) for r in rows), 2),
        "mean_net_edge_c": round(statistics.mean(float(r["net_edge_c"]) for r in rows), 3),
        "mean_gross_edge_c": round(statistics.mean(float(r["gross_edge_c"]) for r in rows), 3),
    }
    out.update(bootstrap_market_ci(rows))
    return out


def group_summary(rows: list[dict[str, Any]], keyfn) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[str(keyfn(row))].append(row)
    return {key: summarize(groups[key]) for key in sorted(groups)}


def price_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for side in ("yes", "no"):
        side_rows = [r for r in rows if r["side"] == side]
        out[f"{side}_rows"] = {
            "n": len(side_rows),
            "executable_price": dist_stats(r.get("price_c") for r in side_rows),
            "yes_price": dist_stats(r.get("yes_price_c") for r in side_rows),
            "no_price": dist_stats(r.get("no_price_c") for r in side_rows),
        }
    return out


def first_per_market_side(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    first: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: float(r["ts"])):
        first.setdefault((str(row["ticker"]), str(row["side"])), row)
    return list(first.values())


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


def compact_row(rec: dict[str, Any], outcomes: dict[str, int], counts: Counter) -> dict[str, Any] | None:
    side = rec.get("side")
    if side not in ("yes", "no"):
        counts["skip_bad_side"] += 1
        return None
    net = fnum(rec.get("net_edge"))
    if net is None or net <= 0.0:
        counts["skip_nonpositive_net"] += 1
        return None
    ticker = rec.get("ticker")
    resolved = outcomes.get(str(ticker))
    price = fnum(rec.get("executable_price_cents"))
    if price is None:
        price = fnum(rec.get("held_price_cents"))
    if not ticker or resolved is None or price is None or not (1.0 <= price <= 99.0):
        counts["skip_unsettled_or_bad_price"] += 1
        return None
    ts = parse_ts(rec.get("event_ts_utc"))
    if ts is None:
        counts["skip_bad_ts"] += 1
        return None
    sv = (rec.get("side_verdicts") or {}).get(side)
    if not isinstance(sv, dict):
        sv = {}
    fee = fnum(rec.get("fee_cents")) or 0.0
    won = (side == "yes") == bool(resolved)
    cf = (100.0 if won else 0.0) - price - fee
    terminal = str(rec.get("reject_reason") or "")
    decision = str(sv.get("admission_decision") or "").lower() or None
    ev_reason = evidence_family(sv.get("admission_reason")) if decision == "blocked" else None
    if decision is None and evidence_family(sv.get("admission_reason")):
        counts["evidence_decision_missing"] += 1
    gross = (fnum(rec.get("gross_edge")) or 0.0) * 100.0
    tte = fnum(rec.get("tte_seconds"))
    return {
        "event_ts_utc": rec.get("event_ts_utc"),
        "ts": ts,
        "day": iso_day(ts),
        "decision_id": rec.get("decision_id"),
        "asset": str(rec.get("asset") or "").upper(),
        "asset_side": f"{str(rec.get('asset') or '').upper()}-{side.upper()}",
        "ticker": str(ticker),
        "side": side,
        "route": rec.get("route"),
        "entry_price_basis": rec.get("entry_price_basis"),
        "price_c": price,
        "yes_price_c": fnum(rec.get("yes_price_cents")),
        "no_price_c": fnum(rec.get("no_price_cents")),
        "gross_edge_c": gross,
        "net_edge_c": net * 100.0,
        "threshold_c": (fnum(rec.get("dynamic_threshold") or rec.get("edge_threshold")) or 0.0) * 100.0,
        "fee_c": fee,
        "tte_s": tte,
        "tte_bucket": tte_bucket(tte),
        "price_bucket": price_bucket(price),
        "reject_reason": terminal,
        "canonical_reason": rec.get("canonical_reason"),
        "quote_state": rec.get("quote_state"),
        "quote_age_ms": fnum(rec.get("quote_age_ms")),
        "depth_for_quantity_cc": fnum(rec.get("depth_for_quantity_cc")),
        "intended_quantity": fnum(rec.get("intended_quantity")),
        "spot_price": fnum(rec.get("spot_price")),
        "strike_price": fnum(rec.get("strike_price")),
        "orbiter_family": orbiter_family(terminal),
        "evidence_reason": ev_reason,
        "evidence_verdict": sv.get("evidence_verdict"),
        "admission_verdict": sv.get("admission_verdict"),
        "admission_owner": sv.get("admission_owner"),
        "admission_decision": decision,
        "hard_safety_flag": bool(sv.get("hard_safety_flag")),
        "central_net_ev_cents": fnum(sv.get("central_net_ev_cents")),
        "conservative_net_ev_cents": fnum(sv.get("conservative_net_ev_cents")),
        "won": won,
        "cf_c": cf,
    }


def writer_required_lag_s(url: str) -> float | None:
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        value = payload.get("oldest_required_age_s")
        return float(value) if value is not None else 0.0
    except Exception:
        return None


def scan(paths: list[str], outcomes: dict[str, int], args) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    counts: Counter = Counter()
    seen: set[tuple[Any, ...]] = set()
    min_ts = None
    max_ts = None
    total_lines = 0
    scan_started = time.time()
    for path in paths:
        last_yield_bytes = 0
        bytes_read = 0
        with open(path, "rb", buffering=1024 * 1024) as fh:
            for line in fh:
                total_lines += 1
                bytes_read += len(line)
                if bytes_read - last_yield_bytes >= 16 * 1024 * 1024:
                    if args.throttle_ms_per_16mb > 0:
                        time.sleep(args.throttle_ms_per_16mb / 1000.0)
                    if args.writer_health_url:
                        lag = writer_required_lag_s(args.writer_health_url)
                        if lag is None:
                            time.sleep(1.0)
                        elif lag > args.writer_pause_lag_s:
                            while True:
                                time.sleep(2.0)
                                lag = writer_required_lag_s(args.writer_health_url)
                                if lag is None:
                                    time.sleep(1.0)
                                    break
                                if lag <= args.writer_resume_lag_s:
                                    break
                    last_yield_bytes = bytes_read
                if (
                    b'"route": "taker"' not in line
                    or b'"entry_price_basis": "ask"' not in line
                    or b'"net_edge":' not in line
                    or b'"net_edge": -' in line
                ):
                    counts["prefilter_route_basis_net"] += 1
                    continue
                if args.orbiter_only:
                    if ORBITER_NEEDLE not in line:
                        counts["prefilter_no_target_needle"] += 1
                        continue
                elif ORBITER_NEEDLE not in line and not any(n in line for n in EVIDENCE_NEEDLES):
                    counts["prefilter_no_target_needle"] += 1
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    counts["json_error"] += 1
                    continue
                row = compact_row(rec, outcomes, counts)
                if row is None:
                    continue
                dedupe_key = (
                    row["decision_id"], row["event_ts_utc"], row["ticker"],
                    row["side"], row["route"],
                )
                if dedupe_key in seen:
                    counts["exact_duplicate_rows"] += 1
                    continue
                seen.add(dedupe_key)
                if not row["orbiter_family"] and not row["evidence_reason"]:
                    counts["parsed_no_selected_side_target_veto"] += 1
                    continue
                rows.append(row)
                min_ts = row["ts"] if min_ts is None else min(min_ts, row["ts"])
                max_ts = row["ts"] if max_ts is None else max(max_ts, row["ts"])
    rows.sort(key=lambda r: float(r["ts"]))
    return rows, {
        "total_lines": total_lines,
        "counts": dict(counts),
        "rows_extracted": len(rows),
        "min_ts_utc": datetime.fromtimestamp(min_ts, timezone.utc).isoformat() if min_ts else None,
        "max_ts_utc": datetime.fromtimestamp(max_ts, timezone.utc).isoformat() if max_ts else None,
        "scan_elapsed_s": round(time.time() - scan_started, 1),
    }


def cohort_labels(row: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    orb = row.get("orbiter_family")
    ev = row.get("evidence_reason")
    if orb:
        labels.extend(["terminal_orbiter_any", f"orbiter:{orb}"])
    if ev:
        labels.extend(["evidence_veto_any", f"evidence:{ev}"])
    if orb and ev:
        labels.append("overlap_orbiter_and_evidence")
    if orb and not ev:
        labels.append("orbiter_without_evidence_veto")
    if ev and not orb:
        labels.append("evidence_veto_without_terminal_orbiter")
    if orb or ev:
        labels.append("targeted_union")
    return labels


def top_counter(rows: list[dict[str, Any]], key: str, limit: int = 12) -> dict[str, int]:
    return dict(Counter(str(r.get(key) or "") for r in rows).most_common(limit))


def analyze(rows: list[dict[str, Any]]) -> dict[str, Any]:
    cohort_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        for label in cohort_labels(row):
            cohort_rows[label].append(row)
    out: dict[str, Any] = {}
    for label in sorted(cohort_rows):
        evals = cohort_rows[label]
        first = first_per_market_side(evals)
        out[label] = {
            "first_per_market_side": summarize(first),
            "all_positive_edge_evaluations": summarize(evals),
            "dedupe_ratio": round(len(first) / len(evals), 4) if evals else None,
            "price_stats_first": price_stats(first),
            "by_side": group_summary(first, lambda r: r["side"]),
            "by_price_bucket": group_summary(first, lambda r: r["price_bucket"]),
            "by_tte_bucket": group_summary(first, lambda r: r["tte_bucket"]),
            "by_asset_side": group_summary(first, lambda r: r["asset_side"]),
            "by_day": group_summary(first, lambda r: r["day"]),
            "top_terminal_reasons": top_counter(first, "reject_reason"),
            "top_evidence_verdicts": top_counter(first, "evidence_verdict"),
            "top_quote_states": top_counter(first, "quote_state"),
        }
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", nargs="+", required=True)
    ap.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    ap.add_argument("--out", required=True)
    ap.add_argument("--rows-out", default=None)
    ap.add_argument("--label", default="unlabeled")
    ap.add_argument("--low-io", action="store_true")
    ap.add_argument("--orbiter-only", action="store_true")
    ap.add_argument("--throttle-ms-per-16mb", type=float, default=0.0)
    ap.add_argument("--writer-health-url", default=None)
    ap.add_argument("--writer-pause-lag-s", type=float, default=120.0)
    ap.add_argument("--writer-resume-lag-s", type=float, default=60.0)
    args = ap.parse_args()

    if args.low_io:
        try:
            import psutil

            psutil.Process().ionice(psutil.IOPRIO_LOW)
        except Exception:
            pass

    started = time.time()
    outcomes = load_outcomes(args.settlements)
    rows, scan_meta = scan(args.files, outcomes, args)
    result = {
        "meta": {
            **scan_meta,
            "label": args.label,
            "files": args.files,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "route_filter": "taker",
            "entry_price_basis_filter": "ask",
            "positive_edge_filter": "net_edge > 0 (logged conservative executable net edge)",
            "unit": "first positive-net taker/ask vetoed opportunity per ticker+side; one contract",
            "counterfactual": "immediate fill at logged executable ask, hold to settlement, subtract logged entry fee",
            "nonadditivity": "per-gate cohorts overlap; use targeted_union and mutually exclusive decomposition before adding outcomes",
            "hidden_orbiter_caveat": "orbiter is visible here when it is the terminal reject_reason; concurrent orbiter hidden behind an earlier terminal reason is not recoverable from these rejection rows",
            "elapsed_s": round(time.time() - started, 1),
        },
        "cohorts": analyze(rows),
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
