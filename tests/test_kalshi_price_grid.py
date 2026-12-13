from decimal import Decimal

from merid.event_venues.kalshi.price_grid import (
    adjacent_grid_price_cents,
    cents_to_wire_dollars,
    grid_price_values_cents,
    grid_step_cents,
    price_is_on_grid,
    quantize_price_to_grid_cents,
)

TICKER = "KXBTC15M-26DEC121645-45"


def test_tapered_tail_preserves_deci_cent_price():
    assert grid_step_cents(95.3, ticker=TICKER) == Decimal("0.1")
    assert price_is_on_grid(95.3, ticker=TICKER)
    assert quantize_price_to_grid_cents(95.3, ticker=TICKER) == Decimal("95.3")
    assert cents_to_wire_dollars(95.3) == "0.9530"


def test_mid_range_remains_whole_cent_grid():
    assert grid_step_cents(50.4, ticker=TICKER) == Decimal("1")
    assert not price_is_on_grid(50.4, ticker=TICKER)
    assert quantize_price_to_grid_cents(50.4, ticker=TICKER, direction="down") == Decimal("50")
    assert quantize_price_to_grid_cents(50.4, ticker=TICKER, direction="up") == Decimal("51")


def test_economic_limit_rounding_direction():
    assert quantize_price_to_grid_cents(95.34, ticker=TICKER, direction="buy_cap") == Decimal("95.3")
    assert quantize_price_to_grid_cents(95.34, ticker=TICKER, direction="sell_floor") == Decimal("95.4")


def test_unknown_market_defaults_to_whole_cent_grid():
    assert not price_is_on_grid(95.3, ticker="KXNOTCRYPTO-T")
    assert grid_step_cents(95.3, ticker="KXNOTCRYPTO-T") == Decimal("1")


def test_crypto_grid_values_include_deci_cent_tails_and_whole_cent_body():
    values = grid_price_values_cents(ticker=TICKER)
    assert Decimal("95.3") in values
    assert Decimal("99.9") in values
    assert Decimal("50") in values
    assert Decimal("50.1") not in values
    assert Decimal("90") in values
    assert Decimal("90.1") in values


def test_adjacent_grid_prices_respect_tapered_boundaries():
    assert adjacent_grid_price_cents(95.3, direction="down", ticker=TICKER) == Decimal("95.2")
    assert adjacent_grid_price_cents(95.3, direction="up", ticker=TICKER) == Decimal("95.4")
    assert adjacent_grid_price_cents(90.0, direction="down", ticker=TICKER) == Decimal("89")
    assert adjacent_grid_price_cents(90.0, direction="up", ticker=TICKER) == Decimal("90.1")
    assert adjacent_grid_price_cents(10.0, direction="down", ticker=TICKER) == Decimal("9.9")
    assert adjacent_grid_price_cents(10.0, direction="up", ticker=TICKER) == Decimal("11")
