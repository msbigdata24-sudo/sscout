"""Выгрузка: «Контакты», «Компании», «Отброшенные» в xlsx и контакты в csv."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

CONTACT_COLUMNS = (
    ("inn", "ИНН", 13), ("company", "Компания", 38), ("fio", "ФИО", 30), ("position", "Должность", 28),
    ("email", "Email", 36), ("klass", "Класс", 9), ("status", "Статус", 10), ("phone", "Телефон", 20),
    ("source", "Источник", 10), ("note", "Примечание", 52),
)
COMPANY_COLUMNS = (
    ("inn", "ИНН", 13), ("name", "Название", 42), ("site", "Сайт", 24), ("revenue_mln", "Выручка, млн", 14),
    ("staff", "Сотрудники", 12), ("director", "Директор", 34), ("general_email", "Общий email", 32),
    ("phone", "Основной телефон", 20), ("personal_count", "Личных корп. почт", 18),
    ("verified_count", "Верифицированных", 18), ("revenue_text", "Выручка", 16), ("note", "Примечание", 52),
)
REJECTED_COLUMNS = (
    ("inn", "ИНН", 13), ("company", "Компания", 38), ("email", "Email", 40), ("klass", "Класс", 9),
    ("reason", "Почему не взят", 52),
)


def _value(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    if value is None:
        return ""
    # Текст из чужого файла или сайта не должен исполняться как формула.
    if isinstance(value, str) and value.startswith(("=", "@")):
        return "'" + value
    return value


def _fill(sheet, columns, rows: list[dict[str, Any]]) -> None:
    sheet.append([title for _key, title, _width in columns])
    for row in rows:
        sheet.append([_value(row, key) for key, _title, _width in columns])
    for index, (key, _title, width) in enumerate(columns, start=1):
        letter = get_column_letter(index)
        sheet.column_dimensions[letter].width = width
        sheet.cell(1, index).font = Font(bold=True)
        if key in {"inn", "phone"}:
            for cell in sheet[letter][1:]:
                cell.number_format = "@"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def build_xlsx(companies: list[dict], contacts: list[dict], rejected: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Контакты"
    _fill(ws, CONTACT_COLUMNS, contacts)
    _fill(wb.create_sheet("Компании"), COMPANY_COLUMNS, companies)
    _fill(wb.create_sheet("Отброшенные"), REJECTED_COLUMNS, rejected)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_csv(contacts: list[dict]) -> bytes:
    """Разделитель «;» и метка UTF-8, чтобы русский Excel открыл без настройки."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow([title for _key, title, _width in CONTACT_COLUMNS])
    for row in contacts:
        writer.writerow([_value(row, key) for key, _title, _width in CONTACT_COLUMNS])
    return buf.getvalue().encode("utf-8-sig")


def save_results(path: Path, companies: list[dict], contacts: list[dict], rejected: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build_xlsx(companies, contacts, rejected))
