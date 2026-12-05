"""Provider-neutral core data model.

Phone numbers, carrier connections, conversation providers and agents are independent entities.
Agents and providers are linked many-to-many through AgentProviderBinding, which is where any
provider-specific settings or remote agent reference live. Inbound routes pick a (provider, agent)
pair per number; outbound calls pick a combination per call.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CarrierConnection(TimestampMixin, Base):
    """An account/trunk at a telephony carrier, driven by a carrier adapter."""
    __tablename__ = "carrier_connections"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120), unique=True)
    adapter: Mapped[str] = mapped_column(String(50))
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    secrets: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class PhoneNumber(TimestampMixin, Base):
    __tablename__ = "phone_numbers"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    e164: Mapped[str] = mapped_column(String(20), unique=True)
    alias: Mapped[str | None] = mapped_column(String(120), nullable=True)
    alias_key: Mapped[str | None] = mapped_column(String(120), unique=True, nullable=True)
    carrier_connection_id: Mapped[str] = mapped_column(ForeignKey("carrier_connections.id"))
    carrier_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    capabilities: Mapped[list] = mapped_column(JSON, default=lambda: ["voice"])
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)

    carrier_connection: Mapped[CarrierConnection] = relationship(lazy="joined")


class ConversationProvider(TimestampMixin, Base):
    """A configured speech/conversation provider (e.g. a realtime voice model account)."""
    __tablename__ = "conversation_providers"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120), unique=True)
    adapter: Mapped[str] = mapped_column(String(50))
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    secrets: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class Agent(TimestampMixin, Base):
    """A provider-neutral agent profile."""
    __tablename__ = "agents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120), unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    greeting: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str | None] = mapped_column(String(20), nullable=True)
    voice: Mapped[str | None] = mapped_column(String(80), nullable=True)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class AgentProviderBinding(TimestampMixin, Base):
    """Many-to-many mapping between agents and providers, holding provider-specific data."""
    __tablename__ = "agent_provider_bindings"
    __table_args__ = (UniqueConstraint("agent_id", "provider_id", name="uq_binding_agent_provider"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    provider_id: Mapped[str] = mapped_column(ForeignKey("conversation_providers.id"))
    remote_agent_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    agent: Mapped[Agent] = relationship(lazy="joined")
    provider: Mapped[ConversationProvider] = relationship(lazy="joined")


class InboundRoute(TimestampMixin, Base):
    __tablename__ = "inbound_routes"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    phone_number_id: Mapped[str] = mapped_column(ForeignKey("phone_numbers.id"), unique=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    provider_id: Mapped[str] = mapped_column(ForeignKey("conversation_providers.id"))
    task: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    phone_number: Mapped[PhoneNumber] = relationship(lazy="joined")
    agent: Mapped[Agent] = relationship(lazy="joined")
    provider: Mapped[ConversationProvider] = relationship(lazy="joined")


class Call(Base):
    __tablename__ = "calls"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    direction: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20), default="queued")
    from_e164: Mapped[str] = mapped_column(String(20))
    to_e164: Mapped[str] = mapped_column(String(20))
    phone_number_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    carrier_connection_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    binding_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    task: Mapped[str | None] = mapped_column(Text, nullable=True)
    carrier_call_ref: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    provider_session_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    media_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requested_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_reason: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    transcript: Mapped[list] = mapped_column(JSON, default=list)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)


class CallEvent(Base):
    __tablename__ = "call_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    call_id: Mapped[str] = mapped_column(String(32), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    type: Mapped[str] = mapped_column(String(50))
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class AuditEntry(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(200))
    actor_kind: Mapped[str] = mapped_column(String(30))
    source: Mapped[str] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(60))
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    changes: Mapped[dict] = mapped_column(JSON, default=dict)


class ApiKey(Base):
    __tablename__ = "api_keys"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OAuthClient(Base):
    __tablename__ = "oauth_clients"
    client_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    client_name: Mapped[str] = mapped_column(String(200))
    secret_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    redirect_uris: Mapped[list] = mapped_column(JSON, default=list)
    auth_method: Mapped[str] = mapped_column(String(40), default="none")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthGrant(Base):
    """Authorization codes, access tokens and refresh tokens (only hashes are stored)."""
    __tablename__ = "oauth_grants"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))  # code | access | refresh
    client_id: Mapped[str] = mapped_column(String(80), index=True)
    principal: Mapped[str] = mapped_column(String(200))
    scopes: Mapped[list] = mapped_column(JSON, default=list)
    redirect_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    code_challenge: Mapped[str | None] = mapped_column(String(200), nullable=True)
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
