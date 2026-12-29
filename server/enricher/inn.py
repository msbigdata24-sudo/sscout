from __future__ import annotations

import csv
import io
import re
from typing import Any

from server.enricher.models import InnHint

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


def _find_col(header: list[str], *names: str) -> int | None:
    for i, h in enumerate(header):
        h = (h or "").strip().lower()
        if h in names:
            return i
    return None


def pick_website_from_cell(raw: str) -> str:
    """Первый нормальный домен из ячейки (через запятую/пробел)."""
    from server.enricher.egrul import _norm_site

    text = (raw or "").strip()
    if not text:
        return ""
    parts = re.split(r"[,;|\n]+", text)
    if len(parts) == 1:
        parts = re.split(r"\s+", text)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        site = _norm_site(part)
        if site:
            return site
    return _norm_site(text)


def _row_hint(header: list[str], row: list[str]) -> InnHint:
    hint = InnHint()
    if not header:
        return hint
    name_i = _find_col(header, "название", "name", "компания", "организация", "наименование")
    site_i = _find_col(header, "сайт", "site", "website", "url", "домен", "web")
    mail_i = _find_col(header, "email", "e-mail", "почта", "e mail", "эл. почта")
    phone_i = _find_col(header, "телефон", "телефоны", "phone", "тел", "контакт")
    fam_i = _find_col(header, "фамилия")
    given_i = _find_col(header, "имя")
    patr_i = _find_col(header, "отчество")
    ceo_i = _find_col(
        header,
        "директор",
        "руководитель",
        "ген. директор",
        "гендиректор",
        "фио директора",
        "рук.",
    )

    def cell(idx: int | None) -> str:
        if idx is None or idx >= len(row):
            return ""
        return (row[idx] or "").strip()

    if name_i is not None:
        hint.name = cell(name_i)
    if site_i is not None:
        hint.website = pick_website_from_cell(cell(site_i))
    if mail_i is not None:
        hint.general_email = cell(mail_i)
    if phone_i is not None:
        hint.general_phone = cell(phone_i)
    ceo = cell(ceo_i) if ceo_i is not None else ""
    if not ceo and fam_i is not None:
        chunks = [
            cell(fam_i),
            cell(given_i) if given_i is not None else "",
            cell(patr_i) if patr_i is not None else "",
        ]
        ceo = " ".join(c for c in chunks if c)
    hint.ceo_name = ceo
    return hint


def parse_inn_rows(
    rows: list[list[str]], *, limit: int
) -> tuple[list[str], list[str], dict[str, InnHint]]:
    found: list[str] = []
    errors: list[str] = []
    hints: dict[str, InnHint] = {}
    seen: set[str] = set()
    if not rows:
        return [], ["Пустой файл или список"], {}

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
        if start == 1 and header:
            row_hint = _row_hint(header, row)
            if row_hint.name or row_hint.website or row_hint.general_email or row_hint.general_phone or row_hint.ceo_name:
                hints[inn] = row_hint
        if len(found) >= limit:
            errors.append(f"Взяты первые {limit} ИНН — больше за один запуск нельзя.")
            break

    if not found and not errors:
        errors.append("В файле нет колонки inn и нет ИНН из 10 или 12 цифр")
    return found, errors, hints


def parse_inn_list(text: str, *, limit: int) -> tuple[list[str], list[str]]:
    """Достаёт ИНН из CSV или простого списка. Возвращает (валидные, ошибки)."""
    raw = (text or "").replace("\ufeff", "").strip()
    if not raw:
        return [], ["Пустой файл или список"]

    sample = raw[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    rows = list(csv.reader(io.StringIO(raw), dialect))
    if not rows:
        rows = [[line] for line in raw.splitlines()]
    found, errors, _hints = parse_inn_rows(rows, limit=limit)
    return found, errors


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


def parse_inn_file(
    raw: bytes, filename: str = "", *, limit: int
) -> tuple[list[str], list[str], dict[str, InnHint]]:
    """CSV, XLSX или старый XLS. Возвращает (ИНН, ошибки, подсказки из колонок)."""
    name = (filename or "").lower()
    if not raw:
        return [], ["Пустой файл или список"], {}

    is_xlsx = name.endswith((".xlsx", ".xlsm")) or raw[:2] == b"PK"
    is_xls = name.endswith(".xls") or raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    if is_xlsx:
        try:
            return parse_inn_rows(_xlsx_rows(raw), limit=limit)
        except Exception as exc:
            return [], [f"Не удалось прочитать Excel: {exc}"], {}
    if is_xls:
        try:
            return parse_inn_rows(_xls_rows(raw), limit=limit)
        except Exception as exc:
            return [], [f"Не удалось прочитать XLS: {exc}"], {}

    decoded = ""
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            decoded = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not decoded:
        return [], ["Не удалось прочитать файл. Сохраните CSV в UTF-8 или загрузите Excel."], {}
    inns, errors = parse_inn_list(decoded, limit=limit)
    return inns, errors, {}
