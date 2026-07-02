"""pump.fun frontend API (free) — creator/dev wallet + token metadata.

The one free source for the *creator* of a pump.fun token, which we need for the
GMGN-style "dev holds X%" check. Returns {} for non-pump tokens.
"""
from __future__ import annotations

from ..http import Http

BASE = "https://frontend-api-v3.pump.fun"


class PumpFun:
    def __init__(self, rate_per_sec: float = 3.0):
        self.http = Http(rate_per_sec, headers={
            "accept": "application/json",
            "user-agent": "Mozilla/5.0 (tokenscope)",
        })

    def coin(self, mint: str) -> dict:
        try:
            d = self.http.get_json(f"{BASE}/coins/{mint}", ttl=120)
        except Exception:
            return {}
        return d or {}

    def coins(self, complete: bool = False, sort: str = "market_cap",
              order: str = "DESC", limit: int = 100, offset: int = 0) -> list[dict]:
        """Pump.fun coin list — complete=False sorted by market_cap = 'final stretch';
        complete=True = migrated. Rows carry real_token_reserves (for migration %),
        usd_market_cap, image_uri, creator, created_timestamp."""
        try:
            d = self.http.get_json(f"{BASE}/coins", params={
                "complete": str(complete).lower(), "sort": sort, "order": order,
                "limit": limit, "offset": offset, "includeNsfw": "false"}, ttl=6)
        except Exception:
            return []
        return d if isinstance(d, list) else []
