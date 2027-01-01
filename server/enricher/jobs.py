"""Конвейер по компании: файл → почта → сайт → валидация.

Каждая готовая компания сразу пишется в базу. После перезапуска сервера задача
продолжается с того, чего в базе ещё нет.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from dataclasses import asdict, dataclass
from typing import Any

from loguru import logger

from server.config import ENRICH_CONCURRENCY, ENRICH_DIR
from server.db import db
from server.enricher.domains import (
    brand,
    brands_related,
    is_directory_site,
    is_public_mail,
    is_regional_zone,
    registrable,
)
from server.enricher.egrul import get_company
from server.enricher.emails import (
    Email,
    classify_emails,
    company_styles,
    email_equiv_key,
    mail_domain,
    pick_general,
)
from server.enricher.logutil import job_logger, setup_enrich_logger
from server.enricher.names import guess_locals, is_person_name, local_matches_person, name_from_local, translit_variants
from server.enricher.lpr_person import annotate_lpr_duplicates
from server.enricher.output import (
    catch_all_company_note,
    count_personal_corporate,
    domain_checkability,
    enrich_row_identity,
    lpr_score,
    normalize_name_source,
    ready_contacts,
    ready_from_top_lpr,
    status_split,
    top_lpr,
    write_csv,
    write_xlsx,
)
from server.enricher.remote import RemoteVerifier
from server.enricher.person_local import branch_filial_count
from server.enricher.sbis import (
    Record,
    company_phone_text,
    company_sites,
    format_money,
    foundation_year_from_ogrn,
    jubilee_years_2027,
    money_mln,
    passes_jubilee_filter,
    phone_export,
)
from server.enricher.verify import HunterBudget, ReoonBudget, smtp_port_open, verify_addresses
from server.enricher.website import SiteResult, find_people

MAX_RESUMES = 3

# Идущие задачи: True — работаем, False — попросили остановиться.
_running: dict[str, bool] = {}
_tasks: set[asyncio.Task] = set()


@dataclass
class Options:
    use_file_site: bool = True
    guess: bool = True
    smtp: bool = True
    site_people: bool = True
    zenrows: bool = False
    min_revenue_mln: float = 50.0
    concurrency: int = ENRICH_CONCURRENCY
    http_timeout: float = 10.0
    reoon_n: int = 5
    reoon_sbis: bool = False
    jubilee_2027: bool = False
    lpr_dedup_by_person: bool = True


def _company_tokens(company_name: str) -> set[str]:
    out: set[str] = set()
    for word in (company_name or "").replace('"', " ").split():
        clean = "".join(ch for ch in word.lower() if ch.isalpha())
        if len(clean) < 4:
            continue
        out.add(clean)
        out.update(translit_variants(clean, limit=8))
    return {w for w in out if len(w) >= 4}


def _brand_matches_company(host: str, company_name: str, tried: list[str]) -> bool:
    if any(brands_related(host, old) for old in tried if old):
        return True
    token = brand(host)
    if len(token) < 4:
        return False
    return any(token in word or word in token for word in _company_tokens(company_name))


def mail_fallback_hosts(emails: list[Email], tried: list[str], company_name: str) -> list[str]:
    """Корпоративные домены из почты, если сайт из файла не открылся."""
    tried_roots = {registrable(host) for host in tried if host}
    rejected = {registrable(email.domain) for email in emails if email.klass == "C"}
    counts: dict[str, int] = {}
    found: list[str] = []
    for email in emails:
        if email.klass not in "AB" or is_public_mail(email.domain) or is_directory_site(email.domain):
            continue
        host = registrable(email.domain)
        if not host:
            continue
        counts[host] = counts.get(host, 0) + 1
        if host in tried_roots or host in found or host in rejected:
            continue
        found.append(host)
    majority = max(counts, key=counts.get) if counts else ""

    def allowed(host: str) -> bool:
        named = _brand_matches_company(host, company_name, tried)
        if is_regional_zone(host) and not named:
            return False
        if host in rejected:
            return False
        return named or host == majority

    kept = [host for host in found if allowed(host)]
    kept.sort(key=lambda host: (0 if _brand_matches_company(host, company_name, tried) else 1, host))
    return kept[:2]


def _contact_catch_all(row: dict[str, Any]) -> bool:
    note = str(row.get("note") or "").lower()
    return "принимает любые" in note or "catch-all" in note


def reoon_pick(
    contacts: dict[str, dict[str, Any]],
    limit: int,
    *,
    catch_all_company: bool = False,
    include_sbis: bool = False,
    reoon: ReoonBudget | None = None,
) -> set[str]:
    """Reoon: подбор-директора, затем целевые должности (группы 1–2), до N на компанию."""
    from server.enricher.positions import is_director_guess_row, reoon_position_group

    if catch_all_company:
        return set()
    cap = max(1, min(5, int(limit or 5)))
    queue: list[tuple[int, dict[str, Any]]] = []
    for row in contacts.values():
        domain = (row.get("email") or "").split("@")[-1]
        if is_public_mail(domain) or _contact_catch_all(row):
            continue
        if row.get("klass") not in {"A", "guessed"}:
            continue
        if is_director_guess_row(row):
            queue.append((0, row))
        else:
            grp = reoon_position_group(row.get("position") or "")
            if grp == 1:
                queue.append((1, row))
            elif grp == 2:
                queue.append((2, row))
    queue.sort(
        key=lambda item: (
            item[0],
            0 if (item[1].get("email") or "").split("@")[0].count(".") else 1,
            item[1].get("email") or "",
        )
    )
    picked: list[str] = []
    for prio, row in queue:
        email = row.get("email") or ""
        if not email or email in picked:
            continue
        picked.append(email)
        if reoon:
            if prio == 0:
                reoon.directors_checked += 1
            else:
                reoon.positions_checked += 1
        if len(picked) >= cap:
            break
    if include_sbis and len(picked) < cap:
        from server.enricher.output import lpr_score
        from server.enricher.person_local import is_person_local

        sbis_rows = [
            row
            for row in contacts.values()
            if row.get("klass") == "A"
            and row.get("status") == "mx_ok"
            and not is_public_mail((row.get("email") or "").split("@")[-1])
            and not _contact_catch_all(row)
            and ((row.get("fio") or "").strip() or is_person_local((row.get("email") or "").split("@")[0]))
        ]
        sbis_rows.sort(key=lambda row: (-lpr_score(row), row.get("email") or ""))
        for row in sbis_rows:
            email = row.get("email") or ""
            if email and email not in picked:
                picked.append(email)
            if len(picked) >= cap:
                break
    return set(picked)


def moscow_finish(iso: str) -> tuple[str, str]:
    """Время конца по Москве: для экрана и для имени файла."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if not iso:
        return "", ""
    moment = datetime.fromisoformat(iso)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo("UTC"))
    local = moment.astimezone(ZoneInfo("Europe/Moscow"))
    return local.strftime("%d.%m.%Y, %H:%M"), local.strftime("%Y-%m-%d_%H%M")


def filter_by_revenue(records: list[Record], min_mln: float) -> tuple[list[Record], int]:
    """Без выручки в файле компанию оставляем: судить не по чему."""
    kept = [r for r in records if r.revenue is None or r.revenue >= min_mln * 1_000_000]
    return kept, len(records) - len(kept)


def filter_by_jubilee(records: list[Record], enabled: bool) -> tuple[list[Record], int]:
    if not enabled:
        return records, 0
    kept = [r for r in records if passes_jubilee_filter(r.ogrn)]
    return kept, len(records) - len(kept)


def _digits_phone(raw: str) -> str:
    return phone_export(raw) if (raw or "").strip() else ""


async def process_record(
    record: Record, options: Options, *, smtp_ok: bool, log, stage, hunter: HunterBudget | None = None,
    reoon: ReoonBudget | None = None, remote: RemoteVerifier | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    stage("file")
    notes = list(record.notes)
    name = record.name
    director = record.director
    sites = (
        company_sites(record.sites_raw, name=name, emails_raw=record.emails_raw) if options.use_file_site else []
    )
    emails = classify_emails(record.emails_raw, site_domains=sites, company_name=name)
    # Карточка из открытых реестров — только когда файл не дал сайта или директора.
    no_domain = not sites and not mail_domain(emails)
    no_director = not director and not record.manager_company
    if record.inn and (no_domain or no_director):
        card = await get_company(record.inn)
        name = name or card.name
        if not record.manager_company and is_person_name(card.ceo_name):
            director = director or card.ceo_name
        if card.website and not sites:
            sites = [card.website]
            emails = classify_emails(record.emails_raw, site_domains=sites, company_name=name)
        notes.append("часть данных из открытой карточки")
    stage("mail")

    domain = mail_domain(emails)
    site = sites[0] if sites else ""
    # Первый адрес в файле бывает мёртвым: тогда берём следующий, не больше трёх.
    candidates = list(dict.fromkeys(sites or ([domain] if domain and not is_public_mail(domain) else [])))

    found = SiteResult()
    if options.site_people and candidates:
        for candidate in candidates[:3]:
            found = await find_people(candidate, options.http_timeout, proxy_dead=options.zenrows)
            if found.note:
                notes.append(f"{candidate}: {found.note}")
            if found.pages_ok:
                site = candidate
                break
        fallback_opened = False
        fallbacks = mail_fallback_hosts(emails, candidates, name) if not found.pages_ok else []
        if not found.pages_ok:
            for extra in fallbacks:
                found = await find_people(extra, options.http_timeout, proxy_dead=options.zenrows)
                notes.append(f"сайт фолбэк: {extra} (из email)")
                if found.note and not found.pages_ok:
                    notes.append(f"{extra}: {found.note}")
                if found.pages_ok:
                    site = extra
                    fallback_opened = True
                    break
            if not fallback_opened:
                site = ""
    else:
        fallback_opened = False
        fallbacks = []
    crawl_domain = site or ("" if is_public_mail(domain) else domain)
    stage("site")

    company_phone = company_phone_text(record.phones_raw)
    title = name or record.inn or record.key
    contacts: dict[str, dict[str, Any]] = {}

    def add(
        address: str,
        *,
        klass: str,
        source: str,
        fio: str = "",
        position: str = "",
        phone: str = "",
        note: str = "",
        fio_from_email: str = "нет",
    ):
        ph = phone or company_phone
        contacts[address] = {
            "inn": record.inn, "company": title, "fio": fio, "position": position, "email": address,
            "klass": klass, "status": "", "phone": ph, "source": source, "fio_from_email": fio_from_email,
            "note": note,
        }

    for email in emails:
        if email.klass == "A":
            fio = name_from_local(email.local)
            ffe = "да" if fio else "нет"
            note = email.note or "email из выгрузки СБИС"
            add(email.address, klass="A", source="sbis", fio=fio, note=note, fio_from_email=ffe)
        elif email.klass == "B":
            add(email.address, klass="B", source="sbis", note=email.note)

    for person in found.people:
        if not person.email:
            continue
        if person.email not in contacts:
            checked = classify_emails(person.email, site_domains=sites or [crawl_domain], company_name=name)
            if not checked or checked[0].klass not in "AB":
                continue
            add(person.email, klass=checked[0].klass, source="site", note="email с сайта")
        site_phone = _digits_phone(person.phone)
        contacts[person.email].update(
            fio=person.fio,
            position=person.position,
            phone=site_phone or company_phone,
            note=contacts[person.email].get("note") or "email с сайта",
        )

    targets: list[tuple[str, str, str, str]] = []
    if director:
        mine = [a for a, c in contacts.items() if c["klass"] == "A" and local_matches_person(a.split("@")[0], director)]
        public = [e for e in emails if e.klass == "C" and local_matches_person(e.local, director)]
        for address in mine:
            contacts[address].update(
                fio=director,
                position="Руководитель",
                source="sbis",
                fio_from_email="нет",
                note="email найден в выгрузке",
            )
        if mine:
            notes.append("директор: почта найдена в выгрузке")
        else:
            targets.append((director, "Руководитель", "email по шаблону (имя из СБИС)", "sbis"))
            if public:
                notes.append("у директора есть только личный ящик, в ЛПР не берём")
    for person in found.people:
        if not person.email and person.fio.split()[0] != (director.split() or [""])[0]:
            targets.append((person.fio, person.position, "email по шаблону (имя с сайта)", "site"))

    guesses: dict[str, list[str]] = {}
    skip_guess = "домен не определён, guessed пропущен" in notes
    guess_domain = domain
    if guess_domain and is_regional_zone(guess_domain) and not _brand_matches_company(guess_domain, name, sites):
        guess_domain = ""
        if "домен не определён, guessed пропущен" not in notes:
            notes.append("домен не определён, guessed пропущен")
            skip_guess = True
    if options.guess and guess_domain and not is_public_mail(guess_domain) and not skip_guess:
        in_file = {e.address for e in emails}
        file_by_key = {email_equiv_key(e.address): e.address for e in emails}
        contact_by_key = {email_equiv_key(addr): addr for addr in contacts}
        styles: list[str] = []
        for style in company_styles(emails) + ["first.last", "f.last"]:
            if style not in styles:
                styles.append(style)
        for fio, position, note, name_src in targets[:6]:
            for local in guess_locals(fio, ["first.last", "f.last"], limit=2, fill=False):
                address = f"{local}@{guess_domain}"
                key = email_equiv_key(address)
                if key in contact_by_key:
                    continue
                if key in file_by_key or address in contacts or address in in_file:
                    real = file_by_key.get(key, address)
                    if real in contacts and name_src == "sbis" and position == "Руководитель" and fio == director:
                        contacts[real].update(
                            fio=director,
                            position="Руководитель",
                            source="sbis",
                            fio_from_email="нет",
                            note="email найден в выгрузке",
                        )
                        if "директор: почта найдена в выгрузке" not in notes:
                            notes.append("директор: почта найдена в выгрузке")
                    continue
                add(address, klass="guessed", source=name_src, fio=fio, position=position, note=note)
                contact_by_key[key] = address
                guesses.setdefault(fio, []).append(address)

    rejected = [
        {"inn": record.inn, "company": title, "email": e.address, "klass": e.klass, "reason": e.note}
        for e in emails
        if e.klass in "CD"
    ]

    to_check = [a for a, c in contacts.items() if c["klass"] in {"A", "guessed"}]
    pre_catch_all = domain_checkability(list(contacts.values())) == "catch-all"
    if to_check:
        statuses = await verify_addresses(
            to_check,
            inn=record.inn or record.key,
            use_smtp=options.smtp and smtp_ok,
            hunter=hunter if options.smtp else None,
            reoon=reoon if options.smtp else None,
            remote=remote,
            hunter_for=reoon_pick(
                contacts,
                options.reoon_n,
                catch_all_company=pre_catch_all,
                include_sbis=options.reoon_sbis,
                reoon=reoon if options.smtp else None,
            ),
        )
        for address, (status, why) in statuses.items():
            if status == "blocked":
                rejected.append(
                    {"inn": record.inn, "company": title, "email": address, "klass": "guessed", "reason": why}
                )
                contacts.pop(address, None)
                continue
            contacts[address]["status"] = status
            if why:
                contacts[address]["note"] = "; ".join(p for p in (contacts[address]["note"], why) if p)
    # Оба варианта оставляем. На catch-all ящик не проверить — так и пишем.
    for address, row in contacts.items():
        if row.get("klass") == "guessed" and row.get("status") == "risky" and "принимает любые" in (row.get("note") or ""):
            if "не проверяемо" not in row["note"]:
                row["note"] = f"{row['note']}; не проверяемо"
    stage("check")

    rows = list(contacts.values())
    for row in rows:
        enrich_row_identity(row)
        normalize_name_source(row)
    branch_n = branch_filial_count(emails)
    if branch_n >= 6:
        fio_n = sum(1 for c in rows if (c.get("fio") or "").strip())
        head = f"сеть филиалов: {branch_n} адресов-топонимов"
        notes.append(f"{head}; личных контактов с ФИО: {fio_n}" if fio_n else f"{head}; личных контактов в выгрузке нет")
    catch_all = catch_all_company_note(rows)
    if catch_all and catch_all not in notes:
        notes.append(catch_all)
    annotate_lpr_duplicates(
        rows,
        company_row={"inn": record.inn, "site": site},
        dedup_by_person=options.lpr_dedup_by_person,
    )
    top_preview = top_lpr(
        rows,
        dedup_by_person=options.lpr_dedup_by_person,
        companies=[{"inn": record.inn, "site": site}],
    )
    ready_people, _, _ = ready_from_top_lpr(top_preview)
    company = {
        "inn": record.inn,
        "name": title,
        "site": site,
        "revenue_mln": money_mln(record.revenue),
        "revenue_text": format_money(record.revenue),
        "staff": record.staff,
        "director": director,
        "general_email": pick_general(emails) or next((c["email"] for c in rows if c["klass"] == "B"), ""),
        "phone": company_phone,
        "foundation_year": foundation_year_from_ogrn(record.ogrn) or "",
        "jubilee_2027": jubilee_years_2027(record.ogrn) or "",
        "personal_count": count_personal_corporate(rows),
        "guessed_count": sum(1 for c in rows if c["klass"] == "guessed"),
        "verified_count": sum(1 for c in rows if c["status"] == "verified"),
        "ready_count": ready_people if options.lpr_dedup_by_person else ready_contacts(rows, catch_all=bool(catch_all)),
        "domain_check": domain_checkability(rows),
        "note": "; ".join(notes),
        "site_state": "open" if found.pages_ok else (
            "closed" if "закрыт" in found.note else "dead" if found.note else "none"
        ),
    }
    log.info(
        "{} — {}: личных {}, подобрано {}, отброшено {}, людей с сайта {}",
        record.key, title, company["personal_count"], company["guessed_count"], len(rejected), len(found.people),
    )
    return company, rows, rejected


def _level(note: str) -> str:
    """Уровень строки в логе на экране: сбой компании, беда с сайтом или обычный ход."""
    if note.startswith("ошибка:"):
        return "ERROR"
    if any(mark in note for mark in ("не открылся", "отдаёт ошибки", "слишком долго", "не помог", "закрыт для робота", "чужой адрес", "сайт:")):
        return "WARNING"
    return "INFO"


def _write_files(job_id: str) -> str:
    ENRICH_DIR.mkdir(parents=True, exist_ok=True)
    path = ENRICH_DIR / f"{job_id}.xlsx"
    opts = Options(**(db.get_enrich_input(job_id) or {}).get("options", {}))
    write_xlsx(
        path,
        db.iter_enrich_rows(job_id, "company"),
        db.iter_enrich_rows(job_id, "contacts"),
        db.iter_enrich_rows(job_id, "rejected"),
        lpr_dedup_by_person=getattr(opts, "lpr_dedup_by_person", True),
    )
    write_csv(ENRICH_DIR / f"{job_id}.csv", db.iter_enrich_rows(job_id, "contacts"))
    return str(path)


async def _work(job_id: str) -> None:
    job = db.get_enrich_job(job_id)
    data = db.get_enrich_input(job_id)
    if not job or not data:
        raise RuntimeError("не сохранились входные данные задачи")
    records = [Record(**item) for item in data["records"]]
    options = Options(**data["options"])
    log = job_logger(job_id)

    finished = db.enrich_done_indexes(job_id)
    total = len(records)
    done = len(finished)
    logs = job["logs"]
    logs.append(f"INFO · Продолжаю: готово {done} из {total}" if done else f"INFO · Старт: компаний — {total}")
    stages = {name: done for name in ("file", "mail", "site", "check")}

    saved_at = 0.0

    def save(force: bool = True) -> None:
        nonlocal saved_at
        # Экран спрашивает раз в две секунды, чаще раза в секунду писать незачем.
        if force or time.monotonic() - saved_at >= 1:
            saved_at = time.monotonic()
            db.update_enrich_job(job_id, done=done, stages=stages, logs=logs[-80:])

    def stage(name: str) -> None:
        stages[name] += 1
        save(force=False)

    db.update_enrich_job(job_id, status="running")
    save()
    smtp_ok = False
    hunter = None
    reoon = None
    remote = None
    if options.smtp:
        own = RemoteVerifier()
        if own:
            problem = await own.problem()
            if problem:
                logs.append(f"WARNING · Сервер проверки ящиков: {problem}")
            else:
                remote, smtp_ok = own, True
                logs.append("INFO · Ящики проверяю через отдельный сервер")
        if not remote:
            smtp_ok = await asyncio.to_thread(smtp_port_open)
            logs.append(
                "INFO · Порт 25 открыт: проверяю сами ящики"
                if smtp_ok
                else "WARNING · Порт 25 на этом сервере закрыт: ящики не проверяю, только домены (статус mx_ok)"
            )
        hunter = HunterBudget()
        if hunter.left:
            logs.append(f"INFO · Hunter подключён: проверит до {hunter.left} подобранных адресов")
        else:
            hunter = None
        reoon = ReoonBudget()
        if reoon.left and not (remote and smtp_ok):
            logs.append(f"INFO · Reoon подключён: проверит до {reoon.left} подобранных адресов")
        else:
            reoon = None
        stages["check_kind"] = 1 if smtp_ok else 0
    save()

    started = time.monotonic()
    from server.enricher.verify import mx_stats

    mx_stats.reset()
    workers = max(1, min(15, int(options.concurrency or 10)))
    sem = asyncio.Semaphore(workers)

    async def one(index: int, record: Record) -> None:
        nonlocal done
        async with sem:
            if not _running.get(job_id):
                return
            label = record.name or record.inn or record.key
            try:
                company, contacts, rejected = await process_record(
                    record, options, smtp_ok=smtp_ok, log=log, stage=stage, hunter=hunter, reoon=reoon, remote=remote
                )
            except Exception as exc:
                log.exception("{} — пропущена из-за сбоя: {}", record.key, exc)
                company, contacts, rejected = {"inn": record.inn, "name": label, "note": f"ошибка: {exc}"}, [], []
            db.add_enrich_row(job_id, index, company, contacts, rejected)
            done += 1
            state = company.get("site_state")
            if state in {"open", "closed", "dead"}:
                stages[f"site_{state}"] = stages.get(f"site_{state}", 0) + 1
            split = status_split(contacts)
            stages["verified_n"] = stages.get("verified_n", 0) + split["verified"]
            stages["catch_n"] = stages.get("catch_n", 0) + split["catch_all"]
            stages["unknown_n"] = stages.get("unknown_n", 0) + split["unknown"]
            stages["invalid_n"] = stages.get("invalid_n", 0) + split["invalid"]
            stages["mx_n"] = stages.get("mx_n", 0) + split["mx_only"]
            note = company.get("note") or ""
            line = f"{done}/{total} · {label} · личных почт {company.get('personal_count', 0)}"
            if note:
                line += f" · {note[:80]}"
            level = _level(note)
            logs.append(f"{level} · {line}")
            log.log(level, line)
            save(force=False)

    await asyncio.gather(*[one(i, r) for i, r in enumerate(records) if i not in finished])

    split = status_split(db.iter_enrich_rows(job_id, "contacts"))
    stages["verified_n"] = split["verified"]
    stages["catch_n"] = split["catch_all"]
    stages["unknown_n"] = split["unknown"]
    stages["invalid_n"] = split["invalid"]
    stages["mx_n"] = split["mx_only"]

    if remote and remote.stopped:
        logs.append(f"WARNING · {remote.stopped}")
    if reoon:
        line = (
            f"INFO · Reoon: запросов {reoon.used}, из кэша {reoon.cached}, кредитов потрачено ~{reoon.credits}; "
            f"проверено директоров {reoon.directors_checked}, должностей {reoon.positions_checked}"
        )
        if reoon.stopped:
            line += f" ({reoon.stopped})"
        logs.append(line)
    logs.append(f"INFO · MX: из кэша {mx_stats.cached}, запросов {mx_stats.looked}")
    elapsed = max(1, int(time.monotonic() - started))
    per_thousand = int(elapsed * 1000 / max(1, total))
    logs.append(f"INFO · Время: {elapsed} сек на {total} компаний, ~{per_thousand} сек на 1000 (экстраполяция)")
    if hunter and hunter.used:
        logs.append(f"INFO · Проверено через Hunter: {hunter.used}" + (f" ({hunter.stopped})" if hunter.stopped else ""))
    logs.append("INFO · Собираю файл…")
    save()
    out_path = await asyncio.to_thread(_write_files, job_id)
    status = "done" if _running.get(job_id) else "stopped"
    finished_at = datetime.now(timezone.utc).isoformat()
    shown, _stamp = moscow_finish(finished_at)
    logs[-1] = (
        f"INFO · Готово, файл можно скачать · {shown} по Москве"
        if status == "done"
        else f"WARNING · Остановлено, в файле то, что успели · {shown} по Москве"
    )
    db.update_enrich_job(job_id, status=status, output_path=out_path, logs=logs[-80:], finished_at=finished_at)
    log.info("задача {}: {}", job_id, status)


async def run_job(job_id: str) -> None:
    log_path, sink = setup_enrich_logger(job_id)
    db.update_enrich_job(job_id, log_path=str(log_path))
    try:
        # Всё, что пишут в лог проверка почты и обход сайтов, попадает в файл этой задачи.
        with logger.contextualize(job_id=job_id):
            await _work(job_id)
    except Exception as exc:
        job_logger(job_id).exception("задача {} упала: {}", job_id, exc)
        db.update_enrich_job(job_id, status="error", error=str(exc))
    finally:
        _running.pop(job_id, None)
        logger.remove(sink)


def _launch(job_id: str) -> None:
    _running[job_id] = True
    task = asyncio.create_task(run_job(job_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def start_job(records: list[Record], *, options: Options, warnings: list[str] | None = None) -> dict[str, Any]:
    warnings = list(warnings or [])
    records, skipped = filter_by_revenue(records, options.min_revenue_mln)
    if skipped:
        warnings.append(f"Пропущено по выручке меньше {options.min_revenue_mln:g} млн ₽: {skipped}")
    records, jub_skip = filter_by_jubilee(records, options.jubilee_2027)
    if jub_skip:
        warnings.append(f"Пропущено по юбилею 2027 (не 10/15/20/25/30/35/40/50 лет): {jub_skip}")
    if not records:
        raise ValueError(warnings[-1] if warnings else "Нет компаний для обработки")
    job_id = uuid.uuid4().hex[:12]
    db.create_enrich_job(
        job_id,
        inns=[r.inn or r.key for r in records],
        warnings=warnings,
        input_data={"records": [asdict(r) for r in records], "options": asdict(options)},
    )
    _launch(job_id)
    return {"job_id": job_id, "total": len(records), "warnings": warnings}


def resume_job(job_id: str) -> None:
    """Продолжить остановленную или упавшую задачу с непройденных компаний."""
    if job_id in _running:
        raise ValueError("Задача уже идёт")
    if not db.get_enrich_input(job_id):
        raise ValueError("Эту задачу продолжить нельзя, загрузите файл заново")
    db.update_enrich_job(job_id, status="pending", error="")
    _launch(job_id)


def resume_interrupted() -> None:
    """При старте сервера: то, что прервал перезапуск, продолжается само."""
    for job_id, resumes in db.unfinished_enrich_jobs():
        if resumes >= MAX_RESUMES or not db.get_enrich_input(job_id):
            db.update_enrich_job(job_id, status="error", error="Сервер перезапустился во время обработки")
            continue
        db.set_enrich_resumes(job_id, resumes + 1)
        _launch(job_id)


def stop_job(job_id: str) -> None:
    if job_id in _running:
        _running[job_id] = False
