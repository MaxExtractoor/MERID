#!/usr/bin/env python
"""PowerShell supervision-script integrity gate (2026-12-30).

Postmortem driver: a UTF-8 em-dash byte sequence in the server watchdog
decoded as a phantom smart-quote string delimiter when Windows PowerShell
5.1 read the BOM-less file as ANSI, and the script would not parse at all.
Production supervision scripts are therefore held to a strict contract:

* pure ASCII (no BOM-less multibyte ambiguity under ANSI reading), and
* tokenize-clean under the PowerShell parser when pwsh/powershell is
  available on the host.

Scoped to the supervision-critical set rather than every legacy script —
several older files carry non-ASCII bytes inside comments and parse fine
because they were written with a BOM; reformatting them is out of scope.

CI runs this on ubuntu (pwsh preinstalled); locally any python3 works and
the parse stage is skipped with a warning when no PowerShell is present.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CRITICAL = [
    "scripts/merid_server_watchdog.ps1",
    "scripts/_launch_watchdog.ps1",
    "scripts/_launch_server.ps1",
    "scripts/install_watchdog_task.ps1",
    "start_15m.ps1",
]


def check_ascii(path: Path) -> list[str]:
    problems = []
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [f"{path}: unreadable: {exc}"]
    count = sum(1 for b in data if b > 127)
    if count:
        problems.append(f"{path}: {count} non-ASCII byte(s) — supervision scripts must be pure ASCII")
    return problems


def parse_check(path: Path, shell: str) -> list[str]:
    """Tokenize the file under the real PowerShell parser."""
    ps_script = (
        "$errs = $null; "
        "[void][System.Management.Automation.PSParser]::Tokenize("
        f"(Get-Content -Raw '{str(path).replace(chr(39), chr(39)*2)}'), "
        "[ref]$errs); "
        "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Output ('ERR: ' + $_.Message) }; exit 1 } "
        "else { Write-Output 'OK'; exit 0 }"
    )
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".ps1", delete=False, encoding="ascii"
        ) as tf:
            tf.write(ps_script)
            tmp = tf.name
        proc = subprocess.run(
            [shell, "-NoProfile", "-File", tmp],
            capture_output=True,
            text=True,
            timeout=60,
        )
        try:
            Path(tmp).unlink(missing_ok=True)
        except Exception:
            pass
        if proc.returncode != 0:
            return [f"{path}: parse errors: {(proc.stdout or proc.stderr).strip()[:400]}"]
    except Exception as exc:
        return [f"{path}: parse check failed to run: {exc}"]
    return []


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    problems: list[str] = []
    for rel in CRITICAL:
        problems.extend(check_ascii(root / rel))

    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        print("WARN: no powershell/pwsh on PATH; ASCII checks ran, parse stage skipped")
    else:
        for rel in CRITICAL:
            problems.extend(parse_check(root / rel, shell))

    if problems:
        for p in problems:
            print("FAIL:", p)
        return 1
    print(f"powershell supervision scripts OK ({len(CRITICAL)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
