"""cbp shadow-graduation scoring — piece 3 of the shadow-evidence build.

Mines settled counterfactual evaluations from the decision-audit DB and
scores each SUSPENDED current_build_provisional cell on what it *would have
done* during its suspension window.  Writes ``data/cbp_shadow_scores.json``
consumed by the release gate in ``current_build_provisional.maybe_recover_cell``
(piece 4, gated behind MERID_CBP_SHADOW_GRADUATION_ENABLED).

Design (per the 2026-12-04/05 spec in AGENTS.md):
- A shadow observation = a SETTLED decision-audit evaluation keyed to the
  cell's asset/side/price-band/TTE-band, settled AFTER the cell's suspension
  began (evidence accumulates only inside the suspension window), that was
  not a live fill (suspended cells do not trade; probe fills in probation
  are post-release and outside the window by construction).
- clean = counterfactual net PnL on the cell's side > 0; adverse = < 0.
- weighted score = SHADOW_WEIGHT*clean - adverse  (SHADOW_WEIGHT=0.5 —
  shadow has no adverse-selection/fill-quality component, only directional
  truth; losses count undiscounted because loss generation is symmetric).
- Incremental: a watermark file records the newest settled_at scored so
  repeat runs are cheap.  The audit DB is on a slow spindle; queries are
  bounded by the watermark and a lookback cap.

Run manually or on a schedule; the release gate tolerates a stale/missing
scores file (fail-open to pure time-based release, identical to pre-build).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Cell keying constants — duplicated deliberately instead of importing the
# live module: this script must not pay the module's import-time side effects.
_PRICE_BANDS = tuple((lo, lo + 10) for lo in range(20, 90, 10))
_TTE_BANDS = ((120.0, 300.0), (300.0, 600.0))
CELL_PREFIX = "cbp_"
ALL_ASSETS = ("BTC", "ETH", "SOL", "XRP", "DOGE")

SHADOW_WEIGHT = float(os.environ.get("MERID_CBP_SHADOW_WEIGHT", "0.5"))
LOOKBACK_DAYS = float(os.environ.get("MERID_CBP_SHADOW_LOOKBACK_DAYS", "7"))

DB_PATH = ROOT / "data" / "decision_audit.db"
SCORES_PATH = ROOT / "data" / "cbp_shadow_scores.json"
WATERMARK_PATH = ROOT / "data" / "cbp_shadow_scores.watermark.json"
CBP_STATE_PATH = ROOT / "data" / "current_build_provisional_state.json"


def _cell_key(asset: str, side: str, price_cents: float, tte_s: float):
    for pmin, pmax in _PRICE_BANDS:
        # band semantics: [lo, hi) except the top band inclusive — mirrors
        # the live lane admission closely enough for evidence keying.
        if pmin <= price_cents < pmax or (pmax == 90 and price_cents == 90):
            for tlo, thi in _TTE_BANDS:
                lo_ok = tte_s >= tlo
                hi_ok = tte_s <= thi if tlo == 120.0 else tte_s <= thi
                if lo_ok and hi_ok:
                    return f"{CELL_PREFIX}{asset.lower()}_{side}_{pmin}_{pmax}_t{int(tlo)}_{int(thi)}"
    return None


def _load_cell_states() -> dict:
    try:
        st = json.loads(CBP_STATE_PATH.read_text())
        return st.get("cell_states") or {}
    except Exception:
        return {}


def main() -> int:
    if not DB_PATH.exists():
        print("audit db missing; nothing to score")
        return 0

    cell_states = _load_cell_states()
    suspended = {
        cid: rec for cid, rec in cell_states.items()
        if str(rec.get("state") or "").upper() == "SUSPENDED"
    }

    scan_start = time.time() - LOOKBACK_DAYS * 86400.0

    # Rebuild-from-scratch semantics: every run scores the full lookback
    # window, so counts are idempotent (no watermark/rescan double-counting)
    # and a newly-suspended cell's recovery window is always fully covered —
    # the scan start never depends on when the scorer last ran.
    cells_out = {}

    uri = f"file:{DB_PATH}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=20)
    con.execute("PRAGMA busy_timeout=15000")
    # Bounded incremental scan: settled outcomes since watermark, joined to
    # the decision (asset/tte) and side-ev (price/executability) rows.
    # settled_at is stored as epoch seconds in this schema (sweep_close_ts
    # companions); fall back defensively if ISO strings appear.
    # Query shape mirrors the proven incremental evidence-outcome store:
    # direct settled_at comparison (no CAST — it defeats the index), a
    # decision_ts floor so the join does not scan full decision history,
    # and bounded windows.  The audit DB lives on a slow spindle; unbounded
    # joins are the documented hang hazard.
    decision_ts_floor = scan_start - 2.0 * 86400.0  # decisions precede settlement
    scan_end = time.time()
    rows = con.execute(
        """
        SELECT o.decision_id, o.settled_at, o.counterfactual_yes_pnl_cents,
               o.counterfactual_no_pnl_cents, o.fill_id,
               d.asset, d.seconds_to_close,
               se.side, se.executable_entry_price_cents, se.executable
        FROM strategy_decision_outcomes o INDEXED BY idx_outcomes_settled_at
        JOIN strategy_decisions d ON d.decision_id = o.decision_id
        JOIN strategy_decision_side_ev se ON se.decision_id = o.decision_id
        WHERE o.outcome_status = 'SETTLED'
          AND o.settled_at >= ?
          AND o.settled_at <= ?
          AND d.decision_ts >= ?
        ORDER BY o.settled_at ASC
        LIMIT 20000
        """,
        (scan_start, scan_end, decision_ts_floor),
    ).fetchall()
    con.close()

    max_settled = scan_start
    scanned = 0
    keyed = 0
    for (decision_id, settled_at, cf_yes, cf_no, fill_id,
         asset, tte_s, side, price_cents, executable) in rows:
        try:
            settled_epoch = float(settled_at)
        except (TypeError, ValueError):
            continue
        max_settled = max(max_settled, settled_epoch)
        scanned += 1
        if fill_id:
            continue  # live fill — not shadow evidence
        if not asset or not side or price_cents is None or tte_s is None:
            continue
        asset_u = str(asset).upper()
        if asset_u not in ALL_ASSETS:
            continue
        side_l = str(side).lower()
        if side_l not in ("yes", "no"):
            continue
        cid = _cell_key(asset_u, side_l, float(price_cents), float(tte_s))
        if cid is None:
            continue
        # Evidence counts only inside the cell's suspension window.
        rec = suspended.get(cid)
        if rec is None:
            continue
        since_ts = float(rec.get("since_ts") or 0.0)
        if since_ts and settled_epoch < since_ts:
            continue
        cf = cf_yes if side_l == "yes" else cf_no
        if cf is None:
            continue
        keyed += 1
        cell_rec = cells_out.setdefault(cid, {"clean": 0, "adverse": 0, "score": 0.0})
        if float(cf) > 0:
            cell_rec["clean"] = int(cell_rec.get("clean") or 0) + 1
        elif float(cf) < 0:
            cell_rec["adverse"] = int(cell_rec.get("adverse") or 0) + 1
        cell_rec["score"] = round(
            SHADOW_WEIGHT * float(cell_rec.get("clean") or 0)
            - float(cell_rec.get("adverse") or 0),
            4,
        )
        cell_rec["last_outcome_ts"] = settled_epoch

    out = {
        "generated_at": time.time(),
        "shadow_weight": SHADOW_WEIGHT,
        "scanned_rows": scanned,
        "keyed_rows": keyed,
        "suspended_cells": sorted(suspended),
        "cells": cells_out,
    }
    SCORES_PATH.write_text(json.dumps(out, indent=1))
    print(f"scanned={scanned} keyed={keyed} suspended={len(suspended)} cells_with_evidence={len(cells_out)}")
    for cid, rec in sorted(cells_out.items()):
        print(f"  {cid}: clean={rec.get('clean')} adverse={rec.get('adverse')} score={rec.get('score')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
