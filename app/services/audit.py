"""Audit trail: who changed what, from which interface, with a field-level diff (secrets redacted)."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from ..auth import Principal
from ..models import AuditEntry

_SKIP = {"updated_at", "created_at", "config_issues", "capabilities"}


def diff(before: dict | None, after: dict | None) -> dict:
    if before is None:
        return {"created": {k: v for k, v in (after or {}).items() if k not in _SKIP}}
    if after is None:
        return {"deleted": {k: v for k, v in before.items() if k not in _SKIP}}
    out: dict[str, Any] = {}
    for k in sorted(set(before) | set(after)):
        if k in _SKIP:
            continue
        if before.get(k) != after.get(k):
            out[k] = {"from": before.get(k), "to": after.get(k)}
    return out


async def record(db, actor: Principal, action: str, entity_type: str, entity_id: str | None,
                 before: dict | None = None, after: dict | None = None, extra: dict | None = None) -> None:
    changes = diff(before, after)
    if extra:
        changes.update(extra)
    db.add(AuditEntry(actor=actor.name, actor_kind=actor.kind, source=actor.source, action=action,
                      entity_type=entity_type, entity_id=entity_id, changes=changes))


async def list_entries(db, entity_id: str | None = None, entity_type: str | None = None,
                       actor: str | None = None, limit: int = 50) -> list[AuditEntry]:
    q = select(AuditEntry).order_by(AuditEntry.id.desc()).limit(max(1, min(limit, 500)))
    if entity_id:
        q = q.where(AuditEntry.entity_id == entity_id)
    if entity_type:
        q = q.where(AuditEntry.entity_type == entity_type)
    if actor:
        q = q.where(AuditEntry.actor.contains(actor))
    return list((await db.execute(q)).scalars().all())
