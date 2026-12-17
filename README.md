# memebot — Jupiter meme coin trading bot

Scans Solana meme coins in the **Soon** stage (still on a launchpad bonding curve, close to graduating) and the **Bonded** stage (graduated into a real pool), filters out rugs, buys through **Jupiter Ultra** with your wallet, manages exits automatically and learns from every trade it closes.

> ## Read this first: it will not reliably make £1,000–£10,000 a day
> No bot can promise that, and anyone selling one that does is scamming you. Most meme coins go to zero, and these markets are full of snipers, bundled launches and MEV bots that are faster than anything running on public APIs. Expect losing days and losing weeks. Your realistic edge is avoiding the worst rugs and keeping losses small, not printing money.
>
> So this bot is built to **stop**, not to "keep trading until it hits the target":
> * It stops for the day when it hits `DAILY_PROFIT_TARGET_GBP` **or** `DAILY_MAX_LOSS_GBP`. The loss limit is mandatory. Chasing a profit target after losses is how accounts get wiped out.
> * It starts in **paper mode** (`DRY_RUN=true`): real Jupiter prices, no transactions sent. Run it like this for at least a week, check `python -m memebot report`, and only go live if the numbers hold up.
> * Use a **dedicated hot wallet** that holds only what you can afford to lose completely. Never use your main wallet's key.

## How it works

```
every 20s   scan  ─▶ hard filters ─▶ Jupiter Shield ─▶ score (learned) ─▶ liquidity / honeypot test ─▶ BUY
every 10s   for each open position: real sell quote ─▶ stop loss / take profit / trailing stop / time stop
on close    learner updates weights, bucket stats, blacklists rug devs
```

**Scanning (`scanner.py`).** Jupiter's website tabs aren't a public API, so the bot rebuilds them from the documented Tokens v2 API: `/recent`, `toptrending/5m`, `toporganicscore/5m` and `toptraded/1h`, plus a **watchlist** that keeps re-checking new launches for `WATCH_HOURS`.
* *bonded*: has a `graduatedPool`.
* *soon*: on a launchpad curve and ≥ `SOON_MIN_BONDING_PCT` along it. Jupiter doesn't publish bonding-curve progress, so the bot estimates it. For pump.fun this is exact curve maths from market cap and the SOL price. For other launchpads it's market cap ÷ `LAUNCHPAD_GRADUATION_MCAP_USD`, which is rough.
* Established tokens with no launchpad (JUP, RAY …) are ignored.

**Filters (`filters.py`).** Rejects tokens that have mint or freeze authority still enabled, are flagged suspicious, have critical Jupiter Shield warnings, have low liquidity or few holders, show a low organic score (botted volume), have concentrated top holders or a big dev bag, are too new or too old, have more sells than buys, have few active traders, or have already pumped >150% in 5 minutes. "Soon" tokens get their own thresholds, because curve tokens are small and have no organic score yet.

**Pre-trade checks (`bot.py`).** Before every buy it gets real quotes to measure price impact, then quotes selling the tokens straight back. If the round trip loses more than `MAX_ROUNDTRIP_LOSS_PCT`, the token is skipped as a likely honeypot, taxed token or pool too thin to exit.

**Exits.** Stop loss, then take-profit on part of the position, then a trailing stop on the rest, plus a max hold time. Position value always comes from a real Jupiter sell quote, so a liquidity pull shows up straight away. If no sell route exists for 3 checks in a row, the trade is recorded as a rug.

**Learning (`learner.py`).**
1. An online logistic-regression model predicts P(profitable) from 14 entry features. Big losses carry more weight than small ones, so it learns most from its worst mistakes. For the first ~40 trades it's blended with a hand-tuned heuristic.
2. Per-stage and per-launchpad win rates scale scores down for categories that keep losing.
3. Any token that loses ≥50% or can't be sold is blacklisted, and so is its **dev wallet**, for good.

**Risk (`risk.py`).** Fixed size per trade, capped at a % of balance, with a SOL reserve kept back for fees. Also enforces max open positions, max trades per day, a cool-off after a losing streak, and the daily target and loss limit (open losses count towards the limit). When the day is stopped it closes all positions and resumes at 00:00 UTC.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then edit .env
python -m pytest -q         # offline tests
```

## Use

```bash
python -m memebot scan       # one scan: what passes/fails and why (no trading)
python -m memebot run        # run the bot (paper mode unless DRY_RUN=false)
python -m memebot report     # today's P&L, last trades, what the learner has learned
python -m memebot sell-all   # emergency: close every open position now
python -m memebot telegram-test  # set up / test Telegram alerts
```

To go live, set `DRY_RUN=false` and `WALLET_PRIVATE_KEY=` (base58 export from Phantom/Solflare, or a solana-keygen JSON array) in `.env`, then fund that wallet with SOL. Swaps go through Jupiter Ultra (`/ultra/v1/order` → sign locally → `/ultra/v1/execute`), so you don't need an RPC node. Your key never leaves the machine; only signed transactions are sent.

## Telegram alerts (works great from iPhone)

The bot can message you on Telegram when it buys, takes profit, exits (win, loss or rug), fails to sell, hits the daily target or loss limit, or errors, and sends a P&L summary every hour.

1. In Telegram, search **@BotFather**, send `/newbot`, pick a name, and copy the token it gives you.
2. Put it in `.env` as `TELEGRAM_BOT_TOKEN=...`.
3. Open your new bot in Telegram and press **Start**.
4. Run `python -m memebot telegram-test`. It prints your chat id. Put that in `.env` as `TELEGRAM_CHAT_ID=...`.
5. Run `python -m memebot telegram-test` again. You should get "✅ memebot alerts are working."

Keep the bot token private: anyone who has it can send messages as your bot.

**Rate limits.** The free `lite-api.jup.ag` allows roughly 1 request a second, which limits how many tokens the bot can check and how often. To trade more actively, get an API key at portal.jup.ag, then set `JUPITER_BASE_URL=https://api.jup.ag`, `JUPITER_API_KEY=…`, and raise `JUPITER_REQUESTS_PER_SECOND`.

## Tuning

Every threshold is in `.env.example`. Workflow: run paper mode, check `report`, and look at the `rejections` table in `memebot.db` (`sqlite3 memebot.db "select * from rejections order by at desc limit 50"`) to see what's being filtered and why. Change one thing at a time.

## Known limitations

* Paper fills use real quotes but ignore failed transactions, MEV and network latency, so live results will be worse.
* Bonding-curve progress is an estimate (exact for pump.fun only).
* Buying right as a token graduates can fail during migration; `SOON_MAX_BONDING_PCT` keeps a margin.
* Single wallet, single process. Don't run two copies against the same wallet.
