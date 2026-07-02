"""Solana RPC source — holder data + supply, with endpoint failover.

Tries a priority list of endpoints (Helius -> Alchemy -> public) and uses the
first that answers. If the working endpoint is Helius, holders come from the DAS
getTokenAccounts call (full per-owner enumeration, GMGN-grade). Otherwise it
falls back to getTokenLargestAccounts (top ~20 token accounts). API keys are
never surfaced in errors.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import httpx

from .. import config
from ..http import Http
from ..models import Holder

PUBLIC_RPC = config.PUBLIC_SOL_RPC
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


@dataclass
class HolderReport:
    holders: list[Holder] = field(default_factory=list)
    total_holders: int = 0       # -1 if unknown (top-N method)
    method: str = ""
    provider: str = ""
    supply: float = 0.0


class SolanaRPC:
    def __init__(self, endpoints: str | list[str] | None = None,
                 sig_endpoints: list[str] | None = None, rate_per_sec: float = 3.0):
        # account pool = getTokenAccountsByOwner/getProgramAccounts/getAccountInfo/...
        # sig pool     = getSignaturesForAddress/getTransaction (PublicNode-first)
        if isinstance(endpoints, str):
            endpoints = [endpoints]
        self.account_pool = endpoints or config.solana_account_endpoints()
        self.sig_pool = sig_endpoints or (endpoints if endpoints else config.solana_sig_endpoints())
        self.active: dict[str, str] = {}  # "acct"|"sig" -> last-good url
        self.http = Http(rate_per_sec)

    def _pool(self, sig: bool):
        return (self.sig_pool, "sig") if sig else (self.account_pool, "acct")

    def _call(self, method: str, params, sig: bool = False):
        """Route to the right pool; first endpoint to answer wins and sticks."""
        pool, key = self._pool(sig)
        payload = {"jsonrpc": "2.0", "id": "tokenscope", "method": method, "params": params}
        active = self.active.get(key)
        order = ([active] if active else []) + [e for e in pool if e != active]
        last_err = None
        for ep in order:
            try:
                data = self.http.post_json(ep, payload)
                if data and "error" in data:
                    last_err = RuntimeError(f"{method}: {data['error'].get('message', data['error'])}")
                    continue
                self.active[key] = ep
                return (data or {}).get("result")
            except httpx.HTTPStatusError as e:
                last_err = RuntimeError(f"{method}: HTTP {e.response.status_code} from "
                                        f"{config.rpc_provider_name(ep)}")
            except Exception as e:  # noqa: BLE001
                last_err = RuntimeError(f"{method}: {type(e).__name__} from {config.rpc_provider_name(ep)}")
        if last_err:
            raise last_err
        return None

    def _call_batch(self, requests: list[tuple[str, list]], sig: bool = False):
        """JSON-RPC batch: list of (method, params) -> list of results (by order)."""
        if not requests:
            return []
        pool, key = self._pool(sig)
        payload = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p}
                   for i, (m, p) in enumerate(requests)]
        active = self.active.get(key)
        order = ([active] if active else []) + [e for e in pool if e != active]
        last_err = None
        for ep in order:
            try:
                data = self.http.post_json(ep, payload)
                if isinstance(data, list):
                    self.active[key] = ep
                    out: list = [None] * len(requests)
                    for item in data:
                        i = item.get("id")
                        if isinstance(i, int) and 0 <= i < len(out):
                            out[i] = item.get("result")
                    return out
            except httpx.HTTPStatusError as e:
                last_err = RuntimeError(f"batch: HTTP {e.response.status_code} from "
                                        f"{config.rpc_provider_name(ep)}")
            except Exception as e:  # noqa: BLE001
                last_err = RuntimeError(f"batch: {type(e).__name__} from {config.rpc_provider_name(ep)}")
        if last_err:
            raise last_err
        return [None] * len(requests)

    @property
    def provider(self) -> str:
        act = self.active.get("acct") or self.active.get("sig")
        return config.rpc_provider_name(act) if act else "none"

    # ---- raw reconstruction primitives ----
    def get_signatures(self, address: str, before: str | None = None,
                       until: str | None = None, limit: int = 1000) -> list[dict]:
        opts: dict = {"limit": min(limit, 1000)}
        if before:
            opts["before"] = before
        if until:
            opts["until"] = until
        return self._call("getSignaturesForAddress", [address, opts], sig=True) or []

    def get_transaction(self, signature: str) -> dict | None:
        return self._call("getTransaction", [signature, {
            "maxSupportedTransactionVersion": 0, "encoding": "jsonParsed",
            "commitment": "confirmed"}], sig=True)

    def get_transactions_batch(self, signatures: list[str], chunk: int = 50) -> list[dict | None]:
        out: list[dict | None] = []
        cfg = {"maxSupportedTransactionVersion": 0, "encoding": "jsonParsed", "commitment": "confirmed"}
        for i in range(0, len(signatures), chunk):
            block = signatures[i:i + chunk]
            results = self._call_batch([("getTransaction", [s, cfg]) for s in block], sig=True)
            out.extend(results)
        return out

    def mint_security(self, mint: str) -> dict:
        """Mint/freeze authority (None = renounced) + decimals/supply + Token-2022
        rug-extension scan (PermanentDelegate / TransferHook / high TransferFee /
        default-frozen / MintCloseAuthority) — a live 2026 honeypot class."""
        res = self._call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        val = (res or {}).get("value", {}) or {}
        data = val.get("data", {})
        info = data.get("parsed", {}).get("info", {}) if isinstance(data, dict) else {}
        dec = int(info.get("decimals") or 0)
        raw = float(info.get("supply") or 0)
        risk = []
        FLAG = {"permanentDelegate": "permanent-delegate", "transferHook": "transfer-hook",
                "mintCloseAuthority": "mint-close-authority"}
        for ext in info.get("extensions") or []:
            name = ext.get("extension")
            if name in FLAG:
                risk.append(FLAG[name])
            elif name == "defaultAccountState" and (ext.get("state") or {}).get("accountState") == "frozen":
                risk.append("default-frozen")
            elif name == "transferFeeConfig":
                bps = ((ext.get("state") or {}).get("newerTransferFee") or {}).get("transferFeeBasisPoints")
                if bps and int(bps) > 500:
                    risk.append(f"transfer-fee-{bps}bps")
        return {"mint_authority": info.get("mintAuthority"),
                "freeze_authority": info.get("freezeAuthority"),
                "decimals": dec, "supply": raw / (10 ** dec) if dec else raw,
                "program": val.get("owner"), "token2022_risk": risk or None}

    def wallet_holdings(self, owner: str) -> dict:
        """All SPL balances (Token + Token-2022 programs, merged) + native SOL.
        Returns {'tokens': {mint: uiAmount}, 'sol': float}."""
        tokens: dict[str, float] = {}
        for prog in (TOKEN_PROGRAM, TOKEN_2022):
            res = self._call("getTokenAccountsByOwner",
                             [owner, {"programId": prog}, {"encoding": "jsonParsed"}])
            for a in (res or {}).get("value", []):
                try:
                    info = a["account"]["data"]["parsed"]["info"]
                    amt = float(info["tokenAmount"]["uiAmount"] or 0)
                    if amt > 0:
                        tokens[info["mint"]] = tokens.get(info["mint"], 0.0) + amt
                except (KeyError, TypeError):
                    pass
        bal = self._call("getBalance", [owner])
        lamports = (bal or {}).get("value", 0) if isinstance(bal, dict) else (bal or 0)
        return {"tokens": tokens, "sol": lamports / 1e9}

    def wallet_token_balance(self, owner: str, mint: str) -> float:
        """Total uiAmount of `mint` held by `owner` (sums all their token accounts)."""
        res = self._call("getTokenAccountsByOwner",
                         [owner, {"mint": mint}, {"encoding": "jsonParsed"}])
        total = 0.0
        for a in (res or {}).get("value", []):
            try:
                total += float(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0)
            except (KeyError, TypeError):
                pass
        return total

    def supply(self, mint: str) -> tuple[float, int]:
        res = self._call("getTokenSupply", [mint])
        v = (res or {}).get("value", {})
        return float(v.get("uiAmount") or 0.0), int(v.get("decimals") or 0)

    # ---- top-N path (any RPC) ----
    def _largest_accounts(self, mint: str) -> list[dict]:
        res = self._call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
        return (res or {}).get("value", [])

    def _owners(self, token_accounts: list[str]) -> dict[str, str]:
        if not token_accounts:
            return {}
        res = self._call("getMultipleAccounts",
                         [token_accounts, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        owners: dict[str, str] = {}
        for key, acc in zip(token_accounts, (res or {}).get("value", [])):
            if not acc:
                continue
            try:
                owners[key] = acc["data"]["parsed"]["info"].get("owner", "")
            except (KeyError, TypeError):
                pass
        return owners

    def _top_n_report(self, mint: str) -> HolderReport:
        supply, _dec = self.supply(mint)
        accts = self._largest_accounts(mint)
        owners = self._owners([a["address"] for a in accts])
        holders = []
        for a in accts:
            amt = float(a.get("uiAmount") or 0.0)
            holders.append(Holder(
                address=a["address"], owner=owners.get(a["address"], ""),
                amount=amt, pct=(amt / supply * 100.0) if supply else 0.0))
        return HolderReport(holders=holders, total_holders=-1,
                            method="getTokenLargestAccounts(top20)",
                            provider=self.provider, supply=supply)

    # ---- full path (Helius DAS) ----
    def _das_report(self, mint: str, top: int = 50, max_accounts: int = 200_000) -> HolderReport:
        supply, decimals = self.supply(mint)
        bal: dict[str, float] = defaultdict(float)
        page, seen = 1, 0
        while seen < max_accounts:
            res = self._call("getTokenAccounts",
                             {"mint": mint, "page": page, "limit": 1000,
                              "options": {"showZeroBalance": False}})
            accs = (res or {}).get("token_accounts", [])
            if not accs:
                break
            for a in accs:
                raw = int(a.get("amount") or 0)
                if raw > 0:
                    bal[a.get("owner", "")] += raw / (10 ** decimals)
            seen += len(accs)
            if len(accs) < 1000:
                break
            page += 1
        holders = [Holder(address=o, owner=o, amount=amt,
                          pct=(amt / supply * 100.0) if supply else 0.0)
                   for o, amt in bal.items()]
        holders.sort(key=lambda h: h.amount, reverse=True)
        return HolderReport(holders=holders[:top], total_holders=len(bal),
                            method="DAS getTokenAccounts(full)",
                            provider=self.provider, supply=supply)

    def holder_report(self, mint: str, top: int = 50) -> HolderReport:
        # establish a working endpoint first (so we know if DAS is available)
        try:
            self.supply(mint)
        except Exception:
            pass
        if any("helius" in v for v in self.active.values()):
            try:
                return self._das_report(mint, top=top)
            except Exception:
                pass  # fall through to top-N on next working endpoint
        return self._top_n_report(mint)

    def top_holders(self, mint: str) -> list[Holder]:
        return self.holder_report(mint).holders
