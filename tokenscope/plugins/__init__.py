"""Plugin registry + discovery.

Register with @register(kind, name). Discover from two places:
  1. drop-in files:  ~/.tokenscope/plugins/*.py   (prototype by dropping one file)
  2. pip packages:   entry_points group 'tokenscope.plugins'
Signals also self-inject into backtest.SIGNALS so `backtest --strategy <name>` works.
"""
from __future__ import annotations

import glob
import importlib.util
import os

from .base import Plugin, PluginContext, Strategy, Tool

_REGISTRY: dict[str, dict] = {"tool": {}, "strategy": {}, "signal": {}}
_DISCOVERED = False


def register(kind: str = "strategy", name: str | None = None):
    """@register('tool'|'strategy'|'signal', name=...). For 'signal', obj is a
    df->position callable and is also added to backtest.SIGNALS."""
    def deco(obj):
        n = name or getattr(obj, "name", None) or getattr(obj, "__name__", str(obj))
        _REGISTRY.setdefault(kind, {})[n] = obj
        if kind == "signal":
            try:
                from .. import backtest
                backtest.SIGNALS[n] = obj
            except Exception:
                pass
        return obj
    return deco


def discover() -> None:
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True
    # built-ins
    try:
        from . import builtin  # noqa: F401  (registers built-in plugins)
    except Exception:
        pass
    # drop-in dir
    d = os.path.expanduser("~/.tokenscope/plugins")
    for f in sorted(glob.glob(os.path.join(d, "*.py"))):
        try:
            spec = importlib.util.spec_from_file_location(f"tsplugin_{os.path.basename(f)[:-3]}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception as e:  # noqa: BLE001
            print(f"[plugins] failed to load {f}: {e}")
    # installed packages
    try:
        from importlib.metadata import entry_points
        eps = entry_points()
        group = eps.select(group="tokenscope.plugins") if hasattr(eps, "select") else eps.get("tokenscope.plugins", [])
        for ep in group:
            try:
                ep.load()
            except Exception:
                pass
    except Exception:
        pass


def get(kind: str, name: str):
    return _REGISTRY.get(kind, {}).get(name)


def all_plugins() -> dict:
    return _REGISTRY


__all__ = ["register", "discover", "get", "all_plugins", "Plugin", "Tool", "Strategy", "PluginContext"]
