"""OpenAI Realtime API (GA) provider adapter over WebSocket.

Agent definition lives in the gateway (instructions, greeting, voice). Optionally the mapping's
remote_agent_ref can point at a stored OpenAI prompt (pmpt_...), sent as session.prompt.
Audio is passed through untouched as G.711 mu-law (audio/pcmu), so no transcoding happens.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import TYPE_CHECKING, AsyncIterator

import websockets

from ..base import (INBOUND, OUTBOUND, WS_PCMU_8K, Capabilities, Issue, ProviderAdapter, ProviderEvent,
                    ProviderSession, SessionSpec, compose_instructions)

if TYPE_CHECKING:
    from ...runtime import Runtime

log = logging.getLogger("gateway.openai")
DEFAULT_WS = "wss://api.openai.com/v1/realtime"
DEFAULT_MODEL = "gpt-realtime-2.1"

TOOLS = [
    {"type": "function", "name": "report_call_result",
     "description": "Record the outcome of this phone call for the operator.",
     "parameters": {"type": "object", "properties": {
         "outcome": {"type": "string", "description": "short machine-friendly outcome, e.g. booked, declined, voicemail"},
         "summary": {"type": "string", "description": "one or two sentence summary"},
         "data": {"type": "object", "description": "any structured details collected"}},
         "required": ["outcome", "summary"]}},
    {"type": "function", "name": "end_call",
     "description": "Hang up the phone call after saying goodbye.",
     "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}}},
]


class OpenAIRealtimeSession(ProviderSession):
    def __init__(self, ws, spec: SessionSpec):
        self.ws = ws
        self.spec = spec
        self.q: asyncio.Queue[ProviderEvent | None] = asyncio.Queue()
        self._reader = asyncio.create_task(self._read())
        self._pending_end: str | None = None
        self._current_item: str | None = None
        self._item_audio_bytes = 0
        self._closed = False

    async def send_audio(self, audio: bytes) -> None:
        if self._closed:
            return
        try:
            await self.ws.send(json.dumps({"type": "input_audio_buffer.append",
                                           "audio": base64.b64encode(audio).decode()}))
        except websockets.ConnectionClosed:
            self._closed = True

    async def _send(self, obj: dict) -> None:
        try:
            await self.ws.send(json.dumps(obj))
        except websockets.ConnectionClosed:
            self._closed = True

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                ev = json.loads(raw)
                t = ev.get("type", "")
                if t == "response.output_audio.delta":
                    item = ev.get("item_id")
                    if item != self._current_item:
                        self._current_item, self._item_audio_bytes = item, 0
                    audio = base64.b64decode(ev.get("delta", ""))
                    self._item_audio_bytes += len(audio)
                    self.q.put_nowait(ProviderEvent("audio", audio=audio))
                elif t == "input_audio_buffer.speech_started":
                    self.q.put_nowait(ProviderEvent("clear"))
                    if self._current_item:
                        # mu-law 8 kHz: 8 bytes per millisecond
                        await self._send({"type": "conversation.item.truncate", "item_id": self._current_item,
                                          "content_index": 0, "audio_end_ms": self._item_audio_bytes // 8})
                        self._current_item = None
                elif t == "response.output_audio_transcript.done":
                    self.q.put_nowait(ProviderEvent("transcript", role="agent", text=ev.get("transcript", "")))
                elif t == "conversation.item.input_audio_transcription.completed":
                    self.q.put_nowait(ProviderEvent("transcript", role="caller", text=ev.get("transcript", "")))
                elif t == "response.function_call_arguments.done":
                    await self._on_function(ev)
                elif t == "response.done":
                    if self._pending_end:
                        # let the goodbye audio drain on the carrier before hanging up
                        await asyncio.sleep(float(self.spec.provider_config.get("hangup_delay_s", 1.5)))
                        self.q.put_nowait(ProviderEvent("end", data={"reason": self._pending_end}))
                        self._pending_end = None
                elif t == "session.created":
                    self.q.put_nowait(ProviderEvent("session", data={"session_ref": ev.get("session", {}).get("id")}))
                elif t == "error":
                    self.q.put_nowait(ProviderEvent("error", text=json.dumps(ev.get("error", ev))[:500]))
        except websockets.ConnectionClosed as e:
            log.info("openai realtime closed: %s", e)
        except Exception as e:  # pragma: no cover
            log.exception("openai realtime reader failed")
            self.q.put_nowait(ProviderEvent("error", text=str(e)))
        finally:
            self.q.put_nowait(ProviderEvent("end", data={"reason": "provider_closed"}))
            self.q.put_nowait(None)

    async def _on_function(self, ev: dict) -> None:
        name, call_id = ev.get("name"), ev.get("call_id")
        try:
            args = json.loads(ev.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        if name == "report_call_result":
            self.q.put_nowait(ProviderEvent("result", data=args))
            output = {"ok": True}
        elif name == "end_call":
            self._pending_end = "agent_hangup"
            output = {"ok": True}
        else:
            output = {"error": f"unknown tool {name}"}
        await self._send({"type": "conversation.item.create",
                          "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(output)}})
        if name != "end_call":
            await self._send({"type": "response.create"})

    async def events(self) -> AsyncIterator[ProviderEvent]:
        while True:
            ev = await self.q.get()
            if ev is None:
                return
            yield ev

    async def close(self) -> None:
        self._closed = True
        try:
            await self.ws.close()
        except Exception:
            pass
        self._reader.cancel()
        self.q.put_nowait(None)


class OpenAIRealtimeProvider(ProviderAdapter):
    kind = "openai_realtime"
    title = "OpenAI Realtime"
    description = "Speech-to-speech via the OpenAI Realtime API (GA) over WebSocket, mu-law passthrough."
    config_fields = {
        "model": f"realtime model (default {DEFAULT_MODEL})",
        "voice": "default voice, e.g. marin, cedar (default marin)",
        "transcription_model": "input transcription model (default gpt-4o-mini-transcribe; '' disables)",
        "turn_detection": "server_vad | semantic_vad (default server_vad)",
        "speak_first": "bool: agent greets first (default true)",
        "ws_url": "override WebSocket URL (only if GATEWAY_ALLOW_ENDPOINT_OVERRIDES=true)",
    }
    secret_fields = {"api_key": "OpenAI API key (use 'env:OPENAI_API_KEY')"}
    required_secrets = ("api_key",)
    endpoint_config_keys = ("ws_url",)

    def capabilities(self, provider) -> Capabilities:
        return Capabilities(directions={INBOUND, OUTBOUND}, media=[WS_PCMU_8K])

    def check_binding(self, provider, agent, remote_agent_ref, settings) -> list[Issue]:
        issues = []
        if remote_agent_ref and not remote_agent_ref.startswith("pmpt_"):
            issues.append(Issue("remote_agent_ref_invalid",
                                "for OpenAI Realtime remote_agent_ref must be a stored prompt id (pmpt_...)"))
        if not (settings.get("instructions") or agent.get("instructions") or remote_agent_ref):
            issues.append(Issue("instructions_missing",
                                "agent needs instructions (on the agent, in mapping settings, or a pmpt_ remote_agent_ref)"))
        return issues

    def session_update(self, spec: SessionSpec) -> dict:
        cfg = spec.provider_config
        s = spec.settings
        voice = s.get("voice") or spec.agent.get("voice") or cfg.get("voice") or "marin"
        audio_in: dict = {"format": {"type": "audio/pcmu"},
                          "turn_detection": {"type": s.get("turn_detection") or cfg.get("turn_detection") or "server_vad"}}
        tmodel = cfg.get("transcription_model", "gpt-4o-mini-transcribe")
        if tmodel:
            audio_in["transcription"] = {"model": tmodel}
        session: dict = {
            "type": "realtime",
            "instructions": compose_instructions(spec),
            "output_modalities": ["audio"],
            "audio": {"input": audio_in, "output": {"format": {"type": "audio/pcmu"}, "voice": voice}},
            "tools": TOOLS,
            "tool_choice": "auto",
        }
        if spec.remote_agent_ref:
            prompt = {"id": spec.remote_agent_ref}
            if s.get("prompt_version"):
                prompt["version"] = str(s["prompt_version"])
            prompt["variables"] = {"task": spec.task or "", "from_number": spec.from_e164, "to_number": spec.to_e164}
            session["prompt"] = prompt
        return {"type": "session.update", "session": session}

    async def open_session(self, rt: "Runtime", spec: SessionSpec) -> ProviderSession:
        cfg = spec.provider_config
        model = spec.settings.get("model") or cfg.get("model") or DEFAULT_MODEL
        url = f"{rt.endpoint(cfg, 'ws_url', DEFAULT_WS)}?model={model}"
        key = rt.secrets.resolve(spec.provider_secrets, "api_key") or ""
        ws = await websockets.connect(url, additional_headers={"Authorization": f"Bearer {key}"},
                                      max_size=None, open_timeout=10)
        sess = OpenAIRealtimeSession(ws, spec)
        await sess._send(self.session_update(spec))
        speak_first = spec.settings.get("speak_first", cfg.get("speak_first", True))
        if speak_first:
            greeting = spec.settings.get("greeting") or spec.agent.get("greeting")
            instr = (f"Start the call by saying: {greeting}" if greeting else "Start the call with a short greeting.")
            await sess._send({"type": "response.create", "response": {"instructions": instr}})
        return sess
