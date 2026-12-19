"""Realized-fill baseline measurement — the validation instrument required
by the 2026-12-19 audit-methodology correction.

Measures ACTUAL entry fills (no counterfactual fill assumptions) held to
settlement, stratified by price band and TTE-at-fill.  Before any lane
promotion/demotion decision based on settlement-counterfactual cohort
economics, compare the counterfactual claim against the realized baseline
in the same price x TTE cell — the counterfactual instrument was falsified
on 2026-12-19 for fast markets (mirror-cohort: claimed +11c where realized
fills lose -6..-10c).

Edge definition per fill: settlement payoff - entry price - per-contract
fee, in cents per contract, using the fill's own venue fee record.  This
measures ENTRY quality only (hold-to-settlement), independent of what
exit actually happened — the exact apples-to-apples comparison unit for
counterfactual cohort claims.

Usage: py -3 scripts/measure_realized_fill_baselines.py [--days N]
"""
import json
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime


def to_epoch(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def parse_expiry_simple(ticker):
    """Lightweight expiry parser for KX<ASSET>15M-<YY><MON><DD><HHMM>-xx tickers.
    Falls back to the full system parser if available."""
    try:
        from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker
        return parse_expiry_from_ticker(ticker)
    except Exception:
        pass
    import re
    months = {m: i + 1 for i, m in enumerate(
        ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})-", ticker.upper())
    if not m:
        return 0.0
    yy, mon, dd, hh, mm = int(m.group(1)), months.get(m.group(2), 0), int(m.group(3)), int(m.group(4)), int(m.group(5))
    if not mon:
        return 0.0
    # ticker times are exchange-local (ET); convert via fixed offset handling
    # in the full parser — here approximate with UTC for relative TTE use only.
    try:
        from zoneinfo import ZoneInfo
        dt = datetime(2000 + yy, mon, dd, hh, mm, tzinfo=ZoneInfo("America/New_York"))
        return dt.timestamp()
    except Exception:
        return 0.0


def load_settlements(path="logs/settlement_outcomes.jsonl"):
    out = {}
    for line in open(path, encoding="utf-8", errors="replace"):
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("event_type") == "settlement_outcome" and r.get("ticker"):
            out[r["ticker"]] = int(r.get("resolved_yes") or 0)
    return out


def main():
    days = None
    if "--days" in sys.argv:
        days = float(sys.argv[sys.argv.index("--days") + 1])
    import time
    cutoff = time.time() - days * 86400 if days else 0

    sett = load_settlements()
    con = sqlite3.connect("file:data/kalshi_fills.db?mode=ro", uri=True, timeout=30)
    cur = con.cursor()
    cur.execute(
        "SELECT market_ticker, side, count_fp, yes_price_dollars, no_price_dollars, "
        "fee_cost, created_time, liquidity_role FROM kalshi_fills WHERE action='buy'"
    )
    rows = cur.fetchall()
    con.close()

    tte_bands = [(0, 120), (120, 300), (300, 500), (500, 900)]
    px_bands = [(0, 30), (30, 50), (50, 101)]
    grid = defaultdict(lambda: [0, 0.0])
    band_only = defaultdict(lambda: [0, 0.0, 0])
    ntot = nskip = 0
    for ticker, side, cnt, yp, np_, fee, ctime, role in rows:
        if ticker not in sett:
            continue
        ct = to_epoch(ctime)
        if ct is None or ct < cutoff:
            continue
        exp = parse_expiry_simple(ticker)
        if not exp:
            nskip += 1
            continue
        tte = exp - ct
        if not (0 <= tte <= 900):
            continue
        cnt = float(cnt or 1)
        if side == "yes":
            px = float(yp) * 100.0
            payoff = 100.0 if sett[ticker] else 0.0
        else:
            px = float(np_) * 100.0
            payoff = 100.0 if not sett[ticker] else 0.0
        if px <= 0:
            continue
        fee_c = float(fee or 0) * 100.0 / cnt
        edge = payoff - px - fee_c
        ntot += 1
        pxb = next((f"{lo}-{hi}" for lo, hi in px_bands if lo <= px < hi), None)
        tteb = next((f"{lo}-{hi}" for lo, hi in tte_bands if lo <= tte < hi), None)
        if pxb and tteb:
            grid[(side, pxb, tteb)][0] += 1
            grid[(side, pxb, tteb)][1] += edge
        for lo, hi in ((0, 25), (25, 45), (45, 60), (60, 80), (80, 101)):
            if lo <= px < hi:
                k = (side, f"{lo}-{hi}")
                band_only[k][0] += 1
                band_only[k][1] += edge
                band_only[k][2] += 1 if payoff > 0 else 0
                break

    print(f"realized buy fills scored: {ntot} (skipped {nskip})" + (f" last {days} days" if days else " all time"))
    print("\n== held-to-settlement edge by price band (c/contract) ==")
    print(f"{'side':<5}{'band':<8}{'n':>6}{'winrate':>9}{'edge':>9}")
    for (side, band), (n, se, w) in sorted(band_only.items()):
        print(f"{side:<5}{band:<8}{n:>6}{w/n:>9.1%}{se/n:>+8.2f}c")
    print("\n== edge by price x TTE-at-fill (c/ct, n) ==")
    hdr = "".join(f'{f"{lo}-{hi}s":>13}' for lo, hi in tte_bands)
    for side in ("yes", "no"):
        print(f"{side}:{'':<4}{hdr}")
        for plo, phi in px_bands:
            pxb = f"{plo}-{phi}"
            cells = []
            for lo, hi in tte_bands:
                k = (side, pxb, f"{lo}-{hi}")
                if k in grid and grid[k][0]:
                    n, se = grid[k]
                    cells.append(f"{se/n:+.1f}/{n}".rjust(13))
                else:
                    cells.append("-".rjust(13))
            print(f"  {pxb:<6}" + "".join(cells))


if __name__ == "__main__":
    main()
