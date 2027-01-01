"""Дедуп ЛПР по человеку: ключ ФИО, representative-ящик, пометки дублей."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from server.enricher.domains import brands_related, registrable
from server.enricher.names import translit_variants

_STATUS_RANK = {"verified": 0, "mx_ok": 1, "unknown": 2, "risky": 3, "invalid": 4, "": 5}
_SOURCE_RANK = {"site": 0, "sbis": 1}

_DUP_NOTE = "дубликат, основной ящик: {main}"


def _latin_base(token: str) -> str:
    clean = re.sub(r"[^a-zа-яё]", "", (token or "").lower().replace("ё", "е"))
    if not clean:
        return ""
    if re.search(r"[а-я]", clean):
        vars_ = translit_variants(clean, limit=4)
        return vars_[0] if vars_ else clean
    return clean


def normalize_fio_key(fio: str) -> str:
    text = re.sub(r"[`\"'«»]+", "", (fio or "").lower())
    text = re.sub(r"[.\-,]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def person_dedup_key(row: dict[str, Any]) -> str:
    fio = normalize_fio_key(str(row.get("fio") or ""))
    if fio:
        parts = fio.split()
        if len(parts) >= 2:
            surname = _latin_base(parts[0])
            given = parts[1].strip(".")
            if len(given) <= 2 and given:
                initial = given[0]
            else:
                gb = _latin_base(given)
                initial = gb[0] if gb else given[0]
            return f"person:{surname}:{initial}"
        if len(parts) == 1:
            return f"person:{_latin_base(parts[0])}"
    local = re.sub(r"\d+$", "", (row.get("email") or "").split("@")[0].lower())
    local = re.sub(r"[._\-+]+", ".", local)
    return f"local:{local}"


def _domain_tier(domain: str, primary_domains: list[str], extra_domains: list[str]) -> int:
    dom = registrable(domain)
    prim = {registrable(d) for d in primary_domains if d}
    extra = {registrable(d) for d in extra_domains if d}
    if dom in prim:
        return 0
    if dom in extra:
        return 1
    for p in prim:
        if p and brands_related(dom, p):
            return 1
    return 2


def pick_representative(
    group: list[dict[str, Any]],
    *,
    primary_domains: list[str],
    extra_domains: list[str] | None = None,
) -> dict[str, Any]:
    extra = extra_domains or []

    def sort_key(row: dict[str, Any]) -> tuple:
        dom = (row.get("email") or "").split("@")[-1]
        local = (row.get("email") or "").split("@")[0]
        status = row.get("status") or ""
        source = row.get("source") or ""
        pos = 0 if (row.get("position") or "").strip() else 1
        score = -int(row.get("score") or 0)
        # Полное имя в локале (maksim.vlasov) и длиннее ФИО — выше при прочем равном.
        full_local = 0 if local.count(".") >= 1 and len(local) > 5 else 1
        fio_len = -len((row.get("fio") or "").strip())
        local_len = -len(local)
        return (
            _STATUS_RANK.get(status, 9),
            _domain_tier(dom, primary_domains, extra),
            pos,
            _SOURCE_RANK.get(source, 9),
            score,
            full_local,
            fio_len,
            local_len,
            row.get("email") or "",
        )

    return min(group, key=sort_key)


def _company_domains(company_row: dict[str, Any] | None, contact_rows: list[dict[str, Any]]) -> list[str]:
    counts: dict[str, int] = {}
    for row in contact_rows:
        if row.get("klass") == "B":
            continue
        dom = registrable((row.get("email") or "").split("@")[-1])
        if dom:
            counts[dom] = counts.get(dom, 0) + 1
    domains = [dom for dom, _ in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    if company_row:
        site = str(company_row.get("site") or "").strip()
        if site:
            host = registrable(site.replace("https://", "").replace("http://", "").split("/")[0])
            if host and host not in domains:
                domains.append(host)
    return domains


def annotate_lpr_duplicates(
    contacts: list[dict[str, Any]],
    *,
    company_row: dict[str, Any] | None,
    dedup_by_person: bool,
) -> None:
    """Пометить в «Контактах» ящики-дубли одного человека (не в топе как representative)."""
    if not dedup_by_person:
        return
    by_inn: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in contacts:
        if row.get("klass") in {"A", "guessed"}:
            by_inn[str(row.get("inn") or "")].append(row)

    for _inn, pool in by_inn.items():
        domains = _company_domains(company_row if (company_row or {}).get("inn") == _inn else None, pool)
        primary = domains[:1]
        extra = domains[1:6]
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in pool:
            groups[person_dedup_key(row)].append(row)
        for group in groups.values():
            if len(group) < 2:
                continue
            rep = pick_representative(group, primary_domains=primary, extra_domains=extra)
            main_email = rep.get("email") or ""
            for row in group:
                if row.get("email") == main_email:
                    continue
                note = str(row.get("note") or "")
                mark = _DUP_NOTE.format(main=main_email)
                if mark not in note:
                    row["note"] = "; ".join(p for p in (note, mark) if p)


def top_lpr_for_company(
    ranked: list[dict[str, Any]],
    *,
    per_company: int,
    dedup_by_person: bool,
    primary_domains: list[str],
    extra_domains: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not dedup_by_person:
        out: list[dict[str, Any]] = []
        for row in ranked:
            if len(out) >= per_company:
                break
            out.append(row)
        return out

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ranked:
        groups[person_dedup_key(row)].append(row)
    reps: list[dict[str, Any]] = []
    for group in groups.values():
        rep = pick_representative(group, primary_domains=primary_domains, extra_domains=extra_domains or [])
        reps.append({**rep, "score": rep.get("score") or 0})
    reps.sort(key=lambda r: (-int(r.get("score") or 0), r.get("email") or ""))
    return reps[:per_company]