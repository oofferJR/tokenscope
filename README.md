# tokenscope

Own your token data feed. Reconstruct **OHLCV, trades, holders, and slippage** for
any token on **Solana or EVM** chains, from **free public data** — like
GMGN / Photon / DexScreener, except it's yours and it dumps to parquet you can
backtest on.

One engine. Both chains. No paid API required for the core.

```
python -m tokenscope snapshot    <token>          # price, liquidity, reserves, slippage taste
python -m tokenscope pools       <token>          # every pool ranked by liquidity
python -m tokenscope candles     <token> --tf 15m --full --save   # full OHLCV history -> parquet
python -m tokenscope candles     <token> --tf 1m --rebuild        # OHLCV rebuilt from raw trades
python -m tokenscope reconstruct <token> --tf 1m --save           # OHLCV straight from getTransaction (no 3rd-party)
python -m tokenscope stream      <token> --tf 1m  # real-time chain-direct websocket feed
python -m tokenscope trades      <token> --save   # recent swaps -> parquet
python -m tokenscope live        <token> --tf 1m  # live rolling candles (polling)
python -m tokenscope slippage    <token> --sizes 100,1000,10000 --side buy   # v3-exact or v2
python -m tokenscope holders     <token>          # holder distribution (Solana + EVM)
python -m tokenscope discover    --chain solana --kind new        # fresh launches to scan
python -m tokenscope backtest    <token> --tf 15m # run strategies over the parquet
```

`<token>` is a Solana mint or an EVM contract address. Chain is auto-detected by
default (`--chain auto`); override with `--chain solana|ethereum|base|bsc|...`.

## Install

```bash
pip install -r requirements.txt
python -m tokenscope snapshot So11111111111111111111111111111111111111112
```

Windows note: output is forced to UTF-8 so exotic tickers (𝕏, emoji) don't crash
the console.

## Examples

```bash
# Solana pumpfun token — full 15m history to parquet
python -m tokenscope candles FGnzUzwqULDuZk3WX4CGdKeeZiSwp9kHQKL5HGeFpump --tf 15m --full --save

# EVM, auto-detected to Base, slippage curve for a buy
python -m tokenscope slippage 0x532f27101965dd16442E59d40670FaF5eBB142E4 --side buy

# Holder distribution (needs Solana; Helius key -> full enumeration)
python -m tokenscope holders <mint> --top 50
```

## Data sources (all free, no key for the core)

| source | what it gives | chains | limit |
|---|---|---|---|
| **GeckoTerminal** | pool discovery, OHLCV backfill (paged to genesis), parsed trades | Solana + all EVM | ~30 req/min |
| **DexScreener** | chain auto-detect, live price, **pool reserves** (slippage input) | Solana + EVM | ~300 req/min |
| **Solana RPC** (Helius→Alchemy→public failover) | holders, supply | Solana | per-provider |

Keys are **never stored in the repo**. They're read at runtime from `./.env`,
`<Downloads>/tokenscope/.env`, or `<Downloads>/memequant/.env` — so existing
free-tier keys are reused automatically. See `.env.example`.

## What "from scratch" means here

- **OHLCV is recomputed by us**, not trusted blind. `candles --rebuild` and `live`
  bucket individual swaps into candles with our own aggregator
  (`aggregate.py`). `candles --full` uses GeckoTerminal's pre-baked candles for
  fast deep backfill — use `--rebuild` when you want bar-for-bar provenance.
- **Slippage is modeled by us** from live pool reserves using the constant-product
  invariant (`amm.py`) — Raydium/CPMM/PumpSwap/Uniswap-v2-style. Not a UI's quote.
- **Holders are enumerated by us** from chain (top-20 on any RPC; full per-owner
  distribution on Helius DAS).

## Storage layout

```
data/{chain}/{token}/
  candles_{tf}.parquet   # deduped on ts, appended across runs
  trades.parquet         # deduped on tx_hash
  holders.parquet        # latest snapshot
  meta.json
```

Set `TOKENSCOPE_DATA=/path` to change the root.

## Use it as a library

```python
from tokenscope.resolve import TokenScope
ts = TokenScope()
r = ts.resolve("0x532f27101965dd16442E59d40670FaF5eBB142E4")   # auto chain
candles = ts.backfill_candles(r, tf="15m", full=True)
res = ts.reserves(r)
from tokenscope import amm
fill = amm.simulate(res, "buy", 5000, amount_is_usd=True)
print(fill.price_impact_pct)
```

## Raw reconstruction & real-time (no third-party in the data path)

- **`reconstruct`** walks pool signatures → batched `getTransaction` → a
  venue-agnostic balance-diff parser (`parse/solana_swaps.py`) → your own OHLCV.
  Works for pump.fun / Raydium / PumpSwap / Orca / Meteora / routed swaps with one
  code path. Validated against GeckoTerminal: side match ~95-100%, median price
  err ~2% (we price off pool-vault deltas = realized execution price).
- **`stream`** does the same in real time over a websocket `logsSubscribe`
  (public RPC ws — Alchemy's Solana ws lacks logsSubscribe; the parser is shared
  with reconstruct).

## Slippage models

- **v2 constant-product** (`amm.py`) from reserves — Raydium/CPMM/PumpSwap/Uni-v2.
- **v3 exact** (`amm_v3.py`) — reads `slot0` + active `liquidity` on-chain via
  `eth_call` and prices the fill exactly within the current tick. Auto-detected:
  if a pool answers `slot0`, the v3 path is used. Single-tick — fills large enough
  to cross ticks slip *more* than shown (flagged in output).

## Backtest / features

`features.add_indicators(df)` (returns, RV, RSI, EMA, VWAP, vol-z), `cvd_from_trades`,
and `trade_flow` (per-bucket buy/sell/net + unique wallets). `backtest.run(df, signal)`
is a vectorized harness with fee+slippage; built-in signals (ema_cross, momentum,
rsi_revert, vwap_reclaim) ship so `backtest <token>` runs out of the box. Plug your
own into `backtest.SIGNALS`.

## Holders & discovery

- **Solana holders**: Helius DAS full per-owner enumeration when a key is present,
  else top-20 via `getTokenLargestAccounts` (RPC failover Helius→Alchemy→public).
- **EVM holders**: rebuilt from `Transfer` logs (`eth_getLogs`, RPC failover to
  getLogs-capable nodes). Exact from genesis (`--from-block <deploy>`); a recent
  `--blocks` window is a net-flow approximation. Free public getLogs is the
  bottleneck for huge/old tokens — fine for fresh memecoins.
- **`discover`**: new/trending pools (GeckoTerminal) for any chain — fresh launches.

## Known limits

- v3 slippage is single-tick (see above). Raydium CLMM tick-crossing not modeled.
- EVM full-history holder scans are bounded by free public `getLogs` caps.
- A live Geyser/Helius stream would raise `stream` throughput (per-trade
  `getTransaction` is the current limiter on free RPC).
