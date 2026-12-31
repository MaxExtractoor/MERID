"""Regression tests for the SEV-0 no-live-data kill switch (AUDIT-2026-09-22-02).

The switch was born disabled in the 2026-06 15m-stack bring-up (`if False:`
in order_router, commit 05f84947) and never ran in production.  Re-enabled
2026-12-31 shadow-first via MERID_NO_LIVE_DATA_KILL_SWITCH (shadow/enforce/off).

These tests are the anti-removal guard: if enforcement is ever disabled again
(flag flip, deletion, or another `if False:`), the enforce-mode positive test
fails.  They exercise _route_live_impl directly — the function documents that
it may be called directly by tests — because the ~30 upstream routing gates
(startup grace, bankroll, portfolio reconciliation, entry readiness) are
orthogonal machinery whose mocking would make the suite brittle without
adding any evidence about the kill switch itself.
"""

import time
from unittest.mock import patch

import pytest

from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store
from merid.event_venues.kalshi.order_router import OrderIntent, _route_live_impl
from merid.prediction.trading_mode import TradingMode

PRIORITY_SERIES = ["KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M"]


def _make_series_states(store, stale: bool):
    """Create executable, book-initialized states for every priority series.

    The production failure mode this switch covers: catalog/metadata refreshes
    can keep wall-clock timestamps fresh while the orderbook plane is dead and
    the monotonic book timestamp diverges — the states model exactly that.
    """
    for series in PRIORITY_SERIES:
        ticker = f"{series}-25JUN-T100000"
        state = store._get_or_create(ticker)
        state.book_initialized = True
        state.executable = True
        state.best_bid_cents = 60
        state.best_ask_cents = 61
        state.data_source = "WS_ORDERBOOK_DELTA_LIVE"
        state.data_quality = "GOOD"
        state.snapshot_complete = True
        state.live_sequence_confirmed = True
        state.strike_price = 100000.0
        state.last_book_update_wall_ts = time.time()
        state.last_book_update_ts = (
            time.monotonic() - 30.0 if stale else time.monotonic()
        )


def _make_entry_intent(tag: str) -> OrderIntent:
    return OrderIntent(
        ticker="KXETH15M-25JUN-T100000",
        side="yes",
        action="buy",
        price_cents=61,
        count=1,
        take_profit_price_cents=65,
        window_resolution_id="15m",
        exit_policy_id="tp_sl_15m",
        risk_tier="conservative",
        max_hold_seconds=900,
        time_to_expiry_seconds=600,
        source="BTC_15M",
        confidence=0.85,
        model_prob=0.65,
        p_selected=0.80,
        edge_pct=0.05,
        group_id="test_group_ks",
        client_tag=f"{tag}_{int(time.time() * 1000)}",
    )


@pytest.fixture(autouse=True)
def _placeholder_kalshi_credentials(monkeypatch):
    monkeypatch.setenv("KALSHI_API_KEY_ID", "test_key_id")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", "test_key.pem")


@pytest.fixture
def store():
    return get_kalshi_market_state_store()


async def _route(intent):
    return await _route_live_impl(intent, TradingMode.LIVE, time.monotonic())


class TestNoLiveDataKillSwitch:
    @pytest.mark.asyncio
    async def test_enforce_mode_rejects_entry_when_all_series_stale(self, store, monkeypatch):
        """THE anti-removal regression: enforce mode + system-wide stale data
        must reject entry orders.  Fails if the guard is disabled again."""
        monkeypatch.setenv("MERID_NO_LIVE_DATA_KILL_SWITCH", "enforce")
        _make_series_states(store, stale=True)
        result = await _route(_make_entry_intent("ks_enforce_stale"))
        assert result.status == "rejected", f"expected rejection, got {result.status}: {result.reason}"
        assert "kill_switch:no_live_data" in (result.reason or ""), \
            f"expected kill-switch rejection, got: {result.reason}"

    @pytest.mark.asyncio
    async def test_enforce_mode_allows_entry_when_data_fresh(self, store, monkeypatch):
        """Fresh priority-series data must not trip the switch — guards against
        an inverted/always-on implementation blocking all flow.  The order may
        still be rejected by downstream gates; what matters is the kill switch
        is NOT the reason."""
        monkeypatch.setenv("MERID_NO_LIVE_DATA_KILL_SWITCH", "enforce")
        _make_series_states(store, stale=False)
        result = await _route(_make_entry_intent("ks_enforce_fresh"))
        assert "kill_switch:no_live_data" not in (result.reason or ""), \
            f"fresh data wrongly tripped kill switch: {result.reason}"

    @pytest.mark.asyncio
    async def test_shadow_mode_never_rejects(self, store, monkeypatch):
        """Shadow mode (the default rollout state) must not reject even with
        system-wide stale data — it only emits telemetry."""
        monkeypatch.setenv("MERID_NO_LIVE_DATA_KILL_SWITCH", "shadow")
        _make_series_states(store, stale=True)
        result = await _route(_make_entry_intent("ks_shadow_stale"))
        assert "kill_switch:no_live_data" not in (result.reason or ""), \
            f"shadow mode wrongly rejected: {result.status} {result.reason}"

    @pytest.mark.asyncio
    async def test_enforce_mode_exempts_exit_orders(self, store, monkeypatch):
        """Exits must never be blocked — a data-plane failure is exactly when
        exit freedom matters most (position-trapping is the worse outcome)."""
        monkeypatch.setenv("MERID_NO_LIVE_DATA_KILL_SWITCH", "enforce")
        _make_series_states(store, stale=True)
        intent = _make_entry_intent("ks_exit_exempt")
        intent.action = "sell"
        # Explicit canonical exit marker — raw action="sell" is deliberately
        # never used for classification (2026-08-10 note in exit_order_utils).
        intent.entry_or_exit = "exit"
        result = await _route(intent)
        assert "kill_switch:no_live_data" not in (result.reason or ""), \
            f"exit order wrongly blocked by kill switch: {result.reason}"

    @pytest.mark.asyncio
    async def test_off_mode_restores_legacy_disabled_behavior(self, store, monkeypatch):
        """off mode = pre-2026-12-31 behavior; documents the rollout escape hatch."""
        monkeypatch.setenv("MERID_NO_LIVE_DATA_KILL_SWITCH", "off")
        _make_series_states(store, stale=True)
        result = await _route(_make_entry_intent("ks_off_stale"))
        assert "kill_switch:no_live_data" not in (result.reason or "")

    @pytest.mark.asyncio
    async def test_partial_staleness_below_threshold_does_not_fire(self, store, monkeypatch):
        """With only some series stale (<80%), entries must proceed — the
        switch targets system-wide failure, not single-feed degradation."""
        monkeypatch.setenv("MERID_NO_LIVE_DATA_KILL_SWITCH", "enforce")
        _make_series_states(store, stale=False)
        # stale only one series
        ticker = "KXBTC15M-25JUN-T100000"
        store.get(ticker).last_book_update_ts = time.monotonic() - 30.0
        result = await _route(_make_entry_intent("ks_partial"))
        assert "kill_switch:no_live_data" not in (result.reason or ""), \
            f"partial staleness wrongly tripped kill switch: {result.reason}"
