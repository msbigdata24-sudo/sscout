"""Локальная часть email: человек, роль, топоним-филиал."""

from __future__ import annotations

import re

from server.enricher.names import FIRST_NAMES, local_style

# Ролевые и служебные локали (дополнение к ROLE_WORDS в emails.py).
_EXTRA_ROLE = frozenset(
    """personal reception admin support service delivery omts snm rdn kpp abo vrn ms11
    ved sves elsh avto opt market zakupki priemnaya helpdesk callcenter dep dispatch logistics
    warehouse sklad filial branch office sales1 export import accounting lawyer quality""".split()
)

_TOPONYMS = frozenset(
    """balashov alekseevka bobrov kamenka lipetsk penza kursk volgograd orel elets livni ramon michurinsk
    domodedovo kuznetsk tambov pavlovsk rossosh ostrog buturlinovka donskoy dankov shatura sasovo kalach
    orehovo orel orekhovo kirsanov terbuni bogoroditsk holmistaya stoskol kolomna usman kashira zadonsk
    morshansk ertil belgorod gryazi petrovsk skolkovo moscow moskva spb sankt peterburg petersburg ufa kazan
    krsk krasnoyarsk nsk novosibirsk ekb ekaterinburg tyumen tula voronezh samara perm chelyabinsk rostov
    krasnodar saratov yaroslavl tver ivanovo bryansk smolensk kaluga tula ryazan vladimir kirov
    nizhny novgorod nn cheboksary saransk penza engels saratov volzhsky dimitrovgrad almetyevsk naberezhnye
    neftekamsk sterlitamak kopeysk magnitogorsk miass zlatoust novokuznetsk prokopevsk kemerovo barnaul
    biysk rubtsovsk omsk kurgan surgut khanty nizhnevartovsk yakutsk vladivostok khabarovsk blagoveshchensk
    petropavlovsk yuzhno sakhalinsk magadan chita ulan ude irkutsk angarsk bratsk ulan ulyanovsk
    arkhangelsk murmansk vologda cherepovets petrozavodsk syktyvkar kaliningrad pskov veliky velikiy novgorod
    astrakhan elista maykop nalchik vladikavkaz grozny makhachkala stavropol pyatigorsk armavir sochi
    taganrog shahty novocherkassk bataysk azov kropotkin slavyansk krasnodarskiy gelendzhik tuapse anapa
    dmitrov zelenograd podolsk lyubertsy mytishchi khimki balashiha korolev odintsovo khimki pushkino
    serpukhov elektrostal kolomna orekhovo zuevo zheleznodorozhny ramenskoe domodedovo zhukovsky
    sergiev posad vidnoye reutov dolgoprudny lobnya dubna istra narofominsk klin solnechnogorsk
    vyborg gatchina vsevolozhsk murino kudrovo sertolovo tosno luga volkhov tikhvin kirishi
    vladimir kovrov murom alexandrov gus khrustalny petushki vyazniki kirzhach yuriev polsky
    ryazan kasimov skopin saratov engels balakovo balashov volsk petrovsk marks krasnyy kut
    samara tolyatti syzran novokuybyshevsk chapaevsk otradnyy pokhvistnevo kinel clytyzhny
    ufa sterlitamak salavat neftekamsk oktyabrsky tuymazy belebey melouz kumertau ishimbay
    rostov taganrog shakhty volgodonsk novocherkassk bataysk azov krasnodar sochi armavir yeysk
    krasnodar armavir labinsk tikhoretsk kropotkin slavyansk gelendzhik tuapse anapa eisk timashevsk
    abakan chernogorsk minusinsk kyzyl norilsk achinsk kansk zheleznogorsk zelenogorsk leninsk
    kuznetsk novokuznetsk prokopevsk mezhdurechensk kiselevsk leninsk bunino zhulebino marino
    livny mtsensk belyov yefremov aleksin shchyokino novomoskovsk uzlovaya bogoroditsk efremov
    alekseev balashov krasnoarmeysk rtishchevo petrovsk stepnoe kalach na donu kamenka
    """.split()
)

_DIGIT_STUB = re.compile(r"^\d{3,}([\-_]\d+)*$")
_VOWEL_RE = re.compile(r"[aeiouy]")


def is_toponym(token: str) -> bool:
    t = re.sub(r"\d+$", "", (token or "").lower())
    if not t:
        return False
    if t in _TOPONYMS:
        return True
    for place in _TOPONYMS:
        if len(place) >= 5 and len(t) >= 5 and (t == place or t.startswith(place) or place.startswith(t)):
            return True
    return False


def is_composite_person_local(local: str) -> bool:
    """Составной локал: есть разделитель и шаблон имени (не одна фамилия)."""
    cleaned = re.sub(r"\d+$", "", (local or "").lower())
    if not re.search(r"[._\-+]", cleaned):
        return False
    style = local_style(local)
    return style in {"first.last", "f.last", "last.f", "lastfm"}


def is_person_local(local: str) -> bool:
    """Локал похож на имя человека (для класса A и для имени из почты)."""
    cleaned = re.sub(r"\d+$", "", (local or "").lower().strip())
    if not cleaned or "@" in cleaned:
        return False
    if _DIGIT_STUB.match(cleaned):
        return False
    tokens = [t for t in re.split(r"[._\-+]+", cleaned) if t]
    if not tokens or not all(re.match(r"^[a-z]+$", t) for t in tokens):
        return False
    if any(t in _EXTRA_ROLE for t in tokens):
        return False
    if len(tokens) == 1:
        t = tokens[0]
        if len(t) <= 3 or not _VOWEL_RE.search(t):
            return False
        if t in _EXTRA_ROLE or is_toponym(t):
            return False
        if t in FIRST_NAMES:
            return True
        from server.enricher.names import _SURNAME_INITIALS_RE, _SURNAME_RE

        return bool(_SURNAME_RE.match(t) or _SURNAME_INITIALS_RE.match(t))
    if is_composite_person_local(cleaned):
        if any(t in _EXTRA_ROLE for t in tokens):
            return False
        if len(tokens) == 2 and len(tokens[0]) <= 2 and tokens[1] in _EXTRA_ROLE:
            return False
        return True
    return False


def detect_branch_locals(emails: list) -> tuple[set[str], str]:
    """Адреса-сетка филиалов на одном домене. Возвращает множество address и текст для компании."""
    from collections import defaultdict

    from server.enricher.domains import registrable

    by_domain: dict[str, list] = defaultdict(list)
    for email in emails:
        if getattr(email, "klass", "?") == "D":
            continue
        dom = registrable(email.domain if hasattr(email, "domain") else email.address.split("@")[-1])
        by_domain[dom].append(email)

    branch_addrs: set[str] = set()
    notes: list[str] = []
    for _dom, group in by_domain.items():
        singles: set[str] = set()
        for em in group:
            loc = em.local if hasattr(em, "local") else em.address.split("@")[0]
            if is_composite_person_local(loc):
                continue
            parts = re.split(r"[._-]+", loc)
            if len(parts) != 1:
                continue
            token = parts[0]
            if len(token) < 4:
                continue
            if is_toponym(token):
                singles.add(token)
            elif not is_person_local(loc):
                singles.add(token)
        if len(singles) >= 6:
            n = 0
            for em in group:
                loc = em.local if hasattr(em, "local") else em.address.split("@")[0]
                token = re.split(r"[._-]+", loc)[0]
                if token in singles and not is_composite_person_local(loc):
                    branch_addrs.add(em.address)
                    n += 1
            if n:
                notes.append(f"сеть филиалов: {n} адресов-топонимов, личных контактов в выгрузке нет")
    return branch_addrs, "; ".join(notes)


def branch_company_note(emails: list) -> str:
    n = sum(1 for e in emails if "филиал/склад" in str(getattr(e, "note", "") or ""))
    if n >= 6:
        return f"сеть филиалов: {n} адресов-топонимов, личных контактов в выгрузке нет"
    return ""