"""Property/scenario tests for position-cache accounting invariants.

2026-12-31 operator-directed rewrite of the exit-fill / cost-basis lane
(supersedes the quarantined test_exit_fill_without_position_fix_2026_07_21.py
fixture-drift family).  Money-critical accounting invariants, expressed as
generative properties rather than brittle per-case fixtures:

  P1  position size always equals the net sum of applied fills
  P2  average cost basis is the quantity-weighted mean of entry fills
  P3  a full exit sequence zeroes the position; no residual exposure
  P4  no phantom positions: exits never create or inflate a position,
      regardless of interleaving
  P5  entry proceeds/cost tracking stays coherent across partial sequences

Fixture contract (learned from the green maintained suites):
  - canonicalization_state="TRUSTED_LIVE_V1" (untrusted fills quarantine)
  - explicit leg prices yes/no_price_cents (the fill-coverage gate fails
    closed on cross-leg fills without them)
  - quantity_cc = contracts x 100 (centi-contracts)
  - unique fill_id per fill (durable idempotency gate)
"""

import asyncio
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st

from merid.event_venues.kalshi.position_cache import KalshiPositionCache

TICKER = "KXXRP15M-30DEC010000-00"  # far-future: never expired in tests


def _run(coro):
    return asyncio.run(coro)


class _FakeLedger:
    """Production-faithful fill evidence.  The ingestion pipeline finalizes
    the ledger record BEFORE the cache sees the fill event; the quantity-
    coverage classifier (2026-11-14, exactly-once across snapshot/event
    paths) reads that evidence to distinguish new fills from already-covered
    ones.  A cache fed fills WITHOUT ledger evidence falls into the
    empty-ledger trap: every subsequent fill looks already-covered and is
    skipped — the fixture-drift mechanism behind the entire retired lane."""

    def __init__(self):
        self._fills = []

    def record(self, fill_id, yes_delta_cc):
        self._fills.append(
            SimpleNamespace(
                fill_id=fill_id,
                canonicalization_state="TRUSTED_LIVE_V1",
                unmatched=False,
                derived_id=False,
                canonical_yes_delta_cc=yes_delta_cc,
                is_live=True,
            )
        )

    def get_fills_by_market(self, market_id):
        return list(self._fills)

    def get_fill_by_id(self, fill_id):
        for f in self._fills:
            if f.fill_id == fill_id:
                return f
        return None

    def get_fills(self):
        return list(self._fills)


def _yes_delta(action, side, quantity_cc):
    sign = 1 if (action, side) in (("buy", "yes"), ("sell", "no")) else -1
    return sign * quantity_cc


def _fresh_cache():
    cache = KalshiPositionCache()
    cache._positions.clear()
    cache._applied_fill_ids.clear()
    cache._fills_ledger = _FakeLedger()
    return cache


_fill_counter = [0]


def _fill_kwargs(price_cents, quantity_cc, action="buy", side="yes", is_exit=False):
    """Trusted fill with explicit leg prices.  For a YES-leg fill at P the
    NO complement is 100-P; leg prices satisfy the coverage gate without
    fabricating venue evidence."""
    _fill_counter[0] += 1
    n = _fill_counter[0]
    return dict(
        market_id=TICKER,
        contracts=quantity_cc // 100,
        price_cents=price_cents,
        fee_cents=0,
        side=side,
        action=action,
        is_exit=is_exit,
        quantity_cc=quantity_cc,
        client_order_id="prop-coid-%d" % n,
        fill_id="prop-fill-%d" % n,
        canonicalization_state="TRUSTED_LIVE_V1",
        yes_price_cents=price_cents if side == "yes" else 100 - price_cents,
        no_price_cents=(100 - price_cents) if side == "yes" else price_cents,
    )


async def _apply_sequence(cache, fills):
    """Apply fills in production order: ledger record finalizes first, then
    the cache consumes the fill event."""
    for fk in fills:
        cache._fills_ledger.record(
            fk["fill_id"], _yes_delta(fk["action"], fk["side"], fk["quantity_cc"])
        )
        await cache.on_fill(**fk)


# P1 — position size equals the net sum of applied fills

@settings(max_examples=25, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=99),      # price_cents
            st.integers(min_value=100, max_value=500),   # quantity_cc (1-5 contracts)
        ),
        min_size=1,
        max_size=6,
    )
)
def test_size_equals_sum_of_entry_fills(fill_spec):
    """Any sequence of same-side entry fills: quantity_cc == sum of fill
    quantities.  The 1-contract rule is enforced at order placement, NOT by
    dropping fills — the cache must track venue reality exactly."""

    async def scenario():
        cache = _fresh_cache()
        fills = [_fill_kwargs(p, q) for p, q in fill_spec]
        await _apply_sequence(cache, fills)
        return cache

    cache = _run(scenario())
    expected = sum(q for _, q in fill_spec)
    pos = cache._positions.get(TICKER)
    assert pos is not None, "entry fills must create a position"
    assert pos.quantity_cc == expected, (
        "size drift: expected %dcc from %s, got %s" % (expected, fill_spec, pos.quantity_cc)
    )


# P2 — average cost basis is the quantity-weighted mean

@settings(max_examples=25, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=99),
            st.integers(min_value=100, max_value=500),
        ),
        min_size=2,
        max_size=5,
    )
)
def test_cost_basis_is_weighted_mean(fill_spec):
    """avg_price_cents must equal the quantity-weighted mean of entry fill
    prices within sub-cent quantization — the accounting property the
    coverage diff proved was unique to the retired lane."""

    async def scenario():
        cache = _fresh_cache()
        fills = [_fill_kwargs(p, q) for p, q in fill_spec]
        await _apply_sequence(cache, fills)
        return cache

    cache = _run(scenario())
    pos = cache._positions.get(TICKER)
    assert pos is not None
    total_q = sum(q for _, q in fill_spec)
    weighted = sum(p * q for p, q in fill_spec) / total_q
    assert abs(pos.avg_price_cents - weighted) < 0.5, (
        "cost basis %sc diverges from weighted mean %.3fc for %s"
        % (pos.avg_price_cents, weighted, fill_spec)
    )


# P3 — full exit sequence zeroes the position

@settings(max_examples=20, deadline=None)
@given(
    st.integers(min_value=1, max_value=99),
    st.integers(min_value=100, max_value=400),
)
def test_full_exit_zeroes_position(entry_price, quantity_cc):
    """Enter then fully exit the same quantity: no residual exposure."""

    async def scenario():
        cache = _fresh_cache()
        entry = _fill_kwargs(entry_price, quantity_cc, action="buy", is_exit=False)
        cache._fills_ledger.record(entry["fill_id"], _yes_delta("buy", "yes", quantity_cc))
        await cache.on_fill(**entry)
        assert TICKER in cache._positions
        exitf = _fill_kwargs(entry_price, quantity_cc, action="sell", is_exit=True)
        cache._fills_ledger.record(exitf["fill_id"], _yes_delta("sell", "yes", quantity_cc))
        await cache.on_fill(**exitf)
        return cache

    cache = _run(scenario())
    pos = cache._positions.get(TICKER)
    residual = getattr(pos, "quantity_cc", 0) if pos is not None else 0
    assert residual == 0, (
        "full exit left residual exposure %dcc (position %s)"
        % (residual, "present" if pos is not None else "removed")
    )


# P4 — no phantom positions under any exit interleaving

@settings(max_examples=25, deadline=None)
@given(
    st.lists(
        st.integers(min_value=100, max_value=300),
        min_size=1,
        max_size=5,
    )
)
def test_exit_only_sequence_never_creates_position(exit_sizes):
    """Exits without any entry — in any quantity — must never create a
    position.  The XRP side-inversion incident class."""

    async def scenario():
        cache = _fresh_cache()
        fills = [_fill_kwargs(50, q, action="sell", is_exit=True) for q in exit_sizes]
        await _apply_sequence(cache, fills)
        return cache

    cache = _run(scenario())
    pos = cache._positions.get(TICKER)
    assert pos is None or getattr(pos, "quantity_cc", 0) == 0, (
        "phantom position materialized from exit-only sequence %s" % exit_sizes
    )


def test_exit_first_then_entry_has_correct_size():
    """Interleaved: exit rejected (no position), then entry applies clean.
    The exit rejection must not corrupt subsequent entry accounting."""

    async def scenario():
        cache = _fresh_cache()
        exitf = _fill_kwargs(50, 200, action="sell", is_exit=True)
        cache._fills_ledger.record(exitf["fill_id"], _yes_delta("sell", "yes", 200))
        await cache.on_fill(**exitf)
        assert TICKER not in cache._positions or cache._positions[TICKER].quantity_cc == 0
        entry = _fill_kwargs(60, 300, action="buy", is_exit=False)
        cache._fills_ledger.record(entry["fill_id"], _yes_delta("buy", "yes", 300))
        await cache.on_fill(**entry)
        return cache

    cache = _run(scenario())
    pos = cache._positions.get(TICKER)
    assert pos is not None, "entry after rejected exit must apply"
    assert pos.quantity_cc == 300, (
        "rejected exit corrupted subsequent entry: %dcc != 300cc" % pos.quantity_cc
    )
    assert abs(pos.avg_price_cents - 60) < 0.5


@settings(max_examples=20, deadline=None)
@given(
    st.integers(min_value=100, max_value=300),   # entry size
    st.integers(min_value=100, max_value=300),   # exit size (independent)
)
def test_position_never_negative(entry_q, exit_q):
    """Whatever the entry/exit size relationship, quantity_cc never goes
    negative — negative positions are the side-inversion signature."""

    async def scenario():
        cache = _fresh_cache()
        entry = _fill_kwargs(50, entry_q, action="buy", is_exit=False)
        cache._fills_ledger.record(entry["fill_id"], _yes_delta("buy", "yes", entry_q))
        await cache.on_fill(**entry)
        exitf = _fill_kwargs(50, exit_q, action="sell", is_exit=True)
        cache._fills_ledger.record(exitf["fill_id"], _yes_delta("sell", "yes", exit_q))
        await cache.on_fill(**exitf)
        return cache

    cache = _run(scenario())
    pos = cache._positions.get(TICKER)
    qty = getattr(pos, "quantity_cc", 0) if pos is not None else 0
    assert qty >= 0, "negative position %dcc from entry=%d exit=%d" % (qty, entry_q, exit_q)


# P5 — proceeds/cost tracking coherence across partial sequences

@settings(max_examples=20, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=99),
            st.integers(min_value=100, max_value=400),
        ),
        min_size=1,
        max_size=4,
    )
)
def test_entry_cost_tracks_fill_sequence(fill_spec):
    """entry_price_cost_usd must stay consistent with the fill-implied
    cost of the open quantity."""

    async def scenario():
        cache = _fresh_cache()
        fills = [_fill_kwargs(p, q) for p, q in fill_spec]
        await _apply_sequence(cache, fills)
        return cache

    cache = _run(scenario())
    pos = cache._positions.get(TICKER)
    assert pos is not None
    cost = getattr(pos, "entry_price_cost_usd", None)
    if cost is None:
        pytest.skip("entry_price_cost_usd not tracked on this position object")
    expected_cost = sum(p * q for p, q in fill_spec) / 10000.0  # cc*cents -> dollars
    assert abs(float(cost) - expected_cost) < 0.02, (
        "cost tracking %s diverges from fill-implied %.4f for %s"
        % (cost, expected_cost, fill_spec)
    )
