"""Rate-limited HTTP with retry/backoff. Free public APIs throttle hard, so every
source goes through a per-instance token bucket and retries 429/5xx politely."""
from __future__ import annotations

import threading
import time

import httpx


class TokenBucket:
    """Simple thread-safe token bucket. rate = sustained requests/sec."""

    def __init__(self, rate_per_sec: float, capacity: float | None = None):
        self.rate = rate_per_sec
        self.capacity = capacity if capacity is not None else max(1.0, rate_per_sec)
        self.tokens = self.capacity
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def take(self) -> None:
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
                self.last = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate
            time.sleep(wait)


class Http:
    """Thin httpx wrapper: rate limit + retry. Use one per upstream API."""

    def __init__(self, rate_per_sec: float, headers: dict | None = None, timeout: float = 30.0):
        self.bucket = TokenBucket(rate_per_sec)
        self.client = httpx.Client(
            headers=headers or {"accept": "application/json", "user-agent": "tokenscope/0.1"},
            timeout=timeout,
            follow_redirects=True,
        )
        self._cache: dict = {}  # (url, params) -> (expiry_monotonic, value)

    def get_json(self, url: str, params: dict | None = None, retries: int = 4, ttl: float = 0.0):
        """ttl>0 caches the successful response for that many seconds — collapses
        the many redundant calls (token_info, reserves, candles on poll) that were
        blowing the free-tier rate limit. ttl=0 keeps the old uncached behavior."""
        key = None
        if ttl > 0:
            key = (url, tuple(sorted((params or {}).items())))
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self.bucket.take()
            try:
                r = self.client.get(url, params=params)
                if r.status_code == 429:
                    wait = _retry_after(r, attempt)
                    time.sleep(wait)
                    continue
                if r.status_code >= 500:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                data = r.json()
                if key is not None and data is not None:
                    if len(self._cache) > 500:  # prune expired so it can't grow forever
                        now = time.monotonic()
                        self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
                    self._cache[key] = (time.monotonic() + ttl, data)
                return data
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_exc = e
                time.sleep(min(2 ** attempt, 20))
        if last_exc:
            raise last_exc
        raise RuntimeError(f"request failed after retries: {url}")

    def post_json(self, url: str, payload: dict, retries: int = 4):
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self.bucket.take()
            try:
                r = self.client.post(url, json=payload)
                if r.status_code == 429:
                    time.sleep(_retry_after(r, attempt))
                    continue
                if r.status_code >= 500:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                r.raise_for_status()
                return r.json()
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_exc = e
                time.sleep(min(2 ** attempt, 20))
        if last_exc:
            raise last_exc
        raise RuntimeError(f"request failed after retries: {url}")

    def close(self):
        self.client.close()


def _retry_after(r: httpx.Response, attempt: int) -> float:
    hdr = r.headers.get("Retry-After")
    if hdr:
        try:
            return min(float(hdr), 30.0)
        except ValueError:
            pass
    return min(2 ** attempt, 30.0)
