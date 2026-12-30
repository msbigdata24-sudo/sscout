from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path

from loguru import logger

from server.config import ROOT

LOG_DIR = ROOT / "logs"
_configured = False


def setup_enrich_logger(job_id: str) -> tuple[Path, int]:
    global _configured
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    msk = timezone(timedelta(hours=3))
    stamp = datetime.now(msk).strftime("%Y%m%d_%H%M%S")
    path = LOG_DIR / f"enrich_{stamp}_{job_id}.log"
    if not _configured:
        logger.remove()
        _configured = True
    sink = logger.add(
        path,
        level="INFO",
        encoding="utf-8",
        enqueue=False,
        filter=lambda record: record["extra"].get("job_id") == job_id,
    )
    return path, sink


def job_logger(job_id: str):
    return logger.bind(job_id=job_id)
