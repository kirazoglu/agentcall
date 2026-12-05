"""Principals, scopes and bearer-token resolution (bootstrap admin token, API keys, OAuth tokens)."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from sqlalchemy import select

from .config import ALL_SCOPES
from .errors import Forbidden
from .models import ApiKey, OAuthGrant
from .security import hash_token, safe_equals


@dataclass(frozen=True)
class Principal:
    name: str
    kind: str  # bootstrap | api_key | oauth | system | carrier
    scopes: frozenset[str] = field(default_factory=frozenset)
    source: str = "rest"  # rest | mcp | webhook | system

    def has(self, scope: str) -> bool:
        return scope in self.scopes

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise Forbidden(f"this credential lacks the '{scope}' scope",
                            {"required": scope, "granted": sorted(self.scopes)})

    def via(self, source: str) -> "Principal":
        return replace(self, source=source)


SYSTEM = Principal("system", "system", frozenset(ALL_SCOPES), "system")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def resolve_bearer(rt, token: str | None) -> Principal | None:
    if not token:
        return None
    if rt.settings.admin_token and safe_equals(token, rt.settings.admin_token):
        return Principal("admin (bootstrap token)", "bootstrap", frozenset(ALL_SCOPES))
    h = hash_token(token)
    now = datetime.now(timezone.utc)
    async with rt.session() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.key_hash == h))).scalar_one_or_none()
        if key and key.revoked_at is None:
            key.last_used_at = now
            await db.commit()
            return Principal(f"api_key:{key.name}", "api_key", frozenset(key.scopes))
        grant = await db.get(OAuthGrant, h)
        if grant and grant.kind == "access" and not grant.revoked and _aware(grant.expires_at) > now:
            return Principal(grant.principal, "oauth", frozenset(grant.scopes))
    return None


def bearer_from_header(value: str | None) -> str | None:
    if not value:
        return None
    parts = value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None
