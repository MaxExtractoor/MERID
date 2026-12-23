"""One-off offline evidence-artifact rebuild (2026-12-22 incident).

Runs the working-tree _refresh_live_entry_evidence directly against the
production audit DB with a bounded extraction budget.  With the extraction
isolation fix, the cheap store-driven artifact rebuild completes regardless
of extraction interrupts.  No writer threads are started: the constructor is
lazy and the refresh uses its own read-only audit connection.
"""
import os, sys, time
sys.path.insert(0, ".")

# Bound the extraction phase hard: the rebuild is what matters here; the
# background catch-up script is already advancing extraction separately.
os.environ.setdefault("MERID_LIVE_EVIDENCE_QUERY_TIMEOUT_S", "3")
os.environ.setdefault("MERID_LIVE_EVIDENCE_WINDOW_HOURS", "24")

from merid.execution.decision_audit_ledger import DecisionAuditLedger

def main() -> None:
    t0 = time.time()
    ledger = DecisionAuditLedger(db_path="data/decision_audit.db")
    print("ledger constructed, starting refresh", flush=True)
    ledger._refresh_live_entry_evidence(time.time(), 24.0)
    print(f"refresh returned after {time.time()-t0:.1f}s", flush=True)
    try:
        import json
        d = json.load(open("data/live_entry_evidence.json"))
        print("artifact generated_at age_s:", round(time.time() - float(d.get("generated_at", 0)), 1), flush=True)
        print("assets present:", sorted((d.get("assets") or {}).keys()), flush=True)
    except Exception as exc:
        print("artifact readback failed:", exc, flush=True)

if __name__ == "__main__":
    main()
