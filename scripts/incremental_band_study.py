"""Honest incremental-band analysis for the EV-floor counterfactual.

The earlier floor table used "first qualifying eval per ticker" per floor —
NOT nested: lowering the floor changes WHICH eval qualifies first (earlier
time, different price).  This script isolates the two distinct effects:

  A) GAINED cohort: tickers that qualify at floor T but NEVER qualify at
     floor T+1 — trades a higher floor misses entirely.
  B) EARLIER-ENTRY effect: tickers qualifying at both floors — floor T
     enters at an earlier eval (lower claimed EV, different price/TTE)
     than floor T+1.  Compare realized P&L of the two entries.

Entry rule (causal, per ticker): rows sorted by decision_ts; within the
same timestamp the max-EV row wins (mirrors the system's best-edge
selection); FIRST row with ev >= floor & FULLY_EXECUTABLE is the entry.
P&L = counterfactual settlement P&L of that row's side (cents x q).

    python scripts/incremental_band_study.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PKL = "data/decision_spine.pkl"
OUT = "reports/incremental_band_study.json"

FLOORS = [0.0, 1.0, 2.0, 3.0, 4.0]


def asset_of(t):
    t = str(t)
    for a in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        if f"KX{a}15M" in t:
            return a
    return "?"


def side_pnl(row) -> float:
    col = ("counterfactual_yes_pnl_cents" if str(row["side"]).lower() == "yes"
           else "counterfactual_no_pnl_cents")
    v = row.get(col)
    try:
        return float(v) if v is not None and np.isfinite(float(v)) else 0.0
    except Exception:
        return 0.0


def first_entry(g: pd.DataFrame, floor: float):
    """First causal qualifying eval for one ticker at a given EV floor."""
    q = g[(g["ev"] >= floor) & g["fe"]]
    if q.empty:
        return None
    # sort by ts; within same ts keep max ev
    q = q.sort_values(["decision_ts", "ev"], ascending=[True, False])
    return q.iloc[0]


MONTHS = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}


def expiry_utc(ticker: str) -> float | None:
    try:
        core = str(ticker).split("-")[1]
        yy = 2000 + int(core[:2]); mo = MONTHS[core[2:5]]
        dd = int(core[5:7]); hh = int(core[7:9]); mm = int(core[9:11])
        import datetime as _dt
        et = _dt.datetime(yy, mo, dd, hh, mm, tzinfo=_dt.timezone(
            _dt.timedelta(hours=-5)))
        return et.timestamp()
    except Exception:
        return None


def main() -> int:
    df = pd.read_pickle(PKL)
    df = df[df["settled_yes"].notna()].copy()
    df["asset"] = df["ticker"].map(asset_of)
    df["ev"] = pd.to_numeric(df["expected_net_ev_cents"], errors="coerce")
    df["fe"] = df["counterfactual_execution_status"] == "FULLY_EXECUTABLE"
    df["exec_px"] = pd.to_numeric(df["executable_entry_price_cents"],
                                  errors="coerce")
    df["expiry"] = df["ticker"].map(expiry_utc)
    df["tte"] = df["expiry"] - pd.to_numeric(df["decision_ts"],
                                             errors="coerce")
    df.loc[df["tte"] < 0, "tte"] = np.nan
    df = df.sort_values(["ticker", "decision_ts", "ev"],
                        ascending=[True, True, False])

    # Per-ticker entry table across floors
    entries = {}   # ticker -> {floor: row-index or None}
    tickers = df["ticker"].unique()
    grouped = {t: g for t, g in df.groupby("ticker", sort=False)}
    for t in tickers:
        g = grouped[t]
        entries[t] = {f: first_entry(g, f) for f in FLOORS}

    # Materialize per-floor cohort frame
    rows = []
    for t, per in entries.items():
        for f, r in per.items():
            if r is None:
                continue
            rows.append({
                "ticker": t,
                "asset": asset_of(t),
                "floor": f,
                "ev_at_entry": float(r["ev"]),
                "exec_px": float(r["exec_px"]) if pd.notna(r["exec_px"]) else np.nan,
                "side": str(r["side"]).lower(),
                "tte": float(r["tte"]) if pd.notna(r.get("tte")) else np.nan,
                "pnl": side_pnl(r),
                "decision_ts": float(r["decision_ts"]),
            })
    E = pd.DataFrame(rows)
    E["pnl"] = pd.to_numeric(E["pnl"], errors="coerce").fillna(0.0)

    rep = {"floors": FLOORS, "n_tickers": int(len(tickers))}

    # ── Per-floor cohort stats ──────────────────────────────────────────
    floor_stats = {}
    for f in FLOORS:
        g = E[E["floor"] == f]
        if not len(g):
            floor_stats[str(f)] = {"entries": 0}
            continue
        floor_stats[str(f)] = {
            "entries": int(len(g)),
            "total_pnl": float(g["pnl"].sum()),
            "mean_pnl": float(g["pnl"].mean()),
            "median_pnl": float(g["pnl"].median()),
            "win_rate": float((g["pnl"] > 0).mean()),
            "by_asset": {
                a: {"n": int(len(ga)),
                    "pnl": float(ga["pnl"].sum()),
                    "mean": float(ga["pnl"].mean())}
                for a, ga in g.groupby("asset")
            },
        }
    rep["floor_stats"] = floor_stats

    # ── A. GAINED cohort: admits at T, never at T+1 ─────────────────────
    gained = {}
    for lo, hi in zip(FLOORS[:-1], FLOORS[1:]):
        lo_set = set(E[E["floor"] == lo]["ticker"])
        hi_set = set(E[E["floor"] == hi]["ticker"])
        only_lo = lo_set - hi_set
        g = E[(E["floor"] == lo) & (E["ticker"].isin(only_lo))]
        gained[f"{lo}->{hi}"] = {
            "n": int(len(g)),
            "pnl": float(g["pnl"].sum()),
            "mean": float(g["pnl"].mean()) if len(g) else None,
            "median": float(g["pnl"].median()) if len(g) else None,
            "win_rate": float((g["pnl"] > 0).mean()) if len(g) else None,
            "by_asset": {
                a: {"n": int(len(ga)), "pnl": float(ga["pnl"].sum()),
                    "mean": float(ga["pnl"].mean())}
                for a, ga in g.groupby("asset")
            } if len(g) else {},
            "ev_at_entry": {
                "p10": float(g["ev_at_entry"].quantile(0.1)) if len(g) else None,
                "p50": float(g["ev_at_entry"].median()) if len(g) else None,
                "p90": float(g["ev_at_entry"].quantile(0.9)) if len(g) else None,
            },
            "px_med": float(g["exec_px"].median()) if len(g) else None,
        }
    rep["gained_by_lowering"] = gained

    # ── B. EARLIER-ENTRY effect: admitted at both floors ────────────────
    earlier = {}
    for lo, hi in zip(FLOORS[:-1], FLOORS[1:]):
        lo_e = E[E["floor"] == lo].set_index("ticker")
        hi_e = E[E["floor"] == hi].set_index("ticker")
        both = lo_e.index.intersection(hi_e.index)
        recs = []
        for t in both:
            rl, rh = lo_e.loc[t], hi_e.loc[t]
            recs.append({
                "ticker": t, "asset": asset_of(t),
                "pnl_lo": float(rl["pnl"]), "pnl_hi": float(rh["pnl"]),
                "delta": float(rl["pnl"] - rh["pnl"]),
                "px_lo": float(rl["exec_px"]), "px_hi": float(rh["exec_px"]),
                "ev_lo": float(rl["ev_at_entry"]), "ev_hi": float(rh["ev_at_entry"]),
                "ts_lo": float(rl["decision_ts"]), "ts_hi": float(rh["decision_ts"]),
            })
        B = pd.DataFrame(recs)
        if len(B):
            earlier[f"{lo}->{hi}"] = {
                "n_both": int(len(B)),
                "earlier_entry_frac": float((B["ts_lo"] < B["ts_hi"]).mean()),
                "same_entry_frac": float((B["ts_lo"] == B["ts_hi"]).mean()),
                "delta_pnl_total": float(B["delta"].sum()),
                "delta_pnl_mean": float(B["delta"].mean()),
                "delta_pnl_median": float(B["delta"].median()),
                "frac_earlier_better": float((B["delta"] > 0).mean()),
            }
        else:
            earlier[f"{lo}->{hi}"] = {"n_both": 0}
    rep["earlier_entry_effect"] = earlier

    # ── C. Fragility check on the 1-2c claimed band ─────────────────────
    # Entries (at floor 0) whose ev_at_entry falls in [1,2): the cohort the
    # reviewer's subtraction credited with +17c/entry.
    e0 = E[E["floor"] == 0.0].copy()
    band = e0[(e0["ev_at_entry"] >= 1.0) & (e0["ev_at_entry"] < 2.0)]
    rep["band_1_2_at_floor0"] = {
        "n": int(len(band)),
        "total_pnl": float(band["pnl"].sum()),
        "mean": float(band["pnl"].mean()),
        "median": float(band["pnl"].median()),
        "win_rate": float((band["pnl"] > 0).mean()),
        "top5_pnl_share": float(
            band["pnl"].nlargest(5).sum() / band["pnl"].sum()
        ) if band["pnl"].sum() > 0 else None,
        "px_dist": {
            "p10": float(band["exec_px"].quantile(0.1)),
            "p50": float(band["exec_px"].median()),
            "p90": float(band["exec_px"].quantile(0.9)),
        },
        "by_asset": {
            a: {"n": int(len(ga)), "pnl": float(ga["pnl"].sum()),
                "mean": float(ga["pnl"].mean())}
            for a, ga in band.groupby("asset")
        },
        "top Winners": band.nlargest(8, "pnl")[[
            "ticker", "asset", "side", "exec_px", "ev_at_entry",
            "pnl"]].to_dict("records"),
    }
    # same for all bands at floor 0
    bands = {}
    for lo, hi in [(0, 1), (1, 2), (2, 3), (3, 4), (4, 99)]:
        b = e0[(e0["ev_at_entry"] >= lo) & (e0["ev_at_entry"] < hi)]
        bands[f"{lo}-{hi}"] = {
            "n": int(len(b)), "pnl": float(b["pnl"].sum()),
            "mean": float(b["pnl"].mean()) if len(b) else None,
            "median": float(b["pnl"].median()) if len(b) else None,
        }
    rep["ev_at_entry_bands_floor0"] = bands

    # ── D. BTC/XRP high-claim favorites subset (the proposed cohort) ────
    fav = e0[(e0["asset"].isin(["BTC", "XRP"]))
             & (e0["exec_px"] >= 90.0) & (e0["exec_px"] <= 98.0)
             & (e0["ev_at_entry"] >= 1.0)]
    rep["btcxrp_fav_ev1"] = {
        "n": int(len(fav)),
        "pnl": float(fav["pnl"].sum()),
        "mean": float(fav["pnl"].mean()) if len(fav) else None,
        "median": float(fav["pnl"].median()) if len(fav) else None,
        "win_rate": float((fav["pnl"] > 0).mean()) if len(fav) else None,
        "by_asset": {
            a: {"n": int(len(ga)), "pnl": float(ga["pnl"].sum()),
                "mean": float(ga["pnl"].mean())}
            for a, ga in fav.groupby("asset")
        } if len(fav) else {},
    }
    # and with the high-claim>=3 condition preserved
    fav3 = e0[(e0["asset"].isin(["BTC", "XRP"]))
              & (e0["exec_px"] >= 90.0) & (e0["exec_px"] <= 98.0)
              & (e0["ev_at_entry"] >= 3.0)]
    rep["btcxrp_fav_ev3"] = {
        "n": int(len(fav3)),
        "pnl": float(fav3["pnl"].sum()),
        "mean": float(fav3["pnl"].mean()) if len(fav3) else None,
        "win_rate": float((fav3["pnl"] > 0).mean()) if len(fav3) else None,
    }

    Path(OUT).write_text(json.dumps(rep, indent=2, default=str))
    print(json.dumps(rep, indent=2, default=str)[:12000])
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
