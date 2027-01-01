"""Локальная часть email: человек, роль, топоним-филиал."""

from __future__ import annotations

import re

from server.enricher.names import FIRST_NAMES, local_style

_EXTRA_ROLE = frozenset(
    """personal reception admin support service delivery omts snm rdn kpp abo vrn ms11
    ved sves elsh avto opt market zakupki priemnaya helpdesk callcenter dep dispatch logistics
    warehouse sklad filial branch office sales1 export import accounting lawyer quality tender
    infotelecom""".split()
)

# Слова в локале — не извлекать ФИО (роль/должность).
_FIO_BLOCK_WORDS = frozenset(
    """manager managar director sales info admin support service delivery office tender zakupki
    hr pr it opt market reception priemnaya buh accountant sekretar sekretariat helpdesk noc tech
    technical engineer specialist expert consultant advisor coordinator head chief lead leader boss
    owner founder ceo cto cfo coo cmo cro cpo cdo cio ciso cgo cno cvo cwo cxo okno window
    smart offce offict ffice avtobaza""".split()
)

_TOPONYMS = frozenset(
    """balashov alekseevka bobrov kamenka lipetsk penza kursk volgograd orel elets livni ramon michurinsk
    domodedovo kuznetsk tambov pavlovsk rossosh ostrog buturlinovka donskoy dankov shatura sasovo kalach
    orehovo orekhovo kirsanov terbuni bogoroditsk holmistaya stoskol kolomna usman kashira zadonsk
    morshansk ertil belgorod gryazi petrovsk skolkovo moscow moskva spb ufa kazan krsk nsk ekb
    samara saratov vologda arkhangelsk murmansk petrozavodsk syktyvkar kirov chelyabinsk kurgan tyumen
    omsk novosibirsk tomsk krasnoyarsk irkutsk ulanude chita yakutsk magadan vladivostok khabarovsk
    birobidzhan blagoveshchensk nizhniynovgorod """.split()
)

_DIGIT_STUB = re.compile(r"^\d{3,}([\-_]\d+)*$")
_VOWEL_RE = re.compile(r"[aeiouy]")


def _token(role: str) -> str:
    return re.sub(r"\d+$", "", (role or "").lower())


def local_has_role_word(local: str) -> bool:
    """Локал содержит служебное слово — ФИО из email не строим."""
    cleaned = re.sub(r"\d+$", "", (local or "").lower())
    for part in re.split(r"[._\-+]+", cleaned):
        t = _token(part)
        if not t:
            continue
        if t in _FIO_BLOCK_WORDS or t in _EXTRA_ROLE:
            return True
    return False


def is_toponym(token: str) -> bool:
    """Только явный список топонимов, без угадывания по префиксу."""
    t = _token(token)
    if not t:
        return False
    if t in _TOPONYMS:
        return True
    t2 = t.replace("-", "")
    return t2 in _TOPONYMS


def is_composite_person_local(local: str) -> bool:
    cleaned = re.sub(r"\d+$", "", (local or "").lower())
    if not re.search(r"[._\-+]", cleaned):
        return False
    if local_has_role_word(local):
        return False
    style = local_style(local)
    return style in {"first.last", "f.last", "last.f", "lastfm"}


def is_person_local(local: str) -> bool:
    if local_has_role_word(local):
        return False
    cleaned = re.sub(r"\d+$", "", (local or "").lower().strip())
    if not cleaned or "@" in cleaned:
        return False
    if _DIGIT_STUB.match(cleaned):
        return False
    tokens = [t for t in re.split(r"[._\-+]+", cleaned) if t]
    if not tokens or not all(re.match(r"^[a-z]+$", t) for t in tokens):
        return False
    if any(_token(t) in _EXTRA_ROLE or _token(t) in _FIO_BLOCK_WORDS for t in tokens):
        return False
    if len(tokens) == 1:
        t = _token(tokens[0])
        if len(t) <= 3 or not _VOWEL_RE.search(t):
            return False
        if t in _EXTRA_ROLE or is_toponym(t):
            return False
        if t in FIRST_NAMES:
            return True
        from server.enricher.names import _SURNAME_INITIALS_RE, _SURNAME_RE

        return bool(_SURNAME_RE.match(t) or _SURNAME_INITIALS_RE.match(t))
    if is_composite_person_local(cleaned):
        return True
    return False


def detect_branch_locals(emails: list) -> tuple[set[str], str]:
    from collections import defaultdict

    from server.enricher.domains import registrable

    by_domain: dict[str, list] = defaultdict(list)
    for email in emails:
        if getattr(email, "klass", "?") == "D":
            continue
        dom = registrable(email.domain if hasattr(email, "domain") else email.address.split("@")[-1])
        by_domain[dom].append(email)

    branch_addrs: set[str] = set()
    for _dom, group in by_domain.items():
        toponyms: set[str] = set()
        for em in group:
            loc = em.local if hasattr(em, "local") else em.address.split("@")[0]
            if is_composite_person_local(loc):
                continue
            parts = re.split(r"[._-]+", loc)
            if len(parts) != 1:
                continue
            token = _token(parts[0])
            if len(token) >= 4 and is_toponym(token):
                toponyms.add(token)
        if len(toponyms) < 6:
            continue
        for em in group:
            loc = em.local if hasattr(em, "local") else em.address.split("@")[0]
            token = _token(re.split(r"[._-]+", loc)[0])
            if token in toponyms and not is_composite_person_local(loc):
                branch_addrs.add(em.address)
                em.klass = "B"
                em.note = "филиал/склад (сеть топонимов)"
    return branch_addrs, ""


def branch_filial_count(emails: list) -> int:
    return sum(1 for e in emails if "филиал/склад" in str(getattr(e, "note", "") or ""))