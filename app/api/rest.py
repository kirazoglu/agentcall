"""REST API (/api/v1). Thin layer over the same services the MCP tools use."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..auth import Principal, bearer_from_header, resolve_bearer
from ..errors import Unauthorized
from ..services import audit, keys, registry
from ..services.registry import UNSET
from ..services.views import audit_view


def build_router(rt) -> APIRouter:
    r = APIRouter(prefix="/api/v1")

    async def principal(request: Request) -> Principal:
        p = await resolve_bearer(rt, bearer_from_header(request.headers.get("authorization")))
        if p is None:
            raise Unauthorized("missing or invalid bearer token")
        return p.via("rest")

    def need(scope: str):
        async def dep(p: Principal = Depends(principal)) -> Principal:
            p.require(scope)
            return p
        return Depends(dep)

    async def tx(fn, *a, **kw):
        async with rt.session() as db:
            out = await fn(rt, db, *a, **kw)
            await db.commit()
            return out

    READ, CONFIG, CALLS, ADMIN = need("read"), need("config"), need("calls"), need("admin")

    # ---------------------------------------------------------------- bodies
    class CarrierIn(BaseModel):
        name: str
        adapter: str
        config: dict[str, Any] = Field(default_factory=dict)
        secrets: dict[str, Any] = Field(default_factory=dict, description="'env:VAR' or literal; never returned")
        enabled: bool = True

    class CarrierPatch(BaseModel):
        name: str | None = None
        config: dict[str, Any] | None = None
        secrets: dict[str, Any] | None = None
        enabled: bool | None = None

    class NumberIn(BaseModel):
        e164: str
        carrier: str = Field(description="carrier connection id or name")
        alias: str | None = None
        capabilities: list[str] | None = None
        carrier_ref: str | None = None
        verify_with_carrier: bool = False
        configure_webhooks: bool = False
        meta: dict[str, Any] | None = None
        enabled: bool = True

    class NumberPatch(BaseModel):
        alias: str | None = None
        carrier: str | None = None
        enabled: bool | None = None
        capabilities: list[str] | None = None
        carrier_ref: str | None = None
        meta: dict[str, Any] | None = None
        verify_with_carrier: bool = False
        configure_webhooks: bool = False

    class ProviderIn(CarrierIn):
        pass

    class AgentIn(BaseModel):
        name: str
        description: str | None = None
        instructions: str | None = None
        greeting: str | None = None
        language: str | None = None
        voice: str | None = None
        settings: dict[str, Any] = Field(default_factory=dict)
        enabled: bool = True

    class AgentPatch(BaseModel):
        name: str | None = None
        description: str | None = None
        instructions: str | None = None
        greeting: str | None = None
        language: str | None = None
        voice: str | None = None
        settings: dict[str, Any] | None = None
        enabled: bool | None = None

    class BindingIn(BaseModel):
        agent: str
        provider: str
        remote_agent_ref: str | None = None
        settings: dict[str, Any] | None = None
        enabled: bool | None = None

    class RouteIn(BaseModel):
        agent: str
        provider: str
        task: str | None = None
        enabled: bool = True
        force: bool = False

    class OutboundCheck(BaseModel):
        from_number: str
        to: str
        provider: str
        agent: str

    class InboundCheck(BaseModel):
        number: str
        provider: str | None = None
        agent: str | None = None

    class CallIn(OutboundCheck):
        task: str | None = None
        metadata: dict[str, Any] | None = None

    class SimInbound(BaseModel):
        to: str
        from_number: str = "+15550000001"
        wait: bool = True

    class KeyIn(BaseModel):
        name: str
        scopes: list[Literal["read", "config", "calls", "admin"]]

    # ---------------------------------------------------------------- routes
    @r.get("/adapters", dependencies=[READ])
    async def adapters_():
        return registry.list_adapters()

    @r.get("/carrier-connections", dependencies=[READ])
    async def list_carriers():
        return await tx(registry.list_carriers)

    @r.post("/carrier-connections", status_code=201)
    async def create_carrier(body: CarrierIn, p: Principal = CONFIG):
        return await tx(registry.create_carrier, p, **body.model_dump())

    @r.get("/carrier-connections/{ref}", dependencies=[READ])
    async def get_carrier(ref: str):
        return await tx(registry.get_carrier, ref)

    @r.patch("/carrier-connections/{ref}")
    async def patch_carrier(ref: str, body: CarrierPatch, p: Principal = CONFIG):
        return await tx(registry.update_carrier, p, ref, **body.model_dump())

    @r.get("/phone-numbers", dependencies=[READ])
    async def list_numbers():
        return await tx(registry.list_numbers)

    @r.post("/phone-numbers", status_code=201)
    async def add_number(body: NumberIn, p: Principal = CONFIG):
        return await tx(registry.add_number, p, **body.model_dump())

    @r.get("/phone-numbers/{ref}", dependencies=[READ])
    async def get_number(ref: str):
        return await tx(registry.get_number, ref)

    @r.patch("/phone-numbers/{ref}")
    async def patch_number(ref: str, body: NumberPatch, p: Principal = CONFIG):
        data = body.model_dump(exclude_unset=True)
        return await tx(registry.update_number, p, ref, **data)

    @r.get("/phone-numbers/{ref}/inbound-route", dependencies=[READ])
    async def get_route(ref: str):
        return await tx(registry.get_route, ref)

    @r.put("/phone-numbers/{ref}/inbound-route")
    async def put_route(ref: str, body: RouteIn, p: Principal = CONFIG):
        return await tx(registry.set_route, p, ref, **body.model_dump())

    @r.delete("/phone-numbers/{ref}/inbound-route")
    async def del_route(ref: str, p: Principal = CONFIG):
        return await tx(registry.clear_route, p, ref)

    @r.get("/providers", dependencies=[READ])
    async def list_providers():
        return await tx(registry.list_providers)

    @r.post("/providers", status_code=201)
    async def create_provider(body: ProviderIn, p: Principal = CONFIG):
        return await tx(registry.create_provider, p, **body.model_dump())

    @r.get("/providers/{ref}", dependencies=[READ])
    async def get_provider(ref: str):
        return await tx(registry.get_provider, ref)

    @r.patch("/providers/{ref}")
    async def patch_provider(ref: str, body: CarrierPatch, p: Principal = CONFIG):
        return await tx(registry.update_provider, p, ref, **body.model_dump())

    @r.get("/agents", dependencies=[READ])
    async def list_agents():
        return await tx(registry.list_agents)

    @r.post("/agents", status_code=201)
    async def create_agent(body: AgentIn, p: Principal = CONFIG):
        return await tx(registry.create_agent, p, **body.model_dump())

    @r.get("/agents/{ref}", dependencies=[READ])
    async def get_agent(ref: str):
        return await tx(registry.get_agent, ref)

    @r.patch("/agents/{ref}")
    async def patch_agent(ref: str, body: AgentPatch, p: Principal = CONFIG):
        return await tx(registry.update_agent, p, ref, **body.model_dump())

    @r.get("/mappings", dependencies=[READ])
    async def list_bindings(agent: str | None = None, provider: str | None = None):
        return await tx(registry.list_bindings, agent, provider)

    @r.put("/mappings")
    async def put_binding(body: BindingIn, p: Principal = CONFIG):
        data = body.model_dump(exclude_unset=True)
        return await tx(registry.bind, p, data.pop("agent"), data.pop("provider"),
                        remote_agent_ref=data.get("remote_agent_ref", UNSET), settings=data.get("settings"),
                        enabled=data.get("enabled"))

    @r.delete("/mappings")
    async def del_binding(agent: str, provider: str, p: Principal = CONFIG):
        return await tx(registry.unbind, p, agent, provider)

    @r.post("/validate/outbound", dependencies=[READ])
    async def validate_out(body: OutboundCheck):
        return await tx(registry.validate_outbound, **body.model_dump())

    @r.post("/validate/inbound", dependencies=[READ])
    async def validate_in(body: InboundCheck):
        return await tx(registry.validate_inbound, **body.model_dump())

    @r.get("/calls", dependencies=[READ])
    async def list_calls(status: str | None = None, number: str | None = None, limit: int = 20):
        return await rt.calls.list_calls(status, number, limit)

    @r.post("/calls", status_code=201)
    async def start_call(body: CallIn, p: Principal = CALLS):
        return await rt.calls.start_outbound(p, **body.model_dump())

    @r.get("/calls/{call_id}", dependencies=[READ])
    async def get_call(call_id: str):
        return await rt.calls.get_call(call_id)

    @r.post("/calls/{call_id}/hangup")
    async def hangup(call_id: str, p: Principal = CALLS):
        return await rt.calls.hangup(p, call_id)

    @r.post("/test/inbound")
    async def simulate(body: SimInbound, p: Principal = CALLS):
        return await rt.calls.simulate_inbound(p, body.to, body.from_number, body.wait)

    @r.get("/audit", dependencies=[READ])
    async def audit_log(entity_id: str | None = None, entity_type: str | None = None, actor: str | None = None,
                        limit: int = 50):
        async with rt.session() as db:
            return [audit_view(e) for e in await audit.list_entries(db, entity_id, entity_type, actor, limit)]

    @r.get("/api-keys", dependencies=[ADMIN])
    async def list_keys():
        return await tx(keys.list_api_keys)

    @r.post("/api-keys", status_code=201)
    async def create_key(body: KeyIn, p: Principal = ADMIN):
        return await tx(keys.create_api_key, p, body.name, list(body.scopes))

    @r.delete("/api-keys/{key_id}")
    async def revoke_key(key_id: str, p: Principal = ADMIN):
        return await tx(keys.revoke_api_key, p, key_id)

    @r.get("/oauth-clients", dependencies=[ADMIN])
    async def oauth_clients():
        return await tx(keys.list_oauth_clients)

    @r.delete("/oauth-clients/{client_id}")
    async def revoke_client(client_id: str, p: Principal = ADMIN):
        return await tx(keys.revoke_oauth_client, p, client_id)

    return r
