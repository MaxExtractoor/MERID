"""Shared harness helpers for router-level execution-port tests.

The 2026-12 divergence-guard rework removed the fail-open bypass for missing
WS evidence, and submit-time revalidation is fail-closed on missing economics.
Any test that routes an entry through ``_route_live`` must therefore model the
production input shape honestly:

* a live sequence-confirmed, snapshot-complete WS market state coherent with
  the deterministic client's seeded book (``install_ws_state_mirror``), and
* selected-side probability provenance on the entry intent
  (``ENTRY_REVALIDATION_ECONOMICS``).
"""

from __future__ import annotations

import time
from types import SimpleNamespace


# Economics provenance every production entry carries out of trade_decision.
# 65c on the standard 45/55 seeded book clears both the 50c maker and 55c
# taker proposals after fees + the 1.5c default required-edge floor.
ENTRY_REVALIDATION_ECONOMICS = {
    "p_yes": 0.65,
    "p_no": 0.35,
    "p_selected": 0.65,
}


def install_ws_state_mirror(monkeypatch, client) -> None:
    """Monkeypatch the market-state store getter so ``store.get(ticker)``
    returns a WS-authoritative state mirroring the client's seeded orderbook.

    Tickers with no seeded book return None — preserving the fail-closed
    behavior the guard now correctly enforces for genuinely unknown books.
    """
    from merid.event_venues.kalshi.market_state import BookHealth

    class _MirrorStore:
        def get(self, ticker):
            book = client._orderbooks.get(ticker)
            if book is None:
                return None
            bid = float(book["best_bid_cents"])
            ask = float(book["best_ask_cents"])
            bsize = float(book["bid_size"])
            asize = float(book["ask_size"])
            now_mono = time.monotonic()
            return SimpleNamespace(
                best_bid_cents=bid,
                best_ask_cents=ask,
                best_no_bid_cents=100.0 - ask,
                best_no_ask_cents=100.0 - bid,
                yes_bids=[(bid, bsize)],
                no_bids=[(100.0 - ask, asize)],
                best_bid_size=bsize,
                best_ask_size=asize,
                mid_cents=(bid + ask) / 2.0,
                sequence=1,
                data_source="WS_LIVE",
                quote_owner="WS_FRESH_VERIFIED",
                snapshot_complete=True,
                live_sequence_confirmed=True,
                book_initialized=True,
                book_health=BookHealth.LIVE,
                last_ws_update_ts=now_mono,
                last_book_update_ts=now_mono,
                last_book_update_wall_ts=time.time(),
                yes_crossed=False,
                no_crossed=False,
            )

        def _validate_yes_no_invariants(self, ticker, yes_bid, yes_ask, no_bid, no_ask):
            # Mirror the production invariant contract: incomplete (one-sided)
            # data is allowed; complete data must satisfy duality sums and
            # bid<=ask ordering.
            if not all(x is not None for x in (yes_bid, yes_ask, no_bid, no_ask)):
                return True
            if abs((yes_bid + no_ask) - 100) > 2:
                return False
            if abs((yes_ask + no_bid) - 100) > 2:
                return False
            if yes_bid > yes_ask or no_bid > no_ask:
                return False
            return True

        def _set_snapshot_complete(self, *args, **kwargs) -> None:
            pass

        def _set_book_health(self, *args, **kwargs) -> None:
            pass

    monkeypatch.setattr(
        "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
        lambda: _MirrorStore(),
    )
