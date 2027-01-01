"""Что нужно для тысячи компаний: кэш MX, статусы без SMTP, продолжение после обрыва, отсечка сайтов."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

import httpx
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.config import ENRICH_DIR  # noqa: E402
from server.db import db  # noqa: E402
from server.enricher import jobs, net, verify  # noqa: E402
from server.enricher.sbis import Record  # noqa: E402


def _domain() -> str:
    return f"firma-{uuid.uuid4().hex[:8]}.ru"


class _Mx:
    preference = 10
    exchange = "mx.firma.ru."


def _count_dns(monkeypatch) -> list[str]:
    asked: list[str] = []

    def resolve(_self, domain, _type):
        asked.append(domain)
        return [_Mx()]

    monkeypatch.setattr(verify.dns.resolver.Resolver, "resolve", resolve)
    return asked


def test_one_mx_query_for_many_addresses_and_mx_ok(monkeypatch):
    asked = _count_dns(monkeypatch)
    domain = _domain()
    addresses = [f"user{i}@{domain}" for i in range(144)]
    got = asyncio.run(verify.verify_addresses(addresses, inn="1", use_smtp=False))
    asyncio.run(verify.verify_addresses([f"other@{domain}"], inn="2", use_smtp=False))
    assert asked == [domain]
    assert {status for status, _ in got.values()} == {"mx_ok"}


def test_mx_cache_survives_restart(monkeypatch):
    asked = _count_dns(monkeypatch)
    domain = _domain()
    verify.lookup_mx(domain)
    verify._mx_memory.clear()
    assert verify.lookup_mx(domain)[0] == "ok" and asked == [domain]


def test_mx_over_https_when_plain_dns_is_silent(monkeypatch):
    def silent(_self, _domain, _type):
        raise verify.dns.exception.Timeout()

    class Answer:
        def json(self):
            return {"Status": 0, "Answer": [{"type": 15, "data": "20 b.firma.ru."}, {"type": 15, "data": "10 a.firma.ru."}]}

    monkeypatch.setattr(verify.dns.resolver.Resolver, "resolve", silent)
    monkeypatch.setattr(verify.httpx, "get", lambda *_a, **_kw: Answer())
    monkeypatch.setattr(verify, "_plain_dns_off_until", 0.0)
    assert verify.lookup_mx(_domain()) == ("ok", ["a.firma.ru", "b.firma.ru"])


def test_hunter_checks_only_guesses_within_limit(monkeypatch):
    _count_dns(monkeypatch)
    domain = _domain()
    paid: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-KEY"] == "test-key"
        paid.append(request.url.params["email"])
        return httpx.Response(200, json={"data": {"status": "valid"}})

    real = httpx.AsyncClient
    monkeypatch.setattr(verify.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    addresses = [f"file@{domain}", f"first.last@{domain}", f"f.last@{domain}"]
    budget = verify.HunterBudget(limit=1, key="test-key")
    got = asyncio.run(
        verify.verify_addresses(addresses, inn="3", use_smtp=False, hunter=budget, hunter_for=set(addresses[1:]))
    )
    assert paid == [f"first.last@{domain}"] and budget.used == 1
    assert got[f"first.last@{domain}"][0] == "verified"
    assert got[f"file@{domain}"][0] == got[f"f.last@{domain}"][0] == "mx_ok"
    # Второй запуск берёт платный ответ из базы.
    asyncio.run(
        verify.verify_addresses(addresses, inn="3", use_smtp=False, hunter=budget, hunter_for={addresses[1]})
    )
    assert len(paid) == 1


def test_stopped_job_continues_from_where_it_was(monkeypatch):
    seen: list[str] = []
    job: dict[str, str] = {}

    async def fake_record(record, options, *, stage, **_kwargs):
        for name in ("file", "mail", "site", "check"):
            stage(name)
        seen.append(record.key)
        if len(seen) == 2:
            jobs.stop_job(job["id"])
        contact = {"inn": record.inn, "email": f"a{record.key}@firma.ru", "klass": "A", "status": "mx_ok"}
        return {"inn": record.inn, "name": record.name, "personal_count": 1}, [contact], []

    monkeypatch.setattr(jobs, "process_record", fake_record)

    async def scenario():
        records = [Record(key=str(i), name=f"Компания {i}") for i in range(5)]
        options = jobs.Options(smtp=False, concurrency=1, min_revenue_mln=0)
        job["id"] = jobs.start_job(records, options=options)["job_id"]
        await asyncio.gather(*jobs._tasks)
        first = db.get_enrich_job(job["id"])
        # Как будто сервер перезапустили посреди работы.
        db.update_enrich_job(job["id"], status="running")
        jobs.resume_interrupted()
        await asyncio.gather(*jobs._tasks)
        return first

    first = asyncio.run(scenario())
    last = db.get_enrich_job(job["id"])
    assert first["status"] == "stopped" and first["done"] == 2
    assert last["status"] == "done" and last["done"] == 5
    assert seen == ["0", "1", "2", "3", "4"]
    assert db.enrich_counts(job["id"])["mx_ok"] == 5
    book = load_workbook(ENRICH_DIR / f"{job['id']}.xlsx")
    assert book.sheetnames[0] == "Итого"
    assert len(book.sheetnames) == 6
    assert book["Итого"]["A2"].value == "Готовых к рассылке (из ЛПР топ)"
    assert (ENRICH_DIR / f"{job['id']}.csv").read_bytes().startswith("\ufeffИНН;".encode("utf-8"))


def test_site_that_keeps_failing_is_left_alone(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(net.asyncio, "sleep", no_sleep)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            host = _domain()
            first = await net.fetch(client, f"https://{host}/", {})
            second = await net.fetch(client, f"https://{host}/contacts", {})
            return first[0], second[0]

    assert asyncio.run(scenario()) == (500, 0)
    assert len(calls) == 3
