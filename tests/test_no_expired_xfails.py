"""Meta-test: no xfail marker may carry an expired remediation date.

Background: the AUDIT-2026-09-22 defect series pinned `Expiry 2026-10-15`
dates and every one of them lapsed silently — including a SEV-0 disabled
kill switch (AUDIT-2026-09-22-02) that sat dead in production for months.
An xfail with an expiry date is a promise; this test is the enforcement
mechanism.  It scans every test file for xfail/defect markers bearing an
`Expiry YYYY-MM-DD` date and fails if any date is in the past.

If you are here because this test failed:
  - the defect is fixed: remove the xfail marker (the test now passes);
  - the defect is real and you are committing to fix it: move the expiry
    forward AND record the new date in AGENTS.md with an owner;
  - the risk is consciously accepted: convert the xfail into a permanent
    skip whose text says RISK-ACCEPTED with the operator sign-off date.
"""

import re
from datetime import date
from pathlib import Path

TESTS_ROOT = Path(__file__).resolve().parent

# Matches `Expiry 2026-10-15` / `expiry: 2026-10-15` inside xfail/defect text.
_EXPIRY_RE = re.compile(r"[Ee]xpiry[:\s=]+(\d{4})-(\d{2})-(\d{2})")


def _iter_expiry_markers():
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        if path.name == Path(__file__).name:
            continue
        try:
            src = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for m in _EXPIRY_RE.finditer(src):
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            line = src[: m.start()].count("\n") + 1
            yield path, line, d


def test_no_expired_xfail_markers():
    today = date.today()
    expired = [
        (p, line, d)
        for p, line, d in _iter_expiry_markers()
        if d < today
    ]
    if expired:
        detail = "\n".join(
            f"  {p.relative_to(TESTS_ROOT)}:{line} — expired {d.isoformat()}"
            for p, line, d in expired[:30]
        )
        raise AssertionError(
            f"{len(expired)} expired xfail/defect markers (deadline-driven "
            f"remediation lapsed silently — this is how the SEV-0 kill-switch "
            f"defect sat unnoticed). Fix, re-date with owner, or convert to "
            f"RISK-ACCEPTED skip:\n{detail}"
        )
