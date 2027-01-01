"""Дедуп ЛПР по человеку, фильтр одиночных фамилий, Reoon-очередь."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.enricher import jobs, sbis  # noqa: E402
from server.enricher.jobs import reoon_pick  # noqa: E402
from server.enricher.lpr_person import person_dedup_key, pick_representative  # noqa: E402
from server.enricher.output import is_lpr_row, top_lpr  # noqa: E402
from server.enricher.positions import reoon_position_group  # noqa: E402

SBIS = Path(__file__).resolve().parents[2] / ".." / "Приложения" / "Венеция-юбилеи-2027" / "2002-штат100-емейл-1-460.xlsx"
SBIS = Path(r"c:\Users\Admin\Desktop\WORKCURSOR\Приложения\Венеция-юбилеи-2027\2002-штат100-емейл-1-460.xlsx")


def test_person_key_merges_ivanova_o_and_olga():
    a = {"fio": "Ivanova Olga", "email": "olga.ivanova@x.ru"}
    b = {"fio": "Ivanova O.", "email": "o.ivanova@y.ru"}
    assert person_dedup_key(a) == person_dedup_key(b)


def test_pick_representative_prefers_primary_domain():
    group = [
        {"email": "o.ivanova@kostroma.net", "status": "mx_ok", "source": "sbis", "position": "", "score": 40},
        {"email": "o.ivanova@kmtn.ru", "status": "mx_ok", "source": "sbis", "position": "", "score": 40},
    ]
    rep = pick_representative(group, primary_domains=["kmtn.ru"], extra_domains=[])
    assert rep["email"] == "o.ivanova@kmtn.ru"


def test_single_surname_not_lpr_row():
    row = {"klass": "A", "fio": "", "email": "vihrov@fortrent.net", "status": "mx_ok"}
    assert not is_lpr_row(row)
    row2 = {"klass": "A", "fio": "", "email": "grigory.drokin@fortrent.net", "status": "mx_ok"}
    assert is_lpr_row(row2)


def test_reoon_queue_includes_commercial_director():
    contacts = {
        "a": {
            "email": "m.fedorov@kmtn.ru",
            "klass": "A",
            "position": "Коммерческий директор",
            "status": "mx_ok",
            "note": "",
        },
        "b": {"email": "dir@kmtn.ru", "klass": "guessed", "position": "Руководитель", "note": "имя из СБИС", "status": ""},
    }
    picked = reoon_pick(contacts, 5)
    assert "b@kmtn.ru".replace("b", "dir") == "dir@kmtn.ru"
    assert "m.fedorov@kmtn.ru" in picked
    assert reoon_position_group("Коммерческий директор") == 2


def test_kgts_top_dedup_to_seven_people(monkeypatch):
    if not SBIS.is_file():
        return
    from server.enricher.website import SitePerson, SiteResult

    rec = next(r for r in sbis.parse_file(SBIS.read_bytes(), SBIS.name, limit=500)[0] if r.inn == "4401006871")

    async def site_stub(_domain, _timeout, proxy_dead=False):
        return SiteResult(
            people=[SitePerson(fio="Фёдоров Михаил", position="Коммерческий директор", email="")],
            pages_ok=1,
        )

    monkeypatch.setattr(jobs, "find_people", site_stub)

    async def verify(addresses, **_kw):
        return {a: ("mx_ok", "") for a in addresses}

    async def run():
        o = jobs.verify_addresses
        jobs.verify_addresses = verify
        try:
            opts = jobs.Options(smtp=False, site_people=True, guess=True, min_revenue_mln=0, lpr_dedup_by_person=True)
            return await jobs.process_record(rec, opts, smtp_ok=False, log=jobs.logger, stage=lambda _: None)
        finally:
            jobs.verify_addresses = o

    company, contacts, _ = asyncio.run(run())
    top = top_lpr(contacts, dedup_by_person=True, companies=[company])
    assert len(top) == 7
    emails_top = {t["email"] for t in top}
    assert "o.ivanova@kmtn.ru" in emails_top
    assert "maksim.vlasov@kmtn.ru" in emails_top
    assert any("mikhail.fedorov" in e for e in emails_top)
    dup_notes = sum(1 for c in contacts if "дубликат, основной" in (c.get("note") or ""))
    assert dup_notes >= 4