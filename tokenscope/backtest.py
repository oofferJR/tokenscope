"""Tiny vectorized backtester over the candle parquet.

Not a strategy — a harness. A signal maps the indicator frame to a target
position per bar; we shift it one bar (act on next open), apply fee+slippage on
position changes, and report the usual stats. Bring your own signal; a few
built-ins ship so it runs out of the box.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

# signal(df) -> target position in {0,1} (long/flat). allow_short maps 0/1 -> -1/1.
SIGNALS = {
    "ema_cross": lambda df: (df["ema_9"] > df["ema_21"]).astype(float),
    "momentum": lambda df: (df["mom_10"] > 0).astype(float),
    "rsi_revert": lambda df: (df["rsi_14"] < 30).astype(float),
    "vwap_reclaim": lambda df: (df["close"] > df["vwap"]).astype(float),
    "buyhold": lambda df: pd.Series(1.0, index=df.index),
}


def run(df: pd.DataFrame, signal="ema_cross", fee_bps=30.0, slippage_bps=50.0,
        allow_short=False, bar_seconds: int = 900) -> tuple[pd.DataFrame, dict]:
    df = df.copy()
    sig_fn = SIGNALS[signal] if isinstance(signal, str) else signal
    raw = sig_fn(df)
    # NaN = warmup / no opinion -> flat, NEVER short. Only an explicit -1 shorts;
    # the built-in 0/1 signals therefore stay long/flat even with --short (a flat
    # bar must never be silently treated as a short position).
    pos = raw.where(raw.notna(), 0.0)
    if not allow_short:
        pos = pos.clip(lower=0.0)
    df["pos"] = pos.shift(1).fillna(0.0)           # trade on the next bar
    df["bar_ret"] = df["close"].pct_change().fillna(0.0)
    df["gross"] = df["pos"] * df["bar_ret"]
    turn = df["pos"].diff().abs().fillna(df["pos"].abs())
    df["cost"] = turn * ((fee_bps + slippage_bps) / 1e4)
    df["net"] = df["gross"] - df["cost"]
    df["equity"] = (1.0 + df["net"]).cumprod()
    return df, _stats(df, signal, bar_seconds)


def _stats(df: pd.DataFrame, signal, bar_seconds: int = 900) -> dict:
    net = df["net"].dropna()
    eq = df["equity"]
    total = float(eq.iloc[-1] - 1.0) if len(eq) else 0.0
    # annualize properly (crypto trades 24/7): periods-per-year from the bar width,
    # not sqrt(sample size) which just grows with how long you backtest.
    ppy = (365 * 24 * 3600) / bar_seconds if bar_seconds else 0
    sharpe = float(net.mean() / net.std(ddof=0) * np.sqrt(ppy)) if net.std(ddof=0) > 0 else 0.0
    dd = float((eq / eq.cummax() - 1.0).min()) if len(eq) else 0.0
    trades = int((df["pos"].diff().abs() > 0).sum())
    active = df.loc[df["pos"] != 0, "net"]
    hit = float((active > 0).mean()) if len(active) else 0.0
    bh = float(df["close"].iloc[-1] / df["close"].iloc[0] - 1.0) if len(df) and df["close"].iloc[0] else 0.0
    return {
        "signal": signal if isinstance(signal, str) else "custom",
        "total_return": total, "buyhold_return": bh, "sharpe": sharpe,
        "max_drawdown": dd, "trades": trades, "hit_rate": hit, "bars": len(df),
    }
