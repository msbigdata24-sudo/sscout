"""Тесты на настоящих строках выгрузки СБИС 1997-1-50.xlsx.

Файл в репозиторий не кладём: там личные адреса людей, а репозиторий открытый.
Тесты ищут его рядом с проектом или по пути из SBIS_FIXTURE. Без файла — пропуск.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.enricher.emails import classify_emails  # noqa: E402
from server.enricher.names import local_matches_person  # noqa: E402
from server.enricher.sbis import company_sites, parse_file, site_hosts  # noqa: E402

_CANDIDATES = (
    Path(os.getenv("SBIS_FIXTURE", "")),
    ROOT / "1997-1-50.xlsx",
    ROOT.parent.parent / "Приложения" / "Венеция-юбилеи-2027" / "1997-1-50.xlsx",
)
FIXTURE = next((p for p in _CANDIDATES if p.is_file()), None)

pytestmark = pytest.mark.skipif(FIXTURE is None, reason="нет файла 1997-1-50.xlsx")


@pytest.fixture(scope="module")
def records():
    found, _ = parse_file(FIXTURE.read_bytes(), FIXTURE.name, limit=1000)
    return {r.inn: r for r in found}


def enrich(record):
    sites = company_sites(record.sites_raw, name=record.name, emails_raw=record.emails_raw)
    emails = classify_emails(record.emails_raw, site_domains=sites, company_name=record.name)
    return sites, {e.address: e for e in emails}


def by_local(emails: dict, local: str):
    return next(e for e in emails.values() if e.local == local)


def test_all_companies_read(records):
    assert len(records) == 50


def test_1_ktk_related_mail_domain(records):
    record = records["2310040800"]
    sites, emails = enrich(record)
    assert sites == ["cpc.ru"]
    pipe = [e for e in emails.values() if e.domain == "cpcpipe.ru"]
    named = [e for e in pipe if "reception" not in e.local and "procurement" not in e.local]
    assert len(named) > 90 and all(e.klass == "A" for e in named)
    assert by_local(emails, "moscow.reception").klass == "B"
    namesakes = [e for e in named if e.local.endswith(".gorban")]
    assert namesakes and not any(local_matches_person(e.local, record.director) for e in namesakes)


def test_2_transneft_sibir(records):
    record = records["7201000726"]
    sites, emails = enrich(record)
    assert "company.aspx" not in site_hosts(record.sites_raw)
    assert sites[0] in {"siberia.transneft.ru", "sibnefteprovod.ru"}
    assert by_local(emails, "goduninyp").klass == "A"
    assert emails["info@sibnefteprovod.ru"].klass == "B"
    assert classify_emails("artemnikov@yandex.ru")[0].klass == "C"
    assert not any(e.klass == "A" and "tarnsneft" in e.domain for e in emails.values())


def test_3_management_company(records):
    record = records["1631002298"]
    assert record.director == ""
    assert record.notes == ["УК: Шешмаойл"]


def test_4_no_patronymic(records):
    assert records["7702190316"].director == "Булут Эркан"


def test_5_interpartner(records):
    _, emails = enrich(records["1835035118"])
    assert emails["000000000000@mail.ru"].klass == "D"
    assert not any(a.startswith("www.") for a in emails)
    assert emails["inpr@udm.net.ru"].klass == "A"


def test_6_lukoil_zs_foreign_sites(records):
    sites, emails = enrich(records["8608048498"])
    assert sites == ["lukoil-zs.ru"]
    assert emails["lzs.tender@lukoil.com"].klass == "B"
    lukoil = [e for e in emails.values() if e.domain == "lukoil.com" and e.local != "lzs.tender"]
    assert lukoil and all(e.klass == "A" for e in lukoil)
    assert all(e.klass == "C" for e in emails.values() if e.domain in {"mail.ru", "yandex.ru", "ya.ru"})
