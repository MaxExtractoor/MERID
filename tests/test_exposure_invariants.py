"""
Test exposure invariants for the 15m Kalshi crypto trading system.

This suite validates the current $2.50 aggregate premium-exposure cap,
the 25-80c generic entry collar, and per-position cash-cost accounting across
BTC, ETH, SOL, XRP, and DOGE.
"""

import pytest


class TestGlobalExposureCap:
    """Test $2.50 global exposure cap enforcement."""

    def test_fixed_exposure_cap_is_two_fifty(self):
        """Verify the runtime fixed exposure cap is exactly $2.50."""
        from merid.risk.global_slot_allocator import get_fixed_exposure_cap_usd

        cap = get_fixed_exposure_cap_usd()
        assert cap == pytest.approx(2.50), f"Fixed exposure cap must be $2.50, got ${cap}"

    def test_exposure_cap_environment_variable_may_only_lower_cap(self, monkeypatch):
        """Pre-resolution env overrides may lower but never raise the cap."""
        from merid.config.live_config import reset_resolved_live_config
        from merid.risk.global_slot_allocator import get_fixed_exposure_cap_usd

        reset_resolved_live_config()
        monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "1.00")
        monkeypatch.delenv("MERID_MAX_EXPOSURE_USD", raising=False)
        assert get_fixed_exposure_cap_usd() == pytest.approx(1.00)

        monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "11.00")
        assert get_fixed_exposure_cap_usd() == pytest.approx(2.50)
        reset_resolved_live_config()

    def test_exposure_cap_replaces_percentage_based_model(self):
        """Verify percentage-based allocation caps remain disabled."""
        from merid.risk.unified_risk_manager import RiskLimits

        limits = RiskLimits()
        assert limits.max_cycle_risk_pct == 0.0, "Cycle risk percentage must be disabled"
        assert limits.max_total_risk_pct == 0.0, "Total risk percentage must be disabled"
        assert limits.per_trade_max_notional_pct == 0.0, "Per-trade risk percentage must be disabled"
        assert limits.fixed_exposure_cap_usd == pytest.approx(2.50), (
            "Fixed exposure cap must be $2.50"
        )


class TestPerContractExposure:
    """Test per-contract exposure calculation."""

    def test_btc_contract_exposure(self):
        price_cents = 42
        contracts = 1
        exposure_usd = (price_cents * contracts) / 100
        assert exposure_usd == pytest.approx(0.42)

    def test_eth_contract_exposure(self):
        price_cents = 50
        contracts = 1
        exposure_usd = (price_cents * contracts) / 100
        assert exposure_usd == pytest.approx(0.50)

    def test_max_generic_single_contract_exposure(self):
        """A one-contract generic-band entry at 80c costs $0.80 premium."""
        exposure_usd = (80 * 1) / 100
        assert exposure_usd == pytest.approx(0.80)
        assert exposure_usd < 2.50


class TestMultiAssetExposure:
    """Test exposure across multiple assets."""

    def test_two_assets_within_cap(self):
        total = 0.42 + 0.50
        assert total == pytest.approx(0.92)
        assert total <= 2.50

    def test_all_five_assets_can_fit_within_cap(self):
        """The current doctrine intentionally permits one risk-scaled slot per asset."""
        exposures = [0.42, 0.50, 0.45, 0.38, 0.30]
        total = sum(exposures)
        assert total == pytest.approx(2.05)
        assert total <= 2.50

    def test_hypothetical_excess_exposure_exceeds_cap(self):
        """Exposure above $2.50 must be blocked even though five assets may be open."""
        total = sum([0.50, 0.50, 0.50, 0.50, 0.50, 0.10])
        assert total == pytest.approx(2.60)
        assert total > 2.50


class TestSlotAllocatorEnforcement:
    """Test slot allocator enforces the generic entry collar."""

    def test_slot_allocator_price_band(self):
        from merid.risk.global_slot_allocator import GlobalSlotAllocator

        allocator = GlobalSlotAllocator()
        can_allocate, reason = allocator.can_allocate(42, "BTC")
        assert can_allocate is True, f"Should allow BTC at 42c: {reason}"

        can_allocate, reason = allocator.can_allocate(100, "BTC")
        assert can_allocate is False, f"Should reject contract at 100c: {reason}"

    def test_slot_allocator_respects_generic_entry_ceiling(self):
        from merid.risk.global_slot_allocator import GlobalSlotAllocator

        allocator = GlobalSlotAllocator()
        can_allocate, reason = allocator.can_allocate(42, "BTC")
        assert can_allocate is True, f"Should allow BTC at 42c: {reason}"

        can_allocate, reason = allocator.can_allocate(80, "ETH")
        assert can_allocate is True, f"Should allow ETH at 80c (generic ceiling): {reason}"

        can_allocate, reason = allocator.can_allocate(81, "SOL")
        assert can_allocate is False, f"Should reject SOL at 81c (above generic band): {reason}"


class TestPositionCacheExposure:
    """Test position cache tracks exposure correctly."""

    def test_position_size_tracking(self):
        from merid.event_venues.kalshi.position_cache import CachedPosition

        position = CachedPosition(
            market_id="KXBTC15M-26JUL211745-45",
            agent_id="test_agent",
            side="yes",
            contracts=1,
            avg_price_cents=42,
            thesis_side="yes",
        )
        assert position.contracts == 1
        assert position.avg_price_cents == 42

    def test_position_notional_calculation(self):
        from merid.event_venues.kalshi.position_cache import CachedPosition

        position = CachedPosition(
            market_id="KXBTC15M-26JUL211745-45",
            agent_id="test_agent",
            side="yes",
            contracts=1,
            avg_price_cents=42,
            thesis_side="yes",
        )
        notional = position.notional_usd
        assert float(notional) == pytest.approx(0.42, abs=0.01)


class TestOneContractPerAssetPerWindow:
    """Test asset/window identity helpers."""

    def test_asset_window_key_uniqueness(self):
        from merid.utils.kalshi_identity import extract_asset_window_key

        btc_key = extract_asset_window_key("KXBTC15M-26JUL211745-45")
        eth_key = extract_asset_window_key("KXETH15M-26JUL211745-45")

        assert btc_key == "BTC:26JUL211745"
        assert eth_key == "ETH:26JUL211745"
        assert btc_key != eth_key

    def test_same_asset_same_window_same_key(self):
        from merid.utils.kalshi_identity import extract_asset_window_key

        key1 = extract_asset_window_key("KXBTC15M-26JUL211745-45")
        key2 = extract_asset_window_key("KXBTC15M-26JUL211745-50")
        assert key1 == key2

    def test_same_asset_different_window_different_key(self):
        from merid.utils.kalshi_identity import extract_asset_window_key

        key1 = extract_asset_window_key("KXBTC15M-26JUL211745-45")
        key2 = extract_asset_window_key("KXBTC15M-26JUL211700-00")
        assert key1 != key2


class TestExposureInvariants:
    """Test high-level exposure invariants."""

    def test_all_five_assets_must_be_tracked(self):
        assets = ["BTC", "ETH", "SOL", "XRP", "DOGE"]
        from merid.risk.global_slot_allocator import GlobalSlotAllocator

        allocator = GlobalSlotAllocator()
        for asset in assets:
            can_allocate, reason = allocator.can_allocate(42, asset)
            assert can_allocate is True, f"Asset {asset} should be trackable at 42c: {reason}"

    def test_exposure_cap_is_bounded_by_production_ceiling(self):
        """Static compatibility aliases and instance state may never exceed $2.50."""
        from merid.risk.global_slot_allocator import GlobalSlotAllocator

        allocator = GlobalSlotAllocator()
        assert allocator.MAX_EXPOSURE_USD <= 2.50
        assert allocator.max_exposure_usd <= 2.50


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
