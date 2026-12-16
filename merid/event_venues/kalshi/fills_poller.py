"""Kalshi Fills Poller — Background HTTP polling for fills with reconciliation.

This module provides:
- FillsPoller: Periodic HTTP GET /portfolio/fills with cursor-based pagination
- Automatic ingestion into KalshiFillsLedger
- Periodic reconciliation with Kalshi positions
- Degraded mode handling when Kalshi API is unavailable
"""

from __future__ import annotations
import os as _os  # Alias to prevent scope shadowing
import asyncio
import json
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from merid.event_venues.kalshi.port_ledger_adapter import (
    port_fill_to_ledger_dict,
    port_position_to_ledger_dict,
    PortLedgerAdapterError,
)
from merid.event_venues.kalshi.binary_price_space import (
    require_consistent_outcome_side,
    SideValidationError,
)
from utils.logger import get_logger

logger = get_logger("merid.event_venues.kalshi.fills_poller")


def _is_test_ticker(ticker: str) -> bool:
    """Check if a ticker is a test market ticker.
    
    Test tickers are identified by patterns like:
    - Contains "TEST" or "KXTEST"
    - Short codes like "KX-SK", "KX-DUP", "KX-TK"
    - Timeframe-based test tickers like "KXBTC-15M", "KXETH-15M" (if they are test-related)
    
    Args:
        ticker: The market ticker to check
        
    Returns:
        True if the ticker is a test market, False otherwise
    """
    if not ticker:
        return False
    
    ticker_upper = ticker.upper()
    
    # Explicit test markers
    if "TEST" in ticker_upper or "KXTEST" in ticker_upper:
        return True
    
    # Short codes (test development tickers)
    if ticker_upper.startswith("KX-") and len(ticker_upper) <= 6:
        return True
    
    # Timeframe-based tickers for crypto (may be test-related)
    # These patterns are used for test markets in development
    if ticker_upper.startswith(("KXBTC-", "KXETH-", "KXSOL-", "KXXRP-", "KXDOGE-")):
        parts = ticker_upper.split("-")
        if len(parts) >= 2:
            last_part = parts[-1]
            # Check for timeframe suffixes that indicate test markets
            if last_part in ("15M", "1H", "H", "D", "W", "M", "A"):
                return True
    
    return False


class FillsPoller:
    """Background poller for Kalshi fills with reconciliation.
    
    Runs continuously when Kalshi client is configured:
    - Polls /portfolio/fills every 15-30 seconds (configurable)
    - Ingests into KalshiFillsLedger (idempotent)
    - Runs reconciliation every 60 seconds
    - Exposes health metrics
    
    Usage:
        poller = get_fills_poller()
        await poller.start()  # Begins background polling
        ...
        await poller.stop()
    """
    
    # Default intervals (seconds) — configurable via env vars:
    # MERID_FILLS_POLL_INTERVAL_SEC, MERID_FILLS_RECONCILE_INTERVAL_SEC, MERID_FILLS_BACKFILL_INTERVAL_SEC
    # PRODUCTION AUDIT: Reduced from 20s to 10s to stay under 15s MD staleness threshold
    DEFAULT_POLL_INTERVAL: float = float(_os.getenv("MERID_FILLS_POLL_INTERVAL_SEC", "10.0"))
    DEFAULT_RECONCILE_INTERVAL: float = float(_os.getenv("MERID_FILLS_RECONCILE_INTERVAL_SEC", "60.0"))
    DEFAULT_BACKFILL_INTERVAL: float = float(_os.getenv("MERID_FILLS_BACKFILL_INTERVAL_SEC", "300.0"))
    DEFAULT_CACHE_CLEANUP_INTERVAL: float = float(_os.getenv("MERID_CACHE_CLEANUP_INTERVAL_SEC", "900.0"))  # 15 minutes
    
    def __init__(self):
        if hasattr(self, '_initialized') and self._initialized:
            return
            
        self._initialized = True
        
        # Tasks
        self._poll_task: Optional[asyncio.Task] = None
        self._reconcile_task: Optional[asyncio.Task] = None
        self._backfill_task: Optional[asyncio.Task] = None
        self._cache_cleanup_task: Optional[asyncio.Task] = None
        self._restore_task: Optional[asyncio.Task] = None

        # Readiness lifecycle: "tasks started" is NOT "safe to trade".
        # STARTING -> RESTORING -> RECONCILING -> READY; any stage can drop to
        # DEGRADED with an explicit reason.
        self._readiness: str = "STARTING"
        self._degraded_reason: Optional[str] = None
        self._restore_done: bool = False
        self._first_reconcile_done: bool = False
        self._recovery_attempts: int = 0

        # Poll stage instrumentation (seconds): where poll latency actually goes
        self._last_poll_stages: Dict[str, float] = {}
        self._last_poll_fill_count: int = 0
        # Event-loop scheduling lag (seconds) at last wake
        self._last_loop_lag_s: float = 0.0

        # State
        self._running = False
        self._shutdown: asyncio.Event = None  # type: ignore  # Created in start() to bind to running event loop
        
        # Config
        self._poll_interval = self.DEFAULT_POLL_INTERVAL
        self._reconcile_interval = self.DEFAULT_RECONCILE_INTERVAL
        self._backfill_interval = self.DEFAULT_BACKFILL_INTERVAL
        self._cache_cleanup_interval = self.DEFAULT_CACHE_CLEANUP_INTERVAL
        
        # Metrics
        self._polls_completed = 0
        # Newest exchange fill created_time (ms) observed by this poller.
        # Anchors the poll lookback so a fill that propagates slower than the
        # poll interval is re-fetched until ingested instead of falling out of
        # a wall-clock window (2026-11-16 incident: exit fill invisible to the
        # poller for 157s -> exchange=0 vs ledger=+600 reconciliation halt).
        self._fills_watermark_ms: Optional[int] = None
        self._polls_failed = 0
        self._fills_ingested = 0
        self._fills_ingestion_errors = 0  # NEW: Track fill ingestion failures
        self._reconcile_errors = 0  # NEW: Track reconciliation errors
        self._last_poll_time: Optional[datetime] = None
        self._last_poll_attempt_time: Optional[datetime] = None
        self._last_reconcile_time: Optional[datetime] = None
        self._last_error: Optional[str] = None

        # Circuit breaker for backfill (BUG-38: prevents hammering API when failing)
        self._backfill_failures_1h: int = 0
        self._backfill_last_failure_time: Optional[datetime] = None
        self._backfill_circuit_open: bool = False
        self._backfill_circuit_opened_at: Optional[datetime] = None

        # Settlement tracking — markets we've already fired record_outcome() for
        # Prevents double-firing when the same market persists in fills_without_positions
        # BUG FIX: Changed from set to OrderedDict for bounded LRU eviction
        self._settlement_notified_max = 5000  # Max markets to track (15m markets expire in 15min)
        self._settlement_notified: OrderedDict[str, float] = OrderedDict()

        # Reconciliation results
        self._last_reconcile_report: Optional[Dict[str, Any]] = None
        
        logger.info("FillsPoller initialized")
    
    async def start(self) -> None:
        """Start background polling tasks."""
        if self._running:
            logger.warning("FillsPoller already running")
            return
            
        self._running = True
        # Create a fresh Event bound to the currently-running event loop.
        # Must NOT be created in __init__ (which may run outside any loop) or
        # the "bound to a different event loop" RuntimeError will crash the
        # reconcile loop at the first asyncio.wait_for() call.
        self._shutdown = asyncio.Event()
        
        # Load any existing fills from DB
        # RE-ENABLED: Critical for fills persistence - was causing empty DB
        # 2026-10-09: do NOT await this inside start() — the caller wraps
        # start() in a 60s wait_for, and during CPU-starved startup the
        # aiosqlite completion cannot be scheduled in time, so the whole
        # poller failed to start (observed live: "P2.7 FillsPoller start
        # failed", which then left provisional router fills unpromoted and
        # blocked all entries via unresolved_fill_accounting).  The poll
        # loops self-load via ensure_loaded() on first ingest anyway.
        # ensure_loaded() shares ONE in-flight restore across the poller and
        # every ingestion path — no concurrent double-restore.
        self._readiness = "RESTORING"
        try:
            from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
            ledger = get_fills_ledger()
            self._restore_task = asyncio.create_task(
                ledger.ensure_loaded(), name="fills-ledger-restore"
            )

            def _restore_done(t: asyncio.Task) -> None:
                if t.cancelled():
                    self._degraded_reason = "restore_cancelled"
                else:
                    exc = t.exception()
                    if exc is not None:
                        self._degraded_reason = f"restore_failed:{type(exc).__name__}"
                        logger.warning("DB restore failed: %s", exc)
                    elif not getattr(ledger, "_load_complete", False):
                        self._degraded_reason = (
                            f"restore_incomplete:{getattr(ledger, '_last_load_error', None)}"
                        )
                        logger.error("DB restore incomplete: %s", self._degraded_reason)
                    else:
                        self._restore_done = True
                        if t.result() > 0:
                            logger.info("FillsPoller: Restored %d fills from DB", t.result())
                self._transition_readiness()

            self._restore_task.add_done_callback(_restore_done)
        except Exception as e:
            self._degraded_reason = f"restore_spawn_failed:{type(e).__name__}"
            logger.warning(f"DB restore failed: {e}")
        
        def _task_done_cb(task: asyncio.Task) -> None:
            """Log unhandled exceptions from FillsPoller background tasks."""
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                self._degraded_reason = f"task_crashed:{task.get_name()}:{type(exc).__name__}"
                self._transition_readiness()
                logger.error(
                    "FillsPoller task %s crashed: %s — readiness=DEGRADED reason=%s",
                    task.get_name(), exc, self._degraded_reason, exc_info=exc,
                )

        # Start tasks
        self._poll_task = asyncio.create_task(
            self._poll_loop(),
            name="fills-poller"
        )
        self._poll_task.add_done_callback(_task_done_cb)
        self._reconcile_task = asyncio.create_task(
            self._reconcile_loop(),
            name="fills-reconciler"
        )
        self._reconcile_task.add_done_callback(_task_done_cb)
        self._backfill_task = asyncio.create_task(
            self._backfill_loop(),
            name="fills-backfill"
        )
        self._backfill_task.add_done_callback(_task_done_cb)
        self._cache_cleanup_task = asyncio.create_task(
            self._cache_cleanup_loop(),
            name="position-cache-cleanup"
        )
        self._cache_cleanup_task.add_done_callback(_task_done_cb)
        
        logger.info("FillsPoller started")
    
    async def stop(self) -> None:
        """Stop background polling."""
        if not self._running:
            return

        self._running = False
        if self._shutdown is not None:
            self._shutdown.set()

        # Cancel tasks — including the background DB restore so shutdown never
        # leaves an orphan restore writing into the ledger after teardown.
        for task in [
            self._poll_task,
            self._reconcile_task,
            self._backfill_task,
            self._cache_cleanup_task,
            self._restore_task,
        ]:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        logger.info("FillsPoller stopped")

    # ── Readiness ────────────────────────────────────────────────────────────

    def _transition_readiness(self) -> None:
        """Recompute the lifecycle state from component progress.

        READY requires the DB restore finished AND at least one reconcile
        cycle completed — "tasks started" alone never means safe to trade.
        A task crash demotes to DEGRADED with an attributable reason.
        """
        if self._degraded_reason:
            self._readiness = "DEGRADED"
            return
        if not self._restore_done:
            self._readiness = "RESTORING"
        elif not self._first_reconcile_done:
            self._readiness = "RECONCILING"
        else:
            self._readiness = "READY"

    def readiness(self) -> Dict[str, Any]:
        """Machine-readable readiness + recovery telemetry for gates/health."""
        from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
        unresolved = 0
        oldest_age_s: Optional[float] = None
        pending_qty = 0
        try:
            ledger = get_fills_ledger()
            rows = ledger.unresolved_router_fills()
            unresolved = len(rows)
            now = datetime.now(timezone.utc)
            for r in rows:
                pending_qty += int(getattr(r, "quantity_cc", 0) or 0)
                try:
                    age = (now - r.created_time).total_seconds()
                    oldest_age_s = age if oldest_age_s is None else max(oldest_age_s, age)
                except Exception:
                    pass
        except Exception:
            pass
        return {
            "state": self._readiness,
            "degraded_reason": self._degraded_reason,
            "restore_done": self._restore_done,
            "first_reconcile_done": self._first_reconcile_done,
            "recovery_attempts": self._recovery_attempts,
            "polls_completed": self._polls_completed,
            "polls_failed": self._polls_failed,
            "fill_sync": self._fill_sync_health(),
            "last_poll_time": self._last_poll_time.isoformat() if self._last_poll_time else None,
            "last_poll_fill_count": self._last_poll_fill_count,
            "last_poll_stages": dict(self._last_poll_stages),
            "last_loop_lag_s": self._last_loop_lag_s,
            "last_reconcile_time": self._last_reconcile_time.isoformat() if self._last_reconcile_time else None,
            "fills_ingested": self._fills_ingested,
            "unresolved_router_fills": unresolved,
            "unresolved_pending_qty_cc": pending_qty,
            "unresolved_oldest_age_s": round(oldest_age_s, 1) if oldest_age_s is not None else None,
            "task_states": {
                name: ("running" if t is not None and not t.done() else
                       ("crashed" if t is not None and t.done() and not t.cancelled() and t.exception() else "stopped"))
                for name, t in (
                    ("poll", self._poll_task),
                    ("reconcile", self._reconcile_task),
                    ("backfill", self._backfill_task),
                    ("restore", self._restore_task),
                )
            },
        }
    
    def _fill_sync_health(self) -> Dict[str, Any]:
        """Separate fill-event age from fill-ingestion health.

        An old `last_fill_event_at` with a fresh
        `last_successful_fill_sync_at` means "no new fills" — healthy.
        An old event timestamp plus failed/missing sync means degraded.
        """
        wm = None
        try:
            from merid.governance.trading_circuit_breaker import (
                get_trading_circuit_breaker,
            )
            wm = getattr(
                get_trading_circuit_breaker(), "_http_fill_watermark", None
            )
        except Exception:
            pass
        att, ok = self._last_poll_attempt_time, self._last_poll_time
        if att is None:
            status = "unknown"
        elif ok is None or att > ok:
            status = "error"
        else:
            status = "ok"
        return {
            "last_fill_event_at": str(wm) if wm is not None else None,
            "last_fill_sync_attempt_at": (
                att.isoformat() if att else None
            ),
            "last_successful_fill_sync_at": (
                ok.isoformat() if ok else None
            ),
            "fill_sync_status": status,
        }

    # ── Polling loops ─────────────────────────────────────────────────────────
    
    async def _poll_loop(self) -> None:
        """Main polling loop — fills since last poll."""
        # Event-loop lag: how late each scheduled wake actually fired.  A
        # starved loop (CPU-bound startup, blocking calls) shows up here long
        # before it shows up as a fetch timeout — this distinguishes "Kalshi
        # was slow" from "the task never got scheduled".
        _expected_wake = time.monotonic()
        while not self._shutdown.is_set():
            _now = time.monotonic()
            _lag = _now - _expected_wake
            self._last_loop_lag_s = round(max(0.0, _lag), 3)
            if _lag > 5.0:
                logger.warning(
                    "Fills poll loop wake lag %.2fs (>5s) — event-loop starvation suspected",
                    _lag,
                )
            try:
                self._last_poll_attempt_time = datetime.now(timezone.utc)
                await self._do_poll()
                self._polls_completed += 1
                self._last_poll_time = datetime.now(timezone.utc)
                self._last_error = None
            except Exception as e:
                self._polls_failed += 1
                self._last_error = str(e)
                logger.warning(f"Fills poll failed: {e}", exc_info=True)

            _expected_wake = time.monotonic() + self._poll_interval
            try:
                await asyncio.wait_for(
                    self._shutdown.wait(),
                    timeout=self._poll_interval
                )
            except asyncio.TimeoutError:
                pass  # Normal - time for next poll
    
    def _poll_lookback_since_ts_ms(self) -> int:
        """Return the ``min_ts`` (epoch ms) for the next fills fetch.

        Anchors the window at the newest fill this poller has observed minus
        a re-fetch overlap, clamped to a bounded max lookback.  This guarantees
        a fill that propagates slower than the poll interval is re-fetched on
        every poll until ingested — the old ``now - poll_interval*2`` window
        permanently excluded it after ~20s (2026-11-16: a SELL exit fill was
        invisible for 157s, producing exchange=0 vs ledger=+600 and a global
        entry halt).  The periodic 24h backfill remains the deep gap repair.
        """
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        try:
            overlap_ms = int(float(_os.getenv("MERID_FILLS_POLL_OVERLAP_S", "120")) * 1000)
            max_lookback_ms = int(float(_os.getenv("MERID_FILLS_POLL_MAX_LOOKBACK_S", "900")) * 1000)
        except Exception:
            overlap_ms, max_lookback_ms = 120_000, 900_000
        floor_ms = now_ms - max_lookback_ms

        wm = self._fills_watermark_ms
        if wm is None:
            # Seed once from the durable circuit-breaker fill watermark so a
            # restart does not rescan the full max lookback when fills exist.
            try:
                from merid.governance.trading_circuit_breaker import (
                    get_trading_circuit_breaker,
                )
                _wm_dt = getattr(
                    get_trading_circuit_breaker(), "_http_fill_watermark", None
                )
                if isinstance(_wm_dt, datetime):
                    wm = int(_wm_dt.timestamp() * 1000)
            except Exception:
                wm = None
        if wm:
            since_ts = max(wm - overlap_ms, floor_ms)
        else:
            # No fills known yet: bounded recent window still catches fills
            # that landed while the process was down.
            since_ts = floor_ms
        return min(since_ts, now_ms)

    def _note_fills_watermark(self, fills) -> None:
        """Advance ``_fills_watermark_ms`` to the newest fill created_time seen."""
        newest_ms: Optional[int] = None
        for f in fills or ():
            try:
                ts = getattr(f, "created_time", None)
                if ts is None:
                    ts = getattr(f, "timestamp", None)
                if isinstance(ts, datetime):
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    ms = int(ts.timestamp() * 1000)
                elif isinstance(ts, (int, float)):
                    ms = int(ts if ts > 10_000_000_000 else ts * 1000)
                else:
                    continue
                if newest_ms is None or ms > newest_ms:
                    newest_ms = ms
            except Exception:
                continue
        if newest_ms is not None and (
            self._fills_watermark_ms is None or newest_ms > self._fills_watermark_ms
        ):
            self._fills_watermark_ms = newest_ms

    async def _do_poll(self) -> int:
        """Execute one poll cycle.
        
        Returns:
            Number of new fills ingested
        """
        # Get the normalized KalshiExecutionPort
        client = self._get_client()
        if not client:
            # Escalate to WARNING after first 3 polls so startup noise is suppressed
            # but operators notice a persistent credential misconfiguration in live mode.
            self._no_client_count = getattr(self, "_no_client_count", 0) + 1
            if self._no_client_count <= 3:
                logger.debug("No Kalshi execution port available for fills poll (attempt %d)", self._no_client_count)
            else:
                logger.warning(
                    "No Kalshi execution port for fills poll (attempt %d) — "
                    "check KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY_PATH",
                    self._no_client_count,
                )
            return 0
        
        # Calculate lookback window via the fill watermark — see
        # _poll_lookback_since_ts_ms.  A wall-clock ``now - interval*2`` window
        # permanently drops any fill that propagates slower than the window.
        since_ts = self._poll_lookback_since_ts_ms()
        
        # Fetch fills through the normalized execution port
        _stages: Dict[str, float] = {}
        _t0 = time.monotonic()
        try:
            await client.connect()
            _stages["connect_s"] = round(time.monotonic() - _t0, 3)
            # BUG-FIX (2026-05-12): Add timeout to get_fills call to prevent indefinite blocking
            # Wrap in asyncio.wait_for to prevent 30s timeout from blocking the event loop
            # 2026-08-24: Allow a longer, configurable timeout for the Kalshi
            # fills endpoint. Slow responses are common during high-load windows;
            # a shorter 10s timeout produced frequent false-positive warnings.
            _fills_poll_timeout = float(_os.getenv("MERID_FILLS_POLL_TIMEOUT_SECONDS", "20.0"))
            _tf = time.monotonic()
            response = await asyncio.wait_for(
                client.get_fills(limit=200, since_ts=since_ts),
                timeout=_fills_poll_timeout
            )
            _stages["fetch_s"] = round(time.monotonic() - _tf, 3)
            self._note_fills_watermark(response.fills)

            # Convert normalized fills through the fail-closed adapter.
            # Any malformed DTO is skipped rather than fed to the legacy parser.
            _tc = time.monotonic()
            fills: List[Dict[str, Any]] = []
            for fill in response.fills:
                try:
                    fills.append(port_fill_to_ledger_dict(fill))
                except PortLedgerAdapterError as exc:
                    self._fills_ingestion_errors += 1
                    logger.warning(
                        "FillsPoller: skipping malformed fill from port: %s",
                        exc,
                        extra={"field": exc.field, "value": str(exc.value)},
                    )
            _stages["convert_s"] = round(time.monotonic() - _tc, 3)
            self._last_poll_stages = _stages
            self._last_poll_fill_count = len(fills)

            if not fills:
                return 0

            # Ingest into ledger
            _ti = time.monotonic()
            from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
            ledger = get_fills_ledger()

            # Build agent map from client_order_id patterns
            agent_map = self._build_agent_map()

            new_count, new_ids = await ledger.ingest_http_fills(fills, agent_map)
            _stages["ingest_s"] = round(time.monotonic() - _ti, 3)
            self._last_poll_stages = _stages
            self._fills_ingested += new_count

            if new_count > 0:
                logger.info(f"Poll ingested {new_count} new fills (from {len(fills)} fetched)")
                try:
                    from merid.event_venues.kalshi.fill_bus import publish_order_filled_for_ledger_fill
                    for fid in new_ids:
                        row = ledger.get_fill_by_id(fid)
                        if row:
                            await publish_order_filled_for_ledger_fill(row)
                except Exception as _bus_exc:
                    logger.debug("fill_bus after HTTP poll skipped: %s", _bus_exc)

            return new_count

        except asyncio.TimeoutError:
            self._fills_ingestion_errors += 1
            self._last_poll_stages = _stages
            logger.warning(
                "Fills poll timed out after %ss - stages=%s",
                _fills_poll_timeout, _stages,
            )
            return 0
        except Exception as e:
            self._fills_ingestion_errors += 1
            self._last_poll_stages = _stages
            logger.warning(f"Fills poll error: {e}")
            raise
    
    async def _reconcile_loop(self) -> None:
        """Periodic reconciliation loop."""
        logger.info("[RECONCILE-LOOP] Starting reconciliation loop")
        # Wait for first poll to complete
        await asyncio.sleep(5)
        
        while not self._shutdown.is_set():
            try:
                logger.info("[RECONCILE-LOOP] Starting reconciliation cycle")
                report = await self._do_reconcile()
                if not isinstance(report, dict) or report.get("status") != "ok":
                    raise RuntimeError(f"reconciliation not matched: {report}")
                self._last_reconcile_time = datetime.now(timezone.utc)
                if (self._degraded_reason or "").startswith("reconcile_failed:"):
                    self._degraded_reason = None
                if not self._first_reconcile_done:
                    self._first_reconcile_done = True
                self._transition_readiness()
                logger.info("[RECONCILE-LOOP] reconciliation complete — readiness=%s", self._readiness)
            except Exception as e:
                self._reconcile_errors += 1
                self._first_reconcile_done = False
                if not self._degraded_reason or self._degraded_reason.startswith("reconcile_failed:"):
                    self._degraded_reason = f"reconcile_failed:{e}"
                self._transition_readiness()
                self._halt_for_reconciliation(str(e))
                logger.warning(f"Reconciliation failed: {e}", exc_info=True)
            
            try:
                await asyncio.wait_for(
                    self._shutdown.wait(),
                    timeout=self._reconcile_interval
                )
            except asyncio.TimeoutError:
                pass
    
    def _sweep_expired_market_attempts(self) -> None:
        """Terminalize non-terminal order/exit attempts on expired markets.

        Synchronous by design: callers must dispatch SQLite work via
        ``asyncio.to_thread`` rather than block the event loop.

        Expiry does not prove whether an order filled before the market closed.
        Preserve unresolved attempts unless a complete fill is already proven.
        """
        try:
            from merid.event_venues.kalshi.order_attempt_store import (
                OrderAttemptStore,
                ExitOrderAttemptState,
            )
            from merid.event_venues.kalshi.position_cache import _is_expired_ticker

            store = OrderAttemptStore()
            ledger = None

            try:
                from merid.event_venues.kalshi.fills_ledger import get_fills_ledger

                ledger = get_fills_ledger()
                filled_quantity_by_order: Dict[str, int] = {}
                if ledger is not None:
                    for fill in ledger.get_canonical_fills().authoritative:
                        order_id = getattr(fill, "order_id", None)
                        quantity = getattr(fill, "quantity_cc", None)
                        fill_id = str(getattr(fill, "fill_id", "") or "")
                        ingestion_source = str(
                            getattr(fill, "ingestion_source", "") or ""
                        ).lower()
                        if (
                            not order_id
                            or not fill_id
                            or not getattr(fill, "is_live", False)
                            or getattr(fill, "unmatched", True)
                            or getattr(fill, "canonicalization_state", None)
                            not in ("TRUSTED_LIVE_V1", "TRUSTED_BACKFILLED_V1")
                            or getattr(fill, "fill_source", None) == "settlement"
                            or ingestion_source in ("settlement_rest", "order_router")
                            or fill_id.startswith(("settlement:", "live_router_"))
                            or not isinstance(quantity, int)
                            or isinstance(quantity, bool)
                            or quantity <= 0
                        ):
                            continue
                        filled_quantity_by_order[order_id] = (
                            filled_quantity_by_order.get(order_id, 0) + quantity
                        )
            except Exception as _le:
                logger.debug("[EXPIRED-SWEEP] ledger unavailable: %s", _le)
                filled_quantity_by_order = {}

            now = time.time()
            # Grace period: an attempt younger than this may still be resolving
            # through normal paths even if its ticker parses as expired.
            grace_s = 900.0
            max_per_cycle = 500

            # The order-attempt ledger does not carry enough quantity evidence
            # to distinguish a full fill, partial fill, and cancellation.
            exit_swept = 0
            for rec in store.list_nonterminal_exit_attempts():
                if rec.state in (
                    ExitOrderAttemptState.SUBMITTING.value,
                    ExitOrderAttemptState.SUBMISSION_UNKNOWN.value,
                    ExitOrderAttemptState.RESOLVING_ON_EXCHANGE.value,
                ):
                    continue
                if exit_swept >= max_per_cycle:
                    break
                if now - (rec.created_at or 0) < grace_s:
                    continue
                try:
                    ticker = rec.ticker or ""
                    if not ticker or not _is_expired_ticker(ticker):
                        continue
                    if (
                        rec.exchange_order_id
                        and rec.confirmed_quantity is not None
                        and rec.requested_quantity is not None
                        and rec.requested_quantity > 0
                        and rec.confirmed_quantity >= rec.requested_quantity
                        and filled_quantity_by_order.get(rec.exchange_order_id, 0)
                        >= rec.requested_quantity
                    ):
                        resolved = ExitOrderAttemptState.FILLED
                    else:
                        continue
                    updated = store.transition_exit_attempt(
                        rec.attempt_id,
                        resolved.value,
                        actor="fills_poller",
                        reason="expired_market_sweep",
                    )
                    if updated is None:
                        logger.debug(
                            "[EXPIRED-SWEEP] transition rejected for exit attempt=%s state=%s target=%s",
                            rec.attempt_id[:8], rec.state, resolved.value,
                        )
                        continue
                    exit_swept += 1
                    logger.info(
                        "[EXPIRED-SWEEP] terminalized exit attempt=%s state=%s ticker=%s",
                        rec.attempt_id[:8], resolved.value, ticker,
                    )
                except Exception as _xe:
                    logger.debug("[EXPIRED-SWEEP] exit attempt=%s failed: %s", rec.attempt_id, _xe)

            if exit_swept:
                logger.warning(
                    "[EXPIRED-SWEEP] terminalized %d fully filled exit attempts on expired markets",
                    exit_swept,
                )

            # ------------------------------------------------------------------
            # Entry-side pass: ``order_attempts`` rows for ENTRY orders have no
            # FSM — an order that filled asynchronously stays ACKNOWLEDGED
            # forever and keeps capturing fingerprint dedup.  Terminalize on
            # proven fill coverage (FILLED), on proven non-fill once the
            # market is dead (CANCELED — a fill on the ticker would be
            # visible), or on legacy age-out for ticker-less rows whose
            # markets are certainly dead.  Anything ambiguous is preserved:
            # the fills ledger owns fill truth and ``apply_entry_fill`` can
            # still resurrect a CANCELED row to FILLED on late coverage.
            # Exit-owned rows are skipped — the exit FSM above owns them.
            # ------------------------------------------------------------------
            entry_fill_index: Dict[str, Any] = {
                "coid": {}, "tag": {}, "intent": {}, "ticker": {},
            }
            # Broader per-ticker ENTRY-activity index for the proven-non-fill
            # check: only entry fills can be our order's fill, so exit fills
            # stay excluded; trust state does not matter — even an untrusted
            # recorded fill means the market saw entry executions, so absence
            # of plausible fills is the only safe non-fill proof.
            # Settlement/provisional rows are not order executions either.
            ticker_activity: Dict[str, List[Dict[str, Any]]] = {}
            auth_fills: List[Any] = []
            try:
                if ledger is not None:
                    auth_fills = list(ledger.get_canonical_fills().authoritative)
            except Exception as _afe:
                logger.debug("[EXPIRED-SWEEP] canonical fills view unavailable: %s", _afe)
                auth_fills = []
            for fill in auth_fills:
                fid = str(getattr(fill, "fill_id", "") or "")
                if (
                    not fid
                    or fid.startswith(("settlement:", "live_router_"))
                    or getattr(fill, "fill_source", None) == "settlement"
                    or str(getattr(fill, "ingestion_source", "") or "").lower()
                    in ("settlement_rest", "order_router")
                    or getattr(fill, "is_exit", False)
                    or getattr(fill, "reduce_only", False)
                    or (getattr(fill, "entry_or_exit", "") or "").lower() == "exit"
                ):
                    continue
                ft = getattr(fill, "market_ticker", "") or ""
                if ft:
                    ticker_activity.setdefault(ft, []).append({
                        "side": getattr(fill, "canonical_position_side", None),
                        "action": getattr(fill, "canonical_position_action", None),
                        "ts": getattr(fill, "created_time", None)
                        or getattr(fill, "created_at", None)
                        or getattr(fill, "ingested_at", None),
                    })
                qty = getattr(fill, "quantity_cc", None)
                if (
                    getattr(fill, "unmatched", True)
                    or getattr(fill, "canonicalization_state", None)
                    not in ("TRUSTED_LIVE_V1", "TRUSTED_BACKFILLED_V1")
                    or getattr(fill, "is_exit", False)
                    or getattr(fill, "reduce_only", False)
                    or (getattr(fill, "entry_or_exit", "") or "").lower() == "exit"
                    or not isinstance(qty, int)
                    or isinstance(qty, bool)
                    or qty <= 0
                ):
                    continue
                entry = {
                    "fill_id": fid,
                    "quantity_cc": qty,
                    "market_ticker": ft,
                    "side": getattr(fill, "canonical_position_side", None),
                    "action": getattr(fill, "canonical_position_action", None),
                    "ts": getattr(fill, "created_time", None)
                    or getattr(fill, "created_at", None)
                    or getattr(fill, "ingested_at", None),
                }
                for key, attr in (
                    ("coid", "client_order_id"),
                    ("tag", "client_tag"),
                    ("intent", "intent_id"),
                ):
                    val = getattr(fill, attr, None)
                    if val:
                        entry_fill_index[key].setdefault(str(val), {})[fid] = entry
                if ft:
                    entry_fill_index["ticker"].setdefault(ft, []).append(entry)

            def _attempt_payload(rec) -> Dict[str, Any]:
                try:
                    p = json.loads(rec.payload_json or "{}")
                except Exception:
                    p = {}
                return p if isinstance(p, dict) else {}

            def _payload_order(payload: Dict[str, Any]) -> Dict[str, Any]:
                order = payload.get("order")
                return order if isinstance(order, dict) else payload

            _TAG_TICKER_RE = re.compile(r"^15m_(KX[A-Z0-9]+15M-[0-9A-Z-]+?)_[0-9a-f]{4,}$")

            def _attempt_ticker(payload: Dict[str, Any], order: Dict[str, Any], tag: Optional[str]) -> str:
                for candidate in (
                    order.get("ticker"),
                    payload.get("ticker"),
                    payload.get("market_ticker"),
                    payload.get("market_id"),
                ):
                    if candidate:
                        return str(candidate)
                if tag:
                    m = _TAG_TICKER_RE.match(str(tag))
                    if m:
                        return m.group(1)
                return ""

            def _order_side_action(order: Dict[str, Any]):
                side = str(order.get("side") or "").lower()
                action = str(order.get("action") or "").lower()
                # ``side`` encodes both legs: buy_yes / sell_no etc.
                if side.startswith("buy_") or side.startswith("sell_"):
                    want_action = "buy" if side.startswith("buy_") else "sell"
                    want_side = side.split("_", 1)[1]
                    return want_side, want_action
                return (side or None), (action or None)

            entry_swept = 0
            try:
                unresolved = store.get_unresolved(lookback_seconds=None)
            except Exception as _ue:
                logger.debug("[EXPIRED-SWEEP] entry unresolved query failed: %s", _ue)
                unresolved = []
            # Fail-closed evidence guard: an empty authoritative fills view
            # (ledger still restoring, DB unavailable) cannot prove coverage
            # OR non-fill — terminalizing on it would mislabel live orders.
            if unresolved and not auth_fills:
                logger.warning(
                    "[EXPIRED-SWEEP] skipping entry pass: %d unresolved attempts "
                    "but canonical fills view is empty (ledger unavailable?)",
                    len(unresolved),
                )
                unresolved = []
            for rec in unresolved:
                if entry_swept >= max_per_cycle:
                    break
                try:
                    age_s = now - (rec.created_at or 0)
                    if age_s < grace_s:
                        continue
                    # Only venue-acked attempts are safe to terminalize here:
                    # SUBMITTING/SUBMISSION_UNKNOWN rows belong to the dedicated
                    # submission-reconcile path, same as the exit pass above.
                    if rec.status != "ACKNOWLEDGED":
                        continue
                    payload = _attempt_payload(rec)
                    order = _payload_order(payload)
                    # Exit-owned identity rows belong to the exit FSM.  Many
                    # legacy exit orders (exit-guard/stop_candidate) predate
                    # the FSM and carry no payload marker — their
                    # decision_id/coid vocabulary is the only signal, and a
                    # wrong entry-verdict would mislabel a protective exit.
                    _blob = " ".join(
                        str(x or "").lower()
                        for x in (
                            rec.decision_id, rec.client_order_id,
                            rec.client_tag, rec.intent_id,
                        )
                    )
                    if (
                        payload.get("type") == "exit_order_attempt"
                        or order.get("entry_or_exit") == "exit"
                        or order.get("is_exit")
                        or order.get("reduce_only")
                        or "exit" in (rec.decision_id or "").lower()
                        or "exit_" in _blob
                        or "stop_candidate" in _blob
                        or "stopcand" in _blob
                        or "flatten" in _blob
                    ):
                        continue

                    ticker = _attempt_ticker(payload, order, rec.client_tag)
                    if ticker:
                        if not _is_expired_ticker(ticker):
                            continue
                    elif age_s < 7 * 86400.0:
                        # Ticker-less legacy row: only sweep once the market
                        # is certainly dead (15m markets never live a week).
                        continue

                    # Authoritative exit-FSM check for rows about to be
                    # terminalized (cheap payload check already applied).
                    wire_coid = rec.client_order_id or rec.client_tag
                    if wire_coid and store.get_exit_attempt_by_wire_client_order_id(wire_coid):
                        continue

                    requested_cc = OrderAttemptStore._requested_quantity_cc(payload)

                    # Confirmed coverage: mirrored fill events plus fills-ledger
                    # linkage by client_order_id / client_tag / intent_id.
                    events_cc = store.entry_confirmed_quantity_cc(rec.order_attempt_id)
                    matched: Dict[str, Dict[str, Any]] = {}
                    for key, val in (
                        ("coid", rec.client_order_id),
                        ("tag", rec.client_tag),
                        ("intent", rec.intent_id),
                    ):
                        if not val:
                            continue
                        for fid, f in entry_fill_index[key].get(str(val), {}).items():
                            if ticker and f["market_ticker"] and f["market_ticker"] != ticker:
                                continue
                            matched[fid] = f
                    ledger_cc = sum(f["quantity_cc"] for f in matched.values())
                    covered_cc = max(events_cc, ledger_cc)

                    if (
                        requested_cc is not None
                        and requested_cc > 0
                        and covered_cc >= requested_cc
                    ):
                        new_status = "FILLED"
                        reason = "expired_market_sweep_fill_coverage"
                    elif covered_cc > 0:
                        # Partial/unproven coverage on a dead market: the
                        # remainder can never fill — CANCELED with the covered
                        # quantity preserved for audit.
                        new_status = "CANCELED"
                        reason = "expired_market_sweep_partial_fill_dead_market"
                    elif ticker:
                        # Proven non-fill requires zero plausible fills on the
                        # ticker at/after the attempt — our own fill would be
                        # visible there.  Ambiguous => preserve.  Uses the
                        # broad activity index: even an untrusted fill means
                        # the market saw executions.  If NO fill carries a
                        # market_ticker at all, plausible cannot be evaluated.
                        want_side, want_action = _order_side_action(order)
                        plausible = False
                        if not ticker_activity:
                            continue
                        for f in ticker_activity.get(ticker, []):
                            fts = f.get("ts")
                            fts_f = None
                            if fts is not None:
                                try:
                                    fts_f = float(fts)
                                except (TypeError, ValueError):
                                    try:
                                        fts_f = datetime.fromisoformat(
                                            str(fts).replace("Z", "+00:00")
                                        ).timestamp()
                                    except Exception:
                                        fts_f = None
                            if fts_f is not None and fts_f < (rec.created_at or 0) - 120.0:
                                continue
                            if want_side and f.get("side") and f.get("side") != want_side:
                                continue
                            if want_action and f.get("action") and f.get("action") != want_action:
                                continue
                            plausible = True
                            break
                        if plausible:
                            continue
                        new_status = "CANCELED"
                        reason = "expired_market_sweep_no_fill_on_ticker"
                    elif age_s >= 7 * 86400.0:
                        # Ticker-less legacy row, market certainly dead, no
                        # fill linkage by any key.  The order is dead
                        # bookkeeping; fill truth lives in the fills ledger.
                        new_status = "CANCELED"
                        reason = "expired_market_sweep_legacy_dead_market"
                    else:
                        continue

                    evidence = {
                        "ticker": ticker or None,
                        "age_days": round(age_s / 86400.0, 2),
                        "requested_quantity_cc": requested_cc,
                        "confirmed_quantity_cc": covered_cc,
                        "coverage_source": "fill_events" if events_cc >= ledger_cc else "fills_ledger",
                        "linked_fill_ids": sorted(matched.keys())[:20],
                    }
                    if store.terminalize_entry_attempt(
                        rec.order_attempt_id,
                        new_status,
                        actor="fills_poller",
                        reason=reason,
                        evidence=evidence,
                    ):
                        entry_swept += 1
                        logger.info(
                            "[EXPIRED-SWEEP] terminalized entry attempt=%s status=%s ticker=%s covered_cc=%s requested_cc=%s",
                            rec.order_attempt_id[:8], new_status, ticker or "-",
                            covered_cc, requested_cc,
                        )
                except Exception as _ee:
                    logger.debug("[EXPIRED-SWEEP] entry attempt=%s failed: %s", rec.order_attempt_id, _ee)

            if entry_swept:
                logger.warning(
                    "[EXPIRED-SWEEP] terminalized %d entry attempts on expired markets",
                    entry_swept,
                )
        except Exception as _e:
            logger.warning("[EXPIRED-SWEEP] sweep failed: %s", _e)

    async def _reconcile_submission_unknown_records(self, client: Any) -> None:
        """Reconcile all SUBMISSION_UNKNOWN pre-trade gate records.

        The in-route fast path only runs a single 1.5s ``get_order`` lookup.
        The FillsPoller owns the full, unbounded reconcile so the loop never
        stalls waiting for broker lookups.
        """
        try:
            from merid.event_venues.kalshi.order_gate import get_pre_trade_gate, OrderStatus
            from merid.event_venues.kalshi.order_router import reconcile_submission_unknown_client_order_id

            ptg = get_pre_trade_gate()
            records = [
                rec for rec in ptg.store.snapshot()
                if rec.status == OrderStatus.SUBMISSION_UNKNOWN
            ]
            if not records:
                return

            logger.info(
                "[SUBMISSION-RECONCILE-POLLER] %d SUBMISSION_UNKNOWN records to reconcile",
                len(records),
            )
            for rec in records:
                try:
                    await reconcile_submission_unknown_client_order_id(
                        client,
                        rec.client_order_id,
                        rec.contract_id,
                    )
                except Exception as _e:
                    logger.warning(
                        "[SUBMISSION-RECONCILE-POLLER] failed for %s: %s",
                        rec.client_order_id,
                        _e,
                    )

            # Sweep SUBMISSION_UNKNOWN records that the broker never resolved.
            # Other statuses are intentionally left untouched (use float("inf")).
            try:
                ptg.store.prune_stale_pending(
                    pending_ttl_s=float("inf"),
                    submitted_ttl_s=float("inf"),
                    submission_unknown_ttl_s=120.0,
                )
            except Exception as _e:
                logger.debug("[SUBMISSION-RECONCILE-POLLER] stale sweep failed: %s", _e)
        except Exception as _e:
            logger.warning("[SUBMISSION-RECONCILE-POLLER] setup failed: %s", _e)

    async def _reconcile_persisted_attempts(self, client: Any) -> None:
        """Reconcile stale PERSISTED order-attempt wire identities against the venue.

        ``PERSISTED`` means ``persist_attempt`` wrote the durable row but the
        submission state never advanced.  That is consistent with a pre-wire
        crash, but it is also consistent with bytes reaching Kalshi while the
        local state transition/ack path failed, so the row is uncertain rather
        than provably unsent.  Each stale row is verified against the venue by
        ``client_order_id`` across the live resting/executed/canceled views and
        the bounded historical order archive: a venue hit routes through the
        full submission-unknown reconcile (fills, quantities, gate promotion);
        only a complete live+historical miss terminalizes ``REJECTED`` with an
        explicit never-transmitted reason.  Lookup failures and live-only
        misses leave the row untouched — they are not evidence of absence.
        Never resubmits.
        """
        try:
            from merid.event_venues.kalshi.order_attempt_store import (
                OrderAttemptStore,
            )
            from merid.event_venues.kalshi.order_router import (
                TradingMode,
                reconcile_submission_unknown_client_order_id,
            )

            store = OrderAttemptStore()
            try:
                persisted = store.get_unresolved(
                    lookback_seconds=None, statuses=["PERSISTED"]
                )
            except Exception as _qe:
                logger.debug("[PERSISTED-RECONCILE] query failed: %s", _qe)
                return
            if not persisted:
                return

            grace_s = float(_os.environ.get("MERID_STALE_PERSISTED_GRACE_S", "900"))
            max_per_cycle = int(
                _os.environ.get("MERID_STALE_PERSISTED_MAX_PER_CYCLE", "10")
            )
            timeout_s = float(
                _os.environ.get("MERID_STALE_PERSISTED_LOOKUP_TIMEOUT_S", "8.0")
            )
            tag_ticker_re = re.compile(
                r"^15m_(KX[A-Z0-9]+15M-[0-9A-Z-]+?)_[0-9a-f]{4,}$"
            )
            now = time.time()
            reconciled = 0
            processed = 0
            # Fair scheduling state (in-memory): failed/ambiguous lookups
            # back off exponentially so a head of unresolved rows cannot
            # monopolize every cycle; resolved rows drop out of the PERSISTED
            # query and their state is pruned below.
            recon_state = getattr(self, "_persisted_recon_state", None)
            if recon_state is None:
                recon_state = self._persisted_recon_state = {}

            for rec in persisted:
                if processed >= max_per_cycle:
                    break
                try:
                    _st = recon_state.get(rec.order_attempt_id) or {}
                    if float(_st.get("next_at") or 0.0) > now:
                        continue
                    age_s = now - float(rec.created_at or 0)
                    if age_s < grace_s:
                        continue
                    try:
                        _p = json.loads(rec.payload_json or "{}")
                    except Exception:
                        _p = {}
                    _order = (
                        _p.get("order")
                        if isinstance(_p.get("order"), dict)
                        else _p
                    )
                    ticker = (
                        _order.get("ticker")
                        or _p.get("ticker")
                        or _p.get("market_ticker")
                        or _order.get("market_id")
                    )
                    if not ticker and rec.client_tag:
                        _m = tag_ticker_re.match(str(rec.client_tag))
                        if _m:
                            ticker = _m.group(1)
                    _blob = " ".join(
                        str(x or "").lower()
                        for x in (
                            rec.decision_id,
                            rec.client_order_id,
                            rec.client_tag,
                            rec.intent_id,
                        )
                    )
                    # Exit-owned rows are not skipped here.  The exit FSM owns
                    # the economic obligation, but this row is the durable wire
                    # identity for one specific client_order_id.  A complete
                    # venue absence proof is therefore valid evidence that this
                    # attempt never reached the exchange; a venue hit is routed
                    # through the same evidence-based reconcile.  We explicitly
                    # do not infer this row's fate from a different exit FSM
                    # record or client_tag.
                    coid = rec.client_order_id
                    if not coid:
                        continue
                    processed += 1

                    order_data: Any = None
                    lookup_ok = False
                    lookup_metadata: Dict[str, Any] = {}
                    raw_client = getattr(client, "_client", None)
                    lookup = (
                        getattr(raw_client, "get_order_by_client_id_result", None)
                        if raw_client is not None
                        else None
                    )
                    if lookup is not None:
                        try:
                            _res = await asyncio.wait_for(
                                lookup(
                                    coid,
                                    market_id=ticker or None,
                                    min_ts=max(0, int(float(rec.created_at or now)) - 120),
                                ),
                                timeout=timeout_s,
                            )
                            if getattr(_res, "success", False):
                                lookup_ok = True
                                order_data = getattr(_res, "data", None)
                                lookup_metadata = dict(getattr(_res, "metadata", {}) or {})
                            else:
                                logger.debug(
                                    "[PERSISTED-RECONCILE] venue lookup failed "
                                    "for %s: %s",
                                    coid,
                                    getattr(_res, "error", _res),
                                )
                        except Exception as _le:
                            logger.debug(
                                "[PERSISTED-RECONCILE] venue lookup error for %s: %s",
                                coid,
                                _le,
                            )
                    else:
                        # Port-level fallback: Optional[Order].  A None here is
                        # ambiguous (the port collapses lookup errors), so it
                        # cannot prove venue absence — skip rather than
                        # terminalize on an unverified miss.
                        try:
                            _ord = await asyncio.wait_for(
                                client.get_order(
                                    client_order_id=coid,
                                    market_id=ticker or None,
                                ),
                                timeout=timeout_s,
                            )
                            if _ord is not None:
                                lookup_ok = True
                                order_data = _ord
                        except Exception as _le:
                            logger.debug(
                                "[PERSISTED-RECONCILE] port lookup error for %s: %s",
                                coid,
                                _le,
                            )
                    if not lookup_ok:
                        _att = int(_st.get("attempts") or 0) + 1
                        recon_state[rec.order_attempt_id] = {
                            "attempts": _att,
                            "next_at": now + min(60.0 * (2 ** _att), 1800.0),
                            "last_result": "lookup_unresolved",
                        }
                        continue

                    if order_data is not None:
                        # The venue does carry this client_order_id — route
                        # through the full reconcile so fills, quantities,
                        # fees, and the pre-trade gate all converge.
                        try:
                            await reconcile_submission_unknown_client_order_id(
                                client,
                                coid,
                                str(ticker or ""),
                                TradingMode.LIVE,
                            )
                            reconciled += 1
                            recon_state[rec.order_attempt_id] = {
                                "attempts": int(_st.get("attempts") or 0),
                                "next_at": now + 300.0,
                                "last_result": "venue_present_reconciled",
                            }
                        except Exception as _re:
                            logger.debug(
                                "[PERSISTED-RECONCILE] full reconcile failed "
                                "for %s: %s",
                                coid,
                                _re,
                            )
                        continue

                    if not ticker or lookup_metadata.get("historical_scanned") is not True:
                        _att = int(_st.get("attempts") or 0) + 1
                        recon_state[rec.order_attempt_id] = {
                            "attempts": _att,
                            "next_at": now + min(60.0 * (2 ** _att), 1800.0),
                            "last_result": "absence_unproven_missing_historical_scope",
                        }
                        continue

                    # A nonterminal exit-FSM row with the exact same wire
                    # client_order_id is not a sibling inference: it is the
                    # economic lifecycle owner for this wire identity.  Complete
                    # live+historical absence is positive non-acceptance evidence
                    # for that exact wire, so close the FSM as well as the
                    # identity row.  Conflicting exchange/fill evidence blocks
                    # both writes — the venue scan and local evidence disagree,
                    # which is precisely the ambiguous case reconciliation must
                    # not paper over.  Tombstones/replacement parents are not
                    # followed here; their wires require their own evidence.
                    exact_exit_attempt = None
                    try:
                        exact_exit_attempt = store.get_exit_attempt_by_client_order_id(coid)
                    except Exception as _xe:
                        logger.debug(
                            "[PERSISTED-RECONCILE] exact exit lookup failed for %s: %s",
                            coid,
                            _xe,
                        )
                    if (
                        exact_exit_attempt is not None
                        and not OrderAttemptStore.is_terminal_state(exact_exit_attempt.state)
                    ):
                        _conflicting_evidence = bool(
                            getattr(exact_exit_attempt, "exchange_order_id", None)
                        )
                        try:
                            _confirmed_cc = int(exact_exit_attempt.confirmed_quantity or 0)
                        except (TypeError, ValueError):
                            _confirmed_cc = 0
                            _conflicting_evidence = True
                        if _confirmed_cc > 0:
                            _conflicting_evidence = True
                        if _conflicting_evidence:
                            _att = int(_st.get("attempts") or 0) + 1
                            recon_state[rec.order_attempt_id] = {
                                "attempts": _att,
                                "next_at": now + min(60.0 * (2 ** _att), 1800.0),
                                "last_result": "exact_exit_conflicting_evidence",
                            }
                            continue

                        _exit_target = (
                            "TERMINAL_UNFILLED"
                            if exact_exit_attempt.state == "INTENT_PERSISTED"
                            else "NOT_ACCEPTED_CONFIRMED"
                        )
                        _exit_evidence = {
                            "client_order_id": coid,
                            "age_s": round(age_s, 1),
                            "ticker": str(ticker) if ticker else None,
                            "live_order_views_checked": ["resting", "executed", "canceled"],
                            "historical_scanned": lookup_metadata.get("historical_scanned"),
                            "historical_orders_scanned": lookup_metadata.get("historical_orders_scanned"),
                            "identity_order_attempt_id": rec.order_attempt_id,
                        }
                        _transitioned_exit = store.transition_exit_attempt(
                            exact_exit_attempt.attempt_id,
                            _exit_target,
                            "fills_poller",
                            reason="persisted_venue_absent_after_reconciliation",
                            raw_payload=_exit_evidence,
                        )
                        if _transitioned_exit is not None:
                            reconciled += 1
                            recon_state.pop(rec.order_attempt_id, None)
                            logger.warning(
                                "[PERSISTED-RECONCILE] terminalized venue-absent "
                                "exact exit attempt=%s identity=%s coid=%s ticker=%s age_s=%.0f",
                                exact_exit_attempt.attempt_id[:8],
                                rec.order_attempt_id[:8],
                                coid,
                                ticker or "-",
                                age_s,
                            )
                            continue
                        _att = int(_st.get("attempts") or 0) + 1
                        recon_state[rec.order_attempt_id] = {
                            "attempts": _att,
                            "next_at": now + min(60.0 * (2 ** _att), 1800.0),
                            "last_result": "exact_exit_transition_failed",
                        }
                        continue

                    if store.terminalize_entry_attempt(
                        rec.order_attempt_id,
                        "REJECTED",
                        actor="fills_poller",
                        reason="persisted_venue_absent_after_reconciliation",
                        evidence={
                            "client_order_id": coid,
                            "age_s": round(age_s, 1),
                            "ticker": str(ticker) if ticker else None,
                            "live_order_views_checked": ["resting", "executed", "canceled"],
                            "historical_scanned": lookup_metadata.get("historical_scanned"),
                            "historical_orders_scanned": lookup_metadata.get("historical_orders_scanned"),
                        },
                    ):
                        reconciled += 1
                        recon_state.pop(rec.order_attempt_id, None)
                        logger.warning(
                            "[PERSISTED-RECONCILE] terminalized venue-absent "
                            "attempt=%s coid=%s ticker=%s age_s=%.0f",
                            rec.order_attempt_id[:8],
                            coid,
                            ticker or "-",
                            age_s,
                        )
                except Exception as _ee:
                    logger.debug(
                        "[PERSISTED-RECONCILE] attempt=%s failed: %s",
                        rec.order_attempt_id,
                        _ee,
                    )

            _live_ids = {r.order_attempt_id for r in persisted}
            for _k in [k for k in recon_state if k not in _live_ids]:
                recon_state.pop(_k, None)

            if reconciled:
                logger.warning(
                    "[PERSISTED-RECONCILE] reconciled %d stale PERSISTED attempt(s)",
                    reconciled,
                )
        except Exception as _e:
            logger.warning("[PERSISTED-RECONCILE] pass failed: %s", _e)

    async def _do_reconcile(self) -> Dict[str, Any]:
        """Execute one reconciliation cycle."""
        logger.info("[RECONCILE] Starting reconciliation cycle")
        client = self._get_client()
        if not client:
            self._halt_for_reconciliation("no_client")
            return {"status": "no_client"}
        
        try:
            logger.info("[RECONCILE] Connecting to Kalshi execution port")
            await client.connect()

            # First, reconcile any SUBMISSION_UNKNOWN orders.  This is the
            # primary recovery path for lost create-order acks; the in-route
            # fast path only runs a 1.5s ``get_order`` lookup.
            await self._reconcile_submission_unknown_records(client)

            # Reconcile stale PERSISTED attempts (persisted but never
            # claimed for submission) against the venue.  The
            # ACKNOWLEDGED-only expired-market sweep cannot see them.
            await self._reconcile_persisted_attempts(client)

            # Terminalize non-terminal order/exit attempts on expired markets.
            # Resting orders are auto-canceled by the exchange at market close,
            # so a stale ACKNOWLEDGED attempt on an expired ticker is dead
            # bookkeeping that retains reservation state forever.
            await asyncio.to_thread(self._sweep_expired_market_attempts)

            # Get positions from Kalshi through the normalized execution port.
            # Use the fail-closed adapter so missing identity/quantity fields do not
            # silently become ledger entries with implied sides or zero prices.
            logger.info("[RECONCILE] Fetching positions from Kalshi API")
            rest_started_at = time.time()
            pos_response = await client.get_positions()
            positions: List[Dict[str, Any]] = []
            for p in pos_response.positions:
                try:
                    positions.append(port_position_to_ledger_dict(p))
                except PortLedgerAdapterError as exc:
                    raise RuntimeError(f"malformed exchange position: {exc}") from exc

            # Debug logging for reconciliation diagnostics
            if positions:
                logger.debug(f"Reconciliation: Fetched {len(positions)} positions from REST: {[p['market_ticker'] for p in positions]}")
            
            # Run reconciliation
            from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
            ledger = get_fills_ledger()
            if not getattr(ledger, "_load_complete", False):
                raise RuntimeError(
                    f"fills ledger restore incomplete: {getattr(ledger, '_last_load_error', None)}"
                )

            # Check independent signed projections before allowing any cache
            # synchronization or risk-state updates.
            from merid.preflight.p0 import (
                _position_mismatches,
                _reconciliation_quarantined,
                _signed_yes_position_map,
                _trusted_ledger_signed_exposure,
            )
            from merid.event_venues.kalshi.position_cache import get_position_cache

            view = await asyncio.to_thread(ledger.get_canonical_fills)
            ledger_exposure = await asyncio.to_thread(_trusted_ledger_signed_exposure, view)
            exchange_exposure = {
                ticker: cc
                for ticker, cc in _signed_yes_position_map(positions, exchange=False).items()
                if not _reconciliation_quarantined(ticker)
            }
            cache = get_position_cache()
            cached_positions = list(cache.get_all_positions(validate_freshness=False).values())
            cache_exposure = {
                ticker: cc
                for ticker, cc in _signed_yes_position_map(cached_positions, exchange=False).items()
                if not _reconciliation_quarantined(ticker)
            }
            mismatches = (
                _position_mismatches(exchange_exposure, ledger_exposure, "ledger")
                + _position_mismatches(exchange_exposure, cache_exposure, "cache")
            )
            if mismatches:
                # Kalshi books positions at fill time while the local ledger
                # and cache converge through the independent ~10s ingest poll
                # — an exchange-vs-ledger delta a few seconds old is
                # propagation lag, not divergence (observed live 2026-11-03:
                # exchange=224 vs ledger=0 latched a ~3h entry halt; the same
                # cycle's ingest recorded the fill 4s later and the canonical
                # reconciler MATCHED 9s after that).
                #
                # 2026-11-03 fix: the single ingest+recheck still raced — the
                # exchange snapshot was captured before the fill and the
                # ledger view before the ingest commit, so a fresh fill
                # showed exchange=224/ledger=0 even after the retry.  Recheck
                # in a bounded loop that re-ingests fills AND re-fetches
                # exchange positions each round so both sides are compared at
                # the same instant; a genuine divergence survives every round
                # and still halts this cycle.
                _recheck_budget_s = float(
                    _os.environ.get("MERID_RECON_MISMATCH_RECHECK_S", "10")
                )
                _recheck_sleep_s = float(
                    _os.environ.get("MERID_RECON_MISMATCH_RECHECK_INTERVAL_S", "2")
                )
                _recheck_deadline = time.monotonic() + _recheck_budget_s
                _round = 0
                while mismatches and time.monotonic() < _recheck_deadline:
                    _round += 1
                    logger.warning(
                        "[RECONCILE] mismatch detected, ingest+refetch recheck round=%d: %s",
                        _round,
                        mismatches[:5],
                    )
                    try:
                        await self._do_poll()
                    except Exception as _poll_exc:
                        logger.warning(
                            "[RECONCILE] ingest-before-recheck failed: %s", _poll_exc
                        )
                    # The exchange snapshot is stale by the ingest window —
                    # re-fetch it so the comparison is same-instant.
                    try:
                        _pos_resp = await client.get_positions()
                        _positions_re: List[Dict[str, Any]] = []
                        for _p in _pos_resp.positions:
                            _positions_re.append(port_position_to_ledger_dict(_p))
                        exchange_exposure = {
                            ticker: cc
                            for ticker, cc in _signed_yes_position_map(
                                _positions_re, exchange=False
                            ).items()
                            if not _reconciliation_quarantined(ticker)
                        }
                        positions = _positions_re
                    except PortLedgerAdapterError as exc:
                        raise RuntimeError(
                            f"malformed exchange position: {exc}"
                        ) from exc
                    except Exception as _pos_exc:
                        logger.warning(
                            "[RECONCILE] positions re-fetch failed during recheck: %s",
                            _pos_exc,
                        )
                    view = await asyncio.to_thread(ledger.get_canonical_fills)
                    ledger_exposure = await asyncio.to_thread(
                        _trusted_ledger_signed_exposure, view
                    )
                    cached_positions = list(
                        cache.get_all_positions(validate_freshness=False).values()
                    )
                    cache_exposure = {
                        ticker: cc
                        for ticker, cc in _signed_yes_position_map(
                            cached_positions, exchange=False
                        ).items()
                        if not _reconciliation_quarantined(ticker)
                    }
                    mismatches = (
                        _position_mismatches(exchange_exposure, ledger_exposure, "ledger")
                        + _position_mismatches(exchange_exposure, cache_exposure, "cache")
                    )
                    if mismatches and time.monotonic() < _recheck_deadline:
                        await asyncio.sleep(_recheck_sleep_s)
                if not mismatches and _round:
                    logger.info(
                        "[RECONCILE] mismatch resolved after %d ingest+refetch round(s) — transient ingest lag, not divergence",
                        _round,
                    )
            if mismatches:
                raise RuntimeError(f"signed position mismatch: {mismatches[:5]}")

            report = await ledger.reconcile_with_kalshi_positions(positions)
            self._last_reconcile_report = report
            if not isinstance(report, dict) or report.get("status") != "ok":
                raise RuntimeError(f"ledger reconciliation did not match: {report}")
            
            # CRITICAL FIX: Integrate position drift detector
            # Compare REST position, derived position (ledger replay), and live cache
            try:
                from merid.event_venues.kalshi.position_drift_detector import get_position_drift_detector
                from merid.event_venues.kalshi.position_cache import get_position_cache
                
                drift_detector = get_position_drift_detector()
                cache = get_position_cache()
                
                # Check drift for each position
                for rest_pos in positions:
                    market_id = rest_pos.get("market_ticker") or rest_pos.get("ticker")
                    if not market_id:
                        continue
                    
                    # Get REST position
                    rest_contracts = rest_pos.get("contracts", 0)
                    rest_qcc = rest_pos.get("quantity_cc", 0)

                    # Get derived position from ledger
                    derived_pos = await ledger.compute_position_from_fills_async(market_id)
                    ledger_contracts = derived_pos.get("contracts", 0) if derived_pos else 0
                    ledger_qcc = derived_pos.get("quantity_cc", 0) if derived_pos else 0

                    # Get live cache position
                    cache_pos = cache.get_position(market_id)
                    cache_contracts = cache_pos.contracts if cache_pos else 0
                    cache_qcc = cache_pos.quantity_cc if cache_pos else 0
                    
                    # Check drift
                    # Extract agent_id from position if available, otherwise use market ticker
                    agent_id = cache_pos.agent_id if cache_pos else "BTC_15M"

                    # Fail-closed: missing/inconsistent REST side is a data-quality
                    # failure, not a YES default.
                    try:
                        rest_side = require_consistent_outcome_side(
                            rest_pos,
                            context=f"fills_poller ticker={market_id}",
                        )
                    except SideValidationError as side_err:
                        raise RuntimeError(
                            f"invalid REST position side for {market_id}: {side_err}"
                        ) from side_err

                    drift_event = await drift_detector.check_drift(
                        market_id=market_id,
                        agent_id=agent_id,
                        rest_position={"contracts": rest_contracts, "quantity_cc": rest_qcc, "side": rest_side} if rest_side else None,
                        ledger_position={"contracts": ledger_contracts, "quantity_cc": ledger_qcc} if derived_pos else None,
                        cache_position={"contracts": cache_contracts, "quantity_cc": cache_qcc} if cache_pos else None
                    )
                    
                    if drift_event and drift_event.severity.value in ("error", "critical"):
                        # Trigger active reconciliation for critical drifts
                        from merid.event_venues.kalshi.active_reconciliation import get_active_reconciliation, InvariantCategory
                        active_recon = get_active_reconciliation()
                        await active_recon.handle_violation(
                            category=InvariantCategory.POSITION_DRIFT,
                            description=drift_event.description,
                            context={
                                "market_id": market_id,
                                "rest_contracts": rest_contracts,
                                "ledger_contracts": ledger_contracts,
                                "cache_contracts": cache_contracts
                            },
                            severity=drift_event.severity.value
                        )
                        raise RuntimeError(
                            f"position drift for {market_id}: {drift_event.description}"
                        )
            except Exception as drift_err:
                raise RuntimeError(f"position drift detection failed: {drift_err}") from drift_err
            
            # Sync position cache with ground truth from Kalshi REST API
            # FIX 7: REST as primary source - always use REST API positions as primary source
            # Fills ledger is only for fills history, not position state
            # Orders do NOT count as positions - only actual open positions from REST API
            if report.get("status") in ("ok", "degraded", "broken"):
                try:
                    from merid.event_venues.kalshi.position_cache import get_position_cache
                    cache = get_position_cache()

                    # Re-check under the cache mutex, then refresh verification
                    # without rebuilding or clearing live position state.
                    # Dispositions: APPLIED / CONFIRMED_UNCHANGED /
                    # SUPERSEDED_BY_NEWER_REFRESH are all accepted outcomes;
                    # only a genuine content mismatch raises (FAILED).
                    _snap_disposition = await cache.confirm_matched_rest_projection(
                        exchange_exposure,
                        rest_started_at,
                        caller="fills_poller.reconcile",
                    )
                    logger.info(
                        "Position cache verified against REST: %d positions (decision=%s)",
                        len(positions),
                        _snap_disposition,
                    )
                    
                    # HIGH-1 FIX: Detect cache vs ledger position divergence.
                    # Cache is WS-event-driven; ledger is the source of truth.
                    # Divergence > _CACHE_LEDGER_DIVERGENCE_THRESHOLD contracts triggers an alert.
                    _CACHE_LEDGER_DIVERGENCE_THRESHOLD = 5
                    try:
                        _cache_positions = cache.get_all_positions()
                        _ledger_positions = ledger.compute_net_positions()
                        _divs = []
                        for _t in set(_cache_positions) | set(_ledger_positions):
                            _cache_qty = abs(getattr(_cache_positions.get(_t), "contracts", 0))
                            _ledger_qty = abs(_ledger_positions.get(_t, 0))
                            if abs(_cache_qty - _ledger_qty) > _CACHE_LEDGER_DIVERGENCE_THRESHOLD:
                                _divs.append(
                                    f"{_t}: cache={_cache_qty} ledger={_ledger_qty}"
                                )
                        if _divs:
                            # P2: Cache vs ledger divergence is expected - cache is WS-event-driven
                            # while ledger is source of truth. Small divergences are normal during
                            # high-volume periods. Only log at debug for forensic analysis.
                            logger.debug(
                                "Position cache vs fills-ledger divergence detected "
                                "(%d markets above %d-contract threshold): %s | "
                                "This is expected P2 behavior during execution overlap",
                                len(_divs),
                                _CACHE_LEDGER_DIVERGENCE_THRESHOLD,
                                "; ".join(_divs[:5]),
                            )
                    except Exception as _div_exc:
                        logger.debug("Cache vs ledger divergence check skipped: %s", _div_exc)

                except Exception as _cache_err:
                    raise RuntimeError(f"position cache sync failed: {_cache_err}") from _cache_err

            if report.get("status") == "broken":
                # P0: Only broken status indicates ghost trades (positions without fills)
                # This is a critical data integrity issue
                logger.error(f"Fills reconciliation BROKEN (ghost trades): {report.get('divergences', [])}")
            elif report.get("status") == "degraded":
                # P2: Degraded status indicates minor divergences (<5%) between computed
                # positions and Kalshi-reported positions. This is expected during active
                # trading as fills propagate through the system. Not a critical issue.
                divergence_count = report.get('divergence_count', 0)
                logger.info(
                    "Fills reconciliation degraded: %d minor divergences (expected during execution)",
                    divergence_count
                )

            # ── Settlement detection → wins/losses recording ────────────────────
            # Markets with fills but no Kalshi position have settled.
            # Fire AgentPerformanceTracker.record_outcome() once per market.
            settled = [
                t for t in report.get("settled_tickers", [])
                if t not in self._settlement_notified
            ]
            if settled:
                await self._fire_settlement_outcomes(client, settled)
            
            # Record EOD snapshot if day has changed (for accurate daily PnL calculation)
            try:
                from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
                ledger = get_fills_ledger()
                ledger.maybe_record_eod_snapshot()
            except Exception as e:
                logger.debug("Failed to record EOD snapshot: %s", e)

            # Auto-recovery: this cycle passed every check end-to-end, so a
            # prior RECONCILIATION_DIVERGENCE halt is resolved.  Per the
            # operator contract the transition goes through RECOVERY_RUNNING
            # and completes only with verified evidence plus a durable
            # ``live_runtime_recovery_passed`` record — verified inside
            # complete_runtime_recovery().  Evidence is probed (never assumed)
            # and pre-screened BEFORE entering RECOVERY_RUNNING: an incomplete
            # probe leaves the machine halted so the next reconcile cycle
            # retries.  On a commit-time refusal the machine returns to
            # LIVE_ENTRIES_HALTED with the original reason codes so the
            # RECONCILIATION_DIVERGENCE matcher keeps working — the previous
            # unconditional transition parked the process in RECOVERY_RUNNING
            # forever (fill_watermark_missing when no unmatched fill had ever
            # initialized the circuit-breaker watermark), which is why every
            # reconciliation halt required a manual restart.
            # Kill-switch: MERID_RECON_AUTO_RECOVERY=0 restores
            # manual-restart behavior.
            try:
                if _os.environ.get("MERID_RECON_AUTO_RECOVERY", "1").lower() not in (
                    "0", "false", "off",
                ):
                    from merid.observability.live_runtime_state import (
                        collect_runtime_recovery_evidence,
                        get_live_runtime_state,
                        runtime_recovery_evidence_missing,
                    )
                    _lrs = get_live_runtime_state()
                    _lrs_dict = _lrs.to_dict()
                    if (
                        _lrs_dict.get("state") == "LIVE_ENTRIES_HALTED"
                        and "RECONCILIATION_DIVERGENCE"
                        in (_lrs_dict.get("reason_codes") or [])
                    ):
                        _orig_reason = (
                            _lrs_dict.get("reason")
                            or "fills_reconciliation_failed"
                        )
                        _orig_codes = list(
                            _lrs_dict.get("reason_codes") or []
                        )
                        evidence = collect_runtime_recovery_evidence(
                            resolved_failure=True,
                            fill_watermark_at_halt=getattr(
                                self, "_halted_fill_watermark", None
                            ),
                        )
                        evidence["recovery"] = "reconciliation_recheck_passed"
                        evidence["reconciliation_snapshot_id"] = (
                            f"recon_{rest_started_at:.0f}"
                        )
                        missing = runtime_recovery_evidence_missing(evidence)
                        if missing:
                            logger.warning(
                                "[RECONCILE] recovery evidence incomplete (%s) "
                                "— staying halted; retry next reconcile cycle",
                                missing,
                            )
                        else:
                            _lrs.transition(
                                "RECOVERY_RUNNING",
                                "reconciliation_recovery_evaluation",
                                ["RECOVERY_EVALUATION"],
                            )
                            if not _lrs.complete_runtime_recovery(
                                "reconciliation_recheck_passed", evidence
                            ):
                                _lrs.transition(
                                    "LIVE_ENTRIES_HALTED",
                                    _orig_reason,
                                    _orig_codes,
                                )
            except Exception as _rec_exc:
                logger.warning(
                    "[RECONCILE] auto-recovery evaluation failed: %s", _rec_exc
                )

            return report
            
        except Exception as e:
            self._reconcile_errors += 1
            logger.warning(f"Reconciliation error: {e}")
            self._halt_for_reconciliation(str(e))
            return {"status": "error", "message": str(e)}

    def _halt_for_reconciliation(self, detail: str) -> None:
        """Stop new entries without interfering with protective services."""
        logger.error("[RECONCILE] halting entries: %s", detail)
        try:
            # Capture the trusted fill watermark at halt time — the recovery
            # path requires the watermark to be current and non-regressing.
            # The circuit-breaker watermark only exists after an unmatched
            # fill initializes it, so fall back to the fills ledger's newest
            # fill timestamp (same fallback collect_runtime_recovery_evidence
            # uses) — otherwise the at-halt baseline is always None and the
            # non-regression check can never run.
            try:
                from merid.governance.trading_circuit_breaker import (
                    get_trading_circuit_breaker,
                )
                self._halted_fill_watermark = getattr(
                    get_trading_circuit_breaker(), "_http_fill_watermark", None
                )
            except Exception:
                self._halted_fill_watermark = None
            if self._halted_fill_watermark is None:
                try:
                    from merid.event_venues.kalshi.fills_ledger import (
                        get_fills_ledger,
                    )
                    _ledger_fills = getattr(
                        get_fills_ledger(), "_fills", {}
                    ) or {}
                    _ledger_wm = []
                    for _lf in _ledger_fills.values():
                        _ct = getattr(_lf, "created_time", None)
                        if _ct is None:
                            continue
                        if getattr(_ct, "tzinfo", None) is None:
                            try:
                                _ct = _ct.replace(tzinfo=timezone.utc)
                            except Exception:
                                continue
                        _ledger_wm.append(_ct)
                    if _ledger_wm:
                        self._halted_fill_watermark = max(_ledger_wm)
                except Exception:
                    pass
            from merid.observability.live_runtime_state import get_live_runtime_state
            get_live_runtime_state().halt_entries(
                f"fills_reconciliation_failed: {detail}", ["RECONCILIATION_DIVERGENCE"]
            )
        except Exception as exc:
            logger.critical("[RECONCILE] Failed to persist entry halt: %s", exc, exc_info=True)
    
    async def _backfill_loop(self) -> None:
        """Periodic full backfill for completeness with circuit breaker protection."""
        # Wait for startup
        await asyncio.sleep(30)

        while not self._shutdown.is_set():
            # BUG-38: Check circuit breaker before attempting backfill
            if self._backfill_circuit_open:
                if self._should_close_backfill_circuit():
                    self._backfill_circuit_open = False
                    logger.info("Backfill circuit breaker closed - resuming backfill")
                else:
                    logger.debug("Backfill circuit breaker open - skipping cycle")
                    try:
                        await asyncio.wait_for(
                            self._shutdown.wait(),
                            timeout=self._backfill_interval
                        )
                    except asyncio.TimeoutError:
                        pass
                    continue

            try:
                await self._do_backfill()
                # Reset failure counter on success
                self._backfill_failures_1h = 0
            except Exception as e:
                logger.warning(f"Backfill failed: {e}", exc_info=True)
                self._record_backfill_failure()

            try:
                await asyncio.wait_for(
                    self._shutdown.wait(),
                    timeout=self._backfill_interval
                )
            except asyncio.TimeoutError:
                pass

    async def _cache_cleanup_loop(self) -> None:
        """Periodic position cache cleanup to remove expired positions.
        
        Runs every 15 minutes (default) to ensure the position cache doesn't
        accumulate stale positions from expired 15-minute markets.
        """
        # Wait for startup
        await asyncio.sleep(30)
        logger.info("[CACHE-CLEANUP] Starting position cache cleanup loop")

        while not self._shutdown.is_set():
            try:
                from merid.event_venues.kalshi.position_cache import get_position_cache
                cache = get_position_cache()
                if cache:
                    removed = await cache.clear_expired_positions()
                    logger.info(f"[CACHE-CLEANUP] Cleanup cycle completed: {removed} expired positions removed")
                else:
                    logger.warning("[CACHE-CLEANUP] Position cache not available for cleanup")
            except Exception as e:
                logger.warning(f"Position cache cleanup failed: {e}", exc_info=True)

            try:
                await asyncio.wait_for(
                    self._shutdown.wait(),
                    timeout=self._cache_cleanup_interval
                )
            except asyncio.TimeoutError:
                pass

    def _record_backfill_failure(self) -> None:
        """Record a backfill failure and open circuit if threshold exceeded (BUG-38)."""
        now = datetime.now(timezone.utc)
        self._backfill_last_failure_time = now
        self._backfill_failures_1h += 1

        # Open circuit after 5 failures
        if self._backfill_failures_1h >= 5:
            self._backfill_circuit_open = True
            self._backfill_circuit_opened_at = now
            logger.error(
                f"Backfill circuit breaker OPENED after {self._backfill_failures_1h} failures. "
                f"Pausing backfill for 5 minutes."
            )

    def _should_close_backfill_circuit(self) -> bool:
        """Check if circuit should be closed (5-minute timeout) (BUG-38)."""
        if not self._backfill_circuit_opened_at:
            return True
        now = datetime.now(timezone.utc)
        # Circuit stays open for 5 minutes
        return (now - self._backfill_circuit_opened_at).total_seconds() >= 300

    def get_backfill_circuit_status(self) -> Dict[str, Any]:
        """Get circuit breaker status for monitoring (BUG-36 metrics)."""
        return {
            "circuit_open": self._backfill_circuit_open,
            "failures_1h": self._backfill_failures_1h,
            "last_failure": self._backfill_last_failure_time.isoformat() if self._backfill_last_failure_time else None,
            "opened_at": self._backfill_circuit_opened_at.isoformat() if self._backfill_circuit_opened_at else None,
        }
    
    async def _do_backfill(self) -> int:
        """Execute full backfill of recent fills (last 24h) with retry logic."""
        max_retries = 3
        base_delay = 2.0  # seconds

        for attempt in range(max_retries):
            try:
                return await self._execute_backfill()
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)  # Exponential backoff: 2s, 4s, 8s
                    logger.warning(f"Backfill attempt {attempt + 1} failed: {e}. Retrying in {delay}s...")
                    await asyncio.sleep(delay)
                else:
                    logger.error(f"Backfill failed after {max_retries} attempts: {e}", exc_info=True)
                    return 0
        return 0

    async def _reconcile_unverified_router_mirrors(self, client, ledger) -> int:
        """Resolve old provisional router mirrors through bounded fills-archive reads.

        ``live_router_*`` rows are local intent/ack evidence, not venue
        executions.  Normally the HTTP/WS fill arrives within seconds and the
        mirror is superseded.  If that delivery was missed, the row otherwise
        remains provisional forever: canonical accounting excludes it, entry
        lineage stays unresolved, and realized PnL is understated.  The normal
        24h backfill cannot heal old cases, so each deep backfill cycle performs
        a small order-scoped lookup in both fills tiers for long-unconfirmed
        mirrors.  Ledger fill-id dedupe makes overlap with the broad backfill
        harmless; absence of a venue fill never promotes or terminalizes the
        mirror.
        """
        if _os.getenv("MERID_ROUTER_MIRROR_FILL_RECONCILE", "1") in ("0", "false", "no"):
            return 0
        try:
            mirrors = ledger.unresolved_router_fills(
                min_age_seconds=float(_os.getenv("MERID_ROUTER_MIRROR_MIN_AGE_S", "300")),
                live_only=False,
            )
        except Exception as exc:
            logger.debug("Router-mirror fill reconcile: unable to enumerate mirrors: %s", exc)
            return 0
        if not mirrors:
            return 0

        max_rows = int(_os.getenv("MERID_ROUTER_MIRROR_RECONCILE_MAX_ROWS", "10"))
        healed = 0
        for mirror in mirrors[:max_rows]:
            order_id = getattr(mirror, "order_id", None)
            if not order_id:
                continue
            port_fills: List[Any] = []
            seen_fill_ids = set()
            for method_name in ("get_historical_fills", "get_fills"):
                try:
                    method = getattr(client, method_name)
                    response = await method(limit=1000, order_id=order_id)
                    for fill in list(getattr(response, "fills", []) or []):
                        if getattr(fill, "order_id", None) != order_id:
                            continue
                        fid = getattr(fill, "fill_id", None) or getattr(fill, "trade_id", None)
                        if fid and fid in seen_fill_ids:
                            continue
                        if fid:
                            seen_fill_ids.add(fid)
                        port_fills.append(fill)
                except Exception as exc:
                    logger.debug(
                        "Router-mirror fill reconcile: %s failed for order=%s: %s",
                        method_name,
                        order_id,
                        exc,
                    )
            if not port_fills:
                continue

            ledger_fills: List[Dict[str, Any]] = []
            for fill in port_fills:
                try:
                    ledger_fills.append(port_fill_to_ledger_dict(fill))
                except PortLedgerAdapterError as exc:
                    logger.warning(
                        "Router-mirror fill reconcile: malformed authoritative fill order=%s: %s",
                        order_id,
                        exc,
                    )
            if not ledger_fills:
                continue
            try:
                before_ids = set(ledger._fills)
                new_count, _ = await ledger.ingest_http_fills(ledger_fills, agent_map=None)
                # Promotion rewrites the mirror row in-place to the
                # authoritative fill id and ingest_http_fills intentionally
                # consumes it as a duplicate.  Count those id rewrites as
                # healed evidence even though new_count remains zero.
                promoted_ids = [
                    str(raw.get("fill_id") or raw.get("trade_id") or "")
                    for raw in ledger_fills
                    if str(raw.get("fill_id") or raw.get("trade_id") or "") in ledger._fills
                    and str(raw.get("fill_id") or raw.get("trade_id") or "") not in before_ids
                ]
                healed_count = max(int(new_count or 0), len(promoted_ids))
                healed += healed_count
                if healed_count:
                    logger.warning(
                        "[ROUTER-MIRROR-FILL-HEALED] order=%s ticker=%s authoritative_fills=%d",
                        order_id,
                        getattr(mirror, "market_ticker", ""),
                        healed_count,
                    )
                    # Startup settlement repair necessarily runs before this
                    # late archive heal.  Re-run the bounded market-local pass
                    # now so a pre-existing pseudo-row synthesized from the
                    # unproven mirror is corrected to the authoritative
                    # residual (null losing payouts become explicit zero, and
                    # any winning payout becomes visible).
                    try:
                        settlement_changed = await ledger._repair_settlement_rows_after_canonicalization(
                            {str(getattr(mirror, "market_ticker", "") or "")}
                        )
                        if settlement_changed:
                            await ledger._persist()
                            logger.warning(
                                "[ROUTER-MIRROR-SETTLEMENT-REPAIR] ticker=%s rows=%d",
                                getattr(mirror, "market_ticker", ""),
                                settlement_changed,
                            )
                    except Exception as repair_exc:
                        logger.warning(
                            "[ROUTER-MIRROR-SETTLEMENT-REPAIR] ticker=%s failed: %s",
                            getattr(mirror, "market_ticker", ""),
                            repair_exc,
                        )
            except Exception as exc:
                logger.warning(
                    "Router-mirror fill reconcile: ingest failed for order=%s: %s",
                    order_id,
                    exc,
                )
        if len(mirrors) > max_rows:
            logger.warning(
                "[ROUTER-MIRROR-FILL-RECONCILE] %d unresolved mirrors exceed per-cycle cap=%d",
                len(mirrors),
                max_rows,
            )
        return healed

    async def _execute_backfill(self) -> int:
        """Execute the actual backfill logic (extracted for retry wrapping)."""
        client = self._get_client()
        if not client:
            return 0

        await client.connect()

        # Get last 24h of fills through the normalized execution port
        # Kalshi API expects milliseconds since epoch
        since_ts = int((datetime.now(timezone.utc) - timedelta(hours=24)).timestamp() * 1000)
        response = await client.get_fills(limit=500, since_ts=since_ts)
        self._note_fills_watermark(response.fills)
        all_fills = list(response.fills)

        # Live /portfolio/fills is a moving recent tier, not a complete 24h
        # archive.  Union it with the historical tier over the same bounded
        # window; ledger fill_id dedupe makes overlap harmless, while an
        # archive outage must not block the still-valuable live-tier ingest.
        try:
            historical = await client.get_historical_fills(
                limit=1000,
                since_ts=since_ts,
            )
            all_fills.extend(historical.fills)
        except Exception as hist_exc:
            logger.warning(
                "FillsPoller backfill: historical fills tier unavailable; live tier only: %s",
                hist_exc,
            )

        fills: List[Dict[str, Any]] = []
        for fill in all_fills:
            try:
                fills.append(port_fill_to_ledger_dict(fill))
            except PortLedgerAdapterError as exc:
                self._fills_ingestion_errors += 1
                logger.warning(
                    "FillsPoller backfill: skipping malformed fill from port: %s",
                    exc,
                    extra={"field": exc.field, "value": str(exc.value)},
                )

        if not fills:
            return 0

        from merid.event_venues.kalshi.fills_ledger import get_fills_ledger
        ledger = get_fills_ledger()

        # No agent map for backfill — just ensure completeness (no fill_bus: avoid toast spam)
        new_count, _ = await ledger.ingest_http_fills(fills, agent_map=None)

        mirror_healed = await self._reconcile_unverified_router_mirrors(client, ledger)

        if new_count > 0:
            logger.info(f"Backfill added {new_count} fills (from {len(fills)} fetched)")
        if mirror_healed:
            logger.info("Backfill healed %d authoritative fills for unresolved router mirrors", mirror_healed)

        return new_count + mirror_healed
    
    # ── Helpers ───────────────────────────────────────────────────────────────
    
    def _get_client(self):
        """Get the normalized KalshiExecutionPort for fills/poll lifecycle reads.

        All account-affecting reads (fills, positions, market state for settlement)
        go through `KalshiExecutionPort` so the poller, the router, and the ledger
        share the same normalized lifecycle DTOs and cannot drift on raw client
        field conventions.
        """
        try:
            from merid.event_venues.kalshi.port import get_kalshi_execution_port

            return get_kalshi_execution_port()
        except Exception as e:
            logger.warning(f"Kalshi execution port unavailable: {e}")
            return None

    # NOTE: DTO -> ledger conversion has moved to
    # `merid.event_venues.kalshi.port_ledger_adapter` where it is tested as a
    # fail-closed contract boundary.  The FillsPoller just calls those helpers.
    
    def _build_agent_map(self) -> Dict[str, str]:
        """Build mapping of client_order_id -> agent_id from active agents."""
        agent_map = {}
        
        try:
            from merid.prediction.agent_grid_15m import get_agent_grid
            grid = get_agent_grid()
            
            for agent in grid.agents:
                if hasattr(agent, 'state') and hasattr(agent.state, 'pending_orders'):
                    for order in agent.state.pending_orders:
                        coid = order.get('client_order_id')
                        if coid:
                            agent_map[coid] = agent.agent_id
        except Exception as e:
            logger.debug(f"Agent map build failed: {e}")

        return agent_map
    
    async def _fire_settlement_outcomes(self, client: Any, tickers: List[str]) -> None:
        """Fetch settlement results from Kalshi and record wins/losses in AgentPerformanceTracker.

        Called once per settled market, immediately after reconciliation detects that
        Kalshi no longer reports a position for a market we have fills for.
        """
        for ticker in tickers:
            # Historical test fills in the ledger (KXTEST-*, KX-SK, etc.) are
            # not real markets; fetching them just spams 404s.
            if _is_test_ticker(ticker):
                logger.debug("settlement: skipping test ticker %s", ticker)
                continue
            try:
                # Fetch market to determine YES/NO settlement result
                settled_yes: Optional[bool] = None
                try:
                    await client.connect()
                    market_result = await client.get_market(ticker)
                    if market_result and market_result.success and market_result.market:
                        market = market_result.market
                        if getattr(market, "resolved", False):
                            res = (getattr(market, "resolution", "") or "").lower()
                            raw = getattr(market, "raw_data", {}) or {}
                            result_str = str(raw.get("result", "")).lower()
                            if res in ("yes", "true", "1") or result_str in ("yes", "true", "1"):
                                settled_yes = True
                            elif res in ("no", "false", "0") or result_str in ("no", "false", "0"):
                                settled_yes = False
                    # The /markets endpoint for finalized 15m contracts no longer
                    # includes the result.  Fall back to the canonical settlement
                    # poller cache, which parses /portfolio/settlements.
                    if settled_yes is None:
                        try:
                            from merid.event_venues.kalshi.settlement_poller import get_settlement_poller, SettlementStatus
                            kalshi_client = client
                            if hasattr(client, "_client"):
                                kalshi_client = client._client
                            poller = get_settlement_poller(kalshi_client)
                            cached = poller.get_settlement(ticker) if poller else None
                            if cached and cached.status == SettlementStatus.SETTLED:
                                if cached.settlement_price_cents == 100:
                                    settled_yes = True
                                elif cached.settlement_price_cents == 0:
                                    settled_yes = False
                        except Exception:
                            pass
                except Exception as _mkt_exc:
                    # A 404 is not an authoritative settlement outcome.
                    status_code = getattr(_mkt_exc, "status_code", None)
                    err_str = str(_mkt_exc).lower()
                    if status_code == 404 or "not found" in err_str or "not_found" in err_str:
                        logger.info(
                            "settlement: market %s not found (404), retaining for retry",
                            ticker,
                        )
                    logger.debug("settlement: market fetch for %s failed: %s", ticker, _mkt_exc)

                # Record in AgentPerformanceTracker
                from merid.prediction.agent_performance_tracker import get_agent_performance_tracker
                tracker = get_agent_performance_tracker()

                # BUG-D3 fix: access _open_trades only under the tracker's _fill_lock.
                # Use a snapshot to check existence and read side for the fallback inference,
                # then let record_outcome() do the thread-safe pop.
                with tracker._fill_lock:
                    matching_keys = [k for k in tracker._open_trades if k.endswith(f":{ticker}")]
                    if not matching_keys:
                        logger.debug("settlement: no open APT trade for %s, retaining for retry", ticker)
                        continue
                    _side_hint = tracker._open_trades[matching_keys[0]].side

                if settled_yes is None:
                    _require_api = _os.getenv(
                        "MERID_SETTLEMENT_REQUIRE_API_RESULT", ""
                    ).strip().lower() in ("1", "true", "yes", "on")
                    if _require_api:
                        logger.error(
                            "[SETTLEMENT-AUDIT] MERID_SETTLEMENT_REQUIRE_API_RESULT=true but Kalshi API "
                            "returned no outcome for %s — skipping record_outcome. "
                            "Will retry on next reconcile cycle.",
                            ticker,
                        )
                        continue

                    # DO NOT infer the market outcome from the position side. That would credit a win for
                    # the held side regardless of the actual result and corrupt PnL/ledger. Retry the API
                    # on the next reconcile cycle.
                    logger.warning(
                        "[SETTLEMENT-AUDIT] No authoritative outcome for %s from Kalshi API; "
                        "position side is %s. Skipping record_outcome and will retry. "
                        "Set MERID_SETTLEMENT_REQUIRE_API_RESULT=true to hard-fail instead.",
                        ticker,
                        _side_hint,
                    )
                    continue
                else:
                    logger.info("[SETTLEMENT-AUDIT] %s settled_yes=%s (from Kalshi API)", ticker, settled_yes)

                settlement_cents = 100 if settled_yes else 0
                tracker.record_outcome(
                    market_id=ticker,
                    settled_yes=settled_yes,
                    settlement_price_cents=settlement_cents,
                )
                self._settlement_notified[ticker] = time.time()
                if len(self._settlement_notified) > self._settlement_notified_max:
                    evict_count = len(self._settlement_notified) // 2
                    for _ in range(evict_count):
                        self._settlement_notified.popitem(last=False)
                logger.info("settlement: record_outcome fired for %s (settled_yes=%s)", ticker, settled_yes)

            except Exception as _exc:
                logger.warning("settlement outcome recording failed for %s: %s", ticker, _exc)

    # ── Public API ──────────────────────────────────────────────────────────────

    def get_health(self) -> Dict[str, Any]:
        """Get poller health for status checks."""
        return {
            "running": self._running,
            "polls_completed": self._polls_completed,
            "polls_failed": self._polls_failed,
            "fills_ingested": self._fills_ingested,
            "fills_ingestion_errors": self._fills_ingestion_errors,  # NEW
            "reconcile_errors": self._reconcile_errors,  # NEW
            "fill_sync": self._fill_sync_health(),
            "last_poll_time": self._last_poll_time.isoformat() if self._last_poll_time else None,
            "last_reconcile_time": self._last_reconcile_time.isoformat() if self._last_reconcile_time else None,
            "last_error": self._last_error,
            "reconciliation": self._last_reconcile_report,
            "backfill_circuit": self.get_backfill_circuit_status(),  # BUG-36: metrics
        }
    
    async def reconcile_now(self) -> Dict[str, Any]:
        """Immediate poll + reconcile (for API / manual repair).
        
        Returns:
            Dict with keys:
            - poll_new_fills: int count of new fills from poll
            - reconcile: dict with reconciliation report or error info
        """
        poll_new: int = 0
        try:
            poll_new = await self._do_poll()
        except Exception as e:
            logger.warning("reconcile_now poll failed: %s", e, exc_info=True)
        
        rep: Dict[str, Any]
        try:
            rep = await self._do_reconcile()
        except Exception as e:
            logger.warning("reconcile_now reconcile failed: %s", e, exc_info=True)
            rep = {"status": "error", "message": str(e)}
        return {"poll_new_fills": poll_new, "reconcile": rep}

    def set_intervals(self, 
                      poll: Optional[float] = None,
                      reconcile: Optional[float] = None,
                      backfill: Optional[float] = None) -> None:
        """Adjust polling intervals (for testing/tuning)."""
        if poll is not None:
            self._poll_interval = poll
        if reconcile is not None:
            self._reconcile_interval = reconcile
        if backfill is not None:
            self._backfill_interval = backfill


# Profile-aware singleton accessor to prevent legacy/production contamination
_pollers: Dict[str, Optional[FillsPoller]] = {}
_poller_lock = threading.Lock()


def get_fills_poller(profile: Optional[str] = None) -> FillsPoller:
    """Get the profile-aware singleton FillsPoller instance.
    
    Args:
        profile: Optional profile name. If None, uses current MERID_PROFILE env var.
                This ensures legacy and production stacks get separate instances.
    
    Returns:
        FillsPoller instance for the specified profile.
    """
    import os
    if profile is None:
        profile = os.getenv("MERID_PROFILE", "default")
    
    global _pollers
    if profile not in _pollers or _pollers[profile] is None:
        with _poller_lock:
            # Double-checked: verify poller is still None inside lock
            if profile not in _pollers or _pollers[profile] is None:
                _pollers[profile] = FillsPoller()
    return _pollers[profile]


__all__ = ["FillsPoller", "get_fills_poller"]
