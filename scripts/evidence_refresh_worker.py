#!/usr/bin/env python
"""Production entrypoint for the external live-evidence refresh worker."""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

# pythonw/no-console launches need a real stream before module loggers bind.
if sys.stdout is None:
    _log = open(_REPO_ROOT / "data" / "evidence_refresh_worker.log", "a", buffering=1)
    sys.stdout = sys.stderr = _log

from dotenv import load_dotenv  # noqa: E402

load_dotenv(_REPO_ROOT / ".env")

from merid.evidence_refresh_worker import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
