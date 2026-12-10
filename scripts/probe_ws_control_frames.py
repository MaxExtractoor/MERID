"""Probe: dump subscription-control WS frames (subscribed/unsubscribed/ok)
to learn whether they carry sid/seq on the orderbook subscription.

Read-only market-data subscription; runs ~10 min to cover a 15m rollover.
"""
import asyncio
import json
import sys
import time

sys.path.insert(0, ".")
from merid.event_venues.kalshi.kalshi_config import get_kalshi_config
from merid.event_venues.kalshi.ws import KalshiWebSocket

TICKERS = [
    "KXBTC15M-26NOV241400-00",
    "KXETH15M-26NOV241400-00",
]
DROP_TICKER = "KXBTC15M-26NOV241400-00"

_seen = set()


def tap(self, data):
    if isinstance(data, dict):
        t = data.get("type")
        if t not in ("orderbook_delta", "orderbook_snapshot", None):
            key = (t, data.get("sid"), data.get("seq"))
            if key not in _seen:
                _seen.add(key)
                msg = data.get("msg")
                print(
                    f"CTRL t={time.strftime('%H:%M:%S')} type={t} "
                    f"sid={data.get('sid')} seq={data.get('seq')} id={data.get('id')} "
                    f"msg_type={type(msg).__name__} "
                    f"msg={json.dumps(msg)[:220] if not isinstance(msg, list) else '[list len=%d]' % len(msg)}",
                    flush=True,
                )
    return KalshiWebSocket._orig_parse(self, data)


async def main():
    cfg = get_kalshi_config()
    ws = KalshiWebSocket(cfg)
    KalshiWebSocket._orig_parse = ws._parse_message
    ws._parse_message = lambda d: tap(ws, d)

    async def noop(event):
        return None

    task = asyncio.create_task(ws.listen(noop), name="probe-listen")
    await asyncio.sleep(8)  # let connect+auth settle

    for tk in TICKERS:
        try:
            await ws.subscribe_orderbook(tk)
            print(f"SUB sent {tk}", flush=True)
        except Exception as e:
            print(f"SUB fail {tk}: {e}", flush=True)
        await asyncio.sleep(1)

    await asyncio.sleep(20)  # collect subscribe acks

    # Trigger a delete_markets to capture that response shape too.
    try:
        sid = ws._subscription_ids.get("orderbook_delta")
        print(f"orderbook sid={sid}", flush=True)
        if sid is not None and ws._ws is not None:
            payload = json.dumps({
                "id": ws._next_sub_id(),
                "cmd": "update_subscription",
                "params": {
                    "sid": sid,
                    "market_tickers": [DROP_TICKER],
                    "action": "delete_markets",
                },
            })
            await ws._ws.send(payload)
            print(f"DELETE sent {DROP_TICKER}", flush=True)
    except Exception as e:
        print(f"DELETE fail: {e}", flush=True)

    # Resubscribe the dropped ticker so we don't leave a hole.
    await asyncio.sleep(5)
    try:
        await ws.subscribe_orderbook(DROP_TICKER)
        print(f"RESUB sent {DROP_TICKER}", flush=True)
    except Exception as e:
        print(f"RESUB fail: {e}", flush=True)

    # Stay connected through the 14:00 rollover.
    print("idling through rollover...", flush=True)
    await asyncio.sleep(600)
    task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
