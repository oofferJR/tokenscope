"""The 'from scratch' candle engine.

GeckoTerminal can hand us pre-baked candles for fast backfill, but the whole
point is to *own* the reconstruction: feed raw trades in, get OHLCV out, for any
timeframe. Live mode and any RPC-sourced trades go through here.
"""
from __future__ import annotations

from collections import OrderedDict

from .models import Candle, Trade


def bucket_start(ts: int, tf_seconds: int) -> int:
    return (ts // tf_seconds) * tf_seconds


def trades_to_candles(trades: list[Trade], tf_seconds: int) -> list[Candle]:
    """Aggregate raw trades into OHLCV candles of width tf_seconds.

    Price = base token USD price at each trade. Volume = sum of USD volume.
    Returns candles sorted ascending by time. Empty buckets are NOT filled
    (caller can forward-fill if needed) — gaps are real information for shitcoins.
    """
    if not trades:
        return []
    ordered = sorted(trades, key=lambda t: t.ts)
    buckets: "OrderedDict[int, Candle]" = OrderedDict()
    for t in ordered:
        if t.price_usd <= 0:
            continue
        b = bucket_start(t.ts, tf_seconds)
        c = buckets.get(b)
        if c is None:
            buckets[b] = Candle(
                ts=b, open=t.price_usd, high=t.price_usd, low=t.price_usd,
                close=t.price_usd, volume=t.volume_usd, trades=1,
            )
        else:
            c.high = max(c.high, t.price_usd)
            c.low = min(c.low, t.price_usd)
            c.close = t.price_usd
            c.volume += t.volume_usd
            c.trades += 1
    return list(buckets.values())


def forward_fill(candles: list[Candle], tf_seconds: int) -> list[Candle]:
    """Fill gaps with flat candles at the prior close (zero volume). Use only when
    a continuous series is required (e.g. some indicators)."""
    if not candles:
        return []
    out: list[Candle] = []
    prev = candles[0]
    out.append(prev)
    for c in candles[1:]:
        gap = (c.ts - prev.ts) // tf_seconds
        for i in range(1, gap):
            ts = prev.ts + i * tf_seconds
            out.append(Candle(ts=ts, open=prev.close, high=prev.close,
                              low=prev.close, close=prev.close, volume=0.0, trades=0))
        out.append(c)
        prev = c
    return out


class RollingAggregator:
    """Stateful aggregator for live mode. Push trades as they arrive; query the
    current and last-closed candle. Dedups by tx_hash."""

    def __init__(self, tf_seconds: int, keep: int = 500):
        self.tf = tf_seconds
        self.keep = keep
        self.candles: "OrderedDict[int, Candle]" = OrderedDict()
        self._seen: set[str] = set()

    def push(self, t: Trade) -> bool:
        """Returns True if this trade was new (not a duplicate)."""
        if t.tx_hash in self._seen or t.price_usd <= 0:
            return False
        self._seen.add(t.tx_hash)
        b = bucket_start(t.ts, self.tf)
        c = self.candles.get(b)
        if c is None:
            self.candles[b] = Candle(ts=b, open=t.price_usd, high=t.price_usd,
                                     low=t.price_usd, close=t.price_usd,
                                     volume=t.volume_usd, trades=1)
            while len(self.candles) > self.keep:
                self.candles.popitem(last=False)
        else:
            c.high = max(c.high, t.price_usd)
            c.low = min(c.low, t.price_usd)
            c.close = t.price_usd
            c.volume += t.volume_usd
            c.trades += 1
        return True

    def series(self) -> list[Candle]:
        return list(self.candles.values())

    def current(self) -> Candle | None:
        return next(reversed(self.candles.values()), None) if self.candles else None
