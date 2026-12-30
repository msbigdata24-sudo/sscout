"""Тесты пишут в свою временную базу, а не в рабочую."""

import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="sscout-test-")
os.environ["SIGNAL_SCOUT_DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ["ENRICH_DIR"] = os.path.join(_tmp, "enrich")
os.environ["HUNTER_API_KEY"] = ""
