"""Local web dashboard backend — GMGN-style UI over the tokenscope engine.

Pure stdlib (ThreadingHTTPServer), no new deps. Serves a single-page frontend
and a small JSON API that wraps resolve.TokenScope. Run:

    python -m tokenscope ui            # then open http://localhost:8787
"""
from __future__ import annotations

import json
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .resolve import TokenScope

STATIC = Path(__file__).parent / "static"

_client: TokenScope | None = None
_resolve_cache: dict = {}
_cache_lock = threading.Lock()


def client() -> TokenScope:
    global _client
    if _client is None:
        _client = TokenScope()
    return _client


def _resolve(token: str, chain: str):
    key = (token, chain)
    with _cache_lock:
        r = _resolve_cache.get(key)
    if r is None:
        r = client().resolve(token, chain)
        with _cache_lock:
            _resolve_cache[key] = r
    return r


# ---- API handlers (return plain dict/list) ----
def api_snapshot(q):
    r = _resolve(q["token"], q.get("chain", "auto"))
    return client().snapshot(r)  # Jupiter-first, gecko/dexscreener fallback


def api_candles(q):
    c = client()
    r = _resolve(q["token"], q.get("chain", "auto"))
    tf = q.get("tf", "15m")
    full = q.get("full", "0") in ("1", "true")
    candles = c.backfill_candles(r, tf, full=full)
    # dedupe by ts + sort: lightweight-charts requires STRICTLY ascending, no dups
    by_ts = {c0.ts: [c0.ts, c0.open, c0.high, c0.low, c0.close, c0.volume] for c0 in candles}
    return [by_ts[k] for k in sorted(by_ts)]


def api_trades(q):
    c = client()
    r = _resolve(q["token"], q.get("chain", "auto"))
    trades = c.recent_trades(r)
    lim = int(q.get("limit", "60"))
    out = [{"ts": t.ts, "side": t.side, "price": t.price_usd, "vol": t.volume_usd,
            "wallet": t.wallet, "tx": t.tx_hash} for t in sorted(trades, key=lambda x: x.ts, reverse=True)[:lim]]
    return out


def api_holders(q):
    c = client()
    r = _resolve(q["token"], q.get("chain", "auto"))
    try:
        rep = c.holders(r, top=int(q.get("top", "25")))
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "holders": [], "total": 0, "method": ""}
    return {"total": rep.total_holders, "method": rep.method, "provider": rep.provider,
            "holders": [{"owner": h.owner or h.address, "amount": h.amount,
                         "pct": h.pct, "label": h.label} for h in rep.holders]}


def api_slippage(q):
    c = client()
    r = _resolve(q["token"], q.get("chain", "auto"))
    side = q.get("side", "buy")
    sizes = [float(s) for s in q.get("sizes", "100,1000,10000,50000,100000").split(",")]
    cur = c.slippage_curve(r, side, sizes)
    if not cur:
        return {"error": "no reserves", "rows": []}
    usd = cur["usd"]
    rows = [{"usd": f.notional_usd, "out": f.amount_out, "out_sym": f.out_symbol,
             "exec": f.exec_price * usd, "impact": f.price_impact_pct,
             "new": f.new_spot_price * usd} for f in cur["fills"]]
    return {"model": cur["model"], "spot": cur["spot"], "side": side, "rows": rows}


def api_signals(q):
    import pandas as pd

    from . import features
    c = client()
    r = _resolve(q["token"], q.get("chain", "auto"))
    tf = q.get("tf", "5m")
    candles = c.backfill_candles(r, tf, full=False)
    sigs = []
    if len(candles) >= 25:
        df = pd.DataFrame([[x.ts, x.open, x.high, x.low, x.close, x.volume, x.trades] for x in candles],
                          columns=["ts", "open", "high", "low", "close", "volume", "trades"])
        df = features.add_indicators(df)
        last = df.iloc[-1]
        trend = bool(last.ema_9 > last.ema_21)
        sigs.append({"name": f"Trend ({tf} EMA9/21)", "value": "up" if trend else "down",
                     "verdict": "bullish" if trend else "bearish"})
        mom = float(last.mom_10) if last.mom_10 == last.mom_10 else 0.0
        sigs.append({"name": "Momentum 10-bar", "value": f"{mom*100:+.1f}%",
                     "verdict": "bullish" if mom > 0 else "bearish"})
        rsi = float(last.rsi_14) if last.rsi_14 == last.rsi_14 else 50.0
        sigs.append({"name": "RSI(14)", "value": f"{rsi:.0f}",
                     "verdict": "bearish" if rsi > 70 else ("bullish" if rsi < 30 else "neutral")})
        vz = float(last.vol_z) if last.vol_z == last.vol_z else 0.0
        sigs.append({"name": "Volume z-score", "value": f"{vz:+.1f}σ",
                     "verdict": "hot" if vz > 2 else "neutral"})
    # CVD + divergence from recent trades
    trades = c.recent_trades(r)
    if trades:
        ts_sorted = sorted(trades, key=lambda t: t.ts)
        net = sum((t.volume_usd if t.side == "buy" else -t.volume_usd) for t in ts_sorted)
        sigs.append({"name": "CVD (recent tape)", "value": f"{'+' if net>=0 else '-'}${abs(net):,.0f}",
                     "verdict": "bullish" if net > 0 else "bearish"})
        p0, p1 = ts_sorted[0].price_usd, ts_sorted[-1].price_usd
        if p0 and p1:
            price_up = p1 > p0
            if price_up and net < 0:
                sigs.append({"name": "Divergence", "value": "price↑ flow↓", "verdict": "bearish"})
            elif (not price_up) and net > 0:
                sigs.append({"name": "Divergence", "value": "price↓ flow↑", "verdict": "bullish"})
            else:
                sigs.append({"name": "Divergence", "value": "aligned", "verdict": "neutral"})
    # depth to 2% slippage
    cur = c.slippage_curve(r, "buy", [1000, 5000, 10000, 25000, 50000, 100000, 250000])
    if cur:
        ok = [f.notional_usd for f in cur["fills"] if abs(f.price_impact_pct) < 2.0]
        depth = max(ok) if ok else 0
        sigs.append({"name": "Buy depth < 2% slip", "value": f"${depth:,.0f}",
                     "verdict": "info"})
    return {"signals": sigs}


def api_storage(q):
    from .logstore import LogStore, StorageGuard
    db = q.get("db", "data/log.db")
    store = LogStore(db)
    try:
        guard = StorageGuard(store, float(q.get("cap_gb", "2")), float(q.get("min_free_gb", "4")))
        m = guard.metrics()
        c = store.counts()
        return {**m, "trades": c["trades"], "prices": c["prices"],
                "per_token": c["per_token"][:20], "stop_reason": guard.should_stop(), "db": db}
    finally:
        store.close()


def api_discover(q):
    chain = q.get("chain", "solana")
    pools = client().discover(chain, q.get("kind", "new"), int(q.get("limit", "30")))
    return [{"symbol": p.base_symbol, "quote": p.quote_symbol, "base": p.base_address,
             "pool": p.address, "dex": p.dex, "price": p.base_price_usd,
             "liq": p.reserve_usd, "vol24h": p.vol_24h_usd, "txns24h": p.txns_24h,
             "created": p.created_at, "chain": chain} for p in pools]


def api_meta(q):
    r = _resolve(q["token"], q.get("chain", "auto"))
    return client().meta(r)


def api_security(q):
    r = _resolve(q["token"], q.get("chain", "auto"))
    return client().security(r)


def api_launch(q):
    r = _resolve(q["token"], q.get("chain", "auto"))
    return client().launch_analysis(r)


def api_wallet(q):
    w = q.get("wallet")
    if not w:
        return {"error": "missing ?wallet="}
    return client().wallet_holdings(w)


def api_wallet_pnl(q):
    w = q.get("wallet")
    if not w:
        return {"error": "missing ?wallet="}
    return client().wallet_pnl(w, pages=int(q.get("pages", "2")))


def api_portfolio(q):
    ws = [w for w in q.get("wallets", "").split(",") if w.strip()]
    if not ws:
        return {"error": "missing ?wallets="}
    return client().portfolio(ws, pages=int(q.get("pages", "1")))


def api_pulse(q):
    return client().pulse()


def api_top_traders(q):
    r = _resolve(q["token"], q.get("chain", "auto"))
    return {"traders": client().top_traders(r.token)}


def api_tracked_feed(q):
    import json as _json
    wallets = [w for w in q.get("wallets", "").split(",") if w.strip()]
    if not wallets:
        return {"events": [], "cursors": {}}
    try:
        cursors = _json.loads(q["cursors"]) if q.get("cursors") else {}
    except Exception:
        cursors = {}
    return client().tracked_feed(wallets, cursors)


ROUTES = {
    "/api/snapshot": api_snapshot,
    "/api/candles": api_candles,
    "/api/trades": api_trades,
    "/api/holders": api_holders,
    "/api/slippage": api_slippage,
    "/api/signals": api_signals,
    "/api/storage": api_storage,
    "/api/discover": api_discover,
    "/api/meta": api_meta,
    "/api/security": api_security,
    "/api/launch": api_launch,
    "/api/wallet": api_wallet,
    "/api/wallet_pnl": api_wallet_pnl,
    "/api/pulse": api_pulse,
    "/api/top_traders": api_top_traders,
    "/api/tracked_feed": api_tracked_feed,
    "/api/portfolio": api_portfolio,
}

# routes that don't need a ?token= param
TOKENLESS = {"/api/discover", "/api/storage", "/api/wallet", "/api/wallet_pnl",
             "/api/pulse", "/api/tracked_feed", "/api/portfolio"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            html = (STATIC / "index.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")
        fn = ROUTES.get(path)
        if fn:
            q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if "token" not in q and path not in TOKENLESS:
                return self._send(400, {"error": "missing ?token="})
            try:
                return self._send(200, fn(q))
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                return self._send(200, {"error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"error": "not found"})


def serve(port: int = 8787, host: str = "127.0.0.1"):
    srv = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}"
    print(f"tokenscope UI  →  {url}   (ctrl-c to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
        srv.shutdown()


if __name__ == "__main__":
    import sys
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8787)
