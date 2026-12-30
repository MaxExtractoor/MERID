"""Newest-first offline evidence extraction (2026-12-22 incident).

Forward-chronological catch-up processes the oldest backlog first, but the
evidence artifact's recency-decayed cells and the data_asof health tier are
dominated by the NEWEST settlements.  This worker scans 15-minute chunks
backward from now, inserting rows with their true settled_at (INSERT OR
IGNORE dedup is order-independent).  It deliberately does not move the
live_ts cursor — the forward catch-up owns it; when the two meet the window
is fully extracted either way.

Scan is read-only and cheap (~0.1s/chunk measured); inserts are one short
bulk transaction per chunk, so the store write lock is never held long.
"""
import sqlite3, sys, time
sys.path.insert(0, ".")
from merid.execution.evidence_outcome_store import (
    EvidenceOutcomeStore, store_path_for, _QUERIES, _ROW_COLS,
)

CHUNK_S = float(sys.argv[1]) if len(sys.argv) > 1 else 900.0
MAX_RUNTIME_S = float(sys.argv[2]) if len(sys.argv) > 2 else 3600.0
PAD_S = 21600.0

def scan_chunk(aconn, lo, hi, include_vetoes=True):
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
    # Cooperative batching (2026-12-22): a single multi-thousand-row
    # transaction holds the store write lock for minutes on the spindle,
    # which starves the server refresh's extraction commits/prune and kills
    # artifact rebuilds with 'database is locked'.  Commit every 250 rows
    # and yield briefly so other writers can interleave.  INSERT OR IGNORE
    # makes a killed batch boundary idempotent.
    for i in range(0, len(batch), 250):
        sconn.executemany(insert_sql, batch[i:i + 250])
        sconn.commit()
        time.sleep(0.4)
    return sconn.total_changes - before

def main() -> None:
    t_start = time.time()
    store = EvidenceOutcomeStore(store_path_for("data/decision_audit.db"))
    sconn = store._connect()
    sconn.execute("PRAGMA busy_timeout = 60000")
    # 512MB page cache: the row_key TEXT primary key forces random-index I/O
    # across a 735MB store; the default 2MB cache makes every insert a
    # spindle seek (~13 rows/s measured).  cache-warm inserts are orders of
    # magnitude faster.
    sconn.execute("PRAGMA cache_size = -524288")
    AUDIT_DB = sys.argv[3] if len(sys.argv) > 3 else "data/decision_audit.db"
    aconn = sqlite3.connect("file:" + AUDIT_DB + "?mode=ro", uri=True, timeout=30)
    aconn.row_factory = sqlite3.Row
    live_ts = float(store.state_get(sconn, "live_ts") or 0.0)
    print(f"backward start: live_ts lag_h={(time.time()-live_ts)/3600:.2f}", flush=True)
    now = time.time()
    # Cover the trailing 26h newest-first, stopping at the forward cursor.
    hi = float(sys.argv[4]) if len(sys.argv) > 4 else now
    floor = float(sys.argv[5]) if len(sys.argv) > 5 else max(live_ts, hi - 26 * 3600.0)
    chunks = 0
    inserted_total = 0
    while hi > floor:
        lo = max(floor, hi - CHUNK_S)
        t0 = time.time()
        try:
            rows = scan_chunk(aconn, lo, hi)
        except Exception as exc:
            print(f"chunk hi={hi:.0f} SCAN FAILED after {time.time()-t0:.1f}s: {exc}", flush=True)
            time.sleep(5)
            hi = lo
            continue
        t_scan = time.time() - t0
        t1 = time.time()
        try:
            n = bulk_insert(sconn, rows)
        except Exception as exc:
            print(f"chunk hi={hi:.0f} INSERT FAILED after {time.time()-t1:.1f}s: {exc}", flush=True)
            time.sleep(5)
            hi = lo
            continue
        inserted_total += n
        chunks += 1
        age_h = (time.time() - lo) / 3600.0
        print(
            f"chunk {chunks}: [{lo:.0f},{hi:.0f}] +{n}/{len(rows)} rows scan={t_scan:.1f}s ins={time.time()-t1:.1f}s | window edge age {age_h:.2f}h",
            flush=True,
        )
        hi = lo
        if time.time() - t_start > MAX_RUNTIME_S:
            print("runtime budget reached", flush=True)
            break
    print(f"done: {chunks} chunks, {inserted_total} rows, {(time.time()-t_start)/60:.1f} min", flush=True)
    aconn.close()
    sconn.close()

if __name__ == "__main__":
    main()
