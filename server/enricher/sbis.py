"""Файл СБИС → записи о компаниях. Колонки находим по заголовкам."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from server.enricher.domains import (
    brand,
    brand_tokens,
    brands_related,
    domain_is_valid,
    is_directory_site,
    is_public_mail,
    registrable,
)
from server.enricher.emails import clean_email, split_emails
from server.enricher.inn import normalize_inn, read_table
from server.enricher.names import translit_variants

FIELDS: dict[str, tuple[str, ...]] = {
    "name": ("название", "наименование", "компания", "организация", "name"),
    "inn": ("инн", "inn"),
    "director_last": ("фамилияруководителя", "фамилиядиректора", "фамилия"),
    "director_first": ("имяруководителя", "имядиректора", "имя"),
    "director_patr": ("отчестворуководителя", "отчестводиректора", "отчество"),
    "director_full": ("фиоруководителя", "фиодиректора", "руководитель", "директор", "гендиректор"),
    "activity": ("виддеятельности", "оквэд"),
    "staff": ("количествосотрудников", "сотрудники", "численность"),
    "phones": ("телефоны", "телефон", "phone", "phones"),
    "email": ("email", "e-mail", "емайл", "почта", "электроннаяпочта"),
    "revenue": ("выручка", "revenue"),
    "cost": ("стоимость",),
    "site": ("сайт", "сайты", "website", "site", "вебсайт", "web"),
    "ogrn": ("огрн", "ogrn"),
}

# Эти колонки можно переназначить на экране, если авто-поиск не угадал.
UI_FIELDS = ("name", "inn", "site", "director_last", "director_first", "director_patr", "email", "phones", "revenue")

_MANAGER_RE = re.compile(r"^\s*управляющ\w*\s+(компания|организация)\s*:?\s*", re.IGNORECASE)


def norm_header(text: str) -> str:
    return re.sub(r"[\s\"'«»_]+", "", (text or "").lower()).replace("ё", "е")


def detect_mapping(headers: list[str]) -> dict[str, int]:
    normalized = [norm_header(h) for h in headers]
    mapping: dict[str, int] = {}
    for name, aliases in FIELDS.items():
        for alias in aliases:
            if alias in normalized:
                mapping[name] = normalized.index(alias)
                break
    return mapping


def find_header_row(rows: list[list[str]]) -> int:
    """Номер строки с заголовками среди первых пяти, -1 если заголовков нет."""
    best, best_score = -1, 0
    for i, row in enumerate(rows[:5]):
        mapping = detect_mapping(row)
        score = len(mapping)
        if score > best_score and (score >= 2 or "inn" in mapping):
            best, best_score = i, score
    return best


_OWN_COLUMNS = {"email", "статус", "источник", "примечание"}
_OWN_TOTALS = ["метрика", "значение"]
OWN_FILE_ERROR = "Это готовый файл Скаута, а не выгрузка. Загрузите исходную выгрузку из СБИС."


def is_own_result(rows: list[list[str]]) -> bool:
    """Готовый файл читается без директоров и сайтов: вместо выгрузки выходит обрезок."""
    if not rows:
        return False
    header = [norm_header(cell or "") for cell in rows[0]]
    return _OWN_COLUMNS <= set(header) or header[:2] == _OWN_TOTALS


@dataclass
class Record:
    key: str
    inn: str = ""
    name: str = ""
    director: str = ""
    manager_company: str = ""
    emails_raw: str = ""
    sites_raw: str = ""
    phones_raw: str = ""
    revenue: int | None = None
    staff: int | None = None
    ogrn: str = ""
    notes: list[str] = field(default_factory=list)
    activity: str = ""


def director_from_parts(last: str, first: str, patr: str) -> tuple[str, str]:
    """(ФИО, управляющая компания). Что-то одно из двух пустое."""

    def part(value: str) -> str:
        text = " ".join((value or "").split())
        return "" if text.lower() in {"none", "-", "—", "нет"} else text

    last, first, patr = part(last), part(first), part(patr)
    if _MANAGER_RE.match(last):
        rest = _MANAGER_RE.sub("", last).strip()
        quoted = re.search(r"[\"«]([^\"»]+)[\"»]", rest)
        if quoted:
            return "", quoted.group(1).strip()
        return "", re.sub(r",\s*(ООО|ОАО|ПАО|АО|ЗАО)\s*$", "", rest, flags=re.IGNORECASE).strip()
    return " ".join(p for p in (last, first, patr) if p), ""


def parse_int(value: str) -> int | None:
    text = re.sub(r"[\s\u00a0]+", "", value or "").replace(",", ".")
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def format_money(rubles: int | None) -> str:
    if rubles is None:
        return ""
    if abs(rubles) >= 1_000_000_000:
        return f"{rubles / 1_000_000_000:.1f}".replace(".", ",") + " млрд ₽"
    return f"{rubles / 1_000_000:.1f}".replace(".", ",") + " млн ₽"


def money_mln(rubles: int | None) -> float | None:
    return None if rubles is None else round(rubles / 1_000_000, 1)


def records_from_rows(
    rows: list[list[str]], *, limit: int, overrides: dict[str, str] | None = None
) -> tuple[list[Record], list[str]]:
    errors: list[str] = []
    if not rows:
        return [], ["Пустой файл"]
    if is_own_result(rows):
        return [], [OWN_FILE_ERROR]
    header_idx = find_header_row(rows)
    if header_idx < 0 and not overrides:
        header: list[str] = []
        mapping = {"inn": 0}
        start = 0
    else:
        header_idx = max(0, header_idx)
        header = rows[header_idx]
        mapping = detect_mapping(header)
        start = header_idx + 1
        for name, title in (overrides or {}).items():
            if title == "":
                mapping.pop(name, None)
            elif title in header:
                mapping[name] = header.index(title)
    if not {"inn", "name", "email", "site"} & set(mapping):
        return [], ["Не нашёл колонки с ИНН, названием, почтой или сайтом. Выберите их вручную."]

    records: list[Record] = []
    seen: set[str] = set()
    for number, row in enumerate(rows[start:], start=start + 1):

        def cell(name: str) -> str:
            idx = mapping.get(name)
            if idx is None or idx >= len(row):
                return ""
            return (row[idx] or "").strip()

        inn_raw = cell("inn")
        inn = normalize_inn(inn_raw)
        name, emails, sites = cell("name"), cell("email"), cell("site")
        if not (inn or name or emails or sites):
            if inn_raw:
                errors.append(f"Строка {number}: пропущен ИНН {inn_raw}")
            continue
        key = inn or f"строка-{number}"
        if key in seen:
            continue
        seen.add(key)

        director, manager = director_from_parts(cell("director_last"), cell("director_first"), cell("director_patr"))
        if not director and not manager and cell("director_full"):
            director, manager = director_from_parts(cell("director_full"), "", "")
        records.append(
            Record(
                key=key,
                inn=inn,
                name=name,
                director=director,
                manager_company=manager,
                emails_raw=emails,
                sites_raw=sites,
                phones_raw=cell("phones"),
                revenue=parse_int(cell("revenue")),
                staff=parse_int(cell("staff")),
                ogrn=re.sub(r"\D", "", cell("ogrn")),
                activity=cell("activity"),
                notes=[f"УК: {manager}"] if manager else [],
            )
        )
        if len(records) >= limit:
            errors.append(f"Взяты первые {limit} строк.")
            break
    if not records:
        errors.append("В файле не нашлось ни одной компании")
    return records, errors


def parse_file(
    raw: bytes, filename: str, *, limit: int, overrides: dict[str, str] | None = None
) -> tuple[list[Record], list[str]]:
    rows, error = read_table(raw, filename)
    if error:
        return [], [error]
    return records_from_rows(rows, limit=limit, overrides=overrides)


def preview_file(raw: bytes, filename: str) -> dict:
    rows, error = read_table(raw, filename)
    if error or not rows:
        return {"error": error or "Пустой файл"}
    if is_own_result(rows):
        return {"error": OWN_FILE_ERROR}
    idx = find_header_row(rows)
    header = rows[idx] if idx >= 0 else []
    mapping = detect_mapping(header)
    return {
        "headers": [h for h in header if h],
        "mapping": {name: header[mapping[name]] if name in mapping else "" for name in UI_FIELDS},
        "rows": max(0, len(rows) - idx - 1) if idx >= 0 else len(rows),
    }


def site_hosts(raw: str) -> list[str]:
    """Все синтаксически нормальные домены из ячейки «Сайт»."""
    out: list[str] = []
    for part in re.split(r"[,;|\s]+", raw or ""):
        host = re.sub(r"^[a-z]+://", "", part.strip().lower())
        host = host.split("/")[0].split("?")[0].split(":")[0].strip(".")
        if host.startswith("www."):
            host = host[4:]
        if not host or "@" in host or is_directory_site(host) or host in out:
            continue
        cyrillic = bool(re.fullmatch(r"[а-яё0-9-]+(\.[а-яё0-9-]+)*\.(рф|рус)", host))
        if cyrillic or domain_is_valid(host):
            out.append(host)
    return out


def _email_brands(emails_raw: str) -> list[str]:
    out: list[str] = []
    for item in split_emails(emails_raw):
        address = clean_email(item)
        if address.count("@") != 1:
            continue
        domain = address.split("@")[1]
        if domain_is_valid(domain) and not is_public_mail(domain):
            out.append(domain)
    return out


def company_sites(sites_raw: str, *, name: str = "", emails_raw: str = "") -> list[str]:
    """Домены, которые похожи на эту компанию. Первый — основной."""
    hosts = site_hosts(sites_raw)
    if not hosts:
        return []
    mail = _email_brands(emails_raw)
    words: set[str] = set()
    for word in re.findall(r"[А-ЯЁа-яёA-Za-z]{4,}", name or ""):
        words.update(translit_variants(word, limit=8))

    def matches(host: str) -> bool:
        if any(registrable(host) == registrable(m) for m in mail):
            return True
        if any(w in token for token in brand_tokens(host) for w in words if len(w) >= 4):
            return True
        # Бренд из почты засчитываем, если на нём сидит заметная часть адресов.
        related = sum(1 for m in mail if brands_related(host, m))
        return related >= 2 or (related >= 1 and len(mail) <= 3)

    good = [h for h in hosts if matches(h)] or hosts[:1]

    def is_extra_subdomain(host: str) -> bool:
        if host == registrable(host):
            return False
        if any(m == host or m.endswith("." + host) for m in mail):
            return False
        first = host.split(".")[0]
        return any(o != host and (o == registrable(host) or (o == registrable(o) and brand(o) == first)) for o in good)

    cleaned = [h for h in good if not is_extra_subdomain(h)]
    return cleaned or good[:1]


_BAD_PHONES = {"74388437638", "78111111111"}
# 886–888 — платные; 834 убрали: это нормальный код (например 8342), иначе терялись живые номера.
_BAD_CODES = {"886", "887", "888"}

JUBILEE_AGES_2027 = frozenset({10, 15, 20, 25, 30, 35, 40, 50})


def clean_phones(raw: str) -> list[tuple[str, str]]:
    """[(номер, вид)] без битых. Вид: city, mobile, free."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in re.split(r"[,;|\n]+", raw or ""):
        digits = re.sub(r"\D", "", part)
        if len(digits) == 10:
            digits = "7" + digits
        elif len(digits) == 11 and digits[0] == "8":
            digits = "7" + digits[1:]
        if len(digits) != 11 or digits[0] != "7" or digits in seen:
            continue
        seen.add(digits)
        code = digits[1:4]
        if digits in _BAD_PHONES or code in _BAD_CODES or code[0] not in "3489" or len(set(digits[4:])) == 1:
            continue
        kind = "free" if code in {"800", "804"} else "mobile" if code[0] == "9" else "city"
        out.append((f"+7 ({code}) {digits[4:7]}-{digits[7:9]}-{digits[9:]}", kind))
    return out


def main_phone(phones: list[tuple[str, str]]) -> str:
    for wanted in ("city", "free", "mobile"):
        for number, kind in phones:
            if kind == wanted:
                return number
    return ""


def phone_export(raw: str) -> str:
    """7XXXXXXXXXX для Excel — без скобок и дефисов."""
    for number, _kind in clean_phones(raw):
        digits = re.sub(r"\D", "", number)
        if len(digits) == 11 and digits[0] == "7":
            return digits
        if len(digits) == 10:
            return "7" + digits
    return ""


def company_phone_text(raw: str) -> str:
    return phone_export(raw)


def foundation_year_from_ogrn(ogrn: str) -> int | None:
    digits = re.sub(r"\D", "", ogrn or "")
    if len(digits) < 3 or digits[0] not in "15":
        return None
    yy = int(digits[1:3])
    return 2000 + yy


def jubilee_years_2027(ogrn: str) -> int | None:
    year = foundation_year_from_ogrn(ogrn)
    if year is None or year > 2027:
        return None
    return 2027 - year


def passes_jubilee_filter(ogrn: str) -> bool:
    age = jubilee_years_2027(ogrn)
    return age is not None and age in JUBILEE_AGES_2027
