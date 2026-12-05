"""Call orchestration and the media bridge.

The bridge connects any CarrierStream to any ProviderSession using only the abstract adapter
protocol: caller audio -> provider, provider audio/clear -> carrier, transcripts/results -> call record.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, select

from .. import adapters
from ..adapters.base import INBOUND, OUTBOUND, CarrierStream, SessionSpec
from ..auth import SYSTEM, Principal
from ..errors import BadRequest, CarrierError, Conflict, GatewayError, InvalidCombination, NotFound
from ..models import Agent, AgentProviderBinding, Call, CallEvent, CarrierConnection, ConversationProvider, PhoneNumber
from ..security import hash_token, new_id, new_token, safe_equals
from . import audit, resolve
from .validation import validate
from .views import agent_snapshot, call_view, ref_named

log = logging.getLogger("gateway.calls")

TERMINAL = {"completed", "failed", "busy", "no_answer", "canceled", "rejected"}
ACTIVE = {"queued", "dialing", "ringing", "in_progress"}
ORDER = {"queued": 0, "dialing": 1, "ringing": 2, "in_progress": 3}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class ActiveBridge:
    stream: CarrierStream
    started: float = field(default_factory=time.monotonic)
    transcript: list = field(default_factory=list)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    stop_reason: str | None = None


class CallManager:
    def __init__(self, rt):
        self.rt = rt
        self.bridges: dict[str, ActiveBridge] = {}
        self._waiters: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, call_id: str) -> asyncio.Lock:
        # serializes state changes of one call inside this process (SQLite has no row locks);
        # Postgres additionally gets SELECT ... FOR UPDATE
        return self._locks.setdefault(call_id, asyncio.Lock())

    # ------------------------------------------------------------------ helpers
    async def get_call_row(self, call_id: str) -> Call:
        async with self.rt.session() as db:
            c = await db.get(Call, call_id)
            if c is None:
                raise NotFound(f"call '{call_id}' not found")
            return c

    async def get_carrier_connection(self, conn_id: str, adapter_kind: str | None = None) -> CarrierConnection | None:
        async with self.rt.session() as db:
            c = await db.get(CarrierConnection, conn_id)
            if c is None or (adapter_kind and c.adapter != adapter_kind):
                return None
            return c

    async def add_event(self, call_id: str, type_: str, data: dict | None = None) -> None:
        async with self.rt.session() as db:
            db.add(CallEvent(call_id=call_id, type=type_, data=data or {}))
            await db.commit()

    async def _active_count(self) -> int:
        async with self.rt.session() as db:
            return (await db.execute(select(func.count()).select_from(Call).where(Call.status.in_(ACTIVE)))).scalar_one()

    def _waiter(self, call_id: str) -> asyncio.Event:
        return self._waiters.setdefault(call_id, asyncio.Event())

    async def wait_for_end(self, call_id: str, timeout: float) -> None:
        c = await self.get_call_row(call_id)
        if c.status in TERMINAL and call_id not in self.bridges:
            return
        try:
            await asyncio.wait_for(self._waiter(call_id).wait(), timeout)
        except asyncio.TimeoutError:
            pass

    # ------------------------------------------------------------------ media tokens
    async def issue_media_token(self, call_id: str) -> str:
        token = new_token("mt", 24)
        async with self.rt.session() as db:
            c = await db.get(Call, call_id)
            c.media_token_hash = hash_token(token)
            await db.commit()
        return token

    async def verify_media_token(self, call_id: str, token: str) -> bool:
        async with self.rt.session() as db:
            c = await db.get(Call, call_id)
            ok = bool(c and c.media_token_hash and token and safe_equals(c.media_token_hash, hash_token(token)))
            if ok and c.status in TERMINAL:
                ok = False
            return ok

    # ------------------------------------------------------------------ status
    async def update_status(self, call_id: str, status: str, carrier_call_ref: str | None = None,
                            duration_s: int | None = None, end_reason: str | None = None, error: str | None = None,
                            meta_patch: dict | None = None) -> None:
        became_terminal = False
        async with self._lock(call_id), self.rt.session() as db:
            # row lock: carrier callbacks and the bridge may finalize the same call concurrently
            c = await db.get(Call, call_id, with_for_update=True)
            if c is None:
                return
            if carrier_call_ref and not c.carrier_call_ref:
                c.carrier_call_ref = carrier_call_ref
            if meta_patch:
                c.meta = {**(c.meta or {}), **meta_patch}
            if c.status in TERMINAL:
                # late callbacks may only add details; the carrier's own duration is authoritative
                if duration_s is not None:
                    c.duration_s = duration_s
                await db.commit()
                return
            if status in ORDER and ORDER.get(c.status, -1) >= ORDER[status]:
                await db.commit()
                return
            prev = c.status
            c.status = status
            if status == "in_progress" and c.answered_at is None:
                c.answered_at = _now()
            if status in TERMINAL:
                became_terminal = True
                c.ended_at = c.ended_at or _now()
                if duration_s is not None:
                    c.duration_s = duration_s
                elif c.answered_at and c.duration_s is None:
                    c.duration_s = int((_aware(c.ended_at) - _aware(c.answered_at)).total_seconds())
                elif c.duration_s is None:
                    c.duration_s = 0
                c.end_reason = c.end_reason or end_reason or status
            if error:
                c.error = error
            db.add(CallEvent(call_id=call_id, type="status", data={"from": prev, "to": status,
                                                                   **({"error": error} if error else {})}))
            await db.commit()
        if became_terminal:
            b = self.bridges.get(call_id)
            if b:
                b.stop_reason = b.stop_reason or "carrier_ended"
                b.stop.set()
            else:
                self._waiter(call_id).set()

    # ------------------------------------------------------------------ outbound
    async def start_outbound(self, actor: Principal, from_number: str, to: str, provider: str, agent: str,
                             task: str | None = None, metadata: dict | None = None) -> dict:
        rt = self.rt
        if await self._active_count() >= rt.settings.max_concurrent_calls:
            raise Conflict(f"concurrent call limit reached ({rt.settings.max_concurrent_calls})")
        async with rt.session() as db:
            n = await resolve.number(db, from_number)
            p = await resolve.provider(db, provider)
            a = await resolve.agent(db, agent)
            v = await validate(rt, db, OUTBOUND, n, p, a, destination=to)
            if not v["valid"]:
                raise InvalidCombination("combination rejected before dialing; no call was placed", v)
            call = Call(id=new_id("cal"), direction=OUTBOUND, status="dialing", from_e164=n.e164,
                        to_e164=v["resolved"]["destination"], phone_number_id=n.id,
                        carrier_connection_id=n.carrier_connection_id, provider_id=p.id, agent_id=a.id,
                        binding_id=v["resolved"]["mapping_id"], task=task, requested_by=actor.name,
                        meta={"media_format": v["media_format"], "carrier_adapter": n.carrier_connection.adapter,
                              "provider_adapter": p.adapter, "via": actor.source, **(metadata or {})})
            db.add(call)
            await audit.record(db, actor, "call.start", "call", call.id, None,
                               {"from": n.e164, "to": call.to_e164, "provider": p.name, "agent": a.name, "task": task})
            await db.commit()
            conn, number = n.carrier_connection, n
        cad = adapters.carrier(conn.adapter)
        try:
            res = await cad.place_call(rt, conn, call, number)
        except GatewayError as e:
            await self.update_status(call.id, "failed", error=e.message, end_reason="carrier_error")
            raise
        except Exception as e:  # network etc.
            await self.update_status(call.id, "failed", error=str(e), end_reason="carrier_error")
            raise CarrierError(f"carrier request failed: {e}")
        await self.update_status(call.id, res.status or "dialing", carrier_call_ref=res.carrier_call_ref)
        return await self.get_call(call.id)

    # ------------------------------------------------------------------ inbound
    async def accept_inbound(self, conn: CarrierConnection, to_e164: str, from_e164: str,
                             carrier_call_ref: str | None = None, actor: Principal = SYSTEM) -> Call:
        rt = self.rt
        async with rt.session() as db:
            try:
                to = resolve.normalize_e164(to_e164)
            except BadRequest:
                raise NotFound(f"unknown called number {to_e164!r}")
            n = (await db.execute(select(PhoneNumber).where(PhoneNumber.e164 == to))).scalar_one_or_none()
            if n is None or n.carrier_connection_id != conn.id:
                raise NotFound(f"{to} is not registered on carrier connection '{conn.name}'")
            r = await resolve.route_for(db, n.id)
            reason, v = None, None
            if r is None or not r.enabled:
                reason = "no_inbound_route"
            else:
                v = await validate(rt, db, INBOUND, n, r.provider, r.agent)
                if not v["valid"]:
                    reason = "invalid_inbound_route"
            if await self._active_count() >= rt.settings.max_concurrent_calls:
                reason = "concurrency_limit"
            call = Call(id=new_id("cal"), direction=INBOUND, status="ringing" if not reason else "rejected",
                        from_e164=from_e164 or "unknown", to_e164=n.e164, phone_number_id=n.id,
                        carrier_connection_id=conn.id, provider_id=r.provider_id if r else None,
                        agent_id=r.agent_id if r else None, binding_id=(v or {}).get("resolved", {}).get("mapping_id"),
                        task=r.task if r else None, carrier_call_ref=carrier_call_ref, requested_by=actor.name,
                        meta={"media_format": (v or {}).get("media_format"), "carrier_adapter": conn.adapter,
                              "provider_adapter": r.provider.adapter if r else None, "via": actor.source})
            if reason:
                call.ended_at, call.end_reason, call.duration_s = _now(), reason, 0
                call.error = "; ".join(e["message"] for e in (v or {}).get("errors", [])) or reason
            db.add(call)
            await db.commit()
            if reason:
                raise InvalidCombination(f"inbound call to {n.e164} rejected: {reason}", v)
            return call

    async def simulate_inbound(self, actor: Principal, to: str, from_number: str = "+15550000001",
                               wait: bool = True, timeout: float = 15.0) -> dict:
        """Simulate a carrier webhook for numbers on a test-adapter carrier connection."""
        async with self.rt.session() as db:
            n = await resolve.number(db, to)
            conn = n.carrier_connection
        cad = adapters.carrier(conn.adapter)
        if not cad.is_test_adapter:
            raise BadRequest(f"{n.e164} is on a '{conn.adapter}' carrier; inbound simulation only works with test carriers. "
                             "Call the number from a phone instead.")
        try:
            call = await self.accept_inbound(conn, n.e164, from_number, carrier_call_ref=None, actor=actor)
        except InvalidCombination as e:
            return {"accepted": False, "reason": e.message, "validation": e.details}
        task = self.rt.spawn(cad.run_media(self.rt, conn.config or {}, call.id), name=f"sim-in-{call.id}")
        if wait:
            await asyncio.wait_for(asyncio.shield(task), timeout)
            await self.wait_for_end(call.id, timeout)
        return {"accepted": True, "call": await self.get_call(call.id)}

    # ------------------------------------------------------------------ bridge
    async def _bridge_spec(self, call_id: str) -> tuple[SessionSpec, ConversationProvider, CarrierConnection, Call] | None:
        async with self.rt.session() as db:
            call = await db.get(Call, call_id)
            if call is None or call.status in TERMINAL:
                return None
            p = await db.get(ConversationProvider, call.provider_id)
            a = await db.get(Agent, call.agent_id)
            b = await db.get(AgentProviderBinding, call.binding_id) if call.binding_id else None
            conn = await db.get(CarrierConnection, call.carrier_connection_id)
            if not (p and a and b and conn):
                return None
            spec = SessionSpec(
                call_id=call.id, direction=call.direction, from_e164=call.from_e164, to_e164=call.to_e164,
                task=call.task, media_format=(call.meta or {}).get("media_format") or "",
                agent=agent_snapshot(a), remote_agent_ref=b.remote_agent_ref,
                settings={**(a.settings or {}), **(b.settings or {})},
                provider_name=p.name, provider_config=p.config or {}, provider_secrets=p.secrets or {})
            return spec, p, conn, call

    async def close_stream(self, call_id: str, reason: str = "hangup") -> None:
        b = self.bridges.get(call_id)
        if b:
            b.stop_reason = b.stop_reason or reason
            b.stop.set()
            await b.stream.close()

    async def run_bridge(self, call_id: str, stream: CarrierStream) -> None:
        rt = self.rt
        loaded = await self._bridge_spec(call_id)
        if loaded is None:
            log.warning("bridge for %s not started: call missing, terminal or incomplete", call_id)
            await stream.close()
            return
        spec, provider_row, conn, call = loaded
        bridge = ActiveBridge(stream)
        self.bridges[call_id] = bridge
        result: dict | None = None
        session_ref: str | None = None
        errors: list[str] = []
        ended_by = "carrier"
        reason = "completed"
        try:
            try:
                session = await adapters.provider(provider_row.adapter).open_session(rt, spec)
            except Exception as e:
                log.exception("provider session failed for %s", call_id)
                await self.update_status(call_id, "failed", error=f"provider session failed: {e}",
                                         end_reason="provider_error")
                return

            async def uplink():
                while True:
                    ev = await stream.receive()
                    if ev is None:
                        return "carrier_closed"
                    if ev.type == "stop":
                        return ev.data.get("reason", "carrier_stop")
                    if ev.type == "audio":
                        await session.send_audio(ev.audio)
                    elif ev.type == "dtmf" and ev.data.get("digit"):
                        await session.send_dtmf(ev.data["digit"])

            async def downlink():
                nonlocal result, session_ref
                async for ev in session.events():
                    if ev.type == "audio":
                        await stream.send_audio(ev.audio)
                    elif ev.type == "clear":
                        await stream.clear()
                    elif ev.type == "transcript" and ev.text:
                        bridge.transcript.append({"role": ev.role, "text": ev.text,
                                                  "t": round(time.monotonic() - bridge.started, 2)})
                    elif ev.type == "result":
                        result = {**(result or {}), **ev.data}
                    elif ev.type == "session":
                        session_ref = ev.data.get("session_ref") or session_ref
                    elif ev.type == "error" and ev.text:
                        errors.append(ev.text)
                    elif ev.type == "end":
                        return ev.data.get("reason", "provider_end")
                return "provider_closed"

            up = asyncio.create_task(uplink())
            down = asyncio.create_task(downlink())
            stopper = asyncio.create_task(bridge.stop.wait())
            done, pending = await asyncio.wait({up, down, stopper}, timeout=rt.settings.max_call_seconds,
                                               return_when=asyncio.FIRST_COMPLETED)
            if not done:
                ended_by, reason = "gateway", "max_duration"
            elif stopper in done:
                if bridge.stop_reason == "carrier_ended":
                    ended_by, reason = "carrier", "carrier_ended"
                else:
                    ended_by, reason = "gateway", bridge.stop_reason or "stopped"
            elif down in done:
                ended_by, reason = "provider", down.result() if not down.exception() else "provider_error"
            else:
                ended_by, reason = "carrier", up.result() if not up.exception() else "carrier_error"
            for t in done:
                if t is not stopper and t.exception():
                    errors.append(f"{type(t.exception()).__name__}: {t.exception()}")
            for t in pending:
                t.cancel()
            await session.close()
            if ended_by in ("provider", "gateway"):
                try:
                    await adapters.carrier(conn.adapter).hangup(rt, conn, call)
                except Exception as e:
                    errors.append(f"carrier hangup failed: {e}")
            await stream.close()
        finally:
            self.bridges.pop(call_id, None)
            async with self._lock(call_id), rt.session() as db:
                c = await db.get(Call, call_id, with_for_update=True)
                if c is not None:
                    c.transcript = (c.transcript or []) + bridge.transcript
                    if result is not None:
                        c.result = {**(c.result or {}), **result}
                    if session_ref:
                        c.provider_session_ref = session_ref
                    if errors:
                        c.error = "; ".join(errors)[:2000]
                    c.end_reason = c.end_reason or f"{ended_by}:{reason}"
                    db.add(CallEvent(call_id=call_id, type="bridge_end",
                                     data={"ended_by": ended_by, "reason": reason, "errors": errors[:5]}))
                    await db.commit()
            await self.update_status(call_id, "completed", end_reason=f"{ended_by}:{reason}")
            self._waiter(call_id).set()
            self._locks.pop(call_id, None)

    # ------------------------------------------------------------------ queries & control
    async def get_call(self, call_id: str) -> dict:
        async with self.rt.session() as db:
            c = await db.get(Call, call_id)
            if c is None:
                raise NotFound(f"call '{call_id}' not found")
            names = {}
            if c.provider_id and (p := await db.get(ConversationProvider, c.provider_id)):
                names["provider"] = ref_named(p)
            if c.agent_id and (a := await db.get(Agent, c.agent_id)):
                names["agent"] = ref_named(a)
            b = self.bridges.get(call_id)
            live = (c.transcript or []) + b.transcript if b else None
            return call_view(c, live, names)

    async def list_calls(self, status: str | None = None, number: str | None = None, limit: int = 20) -> list[dict]:
        async with self.rt.session() as db:
            q = select(Call).order_by(Call.created_at.desc()).limit(max(1, min(limit, 200)))
            if status:
                q = q.where(Call.status == status)
            if number:
                n = await resolve.number(db, number)
                q = q.where(Call.phone_number_id == n.id)
            rows = (await db.execute(q)).scalars().all()
            ids = [r.id for r in rows]
        return [await self.get_call(i) for i in ids]

    async def hangup(self, actor: Principal, call_id: str) -> dict:
        c = await self.get_call_row(call_id)
        if c.status in TERMINAL:
            return await self.get_call(call_id)
        async with self.rt.session() as db:
            await audit.record(db, actor, "call.hangup", "call", call_id)
            conn = await db.get(CarrierConnection, c.carrier_connection_id)
            await db.commit()
        if call_id in self.bridges:
            await self.close_stream(call_id, "hangup_requested")
        else:
            try:
                await adapters.carrier(conn.adapter).hangup(self.rt, conn, c)
            except GatewayError as e:
                log.warning("hangup of %s failed: %s", call_id, e.message)
            await self.update_status(call_id, "canceled", end_reason="hangup_requested")
        await self.wait_for_end(call_id, 5)
        return await self.get_call(call_id)
