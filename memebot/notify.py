"""Telegram alerts. Sends happen on a background thread so a slow Telegram never delays a sell."""
from __future__ import annotations

import logging
import queue
import threading
import time

import httpx

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, bot_token: str = "", chat_id: str = "", prefix: str = ""):
        self.enabled = bool(bot_token and chat_id)
        self.prefix = prefix
        self._q: queue.Queue[str | None] = queue.Queue(maxsize=200)
        if self.enabled:
            self._url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            self._chat_id = chat_id
            self._thread = threading.Thread(target=self._worker, daemon=True, name="telegram")
            self._thread.start()

    def send(self, text: str) -> None:
        if not self.enabled:
            return
        try:
            self._q.put_nowait(f"{self.prefix}{text}")
        except queue.Full:
            log.warning("telegram queue full, dropping alert")

    def _worker(self) -> None:
        with httpx.Client(timeout=10) as http:
            while True:
                text = self._q.get()
                if text is None:
                    return
                try:
                    r = http.post(self._url, json={"chat_id": self._chat_id, "text": text[:4000],
                                                   "disable_web_page_preview": True})
                    if r.status_code != 200:
                        log.warning("telegram error %s: %s", r.status_code, r.text[:200])
                except httpx.HTTPError as e:
                    log.warning("telegram send failed: %s", e)

    def close(self, timeout: float = 5.0) -> None:
        """Flush pending alerts before exit."""
        if self.enabled:
            self._q.put(None)
            self._thread.join(timeout)


def find_chat_id(bot_token: str) -> list[tuple[str, str]]:
    """Return (chat_id, name) for everyone who has messaged the bot recently."""
    r = httpx.get(f"https://api.telegram.org/bot{bot_token}/getUpdates", timeout=10)
    r.raise_for_status()
    out = {}
    for u in r.json().get("result", []):
        chat = (u.get("message") or u.get("my_chat_member") or {}).get("chat")
        if chat:
            name = chat.get("username") or chat.get("first_name") or chat.get("title") or ""
            out[str(chat["id"])] = name
    return list(out.items())


COMMANDS = [
    ("status", "Today's P&L, balance, open positions"),
    ("positions", "Open positions with live P&L"),
    ("trades", "Last 10 closed trades"),
    ("pause", "Stop opening new trades (keeps managing open ones)"),
    ("resume", "Start opening trades again"),
    ("sellall", "Sell every open position now"),
    ("settings", "Show key settings"),
    ("set", "Change a setting, e.g. /set trade_size_sol 0.05"),
    ("learner", "What the bot has learned"),
    ("research", "Retrain on recorded data now and report"),
    ("help", "List commands"),
]


class TelegramControl:
    """Receives commands from YOUR chat only (TELEGRAM_CHAT_ID); everyone else is ignored.
    Long-polls Telegram on a background thread; the bot executes commands on its main loop."""

    def __init__(self, bot_token: str, chat_id: str):
        self.enabled = bool(bot_token and chat_id)
        self.chat_id = str(chat_id)
        self._q: queue.Queue[tuple[str, list[str]]] = queue.Queue()
        if self.enabled:
            self._base = f"https://api.telegram.org/bot{bot_token}"
            threading.Thread(target=self._worker, daemon=True, name="telegram-cmd").start()

    def _worker(self) -> None:
        with httpx.Client(timeout=40) as http:
            offset = None
            try:  # skip anything sent while the bot was offline, so an old /sellall is never replayed
                old = http.get(f"{self._base}/getUpdates", params={"offset": -1}).json().get("result", [])
                if old:
                    offset = old[-1]["update_id"] + 1
                http.post(f"{self._base}/setMyCommands",
                          json={"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
            except (httpx.HTTPError, ValueError) as e:
                log.warning("telegram setup failed: %s", e)
            while True:
                try:
                    params = {"timeout": 30, "allowed_updates": '["message"]'}
                    if offset is not None:
                        params["offset"] = offset
                    for u in http.get(f"{self._base}/getUpdates", params=params).json().get("result", []):
                        offset = u["update_id"] + 1
                        msg = u.get("message") or {}
                        if str((msg.get("chat") or {}).get("id")) != self.chat_id:
                            log.warning("ignored telegram message from unknown chat %s", (msg.get("chat") or {}).get("id"))
                            continue
                        parts = (msg.get("text") or "").strip().split()
                        if parts and parts[0].startswith("/"):
                            self._q.put((parts[0][1:].split("@")[0].lower(), parts[1:]))
                except (httpx.HTTPError, ValueError, KeyError) as e:
                    log.debug("telegram poll error: %s", e)
                    time.sleep(5)

    def pending(self) -> list[tuple[str, list[str]]]:
        out = []
        while not self._q.empty():
            out.append(self._q.get_nowait())
        return out
