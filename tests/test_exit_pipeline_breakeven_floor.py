"""Regression: arbiter breakeven floor must be actual round-trip cost.

2026-12-11 loss replay: the exit pipeline used the take-profit target helper
as its "breakeven" floor.  That helper adds the discretionary minimum-profit
margin and buffer, so a NO@82 position carried an 88c floor and a NO@65
position carried a 72c floor.  Profitable trails at 85-87c / 69-71c were
therefore clamped above the bid and terminalized ``held_unmarketable`` before
routing.  The arbiter floor is a no-loss bound, not a profit target.
"""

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
        (82, 85),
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
