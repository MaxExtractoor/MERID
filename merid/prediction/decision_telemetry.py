"""Read-only per-cycle decision telemetry for the 15m agent grid.

Emits one structured JSONL record per asset per decision cycle, plus a
compact per-cycle DECISION-SCORECARD, so BTC-vs-altcoin selection can be
decomposed offline (calibration, EV-gate economics, allocator losses)
without touching router, ledger, exit, or allocator behavior.

Guardrails:
- Pure instrumentation: no awaits, no network, no trading-state mutation.
- Every failure is non-fatal: one warning (rate-limited) and a counter.
- Sink is the shared utils.async_jsonl_writer.AsyncJsonlWriter (append-only,
  rotating, drained off the decision hot path).
- No credentials, auth headers, or raw API payloads are ever written here.
"""

from __future__ import annotations

import enum
import logging
import math
import os
import threading
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

DECISION_TELEMETRY_SCHEMA_VERSION = 1

_DEFAULT_PATH = "logs/decision_telemetry.jsonl"

# Process-level run id: stable for the lifetime of this process so records
# can be correlated across cycles and with downstream order/fill records.
RUN_ID = uuid.uuid4().hex[:12]

_writer = None
_writer_lock = threading.Lock()
_write_failures = 0
_warned_failures = 0


def telemetry_enabled() -> bool:
    return os.environ.get("MERID_DECISION_TELEMETRY", "1") != "0"


def _get_writer():
    global _writer
    if _writer is None:
        with _writer_lock:
            if _writer is None:
                from utils.async_jsonl_writer import get_async_jsonl_writer

                path = os.environ.get("MERID_DECISION_TELEMETRY_PATH", _DEFAULT_PATH)
                _writer = get_async_jsonl_writer(
                    path, max_bytes=20_000_000, backup_count=5
                )
    return _writer


def _reset_writer_for_tests() -> None:
    global _writer, _write_failures, _warned_failures
    with _writer_lock:
        _writer = None
    _write_failures = 0
    _warned_failures = 0


def sanitize(value: Any) -> Any:
    """Convert a value into a JSON-safe form.

    Decimal -> float (exact string preserved when non-finite-safe float
    conversion is impossible), Enum -> its value, datetime/date -> ISO 8601,
    NaN/Infinity -> None. Dicts and lists are sanitized recursively.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return float(value)
    if isinstance(value, enum.Enum):
        return sanitize(value.value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [sanitize(v) for v in value]
    return str(value)


def _classify_rejection(waterfall: Dict[str, Any], rejection_reason: str) -> str:
    """Bucket a rejection into the scorecard categories.

    Returns one of: no_market_data, signal_failure, economics_failure,
    allocator_loss, selected, none.
    """
    stages = waterfall.get("stages", {}) if waterfall else {}
    for stage in ("market_discovered", "spot_price", "market_open"):
        info = stages.get(stage)
        if info is not None and not info.get("status"):
            return "no_market_data"
    if waterfall and waterfall.get("selected"):
        return "selected"
    if not rejection_reason:
        sig = stages.get("signal_generated")
        cand = stages.get("candidate_generated")
        if sig is not None and not sig.get("status"):
            return "signal_failure"
        if cand is not None and not cand.get("status"):
            return "signal_failure"
        return "none"
    economics = {
        "ev_gate_non_positive",
        "ev_extreme_price",
        "kelly_filter",
        "insufficient_edge",
        "final_price_out_of_range",
    }
    if rejection_reason in economics or rejection_reason.startswith("ev_"):
        return "economics_failure"
    if rejection_reason in {"allocator_not_selected", "allocator_loss"}:
        return "allocator_loss"
    no_data = {
        "no_market",
        "market_not_found",
        "stale_spot",
        "stale_market_data",
        "market_closed",
        "no_quotes",
        "insufficient_depth",
    }
    if rejection_reason in no_data or "stale" in rejection_reason or "market" in rejection_reason and "discovered" in rejection_reason:
        return "no_market_data"
    return "signal_failure"


_FUNNEL_STAGES = ("market_discovered", "spot_price", "market_open",
                  "signal_generated", "candidate_generated")

# Exhaustive terminal disposition per asset per cycle.  Exactly one code is
# emitted per record; the raw rejection_reason is always retained alongside.
def _terminal_code(
    waterfall: Dict[str, Any],
    candidate: Optional[Dict[str, Any]],
    allocator_selected: bool,
    rejection_reason: str,
    best_ev_cents: Optional[float],
    decision: Optional[Dict[str, Any]] = None,
) -> str:
    """Map a cycle outcome to the canonical terminal code."""
    if allocator_selected:
        return "CANDIDATE_EMITTED"
    stages = waterfall.get("stages", {}) if waterfall else {}
    md = stages.get("market_discovered")
    if md is not None and not md.get("status"):
        return "MARKET_UNAVAILABLE"
    sp = stages.get("spot_price")
    if sp is not None and not sp.get("status"):
        return "SPOT_NOT_TRUSTED"
    mo = stages.get("market_open")
    if mo is not None and not mo.get("status"):
        r = str(mo.get("reason") or "").lower()
        if "warmup" in r or "price_history" in r:
            # Warmup = spot/price history not yet built — spot untrusted.
            return "SPOT_NOT_TRUSTED"
        if "time_to_expiry" in r:
            return "TTE_ENTRY_CUTOFF"
        if "stale" in r or "illiquid" in r or "validation" in r or "not ready" in r:
            return "BOOK_NOT_TRUSTED"
        # expired / settled / no contract in the entry window
        return "MARKET_UNAVAILABLE"
    rl = (rejection_reason or "").strip().lower()
    # 2026-09-30: single canonical resolver (merid.prediction.terminal_codes).
    # All raw reasons funnel through one precedence-ordered cascade so every
    # asset resolves to the same code for the same normalized inputs.
    from merid.prediction.terminal_codes import canonical_terminal_code
    # 2026-11-07: the economics gate compares the EPC-LCB-adjusted gate EV
    # (``*_gate_ev_cents``), not the reserve-stacked net EV.  Supplying it
    # keeps ``edge_below_threshold`` honest when the empirical bound — not
    # the model edge — carried the side over zero; without it those records
    # collapsed to NO_POSITIVE_EXECUTABLE_EDGE.
    _yes_g = _first_float(
        _resolve(candidate, decision, ["yes_gate_ev_cents"], ["yes_gate_ev_cents"])
    )
    _no_g = _first_float(
        _resolve(candidate, decision, ["no_gate_ev_cents"], ["no_gate_ev_cents"])
    )
    _gate_ev = max(
        (v for v in (_yes_g, _no_g) if v is not None), default=None
    )
    return canonical_terminal_code(
        rl,
        best_ev_cents,
        regime_reject_cause=(decision or {}).get("regime_reject_cause"),
        candidate_present=candidate is not None,
        gate_ev_cents=_gate_ev,
    )


def _terminal_stage(waterfall: Dict[str, Any], candidate: Optional[Dict[str, Any]],
                    allocator_selected: bool, allocator_note: str) -> str:
    """The single funnel stage where this asset's cycle ended.

    Stages are processed in funnel order; only stages actually present in the
    waterfall are tested, so partial waterfalls (e.g. a direct signal failure)
    return the earliest failed stage that was reached.
    """
    if allocator_selected:
        return "selected"
    stages = waterfall.get("stages", {}) if waterfall else {}
    for stage in _FUNNEL_STAGES:
        info = stages.get(stage)
        if info is not None and not info.get("status"):
            return stage
    # All present stages passed; candidate reached allocator
    if candidate is not None:
        return "allocator"
    if allocator_note:
        return allocator_note
    return "no_signal"


def _rejection_chain(waterfall: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Ordered list of failed funnel stages with reasons.

    The funnel is sequential, so only the first failed stage is recorded as
    the terminal point; subsequent stages were never reached.
    """
    chain = []
    stages = waterfall.get("stages", {}) if waterfall else {}
    for stage in _FUNNEL_STAGES:
        info = stages.get(stage)
        if info is not None and not info.get("status"):
            chain.append({"stage": stage, "reason": info.get("reason") or ""})
            break
    return chain


def _decision_id(ticker: Optional[str], side: Optional[str]) -> Optional[str]:
    """Stable lifecycle identity for a decision: repeated cycles for the same
    market+side update one logical decision rather than creating new ones.
    None when either identity field is missing (pre-side records)."""
    if not ticker or not side:
        return None
    return f"{str(ticker).strip().upper()}:{str(side).strip().lower()}"


def _coerce_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _first_float(*values: Any) -> Optional[float]:
    for v in values:
        f = _coerce_float(v)
        if f is not None:
            return f
    return None


def _first_str(*values: Any) -> Optional[str]:
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _first_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return None


def _resolve(
    candidate: Optional[Dict[str, Any]],
    decision: Dict[str, Any],
    candidate_keys: Sequence[str],
    decision_keys: Sequence[str],
    default: Any = None,
) -> Any:
    """Look up a value from candidate, then decision, with key aliases."""
    if candidate:
        for k in candidate_keys:
            if k in candidate and candidate[k] is not None:
                return candidate[k]
    if decision:
        for k in decision_keys:
            if k in decision and decision[k] is not None:
                return decision[k]
    return default


def build_asset_record(
    *,
    cycle_id: int,
    asset: str,
    decision: Dict[str, Any],
    waterfall: Dict[str, Any],
    candidate: Optional[Dict[str, Any]],
    candidate_rank: Optional[int] = None,
    allocator_rank: Optional[int] = None,
    allocator_selected: bool = False,
    allocator_note: str = "",
) -> Dict[str, Any]:
    """Assemble one per-asset per-cycle decision record (schema v1).

    The candidate dict (produced by the signal/trade-decision path) is the
    canonical source of trading economics: side, price, edge, confidence,
    quotes, and provenance.  The decision dict and waterfall supply gate
    diagnostics and rejection reasons.  We prefer candidate, then decision.
    """
    # 2026-10-25 (EV-reconciliation): the candidate carries the full
    # TradeDecision whose indicators hold the complete EdgeBreakdown cost
    # decomposition and reserve-cohort provenance.  The per-cycle decision
    # snapshot only captures that context on the *rejection* path — emitted
    # records were losing every indicator-sourced field (reserve components,
    # gate decomposition, evidence stamps).  Backfill decision keys from the
    # TradeDecision's indicators as the lowest-priority source so emitted
    # rows reconcile; explicit decision/candidate values still win.
    _td_ind: Dict[str, Any] = {}
    if candidate:
        _td = candidate.get("trade_decision")
        _ind = getattr(_td, "indicators", None)
        if isinstance(_ind, dict):
            _td_ind = _ind
    if _td_ind:
        decision = {**_td_ind, **(decision or {})}

    rejection_reason = _resolve(
        candidate, decision,
        ["rejection_reason", "no_trade_reason"],
        ["rejection_reason"],
        default=str(waterfall.get("final_reason") or ""),
    )

    _side = _first_str(
        _resolve(candidate, decision, ["side"], ["selected_side", "signal_side"]),
    )
    _ticker = _first_str(
        _resolve(candidate, decision, ["ticker", "market_ticker"], ["ticker", "market_id"]),
    )
    _cid = _resolve(candidate, decision, ["candidate_id"], ["candidate_id"])
    _did = _first_str(
        _resolve(candidate, decision, ["decision_id"], ["decision_id"]),
    ) or _decision_id(_ticker, _side)

    # Market price for the selected side (fraction, e.g. 0.55).
    _market_p = _coerce_float(
        _resolve(candidate, decision, ["market_prob", "market_p_selected"], ["market_prob", "market_p_selected"]),
    )
    if _market_p is None:
        _price_cents = _first_float(
            _resolve(candidate, decision, ["selected_outcome_price", "price_cents"], ["selected_outcome_price", "price_cents"]),
        )
        if _price_cents is not None:
            _market_p = _price_cents / 100.0

    # Edge in cents. Candidate v2 carries gross_edge_cents; legacy uses edge_pct.
    _raw_edge_cents = _first_float(
        _resolve(candidate, decision, ["gross_edge_cents", "raw_edge_cents", "edge_pct"], ["raw_edge_cents", "edge_pct"]),
    )

    # Fee in cents.
    _entry_fee_cents = _first_float(
        _resolve(candidate, decision, ["entry_fee_cents", "fee_cents"], ["entry_fee_cents"]),
    )

    # Model probabilities.
    _model_prob = _coerce_float(
        _resolve(candidate, decision, ["model_prob", "p_selected"], ["model_prob", "p_selected"]),
    )
    _p_yes = _coerce_float(
        _resolve(candidate, decision, ["p_yes", "model_p_yes"], ["model_p_yes", "p_yes"]),
    )
    _p_no = _coerce_float(
        _resolve(candidate, decision, ["p_no", "model_p_no"], ["model_p_no", "p_no"]),
    )
    if _model_prob is None and _side:
        if str(_side).lower() == "yes" and _p_yes is not None:
            _model_prob = _p_yes
        elif str(_side).lower() == "no" and _p_no is not None:
            _model_prob = _p_no

    # Expiry.
    _minutes_to_expiry = _resolve(candidate, decision, ["minutes_to_expiry"], ["minutes_to_expiry"])
    if _minutes_to_expiry is None:
        _tte_s = _first_float(_resolve(candidate, decision, ["time_to_expiry_seconds"], []))
        if _tte_s is not None:
            _minutes_to_expiry = _tte_s / 60.0

    # Spot / settlement input.
    _spot_price = _first_float(
        _resolve(candidate, decision, ["spot_price", "settlement_input_price"], ["spot_price"]),
    )

    # Per-side net executable EV (cents), used for terminal-code resolution.
    _yes_ev_c = _first_float(
        _resolve(candidate, decision, ["yes_ev_net_cents"], ["yes_ev_net_cents"])
    )
    _no_ev_c = _first_float(
        _resolve(candidate, decision, ["no_ev_net_cents"], ["no_ev_net_cents"])
    )
    _best_ev_c = max(
        (v for v in (_yes_ev_c, _no_ev_c) if v is not None),
        default=None,
    )

    record = {
        "type": "decision_record",
        "schema_version": DECISION_TELEMETRY_SCHEMA_VERSION,
        "run_id": RUN_ID,
        "event_ts_utc": datetime.utcnow().isoformat() + "Z",
        "cycle_id": cycle_id,
        "asset": asset,
        "config_profile": os.environ.get("MERID_PROFILE", ""),
        # Market / data freshness
        "ticker": _ticker,
        "decision_id": _did,
        "candidate_id": _cid,
        "terminal_stage": _terminal_stage(waterfall, candidate, allocator_selected, allocator_note),
        "terminal_code": _terminal_code(
            waterfall, candidate, allocator_selected,
            str(rejection_reason or ""), _best_ev_c, decision,
        ),
        "rejection_chain": _rejection_chain(waterfall),
        "minutes_to_expiry": _minutes_to_expiry,
        "market_available": bool((waterfall.get("stages", {}).get("market_discovered") or {}).get("status", False)),
        "market_state_age_ms": _resolve(candidate, decision, ["market_state_age_ms"], ["market_state_age_ms"]),
        "spot_age_ms": _resolve(candidate, decision, ["spot_age_ms"], ["spot_age_ms"]),
        "ws_age_ms": _resolve(candidate, decision, ["ws_age_ms"], ["ws_age_ms"]),
        "rest_age_ms": _resolve(candidate, decision, ["rest_age_ms"], ["rest_age_ms"]),
        # Quotes / depth
        "yes_bid_cents": _resolve(candidate, decision, ["yes_bid_cents"], ["yes_bid_cents"]),
        "yes_ask_cents": _resolve(candidate, decision, ["yes_ask_cents"], ["yes_ask_cents"]),
        "no_bid_cents": _resolve(candidate, decision, ["no_bid_cents"], ["no_bid_cents"]),
        "no_ask_cents": _resolve(candidate, decision, ["no_ask_cents"], ["no_ask_cents"]),
        "yes_depth": _resolve(candidate, decision, ["yes_depth"], ["yes_depth"]),
        "no_depth": _resolve(candidate, decision, ["no_depth"], ["no_depth"]),
        # Candidate surface: per-side executable economics and eligibility,
        # populated even on rejection so the funnel record answers
        # "which side, at what price, with what EV, blocked by what".
        "p_yes_raw": _first_float(
            _resolve(candidate, decision, ["p_yes_raw"], ["p_yes_raw"])
        ),
        # 2026-10-26 lineage stamps: the V2 branch result and both raw sources
        # so endpoint-vs-settlement identity is a persisted fact.  ``p_yes_raw``
        # remains the selected raw for compatibility.
        "endpoint_p_yes_raw": _first_float(
            _resolve(candidate, decision, ["endpoint_p_yes_raw"], ["endpoint_p_yes_raw"])
        ),
        "settlement_raw_probability": _first_float(
            _resolve(candidate, decision, ["settlement_raw_probability"], ["settlement_raw_probability"])
        ),
        "settlement_override_applied": _resolve(
            candidate, decision, ["settlement_override_applied"], ["settlement_override_applied"]
        ),
        "selected_raw_probability_source": _resolve(
            candidate, decision,
            ["selected_raw_probability_source"], ["selected_raw_probability_source"]
        ),
        "settlement_status": _resolve(
            candidate, decision, ["settlement_status"], ["settlement_status"]
        ),
        "settlement_phase": _resolve(
            candidate, decision, ["settlement_phase"], ["settlement_phase"]
        ),
        "p_yes_calibrated": _p_yes,
        "p_no_calibrated": _p_no,
        "yes_entry_price_cents": _first_float(
            _resolve(candidate, decision, ["yes_entry_price_cents"], ["yes_entry_price_cents"])
        ),
        "no_entry_price_cents": _first_float(
            _resolve(candidate, decision, ["no_entry_price_cents"], ["no_entry_price_cents"])
        ),
        "yes_ev_net_cents": _yes_ev_c,
        "no_ev_net_cents": _no_ev_c,
        # 2026-10-24 (Phase-A accounting trace): probability actually used
        # inside net_edge, plus the ordered correction-stage chain.  Without
        # these, a bounded/adjusted probability reads as an unexplained
        # cost in downstream audit (the XRP ~22c discrepancy).
        "yes_p_selected": _first_float(
            _resolve(candidate, decision, ["yes_p_selected"], ["yes_p_selected"])
        ),
        "no_p_selected": _first_float(
            _resolve(candidate, decision, ["no_p_selected"], ["no_p_selected"])
        ),
        "yes_gross_edge_cents": _first_float(
            _resolve(candidate, decision, ["yes_gross_edge_cents"], ["yes_gross_edge_cents"])
        ),
        "no_gross_edge_cents": _first_float(
            _resolve(candidate, decision, ["no_gross_edge_cents"], ["no_gross_edge_cents"])
        ),
        "fe_post_tail_p_yes": _first_float(
            _resolve(candidate, decision, ["fe_post_tail_p_yes"], ["fe_post_tail_p_yes"])
        ),
        "fe_post_tail_p_no_for_no": _first_float(
            _resolve(candidate, decision, ["fe_post_tail_p_no_for_no"], ["fe_post_tail_p_no_for_no"])
        ),
        "streaming_cal_bound_yes": _first_float(
            _resolve(candidate, decision, ["streaming_cal_bound_yes"], ["streaming_cal_bound_yes"])
        ),
        "streaming_cal_bound_no": _first_float(
            _resolve(candidate, decision, ["streaming_cal_bound_no"], ["streaming_cal_bound_no"])
        ),
        "fe_post_stream_p_yes": _first_float(
            _resolve(candidate, decision, ["fe_post_stream_p_yes"], ["fe_post_stream_p_yes"])
        ),
        "fe_post_stream_p_no_for_no": _first_float(
            _resolve(candidate, decision, ["fe_post_stream_p_no_for_no"], ["fe_post_stream_p_no_for_no"])
        ),
        "fe_final_p_yes": _first_float(
            _resolve(candidate, decision, ["fe_final_p_yes"], ["fe_final_p_yes"])
        ),
        "fe_final_p_no_for_no": _first_float(
            _resolve(candidate, decision, ["fe_final_p_no_for_no"], ["fe_final_p_no_for_no"])
        ),
        # 2026-11-19 coherence telemetry
        "probability_complement_residual": _first_float(
            _resolve(candidate, decision, ["probability_complement_residual"], ["probability_complement_residual"])
        ),
        "probability_semantics": _resolve(
            candidate, decision, ["probability_semantics"], ["probability_semantics"]
        ),
        "both_sides_positive_net_edge": _resolve(
            candidate, decision, ["both_sides_positive_net_edge"], ["both_sides_positive_net_edge"]
        ),
        "tail_calibration_yes_applied": _resolve(
            candidate, decision, ["tail_calibration_yes_applied"], ["tail_calibration_yes_applied"]
        ),
        "tail_calibration_no_applied": _resolve(
            candidate, decision, ["tail_calibration_no_applied"], ["tail_calibration_no_applied"]
        ),
        "required_edge_yes_cents": _first_float(
            _resolve(candidate, decision, ["required_edge_yes_cents"], ["required_edge_yes_cents"])
        ),
        "required_edge_no_cents": _first_float(
            _resolve(candidate, decision, ["required_edge_no_cents"], ["required_edge_no_cents"])
        ),
        # Dynamic-threshold decomposition + best-side snapshot (2026-09-30).
        "yes_thr_base_floor_cents": _first_float(
            _resolve(candidate, decision, ["yes_thr_base_floor_cents"], ["yes_thr_base_floor_cents"])
        ),
        "no_thr_base_floor_cents": _first_float(
            _resolve(candidate, decision, ["no_thr_base_floor_cents"], ["no_thr_base_floor_cents"])
        ),
        "yes_thr_convexity_cents": _first_float(
            _resolve(candidate, decision, ["yes_thr_convexity_cents"], ["yes_thr_convexity_cents"])
        ),
        "no_thr_convexity_cents": _first_float(
            _resolve(candidate, decision, ["no_thr_convexity_cents"], ["no_thr_convexity_cents"])
        ),
        "yes_thr_flb_premium_cents": _first_float(
            _resolve(candidate, decision, ["yes_thr_flb_premium_cents"], ["yes_thr_flb_premium_cents"])
        ),
        "no_thr_flb_premium_cents": _first_float(
            _resolve(candidate, decision, ["no_thr_flb_premium_cents"], ["no_thr_flb_premium_cents"])
        ),
        "yes_thr_global_floor_cents": _first_float(
            _resolve(candidate, decision, ["yes_thr_global_floor_cents"], ["yes_thr_global_floor_cents"])
        ),
        "no_thr_global_floor_cents": _first_float(
            _resolve(candidate, decision, ["no_thr_global_floor_cents"], ["no_thr_global_floor_cents"])
        ),
        "yes_thr_asset_base_cents": _first_float(
            _resolve(candidate, decision, ["yes_thr_asset_base_cents"], ["yes_thr_asset_base_cents"])
        ),
        "no_thr_asset_base_cents": _first_float(
            _resolve(candidate, decision, ["no_thr_asset_base_cents"], ["no_thr_asset_base_cents"])
        ),
        # Final-record economics (2026-09-30): when the producer didn't
        # stamp best_executable_*, fall back to the per-side net EVs this
        # record already carries so heartbeats/final state never read n/a
        # on evaluated assets.
        "best_executable_side": _first_str(
            _resolve(candidate, decision, ["best_executable_side"], ["best_executable_side"]),
            "yes" if (_yes_ev_c is not None and _yes_ev_c == _best_ev_c)
            else ("no" if _no_ev_c is not None and _no_ev_c == _best_ev_c
                  else None),
        ),
        "best_executable_ev_cents": _first_float(
            _resolve(candidate, decision, ["best_executable_ev_cents"], ["best_executable_ev_cents"]),
            _best_ev_c,
        ),
        "best_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["best_required_edge_cents"], ["best_required_edge_cents"])
        ),
        "edge_shortfall_cents": _first_float(
            _resolve(candidate, decision, ["edge_shortfall_cents"], ["edge_shortfall_cents"])
        ),
        # Post-mutation enforced-bound surface (2026-10-05): the bound the gate
        # actually applied (post-caution, post-slack), the EV actually compared,
        # the true per-side shortfall, the binding component, and the route /
        # price-basis / crossing state of the evaluated order.  Stamped by
        # compute_trade_decision after every bound mutation completes.
        "yes_route_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["yes_route_required_edge_cents"], ["yes_route_required_edge_cents"])
        ),
        "no_route_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["no_route_required_edge_cents"], ["no_route_required_edge_cents"])
        ),
        "yes_effective_gate_edge_cents": _first_float(
            _resolve(candidate, decision, ["yes_effective_gate_edge_cents"], ["yes_effective_gate_edge_cents"])
        ),
        "no_effective_gate_edge_cents": _first_float(
            _resolve(candidate, decision, ["no_effective_gate_edge_cents"], ["no_effective_gate_edge_cents"])
        ),
        "yes_gate_ev_cents": _first_float(
            _resolve(candidate, decision, ["yes_gate_ev_cents"], ["yes_gate_ev_cents"])
        ),
        "no_gate_ev_cents": _first_float(
            _resolve(candidate, decision, ["no_gate_ev_cents"], ["no_gate_ev_cents"])
        ),
        # 2026-12-21: coinflip exemption cohort stamps (the value is the
        # original veto reason string when the exemption fired, else absent).
        "yes_coinflip_adequate_edge_exempt": _resolve(
            candidate, decision, ["yes_coinflip_adequate_edge_exempt"], ["yes_coinflip_adequate_edge_exempt"]
        ),
        "no_coinflip_adequate_edge_exempt": _resolve(
            candidate, decision, ["no_coinflip_adequate_edge_exempt"], ["no_coinflip_adequate_edge_exempt"]
        ),
        "yes_coinflip_canary_exempt": _resolve(
            candidate, decision, ["yes_coinflip_canary_exempt"], ["yes_coinflip_canary_exempt"]
        ),
        "no_coinflip_canary_exempt": _resolve(
            candidate, decision, ["no_coinflip_canary_exempt"], ["no_coinflip_canary_exempt"]
        ),
        "yes_true_shortfall_cents": _first_float(
            _resolve(candidate, decision, ["yes_true_shortfall_cents"], ["yes_true_shortfall_cents"])
        ),
        "no_true_shortfall_cents": _first_float(
            _resolve(candidate, decision, ["no_true_shortfall_cents"], ["no_true_shortfall_cents"])
        ),
        "yes_fee_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_fee_reserve_cents"], ["yes_fee_reserve_cents"])
        ),
        "no_fee_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_fee_reserve_cents"], ["no_fee_reserve_cents"])
        ),
        "yes_impact_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_impact_reserve_cents"], ["yes_impact_reserve_cents"])
        ),
        "no_impact_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_impact_reserve_cents"], ["no_impact_reserve_cents"])
        ),
        "yes_model_uncertainty_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_model_uncertainty_reserve_cents"], ["yes_model_uncertainty_reserve_cents"])
        ),
        "no_model_uncertainty_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_model_uncertainty_reserve_cents"], ["no_model_uncertainty_reserve_cents"])
        ),
        "yes_adverse_selection_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_adverse_selection_reserve_cents"], ["yes_adverse_selection_reserve_cents"])
        ),
        "no_adverse_selection_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_adverse_selection_reserve_cents"], ["no_adverse_selection_reserve_cents"])
        ),
        # 2026-10-24 (Phase-A ledger): remaining EdgeBreakdown components —
        # entry_fee, exit_cost_reserve, model_risk, policy_giveback,
        # impl_shortfall, edge_bias.  net_edge = gross - Σ(components).
        "yes_entry_fee_cents": _first_float(
            _resolve(candidate, decision, ["yes_entry_fee_cents"], ["yes_entry_fee_cents"])
        ),
        "no_entry_fee_cents": _first_float(
            _resolve(candidate, decision, ["no_entry_fee_cents"], ["no_entry_fee_cents"])
        ),
        "yes_exit_cost_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_exit_cost_reserve_cents"], ["yes_exit_cost_reserve_cents"])
        ),
        "no_exit_cost_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_exit_cost_reserve_cents"], ["no_exit_cost_reserve_cents"])
        ),
        "yes_model_risk_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_model_risk_reserve_cents"], ["yes_model_risk_reserve_cents"])
        ),
        "no_model_risk_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_model_risk_reserve_cents"], ["no_model_risk_reserve_cents"])
        ),
        "yes_policy_giveback_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_policy_giveback_reserve_cents"], ["yes_policy_giveback_reserve_cents"])
        ),
        "no_policy_giveback_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_policy_giveback_reserve_cents"], ["no_policy_giveback_reserve_cents"])
        ),
        "yes_impl_shortfall_reserve_cents": _first_float(
            _resolve(candidate, decision, ["yes_impl_shortfall_reserve_cents"], ["yes_impl_shortfall_reserve_cents"])
        ),
        "no_impl_shortfall_reserve_cents": _first_float(
            _resolve(candidate, decision, ["no_impl_shortfall_reserve_cents"], ["no_impl_shortfall_reserve_cents"])
        ),
        "yes_edge_bias_correction_cents": _first_float(
            _resolve(candidate, decision, ["yes_edge_bias_correction_cents"], ["yes_edge_bias_correction_cents"])
        ),
        "no_edge_bias_correction_cents": _first_float(
            _resolve(candidate, decision, ["no_edge_bias_correction_cents"], ["no_edge_bias_correction_cents"])
        ),
        "order_route": _first_str(
            _resolve(candidate, decision, ["order_route"], ["order_route"])
        ),
        "entry_price_basis": _first_str(
            _resolve(candidate, decision, ["entry_price_basis"], ["entry_price_basis"])
        ),
        "order_would_cross": _resolve(
            candidate, decision, ["order_would_cross"], ["order_would_cross"]
        ),
        "selected_side_best_bid_cents": _first_float(
            _resolve(candidate, decision, ["selected_side_best_bid_cents"], ["selected_side_best_bid_cents"])
        ),
        "selected_side_best_ask_cents": _first_float(
            _resolve(candidate, decision, ["selected_side_best_ask_cents"], ["selected_side_best_ask_cents"])
        ),
        "effective_gate_edge_cents": _first_float(
            _resolve(candidate, decision, ["effective_gate_edge_cents"], ["effective_gate_edge_cents"])
        ),
        "true_shortfall_to_active_requirement_cents": _first_float(
            _resolve(candidate, decision, ["true_shortfall_to_active_requirement_cents"], ["true_shortfall_to_active_requirement_cents"])
        ),
        "edge_gate_bound_source": _first_str(
            _resolve(candidate, decision, ["edge_gate_bound_source"], ["edge_gate_bound_source"])
        ),
        "reject_reason_code": _first_str(
            _resolve(candidate, decision, ["reject_reason_code"], ["reject_reason_code"])
        ),
        # Marginal-band rescue attribution: whether the selection cleared the
        # edge leg only through a bounded slack lane, and which lane owned it
        # (taker marginal band vs the empirical_marginal_maker experiment).
        "marginal_band_rescue": _first_bool(
            _resolve(candidate, decision, ["marginal_band_rescue"], ["marginal_band_rescue"])
        ),
        "empirical_marginal_maker": _first_bool(
            _resolve(candidate, decision, ["empirical_marginal_maker"], ["empirical_marginal_maker"])
        ),
        "marginal_band": _resolve(
            candidate, decision, ["marginal_band"], ["marginal_band"]
        ),
        # Conditional threshold-cell policy (2026-09-30): which cell, if any,
        # supplied the side's required edge; and the lane stamp when the
        # selected side was cell-admitted.
        "yes_thr_cell_id": _first_str(
            _resolve(candidate, decision, ["yes_thr_cell_id"], ["yes_thr_cell_id"])
        ),
        "no_thr_cell_id": _first_str(
            _resolve(candidate, decision, ["no_thr_cell_id"], ["no_thr_cell_id"])
        ),
        "yes_thr_cell_min_ev_cents": _first_float(
            _resolve(candidate, decision, ["yes_thr_cell_min_ev_cents"], ["yes_thr_cell_min_ev_cents"])
        ),
        "no_thr_cell_min_ev_cents": _first_float(
            _resolve(candidate, decision, ["no_thr_cell_min_ev_cents"], ["no_thr_cell_min_ev_cents"])
        ),
        "yes_thr_cell_cap_exhausted": _first_bool(
            _resolve(candidate, decision, ["yes_thr_cell_cap_exhausted"], ["yes_thr_cell_cap_exhausted"])
        ),
        "no_thr_cell_cap_exhausted": _first_bool(
            _resolve(candidate, decision, ["no_thr_cell_cap_exhausted"], ["no_thr_cell_cap_exhausted"])
        ),
        "threshold_cell_id": _first_str(
            _resolve(candidate, decision, ["threshold_cell_id"], ["threshold_cell_id"])
        ),
        # Unambiguous threshold provenance (2026-09-30): the formula's output,
        # the cell's value, the effective enforced threshold, and which source
        # authorized — so a 1.5c cell admission is never attributed to the
        # generic ~6c formula.
        "yes_formula_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["yes_formula_required_edge_cents"], ["yes_formula_required_edge_cents"])
        ),
        "no_formula_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["no_formula_required_edge_cents"], ["no_formula_required_edge_cents"])
        ),
        "yes_cell_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["yes_cell_required_edge_cents"], ["yes_cell_required_edge_cents"])
        ),
        "no_cell_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["no_cell_required_edge_cents"], ["no_cell_required_edge_cents"])
        ),
        "yes_effective_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["yes_effective_required_edge_cents"], ["yes_effective_required_edge_cents"])
        ),
        "no_effective_required_edge_cents": _first_float(
            _resolve(candidate, decision, ["no_effective_required_edge_cents"], ["no_effective_required_edge_cents"])
        ),
        "yes_threshold_source": _first_str(
            _resolve(candidate, decision, ["yes_threshold_source"], ["yes_threshold_source"])
        ),
        "no_threshold_source": _first_str(
            _resolve(candidate, decision, ["no_threshold_source"], ["no_threshold_source"])
        ),
        "yes_thr_cell_miss_reason": _first_str(
            _resolve(candidate, decision, ["yes_thr_cell_miss_reason"], ["yes_thr_cell_miss_reason"])
        ),
        "no_thr_cell_miss_reason": _first_str(
            _resolve(candidate, decision, ["no_thr_cell_miss_reason"], ["no_thr_cell_miss_reason"])
        ),
        # Regime-reject path aliases: when the price band stops the asset
        # before the decision engine runs, the miss reason arrives via
        # _record_signal_rejection kwargs instead of decision.indicators.
        "threshold_cell_miss_yes": _first_str(
            _resolve(candidate, decision, ["threshold_cell_miss_yes"], ["threshold_cell_miss_yes"])
        ),
        "threshold_cell_miss_no": _first_str(
            _resolve(candidate, decision, ["threshold_cell_miss_no"], ["threshold_cell_miss_no"])
        ),
        # Admission owner (2026-09-30): which policy owned each side's
        # admission decision — threshold_cell | evidence_escape | formula |
        # price_band | hard_block — so a rejection names its true blocker
        # instead of an opaque gate conflict.
        "yes_admission_owner": _first_str(
            _resolve(candidate, decision, ["yes_admission_owner"], ["yes_admission_owner"])
        ),
        "yes_admission_decision": _first_str(
            _resolve(candidate, decision, ["yes_admission_decision"], ["yes_admission_decision"])
        ),
        "yes_admission_reason": _first_str(
            _resolve(candidate, decision, ["yes_admission_reason"], ["yes_admission_reason"])
        ),
        "no_admission_owner": _first_str(
            _resolve(candidate, decision, ["no_admission_owner"], ["no_admission_owner"])
        ),
        "no_admission_decision": _first_str(
            _resolve(candidate, decision, ["no_admission_decision"], ["no_admission_decision"])
        ),
        "no_admission_reason": _first_str(
            _resolve(candidate, decision, ["no_admission_reason"], ["no_admission_reason"])
        ),
        "admission_owner": _first_str(
            _resolve(candidate, decision, ["admission_owner"], ["admission_owner"])
        ),
        "admission_decision": _first_str(
            _resolve(candidate, decision, ["admission_decision"], ["admission_decision"])
        ),
        "admission_reason": _first_str(
            _resolve(candidate, decision, ["admission_reason"], ["admission_reason"])
        ),
        # 2026-10-25 (EV-reconciliation): split the gate verdicts — the
        # ordinary formula comparison vs the effective bound that actually
        # authorized the side — plus the measured-cohort identity behind the
        # giveback/impl-shortfall/edge-bias charges.  Without these the
        # emitted row cannot show which bound admitted it or which artifact
        # version produced its reserves.
        "yes_formula_gate_passed": _first_bool(
            _resolve(candidate, decision, ["yes_formula_gate_passed"], ["yes_formula_gate_passed"])
        ),
        "no_formula_gate_passed": _first_bool(
            _resolve(candidate, decision, ["no_formula_gate_passed"], ["no_formula_gate_passed"])
        ),
        "yes_effective_edge_gate_passed": _first_bool(
            _resolve(candidate, decision, ["yes_effective_edge_gate_passed"], ["yes_effective_edge_gate_passed"])
        ),
        "no_effective_edge_gate_passed": _first_bool(
            _resolve(candidate, decision, ["no_effective_edge_gate_passed"], ["no_effective_edge_gate_passed"])
        ),
        "yes_effective_required_source": _first_str(
            _resolve(candidate, decision, ["yes_effective_required_source"], ["yes_effective_required_source"])
        ),
        "no_effective_required_source": _first_str(
            _resolve(candidate, decision, ["no_effective_required_source"], ["no_effective_required_source"])
        ),
        "reserve_snapshot_id": _first_str(
            _resolve(candidate, decision, ["reserve_snapshot_id"], ["reserve_snapshot_id"])
        ),
        "reserve_artifact_hash": _first_str(
            _resolve(candidate, decision, ["reserve_artifact_hash"], ["reserve_artifact_hash"])
        ),
        "reserve_artifact_asof": _first_float(
            _resolve(candidate, decision, ["reserve_artifact_asof"], ["reserve_artifact_asof"])
        ),
        "reserve_estimator_version": _first_str(
            _resolve(candidate, decision, ["reserve_estimator_version"], ["reserve_estimator_version"])
        ),
        "yes_reserve_cohort_key": _first_str(
            _resolve(candidate, decision, ["yes_reserve_cohort_key"], ["yes_reserve_cohort_key"])
        ),
        "no_reserve_cohort_key": _first_str(
            _resolve(candidate, decision, ["no_reserve_cohort_key"], ["no_reserve_cohort_key"])
        ),
        "yes_reserve_cohort_sample_count": _first_str(
            _resolve(candidate, decision, ["yes_reserve_cohort_sample_count"], ["yes_reserve_cohort_sample_count"])
        ),
        "no_reserve_cohort_sample_count": _first_str(
            _resolve(candidate, decision, ["no_reserve_cohort_sample_count"], ["no_reserve_cohort_sample_count"])
        ),
        "yes_evidence_override": _first_str(
            _resolve(candidate, decision, ["yes_evidence_override"], ["yes_evidence_override"])
        ),
        "no_evidence_override": _first_str(
            _resolve(candidate, decision, ["no_evidence_override"], ["no_evidence_override"])
        ),
        "yes_evidence_override_denied": _first_str(
            _resolve(candidate, decision, ["yes_evidence_override_denied"], ["yes_evidence_override_denied"])
        ),
        "no_evidence_override_denied": _first_str(
            _resolve(candidate, decision, ["no_evidence_override_denied"], ["no_evidence_override_denied"])
        ),
        "yes_thr_cell_block_reason": _first_str(
            _resolve(candidate, decision, ["yes_thr_cell_block_reason"], ["yes_thr_cell_block_reason"])
        ),
        "no_thr_cell_block_reason": _first_str(
            _resolve(candidate, decision, ["no_thr_cell_block_reason"], ["no_thr_cell_block_reason"])
        ),
        # Empirical price-calibration overlay: cell provenance, mode, and the
        # price-adjusted LCB used by the economics/tail gates (2026-10-04).
        "epc_mode": _first_str(
            _resolve(candidate, decision, ["epc_mode"], ["epc_mode"])
        ),
        "yes_epc_applied": _first_bool(
            _resolve(candidate, decision, ["yes_epc_applied"], ["yes_epc_applied"])
        ),
        "no_epc_applied": _first_bool(
            _resolve(candidate, decision, ["no_epc_applied"], ["no_epc_applied"])
        ),
        "yes_epc_cell": _first_str(
            _resolve(candidate, decision, ["yes_epc_cell"], ["yes_epc_cell"])
        ),
        "no_epc_cell": _first_str(
            _resolve(candidate, decision, ["no_epc_cell"], ["no_epc_cell"])
        ),
        "yes_epc_adj_lcb_cents": _first_float(
            _resolve(candidate, decision, ["yes_epc_adj_lcb_cents"], ["yes_epc_adj_lcb_cents"])
        ),
        "no_epc_adj_lcb_cents": _first_float(
            _resolve(candidate, decision, ["no_epc_adj_lcb_cents"], ["no_epc_adj_lcb_cents"])
        ),
        "yes_epc_eff_edge_cents": _first_float(
            _resolve(candidate, decision, ["yes_epc_eff_edge_cents"], ["yes_epc_eff_edge_cents"])
        ),
        "no_epc_eff_edge_cents": _first_float(
            _resolve(candidate, decision, ["no_epc_eff_edge_cents"], ["no_epc_eff_edge_cents"])
        ),
        "yes_eligible": _first_bool(
            _resolve(candidate, decision, ["yes_eligible", "yes_qualifies"], ["yes_eligible", "yes_qualifies"])
        ),
        "no_eligible": _first_bool(
            _resolve(candidate, decision, ["no_eligible", "no_qualifies"], ["no_eligible", "no_qualifies"])
        ),
        "yes_block": _first_str(
            _resolve(candidate, decision, ["yes_block"], ["yes_block"])
        ),
        "no_block": _first_str(
            _resolve(candidate, decision, ["no_block"], ["no_block"])
        ),
        "market_anchor_weight": _first_float(
            _resolve(candidate, decision, ["market_anchor_weight"], ["market_anchor_weight"])
        ),
        "walkforward_cal_applied": _first_bool(
            _resolve(candidate, decision, ["walkforward_cal_applied"], ["walkforward_cal_applied"])
        ),
        "regime_reject_cause": _first_str(
            _resolve(candidate, decision, ["regime_reject_cause"], ["regime_reject_cause"])
        ),
        # Cell-aware evidence policy (cell_aware_v1): per-side evidence
        # decision detail — cell key, hierarchy level used, decayed effective
        # n, posterior mean/LCB, LCB net EV, sparse uplift, hard-block flag.
        "evidence_policy_version": _first_str(
            _resolve(candidate, decision, ["evidence_policy_version"], ["evidence_policy_version"])
        ),
        "decision_lane": _first_str(
            _resolve(candidate, decision, ["decision_lane"], ["decision_lane"])
        ),
        "evidence_yes": _resolve(candidate, decision, ["evidence_yes"], ["evidence_yes"]),
        "evidence_no": _resolve(candidate, decision, ["evidence_no"], ["evidence_no"]),
        # Model vs market
        "selected_side": _side,
        "model_p_yes": _p_yes,
        "model_p_no": _p_no,
        "model_prob_selected": _model_prob,
        "market_p_selected": _market_p,
        "raw_edge_cents": _raw_edge_cents,
        # Economics
        "entry_fee_cents": _entry_fee_cents,
        "expected_entry_impact_cents": _resolve(candidate, decision, ["expected_entry_impact_cents"], ["expected_entry_impact_cents"]),
        "exit_fee_reserve_cents": _resolve(candidate, decision, ["exit_fee_reserve_cents"], ["exit_fee_reserve_cents"]),
        "exit_impact_reserve_cents": _resolve(candidate, decision, ["exit_impact_reserve_cents"], ["exit_impact_reserve_cents"]),
        "uncertainty_buffer_cents": _resolve(candidate, decision, ["uncertainty_buffer_cents"], ["uncertainty_buffer_cents"]),
        "slippage_guard_cents": _resolve(candidate, decision, ["slippage_guard_cents"], ["slippage_guard_cents"]),
        "all_in_cost_cents": _resolve(candidate, decision, ["all_in_cost_cents"], ["all_in_cost_cents"]),
        "robust_ev_cents": _resolve(candidate, decision, ["robust_ev_cents"], ["robust_ev_cents"]),
        "ev_net_cents": _resolve(candidate, decision, ["ev_net_cents"], ["ev_net_cents"]),
        "edge_pct": _resolve(candidate, decision, ["edge_pct"], ["edge_pct"]),
        "capped_edge_pct": _resolve(candidate, decision, ["capped_edge_pct"], ["capped_edge_pct"]),
        # Signal indicators
        "velocity": _resolve(candidate, decision, ["velocity"], ["velocity"]),
        "velocity_source": _first_str(
            _resolve(candidate, decision, ["velocity_source"], ["velocity_source"])
        ),
        "velocity_age_ms": _first_float(
            _resolve(candidate, decision, ["velocity_age_ms"], ["velocity_age_ms"])
        ),
        "velocity_threshold": _resolve(candidate, decision, ["velocity_threshold"], ["velocity_threshold"]),
        "spot_price": _spot_price,
        "rti_value": _first_float(
            _resolve(candidate, decision, ["rti_value"], ["rti_value"])
        ),
        "rti_age_ms": _first_float(
            _resolve(candidate, decision, ["rti_age_ms"], ["rti_age_ms"])
        ),
        "rti_returns": _resolve(candidate, decision, ["rti_returns"], ["rti_returns"]) or {},
        "feature_age_ms": _first_float(
            _resolve(candidate, decision, ["feature_age_ms"], ["feature_age_ms"])
        ),
        "feature_valid": _first_bool(
            _resolve(candidate, decision, ["feature_valid"], ["feature_valid"])
        ),
        "feature_missing_reasons": _resolve(candidate, decision, ["feature_missing_reasons"], ["feature_missing_reasons"]) or [],
        "macd_histogram": _resolve(candidate, decision, ["macd_histogram"], ["macd_histogram"]),
        "macd_hist_pct": _resolve(candidate, decision, ["macd_hist_pct"], ["macd_hist_pct"]),
        "base_edge_yes": _resolve(candidate, decision, ["base_edge_yes"], ["base_edge_yes"]),
        "macd_edge_component_yes": _resolve(candidate, decision, ["macd_edge_component_yes"], ["macd_edge_component_yes"]),
        "edge_yes_pct": _resolve(candidate, decision, ["edge_yes_pct"], ["edge_yes_pct"]),
        "base_edge_no": _resolve(candidate, decision, ["base_edge_no"], ["base_edge_no"]),
        "macd_edge_component_no": _resolve(candidate, decision, ["macd_edge_component_no"], ["macd_edge_component_no"]),
        "edge_no_pct": _resolve(candidate, decision, ["edge_no_pct"], ["edge_no_pct"]),
        "rsi": _resolve(candidate, decision, ["rsi"], ["rsi"]),
        "fvg_direction": _resolve(candidate, decision, ["fvg_direction"], ["fvg_direction"]),
        "fvg_confidence": _resolve(candidate, decision, ["fvg_confidence"], ["fvg_confidence"]),
        "fvg_active": _resolve(candidate, decision, ["fvg_active"], ["fvg_active"]),
        "fvg_fill_signal": _resolve(candidate, decision, ["fvg_fill_signal"], ["fvg_fill_signal"]),
        "fvg_size": _resolve(candidate, decision, ["fvg_size"], ["fvg_size"]),
        "fvg_distance_to_fill": _resolve(candidate, decision, ["fvg_distance_to_fill"], ["fvg_distance_to_fill"]),
        "fvg_delta": _resolve(candidate, decision, ["fvg_delta"], ["fvg_delta"]),
        "fvg_price_source": _resolve(candidate, decision, ["fvg_price_source"], ["fvg_price_source"]),
        "fvg_price_staleness_ms": _resolve(candidate, decision, ["fvg_price_staleness_ms"], ["fvg_price_staleness_ms"]),
        "fvg_influenced": _resolve(candidate, decision, ["fvg_influenced"], ["fvg_influenced"]),
        "fvg_size_scale": _resolve(candidate, decision, ["fvg_size_scale"], ["fvg_size_scale"]),
        "order_book_imbalance": _resolve(candidate, decision, ["order_book_imbalance"], ["order_book_imbalance"]),
        # Microstructure features (additive telemetry, gated in live)
        "microstructure_delta_pp": _first_float(
            _resolve(candidate, decision, ["microstructure_delta_pp"], ["microstructure_delta_pp"])
        ),
        "microstructure_book_delta_pp": _first_float(
            _resolve(candidate, decision, ["microstructure_book_delta_pp"], ["microstructure_book_delta_pp"])
        ),
        "microstructure_cross_delta_pp": _first_float(
            _resolve(candidate, decision, ["microstructure_cross_delta_pp"], ["microstructure_cross_delta_pp"])
        ),
        "microstructure_yes_edge_pp": _first_float(
            _resolve(candidate, decision, ["microstructure_yes_edge_pp"], ["microstructure_yes_edge_pp"])
        ),
        "microstructure_no_edge_pp": _first_float(
            _resolve(candidate, decision, ["microstructure_no_edge_pp"], ["microstructure_no_edge_pp"])
        ),
        "microstructure_yes_book_imbalance": None,
        "microstructure_no_book_imbalance": None,
        "microstructure_yes_ofi": None,
        "microstructure_no_ofi": None,
        "microstructure_yes_spread_cents": None,
        "microstructure_no_spread_cents": None,
        "microstructure_btc_log_return": None,
        # Gate outcomes
        "signal_generated": bool((waterfall.get("stages", {}).get("signal_generated") or {}).get("status", False)),
        "candidate_generated": candidate is not None,
        "rejection_stage": _classify_rejection(waterfall, str(rejection_reason or "")),
        "rejection_reason": rejection_reason or None,
        "candidate_rank": candidate_rank,
        "allocator_rank": allocator_rank,
        "allocator_selected": allocator_selected,
        "allocator_note": allocator_note or None,
        # Provenance / intent (new fields, backward-compatible)
        "settlement_reference": _resolve(candidate, decision, ["settlement_reference"], ["settlement_reference"]),
        "data_state": _resolve(candidate, decision, ["data_state"], ["data_state"]),
        "regime_label": _first_str(
            _resolve(candidate, decision, ["regime_label", "regime"], ["regime", "regime_label"]),
        ),
        "regime_probability": _first_float(
            _resolve(candidate, decision, ["regime_probability"], ["regime_probability"]),
        ),
        "confidence_valid": _first_bool(
            _resolve(candidate, decision, ["confidence_valid"], ["confidence_valid"]),
        ),
        "confidence_source": _first_str(
            _resolve(candidate, decision, ["confidence_source"], ["confidence_source"]),
        ),
        "confidence_reasons": _resolve(candidate, decision, ["confidence_reasons"], ["confidence_reasons"]) or [],
        "selected_outcome_price_cents": _first_float(
            _resolve(candidate, decision, ["selected_outcome_price", "price_cents"], ["selected_outcome_price", "price_cents"]),
        ),
        "gross_edge_cents": _first_float(
            _resolve(candidate, decision, ["gross_edge_cents"], ["gross_edge_cents"]),
        ),
        "net_edge_cents": _first_float(
            _resolve(candidate, decision, ["net_edge_cents"], ["net_edge_cents"]),
        ),
        "thesis_side": _first_str(
            _resolve(candidate, decision, ["thesis_side"], ["thesis_side"]),
        ),
        "strategy_intent": _first_str(
            _resolve(candidate, decision, ["strategy_intent"], ["strategy_intent"]),
        ),
        "rationale": _first_str(
            _resolve(candidate, decision, ["rationale"], ["rationale"]),
        ),
    }

    # Flatten microstructure feature dictionaries when present.
    _yes_features = _resolve(candidate, decision, ["microstructure_yes_features"], ["microstructure_yes_features"]) or {}
    _no_features = _resolve(candidate, decision, ["microstructure_no_features"], ["microstructure_no_features"]) or {}
    if isinstance(_yes_features, dict):
        record["microstructure_yes_book_imbalance"] = _first_float(_yes_features.get("book_imbalance"))
        record["microstructure_yes_ofi"] = _first_float(_yes_features.get("ofi"))
        record["microstructure_yes_spread_cents"] = _first_float(_yes_features.get("spread_cents"))
    if isinstance(_no_features, dict):
        record["microstructure_no_book_imbalance"] = _first_float(_no_features.get("book_imbalance"))
        record["microstructure_no_ofi"] = _first_float(_no_features.get("ofi"))
        record["microstructure_no_spread_cents"] = _first_float(_no_features.get("spread_cents"))
    record["microstructure_btc_log_return"] = _first_float(
        _resolve(candidate, decision, ["microstructure_btc_log_return"], ["microstructure_btc_log_return"])
    )

    # 2026-09-30: canonical audit surface — proves a terminal code came from
    # the shared policy applied to per-market inputs, not asset branches.
    # Identical field set for every asset (BTC/ETH/SOL/XRP/DOGE).
    for _k in (
        "policy_id", "policy_path", "tte_policy_id",
        "yes_price_band", "no_price_band",
        "yes_price_band_rule_id", "no_price_band_rule_id",
        "yes_min_tte_s", "no_min_tte_s", "min_entry_tte_seconds",
        "yes_real_depth", "no_real_depth",
        "shadow_yes_ev_cents", "shadow_no_ev_cents",
        "shadow_selected_side", "shadow_p_source",
        "regime_reject_cause", "yes_regime_no_tte", "no_regime_no_tte",
        # Self-explanatory band rejection + book-source provenance.
        "yes_price_band_lo", "yes_price_band_hi", "yes_price_band_reason",
        "no_price_band_lo", "no_price_band_hi", "no_price_band_reason",
        "quote_owner", "book_source_degraded", "book_source_reserve_cents",
    ):
        record[_k] = _resolve(candidate, decision, [_k], [_k])

    # Every terminal decision carries the shared pipeline's policy provenance —
    # per-market inputs vary, the policy object does not.
    if record.get("policy_id") is None:
        record["policy_id"] = "crypto_15m_common_v1"
    if record.get("policy_path") is None:
        record["policy_path"] = "crypto_15m_common_v1"
    if record.get("tte_policy_id") is None:
        record["tte_policy_id"] = "market_regime_v1:per_band_tte_floor"

    return sanitize(record)


def format_scorecard(cycle_id: int, records: List[Dict[str, Any]]) -> str:
    """Render the compact per-cycle DECISION-SCORECARD line."""
    parts = [f"DECISION-SCORECARD cycle={cycle_id}"]
    for r in records:
        asset = r.get("asset", "?")
        if r.get("allocator_selected"):
            status = (
                f"PASS | robust_ev={_fmt_ev(r.get('robust_ev_cents'))} "
                f"| rank={r.get('allocator_rank')} | selected"
            )
        elif r.get("candidate_generated") and r.get("rejection_stage") == "allocator_loss":
            status = (
                f"REJECT | allocator_loss | robust_ev={_fmt_ev(r.get('robust_ev_cents'))} "
                f"| candidate_rank={r.get('candidate_rank')}"
            )
        elif not r.get("market_available"):
            status = f"REJECT | {r.get('rejection_stage')} | {r.get('rejection_reason') or 'market_unavailable'}"
        else:
            best_side = r.get("best_executable_side") or r.get("selected_side") or "-"
            best_ev = r.get("best_executable_ev_cents")
            if best_ev is None:
                best_ev = r.get("ev_net_cents")
            sel = str(best_side).lower()
            best_thr = _first_float(
                r.get(f"{sel}_effective_gate_edge_cents"),
                r.get(f"{sel}_effective_required_edge_cents"),
                r.get(f"required_edge_{sel}_cents"),
                r.get("best_required_edge_cents"),
            )
            shortfall = _first_float(
                r.get(f"{sel}_true_shortfall_cents"),
                (
                    max(0.0, best_thr - float(best_ev))
                    if best_ev is not None and best_thr is not None
                    else None
                ),
                r.get("edge_shortfall_cents"),
            )
            code = r.get("terminal_code") or r.get("rejection_reason") or r.get("rejection_stage") or "no_candidate"
            ev_txt = "-" if best_ev is None else f"{float(best_ev):+.2f}c"
            thr_txt = "-" if best_thr is None else f"{float(best_thr):+.2f}c"
            short_txt = "-" if shortfall is None else f"{float(shortfall):.2f}c"
            reason = r.get("rejection_reason")
            detail = f" ({reason})" if reason and reason != code else ""
            status = (
                f"REJECT | best={str(best_side).upper()} ev={ev_txt} "
                f"thr={thr_txt} short={short_txt} -> {code}{detail}"
            )
        parts.append(f"{asset}: {status}")
    return "\n".join(parts)


def _fmt_prob(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value) * 100:.0f}c"
    except (TypeError, ValueError):
        return "-"


def _fmt_ev(value: Any) -> str:
    if value is None:
        return "-"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"{v:+.0f}c"


def _validate_record_invariants(record: Dict[str, Any]) -> List[str]:
    """Check the terminal-code / economics invariants on a decision record.

    Returns a list of violation strings (empty when clean).  These are the
    cross-field identities that make a terminal code trustworthy:
    best_ev == max(side EVs), shortfall == threshold - best_ev, and the
    terminal code must agree with the economics it claims to summarize.
    """
    violations: List[str] = []
    if record.get("type") != "decision_record":
        return violations
    best_ev = record.get("best_executable_ev_cents")
    yes_ev = record.get("yes_ev_net_cents")
    no_ev = record.get("no_ev_net_cents")
    thr = record.get("best_required_edge_cents")
    shortfall = record.get("edge_shortfall_cents")
    code = record.get("terminal_code")
    # Only economics-evaluated records can be checked; domain exclusions
    # (band/TTE/book/spot) legitimately carry no side EVs.
    economics_evaluated = yes_ev is not None or no_ev is not None
    if not economics_evaluated:
        return violations
    try:
        # 2026-10-16: resolve the bound of the side that produced best_ev —
        # best_required_edge_cents is the cross-side MINIMUM, so comparing
        # the best side's EV/shortfall against it false-positives whenever
        # the two sides carry different bounds (observed: best_ev=4.70 vs
        # thr=2.0 flagged while the yes-side bound was really 8c).
        best_side: Optional[str] = None
        bound: Optional[float] = None
        if yes_ev is not None and no_ev is not None:
            best_side = "yes" if float(yes_ev) >= float(no_ev) else "no"
            for _k in (
                f"{best_side}_effective_required_edge_cents",
                f"{best_side}_route_required_edge_cents",
                f"{best_side}_cell_required_edge_cents",
                f"{best_side}_formula_required_edge_cents",
                f"required_edge_{best_side}_cents",
            ):
                _bv = record.get(_k)
                if _bv is not None:
                    try:
                        bound = float(_bv)
                        break
                    except (TypeError, ValueError):
                        continue
        if bound is None:
            bound = float(thr) if thr is not None else None
        if best_side is None:
            best_side = "yes" if yes_ev is not None else "no"
        if best_ev is not None and yes_ev is not None and no_ev is not None:
            if abs(float(best_ev) - max(float(yes_ev), float(no_ev))) > 0.51:
                violations.append(
                    f"best_executable_ev_cents={best_ev} != max(yes,no)= "
                    f"{max(float(yes_ev), float(no_ev))}"
                )
        # 2026-11-06 (admitting-authority surface): when the record carries
        # the post-mutation route economics — the EV and bound the admitting
        # gate actually compared — check that enforced identity instead of
        # the generic cross-side shortfall, which mixes price bases and
        # false-flagged every bounded-lane emit (observed 2026-11-06: DOGE
        # pinned_fav maker entry flagged with shortfall=2.83 vs bound=-12).
        gate_ev = record.get(f"{best_side}_gate_ev_cents")
        route_bound = record.get(f"{best_side}_route_required_edge_cents")
        true_short = record.get(f"{best_side}_true_shortfall_cents")
        # 2026-11-17: the producer computes ``true_shortfall`` against the
        # *enforced* bound — ``effective_gate_edge`` (post-slack, or the
        # lane-floor substitution for pinned_fav/drift/cheap_no admissions) —
        # not the pre-slack ``route_required_edge``.  Comparing against the
        # route bound false-flagged every slackened or lane-admitted reject
        # (observed live: ETH/DOGE NO_POSITIVE_EXECUTABLE_EDGE records where
        # effective_gate_edge=-12 lane floor vs route_bound=+2.68).  Prefer the
        # enforced bound; fall back to the route bound for older records.
        enforced_bound = record.get(f"{best_side}_effective_gate_edge_cents")
        if enforced_bound is None:
            enforced_bound = route_bound
        if gate_ev is not None and enforced_bound is not None:
            if true_short is not None and abs(
                float(true_short)
                - max(0.0, float(enforced_bound) - float(gate_ev))
            ) > 0.51:
                violations.append(
                    f"{best_side}_true_shortfall={true_short} != "
                    f"enforced_bound({enforced_bound}) - gate_ev({gate_ev})"
                )
            if code == "CANDIDATE_EMITTED":
                # Canary lanes intentionally admit positive-edge probes below
                # the route/formula bound; their enforced admission authority
                # is the lane floor stamped in effective_required_edge.  The
                # route-comparison bound remains in effective_gate_edge for
                # shortfall diagnostics, so using it here false-flags every
                # valid canary emit (observed live 2026-12-22, DOGE NO@14).
                emission_bound = enforced_bound
                lane = str(record.get("decision_lane") or record.get("entry_lane") or "")
                if lane in ("canary_taker", "canary_maker"):
                    lane_floor = record.get(f"{best_side}_effective_required_edge_cents")
                    if lane_floor is not None:
                        emission_bound = lane_floor
                if float(gate_ev) < float(emission_bound) - 0.51:
                    violations.append(
                        f"CANDIDATE_EMITTED but gate_ev={gate_ev} < "
                        f"enforced_bound={emission_bound} (side={best_side})"
                    )
        elif best_ev is not None and bound is not None and shortfall is not None:
            if abs(float(shortfall) - max(0.0, bound - float(best_ev))) > 0.51:
                violations.append(
                    f"edge_shortfall_cents={shortfall} != "
                    f"side_bound({bound}) - best_ev({best_ev})"
                )
        if code == "NO_POSITIVE_EXECUTABLE_EDGE" and best_ev is not None:
            # 2026-11-19: cost_basis_override_* deliberately assigns this
            # code when the candidate clears the dynamic edge bound but the
            # stricter all-in cost-basis probability floor vetoes it —
            # best_executable_ev_cents is measured on the dynamic reserve
            # stack, so a positive value here is expected, not a mislabel
            # (observed live: XRP +0.45..+3.47c flagged as invariant spam).
            _rr = str(record.get("rejection_reason") or "")
            if float(best_ev) > 0.05 and not _rr.startswith("cost_basis_override"):
                violations.append(
                    f"NO_POSITIVE_EXECUTABLE_EDGE but best_ev={best_ev} > 0"
                )
        if code == "EDGE_BELOW_DYNAMIC_THRESHOLD":
            # 2026-10-16: a negative best_ev under this code is NOT a
            # violation — deep-ITM lanes carry negative bounds, so
            # ev=-3.9c below bound=-3.0c is a true below-threshold
            # rejection (observed as steady live false-positive spam).
            if (
                best_ev is not None
                and bound is not None
                and float(best_ev) >= float(bound) + 0.51
            ):
                violations.append(
                    f"EDGE_BELOW_DYNAMIC_THRESHOLD but best_ev={best_ev} "
                    f">= side_bound={bound} (side={best_side})"
                )
    except (TypeError, ValueError):
        pass
    return violations


def emit_cycle(
    cycle_id: int,
    records: List[Dict[str, Any]],
    extra: Optional[Dict[str, Any]] = None,
) -> bool:
    """Write per-asset decision records and the cycle scorecard. Non-fatal.

    Returns True if all writes succeeded. Any failure increments a counter,
    logs a rate-limited warning, and never propagates.
    """
    global _write_failures, _warned_failures
    if not telemetry_enabled():
        return True
    try:
        writer = _get_writer()
        scorecard = format_scorecard(cycle_id, records)
        logger.info("%s", scorecard)
        ok = True
        for record in records:
            for _v in _validate_record_invariants(record):
                logger.warning(
                    "[TELEMETRY-INVARIANT] asset=%s ticker=%s code=%s violation=%s",
                    record.get("asset"), record.get("ticker"),
                    record.get("terminal_code"), _v,
                )
            ok = writer.append(sanitize(record)) and ok
        scorecard_record = {
            "type": "decision_scorecard",
            "schema_version": DECISION_TELEMETRY_SCHEMA_VERSION,
            "run_id": RUN_ID,
            "event_ts_utc": datetime.utcnow().isoformat() + "Z",
            "cycle_id": cycle_id,
            "scorecard": scorecard,
        }
        if extra:
            scorecard_record.update(sanitize(extra))
        ok = writer.append(scorecard_record) and ok
        if not ok:
            _write_failures += 1
            if _write_failures - _warned_failures >= 1:
                logger.warning(
                    "[DECISION-TELEMETRY] write failure(s)=%d; continuing without telemetry",
                    _write_failures,
                )
                _warned_failures = _write_failures
        return ok
    except Exception as exc:  # pragma: no cover - defensive
        _write_failures += 1
        logger.warning("[DECISION-TELEMETRY] emit failed (non-fatal): %s", exc)
        return False


def stats() -> Dict[str, Any]:
    return {
        "enabled": telemetry_enabled(),
        "run_id": RUN_ID,
        "write_failures": _write_failures,
        "path": os.environ.get("MERID_DECISION_TELEMETRY_PATH", _DEFAULT_PATH),
    }
