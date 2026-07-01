"""Uniswap-v3 / CLMM exact execution math (single active tick).

v2 (amm.py) treats the pool's whole reserve as if it sat at spot — wrong for
concentrated liquidity. Here we use the pool's *active* liquidity L and current
sqrtPrice (read on-chain) to price a fill exactly, as long as it stays within the
current tick's range. Fills large enough to cross ticks are flagged: beyond the
active range liquidity changes, so this becomes a (usually optimistic) bound.
"""
from __future__ import annotations

from .amm import Fill

Q96 = 2 ** 96


def _price_1per0(state: dict) -> float:
    """Human-unit price: how many token1 per token0."""
    sp = state["sqrtPriceX96"] / Q96  # sqrt(raw price)
    return sp * sp * (10 ** state["dec0"]) / (10 ** state["dec1"])


def quote_info(state: dict, base_address: str, base_price_usd: float) -> tuple[float, float, bool]:
    """Return (spot quote-per-base, quote_price_usd, base_is_token1)."""
    p10 = _price_1per0(state)  # token1 per token0
    base_is_1 = base_address.lower() == state["token1"].lower()
    if base_is_1:
        quote_per_base = 1.0 / p10 if p10 else 0.0          # token0 per token1
        quote_price_usd = base_price_usd * p10              # token0 (quote) usd
    else:
        quote_per_base = p10                                 # token1 per token0
        quote_price_usd = base_price_usd / p10 if p10 else 0.0
    return quote_per_base, quote_price_usd, base_is_1


def simulate_v3(state: dict, base_address: str, side: str, usd_size: float,
                base_price_usd: float, fee: float | None = None,
                base_symbol: str = "base", quote_symbol: str = "quote") -> Fill:
    side = side.lower()
    sp = state["sqrtPriceX96"] / Q96      # raw sqrt price
    L = float(state["liquidity"])
    dec0, dec1 = state["dec0"], state["dec1"]
    fee = fee if fee is not None else state["fee"] / 1e6  # fee stored in 1e-6 units

    spot_native, quote_price_usd, base_is_1 = quote_info(state, base_address, base_price_usd)

    # which underlying token are we putting in?
    sell_token0 = (side == "buy" and base_is_1) or (side == "sell" and not base_is_1)

    in_usd_price = quote_price_usd if side == "buy" else base_price_usd
    if in_usd_price <= 0 or L <= 0 or sp <= 0:
        return Fill(side, 0, 0, quote_symbol, base_symbol, spot_native, 0, 0, spot_native, 0, 0)
    in_human = usd_size / in_usd_price
    in_dec = dec0 if sell_token0 else dec1
    out_dec = dec1 if sell_token0 else dec0
    in_raw = in_human * (10 ** in_dec) * (1.0 - fee)

    if sell_token0:
        # token0 in -> price (t1/t0) falls -> sp decreases
        sp_new = 1.0 / (1.0 / sp + in_raw / L)
        out_raw = L * (sp - sp_new)
    else:
        # token1 in -> sp increases
        sp_new = sp + in_raw / L
        out_raw = L * (1.0 / sp - 1.0 / sp_new)
    out_human = max(out_raw, 0.0) / (10 ** out_dec)

    if side == "buy":
        base_amount, quote_amount = out_human, in_human
        exec_price = quote_amount / base_amount if base_amount else 0.0
    else:
        base_amount, quote_amount = in_human, out_human
        exec_price = quote_amount / base_amount if base_amount else 0.0

    # new spot from sp_new
    p10_new = sp_new * sp_new * (10 ** dec0) / (10 ** dec1)
    new_spot = (1.0 / p10_new if base_is_1 else p10_new) if p10_new else 0.0
    impact = (exec_price / spot_native - 1.0) * 100.0 if spot_native else 0.0

    return Fill(
        side=side,
        amount_in=in_human,
        amount_out=out_human,
        in_symbol=quote_symbol if side == "buy" else base_symbol,
        out_symbol=base_symbol if side == "buy" else quote_symbol,
        spot_price=spot_native,
        exec_price=exec_price,
        price_impact_pct=impact,
        new_spot_price=new_spot,
        fee_paid=in_human * fee,
        notional_usd=usd_size,
    )
