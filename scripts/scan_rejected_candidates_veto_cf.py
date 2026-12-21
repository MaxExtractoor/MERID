#!/usr/bin/env python
"""One-pass extractor over logs/rejected_candidates.jsonl* for the
veto-relaxation counterfactual study.

The rotated stream covers ~3 days (Dec 18 15:13 -> present) of every
rejected candidate with per-row veto identity (reject_reason /
canonical_reason / structural_subreason), edge economics, executable
price, fees, and spot/strike context.  Sequential-read friendly — the
decision spine is not (fat rows, random page reads on the spindle).

Keeps every row with positive net edge (the relaxation-relevant
population) plus a full row-count census by reason for population
context.  Output rows are flattened compact jsonl for the analysis pass.

Usage:
    py -3 scripts/scan_rejected_candidates_veto_cf.py \
        --out reports/veto_cf_positive_rows.jsonl \
        --counts reports/veto_cf_counts.json
"""
from __future__ import annotations

import argparse
import json
import re
import time
from collections import Counter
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
    "canonical_reason", "structural_subreason", "quote_state",
    "entry_price_basis", "route", "decision_id", "price_bucket",
)
NUM_FIELDS = (
    "net_edge", "gross_edge", "executable_price_cents", "held_price_cents",
    "fee_cents", "edge_threshold", "dynamic_threshold", "model_p_selected",
    "fair_probability", "spot_price", "strike_price", "depth_for_quantity_cc",
    "intended_quantity", "pi_star", "min_p_selected", "no_price_cents",
    "risk_reserve_cents", "exit_cost_reserve_cents",
    "adverse_selection_reserve_cents",
)
STR_RE = {f: _str_pat(f) for f in STR_FIELDS}
NUM_RE = {f: _num_pat(f) for f in NUM_FIELDS}
NET_EDGE_RE = NUM_RE["net_edge"]
REASON_RE = STR_RE["reject_reason"]

TICKER_RE = re.compile(
    r"^KX[A-Z]+15M-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})-\d+"
)
MONTHS = {m: i + 1 for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
)}


def expiry_epoch_et(ticker: str) -> float | None:
    """Parse Kalshi 15m ticker close time (encoded in US/Eastern)."""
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--counts", required=True)
    ap.add_argument(
        "--files",
        nargs="+",
        default=[
            "logs/rejected_candidates.jsonl.20261219-131335",
            "logs/rejected_candidates.jsonl.20261220-104012",
            "logs/rejected_candidates.jsonl.20261221-083956",
            "logs/rejected_candidates.jsonl",
        ],
    )
    args = ap.parse_args()

    t0 = time.time()
    counts: Counter = Counter()
    canon_counts: Counter = Counter()
    coinflip_total = 0
    total_lines = 0
    kept = 0
    edge_min, edge_max = 1e18, -1e18
    sample_rows = []

    with open(args.out, "w", buffering=1024 * 1024) as out:
        for path in args.files:
            print(f"scanning {path} ...", flush=True)
            try:
                fh = open(path, "rb", buffering=1024 * 1024)
            except OSError as e:
                print(f"  skip: {e}", flush=True)
                continue
            with fh:
                for line in fh:
                    total_lines += 1
                    reason = _s(REASON_RE, line)
                    if reason:
                        counts[reason] += 1
                        if "coinflip" in reason:
                            coinflip_total += 1
                    ne = _n(NET_EDGE_RE, line)
                    if ne is None or ne <= 0:
                        continue
                    # positive-edge row: full extraction
                    row = {}
                    for f in STR_FIELDS:
                        row[f] = _s(STR_RE[f], line)
                    for f in NUM_FIELDS:
                        row[f] = _n(NUM_RE[f], line)
                    ts = _ts_iso_to_epoch(row.get("event_ts_utc"))
                    row["ts"] = ts
                    exp = expiry_epoch_et(row.get("ticker") or "")
                    row["tte_s"] = (exp - ts) if (exp and ts) else None
                    if row.get("canonical_reason"):
                        canon_counts[row["canonical_reason"]] += 1
                    edge_min = min(edge_min, ne)
                    edge_max = max(edge_max, ne)
                    if len(sample_rows) < 5:
                        sample_rows.append(dict(row))
                    out.write(json.dumps(row, separators=(",", ":")) + "\n")
                    kept += 1
            print(
                f"  done {path}: lines={total_lines}, kept={kept}, "
                f"{time.time() - t0:.0f}s elapsed",
                flush=True,
            )

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_lines": total_lines,
        "positive_edge_rows_kept": kept,
        "coinflip_reason_lines": coinflip_total,
        "net_edge_units_check": {"min": edge_min, "max": edge_max},
        "top_reject_reasons": counts.most_common(60),
        "positive_edge_canonical": canon_counts.most_common(20),
        "elapsed_s": round(time.time() - t0, 1),
        "sample_rows": sample_rows,
    }
    with open(args.counts, "w") as f:
        json.dump(summary, f, indent=1)
    print(
        f"SCAN COMPLETE: {total_lines} lines, {kept} positive-edge rows "
        f"in {time.time() - t0:.0f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
