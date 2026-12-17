from __future__ import annotations

import json
import logging
import time

from .config import LAMPORTS_PER_SOL, Config
from .db import DB, day_start_ts
from .executor import BaseExecutor, SwapFailed
from .filters import NETWORK_FEE_PCT, estimated_roundtrip_pct, features, hard_filter, set_cost_model
from .jupiter import JupiterClient, JupiterError
from .learner import Learner, bucket_keys
from .notify import COMMANDS, Notifier, TelegramControl
from .research import ResearchRunner, summary_text
from .risk import Risk
from .scanner import Scanner, Token

log = logging.getLogger("memebot")

REENTRY_COOLDOWN_S = 6 * 3600
# settings that can be changed from Telegram with /set (never DRY_RUN or the wallet)
SETTABLE = {
    "trade_size_sol": float, "max_open_positions": int, "max_trades_per_day": int,
    "stop_loss_pct": float, "take_profit_pct": float, "take_profit_sell_fraction": float,
    "trailing_stop_pct": float, "max_hold_minutes": float, "min_expected_pnl_pct": float,
    "daily_profit_target_gbp": float, "daily_max_loss_gbp": float,
}
MAX_QUOTE_FAILURES = 3


class Bot:
    def __init__(self, cfg: Config, client: JupiterClient, db: DB, executor: BaseExecutor,
                 notifier: Notifier | None = None):
        self.cfg, self.client, self.db, self.ex = cfg, client, db, executor
        self.notify = notifier or Notifier()
        self.control: TelegramControl | None = None
        set_cost_model(db.get("cost_model"))   # fitted by `memebot train`, else built-in defaults
        self.recorder = None
        self.researcher: ResearchRunner | None = None
        if cfg.auto_research:
            from .recorder import Recorder
            self.recorder = Recorder(cfg, client, cfg.market_db_path, probes_per_cycle=1)
            self.researcher = ResearchRunner(cfg, cfg.market_db_path)
        for k, v in (db.get("overrides") or {}).items():   # settings changed from the phone survive restarts
            if k in SETTABLE:
                setattr(cfg, k, SETTABLE[k](v))
        self.scanner = Scanner(client, cfg)
        self.learner = Learner(db)
        self.risk = Risk(cfg, db, client, paper=executor.paper)
        self.quote_failures: dict[int, int] = {}
        self.halted_reason: str | None = None
        self.halted_day: float = 0.0
        self._last_manage = 0.0

    # ------------------------------------------------------------------ entries
    def find_entries(self) -> list[tuple[float, Token, dict]]:
        held = {r["mint"] for r in self.db.open_trades()}
        prelim: list[Token] = []
        scanned = self.scanner.scan()
        if self.recorder:
            try:
                self.recorder.snapshot(scanned)
            except Exception as e:
                log.warning("recording failed: %s", e)
        for t in scanned:
            if t.mint in held or self.db.recently_traded(t.mint, REENTRY_COOLDOWN_S):
                continue
            bl = self.db.is_blacklisted(t.mint, t.dev)
            reasons = [bl] if bl else hard_filter(t, self.cfg)
            if reasons:
                self.db.log_rejection(t.mint, t.symbol, t.stage, reasons)
                continue
            prelim.append(t)
        if not prelim:
            return []
        shield = self.client.shield([t.mint for t in prelim[:100]])
        picks = []
        for t in prelim:
            reasons = hard_filter(t, self.cfg, shield.get(t.mint))
            if reasons:
                self.db.log_rejection(t.mint, t.symbol, t.stage, reasons)
                continue
            f = features(t)
            move = self.learner.score(f, bucket_keys(t.stage, t.launchpad))
            net = move - estimated_roundtrip_pct(t) - NETWORK_FEE_PCT
            if net < self.cfg.min_expected_pnl_pct:
                self.db.log_rejection(t.mint, t.symbol, t.stage,
                                      [f"expected {net:+.1f}% after fees, below {self.cfg.min_expected_pnl_pct:+.1f}%"])
                continue
            picks.append((move, t, f))
        picks.sort(key=lambda x: -(x[0] - estimated_roundtrip_pct(x[1])))
        return picks

    def liquidity_check(self, mint: str, lamports: int) -> tuple[bool, str, float]:
        """Price impact + honeypot test using real Jupiter quotes."""
        try:
            probe_in = max(lamports // 20, 1_000_000)
            probe_out = self.ex.quote_buy(mint, probe_in)
            full_out = self.ex.quote_buy(mint, lamports)
            back = self.ex.quote_sell(mint, full_out)
        except JupiterError as e:
            return False, f"quote failed: {e}", 0.0
        if probe_out <= 0 or full_out <= 0:
            return False, "no route", 0.0
        impact = (1 - (full_out / lamports) / (probe_out / probe_in)) * 100
        roundtrip = (1 - back / lamports) * 100
        if impact > self.cfg.max_price_impact_pct:
            return False, f"price impact {impact:.1f}%", roundtrip
        if roundtrip > self.cfg.max_roundtrip_loss_pct:
            return False, f"round-trip loss {roundtrip:.1f}% (possible honeypot / tax / thin pool)", roundtrip
        return True, f"impact {impact:.1f}% roundtrip {roundtrip:.1f}%", roundtrip

    @property
    def paused(self) -> bool:
        return bool(self.db.get("paused", False))

    @property
    def edge_blocked(self) -> bool:
        """Live mode waits for research to show a positive edge on unseen data."""
        return (not self.ex.paper and self.cfg.require_proven_edge and self.cfg.auto_research
                and not (self.db.get("last_research") or {}).get("edge"))

    def try_enter(self) -> None:
        if self.paused or self.edge_blocked:
            return
        open_count = len(self.db.open_trades())
        balance = self.ex.sol_balance()
        ok, why = self.risk.can_open(open_count, balance)
        if not ok:
            log.debug("not opening: %s", why)
            return
        for score, t, f in self.find_entries()[: self.cfg.max_candidates_per_scan]:
            self._keep_positions_fresh()
            if self.paused:
                break
            ok, why = self.risk.can_open(len(self.db.open_trades()), self.ex.sol_balance())
            if not ok:
                break
            lamports = self.risk.position_size_lamports(self.ex.sol_balance())
            ok, detail, roundtrip = self.liquidity_check(t.mint, lamports)
            if not ok:
                self.db.log_rejection(t.mint, t.symbol, t.stage, [detail])
                continue
            net = score - roundtrip - NETWORK_FEE_PCT      # with this coin's real quoted cost
            if net < self.cfg.min_expected_pnl_pct:
                self.db.log_rejection(t.mint, t.symbol, t.stage, [f"too costly: {detail}, expected {net:+.1f}% net"])
                continue
            try:
                fill = self.ex.buy(t.mint, lamports)
            except (SwapFailed, JupiterError) as e:
                log.warning("buy %s failed: %s", t.symbol, e)
                continue
            sol_in = fill.in_amount / LAMPORTS_PER_SOL
            try:
                entry_price = self.client.prices_usd([t.mint]).get(t.mint) or t.usd_price
            except JupiterError:
                entry_price = t.usd_price
            self.db.open_trade(
                mint=t.mint, symbol=t.symbol, stage=t.stage, launchpad=t.launchpad, dev=t.dev,
                paper=int(self.ex.paper), sol_in=sol_in, token_amount=fill.out_amount,
                token_amount_initial=fill.out_amount, peak_value_sol=sol_in, score=score,
                features=f, buy_sig=fill.signature, sell_sigs="[]", entry_price_usd=entry_price, roundtrip_pct=roundtrip,
            )
            log.info("BUY  %-10s %-6s exp=%+.1f%% net size=%.3f SOL mcap=$%s liq=$%s %s",
                     t.symbol, t.stage, net, sol_in, f"{t.mcap:,.0f}", f"{t.liquidity:,.0f}", detail)
            self.notify.send(f"🟢 BUY {t.symbol} ({t.stage})\n{sol_in:.3f} SOL · expected {net:+.1f}% after fees\n"
                             f"mcap ${t.mcap:,.0f} · liq ${t.liquidity:,.0f}\n"
                             f"https://jup.ag/tokens/{t.mint}")

    # ------------------------------------------------------------------ exits
    def _keep_positions_fresh(self) -> None:
        """Scans can take a while on a rate-limited API; never let open positions go unwatched."""
        if self.db.open_trades() and time.time() - self._last_manage >= self.cfg.position_check_seconds:
            self.manage_positions()
        self.process_commands()

    def _sell(self, trade, amount: int, reason: str, final: bool) -> bool:
        if not self.ex.paper:
            actual = self.ex.token_balance(trade["mint"])
            if actual is not None:
                amount = min(amount, actual)
        if amount <= 0:
            self._close(trade, trade["sol_out"], reason + " (no tokens left)", rugged=False)
            return True
        try:
            fill = self.ex.sell(trade["mint"], amount)
        except (SwapFailed, JupiterError) as e:
            log.error("SELL %s failed: %s", trade["symbol"], e)
            self.notify.send(f"⚠️ SELL FAILED {trade['symbol']} ({reason}): {str(e)[:200]}\nWill keep retrying.")
            return False
        sol_out = trade["sol_out"] + fill.out_amount / LAMPORTS_PER_SOL
        sigs = json.loads(trade["sell_sigs"] or "[]") + [fill.signature]
        remaining = trade["token_amount"] - fill.in_amount
        self.db.update_trade(trade["id"], sol_out=sol_out, token_amount=max(remaining, 0), sell_sigs=json.dumps(sigs))
        if final or remaining <= 0:
            self._close(self.db.conn.execute("SELECT * FROM trades WHERE id=?", (trade["id"],)).fetchone(),
                        sol_out, reason, rugged=False)
        else:
            log.info("SELL %-10s partial (%s) +%.4f SOL", trade["symbol"], reason, fill.out_amount / LAMPORTS_PER_SOL)
            self.notify.send(f"💰 TOOK PROFIT {trade['symbol']}: sold part for "
                             f"{fill.out_amount / LAMPORTS_PER_SOL:.4f} SOL, trailing the rest")
        return True

    def _close(self, trade, sol_out: float, reason: str, rugged: bool) -> None:
        pnl_sol = sol_out - trade["sol_in"]
        pnl_pct = pnl_sol / trade["sol_in"] * 100
        try:
            pnl_gbp = pnl_sol * self.risk.sol_gbp()
        except (JupiterError, KeyError):
            pnl_gbp = None
        self.db.update_trade(trade["id"], status="closed", closed_at=time.time(), exit_reason=reason,
                             pnl_sol=pnl_sol, pnl_gbp=pnl_gbp, sol_out=sol_out)
        self.quote_failures.pop(trade["id"], None)
        log.info("EXIT %-10s %-14s pnl=%+.4f SOL (%+.1f%%) £%s", trade["symbol"], reason, pnl_sol, pnl_pct,
                 f"{pnl_gbp:+,.2f}" if pnl_gbp is not None else "?")
        icon = "☠️" if rugged else ("✅" if pnl_sol > 0 else "🔴")
        gbp = f"£{pnl_gbp:+,.2f}" if pnl_gbp is not None else "£?"
        self.notify.send(f"{icon} EXIT {trade['symbol']} ({reason})\n{pnl_pct:+.1f}% · {pnl_sol:+.4f} SOL · {gbp}"
                         + ("\nToken and dev blacklisted." if rugged or pnl_pct <= -50 else ""))
        self.learner.record_outcome(trade, pnl_pct, rugged)

    def _marks(self, trades) -> dict[str, float]:
        """One batched Price v3 call for every open position (instead of one quote each)."""
        mints = [tr["mint"] for tr in trades if tr["entry_price_usd"]]
        if not mints:
            return {}
        try:
            return self.client.prices_usd(mints)
        except JupiterError as e:
            log.warning("price batch failed, falling back to quotes: %s", e)
            return {}

    def _position_value(self, tr, prices: dict[str, float]) -> float | None:
        """Current value (SOL) of the tokens still held. Mid price if available, else a real sell quote."""
        price = prices.get(tr["mint"])
        if price and tr["entry_price_usd"]:
            return tr["sol_in"] * price / tr["entry_price_usd"] * tr["token_amount"] / max(tr["token_amount_initial"], 1)
        try:
            value = self.ex.quote_sell(tr["mint"], tr["token_amount"]) / LAMPORTS_PER_SOL
            self.quote_failures.pop(tr["id"], None)
            return value
        except JupiterError as e:
            n = self.quote_failures[tr["id"]] = self.quote_failures.get(tr["id"], 0) + 1
            log.warning("cannot price %s (%d/%d): %s", tr["symbol"], n, MAX_QUOTE_FAILURES, e)
            if n >= MAX_QUOTE_FAILURES and not self._sell(tr, tr["token_amount"], "unpriceable", True):
                self._close(tr, tr["sol_out"], "rug: no route to sell", rugged=True)
            return None

    def manage_positions(self, force_reason: str | None = None) -> float:
        """Check every open position against the exit rules. Returns total unrealised P&L in SOL.
        Triggers use the mid price relative to entry (same as the backtester); the actual sell
        is always executed at a real Jupiter quote."""
        self._last_manage = time.time()
        unrealised = 0.0
        trades = self.db.open_trades()
        prices = self._marks(trades) if not force_reason else {}
        for tr in trades:
            if force_reason:
                self._sell(tr, tr["token_amount"], force_reason, True)
                continue
            value = self._position_value(tr, prices)
            if value is None:
                continue
            total = tr["sol_out"] + value
            pnl_pct = (total / tr["sol_in"] - 1) * 100
            # value of the full original bag at today's price: tracks price, unaffected by partial sells
            mark = value * tr["token_amount_initial"] / max(tr["token_amount"], 1)
            peak = max(tr["peak_value_sol"], mark)
            if peak != tr["peak_value_sol"]:
                self.db.update_trade(tr["id"], peak_value_sol=peak)
            age_min = (time.time() - tr["opened_at"]) / 60
            drawdown = (1 - mark / peak) * 100 if peak > 0 else 0

            if pnl_pct <= -self.cfg.stop_loss_pct:
                self._sell(tr, tr["token_amount"], "stop_loss", True)
            elif not tr["took_profit"] and pnl_pct >= self.cfg.take_profit_pct:
                frac = self.cfg.take_profit_sell_fraction
                amt = tr["token_amount"] if frac >= 1 else int(tr["token_amount"] * frac)
                if self._sell(tr, amt, "take_profit", final=frac >= 1):
                    self.db.update_trade(tr["id"], took_profit=1)
            elif tr["took_profit"] and drawdown >= self.cfg.trailing_stop_pct:
                self._sell(tr, tr["token_amount"], "trailing_stop", True)
            elif age_min >= self.cfg.max_hold_minutes:
                self._sell(tr, tr["token_amount"], "time_stop", True)
            else:
                unrealised += total - tr["sol_in"]
        return unrealised

    # ------------------------------------------------------------------ phone control
    def positions_text(self) -> str:
        trades = self.db.open_trades()
        if not trades:
            return "No open positions."
        prices = self._marks(trades)
        lines = []
        for tr in trades:
            price = prices.get(tr["mint"])
            age = (time.time() - tr["opened_at"]) / 60
            if price and tr["entry_price_usd"]:
                value = tr["sol_in"] * price / tr["entry_price_usd"] * tr["token_amount"] / max(tr["token_amount_initial"], 1)
                pnl = ((tr["sol_out"] + value) / tr["sol_in"] - 1) * 100
                pnl_s = f"{pnl:+.1f}%"
            else:
                pnl_s = "?"
            lines.append(f"• {tr['symbol']} ({tr['stage']}) {pnl_s} · {tr['sol_in']:.3f} SOL · {age:.0f}m"
                         f"{' · TP taken' if tr['took_profit'] else ''}")
        return "Open positions:\n" + "\n".join(lines)

    def trades_text(self, n: int = 10) -> str:
        rows = self.db.closed_trades(paper=self.ex.paper)[-n:]
        if not rows:
            return "No closed trades yet."
        out = []
        for r in rows:
            pct = r["pnl_sol"] / r["sol_in"] * 100 if r["sol_in"] else 0
            out.append(f"{'✅' if pct > 0 else '🔴'} {r['symbol']} {pct:+.1f}% £{(r['pnl_gbp'] or 0):+.2f} ({r['exit_reason']})")
        return "Last trades:\n" + "\n".join(out)

    def settings_text(self) -> str:
        keys = list(SETTABLE)
        return (f"Mode: {'PAPER' if self.ex.paper else 'LIVE'}{' · PAUSED' if self.paused else ''}\n"
                + "\n".join(f"{k} = {getattr(self.cfg, k)}" for k in keys))

    def handle_command(self, cmd: str, args: list[str]) -> str:
        if cmd in ("start", "help"):
            return "Commands:\n" + "\n".join(f"/{c} - {d}" for c, d in COMMANDS)
        if cmd == "status":
            extra = ""
            if self.halted_reason:
                extra += f"\nStopped for today: {self.halted_reason}"
            if self.edge_blocked:
                extra += "\n⛔ Live entries waiting for research to find a proven edge (/research)."
            return f"{self.report()}{' · PAUSED' if self.paused else ''}{extra}"
        if cmd == "positions":
            return self.positions_text()
        if cmd == "trades":
            return self.trades_text()
        if cmd == "pause":
            self.db.put("paused", True)
            return "⏸ Paused: no new trades. Open positions are still managed. /resume to continue."
        if cmd == "resume":
            self.db.put("paused", False)
            return "▶️ Resumed."
        if cmd == "sellall":
            if args[:1] != ["confirm"]:
                return f"This sells all {len(self.db.open_trades())} open positions now. Send: /sellall confirm"
            self.db.put("paused", True)
            self.manage_positions(force_reason="phone_sell_all")
            return f"🧯 Sold everything and paused (send /resume to trade again).\n{self.report()}"
        if cmd == "settings":
            return self.settings_text()
        if cmd == "set":
            if len(args) != 2 or args[0] not in SETTABLE:
                return "Usage: /set <name> <value>\nChangeable: " + ", ".join(SETTABLE)
            name, raw = args
            try:
                value = SETTABLE[name](raw)
            except ValueError:
                return f"'{raw}' isn't a valid number."
            old = getattr(self.cfg, name)
            setattr(self.cfg, name, value)
            try:
                self.cfg.validate()
            except ValueError as e:
                setattr(self.cfg, name, old)
                return f"Rejected: {e}"
            overrides = self.db.get("overrides") or {}
            overrides[name] = value
            self.db.put("overrides", overrides)
            return f"✔️ {name}: {old} → {value} (saved)"
        if cmd == "research":
            if not self.researcher:
                return "Research is off (AUTO_RESEARCH=false)."
            if self.researcher.running:
                return "Research is already running; results will arrive here."
            self.research_step(force=True)
            last = self.db.get("last_research")
            prev = (f"\nLast result: edge {'YES' if last.get('edge') else 'NO'}, "
                    f"test avg {last.get('test_avg', 0):+.2f}% on {last.get('test_trades', 0)} trades") if last and last.get("ok") else ""
            return "🔬 Research started; results arrive here in a minute or two." + prev
        if cmd == "learner":
            sm = self.learner.summary()
            w = "\n".join(f"  {k}: {v:+.2f}" for k, v in sm["strongest_weights"].items())
            return (f"Trades learned: {sm['trades_learned']} (pre-trained on {sm['pretrained_on_samples']})\n"
                    f"Base expectation: {sm['base_expectation_pct']:+.2f}%/trade\nStrongest factors:\n{w}")
        return f"Unknown command /{cmd}. Send /help"

    def research_step(self, force: bool = False) -> None:
        if not self.researcher:
            return
        r = self.researcher.take_result()
        if r is not None:
            if r.get("ok"):
                from .learner import STATE_KEY, Learner
                if r.get("state"):
                    self.db.put(STATE_KEY, r["state"])
                    self.learner = Learner(self.db)
                if r.get("cost_model"):
                    self.db.put("cost_model", r["cost_model"])
                    set_cost_model(r["cost_model"])
                self.db.put("last_research", {k: v for k, v in r.items() if k not in ("state",)})
            log.info(summary_text(r, not self.ex.paper, self.cfg.require_proven_edge))
            self.notify.send(summary_text(r, not self.ex.paper, self.cfg.require_proven_edge))
        last = self.db.get("last_research_started", 0.0)
        if force or time.time() - last >= self.cfg.research_every_hours * 3600:
            if self.researcher.start():
                self.db.put("last_research_started", time.time())
                if self.recorder:
                    self.recorder.prune(self.cfg.research_window_hours * 2)

    def process_commands(self) -> None:
        if not self.control:
            return
        for cmd, args in self.control.pending():
            try:
                reply = self.handle_command(cmd, args)
            except Exception as e:   # never let a phone command crash the trading loop
                log.exception("command /%s failed", cmd)
                reply = f"Command failed: {e}"
            self.notify.send(reply)

    # ------------------------------------------------------------------ loop
    def report(self) -> str:
        today = self.db.closed_trades(since=day_start_ts(), paper=self.ex.paper)
        wins = sum(1 for r in today if (r["pnl_sol"] or 0) > 0)
        pnl_sol = sum(r["pnl_sol"] or 0 for r in today)
        try:
            gbp = f"£{pnl_sol * self.risk.sol_gbp():+,.2f}"
        except (JupiterError, KeyError):
            gbp = "£?"
        return (f"[{'PAPER' if self.ex.paper else 'LIVE'}] today: {len(today)} closed, {wins} wins, "
                f"pnl {pnl_sol:+.4f} SOL ({gbp}) | open {len(self.db.open_trades())} | "
                f"balance {self.ex.sol_balance():.4f} SOL | target £{self.cfg.daily_profit_target_gbp:,.0f}")

    def tick(self, do_scan: bool) -> None:
        if self.halted_reason and day_start_ts() > self.halted_day:
            log.info("new day - resuming trading")
            self.notify.send("🌅 New day - trading resumed.")
            self.halted_reason = None
        unrealised = self.manage_positions()
        reason = self.risk.day_status(unrealised)
        if reason and not self.halted_reason:
            self.halted_reason, self.halted_day = reason, day_start_ts()
            log.warning("STOPPING FOR TODAY: %s - closing all positions", reason)
            self.manage_positions(force_reason="day_stop")
            log.info(self.report())
            self.notify.send(f"🛑 STOPPED FOR TODAY: {reason}\nAll positions closed. Resumes 00:00 UTC.\n\n{self.report()}")
        if do_scan and not self.halted_reason:
            self.try_enter()

    def run(self) -> None:
        log.info("starting in %s mode", "PAPER" if self.ex.paper else "LIVE")
        self.notify.send(f"🤖 Bot started ({'PAPER' if self.ex.paper else 'LIVE - real money'})\n{self.report()}")
        last_scan = last_report = last_poll = 0.0
        last_tg_report = time.time()
        errors_in_a_row = 0
        while True:
            now = time.time()
            do_scan = now - last_scan >= self.cfg.scan_interval_seconds
            try:
                self.process_commands()
                self.tick(do_scan)
                if self.recorder and now - last_poll >= self.cfg.research_price_seconds:
                    self.recorder.poll_prices()
                    last_poll = now
                self.research_step()
                errors_in_a_row = 0
            except JupiterError as e:
                log.warning("tick error: %s", e)
                errors_in_a_row += 1
            except Exception as e:
                log.exception("unexpected error")
                errors_in_a_row += 1
                self.notify.send(f"❗ Bot error: {type(e).__name__}: {str(e)[:300]}")
            if errors_in_a_row == 10:
                self.notify.send("❗ 10 errors in a row - Jupiter may be down or rate limiting. Still trying.")
            if do_scan:
                last_scan = now
            if now - last_report >= 300:
                log.info(self.report())
                last_report = now
            if self.cfg.telegram_report_minutes > 0 and now - last_tg_report >= self.cfg.telegram_report_minutes * 60:
                try:
                    self.notify.send(f"📊 {self.report()}")
                except JupiterError:
                    pass
                last_tg_report = now
            time.sleep(self.cfg.position_check_seconds)
