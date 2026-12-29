from __future__ import annotations

import csv
import io
import re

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


def normalize_inn(raw: str) -> str:
    inn = digits_only(raw)
    if len(inn) in (10, 12) and inn_checksum_ok(inn):
        return inn
    return ""


def parse_inn_list(text: str, *, limit: int) -> tuple[list[str], list[str]]:
    """Достаёт ИНН из CSV или простого списка. Возвращает (валидные, ошибки)."""
    raw = (text or "").replace("\ufeff", "").strip()
    if not raw:
        return [], ["Пустой файл или список"]

    found: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()

    sample = raw[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    rows = list(csv.reader(io.StringIO(raw), dialect))
    if not rows:
        rows = [[line] for line in raw.splitlines()]

    header = [c.strip().lower() for c in rows[0]] if rows else []
    inn_idx = 0
    start = 0
    if header and any(h in {"inn", "инн"} for h in header):
        inn_idx = next(i for i, h in enumerate(header) if h in {"inn", "инн"})
        start = 1
    elif header and not digits_only(rows[0][0] if rows[0] else ""):
        # Первая строка не похожа на ИНН — считаем заголовком и берём первую колонку.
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
