"""Fractional contract, centi-contract canonical, and replay-safety tests.

These verify the 2026-08-09 V2 fixed-point migration:
- `KalshiFill` preserves fractional sizes as `count_fp` (Decimal) and `quantity_cc` (int).
- `fills_ledger.compute_position_from_fills` and `position_cache.on_fill` use `quantity_cc`.
- Replay of the same `fill_id` is idempotent.
- HTTP-poller replay of an exit fill cannot re-open a closed position.
"""

import pytest
from datetime import datetime, timezone
from decimal import Decimal

from merid.event_venues.kalshi.fills_ledger import KalshiFillsLedger, OrderIntent
from merid.event_venues.kalshi.position_cache import KalshiPositionCache
from merid.event_venues.kalshi.port_ledger_adapter import (
    port_fill_to_ledger_dict,
    port_position_to_ledger_dict,
)


@pytest.fixture
def ledger():
    return KalshiFillsLedger()


@pytest.fixture
def cache():
    c = KalshiPositionCache()
    c._positions = {}
    c._applied_fill_ids.clear()
    c._reconciliation_halted.clear()
    return c


def _record_intent(ledger, side, action, client_order_id, entry_or_exit="entry"):
    intent = OrderIntent(
        intent_id=client_order_id,
        client_order_id=client_order_id,
        ticker="KXETH15M-TEST",
        side=side,
        action=action,
        count=1,
        price_cents=50,
        entry_or_exit=entry_or_exit,
    )
    ledger.record_intent(intent)


def _make_fill_dict(
    fill_id,
    client_order_id,
    side,
    action,
    count,
    yes_price_dollars="0.5000",
    no_price_dollars="0.5000",
    market_ticker="KXETH15M-TEST",
):
    return {
        "fill_id": fill_id,
        "market_ticker": market_ticker,
        "client_order_id": client_order_id,
        "outcome_side": side,
        "side": side,
        "action": action,
        "yes_price_dollars": yes_price_dollars,
        "no_price_dollars": no_price_dollars,
        "count_fp": str(count),
        "fee_cost": "0",
        "created_time": datetime.now(timezone.utc).isoformat(),
    }


class TestFractionalFillParsing:
    """`_parse_fill` must preserve fractional `count_fp` and derive `quantity_cc`."""

    @pytest.mark.asyncio
    async def test_parse_buy_yes_half_contract(self, ledger):
        _record_intent(ledger, "BUY_YES", "buy", "coid-half")
        raw = _make_fill_dict(
            "fill-half",
            "coid-half",
            "yes",
            "buy",
            "0.49",
            yes_price_dollars="0.2000",
            no_price_dollars="0.8000",
        )
        fill = ledger._parse_fill(raw, "http_poller")
        assert fill.count_fp == Decimal("0.49")
        assert fill.quantity_cc == 49
        assert fill.price_cents == 20

    @pytest.mark.asyncio
    async def test_parse_buy_no_one_and_a_half_contracts(self, ledger):
        _record_intent(ledger, "BUY_NO", "buy", "coid-one-half")
        raw = _make_fill_dict(
            "fill-one-half",
            "coid-one-half",
            "no",
            "sell",
            "1.55",
            yes_price_dollars="0.3500",
            no_price_dollars="0.6500",
        )
        fill = ledger._parse_fill(raw, "http_poller")
        assert fill.count_fp == Decimal("1.55")
        assert fill.quantity_cc == 155
        assert fill.price_cents == 65


class TestFractionalPositionMath:
    """Ledger and cache exposure math must use `quantity_cc`, not display contracts."""

    @pytest.mark.asyncio
    async def test_compute_position_from_fills_fractional(self, ledger):
        _record_intent(ledger, "BUY_NO", "buy", "coid-frac-entry")
        raw_entry = _make_fill_dict(
            "fill-frac-entry",
            "coid-frac-entry",
            "no",
            "buy",
            "0.49",
            yes_price_dollars="0.4000",
            no_price_dollars="0.6000",
        )
        fill = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill.fill_id] = fill
        ledger._index_fill(fill)

        pos = ledger.compute_position_from_fills("KXETH15M-TEST")
        assert pos is not None
        assert pos["side"] == "no"
        assert pos["quantity_cc"] == 49
        assert pos["contracts"] == Decimal("0.49")

    @pytest.mark.asyncio
    async def test_position_cache_on_fill_fractional(self, cache):
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=0,
            quantity_cc=49,
            price_cents=60,
            fee_cents=0,
            side="no",
            action="buy",
            fill_id="fill-frac",
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        pos = cache.get_position("KXETH15M-TEST")
        assert pos is not None
        assert pos.quantity_cc == 49
        assert pos.contracts == Decimal("0.49")
        assert pos._yes_exposure() == -49

    @pytest.mark.asyncio
    async def test_position_cache_fractional_exit_pnl(self, ledger, cache):
        cache._fills_ledger = ledger
        raw_entry = _make_fill_dict(
            "fill-frac-entry", "coid-frac-entry", "no", "buy", "0.49",
            yes_price_dollars="0.4000", no_price_dollars="0.6000",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)
        raw_exit = _make_fill_dict(
            "fill-frac-exit", "coid-frac-exit", "no", "sell", "0.49",
            yes_price_dollars="0.4500", no_price_dollars="0.5500",
        )
        fill_exit = ledger._parse_fill(raw_exit, "http_poller")
        ledger._fills[fill_exit.fill_id] = fill_exit
        ledger._index_fill(fill_exit)

        # Entry 0.49 contract long NO @ 60c
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=0,
            quantity_cc=49,
            price_cents=60,
            fee_cents=0,
            side="no",
            action="buy",
            fill_id="fill-frac-entry",
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        pos = cache.get_position("KXETH15M-TEST")
        assert pos is not None
        # Exit via SELL_NO (same as BUY_YES economically) @ 55c
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=0,
            quantity_cc=49,
            price_cents=55,
            fee_cents=0,
            side="no",
            action="sell",
            fill_id="fill-frac-exit",
            is_exit=True,
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        # The cache deletes the closed position, but the object reference still holds the PnL.
        assert pos.quantity_cc == 0
        # PnL for long NO: (exit - entry) in own-side cents = (55 - 60) * 0.49 = -2.45 cents = -0.0245 USD
        assert pos.realized_pnl_usd == Decimal("-0.0245")


class TestFillReplaySafety:
    """Replayed fills must be idempotent and exits must not become entries."""

    @pytest.mark.asyncio
    async def test_duplicate_fill_id_is_idempotent(self, cache):
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=1,
            quantity_cc=100,
            price_cents=50,
            fee_cents=0,
            side="yes",
            action="buy",
            fill_id="fill-dup",
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        # Same fill_id replayed
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=1,
            quantity_cc=100,
            price_cents=50,
            fee_cents=0,
            side="yes",
            action="buy",
            fill_id="fill-dup",
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        pos = cache.get_position("KXETH15M-TEST")
        assert pos.quantity_cc == 100

    @pytest.mark.asyncio
    async def test_http_poller_replay_of_exit_does_not_reopen(self, ledger, cache):
        cache._fills_ledger = ledger
        raw_entry = _make_fill_dict(
            "fill-entry", "coid-replay-entry", "yes", "buy", "1",
            yes_price_dollars="0.5000", no_price_dollars="0.5000",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)
        raw_exit = _make_fill_dict(
            "fill-exit", "coid-replay-exit", "yes", "sell", "1",
            yes_price_dollars="0.6000", no_price_dollars="0.4000",
        )
        fill_exit = ledger._parse_fill(raw_exit, "http_poller")
        ledger._fills[fill_exit.fill_id] = fill_exit
        ledger._index_fill(fill_exit)

        # Entry
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=1,
            quantity_cc=100,
            price_cents=50,
            fee_cents=0,
            side="yes",
            action="buy",
            fill_id="fill-entry",
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        # Exit
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=1,
            quantity_cc=100,
            price_cents=60,
            fee_cents=0,
            side="yes",
            action="sell",
            fill_id="fill-exit",
            is_exit=True,
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        # Replay same exit via HTTP poller
        await cache.on_fill(
            market_id="KXETH15M-TEST",
            contracts=1,
            quantity_cc=100,
            price_cents=60,
            fee_cents=0,
            side="yes",
            action="sell",
            fill_id="fill-exit",
            is_exit=True,
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        pos = cache.get_position("KXETH15M-TEST")
        assert pos is None or pos.quantity_cc == 0


class TestPortLedgerAdapterFractional:
    """Port DTOs must expose `quantity_cc` for fractional sizes."""

    def test_port_position_fractional_size(self):
        from merid.event_venues.kalshi.venue_client_port import Position

        pos = Position(
            ticker="KXETH15M-TEST",
            outcome="yes",
            size=Decimal("1.55"),
            average_entry_price_cents=48,
        )
        result = port_position_to_ledger_dict(pos)
        assert result["quantity_cc"] == 155
        assert result["contracts"] == 1  # display floor

    def test_port_fill_fractional_size(self):
        from merid.event_venues.kalshi.port import Fill

        fill = Fill(
            fill_id="fill-frac",
            order_id="order-frac",
            ticker="KXETH15M-TEST",
            side="buy",
            outcome="yes",
            size=Decimal("0.49"),
            price_cents=20,
            fee_usd=Decimal("0"),
            timestamp=datetime.now(timezone.utc),
        )
        result = port_fill_to_ledger_dict(fill)
        assert result["quantity_cc"] == 49
        assert result["count_fp"] == "0.49"


class TestFillFeeAudit:
    """Per-fill fee audit record captures gross, fee, and net economics."""

    @pytest.mark.asyncio
    async def test_fill_fee_audit_computes_net_price(self, ledger, caplog):
        from merid.event_venues.kalshi.fills_ledger import KalshiFill

        fill = KalshiFill(
            fill_id="fill-fee-audit-01",
            order_id="order-fee-audit-01",
            client_order_id="coid-fee-audit-01",
            market_ticker="KXETH15M-TEST",
            market_id="KXETH15M-TEST",
            canonical_position_side="yes",
            canonical_position_action="buy",
            side="yes",
            action="buy",
            count_fp=Decimal("2"),
            quantity_cc=200,
            yes_price_dollars=Decimal("0.5500"),
            no_price_dollars=Decimal("0.4500"),
            fee_cost=Decimal("0.14"),  # 2 contracts * 7c taker fee
            canonicalization_state="TRUSTED_LIVE_V1",
        )

        ledger._fills[fill.fill_id] = fill
        ledger._index_fill(fill)
        ledger._emit_fill_fee_audit(fill)

        assert fill.fee_cost_cents == 14
        assert fill.fee_per_contract_cents == Decimal("7")
        assert fill.net_price_cents == Decimal("62")

        # The structured audit record should be in the log extra dict.
        audit_records = [
            r for r in caplog.records
            if "[FILL-FEE-AUDIT]" in r.getMessage()
        ]
        assert len(audit_records) == 1
        audit = audit_records[0].fill_fee_audit
        assert audit["fill_id"] == fill.fill_id
        assert audit["gross_price_cents"] == 55
        assert audit["fee_cost_cents"] == 14
        assert audit["fee_per_contract_cents"] == 7.0
        assert audit["net_price_cents"] == 62.0
        assert audit["order_id"] == "order-fee-audit-01"
        assert audit["client_order_id"] == "coid-fee-audit-01"


class TestXRPReplayEndToEnd:
    """End-to-end XRP replay: BUY_NO at 41c, SELL_NO at 5c, verify PnL and flat ledger."""

    @pytest.mark.asyncio
    async def test_xrp_sell_no_exit_canonicalizes_and_pnl(self, ledger, cache):
        # Link cache to the ledger so the live fill path uses canonical records.
        cache._fills_ledger = ledger

        # Entry intent: long NO 1 contract @ 41c (yes=59, no=41).
        entry_intent = OrderIntent(
            intent_id="coid-xrp-entry",
            client_order_id="coid-xrp-entry",
            ticker="KXXRP15M-TEST",
            side="BUY_NO",
            action="buy",
            count=1,
            price_cents=41,
            entry_or_exit="entry",
        )
        ledger.record_intent(entry_intent)

        raw_entry = _make_fill_dict(
            "xrp-entry-1",
            "coid-xrp-entry",
            "no",
            "buy",
            "1",
            yes_price_dollars="0.5900",
            no_price_dollars="0.4100",
            market_ticker="KXXRP15M-TEST",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)

        # Cache should open a long NO position with entry price in NO space.
        await cache.on_fill(
            market_id="KXXRP15M-TEST",
            contracts=1,
            quantity_cc=100,
            price_cents=fill_entry.price_cents,
            fee_cents=0,
            side="no",
            action="buy",
            fill_id=fill_entry.fill_id,
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        pos = cache.get_position("KXXRP15M-TEST")
        assert pos is not None
        assert pos.side == "no"
        assert pos.avg_price_cents == 41
        assert pos.quantity_cc == 100

        # Exit intent: SELL_NO 1 contract @ 5c (yes=95, no=5) to close the long NO.
        exit_intent = OrderIntent(
            intent_id="coid-xrp-exit",
            client_order_id="coid-xrp-exit",
            ticker="KXXRP15M-TEST",
            side="SELL_NO",
            action="sell",
            count=1,
            price_cents=5,
            entry_or_exit="exit",
            reduce_only=True,
        )
        ledger.record_intent(exit_intent)

        raw_exit = _make_fill_dict(
            "xrp-exit-1",
            "coid-xrp-exit",
            "no",
            "sell",
            "1",
            yes_price_dollars="0.9500",
            no_price_dollars="0.0500",
            market_ticker="KXXRP15M-TEST",
        )
        fill_exit = ledger._parse_fill(raw_exit, "http_poller")
        ledger._fills[fill_exit.fill_id] = fill_exit
        ledger._index_fill(fill_exit)

        await cache.on_fill(
            market_id="KXXRP15M-TEST",
            contracts=1,
            quantity_cc=100,
            price_cents=fill_exit.price_cents,
            fee_cents=0,
            side="no",
            action="sell",
            fill_id=fill_exit.fill_id,
            is_exit=True,
            canonicalization_state="TRUSTED_LIVE_V1",
        )

        # Position should be fully closed; realized PnL is the NO-side loss.
        assert pos.quantity_cc == 0
        assert pos.realized_pnl_usd == Decimal("-0.36")

        # Ledger-derived position must be flat after the exit.
        ledger_pos = ledger.compute_position_from_fills("KXXRP15M-TEST")
        assert ledger_pos is None


class TestPartialExitCostBasis:
    """Regression: realized PnL must release proportional entry cost basis.

    2026-09-28 fix: CachedPosition was constructed without
    ``entry_cash_proceeds_usd``, so exits booked only the gross exit-leg
    proceeds (NO@41 -> NO@5 reported +0.05 instead of -0.36).  The replay
    path additionally dragged ``avg_price_cents`` toward the exit price on
    partial closes, corrupting the residual basis.
    """

    @pytest.mark.asyncio
    async def test_partial_exit_releases_proportional_basis(self, ledger, cache):
        cache._fills_ledger = ledger

        entry_intent = OrderIntent(
            intent_id="coid-pe-entry",
            client_order_id="coid-pe-entry",
            ticker="KXETH15M-TEST",
            side="BUY_NO",
            action="buy",
            count=2,
            price_cents=41,
            entry_or_exit="entry",
        )
        ledger.record_intent(entry_intent)

        raw_entry = _make_fill_dict(
            "pe-entry-1", "coid-pe-entry", "no", "buy", "2",
            yes_price_dollars="0.5900", no_price_dollars="0.4100",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)

        await cache.on_fill(
            market_id="KXETH15M-TEST", contracts=2, quantity_cc=200,
            price_cents=fill_entry.price_cents, fee_cents=0,
            side="no", action="buy", fill_id=fill_entry.fill_id,
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        pos = cache.get_position("KXETH15M-TEST")
        assert pos.quantity_cc == 200
        # 2 contracts x NO@41 = -0.82 signed entry cash.
        assert pos.entry_cash_proceeds_usd == Decimal("-0.82")

        exit_intent = OrderIntent(
            intent_id="coid-pe-exit",
            client_order_id="coid-pe-exit",
            ticker="KXETH15M-TEST",
            side="SELL_NO",
            action="sell",
            count=1,
            price_cents=5,
            entry_or_exit="exit",
            reduce_only=True,
        )
        ledger.record_intent(exit_intent)

        raw_exit = _make_fill_dict(
            "pe-exit-1", "coid-pe-exit", "no", "sell", "1",
            yes_price_dollars="0.9500", no_price_dollars="0.0500",
        )
        fill_exit = ledger._parse_fill(raw_exit, "http_poller")
        ledger._fills[fill_exit.fill_id] = fill_exit
        ledger._index_fill(fill_exit)

        await cache.on_fill(
            market_id="KXETH15M-TEST", contracts=1, quantity_cc=100,
            price_cents=fill_exit.price_cents, fee_cents=0,
            side="no", action="sell", fill_id=fill_exit.fill_id,
            is_exit=True, canonicalization_state="TRUSTED_LIVE_V1",
        )

        # Half the position closed: realized = exit proceeds 0.05 - released
        # basis 0.41 = -0.36.  Residual keeps the original NO@41 basis.
        assert pos.quantity_cc == 100
        assert pos.realized_pnl_usd == Decimal("-0.36")
        assert pos.avg_price_cents == 41
        assert pos.entry_cash_proceeds_usd == Decimal("-0.41")

    @pytest.mark.asyncio
    async def test_recompute_preserves_basis_and_realized(self, ledger, cache):
        """Ledger replay must carry signed cash basis + accrued realized PnL."""
        cache._fills_ledger = ledger

        entry_intent = OrderIntent(
            intent_id="coid-rc-entry",
            client_order_id="coid-rc-entry",
            ticker="KXETH15M-TEST",
            side="BUY_NO",
            action="buy",
            count=2,
            price_cents=41,
            entry_or_exit="entry",
        )
        ledger.record_intent(entry_intent)
        raw_entry = _make_fill_dict(
            "rc-entry-1", "coid-rc-entry", "no", "buy", "2",
            yes_price_dollars="0.5900", no_price_dollars="0.4100",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)

        exit_intent = OrderIntent(
            intent_id="coid-rc-exit",
            client_order_id="coid-rc-exit",
            ticker="KXETH15M-TEST",
            side="SELL_NO",
            action="sell",
            count=1,
            price_cents=5,
            entry_or_exit="exit",
            reduce_only=True,
        )
        ledger.record_intent(exit_intent)
        raw_exit = _make_fill_dict(
            "rc-exit-1", "coid-rc-exit", "no", "sell", "1",
            yes_price_dollars="0.9500", no_price_dollars="0.0500",
        )
        fill_exit = ledger._parse_fill(raw_exit, "http_poller")
        ledger._fills[fill_exit.fill_id] = fill_exit
        ledger._index_fill(fill_exit)

        reconstructed = await cache.recompute_position_from_ledger(
            "KXETH15M-TEST", None,
        )
        assert reconstructed is not None
        assert reconstructed.quantity_cc == 100
        assert reconstructed.side == "no"
        # The partial exit must NOT drag the basis toward its 5c print.
        assert reconstructed.avg_price_cents == 41
        assert reconstructed.realized_pnl_usd == Decimal("-0.36")
        assert reconstructed.entry_cash_proceeds_usd == Decimal("-0.41")


class TestExactFractionalEntryCostBasis:
    """Fractional fills must retain exact dollar cost through partial exits."""

    @pytest.mark.asyncio
    async def test_fractional_partial_exit_preserves_exact_residual_cost(self, ledger, cache):
        cache._fills_ledger = ledger

        entry_intent = OrderIntent(
            intent_id="coid-exact-entry",
            client_order_id="coid-exact-entry",
            ticker="KXBTC15M-EXACT",
            side="BUY_NO",
            action="buy",
            count=1.5,
            price_cents=41,
            entry_or_exit="entry",
        )
        ledger.record_intent(entry_intent)
        raw_entry = _make_fill_dict(
            "exact-entry-1", "coid-exact-entry", "no", "buy", "1.50",
            yes_price_dollars="0.5877", no_price_dollars="0.4123",
            market_ticker="KXBTC15M-EXACT",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)

        await cache.on_fill(
            market_id="KXBTC15M-EXACT", contracts=1.5, quantity_cc=150,
            price_cents=fill_entry.price_cents, fee_cents=0,
            side="no", action="buy", fill_id=fill_entry.fill_id,
            canonicalization_state="TRUSTED_LIVE_V1",
        )
        pos = cache.get_position("KXBTC15M-EXACT")
        assert pos.quantity_cc == 150
        assert pos.contracts == Decimal("1.5")
        assert pos.entry_price_cost_usd == Decimal("0.61845")

        exit_intent = OrderIntent(
            intent_id="coid-exact-exit",
            client_order_id="coid-exact-exit",
            ticker="KXBTC15M-EXACT",
            side="SELL_NO",
            action="sell",
            count=0.5,
            price_cents=50,
            entry_or_exit="exit",
            reduce_only=True,
        )
        ledger.record_intent(exit_intent)
        raw_exit = _make_fill_dict(
            "exact-exit-1", "coid-exact-exit", "no", "sell", "0.50",
            yes_price_dollars="0.5000", no_price_dollars="0.5000",
            market_ticker="KXBTC15M-EXACT",
        )
        fill_exit = ledger._parse_fill(raw_exit, "http_poller")
        ledger._fills[fill_exit.fill_id] = fill_exit
        ledger._index_fill(fill_exit)

        await cache.on_fill(
            market_id="KXBTC15M-EXACT", contracts=0.5, quantity_cc=50,
            price_cents=fill_exit.price_cents, fee_cents=0,
            side="no", action="sell", fill_id=fill_exit.fill_id,
            is_exit=True, canonicalization_state="TRUSTED_LIVE_V1",
        )

        assert pos.quantity_cc == 100
        assert pos.contracts == Decimal("1")
        # One third of the inventory closed; the remaining exact gross basis
        # is one contract at the exact fractional fill price.
        assert pos.entry_price_cost_usd == Decimal("0.41230")

    @pytest.mark.asyncio
    async def test_sign_based_partial_close_shrinks_slot_when_exit_hint_missing(self, ledger, cache):
        """Observed quantity reduction, not the optional is_exit hint, shrinks exposure."""
        from merid.risk.global_slot_allocator import (
            AllocationRequest,
            get_global_slot_allocator,
            reset_global_slot_allocator,
        )

        reset_global_slot_allocator()
        allocator = get_global_slot_allocator()
        ticker = "KXBTC15M-HINTLESSCLOSE"
        allocated, reason, slot_id = allocator.request_allocation(
            AllocationRequest(
                agent_id="BTC_15M",
                asset="BTC",
                ticker=ticker,
                entry_price_cents=41,
                edge_pct=2.0,
                spread_cents=1,
                count=1.5,
            )
        )
        assert allocated, reason
        assert slot_id is not None
        cache._fills_ledger = ledger

        entry_intent = OrderIntent(
            intent_id="coid-hintless-entry",
            client_order_id="coid-hintless-entry",
            ticker=ticker,
            side="BUY_NO",
            action="buy",
            count=1.5,
            price_cents=41,
            entry_or_exit="entry",
        )
        ledger.record_intent(entry_intent)
        raw_entry = _make_fill_dict(
            "hintless-entry-1", "coid-hintless-entry", "no", "buy", "1.50",
            yes_price_dollars="0.5877", no_price_dollars="0.4123",
            market_ticker=ticker,
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)
        await cache.on_fill(
            market_id=ticker, contracts=1.5, quantity_cc=150,
            price_cents=fill_entry.price_cents, fee_cents=0,
            side="no", action="buy", fill_id=fill_entry.fill_id,
            canonicalization_state="TRUSTED_LIVE_V1",
        )

        exit_intent = OrderIntent(
            intent_id="coid-hintless-exit",
            client_order_id="coid-hintless-exit",
            ticker=ticker,
            side="SELL_NO",
            action="sell",
            count=0.5,
            price_cents=50,
            entry_or_exit="exit",
            reduce_only=True,
        )
        ledger.record_intent(exit_intent)
        raw_exit = _make_fill_dict(
            "hintless-exit-1", "coid-hintless-exit", "no", "sell", "0.50",
            yes_price_dollars="0.5000", no_price_dollars="0.5000",
            market_ticker=ticker,
        )
        fill_exit = ledger._parse_fill(raw_exit, "http_poller")
        ledger._fills[fill_exit.fill_id] = fill_exit
        ledger._index_fill(fill_exit)

        # Deliberately omit is_exit.  The signed YES delta still proves this
        # is a partial close; the allocator must follow that truth rather than
        # trusting provenance metadata that can be absent in replay/poller paths.
        await cache.on_fill(
            market_id=ticker, contracts=0.5, quantity_cc=50,
            price_cents=fill_exit.price_cents, fee_cents=0,
            side="no", action="sell", fill_id=fill_exit.fill_id,
            canonicalization_state="TRUSTED_LIVE_V1",
        )

        position = cache.get_position(ticker)
        assert position is not None
        assert position.quantity_cc == 100
        slot = allocator._slots.get(slot_id)
        assert slot is not None
        assert slot.count == 1.0
        assert slot.cost_basis_usd == pytest.approx(0.4123)
        assert allocator.get_total_exposure() == pytest.approx(0.4123)
        reset_global_slot_allocator()

    @pytest.mark.asyncio
    async def test_recompute_preserves_fractional_contracts_and_exact_cost(self, ledger, cache):
        cache._fills_ledger = ledger

        entry_intent = OrderIntent(
            intent_id="coid-replay-exact-entry",
            client_order_id="coid-replay-exact-entry",
            ticker="KXBTC15M-REPLAYEXACT",
            side="BUY_NO",
            action="buy",
            count=1.5,
            price_cents=41,
            entry_or_exit="entry",
        )
        ledger.record_intent(entry_intent)
        raw_entry = _make_fill_dict(
            "replay-exact-entry-1", "coid-replay-exact-entry", "no", "buy", "1.50",
            yes_price_dollars="0.5877", no_price_dollars="0.4123",
            market_ticker="KXBTC15M-REPLAYEXACT",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)

        reconstructed = await cache.recompute_position_from_ledger(
            "KXBTC15M-REPLAYEXACT", None,
        )
        assert reconstructed is not None
        assert reconstructed.quantity_cc == 150
        assert reconstructed.contracts == Decimal("1.5")
        assert reconstructed.entry_price_cost_usd == Decimal("0.61845")
        assert reconstructed.notional_usd == Decimal("0.61845")


class TestCrossLegReplayCashFallback:
    """Ledger replay fallback must use position-effect cash for cross-leg entries."""

    @pytest.mark.asyncio
    async def test_recompute_sell_yes_entry_fallback_is_no_acquisition_cost(self, ledger, cache):
        cache._fills_ledger = ledger
        entry_intent = OrderIntent(
            intent_id="coid-cross-entry",
            client_order_id="coid-cross-entry",
            ticker="KXETH15M-TEST",
            side="SELL_YES",
            action="sell",
            count=1,
            price_cents=59,
            entry_or_exit="entry",
        )
        ledger.record_intent(entry_intent)
        raw_entry = _make_fill_dict(
            "cross-entry-1", "coid-cross-entry", "yes", "sell", "1",
            yes_price_dollars="0.5900", no_price_dollars="0.4100",
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        # Exercise the cache's fallback path while preserving the parsed
        # canonical direction and exact leg prices.  The authoritative venue
        # proceeds for this pair-mint would be -0.41; a missing value must not
        # become +0.41 merely because the raw execution action is sell.
        fill_entry.proceeds_dollars = None
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)

        reconstructed = await cache.recompute_position_from_ledger(
            "KXETH15M-TEST", None,
        )

        assert reconstructed is not None
        assert reconstructed.side == "no"
        assert reconstructed.quantity_cc == 100
        assert reconstructed.entry_cash_proceeds_usd == Decimal("-0.41")


class TestWindowExposureCostBasis:
    """Window exposure release is acquisition-cost accounting, not exit proceeds."""

    @pytest.mark.asyncio
    async def test_partial_exit_releases_prorated_exact_entry_cost_not_exit_price(self, ledger, cache, monkeypatch):
        from merid.event_venues.kalshi.position_cache import CachedPosition
        import merid.risk.profiles.kalshi_crypto_15m_risk_envelope as envelope_mod

        calls = []

        class FakeEnvelope:
            def record_position_closure(self, agent_id, position_notional_usd, asset=None):
                calls.append((agent_id, Decimal(str(position_notional_usd)), asset))

        fake = FakeEnvelope()
        monkeypatch.setattr(
            envelope_mod,
            "get_kalshi_crypto_15m_risk_envelope",
            lambda: fake,
        )

        ticker = "KXBTC15M-WINDOW-COST"
        cache._fills_ledger = ledger
        _record_intent(ledger, "BUY_NO", "buy", "coid-window-cost-entry")
        raw_entry = _make_fill_dict(
            "window-cost-entry-1", "coid-window-cost-entry", "no", "buy", "1.50",
            yes_price_dollars="0.5877", no_price_dollars="0.4123",
            market_ticker=ticker,
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)
        # The entry is already inside the manually seeded cache position; the
        # pending exit is the only genuinely new delta in this regression.
        cache._applied_fill_ids[fill_entry.fill_id] = datetime.now(timezone.utc).timestamp()

        cache._positions[ticker] = CachedPosition(
            market_id=ticker,
            agent_id="BTC_15M",
            thesis_side="no",
            side="no",
            contracts=Decimal("1.50"),
            quantity_cc=150,
            avg_price_cents=41,
            entry_price_cost_usd=Decimal("0.61845"),
            entry_cash_proceeds_usd=Decimal("-0.61845"),
            realized_pnl_usd=Decimal("0"),
            unrealized_pnl_usd=Decimal("0"),
        )

        # A 0.50ct profitable exit at 70c has exit notional $0.35, but the
        # exposure being released is one third of the exact $0.61845 entry-cost
        # basis: $0.20615.  Using sale proceeds would over-release capacity.
        await cache.on_fill(
            market_id=ticker,
            contracts=0.50,
            quantity_cc=50,
            price_cents=70,
            fee_cents=0,
            side="no",
            action="sell",
            is_exit=True,
            fill_id="window-cost-exit-1",
            canonicalization_state="TRUSTED_LIVE_V1",
        )

        assert calls
        assert calls[0][0] == "BTC_15M"
        assert calls[0][1] == Decimal("0.20615")
        assert calls[0][2] == "BTC"

    @pytest.mark.asyncio
    async def test_entry_window_exposure_uses_exact_fractional_price_not_integer_fallback(self, ledger, cache, monkeypatch):
        import merid.risk.profiles.kalshi_crypto_15m_risk_envelope as envelope_mod

        calls = []

        class FakeEnvelope:
            def release_resting_order_exposure(self, agent_id, order_notional_usd):
                pass

            def record_order_execution(self, agent_id, order_notional_usd, asset=None):
                calls.append((agent_id, Decimal(str(order_notional_usd)), asset))

        monkeypatch.setattr(
            envelope_mod,
            "get_kalshi_crypto_15m_risk_envelope",
            lambda: FakeEnvelope(),
        )
        cache._fills_ledger = ledger
        ticker = "KXBTC15M-WINDOW-ENTRY-EXACT"
        _record_intent(ledger, "BUY_NO", "buy", "coid-window-entry-exact")
        raw_entry = _make_fill_dict(
            "window-entry-exact-1", "coid-window-entry-exact", "no", "buy", "1.50",
            yes_price_dollars="0.5877", no_price_dollars="0.4123",
            market_ticker=ticker,
        )
        fill_entry = ledger._parse_fill(raw_entry, "http_poller")
        ledger._fills[fill_entry.fill_id] = fill_entry
        ledger._index_fill(fill_entry)

        await cache.on_fill(
            market_id=ticker,
            contracts=1.50,
            quantity_cc=150,
            price_cents=fill_entry.price_cents,
            fee_cents=0,
            side="no",
            action="buy",
            is_exit=False,
            fill_id=fill_entry.fill_id,
            canonicalization_state="TRUSTED_LIVE_V1",
        )

        assert calls
        assert calls[0][0] == "BTC_15M"
        assert calls[0][1] == Decimal("0.61845")
        assert calls[0][2] == "BTC"
