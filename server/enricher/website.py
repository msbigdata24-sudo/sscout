from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from server.config import SITE_TIMEOUT
from server.enricher.models import Person, WebsiteParseResult
from server.fetcher import _candidate_urls, _headers, fetch_page
from server.phones import extract_phones, normalize_digits

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
FIO_RE = re.compile(
    r"\b([А-ЯЁ][а-яё]{1,20}(?:\s+[А-ЯЁ][а-яё]{1,20}){1,2})\b"
)
POSITION_RE = re.compile(
    r"(генеральн\w*\s+директор|коммерческ\w*\s+директор|"
    r"директор\s+по\s+продажам|руководитель\s+отдела\s+продаж|"
    r"начальник\s+отдела\s+продаж|\bроп\b|исполнительн\w*\s+директор|"
    r"управляющ\w*\s+директор|директор)",
    re.IGNORECASE,
)

PAGE_PATHS = (
    "/",
    "/contacts",
    "/contact",
    "/kontakty",
    "/kontakt",
    "/about",
    "/o-kompanii",
    "/o-nas",
    "/team",
    "/rukovodstvo",
    "/management",
)

ROLE_LOCAL = {
    "info",
    "sales",
    "sale",
    "zakaz",
    "order",
    "office",
    "mail",
    "hello",
    "contact",
    "contacts",
    "support",
    "inbox",
    "welcome",
    "reception",
    "admin",
}
PERSONAL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "yandex.ru",
    "ya.ru",
    "mail.ru",
    "bk.ru",
    "list.ru",
    "inbox.ru",
    "yahoo.com",
    "outlook.com",
    "hotmail.com",
    "icloud.com",
    "proton.me",
    "protonmail.com",
}

_domain_locks: dict[str, asyncio.Lock] = {}
_domain_last: dict[str, float] = {}
_beget_hosts: set[str] = set()


def _lock_for(host: str) -> asyncio.Lock:
    if host not in _domain_locks:
        _domain_locks[host] = asyncio.Lock()
    return _domain_locks[host]


async def _wait_domain(host: str) -> None:
    lock = _lock_for(host)
    async with lock:
        now = asyncio.get_event_loop().time()
        last = _domain_last.get(host, 0.0)
        wait = 2.0 - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        _domain_last[host] = asyncio.get_event_loop().time()


def _host_of(url: str) -> str:
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.netloc or "").lower()
    return host[4:] if host.startswith("www.") else host


def normalize_website(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    parsed = urlparse(text)
    if not parsed.netloc:
        return ""
    return f"https://{parsed.netloc.lower()}"


def is_personal_email(email: str) -> bool:
    domain = email.split("@")[-1].lower()
    return domain in PERSONAL_DOMAINS


def is_role_email(email: str) -> bool:
    local = email.split("@")[0].lower()
    local = local.split("+")[0]
    return local in ROLE_LOCAL or local.startswith("info") or local.startswith("sale")


def is_cookie_wall(html: str) -> bool:
    """Заглушка хостинга Beget: короткий скрипт ставит cookie и перезагружает страницу."""
    text = html or ""
    if not text or len(text) > 2500:
        return False
    low = text.lower()
    return "beget=begetok" in low or (
        "location.reload" in low and "set_cookie" in low and "document.cookie" in low
    )


async def _fetch_with_beget_cookie(url: str) -> tuple[str, str]:
    timeout = httpx.Timeout(SITE_TIMEOUT, connect=min(10, SITE_TIMEOUT))
    host = urlparse(url if "://" in url else f"https://{url}").netloc.lower()
    cookie_host = host[4:] if host.startswith("www.") else host
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        if cookie_host:
            client.cookies.set("beget", "begetok", domain=cookie_host)
        for candidate in _candidate_urls(url):
            try:
                resp = await client.get(candidate, headers=_headers(candidate))
            except Exception:
                continue
            html = resp.text or ""
            if resp.status_code >= 400 or not html or is_cookie_wall(html):
                continue
            if "<html" in html.lower() or len(html) > 400:
                return html, str(resp.url)
    return "", url


async def _fetch_site_html(url: str, *, host: str, use_proxy: bool) -> tuple[str, str, str]:
    if host in _beget_hosts:
        html, final = await _fetch_with_beget_cookie(url)
        if html:
            return html, final, "beget-cookie"

    html, final, _code, method = await fetch_page(url, use_proxy=use_proxy, delay_ms=0)
    if html and is_cookie_wall(html):
        html2, final2 = await _fetch_with_beget_cookie(url)
        if html2:
            _beget_hosts.add(host)
            return html2, final2, "beget-cookie"
        html = ""
        method = "cookie-wall"

    if not html and not use_proxy:
        html, final, _code, method = await fetch_page(url, use_proxy=True, delay_ms=0)
        if html and is_cookie_wall(html):
            html2, final2 = await _fetch_with_beget_cookie(url)
            if html2:
                _beget_hosts.add(host)
                return html2, final2, "beget-cookie"
            html = ""
            method = "cookie-wall"
    return html, final, method


def extract_emails(html: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    soup = BeautifulSoup(html or "", "html.parser")
    blobs = [html or "", soup.get_text(" ", strip=True)]
    for a in soup.find_all("a", href=True):
        href = a.get("href") or ""
        if href.lower().startswith("mailto:"):
            blobs.append(href[7:].split("?")[0])
    for blob in blobs:
        for match in EMAIL_RE.findall(blob):
            email = match.strip(".").lower()
            if email in seen or is_personal_email(email):
                continue
            if email.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
                continue
            seen.add(email)
            found.append(email)
    return found


def pick_general_email(emails: list[str]) -> str:
    for email in emails:
        if is_role_email(email):
            return email
    return emails[0] if emails else ""


def _format_phone(digits: str) -> str:
    d = normalize_digits(digits)
    if len(d) != 11:
        return digits
    return f"+{d[0]} ({d[1:4]}) {d[4:7]}-{d[7:9]}-{d[9:11]}"


def pick_sales_phone(html: str, phones: list[str]) -> str:
    text = BeautifulSoup(html or "", "html.parser").get_text("\n", strip=True)
    low = text.lower()
    for marker in ("отдел продаж", "отделa продаж", "менеджер по продажам", "sales"):
        idx = low.find(marker)
        if idx < 0:
            continue
        window = text[max(0, idx - 40) : idx + 80]
        found = extract_phones(f"<div>{window}</div>")
        if found:
            return found[0]["phone"]
    return ""


def extract_people(html: str, inn: str) -> list[Person]:
    soup = BeautifulSoup(html or "", "html.parser")
    people: list[Person] = []
    seen: set[str] = set()

    blocks = soup.find_all(["p", "li", "div", "article", "section", "td", "span", "h2", "h3", "h4"])
    for block in blocks:
        text = block.get_text(" ", strip=True)
        if not text or len(text) > 280:
            continue
        pos_m = POSITION_RE.search(text)
        fio_m = FIO_RE.search(text)
        if not pos_m or not fio_m:
            continue
        name = fio_m.group(1).strip()
        if name.lower() in seen:
            continue
        # Отсекаем куски вроде «Отдел Продаж»
        if POSITION_RE.search(name):
            continue
        seen.add(name.lower())
        emails = extract_emails(str(block))
        personal = next((e for e in emails if not is_role_email(e)), "")
        phones = extract_phones(str(block))
        people.append(
            Person(
                inn=inn,
                full_name=name,
                position=pos_m.group(0).strip(),
                email=personal,
                email_status="unknown",
                phone=phones[0]["phone"] if phones else "",
                source="website",
            )
        )
        if len(people) >= 12:
            break
    return people


async def parse_website(url: str, *, inn: str = "", use_proxy: bool = False) -> WebsiteParseResult:
    root = normalize_website(url)
    if not root:
        return WebsiteParseResult(error="Нет адреса сайта")
    host = _host_of(root)
    emails: list[str] = []
    phones: list[str] = []
    people: list[Person] = []
    pages_ok = 0
    last_error = ""
    sales_phone = ""
    seen_email: set[str] = set()
    seen_phone: set[str] = set()
    seen_people: set[str] = set()

    for path in PAGE_PATHS:
        page_url = urljoin(root + "/", path.lstrip("/")) if path != "/" else root + "/"
        await _wait_domain(host)
        html, _final, method = await _fetch_site_html(page_url, host=host, use_proxy=use_proxy)
        if not html:
            last_error = method
            continue
        pages_ok += 1
        for email in extract_emails(html):
            if email not in seen_email:
                seen_email.add(email)
                emails.append(email)
        for item in extract_phones(html, page_url):
            phone = item.get("phone") or ""
            if phone and phone not in seen_phone:
                seen_phone.add(phone)
                phones.append(phone)
        if not sales_phone:
            sales_phone = pick_sales_phone(html, phones)
        for person in extract_people(html, inn):
            key = person.full_name.lower()
            if key not in seen_people:
                seen_people.add(key)
                people.append(person)

    general_email = pick_general_email(emails)
    general_phone = phones[0] if phones else ""
    error = "" if pages_ok else (last_error or "Сайт не открылся")
    return WebsiteParseResult(
        emails=emails,
        phones=phones,
        general_email=general_email,
        general_phone=_format_phone(general_phone) if general_phone else "",
        sales_phone=_format_phone(sales_phone) if sales_phone else "",
        people=people,
        pages_ok=pages_ok,
        error=error,
    )
