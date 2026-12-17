"""Shared repository-source scanning for guardrail tests.

The production host's repo root holds huge untracked artifact trees
(``data/``, ``logs/``, ``audit_output_*``, backups, scratch output) — an
``os.walk`` of the root traverses millions of files and cannot complete in
practical time there.  Guardrail tests exist to constrain *shipped* source;
version control is the authoritative definition of what ships, so scanning
exactly the git-tracked file set is both the correct semantic scope and a
bounded-cost operation everywhere.

``tracked_python_files`` shells out to ``git ls-files`` and falls back to
the traditional pruned walk (now including the artifact directories) when
git or the repository metadata is unavailable, so the tests still run in
exported source trees.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import List

# Directory names that never contain shipped source.  Kept for the fallback
# walk; the git-tracked path needs no pruning because artifact trees are
# untracked by construction.
PRUNE_DIR_NAMES = {
    ".git", ".claude", "__pycache__", ".pytest_cache", ".hypothesis",
    "venv", ".venv", "node_modules", "dist", "build",
    "data", "logs", "snapshots",
}

# Prefixes of artifact directories that accumulate untracked output in the
# repo root on long-lived production hosts (audit_output_20260818_*, etc.).
PRUNE_DIR_PREFIXES = ("audit_output", "backup", "pytest_tmp")


def _is_pruned(dirname: str) -> bool:
    if dirname in PRUNE_DIR_NAMES:
        return True
    return any(dirname.startswith(prefix) for prefix in PRUNE_DIR_PREFIXES)


def git_tracked_files(repo_root: Path) -> List[Path] | None:
    """All git-tracked files under ``repo_root``, or None when unavailable.

    Resolves the repository toplevel first so subdirectory roots are handled
    correctly (``git ls-files`` reports paths relative to the toplevel).
    """
    repo_root = Path(repo_root).resolve()
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(repo_root),
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if top.returncode != 0 or not top.stdout:
        return None
    top_raw = top.stdout.decode("utf-8", errors="replace") if isinstance(top.stdout, bytes) else top.stdout
    toplevel = Path(top_raw.strip()).resolve()
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(toplevel),
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    raw = proc.stdout.decode("utf-8", errors="replace") if isinstance(proc.stdout, bytes) else proc.stdout
    files = []
    for rel in raw.split("\0"):
        rel = rel.strip()
        if not rel:
            continue
        path = toplevel / rel
        # Restrict to files under the requested root.
        try:
            path.relative_to(repo_root)
        except ValueError:
            continue
        files.append(path)
    return files or None


def tracked_python_files(repo_root: Path) -> List[Path]:
    """Python files in the shipped source tree.

    Uses the git-tracked file set when available (exact shipped-source
    semantics, bounded cost on artifact-heavy hosts); otherwise walks the
    tree pruning vendored and artifact directories.
    """
    repo_root = Path(repo_root)
    tracked = git_tracked_files(repo_root)
    if tracked is not None:
        return [p for p in tracked if p.suffix == ".py" and p.exists()]

    found: List[Path] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if not _is_pruned(d)]
        for filename in files:
            if filename.endswith(".py"):
                found.append(Path(root) / filename)
    return found
