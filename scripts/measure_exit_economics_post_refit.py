#!/usr/bin/env python
"""Pre-registered exit-economics validation endpoint (2026-12-19).

Question: does the 2026-12-19 calibration refit fix the take_profit value
leak measured pre-refit (-13.44c/ct vs holding, n=10)?

Method (realized-vs-realized, no counterfactual fill assumptions):
  exit fills on KX*15M markets with created_at >= REFIT_DEPLOY_ISO, joined to
  settlement outcomes, per-reason attribution via exit_order_attempts.
  diff = exit_price - hold_to_settlement_value, per contract.
  positive => the exit added value vs holding; negative => destroyed.

Pre-registered decision rules (written before first read):
  READ at n >= 30 attributed post-refit exits OR 2026-12-22, whichever first.
  - take_profit mean diff >= -2c/ct: refit VALIDATED for profit-taking —
    continuation values no longer systematically underprice holds.
  - take_profit mean diff < -5c/ct at n >= 10: refit INSUFFICIENT — the EV
    gate still approves value-destroying profit exits; next step is gate
    continuation-value audit, not more calibration.
  - in between: inconclusive, extend observation one week.
  doom_salvage tracked separately: its measured-precision contract implies
  diff should be strongly positive (salvage bids vs ~1c doomed hold value).

Usage: .venv\\Scripts\\python.exe scripts\\measure_exit_economics_post_refit.py
"""
from __future__ import annotations

import json
import sqlite3
import statistics
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

REFIT_DEPLOY_EPOCH = 1797675180  # 2026-12-19T08:13Z server boot on c659c91e
REFIT_DEPLOY_ISO = "2026-12-19T08:13"


def _epoch_of(iso: str) -> float:
    try:
        import calendar
        return calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0.0


def main() -> int:
    fills = sqlite3.connect(f"file:{_REPO_ROOT/'data'/'kalshi_fills.db'}?mode=ro", uri=True, timeout=15)
    cur = fills.cursor()
    rows = cur.execute(
        """SELECT market_ticker, execution_outcome_side, execution_price_cents, created_at
           FROM kalshi_fills
           WHERE is_exit = 1 AND market_ticker LIKE 'KX%15M-%'
             AND created_at >= ?
           ORDER BY created_at""",
        (REFIT_DEPLOY_ISO,),
    ).fetchall()
    fills.close()

    ev = sqlite3.connect(
        f"file:{_REPO_ROOT/'data'/'decision_audit_evidence_outcomes.db'}?mode=ro", uri=True, timeout=15
    )
    settled = dict(
        ev.execute("SELECT ticker, MAX(settled_yes) FROM evidence_outcome_rows GROUP BY ticker").fetchall()
    )
    ev.close()

    attempts = sqlite3.connect(f"file:{_REPO_ROOT/'data'/'kalshi_order_attempts.db'}?mode=ro", uri=True, timeout=15)
    acur = attempts.cursor()
    reason_map = {}
    for tk, reason, ca in acur.execute(
        "SELECT ticker, reason, created_at FROM exit_order_attempts WHERE state='FILLED' AND created_at >= ?",
        (REFIT_DEPLOY_EPOCH - 86400,),
    ).fetchall():
        reason_map.setdefault(tk, []).append((ca, reason))
    attempts.close()

    by_reason = {}
    unmatched = 0
    unsettled = 0
    for tk, side, px, ca in rows:
        sy = settled.get(tk)
        if sy is None:
            unsettled += 1
            continue
        wins = (sy == 1) if side == "yes" else (sy == 0)
        diff = float(px) - (100.0 if wins else 0.0)
        fill_ep = _epoch_of(ca)
        cands = [r for ca2, r in reason_map.get(tk, []) if abs(fill_ep - ca2) < 300]
        rsn = cands[0] if cands else "unattributed"
        if not cands:
            unmatched += 1
        by_reason.setdefault(rsn, []).append((diff, tk, float(px)))

    total_attributed = sum(len(v) for k, v in by_reason.items() if k != "unattributed")
    print(f"post-refit exit fills: {len(rows)} | settled-matched: {sum(len(v) for v in by_reason.values())}"
          f" | unsettled-skip: {unsettled} | attributed: {total_attributed}")
    print(f"READ rule: n>=30 attributed or 2026-12-22 — currently {'READY' if total_attributed >= 30 else 'NOT READY'}")
    print()
    for rsn, ds in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        diffs = [d[0] for d in ds]
        if not diffs:
            continue
        m = statistics.mean(diffs)
        se = statistics.stdev(diffs) / len(diffs) ** 0.5 if len(diffs) > 1 else 0.0
        pos = sum(1 for d in diffs if d > 0)
        print(f"{rsn:28} n={len(diffs):3} mean {m:+6.2f}c/ct +- {se:5.2f} | exit-wins {pos}/{len(diffs)}")
    print()
    tp = by_reason.get("take_profit", [])
    if len(tp) >= 10:
        m = statistics.mean([d[0] for d in tp])
        verdict = (
            "VALIDATED (>= -2c)" if m >= -2.0 else "INSUFFICIENT (< -5c) — gate continuation audit needed" if m < -5.0 else "INCONCLUSIVE"
        )
        print(f"take_profit pre-registered verdict: {verdict} (mean {m:+.2f}c/ct)")
    else:
        print(f"take_profit n={len(tp)} < 10 — too early for the pre-registered verdict")
    return 0


if __name__ == "__main__":
    sys.exit(main())
