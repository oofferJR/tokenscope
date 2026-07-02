"""Indicators on the candle/trade parquet — the feature layer your signals read.

Everything operates on plain pandas so it drops straight into a notebook or your
existing strategy stack.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def hype_score(t: dict) -> dict:
    """0-100 'how much hype is behind a token' from one Jupiter search() record —
    trader velocity/accel, volume accel, holder growth, organic buy-pressure, and
    a legitimacy(organicScore)+social component, gated by an anti-bot multiplier so
    wash-traded tokens can't score EUPHORIC. No new network calls."""
    from math import log10, tanh

    def safe(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return 0.0

    def clamp01(x):
        return max(0.0, min(1.0, x))

    def log_norm(x, k):
        x = max(0.0, x)
        return min(1.0, log10(1 + x) / log10(1 + k)) if k > 0 else 0.0

    S5, S1, S24 = t.get("stats5m") or {}, t.get("stats1h") or {}, t.get("stats24h") or {}
    holders, liq = safe(t.get("holderCount")), safe(t.get("liquidity"))
    org = clamp01(safe(t.get("organicScore")) / 100)
    organic_raw = round(safe(t.get("organicScore")), 1)
    if holders < 25 or liq < 2000:  # dead / too-fresh: don't score hype off noise
        return {"score": 0, "band": "DEAD", "organic": organic_raw,
                "organic_label": t.get("organicScoreLabel"), "components": {}}

    vel = 0.6 * safe(S5.get("numTraders")) + 0.4 * (safe(S1.get("numTraders")) / 12)
    net = safe(S5.get("numNetBuyers")) + safe(S1.get("numNetBuyers")) / 12
    c1 = 0.7 * log_norm(vel, 150) + 0.3 * log_norm(max(0, net), 100)

    rate5, rate1h = safe(S5.get("numTraders")), safe(S1.get("numTraders")) / 12
    c2 = clamp01(0.5 + 0.5 * tanh((rate5 - rate1h) / (rate1h + 5)))

    def vol(w):
        return safe(w.get("buyVolume")) + safe(w.get("sellVolume"))
    v5, v1 = vol(S5), vol(S1) / 12
    c3 = clamp01(log_norm(vol(S1), 250000) * (0.5 + 0.5 * tanh((v5 - v1) / (v1 + 500))))

    hg = 0.6 * safe(S1.get("holderChange")) + 0.4 * (safe(S24.get("holderChange")) / 24)
    c4 = clamp01(hg / 15)  # holderChange is a PERCENT already

    bo, so = safe(S1.get("buyOrganicVolume")), safe(S1.get("sellOrganicVolume"))
    if bo + so > 0:
        imb, conf = (bo - so) / (bo + so), log_norm(bo + so, 100000)
    else:
        rb, rs = safe(S1.get("buyVolume")), safe(S1.get("sellVolume"))
        imb = (rb - rs) / (rb + rs) if rb + rs > 0 else 0.0
        conf = log_norm(rb + rs, 100000)
    c5 = clamp01(0.5 + 0.5 * imb * conf)

    soc = 0.5 * bool(t.get("twitter")) + 0.3 * bool(t.get("website")) + 0.2 * bool(t.get("telegram"))
    c6 = clamp01(0.55 * org + 0.30 * soc + 0.15 * (1.0 if t.get("isVerified") else 0.0))

    comps = [c1, c2, c3, c4, c5, c6]
    weights = [0.24, 0.20, 0.20, 0.12, 0.12, 0.12]
    raw = sum(w * c for w, c in zip(weights, comps))
    legit = 0.35 + 0.65 * org  # anti-bot multiplier: organic=0 caps score ~35
    score = round(100 * clamp01(raw) * legit)
    band = ("DEAD" if score < 15 else "WARMING" if score < 35 else
            "HOT" if score < 60 else "EUPHORIC" if score < 85 else "PARABOLIC")
    return {"score": score, "band": band, "organic": organic_raw,
            "organic_label": t.get("organicScoreLabel"),
            "components": {"trader_vel": round(c1, 2), "accel": round(c2, 2),
                           "vol_accel": round(c3, 2), "holder_growth": round(c4, 2),
                           "buy_pressure": round(c5, 2), "legit": round(c6, 2)}}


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
