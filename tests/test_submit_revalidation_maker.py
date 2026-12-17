"""Submit-time revalidation for resting (post-only maker) orders.

2026-10-21 live blocker: every maker_bid pinned_fav intent died as
``submit_revalidation:submit_depth_insufficient`` (XRP BUY_YES@90c).  The
gate walked the held-side ASK book for depth at-or-below the limit — taker
semantics.  A post-only resting bid on a coherent book (bid<ask) has zero
asks at-or-below the bid by construction, so the gate rejected the entire
maker cohort.  For a resting order the fill price IS the limit: the checks
that bind are book freshness, the max_price bound, non-crossing validity,
and EV at the limit.
"""

from decimal import Decimal

from merid.execution.submit_revalidation import (
    AcquisitionBook,
    SUBMIT_DEPTH_INSUFFICIENT,
    SUBMIT_EDGE_LOST,
    SUBMIT_EDGE_VALID,
    SUBMIT_REAPPROVAL_REQUIRED,
    SubmitRevalidationInput,
    revalidate_entry,
)


def _book(ask_levels):
    """Ascending ask levels [(price_cents, qty_cc), ...]."""
    return AcquisitionBook(levels=sorted(ask_levels), book_age_ms=100)


def _mk(limit=86, qty_cc=300, post_only=True, p_held=Decimal("85"),
        req_edge=Decimal("-12"), fee=Decimal("0.2"),
        book=None):
    return SubmitRevalidationInput(
        candidate_id="cand_test",
        held_side="yes",
        qty_cc=qty_cc,
        proposed_limit_cents=limit,
        p_held_cents=p_held,
        prob_est_ts=None,
        book=book if book is not None else _book([(87, 10000), (89, 20000)]),
        fee_per_contract_cents=fee,
        reserves_per_contract_cents=Decimal("0"),
        required_edge_per_contract_cents=req_edge,
        post_only=post_only,
    )


def test_post_only_bid_below_ask_valid():
    """The live failure: post-only buy_yes@86 on book 85/87 — no asks at or
    below 86 — must validate at the limit, not die on the taker walk."""
    d = revalidate_entry(_mk())
    assert d.outcome == SUBMIT_EDGE_VALID, d.reason
    # Acquisition cost is the limit itself (no book walk).
    assert d.expected_cost_cents == Decimal(86) * Decimal(300) / Decimal(100)
    assert d.permitted_qty_cc == 300
    # EV per contract: 85 - 86 - 0.2 = -1.2 >= -12 floor.
    assert d.ev_per_contract_cents == Decimal("85") - Decimal("86") \
        - Decimal("0.2")


def test_post_only_crossing_book_needs_reapproval():
    """A resting buy at-or-above the best ask is immediately marketable —
    post_only would be rejected by the exchange.  Crossing economics are a
    different admission contract: reapproval, not a silent rewrite."""
    d = revalidate_entry(_mk(limit=87))  # ask book top is 87
    assert d.outcome == SUBMIT_REAPPROVAL_REQUIRED
    assert "post_only_crosses" in d.reason


def test_post_only_ev_floor_still_binds():
    """The lane floor still applies at the limit.  For a single-price fill
    ``ev_pc < req`` is algebraically the same inequality as
    ``limit > max_price`` (max_price = p - fee - reserves - req), so a
    required-edge violation surfaces as the reapproval bound — same floor,
    enforced before the wire, not silently rewritten."""
    d = revalidate_entry(_mk(req_edge=Decimal("0")))
    assert d.outcome == SUBMIT_REAPPROVAL_REQUIRED
    assert "max_price" in d.reason
    # And the valid side of the same floor: req=-12 passes at 86c.
    d2 = revalidate_entry(_mk(req_edge=Decimal("-12")))
    assert d2.outcome == SUBMIT_EDGE_VALID, d2.reason


def test_post_only_max_price_bound_still_binds():
    """limit above p_held - fee - reserves - required still reapproves."""
    # max_price = 85 - 0.2 - 0 - (-12) = 96.8 -> limit 97 exceeds.
    d = revalidate_entry(_mk(limit=97, book=_book([(98, 5000)])))
    assert d.outcome == SUBMIT_REAPPROVAL_REQUIRED
    assert "max_price" in d.reason


def test_taker_walk_unchanged():
    """Taker semantics preserved: asks at-or-below the limit are consumed;
    none -> depth insufficient."""
    # Book 85/87, taker limit 86 -> no asks <=86 -> insufficient (the old
    # structural behavior that killed the maker lane).
    d = revalidate_entry(_mk(post_only=False))
    assert d.outcome == SUBMIT_DEPTH_INSUFFICIENT
    # Taker limit at the ask: consumes it, EV at walked cost.
    d2 = revalidate_entry(_mk(limit=87, post_only=False))
    assert d2.outcome == SUBMIT_EDGE_VALID, d2.reason
    assert d2.expected_cost_cents == Decimal(87) * Decimal(300) / Decimal(100)


def test_fractional_tail_max_price_is_not_floored_to_whole_cent():
    """A continuous 95.8c economic cap must permit a 95.5c executable limit.

    The legacy integer bound floored the cap to 95c and incorrectly required
    reapproval for valid tapered-grid tail orders.
    """
    inp = _mk(
        limit=95.5,
        p_held=Decimal("96"),
        req_edge=Decimal("0.1"),
        fee=Decimal("0.1"),
        book=_book([(96.0, 10000)]),
    )
    inp.ticker = "KXBTC15M-26DEC121645-45"
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_EDGE_VALID, d.reason
    assert d.max_price_cents == Decimal("95.8")
    assert d.permitted_limit_cents == 95.5
    assert d.expected_cost_cents == Decimal("95.5") * Decimal(300) / Decimal(100)


def test_fractional_tail_book_cost_and_complement_precision():
    """Held-side acquisition cost preserves deci-cent ladder prices."""
    book = _book([(95.3, 300)])
    inp = _mk(
        limit=95.3,
        qty_cc=300,
        post_only=False,
        p_held=Decimal("97"),
        req_edge=Decimal("0"),
        fee=Decimal("0.05"),
        book=book,
    )
    inp.ticker = "KXBTC15M-26DEC121645-45"
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_EDGE_VALID, d.reason
    assert d.expected_cost_cents == Decimal("95.3") * Decimal(3)
    assert d.worst_cost_cents == Decimal("95.3") * Decimal(3)


def test_post_only_empty_opposing_ladder_is_strictly_passive():
    """Kalshi post-only is invalid only when it crosses; an empty ask ladder
    cannot be crossed, so a resting bid remains valid and EV-gated."""
    empty_book = AcquisitionBook(levels=[], book_age_ms=100)
    d = revalidate_entry(_mk(book=empty_book))
    assert d.outcome == SUBMIT_EDGE_VALID, d.reason
    assert d.permitted_qty_cc == 300


def test_taker_empty_opposing_ladder_fails_closed():
    """A marketable/taker buy has no acquisition liquidity on an empty ladder."""
    empty_book = AcquisitionBook(levels=[], book_age_ms=100)
    d = revalidate_entry(_mk(post_only=False, book=empty_book))
    assert d.outcome != SUBMIT_EDGE_VALID
    assert "no_book_levels" in (d.reason or "")


def test_acquisition_book_orientation_and_sizes():
    """YES buys consume NO bids; NO buys consume YES bids, size-preserving."""
    import time
    from types import SimpleNamespace
    from merid.execution.submit_revalidation import acquisition_book_from_state

    state = SimpleNamespace(
        ticker="T",
        no_bids=[(38, 4), (37, 6)],
        yes_bids=[(60, 3), (59, 2)],
        best_ask_cents=62,
        best_no_ask_cents=40,
        min_depth_no=4,
        min_depth_yes=3,
        top_of_book_size=999,
        last_book_update_ts=time.monotonic(),
        ws_last_seq=1,
    )
    yes_book = acquisition_book_from_state(state, "yes", ticker="T")
    assert yes_book.levels == [(62.0, 400), (63.0, 600)]
    no_book = acquisition_book_from_state(state, "no", ticker="T")
    assert no_book.levels == [(40.0, 300), (41.0, 200)]


def test_acquisition_fallback_never_uses_unattributed_top_of_book_size():
    """Scalar fallback depth must come from the complementary bid touch."""
    import time
    from types import SimpleNamespace
    from merid.execution.submit_revalidation import acquisition_book_from_state

    state = SimpleNamespace(
        ticker="T",
        no_bids=[],
        yes_bids=[],
        best_ask_cents=62,
        best_no_ask_cents=None,
        min_depth_no=4,
        min_depth_yes=0,
        top_of_book_size=999,
        last_book_update_ts=time.monotonic(),
        ws_last_seq=1,
    )
    yes_book = acquisition_book_from_state(state, "yes", ticker="T")
    assert yes_book.levels == [(62.0, 400)]


# ── Settlement-lane bounded ask-chase (2026-12-08 kill point E) ─────────────
# The lane's edge is banked-sample arithmetic; inside TTE<=150s the held-side
# ask reprices within the eval->submit gap.  Buying at any price <= max_price
# still satisfies the required edge by construction, so when depth at the
# proposed limit cannot fill, the ladder is re-walked at the derived EV bound
# and the decision carries repriced_from_cents proving policy containment.


def _chase_book():
    """Asks only at 84c — nothing at or below an 82c proposed limit."""
    return _book([(84, 500)])


def test_ask_chase_rewalks_at_ev_bound_when_limit_depth_empty():
    """p=85, fee=0.2, req=0 -> max_price=84.8 -> grid-down 84.  Proposed 82
    finds no depth; the chase re-walks at 84, fills, and stamps provenance."""
    inp = _mk(
        post_only=False, limit=82, qty_cc=300, p_held=Decimal("85"),
        req_edge=Decimal("0"), fee=Decimal("0.2"), book=_chase_book(),
    )
    inp.allow_ask_chase = True
    inp.ticker = "KXBTC15M-26DEC121645-45"
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_EDGE_VALID, d.reason
    assert d.repriced_from_cents == 82
    assert d.permitted_limit_cents == 84
    assert d.eligible_qty_cc == 300


def test_ask_chase_disabled_dies_depth_insufficient():
    """Same book without the lane chase contract: no depth at 82 -> reject."""
    inp = _mk(
        post_only=False, limit=82, qty_cc=300, p_held=Decimal("85"),
        req_edge=Decimal("0"), fee=Decimal("0.2"), book=_chase_book(),
    )
    inp.allow_ask_chase = False
    inp.ticker = "KXBTC15M-26DEC121645-45"
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_DEPTH_INSUFFICIENT
    assert d.repriced_from_cents is None


def test_ask_chase_never_exceeds_ev_bound():
    """Asks at 86c are beyond max_price=84.8: the chase may not reach them —
    a fill there violates the required-edge policy by construction."""
    inp = _mk(
        post_only=False, limit=82, qty_cc=300, p_held=Decimal("85"),
        req_edge=Decimal("0"), fee=Decimal("0.2"), book=_book([(86, 500)]),
    )
    inp.allow_ask_chase = True
    inp.ticker = "KXBTC15M-26DEC121645-45"
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_DEPTH_INSUFFICIENT, (d.outcome, d.reason)
    assert d.repriced_from_cents is None


def test_ask_chase_unneeded_when_limit_depth_sufficient():
    """Depth already at the proposed limit: no reprice, no provenance stamp."""
    inp = _mk(
        post_only=False, limit=82, qty_cc=300, p_held=Decimal("85"),
        req_edge=Decimal("0"), fee=Decimal("0.2"), book=_book([(81, 500)]),
    )
    inp.allow_ask_chase = True
    inp.ticker = "KXBTC15M-26DEC121645-45"
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_EDGE_VALID, d.reason
    assert d.repriced_from_cents is None
    assert d.permitted_limit_cents == 82


def test_input_from_intent_arms_chase_only_for_settlement_lane():
    """The lane-scoped wiring: settlement_convergence intents carry
    allow_ask_chase (env default on); every other lane does not."""
    from merid.execution.submit_revalidation import input_from_intent
    from types import SimpleNamespace

    base = dict(
        intent_id="i", ticker="KXBTC15M-T", side="yes", action="buy",
        price_cents=82, count=3, count_fp=None,
        p_selected=Decimal("0.85"), p_yes=Decimal("0.85"), p_no=Decimal("0.15"),
        model_prob=None, snapshot_ts=None, decision_ts=None,
        post_only=False, liquidity_role="taker", execution_mode="taker",
        min_required_edge=Decimal("0"), edge_bound_source=None,
        self_trade_prevention_type=None, entry_model=None,
        market_status="open",
    )
    settle = SimpleNamespace(**{**base, "decision_lane": "settlement_convergence"})
    other = SimpleNamespace(**{**base, "decision_lane": "threshold_cell"})
    none_lane = SimpleNamespace(**{**base, "decision_lane": None})

    rin_settle = input_from_intent(settle)
    rin_other = input_from_intent(other)
    rin_none = input_from_intent(none_lane)
    assert rin_settle is not None and rin_settle.allow_ask_chase is True
    assert rin_other is not None and rin_other.allow_ask_chase is False
    assert rin_none is not None and rin_none.allow_ask_chase is False


def test_input_from_intent_chase_env_kill_switch(monkeypatch):
    """MERID_SETTLEMENT_ASK_CHASE_ENABLED=0 disarms the lane wiring."""
    from merid.execution.submit_revalidation import input_from_intent
    from types import SimpleNamespace

    monkeypatch.setenv("MERID_SETTLEMENT_ASK_CHASE_ENABLED", "0")
    settle = SimpleNamespace(
        intent_id="i", ticker="KXBTC15M-T", side="yes", action="buy",
        price_cents=82, count=3, count_fp=None,
        p_selected=Decimal("0.85"), p_yes=Decimal("0.85"), p_no=Decimal("0.15"),
        model_prob=None, snapshot_ts=None, decision_ts=None,
        post_only=False, liquidity_role="taker", execution_mode="taker",
        min_required_edge=Decimal("0"), edge_bound_source=None,
        self_trade_prevention_type=None, entry_model=None,
        market_status="open", decision_lane="settlement_convergence",
    )
    rin = input_from_intent(settle)
    assert rin is not None and rin.allow_ask_chase is False
