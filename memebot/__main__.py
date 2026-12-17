"""Usage:
    python -m memebot run           # start the bot (paper mode unless DRY_RUN=false)
    python -m memebot scan          # one scan: show what passes / fails the filters, no trading
    python -m memebot report        # today's results, recent trades and what the learner has learned
    python -m memebot sell-all      # emergency: close every open position now
    python -m memebot telegram-test # find your chat id / send a test alert
    python -m memebot record --hours 6   # record live market data (no trading)
    python -m memebot backtest           # test current .env settings on recorded data
    python -m memebot tune               # search for better settings (validated on unseen data)
    python -m memebot train              # pre-train the learner on recorded data
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime

from .bot import Bot
from .config import Config
from .db import DB
from .executor import LiveExecutor, PaperExecutor
from .filters import features, hard_filter
from .jupiter import JupiterClient
from .notify import Notifier, find_chat_id


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="memebot")
    ap.add_argument("command", choices=["run", "scan", "report", "sell-all", "telegram-test", "record", "backtest", "train", "tune"])
    ap.add_argument("--env", default=".env")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--hours", type=float, default=2.0, help="record: how long to record")
    ap.add_argument("--data", default="market.db", help="record/backtest: market data file")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    cfg = Config.from_env(args.env)
    if args.command == "telegram-test":
        return telegram_test(cfg)
    if args.command == "record":
        from .recorder import Recorder
        client = JupiterClient(cfg.jupiter_base_url, cfg.jupiter_api_key,
                               requests_per_second=cfg.jupiter_requests_per_second)
        Recorder(cfg, client, args.data).run(args.hours)
        return 0
    if args.command in ("backtest", "train", "tune"):
        from .backtest import main as bt_main
        return bt_main(cfg, args.data, mode=args.command)
    client = JupiterClient(cfg.jupiter_base_url, cfg.jupiter_api_key,
                           requests_per_second=cfg.jupiter_requests_per_second)
    db = DB(cfg.db_path)
    ex = PaperExecutor(client, db, cfg) if cfg.dry_run else LiveExecutor(client, cfg.wallet_private_key)
    notifier = Notifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
    bot = Bot(cfg, client, db, ex, notifier)
    if args.command == "run":
        from .notify import TelegramControl
        bot.control = TelegramControl(cfg.telegram_bot_token, cfg.telegram_chat_id)

    if args.command == "run":
        if not cfg.dry_run:
            print(f"LIVE TRADING with wallet {ex.address}. Real money. Ctrl+C to stop.", file=sys.stderr)
        try:
            bot.run()
        except KeyboardInterrupt:
            notifier.send(f"⏹ Bot stopped by you. Open positions: {len(db.open_trades())}")
            print("\nstopped. open positions are kept and will be managed on next start "
                  "(or run `python -m memebot sell-all`).")
    elif args.command == "scan":
        tokens = bot.scanner.scan()
        print(f"{len(tokens)} tokens in stages {cfg.scan_stages}")
        for t in sorted(tokens, key=lambda t: -t.liquidity):
            reasons = hard_filter(t, cfg)
            from .filters import NETWORK_FEE_PCT, estimated_roundtrip_pct
            score = bot.learner.score(features(t), [f"stage:{t.stage}"]) - estimated_roundtrip_pct(t) - NETWORK_FEE_PCT
            mark = "PASS" if not reasons and score >= cfg.min_expected_pnl_pct else "skip"
            print(f"{mark} {t.symbol:<10} {t.stage:<6} mcap=${t.mcap:>11,.0f} liq=${t.liquidity:>9,.0f} "
                  f"holders={t.holders:<5} organic={t.organic_score:>3.0f} exp={score:+5.1f}%  "
                  f"{'; '.join(reasons[:3])}")
    elif args.command == "report":
        print(bot.report())
        print("\nlast 15 closed trades:")
        for r in db.closed_trades(paper=ex.paper)[-15:]:
            ts = datetime.fromtimestamp(r["closed_at"]).strftime("%m-%d %H:%M")
            pct = (r["pnl_sol"] / r["sol_in"] * 100) if r["sol_in"] else 0
            print(f"  {ts} {r['symbol']:<10} {r['stage']:<6} {r['exit_reason']:<14} {pct:+7.1f}%  "
                  f"£{(r['pnl_gbp'] or 0):+,.2f}")
        print("\nlearner:", json.dumps(bot.learner.summary(), indent=2))
        bl = db.conn.execute("SELECT COUNT(*) c FROM blacklist").fetchone()["c"]
        print(f"blacklisted tokens/devs: {bl}")
    elif args.command == "sell-all":
        bot.manage_positions(force_reason="manual_sell_all")
        print(bot.report())
        notifier.send(f"🧯 Manual sell-all done.\n{bot.report()}")
    notifier.close()
    client.close()
    return 0


def telegram_test(cfg: Config) -> int:
    if not cfg.telegram_bot_token:
        print("Set TELEGRAM_BOT_TOKEN in .env first (create a bot with @BotFather in Telegram).")
        return 1
    if not cfg.telegram_chat_id:
        chats = find_chat_id(cfg.telegram_bot_token)
        if not chats:
            print("No messages found. Open your bot in Telegram, press Start / send it 'hi', then run this again.")
            return 1
        for cid, name in chats:
            print(f"chat id {cid}  ({name})")
        print("Put that number in .env as TELEGRAM_CHAT_ID=..., then run this again to send a test alert.")
        return 0
    n = Notifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
    n.send("✅ memebot alerts are working.")
    n.close()
    print("Test alert sent - check Telegram.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
