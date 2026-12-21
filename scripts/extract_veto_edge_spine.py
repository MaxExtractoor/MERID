#!/usr/bin/env python
"""Extract narrow veto-edge analysis rows from a spine DB copy.

Reads a *copy* of ``data/decision_audit.db`` (never the live production DB)
and writes a small analysis SQLite database with only the columns the
counterfactual veto-relaxation study needs:

  - decisions:  veto identity, ticker/asset/tte, lane, decision type
  - side_ev:    per-side edge/price/gate/executability economics
  - outcomes:   settlement result + precomputed conservative counterfactuals

The fat snapshot/book-depth payloads stay behind.  Rowid-chunked with
incremental commits and watermarks so it is resumable and gentle.

Usage:
    py -3 scripts/extract_veto_edge_spine.py \
        --src C:/Dev/spine_copy_20261221/decision_audit.db \
        --dst reports/veto_edge_extract.db
"""
from __future__ import annotations

import argparse
import sqlite3
import time

DECISION_COLS = """
    rowid, decision_id, decision_ts, ticker, asset, seconds_to_close,
    decision, primary_reason_code, reason_codes, selected_side,
    admission_lane, admission_owner, close_ts, all_failed_gates_json,
    gate_evaluation_schema_version
"""

SIDE_EV_COLS = """
    rowid, decision_id, side, executable_entry_price_cents,
    expected_entry_fill_cents, expected_net_ev_cents, gross_edge_cents,
    passed_edge_gate, exclusion_reason, enforced_edge_bound_cents,
    required_edge_cents, gate_ev_cents, calibrated_probability,
    entry_fee_cents, exit_or_settlement_fee_cents,
    counterfactual_execution_status, counterfactual_assumed_filled_contracts,
    counterfactual_entry_source, decision_lane, executable
"""

OUTCOME_COLS = """
    rowid, decision_id, settled_at, settled_yes, settlement_value_cents,
    counterfactual_yes_pnl_cents, counterfactual_no_pnl_cents, outcome_status
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    rowid INTEGER PRIMARY KEY,
    decision_id TEXT, decision_ts REAL, ticker TEXT, asset TEXT,
    seconds_to_close REAL, decision TEXT, primary_reason_code TEXT,
    reason_codes TEXT, selected_side TEXT, admission_lane TEXT,
    admission_owner TEXT, close_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_dext_did ON decisions(decision_id);
CREATE INDEX IF NOT EXISTS idx_dext_ticker ON decisions(ticker);
CREATE TABLE IF NOT EXISTS side_ev (
    rowid INTEGER PRIMARY KEY,
    decision_id TEXT, side TEXT, executable_entry_price_cents REAL,
    expected_entry_fill_cents REAL, expected_net_ev_cents REAL,
    gross_edge_cents REAL, passed_edge_gate INTEGER, exclusion_reason TEXT,
    enforced_edge_bound_cents REAL, required_edge_cents REAL,
    gate_ev_cents REAL, calibrated_probability REAL,
    entry_fee_cents REAL, exit_or_settlement_fee_cents REAL,
    counterfactual_execution_status TEXT,
    counterfactual_assumed_filled_contracts REAL,
    counterfactual_entry_source TEXT, decision_lane TEXT, executable INTEGER
);
CREATE INDEX IF NOT EXISTS idx_sext_did ON side_ev(decision_id);
CREATE TABLE IF NOT EXISTS outcomes (
    rowid INTEGER PRIMARY KEY,
    decision_id TEXT, settled_at REAL, settled_yes INTEGER,
    settlement_value_cents REAL, counterfactual_yes_pnl_cents REAL,
    counterfactual_no_pnl_cents REAL, outcome_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_oext_did ON outcomes(decision_id);
CREATE TABLE IF NOT EXISTS extract_meta (k TEXT PRIMARY KEY, v TEXT);
"""

CHUNK = 40000


def _watermark(dst: sqlite3.Connection, key: str) -> int:
    row = dst.execute("SELECT v FROM extract_meta WHERE k=?", (key,)).fetchone()
    return int(row[0]) if row else 0


def _set_watermark(dst: sqlite3.Connection, key: str, val: int) -> None:
    dst.execute(
        "INSERT OR REPLACE INTO extract_meta (k, v) VALUES (?, ?)",
        (key, str(val)),
    )


def extract_table(
    src: sqlite3.Connection,
    dst: sqlite3.Connection,
    table: str,
    cols: str,
    colcount: int,
) -> None:
    wm_key = f"wm_{table}"
    start_rid = _watermark(dst, wm_key)
    max_rid = src.execute(f"SELECT MAX(rowid) FROM {table}").fetchone()[0] or 0
    if start_rid >= max_rid:
        print(f"  {table}: already complete ({start_rid} rows)")
        return
    placeholders = ",".join("?" for _ in range(colcount))
    insert_sql = (
        f"INSERT OR REPLACE INTO {table} VALUES ({placeholders})"
    )
    rid = start_rid
    t0 = time.time()
    total = 0
    while rid < max_rid:
        hi = rid + CHUNK
        rows = src.execute(
            f"SELECT {cols} FROM {table} WHERE rowid > ? AND rowid <= ?",
            (rid, hi),
        ).fetchall()
        if rows:
            dst.executemany(insert_sql, rows)
            total += len(rows)
        rid = hi
        _set_watermark(dst, wm_key, rid)
        dst.commit()
        if total and total % (CHUNK * 5) < CHUNK:
            rate = total / max(time.time() - t0, 0.1)
            print(
                f"  {table}: {total} rows, rowid {rid}/{max_rid}, "
                f"{rate:.0f} rows/s",
                flush=True,
            )
    print(
        f"  {table}: done, {total} rows in {time.time() - t0:.0f}s",
        flush=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    args = ap.parse_args()

    src = sqlite3.connect(f"file:{args.src}?mode=ro", uri=True, timeout=30)
    src.execute("PRAGMA busy_timeout=10000")
    dst = sqlite3.connect(args.dst, timeout=30)
    dst.execute("PRAGMA journal_mode=WAL")
    dst.execute("PRAGMA synchronous=NORMAL")
    dst.executescript(SCHEMA)
    dst.commit()

    print("extracting decisions...", flush=True)
    extract_table(src, dst, "decisions", DECISION_COLS, 15)
    print("extracting side_ev...", flush=True)
    extract_table(src, dst, "side_ev", SIDE_EV_COLS, 20)
    print("extracting outcomes...", flush=True)
    extract_table(src, dst, "outcomes", OUTCOME_COLS, 8)
    dst.commit()
    dst.close()
    src.close()
    print("EXTRACTION COMPLETE", flush=True)


if __name__ == "__main__":
    main()
