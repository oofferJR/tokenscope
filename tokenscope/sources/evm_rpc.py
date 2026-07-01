"""EVM JSON-RPC reads via eth_call (free public endpoints).

Just enough ABI to read what slippage modeling needs from a Uniswap-v3-style
pool: slot0 (sqrtPriceX96), liquidity (active L), token0/token1, fee, and ERC20
decimals. No web3 dependency — selectors + minimal hand decoding.
"""
from __future__ import annotations

from .. import config
from ..http import Http

# function selectors (first 4 bytes of keccak256(signature))
SEL = {
    "slot0": "0x3850c7bd",
    "liquidity": "0x1a686502",
    "token0": "0x0dfe1681",
    "token1": "0xd21220a7",
    "fee": "0xddca3f43",
    "decimals": "0x313ce567",
    "symbol": "0x95d89b41",
    "totalSupply": "0x18160ddc",
}

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO_ADDR = "0x0000000000000000000000000000000000000000"


class EvmRPC:
    def __init__(self, chain: str, rate_per_sec: float = 6.0):
        self.chain = chain
        self.urls = config.evm_rpc_urls(chain)
        if not self.urls:
            raise ValueError(f"no public EVM RPC configured for {chain!r}")
        self.active: str | None = None
        self.http = Http(rate_per_sec)

    def _post(self, payload: dict) -> dict:
        """POST with endpoint failover. Endpoint-capability errors (403, method
        not supported, block-range caps) advance to the next node; genuine
        contract/RPC errors are returned for the caller to handle."""
        order = ([self.active] if self.active else []) + [u for u in self.urls if u != self.active]
        last_err = None
        for u in order:
            try:
                res = self.http.post_json(u, payload)
                if isinstance(res, dict) and "error" in res:
                    msg = str(res["error"].get("message", "")).lower()
                    if any(s in msg for s in ("not supported", "forbidden", "limited to",
                                              "range", "too many", "exceed")):
                        last_err = RuntimeError(res["error"].get("message", res["error"]))
                        continue
                    self.active = u
                    return res
                self.active = u
                return res or {}
            except Exception as e:  # noqa: BLE001 (403 etc.) -> next endpoint
                last_err = e
        if last_err:
            raise last_err
        return {}

    def _eth_call(self, to: str, data: str) -> str:
        res = self._post({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                          "params": [{"to": to, "data": data}, "latest"]})
        if "error" in res:
            raise RuntimeError(f"eth_call {data[:10]}: {res['error'].get('message', res['error'])}")
        return res.get("result", "0x")

    @staticmethod
    def _words(hexstr: str) -> list[str]:
        h = hexstr[2:] if hexstr.startswith("0x") else hexstr
        return [h[i:i + 64] for i in range(0, len(h), 64)]

    def _uint(self, to: str, sel: str) -> int:
        r = self._eth_call(to, sel)
        return int(r, 16) if r and r != "0x" else 0

    def _addr(self, to: str, sel: str) -> str:
        r = self._eth_call(to, sel)
        w = self._words(r)
        return "0x" + w[0][24:] if w else ""

    # --- Uniswap v3 pool reads ---
    def slot0(self, pool: str) -> dict:
        w = self._words(self._eth_call(pool, SEL["slot0"]))
        if not w:
            return {}
        sqrt_price_x96 = int(w[0], 16)
        tick_raw = int(w[1], 16)
        if tick_raw >= 2 ** 255:  # signed int24 packed in 32 bytes
            tick_raw -= 2 ** 256
        return {"sqrtPriceX96": sqrt_price_x96, "tick": tick_raw}

    def liquidity(self, pool: str) -> int:
        return self._uint(pool, SEL["liquidity"])

    def fee(self, pool: str) -> int:
        return self._uint(pool, SEL["fee"])  # in hundredths of a bip (e.g. 3000 = 0.3%)

    def token0(self, pool: str) -> str:
        return self._addr(pool, SEL["token0"])

    def token1(self, pool: str) -> str:
        return self._addr(pool, SEL["token1"])

    def decimals(self, token: str) -> int:
        return self._uint(token, SEL["decimals"])

    def total_supply(self, token: str) -> int:
        return self._uint(token, SEL["totalSupply"])

    # --- holder reconstruction from Transfer logs ---
    def block_number(self) -> int:
        res = self._post({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})
        return int(res.get("result", "0x0"), 16)

    def get_logs(self, address: str, topics: list, from_block: int, to_block: int) -> list:
        res = self._post({"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
            "params": [{"address": address, "topics": topics,
                        "fromBlock": hex(from_block), "toBlock": hex(to_block)}]})
        if "error" in res:
            raise RuntimeError(res["error"].get("message", res["error"]))
        return res.get("result", [])

    def holders_from_transfers(self, token: str, from_block: int, to_block: int | None = None,
                               chunk: int = 50_000, max_logs: int = 300_000, progress=None) -> dict:
        """Rebuild balances by replaying Transfer logs. Accurate from token genesis;
        from a recent block it's a net-flow approximation. Public RPCs cap getLogs,
        so we chunk and halve on range errors, with a hard log cap."""
        from collections import defaultdict
        dec = self.decimals(token)
        if to_block is None:
            to_block = self.block_number()
        bal: dict[str, int] = defaultdict(int)
        seen = 0
        capped = False
        gaps: list[tuple[int, int]] = []
        b = from_block
        while b <= to_block:
            end = min(b + chunk - 1, to_block)
            try:
                logs = self.get_logs(token, [TRANSFER_TOPIC], b, end)
            except Exception:
                if chunk > 2_000:
                    chunk //= 2
                    continue
                gaps.append((b, end))  # slice unrecoverable — record the hole
                b = end + 1
                continue
            for lg in logs:
                tp = lg.get("topics", [])
                if len(tp) < 3:
                    continue
                frm = "0x" + tp[1][26:]
                to = "0x" + tp[2][26:]
                data = lg.get("data", "0x")
                v = int(data, 16) if data and data != "0x" else 0
                bal[frm] -= v
                bal[to] += v
                seen += 1
            if progress:
                progress(end, seen)
            b = end + 1
            if seen >= max_logs:
                capped = True
                break
        holders = [(a, amt / (10 ** dec)) for a, amt in bal.items()
                   if amt > 0 and a != ZERO_ADDR]
        holders.sort(key=lambda x: -x[1])
        try:
            supply = self.total_supply(token) / (10 ** dec)
        except Exception:
            supply = 0.0  # % column just shows 0; non-fatal
        return {"holders": holders, "total": len(holders), "logs_seen": seen,
                "capped": capped, "partial": bool(gaps), "gaps": gaps,
                "supply": supply, "range": (from_block, to_block)}

    def v3_pool_state(self, pool: str) -> dict:
        """Everything amm_v3 needs in one shot."""
        s = self.slot0(pool)
        t0, t1 = self.token0(pool), self.token1(pool)
        return {
            "pool": pool,
            "sqrtPriceX96": s.get("sqrtPriceX96", 0),
            "tick": s.get("tick", 0),
            "liquidity": self.liquidity(pool),
            "fee": self.fee(pool),
            "token0": t0,
            "token1": t1,
            "dec0": self.decimals(t0) if t0 else 18,
            "dec1": self.decimals(t1) if t1 else 18,
        }
