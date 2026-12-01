#!/usr/bin/env python
"""Refit data/probability_tail_calibration.json from observed
(ticker, side, held_price) -> settlement pairs, deduplicated to market
granularity.

.. warning::
    CANONICAL LIVE REFIT: ``scripts/refit_tail_calibration_evidence.py``.
    This script sources ``logs/rejected_candidates.jsonl`` (rotated, thin,
    regime-windowed) unioned with entry fills — it produced the biased
    2026-12-01 artifact (n_yes=3636) that learned "favorites lose" and
    crushed model probabilities by up to ~29pts, suppressing settlement /
    pinned-fav edge.  The evidence script sources the dense
    ``evidence_outcome_rows`` store (~158k deduped obs, veto-dominated
    counterfactuals) and yields a market-calibrated curve (price ~= win
    rate).  Prefer the evidence script for the live artifact; this script
    is retained for quick thin-window diagnostics only.

Data sources (union):
  * logs/rejected_candidates.jsonl — gate-rejected candidates carry
    (ticker, side, held_price_cents); deduped to (ticker, side, 2c bucket).
  * data/kalshi_fills.db entries — first buy fill per (ticker, side).
  * logs/settlement_outcomes.jsonl — ticker -> winning side.

Produces a REAL per-side PAVA fit for both YES-held and NO-held contracts,
replacing the previous dual-mirror NO curve (no_source=yes_dual).  This lets
the settlement-aligned exit evaluator approve justified NO-side salvage exits
(model_inputs_satisfactory clears when the artifact is not dual-provisional).
"""
import argparse
import bisect
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict

sys.path.insert(0, ".")
from merid.risk.probability.tail_calibrator import _pava_isotonic  # noqa: E402

OUT_PATH = "data/probability_tail_calibration.json"
PRICE_FLOOR = 0.05
PRICE_CAP = 0.99
SIDES = ("yes", "no")

# Per-asset curves: each asset's bucket rates are shrunk toward the pooled
# curve with KAPPA pseudo-observations (hierarchical recalibration — thin
# cells inherit the pooled estimate, thick cells keep asset signal).
# Empirical-Bayes Beta prior: shrunk_wr = (wins + KAPPA * pooled(p)) / (n + KAPPA).
ASSET_SHRINK_KAPPA = float(os.getenv("MERID_TAIL_REFIT_ASSET_KAPPA", "25"))
MIN_ASSET_OBS = int(os.getenv("MERID_TAIL_REFIT_MIN_ASSET_OBS", "500"))
_SERIES_RE = re.compile(r"^KX([A-Z]+)15M")


def _asset_of_ticker(ticker: str) -> str:
    m = _SERIES_RE.match(str(ticker).upper())
    return m.group(1) if m else ""


def _parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(
            str(ts).replace("Z", "+00:00")
        ).timestamp()
    except Exception:
        return None


def _load_outcomes(path, since_ts=None):
    """ticker -> outcome, optionally restricted to settlements >= since_ts.

    ``settlement_timestamp_utc`` is the exchange's settlement instant; the
    window keys on it (not observation time) so a refit sees exactly the
    markets whose outcomes belong to the current regime.
    """
    outcomes = {}
    if not os.path.exists(path):
        return outcomes
    with open(path, errors="replace") as f:
        for line in f:
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("event_type") == "settlement_outcome" and d.get("outcome") in SIDES:
                if since_ts is not None:
                    st = _parse_iso(d.get("settlement_timestamp_utc"))
                    if st is None or st < since_ts:
                        continue
                outcomes[d["ticker"]] = d["outcome"]
    return outcomes


def _iter_rejected(path, outcomes):
    """(ticker, side, held_price) deduped to (ticker, side, 2c bucket)."""
    seen = set()
    if not os.path.exists(path):
        return
    with open(path, errors="replace") as f:
        for line in f:
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("type") != "rejected_candidate":
                continue
            tk, side, hp = d.get("ticker"), (d.get("side") or "").lower(), d.get("held_price_cents")
            if side not in SIDES or hp is None or tk not in outcomes:
                continue
            p = float(hp) / 100.0
            if not (PRICE_FLOOR <= p <= PRICE_CAP):
                continue
            key = (tk, side, int(p * 50))
            if key in seen:
                continue
            seen.add(key)
            yield tk, side, p


def _iter_fills(db_path, outcomes):
    """(ticker, side, held_price) — first buy fill per (ticker, side)."""
    if not os.path.exists(db_path):
        return
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute(
            "SELECT ticker, action, price_cents FROM fills "
            "WHERE action LIKE 'buy%' ORDER BY ts_ms"
        ).fetchall()
    except Exception:
        rows = []
    con.close()
    seen = set()
    for tk, act, cents in rows:
        side = "yes" if "yes" in str(act) else "no"
        if tk not in outcomes or (tk, side) in seen:
            continue
        seen.add((tk, side))
        p = (cents or 0) / 100.0
        if PRICE_FLOOR <= p <= PRICE_CAP:
            yield tk, side, p


def _knot_real_counts(knot_xs, by_p):
    """Real observation count backing each PAVA knot.

    Maps every raw price bucket to the knot that owns it under the
    right-endpoint step rule (first knot >= bucket price; overflow buckets
    fold into the last knot).  Returns REAL counts only — never the kappa
    pseudo-counts used for per-asset shrinkage — so the two-sided lift gate's
    standard error is not understated on thin cells.
    """
    counts = [0.0] * len(knot_xs)
    if not knot_xs:
        return counts
    for x, (n, _w) in by_p.items():
        i = bisect.bisect_left(knot_xs, x)
        if i >= len(knot_xs):
            i = len(knot_xs) - 1
        counts[i] += float(n)
    return counts


def _fit_side(pairs):
    """PAVA on weighted price buckets -> (knot_xs, knot_ys, knot_ns, n_pairs)."""
    by_p = defaultdict(lambda: [0, 0])
    for p, win in pairs:
        b = round(p, 3)
        by_p[b][0] += 1
        by_p[b][1] += int(win)
    xs = sorted(by_p)
    ys = [by_p[x][1] / by_p[x][0] for x in xs]
    ws = [float(by_p[x][0]) for x in xs]
    kx, ky = _pava_isotonic(xs, ys, ws)
    kns = _knot_real_counts(kx, by_p)
    return (
        [round(v, 4) for v in kx],
        [round(v, 6) for v in ky],
        [round(v, 4) for v in kns],
        len(pairs),
    )


def _step_lookup(knot_xs, knot_ys, price):
    """Right-endpoint step lookup matching TailProbabilityCalibrator._lookup."""
    if not knot_xs:
        return price
    if price <= knot_xs[0]:
        return knot_ys[0]
    for x, y in zip(knot_xs, knot_ys):
        if price <= x:
            return y
    return knot_ys[-1]


def _fit_side_shrunk(pairs, pooled_xs, pooled_ys, kappa):
    """PAVA on bucket rates shrunk toward the pooled curve.

    Returns (knot_xs, knot_ys, knot_ns, n_pairs) where knot_ns are the REAL
    per-knot counts (kappa pseudo-counts excluded) for the lift gate.
    """
    by_p = defaultdict(lambda: [0, 0])
    for p, win in pairs:
        b = round(p, 3)
        by_p[b][0] += 1
        by_p[b][1] += int(win)
    xs = sorted(by_p)
    ys, ws = [], []
    for x in xs:
        n, w = by_p[x]
        pooled = _step_lookup(pooled_xs, pooled_ys, x)
        ys.append((w + kappa * pooled) / (n + kappa))
        ws.append(float(n + kappa))
    kx, ky = _pava_isotonic(xs, ys, ws)
    kns = _knot_real_counts(kx, by_p)
    return (
        [round(v, 4) for v in kx],
        [round(v, 6) for v in ky],
        [round(v, 4) for v in kns],
        len(pairs),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--days", type=float, default=None,
        help="Fit only markets settled within the last N days "
             "(settlement_timestamp_utc).  Default: full history.",
    )
    ap.add_argument(
        "--out", default=OUT_PATH,
        help="Output path (default: the live artifact path).",
    )
    args = ap.parse_args()
    since = time.time() - args.days * 86400.0 if args.days else None
    outcomes = _load_outcomes(
        "logs/settlement_outcomes.jsonl", since_ts=since
    )
    print(f"settled tickers: {len(outcomes)}"
          + (f" (window={args.days}d)" if since else ""))

    obs = list(_iter_rejected("logs/rejected_candidates.jsonl", outcomes))
    obs += list(_iter_fills("data/kalshi_fills.db", outcomes))
    print(f"total deduped observations: {len(obs)}")

    side_pairs = {"yes": [], "no": []}
    markets = set()
    for tk, side, p in obs:
        side_pairs[side].append((p, outcomes[tk] == side))
        markets.add(tk)

    yes_x, yes_y, yes_n, n_yes = _fit_side(side_pairs["yes"])
    no_x, no_y, no_n, n_no = _fit_side(side_pairs["no"])
    n_total = len({(tk, s) for tk, s, _p in obs})

    # Per-asset curves, shrunk toward the pooled curve.  Assets with fewer
    # than MIN_ASSET_OBS observations are still written (the calibrator gates
    # on MERID_TAIL_CALIBRATION_MIN_ASSET_OBS and falls back to pooled).
    per_asset: Dict[str, Dict[str, Any]] = {}
    asset_side_pairs: Dict[str, Dict[str, list]] = defaultdict(lambda: {"yes": [], "no": []})
    for tk, side, p in obs:
        a = _asset_of_ticker(tk)
        if a:
            asset_side_pairs[a][side].append((p, outcomes[tk] == side))
    for a, spairs in sorted(asset_side_pairs.items()):
        a_yes_x, a_yes_y, a_yes_n, a_ny = _fit_side_shrunk(spairs["yes"], yes_x, yes_y, ASSET_SHRINK_KAPPA)
        a_no_x, a_no_y, a_no_n, a_nn = _fit_side_shrunk(spairs["no"], no_x, no_y, ASSET_SHRINK_KAPPA)
        per_asset[a] = {
            "yes_held_prices": a_yes_x,
            "yes_actual_probs": a_yes_y,
            "yes_held_n": a_yes_n,
            "no_held_prices": a_no_x,
            "no_actual_probs": a_no_y,
            "no_held_n": a_no_n,
            "n": a_ny + a_nn,
        }

    artifact = {
        "yes_held_prices": yes_x,
        "yes_actual_probs": yes_y,
        "yes_held_n": yes_n,
        "no_held_prices": no_x,
        "no_actual_probs": no_y,
        "no_held_n": no_n,
        "buffer": 0.05,
        "n_trades": n_total,
        "per_asset": per_asset,
        "metadata": {
            "source": "rejected_candidates+entry_fills vs settlement_outcomes",
            "fit_method": "per_side_pava_isotonic_regression_weighted",
            "held_side": "both",
            "no_source": "no_held_observations",
            "observation_level": "market_dedup_2c_bucket",
            "n_yes": n_yes,
            "n_no": n_no,
            "n_unique_markets": len(markets),
            "per_asset_shrink_kappa": ASSET_SHRINK_KAPPA,
            "per_asset_min_obs": MIN_ASSET_OBS,
            "per_asset_assets": sorted(per_asset),
            "window_days": args.days,
            "fit_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    }
    with open(args.out, "w") as f:
        json.dump(artifact, f, indent=1)
    print(f"wrote {args.out}: yes_knots={len(yes_x)} no_knots={len(no_x)} n_total={n_total}")
    for label, kx, ky in (("YES", yes_x, yes_y), ("NO", no_x, no_y)):
        print(f"--- {label} curve (sampled) ---")
        for i in range(0, len(kx), max(1, len(kx) // 12)):
            print(f"  p={kx[i]:.3f} -> wr={ky[i]:.4f}")
        print(f"  p={kx[-1]:.3f} -> wr={ky[-1]:.4f}")
    for a, sub in sorted(per_asset.items()):
        print(f"--- {a} (n={sub['n']}) sampled ---")
        for side, kx, ky in (
            ("yes", sub["yes_held_prices"], sub["yes_actual_probs"]),
            ("no", sub["no_held_prices"], sub["no_actual_probs"]),
        ):
            pts = " ".join(
                f"{kx[i]:.2f}:{ky[i]:.3f}"
                for i in range(0, len(kx), max(1, len(kx) // 8))
            )
            print(f"  {side}: {pts}")


if __name__ == "__main__":
    main()
