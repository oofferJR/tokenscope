"""Balance-diff swap parser — reconstruct a Trade from a raw getTransaction.

Venue-agnostic: instead of decoding each AMM's instruction layout (pump.fun,
Raydium, Orca, Meteora, ...), we read the net token-balance changes the
transaction actually produced. The trader is the fee payer; the pool is the
counterparty. We take base size from the trader's delta (for direction) and
quote size from the *pool's* vault delta (exact, free of wrap/rent/fee noise),
with trader-side and native-SOL fallbacks.

This works for any DEX and any router, which is exactly what you want when
rebuilding OHLCV for arbitrary shitcoins.
"""
from __future__ import annotations

from ..models import Trade

WSOL = "So11111111111111111111111111111111111111112"
STABLES = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
}
QUOTE_MINTS = [WSOL] + list(STABLES)


def _fee_payer(tx: dict) -> str:
    msg = tx.get("transaction", {}).get("message", {})
    keys = msg.get("accountKeys", [])
    if keys and isinstance(keys[0], dict):
        for k in keys:
            if k.get("signer"):
                return k.get("pubkey", "")
        return keys[0].get("pubkey", "")
    return keys[0] if keys else ""


def _account_keys(tx: dict) -> list[str]:
    keys = tx.get("transaction", {}).get("message", {}).get("accountKeys", [])
    if keys and isinstance(keys[0], dict):
        return [k.get("pubkey", "") for k in keys]
    return list(keys)


def _ui_amount(bal: dict | None) -> float:
    """Token amount from a balance entry. Prefer the raw integer (always present,
    exact); fall back to uiAmount. uiAmount is often null on public RPCs, which
    silently zeroed every delta before this fix."""
    if not bal:
        return 0.0
    ta = bal.get("uiTokenAmount", {}) or {}
    raw, dec = ta.get("amount"), ta.get("decimals")
    if raw is not None and dec is not None:
        try:
            return int(raw) / (10 ** int(dec))
        except (ValueError, TypeError):
            pass
    return float(ta.get("uiAmount") or 0.0)


def _token_deltas(meta: dict) -> dict[tuple[str, str], float]:
    """(owner, mint) -> net token-amount change across the tx."""
    pre = {b["accountIndex"]: b for b in (meta.get("preTokenBalances") or [])}
    post = {b["accountIndex"]: b for b in (meta.get("postTokenBalances") or [])}
    deltas: dict[tuple[str, str], float] = {}
    for i in set(pre) | set(post):
        p, q = pre.get(i), post.get(i)
        info = q or p
        key = (info.get("owner", ""), info.get("mint", ""))
        deltas[key] = deltas.get(key, 0.0) + (_ui_amount(q) - _ui_amount(p))
    return deltas


def _native_delta(tx: dict, meta: dict, owner: str) -> float:
    keys = _account_keys(tx)
    if owner not in keys:
        return 0.0
    idx = keys.index(owner)
    pre = meta.get("preBalances") or []
    post = meta.get("postBalances") or []
    if idx >= len(pre) or idx >= len(post):
        return 0.0
    return (post[idx] - pre[idx]) / 1e9  # includes tx fee (small)


def _native_counterparty_delta(tx: dict, meta: dict, fee_payer: str) -> float:
    """Largest native-SOL lamport move among accounts OTHER than the fee payer —
    i.e. the pool/curve vault. Unlike the fee payer's delta this is free of tx fee,
    priority fee and ATA rent, so the implied price isn't inflated on pump.fun."""
    keys = _account_keys(tx)
    pre = meta.get("preBalances") or []
    post = meta.get("postBalances") or []
    best = 0.0
    for i, k in enumerate(keys):
        if k == fee_payer or i >= len(pre) or i >= len(post):
            continue
        d = (post[i] - pre[i]) / 1e9
        if abs(d) > abs(best):
            best = d
    return best


def _best_other_owner_delta(deltas, mint, fee_payer):
    """Largest |delta| for `mint` held by someone other than the trader = pool vault."""
    best = 0.0
    for (owner, m), d in deltas.items():
        if m == mint and owner != fee_payer and abs(d) > abs(best):
            best = d
    return best


def parse_swap(tx: dict, base_mint: str | None, sol_price_usd: float,
               pool: str = "") -> Trade | None:
    if not tx:
        return None
    meta = tx.get("meta") or {}
    if meta.get("err"):
        return None  # failed tx — never happened economically

    fp = _fee_payer(tx)
    deltas = _token_deltas(meta)

    # base_mint=None -> infer it (largest non-quote token moved) so pool logging
    # works without pre-resolving which token a pool trades.
    if base_mint is None:
        by_mint: dict[str, float] = {}
        for (o, m), d in deltas.items():
            if m and m not in QUOTE_MINTS:
                by_mint[m] = by_mint.get(m, 0.0) + abs(d)
        if not by_mint:
            return None
        base_mint = max(by_mint, key=by_mint.get)

    # --- base size + direction (trader's own delta drives the side) ---
    trader_base = deltas.get((fp, base_mint), 0.0)
    pool_base = _best_other_owner_delta(deltas, base_mint, fp)
    if abs(trader_base) < 1e-12 and abs(pool_base) < 1e-12:
        return None
    if abs(trader_base) >= 1e-12:
        side = "buy" if trader_base > 0 else "sell"
    else:
        side = "buy" if pool_base < 0 else "sell"  # pool loses base when trader buys
    base_amount = abs(pool_base) if abs(pool_base) > 1e-12 else abs(trader_base)
    if base_amount <= 0:
        return None

    # --- quote size: pool vault first, then trader token, then native SOL ---
    quote_mint = WSOL
    quote_amount = 0.0
    for qm in QUOTE_MINTS:
        d = _best_other_owner_delta(deltas, qm, fp)
        if abs(d) > abs(quote_amount):
            quote_amount, quote_mint = d, qm
    if abs(quote_amount) < 1e-12:
        for qm in QUOTE_MINTS:
            d = deltas.get((fp, qm), 0.0)
            if abs(d) > abs(quote_amount):
                quote_amount, quote_mint = d, qm
    if abs(quote_amount) < 1e-12:
        # prefer the counterparty (pool vault) native delta — no fee/rent noise;
        # fall back to the fee payer only if no other account moved SOL.
        cp = _native_counterparty_delta(tx, meta, fp)
        quote_amount = cp if abs(cp) > 1e-12 else _native_delta(tx, meta, fp)
        quote_mint = WSOL
    quote_abs = abs(quote_amount)
    if quote_abs <= 0:
        return None

    price_native = quote_abs / base_amount  # quote per base
    if quote_mint == WSOL:
        price_usd = price_native * sol_price_usd
        volume_usd = quote_abs * sol_price_usd
    else:  # stablecoin quote -> already USD
        price_usd = price_native
        volume_usd = quote_abs

    sig = tx.get("transaction", {}).get("signatures", [""])[0]
    return Trade(
        chain="solana", pool=pool, tx_hash=sig,
        block=int(tx.get("slot") or 0), ts=int(tx.get("blockTime") or 0),
        wallet=fp, side=side, base_amount=base_amount, quote_amount=quote_abs,
        price_usd=price_usd, volume_usd=volume_usd, price_native=price_native,
        mint=base_mint,
    )


def parse_wallet_swap(tx: dict, wallet: str, sol_price_usd: float,
                      base_mint: str | None = None) -> Trade | None:
    """Like parse_swap but attributes the trade to a SPECIFIC wallet, not the fee
    payer — required because gasless/relayer txs have a different fee payer. Infers
    which token the wallet traded (its largest non-quote delta) unless base_mint given."""
    if not tx:
        return None
    meta = tx.get("meta") or {}
    if meta.get("err"):
        return None
    deltas = _token_deltas(meta)
    if base_mint:
        mint = base_mint
        base_delta = deltas.get((wallet, base_mint), 0.0)
    else:
        cand = [(m, d) for (o, m), d in deltas.items()
                if o == wallet and m not in QUOTE_MINTS and abs(d) > 1e-9]
        if not cand:
            return None
        mint, base_delta = max(cand, key=lambda x: abs(x[1]))
    if abs(base_delta) < 1e-12:
        return None
    side = "buy" if base_delta > 0 else "sell"
    base_amount = abs(base_delta)

    quote_amount, quote_mint = 0.0, WSOL
    for qm in QUOTE_MINTS:
        d = deltas.get((wallet, qm), 0.0)
        if abs(d) > abs(quote_amount):
            quote_amount, quote_mint = d, qm
    if abs(quote_amount) < 1e-12:
        quote_amount = _native_delta(tx, meta, wallet)
        quote_mint = WSOL
    quote_abs = abs(quote_amount)
    if quote_abs <= 0:
        return None

    price_native = quote_abs / base_amount
    if quote_mint == WSOL:
        price_usd, volume_usd = price_native * sol_price_usd, quote_abs * sol_price_usd
    else:
        price_usd, volume_usd = price_native, quote_abs
    sig = tx.get("transaction", {}).get("signatures", [""])[0]
    return Trade(
        chain="solana", pool="", tx_hash=sig, block=int(tx.get("slot") or 0),
        ts=int(tx.get("blockTime") or 0), wallet=wallet, side=side,
        base_amount=base_amount, quote_amount=quote_abs, price_usd=price_usd,
        volume_usd=volume_usd, price_native=price_native, mint=mint,
    )
