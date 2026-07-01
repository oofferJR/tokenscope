"""Persistence: parquet (primary, columnar, pandas-native) with append+dedup.

Layout:  data/{chain}/{token_address}/
            candles_{tf}.parquet      (deduped on ts)
            trades.parquet            (deduped on tx_hash)
            holders.parquet           (snapshot, overwritten)
            meta.json                 (pool + token info)
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd

from .models import Candle, Holder, Trade

DATA_ROOT = Path(os.environ.get("TOKENSCOPE_DATA", "data"))


def _dir(chain: str, token: str) -> Path:
    d = DATA_ROOT / chain / token
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_candles(chain: str, token: str, tf: str, candles: list[Candle]) -> Path:
    path = _dir(chain, token) / f"candles_{tf}.parquet"
    new = pd.DataFrame([c.as_row() for c in candles])
    if new.empty:
        return path
    if path.exists():
        old = pd.read_parquet(path)
        df = pd.concat([old, new], ignore_index=True)
    else:
        df = new
    df = df.drop_duplicates(subset=["ts"], keep="last").sort_values("ts").reset_index(drop=True)
    df.to_parquet(path, index=False)
    return path


def save_trades(chain: str, token: str, trades: list[Trade]) -> Path:
    path = _dir(chain, token) / "trades.parquet"
    new = pd.DataFrame([t.as_row() for t in trades])
    if new.empty:
        return path
    if path.exists():
        old = pd.read_parquet(path)
        df = pd.concat([old, new], ignore_index=True)
    else:
        df = new
    df = df.drop_duplicates(subset=["tx_hash"], keep="last").sort_values("ts").reset_index(drop=True)
    df.to_parquet(path, index=False)
    return path


def save_holders(chain: str, token: str, holders: list[Holder]) -> Path:
    path = _dir(chain, token) / "holders.parquet"
    df = pd.DataFrame([h.__dict__ for h in holders])
    df.to_parquet(path, index=False)
    return path


def save_meta(chain: str, token: str, meta: dict) -> Path:
    path = _dir(chain, token) / "meta.json"
    path.write_text(json.dumps(meta, indent=2, default=str))
    return path


def load_candles(chain: str, token: str, tf: str) -> pd.DataFrame:
    path = _dir(chain, token) / f"candles_{tf}.parquet"
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def load_trades(chain: str, token: str) -> pd.DataFrame:
    path = _dir(chain, token) / "trades.parquet"
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def known_tx_hashes(chain: str, token: str) -> set[str]:
    df = load_trades(chain, token)
    return set(df["tx_hash"].tolist()) if not df.empty else set()
