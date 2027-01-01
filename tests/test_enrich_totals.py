"""Лист «Итого» в выгрузке обогащения."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.enricher.output import build_enrich_totals, ready_from_top_lpr  # noqa: E402


def test_build_enrich_totals_counts_without_double_counting_top():
    companies = [{"inn": "1", "name": "A", "jubilee_2027": 25}, {"inn": "2", "name": "B", "jubilee_2027": 24}]
    personal = [
        {"inn": "1", "klass": "A", "status": "mx_ok", "fio": "Иванов"},
        {"inn": "1", "klass": "guessed", "status": "verified", "fio": "Петров"},
        {"inn": "2", "klass": "A", "status": "mx_ok", "fio": ""},
    ]
    general = [{"inn": "1", "klass": "B"}]
    rejected = [{"inn": "1", "email": "x@y.ru"}]
    top = [
        {"inn": "1", "status": "verified", "fio": "Иванов"},
        {"inn": "1", "status": "mx_ok", "fio": "Петров"},
        {"inn": "1", "status": "mx_ok", "fio": ""},
    ]
    contacts = personal + general
    summary = dict((label, val) for label, val, _bold in build_enrich_totals(companies, contacts, rejected, top))
    assert summary["Компаний в выборке"] == 2
    assert summary[" — из них с юбилеем 2027"] == 1
    assert summary["Адресов всего обработано"] == 5
    assert summary[" — личных (выгрузка)"] == 2
    assert summary[" — личных (подобранные)"] == 1
    assert summary[" — общих"] == 1
    assert summary[" — отброшено"] == 1
    assert summary["Готовых к рассылке (из ЛПР топ)"] == 2
    assert summary[" — из них verified"] == 1
    assert summary[" — из них mx_ok"] == 1
    assert summary["Среднее ЛПР на компанию"] == 1.5
    assert summary["Компаний без ЛПР в топе"] == 1
    assert ready_from_top_lpr(top) == (2, 1, 1)