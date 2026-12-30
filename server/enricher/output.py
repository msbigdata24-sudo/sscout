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
    ("revenue_text", "Выручка", 16), ("note", "Примечание", 78),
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


_SALES_RE = re.compile(r"продаж|коммерч|роп|закуп|сбыт", re.IGNORECASE)
_BOSS_RE = re.compile(r"директор|руководитель", re.IGNORECASE)
# Надёжность ящика. mx_ok у догадки не равен mx_ok из выгрузки: ящик ещё не смотрели.
_MAIL_SCORE = {"verified": 40, "mx_ok": 25, "unknown": 10, "risky": 5, "invalid": 0}
CATCH_ALL_COMPANY = "домен catch-all: личные адреса не проверяются, писать по выгрузке СБИС"


def lpr_score(row: dict[str, Any]) -> int:
    """Две части, сумма не выше 100: ящик и ценность человека."""
    source = row.get("source") or ""
    status = row.get("status") or ""
    mail = 0 if status == "mx_ok" and source == "guessed" else _MAIL_SCORE.get(status, 0)
    who = {"site": 25, "hh": 25, "sbis": 20, "guessed": 5}.get(source, 0)
    position = row.get("position") or ""
    if _SALES_RE.search(position):
        job = 15
    elif _BOSS_RE.search(position):
        job = 10
    else:
        job = 0
    return min(100, mail + who + job)


def is_lpr_row(row: dict[str, Any]) -> bool:
    """Общий ящик без человека на лист не попадает. Личный адрес из выгрузки — попадает."""
    if row.get("klass") == "B":
        return False
    return row.get("source") in {"sbis", "guessed", "site", "hh"} or bool(row.get("position"))


def top_lpr(contacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Полный список по баллу вниз. Обрезка — только на экране."""
    ranked = []
    for row in contacts:
        if is_lpr_row(row):
            ranked.append({**row, "score": lpr_score(row)})
    ranked.sort(key=lambda row: (-int(row["score"]), str(row.get("company") or ""), row.get("email") or ""))
    return ranked


def screen_top(contacts: list[dict[str, Any]], per_company: int = 3) -> list[dict[str, Any]]:
    """На экране три лучших адреса каждой компании."""
    seen: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for row in top_lpr(contacts):
        key = str(row.get("inn") or row.get("company") or "")
        if seen.get(key, 0) >= per_company:
            continue
        seen[key] = seen.get(key, 0) + 1
        out.append(row)
    return out


def catch_all_company_note(rows: list[dict[str, Any]]) -> str:
    """Пометка компании, если догадка директора упёрлась в домен, который принимает всё."""
    for row in rows:
        note = str(row.get("note") or "")
        if (
            row.get("source") == "guessed"
            and row.get("status") == "risky"
            and "домен принимает любые адреса" in note
            and "директор" in note.lower()
        ):
            return CATCH_ALL_COMPANY
    return ""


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
