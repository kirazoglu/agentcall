"""Lookup of entities by id, E.164 number, alias or name (case-insensitive)."""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..errors import BadRequest, NotFound
from ..models import Agent, AgentProviderBinding, CarrierConnection, ConversationProvider, InboundRoute, PhoneNumber

E164 = re.compile(r"^\+[1-9]\d{6,14}$")


def normalize_e164(value: str) -> str:
    v = re.sub(r"[\s\-().]", "", value or "")
    if v.startswith("00"):
        v = "+" + v[2:]
    if not E164.match(v):
        raise BadRequest(f"'{value}' is not a valid E.164 phone number (expected e.g. +4969123456)")
    return v


def key(name: str) -> str:
    return (name or "").strip().casefold()


async def _available(db: AsyncSession, model, label) -> list[str]:
    rows = (await db.execute(select(model).limit(50))).scalars().all()
    return [label(r) for r in rows]


async def number(db: AsyncSession, ref: str) -> PhoneNumber:
    ref = (ref or "").strip()
    row = None
    if ref.startswith("num_"):
        row = await db.get(PhoneNumber, ref)
    if row is None and re.match(r"^[+0-9][0-9\s\-().]+$", ref):
        try:
            e = normalize_e164(ref)
            row = (await db.execute(select(PhoneNumber).where(PhoneNumber.e164 == e))).scalar_one_or_none()
        except BadRequest:
            pass
    if row is None:
        row = (await db.execute(select(PhoneNumber).where(PhoneNumber.alias_key == key(ref)))).scalar_one_or_none()
    if row is None:
        avail = await _available(db, PhoneNumber, lambda n: f"{n.e164} ({n.alias or n.id})")
        raise NotFound(f"phone number '{ref}' not found (use id, E.164 or alias)", {"available": avail})
    return row


async def _named(db, model, prefix: str, ref: str, label: str):
    ref = (ref or "").strip()
    row = await db.get(model, ref) if ref.startswith(prefix) else None
    if row is None:
        row = (await db.execute(select(model).where(model.name_key == key(ref)))).scalar_one_or_none()
    if row is None:
        avail = await _available(db, model, lambda r: f"{r.name} ({r.id})")
        raise NotFound(f"{label} '{ref}' not found (use id or name)", {"available": avail})
    return row


async def carrier(db, ref: str) -> CarrierConnection:
    return await _named(db, CarrierConnection, "car_", ref, "carrier connection")


async def provider(db, ref: str) -> ConversationProvider:
    return await _named(db, ConversationProvider, "prv_", ref, "provider")


async def agent(db, ref: str) -> Agent:
    return await _named(db, Agent, "agt_", ref, "agent")


async def binding_for(db, agent_id: str, provider_id: str) -> AgentProviderBinding | None:
    return (await db.execute(select(AgentProviderBinding).where(
        AgentProviderBinding.agent_id == agent_id, AgentProviderBinding.provider_id == provider_id))).scalar_one_or_none()


async def route_for(db, number_id: str) -> InboundRoute | None:
    return (await db.execute(select(InboundRoute).where(InboundRoute.phone_number_id == number_id))).scalar_one_or_none()
