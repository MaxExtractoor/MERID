"""Tail-calibration overlay resolution + integrity validation (2026-12-30).

Structural defect closed here: the dirty-tree boot gate pins
``data/probability_tail_calibration.json`` as a committed live-money-path
artifact, while the scheduled refit machinery (calibration_health) rewrote
that same file continuously during normal uptime.  Every multi-day run
re-dirtied the tree, so ANY crash left the watchdog unable to relaunch —
the 2026-12-29 spindle-livelock wedge became a ~15h outage purely because
of this conflict, not because of the wedge itself.

Resolution per the operator-directed design:

* ``data/probability_tail_calibration.json`` stays the COMMITTED BASELINE
  under the boot gate.  It is updated deliberately (operator refit +
  commit) and acts as the always-valid safety floor.
* Scheduled refits now promote into the NON-GATED OVERLAY
  ``data/runtime/tail_calibration_overlay.json`` (gitignored) with a
  sidecar ``.meta.json`` carrying a sha256 content hash, schema version,
  and provenance.  Writes are atomic tmp+replace end-to-end.
* Readers resolve the EFFECTIVE artifact: overlay when it passes
  validation, otherwise the baseline.  A torn, corrupt, hash-mismatched,
  or schema-unknown overlay can never price a contract — the loader falls
  back to the committed baseline automatically, which is the boot-time
  fallback the design requires.

The helpers here are deliberately dependency-free so both the pricing
loader (tail_calibrator) and the provenance digest
(current_build_provisional) share one validation implementation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

OVERLAY_SCHEMA_VERSION = 1

_ROOT = Path(__file__).resolve().parents[3]

BASELINE_REL = "data/probability_tail_calibration.json"
OVERLAY_REL = "data/runtime/tail_calibration_overlay.json"


def baseline_path() -> Path:
    return Path(
        os.environ.get("MERID_TAIL_CALIBRATION_PATH") or (_ROOT / BASELINE_REL)
    )


def overlay_path() -> Path:
    return Path(
        os.environ.get("MERID_TAIL_CALIBRATION_OVERLAY_PATH")
        or (_ROOT / OVERLAY_REL)
    )


def meta_path_for(overlay: Path) -> Path:
    return overlay.with_name(overlay.name + ".meta.json")


def compute_meta(payload_bytes: bytes, *, source: str) -> Dict[str, Any]:
    import time as _time

    return {
        "schema_version": OVERLAY_SCHEMA_VERSION,
        "sha256": hashlib.sha256(payload_bytes).hexdigest(),
        "source": source,
        "written_ts": _time.time(),
    }


def validate_curve_shape(data: Dict[str, Any]) -> Optional[str]:
    """Structural validation of a tail-calibration artifact payload.

    Returns None when valid, else a short rejection reason.  This is
    deliberately stricter than ``from_dict``'s lenient parsing — the overlay
    is machine-written and machine-verified, so anything malformed is
    treated as corruption rather than coerced.
    """
    if not isinstance(data, dict):
        return "payload is not a JSON object"
    yes_p = data.get("yes_held_prices")
    yes_q = data.get("yes_actual_probs")
    if yes_p is None and "held_prices" in data:
        yes_p = data.get("held_prices")
        yes_q = data.get("actual_probs")
    if not isinstance(yes_p, list) or not yes_p:
        return "yes/legacy held_prices missing or empty"
    if not isinstance(yes_q, list) or len(yes_q) != len(yes_p):
        return "actual_probs length mismatch"
    for arr, label in ((yes_p, "prices"), (yes_q, "probs")):
        for v in arr:
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                return f"non-numeric entry in {label}"
            if v != v or v in (float("inf"), float("-inf")):
                return f"non-finite entry in {label}"
    for v in yes_q:
        if v < 0.0 or v > 1.0:
            return "probability outside [0,1]"
    return None


_validation_cache: Dict[str, Any] = {
    "key": None,       # (overlay_mtime, meta_mtime)
    "result": None,    # (path, mtime, data) or None
}


def reset_validation_cache() -> None:
    _validation_cache["key"] = None
    _validation_cache["result"] = None


def read_validated_overlay() -> Optional[Tuple[Path, float, Dict[str, Any]]]:
    """Read and validate the overlay artifact.

    Returns ``(path, mtime, parsed_json)`` when the overlay exists, parses,
    passes structural validation, and matches its sidecar hash/schema.
    Any failure returns None — callers fall back to the baseline.

    Validation is content-work (read + sha256 + parse), so results are
    cached keyed on the (overlay mtime, meta mtime) pair — the only inputs
    that can change the verdict.  The pricing loader calls this per
    decision evaluation; steady-state cost is two stat() calls.
    """
    overlay = overlay_path()
    meta_file = meta_path_for(overlay)
    try:
        ov_mtime = overlay.stat().st_mtime
        meta_mtime = meta_file.stat().st_mtime
    except OSError:
        # Absent overlay (or absent meta) is a valid steady state — cache it
        # too, or every decision pays two failing stat() calls.
        key = ("absent",)
        if _validation_cache["key"] == key:
            return _validation_cache["result"]
        _validation_cache["key"] = key
        _validation_cache["result"] = None
        return None
    key = (ov_mtime, meta_mtime)
    if _validation_cache["key"] == key:
        return _validation_cache["result"]
    result = _validate_overlay_uncached(overlay, ov_mtime, meta_file)
    _validation_cache["key"] = key
    _validation_cache["result"] = result
    return result


def _validate_overlay_uncached(
    overlay: Path, ov_mtime: float, meta_file: Path
) -> Optional[Tuple[Path, float, Dict[str, Any]]]:
    try:
        raw = overlay.read_bytes()
    except OSError:
        return None
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception:
        logger.info("[TAIL-CAL-OVERLAY] overlay present but meta unreadable; using baseline")
        return None
    if meta.get("schema_version") != OVERLAY_SCHEMA_VERSION:
        logger.info("[TAIL-CAL-OVERLAY] overlay schema mismatch; using baseline")
        return None
    if meta.get("sha256") != hashlib.sha256(raw).hexdigest():
        logger.warning("[TAIL-CAL-OVERLAY] overlay hash mismatch (torn/corrupt); using baseline")
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        logger.warning("[TAIL-CAL-OVERLAY] overlay JSON unparseable; using baseline")
        return None
    reject = validate_curve_shape(data)
    if reject is not None:
        logger.warning("[TAIL-CAL-OVERLAY] overlay failed shape validation (%s); using baseline", reject)
        return None
    return overlay, ov_mtime, data


def write_overlay_atomic(data: Dict[str, Any], *, source: str) -> bool:
    """Atomically write overlay payload + sidecar meta.

    Payload first (tmp+replace), then meta (tmp+replace).  A crash between
    the two leaves a hash mismatch, which validation treats as invalid —
    fail-closed to baseline, never a torn read.
    """
    overlay = overlay_path()
    try:
        overlay.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(data).encode("utf-8")
        tmp = overlay.with_name(overlay.name + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, overlay)
        meta = compute_meta(raw, source=source)
        meta_file = meta_path_for(overlay)
        mtmp = meta_file.with_name(meta_file.name + ".tmp")
        mtmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
        os.replace(mtmp, meta_file)
        return True
    except Exception as exc:
        logger.warning("[TAIL-CAL-OVERLAY] overlay write failed: %s", exc)
        return False


def effective_artifact() -> Tuple[Path, Optional[float], str]:
    """Resolve the effective calibration artifact.

    Returns ``(path, mtime_or_none, source)`` where source is ``"overlay"``
    or ``"baseline"``.  Used by the provenance digest so the recorded
    calibration version reflects what actually prices contracts.
    """
    ov = read_validated_overlay()
    if ov is not None:
        return ov[0], ov[1], "overlay"
    base = baseline_path()
    try:
        return base, base.stat().st_mtime, "baseline"
    except OSError:
        return base, None, "baseline"
