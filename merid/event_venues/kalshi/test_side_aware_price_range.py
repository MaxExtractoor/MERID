"""Unit tests for the venue-valid binary price envelope.

These functions are the outer 1-99c validity envelope only.  They are not
trading admission bands; lane/profile admission ownership is tested against
``global_slot_allocator.entry_price_band_cents`` elsewhere.
"""

import pytest

from merid.event_venues.kalshi.binary_price_space import (
    is_price_in_canonical_range,
    is_price_in_crisis_range,
    is_price_in_side_aware_range,
    no_to_yes_price,
    yes_to_no_price,
)


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("price", [1, 5, 6, 10, 25, 50, 75, 90, 95, 96, 99])
def test_side_aware_range_is_full_venue_envelope(price: int, side: str) -> None:
    assert is_price_in_side_aware_range(price, side) is True


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("price", [0, 100, -1, 101])
def test_side_aware_range_rejects_outside_venue_envelope(price: int, side: str) -> None:
    assert is_price_in_side_aware_range(price, side) is False


def test_side_aware_range_fails_closed_on_unknown_side() -> None:
    assert is_price_in_side_aware_range(50, "bogus") is False
    assert is_price_in_side_aware_range(50, "") is False


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("price", [1, 10, 25, 75, 95, 96, 99])
def test_canonical_range_is_venue_envelope_not_admission_band(price: int, side: str) -> None:
    assert is_price_in_canonical_range(price, side) is True


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("price", [0, 100])
def test_canonical_range_rejects_outside_venue_envelope(price: int, side: str) -> None:
    assert is_price_in_canonical_range(price, side) is False


def test_canonical_range_fails_closed_on_unknown_side() -> None:
    assert is_price_in_canonical_range(50, "bogus") is False
    assert is_price_in_canonical_range(50, "") is False


def test_late_expiry_extreme_prices_are_venue_valid_but_not_automatically_admissible() -> None:
    """YES=6c/NO=94c is valid market state; admission remains lane-owned."""
    yes_price = 6
    no_price = 94

    assert is_price_in_side_aware_range(yes_price, "yes") is True
    assert is_price_in_side_aware_range(no_price, "no") is True
    assert is_price_in_canonical_range(yes_price, "yes") is True
    assert is_price_in_canonical_range(no_price, "no") is True
    assert yes_to_no_price(yes_price) == no_price
    assert no_to_yes_price(no_price) == yes_price


def test_crisis_range_retains_side_specific_low_price_hysteresis() -> None:
    # YES crisis range remains the full 1-99c envelope.
    assert is_price_in_crisis_range(1, "yes") is True
    assert is_price_in_crisis_range(99, "yes") is True
    assert is_price_in_crisis_range(0, "yes") is False
    assert is_price_in_crisis_range(100, "yes") is False

    # NO crisis range retains the historical 5c low-price hysteresis.
    assert is_price_in_crisis_range(5, "no") is True
    assert is_price_in_crisis_range(99, "no") is True
    assert is_price_in_crisis_range(4, "no") is False
    assert is_price_in_crisis_range(100, "no") is False


def test_all_assets_late_expiry_examples_are_valid_market_states() -> None:
    test_cases = [
        ("BTC", 3, 97),
        ("ETH", 1, 99),
        ("SOL", 1, 99),
        ("XRP", 6, 94),
        ("DOGE", 1, 99),
    ]

    for asset, yes_price, no_price in test_cases:
        assert is_price_in_side_aware_range(yes_price, "yes") is True, asset
        assert is_price_in_side_aware_range(no_price, "no") is True, asset
        assert is_price_in_canonical_range(yes_price, "yes") is True, asset
        assert is_price_in_canonical_range(no_price, "no") is True, asset
        assert yes_to_no_price(yes_price) == no_price, asset


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
