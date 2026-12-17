"""Replays recorded market data (see recorder.py) through the bot's real filters, scoring,
learner and exit rules, so settings can be compared on hundreds of trades instead of a few.

Prices come from Price v3 polls (~every 30s), so intra-poll wicks are missed: stops fill at
the first polled price past the level, which is roughly what a live bot polling quotes sees.
"""
from __future__ import annotations

import bisect
import json
import math
import random
import sqlite3
import statistics
from dataclasses import dataclass, replace

from .config import Config
from .filters import NETWORK_FEE_PCT, estimated_roundtrip_pct, features, hard_filter, set_cost_model
from .learner import Learner, bucket_keys
from .scanner import Token

REENTRY_COOLDOWN_S = 6 * 3600


class _MemDB:
    def get(self, key, default=None): return default
    def put(self, key, value): pass
    def blacklist(self, *a): pass


@dataclass
class Snap:
    at: float
    token: Token
    roundtrip: float | None
    times: list
    prices: list


@dataclass
class Result:
    trades: int
    wins: int
    pnl_pcts: list
    exits: dict
    by_stage: dict

    @property
    def total(self) -> float:          # sum of % returns = SOL P&L per 1 SOL position size... per trade unit
        return sum(self.pnl_pcts)

    @property
    def avg(self) -> float:
        return statistics.mean(self.pnl_pcts) if self.pnl_pcts else 0.0

    @property
    def win_rate(self) -> float:
        return self.wins / self.trades if self.trades else 0.0

    def line(self) -> str:
        if not self.trades:
            return "0 trades"
        med = statistics.median(self.pnl_pcts)
        return (f"{self.trades:4d} trades  win {self.win_rate:5.1%}  avg {self.avg:+6.2f}%  "
                f"median {med:+6.2f}%  total {self.total:+8.1f}%  exits {self.exits}")


def load(path: str, cfg: Config, since: float = 0.0) -> tuple[list[Snap], float]:
    conn = sqlite3.connect(path)
    series: dict[str, tuple[list, list]] = {}
    for mint, at, p in conn.execute("SELECT mint, at, usd_price FROM prices WHERE at >= ? ORDER BY mint, at", (since,)):
        ts, ps = series.setdefault(mint, ([], []))
        ts.append(at)
        ps.append(p)
    last_at = conn.execute("SELECT MAX(at) FROM prices").fetchone()[0] or 0
    snaps = []
    for at, tok, rt in conn.execute("SELECT at, token, roundtrip_pct FROM snapshots WHERE at >= ? ORDER BY at", (since,)):
        d = json.loads(tok)
        t = Token(**d, raw={})
        ts, ps = series.get(t.mint, ([], []))
        snaps.append(Snap(at, t, rt, ts, ps))
    return snaps, last_at


def simulate_exit(cfg: Config, times: list, prices: list, start_at: float) -> tuple[float, str, float] | None:
    """Return (gross multiple on the position, exit reason, exit time); None if not enough data."""
    i = bisect.bisect_right(times, start_at)          # first poll strictly after the snapshot = entry
    while i < len(prices) and prices[i] <= 0:
        return 0.0, "rug", times[i]
    if i >= len(prices) or times[i] - start_at > 90:
        return None
    entry_t, p0 = times[i], prices[i]
    held, cash, peak_mark, took = 1.0, 0.0, 1.0, False
    end_t = entry_t + cfg.max_hold_minutes * 60
    for t, p in zip(times[i + 1:], prices[i + 1:]):
        r = p / p0
        if p <= 0:
            return cash, "rug", t
        total = cash + held * r
        peak_mark = max(peak_mark, r)
        if total - 1 <= -cfg.stop_loss_pct / 100:
            return total, "stop_loss", t
        if not took and r - 1 >= cfg.take_profit_pct / 100:
            sell = held * cfg.take_profit_sell_fraction
            cash += sell * r
            held -= sell
            took = True
            if held <= 1e-9:
                return cash, "take_profit", t
            continue
        if took and (1 - r / peak_mark) * 100 >= cfg.trailing_stop_pct:
            return total, "trailing_stop", t
        if t >= end_t:
            return total, "time_stop", t
    return None  # ran out of recorded data before the position would close


def run(cfg: Config, snaps: list[Snap], last_at: float, learn: bool = True, state: dict | None = None) -> Result:
    learner = learner_from_state(state)
    open_until: list[float] = []
    last_entry: dict[str, float] = {}
    pending: list[tuple[float, dict, float, str, str]] = []   # (exit_at, features, pnl, stage, lp) for learning
    res = Result(0, 0, [], {}, {})
    for s in snaps:
        t = s.token
        if s.at + cfg.max_hold_minutes * 60 + 120 > last_at:
            break
        # learner only sees trades that have finished by now
        if learn:
            done = [p for p in pending if p[0] <= s.at]
            pending = [p for p in pending if p[0] > s.at]
            for _, f, pnl, st, lp in done:
                learner.learn(f, pnl, bucket_keys(st, lp))
        open_until = [u for u in open_until if u > s.at]
        if t.stage not in cfg.scan_stages or len(open_until) >= cfg.max_open_positions:
            continue
        if s.at - last_entry.get(t.mint, -1e12) < REENTRY_COOLDOWN_S:
            continue
        if hard_filter(t, cfg):
            continue
        f = features(t)
        move = learner.score(f, bucket_keys(t.stage, t.launchpad))
        cost = s.roundtrip if s.roundtrip is not None else estimated_roundtrip_pct(t)
        if cost > cfg.max_roundtrip_loss_pct or move - cost - NETWORK_FEE_PCT < cfg.min_expected_pnl_pct:
            continue
        sim = simulate_exit(cfg, s.times, s.prices, s.at)
        if sim is None:
            continue
        gross, reason, exit_at = sim
        pnl = (gross * (1 - (cost + NETWORK_FEE_PCT) / 100) - 1) * 100
        last_entry[t.mint] = s.at
        open_until.append(exit_at)
        pending.append((exit_at, f, (gross - 1) * 100, t.stage, t.launchpad))   # learner learns the move
        res.trades += 1
        res.wins += pnl > 0
        res.pnl_pcts.append(pnl)
        res.exits[reason] = res.exits.get(reason, 0) + 1
        st = res.by_stage.setdefault(t.stage, [0, 0.0])
        st[0] += 1
        st[1] += pnl
    return res


SEARCH_SPACE = {
    "stop_loss_pct": [8, 12, 15, 20, 25, 35],
    "take_profit_pct": [10, 15, 20, 30, 40, 60, 100],
    "take_profit_sell_fraction": [0.3, 0.5, 0.75, 1.0],
    "trailing_stop_pct": [8, 12, 15, 20, 30],
    "max_hold_minutes": [5, 10, 15, 25, 45, 60],
    "min_expected_pnl_pct": [-3, -2, -1, 0, 1],
    "min_buy_sell_ratio_5m": [0.8, 1.0, 1.05, 1.2, 1.5],
    "min_traders_5m": [5, 10, 25, 50, 100],
    "min_liquidity_usd": [5_000, 10_000, 15_000, 30_000, 60_000],
    "min_holders": [50, 150, 300, 1000],
    "min_organic_score": [0, 20, 40, 60],
    "max_top10_holder_pct": [25, 35, 50],
    "max_age_hours": [2, 6, 24, 48, 24 * 30],
    "max_price_change_5m_pct": [1, 3, 5, 20, 150],
    "max_open_positions": [4, 8],
    "max_mcap_usd": [500_000, 2_000_000, 5_000_000, 50_000_000],
    "scan_stages": [("soon", "bonded"), ("bonded",), ("soon",)],
}


def search(cfg: Config, snaps: list[Snap], last_at: float, n: int = 1500, seed: int = 7, min_trades: int = 15):
    """Random search on the first ~60% of the data, validated on the rest."""
    split_at = snaps[int(len(snaps) * 0.6)].at if snaps else 0
    train = [s for s in snaps if s.at < split_at]
    test = [s for s in snaps if s.at >= split_at]
    rng = random.Random(seed)
    scored = []
    for _ in range(n):
        c = replace(cfg, **{k: rng.choice(v) for k, v in SEARCH_SPACE.items()})
        r = run(c, train, split_at)
        if r.trades >= min_trades:
            # reward consistency: avg return, shrunk for small samples
            scored.append((r.avg * (r.trades / (r.trades + 20)), c, r))
    scored.sort(key=lambda x: -x[0])
    return scored, train, test, split_at


def main(cfg: Config, path: str, mode: str = "backtest", db_path: str | None = None) -> int:
    import logging
    logging.getLogger("memebot.learner").setLevel(logging.WARNING)   # thousands of simulated trades
    snaps, last_at = load(path, cfg)
    if not snaps:
        print("no data - run `python -m memebot record` first")
        return 1
    hours = (last_at - snaps[0].at) / 3600
    print(f"{len(snaps)} snapshots of {len({s.token.mint for s in snaps})} tokens over {hours:.1f}h")
    cost_model = fit_cost_model(snaps)
    if cost_model:
        set_cost_model(cost_model)
        print(f"cost model from {cost_model['n']} real quotes: {cost_model['a']:.2f}% "
              f"{cost_model['b']:+.2f}%/10x liquidity, launchpad offsets {cost_model['lp']}")
    if mode == "backtest":
        print("current settings:", run(cfg, snaps, last_at).line())
        st = pretrain_state(cfg, snaps, last_at)
        if st:
            cut = snaps[int(len(snaps) * 0.6)].at
            tr_state = pretrain_state(cfg, [s for s in snaps if s.at < cut], cut)
            test = [s for s in snaps if s.at >= cut]
            print("last 40%, heuristic start:  ", run(cfg, test, last_at).line())
            print("last 40%, pretrained start: ", run(cfg, test, last_at, state=tr_state).line())
    elif mode == "train":
        from .db import DB
        st = pretrain_state(cfg, snaps, last_at)
        if not st:
            print("not enough data to train (need more recorded hours)")
            return 1
        from .learner import STATE_KEY
        db = DB(db_path or cfg.db_path)
        db.put(STATE_KEY, st)
        if cost_model:
            db.put("cost_model", cost_model)
        print(f"learner pre-trained on {st['pretrained_on']} simulated trades and saved to {db_path or cfg.db_path}")
        print(f"baseline expectation {st['b']:+.2f}% per trade before features")
        print("weights:", {k: round(v, 2) for k, v in sorted(st["w"].items(), key=lambda kv: -abs(kv[1]))})
    elif mode == "tune":
        scored, train, test, split_at = search(cfg, snaps, last_at)
        if not scored:
            print("no setting produced enough trades - record more data")
            return 1
        print("baseline on test:", run(cfg, test, last_at).line())
        print("\ntop settings (chosen on first 60%, checked on last 40% they never saw):")
        for sc, c, r in scored[:5]:
            print(f"\n train: {r.line()}\n test:  {run(c, test, last_at).line()}")
            print("  " + " ".join(f"{k.upper()}={','.join(getattr(c, k)) if isinstance(getattr(c, k), tuple) else getattr(c, k)}"
                                  for k in SEARCH_SPACE))
    return 0


# ---------------------------------------------------------------- pre-training the learner
def fit_cost_model(snaps: list[Snap], shrink: float = 8.0) -> dict | None:
    """Least squares on measured round trips: cost ~ a + b*(log10(liq)-4.5), plus shrunk launchpad offsets."""
    pts = [(math.log10(max(s.token.liquidity, 1.0)) - 4.5, s.token.launchpad, s.roundtrip)
           for s in snaps if s.roundtrip is not None and 0 <= s.roundtrip < 20]
    if len(pts) < 20:
        return None
    lp_off: dict[str, float] = {}
    for _ in range(5):   # alternate: fit line on offset-adjusted costs, then offsets on residuals
        xs = [x for x, _, _ in pts]
        ys = [c - lp_off.get(lp, 0.0) for x, lp, c in pts]
        mx, my = statistics.mean(xs), statistics.mean(ys)
        vx = sum((x - mx) ** 2 for x in xs) or 1e-9
        b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx
        a = my - b * mx
        res: dict[str, list[float]] = {}
        for x, lp, c in pts:
            res.setdefault(lp, []).append(c - (a + b * x))
        lp_off = {lp: sum(v) / (len(v) + shrink) for lp, v in res.items() if lp}
    return {"a": round(a, 3), "b": round(b, 3), "lp": {k: round(v, 3) for k, v in lp_off.items() if abs(v) > 0.05},
            "n": len(pts)}


def labelled_samples(cfg: Config, snaps: list[Snap], last_at: float, gross: bool = False) -> list[tuple[Snap, dict, float]]:
    """Every safe snapshot -> (features, P&L % if the bot had bought it with cfg's exit rules).
    Net of costs by default; gross=True gives the price move alone (what the learner predicts)."""
    out = []
    for s in snaps:
        t = s.token
        if s.at + cfg.max_hold_minutes * 60 + 120 > last_at or t.stage not in cfg.scan_stages:
            continue
        if t.mint_authority_disabled is False or t.freeze_authority_disabled is False or t.is_sus:
            continue
        sim = simulate_exit(cfg, s.times, s.prices, s.at)
        if sim is None:
            continue
        cost = s.roundtrip if s.roundtrip is not None else estimated_roundtrip_pct(t)
        g = (sim[0] - 1) * 100
        out.append((s, features(t), g if gross else (sim[0] * (1 - (cost + NETWORK_FEE_PCT) / 100) - 1) * 100))
    return out


def fit_linear(samples: list[tuple[dict, float]], prior_w: dict, prior_b: float,
               epochs: int = 400, lr: float = 0.05, ridge: float = 5.0, clip: float = 30.0):
    """Ridge regression of net P&L % on features (gradient descent, shrunk towards zero)."""
    keys = list(samples[0][0])
    w = {k: 0.0 for k in keys}
    b = statistics.mean(max(-clip, min(clip, p)) for _, p in samples)
    n = len(samples)
    for _ in range(epochs):
        gw = {k: 0.0 for k in keys}
        gb = 0.0
        for f, p in samples:
            e = b + sum(w[k] * f[k] for k in keys) - max(-clip, min(clip, p))
            for k in keys:
                gw[k] += e * f[k]
            gb += e
        for k in keys:
            w[k] -= lr * (gw[k] / n + ridge * w[k] / n)
        b -= lr * gb / n
    return w, b


def pretrain_state(cfg: Config, snaps: list[Snap], last_at: float, trust: int = 150) -> dict | None:
    samples = labelled_samples(cfg, snaps, last_at, gross=True)
    if len(samples) < 50:
        return None
    from .filters import HEURISTIC_BIAS, HEURISTIC_WEIGHTS
    w, b = fit_linear([(f, p) for _, f, p in samples], HEURISTIC_WEIGHTS, HEURISTIC_BIAS)
    buckets: dict[str, list[float]] = {}
    for s, _, p in samples:
        for k in bucket_keys(s.token.stage, s.token.launchpad):
            c = buckets.setdefault(k, [0.0, 0.0])
            c[0] += 1
            c[1] += max(-30.0, min(30.0, p))
    # cap bucket weight so the bot's own live trades can still move them
    buckets = {k: [min(c, 30.0), sm / c * min(c, 30.0)] for k, (c, sm) in buckets.items()}
    return {"w": w, "b": b, "n": trust, "buckets": buckets, "pretrained_on": len(samples)}


def learner_from_state(state: dict | None) -> Learner:
    lr = Learner(_MemDB())
    if state:
        lr.w, lr.b, lr.n = dict(state["w"]), state["b"], state["n"]
        lr.buckets = {k: list(v) for k, v in state["buckets"].items()}
        lr.pretrained_on = state.get("pretrained_on", 0)
    return lr
