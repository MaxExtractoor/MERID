"""Orderbook feed-ownership regressions.

Kalshi's sequenced WS book and unsequenced REST fallback are independent
representations.  REST may own the effective quote in degraded mode, but it
must never rewrite the sequenced WS ladder that later deltas mutate.
"""

from __future__ import annotations

import asyncio
import json
import queue
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from merid.event_venues.kalshi.market_state import KalshiMarketStateStore
from merid.event_venues.kalshi.orderbook import LocalOrderbook


TICKER = "KXBTC15M-26DEC151500-00"


def _wait_for(pred, timeout_s=5.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(0.02)
    return pred()


def _ws_snapshot(seq: int, yes=None, no=None, *, omit_empty_keys: bool = False):
    msg = {
        "type": "orderbook_snapshot",
        "sid": 1,
        "seq": seq,
        "msg": {
            "market_ticker": TICKER,
            "market_id": "00000000-0000-0000-0000-000000000000",
            "clock": seq,
        },
    }
    if yes is not None or not omit_empty_keys:
        msg["msg"]["yes_dollars_fp"] = yes or []
    if no is not None or not omit_empty_keys:
        msg["msg"]["no_dollars_fp"] = no or []
    return msg


def _ws_delta(seq: int, price: str, delta: str, side: str = "yes"):
    return {
        "type": "orderbook_delta",
        "sid": 1,
        "seq": seq,
        "msg": {
            "market_ticker": TICKER,
            "market_id": "00000000-0000-0000-0000-000000000000",
            "clock": seq,
            "price_dollars": price,
            "delta_fp": delta,
            "side": side,
        },
    }


def _rest_snapshot(yes, no):
    return {
        "type": "orderbook_snapshot",
        "ticker": TICKER,
        "yes": yes,
        "no": no,
    }


def test_empty_ws_snapshot_missing_ladder_keys_is_valid_and_replaces_book():
    store = KalshiMarketStateStore()
    store.apply_orderbook_message(
        _ws_snapshot(1, [["0.4000", "5.00"]], [["0.5000", "8.00"]]),
        "bridge_queue",
    )
    assert _wait_for(lambda: store._ob.get_book(TICKER).initialized)

    # Kalshi omits yes_dollars_fp/no_dollars_fp when the corresponding side
    # is empty; a fully empty book is authoritative replacement evidence,
    # not a malformed snapshot.
    store.apply_orderbook_message(_ws_snapshot(2, omit_empty_keys=True), "bridge_queue")

    def empty_valid_book():
        book = store._ob.get_book(TICKER)
        state = store.get(TICKER)
        return (
            book.initialized
            and not book.yes_levels
            and not book.no_levels
            and state is not None
            and state.data_quality != "INVALID"
            and state.transition != "RESYNC_REQUIRED"
        )

    assert _wait_for(empty_valid_book), (
        store._ob.get_book(TICKER).to_dict(),
        store.get(TICKER).data_quality if store.get(TICKER) else None,
        store.get(TICKER).transition if store.get(TICKER) else None,
    )
    state = store.get(TICKER)
    assert state.book_initialized is True
    assert state.executable is False  # no liquidity, but not corrupt


def test_rest_snapshot_does_not_overwrite_sequenced_ws_ladder():
    store = KalshiMarketStateStore()
    store.apply_orderbook_message(
        _ws_snapshot(1, [["0.4000", "5.00"]], [["0.5000", "8.00"]]),
        "bridge_queue",
    )
    assert _wait_for(lambda: store._ob.get_book(TICKER).yes_levels.get(40) == 5)

    store.apply_orderbook_message(_ws_delta(2, "0.4500", "3.00"), "bridge_queue")
    assert _wait_for(lambda: store._ob.get_book(TICKER).yes_levels.get(45) == 3)

    store.apply_orderbook_message(
        _rest_snapshot([[0.60, 7]], [[0.40, 9]]),
        "rest_polling",
    )
    assert _wait_for(
        lambda: (store.get(TICKER) is not None)
        and store.get(TICKER).last_rest_bid_cents == 60
    )

    ws_book = store._ob.get_book(TICKER)
    assert ws_book.yes_levels.get(45) == 3
    assert 60 not in ws_book.yes_levels

    rest_book = store._rest_ob.get_book(TICKER)
    assert rest_book.yes_levels.get(60) == 7
    assert 45 not in rest_book.yes_levels


def test_rest_owned_depth_uses_rest_book_not_ws_book():
    store = KalshiMarketStateStore()
    # Fresh REST reference at 60/60.
    store.apply_orderbook_message(
        _rest_snapshot([[0.60, 7]], [[0.40, 9]]),
        "rest_polling",
    )
    assert _wait_for(
        lambda: (store.get(TICKER) is not None)
        and store.get(TICKER).last_rest_bid_cents == 60
    )

    # A divergent WS book yields ownership to REST.  The effective top-of-book
    # size/depth must describe the REST-owned book, not the raw WS ladder.
    store.apply_orderbook_message(
        _ws_snapshot(1, [["0.30", "1"]], [["0.4000", "2.00"]]),
        "bridge_queue",
    )

    def rest_owned():
        state = store.get(TICKER)
        return state is not None and state.quote_owner == "REST_VERIFIED_DEGRADED"

    assert _wait_for(rest_owned)
    state = store.get(TICKER)
    assert state.best_bid_cents == 60
    assert state.best_ask_cents == 60
    assert state.min_depth_yes == 7
    assert state.min_depth_no == 9


def test_empty_rest_snapshot_replaces_rest_reference_book():
    store = KalshiMarketStateStore()
    store.apply_orderbook_message(
        _rest_snapshot([[0.60, 7]], [[0.40, 9]]),
        "rest_polling",
    )
    assert _wait_for(
        lambda: store._rest_ob.get_book(TICKER).initialized
        and store._rest_ob.get_book(TICKER).yes_levels.get(60) == 7
    )

    store.apply_orderbook_message(_rest_snapshot([], []), "rest_polling")

    def empty_rest_book():
        book = store._rest_ob.get_book(TICKER)
        state = store.get(TICKER)
        return (
            book.initialized
            and not book.yes_levels
            and not book.no_levels
            and state is not None
            and state.last_rest_bid_cents is None
            and state.last_rest_ask_cents is None
            and not state.executable
        )

    assert _wait_for(empty_rest_book), (
        store._rest_ob.get_book(TICKER).to_dict(),
        store.get(TICKER).last_rest_bid_cents if store.get(TICKER) else None,
    )


def test_raw_router_converts_orderbook_control_without_blackhole(monkeypatch):
    from merid.event_venues.kalshi.ws import KalshiWebSocket
    from merid.event_venues.kalshi.ws_bridge import KalshiWebSocketBridge

    store = KalshiMarketStateStore()
    monkeypatch.setattr(
        "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
        lambda: store,
    )
    monkeypatch.setattr(KalshiWebSocketBridge, "_instance_created", False)
    ws = KalshiWebSocket(config=SimpleNamespace(api_key="test-key"))
    ws._subscription_ids["orderbook_delta"] = 1
    bridge = KalshiWebSocketBridge(ws=ws, config=SimpleNamespace(api_key="test-key"))

    raw = json.dumps({
        "type": "subscribed",
        "msg": {"channel": "orderbook_delta", "sid": 1, "seq": 1},
    })
    assert bridge.submit_raw_orderbook(raw, time.monotonic_ns(), time.time() * 1000.0)

    events = []
    for q in list(bridge._book_queues) + [bridge._thread_queue]:
        while True:
            try:
                events.append(q.get_nowait())
            except queue.Empty:
                break
    control = [e for e in events if isinstance(e, dict) and e.get("type") == "orderbook_sequence_control"]
    assert len(control) == 1
    assert control[0]["sid"] == 1
    assert control[0]["seq"] == 1
    assert control[0].get("_sid_checked") == 1
    assert store._sid_last_seq[1] == 1


def test_crossed_delta_levels_are_not_sanitized_away():
    book = LocalOrderbook(TICKER)
    book.apply_snapshot({
        "ticker": TICKER,
        "yes_dollars_fp": [["0.4000", "5.00"]],
        "no_dollars_fp": [["0.5000", "8.00"]],
        "seq": 1,
    })
    # YES bid 55 vs YES ask 50 is a strict cross.  Under conflation this can
    # be a transient exchange-feed artifact; it must be surfaced as crossed,
    # not silently deleted from the sequenced local book.
    book.apply_delta({
        "price_dollars": "0.5500",
        "delta_fp": "2.00",
        "side": "yes",
        "seq": 2,
    })
    assert book.yes_levels.get(55) == 2
    assert book.no_levels.get(50) == 8
    assert book.get_best_bid()[0] == 55
    assert book.get_best_ask()[0] == 50


@pytest.mark.parametrize("event_kind", ["snapshot", "control", "delta"])
def test_enqueue_time_sid_sequence_precheck_covers_all_orderbook_frames(event_kind, monkeypatch):
    from merid.event_venues.kalshi.ws_bridge import KalshiWebSocketBridge

    store = KalshiMarketStateStore()
    monkeypatch.setattr(
        "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
        lambda: store,
    )
    monkeypatch.setattr(KalshiWebSocketBridge, "_instance_created", False)
    bridge = KalshiWebSocketBridge(ws=MagicMock(), config=SimpleNamespace(api_key="test-key"))

    if event_kind == "snapshot":
        event = _ws_snapshot(1, [["0.4000", "5.00"]], [["0.5000", "8.00"]])
    elif event_kind == "control":
        event = {"type": "orderbook_sequence_control", "sid": 1, "seq": 1}
    else:
        event = _ws_delta(1, "0.4000", "1.00")

    asyncio.run(bridge._enqueue_event(event))
    assert event.get("_sid_checked") == 1
    assert store._sid_last_seq[1] == 1

    # Drain the routed frame so test-local queues do not leak work into later tests.
    drained = False
    for q in list(bridge._book_queues) + [bridge._thread_queue]:
        while True:
            try:
                q.get_nowait()
                drained = True
            except queue.Empty:
                break
    assert drained or event_kind == "control"
