"""ElevenLabs Agents (Conversational AI) provider adapter over WebSocket.

The agent itself lives at ElevenLabs: the mapping's remote_agent_ref holds the ElevenLabs
agent_id. The gateway passes call context as dynamic variables and, if enabled in mapping
settings, conversation overrides. For phone audio the ElevenLabs agent must be configured with
mu-law 8000 Hz input and output (the adapter checks this at session start).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import TYPE_CHECKING, AsyncIterator

import httpx
import websockets

from ..base import (INBOUND, OUTBOUND, WS_PCMU_8K, Capabilities, Issue, ProviderAdapter, ProviderEvent,
                    ProviderSession, SessionSpec)

if TYPE_CHECKING:
    from ...runtime import Runtime

log = logging.getLogger("gateway.elevenlabs")
DEFAULT_API = "https://api.elevenlabs.io"
DEFAULT_WS = "wss://api.elevenlabs.io"
PHONE_FORMAT = "ulaw_8000"


class ElevenLabsSession(ProviderSession):
    def __init__(self, ws, spec: SessionSpec):
        self.ws = ws
        self.spec = spec
        self.q: asyncio.Queue[ProviderEvent | None] = asyncio.Queue()
        self._closed = False
        self._reader = asyncio.create_task(self._read())

    async def _send(self, obj: dict) -> None:
        try:
            await self.ws.send(json.dumps(obj))
        except websockets.ConnectionClosed:
            self._closed = True

    async def send_audio(self, audio: bytes) -> None:
        if not self._closed:
            await self._send({"user_audio_chunk": base64.b64encode(audio).decode()})

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                ev = json.loads(raw)
                t = ev.get("type")
                if t == "audio":
                    b64 = (ev.get("audio_event") or {}).get("audio_base_64", "")
                    if b64:
                        self.q.put_nowait(ProviderEvent("audio", audio=base64.b64decode(b64)))
                elif t == "interruption":
                    self.q.put_nowait(ProviderEvent("clear"))
                elif t == "ping":
                    pe = ev.get("ping_event") or {}
                    await self._send({"type": "pong", "event_id": pe.get("event_id")})
                elif t == "agent_response":
                    text = (ev.get("agent_response_event") or {}).get("agent_response", "")
                    self.q.put_nowait(ProviderEvent("transcript", role="agent", text=text))
                elif t == "user_transcript":
                    text = (ev.get("user_transcription_event") or {}).get("user_transcript", "")
                    self.q.put_nowait(ProviderEvent("transcript", role="caller", text=text))
                elif t == "conversation_initiation_metadata":
                    meta = ev.get("conversation_initiation_metadata_event") or {}
                    self.q.put_nowait(ProviderEvent("session", data={"session_ref": meta.get("conversation_id")}))
                    bad = {k: meta.get(k) for k in ("user_input_audio_format", "agent_output_audio_format")
                           if meta.get(k) and meta.get(k) != PHONE_FORMAT}
                    if bad:
                        self.q.put_nowait(ProviderEvent("error", text=(
                            f"ElevenLabs agent audio format must be {PHONE_FORMAT} for phone calls; got {bad}. "
                            "Change the agent's input/output audio format in ElevenLabs.")))
                        self.q.put_nowait(ProviderEvent("end", data={"reason": "provider_audio_format_mismatch"}))
                elif t == "client_tool_call":
                    tc = ev.get("client_tool_call") or {}
                    if tc.get("tool_name") == "report_call_result":
                        self.q.put_nowait(ProviderEvent("result", data=tc.get("parameters") or {}))
                    await self._send({"type": "client_tool_result", "tool_call_id": tc.get("tool_call_id"),
                                      "result": "ok", "is_error": False})
        except websockets.ConnectionClosed as e:
            log.info("elevenlabs closed: %s", e)
        except Exception as e:  # pragma: no cover
            log.exception("elevenlabs reader failed")
            self.q.put_nowait(ProviderEvent("error", text=str(e)))
        finally:
            # ElevenLabs closes the socket when the agent ends the conversation (end_call system tool)
            self.q.put_nowait(ProviderEvent("end", data={"reason": "provider_closed"}))
            self.q.put_nowait(None)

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


class ElevenLabsProvider(ProviderAdapter):
    kind = "elevenlabs"
    title = "ElevenLabs Agents"
    description = "Conversations run by an ElevenLabs agent (remote_agent_ref = agent_id) over WebSocket."
    config_fields = {
        "use_signed_url": "bool: fetch a signed URL with the API key (default true when api_key is set)",
        "api_base": "override REST base (only if GATEWAY_ALLOW_ENDPOINT_OVERRIDES=true)",
        "ws_base": "override WebSocket base (only if GATEWAY_ALLOW_ENDPOINT_OVERRIDES=true)",
    }
    secret_fields = {"api_key": "ElevenLabs API key (use 'env:ELEVENLABS_API_KEY'); optional for public agents"}
    endpoint_config_keys = ("api_base", "ws_base")

    def capabilities(self, provider) -> Capabilities:
        return Capabilities(directions={INBOUND, OUTBOUND}, media=[WS_PCMU_8K])

    def check_binding(self, provider, agent, remote_agent_ref, settings) -> list[Issue]:
        issues = []
        if not remote_agent_ref:
            issues.append(Issue("remote_agent_ref_required",
                                "ElevenLabs mappings need remote_agent_ref = the ElevenLabs agent_id"))
        overrides = settings.get("overrides") or []
        unknown = set(overrides) - {"prompt", "first_message", "language", "voice"}
        if unknown:
            issues.append(Issue("settings_invalid", f"unsupported overrides {sorted(unknown)}"))
        return issues

    def initiation_message(self, spec: SessionSpec) -> dict:
        dyn = {"gateway_call_id": spec.call_id, "direction": spec.direction, "from_number": spec.from_e164,
               "to_number": spec.to_e164, "task": spec.task or ""}
        dyn.update(spec.settings.get("dynamic_variables") or {})
        msg: dict = {"type": "conversation_initiation_client_data", "dynamic_variables": dyn}
        overrides = set(spec.settings.get("overrides") or [])
        agent_o: dict = {}
        if "prompt" in overrides:
            from ..base import compose_instructions
            agent_o["prompt"] = {"prompt": compose_instructions(spec)}
        if "first_message" in overrides and (spec.settings.get("greeting") or spec.agent.get("greeting")):
            agent_o["first_message"] = spec.settings.get("greeting") or spec.agent.get("greeting")
        if "language" in overrides and (spec.settings.get("language") or spec.agent.get("language")):
            agent_o["language"] = spec.settings.get("language") or spec.agent.get("language")
        cfg_o: dict = {}
        if agent_o:
            cfg_o["agent"] = agent_o
        if "voice" in overrides and spec.settings.get("voice_id"):
            cfg_o["tts"] = {"voice_id": spec.settings["voice_id"]}
        if cfg_o:
            msg["conversation_config_override"] = cfg_o
        return msg

    async def open_session(self, rt: "Runtime", spec: SessionSpec) -> ProviderSession:
        cfg = spec.provider_config
        agent_id = spec.remote_agent_ref
        key = rt.secrets.resolve(spec.provider_secrets, "api_key")
        use_signed = cfg.get("use_signed_url", bool(key))
        if use_signed:
            base = rt.endpoint(cfg, "api_base", DEFAULT_API)
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"{base}/v1/convai/conversation/get-signed-url",
                                params={"agent_id": agent_id}, headers={"xi-api-key": key or ""})
            r.raise_for_status()
            url = r.json()["signed_url"]
        else:
            url = f"{rt.endpoint(cfg, 'ws_base', DEFAULT_WS)}/v1/convai/conversation?agent_id={agent_id}"
        ws = await websockets.connect(url, max_size=None, open_timeout=10)
        sess = ElevenLabsSession(ws, spec)
        await sess._send(self.initiation_message(spec))
        return sess
