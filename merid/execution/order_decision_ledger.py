"""Order decision ledger: durable, append-only record of every trade decision.

The ledger is written before an order is submitted (the decision-time snapshot)
and is appended to as the order is submitted, filled, marked out, and exited.
The event log is JSONL under ``logs/order_decisions/`` and is fsync'd before
returning so the record survives a process crash.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from merid.prediction.trade_decision import TradeDecision

from utils.logger import get_logger

from merid.config.live_config import get_resolved_live_config
from merid.execution.order_decision_schema import (
    ExitEvent,
    FillEvent,
    MarkoutEvent,
    OrderDecisionRecord,
)

logger = get_logger("merid.execution.order_decision_ledger")


# fsync'd append lock.
_ledger_lock = threading.Lock()


def _is_test_context() -> bool:
    """Detect pytest/test runtime so tests read back events synchronously."""
    return (
        "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("MERID_ENV", "").lower() in ("test", "ci")
    )


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _default_log_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "logs" / "order_decisions"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _log_max_bytes() -> int:
    """Size cap for the active order-decision JSONL file.

    The active production file grew past 20GB by 2026-12-17.  Every event
    append then paid the cost of opening/fsyncing a huge shared file on the
    production spindle and intermittently failed with Windows EINVAL.  Keep
    the active file bounded; rotated files remain available for forensics.
    A non-positive value disables rotation (operator escape hatch only).
    """
    return _env_int("MERID_ORDER_DECISION_LOG_MAX_BYTES", 256 * 1024 * 1024)


def _log_backup_count() -> int:
    # Bounded retention.  The SQLite audit/fill ledgers are authoritative;
    # this JSONL file is forensic redundancy, not a second system of record.
    return max(0, _env_int("MERID_ORDER_DECISION_LOG_BACKUPS", 8))


def _rotation_check_interval_s() -> float:
    try:
        return max(
            0.0,
            float(os.environ.get("MERID_ORDER_DECISION_ROTATE_CHECK_S", "5")),
        )
    except (TypeError, ValueError):
        return 5.0


def _decimal_or_none(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except Exception:
        return None


class OrderDecisionLedger:
    """In-memory index + durable JSONL event log for order decisions."""

    def __init__(self, log_dir: Optional[Path] = None) -> None:
        self.log_dir = log_dir or _default_log_dir()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._records: Dict[str, OrderDecisionRecord] = {}
        self._log_file = self.log_dir / "order_decisions.jsonl"
        self._last_rotation_check = 0.0
        # Rotate a pre-existing oversized active file before the writer starts.
        # This is best-effort: a transient Windows share/lock failure must not
        # disable decision telemetry or order submission.
        try:
            self._rotate_oversize_log()
        except Exception as exc:
            logger.warning("[ORDER-DECISION-LEDGER] startup rotation failed: %s", exc)
        # File-append offload: _append_event used to open+dumps+fsync on the
        # caller's thread — including the asyncio event loop, where bursts of
        # per-candidate events starved the loop (faulthandler samples).
        # Events now queue FIFO to a daemon writer that preserves ordering and
        # still flushes+fsyncs each record; the crash-loss window shrinks to
        # the writer's drain tail.
        self._write_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._writer_thread: Optional[threading.Thread] = None
        self._writer_started = False

    def start(self, record: OrderDecisionRecord) -> None:
        """Write the initial decision-time snapshot.

        Raises ``ValueError`` if the decision_id already exists in this
        process, because every decision must have a single originating record.
        """
        if record.decision_id in self._records:
            raise ValueError(f"decision_id {record.decision_id} already started")

        if record.timestamp_utc is None:
            record.timestamp_utc = _now_utc()

        # Resolve the current live config and build SHA if not already set.
        try:
            resolved = get_resolved_live_config(allow_unresolved=True)
            if resolved and resolved.resolved:
                if record.config_hash is None:
                    record.config_hash = resolved.config_hash
                if record.build_sha is None:
                    # Build SHA is the git commit of the running code, distinct from
                    # the config hash.  Fall back to env, then config hash only if
                    # nothing else is available.
                    record.build_sha = (
                        getattr(resolved, "build_sha", None)
                        or os.environ.get("MERID_BUILD_SHA")
                        or resolved.config_hash
                    )
        except Exception:
            pass

        self._records[record.decision_id] = record
        self._append_event(record.decision_id, "start", record.to_dict())

    def record_submission(
        self,
        decision_id: str,
        *,
        entry_mode: str = "unknown",
        submitted_price_cents: Optional[float] = None,
        intended_qty_cc: Optional[int] = None,
        client_order_id: Optional[str] = None,
        order_id: Optional[str] = None,
        intent_id: Optional[str] = None,
    ) -> None:
        """Append an order submission to the decision record."""
        record = self._get_record(decision_id)
        if entry_mode:
            record.entry_mode = entry_mode  # type: ignore[assignment]
        if submitted_price_cents is not None:
            record.submitted_price_cents = submitted_price_cents
        if intended_qty_cc is not None:
            record.intended_qty_cc = intended_qty_cc
        if client_order_id is not None:
            record.client_order_id = client_order_id
        if order_id is not None:
            record.order_id = order_id
        if intent_id is not None:
            record.intent_id = intent_id
        record.order_status = "submitted"
        try:
            from merid.execution.decision_audit_ledger import get_decision_audit_ledger
            from functools import partial as _partial

            _audit = get_decision_audit_ledger()
            _audit.submit_write(
                _partial(
                    _audit.record_outcome,
                    decision_id=decision_id,
                    order_intent_id=intent_id,
                    exchange_order_id=order_id,
                ),
                priority="high",
            )
        except Exception as audit_exc:
            logger.warning("[ORDER-DECISION-LEDGER] audit record submission failed: %s", audit_exc)
        self._append_event(decision_id, "submission", {
            "entry_mode": record.entry_mode,
            "submitted_price_cents": record.submitted_price_cents,
            "intended_qty_cc": record.intended_qty_cc,
            "client_order_id": record.client_order_id,
            "order_id": record.order_id,
            "intent_id": record.intent_id,
            "ts": time.time(),
        })

    def record_terminal(
        self,
        decision_id: str,
        status: str,
        reason: Optional[str] = None,
    ) -> None:
        """Append a terminal order outcome (unfilled, rejected, canceled, etc.)."""
        record = self._get_record(decision_id)
        record.order_status = status
        self._append_event(decision_id, "terminal", {
            "status": status,
            "reason": reason,
            "ts": time.time(),
        })

    def record_fill(self, decision_id: str, fill: FillEvent) -> None:
        """Append a fill to the decision record."""
        record = self._get_record(decision_id)
        record.fills.append(fill)
        record.filled_qty_cc = sum(f.qty_cc for f in record.fills)
        record.fill_latency_ms = fill.latency_ms
        if record.order_status in ("decided", "submitted"):
            record.order_status = "filled"
        if record.client_order_id is None:
            record.client_order_id = fill.client_order_id
        if record.order_id is None:
            record.order_id = fill.order_id
        try:
            from merid.execution.decision_audit_ledger import get_decision_audit_ledger

            # record_entry_fill converts the venue-leg price into selected-side
            # space (a sell-YES@46 fill is a NO@54 entry) and is fail-closed
            # when the fill direction cannot be verified against the decision.
            # Offloaded: its bool result is not consumed here and the sqlite
            # write must not stall the caller's thread.
            from functools import partial as _partial

            _audit = get_decision_audit_ledger()
            _audit.submit_write(
                _partial(
                    _audit.record_entry_fill,
                    decision_id=decision_id,
                    fill_id=fill.fill_id,
                    exchange_order_id=fill.order_id,
                    execution_outcome_side=fill.side,
                    execution_action=fill.action,
                    execution_price_cents=fill.price_cents,
                    entry_fee_cents=float(fill.fee_cents),
                ),
                priority="high",
            )
        except Exception as audit_exc:
            logger.warning("[ORDER-DECISION-LEDGER] audit record fill failed: %s", audit_exc)
        self._append_event(decision_id, "fill", fill.__dict__)

    def record_markout(self, decision_id: str, markout: MarkoutEvent) -> None:
        """Append a markout observation to the decision record."""
        record = self._get_record(decision_id)
        record.markouts.append(markout)
        horizon = markout.horizon_s
        pnl = _decimal_or_none(markout.pnl_cents)
        if pnl is not None:
            if horizon == 1:
                record.markout_pnl_1s = pnl
            elif horizon == 5:
                record.markout_pnl_5s = pnl
            elif horizon == 15:
                record.markout_pnl_15s = pnl
            elif horizon == 30:
                record.markout_pnl_30s = pnl
            elif horizon == 60:
                record.markout_pnl_60s = pnl
        self._append_event(decision_id, "markout", markout.__dict__)

    def record_exit(
        self,
        decision_id: str,
        exit: ExitEvent,
        *,
        realized_pnl_cents: Optional[float] = None,
    ) -> None:
        """Append an exit to the decision record and update realized P&L."""
        record = self._get_record(decision_id)
        record.exits.append(exit)
        if exit.stop_candidate_id:
            record.stop_candidate_id = exit.stop_candidate_id
        if realized_pnl_cents is not None:
            record.realized_pnl_cents = realized_pnl_cents
            exit.realized_pnl_cents = realized_pnl_cents
        record.order_status = "exited"
        try:
            from merid.execution.decision_audit_ledger import get_decision_audit_ledger

            from functools import partial as _partial

            _audit = get_decision_audit_ledger()
            _audit.submit_write(
                _partial(
                    _audit.record_outcome,
                    decision_id=decision_id,
                    actual_exit_price_cents=exit.exit_price_cents,
                    realized_net_pnl_cents=float(realized_pnl_cents) if realized_pnl_cents is not None else None,
                ),
                priority="high",
            )
        except Exception as audit_exc:
            logger.warning("[ORDER-DECISION-LEDGER] audit record exit failed: %s", audit_exc)
        # 2026-09-30: attribute realized exit PnL to the admitting cell lane
        # (decision -> cell binding was recorded at submission).  Threshold
        # cells and current-build provisional cells keep separate windows.
        if realized_pnl_cents is not None:
            try:
                from merid.prediction.threshold_cells import record_cell_settlement
                from merid.prediction.current_build_provisional import (
                    record_provisional_settlement,
                )

                record_cell_settlement(
                    decision_id=decision_id,
                    net_pnl_cents=float(realized_pnl_cents),
                )
                record_provisional_settlement(
                    decision_id=decision_id,
                    net_pnl_cents=float(realized_pnl_cents),
                )
            except Exception:
                pass
        self._append_event(decision_id, "exit", exit.__dict__)

    def get(self, decision_id: str) -> Optional[OrderDecisionRecord]:
        """Return the materialized record for ``decision_id`` if known."""
        return self._records.get(decision_id)

    def _get_record(self, decision_id: str) -> OrderDecisionRecord:
        if decision_id not in self._records:
            raise KeyError(f"decision_id {decision_id} not found; call start() first")
        return self._records[decision_id]

    def _append_event(self, decision_id: str, event_type: str, payload: Dict[str, Any]) -> None:
        """Persist an append-only ledger event via the dedicated writer thread."""
        line = {
            "decision_id": decision_id,
            "event_type": event_type,
            "ts": time.time(),
            "payload": payload,
        }
        if _is_test_context():
            self._write_event_line(line)
            return
        if not self._writer_started:
            with _ledger_lock:
                if not self._writer_started:
                    self._writer_thread = threading.Thread(
                        target=self._writer_main,
                        name="order-decision-ledger-writer",
                        daemon=True,
                    )
                    self._writer_thread.start()
                    self._writer_started = True
        self._write_queue.put_nowait(line)

    def _rotated_log_files(self) -> List[Path]:
        files = []
        for path in self.log_dir.glob("order_decisions.*.jsonl"):
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                continue
        return [path for _, path in sorted(files)]

    def _prune_rotated_logs(self) -> None:
        keep = _log_backup_count()
        rotated = self._rotated_log_files()
        excess = len(rotated) - keep
        if excess <= 0:
            return
        for path in rotated[:excess]:
            try:
                path.unlink()
                logger.warning(
                    "[ORDER-DECISION-LEDGER] pruned rotated log beyond retention: %s",
                    path.name,
                )
            except OSError as exc:
                logger.warning(
                    "[ORDER-DECISION-LEDGER] failed to prune rotated log %s: %s",
                    path.name,
                    exc,
                )

    def _rotate_oversize_log(self) -> None:
        max_bytes = _log_max_bytes()
        if max_bytes <= 0:
            return
        try:
            size = self._log_file.stat().st_size
        except FileNotFoundError:
            return
        except OSError:
            return
        if size < max_bytes:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        rotated = self.log_dir / f"order_decisions.{stamp}.jsonl"
        suffix = 1
        while rotated.exists():
            rotated = self.log_dir / f"order_decisions.{stamp}.{suffix}.jsonl"
            suffix += 1
        self._log_file.rename(rotated)
        self._last_rotation_check = time.monotonic()
        logger.warning(
            "[ORDER-DECISION-LEDGER] rotated oversized decision log %s bytes -> %s",
            size,
            rotated.name,
        )
        self._prune_rotated_logs()

    def _maybe_rotate_oversize_log(self) -> None:
        interval = _rotation_check_interval_s()
        now = time.monotonic()
        if now - self._last_rotation_check < interval:
            return
        self._last_rotation_check = now
        self._rotate_oversize_log()

    def _write_event_line(self, line: Dict[str, Any]) -> None:
        try:
            with _ledger_lock:
                try:
                    self._maybe_rotate_oversize_log()
                except Exception as rot_exc:
                    logger.warning(
                        "[ORDER-DECISION-LEDGER] rotation check failed; continuing append: %s",
                        rot_exc,
                    )
                with open(self._log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line, default=_json_default, separators=(",", ":")) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
        except Exception as exc:
            logger.warning("[ORDER-DECISION-LEDGER] failed to persist event: %s", exc)

    def _writer_main(self) -> None:
        while True:
            line = self._write_queue.get()
            try:
                self._write_event_line(line)
            except Exception as exc:  # defensive; _write_event_line swallows
                logger.warning("[ORDER-DECISION-LEDGER] writer error: %s", exc)
            finally:
                self._write_queue.task_done()


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in obj.__dict__.items() if not k.startswith("_")}
    return str(obj)


_ledger_instance: Optional[OrderDecisionLedger] = None


def get_order_decision_ledger(log_dir: Optional[Path] = None) -> OrderDecisionLedger:
    """Return the process-wide order decision ledger singleton."""
    global _ledger_instance
    if _ledger_instance is None:
        _ledger_instance = OrderDecisionLedger(log_dir=log_dir)
    return _ledger_instance


def build_order_decision_record_from_trade_decision(
    decision: "TradeDecision",
    *,
    ev_gate_result: Optional[Dict[str, Any]] = None,
    build_sha: Optional[str] = None,
) -> OrderDecisionRecord:
    """Build an :class:`OrderDecisionRecord` from a :class:`TradeDecision`.

    This is the canonical bridge from the prediction-time decision to the
    execution ledger.  It is evaluated lazily to avoid import cycles.
    """
    from merid.prediction.trade_decision import TradeDecision
    assert isinstance(decision, TradeDecision)

    # Map edge/cost fields to the record's EV decomposition.
    side = decision.selected_outcome
    entry_fee = Decimal("0")
    exit_cost = Decimal("0")
    if side == "yes":
        entry_fee = decision.entry_fee_yes
        exit_cost = decision.exit_cost_reserve_yes
    elif side == "no":
        entry_fee = decision.entry_fee_no
        exit_cost = decision.exit_cost_reserve_no

    executable_price_cents = None
    if decision.selected_outcome_price is not None:
        executable_price_cents = float(decision.selected_outcome_price * Decimal("100"))

    return OrderDecisionRecord(
        decision_id=decision.decision_id,
        run_id=decision.run_id,
        process_id=getattr(decision, "process_id", None),
        timestamp_utc=decision.timestamp_utc,
        ticker=decision.ticker,
        asset=decision.asset,
        settlement_reference=decision.settlement_reference,
        seconds_to_expiry=decision.seconds_to_expiry,
        p_yes_raw=decision.p_yes_raw,
        p_yes_calibrated=decision.p_yes_calibrated,
        p_yes_uncertainty=decision.p_yes_uncertainty,
        p_no_calibrated=decision.p_no_calibrated,
        p_selected=decision.p_selected,
        p_opposite=decision.p_opposite,
        model_version=decision.policy_version,
        data_state=decision.data_state,
        regime_label=decision.regime_label,
        selected_side=side,
        executable_price_cents=executable_price_cents,
        entry_fee_per_contract=entry_fee,
        expected_exit_cost_per_contract=exit_cost,
        adverse_selection_reserve=decision.adverse_selection_reserve,
        uncertainty_reserve=decision.uncertainty_reserve,
        net_ev=Decimal(str(ev_gate_result["net_ev"])) if ev_gate_result else Decimal("0"),
        gross_ev=Decimal(str(ev_gate_result["gross_ev"])) if ev_gate_result else Decimal("0"),
        expected_entry_fee=Decimal(str(ev_gate_result["expected_entry_fee"])) if ev_gate_result else Decimal("0"),
        expected_exit_cost=Decimal(str(ev_gate_result["expected_exit_cost"])) if ev_gate_result else Decimal("0"),
        tail_risk=Decimal(str(ev_gate_result["tail_risk"])) if ev_gate_result else Decimal("0"),
        ev_to_tail_ratio=Decimal(str(ev_gate_result["ev_to_tail_ratio"])) if ev_gate_result and ev_gate_result.get("ev_to_tail_ratio") is not None else None,
        min_dollar_ev=Decimal(str(ev_gate_result["min_dollar_ev"])) if ev_gate_result else Decimal("0"),
        min_ev_to_tail_ratio=Decimal(str(ev_gate_result["min_ev_to_tail_ratio"])) if ev_gate_result else Decimal("0"),
        intended_qty_cc=int(decision.approved_size_cc) if decision.approved_size_cc is not None else None,
        config_hash=decision.config_hash,
        build_sha=build_sha,
    )


def reset_order_decision_ledger(log_dir: Optional[Path] = None) -> OrderDecisionLedger:
    """Reset the singleton; useful for tests and process restarts."""
    global _ledger_instance
    _ledger_instance = OrderDecisionLedger(log_dir=log_dir)
    return _ledger_instance
