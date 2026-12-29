from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from server.config import DADATA_API_KEY, ENRICH_MAX_INNS
from server.db import db
from server.enricher.inn import parse_inn_file, parse_inn_list
from server.enricher.jobs import start_job, stop_job
from server.enricher.models import InnHint

router = APIRouter(prefix="/api/enrich", tags=["enrich"])


@router.post("/start")
async def enrich_start(
    file: UploadFile | None = File(default=None),
    inns: str = Form(default=""),
):
    collected: list[str] = []
    warnings: list[str] = []
    hints: dict[str, InnHint] = {}
    text = (inns or "").strip()
    if file is not None and file.filename:
        raw = await file.read()
        if len(raw) > 2_000_000:
            raise HTTPException(400, "Файл больше 2 МБ")
        found, errors, file_hints = parse_inn_file(raw, file.filename, limit=ENRICH_MAX_INNS)
        for inn in found:
            if inn not in collected:
                collected.append(inn)
        hints.update(file_hints)
        warnings.extend(errors)
    elif text:
        found, errors = parse_inn_list(text, limit=ENRICH_MAX_INNS)
        collected.extend(found)
        warnings.extend(errors)
    if not collected:
        detail = warnings[0] if warnings else "Загрузите Excel или CSV с колонкой inn либо вставьте ИНН списком"
        raise HTTPException(400, detail)
    collected = collected[:ENRICH_MAX_INNS]
    try:
        return start_job(inns=collected, warnings=warnings, hints=hints)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/status/{job_id}")
def enrich_status(job_id: str):
    job = db.get_enrich_job(job_id)
    if not job:
        raise HTTPException(404, "Задача не найдена")
    total = max(1, int(job.get("total") or 0))
    done = int(job.get("done") or 0)
    status = job.get("status") or "pending"
    progress = 100 if status == "done" else min(99, int(100 * done / total))
    download = f"/api/enrich/{job_id}.xlsx" if status == "done" and job.get("output_path") else ""
    return {
        "id": job_id,
        "status": status,
        "done": done,
        "total": job.get("total") or 0,
        "progress": progress,
        "warnings": job.get("warnings") or [],
        "logs": job.get("logs") or [],
        "companies": job.get("companies") or [],
        "people": job.get("people") or [],
        "error": job.get("error"),
        "download": download,
        "dadata_configured": bool(DADATA_API_KEY),
        "max_inns": ENRICH_MAX_INNS,
    }


@router.post("/stop/{job_id}")
def enrich_stop(job_id: str):
    job = db.get_enrich_job(job_id)
    if not job:
        raise HTTPException(404, "Задача не найдена")
    stop_job(job_id)
    return {"ok": True, "job_id": job_id}


@router.get("/{job_id}.xlsx")
def enrich_xlsx(job_id: str):
    job = db.get_enrich_job(job_id)
    if not job:
        raise HTTPException(404, "Задача не найдена")
    if job.get("status") != "done":
        raise HTTPException(400, "Файл ещё не готов")
    path = Path(job.get("output_path") or "")
    if not path.is_file():
        raise HTTPException(404, "Файл результата не найден")
    data = path.read_bytes()
    filename = f"enrich-{job_id}.xlsx"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
