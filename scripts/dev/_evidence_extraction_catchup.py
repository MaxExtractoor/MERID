"""Offline evidence-extraction catch-up (2026-12-22 incident).

The in-server refresh livelocks: extraction of dense post-rotation decision
rows exceeds the shared 300s query deadline before the cheap artifact rebuild
can run, so evidence stays UNUSABLE and entries fail closed.  This script
uses the system's own EvidenceOutcomeStore.extract_range (idempotent via
row_key dedup) with NO deadline, advancing the same live_ts cursor the server
uses.  Once the cursor is near `now`, the in-server refresh degenerates to
the cheap trickle and succeeds on its own.
"""
import sqlite3, sys, time
sys.path.insert(0, ".")
from merid.execution.evidence_outcome_store import EvidenceOutcomeStore, store_path_for

CHUNK_S = float(sys.argv[1]) if len(sys.argv) > 1 else 1800.0
MAX_RUNTIME_S = float(sys.argv[2]) if len(sys.argv) > 2 else 2400.0

def main() -> None:
    t_start = time.time()
    store = EvidenceOutcomeStore(store_path_for("data/decision_audit.db"))
    sconn = store._connect()
    aconn = sqlite3.connect("file:data/decision_audit.db?mode=ro", uri=True, timeout=30)
    aconn.row_factory = sqlite3.Row
    live_ts = float(store.state_get(sconn, "live_ts") or (time.time() - 7200))
    print(f"start live_ts age_h={(time.time()-live_ts)/3600:.2f} chunk_s={CHUNK_S}", flush=True)
    scan_lo = live_ts - 5.0
    chunks = 0
    inserted_total = 0
    while scan_lo < time.time():
        now = time.time()
        scan_hi = min(now, scan_lo + CHUNK_S)
        if scan_hi - scan_lo < 30:
            scan_lo = scan_hi
            continue
        t0 = time.time()
        try:
            n = store.extract_range(aconn, sconn, scan_lo, scan_hi, include_vetoes=True)
            store.state_set(sconn, "live_ts", repr(scan_hi))
            sconn.commit()
        except Exception as exc:
            print(f"chunk lo={scan_lo:.0f} FAILED after {time.time()-t0:.1f}s: {exc}", flush=True)
            time.sleep(5)
            continue
        inserted_total += n
        chunks += 1
        lag_h = (time.time() - scan_hi) / 3600.0
        print(
            f"chunk {chunks}: [{scan_lo:.0f},{scan_hi:.0f}] +{n} rows "
            f"in {time.time()-t0:.1f}s | live_ts lag {lag_h:.2f}h",
            flush=True,
        )
        scan_lo = scan_hi
        if scan_hi >= now - 5:
            break
        if time.time() - t_start > MAX_RUNTIME_S:
            print("runtime budget reached; exiting (cursor is durable)", flush=True)
            break
    print(f"done: {chunks} chunks, {inserted_total} rows, {(time.time()-t_start)/60:.1f} min", flush=True)
    aconn.close()
    sconn.close()

if __name__ == "__main__":
    main()
