from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Iterable

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from server.config import (
    ENRICH_CONCURRENCY,
    ENRICH_DIR,
    ENRICH_MAX_INNS,
    ENRICH_STATUS_CONTACT_RETURN,
    ENRICH_STATUS_CONTACT_SCAN,
    ENRICH_STATUS_PREVIEW_COMPANIES_DONE,
    ENRICH_STATUS_PREVIEW_COMPANIES_RUNNING,
    HUNTER_API_KEY,
    HUNTER_LIMIT,
    REOON_API_KEY,
    SMTP_VERIFIER_KEY,
    SMTP_VERIFIER_URL,
    ZENROWS_API_KEY,
)
from server.db import db
from server.enricher.inn import parse_inn_list
from server.enricher.jobs import Options, moscow_finish, resume_job, start_job, stop_job
from server.enricher.output import screen_top, write_xlsx
from server.enricher.sbis import UI_FIELDS, Record, parse_file, preview_file

router = APIRouter(prefix="/api/enrich", tags=["enrich"])

MAX_FILE_BYTES = 15_000_000


def _preview_contacts(source: Iterable[dict], only: str) -> list[dict]:
    """Личные адреса для таблицы на экране, без общих ящиков."""
    people: list[dict] = []
    cap = ENRICH_STATUS_CONTACT_RETURN
    scan = ENRICH_STATUS_CONTACT_SCAN
    for row in source:
        if row.get("klass") == "B":
            continue
        if only and row.get("status") != only:
            continue
        people.append(row)
        if only and len(people) >= cap:
            break
        if not only and len(people) >= scan:
            break
    if only:
        return people[:cap]
    ranked = screen_top(people, dedup_by_person=False)
    return ranked[:cap]


def _status_preview(job_id: str, status: str, only: str) -> tuple[list[dict], list[dict]]:
    running = status in {"running", "pending"}
    if running:
        companies, contacts = db.enrich_preview_tail(job_id, ENRICH_STATUS_PREVIEW_COMPANIES_RUNNING)
        return companies, _preview_contacts(contacts, only)
    companies = db.enrich_companies_head(job_id, ENRICH_STATUS_PREVIEW_COMPANIES_DONE)
    scanned = db.iter_enrich_contacts_capped(job_id, ENRICH_STATUS_CONTACT_SCAN)
    return companies, _preview_contacts(scanned, only)
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


async def _read_upload(file: UploadFile) -> bytes:
    raw = await file.read()
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(400, "Файл больше 15 МБ")
    return raw


def _overrides(raw: str) -> dict[str, str]:
    """Выбор колонок на экране: {"site": "Заголовок из файла"}."""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(400, "Не удалось прочитать выбор колонок") from exc
    if not isinstance(data, dict):
        raise HTTPException(400, "Не удалось прочитать выбор колонок")
    return {k: str(v) for k, v in data.items() if k in UI_FIELDS}


@router.post("/preview")
async def enrich_preview(file: UploadFile = File(...)):
    result = await asyncio.to_thread(preview_file, await _read_upload(file), file.filename or "")
    if result.get("error"):
        raise HTTPException(400, result["error"])
    return result


@router.post("/start")
async def enrich_start(
    file: UploadFile | None = File(default=None),
    inns: str = Form(default=""),
    mapping: str = Form(default=""),
    use_file_site: bool = Form(default=True),
    guess: bool = Form(default=True),
    smtp: bool = Form(default=True),
    site_people: bool = Form(default=True),
    zenrows: bool = Form(default=False),
    reoon_n: int = Form(default=5),
    reoon_sbis: bool = Form(default=False),
    jubilee_2027: bool = Form(default=False),
    lpr_dedup_by_person: bool = Form(default=True),
    min_revenue: float = Form(default=50.0),
    max_companies: int = Form(default=1000),
    concurrency: int = Form(default=ENRICH_CONCURRENCY),
    http_timeout: float = Form(default=10.0),
):
    limit = max(1, min(ENRICH_MAX_INNS, max_companies))
    records: list[Record] = []
    warnings: list[str] = []
    if file is not None and file.filename:
        records, warnings = await asyncio.to_thread(
            parse_file, await _read_upload(file), file.filename, limit=limit, overrides=_overrides(mapping)
        )
    elif inns.strip():
        found, warnings = parse_inn_list(inns, limit=limit)
        records = [Record(key=inn, inn=inn) for inn in found]
    if not records:
        raise HTTPException(400, warnings[0] if warnings else "Загрузите файл из СБИС или вставьте ИНН")
    options = Options(
        use_file_site=use_file_site,
        guess=guess,
        smtp=smtp,
        site_people=site_people,
        zenrows=zenrows,
        reoon_n=max(1, min(5, reoon_n)),
        reoon_sbis=reoon_sbis,
        jubilee_2027=jubilee_2027,
        lpr_dedup_by_person=lpr_dedup_by_person,
        min_revenue_mln=max(0.0, min_revenue),
        concurrency=max(1, min(15, concurrency)),
        http_timeout=max(3.0, min(30.0, http_timeout)),
    )
    try:
        return start_job(records, options=options, warnings=warnings)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _job(job_id: str) -> dict:
    job = db.get_enrich_job(job_id)
    if not job:
        raise HTTPException(404, "Задача не найдена")
    return job


@router.get("/settings")
def enrich_settings():
    return {
        "max_companies": ENRICH_MAX_INNS,
        "concurrency": ENRICH_CONCURRENCY,
        "hunter": bool(HUNTER_API_KEY),
        "hunter_limit": HUNTER_LIMIT,
        "reoon": bool(REOON_API_KEY),
        "zenrows": bool(ZENROWS_API_KEY),
        "verifier": bool(SMTP_VERIFIER_URL and SMTP_VERIFIER_KEY),
    }


@router.get("/status/{job_id}")
def enrich_status(job_id: str, only: str = Query(default="")):
    job = _job(job_id)
    total = job["total"]
    done = job["done"]
    status = job["status"] or "pending"
    ready = status in {"done", "stopped"} and bool(job.get("output_path"))
    companies, contacts = _status_preview(job_id, status, only)
    return {
        "id": job_id,
        "status": status,
        "done": done,
        "total": total,
        "progress": 100 if status == "done" else min(99, int(100 * done / max(1, total))),
        "stages": job["stages"],
        "warnings": job["warnings"],
        "logs": job["logs"],
        "companies": companies,
        "contacts": contacts,
        "counts": db.enrich_counts(job_id),
        "status_split": {
            "verified": int(job["stages"].get("verified_n") or 0),
            "catch_all": int(job["stages"].get("catch_n") or 0),
            "unknown": int(job["stages"].get("unknown_n") or 0),
            "invalid": int(job["stages"].get("invalid_n") or 0),
            "mx_only": int(job["stages"].get("mx_n") or 0),
        },
        "error": job["error"],
        "download": f"/api/enrich/{job_id}.xlsx" if ready else "",
        "download_csv": f"/api/enrich/{job_id}.csv" if ready else "",
        "finished_label": _finished_label(job) if ready else "",
        "can_resume": status in {"stopped", "error"} and done < total,
    }


def _finished_iso(job: dict) -> str:
    return job.get("finished_at") or job.get("updated_at") or ""


def _finished_label(job: dict) -> str:
    shown, _stamp = moscow_finish(_finished_iso(job))
    return f"Обработка закончилась {shown} по Москве" if shown else ""


def _download_name(job_id: str, job: dict, suffix: str) -> str:
    _shown, stamp = moscow_finish(_finished_iso(job))
    tail = f"-{stamp}" if stamp else ""
    return f"enrich-{job_id}{tail}{suffix}"


@router.post("/stop/{job_id}")
def enrich_stop(job_id: str):
    _job(job_id)
    stop_job(job_id)
    return {"ok": True, "job_id": job_id}


@router.post("/resume/{job_id}")
async def enrich_resume(job_id: str):
    _job(job_id)
    try:
        resume_job(job_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "job_id": job_id}


def _result_file(job_id: str, suffix: str, media_type: str) -> FileResponse:
    job = _job(job_id)
    path = ENRICH_DIR / f"{job_id}{suffix}"
    if job["status"] not in {"done", "stopped"} or not path.is_file():
        raise HTTPException(404, "Файл результата ещё не готов")
    return FileResponse(path, media_type=media_type, filename=_download_name(job_id, job, suffix))


@router.get("/{job_id}.xlsx")
def enrich_xlsx(job_id: str, only: str = Query(default="")):
    if only != "top":
        return _result_file(job_id, ".xlsx", XLSX_TYPE)
    job = _job(job_id)
    if job["status"] not in {"done", "stopped"}:
        raise HTTPException(404, "Файл результата ещё не готов")
    buf = io.BytesIO()
    write_xlsx(
        buf,
        db.iter_enrich_rows(job_id, "company"),
        db.iter_enrich_rows(job_id, "contacts"),
        db.iter_enrich_rows(job_id, "rejected"),
        top_only=True,
    )
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type=XLSX_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{_download_name(job_id, job, "-top.xlsx")}"'},
    )


@router.get("/{job_id}.csv")
def enrich_csv(job_id: str):
    return _result_file(job_id, ".csv", "text/csv; charset=utf-8")
