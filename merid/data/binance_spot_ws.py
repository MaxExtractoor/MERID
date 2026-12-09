"""Binance public spot WebSocket feed — fast lead-lag spot proxy.

Subscribes to the *public* Binance market-data stream
(``wss://data-stream.binance.vision`` — no API key) for the five MERID
crypto underlyings and maintains a per-asset rolling buffer of
``(wall_ms, mid_price)`` ticks.

Why this exists
---------------
The settlement contract settles on the CF Benchmarks RTI (BRTI), a
multi-exchange index published roughly once per second.  BRTI therefore
*lags* the fastest public spot feed by up to ~1s.  Inside the final
60-second settlement window the banked BRTI samples are already fixed, but
the *remaining* samples are best forecast from the freshest spot level —
not from the last (up-to-~1s stale) BRTI print.

This feed supplies that fresher spot level so
``compute_settlement_distribution`` can forecast the un-banked samples
~1s ahead of the index.  It is a forecast-quality improvement, not a new
order path: it never submits orders and never overrides the settlement
oracle (BRTI remains the canonical settlement input).

Basis handling
--------------
BRTI is an index across Bitstamp/Coinbase/Gemini/Kraken/etc., not Binance.
Rather than assume BRTI == Binance spot (a basis that widens in fast
markets), the forecast level is computed as a *delta*:

    forecast_level = latest_rti + (spot_now - spot_at_rti_time)

``latest_rti`` is the on-basis BRTI print; ``spot_now - spot_at_rti_time``
is the fast-spot move since that print was current.  This transfers only
the incremental move onto the settlement-basis level, so a persistent
BRTI/Binance basis cancels out.  If the feed is absent, stale, or the
lookup fails, the function returns ``None`` and the caller falls back to
the last BRTI print (zero regression).

The stream runs in a background daemon thread with its own asyncio loop,
mirroring ``merid.data.kalshi_cf_rti_ws.KalshiCfRtiStream``.  It is
lazily started on first use via :func:`ensure_binance_spot_feed` and can
be stopped via :func:`stop_binance_spot_feed`.

Binance docs: https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams
"""
from __future__ import annotations

import asyncio
import bisect
import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import websockets

from utils.logger import get_logger

logger = get_logger("merid.data.binance_spot_ws")


# Canonical MERID asset -> Binance spot symbol (USDT-margined spot pairs are
# the deepest, most BRTI-correlated books on Binance).
_ASSET_TO_BINANCE_SYMBOL: Dict[str, str] = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "XRP": "XRPUSDT",
    "DOGE": "DOGEUSDT",
}

# Combined-stream endpoint (public market data, no auth).  ``data-stream``
# is Binance's dedicated market-data host; ``stream.binance.com`` is the
# equivalent.  The default uses Binance's 1000ms miniTicker stream rather
# than real-time bookTicker: py-spy showed real-time bookTicker parsing and
# websocket frame handling consuming ~37% of this process's GIL samples.
# The settlement-forecast consumer only requires ticks fresher than
# MERID_BINANCE_SPOT_MAX_AGE_MS (default 2500ms), so the documented 1000ms
# cadence preserves correctness while removing the hot-loop ingestion tax.
# Set MERID_BINANCE_SPOT_STREAM=bookTicker to opt back into real-time ticks,
# or MERID_BINANCE_SPOT_WS_URL for a fully custom endpoint.
_BINANCE_WS_BASE = "wss://data-stream.binance.vision:443/stream?streams="


def _spot_stream_name() -> str:
    raw = os.environ.get("MERID_BINANCE_SPOT_STREAM", "miniTicker")
    normalized = str(raw or "miniTicker").strip().lower()
    if normalized in ("bookticker", "book"):
        return "bookTicker"
    if normalized in ("miniticker", "mini", ""):
        return "miniTicker"
    logger.warning(
        "[BINANCE-SPOT] unknown MERID_BINANCE_SPOT_STREAM=%r; using miniTicker",
        raw,
    )
    return "miniTicker"


def _binance_ws_url() -> str:
    override = os.environ.get("MERID_BINANCE_SPOT_WS_URL")
    if override:
        return override
    stream = _spot_stream_name()
    return _BINANCE_WS_BASE + "/".join(
        f"{sym.lower()}@{stream}" for sym in _ASSET_TO_BINANCE_SYMBOL.values()
    )

# Per-asset rolling history depth.  1500 entries covers minutes of ticks even
# if the optional real-time bookTicker stream is enabled and bounds memory.
# Lookups only need the last few seconds.
_HISTORY_MAXLEN = 1500

# Minimum interval between stored ticks per asset.  The optional real-time
# bookTicker stream can fire on every best-bid/ask change; a 40ms floor
# (~25Hz/asset) is far finer than the 1s settlement cadence we forecast.  The
# default miniTicker stream is server-throttled to 1000ms, so this floor is
# simply the high-resolution cap when bookTicker is explicitly enabled.
_MIN_STORE_INTERVAL_S = 0.04


@dataclass(frozen=True)
class BinanceSpotTick:
    """One spot mid-price observation from Binance."""

    asset: str
    symbol: str
    price: float          # mid = (best_bid + best_ask) / 2
    bid: float
    ask: float
    wall_ms: int          # local receive wall-clock (time.time_ns() // 1e6)
    mono_ns: int          # local monotonic receive clock
    event_ms: Optional[int] = None  # exchange event time when provided


@dataclass
class _AssetSpotState:
    """Latest tick + rolling history for one asset."""

    latest: Optional[BinanceSpotTick] = None
    # (wall_ms, price) kept sorted by wall_ms for bisect lookups.
    history: Deque[Tuple[int, float]] = field(
        default_factory=lambda: deque(maxlen=_HISTORY_MAXLEN)
    )
    last_store_mono_ns: int = 0
    ticks: int = 0


class BinanceSpotStore:
    """Thread-safe per-asset spot store fed by the WS stream."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_asset: Dict[str, _AssetSpotState] = {
            asset: _AssetSpotState() for asset in _ASSET_TO_BINANCE_SYMBOL
        }

    def record(self, tick: BinanceSpotTick) -> None:
        state = self._by_asset.get(tick.asset)
        if state is None:
            return
        with self._lock:
            # Throttle storage: keep at most ~25Hz per asset.  Always update
            # ``latest`` so freshness reflects the true newest tick, but only
            # append to history on the throttle boundary.
            state.latest = tick
            state.ticks += 1
            now_mono = tick.mono_ns
            if now_mono - state.last_store_mono_ns >= int(_MIN_STORE_INTERVAL_S * 1e9):
                state.history.append((tick.wall_ms, tick.price))
                state.last_store_mono_ns = now_mono

    def latest_tick(self, asset: str) -> Optional[BinanceSpotTick]:
        state = self._by_asset.get(asset)
        if state is None:
            return None
        with self._lock:
            return state.latest

    def price_at(self, asset: str, wall_ms: int) -> Optional[float]:
        """Return the spot mid nearest to ``wall_ms`` (at-or-before preferred).

        Returns ``None`` when the asset has no history or the nearest stored
        tick is implausibly far from the requested time.
        """
        state = self._by_asset.get(asset)
        if state is None:
            return None
        with self._lock:
            hist = list(state.history)
        if not hist:
            return None
        times = [t for t, _ in hist]
        idx = bisect.bisect_right(times, wall_ms) - 1
        if idx < 0:
            idx = 0
        best_t, best_p = hist[idx]
        # If we undershot, the next-newer tick may be closer.
        if idx + 1 < len(hist):
            nt, np_ = hist[idx + 1]
            if abs(nt - wall_ms) < abs(best_t - wall_ms):
                best_t, best_p = nt, np_
        # Reject lookups that fall outside the retained window — a stale or
        # pre-start reference must not fabricate a delta.
        tolerance_ms = int(_lookup_tolerance_ms())
        if abs(best_t - wall_ms) > tolerance_ms:
            return None
        return best_p

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Telemetry snapshot for health checks / dashboards."""
        out: Dict[str, Dict[str, Any]] = {}
        now_ms = int(time.time() * 1000)
        for asset, state in self._by_asset.items():
            with self._lock:
                latest = state.latest
                n_hist = len(state.history)
                ticks = state.ticks
            age_ms = None
            price = None
            if latest is not None:
                price = latest.price
                age_ms = max(0, now_ms - latest.wall_ms)
            out[asset] = {
                "price": price,
                "age_ms": age_ms,
                "ticks": ticks,
                "history_len": n_hist,
            }
        return out


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "")
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _max_age_ms() -> int:
    return _env_int("MERID_BINANCE_SPOT_MAX_AGE_MS", 2500)


def _lookup_tolerance_ms() -> int:
    return _env_int("MERID_BINANCE_SPOT_LOOKUP_TOLERANCE_MS", 3000)


def _max_delta_pct() -> float:
    """Sanity bound on |spot_now - spot_then| / price.  Rejects corrupt ticks.

    A 1-second spot move beyond ~0.5% on these majors is extraordinary; if the
    computed delta exceeds it we treat the fast-spot path as untrustworthy and
    fall back to the RTI print rather than inject a bad forecast level.
    """
    return _env_float("MERID_BINANCE_SPOT_MAX_DELTA_PCT", 0.005)


_STORE = BinanceSpotStore()
_STREAM: Optional["BinanceSpotStream"] = None
_STREAM_LOCK = threading.Lock()


class BinanceSpotStream:
    """Public Binance combined-stream WebSocket client (miniTicker by default).

    Runs in a background daemon thread with its own asyncio loop.  Mirrors the
    lifecycle of ``KalshiCfRtiStream``: ``start()``/``stop()`` are thread-safe,
    reconnects use exponential backoff, and a silence watchdog forces a
    reconnect if frames stop arriving.
    """

    def __init__(
        self,
        store: BinanceSpotStore,
        on_tick: Optional[Callable[[BinanceSpotTick], None]] = None,
    ) -> None:
        self.store = store
        self.on_tick = on_tick
        self.ws_url = _binance_ws_url()
        self._ws: Optional[Any] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._reconnect_delay = 1.0
        self._max_reconnect_delay = 60.0
        self._lock = threading.Lock()

    # ── message handling ────────────────────────────────────────────────
    async def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        # Combined stream wraps the payload: {"stream": "...", "data": {...}}.
        data = msg.get("data") if isinstance(msg, dict) else None
        if not isinstance(data, dict):
            data = msg if isinstance(msg, dict) else {}

        symbol = str(data.get("s") or "").upper()
        asset = _symbol_to_asset(symbol)
        if asset is None:
            return

        bid = _safe_float(data.get("b"))
        ask = _safe_float(data.get("a"))
        # bookTicker carries best bid/ask.  miniTicker (the default) carries
        # last trade in ``c``; aggTrade-style payloads use ``p``.
        last = _safe_float(data.get("p") if data.get("p") is not None else data.get("c"))
        if bid is not None and ask is not None and bid > 0 and ask > 0:
            price = (bid + ask) / 2.0
        elif last is not None and last > 0:
            price = last
            bid = ask = last
        else:
            return
        if price <= 0 or not (price == price):  # NaN guard
            return

        wall_ms = int(time.time() * 1000)
        mono_ns = time.monotonic_ns()
        event_ms = _safe_int(data.get("E") or data.get("T"))

        tick = BinanceSpotTick(
            asset=asset,
            symbol=symbol,
            price=price,
            bid=bid if bid is not None else price,
            ask=ask if ask is not None else price,
            wall_ms=wall_ms,
            mono_ns=mono_ns,
            event_ms=event_ms,
        )
        self.store.record(tick)
        if self.on_tick is not None:
            try:
                self.on_tick(tick)
            except Exception:
                logger.exception("[BINANCE-SPOT] on_tick callback error")

    async def _recv_loop(self) -> None:
        """Read frames until disconnect/silence; raise on terminal errors."""
        assert self._ws is not None
        silence_threshold_s = _env_float("MERID_BINANCE_SPOT_SILENCE_RECONNECT_S", 30.0)
        last_data_mono = time.monotonic()
        while self._running and self._ws is not None:
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=5.0)
            except asyncio.TimeoutError:
                if time.monotonic() - last_data_mono > silence_threshold_s:
                    logger.error(
                        "[BINANCE-SPOT] No frames for %.1fs - forcing reconnect",
                        time.monotonic() - last_data_mono,
                    )
                    break
                continue
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", "replace")
            last_data_mono = time.monotonic()
            await self._handle_message(raw)

    async def _run_once(self) -> None:
        logger.info("[BINANCE-SPOT] Connecting to %s", self.ws_url)
        async with websockets.connect(
            self.ws_url,
            ping_interval=20,
            ping_timeout=60,
            close_timeout=5,
            max_queue=1024,
        ) as ws:
            self._ws = ws
            logger.info("[BINANCE-SPOT] Connected")
            await self._recv_loop()

    async def run_forever(self) -> None:
        self._running = True
        while self._running:
            try:
                run_started = time.monotonic()
                await self._run_once()
                if time.monotonic() - run_started > 60.0:
                    self._reconnect_delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._running:
                    logger.warning(
                        "[BINANCE-SPOT] connection error: %s; reconnect in %.1fs",
                        exc,
                        self._reconnect_delay,
                    )
                    await asyncio.sleep(self._reconnect_delay)
                    self._reconnect_delay = min(
                        self._reconnect_delay * 2, self._max_reconnect_delay
                    )
            finally:
                self._ws = None

    def _thread_entry(self) -> None:
        try:
            asyncio.run(self.run_forever())
        except Exception:
            logger.exception("[BINANCE-SPOT] stream thread crashed")

    def start(self) -> None:
        with self._lock:
            if self._running or (self._thread and self._thread.is_alive()):
                return
            self._running = True
            self._reconnect_delay = 1.0
            self._thread = threading.Thread(
                target=self._thread_entry, name="binance-spot-ws", daemon=True
            )
            self._thread.start()
            logger.info("[BINANCE-SPOT] stream thread started")

    def stop(self) -> None:
        self._running = False
        ws = self._ws
        if ws is not None:
            try:
                loop = asyncio.get_event_loop()
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(ws.close()))
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)


def _symbol_to_asset(symbol: str) -> Optional[str]:
    sym = (symbol or "").upper()
    for asset, bsym in _ASSET_TO_BINANCE_SYMBOL.items():
        if sym == bsym:
            return asset
    return None


def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        f = float(v)
        return f if f == f else None  # NaN guard
    except (TypeError, ValueError):
        return None


def _safe_int(v: Any) -> Optional[int]:
    try:
        if v is None:
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


# ── public accessors ────────────────────────────────────────────────────────

def ensure_binance_spot_feed() -> Optional[BinanceSpotStream]:
    """Lazily start the Binance spot stream when enabled.  Returns the stream
    or ``None`` when disabled/unavailable.  Thread-safe, idempotent."""
    global _STREAM
    if not _env_bool("MERID_BINANCE_SPOT_ENABLED", False):
        return None
    with _STREAM_LOCK:
        if _STREAM is not None:
            return _STREAM
        # Guard against accidental live connections under pytest (same
        # convention as the CF-RTI adapter).
        if "PYTEST_CURRENT_TEST" in os.environ:
            logger.debug("[BINANCE-SPOT] skipping stream under pytest")
            return None
        stream = BinanceSpotStream(_STORE)
        try:
            stream.start()
        except Exception as exc:
            logger.error("[BINANCE-SPOT] stream start failed: %s", exc)
            return None
        _STREAM = stream
        logger.info("[BINANCE-SPOT] feed started url=%s", stream.ws_url)
        return stream


def stop_binance_spot_feed() -> None:
    """Stop the Binance spot stream (idempotent)."""
    global _STREAM
    with _STREAM_LOCK:
        stream = _STREAM
        _STREAM = None
    if stream is not None:
        try:
            stream.stop()
        except Exception:
            logger.exception("[BINANCE-SPOT] stop error")


def get_binance_spot(asset: str) -> Optional[BinanceSpotTick]:
    """Return the latest spot tick for ``asset`` if the feed is fresh enough."""
    if not _env_bool("MERID_BINANCE_SPOT_ENABLED", False):
        return None
    ensure_binance_spot_feed()
    tick = _STORE.latest_tick(asset)
    if tick is None:
        return None
    age_ms = int(time.time() * 1000) - tick.wall_ms
    if age_ms > _max_age_ms():
        return None
    return tick


def get_binance_spot_at(asset: str, wall_ms: int) -> Optional[float]:
    """Return the spot mid nearest ``wall_ms`` (receive-clock), or ``None``."""
    if not _env_bool("MERID_BINANCE_SPOT_ENABLED", False):
        return None
    ensure_binance_spot_feed()
    return _STORE.price_at(asset, int(wall_ms))


def settlement_forecast_level(
    asset: str,
    rti_price: float,
    rti_observed_ts_ms: Optional[int] = None,
    *,
    now_ms: Optional[int] = None,
) -> Optional[float]:
    """Fast-spot-adjusted forecast level for un-banked settlement samples.

    Returns ``rti_price + (spot_now - spot_at_rti_receive)`` when the Binance
    feed is enabled, fresh, and the historical lookup succeeds; otherwise
    ``None`` so the caller keeps the last BRTI print as the forecast level.

    ``rti_observed_ts_ms`` is the local receive time of the RTI print
    (``CfbRtiObservation.observed_ts_ms``) — the same wall-clock domain as the
    Binance ticks, so no cross-clock alignment is needed.
    """
    if not _env_bool("MERID_SETTLEMENT_FAST_SPOT", False):
        return None
    if rti_price is None or not (rti_price == rti_price) or rti_price <= 0:
        return None
    ensure_binance_spot_feed()

    now = int(now_ms if now_ms is not None else time.time() * 1000)
    latest = _STORE.latest_tick(asset)
    if latest is None:
        return None
    if (now - latest.wall_ms) > _max_age_ms():
        return None

    # Reference time: when the RTI print was received locally.  Fall back to
    # "now minus a nominal 1s print cadence" is NOT safe (unknown staleness), so
    # require the observed timestamp.
    if rti_observed_ts_ms is None:
        return None
    ref_ms = int(rti_observed_ts_ms)
    # Guard against a reference timestamp in the future or absurdly old.
    if ref_ms > now + 500 or (now - ref_ms) > _lookup_tolerance_ms():
        return None

    spot_then = _STORE.price_at(asset, ref_ms)
    if spot_then is None or spot_then <= 0:
        return None

    delta = latest.price - spot_then
    # Sanity bound: reject implausible deltas (corrupt tick / bad lookup).
    max_delta = abs(rti_price) * _max_delta_pct()
    if abs(delta) > max_delta:
        return None

    level = rti_price + delta
    if level <= 0 or not (level == level):
        return None
    return level


def spot_feed_health() -> Dict[str, Any]:
    """Health/telemetry snapshot for the spot feed."""
    return {
        "enabled": _env_bool("MERID_BINANCE_SPOT_ENABLED", False),
        "forecast_enabled": _env_bool("MERID_SETTLEMENT_FAST_SPOT", False),
        "running": _STREAM is not None and _STREAM._running,
        "stream": _spot_stream_name(),
        "assets": _STORE.snapshot(),
    }
