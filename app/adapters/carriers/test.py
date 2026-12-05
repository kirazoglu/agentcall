"""In-process test carrier. Simulates call progress and a caller audio leg, so the whole
orchestration (validation -> carrier -> bridge -> provider -> result) runs without a real carrier.
Capabilities are configurable per connection to exercise compatibility rules."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ..base import (INBOUND, OUTBOUND, WS_PCMU_8K, Capabilities, CarrierAdapter, CarrierEvent, CarrierStream,
                    PlaceCallResult, config_list)

if TYPE_CHECKING:
    from ...models import Call, CarrierConnection, PhoneNumber
    from ...runtime import Runtime

SILENCE = {"pcmu": b"\xff", "pcm16": b"\x00\x00"}


class SimulatedCarrierStream(CarrierStream):
    def __init__(self, media_format: str, frames: int, frame_bytes: int = 160, linger_s: float = 2.0):
        self.media_format = media_format
        codec = media_format.split(":")[-1].split("@")[0]
        self._frame = SILENCE.get(codec, b"\x00") * frame_bytes
        self._frames = frames
        self._sent = 0
        self._linger_s = linger_s
        self._closed = asyncio.Event()
        self.received_audio_frames = 0
        self.clears = 0

    async def receive(self) -> CarrierEvent | None:
        if self._closed.is_set():
            return None
        if self._sent < self._frames:
            self._sent += 1
            await asyncio.sleep(0.001)
            return CarrierEvent("audio", self._frame)
        # caller stays on the line until the agent hangs up or linger expires
        try:
            await asyncio.wait_for(self._closed.wait(), timeout=self._linger_s)
            return None
        except asyncio.TimeoutError:
            return CarrierEvent("stop", data={"reason": "caller_hangup"})

    async def send_audio(self, audio: bytes) -> None:
        self.received_audio_frames += 1

    async def clear(self) -> None:
        self.clears += 1

    async def close(self) -> None:
        self._closed.set()


class TestCarrier(CarrierAdapter):
    kind = "test"
    title = "Test carrier (simulated)"
    description = "Simulated carrier for tests and demos. No real calls are placed."
    is_test_adapter = True
    config_fields = {
        "directions": "list: inbound/outbound (default both)",
        "media": f"list of media formats (default [{WS_PCMU_8K}])",
        "outcome": "answer | busy | no_answer | failed (default answer)",
        "caller_frames": "number of simulated 20ms caller audio frames (default 25)",
    }

    def capabilities(self, conn: "CarrierConnection") -> Capabilities:
        cfg = conn.config or {}
        return Capabilities(directions=set(config_list(cfg, "directions", [INBOUND, OUTBOUND])),
                            media=config_list(cfg, "media", [WS_PCMU_8K]))

    async def place_call(self, rt: "Runtime", conn: "CarrierConnection", call: "Call",
                         number: "PhoneNumber") -> PlaceCallResult:
        ref = f"SIM-{call.id}"
        rt.spawn(self._simulate(rt, conn.config or {}, call.id), name=f"sim-{call.id}")
        return PlaceCallResult(carrier_call_ref=ref, status="dialing")

    async def _simulate(self, rt: "Runtime", cfg: dict, call_id: str) -> None:
        await asyncio.sleep(0.01)
        await rt.calls.update_status(call_id, "ringing")
        outcome = cfg.get("outcome", "answer")
        if outcome != "answer":
            await rt.calls.update_status(call_id, outcome, end_reason=outcome)
            return
        await self.run_media(rt, cfg, call_id)

    async def run_media(self, rt: "Runtime", cfg: dict, call_id: str) -> None:
        media = config_list(cfg, "media", [WS_PCMU_8K])
        call = await rt.calls.get_call_row(call_id)
        fmt = (call.meta or {}).get("media_format") or media[0]
        stream = SimulatedCarrierStream(fmt, int(cfg.get("caller_frames", 25)))
        await rt.calls.update_status(call_id, "in_progress")
        await rt.calls.run_bridge(call_id, stream)
        if stream.received_audio_frames:
            await rt.calls.add_event(call_id, "test_carrier.audio_out", {"frames": stream.received_audio_frames})

    async def hangup(self, rt: "Runtime", conn: "CarrierConnection", call: "Call") -> None:
        await rt.calls.close_stream(call.id)

    async def attach_number(self, rt, conn, e164, configure_webhooks=False) -> dict:
        return {"carrier_ref": f"SIMNUM-{e164}", "capabilities": ["voice"],
                "info": {"verified": True, "simulated": True}}
