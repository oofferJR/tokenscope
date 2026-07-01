"""Plain data models. Sources produce these; store/aggregate/amm consume them."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class TokenRef:
    chain: str
    address: str
    symbol: str = ""
    name: str = ""
    decimals: Optional[int] = None


@dataclass
class Pool:
    chain: str
    address: str
    dex: str
    base_address: str
    quote_address: str
    base_symbol: str = ""
    quote_symbol: str = ""
    reserve_usd: float = 0.0
    base_price_usd: float = 0.0
    created_at: str = ""
    vol_24h_usd: float = 0.0
    txns_24h: int = 0

    def label(self) -> str:
        return f"{self.base_symbol}/{self.quote_symbol} @ {self.dex}"


@dataclass
class Trade:
    chain: str
    pool: str
    tx_hash: str
    block: int
    ts: int  # unix seconds
    wallet: str
    side: str  # "buy" or "sell" (from the base token's perspective)
    base_amount: float
    quote_amount: float
    price_usd: float  # base token price in usd at this trade
    volume_usd: float
    price_native: float = 0.0  # base price in quote token units
    mint: str = ""  # base token mint (needed for multi-token wallet histories)

    def as_row(self) -> dict:
        return asdict(self)


@dataclass
class Candle:
    ts: int  # bucket start, unix seconds
    open: float
    high: float
    low: float
    close: float
    volume: float  # usd
    trades: int = 0

    def as_row(self) -> dict:
        return asdict(self)


@dataclass
class Holder:
    address: str       # token account or owner
    owner: str = ""    # resolved wallet owner (solana)
    amount: float = 0.0
    pct: float = 0.0
    label: str = ""    # e.g. "LP vault", "bonding curve"


@dataclass
class Reserves:
    chain: str
    pool: str
    dex: str
    base_symbol: str
    quote_symbol: str
    base_reserve: float
    quote_reserve: float
    price_usd: float = 0.0          # base price in usd
    quote_price_usd: float = 0.0    # quote token price in usd (e.g. SOL/USDC price)
    liquidity_usd: float = 0.0

    @property
    def spot_native(self) -> float:
        """quote per base (constant-product spot)."""
        return self.quote_reserve / self.base_reserve if self.base_reserve else 0.0
