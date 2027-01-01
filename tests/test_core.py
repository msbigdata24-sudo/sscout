"""Проверки без сети и без настоящих данных."""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path

from bs4 import BeautifulSoup
from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.enricher import jobs, verify  # noqa: E402
from server.enricher.egrul import _checko_name, _norm_site, company_from_egrul_row  # noqa: E402
from server.enricher.emails import classify_emails, clean_email  # noqa: E402
from server.enricher.inn import inn_checksum_ok, normalize_inn, parse_inn_list  # noqa: E402
from server.enricher.names import guess_locals, local_matches_person  # noqa: E402
from server.enricher.output import write_csv, write_xlsx  # noqa: E402
from server.enricher.sbis import Record, clean_phones, format_money, main_phone, parse_file, preview_file  # noqa: E402
from server.enricher.website import extract_people  # noqa: E402


def test_inn():
    assert inn_checksum_ok("7707083893")
    assert not inn_checksum_ok("7707083894")
    assert normalize_inn("7707083893") == "7707083893"
    inns, errors = parse_inn_list("inn\n7707083893\n7731333343\n123", limit=50)
    assert inns == ["7707083893", "7731333343"] and errors


def test_open_cards_helpers():
    assert _norm_site("mailto:dir@firma.ru") == ""
    assert _norm_site("company.aspx") == ""
    soup = BeautifulSoup("<html></html>", "html.parser")
    title = 'АО "СТРОЙ" - Ярославль - ИНН 7704173080 - Гендиректор Петров П. П.'
    assert _checko_name(title, "7704173080", soup) == 'АО "СТРОЙ"'
    card = company_from_egrul_row("7731333343", {"c": "ООО ТЕСТ", "g": "ГЕНЕРАЛЬНЫЙ ДИРЕКТОР: Петрова Яна Сергеевна"})
    assert card.ceo_name == "Петрова Яна Сергеевна"


def test_clean_email():
    assert clean_email(" www.Box@Firma.RU. ") == "box@firma.ru"
    assert clean_email('"e-mail.box@firma.ru"') == "box@firma.ru"
    assert classify_emails("ivan@фирма.ru")[0].klass == "D"
    assert classify_emails("aa@aa.aa")[0].klass == "D"
    assert classify_emails("ivan.petrov@firma.tol")[0].klass == "D"


def test_phones_and_money():
    phones = clean_phones("+7 (095) 232-30-21, +7 (811) 111-11-11, +7 (920) 262-29-57, 8 (495) 123-45-67")
    assert [n for n, _ in phones] == ["+7 (920) 262-29-57", "+7 (495) 123-45-67"]
    assert main_phone(phones) == "+7 (495) 123-45-67"
    assert format_money(921_037_400_000) == "921,0 млрд ₽"
    assert format_money(15_500_000) == "15,5 млн ₽"


def test_guess_and_match():
    fio = "Яскин Сергей Александрович"
    assert guess_locals(fio) == ["sergey.yaskin", "s.yaskin"]
    # У компании свой шаблон — он идёт первым. Имя.фамилия и буква.фамилия остаются следом.
    assert guess_locals(fio, ["lastfm"], limit=4) == ["yaskinsa", "sergey.yaskin", "s.yaskin", "yaskin"]
    assert local_matches_person("yaskinsa", fio)
    assert local_matches_person("s.yaskin", fio)
    assert not local_matches_person("elena.yaskina", fio)


def test_people_from_site():
    html = "<div><p>Коммерческий директор: Иванов Иван Иванович</p><a href='mailto:i.ivanov@firma.ru'>письмо</a></div>"
    people = extract_people(html)
    assert [(p.fio, p.email) for p in people] == [("Иванов Иван Иванович", "i.ivanov@firma.ru")]


def test_site_position_is_not_cut():
    def positions(title: str) -> list[str]:
        return [p.position for p in extract_people(f"<div><p>{title}: Иванов Иван Иванович</p></div>")]

    assert positions("Заместитель директора по продажам") == ["Заместитель директора по продажам"]
    assert positions("Исполняющий обязанности генерального директора") == [
        "Исполняющий обязанности генерального директора"
    ]
    assert positions("Директор по закупкам") == ["Директор по закупкам"]
    assert positions("Помощник генерального директора") == []
    assert positions("Приёмная генерального директора") == []


def _sbis_file() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(["Название", "ИНН", "Фамилия руководителя", "Имя руководителя", "Отчество руководителя",
               "Телефоны", "email", "Выручка", "Сайт"])
    ws.append(['ООО "Ромашка"', 7707083893, "Петров", "Пётр", None, "+7 (495) 123-45-67",
               "info@romashka.ru, anna.sidorova@romashka.ru, petr@mail.ru", 80_000_000, "romashka.ru"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_file_columns():
    info = preview_file(_sbis_file(), "a.xlsx")
    assert info["mapping"]["site"] == "Сайт" and info["mapping"]["director_last"] == "Фамилия руководителя"
    records, _ = parse_file(_sbis_file(), "a.xlsx", limit=10)
    assert records[0].director == "Петров Пётр"
    records, _ = parse_file(_sbis_file(), "a.xlsx", limit=10, overrides={"site": ""})
    assert records[0].sites_raw == ""


def test_classify_reply():
    assert verify.classify_reply(250, "ok") == "verified"
    assert verify.classify_reply(550, "5.1.1 user unknown") == "invalid"
    assert verify.classify_reply(550, "5.7.1 blocked by spam policy") == "risky"
    assert verify.classify_reply(451, "try later") == "risky"


def test_pipeline_without_network(monkeypatch, tmp_path):
    async def fake_verify(addresses, **_kwargs):
        return {a: ("verified" if a == "p.petrov@romashka.ru" else "risky", "") for a in addresses}

    monkeypatch.setattr(jobs, "verify_addresses", fake_verify)
    record = parse_file(_sbis_file(), "a.xlsx", limit=10)[0][0]

    class Log:
        def info(self, *args):
            pass

    stages: list[str] = []
    company, contacts, rejected = asyncio.run(
        jobs.process_record(record, jobs.Options(site_people=False), smtp_ok=False, log=Log(), stage=stages.append)
    )
    assert stages == ["file", "mail", "site", "check"]
    assert company["general_email"] == "info@romashka.ru" and company["personal_count"] == 1
    # Оба варианта остаются, даже если один уже подтвердился.
    guessed = sorted(c["email"] for c in contacts if c["klass"] == "guessed")
    assert guessed == ["p.petrov@romashka.ru", "petr.petrov@romashka.ru"]
    assert [r["email"] for r in rejected] == ["petr@mail.ru"]
    buf = io.BytesIO()
    write_xlsx(buf, [company], contacts, rejected)
    book = load_workbook(buf)
    assert book.sheetnames == [
        "Итого",
        "ЛПР (топ) 3",
        "Контакты 3",
        "Общие 1",
        "Компании 1",
        "Отброшено 1",
    ]
    totals = {book["Итого"].cell(r, 1).value: book["Итого"].cell(r, 2).value for r in range(2, 20) if book["Итого"].cell(r, 1).value}
    assert totals["Компаний в выборке"] == 1
    assert totals["Адресов всего обработано"] == 5
    contacts_emails = [row[4].value for row in book["Контакты 3"].iter_rows(min_row=2)]
    general_emails = [row[4].value for row in book["Общие 1"].iter_rows(min_row=2)]
    assert "info@romashka.ru" not in contacts_emails
    assert "info@romashka.ru" in general_emails
    write_csv(tmp_path / "a.csv", contacts)
    assert (tmp_path / "a.csv").read_bytes().startswith("\ufeffИНН;".encode("utf-8"))


def test_revenue_filter():
    records = [Record(key="1", revenue=10_000_000), Record(key="2", revenue=None), Record(key="3", revenue=90_000_000)]
    kept, skipped = jobs.filter_by_revenue(records, 50)
    assert [r.key for r in kept] == ["2", "3"] and skipped == 1
