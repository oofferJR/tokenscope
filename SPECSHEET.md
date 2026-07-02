# tokenscope — spec sheet

**A self-hosted GMGN / Photon-style token data terminal for Solana + EVM.**
Reconstructs OHLCV, trades, holders, slippage, wallet PnL and logs raw swaps —
straight from chain + free APIs. No paid keys required. Runs locally.

---

## What it does
- **Charts & trades**: candlestick OHLCV + live trade tape for any token (mint or `0x` contract).
- **Discover feed**: new + trending token launches, click to load.
- **Token safety (GMGN-style)**: mint/freeze authority renounced, top-10 concentration, **dev holdings**, **sniper/bundle scan**, socials + logo.
- **Wallet tools**: holdings (all SPL + SOL), **FIFO realized/unrealized PnL**, trade history, win-rate.
- **Swap logger**: log every swap **per liquidity pool**, chain-direct, to a local SQLite DB.
- **Slippage/depth model**: v2 constant-product + tick-aware Uniswap-v3 exact.
- **Backtester**: run strategies over the stored candles.
- **Execution** (optional, off by default): Jupiter swap engine behind a kill-switch.

## Web UI
```
python -m tokenscope ui        →  http://localhost:8787
```
Dark terminal (JetBrains Mono). Tabs: **Market · Discover · Wallet · Storage/Logger**.

## Commands (CLI — 17 total)
| command | what |
|---|---|
| `snapshot <token>` | price, mcap, liquidity, holders, slippage |
| `candles <token> --tf 15m` | OHLCV (Jupiter/gecko) |
| `trades <token>` | recent swaps |
| `reconstruct <token>` | OHLCV rebuilt from raw chain swaps |
| `stream <token>` | live swap stream (websocket) |
| `holders <token>` | holder distribution |
| `slippage <token> --sizes 100,1k,10k` | price-impact curve |
| `discover --kind new` | new/trending launches |
| `wallet <addr> --pnl` | holdings + FIFO PnL |
| `logger --pools <p1,p2>` | **log every swap per liq pool** |
| `logger --tokens <m1,m2>` | log trades+prices per token |
| `storage [--purge]` | logged-data metrics / cleanup |
| `backtest <token>` | strategy backtest |
| `quote / trade` | Jupiter execution (disarmed) |

## Swap data logging (per liquidity pool)
```
python -m tokenscope logger --pools <POOL_ADDR_1>,<POOL_ADDR_2> --interval 5
```
- Pulls **every swap** for each pool directly from chain (not a capped 3rd-party feed).
- **Incremental** — tracks the last signature, each poll only grabs new swaps.
- Logged to `data/log.db` (SQLite), tagged with pool + token: `side, price, volume_usd, wallet, tx, ts`.
- **Disk-safe**: hard size cap + disk-free floor + rolling retention (won't fill your drive).
- Inspect: `python -m tokenscope storage`  ·  query `data/log.db` directly (SQL).

## Data sources (free, no key)
- **Jupiter** (keyless) — price, mcap, liquidity, holders, OHLCV, trades, socials, dev. *Primary.*
- **GeckoTerminal / DexScreener** — fallback price/pools/socials.
- **Solana RPC** — chain-direct swaps/holders. Public + optional free Alchemy key (recommended for complete swap capture).
- **pump.fun** — creator/dev metadata.

## Quickstart
```
pip install -r requirements.txt
python -m tokenscope ui                     # open localhost:8787
python -m tokenscope snapshot <mint>        # or any CLI command
```
Optional: drop a free `ALCHEMY_API_KEY=...` in a `.env` file for reliable, complete swap logging.

## Requirements
Python 3.10+ · `httpx pandas pyarrow rich` (+ `solders solana` only if using live execution).

## Notes / limits
- On pure free public RPC, `getTransaction` returns null for some txns → per-pool swap capture isn't 100%. A free Alchemy key fixes this.
- EVM holders are net-flow over a scanned window unless run from genesis.
- v3 slippage is single-tick (accurate near spot; optimistic on very deep fills).
- Execution is **disarmed by default** — never sends unless explicitly armed with a wallet key.
