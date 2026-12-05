"""In-process test conversation provider. Reports exactly which agent, binding settings and
remote reference it was started with, so many-to-many mappings can be verified end to end."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, AsyncIterator

from ..base import (INBOUND, OUTBOUND, WS_PCMU_8K, Capabilities, Issue, ProviderAdapter, ProviderEvent,
                    ProviderSession, SessionSpec, config_list)

if TYPE_CHECKING:
    from ...runtime import Runtime


class TestSession(ProviderSession):
    def __init__(self, spec: SessionSpec, end_after_frames: int):
        self.spec = spec
        self.end_after = end_after_frames
        self.frames = 0
        self.q: asyncio.Queue[ProviderEvent | None] = asyncio.Queue()
        greeting = spec.settings.get("greeting") or spec.agent.get("greeting") or "Hello"
        self.q.put_nowait(ProviderEvent("session", data={"session_ref": f"TEST-{spec.call_id}"}))
        self.q.put_nowait(ProviderEvent("transcript", role="agent",
                                        text=f"[{spec.provider_name}/{spec.agent['name']}] {greeting}"))
        self._done = False

    async def send_audio(self, audio: bytes) -> None:
        if self._done:
            return
        self.frames += 1
        if self.frames >= self.end_after:
            self._done = True
            self.q.put_nowait(ProviderEvent("audio", audio=audio))  # echo once
            self.q.put_nowait(ProviderEvent("transcript", role="agent", text=f"Received {self.frames} frames. Goodbye."))
            self.q.put_nowait(ProviderEvent("result", data={
                "outcome": "completed",
                "provider": self.spec.provider_name,
                "agent": self.spec.agent["name"],
                "remote_agent_ref": self.spec.remote_agent_ref,
                "settings": self.spec.settings,
                "task": self.spec.task,
                "direction": self.spec.direction,
                "media_format": self.spec.media_format,
                "frames_received": self.frames,
            }))
            self.q.put_nowait(ProviderEvent("end", data={"reason": "agent_completed"}))

    async def events(self) -> AsyncIterator[ProviderEvent]:
        while True:
            ev = await self.q.get()
            if ev is None:
                return
            yield ev

    async def close(self) -> None:
        self.q.put_nowait(None)


class TestProvider(ProviderAdapter):
    kind = "test"
    title = "Test provider (simulated)"
    description = "Deterministic in-process provider for tests and demos."
    is_test_adapter = True
    config_fields = {
        "directions": "list: inbound/outbound (default both)",
        "media": f"list of media formats (default [{WS_PCMU_8K}])",
        "requires_remote_agent_ref": "bool: binding must carry remote_agent_ref (default false)",
        "end_after_frames": "agent ends the call after N caller frames (default 10)",
    }

    def capabilities(self, provider) -> Capabilities:
        cfg = provider.config or {}
        return Capabilities(directions=set(config_list(cfg, "directions", [INBOUND, OUTBOUND])),
                            media=config_list(cfg, "media", [WS_PCMU_8K]))

    def check_binding(self, provider, agent, remote_agent_ref, settings) -> list[Issue]:
        if (provider.config or {}).get("requires_remote_agent_ref") and not remote_agent_ref:
            return [Issue("remote_agent_ref_required", f"provider '{provider.name}' needs a remote_agent_ref on the mapping")]
        return []

    async def open_session(self, rt: "Runtime", spec: SessionSpec) -> ProviderSession:
        return TestSession(spec, int(spec.provider_config.get("end_after_frames", 10)))
