"""Configuration use-cases (numbers, carrier connections, providers, agents, mappings, routes).

Both the REST API and the MCP tools call these functions; they are the only code that mutates
configuration, and every mutation is written to the audit log in the same transaction.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload  # noqa: F401

from .. import adapters
from ..adapters.base import INBOUND
from ..auth import Principal
from ..errors import BadRequest, Conflict, InvalidCombination, NotFound
from ..models import (Agent, AgentProviderBinding, CarrierConnection, ConversationProvider, InboundRoute,
                      PhoneNumber)
from ..security import new_id
from . import audit, resolve
from .validation import validate
from .views import (agent_snapshot, agent_view, binding_view, carrier_view, number_view, provider_view, route_view)

UNSET: Any = object()
_SECRETISH = re.compile(r"(api[_-]?key|token|secret|password|passwd|credential|private[_-]?key)", re.I)


def _clean_config(rt, adapter, config: dict | None) -> dict:
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise BadRequest("config must be an object")
    for k in config:
        if _SECRETISH.search(k):
            raise BadRequest(f"config key '{k}' looks like a credential; pass it in 'secrets' instead "
                             f"(preferably as 'env:VAR_NAME')")
        if k in adapter.endpoint_config_keys and config[k] and not rt.settings.allow_endpoint_overrides:
            raise BadRequest(f"config key '{k}' overrides a provider endpoint; this is disabled on this gateway "
                             "(GATEWAY_ALLOW_ENDPOINT_OVERRIDES=false)")
    return dict(config)


def _merge(old: dict | None, patch: dict | None) -> dict:
    out = dict(old or {})
    for k, v in (patch or {}).items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


async def _unique(db, model, name: str, exclude_id: str | None = None, label: str = "name") -> None:
    if not name or not name.strip():
        raise BadRequest(f"{label} must not be empty")
    row = (await db.execute(select(model).where(model.name_key == resolve.key(name)))).scalar_one_or_none()
    if row is not None and row.id != exclude_id:
        raise Conflict(f"a {model.__tablename__[:-1].replace('_', ' ')} named '{name}' already exists", {"id": row.id})


# ============================================================ carrier connections

async def list_carriers(rt, db) -> list[dict]:
    rows = (await db.execute(select(CarrierConnection).order_by(CarrierConnection.name))).scalars().all()
    return [carrier_view(rt, r) for r in rows]


async def get_carrier(rt, db, ref: str) -> dict:
    return carrier_view(rt, await resolve.carrier(db, ref))


async def create_carrier(rt, db, actor: Principal, name: str, adapter: str, config: dict | None = None,
                         secrets: dict | None = None, enabled: bool = True) -> dict:
    a = adapters.carrier(adapter)
    await _unique(db, CarrierConnection, name)
    row = CarrierConnection(id=new_id("car"), name=name.strip(), name_key=resolve.key(name), adapter=a.kind,
                            config=_clean_config(rt, a, config), secrets=rt.secrets.merge({}, secrets), enabled=enabled)
    db.add(row)
    await db.flush()
    after = carrier_view(rt, row)
    await audit.record(db, actor, "carrier_connection.create", "carrier_connection", row.id, None, after)
    return after


async def update_carrier(rt, db, actor: Principal, ref: str, name: str | None = None, config: dict | None = None,
                         secrets: dict | None = None, enabled: bool | None = None) -> dict:
    row = await resolve.carrier(db, ref)
    before = carrier_view(rt, row)
    a = adapters.carrier(row.adapter)
    if name is not None and name.strip() != row.name:
        await _unique(db, CarrierConnection, name, row.id)
        row.name, row.name_key = name.strip(), resolve.key(name)
    if config is not None:
        row.config = _clean_config(rt, a, _merge(row.config, config))
    if secrets is not None:
        row.secrets = rt.secrets.merge(row.secrets, secrets)
    if enabled is not None:
        row.enabled = enabled
    await db.flush()
    after = carrier_view(rt, row)
    await audit.record(db, actor, "carrier_connection.update", "carrier_connection", row.id, before, after)
    return after


# ============================================================ phone numbers

async def _number_view(db, n: PhoneNumber) -> dict:
    return number_view(n, await resolve.route_for(db, n.id))


async def list_numbers(rt, db) -> list[dict]:
    rows = (await db.execute(select(PhoneNumber).order_by(PhoneNumber.e164))).scalars().all()
    routes = {r.phone_number_id: r for r in (await db.execute(select(InboundRoute))).scalars().all()}
    return [number_view(n, routes.get(n.id)) for n in rows]


async def get_number(rt, db, ref: str) -> dict:
    return await _number_view(db, await resolve.number(db, ref))


async def _set_alias(db, row: PhoneNumber, alias: str | None) -> None:
    if alias is None or alias.strip() == "":
        row.alias, row.alias_key = None, None
        return
    k = resolve.key(alias)
    other = (await db.execute(select(PhoneNumber).where(PhoneNumber.alias_key == k))).scalar_one_or_none()
    if other is not None and other.id != row.id:
        raise Conflict(f"alias '{alias}' is already used by {other.e164}")
    row.alias, row.alias_key = alias.strip(), k


async def _sync_with_carrier(rt, row: PhoneNumber, conn: CarrierConnection, configure_webhooks: bool) -> dict:
    a = adapters.carrier(conn.adapter)
    info = await a.attach_number(rt, conn, row.e164, configure_webhooks=configure_webhooks)
    row.carrier_ref = info.get("carrier_ref") or row.carrier_ref
    if info.get("capabilities"):
        row.capabilities = list(info["capabilities"])
    row.meta = {**(row.meta or {}), "carrier_info": info.get("info", {})}
    return info


async def add_number(rt, db, actor: Principal, e164: str, carrier: str, alias: str | None = None,
                     capabilities: list[str] | None = None, carrier_ref: str | None = None,
                     verify_with_carrier: bool = False, configure_webhooks: bool = False,
                     meta: dict | None = None, enabled: bool = True) -> dict:
    e = resolve.normalize_e164(e164)
    if (await db.execute(select(PhoneNumber).where(PhoneNumber.e164 == e))).scalar_one_or_none():
        raise Conflict(f"{e} is already registered")
    conn = await resolve.carrier(db, carrier)
    row = PhoneNumber(id=new_id("num"), e164=e, carrier_connection_id=conn.id, carrier_ref=carrier_ref,
                      capabilities=capabilities or ["voice"], enabled=enabled, meta=meta or {})
    row.carrier_connection = conn
    await _set_alias(db, row, alias)
    if verify_with_carrier or configure_webhooks:
        await _sync_with_carrier(rt, row, conn, configure_webhooks)
    db.add(row)
    await db.flush()
    after = await _number_view(db, row)
    await audit.record(db, actor, "phone_number.add", "phone_number", row.id, None, after)
    return after


async def update_number(rt, db, actor: Principal, ref: str, alias: Any = UNSET, carrier: str | None = None,
                        enabled: bool | None = None, capabilities: list[str] | None = None,
                        carrier_ref: Any = UNSET, meta: dict | None = None,
                        verify_with_carrier: bool = False, configure_webhooks: bool = False) -> dict:
    row = await resolve.number(db, ref)
    before = await _number_view(db, row)
    if alias is not UNSET:
        await _set_alias(db, row, alias)
    if carrier is not None:
        conn = await resolve.carrier(db, carrier)
        row.carrier_connection_id, row.carrier_connection = conn.id, conn
    if enabled is not None:
        row.enabled = enabled
    if capabilities is not None:
        row.capabilities = list(capabilities)
    if carrier_ref is not UNSET:
        row.carrier_ref = carrier_ref
    if meta is not None:
        row.meta = _merge(row.meta, meta)
    if verify_with_carrier or configure_webhooks:
        await _sync_with_carrier(rt, row, row.carrier_connection, configure_webhooks)
    await db.flush()
    after = await _number_view(db, row)
    await audit.record(db, actor, "phone_number.update", "phone_number", row.id, before, after)
    return after


# ============================================================ providers

async def list_providers(rt, db) -> list[dict]:
    rows = (await db.execute(select(ConversationProvider).order_by(ConversationProvider.name))).scalars().all()
    return [provider_view(rt, r) for r in rows]


async def get_provider(rt, db, ref: str) -> dict:
    return provider_view(rt, await resolve.provider(db, ref))


async def create_provider(rt, db, actor: Principal, name: str, adapter: str, config: dict | None = None,
                          secrets: dict | None = None, enabled: bool = True) -> dict:
    a = adapters.provider(adapter)
    await _unique(db, ConversationProvider, name)
    row = ConversationProvider(id=new_id("prv"), name=name.strip(), name_key=resolve.key(name), adapter=a.kind,
                               config=_clean_config(rt, a, config), secrets=rt.secrets.merge({}, secrets),
                               enabled=enabled)
    db.add(row)
    await db.flush()
    after = provider_view(rt, row)
    await audit.record(db, actor, "provider.create", "provider", row.id, None, after)
    return after


async def update_provider(rt, db, actor: Principal, ref: str, name: str | None = None, config: dict | None = None,
                          secrets: dict | None = None, enabled: bool | None = None) -> dict:
    row = await resolve.provider(db, ref)
    before = provider_view(rt, row)
    a = adapters.provider(row.adapter)
    if name is not None and name.strip() != row.name:
        await _unique(db, ConversationProvider, name, row.id)
        row.name, row.name_key = name.strip(), resolve.key(name)
    if config is not None:
        row.config = _clean_config(rt, a, _merge(row.config, config))
    if secrets is not None:
        row.secrets = rt.secrets.merge(row.secrets, secrets)
    if enabled is not None:
        row.enabled = enabled
    await db.flush()
    after = provider_view(rt, row)
    await audit.record(db, actor, "provider.update", "provider", row.id, before, after)
    return after


# ============================================================ agents

async def _bindings(db, agent_id: str | None = None, provider_id: str | None = None) -> list[AgentProviderBinding]:
    q = select(AgentProviderBinding)
    if agent_id:
        q = q.where(AgentProviderBinding.agent_id == agent_id)
    if provider_id:
        q = q.where(AgentProviderBinding.provider_id == provider_id)
    return list((await db.execute(q)).scalars().all())


async def list_agents(rt, db) -> list[dict]:
    rows = (await db.execute(select(Agent).order_by(Agent.name))).scalars().all()
    allb = await _bindings(db)
    return [agent_view(a, [b for b in allb if b.agent_id == a.id]) for a in rows]


async def get_agent(rt, db, ref: str) -> dict:
    a = await resolve.agent(db, ref)
    return agent_view(a, await _bindings(db, agent_id=a.id))


_AGENT_FIELDS = ("description", "instructions", "greeting", "language", "voice")


async def create_agent(rt, db, actor: Principal, name: str, description: str | None = None,
                       instructions: str | None = None, greeting: str | None = None, language: str | None = None,
                       voice: str | None = None, settings: dict | None = None, enabled: bool = True) -> dict:
    await _unique(db, Agent, name)
    row = Agent(id=new_id("agt"), name=name.strip(), name_key=resolve.key(name), description=description,
                instructions=instructions, greeting=greeting, language=language, voice=voice,
                settings=settings or {}, enabled=enabled)
    db.add(row)
    await db.flush()
    after = agent_view(row, [])
    await audit.record(db, actor, "agent.create", "agent", row.id, None, after)
    return after


async def update_agent(rt, db, actor: Principal, ref: str, name: str | None = None, settings: dict | None = None,
                       enabled: bool | None = None, **fields) -> dict:
    row = await resolve.agent(db, ref)
    before = agent_view(row, await _bindings(db, agent_id=row.id))
    if name is not None and name.strip() != row.name:
        await _unique(db, Agent, name, row.id)
        row.name, row.name_key = name.strip(), resolve.key(name)
    for f in _AGENT_FIELDS:
        if f in fields and fields[f] is not None:
            setattr(row, f, fields[f] or None)  # "" clears
    if settings is not None:
        row.settings = _merge(row.settings, settings)
    if enabled is not None:
        row.enabled = enabled
    await db.flush()
    after = agent_view(row, await _bindings(db, agent_id=row.id))
    await audit.record(db, actor, "agent.update", "agent", row.id, before, after)
    return after


# ============================================================ mappings (agent <-> provider)

async def list_bindings(rt, db, agent: str | None = None, provider: str | None = None) -> list[dict]:
    aid = (await resolve.agent(db, agent)).id if agent else None
    pid = (await resolve.provider(db, provider)).id if provider else None
    return [binding_view(b) for b in await _bindings(db, aid, pid)]


async def bind(rt, db, actor: Principal, agent: str, provider: str, remote_agent_ref: Any = UNSET,
               settings: dict | None = None, enabled: bool | None = None) -> dict:
    """Create or update the mapping between an agent and a provider."""
    a = await resolve.agent(db, agent)
    p = await resolve.provider(db, provider)
    row = await resolve.binding_for(db, a.id, p.id)
    before = binding_view(row) if row else None
    if row is None:
        row = AgentProviderBinding(id=new_id("bnd"), agent_id=a.id, provider_id=p.id, settings={}, enabled=True)
        row.agent, row.provider = a, p
        db.add(row)
    if remote_agent_ref is not UNSET:
        row.remote_agent_ref = remote_agent_ref or None
    if settings is not None:
        row.settings = _merge(row.settings, settings)
    if enabled is not None:
        row.enabled = enabled
    issues = adapters.provider(p.adapter).check_binding(
        p, agent_snapshot(a), row.remote_agent_ref,
        {**(a.settings or {}), **(row.settings or {})})
    await db.flush()
    after = binding_view(row)
    await audit.record(db, actor, "mapping.create" if before is None else "mapping.update", "mapping", row.id,
                       before, after)
    after["issues"] = [i.to_dict() for i in issues]
    return after


async def unbind(rt, db, actor: Principal, agent: str, provider: str) -> dict:
    a = await resolve.agent(db, agent)
    p = await resolve.provider(db, provider)
    row = await resolve.binding_for(db, a.id, p.id)
    if row is None:
        raise NotFound(f"agent '{a.name}' is not mapped to provider '{p.name}'")
    used = (await db.execute(select(InboundRoute).where(InboundRoute.agent_id == a.id,
                                                         InboundRoute.provider_id == p.id))).scalars().all()
    if used:
        raise Conflict("mapping is used by inbound routes; change those routes first",
                       {"numbers": [r.phone_number.e164 for r in used]})
    before = binding_view(row)
    await db.delete(row)
    await db.flush()
    await audit.record(db, actor, "mapping.delete", "mapping", before["id"], before, None)
    return {"deleted": before}


# ============================================================ inbound routes

async def get_route(rt, db, number: str) -> dict:
    n = await resolve.number(db, number)
    r = await resolve.route_for(db, n.id)
    out = {"phone_number": number_view(n, include_route=False), "route": route_view(r)}
    if r:
        out["validation"] = await validate(rt, db, INBOUND, n, r.provider, r.agent)
    return out


async def set_route(rt, db, actor: Principal, number: str, agent: str, provider: str, task: Any = UNSET,
                    enabled: bool = True, force: bool = False) -> dict:
    n = await resolve.number(db, number)
    a = await resolve.agent(db, agent)
    p = await resolve.provider(db, provider)
    v = await validate(rt, db, INBOUND, n, p, a)
    if not v["valid"] and not force:
        raise InvalidCombination(f"inbound route for {n.e164} -> {a.name} via {p.name} is not valid; nothing was changed",
                                 v)
    row = await resolve.route_for(db, n.id)
    before = route_view(row)
    if row is None:
        row = InboundRoute(id=new_id("rte"), phone_number_id=n.id, agent_id=a.id, provider_id=p.id, enabled=enabled)
        db.add(row)
    row.agent_id, row.provider_id, row.enabled = a.id, p.id, enabled
    row.phone_number, row.agent, row.provider = n, a, p
    if task is not UNSET:
        row.task = task or None
    await db.flush()
    after = route_view(row)
    await audit.record(db, actor, "inbound_route.set", "inbound_route", n.id, before, after,
                       extra={"forced": True} if force and not v["valid"] else None)
    return {"route": after, "validation": v}


async def clear_route(rt, db, actor: Principal, number: str) -> dict:
    n = await resolve.number(db, number)
    row = await resolve.route_for(db, n.id)
    if row is None:
        raise NotFound(f"{n.e164} has no inbound route")
    before = route_view(row)
    await db.delete(row)
    await db.flush()
    await audit.record(db, actor, "inbound_route.clear", "inbound_route", n.id, before, None)
    return {"cleared": before}


# ============================================================ validation entry points

async def validate_outbound(rt, db, from_number: str, to: str, provider: str, agent: str) -> dict:
    n = await resolve.number(db, from_number)
    p = await resolve.provider(db, provider)
    a = await resolve.agent(db, agent)
    return await validate(rt, db, "outbound", n, p, a, destination=to)


async def validate_inbound(rt, db, number: str, provider: str | None = None, agent: str | None = None) -> dict:
    n = await resolve.number(db, number)
    if provider and agent:
        p, a = await resolve.provider(db, provider), await resolve.agent(db, agent)
    else:
        r = await resolve.route_for(db, n.id)
        if r is None:
            raise NotFound(f"{n.e164} has no inbound route; pass provider and agent to check a candidate")
        p, a = r.provider, r.agent
    return await validate(rt, db, INBOUND, n, p, a)


def list_adapters() -> dict:
    return {"carriers": [a.describe() | {"capabilities_hint": "see config_fields"} for a in adapters.CARRIERS.values()],
            "providers": [a.describe() for a in adapters.PROVIDERS.values()],
            "secret_input": "secrets accept 'env:VAR_NAME' (recommended) or a literal value (encrypted at rest); "
                            "null removes a secret. Secret values are never returned."}
