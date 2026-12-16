"""
The call loop: dial -> (voicemail | conversation) -> hang up, independent of
the database. Calendar work goes through a `Booker` port so the same loop
runs against the real-DB booker in production code and a fake in unit tests.

Every utterance Mia says passes ReplyGuard first; a violating reply is
replaced by a safe fallback, recorded, and the call is flagged for review.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Protocol

from admin_api.app.sales.costs import CallUsage
from admin_api.app.sales.dialogue import Action, MiaEngine, ReplyGuard, TurnResult
from admin_api.app.sales.telephony import MockTelephony, ProviderOutage
from admin_api.app.sales.voice import EventType, Transcript

MAX_SILENCES = 2
AMD_DETECTION_SECONDS = 15
# Rough token accounting for a future model-backed engine, so cost estimates
# include an LLM even though the rule-based engine makes no model calls.
LLM_PROMPT_TOKENS_PER_TURN = 900
LLM_OUTPUT_TOKENS_PER_TURN = 60


class Booker(Protocol):
    async def check(self, slot: datetime) -> tuple[bool, str | None, list[datetime]]: ...
    async def book(self, slot: datetime, contact_method: str) -> str: ...   # CONFIRMED | PENDING | SLOT_TAKEN


@dataclass
class ConversationResult:
    dial_status: str
    answered_by: str
    outcome: str
    transcript: list[dict] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    guard_violations: list[str] = field(default_factory=list)
    usage: CallUsage = field(default_factory=CallUsage)
    provider_call_id: str | None = None
    error: str | None = None
    ai_disclosed: bool = False
    booking_slot: datetime | None = None
    booking_status: str | None = None
    duration_seconds: int = 0


async def run_call(
    *,
    engine: MiaEngine,
    line: MockTelephony,
    stt,
    tts,
    booker: Booker,
    to_e164: str,
    call_ref: str,
    max_call_seconds: int,
    leave_voicemail: bool,
    handover_number: str | None,
    is_mobile: bool,
    recorded: bool,
    clock: Callable[[], datetime],
    inbound: bool = False,
) -> ConversationResult:
    t0 = clock()
    try:
        dial = await (line.accept(call_ref) if inbound else line.dial(to_e164, call_ref))
    except ProviderOutage as e:
        return ConversationResult("FAILED", "NONE", "PROVIDER_ERROR", error=str(e))

    if dial.status != "ANSWERED":
        outcome = {"NO_ANSWER": "NO_ANSWER", "BUSY": "BUSY"}.get(dial.status, "PROVIDER_ERROR")
        return ConversationResult(dial.status, "NONE", outcome, provider_call_id=dial.provider_call_id, error=dial.error,
                                  usage=CallUsage(ring_seconds=dial.ring_seconds, is_mobile=is_mobile))

    res = ConversationResult("ANSWERED", dial.answered_by, "", provider_call_id=dial.provider_call_id)
    elapsed = 0.0
    tts_chars = 0
    prospect_speech = 0.0
    turns = 0
    booking_confirmed = False

    async def say(text: str, *, opening: bool = False) -> None:
        nonlocal elapsed, tts_chars
        if not text:
            return
        violations = ReplyGuard.check(text, is_opening=opening, booking_confirmed=booking_confirmed, product=engine.s.product)
        if violations:
            res.guard_violations += violations
            text = ReplyGuard.SAFE_FALLBACK if not opening else text
        audio = await tts.synthesize(text)
        await line.play(audio)
        interrupted = line.upcoming_is_barge()
        if interrupted:
            await line.stop_playback()
        res.transcript.append({"speaker": "MIA", "text": text, "t": round(elapsed, 1),
                               **({"interrupted": True} if interrupted else {})})
        elapsed += audio.duration_s * (0.4 if interrupted else 1.0)
        tts_chars += len(text)

    if dial.answered_by == "MACHINE":
        # Answering-machine detection listens to the greeting before deciding; that time is
        # connected and billed (Assumption: ~15 s; a machine-answered call bills >= 1 minute).
        elapsed += AMD_DETECTION_SECONDS
        if leave_voicemail:
            await say(engine.voicemail_message(), opening=True)
            res.ai_disclosed = True
        await line.hangup()
        res.outcome = "VOICEMAIL"
    else:
        await say(engine.opening(), opening=True)
        res.ai_disclosed = True
        silences = 0
        while True:
            if elapsed >= max_call_seconds:
                await say(engine.time_limit_wrap_up().reply)
                res.outcome = engine.s.outcome or "INTERESTED"
                break
            ev = await line.next_event()
            if ev.type == EventType.HANGUP:
                res.outcome = engine.s.outcome or "DISCONNECTED"
                res.transcript.append({"speaker": "SYSTEM", "text": "Prospect hung up.", "t": round(elapsed, 1)})
                break
            elapsed += ev.elapsed_s
            if ev.type == EventType.SILENCE:
                silences += 1
                res.transcript.append({"speaker": "SYSTEM", "text": f"Silence ({ev.elapsed_s:.0f}s).", "t": round(elapsed, 1)})
                if silences > MAX_SILENCES:
                    await say("I can't hear anything on the line, so I'll try another time. Goodbye.")
                    res.outcome = engine.s.outcome or "UNCLEAR"
                    break
                await say("Hello, are you still there?")
                continue
            silences = 0
            tr: Transcript = await stt.transcribe(ev.audio)
            prospect_speech += ev.elapsed_s
            res.transcript.append({"speaker": "PROSPECT", "text": tr.text, "confidence": round(tr.confidence, 2),
                                   "t": round(elapsed, 1)})
            turns += 1
            result: TurnResult = engine.handle(tr)
            result = await _resolve_actions(engine, result, booker, res)
            booking_confirmed = engine.s.booking_status == "CONFIRMED"
            await say(result.reply)
            if result.end_call or engine.s.ended:
                if any(a.kind == "HANDOVER" for a in res.actions) and handover_number:
                    await line.transfer(handover_number)
                res.outcome = engine.s.outcome or "UNCLEAR"
                break
        await line.hangup()

    res.duration_seconds = int(round(elapsed)) + dial.ring_seconds
    res.usage = CallUsage(
        ring_seconds=dial.ring_seconds, connected_seconds=int(round(elapsed)), prospect_speech_seconds=prospect_speech,
        tts_chars=tts_chars, llm_input_tokens=turns * LLM_PROMPT_TOKENS_PER_TURN,
        llm_output_tokens=turns * LLM_OUTPUT_TOKENS_PER_TURN, is_mobile=is_mobile, answered=True, recorded=recorded,
    )
    _ = t0 + timedelta(seconds=res.duration_seconds)
    return res


async def _resolve_actions(engine: MiaEngine, result: TurnResult, booker: Booker, res: ConversationResult) -> TurnResult:
    """Execute calendar actions in-call (they change what Mia says next);
    queue the rest for the CRM update after the call."""
    for _ in range(4):   # CHECK_SLOT -> reply, or BOOK -> reply; never loops further
        follow: TurnResult | None = None
        for a in result.actions:
            if a.kind == "CHECK_SLOT":
                slot = datetime.fromisoformat(a.data["start"])
                ok, reason, alts = await booker.check(slot)
                follow = engine.on_slot_checked(slot, ok, alts, reason)
            elif a.kind == "BOOK":
                slot = datetime.fromisoformat(a.data["start"])
                status = await booker.book(slot, a.data["contact_method"])
                if status == "SLOT_TAKEN":
                    # Free at check time, gone at booking time: offer what is free now, book nothing.
                    ok, reason, alts = await booker.check(slot)
                    follow = engine.on_slot_checked(slot, False, alts, reason or "CONFLICT")
                else:
                    res.booking_slot, res.booking_status = slot, status
                    follow = engine.on_booking_result(status, slot)
            else:
                res.actions.append(a)
        if follow is None:
            return result
        result = TurnResult(follow.reply, follow.actions, follow.end_call, follow.understood, follow.intent)
    return result
