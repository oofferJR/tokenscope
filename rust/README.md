# tokenscope Rust hot-path

Low-latency layer for the data feed + execution. **Hybrid** interop — the rest of
tokenscope (analytics, UI, PnL, backtest) stays Python because it's network-bound.

```
crates/common   shared NormalizedEvent wire schema (JSON-lines)
crates/feed      ts-feed  — standalone daemon; Python reads its JSON-lines (sources/rust_feed.py)
crates/exec      tokenscope_exec — PyO3 module; execution/engine.py calls it when armed
```

## Build
```
cd rust
cargo build --release -p tokenscope-feed        # -> target/release/ts-feed
cd crates/exec && maturin develop --release     # builds+installs the tokenscope_exec python module
```

## Run the feed (free mode)
```
./target/release/ts-feed <POOL_ADDRESS>                 # public logsSubscribe (~200ms-2s behind)
# Python side:
python -c "from tokenscope.sources.rust_feed import stream_pool_rust as s; s('<POOL>', print)"
```

## The honest latency picture
Free public RPC is **network-bound** (~430-680ms detect→send). Rewriting the hot path
in Rust saves *microseconds* locally (build/sign, zero-null parsing) — worth it for a
crash-isolated always-up feed, plugin isolation, and no 30/min Pulse poll cap, but it
**does not win contested races on free tier**. What wins races is money:
1. **Yellowstone Geyser gRPC** endpoint (paid ~$50-500/mo) → point the feed at it and swap
   the ws client for `yellowstone-grpc-client` (~10-80ms path, pre-confirmation).
2. **Colocated low-latency RPC** near a Jito region.
3. **Jito bundles + tips** (real SOL/attempt) for atomic next-slot inclusion.

The scaffold is wired so these slot in without restructuring. The `exec` crate mirrors
Python's kill-switch (arm + `TOKENSCOPE_ARMED=1` + wallet + no `~/.tokenscope/KILL`) so
the Rust path can never bypass the safety gate.

## Reuse
Port from `../../memequant/crates/ingest/src`: `pumpfun.rs` / `raydium.rs` (swap
discriminator parsers), `rpc.rs` (rotating RPC pool + token bucket), `births.rs`
(new-token discovery). That turns the feed's scaffold signature-emit into full
`NormalizedEvent` swap parsing.
