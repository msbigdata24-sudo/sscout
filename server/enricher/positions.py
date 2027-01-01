"""Должности для Reoon и баллов ЛПР (группы 1–2)."""

from __future__ import annotations

import re

# Группа 1: маркетинг, HR, PR, ивенты, internal comms.
GROUP1_RE = re.compile(
    r"маркетинг|\bpr\b|public\s*relations|\bhr\b|кадр|cmo|"
    r"управляющ(?:ий|ая)\s+делами|корпоративн\w*\s+культур|"
    r"internal\s+comm|event|ивент|коммуникац",
    re.IGNORECASE,
)

# Группа 2: коммерция, продажи, развитие, исполнительный директор.
GROUP2_RE = re.compile(
    r"коммерч|продаж|\bроп\b|директор\s+по\s+развит|исполнительн",
    re.IGNORECASE,
)

TARGET_ROLE_RE = re.compile(
    r"маркетинг|\bpr\b|public\s*relations|\bhr\b|кадр|cmo|"
    r"управляющ(?:ий|ая)\s+делами|корпоративн\w*\s+культур|"
    r"internal\s+comm|event|ивент|коммуникац|"
    r"коммерч|продаж|\bроп\b|директор\s+по\s+развит|исполнительн|сбыт|закуп",
    re.IGNORECASE,
)


def reoon_position_group(position: str) -> int:
    """1 или 2 — целевая должность; 0 — не в очереди Reoon по должности."""
    text = position or ""
    if GROUP1_RE.search(text):
        return 1
    if GROUP2_RE.search(text):
        return 2
    return 0


def is_director_guess_row(row: dict) -> bool:
    if row.get("klass") != "guessed":
        return False
    note = str(row.get("note") or "").lower()
    return row.get("position") == "Руководитель" or "имя из" in note