"""Regression coverage for maker/taker role extraction from Kalshi fills."""

from types import SimpleNamespace

from merid.event_venues.kalshi.fills_ledger import _derive_liquidity_role


def test_nested_venue_raw_data_is_taker_false_is_maker():
    """Incident-shaped HTTP fill wrapper: the authoritative venue payload is
    nested under raw_data even when the normalized wrapper omits the role."""
    raw = {
        "fill_id": "fill-incident",
        "order_id": "order-incident",
        "side": "yes",
        "action": "sell",
        "raw_data": {
            "is_taker": False,
            "outcome_side": "no",
            "side": "no",
            "book_side": "ask",
        },
    }

    assert _derive_liquidity_role(raw, intent=None) == "maker"


def test_nested_venue_raw_data_is_taker_true_is_taker():
    raw = {"raw_data": {"is_taker": True}}

    assert _derive_liquidity_role(raw, intent=None) == "taker"


def test_post_only_intent_fallback_is_maker_when_venue_role_missing():
    intent = SimpleNamespace(
        liquidity_role=None,
        fee_type=None,
        expected_role=None,
        is_taker=None,
        post_only=True,
        time_in_force="gtc",
        execution_mode="maker",
    )

    assert _derive_liquidity_role({}, intent) == "maker"


def test_unknown_resting_role_is_not_guessed():
    intent = SimpleNamespace(
        liquidity_role=None,
        fee_type=None,
        expected_role=None,
        is_taker=None,
        post_only=False,
        time_in_force="gtc",
        execution_mode="maker",
    )

    assert _derive_liquidity_role({}, intent) is None
