"""Chain + timeframe normalization shared by all sources.

Internal chain ids are the canonical names used across the codebase. Each source
maps them to whatever that API expects.
"""
from __future__ import annotations

# internal chain id -> GeckoTerminal network slug
GT_NETWORK = {
    "solana": "solana",
    "ethereum": "eth",
    "base": "base",
    "bsc": "bsc",
    "arbitrum": "arbitrum",
    "polygon": "polygon_pos",
    "avalanche": "avax",
    "blast": "blast",
}

# internal chain id -> DexScreener chainId
DS_CHAIN = {
    "solana": "solana",
    "ethereum": "ethereum",
    "base": "base",
    "bsc": "bsc",
    "arbitrum": "arbitrum",
    "polygon": "polygon",
    "avalanche": "avalanche",
    "blast": "blast",
}

# DexScreener chainId -> internal (reverse, for auto-detect)
DS_TO_INTERNAL = {v: k for k, v in DS_CHAIN.items()}

EVM_CHAINS = {"ethereum", "base", "bsc", "arbitrum", "polygon", "avalanche", "blast"}

# tf string -> (geckoterminal timeframe, aggregate, seconds)
TIMEFRAMES = {
    "1m": ("minute", 1, 60),
    "5m": ("minute", 5, 300),
    "15m": ("minute", 15, 900),
    "1h": ("hour", 1, 3600),
    "4h": ("hour", 4, 14400),
    "12h": ("hour", 12, 43200),
    "1d": ("day", 1, 86400),
}


def is_evm_address(a: str) -> bool:
    return a.startswith("0x") and len(a) == 42


def is_solana_address(a: str) -> bool:
    return (not a.startswith("0x")) and 32 <= len(a) <= 44


def guess_chain(address: str) -> str | None:
    """Best-effort chain family from address format alone (EVM is multi-chain so
    we can only narrow to 'an evm chain' here; resolve.py disambiguates via API)."""
    if is_evm_address(address):
        return None  # could be any EVM chain; needs API lookup
    if is_solana_address(address):
        return "solana"
    return None


def tf_seconds(tf: str) -> int:
    if tf not in TIMEFRAMES:
        raise ValueError(f"unknown timeframe {tf!r}; choose from {list(TIMEFRAMES)}")
    return TIMEFRAMES[tf][2]
