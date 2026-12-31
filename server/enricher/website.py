"""Узкий обход сайта: только ради людей с должностями и их адресов."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlparse

import httpx
from loguru import logger
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from server.config import ZENROWS_API_KEY
from server.db import db
from server.enricher.emails import clean_email
from server.enricher.names import is_person_name
from server.enricher.net import fetch, gate
from server.fetcher import _headers, _via_zenrows
from server.tls import TLS

PAGE_PATHS = (
    "/rukovodstvo", "/about/rukovodstvo", "/team", "/management", "/leadership",
    "/contacts", "/kontakty", "/about", "/o-kompanii",
)
# Через ZenRows каждая страница платная, поэтому берём главную и ещё три, сначала про руководство.
PROXY_PATHS = ("/rukovodstvo", "/about/rukovodstvo", "/team", "/contacts", "/kontakty")
_LINK_WORDS = ("контакт", "руководств", "команда", "менеджмент", "о компании", "contact", "management", "team")
MAX_PAGES = 7
MAX_PROXY_PAGES = 3
PAGE_TIMEOUT = 10
SITE_BUDGET = 60
CACHE_DAYS = 14
# Прошлый кэш запоминал страницу-заглушку как «сайт открыт». Новые разборы пишем отдельно.
CACHE_KIND = "site-v2"

POSITION_RE = re.compile(
    # Приставка обязательна в захвате: «зам. директора по продажам» — не директор по продажам.
    r"((?:(?:(?:первый\s+)?заместител\w*|помощник\w*|советник\w*|секретар\w*|исполняющ\w*\s+обязанности|врио|и\.\s?о\.)\s+)?"
    r"(?:"
    r"(?:генерального\s+директора(?:\s+по\s+[а-яё ]{3,30})?)"
    r"|(?:коммерческ\w*\s+директор\w*)"
    r"|(?:директор\w*\s+по\s+(?:продажам|закупкам|маркетингу|снабжению|развитию))"
    r"|(?:(?:руководител|начальник)\w*\s+(?:отдела|департамента|управления|службы)\s+"
    r"(?:продаж|закупок|снабжения|маркетинга|сбыта))"
    r"|(?:исполнительн\w*\s+директор\w*)"
    r"|(?:генеральн\w*\s+директор\w*)"
    r"|(?:\bРОП\b)))",
    re.IGNORECASE,
)
# Косвенный падеж в начале — кусок длинной должности; помощник и секретарь — не ЛПР.
_NOT_A_TITLE_RE = re.compile(r"^(?:\w+ого\s+директора|директора|помощник|советник|секретар)", re.IGNORECASE)
_WORD = r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?"
FIO_RE = re.compile(
    rf"({_WORD}\s+{_WORD}\s+[А-ЯЁ][а-яё]+(?:вич|вна|ична|инична)\b"
    rf"|{_WORD}\s+[А-ЯЁ]\.\s?[А-ЯЁ]\."
    rf"|[А-ЯЁ]\.\s?[А-ЯЁ]\.\s?{_WORD})"
)
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")


@dataclass
class SitePerson:
    fio: str
    position: str
    email: str = ""
    phone: str = ""


@dataclass
class SiteResult:
    people: list[SitePerson] = field(default_factory=list)
    pages_ok: int = 0
    used_proxy: bool = False
    note: str = ""


def normalize_fio(text: str) -> str:
    """«И.И. Иванов» → «Иванов И.И.», чтобы фамилия стояла первой."""
    value = " ".join((text or "").split())
    swapped = re.fullmatch(rf"([А-ЯЁ])\.\s?([А-ЯЁ])\.\s?({_WORD})", value)
    if swapped:
        return f"{swapped.group(3)} {swapped.group(1)}. {swapped.group(2)}."
    return value


def _block_emails(node) -> list[str]:
    found: list[str] = []
    for link in node.css("a[href^='mailto:']"):
        found.append(clean_email((link.attributes.get("href") or "")[7:].split("?")[0]))
    found += [clean_email(m) for m in EMAIL_RE.findall(node.text(separator=" "))]
    return [e for e in dict.fromkeys(found) if "@" in e and not e.endswith((".png", ".jpg", ".webp", ".svg"))]


def extract_people(html: str) -> list[SitePerson]:
    tree = HTMLParser(html or "")
    for node in tree.css("script, style, noscript"):
        node.decompose()
    people: dict[str, SitePerson] = {}
    for node in tree.css("p, li, tr, div, article, section, dd, td"):
        text = " ".join(node.text(separator=" ").split())
        if not 10 < len(text) <= 400:
            continue
        positions = list(POSITION_RE.finditer(text))
        names = list(FIO_RE.finditer(text))
        # Два человека в одном блоке — не понять, чья должность. Берём блоки поменьше.
        if len(positions) != 1 or len(names) != 1:
            continue
        title = " ".join(positions[0].group(1).split())
        if _NOT_A_TITLE_RE.match(title):
            continue
        fio = normalize_fio(names[0].group(1))
        emails = _block_emails(node)
        parent = node.parent
        if not emails and parent is not None:
            around = " ".join(parent.text(separator=" ").split())
            if len(around) <= 500 and len(FIO_RE.findall(around)) == 1:
                emails = _block_emails(parent)
        phone = re.search(r"(?:\+7|8)[\s(\-]*\d{3,5}[\s)\-]*[\d\s\-]{5,10}\d", text)
        person = SitePerson(
            fio=fio,
            position=title[0].upper() + title[1:],
            email=emails[0] if len(emails) == 1 else "",
            phone=phone.group(0).strip() if phone else "",
        )
        known = people.get(fio.lower())
        if known is None:
            people[fio.lower()] = person
        elif not known.email:
            known.email = person.email
        if len(people) >= 12:
            break
    for person in people_from_jsonld(html):
        known = people.get(person.fio.lower())
        if known is None:
            people[person.fio.lower()] = person
        elif not known.email:
            known.email = person.email
    return list(people.values())


def _looks_blocked(status: int, html: str) -> bool:
    """403, заглушка с cookie, проверка «вы робот» или пустая оболочка."""
    if status in (401, 403, 429, 503):
        return True
    low = (html or "").lower()
    if any(mark in low for mark in ("servicepipe.tech", "js-challenge", "доступ ограничен")):
        return True
    if len(low) < 2500 and ("location.reload" in low or "beget=begetok" in low):
        return True
    if status < 400 and "<script" in low:
        body = HTMLParser(html)
        for node in body.css("script, style, noscript"):
            node.decompose()
        return len(body.text(separator=" ").strip()) < 200
    return False


def _same_site(final: str, domain: str) -> bool:
    """Главная не должна уводить на магазин доменов или другой сайт."""
    host = urlparse(final or "").netloc.lower().removeprefix("www.")
    own = (domain or "").lower().removeprefix("www.")
    return not host or host == own or host.endswith("." + own)


def people_from_jsonld(html: str) -> list[SitePerson]:
    """Некоторые сайты кладут руководство в блок JSON-LD с типом Person."""
    found: list[SitePerson] = []

    def walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        title = " ".join(str(node.get("jobTitle") or "").split())
        name = normalize_fio(str(node.get("name") or ""))
        if "Person" in kinds and is_person_name(name) and POSITION_RE.search(title):
            raw_email = str(node.get("email") or "").split("?")[0]
            found.append(SitePerson(fio=name, position=title[0].upper() + title[1:], email=clean_email(raw_email)))
        for value in node.values():
            walk(value)

    for raw in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html or "", re.S | re.I):
        try:
            walk(json.loads(raw.strip()))
        except ValueError:
            continue
    return found


async def _direct(client: httpx.AsyncClient, url: str) -> tuple[int, str, str]:
    return await fetch(client, url, _headers(url))


def _extra_links(html: str, base: str) -> list[str]:
    host = urlparse(base).netloc
    out: list[str] = []
    for link in HTMLParser(html).css("a[href]"):
        href = link.attributes.get("href") or ""
        label = (link.text() or "").lower()
        if not any(w in label for w in _LINK_WORDS):
            continue
        full = urljoin(base, href).split("#")[0]
        if urlparse(full).netloc == host and full not in out:
            out.append(full)
    return out[:4]


async def _via_proxy(client: httpx.AsyncClient, url: str, *, js_render: bool) -> tuple[str, int]:
    try:
        page, code = await _via_zenrows(client, url, js_render=js_render)
    except httpx.HTTPError as exc:
        logger.warning("{}: ZenRows не ответил ({})", url, type(exc).__name__)
        return "", 0
    if not page:
        logger.warning("{}: ZenRows вернул код {}", url, code)
    return page, code


async def _crawl(domain: str, result: SiteResult, page_timeout: float, proxy_dead: bool) -> None:
    timeout = httpx.Timeout(page_timeout, connect=min(8.0, page_timeout))
    people: dict[str, SitePerson] = {}

    async def take(html: str) -> None:
        found = await asyncio.to_thread(extract_people, html)
        result.pages_ok += 1
        for person in found:
            known = people.get(person.fio.lower())
            if known is None:
                people[person.fio.lower()] = person
            elif not known.email:
                known.email = person.email
        result.people = list(people.values())

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, verify=False) as client:
        root = f"https://{domain}/"
        status, html, final = await _direct(client, root)
        if not status:
            root = f"http://{domain}/"
            status, html, final = await _direct(client, root)
        if status and status < 400 and not _same_site(final, domain):
            result.note = "сайт ведёт на чужой адрес"
            return
        blocked = await asyncio.to_thread(_looks_blocked, status, html)
        # Сайт не ответил серверу: из России через прокси он может открыться. Это платно, только по галочке.
        dead = not blocked and (not status or status >= 500)
        if ZENROWS_API_KEY and (blocked or (dead and proxy_dead)):
            result.used_proxy = True
        elif not status:
            result.note = "сайт не открылся"
            return
        elif dead:
            result.note = "сайт отдаёт ошибки"
            return
        elif blocked:
            result.note = "сайт закрыт для робота, ключа ZenRows нет"
            return

        base = final if status and status < 400 else root
        links = [] if blocked else await asyncio.to_thread(_extra_links, html, base)
        urls = list(dict.fromkeys(links + [urljoin(base, p) for p in PAGE_PATHS]))

        if result.used_proxy:
            no_credits = False
            queue = [root]
            seen: set[str] = set()
            async with httpx.AsyncClient(timeout=httpx.Timeout(40), verify=TLS) as proxy:
                while queue and len(seen) < MAX_PROXY_PAGES:
                    url = queue.pop(0)
                    if url in seen:
                        continue
                    seen.add(url)
                    # Отрисовка дороже в 2,5 раза и нужна против защиты, а не против недоступности.
                    page, code = await _via_proxy(proxy, url, js_render=blocked)
                    if code == 402:
                        # 402 у ZenRows — кончились кредиты или достигнут лимит ключа.
                        no_credits = True
                        break
                    if not page or await asyncio.to_thread(_looks_blocked, code or 200, page):
                        if url == root and dead:
                            break
                        continue
                    await take(page)
                    if url == root:
                        links_here = await asyncio.to_thread(_extra_links, page, url)
                        more = links_here + [urljoin(root, path) for path in PROXY_PATHS]
                        queue.extend(item for item in more if item not in seen)
            if result.pages_ok:
                result.note = "сайт открыт через ZenRows"
            elif no_credits:
                reason = "сайт не открылся" if dead else "сайт закрыт для робота"
                result.note = f"{reason}: на ZenRows кончились кредиты"
            elif dead:
                result.note = "сайт не открылся, ZenRows тоже не помог"
            else:
                result.note = "сайт закрыт для робота, ZenRows не помог"
            return

        if status < 400:
            await take(html)
        for url in urls:
            if result.pages_ok >= MAX_PAGES:
                break
            if gate.is_closed(urlparse(url).netloc):
                result.note = "сайт отдаёт ошибки"
                break
            code, page, _final = await _direct(client, url)
            if page and code < 400:
                await take(page)


async def find_people(domain: str, page_timeout: float = PAGE_TIMEOUT, proxy_dead: bool = False) -> SiteResult:
    cached = db.cache_get(CACHE_KIND, domain, CACHE_DAYS)
    if cached:
        cached["people"] = [SitePerson(**p) for p in cached["people"]]
        return SiteResult(**cached)
    result = SiteResult()
    try:
        # Через прокси страницы идут дольше, поэтому потолок вдвое больше.
        budget = SITE_BUDGET * 2 if proxy_dead else SITE_BUDGET
        await asyncio.wait_for(_crawl(domain, result, page_timeout, proxy_dead), budget)
    except (asyncio.TimeoutError, TimeoutError):
        result.note = "сайт отвечает слишком долго"
    except Exception as exc:
        result.note = f"сайт: {type(exc).__name__}"
    if result.pages_ok:
        db.cache_set(CACHE_KIND, domain, asdict(result))
    return result
