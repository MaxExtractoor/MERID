"""Mirror-cohort realized-edge measurement (pre-registered 2026-12-19).

Question: when the NO side of a decision evaluates to moderately negative
gross edge (-6..-3c) in a NORMAL book (YES+NO executable price sum in
[98,102]c), does the mirror YES side carry harvestable realized edge that
the edge gate is suppressing?

Hypotheses:
  H0 (calibration honest): rejected mirror cohort realizes ~0 or negative
     net edge held to settlement — nothing left on the table.
  H1 (suppressed mirror edge): rejected mirror cohort realizes positive
     net edge — the YES-side eval is over-conservative beyond what
     calibration justifies.

Design:
  - Cohort: decision pairs where NO gross_edge_cents in [-6,-3), book sum
    in [98,102]c. Reference bucket [-3,-1) reported alongside.
  - Unit of analysis: one eval per market per group (per-ticker dedup;
    passed group takes first-passing eval, rejected group a random eval)
    to avoid cluster-inflation from repeated evals of the same market.
  - Counterfactual: taker entry at executable_entry_price_cents, held to
    settlement, payout 100c if resolved_yes else 0, net of exact Kalshi
    taker fees.
  - Groups: mirror YES passed_edge_gate=1 vs 0.
  - Decision rule: rejected-cohort mean net edge CI straddling or below
    zero => H0, no change. CI cleanly positive => H1, design a bounded
    favorite-mirror probe lane.

Performance notes: scans strategy_decision_side_ev in rowid chunks with a
rolling pair buffer (rows for a decision are adjacent), stream-filters to
cohort pairs only, then point-looks-up tickers on strategy_decisions.
"""
import json
import math
import random
import sqlite3
import sys
import time
from collections import defaultdict

DB = "file:data/decision_audit.db?mode=ro"
SETTLEMENTS = "logs/settlement_outcomes.jsonl"

SCAN_ROWS = int(sys.argv[1]) if len(sys.argv) > 1 else 400_000

BOOK_SUM_LO, BOOK_SUM_HI = 98.0, 102.0
BUCKETS = {
    "primary_-6..-3": (-6.0, -3.0),
    "reference_-3..-1": (-3.0, -1.0),
}


def kalshi_fee_cents_exact(price_dollars, contracts, role):
    # taker 0.07 * C * P * (1-P) dollars; maker 0.0175 * ... ceiled at 6dp.
    if contracts <= 0:
        return 0.0
    rate = 0.07 if role == "taker" else 0.0175
    fee_dollars = rate * contracts * price_dollars * (1.0 - price_dollars)
    return math.ceil(fee_dollars * 100.0 * 1e6) / 1e6


def load_settlements():
    out = {}
    for line in open(SETTLEMENTS, encoding="utf-8", errors="replace"):
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("event_type") == "settlement_outcome" and r.get("ticker"):
            out[r["ticker"]] = int(r.get("resolved_yes") or 0)
    return out


def main():
    t_start = time.time()
    settlements = load_settlements()
    print(f"settlements loaded: {len(settlements)} in {time.time()-t_start:.0f}s", flush=True)

    con = sqlite3.connect(DB, uri=True, timeout=60)
    cur = con.cursor()
    cur.execute("SELECT MAX(rowid) FROM strategy_decision_side_ev")
    smax = cur.fetchone()[0] or 0
    slo = max(0, smax - SCAN_ROWS)

    # 1) Stream-scan side rows; keep only cohort-relevant pairs.
    # rows for one decision are adjacent -> tiny rolling buffer.
    survivors = {}  # did -> dict with yes/no tuples
    pending = {}    # did -> {side: row}
    chunk = 50_000
    scanned = 0
    ncohort = 0
    for start in range(slo, smax, chunk):
        cur.execute(
            "SELECT decision_id, side, gross_edge_cents, "
            "executable_entry_price_cents, passed_edge_gate, expected_net_ev_cents "
            "FROM strategy_decision_side_ev WHERE rowid > ? AND rowid <= ?",
            (start, start + chunk),
        )
        rows = cur.fetchall()
        scanned += len(rows)
        for did, side, ge, px, pg, nev in rows:
            if side not in ("yes", "no"):
                continue
            pend = pending.setdefault(did, {})
            pend[side] = (ge, px, pg, nev)
            if "yes" in pend and "no" in pend:
                nge, npx, _, _ = pend["no"]
                yge, ypx, ypass, ynev = pend["yes"]
                if None not in (nge, npx, yge, ypx):
                    psum = npx + ypx
                    if BOOK_SUM_LO <= psum <= BOOK_SUM_HI:
                        for blo, bhi in BUCKETS.values():
                            if blo <= nge < bhi:
                                survivors[did] = dict(pend)
                                ncohort += 1
                                break
                del pending[did]
        print(f"  scanned {scanned} rows, cohort pairs so far: {ncohort} ({time.time()-t_start:.0f}s)", flush=True)
    print(f"scan done: {scanned} rows, {len(survivors)} cohort pairs in {time.time()-t_start:.0f}s", flush=True)

    # 2) Point-lookup tickers for cohort decisions
    tickinfo = {}
    missing = 0
    for did in survivors:
        cur.execute(
            "SELECT ticker, seconds_to_close FROM strategy_decisions WHERE decision_id = ?",
            (did,),
        )
        row = cur.fetchone()
        if row:
            tickinfo[did] = row
        else:
            missing += 1
    con.close()
    print(f"ticker lookups: {len(tickinfo)} ok, {missing} missing ({time.time()-t_start:.0f}s)", flush=True)

    # 3) Cohort split + per-ticker dedup
    cohort = {b: {"passed": {}, "rejected": {}} for b in BUCKETS}
    rng = random.Random(17)
    for did, sides in survivors.items():
        if did not in tickinfo:
            continue
        ticker, tte = tickinfo[did]
        if ticker not in settlements:
            continue
        nge, npx, _, _ = sides["no"]
        yge, ypx, ypass, ynev = sides["yes"]
        for bname, (blo, bhi) in BUCKETS.items():
            if blo <= nge < bhi:
                grp = "passed" if ypass else "rejected"
                rec = (did, ypx, ynev, yge, tte)
                cur_map = cohort[bname][grp]
                if grp == "passed":
                    if ticker not in cur_map:
                        cur_map[ticker] = rec
                else:
                    if ticker not in cur_map or rng.random() < 0.5:
                        cur_map[ticker] = rec
                break

    # 4) Counterfactual realized edge
    print()
    hdr = f"{'bucket':<20}{'group':<10}{'mkts':>6}{'meanYESpx':>10}{'meanNetEdge':>12}{'winrate':>9}{'meanTTE':>8}"
    print(hdr, flush=True)
    results = {}
    for bname in BUCKETS:
        for grp in ("passed", "rejected"):
            rows = cohort[bname][grp]
            edges, wins, pxs, ttes = [], [], [], []
            for ticker, (did, ypx, ynev, yge, tte) in rows.items():
                outcome = settlements[ticker]
                fee = kalshi_fee_cents_exact(ypx / 100.0, 1, "taker")
                edge = (100.0 if outcome else 0.0) - ypx - fee
                edges.append(edge)
                wins.append(outcome)
                pxs.append(ypx)
                ttes.append(tte or 0)
            n = len(edges)
            if not n:
                print(f"{bname:<20}{grp:<10}{0:>6}", flush=True)
                continue
            mean_edge = sum(edges) / n
            var = sum((e - mean_edge) ** 2 for e in edges) / max(1, n - 1)
            se = (var / n) ** 0.5
            results[(bname, grp)] = (n, mean_edge, se, sum(wins) / n, sum(pxs) / n, sum(ttes) / n)
            print(
                f"{bname:<20}{grp:<10}{n:>6}{sum(pxs)/n:>10.1f}"
                f"{mean_edge:>+10.2f}c{sum(wins)/n:>9.1%}{sum(ttes)/n:>8.0f}"
                f"   CI95=[{mean_edge-1.96*se:+.2f},{mean_edge+1.96*se:+.2f}]",
                flush=True,
            )

    # 5) Verdict
    print()
    key = ("primary_-6..-3", "rejected")
    if key in results:
        n, me, se, wr, mpx, mtte = results[key]
        lo95, hi95 = me - 1.96 * se, me + 1.96 * se
        print(f"PRE-REGISTERED VERDICT on rejected mirror cohort (n={n} mkts):", flush=True)
        print(f"  mean realized net edge {me:+.2f}c, CI95=[{lo95:+.2f},{hi95:+.2f}]", flush=True)
        if lo95 > 0:
            print("  => H1: positive CI — suppressed mirror edge is REAL, design bounded probe lane", flush=True)
        elif hi95 <= 0:
            print("  => H0-strong: cleanly negative — gate rejection is correct, mirror is toxic", flush=True)
        else:
            print("  => H0: CI straddles zero — calibration honest / underpowered, no harvestable edge established", flush=True)
    else:
        print("insufficient data in primary rejected cohort", flush=True)
    print(f"total runtime {time.time()-t_start:.0f}s", flush=True)


if __name__ == "__main__":
    main()
