"""Telegram alerts. Sends happen on a background thread so a slow Telegram never delays a sell."""
from __future__ import annotations

import logging
import queue
import threading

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
