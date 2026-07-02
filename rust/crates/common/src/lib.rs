//! Shared types for the tokenscope Rust hot-path. The NormalizedEvent is the
//! single schema the feed emits and the exec/Python side consume (mirrors the
//! Python Trade model so the JSON-lines wire format is stable).

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Side {
    Buy,
    Sell,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum EventKind {
    Swap,
    PoolCreated,
    Migrated,
}

/// One normalized swap/pool event. Emitted by `ts-feed` as newline-delimited JSON.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NormalizedEvent {
    pub kind: EventKind,
    pub ts: i64,
    pub slot: u64,
    pub signature: String,
    pub pool: String,
    pub mint: String,
    pub wallet: String,
    pub side: Option<Side>,
    pub base_amount: f64,
    pub quote_amount: f64,
    pub price_usd: f64,
    pub volume_usd: f64,
}

impl NormalizedEvent {
    pub fn to_jsonl(&self) -> String {
        serde_json::to_string(self).unwrap_or_default()
    }
}
