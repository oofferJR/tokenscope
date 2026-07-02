"""Jupiter data API (keyless) — the primary price/stats/OHLCV/trades layer.

Verified 2026-07-01. One `search` call returns price, mcap, liquidity, holderCount,
socials, logo, dev, launchpad, audit + 5m/1h/6h/24h stats — replacing the
rate-limited GeckoTerminal + DexScreener calls on the hot path with zero keys.

(Distinct from execution/jupiter.py, which is the swap/quote client.)
"""
from __future__ import annotations

import time

from ..http import Http

LITE = "https://lite-api.jup.ag"
DATAPI = "https://datapi.jup.ag"

# tokenscope tf -> Jupiter chart interval (underscore form; candles param required)
JUP_INTERVAL = {
    "1m": "1_MINUTE", "5m": "5_MINUTE", "15m": "15_MINUTE",
    "1h": "1_HOUR", "4h": "4_HOUR", "1d": "1_DAY",
}


class JupiterData:
    def __init__(self, rate_per_sec: float = 1.0):
        self.http = Http(rate_per_sec)

    def search(self, mint: str) -> dict:
        """Full token record: usdPrice, mcap, fdv, liquidity, holderCount, dev,
        launchpad, socials, icon, stats{5m,1h,6h,24h}. {} on any miss/error."""
        try:
            d = self.http.get_json(f"{LITE}/tokens/v2/search", params={"query": mint}, ttl=25)
        except Exception:
            return {}
        items = d if isinstance(d, list) else (d.get("tokens") if isinstance(d, dict) else None)
        if not items:
            return {}
        for t in items:
            if t.get("id") == mint:
                return t
        return items[0]

    def recent(self) -> list[dict]:
        """Freshly-created tokens (Pulse 'New Pairs'). ~30 rows; mcap/usdPrice
        often null on seconds-old mints — callers must tolerate None."""
        try:
            d = self.http.get_json(f"{LITE}/tokens/v2/recent", ttl=6)
        except Exception:
            return []
        if isinstance(d, list):
            return d
        return (d.get("tokens") or []) if isinstance(d, dict) else []

    def price(self, mints: list[str]) -> dict:
        """Batch price {mint: {...}}. Up to ~50 mints/call. {} on error."""
        if not mints:
            return {}
        try:
            return self.http.get_json(f"{LITE}/price/v3", params={"ids": ",".join(mints[:50])}, ttl=8) or {}
        except Exception:
            return {}

    def trades(self, mint: str) -> list[dict]:
        try:
            d = self.http.get_json(f"{DATAPI}/v1/txs/{mint}", ttl=4)
        except Exception:
            return []
        if isinstance(d, dict):
            return d.get("txs") or d.get("trades") or []
        return d or []

    def ohlcv(self, mint: str, tf: str = "15m", candles: int = 1000,
              to_ms: int | None = None) -> list[list[float]]:
        """Returns [[ts_seconds, o, h, l, c, v], ...] ascending, or [] on miss/error.
        `to` (ms epoch) + `candles` are both required by the API."""
        interval = JUP_INTERVAL.get(tf)
        if not interval:
            return []
        params = {"interval": interval, "candles": min(candles, 1000),
                  "to": int(to_ms) if to_ms else int(time.time() * 1000)}
        try:
            d = self.http.get_json(f"{DATAPI}/v2/charts/{mint}", params=params, ttl=8)
        except Exception:
            return []
        rows = (d or {}).get("candles") or []
        out = [[int(c["time"]), c["open"], c["high"], c["low"], c["close"], c["volume"]]
               for c in rows if "time" in c]
        out.sort(key=lambda r: r[0])
        return out
