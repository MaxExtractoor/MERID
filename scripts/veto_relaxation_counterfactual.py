#!/usr/bin/env python
"""Counterfactual veto-relaxation study: would the vetoed positive-edge
opportunities have won, and which vetoes are worth relaxing?

Input: ``reports/veto_edge_extract.db`` produced by
``scripts/extract_veto_edge_spine.py`` from a copy of the decision spine,
plus ``logs/settlement_outcomes.jsonl`` as the ticker-level settlement
fallback/validation source.

Counterfactual model (mirrors the spine's own conservative convention):
taker entry at the logged executable price, hold to settlement, net of the
per-side entry + exit/settlement fees recorded at decision time.  Win/loss is
the settlement outcome.  This is settlement-grounded but not a queue/fill
simulation; depth-scaled CF (q_assumed) is reported alongside per-contract.

Honest unit of analysis: first positive-executable-edge opportunity per
(ticker, side).  Frequency-weighted stats are also emitted for comparability
with prior audits, but the dedup view drives the verdicts.

Usage:
    py -3 scripts/veto_relaxation_counterfactual.py \
        --extract reports/veto_edge_extract.db \
        --out-prefix reports/veto_relaxation_counterfactual_2026-12-21
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

EXEC_OK = {"FULLY_EXECUTABLE", "PARTIALLY_EXECUTABLE"}
SIDE_SUFFIX_RE = re.compile(r"_(yes|no)$")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def base_reason(code: str | None) -> str:
    if not code:
        return "unknown"
    return SIDE_SUFFIX_RE.sub("", code)


def price_bucket(p: float) -> str:
    if p < 20:
        return "00-20"
    if p < 40:
        return "20-40"
    if p < 50:
        return "40-50"
    if p < 55:
        return "50-55"
    if p < 60:
        return "55-60"
    if p < 65:
        return "60-65"
    if p < 70:
        return "65-70"
    return "70+"


def tte_bucket(t: float) -> str:
    if t < 300:
        return "lt300"
    if t < 600:
        return "300-600"
    return "600-900"


def load_ticker_outcomes(path: str) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        with open(path, "rb") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                tk = d.get("ticker")
                ry = d.get("resolved_yes")
                if tk and ry in (0, 1):
                    out[tk] = int(ry)
    except OSError:
        pass
    return out


def agg(rows: list[dict]) -> dict:
    cfs = [r["cf"] for r in rows]
    wins = sum(1 for r in rows if r["won"])
    return {
        "n": len(rows),
        "winrate": round(wins / len(rows), 4) if rows else None,
        "mean_cf": round(statistics.mean(cfs), 3) if rows else None,
        "total_cf": round(sum(cfs), 1),
        "median_cf": round(statistics.median(cfs), 3) if rows else None,
        "mean_price": round(statistics.mean(r["price"] for r in rows), 2) if rows else None,
        "mean_edge": round(statistics.mean(r["edge"] for r in rows), 3) if rows else None,
        "pct_passed_gate": round(sum(r["passed_gate"] for r in rows) / len(rows), 4) if rows else None,
    }


def cluster_boot(rows: list[dict], iters: int = 2000) -> dict:
    """Bootstrap mean CF resampling at market granularity; also P(CF<=0)."""
    by_tk: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        by_tk[r["ticker"]].append(r["cf"])
    units = [statistics.mean(v) for v in by_tk.values()]
    if len(units) < 4:
        return {"markets": len(units)}
    rng = random.Random(42)
    means = []
    n = len(units)
    for _ in range(iters):
        tot = 0.0
        for _ in range(n):
            tot += units[rng.randrange(n)]
        means.append(tot / n)
    means.sort()
    lo = means[int(0.025 * iters)]
    hi = means[int(0.975 * iters)]
    p_neg = sum(1 for m in means if m <= 0) / iters
    return {
        "markets": len(units),
        "ci_lo": round(lo, 2),
        "ci_hi": round(hi, 2),
        "p_cf_le_0": round(p_neg, 3),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--extract", default="reports/veto_edge_extract.db")
    ap.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    ap.add_argument("--out-prefix", required=True)
    args = ap.parse_args()

    t0 = time.time()
    con = sqlite3.connect(f"file:{args.extract}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    print("loading outcomes...", flush=True)
    dec_outcome: dict[str, tuple[int, float | None]] = {}
    ticker_outcome_spine: dict[str, int] = {}
    n_outcomes = 0
    for r in con.execute(
        "SELECT o.decision_id, o.settled_yes, o.settlement_value_cents, d.ticker "
        "FROM outcomes o JOIN decisions d ON d.decision_id = o.decision_id "
        "WHERE o.outcome_status = 'SETTLED' AND o.settled_yes IS NOT NULL"
    ):
        dec_outcome[r["decision_id"]] = (int(r["settled_yes"]), r["settlement_value_cents"])
        if r["ticker"]:
            ticker_outcome_spine[r["ticker"]] = int(r["settled_yes"])
        n_outcomes += 1
    print(f"  spine settled outcomes: {n_outcomes}, tickers: {len(ticker_outcome_spine)}")

    ticker_outcome_log = load_ticker_outcomes(args.settlements)
    print(f"  settlement-log tickers: {len(ticker_outcome_log)}")
    ticker_outcome = dict(ticker_outcome_log)
    ticker_outcome.update(ticker_outcome_spine)

    print("loading side rows...", flush=True)
    side_rows_by_dec: dict[str, list[sqlite3.Row]] = defaultdict(list)
    n_side = 0
    for r in con.execute("SELECT * FROM side_ev"):
        side_rows_by_dec[r["decision_id"]].append(r)
        n_side += 1
    print(f"  side rows: {n_side}, decisions with sides: {len(side_rows_by_dec)}")

    print("scanning decisions for positive-executable-edge opps...", flush=True)
    opps: list[dict] = []
    n_dec = 0
    n_notrade = 0
    reason_counter: Counter = Counter()
    for d in con.execute("SELECT * FROM decisions"):
        n_dec += 1
        if d["decision"] != "NO_TRADE":
            continue
        n_notrade += 1
        prim = d["primary_reason_code"] or "unknown"
        reason_counter[prim] += 1
        try:
            rc_list = json.loads(d["reason_codes"] or "[]")
            if not isinstance(rc_list, list):
                rc_list = []
        except Exception:
            rc_list = []
        vetoes = {base_reason(x) for x in [prim, *rc_list] if isinstance(x, str)}
        try:
            gates_raw = json.loads(d["all_failed_gates_json"] or "[]")
        except Exception:
            gates_raw = []
        if isinstance(gates_raw, dict):
            gates = sorted(str(k) for k in gates_raw)
        elif isinstance(gates_raw, list):
            gates = sorted(
                str(x.get("gate") if isinstance(x, dict) else x) for x in gates_raw
            )
        else:
            gates = []
        for s in side_rows_by_dec.get(d["decision_id"], ()):  # per side
            edge = s["expected_net_ev_cents"]
            price = s["executable_entry_price_cents"]
            if edge is None or price is None or edge <= 0:
                continue
            if not (1 <= price <= 99):
                continue
            cf_status = s["counterfactual_execution_status"]
            executable = (
                cf_status in EXEC_OK
                or (cf_status is None and (s["executable"] or 0) == 1)
            )
            if not executable:
                continue
            side = s["side"]
            if side not in ("yes", "no"):
                continue
            opps.append({
                "decision_id": d["decision_id"],
                "ts": d["decision_ts"],
                "ticker": d["ticker"],
                "asset": d["asset"],
                "side": side,
                "tte": d["seconds_to_close"],
                "price": float(price),
                "edge": float(edge),
                "passed_gate": int(s["passed_edge_gate"] or 0),
                "gate_ev": s["gate_ev_cents"],
                "enforced_bound": s["enforced_edge_bound_cents"],
                "required_edge": s["required_edge_cents"],
                "entry_fee": float(s["entry_fee_cents"] or 0.0),
                "exit_fee": float(s["exit_or_settlement_fee_cents"] or 0.0),
                "q": s["counterfactual_assumed_filled_contracts"],
                "cf_status": cf_status,
                "lane": s["decision_lane"] or d["admission_lane"],
                "primary": base_reason(prim),
                "vetoes": sorted(vetoes),
                "gates": gates,
                "n_gates": len(gates),
                "exclusion_reason": s["exclusion_reason"],
                "cal_p": s["calibrated_probability"],
            })
    print(f"  decisions: {n_dec}, no-trade: {n_notrade}, positive-exec-edge opps: {len(opps)}")

    # ---- join outcomes and compute counterfactuals -----------------------
    n_settled = 0
    for o in opps:
        tk = o["ticker"]
        sy = None
        if o["decision_id"] in dec_outcome:
            sy = dec_outcome[o["decision_id"]][0]
        elif tk in ticker_outcome:
            sy = ticker_outcome[tk]
        if sy is None:
            o["settled"] = False
            continue
        o["settled"] = True
        n_settled += 1
        won = (o["side"] == "yes") == bool(sy)
        o["won"] = won
        payout = 100.0 if won else 0.0
        o["cf"] = payout - o["price"] - o["entry_fee"] - o["exit_fee"]
        o["cf_depth"] = (o["q"] or 1.0) * o["cf"]
    print(f"  settled opps: {n_settled}")

    # ---- first-opportunity dedup per (ticker, side) -----------------------
    first_opp: dict[tuple[str, str], dict] = {}
    for o in sorted((x for x in opps if x.get("settled")), key=lambda x: x["ts"]):
        key = (o["ticker"], o["side"])
        if key not in first_opp:
            first_opp[key] = o
    fo = list(first_opp.values())
    print(f"  first-opportunity market-sides (settled): {len(fo)}")

    settled_opps = [o for o in opps if o.get("settled")]

    results: dict = {
        "meta": {
            "generated_at": iso(time.time()),
            "n_decisions": n_dec,
            "n_no_trade": n_notrade,
            "n_positive_exec_edge_evals": len(opps),
            "n_settled_evals": len(settled_opps),
            "n_first_opportunity_market_sides": len(fo),
            "top_no_trade_reasons": reason_counter.most_common(30),
        }
    }

    # ---- per-veto cohort stats (primary attribution + participation) ------
    def veto_cohorts(rows: list[dict], attr: str) -> dict[str, list[dict]]:
        cohorts: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            if attr == "primary":
                cohorts[r["primary"]].append(r)
            else:
                for v in r["vetoes"]:
                    cohorts[v].append(r)
        return cohorts

    def enrich(g: list[dict]) -> dict:
        a = agg(g)
        a.update(cluster_boot(g))
        return a

    def strat(g: list[dict], dim: str, fn) -> dict:
        groups: dict[str, list[dict]] = defaultdict(list)
        for r in g:
            groups[fn(r)].append(r)
        return {str(k): enrich(groups[k]) for k in sorted(groups)}

    for view_name, rows in (("first_opp", fo), ("freq_weighted", settled_opps)):
        view: dict = {}
        for attr in ("primary", "participation"):
            cohorts = veto_cohorts(rows, attr)
            vout = {}
            for veto, g in sorted(cohorts.items(), key=lambda kv: -len(kv[1])):
                a = enrich(g)
                if len(g) >= 40:
                    a["by_asset"] = strat(g, "asset", lambda r: r["asset"])
                    a["by_side"] = strat(g, "side", lambda r: r["side"])
                    a["by_price"] = strat(g, "price", lambda r: price_bucket(r["price"]))
                    a["by_tte"] = strat(g, "tte", lambda r: tte_bucket(r["tte"] or 0))
                    ga = [r for r in g if r["passed_gate"]]
                    if ga:
                        a["passed_gate_subset"] = enrich(ga)
                    sole = [r for r in g if r.get("n_gates") == 1]
                    if sole:
                        a["sole_failure_subset"] = enrich(sole)
                vout[veto] = a
            view[attr] = vout
        results[view_name] = view

    # ---- coinflip pocket deep-dive (comparable to telemetry audit) --------
    cf_rows = [r for r in fo if "moneyness_coin_flip" in r["vetoes"]]
    if cf_rows:
        deep: dict = {"n": len(cf_rows)}
        deep["overall"] = enrich(cf_rows)
        sole_cf = [r for r in cf_rows if r.get("n_gates") == 1]
        if sole_cf:
            deep["sole_failure"] = enrich(sole_cf)
        for dim, fn in (
            ("asset_x_side", lambda r: f"{r['asset']}-{r['side']}"),
            ("price_bucket", lambda r: price_bucket(r["price"])),
            ("tte_bucket", lambda r: tte_bucket(r["tte"] or 0)),
            ("asset_x_price", lambda r: f"{r['asset']}|{price_bucket(r['price'])}"),
        ):
            deep[dim] = strat(cf_rows, dim, fn)
        results["coinflip_deep_dive"] = deep

    json_path = f"{args.out_prefix}.json"
    with open(json_path, "w") as f:
        json.dump(results, f, indent=1, default=str)
    print(f"wrote {json_path} in {time.time() - t0:.0f}s", flush=True)

    det_path = f"{args.out_prefix}_rows.jsonl"
    with open(det_path, "w") as f:
        for r in fo:
            f.write(json.dumps(r, default=str) + "\n")
    print(f"wrote {det_path}", flush=True)
    print("ANALYSIS COMPLETE", flush=True)


if __name__ == "__main__":
    main()
