from unittest.mock import patch

from web.api.kalshi_agent_grid_api import _edge_block, _moneyness_band


def test_vetoed_positive_edge_preserves_side_and_own_gate():
    edge = _edge_block({
        "best_executable_side": "no",
        "no_ev_net_cents": 3.4,
        "yes_ev_net_cents": -8.2,
        "no_effective_gate_edge_cents": 0.0,
        "best_required_edge_cents": 4.0,
        "rejection_reason": "moneyness_coin_flip_no",
    })
    assert edge["net_ev_c"] == 3.4
    assert edge["threshold_c"] == 0.0
    assert edge["evaluated_side"] == "no"
    assert edge["selected_side"] is None
    assert edge["veto_reason"] == "moneyness_coin_flip_no"


def test_rejected_edge_never_borrows_opposite_side_gate():
    edge = _edge_block({
        "best_executable_side": "yes",
        "yes_ev_net_cents": 1.2,
        "no_ev_net_cents": -4.0,
        "yes_effective_gate_edge_cents": 2.0,
        "no_effective_gate_edge_cents": 0.0,
        "rejection_reason": "yes_edge_below_threshold",
    })
    assert edge["net_ev_c"] == 1.2
    assert edge["threshold_c"] == 2.0
    assert edge["veto_reason"] == "yes_edge_below_threshold"


def test_missing_economics_remains_unavailable():
    edge = _edge_block({"rejection_reason": "market_unavailable"})
    assert edge["net_ev_c"] is None
    assert edge["threshold_c"] is None


def test_disabled_price_caps_are_not_shown_as_asset_quarantines():
    with patch.dict("os.environ", {
        "MERID_MONEYNESS_GATE_ENABLED": "1",
        "MERID_MONEYNESS_PRICE_CAPS_ENABLED": "0",
        "MERID_PINNED_FAV_ENABLED": "1",
        "MERID_PINNED_FAV_MAKER_MODE": "0",
        "MERID_PINNED_FAV_PRICE_LO": "91",
    }):
        for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
            band = _moneyness_band(asset)
            assert band == {
                "noMaxC": None,
                "noBlockedPocket": None,
                "pinnedFavFloorC": 91.0,
            }
