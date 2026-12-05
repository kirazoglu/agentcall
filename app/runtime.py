"""Process-wide runtime container shared by REST, MCP, webhooks and background tasks."""
from __future__ import annotations

import asyncio
import logging

from .config import Settings
from .db import make_engine, make_sessionmaker
from .security import SecretBox

log = logging.getLogger("gateway.runtime")


class Runtime:
    def __init__(self, settings: Settings):
        from .services.calls import CallManager

        self.settings = settings
        self.engine = make_engine(settings.database_url)
        self.sessionmaker = make_sessionmaker(self.engine)
        self.secrets = SecretBox(settings.secret_key)
        self.calls = CallManager(self)
        self._tasks: set[asyncio.Task] = set()

    def session(self):
        return self.sessionmaker()

    def spawn(self, coro, name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)

        def _done(t: asyncio.Task):
            self._tasks.discard(t)
            if not t.cancelled() and t.exception():
                log.error("background task %s failed", name, exc_info=t.exception())

        task.add_done_callback(_done)
        return task

    def endpoint(self, config: dict, key: str, default: str) -> str:
        """Endpoint overrides are honoured only when explicitly enabled (prevents credential redirection)."""
        value = (config or {}).get(key)
        if value and self.settings.allow_endpoint_overrides:
            return str(value).rstrip("/")
        return default

    async def shutdown(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await self.engine.dispose()
