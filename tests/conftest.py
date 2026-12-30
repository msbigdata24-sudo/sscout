"""Тесты пишут в свою временную базу, а не в рабочую. Всё внутри проекта."""

import os
import shutil
from pathlib import Path

_tmp = Path(__file__).resolve().parents[1] / "data" / "test-tmp"
shutil.rmtree(_tmp, ignore_errors=True)
_tmp.mkdir(parents=True, exist_ok=True)
os.environ["SIGNAL_SCOUT_DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ["ENRICH_DIR"] = os.path.join(_tmp, "enrich")
os.environ["HUNTER_API_KEY"] = ""
