"""Production-faithful position-cache fill fixtures — shared helper.

Extracted 2026-12-31 from test_position_accounting_properties.py so the
legacy fill-family tests can adopt production ordering with a one-line
import instead of per-test rewrites (operator directive).

The contract that matters — production ingestion ordering:

  1. the fill's ledger record finalizes FIRST
  2. THEN the position cache consumes the fill event

The quantity-coverage classifier (position_cache._classify_fill_coverage,
2026-11-14) reads ledger evidence to distinguish new fills from
already-covered ones.  Tests that feed fills WITHOUT ledger evidence fall
into the empty-ledger trap: after the first fill applies, every subsequent
fill measures pre_position inconsistent with both "covered" and "new"
outcomes, classifies ambiguous, and fails closed forever — the fixture-drift
mechanism behind the retired exit-fill lane.

Production itself can now surface the same regression: occurrence counting +
rate-limited warning at [POSITION-CACHE-FILL-NO-LEDGER-RECORD].

Fixture contract (learned from the green maintained suites):
  - canonicalization_state="TRUSTED_LIVE_V1" (untrusted fills quarantine)
  - explicit leg prices yes/no_price_cents (the fill-coverage gate fails
    closed on cross-leg fills without them)
  - quantity_cc = contracts x 100 (centi-contracts)
  - unique fill_id per fill (durable idempotency gate)
"""

from types import SimpleNamespace

from merid.event_venues.kalshi.position_cache import KalshiPositionCache

TEST_TICKER = "KXXRP15M-30DEC010000-00"  # far-future: never expired in tests


class FakeFillsLedger:
    """Production-faithful fill evidence — see module docstring."""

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


def yes_delta(action, side, quantity_cc):
    sign = 1 if (action, side) in (("buy", "yes"), ("sell", "no")) else -1
    return sign * quantity_cc


def fresh_cache():
    cache = KalshiPositionCache()
    cache._positions.clear()
    cache._applied_fill_ids.clear()
    cache._fills_ledger = FakeFillsLedger()
    return cache


_fill_counter = [0]


def fill_kwargs(price_cents, quantity_cc, action="buy", side="yes", is_exit=False,
                ticker=TEST_TICKER):
    """Trusted fill with explicit leg prices.  For a YES-leg fill at P the
    NO complement is 100-P; leg prices satisfy the coverage gate without
    fabricating venue evidence."""
    _fill_counter[0] += 1
    n = _fill_counter[0]
    return dict(
        market_id=ticker,
        contracts=quantity_cc // 100,
        price_cents=price_cents,
        fee_cents=0,
        side=side,
        action=action,
        is_exit=is_exit,
        quantity_cc=quantity_cc,
        client_order_id="fx-coid-%d" % n,
        fill_id="fx-fill-%d" % n,
        canonicalization_state="TRUSTED_LIVE_V1",
        yes_price_cents=price_cents if side == "yes" else 100 - price_cents,
        no_price_cents=(100 - price_cents) if side == "yes" else price_cents,
    )


async def apply_sequence_production_order(cache, fills):
    """Apply fills in production order: ledger record finalizes first, then
    the cache consumes the fill event.  THIS is the one-line adoption for
    legacy tests: replace direct ``await cache.on_fill(...)`` loops with
    ``await apply_sequence_production_order(cache, [fill_kwargs(...)])``."""
    for fk in fills:
        cache._fills_ledger.record(
            fk["fill_id"], yes_delta(fk["action"], fk["side"], fk["quantity_cc"])
        )
        await cache.on_fill(**fk)
