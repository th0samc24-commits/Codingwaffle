"""Continuous self-research while the bot runs.

Every RESEARCH_EVERY_HOURS the bot takes the market data it has been recording (last
RESEARCH_WINDOW_HOURS), then:
  1. refits the trading-cost model from real Jupiter quotes,
  2. trains the profit model on the first 70% and replays the bot on the unseen last 30%,
  3. retrains on everything and hands the new model to the bot,
  4. reports the honest verdict to Telegram: is there a proven edge after fees, or not?
With REQUIRE_PROVEN_EDGE=true (default), LIVE trading only opens positions while the latest
research found a positive edge on unseen data. Paper mode always trades, to keep gathering evidence.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace

from .backtest import fit_cost_model, load, pretrain_state, run
from .config import Config
from .filters import set_cost_model

log = logging.getLogger(__name__)

MIN_TEST_TRADES = 5


def research(cfg: Config, data_path: str, window_hours: float) -> dict:
    snaps, last = load(data_path, cfg, since=time.time() - window_hours * 3600)
    hours = (last - snaps[0].at) / 3600 if snaps else 0.0
    if len(snaps) < 300 or hours < 2:
        return {"ok": False, "hours": hours, "reason": f"not enough data yet ({hours:.1f}h, {len(snaps)} snapshots; need 2h+)"}
    cost = fit_cost_model(snaps)
    if cost:
        set_cost_model(cost)
    cut = snaps[int(len(snaps) * 0.7)].at
    train = [s for s in snaps if s.at < cut]
    test = [s for s in snaps if s.at >= cut]
    st_train = pretrain_state(cfg, train, cut)
    gated = run(cfg, test, last, state=st_train)
    market = run(replace(cfg, min_expected_pnl_pct=-99), test, last, state=st_train)
    state = pretrain_state(cfg, snaps, last)
    edge = gated.trades >= MIN_TEST_TRADES and gated.avg > 0
    return {"ok": True, "hours": hours, "snapshots": len(snaps), "cost_model": cost, "state": state,
            "test_trades": gated.trades, "test_avg": gated.avg, "test_line": gated.line(),
            "market_trades": market.trades, "market_avg": market.avg, "edge": edge, "at": time.time()}


def summary_text(r: dict, live: bool, require_edge: bool) -> str:
    if not r.get("ok"):
        return f"🔬 Research: {r['reason']}"
    cm = r["cost_model"] or {}
    lines = [f"🔬 Research on last {r['hours']:.1f}h ({r['snapshots']} snapshots)"]
    if cm:
        lines.append(f"Trading cost: ~{cm['a']:.2f}% round trip at $30k liquidity, {cm['b']:+.2f}% per 10x more liquidity")
    lines.append(f"Unseen-data test, your settings: {r['test_trades']} trades, avg {r['test_avg']:+.2f}% after fees")
    lines.append(f"Same period if it bought everything allowed: {r['market_trades']} trades, avg {r['market_avg']:+.2f}%")
    if r["edge"]:
        lines.append("✅ Positive edge on unseen data. Model updated." + (" Live trading enabled." if live and require_edge else ""))
    else:
        lines.append("⛔ No proven edge after fees. Model updated; the profit gate keeps the bot mostly sitting out."
                     + (" Live entries paused until research finds an edge." if live and require_edge else ""))
    return "\n".join(lines)


class ResearchRunner:
    """Runs research on a background thread; the bot applies results on its main thread."""

    def __init__(self, cfg: Config, data_path: str):
        self.cfg, self.data_path = cfg, data_path
        self._thread: threading.Thread | None = None
        self._result: dict | None = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> bool:
        if self.running:
            return False
        def work():
            try:
                self._result = research(self.cfg, self.data_path, self.cfg.research_window_hours)
            except Exception as e:   # research must never take the trading bot down
                log.exception("research failed")
                self._result = {"ok": False, "reason": f"error: {e}"}
        self._thread = threading.Thread(target=work, daemon=True, name="research")
        self._thread.start()
        return True

    def take_result(self) -> dict | None:
        r, self._result = self._result, None
        return r
