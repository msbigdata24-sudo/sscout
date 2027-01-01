"""Проверка адреса без отправки письма: есть ли MX и принимает ли сервер получателя.

SMTP идёт через порт 25. Render закрывает его на всех тарифах, поэтому сначала
проверяем, открыт ли порт, и без него ограничиваемся MX. Если в .env есть ключ
Hunter, подобранные адреса дополнительно проверяются через его API (платно).

Статусы:
    verified  сервер подтвердил ящик
    mx_ok     домен принимает почту, сам ящик не проверялся
    risky     сервер ответил, но подтвердить ящик нельзя
    unknown   не ответил DNS
    invalid   нет почтового сервера или такого ящика
"""

from __future__ import annotations

import asyncio
import os
import random
import smtplib
import socket
import string
import time

import dns.exception
import dns.resolver
import httpx
from loguru import logger

from server.config import HUNTER_API_KEY, HUNTER_LIMIT, REOON_API_KEY, REOON_LIMIT, VERIFY_VIA_API
from server.db import db

SMTP_TIMEOUT = 5
MX_CACHE_DAYS = 7
SMTP_CACHE_DAYS = 7
MX_MEMORY_SECONDS = 3600
MX_HOSTS_TRIED = 2
HUNTER_URL = "https://api.hunter.io/v2/email-verifier"
# Документация Reoon: https://www.reoon.com/articles/api-documentation-of-reoon-email-verifier/
# Только power: режим quick помечает несуществующий ящик как годный, если домен в порядке.
REOON_URL = "https://emailverifier.reoon.com/api/v1/verify"
# Бесплатный запрос остатка кредитов: по нему до старта видно, принят ли ключ.
REOON_BALANCE_URL = "https://emailverifier.reoon.com/api/v1/check-account-balance/"
# Неверный ключ Reoon отвечает 401; 402 и 403 — тоже отказ на весь прогон.
REOON_REJECT_CODES = frozenset({401, 402, 403})
REOON_KEY_REJECTED = "Reoon: ключ не принят, проверки отключены на весь прогон"
DOH_URL = "https://dns.google/resolve"
# У Hunter предел 10 запросов в секунду и 300 в минуту.
HUNTER_INTERVAL = 0.25
_PROBE_HOSTS = ("mxs.mail.ru", "mx.yandex.ru")
_NO_USER_MARKS = (
    "5.1.1", "5.1.10", "user unknown", "unknown user", "no such", "does not exist", "not found",
    "mailbox unavailable", "invalid recipient", "recipient rejected", "address rejected",
)
_POLICY_MARKS = ("5.7.", "spam", "blocked", "blacklist", "policy", "denied", "reputation", "relay")

NOTE_MX_ONLY = "проверен только домен (MX), ящик не проверялся"
NOTE_CATCH_ALL = "домен принимает любые адреса, проверить ящик нельзя"

_domain_locks: dict[str, asyncio.Lock] = {}
_mx_memory: dict[str, tuple[float, str, list[str]]] = {}
_reoon_next = 0.0
REOON_INTERVAL = 0.5


class MxStats:
    def __init__(self) -> None:
        self.cached = 0
        self.looked = 0

    def reset(self) -> None:
        self.cached = 0
        self.looked = 0


mx_stats = MxStats()
_hunter_next = 0.0
_plain_dns_off_until = 0.0

Verdict = tuple[str, str]


class HunterBudget:
    """Сколько платных проверок ещё можно потратить за один запуск."""

    def __init__(self, limit: int = HUNTER_LIMIT, key: str = HUNTER_API_KEY) -> None:
        self.key = key
        self.left = limit if key else 0
        self.used = 0
        self.stopped = ""

    def take(self) -> bool:
        if self.stopped or self.left <= 0:
            return False
        self.left -= 1
        self.used += 1
        return True


class ReoonBudget(HunterBudget):
    """Та же копилка, другой ключ. Пустой ключ — ноль проверок."""

    def __init__(self, limit: int = REOON_LIMIT, key: str = REOON_API_KEY) -> None:
        super().__init__(limit if VERIFY_VIA_API else 0, key if VERIFY_VIA_API else "")
        self.cached = 0
        self.credits = 0
        # Кого поставили в очередь (0 директор, 1–2 должность, 3 прочие) и по кому есть ответ.
        self.roles: dict[str, int] = {}
        self.answered: set[str] = set()
        # Пустой ключ — отказ сразу, без единого запроса.
        self.rejected = not self.key
        self.confirmed = False
        # Пока ключ не подтверждён, запросы идут по одному: иначе десять компаний разом получат 401.
        self.gate = asyncio.Lock()

    def _checked(self, *roles: int) -> int:
        return sum(1 for address in self.answered if self.roles.get(address) in roles)

    @property
    def directors_checked(self) -> int:
        return self._checked(0)

    @property
    def positions_checked(self) -> int:
        return self._checked(1, 2)

    @property
    def others_checked(self) -> int:
        return self._checked(3)

    def reject(self) -> None:
        self.rejected = True
        self.stopped = "ключ Reoon не принят"

    async def check_key(self) -> None:
        """Один бесплатный запрос до старта. Сеть молчит — не решаем, спросим по ходу."""
        if self.rejected:
            return
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(REOON_BALANCE_URL, params={"key": self.key})
            if resp.status_code in REOON_REJECT_CODES:
                self.reject()
            elif resp.status_code == 200:
                if resp.json().get("status") == "error":
                    self.reject()
                else:
                    self.confirmed = True
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Reoon: ключ проверить не удалось, {}", type(exc).__name__)


def reoon_verdict(payload: dict) -> Verdict | None:
    """Ответ power-режима Reoon. catch_all не считаем подтверждением ящика."""
    status = str(payload.get("status") or "")
    if payload.get("is_catch_all") or status == "catch_all":
        return "risky", NOTE_CATCH_ALL
    if status == "safe" and payload.get("is_deliverable"):
        return "verified", "проверено через Reoon"
    if status in {"invalid", "disabled", "disposable", "spamtrap"}:
        return "invalid", "Reoon: ящик не работает"
    if status == "role_account":
        return "risky", "Reoon: служебный ящик, не человек"
    if status in {"unknown", "inbox_full"}:
        return "unknown", "Reoon не смог подтвердить ящик"
    return None


def smtp_port_open() -> bool:
    for host in _PROBE_HOSTS:
        try:
            with socket.create_connection((host, 25), timeout=SMTP_TIMEOUT):
                return True
        except OSError:
            continue
    return False


def _mx_plain(domain: str) -> tuple[str, list[str]]:
    resolver = dns.resolver.Resolver()
    resolver.lifetime = SMTP_TIMEOUT
    try:
        answers = resolver.resolve(domain, "MX")
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return "none", []
    except (dns.exception.DNSException, OSError):
        return "timeout", []
    hosts = [str(r.exchange).rstrip(".") for r in sorted(answers, key=lambda r: r.preference)]
    hosts = [h for h in hosts if h]
    return ("ok" if hosts else "none"), hosts


def _mx_https(domain: str) -> tuple[str, list[str]]:
    """Запасной путь, когда обычный DNS молчит: VPN и некоторые сети режут MX-запросы."""
    try:
        data = httpx.get(DOH_URL, params={"name": domain, "type": "MX"}, timeout=SMTP_TIMEOUT).json()
        status = data.get("Status")
        records = [r["data"].split() for r in data.get("Answer") or [] if r.get("type") == 15]
        hosts = [host.rstrip(".") for _pref, host in sorted(records, key=lambda r: int(r[0]))]
    except (httpx.HTTPError, ValueError, KeyError):
        return "timeout", []
    if status not in (0, 3):
        return "timeout", []
    hosts = [h for h in hosts if h]
    return ("ok" if hosts else "none"), hosts


def lookup_mx(domain: str) -> tuple[str, list[str]]:
    """('ok', серверы) | ('none', []) | ('timeout', []). Один DNS-запрос на домен в сутки."""
    global _plain_dns_off_until
    hit = _mx_memory.get(domain)
    if hit and hit[0] > time.monotonic():
        mx_stats.cached += 1
        return hit[1], hit[2]
    cached = db.mx_get(domain, MX_CACHE_DAYS) or db.cache_get("mx", domain, MX_CACHE_DAYS)
    if cached:
        state, hosts = cached["state"], cached["hosts"]
        mx_stats.cached += 1
    else:
        mx_stats.looked += 1
        plain = time.monotonic() >= _plain_dns_off_until
        state, hosts = _mx_plain(domain) if plain else ("timeout", [])
        if state == "timeout":
            state, hosts = _mx_https(domain)
            # Обычный DNS молчит, а запасной отвечает — не ждём его на каждом домене.
            if plain and state != "timeout":
                _plain_dns_off_until = time.monotonic() + 600
                logger.warning("Обычный DNS не отвечает на MX, спрашиваю через HTTPS")
        if state == "timeout":
            return state, hosts
        db.mx_put(domain, state, hosts)
        db.cache_set("mx", domain, {"state": state, "hosts": hosts})
    _mx_memory[domain] = (time.monotonic() + MX_MEMORY_SECONDS, state, hosts)
    return state, hosts


def classify_reply(code: int, message: str) -> str:
    text = (message or "").lower()
    if code in (250, 251):
        return "verified"
    if code >= 500 and not any(m in text for m in _POLICY_MARKS):
        if code in (550, 551, 553) and any(m in text for m in _NO_USER_MARKS):
            return "invalid"
    return "risky"


def _smtp_session(host: str, domain: str, addresses: list[str]) -> dict[str, Verdict] | None:
    """None — с сервером не удалось даже поздороваться, стоит попробовать следующий."""
    out: dict[str, Verdict] = {}
    greeted = False
    try:
        # SMTP_HELO задан на сервере проверки: почтовые серверы смотрят, кем мы назвались.
        with smtplib.SMTP(timeout=SMTP_TIMEOUT, local_hostname=os.getenv("SMTP_HELO") or None) as smtp:
            smtp.connect(host, 25)
            smtp.ehlo_or_helo_if_needed()
            greeted = True

            def reset() -> bool:
                smtp.rset()
                return smtp.mail("")[0] == 250

            if not reset():
                return {a: ("mx_ok", "сервер не разрешил проверку ящика") for a in addresses}
            fake = "".join(random.choices(string.ascii_lowercase, k=14))
            code, _message = smtp.rcpt(f"{fake}@{domain}")
            if code in (250, 251):
                db.cache_set("catchall", domain, {"catch_all": True})
                return {a: ("risky", NOTE_CATCH_ALL) for a in addresses}
            for i, address in enumerate(addresses):
                if i and i % 15 == 0 and not reset():
                    break
                code, message = smtp.rcpt(address)
                status = classify_reply(code, message.decode("utf-8", "replace"))
                note = {"verified": "", "invalid": "сервер: такого ящика нет"}.get(status, f"сервер ответил {code}")
                out[address] = (status, note)
    except (smtplib.SMTPException, OSError):
        if not greeted:
            return None
    for address in addresses:
        out.setdefault(address, ("mx_ok", "почтовый сервер не ответил, ящик не проверялся"))
    return out


def _verify_domain_sync(domain: str, addresses: list[str], use_smtp: bool) -> dict[str, Verdict]:
    state, hosts = lookup_mx(domain)
    if state == "none":
        return {a: ("invalid", "у домена нет почтового сервера (MX)") for a in addresses}
    if state == "timeout":
        # unknown — это ответ проверки ящика; без неё пишем risky.
        status = "unknown" if use_smtp else "risky"
        return {a: (status, "DNS не ответил, домен не проверен") for a in addresses}
    if not use_smtp:
        return {a: ("mx_ok", NOTE_MX_ONLY) for a in addresses}
    if db.cache_get("catchall", domain, SMTP_CACHE_DAYS):
        return {a: ("risky", NOTE_CATCH_ALL) for a in addresses}
    for host in hosts[:MX_HOSTS_TRIED]:
        got = _smtp_session(host, domain, addresses)
        if got is not None:
            return got
    return {a: ("mx_ok", "почтовый сервер не ответил, ящик не проверялся") for a in addresses}


async def _reoon_one(client: httpx.AsyncClient, address: str, budget: ReoonBudget) -> Verdict | None:
    """None — ответа нет или ключ не принят, оставляем прежний статус."""
    global _reoon_next
    now = time.monotonic()
    slot = max(now, _reoon_next)
    _reoon_next = slot + REOON_INTERVAL
    if slot > now:
        await asyncio.sleep(slot - now)
    try:
        resp = await client.get(REOON_URL, params={"email": address, "key": budget.key, "mode": "power"})
    except httpx.HTTPError as exc:
        logger.warning("Reoon: {}", type(exc).__name__)
        return None
    if resp.status_code == 200:
        budget.confirmed = True
        try:
            return reoon_verdict(resp.json())
        except ValueError:
            return None
    if resp.status_code in REOON_REJECT_CODES:
        budget.reject()
        return None
    if resp.status_code == 429:
        budget.stopped = "лимит Reoon исчерпан"
    else:
        logger.warning("Reoon ответил {}", resp.status_code)
        return None
    logger.warning("Reoon: {}", budget.stopped)
    return None


async def _reoon_paid(client: httpx.AsyncClient, address: str, budget: ReoonBudget) -> Verdict | None:
    async def ask() -> Verdict | None:
        if not budget.take():
            return None
        return await _reoon_one(client, address, budget)

    if budget.confirmed:
        return await ask()
    async with budget.gate:
        return await ask()


async def _hunter_one(client: httpx.AsyncClient, address: str, budget: HunterBudget) -> Verdict | None:
    """None — ответа нет, оставляем то, что было."""
    global _hunter_next
    for attempt in range(3):
        now = time.monotonic()
        slot = max(now, _hunter_next)
        _hunter_next = slot + HUNTER_INTERVAL
        await asyncio.sleep(slot - now)
        try:
            resp = await client.get(HUNTER_URL, params={"email": address}, headers={"X-API-KEY": budget.key})
        except httpx.HTTPError as exc:
            logger.warning("Hunter: {}, попытка {}", type(exc).__name__, attempt + 1)
            await asyncio.sleep(2 ** attempt)
            continue
        if resp.status_code == 200:
            status = (resp.json().get("data") or {}).get("status", "")
            return {
                "valid": ("verified", "проверено через Hunter"),
                "invalid": ("invalid", "Hunter: ящик не работает"),
                "accept_all": ("risky", NOTE_CATCH_ALL),
                "webmail": ("risky", "Hunter: ящик на бесплатной почте"),
                "disposable": ("risky", "Hunter: одноразовый ящик"),
            }.get(status)
        if resp.status_code == 451:
            return "blocked", "владелец адреса запретил обработку (Hunter 451)"
        if resp.status_code in (401, 429):
            budget.stopped = "ключ Hunter не принят" if resp.status_code == 401 else "лимит Hunter исчерпан"
            logger.warning("Hunter: {}", budget.stopped)
            return None
        # 202 — проверка ещё идёт, 403 — слишком частые запросы, 5xx — временный сбой.
        logger.warning("Hunter ответил {}, попытка {}", resp.status_code, attempt + 1)
        await asyncio.sleep(2 ** attempt)
    return None


async def verify_addresses(
    addresses: list[str],
    *,
    inn: str = "",
    use_smtp: bool = True,
    hunter: HunterBudget | None = None,
    hunter_for: set[str] | None = None,
    reoon: ReoonBudget | None = None,
    remote=None,
) -> dict[str, Verdict]:
    """{адрес: (статус, пояснение)}. Одно соединение на домен."""
    result: dict[str, Verdict] = {}
    pending: dict[str, list[str]] = {}
    paid_set = hunter_for or set()
    # Отключённый Reoon не читает и свой кэш.
    if reoon and reoon.rejected:
        reoon = None
    for address in dict.fromkeys(addresses):
        paid_reoon = bool(reoon) and address in paid_set
        if paid_reoon:
            hit = db.reoon_get(address, 30)
            if hit:
                result[address] = (hit["status"], hit["note"])
                reoon.cached += 1
                reoon.answered.add(address)
                continue
        cached = None
        # Проверка только домена: старые вердикты по ящику из кэша не берём.
        if use_smtp or hunter or remote or paid_reoon:
            cached = db.cache_get("email", f"{inn}|{address}", SMTP_CACHE_DAYS) or db.cache_get(
                "email", address, SMTP_CACHE_DAYS
            )
        if cached:
            result[address] = (cached["status"], cached["note"])
            # Старый общий кэш тоже ответ Reoon: второй прогон не должен снова платить.
            if paid_reoon and cached["status"] in {"verified", "invalid", "risky", "unknown"}:
                db.reoon_put(address, cached["status"], cached.get("note") or "")
                reoon.cached += 1
                reoon.answered.add(address)
        else:
            pending.setdefault(address.split("@")[1], []).append(address)

    def remember(address: str, verdict: Verdict) -> None:
        saved = {"status": verdict[0], "note": verdict[1]}
        db.cache_set("email", f"{inn}|{address}", saved)
        # Повторный прогон того же адреса не должен снова тратить кредит.
        db.cache_set("email", address, saved)

    async def one(domain: str, items: list[str]) -> None:
        lock = _domain_locks.setdefault(domain, asyncio.Lock())
        async with lock:
            got = await remote.check(items) if remote and use_smtp else None
            if got is None:
                # Свой сервер не ответил — здесь порт закрыт, остаётся проверка домена.
                got = await asyncio.to_thread(_verify_domain_sync, domain, items, use_smtp and not remote)
        for address, verdict in got.items():
            result[address] = verdict
            # Окончательные ответы запоминаем, сомнительные перепроверим в следующий раз.
            if verdict[0] in {"verified", "invalid"}:
                remember(address, verdict)

    await asyncio.gather(*[one(d, items) for d, items in pending.items()])

    paid = [a for a in (hunter_for or set()) if a in result and result[a][0] == "mx_ok"]
    if reoon and paid:
        async with httpx.AsyncClient(timeout=70) as client:
            caught = {
                address.split("@")[1]
                for address, verdict in result.items()
                if verdict[1] == NOTE_CATCH_ALL
            }
            for address in sorted(paid, key=addresses.index):
                domain = address.split("@")[1]
                if domain in caught:
                    result[address] = ("risky", NOTE_CATCH_ALL)
                    db.reoon_put(address, "risky", NOTE_CATCH_ALL)
                    continue
                verdict = await _reoon_paid(client, address, reoon)
                if not verdict:
                    if reoon.stopped:
                        break
                    continue
                if verdict[0] != "unknown":
                    reoon.credits += 1
                reoon.answered.add(address)
                db.reoon_put(address, verdict[0], verdict[1])
                if verdict[1] == NOTE_CATCH_ALL:
                    caught.add(domain)
                result[address] = verdict
        paid = [a for a in paid if result[a][0] == "mx_ok"]
    if hunter and paid:
        async with httpx.AsyncClient(timeout=30) as client:
            for address in sorted(paid, key=addresses.index):
                if not hunter.take():
                    break
                verdict = await _hunter_one(client, address, hunter)
                if verdict:
                    result[address] = verdict
                    # Платный ответ запоминаем любой, чтобы не платить второй раз.
                    remember(address, verdict)
    return result
