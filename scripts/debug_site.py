"""Разбор сайта компании: где лежит команда, есть ли люди в HTML и JSON-LD, не пустая ли оболочка.

Запуск из корня проекта:
    .\\.venv\\Scripts\\python.exe scripts\\debug_site.py sibnefteprovod.ru gloria-jeans.ru
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from selectolax.lexbor import LexborHTMLParser as HTMLParser  # noqa: E402

from server.config import ZENROWS_API_KEY  # noqa: E402
from server.enricher.net import fetch  # noqa: E402
from server.enricher.website import FIO_RE, POSITION_RE, _looks_blocked, extract_people  # noqa: E402
from server.fetcher import _headers, _via_zenrows  # noqa: E402

TEAM_LINK = re.compile(r"team|команд|руковод|management|about|о-компан|о_компан|leadership|manager", re.IGNORECASE)
TEAM_PATHS = (
    "/leadership", "/rukovodstvo", "/management", "/team", "/about/management", "/about/team",
    "/o-kompanii/rukovodstvo", "/o-kompanii/komanda", "/company/management", "/company/team",
)
OUT = ROOT / "data" / "test-tmp" / "debug-site"


async def get(client: httpx.AsyncClient, url: str) -> tuple[int, str, str, str]:
    status, html, final = await fetch(client, url, _headers(url))
    how = "напрямую"
    if (not status or status >= 500 or _looks_blocked(status, html)) and ZENROWS_API_KEY:
        try:
            page, code = await _via_zenrows(client, url, js_render=_looks_blocked(status, html))
        except httpx.HTTPError:
            page, code = "", 0
        if page:
            status, html, final, how = code, page, url, "через ZenRows"
        else:
            how = f"ZenRows ответил {code}"
    return status, html, final, how


def jsonld_people(html: str) -> list[str]:
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            kind = node.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if "Person" in kinds:
                found.append(f"{node.get('name', '')} | {node.get('jobTitle', '')}")
            for value in node.values():
                walk(value)

    for raw in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            walk(json.loads(raw.strip()))
        except ValueError:
            found.append("(битый JSON-LD)")
    return found


def shell_signs(html: str) -> list[str]:
    low = html.lower()
    signs = [mark for mark in ("__next_data__", "ng-app", "data-reactroot", 'id="root"', 'id="app"', "nuxt") if mark in low]
    body = HTMLParser(html)
    for node in body.css("script, style, noscript"):
        node.decompose()
    text = " ".join(body.text(separator=" ").split())
    if len(text) < 300:
        signs.append(f"видимого текста всего {len(text)} знаков")
    return signs


def fio_with_position(html: str) -> list[str]:
    body = HTMLParser(html)
    for node in body.css("script, style, noscript"):
        node.decompose()
    text = " ".join(body.text(separator=" ").split())
    hits = []
    for m in FIO_RE.finditer(text):
        around = text[max(0, m.start() - 120): m.end() + 120]
        pos = POSITION_RE.search(around)
        if pos:
            hits.append(f"{m.group(1)} — {pos.group(1)}")
    return list(dict.fromkeys(hits))


async def look(domain: str) -> None:
    print(f"\n===== {domain}")
    OUT.mkdir(parents=True, exist_ok=True)
    timeout = httpx.Timeout(25, connect=10)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, verify=False) as client:
        status, html, final, how = await get(client, f"https://{domain}/")
        if not status:
            status, html, final, how = await get(client, f"http://{domain}/")
        host = urlparse(final).netloc.lower().removeprefix("www.")
        print(f"главная: код {status}, {how}, адрес после переходов {final}, {len(html)} знаков")
        if host and host != domain and not host.endswith("." + domain):
            print(f"!! главная увела на чужой домен {host}")
        (OUT / f"{domain}-home.html").write_text(html, encoding="utf-8")
        print("признаки оболочки:", shell_signs(html) or "нет")

        links = []
        for a in HTMLParser(html).css("a[href]"):
            href = a.attributes.get("href") or ""
            label = " ".join((a.text() or "").split())
            if TEAM_LINK.search(href) or TEAM_LINK.search(label):
                full = urljoin(final, href).split("#")[0]
                if full not in links:
                    links.append(full)
        print("ссылки на команду/о компании:", links[:15] or "нет")

        pages = [final] + [u for u in links if urlparse(u).netloc.lower().removeprefix("www.") in {host, domain}][:6]
        pages += [urljoin(f"https://{host or domain}/", p) for p in TEAM_PATHS]
        for url in dict.fromkeys(pages):
            code, page, _final, way = await get(client, url)
            if code != 200 or not page:
                if url not in pages[:1]:
                    print(f"  {url}: код {code} ({way})")
                continue
            people = extract_people(page)
            pairs = fio_with_position(page)
            ld = jsonld_people(page)
            print(f"  {url}: код {code} ({way}), парсер нашёл {len(people)}, ФИО рядом с должностью {len(pairs)}, JSON-LD Person {len(ld)}")
            for p in people[:5]:
                print(f"      парсер: {p.fio} | {p.position} | {p.email}")
            for p in pairs[:8]:
                print(f"      текст: {p}")
            for p in ld[:5]:
                print(f"      json-ld: {p}")


async def main() -> None:
    print("ключ ZenRows на этом компьютере:", "есть" if ZENROWS_API_KEY else "нет, только прямой запрос")
    for domain in sys.argv[1:]:
        try:
            await look(domain)
        except Exception as exc:  # noqa: BLE001
            print(f"{domain}: сбой {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    asyncio.run(main())
