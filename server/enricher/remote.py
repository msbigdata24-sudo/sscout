"""Проверка ящиков на своём сервере (verifier/), когда у этого порт 25 закрыт."""

from __future__ import annotations

import httpx
from loguru import logger

from server.config import SMTP_VERIFIER_KEY, SMTP_VERIFIER_URL

BATCH = 100
FAILS_TO_STOP = 3


class RemoteVerifier:
    def __init__(self, url: str = SMTP_VERIFIER_URL, key: str = SMTP_VERIFIER_KEY) -> None:
        self.url = url.rstrip("/")
        self.key = key
        self.fails = 0
        self.stopped = ""

    def __bool__(self) -> bool:
        return bool(self.url and self.key)

    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.url, headers={"X-API-Key": self.key}, timeout=httpx.Timeout(timeout, connect=10)
        )

    async def problem(self) -> str:
        """Пустая строка — сервер готов проверять."""
        try:
            async with self._client(30) as client:
                resp = await client.get("/health")
            if resp.status_code == 401:
                return "ключ не подходит"
            resp.raise_for_status()
            if not resp.json().get("port25"):
                return "на нём закрыт порт 25"
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            return f"не отвечает ({type(exc).__name__})"
        return ""

    async def check(self, addresses: list[str]) -> dict[str, tuple[str, str]] | None:
        """None — сервер не ответил, тогда хватит проверки домена."""
        if self.stopped:
            return None
        out: dict[str, tuple[str, str]] = {}
        try:
            async with self._client(200) as client:
                for start in range(0, len(addresses), BATCH):
                    resp = await client.post("/verify", json={"emails": addresses[start:start + BATCH]})
                    resp.raise_for_status()
                    out.update({a: (v[0], v[1]) for a, v in resp.json()["results"].items()})
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            self.fails += 1
            logger.warning("Сервер проверки ящиков: {}", type(exc).__name__)
            if self.fails >= FAILS_TO_STOP:
                self.stopped = "сервер проверки перестал отвечать, дальше только домены"
                logger.warning(self.stopped)
            return None
        self.fails = 0
        return out
