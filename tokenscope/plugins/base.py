"""Custom-tools / plugin API — build your own tools on top of tokenscope.

Three flavors, one base class:
  - Tool     : adds a `tokenscope <name>` CLI subcommand (+ optional web routes)
  - Strategy : event-driven — on_pulse / on_trade / on_wallet_event / on_token
  - Signal   : a df->position callable auto-injected into backtest.SIGNALS

Plugins never touch RPC/sources directly. They get a PluginContext with the
read-only TokenScope facade, config, a logger, an outbound emit(), and a LAZY
execution engine that is the SAME kill-switched ExecutionEngine — trading cannot
bypass arm=True + TOKENSCOPE_ARMED=1 + wallet + no-KILL.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class PluginContext:
    scope: Any                       # resolve.TokenScope (stable data facade)
    config: dict = field(default_factory=dict)
    log: Callable[[str], None] = print
    emit: Callable[[dict], None] = lambda payload: None   # outbound webhook/notify hook
    _engine: Any = None

    @property
    def execution(self):
        """The SAME gated ExecutionEngine — no bypass of the kill-switch."""
        if self._engine is None:
            from ..execution import ExecutionEngine
            self._engine = ExecutionEngine(self.scope)
        return self._engine


class Plugin:
    name: str = "plugin"
    description: str = ""

    def __init__(self, ctx: PluginContext):
        self.ctx = ctx


class Tool(Plugin):
    """A custom CLI command (+ optional web API routes)."""
    def add_cli_args(self, parser):  # noqa: D401
        pass

    def run_cli(self, args):
        raise NotImplementedError

    def web_routes(self) -> dict:
        """{'/api/<name>': handler(query_dict)->json}"""
        return {}


class Strategy(Plugin):
    """Event-driven plugin. Override the hooks you need; the driver feeds them
    from the live loops already in tokenscope."""
    def on_token(self, resolved):
        pass

    def on_pulse(self, cards: list):
        pass

    def on_trade(self, trade):
        pass

    def on_wallet_event(self, event: dict):
        pass
