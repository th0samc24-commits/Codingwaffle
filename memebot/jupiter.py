"""Thin client for Jupiter's public APIs (Tokens v2, Price v3, Ultra swap)."""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)


class JupiterError(RuntimeError):
    pass


class JupiterClient:
    def __init__(self, base_url: str, api_key: str = "", timeout: float = 15.0, requests_per_second: float = 1.0):
        self._min_interval = 1.0 / requests_per_second if requests_per_second > 0 else 0.0
        self._last = 0.0
        headers = {"Accept": "application/json"}
        if api_key:
            headers["x-api-key"] = api_key
        self._http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def _throttle(self) -> None:
        wait = self._last + self._min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _request(self, method: str, path: str, *, retries: int = 3, **kw) -> Any:
        delay = 1.0
        for attempt in range(retries):
            try:
                self._throttle()
                r = self._http.request(method, path, **kw)
                if r.status_code == 429:
                    delay = max(delay, 5.0)
                    raise JupiterError(f"429 rate limited")
                if r.status_code >= 500:
                    raise JupiterError(f"{r.status_code} {r.text[:200]}")
                if r.status_code >= 400:
                    raise JupiterError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
                return r.json()
            except (httpx.HTTPError, JupiterError) as e:
                retryable = not (isinstance(e, JupiterError) and "->" in str(e))
                if attempt == retries - 1 or not retryable:
                    raise JupiterError(str(e)) from e
                log.debug("retrying %s %s after %s", method, path, e)
                time.sleep(delay)
                delay *= 2

    # ---------- Tokens v2 ----------
    def recent_tokens(self) -> list[dict]:
        """Tokens that recently got their first pool (new launches / bonding-curve tokens)."""
        return self._request("GET", "/tokens/v2/recent") or []

    def category_tokens(self, category: str = "toptrending", interval: str = "5m", limit: int = 100) -> list[dict]:
        """category: toptrending | toptraded | toporganicscore; interval: 5m | 1h | 6h | 24h"""
        return self._request("GET", f"/tokens/v2/{category}/{interval}", params={"limit": limit}) or []

    def search_tokens(self, mints: list[str]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(mints), 100):
            chunk = ",".join(mints[i:i + 100])
            out.extend(self._request("GET", "/tokens/v2/search", params={"query": chunk}) or [])
        return out

    # ---------- Price v3 ----------
    def prices_usd(self, mints: list[str]) -> dict[str, float]:
        out: dict[str, float] = {}
        for i in range(0, len(mints), 50):
            data = self._request("GET", "/price/v3", params={"ids": ",".join(mints[i:i + 50])}) or {}
            for mint, v in data.items():
                if v and v.get("usdPrice") is not None:
                    out[mint] = float(v["usdPrice"])
        return out

    # ---------- Ultra ----------
    def order(self, input_mint: str, output_mint: str, amount: int, taker: str | None = None) -> dict:
        """Quote (taker=None) or quote + unsigned transaction (taker=wallet)."""
        params = {"inputMint": input_mint, "outputMint": output_mint, "amount": str(int(amount))}
        if taker:
            params["taker"] = taker
        data = self._request("GET", "/ultra/v1/order", params=params)
        if data.get("errorMessage") and not data.get("outAmount"):
            raise JupiterError(f"order failed: {data.get('errorMessage')}")
        return data

    def execute(self, signed_tx_b64: str, request_id: str) -> dict:
        return self._request(
            "POST", "/ultra/v1/execute", retries=1,
            json={"signedTransaction": signed_tx_b64, "requestId": request_id},
        )

    def holdings(self, wallet: str) -> dict:
        return self._request("GET", f"/ultra/v1/holdings/{wallet}")

    def shield(self, mints: list[str]) -> dict[str, list[dict]]:
        """Jupiter's own token-risk warnings, keyed by mint."""
        try:
            data = self._request("GET", "/ultra/v1/shield", params={"mints": ",".join(mints)})
            return data.get("warnings", {}) or {}
        except JupiterError as e:
            log.warning("shield unavailable: %s", e)
            return {}
