"""Serialization of core entities. Secrets are always redacted here; nothing else returns entities."""
from __future__ import annotations

from datetime import datetime

from .. import adapters
from ..models import (Agent, AgentProviderBinding, AuditEntry, Call, CarrierConnection, ConversationProvider,
                      InboundRoute, PhoneNumber)
from ..security import SecretBox


def _ts(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def carrier_view(rt, c: CarrierConnection) -> dict:
    d = {"id": c.id, "name": c.name, "adapter": c.adapter, "config": c.config or {},
         "secrets": SecretBox.redact(c.secrets), "enabled": c.enabled,
         "created_at": _ts(c.created_at), "updated_at": _ts(c.updated_at)}
    try:
        a = adapters.carrier(c.adapter)
        d["capabilities"] = a.capabilities(c).to_dict()
        d["inbound_webhook_url"] = a.inbound_webhook_url(rt, c)
        d["config_issues"] = [i.to_dict() for i in a.check_config(rt, c)]
    except Exception:
        d["capabilities"] = None
    return d


def ref_number(n: PhoneNumber) -> dict:
    return {"id": n.id, "e164": n.e164, "alias": n.alias}


def ref_named(x) -> dict:
    d = {"id": x.id, "name": x.name}
    if hasattr(x, "adapter"):
        d["adapter"] = x.adapter
    return d


def route_view(r: InboundRoute | None) -> dict | None:
    if r is None:
        return None
    return {"id": r.id, "phone_number": ref_number(r.phone_number), "agent": ref_named(r.agent),
            "provider": ref_named(r.provider), "task": r.task, "enabled": r.enabled,
            "updated_at": _ts(r.updated_at)}


def number_view(n: PhoneNumber, route: InboundRoute | None = None, include_route: bool = True) -> dict:
    d = {"id": n.id, "e164": n.e164, "alias": n.alias,
         "carrier_connection": ref_named(n.carrier_connection) if n.carrier_connection else None,
         "carrier_ref": n.carrier_ref, "capabilities": n.capabilities or [], "enabled": n.enabled,
         "meta": n.meta or {}, "created_at": _ts(n.created_at), "updated_at": _ts(n.updated_at)}
    if include_route:
        rv = route_view(route)
        if rv:
            rv = {k: v for k, v in rv.items() if k != "phone_number"}
        d["inbound_route"] = rv
    return d


def provider_view(rt, p: ConversationProvider) -> dict:
    d = {"id": p.id, "name": p.name, "adapter": p.adapter, "config": p.config or {},
         "secrets": SecretBox.redact(p.secrets), "enabled": p.enabled,
         "created_at": _ts(p.created_at), "updated_at": _ts(p.updated_at)}
    try:
        a = adapters.provider(p.adapter)
        d["capabilities"] = a.capabilities(p).to_dict()
        d["config_issues"] = [i.to_dict() for i in a.check_config(rt, p)]
    except Exception:
        d["capabilities"] = None
    return d


def agent_snapshot(a: Agent) -> dict:
    return {"id": a.id, "name": a.name, "description": a.description, "instructions": a.instructions,
            "greeting": a.greeting, "language": a.language, "voice": a.voice, "settings": a.settings or {}}


def agent_view(a: Agent, bindings: list[AgentProviderBinding] | None = None) -> dict:
    d = agent_snapshot(a)
    d.update({"enabled": a.enabled, "created_at": _ts(a.created_at), "updated_at": _ts(a.updated_at)})
    if bindings is not None:
        d["providers"] = [{"binding_id": b.id, "provider": ref_named(b.provider),
                           "remote_agent_ref": b.remote_agent_ref, "enabled": b.enabled} for b in bindings]
    return d


def binding_view(b: AgentProviderBinding) -> dict:
    return {"id": b.id, "agent": ref_named(b.agent), "provider": ref_named(b.provider),
            "remote_agent_ref": b.remote_agent_ref, "settings": b.settings or {}, "enabled": b.enabled,
            "updated_at": _ts(b.updated_at)}


def call_view(c: Call, live_transcript: list | None = None, names: dict | None = None) -> dict:
    names = names or {}
    return {
        "id": c.id, "direction": c.direction, "status": c.status,
        "from": c.from_e164, "to": c.to_e164,
        "phone_number_id": c.phone_number_id,
        "carrier_connection_id": c.carrier_connection_id,
        "provider": names.get("provider") or {"id": c.provider_id},
        "agent": names.get("agent") or {"id": c.agent_id},
        "binding_id": c.binding_id, "task": c.task,
        "carrier_call_ref": c.carrier_call_ref, "provider_session_ref": c.provider_session_ref,
        "requested_by": c.requested_by,
        "created_at": _ts(c.created_at), "answered_at": _ts(c.answered_at), "ended_at": _ts(c.ended_at),
        "duration_s": c.duration_s, "end_reason": c.end_reason, "error": c.error,
        "result": c.result, "transcript": live_transcript if live_transcript is not None else (c.transcript or []),
        "media_format": (c.meta or {}).get("media_format"),
    }


def audit_view(e: AuditEntry) -> dict:
    return {"id": e.id, "ts": _ts(e.ts), "actor": e.actor, "actor_kind": e.actor_kind, "source": e.source,
            "action": e.action, "entity_type": e.entity_type, "entity_id": e.entity_id, "changes": e.changes}
