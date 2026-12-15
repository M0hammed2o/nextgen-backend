"""
Provider-independent OUTBOUND telephony contract and the MOCK line.

A real adapter (Twilio Programmable Voice / a South African SIP trunk through
a media bridge, see docs/SALES_ASSISTANT_PROVIDERS.md) would implement
`OutboundTelephony`. None exists in this code base on purpose: the only
implementation is MockTelephony, which places no call and talks to no
network. `get_telephony()` refuses anything else.

Reuses the restaurant voice prototype's provider-neutral pieces (Audio,
CallEvent, Transcript, Say/Silence/Hangup steps, FakeSTT/FakeTTS) without
touching the restaurant ordering flow.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from admin_api.app.sales.voice import FakeSTT, FakeTTS, Hangup, Say, Silence
from admin_api.app.sales.voice import Audio, CallEvent, EventType

ANSWER_HUMAN = "HUMAN"
ANSWER_MACHINE = "MACHINE"
NO_ANSWER = "NO_ANSWER"
BUSY = "BUSY"
FAILED = "FAILED"


@dataclass(frozen=True)
class DialResult:
    status: str                  # ANSWERED | NO_ANSWER | BUSY | FAILED
    answered_by: str             # HUMAN | MACHINE | NONE
    ring_seconds: int
    provider_call_id: str | None
    error: str | None = None


@dataclass(frozen=True)
class Barge(Say):
    """The prospect started speaking while Mia was still talking (interruption)."""


@runtime_checkable
class OutboundTelephony(Protocol):
    name: str

    async def dial(self, to_e164: str, call_ref: str) -> DialResult: ...
    async def accept(self, call_ref: str) -> DialResult: ...      # inbound: answer, never dial
    async def next_event(self) -> CallEvent: ...
    async def play(self, audio: Audio) -> None: ...
    async def stop_playback(self) -> None: ...
    async def transfer(self, to_number: str) -> None: ...
    async def hangup(self) -> None: ...


class ProviderOutage(Exception):
    pass


class MockTelephony:
    """Scripted line. `answer` decides the dial result; `steps` are what the
    synthetic prospect does once connected."""
    name = "mock"

    def __init__(self, *, answer: str = ANSWER_HUMAN, steps: list | None = None, ring_seconds: int = 8,
                 outage: bool = False) -> None:
        self.answer = answer
        self.steps = list(steps or [])
        self.ring_seconds = ring_seconds
        self.outage = outage
        self.played: list[str] = []
        self.interrupted: list[int] = []
        self.transferred_to: str | None = None
        self.hung_up = False
        self.dialled: list[str] = []
        self._call_id = ""

    async def accept(self, call_ref: str) -> DialResult:
        """Answer an inbound call. Nothing is dialled, so no outbound call is ever placed."""
        if self.outage:
            raise ProviderOutage("mock provider unavailable")
        self._call_id = f"mock-in-{uuid.uuid4().hex[:12]}"
        return DialResult("ANSWERED", "HUMAN", 0, self._call_id)

    async def dial(self, to_e164: str, call_ref: str) -> DialResult:
        self.dialled.append(to_e164)
        if self.outage:
            raise ProviderOutage("mock provider unavailable")
        self._call_id = f"mock-{uuid.uuid4().hex[:12]}"
        if self.answer == ANSWER_HUMAN:
            return DialResult("ANSWERED", "HUMAN", min(self.ring_seconds, 20), self._call_id)
        if self.answer == ANSWER_MACHINE:
            return DialResult("ANSWERED", "MACHINE", 25, self._call_id)
        if self.answer == BUSY:
            return DialResult("BUSY", "NONE", 2, self._call_id)
        if self.answer == FAILED:
            return DialResult("FAILED", "NONE", 0, self._call_id, error="mock carrier rejected the call")
        return DialResult("NO_ANSWER", "NONE", 30, self._call_id)

    async def next_event(self) -> CallEvent:
        if not self.steps:
            return CallEvent(EventType.HANGUP, self._call_id)
        st = self.steps.pop(0)
        if isinstance(st, Say):
            if isinstance(st, Barge):
                self.interrupted.append(len(self.played) - 1)
            return CallEvent(EventType.SPEECH, self._call_id, elapsed_s=st.seconds,
                             audio=Audio(synthetic_text=st.text, synthetic_confidence=st.confidence, duration_s=st.seconds))
        if isinstance(st, Silence):
            return CallEvent(EventType.SILENCE, self._call_id, elapsed_s=st.seconds)
        if isinstance(st, Hangup):
            return CallEvent(EventType.HANGUP, self._call_id, elapsed_s=st.seconds)
        raise TypeError(st)

    def upcoming_is_barge(self) -> bool:
        return bool(self.steps) and isinstance(self.steps[0], Barge)

    async def play(self, audio: Audio) -> None:
        self.played.append(audio.synthetic_text or "")

    async def stop_playback(self) -> None:
        return None

    async def transfer(self, to_number: str) -> None:
        self.transferred_to = to_number

    async def hangup(self) -> None:
        self.hung_up = True


def get_speech():
    """(stt, tts) for SIMULATION. Real providers are not wired in."""
    return FakeSTT(), FakeTTS()


__all__ = ["Barge", "Say", "Silence", "Hangup", "MockTelephony", "OutboundTelephony", "DialResult", "ProviderOutage",
           "get_speech", "ANSWER_HUMAN", "ANSWER_MACHINE", "NO_ANSWER", "BUSY", "FAILED"]
