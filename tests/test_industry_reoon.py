"""Отраслевой приоритет A/B/C и выключатель Reoon."""

from __future__ import annotations

import asyncio
import io
import uuid

import httpx
import pytest
from openpyxl import load_workbook

from server.db import db
from server.enricher import jobs, verify
from server.enricher.industry import classify
from server.enricher.output import write_xlsx


@pytest.mark.parametrize(
    "name, activity, industry, priority",
    [
        ('АО "ТРАНСНЕФТЬ-СИБИРЬ"', "Услуги трубопроводного транспорта", "Нефть и газ", "A"),
        ('АО "КТК-Р"', "Услуги трубопроводного транспорта", "Нефть и газ", "A"),
        ('ООО "ЛУКОЙЛ-ЗАПАДНАЯ СИБИРЬ"', "Нефть и нефтесырье", "Нефть и газ", "A"),
        ('АО "СМАРТС"', "Строительство, ремонт и обслуживание объектов энергетики, электрических сетей, линий связи",
         "Телеком", "A"),
        ('ООО "ЭН+ ТЕЛЕКОМ"', "Телефонная связь", "Телеком", "A"),
        ('ООО "МОРДОВСКИЙ БЕКОН"', "Животноводство и охотничьи хозяйства", "Сельское хозяйство", "C"),
        ('АО "ЭКОНИВАСИБИРЬ"', "Торговля производственным оборудованием (станки, машины, механизмы ...)",
         "Сельское хозяйство", "C"),
        ('ООО "ОБЪЕДИНЕННЫЕ КОНДИТЕРЫ"', "Хлебобулочные и кондитерские изделия, сахар",
         "Пищевая промышленность", "C"),
        ('ПАО "ИНТЕР РАО"', "Электроэнергия", "Энергетика", "B"),
        ('АО "ШЕРЕМЕТЬЕВО ХЭНДЛИНГ"', "Транспортные услуги прочие", "Транспорт и логистика", "B"),
        ('ООО "ФОРТРЕНТ"', "Аренда строительного оборудования и техники", "Услуги", "C"),
        ('ООО "ГАЗПРОМ МЕЖРЕГИОНГАЗ КАЗАНЬ"', "Газ, газообразное топливо, конденсат газовый", "Нефть и газ", "A"),
        ('АО "ГАЗПРОМБАНК"', "", "Банки и финансы", "A"),
        ('ООО "МАГНИТОГОРСКИЙ ХЛЕБ"', "", "Прочее", "C"),
        ('ООО "РОМАШКА"', "", "Прочее", "C"),
        ('ООО "РОМАШКА"', "неизвестная рубрика", "Прочее", "C"),
        ('ООО "РОМАШКА"', "24.10 Производство чугуна", "Металлургия", "A"),
    ],
)
def test_industry(name, activity, industry, priority):
    assert classify(name, activity) == (industry, priority)


def test_brand_by_domain_but_not_public_news():
    assert classify('ООО "СЕВЕРНЫЙ СЕРВИС"', "Прочие услуги", ["lukoil.com"])[1] == "A"
    assert classify('ООО "СЕВЕРНЫЙ СЕРВИС"', "Прочие услуги", ["lenta.ru"])[1] == "C"


def _company(inn, name, priority, revenue):
    return {"inn": inn, "name": name, "industry_priority": priority, "industry": "x", "revenue_mln": revenue}


def _person(inn, company, local, position=""):
    return {"inn": inn, "company": company, "fio": f"Иванов {local}", "position": position,
            "email": f"{local}@{inn}.ru", "klass": "A", "status": "mx_ok", "source": "sbis", "note": ""}


def test_sheets_sorted_and_totals_from_generators():
    companies = [_company("3", "Си", "C", 900), _company("1", "Эй малая", "A", 10), _company("2", "Эй крупная", "A", 500)]
    contacts = [_person("3", "Си", "cc", "Директор по маркетингу"), _person("1", "Эй малая", "aa"),
                _person("2", "Эй крупная", "bb")]
    rejected = [{"inn": "1", "email": "x@y.ru"}]
    buf = io.BytesIO()
    # Из базы строки приходят генераторами и читаются один раз.
    write_xlsx(buf, (c for c in companies), (c for c in contacts), (r for r in rejected))
    book = load_workbook(buf)

    def sheet(prefix):
        rows = list(next(book[n] for n in book.sheetnames if n.startswith(prefix)).values)
        return [dict(zip(rows[0], row)) for row in rows[1:]]

    assert [r["ИНН"] for r in sheet("Компании")] == ["2", "1", "3"]
    assert [r["Приоритет отрасли"] for r in sheet("ЛПР (топ)")] == ["A", "A", "C"]
    assert [r["ИНН"] for r in sheet("Контакты")] == ["3", "1", "2"]
    assert len(sheet("Отброшено")) == 1
    totals = {r[0]: r[1] for r in book["Итого"].values if r and r[0]}
    assert totals["Компаний в выборке"] == 3
    assert "Приоритет A: 2 компаний (2 готовых контактов)" in totals
    assert totals["Готовых к рассылке (только A)"] == 2


def _reoon_http(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(verify.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(verify.dns.resolver.Resolver, "resolve", lambda *_a: [type("Mx", (), {
        "preference": 10, "exchange": "mx.firma.ru."})()])


def test_reoon_off_ignores_both_caches(monkeypatch):
    _reoon_http(monkeypatch, lambda request: pytest.fail("Reoon вызван при выключенной галочке"))
    address = f"boss@{uuid.uuid4().hex[:10]}.ru"
    db.reoon_put(address, "verified", "проверено через Reoon")
    db.cache_set("email", address, {"status": "verified", "note": "проверено через Reoon"})
    got = asyncio.run(verify.verify_addresses([address], inn="1", use_smtp=False))
    assert got[address][0] == "mx_ok" and "Reoon" not in got[address][1]


def test_empty_key_sends_nothing(monkeypatch):
    _reoon_http(monkeypatch, lambda request: pytest.fail("запрос без ключа"))
    budget = verify.ReoonBudget(key="")
    address = f"boss@{uuid.uuid4().hex[:10]}.ru"

    async def run():
        await budget.check_key()
        return await verify.verify_addresses([address], use_smtp=False, reoon=budget, hunter_for={address})

    assert budget.rejected and asyncio.run(run())[address][0] == "mx_ok"


@pytest.mark.parametrize("code", [401, 402, 403])
def test_rejected_key_stops_after_one_request(monkeypatch, code):
    asked: list[str] = []

    def handler(request):
        asked.append(request.url.path)
        return httpx.Response(code, json={"status": "error", "reason": "Invalid API key."})

    _reoon_http(monkeypatch, handler)
    budget = verify.ReoonBudget(key="bad")
    domain = f"{uuid.uuid4().hex[:10]}.ru"

    async def run():
        # Проверку остатка пропускаем: отказ приходит уже на первом ящике, компаний сразу много.
        return await asyncio.gather(*[
            verify.verify_addresses([f"u{i}@{domain}"], use_smtp=False, reoon=budget, hunter_for={f"u{i}@{domain}"})
            for i in range(8)
        ])

    statuses = [v[0] for got in asyncio.run(run()) for v in got.values()]
    assert len(asked) == 1 and budget.rejected and statuses == ["mx_ok"] * 8


def test_bad_key_is_seen_before_start(monkeypatch):
    asked: list[str] = []

    def handler(request):
        asked.append(request.url.path)
        return httpx.Response(401, json={"status": "error", "reason": "Invalid API key."})

    _reoon_http(monkeypatch, handler)
    budget = verify.ReoonBudget(key="bad")
    asyncio.run(budget.check_key())
    assert budget.rejected and not budget.take() and len(asked) == 1


@pytest.mark.parametrize("reoon_on", [False, True])
def test_whole_job_runs_and_writes_one_reoon_line(monkeypatch, reoon_on):
    """Весь рабочий цикл: без ключа — ни одного запроса и ровно одна строка (если галочка стоит)."""
    _reoon_http(monkeypatch, lambda request: pytest.fail("запрос в Reoon без ключа"))
    monkeypatch.setattr(jobs, "ReoonBudget", lambda: verify.ReoonBudget(key=""))
    record = jobs.Record(
        key="1", name='ООО "ФИРМА"', director="Петров Иван Иванович",
        emails_raw=f"ivan.petrov@{uuid.uuid4().hex[:10]}.ru", activity="Растениеводство",
    )
    options = jobs.Options(smtp=True, site_people=False, use_file_site=False, reoon_sbis=reoon_on)

    async def run():
        started = jobs.start_job([record], options=options)
        await asyncio.gather(*list(jobs._tasks))
        return db.get_enrich_job(started["job_id"])

    job = asyncio.run(run())
    assert job["status"] == "done"
    assert not [line for line in job["logs"] if line.startswith("ERROR")]
    assert [line for line in job["logs"] if "Reoon" in line] == (
        [f"WARNING · {verify.REOON_KEY_REJECTED}"] if reoon_on else []
    )
    company = next(db.iter_enrich_rows(job["id"], "company"))
    assert (company["industry"], company["industry_priority"]) == ("Сельское хозяйство", "C")


def test_smtp_checkbox_alone_does_not_pass_reoon(monkeypatch):
    seen: dict = {}

    async def fake(addresses, **kwargs):
        seen.update(kwargs)
        return {a: ("mx_ok", "") for a in addresses}

    monkeypatch.setattr(jobs, "verify_addresses", fake)
    record = jobs.Record(key="1", name='ООО "Ф"', emails_raw="ivan.petrov@firma-test.ru")
    options = jobs.Options(smtp=True, site_people=False, use_file_site=False, reoon_sbis=False)
    asyncio.run(jobs.process_record(
        record, options, log=jobs.logger, stage=lambda _n: None, reoon=verify.ReoonBudget(key="k")
    ))
    assert seen["reoon"] is None and seen["use_smtp"] is False
