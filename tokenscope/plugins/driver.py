"""Run a Strategy plugin by feeding it the live loops already in tokenscope."""
from __future__ import annotations

import time

from . import get
from .base import PluginContext


def _make_emit(config: dict, log):
    url = config.get("webhook")
    if not url:
        return lambda payload: None

    def emit(payload):
        try:
            import httpx
            httpx.post(url, json=payload, timeout=8)
        except Exception as e:  # noqa: BLE001
            log(f"[emit] webhook failed: {type(e).__name__}")
    return emit


def run_strategy(scope, name: str, config: dict | None = None, interval: int = 8,
                 log=print):
    cls = get("strategy", name)
    if not cls:
        raise ValueError(f"no strategy plugin named {name!r}")
    config = config or {}
    ctx = PluginContext(scope=scope, config=config, log=log, emit=_make_emit(config, log))
    strat = cls(ctx)
    log(f"[{name}] running (pulse-driven, every {interval}s; ctrl-c to stop)")
    while True:
        try:
            p = scope.pulse()
            strat.on_pulse((p.get("new") or []) + (p.get("graduating") or []))
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"[{name}] cycle error: {type(e).__name__}: {e}")
        time.sleep(interval)
