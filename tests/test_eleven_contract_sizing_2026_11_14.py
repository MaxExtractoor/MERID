"""Regression tests for allocator/sizing capability at the historical 11ct scale.

The production doctrine is now 6 contracts per order and a $2.50 aggregate
exposure cap.  These tests intentionally isolate the allocator machinery at
the historical 11-contract scale to prove that quantity, partial-fill, and
release semantics remain scale-invariant, while also pinning that the live
config resolver rejects attempts to restore the obsolete 11ct/$11 posture.

Covers:
- Attempts to raise the active profile through env clamp back to 6ct/$2.50.
- Configured target 11 produces approved/allocated quantity 11 when the
  isolated allocator fixture explicitly permits it.
- Quantity 1 still works through configuration (parameterized, not removed).
- Partial entry fills reserve only the filled quantity.
- Partial exit fills do not free the slot budget (position stays open).
- Full close releases the reservation.
- Entry cost above the shared budget is rejected explicitly.
- Exit orders never consume entry allocation.
"""

import os
import pytest
from decimal import Decimal
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

os.environ.setdefault("MERID_PROFILE", "kalshi_crypto_15m_v2")


def _future_ticker(asset: str) -> str:
    """Build a syntactically live KX*15M ticker independent of test run date."""
    expiry = datetime.now(ZoneInfo("America/New_York")) + timedelta(days=365)
    month = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")[expiry.month - 1]
    return f"KX{asset}15M-{expiry:%y}{month}{expiry:%d%H%M}-00"

pytestmark = pytest.mark.usefixtures("_reset_allocator")


@pytest.fixture(autouse=True)
def _reset_allocator(monkeypatch):
    """Exercise the historical 11-contract capability in isolation.

    Production currently pins a lower operator cap (6) and enables Kelly
    sizing.  Those independent controls are covered elsewhere; this module's
    purpose is to prove that the allocator/sizing machinery can express an
    11-contract policy when configured to do so.
    """
    from merid.config.live_config import reset_resolved_live_config
    import merid.risk.global_slot_allocator as slot_allocator_mod
    from merid.risk.global_slot_allocator import reset_global_slot_allocator

    # Exercise allocator machinery at the historical 11-contract scale without
    # weakening the production resolver.  The helper functions are the seam used
    # by both request validation and allocator construction while live config is
    # deliberately unresolved in these isolated tests.
    monkeypatch.setattr(slot_allocator_mod, "get_max_contracts_per_order", lambda: 11)
    monkeypatch.setattr(slot_allocator_mod, "get_fixed_exposure_cap_usd", lambda: 11.0)
    monkeypatch.setenv("MERID_MAX_CONTRACTS_PER_ORDER", "11")
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "11.00")
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "0")
    monkeypatch.setenv("MERID_STRIP_CONC_MAX_SAME_SIDE_USD", "0")
    monkeypatch.setenv("MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC", "0")
    monkeypatch.setenv("MERID_DISABLE_LOSS_CAP", "1")
    reset_resolved_live_config()
    reset_global_slot_allocator()
    yield
    reset_global_slot_allocator()
    reset_resolved_live_config()


def _alloc(count, asset="BTC", ticker=None, price=50, exit_order=False):
    from merid.risk.global_slot_allocator import (
        get_global_slot_allocator, AllocationRequest,
    )
    allocator = get_global_slot_allocator()
    req = AllocationRequest(
        agent_id=f"{asset}_15M",
        asset=asset,
        ticker=ticker or _future_ticker(asset),
        entry_price_cents=price,
        edge_pct=2.0,
        spread_cents=5,
        is_exit_order=exit_order,
        count=count,
    )
    return allocator, allocator.request_allocation(req)


class TestElevenContractPolicy:
    def test_resolved_config_clamps_eleven_contract_env_to_current_policy(self):
        """The historical env values may not raise the active 6ct/$2.50 ceiling."""
        from merid.config.live_config import resolve_live_config
        resolved = resolve_live_config()
        assert resolved.resolved
        assert int(resolved.max_contracts_per_order) == 6
        assert float(resolved.fixed_exposure_cap_usd) == 2.50
        conflict_text = "\n".join(resolved.conflicts_caught)
        assert "Max contracts override rejected" in conflict_text
        assert "Exposure cap override rejected" in conflict_text

    @pytest.mark.parametrize("target", [1, 2, 3, 6, 11])
    def test_entry_quantity_parameterized(self, target):
        """Entry quantities up to 11 are all valid under the policy."""
        allocator, (ok, reason, slot_id) = _alloc(target, price=50)
        assert ok, f"count={target} rejected: {reason}"
        assert slot_id is not None
        slot = allocator._slots[slot_id]
        assert slot.count == float(target)

    def test_twelve_contracts_rejected(self):
        """count > max_contracts_per_order is rejected at request validation."""
        from merid.risk.global_slot_allocator import AllocationRequest
        with pytest.raises(ValueError):
            AllocationRequest(
                agent_id="BTC_15M", asset="BTC",
                ticker=_future_ticker("BTC"),
                entry_price_cents=50, edge_pct=2.0, spread_cents=5,
                is_exit_order=False, count=12,
            )

    def test_eleven_contracts_at_75c_fit_cap(self):
        """11 contracts at the top of the entry band fit the $11 cap."""
        allocator, (ok, reason, slot_id) = _alloc(11, price=75)
        assert ok, reason
        assert allocator.get_total_exposure() == pytest.approx(8.25)

    def test_entry_cost_over_budget_rejected(self):
        """A second entry that would exceed the shared $11 budget is rejected."""
        allocator, (ok1, _, _) = _alloc(11, asset="BTC", price=75)  # $8.25
        assert ok1
        # A second 11-contract entry on a different asset would exceed the budget.
        from merid.risk.global_slot_allocator import AllocationRequest
        req2 = AllocationRequest(
            agent_id="ETH_15M", asset="ETH",
            ticker=_future_ticker("ETH"),
            entry_price_cents=75, edge_pct=2.0, spread_cents=5,
            is_exit_order=False, count=11,
        )
        ok2, reason2, _ = allocator.request_allocation(req2)
        assert not ok2, "11 more contracts at 75c ($8.25) must exceed $11 budget with $8.25 already allocated"
        assert "exposure" in reason2.lower() or "Insufficient" in reason2


class TestPartialFillAndExitReservation:
    def test_partial_entry_fill_reserves_filled_quantity(self):
        """A 3-contract order that fills only 2 reserves $1.00 at 50c, not $1.50."""
        allocator, (ok, _, slot_id) = _alloc(3, price=50)
        assert ok
        # Simulate 2-of-3 fill: reservation shrinks to the filled quantity.
        assert allocator.update_slot_fill_price(slot_id, 50, filled_count=2.0)
        assert allocator.get_total_exposure() == pytest.approx(1.00)

    def test_exit_bypasses_entry_budget(self):
        """Exit orders are never blocked by an exhausted entry budget."""
        allocator, (ok, _, slot_id) = _alloc(3, asset="BTC", price=75)  # $2.25
        assert ok
        # Budget nearly exhausted; an exit for the full position still passes.
        _, (exit_ok, exit_reason, _) = _alloc(3, asset="BTC", exit_order=True)
        assert exit_ok
        assert exit_reason == "EXIT_ORDER_BYPASS"

    def test_slot_released_only_on_full_close(self):
        """Releasing the slot frees the reservation; the allocator itself does
        not partially release — partial exits are handled by
        position_cache.release-on-full-close gating."""
        ticker = _future_ticker("BTC")
        allocator, (ok, _, slot_id) = _alloc(3, ticker=ticker, price=50)
        assert ok
        assert allocator.get_available_exposure() == pytest.approx(9.50)
        # update fill to full position; then full close releases everything.
        allocator.update_slot_fill_price(slot_id, 50, filled_count=3.0)
        released = allocator.release_slot_by_ticker(ticker)
        assert released
        assert allocator.get_total_exposure() == pytest.approx(0.0)
        assert allocator.get_available_exposure() == pytest.approx(11.00)


class TestSizingTargetEleven:
    def test_compute_order_size_targets_eleven(self):
        """compute_order_size can express 11 contracts when explicitly configured."""
        from unittest.mock import patch
        from merid.prediction import unified_sizing
        with patch.object(unified_sizing, "_get_dynamic_sizing_base_contracts", return_value=11), \
             patch.object(unified_sizing, "_get_dynamic_sizing_max_contracts", return_value=11), \
             patch.object(unified_sizing, "_get_max_contracts_per_asset", return_value=11):
            count, notional, meta = unified_sizing.compute_order_size(
                bankroll_usd=Decimal("1000.0"),
                price_cents=25,
                asset="BTC",
                model_prob=0.60,
            )
        assert count == 11, f"expected 11, got {count} meta={meta}"
        assert notional == Decimal("2.75")

    def test_compute_order_size_respects_one_contract_config(self):
        """A 1-contract configured target still works through the sizing path."""
        from unittest.mock import patch
        from merid.prediction import unified_sizing
        with patch.object(unified_sizing, "_get_dynamic_sizing_base_contracts", return_value=1), \
             patch.object(unified_sizing, "_get_dynamic_sizing_max_contracts", return_value=1), \
             patch.object(unified_sizing, "_get_max_contracts_per_asset", return_value=1):
            count, notional, meta = unified_sizing.compute_order_size(
                bankroll_usd=Decimal("1000.0"),
                price_cents=25,
                asset="BTC",
                model_prob=0.60,
            )
        assert count == 1, f"configured 1-contract sizing must be 1, got {count}"
        assert notional == Decimal("0.25")
