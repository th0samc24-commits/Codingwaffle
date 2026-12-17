"""Learns from finished trades.

Three mechanisms:
1. Online logistic regression on the entry features -> P(trade is profitable).
   Big losses get a larger sample weight than small ones, so the model learns most from its worst mistakes.
   Until it has WARMUP trades its opinion is blended with the hand-written heuristic.
2. Bucket statistics (per launchpad, per stage): a Bayesian win rate that penalises
   categories that keep losing money.
3. Blacklists: devs/tokens that rugged (couldn't sell, or crashed past the rug threshold) are never traded again.
"""
from __future__ import annotations

import json
import logging
import math

from .db import DB
from .filters import HEURISTIC_BIAS, HEURISTIC_WEIGHTS, heuristic_score

log = logging.getLogger(__name__)

WARMUP = 40           # trades before the learned model gets ~50% say
LR = 0.08
L2 = 0.002
RUG_LOSS_PCT = 50.0   # a loss this big = treat as rug and blacklist the dev


class Learner:
    def __init__(self, db: DB):
        self.db = db
        state = db.get("learner") or {}
        self.w: dict[str, float] = state.get("w") or dict(HEURISTIC_WEIGHTS)
        self.b: float = state.get("b", HEURISTIC_BIAS)
        self.n: int = state.get("n", 0)
        self.buckets: dict[str, list[float]] = state.get("buckets", {})  # key -> [wins, losses]

    def _save(self) -> None:
        self.db.put("learner", {"w": self.w, "b": self.b, "n": self.n, "buckets": self.buckets})

    def model_prob(self, f: dict[str, float]) -> float:
        z = self.b + sum(self.w.get(k, 0.0) * v for k, v in f.items())
        z = max(min(z, 30), -30)
        return 1 / (1 + math.exp(-z))

    def bucket_factor(self, keys: list[str]) -> float:
        """Multiplier from each bucket's historical win rate (Beta(2,2) prior).
        A 50% win rate is neutral; a bucket that keeps losing drags the score down."""
        factor = 1.0
        for k in keys:
            wins, losses = self.buckets.get(k, [0.0, 0.0])
            if wins + losses < 5:
                continue
            rate = (wins + 2) / (wins + losses + 4)
            factor *= max(0.6, min(rate / 0.5, 1.2))
        return max(0.4, min(factor, 1.2))

    def score(self, f: dict[str, float], bucket_keys: list[str]) -> float:
        alpha = self.n / (self.n + WARMUP)
        p = alpha * self.model_prob(f) + (1 - alpha) * heuristic_score(f)
        return max(0.0, min(1.0, p * self.bucket_factor(bucket_keys)))

    def learn(self, f: dict[str, float], pnl_pct: float, bucket_keys: list[str]) -> None:
        y = 1.0 if pnl_pct > 0 else 0.0
        weight = min(0.5 + abs(pnl_pct) / 20.0, 4.0)
        p = self.model_prob(f)
        grad = (p - y) * weight
        for k, v in f.items():
            self.w[k] = self.w.get(k, 0.0) - LR * (grad * v + L2 * self.w.get(k, 0.0))
        self.b -= LR * grad
        self.n += 1
        for k in bucket_keys:
            wl = self.buckets.setdefault(k, [0.0, 0.0])
            wl[0 if y else 1] += 1
        self._save()
        log.info("learned from trade #%d (pnl %.1f%%): p_before=%.2f", self.n, pnl_pct, p)

    def record_outcome(self, trade, pnl_pct: float, rugged: bool) -> None:
        f = json.loads(trade["features"] or "{}")
        keys = bucket_keys(trade["stage"], trade["launchpad"])
        if f:
            self.learn(f, pnl_pct, keys)
        if rugged or pnl_pct <= -RUG_LOSS_PCT:
            reason = f"{trade['symbol']} lost {pnl_pct:.0f}%{' (unsellable)' if rugged else ''}"
            self.db.blacklist(trade["mint"], "token", reason)
            self.db.blacklist(trade["dev"], "dev", reason)
            log.warning("blacklisted %s and its dev: %s", trade["symbol"], reason)

    def summary(self) -> dict:
        top = sorted(self.w.items(), key=lambda kv: -abs(kv[1]))[:6]
        return {"trades_learned": self.n, "strongest_weights": {k: round(v, 3) for k, v in top},
                "buckets": {k: f"{int(w)}W/{int(l)}L" for k, (w, l) in self.buckets.items()}}


def bucket_keys(stage: str, launchpad: str) -> list[str]:
    keys = [f"stage:{stage}"]
    if launchpad:
        keys.append(f"launchpad:{launchpad}")
    return keys
