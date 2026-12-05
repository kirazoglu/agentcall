#!/usr/bin/env python3
"""Real end-to-end check against a deployed gateway, driven ONLY through MCP (like ChatGPT would).

It configures Twilio + a real conversation provider through MCP tools, validates the combination,
places a real outbound call to your phone, prints the transcript/result, then waits for you to call
the gateway number to verify the inbound route.

Prerequisites on Render: TWILIO_AUTH_TOKEN and OPENAI_API_KEY (and/or ELEVENLABS_API_KEY) set as env vars.

Usage:
  pip install "mcp>=2.3,<3"
  export GATEWAY_URL=https://<your-service>.onrender.com
  export GATEWAY_TOKEN=<GATEWAY_ADMIN_TOKEN or an API key with read,config,calls>
  export TWILIO_ACCOUNT_SID=AC...
  export GATEWAY_NUMBER=+49...        # a voice number you own in that Twilio account
  export MY_PHONE=+49...              # your phone, receives the outbound test call
  export PROVIDER=openai_realtime     # or elevenlabs (then also ELEVENLABS_AGENT_ID=agent_...)
  python scripts/e2e_real.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

TERMINAL = {"completed", "failed", "busy", "no_answer", "canceled", "rejected"}


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if not v:
        sys.exit(f"missing environment variable {name}")
    return v


async def call(c, tool: str, **args):
    res = await c.call_tool(tool, args)
    text = "".join(getattr(x, "text", "") for x in res.content)
    if res.is_error:
        raise RuntimeError(f"{tool} failed: {text}")
    return json.loads(text)


async def ensure(c, tool: str, **args):
    """Create, or continue if it already exists (re-runnable)."""
    try:
        return await call(c, tool, **args)
    except RuntimeError as e:
        if '"conflict"' in str(e):
            print(f"  = {tool}: already exists, reusing")
            return None
        raise


async def wait_terminal(c, call_id: str, timeout: int = 300) -> dict:
    end, last = time.time() + timeout, None
    while time.time() < end:
        cur = await call(c, "get_call", call_id=call_id)
        if cur["status"] != last:
            print(f"  status: {cur['status']}")
            last = cur["status"]
        if cur["status"] in TERMINAL:
            return cur
        await asyncio.sleep(2)
    raise TimeoutError(f"call {call_id} did not finish in {timeout}s")


def show(c: dict) -> None:
    print(f"  duration: {c['duration_s']}s  end_reason: {c['end_reason']}  error: {c['error']}")
    print(f"  result: {json.dumps(c['result'], ensure_ascii=False)}")
    for t in c["transcript"]:
        print(f"    [{t['role']}] {t['text']}")


async def main() -> None:
    url, token = env("GATEWAY_URL").rstrip("/"), env("GATEWAY_TOKEN")
    number, my_phone = env("GATEWAY_NUMBER"), env("MY_PHONE")
    provider_kind = os.environ.get("PROVIDER", "openai_realtime")
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as hc:
        async with Client(streamable_http_client(f"{url}/mcp", http_client=hc)) as c:
            print("1) configuring via MCP")
            await ensure(c, "create_carrier_connection", name="Twilio", adapter="twilio",
                         config={"account_sid": env("TWILIO_ACCOUNT_SID")},
                         secrets={"auth_token": "env:TWILIO_AUTH_TOKEN"})
            try:
                n = await call(c, "add_phone_number", e164=number, carrier="Twilio", alias="E2E",
                               verify_with_carrier=True, configure_webhooks=True)
            except RuntimeError as e:
                if '"conflict"' not in str(e):
                    raise
                n = await call(c, "update_phone_number", number=number, verify_with_carrier=True,
                               configure_webhooks=True)
            print(f"  number {n['e164']} carrier_ref={n['carrier_ref']} webhook={n['meta'].get('carrier_info', {}).get('voice_url')}")

            if provider_kind == "elevenlabs":
                await ensure(c, "create_provider", name="E2E Provider", adapter="elevenlabs",
                             secrets={"api_key": "env:ELEVENLABS_API_KEY"})
            else:
                await ensure(c, "create_provider", name="E2E Provider", adapter="openai_realtime",
                             config={"voice": "marin"}, secrets={"api_key": "env:OPENAI_API_KEY"})
            await ensure(c, "create_agent", name="E2E Agent", language="de",
                         greeting="Hallo, hier ist der Testanruf des Voice Agent Gateways.",
                         instructions="You are a friendly test agent. Confirm the caller can hear you, "
                                      "ask one short question, then say goodbye.")
            m = await call(c, "map_agent_to_provider", agent="E2E Agent", provider="E2E Provider",
                           remote_agent_ref=os.environ.get("ELEVENLABS_AGENT_ID") if provider_kind == "elevenlabs" else None)
            if m["issues"]:
                print("  mapping issues:", m["issues"])

            print("2) validating outbound combination (no call placed)")
            v = await call(c, "validate_outbound_call", from_number=number, to=my_phone, provider="E2E Provider",
                           agent="E2E Agent")
            print(f"  valid={v['valid']} media={v['media_format']} errors={v['errors']} warnings={v['warnings']}")
            if not v["valid"]:
                sys.exit("fix the errors above and re-run")

            print("3) setting the inbound route")
            r = await call(c, "set_inbound_route", number=number, agent="E2E Agent", provider="E2E Provider",
                           task="Inbound E2E test")
            print(f"  route: {r['route']['agent']['name']} via {r['route']['provider']['name']} valid={r['validation']['valid']}")

            print(f"4) placing a real outbound call to {my_phone} - answer it and talk to the agent")
            started = await call(c, "start_call", from_number=number, to=my_phone, provider="E2E Provider",
                                 agent="E2E Agent", task="Outbound E2E test: confirm audio works")
            print(f"  call id {started['id']} carrier_call_ref={started['carrier_call_ref']}")
            show(await wait_terminal(c, started["id"]))

            print(f"5) now call {number} from your phone (waiting up to 5 minutes)")
            seen = {x["id"] for x in (await call(c, "list_calls", limit=50))["items"]}
            end = time.time() + 300
            while time.time() < end:
                new = [x for x in (await call(c, "list_calls", limit=10))["items"]
                       if x["id"] not in seen and x["direction"] == "inbound"]
                if new:
                    print(f"  inbound call {new[0]['id']} from {new[0]['from']}")
                    show(await wait_terminal(c, new[0]["id"]))
                    break
                await asyncio.sleep(3)
            else:
                print("  no inbound call seen")

            audit = await call(c, "list_audit_log", limit=10)
            print("6) last audit entries:")
            for a in audit["items"]:
                print(f"  {a['ts']} {a['actor']} [{a['source']}] {a['action']} {a['entity_id']}")


if __name__ == "__main__":
    asyncio.run(main())
