from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from server.config import DADATA_API_KEY, HTTP_TIMEOUT
from server.enricher.models import Company
from server.fetcher import fetch_page

DADATA_URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party"
RUSPROFILE_SEARCH = "https://www.rusprofile.ru/ajax.php"
CHECKO_SEARCH = "https://checko.ru/search"
_MASK_RE = re.compile(r"[░*]")
_SITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)",
    re.IGNORECASE,
)

_api_lock = asyncio.Lock()
_last_api_at = 0.0


async def _wait_api_slot() -> None:
    global _last_api_at
    async with _api_lock:
        now = asyncio.get_event_loop().time()
        wait = 1.0 - (now - _last_api_at)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_api_at = asyncio.get_event_loop().time()


def _norm_site(raw: str) -> str:
    text = (raw or "").strip()
    if not text or _MASK_RE.search(text):
        return ""
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    parsed = urlparse(text)
    host = (parsed.netloc or parsed.path).lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return ""
    junk = (
        "rusprofile.ru",
        "checko.ru",
        "nalog.ru",
        "sbis.ru",
        "list-org.com",
        "spark-interfax.ru",
        "yandex.ru",
        "google.com",
        "vk.com",
        "zakupki.gov.ru",
        "kad.arbitr.ru",
        "fips.ru",
    )
    if any(host == d or host.endswith("." + d) for d in junk):
        return ""
    return host


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _dadata_headers() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Token {DADATA_API_KEY}",
    }


def company_from_dadata(inn: str, payload: dict[str, Any]) -> Company:
    suggestions = payload.get("suggestions") or []
    if not suggestions:
        return Company(inn=inn, error="DaData не нашла компанию по этому ИНН")
    data = (suggestions[0] or {}).get("data") or {}
    name_block = data.get("name") or {}
    management = data.get("management") or {}
    finance = data.get("finance") or {}
    sites = data.get("sites") or []
    emails = data.get("emails") or []
    phones = data.get("phones") or []

    website = ""
    for item in sites:
        website = _norm_site(((item or {}).get("data") or {}).get("domain") or (item or {}).get("value") or "")
        if website:
            break

    general_email = ""
    for item in emails:
        raw = ((item or {}).get("data") or {}).get("source") or (item or {}).get("value") or ""
        raw = str(raw).strip().lower()
        if raw and "@" in raw and not _MASK_RE.search(raw):
            general_email = raw
            break

    general_phone = ""
    for item in phones:
        raw = ((item or {}).get("data") or {}).get("source") or (item or {}).get("value") or ""
        digits = re.sub(r"\D", "", str(raw))
        if len(digits) >= 10:
            general_phone = digits
            break

    ceo_name = (management.get("name") or "").strip()
    ceo_position = (management.get("post") or "").strip()
    if ceo_name and not ceo_position:
        ceo_position = "Генеральный директор"

    return Company(
        inn=inn,
        name=(name_block.get("full_with_opf") or suggestions[0].get("value") or "").strip(),
        website=website,
        okved=str(data.get("okved") or "").strip(),
        revenue=_as_int(finance.get("revenue")),
        ceo_name=ceo_name,
        ceo_position=ceo_position,
        general_email=general_email,
        general_phone=general_phone,
    )


async def fetch_dadata(inn: str) -> Company:
    if not DADATA_API_KEY:
        return Company(inn=inn, error="Ключ DaData не задан")
    await _wait_api_slot()
    timeout = httpx.Timeout(HTTP_TIMEOUT, connect=min(10, HTTP_TIMEOUT))
    last_error = ""
    for attempt in range(1, 4):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(
                    DADATA_URL,
                    headers=_dadata_headers(),
                    json={"query": inn, "branch_type": "MAIN", "count": 5},
                )
            if resp.status_code == 403:
                return Company(inn=inn, error="DaData отклонила ключ (HTTP 403)")
            if resp.status_code == 429:
                last_error = "DaData: лимит запросов"
                await asyncio.sleep(2 * attempt)
                continue
            if resp.status_code >= 400:
                last_error = f"DaData HTTP {resp.status_code}"
                await asyncio.sleep(0.8 * attempt)
                continue
            return company_from_dadata(inn, resp.json())
        except Exception as exc:
            last_error = str(exc)
            await asyncio.sleep(0.8 * attempt)
    return Company(inn=inn, error=last_error or "DaData не ответила")


def _clean_rusprofile_inn(raw: str) -> str:
    return re.sub(r"\D", "", raw or "")


async def fetch_rusprofile(inn: str) -> Company:
    await _wait_api_slot()
    timeout = httpx.Timeout(HTTP_TIMEOUT, connect=min(10, HTTP_TIMEOUT))
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Accept-Language": "ru",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://www.rusprofile.ru/",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(
                RUSPROFILE_SEARCH,
                params={"query": inn, "action": "search"},
                headers=headers,
            )
        if resp.status_code >= 400:
            return Company(inn=inn, error=f"Rusprofile HTTP {resp.status_code}")
        data = resp.json()
    except Exception as exc:
        return Company(inn=inn, error=f"Rusprofile: {exc}")

    items = list(data.get("ul") or []) + list(data.get("ip") or [])
    match = None
    for item in items:
        if _clean_rusprofile_inn(str(item.get("inn") or "")) == inn:
            match = item
            break
    if match is None and items:
        match = items[0]
    if not match:
        return Company(inn=inn, error="Rusprofile не нашёл компанию")

    company = Company(
        inn=inn,
        name=str(match.get("name") or "").strip(),
        okved=str(match.get("main_okved_id") or "").strip(),
        revenue=_as_int(match.get("finance_revenue")),
        ceo_name=str(match.get("ceo_name") or "").strip(),
        ceo_position=str(match.get("ceo_type") or "").strip() or ("Генеральный директор" if match.get("ceo_name") else ""),
    )
    link = str(match.get("link") or match.get("url") or "").strip()
    if link:
        page_url = link if link.startswith("http") else f"https://www.rusprofile.ru{link}"
        html, _final, _code, _method = await fetch_page(page_url, delay_ms=0)
        site = _site_from_rusprofile_html(html)
        if site:
            company.website = site
    return company


def _site_from_rusprofile_html(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)
    # Блок «Сайт» на карточке. Маску ░ пропускаем.
    m = re.search(r"Сайт\s*\n\s*([^\n]+)", text)
    if m:
        site = _norm_site(m.group(1))
        if site:
            return site
    for a in soup.find_all("a", href=True):
        href = a.get("href") or ""
        if href.startswith("http"):
            site = _norm_site(href)
            if site:
                return site
    return ""


_CHECKO_SKIP_HOST = (
    "checko.ru",
    "yandex.ru",
    "google.com",
    "vk.com",
    "max.ru",
    "zakupki.gov.ru",
    "kad.arbitr.ru",
    "fips.ru",
    "fssp.gov.ru",
    "trudvsem.ru",
)


def _parse_revenue_text(text: str) -> int | None:
    m = re.search(
        r"Выручка.{0,40}?(\d+(?:[.,]\d+)?)\s*(млрд|млн|тыс)?",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return None
    num = float(m.group(1).replace(",", "."))
    unit = (m.group(2) or "").lower()
    mul = {"": 1, "тыс": 1_000, "млн": 1_000_000, "млрд": 1_000_000_000}[unit]
    return int(num * mul)


async def fetch_checko(inn: str) -> Company:
    await _wait_api_slot()
    timeout = httpx.Timeout(HTTP_TIMEOUT, connect=min(10, HTTP_TIMEOUT))
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "ru",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(CHECKO_SEARCH, params={"query": inn}, headers=headers)
        if resp.status_code >= 400:
            return Company(inn=inn, error=f"Checko HTTP {resp.status_code}")
        html = resp.text or ""
    except Exception as exc:
        return Company(inn=inn, error=f"Checko: {exc}")

    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "") if soup.title else ""
    name = title.split(" - ")[0].strip() if title else ""
    text = soup.get_text("\n", strip=True)
    ceo_name = ""
    ceo_position = ""
    for label in (
        "Генеральный директор",
        "Президент, председатель правления",
        "Президент",
        "Директор",
        "Руководитель",
    ):
        m = re.search(rf"{re.escape(label)}\s*\n\s*([А-ЯЁ][^\n]{{5,80}})", text)
        if m:
            ceo_position = label
            ceo_name = m.group(1).strip()
            break
    if not ceo_name:
        m = re.search(
            r"(Президент, председатель правления|Генеральный директор|Директор)\s+([А-ЯЁ][а-яё]+(?:\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.)?)",
            text,
        )
        if m:
            ceo_position = m.group(1)
            ceo_name = m.group(2).strip()

    okved = ""
    m = re.search(r"ОКВЭД-2\s*\n\s*(\d{2}(?:\.\d+)*)", text)
    if m:
        okved = m.group(1)

    website = ""
    email = ""
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if href.lower().startswith("mailto:") and not email:
            cand = href[7:].split("?")[0].strip().lower()
            if "@" in cand:
                email = cand
        site = _norm_site(href)
        if not site:
            continue
        if any(site == d or site.endswith("." + d) for d in _CHECKO_SKIP_HOST):
            continue
        website = site
        break

    if inn not in text and inn not in title:
        return Company(inn=inn, error="Checko не подтвердил ИНН на странице")

    return Company(
        inn=inn,
        name=name,
        website=website,
        okved=okved,
        revenue=_parse_revenue_text(text),
        ceo_name=ceo_name,
        ceo_position=ceo_position,
        general_email=email,
    )


def merge_company(primary: Company, fallback: Company) -> Company:
    data = primary.model_dump()
    other = fallback.model_dump()
    for key, value in other.items():
        if key in {"inn", "error"}:
            continue
        if data.get(key) in ("", None) and value not in ("", None):
            data[key] = value
    if primary.error and not (data.get("name") or data.get("ceo_name")):
        data["error"] = primary.error
        if fallback.error:
            data["error"] = f"{primary.error}; {fallback.error}"
    elif not data.get("name") and fallback.error:
        data["error"] = fallback.error
    else:
        data["error"] = ""
    return Company(**data)


async def get_company(inn: str) -> Company:
    dadata = await fetch_dadata(inn) if DADATA_API_KEY else Company(inn=inn, error="Ключ DaData не задан")
    need_fallback = (not dadata.name) or (not dadata.website) or (not dadata.ceo_name)
    if not need_fallback:
        return dadata
    rus = await fetch_rusprofile(inn)
    merged = rus if not DADATA_API_KEY else merge_company(dadata, rus)
    if merged.name and merged.ceo_name and merged.website:
        merged.error = ""
        return merged
    checko = await fetch_checko(inn)
    merged = merge_company(merged, checko)
    if merged.name or merged.ceo_name:
        merged.error = ""
    return merged
