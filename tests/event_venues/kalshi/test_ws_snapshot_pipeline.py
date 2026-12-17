"""Documented Kalshi snapshots must reach the sequenced local orderbook."""

from unittest.mock import MagicMock
from types import SimpleNamespace
import asyncio
import queue
import time

import pytest

from merid.event_venues.kalshi.market_state import KalshiMarketStateStore
from merid.event_venues.kalshi.ws import KalshiWebSocket


TICKER = "KXBTC15M-26NOV021145-45"


def _snapshot(seq, yes, no):
    return {
        "type": "orderbook_snapshot",
        "sid": 4,
        "seq": seq,
        "msg": {
            "market_ticker": TICKER,
            "yes_dollars_fp": yes,
            "no_dollars_fp": no,
        },
    }


def _wait_book(store, ticker, pred=None, timeout_s=10.0):
    """Wait for the async batch worker to apply a queued snapshot/delta.

    2026-11-04/09: ``apply_orderbook_message`` routes all snapshots through
    the per-ticker batch worker — ``store._ob`` updates asynchronously.
    ``pred(book)`` may select which apply to wait for (e.g. ``last_seq``);
    defaults to ``book.initialized``.
    """
    deadline = time.monotonic() + timeout_s
    book = None
    while time.monotonic() < deadline:
        book = store._ob.get_book(ticker)
        if book is not None and (pred(book) if pred else book.initialized):
            return book
        time.sleep(0.02)
    return store._ob.get_book(ticker)


def _wait_state(store, ticker, pred, timeout_s=10.0):
    """Wait until ``pred(state)`` holds on ``store.get(ticker)``."""
    deadline = time.monotonic() + timeout_s
    state = None
    while time.monotonic() < deadline:
        state = store.get(ticker)
        if state is not None and pred(state):
            return state
        time.sleep(0.02)
    return state


@pytest.fixture
def pipeline():
    ws = KalshiWebSocket(config=SimpleNamespace(api_key="test-key"))
    store = KalshiMarketStateStore()
    # 2026-11-09: snapshots now apply on the per-ticker batch worker — the
    # fixture must actually run it (the old flag-only stub left every
    # queued snapshot unapplied forever).
    store._start_batch_worker()
    store._enqueue_delta = MagicMock(return_value=True)
    yield ws, store
    store._stop_batch_worker()


def test_documented_snapshot_and_following_delta(pipeline):
    ws, store = pipeline
    raw = _snapshot(42, [["0.3200", "7.00"]], [["0.6700", "11.00"]])
    event = ws._parse_message(raw)
    assert event is not None
    store.apply_orderbook_message(event, "bridge_queue")

    book = _wait_book(store, TICKER, lambda b: b.last_seq == 42)
    assert book.yes_levels == {32: 7}
    assert book.no_levels == {67: 11}
    assert book.last_seq == 42
    assert store._ticker_sid[TICKER] == 4
    assert store._sid_last_seq[4] == 42

    delta = {
        "type": "orderbook_delta",
        "sid": 4,
        "seq": 43,
        "msg": {"market_ticker": TICKER, "price_dollars": "0.3200", "delta_fp": "2.00", "side": "yes"},
    }
    store.apply_orderbook_message(ws._parse_message(delta), "bridge_queue")
    assert store._sid_last_seq[4] == 43
    assert store._enqueue_delta.call_count == 1


def test_empty_ws_snapshot_replaces_existing_book(pipeline):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    state = _wait_book(store, TICKER, lambda b: b.last_seq == 1) and store.get(TICKER)
    state.last_rest_bid_cents = 32
    state.last_rest_ask_cents = 33
    state.last_rest_yes_bids = [(32, 7)]
    state.last_rest_no_bids = [(67, 11)]
    state.last_rest_quote_update_ts = time.monotonic()
    store.apply_orderbook_message(ws._parse_message(_snapshot(2, [], [])), "bridge_queue")
    book = _wait_book(store, TICKER, lambda b: b.last_seq == 2)
    assert book.initialized
    assert not book.yes_levels and not book.no_levels
    assert book.last_seq == 2
    assert state.best_bid_cents is None and state.best_ask_cents is None
    assert not state.executable


def test_replayed_snapshot_does_not_rewind_subscription_or_book(pipeline):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(10, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_book(store, TICKER, lambda b: b.last_seq == 10)
    store._check_sid_delta_sequence(4, 11, "KXETH15M-26NOV021145-45")
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(9, [["0.3000", "1.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    assert store._sid_last_seq[4] == 11
    assert store._ob.get_book(TICKER).yes_levels == {32: 7}


def test_gap_before_snapshot_invalidates_other_subscription_books(pipeline):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(10, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_book(store, TICKER, lambda b: b.last_seq == 10)
    sibling = "KXETH15M-26NOV021145-45"
    store._check_sid_delta_sequence(4, 11, sibling)
    store._mark_book_untrusted_and_resync = MagicMock()
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(14, [["0.3300", "7.00"]], [["0.6600", "11.00"]])),
        "bridge_queue",
    )
    _wait_book(store, TICKER, lambda b: b.last_seq == 14)
    assert {call.args[0] for call in store._mark_book_untrusted_and_resync.call_args_list} == {
        TICKER, sibling
    }
    assert store._ob.get_book(TICKER).yes_levels == {33: 7}
    assert store._sid_last_seq[4] == 14


@pytest.mark.parametrize("bad_yes", [
    [["not-a-price", "7.00"]],
    [["0.3200", "NaN"]],
    [["0.3200"]],
    "not-a-list",
])
def test_malformed_snapshot_invalidates_without_replacing_book(pipeline, bad_yes):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_state(store, TICKER, lambda s: s.snapshot_complete)
    event = ws._parse_message(_snapshot(2, bad_yes, [["0.6700", "11.00"]]))
    assert event is not None
    store.apply_orderbook_message(event, "bridge_queue")
    # The malformed snapshot is applied on the batch worker — wait for the
    # invalidation it causes before asserting the book was not replaced.
    _wait_state(store, TICKER, lambda s: not s.snapshot_complete)
    book = store._ob.get_book(TICKER)
    assert book.yes_levels == {32: 7}
    assert book.last_seq == 1


# 2026-11-02 (c057f5cb/d328057a): the book grid is subpenny — prices on the
# 0.01c grid (price*10000 integral) and sizes on the centi-contract grid
# (size*100 integral).  Each pair carries exactly one off-grid field.
@pytest.mark.parametrize("price,size", [("0.32105", "2.00"), ("0.3200", "0.505")])
def test_unsupported_snapshot_precision_invalidates_book(pipeline, price, size):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_state(store, TICKER, lambda s: s.snapshot_complete)
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(2, [[price, size]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_state(store, TICKER, lambda s: not s.snapshot_complete)
    assert store._ob.get_book(TICKER).last_seq == 1


@pytest.mark.parametrize("price,size", [("0.32105", "2.00"), ("0.3200", "0.505")])
def test_unsupported_delta_precision_invalidates_book(pipeline, price, size):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_state(store, TICKER, lambda s: s.snapshot_complete)
    event = {
        "type": "orderbook_delta", "sid": 4, "seq": 2,
        "msg": {"market_ticker": TICKER, "price_dollars": price, "delta_fp": size, "side": "yes"},
    }
    store.apply_orderbook_message(ws._parse_message(event), "bridge_queue")
    assert not store.get(TICKER).snapshot_complete
    store._enqueue_delta.assert_not_called()


def test_rest_degraded_book_may_enter_while_ws_snapshot_pending(pipeline):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_state(store, TICKER, lambda s: s.snapshot_complete)
    state = store.get(TICKER)
    state.quote_owner = "REST_VERIFIED_DEGRADED"
    state.data_quality = "GOOD"
    state.executable = True
    state.floor_strike = 77000.0
    state.last_rest_quote_update_ts = time.monotonic()
    event = {
        "type": "orderbook_delta", "sid": 4, "seq": 2,
        "msg": {"market_ticker": TICKER, "price_dollars": "0.3200", "delta_fp": "0.50", "side": "yes"},
    }
    store.apply_orderbook_message(ws._parse_message(event), "bridge_queue")
    # The WS leg still needs a snapshot, but a REST-owned GOOD executable
    # book with a fresh attested REST quote is the designed degraded-entry
    # path — the snapshot latch must not veto it.
    ready, _reason = store.is_market_entry_ready(TICKER)
    assert ready is True

    store.apply_orderbook_message(
        ws._parse_message(_snapshot(3, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_book(store, TICKER, lambda b: b.last_seq == 3)
    assert TICKER not in store._ws_book_requires_snapshot


def test_ws_snapshot_latch_blocks_without_rest_evidence(pipeline):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_state(store, TICKER, lambda s: s.snapshot_complete)
    state = store.get(TICKER)
    # WS-owned untrusted state: no REST owner, no attested recovery source.
    state.quote_owner = "WS_FRESH_VERIFIED"
    state.data_quality = "GOOD"
    state.executable = True
    state.floor_strike = 77000.0
    store._ws_book_requires_snapshot.add(TICKER)
    state.live_sequence_confirmed = False
    state.recovery_source = None
    assert store.is_market_entry_ready(TICKER) == (False, "WS-BOOK-REQUIRES-VALID-SNAPSHOT")


def test_snapshot_without_subscription_sequence_cannot_recover_book(pipeline):
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    _wait_book(store, TICKER, lambda b: b.last_seq == 1)
    raw = _snapshot(2, [["0.3300", "7.00"]], [["0.6600", "11.00"]])
    raw.pop("sid")
    store.apply_orderbook_message(ws._parse_message(raw), "bridge_queue")
    assert store._ob.get_book(TICKER).yes_levels == {32: 7}
    ready, _reason = store.is_market_entry_ready(TICKER)
    assert ready is False


def test_sequenced_control_flows_in_order_through_bridge(pipeline, monkeypatch):
    from merid.event_venues.kalshi import market_state
    from merid.event_venues.kalshi.ws_bridge import KalshiWebSocketBridge

    ws, store = pipeline
    ws._subscription_ids["orderbook_delta"] = 4
    monkeypatch.setattr(market_state, "get_kalshi_market_state_store", lambda: store)
    monkeypatch.setattr(KalshiWebSocketBridge, "_instance_created", False)
    bridge = KalshiWebSocketBridge(ws=MagicMock(), config=SimpleNamespace(api_key="test-key"))
    events = [
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        ws._parse_message({"type": "ok", "sid": 4, "seq": 2, "msg": {"market_tickers": [TICKER]}}),
        ws._parse_message({
            "type": "orderbook_delta", "sid": 4, "seq": 3,
            "msg": {"market_ticker": TICKER, "price_dollars": "0.3200", "delta_fp": "2.00", "side": "yes"},
        }),
    ]
    assert all(event is not None for event in events)
    for event in events:
        asyncio.run(bridge._enqueue_event(event))
    # 2026-11-04: orderbook events route to per-shard book queues keyed by a
    # stable ticker hash; the ``ok`` ack becomes ``orderbook_sequence_control``
    # with no market_ticker, so it hashes to a different shard.  Drain every
    # queue and replay in the original event order.
    queued = {}
    for q in list(bridge._book_queues) + [bridge._thread_queue]:
        while True:
            try:
                queued[id(q.get_nowait())] = True
            except queue.Empty:
                break
    assert len(queued) == 3
    for event in events:
        bridge._apply_orderbook_on_drain(event)
    assert bridge._sequence_gaps == 0
    assert store._sid_last_seq[4] == 3
    assert store._enqueue_delta.call_count == 1
    _wait_state(store, TICKER, lambda s: s.snapshot_complete)
    assert store.get(TICKER).snapshot_complete


def test_control_with_gap_invalidates_all_known_sid_books(pipeline):
    _, store = pipeline
    sibling = "KXETH15M-26NOV021145-45"
    store._check_sid_delta_sequence(4, 1, TICKER)
    store._check_sid_delta_sequence(4, 2, sibling)
    store._mark_book_untrusted_and_resync = MagicMock()
    store.apply_orderbook_sequence_control({"sid": 4, "seq": 5})
    assert store._sid_last_seq[4] == 5
    assert {call.args[0] for call in store._mark_book_untrusted_and_resync.call_args_list} == {
        TICKER, sibling
    }
    assert "" not in store._ticker_sid


def test_other_subscription_ack_is_not_orderbook_control(pipeline):
    ws, _ = pipeline
    ws._subscription_ids["orderbook_delta"] = 4
    assert ws._parse_message({"type": "ok", "sid": 9, "seq": 2, "msg": {}}) is None


def test_rollover_control_frames_account_sid_sequence(pipeline):
    """2026-11-24: subscribed/unsubscribed frames consume the orderbook sid
    seq just like ``ok`` acks.  Dropping them before sequence accounting
    produced unexplained full-sid gaps at every 15m window rollover."""
    ws, _ = pipeline
    ws._subscription_ids["orderbook_delta"] = 4
    for mtype in ("subscribed", "unsubscribed"):
        event = ws._parse_message({
            "type": mtype,
            "msg": {"channel": "orderbook_delta", "sid": 4, "seq": 7},
        })
        assert event is not None
        assert event["type"] == "orderbook_sequence_control"
        assert event["sid"] == 4
        assert event["seq"] == 7
    # Top-level placement (ok-style envelope) resolves identically.
    event = ws._parse_message({"type": "ok", "sid": 4, "seq": 8, "msg": {}})
    assert event is not None
    assert event["type"] == "orderbook_sequence_control"
    assert event["seq"] == 8
    # No seq -> still dropped downstream exactly as before.
    assert ws._parse_message({
        "type": "subscribed",
        "msg": {"channel": "orderbook_delta", "sid": 4},
    }) is None
    # A control frame on a different subscription is untouched.
    assert ws._parse_message({
        "type": "subscribed",
        "msg": {"channel": "ticker", "sid": 9, "seq": 3},
    }) is None
    # Channel-declared orderbook control still converts after the sid
    # mapping was cleared mid-rollover (unsubscribe ack pops it).
    ws._subscription_ids.pop("orderbook_delta", None)
    event = ws._parse_message({
        "type": "unsubscribed",
        "msg": {"channel": "orderbook_delta", "sid": 4, "seq": 11},
    })
    assert event is not None
    assert event["type"] == "orderbook_sequence_control"
    assert event["sid"] == 4 and event["seq"] == 11


def test_check_sequence_ignores_orderbook_sid_control_frames(pipeline):
    """The ws.py seq tracker only ever sees sparse subscription-control
    frames on the orderbook sid (deltas bypass via the raw fast path), so
    gap math there is meaningless — it produced phantom 'WS seq gap'
    warnings and spurious per-ticker REST resyncs."""
    ws, _ = pipeline
    ws._subscription_ids["orderbook_delta"] = 4
    assert ws._check_sequence({
        "type": "subscribed",
        "msg": {"channel": "orderbook_delta", "sid": 4},
        "seq": 5000,
    }) is True
    assert ws._check_sequence({"type": "ok", "sid": 4, "seq": 9000}) is True
    assert "sid:4" not in ws._last_seq
    assert "conn" not in ws._last_seq
    # Other subscriptions keep normal seq tracking.
    assert ws._check_sequence({"type": "fill", "sid": 9, "seq": 3}) is True
    assert ws._last_seq["sid:9"] == 3


def test_unattributed_large_control_gap_does_not_expand_missing_range(pipeline, monkeypatch):
    from merid.event_venues.kalshi import market_state

    _, store = pipeline
    store._check_sid_delta_sequence(4, 1, TICKER)
    store._mark_book_untrusted_and_resync = MagicMock()
    monkeypatch.setattr(
        market_state, "range", MagicMock(side_effect=AssertionError("expanded missing range")),
        raising=False,
    )
    store.apply_orderbook_sequence_control({"sid": 4, "seq": 1_000_000_001})
    store._mark_book_untrusted_and_resync.assert_called_once()


def test_replayed_control_does_not_rewind_sid(pipeline):
    _, store = pipeline
    store._check_sid_delta_sequence(4, 10, TICKER)
    store._mark_book_untrusted_and_resync = MagicMock()
    store.apply_orderbook_sequence_control({"sid": 4, "seq": 9})
    assert store._sid_last_seq[4] == 10
    store._mark_book_untrusted_and_resync.assert_not_called()


def test_snapshot_older_than_enqueued_delta_still_applies(pipeline):
    """2026-11-09 regression: ``_sid_last_seq`` advances at *enqueue* time for
    deltas, so a recovery snapshot whose seq is below it was dropped as a
    replay even though it is the required FIFO base for the queued deltas.
    The replay guard must use the ticker's applied ``book.last_seq``."""
    ws, store = pipeline
    # Delta seq=3 enqueue-time check (as ``_enqueue_event_sync`` performs)
    # advances the sid watermark before the snapshot reaches the drain path.
    store._check_sid_delta_sequence(4, 3, TICKER)
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    book = _wait_book(store, TICKER, lambda b: b.last_seq == 1)
    assert book is not None and book.yes_levels == {32: 7}
    # A snapshot at/below the applied position is still a true replay.
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.9900", "1.00"]], [["0.6700", "11.00"]])),
        "bridge_queue",
    )
    time.sleep(0.2)
    assert store._ob.get_book(TICKER).yes_levels == {32: 7}


def test_old_connection_frame_cannot_restore_book(pipeline, monkeypatch):
    from merid.event_venues.kalshi import market_state
    from merid.event_venues.kalshi.ws_bridge import KalshiWebSocketBridge

    ws, store = pipeline
    ws._connection_generation = 2
    monkeypatch.setattr(market_state, "get_kalshi_market_state_store", lambda: store)
    monkeypatch.setattr(KalshiWebSocketBridge, "_instance_created", False)
    bridge = KalshiWebSocketBridge(ws=ws, config=SimpleNamespace(api_key="test-key"))
    event = ws._parse_message(_snapshot(1, [["0.3200", "7.00"]], [["0.6700", "11.00"]]))
    event["_ws_connection_generation"] = 1
    bridge._apply_orderbook_on_drain(event)
    assert store.get(TICKER) is None
    event["_ws_connection_generation"] = 2
    bridge._apply_orderbook_on_drain(event)
    _wait_book(store, TICKER, lambda b: b.last_seq == 1)
    assert store._ob.get_book(TICKER).yes_levels == {32: 7}


def test_yes_ladder_only_snapshot_is_directionally_executable(pipeline):
    """YES bids are valid terminal truth: they imply a cheap NO ask."""
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.9900", "7.00"]], [])),
        "bridge_queue",
    )
    state = _wait_state(store, TICKER, lambda s: s.best_bid_cents == 99)
    assert state is not None
    assert state.best_ask_cents is None
    assert state.best_no_ask_cents == 1
    assert state.executable is True
    assert state.depth_10c_yes == 7
    assert state.depth_10c == 7

    ready, reason = store.is_market_execution_ready(TICKER)
    assert ready, reason

    unified = store._get_or_create_unified(TICKER)
    assert unified.book is not None
    assert len(unified.book.yes_bids) == 1
    assert len(unified.book.no_bids) == 0


def test_no_ladder_only_snapshot_is_directionally_executable(pipeline):
    """NO bids are valid terminal truth: they imply a cheap YES ask."""
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [], [["0.9900", "6.00"]])),
        "bridge_queue",
    )
    state = _wait_state(store, TICKER, lambda s: s.best_ask_cents == 1)
    assert state is not None
    assert state.best_bid_cents is None
    assert state.best_no_bid_cents == 99
    assert state.executable is True
    assert state.depth_10c_no == 6
    assert state.depth_10c == 6

    ready, reason = store.is_market_execution_ready(TICKER)
    assert ready, reason

    unified = store._get_or_create_unified(TICKER)
    assert unified.book is not None
    assert len(unified.book.yes_bids) == 0
    assert len(unified.book.no_bids) == 1


def test_crossed_two_sided_snapshot_remains_non_executable(pipeline):
    """YES bid 60 + NO bid 50 implies YES ask 50: internally crossed."""
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.6000", "7.00"]], [["0.5000", "8.00"]])),
        "bridge_queue",
    )
    state = _wait_state(store, TICKER, lambda s: s.book_initialized)
    assert state is not None
    assert state.best_bid_cents == 60
    assert state.best_ask_cents == 50
    assert state.executable is False

    ready, reason = store.is_market_execution_ready(TICKER)
    assert not ready
    assert reason in ("NOT-EXECUTABLE", "DATA-QUALITY:INVALID")


def test_one_sided_ws_snapshot_preserves_rest_reference_shape(pipeline):
    """A one-sided WS frame must not erase the separate REST reference legs."""
    ws, store = pipeline
    store.apply_orderbook_message(
        ws._parse_message(_snapshot(1, [["0.9900", "7.00"]], [])),
        "bridge_queue",
    )
    state = _wait_state(store, TICKER, lambda s: s.best_bid_cents == 99)
    state.last_rest_bid_cents = 98
    state.last_rest_ask_cents = None
    state.last_rest_yes_bids = [(98, 2)]
    state.last_rest_no_bids = []
    state.last_rest_quote_update_ts = time.monotonic()

    store.apply_orderbook_message(
        ws._parse_message(_snapshot(2, [["0.9900", "7.00"]], [])),
        "bridge_queue",
    )
    state = _wait_state(store, TICKER, lambda s: s.best_bid_cents == 99)
    assert state.last_rest_bid_cents == 98
    assert state.last_rest_ask_cents is None
    assert state.last_rest_yes_bids == [(98, 2)]
    assert state.last_rest_no_bids == []
