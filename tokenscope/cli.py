"""tokenscope CLI.

    python -m tokenscope snapshot <token> [--chain auto]
    python -m tokenscope pools    <token> [--chain auto]
    python -m tokenscope candles  <token> [--tf 15m] [--full] [--rebuild] [--save]
    python -m tokenscope trades   <token> [--min-usd 0] [--save]
    python -m tokenscope live     <token> [--tf 1m] [--interval 5]
    python -m tokenscope slippage <token> --sizes 100,1000,10000 [--side buy]
    python -m tokenscope holders  <token>   (solana only)
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone

from rich.console import Console
from rich.live import Live
from rich.table import Table

from . import amm, store
from .aggregate import RollingAggregator
from .chains import EVM_CHAINS, tf_seconds
from .resolve import TokenScope

# Windows consoles default to cp1252 and choke on token symbols (𝕏, emoji) and
# box-drawing glyphs. Force UTF-8 so output never crashes on exotic tickers.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

console = Console()


def fmt_price(p: float) -> str:
    if p == 0:
        return "0"
    if p >= 1:
        return f"{p:,.4f}"
    if p >= 1e-4:
        return f"{p:.8f}".rstrip("0")
    return f"{p:.4e}"


def fmt_usd(v: float) -> str:
    if abs(v) >= 1_000_000:
        return f"${v/1e6:.2f}M"
    if abs(v) >= 1_000:
        return f"${v/1e3:.2f}K"
    return f"${v:,.2f}"


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _resolve(ts_client: TokenScope, args):
    with console.status(f"resolving {args.token} ({args.chain})..."):
        r = ts_client.resolve(args.token, args.chain)
    console.print(f"[bold green]✓[/] {r.symbol or '?'} [dim]{r.name}[/] on "
                  f"[cyan]{r.chain}[/] — pool [yellow]{r.pool.label()}[/] "
                  f"[dim]{r.pool.address}[/]")
    return r


def cmd_pools(client: TokenScope, args):
    chain = args.chain
    if chain == "auto":
        detected, _ = client.ds.detect_chain(args.token)
        chain = detected or "solana"
    pools = client.gt.find_pools(chain, args.token)
    if not pools:
        console.print("[red]no pools found[/]")
        return
    t = Table(title=f"pools for {args.token} on {chain}")
    for c in ("pair", "dex", "liquidity", "price", "vol 24h", "txns 24h", "address"):
        t.add_column(c)
    for p in pools[:25]:
        t.add_row(p.label(), p.dex, fmt_usd(p.reserve_usd), fmt_price(p.base_price_usd),
                  fmt_usd(p.vol_24h_usd), str(p.txns_24h), p.address)
    console.print(t)


def cmd_snapshot(client: TokenScope, args):
    r = _resolve(client, args)
    res = client.reserves(r)
    info = client.gt.token_info(r.chain, r.token)
    t = Table(show_header=False, title=f"{r.symbol} snapshot")
    t.add_row("price", fmt_price(res.price_usd if res else r.pool.base_price_usd))
    if info:
        t.add_row("fdv", fmt_usd(float(info.get("fdv_usd") or 0)))
        t.add_row("mcap", fmt_usd(float(info.get("market_cap_usd") or 0)))
        t.add_row("total supply", f"{float(info.get('total_supply') or 0):,.0f}")
    if res:
        t.add_row("liquidity", fmt_usd(res.liquidity_usd))
        t.add_row("reserves", f"{res.base_reserve:,.2f} {res.base_symbol} / "
                              f"{res.quote_reserve:,.4f} {res.quote_symbol}")
    t.add_row("pool", f"{r.pool.label()}  {r.pool.address}")
    t.add_row("created", r.pool.created_at)
    console.print(t)

    # a quick slippage taste
    out = _compute_fills(client, r, "buy", [100, 1_000, 10_000, 50_000], 0.0025)
    if out:
        fills, usd, spot, model, note, _ = out
        console.print("\n[bold]slippage (buy):[/]")
        _render_fills("buy", fills, usd, spot, model, note)


def cmd_candles(client: TokenScope, args):
    r = _resolve(client, args)
    if args.rebuild:
        console.print("[dim]rebuilding candles from raw trades (from-scratch engine)...[/]")
        trades = client.recent_trades(r, min_usd=0)
        candles = client.rebuild_candles_from_trades(trades, args.tf)
        console.print(f"[dim]rebuilt {len(candles)} candles from {len(trades)} trades[/]")
    else:
        def prog(n, oldest):
            console.print(f"[dim]  ...{n} candles, back to {fmt_ts(oldest)}[/]", end="\r")
        candles = client.backfill_candles(r, args.tf, full=args.full, progress=prog if args.full else None)
        console.print()
    if not candles:
        console.print("[red]no candles[/]")
        return
    if args.save:
        path = store.save_candles(r.chain, r.token, args.tf, candles)
        console.print(f"[green]saved[/] {len(candles)} candles -> {path}")
    _print_candles(r.symbol, args.tf, candles)


def _print_candles(symbol: str, tf: str, candles, n: int = 15):
    t = Table(title=f"{symbol} {tf} candles "
                    f"({len(candles)}, {fmt_ts(candles[0].ts)} → {fmt_ts(candles[-1].ts)})")
    for c in ("time", "open", "high", "low", "close", "vol", "n"):
        t.add_column(c)
    for c in candles[-n:]:
        t.add_row(fmt_ts(c.ts), fmt_price(c.open), fmt_price(c.high),
                  fmt_price(c.low), fmt_price(c.close), fmt_usd(c.volume),
                  str(c.trades) if c.trades else "-")
    console.print(t)


def cmd_reconstruct(client: TokenScope, args):
    r = _resolve(client, args)
    console.print("[dim]reconstructing from chain "
                  "(getSignatures → getTransaction → balance-diff parser)...[/]")
    def prog(n):
        console.print(f"[dim]  ...{n} signatures scanned[/]", end="\r")
    trades = client.reconstruct_trades(r, pages=args.pages, progress=prog)
    console.print()
    console.print(f"[green]reconstructed {len(trades)} trades[/] from chain "
                  f"[dim](rpc: {client.sol.provider})[/]")
    if not trades:
        return
    candles = client.rebuild_candles_from_trades(trades, args.tf)
    if args.save:
        store.save_trades(r.chain, r.token, trades)
        store.save_candles(r.chain, r.token, args.tf, candles)
        console.print(f"[green]saved[/] {len(trades)} trades + {len(candles)} {args.tf} candles")
    _print_candles(r.symbol, args.tf, candles)


def cmd_stream(client: TokenScope, args):
    import asyncio
    from .sources.solana_ws import stream_pool
    r = _resolve(client, args)
    if r.chain != "solana":
        console.print("[yellow]stream is Solana-only (chain-direct websocket); "
                      "use `live` for EVM tokens[/]")
        return
    console.print(f"[bold]streaming[/] {r.symbol} {args.tf} — chain-direct websocket "
                  f"(ctrl-c to stop)")
    saved: list = []

    def on_trade(t, agg):
        side = "[green]BUY [/]" if t.side == "buy" else "[red]SELL[/]"
        cur = agg.current()
        console.print(f"{fmt_ts(t.ts)} {side} {fmt_price(t.price_usd)} "
                      f"vol {fmt_usd(t.volume_usd):>9} "
                      f"[dim]| {args.tf} close {fmt_price(cur.close)} "
                      f"vol {fmt_usd(cur.volume)} n={cur.trades}[/]")
        if args.save:
            saved.append(t)

    def on_error(provider, e):
        console.print(f"[yellow]{provider} ws failed ({type(e).__name__}); trying next[/]")

    try:
        asyncio.run(stream_pool(client, r, args.tf, on_trade=on_trade, on_error=on_error,
                                stop_after=args.limit))
    except KeyboardInterrupt:
        console.print("\n[dim]stopped.[/]")
    if args.save and saved:
        store.save_trades(r.chain, r.token, saved)
        console.print(f"[green]saved {len(saved)} streamed trades[/]")


def cmd_trades(client: TokenScope, args):
    r = _resolve(client, args)
    trades = client.recent_trades(r, min_usd=args.min_usd)
    if not trades:
        console.print("[red]no trades[/]")
        return
    if args.save:
        path = store.save_trades(r.chain, r.token, trades)
        console.print(f"[green]saved[/] {len(trades)} trades -> {path}")
    t = Table(title=f"{r.symbol} recent trades ({len(trades)})")
    for c in ("time", "side", "price", "vol usd", "wallet", "tx"):
        t.add_column(c)
    for tr in trades[:30]:
        side = "[green]BUY[/]" if tr.side == "buy" else "[red]SELL[/]"
        t.add_row(fmt_ts(tr.ts), side, fmt_price(tr.price_usd), fmt_usd(tr.volume_usd),
                  tr.wallet[:6] + ".." if tr.wallet else "?", tr.tx_hash[:8] + "..")
    console.print(t)


def cmd_slippage(client: TokenScope, args):
    r = _resolve(client, args)
    sizes = [float(s) for s in args.sizes.split(",")]
    out = _compute_fills(client, r, args.side, sizes, args.fee)
    if not out:
        console.print("[red]no reserves/pool state available for slippage model[/]")
        return
    fills, usd, spot, model, note, res = out
    console.print(f"[dim]pool: {res.dex} {res.base_symbol}/{res.quote_symbol} {res.pool}[/]")
    _render_fills(args.side, fills, usd, spot, model, note)


def _compute_fills(client, r, side, sizes, fee):
    """Pick the right slippage model: exact v3 (read on-chain) for concentrated-
    liquidity EVM pools, else v2 constant-product on reserves. Returns
    (fills, usd_factor, spot_usd, model_label, note, reserves)."""
    res = client.reserves(r)
    if not res:
        return None
    if r.chain in EVM_CHAINS and res.pool:
        try:
            from .sources.evm_rpc import EvmRPC
            from . import amm_v3
            st = EvmRPC(r.chain).v3_pool_state(res.pool)
            if st.get("sqrtPriceX96", 0) > 0 and st.get("liquidity", 0) > 0:
                _, qusd, _ = amm_v3.quote_info(st, r.token, res.price_usd)
                fills = [amm_v3.simulate_v3(st, r.token, side, s, res.price_usd,
                                            base_symbol=res.base_symbol,
                                            quote_symbol=res.quote_symbol) for s in sizes]
                model = f"v3 exact · L={st['liquidity']:.2e} · fee {st['fee']/1e4:.2f}%"
                note = ("v3 single active tick — fills large enough to cross ticks "
                        "will slip MORE than shown")
                return fills, qusd, res.price_usd, model, note, res
        except Exception:
            pass  # fall back to v2
    usd = res.quote_price_usd or (res.price_usd / res.spot_native if res.spot_native else 0.0)
    fills = [amm.simulate(res, side, s, amount_is_usd=True, fee=fee) for s in sizes]
    model = f"v2 constant-product · liq {fmt_usd(res.liquidity_usd)} · fee {fee*100:.2f}%"
    return fills, usd, res.price_usd, model, "", res


def _render_fills(side, fills, usd_factor, spot_usd, model, note=""):
    t = Table(title=f"{side.upper()} slippage  [dim](spot ${fmt_price(spot_usd)} · {model})[/]")
    for c in ("order usd", "fills (out)", "avg price usd", "impact %", "new price usd"):
        t.add_column(c)
    for f in fills:
        color = "green" if abs(f.price_impact_pct) < 1 else ("yellow" if abs(f.price_impact_pct) < 5 else "red")
        t.add_row(fmt_usd(f.notional_usd), f"{f.amount_out:,.4f} {f.out_symbol}",
                  fmt_price(f.exec_price * usd_factor), f"[{color}]{f.price_impact_pct:+.2f}%[/]",
                  fmt_price(f.new_spot_price * usd_factor))
    console.print(t)
    if note:
        console.print(f"[dim]{note}[/]")


def cmd_holders(client: TokenScope, args):
    r = _resolve(client, args)
    if r.chain in EVM_CHAINS:
        console.print("[dim]scanning Transfer logs (eth_getLogs)... pass --from-block <deploy> "
                      "for exact balances[/]")
    try:
        rep = client.holders(r, top=args.top, blocks=args.blocks, from_block=args.from_block)
    except NotImplementedError as e:
        console.print(f"[yellow]{e}[/]")
        return
    console.print(f"[dim]rpc: {rep.provider} · {rep.method}[/]")
    if args.save:
        path = store.save_holders(r.chain, r.token, rep.holders)
        console.print(f"[green]saved[/] -> {path}")
    approx = "NET-FLOW" in rep.method
    total = f"{rep.total_holders:,}" if rep.total_holders >= 0 else "—"
    t = Table(title=f"{r.symbol} top holders  [dim]({total} total)[/]")
    t.add_column("#"); t.add_column("owner")
    t.add_column("net inflow" if approx else "amount")
    if not approx:
        t.add_column("pct")
    t.add_column("note")
    for i, h in enumerate(rep.holders, 1):
        row = [str(i), (h.owner or h.address)[:8] + "..", f"{h.amount:,.0f}"]
        if not approx:
            row.append(f"{h.pct:.2f}%")
        row.append(h.label)
        t.add_row(*row)
    console.print(t)
    if approx:
        console.print("[yellow]values are NET INFLOW over the scanned window, NOT balances.[/] "
                      "[dim]pass --from-block <deploy block> for true holdings + %.[/]")
    else:
        console.print(f"[dim]top {len(rep.holders)} concentration: "
                      f"{sum(h.pct for h in rep.holders):.1f}%[/]")


def cmd_backtest(client: TokenScope, args):
    r = _resolve(client, args)
    df = store.load_candles(r.chain, r.token, args.tf)
    if df.empty:
        console.print("[dim]no stored candles; fetching backfill...[/]")
        candles = client.backfill_candles(r, args.tf, full=args.full)
        if candles:
            store.save_candles(r.chain, r.token, args.tf, candles)
            df = store.load_candles(r.chain, r.token, args.tf)
    if df.empty or len(df) < 30:
        console.print(f"[red]not enough candles to backtest ({len(df)} bars; need ≥30). "
                      f"Try --full or a smaller --tf.[/]")
        return
    from . import backtest, features
    df = features.add_indicators(df)
    strategies = list(backtest.SIGNALS) if args.strategy == "all" else [args.strategy]
    t = Table(title=f"{r.symbol} {args.tf} backtest  [dim]({len(df)} bars · "
                    f"fee {args.fee_bps:.0f}bps + slip {args.slippage_bps:.0f}bps"
                    f"{' · short' if args.short else ''})[/]")
    for c in ("strategy", "return", "vs B&H", "sharpe", "max dd", "trades", "hit"):
        t.add_column(c)
    bh = 0.0
    for s in strategies:
        _bt, st = backtest.run(df, signal=s, fee_bps=args.fee_bps,
                               slippage_bps=args.slippage_bps, allow_short=args.short,
                               bar_seconds=tf_seconds(args.tf))
        bh = st["buyhold_return"]
        ret = st["total_return"]
        col = "green" if ret > 0 else "red"
        edge = ret - st["buyhold_return"]
        t.add_row(s, f"[{col}]{ret*100:+.1f}%[/]", f"{edge*100:+.1f}%",
                  f"{st['sharpe']:.2f}", f"{st['max_drawdown']*100:.1f}%",
                  str(st["trades"]), f"{st['hit_rate']*100:.0f}%")
    console.print(t)
    console.print(f"[dim]buy & hold over window: {bh*100:+.1f}%  ·  "
                  f"this is a harness — plug your own signal into backtest.SIGNALS[/]")


def cmd_live(client: TokenScope, args):
    r = _resolve(client, args)
    agg = RollingAggregator(tf_seconds(args.tf), keep=200)
    recent: list = []
    console.print(f"[bold]live[/] {r.symbol} {args.tf} candles — polling every "
                  f"{args.interval}s (ctrl-c to stop)")

    def render():
        t = Table(title=f"{r.symbol} live {args.tf}  [dim]{fmt_ts(int(time.time()))} UTC[/]")
        for c in ("time", "open", "high", "low", "close", "vol", "n"):
            t.add_column(c)
        for c in agg.series()[-12:]:
            t.add_row(fmt_ts(c.ts), fmt_price(c.open), fmt_price(c.high),
                      fmt_price(c.low), fmt_price(c.close), fmt_usd(c.volume), str(c.trades))
        return t

    try:
        with Live(render(), console=console, refresh_per_second=2) as live:
            while True:
                try:
                    trades = client.recent_trades(r, min_usd=0)
                    new = 0
                    for tr in trades:
                        if agg.push(tr):
                            new += 1
                            recent.append(tr)
                    if args.save and new:
                        store.save_trades(r.chain, r.token, trades)
                    live.update(render())
                except KeyboardInterrupt:
                    raise
                except Exception as e:  # a transient poll failure must not kill the session
                    live.console.print(f"[dim yellow]poll hiccup: {type(e).__name__}; retrying[/]")
                time.sleep(args.interval)
    except KeyboardInterrupt:
        console.print("\n[dim]stopped.[/]")
        if args.save:
            store.save_trades(r.chain, r.token, recent)
            console.print(f"[green]saved {len(recent)} trades[/]")


def _print_plan(plan):
    t = Table(title=f"{plan.side.upper()} {plan.symbol or plan.token[:6]} — Jupiter route plan")
    t.add_column("field"); t.add_column("value")
    t.add_row("spend", f"{plan.in_amount:,.6f} {plan.in_symbol}  (~{fmt_usd(plan.usd)})")
    t.add_row("receive (est)", f"{plan.out_amount:,.4f} {plan.out_symbol}")
    t.add_row("min receive", f"{plan.min_out:,.4f} {plan.out_symbol}  @ {plan.slippage_bps/100:.2f}% tol")
    t.add_row("Jupiter impact", f"{plan.price_impact_pct:.3f}%  [dim](routes all pools)[/]")
    t.add_row("our 1-pool model", f"{plan.model_impact_pct:.3f}%")
    t.add_row("route", " → ".join(plan.route) or "?")
    console.print(t)


def cmd_quote(client: TokenScope, args):
    r = _resolve(client, args)
    from .execution import ExecutionEngine
    plan = ExecutionEngine(client).plan(r, args.side, usd=args.usd,
                                        amount_tokens=args.amount, slippage_bps=args.slippage_bps)
    _print_plan(plan)


def cmd_trade(client: TokenScope, args):
    r = _resolve(client, args)
    from .execution import ExecutionEngine
    eng = ExecutionEngine(client)
    plan = eng.plan(r, args.side, usd=args.usd, amount_tokens=args.amount,
                    slippage_bps=args.slippage_bps)
    _print_plan(plan)
    res = eng.execute(plan, wallet=args.wallet, arm=args.arm)
    if res.sent:
        console.print(f"[bold green]SENT[/] — signature [cyan]{res.signature}[/]")
    else:
        console.print(f"[bold yellow]DRY RUN — nothing sent[/]  [dim]({res.reason})[/]")
        console.print("[dim]to go live: set TOKENSCOPE_WALLET=<keyfile|base58>, "
                      "export TOKENSCOPE_ARMED=1, add --arm.  kill: touch ~/.tokenscope/KILL[/]")


class _StopLogging(Exception):
    pass


def _fmt_eta(sec):
    if sec == float("inf") or sec != sec:
        return "—"
    if sec < 90:
        return f"{sec:.0f}s"
    if sec < 5400:
        return f"{sec/60:.0f}m"
    if sec < 172800:
        return f"{sec/3600:.1f}h"
    return f"{sec/86400:.1f}d"


def cmd_logger(client: TokenScope, args):
    import time as _t

    from .logstore import LogStore, StorageGuard
    chain = "solana" if args.chain == "auto" else args.chain
    pool_mode = bool(args.pools)
    pools = [p.strip() for p in args.pools.split(",") if p.strip()] if pool_mode else []
    if pool_mode:
        toks = []
    elif args.auto:
        toks = [(p.base_address, chain) for p in client.discover(chain, "trending", args.auto)]
    else:
        toks = [(t.strip(), chain) for t in args.tokens.split(",") if t.strip()]
    if not pool_mode and not toks:
        console.print("[red]nothing to log — pass --pools P1,P2 | --tokens M1,M2 | --auto N[/]")
        return
    store = LogStore(args.db)
    guard = StorageGuard(store, args.cap_gb, args.min_free_gb)
    pre = guard.should_stop()
    if pre:
        console.print(f"[red]refusing to start — {pre}[/]")
        m = guard.metrics()
        console.print(f"[dim]db {m['db_mb']:.1f}MB · free {m['disk_free_gb']:.1f}GB · "
                      f"cap {args.cap_gb}GB · floor {args.min_free_gb}GB[/]")
        store.close()
        return
    import os as _os
    from pathlib import Path as _Path
    lock = _Path(args.db + ".lock")
    if lock.exists():
        console.print(f"[red]another logger already owns {args.db} (lock present) — "
                      f"one logger per db.[/] [dim]if stale: delete {lock}[/]")
        store.close()
        return
    lock.write_text(str(_os.getpid()))
    resolved = {}
    last_sig: dict = {}
    if pool_mode:
        last_sig = {p: None for p in pools}
        console.print(f"[bold]logging swaps for {len(pools)} pools[/] (chain-direct) → {store.path}  "
                      f"[dim]cap {args.cap_gb}GB · floor {args.min_free_gb}GB free · every {args.interval}s "
                      f"(ctrl-c to stop)[/]")
    else:
        for tok, ch in toks:
            try:
                r = client.resolve(tok, ch)
                resolved[tok] = r
                store.add_token(tok, r.symbol or tok[:6], r.chain, _t.time())
            except Exception as e:
                console.print(f"[yellow]skip {tok[:8]}…: {type(e).__name__}[/]")
        if not resolved:
            console.print("[red]no tokens resolved[/]")
            store.close()
            return
        console.print(f"[bold]logging {len(resolved)} tokens[/] → {store.path}  "
                      f"[dim]cap {args.cap_gb}GB · floor {args.min_free_gb}GB free · every {args.interval}s "
                      f"(ctrl-c to stop)[/]")
    t0, b0, cycles, total_new = _t.time(), store.size_bytes(), 0, 0
    try:
        while True:
            if pool_mode:
                for p in pools:
                    try:
                        # cap per-cycle sigs so each poll stays snappy; incremental
                        # since_sig means we still catch everything across cycles.
                        trades, newest = client.pool_new_swaps(p, since_sig=last_sig.get(p), max_sigs=300)
                        if newest:
                            last_sig[p] = newest
                        total_new += store.insert_trades(p, trades)
                    except Exception as e:
                        console.print(f"[dim]· {p[:6]}…: {type(e).__name__}[/]")
                    stop = guard.should_stop()
                    if stop:
                        raise _StopLogging(stop)
            else:
                for tok, r in resolved.items():
                    try:
                        total_new += store.insert_trades(tok, client.recent_trades(r))
                        res = client.reserves(r)
                        if res:
                            store.insert_price(tok, int(_t.time()), res.price_usd,
                                               res.liquidity_usd, r.pool.vol_24h_usd)
                    except Exception as e:
                        console.print(f"[dim]· {r.symbol or tok[:6]}: {type(e).__name__}[/]")
                    stop = guard.should_stop()
                    if stop:
                        raise _StopLogging(stop)
            cycles += 1
            if args.retain_days and cycles % 50 == 0:
                rec = store.enforce_retention(args.retain_days)
                if rec > 0:
                    console.print(f"[dim]retention: reclaimed {rec/1e6:.1f}MB (>{args.retain_days}d)[/]")
            m = guard.metrics()
            rate = (store.size_bytes() - b0) / max(1.0, _t.time() - t0)
            eta = (args.cap_gb * 1e9 - store.size_bytes()) / rate if rate > 0 else float("inf")
            console.print(f"[cyan]cyc {cycles}[/]  db [bold]{m['db_mb']:.2f}MB[/] "
                          f"({m['pct_cap']:.1f}% of cap)  +{total_new} trades  "
                          f"{rate/1024:.1f} KB/s  free {m['disk_free_gb']:.1f}GB  "
                          f"eta→cap {_fmt_eta(eta)}")
            _t.sleep(args.interval)
    except (KeyboardInterrupt, _StopLogging) as e:
        console.print(f"\n[bold yellow]stopped[/] — {e if str(e) else 'ctrl-c'}")
    finally:
        store.close()
        try:
            lock.unlink()
        except OSError:
            pass
        console.print(f"[dim]inspect: tokenscope storage --db {args.db}  ·  "
                      f"delete: tokenscope storage --db {args.db} --purge[/]")


def cmd_storage(client: TokenScope, args):
    from .logstore import LogStore, StorageGuard
    store = LogStore(args.db)
    try:
        if args.purge:
            reclaimed = store.purge()
            console.print(f"[green]purged[/] — {args.db} emptied, {reclaimed/1e6:.2f} MB reclaimed")
            return
        if args.vacuum:
            try:
                store.vacuum()
                console.print("[green]vacuumed[/]")
            except Exception as e:
                console.print(f"[yellow]vacuum skipped: {e}[/]")
        if args.export:
            console.print(f"[green]exported zstd parquet → {store.export_parquet()}[/]")
        guard = StorageGuard(store, args.cap_gb, args.min_free_gb)
        m = guard.metrics()
        c = store.counts()
        t = Table(title=f"storage metrics — {args.db}")
        t.add_column("metric"); t.add_column("value")
        t.add_row("db size", f"{m['db_mb']:.2f} MB  ({m['pct_cap']:.1f}% of {m['cap_gb']}GB cap)")
        t.add_row("disk free", f"{m['disk_free_gb']:.1f} GB  (floor {m['min_free_gb']}GB)")
        t.add_row("trades logged", f"{c['trades']:,}")
        t.add_row("price snapshots", f"{c['prices']:,}")
        stop = guard.should_stop()
        t.add_row("status", f"[red]{stop}[/]" if stop else "[green]OK to log[/]")
        console.print(t)
        if c["per_token"]:
            pt = Table(title="per-token trades")
            pt.add_column("symbol"); pt.add_column("trades")
            for sym, n in c["per_token"][:20]:
                pt.add_row(sym or "?", f"{n:,}")
            console.print(pt)
    finally:
        store.close()


def cmd_wallet(client: TokenScope, args):
    w = args.wallet
    console.print(f"[dim]fetching wallet {w[:8]}… (holdings via RPC + Jupiter prices)[/]")
    hold = client.wallet_holdings(w)
    t = Table(title=f"{w[:8]}… holdings — total {fmt_usd(hold['total_usd'])}  "
                    f"[dim](SOL {hold['sol']:.3f} = {fmt_usd(hold['sol_value_usd'])})[/]")
    for c in ("symbol", "amount", "price", "value"):
        t.add_column(c)
    for r in hold["tokens"][:25]:
        t.add_row(r.get("symbol") or r["mint"][:6] + "…", f"{r['amount']:,.0f}",
                  fmt_price(r["price"]), fmt_usd(r["value_usd"]))
    console.print(t)
    if args.pnl:
        console.print("[dim]computing FIFO PnL from trade history…[/]")
        p = client.wallet_pnl(w, pages=args.pages)
        rc = "green" if p["total_pnl"] >= 0 else "red"
        console.print(f"[bold]PnL[/] realized {fmt_usd(p['realized'])} · unrealized {fmt_usd(p['unrealized'])} · "
                      f"[{rc}]total {fmt_usd(p['total_pnl'])}[/] · win-rate {p['win_rate']}% · {p['tokens']} tokens")
        pt = Table(title="top positions by PnL")
        for c in ("symbol", "realized", "unrealized", "held $", "trades"):
            pt.add_column(c)
        for pos in p["positions"][:15]:
            col = "green" if (pos["realized"] + pos["unrealized"]) >= 0 else "red"
            note = " *" if pos.get("basis_incomplete") else ""
            pt.add_row((pos.get("symbol") or pos["mint"][:6]) + note,
                       f"[{col}]{fmt_usd(pos['realized'])}[/]", fmt_usd(pos["unrealized"]),
                       fmt_usd(pos["value_usd"]), str(pos["trades"]))
        console.print(pt)
        console.print("[dim]* basis incomplete (pre-window inflow / airdrop)[/]")


def cmd_ui(client: TokenScope, args):
    from . import web
    web.serve(port=args.port)


def cmd_discover(client: TokenScope, args):
    chain = "solana" if args.chain == "auto" else args.chain
    pools = client.discover(chain, kind=args.kind, limit=args.limit)
    if not pools:
        console.print("[red]nothing found[/]")
        return
    t = Table(title=f"{args.kind} pools on {chain}")
    for c in ("pair", "dex", "created", "liquidity", "vol 24h", "txns 24h", "base address"):
        t.add_column(c)
    for p in pools:
        t.add_row(p.label(), p.dex, p.created_at[:16].replace("T", " "),
                  fmt_usd(p.reserve_usd), fmt_usd(p.vol_24h_usd), str(p.txns_24h), p.base_address)
    console.print(t)
    console.print(f"[dim]drill in:  python -m tokenscope snapshot <base address> --chain {chain}[/]")


def _coerce(v):
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    return v


def cmd_plugins(client: TokenScope, args):
    from . import plugins
    reg = plugins.all_plugins()
    for kind in ("tool", "strategy", "signal"):
        items = reg.get(kind, {})
        console.print(f"[bold cyan]{kind}[/] ({len(items)})")
        for n, obj in items.items():
            console.print(f"  [bold]{n}[/]  [dim]{getattr(obj, 'description', '')}[/]")
    console.print("[dim]add plugins: drop .py in ~/.tokenscope/plugins/ or pip-install "
                  "(entry_points group 'tokenscope.plugins')[/]")


def cmd_run_strategy(client: TokenScope, args):
    from .plugins.driver import run_strategy
    cfg = {}
    for kv in (args.config or "").split(","):
        if "=" in kv:
            k, v = kv.split("=", 1)
            cfg[k.strip()] = _coerce(v.strip())
    if args.arm:
        cfg["arm"] = True
    try:
        run_strategy(client, args.strategy_name, config=cfg, interval=args.interval, log=console.print)
    except KeyboardInterrupt:
        console.print("\n[dim]stopped[/]")
    except ValueError as e:
        console.print(f"[red]{e}[/]")


def _tool_runner(tcls):
    def run(client, args):
        from .plugins import PluginContext
        tcls(PluginContext(scope=client)).run_cli(args)
    return run


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tokenscope", description="own your token data feed")
    p.add_argument("--rpc", default=None, help="custom Solana RPC endpoint (optional)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("token", help="token mint (solana) or contract (evm)")
        sp.add_argument("--chain", default="auto",
                        help="solana|ethereum|base|bsc|arbitrum|polygon|auto")

    sp = sub.add_parser("pools"); common(sp); sp.set_defaults(func=cmd_pools)
    sp = sub.add_parser("snapshot"); common(sp); sp.set_defaults(func=cmd_snapshot)

    sp = sub.add_parser("candles"); common(sp)
    sp.add_argument("--tf", default="15m")
    sp.add_argument("--full", action="store_true", help="page back to pool genesis")
    sp.add_argument("--rebuild", action="store_true", help="rebuild from raw trades")
    sp.add_argument("--save", action="store_true")
    sp.set_defaults(func=cmd_candles)

    sp = sub.add_parser("trades"); common(sp)
    sp.add_argument("--min-usd", type=float, default=0.0)
    sp.add_argument("--save", action="store_true")
    sp.set_defaults(func=cmd_trades)

    sp = sub.add_parser("live"); common(sp)
    sp.add_argument("--tf", default="1m")
    sp.add_argument("--interval", type=int, default=5)
    sp.add_argument("--save", action="store_true")
    sp.set_defaults(func=cmd_live)

    sp = sub.add_parser("reconstruct"); common(sp)
    sp.add_argument("--tf", default="1m")
    sp.add_argument("--pages", type=int, default=2, help="signature pages (1000 sigs each) to walk back")
    sp.add_argument("--save", action="store_true")
    sp.set_defaults(func=cmd_reconstruct)

    sp = sub.add_parser("stream"); common(sp)
    sp.add_argument("--tf", default="1m")
    sp.add_argument("--limit", type=int, default=None, help="stop after N trades")
    sp.add_argument("--save", action="store_true")
    sp.set_defaults(func=cmd_stream)

    sp = sub.add_parser("slippage"); common(sp)
    sp.add_argument("--sizes", default="100,1000,10000,50000")
    sp.add_argument("--side", default="buy", choices=["buy", "sell"])
    sp.add_argument("--fee", type=float, default=0.0025)
    sp.set_defaults(func=cmd_slippage)

    sp = sub.add_parser("holders"); common(sp)
    sp.add_argument("--top", type=int, default=30)
    sp.add_argument("--blocks", type=int, default=300_000, help="EVM: Transfer-scan lookback window")
    sp.add_argument("--from-block", type=int, default=None, help="EVM: scan from this block (token deploy = exact)")
    sp.add_argument("--save", action="store_true")
    sp.set_defaults(func=cmd_holders)

    sp = sub.add_parser("discover")
    sp.add_argument("--chain", default="solana")
    sp.add_argument("--kind", default="new", choices=["new", "trending"])
    sp.add_argument("--limit", type=int, default=25)
    sp.set_defaults(func=cmd_discover)

    sp = sub.add_parser("wallet")
    sp.add_argument("wallet", help="wallet address")
    sp.add_argument("--pnl", action="store_true", help="also compute FIFO PnL")
    sp.add_argument("--pages", type=int, default=2, help="signature pages to scan for PnL")
    sp.set_defaults(func=cmd_wallet)

    sp = sub.add_parser("ui")
    sp.add_argument("--port", type=int, default=8787)
    sp.set_defaults(func=cmd_ui)

    def log_args(sp):
        sp.add_argument("--db", default="data/log.db")
        sp.add_argument("--cap-gb", type=float, default=2.0, help="hard DB size cap")
        sp.add_argument("--min-free-gb", type=float, default=4.0, help="stop if disk free drops below")

    sp = sub.add_parser("logger")
    sp.add_argument("--tokens", default="", help="comma-separated mints/contracts")
    sp.add_argument("--pools", default="", help="comma-separated LIQUIDITY POOL addresses — log every swap per pool (chain-direct)")
    sp.add_argument("--auto", type=int, default=0, help="auto-pick top N trending instead")
    sp.add_argument("--chain", default="solana")
    sp.add_argument("--interval", type=int, default=10)
    sp.add_argument("--retain-days", type=float, default=7.0, help="drop+reclaim data older than this")
    log_args(sp)
    sp.set_defaults(func=cmd_logger)

    sp = sub.add_parser("storage")
    sp.add_argument("--purge", action="store_true", help="delete all logged data")
    sp.add_argument("--vacuum", action="store_true")
    sp.add_argument("--export", action="store_true", help="export zstd parquet then keep db")
    log_args(sp)
    sp.set_defaults(func=cmd_storage)

    def exec_args(sp):
        common(sp)
        sp.add_argument("--side", default="buy", choices=["buy", "sell"])
        sp.add_argument("--usd", type=float, default=None)
        sp.add_argument("--amount", type=float, default=None, help="sell: token amount")
        sp.add_argument("--slippage-bps", type=int, default=100)

    sp = sub.add_parser("quote"); exec_args(sp); sp.set_defaults(func=cmd_quote)
    sp = sub.add_parser("trade"); exec_args(sp)
    sp.add_argument("--arm", action="store_true", help="actually send (also needs TOKENSCOPE_ARMED=1 + wallet)")
    sp.add_argument("--wallet", default=None, help="keyfile path or base58 secret (else TOKENSCOPE_WALLET)")
    sp.set_defaults(func=cmd_trade)

    sp = sub.add_parser("backtest"); common(sp)
    sp.add_argument("--tf", default="15m")
    sp.add_argument("--strategy", default="all", help="ema_cross|momentum|rsi_revert|vwap_reclaim|buyhold|all")
    sp.add_argument("--full", action="store_true", help="fetch full history if none stored")
    sp.add_argument("--short", action="store_true", help="allow short (0/1 -> -1/1)")
    sp.add_argument("--fee-bps", type=float, default=30.0)
    sp.add_argument("--slippage-bps", type=float, default=50.0)
    sp.set_defaults(func=cmd_backtest)

    # ---- plugins / custom tools ----
    from . import plugins as _plugins
    _plugins.discover()
    sp = sub.add_parser("plugins"); sp.set_defaults(func=cmd_plugins)
    sp = sub.add_parser("run-strategy")
    sp.add_argument("strategy_name", help="a registered Strategy plugin (e.g. fresh_sniper)")
    sp.add_argument("--arm", action="store_true", help="arm execution (still needs TOKENSCOPE_ARMED=1 + wallet)")
    sp.add_argument("--interval", type=int, default=8)
    sp.add_argument("--config", default="", help="k=v,k=v (e.g. usd=50,max_dev=5,webhook=http://…)")
    sp.set_defaults(func=cmd_run_strategy)
    for _tname, _tcls in _plugins.all_plugins().get("tool", {}).items():
        try:
            _tsp = sub.add_parser(_tname, help=getattr(_tcls, "description", ""))
            _tcls(_plugins.PluginContext(scope=None)).add_cli_args(_tsp)
            _tsp.set_defaults(func=_tool_runner(_tcls))
        except Exception:
            pass
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    client = TokenScope(solana_rpc=args.rpc)
    try:
        args.func(client, args)
    except Exception as e:
        console.print(f"[red]error:[/] {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
