"""Periodic runner for cbp_shadow_graduation_scoring.py.

The release gate in current_build_provisional reads
``data/cbp_shadow_scores.json``; this daemon keeps it fresh so suspended
cells accumulate graduation evidence continuously instead of only when
someone remembers to run the scorer by hand.  Cadence default 30min —
the audit-DB scan costs ~1-2min on the spindle, so faster is waste;
slower starves short suspensions of timely evidence.

Stop with Ctrl-C; no state is lost (the scorer rebuilds from scratch
inside its lookback window every run).

Usage:  .venv/Scripts/python.exe scripts/cbp_shadow_scorer_daemon.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTERVAL_S = float(os.environ.get("MERID_CBP_SHADOW_SCORER_INTERVAL_S", "1800"))
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
SCORER = ROOT / "scripts" / "cbp_shadow_graduation_scoring.py"


def main() -> int:
    print(f"[shadow-scorer-daemon] cadence {INTERVAL_S}s — scorer: {SCORER.name}", flush=True)
    while True:
        started = time.time()
        try:
            proc = subprocess.run(
                [str(PYTHON), str(SCORER)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=600,
            )
            out = (proc.stdout or "").strip().splitlines()
            summary = out[0] if out else (proc.stderr or "no output").strip()[:160]
            print(f"[shadow-scorer-daemon] {time.strftime('%H:%M:%S')} {summary}", flush=True)
        except Exception as exc:
            print(f"[shadow-scorer-daemon] scorer error: {exc}", flush=True)
            traceback.print_exc()
        elapsed = time.time() - started
        time.sleep(max(60.0, INTERVAL_S - elapsed))


if __name__ == "__main__":
    raise SystemExit(main())
