"""Shrink-only legacy-failure baseline checker.

Compares pytest junit output against tests/legacy_failure_baseline.txt:
  - any failing test NOT in the baseline is a NEW failure -> hard error
  - any failure inside a maintained directory is ALWAYS a hard error,
    baseline or not (maintained suites are the production safety net)
  - baseline entries that no longer fail are reported as shrink progress

Exit 1 on new/maintained failures, 0 otherwise.
"""
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAINTAINED_PREFIXES = (
    "tests/event_venues/kalshi/",
    "tests/kalshi_alignment/",
    "tests/kalshi_15m/",
    "tests/position_management/",
)


def load_baseline(path):
    out = set()
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#"):
            out.add(line)
    return out


def junit_failures(junit_path):
    tree = ET.parse(junit_path)
    failures = set()
    for tc in tree.iter("testcase"):
        bad = tc.find("failure") is not None or tc.find("error") is not None
        if not bad:
            continue
        classname = tc.get("classname", "")
        name = tc.get("name", "")
        file_attr = tc.get("file")
        if file_attr:
            nodeid = f"{file_attr}::{name}"
        else:
            # classname is dotted path — reconstruct best-effort nodeid
            parts = classname.split(".")
            fpath = "/".join(parts) + ".py"
            nodeid = f"{fpath}::{name}"
        failures.add(nodeid)
    return failures


def normalize(nodeid):
    """Normalize nodeid variants: strip class segments mismatch is impossible
    to fully reconcile, so we compare on (file, bare-test-name) tuples."""
    if "::" in nodeid:
        f, rest = nodeid.split("::", 1)
        bare = rest.split("::")[-1]
        return (f, bare)
    return (nodeid, nodeid)


def main():
    junit = sys.argv[1] if len(sys.argv) > 1 else "reports/full-discovery.xml"
    baseline_path = sys.argv[2] if len(sys.argv) > 2 else "tests/legacy_failure_baseline.txt"

    baseline = load_baseline(baseline_path)
    failures = junit_failures(junit)

    base_norm = {}
    for b in baseline:
        base_norm.setdefault(normalize(b), b)

    new_failures = []
    maintained_failures = []
    for f in sorted(failures):
        n = normalize(f)
        in_baseline = n in base_norm or f in baseline
        is_maintained = f.startswith(MAINTAINED_PREFIXES)
        if is_maintained:
            maintained_failures.append(f)
        elif not in_baseline:
            new_failures.append(f)

    shrunk = len([b for b in baseline if normalize(b) not in {normalize(f) for f in failures}])

    print(f"baseline entries: {len(baseline)}; current failures: {len(failures)}")
    print(f"shrink progress: {shrunk} baseline entries no longer failing")
    if maintained_failures:
        print(f"\nHARD ERROR — {len(maintained_failures)} failures in MAINTAINED suites (never baselineable):")
        for f in maintained_failures[:20]:
            print(f"  {f}")
    if new_failures:
        print(f"\nHARD ERROR — {len(new_failures)} NEW failures not in baseline:")
        for f in new_failures[:20]:
            print(f"  {f}")
    if new_failures or maintained_failures:
        sys.exit(1)
    print("\nbaseline check passed: no new failures, no maintained-suite failures")
    sys.exit(0)


if __name__ == "__main__":
    main()
