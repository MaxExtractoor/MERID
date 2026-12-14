"""2026-11-12 incident regression: the position-monitor poll loop froze
with ``_running=True`` — positions kept exit policies on paper but nothing
evaluated them (SOL rode to ~0c, XRP only exited via the auxiliary
stop-candidate path).  The watchdog must restart a dead poll task and
flag a hung one without ever running two poll loops concurrently.
"""

import asyncio
import threading
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from merid.position_management.exit_audit import ExitPriceSnapshot
from merid.position_management.position import Position, PositionSide
from merid.position_management.position_monitor import PositionMonitor


def _monitor() -> PositionMonitor:
    return PositionMonitor(poll_interval=0.05)


def _patch_empty_startup_cache(monkeypatch, mon: PositionMonitor) -> None:
    import merid.event_venues.kalshi.position_cache as position_cache_module

    class _EmptyCache:
        def get_all_positions(self, validate_freshness=False):
            return {}

    monkeypatch.setattr(
        position_cache_module, "get_position_cache", lambda: _EmptyCache()
    )
    monkeypatch.setattr(mon, "_cleanup_stale_exit_in_flight_on_startup", lambda: None)


async def test_watchdog_restarts_dead_poll_task():
    mon = _monitor()
    mon._running = True
    mon._watchdog_interval = 0.01

    finished = asyncio.Event()

    async def _dead_poll():
        finished.set()

    dead_task = asyncio.create_task(_dead_poll())
    mon._task = dead_task
    wd = asyncio.create_task(mon._watchdog_loop())
    try:
        await asyncio.wait_for(finished.wait(), timeout=2.0)
        # Watchdog should observe task.done() and install a fresh poll loop.
        for _ in range(200):
            if mon._task is not dead_task and mon._task is not None:
                break
            await asyncio.sleep(0.01)
        assert mon._task is not None
        assert mon._task is not dead_task
    finally:
        mon._running = False
        wd.cancel()
        if mon._task is not None:
            mon._task.cancel()
        try:
            await wd
        except asyncio.CancelledError:
            pass
        if mon._task is not None:
            try:
                await mon._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass


async def test_watchdog_restarts_externally_cancelled_poll_task():
    mon = _monitor()
    mon._running = True
    mon._watchdog_interval = 0.01

    async def _poll():
        while True:
            await asyncio.sleep(1.0)

    cancelled = asyncio.create_task(_poll())
    cancelled.cancel()
    try:
        await cancelled
    except asyncio.CancelledError:
        pass
    assert cancelled.done()
    mon._task = cancelled

    wd = asyncio.create_task(mon._watchdog_loop())
    try:
        replacement = None
        for _ in range(200):
            replacement = mon._task
            if replacement is not cancelled and replacement is not None and not replacement.done():
                break
            await asyncio.sleep(0.01)
        assert replacement is not None
        assert replacement is not cancelled
        assert not replacement.done()
        assert not wd.done()
    finally:
        mon._running = False
        wd.cancel()
        for t in (wd, mon._task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass


async def test_watchdog_restarts_cooperatively_cancelled_stale_poll():
    """A normal asyncio poll task honors cancel() immediately.  Awaiting that
    cancelled task raises CancelledError in the watchdog; it must be treated as
    the expected cancellation outcome, not as a cancellation of the watchdog
    itself.  Live incident 2026-12-13: the watchdog died here after its first
    stall cancellation, no replacement poll loop was ever started, and later
    positions rode through lock-level profit bids with zero exit evaluation.
    """
    mon = _monitor()
    mon._running = True
    mon._watchdog_interval = 0.01
    mon._watchdog_cancel_grace = 0.05

    async def _cooperative_poll():
        while True:
            await asyncio.sleep(1.0)

    mon._task = asyncio.create_task(_cooperative_poll())
    original_task = mon._task
    await asyncio.sleep(0.02)
    import time as _t
    mon._last_poll_mono = _t.monotonic() - 3600.0
    wd = asyncio.create_task(mon._watchdog_loop())
    try:
        replacement = None
        for _ in range(300):
            replacement = mon._task
            if replacement is not original_task and replacement is not None and not replacement.done():
                break
            await asyncio.sleep(0.01)
        assert replacement is not None
        assert replacement is not original_task
        assert not replacement.done()
        assert not wd.done()
    finally:
        mon._running = False
        wd.cancel()
        for t in (wd, mon._task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass


async def test_watchdog_does_not_duplicate_hung_task():
    """A poll task that survives cancellation must NOT be joined by a
    second loop — two loops share no poll_count and could double-submit
    exits.  It is flagged _poll_hung instead."""
    mon = _monitor()
    mon._running = True
    mon._watchdog_interval = 0.01
    mon._watchdog_cancel_grace = 0.05

    release = asyncio.Event()

    async def _stuck_poll():
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Swallow cancellation once to simulate a non-cooperative hang.
            await asyncio.sleep(0.2)
            raise

    mon._task = asyncio.create_task(_stuck_poll())
    await asyncio.sleep(0.02)
    # Fake a stale heartbeat so the watchdog treats it as hung.
    import time as _t
    mon._last_poll_mono = _t.monotonic() - 3600.0
    wd = asyncio.create_task(mon._watchdog_loop())
    original_task = mon._task
    try:
        for _ in range(300):
            if mon._poll_hung:
                break
            await asyncio.sleep(0.01)
        assert mon._poll_hung is True
        # The surviving task is still the only poll task — no duplicate.
        assert mon._task is original_task or mon._task.done()
    finally:
        release.set()
        mon._running = False
        wd.cancel()
        for t in (wd, mon._task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass


async def test_exit_obligation_sweep_does_not_block_poll_heartbeat(monkeypatch):
    mon = _monitor()
    mon._running = True
    release = threading.Event()
    entered = threading.Event()

    def _blocked_sweep():
        entered.set()
        release.wait(timeout=2.0)

    monkeypatch.setattr(mon, "_sweep_stale_exit_obligations", _blocked_sweep)
    task = asyncio.create_task(mon._poll_loop())
    try:
        for _ in range(100):
            if mon._last_poll_mono is not None and entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert mon._last_poll_mono is not None
        assert entered.is_set()

        first_heartbeat = mon._last_poll_mono
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and mon._last_poll_mono <= first_heartbeat:
            await asyncio.sleep(0.01)
        assert mon._last_poll_mono > first_heartbeat
        assert mon._exit_obligation_sweep_task is not None
    finally:
        mon._running = False
        release.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        if mon._exit_obligation_sweep_task is not None:
            try:
                await asyncio.wait_for(mon._exit_obligation_sweep_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass


async def test_start_can_use_dedicated_monitor_loop_and_stop_cleanly(monkeypatch):
    mon = _monitor()
    mon._watchdog_interval = 0.02
    _patch_empty_startup_cache(monkeypatch, mon)
    monkeypatch.setenv("MERID_POSITION_MONITOR_DEDICATED_LOOP", "1")

    await asyncio.wait_for(mon.start(), timeout=5.0)
    try:
        assert mon._loop_thread is not None
        assert mon._loop_thread.is_alive()
        assert mon._loop is not None
        assert mon._loop is not asyncio.get_running_loop()

        first_heartbeat = mon._last_poll_mono
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and mon._last_poll_mono <= first_heartbeat:
            await asyncio.sleep(0.01)
        assert mon._last_poll_mono > first_heartbeat
    finally:
        await asyncio.wait_for(mon.stop(), timeout=6.0)

    assert mon._loop_thread is None or not mon._loop_thread.is_alive()
    assert mon._task is None
    assert mon._watchdog_task is None


async def test_dedicated_loop_hard_lock_dispatches_exit_back_to_main_loop(monkeypatch):
    """End-to-end threading contract: the dedicated monitor loop evaluates a
    live position, while the loop_15m dispatch helper bridges the exit coroutine
    back onto the main trading loop for execution."""
    import merid.event_venues.kalshi.market_state as market_state_module
    from merid.loop_15m import _schedule_coroutine_on_loop

    mon = _monitor()
    mon._is_expired_market = lambda market_id: False
    _patch_empty_startup_cache(monkeypatch, mon)
    monkeypatch.setenv("MERID_POSITION_MONITOR_DEDICATED_LOOP", "1")

    class _Store:
        def get(self, ticker):
            return SimpleNamespace(ticker=ticker)

        def subscribe_to_updates(self, ticker, callback):
            return None

        def unsubscribe_from_updates(self, ticker, callback):
            return None

    monkeypatch.setattr(
        market_state_module, "get_kalshi_market_state_store", lambda: _Store()
    )

    position = Position(
        market_id="KXBTC15M-26DEC131730-30",
        series_ticker="KXBTC15M",
        side=PositionSide.NO,
        size=Decimal("1"),
        avg_entry_price_cents=63,
        fill_source="entry_intent",
    )
    snapshot = ExitPriceSnapshot(
        market_id=position.market_id,
        position_side=position.side,
        mid_cents=5,
        own_side_bid_cents=95,
        own_side_ask_cents=99,
        opposite_bid_cents=None,
        opposite_ask_cents=None,
        book_age_ms=0,
        data_source="test",
        data_quality="GOOD",
        executable=True,
        has_bid_size=True,
        snapshot_id="dedicated-loop-test",
        timestamp=time.monotonic(),
        min_depth_own_side=1,
        seconds_to_expiry=300.0,
        book_sequence=1,
    )
    monkeypatch.setattr(
        mon,
        "_get_exit_price_snapshot",
        lambda state, side, market_id: snapshot,
    )

    main_loop = asyncio.get_running_loop()
    executed = asyncio.Event()
    observed = {}

    async def _execute_on_caller_loop():
        observed["loop_is_main"] = asyncio.get_running_loop() is main_loop
        executed.set()

    def _callback(pos, reason, price_cents, contracts_to_close=None):
        observed["reason"] = reason
        observed["price_cents"] = price_cents
        observed["callback_thread"] = threading.current_thread().name
        _schedule_coroutine_on_loop(_execute_on_caller_loop(), main_loop)

    mon.add_position(position)
    mon.register_exit_intent_callback(_callback)

    await asyncio.wait_for(mon.start(), timeout=5.0)
    try:
        await asyncio.wait_for(executed.wait(), timeout=3.0)
    finally:
        await asyncio.wait_for(mon.stop(), timeout=6.0)

    assert observed["loop_is_main"] is True
    assert observed["callback_thread"] == "position-monitor-loop"
    assert observed["reason"].value == "hard_profit_lock"
    assert observed["price_cents"] == 95


async def test_dedicated_monitor_loop_supports_repeated_start_stop_cycles(monkeypatch):
    mon = _monitor()
    mon._watchdog_interval = 0.02
    _patch_empty_startup_cache(monkeypatch, mon)
    monkeypatch.setenv("MERID_POSITION_MONITOR_DEDICATED_LOOP", "1")

    for _ in range(2):
        await asyncio.wait_for(mon.start(), timeout=5.0)
        assert mon._loop_thread is not None
        assert mon._loop_thread.is_alive()
        first_heartbeat = mon._last_poll_mono
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and mon._last_poll_mono <= first_heartbeat:
            await asyncio.sleep(0.01)
        assert mon._last_poll_mono > first_heartbeat
        await asyncio.wait_for(mon.stop(), timeout=6.0)
        assert mon._task is None
        assert mon._watchdog_task is None

    assert mon._loop_thread is None or not mon._loop_thread.is_alive()


async def test_start_legacy_mode_uses_caller_loop_when_dedicated_loop_disabled(monkeypatch):
    mon = _monitor()
    _patch_empty_startup_cache(monkeypatch, mon)
    monkeypatch.setenv("MERID_POSITION_MONITOR_DEDICATED_LOOP", "0")

    await asyncio.wait_for(mon.start(), timeout=5.0)
    try:
        assert mon._loop_thread is None
        assert mon._task is not None
        assert mon._watchdog_task is not None
    finally:
        await asyncio.wait_for(mon.stop(), timeout=5.0)

    assert mon._task is None
    assert mon._watchdog_task is None
