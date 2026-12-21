#!/usr/bin/env python
"""Veto-relaxation counterfactual analysis over the rejected-candidates
extraction produced by ``scan_rejected_candidates_veto_cf.py``.

Question: when positive executable edge appeared but the candidate was
vetoed, would the fill have won?  And per veto: relax, keep, or measure?

Method
------
- Unit of analysis: first positive-executable-edge rejection per
  (ticker, side) — the entry a relaxation would actually have taken.
- Counterfactual: taker entry at the logged executable price, hold to
  settlement.  CF1 = payout - price - entry_fee.  CF2 additionally
  subtracts the exit/settlement cost reserve (conservative lower bound).
- Frequency-weighted stats are emitted for comparability but never drive
  verdicts.
- Uncertainty: cluster bootstrap over markets, P(CF<=0).

Usage:
    py -3 scripts/analyze_veto_cf_rejected.py \
        --rows reports/veto_cf_positive_rows.jsonl \
        --out-prefix reports/veto_cf_verdicts_2026-12-21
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

SIDE_SUFFIX_RE = re.compile(r"_(yes|no)$")


def base_reason(code: str | None) -> str:
    if not code:
        return "unknown"
    c = SIDE_SUFFIX_RE.sub("", code)
    # collapse parameterized reasons: entry_price_cap_99c_gt_99c_lane etc.
    c = re.sub(r"_\d+c.*$", "", c)
    c = re.sub(r":.*$", "", c)
    return c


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
    return out


def agg(rows: list[dict], cfkey: str) -> dict:
    cfs = [r[cfkey] for r in rows]
    wins = sum(1 for r in rows if r["won"])
    return {
        "n": len(rows),
        "winrate": round(wins / len(rows), 4) if rows else None,
        "mean_cf": round(statistics.mean(cfs), 3) if rows else None,
        "total_cf": round(sum(cfs), 1),
        "median_cf": round(statistics.median(cfs), 3) if rows else None,
        "mean_price": round(statistics.mean(r["price"] for r in rows), 2) if rows else None,
        "mean_edge_c": round(statistics.mean(r["edge_c"] for r in rows), 3) if rows else None,
        "pct_adequate": round(sum(1 for r in rows if r["adequate"]) / len(rows), 4) if rows else None,
    }


def cluster_boot(rows: list[dict], cfkey: str, iters: int = 2000) -> dict:
    by_tk: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        by_tk[r["ticker"]].append(r[cfkey])
    units = [statistics.mean(v) for v in by_tk.values()]
    if len(units) < 4:
        return {"markets": len(units)}
    rng = random.Random(42)
    n = len(units)
    means = []
    for _ in range(iters):
        tot = 0.0
        for _ in range(n):
            tot += units[rng.randrange(n)]
        means.append(tot / n)
    means.sort()
    return {
        "markets": len(units),
        "ci_lo": round(means[int(0.025 * iters)], 2),
        "ci_hi": round(means[int(0.975 * iters)], 2),
        "p_cf_le_0": round(sum(1 for m in means if m <= 0) / iters, 3),
    }


def verdict(a: dict) -> str:
    n = a.get("n", 0)
    mean = a.get("mean_cf")
    pneg = a.get("p_cf_le_0")
    if n < 15:
        return "INSUFFICIENT_DATA"
    if mean is None:
        return "INSUFFICIENT_DATA"
    if mean <= 0:
        return "KEEP_VETO"
    if pneg is not None and pneg <= 0.10 and mean >= 2.0:
        return "RELAX_STRONG"
    if pneg is not None and pneg <= 0.25 and mean >= 1.0:
        return "RELAX_LEAN_MEASURE"
    if mean < 1.0:
        return "KEEP_LEAN"
    return "MEASURE_MORE"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", required=True)
    ap.add_argument("--settlements", default="logs/settlement_outcomes.jsonl")
    ap.add_argument("--out-prefix", required=True)
    args = ap.parse_args()

    t0 = time.time()
    rows = []
    with open(args.rows, "rb") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    print(f"loaded {len(rows)} positive-edge rows", flush=True)

    outcomes = load_ticker_outcomes(args.settlements)
    print(f"loaded {len(outcomes)} settlement outcomes", flush=True)

    # ---- unit normalization ----------------------------------------------
    # net_edge / thresholds are emitted in dollars; prices/fees in cents.
    # Detect: median |edge_threshold| < 1 => dollar units.
    thrs = [abs(r["edge_threshold"]) for r in rows if r.get("edge_threshold")]
    dollar_units = bool(thrs) and statistics.median(thrs) < 1.0
    scale = 100.0 if dollar_units else 1.0
    print(f"edge units: {'dollars' if dollar_units else 'cents'} (scale {scale})")

    # ---- per-row enrichment ------------------------------------------------
    n_settled = 0
    n_skipped = Counter()
    for r in rows:
        price = r.get("executable_price_cents") or r.get("held_price_cents")
        if price is None or not (1 <= price <= 99):
            n_skipped["bad_price"] += 1
            r["drop"] = True
            continue
        r["price"] = float(price)
        r["edge_c"] = (r.get("net_edge") or 0.0) * scale
        thr = r.get("dynamic_threshold") or r.get("edge_threshold")
        r["thr_c"] = thr * scale if thr is not None else None
        r["adequate"] = bool(r["thr_c"] is not None and r["edge_c"] >= r["thr_c"])
        r["veto"] = base_reason(r.get("reject_reason"))
        tk = r.get("ticker")
        sy = outcomes.get(tk)
        if sy is None:
            n_skipped["unsettled"] += 1
            r["settled"] = False
            continue
        r["settled"] = True
        n_settled += 1
        won = (r.get("side") == "yes") == bool(sy)
        r["won"] = won
        payout = 100.0 if won else 0.0
        fee = r.get("fee_cents") or 0.0
        r["cf1"] = payout - r["price"] - fee
        xfee = r.get("exit_cost_reserve_cents") or 0.0
        r["cf2"] = payout - r["price"] - fee - xfee
    rows = [r for r in rows if not r.get("drop")]
    print(f"settled rows: {n_settled}; skipped: {dict(n_skipped)}", flush=True)

    # ---- first-opportunity dedup -------------------------------------------
    # Two honest units:
    #  (a) global first-opportunity per (ticker, side) -- answers the
    #      threshold-relaxation question (the earliest positive-edge moment
    #      is the entry a threshold cut would have taken).
    #  (b) per-veto-cohort first-opportunity -- for each binding-veto cohort,
    #      the first row per (ticker, side) WHERE THAT VETO was binding.
    #      A market-side can legitimately appear in several veto cohorts:
    #      each cohort is a separate counterfactual world (the entry that
    #      relaxing THAT veto would have produced).
    first: dict[tuple[str, str], dict] = {}
    settled_sorted = sorted(
        (x for x in rows if x.get("settled")), key=lambda x: x.get("ts") or 0
    )
    for r in settled_sorted:
        key = (r["ticker"], r["side"])
        if key not in first:
            first[key] = r
    fo = list(first.values())
    settled_rows = list(settled_sorted)
    print(f"first-opportunity market-sides: {len(fo)}", flush=True)

    # per-veto first-opportunity rows
    veto_first: dict[str, dict[tuple[str, str], dict]] = defaultdict(dict)
    for r in settled_sorted:
        key = (r["ticker"], r["side"])
        vf = veto_first[r["veto"]]
        if key not in vf:
            vf[key] = r
    veto_fo_rows: dict[str, list[dict]] = {
        v: list(d.values()) for v, d in veto_first.items()
    }

    def strat(g, fn, cfkey):
        groups: dict[str, list[dict]] = defaultdict(list)
        for r in g:
            groups[fn(r)].append(r)
        out = {}
        for k in sorted(groups):
            a = agg(groups[k], cfkey)
            a.update(cluster_boot(groups[k], cfkey))
            a["verdict"] = verdict(a)
            out[str(k)] = a
        return out

    results: dict = {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "n_positive_edge_rows": len(rows),
            "n_settled": n_settled,
            "n_first_opp": len(fo),
            "dollar_units": dollar_units,
        }
    }

    for cfkey in ("cf1", "cf2"):
        cfres: dict = {}
        for view_name, view_rows in (("first_opp", fo), ("freq_weighted", settled_rows)):
            if view_name == "first_opp":
                cohorts = {v: g for v, g in veto_fo_rows.items()}
            else:
                cohorts = defaultdict(list)
                for r in view_rows:
                    cohorts[r["veto"]].append(r)
            vout = {}
            for veto, g in sorted(cohorts.items(), key=lambda kv: -len(kv[1])):
                a = agg(g, cfkey)
                a.update(cluster_boot(g, cfkey))
                a["verdict"] = verdict(a)
                if len(g) >= 30:
                    a["by_asset"] = strat(g, lambda r: r["asset"], cfkey)
                    a["by_side"] = strat(g, lambda r: r["side"], cfkey)
                    a["by_price"] = strat(g, lambda r: price_bucket(r["price"]), cfkey)
                    a["by_tte"] = strat(g, lambda r: tte_bucket(r.get("tte_s") or 0), cfkey)
                    ga = [r for r in g if r["adequate"]]
                    if len(ga) >= 8:
                        aa = agg(ga, cfkey)
                        aa.update(cluster_boot(ga, cfkey))
                        aa["verdict"] = verdict(aa)
                        a["adequate_subset"] = aa
                vout[veto] = a
            cfres[view_name] = vout
        results[cfkey] = cfres

    # ---- coinflip deep dive (first-opp, cf1) --------------------------------
    cf_rows = [r for r in fo if r["veto"] == "moneyness_coin_flip"]
    if cf_rows:
        deep: dict = {"n": len(cf_rows)}
        a = agg(cf_rows, "cf1")
        a.update(cluster_boot(cf_rows, "cf1"))
        a["verdict"] = verdict(a)
        deep["overall"] = a
        for dim, fn in (
            ("asset_x_side", lambda r: f"{r['asset']}-{r['side']}"),
            ("price_bucket", lambda r: price_bucket(r["price"])),
            ("tte_bucket", lambda r: tte_bucket(r.get("tte_s") or 0)),
        ):
            deep[dim] = strat(cf_rows, fn, "cf1")
        results["coinflip_deep_dive"] = deep

    json_path = f"{args.out_prefix}.json"
    with open(json_path, "w") as f:
        json.dump(results, f, indent=1, default=str)
    print(f"wrote {json_path} in {time.time() - t0:.0f}s", flush=True)
    det = f"{args.out_prefix}_rows.jsonl"
    with open(det, "w") as f:
        for r in fo:
            f.write(json.dumps(r, default=str) + "\n")
    print(f"wrote {det}", flush=True)
    # per-veto cohort first-opps: the relaxation-counterfactual units —
    # a market-side may appear in multiple veto cohorts (distinct
    # counterfactual worlds).
    vf = f"{args.out_prefix}_veto_cohort_rows.jsonl"
    n_vf = 0
    with open(vf, "w") as f:
        for veto, g in sorted(veto_fo_rows.items()):
            for r in g:
                rr = dict(r)
                rr["cohort_veto"] = veto
                f.write(json.dumps(rr, default=str) + "\n")
                n_vf += 1
    print(f"wrote {vf} ({n_vf} cohort rows)", flush=True)
    print("ANALYSIS COMPLETE", flush=True)


if __name__ == "__main__":
    main()
