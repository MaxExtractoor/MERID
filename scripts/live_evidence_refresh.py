#!/usr/bin/env python3
"""One-shot external refresh of data/live_entry_evidence.json.

This is the scheduled-task/manual recovery counterpart to the long-running
``scripts/evidence_refresh_worker.py`` daemon.  Both paths share
``data/evidence_refresh_worker.lock`` with the in-process fallback refresh, so
a stale scheduled invocation cannot race the production worker or split the
companion evidence-store write lock.

Use this instead of running ad-hoc ledger extraction snippets.  It performs
the audit-DB extraction and artifact rebuild in a separate process at reduced
CPU priority; the trading process only reads the resulting artifact.

Usage:
    python scripts/live_evidence_refresh.py [--hours 24] [--db data/decision_audit.db]
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
except Exception:
    pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--hours",
        type=float,
        default=float(os.environ.get("MERID_LIVE_EVIDENCE_WINDOW_HOURS", "24.0")),
        help="trailing window of settled outcomes to aggregate",
    )
    ap.add_argument("--db", default="data/decision_audit.db")
    ap.add_argument("--path", default="data/live_entry_evidence.json")
    args = ap.parse_args()

    os.environ["MERID_LIVE_EVIDENCE_PATH"] = args.path

    from merid.evidence_refresh_worker import (
        _DEFAULT_LOCK_PATH,
        _print_line,
        lower_process_priority,
        refresh_once,
    )
    from merid.utils.process_lock import ProcessLock, ProcessLockError

    lock_path = os.environ.get(
        "MERID_EVIDENCE_WORKER_LOCK_PATH", str(_DEFAULT_LOCK_PATH)
    )
    try:
        lock = ProcessLock(lock_path).acquire()
    except ProcessLockError:
        _print_line(f"evidence refresh already active; lock held: {lock_path}")
        return 0

    try:
        lower_process_priority()
        from merid.execution.decision_audit_ledger import DecisionAuditLedger

        t0 = time.time()
        ledger = DecisionAuditLedger(db_path=args.db)
        result = refresh_once(ledger, args.hours)
        elapsed = time.time() - t0
        print(
            f"refresh completed in {elapsed:.1f}s "
            f"(worker measured {float(result['duration_s']):.1f}s)",
            flush=True,
        )

        if os.path.exists(args.path):
            import json

            with open(args.path) as f:
                art = json.load(f)
            print(
                f"artifact: generated_at={float(art.get('generated_at') or 0.0):.0f} "
                f"window_hours={art.get('window_hours')} "
                f"rows_in_window={art.get('rows_in_window')}",
                flush=True,
            )
            return 0
        print("ERROR: artifact not written", flush=True)
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
