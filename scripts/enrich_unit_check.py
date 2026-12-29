"""Проверка разбора ИНН, Excel и почт без сети."""
from __future__ import annotations

import sys
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


from server.enricher.inn import inn_checksum_ok, normalize_inn, parse_inn_file, parse_inn_list
from server.enricher.models import Company, Person
from server.enricher.output import build_xlsx
from server.enricher.website import extract_emails, extract_people, is_cookie_wall


def main() -> None:
    assert inn_checksum_ok("7707083893")
    assert inn_checksum_ok("7731333343")
    assert normalize_inn("7707083893") == "7707083893"
    inns, errors = parse_inn_list("inn\n7707083893\n7731333343\n123", limit=50)
    assert inns == ["7707083893", "7731333343"]
    assert errors
    blob = build_xlsx(
        [Company(inn="7707083893", name="Тест")],
        [Person(inn="7707083893", full_name="Иванов Иван", position="Директор", source="egrul")],
    )
    assert blob[:2] == b"PK"
    html = (
        "<p>Генеральный директор Иванов Иван Иванович</p>"
        '<a href="mailto:info@firma.ru">mail</a> sales@firma.ru a@gmail.com'
    )
    emails = extract_emails(html)
    assert "info@firma.ru" in emails
    assert "sales@firma.ru" in emails
    assert "a@gmail.com" not in emails
    people = extract_people(html, "7707083893")
    assert people and "Иванов" in people[0].full_name
    wall = (
        "<html><head><script>function set_cookie(){"
        "document.cookie='beget=begetok'+'; path=/';}"
        "set_cookie();location.reload();;</script></head><body></body></html>"
    )
    assert is_cookie_wall(wall)
    assert not is_cookie_wall("<html><body>Контакты info@firma.ru</body></html>")
    wb = Workbook()
    ws = wb.active
    ws["A1"] = "ИНН"
    ws["A2"] = 7707083893
    ws["A3"] = "7731333343"
    buf = BytesIO()
    wb.save(buf)
    inns, errors = parse_inn_file(buf.getvalue(), "список.xlsx", limit=50)
    assert inns == ["7707083893", "7731333343"], inns
    print("OK enrich_unit_check")


if __name__ == "__main__":
    main()
