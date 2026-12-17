from __future__ import annotations

import os
from dataclasses import dataclass, field, fields

from dotenv import load_dotenv

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = 1_000_000_000


def _env(name: str, default, cast):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    raw = raw.split("#", 1)[0].strip()
    if cast is bool:
        return raw.lower() in ("1", "true", "yes", "on")
    if cast is tuple:
        return tuple(s.strip() for s in raw.split(",") if s.strip())
    return cast(raw)


@dataclass
class Config:
    dry_run: bool = True
    wallet_private_key: str = ""
    jupiter_base_url: str = "https://lite-api.jup.ag"
    jupiter_api_key: str = ""
    jupiter_requests_per_second: float = 0.9

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_report_minutes: float = 60.0

    gbp_per_usd: float = 0.79
    daily_profit_target_gbp: float = 1000.0
    daily_max_loss_gbp: float = 100.0
    paper_start_sol: float = 5.0

    trade_size_sol: float = 0.1
    max_trade_pct_of_balance: float = 10.0
    min_sol_reserve: float = 0.05
    max_open_positions: int = 4
    max_trades_per_day: int = 60
    pause_after_consecutive_losses: int = 4
    pause_minutes: float = 20.0

    take_profit_pct: float = 40.0
    take_profit_sell_fraction: float = 0.5
    trailing_stop_pct: float = 20.0
    stop_loss_pct: float = 20.0
    max_hold_minutes: float = 45.0

    scan_stages: tuple = ("soon", "bonded")
    soon_min_bonding_pct: float = 70.0
    soon_max_bonding_pct: float = 99.0
    soon_min_liquidity_usd: float = 4_000.0
    soon_min_holders: int = 80
    soon_min_organic_score: float = 0.0
    launchpad_graduation_mcap_usd: float = 60_000.0
    watch_hours: float = 3.0
    min_liquidity_usd: float = 100_000.0
    min_mcap_usd: float = 20_000.0
    max_mcap_usd: float = 50_000_000.0
    min_holders: int = 500
    min_organic_score: float = 20.0
    max_top10_holder_pct: float = 35.0
    max_dev_balance_pct: float = 8.0
    min_age_minutes: float = 3.0
    max_age_hours: float = 8760.0
    min_buy_sell_ratio_5m: float = 0.8
    min_traders_5m: int = 5
    max_price_impact_pct: float = 3.0
    max_roundtrip_loss_pct: float = 6.0
    max_price_change_5m_pct: float = 5.0
    max_abs_price_change_1h_pct: float = 40.0
    min_expected_pnl_pct: float = 0.0

    max_candidates_per_scan: int = 5
    auto_research: bool = True
    market_db_path: str = "market.db"
    research_every_hours: float = 6.0
    research_window_hours: float = 24.0
    research_price_seconds: float = 30.0
    require_proven_edge: bool = True
    scan_interval_seconds: float = 20.0
    position_check_seconds: float = 4.0
    db_path: str = "memebot.db"

    @classmethod
    def from_env(cls, env_file: str | None = ".env") -> "Config":
        if env_file:
            load_dotenv(env_file)
        kwargs = {}
        for f in fields(cls):
            default = f.default
            cast = type(default)
            kwargs[f.name] = _env(f.name.upper(), default, cast)
        cfg = cls(**kwargs)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not self.dry_run and not self.wallet_private_key:
            raise ValueError("DRY_RUN=false needs WALLET_PRIVATE_KEY")
        if self.stop_loss_pct <= 0 or self.stop_loss_pct >= 100:
            raise ValueError("STOP_LOSS_PCT must be between 0 and 100")
        if self.daily_max_loss_gbp <= 0:
            raise ValueError("DAILY_MAX_LOSS_GBP must be > 0 (a loss limit is mandatory)")
        if not 0 < self.take_profit_sell_fraction <= 1:
            raise ValueError("TAKE_PROFIT_SELL_FRACTION must be in (0, 1]")
        bad = set(self.scan_stages) - {"soon", "bonded"}
        if bad:
            raise ValueError(f"Unknown SCAN_STAGES: {bad}")
