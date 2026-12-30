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
from server.enricher.domains import brands_related, is_directory_site, is_public_mail, registrable
from server.enricher.egrul import get_company
from server.enricher.emails import Email, classify_emails, mail_domain, pick_general
from server.enricher.logutil import job_logger, setup_enrich_logger
from server.enricher.names import guess_locals, is_person_name, local_matches_person, name_from_local
from server.enricher.output import catch_all_company_note, lpr_score, write_csv, write_xlsx
from server.enricher.remote import RemoteVerifier
from server.enricher.sbis import Record, clean_phones, company_sites, format_money, main_phone, money_mln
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


def mail_fallback_hosts(emails: list[Email], tried: list[str], company_name: str) -> list[str]:
    """Корпоративные домены из почты, если сайт из файла не открылся."""
    tried_roots = {registrable(host) for host in tried if host}
    found: list[str] = []
    for email in emails:
        if email.klass not in "AB" or is_public_mail(email.domain) or is_directory_site(email.domain):
            continue
        host = registrable(email.domain)
        if not host or host in tried_roots or host in found:
            continue
        found.append(host)
    words = [w for w in (company_name or "").lower().replace('"', " ").split() if len(w) >= 4]

    def related(host: str) -> bool:
        if any(brands_related(host, old) for old in tried):
            return True
        token = host.split(".")[0]
        return any(token in word or word in token for word in words if len(token) >= 4)

    found.sort(key=lambda host: (0 if related(host) else 1, host))
    return found[:2]


def reoon_pick(contacts: dict[str, dict[str, Any]], limit: int, include_sbis: bool) -> set[str]:
    """Кого проверять через Reoon: сначала догадки директора, потом остальные ЛПР по баллу."""
    cap = max(1, min(20, int(limit or 5)))
    directors: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for row in contacts.values():
        domain = (row.get("email") or "").split("@")[-1]
        if is_public_mail(domain):
            continue
        if row.get("klass") == "guessed" and "директор" in str(row.get("note") or "").lower():
            directors.append(row)
        elif row.get("klass") == "guessed" or row.get("source") == "site":
            rest.append(row)
        elif include_sbis and row.get("klass") == "A" and row.get("source") == "sbis":
            rest.append(row)
    directors.sort(key=lambda row: row.get("email") or "")
    rest.sort(key=lambda row: (-lpr_score(row), row.get("email") or ""))
    picked: list[str] = []
    for row in directors + rest:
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


def _digits_phone(raw: str) -> str:
    got = clean_phones(raw)
    return got[0][0] if got else ""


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
        if not found.pages_ok:
            for extra in mail_fallback_hosts(emails, candidates, name):
                found = await find_people(extra, options.http_timeout, proxy_dead=options.zenrows)
                notes.append(f"сайт фолбэк: {extra} (из email)")
                if found.note and not found.pages_ok:
                    notes.append(f"{extra}: {found.note}")
                if found.pages_ok:
                    site = extra
                    break
    crawl_domain = site or ("" if is_public_mail(domain) else domain)
    stage("site")

    company_phone = main_phone(clean_phones(record.phones_raw))
    title = name or record.inn or record.key
    contacts: dict[str, dict[str, Any]] = {}

    def add(address: str, *, klass: str, source: str, fio: str = "", position: str = "", phone: str = "", note: str = ""):
        contacts[address] = {
            "inn": record.inn, "company": title, "fio": fio, "position": position, "email": address,
            "klass": klass, "status": "", "phone": phone or company_phone, "source": source, "note": note,
        }

    for email in emails:
        if email.klass == "A":
            add(email.address, klass="A", source="sbis", fio=name_from_local(email.local), note=email.note)
        elif email.klass == "B":
            add(email.address, klass="B", source="sbis", note=email.note)

    for person in found.people:
        if not person.email:
            continue
        if person.email not in contacts:
            checked = classify_emails(person.email, site_domains=sites or [crawl_domain], company_name=name)
            if not checked or checked[0].klass not in "AB":
                continue
            add(person.email, klass=checked[0].klass, source="site")
        contacts[person.email].update(
            fio=person.fio, position=person.position, phone=_digits_phone(person.phone) or company_phone
        )

    targets: list[tuple[str, str, str]] = []
    if director:
        mine = [a for a, c in contacts.items() if c["klass"] == "A" and local_matches_person(a.split("@")[0], director)]
        public = [e for e in emails if e.klass == "C" and local_matches_person(e.local, director)]
        for address in mine:
            contacts[address].update(fio=director, position="Руководитель", note="директор: почта найдена в выгрузке")
        if mine:
            notes.append("директор: почта найдена в выгрузке")
        else:
            targets.append((director, "Руководитель", "директор: адрес подобран по шаблону"))
            if public:
                notes.append("у директора есть только личный ящик, в ЛПР не берём")
    for person in found.people:
        if not person.email and person.fio.split()[0] != (director.split() or [""])[0]:
            targets.append((person.fio, person.position, "сотрудник с сайта: адрес подобран по шаблону"))

    guesses: dict[str, list[str]] = {}
    if options.guess and domain and not is_public_mail(domain):
        in_file = {e.address for e in emails}
        for fio, position, note in targets[:6]:
            # Одно правило на всех: имя.фамилия и буква.фамилия.
            for local in guess_locals(fio, ["first.last", "f.last"]):
                address = f"{local}@{domain}"
                # Уже найденный или отброшенный адрес из выгрузки догадкой не дублируем.
                if address in contacts or address in in_file:
                    continue
                add(address, klass="guessed", source="guessed", fio=fio, position=position, note=note)
                guesses.setdefault(fio, []).append(address)

    rejected = [
        {"inn": record.inn, "company": title, "email": e.address, "klass": e.klass, "reason": e.note}
        for e in emails
        if e.klass in "CD"
    ]

    to_check = [a for a, c in contacts.items() if c["klass"] in {"A", "guessed"}]
    if to_check:
        statuses = await verify_addresses(
            to_check,
            inn=record.inn or record.key,
            use_smtp=options.smtp and smtp_ok,
            hunter=hunter if options.smtp else None,
            reoon=reoon if options.smtp else None,
            remote=remote,
            # Платим только за догадки: адреса из выгрузки и с сайта кто-то уже записал.
            hunter_for=reoon_pick(contacts, options.reoon_n, options.reoon_sbis),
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
    catch_all = catch_all_company_note(rows)
    if catch_all and catch_all not in notes:
        notes.append(catch_all)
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
        "personal_count": sum(1 for c in rows if c["klass"] == "A"),
        "guessed_count": sum(1 for c in rows if c["klass"] == "guessed"),
        "verified_count": sum(1 for c in rows if c["status"] == "verified"),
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
    write_xlsx(
        path,
        db.iter_enrich_rows(job_id, "company"),
        db.iter_enrich_rows(job_id, "contacts"),
        db.iter_enrich_rows(job_id, "rejected"),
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

    sem = asyncio.Semaphore(options.concurrency)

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
            stages["verified_n"] = stages.get("verified_n", 0) + int(company.get("verified_count") or 0)
            note = company.get("note") or ""
            line = f"{done}/{total} · {label} · личных почт {company.get('personal_count', 0)}"
            if note:
                line += f" · {note[:80]}"
            level = _level(note)
            logs.append(f"{level} · {line}")
            log.log(level, line)
            save(force=False)

    await asyncio.gather(*[one(i, r) for i, r in enumerate(records) if i not in finished])

    if remote and remote.stopped:
        logs.append(f"WARNING · {remote.stopped}")
    if reoon and (reoon.used or reoon.cached):
        line = f"INFO · Reoon: запросов {reoon.used}, из кэша {reoon.cached}, кредитов потрачено ~{reoon.credits}"
        if reoon.stopped:
            line += f" ({reoon.stopped})"
        logs.append(line)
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
