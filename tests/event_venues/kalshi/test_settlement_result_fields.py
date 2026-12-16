"""Tests for settlement market_outcome vs position_result labeling.

Regression for the misleading `outcome=WIN realized=loss` log that conflated
the contract's resolution with the held position's result.

2026-11 update: ``_settlement_result_fields`` returns a 7-tuple and sources
``held_side`` from ``ledger_residual_yes_cc`` — the local signed-YES
centi-contract residual reconstructed at ``settlement_time`` — not from the
exchange count fields (which are preserved observations that may carry gross
lifetime quantities on closed lifecycles, e.g. KXXRP15M-26OCT171530-30).
"""
from decimal import Decimal
from types import SimpleNamespace

from merid.event_venues.kalshi.settlement_poller import _settlement_result_fields


def _s(price_cents, ledger_residual_yes_cc=None, yes_count=0, no_count=0,
       pnl=None, settlement_time="2026-01-01T00:00:00+00:00",
       yes_count_fp=None, no_count_fp=None):
    return SimpleNamespace(
        settlement_price_cents=price_cents,
        yes_count=yes_count,
        no_count=no_count,
        yes_count_fp=yes_count_fp,
        no_count_fp=no_count_fp,
        ledger_residual_yes_cc=ledger_residual_yes_cc,
        settlement_time=settlement_time,
        realized_pnl_cents=pnl,
    )


def _fields(settlement):
    mo, hs, pr, rz, recon, exch, obs = _settlement_result_fields(settlement)
    assert obs["reconciliation_status"] == recon
    return mo, hs, pr, rz, recon, exch


def test_held_yes_market_yes_is_win():
    # 100 YES contracts held at settlement (10000 centi-contracts), exchange
    # agrees on side and quantity.
    assert _fields(_s(100, ledger_residual_yes_cc=10000, yes_count=100)) == (
        "yes", "yes", "WIN", "unknown", "matched_exposure", "yes",
    )


def test_held_yes_market_no_is_loss():
    assert _fields(_s(0, ledger_residual_yes_cc=10000, yes_count=100, pnl=-45)) == (
        "no", "yes", "LOSS", "loss", "matched_exposure", "yes",
    )


def test_held_no_market_no_is_win():
    # Negative signed-YES residual = NO contracts held.
    assert _fields(_s(0, ledger_residual_yes_cc=-10000, no_count=100, pnl=55)) == (
        "no", "no", "WIN", "profit", "matched_exposure", "no",
    )


def test_held_no_market_yes_is_loss():
    """The exact case that looked like an inversion: market settled YES while
    we held NO — contract won, position lost."""
    assert _fields(_s(100, ledger_residual_yes_cc=-10000, no_count=100, pnl=-46)) == (
        "yes", "no", "LOSS", "loss", "matched_exposure", "no",
    )


def test_no_residual_position_uses_signed_pnl():
    # Exited before settlement: ledger proves zero residual, signed PnL decides.
    flat = dict(ledger_residual_yes_cc=0)
    assert _settlement_result_fields(_s(100, pnl=20, **flat))[2] == "WIN"
    assert _settlement_result_fields(_s(0, pnl=-28, **flat))[2] == "LOSS"
    assert _settlement_result_fields(_s(100, pnl=0, **flat))[2] == "FLAT"


def test_unknown_market_result():
    assert _settlement_result_fields(_s(None))[0] == "unknown"


def test_ledger_residual_overrides_exchange_counts_for_held_side():
    """KXXRP15M-26OCT171530-30 shape: the exchange reports a nonzero count on
    a fully closed lifecycle, but the local residual is flat.  held_side must
    come from the ledger — the exchange count is an observation, not a
    residual calculator."""
    mo, hs, pr, rz, recon, exch = _fields(
        _s(100, ledger_residual_yes_cc=0, yes_count=100, pnl=30)
    )
    assert (mo, hs) == ("yes", "none")
    assert recon == "flat_vs_exchange_held"
    assert exch == "yes"
    # Flat residual: signed cash PnL is the arbiter, not the contract outcome.
    assert (pr, rz) == ("WIN", "profit")


def test_missing_ledger_history_falls_back_to_exchange_side():
    """No local fills for the market -> held_side falls back to the exchange
    count observation and reconciliation reports local_history_incomplete."""
    mo, hs, pr, rz, recon, exch = _fields(
        _s(100, ledger_residual_yes_cc=None, yes_count=100)
    )
    assert (mo, hs, pr) == ("yes", "yes", "WIN")
    assert recon == "local_history_incomplete"
    assert exch == "yes"


def test_fixed_point_counts_preferred_over_legacy_ints():
    """Fractional exchange counts reconcile at quantity level via *_fp."""
    mo, hs, pr, rz, recon, exch = _fields(
        _s(
            100,
            ledger_residual_yes_cc=10000,
            yes_count=100,
            yes_count_fp=Decimal("100.5"),
        )
    )
    assert (mo, hs, pr) == ("yes", "yes", "WIN")
    # Same side, different quantity -> warning, not a silent match.
    assert recon == "quantity_mismatch"


def test_from_api_prefers_exact_revenue_dollars_over_rounded_legacy_cents():
    """Kalshi's modern settlement payload carries exact fixed-point dollars.

    Legacy ``revenue`` is whole cents rounded down.  Using it when
    ``revenue_dollars`` is present under-records fractional-cent settlement
    payouts; the exact field must win while the legacy field remains the
    fallback for older payloads/mocks.
    """
    from merid.event_venues.kalshi.settlement_poller import KalshiSettlement

    item = {
        "ticker": "KXBTC15M-26DEC150700-00",
        "market_result": "yes",
        "yes_count_fp": "1.23",
        "no_count_fp": "0.00",
        "yes_total_cost_dollars": "0.5000",
        "no_total_cost_dollars": "0.0000",
        "revenue": 123,
        "revenue_dollars": "1.2345",
        "settled_time": "2026-12-15T07:15:00Z",
        "fee_cost": "0.0000",
        "value": 100,
        "value_dollars": "1.0000",
    }

    settlement = KalshiSettlement.from_api(item)

    assert settlement.exchange_revenue_cents == Decimal("123.45")
    assert settlement.settlement_value == 123.45


def test_from_api_falls_back_to_legacy_revenue_cents():
    from merid.event_venues.kalshi.settlement_poller import KalshiSettlement

    settlement = KalshiSettlement.from_api({
        "ticker": "KXBTC15M-LEGACY",
        "market_result": "yes",
        "yes_count_fp": "1.00",
        "no_count_fp": "0.00",
        "revenue": 100,
        "settled_time": "2026-12-15T07:15:00Z",
        "fee_cost": "0.0000",
        "value": 100,
    })

    assert settlement.exchange_revenue_cents == Decimal("100")
    assert settlement.settlement_value == 100.0


def test_pnl_hydration_coverage_unavailable_fails_closed(monkeypatch):
    """A coverage-lookup error is not evidence of verified-flat accounting.

    The settlement reconciler must treat unknown/unavailable coverage exactly
    like incomplete coverage; otherwise a transient ledger exception converts a
    partial residual reconstruction into a trusted zero-residual settlement.
    """
    import merid.event_venues.kalshi.fills_ledger as fills_ledger_mod
    from merid.event_venues.kalshi.settlement_poller import (
        KalshiSettlement,
        KalshiSettlementPoller,
    )

    class _Ledger:
        def get_market_residual_yes_cc(self, ticker, asof_ts=None):
            return 0

        def get_market_round_trip_pnl_dollars(self, ticker, outcome):
            return Decimal("0")

        def get_settlement_pnl_dollars(self, ticker, outcome):
            return Decimal("0")

        def get_market_fee_total_dollars(self, ticker, asof_ts=None):
            return Decimal("0")

        def get_market_accounting_coverage(self, ticker):
            raise RuntimeError("coverage index unavailable")

    monkeypatch.setattr(fills_ledger_mod, "get_fills_ledger", lambda: _Ledger())
    settlement = KalshiSettlement.from_api({
        "ticker": "KXBTC15M-COVERAGE-ERR",
        "market_result": "yes",
        "yes_count_fp": "0.00",
        "no_count_fp": "0.00",
        "revenue": 0,
        "settled_time": "2026-12-15T07:15:00Z",
        "fee_cost": "0.0000",
        "value": 100,
    })
    poller = KalshiSettlementPoller.__new__(KalshiSettlementPoller)

    hydrated = poller._hydrate_pnl_from_ledger(settlement)

    assert hydrated.local_history_complete is False
    assert hydrated.cash_reconciliation == "not_applicable"
