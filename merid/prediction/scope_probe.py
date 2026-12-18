"""Bounded live-probe admissions for scope-excluded lane cells.

2026-12-18 (operator-directed breathing-room architecture): static
asset/side scope exclusions rest on evidence of very different quality —
some fresh and dense (drift-YES shadow cohorts, continuously measured and
self-releasing), some thin or absent (pinned NO-side, cheap-YES mirror,
late_taker YES-side have ZERO shadow coverage, so the fail-closed release
machinery starves and the blocks become effectively permanent and blind).

The probe architecture converts the hard block into bounded exploration
for the starved cells: a scope-excluded candidate that passes EVERY other
lane condition — band, TTE, EV floor, model-probability floors, basis,
per-ticker caps — may admit as a live probe when ALL of the probe bounds
hold:

  * probe EV margin: net_ev >= MERID_SCOPE_PROBE_MIN_EV_C (default 2.0c,
    stricter than every lane floor — the admission must clear ordinary
    economics with room, never a negative-expectation exploration);
  * per-cell frequency cap: MERID_SCOPE_PROBE_CELL_DAILY_CAP (default 2)
    per (lane, asset, side) per UTC day;
  * global frequency cap: MERID_SCOPE_PROBE_GLOBAL_DAILY_CAP (default 8)
    across all cells per UTC day — worst-case tuition bounded at
    ~8 x entry-price per day regardless of cell count;
  * lane-native basis only — the probe measures exactly what the lane
    would trade (maker lanes probe as maker, taker lanes as taker), so
    the evidence transfers to the scope-release decision directly.

This implements the never-zero exploration arm of the standard
non-stationary bandit architecture (discounted Thompson sampling /
budgeted exploration with promotion bars): cells with stale-or-absent
evidence re-measure at bounded cost with the CURRENT execution stack;
cells whose free shadow coverage is already dense (drift-YES) need no
paid probing because the self-release channel never closes — and indeed
drift-YES probes still fire here at the same bounded rate, because the
shadow channel measures only the counterfactual texture while the probe
measures realized fill economics end-to-end.

Probe admissions are logged to logs/scope_probe_admissions.jsonl (one
JSON per admission evaluation) and counted in
data/scope_probe_state.json.  Graduation is unchanged: when the cohort's
settled evidence — shadow or realized — clears the lane's release bound,
the existing scope-release machinery admits it at full size.

Master switch: MERID_SCOPE_PROBE_ENABLED (default off in code; production
.env sets 1).  Per-cell suppression without code changes:
MERID_SCOPE_PROBE_EXCLUDE_CELLS="drift|*|yes,pinned|DOGE|no" style
comma-separated lane|asset|side globs (* wildcard).
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional

_lock = threading.RLock()
_state = None
_state_date = None

_STATE_PATH = os.path.join("data", "scope_probe_state.json")
_LOG_PATH = os.path.join("logs", "scope_probe_admissions.jsonl")


def scope_probe_enabled() -> bool:
    return os.environ.get("MERID_SCOPE_PROBE_ENABLED", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def probe_min_ev_cents() -> float:
    try:
        return float(os.environ.get("MERID_SCOPE_PROBE_MIN_EV_C", "2.0"))
    except Exception:
        return 2.0


def probe_cell_daily_cap() -> int:
    try:
        return max(0, int(os.environ.get("MERID_SCOPE_PROBE_CELL_DAILY_CAP", "2")))
    except Exception:
        return 2


def probe_global_daily_cap() -> int:
    try:
        return max(0, int(os.environ.get("MERID_SCOPE_PROBE_GLOBAL_DAILY_CAP", "8")))
    except Exception:
        return 8


def _excluded_cells() -> list:
    raw = os.environ.get("MERID_SCOPE_PROBE_EXCLUDE_CELLS", "")
    out = []
    for part in raw.split(","):
        part = part.strip().lower()
        if not part:
            continue
        bits = part.split("|")
        while len(bits) < 3:
            bits.append("*")
        out.append(tuple(bits[:3]))
    return out


def _cell_excluded(lane: str, asset: str, side: str) -> bool:
    lane = str(lane or "").lower()
    asset = str(asset or "").upper()
    side = str(side or "").lower()
    for gl, ga, gs in _excluded_cells():
        if gl not in ("*", lane):
            continue
        if ga not in ("*", asset.lower()) and ga.upper() != asset:
            continue
        if gs not in ("*", side):
            continue
        return True
    return False


def _utc_day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _load_state() -> dict:
    global _state, _state_date
    today = _utc_day()
    with _lock:
        if _state is not None and _state_date == today:
            return _state
        st = {"cells": {}, "global": 0}
        try:
            with open(_STATE_PATH, "r", encoding="utf8") as fh:
                raw = json.load(fh)
            if raw.get("date") == today:
                st["cells"] = dict(raw.get("cells") or {})
                st["global"] = int(raw.get("global") or 0)
        except Exception:
            pass
        _state = st
        _state_date = today
        return _state


def _persist_state() -> None:
    try:
        os.makedirs(os.path.dirname(_STATE_PATH), exist_ok=True)
        tmp = _STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf8") as fh:
            json.dump(
                {"date": _state_date, "cells": _state["cells"], "global": _state["global"]},
                fh,
            )
        os.replace(tmp, _STATE_PATH)
    except Exception:
        pass


def probe_counts_today() -> dict:
    st = _load_state()
    return {"global": st["global"], "cells": dict(st["cells"])}


def try_probe_admit(
    lane: str,
    asset: Optional[str],
    side: Optional[str],
    net_ev_cents: Optional[float],
    *,
    ticker: Optional[str] = None,
    price_cents: Optional[float] = None,
) -> bool:
    """Atomic probe-admission check + budget consumption.

    Returns True exactly once per consumed probe budget unit — the caller
    treats True as "admit despite the scope exclusion".  Budget is consumed
    at admission-evaluation time (not fill time): downstream gates may still
    veto, so realized probe frequency is at or below the configured caps —
    conservative by design.
    """
    if not scope_probe_enabled():
        return False
    try:
        if net_ev_cents is None or float(net_ev_cents) < probe_min_ev_cents():
            return False
    except (TypeError, ValueError):
        return False
    lane_k = str(lane or "").lower()
    asset_k = str(asset or "").upper()
    side_k = str(side or "").lower()
    if _cell_excluded(lane_k, asset_k, side_k):
        return False
    cell = f"{lane_k}|{asset_k}|{side_k}"
    with _lock:
        st = _load_state()
        if int(st["cells"].get(cell, 0)) >= probe_cell_daily_cap():
            return False
        if int(st["global"]) >= probe_global_daily_cap():
            return False
        st["cells"][cell] = int(st["cells"].get(cell, 0)) + 1
        st["global"] = int(st["global"]) + 1
        _persist_state()
    try:
        os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
        with open(_LOG_PATH, "a", encoding="utf8") as fh:
            fh.write(json.dumps({
                "ts": time.time(),
                "lane": lane_k,
                "asset": asset_k,
                "side": side_k,
                "ticker": ticker,
                "price_cents": price_cents,
                "net_ev_cents": float(net_ev_cents),
                "cell_count": st["cells"][cell],
                "global_count": st["global"],
            }) + "\n")
    except Exception:
        pass
    return True
