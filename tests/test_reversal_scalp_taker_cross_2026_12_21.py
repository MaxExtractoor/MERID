"""Reversal-scalp taker-cross carve-out regression tests (2026-12-21).

The reversal_scalp lane's own contract documents that "a taker-evaluated
bounce crosses as IOC — post-only would rest a countertrend bid that fills
exactly when the flip fails", yet the lane was missing from the execution
layer's probe-restriction carve-out list.  Countertrend cells are inherently
evidence-sparse, so _probe_restricted is the common case and every
taker-evaluated reversal admission was flipped post-only — the exact
starvation circularity fixed for canary_taker in 07daecd3.

These tests pin:
  1. the carve-out exists in the order-style block with its kill switch,
  2. it is wired into both the cross condition and the suppression log gate,
  3. the boolean contract: probe-restricted taker-route reversal crosses,
     maker-route reversal still rests, kill switch restores suppression.
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "merid", "prediction", "agent_grid_15m.py",
)


def _order_style_block() -> str:
    src = open(_SRC, encoding="utf-8").read()
    # The bounded-lane order-style block: from the probe-restriction
    # computation to the CANARY-ORDER-STYLE emission log.
    start = src.index("_probe_restricted, _probe_restricted_why = _probe_restricted_evidence(")
    end = src.index("[CANARY-ORDER-STYLE]", start)
    return src[start:end]


def test_reversal_carveout_exists_with_kill_switch():
    block = _order_style_block()
    assert "_rs_taker" in block, "reversal_scalp carve-out missing from order-style block"
    m = re.search(
        r'_rs_taker\s*=\s*\(\s*_decision_lane\s*==\s*"reversal_scalp"\s*and\s*os\.environ\.get\(\s*"MERID_REVERSAL_SCALP_TAKER_CROSS",\s*"1"',
        block,
    )
    assert m, "carve-out must gate on lane == reversal_scalp with env kill switch defaulting on"


def test_carveout_wired_into_cross_condition():
    block = _order_style_block()
    cross = re.search(r"_cross_as_taker\s*=\s*\((.*?)\n\s*\)\n", block, re.DOTALL)
    assert cross, "_cross_as_taker expression not found"
    assert "_rs_taker" in cross.group(1), "carve-out not wired into _cross_as_taker"


def test_carveout_excluded_from_suppression_log_gate():
    block = _order_style_block()
    # The PROBE-NO-TAKER suppression branch must also exclude _rs_taker,
    # otherwise the log would misreport reversal crosses as suppressed.
    sup = re.search(
        r"if\s*\(\s*_bounded_taker_cross\s*and\s*liquidity_role\s*==\s*\"taker\"\s*and\s*_probe_restricted(.*?)\n\s*\):",
        block, re.DOTALL,
    )
    assert sup, "suppression branch not found"
    assert "not _rs_taker" in sup.group(1), "carve-out missing from suppression exclusion"


# ---------------------------------------------------------------------------
# Boolean contract — replicate the exact expression and pin the truth table.
# ---------------------------------------------------------------------------

def _cross_as_taker(
    *, bounded_taker_cross: bool, liquidity_role: str, probe_restricted: bool,
    pf: bool = False, wq: bool = False, lt: bool = False,
    cn: bool = False, ct: bool = False, rs: bool = False,
) -> bool:
    """Mirror of the agent_grid expression — keep in sync with the source
    (the structural tests above fail if they drift apart)."""
    return bool(
        bounded_taker_cross
        and liquidity_role == "taker"
        and (
            not probe_restricted
            or pf or wq or lt or cn or ct or rs
        )
    )


def test_probe_restricted_reversal_taker_crosses():
    assert _cross_as_taker(
        bounded_taker_cross=True, liquidity_role="taker",
        probe_restricted=True, rs=True,
    ) is True


def test_maker_route_reversal_still_rests():
    # liquidity_role != taker -> never crosses regardless of carve-out.
    assert _cross_as_taker(
        bounded_taker_cross=True, liquidity_role="maker",
        probe_restricted=True, rs=True,
    ) is False


def test_kill_switch_restores_suppression():
    # rs=False simulates MERID_REVERSAL_SCALP_TAKER_CROSS=0.
    assert _cross_as_taker(
        bounded_taker_cross=True, liquidity_role="taker",
        probe_restricted=True, rs=False,
    ) is False


def test_unrelated_lanes_unaffected():
    # A probe-restricted threshold_cell/emm/etc candidate with no carve-out
    # still does not cross.
    assert _cross_as_taker(
        bounded_taker_cross=True, liquidity_role="taker",
        probe_restricted=True,
    ) is False


def test_non_probe_restricted_unaffected():
    # Evidence-clean candidates cross regardless — carve-out only matters
    # for probe-restricted ones.
    assert _cross_as_taker(
        bounded_taker_cross=True, liquidity_role="taker",
        probe_restricted=False,
    ) is True


if __name__ == "__main__":
    # pytest hangs on the production spindle; run directly.
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    sys.exit(1 if failed else 0)
