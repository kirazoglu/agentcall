"""Wire-protocol tests for the real adapters (Twilio + OpenAI Realtime, Twilio + ElevenLabs) against fakes.

The test plays Twilio's side of the Media Stream WebSocket and signs webhooks exactly like Twilio,
so the full phone flow (REST dial -> TwiML -> media WS -> provider WS -> hangup -> status callback)
runs through the production code paths."""
import asyncio
import base64
import json
import re
import time
from html import unescape

import httpx
import pytest
import websockets

from app.adapters.carriers.twilio import twilio_signature
from conftest import LiveServer, ok, wait_call
from fakes import AGENT_AUDIO, FakeState, build_fake_app

TW_TOKEN = "tw-auth-token"
NUMBER = "+49691234567"
CALLER = "+4917055500"


@pytest.fixture
def fake():
    state = FakeState()
    port_ref: dict = {}
    srv = LiveServer(lambda: build_fake_app(state, port_ref))
    port_ref["port"] = srv.port
    srv.start()
    state.base = srv.base
    state.ws = srv.base.replace("http://", "ws://")
    yield state
    srv.stop()


async def signed_post(api, path: str, params: dict, token=TW_TOKEN):
    url = str(api.base_url).rstrip("/") + path
    sig = twilio_signature(token, url, params)
    return await api.post(path, data=params, headers={"X-Twilio-Signature": sig})


async def setup_twilio(api, fake) -> dict:
    conn = ok(await api.post("/api/v1/carrier-connections", json={
        "name": "Twilio DE", "adapter": "twilio", "config": {"account_sid": "AC123", "api_base": fake.base},
        "secrets": {"auth_token": TW_TOKEN}}))
    num = ok(await api.post("/api/v1/phone-numbers", json={"e164": NUMBER, "alias": "Frankfurt", "carrier": "Twilio DE",
                                                          "verify_with_carrier": True, "configure_webhooks": True}))
    assert num["carrier_ref"] == "PN123" and set(num["capabilities"]) == {"voice", "sms"}
    upd = [r for r in fake.twilio if r["op"] == "update_number"][0]
    assert upd["form"]["VoiceUrl"] == str(api.base_url).rstrip("/") + f"/carriers/twilio/{conn['id']}/voice"
    return conn


async def play_twilio(ws_url: str, token: str, call_sid: str, frames: int = 12):
    """Act as Twilio's media stream client; returns messages the gateway sent back."""
    received = []
    async with websockets.connect(ws_url) as ws:
        await ws.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
        await ws.send(json.dumps({"event": "start", "sequenceNumber": "1", "streamSid": "MZ1",
                                  "start": {"streamSid": "MZ1", "callSid": call_sid, "accountSid": "AC123",
                                            "tracks": ["inbound"], "customParameters": {"token": token},
                                            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000,
                                                            "channels": 1}}}))

        async def reader():
            try:
                async for raw in ws:
                    received.append(json.loads(raw))
            except websockets.ConnectionClosed:
                pass

        rd = asyncio.create_task(reader())
        try:
            for i in range(frames):
                await ws.send(json.dumps({"event": "media", "streamSid": "MZ1", "media": {
                    "track": "inbound", "chunk": str(i + 1), "timestamp": str(i * 20),
                    "payload": base64.b64encode(b"\xff" * 160).decode()}}))
                await asyncio.sleep(0.01)
        except websockets.ConnectionClosed:
            pass  # the agent hung up while we were still talking
        try:
            await asyncio.wait_for(rd, 10)  # gateway closes the socket when the agent ends the call
        except asyncio.TimeoutError:
            await ws.send(json.dumps({"event": "stop", "streamSid": "MZ1"}))
            await rd
    return received


def stream_from_twiml(twiml: str) -> tuple[str, str]:
    twiml = unescape(twiml)
    url = re.search(r'<Stream url="([^"]+)"', twiml).group(1)
    token = re.search(r'<Parameter name="token" value="([^"]+)"', twiml).group(1)
    return url, token


async def test_twilio_outbound_with_openai_realtime(api, fake):
    conn = await setup_twilio(api, fake)
    ok(await api.post("/api/v1/providers", json={
        "name": "OpenAI", "adapter": "openai_realtime",
        "config": {"ws_url": f"{fake.ws}/v1/realtime", "model": "gpt-realtime-2.1", "hangup_delay_s": 0.05},
        "secrets": {"api_key": "sk-test-openai"}}))
    ok(await api.post("/api/v1/agents", json={"name": "Reception", "instructions": "You are the reception desk.",
                                              "greeting": "Guten Tag!", "language": "de"}))
    ok(await api.put("/api/v1/mappings", json={"agent": "Reception", "provider": "OpenAI", "settings": {"voice": "cedar"}}))

    v = ok(await api.post("/api/v1/validate/outbound", json={"from_number": "Frankfurt", "to": CALLER,
                                                            "provider": "OpenAI", "agent": "Reception"}))
    assert v["valid"] and v["media_format"] == "ws-stream:pcmu@8000"
    assert [w["code"] for w in v["warnings"]] == ["public_url_not_https"]

    call = ok(await api.post("/api/v1/calls", json={"from_number": "Frankfurt", "to": CALLER, "provider": "OpenAI",
                                                    "agent": "Reception", "task": "Termin bestaetigen"}), 201)
    assert call["carrier_call_ref"] == "CA_fake_1" and call["status"] == "dialing"
    create = [r for r in fake.twilio if r["op"] == "create_call"][0]
    form = create["form"]
    fd = dict(form)
    assert create["auth"].startswith("Basic ") and fd["To"] == CALLER and fd["From"] == NUMBER
    assert fd["StatusCallback"].endswith(f"/carriers/twilio/{conn['id']}/status/{call['id']}")
    assert [v for k, v in form if k == "StatusCallbackEvent"] == ["initiated", "ringing", "answered", "completed"]
    ws_url, token = stream_from_twiml(fd["Twiml"])
    assert ws_url.endswith(f"/carriers/twilio/{conn['id']}/media/{call['id']}")

    status_path = f"/carriers/twilio/{conn['id']}/status/{call['id']}"
    assert (await signed_post(api, status_path, {"CallSid": "CA_fake_1", "CallStatus": "ringing"})).status_code == 204
    assert (await signed_post(api, status_path, {"CallSid": "CA_fake_1", "CallStatus": "completed"}, token="wrong")).status_code == 403
    assert ok(await api.get(f"/api/v1/calls/{call['id']}"))["status"] == "ringing"

    got = await play_twilio(ws_url, token, "CA_fake_1")

    # --- OpenAI side
    assert fake.openai_headers["authorization"] == "Bearer sk-test-openai"
    assert "model=gpt-realtime-2.1" in fake.openai_headers["query"]
    upd = next(m for m in fake.openai_in if m["type"] == "session.update")["session"]
    assert upd["type"] == "realtime"
    assert upd["audio"]["input"]["format"] == {"type": "audio/pcmu"}
    assert upd["audio"]["output"] == {"format": {"type": "audio/pcmu"}, "voice": "cedar"}
    assert "You are the reception desk." in upd["instructions"] and "Termin bestaetigen" in upd["instructions"]
    assert {t["name"] for t in upd["tools"]} == {"report_call_result", "end_call"}
    first = next(m for m in fake.openai_in if m["type"] == "response.create")
    assert "Guten Tag!" in first["response"]["instructions"]
    appends = [m for m in fake.openai_in if m["type"] == "input_audio_buffer.append"]
    assert len(appends) >= 5 and base64.b64decode(appends[0]["audio"]) == b"\xff" * 160
    trunc = next(m for m in fake.openai_in if m["type"] == "conversation.item.truncate")
    assert trunc["item_id"] == "item1" and trunc["audio_end_ms"] == 20
    outputs = [m for m in fake.openai_in if m["type"] == "conversation.item.create"]
    assert {o["item"]["call_id"] for o in outputs} == {"fc1", "fc2"}

    # --- Twilio side
    media = [m for m in got if m["event"] == "media"]
    assert media and media[0]["streamSid"] == "MZ1"
    assert base64.b64decode(media[0]["media"]["payload"]) == AGENT_AUDIO
    assert any(m["event"] == "clear" for m in got)
    for _ in range(100):
        if any(r["op"] == "update_call" for r in fake.twilio):
            break
        await asyncio.sleep(0.05)
    hang = next(r for r in fake.twilio if r["op"] == "update_call")
    assert hang == {"op": "update_call", "call_sid": "CA_fake_1", "form": {"Status": "completed"}}

    assert (await signed_post(api, status_path, {"CallSid": "CA_fake_1", "CallStatus": "completed",
                                                 "CallDuration": "12"})).status_code == 204
    c = await wait_call(api, call["id"])
    assert c["status"] == "completed" and c["duration_s"] == 12
    assert c["result"] == {"outcome": "booked", "summary": "Termin am Montag"}
    assert [t["role"] for t in c["transcript"]] == ["agent", "caller"]
    assert c["provider_session_ref"] == "sess_fake" and "agent_hangup" in c["end_reason"]


async def test_twilio_inbound_with_elevenlabs(api, fake):
    conn = await setup_twilio(api, fake)
    ok(await api.post("/api/v1/providers", json={"name": "ElevenLabs", "adapter": "elevenlabs",
                                                 "config": {"api_base": fake.base, "ws_base": fake.ws},
                                                 "secrets": {"api_key": "xi-test"}}))
    ok(await api.post("/api/v1/agents", json={"name": "Reception", "greeting": "Willkommen!"}))
    bad = ok(await api.put("/api/v1/mappings", json={"agent": "Reception", "provider": "ElevenLabs"}))
    assert [i["code"] for i in bad["issues"]] == ["remote_agent_ref_required"]
    r = await api.put("/api/v1/phone-numbers/Frankfurt/inbound-route", json={"agent": "Reception", "provider": "ElevenLabs"})
    assert r.status_code == 422
    ok(await api.put("/api/v1/mappings", json={"agent": "Reception", "provider": "ElevenLabs",
                                               "remote_agent_ref": "agent_el_1",
                                               "settings": {"overrides": ["first_message"],
                                                            "dynamic_variables": {"site": "Frankfurt"}}}))
    ok(await api.put("/api/v1/phone-numbers/Frankfurt/inbound-route",
                     json={"agent": "Reception", "provider": "ElevenLabs", "task": "Empfang"}))

    voice_path = f"/carriers/twilio/{conn['id']}/voice"
    params = {"CallSid": "CA_in_1", "From": CALLER, "To": NUMBER, "Direction": "inbound", "AccountSid": "AC123"}
    assert (await api.post(voice_path, data=params)).status_code == 403  # unsigned
    resp = await signed_post(api, voice_path, params)
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/xml")
    ws_url, token = stream_from_twiml(resp.text)
    call_id = ws_url.rsplit("/", 1)[1]

    # a wrong media token is refused
    with pytest.raises(websockets.ConnectionClosed):
        async with websockets.connect(ws_url) as ws:
            await ws.send(json.dumps({"event": "start", "start": {"streamSid": "MZ0", "customParameters": {"token": "x"}}}))
            await asyncio.wait_for(ws.recv(), 5)

    got = await play_twilio(ws_url, token, "CA_in_1")
    init = fake.el_in[0]
    assert fake.el_query["agent_id"] == "agent_el_1"
    assert init["type"] == "conversation_initiation_client_data"
    dv = init["dynamic_variables"]
    assert dv["task"] == "Empfang" and dv["site"] == "Frankfurt" and dv["from_number"] == CALLER and dv["direction"] == "inbound"
    assert init["conversation_config_override"] == {"agent": {"first_message": "Willkommen!"}}
    assert {"type": "pong", "event_id": 7} in fake.el_in
    chunks = [m for m in fake.el_in if "user_audio_chunk" in m]
    assert base64.b64decode(chunks[0]["user_audio_chunk"]) == b"\xff" * 160
    assert any(m.get("type") == "client_tool_result" and m["tool_call_id"] == "t1" for m in fake.el_in)
    assert base64.b64decode([m for m in got if m["event"] == "media"][0]["media"]["payload"]) == AGENT_AUDIO
    assert any(m["event"] == "clear" for m in got)

    c = await wait_call(api, call_id)
    assert c["direction"] == "inbound" and c["status"] == "completed" and c["carrier_call_ref"] == "CA_in_1"
    assert c["provider_session_ref"] == "conv_1" and c["result"]["outcome"] == "routed"
    assert {t["role"] for t in c["transcript"]} == {"agent", "caller"}

    # unrouted number: polite rejection, recorded as a rejected call
    ok(await api.post("/api/v1/phone-numbers", json={"e164": "+49302222222", "carrier": "Twilio DE"}))
    resp = await signed_post(api, voice_path, {"CallSid": "CA_in_2", "From": CALLER, "To": "+49302222222"})
    assert "<Hangup/>" in resp.text


async def test_elevenlabs_wrong_audio_format_is_reported(api, fake):
    fake.el_format = "pcm_16000"
    conn = await setup_twilio(api, fake)
    ok(await api.post("/api/v1/providers", json={"name": "EL", "adapter": "elevenlabs",
                                                 "config": {"api_base": fake.base, "ws_base": fake.ws},
                                                 "secrets": {"api_key": "xi-test"}}))
    ok(await api.post("/api/v1/agents", json={"name": "R"}))
    ok(await api.put("/api/v1/mappings", json={"agent": "R", "provider": "EL", "remote_agent_ref": "agent_el_1"}))
    ok(await api.put("/api/v1/phone-numbers/Frankfurt/inbound-route", json={"agent": "R", "provider": "EL"}))
    resp = await signed_post(api, f"/carriers/twilio/{conn['id']}/voice", {"CallSid": "CA3", "From": CALLER, "To": NUMBER})
    ws_url, token = stream_from_twiml(resp.text)
    await play_twilio(ws_url, token, "CA3", frames=2)
    c = await wait_call(api, ws_url.rsplit("/", 1)[1])
    assert "ulaw_8000" in (c["error"] or "") and "audio_format_mismatch" in c["end_reason"]
