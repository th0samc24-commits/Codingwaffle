"""Records live market data for backtesting.

Every cycle: scan like the bot does, store a snapshot of every candidate that passes the
basic safety filters (at most one per token per SNAPSHOT_EVERY_S), then poll Price v3 for every
tracked token so each snapshot has a forward price path for the next TRACK_MINUTES.
For tokens that currently pass the full live filters it also measures the real round-trip cost
with Jupiter Ultra quotes, so the backtester can charge realistic trading costs.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import asdict

from .config import LAMPORTS_PER_SOL, SOL_MINT, Config
from .filters import features, hard_filter
from .jupiter import JupiterClient, JupiterError
from .scanner import Scanner

log = logging.getLogger("recorder")

SNAPSHOT_EVERY_S = 120
TRACK_MINUTES = 70
COST_PROBE_SOL = 0.1
RANDOM_COST_PROBES_PER_CYCLE = 3   # also measure costs on random tokens, to learn what drives fees

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, mint TEXT, symbol TEXT, stage TEXT,
    launchpad TEXT, dev TEXT, usd_price REAL, token TEXT, features TEXT, roundtrip_pct REAL
);
CREATE INDEX IF NOT EXISTS snap_mint ON snapshots(mint, at);
CREATE TABLE IF NOT EXISTS prices (mint TEXT, at REAL, usd_price REAL);
CREATE INDEX IF NOT EXISTS price_mint ON prices(mint, at);
"""

# Only rugs/unsafe tokens are excluded at record time; everything else is left to the backtest.
def basic_safe(t) -> bool:
    return (t.mint_authority_disabled is not False and t.freeze_authority_disabled is not False
            and not t.is_sus and t.liquidity >= 2_000 and t.usd_price > 0)


class Recorder:
    def __init__(self, cfg: Config, client: JupiterClient, path: str, probes_per_cycle: int = RANDOM_COST_PROBES_PER_CYCLE):
        self.cfg, self.client = cfg, client
        self.scanner = Scanner(client, cfg)
        self.probes_per_cycle = probes_per_cycle
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode=WAL")   # lets research read while recording
        self.conn.executescript(SCHEMA)
        self.last_snap: dict[str, float] = {}
        self.track: dict[str, float] = {}  # mint -> track until
        for mint, at in self.conn.execute("SELECT mint, MAX(at) FROM snapshots GROUP BY mint"):
            self.last_snap[mint] = at
            if at + TRACK_MINUTES * 60 > time.time():
                self.track[mint] = at + TRACK_MINUTES * 60

    def roundtrip_pct(self, mint: str) -> float | None:
        lam = int(COST_PROBE_SOL * LAMPORTS_PER_SOL)
        try:
            out = int(self.client.order(SOL_MINT, mint, lam)["outAmount"])
            back = int(self.client.order(mint, SOL_MINT, out)["outAmount"])
            return (1 - back / lam) * 100
        except (JupiterError, KeyError, ValueError):
            return None

    def snapshot(self, tokens=None) -> int:
        """Store snapshots. `tokens`: results of a scan already done (the trading bot passes its own)."""
        import random
        now = time.time()
        n = 0
        probes = 0
        for t in (tokens if tokens is not None else self.scanner.scan()):
            if not basic_safe(t) or now - self.last_snap.get(t.mint, 0) < SNAPSHOT_EVERY_S:
                continue
            chance = 0.5 if t.liquidity > 100_000 else 0.15      # liquid coins were under-sampled
            probe = probes < self.probes_per_cycle and (not hard_filter(t, self.cfg) or random.random() < chance)
            rt = self.roundtrip_pct(t.mint) if probe else None
            probes += probe
            tok = {k: v for k, v in asdict(t).items() if k != "raw"}
            self.conn.execute(
                "INSERT INTO snapshots(at,mint,symbol,stage,launchpad,dev,usd_price,token,features,roundtrip_pct)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (now, t.mint, t.symbol, t.stage, t.launchpad, t.dev, t.usd_price, json.dumps(tok),
                 json.dumps(features(t)), rt))
            self.conn.execute("INSERT INTO prices VALUES(?,?,?)", (t.mint, now, t.usd_price))
            self.last_snap[t.mint] = now
            self.track[t.mint] = now + TRACK_MINUTES * 60
            n += 1
        self.conn.commit()
        return n

    def poll_prices(self) -> int:
        now = time.time()
        self.track = {m: u for m, u in self.track.items() if u > now}
        mints = list(self.track)
        if not mints:
            return 0
        try:
            prices = self.client.prices_usd(mints)
        except JupiterError as e:
            log.warning("price poll failed: %s", e)
            return 0
        self.conn.executemany("INSERT INTO prices VALUES(?,?,?)", [(m, now, p) for m, p in prices.items()])
        # a tracked token with no price at all = no liquidity / rugged: record 0
        self.conn.executemany("INSERT INTO prices VALUES(?,?,?)", [(m, now, 0.0) for m in mints if m not in prices])
        self.conn.commit()
        return len(prices)

    def prune(self, keep_hours: float) -> None:
        cutoff = time.time() - keep_hours * 3600
        self.conn.execute("DELETE FROM snapshots WHERE at < ?", (cutoff,))
        self.conn.execute("DELETE FROM prices WHERE at < ?", (cutoff - TRACK_MINUTES * 60,))
        self.conn.commit()

    def run(self, hours: float) -> None:
        end = time.time() + hours * 3600
        last_snap = 0.0
        while time.time() < end:
            try:
                if time.time() - last_snap >= self.cfg.scan_interval_seconds:
                    n = self.snapshot()
                    last_snap = time.time()
                    log.info("snapshots +%d (tracking %d)", n, len(self.track))
                self.poll_prices()
            except Exception:
                log.exception("recorder error")
            time.sleep(2)
