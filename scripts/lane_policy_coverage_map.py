"""Lane-policy coverage map: for each (price_cents, side) resolve which lanes
admit, which allocator band applies, canonical range, and moneyness caps.

Pure analysis — calls the SAME functions production uses. No live changes.
Output: reports/lane_policy_coverage.csv + console summary of dead/reserved/
contradiction cells.
"""
import os, sys, csv, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# .env must be loaded for lane config to resolve
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from merid.risk.global_slot_allocator import _lane_entry_band_cents, GlobalSlotAllocator
from merid.event_venues.kalshi.binary_price_space import is_price_in_canonical_range
from merid.prediction import directional_regime as dr
from merid.prediction import window_quota as wq
from merid.prediction import drift_lane as dl
from merid.prediction import current_build_provisional as cbp
from merid.prediction import threshold_cells as tc

ASSETS = ["BTC", "ETH", "SOL", "XRP", "DOGE"]
SIDES = ["yes", "no"]

# lane -> (admission band_match fn or None=generic, enabled flag fn or bool,
#          declared TTE window (s) from lane audit, route)
LANES = [
    ("settlement_convergence", None, True, (15, 150), "taker_ioc"),
    ("pinned_fav", lambda p: dr.pinned_fav_band_match(p), True, (45, 840), "maker_bid"),
    ("late_edge_probe", lambda p: dr.late_edge_probe_band_match(p), True, (60, 120), "maker_bid"),
    ("drift_fav", lambda p: dl.drift_band_match(p), True, (180, 840), "maker_bid"),
    ("late_taker_ioc", lambda p: dl.late_taker_band_match(p), True, (120, 240), "taker"),
    ("cheap_no_settle", lambda p: dl.cheap_no_band_match(p), False, (240, 900), "maker_bid"),
    ("trend_yes_hi", lambda p: dr.trend_yes_hi_band_match(p), False, (120, 600), "generic"),
    ("window_quota", lambda p: wq.quota_band_match(p), False, (120, 780), "taker_ioc"),
    ("current_build_provisional", None, True, (120, 600), "maker"),
    ("evidence_cell_escape", None, True, (120, 600), "maker"),
    ("marginal_band", None, True, (180, 900), "taker_or_emm"),
    ("empirical_marginal_maker", None, True, (240, 600), "maker_bid"),
    ("threshold_cell", None, True, (120, 600), "maker"),
    ("maker_bid", None, True, (0, 900), "maker_bid"),
    ("canary_taker", None, True, (0, 900), "taker"),
    ("canary_maker", None, True, (0, 900), "maker"),
    ("reversal_scalp", None, False, (120, 600), "generic"),
    ("cheap_tail_canary", None, False, (120, 900), "maker"),
]

# price bands declared per lane (from lane audit; None = domain functions)
DECLARED_BANDS = {
    # settlement allocator band is [MIN_ENTRY=25, MAX_PRICE=99]; the lane's
    # own admission bound is own-side ask <=99 but nothing below 25 can ever
    # allocate, so the executable domain is 25-99.
    "settlement_convergence": (25, 99),
    "current_build_provisional": (20, 89),
    "evidence_cell_escape": (20, 89),
    "marginal_band": (50, 89),
    "empirical_marginal_maker": (50, 89),
    "late_taker_ioc": (50, 60),
    "drift_fav": (40, 74),
    "cheap_no_settle": (25, 40),
}

def lane_admits(lane, band_fn, price):
    """Admission = declared band contains price AND (band_match fn passes if present)."""
    lo, hi = DECLARED_BANDS.get(lane, (1, 99))
    if not (lo <= price <= hi):
        return False
    if band_fn is not None:
        try:
            return bool(band_fn(float(price)))
        except Exception:
            return False
    return True

def main():
    rows = []
    for side in SIDES:
        canon = is_price_in_canonical_range(50, side)  # sanity
        for price in range(1, 100):
            canon_ok = is_price_in_canonical_range(price, side)
            admitting = []
            reserving = []   # band_match True but lane disabled
            for lane, bfn, enabled, tte, route in LANES:
                if lane_admits(lane, bfn, price):
                    (admitting if enabled else reserving).append(lane)
            # allocator resolution: first admitting lane with a band entry wins?
            # production: decision_lane stamped by admission; allocator uses that lane's band.
            alloc_bands = {}
            for lane in admitting + reserving:
                try:
                    b = _lane_entry_band_cents(lane)
                except Exception:
                    b = None
                alloc_bands[lane] = b
            # does ANY admitting lane's allocator band (or generic fallback) cover price?
            alloc_ok_any = False
            alloc_detail = {}
            for lane in admitting:
                b = alloc_bands.get(lane)
                if b is None:
                    lo, hi = GlobalSlotAllocator.MIN_ENTRY_CENTS, GlobalSlotAllocator.MAX_ENTRY_CENTS if hasattr(GlobalSlotAllocator,'MAX_ENTRY_CENTS') else 80
                    lo, hi = 25, 80
                else:
                    lo, hi = b
                ok = lo <= price <= hi
                alloc_detail[lane] = (lo, hi, ok)
                if ok:
                    alloc_ok_any = True
            # moneyness caps per asset (worst case: any asset blocks?)
            money_ok = {}
            for asset in ASSETS:
                try:
                    cap = dr._moneyness_max_entry_price_cents(side, asset)
                    money_ok[asset] = (cap is None) or (price <= cap)
                except Exception:
                    money_ok[asset] = True
            money_all = all(money_ok.values())
            money_any = any(money_ok.values())

            # _cand_in_range semantics: canonical side-aware range OR any
            # lane band (quota/pf/_lane_entry_band_cents) admits the price.
            # alloc_ok_any already encodes lane-band coverage for admitting
            # lanes, so downstream_ok = canonical OR lane-band coverage.
            downstream_ok = canon_ok or alloc_ok_any
            if admitting and downstream_ok:
                verdict = "ELIGIBLE"
            elif reserving and not admitting:
                verdict = "RESERVED_ONLY"
            elif admitting and not downstream_ok:
                verdict = "CONTRADICTION_ALLOC" if not canon_ok else "CONTRADICTION_MIXED"
            elif not admitting and not reserving:
                verdict = "DEAD_NO_LANE"
            else:
                verdict = "MIXED"
            if admitting and canon_ok and alloc_ok_any and not money_all:
                verdict += "|MONEY_PARTIAL"
            rows.append({
                "side": side, "price": price, "canonical_ok": canon_ok,
                "verdict": verdict,
                "admitting": "|".join(admitting), "reserving": "|".join(reserving),
                "alloc": json.dumps(alloc_detail),
                "money": json.dumps(money_ok),
            })

    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "reports", "lane_policy_coverage.csv")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)

    from collections import Counter
    c = Counter(r["verdict"] for r in rows)
    print("cells:", len(rows))
    for k, v in c.most_common():
        print(f"  {k}: {v}")
    print("\nContradiction cells (lane admits, downstream kills):")
    for r in rows:
        if "CONTRADICTION" in r["verdict"]:
            print(f"  {r['side']}@{r['price']}c -> {r['verdict']} admit={r['admitting']} alloc={r['alloc']}")
    print("\nwrote", out)

if __name__ == "__main__":
    main()
