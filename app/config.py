"""Runtime settings, read from environment variables (12-factor, Render-friendly)."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger("gateway.config")

ALL_SCOPES = ("read", "config", "calls", "admin")
SCOPE_DESCRIPTIONS = {
    "read": "Read numbers, providers, agents, mappings, routes, calls and audit log",
    "config": "Create and change numbers, carrier connections, providers, agents, mappings and routes",
    "calls": "Start, simulate and hang up calls",
    "admin": "Manage API keys and OAuth grants",
}


def _normalize_db_url(url: str) -> str:
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    elif url.startswith("sqlite:///") and "+aiosqlite" not in url:
        url = url.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
    return url


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    database_url: str = "sqlite+aiosqlite:///./gateway.db"
    public_base_url: str = "http://localhost:8000"
    secret_key: str = ""
    admin_token: str | None = None
    oauth_approval_password: str | None = None
    outbound_allowed_prefixes: list[str] = field(default_factory=list)
    max_concurrent_calls: int = 10
    max_call_seconds: int = 1800
    allow_endpoint_overrides: bool = False
    oauth_access_ttl: int = 3600
    oauth_refresh_ttl: int = 30 * 86400
    verify_twilio_signatures: bool = True
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        env = os.environ
        base = env.get("PUBLIC_BASE_URL") or env.get("RENDER_EXTERNAL_URL") or "http://localhost:8000"
        s = cls(
            database_url=_normalize_db_url(env.get("DATABASE_URL", "sqlite+aiosqlite:///./gateway.db")),
            public_base_url=base.rstrip("/"),
            secret_key=env.get("GATEWAY_SECRET_KEY", ""),
            admin_token=env.get("GATEWAY_ADMIN_TOKEN") or None,
            oauth_approval_password=env.get("GATEWAY_OAUTH_APPROVAL_PASSWORD") or None,
            outbound_allowed_prefixes=[p.strip() for p in env.get("GATEWAY_OUTBOUND_ALLOWED_PREFIXES", "").split(",") if p.strip()],
            max_concurrent_calls=int(env.get("GATEWAY_MAX_CONCURRENT_CALLS", "10")),
            max_call_seconds=int(env.get("GATEWAY_MAX_CALL_SECONDS", "1800")),
            allow_endpoint_overrides=_bool(env.get("GATEWAY_ALLOW_ENDPOINT_OVERRIDES"), False),
            verify_twilio_signatures=_bool(env.get("GATEWAY_VERIFY_TWILIO_SIGNATURES"), True),
            log_level=env.get("LOG_LEVEL", "INFO"),
        )
        for k, v in overrides.items():
            setattr(s, k, v)
        s.database_url = _normalize_db_url(s.database_url)
        s.public_base_url = s.public_base_url.rstrip("/")
        if not s.secret_key:
            log.warning("GATEWAY_SECRET_KEY is not set; using an insecure development key. "
                        "Stored secrets will not be portable. Set it in production.")
            s.secret_key = "insecure-development-key-change-me"
        return s

    @property
    def public_ws_base(self) -> str:
        if self.public_base_url.startswith("https://"):
            return "wss://" + self.public_base_url[len("https://"):]
        if self.public_base_url.startswith("http://"):
            return "ws://" + self.public_base_url[len("http://"):]
        return self.public_base_url

    @property
    def mcp_resource_url(self) -> str:
        return self.public_base_url + "/mcp"
