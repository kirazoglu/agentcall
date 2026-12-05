"""Many-to-many mapping, compatibility rules and call routing, verified with the test adapters."""
import asyncio

from conftest import ok, wait_call

DEST = "+4917012345678"


async def build_topology(api):
    ok(await api.post("/api/v1/carrier-connections", json={"name": "SimCarrier", "adapter": "test"}))
    ok(await api.post("/api/v1/carrier-connections", json={"name": "SimOutOnly", "adapter": "test",
                                                            "config": {"directions": ["outbound"]}}))
    for e164, alias, car in [("+4969000001", "Frankfurt", "SimCarrier"), ("+4930000002", "Berlin", "SimCarrier"),
                             ("+4989000003", "Munich", "SimOutOnly")]:
        ok(await api.post("/api/v1/phone-numbers", json={"e164": e164, "alias": alias, "carrier": car}))
    ok(await api.post("/api/v1/providers", json={"name": "A", "adapter": "test"}))
    ok(await api.post("/api/v1/providers", json={"name": "B", "adapter": "test",
                                                 "config": {"requires_remote_agent_ref": True}}))
    ok(await api.post("/api/v1/providers", json={"name": "C", "adapter": "test",
                                                 "config": {"media": ["ws-stream:pcm16@16000"]}}))
    for name, greet in [("Reception", "Welcome to reception"), ("Sales", "Sales here"), ("Support", "Support here")]:
        ok(await api.post("/api/v1/agents", json={"name": name, "greeting": greet, "instructions": f"You are {name}."}))
    maps = [("Reception", "A", None, {"voice": "alloy"}), ("Reception", "B", "remote-reception-B", {"voice": "nova"}),
            ("Sales", "A", None, None), ("Sales", "B", None, None), ("Support", "C", None, None),
            ("Reception", "C", None, None)]
    for agent, prov, ref, settings in maps:
        body = {"agent": agent, "provider": prov, "settings": settings}
        if ref:
            body["remote_agent_ref"] = ref
        ok(await api.put("/api/v1/mappings", json=body))


async def check(api, frm, agent, prov, to=DEST):
    return ok(await api.post("/api/v1/validate/outbound",
                             json={"from_number": frm, "to": to, "provider": prov, "agent": agent}))


def codes(v):
    return {e["code"] for e in v["errors"]}


async def test_compatibility_matrix(api):
    await build_topology(api)
    assert (await check(api, "Frankfurt", "Reception", "A"))["valid"]
    v = await check(api, "frankfurt", "reception", "b")  # case-insensitive names/aliases
    assert v["valid"] and v["resolved"]["remote_agent_ref"] == "remote-reception-B"
    assert v["media_format"] == "ws-stream:pcmu@8000"
    assert (await check(api, "+49 69 000001", "Sales", "A"))["valid"]
    assert codes(await check(api, "Frankfurt", "Sales", "B")) == {"remote_agent_ref_required"}
    assert codes(await check(api, "Frankfurt", "Support", "A")) == {"mapping_missing"}
    assert codes(await check(api, "Frankfurt", "Support", "C")) == {"media_incompatible"}
    assert codes(await check(api, "Frankfurt", "Reception", "C")) == {"media_incompatible"}
    assert codes(await check(api, "Frankfurt", "Reception", "A", to="12")) == {"destination_invalid"}
    assert (await check(api, "Munich", "Reception", "A"))["valid"]
    # inbound on an outbound-only carrier is rejected by the generic direction rule
    v = ok(await api.post("/api/v1/validate/inbound", json={"number": "Munich", "provider": "A", "agent": "Reception"}))
    assert codes(v) == {"carrier_direction_unsupported"}
    # disabling an entity invalidates every combination that uses it
    ok(await api.patch("/api/v1/agents/Sales", json={"enabled": False}))
    assert codes(await check(api, "Frankfurt", "Sales", "A")) == {"agent_disabled"}


async def test_outbound_calls_use_the_selected_combination(api):
    await build_topology(api)
    combos = [("Frankfurt", "Reception", "A"), ("Berlin", "Reception", "B"), ("Munich", "Sales", "A")]
    started = await asyncio.gather(*[api.post("/api/v1/calls", json={
        "from_number": f, "to": DEST, "provider": p, "agent": a, "task": f"task {a}/{p}"}) for f, a, p in combos])
    calls = [ok(r, 201) for r in started]
    finished = [await wait_call(api, c["id"]) for c in calls]
    for (frm, agent, prov), c in zip(combos, finished):
        assert c["status"] == "completed", c
        res = c["result"]
        assert (res["agent"], res["provider"], res["direction"]) == (agent, prov, "outbound")
        assert res["task"] == f"task {agent}/{prov}"
        assert c["agent"]["name"] == agent and c["provider"]["name"] == prov
        assert c["transcript"][0]["text"].startswith(f"[{prov}/{agent}]")
    assert finished[0]["result"]["settings"]["voice"] == "alloy"
    assert finished[1]["result"]["remote_agent_ref"] == "remote-reception-B"
    assert finished[1]["result"]["settings"]["voice"] == "nova"
    assert finished[2]["from"] == "+4989000003"


async def test_invalid_outbound_is_rejected_before_dialing(api):
    await build_topology(api)
    before = ok(await api.get("/api/v1/calls"))
    r = await api.post("/api/v1/calls", json={"from_number": "Frankfurt", "to": DEST, "provider": "C", "agent": "Support"})
    assert r.status_code == 422
    assert "media_incompatible" in {e["code"] for e in r.json()["details"]["errors"]}
    assert len(ok(await api.get("/api/v1/calls"))) == len(before)


async def test_inbound_route_change_and_rejection(api):
    await build_topology(api)
    out = ok(await api.put("/api/v1/phone-numbers/Frankfurt/inbound-route", json={"agent": "Reception", "provider": "B"}))
    assert out["validation"]["valid"] and out["route"]["provider"]["name"] == "B"
    sim = ok(await api.post("/api/v1/test/inbound", json={"to": "Frankfurt"}))
    res = sim["call"]["result"]
    assert sim["call"]["direction"] == "inbound"
    assert (res["agent"], res["provider"], res["remote_agent_ref"]) == ("Reception", "B", "remote-reception-B")

    ok(await api.put("/api/v1/phone-numbers/+4969000001/inbound-route", json={"agent": "Sales", "provider": "A"}))
    sim = ok(await api.post("/api/v1/test/inbound", json={"to": "Frankfurt"}))
    assert (sim["call"]["result"]["agent"], sim["call"]["result"]["provider"]) == ("Sales", "A")

    # invalid route is refused and the existing route stays
    r = await api.put("/api/v1/phone-numbers/Frankfurt/inbound-route", json={"agent": "Sales", "provider": "B"})
    assert r.status_code == 422
    cur = ok(await api.get("/api/v1/phone-numbers/Frankfurt/inbound-route"))
    assert (cur["route"]["agent"]["name"], cur["route"]["provider"]["name"]) == ("Sales", "A")

    # a number without a route rejects the call and records it
    sim = ok(await api.post("/api/v1/test/inbound", json={"to": "Berlin"}))
    assert sim["accepted"] is False
    rejected = ok(await api.get("/api/v1/calls", params={"status": "rejected"}))
    assert rejected and rejected[0]["end_reason"] == "no_inbound_route"


async def test_busy_and_hangup(api):
    await build_topology(api)
    ok(await api.post("/api/v1/carrier-connections", json={"name": "BusyCarrier", "adapter": "test",
                                                            "config": {"outcome": "busy"}}))
    ok(await api.post("/api/v1/phone-numbers", json={"e164": "+4940000004", "alias": "Hamburg", "carrier": "BusyCarrier"}))
    c = ok(await api.post("/api/v1/calls", json={"from_number": "Hamburg", "to": DEST, "provider": "A", "agent": "Sales"}), 201)
    c = await wait_call(api, c["id"])
    assert c["status"] == "busy" and c["result"] is None
    # long call hung up via the API
    ok(await api.post("/api/v1/providers", json={"name": "Slow", "adapter": "test", "config": {"end_after_frames": 10_000}}))
    ok(await api.post("/api/v1/carrier-connections", json={"name": "LongCarrier", "adapter": "test",
                                                            "config": {"caller_frames": 100000}}))
    ok(await api.post("/api/v1/phone-numbers", json={"e164": "+4940000005", "alias": "Long", "carrier": "LongCarrier"}))
    ok(await api.put("/api/v1/mappings", json={"agent": "Sales", "provider": "Slow"}))
    c = ok(await api.post("/api/v1/calls", json={"from_number": "Long", "to": DEST, "provider": "Slow", "agent": "Sales"}), 201)
    for _ in range(100):
        cur = ok(await api.get(f"/api/v1/calls/{c['id']}"))
        if cur["status"] == "in_progress":
            break
        await asyncio.sleep(0.02)
    hung = ok(await api.post(f"/api/v1/calls/{c['id']}/hangup"))
    assert hung["status"] == "completed" and "hangup_requested" in hung["end_reason"]
