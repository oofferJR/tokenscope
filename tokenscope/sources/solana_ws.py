"""Real-time Solana stream via websocket logsSubscribe.

Subscribes to the pool account, and for every confirmed tx that mentions it,
pulls the transaction and runs it through the same balance-diff parser used for
historical reconstruction. One parser, both paths. No 30/min API cap — this is
chain-direct real time.
"""
from __future__ import annotations

import asyncio
import json

import websockets

from .. import config
from ..aggregate import RollingAggregator
from ..chains import tf_seconds
from ..parse import parse_swap


PUBLIC_WS = "wss://api.mainnet-beta.solana.com"


def _ws_urls() -> list[str]:
    """Endpoints that actually support logsSubscribe. NOTE: Alchemy's Solana ws
    does NOT (only accountSubscribe/programSubscribe), so it's excluded here —
    it's still used for the getTransaction HTTP calls via client.sol."""
    urls = []
    hk = config.get_key("HELIUS_API_KEY")
    if hk:
        urls.append(f"wss://mainnet.helius-rpc.com/?api-key={hk}")
    urls.append(PUBLIC_WS)  # public RPC ws supports logsSubscribe, no key
    return urls


async def _get_tx_retry(client, sig: str, tries: int = 3):
    """A freshly-confirmed tx may not be queryable for a beat; retry briefly."""
    for i in range(tries):
        tx = await asyncio.to_thread(client.sol.get_transaction, sig)
        if tx:
            return tx
        await asyncio.sleep(0.6 * (i + 1))
    return None


async def stream_pool(client, r, tf: str, on_trade=None, on_error=None, stop_after: int | None = None):
    """Yield-style streamer. Calls on_trade(trade, agg) for each new swap.
    stop_after: optional max number of trades (for smoke tests)."""
    if r.chain != "solana":
        raise RuntimeError("stream_pool is Solana-only (chain-direct websocket)")
    urls = _ws_urls()
    if not urls:
        raise RuntimeError("real-time stream needs a websocket RPC key (Alchemy or Helius)")
    sol_px = client.sol_price_usd()
    agg = RollingAggregator(tf_seconds(tf))
    count = 0
    backoff = 1.0
    # Outer loop = survive disconnects: on a clean WS close (not stop_after) we
    # reconnect+resubscribe instead of returning, with capped exponential backoff
    # when all endpoints are down. agg/dedupe persist across reconnects.
    while True:
        last_err = None
        clean_exit = False
        for url in urls:
            try:
                async with websockets.connect(url, ping_interval=20, close_timeout=5) as ws:
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
                        "params": [{"mentions": [r.pool.address]}, {"commitment": "confirmed"}],
                    }))
                    ack = json.loads(await ws.recv())
                    if "error" in ack:  # endpoint doesn't support logsSubscribe -> next
                        raise RuntimeError(ack["error"].get("message", "logsSubscribe rejected"))
                    backoff = 1.0  # connected+subscribed -> reset
                    async for msg in ws:
                        d = json.loads(msg)
                        res = d.get("params", {}).get("result")
                        if not res:
                            continue
                        val = res.get("value", {})
                        if val.get("err"):  # failed tx — never happened economically
                            continue
                        sig = val.get("signature")
                        if not sig:
                            continue
                        tx = await _get_tx_retry(client, sig)
                        t = parse_swap(tx, r.token, sol_px, pool=r.pool.address)
                        if t and agg.push(t):
                            count += 1
                            if on_trade:
                                on_trade(t, agg)
                            if stop_after and count >= stop_after:
                                return agg
                clean_exit = True  # socket closed cleanly -> reconnect from urls[0]
                break
            except Exception as e:  # noqa: BLE001 — try next endpoint
                last_err = e
                if on_error:
                    on_error(config.rpc_provider_name(url), e)
        if clean_exit:
            continue
        if on_error and last_err:
            on_error("reconnect", last_err)
        await asyncio.sleep(min(backoff, 30.0))
        backoff = min(backoff * 2, 30.0)
