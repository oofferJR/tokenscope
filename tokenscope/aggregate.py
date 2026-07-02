"""The 'from scratch' candle engine.

GeckoTerminal can hand us pre-baked candles for fast backfill, but the whole
point is to *own* the reconstruction: feed raw trades in, get OHLCV out, for any
timeframe. Live mode and any RPC-sourced trades go through here.
"""
from __future__ import annotations

from collections import OrderedDict

from .models import Candle, Trade


def top_traders(txs: list, limit: int = 30) -> list[dict]:
    """Rank wallets on a token from Jupiter tx rows (traderAddress/type/usdVolume/
    isMev) — Axiom-style Top Traders. Ranked by total traded volume."""
    from collections import defaultdict
    agg = defaultdict(lambda: {"buy": 0.0, "sell": 0.0, "n": 0, "mev": False, "tags": set()})
    for t in txs or []:
        w = t.get("traderAddress") or t.get("trader") or t.get("wallet")
        if not w:
            continue
        a = agg[w]
        v = float(t.get("usdVolume") or t.get("volume") or 0)
        if str(t.get("type", "")).lower() == "buy":
            a["buy"] += v
        else:
            a["sell"] += v
        a["n"] += 1
        if t.get("isMev"):
            a["mev"] = True
        for tag in (t.get("holderTags") or []):
            a["tags"].add(tag)
    rows = [{"wallet": w, "buy_usd": round(a["buy"], 2), "sell_usd": round(a["sell"], 2),
             "net_usd": round(a["sell"] - a["buy"], 2), "trades": a["n"], "mev": a["mev"],
             "tags": sorted(a["tags"])}
            for w, a in agg.items()]
    rows.sort(key=lambda x: -(x["buy_usd"] + x["sell_usd"]))
    return rows[:limit]


def tag_flow(txs: list) -> dict:
    """Buy/sell USD bucketed by Jupiter holderTag (bundler / insider / sniper / …)
    — Axiom-style coordinated-flow view, free from the txs feed."""
    from collections import defaultdict
    flow = defaultdict(lambda: {"buy": 0.0, "sell": 0.0, "n": 0})
    for t in txs or []:
        v = float(t.get("usdVolume") or 0)
        side = "buy" if str(t.get("type", "")).lower() == "buy" else "sell"
        for tag in (t.get("holderTags") or []):
            f = flow[tag]
            f[side] += v
            f["n"] += 1
    return {k: {"buy_usd": round(v["buy"], 2), "sell_usd": round(v["sell"], 2), "trades": v["n"]}
            for k, v in flow.items()}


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
