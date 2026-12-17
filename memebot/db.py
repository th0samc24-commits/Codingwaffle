from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mint TEXT NOT NULL, symbol TEXT, stage TEXT, launchpad TEXT, dev TEXT,
    paper INTEGER NOT NULL,
    status TEXT NOT NULL,                 -- open | closed
    opened_at REAL NOT NULL, closed_at REAL,
    sol_in REAL NOT NULL,                 -- SOL spent
    sol_out REAL NOT NULL DEFAULT 0,      -- SOL received so far (partial sells add up)
    token_amount INTEGER NOT NULL,        -- raw units still held
    token_amount_initial INTEGER NOT NULL,
    peak_value_sol REAL NOT NULL,
    took_profit INTEGER NOT NULL DEFAULT 0,
    exit_reason TEXT,
    pnl_sol REAL, pnl_gbp REAL,
    score REAL,
    features TEXT,
    buy_sig TEXT, sell_sigs TEXT,
    entry_price_usd REAL,
    roundtrip_pct REAL
);
CREATE TABLE IF NOT EXISTS blacklist (
    key TEXT PRIMARY KEY, kind TEXT, reason TEXT, at REAL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS rejections (
    at REAL, mint TEXT, symbol TEXT, stage TEXT, reasons TEXT
);
"""


def day_start_ts(now: float | None = None) -> float:
    d = datetime.fromtimestamp(now or time.time(), tz=timezone.utc)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(trades)")}
        for col in ("entry_price_usd", "roundtrip_pct"):   # migrate databases from older versions
            if col not in cols:
                self.conn.execute(f"ALTER TABLE trades ADD COLUMN {col} REAL")
        self.conn.commit()

    # ---- kv ----
    def get(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, key: str, value) -> None:
        self.conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (key, json.dumps(value)))
        self.conn.commit()

    # ---- trades ----
    def open_trade(self, **t) -> int:
        t.setdefault("status", "open")
        t.setdefault("opened_at", time.time())
        t["features"] = json.dumps(t.get("features") or {})
        cols = ",".join(t)
        cur = self.conn.execute(f"INSERT INTO trades({cols}) VALUES({','.join('?' * len(t))})", list(t.values()))
        self.conn.commit()
        return cur.lastrowid

    def update_trade(self, trade_id: int, **fields) -> None:
        sets = ",".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE trades SET {sets} WHERE id=?", [*fields.values(), trade_id])
        self.conn.commit()

    def open_trades(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM trades WHERE status='open' ORDER BY opened_at").fetchall()

    def closed_trades(self, since: float = 0, paper: bool | None = None) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM trades WHERE status='closed' AND closed_at>=?", [since]
        if paper is not None:
            q += " AND paper=?"
            args.append(int(paper))
        return self.conn.execute(q + " ORDER BY closed_at", args).fetchall()

    def trades_opened_since(self, since: float) -> int:
        return self.conn.execute("SELECT COUNT(*) c FROM trades WHERE opened_at>=?", (since,)).fetchone()["c"]

    def recently_traded(self, mint: str, within_s: float) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM trades WHERE mint=? AND opened_at>=? LIMIT 1", (mint, time.time() - within_s)
        ).fetchone()
        return row is not None

    # ---- blacklist ----
    def blacklist(self, key: str, kind: str, reason: str) -> None:
        if key:
            self.conn.execute("INSERT OR REPLACE INTO blacklist VALUES(?,?,?,?)", (key, kind, reason, time.time()))
            self.conn.commit()

    def is_blacklisted(self, *keys: str) -> str | None:
        for k in keys:
            if not k:
                continue
            row = self.conn.execute("SELECT kind, reason FROM blacklist WHERE key=?", (k,)).fetchone()
            if row:
                return f"{row['kind']} blacklisted: {row['reason']}"
        return None

    def log_rejection(self, mint: str, symbol: str, stage: str, reasons: list[str]) -> None:
        self.conn.execute("INSERT INTO rejections VALUES(?,?,?,?,?)",
                          (time.time(), mint, symbol, stage, json.dumps(reasons)))
        self.conn.commit()
