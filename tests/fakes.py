"""Protocol-level fakes of Twilio REST, OpenAI Realtime and ElevenLabs Agents, used to verify that the real
adapters speak the documented wire protocols. They run as a separate HTTP/WebSocket server."""
from __future__ import annotations

import asyncio
import base64
import json

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse

AGENT_AUDIO = b"\x7f" * 160


class FakeState:
    def __init__(self):
        self.twilio: list[dict] = []
        self.openai_in: list[dict] = []
        self.openai_headers: dict = {}
        self.el_in: list[dict] = []
        self.el_query: dict = {}
        self.el_format = "ulaw_8000"


def build_fake_app(state: FakeState, port_ref: dict) -> FastAPI:
    app = FastAPI()

    # ------------------------------------------------------------------ Twilio REST
    @app.post("/2010-04-01/Accounts/{sid}/Calls.json")
    async def create_call(sid: str, request: Request):
        form = await request.form()
        state.twilio.append({"op": "create_call", "sid": sid, "auth": request.headers.get("authorization"),
                             "form": list(form.multi_items())})
        return JSONResponse({"sid": "CA_fake_1", "status": "queued"}, status_code=201)

    @app.post("/2010-04-01/Accounts/{sid}/Calls/{csid}.json")
    async def update_call(sid: str, csid: str, request: Request):
        form = await request.form()
        state.twilio.append({"op": "update_call", "call_sid": csid, "form": dict(form)})
        return {"sid": csid, "status": "completed"}

    @app.get("/2010-04-01/Accounts/{sid}/IncomingPhoneNumbers.json")
    async def list_numbers(sid: str, PhoneNumber: str):
        state.twilio.append({"op": "lookup_number", "number": PhoneNumber})
        return {"incoming_phone_numbers": [{"sid": "PN123", "phone_number": PhoneNumber, "friendly_name": "FRA",
                                            "voice_url": "", "capabilities": {"voice": True, "sms": True, "mms": False}}]}

    @app.post("/2010-04-01/Accounts/{sid}/IncomingPhoneNumbers/{pn}.json")
    async def update_number(sid: str, pn: str, request: Request):
        form = await request.form()
        state.twilio.append({"op": "update_number", "pn": pn, "form": dict(form)})
        return {"sid": pn}

    # ------------------------------------------------------------------ OpenAI Realtime
    @app.websocket("/v1/realtime")
    async def openai_rt(ws: WebSocket):
        state.openai_headers = dict(ws.headers) | {"query": str(ws.url.query)}
        await ws.accept()
        await ws.send_text(json.dumps({"type": "session.created", "session": {"id": "sess_fake"}}))
        appends = 0
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                state.openai_in.append(msg)
                if msg["type"] == "input_audio_buffer.append":
                    appends += 1
                    if appends == 5:
                        await ws.send_text(json.dumps({"type": "response.output_audio.delta", "item_id": "item1",
                                                       "delta": base64.b64encode(AGENT_AUDIO).decode()}))
                        await ws.send_text(json.dumps({"type": "response.output_audio_transcript.done",
                                                       "transcript": "Hallo, hier ist die Rezeption."}))
                        await ws.send_text(json.dumps({"type": "input_audio_buffer.speech_started"}))
                        await ws.send_text(json.dumps({"type": "conversation.item.input_audio_transcription.completed",
                                                       "transcript": "Ich moechte einen Termin."}))
                        await ws.send_text(json.dumps({"type": "response.function_call_arguments.done",
                                                       "call_id": "fc1", "name": "report_call_result",
                                                       "arguments": json.dumps({"outcome": "booked",
                                                                                "summary": "Termin am Montag"})}))
                        await ws.send_text(json.dumps({"type": "response.function_call_arguments.done",
                                                       "call_id": "fc2", "name": "end_call", "arguments": "{}"}))
                        await ws.send_text(json.dumps({"type": "response.done"}))
        except Exception:
            return

    # ------------------------------------------------------------------ ElevenLabs Agents
    @app.get("/v1/convai/conversation/get-signed-url")
    async def signed_url(agent_id: str, request: Request):
        if request.headers.get("xi-api-key") != "xi-test":
            return JSONResponse({"detail": "bad key"}, status_code=401)
        return {"signed_url": f"ws://127.0.0.1:{port_ref['port']}/v1/convai/conversation?agent_id={agent_id}&token=signed123"}

    @app.websocket("/v1/convai/conversation")
    async def el_ws(ws: WebSocket):
        state.el_query = dict(ws.query_params)
        if ws.query_params.get("token") != "signed123":
            await ws.close(code=4401)
            return
        await ws.accept()
        state.el_in.append(json.loads(await ws.receive_text()))  # conversation_initiation_client_data
        await ws.send_text(json.dumps({"type": "conversation_initiation_metadata",
                                       "conversation_initiation_metadata_event": {
                                           "conversation_id": "conv_1", "agent_output_audio_format": state.el_format,
                                           "user_input_audio_format": state.el_format}}))
        await ws.send_text(json.dumps({"type": "ping", "ping_event": {"event_id": 7, "ping_ms": 0}}))
        chunks = 0
        try:
            while True:
                msg = json.loads(await asyncio.wait_for(ws.receive_text(), 5))
                state.el_in.append(msg)
                if "user_audio_chunk" in msg:
                    chunks += 1
                    if chunks == 3:
                        await ws.send_text(json.dumps({"type": "audio", "audio_event": {
                            "audio_base_64": base64.b64encode(AGENT_AUDIO).decode(), "event_id": 1}}))
                        await ws.send_text(json.dumps({"type": "agent_response", "agent_response_event": {
                            "agent_response": "Willkommen in Frankfurt."}}))
                        await ws.send_text(json.dumps({"type": "user_transcript", "user_transcription_event": {
                            "user_transcript": "Hallo?"}}))
                        await ws.send_text(json.dumps({"type": "interruption", "interruption_event": {"event_id": 1}}))
                        await ws.send_text(json.dumps({"type": "client_tool_call", "client_tool_call": {
                            "tool_name": "report_call_result", "tool_call_id": "t1",
                            "parameters": {"outcome": "routed", "summary": "Caller greeted"}}}))
                elif msg.get("type") == "client_tool_result":
                    await asyncio.sleep(0.05)
                    await ws.close()
                    return
        except Exception:
            return

    return app
