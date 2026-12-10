#!/usr/bin/env python
"""Refit data/probability_tail_calibration.json from the dense incremental
evidence store (``data/decision_audit_evidence_outcomes.db``).

``refit_tail_calibration.py`` sources (ticker, side, held_price) from
``logs/rejected_candidates.jsonl``, which is rotated — a 14d fit today
yields only ~5.5k deduped observations, too thin for the per-knot counts
(``yes_held_n`` / ``no_held_n``) the ``MERID_RECAL_TWO_SIDED`` lift gate
requires.  ``evidence_outcome_rows`` carries every settled side-eval
(~1.4M rows over the store's ~5d retention), giving real per-knot counts.

Methodology matches ``refit_tail_calibration.py`` exactly:
  * held-side price = ``entry_cents`` (executable entry price for veto
    rows, actual fill price for fill rows), in [PRICE_FLOOR, PRICE_CAP]
  * dedup to (ticker, side, 2c price bucket); earliest eval
    (max seconds_to_close) wins the bucket
  * win label: YES-held wins iff settled_yes == 1; NO-held wins iff
    settled_yes == 0
  * per-side weighted PAVA + real per-knot counts
  * per-asset curves shrunk toward the pooled curve (kappa pseudo-obs)

Honesty filter mirrors ``_EBIAS_SQL``: counterfactual execution status
must be NULL, FULLY_EXECUTABLE, or PARTIALLY_EXECUTABLE — stale or
hypothetical prices never enter the fit.
"""
import argparse
import bisect
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, ".")
sys.path.insert(0, "scripts")

from refit_tail_calibration import (  # noqa: E402
    ASSET_SHRINK_KAPPA,
    MIN_ASSET_OBS,
    OUT_PATH,
    PRICE_CAP,
    PRICE_FLOOR,
    _asset_of_ticker,
    _fit_side,
    _fit_side_shrunk,
)

DB_PATH = "data/decision_audit_evidence_outcomes.db"

_SRC_RANK = {"fill": 0, "veto": 1, "ebias": 2}
_ALLOWED_CF = (None, "FULLY_EXECUTABLE", "PARTIALLY_EXECUTABLE")


def _load_pairs(db_path: str, since_ts: float) -> List[Tuple[str, str, str, float, int]]:
    """Return deduped (ticker, side, asset, held_price, win) pairs."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=120)
    try:
        cur = con.execute(
            """
            SELECT ticker, side, asset, entry_cents, settled_yes,
                   seconds_to_close, src, cf_status
            FROM evidence_outcome_rows
            WHERE settled_at >= ?
              AND entry_cents IS NOT NULL
              AND settled_yes IS NOT NULL
              AND side IN ('yes', 'no')
            """,
            (since_ts,),
        )
        rows = cur  # stream; do not materialize 1.4M rows

        # Dedup to (ticker, side, 2c bucket): keep fill > veto > ebias, then
        # earliest eval (max seconds_to_close) within the same src rank.
        best: Dict[Tuple[str, str, int], Tuple[int, float, int, str, float]] = {}
        n_scanned = 0
        for ticker, side, asset, cents, settled_yes, stc, src, cf_status in rows:
            n_scanned += 1
            if cf_status not in _ALLOWED_CF:
                continue
            p = float(cents) / 100.0
            if not (PRICE_FLOOR <= p <= PRICE_CAP):
                continue
            key = (ticker, side, int(p * 50))
            rank = _SRC_RANK.get(src, 3)
            stc_v = float(stc) if stc is not None else -1.0
            cur_best = best.get(key)
            if cur_best is None or (rank, -stc_v) < (cur_best[0], -cur_best[4]):
                best[key] = (rank, p, int(settled_yes), asset or "", stc_v)
    finally:
        con.close()
    print(f"scanned {n_scanned} evidence rows")

    pairs: List[Tuple[str, str, str, float, int]] = []
    for (ticker, side, _b), (_rank, p, settled_yes, asset, _stc) in best.items():
        win = int(settled_yes) if side == "yes" else 1 - int(settled_yes)
        pairs.append((ticker, side, asset, p, win))
    return pairs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--days", type=float, default=14.0,
        help="Fit only markets settled within the last N days "
             "(settled_at).  Store retention is ~5d; default covers all.",
    )
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--db", default=DB_PATH)
    args = ap.parse_args()

    since = time.time() - args.days * 86400.0
    t0 = time.time()
    pairs = _load_pairs(args.db, since)
    print(f"deduped (ticker,side,2c-bucket) observations: {len(pairs)} "
          f"(scan {time.time() - t0:.1f}s, window={args.days}d)")

    side_pairs: Dict[str, List[Tuple[float, int]]] = {"yes": [], "no": []}
    asset_side_pairs: Dict[str, Dict[str, list]] = defaultdict(lambda: {"yes": [], "no": []})
    markets = set()
    for ticker, side, asset, p, win in pairs:
        side_pairs[side].append((p, win))
        markets.add(ticker)
        a = asset or _asset_of_ticker(ticker)
        if a:
            asset_side_pairs[a][side].append((p, win))

    yes_x, yes_y, yes_n, n_yes = _fit_side(side_pairs["yes"])
    no_x, no_y, no_n, n_no = _fit_side(side_pairs["no"])
    n_total = len({(tk, s) for tk, s, _a, _p, _w in pairs})

    per_asset: Dict[str, Dict[str, Any]] = {}
    for a, spairs in sorted(asset_side_pairs.items()):
        a_yes_x, a_yes_y, a_yes_n, a_ny = _fit_side_shrunk(
            spairs["yes"], yes_x, yes_y, ASSET_SHRINK_KAPPA
        )
        a_no_x, a_no_y, a_no_n, a_nn = _fit_side_shrunk(
            spairs["no"], no_x, no_y, ASSET_SHRINK_KAPPA
        )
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
            "source": "evidence_outcome_rows vs settled_yes",
            "fit_method": "per_side_pava_isotonic_regression_weighted",
            "held_side": "both",
            "no_source": "no_held_observations",
            "observation_level": "market_dedup_2c_bucket",
            "dedup_tiebreak": "src_rank(fill>veto>ebias),max_seconds_to_close",
            "cf_filter": "NULL|FULLY_EXECUTABLE|PARTIALLY_EXECUTABLE",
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
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w") as f:
        json.dump(artifact, f, indent=1)
    print(f"wrote {out}: yes_knots={len(yes_x)} no_knots={len(no_x)} "
          f"n_yes={n_yes} n_no={n_no} n_total={n_total} "
          f"markets={len(markets)} assets={sorted(per_asset)}")
    for label, kx, ky, kn in (
        ("YES", yes_x, yes_y, yes_n), ("NO", no_x, no_y, no_n)
    ):
        print(f"--- {label} curve (sampled) ---")
        step = max(1, len(kx) // 14)
        for i in range(0, len(kx), step):
            print(f"  p={kx[i]:.3f} -> wr={ky[i]:.4f} n={kn[i]:.0f}")
        print(f"  p={kx[-1]:.3f} -> wr={ky[-1]:.4f} n={kn[-1]:.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
