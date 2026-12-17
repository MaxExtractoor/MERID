"""Durable SQLite store for Kalshi order attempts.

One row per ``order_attempt_id``. ``client_order_id`` has a UNIQUE constraint so
the venue idempotency key cannot be reused for a different attempt. The store is
the source of truth for canonical (``order_attempt_id``, ``client_order_id``)
pairs and their lifecycle state.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

from utils.durable_paths import durable_state_path
from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.order_attempt_store")

DEFAULT_DB_PATH = str(durable_state_path(
    "MERID_KALSHI_ORDER_ATTEMPT_DB", "kalshi_order_attempts.db"
))


@dataclass(frozen=True)
class OrderAttemptRecord:
    order_attempt_id: str
    client_order_id: str
    decision_id: Optional[str]
    replaces_order_attempt_id: Optional[str]
    intent_id: str
    client_tag: Optional[str]
    run_id: Optional[str]
    process_id: Optional[str]
    fingerprint: str
    status: str
    created_at: float
    updated_at: float
    payload_json: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "OrderAttemptRecord":
        return cls(
            order_attempt_id=row["order_attempt_id"],
            client_order_id=row["client_order_id"],
            decision_id=row["decision_id"],
            replaces_order_attempt_id=row["replaces_order_attempt_id"],
            intent_id=row["intent_id"],
            client_tag=row["client_tag"],
            run_id=row["run_id"],
            process_id=row["process_id"],
            fingerprint=row["fingerprint"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            payload_json=row["payload_json"],
        )


class ExitOrderAttemptState(StrEnum):
    """Finite-state machine states for an exit-order attempt lifecycle."""

    INTENT_PERSISTED = "INTENT_PERSISTED"
    SUBMITTING = "SUBMITTING"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
    RESOLVING_ON_EXCHANGE = "RESOLVING_ON_EXCHANGE"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    ACKNOWLEDGED_LATE = "ACKNOWLEDGED_LATE"
    RESTING = "RESTING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED_EXCHANGE = "REJECTED_EXCHANGE"
    EXPIRED_EXCHANGE = "EXPIRED_EXCHANGE"
    TERMINAL_UNFILLED = "TERMINAL_UNFILLED"
    NOT_ACCEPTED_CONFIRMED = "NOT_ACCEPTED_CONFIRMED"
    EXCHANGE_CONFIRMED_FLAT = "EXCHANGE_CONFIRMED_FLAT"
    SUPERSEDED_AFTER_CONFIRMED_TERMINAL = "SUPERSEDED_AFTER_CONFIRMED_TERMINAL"


class ExitOrderAttemptConflict(Exception):
    """Raised when an active nonterminal exit attempt already exists for a position."""


@dataclass(frozen=True)
class ExitOrderAttemptRecord:
    attempt_id: str
    exit_intent_id: str
    position_key: str
    ticker: str
    reason: str
    state: str
    client_order_id: str
    exchange_order_id: Optional[str]
    requested_quantity: int
    confirmed_quantity: Optional[int]
    requested_limit_cents: Optional[float]
    policy_version: int
    basis_version: int
    created_at: float
    updated_at: float
    state_version: int
    payload_json: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ExitOrderAttemptRecord":
        return cls(
            attempt_id=row["attempt_id"],
            exit_intent_id=row["exit_intent_id"],
            position_key=row["position_key"],
            ticker=row["ticker"],
            reason=row["reason"],
            state=row["state"],
            client_order_id=row["client_order_id"],
            exchange_order_id=row["exchange_order_id"],
            requested_quantity=row["requested_quantity"],
            confirmed_quantity=row["confirmed_quantity"],
            requested_limit_cents=row["requested_limit_cents"],
            policy_version=row["policy_version"],
            basis_version=row["basis_version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            state_version=row["state_version"],
            payload_json=row["payload_json"],
        )


@dataclass(frozen=True)
class ExitOrderAttemptEventRecord:
    event_id: str
    attempt_id: str
    old_state: str
    new_state: str
    reason: str
    observed_at: float
    exchange_order_id: Optional[str]
    raw_exchange_payload: Optional[str]
    actor: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ExitOrderAttemptEventRecord":
        return cls(
            event_id=row["event_id"],
            attempt_id=row["attempt_id"],
            old_state=row["old_state"],
            new_state=row["new_state"],
            reason=row["reason"],
            observed_at=row["observed_at"],
            exchange_order_id=row["exchange_order_id"],
            raw_exchange_payload=row["raw_exchange_payload"],
            actor=row["actor"],
        )


_EXIT_NONTERMINAL_STATES: Set[ExitOrderAttemptState] = {
    ExitOrderAttemptState.INTENT_PERSISTED,
    ExitOrderAttemptState.SUBMITTING,
    ExitOrderAttemptState.SUBMISSION_UNKNOWN,
    ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
    ExitOrderAttemptState.ACKNOWLEDGED,
    ExitOrderAttemptState.ACKNOWLEDGED_LATE,
    ExitOrderAttemptState.RESTING,
    ExitOrderAttemptState.PARTIALLY_FILLED,
}

EXIT_TERMINAL_STATES: Set[ExitOrderAttemptState] = set(ExitOrderAttemptState) - _EXIT_NONTERMINAL_STATES

EXIT_VALID_TRANSITIONS: Dict[ExitOrderAttemptState, Set[ExitOrderAttemptState]] = {
    ExitOrderAttemptState.INTENT_PERSISTED: {
        ExitOrderAttemptState.SUBMITTING,
        ExitOrderAttemptState.CANCELED,
        # A missing best-effort exit-state write does not prove that the
        # independently claimed order was never sent.
        ExitOrderAttemptState.SUBMISSION_UNKNOWN,
        ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
        # An obligation that never reached dispatch (exception between
        # record creation and submit invocation, process kill, or a
        # legacy-migrated record for a long-closed position) must
        # terminalize honestly instead of wedging nonterminal forever.
        # The stale-obligation sweep uses this edge with a recorded
        # stall reason (unsubmitted_age_limit:*).
        ExitOrderAttemptState.TERMINAL_UNFILLED,
    },
    ExitOrderAttemptState.SUBMITTING: {
        ExitOrderAttemptState.ACKNOWLEDGED,
        ExitOrderAttemptState.SUBMISSION_UNKNOWN,
        ExitOrderAttemptState.CANCELED,
        # The exchange can reject, expire, or fill an order while our local
        # submit call is still in flight (timeout, late ACK, immediate
        # marketable-limit execution).  Those outcomes are authoritative and
        # must be recordable from SUBMITTING.
        ExitOrderAttemptState.REJECTED_EXCHANGE,
        ExitOrderAttemptState.EXPIRED_EXCHANGE,
        ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
        ExitOrderAttemptState.PARTIALLY_FILLED,
        ExitOrderAttemptState.FILLED,
        # The submit call can die mid-dispatch before any bytes reach the
        # wire (exception inside route_order_async — e.g. a store read that
        # crashed on "database is locked").  The exchange outcome is then
        # "never accepted", not "rejected" — TERMINAL_UNFILLED is the honest
        # terminal; a late exchange fill still wins via the back-fill edge.
        ExitOrderAttemptState.TERMINAL_UNFILLED,
        ExitOrderAttemptState.NOT_ACCEPTED_CONFIRMED,
    },
    ExitOrderAttemptState.SUBMISSION_UNKNOWN: {
        ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
        ExitOrderAttemptState.ACKNOWLEDGED_LATE,
        ExitOrderAttemptState.CANCELED,
        ExitOrderAttemptState.NOT_ACCEPTED_CONFIRMED,
        # Reconciliation can discover any terminal/live state for an unknown
        # submission; a fill or order record must be able to close it out.
        ExitOrderAttemptState.ACKNOWLEDGED,
        ExitOrderAttemptState.RESTING,
        ExitOrderAttemptState.PARTIALLY_FILLED,
        ExitOrderAttemptState.FILLED,
        ExitOrderAttemptState.REJECTED_EXCHANGE,
        ExitOrderAttemptState.EXPIRED_EXCHANGE,
        ExitOrderAttemptState.TERMINAL_UNFILLED,
    },
    ExitOrderAttemptState.RESOLVING_ON_EXCHANGE: {
        ExitOrderAttemptState.ACKNOWLEDGED,
        ExitOrderAttemptState.ACKNOWLEDGED_LATE,
        ExitOrderAttemptState.CANCELED,
        ExitOrderAttemptState.NOT_ACCEPTED_CONFIRMED,
        # The lookaside can prove the order is resting, partially filled, or
        # already filled/rejected/expired on the exchange.
        ExitOrderAttemptState.RESTING,
        ExitOrderAttemptState.PARTIALLY_FILLED,
        ExitOrderAttemptState.FILLED,
        ExitOrderAttemptState.REJECTED_EXCHANGE,
        ExitOrderAttemptState.EXPIRED_EXCHANGE,
        ExitOrderAttemptState.TERMINAL_UNFILLED,
        # The route path can still be in flight when reconciliation starts —
        # a late route timeout re-marks the attempt SUBMISSION_UNKNOWN; that
        # signal must not be dropped just because the resolver moved first.
        ExitOrderAttemptState.SUBMISSION_UNKNOWN,
    },
    ExitOrderAttemptState.ACKNOWLEDGED: {
        ExitOrderAttemptState.RESTING,
        ExitOrderAttemptState.PARTIALLY_FILLED,
        ExitOrderAttemptState.FILLED,
        ExitOrderAttemptState.CANCELED,
        ExitOrderAttemptState.REJECTED_EXCHANGE,
        ExitOrderAttemptState.EXPIRED_EXCHANGE,
        ExitOrderAttemptState.TERMINAL_UNFILLED,
        ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
    },
    ExitOrderAttemptState.ACKNOWLEDGED_LATE: {
        ExitOrderAttemptState.RESTING,
        ExitOrderAttemptState.PARTIALLY_FILLED,
        ExitOrderAttemptState.FILLED,
        ExitOrderAttemptState.CANCELED,
        ExitOrderAttemptState.REJECTED_EXCHANGE,
        ExitOrderAttemptState.EXPIRED_EXCHANGE,
        ExitOrderAttemptState.TERMINAL_UNFILLED,
        ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
    },
    ExitOrderAttemptState.RESTING: {
        ExitOrderAttemptState.PARTIALLY_FILLED,
        ExitOrderAttemptState.FILLED,
        ExitOrderAttemptState.CANCELED,
        ExitOrderAttemptState.REJECTED_EXCHANGE,
        ExitOrderAttemptState.EXPIRED_EXCHANGE,
        ExitOrderAttemptState.TERMINAL_UNFILLED,
        ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
    },
    ExitOrderAttemptState.PARTIALLY_FILLED: {
        ExitOrderAttemptState.FILLED,
        ExitOrderAttemptState.CANCELED,
        ExitOrderAttemptState.REJECTED_EXCHANGE,
        ExitOrderAttemptState.EXPIRED_EXCHANGE,
        ExitOrderAttemptState.TERMINAL_UNFILLED,
        ExitOrderAttemptState.RESOLVING_ON_EXCHANGE,
    },
}

for _terminal_state in EXIT_TERMINAL_STATES:
    if _terminal_state is not ExitOrderAttemptState.SUPERSEDED_AFTER_CONFIRMED_TERMINAL:
        EXIT_VALID_TRANSITIONS.setdefault(_terminal_state, set()).add(
            ExitOrderAttemptState.SUPERSEDED_AFTER_CONFIRMED_TERMINAL
        )
EXIT_VALID_TRANSITIONS[ExitOrderAttemptState.SUPERSEDED_AFTER_CONFIRMED_TERMINAL] = set()

# An authoritative fill can race a terminal exchange outcome — Kalshi can fill
# the order moments before our local reject/cancel/expiry observation lands
# (late ack, cancel-after-fill, post-reject liquidity sweep).  The fill is
# ground truth; refusing to record it leaves the durable attempt contradicting
# the fills ledger (observed 2026-09-23: REJECTED_EXCHANGE -> FILLED).
# NOT_ACCEPTED_CONFIRMED belongs in this set too: the not-accepted verdict is
# derived from a REST order lookup that can lag an already-resting order —
# when the exchange fill then lands it is authoritative (observed
# 2026-10-18: NOT_ACCEPTED_CONFIRMED -> FILLED left the exit attempt
# nonterminal and re-armed exit intents on an already-flat position).
for _late_fill_state in (
    ExitOrderAttemptState.REJECTED_EXCHANGE,
    ExitOrderAttemptState.EXPIRED_EXCHANGE,
    ExitOrderAttemptState.CANCELED,
    ExitOrderAttemptState.NOT_ACCEPTED_CONFIRMED,
    # A submit that crashed pre-wire is TERMINAL_UNFILLED locally, but if the
    # request did reach Kalshi the order can still fill — exchange truth wins.
    ExitOrderAttemptState.TERMINAL_UNFILLED,
):
    EXIT_VALID_TRANSITIONS.setdefault(_late_fill_state, set()).update(
        (ExitOrderAttemptState.FILLED, ExitOrderAttemptState.PARTIALLY_FILLED)
    )

# A fill landing on a superseded attempt's original client_order_id falsifies
# the confirmed-terminal verdict that authorized the supersede — the order was
# still live on the exchange.  The fill is authoritative; record it on the
# attempt that actually owned the order.
EXIT_VALID_TRANSITIONS.setdefault(
    ExitOrderAttemptState.SUPERSEDED_AFTER_CONFIRMED_TERMINAL, set()
).update((ExitOrderAttemptState.FILLED, ExitOrderAttemptState.PARTIALLY_FILLED))

# A FILLED attempt whose claiming fill is later proven to belong to a
# different order (sibling-attempt or unrelated-order misattribution) must be
# correctable to the verified-flat disposition rather than keeping a false
# fill claim forever.  Used only with the sibling fill evidence attached.
EXIT_VALID_TRANSITIONS.setdefault(ExitOrderAttemptState.FILLED, set()).add(
    ExitOrderAttemptState.EXCHANGE_CONFIRMED_FLAT
)

# Verified-flat inventory evidence is orthogonal to the order lifecycle: a
# settlement, sibling-attempt fill, or untracked close can extinguish the
# exposure while this attempt sits in any nonterminal state.  The state was
# defined (2026-11-01) with no inbound edges, so the verified-flat producer
# could never reach it — wire it from every nonterminal state, same shape as
# the authoritative-fill edge above.
for _flat_source in _EXIT_NONTERMINAL_STATES:
    EXIT_VALID_TRANSITIONS.setdefault(_flat_source, set()).add(
        ExitOrderAttemptState.EXCHANGE_CONFIRMED_FLAT
    )


class OrderAttemptStore:
    """SQLite-backed store for order attempt identity and lifecycle.

    The store is a singleton keyed by ``db_path`` so multiple importers in the
    same process share one connection.  It is safe for the single-process
    Kalshi router; concurrent writers should rely on SQLite row locking.
    """

    _instances: Dict[str, "OrderAttemptStore"] = {}
    _lock = threading.Lock()

    def __new__(cls, db_path: Optional[str] = None) -> "OrderAttemptStore":
        db_path = db_path or DEFAULT_DB_PATH
        with cls._lock:
            if db_path not in cls._instances:
                instance = super().__new__(cls)
                instance._db_path = db_path
                instance._local = threading.local()
                instance._persistent_conn: Optional[sqlite3.Connection] = None
                instance._init_db()
                instance._init_exit_tables()
                cls._instances[db_path] = instance
            return cls._instances[db_path]

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        if self._persistent_conn is not None:
            return self._persistent_conn
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # busy_timeout must precede journal_mode: the WAL pragma itself
        # acquires a lock and raises "database is locked" instantly under
        # concurrent writers. Bounded to 5s to avoid freezing caller threads.
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # 2026-11-21: per-commit fsync cost on the production spindle measured
        # p50=75ms / p95=303ms under WAL+FULL — every identity/lifecycle commit
        # on the order path paid that toll (observed intent->canonical ~4s).
        # WAL+NORMAL keeps full durability across process/app crashes (WAL
        # replays on open); the only exposure is the un-checkpointed WAL tail
        # on OS crash/power loss, which unmatched-order reconciliation already
        # fails closed on.  Env knob keeps FULL available:
        # MERID_ORDER_ATTEMPT_SYNCHRONOUS=FULL|NORMAL|OFF (default FULL).
        _sync = os.environ.get(
            "MERID_ORDER_ATTEMPT_SYNCHRONOUS", "FULL"
        ).strip().upper()
        if _sync in ("NORMAL", "OFF"):
            conn.execute(f"PRAGMA synchronous={_sync}")
        self._local.conn = conn
        return conn

    def _init_db(self) -> None:
        conn = self._get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS order_attempts (
                    order_attempt_id TEXT PRIMARY KEY,
                    client_order_id TEXT NOT NULL UNIQUE,
                    decision_id TEXT,
                    replaces_order_attempt_id TEXT,
                    intent_id TEXT NOT NULL,
                    client_tag TEXT,
                    run_id TEXT,
                    process_id TEXT,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PERSISTED',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_order_attempts_client_order_id
                    ON order_attempts(client_order_id);
                CREATE INDEX IF NOT EXISTS idx_order_attempts_intent_id
                    ON order_attempts(intent_id);
                CREATE INDEX IF NOT EXISTS idx_order_attempts_decision_id
                    ON order_attempts(decision_id);
                CREATE INDEX IF NOT EXISTS idx_order_attempts_status
                    ON order_attempts(status);
                CREATE INDEX IF NOT EXISTS idx_order_attempts_replaces
                    ON order_attempts(replaces_order_attempt_id);
                CREATE INDEX IF NOT EXISTS idx_order_attempts_fingerprint
                    ON order_attempts(fingerprint, created_at DESC);
            """
            )
            conn.commit()
        except Exception:
            logger.exception("[ORDER-ATTEMPT-STORE] Failed to initialize database")
            raise

    @staticmethod
    def _now() -> float:
        return datetime.now(timezone.utc).timestamp()

    def get_by_client_order_id(self, client_order_id: str) -> Optional[OrderAttemptRecord]:
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM order_attempts WHERE client_order_id = ?", (client_order_id,)
        )
        row = cur.fetchone()
        return OrderAttemptRecord.from_row(row) if row else None

    def get_by_order_attempt_id(self, order_attempt_id: str) -> Optional[OrderAttemptRecord]:
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM order_attempts WHERE order_attempt_id = ?", (order_attempt_id,)
        )
        row = cur.fetchone()
        return OrderAttemptRecord.from_row(row) if row else None

    def get_by_intent_id(self, intent_id: str) -> List[OrderAttemptRecord]:
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM order_attempts WHERE intent_id = ?", (intent_id,)
        )
        return [OrderAttemptRecord.from_row(r) for r in cur.fetchall()]

    def get_by_fingerprint(self, fingerprint: str) -> List[OrderAttemptRecord]:
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM order_attempts WHERE fingerprint = ? ORDER BY created_at DESC",
            (fingerprint,),
        )
        return [OrderAttemptRecord.from_row(r) for r in cur.fetchall()]

    def get_latest_wire_attempt(self, client_order_id: str) -> Optional[OrderAttemptRecord]:
        """Follow the durable replacement chain from a logical order's first wire ID."""
        current = self.get_by_client_order_id(client_order_id)
        if current is None:
            return None
        conn = self._get_conn()
        seen = set()
        while True:
            if current.order_attempt_id in seen:
                raise ValueError("cyclic order-attempt replacement chain")
            seen.add(current.order_attempt_id)
            rows = conn.execute(
                "SELECT * FROM order_attempts WHERE replaces_order_attempt_id = ?",
                (current.order_attempt_id,),
            ).fetchall()
            if not rows:
                return current
            if len(rows) != 1:
                raise ValueError("ambiguous order-attempt replacement chain")
            child = OrderAttemptRecord.from_row(rows[0])
            if child.intent_id != current.intent_id:
                raise ValueError("replacement attempt belongs to a different intent")
            current = child

    def get_by_decision_id(self, decision_id: str) -> List[OrderAttemptRecord]:
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM order_attempts WHERE decision_id = ?", (decision_id,)
        )
        return [OrderAttemptRecord.from_row(r) for r in cur.fetchall()]

    def get_unresolved(
        self,
        lookback_seconds: Optional[float] = 300.0,
        statuses: Optional[Sequence[str]] = None,
    ) -> List[OrderAttemptRecord]:
        conn = self._get_conn()
        status_list = list(statuses) if statuses is not None else [
            "SUBMITTING",
            "SUBMISSION_UNKNOWN",
            "ACKNOWLEDGED",
        ]
        if not status_list:
            return []
        cutoff_clause = " AND created_at > ?" if lookback_seconds is not None else ""
        params = tuple(status_list)
        if lookback_seconds is not None:
            params += (self._now() - lookback_seconds,)
        cur = conn.execute(
            f"SELECT * FROM order_attempts WHERE status IN "
            f"({','.join('?' for _ in status_list)}){cutoff_clause} "
            "ORDER BY created_at ASC",
            params,
        )
        return [OrderAttemptRecord.from_row(r) for r in cur.fetchall()]

    def persist_attempt(self, record: OrderAttemptRecord) -> None:
        """Insert a new attempt. Raises on uniqueness conflict."""
        conn = self._get_conn()
        try:
            conn.execute(
                """
                INSERT INTO order_attempts (
                    order_attempt_id, client_order_id, decision_id, replaces_order_attempt_id,
                    intent_id, client_tag, run_id, process_id, fingerprint, status,
                    created_at, updated_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.order_attempt_id,
                    record.client_order_id,
                    record.decision_id,
                    record.replaces_order_attempt_id,
                    record.intent_id,
                    record.client_tag,
                    record.run_id,
                    record.process_id,
                    record.fingerprint,
                    record.status,
                    record.created_at,
                    record.updated_at,
                    record.payload_json,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            logger.critical(
                "[ORDER-ATTEMPT-STORE] client_order_id uniqueness violation: %s", exc
            )
            raise

    def claim_for_submission(self, order_attempt_id: str) -> bool:
        """Durably claim a fresh attempt once, before any exchange request."""
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "UPDATE order_attempts SET status = 'SUBMITTING', updated_at = ? "
                "WHERE order_attempt_id = ? AND status = 'PERSISTED'",
                (self._now(), order_attempt_id),
            )
            conn.commit()
            return cur.rowcount == 1
        except Exception:
            logger.exception("[ORDER-ATTEMPT-STORE] Failed to claim submission")
            return False
        finally:
            if conn is not getattr(self._local, "conn", None) and conn is not self._persistent_conn:
                conn.close()

    def claim_confirmed_rejection_for_replacement(self, order_attempt_id: str) -> bool:
        """Atomically consume a rejected in-flight attempt before replacing it."""
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "UPDATE order_attempts SET status = 'REJECTED', updated_at = ? "
                "WHERE order_attempt_id = ? AND status = 'SUBMITTING'",
                (self._now(), order_attempt_id),
            )
            conn.commit()
            return cur.rowcount == 1
        except Exception:
            logger.exception("[ORDER-ATTEMPT-STORE] Failed to claim confirmed rejection")
            return False
        finally:
            if conn is not getattr(self._local, "conn", None) and conn is not self._persistent_conn:
                conn.close()

    def update_status(
        self,
        order_attempt_id: str,
        status: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        conn = self._get_conn()
        now = self._now()
        if payload is not None:
            # Merge into the existing payload rather than replacing it: the
            # attempt row is seeded with the order parameters at creation
            # (ticker/side/count/price/lane) and a wholesale replace would let
            # any caller silently erase the audit fields.
            try:
                cur = conn.execute(
                    "SELECT payload_json FROM order_attempts WHERE order_attempt_id = ?",
                    (order_attempt_id,),
                )
                row = cur.fetchone()
                existing = json.loads(row[0]) if row and row[0] else {}
                if not isinstance(existing, dict):
                    existing = {}
            except Exception:
                existing = {}
            existing.update(payload)
            payload_json = json.dumps(existing, default=str, sort_keys=True)
        else:
            payload_json = None
        try:
            if payload_json is not None:
                conn.execute(
                    """
                    UPDATE order_attempts
                    SET status = ?, updated_at = ?, payload_json = ?
                    WHERE order_attempt_id = ?
                    """,
                    (status, now, payload_json, order_attempt_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE order_attempts
                    SET status = ?, updated_at = ?
                    WHERE order_attempt_id = ?
                    """,
                    (status, now, order_attempt_id),
                )
            conn.commit()
            return conn.total_changes > 0
        except Exception:
            logger.exception("[ORDER-ATTEMPT-STORE] Failed to update status")
            return False

    def update_payload(self, order_attempt_id: str, payload: Dict[str, Any]) -> bool:
        conn = self._get_conn()
        payload_json = json.dumps(payload, default=str, sort_keys=True)
        try:
            conn.execute(
                """
                UPDATE order_attempts
                SET payload_json = ?, updated_at = ?
                WHERE order_attempt_id = ?
                """,
                (payload_json, self._now(), order_attempt_id),
            )
            conn.commit()
            return conn.total_changes > 0
        except Exception:
            logger.exception("[ORDER-ATTEMPT-STORE] Failed to update payload")
            return False

    def _init_exit_tables(self) -> None:
        """Initialize durable exit-order attempt tables in the same SQLite DB."""
        conn = self._get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS exit_order_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    exit_intent_id TEXT NOT NULL,
                    position_key TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'INTENT_PERSISTED',
                    client_order_id TEXT NOT NULL UNIQUE,
                    exchange_order_id TEXT,
                    requested_quantity INTEGER NOT NULL,
                    confirmed_quantity INTEGER,
                    requested_limit_cents REAL,
                    policy_version INTEGER NOT NULL DEFAULT 0,
                    basis_version INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    payload_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS exit_order_attempt_events (
                    event_id TEXT PRIMARY KEY,
                    attempt_id TEXT NOT NULL,
                    old_state TEXT NOT NULL,
                    new_state TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    observed_at REAL NOT NULL,
                    exchange_order_id TEXT,
                    raw_exchange_payload TEXT,
                    actor TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_exit_order_attempts_position_key
                    ON exit_order_attempts(position_key);
                CREATE INDEX IF NOT EXISTS idx_exit_order_attempts_state
                    ON exit_order_attempts(state);
                CREATE INDEX IF NOT EXISTS idx_exit_order_attempts_client_order_id
                    ON exit_order_attempts(client_order_id);
                CREATE INDEX IF NOT EXISTS idx_exit_order_attempts_exchange_order_id
                    ON exit_order_attempts(exchange_order_id);
                CREATE INDEX IF NOT EXISTS idx_exit_order_attempt_events_attempt_id
                    ON exit_order_attempt_events(attempt_id);
                CREATE TABLE IF NOT EXISTS order_attempt_fill_events (
                    event_id TEXT PRIMARY KEY,
                    order_attempt_id TEXT NOT NULL,
                    fill_id TEXT NOT NULL,
                    quantity_cc INTEGER NOT NULL,
                    observed_at REAL NOT NULL,
                    actor TEXT,
                    evidence_json TEXT,
                    UNIQUE(order_attempt_id, fill_id)
                );
                CREATE INDEX IF NOT EXISTS idx_order_attempt_fill_events_attempt
                    ON order_attempt_fill_events(order_attempt_id);
            """
            )
            conn.commit()
        except Exception:
            logger.exception("[EXIT-ORDER-ATTEMPT-STORE] Failed to initialize exit tables")
            raise

    def create_exit_attempt(
        self,
        exit_intent_id: str,
        position_key: str,
        ticker: str,
        reason: str,
        client_order_id: str,
        requested_quantity: int,
        requested_limit_cents: Optional[float] = None,
        exchange_order_id: Optional[str] = None,
        confirmed_quantity: Optional[int] = None,
        payload: Optional[Dict[str, Any]] = None,
        policy_version: int = 0,
        basis_version: int = 0,
        attempt_id: Optional[str] = None,
    ) -> ExitOrderAttemptRecord:
        """Create a new exit-order attempt and persist the INTENT_PERSISTED state.

        Raises:
            ExitOrderAttemptConflict: if an active nonterminal attempt already
                exists for the same ``position_key``.
            sqlite3.IntegrityError: if the ``client_order_id`` is already in use.
        """
        terminal_values = tuple(s.value for s in EXIT_TERMINAL_STATES)
        now = self._now()
        attempt_id = attempt_id or str(uuid.uuid4())
        payload_json = json.dumps(payload or {}, default=str, sort_keys=True)
        state = ExitOrderAttemptState.INTENT_PERSISTED.value

        conn = self._get_conn()
        with conn:
            # Serialize the conflict check with the insert across processes.
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"""
                SELECT attempt_id FROM exit_order_attempts
                WHERE position_key = ? AND state NOT IN ({','.join('?' for _ in terminal_values)})
                LIMIT 1
                """,
                (position_key, *terminal_values),
            )
            if cur.fetchone() is not None:
                raise ExitOrderAttemptConflict(
                    f"Active exit attempt already exists for position_key={position_key}"
                )
            conn.execute(
                """
                INSERT INTO exit_order_attempts (
                    attempt_id, exit_intent_id, position_key, ticker, reason, state,
                    client_order_id, exchange_order_id, requested_quantity,
                    confirmed_quantity, requested_limit_cents, policy_version,
                    basis_version, created_at, updated_at, state_version, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    exit_intent_id,
                    position_key,
                    ticker,
                    reason,
                    state,
                    client_order_id,
                    exchange_order_id,
                    requested_quantity,
                    confirmed_quantity,
                    requested_limit_cents,
                    policy_version,
                    basis_version,
                    now,
                    now,
                    1,
                    payload_json,
                ),
            )
        return self.get_exit_attempt(attempt_id)

    def get_exit_attempt(self, attempt_id: str) -> Optional[ExitOrderAttemptRecord]:
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM exit_order_attempts WHERE attempt_id = ?", (attempt_id,)
        )
        row = cur.fetchone()
        return ExitOrderAttemptRecord.from_row(row) if row else None

    def get_exit_attempt_by_client_order_id(
        self, client_order_id: str
    ) -> Optional[ExitOrderAttemptRecord]:
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM exit_order_attempts WHERE client_order_id = ?", (client_order_id,)
        )
        row = cur.fetchone()
        return ExitOrderAttemptRecord.from_row(row) if row else None

    def get_exit_attempt_by_exchange_order_id(
        self, exchange_order_id: str
    ) -> Optional[ExitOrderAttemptRecord]:
        """Recover an exit attempt from the exchange's order_id.

        Kalshi's HTTP fill payload often omits ``client_order_id``.  The
        ``position_cache`` mapping is populated when the router receives the
        order ack, but on a route timeout that mapping may not yet exist.  The
        durable exit attempt table is updated by reconciliation, so it can
        bridge an exchange ``order_id`` back to the intent/client_order_id
        before the breaker sees the fill as unmatched.
        """
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT * FROM exit_order_attempts WHERE exchange_order_id = ?", (exchange_order_id,)
        )
        row = cur.fetchone()
        return ExitOrderAttemptRecord.from_row(row) if row else None

    def get_active_exit_attempt_for_position(
        self, position_key: str
    ) -> Optional[ExitOrderAttemptRecord]:
        conn = self._get_conn()
        terminal_values = tuple(s.value for s in EXIT_TERMINAL_STATES)
        cur = conn.execute(
            f"""
            SELECT * FROM exit_order_attempts
            WHERE position_key = ? AND state NOT IN ({','.join('?' for _ in terminal_values)})
            LIMIT 1
            """,
            (position_key, *terminal_values),
        )
        row = cur.fetchone()
        return ExitOrderAttemptRecord.from_row(row) if row else None

    def list_nonterminal_exit_attempts(self) -> List[ExitOrderAttemptRecord]:
        conn = self._get_conn()
        terminal_values = tuple(s.value for s in EXIT_TERMINAL_STATES)
        cur = conn.execute(
            f"""
            SELECT * FROM exit_order_attempts
            WHERE state NOT IN ({','.join('?' for _ in terminal_values)})
            ORDER BY created_at ASC
            """,
            terminal_values,
        )
        return [ExitOrderAttemptRecord.from_row(r) for r in cur.fetchall()]

    def count_exit_attempts_for_intent(self, exit_intent_id: str) -> int:
        """Count all durable attempts ever created for one exit obligation.

        Observability primitive for retry-storm visibility: supersede+rearm
        mints a fresh row per resubmission, so the sibling count under a
        stable ``exit_intent_id`` is the obligation's true attempt ordinal.
        """
        conn = self._get_conn()
        cur = conn.execute(
            "SELECT COUNT(*) FROM exit_order_attempts WHERE exit_intent_id = ?",
            (exit_intent_id,),
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def is_terminal_state(state: str) -> bool:
        try:
            return ExitOrderAttemptState(state) in EXIT_TERMINAL_STATES
        except ValueError:
            return False

    def transition_exit_attempt(
        self,
        attempt_id: str,
        new_state: str,
        actor: str,
        reason: str,
        exchange_order_id: Optional[str] = None,
        raw_payload: Optional[Dict[str, Any]] = None,
        expected_state_version: Optional[int] = None,
    ) -> Optional[ExitOrderAttemptRecord]:
        """Transition an exit attempt to a new state with optimistic concurrency.

        Appends an event row. Returns the updated record, or ``None`` if the
        transition is invalid, the attempt does not exist, or the expected
        state version does not match.
        """
        conn = self._get_conn()
        now = self._now()
        raw_payload_json: Optional[str] = None
        if raw_payload is not None:
            if isinstance(raw_payload, str):
                raw_payload_json = raw_payload
            else:
                raw_payload_json = json.dumps(raw_payload, default=str, sort_keys=True)

        with conn:
            cur = conn.execute(
                "SELECT * FROM exit_order_attempts WHERE attempt_id = ?", (attempt_id,)
            )
            row = cur.fetchone()
            if not row:
                return None
            record = ExitOrderAttemptRecord.from_row(row)

            if expected_state_version is not None and record.state_version != expected_state_version:
                return None

            old_state = ExitOrderAttemptState(record.state)
            try:
                new_state_enum = ExitOrderAttemptState(new_state)
            except ValueError:
                logger.warning(
                    "[EXIT-ORDER-ATTEMPT-STORE] Unknown target state %s for attempt %s",
                    new_state,
                    attempt_id,
                )
                return None
            if new_state_enum == old_state:
                # Idempotent same-state re-assertion (e.g. a duplicate submit
                # marker or a repeated exchange observation).  Return the
                # current record without bumping state_version so retrying
                # callers converge instead of failing.
                return record
            if new_state_enum not in EXIT_VALID_TRANSITIONS.get(old_state, set()):
                logger.warning(
                    "[EXIT-ORDER-ATTEMPT-STORE] Invalid transition %s -> %s for attempt %s",
                    record.state,
                    new_state,
                    attempt_id,
                )
                return None

            expected_version = (
                expected_state_version if expected_state_version is not None else record.state_version
            )
            if new_state_enum is ExitOrderAttemptState.SUPERSEDED_AFTER_CONFIRMED_TERMINAL:
                # A superseded record must release its client_order_id: the
                # UNIQUE constraint would otherwise prevent the superseding
                # attempt from reusing the same idempotency key for a retry
                # of the same exit intent.  The tombstone keeps the original
                # id as a prefix for forensic lookup.
                conn.execute(
                    """
                    UPDATE exit_order_attempts
                    SET client_order_id = client_order_id || ':superseded:' || substr(attempt_id, 1, 8)
                    WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                )
            conn.execute(
                """
                UPDATE exit_order_attempts
                SET state = ?, updated_at = ?, state_version = state_version + 1,
                    exchange_order_id = COALESCE(?, exchange_order_id)
                WHERE attempt_id = ? AND state_version = ?
                """,
                (new_state, now, exchange_order_id, attempt_id, expected_version),
            )
            cur = conn.execute(
                "SELECT * FROM exit_order_attempts WHERE attempt_id = ?", (attempt_id,)
            )
            updated_row = cur.fetchone()
            if not updated_row or updated_row["state"] != new_state:
                return None

            conn.execute(
                """
                INSERT INTO exit_order_attempt_events (
                    event_id, attempt_id, old_state, new_state, reason, observed_at,
                    exchange_order_id, raw_exchange_payload, actor
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    attempt_id,
                    record.state,
                    new_state,
                    reason,
                    now,
                    exchange_order_id,
                    raw_payload_json,
                    actor,
                ),
            )
            updated_record = ExitOrderAttemptRecord.from_row(updated_row)
        # The ``with conn:`` block above has committed.  Mirror terminal exit
        # states onto the legacy ``order_attempts`` identity row on a separate
        # connection — exits that fill asynchronously otherwise leave that row
        # ACKNOWLEDGED forever and wedge the firewall's in-flight-exit check.
        if new_state_enum in EXIT_TERMINAL_STATES:
            self._propagate_exit_terminal_to_order_attempt(
                record.client_order_id, new_state_enum
            )
        return updated_record

    # Terminal exit-FSM states -> legacy ``order_attempts`` lifecycle status.
    # ``order_attempts`` has no partial/resting vocabulary; every non-FILLED /
    # non-REJECTED terminal maps to CANCELED ("obligation closed; the fills
    # ledger owns fill truth").
    _EXIT_TERMINAL_TO_ATTEMPT_STATUS: Dict[str, str] = {
        ExitOrderAttemptState.FILLED.value: "FILLED",
        ExitOrderAttemptState.REJECTED_EXCHANGE.value: "REJECTED",
        ExitOrderAttemptState.NOT_ACCEPTED_CONFIRMED.value: "REJECTED",
    }

    def _propagate_exit_terminal_to_order_attempt(
        self, client_order_id: str, new_state: ExitOrderAttemptState
    ) -> None:
        """Best-effort mirror of a terminal exit-attempt state onto the legacy
        ``order_attempts`` identity row.

        ``order_attempts`` is the identity/dedup ledger consumed by the
        execution firewall's in-flight-exit check.  Exits that fill
        asynchronously (order accepted, fill lands via WS/HTTP poll seconds
        later) never reached a terminal status there, so the firewall kept
        rejecting every later exit on the ticker as ``in_flight_exit`` —
        observed live 2026-11-07 on the XRP-1145/0745 ratchet runners.  The
        exit FSM is authoritative for the same wire client_order_id; mirror
        its terminal verdict so the identity ledger stops reporting that dead
        order as in-flight.  Do not extend this mirror by client_tag or intent:
        a separate PERSISTED retry is not proof of non-transmission and must be
        resolved against the exchange instead of presumed pre-wire.
        """
        try:
            attempt = self.get_by_client_order_id(client_order_id)
            if attempt is None or attempt.status in (
                "FILLED",
                "REJECTED",
                "CANCELED",
            ):
                return
            target = self._EXIT_TERMINAL_TO_ATTEMPT_STATUS.get(
                new_state.value, "CANCELED"
            )
            self.update_status(
                attempt.order_attempt_id,
                target,
                payload={
                    "terminalized_by": "exit_attempt_fsm",
                    "exit_attempt_state": new_state.value,
                },
            )
        except Exception:
            logger.debug(
                "[EXIT-ORDER-ATTEMPT-STORE] order_attempts terminal mirror "
                "failed for coid=%s state=%s",
                client_order_id,
                new_state.value,
            )

    def get_exit_attempt_by_wire_client_order_id(
        self, client_order_id: str
    ) -> Optional[ExitOrderAttemptRecord]:
        """Look up an exit attempt by the client_order_id carried on the wire.

        A superseded attempt keeps its original id as a tombstone prefix
        (``<coid>:superseded:<attempt8>``), so fills arriving after a
        supersede still name the original coid.  Exact match first, then the
        tombstone prefix.
        """
        record = self.get_exit_attempt_by_client_order_id(client_order_id)
        if record is not None:
            return record
        conn = self._get_conn()
        tombstone_prefix = f"{client_order_id}:superseded:"
        cur = conn.execute(
            "SELECT * FROM exit_order_attempts WHERE substr(client_order_id, 1, ?) = ?",
            (len(tombstone_prefix), tombstone_prefix),
        )
        row = cur.fetchone()
        if row:
            return ExitOrderAttemptRecord.from_row(row)

        # A bounded reprice/conversion has its own durable wire identity but
        # belongs to the original exit obligation. Follow parent links instead
        # of assuming a wire suffix or mutating historical exit records.
        child = self.get_by_client_order_id(client_order_id)
        seen = set()
        while child is not None and child.replaces_order_attempt_id:
            if child.order_attempt_id in seen:
                raise ValueError("cyclic order-attempt replacement chain")
            seen.add(child.order_attempt_id)
            parent = self.get_by_order_attempt_id(child.replaces_order_attempt_id)
            if parent is None or parent.intent_id != child.intent_id:
                raise ValueError("invalid order-attempt replacement chain")
            record = self.get_exit_attempt_by_client_order_id(parent.client_order_id)
            if record is not None:
                return record
            tombstone_prefix = f"{parent.client_order_id}:superseded:"
            row = conn.execute(
                "SELECT * FROM exit_order_attempts WHERE substr(client_order_id, 1, ?) = ?",
                (len(tombstone_prefix), tombstone_prefix),
            ).fetchone()
            if row:
                return ExitOrderAttemptRecord.from_row(row)
            child = parent
        return None

    def exit_attempt_by_fill_reason(self, fill_id: str) -> Optional[str]:
        """Return the attempt_id a fill_id was already applied to, if any.

        Fill applications record ``fill:<fill_id>`` (state transition) or
        ``fill_linked:<fill_id>`` (same-state quantity/evidence update) as the
        event reason, making the (attempt, fill) application exactly-once and
        the fill itself attributable to exactly one attempt.
        """
        conn = self._get_conn()
        cur = conn.execute(
            """
            SELECT attempt_id FROM exit_order_attempt_events
            WHERE reason = ? OR reason = ? LIMIT 1
            """,
            (f"fill:{fill_id}", f"fill_linked:{fill_id}"),
        )
        row = cur.fetchone()
        return str(row[0]) if row else None

    def apply_exit_fill(
        self,
        attempt_id: str,
        *,
        fill_id: str,
        quantity_cc: int,
        exchange_order_id: Optional[str] = None,
        price_cents: Optional[float] = None,
        actor: str = "fills_ledger",
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Optional[ExitOrderAttemptRecord]:
        """Apply a verified ledger fill to an exit attempt exactly once.

        A second call with the same ``fill_id`` is a no-op.  If the fill was
        already applied to a *different* attempt, that misattribution is kept
        — this call returns the current record unchanged so callers can
        surface the conflict instead of double-counting the fill.

        ``confirmed_quantity`` accumulates across fills.  The state moves to
        PARTIALLY_FILLED while cumulative quantity is below the request and
        FILLED at/above it; attempts already in a terminal state that admits
        the late-fill edge transition the same way, and attempts already
        FILLED or in another terminal state without a fill edge keep their
        state while still recording the fill evidence (``fill_linked``).
        """
        if not fill_id:
            return None
        conn = self._get_conn()
        now = self._now()
        fill_evidence = dict(evidence or {})
        fill_evidence.setdefault("fill_id", fill_id)
        fill_evidence.setdefault("quantity_cc", quantity_cc)
        if price_cents is not None:
            fill_evidence.setdefault("price_cents", price_cents)
        payload_json_str = json.dumps(fill_evidence, default=str, sort_keys=True)

        mirror_terminal: Optional[ExitOrderAttemptState] = None
        mirror_coid: Optional[str] = None
        result: Optional[ExitOrderAttemptRecord] = None
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "SELECT * FROM exit_order_attempts WHERE attempt_id = ?",
                (attempt_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            record = ExitOrderAttemptRecord.from_row(row)

            owner = self.exit_attempt_by_fill_reason(fill_id)
            if owner is not None:
                if owner != attempt_id:
                    logger.warning(
                        "[EXIT-ORDER-ATTEMPT-STORE] fill %s already applied to "
                        "attempt %s; refusing duplicate application to %s",
                        fill_id, owner, attempt_id,
                    )
                return self.get_exit_attempt(attempt_id)

            new_cq = int(record.confirmed_quantity or 0) + int(quantity_cc or 0)
            rq = record.requested_quantity
            target: Optional[ExitOrderAttemptState] = None
            try:
                current = ExitOrderAttemptState(record.state)
            except ValueError:
                current = None
            if current is not None and current is not ExitOrderAttemptState.FILLED:
                if rq is None or rq <= 0 or new_cq >= rq:
                    target = ExitOrderAttemptState.FILLED
                elif current not in EXIT_TERMINAL_STATES:
                    # A live (nonterminal) order may still fill the remainder;
                    # PARTIALLY_FILLED records that honestly.  A *terminal*
                    # attempt can never fill again — resurrecting it to a
                    # nonterminal state would re-enter the in-flight
                    # rehydration/reconcile paths on a dead order.  Partial
                    # execution on a dead order is preserved via
                    # confirmed_quantity + the fill_linked event instead.
                    target = ExitOrderAttemptState.PARTIALLY_FILLED

            if target is not None and target in EXIT_VALID_TRANSITIONS.get(
                current, set()
            ):
                conn.execute(
                    """
                    UPDATE exit_order_attempts
                    SET state = ?, confirmed_quantity = ?, updated_at = ?,
                        state_version = state_version + 1,
                        exchange_order_id = COALESCE(?, exchange_order_id)
                    WHERE attempt_id = ?
                    """,
                    (target.value, new_cq, now, exchange_order_id, attempt_id),
                )
                conn.execute(
                    """
                    INSERT INTO exit_order_attempt_events (
                        event_id, attempt_id, old_state, new_state, reason,
                        observed_at, exchange_order_id, raw_exchange_payload,
                        actor
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        attempt_id,
                        record.state,
                        target.value,
                        f"fill:{fill_id}",
                        now,
                        exchange_order_id,
                        payload_json_str,
                        actor,
                    ),
                )
                if target in EXIT_TERMINAL_STATES:
                    mirror_terminal = target
                    mirror_coid = record.client_order_id
            else:
                if target is not None:
                    logger.warning(
                        "[EXIT-ORDER-ATTEMPT-STORE] no edge %s -> %s for "
                        "attempt %s; recording fill %s as evidence only",
                        record.state,
                        target.value,
                        attempt_id,
                        fill_id,
                    )
                conn.execute(
                    """
                    UPDATE exit_order_attempts
                    SET confirmed_quantity = ?, updated_at = ?
                    WHERE attempt_id = ?
                    """,
                    (new_cq, now, attempt_id),
                )
                conn.execute(
                    """
                    INSERT INTO exit_order_attempt_events (
                        event_id, attempt_id, old_state, new_state, reason,
                        observed_at, exchange_order_id, raw_exchange_payload,
                        actor
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        attempt_id,
                        record.state,
                        record.state,
                        f"fill_linked:{fill_id}",
                        now,
                        exchange_order_id,
                        payload_json_str,
                        actor,
                    ),
                )
        # The ``with conn:`` block above has committed.  Read the post-commit
        # record on a fresh connection (an in-transaction read would return
        # the pre-update snapshot), then mirror a terminal fill-driven state
        # onto the legacy ``order_attempts`` identity row — same contract as
        # ``transition_exit_attempt``: this path bypasses that method, so
        # without the mirror an async fill would leave the identity row
        # ACKNOWLEDGED and wedge the firewall's in-flight check.
        result = self.get_exit_attempt(attempt_id)
        if mirror_terminal is not None and mirror_coid:
            self._propagate_exit_terminal_to_order_attempt(
                mirror_coid, mirror_terminal
            )
        return result

    # ------------------------------------------------------------------
    # Entry-side fill mirror (order_attempts identity rows)
    # ------------------------------------------------------------------
    # ``order_attempts`` has no partial-fill vocabulary: FILLED means the
    # venue-confirmed fill quantity reached the requested count.  Fill events
    # are recorded exactly-once per (attempt, fill_id) so replays and
    # duplicate fill notifications cannot double-count coverage.

    _ENTRY_TERMINAL_STATUSES = frozenset({"FILLED", "REJECTED", "CANCELED"})

    @staticmethod
    def _requested_quantity_cc(payload: Optional[Dict[str, Any]]) -> Optional[int]:
        """Best-effort requested quantity in centi-contracts from attempt payload."""
        if not isinstance(payload, dict):
            return None
        order = payload.get("order")
        if not isinstance(order, dict):
            order = payload
        for key in ("count_fp", "count"):
            raw = order.get(key)
            if raw is None:
                continue
            try:
                from decimal import Decimal
                qty = Decimal(str(raw))
                if qty <= 0:
                    continue
                return int(qty * 100)
            except Exception:
                continue
        return None

    def entry_confirmed_quantity_cc(self, order_attempt_id: str) -> int:
        """Venue-confirmed fill quantity (centi-contracts) mirrored onto an
        entry attempt via :meth:`apply_entry_fill`."""
        conn = self._get_conn()
        return self._confirmed_entry_quantity_cc(conn, order_attempt_id)

    def _confirmed_entry_quantity_cc(self, conn: Any, order_attempt_id: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(quantity_cc), 0) AS total "
            "FROM order_attempt_fill_events WHERE order_attempt_id = ?",
            (order_attempt_id,),
        ).fetchone()
        return int(row["total"] or 0) if row else 0

    def apply_entry_fill(
        self,
        client_order_id: str,
        fill_id: str,
        quantity_cc: int,
        exchange_order_id: Optional[str] = None,
        actor: str = "fills_ledger",
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Optional[OrderAttemptRecord]:
        """Mirror a trusted entry fill onto the ``order_attempts`` identity row.

        Exit attempts have a full FSM; entry attempts previously had none, so
        an order that filled asynchronously left its identity row ACKNOWLEDGED
        forever.  This records the fill exactly-once and promotes the attempt
        to FILLED once venue-confirmed quantity reaches the requested count.
        Partial coverage leaves the attempt nonterminal with the confirmed
        quantity stamped into the payload for audit.

        Returns the updated record, or ``None`` when no attempt owns the
        ``client_order_id``.
        """
        if not client_order_id or not fill_id:
            return None
        try:
            quantity_cc = int(quantity_cc)
        except (TypeError, ValueError):
            return None
        if quantity_cc <= 0:
            return None

        conn = self._get_conn()
        now = self._now()
        evidence_json = json.dumps(evidence or {}, default=str, sort_keys=True)

        with conn:
            cur = conn.execute(
                "SELECT * FROM order_attempts WHERE client_order_id = ?",
                (client_order_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            record = OrderAttemptRecord.from_row(row)
            order_attempt_id = record.order_attempt_id

            # Exactly-once per (attempt, fill_id).
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO order_attempt_fill_events (
                    event_id, order_attempt_id, fill_id, quantity_cc,
                    observed_at, actor, evidence_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    order_attempt_id,
                    fill_id,
                    quantity_cc,
                    now,
                    actor,
                    evidence_json,
                ),
            )
            if cur.rowcount == 0:
                # Duplicate notification for this attempt — idempotent.
                return record

            # Guard: the same fill_id must not already be owned by a
            # different attempt (would indicate misattributed linkage).
            other = conn.execute(
                "SELECT order_attempt_id FROM order_attempt_fill_events "
                "WHERE fill_id = ? AND order_attempt_id != ? LIMIT 1",
                (fill_id, order_attempt_id),
            ).fetchone()
            if other is not None:
                logger.warning(
                    "[ORDER-ATTEMPT-STORE] fill_id=%s already linked to attempt %s; "
                    "refusing to also link to %s",
                    fill_id, other["order_attempt_id"], order_attempt_id,
                )
                conn.rollback()
                return record

            confirmed_cc = self._confirmed_entry_quantity_cc(conn, order_attempt_id)
            try:
                payload = json.loads(record.payload_json or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload = dict(payload)
            payload["confirmed_quantity_cc"] = confirmed_cc
            payload["last_entry_fill_id"] = fill_id
            if exchange_order_id:
                payload["exchange_order_id"] = exchange_order_id

            requested_cc = self._requested_quantity_cc(payload)
            promote = (
                requested_cc is not None
                and requested_cc > 0
                and confirmed_cc >= requested_cc
                and record.status != "FILLED"
            )
            new_status = "FILLED" if promote else record.status
            if promote:
                payload["terminalized_by"] = "entry_fill_mirror"
                payload["terminal_reason"] = "fill_coverage_complete"

            payload_json_str = json.dumps(payload, default=str, sort_keys=True)
            conn.execute(
                """
                UPDATE order_attempts
                SET status = CASE WHEN status = 'FILLED' THEN status ELSE ? END,
                    updated_at = ?, payload_json = ?
                WHERE order_attempt_id = ?
                """,
                (new_status, now, payload_json_str, order_attempt_id),
            )

        return self.get_by_order_attempt_id(order_attempt_id)

    def terminalize_entry_attempt(
        self,
        order_attempt_id: str,
        status: str,
        actor: str,
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Guardedly terminalize an entry attempt from reconciliation evidence.

        Only nonterminal rows (PERSISTED/SUBMITTING/SUBMISSION_UNKNOWN/
        ACKNOWLEDGED) may be terminalized here — a concurrent fill mirror or
        live status update always wins.  ``status`` must be a terminal value
        (FILLED/REJECTED/CANCELED).  Evidence is merged into the payload for
        audit.  Returns True when the row was updated.
        """
        if status not in self._ENTRY_TERMINAL_STATUSES:
            raise ValueError(
                f"terminalize_entry_attempt requires terminal status, got {status!r}"
            )
        conn = self._get_conn()
        now = self._now()
        evidence = dict(evidence or {})
        evidence["terminalized_by"] = actor
        evidence["terminal_reason"] = reason
        evidence["terminalized_at"] = now

        with conn:
            cur = conn.execute(
                "SELECT payload_json, status FROM order_attempts WHERE order_attempt_id = ?",
                (order_attempt_id,),
            )
            row = cur.fetchone()
            if not row or row["status"] in self._ENTRY_TERMINAL_STATUSES:
                return False
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload["reconciliation_evidence"] = evidence
            cur = conn.execute(
                """
                UPDATE order_attempts
                SET status = ?, updated_at = ?, payload_json = ?
                WHERE order_attempt_id = ?
                  AND status NOT IN ('FILLED', 'REJECTED', 'CANCELED')
                """,
                (
                    status,
                    now,
                    json.dumps(payload, default=str, sort_keys=True),
                    order_attempt_id,
                ),
            )
            return cur.rowcount > 0

    def close(self) -> None:
        """Close the thread-local connection for the calling thread."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    @classmethod
    def close_all(cls) -> None:
        """Close all cached connections across known store instances."""
        with cls._lock:
            for inst in cls._instances.values():
                inst.close()



def reset_order_attempt_store_for_testing() -> None:
    """Remove all persisted attempt rows across known store instances (tests only).

    The store is intentionally durable so that a re-routed intent can dedupe
    against in-flight attempts.  Within a pytest session the tmp-redirected db
    is shared by every test in the worker, so without this hook a terminal row
    written by one test (e.g. a FILLED taker) silently blocks the submission
    claim of any later test whose deterministic client_order_id collides —
    an isolation leak that cannot exist in production, where each test would
    be a separate process lifetime.

    Test-support path: never raise.  Some tests monkeypatch the module-level
    ``OrderAttemptStore`` name to a factory lambda (substituting a tmp-path
    instance), so the class attributes may be unreachable at teardown; in that
    situation the only stores in play are test-local anyway, making the wipe
    a correct no-op.
    """
    try:
        registry = getattr(OrderAttemptStore, "_instances", None)
        if not isinstance(registry, dict):
            return
        lock = getattr(OrderAttemptStore, "_lock", None)
        if lock is not None:
            with lock:
                instances = list(registry.values())
        else:
            instances = list(registry.values())
    except Exception:
        return
    for inst in instances:
        try:
            conn = inst._get_conn()
            conn.execute("DELETE FROM order_attempts")
            conn.execute("DELETE FROM exit_order_attempts")
            conn.execute("DELETE FROM exit_order_attempt_events")
            conn.execute("DELETE FROM order_attempt_fill_events")
            conn.commit()
        except Exception:
            # Test-support path: a store whose schema was never initialized in
            # this process has nothing to wipe; never fail the test run.
            pass
