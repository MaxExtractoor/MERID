"""Unit tests for the Binance fast-spot websocket adapter.

These tests exercise URL selection and payload normalization only; no network
connection or live stream is started.
"""
from __future__ import annotations

import asyncio
import json

from merid.data import binance_spot_ws as bsw


def test_default_stream_is_1000ms_mini_ticker(monkeypatch):
    monkeypatch.delenv("MERID_BINANCE_SPOT_WS_URL", raising=False)
    monkeypatch.delenv("MERID_BINANCE_SPOT_STREAM", raising=False)

    url = bsw._binance_ws_url()

    assert "btcusdt@miniTicker" in url
    assert "ethusdt@miniTicker" in url
    assert "@bookTicker" not in url


def test_book_ticker_stream_remains_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("MERID_BINANCE_SPOT_WS_URL", raising=False)
    monkeypatch.setenv("MERID_BINANCE_SPOT_STREAM", "bookTicker")

    url = bsw._binance_ws_url()

    assert "btcusdt@bookTicker" in url
    assert "@miniTicker" not in url


def test_custom_url_still_wins(monkeypatch):
    monkeypatch.setenv("MERID_BINANCE_SPOT_WS_URL", "wss://example.invalid/ws/custom")
    monkeypatch.setenv("MERID_BINANCE_SPOT_STREAM", "miniTicker")

    assert bsw._binance_ws_url() == "wss://example.invalid/ws/custom"


def test_mini_ticker_payload_updates_store():
    store = bsw.BinanceSpotStore()
    stream = bsw.BinanceSpotStream(store)
    payload = {
        "stream": "btcusdt@miniTicker",
        "data": {
            "e": "24hrMiniTicker",
            "E": 1672515782136,
            "s": "BTCUSDT",
            "c": "43210.50",
            "o": "43000.00",
            "h": "43300.00",
            "l": "42900.00",
            "v": "10",
            "q": "432000",
        },
    }

    asyncio.run(stream._handle_message(json.dumps(payload)))

    tick = store.latest_tick("BTC")
    assert tick is not None
    assert tick.price == 43210.50
    assert tick.bid == 43210.50
    assert tick.ask == 43210.50
    assert tick.event_ms == 1672515782136


def test_book_ticker_payload_still_uses_midpoint():
    store = bsw.BinanceSpotStore()
    stream = bsw.BinanceSpotStream(store)
    payload = {
        "stream": "ethusdt@bookTicker",
        "data": {
            "u": 400900217,
            "s": "ETHUSDT",
            "b": "2500.00",
            "B": "10",
            "a": "2501.00",
            "A": "8",
        },
    }

    asyncio.run(stream._handle_message(json.dumps(payload)))

    tick = store.latest_tick("ETH")
    assert tick is not None
    assert tick.price == 2500.50
    assert tick.bid == 2500.00
    assert tick.ask == 2501.00
