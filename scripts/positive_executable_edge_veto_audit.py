#!/usr/bin/env python
"""Map positive executable-edge rejections to price/TTE/side/asset/veto cells.

Primary input is ``logs/decision_telemetry.jsonl*``.  Unlike
``rejected_candidates.jsonl`` (which mostly carries economics rejects), the
decision-telemetry stream carries the decision-level structural vetoes —
notably ``moneyness_coin_flip_{yes,no}`` — plus explicit per-side executable
prices, net edge, dynamic thresholds, and true shortfall.

The scanner uses bounded regex extraction instead of json.loads because each
record is large and only a small prefix of top-level fields is needed.  The
active file is read only up to its size at scan start so the reader cannot
chase the live writer indefinitely.

Realized outcome join is ticker-level ``logs/settlement_outcomes.jsonl``.
Counterfactual PnL assumes a taker fill at the logged executable ask and a
hold to settlement, net of the logged taker fee.  It is settlement-grounded
but not a fill/queue simulation.

Usage:
    py -3 scripts/positive_executable_edge_veto_audit.py
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import random
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ASSETS = ("BTC", "ETH", "SOL", "XRP", "DOGE")
CONFIG_EPOCH = datetime(2026, 12, 21, 17, 24, 50, tzinfo=timezone.utc)
NUM = rb"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"


def _str_pat(field: str) -> re.Pattern[bytes]:
    return re.compile(rb'"' + field.encode() + rb'":\s*(?:"([^"]*)"|null)')


def _num_pat(field: str) -> re.Pattern[bytes]:
    return re.compile(rb'"' + field.encode() + rb'":\s*(null|' + NUM + rb')')


BASE_STR_FIELDS = (
    "event_ts_utc", "run_id", "decision_id", "asset", "ticker",
    "terminal_stage", "terminal_code", "best_executable_side",
    "order_route", "entry_price_basis",
)
BASE_NUM_FIELDS = (
    "minutes_to_expiry", "best_executable_ev_cents", "best_required_edge_cents",
    "yes_bid_cents", "yes_ask_cents", "no_bid_cents", "no_ask_cents",
    "edge_shortfall_cents", "true_shortfall_to_active_requirement_cents",
)
SIDE_NUM_BASES = (
    "entry_price_cents", "ev_net_cents", "p_selected", "gross_edge_cents",
    "route_required_edge_cents", "effective_gate_edge_cents", "gate_ev_cents",
    "true_shortfall_cents", "entry_fee_cents", "epc_eff_edge_cents",
)
SIDE_STR_BASES = ("effective_required_source", "threshold_source")
# Two threshold columns use side-infix rather than side-prefix naming.
EXTRA_SIDE_NUM_FIELDS = ("required_edge_yes_cents", "required_edge_no_cents")

STR_RE = {f: _str_pat(f) for f in BASE_STR_FIELDS}
NUM_RE = {f: _num_pat(f) for f in BASE_NUM_FIELDS}
for side in ("yes", "no"):
    for base in SIDE_NUM_BASES:
        NUM_RE[f"{side}_{base}"] = _num_pat(f"{side}_{base}")
    for base in SIDE_STR_BASES:
        STR_RE[f"{side}_{base}"] = _str_pat(f"{side}_{base}")
for f in EXTRA_SIDE_NUM_FIELDS:
    NUM_RE[f] = _num_pat(f)

CHAIN_RE = re.compile(rb'"rejection_chain":\s*(\[.*?\])')
CHAIN_REASON_RE = re.compile(rb'"reason"\s*:\s*"([^"]+)"')
TYPE_DECISION_RE = re.compile(rb'"type"\s*:\s*"decision_record"')

SETTLE_RE = {
    "ticker": _str_pat("ticker"),
    "asset": _str_pat("asset"),
    "observed_at_utc": _str_pat("observed_at_utc"),
    "settlement_timestamp_utc": _str_pat("settlement_timestamp_utc"),
    "resolved_yes": re.compile(rb'"resolved_yes":\s*(null|[01])'),
}


def _s(pat: re.Pattern[bytes], buf: bytes) -> str | None:
    m = pat.search(buf)
    if not m or m.group(1) is None:
        return None
    return m.group(1).decode("utf-8", "replace")


def _n(pat: re.Pattern[bytes], buf: bytes) -> float | None:
    m = pat.search(buf)
    if not m or m.group(1) in (None, b"null"):
        return None
    try:
        return float(m.group(1))
    except (TypeError, ValueError):
        return None


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def norm_reason(reason: str | None, terminal_code: str | None = None) -> str:
    r = (reason or terminal_code or "unlabeled").strip().lower()
    if not r:
        return "unlabeled"
    r = r.split("(", 1)[0].strip()
    r = re.sub(r"_(yes|no)$", "", r)
    return r or "unlabeled"


def veto_group(reason_family: str) -> str:
    r = reason_family
    if "moneyness_coin_flip" in r:
        return "coinflip"
    if r.startswith("insufficient_depth"):
        return "depth"
    if "evidence" in r or "toxic_cell" in r:
        return "evidence"
    if r.startswith(("countertrend", "trendside", "market_fade")):
        return "trend_or_fade"
    if "bookflow" in r:
        return "bookflow"
    if "cost_basis" in r:
        return "cost_basis"
    if "moneyness" in r or "entry_price_cap" in r or "legacy_price" in r:
        return "price_cap_or_moneyness"
    if r.startswith(("strike_orbiter", "spike_pin", "momentum", "lotto")):
        return "motion_guard"
    if "edge_below" in r or "no_positive_executable_edge" in r:
        return "economics"
    if "tail" in r:
        return "tail_guard"
    if r.startswith("invalid_confidence") or r.startswith("low_conviction"):
        return "confidence"
    if r.startswith("anti_directional") or r.startswith("counter_model"):
        return "direction_model"
    return "other"


def price_bucket(px: float) -> str:
    edges = (
        (10, "00-10"), (20, "10-20"), (30, "20-30"), (35, "30-35"),
        (40, "35-40"), (45, "40-45"), (50, "45-50"), (55, "50-55"),
        (60, "55-60"), (65, "60-65"), (70, "65-70"), (75, "70-75"),
        (80, "75-80"), (85, "80-85"), (90, "85-90"), (94, "90-94"),
        (97, "94-97"), (101, "97-100"),
    )
    for hi, label in edges:
        if px < hi:
            return label
    return "100+"


def tte_bucket(tte: float) -> str:
    if tte < 60:
        return "000-060"
    if tte < 150:
        return "060-150"
    if tte < 300:
        return "150-300"
    if tte < 600:
        return "300-600"
    if tte <= 930:
        return "600-900"
    return "900+"


def edge_bucket(edge_c: float) -> str:
    if edge_c < 1:
        return "0-1"
    if edge_c < 2:
        return "1-2"
    if edge_c < 4:
        return "2-4"
    if edge_c < 6:
        return "4-6"
    return "6+"


def cap_zone(px: float) -> str:
    if px <= 50.0:
        return "<=50_currently_exempt"
    if px <= 65.0:
        return "50-65_blocked_by_cap"
    if px < 70.0:
        return "65-70"
    return ">=70"


def taker_fee_c(px_c: float) -> float:
    p = max(0.0, min(1.0, px_c / 100.0))
    return 7.0 * p * (1.0 - p)


def scan_settlements(path: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    outcomes: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    scanned = 0
    limit = os.path.getsize(path)
    used = 0
    with open(path, "rb") as fh:
        while used < limit:
            line = fh.readline()
            if not line:
                break
            used += len(line)
            if b'"event_type": "settlement_outcome"' not in line:
                continue
            scanned += 1
            ticker = _s(SETTLE_RE["ticker"], line)
            ry = _n(SETTLE_RE["resolved_yes"], line)
            if not ticker or ry is None:
                continue
            rec = {
                "ticker": ticker,
                "asset": _s(SETTLE_RE["asset"], line),
                "resolved_yes": int(ry),
                "observed_at_utc": _s(SETTLE_RE["observed_at_utc"], line),
                "settlement_timestamp_utc": _s(SETTLE_RE["settlement_timestamp_utc"], line),
            }
            old = outcomes.get(ticker)
            if old and old["resolved_yes"] != rec["resolved_yes"]:
                conflicts.append({"ticker": ticker, "old": old, "new": rec})
            outcomes[ticker] = rec
    meta = {
        "lines": scanned,
        "tickers": len(outcomes),
        "conflicts": conflicts[:20],
        "conflict_count": len(conflicts),
    }
    return outcomes, meta


def rejection_reason(line: bytes, terminal_code: str | None) -> tuple[str, str]:
    m = CHAIN_RE.search(line)
    reasons = []
    if m:
        reasons = [x.decode("utf-8", "replace") for x in CHAIN_REASON_RE.findall(m.group(1))]
    reason = reasons[-1] if reasons else (terminal_code or "unlabeled")
    return reason, norm_reason(reason, terminal_code)


def parse_decision_line(line: bytes) -> tuple[list[dict[str, Any]], bool]:
    """Return positive-side rows from one decision_record plus whether it was taker."""
    if not TYPE_DECISION_RE.search(line, 0, 160):
        return [], False
    if (_s(STR_RE["order_route"], line) or "").lower() != "taker":
        return [], False
    asset = (_s(STR_RE["asset"], line) or "").upper()
    if asset not in ASSETS:
        return [], True

    sides: dict[str, dict[str, Any]] = {}
    positives: list[str] = []
    for side in ("yes", "no"):
        px = _n(NUM_RE[f"{side}_entry_price_cents"], line)
        ev = _n(NUM_RE[f"{side}_ev_net_cents"], line)
        if px is None or ev is None:
            continue
        req_infix = _n(NUM_RE[f"required_edge_{side}_cents"], line)
        gate_ev = _n(NUM_RE[f"{side}_gate_ev_cents"], line)
        eff_bound = _n(NUM_RE[f"{side}_effective_gate_edge_cents"], line)
        shortfall = _n(NUM_RE[f"{side}_true_shortfall_cents"], line)
        if shortfall is not None:
            clears = shortfall <= 1e-7
        elif gate_ev is not None and eff_bound is not None:
            clears = gate_ev + 1e-9 >= eff_bound
        elif req_infix is not None:
            clears = ev + 1e-9 >= req_infix
        else:
            clears = False
        fee = _n(NUM_RE[f"{side}_entry_fee_cents"], line)
        if fee is None:
            fee = taker_fee_c(px)
        sides[side] = {
            "side": side,
            "px": float(px),
            "net_edge_c": float(ev),
            "gross_edge_c": _n(NUM_RE[f"{side}_gross_edge_cents"], line),
            "epc_eff_edge_c": _n(NUM_RE[f"{side}_epc_eff_edge_cents"], line),
            "p_selected": _n(NUM_RE[f"{side}_p_selected"], line),
            "required_edge_c": req_infix,
            "route_required_edge_c": _n(NUM_RE[f"{side}_route_required_edge_cents"], line),
            "effective_bound_c": eff_bound,
            "effective_required_source": _s(STR_RE[f"{side}_effective_required_source"], line),
            "threshold_source": _s(STR_RE[f"{side}_threshold_source"], line),
            "gate_ev_c": gate_ev,
            "true_shortfall_c": shortfall,
            "clears_threshold": bool(clears),
            "fee_c": float(fee),
        }
        if ev > 0 and 0.5 <= px <= 100.0:
            positives.append(side)
    if not positives:
        return [], True

    logged_best = (_s(STR_RE["best_executable_side"], line) or "").lower()
    best = logged_best
    if best not in positives:
        best = max(positives, key=lambda sd: sides[sd]["net_edge_c"])
    chosen = sides[best]
    other = sides.get("no" if best == "yes" else "yes")

    terminal_code = _s(STR_RE["terminal_code"], line)
    # Emitted/submitted candidates were not killed by a veto.
    if terminal_code in {"CANDIDATE_EMITTED", "ORDER_SUBMITTED", "ORDER_FILLED"}:
        return [], True
    reason, family = rejection_reason(line, terminal_code)
    ts = _s(STR_RE["event_ts_utc"], line)
    dt = parse_ts(ts)
    minutes = _n(NUM_RE["minutes_to_expiry"], line)
    if minutes is None:
        return [], True
    tte = minutes * 60.0
    px = chosen["px"]
    row = {
        "ts": ts,
        "epoch": dt.timestamp() if dt else None,
        "config_epoch": "post_1724" if dt and dt >= CONFIG_EPOCH else "pre_1724",
        "run_id": _s(STR_RE["run_id"], line),
        "decision_id": _s(STR_RE["decision_id"], line),
        "asset": asset,
        "ticker": _s(STR_RE["ticker"], line),
        "side": best,
        "logged_best_executable_side": logged_best or None,
        "best_required_edge_c": _n(NUM_RE["best_required_edge_cents"], line),
        "other_side_ev_c": other.get("net_edge_c") if other else None,
        "both_positive": len(positives) == 2,
        "tte": float(tte),
        "terminal_stage": _s(STR_RE["terminal_stage"], line),
        "terminal_code": terminal_code,
        "reject_reason": reason,
        "reason_family": family,
        "veto_group": veto_group(family),
        "price_basis": _s(STR_RE["entry_price_basis"], line),
        "price_bucket": price_bucket(px),
        "tte_bucket": tte_bucket(tte),
        "edge_bucket": edge_bucket(chosen["net_edge_c"]),
        "cap_zone": cap_zone(px),
        **chosen,
    }
    # ``epc_eff_edge`` is the exact edge input used by the coinflip adequate-
    # edge exemption and the counter-regime penalty.  Fall back to raw net edge
    # only for older telemetry that predates the explicit field.
    edge_for_gate = chosen.get("epc_eff_edge_c")
    if edge_for_gate is None:
        edge_for_gate = chosen.get("net_edge_c")
    row["edge_for_gate_c"] = edge_for_gate
    route_req = chosen.get("route_required_edge_c")
    row["clears_route_required"] = bool(
        edge_for_gate is not None and route_req is not None and edge_for_gate + 1e-9 >= route_req
    )
    return [row], True


def telemetry_files() -> list[str]:
    rotated = []
    for path in glob.glob("logs/decision_telemetry.jsonl.*"):
        m = re.search(r"\.jsonl\.(\d+)$", path)
        if m:
            rotated.append((int(m.group(1)), path))
    files = [p for _nrot, p in sorted(rotated, reverse=True)]
    if os.path.exists("logs/decision_telemetry.jsonl"):
        files.append("logs/decision_telemetry.jsonl")
    return files


def scan_telemetry(files: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    meta: dict[str, Any] = {"files": [], "lines": 0, "decision_lines": 0, "taker_lines": 0, "positive_rows": 0}
    for path in files:
        t0 = time.time()
        limit = os.path.getsize(path)
        used = 0
        counts = {"lines": 0, "decision_lines": 0, "taker_lines": 0, "positive_rows": 0, "limit_mb": round(limit / 1e6, 2), "path": path}
        with open(path, "rb") as fh:
            while used < limit:
                line = fh.readline()
                if not line:
                    break
                used += len(line)
                counts["lines"] += 1
                if not TYPE_DECISION_RE.search(line, 0, 160):
                    continue
                counts["decision_lines"] += 1
                parsed, is_taker = parse_decision_line(line)
                if is_taker:
                    counts["taker_lines"] += 1
                if parsed:
                    rows.extend(parsed)
                    counts["positive_rows"] += len(parsed)
        counts["seconds"] = round(time.time() - t0, 2)
        meta["files"].append(counts)
        for k in ("lines", "decision_lines", "taker_lines", "positive_rows"):
            meta[k] += counts[k]
        print(f"scanned {path}: {counts['lines']} lines, {counts['positive_rows']} positive rows, {counts['seconds']}s", flush=True)
    if rows:
        meta["first_positive_ts"] = min(r["ts"] for r in rows if r.get("ts"))
        meta["last_positive_ts"] = max(r["ts"] for r in rows if r.get("ts"))
    return rows, meta


def attach_outcomes(rows: list[dict[str, Any]], outcomes: dict[str, dict[str, Any]]) -> None:
    for row in rows:
        out = outcomes.get(row["ticker"] or "")
        row["settled"] = out is not None
        row["resolved_yes"] = out.get("resolved_yes") if out else None
        if not out:
            row["win"] = None
            row["cf_net_c"] = None
            continue
        win = (out["resolved_yes"] == 1) if row["side"] == "yes" else (out["resolved_yes"] == 0)
        row["win"] = bool(win)
        payout = 100.0 if win else 0.0
        row["cf_net_c"] = payout - row["px"] - row["fee_c"]


def mean(vals: Iterable[float | None]) -> float | None:
    xs = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    return sum(xs) / len(xs) if xs else None


def med(vals: Iterable[float | None]) -> float | None:
    xs = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    return float(statistics.median(xs)) if xs else None


def cluster_boot_cf(rows: list[dict[str, Any]], n_boot: int = 300, seed: int = 20261221) -> dict[str, Any]:
    by_ticker: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        if r.get("cf_net_c") is not None and r.get("ticker"):
            by_ticker[r["ticker"]].append(float(r["cf_net_c"]))
    clusters = [(sum(v), len(v)) for v in by_ticker.values()]
    if len(clusters) < 4:
        return {"n_boot": 0, "markets": len(clusters)}
    rng = random.Random(seed)
    means = []
    nc = len(clusters)
    for _ in range(n_boot):
        ss = 0.0
        nn = 0
        for _j in range(nc):
            s, c = clusters[rng.randrange(nc)]
            ss += s
            nn += c
        means.append(ss / max(nn, 1))
    means.sort()
    return {
        "n_boot": n_boot,
        "markets": nc,
        "ci_lo_c": means[int(0.025 * (n_boot - 1))],
        "ci_hi_c": means[int(0.975 * (n_boot - 1))],
        "p_le_0": sum(1 for x in means if x <= 0) / n_boot,
    }


def dedup_first(rows: list[dict[str, Any]], keys: tuple[str, ...] = ("ticker", "side")) -> list[dict[str, Any]]:
    """Keep the first chronological row per key.

    Evaluation-frequency tables correctly measure how often the tape presents an
    opportunity, but they overweight markets that re-print the same edge many
    times.  First-opportunity rows are the more honest realized-CF unit: one
    hypothetical entry per market/side at the first executable quote.
    """
    first: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: (r.get("epoch") or 0.0, r.get("ts") or "")):
        key = tuple(row.get(k) for k in keys)
        if key not in first:
            first[key] = row
    return list(first.values())


def summarize(rows: list[dict[str, Any]], boot: bool = False) -> dict[str, Any]:
    settled = [r for r in rows if r.get("cf_net_c") is not None]
    out: dict[str, Any] = {
        "n_eval": len(rows),
        "n_markets": len({r.get("ticker") for r in rows if r.get("ticker")}),
        "n_decisions": len({r.get("decision_id") for r in rows if r.get("decision_id")}),
        "mean_claim_edge_c": mean(r.get("net_edge_c") for r in rows),
        "median_claim_edge_c": med(r.get("net_edge_c") for r in rows),
        "mean_px_c": mean(r.get("px") for r in rows),
        "mean_tte_s": mean(r.get("tte") for r in rows),
        "settled_n": len(settled),
        "settled_markets": len({r.get("ticker") for r in settled if r.get("ticker")}),
        "mean_cf_net_c": mean(r.get("cf_net_c") for r in settled),
        "median_cf_net_c": med(r.get("cf_net_c") for r in settled),
        "win_rate": (sum(1 for r in settled if r.get("win")) / len(settled)) if settled else None,
        "total_cf_net_c": sum(float(r["cf_net_c"]) for r in settled) if settled else None,
    }
    if boot and len(settled) >= 20:
        out["cluster_boot"] = cluster_boot_cf(settled)
    return out


def group_rows(rows: list[dict[str, Any]], keys: tuple[str, ...], boot: bool = False) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[tuple(r.get(k) for k in keys)].append(r)
    out = []
    for key, rs in groups.items():
        rec = {k: key[i] for i, k in enumerate(keys)}
        rec.update(summarize(rs, boot=boot))
        rec["dominant_veto"] = Counter(r["reason_family"] for r in rs).most_common(1)[0][0]
        rec["dominant_terminal_code"] = Counter((r.get("terminal_code") or "NONE") for r in rs).most_common(1)[0][0]
        out.append(rec)
    return out


def topn(rows: list[dict[str, Any]], n: int, min_eval: int = 1) -> list[dict[str, Any]]:
    filt = [r for r in rows if r.get("n_eval", 0) >= min_eval]
    return sorted(filt, key=lambda r: (r.get("n_eval") or 0, r.get("settled_n") or 0), reverse=True)[:n]


def fmt(x: Any, nd: int = 2) -> str:
    if x is None:
        return ""
    if isinstance(x, float):
        return f"{x:+.{nd}f}"
    return str(x)


def md_table(rows: list[dict[str, Any]], cols: list[tuple[str, str, int]]) -> str:
    if not rows:
        return "_no rows_\n"
    header = "| " + " | ".join(c[1] for c in cols) + " |"
    sep = "|" + "|".join("---" for _ in cols) + "|"
    lines = [header, sep]
    for r in rows:
        lines.append("| " + " | ".join(fmt(r.get(key), nd) for key, _label, nd in cols) + " |")
    return "\n".join(lines) + "\n"


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    cols = [
        "asset", "side", "price_bucket", "tte_bucket", "reason_family", "veto_group",
        "terminal_code", "n_eval", "n_markets", "settled_n", "mean_claim_edge_c",
        "mean_px_c", "mean_tte_s", "mean_cf_net_c", "win_rate", "total_cf_net_c",
    ]
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)


def build_report(rows: list[dict[str, Any]], scan_meta: dict[str, Any], outcome_meta: dict[str, Any]) -> dict[str, Any]:
    adequate = [r for r in rows if r["clears_threshold"]]
    positive_below = [r for r in rows if not r["clears_threshold"]]

    overall = {
        "positive_all": summarize(rows, boot=True),
        "adequate_positive": summarize(adequate, boot=True),
        "positive_below_dynamic_threshold": summarize(positive_below, boot=True),
    }
    for epoch in ("pre_1724", "post_1724"):
        overall[f"positive_all_{epoch}"] = summarize([r for r in rows if r["config_epoch"] == epoch])
        overall[f"adequate_positive_{epoch}"] = summarize([r for r in adequate if r["config_epoch"] == epoch])

    veto = group_rows(adequate, ("reason_family",), boot=True)
    veto = sorted(veto, key=lambda r: (r["n_eval"], r.get("settled_n") or 0), reverse=True)
    for rec in veto:
        fam = rec["reason_family"]
        rec["veto_group"] = veto_group(fam)
        rec["share_of_adequate"] = rec["n_eval"] / len(adequate) if adequate else None
        sub = [r for r in adequate if r["reason_family"] == fam]
        rec["assets"] = ",".join(sorted({r["asset"] for r in sub}))
        rec["sides"] = ",".join(sorted({r["side"] for r in sub}))
        rec["top_price_buckets"] = ",".join(k for k, _ in Counter(r["price_bucket"] for r in sub).most_common(3))
        rec["top_tte_buckets"] = ",".join(k for k, _ in Counter(r["tte_bucket"] for r in sub).most_common(3))

    asset_side_veto = group_rows(adequate, ("asset", "side", "reason_family"))
    cells = group_rows(adequate, ("asset", "side", "price_bucket", "tte_bucket", "reason_family", "terminal_code"))
    cells = sorted(cells, key=lambda r: (r["n_eval"], r.get("settled_n") or 0), reverse=True)
    opportunity_px_tte = group_rows(adequate, ("asset", "side", "price_bucket", "tte_bucket"))
    opportunity_px_tte = sorted(opportunity_px_tte, key=lambda r: (r["n_eval"], r.get("settled_n") or 0), reverse=True)

    coin = [r for r in adequate if r["reason_family"] == "moneyness_coin_flip"]
    adequate_first = dedup_first(adequate)
    coin_first = dedup_first(coin)
    coin_full_first = dedup_first([r for r in coin if r.get("clears_route_required")])
    terminal = group_rows(rows, ("terminal_code",))
    asset_side = group_rows(adequate, ("asset", "side"), boot=True)
    price_side = group_rows(adequate, ("side", "price_bucket"), boot=True)
    tte_side = group_rows(adequate, ("side", "tte_bucket"), boot=True)

    result = {
        "metadata": {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "scan": scan_meta,
            "outcomes": outcome_meta,
            "assets": ASSETS,
            "cohort_definition": {
                "route": "taker decision_record rows only",
                "positive": "side ev_net_cents > 0 at the logged executable entry price",
                "adequate_positive": "positive and side true_shortfall_cents == 0 / gate EV clears effective bound",
                "realized_cf": "settlement payout - logged executable price - logged taker entry fee",
                "coverage_note": "decision telemetry rotation currently covers only the latest ~2-3h; use this as current-tape distribution, not a long-run outcome study",
                "config_epoch_split": CONFIG_EPOCH.isoformat(),
            },
        },
        "overall": overall,
        "market_side_first": {
            "adequate_overall": summarize(adequate_first, boot=True),
            "adequate_by_asset_side": sorted(group_rows(adequate_first, ("asset", "side"), boot=True), key=lambda r: r["n_eval"], reverse=True),
            "coinflip_overall": summarize(coin_first, boot=True),
            "coinflip_full_route_overall": summarize(coin_full_first, boot=True),
            "coinflip_by_asset_side": sorted(group_rows(coin_first, ("asset", "side"), boot=True), key=lambda r: r["n_eval"], reverse=True),
            "coinflip_by_cap_zone": sorted(group_rows(coin_first, ("cap_zone",), boot=True), key=lambda r: r["n_eval"], reverse=True),
        },
        "terminal_code_summary_positive": sorted(terminal, key=lambda r: r["n_eval"], reverse=True),
        "veto_summary_adequate": veto,
        "asset_side_adequate": sorted(asset_side, key=lambda r: r["n_eval"], reverse=True),
        "price_side_adequate": sorted(price_side, key=lambda r: (r["side"], r["price_bucket"])),
        "tte_side_adequate": sorted(tte_side, key=lambda r: (r["side"], r["tte_bucket"])),
        "asset_side_veto_adequate": sorted(asset_side_veto, key=lambda r: r["n_eval"], reverse=True),
        "top_opportunity_cells": opportunity_px_tte,
        "top_veto_cells": cells,
        "coinflip": {
            "overall": summarize(coin, boot=True),
            "full_route_clear": summarize([r for r in coin if r.get("clears_route_required")], boot=True),
            "rescue_only_active_clear": summarize([r for r in coin if not r.get("clears_route_required")], boot=True),
            "by_asset_side": sorted(group_rows(coin, ("asset", "side"), boot=True), key=lambda r: r["n_eval"], reverse=True),
            "by_cap_zone": sorted(group_rows(coin, ("cap_zone",), boot=True), key=lambda r: r["n_eval"], reverse=True),
            "by_asset_cap_zone": sorted(group_rows(coin, ("asset", "cap_zone")), key=lambda r: r["n_eval"], reverse=True),
            "by_price_tte": sorted(group_rows(coin, ("price_bucket", "tte_bucket")), key=lambda r: r["n_eval"], reverse=True),
            "top_cells": sorted(group_rows(coin, ("asset", "side", "price_bucket", "tte_bucket")), key=lambda r: r["n_eval"], reverse=True),
        },
        "rows": rows,
    }
    return result


def write_markdown(path: Path, result: dict[str, Any]) -> None:
    meta = result["metadata"]
    overall = result["overall"]
    lines: list[str] = []
    lines.append("# Positive executable-edge veto audit — 2026-12-21\n")
    lines.append(f"Generated: `{meta['generated_at_utc']}`\n\n")
    lines.append("## Cohort and method\n")
    lines.append("- **Source:** `logs/decision_telemetry.jsonl*`, taker `decision_record` rows across BTC/ETH/SOL/XRP/DOGE.\n")
    lines.append("- **Positive executable edge:** side `ev_net_cents > 0` at the logged executable entry price.\n")
    lines.append("- **Adequate/gate-clearing positive edge:** positive edge and side `true_shortfall_cents == 0` (or gate EV clears its effective bound).\n")
    lines.append("- **Realized CF:** settlement payout − logged executable price − logged taker entry fee. Quoted-price counterfactual, not a queue/fill simulation.\n")
    lines.append("- **Coverage limitation:** telemetry rotation covers only the latest ~2–3h; this is a current-tape opportunity map. Long-run coinflip realized evidence remains the separate 21,641-row spine audit.\n\n")
    lines.append("### Scan coverage\n")
    for f in meta["scan"]["files"]:
        lines.append(f"- `{f['path']}` — {f['limit_mb']} MB, {f['decision_lines']} decision rows, {f['positive_rows']} positive rows\n")
    lines.append(f"\nPositive span: `{meta['scan'].get('first_positive_ts')}` → `{meta['scan'].get('last_positive_ts')}`\n\n")

    lines.append("## Overall\n")
    lines.append(md_table(
        [
            {"cohort": "positive all", **overall["positive_all"]},
            {"cohort": "adequate positive", **overall["adequate_positive"]},
            {"cohort": "positive below dynamic threshold", **overall["positive_below_dynamic_threshold"]},
        ],
        [("cohort", "cohort", 0), ("n_eval", "evals", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("mean_px_c", "px", 1), ("mean_tte_s", "tte", 0),
         ("settled_n", "settled", 0), ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))

    adequate_rows = [r for r in result["rows"] if r.get("clears_threshold")]
    coin_rows = [r for r in adequate_rows if r.get("reason_family") == "moneyness_coin_flip"]
    if coin_rows:
        cap_rows = [r for r in coin_rows if r.get("cap_zone") == "50-65_blocked_by_cap"]
        no_rows = [r for r in coin_rows if r.get("side") == "no"]
        early_rows = [r for r in coin_rows if r.get("tte_bucket") == "600-900"]
        full_rows = [r for r in coin_rows if r.get("clears_route_required")]
        window_ids = {
            (r.get("ticker") or "").split("-")[1]
            for r in coin_rows
            if len((r.get("ticker") or "").split("-")) > 1
        }
        asset_cov = []
        for asset in ASSETS:
            sub = [r for r in coin_rows if r.get("asset") == asset]
            asset_cov.append(f"{asset} {len({r.get('ticker') for r in sub if r.get('ticker')})}")
        lines.append("\n## Key readout\n")
        lines.append(f"- `moneyness_coin_flip` is {len(coin_rows)}/{len(adequate_rows)} adequate-positive evals (**{len(coin_rows) / len(adequate_rows) * 100.0:.1f}%**), across {len({r.get('ticker') for r in coin_rows if r.get('ticker')})} unique markets and {len(window_ids)} window starts.\n")
        lines.append(f"- **{len(cap_rows) / len(coin_rows) * 100.0:.1f}%** of coinflip-vetoed adequate edge is in the currently capped 50–65c pocket; **{len(no_rows) / len(coin_rows) * 100.0:.1f}%** is NO; **{len(early_rows) / len(coin_rows) * 100.0:.1f}%** is at TTE 600–900s.\n")
        lines.append(f"- **{len(full_rows)}/{len(coin_rows)}** coinflip evals (**{len(full_rows) / len(coin_rows) * 100.0:.1f}%**) clear even the unrelieved route-required edge; the rest are rescue/marginal-bound positives. Unique-market asset coverage: {', '.join(asset_cov)}.\n")

    lines.append("\n## Vetoes killing adequate positive executable edge\n")
    lines.append(md_table(
        topn(result["veto_summary_adequate"], 20, min_eval=3),
        [("reason_family", "veto", 0), ("n_eval", "evals", 0), ("share_of_adequate", "share", 3), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("settled_n", "settled", 0),
         ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3),
         ("assets", "assets", 0), ("sides", "side", 0),
         ("top_price_buckets", "top px", 0), ("top_tte_buckets", "top tte", 0)],
    ))

    lines.append("\n## Asset × side distribution of adequate positive edge\n")
    lines.append(md_table(
        result["asset_side_adequate"],
        [("asset", "asset", 0), ("side", "side", 0), ("n_eval", "evals", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("mean_px_c", "px", 1), ("mean_tte_s", "tte", 0),
         ("settled_n", "settled", 0), ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3),
         ("dominant_veto", "dominant veto", 0)],
    ))

    lines.append("\n## Where adequate positive edge appears — top asset/side/price/TTE cells\n")
    lines.append(md_table(
        topn(result["top_opportunity_cells"], 35, min_eval=5),
        [("asset", "asset", 0), ("side", "side", 0), ("price_bucket", "px", 0), ("tte_bucket", "tte", 0),
         ("dominant_veto", "dominant veto", 0), ("n_eval", "evals", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("settled_n", "settled", 0),
         ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))

    coin = result["coinflip"]
    lines.append("\n## Coin-flip veto deep dive\n")
    lines.append("\n### Coinflip overall and cap zones\n")
    lines.append(md_table(
        [{"cap_zone": "ALL", **coin["overall"]}] + coin["by_cap_zone"],
        [("cap_zone", "cap zone", 0), ("n_eval", "evals", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("settled_n", "settled", 0),
         ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3), ("total_cf_net_c", "total c", 1)],
    ))
    lines.append("\n### Active-gate versus full-route-threshold split\n")
    lines.append("`full route clear` means the exact EPC-adjusted edge input clears the side's unrelieved route-required edge (normally ~2c); `rescue-only` clears only the marginal/midwin-relieved active bound. This separates genuinely adequate edge from relief-enabled marginal edge.\n")
    lines.append(md_table(
        [
            {"cohort": "full route clear", **coin["full_route_clear"]},
            {"cohort": "rescue-only active clear", **coin["rescue_only_active_clear"]},
        ],
        [("cohort", "cohort", 0), ("n_eval", "evals", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("settled_n", "settled", 0),
         ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))
    msf = result["market_side_first"]
    lines.append("\n### First-opportunity market/side dedup\n")
    lines.append("One hypothetical entry per market+side at the first adequate positive quote. This is the honest realized-CF unit; frequency tables above measure tape repetition, not independent trades.\n")
    lines.append(md_table(
        [
            {"cohort": "adequate positive", **msf["adequate_overall"]},
            {"cohort": "coinflip vetoed", **msf["coinflip_overall"]},
            {"cohort": "coinflip full-route clear", **msf["coinflip_full_route_overall"]},
        ],
        [("cohort", "cohort", 0), ("n_eval", "first opps", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("mean_px_c", "px", 1), ("mean_tte_s", "tte", 0),
         ("settled_n", "settled", 0), ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))
    lines.append("\n### Coinflip first-opportunity by asset and side\n")
    lines.append(md_table(
        msf["coinflip_by_asset_side"],
        [("asset", "asset", 0), ("side", "side", 0), ("n_eval", "first opps", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("mean_px_c", "px", 1), ("mean_tte_s", "tte", 0),
         ("settled_n", "settled", 0), ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))
    lines.append("\n### Coinflip evaluation-frequency by asset and side\n")
    lines.append(md_table(
        coin["by_asset_side"],
        [("asset", "asset", 0), ("side", "side", 0), ("n_eval", "evals", 0), ("n_markets", "mkts", 0),
         ("mean_claim_edge_c", "claim c", 2), ("mean_px_c", "px", 1), ("mean_tte_s", "tte", 0),
         ("settled_n", "settled", 0), ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))
    lines.append("\n### Top coinflip asset/side/price/TTE cells\n")
    lines.append(md_table(
        topn(coin["top_cells"], 35, min_eval=3),
        [("asset", "asset", 0), ("side", "side", 0), ("price_bucket", "px", 0), ("tte_bucket", "tte", 0),
         ("n_eval", "evals", 0), ("n_markets", "mkts", 0), ("mean_claim_edge_c", "claim c", 2),
         ("settled_n", "settled", 0), ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))

    lines.append("\n## Terminal composition of all positive-edge rows\n")
    lines.append("Positive-but-inadequate rows are included here but excluded from the adequate-edge veto leaderboard above. `EDGE_BELOW_DYNAMIC_THRESHOLD` is the dynamic-hurdle cohort; structural/evidence terminals are positive-edge rows killed downstream.\n")
    lines.append(md_table(
        topn(result["terminal_code_summary_positive"], 12, min_eval=3),
        [("terminal_code", "terminal", 0), ("dominant_veto", "dominant reason", 0), ("n_eval", "evals", 0),
         ("n_markets", "mkts", 0), ("mean_claim_edge_c", "claim c", 2), ("settled_n", "settled", 0),
         ("mean_cf_net_c", "CF c", 2), ("win_rate", "win", 3)],
    ))

    lines.append("\n## Interpretation guardrails\n")
    lines.append("- `evals` measure how often the tape presents the opportunity; repeated evals inside one 15m market are correlated. `mkts` is the independence check, and the first-opportunity dedup table is the least-bad realized-CF unit in this short slice.\n")
    lines.append("- CF assumes a fill at the quoted ask and no adverse-selection/queue cost beyond the logged taker fee. Treat small positive CF means as hypotheses, not promotion evidence.\n")
    cb = coin["overall"].get("cluster_boot") or {}
    if cb.get("ci_lo_c") is not None:
        lines.append(f"- Frequency-weighted coinflip CF uncertainty in this slice: cluster-bootstrap {cb['ci_lo_c']:+.2f}c to {cb['ci_hi_c']:+.2f}c over only {cb.get('markets')} settled markets (P(CF≤0)={cb.get('p_le_0', 0):.2f}). This is not yet a statistically clean unlock.\n")
    lines.append("- This telemetry slice is post-17:24:50Z current config. `MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT=1` is active, but its price ceiling is inherited from `MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C` — currently 50c. Thus 50–65c adequate-edge rows are intentionally blocked by the current cap and are measured opportunity cost; any adequate-edge coinflip row at ≤50c would be a live exemption failure.\n")
    lines.append("- The long-run settled CF priors from the 21,641-row scan were: 55–70c +4.23c, 45–55c +2.05c, sub-50c −0.56c, ≥70c −1.69c; BTC/SOL/DOGE positive, ETH/XRP negative, with strong regime dependence. Use these as validation priors over this short tape slice. That spine scan is also evaluation-frequency-weighted and its saved detail rows omit ticker, so it is not independent market-level proof either; it is a strong prior, not a promotion gate.\n")
    lines.append("- The current 50c directional cap was imposed for payoff asymmetry after one 62c loss, but the newer equal-dollar-risk sizing layer already caps worst-case upfront cost by price. Re-opening 50–65c should therefore be evaluated as a staged risk-sized measurement cohort, not as a return to fixed-contract sizing.\n")
    path.write_text("".join(lines), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-prefix", default="reports/positive_executable_edge_veto_audit_2026-12-21")
    ap.add_argument("--max-files", type=int, default=0, help="debug: scan only newest N telemetry files")
    args = ap.parse_args()

    files = telemetry_files()
    if args.max_files and len(files) > args.max_files:
        files = files[-args.max_files:]
    print("telemetry files:", files, flush=True)
    if not files:
        print("no decision telemetry found", file=sys.stderr)
        return 2

    outcomes, outcome_meta = scan_settlements("logs/settlement_outcomes.jsonl")
    print(f"settlement outcomes: {outcome_meta['tickers']} tickers", flush=True)
    rows, scan_meta = scan_telemetry(files)
    print(f"positive taker rows: {len(rows)}", flush=True)
    attach_outcomes(rows, outcomes)
    result = build_report(rows, scan_meta, outcome_meta)

    out_prefix = Path(args.out_prefix)
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    json_path = out_prefix.with_suffix(".json")
    md_path = out_prefix.with_suffix(".md")
    csv_path = out_prefix.with_name(out_prefix.name + "_cells.csv")
    json_path.write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")
    write_markdown(md_path, result)
    write_csv(csv_path, result["top_veto_cells"])
    print(f"wrote {json_path}", flush=True)
    print(f"wrote {md_path}", flush=True)
    print(f"wrote {csv_path}", flush=True)

    print("\n=== adequate positive edge by veto ===", flush=True)
    for r in result["veto_summary_adequate"][:12]:
        print(
            f"{r['reason_family']:38s} evals={r['n_eval']:5d} mkts={r['n_markets']:4d} "
            f"claim={fmt(r['mean_claim_edge_c'])}c cf={fmt(r['mean_cf_net_c'])}c win={fmt(r['win_rate'], 3)}",
            flush=True,
        )
    print("\n=== coinflip by cap zone ===", flush=True)
    for r in result["coinflip"]["by_cap_zone"]:
        print(
            f"{r['cap_zone']:28s} evals={r['n_eval']:5d} mkts={r['n_markets']:4d} "
            f"claim={fmt(r['mean_claim_edge_c'])}c cf={fmt(r['mean_cf_net_c'])}c win={fmt(r['win_rate'], 3)}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
