"""Kalshi price-grid quantization and validation.

Kalshi crypto 15-minute series use ``tapered_deci_cent`` prices: whole-cent
steps from 10c through 90c and 0.1c steps in the 0-10c / 90-100c tails.  The
venue can therefore execute prices such as 95.3c even though much of MERID's
legacy telemetry names the field ``*_price_cents`` and historically assumed an
integer.  This module is the single normalization point for executable limit
prices.  Internally prices remain decimal cents quantized to 0.0001c (the
precision already used by the local orderbook); conversion to wire dollars
happens only at the transport boundary.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any, Iterable, Optional, Tuple

_PRICE_QUANTUM_CENTS = Decimal("0.0001")
_CRYPTO_15M_TICKER = re.compile(r"^KX(?:BTC|ETH|SOL|XRP|DOGE)15M-", re.IGNORECASE)

# Fallback for the active crypto 15m universe when market metadata is absent.
# Ranges are half-open except that the final end is inclusive: [lo, hi) in cents.
_TAPERED_DECI_CENT_RANGES = (
    (Decimal("0"), Decimal("10"), Decimal("0.1")),
    (Decimal("10"), Decimal("90"), Decimal("1")),
    (Decimal("90"), Decimal("100"), Decimal("0.1")),
)


def _decimal_or_none(value: Any) -> Optional[Decimal]:
    try:
        if value is None or isinstance(value, bool):
            return None
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _to_cents(value: Any) -> Optional[Decimal]:
    """Normalize a venue price-range boundary/step to cents.

    Live ``price_ranges`` use dollar strings (``"0.1000"``).  Older fixtures
    occasionally use cent-like numbers; values whose magnitude is <= 1 are
    treated as dollars because that is the venue schema, while larger values
    are treated as already-cents.
    """
    d = _decimal_or_none(value)
    if d is None:
        return None
    if abs(d) <= Decimal("1"):
        return d * Decimal("100")
    return d


def parse_price_ranges(price_ranges: Any) -> Tuple[Tuple[Decimal, Decimal, Decimal], ...]:
    """Parse venue ``price_ranges`` into ``(start_cents, end_cents, step_cents)``.

    Invalid/incomplete entries are skipped.  An empty result means the grid is
    unverified and callers must fall back according to their market context.
    """
    if not isinstance(price_ranges, (list, tuple)):
        return ()
    parsed = []
    for item in price_ranges:
        if not isinstance(item, dict):
            continue
        start = _to_cents(item.get("start"))
        end = _to_cents(item.get("end"))
        step = _to_cents(item.get("step"))
        if start is None or end is None or step is None or step <= 0 or end <= start:
            continue
        parsed.append((start, end, step))
    return tuple(parsed)


def _is_crypto_15m_ticker(ticker: Optional[str]) -> bool:
    return bool(ticker and _CRYPTO_15M_TICKER.match(str(ticker)))


def grid_step_cents(
    price_cents: Any,
    *,
    ticker: Optional[str] = None,
    price_ranges: Any = None,
) -> Decimal:
    """Return the executable tick size in cents at ``price_cents``.

    Venue-supplied ranges win.  Without metadata, active crypto 15m tickers use
    the verified ``tapered_deci_cent`` structure; all other markets conservatively
    remain whole-cent because MERID cannot prove a sub-cent grid exists.
    Boundary prices belong to the coarser range when both could contain them;
    integral boundary prices are valid on both grids, so this choice does not
    change validity.
    """
    price = _decimal_or_none(price_cents)
    if price is None:
        return Decimal("1")

    ranges = parse_price_ranges(price_ranges)
    if not ranges and _is_crypto_15m_ticker(ticker):
        ranges = _TAPERED_DECI_CENT_RANGES
    if not ranges:
        return Decimal("1")

    for start, end, step in ranges:
        if start <= price < end:
            return step
    # The final upper endpoint is valid.  Prefer the finest containing step at
    # shared boundaries; an exact boundary such as 90c is representable either
    # way, but sub-cent offsets just beyond it must use the tail grid.
    containing = [step for start, end, step in ranges if start <= price <= end]
    if containing:
        return min(containing)
    return ranges[-1][2]


def quantize_cents_noise(price_cents: Any) -> Optional[Decimal]:
    """Normalize numeric cents to the internal 0.0001c representation."""
    price = _decimal_or_none(price_cents)
    if price is None:
        return None
    return price.quantize(_PRICE_QUANTUM_CENTS, rounding=ROUND_HALF_UP)


def quantize_price_to_grid_cents(
    price_cents: Any,
    *,
    direction: str = "nearest",
    ticker: Optional[str] = None,
    price_ranges: Any = None,
) -> Optional[Decimal]:
    """Quantize decimal cents to the market's executable price grid.

    ``direction`` semantics are economic-limit safe:
      * ``down`` / ``buy_cap``: never pays more than the input buy limit;
      * ``up`` / ``sell_floor``: never sells below the input sell limit;
      * ``nearest``: nearest grid point, half-up.
    Returns ``None`` for non-numeric or out-of-range prices.
    """
    price = quantize_cents_noise(price_cents)
    if price is None or price <= 0 or price >= 100:
        return None
    step = grid_step_cents(price_cents, ticker=ticker, price_ranges=price_ranges)
    if step <= 0:
        return None
    units = price / step
    mode = str(direction or "nearest").lower()
    if mode in ("down", "floor", "buy", "buy_cap"):
        q_units = units.to_integral_value(rounding=ROUND_FLOOR)
    elif mode in ("up", "ceil", "ceiling", "sell", "sell_floor"):
        q_units = units.to_integral_value(rounding=ROUND_CEILING)
    else:
        q_units = units.to_integral_value(rounding=ROUND_HALF_UP)
    quantized = (q_units * step).quantize(_PRICE_QUANTUM_CENTS, rounding=ROUND_HALF_UP)
    if quantized <= 0 or quantized >= 100:
        return None
    return quantized


def grid_price_values_cents(
    *,
    ticker: Optional[str] = None,
    price_ranges: Any = None,
) -> Tuple[Decimal, ...]:
    """Return all positive sub-100c executable grid prices in ascending order.

    This is intended for exact cap searches.  The active tapered crypto grid
    has fewer than 1,000 levels, so exhaustive evaluation is cheap compared
    with an order-routing decision and avoids incorrect linear approximations
    of the nonlinear fee schedule.
    """
    ranges = parse_price_ranges(price_ranges)
    if not ranges and _is_crypto_15m_ticker(ticker):
        ranges = _TAPERED_DECI_CENT_RANGES
    if not ranges:
        ranges = ((Decimal("0"), Decimal("100"), Decimal("1")),)

    values = set()
    for start, end, step in ranges:
        current = start
        # Range starts at zero are venue bounds, not executable prices.
        if current <= 0:
            current += step
        while current < end and current < Decimal("100"):
            if current > 0:
                values.add(current.quantize(_PRICE_QUANTUM_CENTS))
            current += step
        # The final venue endpoint is inclusive only when below 100c; exact
        # shared boundaries such as 10c/90c are already emitted by their own
        # range start in the venue schema.
        if end < Decimal("100") and end > 0:
            values.add(end.quantize(_PRICE_QUANTUM_CENTS))
    return tuple(sorted(values))


def adjacent_grid_price_cents(
    price_cents: Any,
    *,
    direction: str,
    ticker: Optional[str] = None,
    price_ranges: Any = None,
) -> Optional[Decimal]:
    """Return the nearest executable grid price strictly below/above input.

    ``direction='down'`` is the strict passive improvement for a buy below an
    ask; ``direction='up'`` is the strict passive improvement for a sell above
    a bid.  Unlike subtracting a fixed cent, this respects tapered grids at
    the 10c/90c regime boundaries.
    """
    price = quantize_cents_noise(price_cents)
    if price is None:
        return None
    values = grid_price_values_cents(ticker=ticker, price_ranges=price_ranges)
    mode = str(direction or "").lower()
    if mode in ("down", "below", "buy"):
        candidates = [value for value in values if value < price]
        return candidates[-1] if candidates else None
    if mode in ("up", "above", "sell"):
        candidates = [value for value in values if value > price]
        return candidates[0] if candidates else None
    raise ValueError(f"unknown adjacent-grid direction: {direction!r}")


def price_is_on_grid(
    price_cents: Any,
    *,
    ticker: Optional[str] = None,
    price_ranges: Any = None,
    tolerance_cents: Decimal = Decimal("0.00001"),
) -> bool:
    """True when ``price_cents`` is representable on the executable grid."""
    price = quantize_cents_noise(price_cents)
    if price is None or price <= 0 or price >= 100:
        return False
    step = grid_step_cents(price, ticker=ticker, price_ranges=price_ranges)
    units = price / step
    return abs(units - units.to_integral_value()) * step <= tolerance_cents


def cents_to_wire_dollars(price_cents: Any) -> Optional[str]:
    """Format decimal cents as Kalshi's fixed four-decimal dollar string."""
    price = quantize_cents_noise(price_cents)
    if price is None:
        return None
    return f"{(price / Decimal('100')):.4f}"
