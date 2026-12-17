"""Finds candidate meme coins in the same two buckets Jupiter's Gems view shows:

* soon   - still on a launchpad bonding curve (pump.fun, letsbonk, etc.) and close to graduating
* bonded - graduated from the bonding curve into a real AMM pool

Jupiter's website tabs are not a public API, so we rebuild them from the documented
Tokens v2 API: /tokens/v2/recent (new first pools) plus the toptrending / toporganicscore
5m lists, classifying each token with its launchpad, bondingCurve and graduatedPool fields.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import SOL_MINT, Config
from .jupiter import JupiterClient, JupiterError

log = logging.getLogger(__name__)

STABLES = {
    SOL_MINT,
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}


def _f(x: Any, default: float = 0.0) -> float:
    try:
        return float(x) if x is not None else default
    except (TypeError, ValueError):
        return default


def _parse_time(v: Any) -> datetime | None:
    if not v:
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e12 else v, tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class Token:
    mint: str
    symbol: str
    name: str
    stage: str                    # "soon" | "bonded" | "new" | "other"
    launchpad: str
    dev: str
    decimals: int
    usd_price: float
    liquidity: float
    mcap: float
    holders: int
    organic_score: float
    bonding_pct: float | None
    top_holders_pct: float | None
    dev_balance_pct: float | None
    mint_authority_disabled: bool | None
    freeze_authority_disabled: bool | None
    is_sus: bool
    age_minutes: float | None
    buy_volume_5m: float
    sell_volume_5m: float
    num_traders_5m: int
    net_buyers_5m: int
    price_change_5m: float
    price_change_1h: float
    graduated_minutes: float | None = None   # minutes since it left the bonding curve
    raw: dict = field(repr=False, default_factory=dict)

    @property
    def buy_sell_ratio_5m(self) -> float:
        return self.buy_volume_5m / max(self.sell_volume_5m, 1.0)

    @classmethod
    def from_api(cls, d: dict, cfg: Config, sol_usd: float = 0.0, now: datetime | None = None) -> "Token":
        now = now or datetime.now(timezone.utc)
        audit = d.get("audit") or {}
        s5 = d.get("stats5m") or {}
        s1h = d.get("stats1h") or {}
        launchpad = d.get("launchpad") or ""
        mcap = _f(d.get("mcap") or d.get("fdv"))
        graduated = bool(d.get("graduatedPool") or d.get("graduatedAt"))
        bonding = d.get("bondingCurve")
        bonding = _f(bonding) if bonding is not None else bonding_progress(launchpad, mcap, sol_usd, cfg)
        if graduated:
            stage = "bonded"
        elif not launchpad:
            stage = "other"           # established token, never on a launchpad curve
        elif bonding is None or bonding >= 100:
            stage = "other"           # can't tell / odd launchpad mechanics
        elif bonding >= cfg.soon_min_bonding_pct:
            stage = "soon"
        else:
            stage = "new"
        created = _parse_time((d.get("firstPool") or {}).get("createdAt")) or _parse_time(d.get("createdAt"))
        age = (now - created).total_seconds() / 60 if created else None
        grad_at = _parse_time(d.get("graduatedAt"))
        grad_min = (now - grad_at).total_seconds() / 60 if grad_at else None
        return cls(
            mint=d["id"],
            symbol=d.get("symbol") or "?",
            name=d.get("name") or "",
            stage=stage,
            launchpad=launchpad,
            dev=d.get("dev") or "",
            decimals=int(d.get("decimals") or 6),
            usd_price=_f(d.get("usdPrice")),
            liquidity=_f(d.get("liquidity")),
            mcap=mcap,
            holders=int(_f(d.get("holderCount"))),
            organic_score=_f(d.get("organicScore")),
            bonding_pct=bonding,
            top_holders_pct=_f(audit["topHoldersPercentage"]) if audit.get("topHoldersPercentage") is not None else None,
            dev_balance_pct=_f(audit["devBalancePercentage"]) if audit.get("devBalancePercentage") is not None else None,
            mint_authority_disabled=audit.get("mintAuthorityDisabled"),
            freeze_authority_disabled=audit.get("freezeAuthorityDisabled"),
            is_sus=bool(audit.get("isSus")),
            age_minutes=age,
            buy_volume_5m=_f(s5.get("buyVolume")),
            sell_volume_5m=_f(s5.get("sellVolume")),
            num_traders_5m=int(_f(s5.get("numTraders"))),
            net_buyers_5m=int(_f(s5.get("numNetBuyers"))),
            price_change_5m=_f(s5.get("priceChange")),
            price_change_1h=_f(s1h.get("priceChange")),
            graduated_minutes=grad_min,
            raw=d,
        )


PUMP_VIRTUAL_SOL = 30.0
PUMP_K = 30.0 * 1_073_000_000 / 1e9      # virtual SOL * virtual tokens, tokens in billions
PUMP_REAL_SOL_TO_GRADUATE = 85.0


def bonding_progress(launchpad: str, mcap_usd: float, sol_usd: float, cfg: Config) -> float | None:
    """Estimated % of the way to graduation. Jupiter's API doesn't expose this, so:
    pump.fun - exact constant-product curve maths from market cap (1B supply);
    other launchpads - market cap / LAUNCHPAD_GRADUATION_MCAP_USD (rough)."""
    if not launchpad or mcap_usd <= 0:
        return None
    if launchpad == "pump.fun":
        if sol_usd <= 0:
            return None
        v_sol = math.sqrt(mcap_usd / sol_usd * PUMP_K)
        return max(0.0, (v_sol - PUMP_VIRTUAL_SOL) / PUMP_REAL_SOL_TO_GRADUATE * 100)
    return mcap_usd / cfg.launchpad_graduation_mcap_usd * 100


class Scanner:
    """Each scan merges the public lists with a watchlist of recently launched curve tokens.
    The watchlist is re-fetched through /tokens/v2/search so tokens that started at 5% bonded
    show up as "soon" when they near graduation, and as "bonded" right after they graduate."""

    def __init__(self, client: JupiterClient, cfg: Config):
        self.client = client
        self.cfg = cfg
        self.watch: dict[str, float] = {}   # mint -> first seen

    def _sol_usd(self) -> float:
        try:
            return self.client.prices_usd([SOL_MINT]).get(SOL_MINT, 0.0)
        except JupiterError:
            return 0.0

    def fetch_raw(self) -> list[dict]:
        seen: dict[str, dict] = {}
        sources = [
            ("recent", lambda: self.client.recent_tokens()),
            ("trending5m", lambda: self.client.category_tokens("toptrending", "5m")),
            ("organic5m", lambda: self.client.category_tokens("toporganicscore", "5m")),
            ("traded1h", lambda: self.client.category_tokens("toptraded", "1h")),
        ]
        now = time.time()
        for name, fn in sources:
            try:
                for t in fn():
                    if t.get("id") and t["id"] not in STABLES:
                        seen.setdefault(t["id"], t)
                        if t.get("launchpad") and not t.get("graduatedPool"):
                            self.watch.setdefault(t["id"], now)
            except JupiterError as e:
                log.warning("source %s failed: %s", name, e)
        cutoff = now - self.cfg.watch_hours * 3600
        self.watch = {m: ts for m, ts in self.watch.items() if ts >= cutoff}
        stale = [m for m in sorted(self.watch, key=self.watch.get, reverse=True) if m not in seen][:300]
        if stale:
            try:
                for t in self.client.search_tokens(stale):
                    if t.get("id"):
                        seen[t["id"]] = t
            except JupiterError as e:
                log.warning("watchlist refresh failed: %s", e)
        return list(seen.values())

    def scan(self) -> list[Token]:
        sol_usd = self._sol_usd()
        tokens = []
        for d in self.fetch_raw():
            try:
                t = Token.from_api(d, self.cfg, sol_usd)
            except (KeyError, ValueError) as e:
                log.debug("skip malformed token: %s", e)
                continue
            if t.stage in self.cfg.scan_stages:
                tokens.append(t)
        return tokens
