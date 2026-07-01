"""Indicators on the candle/trade parquet — the feature layer your signals read.

Everything operates on plain pandas so it drops straight into a notebook or your
existing strategy stack.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).rolling(n).mean()
    dn = (-d.clip(upper=0)).rolling(n).mean()
    rs = up / dn.replace(0, np.nan)
    return 100 - 100 / (1 + rs)


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Add a standard indicator set to a candles frame (ts,o,h,l,c,volume,trades)."""
    df = df.sort_values("ts").reset_index(drop=True).copy()
    c = df["close"]
    df["ret"] = c.pct_change()
    df["logret"] = np.log(c.where(c > 0)).diff()
    df["ema_9"] = c.ewm(span=9, adjust=False).mean()
    df["ema_21"] = c.ewm(span=21, adjust=False).mean()
    df["sma_20"] = c.rolling(20).mean()
    df["rv_20"] = df["logret"].rolling(20).std() * np.sqrt(20)  # realized vol (per-bar units)
    df["rsi_14"] = _rsi(c, 14)
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].replace(0, np.nan)
    df["vwap"] = (tp * df["volume"]).cumsum() / vol.cumsum()
    df["mom_10"] = c.pct_change(10)
    df["vol_z"] = (df["volume"] - df["volume"].rolling(20).mean()) / df["volume"].rolling(20).std()
    return df


def cvd_from_trades(trades: pd.DataFrame) -> pd.DataFrame:
    """Cumulative volume delta (signed by side) — core memecoin order-flow signal."""
    t = trades.sort_values("ts").copy()
    signed = np.where(t["side"] == "buy", t["volume_usd"], -t["volume_usd"])
    t["cvd"] = np.cumsum(signed)
    return t


def trade_flow(trades: pd.DataFrame, tf_seconds: int = 300) -> pd.DataFrame:
    """Per-bucket buy/sell volume, net flow, and unique-wallet counts."""
    t = trades.copy()
    t["bucket"] = (t["ts"] // tf_seconds) * tf_seconds
    g = t.groupby("bucket")
    out = pd.DataFrame({
        "buy_usd": g.apply(lambda x: x.loc[x.side == "buy", "volume_usd"].sum()),
        "sell_usd": g.apply(lambda x: x.loc[x.side == "sell", "volume_usd"].sum()),
        "n_trades": g.size(),
        "n_wallets": g["wallet"].nunique(),
    }).reset_index()
    out["net_usd"] = out["buy_usd"] - out["sell_usd"]
    return out
