"""Buys/sells through Jupiter Ultra. PaperExecutor uses the same real quotes but sends nothing."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .config import LAMPORTS_PER_SOL, SOL_MINT, Config
from .db import DB
from .jupiter import JupiterClient, JupiterError

log = logging.getLogger(__name__)


@dataclass
class Fill:
    in_amount: int
    out_amount: int
    signature: str


class SwapFailed(RuntimeError):
    pass


class BaseExecutor:
    paper: bool

    def __init__(self, client: JupiterClient):
        self.client = client

    def quote_buy(self, mint: str, lamports: int) -> int:
        return int(self.client.order(SOL_MINT, mint, lamports)["outAmount"])

    def quote_sell(self, mint: str, token_amount: int) -> int:
        return int(self.client.order(mint, SOL_MINT, token_amount)["outAmount"])

    def sol_balance(self) -> float: ...
    def token_balance(self, mint: str) -> int | None: ...
    def buy(self, mint: str, lamports: int) -> Fill: ...
    def sell(self, mint: str, token_amount: int) -> Fill: ...


class PaperExecutor(BaseExecutor):
    paper = True

    def __init__(self, client: JupiterClient, db: DB, cfg: Config):
        super().__init__(client)
        self.db = db
        if db.get("paper_sol") is None:
            db.put("paper_sol", cfg.paper_start_sol)

    def sol_balance(self) -> float:
        return float(self.db.get("paper_sol"))

    def token_balance(self, mint: str) -> int | None:
        return None

    def buy(self, mint: str, lamports: int) -> Fill:
        bal = self.sol_balance()
        if lamports / LAMPORTS_PER_SOL > bal:
            raise SwapFailed("paper balance too low")
        out = self.quote_buy(mint, lamports)
        self.db.put("paper_sol", bal - lamports / LAMPORTS_PER_SOL)
        return Fill(lamports, out, "paper")

    def sell(self, mint: str, token_amount: int) -> Fill:
        out = self.quote_sell(mint, token_amount)
        self.db.put("paper_sol", self.sol_balance() + out / LAMPORTS_PER_SOL)
        return Fill(token_amount, out, "paper")


class LiveExecutor(BaseExecutor):
    paper = False

    def __init__(self, client: JupiterClient, private_key: str):
        super().__init__(client)
        from .wallet import load_keypair
        self.keypair = load_keypair(private_key)
        self.address = str(self.keypair.pubkey())
        log.info("live wallet: %s", self.address)

    def _holdings(self) -> dict:
        return self.client.holdings(self.address)

    def sol_balance(self) -> float:
        h = self._holdings()
        return int(h.get("amount", 0)) / LAMPORTS_PER_SOL

    def token_balance(self, mint: str) -> int | None:
        try:
            accts = (self._holdings().get("tokens") or {}).get(mint) or []
            return sum(int(a.get("amount", 0)) for a in accts)
        except JupiterError:
            return None

    def _swap(self, input_mint: str, output_mint: str, amount: int) -> Fill:
        from .wallet import sign_transaction_b64
        order = self.client.order(input_mint, output_mint, amount, taker=self.address)
        tx = order.get("transaction")
        if not tx:
            raise SwapFailed(f"no transaction returned: {order.get('errorMessage') or order.get('error')}")
        signed = sign_transaction_b64(tx, self.keypair)
        res = self.client.execute(signed, order["requestId"])
        if res.get("status") != "Success":
            raise SwapFailed(f"execute failed: code={res.get('code')} {res.get('error')} sig={res.get('signature')}")
        out = int(res.get("outputAmountResult") or res.get("totalOutputAmount") or order["outAmount"])
        inp = int(res.get("inputAmountResult") or res.get("totalInputAmount") or amount)
        return Fill(inp, out, res.get("signature", ""))

    def buy(self, mint: str, lamports: int) -> Fill:
        return self._swap(SOL_MINT, mint, lamports)

    def sell(self, mint: str, token_amount: int) -> Fill:
        return self._swap(mint, SOL_MINT, token_amount)
