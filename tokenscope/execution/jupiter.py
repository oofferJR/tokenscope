"""Jupiter aggregator client (free lite-api, no key).

Quote + build-swap-transaction. Quote is the real, all-routes fill estimate
(better than any single-pool model because Jupiter splits across venues). The
build step returns a serialized tx for the engine to sign — it does NOT send.
"""
from __future__ import annotations

from ..http import Http

BASE = "https://lite-api.jup.ag/swap/v1"  # free tier, no API key

WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


class Jupiter:
    def __init__(self, rate_per_sec: float = 4.0):
        self.http = Http(rate_per_sec)

    def quote(self, input_mint: str, output_mint: str, amount_raw: int,
              slippage_bps: int = 50, only_direct: bool = False) -> dict | None:
        return self.http.get_json(f"{BASE}/quote", params={
            "inputMint": input_mint, "outputMint": output_mint,
            "amount": int(amount_raw), "slippageBps": slippage_bps,
            "onlyDirectRoutes": str(only_direct).lower(),
            "restrictIntermediateTokens": "true",
        })

    def swap_tx(self, quote: dict, user_pubkey: str,
                priority_lamports: int | str = "auto") -> dict | None:
        """Returns {'swapTransaction': <base64 v0 tx>, ...}. Caller signs + sends."""
        return self.http.post_json(f"{BASE}/swap", {
            "quoteResponse": quote,
            "userPublicKey": user_pubkey,
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": priority_lamports,
        })
