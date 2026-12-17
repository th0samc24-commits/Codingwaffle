from __future__ import annotations

import logging
import time

from .config import LAMPORTS_PER_SOL, SOL_MINT, Config
from .db import DB, day_start_ts
from .jupiter import JupiterClient, JupiterError

log = logging.getLogger(__name__)


class Risk:
    def __init__(self, cfg: Config, db: DB, client: JupiterClient, paper: bool):
        self.cfg, self.db, self.client, self.paper = cfg, db, client, paper
        self._sol_usd = (0.0, 0.0)  # (price, fetched_at)
        self.paused_until = 0.0

    def sol_gbp(self) -> float:
        price, at = self._sol_usd
        if time.time() - at > 60 or price <= 0:
            try:
                price = self.client.prices_usd([SOL_MINT])[SOL_MINT]
                self._sol_usd = (price, time.time())
            except (JupiterError, KeyError) as e:
                if price <= 0:
                    raise
                log.warning("SOL price refresh failed, using cached: %s", e)
        return price * self.cfg.gbp_per_usd

    def realised_today_gbp(self) -> float:
        rows = self.db.closed_trades(since=day_start_ts(), paper=self.paper)
        return sum((r["pnl_sol"] or 0.0) for r in rows) * self.sol_gbp()

    def day_status(self, unrealised_sol: float = 0.0) -> str | None:
        """Returns a reason string if trading must stop for today."""
        realised = self.realised_today_gbp()
        unreal = min(unrealised_sol, 0.0) * self.sol_gbp()  # only count open losses, not open gains
        if realised >= self.cfg.daily_profit_target_gbp:
            return f"daily target reached: £{realised:,.2f}"
        if realised + unreal <= -self.cfg.daily_max_loss_gbp:
            return f"daily loss limit hit: £{realised + unreal:,.2f}"
        return None

    def consecutive_losses(self) -> int:
        n = 0
        for r in reversed(self.db.closed_trades(since=day_start_ts(), paper=self.paper)):
            if (r["pnl_sol"] or 0) < 0:
                n += 1
            else:
                break
        return n

    def can_open(self, open_count: int, balance_sol: float) -> tuple[bool, str]:
        if time.time() < self.paused_until:
            return False, f"cooling off for {int(self.paused_until - time.time())}s after a losing streak"
        if open_count >= self.cfg.max_open_positions:
            return False, "max open positions"
        if self.db.trades_opened_since(day_start_ts()) >= self.cfg.max_trades_per_day:
            return False, "max trades per day"
        if self.consecutive_losses() >= self.cfg.pause_after_consecutive_losses:
            last = self.db.closed_trades(since=day_start_ts(), paper=self.paper)[-1]["closed_at"]
            if time.time() - last < self.cfg.pause_minutes * 60:
                self.paused_until = last + self.cfg.pause_minutes * 60
                return False, "losing streak pause"
        if self.position_size_lamports(balance_sol) <= 0:
            return False, f"SOL balance too low ({balance_sol:.4f})"
        return True, ""

    def position_size_lamports(self, balance_sol: float) -> int:
        spendable = balance_sol - self.cfg.min_sol_reserve
        size = min(self.cfg.trade_size_sol, balance_sol * self.cfg.max_trade_pct_of_balance / 100, spendable)
        if size < 0.005:
            return 0
        return int(size * LAMPORTS_PER_SOL)
