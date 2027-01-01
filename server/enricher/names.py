"""ФИО: латиница, совпадение почты с человеком, варианты личного адреса."""

from __future__ import annotations

import re
from itertools import product

_TRANSLIT: dict[str, tuple[str, ...]] = {
    "а": ("a",), "б": ("b",), "в": ("v",), "г": ("g",), "д": ("d",), "е": ("e", "ye"), "ё": ("e", "yo"),
    "ж": ("zh", "j"), "з": ("z",), "и": ("i",), "й": ("y", "i"), "к": ("k",), "л": ("l",), "м": ("m",),
    "н": ("n",), "о": ("o",), "п": ("p",), "р": ("r",), "с": ("s",), "т": ("t",), "у": ("u",), "ф": ("f",),
    "х": ("kh", "h"), "ц": ("ts", "c"), "ч": ("ch",), "ш": ("sh",), "щ": ("shch", "sch"), "ъ": ("",),
    "ы": ("y", "i"), "ь": ("",), "э": ("e",), "ю": ("yu", "iu", "u"), "я": ("ya", "ia"),
}

# Частые имена латиницей: по ним понятно, где в адресе имя, а где фамилия.
FIRST_NAMES = frozenset(
    """aleksandr alexander alexandr aleksandra alexandra alex aleksey alexey alexei anatoly anatoliy andrey andrei
    anna anton arina artem artemiy artur arpine aysylu albina alina boris valentin valeriy valery valeria
    valeriya vadim vasily vasiliy vera veronika viktor victor viktoria viktoriya victoria vitaly vitaliy vitalii
    vladimir vladislav vyacheslav galina gennady gennadiy georgy georgiy german grigory grigoriy gulnara gulnaz
    guzel gulchagra daniil danila darya daria denis diana dilya dina dmitry dmitriy dmitrii doyna evgeny
    evgeniy evgeniya eugenia ekaterina elena elizaveta elvira emil eduard zhanna zinaida zoya ivan igor ilya
    ilnur ilshat ildar irina inna kamil karina kirill konstantin kristina ksenia kseniya larisa leonid lidia
    liliya lilia liubov lubov lyubov ludmila lyudmila maksim maxim marat marina maria mariya margarita mikhail
    michail nadezhda natalia natalya nataliya nikita nikolay nikolai nina oleg olesya olga oksana oxana pavel
    petr pyotr polina radik railya ramil regina renat rimma rinat roman rosa roza ruslan rustam rustem ruzanna
    sabina salavat sandugash semen semyon sergey sergei svetlana stanislav stepan suleyman tagir tamara tatiana
    tatyana timur ulmeken ulyana uliya fedor filipp julia yulia yuliya yuliana yury yuriy yurii yana yaroslav
    leyla liana milana""".split()
)


def translit_variants(word: str, limit: int = 48) -> list[str]:
    """Все разумные латинские написания. Первое — самое обычное."""
    text = re.sub(r"[^а-яё]", "", (word or "").lower())
    if not text:
        latin = re.sub(r"[^a-z]", "", (word or "").lower())
        return [latin] if latin else []

    tails: tuple[str, ...] = ("",)
    for ending, options in (("ий", ("iy", "y", "ii")), ("ый", ("yy", "y", "iy")), ("ей", ("ey", "ei"))):
        if text.endswith(ending) and len(text) > 3:
            text, tails = text[:-2], options
            break

    parts: list[tuple[str, ...]] = []
    for i, ch in enumerate(text):
        options = _TRANSLIT.get(ch, ("",))
        if ch == "е":
            start = i == 0 or text[i - 1] in "аеёиоуыэюяъь"
            options = ("ye", "e") if start else ("e",)
        parts.append(options)
    parts.append(tails)

    out: list[str] = []
    for combo in product(*parts):
        value = "".join(combo).replace("ks", "ks")
        if value not in out:
            out.append(value)
        if "ks" in value:
            alt = value.replace("ks", "x")
            if alt not in out:
                out.append(alt)
        if len(out) >= limit:
            break
    return out


def _initials(word: str) -> set[str]:
    out: set[str] = set()
    for variant in translit_variants(word):
        if not variant:
            continue
        out.add(variant[0])
        for digraph in ("zh", "kh", "ch", "sh", "yu", "ya", "ts"):
            if variant.startswith(digraph):
                out.add(digraph)
    return out


_NOT_NAME_WORDS = {"общество", "компания", "организация", "партнерство", "директор", "управляющий"}
_NAME_WORD_RE = re.compile(r"[а-яё]+(?:-[а-яё]+)*")


def is_person_name(text: str) -> bool:
    """В карточке на месте директора бывает управляющая фирма или две фамилии сразу."""
    words = (text or "").lower().split()
    return 2 <= len(words) <= 4 and all(
        _NAME_WORD_RE.fullmatch(w) and w.replace("ё", "е") not in _NOT_NAME_WORDS for w in words
    )


def split_fio(fio: str) -> tuple[str, str, str]:
    parts = (fio or "").split()
    last = parts[0] if parts else ""
    first = parts[1] if len(parts) > 1 else ""
    patr = " ".join(parts[2:]) if len(parts) > 2 else ""
    return last, first, patr


def local_matches_person(local: str, fio: str) -> bool:
    """True, если адрес похож именно на этого человека, а не на однофамильца."""
    last, first, patr = split_fio(fio)
    surnames = set(translit_variants(last.replace("-", "")))
    if not surnames or len(last) < 2:
        return False
    firsts = set(translit_variants(first)) if first else set()
    if "aleksandr" in firsts:
        firsts |= {"alexander", "alexandr"}
    fi = _initials(first) if first else set()
    pi = _initials(patr) if patr else set()

    cleaned = re.sub(r"\d+$", "", (local or "").lower())
    tokens = [t for t in re.split(r"[._-]+", cleaned) if t]
    if not tokens:
        return False

    if len(tokens) > 1:
        hit = next((t for t in tokens if t in surnames), None)
        if hit is None:
            return False
        rest = list(tokens)
        rest.remove(hit)
        allowed = firsts | fi | pi | {a + b for a in fi for b in pi}
        if not all(t in allowed for t in rest):
            return False
        # Одного отчества мало: имя или его первая буква должны сойтись.
        return not fi or any(t in firsts or t in fi or any(t == a + b for a in fi for b in pi) for t in rest)

    token = tokens[0]
    if token in surnames:
        return True
    heads = firsts | fi | {a + b for a in fi for b in pi}
    tails = fi | {a + b for a in fi for b in pi}
    for surname in surnames:
        if token.startswith(surname) and token[len(surname) :] in tails:
            return True
        if token.endswith(surname) and token[: -len(surname)] in heads:
            return True
    return False


_SURNAME_INITIALS_RE = re.compile(
    r"^[a-z]{2,}(ov|ev|in|yn|iy|yi|ky|ko|uk|ich|ova|eva|ina|yna|aya|an|ya|ikh|ykh|ik|yk|ak|ets)[a-z]{2,3}$"
)
_SURNAME_RE = re.compile(r"^[a-z]{3,}(ov|ova|ev|eva|in|ina|yn|yna|sky|skiy|skii|skaya|enko|uk|yuk|ich|yan|dze|shvili|ykh)$")


def local_style(local: str) -> str:
    """first.last / f.last / last.f / lastfm / last / short / other."""
    cleaned = re.sub(r"\d+$", "", (local or "").lower())
    tokens = [t for t in re.split(r"[._-]+", cleaned) if t]
    if not tokens or not all(t.isalpha() for t in tokens):
        return "other"
    if len(tokens) >= 2:
        if len(tokens[0]) <= 2 and len(tokens[-1]) >= 3:
            return "f.last"
        if len(tokens[-1]) <= 2 and len(tokens[0]) >= 3:
            return "last.f"
        return "first.last"
    token = tokens[0]
    if len(token) <= 4:
        return "short"
    if token in FIRST_NAMES:
        return "other"
    if _SURNAME_INITIALS_RE.match(token):
        return "lastfm"
    if _SURNAME_RE.match(token):
        return "last"
    return "other"


def name_from_local(local: str) -> str:
    """ФИО из локальной части: daria.aksenova, irina_pl, a.frolova, yanushevskaya_av."""
    from server.enricher.person_local import local_has_role_word

    if local_has_role_word(local):
        return ""
    cleaned = re.sub(r"\d+$", "", (local or "").lower())
    tokens = [t for t in re.split(r"[._\-+]+", cleaned) if t and t.isalpha()]
    if len(tokens) < 2:
        return ""
    head, tail = tokens[0], tokens[-1]
    middle = "".join(f" {t.upper()}." for t in tokens[1:-1] if len(t) <= 2)

    def title_word(w: str) -> str:
        return w.capitalize() if len(w) > 2 else w.upper()

    if head in FIRST_NAMES and len(tail) > 2:
        return f"{title_word(tail)} {title_word(head)}{middle}"
    if tail in FIRST_NAMES and len(head) > 2:
        return f"{title_word(head)} {title_word(tail)}{middle}"
    if len(head) <= 2 and len(tail) > 2:
        return f"{title_word(tail)} {head.upper()}."
    if len(tail) <= 3 and len(head) > 2:
        return f"{title_word(head)} {tail.upper()}"
    if len(head) > 3 and len(tail) > 3:
        return f"{title_word(head)} {title_word(tail)}{middle}"
    return ""


def guess_locals(fio: str, styles: list[str] | None = None, limit: int = 2, fill: bool = True) -> list[str]:
    """Самые вероятные локальные части: сначала шаблон компании, потом first.last и f.last."""
    last, first, patr = split_fio(fio)
    surname = (translit_variants(last.replace("-", "")) or [""])[0]
    given = (translit_variants(first) or [""])[0]
    if not surname:
        return []
    fi = (translit_variants(first[:1]) or [""])[0] if first else ""
    pi = (translit_variants(patr[:1]) or [""])[0] if patr else ""
    fi = "e" if fi == "ye" else fi
    pi = "e" if pi == "ye" else pi

    by_style = {
        "f.last": f"{fi}.{surname}" if fi else "",
        "first.last": f"{given}.{surname}" if given else "",
        "last": surname,
        "last.f": f"{surname}.{fi}" if fi else "",
        "firstlast": f"{given}{surname}" if given else "",
        "last.fp": f"{surname}.{fi}{pi}" if fi and pi else "",
        "lastfm": f"{surname}{fi}{pi}" if fi else "",
    }
    order = [s for s in (styles or []) if s in by_style]
    if fill:
        order += [s for s in ("first.last", "f.last", "last", "last.f", "firstlast", "last.fp") if s not in order]
    out: list[str] = []
    for style in order:
        value = by_style[style]
        if value and value not in out:
            out.append(value)
    return out[:limit]
