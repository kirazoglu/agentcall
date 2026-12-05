"""MCP server (Streamable HTTP at /mcp). Every tool calls the same service layer as the REST API
and checks the caller's scope: read, config or calls."""
from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .auth import Principal
from .errors import GatewayError
from .services import audit, registry
from .services.registry import UNSET
from .services.views import audit_view

INSTRUCTIONS = """\
Voice Agent Gateway: manage a provider-neutral phone agent gateway.
Entities: phone numbers (on carrier connections), conversation providers, agents.
Agents and providers are mapped many-to-many; a mapping may hold provider-specific settings or a
remote agent reference. Each number has at most one inbound route (agent + provider). Outbound calls
pick from-number, destination, provider, agent and an optional task per call.
Refer to entities by id, by name, or for numbers by E.164 or alias (e.g. "Frankfurt").
Changing configuration writes to persistent storage and is audited. Use validate_outbound_call to check a
combination without dialing. Secrets are write-only: pass 'env:VAR_NAME' (preferred) or a literal value;
they are never returned.
"""

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
WRITE_IDEMP = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
CALL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)


def build_mcp(rt) -> MCPServer:
    mcp = MCPServer(name="voice-agent-gateway", title="Voice Agent Gateway", instructions=INSTRUCTIONS,
                    version="0.1.0")

    def who(ctx: Context) -> Principal:
        req = ctx.request_context.request
        p = req.scope.get("gateway.principal") if req is not None else None
        if p is None:
            raise ToolError("unauthenticated")
        return p

    def need(ctx: Context, scope: str) -> Principal:
        p = who(ctx)
        try:
            p.require(scope)
        except GatewayError as e:
            raise ToolError(json.dumps(e.to_dict(), ensure_ascii=False))
        return p

    async def run(ctx: Context, scope: str, fn, *a, actor: bool = False, **kw) -> dict:
        p = who(ctx)
        try:
            p.require(scope)
            async with rt.session() as db:
                out = await (fn(rt, db, p, *a, **kw) if actor else fn(rt, db, *a, **kw))
                await db.commit()
            return out if isinstance(out, dict) else {"items": out, "count": len(out)}
        except GatewayError as e:
            raise ToolError(json.dumps(e.to_dict(), ensure_ascii=False, default=str))

    async def run_calls(ctx: Context, scope: str, coro_fn) -> dict:
        p = who(ctx)
        try:
            p.require(scope)
            out = await coro_fn(p)
            return out if isinstance(out, dict) else {"items": out, "count": len(out)}
        except GatewayError as e:
            raise ToolError(json.dumps(e.to_dict(), ensure_ascii=False, default=str))

    # ======================================================================= read
    @mcp.tool(annotations=RO)
    async def list_adapters(ctx: Context) -> dict[str, Any]:
        """List available carrier and conversation-provider adapter kinds with their config and secret fields."""
        need(ctx, "read")
        return registry.list_adapters()

    @mcp.tool(annotations=RO)
    async def list_carrier_connections(ctx: Context) -> dict[str, Any]:
        """List carrier (telephony operator) connections with capabilities and config issues. Secrets are redacted."""
        return await run(ctx, "read", registry.list_carriers)

    @mcp.tool(annotations=RO)
    async def list_phone_numbers(ctx: Context) -> dict[str, Any]:
        """List phone numbers with alias, carrier connection and current inbound route."""
        return await run(ctx, "read", registry.list_numbers)

    @mcp.tool(annotations=RO)
    async def get_phone_number(ctx: Context, number: str) -> dict[str, Any]:
        """Get one phone number by id, E.164 or alias, including its inbound route."""
        return await run(ctx, "read", registry.get_number, number)

    @mcp.tool(annotations=RO)
    async def list_providers(ctx: Context) -> dict[str, Any]:
        """List conversation providers with adapter, config and capabilities. Secrets are redacted."""
        return await run(ctx, "read", registry.list_providers)

    @mcp.tool(annotations=RO)
    async def list_agents(ctx: Context) -> dict[str, Any]:
        """List agent profiles and the providers each agent is mapped to."""
        return await run(ctx, "read", registry.list_agents)

    @mcp.tool(annotations=RO)
    async def get_agent(ctx: Context, agent: str) -> dict[str, Any]:
        """Get one agent profile (by id or name) with its provider mappings."""
        return await run(ctx, "read", registry.get_agent, agent)

    @mcp.tool(annotations=RO)
    async def list_mappings(ctx: Context, agent: str | None = None, provider: str | None = None) -> dict[str, Any]:
        """List agent<->provider mappings, optionally filtered by agent and/or provider."""
        return await run(ctx, "read", registry.list_bindings, agent, provider)

    @mcp.tool(annotations=RO)
    async def get_inbound_route(ctx: Context, number: str) -> dict[str, Any]:
        """Show the inbound route of a number (agent + provider) and whether it currently validates."""
        return await run(ctx, "read", registry.get_route, number)

    @mcp.tool(annotations=RO)
    async def validate_outbound_call(ctx: Context, from_number: str, to: str, provider: str,
                                     agent: str) -> dict[str, Any]:
        """Check whether an outbound combination (from number, destination, provider, agent) is valid WITHOUT
        placing a call. Returns valid, errors, warnings, the resolved entities and the media path."""
        return await run(ctx, "read", registry.validate_outbound, from_number, to, provider, agent)

    @mcp.tool(annotations=RO)
    async def validate_inbound_route(ctx: Context, number: str, provider: str | None = None,
                                     agent: str | None = None) -> dict[str, Any]:
        """Validate the current inbound route of a number, or a candidate provider+agent pair, without changing it."""
        return await run(ctx, "read", registry.validate_inbound, number, provider, agent)

    @mcp.tool(annotations=RO)
    async def get_call(ctx: Context, call_id: str) -> dict[str, Any]:
        """Get a call's status, timing, transcript and result."""
        return await run_calls(ctx, "read", lambda p: rt.calls.get_call(call_id))

    @mcp.tool(annotations=RO)
    async def list_calls(ctx: Context, status: str | None = None, number: str | None = None,
                         limit: int = 10) -> dict[str, Any]:
        """List recent calls, optionally filtered by status or gateway number."""
        return await run_calls(ctx, "read", lambda p: rt.calls.list_calls(status, number, limit))

    @mcp.tool(annotations=RO)
    async def list_audit_log(ctx: Context, entity_id: str | None = None, entity_type: str | None = None,
                             limit: int = 20) -> dict[str, Any]:
        """Show who changed what (actor, interface, field-level changes), newest first."""
        need(ctx, "read")
        async with rt.session() as db:
            items = [audit_view(e) for e in await audit.list_entries(db, entity_id, entity_type, None, limit)]
        return {"items": items, "count": len(items)}

    # ======================================================================= config
    @mcp.tool(annotations=WRITE)
    async def create_carrier_connection(ctx: Context, name: str, adapter: str,
                                        config: dict[str, Any] | None = None,
                                        secrets: dict[str, Any] | None = None, enabled: bool = True) -> dict[str, Any]:
        """Create a carrier (telephony operator) connection, e.g. adapter 'twilio' with config
        {"account_sid": "AC..."} and secrets {"auth_token": "env:TWILIO_AUTH_TOKEN"}."""
        return await run(ctx, "config", registry.create_carrier, name, adapter, config, secrets, enabled, actor=True)

    @mcp.tool(annotations=WRITE_IDEMP)
    async def update_carrier_connection(ctx: Context, carrier: str, name: str | None = None,
                                        config: dict[str, Any] | None = None,
                                        secrets: dict[str, Any] | None = None,
                                        enabled: bool | None = None) -> dict[str, Any]:
        """Update a carrier connection. config/secrets are merged; a null value removes a key."""
        return await run(ctx, "config", registry.update_carrier, carrier, name, config, secrets, enabled, actor=True)

    @mcp.tool(annotations=WRITE)
    async def add_phone_number(ctx: Context, e164: str, carrier: str, alias: str | None = None,
                               verify_with_carrier: bool = False, configure_webhooks: bool = False,
                               capabilities: list[str] | None = None) -> dict[str, Any]:
        """Register an existing phone number with the gateway. verify_with_carrier looks it up at the carrier;
        configure_webhooks also points the number's inbound voice webhook at this gateway."""
        return await run(ctx, "config", registry.add_number, e164, carrier, alias=alias, capabilities=capabilities,
                         verify_with_carrier=verify_with_carrier, configure_webhooks=configure_webhooks, actor=True)

    @mcp.tool(annotations=WRITE_IDEMP)
    async def update_phone_number(ctx: Context, number: str, alias: str | None = None, carrier: str | None = None,
                                  enabled: bool | None = None, verify_with_carrier: bool = False,
                                  configure_webhooks: bool = False) -> dict[str, Any]:
        """Change a number's alias (empty string clears it), its carrier connection or enabled flag;
        optionally re-verify it or (re)configure its webhooks at the carrier."""
        return await run(ctx, "config", registry.update_number, number,
                         alias=UNSET if alias is None else alias, carrier=carrier, enabled=enabled,
                         verify_with_carrier=verify_with_carrier, configure_webhooks=configure_webhooks, actor=True)

    @mcp.tool(annotations=WRITE)
    async def create_provider(ctx: Context, name: str, adapter: str, config: dict[str, Any] | None = None,
                              secrets: dict[str, Any] | None = None, enabled: bool = True) -> dict[str, Any]:
        """Create a conversation provider configuration, e.g. adapter 'openai_realtime' with
        secrets {"api_key": "env:OPENAI_API_KEY"}, or 'elevenlabs'. See list_adapters for fields."""
        return await run(ctx, "config", registry.create_provider, name, adapter, config, secrets, enabled, actor=True)

    @mcp.tool(annotations=WRITE_IDEMP)
    async def update_provider(ctx: Context, provider: str, name: str | None = None,
                              config: dict[str, Any] | None = None, secrets: dict[str, Any] | None = None,
                              enabled: bool | None = None) -> dict[str, Any]:
        """Update a provider. config/secrets are merged; a null value removes a key."""
        return await run(ctx, "config", registry.update_provider, provider, name, config, secrets, enabled, actor=True)

    @mcp.tool(annotations=WRITE)
    async def create_agent(ctx: Context, name: str, instructions: str | None = None, greeting: str | None = None,
                           language: str | None = None, voice: str | None = None, description: str | None = None,
                           settings: dict[str, Any] | None = None) -> dict[str, Any]:
        """Create a provider-neutral agent profile (instructions, greeting, language, voice hint)."""
        return await run(ctx, "config", registry.create_agent, name, description, instructions, greeting, language,
                         voice, settings, actor=True)

    @mcp.tool(annotations=WRITE_IDEMP)
    async def update_agent(ctx: Context, agent: str, name: str | None = None, instructions: str | None = None,
                           greeting: str | None = None, language: str | None = None, voice: str | None = None,
                           description: str | None = None, settings: dict[str, Any] | None = None,
                           enabled: bool | None = None) -> dict[str, Any]:
        """Update an agent profile. Omitted fields stay unchanged; settings are merged."""
        return await run(ctx, "config", registry.update_agent, agent, name=name, settings=settings, enabled=enabled,
                         instructions=instructions, greeting=greeting, language=language, voice=voice,
                         description=description, actor=True)

    @mcp.tool(annotations=WRITE_IDEMP)
    async def map_agent_to_provider(ctx: Context, agent: str, provider: str, remote_agent_ref: str | None = None,
                                    settings: dict[str, Any] | None = None,
                                    enabled: bool | None = None) -> dict[str, Any]:
        """Create or update the mapping between an agent and a provider. remote_agent_ref is the provider-side
        agent id when the provider hosts the agent (e.g. ElevenLabs agent_id); settings hold provider-specific
        overrides (e.g. {"voice": "cedar"}). Returns the mapping plus any provider-specific issues."""
        return await run(ctx, "config", registry.bind, agent, provider,
                         remote_agent_ref=UNSET if remote_agent_ref is None else remote_agent_ref,
                         settings=settings, enabled=enabled, actor=True)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def unmap_agent_from_provider(ctx: Context, agent: str, provider: str) -> dict[str, Any]:
        """Delete an agent<->provider mapping (refused while an inbound route uses it)."""
        return await run(ctx, "config", registry.unbind, agent, provider, actor=True)

    @mcp.tool(annotations=WRITE_IDEMP)
    async def set_inbound_route(ctx: Context, number: str, agent: str, provider: str, task: str | None = None,
                                enabled: bool = True) -> dict[str, Any]:
        """Route inbound calls to a number to an agent via a provider. The combination is validated first;
        if invalid nothing is saved and the errors are returned. Returns the saved route and validation."""
        return await run(ctx, "config", registry.set_route, number, agent, provider,
                         task=UNSET if task is None else task, enabled=enabled, actor=True)

    # ======================================================================= calls
    @mcp.tool(annotations=CALL)
    async def start_call(ctx: Context, from_number: str, to: str, provider: str, agent: str,
                         task: str | None = None) -> dict[str, Any]:
        """Place an outbound phone call from a gateway number to a destination using the given provider and agent,
        with an optional task for the agent. The combination is validated before dialing. Returns the call record;
        poll get_call for status, transcript and result."""
        return await run_calls(ctx, "calls", lambda p: rt.calls.start_outbound(p, from_number, to, provider, agent, task))

    @mcp.tool(annotations=CALL)
    async def hangup_call(ctx: Context, call_id: str) -> dict[str, Any]:
        """Hang up an active call."""
        return await run_calls(ctx, "calls", lambda p: rt.calls.hangup(p, call_id))

    @mcp.tool(annotations=CALL)
    async def simulate_inbound_call(ctx: Context, to: str, from_number: str = "+15550000001") -> dict[str, Any]:
        """Simulate an inbound call to a number on a TEST carrier connection and return the finished call
        (shows which agent/provider answered). Not available for real carriers."""
        return await run_calls(ctx, "calls", lambda p: rt.calls.simulate_inbound(p, to, from_number, True))

    return mcp
