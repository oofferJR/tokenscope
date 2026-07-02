"""Built-in plugins shipped with tokenscope. Serves as the reference for the API."""
from __future__ import annotations

from . import register
from .base import Strategy


@register("strategy", "fresh_sniper")
class FreshSniper(Strategy):
    """Alert/paper sniper. Watches Pulse new-pairs, applies reject-by-default
    safety gates (mint/freeze renounced, low dev%, low top-10, no Token-2022 rug
    ext) + a Jupiter sellability probe (honeypot check), then routes a buy through
    the DISARMED ExecutionEngine (dry-run unless armed). Free-tier: this is a
    slower, less-contested play — it will not win contested races (see README).

    config: max_dev, max_top10, min_liq, usd, arm (bool), webhook."""
    name = "fresh_sniper"
    description = "safety-gated new-pair sniper (dry-run by default)"

    def __init__(self, ctx):
        super().__init__(ctx)
        c = ctx.config
        self.seen: set[str] = set()
        self.max_dev = float(c.get("max_dev", 5))
        self.max_top10 = float(c.get("max_top10", 30))
        self.min_liq = float(c.get("min_liq", 2000))
        self.usd = float(c.get("usd", 50))
        self.arm = bool(c.get("arm", False))

    def on_pulse(self, cards):
        for card in cards:
            mint = card.get("id")
            if not mint or mint in self.seen:
                continue
            # cheap pre-filters straight off the card
            if card.get("mint_ok") is False or card.get("freeze_ok") is False:
                continue
            if card.get("dev_pct") is not None and card["dev_pct"] > self.max_dev:
                continue
            if card.get("liquidity") is not None and card["liquidity"] < self.min_liq:
                continue
            self.seen.add(mint)
            self._evaluate(mint, card)

    def _evaluate(self, mint, card):
        s = self.ctx.scope
        try:
            r = s.resolve(mint, "solana")
        except Exception:
            return
        sec = s.security(r)
        # hard gates — reject by default
        if not sec.get("mint_renounced") or not sec.get("freeze_renounced"):
            return
        if sec.get("token2022_risk"):
            self.ctx.log(f"[fresh_sniper] ✗ {r.symbol} token-2022 rug ext: {sec.get('token2022_risk')}")
            return
        if sec.get("top10_pct") is not None and sec["top10_pct"] > self.max_top10:
            return
        if sec.get("dev_pct") is not None and sec["dev_pct"] > self.max_dev:
            return
        # sellability probe (honeypot): must have a buy route AND a sell route
        try:
            plan = self.ctx.execution.plan(r, "buy", usd=self.usd)
            sell = self.ctx.execution.plan(r, "sell", amount_tokens=max(plan.out_amount * 0.5, 1))
            if sell.out_amount <= 0:
                self.ctx.log(f"[fresh_sniper] ✗ {r.symbol} honeypot (no sell route)")
                return
        except Exception:
            return
        self.ctx.log(f"[fresh_sniper] ✓ CANDIDATE {r.symbol} {mint[:8]} "
                     f"liq=${(card.get('liquidity') or 0):,.0f} dev={sec.get('dev_pct')}% "
                     f"top10={sec.get('top10_pct')}% mig={sec.get('migration_pct')}")
        self.ctx.emit({"event": "sniper_candidate", "mint": mint, "symbol": r.symbol,
                       "security": sec, "usd": self.usd})
        res = self.ctx.execution.execute(plan, arm=self.arm)
        self.ctx.log(f"[fresh_sniper]   {'SENT ' + res.signature if res.sent else 'DRY-RUN (' + res.reason + ')'}")
