"""Очистка и классы почт: A — личная рабочая, B — общая, C — посторонняя, D — мусор."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from server.enricher.domains import (
    brand,
    brands_related,
    domain_is_valid,
    is_public_mail,
    one_edit_apart,
    registrable,
)
from server.enricher.names import local_style, name_from_local, translit_variants
from server.enricher.person_local import detect_branch_locals, is_person_local

ROLE_WORDS = frozenset(
    """info sales sale office reception recept priem priemnaya priemnaia mail post postman pochta box buh bux buhg
    buhgalter glavbuh hr pr corp zakaz zakup zakupki marketing procurement tender tenders torg torgi snab omts
    support help service sservice secretary secretar sekretar kanc kancelyaria referent delo doc docs general
    director direktor dir gendir admin contact contacts hello inbox welcome public publik publick pablic press
    pressa kadry ok job career resume opt refinery vmo pto uks oks ohrana dispetcher dispatcher econom finance
    fin jurist urist law security reklama shop store online web site client clients claims quality ecology safety
    rent arenda tenant investment sbyt logist logistics transport export import compliance hotline trust doverie
    anticorruption complaint feedback edo eo company firma zavod magazin airway priemn kassa sklad ofis
    abonent abon billing dogovor zayavka order orders apt apteka apteki stat delopro""".split()
)
_ROLE_PARTS = ("vodokanal", "voda", "priemn", "reception", "zakupk", "buhgal", "sekretar", "kancel")
_PLACEHOLDERS = frozenset("aa aaa sdf asd asdf qwe qwerty ghhj dfgh fgh xxx test no none as".split())
_EMAIL_SHAPE = re.compile(r"^[a-z0-9._%+\-]+$")

GENERAL_PRIORITY = ("info", "office", "reception", "mail", "secretary", "priemnaya", "corp", "sales")


@dataclass
class Email:
    address: str
    klass: str
    note: str = ""

    @property
    def local(self) -> str:
        return self.address.split("@")[0]

    @property
    def domain(self) -> str:
        return self.address.split("@")[-1]


def split_emails(raw: str) -> list[str]:
    out: list[str] = []
    for chunk in re.split(r"[,;|\n]+", raw or ""):
        chunk = chunk.strip()
        if chunk.count("@") > 1:
            out.extend(p for p in chunk.split() if p)
        elif chunk:
            out.append(chunk)
    return out


_DOT_LOCAL_DOMAINS = frozenset({"gmail.com", "googlemail.com"})


def email_equiv_key(address: str) -> str:
    """Ключ для сравнения адресов: lower и без точек в local у Gmail."""
    addr = clean_email(address)
    if "@" not in addr:
        return addr
    local, domain = addr.split("@", 1)
    dom = registrable(domain)
    if dom in _DOT_LOCAL_DOMAINS:
        local = local.replace(".", "")
    return f"{local}@{dom}"


def clean_email(raw: str) -> str:
    text = re.sub(r"\s+", "", raw or "").lower()
    text = text.replace("mailto:", "").strip("\"'«»<>()[]{}.,;:")
    if "@" not in text:
        return text
    local, _, domain = text.rpartition("@")
    local = re.sub(r"^(www\.|e-mail\.|email\.)+", "", local).strip(".")
    return f"{local}@{domain.strip('.')}"


def _invalid_reason(address: str) -> str:
    if address.count("@") != 1:
        return "не похоже на адрес"
    local, domain = address.split("@")
    if not address.isascii():
        return "русские буквы в адресе"
    if not local or not _EMAIL_SHAPE.match(local) or ".." in local:
        return "битая часть до @"
    if not domain_is_valid(domain):
        return "несуществующее окончание или битый домен"
    if not re.search(r"[a-z]", local):
        return "заглушка: вместо имени цифры или знаки"
    if local in _PLACEHOLDERS:
        return "заглушка"
    if len(domain.split(".")[0]) == 1:
        return "заглушка"
    return ""


def _company_words(company_name: str) -> set[str]:
    out: set[str] = set()
    for word in re.findall(r"[А-ЯЁа-яё]{4,}|[A-Za-z]{4,}", company_name or ""):
        if word.lower() in {"акционерное", "общество", "компания", "фирма", "завод", "корпорация"}:
            continue
        out.update(translit_variants(word, limit=8))
    return out


def _abbreviates(local: str, words: set[str]) -> bool:
    """inpr ← interpartner: сокращение названия фирмы, значит ящик её, а не чужой."""
    if len(local) < 4 or not local.isalpha():
        return False
    for word in words:
        if len(word) > len(local) and word[0] == local[0]:
            letters = iter(word)
            if all(ch in letters for ch in local):
                return True
    return False


def _is_role(local: str, domain: str, company_words: set[str], site_domains: list[str]) -> bool:
    cleaned = re.sub(r"\d+$", "", local)
    tokens = [t for t in re.split(r"[._-]+", cleaned) if t]
    if not tokens:
        return True
    if any(re.sub(r"\d+$", "", t) in ROLE_WORDS for t in tokens):
        return True
    if any(part in cleaned for part in _ROLE_PARTS):
        return True
    labels = set(domain.split(".")[:-1])
    brands = {brand(domain), *(brand(s) for s in site_domains)}
    for token in tokens:
        if token in labels or token in company_words:
            return True
        if any(len(b) >= 4 and token.startswith(b) for b in brands):
            return True
    return False


def _typo_of(domain: str, counts: Counter, site_domains: list[str]) -> str:
    """Домен в одной букве от сайта или от основного почтового домена."""
    reg = registrable(domain)
    label, _, suffix = reg.partition(".")
    sites = {registrable(s) for s in site_domains}
    if reg in sites:
        return ""
    refs = [(r, max(counts.get(r, 0), 0), r in sites) for r in {*counts, *sites}]
    mine = counts.get(reg, 0)
    for ref, amount, is_site in sorted(refs, key=lambda x: -x[1]):
        ref_label, _, ref_suffix = ref.partition(".")
        if ref == reg or suffix != ref_suffix or len(ref_label) < 4:
            continue
        # Домен, на котором нет ни одного адреса, не повод браковать чужое написание.
        established = (is_site and 0 < amount and mine <= amount) or (amount >= 3 and mine * 3 <= amount)
        if established and one_edit_apart(label, ref_label):
            return ref
    return ""


def classify_emails(raw: str, *, site_domains: list[str] | None = None, company_name: str = "") -> list[Email]:
    sites = list(site_domains or [])
    words = _company_words(company_name)

    unique: list[str] = []
    seen: set[str] = set()
    for item in split_emails(raw):
        address = clean_email(item)
        if address and address not in seen:
            seen.add(address)
            unique.append(address)

    result: list[Email] = []
    candidates: list[Email] = []
    counts: Counter = Counter()
    for address in unique:
        reason = _invalid_reason(address)
        if reason:
            result.append(Email(address, "D", reason))
            continue
        counts[registrable(address.split("@")[1])] += 1
        candidates.append(Email(address, "?"))

    total_corporate = sum(n for d, n in counts.items() if not is_public_mail(d))
    own_counts = Counter({d: n for d, n in counts.items() if not is_public_mail(d)})

    corporate: list[Email] = []
    for email in candidates:
        typo = _typo_of(email.domain, counts, sites)
        if typo:
            email.klass, email.note = "D", f"опечатка в домене, похоже на {typo}"
        elif is_public_mail(email.domain):
            email.klass, email.note = "C", "личный или посторонний почтовый сервис"
        else:
            reg = registrable(email.domain)
            amount = own_counts[reg]
            own = (
                any(brands_related(reg, s) for s in sites)
                or any(w in brand(reg) for w in words if len(w) >= 4)
                or amount >= 3
                or amount >= total_corporate * 0.2
                or total_corporate <= 3
                or _abbreviates(email.local, words)
            )
            if own:
                corporate.append(email)
                continue
            email.klass, email.note = "C", "сторонний домен, не этой компании"
        result.append(email)

    branch_addrs, _branch_note = detect_branch_locals(corporate)

    personal_pool: list[Email] = []
    for email in corporate:
        if email.address in branch_addrs:
            email.klass, email.note = "B", "филиал/склад (сеть топонимов)"
            result.append(email)
        elif _is_role(email.local, email.domain, words, sites):
            email.klass = "B"
            result.append(email)
        else:
            personal_pool.append(email)

    for email in personal_pool:
        if is_person_local(email.local):
            email.klass = "A"
        elif _abbreviates(email.local, words):
            email.klass, email.note = "A", email.note or "сокращение названия компании"
        else:
            email.klass, email.note = "B", "не похоже на имя человека"
        result.append(email)

    order = {a: i for i, a in enumerate(unique)}
    result.sort(key=lambda e: order[e.address])
    return result


def pick_general(emails: list[Email]) -> str:
    general = [e for e in emails if e.klass == "B"]
    for word in GENERAL_PRIORITY:
        for email in general:
            if email.local == word:
                return email.address
    for word in GENERAL_PRIORITY:
        for email in general:
            if word in email.local:
                return email.address
    return general[0].address if general else ""


def company_styles(emails: list[Email]) -> list[str]:
    """Как эта компания строит личные адреса, по убыванию частоты."""
    counts = Counter(local_style(e.local) for e in emails if e.klass == "A")
    total = sum(counts.values())
    # Шаблоном считаем то, что встречается хотя бы у каждого пятого: пара случайных адресов не в счёт.
    return [
        s for s, n in counts.most_common()
        if s in {"first.last", "f.last", "last.f", "lastfm", "last"} and n >= 2 and n * 5 >= total
    ]


def mail_domain(emails: list[Email]) -> str:
    """Домен, на котором больше всего личных рабочих адресов, иначе общих."""
    for klasses in (("A",), ("A", "B")):
        counts = Counter(e.domain for e in emails if e.klass in klasses)
        if counts:
            return counts.most_common(1)[0][0]
    return ""
