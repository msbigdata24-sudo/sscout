"""Проверка ящиков на отдельном сервере, где открыт порт 25.

Ставится на VPS скриптом verifier/install.sh. Скаут шлёт адреса одной компании,
в ответ получает статусы. Писем никто не получает: разговор с почтовым сервером
обрывается до отправки.

Запуск: gunicorn verifier.app:app
"""

from __future__ import annotations

import hmac
import os
import re
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, request

from server.enricher.verify import _verify_domain_sync, smtp_port_open

MAX_EMAILS = 300
DOMAINS_AT_ONCE = 5
_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?(?:\.[a-z0-9\-]+)+$")

app = Flask(__name__)


def _allowed() -> bool:
    key = os.getenv("VERIFIER_KEY", "")
    given = request.headers.get("X-API-Key", "")
    # Без ключа в настройках не пускаем никого: открытый проверяльщик быстро попадёт в чёрные списки.
    return bool(key) and hmac.compare_digest(given.encode(), key.encode())


@app.get("/health")
def health():
    if not _allowed():
        return jsonify(error="нужен ключ"), 401
    return jsonify(ok=True, port25=smtp_port_open())


@app.post("/verify")
def verify():
    if not _allowed():
        return jsonify(error="нужен ключ"), 401
    data = request.get_json(silent=True)
    emails = data.get("emails") if isinstance(data, dict) else None
    if not isinstance(emails, list) or not 0 < len(emails) <= MAX_EMAILS:
        return jsonify(error=f"нужен список emails, не больше {MAX_EMAILS}"), 400
    by_domain: dict[str, list[str]] = {}
    for raw in dict.fromkeys(str(e).strip().lower() for e in emails):
        if _EMAIL_RE.match(raw):
            by_domain.setdefault(raw.split("@")[1], []).append(raw)
    results: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=DOMAINS_AT_ONCE) as pool:
        for got in pool.map(lambda item: _verify_domain_sync(item[0], item[1], True), by_domain.items()):
            results.update({address: list(verdict) for address, verdict in got.items()})
    return jsonify(results=results)
