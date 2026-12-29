from __future__ import annotations

import asyncio
import uuid
from typing import Any

from server.config import ENRICH_CONCURRENCY, ENRICH_DIR, ENRICH_MAX_INNS
from server.db import db
from server.enricher.egrul import get_company
from server.enricher.inn import parse_inn_list
from server.enricher.logutil import job_logger, setup_enrich_logger
from server.enricher.models import Company, InnHint, Person
from server.enricher.output import save_xlsx
from server.enricher.website import parse_website
from server.phones import normalize_digits

_running: dict[str, bool] = {}
_hints_by_job: dict[str, dict[str, InnHint]] = {}


def _same_person(a: str, b: str) -> bool:
    return " ".join((a or "").lower().split()) == " ".join((b or "").lower().split())


def _merge_people(base: list[Person], extra: list[Person]) -> list[Person]:
    out = list(base)
    for person in extra:
        found = next((p for p in out if _same_person(p.full_name, person.full_name)), None)
        if not found:
            out.append(person)
            continue
        if not found.email and person.email:
            found.email = person.email
        if not found.phone and person.phone:
            found.phone = person.phone
        if not found.position and person.position:
            found.position = person.position
    return out


def _apply_hint(company: Company, hint: InnHint | None) -> str:
    """Подставляет поля из Excel. Возвращает URL сайта для обхода."""
    if not hint:
        return company.website
    if hint.name and not company.name:
        company.name = hint.name
    if hint.website and not company.website:
        company.website = hint.website
    if hint.general_email and not company.general_email:
        company.general_email = hint.general_email
    if hint.general_phone and not company.general_phone:
        company.general_phone = hint.general_phone
    if hint.ceo_name and not company.ceo_name:
        company.ceo_name = hint.ceo_name
        if not company.ceo_position:
            company.ceo_position = "Генеральный директор"
    return hint.website or company.website


async def process_inn(inn: str, log, hint: InnHint | None = None) -> tuple[Company, list[Person]]:
    hint = hint or InnHint()
    crawl_url = hint.website
    website_task: asyncio.Task | None = None
    if crawl_url:
        log.info("{} — сайт из файла: {}, обход параллельно с карточками", inn, crawl_url)
        website_task = asyncio.create_task(parse_website(crawl_url, inn=inn))

    company = await get_company(inn)
    _apply_hint(company, hint)

    if company.error and not company.name and not company.website:
        log.warning("{} — {}", inn, company.error)
        if website_task and not website_task.done():
            website_task.cancel()
        return company, []

    log.info("{} — {} · сайт {}", inn, company.name or "без названия", company.website or "нет")
    people: list[Person] = []
    if company.ceo_name:
        people.append(
            Person(
                inn=inn,
                full_name=company.ceo_name,
                position=company.ceo_position or "Генеральный директор",
                email="",
                email_status="unknown",
                phone=normalize_digits(company.general_phone),
                source="egrul",
            )
        )

    if website_task:
        parsed = await website_task
    elif company.website:
        parsed = await parse_website(company.website, inn=inn)
    else:
        parsed = None

    if parsed is not None:
        if parsed.error and not parsed.pages_ok:
            log.warning("{} — сайт {}: {}", inn, company.website, parsed.error)
        else:
            log.info(
                "{} — сайт: страниц {}, почт {}, людей {}",
                inn,
                parsed.pages_ok,
                len(parsed.emails),
                len(parsed.people),
            )
        if parsed.general_email and not company.general_email:
            company.general_email = parsed.general_email
        if parsed.general_phone and not company.general_phone:
            company.general_phone = parsed.general_phone
        if parsed.sales_phone:
            company.sales_phone = parsed.sales_phone
        people = _merge_people(people, parsed.people)
    elif not company.website:
        log.info("{} — сайта нет, обход пропущен", inn)

    company.error = ""
    return company, people


async def run_job(job_id: str) -> None:
    job = db.get_enrich_job(job_id)
    if not job:
        return
    log_path = setup_enrich_logger(job_id)
    log = job_logger(job_id)
    inns: list[str] = list(job.get("inns") or [])
    hints: dict[str, InnHint] = _hints_by_job.pop(job_id, {})
    companies: list[dict[str, Any]] = []
    people: list[dict[str, Any]] = []
    logs: list[str] = [f"Старт: {len(inns)} ИНН"]
    db.update_enrich_job(job_id, status="running", logs=logs, log_path=str(log_path))
    log.info("job {} start, inns={}", job_id, len(inns))
    _running[job_id] = True
    sem = asyncio.Semaphore(max(1, ENRICH_CONCURRENCY))
    lock = asyncio.Lock()
    done = 0

    async def one(inn: str) -> None:
        nonlocal done
        if not _running.get(job_id):
            return
        async with sem:
            if not _running.get(job_id):
                return
            async with lock:
                logs.append(f"… · {inn} · в работе (карточки и сайт)")
                db.update_enrich_job(job_id, logs=logs[-80:])
            try:
                company, persons = await process_inn(inn, log, hint=hints.get(inn))
            except Exception as exc:
                log.exception("{} — сбой: {}", inn, exc)
                company = Company(inn=inn, error=str(exc))
                persons = []
            async with lock:
                companies.append(company.model_dump())
                people.extend(p.model_dump() for p in persons)
                done += 1
                logs.append(
                    f"{done}/{len(inns)} · {inn} · {company.name or company.error or 'готово'}"
                )
                db.update_enrich_job(
                    job_id,
                    done=done,
                    companies=companies,
                    people=people,
                    logs=logs[-80:],
                )

    try:
        await asyncio.gather(*[one(inn) for inn in inns])
        if not _running.get(job_id):
            db.update_enrich_job(job_id, status="stopped", logs=logs[-80:])
            return
        company_models = [Company(**row) for row in companies]
        # сохранить порядок входного списка
        by_inn = {c.inn: c for c in company_models}
        ordered = [by_inn[inn] for inn in inns if inn in by_inn]
        people_models = [Person(**row) for row in people]
        out_path = ENRICH_DIR / f"{job_id}.xlsx"
        save_xlsx(out_path, ordered, people_models)
        logs.append("Готово, файл можно скачать")
        db.update_enrich_job(
            job_id,
            status="done",
            done=len(inns),
            companies=[c.model_dump() for c in ordered],
            people=people,
            logs=logs[-80:],
            output_path=str(out_path),
        )
        log.info("job {} done", job_id)
    except Exception as exc:
        log.exception("job {} failed: {}", job_id, exc)
        db.update_enrich_job(job_id, status="error", error=str(exc), logs=logs[-80:])
    finally:
        _running.pop(job_id, None)


def start_job(
    text: str = "",
    *,
    inns: list[str] | None = None,
    warnings: list[str] | None = None,
    hints: dict[str, InnHint] | None = None,
) -> dict[str, Any]:
    errors = list(warnings or [])
    if inns is None:
        inns, parsed_errors = parse_inn_list(text, limit=ENRICH_MAX_INNS)
        errors.extend(parsed_errors)
    if not inns:
        raise ValueError(errors[0] if errors else "Нет корректных ИНН")
    job_id = uuid.uuid4().hex[:12]
    db.create_enrich_job(job_id, inns=inns, warnings=errors)
    if hints:
        _hints_by_job[job_id] = hints
    asyncio.create_task(run_job(job_id))
    return {"job_id": job_id, "total": len(inns), "warnings": errors}


def stop_job(job_id: str) -> None:
    _running[job_id] = False
