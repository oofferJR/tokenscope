//! ts-feed — low-latency data feed daemon. Emits newline-delimited JSON events on
//! stdout; the Python side consumes via sources/rust_feed.py.
//!
//! FREE MODE (this scaffold): public `logsSubscribe` websocket — ~200ms-2s behind,
//! fine for discovery/alerts, NOT race-grade. For race-grade latency point WS_URL
//! at a paid Yellowstone Geyser gRPC endpoint and swap the ws client for
//! yellowstone-grpc-client, then parse swaps with the memequant pumpfun/raydium
//! discriminator parsers. That's the money-gated upgrade (see rust/README.md).

use futures_util::{SinkExt, StreamExt};
use tokio_tungstenite::connect_async;
use tokio_tungstenite::tungstenite::Message;

const DEFAULT_WS: &str = "wss://api.mainnet-beta.solana.com";

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().collect();
    let pool = args.get(1).cloned().unwrap_or_default();
    if pool.is_empty() {
        eprintln!("usage: ts-feed <POOL_ADDRESS> [WS_URL]");
        std::process::exit(2);
    }
    let ws_url = args.get(2).cloned().unwrap_or_else(|| DEFAULT_WS.to_string());
    loop {
        if let Err(e) = run(&ws_url, &pool).await {
            eprintln!("[ts-feed] reconnect after error: {e}");
        }
        tokio::time::sleep(std::time::Duration::from_secs(2)).await;
    }
}

async fn run(ws_url: &str, pool: &str) -> Result<(), Box<dyn std::error::Error>> {
    let (mut ws, _) = connect_async(ws_url).await?;
    let sub = serde_json::json!({
        "jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
        "params": [{"mentions": [pool]}, {"commitment": "confirmed"}]
    });
    ws.send(Message::Text(sub.to_string())).await?;
    eprintln!("[ts-feed] subscribed pool={pool} via {ws_url}");
    while let Some(msg) = ws.next().await {
        if let Message::Text(txt) = msg? {
            let v: serde_json::Value = match serde_json::from_str(&txt) {
                Ok(v) => v,
                Err(_) => continue,
            };
            let val = &v["params"]["result"]["value"];
            if val.is_null() || !val["err"].is_null() {
                continue;
            }
            if let Some(sig) = val["signature"].as_str() {
                // scaffold: emit the signature event. NEXT: fetch+parse the tx into
                // a tokenscope_common::NormalizedEvent (reuse memequant parsers).
                println!("{}", serde_json::json!({"kind": "swap", "pool": pool, "signature": sig}));
                use std::io::Write;
                std::io::stdout().flush().ok();
            }
        }
    }
    Ok(())
}
