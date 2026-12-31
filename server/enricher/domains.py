"""Домены: проверка формы, «второй уровень», родство с сайтом компании."""

from __future__ import annotations

import re

# Окончания, которые мы считаем настоящими. «.tol», «.aspx», «.jh» сюда не входят.
KNOWN_TLDS = frozenset(
    """ru su com net org info biz pro aero club co ua by kz uz kg am ge az md de fr it es uk us cn jp kr in io
    online store site tech company group energy gov edu int me tv cc eu pl cz at ch nl be se no fi dk lv lt ee
    tr ae il moscow tatar shop agency center digital estate expert life ltd media one space team today world
    xyz ai app dev city services solutions systems trade market hk sg au ca br mx""".split()
)

# Зоны из двух частей: у udm.net.ru «своё имя» — udm.
_TWO_PART_SUFFIXES = frozenset(
    "com.ru net.ru org.ru pp.ru msk.ru spb.ru vrn.ru co.uk com.ua com.kz com.by co.il com.cn com.tr".split()
)
# Региональные зоны: сами по себе это не домен компании.
REGIONAL_ZONES = frozenset("vrn.ru msk.ru spb.ru".split())

# Почты на этих доменах — личные или чужих систем. В ЛПР не идут.
PUBLIC_MAIL_DOMAINS = frozenset(
    """mail.ru yandex.ru yandex.com ya.ru gmail.com googlemail.com rambler.ru lenta.ru ro.ru autorambler.ru
    myrambler.ru bk.ru list.ru inbox.ru internet.ru tatar.ru tatais.ru tol.ru ukr.net yahoo.com yahoo.ru
    outlook.com hotmail.com live.com live.ru icloud.com me.com proton.me protonmail.com mail.com
    eo.tensor.ru""".split()
)

# Каталоги и порталы: их адрес в колонке «Сайт» — не сайт компании.
DIRECTORY_SITES = frozenset(
    """rusprofile.ru checko.ru nalog.ru nalog.gov.ru sbis.ru saby.ru list-org.com spark-interfax.ru zakupki.gov.ru
    kad.arbitr.ru fips.ru disclosure.ru e-disclosure.ru yandex.ru google.com vk.com ok.ru t.me youtube.com
    facebook.com instagram.com 2gis.ru hh.ru avito.ru""".split()
)

_LABEL_RE = re.compile(r"^[a-z0-9а-яё](?:[a-z0-9а-яё-]{0,61}[a-z0-9а-яё])?$")


def domain_is_valid(domain: str) -> bool:
    """Только латиница, есть настоящее окончание. Кириллицу в почте не принимаем."""
    text = (domain or "").strip().lower()
    if not text or not text.isascii():
        return False
    parts = text.split(".")
    if len(parts) < 2 or parts[-1] not in KNOWN_TLDS:
        return False
    return all(_LABEL_RE.match(p) for p in parts)


def registrable(domain: str) -> str:
    parts = (domain or "").lower().strip(".").split(".")
    if len(parts) < 2:
        return ".".join(parts)
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def brand(domain: str) -> str:
    """cpcpipe.ru → cpcpipe, siberia.transneft.ru → transneft."""
    return registrable(domain).split(".")[0]


def brand_tokens(domain: str) -> list[str]:
    raw = brand(domain)
    tokens = [t for t in re.split(r"[-_\d]+", raw) if len(t) >= 3]
    whole = raw.replace("-", "")
    if len(whole) >= 3 and whole not in tokens:
        tokens.append(whole)
    return tokens


def brands_related(a: str, b: str) -> bool:
    """cpc ↔ cpcpipe, lukoil ↔ lukoil-zs, lactalis ↔ infolactalis."""
    for x in brand_tokens(a):
        for y in brand_tokens(b):
            short, long = sorted((x, y), key=len)
            if long.startswith(short) or (len(short) >= 5 and short in long):
                return True
    return False


def is_public_mail(domain: str) -> bool:
    d = (domain or "").lower()
    return any(d == p or d.endswith("." + p) for p in PUBLIC_MAIL_DOMAINS)


def is_regional_zone(domain: str) -> bool:
    """kalibr.vrn.ru и сам vrn.ru — областная зона, не бренд компании."""
    host = (domain or "").lower().strip(".")
    return any(host == zone or host.endswith("." + zone) for zone in REGIONAL_ZONES)


def is_directory_site(host: str) -> bool:
    h = (host or "").lower()
    return any(h == p or h.endswith("." + p) for p in DIRECTORY_SITES)


def one_edit_apart(a: str, b: str) -> bool:
    """Одна опечатка: замена, пропуск, лишняя буква или две переставленные."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diff) == 1:
            return True
        return (
            len(diff) == 2
            and diff[1] == diff[0] + 1
            and a[diff[0]] == b[diff[1]]
            and a[diff[1]] == b[diff[0]]
        )
    short, long = sorted((a, b), key=len)
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))
