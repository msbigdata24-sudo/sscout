from __future__ import annotations

import io
from pathlib import Path

from openpyxl import Workbook

from server.enricher.models import Company, Person

COMPANY_HEADERS = [
    "inn",
    "name",
    "website",
    "okved",
    "revenue",
    "ceo_name",
    "ceo_position",
    "general_email",
    "general_phone",
    "sales_phone",
]
PERSON_HEADERS = [
    "inn",
    "full_name",
    "position",
    "email",
    "email_status",
    "phone",
    "source",
]


def build_xlsx(companies: list[Company], people: list[Person]) -> bytes:
    wb = Workbook()
    ws_c = wb.active
    ws_c.title = "Компании"
    ws_c.append(COMPANY_HEADERS)
    for row in companies:
        ws_c.append(
            [
                row.inn,
                row.name,
                row.website,
                row.okved,
                row.revenue if row.revenue is not None else "",
                row.ceo_name,
                row.ceo_position,
                row.general_email,
                row.general_phone,
                row.sales_phone,
            ]
        )
    for cell in ws_c["A"][1:]:
        cell.number_format = "@"
    for cell in ws_c["I"][1:]:
        cell.number_format = "@"
    for cell in ws_c["J"][1:]:
        cell.number_format = "@"

    ws_p = wb.create_sheet("ЛПР")
    ws_p.append(PERSON_HEADERS)
    for row in people:
        ws_p.append(
            [
                row.inn,
                row.full_name,
                row.position,
                row.email,
                row.email_status,
                row.phone,
                row.source,
            ]
        )
    for cell in ws_p["A"][1:]:
        cell.number_format = "@"
    for cell in ws_p["F"][1:]:
        cell.number_format = "@"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def save_xlsx(path: Path, companies: list[Company], people: list[Person]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build_xlsx(companies, people))
