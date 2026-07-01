"""Slippage / execution modeling.

We model price impact ourselves from pool reserves rather than trusting a UI's
quote. Constant-product (x*y=k) covers the overwhelming majority of memecoin
pools: Raydium AMM v4, Raydium CPMM, pump.fun (post-migration), PumpSwap,
Uniswap v2, and v2 forks. CLMM/v3 concentrated liquidity is tick-based and needs
the tick map — flagged as a known limitation.
"""
from __future__ import annotations

from dataclasses import dataclass

from .models import Reserves


@dataclass
class Fill:
    side: str
    amount_in: float          # in the token you spend
    amount_out: float         # in the token you receive
    in_symbol: str
    out_symbol: str
    spot_price: float         # quote per base, pre-trade
    exec_price: float         # quote per base, average fill
    price_impact_pct: float   # exec vs spot, %
    new_spot_price: float     # quote per base, post-trade
    fee_paid: float           # in amount_in units
    notional_usd: float


def cp_amount_out(reserve_in: float, reserve_out: float, amount_in: float, fee: float) -> float:
    """Constant-product output for amount_in, after fee. fee e.g. 0.0025 for 0.25%."""
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0.0
    in_after_fee = amount_in * (1.0 - fee)
    return reserve_out * in_after_fee / (reserve_in + in_after_fee)


def simulate(res: Reserves, side: str, amount: float, amount_is_usd: bool = True,
             fee: float = 0.0025) -> Fill:
    """Simulate a market order against current reserves.

    side="buy"  -> spend quote, receive base.
    side="sell" -> spend base, receive quote.
    amount      -> size of the order; if amount_is_usd, it's a USD notional,
                   otherwise it's in the spent-token's native units.
    """
    side = side.lower()
    base, quote = res.base_reserve, res.quote_reserve
    spot_native = res.spot_native  # quote per base

    if side == "buy":
        # spend quote to get base
        if amount_is_usd:
            qprice = res.quote_price_usd or (res.price_usd / spot_native if spot_native else 0.0)
            amount_in = amount / qprice if qprice else 0.0
        else:
            amount_in = amount
        amount_out = cp_amount_out(quote, base, amount_in, fee)
        in_sym, out_sym = res.quote_symbol, res.base_symbol
        exec_price = amount_in / amount_out if amount_out else 0.0  # quote per base
        new_base = base - amount_out
        new_quote = quote + amount_in * (1 - fee)
    elif side == "sell":
        # spend base to get quote
        if amount_is_usd:
            amount_in = amount / res.price_usd if res.price_usd else 0.0
        else:
            amount_in = amount
        amount_out = cp_amount_out(base, quote, amount_in, fee)
        in_sym, out_sym = res.base_symbol, res.quote_symbol
        exec_price = amount_out / amount_in if amount_in else 0.0  # quote per base
        new_base = base + amount_in * (1 - fee)
        new_quote = quote - amount_out
    else:
        raise ValueError("side must be 'buy' or 'sell'")

    new_spot = new_quote / new_base if new_base else 0.0
    impact = (exec_price / spot_native - 1.0) * 100.0 if spot_native else 0.0
    qprice_usd = res.quote_price_usd or (res.price_usd / spot_native if spot_native else 0.0)
    if side == "buy":
        notional = amount_in * qprice_usd
    else:
        notional = amount_in * res.price_usd

    return Fill(
        side=side,
        amount_in=amount_in,
        amount_out=amount_out,
        in_symbol=in_sym,
        out_symbol=out_sym,
        spot_price=spot_native,
        exec_price=abs(exec_price),
        price_impact_pct=impact,
        new_spot_price=new_spot,
        fee_paid=amount_in * fee,
        notional_usd=notional,
    )


def impact_curve(res: Reserves, side: str, usd_sizes: list[float],
                 fee: float = 0.0025) -> list[Fill]:
    """Slippage curve across a list of USD order sizes — how deep can you go."""
    return [simulate(res, side, s, amount_is_usd=True, fee=fee) for s in usd_sizes]


# pump.fun bonding curve (pre-migration). Same constant-product math but against
# *virtual* reserves stored in the bonding-curve account. Defaults are the
# program's launch virtuals; pass real ones read from chain for accuracy.
PUMP_VIRTUAL_SOL = 30.0
PUMP_VIRTUAL_TOKENS = 1_073_000_000.0


def pumpfun_price(virtual_sol: float = PUMP_VIRTUAL_SOL,
                  virtual_tokens: float = PUMP_VIRTUAL_TOKENS) -> float:
    """Spot price in SOL per token on a pump.fun bonding curve."""
    return virtual_sol / virtual_tokens if virtual_tokens else 0.0
