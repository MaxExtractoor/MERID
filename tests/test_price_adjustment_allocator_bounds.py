"""Regression tests for price adjustment respecting admission bands."""

import inspect

import pytest


class TestPriceAdjustmentAllocatorBounds:
    """Price adjustment must use the same lane/generic band as allocation."""

    def test_adjustment_uses_shared_admission_band_helper(self):
        from merid.event_venues.kalshi.order_router import _adjust_order_price_for_fill_rate

        source = inspect.getsource(_adjust_order_price_for_fill_rate)
        assert "entry_price_band_cents" in source
        assert "ALLOCATOR_MIN_PRICE" in source
        assert "ALLOCATOR_MAX_PRICE" in source

    def test_canonical_outer_envelope_is_not_the_adjustment_authority(self):
        from merid.event_venues.kalshi.order_router import _adjust_order_price_for_fill_rate

        source = inspect.getsource(_adjust_order_price_for_fill_rate)
        assert "is_price_in_canonical_range" not in source
        assert "pinned_fav_band_match" not in source
        assert "quota_band_match" not in source

    def test_exit_order_bypass_exists(self):
        from merid.event_venues.kalshi.order_router import _adjust_order_price_for_fill_rate

        source = inspect.getsource(_adjust_order_price_for_fill_rate)
        assert "_is_exit_order" in source

    def test_shared_helper_resolves_lane_and_generic_bands(self, monkeypatch):
        from merid.risk.global_slot_allocator import entry_price_band_cents

        monkeypatch.setenv("MERID_PINNED_FAV_PRICE_LO", "90")
        monkeypatch.setenv("MERID_PINNED_FAV_PRICE_HI", "96")
        monkeypatch.setenv("MERID_PINNED_FAV_MAKER_LO", "90")
        monkeypatch.setenv("MERID_PINNED_FAV_MAKER_HI", "96")

        assert entry_price_band_cents(None) == (25, 80)
        assert entry_price_band_cents("pinned_fav") == (90, 96)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
