from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from server.config import ENRICH_MAX_INNS
from server.db import db
from server.enricher.inn import parse_inn_list
from server.enricher.jobs import Options, start_job, stop_job
from server.enricher.output import build_csv
from server.enricher.sbis import UI_FIELDS, Record, parse_file, preview_file

router = APIRouter(prefix="/api/enrich", tags=["enrich"])

MAX_FILE_BYTES = 15_000_000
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
    result = preview_file(await _read_upload(file), file.filename or "")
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
    min_revenue: float = Form(default=50.0),
):
    records: list[Record] = []
    warnings: list[str] = []
    if file is not None and file.filename:
        records, warnings = parse_file(
            await _read_upload(file), file.filename, limit=ENRICH_MAX_INNS, overrides=_overrides(mapping)
        )
    elif inns.strip():
        found, warnings = parse_inn_list(inns, limit=ENRICH_MAX_INNS)
        records = [Record(key=inn, inn=inn) for inn in found]
    if not records:
        raise HTTPException(400, warnings[0] if warnings else "Загрузите файл из СБИС или вставьте ИНН")
    options = Options(
        use_file_site=use_file_site,
        guess=guess,
        smtp=smtp,
        site_people=site_people,
        min_revenue_mln=max(0.0, min_revenue),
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


@router.get("/status/{job_id}")
def enrich_status(job_id: str):
    job = _job(job_id)
    total = max(1, int(job.get("total") or 0))
    done = int(job.get("done") or 0)
    status = job.get("status") or "pending"
    ready = status in {"done", "stopped"} and bool(job.get("output_path"))
    contacts = job.get("people") or []
    companies = job.get("companies") or []
    return {
        "id": job_id,
        "status": status,
        "done": done,
        "total": job.get("total") or 0,
        "progress": 100 if status == "done" else min(99, int(100 * done / total)),
        "stages": job.get("stages") or {},
        "warnings": job.get("warnings") or [],
        "logs": job.get("logs") or [],
        # На экран — только начало таблиц, полные данные в файле.
        "companies": companies[:100],
        "contacts": [c for c in contacts if c.get("klass") != "B"][:200],
        "counts": {
            "personal": sum(1 for c in contacts if c.get("klass") == "A"),
            "guessed": sum(1 for c in contacts if c.get("klass") == "guessed"),
            "general": sum(1 for c in contacts if c.get("klass") == "B"),
            "verified": sum(1 for c in contacts if c.get("status") == "verified"),
            "rejected": len(job.get("rejected") or []),
        },
        "error": job.get("error"),
        "download": f"/api/enrich/{job_id}.xlsx" if ready else "",
        "download_csv": f"/api/enrich/{job_id}.csv" if ready else "",
        "max_rows": ENRICH_MAX_INNS,
    }


@router.post("/stop/{job_id}")
def enrich_stop(job_id: str):
    _job(job_id)
    stop_job(job_id)
    return {"ok": True, "job_id": job_id}


def _attachment(data: bytes, media_type: str, filename: str) -> Response:
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{job_id}.xlsx")
def enrich_xlsx(job_id: str):
    job = _job(job_id)
    path = Path(job.get("output_path") or "")
    if not path.is_file():
        raise HTTPException(404, "Файл результата ещё не готов")
    return _attachment(path.read_bytes(), XLSX_TYPE, f"enrich-{job_id}.xlsx")


@router.get("/{job_id}.csv")
def enrich_csv(job_id: str):
    job = _job(job_id)
    if job.get("status") not in {"done", "stopped"}:
        raise HTTPException(400, "Файл ещё не готов")
    return _attachment(build_csv(job.get("people") or []), "text/csv; charset=utf-8", f"enrich-{job_id}.csv")
