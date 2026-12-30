"""Свой сервер проверки ящиков: вход по ключу и то, как им пользуется Скаут."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

pytest.importorskip("flask")

from server.enricher import remote as remote_module  # noqa: E402
from server.enricher import verify  # noqa: E402
from server.enricher.remote import RemoteVerifier  # noqa: E402
from verifier import app as verifier_app  # noqa: E402


def _domain() -> str:
    return f"firma-{uuid.uuid4().hex[:8]}.ru"


@pytest.fixture
def server(monkeypatch):
    """Скаут ходит в настоящее приложение сервера, только без сети."""
    monkeypatch.setenv("VERIFIER_KEY", "secret")
    batches: list[list[str]] = []

    def check(domain, addresses, use_smtp):
        batches.append(list(addresses))
        return {a: ("verified", "") if a.startswith("ok") else ("invalid", "сервер: такого ящика нет") for a in addresses}

    monkeypatch.setattr(verifier_app, "_verify_domain_sync", check)
    monkeypatch.setattr(verifier_app, "smtp_port_open", lambda: True)
    flask_client = verifier_app.app.test_client()

    def handler(request: httpx.Request) -> httpx.Response:
        reply = flask_client.open(
            request.url.path, method=request.method, headers=dict(request.headers), data=request.content
        )
        return httpx.Response(reply.status_code, content=reply.data)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        remote_module.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    return batches


def test_wrong_or_missing_key_is_rejected(server, monkeypatch):
    client = verifier_app.app.test_client()
    body = {"emails": [f"ok@{_domain()}"]}
    assert client.post("/verify", json=body).status_code == 401
    assert client.post("/verify", json=body, headers={"X-API-Key": "не тот"}).status_code == 401
    monkeypatch.setenv("VERIFIER_KEY", "")
    assert client.post("/verify", json=body, headers={"X-API-Key": ""}).status_code == 401
    assert server == []


def test_scout_takes_statuses_from_the_server(server):
    domain = _domain()
    own = RemoteVerifier("https://check.example", "secret")
    addresses = [f"ok{i}@{domain}" for i in range(150)] + [f"gone@{domain}"]

    async def run():
        return await own.problem(), await verify.verify_addresses(addresses, inn="9", remote=own)

    problem, got = asyncio.run(run())
    assert problem == "" and [len(b) for b in server] == [100, 51]
    assert got[f"ok149@{domain}"][0] == "verified" and got[f"gone@{domain}"][0] == "invalid"


def test_bad_key_is_named(server):
    assert asyncio.run(RemoteVerifier("https://check.example", "wrong").problem()) == "ключ не подходит"


def test_silent_server_leaves_mx_check_and_is_dropped_after_three_fails(monkeypatch):
    real = httpx.AsyncClient
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(502)

    monkeypatch.setattr(
        remote_module.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    monkeypatch.setattr(verify, "lookup_mx", lambda _domain: ("ok", ["mx.firma.ru"]))
    own = RemoteVerifier("https://check.example", "secret")
    for _ in range(5):
        domain = _domain()
        got = asyncio.run(verify.verify_addresses([f"a@{domain}"], remote=own))
        assert got[f"a@{domain}"][0] == "mx_ok"
    assert len(calls) == 3 and own.stopped
