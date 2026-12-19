"""Offline analysis of cached mirror-cohort rows (reports/mirror_cohort_rows.jsonl).

Joins settlements (logs/settlement_outcomes.jsonl) and runs the artifact
test battery described in verify_mirror_cohort.py:
  1. naive counterfactual edge by bucket x pass/reject (replication of scan 1)
  2. TTE stratification of the rejected cohort — the latency-mirage test
  3. decision-level veto stratification — stale-snapshot artifact test
  4. price-band winrate compression
  5. per-market dedup sensitivity
"""
import json
import random
import sys
from collections import defaultdict

ROWS = "reports/mirror_cohort_rows.jsonl"
SETTLEMENTS = "logs/settlement_outcomes.jsonl"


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


def fee_cents(px_c):
    p = px_c / 100.0
    return 7.0 * p * (1.0 - p)


def edge_naive(r, settlements):
    outcome = settlements.get(r["ticker"])
    if outcome is None:
        return None
    return (100.0 if outcome else 0.0) - r["ypx"] - fee_cents(r["ypx"])


def mean_ci(vals):
    n = len(vals)
    if not n:
        return 0, 0, 0
    m = sum(vals) / n
    var = sum((v - m) ** 2 for v in vals) / max(1, n - 1)
    se = (var / n) ** 0.5
    return m, se, n


def main():
    settlements = load_settlements()
    rows = [json.loads(l) for l in open(ROWS)]
    scored = []
    for r in rows:
        e = edge_naive(r, settlements)
        if e is not None:
            r["edge"] = e
            r["won"] = settlements[r["ticker"]]
            scored.append(r)
    print(f"rows={len(rows)} scorable={len(scored)}")

    buckets = sorted(set(r["bucket"] for r in scored))
    print("\n== 1. replication: eval-level naive edge ==")
    for b in buckets:
        for grp in (True, False):
            sel = [r for r in scored if r["bucket"] == b and r["ypass"] == grp]
            if len(sel) < 5:
                continue
            m, se, n = mean_ci([r["edge"] for r in sel])
            mp = sum(r["ypx"] for r in sel) / n
            wr = sum(r["won"] for r in sel) / n
            mt = sum(r["tte"] or 0 for r in sel) / n
            print(f"{b} {'passed' if grp else 'rejected'}: n={n} px={mp:.1f} winrate={wr:.1%} tte={mt:.0f} edge={m:+.2f} CI[{m-1.96*se:+.2f},{m+1.96*se:+.2f}]")

    print("\n== 2. TTE stratification, REJECTED cohorts (latency-mirage test) ==")
    for b in buckets:
        sel = [r for r in scored if r["bucket"] == b and not r["ypass"]]
        print(f"{b} rejected:")
        for lo, hi in ((0, 120), (120, 300), (300, 500), (500, 900)):
            band = [r for r in sel if r["tte"] is not None and lo <= r["tte"] < hi]
            if len(band) < 5:
                continue
            m, se, n = mean_ci([r["edge"] for r in band])
            mp = sum(r["ypx"] for r in band) / n
            print(f"  tte {lo}-{hi}: n={n} px={mp:.1f} edge={m:+.2f} CI[{m-1.96*se:+.2f},{m+1.96*se:+.2f}]")

    print("\n== 3. decision-level veto stratification, REJECTED (stale-book test) ==")
    for b in buckets:
        sel = [r for r in scored if r["bucket"] == b and not r["ypass"]]
        groups = defaultdict(list)
        for r in sel:
            prc = r.get("prc") or ""
            dec = r.get("decision") or ""
            if "STALE" in prc.upper() or "SKEW" in prc.upper():
                k = "stale-snapshot decision"
            elif dec in ("NO_TRADE", "no_trade"):
                k = "clean no-trade decision"
            else:
                k = f"other ({dec})"
            groups[k].append(r)
        print(f"{b} rejected:")
        for k, band in sorted(groups.items()):
            if len(band) < 5:
                print(f"  {k}: n={len(band)} (too few)")
                continue
            m, se, n = mean_ci([r["edge"] for r in band])
            print(f"  {k}: n={n} edge={m:+.2f} CI[{m-1.96*se:+.2f},{m+1.96*se:+.2f}]")
        # top reason codes census
        cnt = defaultdict(int)
        for r in sel:
            cnt[r.get("prc") or "?"] += 1
        top = sorted(cnt.items(), key=lambda kv: -kv[1])[:6]
        print(f"  top prc: {top}")

    print("\n== 4. price-band winrates, REJECTED (compression check) ==")
    for b in buckets:
        sel = [r for r in scored if r["bucket"] == b and not r["ypass"]]
        print(f"{b} rejected:")
        for lo, hi in ((0, 25), (25, 45), (45, 60), (60, 80), (80, 101)):
            band = [r for r in sel if lo <= r["ypx"] < hi]
            if len(band) < 8:
                continue
            wr = sum(r["won"] for r in band) / len(band)
            mp = sum(r["ypx"] for r in band) / len(band)
            print(f"  px {lo}-{hi}: n={len(band)} meanPx={mp:.1f} winrate={wr:.1%} implied={mp:.0f}%")

    print("\n== 5. per-market dedup sensitivity ==")
    rng = random.Random(17)
    for b in buckets:
        for grp in (True, False):
            sel = [r for r in scored if r["bucket"] == b and r["ypass"] == grp]
            bym = {}
            for r in sel:
                if r["ticker"] not in bym or rng.random() < 0.5:
                    bym[r["ticker"]] = r
            mk = list(bym.values())
            if len(mk) < 5:
                continue
            m, se, n = mean_ci([r["edge"] for r in mk])
            mp = sum(r["ypx"] for r in mk) / n
            print(f"{b} {'passed' if grp else 'rejected'}: mkts={n} px={mp:.1f} edge={m:+.2f} CI[{m-1.96*se:+.2f},{m+1.96*se:+.2f}]")


if __name__ == "__main__":
    main()
