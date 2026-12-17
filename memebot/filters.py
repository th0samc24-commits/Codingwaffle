"""Hard safety filters (reject outright) and a heuristic score (how attractive it looks)."""
from __future__ import annotations

import math

from .config import Config
from .scanner import Token

# Jupiter Shield warning types that mean "do not touch"
FATAL_SHIELD = {
    "HAS_FREEZE_AUTHORITY", "HAS_MINT_AUTHORITY", "NOT_SELLABLE",
    "HIGH_SUPPLY_CONCENTRATION", "SUSPICIOUS_DEV_ACTIVITY", "HAS_PERMANENT_DELEGATE",
    "NON_TRANSFERABLE", "HIGH_SELL_TAX", "HIGH_BUY_TAX", "IS_SUS",
}


def hard_filter(t: Token, cfg: Config, shield_warnings: list[dict] | None = None) -> list[str]:
    """Return reasons to reject. Empty list = passes."""
    r: list[str] = []
    if t.mint_authority_disabled is False:
        r.append("mint authority enabled (dev can print tokens)")
    if t.freeze_authority_disabled is False:
        r.append("freeze authority enabled (dev can freeze your tokens)")
    if t.is_sus:
        r.append("flagged suspicious by Jupiter")
    for w in shield_warnings or []:
        typ = str(w.get("type", "")).upper()
        if typ in FATAL_SHIELD or str(w.get("severity", "")).lower() == "critical":
            r.append(f"shield: {typ or w.get('message')}")
    if t.stage == "soon":
        min_liq, min_holders, min_organic = cfg.soon_min_liquidity_usd, cfg.soon_min_holders, cfg.soon_min_organic_score
        if t.bonding_pct is not None and t.bonding_pct > cfg.soon_max_bonding_pct:
            r.append(f"{t.bonding_pct:.0f}% bonded - too close to migration")
    else:
        min_liq, min_holders, min_organic = cfg.min_liquidity_usd, cfg.min_holders, cfg.min_organic_score
        if not cfg.min_mcap_usd <= t.mcap <= cfg.max_mcap_usd:
            r.append(f"mcap ${t.mcap:,.0f} outside range")
    if t.liquidity < min_liq:
        r.append(f"liquidity ${t.liquidity:,.0f} < ${min_liq:,.0f}")
    if t.holders < min_holders:
        r.append(f"holders {t.holders} < {min_holders}")
    if t.organic_score < min_organic:
        r.append(f"organic score {t.organic_score:.0f} < {min_organic:.0f} (likely botted volume)")
    if t.top_holders_pct is not None and t.top_holders_pct > cfg.max_top10_holder_pct:
        r.append(f"top holders own {t.top_holders_pct:.1f}%")
    if t.dev_balance_pct is not None and t.dev_balance_pct > cfg.max_dev_balance_pct:
        r.append(f"dev holds {t.dev_balance_pct:.1f}%")
    if t.age_minutes is not None:
        if t.age_minutes < cfg.min_age_minutes:
            r.append(f"too new ({t.age_minutes:.1f}m)")
        if t.age_minutes > cfg.max_age_hours * 60:
            r.append("too old")
    if t.buy_sell_ratio_5m < cfg.min_buy_sell_ratio_5m:
        r.append(f"5m buy/sell {t.buy_sell_ratio_5m:.2f} < {cfg.min_buy_sell_ratio_5m}")
    if t.num_traders_5m < cfg.min_traders_5m:
        r.append(f"only {t.num_traders_5m} traders in 5m")
    if t.price_change_5m > cfg.max_price_change_5m_pct:
        r.append(f"already up {t.price_change_5m:.0f}% in 5m (chasing)")
    if abs(t.price_change_1h) > cfg.max_abs_price_change_1h_pct:
        r.append(f"{t.price_change_1h:+.0f}% in 1h (too wild)")
    return r


def features(t: Token) -> dict[str, float]:
    """Numeric features, roughly scaled to [-1, 1], used by both the heuristic and the learner."""
    def lg(x: float, scale: float) -> float:
        return math.tanh(math.log10(max(x, 1.0)) / scale - 1.0)

    return {
        "liquidity": lg(t.liquidity, 4.5),        # ~0 at $30k
        "mcap": lg(t.mcap, 5.5),
        "holders": lg(t.holders, 2.7),
        "organic": (t.organic_score / 50.0 - 1.0) if t.stage != "soon" else 0.0,
        "top_holders": -((t.top_holders_pct or 20.0) / 20.0 - 1.0),
        "dev_balance": -((t.dev_balance_pct or 2.0) / 4.0 - 1.0),
        "buy_pressure": math.tanh(math.log(max(t.buy_sell_ratio_5m, 0.01))),
        "net_buyers": math.tanh(t.net_buyers_5m / 30.0),
        "traders": lg(t.num_traders_5m, 1.8),
        "momentum_5m": math.tanh(t.price_change_5m / 30.0),
        "momentum_1h": math.tanh(t.price_change_1h / 100.0),
        "age": math.tanh(math.log10(max(t.age_minutes or 60.0, 1.0)) - 1.5),
        "stage_soon": 1.0 if t.stage == "soon" else 0.0,
        "stage_bonded": 1.0 if t.stage == "bonded" else 0.0,
    }


# Prior: expected net P&L % (after ~2.5% round-trip costs) from entry features.
# Directions come from ~2h of recorded live Jupiter data (see `python -m memebot tune/train`):
# chasing activity/5m pumps lost the most; established holder bases and liquidity lost least.
# Replace with data-fitted weights via `python -m memebot train`.
HEURISTIC_WEIGHTS = {
    "liquidity": 0.4, "mcap": 0.3, "holders": 0.8, "organic": 0.0, "top_holders": 0.5,
    "dev_balance": 0.1, "buy_pressure": -0.1, "net_buyers": -0.5, "traders": -1.0,
    "momentum_5m": -0.9, "momentum_1h": 0.5, "age": 0.0, "stage_soon": 0.0, "stage_bonded": 0.0,
}
HEURISTIC_BIAS = -0.5          # expected *price move* % before costs (recorded average was slightly negative)

NETWORK_FEE_PCT = 0.3          # priority/signature fees per round trip at ~0.1 SOL size


# Round-trip cost model: cost% = a + launchpad offset + b * (log10(liquidity) - 4.5), clipped.
# Defaults from measured Jupiter Ultra quotes (Dec 2026); `memebot train` refits it from your recordings.
COST_MODEL: dict = {"a": 2.3, "b": -1.2, "lp": {"met-dbc": 0.9}}


def set_cost_model(model: dict | None) -> None:
    global COST_MODEL
    if model:
        COST_MODEL = {"a": model["a"], "b": model["b"], "lp": dict(model.get("lp", {}))}   # atomic swap


def estimated_roundtrip_pct(t: Token) -> float:
    """Expected buy+sell cost % (pool fees + Jupiter fee + impact) before a real quote is taken.
    The real quote in liquidity_check replaces this for the final buy decision."""
    x = math.log10(max(t.liquidity, 1.0)) - 4.5
    c = COST_MODEL["a"] + COST_MODEL["lp"].get(t.launchpad, 0.0) + COST_MODEL["b"] * x
    return max(0.4, min(8.0, c))


def heuristic_score(f: dict[str, float]) -> float:
    """Expected price move % (before costs) under the prior."""
    return HEURISTIC_BIAS + sum(HEURISTIC_WEIGHTS.get(k, 0.0) * v for k, v in f.items())
