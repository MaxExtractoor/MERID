#!/usr/bin/env python
"""Measure whether the no-positive-executable-edge gate is over-conservative.

The dominant rejection in the 15m stream is ``no_positive_executable_edge``.
Most of those rows are not opportunities at all (the raw gross edge is also
non-positive).  This analyzer isolates the smaller population with positive
*gross* model edge but negative *net* edge after fees/reserves, then asks:
if we relieved the reserve/cost burden by X cents, what cohort would be
admitted and how would it have settled?

Counterfactual caveat: fill at the logged executable price, hold to
settlement, subtract only the logged entry fee.  This is optimistic for
resting/passive routes because queue position, partial fills, missed fills,
and post-fill adverse selection are not modeled.  Positive results are a
necessary screen, not proof of live profitability.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo

    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    _ET = None

NUM = rb"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"


def _str_pat(field: str) -> re.Pattern[bytes]:
    return re.compile(rb'"' + field.encode() + rb'":\s*(?:"([^"]*)"|null)')


def _num_pat(field: str) -> re.Pattern[bytes]:
    return re.compile(rb'"' + field.encode() + rb'":\s*(null|' + NUM + rb')')


STR_FIELDS = (
    "event_ts_utc", "ticker", "asset", "side", "reject_reason",
    "canonical_reason", "entry_price_basis", "route", "decision_id",
)
NUM_FIELDS = (
    "net_edge", "gross_edge", "executable_price_cents", "held_price_cents",
    "fee_cents", "edge_threshold", "dynamic_threshold", "model_p_selected",
    "risk_reserve_cents", "exit_cost_reserve_cents",
    "adverse_selection_reserve_cents",
)
STR_RE = {f: _str_pat(f) for f in STR_FIELDS}
NUM_RE = {f: _num_pat(f) for f in NUM_FIELDS}
REASON_RE = STR_RE["reject_reason"]
GROSS_RE = NUM_RE["gross_edge"]
NET_RE = NUM_RE["net_edge"]

TICKER_RE = re.compile(
    r"^KX[A-Z]+15M-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})-\d+"
)
MONTHS = {m: i + 1 for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
)}


def expiry_epoch_et(ticker: str) -> float | None:
    m = TICKER_RE.match(ticker or "")
    if not m or _ET is None:
        return None
    yy, mon, dd, hh, mm = m.groups()
    try:
        dt = datetime(
            2000 + int(yy), MONTHS[mon], int(dd), int(hh), int(mm),
            tzinfo=_ET,
        )
        return dt.timestamp()
    except Exception:
        return None


def _s(pat: re.Pattern[bytes], buf: bytes) -> str | None:
    m = pat.search(buf)
    if not m or m.group(1) is None:
        return None
    return m.group(1).decode("utf-8", "replace")


def _n(pat: re.Pattern[bytes], buf: bytes) -> float | None:
    m = pat.search(buf)
    if not m or m.group(1) is None or m.group(1) == b"null":
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _ts_iso_to_epoch(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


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
    if edge_c < 2.0:
        return "1.0-2.0"
    if edge_c < 4.0:
        return "2.0-4.0"
    return "gte4.0"


def deficit_bucket(deficit_c: float) -> str:
    if deficit_c < 0.5:
        return "0.0-0.5"
    if deficit_c < 1.0:
        return "0.5-1.0"
    if deficit_c < 2.0:
        return "1.0-2.0"
    if deficit_c < 4.0:
        return "2.0-4.0"
    return "gte4.0"


def burden_bucket(burden_c: float) -> str:
    if burden_c < 1.0:
        return "lt1.0"
    if burden_c < 2.0:
        return "1.0-2.0"
    if burden_c < 3.0:
        return "2.0-3.0"
    if burden_c < 5.0:
        return "3.0-5.0"
    return "gte5.0"


def summarize(rows: list[dict], bootstrap_iters: int = 2000) -> dict:
    if not rows:
        return {"n": 0}
    cfs = [r["cf_c"] for r in rows]
    wins = sum(1 for r in rows if r["won"])
    by_market: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        by_market[row["ticker"]].append(row["cf_c"])
    market_means = [statistics.mean(vals) for vals in by_market.values()]
    out = {
        "n": len(rows),
        "markets": len(market_means),
        "winrate": round(wins / len(rows), 4),
        "mean_cf_c": round(statistics.mean(cfs), 3),
        "median_cf_c": round(statistics.median(cfs), 3),
        "total_cf_c": round(sum(cfs), 1),
        "mean_price_c": round(statistics.mean(r["price_c"] for r in rows), 2),
        "mean_gross_edge_c": round(statistics.mean(r["gross_edge_c"] for r in rows), 3),
        "mean_net_edge_c": round(statistics.mean(r["net_edge_c"] for r in rows), 3),
        "mean_deficit_c": round(statistics.mean(r["deficit_c"] for r in rows), 3),
        "mean_cost_burden_c": round(statistics.mean(r["cost_burden_c"] for r in rows), 3),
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


def group_summary(rows, keyfn) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[str(keyfn(row))].append(row)
    return {key: summarize(grouped[key]) for key in sorted(grouped)}


def scan_rows(paths: list[str], outcomes: dict[str, int]) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    counts: Counter = Counter()
    total_lines = 0
    min_ts = None
    max_ts = None
    for path in paths:
        with open(path, "rb", buffering=1024 * 1024) as fh:
            for line in fh:
                total_lines += 1
                reason = _s(REASON_RE, line)
                if reason != "no_positive_executable_edge":
                    continue
                counts["no_positive_executable_edge"] += 1
                gross = _n(GROSS_RE, line)
                net = _n(NET_RE, line)
                if gross is None or net is None:
                    counts["missing_edge"] += 1
                    continue
                if net >= 0.0:
                    counts["unexpected_nonnegative_net"] += 1
                    continue
                if gross <= 0.0:
                    counts["nonpositive_gross"] += 1
                    continue
                counts["positive_gross_negative_net"] += 1
                row = {}
                for f in STR_FIELDS:
                    row[f] = _s(STR_RE[f], line)
                for f in NUM_FIELDS:
                    row[f] = _n(NUM_RE[f], line)
                ticker = row.get("ticker")
                side = row.get("side")
                asset = str(row.get("asset") or "").upper()
                resolved = outcomes.get(ticker)
                if not ticker or side not in ("yes", "no") or resolved is None:
                    counts["skipped_identity_or_unsettled"] += 1
                    continue
                price = row.get("executable_price_cents") or row.get("held_price_cents")
                ts = _ts_iso_to_epoch(row.get("event_ts_utc"))
                if price is None or ts is None or not (1.0 <= float(price) <= 99.0):
                    counts["skipped_bad_price_ts"] += 1
                    continue
                exp = expiry_epoch_et(ticker)
                tte = (exp - ts) if exp else None
                gross_c = float(gross) * 100.0
                net_c = float(net) * 100.0
                won = (side == "yes") == bool(resolved)
                fee = float(row.get("fee_cents") or 0.0)
                rows.append({
                    "ticker": ticker,
                    "asset": asset,
                    "side": side,
                    "asset_side": f"{asset}-{side.upper()}",
                    "ts": ts,
                    "price_c": float(price),
                    "gross_edge_c": gross_c,
                    "net_edge_c": net_c,
                    "deficit_c": -net_c,
                    "cost_burden_c": gross_c - net_c,
                    "fee_c": fee,
                    "route": row.get("route") or "unknown",
                    "entry_price_basis": row.get("entry_price_basis") or "unknown",
                    "tte_s": tte,
                    "price_bucket": price_bucket(float(price)),
                    "tte_bucket": tte_bucket(tte),
                    "gross_edge_bucket": edge_bucket(gross_c),
                    "deficit_bucket": deficit_bucket(-net_c),
                    "burden_bucket": burden_bucket(gross_c - net_c),
                    "won": won,
                    "cf_c": (100.0 if won else 0.0) - float(price) - fee,
                })
                min_ts = ts if min_ts is None else min(min_ts, ts)
                max_ts = ts if max_ts is None else max(max_ts, ts)
    rows.sort(key=lambda r: r["ts"])
    return rows, {
        "total_lines": total_lines,
        "counts": dict(counts),
        "rows": len(rows),
        "min_ts": min_ts,
        "max_ts": max_ts,
        "min_ts_utc": datetime.fromtimestamp(min_ts, timezone.utc).isoformat() if min_ts else None,
        "max_ts_utc": datetime.fromtimestamp(max_ts, timezone.utc).isoformat() if max_ts else None,
    }


def first_under_relief(rows: list[dict], relief_c: float) -> list[dict]:
    """First row each market-side would emit if costs fell by relief_c.

    A row becomes positive-net when its deficit (-net_edge) is strictly below
    the relief.  Equality is treated as not positive because the production
    gate requires positive executable edge, not merely nonnegative edge.
    """
    chosen: dict[tuple[str, str], dict] = {}
    for row in rows:
        if row["deficit_c"] >= relief_c - 1e-9:
            continue
        key = (row["ticker"], row["side"])
        if key not in chosen:
            chosen[key] = row
    return list(chosen.values())


def analyze(rows: list[dict], reliefs: list[float]) -> dict:
    out = {}
    for relief in reliefs:
        cohort = first_under_relief(rows, relief)
        key = f"{relief:.2f}"
        out[key] = {
            "overall": summarize(cohort),
            "by_side": group_summary(cohort, lambda r: r["side"]),
            "by_asset_side": group_summary(cohort, lambda r: r["asset_side"]),
            "by_price": group_summary(cohort, lambda r: r["price_bucket"]),
            "by_tte": group_summary(cohort, lambda r: r["tte_bucket"]),
            "by_gross_edge": group_summary(cohort, lambda r: r["gross_edge_bucket"]),
            "by_deficit": group_summary(cohort, lambda r: r["deficit_bucket"]),
            "by_cost_burden": group_summary(cohort, lambda r: r["burden_bucket"]),
            "by_route": group_summary(cohort, lambda r: r["route"]),
            "by_asset_side_price": group_summary(cohort, lambda r: f"{r['asset_side']}|{r['price_bucket']}"),
            "by_asset_side_tte": group_summary(cohort, lambda r: f"{r['asset_side']}|{r['tte_bucket']}"),
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", nargs="+", required=True)
    parser.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    parser.add_argument("--out", required=True)
    parser.add_argument("--label", default="unlabeled")
    parser.add_argument("--reliefs", default="0.25,0.5,1.0,1.5,2.0,3.0,4.0")
    args = parser.parse_args()

    started = time.time()
    outcomes = load_outcomes(args.settlements)
    rows, meta = scan_rows(args.files, outcomes)
    reliefs = [float(x) for x in args.reliefs.split(",") if x.strip()]
    result = {
        "meta": {
            **meta,
            "label": args.label,
            "files": args.files,
            "settlements": args.settlements,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "reliefs_c": reliefs,
            "unit": "first positive-gross/negative-net row per ticker+side admitted under each reserve relief",
            "counterfactual": "fill at logged executable price, hold to settlement, subtract logged entry fee",
            "elapsed_s": round(time.time() - started, 1),
        },
        "reliefs": analyze(rows, reliefs),
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    print(
        f"wrote {args.out}: rows={len(rows)} reliefs={reliefs} elapsed={time.time() - started:.1f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
