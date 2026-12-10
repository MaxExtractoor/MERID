"""Regime-conditional audit harness — offline simulation of system behavior
across market regimes.

Methodology (research-grounded, see reports/REGIME_AUDIT_*.md):
- Causal regime labels only: every measurement at time t uses strictly data
  up to t (the HMM literature's filtered-posterior principle).  No smoothing,
  no lookahead.
- Pre-specified regime taxonomy: fixed ex-ante thresholds, no regime snooping.
- Counterfactual measurement over re-simulation: the audit/evidence stores
  already recorded every decision and every vetoed candidate's settlement
  outcome — regime-conditional behavior is measured, not re-run.
- Vol-stress simulation: recomputing convergence claims at true trailing
  realized vol vs the clamped value quantifies what the 2026-12-03 cap fix
  changes per regime.

Outputs: reports/regime_audit_<ts>.json + .md
"""

import json
import math
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

sys.dont_write_bytecode = True

# ---------------------------------------------------------------------------
# Pre-specified regime taxonomy — fixed ex-ante, aligned with the 2026-12-03
# vol cap refit.  Do NOT tune these thresholds on the output (regime snooping).
# ---------------------------------------------------------------------------
VOL_BUCKETS = [
    ("LOW", 0.0, 0.50),
    ("NORMAL", 0.50, 0.90),
    ("HIGH", 0.90, 1.50),
    ("CRASH", 1.50, 99.0),
]
TREND_BUCKETS = [
    ("DOWN", -99.0, -0.003),   # trailing 60m return < -0.3%
    ("FLAT", -0.003, 0.003),
    ("UP", 0.003, 99.0),
]
VOL_WINDOW_S = 1800       # trailing realized-vol estimation window (30m)
TREND_WINDOW_S = 3600     # trailing trend window (60m)
SECONDS_PER_YEAR = 365.0 * 24 * 3600

ASSETS = ["BTC", "ETH", "SOL", "XRP", "DOGE"]


def load_ticks(db_path="data/cf_rti_ticks.db"):
    """Load RTI ticks per asset: sorted lists of (ts_ms, value)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    conn.execute("PRAGMA query_only=1")
    ticks = defaultdict(list)
    # index scan per asset is much faster than a full scan on the spindle
    for asset in ASSETS:
        rows = conn.execute(
            "SELECT src_ts_ms, value FROM rti_ticks WHERE asset=? ORDER BY src_ts_ms ASC",
            (asset,),
        ).fetchall()
        ticks[asset] = [(r[0], float(r[1])) for r in rows if r[1]]
    conn.close()
    return ticks


def build_regime_fn(asset_ticks):
    """Return fn(asset, ts_ms) -> (vol_ann, trend_ret, regime_label), causal.

    Binary-search the tick array; trailing windows only.  Realized vol:
    sum of squared log returns within the trailing window, annualized —
    the standard quadratic-variation estimator at tick frequency.
    """
    import bisect

    arrays = {
        a: ([t for t, _ in rows], [v for _, v in rows])
        for a, rows in asset_ticks.items()
    }

    def regime(asset, ts_ms):
        arr = arrays.get(asset)
        if not arr or not arr[0]:
            return None, None, "UNKNOWN"
        ts_arr, v_arr = arr
        end = bisect.bisect_right(ts_arr, ts_ms)
        # --- trailing realized vol over VOL_WINDOW_S ---
        start_vol = bisect.bisect_left(ts_arr, ts_ms - VOL_WINDOW_S * 1000)
        n = end - start_vol
        vol_ann = None
        if n >= 20:
            seg_t = ts_arr[start_vol:end]
            seg_v = v_arr[start_vol:end]
            sq = 0.0
            for i in range(1, len(seg_v)):
                if seg_v[i - 1] > 0 and seg_v[i] > 0:
                    r = math.log(seg_v[i] / seg_v[i - 1])
                    dt = max((seg_t[i] - seg_t[i - 1]) / 1000.0, 1e-3)
                    # per-second variance contribution normalized by dt
                    sq += (r * r) / dt * dt  # sum r^2; per-sec scaling below
            span_s = max((seg_t[-1] - seg_t[0]) / 1000.0, 1.0)
            var_per_sec = sq / span_s
            vol_ann = math.sqrt(var_per_sec * SECONDS_PER_YEAR)
        # --- trailing trend over TREND_WINDOW_S ---
        start_tr = bisect.bisect_left(ts_arr, ts_ms - TREND_WINDOW_S * 1000)
        trend = None
        if end - start_tr >= 2 and v_arr[start_tr] > 0:
            trend = (v_arr[end - 1] / v_arr[start_tr]) - 1.0 if end > start_tr else None
        # --- bucketize ---
        vb = "UNKNOWN"
        if vol_ann is not None:
            for name, lo, hi in VOL_BUCKETS:
                if lo <= vol_ann < hi:
                    vb = name
                    break
        tb = "FLAT"
        if trend is not None:
            for name, lo, hi in TREND_BUCKETS:
                if lo <= trend < hi:
                    tb = name
                    break
        return vol_ann, trend, f"{vb}/{tb}"

    return regime


def load_side_ev(days=14):
    """Vetoed/selected side evaluations with outcomes, from the audit DB.

    Dedupes to one row per (decision_id, side) — the audit emits repeated
    evaluations per market; the first per decision is the decisional one.
    """
    da = sqlite3.connect("file:data/decision_audit.db?mode=ro", uri=True, timeout=60)
    da.row_factory = sqlite3.Row
    da.execute("PRAGMA query_only=1")
    since = time.time() - days * 86400
    rows = da.execute(
        """
        SELECT se.decision_id, se.side, se.exclusion_reason,
               se.executable_entry_price_cents AS px,
               se.calibrated_probability AS p,
               se.gross_edge_cents AS edge,
               se.selected,
               d.ticker, d.asset, d.decision_ts, d.seconds_to_close AS tte
        FROM strategy_decision_side_ev se
        JOIN strategy_decisions d ON d.decision_id = se.decision_id
        WHERE d.decision_ts >= ?
        ORDER BY d.decision_ts ASC
        """,
        (since,),
    ).fetchall()
    da.close()
    return [dict(r) for r in rows]


def load_settlements(days=21):
    """Settlement outcomes per ticker from the fills ledger."""
    conn = sqlite3.connect("data/kalshi_fills.db", timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    since = datetime.fromtimestamp(time.time() - days * 86400, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """
        SELECT market_ticker, side, created_time FROM kalshi_fills
        WHERE fill_id LIKE 'settlement:%' AND created_time >= ?
        """,
        (since,),
    ).fetchall()
    conn.close()
    # settlement:<ticker>:<side> — the side that won
    out = {}
    for r in rows:
        out[r["market_ticker"]] = r["side"]
    return out


def main():
    t0 = time.time()
    print("[regime-audit] loading ticks...", flush=True)
    ticks = load_ticks()
    counts = {a: len(v) for a, v in ticks.items()}
    print(f"[regime-audit] tick counts: {counts}", flush=True)
    regime_fn = build_regime_fn(ticks)

    print("[regime-audit] loading side_ev + settlements...", flush=True)
    ev_rows = load_side_ev(days=14)
    settle = load_settlements(days=21)
    print(f"[regime-audit] side_ev rows={len(ev_rows):,} settlements={len(settle):,}", flush=True)

    # ------------------------------------------------------------------
    # Stratify: calibration + veto counterfactuals per regime
    # ------------------------------------------------------------------
    calib = defaultdict(lambda: [0.0, 0.0, 0])     # regime -> sum_p, sum_win, n
    veto_cf = defaultdict(lambda: [0.0, 0])         # (regime, reason) -> ev sum, n
    entry_cf = defaultdict(lambda: [0.0, 0])        # regime -> realized pnl, n
    vol_stress = defaultdict(lambda: [0, 0])        # regime -> entries suppressed, total

    seen = set()
    n_rows = 0
    for r in ev_rows:
        key = (r["decision_id"], r["side"])
        if key in seen:
            continue
        seen.add(key)
        ticker = r["ticker"]
        if ticker not in settle or r["px"] is None or r["p"] is None:
            continue
        n_rows += 1
        won = 1.0 if settle[ticker] == r["side"] else 0.0
        ts_ms = int(float(r["decision_ts"]) * 1000)
        vol_ann, trend, regime = regime_fn(r["asset"], ts_ms)

        # calibration: p vs realized
        calib[regime][0] += float(r["p"])
        calib[regime][1] += won
        calib[regime][2] += 1

        # realized counterfactual P&L of taking this entry at px and holding
        cf_pnl = (100.0 - float(r["px"])) if won else -float(r["px"])

        if r["exclusion_reason"]:
            reason = r["exclusion_reason"].split(":")[0][:48]
            veto_cf[(regime, reason)][0] += cf_pnl
            veto_cf[(regime, reason)][1] += 1
        elif r["selected"]:
            entry_cf[regime][0] += cf_pnl
            entry_cf[regime][1] += 1

        # vol-stress: would correct sigma have changed the confidence picture?
        # proxy: flag rows where true trailing vol exceeded the OLD cap —
        # those are the decisions whose convergence claims were inflated.
        if vol_ann is not None:
            old_caps = {"BTC": 0.90, "ETH": 1.00, "SOL": 1.10, "XRP": 1.10, "DOGE": 1.20}
            cap = old_caps.get(r["asset"], 1.20)
            vol_stress[regime][1] += 1
            if vol_ann > cap:
                vol_stress[regime][0] += 1

    # ------------------------------------------------------------------
    # Report
    # ------------------------------------------------------------------
    out = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "rows_joined": n_rows,
        "calibration_by_regime": {},
        "veto_counterfactual_by_regime": {},
        "entry_performance_by_regime": {},
        "vol_cap_exceedance_by_regime": {},
    }
    for regime, (sp, sw, n) in sorted(calib.items()):
        if n >= 30:
            out["calibration_by_regime"][regime] = {
                "n": n, "mean_p": round(sp / n, 4), "win_rate": round(sw / n, 4),
                "gap": round(sp / n - sw / n, 4),
            }
    for (regime, reason), (ev, n) in sorted(veto_cf.items()):
        if n >= 20:
            out["veto_counterfactual_by_regime"][f"{regime}|{reason}"] = {
                "n": n, "mean_holdEV_cents": round(ev / n, 2),
            }
    for regime, (ev, n) in sorted(entry_cf.items()):
        if n >= 5:
            out["entry_performance_by_regime"][regime] = {
                "n": n, "mean_holdEV_cents": round(ev / n, 2),
            }
    for regime, (supp, tot) in sorted(vol_stress.items()):
        if tot >= 30:
            out["vol_cap_exceedance_by_regime"][regime] = {
                "n": tot, "pct_true_vol_above_old_cap": round(100.0 * supp / tot, 1),
            }

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    json_path = f"reports/regime_audit_{ts}.json"
    os.makedirs("reports", exist_ok=True)
    with open(json_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"[regime-audit] wrote {json_path} in {time.time()-t0:.0f}s", flush=True)
    print(json.dumps(out, indent=2)[:3500], flush=True)


if __name__ == "__main__":
    main()
