"""ZenRows для неоткрывшихся сайтов, дубли подбора, отбор по статусу и уровни в логе."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.db import db  # noqa: E402
from server.enricher import api, egrul, jobs, sbis, website  # noqa: E402
from server.enricher.names import guess_locals, is_person_name  # noqa: E402
from server.enricher.sbis import Record  # noqa: E402

PAGE = "<html><body><p>Коммерческий директор Петров Иван Сергеевич</p>" + "<p>текст о компании</p>" * 30 + "</body></html>"


def _dead_site(monkeypatch, answer: str) -> list[tuple[str, bool]]:
    async def silent(_client, url):
        return 0, "", url

    asked: list[tuple[str, bool]] = []

    async def zenrows(_client, url, *, js_render=False):
        asked.append((url, js_render))
        return (answer, 200) if answer else ("", 422)

    monkeypatch.setattr(website, "_direct", silent)
    monkeypatch.setattr(website, "_via_zenrows", zenrows)
    monkeypatch.setattr(website, "ZENROWS_API_KEY", "test-key")
    return asked


def _domain() -> str:
    return f"firma-{uuid.uuid4().hex[:8]}.ru"


def test_dead_site_costs_nothing_without_the_checkbox(monkeypatch):
    asked = _dead_site(monkeypatch, PAGE)
    result = asyncio.run(website.find_people(_domain()))
    assert asked == [] and result.note == "сайт не открылся"


def test_dead_site_opens_through_zenrows_without_js(monkeypatch):
    asked = _dead_site(monkeypatch, PAGE)
    result = asyncio.run(website.find_people(_domain(), proxy_dead=True))
    assert len(asked) == 3 and asked[0][0].endswith("/") and not any(js for _url, js in asked)
    assert result.note == "сайт открыт через ZenRows"
    assert [p.fio for p in result.people] == ["Петров Иван Сергеевич"]


def test_zenrows_stops_after_the_first_refusal(monkeypatch):
    asked = _dead_site(monkeypatch, "")
    result = asyncio.run(website.find_people(_domain(), proxy_dead=True))
    assert len(asked) == 1 and result.note == "сайт не открылся, ZenRows тоже не помог"


def test_zenrows_without_credits_says_so(monkeypatch):
    _dead_site(monkeypatch, "")

    async def no_credits(_client, _url, *, js_render=False):
        return "", 402

    monkeypatch.setattr(website, "_via_zenrows", no_credits)
    result = asyncio.run(website.find_people(_domain(), proxy_dead=True))
    assert result.note == "сайт не открылся: на ZenRows кончились кредиты"
    assert jobs._level(result.note) == "WARNING"


def test_guess_skips_address_that_is_already_in_the_file():
    domain = _domain()
    director = "Горбань Николай Николаевич"
    taken = f"{guess_locals(director, [])[0]}@{domain}"
    record = Record(key="1", name="Компания", director=director, emails_raw=f"info@{domain}, {taken}")
    options = jobs.Options(smtp=False, site_people=False, use_file_site=False)

    async def run():
        async def no_check(addresses, **_kwargs):
            return {a: ("mx_ok", "") for a in addresses}

        jobs.verify_addresses, real = no_check, jobs.verify_addresses
        try:
            return await jobs.process_record(record, options, smtp_ok=False, log=jobs.logger, stage=lambda _n: None)
        finally:
            jobs.verify_addresses = real

    _company, contacts, _rejected = asyncio.run(run())
    addresses = [c["email"] for c in contacts]
    assert addresses.count(taken) == 1
    assert [c["source"] for c in contacts if c["email"] == taken] == ["sbis"]


def test_status_filter_looks_through_all_rows_not_first_200():
    job_id = uuid.uuid4().hex[:12]
    db.create_enrich_job(job_id, inns=["1"], warnings=[], input_data={})
    rows = [{"email": f"a{i}@firma.ru", "klass": "A", "status": "mx_ok"} for i in range(250)]
    rows.append({"email": "bad@firma.ru", "klass": "A", "status": "invalid"})
    db.add_enrich_row(job_id, 0, {"name": "Компания"}, rows, [])
    assert len(api.enrich_status(job_id, only="")["contacts"]) == 200
    assert [c["email"] for c in api.enrich_status(job_id, only="invalid")["contacts"]] == ["bad@firma.ru"]


def test_own_result_file_is_refused():
    rows = [
        ["ИНН", "Компания", "ФИО", "Должность", "Email", "Класс", "Статус", "Телефон", "Источник", "Примечание"],
        ["7453011758", "Компания", "", "", "info@firma.ru", "B", "", "", "sbis", ""],
    ]
    records, errors = sbis.records_from_rows(rows, limit=10)
    assert records == [] and errors == [sbis.OWN_FILE_ERROR]


def test_only_a_person_is_taken_as_director():
    assert is_person_name("Иванов Александр Петрович")
    assert is_person_name("Булут Эркан")
    assert not is_person_name('ПУБЛИЧНОЕ АКЦИОНЕРНОЕ ОБЩЕСТВО "ДАЛЬНЕВОСТОЧНОЕ МОРСКОЕ ПАРОХОДСТВО"')
    assert not is_person_name("Рудова Ольга Ивановна, ДИРЕКТОР: Копылов Алексей Геннадьевич")
    assert not is_person_name("")


def test_card_site_comes_only_from_the_site_block():
    footer = '<a href="https://reestr.digital.gov.ru/reestr/1">реестр</a><a href="https://partner.ru">партнёр</a>'
    assert egrul._site_from_rusprofile_html(footer) == ""
    assert egrul._site_from_rusprofile_html("<p>Сайт</p><p>firma.ru</p>" + footer) == "firma.ru"


def test_parked_domain_is_not_the_company_site(monkeypatch):
    async def parked(_client, url):
        return 200, "<html><body>" + "<p>домен продаётся</p>" * 40 + "</body></html>", "https://www.reg.ru/shop"

    monkeypatch.setattr(website, "_direct", parked)
    result = asyncio.run(website.find_people(_domain()))
    assert result.note == "сайт ведёт на чужой адрес" and result.pages_ok == 0


def test_jsonld_person_is_read():
    html = (
        '<script type="application/ld+json">'
        '{"@type":"Person","name":"Петров Иван Сергеевич","jobTitle":"Коммерческий директор"}'
        "</script>"
    )
    people = website.extract_people(html)
    assert [(p.fio, p.position) for p in people] == [("Петров Иван Сергеевич", "Коммерческий директор")]


def test_challenge_page_counts_as_blocked():
    assert website._looks_blocked(200, '<script src="https://servicepipe.tech/x.js"></script>')
    assert website._looks_blocked(200, "<title>Доступ ограничен</title>")


def test_reoon_catch_all_is_not_verified():
    from server.enricher.verify import NOTE_CATCH_ALL, reoon_verdict

    assert reoon_verdict({"status": "catch_all", "is_catch_all": True}) == ("risky", NOTE_CATCH_ALL)
    assert reoon_verdict({"status": "safe", "is_deliverable": True, "is_catch_all": False})[0] == "verified"
    assert reoon_verdict({"status": "invalid"})[0] == "invalid"


def test_top_lpr_keeps_five_and_skips_general():
    from server.enricher.output import top_lpr

    rows = [{"inn": "1", "klass": "B", "position": "", "source": "sbis", "email": "info@firma.ru", "status": ""}]
    rows += [
        {"inn": "1", "klass": "A", "position": "", "source": "sbis", "email": f"a{i}@firma.ru", "status": "mx_ok"}
        for i in range(6)
    ]
    rows += [
        {"inn": "1", "klass": "guessed", "position": "Руководитель", "source": "guessed",
         "email": "dir@firma.ru", "status": "mx_ok"},
    ]
    top = top_lpr(rows)
    assert len(top) == 1 and top[0]["email"] == "dir@firma.ru" and top[0]["score"] == 20


def test_top_only_workbook_has_one_sheet():
    import io

    from openpyxl import load_workbook

    from server.enricher.output import write_xlsx

    buf = io.BytesIO()
    write_xlsx(buf, [], [{"inn": "1", "klass": "guessed", "position": "Руководитель", "source": "guessed",
                          "email": "dir@firma.ru", "status": "mx_ok"}], [], top_only=True)
    assert load_workbook(buf).sheetnames == ["ЛПР (топ)"]


def test_log_levels():
    assert jobs._level("ошибка: boom") == "ERROR"
    assert jobs._level("сайт не открылся") == "WARNING"
    assert jobs._level("сайт открыт через ZenRows") == "INFO"
    assert jobs._level("") == "INFO"
