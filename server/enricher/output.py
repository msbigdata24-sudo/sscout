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

from server.enricher.industry import PRIORITY_ORDER, industry_fields
from server.enricher.names import name_from_local
from server.enricher.lpr_person import (
    _company_domains,
    annotate_lpr_duplicates,
    top_lpr_for_company,
)
from server.enricher.person_local import is_composite_person_local, is_person_local
from server.enricher.positions import TARGET_ROLE_RE
from server.enricher.sbis import JUBILEE_AGES_2027

CONTACT_COLUMNS = (
    ("inn", "ИНН", 13), ("company", "Компания", 38), ("fio", "ФИО", 30), ("position", "Должность", 28),
    ("email", "Email", 36), ("klass", "Способ email", 14), ("status", "Статус", 10), ("phone", "Телефон", 20),
    ("source", "Источник", 10), ("fio_from_email", "ФИО извлечено из email", 22),
    ("note", "Примечание", 52), ("industry_priority", "Приоритет отрасли", 18),
)
COMPANY_COLUMNS = (
    ("inn", "ИНН", 13), ("name", "Название", 42), ("site", "Сайт", 24), ("revenue_mln", "Выручка, млн", 14),
    ("staff", "Сотрудники", 12), ("director", "Директор", 34), ("general_email", "Общий email", 32),
    ("phone", "Основной телефон", 20), ("personal_count", "Личных корп. почт", 18),
    ("guessed_count", "Подобранных почт", 17), ("verified_count", "Верифицированных", 18),
    ("ready_count", "Готовых контактов", 18), ("domain_check", "Проверяемость домена", 20),
    ("okved", "ОКВЭД", 44), ("industry", "Отрасль", 24), ("industry_priority", "Приоритет отрасли", 18),
    ("foundation_year", "Год основания", 14), ("jubilee_2027", "Юбилей в 2027, лет", 18),
    ("revenue_text", "Выручка", 16), ("note", "Примечание", 78),
)
TOP_COLUMNS = (("score", "Балл", 8),) + CONTACT_COLUMNS
LPR_TOP_PER_COMPANY = 10
REJECTED_COLUMNS = (
    ("inn", "ИНН", 13), ("company", "Компания", 38), ("email", "Email", 40), ("klass", "Класс", 9),
    ("reason", "Почему не взят", 52),
)

Rows = Iterable[dict[str, Any]]

_EXCEL_FORBIDDEN = "\\/?*[]:"


def safe_sheet_name(name: str, count: int, disambiguator: str = "") -> str:
    """Имя листа: база + число строк (без заголовка), ≤31 символ, без запрещённых знаков Excel."""
    base = name
    for ch in _EXCEL_FORBIDDEN:
        base = base.replace(ch, "_")
    num_str = str(count)
    tail = f" {num_str}{disambiguator}"
    if len(base) + len(tail) <= 31:
        return base + tail
    max_base = 31 - len(tail)
    if max_base < 1:
        return (base + tail)[:31]
    return base[:max_base].rstrip() + tail


def _pick_sheet_title(base: str, count: int, used: set[str]) -> str:
    n = 0
    while True:
        disambiguator = "" if n == 0 else f"_{n}"
        title = safe_sheet_name(base, count, disambiguator)
        if title not in used:
            used.add(title)
            return title
        n += 1


_KLASS_EXPORT = {"A": "выгрузка", "guessed": "подбор", "B": "общий"}


def _value(row: dict[str, Any], key: str) -> Any:
    if key == "klass":
        value = _KLASS_EXPORT.get(row.get("klass") or "", row.get("klass"))
    else:
        value = row.get(key)
    if key == "source":
        normalize_name_source(row)
        value = row.get("source")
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


def normalize_name_source(row: dict[str, Any]) -> None:
    """Источник = откуда ФИО/должность; не путать с klass guessed (способ получения email)."""
    note = (row.get("note") or "").lower()
    src = (row.get("source") or "").strip()
    if "имя с сайта" in note or "email с сайта" in note:
        row["source"] = "site"
        return
    if (
        "имя из сбис" in note
        or "email из выгрузки" in note
        or "найден в выгрузке" in note
        or "email найден в выгрузке" in note
    ):
        row["source"] = "sbis"
        return
    if src == "guessed":
        if "сайт" in note:
            row["source"] = "site"
        elif "сбис" in note or "выгрузк" in note:
            row["source"] = "sbis"
        else:
            row["source"] = "sbis"


def enrich_row_identity(row: dict[str, Any]) -> None:
    """Дозаполнить ФИО из составного локала (источник строки не меняем)."""
    if (row.get("fio") or "").strip():
        return
    local = (row.get("email") or "").split("@")[0]
    if not is_composite_person_local(local):
        return
    inferred = name_from_local(local)
    if not inferred:
        return
    row["fio"] = inferred
    row["fio_from_email"] = "да"


def lpr_score(row: dict[str, Any]) -> int:
    """Две части, сумма не выше 100: ящик и ценность человека."""
    normalize_name_source(row)
    source = row.get("source") or ""
    status = row.get("status") or ""
    mail = 0 if status == "mx_ok" and row.get("klass") == "guessed" else _MAIL_SCORE.get(status, 0)
    if source == "sbis":
        who = 18 if row.get("fio_from_email") == "да" else 20
    elif source == "site":
        who = 25
    elif source == "guessed":
        who = 5
    else:
        who = {"hh": 25, "egrul": 18}.get(source, 0)
    position = row.get("position") or ""
    if TARGET_ROLE_RE.search(position) or _SALES_RE.search(position):
        job = 15
    elif _BOSS_RE.search(position):
        job = 10
    else:
        job = 0
    return min(100, mail + who + job)


def is_lpr_row(row: dict[str, Any]) -> bool:
    """ЛПР: непустое ФИО (СБИС/сайт) или составной локал, из которого извлекается имя."""
    if row.get("klass") == "B":
        return False
    if row.get("klass") not in {"A", "guessed"}:
        return False
    fio = (row.get("fio") or "").strip()
    if fio:
        return True
    local = (row.get("email") or "").split("@")[0]
    if not is_composite_person_local(local):
        return False
    return bool(name_from_local(local))


def count_personal_corporate(rows: list[dict[str, Any]]) -> int:
    """Личные корп. почты: класс A и локал похож на человека."""
    n = 0
    for row in rows:
        if row.get("klass") != "A":
            continue
        local = (row.get("email") or "").split("@")[0]
        if (row.get("fio") or "").strip() or is_person_local(local):
            n += 1
    return n


def _rank_lpr(contacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = []
    for row in contacts:
        enrich_row_identity(row)
        normalize_name_source(row)
        if is_lpr_row(row):
            ranked.append({**row, "score": lpr_score(row)})
    ranked.sort(
        key=lambda row: (-int(row["score"]), str(row.get("company") or ""), row.get("email") or "")
    )
    return ranked


def top_lpr(
    contacts: list[dict[str, Any]],
    per_company: int = LPR_TOP_PER_COMPANY,
    *,
    dedup_by_person: bool = True,
    companies: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Лист «ЛПР (топ)»: до per_company лучших на компанию (людей, если dedup включён)."""
    ranked = _rank_lpr(contacts)
    companies_by_inn = {str(c.get("inn") or ""): c for c in (companies or [])}
    by_company: dict[str, list[dict[str, Any]]] = {}
    for row in ranked:
        key = _company_row_key(row)
        by_company.setdefault(key, []).append(row)
    out: list[dict[str, Any]] = []
    for co_key, rows in by_company.items():
        co_row = companies_by_inn.get(str(rows[0].get("inn") or "")) if rows else None
        domains = _company_domains(co_row, rows)
        out.extend(
            top_lpr_for_company(
                rows,
                per_company=per_company,
                dedup_by_person=dedup_by_person,
                primary_domains=domains[:1],
                extra_domains=domains[1:8],
            )
        )
    out.sort(key=lambda r: (-int(r.get("score") or 0), str(r.get("company") or ""), r.get("email") or ""))
    return out


def screen_top(
    contacts: list[dict[str, Any]],
    per_company: int = LPR_TOP_PER_COMPANY,
    *,
    dedup_by_person: bool = True,
    companies: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """На экране — те же топ-per_company на компанию, что и в Excel."""
    return top_lpr(contacts, per_company, dedup_by_person=dedup_by_person, companies=companies)


def domain_checkability(rows: list[dict[str, Any]]) -> str:
    """ok | catch-all | нет MX. Смотрим статусы адресов этой компании."""
    notes = " ".join(str(row.get("note") or "") for row in rows)
    statuses = {row.get("status") for row in rows}
    if "принимает любые адреса" in notes:
        return "catch-all"
    if rows and statuses <= {"invalid", ""} and "нет почтового сервера" in notes:
        return "нет MX"
    if any(row.get("status") in {"verified", "mx_ok", "risky", "unknown"} for row in rows):
        return "ok"
    if any(row.get("status") == "invalid" for row in rows):
        return "нет MX"
    return "ok"


def ready_contacts(rows: list[dict[str, Any]], *, catch_all: bool) -> int:
    """Личные адреса с человеком, на которые партнёр может писать."""
    count = 0
    for row in rows:
        if row.get("klass") != "A":
            continue
        status = row.get("status")
        if catch_all:
            # На catch-all партнёр пишет по личным адресам выгрузки, даже если ФИО из букв не собралось.
            if row.get("source") == "sbis" and status == "mx_ok":
                count += 1
        elif (row.get("fio") or row.get("position")) and status in {"verified", "mx_ok"}:
            count += 1
    return count


def status_split(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Пять чисел для экрана валидации."""
    out = {"verified": 0, "catch_all": 0, "unknown": 0, "invalid": 0, "mx_only": 0}
    for row in rows:
        status = row.get("status") or ""
        note = str(row.get("note") or "")
        if status == "verified":
            out["verified"] += 1
        elif status == "risky" and "принимает любые адреса" in note:
            out["catch_all"] += 1
        elif status == "unknown":
            out["unknown"] += 1
        elif status == "invalid":
            out["invalid"] += 1
        elif status == "mx_ok":
            out["mx_only"] += 1
    return out


def _company_row_key(row: dict[str, Any]) -> str:
    return str(row.get("inn") or row.get("name") or "")


def _jubilee_age_value(row: dict[str, Any]) -> int | None:
    raw = row.get("jubilee_2027")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def ready_from_top_lpr(top_rows: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Готовых к рассылке: verified/mx_ok и непустое ФИО в листе ЛПР (топ)."""
    ready = verified = mx_ok = 0
    for row in top_rows:
        if not (row.get("fio") or "").strip():
            continue
        status = row.get("status") or ""
        if status == "verified":
            ready += 1
            verified += 1
        elif status == "mx_ok":
            ready += 1
            mx_ok += 1
    return ready, verified, mx_ok


def build_enrich_totals(
    companies: Rows,
    contacts: Rows,
    rejected: Rows,
    top_rows: list[dict[str, Any]],
) -> list[tuple[str, Any, bool]]:
    """Строки листа «Итого»: (метрика, значение, жирный)."""
    personal = [row for row in contacts if row.get("klass") != "B"]
    general = [row for row in contacts if row.get("klass") == "B"]
    company_list = list(companies)
    rejected_list = list(rejected)

    n_companies = len(company_list)
    n_jubilee = sum(1 for c in company_list if (_jubilee_age_value(c) or -1) in JUBILEE_AGES_2027)
    n_personal = len(personal)
    n_guessed = sum(1 for row in personal if row.get("klass") == "guessed")
    n_general = len(general)
    n_rejected = len(rejected_list)
    n_top = len(top_rows)
    ready, ready_verified, ready_mx = ready_from_top_lpr(top_rows)

    top_by_co: dict[str, int] = {}
    for row in top_rows:
        key = _company_row_key(row)
        if key:
            top_by_co[key] = top_by_co.get(key, 0) + 1
    no_lpr = sum(1 for c in company_list if top_by_co.get(_company_row_key(c), 0) == 0)

    avg_lpr = round(n_top / n_companies, 1) if n_companies else 0

    rows: list[tuple[str, Any, bool]] = [
        ("Готовых к рассылке (из ЛПР топ)", ready, True),
        (" — из них verified", ready_verified, False),
        (" — из них mx_ok", ready_mx, False),
        ("Компаний в выборке", n_companies, False),
        (" — из них с юбилеем 2027", n_jubilee, False),
        ("Адресов всего обработано", n_personal + n_general + n_rejected, False),
        (" — личных (выгрузка)", n_personal - n_guessed, False),
        (" — личных (подобранные)", n_guessed, False),
        (" — общих", n_general, False),
        (" — отброшено", n_rejected, False),
        ("Среднее ЛПР на компанию", avg_lpr, False),
        ("Компаний без ЛПР в топе", no_lpr, False),
    ]
    ready_a = 0
    for priority in PRIORITY_ORDER:
        firms = sum(1 for c in company_list if c.get("industry_priority") == priority)
        people = ready_from_top_lpr([r for r in top_rows if r.get("industry_priority") == priority])[0]
        if priority == "A":
            ready_a = people
        rows.append((f"Приоритет {priority}: {firms} компаний ({people} готовых контактов)", "", False))
    rows.append(("Готовых к рассылке (только A)", ready_a, True))
    return rows


def _priority_key(row: dict[str, Any]) -> tuple[str, str]:
    return str(row.get("inn") or ""), str(row.get("company") or row.get("name") or "")


def with_priority(
    companies: Rows, contacts: Rows
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Компании по приоритету и выручке; контактам — приоритет их компании, порядок не меняем."""
    company_list = [
        c if c.get("industry_priority") else
        {**c, **industry_fields(c.get("name") or "", c.get("okved") or "", [c.get("site") or ""])}
        for c in companies
    ]
    by_key = {
        (key[0] or key[1]): c["industry_priority"] for c in company_list for key in [_priority_key(c)]
    }
    rows = [
        {**row, "industry_priority": by_key.get(_priority_key(row)[0] or _priority_key(row)[1], "C")}
        for row in contacts
    ]
    company_list.sort(
        key=lambda c: (PRIORITY_ORDER.get(c["industry_priority"], 2), -float(c.get("revenue_mln") or 0))
    )
    return company_list, rows


TOTALS_FOOTNOTE = (
    "ЛПР (топ) — подмножество листа Контакты, не складывать. "
    "Компании — число фирм, не складывать с адресами."
)


def _write_totals_sheet(wb: Workbook, used_titles: set[str], summary: list[tuple[str, Any, bool]]) -> None:
    title = "Итого"
    n = 0
    while title in used_titles:
        n += 1
        title = f"Итого_{n}"[:31]
    used_titles.add(title)
    sheet = wb.create_sheet(title)
    sheet.column_dimensions["A"].width = 58
    sheet.column_dimensions["B"].width = 16
    sheet.freeze_panes = "A2"
    header = [
        WriteOnlyCell(sheet, value="Метрика"),
        WriteOnlyCell(sheet, value="Значение"),
    ]
    header[0].font = Font(bold=True)
    header[1].font = Font(bold=True)
    sheet.append(header)
    for label, value, bold in summary:
        c1 = WriteOnlyCell(sheet, value=label)
        c2 = WriteOnlyCell(sheet, value=value)
        if bold:
            c1.font = Font(bold=True)
            c2.font = Font(bold=True)
        sheet.append([c1, c2])
    sheet.append([])
    sheet.append([TOTALS_FOOTNOTE])


def catch_all_company_note(rows: list[dict[str, Any]]) -> str:
    """Пометка компании, если догадка директора упёрлась в домен, который принимает всё."""
    for row in rows:
        note = str(row.get("note") or "")
        if (
            row.get("klass") == "guessed"
            and row.get("status") == "risky"
            and "домен принимает любые адреса" in note
            and "имя из" in note.lower()
        ):
            return CATCH_ALL_COMPANY
    return ""


def write_xlsx(
    target: Path | io.BytesIO,
    companies: Rows,
    contacts: Rows,
    rejected: Rows,
    *,
    top_only: bool = False,
    lpr_dedup_by_person: bool = True,
) -> None:
    company_list, rows = with_priority(companies, contacts)
    rejected_list = list(rejected)
    used_titles: set[str] = set()
    top_rows = top_lpr(rows, dedup_by_person=lpr_dedup_by_person, companies=company_list)
    # Сначала A, внутри приоритета — по баллу.
    top_rows.sort(
        key=lambda r: (
            PRIORITY_ORDER.get(r.get("industry_priority"), 2),
            -int(r.get("score") or 0),
            str(r.get("company") or ""),
            r.get("email") or "",
        )
    )
    wb = Workbook(write_only=True)
    if not top_only:
        _write_totals_sheet(wb, used_titles, build_enrich_totals(company_list, rows, rejected_list, top_rows))
    _write_sheet(wb, _pick_sheet_title("ЛПР (топ)", len(top_rows), used_titles), TOP_COLUMNS, top_rows)
    if not top_only:
        personal = [row for row in rows if row.get("klass") != "B"]
        general = [row for row in rows if row.get("klass") == "B"]
        _write_sheet(
            wb, _pick_sheet_title("Контакты", len(personal), used_titles), CONTACT_COLUMNS, personal
        )
        _write_sheet(wb, _pick_sheet_title("Общие", len(general), used_titles), CONTACT_COLUMNS, general)
        _write_sheet(
            wb, _pick_sheet_title("Компании", len(company_list), used_titles), COMPANY_COLUMNS, company_list
        )
        _write_sheet(
            wb, _pick_sheet_title("Отброшено", len(rejected_list), used_titles), REJECTED_COLUMNS, rejected_list
        )
    wb.save(target)


def write_csv(path: Path, contacts: Rows) -> None:
    """Разделитель «;» и метка UTF-8, чтобы русский Excel открыл без настройки."""
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow([title for _key, title, _width in CONTACT_COLUMNS])
        for row in contacts:
            writer.writerow([_value(row, key) for key, _title, _width in CONTACT_COLUMNS])
