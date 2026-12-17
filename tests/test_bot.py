import base64
from datetime import datetime, timedelta, timezone

import pytest

from memebot.bot import Bot
from memebot.config import SOL_MINT, Config
from memebot.db import DB
from memebot.executor import PaperExecutor
from memebot.filters import features, hard_filter
from memebot.jupiter import JupiterError
from memebot.learner import Learner
from memebot.scanner import Token


def raw_token(mint, **over):
    now = datetime.now(timezone.utc)
    d = {
        "id": mint, "symbol": mint.upper()[:6], "name": mint, "decimals": 6, "dev": f"dev_{mint}",
        "usdPrice": 0.001, "liquidity": 150_000, "mcap": 400_000, "holderCount": 900,
        "organicScore": 70, "launchpad": "pump.fun", "graduatedPool": "pool1",
        "graduatedAt": now.isoformat(), "firstPool": {"createdAt": (now - timedelta(minutes=90)).isoformat()},
        "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True,
                  "topHoldersPercentage": 18, "devBalancePercentage": 1},
        "stats5m": {"buyVolume": 30_000, "sellVolume": 18_000, "numTraders": 140, "numNetBuyers": 25,
                    "priceChange": 2},
        "stats1h": {"priceChange": 15},
    }
    d.update(over)
    return d


class FakeJupiter:
    """Prices tokens in lamports-per-raw-unit; tests move `price` to simulate pumps and dumps."""

    def __init__(self, tokens):
        self.tokens = tokens
        self.price = {t["id"]: 1e-3 for t in tokens}   # lamports per raw token unit
        self.dead = set()

    def recent_tokens(self): return self.tokens
    def search_tokens(self, mints): return [t for t in self.tokens if t["id"] in mints]
    def category_tokens(self, *a, **k): return []
    def shield(self, mints): return {}
    def prices_usd(self, mints):
        out = {m: self.price[m] * 1000 for m in mints if m in self.price and m not in self.dead}
        out[SOL_MINT] = 200.0
        return out

    def order(self, inp, out, amount, taker=None):
        if inp == SOL_MINT:
            return {"outAmount": str(int(amount / self.price[out] * 0.995))}
        if inp in self.dead:
            raise JupiterError("no route")
        return {"outAmount": str(int(amount * self.price[inp] * 0.995))}


def make(tmp_path, tokens, **cfg_over):
    cfg_over.setdefault("min_expected_pnl_pct", -100)   # these tests exercise mechanics, not the entry model
    cfg_over.setdefault("auto_research", False)
    cfg = Config(db_path=str(tmp_path / "t.db"), min_age_minutes=0, **cfg_over)
    client = FakeJupiter(tokens)
    db = DB(cfg.db_path)
    return Bot(cfg, client, db, PaperExecutor(client, db, cfg)), client, db


def test_scanner_classifies_soon_and_bonded():
    cfg = Config()
    bonded = Token.from_api(raw_token("a"), cfg)
    soon = Token.from_api(raw_token("b", graduatedPool=None, graduatedAt=None, bondingCurve=85), cfg)
    early = Token.from_api(raw_token("c", graduatedPool=None, graduatedAt=None, bondingCurve=20), cfg)
    assert (bonded.stage, soon.stage, early.stage) == ("bonded", "soon", "new")
    est = Token.from_api(raw_token("d", launchpad=None, graduatedPool=None, graduatedAt=None), cfg)
    assert est.stage == "other"   # e.g. JUP/RAY: not a launchpad meme


def test_pump_bonding_progress_estimate():
    from memebot.scanner import bonding_progress
    cfg = Config()
    sol = 100.0
    assert bonding_progress("pump.fun", 28 * sol, sol, cfg) < 1       # fresh launch ~28 SOL mcap
    assert 99 < bonding_progress("pump.fun", 410 * sol, sol, cfg) < 101  # graduation ~410 SOL mcap
    assert bonding_progress("met-dbc", 30_000, sol, cfg) == 50


def test_hard_filter_rejects_rug_signals():
    cfg = Config(min_age_minutes=0)
    good = Token.from_api(raw_token("good"), cfg)
    assert hard_filter(good, cfg) == []
    bad = Token.from_api(raw_token("bad", audit={"mintAuthorityDisabled": False, "freezeAuthorityDisabled": True,
                                                  "topHoldersPercentage": 70}), cfg)
    reasons = hard_filter(bad, cfg)
    assert any("mint authority" in r for r in reasons) and any("top holders" in r for r in reasons)
    assert hard_filter(good, cfg, [{"type": "NOT_SELLABLE"}])


def test_full_cycle_take_profit_trailing_and_learning(tmp_path):
    bot, fake, db = make(tmp_path, [raw_token("moon")])
    bot.tick(do_scan=True)
    assert len(db.open_trades()) == 1
    fake.price["moon"] *= 1.6                      # +60% -> take profit on half
    bot.tick(do_scan=False)
    tr = db.open_trades()[0]
    assert tr["took_profit"] == 1 and tr["sol_out"] > 0
    fake.price["moon"] *= 1.5                      # new peak
    bot.tick(do_scan=False)
    fake.price["moon"] *= 0.7                      # -30% from peak -> trailing stop
    bot.tick(do_scan=False)
    assert not db.open_trades()
    closed = db.closed_trades()
    assert closed[0]["exit_reason"] == "trailing_stop" and closed[0]["pnl_sol"] > 0
    assert Learner(db).n == 1


def test_stop_loss_and_rug_blacklist(tmp_path):
    bot, fake, db = make(tmp_path, [raw_token("rug")])
    bot.tick(do_scan=True)
    fake.dead.add("rug")                           # liquidity pulled, no sell route
    for _ in range(3):
        bot.tick(do_scan=False)
    assert not db.open_trades()
    assert db.is_blacklisted("rug") and db.is_blacklisted("dev_rug")
    bot.tick(do_scan=True)                         # must not buy it again
    assert not db.open_trades()


def test_daily_loss_limit_halts_trading(tmp_path):
    toks = [raw_token(f"t{i}") for i in range(6)]
    bot, fake, db = make(tmp_path, toks, trade_size_sol=1.0, max_trade_pct_of_balance=100,
                         daily_max_loss_gbp=50, paper_start_sol=10, max_open_positions=3)
    bot.tick(do_scan=True)
    assert len(db.open_trades()) == 3
    for m in fake.price:
        fake.price[m] *= 0.75                     # everything -25% -> stop losses
    bot.tick(do_scan=True)
    assert bot.halted_reason and "loss limit" in bot.halted_reason
    assert not db.open_trades()


def test_daily_target_stops_bot(tmp_path):
    bot, fake, db = make(tmp_path, [raw_token("x")], daily_profit_target_gbp=5,
                         take_profit_sell_fraction=1.0)
    bot.tick(do_scan=True)
    fake.price["x"] *= 2
    bot.tick(do_scan=True)
    assert bot.halted_reason and "target" in bot.halted_reason


def test_honeypot_check_blocks_entry(tmp_path):
    bot, fake, db = make(tmp_path, [raw_token("hp")])
    real = fake.order
    fake.order = lambda i, o, a, taker=None: ({"outAmount": str(int(a * fake.price[i] * 0.5))}
                                             if i != SOL_MINT else real(i, o, a))
    bot.tick(do_scan=True)
    assert not db.open_trades()


def test_learner_lowers_score_for_losing_pattern(tmp_path):
    db = DB(str(tmp_path / "l.db"))
    lr = Learner(db)
    f = features(Token.from_api(raw_token("z"), Config()))
    before = lr.score(f, ["stage:bonded"])
    for _ in range(30):
        lr.learn(f, -20.0, ["stage:bonded"])
    assert lr.score(f, ["stage:bonded"]) < before - 3


def test_wallet_signing_roundtrip():
    from solders.hash import Hash
    from solders.keypair import Keypair
    from solders.message import MessageV0
    from solders.system_program import TransferParams, transfer
    from solders.transaction import VersionedTransaction
    import base58
    from memebot.wallet import load_keypair, sign_transaction_b64

    kp = Keypair()
    assert load_keypair(base58.b58encode(bytes(kp)).decode()).pubkey() == kp.pubkey()
    ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=Keypair().pubkey(), lamports=1))
    msg = MessageV0.try_compile(kp.pubkey(), [ix], [], Hash.default())
    unsigned = VersionedTransaction.populate(msg, [Keypair().sign_message(b"")])  # placeholder sig
    signed = VersionedTransaction.from_bytes(base64.b64decode(
        sign_transaction_b64(base64.b64encode(bytes(unsigned)).decode(), kp)))
    assert signed.verify_with_results() == [True]


class FakeNotifier:
    def __init__(self): self.msgs = []
    def send(self, text): self.msgs.append(text)


def test_telegram_alerts_on_buy_exit_and_day_stop(tmp_path):
    from memebot.notify import Notifier
    assert Notifier().enabled is False and Notifier("tok", "").enabled is False   # off unless configured
    bot, fake, db = make(tmp_path, [raw_token("x")], daily_profit_target_gbp=5, take_profit_sell_fraction=1.0)
    bot.notify = n = FakeNotifier()
    bot.tick(do_scan=True)
    fake.price["x"] *= 2
    bot.tick(do_scan=True)
    text = "\n".join(n.msgs)
    assert "BUY X" in text and "EXIT X" in text and "STOPPED FOR TODAY" in text
    assert "jup.ag/tokens/x" in text


def test_notifier_posts_to_telegram(monkeypatch):
    import httpx
    from memebot.notify import Notifier
    sent = []
    monkeypatch.setattr(httpx.Client, "post",
                        lambda self, url, json: sent.append((url, json)) or httpx.Response(200, json={"ok": True}))
    n = Notifier("123:ABC", "999")
    n.send("hello")
    n.close()
    assert sent == [("https://api.telegram.org/bot123:ABC/sendMessage",
                     {"chat_id": "999", "text": "hello", "disable_web_page_preview": True})]


def test_backtest_exit_simulation():
    from memebot.backtest import simulate_exit
    cfg = Config(stop_loss_pct=20, take_profit_pct=40, take_profit_sell_fraction=0.5,
                 trailing_stop_pct=20, max_hold_minutes=10)
    t = [1, 30, 60, 90, 120, 150]
    gross, why, _ = simulate_exit(cfg, t, [1, 1, 0.9, 0.79, 1, 1], 0)
    assert why == "stop_loss" and abs(gross - 0.79) < 1e-9
    gross, why, _ = simulate_exit(cfg, t, [1, 1, 1.5, 2.0, 1.55, 1], 0)
    assert why == "trailing_stop" and abs(gross - (0.5 * 1.5 + 0.5 * 1.55)) < 1e-9
    gross, why, _ = simulate_exit(cfg, t, [1, 1, 0, 0, 0, 0], 0)
    assert why == "rug" and gross == 0
    assert simulate_exit(cfg, [1, 30], [1, 1.1], 0) is None          # not enough data yet


def test_chase_filter_and_ev_gate(tmp_path):
    cfg = Config(min_age_minutes=0)
    pumped = Token.from_api(raw_token("p", stats5m={"buyVolume": 3e4, "sellVolume": 1e4, "numTraders": 200,
                                                     "numNetBuyers": 40, "priceChange": 25}), cfg)
    assert any("chasing" in r for r in hard_filter(pumped, cfg))
    bot, fake, db = make(tmp_path, [raw_token("q")], min_expected_pnl_pct=50)   # nothing expected to make 50%
    bot.tick(do_scan=True)
    assert not db.open_trades()


def test_phone_commands(tmp_path):
    bot, fake, db = make(tmp_path, [raw_token("cmd")])
    bot.tick(do_scan=True)
    assert "CMD" in bot.handle_command("positions", [])
    assert "Usage" in bot.handle_command("set", ["dry_run", "false"])          # can't flip to live from phone
    assert "Rejected" in bot.handle_command("set", ["daily_max_loss_gbp", "0"])  # loss limit stays mandatory
    assert "→ 0.05" in bot.handle_command("set", ["trade_size_sol", "0.05"])
    assert Bot(bot.cfg, fake, db, bot.ex).cfg.trade_size_sol == 0.05            # survives restart
    assert "confirm" in bot.handle_command("sellall", [])                         # asks first
    assert db.open_trades()
    bot.handle_command("sellall", ["confirm"])
    assert not db.open_trades() and bot.paused
    bot.tick(do_scan=True)
    assert not db.open_trades()                                                   # paused: no new buys
    bot.handle_command("resume", [])
    assert not bot.paused


def test_control_ignores_strangers(monkeypatch):
    import time as _t
    import httpx
    from memebot.notify import TelegramControl
    assert not TelegramControl("", "").enabled
    batches = [[], [{"update_id": 5, "message": {"chat": {"id": 666}, "text": "/sellall confirm"}},
                    {"update_id": 6, "message": {"chat": {"id": 42}, "text": "/set trade_size_sol 0.2"}}]]

    def fake_get(self, url, params=None):
        if batches:
            return httpx.Response(200, json={"result": batches.pop(0)})
        _t.sleep(0.05)
        return httpx.Response(200, json={"result": []})
    monkeypatch.setattr(httpx.Client, "get", fake_get)
    monkeypatch.setattr(httpx.Client, "post", lambda self, url, json=None: httpx.Response(200, json={}))
    c = TelegramControl("tok", "42")
    for _ in range(50):
        _t.sleep(0.02)
        got = c.pending()
        if got:
            break
    assert got == [("set", ["trade_size_sol", "0.2"])]      # the stranger's /sellall was dropped


def test_cost_model_fit_and_estimate():
    from memebot.backtest import Snap, fit_cost_model
    from memebot.filters import estimated_roundtrip_pct, set_cost_model, COST_MODEL
    saved = dict(COST_MODEL)
    cfg = Config()
    snaps = []
    for liq, lp, cost in [(5e3, "pump.fun", 3.0), (3e4, "pump.fun", 2.0), (3e5, "pump.fun", 1.0)] * 10:
        t = Token.from_api(raw_token("c", liquidity=liq, launchpad=lp), cfg)
        snaps.append(Snap(0, t, cost, [], []))
    m = fit_cost_model(snaps)
    assert m["b"] < -0.9            # more liquidity -> cheaper
    set_cost_model(m)
    cheap = Token.from_api(raw_token("d", liquidity=3e5), cfg)
    dear = Token.from_api(raw_token("e", liquidity=5e3), cfg)
    assert estimated_roundtrip_pct(cheap) < 1.5 < estimated_roundtrip_pct(dear)
    set_cost_model(saved)


def test_auto_research_records_and_gates_live(tmp_path):
    bot, fake, db = make(tmp_path, [raw_token("r")], auto_research=True,
                         market_db_path=str(tmp_path / "m.db"))
    bot.tick(do_scan=True)
    import sqlite3
    assert sqlite3.connect(str(tmp_path / "m.db")).execute("select count(*) from snapshots").fetchone()[0] == 1
    bot.research_step(force=True)
    bot.researcher._thread.join(10)
    bot.research_step()
    assert "not enough data" in db.get("last_research", {}).get("reason", "") or db.get("last_research") is None
    bot.ex.paper = False                       # pretend live: no proven edge -> no entries
    assert bot.edge_blocked
    db.put("last_research", {"ok": True, "edge": True})
    assert not bot.edge_blocked
