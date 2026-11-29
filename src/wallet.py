"""Wallet management — real and paper trading wallets."""

import base58
import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
import httpx
from solders.keypair import Keypair
from solders.pubkey import Pubkey

log = logging.getLogger(__name__)


@dataclass
class _MintFilter:
    mint: Pubkey


class _RpcClient:
    """Minimal synchronous Solana JSON-RPC client over httpx.

    Replaces `solana.rpc.api.Client` so `solana<0.40` is no longer required,
    while matching the interface `Wallet` and unit tests expect.
    """

    def __init__(self, rpc_url: str, timeout: float = 10.0):
        self.rpc_url = rpc_url
        self.http = httpx.Client(timeout=timeout)

    def _post(self, method: str, params: list) -> dict:
        resp = self.http.post(self.rpc_url, json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        })
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"RPC error ({method}): {data['error']}")
        if "result" not in data:
            raise RuntimeError(f"Malformed RPC response ({method})")
        return data["result"]

    def get_balance(self, pubkey: Pubkey) -> SimpleNamespace:
        result = self._post("getBalance", [
            str(pubkey),
            {"commitment": "confirmed"},
        ])
        return SimpleNamespace(value=int(result["value"]))

    def get_token_accounts_by_owner_json_parsed(
        self, owner: Pubkey, opts: _MintFilter
    ) -> SimpleNamespace:
        result = self._post("getTokenAccountsByOwner", [
            str(owner),
            {"mint": str(opts.mint)},
            {"encoding": "jsonParsed", "commitment": "confirmed"},
        ])
        accounts = []
        for item in (result or {}).get("value") or []:
            parsed = ((item.get("account") or {}).get("data") or {}).get("parsed") or {}
            accounts.append(SimpleNamespace(
                account=SimpleNamespace(data=SimpleNamespace(parsed=parsed))
            ))
        return SimpleNamespace(value=accounts)

    def close(self):
        self.http.close()


class Wallet:
    """Real Solana wallet for live trading."""

    def __init__(self, rpc_url: str, private_key: str,
                 fallback_rpc_url: str = ""):
        self.client = _RpcClient(rpc_url)
        self._fallback_client = (
            _RpcClient(fallback_rpc_url)
            if fallback_rpc_url else None
        )
        key_bytes = base58.b58decode(private_key)
        self.keypair = Keypair.from_bytes(key_bytes)
        self.pubkey = str(self.keypair.pubkey())
        self._cached_balance: float = 0.0
        log.info(f"Wallet loaded: {self.pubkey}")

    @property
    def sol_balance(self) -> float:
        return self.get_sol_balance()

    def get_sol_balance(self) -> float:
        for client in [self.client, self._fallback_client]:
            if not client:
                continue
            try:
                resp = client.get_balance(Pubkey.from_string(self.pubkey))
                bal = resp.value / 1e9
                self._cached_balance = bal
                return bal
            except Exception as e:
                log.error(f"Balance error: {type(e).__name__}: {e}")
        return self._cached_balance

    def get_token_amount(self, mint: str) -> tuple[float, int, int] | None:
        """Return (ui_amount, raw_amount, decimals) for a mint.

        None means every RPC failed — the balance is UNKNOWN, not zero.
        (0.0, 0, decimals) means an RPC answered and there are no tokens.
        """
        for client in [self.client, self._fallback_client]:
            if not client:
                continue
            try:
                resp = client.get_token_accounts_by_owner_json_parsed(
                    Pubkey.from_string(self.pubkey),
                    _MintFilter(mint=Pubkey.from_string(mint)),
                )
                raw_total = 0
                decimals = 6
                for acct in resp.value or []:
                    amount = acct.account.data.parsed["info"]["tokenAmount"]
                    raw_total += int(amount["amount"])
                    decimals = int(amount["decimals"])
                return raw_total / (10 ** decimals), raw_total, decimals
            except Exception as e:
                log.error(f"Token balance error: {type(e).__name__}: {e}")
        return None  # All RPCs failed — caller must not assume 0

    def get_token_balance(self, mint: str) -> float | None:
        """Return token balance, or None if all RPCs failed."""
        amount = self.get_token_amount(mint)
        return amount[0] if amount is not None else None

    def close(self):
        for client in [self.client, self._fallback_client]:
            if client and hasattr(client, "close"):
                client.close()


@dataclass
class PaperPosition:
    mint: str
    symbol: str
    tokens: float
    sol_cost: float
    entry_price: float
    entry_time: float


class PaperWallet:
    """Simulated wallet for paper trading with real market data."""

    def __init__(self, initial_sol: float = 5.0,
                 balance_sol: float | None = None):
        self.initial_sol = initial_sol
        self.sol_balance = initial_sol if balance_sol is None else balance_sol
        self.positions: dict[str, PaperPosition] = {}
        self.trade_log: list[dict] = []
        self.total_pnl = 0.0
        self.pubkey = "PAPER_WALLET"
        self.keypair = None
        log.info(f"💵 Paper wallet: {self.sol_balance:.4f} SOL (initial: {self.initial_sol:.4f} SOL)")

    def get_sol_balance(self) -> float:
        return self.sol_balance

    def get_token_balance(self, mint: str) -> float:
        pos = self.positions.get(mint)
        return pos.tokens if pos else 0.0

    def get_token_amount(self, mint: str) -> tuple[float, int, int]:
        tokens = self.get_token_balance(mint)
        return tokens, int(tokens * 1e6), 6

    def restore_position(self, mint: str, symbol: str, tokens: float,
                         sol_cost: float, entry_price: float,
                         entry_time: float):
        """Re-hydrate an open paper position on crash recovery without
        deducting `sol_balance` a second time."""
        self.positions[mint] = PaperPosition(
            mint=mint, symbol=symbol, tokens=tokens,
            sol_cost=sol_cost, entry_price=entry_price,
            entry_time=entry_time,
        )

    def buy(self, mint: str, symbol: str, sol_amount: float,
            tokens: float, price_usd: float) -> bool:
        if sol_amount > self.sol_balance:
            log.warning(f"Paper: insufficient SOL ({self.sol_balance:.4f})")
            return False
        self.sol_balance -= sol_amount
        if mint in self.positions:
            pos = self.positions[mint]
            pos.tokens += tokens
            pos.sol_cost += sol_amount
        else:
            self.positions[mint] = PaperPosition(
                mint=mint, symbol=symbol, tokens=tokens,
                sol_cost=sol_amount, entry_price=price_usd,
                entry_time=time.time(),
            )
        self.trade_log.append({
            "time": time.time(), "action": "buy", "mint": mint,
            "symbol": symbol, "sol": sol_amount, "tokens": tokens,
            "price": price_usd,
        })
        log.info(f"📗 PAPER BUY: {symbol} | {sol_amount:.4f} SOL → {tokens:.2f} tokens")
        return True

    def sell(self, mint: str, token_amount: float, sol_received: float,
             price_usd: float) -> float:
        pos = self.positions.get(mint)
        if not pos:
            # Never drop proceeds if a position was opened outside PaperWallet.buy
            self.sol_balance += sol_received
            log.warning(f"Paper sell for untracked mint {mint[:8]}... — credited {sol_received:.4f} SOL")
            return 0.0
        ratio = min(token_amount / pos.tokens, 1.0) if pos.tokens > 0 else 1.0
        sol_cost_portion = pos.sol_cost * ratio
        pnl = sol_received - sol_cost_portion
        self.total_pnl += pnl

        pos.tokens -= token_amount
        pos.sol_cost -= sol_cost_portion
        self.sol_balance += sol_received

        if pos.tokens < 0.001:
            del self.positions[mint]

        self.trade_log.append({
            "time": time.time(), "action": "sell", "mint": mint,
            "symbol": pos.symbol, "sol": sol_received,
            "tokens": token_amount, "price": price_usd, "pnl": pnl,
        })
        emoji = "🟢" if pnl >= 0 else "🔴"
        pnl_pct = (pnl / sol_cost_portion * 100) if sol_cost_portion > 0 else 0
        log.info(f"{emoji} PAPER SELL: {pos.symbol} | {sol_received:.4f} SOL | PnL: {pnl:+.4f} ({pnl_pct:+.1f}%)")
        return pnl

    def get_summary(self) -> dict:
        invested = sum(p.sol_cost for p in self.positions.values())
        total_value = self.sol_balance + invested
        overall_pnl = total_value - self.initial_sol
        return {
            "sol_balance": self.sol_balance,
            "positions": len(self.positions),
            "total_pnl": overall_pnl,
            "total_value": total_value,
            "roi_pct": (overall_pnl / self.initial_sol * 100) if self.initial_sol > 0 else 0.0,
        }
