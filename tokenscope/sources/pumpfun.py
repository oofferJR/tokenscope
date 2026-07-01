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
