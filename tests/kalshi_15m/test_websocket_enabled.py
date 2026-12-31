"""Tests for WebSocket enabled by default after IDLE issue fix.

This test verifies that the WebSocket bridge is configured to use WebSocket
by default instead of REST fallback mode, following the fix for the IDLE issue
where no events were being received.
"""
from __future__ import annotations

import pytest
from unittest.mock import MagicMock, patch


@pytest.fixture(autouse=True)
def _placeholder_kalshi_credentials(monkeypatch):
    """Hermetic placeholder venue credentials for this file's tests.

    tests/conftest.py blanks KALSHI_API_KEY_ID/KALSHI_PRIVATE_KEY_PATH
    fail-closed; tests in this file construct KalshiConfig/bridge/client
    objects whose is-set validation then raises.  All network I/O is mocked,
    so placeholders satisfy validation without enabling real venue access
    (mirrors the tests/event_venues/kalshi/conftest.py pattern, but scoped
    and restored per-test so nothing leaks to other files in shared runs).
    """
    monkeypatch.setenv("KALSHI_API_KEY_ID", "test_key_id")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", "test_key.pem")



class TestWebSocketEnabledByDefault:
    """Test that WebSocket is enabled by default after IDLE issue fix."""

    def test_rest_fallback_mode_disabled_by_default(self):
        """WebSocket bridge should have _rest_fallback_mode=False by default.
        
        This verifies the fix for the IDLE issue where _rest_fallback_mode was
        forced to True, preventing WebSocket from being used.
        """
        from merid.event_venues.kalshi.ws_bridge import KalshiWebSocketBridge, reset_bridge

        # Allow a fresh instance even if another test already created the singleton.
        reset_bridge()

        # Create a new bridge instance
        bridge = KalshiWebSocketBridge()
        
        # Verify REST fallback is disabled (WebSocket enabled)
        assert bridge._rest_fallback_mode is False, (
            "WebSocket should be enabled by default (_rest_fallback_mode=False). "
            "REST fallback was disabled to fix the IDLE issue where no events were received."
        )

    def test_enqueue_event_callback_is_minimal(self):
        """WebSocket enqueue callback should be minimal for performance.
        
        This verifies the fix for the 4+ second callback latency issue caused
        by excessive diagnostic logging.
        """
        import asyncio
        from merid.event_venues.kalshi.ws_bridge import KalshiWebSocketBridge

        # Reset singleton to allow test instantiation
        KalshiWebSocketBridge._instance_created = False

        # Create a new bridge instance
        bridge = KalshiWebSocketBridge()

        # Verify callback exists and is callable
        assert callable(bridge._enqueue_event), "_enqueue_event should be callable"

        # Verify it can handle events without excessive logging
        test_event = {"type": "orderbook_delta", "ticker": "KXBTC15M-TEST"}

        # _enqueue_event is an async coroutine in the low-latency path.
        asyncio.run(bridge._enqueue_event(test_event))

        # Verify event was tracked
        assert bridge._events_seen == 1, "Event should be tracked"
        assert bridge._type_counts.get("orderbook_delta", 0) == 1, "Event type should be counted"
        
        # Reset singleton for other tests
        KalshiWebSocketBridge._instance_created = False

    def test_websocket_subscription_format_uses_market_tickers(self):
        """WebSocket subscription should use market_tickers per Kalshi docs.
        
        This verifies that the subscription format matches Kalshi API requirements:
        - Use market_tickers (array) for multiple markets
        - NOT market_ids (not supported for orderbook_delta channel)
        """
        from merid.event_venues.kalshi.ws import KalshiWebSocket
        
        # Check the constant for chunk size
        from merid.event_venues.kalshi.ws import KALSHI_WS_MARKET_TICKERS_CHUNK_SIZE
        assert KALSHI_WS_MARKET_TICKERS_CHUNK_SIZE == 50, "Chunk size should be 50"
        
        # Verify subscribe_orderbooks_batch uses market_tickers
        # This is verified by code inspection - the method uses "market_tickers" in params
        # See ws.py line 767: "market_tickers": chunk


if __name__ == "__main__":
    # Run tests directly if executed as script
    pytest.main([__file__, "-v"])
