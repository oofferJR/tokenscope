"""Execution engine — Solana, via Jupiter. SAFE BY DEFAULT.

The kill-switch is DISARMED unless ALL of these hold:
  1. caller passes arm=True
  2. env TOKENSCOPE_ARMED == "1"
  3. no KILL file at ~/.tokenscope/KILL
  4. a wallet key is available
Otherwise every call is a dry run that returns the plan and sends NOTHING.

`plan()` and `quote` never move money and are always safe to call. Signing/
sending is isolated in execute() behind the switch above; solders/solana are
imported lazily so the rest of the tool never depends on them.
"""
from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from pathlib import Path

from .jupiter import USDC, WSOL, Jupiter

KILL_FILE = Path.home() / ".tokenscope" / "KILL"


@dataclass
class TradePlan:
    side: str
    token: str
    symbol: str
    input_mint: str
    output_mint: str
    in_amount: float
    in_symbol: str
    out_amount: float        # estimated
    out_symbol: str
    min_out: float           # worst-case at slippage tolerance
    price_impact_pct: float  # Jupiter (all routes)
    model_impact_pct: float  # our single-pool AMM model
    route: list[str]
    usd: float
    slippage_bps: int
    quote: dict = field(repr=False, default_factory=dict)


@dataclass
class ExecutionResult:
    sent: bool
    dry_run: bool
    reason: str
    plan: TradePlan | None = None
    signature: str = ""


class ExecutionEngine:
    def __init__(self, client):
        self.client = client
        self.jup = Jupiter()

    def _decimals(self, r) -> int:
        info = self.client.gt.token_info(r.chain, r.token)
        d = info.get("decimals")
        return int(d) if d is not None else 6

    # ---- planning (always safe, no funds) ----
    def plan(self, r, side: str, usd: float | None = None,
             amount_tokens: float | None = None, slippage_bps: int = 100) -> TradePlan:
        if r.chain != "solana":
            raise NotImplementedError("execution is Solana/Jupiter only for now")
        side = side.lower()
        dec = self._decimals(r)
        sol_px = self.client.sol_price_usd()
        res = self.client.reserves(r)
        price = res.price_usd if res else r.pool.base_price_usd

        if side == "buy":
            if usd is None:
                raise ValueError("buy needs usd=")
            in_human = usd / sol_px if sol_px else 0.0
            amount_raw = int(in_human * 1e9)
            input_mint, output_mint = WSOL, r.token
            in_sym, out_sym, out_dec = "SOL", (r.symbol or "TOKEN"), dec
            notional = usd
        else:
            if amount_tokens is None:
                if usd is None:
                    raise ValueError("sell needs amount_tokens= or usd=")
                amount_tokens = usd / price if price else 0.0
            in_human = amount_tokens
            amount_raw = int(amount_tokens * (10 ** dec))
            input_mint, output_mint = r.token, WSOL
            in_sym, out_sym, out_dec = (r.symbol or "TOKEN"), "SOL", 9
            notional = (usd if usd is not None else amount_tokens * price)

        q = self.jup.quote(input_mint, output_mint, amount_raw, slippage_bps)
        if not q or "outAmount" not in q:
            raise RuntimeError("no Jupiter route for that pair/size")
        out_human = int(q["outAmount"]) / (10 ** out_dec)
        min_out = int(q["otherAmountThreshold"]) / (10 ** out_dec)
        pi = float(q.get("priceImpactPct") or 0.0) * 100.0
        route = [rp.get("swapInfo", {}).get("label", "?") for rp in q.get("routePlan", [])]

        model_impact = 0.0
        try:
            cur = self.client.slippage_curve(r, side, [notional])
            if cur and cur["fills"]:
                model_impact = cur["fills"][0].price_impact_pct
        except Exception:
            pass

        return TradePlan(side=side, token=r.token, symbol=r.symbol or "", input_mint=input_mint,
                         output_mint=output_mint, in_amount=in_human, in_symbol=in_sym,
                         out_amount=out_human, out_symbol=out_sym, min_out=min_out,
                         price_impact_pct=pi, model_impact_pct=model_impact, route=route,
                         usd=notional, slippage_bps=slippage_bps, quote=q)

    # ---- kill-switch ----
    def arm_status(self, arm: bool) -> tuple[bool, str]:
        if KILL_FILE.exists():
            return False, f"KILL file present ({KILL_FILE}) — refusing"
        if not arm:
            return False, "disarmed (pass --arm)"
        if os.environ.get("TOKENSCOPE_ARMED") != "1":
            return False, "env TOKENSCOPE_ARMED != 1"
        return True, "ARMED"

    # ---- execution (gated) ----
    def execute(self, plan: TradePlan, wallet: str | None = None, arm: bool = False) -> ExecutionResult:
        ok, reason = self.arm_status(arm)
        if not ok:
            return ExecutionResult(sent=False, dry_run=True, reason=reason, plan=plan)
        kp = self._load_wallet(wallet)
        if kp is None:
            return ExecutionResult(sent=False, dry_run=True,
                                   reason="no wallet key (set TOKENSCOPE_WALLET)", plan=plan)
        sw = self.jup.swap_tx(plan.quote, str(kp.pubkey()))
        if not sw or "swapTransaction" not in sw:
            return ExecutionResult(sent=False, dry_run=False, reason="swap build failed", plan=plan)
        sig = self._sign_send(sw["swapTransaction"], kp)
        return ExecutionResult(sent=True, dry_run=False, reason="sent", plan=plan, signature=sig)

    def _load_wallet(self, wallet: str | None):
        src = wallet or os.environ.get("TOKENSCOPE_WALLET")
        if not src:
            return None
        try:
            from solders.keypair import Keypair
        except ImportError as e:
            raise RuntimeError("signing needs 'solders' (pip install solders solana)") from e
        p = Path(src)
        if p.exists():
            txt = p.read_text().strip()
            if txt.startswith("["):
                import json
                return Keypair.from_bytes(bytes(json.loads(txt)))
            return Keypair.from_base58_string(txt)
        return Keypair.from_base58_string(src)  # treat as raw base58 secret

    def _sign_send(self, b64tx: str, kp) -> str:
        from solders.transaction import VersionedTransaction
        raw = base64.b64decode(b64tx)
        unsigned = VersionedTransaction.from_bytes(raw)
        signed = VersionedTransaction(unsigned.message, [kp])
        payload = base64.b64encode(bytes(signed)).decode()
        res = self.client.sol._call("sendTransaction",
                                    [payload, {"encoding": "base64", "skipPreflight": False,
                                               "maxRetries": 3}])
        return res or ""
