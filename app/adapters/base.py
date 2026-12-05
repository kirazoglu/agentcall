"""Abstract adapter protocol.

The core never imports a concrete carrier or provider. Everything it needs is expressed here:

* ``Capabilities``: which call directions and which media formats an adapter can handle.
  Media formats are opaque strings like ``ws-stream:pcmu@8000`` and compatibility is a plain
  set intersection, so a new transport (SIP, PCM16 websockets, ...) is just a new string.
* ``CarrierAdapter``: places / hangs up calls and attaches numbers at a telephony carrier.
  Its live audio leg is exposed to the bridge as a ``CarrierStream``.
* ``ProviderAdapter``: validates agent bindings and opens a ``ProviderSession`` that consumes
  caller audio and yields normalized ``ProviderEvent``s.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncIterator, ClassVar

if TYPE_CHECKING:
    from ..models import Call, CarrierConnection, ConversationProvider, PhoneNumber
    from ..runtime import Runtime

INBOUND = "inbound"
OUTBOUND = "outbound"

# Well-known media format identifiers (adapters may define others).
WS_PCMU_8K = "ws-stream:pcmu@8000"
WS_PCM16_16K = "ws-stream:pcm16@16000"


@dataclass
class Capabilities:
    directions: set[str] = field(default_factory=lambda: {INBOUND, OUTBOUND})
    media: list[str] = field(default_factory=lambda: [WS_PCMU_8K])

    def to_dict(self) -> dict:
        return {"directions": sorted(self.directions), "media": list(self.media)}


@dataclass
class Issue:
    code: str
    message: str
    severity: str = "error"  # error | warning

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "severity": self.severity}


def config_list(config: dict, key: str, default: list[str]) -> list[str]:
    v = config.get(key)
    if v is None:
        return list(default)
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return [str(x) for x in v]


class _AdapterBase(ABC):
    kind: ClassVar[str]
    title: ClassVar[str]
    description: ClassVar[str] = ""
    config_fields: ClassVar[dict[str, str]] = {}
    secret_fields: ClassVar[dict[str, str]] = {}
    required_secrets: ClassVar[tuple[str, ...]] = ()
    endpoint_config_keys: ClassVar[tuple[str, ...]] = ()  # keys that redirect traffic (guarded)
    is_test_adapter: ClassVar[bool] = False

    def describe(self) -> dict:
        return {
            "kind": self.kind,
            "title": self.title,
            "description": self.description,
            "config_fields": self.config_fields,
            "secret_fields": self.secret_fields,
            "required_secrets": list(self.required_secrets),
            "test_adapter": self.is_test_adapter,
        }

    def _missing_secrets(self, rt: "Runtime", stored: dict) -> list[Issue]:
        out = []
        for name in self.required_secrets:
            if not rt.secrets.resolve(stored, name):
                out.append(Issue("secret_missing", f"secret '{name}' is not set or its environment variable is empty"))
        return out


# --------------------------------------------------------------------------- carriers


class CarrierEvent:
    __slots__ = ("type", "audio", "data")

    def __init__(self, type: str, audio: bytes = b"", data: dict | None = None):
        self.type = type  # audio | dtmf | mark | stop
        self.audio = audio
        self.data = data or {}


class CarrierStream(ABC):
    """The live audio leg of a call, as seen by the bridge."""

    media_format: str = WS_PCMU_8K

    @abstractmethod
    async def receive(self) -> CarrierEvent | None: ...

    @abstractmethod
    async def send_audio(self, audio: bytes) -> None: ...

    @abstractmethod
    async def clear(self) -> None: ...

    async def close(self) -> None:  # pragma: no cover - optional
        return None


@dataclass
class PlaceCallResult:
    carrier_call_ref: str | None
    status: str = "dialing"
    info: dict = field(default_factory=dict)


class CarrierAdapter(_AdapterBase):
    @abstractmethod
    def capabilities(self, conn: "CarrierConnection") -> Capabilities: ...

    def check_config(self, rt: "Runtime", conn: "CarrierConnection") -> list[Issue]:
        return self._missing_secrets(rt, conn.secrets)

    @abstractmethod
    async def place_call(self, rt: "Runtime", conn: "CarrierConnection", call: "Call",
                         number: "PhoneNumber") -> PlaceCallResult: ...

    @abstractmethod
    async def hangup(self, rt: "Runtime", conn: "CarrierConnection", call: "Call") -> None: ...

    async def attach_number(self, rt: "Runtime", conn: "CarrierConnection", e164: str,
                            configure_webhooks: bool = False) -> dict:
        """Look the number up at the carrier (and optionally point its webhooks at the gateway)."""
        return {"carrier_ref": None, "capabilities": ["voice"], "info": {"verified": False}}

    def inbound_webhook_url(self, rt: "Runtime", conn: "CarrierConnection") -> str | None:
        return None

    def build_router(self, rt: "Runtime"):
        """Optional carrier-specific HTTP/WebSocket routes (webhooks, media streams), mounted under
        /carriers/<kind>. The core API never depends on them."""
        return None


# --------------------------------------------------------------------------- providers


@dataclass
class ProviderEvent:
    type: str  # audio | clear | transcript | result | end | error | session | log
    audio: bytes = b""
    role: str | None = None
    text: str | None = None
    data: dict = field(default_factory=dict)


@dataclass
class SessionSpec:
    call_id: str
    direction: str
    from_e164: str
    to_e164: str
    task: str | None
    media_format: str
    agent: dict[str, Any]  # snapshot: name, instructions, greeting, language, voice, settings
    remote_agent_ref: str | None
    settings: dict[str, Any]  # agent.settings merged with binding.settings
    provider_name: str
    provider_config: dict[str, Any]
    provider_secrets: dict[str, Any]  # stored (encrypted/env) form; resolve via rt.secrets


class ProviderSession(ABC):
    @abstractmethod
    async def send_audio(self, audio: bytes) -> None: ...

    @abstractmethod
    def events(self) -> AsyncIterator[ProviderEvent]: ...

    @abstractmethod
    async def close(self) -> None: ...

    async def send_dtmf(self, digit: str) -> None:  # optional
        return None


class ProviderAdapter(_AdapterBase):
    @abstractmethod
    def capabilities(self, provider: "ConversationProvider") -> Capabilities: ...

    def check_config(self, rt: "Runtime", provider: "ConversationProvider") -> list[Issue]:
        return self._missing_secrets(rt, provider.secrets)

    def check_binding(self, provider: "ConversationProvider", agent: dict, remote_agent_ref: str | None,
                      settings: dict) -> list[Issue]:
        return []

    @abstractmethod
    async def open_session(self, rt: "Runtime", spec: SessionSpec) -> ProviderSession: ...


def compose_instructions(spec: SessionSpec) -> str:
    """Provider-neutral prompt assembly used by adapters that run the agent locally."""
    agent = spec.agent
    parts = []
    base = spec.settings.get("instructions") or agent.get("instructions") or ""
    if base:
        parts.append(base.strip())
    lang = spec.settings.get("language") or agent.get("language")
    if lang:
        parts.append(f"Speak in this language unless the other party clearly prefers another: {lang}.")
    if spec.direction == OUTBOUND:
        parts.append(f"You are placing an outbound phone call from {spec.from_e164} to {spec.to_e164}.")
    else:
        parts.append(f"You are answering an inbound phone call from {spec.from_e164} to {spec.to_e164}.")
    if spec.task:
        parts.append(f"Task for this call: {spec.task.strip()}")
    parts.append("Keep answers short and natural for a phone conversation. When the conversation is "
                 "finished, call report_call_result with a short outcome, then call end_call.")
    return "\n\n".join(parts)
