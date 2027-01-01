"""Отрасль и приоритет A/B/C компании. Таблицы лежат в config.py."""

from __future__ import annotations

import re

from server.config import (
    INDUSTRY_ACTIVITIES,
    INDUSTRY_BRANDS,
    INDUSTRY_NAMES_B,
    INDUSTRY_NAMES_C,
    INDUSTRY_OKVED,
)
from server.enricher.domains import registrable

OTHER = "Прочее"
PRIORITY_ORDER = {"A": 0, "B": 1, "C": 2}
_LEGAL = {"ооо", "ао", "пао", "оао", "зао", "нао", "оа"}


def _norm(text: str) -> str:
    text = (text or "").lower().replace("ё", "е")
    return " ".join(re.sub(r"[\"'«»“”„\-–—.,()]+", " ", text).split())


_BY_ACTIVITY = {_norm(item): group for group, items in INDUSTRY_ACTIVITIES.items() for item in items}


def _word_in(pattern: str, text: str) -> bool:
    if pattern.endswith("*"):
        return _norm(pattern[:-1]) in text
    return bool(re.search(rf"(?<![а-яa-z0-9]){re.escape(_norm(pattern))}(?![а-яa-z0-9])", text))


def _domain_is(pattern: str, domain: str) -> bool:
    if "." in pattern:
        return domain == pattern
    label = domain.split(".")[0]
    if pattern.endswith("*"):
        return pattern[:-1] in label
    return pattern == label or pattern in label.split("-")


def _listed(table: dict[str, str | None], name: str) -> tuple[bool, str | None]:
    core = " ".join(word for word in name.split() if word not in _LEGAL)
    for title, industry in table.items():
        wanted = _norm(title)
        # Короткое название («Гран», «БМК») совпадает только целиком.
        if core == wanted or (len(wanted) > 4 and _word_in(title, name)):
            return True, industry
    return False, None


def by_activity(activity: str) -> tuple[str, str] | None:
    found = _BY_ACTIVITY.get(_norm(activity))
    if found:
        return found
    code = re.match(r"\s*(\d{2})((?:\.\d{1,2})*)", activity or "")
    if not code:
        return None
    full = code.group(1) + code.group(2)
    for prefix in sorted(INDUSTRY_OKVED, key=len, reverse=True):
        if full.startswith(prefix):
            return INDUSTRY_OKVED[prefix]
    return None


def classify(name: str, activity: str = "", domains: list[str] | None = None) -> tuple[str, str]:
    """(отрасль, приоритет). Бренд сильнее списков, списки сильнее вида деятельности."""
    title = _norm(name)
    hosts = [registrable(d.lower()) for d in (domains or []) if d]
    usual = by_activity(activity)
    own = usual[0] if usual else OTHER
    for industry, words, brand_domains in INDUSTRY_BRANDS.values():
        if any(_word_in(w, title) for w in words) or any(_domain_is(p, h) for p in brand_domains for h in hosts):
            return industry or own, "A"
    for priority, table in (("B", INDUSTRY_NAMES_B), ("C", INDUSTRY_NAMES_C)):
        found, industry = _listed(table, title)
        if found:
            return industry or own, priority
    return usual or (OTHER, "C")


def industry_fields(name: str, activity: str, domains: list[str]) -> dict[str, str]:
    industry, priority = classify(name, activity, domains)
    return {"okved": activity or "", "industry": industry, "industry_priority": priority}
