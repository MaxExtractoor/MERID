"""Mirror-cohort artifact cross-check v2 (follow-up to measure_mirror_cohort.py).

First measurement: rejected mirror cohort realized +11.39c CI[+9.2,+13.6]
(n=640 mkts) — but red flags: mean px 37c not favorites; realized edge
double the model-implied edge; anti-FLB winrate; gate-passed groups
negative; TTE asymmetry (rejected 284s vs passed 490s).

This scan is designed around disk reality: two BOUNDED SEQUENTIAL scans
(decisions + side_ev, both rowid-ordered), zero random lookups, join in
python, cache rows to jsonl for offline analysis.

Artifact tests:
  1. TTE stratification — staleness/latency mirages concentrate at low TTE
  2. decision-level veto stratification — evals from stale-snapshot
     decisions should carry the illusion if it's a book-staleness artifact
  3. price-band winrate compression check
  4. per-market dedup sensitivity
"""
import json
import sqlite3
import sys
import time
from collections import defaultdict

DB = "file:data/decision_audit.db?mode=ro"
SIDE_ROWS = int(sys.argv[1]) if len(sys.argv) > 1 else 200_000
DEC_ROWS = int(sys.argv[2]) if len(sys.argv) > 2 else 170_000

BOOK_SUM_LO, BOOK_SUM_HI = 98.0, 102.0
BUCKETS = {
    "primary_-6..-3": (-6.0, -3.0),
    "reference_-3..-1": (-3.0, -1.0),
}


def main():
    t0 = time.time()
    con = sqlite3.connect(DB, uri=True, timeout=60)
    cur = con.cursor()

    # 1) Decisions scan: decision_id -> ticker/tte/veto state
    cur.execute("SELECT MAX(rowid) FROM strategy_decisions")
    dmax = cur.fetchone()[0] or 0
    dlo = max(0, dmax - DEC_ROWS)
    decs = {}
    chunk = 50_000
    scanned = 0
    for start in range(dlo, dmax, chunk):
        cur.execute(
            "SELECT decision_id, ticker, seconds_to_close, decision, primary_reason_code "
            "FROM strategy_decisions WHERE rowid > ? AND rowid <= ?",
            (start, start + chunk),
        )
        rows = cur.fetchall()
        scanned += len(rows)
        for did, ticker, tte, dec, prc in rows:
            decs[did] = (ticker, tte, dec or "", prc or "")
        print(f"  decisions scan {scanned} rows ({time.time()-t0:.0f}s)", flush=True)
    print(f"decisions: {len(decs)} in {time.time()-t0:.0f}s", flush=True)

    # 2) Side scan: rolling pair buffer, cohort filter in-stream
    cur.execute("SELECT MAX(rowid) FROM strategy_decision_side_ev")
    smax = cur.fetchone()[0] or 0
    slo = max(0, smax - SIDE_ROWS)
    pending = {}
    rows_out = []
    scanned = 0
    njoin = 0
    for start in range(slo, smax, chunk):
        cur.execute(
            "SELECT decision_id, side, gross_edge_cents, executable_entry_price_cents, "
            "passed_edge_gate, expected_net_ev_cents, lower_confidence_bound_ev_cents, "
            "required_edge_cents, exclusion_reason "
            "FROM strategy_decision_side_ev WHERE rowid > ? AND rowid <= ?",
            (start, start + chunk),
        )
        rows = cur.fetchall()
        scanned += len(rows)
        for did, side, ge, px, pg, nev, lcb, req, excl in rows:
            if side not in ("yes", "no"):
                continue
            pend = pending.setdefault(did, {})
            pend[side] = dict(ge=ge, px=px, pg=pg, nev=nev, lcb=lcb, req=req, excl=excl or "")
            if "yes" in pend and "no" in pend:
                nge, npx = pend["no"]["ge"], pend["no"]["px"]
                yge, ypx = pend["yes"]["ge"], pend["yes"]["px"]
                if None not in (nge, npx, yge, ypx) and BOOK_SUM_LO <= npx + ypx <= BOOK_SUM_HI:
                    for bname, (blo, bhi) in BUCKETS.items():
                        if blo <= nge < bhi:
                            if did in decs:
                                ticker, tte, dec, prc = decs[did]
                                rows_out.append({
                                    "did": did, "bucket": bname, "ticker": ticker,
                                    "tte": tte, "decision": dec, "prc": prc,
                                    "ypass": bool(pend["yes"]["pg"]),
                                    "ypx": ypx, "yge": yge, "ynev": pend["yes"]["nev"],
                                    "ylcb": pend["yes"]["lcb"], "yreq": pend["yes"]["req"],
                                    "yexcl": pend["yes"]["excl"],
                                    "nge": nge, "npx": npx, "nexcl": pend["no"]["excl"],
                                })
                                njoin += 1
                            break
                del pending[did]
        print(f"  side scan {scanned} rows, joined cohort {njoin} ({time.time()-t0:.0f}s)", flush=True)
    con.close()
    print(f"scan complete: {njoin} cohort rows joined in {time.time()-t0:.0f}s", flush=True)

    with open("reports/mirror_cohort_rows.jsonl", "w") as f:
        for r in rows_out:
            f.write(json.dumps(r) + "\n")
    print(f"cached {len(rows_out)} rows -> reports/mirror_cohort_rows.jsonl", flush=True)
    print(f"total runtime {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
