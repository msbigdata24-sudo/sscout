"""Один SSL-контекст на весь процесс.

Без него каждый новый HTTP-клиент заново читает все корневые сертификаты прямо в основном
цикле: сервер замирает на секунды, а опрос статуса получает 502.
"""

from __future__ import annotations

import ssl

import certifi

TLS = ssl.create_default_context(cafile=certifi.where())
