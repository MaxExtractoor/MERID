"""Current-build dual-side provisional lane (``current_build_provisional``).

A bounded, versioned live-learning lane that evaluates BOTH the YES and NO
sides of every first-class asset (BTC, ETH, SOL, XRP, DOGE) under current
executable economics.  It exists because evidence produced by earlier builds —
different router semantics, fee schedules, evidence policy, and exit policy —
must not permanently paralyze the current system, but must not be blindly
trusted either.

Policy
------
    admit iff net_ev_current >= T_provisional(asset, side)

where ``net_ev_current`` is the same cost-aware executable net edge the
canonical pipeline computes (executable ask, exact fee, book/depth and
model-risk reserves already charged).  ``T_provisional`` is deliberately
lower than the legacy generic base+convexity+FLB formula but still positive:

    NO  side: BTC 2.0c, ETH 2.0c, SOL 2.5c, XRP 2.5c, DOGE 2.5c
    YES side: BTC 2.5c, ETH 2.5c, SOL 3.0c, XRP 3.0c, DOGE 3.0c

(YES carries a +0.5c measurement premium: historical YES counterfactuals were
weak and unvalidated for *execution*, so the measurement bar is stricter.)

Cell grid
---------
``asset x side x price-band x TTE-band`` over the bounded domain

    price: 20c <= ask < 90c   (10c bands: 20-30 ... 80-90)
    tte:   120s <= tte <= 600s (bands: [120,300], (300,600])

Cells are generated programmatically — there is no promotion pipeline for this
lane; coverage is a policy statement, not a data-qualified claim.  A region
covered by an approved ``threshold_cells`` registry cell is NEVER re-admitted
through this lane: the qualified cell (including SUSPENDED state) keeps sole
authority there.  The provisional lane owns only regions with no registered
cell.

Legacy-evidence treatment
-------------------------
Inside the provisional domain, the cell-aware evidence policy
(``evidence_policy.evaluate``) is demoted from gate to label:

    * every verdict — SPARSE_MATCHED_INSUFFICIENT, SOFT_PENALTY_INSUFFICIENT,
      CHALLENGE_INSUFFICIENT, ESCAPE_CAP_EXHAUSTED, MATCHING_TOXIC_CELL,
      CELL_EVIDENCE_INSUFFICIENT, and ``matching_hard_block`` alike — is
      recorded as ``legacy_risk_label`` and contributes monitoring intensity,
      never a block by itself;
    * the generic evidence escape-lane budget is not consumed — this lane's
      own caps apply instead;
    * current-build hard safety failures are untouched: stale/untrusted book,
      negative executable EV, unconstructable post-only order, tail/timing
      domain violations, depth/cost-basis/EV-gate failures, and the router's
      immutable ExecutionPolicy all still reject or veto normally.

Execution contract
------------------
Every admitted order is one contract, post-only maker, no taker fallback,
<=1 reprice, ~45s max resting lifetime (``ExecutionPolicy`` stamped at intent
construction; enforced pre-wire by the router).  Quantity is clamped to one
contract regardless of sizing output.

Caps (per UTC day, all independent, env-tunable):

    * ``MERID_PROVISIONAL_DAILY_MAX_FILLS_TOTAL``      (default 3)
    * ``MERID_PROVISIONAL_DAILY_MAX_FILLS_PER_ASSET``  (default 1)
    * ``MERID_PROVISIONAL_DAILY_MAX_FILLS_YES``        (default 1)
    * ``MERID_PROVISIONAL_DAILY_MAX_FILLS_NO``         (default 3)
    * ``MERID_PROVISIONAL_DAILY_MAX_FILLS``            (per cell, default 1)
    * ``MERID_PROVISIONAL_DAILY_MAX_SUBMISSIONS``      (lane-wide, default 20)
    * ``MERID_PROVISIONAL_PER_CELL_MAX_SUBMISSIONS``   (default 5)
    * ``MERID_PROVISIONAL_MAX_OPEN_ORDERS``            (per cell, default 1)
    * ``MERID_PROVISIONAL_MAX_OPEN_ORDERS_TOTAL``      (default 1)

Automatic suspension (fail-closed per cell; durable across restarts via
``data/current_build_provisional_lane.json``):

    * first fill: 5s markout <= -3c, or fill-time EV <= 0, or first settled
      trade worse than -(candidate EV + 2c);
    * ANY fill with fill-time EV <= 0;
    * post-only order fills as taker (fill price crossed the limit) or a
      side/mapping invariant violation — immediate;
    * >= 2 consecutive router rejects;
    * rolling MERID_PROVISIONAL_SUSPEND_MIN_FILLS (default 3): mean net PnL
      < -1c, or median 5s markout < -1c, or >=2 of the last N fills show a
      negative 5s markout;
    * router reject/cross rate > 40% once a cell has >=5 attempts;
    * > 2 execution/integrity failures.

Versioned evidence store
------------------------
Every lifecycle/economic record is appended to

    data/evidence/current_build/<build_sha>/<model_version>/resolutions.jsonl

with build_sha, model_version, calibration_version, evidence_generation,
policy_version, admission_lane, asset, side, price/tte buckets, current EV,
required EV, book source, and post-only state — so current-build fills are
never merged into or confused with legacy counterfactual evidence.  When
combining with legacy posteriors downstream, current-build fills carry high
authority and legacy data decays to prior weight.

Kill switches: ``MERID_PROVISIONAL_LANE=0`` disables the lane entirely (all
candidates fall back to the formula path); ``MERID_PROVISIONAL_MAKER=0``
suppresses emission rather than coercing to taker.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import statistics
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)


LANE_NAME = "current_build_provisional"
POLICY_VERSION = "cbp_v1"
CELL_PREFIX = "cbp_"

ALL_ASSETS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "DOGE")
ALL_SIDES: Tuple[str, ...] = ("yes", "no")

# ---------------------------------------------------------------------------
# Domain + thresholds
# ---------------------------------------------------------------------------

# Hard domain (the approved contract): 20-89c executable ask, 120-600s TTE.
# Env overrides may only NARROW these bounds — widening past the generated
# cell grid admits nothing (fail closed).
_DOMAIN_PRICE_MIN_CENTS = 20
_DOMAIN_PRICE_MAX_CENTS = 90   # exclusive
_DOMAIN_TTE_MIN_S = 120.0
_DOMAIN_TTE_MAX_S = 600.0      # inclusive

_PRICE_BANDS: Tuple[Tuple[int, int], ...] = tuple(
    (lo, lo + 10) for lo in range(20, 90, 10)
)
# Lower band is [120, 300]; upper is (300, 600] — deterministic, no overlap.
_TTE_BANDS: Tuple[Tuple[float, float], ...] = ((120.0, 300.0), (300.0, 600.0))

# Provisional min net EV (cents) per asset x side.  NO follows the dual-side
# rollout table; YES carries the +0.5c measurement premium because legacy YES
# counterfactuals were never validated for passive execution.
_DEFAULT_MIN_EV_CENTS: Dict[str, Dict[str, float]] = {
    "BTC": {"yes": 2.5, "no": 2.0},
    "ETH": {"yes": 2.5, "no": 2.0},
    "SOL": {"yes": 3.0, "no": 2.5},
    "XRP": {"yes": 3.0, "no": 2.5},
    "DOGE": {"yes": 3.0, "no": 2.5},
}


def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, str(default))))
    except Exception:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except Exception:
        return default


def provisional_enabled() -> bool:
    """Master switch: ``MERID_PROVISIONAL_LANE=0`` disables the lane."""
    return _env_flag("MERID_PROVISIONAL_LANE", True)


def provisional_maker_enabled() -> bool:
    """``MERID_PROVISIONAL_MAKER=0`` suppresses emission rather than coercing
    to taker — identical contract to MERID_THRESHOLD_CELL_MAKER."""
    return _env_flag("MERID_PROVISIONAL_MAKER", True)


def provisional_evidence_override_enabled() -> bool:
    """``MERID_PROVISIONAL_EVIDENCE_OVERRIDE=0`` restores legacy evidence
    verdicts as blocks inside the provisional domain (emergency off-switch)."""
    return _env_flag("MERID_PROVISIONAL_EVIDENCE_OVERRIDE", True)


def domain_price_min_cents() -> int:
    return min(
        max(_env_int("MERID_PROVISIONAL_PRICE_MIN_CENTS", _DOMAIN_PRICE_MIN_CENTS),
            _DOMAIN_PRICE_MIN_CENTS),
        _DOMAIN_PRICE_MAX_CENTS,
    )


def domain_price_max_cents() -> int:
    return max(
        min(_env_int("MERID_PROVISIONAL_PRICE_MAX_CENTS", _DOMAIN_PRICE_MAX_CENTS),
            _DOMAIN_PRICE_MAX_CENTS),
        _DOMAIN_PRICE_MIN_CENTS + 1,
    )


def domain_tte_min_seconds() -> float:
    return min(
        max(_env_float("MERID_PROVISIONAL_TTE_MIN_S", _DOMAIN_TTE_MIN_S),
            _DOMAIN_TTE_MIN_S),
        _DOMAIN_TTE_MAX_S,
    )


def domain_tte_max_seconds() -> float:
    return max(
        min(_env_float("MERID_PROVISIONAL_TTE_MAX_S", _DOMAIN_TTE_MAX_S),
            _DOMAIN_TTE_MAX_S),
        _DOMAIN_TTE_MIN_S + 1.0,
    )


def provisional_min_ev_floor_cents() -> float:
    """How far below zero a per-cell provisional min-EV override may reach.

    ``MERID_PROVISIONAL_MIN_EV_FLOOR_C`` (default 0.0) bounds the negative
    excursion.  Values below zero only take effect when an explicit
    ``MERID_PROVISIONAL_MIN_EV_C_*`` override drives a cell under zero;
    defaults can never produce a negative threshold.  Hard-clamped to
    [-10, 0] so a misconfigured floor cannot silently open the lane.
    """
    v = _env_float("MERID_PROVISIONAL_MIN_EV_FLOOR_C", 0.0)
    # Only a negative setting opens negative admission; zero/positive values
    # are a floor of zero, never a loosened one.
    return -min(max(-v, 0.0), 10.0)


def provisional_min_ev_cents(asset: str, side: str) -> float:
    """Per (asset, side) provisional min net EV in cents; env-overridable via
    ``MERID_PROVISIONAL_MIN_EV_C_{ASSET}_{SIDE}`` or the shared
    ``MERID_PROVISIONAL_MIN_EV_C`` fallback.  Negative overrides are honored
    only down to ``provisional_min_ev_floor_cents()`` — a value below the
    floor is clamped to the floor."""
    a, s = str(asset).upper(), str(side).lower()
    default = _DEFAULT_MIN_EV_CENTS.get(a, {}).get(s, 3.0)
    v = os.environ.get(f"MERID_PROVISIONAL_MIN_EV_C_{a}_{s.upper()}")
    if v is None:
        v = os.environ.get("MERID_PROVISIONAL_MIN_EV_C")
    try:
        out = float(v) if v is not None else float(default)
    except Exception:
        return float(default)
    return max(out, provisional_min_ev_floor_cents())


class ProvisionalCell(NamedTuple):
    """One bounded provisional cell: asset x side x price-band x tte-band.

    Price bounds are half-open (``pmin <= ask < pmax``); TTE bands are
    ``[120,300]`` then ``(300,600]`` — see :func:`_tte_in_band`.
    """

    cell_id: str
    asset: str
    side: str  # "yes" | "no"
    price_min_cents: int
    price_max_cents: int
    tte_min_seconds: float
    tte_max_seconds: float
    min_net_ev_cents: float


def _build_cells() -> Tuple[ProvisionalCell, ...]:
    cells: List[ProvisionalCell] = []
    for asset in ALL_ASSETS:
        for side in ALL_SIDES:
            for pmin, pmax in _PRICE_BANDS:
                for tlo, thi in _TTE_BANDS:
                    cells.append(ProvisionalCell(
                        cell_id=(
                            f"{CELL_PREFIX}{asset.lower()}_{side}_"
                            f"{pmin}_{pmax}_t{int(tlo)}_{int(thi)}"
                        ),
                        asset=asset,
                        side=side,
                        price_min_cents=pmin,
                        price_max_cents=pmax,
                        tte_min_seconds=tlo,
                        tte_max_seconds=thi,
                        min_net_ev_cents=provisional_min_ev_cents(asset, side),
                    ))
    return tuple(cells)


PROVISIONAL_CELLS: Tuple[ProvisionalCell, ...] = _build_cells()
_CBP_BY_ID: Dict[str, ProvisionalCell] = {c.cell_id: c for c in PROVISIONAL_CELLS}
assert len(_CBP_BY_ID) == len(PROVISIONAL_CELLS), "provisional cell ids must be unique"

CELLS_BY_ASSET: Dict[str, Tuple[str, ...]] = {
    a: tuple(c.cell_id for c in PROVISIONAL_CELLS if c.asset == a)
    for a in ALL_ASSETS
}


def provisional_cell_for_id(cell_id: Optional[str]) -> Optional[ProvisionalCell]:
    return _CBP_BY_ID.get(cell_id) if cell_id else None


def provisional_mid_band_no_relief_cents(cell: ProvisionalCell) -> float:
    """NO-side mid-band (50-89c) threshold relief.

    ``MERID_CBP_MID_BAND_RELIEF_NO_CENTS`` (default 0) subtracts this many
    cents from the cell's min net EV.  Mirrors the formula path's
    ``MERID_EDGE_MID_BAND_RELIEF_CENTS`` — the 50-89c held-price cohort was
    the only counterfactually profitable near-miss band in the 2026-10-02
    audit; <35c tails stay untouched.  Never applied to YES.
    """
    if cell.side != "no":
        return 0.0
    if not (cell.price_min_cents >= 50 and cell.price_max_cents <= 90):
        return 0.0
    return max(0.0, _env_float("MERID_CBP_MID_BAND_RELIEF_NO_CENTS", 0.0))


def provisional_mid_band_min_effective_ev_cents() -> float:
    """Lower bound that mid-band relief may leave behind.

    The relief was designed when the blunt 30-80c dead zone made the
    affected cells unreachable.  With that dead zone disabled, a 1c relief
    on the current 1c NO floor silently zeroed the residual-margin gate and
    admitted +0.15c coin-flip entries.  Relief may shave a larger cell floor,
    but it may not erase the positive margin unless the operator explicitly
    lowers this bound.
    """
    return max(
        0.0,
        _env_float("MERID_CBP_MID_BAND_MIN_EFFECTIVE_EV_CENTS", 1.0),
    )


def cell_min_ev_cents(cell: ProvisionalCell) -> float:
    """The cell's live min net EV — env overrides apply even post-import."""
    relief = provisional_mid_band_no_relief_cents(cell)
    floor = provisional_min_ev_floor_cents()
    base = provisional_min_ev_cents(cell.asset, cell.side)
    if relief > 0.0 and base > 0.0:
        floor = max(
            floor,
            min(base, provisional_mid_band_min_effective_ev_cents()),
        )
    return max(floor, base - relief)


def price_band_label(cell: ProvisionalCell) -> str:
    return f"{cell.price_min_cents}-{cell.price_max_cents}"


def tte_band_label(cell: ProvisionalCell) -> str:
    return f"{int(cell.tte_min_seconds)}-{int(cell.tte_max_seconds)}"


def _tte_in_band(tte: float, lo: float, hi: float, first: bool) -> bool:
    # [120,300] then (300,600]: the shared boundary belongs to the lower band.
    return (lo <= tte <= hi) if first else (lo < tte <= hi)


def resolve_provisional_cell(
    asset: str,
    side: str,
    price_cents: Optional[float],
    tte_seconds: Optional[float],
) -> Optional[ProvisionalCell]:
    """Return the provisional cell covering (asset, side, price, tte), or None.

    None means "outside the provisional domain" — the caller falls back to the
    formula path.  Never returns a cell outside the configured domain, even if
    env overrides are inconsistent.
    """
    if not provisional_enabled():
        return None
    if price_cents is None or tte_seconds is None:
        return None
    asset_u, side_l = str(asset).upper(), str(side).lower()
    if asset_u not in ALL_ASSETS or side_l not in ALL_SIDES:
        return None
    px, tte = float(price_cents), float(tte_seconds)
    if not (domain_price_min_cents() <= px < domain_price_max_cents()):
        return None
    if not (domain_tte_min_seconds() <= tte <= domain_tte_max_seconds()):
        return None
    for cell in PROVISIONAL_CELLS:
        if cell.asset != asset_u or cell.side != side_l:
            continue
        if not (cell.price_min_cents <= px < cell.price_max_cents):
            continue
        first_band = cell.tte_min_seconds == _TTE_BANDS[0][0]
        if not _tte_in_band(tte, cell.tte_min_seconds, cell.tte_max_seconds, first_band):
            continue
        return cell
    return None


def explain_provisional_miss(
    asset: str,
    side: str,
    price_cents: Optional[float],
    tte_seconds: Optional[float],
) -> Optional[str]:
    """Why no provisional cell covered this point — for heartbeat/telemetry."""
    if not provisional_enabled():
        return "provisional_lane_disabled"
    asset_u, side_l = str(asset).upper(), str(side).lower()
    if asset_u not in ALL_ASSETS:
        return "provisional_asset_not_in_universe"
    if price_cents is None:
        return "provisional_price_unknown"
    if tte_seconds is None:
        return "provisional_tte_unknown"
    if resolve_provisional_cell(asset_u, side_l, price_cents, tte_seconds) is not None:
        return None
    px, tte = float(price_cents), float(tte_seconds)
    if px < domain_price_min_cents():
        return "provisional_price_below_min"
    if px >= domain_price_max_cents():
        return "provisional_price_above_max"
    if tte < domain_tte_min_seconds():
        return "provisional_tte_below_min"
    if tte > domain_tte_max_seconds():
        return "provisional_tte_above_max"
    return "provisional_cell_gap"


# ---------------------------------------------------------------------------
# Version stamps + evidence store
# ---------------------------------------------------------------------------

def current_build_sha() -> str:
    v = os.environ.get("MERID_BUILD_SHA", "").strip()
    if v:
        return v
    try:
        from merid.config.live_config import get_resolved_live_config
        resolved = get_resolved_live_config(allow_unresolved=True)
        sha = getattr(resolved, "build_sha", "") if getattr(resolved, "resolved", False) else ""
        if sha:
            return str(sha)
    except Exception:
        pass
    return "unknown"


def current_model_version(indicators: Optional[Dict[str, Any]] = None) -> str:
    if indicators:
        mv = indicators.get("settlement_model_version") or indicators.get("model_version")
        if mv:
            return str(mv)
    v = os.environ.get("MERID_MODEL_VERSION", "").strip()
    return v or "bachelier_twap"


_CALIB_VERSION_CACHE: Dict[str, Optional[str]] = {"v": None}


def current_calibration_version() -> str:
    """Content hash of the live tail-calibration artifact (12 hex chars),
    ``MERID_CALIBRATION_VERSION`` override, or ``"none"`` when no calibrator."""
    v = os.environ.get("MERID_CALIBRATION_VERSION", "").strip()
    if v:
        return v
    if _CALIB_VERSION_CACHE["v"] is not None:
        return _CALIB_VERSION_CACHE["v"] or "none"
    digest: Optional[str] = None
    try:
        # 2026-12-30: hash the EFFECTIVE artifact (validated runtime overlay
        # when present, else the committed baseline) so the provenance chain
        # records what actually prices contracts, not the static floor.
        # Overlay digests carry an ``ov-`` prefix so provenance readers can
        # distinguish overlay-priced decisions from baseline-priced ones.
        source = "baseline"
        if os.environ.get("MERID_TAIL_CALIBRATION_PATH"):
            path = os.environ["MERID_TAIL_CALIBRATION_PATH"]
        else:
            from merid.risk.probability.tail_calibration_overlay import effective_artifact

            eff_path, _mtime, source = effective_artifact()
            path = str(eff_path)
        if os.path.exists(path):
            with open(path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()[:12]
            if source == "overlay" and digest:
                digest = "ov-" + digest
    except Exception:
        digest = None
    _CALIB_VERSION_CACHE["v"] = digest
    return digest or "none"


def reset_calibration_version_cache() -> None:
    _CALIB_VERSION_CACHE["v"] = None


def evidence_dir(
    build_sha: Optional[str] = None,
    model_version: Optional[str] = None,
) -> str:
    base = os.environ.get(
        "MERID_PROVISIONAL_EVIDENCE_DIR", "data/evidence/current_build"
    )
    return os.path.join(
        base,
        build_sha or current_build_sha(),
        model_version or current_model_version(),
    )


def record_cb_evidence(
    record_kind: str,
    *,
    build_sha: Optional[str] = None,
    model_version: Optional[str] = None,
    calibration_version: Optional[str] = None,
    evidence_generation: Optional[Any] = None,
    indicators: Optional[Dict[str, Any]] = None,
    **fields: Any,
) -> None:
    """Append one versioned record to the current-build evidence store.

    Layout: ``data/evidence/current_build/<build_sha>/<model_version>/
    resolutions.jsonl``.  Records carry the full provenance chain
    (build/model/calibration/policy versions + admission lane) so they are
    never merged with pre-change legacy evidence by mistake.
    """
    try:
        b = build_sha or current_build_sha()
        m = model_version or current_model_version(indicators)
        rec: Dict[str, Any] = {
            "event": "current_build_evidence",
            "record_kind": record_kind,
            "admission_lane": LANE_NAME,
            "policy_version": POLICY_VERSION,
            "build_sha": b,
            "model_version": m,
            "calibration_version": calibration_version
            or current_calibration_version(),
            "evidence_generation": evidence_generation,
            "ts": time.time(),
            "ts_utc": datetime.now(timezone.utc).isoformat(),
        }
        rec.update(fields)
        path = os.path.join(evidence_dir(b, m), "resolutions.jsonl")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")
    except Exception as exc:
        logger.debug("[CBP] evidence record failed: %s", exc)


# ---------------------------------------------------------------------------
# Lane state file: caps, per-cell state machine, outcomes, funnel counters
# ---------------------------------------------------------------------------
# ``data/current_build_provisional_lane.json`` mirrors the threshold-cell lane
# state: daily-scoped counters plus durable per-cell state so suspension
# survives restarts.

CELL_STATE_PROVISIONAL = "PROVISIONAL"
CELL_STATE_OBSERVATION = "OBSERVATION"
CELL_STATE_SUSPENDED = "SUSPENDED"
CELL_STATE_PROBATION = "PROBATION"
CELL_STATE_PROMOTED = "PROMOTED"
CELL_STATES = (
    CELL_STATE_PROVISIONAL,
    CELL_STATE_OBSERVATION,
    CELL_STATE_SUSPENDED,
    CELL_STATE_PROBATION,
    CELL_STATE_PROMOTED,
)

# ---------------------------------------------------------------------------
# Suspension classes (2026-10-09 evidence-policy audit)
# ---------------------------------------------------------------------------
# A SUSPENDED record now carries ``suspension_class`` so recovery criteria can
# differ by cause instead of treating every stop as an economic verdict:
#
#   economic   - realized-PnL evidence says the cohort loses money
#                (first_trade_pnl, rolling mean net PnL).  Recovery needs
#                fresh bounded probes, gated by a longer minimum age.
#   execution  - the route/order path degraded (consecutive router rejects,
#                reject-rate, post-only-as-taker breach, adverse markouts,
#                nonpositive fill-time EV from a stale decision).  No realized
#                PnL may exist at all — the cell may never have traded.
#   integrity  - structural contract violation (side/price mapping,
#                integrity failures).  No automatic recovery — operator reset.
#
# Records written before this field existed are classified from their reason
# string on load (``_classify_suspension_reason``).
SUSPENSION_CLASS_ECONOMIC = "economic"
SUSPENSION_CLASS_EXECUTION = "execution"
SUSPENSION_CLASS_INTEGRITY = "integrity"
# 2026-10-09 subtypes (replaces the single "execution" bucket): a repaired
# router failure, a post-only contract breach, and an adverse markout are
# different evidence with different recovery requirements.
SUSPENSION_CLASS_MECHANICAL = "mechanical"
SUSPENSION_CLASS_CONTRACT = "contract_violation"
SUSPENSION_CLASS_EXEC_QUALITY = "execution_quality"
# Backward-compat alias: records stamped "execution" are re-classified from
# their reason on load (see _load_state backfill).
SUSPENSION_CLASS_EXECUTION = "execution"

_SUSP_CLASSES = frozenset({
    SUSPENSION_CLASS_MECHANICAL, SUSPENSION_CLASS_CONTRACT,
    SUSPENSION_CLASS_EXEC_QUALITY, SUSPENSION_CLASS_ECONOMIC,
    SUSPENSION_CLASS_INTEGRITY, SUSPENSION_CLASS_EXECUTION,
})

# Ordered token map.  Router-reject is checked FIRST because live reasons
# embed "(post-only cross/stale revalidation)" — that parenthetical is the
# venue message, not a contract breach.  A standalone post_only/became_taker
# reason IS a contract breach.
_REASON_SUBTYPE_RULES = (
    ("router_reject", SUSPENSION_CLASS_MECHANICAL),
    ("consecutive_router", SUSPENSION_CLASS_MECHANICAL),
    ("dispatch", SUSPENSION_CLASS_MECHANICAL),
    ("stale_lock", SUSPENSION_CLASS_MECHANICAL),
    ("order_lock", SUSPENSION_CLASS_MECHANICAL),
    ("invariant_violation", SUSPENSION_CLASS_INTEGRITY),
    ("exec_failures", SUSPENSION_CLASS_INTEGRITY),
    ("accounting", SUSPENSION_CLASS_INTEGRITY),
    ("post_only", SUSPENSION_CLASS_CONTRACT),
    ("post-only", SUSPENSION_CLASS_CONTRACT),
    ("became_taker", SUSPENSION_CLASS_CONTRACT),
    ("mode_violation", SUSPENSION_CLASS_CONTRACT),
    ("markout", SUSPENSION_CLASS_EXEC_QUALITY),
    ("fill_ev_below_floor", SUSPENSION_CLASS_EXEC_QUALITY),
    ("fill_ev_nonpositive", SUSPENSION_CLASS_EXEC_QUALITY),
    ("fill_time_ev", SUSPENSION_CLASS_EXEC_QUALITY),
    ("ev_drop", SUSPENSION_CLASS_EXEC_QUALITY),
    ("mean_net_pnl", SUSPENSION_CLASS_ECONOMIC),
    ("first_trade_pnl", SUSPENSION_CLASS_ECONOMIC),
    ("net_pnl", SUSPENSION_CLASS_ECONOMIC),
)


def _classify_suspension_reason(reason: Optional[str]) -> str:
    """Map a suspension reason to a subtype.  Substring matching over an
    ordered token list so ``probation_strike:<inner>`` resolves by the
    strike cause.  Unknown reasons default to economic — the strictest
    recovery-evidence gate."""
    r = str(reason or "")
    for token, subtype in _REASON_SUBTYPE_RULES:
        if token in r:
            return subtype
    return SUSPENSION_CLASS_ECONOMIC

FUNNEL_STAGES = (
    "matched",
    "blocked_by_price_band",
    "blocked_by_evidence",
    "legacy_evidence_labelled",
    "emitted",
    "allocator_rejected",
    "router_rejected",
    "submitted",
    "filled",
)

# RLock so a multi-field transition (state + class + counters + transition
# record) can hold the lock across _load_state/_save_state atomically.
_state_lock = threading.RLock()
_STATE_CACHE: Optional[Dict[str, Any]] = None
_STATE_CACHE_PATH: Optional[str] = None

_LIFECYCLE_PATH_ENV = "MERID_PROVISIONAL_LIFECYCLE_PATH"


def provisional_daily_max_submissions() -> int:
    return _env_int("MERID_PROVISIONAL_DAILY_MAX_SUBMISSIONS", 20)


def provisional_per_cell_max_submissions() -> int:
    return _env_int("MERID_PROVISIONAL_PER_CELL_MAX_SUBMISSIONS", 5)


def provisional_daily_max_fills_per_cell() -> int:
    return _env_int("MERID_PROVISIONAL_DAILY_MAX_FILLS", 1)


def provisional_daily_max_fills_per_asset() -> int:
    return _env_int("MERID_PROVISIONAL_DAILY_MAX_FILLS_PER_ASSET", 1)


def provisional_daily_max_fills_total() -> int:
    return _env_int("MERID_PROVISIONAL_DAILY_MAX_FILLS_TOTAL", 3)


def provisional_daily_max_fills_side(side: str) -> int:
    """Per-side fill budget.  YES defaults to the stricter measurement cap
    (1/day); NO to the lane total."""
    s = str(side).lower()
    default = 1 if s == "yes" else provisional_daily_max_fills_total()
    return _env_int(f"MERID_PROVISIONAL_DAILY_MAX_FILLS_{s.upper()}", default)


def provisional_max_open_orders_per_cell() -> int:
    return _env_int("MERID_PROVISIONAL_MAX_OPEN_ORDERS", 1)


def provisional_max_open_orders_total() -> int:
    return _env_int("MERID_PROVISIONAL_MAX_OPEN_ORDERS_TOTAL", 1)


def provisional_max_order_lifetime_s() -> int:
    return _env_int("MERID_PROVISIONAL_MAX_ORDER_LIFETIME_S", 45)


def adverse_selection_reserve_enabled() -> bool:
    """Master switch for the measured adverse-selection charge in the EV gate."""
    return _env_flag("MERID_ADV_SEL_RESERVE_ENABLED", True)


def _markout_value(o: Dict[str, Any]) -> Optional[float]:
    """Longest-horizon markout recorded for an outcome (30s > 5s > 1s)."""
    for k in ("markout_30s_cents", "markout_5s_cents", "markout_1s_cents"):
        v = o.get(k)
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fv):
            return fv
    return None


def regime_markout_sample_count(
    asset: str,
    side: str,
    regime_label: Optional[str] = None,
) -> int:
    """Current-build markout samples for (asset, side), optionally regime-tagged.

    Counts markout events (filled or resting) — an unfilled order that never
    got picked off is itself evidence about the lane's toxicity.  Only
    samples from the active policy epoch count.
    """
    try:
        st = _load_state()
    except Exception:
        return 0
    outcomes = st.get("outcomes") or {}
    asset_u, side_l = str(asset).upper(), str(side).lower()
    n = 0
    for c in PROVISIONAL_CELLS:
        if c.asset != asset_u or c.side != side_l:
            continue
        for o in outcomes.get(c.cell_id) or []:
            if o.get("kind") != "markout":
                continue
            if regime_label is not None and o.get("regime") != regime_label:
                continue
            if o.get("policy_epoch") not in (None, _policy_epoch()):
                continue
            if _markout_value(o) is not None:
                n += 1
    return n


def recent_regime_markout_values(
    asset: str,
    side: str,
    regime_label: str,
    limit: int = 3,
    key: str = "markout_5s_cents",
) -> List[float]:
    """Latest ``limit`` recorded markouts for (asset, side, regime) this epoch.

    Returns the raw values in chronological order (oldest -> newest) so the
    caller can apply its own threshold.  Used by the trend-aligned
    high-price YES lane, which refuses entry while any recent 5s markout in
    the same lane+regime is negative.
    """
    try:
        st = _load_state()
    except Exception:
        return []
    outcomes = st.get("outcomes") or {}
    asset_u, side_l = str(asset).upper(), str(side).lower()
    epoch = _policy_epoch()
    rows: List[Tuple[float, float]] = []
    for c in PROVISIONAL_CELLS:
        if c.asset != asset_u or c.side != side_l:
            continue
        for o in outcomes.get(c.cell_id) or []:
            if o.get("regime") != regime_label:
                continue
            if o.get("policy_epoch") not in (None, epoch):
                continue
            v = o.get(key)
            if v is None:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv):
                rows.append((float(o.get("ts") or 0.0), fv))
    rows.sort(key=lambda r: r[0])
    return [v for _, v in rows[-max(1, int(limit)):]]


def _notify_side_catastrophe(cell_id: str, reason: str) -> None:
    """Escalate a structural cell breach to the side-level throttle.

    The graded side state machine keeps a true immediate stop for
    catastrophic evidence (wrong-side mapping, post-only->taker, fill EV
    <= 0, markout_5s <= -5c).  Cell suspension owns the lane; this escalates
    the side so correlated cells do not keep admitting while the breach is
    investigated.
    """
    try:
        parts = str(cell_id).split("_")
        side = parts[2].lower() if len(parts) >= 3 else ""
        asset = parts[1].lower() if len(parts) >= 2 else None
        if side not in ("yes", "no"):
            return
        from merid.prediction import directional_regime as _dr

        _dr.record_side_catastrophe(side, f"{cell_id}:{reason}", asset=asset)
    except Exception:
        pass


def _quantile(vals: List[float], q: float) -> Optional[float]:
    if not vals:
        return None
    xs = sorted(vals)
    pos = (len(xs) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def adverse_selection_reserve_cents(
    asset: str,
    side: str,
    price_cents: Optional[float],
    tte_seconds: Optional[float],
    regime_label: Optional[str] = None,
) -> float:
    """Expected pick-off cost of a post-only fill at (asset, side, price, tte).

    A resting maker order fills exactly when counterparties cross to it — on
    a fast repricing book that correlates with informed flow.  The realized
    cost is measurable directly from per-fill markouts.

    Post-2026-10-01 (``post_drawdown`` epoch): the estimate is the **75th
    percentile of the adverse-cost distribution** ``-markout`` for the
    resolved cell's recent outcomes, widening to the asset+side aggregate
    (and then the regime-stratified aggregate) when the cell has fewer than
    ``MERID_ADV_SEL_MIN_SAMPLES`` marks.  Marks are regime-tagged at fill
    time so a rally-side estimate does not contaminate a selloff lane.

    Floor = ``MERID_ADV_SEL_FLOOR_CENTS`` (default 1.0c — the forensic floor
    per the loss audit), cap = ``MERID_ADV_SEL_CAP_CENTS`` (default 25.0c) so
    one bad window cannot veto a lane without bound; suspension/probation
    rules own the harder shutdown authority.  2026-10-15: the cap was raised
    from 5c — measured per-cell Q75 pickoff costs run 7-18c on the live
    maker-bid book (e.g. xrp_no_50_60_t120 q75=18c, eth_no_40_50 q75=15.5c),
    so a 5c cap systematically undercharged every toxic cell ~3x — and
    raised again 15c -> 25c because a 15c cap still clipped the worst
    measured cell Q75 (18c) while individual markouts run to -39c.  The cap
    remains a bound against unbounded single-window veto, not the charge;
    cells whose measured Q75 exceeds it belong to suspension anyway.
    """
    if not adverse_selection_reserve_enabled():
        return 0.0
    floor = max(0.0, _env_float("MERID_ADV_SEL_FLOOR_CENTS", 1.0))
    cap = max(floor, _env_float("MERID_ADV_SEL_CAP_CENTS", 25.0))
    min_samples = max(1, _env_int("MERID_ADV_SEL_MIN_SAMPLES", 3))
    try:
        st = _load_state()
    except Exception:
        return floor
    outcomes = st.get("outcomes") or {}
    epoch = _policy_epoch()

    def _samples(cell_ids: Iterable[str], regime: Optional[str]) -> List[float]:
        vals: List[float] = []
        for cid in cell_ids:
            for o in outcomes.get(cid) or []:
                if regime is not None and o.get("regime") != regime:
                    continue
                if o.get("policy_epoch") not in (None, epoch):
                    continue
                v = _markout_value(o)
                if v is None:
                    continue
                vals.append(v)
        return vals

    cell = resolve_provisional_cell(asset, side, price_cents, tte_seconds)
    cell_ids = [cell.cell_id] if cell is not None else []
    asset_u, side_l = str(asset).upper(), str(side).lower()
    sibling_ids = [
        c.cell_id
        for c in PROVISIONAL_CELLS
        if c.asset == asset_u and c.side == side_l
    ]

    # Preference order: cell+regime -> cell -> siblings+regime -> siblings.
    # ``sibling_ids`` already contains the resolved cell, so the widen steps
    # only count *other* cells' marks — otherwise a thin cell's own samples
    # would be appended twice and satisfy min_samples without new evidence.
    vals = _samples(cell_ids, regime_label)
    if len(vals) < min_samples and regime_label is not None:
        vals = _samples(cell_ids, None)
    if len(vals) < min_samples:
        vals += _samples([c for c in sibling_ids if c not in cell_ids], regime_label)
    if len(vals) < min_samples and regime_label is not None:
        vals += _samples([c for c in sibling_ids if c not in cell_ids], None)
    if not vals:
        return floor
    # Q75 of the adverse-cost distribution: -markout (positive markouts yield
    # negative cost, which correctly shrinks the reserve in friendly lanes).
    costs = [-v for v in vals]
    evidence = _quantile(costs, 0.75)
    if evidence is None:
        return floor
    return min(cap, max(floor, evidence))


def _suspend_min_fills() -> int:
    return _env_int("MERID_PROVISIONAL_SUSPEND_MIN_FILLS", 3)


def _suspend_mean_pnl() -> float:
    return _env_float("MERID_PROVISIONAL_SUSPEND_MEAN_PNL_C", -1.0)


def _suspend_markout_median() -> float:
    return _env_float("MERID_PROVISIONAL_SUSPEND_MARKOUT_MEDIAN_C", -1.0)


def _suspend_reject_rate() -> float:
    return _env_float("MERID_PROVISIONAL_SUSPEND_REJECT_RATE", 0.40)


def _suspend_reject_min() -> int:
    return _env_int("MERID_PROVISIONAL_SUSPEND_REJECT_MIN", 5)


def _suspend_exec_failures() -> int:
    return _env_int("MERID_PROVISIONAL_SUSPEND_EXEC_FAILURES", 2)


def provisional_state_path() -> str:
    return os.environ.get(
        "MERID_PROVISIONAL_STATE_PATH",
        "data/current_build_provisional_lane.json",
    )


def _utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()


def _default_state(now: float) -> Dict[str, Any]:
    return {
        "date": _utc_day(now),
        "count": 0,
        "submissions": {},
        "submissions_total": {},
        "fills_today": {},
        "fills_today_asset": {},
        "fills_today_side": {},
        "open_orders": {},
        "open_orders_ts": {},
        "router_attempts": {},
        "router_attempts_total": {},
        "router_rejects": {},
        "router_rejects_total": {},
        "router_consecutive_rejects": {},
        "cell_states": {},
        "outcomes": {},
        "decision_cell_map": {},
        "released_reservations": {},
        "review_reported": {},
        "funnel": {s: 0 for s in FUNNEL_STAGES},
        "funnel_by_cell": {},
        "transitions": [],
    }


def _load_state(now: Optional[float] = None, path: Optional[str] = None) -> Dict[str, Any]:
    global _STATE_CACHE, _STATE_CACHE_PATH
    now = time.time() if now is None else float(now)
    p = path or provisional_state_path()
    with _state_lock:
        if _STATE_CACHE is not None and _STATE_CACHE_PATH == p:
            if _STATE_CACHE.get("date") != _utc_day(now):
                _STATE_CACHE["date"] = _utc_day(now)
                _STATE_CACHE["count"] = 0
                _STATE_CACHE["submissions"] = {}
                _STATE_CACHE["fills_today"] = {}
                _STATE_CACHE["fills_today_asset"] = {}
                _STATE_CACHE["fills_today_side"] = {}
                _STATE_CACHE["router_attempts"] = {}
                _STATE_CACHE["router_rejects"] = {}
                _STATE_CACHE["router_consecutive_rejects"] = {}
                _STATE_CACHE["funnel"] = {s: 0 for s in FUNNEL_STAGES}
                _STATE_CACHE["funnel_by_cell"] = {}
                _persist_state_locked(p, _STATE_CACHE)
            _expire_probation_locks(_STATE_CACHE, now)
            return _STATE_CACHE
        rec: Dict[str, Any] = {}
        try:
            with open(p, "r", encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            rec = {}
        # 2026-10-09 backfill: suspension records written before
        # ``suspension_class`` existed are classified from their reason so
        # recovery gating applies to the live suspension set, not only to
        # suspensions recorded after the change.
        for _c_rec in (rec.get("cell_states") or {}).values():
            if (
                isinstance(_c_rec, dict)
                and _c_rec.get("state") == CELL_STATE_SUSPENDED
            ):
                # Backfill (incl. interim "execution" stamps) re-classifies
                # from the reason so subtype gating applies to live records.
                _cls = _c_rec.get("suspension_class")
                if _cls not in _SUSP_CLASSES or _cls == SUSPENSION_CLASS_EXECUTION:
                    _c_rec["suspension_class"] = _classify_suspension_reason(
                        _c_rec.get("reason")
                    )
                # A SUSPENDED record must not carry a stale probation flag.
                if _c_rec.get("on_probation"):
                    _c_rec["on_probation"] = False
        state = _default_state(now)
        for k in (
            "cell_states", "outcomes", "decision_cell_map",
            "open_orders", "open_orders_ts", "released_reservations",
            # Cumulative evidence counters persist across days — daily caps
            # reset, but promotion/review evidence is build-scoped.
            "submissions_total", "router_attempts_total",
            "router_rejects_total", "review_reported",
        ):
            if isinstance(rec.get(k), dict):
                state[k] = rec[k]
        if isinstance(rec.get("transitions"), list):
            state["transitions"] = rec["transitions"][-500:]
        if rec.get("date") == state["date"]:
            for k in (
                "count", "submissions", "fills_today", "fills_today_asset",
                "fills_today_side", "router_attempts", "router_rejects",
                "router_consecutive_rejects",
            ):
                if isinstance(rec.get(k), (int, dict)):
                    state[k] = rec[k]
            if isinstance(rec.get("funnel"), dict):
                for s in FUNNEL_STAGES:
                    state["funnel"][s] = int(rec["funnel"].get(s) or 0)
            if isinstance(rec.get("funnel_by_cell"), dict):
                state["funnel_by_cell"] = rec["funnel_by_cell"]
        _STATE_CACHE = state
        _STATE_CACHE_PATH = p
        _expire_probation_locks(state, now)
        return _STATE_CACHE


def _persist_state_locked(path: str, state: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(state, default=str, separators=(",", ":")))
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("[CBP] state persist failed: %s", exc)


def _save_state(path: Optional[str] = None) -> None:
    with _state_lock:
        if _STATE_CACHE is not None:
            _persist_state_locked(
                path or _STATE_CACHE_PATH or provisional_state_path(), _STATE_CACHE
            )


_SAVE_DEBOUNCE_S = float(os.environ.get("MERID_CBP_SAVE_DEBOUNCE_S", "2.0"))
_save_debounce_timer: Optional[threading.Timer] = None


def _save_state_debounced(path: Optional[str] = None) -> None:
    global _save_debounce_timer
    if _SAVE_DEBOUNCE_S <= 0:
        _save_state(path)
        return
    with _state_lock:
        if _save_debounce_timer is not None:
            _save_debounce_timer.cancel()
        def _fire() -> None:
            global _save_debounce_timer
            _save_debounce_timer = None
            _save_state(path)
        _save_debounce_timer = threading.Timer(_SAVE_DEBOUNCE_S, _fire)
        _save_debounce_timer.daemon = True
        _save_debounce_timer.start()


def _flush_state(path: Optional[str] = None) -> None:
    global _save_debounce_timer
    with _state_lock:
        if _save_debounce_timer is not None:
            _save_debounce_timer.cancel()
            _save_debounce_timer = None
        _save_state(path)


def reset_provisional_state_cache() -> None:
    """Test helper: drop the in-memory state cache."""
    global _STATE_CACHE, _STATE_CACHE_PATH
    with _state_lock:
        _STATE_CACHE = None
        _STATE_CACHE_PATH = None


def _expire_probation_locks(state: Dict[str, Any], now: float) -> None:
    """Auto-complete strike-free PROBATION episodes past the TTL.

    Mirrors ``threshold_cells._expire_probation_locks``: runs inside
    ``_load_state`` on every state touch so expired probation resolves even
    for cells whose candidates never reach admission.  Completion needs
    clean post-release observations, which need fills — a cell starved by
    upstream gates can never accrue them and would sit on probation
    indefinitely.  Any strike re-suspends first, so only episodes with no
    disqualifying evidence expire; the landing state is OBSERVATION, the
    same as ``probation_passed``.  Journaled as ``probation_timeout``.
    ``<= 0`` TTL disables.
    """
    timeout_s = probation_timeout_s()
    if timeout_s <= 0.0:
        return
    expired: List[Tuple[str, Dict[str, Any], float]] = []
    for cid, rec in (state.get("cell_states") or {}).items():
        if not isinstance(rec, dict):
            continue
        if rec.get("state") != CELL_STATE_PROBATION:
            continue
        start = float(
            rec.get("probation_started_ts") or rec.get("since_ts") or 0.0
        )
        if start <= 0.0:
            continue
        age_s = now - start
        if age_s >= timeout_s:
            expired.append((cid, rec, age_s))
    if not expired:
        return
    journal = state.setdefault("transitions", [])
    for cid, rec, age_s in expired:
        prev_state = rec.get("state")
        prev_reason = rec.get("reason")
        fills = int(rec.get("probation_fills") or 0)
        reason = (
            f"probation_timeout age_s={int(age_s)} "
            f"fills={fills} timeout_s={int(timeout_s)}"
        )
        rec["state"] = CELL_STATE_OBSERVATION
        rec["since_ts"] = now
        rec["reason"] = reason
        rec["on_probation"] = False
        journal.append({
            "cell_id": cid,
            "kind": "probation_timeout",
            "previous_state": prev_state,
            "new_state": CELL_STATE_OBSERVATION,
            "reason": reason,
            "suspension_context_reason": prev_reason,
            "suspension_class": rec.get("suspension_class"),
            "ts": now,
            "policy_version": _policy_epoch(),
            "counters_reset": [],
            "probation_budget": None,
        })
        logger.info(
            "[CBP-PROBATION-TIMEOUT] cell=%s age_s=%d fills=%d -> OBSERVATION",
            cid, int(age_s), fills,
        )
        emit_provisional_lifecycle(
            "probation_timeout",
            provisional_cell_id=cid,
            terminal_state=CELL_STATE_OBSERVATION,
            reason=reason,
        )
    del journal[:-500]
    _save_state()


# ---------------------------------------------------------------------------
# Per-cell state machine
# ---------------------------------------------------------------------------

def get_cell_state(cell_id: str) -> str:
    st = _load_state()
    rec = st.get("cell_states", {}).get(cell_id) or {}
    return str(rec.get("state") or CELL_STATE_PROVISIONAL)


def _transition_cell(
    cell_id: str,
    new_state: str,
    reason: Optional[str],
    extra_fields: Optional[Dict[str, Any]] = None,
    transition_kind: str = "state_transition",
    counters_reset: Optional[list] = None,
) -> None:
    """Single atomic state transition + auditable record.

    Everything (state, class, probation flags, counter resets, the
    ``transitions`` journal entry) is mutated and persisted under one lock —
    a racing evaluation can never observe a half-written transition, and an
    exception before ``_save_state`` leaves the persisted file untouched.
    """
    new_state = new_state.upper()
    if new_state not in CELL_STATES:
        raise ValueError(f"invalid provisional-cell state {new_state!r}")
    with _state_lock:
        st = _load_state()
        rec = st["cell_states"].setdefault(cell_id, {})
        prev_state = rec.get("state")
        prev_reason = rec.get("reason")
        rec["state"] = new_state
        rec["since_ts"] = time.time()
        rec["reason"] = reason
        if extra_fields:
            rec.update(extra_fields)
        if counters_reset:
            for key in counters_reset:
                st.setdefault(key, {})[cell_id] = 0
        journal = st.setdefault("transitions", [])
        journal.append({
            "cell_id": cell_id,
            "kind": transition_kind,
            "previous_state": prev_state,
            "new_state": new_state,
            "reason": reason,
            "suspension_context_reason": prev_reason,
            "suspension_class": rec.get("suspension_class"),
            "ts": rec["since_ts"],
            "policy_version": _policy_epoch(),
            "counters_reset": list(counters_reset or []),
            "probation_budget": {
                "max_submissions_per_day": probation_max_submissions_per_cell(),
                "max_fills_per_episode": probation_max_fills_per_episode(),
                "loss_budget_cents": probation_loss_budget_cents(),
            } if new_state == CELL_STATE_PROBATION else None,
        })
        del journal[:-500]
        _save_state()
    logger.info("[CBP-STATE] cell=%s -> %s reason=%s", cell_id, new_state, reason)
    emit_provisional_lifecycle(
        transition_kind,
        provisional_cell_id=cell_id,
        terminal_state=new_state,
        reason=reason,
    )


def set_cell_state(cell_id: str, state: str, reason: Optional[str] = None) -> None:
    """Explicit state transition; PROMOTED is only reachable through here."""
    _transition_cell(cell_id, state, reason)


def _suspend_cell(
    cell_id: str,
    reason: str,
    suspension_class: Optional[str] = None,
) -> None:
    if get_cell_state(cell_id) == CELL_STATE_SUSPENDED:
        return
    _pre = (_load_state().get("cell_states") or {}).get(cell_id) or {}
    if _pre.get("on_probation") and not str(reason).startswith("probation_"):
        reason = f"probation_strike:{reason}"
    cls = suspension_class or _classify_suspension_reason(reason)
    logger.warning(
        "[CBP-SUSPEND] cell=%s reason=%s class=%s — lane fails closed",
        cell_id, reason, cls,
    )
    fields: Dict[str, Any] = {
        "suspension_class": cls,
        "on_probation": False,
    }
    if _pre.get("on_probation"):
        fields["probation_triggered"] = True
    _transition_cell(
        cell_id, CELL_STATE_SUSPENDED, reason,
        extra_fields=fields, transition_kind="suspension",
    )


# ---------------------------------------------------------------------------
# Probation / recovery (2026-10-09 audit: SUSPENDED was terminal — no path back)
# ---------------------------------------------------------------------------
# SUSPENDED -> PROBATION is class-gated:
#   execution  - transient route/order-path degradation; auto-release after
#                ``recovery_exec_min_suspend_s`` once the environment has had
#                time to change.  The probe *is* the missing evidence.
#   economic   - realized-loss evidence; auto-release only after
#                ``recovery_econ_min_suspend_s`` and the probe requires a
#                *positive*-EV candidate (probation never uses a negative
#                floor), so no probe fires unless the tape offers one.
#   integrity  - never auto-releases; operator ``set_cell_state`` only.
# PROBATION admits at most ``probation_max_submissions``/day at positive EV.
# Strikes are cause-specific: a transient router reject during probation is a
# health pause, not a reset; a contract/integrity breach stops immediately;
# a realized loss consumes the experiment-loss budget.

def _asset_probation_time_multiplier(asset: Optional[str]) -> float:
    """2026-12-04 (probation audit): per-asset time scaling for mechanical/
    execution-health pauses.  Evidence accumulates faster and cleaner on
    liquid efficient assets (BTC/ETH) — a shorter pause re-verifies the same
    route health sooner; XRP/DOGE show the worst adverse selection in every
    fill autopsy, so their health pauses lengthen rather than shorten.
    Asset-agnostic classes (economic/contract/integrity) deliberately do NOT
    scale — economic evidence requirements are statistical, not temporal.
    """
    a = str(asset or "").upper()
    try:
        if a in ("BTC", "ETH"):
            return float(os.environ.get("MERID_CBP_PROB_TIME_MULT_LIQUID", "0.33"))
        if a in ("XRP", "DOGE"):
            return float(os.environ.get("MERID_CBP_PROB_TIME_MULT_THIN", "2.0"))
    except Exception:
        pass
    return 1.0


def probation_min_suspend_s(suspension_class: str, asset: Optional[str] = None) -> float:
    if suspension_class in (
        SUSPENSION_CLASS_MECHANICAL, SUSPENSION_CLASS_EXECUTION,
    ):
        return (_env_float("MERID_CBP_RECOVERY_MECH_MIN_S", 6.0 * 3600.0)
                * _asset_probation_time_multiplier(asset))
    if suspension_class == SUSPENSION_CLASS_EXEC_QUALITY:
        return _env_float("MERID_CBP_RECOVERY_EQ_MIN_S", 24.0 * 3600.0)
    if suspension_class == SUSPENSION_CLASS_ECONOMIC:
        return _env_float("MERID_CBP_RECOVERY_ECON_MIN_S", 24.0 * 3600.0)
    if suspension_class == SUSPENSION_CLASS_CONTRACT:
        # Hard failure until the contract defect is verified fixed.
        if not _env_flag("MERID_EXEC_CONTRACT_FIX_VERIFIED", False):
            return math.inf
        return _env_float("MERID_CBP_RECOVERY_CONTRACT_MIN_S", 24.0 * 3600.0)
    return math.inf  # integrity: no time-based release


def probation_reset_cooldown_s(suspension_class: str) -> float:
    """Cooldown after a probation strike, by the strike's own subtype."""
    if suspension_class == SUSPENSION_CLASS_ECONOMIC:
        return _env_float("MERID_CBP_PROBATION_RESET_COOLDOWN_S", 24.0 * 3600.0)
    if suspension_class == SUSPENSION_CLASS_EXEC_QUALITY:
        return _env_float("MERID_CBP_PROBATION_EQ_COOLDOWN_S", 6.0 * 3600.0)
    if suspension_class == SUSPENSION_CLASS_CONTRACT:
        return _env_float("MERID_CBP_PROBATION_CONTRACT_COOLDOWN_S", 24.0 * 3600.0)
    if suspension_class == SUSPENSION_CLASS_INTEGRITY:
        return math.inf
    # mechanical/transient: a bounded health pause, not a full reset.
    return _env_float("MERID_CBP_PROBATION_MECH_PAUSE_S", 1.0 * 3600.0)


# 2026-12-05 — shadow-evidence graduation (piece 4 of the spec in AGENTS.md).
# The scoring job ``scripts/cbp_shadow_graduation_scoring.py`` mines settled
# counterfactual evaluations per suspended cell and writes
# ``data/cbp_shadow_scores.json``; an economic-class cell whose weighted
# shadow score clears the configured bar may release at the exec-quality
# minimum instead of the (longer) economic minimum — evidence substituting
# for wall-clock, at zero capital risk.  Integrity/contract never waive.
# Disabled by default until shadow-data quality is verified.
_SHADOW_SCORES_PATH = os.path.join("data", "cbp_shadow_scores.json")
_shadow_scores_cache: Dict[str, Any] = {"mtime": 0.0, "rows": {}}


def _shadow_scores() -> Dict[str, Any]:
    """mtime-cached read of the shadow scores file; missing/stale -> empty."""
    try:
        mtime = os.path.getmtime(_SHADOW_SCORES_PATH)
    except OSError:
        return {}
    if mtime != _shadow_scores_cache.get("mtime"):
        try:
            import json as _json
            payload = _json.loads(open(_SHADOW_SCORES_PATH).read())
            _shadow_scores_cache["rows"] = payload.get("cells") or {}
            _shadow_scores_cache["mtime"] = mtime
        except Exception:
            _shadow_scores_cache["rows"] = {}
            _shadow_scores_cache["mtime"] = mtime
    return _shadow_scores_cache.get("rows") or {}


def shadow_graduation_min_suspend_s(cell_id: str, suspension_class: str, default_required: float) -> float:
    """Evidence-accelerated release floor for economic-class suspensions.

    Returns the exec-quality minimum when the cell's weighted shadow score
    clears ``MERID_CBP_SHADOW_GRAD_MIN_SCORE`` (default 1.0 — e.g. two clean
    shadow outcomes at 0.5 weight with no adverse).  Otherwise the caller's
    unmodified floor.  Only the economic class is eligible: mechanical/EQ
    minimums are route-health facts, not statistical claims, and
    integrity/contract never waive.  No-op unless
    ``MERID_CBP_SHADOW_GRADUATION_ENABLED=1``.
    """
    if not _env_flag("MERID_CBP_SHADOW_GRADUATION_ENABLED", False):
        return default_required
    if suspension_class != SUSPENSION_CLASS_ECONOMIC:
        return default_required
    score = float((_shadow_scores().get(cell_id) or {}).get("score") or 0.0)
    min_score = _env_float("MERID_CBP_SHADOW_GRAD_MIN_SCORE", 1.0)
    if score >= min_score:
        eq_floor = _env_float("MERID_CBP_RECOVERY_EQ_MIN_S", 24.0 * 3600.0)
        return min(default_required, eq_floor)
    return default_required


def probation_max_submissions_per_cell() -> int:
    return _env_int("MERID_CBP_PROBATION_MAX_SUBMISSIONS", 1)


def probation_max_fills_per_episode() -> int:
    """Filled-exposure budget per probation episode (distinct from the
    submission budget — an unfilled expiry is not a completed experiment)."""
    return _env_int("MERID_CBP_PROBATION_MAX_FILLS", 1)


def probation_loss_budget_cents() -> float:
    """Realized-loss budget that re-suspends the probation episode."""
    return _env_float("MERID_CBP_PROBATION_LOSS_BUDGET_CENTS", 50.0)


def probation_pass_observations() -> int:
    """Clean observations needed for PROBATION -> OBSERVATION."""
    return _env_int("MERID_CBP_PROBATION_PASS_OBS", 2)


def probation_timeout_s() -> float:
    """Maximum age of a PROBATION episode before strike-free auto-complete.

    Mirrors ``threshold_cells.probation_timeout_s``: probation is bounded
    re-verification, not quarantine — an episode that cannot produce fills
    inside the window can never accrue the clean observations completion
    needs, so the TTL graduates it to OBSERVATION (rolling suspension rules
    and normal lane caps still apply).  Default is two 15m market windows;
    ``<= 0`` restores unbounded probation.
    """
    return _env_float("MERID_CBP_PROBATION_TIMEOUT_S", 2.0 * 900.0)


def _recovery_allowlist() -> Optional[frozenset]:
    """Stage-A gate: when MERID_RECOVERY_ALLOWLIST is set, only the listed
    cell ids may auto-release to probation.  Unset -> all eligible cells."""
    v = os.environ.get("MERID_RECOVERY_ALLOWLIST")
    if v is None:
        return None
    return frozenset(s.strip() for s in v.split(",") if s.strip())


def maybe_recover_cell(
    cell_id: str,
    now: Optional[float] = None,
    trigger_snapshot: Optional[Dict[str, Any]] = None,
) -> bool:
    """SUSPENDED -> PROBATION when the subtype-specific window passed.

    Called lazily on the admission path — a suspended cohort that never
    produces a qualifying candidate never burns a probe.  Integrity
    suspensions never auto-release; contract-violation suspensions release
    only after ``MERID_EXEC_CONTRACT_FIX_VERIFIED=1`` (the defect must be
    demonstrated fixed, not merely aged).  ``MERID_RECOVERY_ALLOWLIST`` (when
    set) restricts auto-release to the reviewed cell ids.
    """
    allow = _recovery_allowlist()
    if allow is not None and cell_id not in allow:
        return False
    now = time.time() if now is None else float(now)
    with _state_lock:
        st = _load_state()
        rec = (st.get("cell_states") or {}).get(cell_id) or {}
        if rec.get("state") != CELL_STATE_SUSPENDED:
            return False
        cls = str(rec.get("suspension_class")
                  or _classify_suspension_reason(rec.get("reason")))
        rec["suspension_class"] = cls
        since = float(rec.get("since_ts") or 0.0)
        age_s = max(0.0, now - since)
        _cell_asset = str(rec.get("asset") or "")
        if not _cell_asset:
            for _tok in str(cell_id).replace(":", "_").split("_"):
                if _tok.upper() in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
                    _cell_asset = _tok.upper()
                    break
        required = (
            probation_reset_cooldown_s(cls)
            if rec.get("probation_triggered")
            else probation_min_suspend_s(cls, asset=_cell_asset)
        )
        # 2026-12-05: shadow-evidence graduation — economic-class suspensions
        # may release at the exec-quality floor when counterfactual evidence
        # accumulated during the suspension shows the edge returned.  Applies
        # only to the initial suspension minimum (not post-probation strikes,
        # where fresh adverse live evidence exists).  No-op unless enabled.
        if not rec.get("probation_triggered"):
            required = shadow_graduation_min_suspend_s(cell_id, cls, required)
        if cls == SUSPENSION_CLASS_INTEGRITY or age_s < required or required == math.inf:
            return False
        if cls == SUSPENSION_CLASS_CONTRACT and not _env_flag(
            "MERID_EXEC_CONTRACT_FIX_VERIFIED", False
        ):
            return False
        original_reason = rec.get("reason")
        rec["probation_count"] = int(rec.get("probation_count") or 0) + 1
        _transition_cell(
            cell_id,
            CELL_STATE_PROBATION,
            f"probation_release class={cls} age_s={int(age_s)}",
            extra_fields={
                "on_probation": True,
                "probation_count": rec["probation_count"],
                "probation_started_ts": now,
                "probation_fills": 0,
                "probation_loss_cents": 0.0,
            },
            transition_kind="probation_release",
            # The armed consecutive-reject counter belongs to the suspension
            # being released — left armed it would re-trip on the next eval.
            counters_reset=["router_consecutive_rejects"],
        )
        journal = st.get("transitions") or []
        if journal:
            journal[-1]["original_suspension_reason"] = original_reason
            journal[-1]["probation_count"] = rec["probation_count"]
            if trigger_snapshot:
                journal[-1]["qualification_snapshot"] = {
                    k: trigger_snapshot.get(k)
                    for k in ("decision_id", "ticker", "price_cents",
                              "net_ev_cents", "tte_seconds")
                }
            _save_state()
    return True


# ---------------------------------------------------------------------------
# Counters / caps
# ---------------------------------------------------------------------------

def provisional_submissions_today(path: Optional[str] = None, now: Optional[float] = None) -> int:
    st = _load_state(now, path)
    return int(st.get("count") or 0)


def provisional_submissions_today_cell(cell_id: str) -> int:
    st = _load_state()
    return int((st.get("submissions") or {}).get(cell_id) or 0)


def provisional_fills_today(cell_id: str) -> int:
    st = _load_state()
    return int((st.get("fills_today") or {}).get(cell_id) or 0)


def provisional_fills_today_asset(asset: str) -> int:
    st = _load_state()
    return int((st.get("fills_today_asset") or {}).get(str(asset).upper()) or 0)


def provisional_fills_today_side(side: str) -> int:
    st = _load_state()
    return int((st.get("fills_today_side") or {}).get(str(side).lower()) or 0)


def provisional_fills_today_total() -> int:
    st = _load_state()
    return sum(int(v or 0) for v in (st.get("fills_today") or {}).values())


def _open_order_stale_s() -> float:
    """Bound after which a persisted open order is presumed dead — the
    lane's resting lifetime (plus reprice) is measured in tens of seconds,
    so anything older than this can no longer be live on the venue.  Covers
    the restart leak: the in-memory fill tracker drops its records on a
    process restart, so ``record_provisional_order_closed`` never fires for
    orders opened before it and the map would block the lane forever."""
    try:
        lifetime = float(provisional_max_order_lifetime_s())
    except Exception:
        lifetime = 45.0
    return max(4.0 * lifetime, 300.0)


def _prune_stale_open_orders(st: Dict[str, Any], now: float) -> bool:
    """Drop open-order ids older than the staleness bound; stamp legacy
    untracked ids as fresh so they self-expire within the bound.  Returns
    True when the state changed."""
    opens = st.get("open_orders") or {}
    ts_map = st.setdefault("open_orders_ts", {})
    changed = False
    bound = _open_order_stale_s()
    for cid, ids in list(opens.items()):
        if not ids:
            continue
        cell_ts = ts_map.setdefault(cid, {})
        keep = []
        for oid in ids:
            ots = cell_ts.get(oid)
            if ots is None:
                cell_ts[oid] = now
                keep.append(oid)
                changed = True
            elif now - float(ots) <= bound:
                keep.append(oid)
            else:
                cell_ts.pop(oid, None)
                changed = True
        if len(keep) != len(ids):
            opens[cid] = keep
            changed = True
    return changed


def provisional_open_orders(cell_id: str) -> int:
    st = _load_state()
    if _prune_stale_open_orders(st, time.time()):
        _save_state()
    return len((st.get("open_orders") or {}).get(cell_id) or [])


def provisional_open_orders_total() -> int:
    st = _load_state()
    if _prune_stale_open_orders(st, time.time()):
        _save_state()
    return sum(len(v) for v in (st.get("open_orders") or {}).values() if v)


def provisional_cell_admission(cell_id: str) -> Tuple[bool, Optional[str]]:
    """(allowed, block_reason) — all lane admission checks in one place.

    Fail-closed: SUSPENDED or an unknown state blocks; PROMOTED keeps the
    same caps until a separate review widens them.  SUSPENDED cells get one
    lazy shot at class-gated recovery (``maybe_recover_cell``) evaluated at
    the moment a fresh candidate arrives.
    """
    if not provisional_enabled():
        return False, "provisional_lane_disabled"
    if provisional_cell_for_id(cell_id) is None:
        return False, "unknown_cell_id"
    state = get_cell_state(cell_id)
    if state == CELL_STATE_SUSPENDED:
        if not maybe_recover_cell(cell_id):
            return False, "cell_suspended"
        state = get_cell_state(cell_id)
    if state not in CELL_STATES:
        return False, f"cell_state_unknown:{state}"
    if state == CELL_STATE_PROBATION:
        # Recovery probes are the scarcest lane capacity: one bounded
        # submission/day, a per-episode fill budget (an unfilled expiry is
        # not a completed experiment), and the daily fills cap unchanged.
        if provisional_submissions_today_cell(
            cell_id
        ) >= probation_max_submissions_per_cell():
            return False, "probation_submission_cap"
        _rec = (_load_state().get("cell_states") or {}).get(cell_id) or {}
        if int(_rec.get("probation_fills") or 0) >= probation_max_fills_per_episode():
            return False, "probation_fills_cap"
    if provisional_fills_today(cell_id) >= provisional_daily_max_fills_per_cell():
        return False, "cell_fills_cap_exhausted"
    if provisional_fills_today_total() >= provisional_daily_max_fills_total():
        return False, "lane_fills_total_cap_exhausted"
    cell = provisional_cell_for_id(cell_id)
    if cell is not None:
        if provisional_fills_today_asset(cell.asset) >= provisional_daily_max_fills_per_asset():
            return False, "asset_fills_cap_exhausted"
        if provisional_fills_today_side(cell.side) >= provisional_daily_max_fills_side(cell.side):
            return False, "side_fills_cap_exhausted"
    if provisional_open_orders(cell_id) >= provisional_max_open_orders_per_cell():
        return False, "cell_open_order_exists"
    if provisional_open_orders_total() >= provisional_max_open_orders_total():
        return False, "lane_open_order_exists"
    if provisional_submissions_today_cell(cell_id) >= provisional_per_cell_max_submissions():
        return False, "cell_submissions_cap_exhausted"
    if provisional_submissions_today() >= provisional_daily_max_submissions():
        return False, "cap_exhausted"
    return True, None


def provisional_admission_allowed(
    cell_id: Optional[str],
    evidence_code: Optional[str],
    matching_hard_block: bool,
    net_ev_cents: Optional[float],
    effective_required_edge_cents: Optional[float],
) -> Tuple[bool, Optional[str]]:
    """Provisional-lane admission over ANY legacy evidence verdict.

    Legacy evidence (including hard verdicts like MATCHING_TOXIC_CELL /
    matching_hard_block) is a *label and reserve input*, never a block by
    itself, for a current-build candidate inside the provisional domain whose
    current executable net EV clears the cell threshold while the lane has
    capacity.  Returns ``(allowed, reason)``; ``reason`` is None both when
    allowed and when the candidate simply has no provisional cell.
    """
    if not cell_id:
        return False, None
    cell = provisional_cell_for_id(cell_id)
    if cell is None:
        return False, "unknown_cell_id"
    if not provisional_enabled():
        return False, "provisional_lane_disabled"
    if not provisional_evidence_override_enabled():
        return False, "legacy_override_disabled"
    if net_ev_cents is None or effective_required_edge_cents is None:
        return False, "missing_ev_or_threshold"
    if float(net_ev_cents) < float(effective_required_edge_cents):
        return False, "ev_below_provisional_threshold"
    state = get_cell_state(cell_id)
    if state not in (
        CELL_STATE_PROVISIONAL,
        CELL_STATE_OBSERVATION,
        CELL_STATE_PROBATION,
    ):
        return False, f"cell_state_{state.lower()}"
    if state == CELL_STATE_PROBATION:
        # A probation probe must clear a *positive* economic bar — negative
        # floors never authorize recovery evidence, and probation never
        # widens the economic standard it is testing.
        if float(net_ev_cents) < max(
            0.0, float(effective_required_edge_cents)
        ):
            return False, "probation_requires_positive_ev"
    allowed, block = provisional_cell_admission(cell_id)
    if not allowed:
        return False, block
    return True, None


# ---------------------------------------------------------------------------
# Recording: submissions, orders, fills, markouts, settlements, violations
# ---------------------------------------------------------------------------

def record_provisional_submission(
    path: Optional[str] = None,
    now: Optional[float] = None,
    cell_id: Optional[str] = None,
    decision_id: Optional[str] = None,
) -> int:
    """Increment today's lane submission counters; returns global count."""
    st = _load_state(now, path)
    st["count"] = int(st.get("count") or 0) + 1
    if cell_id:
        subs = st.setdefault("submissions", {})
        subs[cell_id] = int(subs.get(cell_id) or 0) + 1
        subs_t = st.setdefault("submissions_total", {})
        subs_t[cell_id] = int(subs_t.get(cell_id) or 0) + 1
        if decision_id:
            st.setdefault("decision_cell_map", {})[decision_id] = cell_id
            _cap_decision_cell_map(st)
    _save_state(path)
    _maybe_emit_promotion_review(cell_id, st=st)
    return int(st["count"])


def _cap_decision_cell_map(st: Dict[str, Any], limit: int = 500) -> None:
    """Bound the persisted decision->cell map — 15m markets settle within
    the hour, so entries beyond the most recent few hundred can never be
    needed by a settlement/exit join and only bloat the state file."""
    m = st.get("decision_cell_map") or {}
    over = len(m) - limit
    if over > 0:
        for k in list(m.keys())[:over]:
            m.pop(k, None)


def bind_decision_provisional(decision_id: str, cell_id: str) -> None:
    """Persist decision_id -> provisional cell so settlement/exits attribute PnL."""
    if not decision_id or not cell_id:
        return
    st = _load_state()
    st.setdefault("decision_cell_map", {})[decision_id] = cell_id
    _cap_decision_cell_map(st)
    _save_state()


def provisional_cell_for_decision(decision_id: str) -> Optional[str]:
    st = _load_state()
    return (st.get("decision_cell_map") or {}).get(decision_id)


def record_provisional_order_open(cell_id: str, order_id: Optional[str]) -> None:
    if not cell_id or not order_id:
        return
    st = _load_state()
    now = time.time()
    _prune_stale_open_orders(st, now)
    opens = st.setdefault("open_orders", {}).setdefault(cell_id, [])
    if order_id not in opens:
        opens.append(order_id)
    st.setdefault("open_orders_ts", {}).setdefault(cell_id, {})[order_id] = now
    # An accepted order breaks any consecutive router-reject run.
    st.setdefault("router_consecutive_rejects", {})[cell_id] = 0
    _save_state()


def record_provisional_order_closed(cell_id: str, order_id: Optional[str]) -> None:
    if not cell_id or not order_id:
        return
    st = _load_state()
    opens = st.setdefault("open_orders", {}).setdefault(cell_id, [])
    changed = False
    if order_id in opens:
        opens.remove(order_id)
        changed = True
    if (st.get("open_orders_ts") or {}).get(cell_id, {}).pop(order_id, None) is not None:
        changed = True
    if changed:
        _save_state()


def record_provisional_router_attempt(cell_id: str) -> None:
    st = _load_state()
    att = st.setdefault("router_attempts", {})
    att[cell_id] = int(att.get(cell_id) or 0) + 1
    att_t = st.setdefault("router_attempts_total", {})
    att_t[cell_id] = int(att_t.get(cell_id) or 0) + 1
    _save_state()


def record_provisional_router_reject(cell_id: str) -> None:
    """Post-only cross/reprice/venue reject; feeds the reject-rate rule and
    the consecutive-reject emergency rule (two in a row -> suspend)."""
    if not cell_id:
        return
    st = _load_state()
    rej = st.setdefault("router_rejects", {})
    rej[cell_id] = int(rej.get(cell_id) or 0) + 1
    rej_t = st.setdefault("router_rejects_total", {})
    rej_t[cell_id] = int(rej_t.get(cell_id) or 0) + 1
    consec = st.setdefault("router_consecutive_rejects", {})
    consec[cell_id] = int(consec.get(cell_id) or 0) + 1
    _on_probation = bool(
        (st.get("cell_states") or {}).get(cell_id, {}).get("on_probation")
    )
    _save_state()
    bump_provisional_funnel("router_rejected", cell_id)
    if _on_probation:
        # A transient router reject during probation is a mechanical health
        # pause (short cooldown), not an economic strike — the probe burned
        # its measured-retry allowance but the signal evidence stands.
        _suspend_cell(
            cell_id,
            "probation_router_reject: transient strike during probation",
            suspension_class=SUSPENSION_CLASS_MECHANICAL,
        )
        return
    _evaluate_suspension(cell_id)


def release_provisional_submission_reservation(
    cell_id: str,
    *,
    intent_id: Optional[str] = None,
    decision_id: Optional[str] = None,
) -> bool:
    """Release the submission slot a provisional candidate reserved at
    emission — a pre-wire drop must not burn scarce lane capacity."""
    if not cell_id:
        return False
    key = intent_id or decision_id
    if not key:
        return False
    st = _load_state()
    released = st.setdefault("released_reservations", {})
    if key in released:
        return False
    released[key] = {"cell_id": cell_id, "ts": time.time()}
    subs = st.setdefault("submissions", {})
    if int(subs.get(cell_id) or 0) > 0:
        subs[cell_id] = int(subs.get(cell_id) or 0) - 1
    subs_t = st.setdefault("submissions_total", {})
    if int(subs_t.get(cell_id) or 0) > 0:
        subs_t[cell_id] = int(subs_t.get(cell_id) or 0) - 1
    if int(st.get("count") or 0) > 0:
        st["count"] = int(st.get("count") or 0) - 1
    _save_state()
    return True


# 2026-10-02: pre-wire rejection codes that are *revalidation* outcomes, not
# lane-quality failures (edge moved / data stale between decision and wire).
# They release the reservation and complete lifecycle accounting but do not
# count toward the consecutive-reject suspension.  Mirrors
# threshold_cells._CELL_PRE_WIRE_REJECT_NO_SUSPEND_PREFIXES.
_PROV_PRE_WIRE_REJECT_NO_SUSPEND_PREFIXES = frozenset({
    "FILL_ADJUSTED_EDGE_BELOW_THRESHOLD",
    "STALE_DECISION",
    "BOOK_STALE",
    "STALE_BOOK",
})


def record_provisional_pre_wire_reject(
    cell_id: str,
    *,
    decision_id: Optional[str] = None,
    intent_id: Optional[str] = None,
    rejection_code: str = "pre_wire_reject",
    stage: str = "pre_wire",
    asset: Optional[str] = None,
    ticker: Optional[str] = None,
) -> None:
    """Terminal accounting for a provisional intent rejected before the wire:
    release the submission reservation AND count toward the reject rule."""
    if not cell_id:
        return
    released = release_provisional_submission_reservation(
        cell_id, intent_id=intent_id, decision_id=decision_id
    )
    code = str(rejection_code or "pre_wire_reject")
    _code_head = code.split(":", 1)[0].upper()
    _no_suspend = any(
        _code_head.startswith(prefix)
        for prefix in _PROV_PRE_WIRE_REJECT_NO_SUSPEND_PREFIXES
    )
    if not _no_suspend:
        record_provisional_router_reject(cell_id)
    else:
        bump_provisional_funnel("router_rejected", cell_id)
    _base = {
        "provisional_cell_id": cell_id,
        "asset": asset,
        "ticker": ticker,
        "decision_id": decision_id,
        "intent_id": intent_id,
        "rejection_code": code.split(":", 1)[0].upper(),
        "rejection_detail": code[:200],
        "exec_stage": stage,
    }
    emit_provisional_lifecycle(
        "router_rejected", submitted=False, terminal_state="router_rejected",
        reservation_released=released, **_base,
    )
    emit_provisional_lifecycle(
        "submission_reservation_released", released=released, **_base,
    )
    emit_provisional_lifecycle("lane_state_updated", **_base)


def record_provisional_exec_failure(cell_id: str, reason: str) -> None:
    """Integrity/execution failure.  > _suspend_exec_failures -> SUSPENDED."""
    if not cell_id:
        return
    st = _load_state()
    outs = st.setdefault("outcomes", {}).setdefault(cell_id, [])
    outs.append({
        "ts": time.time(),
        "kind": "exec_failure",
        "reason": str(reason)[:120],
    })
    _save_state()
    _evaluate_suspension(cell_id)


def record_provisional_fill(
    cell_id: str,
    *,
    decision_id: Optional[str] = None,
    markout_5s_cents: Optional[float] = None,
    fill_ev_cents: Optional[float] = None,
    candidate_ev_cents: Optional[float] = None,
    fill_price_cents: Optional[float] = None,
    limit_price_cents: Optional[float] = None,
    action: Optional[str] = None,
) -> None:
    """Record a live fill for the cell; drives fills/day caps + suspension.

    A fill priced *through* the limit for a buy (or below it for a sell) means
    the post-only order behaved as a taker — a lane-contract breach recorded
    as an immediate-suspension outcome.
    """
    if not cell_id:
        return
    st = _load_state()
    fills = st.setdefault("fills_today", {})
    fills[cell_id] = int(fills.get(cell_id) or 0) + 1
    cell = provisional_cell_for_id(cell_id)
    if cell is not None:
        fa = st.setdefault("fills_today_asset", {})
        fa[cell.asset] = int(fa.get(cell.asset) or 0) + 1
        fs = st.setdefault("fills_today_side", {})
        fs[cell.side] = int(fs.get(cell.side) or 0) + 1
    outs = st.setdefault("outcomes", {}).setdefault(cell_id, [])
    # Absorb standalone markout rows that emitted for this decision before
    # the fill was detected — the markout loop is submit-relative and often
    # fires while the order still looks unfilled at poll time.  Without the
    # merge the first-fill immediate rules read a null markout_5s_cents and
    # the standalone rows double-count in the rolling window.
    fill_row = {
        "ts": time.time(),
        "kind": "fill",
        "decision_id": decision_id,
        "markout_5s_cents": markout_5s_cents,
        "fill_ev_cents": fill_ev_cents,
        "candidate_ev_cents": candidate_ev_cents,
        "fill_price_cents": fill_price_cents,
        "limit_price_cents": limit_price_cents,
    }
    if decision_id:
        rest = []
        for o in outs:
            if o.get("decision_id") == decision_id and o.get("kind") == "markout":
                for k, v in o.items():
                    if k.startswith("markout_") and v is not None and fill_row.get(k) is None:
                        fill_row[k] = float(v)
            else:
                rest.append(o)
        if len(rest) != len(outs):
            outs[:] = rest
    outs.append(fill_row)
    del outs[:-25]
    # Post-only->taker breach: a resting buy can only fill at/below its
    # limit; a resting sell only at/above.  Anything else means the order
    # crossed the spread — a contract breach, not performance.
    if fill_price_cents is not None and limit_price_cents is not None:
        _act = str(action or "buy").lower()
        _breach = (
            float(fill_price_cents) > float(limit_price_cents)
            if _act == "buy"
            else float(fill_price_cents) < float(limit_price_cents)
        )
    else:
        _breach = False
    if _breach:
        outs.append({
            "ts": time.time(),
            "kind": "post_only_breach",
            "decision_id": decision_id,
            "fill_price_cents": fill_price_cents,
            "limit_price_cents": limit_price_cents,
        })
        del outs[:-25]
    if decision_id:
        st.setdefault("decision_cell_map", {})[decision_id] = cell_id
        _cap_decision_cell_map(st)
    # Probation exposure budget: track fills during the episode so the
    # submission cap is not the only bound — a fill is committed exposure.
    _prec = (st.get("cell_states") or {}).get(cell_id) or {}
    if _prec.get("on_probation") and _prec.get("state") == CELL_STATE_PROBATION:
        _prec["probation_fills"] = int(_prec.get("probation_fills") or 0) + 1
    _save_state()
    bump_provisional_funnel("filled", cell_id)
    if get_cell_state(cell_id) == CELL_STATE_PROVISIONAL:
        set_cell_state(cell_id, CELL_STATE_OBSERVATION, "first_fill")
    _evaluate_suspension(cell_id)
    _maybe_emit_promotion_review(cell_id, st=st)


def _policy_epoch() -> str:
    """Active policy epoch stamped on every new outcome/evidence row."""
    return os.environ.get("MERID_POLICY_EPOCH", "post_drawdown_2026-10-01")


def record_provisional_markout(
    cell_id: str,
    decision_id: Optional[str],
    horizon_s: int,
    markout_cents: float,
    regime: Optional[str] = None,
    policy_epoch: Optional[str] = None,
) -> None:
    """Attach a post-fill markout to the cell's rolling outcome window and
    re-evaluate suspension (persistent negative 5s markouts are the primary
    adverse-selection signal for a passive lane)."""
    if not cell_id:
        return
    st = _load_state()
    outs = st.setdefault("outcomes", {}).setdefault(cell_id, [])
    key = f"markout_{horizon_s}s_cents"
    for o in reversed(outs):
        if o.get("decision_id") == decision_id and o.get("kind") in ("fill", "settled"):
            o[key] = float(markout_cents)
            if regime is not None:
                o["regime"] = regime
            if policy_epoch is not None:
                o["policy_epoch"] = policy_epoch
            break
    else:
        row = {
            "ts": time.time(),
            "kind": "markout",
            "decision_id": decision_id,
            key: float(markout_cents),
            "regime": regime,
            "policy_epoch": policy_epoch or _policy_epoch(),
        }
        outs.append(row)
        del outs[:-25]
    _save_state()
    # 30s arrival is when the first-fill markout rule can finally fire — a
    # 5s-only evaluation predates the persistence evidence the rule needs.
    if horizon_s in (5, 30):
        _evaluate_suspension(cell_id)
    _maybe_complete_probation(cell_id)


def record_provisional_settlement(
    decision_id: str,
    net_pnl_cents: float,
    cell_id: Optional[str] = None,
    regime: Optional[str] = None,
    policy_epoch: Optional[str] = None,
) -> None:
    """Attach realized net PnL (exit or settlement join) to a cell's window."""
    cell_id = cell_id or provisional_cell_for_decision(decision_id)
    if not cell_id:
        return
    st = _load_state()
    outs = st.setdefault("outcomes", {}).setdefault(cell_id, [])
    _pnl_delta = float(net_pnl_cents)
    for o in reversed(outs):
        # Idempotent: match fill OR already-settled rows for this decision so a
        # second attribution (exit path + settlement join) updates in place
        # instead of appending a duplicate settled outcome.  The probation
        # loss budget accumulates only the DELTA so a repeat call is inert.
        if o.get("decision_id") == decision_id and o.get("kind") in ("fill", "settled"):
            _pnl_delta = float(net_pnl_cents) - float(o.get("net_pnl_cents") or 0.0)
            o["net_pnl_cents"] = float(net_pnl_cents)
            o["kind"] = "settled"
            if regime is not None:
                o["regime"] = regime
            o["policy_epoch"] = policy_epoch or _policy_epoch()
            break
    else:
        outs.append({
            "ts": time.time(),
            "kind": "settled",
            "decision_id": decision_id,
            "net_pnl_cents": float(net_pnl_cents),
            "regime": regime,
            "policy_epoch": policy_epoch or _policy_epoch(),
        })
        del outs[:-25]
    # Probation loss budget: realized losses during the episode accumulate
    # against a hard bound; exceeding it re-suspends as economic regardless
    # of the rolling-window rules.
    _prec = (st.get("cell_states") or {}).get(cell_id) or {}
    _breach_budget = False
    if _prec.get("on_probation") and _prec.get("state") == CELL_STATE_PROBATION:
        _prec["probation_loss_cents"] = float(
            _prec.get("probation_loss_cents") or 0.0
        ) + _pnl_delta
        if _prec["probation_loss_cents"] <= -abs(probation_loss_budget_cents()):
            _breach_budget = True
    _save_state()
    if _breach_budget:
        _suspend_cell(
            cell_id,
            "probation_loss_budget_exceeded="
            f"{_prec['probation_loss_cents']:+.2f}c",
            suspension_class=SUSPENSION_CLASS_ECONOMIC,
        )
        return
    _evaluate_suspension(cell_id)
    _maybe_complete_probation(cell_id)
    _maybe_emit_promotion_review(cell_id, st=st)


def record_provisional_invariant_violation(cell_id: Optional[str], reason: str) -> None:
    """Immediate suspension: a filled provisional order violated a
    price/side mapping invariant — structural corruption, not performance."""
    if not cell_id:
        return
    logger.warning(
        "[CBP-SUSPEND] cell=%s invariant_violation=%s", cell_id, reason,
    )
    _suspend_cell(cell_id, f"invariant_violation:{str(reason)[:120]}")
    _notify_side_catastrophe(cell_id, f"invariant_violation:{str(reason)[:100]}")
    emit_provisional_lifecycle(
        "suspended",
        provisional_cell_id=cell_id,
        terminal_state="SUSPENDED",
        reason=f"invariant_violation:{str(reason)[:120]}",
    )


def _evaluate_suspension(cell_id: str) -> None:
    """Fail-closed lane stop: any breached rule suspends the cell.

    2026-10-09: on PROBATION a single new strike re-suspends immediately —
    the probe exists to collect evidence, not to absorb repeated failure.
    The strike's own class replaces the record's suspension_class so the
    next recovery window is gated by what actually failed.
    """
    st = _load_state()
    if get_cell_state(cell_id) in (CELL_STATE_SUSPENDED, CELL_STATE_PROMOTED):
        return
    def _suspend_with_probation(reason: str, cls: Optional[str] = None) -> None:
        # ``_suspend_cell`` detects the live on_probation flag itself: it
        # prefixes the reason and stamps probation_triggered, so a strike
        # recorded through ANY caller (eval rule, router reject, invariant)
        # gets identical bookkeeping.
        _suspend_cell(cell_id, reason, suspension_class=cls)

    outs = list((st.get("outcomes") or {}).get(cell_id) or [])
    min_fills = _suspend_min_fills()

    # ── Immediate rules: a newly-live lane cannot wait for the rolling
    # window to discover adverse selection or contract breaches.
    consec = int((st.get("router_consecutive_rejects") or {}).get(cell_id) or 0)
    # 2026-10-14: on a degraded-WS box, stale-quote revalidation produces
    # transient post-only-cross rejects in bursts — 2-in-a-row suspended
    # cbp_eth_no_80_90 on timing noise, not a broken route.  Default 3.
    if consec >= _env_int("MERID_CBP_ROUTER_CONSEC_SUSPEND", 3):
        _suspend_with_probation(
            f"consecutive_router_rejects={consec} (post-only cross/stale "
            "revalidation streak)",
        )
        return

    # Post-only contract breach: the order filled as taker.
    # 2026-12-02: consume-once — breach rows persist in the rolling outcome
    # window until pruned, so an unadjudicated ``any()`` re-convicts on the
    # same immutable row after every probation cycle.
    _breach_new = [
        o for o in outs
        if o.get("kind") == "post_only_breach" and not o.get("cbp_adj_breach")
    ]
    if _breach_new:
        for _b in _breach_new:
            _b["cbp_adj_breach"] = True
        _save_state()
        _suspend_with_probation("post_only_order_became_taker")
        _notify_side_catastrophe(cell_id, "post_only_order_became_taker")
        return

    fills = [o for o in outs if o.get("kind") in ("fill", "settled")]
    if fills:
        first = fills[0]
        # 2026-12-02 (suspension-loop fix): the first-fill rules below key on
        # ``fills[0]`` — the OLDEST fill/settled outcome in the rolling
        # window — whose markout/EV/PnL fields are immutable once written.
        # Re-evaluating them after each probation cycle re-convicted on stale
        # evidence forever: cbp_btc_no_70_80_t300_600 looped
        # SUSPEND->probation->OBSERVATION->SUSPEND all day on ONE settled
        # +30c winner's transient -13.5c 30s markout, and every cycle
        # re-fired a fresh 15min ``btc:no`` side catastrophe (43
        # counterfactually-winning BTC NO candidates blocked).  Each
        # evidence class is now adjudicated at most once per outcome VALUE —
        # a later-arriving or refined value (30s markout superseding 5s,
        # settlement-join PnL refinement) still re-adjudicates, but the same
        # number can never fire twice.
        _adj = first.get("cbp_first_adj")
        if not isinstance(_adj, dict):
            _adj = {}
            first["cbp_first_adj"] = _adj
        _adj_dirty = False

        def _adj_needs(key: str, val: Any) -> bool:
            nonlocal _adj_dirty
            if val is None:
                return False
            prev = _adj.get(key)
            if prev is None or abs(float(val) - float(prev)) > 0.005:
                _adj[key] = float(val)
                _adj_dirty = True
                return True
            return False

        # 2026-10-14 (suspension audit): the informed-flow signature is a
        # markout that PERSISTS, not the first print — a single 5s markout on
        # a thin 15m book is microstructure noise (DOGE 2026-10-14: -15c@5s
        # settled +10c; the dip reverted inside the window).  The first-fill
        # rule now keys on the >=30s markout; a 5s print can only fire at the
        # deep hard floor where the move is unambiguous.  Cells whose fill
        # never earns a 30s markout simply keep trading — settlement PnL
        # still covers real losses.
        m30 = first.get("markout_30s_cents")
        m5 = first.get("markout_5s_cents")
        m_eval = None
        m_hz = None
        if m30 is not None:
            m_eval, m_hz = float(m30), 30
        elif m5 is not None and float(m5) <= _env_float(
            "MERID_CBP_FIRST_FILL_M5_HARD_CENTS", -20.0
        ):
            m_eval, m_hz = float(m5), 5
        _mo_new = _adj_needs("mo", m_eval)
        _mo_fire = bool(_mo_new and m_eval <= -3.0)

        fev = first.get("fill_ev_cents")
        # 2026-10-14 (coherence fix): a negative-floor lane admits
        # negative-EV fills BY DESIGN — paying bounded EV for settlement
        # evidence.  Suspending on fill_ev <= 0 made every paid-exploration
        # fill self-destruct on arrival (DOGE 05:24: admitted at -0.014c
        # under a -3c floor, suspended + side-catastrophe anyway).  The
        # breach condition is fill_ev below the lane's own floor — i.e. we
        # got a worse price than the admission bound paid for.
        _cell = provisional_cell_for_id(cell_id)
        _floor = cell_min_ev_cents(_cell) if _cell is not None else 0.0
        _fev_breach = min(0.0, _floor)
        _fev_new = _adj_needs("fev", fev)
        _fev_fire = bool(_fev_new and float(fev) <= _fev_breach)

        pnl = first.get("net_pnl_cents")
        cand = first.get("candidate_ev_cents")
        _pnl_fire = False
        _m_persist = None
        # 2026-12-15 (corroboration-arrival fix): the pnl rule's corroboration
        # evidence is the markout, which can ARRIVE after the settlement row
        # is first adjudicated (30s refinement superseding the 5s value, or a
        # late post-settlement markout join).  Gating re-evaluation solely on
        # the pnl value changing meant the corroboration path could never
        # fire for that arrival order — the rule was dead unless the markout
        # predated the settlement.  Re-adjudicate when EITHER value changes;
        # once a pair has fired (or been seen) the same immutable values still
        # never re-convict, preserving the 2026-12-02 suspension-loop fix.
        _m_persist_now = _markout_value(first) if pnl is not None else None
        _pnl_new = bool(
            pnl is not None and cand is not None and _adj_needs("pnl", pnl)
        )
        _pnl_mo_new = bool(
            pnl is not None and _adj_needs("pnl_mo", _m_persist_now)
        )
        if pnl is not None and cand is not None and (_pnl_new or _pnl_mo_new):
            # 2026-10-14 (suspension audit): a settled binary loss is
            # always -premium, which always breaches -(edge+2c) — the
            # unmodified rule meant "first trade must win", a ~40%
            # coin-flip death on every new cell (8/33 parked cells were
            # exactly this).  A settled loss is only damning when
            # corroborated: a persistent adverse markout shows the fill
            # was toxic, not unlucky.  Variance losses fall through to
            # the rolling 3-fill mean-PnL rule — 3 bounded fills is the
            # experiment budget working as designed.
            bound = -(float(cand) + 2.0)
            if float(pnl) < bound:
                _m_persist = _m_persist_now
                if _m_persist is not None and float(_m_persist) < 0.0:
                    _pnl_fire = True

        if _adj_dirty:
            _save_state()

        if _mo_fire:
            _suspend_with_probation(
                f"first_fill_markout_{m_hz}s={m_eval:+.2f}c <= -3.00c",
            )
            # Side-level escalation only at the catastrophic depth — a -3c
            # persistent markout suspends the cell, a deeper one is a
            # structural adverse-selection signature for the whole side.
            # 2026-12-02: withhold the side escalation when the outcome has
            # ALREADY settled as a winner — a reverted markout dip on a
            # +PnL fill is variance, not structural toxicity (the observed
            # btc:no catastrophe fired on a +30c winner and blocked 43
            # counterfactually-winning candidates).  The cell suspension
            # still stands; only the asset:side nuke is withheld.
            _fpnl = first.get("net_pnl_cents")
            _settled_win = _fpnl is not None and float(_fpnl) > 0.0
            if (
                m_eval <= _env_float("MERID_SIDE_CATASTROPHE_M5_CENTS", -5.0)
                and not _settled_win
            ):
                _notify_side_catastrophe(
                    cell_id, f"first_fill_markout_{m_hz}s={m_eval:+.2f}c"
                )
            return
        if _fev_fire:
            _suspend_with_probation(f"fill_ev_below_floor={float(fev):+.2f}c <= {_fev_breach:+.2f}c")
            _notify_side_catastrophe(
                cell_id, f"fill_ev_below_floor={float(fev):+.2f}c"
            )
            return
        if _pnl_fire:
            _suspend_with_probation(
                f"first_trade_pnl={float(pnl):+.2f}c + persistent_markout={float(_m_persist):+.2f}c",
            )
            return
    _cell_all = provisional_cell_for_id(cell_id)
    _floor_all = cell_min_ev_cents(_cell_all) if _cell_all is not None else 0.0
    _fev_breach_all = min(0.0, _floor_all)
    for o in fills:
        fev = o.get("fill_ev_cents")
        if fev is not None and float(fev) <= _fev_breach_all:
            _suspend_with_probation(f"fill_ev_below_floor={float(fev):+.2f}c <= {_fev_breach_all:+.2f}c")
            return

    # ── Rolling rules (default window: 3 fills).
    net_pnls = [o["net_pnl_cents"] for o in outs if o.get("net_pnl_cents") is not None]
    if len(net_pnls) >= min_fills:
        window = net_pnls[-min_fills:]
        if (sum(window) / len(window)) < _suspend_mean_pnl():
            _suspend_with_probation(f"rolling_{min_fills}_mean_net_pnl={sum(window)/len(window):+.2f}c < {_suspend_mean_pnl():+.2f}c",
            )
            return

    # 2026-10-14: longest-horizon markout per outcome (30s > 5s > 1s) — the
    # informed-flow signal is drift that persists, not the first print.
    markouts = [
        v for v in (_markout_value(o) for o in outs) if v is not None
    ]
    if len(markouts) >= min_fills:
        window = markouts[-min_fills:]
        med = statistics.median(window)
        if med < _suspend_markout_median():
            _suspend_with_probation(f"rolling_{min_fills}_median_markout={med:+.2f}c < {_suspend_markout_median():+.2f}c",
            )
            return
        # Two-of-N negative persistent markouts: repeated adverse selection.
        if sum(1 for m in window if m < 0.0) >= 2:
            _suspend_with_probation(f"rolling_{min_fills}_negative_markouts="
                f"{sum(1 for m in window if m < 0.0)}/{len(window)}",
            )
            return

    attempts = int((st.get("router_attempts") or {}).get(cell_id) or 0)
    rejects = int((st.get("router_rejects") or {}).get(cell_id) or 0)
    if attempts >= _suspend_reject_min():
        rate = rejects / float(attempts)
        if rate > _suspend_reject_rate():
            _suspend_with_probation(f"router_reject_rate={rate:.2f} > {_suspend_reject_rate():.2f} (attempts={attempts})",
            )
            return

    failures = sum(1 for o in outs if o.get("kind") == "exec_failure")
    if failures > _suspend_exec_failures():
        _suspend_with_probation(f"exec_failures={failures} > {_suspend_exec_failures()}")
        return


def _maybe_complete_probation(cell_id: str) -> None:
    """PROBATION -> OBSERVATION on enough clean post-release observations.

    A clean observation is a settled outcome with net PnL >= 0 or a markout
    >= 0 recorded *after* the probation transition (the record's
    ``since_ts``).  Strikes re-suspend via ``_evaluate_suspension`` before
    completion can accrue — the two rules are mutually exclusive per
    observation batch.
    """
    st = _load_state()
    rec = (st.get("cell_states") or {}).get(cell_id) or {}
    if not rec.get("on_probation") or rec.get("state") != CELL_STATE_PROBATION:
        return
    since = float(rec.get("since_ts") or 0.0)
    clean = 0
    for o in (st.get("outcomes") or {}).get(cell_id) or []:
        if float(o.get("ts") or 0.0) < since:
            continue
        if o.get("kind") == "settled" and float(o.get("net_pnl_cents") or 0.0) >= 0.0:
            clean += 1
        elif o.get("kind") == "markout" and (
            _markout_value(o) is not None and float(_markout_value(o)) >= 0.0
        ):
            clean += 1
    if clean >= probation_pass_observations():
        rec["on_probation"] = False
        set_cell_state(
            cell_id,
            CELL_STATE_OBSERVATION,
            f"probation_passed clean_observations={clean}",
        )


# ---------------------------------------------------------------------------
# Funnel counters
# ---------------------------------------------------------------------------

def bump_provisional_funnel(stage: str, cell_id: Optional[str] = None) -> None:
    if stage not in FUNNEL_STAGES:
        logger.debug("[CBP] unknown funnel stage %r", stage)
        return
    st = _load_state()
    st["funnel"][stage] = int(st["funnel"].get(stage) or 0) + 1
    if cell_id:
        per = st.setdefault("funnel_by_cell", {}).setdefault(cell_id, {})
        per[stage] = int(per.get(stage) or 0) + 1
    _save_state_debounced()


def provisional_funnel_counters() -> Dict[str, Any]:
    st = _load_state()
    return {
        "date": st.get("date"),
        "funnel": dict(st.get("funnel") or {}),
        "funnel_by_cell": dict(st.get("funnel_by_cell") or {}),
        "cell_states": {
            cid: dict(rec) for cid, rec in (st.get("cell_states") or {}).items()
        },
    }


# ---------------------------------------------------------------------------
# Lifecycle event log
# ---------------------------------------------------------------------------

def _lifecycle_path() -> str:
    return os.environ.get(
        _LIFECYCLE_PATH_ENV, "logs/current_build_provisional_lifecycle.jsonl"
    )


def emit_provisional_lifecycle(stage: str, **fields: Any) -> None:
    """Append one correlated lifecycle event to the lane's JSONL log."""
    try:
        rec = {
            "event": "current_build_provisional_lifecycle",
            "stage": stage,
            "lane": LANE_NAME,
            "ts": time.time(),
            "ts_utc": datetime.now(timezone.utc).isoformat(),
        }
        rec.update(fields)
        path = _lifecycle_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")
    except Exception as exc:
        logger.debug("[CBP] lifecycle emit failed: %s", exc)


# ---------------------------------------------------------------------------
# Heartbeat / status
# ---------------------------------------------------------------------------

def provisional_status_rollup() -> str:
    """One-line all-five status for the parity heartbeat:

        BTC: cells=14 suspended=0 fills_today=0 | ETH: ... |
        lane: fills=0/3 open=0 submissions=0/20 enabled=yes
    """
    st = _load_state()
    parts = []
    for a in ALL_ASSETS:
        ids = CELLS_BY_ASSET.get(a, ())
        n_susp = sum(
            1 for cid in ids if get_cell_state(cid) == CELL_STATE_SUSPENDED
        )
        parts.append(
            f"{a}: cells={len(ids)} suspended={n_susp} "
            f"fills_today={provisional_fills_today_asset(a)}"
        )
    lane = (
        f"lane: fills={provisional_fills_today_total()}/"
        f"{provisional_daily_max_fills_total()} "
        f"yes_fills={provisional_fills_today_side('yes')}/"
        f"{provisional_daily_max_fills_side('yes')} "
        f"no_fills={provisional_fills_today_side('no')}/"
        f"{provisional_daily_max_fills_side('no')} "
        f"open={provisional_open_orders_total()}/"
        f"{provisional_max_open_orders_total()} "
        f"submissions={provisional_submissions_today()}/"
        f"{provisional_daily_max_submissions()} "
        f"enabled={'yes' if provisional_enabled() else 'no'}"
    )
    parts.append(lane)
    return " | ".join(parts)


def provisional_thresholds() -> Dict[str, Dict[str, float]]:
    """Resolved per-asset/per-side provisional min net EV (cents) for audit."""
    return {
        a: {s: provisional_min_ev_cents(a, s) for s in ALL_SIDES}
        for a in ALL_ASSETS
    }


def validate_provisional_domain() -> List[Dict[str, Any]]:
    """Sanity report: every generated cell sits inside the configured domain
    and carries a min EV within the configured floor.  Negative cell
    thresholds are legal only when MERID_PROVISIONAL_MIN_EV_FLOOR_C was set
    below zero at import; the hard clamp bounds them at -10c.  Raises
    AssertionError on any violation — a malformed lane must fail closed,
    never admit."""
    problems: List[str] = []
    report: List[Dict[str, Any]] = []
    pmin, pmax = domain_price_min_cents(), domain_price_max_cents()
    tmin, tmax = domain_tte_min_seconds(), domain_tte_max_seconds()
    for cell in PROVISIONAL_CELLS:
        ok = (
            cell.price_min_cents >= pmin
            and cell.price_max_cents <= pmax
            and cell.tte_min_seconds >= tmin - 1e-9
            and cell.tte_max_seconds <= tmax + 1e-9
            # Structural bounds only: the resolver's hard clamp (-10c) and the
            # effective ceiling (15c).  Cell values were baked at import under
            # the then-current env, so comparing against a live env floor
            # would misreport a legitimate value lane as malformed.
            and cell.min_net_ev_cents >= -10.0
            and cell.min_net_ev_cents <= 15.0
            and cell.asset in ALL_ASSETS
            and cell.side in ALL_SIDES
        )
        report.append({"cell_id": cell.cell_id, "valid": ok})
        if not ok:
            problems.append(cell.cell_id)
    if problems:
        raise AssertionError(f"provisional cells outside domain/invalid: {problems}")
    return report


# ---------------------------------------------------------------------------
# Promotion review — current-build touchability/markout evidence
# ---------------------------------------------------------------------------

def review_min_attempts() -> int:
    """Passive attempts before a cell's report is promotion-eligible."""
    return _env_int("MERID_PROVISIONAL_REVIEW_MIN_ATTEMPTS", 10)


def review_min_fills() -> int:
    """Minimum live fills before promotion may be considered."""
    return _env_int("MERID_PROVISIONAL_REVIEW_MIN_FILLS", 3)


def promotion_review_report(
    asset: Optional[str] = None,
    side: Optional[str] = None,
    st: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build-specific touchability/markout review per provisional cell.

    A cell is ``promotion_ready`` only when ALL current-build conditions hold:

    * attempts >= ``MERID_PROVISIONAL_REVIEW_MIN_ATTEMPTS`` (default 10),
    * fills >= ``MERID_PROVISIONAL_REVIEW_MIN_FILLS`` (default 3),
    * cell not SUSPENDED,
    * mean realized net PnL >= 0 over observed fills,
    * median 5s markout >= 0 over observed fills,
    * router reject rate <= the suspension ceiling,
    * no post-only contract breach and no invariant violation observed.

    Legacy counterfactual data never feeds this report — promotion is earned
    only by current-build executions.
    """
    st = st if isinstance(st, dict) else _load_state()
    outcomes = st.get("outcomes") or {}
    states = st.get("cell_states") or {}
    # Review evidence is build-scoped, not day-scoped — daily counters reset
    # every UTC day and can never reach the review attempt threshold under
    # the per-cell daily submission cap.  Fall back to the daily maps so a
    # state file written before cumulative counters existed still reports.
    attempts_map = st.get("submissions_total") or st.get("submissions") or {}
    router_att = st.get("router_attempts_total") or st.get("router_attempts") or {}
    router_rej = st.get("router_rejects_total") or st.get("router_rejects") or {}
    cells: List[Dict[str, Any]] = []
    for cell in PROVISIONAL_CELLS:
        if asset and cell.asset != str(asset).upper():
            continue
        if side and cell.side != str(side).lower():
            continue
        outs = [
            o for o in (outcomes.get(cell.cell_id) or [])
            if o.get("kind") in ("fill", "settled")
        ]
        pnls = [float(o["net_pnl_cents"]) for o in outs
                if o.get("net_pnl_cents") is not None]
        m5s = [float(o["markout_5s_cents"]) for o in outs
               if o.get("markout_5s_cents") is not None]
        breaches = sum(
            1 for o in (outcomes.get(cell.cell_id) or [])
            if o.get("kind") == "post_only_breach"
        )
        attempts = int(attempts_map.get(cell.cell_id) or 0)
        att = int(router_att.get(cell.cell_id) or 0)
        rej = int(router_rej.get(cell.cell_id) or 0)
        state = str((states.get(cell.cell_id) or {}).get("state")
                    or CELL_STATE_PROVISIONAL)
        reject_rate = (rej / att) if att else 0.0
        ready = (
            attempts >= review_min_attempts()
            and len(outs) >= review_min_fills()
            and state != CELL_STATE_SUSPENDED
            # Realized PnL evidence must exist for the minimum fill count —
            # "no negative PnL observed" is not the same as "PnL observed".
            and len(pnls) >= review_min_fills()
            and (sum(pnls) / len(pnls)) >= 0.0
            and (not m5s or statistics.median(m5s) >= 0.0)
            and (att == 0 or reject_rate <= _suspend_reject_rate())
            and breaches == 0
        )
        cells.append({
            "cell_id": cell.cell_id,
            "asset": cell.asset,
            "side": cell.side,
            "price_bucket": price_band_label(cell),
            "tte_bucket": tte_band_label(cell),
            "state": state,
            "attempts": attempts,
            "fills": len(outs),
            "fill_rate": (len(outs) / attempts) if attempts else None,
            "mean_net_pnl_cents": (sum(pnls) / len(pnls)) if pnls else None,
            "median_markout_5s_cents": (
                statistics.median(m5s) if m5s else None
            ),
            "router_reject_rate": reject_rate if att else None,
            "post_only_breaches": breaches,
            "promotion_ready": ready,
        })
    return {
        "build_sha": current_build_sha(),
        "model_version": current_model_version(),
        "calibration_version": current_calibration_version(),
        "policy_version": POLICY_VERSION,
        "review_min_attempts": review_min_attempts(),
        "review_min_fills": review_min_fills(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cells": cells,
    }


def _maybe_emit_promotion_review(
    cell_id: Optional[str],
    st: Optional[Dict[str, Any]] = None,
) -> None:
    """Generate the build-specific touchability/markout review once per
    (build, cell) when both review thresholds are first met — attempts AND
    settled fills.  The report is the promotion instrument: it is emitted
    whether or not the cell is ``promotion_ready`` so a failing cell still
    produces a reviewable artifact.  Promotion itself stays an explicit act —
    nothing here widens caps or mutates the registry.

    Callers pass their already-loaded ``st`` so this never re-loads state
    with a different ``now`` — a fresh ``_load_state()`` could trip the
    UTC-day rollover and wipe the very daily counters the caller just wrote.
    """
    if not cell_id:
        return
    try:
        st = st if isinstance(st, dict) else _load_state()
        attempts = int(
            (st.get("submissions_total") or {}).get(cell_id)
            or (st.get("submissions") or {}).get(cell_id) or 0
        )
        outs = (st.get("outcomes") or {}).get(cell_id) or []
        n_fills = sum(
            1 for o in outs if o.get("kind") in ("fill", "settled")
        )
        # Require realized PnL on the minimum fill count — a fill whose
        # settlement join never landed is incomplete evidence, not a pass.
        n_settled = sum(1 for o in outs if o.get("kind") == "settled")
        if (
            attempts < review_min_attempts()
            or n_fills < review_min_fills()
            or n_settled < review_min_fills()
        ):
            return
        reported = st.setdefault("review_reported", {})
        dedupe_key = f"{current_build_sha()}:{cell_id}"
        if dedupe_key in reported:
            return

        cell = _CBP_BY_ID.get(cell_id)
        rep = promotion_review_report(
            asset=cell.asset if cell else None,
            side=cell.side if cell else None,
            st=st,
        )
        row = next(
            (c for c in rep.get("cells") or [] if c.get("cell_id") == cell_id),
            None,
        )
        ready = bool(row and row.get("promotion_ready"))
        record_cb_evidence(
            "promotion_review",
            provisional_cell_id=cell_id,
            promotion_ready=ready,
            report=rep,
        )
        rpath = os.path.join(
            evidence_dir(), f"promotion_review_{cell_id}.json"
        )
        try:
            os.makedirs(os.path.dirname(rpath) or ".", exist_ok=True)
            tmp = rpath + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(rep, indent=2, default=str))
            os.replace(tmp, rpath)
        except Exception as exc:
            logger.debug("[CBP-REVIEW] report persist failed: %s", exc)
        emit_provisional_lifecycle(
            "promotion_review",
            provisional_cell_id=cell_id,
            promotion_ready=ready,
            attempts=attempts,
            fills=n_fills,
        )
        logger.info(
            "[CBP-REVIEW] cell=%s promotion_ready=%s attempts=%d fills=%d "
            "report=%s",
            cell_id, ready, attempts, n_fills, rpath,
        )
        reported[dedupe_key] = time.time()
        _save_state()
    except Exception:
        logger.debug(
            "[CBP-REVIEW] report generation failed for %s",
            cell_id, exc_info=True,
        )
