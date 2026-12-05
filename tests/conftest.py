"""Test harness: runs the real ASGI app under uvicorn in a background thread so that HTTP, WebSockets,
OAuth and the MCP Streamable HTTP transport are exercised exactly as in production.

Set TEST_DATABASE_URL=postgresql://... to run the whole suite against Postgres."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time

import httpx
import pytest
import uvicorn

os.environ.setdefault("GATEWAY_SECRET_KEY", "test-secret-key")

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

ADMIN = "admin-test-token"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    def __init__(self, app_factory, port: int | None = None):
        self.app_factory = app_factory
        self.port = port or free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.thread = None

    def start(self):
        app = self.app_factory()
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", ws="websockets-sansio",
                                lifespan="on")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def stop(self):
        if self.server:
            self.server.should_exit = True
            self.thread.join(timeout=10)


def db_url(tmp_path) -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    return f"sqlite+aiosqlite:///{tmp_path}/gateway.db"


async def _reset_postgres(url: str):
    from app.db import Base, make_engine
    import app.models  # noqa: F401
    eng = make_engine(Settings.from_env(database_url=url).database_url)
    async with eng.begin() as c:
        await c.run_sync(Base.metadata.drop_all)
    await eng.dispose()


@pytest.fixture
def settings_factory(tmp_path):
    url = db_url(tmp_path)
    if os.environ.get("TEST_DATABASE_URL"):
        asyncio.run(_reset_postgres(url))
    port = free_port()

    def make(**over) -> Settings:
        base = dict(database_url=url, public_base_url=f"http://127.0.0.1:{port}", admin_token=ADMIN,
                    allow_endpoint_overrides=True, secret_key="test-secret-key")
        base.update(over)
        return Settings.from_env(**base)

    make.port = port
    return make


@pytest.fixture
def live(settings_factory):
    srv = LiveServer(lambda: create_app(settings_factory()), port=settings_factory.port).start()
    yield srv
    srv.stop()


@pytest.fixture
async def api(live):
    async with httpx.AsyncClient(base_url=live.base, headers={"Authorization": f"Bearer {ADMIN}"}, timeout=30) as c:
        yield c


def ok(r: httpx.Response, status: int | tuple = (200, 201)) -> dict:
    st = (status,) if isinstance(status, int) else status
    assert r.status_code in st, f"{r.status_code}: {r.text}"
    return r.json()


async def wait_call(api: httpx.AsyncClient, call_id: str, terminal=True, timeout=15.0) -> dict:
    end = time.time() + timeout
    while True:
        c = ok(await api.get(f"/api/v1/calls/{call_id}"))
        if c["status"] in ("completed", "failed", "busy", "no_answer", "canceled", "rejected") or not terminal:
            return c
        if time.time() > end:
            raise AssertionError(f"call did not finish: {json.dumps(c)[:800]}")
        await asyncio.sleep(0.05)
