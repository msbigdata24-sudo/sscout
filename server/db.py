from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from server.config import DB_PATH


def _parse_queries(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(q).strip() for q in raw if str(q).strip()]
    text = str(raw or "")
    out: list[str] = []
    for part in text.replace(",", "\n").split("\n"):
        q = part.strip()
        if q and q not in out:
            out.append(q)
    return out


def _status_label(status: str) -> str:
    labels = {
        "done": "готово",
        "error": "ошибка",
        "stopped": "остановлен",
        "running": "идёт",
        "pending": "ожидание",
    }
    return labels.get((status or "").lower(), status or "—")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_operator_name(raw: str) -> str:
    text = (raw or "").strip()
    return text if text else "не указан"


def _operator_sql_expr() -> str:
    return (
        "lower(trim(coalesce(nullif(trim(json_extract(brief_json, '$.operatorName')), ''), 'не указан')))"
    )


def _row_to_list_item(row: sqlite3.Row) -> dict[str, Any]:
    brief = json.loads(row["brief_json"])
    results = json.loads(row["results_json"] or "[]")
    queries = _parse_queries(brief.get("queries"))
    regions_raw = (brief.get("regions") or "").strip()
    region_list = [r.strip() for r in regions_raw.split(",") if r.strip()]
    return {
        "id": row["id"],
        "status": row["status"],
        "status_label": _status_label(row["status"]),
        "operator_name": normalize_operator_name(brief.get("operatorName") or ""),
        "client_name": brief.get("clientName", ""),
        "client_site": brief.get("clientSite", ""),
        "niche": (brief.get("niche") or "")[:120],
        "queries": queries,
        "queries_count": len(queries),
        "regions": region_list,
        "regions_count": len(region_list),
        "region_mode": brief.get("regionMode", "include"),
        "sites_count": len(results),
        "phones_count": sum(1 for r in results if r.get("p1")),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "is_demo": bool(row["is_demo"]),
    }


class Database:
    def __init__(self) -> None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        brief_json TEXT NOT NULL,
                        pipeline_json TEXT,
                        results_json TEXT,
                        error TEXT,
                        is_demo INTEGER DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS enrich_jobs (
                        id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        inns_json TEXT NOT NULL,
                        warnings_json TEXT,
                        companies_json TEXT,
                        people_json TEXT,
                        logs_json TEXT,
                        done INTEGER DEFAULT 0,
                        total INTEGER DEFAULT 0,
                        error TEXT,
                        output_path TEXT,
                        log_path TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS enrich_rows (
                        job_id TEXT NOT NULL,
                        idx INTEGER NOT NULL,
                        company_json TEXT NOT NULL,
                        contacts_json TEXT NOT NULL,
                        rejected_json TEXT NOT NULL,
                        personal INTEGER DEFAULT 0,
                        guessed INTEGER DEFAULT 0,
                        general INTEGER DEFAULT 0,
                        verified INTEGER DEFAULT 0,
                        mx_ok INTEGER DEFAULT 0,
                        rejected INTEGER DEFAULT 0,
                        PRIMARY KEY (job_id, idx)
                    );
                    CREATE TABLE IF NOT EXISTS enrich_cache (
                        kind TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (kind, key)
                    );
                    CREATE TABLE IF NOT EXISTS reoon_cache (
                        email TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        note TEXT NOT NULL DEFAULT '',
                        checked_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS mx_cache (
                        domain TEXT PRIMARY KEY,
                        has_mx INTEGER NOT NULL,
                        state TEXT NOT NULL,
                        hosts_json TEXT NOT NULL DEFAULT '[]',
                        checked_at TEXT NOT NULL
                    );
                    """
                )
                have = {row["name"] for row in conn.execute("PRAGMA table_info(enrich_jobs)")}
                for column in ("stages_json", "input_json", "resumes", "finished_at"):
                    if column not in have:
                        conn.execute(f"ALTER TABLE enrich_jobs ADD COLUMN {column} TEXT")
                conn.commit()
            finally:
                conn.close()

    def create_run(self, run_id: str, brief: dict[str, Any]) -> None:
        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO runs (id, status, brief_json, pipeline_json, results_json, error, is_demo, created_at, updated_at)
                    VALUES (?, 'pending', ?, '{}', '[]', NULL, 0, ?, ?)
                    """,
                    (run_id, json.dumps(brief, ensure_ascii=False), now, now),
                )
                conn.commit()
            finally:
                conn.close()

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        pipeline: dict[str, Any] | None = None,
        results: list[dict[str, Any]] | None = None,
        error: str | None = None,
        is_demo: bool | None = None,
        brief: dict[str, Any] | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [_utc_now()]
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if brief is not None:
            fields.append("brief_json = ?")
            values.append(json.dumps(brief, ensure_ascii=False))
        if pipeline is not None:
            fields.append("pipeline_json = ?")
            values.append(json.dumps(pipeline, ensure_ascii=False))
        if results is not None:
            fields.append("results_json = ?")
            values.append(json.dumps(results, ensure_ascii=False))
        if error is not None:
            fields.append("error = ?")
            values.append(error)
        if is_demo is not None:
            fields.append("is_demo = ?")
            values.append(1 if is_demo else 0)
        values.append(run_id)
        sql = f"UPDATE runs SET {', '.join(fields)} WHERE id = ?"
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(sql, values)
                conn.commit()
            finally:
                conn.close()

    def find_active_run(self, client_site: str) -> dict[str, Any] | None:
        site = (client_site or "").strip().lower().rstrip("/")
        if not site:
            return None
        for it in self.list_runs(30):
            cs = (it.get("client_site") or "").strip().lower().rstrip("/")
            if cs != site:
                continue
            if it.get("status") in ("running", "pending"):
                return it
        return None

    def count_runs(self, operator: str | None = None) -> int:
        with self._lock:
            conn = self._connect()
            try:
                if operator:
                    row = conn.execute(
                        f"SELECT COUNT(*) AS c FROM runs WHERE {_operator_sql_expr()} = lower(trim(?))",
                        (normalize_operator_name(operator),),
                    ).fetchone()
                else:
                    row = conn.execute("SELECT COUNT(*) AS c FROM runs").fetchone()
                return int(row["c"]) if row else 0
            finally:
                conn.close()

    def list_runs(self, limit: int = 50, operator: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if operator:
                    rows = conn.execute(
                        "SELECT id, status, brief_json, results_json, created_at, updated_at, is_demo "
                        f"FROM runs WHERE {_operator_sql_expr()} = lower(trim(?)) "
                        "ORDER BY created_at DESC LIMIT ?",
                        (normalize_operator_name(operator), limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, status, brief_json, results_json, created_at, updated_at, is_demo "
                        "FROM runs ORDER BY created_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
            finally:
                conn.close()
        return [_row_to_list_item(row) for row in rows]

    def run_operator_name(self, run_id: str) -> str | None:
        run = self.get_run(run_id)
        if not run:
            return None
        brief = run.get("brief") or {}
        return normalize_operator_name(brief.get("operatorName") or "")

    def operator_can_access_run(self, run_id: str, operator: str) -> bool:
        run_op = self.run_operator_name(run_id)
        if run_op is None:
            return False
        return run_op.casefold() == normalize_operator_name(operator).casefold()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        return {
            "id": row["id"],
            "status": row["status"],
            "brief": json.loads(row["brief_json"]),
            "pipeline": json.loads(row["pipeline_json"] or "{}"),
            "results": json.loads(row["results_json"] or "[]"),
            "error": row["error"],
            "is_demo": bool(row["is_demo"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            conn = self._connect()
            try:
                return conn.execute(sql, args).fetchall()
            finally:
                conn.close()

    def _execute(self, sql: str, args: tuple | list = ()) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(sql, args)
                conn.commit()
            finally:
                conn.close()

    def create_enrich_job(
        self, job_id: str, *, inns: list[str], warnings: list[str] | None = None, input_data: dict[str, Any]
    ) -> None:
        now = _utc_now()
        self._execute(
            """
            INSERT INTO enrich_jobs (
                id, status, inns_json, warnings_json, logs_json, done, total, input_json, created_at, updated_at
            ) VALUES (?, 'pending', ?, ?, '[]', 0, ?, ?, ?, ?)
            """,
            (
                job_id,
                json.dumps(inns, ensure_ascii=False),
                json.dumps(warnings or [], ensure_ascii=False),
                len(inns),
                json.dumps(input_data, ensure_ascii=False),
                now,
                now,
            ),
        )

    def update_enrich_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        done: int | None = None,
        logs: list[str] | None = None,
        error: str | None = None,
        output_path: str | None = None,
        log_path: str | None = None,
        stages: dict[str, int] | None = None,
        finished_at: str | None = None,
    ) -> None:
        values = {
            "updated_at": _utc_now(),
            "status": status,
            "done": done,
            "logs_json": None if logs is None else json.dumps(logs, ensure_ascii=False),
            "error": error,
            "output_path": output_path,
            "log_path": log_path,
            "stages_json": None if stages is None else json.dumps(stages),
            "finished_at": finished_at,
        }
        fields = {name: value for name, value in values.items() if value is not None}
        sql = f"UPDATE enrich_jobs SET {', '.join(f'{name} = ?' for name in fields)} WHERE id = ?"
        self._execute(sql, [*fields.values(), job_id])

    def get_enrich_job(self, job_id: str) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT id, status, warnings_json, logs_json, done, total, error, output_path, stages_json, "
            "updated_at, finished_at FROM enrich_jobs WHERE id = ?",
            (job_id,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "id": row["id"],
            "status": row["status"],
            "warnings": json.loads(row["warnings_json"] or "[]"),
            "logs": json.loads(row["logs_json"] or "[]"),
            "done": int(row["done"] or 0),
            "total": int(row["total"] or 0),
            "error": row["error"],
            "output_path": row["output_path"],
            "stages": json.loads(row["stages_json"] or "{}"),
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"] or "",
        }

    def get_enrich_input(self, job_id: str) -> dict[str, Any] | None:
        rows = self._query("SELECT input_json FROM enrich_jobs WHERE id = ?", (job_id,))
        return json.loads(rows[0]["input_json"]) if rows and rows[0]["input_json"] else None

    def add_enrich_row(
        self, job_id: str, idx: int, company: dict[str, Any], contacts: list[dict], rejected: list[dict]
    ) -> None:
        """Одна готовая компания. То, что записано, переживёт перезапуск сервера."""
        dump = lambda value: json.dumps(value, ensure_ascii=False)  # noqa: E731
        self._execute(
            "INSERT OR REPLACE INTO enrich_rows VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id, idx, dump(company), dump(contacts), dump(rejected),
                sum(1 for c in contacts if c.get("klass") == "A"),
                sum(1 for c in contacts if c.get("klass") == "guessed"),
                sum(1 for c in contacts if c.get("klass") == "B"),
                sum(1 for c in contacts if c.get("status") == "verified"),
                sum(1 for c in contacts if c.get("status") == "mx_ok"),
                len(rejected),
            ),
        )

    def enrich_done_indexes(self, job_id: str) -> set[int]:
        return {row["idx"] for row in self._query("SELECT idx FROM enrich_rows WHERE job_id = ?", (job_id,))}

    def enrich_counts(self, job_id: str) -> dict[str, int]:
        names = ("personal", "guessed", "general", "verified", "mx_ok", "rejected")
        sums = ", ".join(f"COALESCE(SUM({n}), 0) AS {n}" for n in names)
        row = self._query(f"SELECT {sums} FROM enrich_rows WHERE job_id = ?", (job_id,))[0]
        return {n: int(row[n]) for n in names}

    def iter_enrich_rows(self, job_id: str, column: str):
        """column: company | contacts | rejected. Читает порциями, не держа всё в памяти."""
        if column not in {"company", "contacts", "rejected"}:
            raise ValueError(column)
        last = -1
        while True:
            rows = self._query(
                f"SELECT idx, {column}_json AS value FROM enrich_rows WHERE job_id = ? AND idx > ? "
                "ORDER BY idx LIMIT 50",
                (job_id, last),
            )
            if not rows:
                return
            for row in rows:
                value = json.loads(row["value"])
                if column == "company":
                    yield value
                else:
                    yield from value
            last = rows[-1]["idx"]

    def enrich_companies_head(self, job_id: str, limit: int) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT company_json FROM enrich_rows WHERE job_id = ? ORDER BY idx LIMIT ?",
            (job_id, limit),
        )
        return [json.loads(row["company_json"]) for row in rows]

    def enrich_preview_tail(self, job_id: str, company_limit: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Последние company_limit компаний в порядке обработки и их контакты — для лёгкого превью."""
        rows = self._query(
            "SELECT company_json, contacts_json FROM enrich_rows WHERE job_id = ? ORDER BY idx DESC LIMIT ?",
            (job_id, company_limit),
        )
        companies: list[dict[str, Any]] = []
        contacts: list[dict[str, Any]] = []
        for row in reversed(rows):
            companies.append(json.loads(row["company_json"]))
            contacts.extend(json.loads(row["contacts_json"]))
        return companies, contacts

    def iter_enrich_contacts_capped(self, job_id: str, max_contacts: int | None = None):
        """Контакты по компаниям по порядку, с потолком — для фильтра статуса без полной выгрузки."""
        yielded = 0
        for contact in self.iter_enrich_rows(job_id, "contacts"):
            yield contact
            yielded += 1
            if max_contacts is not None and yielded >= max_contacts:
                return

    def unfinished_enrich_jobs(self) -> list[tuple[str, int]]:
        rows = self._query("SELECT id, resumes FROM enrich_jobs WHERE status IN ('pending', 'running')")
        return [(row["id"], int(row["resumes"] or 0)) for row in rows]

    def set_enrich_resumes(self, job_id: str, count: int) -> None:
        self._execute("UPDATE enrich_jobs SET resumes = ? WHERE id = ?", (str(count), job_id))

    def cache_get(self, kind: str, key: str, max_age_days: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value_json, updated_at FROM enrich_cache WHERE kind = ? AND key = ?",
                    (kind, key),
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["updated_at"])
        if age.days >= max_age_days:
            return None
        return json.loads(row["value_json"])

    def reoon_get(self, email: str, max_age_days: int = 30) -> dict[str, str] | None:
        """Готовый ответ Reoon, если ему меньше max_age_days. Иначе None."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT status, note, checked_at FROM reoon_cache WHERE email = ?",
                    (email.lower(),),
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"])
        if age.days >= max_age_days:
            return None
        return {"status": row["status"], "note": row["note"] or ""}

    def mx_get(self, domain: str, max_age_days: int = 7) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT has_mx, state, hosts_json, checked_at FROM mx_cache WHERE domain = ?",
                    (domain.lower(),),
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"])
        if age.days >= max_age_days:
            return None
        return {"state": row["state"], "hosts": json.loads(row["hosts_json"] or "[]"), "has_mx": bool(row["has_mx"])}

    def mx_put(self, domain: str, state: str, hosts: list[str]) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO mx_cache (domain, has_mx, state, hosts_json, checked_at) VALUES (?, ?, ?, ?, ?)",
                    (domain.lower(), 1 if state == "ok" else 0, state, json.dumps(hosts), _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()

    def reoon_put(self, email: str, status: str, note: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO reoon_cache (email, status, note, checked_at) VALUES (?, ?, ?, ?)",
                    (email.lower(), status, note, _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()

    def cache_set(self, kind: str, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO enrich_cache (kind, key, value_json, updated_at) VALUES (?, ?, ?, ?)",
                    (kind, key, json.dumps(value, ensure_ascii=False), _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()


db = Database()
