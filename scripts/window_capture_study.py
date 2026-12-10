"""Window capture study — one record per asset x 15-minute market window.

Answers the reviewer's core questions on the decision spine
(data/decision_spine.pkl, ~4.7d, all five assets):

  1. In how many unique windows was the eventual winner available at a
     purchasable price (ask path reconstruction)?
  2. In how many did the model identify that side while it was cheap
     (contemporaneous detectability, not hindsight)?
  3. What would a frozen, side-agnostic entry policy have earned across
     winners AND losers (settlement counterfactual P&L)?
  4. Missed-trade waterfall: for each window, the dominant reason no
     production trade happened.

Policy counterfactual is causal: per ticker, rows sorted by decision_ts;
the FIRST eval whose side clears (expected_net_ev_cents >= T) and
(counterfactual_execution_status == FULLY_EXECUTABLE) is the entry; ties
within a timestamp take the higher-EV side.  P&L uses the ledger's own
counterfactual_*_pnl_cents (settlement payoff - executable entry - modeled
fees, q_assumed contracts).  This prices hold-to-settlement only.

    python scripts/window_capture_study.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PKL = "data/decision_spine.pkl"
OUT_JSON = "reports/window_capture_study.json"
OUT_CSV = "reports/window_capture_study.csv"

MONTHS = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}

# Price bands (cents) for "winner purchasable" availability.
ASK_BANDS = [80, 90, 95, 98]


def expiry_utc(ticker: str) -> float | None:
    """KXBTC15M-26NOV191300-00 -> epoch UTC (ET window end; Nov = EST UTC-5)."""
    try:
        core = str(ticker).split("-")[1]
        yy = 2000 + int(core[:2])
        mo = MONTHS[core[2:5]]
        dd = int(core[5:7])
        hh = int(core[7:9]); mm = int(core[9:11])
        import datetime as _dt
        et = _dt.datetime(yy, mo, dd, hh, mm, tzinfo=_dt.timezone(
            _dt.timedelta(hours=-5)))
        return et.timestamp()
    except Exception:
        return None


def asset_of(ticker: str) -> str:
    t = str(ticker)
    for a in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        if f"KX{a}15M" in t:
            return a
    return "?"


def _side_pnl(first: pd.DataFrame) -> pd.Series:
    """Counterfactual settlement P&L (cents) for the row's held side."""
    yes = pd.to_numeric(first["counterfactual_yes_pnl_cents"],
                        errors="coerce")
    no = pd.to_numeric(first["counterfactual_no_pnl_cents"],
                       errors="coerce")
    return pd.Series(np.where(first["side_l"] == "yes", yes, no),
                     index=first.index).fillna(0.0)


def waterfall_label(g: pd.DataFrame, best: pd.Series | None) -> str:
    """Dominant reason no production trade happened in this window."""
    if len(g) == 0:
        return "no_evals"
    if bool(g["selected"].fillna(0).astype(bool).any()) or g["fill_id"].notna().any():
        return "traded"
    if best is None:
        return "no_executable_eval"
    ex = str(best.get("exclusion_reason") or "")
    dec = str(best.get("decision") or "")
    if "threshold" in ex or "edge_below" in ex:
        if float(best.get("expected_net_ev_cents") or -999) > 0:
            return "positive_ev_below_threshold"
        return "edge_below_threshold"
    if "no_positive" in ex:
        return "negative_net_ev"
    if ex in ("", "nan"):
        if dec == "ENTER":
            return "enter_no_fill"
        return "unclassified"
    if "evidence" in ex or "challenge" in ex or "transfer" in ex or "margin" in ex:
        return "evidence_gate"
    if "depth" in ex or "book" in ex or "stale" in ex:
        return "book_quality"
    return f"other:{ex[:40]}"


def main() -> int:
    df = pd.read_pickle(PKL)
    print(f"spine rows: {len(df)}, tickers: {df['ticker'].nunique()}")

    df = df[df["settled_yes"].notna()].copy()
    df["asset"] = df["ticker"].map(asset_of)
    df["expiry"] = df["ticker"].map(expiry_utc)
    df["tte"] = df["expiry"] - pd.to_numeric(df["decision_ts"], errors="coerce")
    df.loc[df["tte"] < 0, "tte"] = np.nan
    df["side_l"] = df["side"].astype(str).str.lower()
    df["winner_side"] = np.where(df["settled_yes"] == 1, "yes", "no")
    df["is_winner_eval"] = df["side_l"] == df["winner_side"]
    df["exec_px"] = pd.to_numeric(df["executable_entry_price_cents"], errors="coerce")
    df["ev"] = pd.to_numeric(df["expected_net_ev_cents"], errors="coerce")
    df["req"] = pd.to_numeric(df["required_edge_cents"], errors="coerce")
    df["p"] = pd.to_numeric(df["calibrated_probability"], errors="coerce")
    df["full_exec"] = df["counterfactual_execution_status"] == "FULLY_EXECUTABLE"
    df["entered"] = df["selected"].fillna(0).astype(bool) | df["fill_id"].notna()
    df = df.sort_values(["ticker", "decision_ts"])

    # ── A. Per-window capture records ────────────────────────────────────
    wins = []
    for ticker, g in df.groupby("ticker", sort=False):
        w = g["winner_side"].iloc[0]
        we = g[g["is_winner_eval"]]
        rec = {
            "ticker": ticker,
            "asset": g["asset"].iloc[0],
            "expiry": float(g["expiry"].iloc[0]) if pd.notna(g["expiry"].iloc[0]) else None,
            "settled_yes": int(g["settled_yes"].iloc[0]),
            "winner": w,
            "n_evals": int(len(g)),
            "n_winner_evals": int(len(we)),
            "eval_tte_min": float(g["tte"].min()) if g["tte"].notna().any() else None,
            "eval_tte_max": float(g["tte"].max()) if g["tte"].notna().any() else None,
            "traded": bool(g["entered"].any()),
        }
        # Winner ask path (only executable-priced winner-side evals)
        we_px = we[we["exec_px"].notna()]
        if len(we_px):
            rec["winner_ask_min"] = float(we_px["exec_px"].min())
            rec["winner_ask_p10"] = float(we_px["exec_px"].quantile(0.10))
            for b in ASK_BANDS:
                rec[f"frac_ask_le_{b}"] = float((we_px["exec_px"] <= b).mean())
            # duration proxy: fraction of winner evals cheap — repeated
            # evals ~ every cycle, so fraction approximates time share
            rec["winner_ask_med"] = float(we_px["exec_px"].median())
        else:
            for b in ASK_BANDS:
                rec[f"frac_ask_le_{b}"] = np.nan
            rec.update({"winner_ask_min": np.nan, "winner_ask_p10": np.nan,
                        "winner_ask_med": np.nan})
        # Best winner-side candidate by EV among fully-executable rows
        we_fe = we[we["full_exec"] & we["ev"].notna()]
        if len(we_fe):
            bi = we_fe["ev"].idxmax()
            b = g.loc[bi]
            rec["best_winner_ev"] = float(b["ev"])
            rec["best_winner_tte"] = float(b["tte"]) if pd.notna(b["tte"]) else None
            rec["best_winner_ask"] = float(b["exec_px"])
            rec["best_winner_p"] = float(b["p"]) if pd.notna(b["p"]) else None
            rec["best_winner_excl"] = str(b["exclusion_reason"])
            rec["best_winner_decision"] = str(b["decision"])
            rec["best_winner_cf_status"] = str(b["counterfactual_execution_status"])
        else:
            rec.update({"best_winner_ev": np.nan, "best_winner_tte": np.nan,
                        "best_winner_ask": np.nan, "best_winner_p": np.nan,
                        "best_winner_excl": "", "best_winner_decision": "",
                        "best_winner_cf_status": ""})
        # Best candidate overall (any side) for the waterfall
        fe = g[g["full_exec"] & g["ev"].notna()]
        best = fe.loc[fe["ev"].idxmax()] if len(fe) else None
        rec["best_any_ev"] = float(best["ev"]) if best is not None else np.nan
        rec["waterfall"] = waterfall_label(g, best)
        wins.append(rec)

    W = pd.DataFrame(wins)
    W["asset"] = W["asset"].astype(str)
    Path(OUT_CSV).parent.mkdir(exist_ok=True)
    W.to_csv(OUT_CSV, index=False)
    print(f"windows: {len(W)} across {W['asset'].nunique()} assets")

    # ── B. Aggregate capture stats ───────────────────────────────────────
    agg = {}
    for a in ["BTC", "ETH", "SOL", "XRP", "DOGE", "?"]:
        g = W[W["asset"] == a]
        if not len(g):
            continue
        agg[a] = {
            "windows": int(len(g)),
            "traded": int(g["traded"].sum()),
            "winner_ask_le95_frac_med": float(g["frac_ask_le_95"].median()),
            "winner_ask_le90_frac_med": float(g["frac_ask_le_90"].median()),
            "winner_ask_min_med": float(g["winner_ask_min"].median()),
            "best_winner_ev_p50": float(g["best_winner_ev"].median()),
            "best_winner_ev_p90": float(g["best_winner_ev"].quantile(0.9)),
            "best_winner_ev_max": float(g["best_winner_ev"].max()),
            "frac_best_winner_ev_pos": float((g["best_winner_ev"] > 0).mean()),
        }

    # ── C. Missed-trade waterfall ────────────────────────────────────────
    wf = W["waterfall"].value_counts().to_dict()
    wf_assets = {}
    for a, g in W.groupby("asset"):
        wf_assets[str(a)] = g["waterfall"].value_counts().to_dict()

    # ── D. Frozen-policy counterfactual (the money table) ────────────────
    # Causal first-qualifying-eval per ticker; one side per market.
    pol = {}
    base = df[df["full_exec"] & df["ev"].notna()].copy()
    for thr in [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0]:
        q = base[base["ev"] >= thr]
        # per (ticker, decision_ts) keep max-EV row, then first ts per ticker
        q = q.sort_values(["ticker", "decision_ts", "ev"],
                          ascending=[True, True, False])
        first = q.drop_duplicates("ticker", keep="first")
        pnl = _side_pnl(first)
        # per-contract cents; q_assumed already inside the column
        by_asset = {}
        for a, g in first.groupby("asset"):
            gp = pnl.loc[g.index]
            by_asset[str(a)] = {
                "entries": int(len(g)),
                "markets": int(g["ticker"].nunique()),
                "pnl_cents": float(gp.sum()),
                "mean_cents": float(gp.mean()),
                "win_rate": float((gp > 0).mean()),
            }
        pol[f"ev_ge_{thr}"] = {
            "entries": int(len(first)),
            "markets": int(first["ticker"].nunique()),
            "total_pnl_cents": float(pnl.sum()),
            "mean_cents_per_entry": float(pnl.mean()),
            "median_cents": float(pnl.median()),
            "win_rate": float((pnl > 0).mean()),
            "by_asset": by_asset,
        }

    # Same but gated on lower_confidence_bound (conservative claim)
    df["lcb"] = pd.to_numeric(df["lower_confidence_bound_ev_cents"],
                              errors="coerce")
    base_lcb = df[df["full_exec"] & df["lcb"].notna()].copy()
    pol_lcb = {}
    for thr in [0.0, 1.0, 2.0, 3.0]:
        q = base_lcb[base_lcb["lcb"] >= thr]
        q = q.sort_values(["ticker", "decision_ts", "lcb"],
                          ascending=[True, True, False])
        first = q.drop_duplicates("ticker", keep="first")
        pnl = _side_pnl(first)
        pol_lcb[f"lcb_ge_{thr}"] = {
            "entries": int(len(first)),
            "total_pnl_cents": float(pnl.sum()),
            "mean_cents": float(pnl.mean()),
            "win_rate": float((pnl > 0).mean()),
        }

    # ── E. Detectability vs availability ─────────────────────────────────
    # Among windows where winner ask <= 95c at some point, how often did the
    # model's winner-side p imply claim > 0 (p*100 - ask > 0)?
    detect = {}
    for thr_p in [0.0, 1.0, 2.0, 3.0]:
        # per window: best winner-side (p*100 - exec_px) among full_exec rows
        we_fe = df[df["is_winner_eval"] & df["full_exec"]
                   & df["exec_px"].notna() & df["p"].notna()].copy()
        we_fe["claim_c"] = we_fe["p"] * 100.0 - we_fe["exec_px"]
        best = we_fe.groupby("ticker")["claim_c"].max()
        joined = W.set_index("ticker")["winner_ask_min"].to_frame().join(best)
        avail = joined[joined["winner_ask_min"] <= 95.0]
        detect[f"claim_ge_{thr_p}"] = {
            "windows_winner_le95": int(len(avail)),
            "windows_model_claim_ge": int((avail.iloc[:, 1] >= thr_p).sum()),
            "frac": float((avail.iloc[:, 1] >= thr_p).mean()) if len(avail) else None,
        }

    rep = {
        "note": "window = one KX*15M market; winner = settled_yes; "
                "ask path = executable_entry_price_cents on winner-side "
                "evals; policy = first causal eval with ev>=thr & "
                "FULLY_EXECUTABLE, hold to settlement, modeled fees",
        "n_rows": int(len(df)),
        "n_windows": int(len(W)),
        "span_days": float((df["decision_ts"].max() - df["decision_ts"].min()) / 86400),
        "by_asset": agg,
        "waterfall": wf,
        "waterfall_by_asset": wf_assets,
        "policy_ev_thresholds": pol,
        "policy_lcb_thresholds": pol_lcb,
        "detectability": detect,
    }
    Path(OUT_JSON).write_text(json.dumps(rep, indent=2, default=str))
    print(json.dumps({k: rep[k] for k in
                      ["n_windows", "by_asset", "waterfall",
                       "policy_ev_thresholds", "detectability"]},
                     indent=2, default=str)[:9000])
    print(f"wrote {OUT_JSON} and {OUT_CSV}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
