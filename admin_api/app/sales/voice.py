"""
Voice interfaces used by Mia (types, synthetic STT/TTS, number normalisation).

Vendored on 2026-12-14 from the release candidate's backend/app/voice/{types,synthetic,config}.py (commit
56f864e line) so Mia can ship on production main without the unreleased voice-ordering prototype. Pure
Python, no I/O. When the release candidate merges, consolidate onto backend/app/voice (TODO.md).
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field

"""Plain data types shared by the voice interfaces. No I/O, no provider names."""



class EventType(str, enum.Enum):
    CALL_STARTED = "CALL_STARTED"
    SPEECH = "SPEECH"      # the caller said something (carries audio)
    SILENCE = "SILENCE"    # the caller said nothing for `elapsed_s`
    HANGUP = "HANGUP"      # the caller put the phone down


@dataclass(frozen=True)
class Audio:
    """
    Opaque audio payload. A real adapter carries bytes; the synthetic harness
    carries the scripted transcript that a perfect-or-imperfect recogniser would
    produce, so mis-recognitions can be scripted deterministically.
    """
    data: bytes = b""
    synthetic_text: str | None = None
    synthetic_confidence: float = 0.95
    duration_s: float = 0.0


@dataclass(frozen=True)
class CallEvent:
    type: EventType
    call_id: str
    # Time the caller side spent on this event (speaking, or silent).
    elapsed_s: float = 0.0
    to_number: str | None = None     # CALL_STARTED: the NextGen number that was dialled
    from_number: str | None = None   # CALL_STARTED: caller id, may be withheld (None)
    audio: Audio | None = None


@dataclass(frozen=True)
class Transcript:
    text: str
    confidence: float          # 0..1, as reported by the recogniser
    language: str | None = None


class HandoffReason(str, enum.Enum):
    EXPLICIT_REQUEST = "EXPLICIT_REQUEST"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    REPEATED_FAILURE = "REPEATED_FAILURE"
    ALLERGY_QUESTION = "ALLERGY_QUESTION"
    UNSUPPORTED_ITEM = "UNSUPPORTED_ITEM"   # item needs option choices the prototype cannot take
    LARGE_ORDER = "LARGE_ORDER"
    MINUTE_CAP_REACHED = "MINUTE_CAP_REACHED"
    ORDER_FAILED = "ORDER_FAILED"           # the existing order chain refused / errored


class Outcome(str, enum.Enum):
    ORDER_CREATED = "ORDER_CREATED"
    HANDOFF = "HANDOFF"                      # transferred / callback promised, NO order
    ABANDONED = "ABANDONED"                  # caller hung up before confirming, NO order
    CANCELLED_BY_CALLER = "CANCELLED_BY_CALLER"
    TIMED_OUT = "TIMED_OUT"                  # silence, NO order
    REFUSED_UNKNOWN_NUMBER = "REFUSED_UNKNOWN_NUMBER"
    REFUSED_DISABLED = "REFUSED_DISABLED"
    REFUSED_CAP = "REFUSED_CAP"
    REFUSED_NO_CAP_CONFIGURED = "REFUSED_NO_CAP_CONFIGURED"
    DUPLICATE_CALL = "DUPLICATE_CALL"        # same call id seen before; nothing re-done


class OpKind(str, enum.Enum):
    ADD = "ADD"
    REMOVE = "REMOVE"
    SET_QTY = "SET_QTY"     # set the quantity of an existing line
    CLEAR = "CLEAR"


@dataclass(frozen=True)
class CartOp:
    kind: OpKind
    menu_item_id: str | None = None
    quantity: int = 1


@dataclass(frozen=True)
class MenuEntry:
    """What the dialogue engine may know about an item. Prices are READ-ONLY
    here: the engine uses them only to quote; the cart is priced server-side."""
    menu_item_id: str
    name: str
    price_cents: int
    aliases: tuple[str, ...] = ()
    needs_options: bool = False   # has a REQUIRED option group


@dataclass
class DialogueState:
    phase: str = "COLLECTING"   # COLLECTING | CONFIRM_ITEM | ASK_NAME | CONFIRMING
    consecutive_failures: int = 0
    total_failures: int = 0
    customer_name: str | None = None
    pending_item: tuple[str, int] | None = None   # (menu_item_id, qty) awaiting "did you mean"
    last_item_id: str | None = None
    last_added_ids: list[str] = field(default_factory=list)   # distinct lines added by the last add turn
    # Mirrors of the server cart, set by the orchestrator before each turn so the
    # engine can read back / reason about it. Never used to price anything.
    cart_view: list[dict] = field(default_factory=list)
    cart_total_cents: int = 0


@dataclass(frozen=True)
class TurnResult:
    reply: str
    ops: tuple[CartOp, ...] = ()
    handoff: HandoffReason | None = None
    place_order: bool = False       # caller confirmed the read-back
    cancel_call: bool = False       # caller abandoned the order verbally
    end_call: bool = False
    understood: bool = True
    note: str = ""                  # for metrics/debug only

# ── synthetic providers (was backend/app/voice/synthetic.py) ──
"""
SYNTHETIC adapters for the voice interfaces. There is no real telephony, no real
speech recogniser and no real speech synthesiser here: a "call" is a script of
caller events whose transcripts (including deliberate mis-recognitions and low
confidences) are written by hand. Used by the harness and the tests only.
"""



WORDS_PER_SECOND = 2.5   # ~150 wpm synthetic speech, an Assumption used for durations only


@dataclass(frozen=True)
class Say:
    text: str
    confidence: float = 0.95
    seconds: float = 3.0


@dataclass(frozen=True)
class Silence:
    seconds: float = 8.0


@dataclass(frozen=True)
class Hangup:
    seconds: float = 0.5


class FakeTelephony:
    """Replays a script, then hangs up. Records everything the orchestrator does to the line."""

    def __init__(
        self, call_id: str, to_number: str | None, from_number: str | None, steps: list,
    ) -> None:
        self.call_id = call_id
        self._queue: list[CallEvent] = [
            CallEvent(EventType.CALL_STARTED, call_id, to_number=to_number, from_number=from_number)
        ]
        for st in steps:
            if isinstance(st, Say):
                self._queue.append(CallEvent(
                    EventType.SPEECH, call_id, elapsed_s=st.seconds,
                    audio=Audio(synthetic_text=st.text, synthetic_confidence=st.confidence, duration_s=st.seconds),
                ))
            elif isinstance(st, Silence):
                self._queue.append(CallEvent(EventType.SILENCE, call_id, elapsed_s=st.seconds))
            elif isinstance(st, Hangup):
                self._queue.append(CallEvent(EventType.HANGUP, call_id, elapsed_s=st.seconds))
            else:
                raise TypeError(st)
        self.played: list[str] = []
        self.transferred_to: str | None = None
        self.hung_up = False

    async def next_event(self) -> CallEvent:
        if self._queue:
            return self._queue.pop(0)
        return CallEvent(EventType.HANGUP, self.call_id)

    async def play(self, audio: Audio) -> None:
        self.played.append(audio.synthetic_text or "")

    async def transfer(self, to_number: str) -> None:
        self.transferred_to = to_number

    async def hangup(self) -> None:
        self.hung_up = True


class FakeSTT:
    """A 'recogniser' that returns exactly what the script says it heard."""

    async def transcribe(self, audio: Audio) -> Transcript:
        return Transcript(text=audio.synthetic_text or "", confidence=audio.synthetic_confidence)


class FakeTTS:
    async def synthesize(self, text: str) -> Audio:
        return Audio(synthetic_text=text, duration_s=max(1.0, len(text.split()) / WORDS_PER_SECOND))


@dataclass
class ScriptedCall:
    name: str
    steps: list
    from_number: str | None = "+27821110000"
    # expectations used by the harness/tests
    expect_outcome: str = ""
    expect_handoff: str | None = None
    expect_lines: list[tuple[str, int]] = field(default_factory=list)   # (menu item name, qty)
    note: str = ""

# ── was backend/app/voice/config.py (normalize_number only; the rest depends on unreleased models) ──
def normalize_number(raw: str | None) -> str | None:
    """Best-effort E.164 for South African and already-international numbers."""
    if not raw:
        return None
    s = re.sub(r"[\s\-().]", "", raw.strip())
    if s.startswith("00"):
        s = "+" + s[2:]
    if s.startswith("0") and not s.startswith("00"):
        s = "+27" + s[1:]
    if s.startswith("27") and not s.startswith("+"):
        s = "+" + s
    if not re.fullmatch(r"\+\d{8,15}", s):
        return None
    return s
