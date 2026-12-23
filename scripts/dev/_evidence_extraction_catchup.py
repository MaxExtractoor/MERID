"""Offline evidence-extraction catch-up, buffered variant (2026-12-22).

The streaming extract_range pattern interleaves the audit-DB scan with
per-row store inserts inside long-lived write transactions.  Two concurrent
extractors then hold the store write lock for minutes at a time while their
scans crawl — a lock convoy that starves both (observed live: 121s+ lock
waits, cursor frozen for hours).

This worker buffers each chunk's rows in memory first (read-only scan, no
store lock held), then bulk-inserts in ONE short transaction.  The store
write lock is held for seconds per chunk instead of minutes, so it can run
alongside the server's own refresh without convoy effects.  Row keys and
columns come from the system's own EvidenceOutcomeStore module, and
INSERT OR IGNORE keeps overlap idempotent.
"""
import sqlite3, sys, time
sys.path.insert(0, ".")
from merid.execution.evidence_outcome_store import (
    EvidenceOutcomeStore, store_path_for, _QUERIES, _ROW_COLS,
)

CHUNK_S = float(sys.argv[1]) if len(sys.argv) > 1 else 900.0
MAX_RUNTIME_S = float(sys.argv[2]) if len(sys.argv) > 2 else 3600.0
PAD_S = 21600.0  # MERID_EVIDENCE_DECISION_PAD_S default, mirrors extract_range

def scan_chunk(aconn, lo, hi, include_vetoes=True):
    """Read-only scan of one chunk; returns list of row dicts. No store lock held."""
    params = (lo, hi, lo - PAD_S)
    rows = []
    for sql in _QUERIES:
        if "'veto' AS src" in sql and not include_vetoes:
            continue
        for r in aconn.execute(sql, params):
            rows.append({k: r[k] for k in r.keys()})
    return rows

def bulk_insert(sconn, rows):
    cols = [c for c in _ROW_COLS if c != "row_key"]
    insert_sql = (
        "INSERT OR IGNORE INTO evidence_outcome_rows "
        f"(row_key, {','.join(cols)}) VALUES "
        f"(?,{','.join('?' for _ in cols)})"
    )
    batch = []
    for r in rows:
        keys = set(r.keys())
        row_key = "|".join(str(r.get(k)) for k in ("src", "decision_id", "side", "mkey"))
        batch.append((row_key, *[r.get(c) if c in keys else None for c in cols]))
    before = sconn.total_changes
    sconn.executemany(insert_sql, batch)
    sconn.commit()
    return sconn.total_changes - before

def main() -> None:
    t_start = time.time()
    store = EvidenceOutcomeStore(store_path_for("data/decision_audit.db"))
    sconn = store._connect()
    sconn.execute("PRAGMA busy_timeout = 60000")
    aconn = sqlite3.connect("file:data/decision_audit.db?mode=ro", uri=True, timeout=30)
    aconn.row_factory = sqlite3.Row
    live_ts = float(store.state_get(sconn, "live_ts") or (time.time() - 7200))
    print(f"start live_ts lag_h={(time.time()-live_ts)/3600:.2f} chunk_s={CHUNK_S}", flush=True)
    scan_lo = live_ts - 5.0
    chunks = 0
    inserted_total = 0
    while scan_lo < time.time():
        now = time.time()
        scan_hi = min(now, scan_lo + CHUNK_S)
        if scan_hi - scan_lo < 30:
            scan_lo = scan_hi
            if scan_hi >= now - 5:
                break
            continue
        t0 = time.time()
        try:
            rows = scan_chunk(aconn, scan_lo, scan_hi)
        except Exception as exc:
            print(f"chunk lo={scan_lo:.0f} SCAN FAILED after {time.time()-t0:.1f}s: {exc}", flush=True)
            time.sleep(5)
            continue
        t_scan = time.time() - t0
        t1 = time.time()
        try:
            n = bulk_insert(sconn, rows)
            store.state_set(sconn, "live_ts", repr(scan_hi))
            sconn.commit()
        except Exception as exc:
            print(f"chunk lo={scan_lo:.0f} INSERT FAILED after {time.time()-t1:.1f}s: {exc}", flush=True)
            time.sleep(5)
            continue
        inserted_total += n
        chunks += 1
        lag_h = (time.time() - scan_hi) / 3600.0
        print(
            f"chunk {chunks}: +{n}/{len(rows)} rows scan={t_scan:.1f}s ins={time.time()-t1:.1f}s | lag {lag_h:.2f}h",
            flush=True,
        )
        scan_lo = scan_hi
        if scan_hi >= now - 5:
            break
        if time.time() - t_start > MAX_RUNTIME_S:
            print("runtime budget reached; cursor is durable", flush=True)
            break
    print(f"done: {chunks} chunks, {inserted_total} rows, {(time.time()-t_start)/60:.1f} min", flush=True)
    aconn.close()
    sconn.close()

if __name__ == "__main__":
    main()
