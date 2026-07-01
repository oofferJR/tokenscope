"""Runtime config / key discovery.

Keys are NEVER stored in this repo. They're read at runtime from (in order):
  1. process environment
  2. ./.env  (cwd)
  3. <Downloads>/tokenscope/.env
  4. <Downloads>/memequant/.env   <- reuses your existing free-tier keys

So if memequant already has HELIUS_API_KEY / ALCHEMY_API_KEY, tokenscope picks
them up automatically and upgrades from the (blocked) public RPC to a real one.
"""
from __future__ import annotations

import os
from pathlib import Path

_CACHE: dict[str, str] = {}
_LOADED = False


def _parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except (FileNotFoundError, OSError):
        pass
    return out


def _candidates() -> list[Path]:
    here = Path(__file__).resolve()
    downloads = here.parents[2]  # .../Downloads/tokenscope/tokenscope/config.py -> Downloads
    return [
        Path.cwd() / ".env",
        downloads / "tokenscope" / ".env",
        downloads / "memequant" / ".env",
    ]


def _ensure_loaded() -> None:
    global _LOADED
    if _LOADED:
        return
    merged: dict[str, str] = {}
    for f in _candidates():
        for k, v in _parse_env(f).items():
            if v:  # don't let empty values shadow a populated one
                merged.setdefault(k, v)
    _CACHE.update(merged)
    _LOADED = True


def get_key(name: str, default: str | None = None) -> str | None:
    if os.environ.get(name):
        return os.environ[name]
    _ensure_loaded()
    return _CACHE.get(name, default)


def helius_rpc_url() -> str | None:
    k = get_key("HELIUS_API_KEY")
    return f"https://mainnet.helius-rpc.com/?api-key={k}" if k else None


def alchemy_sol_rpc_url() -> str | None:
    k = get_key("ALCHEMY_API_KEY")
    return f"https://solana-mainnet.g.alchemy.com/v2/{k}" if k else None


PUBLIC_SOL_RPC = "https://api.mainnet-beta.solana.com"
PUBLICNODE_SOL_RPC = "https://solana-rpc.publicnode.com"  # no-key, serves sigs/tx (NOT token-account calls)


def solana_account_endpoints() -> list[str]:
    """Pool for ACCOUNT methods (getTokenAccountsByOwner/getProgramAccounts/
    getMultipleAccounts/getTokenLargestAccounts/getAccountInfo). PublicNode blocks
    these (programId filter), so it's excluded. Helius free key is data-dead → not
    in the default pool (still available via helius_rpc_url() for an opt-in key)."""
    eps: list[str] = []
    if alchemy_sol_rpc_url():
        eps.append(alchemy_sol_rpc_url())
    eps.append(PUBLIC_SOL_RPC)
    return eps


def solana_sig_endpoints() -> list[str]:
    """Pool for getSignaturesForAddress/getTransaction. PublicNode first (best
    no-key burst throughput, saves Alchemy compute units), then Alchemy, then public."""
    eps = [PUBLICNODE_SOL_RPC]
    if alchemy_sol_rpc_url():
        eps.append(alchemy_sol_rpc_url())
    eps.append(PUBLIC_SOL_RPC)
    return eps


def solana_rpc_endpoints() -> list[str]:
    """Back-compat: the account pool."""
    return solana_account_endpoints()


def best_solana_rpc() -> str:
    return solana_account_endpoints()[0]


# Public EVM JSON-RPC endpoints (free, no key), in failover order. The first that
# answers wins. getLogs support varies wildly across free nodes (publicnode 403s
# it, 1rpc caps at 50 blocks), so getLogs-friendly nodes are listed first.
EVM_RPC = {
    "ethereum": ["https://eth.drpc.org", "https://ethereum-rpc.publicnode.com", "https://rpc.ankr.com/eth"],
    "base": ["https://mainnet.base.org", "https://base.drpc.org", "https://base-rpc.publicnode.com"],
    "bsc": ["https://bsc.drpc.org", "https://bsc-dataseed.bnbchain.org", "https://bsc-rpc.publicnode.com"],
    "arbitrum": ["https://arbitrum.drpc.org", "https://arb1.arbitrum.io/rpc"],
    "polygon": ["https://polygon.drpc.org", "https://polygon-rpc.com"],
    "avalanche": ["https://avalanche.drpc.org", "https://avalanche-c-chain-rpc.publicnode.com"],
    "blast": ["https://blast.drpc.org", "https://blast-rpc.publicnode.com"],
}


def evm_rpc_urls(chain: str) -> list[str]:
    return EVM_RPC.get(chain, [])


def evm_rpc_url(chain: str) -> str | None:
    urls = evm_rpc_urls(chain)
    return urls[0] if urls else None


def rpc_provider_name(url: str) -> str:
    if "helius" in url:
        return "helius"
    if "alchemy" in url:
        return "alchemy"
    if "mainnet-beta" in url:
        return "public"
    return "custom"


def sanitize_url(url: str) -> str:
    """Strip api keys before any url touches logs/errors."""
    import re
    url = re.sub(r"api-key=[^&\s]+", "api-key=***", url)
    url = re.sub(r"/v2/[^/?\s]+", "/v2/***", url)
    return url
