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


def test_empty_phones_in_sbis_show_mark_not_blank():
    record = Record(key="1", name='ООО "АКС"', inn="1106010917", director="Иванов", emails_raw="boss@firma.ru")
    options = jobs.Options(smtp=False, site_people=False, guess=False)

    async def run():
        async def no_check(addresses, **_kwargs):
            return {a: ("mx_ok", "") for a in addresses}

        jobs.verify_addresses, real = no_check, jobs.verify_addresses
        try:
            return await jobs.process_record(record, options, smtp_ok=False, log=jobs.logger, stage=lambda _n: None)
        finally:
            jobs.verify_addresses = real

    company, contacts, _rejected = asyncio.run(run())
    assert company["phone"] == ""
    assert contacts and all(c["phone"] == "" for c in contacts)


def test_guessed_email_from_site_person_has_source_site_not_guessed(monkeypatch):
    """КУРАТОР: с сайта Лелетко, директор Жигарёва только из СБИС."""
    from server.enricher.website import SitePerson, SiteResult

    domain = "elnm.ru"
    director = "Жигарёва Елена Анатольевна"
    record = Record(
        key="5034008092",
        name='ООО "КУРАТОР"',
        inn="5034008092",
        director=director,
        sites_raw=domain,
        emails_raw=f"info@{domain}, medcentr-kurator@yandex.ru",
    )
    options = jobs.Options(smtp=False, site_people=True, use_file_site=True, guess=True)

    async def site_people(_domain, _timeout, proxy_dead=False):
        return SiteResult(
            people=[
                SitePerson(fio="Лелетко Светлана Александровна", position="Коммерческий директор", email=""),
            ],
            pages_ok=1,
        )

    monkeypatch.setattr(jobs, "find_people", site_people)

    async def run():
        async def no_check(addresses, **_kwargs):
            return {a: ("mx_ok", "") for a in addresses}

        jobs.verify_addresses, real = no_check, jobs.verify_addresses
        try:
            return await jobs.process_record(record, options, smtp_ok=False, log=jobs.logger, stage=lambda _n: None)
        finally:
            jobs.verify_addresses = real

    _company, contacts, _rejected = asyncio.run(run())
    leletko = [c for c in contacts if "Лелетко" in c.get("fio", "")]
    zhi = [c for c in contacts if c.get("fio", "").startswith("Жигарёва")]
    assert leletko, "ожидали подобранные адреса Лелетко"
    assert all(c["source"] == "site" for c in leletko)
    assert all("имя с сайта" in c.get("note", "") for c in leletko)
    assert zhi, "ожидали подобранные адреса директора"
    assert all(c["source"] == "sbis" for c in zhi)
    assert all("имя из СБИС" in c.get("note", "") for c in zhi)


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


def test_status_preview_while_running_uses_tail_not_whole_job():
    job_id = uuid.uuid4().hex[:12]
    db.create_enrich_job(job_id, inns=[str(i) for i in range(60)], warnings=[], input_data={})
    db.update_enrich_job(job_id, status="running", done=60)
    for i in range(60):
        db.add_enrich_row(
            job_id, i, {"name": f"C{i}"},
            [{"inn": str(i), "email": f"u{i}@firma.ru", "klass": "A", "source": "sbis", "status": "mx_ok"}],
            [],
        )
    body = api.enrich_status(job_id, only="")
    assert len(body["companies"]) == 40
    assert body["companies"][0]["name"] == "C20"
    assert body["companies"][-1]["name"] == "C59"


def test_status_filter_looks_through_all_rows_not_first_200():
    job_id = uuid.uuid4().hex[:12]
    db.create_enrich_job(job_id, inns=["1"], warnings=[], input_data={})
    rows = [
        {
            "inn": "1",
            "email": f"ivan.petrov{i}@firma.ru",
            "klass": "A",
            "source": "sbis",
            "status": "mx_ok",
            "fio": f"Сотрудник{i} Иван Петрович",
        }
        for i in range(250)
    ]
    rows.append({"inn": "1", "email": "bad@firma.ru", "klass": "A", "source": "sbis", "status": "invalid"})
    db.add_enrich_row(job_id, 0, {"name": "Компания"}, rows, [])
    assert len(api.enrich_status(job_id, only="")["contacts"]) == 10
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


def test_score_puts_verified_guess_above_catch_all_and_keeps_sbis():
    from server.enricher.output import CATCH_ALL_COMPANY, catch_all_company_note, lpr_score, screen_top, top_lpr
    from server.enricher.verify import NOTE_CATCH_ALL

    gorban = {
        "inn": "2310040800", "company": "КТК-Р", "klass": "guessed", "source": "sbis",
        "position": "Руководитель", "fio": "Горбань", "email": "nikolay.gorban@cpcpipe.ru",
        "status": "verified", "note": "email по шаблону (имя из СБИС); проверено через Reoon",
    }
    yaskin = {
        "inn": "8608048498", "company": "Лукойл-ЗС", "klass": "guessed", "source": "sbis",
        "position": "Руководитель", "fio": "Яскин", "email": "sergey.yaskin@lukoil.com",
        "status": "risky", "note": f"email по шаблону (имя из СБИС); {NOTE_CATCH_ALL}",
    }
    sbis_person = {
        "inn": "8608048498", "company": "Лукойл-ЗС", "klass": "A", "source": "sbis",
        "position": "", "fio": "Из выгрузки", "email": "person@lukoil.com", "status": "mx_ok", "note": "",
    }
    sales = {
        "inn": "1624004583", "company": "Казанский жировой", "klass": "A", "source": "site",
        "position": "Директор по продажам", "fio": "Фахрутдинов", "email": "sales@kazan.ru",
        "status": "mx_ok", "note": "",
    }
    general = {"inn": "1", "klass": "B", "source": "sbis", "position": "", "email": "info@firma.ru", "status": ""}
    assert lpr_score(gorban) == 70
    assert lpr_score(yaskin) == 35
    assert lpr_score(sbis_person) == 45
    assert lpr_score(sales) == 65
    top = top_lpr([general, yaskin, gorban, sbis_person, sales], per_company=100)
    assert general["email"] not in [row["email"] for row in top]
    order = [row["email"] for row in top]
    assert order.index(gorban["email"]) < order.index(sales["email"]) < order.index(sbis_person["email"]) < order.index(yaskin["email"])
    assert catch_all_company_note([yaskin]) == CATCH_ALL_COMPANY
    assert catch_all_company_note([gorban]) == ""
    pool = [sbis_person, yaskin] + [
        {
            "inn": "8608048498", "klass": "A", "source": "sbis", "fio": f"Сотрудник {i}",
            "email": f"ivan.petrov{i}@lukoil.com", "status": "mx_ok",
        }
        for i in range(4)
    ]
    shown = screen_top(pool, per_company=3)
    assert len(shown) == 3
    wide = screen_top(pool + [
        {
            "inn": "8608048498", "klass": "A", "source": "sbis", "fio": f"Человек {i}",
            "email": f"petr.ivanov{i}@lukoil.com", "status": "mx_ok",
        }
        for i in range(12)
    ])
    assert len(wide) == 10
    assert all(row["score"] == 45 for row in shown if row["email"] == sbis_person["email"])
    assert yaskin["email"] not in [row["email"] for row in shown]


def test_reoon_cache_roundtrip_and_pick_limit():
    from server.db import db
    from server.enricher.jobs import reoon_pick

    db.reoon_put("dir@firma.ru", "verified", "проверено через Reoon")
    hit = db.reoon_get("dir@firma.ru", 30)
    assert hit == {"status": "verified", "note": "проверено через Reoon"}
    contacts = {
        "dir@firma.ru": {"email": "dir@firma.ru", "klass": "guessed", "source": "sbis",
                         "position": "Руководитель", "note": "email по шаблону (имя из СБИС)", "status": ""},
        "d2@firma.ru": {"email": "d2@firma.ru", "klass": "guessed", "source": "sbis",
                        "position": "Руководитель", "note": "email по шаблону (имя из СБИС)", "status": ""},
        "sales@firma.ru": {"email": "sales@firma.ru", "klass": "guessed", "source": "site",
                           "position": "Директор по продажам", "note": "email по шаблону (имя с сайта)", "status": ""},
        "a@firma.ru": {"email": "a@firma.ru", "klass": "A", "source": "sbis", "position": "", "note": "", "status": "mx_ok"},
        "boss@mail.ru": {"email": "boss@mail.ru", "klass": "guessed", "source": "sbis",
                         "position": "Руководитель", "note": "email по шаблону (имя из СБИС)", "status": ""},
    }
    picked = reoon_pick(contacts, 2, include_sbis=False, catch_all_company=False)
    assert picked == {"dir@firma.ru", "d2@firma.ru"}
    assert "a@firma.ru" not in reoon_pick(contacts, 2, include_sbis=False, catch_all_company=False)
    assert "sales@firma.ru" not in reoon_pick(contacts, 2, include_sbis=False, catch_all_company=False)
    assert "boss@mail.ru" not in reoon_pick(contacts, 2, include_sbis=True, catch_all_company=False)
    assert "a@firma.ru" not in reoon_pick(contacts, 2, include_sbis=True, catch_all_company=False)


def test_arkhbum_fallback_comes_from_mail_not_public():
    from pathlib import Path

    from server.enricher.emails import classify_emails
    from server.enricher.jobs import mail_fallback_hosts
    from server.enricher.sbis import parse_file

    path = Path(__file__).resolve().parents[2] / "Приложения" / "Венеция-юбилеи-2027" / "1997-1-50.xlsx"
    if not path.is_file():
        return
    records, _errors = parse_file(path.read_bytes(), path.name, limit=50)
    record = next(item for item in records if item.inn == "2903003430")
    emails = classify_emails(record.emails_raw, site_domains=["db.appm.ru"], company_name=record.name)
    hosts = mail_fallback_hosts(emails, ["db.appm.ru"], record.name)
    assert "arkhbum.ru" in hosts
    assert "db.appm.ru" not in hosts
    assert all(not host.endswith(("mail.ru", "yandex.ru", "gmail.com")) for host in hosts)

    pavlovsk = next(item for item in records if item.inn == "3620005854")
    pav_emails = classify_emails(pavlovsk.emails_raw, site_domains=["aprotec.ru"], company_name=pavlovsk.name)
    pav_hosts = mail_fallback_hosts(pav_emails, ["aprotec.ru"], pavlovsk.name)
    assert "vrn.ru" not in pav_hosts
    assert "kalibr.vrn.ru" not in pav_hosts

    ust = next(item for item in records if item.inn == "4707013516")
    ust_emails = classify_emails(ust.emails_raw, site_domains=["disclosure.ru"], company_name=ust.name)
    ust_hosts = mail_fallback_hosts(ust_emails, ["disclosure.ru"], ust.name)
    assert "ustlugaoil.ru" in ust_hosts

    simple = next(item for item in records if item.inn == "7711078582")
    simple_emails = classify_emails(simple.emails_raw, site_domains=["simple.ru"], company_name=simple.name)
    from server.enricher.emails import company_styles
    from server.enricher.names import guess_locals

    styles = company_styles(simple_emails) + ["first.last", "f.last"]
    guessed = guess_locals(simple.director, styles, limit=4, fill=False)
    assert "kashirin" in guessed
    assert "maksim.kashirin" in guessed
    assert "m.kashirin" in guessed


def test_finish_time_is_moscow_and_goes_into_filename():
    from server.enricher.api import _download_name
    from server.enricher.jobs import moscow_finish

    shown, stamp = moscow_finish("2026-12-30T20:20:00+00:00")
    assert shown == "30.12.2026, 23:20"
    assert stamp == "2026-12-30_2320"
    name = _download_name("16cadfd09557", {"finished_at": "2026-12-30T20:20:00+00:00"}, ".xlsx")
    assert name == "enrich-16cadfd09557-2026-12-30_2320.xlsx"


def test_top_only_workbook_has_one_sheet():
    import io

    from openpyxl import load_workbook

    from server.enricher.output import write_xlsx

    buf = io.BytesIO()
    write_xlsx(buf, [], [{"inn": "1", "klass": "guessed", "position": "Руководитель", "source": "sbis",
                          "fio": "Директоров", "email": "dir@firma.ru", "status": "mx_ok"}], [], top_only=True)
    assert load_workbook(buf).sheetnames == ["ЛПР (топ) 1"]


def test_safe_sheet_name_rules_and_unique_titles():
    from server.enricher.output import _pick_sheet_title, safe_sheet_name

    assert safe_sheet_name("ЛПР (топ)", 273) == "ЛПР (топ) 273"
    assert safe_sheet_name("Общие", 259) == "Общие 259"
    assert len(safe_sheet_name("Компании", 1000)) <= 31
    assert safe_sheet_name(r"a\b:c", 5) == "a_b_c 5"
    long = safe_sheet_name("Очень длинное название листа в экселе", 1234)
    assert len(long) <= 31 and long.endswith("1234")
    used: set[str] = set()
    assert _pick_sheet_title("ЛПР (топ)", 0, used) == "ЛПР (топ) 0"
    assert _pick_sheet_title("ЛПР (топ)", 0, used) == "ЛПР (топ) 0_1"


def test_ready_contacts_skip_guessed_on_catch_all():
    from server.enricher.output import domain_checkability, ready_contacts

    sbis = {"klass": "A", "source": "sbis", "fio": "Иванов", "position": "", "status": "mx_ok", "note": ""}
    guessed = {
        "klass": "guessed", "source": "guessed", "fio": "Петров", "position": "Руководитель",
        "status": "risky", "note": "домен принимает любые адреса, проверить ящик нельзя",
    }
    nameless = {"klass": "A", "source": "sbis", "fio": "", "position": "", "status": "mx_ok", "note": ""}
    assert ready_contacts([sbis, guessed, nameless], catch_all=True) == 2
    assert ready_contacts([sbis, guessed, nameless], catch_all=False) == 1
    assert domain_checkability([guessed]) == "catch-all"
    assert domain_checkability([{"status": "invalid", "note": "у домена нет почтового сервера (MX)"}]) == "нет MX"


def test_log_levels():
    assert jobs._level("ошибка: boom") == "ERROR"
    assert jobs._level("сайт не открылся") == "WARNING"
    assert jobs._level("сайт открыт через ZenRows") == "INFO"
    assert jobs._level("") == "INFO"
