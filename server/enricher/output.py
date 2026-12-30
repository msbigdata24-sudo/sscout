"""Выгрузка: «Контакты», «Компании», «Отброшенные» в xlsx и контакты в csv.

Строки принимаются по одной и сразу уходят в файл, чтобы тысяча компаний не лежала в памяти.
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any, Iterable

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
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
    ("guessed_count", "Подобранных почт", 17), ("verified_count", "Верифицированных", 18),
    ("revenue_text", "Выручка", 16), ("note", "Примечание", 52),
)
TOP_COLUMNS = (("score", "Балл", 8),) + CONTACT_COLUMNS
REJECTED_COLUMNS = (
    ("inn", "ИНН", 13), ("company", "Компания", 38), ("email", "Email", 40), ("klass", "Класс", 9),
    ("reason", "Почему не взят", 52),
)

Rows = Iterable[dict[str, Any]]


def _value(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    if value is None:
        return ""
    # Текст из чужого файла или сайта не должен исполняться как формула.
    if isinstance(value, str) and value.startswith(("=", "@")):
        return "'" + value
    return value


def _write_sheet(wb: Workbook, title: str, columns, rows: Rows) -> None:
    sheet = wb.create_sheet(title)
    # Ширины и закрепление задаются до первой строки: потом файл уже пишется.
    for index, (_key, _title, width) in enumerate(columns, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    header = []
    for _key, name, _width in columns:
        cell = WriteOnlyCell(sheet, value=name)
        cell.font = Font(bold=True)
        header.append(cell)
    sheet.append(header)
    count = 1
    for row in rows:
        line = []
        for key, _name, _width in columns:
            value = _value(row, key)
            if key in {"inn", "phone"}:
                value = WriteOnlyCell(sheet, value=value)
                value.number_format = "@"
            line.append(value)
        sheet.append(line)
        count += 1
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{count}"


_LPR_RE = re.compile(r"директор|коммерч|продаж|роп|закуп|финанс|собств", re.IGNORECASE)
_STATUS_RANK = {"verified": 0, "risky": 1, "mx_ok": 2, "unknown": 3, "invalid": 4}


def lpr_score(row: dict[str, Any]) -> int:
    score = 0
    if _LPR_RE.search(row.get("position") or ""):
        score += 40
    if row.get("status") == "verified":
        score += 30
    if row.get("source") == "guessed":
        score += 20
    if row.get("source") in {"site", "hh"}:
        score += 10
    return score


def is_lpr_row(row: dict[str, Any]) -> bool:
    """Общий ящик без должности продавцу не нужен. Нужен человек или подобранный адрес."""
    if row.get("klass") == "B":
        return False
    return bool(row.get("position")) or row.get("source") in {"guessed", "site", "hh"}


def top_lpr(contacts: list[dict[str, Any]], per_company: int = 5) -> list[dict[str, Any]]:
    """До пяти адресов на компанию: сначала подтверждённые, потом с должностью."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in contacts:
        if is_lpr_row(row):
            grouped.setdefault(str(row.get("inn") or ""), []).append(row)
    out: list[dict[str, Any]] = []
    for rows in grouped.values():
        ranked = sorted(
            rows,
            key=lambda row: (
                _STATUS_RANK.get(row.get("status") or "", 5),
                -lpr_score(row),
                row.get("email") or "",
            ),
        )
        for row in ranked[:per_company]:
            out.append({**row, "score": lpr_score(row)})
    return out


def write_xlsx(
    target: Path | io.BytesIO, companies: Rows, contacts: Rows, rejected: Rows, *, top_only: bool = False
) -> None:
    # Список короткий, его можно собрать в памяти. Полные листы по-прежнему пишутся потоком.
    rows = list(contacts)
    wb = Workbook(write_only=True)
    _write_sheet(wb, "ЛПР (топ)", TOP_COLUMNS, top_lpr(rows))
    if not top_only:
        # Общие ящики — отдельный лист, в «Контактах» их больше нет.
        _write_sheet(wb, "Контакты", CONTACT_COLUMNS, (row for row in rows if row.get("klass") != "B"))
        _write_sheet(wb, "Общие адреса", CONTACT_COLUMNS, (row for row in rows if row.get("klass") == "B"))
        _write_sheet(wb, "Компании", COMPANY_COLUMNS, companies)
        _write_sheet(wb, "Отброшенные", REJECTED_COLUMNS, rejected)
    wb.save(target)


def write_csv(path: Path, contacts: Rows) -> None:
    """Разделитель «;» и метка UTF-8, чтобы русский Excel открыл без настройки."""
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow([title for _key, title, _width in CONTACT_COLUMNS])
        for row in contacts:
            writer.writerow([_value(row, key) for key, _title, _width in CONTACT_COLUMNS])
