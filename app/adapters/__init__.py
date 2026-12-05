"""Adapter registry. Adding a carrier or provider = writing an adapter and registering it here
(or calling register_* from a plugin module listed in GATEWAY_ADAPTER_MODULES)."""
from __future__ import annotations

import importlib
import os

from ..errors import BadRequest
from .base import CarrierAdapter, ProviderAdapter

CARRIERS: dict[str, CarrierAdapter] = {}
PROVIDERS: dict[str, ProviderAdapter] = {}


def register_carrier(adapter: CarrierAdapter) -> None:
    CARRIERS[adapter.kind] = adapter


def register_provider(adapter: ProviderAdapter) -> None:
    PROVIDERS[adapter.kind] = adapter


def carrier(kind: str) -> CarrierAdapter:
    try:
        return CARRIERS[kind]
    except KeyError:
        raise BadRequest(f"unknown carrier adapter '{kind}'", {"available": sorted(CARRIERS)})


def provider(kind: str) -> ProviderAdapter:
    try:
        return PROVIDERS[kind]
    except KeyError:
        raise BadRequest(f"unknown provider adapter '{kind}'", {"available": sorted(PROVIDERS)})


def _load_builtin() -> None:
    from .carriers.test import TestCarrier
    from .carriers.twilio import TwilioCarrier
    from .providers.elevenlabs import ElevenLabsProvider
    from .providers.openai_realtime import OpenAIRealtimeProvider
    from .providers.test import TestProvider

    register_carrier(TestCarrier())
    register_carrier(TwilioCarrier())
    register_provider(TestProvider())
    register_provider(OpenAIRealtimeProvider())
    register_provider(ElevenLabsProvider())

    for mod in filter(None, (m.strip() for m in os.environ.get("GATEWAY_ADAPTER_MODULES", "").split(","))):
        importlib.import_module(mod)  # module calls register_carrier/register_provider


_load_builtin()
