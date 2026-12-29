"""Проверка адреса без отправки письма: есть ли MX и принимает ли сервер получателя.

SMTP идёт через порт 25. Render закрывает его на всех тарифах, поэтому сначала
проверяем, открыт ли порт, и без него ограничиваемся MX.
"""

from __future__ import annotations

import asyncio
import random
import smtplib
import socket
import string

import dns.exception
import dns.resolver

from server.db import db

SMTP_TIMEOUT = 5
CACHE_DAYS = 30
_PROBE_HOSTS = ("mxs.mail.ru", "mx.yandex.ru")
_NO_USER_MARKS = (
    "5.1.1", "5.1.10", "user unknown", "unknown user", "no such", "does not exist", "not found",
    "mailbox unavailable", "invalid recipient", "recipient rejected", "address rejected",
)
_POLICY_MARKS = ("5.7.", "spam", "blocked", "blacklist", "policy", "denied", "reputation", "relay")

_domain_locks: dict[str, asyncio.Lock] = {}


def smtp_port_open() -> bool:
    for host in _PROBE_HOSTS:
        try:
            with socket.create_connection((host, 25), timeout=SMTP_TIMEOUT):
                return True
        except OSError:
            continue
    return False


def lookup_mx(domain: str) -> tuple[str, list[str]]:
    """('ok', серверы) | ('none', []) | ('timeout', [])."""
    cached = db.cache_get("mx", domain, CACHE_DAYS)
    if cached:
        return cached["state"], cached["hosts"]
    resolver = dns.resolver.Resolver()
    resolver.lifetime = SMTP_TIMEOUT
    try:
        answers = resolver.resolve(domain, "MX")
        hosts = [str(r.exchange).rstrip(".") for r in sorted(answers, key=lambda r: r.preference)]
        state = "ok" if any(hosts) else "none"
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        state, hosts = "none", []
    except (dns.exception.DNSException, OSError):
        return "timeout", []
    hosts = [h for h in hosts if h]
    db.cache_set("mx", domain, {"state": state, "hosts": hosts})
    return state, hosts


def classify_reply(code: int, message: str) -> str:
    text = (message or "").lower()
    if code in (250, 251):
        return "verified"
    if code >= 500 and not any(m in text for m in _POLICY_MARKS):
        if code in (550, 551, 553) and any(m in text for m in _NO_USER_MARKS):
            return "invalid"
    return "risky"


def _smtp_session(host: str, domain: str, addresses: list[str]) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    try:
        with smtplib.SMTP(timeout=SMTP_TIMEOUT) as smtp:
            smtp.connect(host, 25)
            smtp.ehlo_or_helo_if_needed()

            def reset() -> bool:
                smtp.rset()
                return smtp.mail("")[0] == 250

            if not reset():
                return {a: ("risky", "сервер не разрешил проверку") for a in addresses}
            fake = "".join(random.choices(string.ascii_lowercase, k=14))
            code, message = smtp.rcpt(f"{fake}@{domain}")
            if code in (250, 251):
                return {a: ("risky", "домен принимает любые адреса, проверить ящик нельзя") for a in addresses}
            for i, address in enumerate(addresses):
                if i and i % 15 == 0 and not reset():
                    break
                code, message = smtp.rcpt(address)
                status = classify_reply(code, message.decode("utf-8", "replace"))
                note = {"verified": "", "invalid": "сервер: такого ящика нет"}.get(status, f"сервер ответил {code}")
                out[address] = (status, note)
    except (socket.timeout, TimeoutError):
        for address in addresses:
            out.setdefault(address, ("unknown", "почтовый сервер не ответил за 5 секунд"))
    except (smtplib.SMTPException, OSError):
        pass
    for address in addresses:
        out.setdefault(address, ("risky", "MX есть, SMTP не ответил"))
    return out


def _verify_domain_sync(domain: str, addresses: list[str], use_smtp: bool) -> dict[str, tuple[str, str]]:
    state, hosts = lookup_mx(domain)
    if state == "none":
        return {a: ("invalid", "у домена нет почтового сервера (MX)") for a in addresses}
    if state == "timeout":
        return {a: ("unknown", "DNS не ответил") for a in addresses}
    if not use_smtp:
        return {a: ("risky", "проверен только домен (MX), ящик не проверялся") for a in addresses}
    return _smtp_session(hosts[0], domain, addresses)


async def verify_addresses(addresses: list[str], *, inn: str = "", use_smtp: bool = True) -> dict[str, tuple[str, str]]:
    """{адрес: (статус, пояснение)}. Одно соединение на домен."""
    result: dict[str, tuple[str, str]] = {}
    pending: dict[str, list[str]] = {}
    for address in dict.fromkeys(addresses):
        cached = db.cache_get("email", f"{inn}|{address}", CACHE_DAYS)
        if cached:
            result[address] = (cached["status"], cached["note"])
        else:
            pending.setdefault(address.split("@")[1], []).append(address)

    async def one(domain: str, items: list[str]) -> None:
        lock = _domain_locks.setdefault(domain, asyncio.Lock())
        async with lock:
            got = await asyncio.to_thread(_verify_domain_sync, domain, items, use_smtp)
        for address, (status, note) in got.items():
            result[address] = (status, note)
            # Окончательные ответы запоминаем, сомнительные перепроверим в следующий раз.
            if status in {"verified", "invalid"}:
                db.cache_set("email", f"{inn}|{address}", {"status": status, "note": note})

    await asyncio.gather(*[one(d, items) for d, items in pending.items()])
    return result
