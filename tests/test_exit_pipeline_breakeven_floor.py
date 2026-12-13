"""Regression: arbiter breakeven floor must be actual round-trip cost.

2026-12-11 loss replay: the exit pipeline used the take-profit target helper
as its "breakeven" floor.  That helper adds the discretionary minimum-profit
margin and buffer, so a NO@82 position carried an 88c floor and a NO@65
position carried a 72c floor.  Profitable trails at 85-87c / 69-71c were
therefore clamped above the bid and terminalized ``held_unmarketable`` before
routing.  The arbiter floor is a no-loss bound, not a profit target.
"""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from merid.position_management.exit_pipeline import _breakeven_floor_cents
from merid.position_management.exit_arbiter import (
    ExitArbiter,
    ExitAttemptStore,
    ExitBook,
    ExitProposal,
    ProposalKind,
)
from merid.position_management.position_exit_state import PositionExitStateStore


@pytest.mark.parametrize(
    ("entry", "expected_floor"),
    [
        # Exact centi-cent order-level fees: entry 1.04c + exit at 84c
        # 0.95c = 83.99c all-in, so the first profitable integer tick is 84.
        (82, 84),
        (65, 69),
        (60, 64),
    ],
)
def test_breakeven_floor_is_roundtrip_cost_not_profit_target(entry, expected_floor):
    pos = SimpleNamespace(
        entry_fill_price_cents=entry,
        avg_entry_price_cents=entry,
        size=1,
    )

    assert _breakeven_floor_cents(pos) == expected_floor


@pytest.mark.parametrize(
    ("entry", "expected_floor"),
    [
        (82, 83),
        (65, 67),
        (60, 62),
    ],
)
def test_maker_entry_floor_reserves_only_taker_exit_fee(entry, expected_floor):
    """The 2026-12 loss cohort's unconverted post-only fills paid 0c entry
    fees.  Treating them as round-trip takers still leaves a 1-2c phantom
    cost in the floor and can suppress small but genuinely profitable trails."""
    pos = SimpleNamespace(
        entry_fill_price_cents=entry,
        avg_entry_price_cents=entry,
        size=1,
        entry_execution_mode="maker",
    )

    assert _breakeven_floor_cents(pos) == expected_floor


def test_trailing_profit_at_true_breakeven_is_marketable(tmp_path):
    """NO@82 replay: trail proposal 83c with an 85c bid.  The correct 85c
    round-trip floor clamps the limit to the executable bid instead of the
    old 88c profit-target floor, so the arbiter mints a dispatchable attempt."""
    arb = ExitArbiter(
        state_store=PositionExitStateStore(tmp_path / "exit_state.json"),
        attempt_store=ExitAttemptStore(tmp_path / "attempts.json"),
    )

    result = arb.arbitrate(
        market_id="KXBTC15M-FLOOR-TEST",
        generation_id="entry-fill-1",
        held_side="no",
        remaining_cc=100,
        breakeven_floor_cents=85,
        trail_giveback_cents=5,
        book=ExitBook(held_side="no", liquidation_cents=85, qty_cc=500, age_ms=20),
        proposals=[
            ExitProposal(
                kind=ProposalKind.TRAILING_PROFIT.value,
                proposal_id="trail-1",
                limit_cents=83,
                qty_cc=100,
                reason="trailing_stop",
            )
        ],
    )

    assert result.status == "submitted"
    assert result.submitted_limit_cents == 85
    assert result.executable_value_cents == 85


def test_partial_exit_floor_uses_exit_order_size_for_exit_leg():
    """A tiny partial exit pays order-level fee rounding on that exit slice.

    Spreading the exit order's centi-cent fee rounding across the whole position
    understates the slice's breakeven floor and can authorize adverse partial
    exits.  Entry-cost amortization still uses the position size; the exit leg
    must use the actual exit quantity.
    """
    from merid.position_management.exit_pipeline import breakeven_floor_cents_for_entry

    full_floor = breakeven_floor_cents_for_entry(
        92, size=1, entry_execution_mode="taker", exit_size=1
    )
    partial_floor = breakeven_floor_cents_for_entry(
        92, size=1, entry_execution_mode="taker", exit_size=Decimal("0.01")
    )

    assert full_floor == 93
    assert partial_floor == 94


def test_tail_entry_with_unattainable_breakeven_returns_100_sentinel():
    """A 99c taker entry cannot break even inside the 1-99c price grid.

    Clamping the floor to 99 would falsely authorize a fee-losing exit as
    breakeven.  100 is the pipeline's explicit unattainable-floor sentinel.
    """
    from merid.position_management.exit_pipeline import breakeven_floor_cents_for_entry

    assert breakeven_floor_cents_for_entry(
        99, size=1, entry_execution_mode="taker", exit_size=1
    ) == 100


def test_fractional_tail_breakeven_floor_uses_tapered_grid():
    """A 95c tail entry breaks even at 95.7c, not the legacy 96c whole-cent tick."""
    from merid.position_management.exit_pipeline import breakeven_floor_cents_for_entry

    assert breakeven_floor_cents_for_entry(
        95.0,
        size=1,
        entry_execution_mode="taker",
        exit_size=1,
        ticker="KXBTC15M-TAIL",
    ) == pytest.approx(95.7)


def test_arbiter_preserves_fractional_floor_book_and_submitted_limit(tmp_path):
    arb = ExitArbiter(
        state_store=PositionExitStateStore(tmp_path / "exit_state_frac.json"),
        attempt_store=ExitAttemptStore(tmp_path / "attempts_frac.json"),
    )

    result = arb.arbitrate(
        market_id="KXBTC15M-TAIL",
        generation_id="entry-fill-frac",
        held_side="yes",
        remaining_cc=150,
        breakeven_floor_cents=95.7,
        trail_giveback_cents=1,
        book=ExitBook(held_side="yes", liquidation_cents=95.8, qty_cc=500, age_ms=20),
        proposals=[
            ExitProposal(
                kind=ProposalKind.TRAILING_PROFIT.value,
                proposal_id="trail-frac",
                limit_cents=95.3,
                qty_cc=150,
                reason="trailing_stop",
            )
        ],
    )

    assert result.status == "submitted"
    assert result.floor_cents == pytest.approx(95.7)
    assert result.executable_value_cents == pytest.approx(95.8)
    assert result.submitted_limit_cents == pytest.approx(95.7)
    assert result.attempt.limit_cents == pytest.approx(95.7)
