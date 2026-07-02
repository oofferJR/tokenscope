"""High-level facade: resolve a token to a chain + best pool, then drive the
sources for backfill / live / slippage / holders. The CLI is a thin shell over
this; you can also import TokenScope directly in notebooks/strategies.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import config
from .aggregate import trades_to_candles
from .chains import EVM_CHAINS, guess_chain, tf_seconds
from .models import Candle, Holder, Pool, Reserves, Trade
from .parse import WSOL, parse_swap, parse_wallet_swap
from .sources import DexScreener, GeckoTerminal, SolanaRPC
from .sources.jupiter_data import JupiterData
from .sources.pumpfun import PumpFun
from .sources.solana_rpc import HolderReport

PUMP_BASELINE_RTR = 793_100_000_000_000  # pump.fun bonding-curve starting real_token_reserves


@dataclass
class Resolved:
    chain: str
    token: str
    pool: Pool
    symbol: str
    name: str


class TokenScope:
    def __init__(self, solana_rpc: str | None = None):
        self.gt = GeckoTerminal()
        self.ds = DexScreener()
        self.jup_data = JupiterData()
        if solana_rpc:
            self.sol = SolanaRPC([solana_rpc], [solana_rpc])
        else:
            self.sol = SolanaRPC()  # config method-aware pools (sig vs account)
        self.pump = PumpFun()

    # ---- resolution ----
    def resolve(self, token: str, chain: str = "auto") -> Resolved:
        if chain == "auto":
            chain = guess_chain(token) or ""
            if not chain:
                detected, _pairs = self.ds.detect_chain(token)
                if not detected:
                    raise ValueError(f"could not auto-detect chain for {token!r}; pass --chain")
                chain = detected
        pools = self.gt.find_pools(chain, token)
        if pools:
            pool = pools[0]
        else:
            # DexScreener best pair for a pool address...
            res = self.ds.reserves(chain, token)
            if res:
                pool = Pool(chain=chain, address=res.pool, dex=res.dex,
                            base_address=token, quote_address="",
                            base_symbol=res.base_symbol, quote_symbol=res.quote_symbol,
                            reserve_usd=res.liquidity_usd, base_price_usd=res.price_usd)
            elif chain == "solana":
                # ...else Jupiter (has fresh pump tokens before gecko/dexscreener index them)
                j = self.jup_data.search(token)
                if not j:
                    raise ValueError(f"no pools found for {token} on {chain}")
                fp = j.get("firstPool") or {}
                pool = Pool(chain=chain, address=fp.get("id", ""), dex=fp.get("dex", ""),
                            base_address=token, quote_address="",
                            base_symbol=j.get("symbol", ""), quote_symbol="SOL",
                            reserve_usd=j.get("liquidity") or 0.0,
                            base_price_usd=j.get("usdPrice") or 0.0,
                            created_at=j.get("createdAt") or "")
                return Resolved(chain=chain, token=token, pool=pool,
                                symbol=j.get("symbol", ""), name=j.get("name", ""))
            else:
                raise ValueError(f"no pools found for {token} on {chain}")
        info = self.gt.token_info(chain, token)
        return Resolved(chain=chain, token=token, pool=pool,
                        symbol=info.get("symbol", pool.base_symbol),
                        name=info.get("name", ""))

    # ---- backfill ----
    def backfill_candles(self, r: Resolved, tf: str = "15m", full: bool = True,
                         max_candles: int = 50_000, progress=None) -> list[Candle]:
        rows = []
        if not full and r.chain == "solana":
            rows = self.jup_data.ohlcv(r.token, tf, candles=1000)  # Jupiter primary (keyless)
        if not rows:
            if full:
                rows = self.gt.ohlcv_full(r.chain, r.pool.address, tf,
                                          max_candles=max_candles, progress=progress)
            else:
                rows = self.gt.ohlcv(r.chain, r.pool.address, tf, limit=1000)
        return [Candle(ts=int(x[0]), open=x[1], high=x[2], low=x[3],
                       close=x[4], volume=x[5]) for x in rows]

    def recent_trades(self, r: Resolved, min_usd: float = 0.0) -> list[Trade]:
        return self.gt.trades(r.chain, r.pool.address, min_usd=min_usd)

    def rebuild_candles_from_trades(self, trades: list[Trade], tf: str) -> list[Candle]:
        """The from-scratch path: OHLCV computed from raw trades we hold."""
        return trades_to_candles(trades, tf_seconds(tf))

    # ---- raw on-chain reconstruction (Solana, no 3rd-party) ----
    def sol_price_usd(self) -> float:
        info = self.gt.token_info("solana", WSOL)
        return float(info.get("price_usd") or 0.0)

    def reconstruct_trades(self, r: Resolved, pages: int = 2, before: str | None = None,
                           max_sigs: int = 3000, progress=None) -> list[Trade]:
        """Rebuild trades for a pool straight from getTransaction — the true
        from-scratch path. Pages back over signatures of the pool account."""
        if r.chain != "solana":
            raise NotImplementedError("raw reconstruction is Solana-only for now")
        sol_px = self.sol_price_usd()
        sig_rows: list[dict] = []
        cur = before
        for _ in range(pages):
            batch = self.sol.get_signatures(r.pool.address, before=cur, limit=1000)
            if not batch:
                break
            sig_rows += batch
            cur = batch[-1]["signature"]
            if progress:
                progress(len(sig_rows))
            if len(batch) < 1000 or len(sig_rows) >= max_sigs:
                break
        sigs = [s["signature"] for s in sig_rows if not s.get("err")]
        txs = self.sol.get_transactions_batch(sigs)
        trades: list[Trade] = []
        for tx in txs:
            t = parse_swap(tx, r.token, sol_px, pool=r.pool.address)
            if t:
                trades.append(t)
        trades.sort(key=lambda t: t.ts)
        return trades

    # ---- slippage / execution ----
    def reserves(self, r: Resolved) -> Reserves | None:
        res = self.ds.reserves(r.chain, r.token)
        return res

    # ---- holders ----
    def holders(self, r: Resolved, top: int = 50, blocks: int = 300_000,
                from_block: int | None = None) -> HolderReport:
        if r.chain == "solana":
            report = self.sol.holder_report(r.token, top=top)
            for h in report.holders:
                if h.owner in ("", r.pool.address) or h.address == r.pool.address:
                    h.label = "pool/vault?"
            return report
        if r.chain in EVM_CHAINS:
            from .sources.evm_rpc import EvmRPC
            rpc = EvmRPC(r.chain)
            latest = rpc.block_number()
            fb = from_block if from_block is not None else max(0, latest - blocks)
            res = rpc.holders_from_transfers(r.token, fb, latest)
            supply = res["supply"]
            if not supply:  # on-chain totalSupply is flaky; gecko is reliable
                info = self.gt.token_info(r.chain, r.token)
                ts_raw = float(info.get("total_supply") or 0)
                dec = int(info.get("decimals") or 18)
                supply = ts_raw / (10 ** dec) if ts_raw else 0.0
            # Only a genesis scan (fb==0) with no gaps/caps yields TRUE balances and
            # holder counts. Otherwise these are net-flow deltas over a window — do
            # NOT dress them up as ownership %, and don't claim a real holder count.
            approx = fb > 0
            partial = bool(res.get("partial")) or res["capped"]
            exact = (not approx) and (not partial)
            holders = [Holder(address=a, owner=a, amount=amt,
                              pct=(amt / supply * 100.0) if (exact and supply) else 0.0)
                       for a, amt in res["holders"][:top]]
            pool_addr = r.pool.address.lower()
            for h in holders:
                if h.address.lower() == pool_addr:
                    h.label = "LP pool"
            method = ("Transfer-log scan blocks "
                      f"{fb}-{latest}"
                      + (" · CAPPED at max_logs" if res["capped"] else "")
                      + (f" · {len(res['gaps'])} RPC gaps (incomplete)" if res.get("partial") else "")
                      + ("" if exact else " · NET-FLOW over window, not balances —"
                                          " use --from-block <deploy> for true holdings")
                      + (" · full from genesis" if exact else ""))
            return HolderReport(holders=holders,
                                total_holders=(res["total"] if exact else -1),
                                method=method, provider=f"{r.chain} public RPC",
                                supply=supply)
        raise NotImplementedError(f"holders not implemented for {r.chain}")

    # ---- slippage (model auto-select; shared by cli + web) ----
    def slippage_curve(self, r: Resolved, side: str, sizes: list[float], fee: float = 0.0025):
        from . import amm
        res = self.reserves(r)
        if not res:
            return None
        if r.chain in EVM_CHAINS and res.pool:
            try:
                from . import amm_v3
                from .sources.evm_rpc import EvmRPC
                st = EvmRPC(r.chain).v3_pool_state(res.pool)
                if st.get("sqrtPriceX96", 0) > 0 and st.get("liquidity", 0) > 0:
                    _, qusd, _ = amm_v3.quote_info(st, r.token, res.price_usd)
                    fills = [amm_v3.simulate_v3(st, r.token, side, s, res.price_usd,
                                                base_symbol=res.base_symbol,
                                                quote_symbol=res.quote_symbol) for s in sizes]
                    return {"model": f"v3 exact · L={st['liquidity']:.2e} · fee {st['fee']/1e4:.2f}%",
                            "spot": res.price_usd, "usd": qusd, "fills": fills,
                            "base": res.base_symbol, "quote": res.quote_symbol}
            except Exception:
                pass
        usd = res.quote_price_usd or (res.price_usd / res.spot_native if res.spot_native else 0.0)
        fills = [amm.simulate(res, side, s, amount_is_usd=True, fee=fee) for s in sizes]
        return {"model": f"v2 constant-product · liq ${res.liquidity_usd:,.0f} · fee {fee*100:.2f}%",
                "spot": res.price_usd, "usd": usd, "fills": fills,
                "base": res.base_symbol, "quote": res.quote_symbol}

    # ---- snapshot (Jupiter-first; gecko/dexscreener fallback) ----
    def snapshot(self, r: Resolved) -> dict:
        out = {"chain": r.chain, "token": r.token, "pool": r.pool.address, "dex": r.pool.dex,
               "symbol": r.symbol, "name": r.name, "created": r.pool.created_at,
               "base_symbol": r.pool.base_symbol, "quote_symbol": r.pool.quote_symbol,
               "base_reserve": 0, "quote_reserve": 0}
        j = self.jup_data.search(r.token) if r.chain == "solana" else {}
        if j:
            s = j.get("stats24h") or {}
            out.update({
                "symbol": j.get("symbol") or out["symbol"], "name": j.get("name") or out["name"],
                "price": j.get("usdPrice"), "fdv": j.get("fdv"), "mcap": j.get("mcap"),
                "liquidity": j.get("liquidity"), "holders": j.get("holderCount"),
                "vol24h": (s.get("buyVolume") or 0) + (s.get("sellVolume") or 0),
                "txns24h": int((s.get("numBuys") or 0) + (s.get("numSells") or 0)),
                "launchpad": j.get("launchpad"), "src": "jupiter",
            })
            from .features import hype_score
            h = hype_score(j)
            out.update({"hype": h["score"], "hype_band": h["band"], "organic": h["organic"]})
        else:  # fallback: gecko token_info + dexscreener reserves
            info = self.gt.token_info(r.chain, r.token)
            res = self.reserves(r)
            out.update({
                "price": (res.price_usd if res else r.pool.base_price_usd),
                "fdv": float(info.get("fdv_usd") or 0), "mcap": float(info.get("market_cap_usd") or 0),
                "liquidity": (res.liquidity_usd if res else r.pool.reserve_usd),
                "vol24h": r.pool.vol_24h_usd, "txns24h": r.pool.txns_24h,
                "base_reserve": (res.base_reserve if res else 0),
                "quote_reserve": (res.quote_reserve if res else 0), "src": "gecko",
            })
        return out

    # ---- metadata / socials (Jupiter-first) ----
    def meta(self, r: Resolved) -> dict:
        if r.chain == "solana":
            j = self.jup_data.search(r.token)
            if j:
                socials = []
                if j.get("twitter"):
                    socials.append({"type": "twitter", "url": j["twitter"]})
                if j.get("telegram"):
                    socials.append({"type": "telegram", "url": j["telegram"]})
                websites = [{"url": j["website"], "label": "website"}] if j.get("website") else []
                return {
                    "image": j.get("icon"), "websites": websites, "socials": socials,
                    "price_change": {"m5": (j.get("stats5m") or {}).get("priceChange"),
                                     "h1": (j.get("stats1h") or {}).get("priceChange"),
                                     "h6": (j.get("stats6h") or {}).get("priceChange"),
                                     "h24": (j.get("stats24h") or {}).get("priceChange")},
                    "name": j.get("name"), "symbol": j.get("symbol"),
                    "supply": float(j.get("totalSupply") or 0), "decimals": j.get("decimals"),
                    "created": j.get("createdAt") or r.pool.created_at,
                }
        m = self.ds.token_meta(r.chain, r.token)
        info = self.gt.token_info(r.chain, r.token)
        m.setdefault("name", info.get("name"))
        m.setdefault("symbol", info.get("symbol"))
        m["supply"] = float(info.get("total_supply") or 0)
        m["decimals"] = info.get("decimals")
        m["created"] = r.pool.created_at
        return m

    # ---- security (GMGN-style risk checks) ----
    def security(self, r: Resolved) -> dict:
        out = {"chain": r.chain}
        if r.chain == "solana":
            sec = self.sol.mint_security(r.token)
            supply_h = sec["supply"]
            out.update({
                "mint_authority": sec["mint_authority"],
                "freeze_authority": sec["freeze_authority"],
                "mint_renounced": sec["mint_authority"] is None,
                "freeze_renounced": sec["freeze_authority"] is None,
                "token2022_risk": sec.get("token2022_risk"),
            })
            try:
                rep = self.sol.holder_report(r.token, top=20)
                pool = r.pool.address
                nonpool = [h for h in rep.holders
                           if h.owner not in ("", pool) and h.address != pool][:10]
                out["top10_pct"] = round(sum(h.pct for h in nonpool), 2)
            except Exception:
                pass
            # dev / creator holdings (pump.fun)
            try:
                coin = self.pump.coin(r.token)
                creator = coin.get("creator")
                if creator:
                    out["dev_wallet"] = creator
                    bal = self.sol.wallet_token_balance(creator, r.token)
                    out["dev_pct"] = round(bal / supply_h * 100.0, 2) if supply_h else None
                # migration / bonding-curve progress (Axiom-style)
                if coin.get("complete"):
                    out["migration_pct"], out["graduated"] = 100.0, True
                else:
                    mp = self._migration_pct(coin.get("real_token_reserves"))
                    if mp is not None:
                        out["migration_pct"], out["graduated"] = mp, False
            except Exception:
                pass
            # organic score + serial-rugger (Jupiter audit) + social authenticity
            try:
                j = self.jup_data.search(r.token)
                if j:
                    a = j.get("audit") or {}
                    dm, dmig = a.get("devMints"), a.get("devMigrations")
                    out["organic_score"] = j.get("organicScore")
                    out["organic_label"] = j.get("organicScoreLabel")
                    out["dev_mints"], out["dev_migrations"] = dm, dmig
                    if dm and dm > 50 and (dmig or 0) / dm < 0.30:
                        out["serial_rugger"] = True  # token factory, low graduation ratio
                    from .sources.social_check import check_socials
                    coin = self.pump.coin(r.token)  # cached
                    out["socials"] = check_socials(j.get("twitter"), j.get("website"),
                                                   j.get("telegram"),
                                                   pump_twitter=(coin or {}).get("twitter"))
            except Exception:
                pass
            # LP status (honest, per-dex)
            dex = (r.pool.dex or "").lower()
            if "pump" in dex:
                out["lp"] = "protocol-locked (pump)"
            elif any(d in dex for d in ("raydium", "meteora", "orca")):
                out["lp"] = "unknown (LP-mint decode needed)"
            else:
                out["lp"] = "unknown"
        else:
            out["note"] = "authority-renounce checks are Solana-only"
        return out

    def launch_analysis(self, r: Resolved, max_sigs: int = 3000) -> dict:
        """Sniper/bundle detection from the pool's genesis trades. Bounded: only
        works when the whole pool history fits in max_sigs (fresh tokens). For very
        active pools it returns available=False rather than a wrong/partial answer."""
        if r.chain != "solana":
            return {"available": False, "reason": "Solana-only"}
        sigs: list[dict] = []
        before = None
        reached = False
        while len(sigs) < max_sigs:
            batch = self.sol.get_signatures(r.pool.address, before=before, limit=1000)
            if not batch:
                reached = True
                break
            sigs += batch
            before = batch[-1]["signature"]
            if len(batch) < 1000:
                reached = True
                break
        if not reached:
            return {"available": False,
                    "reason": f"pool has >{max_sigs} txns — too active for a free launch scan"}
        sol_px = self.sol_price_usd()
        txs = self.sol.get_transactions_batch([s["signature"] for s in sigs if not s.get("err")])
        trades = [t for t in (parse_swap(tx, r.token, sol_px, pool=r.pool.address) for tx in txs) if t]
        if not trades:
            return {"available": False, "reason": "no trades reconstructed"}
        trades.sort(key=lambda t: t.ts)
        t0, slot0 = trades[0].ts, trades[0].block
        first15 = [t for t in trades if t.ts <= t0 + 15]
        snipers = {t.wallet for t in first15 if t.side == "buy"}
        bundle = {t.wallet for t in trades if t.block == slot0}
        return {
            "available": True, "launch_ts": t0,
            "sniper_wallets": len(snipers),
            "sniper_buys_15s": sum(1 for t in first15 if t.side == "buy"),
            "bundle_wallets": len(bundle), "bundle_slot": slot0,
            "total_trades": len(trades),
        }

    # ---- multi-wallet portfolio (aggregate holdings + PnL) ----
    def portfolio(self, wallets: list[str], pages: int = 1) -> dict:
        agg: dict = {}
        tot = {"total_usd": 0.0, "realized": 0.0, "unrealized": 0.0}
        per_wallet = []
        for w in wallets[:8]:
            try:
                p = self.wallet_pnl(w, pages=pages)
            except Exception:
                continue
            tot["realized"] += p["realized"]
            tot["unrealized"] += p["unrealized"]
            tot["total_usd"] += p.get("holdings_total_usd", 0) or 0
            per_wallet.append({"wallet": w, "total_usd": p.get("holdings_total_usd", 0),
                               "pnl": p["total_pnl"], "win_rate": p["win_rate"]})
            for pos in p["positions"]:
                a = agg.setdefault(pos["mint"], {"mint": pos["mint"], "symbol": pos.get("symbol", ""),
                                                 "realized": 0.0, "unrealized": 0.0, "value_usd": 0.0, "trades": 0})
                a["realized"] += pos["realized"]
                a["unrealized"] += pos["unrealized"]
                a["value_usd"] += pos["value_usd"]
                a["trades"] += pos["trades"]
                if not a["symbol"] and pos.get("symbol"):
                    a["symbol"] = pos["symbol"]
        positions = sorted(agg.values(), key=lambda x: -(x["realized"] + x["unrealized"]))
        for x in positions:
            x["realized"] = round(x["realized"], 2)
            x["unrealized"] = round(x["unrealized"], 2)
            x["value_usd"] = round(x["value_usd"], 2)
        return {"wallets": per_wallet, "positions": positions,
                "total_usd": round(tot["total_usd"], 2), "realized": round(tot["realized"], 2),
                "unrealized": round(tot["unrealized"], 2),
                "total_pnl": round(tot["realized"] + tot["unrealized"], 2)}

    # ---- pool swap logging (chain-direct, incremental) ----
    def pool_new_swaps(self, pool: str, since_sig: str | None = None,
                       max_sigs: int = 1000):
        """Swaps for a liquidity pool newer than since_sig (base mint inferred per
        tx). Returns (trades, newest_sig) — pass newest_sig back next poll to only
        pull new ones. This is complete chain data, not a capped 3rd-party feed."""
        sol_px = self.sol_price_usd()
        rows = self.sol.get_signatures(pool, until=since_sig, limit=min(max_sigs, 1000))
        if not rows:
            return [], since_sig
        newest = rows[0]["signature"]
        sigs = [r["signature"] for r in rows if not r.get("err")]
        txs = self.sol.get_transactions_batch(sigs)
        trades = [t for t in (parse_swap(tx, None, sol_px, pool=pool) for tx in txs) if t]
        trades.sort(key=lambda t: t.ts)
        return trades, newest

    # ---- wallet fetchers ----
    def wallet_holdings(self, wallet: str) -> dict:
        h = self.sol.wallet_holdings(wallet)
        mints = list(h["tokens"].keys())
        prices: dict = {}
        for i in range(0, len(mints), 50):
            prices.update(self.jup_data.price(mints[i:i + 50]))
        rows = []
        for m, amt in h["tokens"].items():
            px = float((prices.get(m) or {}).get("usdPrice") or 0)
            rows.append({"mint": m, "amount": amt, "price": px, "value_usd": round(amt * px, 2)})
        rows.sort(key=lambda x: x["value_usd"], reverse=True)
        syms = self.ds.symbols([r["mint"] for r in rows[:30]])
        for r in rows:
            r["symbol"] = syms.get(r["mint"], "")
        sol_px = self.sol_price_usd()
        sol_val = h["sol"] * sol_px
        return {"sol": round(h["sol"], 4), "sol_value_usd": round(sol_val, 2),
                "total_usd": round(sum(r["value_usd"] for r in rows) + sol_val, 2),
                "tokens": rows,
                "prices": {m: float((prices.get(m) or {}).get("usdPrice") or 0) for m in mints}}

    def wallet_trades(self, wallet: str, pages: int = 2, max_sigs: int = 1500) -> list[Trade]:
        sol_px = self.sol_price_usd()
        sig_rows: list[dict] = []
        before = None
        for _ in range(pages):
            batch = self.sol.get_signatures(wallet, before=before, limit=1000)
            if not batch:
                break
            sig_rows += batch
            before = batch[-1]["signature"]
            if len(batch) < 1000 or len(sig_rows) >= max_sigs:
                break
        sigs = [s["signature"] for s in sig_rows if not s.get("err")]
        txs = self.sol.get_transactions_batch(sigs)
        trades = [t for t in (parse_wallet_swap(tx, wallet, sol_px) for tx in txs) if t]
        trades.sort(key=lambda t: t.ts)
        return trades

    def wallet_pnl(self, wallet: str, pages: int = 2) -> dict:
        from . import wallet_pnl as wp
        hold = self.wallet_holdings(wallet)
        trades = self.wallet_trades(wallet, pages=pages)
        holdings_qty = {r["mint"]: r["amount"] for r in hold["tokens"]}
        res = wp.fifo_pnl(trades, holdings_qty, hold["prices"])
        res["holdings_total_usd"] = hold["total_usd"]
        res["sol_value_usd"] = hold["sol_value_usd"]
        syms = {r["mint"]: r.get("symbol", "") for r in hold["tokens"]}
        for p in res["positions"]:
            p["symbol"] = syms.get(p["mint"], "")
        return res

    # ---- Axiom-style Pulse radar (new / final-stretch / migrated) ----
    def _migration_pct(self, real_token_reserves):
        if real_token_reserves is None:
            return None
        try:
            rtr = float(real_token_reserves)
        except (TypeError, ValueError):
            return None
        pct = 100.0 * (PUMP_BASELINE_RTR - rtr) / PUMP_BASELINE_RTR
        return max(0.0, min(100.0, pct))

    def _card_jup(self, t: dict) -> dict:
        a = t.get("audit") or {}
        s5 = t.get("stats5m") or {}
        return {
            "id": t.get("id"), "symbol": t.get("symbol"), "name": t.get("name"), "icon": t.get("icon"),
            "mcap": t.get("mcap"), "liquidity": t.get("liquidity"), "holders": t.get("holderCount"),
            "vol5m": (s5.get("buyVolume") or 0) + (s5.get("sellVolume") or 0),
            "created": t.get("createdAt") or (t.get("firstPool") or {}).get("createdAt"),
            "migration_pct": None, "complete": bool(t.get("graduatedPool")),
            "mint_ok": a.get("mintAuthorityDisabled"), "freeze_ok": a.get("freezeAuthorityDisabled"),
            "dev_pct": a.get("devBalancePercentage"), "top10": a.get("topHoldersPercentage"),
        }

    def _card_pump(self, c: dict, pct) -> dict:
        return {
            "id": c.get("mint"), "symbol": c.get("symbol"), "name": c.get("name"),
            "icon": c.get("image_uri"), "mcap": c.get("usd_market_cap"), "liquidity": None,
            "holders": None, "vol5m": None, "created": c.get("created_timestamp"),
            "migration_pct": pct, "complete": bool(c.get("complete")),
            "mint_ok": None, "freeze_ok": None, "dev_pct": None, "top10": None,
        }

    def pulse(self) -> dict:
        new = [self._card_jup(t) for t in self.jup_data.recent()
               if not t.get("graduatedPool") and not t.get("complete")]
        new.sort(key=lambda c: c.get("created") or "", reverse=True)
        grad = []
        for c in self.pump.coins(complete=False, sort="market_cap", order="DESC", limit=100):
            pct = self._migration_pct(c.get("real_token_reserves"))
            if pct is None or pct < 50 or pct >= 100:
                continue
            grad.append(self._card_pump(c, pct))
        grad.sort(key=lambda x: -(x["migration_pct"] or 0))
        mig = [self._card_pump(c, 100.0) for c in
               self.pump.coins(complete=True, sort="last_trade_timestamp", order="DESC", limit=40)]
        return {"new": new[:40], "graduating": grad[:40], "migrated": mig[:40]}

    def top_traders(self, mint: str, limit: int = 30) -> list[dict]:
        from .aggregate import top_traders as _tt
        return _tt(self.jup_data.trades(mint), limit=limit)

    # ---- tracked wallets live feed (delta-polled via signatures) ----
    def tracked_feed(self, wallets: list[str], cursors: dict | None = None) -> dict:
        cursors = cursors or {}
        sol_px = self.sol_price_usd()
        events, new_cursors = [], dict(cursors)
        for w in wallets[:8]:
            try:
                sigs = self.sol.get_signatures(w, until=cursors.get(w), limit=20)
                if sigs:
                    new_cursors[w] = sigs[0]["signature"]
                txs = self.sol.get_transactions_batch([s["signature"] for s in sigs if not s.get("err")])
                for tx in txs:
                    t = parse_wallet_swap(tx, w, sol_px)
                    if t:
                        events.append({"wallet": w, "ts": t.ts, "side": t.side, "mint": t.mint,
                                       "price": t.price_usd, "vol": t.volume_usd, "tx": t.tx_hash})
            except Exception:
                pass
        events.sort(key=lambda e: -e["ts"])
        mints = list({e["mint"] for e in events})
        syms = self.ds.symbols(mints) if mints else {}
        for e in events:
            e["symbol"] = syms.get(e["mint"], "")
        return {"events": events[:50], "cursors": new_cursors}

    # ---- discovery ----
    def discover(self, chain: str, kind: str = "new", limit: int = 25) -> list[Pool]:
        if kind == "trending":
            pools = self.gt.trending_pools(chain)
        else:
            pools = self.gt.new_pools(chain)
        return pools[:limit]
