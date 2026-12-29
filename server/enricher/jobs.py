"""Конвейер по компании: файл → почта → сайт → валидация."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any

from server.config import ENRICH_CONCURRENCY, ENRICH_DIR
from server.db import db
from server.enricher.domains import is_public_mail
from server.enricher.egrul import get_company
from server.enricher.emails import Email, classify_emails, company_styles, mail_domain, pick_general
from server.enricher.logutil import job_logger, setup_enrich_logger
from server.enricher.names import guess_locals, local_matches_person, name_from_local
from server.enricher.output import save_results
from server.enricher.sbis import Record, clean_phones, company_sites, format_money, main_phone, money_mln
from server.enricher.verify import smtp_port_open, verify_addresses
from server.enricher.website import SiteResult, find_people

_running: dict[str, bool] = {}
_payload: dict[str, tuple[list[Record], "Options"]] = {}


@dataclass
class Options:
    use_file_site: bool = True
    guess: bool = True
    smtp: bool = True
    site_people: bool = True
    min_revenue_mln: float = 50.0


def filter_by_revenue(records: list[Record], min_mln: float) -> tuple[list[Record], int]:
    """Без выручки в файле компанию оставляем: судить не по чему."""
    kept = [r for r in records if r.revenue is None or r.revenue >= min_mln * 1_000_000]
    return kept, len(records) - len(kept)


def _digits_phone(raw: str) -> str:
    got = clean_phones(raw)
    return got[0][0] if got else ""


async def process_record(
    record: Record, options: Options, *, smtp_ok: bool, log, stage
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
        director = director or ("" if record.manager_company else card.ceo_name)
        if card.website and not sites:
            sites = [card.website]
            emails = classify_emails(record.emails_raw, site_domains=sites, company_name=name)
        notes.append("часть данных из открытой карточки")
    stage("mail")

    domain = mail_domain(emails)
    site = sites[0] if sites else ""
    crawl_domain = site or ("" if is_public_mail(domain) else domain)

    found = SiteResult()
    if options.site_people and crawl_domain:
        found = await find_people(crawl_domain)
        if found.note:
            notes.append(found.note)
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
        styles = company_styles(emails)
        for fio, position, note in targets[:6]:
            for local in guess_locals(fio, styles):
                address = f"{local}@{domain}"
                if address in contacts:
                    continue
                add(address, klass="guessed", source="guessed", fio=fio, position=position, note=note)
                guesses.setdefault(fio, []).append(address)

    to_check = [a for a, c in contacts.items() if c["klass"] in {"A", "guessed"}]
    if to_check:
        statuses = await verify_addresses(to_check, inn=record.inn or record.key, use_smtp=options.smtp and smtp_ok)
        for address, (status, why) in statuses.items():
            contacts[address]["status"] = status
            if why:
                contacts[address]["note"] = "; ".join(p for p in (contacts[address]["note"], why) if p)
    # Подтвердился один вариант или сервер отверг адрес — лишние догадки не нужны.
    for addresses in guesses.values():
        confirmed = [a for a in addresses if contacts[a]["status"] == "verified"]
        for address in addresses:
            if (confirmed and address not in confirmed) or contacts[address]["status"] == "invalid":
                contacts.pop(address, None)
    stage("check")

    rows = list(contacts.values())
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
        "verified_count": sum(1 for c in rows if c["status"] == "verified"),
        "note": "; ".join(notes),
    }
    rejected = [
        {"inn": record.inn, "company": title, "email": e.address, "klass": e.klass, "reason": e.note}
        for e in emails
        if e.klass in "CD"
    ]
    log.info(
        "{} — {}: личных {}, подобрано {}, отброшено {}, людей с сайта {}",
        record.key, title, company["personal_count"],
        sum(1 for c in rows if c["klass"] == "guessed"), len(rejected), len(found.people),
    )
    return company, rows, rejected


async def run_job(job_id: str) -> None:
    payload = _payload.pop(job_id, None)
    if not payload:
        return
    records, options = payload
    log_path = setup_enrich_logger(job_id)
    log = job_logger(job_id)
    _running[job_id] = True
    logs = [f"Старт: компаний — {len(records)}"]
    stages = {"file": 0, "mail": 0, "site": 0, "check": 0}
    results: dict[int, tuple[dict, list, list]] = {}
    last_save = 0.0

    def collect() -> tuple[list, list, list]:
        ordered = [results[i] for i in sorted(results)]
        return (
            [r[0] for r in ordered],
            [c for r in ordered for c in r[1]],
            [x for r in ordered for x in r[2]],
        )

    def save(force: bool = False, **extra) -> None:
        nonlocal last_save
        # Таблицы большие: пишем их в базу не чаще раза в 5 секунд.
        if force or time.monotonic() - last_save > 5:
            last_save = time.monotonic()
            extra["companies"], extra["people"], extra["rejected"] = collect()
        db.update_enrich_job(job_id, done=len(results), stages=stages, logs=logs[-80:], **extra)

    def stage(name: str) -> None:
        stages[name] += 1
        db.update_enrich_job(job_id, stages=stages)

    db.update_enrich_job(job_id, status="running", logs=logs, log_path=str(log_path), stages=stages)
    try:
        smtp_ok = False
        if options.smtp:
            smtp_ok = await asyncio.to_thread(smtp_port_open)
            logs.append(
                "Порт 25 открыт: проверяю сами ящики"
                if smtp_ok
                else "Порт 25 на этом сервере закрыт: проверяю только домены (MX)"
            )
        sem = asyncio.Semaphore(ENRICH_CONCURRENCY)

        async def one(index: int, record: Record) -> None:
            async with sem:
                if not _running.get(job_id):
                    return
                label = record.name or record.inn or record.key
                logs.append(f"… · {label} · в работе (файл → почта → сайт → валидация)")
                save()
                try:
                    results[index] = await process_record(record, options, smtp_ok=smtp_ok, log=log, stage=stage)
                except Exception as exc:
                    log.exception("{} — сбой: {}", record.key, exc)
                    results[index] = ({"inn": record.inn, "name": label, "note": f"ошибка: {exc}"}, [], [])
                company = results[index][0]
                logs.append(
                    f"{len(results)}/{len(records)} · {label} · личных почт {company.get('personal_count', 0)}"
                )
                save()

        await asyncio.gather(*[one(i, r) for i, r in enumerate(records)])
        companies, contacts, rejected = collect()
        out_path = ENRICH_DIR / f"{job_id}.xlsx"
        save_results(out_path, companies, contacts, rejected)
        status = "done" if _running.get(job_id) else "stopped"
        logs.append("Готово, файл можно скачать" if status == "done" else "Остановлено, в файле то, что успели")
        save(force=True, status=status, output_path=str(out_path))
        log.info("job {} {}", job_id, status)
    except Exception as exc:
        log.exception("job {} failed: {}", job_id, exc)
        db.update_enrich_job(job_id, status="error", error=str(exc), logs=logs[-80:])
    finally:
        _running.pop(job_id, None)


def start_job(records: list[Record], *, options: Options, warnings: list[str] | None = None) -> dict[str, Any]:
    warnings = list(warnings or [])
    records, skipped = filter_by_revenue(records, options.min_revenue_mln)
    if skipped:
        warnings.append(f"Пропущено по выручке меньше {options.min_revenue_mln:g} млн ₽: {skipped}")
    if not records:
        raise ValueError(warnings[-1] if warnings else "Нет компаний для обработки")
    job_id = uuid.uuid4().hex[:12]
    db.create_enrich_job(job_id, inns=[r.inn or r.key for r in records], warnings=warnings)
    _payload[job_id] = (records, options)
    asyncio.create_task(run_job(job_id))
    return {"job_id": job_id, "total": len(records), "warnings": warnings}


def stop_job(job_id: str) -> None:
    _running[job_id] = False
