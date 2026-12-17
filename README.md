# memebot — Jupiter meme coin trading bot

Scans Solana meme coins in the **Soon** stage (still on a launchpad bonding curve, close to graduating) and the **Bonded** stage (graduated into a real pool), filters out rugs, buys through **Jupiter Ultra** with your wallet, manages exits automatically and learns from every trade it closes.

> ## Read this first: it will not reliably make £1,000–£10,000 a day
> No bot can promise that, and anyone selling one that does is scamming you. Most meme coins go to zero, and these markets are full of snipers, bundled launches and MEV bots that are faster than anything running on public APIs. Expect losing days and losing weeks. Your realistic edge is avoiding the worst rugs and keeping losses small, not printing money.
>
> So this bot is built to **stop**, not to "keep trading until it hits the target":
> * It stops for the day when it hits `DAILY_PROFIT_TARGET_GBP` **or** `DAILY_MAX_LOSS_GBP`. The loss limit is mandatory. Chasing a profit target after losses is how accounts get wiped out.
> * It starts in **paper mode** (`DRY_RUN=true`): real Jupiter prices, no transactions sent. Run it like this for at least a week, check `python -m memebot report`, and only go live if the numbers hold up.
> * Use a **dedicated hot wallet** that holds only what you can afford to lose completely. Never use your main wallet's key.

## What live testing showed (Dec 2026, ~2h of recorded Jupiter data, ~500 coins, ~5,500 snapshots)

* **Every round trip costs about 2.3–2.5%** (pool fees of about 1% a side on pump.fun's AMM, plus Jupiter Ultra's 0.1% a side, plus price impact). A trade has to move more than that just to break even.
* **No exit strategy made money on an average coin.** Over 144 stop/take-profit/hold combinations, every one averaged about −3% per trade, mostly fees.
* **Chasing loses most.** Coins up more than 3% in 5 minutes, or with a burst of traders or net buyers, did worse than average in both halves of the data. The original scoring *rewarded* that, so it was buying the wrong coins.
* Calm, liquid coins with established holder bases lost least, but they rarely move enough to beat fees.
* "Soon" and brand-new coins are the only ones volatile enough to beat fees, but results swung from +13% to −19% between hours. There's no reliable edge there yet.
* Scoring coins by **predicted profit** picked better than random on held-out data, in every train/test split (about +1% per trade). Scoring by **chance of winning** picked *worse* than random.

What changed as a result:
1. The learner now predicts each trade's **expected profit after fees** and only buys when that's above `MIN_EXPECTED_PNL_PCT` (default 0). In a market like the one tested it mostly **sits out**, which is the cheapest thing it can do.
2. Anti-chase filters: `MAX_PRICE_CHANGE_5M_PCT=5` and `MAX_ABS_PRICE_CHANGE_1H_PCT=40`.
3. The prior weights were re-fitted to the measured directions (penalise activity bursts and 5m pumps, reward holder base and liquidity).
4. All open positions are priced with **one batched request** (it was one quote each), checked every 4s, and re-checked *during* slow scans. Before, a scan could leave positions unwatched for ~2 minutes.
5. Expensive honeypot checks run only on the best 5 candidates per scan. `MAX_TRADES_PER_DAY` is down from 150 to 60, because every trade pays ~2.5%.

**Second session (evening, measured costs on 150+ coins):**
* Round-trip cost depends mostly on **liquidity**: about 2.5% at $30k, about 1.4% at $300k, about 0.7% above that. Meteora-launched coins cost about 0.9% more than pump.fun ones.
* Coins with **>$100k liquidity** lost about 1.3% per trade in *both* sessions, against about 3% for all coins and **13–18% for the original settings**. "Soon"-stage coins lost 5–10% per trade.
* Defaults now target liquid, established graduated coins (`MIN_LIQUIDITY_USD=100000`, no 48h age cap, mcap up to $50M). The learner predicts the **price move**, and each buy is judged against **that coin's real quoted cost**.

**Continuous research (on by default).** While it runs, the bot records the coins it scans, polls their prices every 30s, and measures real trading costs. Every 6 hours it refits the cost model, trains on 70% of the last 24h, replays itself on the unseen 30%, swaps in the new model, and sends you the verdict on Telegram. In **live** mode, `REQUIRE_PROVEN_EDGE=true` means it only opens trades while the latest research shows a profit **after fees on unseen data**. Paper mode trades regardless, to keep collecting evidence.

**Do your own research loop.** Markets change, so re-run this regularly:

```bash
python -m memebot record --hours 24     # record live data (no trading, no wallet needed)
python -m memebot tune                  # search settings on the first 60%, check on the unseen last 40%
python -m memebot train                 # fit the bot's model to the recording before running it
python -m memebot backtest              # replay your current .env settings
```

Only trust a setting if it's positive on the **test** (unseen) part. A setting that only looks good on the data it was tuned on is noise.

## How it works

```
every 20s   scan ─▶ hard filters ─▶ Jupiter Shield ─▶ expected profit (learned) ≥ gate ─▶ top 5 ─▶ liquidity / honeypot test ─▶ BUY
every 4s    one batched price call for all positions ─▶ stop loss / take profit / trailing stop / time stop ─▶ sell at real quote
on close    learner updates its profit model and bucket stats, blacklists rug devs
```

**Scanning (`scanner.py`).** Jupiter's website tabs aren't a public API, so the bot rebuilds them from the documented Tokens v2 API: `/recent`, `toptrending/5m`, `toporganicscore/5m` and `toptraded/1h`, plus a **watchlist** that keeps re-checking new launches for `WATCH_HOURS`.
* *bonded*: has a `graduatedPool`.
* *soon*: on a launchpad curve and ≥ `SOON_MIN_BONDING_PCT` along it. Jupiter doesn't publish bonding-curve progress, so the bot estimates it. For pump.fun this is exact curve maths from market cap and the SOL price. For other launchpads it's market cap ÷ `LAUNCHPAD_GRADUATION_MCAP_USD`, which is rough.
* Established tokens with no launchpad (JUP, RAY …) are ignored.

**Filters (`filters.py`).** Rejects tokens that have mint or freeze authority still enabled, are flagged suspicious, have critical Jupiter Shield warnings, have low liquidity or few holders, show a low organic score (botted volume), have concentrated top holders or a big dev bag, are too new or too old, have more sells than buys, have few active traders, or have already pumped >150% in 5 minutes. "Soon" tokens get their own thresholds, because curve tokens are small and have no organic score yet.

**Pre-trade checks (`bot.py`).** Before every buy it gets real quotes to measure price impact, then quotes selling the tokens straight back. If the round trip loses more than `MAX_ROUNDTRIP_LOSS_PCT`, the token is skipped as a likely honeypot, taxed token or pool too thin to exit.

**Exits.** Stop loss, then take-profit on part of the position, then a trailing stop on the rest, plus a max hold time. Position value always comes from a real Jupiter sell quote, so a liquidity pull shows up straight away. If no sell route exists for 3 checks in a row, the trade is recorded as a rug.

**Learning (`learner.py`).**
1. An online linear model predicts each trade's **net profit %** from 14 entry features, and is updated after every closed trade. Because the error is squared, big losses teach it the most. It starts from a data-derived prior, or from `memebot train` on your own recordings.
2. Per-stage and per-launchpad average results adjust the prediction for categories that keep losing.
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

## Run it 24/7 and control it from your phone

**1. Get a small always-on server** (about £4–6/month: Hetzner CX22, DigitalOcean Basic, Vultr). Choose Ubuntu 24.04.

**2. Connect from your iPhone** with the free **Termius** app (host = the server's IP, user = root, password from the provider's email). Then run:

```bash
git clone https://github.com/th0samc24-commits/Codingwaffle.git
cd Codingwaffle && git checkout claude/epic-cori-ovxvfs
bash deploy/install.sh        # installs everything, starts the bot as a service (paper mode)
nano .env                     # add your Telegram token/chat id (see below); Ctrl+O, Enter, Ctrl+X to save
sudo systemctl restart memebot
```

It restarts by itself after crashes and reboots, and picks up its open positions again from `memebot.db`.

**3. Control it from Telegram.** Commands appear in the chat's menu button:

| Command | What it does |
|---|---|
| `/status` | Today's P&L, balance, open positions, paused or not |
| `/positions` | Each open position with live P&L |
| `/trades` | Last 10 closed trades |
| `/pause` / `/resume` | Stop / start opening new trades (open ones are still managed) |
| `/sellall` | Asks for `/sellall confirm`, then sells everything and pauses |
| `/settings` | Current key settings |
| `/set trade_size_sol 0.05` | Change a setting live; saved across restarts |
| `/learner` | What the model has learned |
| `/research` | Retrain on recorded data now and get the verdict |

Only messages from your own `TELEGRAM_CHAT_ID` are obeyed; anyone else who finds your bot is ignored. For safety, `DRY_RUN` and the wallet **can't** be changed from Telegram, and the daily loss limit can't be switched off.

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
