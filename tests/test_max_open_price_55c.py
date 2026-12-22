"""Regression tests for the legacy MAX_OPEN_PRICE_CENTS alias.

The alias is retained only so stale imports do not resurrect the superseded
fixed-price admission collars.  It is not the production entry ceiling; the
authoritative entry ceiling is lane/profile-owned.
"""

import pytest


def test_max_open_price_is_outer_envelope_compatibility_alias():
    from merid.event_venues.kalshi.risk_parameters import (
        MAX_KALSHI_PRICE_CENTS,
        MAX_OPEN_PRICE_CENTS,
    )

    assert MAX_OPEN_PRICE_CENTS == MAX_KALSHI_PRICE_CENTS == 99


def test_fixed_price_alias_is_not_admission_authority():
    from merid.risk.global_slot_allocator import entry_price_band_cents

    assert entry_price_band_cents(None) == (25, 80)
    assert entry_price_band_cents("canary_taker") == (1, 99)


def test_legacy_numeric_collars_are_not_encoded_in_alias():
    from merid.event_venues.kalshi.risk_parameters import MAX_OPEN_PRICE_CENTS

    assert MAX_OPEN_PRICE_CENTS != 55
    assert MAX_OPEN_PRICE_CENTS != 75
    assert MAX_OPEN_PRICE_CENTS != 85
    assert MAX_OPEN_PRICE_CENTS != 98


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
