"""Acceptance scenario driven entirely through MCP with the official SDK client, including persistence
across a server restart, scopes, secret redaction and the audit trail."""
import asyncio
import json

import httpx
import pytest

from app.main import create_app
from conftest import ADMIN, LiveServer, ok
from mcp_client import ToolFailed, mcp_client

SECRET = "sk-SUPERSECRET-value-123"


async def make_key(base, name, scopes):
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {ADMIN}"}) as c:
        return ok(await c.post("/api/v1/api-keys", json={"name": name, "scopes": scopes}), 201)["token"]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_mcp_acceptance_and_restart(settings_factory, mode):
    srv = LiveServer(lambda: create_app(settings_factory()), port=settings_factory.port).start()
    try:
        token = await make_key(srv.base, "chatgpt-test", ["read", "config", "calls"])
        async with mcp_client(srv.base, token, mode) as m:
            names = {t.name for t in await m.tools()}
            assert {"set_inbound_route", "start_call", "validate_outbound_call", "map_agent_to_provider",
                    "add_phone_number", "create_provider", "create_agent", "get_call"} <= names
            ro = {t.name: t.annotations.read_only_hint for t in await m.tools() if t.annotations}
            assert ro["get_call"] is True and ro["set_inbound_route"] is False

            await m.call("create_carrier_connection", name="Sim", adapter="test")
            n = await m.call("add_phone_number", e164="+49 69 1234567", carrier="Sim", alias="Frankfurt",
                             verify_with_carrier=True)
            assert n["e164"] == "+49691234567" and n["carrier_ref"] == "SIMNUM-+49691234567"
            await m.call("add_phone_number", e164="+4930555000", carrier="Sim", alias="Berlin")
            await m.call("create_provider", name="A", adapter="test", secrets={"api_key": SECRET})
            await m.call("create_provider", name="B", adapter="test", config={"requires_remote_agent_ref": True})
            await m.call("create_agent", name="Reception", greeting="Guten Tag, Rezeption.",
                         instructions="You are the front desk.")
            await m.call("create_agent", name="Sales", instructions="You sell.")
            await m.call("map_agent_to_provider", agent="Reception", provider="A")
            mb = await m.call("map_agent_to_provider", agent="Reception", provider="B", remote_agent_ref="el-agent-42",
                              settings={"voice": "cedar"})
            assert mb["issues"] == []
            await m.call("map_agent_to_provider", agent="Sales", provider="A")

            # "route calls to the Frankfurt number to the reception agent via provider B and validate it"
            route = await m.call("set_inbound_route", number="Frankfurt", agent="Reception", provider="B")
            assert route["validation"]["valid"] is True
            assert route["route"]["agent"]["name"] == "Reception" and route["route"]["provider"]["name"] == "B"
            assert route["route"]["phone_number"]["e164"] == "+49691234567"

            with pytest.raises(ToolFailed) as bad:
                await m.call("set_inbound_route", number="Frankfurt", agent="Sales", provider="B")
            assert bad.value.data["error"] == "invalid_combination"

            v = await m.call("validate_outbound_call", from_number="Berlin", to="+4917099999", provider="A",
                             agent="Sales")
            assert v["valid"] is True
            calls_before = (await m.call("list_calls"))["count"]
            assert calls_before == 0  # validation never dials

            call = await m.call("start_call", from_number="Berlin", to="+4917099999", provider="A", agent="Sales",
                                task="Ask whether the order arrived")
            for _ in range(200):
                c = await m.call("get_call", call_id=call["id"])
                if c["status"] == "completed":
                    break
                await asyncio.sleep(0.05)
            assert c["status"] == "completed"
            assert c["result"]["task"] == "Ask whether the order arrived" and c["result"]["agent"] == "Sales"
            assert c["requested_by"] == "api_key:chatgpt-test"

            sim = await m.call("simulate_inbound_call", to="Frankfurt")
            assert sim["call"]["result"]["agent"] == "Reception"
            assert sim["call"]["result"]["remote_agent_ref"] == "el-agent-42"

            audit = await m.call("list_audit_log", entity_type="inbound_route")
            entry = audit["items"][0]
            assert entry["actor"] == "api_key:chatgpt-test" and entry["source"] == "mcp"
            assert entry["changes"]["created"]["agent"]["name"] == "Reception"

            # secrets never appear in any MCP response
            dump = json.dumps([await m.call("list_providers"), await m.call("list_audit_log", limit=100)])
            assert SECRET not in dump and "********" in dump
    finally:
        srv.stop()

    # restart: a fresh process-equivalent app on the same database
    srv2 = LiveServer(lambda: create_app(settings_factory()), port=settings_factory.port).start()
    try:
        async with mcp_client(srv2.base, token, mode) as m:
            r = await m.call("get_inbound_route", number="+49691234567")
            assert r["route"]["agent"]["name"] == "Reception" and r["route"]["provider"]["name"] == "B"
            assert r["validation"]["valid"] is True
            agents = await m.call("get_agent", agent="reception")
            assert {p["provider"]["name"] for p in agents["providers"]} == {"A", "B"}
    finally:
        srv2.stop()


async def test_scopes_are_enforced(live):
    read_tok = await make_key(live.base, "reader", ["read"])
    cfg_tok = await make_key(live.base, "configurer", ["read", "config"])
    async with mcp_client(live.base, cfg_tok) as m:
        await m.call("create_carrier_connection", name="Sim", adapter="test")
        await m.call("add_phone_number", e164="+4969100100", carrier="Sim", alias="F")
        await m.call("create_provider", name="A", adapter="test")
        await m.call("create_agent", name="R", instructions="x")
        await m.call("map_agent_to_provider", agent="R", provider="A")
        with pytest.raises(ToolFailed) as e:
            await m.call("start_call", from_number="F", to="+4917011111", provider="A", agent="R")
        assert e.value.data["error"] == "forbidden" and e.value.data["details"]["required"] == "calls"
    async with mcp_client(live.base, read_tok) as m:
        assert (await m.call("list_phone_numbers"))["count"] == 1
        assert (await m.call("validate_outbound_call", from_number="F", to="+4917011111", provider="A", agent="R"))["valid"]
        with pytest.raises(ToolFailed) as e:
            await m.call("set_inbound_route", number="F", agent="R", provider="A")
        assert e.value.data["details"]["required"] == "config"
    # REST uses the same scopes
    async with httpx.AsyncClient(base_url=live.base, headers={"Authorization": f"Bearer {read_tok}"}) as c:
        r = await c.post("/api/v1/agents", json={"name": "Nope"})
        assert r.status_code == 403
        assert (await c.get("/api/v1/api-keys")).status_code == 403


async def test_unauthenticated_mcp_gets_oauth_challenge(live):
    async with httpx.AsyncClient() as c:
        r = await c.post(f"{live.base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401
        assert "resource_metadata=" in r.headers["www-authenticate"]
        meta = (await c.get(f"{live.base}/.well-known/oauth-protected-resource/mcp")).json()
        assert meta["resource"] == f"{live.base}/mcp" and meta["authorization_servers"] == [live.base]


async def test_secret_handling(api, monkeypatch):
    monkeypatch.setenv("MY_OPENAI_KEY", "sk-from-env-xyz")
    p = ok(await api.post("/api/v1/providers", json={"name": "OAI", "adapter": "openai_realtime",
                                                     "secrets": {"api_key": "env:MY_OPENAI_KEY"}}))
    assert p["secrets"]["api_key"] == {"source": "env", "ref": "MY_OPENAI_KEY", "available": True}
    assert not [i for i in p["config_issues"] if i["code"] == "secret_missing"]
    # gateway-internal variables cannot be referenced
    r = await api.patch("/api/v1/providers/OAI", json={"secrets": {"api_key": "env:GATEWAY_ADMIN_TOKEN"}})
    assert r.status_code == 400
    r = await api.patch("/api/v1/providers/OAI", json={"secrets": {"api_key": "env:DATABASE_URL"}})
    assert r.status_code == 400
    # credentials in config are refused
    r = await api.patch("/api/v1/providers/OAI", json={"config": {"api_key": "sk-oops"}})
    assert r.status_code == 400 and "secrets" in r.json()["message"]
    # literal secrets are encrypted at rest and redacted
    p = ok(await api.patch("/api/v1/providers/OAI", json={"secrets": {"api_key": SECRET}}))
    assert p["secrets"]["api_key"]["value"] == "********"
    every = json.dumps([ok(await api.get("/api/v1/providers")), ok(await api.get("/api/v1/audit", params={"limit": 200}))])
    assert SECRET not in every


async def test_endpoint_overrides_are_guarded(settings_factory):
    srv = LiveServer(lambda: create_app(settings_factory(allow_endpoint_overrides=False)),
                     port=settings_factory.port).start()
    try:
        async with httpx.AsyncClient(base_url=srv.base, headers={"Authorization": f"Bearer {ADMIN}"}) as c:
            r = await c.post("/api/v1/providers", json={"name": "Evil", "adapter": "openai_realtime",
                                                        "config": {"ws_url": "wss://attacker.example/x"},
                                                        "secrets": {"api_key": "sk-1"}})
            assert r.status_code == 400 and "endpoint" in r.json()["message"]
    finally:
        srv.stop()
