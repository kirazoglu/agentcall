"""Twilio Programmable Voice carrier adapter (REST API + Media Streams over WebSocket).

Audio leg: Twilio <Connect><Stream> bidirectional media stream, G.711 mu-law 8 kHz.
Routes (mounted under /carriers/twilio):
  POST /{connection_id}/voice                 inbound call webhook (set as the number's Voice URL)
  POST /{connection_id}/status/{call_id}      call status callback
  WS   /{connection_id}/media/{call_id}       media stream
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from urllib.parse import urlencode
from typing import TYPE_CHECKING
from xml.sax.saxutils import quoteattr, escape

import httpx
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from ...errors import CarrierError, GatewayError
from ..base import (INBOUND, OUTBOUND, WS_PCMU_8K, Capabilities, CarrierAdapter, CarrierEvent, CarrierStream, Issue,
                    PlaceCallResult)

if TYPE_CHECKING:
    from ...models import Call, CarrierConnection, PhoneNumber
    from ...runtime import Runtime

log = logging.getLogger("gateway.twilio")
DEFAULT_API = "https://api.twilio.com"

STATUS_MAP = {
    "queued": "dialing", "initiated": "dialing", "ringing": "ringing", "in-progress": "in_progress",
    "answered": "in_progress", "completed": "completed", "busy": "busy", "no-answer": "no_answer",
    "failed": "failed", "canceled": "canceled",
}


def twilio_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def twiml(body: str) -> Response:
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>', media_type="text/xml")


class TwilioMediaStream(CarrierStream):
    media_format = WS_PCMU_8K

    def __init__(self, ws: WebSocket, stream_sid: str):
        self.ws = ws
        self.stream_sid = stream_sid
        self.closed = False

    async def receive(self) -> CarrierEvent | None:
        while True:
            try:
                raw = await self.ws.receive_text()
            except (WebSocketDisconnect, RuntimeError):
                return None
            msg = json.loads(raw)
            ev = msg.get("event")
            if ev == "media":
                media = msg.get("media", {})
                if media.get("track", "inbound") != "inbound":
                    continue
                return CarrierEvent("audio", base64.b64decode(media.get("payload", "")))
            if ev == "dtmf":
                return CarrierEvent("dtmf", data={"digit": msg.get("dtmf", {}).get("digit")})
            if ev == "stop":
                return CarrierEvent("stop", data={"reason": "carrier_stop"})
            if ev == "mark":
                return CarrierEvent("mark", data=msg.get("mark", {}))
            # connected / start duplicates etc. are ignored

    async def send_audio(self, audio: bytes) -> None:
        if self.closed:
            return
        await self.ws.send_text(json.dumps({"event": "media", "streamSid": self.stream_sid,
                                            "media": {"payload": base64.b64encode(audio).decode()}}))

    async def clear(self) -> None:
        if not self.closed:
            await self.ws.send_text(json.dumps({"event": "clear", "streamSid": self.stream_sid}))

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                await self.ws.close()
            except Exception:
                pass


class TwilioCarrier(CarrierAdapter):
    kind = "twilio"
    title = "Twilio Programmable Voice"
    description = "Calls via Twilio REST API; audio via bidirectional Media Streams (mu-law 8 kHz)."
    config_fields = {
        "account_sid": "Twilio Account SID (AC...) - required",
        "ring_timeout": "seconds to ring outbound calls (default 30)",
        "machine_detection": "optional Twilio MachineDetection value, e.g. 'Enable'",
        "api_base": "override API base URL (only if GATEWAY_ALLOW_ENDPOINT_OVERRIDES=true)",
    }
    secret_fields = {"auth_token": "Twilio Auth Token (use 'env:TWILIO_AUTH_TOKEN')"}
    required_secrets = ("auth_token",)
    endpoint_config_keys = ("api_base",)

    def capabilities(self, conn) -> Capabilities:
        return Capabilities(directions={INBOUND, OUTBOUND}, media=[WS_PCMU_8K])

    def check_config(self, rt: "Runtime", conn) -> list[Issue]:
        issues = super().check_config(rt, conn)
        sid = (conn.config or {}).get("account_sid", "")
        if not str(sid).startswith("AC"):
            issues.append(Issue("config_invalid", "config.account_sid must be a Twilio Account SID (AC...)"))
        base = rt.settings.public_base_url
        if not base.startswith("https://"):
            local = any(h in base for h in ("://localhost", "://127.0.0.1"))
            issues.append(Issue("public_url_not_https",
                                "PUBLIC_BASE_URL must be https:// so Twilio can reach webhooks and the wss media stream",
                                severity="warning" if local else "error"))
        return issues

    # ---- helpers -----------------------------------------------------------------------
    def _client(self, rt: "Runtime", conn) -> tuple[httpx.AsyncClient, str]:
        sid = conn.config["account_sid"]
        token = rt.secrets.resolve(conn.secrets, "auth_token") or ""
        base = rt.endpoint(conn.config, "api_base", DEFAULT_API)
        client = httpx.AsyncClient(base_url=f"{base}/2010-04-01/Accounts/{sid}", auth=(sid, token), timeout=15)
        return client, sid

    def _urls(self, rt: "Runtime", conn, call_id: str) -> tuple[str, str]:
        status = f"{rt.settings.public_base_url}/carriers/twilio/{conn.id}/status/{call_id}"
        media = f"{rt.settings.public_ws_base}/carriers/twilio/{conn.id}/media/{call_id}"
        return status, media

    def inbound_webhook_url(self, rt: "Runtime", conn) -> str:
        return f"{rt.settings.public_base_url}/carriers/twilio/{conn.id}/voice"

    async def _stream_twiml(self, rt: "Runtime", conn, call_id: str) -> str:
        token = await rt.calls.issue_media_token(call_id)
        _, media = self._urls(rt, conn, call_id)
        return (f"<Connect><Stream url={quoteattr(media)}>"
                f"<Parameter name=\"token\" value={quoteattr(token)}/></Stream></Connect>")

    # ---- adapter operations --------------------------------------------------------------
    async def place_call(self, rt, conn, call, number) -> PlaceCallResult:
        status_url, _ = self._urls(rt, conn, call.id)
        body = await self._stream_twiml(rt, conn, call.id)
        form = [
            ("To", call.to_e164), ("From", call.from_e164),
            ("Twiml", f"<Response>{body}</Response>"),
            ("StatusCallback", status_url), ("StatusCallbackMethod", "POST"),
            ("Timeout", str(conn.config.get("ring_timeout", 30))),
        ]
        for ev in ("initiated", "ringing", "answered", "completed"):
            form.append(("StatusCallbackEvent", ev))
        if conn.config.get("machine_detection"):
            form.append(("MachineDetection", str(conn.config["machine_detection"])))
        client, _ = self._client(rt, conn)
        async with client:
            # repeated keys (StatusCallbackEvent) -> encode the form body explicitly
            r = await client.post("/Calls.json", content=urlencode(form),
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
        if r.status_code >= 300:
            raise CarrierError(f"Twilio rejected the call ({r.status_code})", _twilio_err(r))
        data = r.json()
        return PlaceCallResult(carrier_call_ref=data.get("sid"), status=STATUS_MAP.get(data.get("status"), "dialing"))

    async def hangup(self, rt, conn, call) -> None:
        if not call.carrier_call_ref:
            return
        client, _ = self._client(rt, conn)
        async with client:
            r = await client.post(f"/Calls/{call.carrier_call_ref}.json", data={"Status": "completed"})
        if r.status_code >= 300 and r.status_code != 404:
            raise CarrierError(f"Twilio hangup failed ({r.status_code})", _twilio_err(r))

    async def attach_number(self, rt, conn, e164, configure_webhooks=False) -> dict:
        client, _ = self._client(rt, conn)
        async with client:
            r = await client.get("/IncomingPhoneNumbers.json", params={"PhoneNumber": e164})
            if r.status_code >= 300:
                raise CarrierError(f"Twilio number lookup failed ({r.status_code})", _twilio_err(r))
            items = r.json().get("incoming_phone_numbers", [])
            if not items:
                raise CarrierError(f"{e164} is not a number in this Twilio account")
            pn = items[0]
            info = {"verified": True, "friendly_name": pn.get("friendly_name"), "voice_url": pn.get("voice_url")}
            if configure_webhooks:
                upd = await client.post(f"/IncomingPhoneNumbers/{pn['sid']}.json", data={
                    "VoiceUrl": self.inbound_webhook_url(rt, conn), "VoiceMethod": "POST"})
                if upd.status_code >= 300:
                    raise CarrierError(f"Twilio webhook update failed ({upd.status_code})", _twilio_err(upd))
                info["voice_url"] = self.inbound_webhook_url(rt, conn)
                info["webhooks_configured"] = True
        caps = [k for k, v in (pn.get("capabilities") or {}).items() if v] or ["voice"]
        return {"carrier_ref": pn["sid"], "capabilities": caps, "info": info}

    # ---- webhooks & media --------------------------------------------------------------
    def build_router(self, rt: "Runtime") -> APIRouter:
        router = APIRouter()
        adapter = self

        async def verify(request: Request, conn) -> dict[str, str]:
            form = await request.form()
            params = {k: str(v) for k, v in form.items()}
            if rt.settings.verify_twilio_signatures:
                token = rt.secrets.resolve(conn.secrets, "auth_token") or ""
                url = rt.settings.public_base_url + request.url.path
                if request.url.query:
                    url += "?" + request.url.query
                expected = twilio_signature(token, url, params)
                if not token or not hmac.compare_digest(expected, request.headers.get("x-twilio-signature", "")):
                    raise GatewayError("invalid Twilio signature")
            return params

        @router.post("/{connection_id}/voice")
        async def inbound(connection_id: str, request: Request):
            conn = await rt.calls.get_carrier_connection(connection_id, adapter_kind="twilio")
            if conn is None:
                return Response(status_code=404)
            try:
                p = await verify(request, conn)
            except GatewayError:
                return Response("invalid signature", status_code=403)
            try:
                call = await rt.calls.accept_inbound(conn, to_e164=p.get("To", ""), from_e164=p.get("From", ""),
                                                     carrier_call_ref=p.get("CallSid"))
            except GatewayError as e:
                log.warning("inbound call to %s rejected: %s", p.get("To"), e.message)
                return twiml("<Say>Sorry, this number is not available right now.</Say><Hangup/>")
            status_url, _ = adapter._urls(rt, conn, call.id)
            body = await adapter._stream_twiml(rt, conn, call.id)
            # inbound status updates arrive via the number's status callback if configured;
            # the bridge also finalizes the call when the stream stops.
            return twiml(body)

        @router.post("/{connection_id}/status/{call_id}")
        async def status(connection_id: str, call_id: str, request: Request):
            conn = await rt.calls.get_carrier_connection(connection_id, adapter_kind="twilio")
            if conn is None:
                return Response(status_code=404)
            try:
                p = await verify(request, conn)
            except GatewayError:
                return Response("invalid signature", status_code=403)
            st = STATUS_MAP.get(p.get("CallStatus", ""), None)
            if st:
                extra = {}
                if p.get("CallDuration"):
                    extra["duration_s"] = int(p["CallDuration"])
                if p.get("AnsweredBy"):
                    extra["meta_patch"] = {"answered_by": p["AnsweredBy"]}
                if st in ("busy", "no_answer", "failed", "canceled", "completed"):
                    extra["end_reason"] = p.get("CallStatus")
                await rt.calls.update_status(call_id, st, carrier_call_ref=p.get("CallSid"), **extra)
            return Response(status_code=204)

        @router.websocket("/{connection_id}/media/{call_id}")
        async def media(ws: WebSocket, connection_id: str, call_id: str):
            await ws.accept()
            stream_sid = None
            try:
                while stream_sid is None:
                    msg = json.loads(await ws.receive_text())
                    if msg.get("event") == "start":
                        start = msg.get("start", {})
                        token = (start.get("customParameters") or {}).get("token", "")
                        if not await rt.calls.verify_media_token(call_id, token):
                            log.warning("media stream for %s rejected: bad token", call_id)
                            await ws.close(code=4403)
                            return
                        stream_sid = start.get("streamSid") or msg.get("streamSid")
                        if start.get("callSid"):
                            await rt.calls.update_status(call_id, "in_progress", carrier_call_ref=start["callSid"])
                        else:
                            await rt.calls.update_status(call_id, "in_progress")
            except WebSocketDisconnect:
                return
            stream = TwilioMediaStream(ws, stream_sid)
            await rt.calls.run_bridge(call_id, stream)

        return router


def _twilio_err(r: httpx.Response) -> dict:
    try:
        d = r.json()
        return {"twilio_code": d.get("code"), "twilio_message": d.get("message"), "status": r.status_code}
    except Exception:
        return {"status": r.status_code, "body": escape(r.text[:300])}
