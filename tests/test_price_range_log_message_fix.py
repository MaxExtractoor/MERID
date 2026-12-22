"""Regression tests for price-band semantics after the lane-band migration.

The binary-price-space canonical range is only the venue-valid 1-99c envelope.
Entry admission is owned by lane/generic bands through entry_price_band_cents().
"""

import pytest


class TestPriceRangeLogMessageFix:
    """Keep outer-envelope and admission-band semantics distinct."""

    def test_canonical_range_is_outer_envelope_not_admission(self):
        from merid.event_venues.kalshi.binary_price_space import (
            is_price_in_canonical_range,
        )

        for side in ("yes", "no"):
            assert is_price_in_canonical_range(6, side) is True
            assert is_price_in_canonical_range(94, side) is True
            assert is_price_in_canonical_range(99, side) is True
            assert is_price_in_canonical_range(0, side) is False
            assert is_price_in_canonical_range(100, side) is False

    def test_generic_admission_band_rejects_extreme_late_expiry_prices(self):
        from merid.risk.global_slot_allocator import entry_price_band_cents

        lo, hi = entry_price_band_cents(None)
        assert (lo, hi) == (25, 80)
        assert not (lo <= 6 <= hi)
        assert not (lo <= 94 <= hi)

    def test_lane_admission_band_is_not_the_generic_collar(self, monkeypatch):
        from merid.risk.global_slot_allocator import entry_price_band_cents

        monkeypatch.setenv("MERID_PINNED_FAV_PRICE_LO", "90")
        monkeypatch.setenv("MERID_PINNED_FAV_PRICE_HI", "96")
        monkeypatch.setenv("MERID_PINNED_FAV_MAKER_LO", "90")
        monkeypatch.setenv("MERID_PINNED_FAV_MAKER_HI", "96")

        lo, hi = entry_price_band_cents("pinned_fav")
        assert (lo, hi) == (90, 96)
        assert lo <= 94 <= hi
        assert not (lo <= 50 <= hi)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
