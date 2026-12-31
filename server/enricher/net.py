"""Вежливые запросы к сайтам: пауза между обращениями, повторы, отсечка упавших."""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

import httpx
from loguru import logger

MIN_INTERVAL = 2.0
ATTEMPTS = 3
BREAKER_FAILS = 3
BREAKER_SECONDS = 600
RETRY_CODES = {429, 500, 502, 503, 504}
# Дальше этого страницу не читаем: по ссылке «Контакты» может лежать файл на десятки мегабайт.
MAX_PAGE_BYTES = 1_500_000
TEXT_KINDS = ("text/", "html", "xml", "json")


class HostGate:
    """Не чаще одного запроса в MIN_INTERVAL на сайт; после трёх сбоев подряд сайт не трогаем."""

    def __init__(self) -> None:
        self._next: dict[str, float] = {}
        self._fails: dict[str, int] = {}
        self._closed_until: dict[str, float] = {}

    def is_closed(self, host: str) -> bool:
        return self._closed_until.get(host, 0.0) > time.monotonic()

    async def wait(self, host: str) -> None:
        now = time.monotonic()
        slot = max(now, self._next.get(host, 0.0))
        self._next[host] = slot + MIN_INTERVAL
        if slot > now:
            await asyncio.sleep(slot - now)

    def ok(self, host: str) -> None:
        self._fails.pop(host, None)

    def fail(self, host: str) -> None:
        self._fails[host] = self._fails.get(host, 0) + 1
        if self._fails[host] >= BREAKER_FAILS:
            self._fails.pop(host, None)
            self._closed_until[host] = time.monotonic() + BREAKER_SECONDS
            logger.warning("{}: {} сбоя подряд, пока не обращаемся", host, BREAKER_FAILS)


gate = HostGate()


async def _get_text(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> tuple[int, str, str]:
    """Только текстовые страницы и не больше MAX_PAGE_BYTES."""
    async with client.stream("GET", url, headers=headers) as resp:
        body = bytearray()
        kind = resp.headers.get("content-type", "").lower()
        if not kind or any(mark in kind for mark in TEXT_KINDS):
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) >= MAX_PAGE_BYTES:
                    break
        text = bytes(body[:MAX_PAGE_BYTES]).decode(resp.encoding or "utf-8", errors="replace")
        return resp.status_code, text, str(resp.url)


async def fetch(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> tuple[int, str, str]:
    """(код, страница, конечный адрес). Код 0 — сайт не ответил."""
    host = urlparse(url).netloc
    status, text, final = 0, "", url
    for attempt in range(1, ATTEMPTS + 1):
        if gate.is_closed(host):
            break
        await gate.wait(host)
        try:
            got = await _get_text(client, url, headers)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Сайта по этому адресу нет — повторять нечего.
            break
        except httpx.TimeoutException:
            gate.fail(host)
            logger.warning("{}: нет ответа, попытка {} из {}", url, attempt, ATTEMPTS)
        except Exception as exc:
            logger.warning("{}: {}", url, type(exc).__name__)
            break
        else:
            status, text, final = got
            if status not in RETRY_CODES:
                gate.ok(host)
                break
            gate.fail(host)
            logger.warning("{}: код {}, попытка {} из {}", url, status, attempt, ATTEMPTS)
        if attempt < ATTEMPTS:
            await asyncio.sleep(2 ** (attempt - 1))
    return status, text, final
