"""Cross-platform non-blocking process singleton lock.

The lock is an OS file lock held for the lifetime of the owning process.  It
survives no reboots and leaves no stale-pid ambiguity: a crashed/killed
process releases the kernel lock even when the file itself remains.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


class ProcessLockError(RuntimeError):
    """The singleton lock is already held or cannot be acquired."""


class ProcessLock:
    """Context manager for a byte-range/file lock at ``path``."""

    def __init__(self, path: os.PathLike | str):
        self.path = Path(path)
        self._fh: Optional[object] = None

    def acquire(self) -> "ProcessLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                if fh.seek(0, os.SEEK_END) == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception as exc:
            fh.close()
            raise ProcessLockError(f"process lock busy: {self.path}") from exc
        self._fh = fh
        return self

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            fh.close()
        except Exception:
            pass

    @property
    def acquired(self) -> bool:
        return self._fh is not None

    def __enter__(self) -> "ProcessLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
