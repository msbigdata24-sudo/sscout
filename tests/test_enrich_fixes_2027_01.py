"""Правки обогащения 2027-01-01: роли в локале, топонимы, источник, примечание сети."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.enricher.emails import Email, classify_emails  # noqa: E402
from server.enricher.names import name_from_local  # noqa: E402
from server.enricher.output import lpr_score, normalize_name_source  # noqa: E402
from server.enricher.person_local import detect_branch_locals, is_toponym, local_has_role_word  # noqa: E402


def test_role_local_not_fio():
    assert local_has_role_word("managar_okno4")
    assert local_has_role_word("manager_okno1")
    assert name_from_local("managar_okno4") == ""
    assert name_from_local("manager_okno1") == ""


def test_toponym_whitelist_only():
    assert is_toponym("lipetsk")
    assert is_toponym("samara")
    assert not is_toponym("baeva")
    assert not is_toponym("tender")
    assert not is_toponym("smart")
    assert not is_toponym("offce")


def test_branch_network_marks_only_toponyms():
    rows = [
        Email("baeva@smarts.ru", "A", ""),
        Email("tender@smarts.ru", "A", ""),
        Email("lipetsk@co.ru", "A", ""),
        Email("penza@co.ru", "A", ""),
        Email("kursk@co.ru", "A", ""),
        Email("volgograd@co.ru", "A", ""),
        Email("orel@co.ru", "A", ""),
        Email("tambov@co.ru", "A", ""),
        Email("balashov@co.ru", "A", ""),
    ]
    detect_branch_locals(rows)
    by_addr = {r.address: r for r in rows}
    assert "филиал/склад" not in (by_addr["baeva@smarts.ru"].note or "")
    assert "филиал/склад" not in (by_addr["tender@smarts.ru"].note or "")
    assert "филиал/склад" in (by_addr["lipetsk@co.ru"].note or "")


def test_normalize_name_source_fixes_guessed_label_from_site_note():
    row = {
        "source": "guessed",
        "klass": "guessed",
        "note": "email по шаблону (имя с сайта)",
    }
    normalize_name_source(row)
    assert row["source"] == "site"


def test_guessed_row_keeps_name_source_not_literal_guessed():
    site_row = {
        "status": "verified",
        "source": "site",
        "klass": "guessed",
        "position": "Коммерческий директор",
        "fio_from_email": "нет",
    }
    assert lpr_score(site_row) == 80


def test_lpr_score_sbis_fio_from_email():
    row = {
        "status": "mx_ok",
        "source": "sbis",
        "fio_from_email": "да",
        "klass": "A",
    }
    assert lpr_score(row) == 43


def test_classify_keeps_sbis_source_semantics():
    raw = "krivonosov_av@regard.lipetsk.ru"
    em = classify_emails(raw, site_domains=["regard.lipetsk.ru"], company_name="РЭДКОМ")
    assert em[0].klass == "A"
    fio = name_from_local(em[0].local)
    assert fio
    row = {"status": "mx_ok", "source": "sbis", "fio_from_email": "да", "klass": "A"}
    assert lpr_score(row) == 43