from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from server.config import DADATA_API_KEY, ENRICH_MAX_INNS
from server.db import db
from server.enricher.jobs import start_job, stop_job

router = APIRouter(prefix="/api/enrich", tags=["enrich"])


@router.post("/start")
async def enrich_start(
    file: UploadFile | None = File(default=None),
    inns: str = Form(default=""),
):
    text = (inns or "").strip()
    if file is not None and file.filename:
        raw = await file.read()
        if len(raw) > 1_000_000:
            raise HTTPException(400, "Файл больше 1 МБ")
        decoded = ""
        for enc in ("utf-8-sig", "utf-8", "cp1251"):
            try:
                decoded = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if not decoded:
            raise HTTPException(400, "Не удалось прочитать файл. Сохраните CSV в UTF-8.")
        text = decoded if not text else text + "\n" + decoded
    if not text:
        raise HTTPException(400, "Загрузите CSV с колонкой inn или вставьте ИНН списком")
    try:
        return start_job(text)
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
