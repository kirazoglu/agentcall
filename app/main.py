"""Application factory: one ASGI app serving REST, MCP, OAuth, carrier webhooks and media streams."""
from __future__ import annotations

import contextlib
import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy.exc import IntegrityError
from starlette.routing import Route

from . import adapters
from .api.rest import build_router as build_rest
from .auth import bearer_from_header, resolve_bearer
from .config import Settings
from .db import init_db
from .errors import GatewayError
from .mcp_tools import build_mcp
from .oauth import build_router as build_oauth
from .runtime import Runtime

log = logging.getLogger("gateway")


class MCPAuth:
    """Bearer-token gate in front of the MCP endpoint. Puts the principal into the ASGI scope,
    where tools read it from the request. Unauthenticated requests get an RFC 9728 challenge."""

    def __init__(self, app, rt: Runtime):
        self.app, self.rt = app, rt

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        principal = await resolve_bearer(self.rt, bearer_from_header(headers.get("authorization")))
        if principal is None:
            meta = f"{self.rt.settings.public_base_url}/.well-known/oauth-protected-resource/mcp"
            body = json.dumps({"error": "invalid_token", "error_description": "authentication required"}).encode()
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"content-type", b"application/json"),
                (b"www-authenticate", f'Bearer resource_metadata="{meta}", scope="read config calls"'.encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        scope["gateway.principal"] = principal.via("mcp")
        await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(level=settings.log_level)
    rt = Runtime(settings)
    mcp = build_mcp(rt)
    mcp_http = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        await init_db(rt.engine)
        async with mcp.session_manager.run():
            yield
        await rt.shutdown()

    app = FastAPI(title="Voice Agent Gateway", version="0.1.0", lifespan=lifespan,
                  description="Provider-neutral phone agent gateway with REST and MCP management.")
    app.state.rt = rt

    @app.exception_handler(GatewayError)
    async def gateway_error(_: Request, exc: GatewayError):
        return JSONResponse(exc.to_dict(), status_code=exc.status)

    @app.exception_handler(IntegrityError)
    async def integrity_error(_: Request, exc: IntegrityError):
        return JSONResponse({"error": "conflict", "message": "uniqueness constraint violated"}, status_code=409)

    @app.get("/health")
    async def health():
        return {"ok": True, "active_bridges": len(rt.calls.bridges)}

    @app.get("/")
    async def root():
        return {"service": "voice-agent-gateway", "mcp": settings.mcp_resource_url, "rest": "/api/v1", "docs": "/docs",
                "carriers": sorted(adapters.CARRIERS), "providers": sorted(adapters.PROVIDERS)}

    app.include_router(build_rest(rt))
    app.include_router(build_oauth(rt))
    for kind, adapter in adapters.CARRIERS.items():
        router = adapter.build_router(rt)
        if router is not None:
            app.include_router(router, prefix=f"/carriers/{kind}")
    app.router.routes.append(Route("/mcp", endpoint=MCPAuth(mcp_http, rt), methods=["GET", "POST", "DELETE"]))
    return app


app = None  # created lazily by `uvicorn app.main:create_app --factory`
