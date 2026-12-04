"""Shared asynchronous JSONL writer for high-frequency research telemetry.

The trading process must never pay open/write/close or JSON-serialization
costs for observe-only telemetry on the decision hot path.  This module uses
one bounded queue and one daemon drain thread for all telemetry files:

* callers submit immutable record snapshots and return immediately;
* the drain thread serializes records, groups bursts by destination, and
  opens each file once per flush rather than once per record;
* queue backpressure drops telemetry instead of blocking trading;
* size-capped rotation bounds hot JSONL files on the production spindle;
* test environments stay synchronous so unit tests can assert writes
  immediately after calling the producer.

Durability contract: this is for research/diagnostic JSONL only, not the
financial or decision-audit spine.  A process kill can lose at most the small
queued flush window; accepted writes are never acknowledged as durable.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_QUEUE_MAX = int(os.environ.get("MERID_ASYNC_JSONL_QUEUE_MAX", "20000"))
_FLUSH_IDLE_S = float(os.environ.get("MERID_ASYNC_JSONL_FLUSH_IDLE_S", "0.5"))
_MAX_BATCH_ITEMS = int(os.environ.get("MERID_ASYNC_JSONL_BATCH_ITEMS", "1000"))
_MAX_BATCH_BYTES = int(os.environ.get("MERID_ASYNC_JSONL_BATCH_BYTES", str(8 * 1024 * 1024)))

_Q: "queue.Queue[Tuple['AsyncJsonlWriter', Dict[str, Any]]]" = queue.Queue(maxsize=_QUEUE_MAX)
_THREAD_STARTED = False
_THREAD_LOCK = threading.Lock()
_WRITERS: Dict[Tuple[str, int, int], "AsyncJsonlWriter"] = {}
_WRITERS_LOCK = threading.Lock()
_DROPPED_TOTAL = 0


def _is_test_env() -> bool:
    return os.environ.get("MERID_ENV", "").strip().lower() in ("testing", "test", "ci")


def _rotation_path(path: Path, idx: int) -> Path:
    # Match utils.jsonl_writer.JsonlWriter's historical suffix shape:
    # decision_telemetry.jsonl -> decision_telemetry.jsonl.1
    return path.with_suffix(f".jsonl.{idx}")


def _rotate_if_needed(path: Path, max_bytes: int, backup_count: int, incoming: int) -> None:
    if max_bytes <= 0:
        return
    try:
        if path.stat().st_size + incoming <= max_bytes:
            return
    except OSError:
        return
    for idx in range(backup_count - 1, 0, -1):
        src = _rotation_path(path, idx)
        dst = _rotation_path(path, idx + 1)
        try:
            if src.exists():
                if idx + 1 > backup_count:
                    src.unlink(missing_ok=True)
                else:
                    os.replace(src, dst)
        except OSError:
            pass
    try:
        os.replace(path, _rotation_path(path, 1))
    except OSError:
        pass


def _serialize_record(writer: "AsyncJsonlWriter", record: Dict[str, Any]) -> Optional[str]:
    try:
        if writer.write_errors:
            record = dict(record)
            record["write_failures_total"] = writer.write_errors
        return json.dumps(record, default=str, separators=(",", ":")) + "\n"
    except Exception:
        writer.write_errors += 1
        writer.last_failure = "serialization failed"
        return None


def _flush_group(writer: "AsyncJsonlWriter", records: List[Dict[str, Any]]) -> None:
    if not records:
        return
    try:
        writer.path.parent.mkdir(parents=True, exist_ok=True)
        lines: List[str] = []
        for rec in records:
            line = _serialize_record(writer, rec)
            if line is not None:
                lines.append(line)
        if not lines:
            return
        incoming = sum(len(x.encode("utf-8", errors="replace")) for x in lines)
        _rotate_if_needed(writer.path, writer.max_bytes, writer.backup_count, incoming)
        with open(writer.path, "a", encoding="utf-8") as fh:
            fh.writelines(lines)
    except Exception as exc:
        writer.write_errors += len(records)
        writer.last_failure = f"{type(exc).__name__}: {exc}"


def _writer_main() -> None:
    while True:
        pending: Dict[AsyncJsonlWriter, List[Dict[str, Any]]] = {}
        items: List[Tuple[AsyncJsonlWriter, Dict[str, Any]]] = []
        try:
            items.append(_Q.get(timeout=_FLUSH_IDLE_S))
        except queue.Empty:
            items = []
        batch_bytes = 0
        while items and len(items) < _MAX_BATCH_ITEMS and batch_bytes < _MAX_BATCH_BYTES:
            try:
                nxt = _Q.get_nowait()
            except queue.Empty:
                break
            items.append(nxt)
            batch_bytes += len(repr(nxt[1])) + 2
        if not items:
            continue
        for writer, record in items:
            pending.setdefault(writer, []).append(record)
        for writer, records in pending.items():
            _flush_group(writer, records)
        for _ in items:
            try:
                _Q.task_done()
            except ValueError:
                break


def _ensure_thread() -> None:
    global _THREAD_STARTED
    if _THREAD_STARTED:
        return
    with _THREAD_LOCK:
        if not _THREAD_STARTED:
            threading.Thread(
                target=_writer_main,
                name="async-jsonl-telemetry-writer",
                daemon=True,
            ).start()
            _THREAD_STARTED = True


def _drain_at_exit() -> None:
    """Best-effort bounded drain; never hang interpreter shutdown for telemetry."""
    deadline = time.monotonic() + 2.0
    while not _Q.empty() and time.monotonic() < deadline:
        time.sleep(0.05)


class AsyncJsonlWriter:
    """Non-blocking rotating JSONL writer API compatible with JsonlWriter."""

    def __init__(
        self,
        path: str | Path,
        max_bytes: int = 100_000_000,
        backup_count: int = 3,
    ) -> None:
        self.path = Path(path)
        self.max_bytes = int(max_bytes)
        self.backup_count = int(backup_count)
        self.write_errors = 0
        self.last_failure: Optional[str] = None

    def append(self, record: Dict[str, Any]) -> bool:
        """Enqueue one record; False means telemetry was dropped/failed."""
        global _DROPPED_TOTAL
        if _is_test_env():
            before = self.write_errors
            _flush_group(self, [dict(record)])
            return self.write_errors == before
        _ensure_thread()
        try:
            _Q.put_nowait((self, dict(record)))
            return True
        except queue.Full:
            _DROPPED_TOTAL += 1
            self.write_errors += 1
            self.last_failure = "queue_full"
            return False

    def healthy(self) -> bool:
        return self.write_errors == 0

    def stats(self) -> Dict[str, Any]:
        try:
            size = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            size = 0
        return {
            "path": str(self.path),
            "size_bytes": size,
            "max_bytes": self.max_bytes,
            "backup_count": self.backup_count,
            "write_errors": self.write_errors,
            "healthy": self.healthy(),
            "queue_depth": _Q.qsize(),
            "dropped_total": _DROPPED_TOTAL,
        }


def get_async_jsonl_writer(
    path: str | Path,
    *,
    max_bytes: int = 100_000_000,
    backup_count: int = 3,
) -> AsyncJsonlWriter:
    """Return the shared writer for one destination/configuration."""
    key = (str(Path(path)), int(max_bytes), int(backup_count))
    with _WRITERS_LOCK:
        writer = _WRITERS.get(key)
        if writer is None:
            writer = AsyncJsonlWriter(path, max_bytes=max_bytes, backup_count=backup_count)
            _WRITERS[key] = writer
        return writer


atexit.register(_drain_at_exit)
