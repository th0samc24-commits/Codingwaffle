"""Learns from finished trades by predicting each trade's price move % (before trading costs).
The bot subtracts each coin's actual quoted round-trip cost before deciding to buy, so the
decision is on expected profit after fees, and expensive-to-trade coins get skipped.

Why profit and not "chance of winning": in recorded data, a win-probability model preferred
wild coins that win often but lose more on average. Predicting the profit itself picked
better than random on unseen data, and lets the bot sit out when nothing is expected to beat costs.

Three mechanisms:
1. Online linear model on the entry features -> expected net P&L % (after fees).
   Starts from the hand-tuned prior below, or from `python -m memebot train` on recorded data,
   then keeps updating after every closed trade. Squared error means big losses teach the most.
2. Bucket statistics (per launchpad, per stage): a shrunk average P&L added to the prediction,
   so categories that keep losing get scored down.
3. Blacklists: tokens that rugged (couldn't sell, or lost >= RUG_LOSS_PCT) and their devs are never traded again.
"""
from __future__ import annotations

import json
import logging

from .db import DB
from .filters import HEURISTIC_BIAS, HEURISTIC_WEIGHTS, NETWORK_FEE_PCT

log = logging.getLogger(__name__)

STATE_KEY = "learner_v3"
LR = 0.01
L2 = 0.001
CLIP = 30.0           # cap each trade's P&L when learning so one moonshot/rug doesn't dominate
BUCKET_SHRINK = 10    # trades before a bucket's own average counts for half
RUG_LOSS_PCT = 50.0


class Learner:
    def __init__(self, db: DB):
        self.db = db
        state = db.get(STATE_KEY) or {}
        self.w: dict[str, float] = state.get("w") or dict(HEURISTIC_WEIGHTS)
        self.b: float = state.get("b", HEURISTIC_BIAS)
        self.n: int = state.get("n", 0)
        self.buckets: dict[str, list[float]] = state.get("buckets", {})  # key -> [count, sum of pnl %]
        self.pretrained_on: int = state.get("pretrained_on", 0)

    def state(self) -> dict:
        return {"w": self.w, "b": self.b, "n": self.n, "buckets": self.buckets, "pretrained_on": self.pretrained_on}

    def _save(self) -> None:
        self.db.put(STATE_KEY, self.state())

    def predict(self, f: dict[str, float]) -> float:
        return self.b + sum(self.w.get(k, 0.0) * v for k, v in f.items())

    def bucket_adjust(self, keys: list[str]) -> float:
        tot_n = sum(c for c, _ in self.buckets.values())
        if tot_n < 1:
            return 0.0
        overall = sum(s for _, s in self.buckets.values()) / tot_n
        adj = 0.0
        for k in keys:
            c, s = self.buckets.get(k, [0.0, 0.0])
            if c >= 1:
                adj += c / (c + BUCKET_SHRINK) * (s / c - overall)
        return adj

    def score(self, f: dict[str, float], bucket_keys: list[str]) -> float:
        """Expected price move % (before costs) if bought now."""
        return self.predict(f) + self.bucket_adjust(bucket_keys)

    def learn(self, f: dict[str, float], pnl_pct: float, bucket_keys: list[str]) -> None:
        y = max(-CLIP, min(CLIP, pnl_pct))
        before = self.predict(f)
        err = before - y
        for k, v in f.items():
            self.w[k] = self.w.get(k, 0.0) - LR * (err * v + L2 * self.w.get(k, 0.0))
        self.b -= LR * err
        self.n += 1
        for k in bucket_keys:
            c = self.buckets.setdefault(k, [0.0, 0.0])
            c[0] += 1
            c[1] += y
        self._save()
        log.info("learned from trade #%d: predicted %+.1f%%, got %+.1f%%", self.n, before, pnl_pct)

    def record_outcome(self, trade, pnl_pct: float, rugged: bool) -> None:
        f = json.loads(trade["features"] or "{}")
        keys = bucket_keys(trade["stage"], trade["launchpad"])
        cost = trade["roundtrip_pct"] if "roundtrip_pct" in trade.keys() and trade["roundtrip_pct"] is not None else 2.5
        if f:
            self.learn(f, pnl_pct + cost + NETWORK_FEE_PCT, keys)   # learn the move, not the fees
        if rugged or pnl_pct <= -RUG_LOSS_PCT:
            reason = f"{trade['symbol']} lost {pnl_pct:.0f}%{' (unsellable)' if rugged else ''}"
            self.db.blacklist(trade["mint"], "token", reason)
            self.db.blacklist(trade["dev"], "dev", reason)
            log.warning("blacklisted %s and its dev: %s", trade["symbol"], reason)

    def summary(self) -> dict:
        top = sorted(self.w.items(), key=lambda kv: -abs(kv[1]))[:6]
        return {"trades_learned": self.n, "pretrained_on_samples": self.pretrained_on,
                "base_expectation_pct": round(self.b, 2),
                "strongest_weights": {k: round(v, 3) for k, v in top},
                "buckets": {k: f"{int(c)} trades, avg {s / c:+.1f}%" for k, (c, s) in self.buckets.items() if c}}


def bucket_keys(stage: str, launchpad: str) -> list[str]:
    keys = [f"stage:{stage}"]
    if launchpad:
        keys.append(f"launchpad:{launchpad}")
    return keys
