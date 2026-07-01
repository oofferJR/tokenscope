"""FIFO realized/unrealized PnL from a wallet's trade history. Pure computation."""
from __future__ import annotations

from collections import defaultdict, deque


def fifo_pnl(trades, holdings_qty: dict, current_prices: dict) -> dict:
    """trades: list[Trade] (wallet swaps, with .mint/.side/.base_amount/.price_usd/.volume_usd/.ts).
    holdings_qty: {mint: current qty} from wallet_holdings.
    current_prices: {mint: usd price}.
    Realized = FIFO matched sells; Unrealized = held*price - remaining basis."""
    per = defaultdict(lambda: {"realized": 0.0, "buy_usd": 0.0, "sell_usd": 0.0,
                               "n": 0, "basis_incomplete": False})
    lots: dict = defaultdict(deque)  # mint -> deque([qty, cost_per_unit])
    for t in sorted(trades, key=lambda x: x.ts):
        m = t.mint
        p = per[m]
        p["n"] += 1
        if t.side == "buy":
            lots[m].append([t.base_amount, t.price_usd])
            p["buy_usd"] += t.volume_usd
        else:
            remaining = t.base_amount
            p["sell_usd"] += t.volume_usd
            while remaining > 1e-12 and lots[m]:
                lot = lots[m][0]
                take = min(remaining, lot[0])
                p["realized"] += take * (t.price_usd - lot[1])
                lot[0] -= take
                remaining -= take
                if lot[0] <= 1e-12:
                    lots[m].popleft()
            if remaining > 1e-12:  # sold more than bought in-window (airdrop / pre-window)
                p["realized"] += remaining * t.price_usd
                p["basis_incomplete"] = True

    positions = []
    total_real = total_unreal = 0.0
    for m in set(per) | set(holdings_qty):
        p = per.get(m, {"realized": 0.0, "buy_usd": 0.0, "sell_usd": 0.0, "n": 0, "basis_incomplete": False})
        held = float(holdings_qty.get(m, 0.0))
        cur = float(current_prices.get(m, 0.0))
        rem_basis = sum(q * c for q, c in lots.get(m, []))
        unreal = (held * cur - rem_basis) if held > 0 else 0.0
        total_real += p["realized"]
        total_unreal += unreal
        positions.append({
            "mint": m, "realized": round(p["realized"], 2), "unrealized": round(unreal, 2),
            "held": held, "value_usd": round(held * cur, 2), "trades": p["n"],
            "buy_usd": round(p["buy_usd"], 2), "sell_usd": round(p["sell_usd"], 2),
            "basis_incomplete": p["basis_incomplete"],
        })
    positions.sort(key=lambda x: x["realized"] + x["unrealized"], reverse=True)
    closed = [o for o in positions if o["sell_usd"] > 0]
    wins = sum(1 for o in closed if o["realized"] > 0)
    return {
        "positions": positions, "realized": round(total_real, 2),
        "unrealized": round(total_unreal, 2), "total_pnl": round(total_real + total_unreal, 2),
        "win_rate": round(wins / len(closed) * 100, 1) if closed else 0.0,
        "tokens": len(positions),
    }
