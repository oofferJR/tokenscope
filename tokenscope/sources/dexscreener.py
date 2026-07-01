"""DexScreener source — free, no key, Solana + EVM.

Used for: cross-chain token auto-detection, current price, and crucially the live
pool reserves (liquidity.base / liquidity.quote) that feed the slippage model.
"""
from __future__ import annotations

from ..chains import DS_CHAIN, DS_TO_INTERNAL
from ..http import Http
from ..models import Reserves

BASE = "https://api.dexscreener.com"


class DexScreener:
    def __init__(self, rate_per_sec: float = 4.0):
        self.http = Http(rate_per_sec)

    def token_pairs(self, token_address: str) -> list[dict]:
        """All pairs for a token across every chain DexScreener indexes."""
        url = f"{BASE}/latest/dex/tokens/{token_address}"
        data = self.http.get_json(url, ttl=20)  # reused by reserves, token_meta, detect_chain
        if not data:
            return []
        return data.get("pairs") or []

    def search(self, query: str) -> list[dict]:
        url = f"{BASE}/latest/dex/search"
        data = self.http.get_json(url, params={"q": query}, ttl=30)
        if not data:
            return []
        return data.get("pairs") or []

    def token_meta(self, chain: str, token_address: str, pairs: list[dict] | None = None) -> dict:
        """Socials, websites, logo, price-change — the GMGN/Photon metadata block."""
        p = self.best_pair(chain, token_address, pairs)
        if not p:
            return {}
        info = p.get("info") or {}
        bt = p.get("baseToken", {})
        return {
            "image": info.get("imageUrl"),
            "websites": info.get("websites") or [],
            "socials": info.get("socials") or [],
            "price_change": p.get("priceChange") or {},
            "created_ms": p.get("pairCreatedAt"),
            "symbol": bt.get("symbol"), "name": bt.get("name"),
        }

    def symbols(self, addresses: list[str]) -> dict:
        """{mint: symbol} for up to 30 addresses in one call — for wallet holdings."""
        if not addresses:
            return {}
        url = f"{BASE}/latest/dex/tokens/{','.join(addresses[:30])}"
        data = self.http.get_json(url, ttl=60)
        out = {}
        for p in (data or {}).get("pairs") or []:
            bt = p.get("baseToken", {})
            if bt.get("address") and bt["address"] not in out:
                out[bt["address"]] = bt.get("symbol", "")
        return out

    def boosts(self) -> list[dict]:
        """Recently boosted tokens — often fresh launches paying for visibility."""
        data = self.http.get_json(f"{BASE}/token-boosts/latest/v1")
        if not data:
            return []
        return data if isinstance(data, list) else [data]

    def detect_chain(self, token_address: str) -> tuple[str | None, list[dict]]:
        """Return (internal_chain, pairs). Chooses the chain with the most
        liquidity for this token. Disambiguates EVM addresses across chains."""
        pairs = self.token_pairs(token_address)
        if not pairs:
            return None, []
        liq_by_chain: dict[str, float] = {}
        for p in pairs:
            cid = p.get("chainId", "")
            liq_by_chain[cid] = liq_by_chain.get(cid, 0.0) + _f((p.get("liquidity") or {}).get("usd"))
        best_ds = max(liq_by_chain, key=liq_by_chain.get)
        return DS_TO_INTERNAL.get(best_ds), pairs

    def best_pair(self, chain: str, token_address: str, pairs: list[dict] | None = None) -> dict | None:
        ds_chain = DS_CHAIN.get(chain, chain)
        pairs = pairs if pairs is not None else self.token_pairs(token_address)
        candidates = [
            p for p in pairs
            if p.get("chainId") == ds_chain
            and (p.get("baseToken", {}).get("address", "").lower() == token_address.lower())
        ]
        if not candidates:
            # token might be the quote side; accept either side
            candidates = [p for p in pairs if p.get("chainId") == ds_chain]
        if not candidates:
            return None
        return max(candidates, key=lambda p: _f((p.get("liquidity") or {}).get("usd")))

    def reserves(self, chain: str, token_address: str, pairs: list[dict] | None = None) -> Reserves | None:
        p = self.best_pair(chain, token_address, pairs)
        if not p:
            return None
        liq = p.get("liquidity") or {}
        base = _f(liq.get("base"))
        quote = _f(liq.get("quote"))
        price_usd = _f(p.get("priceUsd"))
        price_native = _f(p.get("priceNative"))  # base price in quote units
        quote_price_usd = price_usd / price_native if price_native else 0.0
        return Reserves(
            chain=chain,
            pool=p.get("pairAddress", ""),
            dex=p.get("dexId", ""),
            base_symbol=p.get("baseToken", {}).get("symbol", ""),
            quote_symbol=p.get("quoteToken", {}).get("symbol", ""),
            base_reserve=base,
            quote_reserve=quote,
            price_usd=price_usd,
            quote_price_usd=quote_price_usd,
            liquidity_usd=_f(liq.get("usd")),
        )


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0
