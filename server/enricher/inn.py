from __future__ import annotations

import csv
import io
import re
from typing import Any

_INN10 = (2, 4, 10, 3, 5, 9, 4, 6, 8)
_INN12_1 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
_INN12_2 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)


def digits_only(raw: str) -> str:
    return re.sub(r"\D", "", raw or "")


def inn_checksum_ok(inn: str) -> bool:
    if not inn.isdigit():
        return False
    nums = [int(ch) for ch in inn]
    if len(nums) == 10:
        check = sum(n * k for n, k in zip(nums[:9], _INN10)) % 11 % 10
        return check == nums[9]
    if len(nums) == 12:
        c1 = sum(n * k for n, k in zip(nums[:10], _INN12_1)) % 11 % 10
        c2 = sum(n * k for n, k in zip(nums[:11], _INN12_2)) % 11 % 10
        return c1 == nums[10] and c2 == nums[11]
    return False


def cell_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value).strip()
    return str(value).strip()


def normalize_inn(raw: str) -> str:
    inn = digits_only(cell_to_text(raw) if not isinstance(raw, str) else raw)
    if len(inn) in (10, 12) and inn_checksum_ok(inn):
        return inn
    # Excel часто хранит ИНН числом и срезает ведущий ноль.
    if inn and len(inn) < 10:
        padded10 = inn.zfill(10)
        if inn_checksum_ok(padded10):
            return padded10
    if inn and 10 < len(inn) < 12:
        padded12 = inn.zfill(12)
        if inn_checksum_ok(padded12):
            return padded12
    return ""


def parse_inn_rows(rows: list[list[str]], *, limit: int) -> tuple[list[str], list[str]]:
    found: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()
    if not rows:
        return [], ["Пустой файл или список"]

    header = [c.strip().lower() for c in rows[0]] if rows else []
    inn_idx = 0
    start = 0
    if header and any(h in {"inn", "инн"} for h in header):
        inn_idx = next(i for i, h in enumerate(header) if h in {"inn", "инн"})
        start = 1
    elif header and not digits_only(rows[0][0] if rows[0] else ""):
        start = 1

    for row in rows[start:]:
        if not row:
            continue
        cell = row[inn_idx] if inn_idx < len(row) else (row[0] if row else "")
        inn = normalize_inn(cell)
        if not inn:
            bad = (cell or "").strip()
            if bad:
                errors.append(f"Пропущен ИНН: {bad}")
            continue
        if inn in seen:
            continue
        seen.add(inn)
        found.append(inn)
        if len(found) >= limit:
            errors.append(f"Взяты первые {limit} ИНН — больше за один запуск нельзя.")
            break

    if not found and not errors:
        errors.append("В файле нет колонки inn и нет ИНН из 10 или 12 цифр")
    return found, errors


def _csv_rows(text: str) -> list[list[str]]:
    try:
        dialect = csv.Sniffer().sniff(text[:2048], delimiters=";\t,")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    return rows or [[line] for line in text.splitlines()]


def parse_inn_list(text: str, *, limit: int) -> tuple[list[str], list[str]]:
    """Достаёт ИНН из CSV или простого списка. Возвращает (валидные, ошибки)."""
    raw = (text or "").replace("\ufeff", "").strip()
    if not raw:
        return [], ["Пустой файл или список"]
    return parse_inn_rows(_csv_rows(raw), limit=limit)


def _xlsx_rows(raw: bytes) -> list[list[str]]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        sheets = list(wb.worksheets)
        chosen = sheets[0] if sheets else None
        for sheet in sheets:
            has_header = False
            for row in sheet.iter_rows(max_row=5, values_only=True):
                labels = [cell_to_text(v).lower() for v in row]
                if any(h in {"inn", "инн"} for h in labels):
                    has_header = True
                    break
            if has_header:
                chosen = sheet
                break
        if chosen is None:
            return []
        rows: list[list[str]] = []
        for row in chosen.iter_rows(values_only=True):
            rows.append([cell_to_text(v) for v in row])
        return rows
    finally:
        wb.close()


def _xls_rows(raw: bytes) -> list[list[str]]:
    import xlrd

    book = xlrd.open_workbook(file_contents=raw)
    sheet = book.sheet_by_index(0)
    for idx in range(book.nsheets):
        candidate = book.sheet_by_index(idx)
        for r in range(min(5, candidate.nrows)):
            labels = [cell_to_text(candidate.cell_value(r, c)).lower() for c in range(candidate.ncols)]
            if any(h in {"inn", "инн"} for h in labels):
                sheet = candidate
                break
        else:
            continue
        break
    rows: list[list[str]] = []
    for r in range(sheet.nrows):
        rows.append([cell_to_text(sheet.cell_value(r, c)) for c in range(sheet.ncols)])
    return rows


def read_table(raw: bytes, filename: str = "") -> tuple[list[list[str]], str]:
    """CSV, XLSX или старый XLS → (строки, ошибка)."""
    name = (filename or "").lower()
    if not raw:
        return [], "Пустой файл или список"

    is_xlsx = name.endswith((".xlsx", ".xlsm")) or raw[:2] == b"PK"
    is_xls = name.endswith(".xls") or raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    if is_xlsx:
        try:
            return _xlsx_rows(raw), ""
        except Exception as exc:
            return [], f"Не удалось прочитать Excel: {exc}"
    if is_xls:
        try:
            return _xls_rows(raw), ""
        except Exception as exc:
            return [], f"Не удалось прочитать XLS: {exc}"

    for enc in ("utf-8-sig", "cp1251"):
        try:
            return _csv_rows(raw.decode(enc)), ""
        except UnicodeDecodeError:
            continue
    return [], "Не удалось прочитать файл. Сохраните CSV в UTF-8 или загрузите Excel."


def parse_inn_file(raw: bytes, filename: str = "", *, limit: int) -> tuple[list[str], list[str]]:
    rows, error = read_table(raw, filename)
    if error:
        return [], [error]
    return parse_inn_rows(rows, limit=limit)
