"""Сервер не должен замирать и раздуваться во время большого прогона."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.enricher import net  # noqa: E402


def _get(response: httpx.Response) -> tuple[int, str, str]:
    async def run():
        transport = httpx.MockTransport(lambda _request: response)
        async with httpx.AsyncClient(transport=transport) as client:
            return await net.fetch(client, f"https://cap-{id(response)}.ru/", {})

    return asyncio.run(run())


def test_huge_page_is_cut():
    body = b"a" * (net.MAX_PAGE_BYTES + 500_000)
    status, text, _ = _get(httpx.Response(200, content=body, headers={"content-type": "text/html"}))
    assert status == 200 and len(text) == net.MAX_PAGE_BYTES


def test_file_behind_contacts_link_is_not_downloaded():
    status, text, _ = _get(httpx.Response(200, content=b"%PDF" * 1000, headers={"content-type": "application/pdf"}))
    assert status == 200 and text == ""


def test_windows_1251_page_is_still_readable():
    body = "Коммерческий директор".encode("cp1251")
    _, text, _ = _get(httpx.Response(200, content=body, headers={"content-type": "text/html; charset=windows-1251"}))
    assert text == "Коммерческий директор"
