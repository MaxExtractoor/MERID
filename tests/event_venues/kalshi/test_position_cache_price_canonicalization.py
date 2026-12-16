"""
Position cache price canonicalization tests.

These tests protect against the 2026-08-29 NO-position avg_price_cents bug
where the cache was flipping REST-reported NO prices via 100 - price or
overriding REST with a fill-derived complement.  REST must remain authoritative
and all prices must stay in the position's own outcome space.
"""

import pytest
from decimal import Decimal
from types import SimpleNamespace

from merid.event_venues.kalshi.position_cache import (
    KalshiPositionCache,
    CachedPosition,
    _is_expired_ticker,
    _is_test_ticker,
    _fill_position_side_price_cents,
    _fill_position_side_price_dollars,
)


@pytest.fixture(autouse=True)
async def _clear_cache(monkeypatch):
    """Reset the singleton cache and neutralize environment checks."""
    monkeypatch.setattr("merid.event_venues.kalshi.position_cache._is_expired_ticker", lambda t: False)
    monkeypatch.setattr("merid.event_venues.kalshi.position_cache._is_test_ticker", lambda t: False)
    cache = KalshiPositionCache()
    await cache.clear()
    cache._last_sync = None
    cache._last_rest_sync_timestamp = 0.0
    yield
    await cache.clear()
    cache._last_sync = None
    cache._last_rest_sync_timestamp = 0.0


class TestRestAvgPriceAuthority:
    """REST-provided avg_price_cents must be used as-is, never complemented."""

    @pytest.mark.asyncio
    async def test_sync_from_rest_uses_no_avg_price_unflipped(self):
        """A long NO position with REST avg_price_cents=37 must stay 37."""
        cache = KalshiPositionCache()
        market_id = "KXBTC15M-CANON-NO"

        await cache.sync_from_rest(
            positions=[
                {
                    "market_id": market_id,
                    "quantity_cc": 100,
                    "side": "no",
                    "avg_price_cents": 37,
                }
            ],
            force=True,
        )

        pos = cache._positions[market_id]
        assert pos.side == "no"
        assert pos.thesis_side == "no"
        assert pos.contracts == 1
        assert pos.avg_price_cents == 37, (
            f"REST NO avg_price_cents was flipped: got {pos.avg_price_cents}, expected 37"
        )

    @pytest.mark.asyncio
    async def test_sync_from_rest_uses_yes_avg_price_unflipped(self):
        """A long YES position with REST avg_price_cents=63 must stay 63."""
        cache = KalshiPositionCache()
        market_id = "KXBTC15M-CANON-YES"

        await cache.sync_from_rest(
            positions=[
                {
                    "market_id": market_id,
                    "quantity_cc": 100,
                    "side": "yes",
                    "avg_price_cents": 63,
                }
            ],
            force=True,
        )

        pos = cache._positions[market_id]
        assert pos.side == "yes"
        assert pos.thesis_side == "yes"
        assert pos.contracts == 1
        assert pos.avg_price_cents == 63


class TestFillPositionSidePrice:
    """Stored YES/NO leg prices select the held-side price; no complement."""

    def test_fill_position_side_price_prefers_stored_leg(self):
        fill = SimpleNamespace(
            yes_price_dollars=Decimal("0.59"),
            no_price_dollars=Decimal("0.41"),
            canonical_position_side="yes",
            canonical_leg_price_cents=None,
            side="yes",
            price_cents=59,
        )
        assert _fill_position_side_price_cents(fill, "no") == 41
        assert _fill_position_side_price_cents(fill, "yes") == 59

    def test_fill_position_side_price_no_complement_on_missing_leg(self):
        fill = SimpleNamespace(
            yes_price_dollars=Decimal("0.59"),
            no_price_dollars=None,
            canonical_position_side="yes",
            canonical_leg_price_cents=None,
            side="yes",
            price_cents=59,
        )
        # No NO price is stored and we must not synthesize one.
        assert _fill_position_side_price_cents(fill, "no") is None




class TestFillPositionSideExactPrice:
    """Exact dollar cost uses the same leg-orientation truth as integer display."""

    def test_exact_price_orients_swapped_labels_with_canonical_leg(self):
        fill = SimpleNamespace(
            # Labels are swapped: the NO execution price is 41c, but it is
            # stored in the YES field.  Canonical evidence must orient them.
            yes_price_dollars=Decimal("0.4123"),
            no_price_dollars=Decimal("0.5877"),
            canonical_position_side="no",
            canonical_leg_price_cents=41,
            side="no",
            price_cents=41,
        )
        assert _fill_position_side_price_dollars(fill, "no") == Decimal("0.4123")
        assert _fill_position_side_price_dollars(fill, "yes") == Decimal("0.5877")

    def test_exact_price_does_not_complement_missing_leg(self):
        fill = SimpleNamespace(
            yes_price_dollars=Decimal("0.59"),
            no_price_dollars=None,
            canonical_position_side="yes",
            canonical_leg_price_cents=59,
            side="yes",
            price_cents=59,
        )
        assert _fill_position_side_price_dollars(fill, "yes") == Decimal("0.59")
        assert _fill_position_side_price_dollars(fill, "no") is None

class TestCachedPositionApplyFillCrossLeg:
    """Cross-leg fills use the stored opposite-leg price, not 100 - side."""

    def test_sell_yes_opens_long_no_with_stored_leg_prices(self):
        """SELL_YES at a YES price of 59c opens a long NO position at 41c."""
        pos = CachedPosition(
            market_id="KXBTC15M-CROSS",
            agent_id="test",
            thesis_side="no",
            contracts=0,
            side="no",
            avg_price_cents=0,
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )
        pos.apply_fill(
            contracts=1,
            price_cents=59,
            fee_cents=0,
            side="yes",
            action="sell",
            yes_price_cents=59,
            no_price_cents=41,
        )
        assert pos.contracts == 1
        assert pos.side == "no"
        # Held-side price must be the NO leg price, not 100 - 59.
        assert pos.avg_price_cents == 41

    def test_buy_no_closes_long_yes_with_stored_leg_prices(self):
        """BUY_NO at 40c closes a long YES position; the YES leg price is 60c."""
        pos = CachedPosition(
            market_id="KXBTC15M-CROSS",
            agent_id="test",
            thesis_side="yes",
            contracts=1,
            side="yes",
            avg_price_cents=50,
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )
        pos.apply_fill(
            contracts=1,
            price_cents=40,
            fee_cents=0,
            side="no",
            action="buy",
            yes_price_cents=60,
            no_price_cents=40,
        )
        assert pos.contracts == 0
        # PnL uses the position-side exit price (YES = 60c) minus entry (50c)
        assert float(pos.realized_pnl_usd) == pytest.approx(0.10)


class TestCachedPositionProceedsBasedPnL:
    """Authoritative signed cash proceeds drive realized PnL, not leg-price math."""

    def test_sell_no_long_yes_pnl_uses_proceeds(self):
        """SELL_NO (long YES) at 66c, then BUY_NO to close at 34c = -32c loss."""
        pos = CachedPosition(
            market_id="KXBTC15M-PROCEEDS",
            agent_id="test",
            thesis_side="yes",
            contracts=0,
            side="yes",
            avg_price_cents=0,
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )
        # Entry: SELL_NO 0.26 contracts at 66c, fee 0.00164
        pos.apply_fill(
            contracts=1,
            price_cents=66,
            fee_cents=0,
            side="no",
            action="sell",
            yes_price_cents=34,
            no_price_cents=66,
            proceeds_dollars=Decimal("0.66"),
        )
        assert pos.side == "yes"
        assert pos.quantity_cc == 100

        # Exit: BUY_NO 1 contract at 66c (position side is YES, so price is 34c),
        # but the authoritative proceeds are -0.34 (gross) - fee.
        pos.apply_fill(
            contracts=1,
            price_cents=34,
            fee_cents=0,
            side="no",
            action="buy",
            yes_price_cents=34,
            no_price_cents=66,
            proceeds_dollars=Decimal("-0.34"),
        )
        assert pos.contracts == 0
        # entry_cash_proceeds (+0.66) + close_proceeds (-0.34) = +0.32
        assert float(pos.realized_pnl_usd) == pytest.approx(0.32)

    def test_buy_yes_long_yes_pnl_uses_proceeds_with_fee(self):
        """BUY_YES at 25c, then SELL_YES at 9.6c = -15.4c gross loss, minus fee."""
        pos = CachedPosition(
            market_id="KXBTC15M-PROCEEDS-FEE",
            agent_id="test",
            thesis_side="yes",
            contracts=0,
            side="yes",
            avg_price_cents=0,
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )
        pos.apply_fill(
            contracts=1,
            price_cents=25,
            fee_cents=0,
            side="yes",
            action="buy",
            yes_price_cents=25,
            no_price_cents=75,
            proceeds_dollars=Decimal("-0.25"),
        )
        pos.apply_fill(
            contracts=1,
            price_cents=9,
            fee_cents=1,
            side="yes",
            action="sell",
            yes_price_cents=9,
            no_price_cents=91,
            proceeds_dollars=Decimal("0.08"),  # 0.09 - 0.01 fee
        )
        assert pos.contracts == 0
        # -0.25 entry + 0.08 close = -0.17
        assert float(pos.realized_pnl_usd) == pytest.approx(-0.17)

    def test_partial_close_uses_proportional_cost_basis(self):
        """A partial close allocates the correct fraction of entry proceeds."""
        pos = CachedPosition(
            market_id="KXBTC15M-PARTIAL",
            agent_id="test",
            thesis_side="yes",
            contracts=2,
            side="yes",
            avg_price_cents=50,
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )
        pos.entry_cash_proceeds_usd = Decimal("-1.00")  # 2 contracts at 50c

        # Sell 1 contract at 60c, proceeds +0.60
        pos.apply_fill(
            contracts=1,
            price_cents=60,
            fee_cents=0,
            side="yes",
            action="sell",
            yes_price_cents=60,
            no_price_cents=40,
            proceeds_dollars=Decimal("0.60"),
        )
        assert pos.quantity_cc == 100
        # half of -1.00 cost = -0.50; realized = 0.60 + (-0.50) = 0.10
        assert float(pos.realized_pnl_usd) == pytest.approx(0.10)
        assert float(pos.entry_cash_proceeds_usd) == pytest.approx(-0.50)


class TestHeldSideEntryPriceInvariant:
    """2026-10-05: provenance restore must never leak the canonical execution
    leg into the held-side entry basis.

    Incident: a BUY_NO @73c fill stored its canonical leg as SELL_YES @27c.
    A rehydration path restored entry_fill_price=27 onto a position whose
    held-side REST average was 73 -> wrong-space basis -> TP/SL math off by
    46c.  The restore must detect leg-vs-held parity (sum == 100) and convert.
    """

    def _position(self, side: str = "no", avg: int = 73) -> CachedPosition:
        return CachedPosition(
            market_id="KXBTC15M-PROV-INVARIANT",
            agent_id="test",
            thesis_side=side,
            contracts=1,
            side=side,
            avg_price_cents=avg,
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )

    def _snapshot(self, entry_fill_price_cents=None, entry_price_cents=None):
        return SimpleNamespace(
            snapshot_id="snap-1",
            tp_policy_id=None,
            tp_policy_version=None,
            sl_policy_id=None,
            sl_policy_version=None,
            client_order_id="co-1",
            fill_id="fill-1",
            order_id="ord-1",
            tp_price_cents=None,
            take_profit_r_multiple=None,
            stop_loss_enabled=False,
            sl_price_cents=None,
            entry_fill_price_cents=entry_fill_price_cents,
            entry_price_cents=entry_price_cents,
            entry_fill_timestamp=None,
            entry_executable_bid_cents=None,
            entry_executable_ask_cents=None,
            entry_book_capture_quality="UNKNOWN",
            entry_book_timestamp=None,
            entry_book_sequence=None,
            entry_book_source=None,
            entry_fair_value=None,
            entry_market_value=None,
            entry_edge=None,
            exit_policy_id=None,
        )

    def test_leg_complement_converted_to_held_side(self):
        """NO position, held avg=73, snapshot carries leg 27 -> restored as 73."""
        cache = KalshiPositionCache()
        pos = self._position(side="no", avg=73)
        pos = cache._apply_provenance_snapshot_to_cached_position(
            pos, self._snapshot(entry_fill_price_cents=27), complete=True
        )
        assert pos.entry_fill_price_cents == 73, (
            f"complement leg leaked into held-side basis: {pos.entry_fill_price_cents}"
        )

    def test_held_side_price_unchanged(self):
        """Snapshot that already carries the held-side price stays unchanged."""
        cache = KalshiPositionCache()
        pos = self._position(side="no", avg=73)
        pos = cache._apply_provenance_snapshot_to_cached_position(
            pos, self._snapshot(entry_fill_price_cents=73), complete=True
        )
        assert pos.entry_fill_price_cents == 73

    def test_yes_side_complement_converted(self):
        """YES position, held avg=37, snapshot leg=63 -> restored as 37."""
        cache = KalshiPositionCache()
        pos = self._position(side="yes", avg=37)
        pos = cache._apply_provenance_snapshot_to_cached_position(
            pos, self._snapshot(entry_fill_price_cents=63), complete=True
        )
        assert pos.entry_fill_price_cents == 37

    def test_non_complement_price_not_flipped(self):
        """A snapshot price that is NOT the complement must not be converted —
        an honestly divergent basis is a BASIS_DISPUTED concern, not leg confusion."""
        cache = KalshiPositionCache()
        pos = self._position(side="no", avg=73)
        pos = cache._apply_provenance_snapshot_to_cached_position(
            pos, self._snapshot(entry_fill_price_cents=70), complete=True
        )
        assert pos.entry_fill_price_cents == 70


def test_legacy_fractional_contract_fill_floors_to_centi_grid_without_truncating_to_zero():
    """Compatibility fills must convert fractional contracts before centi quantization."""
    pos = CachedPosition(
        market_id="KXBTC15M-FRACTIONAL-LEGACY",
        agent_id="test",
        thesis_side="yes",
        contracts=0,
        side="yes",
        avg_price_cents=0,
        realized_pnl_usd=Decimal("0"),
        unrealized_pnl_usd=Decimal("0"),
    )
    pos.apply_fill(
        contracts=0.755,
        price_cents=60,
        fee_cents=0,
        side="yes",
        action="buy",
        quantity_cc=None,
    )
    assert pos.quantity_cc == 75
    assert float(pos.contracts) == pytest.approx(0.75)


class TestFallbackProceedsPositionEffect:
    """Fallback cash proceeds follow position effect, not raw execution form."""

    def test_cross_leg_entry_fallback_is_acquisition_cost_not_positive_sale(self):
        pos = CachedPosition(
            market_id="KXBTC15M-FB-ENTRY",
            agent_id="test",
            thesis_side="no",
            contracts=0,
            side="no",
            avg_price_cents=0,
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )
        pos.apply_fill(
            contracts=1,
            price_cents=59,
            fee_cents=0,
            side="yes",
            action="sell",
            yes_price_cents=59,
            no_price_cents=41,
            proceeds_dollars=None,
        )
        assert pos.entry_cash_proceeds_usd == Decimal("-0.41")

    def test_cross_leg_exit_fallback_is_close_proceeds_not_negative_buy(self):
        pos = CachedPosition(
            market_id="KXBTC15M-FB-EXIT",
            agent_id="test",
            thesis_side="no",
            contracts=1,
            side="no",
            avg_price_cents=41,
            entry_cash_proceeds_usd=Decimal("-0.41"),
            entry_price_cost_usd=Decimal("0.41"),
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )
        pos.apply_fill(
            contracts=1,
            price_cents=65,
            fee_cents=0,
            side="yes",
            action="buy",
            yes_price_cents=65,
            no_price_cents=35,
            proceeds_dollars=None,
        )
        assert pos.contracts == 0
        assert pos.realized_pnl_usd == Decimal("-0.06")


class TestFractionalTailPositionAccounting:
    """Cached positions preserve decimal executable prices and exact cost basis."""

    def test_fractional_yes_entry_and_partial_close_release_exact_cost(self):
        pos = CachedPosition(
            market_id="KXBTC15M-TAIL",
            agent_id="test",
            thesis_side="yes",
            contracts=Decimal("0"),
            side="yes",
            avg_price_cents=None,
        )
        pos.apply_fill(
            contracts=1.5,
            quantity_cc=150,
            price_cents=95.3,
            fee_cents=0,
            side="yes",
            action="buy",
            yes_price_cents=95.3,
            no_price_cents=4.7,
            proceeds_dollars=Decimal("-1.4295"),
            position_price_dollars=Decimal("0.9530"),
        )
        assert pos.quantity_cc == 150
        assert pos.avg_price_cents == pytest.approx(95.3)
        assert pos.entry_price_cost_usd == Decimal("1.4295")

        pos.apply_fill(
            contracts=0.5,
            quantity_cc=50,
            price_cents=97.4,
            fee_cents=0,
            side="yes",
            action="sell",
            yes_price_cents=97.4,
            no_price_cents=2.6,
            proceeds_dollars=Decimal("0.487"),
            position_price_dollars=Decimal("0.9740"),
        )
        assert pos.quantity_cc == 100
        assert pos.avg_price_cents == pytest.approx(95.3)
        assert pos.entry_price_cost_usd == pytest.approx(Decimal("0.953"))

    def test_fractional_no_entry_uses_exact_complement_leg_price(self):
        pos = CachedPosition(
            market_id="KXBTC15M-TAIL-NO",
            agent_id="test",
            thesis_side="no",
            contracts=Decimal("0"),
            side="no",
            avg_price_cents=None,
        )
        pos.apply_fill(
            contracts=1,
            quantity_cc=100,
            price_cents=4.7,
            fee_cents=0,
            side="no",
            action="buy",
            yes_price_cents=95.3,
            no_price_cents=4.7,
            proceeds_dollars=Decimal("-0.047"),
            position_price_dollars=Decimal("0.0470"),
        )
        assert pos.side == "no"
        assert pos.avg_price_cents == pytest.approx(4.7)
        assert pos.entry_price_cost_usd == Decimal("0.047")


class TestCrossLegWindowExposureNotional:
    """Window exposure must be accounted in the acquired outcome's price space."""

    @pytest.mark.asyncio
    async def test_sell_yes_opening_long_no_uses_no_leg_notional(self, monkeypatch):
        """A maker BUY_NO reported as SELL_YES@40c acquires NO at 60c.

        If the cache accounts the YES execution leg instead, it releases only
        $0.40 of the $0.60 resting reservation and records only $0.40 of real
        exposure: $0.20 leaks as permanent resting exposure while the live
        position is undercounted by the same amount.
        """
        from datetime import datetime, timezone

        import merid.event_venues.kalshi.offset_hedging as offset_hedging
        import merid.event_venues.kalshi.round_trip_monitor as round_trip_monitor
        import merid.event_venues.kalshi.bankroll_service_v2 as bankroll_service_v2
        import merid.risk.profiles.kalshi_crypto_15m_risk_envelope as envelope_mod

        envelope_calls = []

        class _Envelope:
            def release_resting_order_exposure(self, *, agent_id, order_notional_usd):
                envelope_calls.append(("release", agent_id, Decimal(str(order_notional_usd))))

            def record_order_execution(self, *, agent_id, order_notional_usd, asset=None):
                envelope_calls.append(("execute", agent_id, Decimal(str(order_notional_usd)), asset))

        async def _no_bankroll_service():
            return None

        async def _no_hedge(*args, **kwargs):
            return None

        class _RoundTripMonitor:
            def record_entry(self, record):
                return None

        monkeypatch.setattr(envelope_mod, "get_kalshi_crypto_15m_risk_envelope", lambda *a, **k: _Envelope())
        monkeypatch.setattr(bankroll_service_v2, "get_bankroll_service", _no_bankroll_service)
        monkeypatch.setattr(offset_hedging, "handle_fill_for_hedging", _no_hedge)
        monkeypatch.setattr(round_trip_monitor, "get_round_trip_monitor", lambda: _RoundTripMonitor())

        fill = SimpleNamespace(
            fill_id="fill-crossleg-no-entry",
            order_id="order-crossleg-no-entry",
            created_time=datetime.now(timezone.utc),
            canonical_position_side="yes",
            canonical_position_action="sell",
            canonical_leg_price_cents=40,
            canonical_yes_delta_cc=-100,
            yes_price_dollars=Decimal("0.4000"),
            no_price_dollars=Decimal("0.6000"),
            proceeds_dollars=Decimal("-0.6000"),
            quantity_cc=100,
            count_fp=Decimal("1.00"),
            exchange_index=2,
            unmatched=False,
            is_exit=False,
            reduce_only=False,
            entry_or_exit="entry",
            raw_payload={},
            client_order_id="merid-crossleg-no-entry",
            agent_id="XRP_15M",
        )

        class _Ledger:
            def get_fill_by_id(self, fill_id):
                return fill if fill_id == fill.fill_id else None

        cache = KalshiPositionCache()
        cache._positions.clear()
        cache._applied_fill_ids.clear()
        cache._fills_ledger = _Ledger()
        monkeypatch.setattr(cache, "_upsert_monitor_position", lambda *a, **k: None)
        monkeypatch.setattr(cache, "_save_applied_fill_ids", lambda: None)

        await cache.on_fill(
            market_id="KXXRP15M-30DEC010000-00",
            contracts=1,
            price_cents=40,
            fee_cents=0,
            side="yes",
            action="sell",
            is_exit=False,
            client_order_id="merid-crossleg-no-entry",
            fill_id=fill.fill_id,
            quantity_cc=100,
            canonicalization_state="TRUSTED_LIVE_V1",
            yes_price_cents=40,
            no_price_cents=60,
        )

        execute_calls = [c for c in envelope_calls if c[0] == "execute"]
        release_calls = [c for c in envelope_calls if c[0] == "release"]
        assert execute_calls, "entry fill must record execution exposure"
        assert release_calls, "entry fill must release the resting reservation"
        assert execute_calls[0][2] == Decimal("0.6")
        assert release_calls[0][2] == Decimal("0.6")

        position = cache._positions["KXXRP15M-30DEC010000-00"]
        assert position.side == "no"
        assert position.thesis_side == "no"
        assert position.avg_price_cents == 60
        assert position.entry_fill_price_cents == 60
        assert position.all_in_entry_basis_cents == 60
        assert position.entry_price_cost_usd == Decimal("0.6000")
        assert position.entry_cash_proceeds_usd == Decimal("-0.6000")


def test_monitor_upsert_crossleg_entry_uses_held_side_price_for_targets(monkeypatch):
    """The monitor must not arm TP/scale geometry from the execution leg.

    For SELL_YES@40 opening long NO@60, a fallback target derived from 40c
    would sit below the true entry and harvest an immediate loss.  The monitor
    position must use the cached NO@60 basis.
    """
    import merid.position_management.position_monitor as position_monitor

    captured = {}

    class _Monitor:
        def upsert_position(self, position, caller=None):
            captured["position"] = position
            captured["caller"] = caller

    monkeypatch.setattr(position_monitor, "get_position_monitor", lambda: _Monitor())

    cache = KalshiPositionCache()
    cached = CachedPosition(
        market_id="KXXRP15M-CROSS-MONITOR",
        agent_id="XRP_15M",
        contracts=1,
        quantity_cc=100,
        side="no",
        thesis_side="no",
        outcome_side="no",
        avg_price_cents=60,
        entry_fill_price_cents=60,
        all_in_entry_basis_cents=60,
        realized_pnl_usd=Decimal("0"),
        unrealized_pnl_usd=Decimal("0"),
    )

    cache._upsert_monitor_position(
        cached_position=cached,
        client_order_id="merid-crossleg-monitor",
        fill_id="fill-crossleg-monitor",
        fill_source="alpha",
        is_exit=False,
        price_cents=40,  # execution YES leg; must not drive target geometry
    )

    monitored = captured.get("position")
    assert monitored is not None
    assert monitored.side.value.lower() == "no"
    assert monitored.avg_entry_price_cents == 60
    assert monitored.entry_fill_price_cents == 60
    assert monitored.take_profit_price_cents is not None
    assert monitored.take_profit_price_cents > 60


def _install_fill_side_effect_stubs(monkeypatch):
    """Neutralize external fill side effects and capture window exposure calls."""
    import merid.event_venues.kalshi.offset_hedging as offset_hedging
    import merid.event_venues.kalshi.round_trip_monitor as round_trip_monitor
    import merid.event_venues.kalshi.bankroll_service_v2 as bankroll_service_v2
    import merid.risk.profiles.kalshi_crypto_15m_risk_envelope as envelope_mod

    envelope_calls = []

    class _Envelope:
        def release_resting_order_exposure(self, *, agent_id, order_notional_usd):
            envelope_calls.append(("release", agent_id, Decimal(str(order_notional_usd))))

        def record_order_execution(self, *, agent_id, order_notional_usd, asset=None):
            envelope_calls.append(("execute", agent_id, Decimal(str(order_notional_usd)), asset))

        def record_position_closure(self, *, agent_id, position_notional_usd, asset=None):
            envelope_calls.append(("close", agent_id, Decimal(str(position_notional_usd)), asset))

    async def _no_bankroll_service():
        return None

    async def _no_hedge(*args, **kwargs):
        return None

    class _RoundTripMonitor:
        def record_entry(self, record):
            return None

        def record_exit(self, *args, **kwargs):
            return None

    monkeypatch.setattr(envelope_mod, "get_kalshi_crypto_15m_risk_envelope", lambda *a, **k: _Envelope())
    monkeypatch.setattr(bankroll_service_v2, "get_bankroll_service", _no_bankroll_service)
    monkeypatch.setattr(offset_hedging, "handle_fill_for_hedging", _no_hedge)
    monkeypatch.setattr(round_trip_monitor, "get_round_trip_monitor", lambda: _RoundTripMonitor())
    return envelope_calls


@pytest.mark.asyncio
async def test_sell_no_opening_long_yes_uses_yes_leg_notional(monkeypatch):
    """Reverse cross-leg form: SELL_NO@40 acquires long YES at 60c."""
    from datetime import datetime, timezone

    envelope_calls = _install_fill_side_effect_stubs(monkeypatch)
    fill = SimpleNamespace(
        fill_id="fill-crossleg-yes-entry",
        order_id="order-crossleg-yes-entry",
        created_time=datetime.now(timezone.utc),
        canonical_position_side="no",
        canonical_position_action="sell",
        canonical_leg_price_cents=40,
        canonical_yes_delta_cc=100,
        yes_price_dollars=Decimal("0.6000"),
        no_price_dollars=Decimal("0.4000"),
        proceeds_dollars=Decimal("-0.6000"),
        quantity_cc=100,
        count_fp=Decimal("1.00"),
        exchange_index=3,
        unmatched=False,
        is_exit=False,
        reduce_only=False,
        entry_or_exit="entry",
        raw_payload={},
        client_order_id="merid-crossleg-yes-entry",
        agent_id="XRP_15M",
    )

    class _Ledger:
        def get_fill_by_id(self, fill_id):
            return fill if fill_id == fill.fill_id else None

    cache = KalshiPositionCache()
    cache._positions.clear()
    cache._applied_fill_ids.clear()
    cache._fills_ledger = _Ledger()
    monkeypatch.setattr(cache, "_upsert_monitor_position", lambda *a, **k: None)
    monkeypatch.setattr(cache, "_save_applied_fill_ids", lambda: None)

    await cache.on_fill(
        market_id="KXXRP15M-30DEC010000-00",
        contracts=1,
        price_cents=40,
        fee_cents=0,
        side="no",
        action="sell",
        is_exit=False,
        client_order_id="merid-crossleg-yes-entry",
        fill_id=fill.fill_id,
        quantity_cc=100,
        canonicalization_state="TRUSTED_LIVE_V1",
        yes_price_cents=60,
        no_price_cents=40,
    )

    execute_calls = [c for c in envelope_calls if c[0] == "execute"]
    release_calls = [c for c in envelope_calls if c[0] == "release"]
    assert execute_calls and release_calls
    assert execute_calls[0][2] == Decimal("0.6")
    assert release_calls[0][2] == Decimal("0.6")

    position = cache._positions["KXXRP15M-30DEC010000-00"]
    assert position.side == "yes"
    assert position.avg_price_cents == 60
    assert position.entry_fill_price_cents == 60
    assert position.entry_price_cost_usd == Decimal("0.6000")


@pytest.mark.asyncio
async def test_crossleg_partial_fill_uses_exact_partial_notional(monkeypatch):
    """Partial cross-leg fills account only the filled fraction, at the held leg."""
    from datetime import datetime, timezone

    envelope_calls = _install_fill_side_effect_stubs(monkeypatch)
    fill = SimpleNamespace(
        fill_id="fill-crossleg-no-partial",
        order_id="order-crossleg-no-partial",
        created_time=datetime.now(timezone.utc),
        canonical_position_side="yes",
        canonical_position_action="sell",
        canonical_leg_price_cents=40,
        canonical_yes_delta_cc=-50,
        yes_price_dollars=Decimal("0.4000"),
        no_price_dollars=Decimal("0.6000"),
        proceeds_dollars=Decimal("-0.3000"),
        quantity_cc=50,
        count_fp=Decimal("0.50"),
        exchange_index=4,
        unmatched=False,
        is_exit=False,
        reduce_only=False,
        entry_or_exit="entry",
        raw_payload={},
        client_order_id="merid-crossleg-no-partial",
        agent_id="XRP_15M",
    )

    class _Ledger:
        def get_fill_by_id(self, fill_id):
            return fill if fill_id == fill.fill_id else None

    cache = KalshiPositionCache()
    cache._positions.clear()
    cache._applied_fill_ids.clear()
    cache._fills_ledger = _Ledger()
    monkeypatch.setattr(cache, "_upsert_monitor_position", lambda *a, **k: None)
    monkeypatch.setattr(cache, "_save_applied_fill_ids", lambda: None)

    await cache.on_fill(
        market_id="KXXRP15M-30DEC010000-00",
        contracts=1,
        price_cents=40,
        fee_cents=0,
        side="yes",
        action="sell",
        is_exit=False,
        client_order_id="merid-crossleg-no-partial",
        fill_id=fill.fill_id,
        quantity_cc=50,
        canonicalization_state="TRUSTED_LIVE_V1",
        yes_price_cents=40,
        no_price_cents=60,
    )

    execute_calls = [c for c in envelope_calls if c[0] == "execute"]
    release_calls = [c for c in envelope_calls if c[0] == "release"]
    assert execute_calls and release_calls
    assert execute_calls[0][2] == Decimal("0.3")
    assert release_calls[0][2] == Decimal("0.3")
    position = cache._positions["KXXRP15M-30DEC010000-00"]
    assert position.quantity_cc == 50
    assert position.entry_price_cost_usd == Decimal("0.3000")


@pytest.mark.asyncio
async def test_crossleg_entry_missing_held_leg_fails_closed(monkeypatch):
    """No complement synthesis: missing held-leg evidence quarantines the fill."""
    from datetime import datetime, timezone

    envelope_calls = _install_fill_side_effect_stubs(monkeypatch)
    fill = SimpleNamespace(
        fill_id="fill-crossleg-missing-no-leg",
        order_id="order-crossleg-missing-no-leg",
        created_time=datetime.now(timezone.utc),
        canonical_position_side="yes",
        canonical_position_action="sell",
        canonical_leg_price_cents=40,
        canonical_yes_delta_cc=-100,
        yes_price_dollars=Decimal("0.4000"),
        no_price_dollars=None,
        proceeds_dollars=None,
        quantity_cc=100,
        count_fp=Decimal("1.00"),
        exchange_index=5,
        unmatched=False,
        is_exit=False,
        reduce_only=False,
        entry_or_exit="entry",
        raw_payload={},
        client_order_id="merid-crossleg-missing-no-leg",
        agent_id="XRP_15M",
    )

    class _Ledger:
        def get_fill_by_id(self, fill_id):
            return fill if fill_id == fill.fill_id else None

    cache = KalshiPositionCache()
    cache._positions.clear()
    cache._applied_fill_ids.clear()
    cache._reconciliation_halted.clear()
    cache._fills_ledger = _Ledger()
    monkeypatch.setattr(cache, "_upsert_monitor_position", lambda *a, **k: None)
    monkeypatch.setattr(cache, "_save_applied_fill_ids", lambda: None)

    await cache.on_fill(
        market_id="KXXRP15M-30DEC010000-00",
        contracts=1,
        price_cents=40,
        fee_cents=0,
        side="yes",

        action="sell",
        is_exit=False,
        client_order_id="merid-crossleg-missing-no-leg",
        fill_id=fill.fill_id,
        quantity_cc=100,
        canonicalization_state="TRUSTED_LIVE_V1",
        yes_price_cents=40,
        no_price_cents=None,
    )

    assert not envelope_calls
    assert "KXXRP15M-30DEC010000-00" not in cache._positions
    assert cache._reconciliation_halted.get("KXXRP15M-30DEC010000-00") is True
    assert fill.fill_id not in cache._applied_fill_ids


@pytest.mark.asyncio
async def test_crossleg_exit_releases_entry_basis_not_exit_leg(monkeypatch):
    """BUY_NO@40 closing long YES executes at YES@60 in position space.

    Window exposure was reserved at the entry acquisition cost (50c), so the
    close must release that basis rather than either the NO execution leg (40c)
    or the YES exit proceeds (60c).
    """
    from datetime import datetime, timezone

    envelope_calls = _install_fill_side_effect_stubs(monkeypatch)
    market_id = "KXXRP15M-30DEC010000-00"
    fill = SimpleNamespace(
        fill_id="fill-crossleg-yes-exit",
        order_id="order-crossleg-yes-exit",
        created_time=datetime.now(timezone.utc),
        canonical_position_side="no",
        canonical_position_action="buy",
        canonical_leg_price_cents=40,
        canonical_yes_delta_cc=-100,
        yes_price_dollars=Decimal("0.6000"),
        no_price_dollars=Decimal("0.4000"),
        proceeds_dollars=Decimal("0.6000"),
        quantity_cc=100,
        count_fp=Decimal("1.00"),
        exchange_index=6,
        unmatched=False,
        is_exit=True,
        reduce_only=True,
        entry_or_exit="exit",
        raw_payload={},
        client_order_id="merid-crossleg-yes-exit",
        agent_id="XRP_15M",
    )

    class _Ledger:
        def get_fill_by_id(self, fill_id):
            return fill if fill_id == fill.fill_id else None

    cache = KalshiPositionCache()
    cache._positions.clear()
    cache._applied_fill_ids.clear()
    cache._fills_ledger = _Ledger()
    cache._positions[market_id] = CachedPosition(
        market_id=market_id,
        agent_id="XRP_15M",
        contracts=1,
        quantity_cc=100,
        side="yes",
        thesis_side="yes",
        outcome_side="yes",
        avg_price_cents=50,
        entry_fill_price_cents=50,
        all_in_entry_basis_cents=50,
        entry_cash_proceeds_usd=Decimal("-0.5000"),
        entry_price_cost_usd=Decimal("0.5000"),
        realized_pnl_usd=Decimal("0"),
        unrealized_pnl_usd=Decimal("0"),
    )
    monkeypatch.setattr(cache, "_upsert_monitor_position", lambda *a, **k: None)
    monkeypatch.setattr(cache, "_save_applied_fill_ids", lambda: None)

    await cache.on_fill(
        market_id=market_id,
        contracts=1,
        price_cents=40,
        fee_cents=0,
        side="no",
        action="buy",
        is_exit=True,
        client_order_id="merid-crossleg-yes-exit",
        fill_id=fill.fill_id,
        quantity_cc=100,
        canonicalization_state="TRUSTED_LIVE_V1",
        yes_price_cents=60,
        no_price_cents=40,
    )

    close_calls = [c for c in envelope_calls if c[0] == "close"]
    assert close_calls, "exit fill must release window exposure"
    assert close_calls[0][2] == Decimal("0.5")
