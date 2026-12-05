"""API keys and OAuth grant management (admin scope)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select, update

from ..auth import Principal
from ..config import ALL_SCOPES
from ..errors import BadRequest, NotFound
from ..models import ApiKey, OAuthClient, OAuthGrant
from ..security import hash_token, new_id, new_token
from . import audit


def check_scopes(scopes: list[str]) -> list[str]:
    bad = [s for s in scopes if s not in ALL_SCOPES]
    if bad or not scopes:
        raise BadRequest(f"scopes must be a non-empty subset of {list(ALL_SCOPES)}", {"invalid": bad})
    return sorted(set(scopes))


def key_view(k: ApiKey) -> dict:
    return {"id": k.id, "name": k.name, "scopes": k.scopes, "created_by": k.created_by,
            "created_at": k.created_at.isoformat() if k.created_at else None,
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
            "revoked": k.revoked_at is not None}


async def create_api_key(rt, db, actor: Principal, name: str, scopes: list[str]) -> dict:
    scopes = check_scopes(scopes)
    token = new_token("vag")
    k = ApiKey(id=new_id("key"), name=name, key_hash=hash_token(token), scopes=scopes, created_by=actor.name)
    db.add(k)
    await db.flush()
    await audit.record(db, actor, "api_key.create", "api_key", k.id, None, key_view(k))
    return {**key_view(k), "token": token, "note": "store this token now; it is not shown again"}


async def list_api_keys(rt, db) -> list[dict]:
    return [key_view(k) for k in (await db.execute(select(ApiKey).order_by(ApiKey.created_at))).scalars().all()]


async def revoke_api_key(rt, db, actor: Principal, key_id: str) -> dict:
    k = await db.get(ApiKey, key_id)
    if k is None:
        raise NotFound(f"api key '{key_id}' not found")
    before = key_view(k)
    k.revoked_at = datetime.now(timezone.utc)
    await db.flush()
    await audit.record(db, actor, "api_key.revoke", "api_key", k.id, before, key_view(k))
    return key_view(k)


async def list_oauth_clients(rt, db) -> list[dict]:
    rows = (await db.execute(select(OAuthClient).order_by(OAuthClient.created_at))).scalars().all()
    out = []
    for c in rows:
        active = (await db.execute(select(OAuthGrant).where(OAuthGrant.client_id == c.client_id,
                                                            OAuthGrant.kind == "refresh",
                                                            OAuthGrant.revoked.is_(False)))).scalars().all()
        out.append({"client_id": c.client_id, "client_name": c.client_name, "redirect_uris": c.redirect_uris,
                    "created_at": c.created_at.isoformat(), "active_grants": [
                        {"principal": g.principal, "scopes": g.scopes} for g in active]})
    return out


async def revoke_oauth_client(rt, db, actor: Principal, client_id: str) -> dict:
    res = await db.execute(update(OAuthGrant).where(OAuthGrant.client_id == client_id).values(revoked=True))
    await audit.record(db, actor, "oauth_client.revoke", "oauth_client", client_id[:40], extra={"grants_revoked": res.rowcount})
    return {"client_id": client_id, "grants_revoked": res.rowcount}
