"""GeckoTerminal source — free, no key, covers Solana + all major EVM chains.

Used for: pool discovery, historical OHLCV backfill (paginated to pool genesis),
and recent parsed trades. Rate limit ~30 calls/min on the free tier.
"""
from __future__ import annotations

import time

from ..chains import GT_NETWORK, TIMEFRAMES
from ..http import Http
from ..models import Pool, Trade

BASE = "https://api.geckoterminal.com/api/v2"


class GeckoTerminal:
    def __init__(self, rate_per_sec: float = 0.5):
        # 30/min free tier -> 0.5/s sustained
        self.http = Http(rate_per_sec, headers={
            "accept": "application/json;version=20230302",
            "user-agent": "tokenscope/0.1",
        })

    def _net(self, chain: str) -> str:
        if chain not in GT_NETWORK:
            raise ValueError(f"GeckoTerminal: unsupported chain {chain!r}")
        return GT_NETWORK[chain]

    # ---- discovery ----
    def find_pools(self, chain: str, token_address: str) -> list[Pool]:
        net = self._net(chain)
        url = f"{BASE}/networks/{net}/tokens/{token_address}/pools"
        data = self.http.get_json(url, params={"page": 1}, ttl=60)
        if not data or "data" not in data:
            return []
        pools = [self._parse_pool(chain, item) for item in data["data"]]
        pools.sort(key=lambda p: p.reserve_usd, reverse=True)
        return pools

    def new_pools(self, chain: str, page: int = 1) -> list[Pool]:
        """Recently created pools — fresh launches to scan."""
        net = self._net(chain)
        data = self.http.get_json(f"{BASE}/networks/{net}/new_pools", params={"page": page}, ttl=20)
        if not data or "data" not in data:
            return []
        pools = [self._parse_pool(chain, item) for item in data["data"]]
        return pools

    def trending_pools(self, chain: str, page: int = 1) -> list[Pool]:
        net = self._net(chain)
        data = self.http.get_json(f"{BASE}/networks/{net}/trending_pools", params={"page": page}, ttl=20)
        if not data or "data" not in data:
            return []
        return [self._parse_pool(chain, item) for item in data["data"]]

    def token_info(self, chain: str, token_address: str) -> dict:
        net = self._net(chain)
        url = f"{BASE}/networks/{net}/tokens/{token_address}"
        data = self.http.get_json(url, ttl=60)
        if not data or "data" not in data:
            return {}
        return data["data"].get("attributes", {})

    # ---- OHLCV ----
    def ohlcv(self, chain: str, pool_address: str, tf: str = "15m",
              before_ts: int | None = None, limit: int = 1000) -> list[list[float]]:
        net = self._net(chain)
        gt_tf, agg, _ = TIMEFRAMES[tf]
        url = f"{BASE}/networks/{net}/pools/{pool_address}/ohlcv/{gt_tf}"
        params = {"aggregate": agg, "limit": min(limit, 1000), "currency": "usd"}
        if before_ts:
            params["before_timestamp"] = before_ts
        data = self.http.get_json(url, params=params, ttl=8)
        if not data:
            return []
        rows = data.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
        rows.sort(key=lambda r: r[0])  # GeckoTerminal returns newest-first; charts/aggregators want ascending
        return rows

    def ohlcv_full(self, chain: str, pool_address: str, tf: str = "15m",
                   max_candles: int = 50_000, progress=None) -> list[list[float]]:
        """Page backwards from now to pool genesis (or max_candles)."""
        all_rows: list[list[float]] = []
        before: int | None = None
        seen_oldest: int | None = None
        while len(all_rows) < max_candles:
            rows = self.ohlcv(chain, pool_address, tf, before_ts=before, limit=1000)
            if not rows:
                break
            rows.sort(key=lambda r: r[0])  # ascending
            all_rows = rows + all_rows
            oldest = rows[0][0]
            if seen_oldest is not None and oldest >= seen_oldest:
                break  # no progress, stop
            seen_oldest = oldest
            before = oldest - 1
            if progress:
                progress(len(all_rows), oldest)
            if len(rows) < 1000:
                break  # reached the start of history
        # dedup by ts
        dedup = {r[0]: r for r in all_rows}
        return [dedup[k] for k in sorted(dedup)][-max_candles:]

    # ---- trades ----
    def trades(self, chain: str, pool_address: str, min_usd: float = 0.0) -> list[Trade]:
        net = self._net(chain)
        url = f"{BASE}/networks/{net}/pools/{pool_address}/trades"
        params = {"trade_volume_in_usd_greater_than": min_usd}
        data = self.http.get_json(url, params=params, ttl=4)
        if not data or "data" not in data:
            return []
        out = []
        for item in data["data"]:
            t = self._parse_trade(chain, pool_address, item)
            if t:
                out.append(t)
        return out

    # ---- parsers ----
    @staticmethod
    def _parse_pool(chain: str, item: dict) -> Pool:
        a = item.get("attributes", {})
        rel = item.get("relationships", {})
        base_id = rel.get("base_token", {}).get("data", {}).get("id", "")
        quote_id = rel.get("quote_token", {}).get("data", {}).get("id", "")
        dex = rel.get("dex", {}).get("data", {}).get("id", "")
        name = a.get("name", "")
        bsym, _, qsym = name.partition(" / ")
        vol = a.get("volume_usd", {}) or {}
        txns = a.get("transactions", {}) or {}
        h24 = txns.get("h24", {}) or {}
        return Pool(
            chain=chain,
            address=a.get("address", ""),
            dex=dex,
            base_address=base_id.split("_", 1)[-1] if "_" in base_id else base_id,
            quote_address=quote_id.split("_", 1)[-1] if "_" in quote_id else quote_id,
            base_symbol=bsym.strip(),
            quote_symbol=qsym.strip(),
            reserve_usd=_f(a.get("reserve_in_usd")),
            base_price_usd=_f(a.get("base_token_price_usd")),
            created_at=a.get("pool_created_at", ""),
            vol_24h_usd=_f(vol.get("h24")),
            txns_24h=int((h24.get("buys") or 0) + (h24.get("sells") or 0)),
        )

    @staticmethod
    def _parse_trade(chain: str, pool: str, item: dict) -> Trade | None:
        a = item.get("attributes", {})
        kind = a.get("kind", "")  # "buy" or "sell"
        ts_iso = a.get("block_timestamp", "")
        ts = _iso_to_unix(ts_iso)
        from_amt = _f(a.get("from_token_amount"))
        to_amt = _f(a.get("to_token_amount"))
        # On GeckoTerminal a trade is described from the swap's flow direction.
        # Normalize to base token perspective: side already given as buy/sell.
        if kind == "buy":
            base_amount, quote_amount = to_amt, from_amt
            price_usd = _f(a.get("price_to_in_usd"))
            price_native = _f(a.get("price_to_in_currency_token"))
        else:
            base_amount, quote_amount = from_amt, to_amt
            price_usd = _f(a.get("price_from_in_usd"))
            price_native = _f(a.get("price_from_in_currency_token"))
        return Trade(
            chain=chain,
            pool=pool,
            tx_hash=a.get("tx_hash", ""),
            block=int(a.get("block_number") or 0),
            ts=ts,
            wallet=a.get("tx_from_address", ""),
            side=kind,
            base_amount=base_amount,
            quote_amount=quote_amount,
            price_usd=price_usd,
            volume_usd=_f(a.get("volume_in_usd")),
            price_native=price_native,
        )


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _iso_to_unix(s: str) -> int:
    if not s:
        return 0
    # "2026-06-27T22:15:25Z"
    try:
        from datetime import datetime, timezone
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0
