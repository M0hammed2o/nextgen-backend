"""
Mia's conversation engine: deterministic, slot-driven, knowledge-base-bound.

The engine is pure: no I/O, no database, no model calls. It turns one
prospect utterance plus the conversation state into Mia's reply and a list of
actions the orchestrator executes (suppress the number, check the calendar,
create the booking, record a callback, hand over to a person).

Why rule-based first: every product claim is composed from
knowledge_base.PRODUCTS, so Mia cannot invent a feature or a price by
construction, and every scenario is reproducible in tests. A model-backed
engine can be added behind the same `handle()` contract later; ReplyGuard
(below) is applied to every reply whichever engine produced it.

Order of precedence per turn (most protective first): unintelligible ->
opt-out -> wrong number -> person requested -> "are you a robot?" ->
price question -> not interested -> busy / call later -> phase logic.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from admin_api.app.sales import knowledge_base as kb
from admin_api.app.sales.voice import Transcript

SAST = ZoneInfo("Africa/Johannesburg")
LOW_CONFIDENCE = 0.55
MAX_UNCLEAR = 3
DEMO_MINUTES = 30
DEMO_HOURS = (9, 17)   # weekday demo slots offered by NextGen reps
STOP_NOTICE = "If you'd like us to stop contacting you, just say so, or email info at nextgenintelligence dot co dot za."

# ── Phrase patterns ──────────────────────────────────────────────────────────

def _rx(*parts: str) -> re.Pattern:
    return re.compile("|".join(parts), re.IGNORECASE)


_CALLV = r"(call|phone|ring|contact|bother|bug)(ing)?"
OPT_OUT = _rx(rf"\bstop (it|this|that|now|{_CALLV})", r"^\W*stop\W*$", rf"\bdon'?t (you )?(ever )?{_CALLV}", rf"\bdo not (ever )?{_CALLV}",
              r"\bremove (me|us|my|our|this)", r"\btake (me|us|my number|our number|this number|it) off", r"\bunsubscribe",
              rf"\bnever( ever)? {_CALLV}", rf"\bnot (to |be )?{_CALLV}( by)?", r"\bopt(ed)? ?out",
              r"\bno more calls", r"\bput (me|us) on (your|the) do not", r"\b(delete|lose|scrap|forget|erase|bin) (my|our|this|the) (number|details)",
              r"\bleave (me|us) alone", r"\breport (you|this|your)", r"\binformation regulator", r"\bpopia", r"\bvoetsek",
              r"\bhow did you get (my|our|this) (number|details)", r"\blast time you (call|phone|ring)", r"\bdon'?t want (these|your|any) calls",
              r"\bnot interested in being (called|contacted|phoned)", r"\brather not (have you|be) (call|phon|ring|contact)")
WRONG_NUMBER = _rx(r"\bwrong number", r"\byou have the wrong", r"\bnever heard of", r"\bno (such|business|company) (here|by that name)",
                   r"\bthis is (a )?(private|personal|residential) (number|line|house)", r"\bthere'?s no .* here")
HUMAN = _rx(r"\b(speak|talk) (to|with) (a |an |some)?(real |actual )?(person|human|someone|somebody|man|woman|people|salesperson|consultant|agent)",
            r"\breal person", r"\bactual person", r"\bhuman being", r"\bput me through to (a|someone)", r"\b(get|give) me (a|someone) (real|human)")
ROBOT_Q = _rx(r"\bare you (a |an )?(robot|bot|machine|computer|ai|real|human|person|recording)", r"\bis this (a )?(robot|bot|recording|machine|ai)",
              r"\bam i (talking|speaking) to (a |an )?(robot|machine|computer|person|human|ai)")
PRICE = _rx(r"\bhow much", r"\bprice", r"\bpricing", r"\b(what|how much)('s| is| does| will)? (it|this|that)? ?(going to )?cost", r"\bcost (me|us)\b",
            r"\bexpensive", r"\bafford", r"\bfees?\b", r"\brand\b", r"\bsubscription", r"\bper month", r"\bmonthly", r"\bthe damage\b", r"\bballpark")
NOT_INTERESTED = _rx(r"\bnot interested", r"\bno,? thank(s| you)", r"\bwe'?re (fine|okay|ok|good|sorted)", r"\bdon'?t need", r"\bnot for us",
                     r"\bno need", r"\bnot looking", r"\bwe don'?t want", r"\bi don'?t want", r"\bnot right now,? thanks",
                     r"\bchanged my mind", r"\bnever ?mind", r"\bnot keen", r"\bforget it", r"\bno thanks\b")
BUSY = _rx(r"\bbusy", r"\bbad time", r"\bnot a good time", r"\bcall (me |us )?(back|later|another)", r"\bin a meeting", r"\bdriving",
           r"\bnot now", r"\btry (again )?later", r"\bcan you call", r"\bphone (me |us )?(back|later)")
YES = _rx(r"\b(yes|yeah|yep|yup|sure|ok|okay|go ahead|go on|fine|ja|definitely|please|sounds good|that works|of course|absolutely|speaking|certainly|alright|why not|happy to)\b")
NO = _rx(r"^\s*(no|nope|nah)\b", r"\bnot really\b", r"\bdon'?t think so\b", r"\bno,? not\b", r"\brather not\b")
GATEKEEPER = _rx(r"\breception", r"\bfront desk", r"\bi just work here", r"\bnot the (owner|manager|boss)", r"\b(he|she|they)'?s not (in|here|available)",
                 r"\b(he|she|they) (is|are) not (in|here|available)", r"\bout of (the )?office", r"\b(owner|manager|boss) (isn'?t|is not|are not|aren'?t) (in|here|available)",
                 r"\bi'?m (the |a |just )?(cashier|waiter|waitress|staff|assistant|secretary|admin)", r"\bnot available", r"\bon leave")
TRANSFER = _rx(r"\bhold on", r"\bi'?ll (get|call|fetch|put you through)", r"\blet me (get|call|fetch)", r"\bone (moment|minute|sec)", r"\bputting you through",
               r"\btransfer(ring)? you", r"\bhang on", r"\bjust a (moment|minute|sec)")
NO_SALES = _rx(r"\bdon'?t (take|accept) (sales|cold) calls", r"\bno sales calls", r"\bnot allowed to (put|transfer)", r"\bsend an email to",
               r"\bwe don'?t do (that|sales)")
OWNER_ROLE = _rx(r"\b(owner|manager|director|ceo|boss|founder|partner|proprietor|in charge|it manager|operations manager|i run|i own|i manage|i look after|it'?s my business|that'?s me|speaking)\b")
EMAIL_INSTEAD = _rx(r"\bsend (me |us )?(an |some )?(email|info|information|details|brochure)", r"\bemail (me|us)")
HAVE_SYSTEM = _rx(r"\balready (have|use|got)", r"\bwe use\b", r"\bhappy with (our|what|the)", r"\bwe'?ve got (a|our)", r"\bcontract with")
NO_TIME = _rx(r"\bno time", r"\btoo busy for", r"\bdon'?t (think i )?have time", r"\bhaven'?t got time")
SARCASM = _rx(r"\byeah,? right\b", r"\bas if\b", r"\bgot all day\b", r"\bin your dreams\b", r"\bdream on\b")
CLARIFY = _rx(r"\b(repeat|say) (that|it)( again)?", r"\bcome again\b", r"\bwhat do you mean\b", r"\bpardon\b", r"^\W*sorry\W*\??\W*$",
              r"\bwho (are you|is this|is calling)\b", r"\bwhat company\b", r"\bwho do you work for\b", r"\bwhere are you calling from\b")
SENSITIVE_Q = _rx(r"\b(id|identity) number\b", r"\bbank(ing)? (details|account)\b", r"\bcard (number|details)\b", r"\bpassword\b", r"\bpin\b")
_CLAUSE_SPLIT = re.compile(r"\b(?:actually|i mean|but|no wait|on second thought)\b", re.IGNORECASE)
QUESTION = _rx(r"\?", r"^\s*(can|does|do|is|are|will|would|could|what|how|which|where)\b", r"\bwhat about\b", r"\bis there\b", r"\bcan it\b", r"\bdoes it\b")
EMAIL_M = _rx(r"\bemail\b", r"\be-mail\b", r"\bmail\b", r"\boutlook\b")
WHATSAPP_M = _rx(r"\bwhatsapp\b", r"\bwhats app\b", r"\bwhatapp\b")
PHONE_M = _rx(r"\bphone\b", r"\bcall\b", r"\bsms\b", r"\btext\b")
FIRST_ALT = _rx(r"\bfirst\b", r"\bearlier\b", r"\b1st\b", r"\boption one\b", r"\bthe one\b")
SECOND_ALT = _rx(r"\bsecond\b", r"\blater one\b", r"\bother one\b", r"\b2nd\b", r"\boption two\b", r"\bthe later\b")

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
             "eleven": 11, "twelve": 12}


# ── Time parsing (SA phrasing, relative to the call's local time) ────────────

def parse_when(text: str, now: datetime) -> tuple[date | None, time | None]:
    t = re.sub(r"\bgood (morning|afternoon|evening|day)\b", " ", text.lower())
    local = now.astimezone(SAST)
    today = local.date()
    d: date | None = None
    if "day after tomorrow" in t:
        d = today + timedelta(days=2)
    elif "tomorrow" in t:
        d = today + timedelta(days=1)
    elif re.search(r"\btoday\b|\bthis (morning|afternoon)\b|\blater today\b", t):
        d = today
    else:
        for i, name in enumerate(WEEKDAYS):
            if re.search(rf"\b{name}\b", t):
                ahead = (i - today.weekday()) % 7 or 7
                if re.search(rf"\bnext week {name}\b|\b{name} next week\b|\bnext {name}\b", t) and ahead < 7:
                    ahead += 7
                d = today + timedelta(days=ahead)
                break
        if d is None:
            m = re.search(r"\b(\d{1,2})(st|nd|rd|th)?( of)? (" + "|".join(MONTHS) + r")\b", t)
            if m:
                month = MONTHS.index(m.group(4)) + 1
                year = today.year + (1 if month < today.month else 0)
                try:
                    d = date(year, month, int(m.group(1)))
                except ValueError:
                    d = None
        if d is None:
            m2 = re.search(r"\bthe (\d{1,2})(st|nd|rd|th)\b", t)
            if m2:
                day_n = int(m2.group(1))
                y, mo = today.year, today.month
                if day_n <= today.day:
                    y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
                try:
                    d = date(y, mo, day_n)
                except ValueError:
                    d = None
        if d is None and "next week" in t:
            d = today + timedelta(days=(7 - today.weekday()))

    tm: time | None = None
    if re.search(r"\b(noon|midday|twelve o'?clock)\b", t):
        tm = time(12, 0)
    else:
        m = re.search(r"\bhalf past (\d{1,2}|" + "|".join(NUM_WORDS) + r")\b", t)
        q = re.search(r"\bquarter (past|to) (\d{1,2}|" + "|".join(NUM_WORDS) + r")\b", t)
        n = None
        for cand in re.finditer(r"\b(\d{1,2})(?:[:h.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.|o'?clock)?\b", t):
            pre = t[max(0, cand.start() - 7):cand.start()]
            if cand.group(2) or cand.group(3) or re.search(r"\b(at|after|from|around|by)\s+$", pre):
                n = cand
                break
        half = re.search(r"\bhalf (\d{1,2}|" + "|".join(NUM_WORDS) + r")\b", t)
        w = re.search(r"\b(?:at )(" + "|".join(NUM_WORDS) + r")\b\s*(am|pm|o'?clock)?", t)
        hour = minute = None
        mer = None
        if m:
            raw = m.group(1)
            hour, minute = (int(raw) if raw.isdigit() else NUM_WORDS[raw]), 30
        elif q:
            raw = q.group(2)
            base = int(raw) if raw.isdigit() else NUM_WORDS[raw]
            hour, minute = (base, 15) if q.group(1) == "past" else (base - 1, 45)
        elif half and not m:
            raw = half.group(1)
            hour, minute = (int(raw) if raw.isdigit() else NUM_WORDS[raw]), 30   # SA "half two" = 14:30
        elif n:
            hour, minute, mer = int(n.group(1)), int(n.group(2) or 0), n.group(3)
        elif w:
            hour, minute, mer = NUM_WORDS[w.group(1)], 0, w.group(2)
        if hour is not None and 0 <= hour <= 23 and 0 <= (minute or 0) <= 59:
            if mer and mer.startswith("p") and hour < 12:
                hour += 12
            elif mer and mer.startswith("a") and hour == 12:
                hour = 0
            elif not mer or mer.startswith("o"):
                if 1 <= hour <= 6:   # "at 2" in business talk means 14:00
                    hour += 12
            tm = time(hour, minute or 0)
        elif re.search(r"\bfirst thing\b", t):
            tm = time(9, 0)
        elif re.search(r"\bafter lunch\b|\bafternoon\b", t):
            tm = time(14, 0)
        elif re.search(r"\bmorning\b", t):
            tm = time(10, 0)
    return d, tm


def to_slot(d: date, tm: time) -> datetime:
    return datetime.combine(d, tm, tzinfo=SAST)


def speak_slot(dt: datetime) -> str:
    local = dt.astimezone(SAST)
    hour = local.strftime("%I").lstrip("0")
    mins = "" if local.minute == 0 else f":{local.minute:02d}"
    ampm = "am" if local.hour < 12 else "pm"
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B')} at {hour}{mins} {ampm}"


def affirm(low: str) -> bool | None:
    """True = yes, False = no, None = unclear. Judged on the last clause, so
    "ok fine, actually no" is a no and "no, I mean yes" is a yes."""
    clause = _CLAUSE_SPLIT.split(low)[-1].strip(" ,.!?") or low
    if SARCASM.search(low) or NO_TIME.search(clause) or NOT_INTERESTED.search(clause):
        return False
    if NO.search(clause) or re.search(r"\bno\b", clause) and not re.search(r"\bno (problem|worries)\b", clause):
        return False
    if YES.search(clause):
        return True
    return None


# ── State, actions, results ──────────────────────────────────────────────────

@dataclass
class Action:
    kind: str                     # SUPPRESS | CHECK_SLOT | BOOK | CALLBACK | HANDOVER | NOTE
    data: dict = field(default_factory=dict)


@dataclass
class MiaState:
    phase: str = "AVAILABILITY"
    product: str | None = None
    business_description: str | None = None
    current_software: str | None = None
    problems: list[str] = field(default_factory=list)
    questions_answered: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    unclear_count: int = 0
    discovery_attempts: int = 0
    objections: int = 0
    demo_declined_once: bool = False
    gatekeeper_seen: bool = False
    speaking_to_decision_maker: bool = False
    proposed_slot: datetime | None = None
    alternatives: list[datetime] = field(default_factory=list)
    pending_day: date | None = None
    pending_time: time | None = None
    contact_method: str | None = None
    callback_at: datetime | None = None
    human_callback: bool = False
    booking_status: str | None = None   # CONFIRMED | PENDING
    interest: str = "UNKNOWN"
    outcome: str | None = None
    turns: int = 0
    ended: bool = False


@dataclass
class TurnResult:
    reply: str
    actions: list[Action] = field(default_factory=list)
    end_call: bool = False
    understood: bool = True
    intent: str = ""


@dataclass(frozen=True)
class LeadContext:
    business_name: str
    contact_first_name: str | None
    products_of_interest: tuple[str, ...]
    industry: str | None
    consent_basis: str | None          # EXPRESS_CONSENT | EXISTING_CUSTOMER
    recording: bool
    handover_available: bool
    demo_hours: str = "weekdays between 9 and 5"   # how the rep's hours are spoken (calendar.describe_hours)
    # Inbound: the caller rang us. Caller ID can be spoofed, so nothing about a prior lead is ever read back.
    inbound: bool = False


# ── Reply guard ──────────────────────────────────────────────────────────────

PRICE_FIGURE = kb.PRICE_FIGURE   # defined next to the knowledge base, which owns the per-product price rule
BOOKED_CLAIM = re.compile(r"\b(you'?re|you are|i'?ve|it'?s|that'?s|is) (now )?(booked|confirmed|scheduled|locked in)\b", re.IGNORECASE)
BOOKED_NEGATION = re.compile(r"\b(not|isn'?t|is not|not yet) (yet )?(booked|confirmed)\b", re.IGNORECASE)
HUMAN_CLAIM = re.compile(r"\bi'?m (a |an )?(real )?(human|person|man|woman)\b|\bi am (a |an )?(real )?(human|person)\b|\bnot an? (ai|robot|bot)\b", re.IGNORECASE)
SENSITIVE = re.compile(r"\b(id number|identity number|bank (account|details)|card number|cvv|password|pin number|banking details|account number)\b", re.IGNORECASE)


class ReplyGuard:
    """Checks every outgoing utterance, whatever produced it."""

    @staticmethod
    def check(reply: str, *, is_opening: bool, booking_confirmed: bool, product: str | None = None) -> list[str]:
        """`product` is the product this call is about: a price is only allowed if it was approved for THAT product, and a
        capability claim is checked against that product's knowledge-base entries."""
        v: list[str] = []
        if is_opening and "ai assistant" not in reply.lower():
            v.append("MISSING_AI_DISCLOSURE")
        if kb.price_violation(reply, product):
            v.append("UNAPPROVED_PRICE")
        v += kb.claim_violations(reply, product)
        if BOOKED_CLAIM.search(reply) and not BOOKED_NEGATION.search(reply) and not booking_confirmed:
            v.append("FALSE_BOOKING_CLAIM")
        if HUMAN_CLAIM.search(reply):
            v.append("HUMAN_IMPERSONATION")
        if SENSITIVE.search(reply):
            v.append("SENSITIVE_DATA_REQUEST")
        return v

    SAFE_FALLBACK = ("Sorry, let me not give you incorrect information. A NextGen consultant will follow up "
                     "with the details. Is there anything else I can note for them?")


# ── Engine ───────────────────────────────────────────────────────────────────

class MiaEngine:
    name = "rule-based-v1"

    def __init__(self, ctx: LeadContext, now_fn):
        self.ctx = ctx
        self.now = now_fn
        self.s = MiaState()
        if len(ctx.products_of_interest) == 1:
            self.s.product = ctx.products_of_interest[0]

    # -- fixed utterances --
    def _greeting(self) -> str:
        h = self.now().astimezone(SAST).hour
        return "Good morning" if h < 12 else "Good afternoon" if h < 17 else "Good evening"

    def opening(self) -> str:
        if self.ctx.inbound:
            rec = " This call is recorded for quality and training." if self.ctx.recording else ""
            self.s.phase = "DISCOVERY_BUSINESS"
            return (f"{self._greeting()}, thank you for calling NextGen Intelligence. I'm Mia, an AI assistant.{rec} "
                    "You can ask for a person at any time. What does your business do?")
        who = f", am I speaking with {self.ctx.contact_first_name}?" if self.ctx.contact_first_name else "."
        why = ("you're an existing NextGen customer" if self.ctx.consent_basis == "EXISTING_CUSTOMER"
               else f"{self.ctx.business_name} asked to hear about our software")
        rec = " This call is recorded for quality and training." if self.ctx.recording else ""
        # POPIA s69(4): identify the sender and give contact details for stopping marketing.
        return (f"{self._greeting()}{who} I'm Mia, an AI assistant for NextGen Intelligence in Durban, calling because {why}.{rec} "
                f"{STOP_NOTICE} Do you have two minutes?")

    def reintroduce(self) -> str:
        rec = " The call is recorded for quality and training." if self.ctx.recording else ""
        return (f"Hello, thank you for taking the call. I'm Mia, an AI assistant calling for NextGen Intelligence, "
                f"a Durban software company.{rec} {STOP_NOTICE} Is now a good time for a quick two minutes?")

    def voicemail_message(self) -> str:
        return ("Hello, this is Mia, an AI assistant from NextGen Intelligence in Durban, following up on your request to hear "
                "about our business software. No need to call back; a consultant can arrange a demo when it suits you. "
                f"{STOP_NOTICE} Goodbye.")

    def time_limit_wrap_up(self) -> TurnResult:
        self.s.outcome = self.s.outcome or ("INTERESTED" if self.s.interest in ("MEDIUM", "HIGH") else "CALLBACK_REQUESTED")
        return self._end("I'm conscious of your time, so I'll leave it there. A NextGen consultant will follow up. Thank you, goodbye.",
                         "TIME_LIMIT")

    # -- helpers --
    def _end(self, reply: str, intent: str, actions: list[Action] | None = None) -> TurnResult:
        self.s.ended = True
        return TurnResult(reply, actions or [], end_call=True, intent=intent)

    def _product(self) -> kb.Product | None:
        return kb.PRODUCTS.get(self.s.product) if self.s.product else None

    def _reprompt(self) -> str:
        return {
            "AVAILABILITY": "Is now an okay time for a quick two minutes?",
            "ROLE_CHECK": "Am I speaking with the owner or a manager?",
            "DISCOVERY_BUSINESS": "Could you tell me a little about the business?",
            "DISCOVERY_SOFTWARE": "What are you using at the moment?",
            "PROBLEMS": "What would you most like to improve?",
            "DEMO_ASK": f"Would a short {DEMO_MINUTES}-minute online demonstration be useful?",
            "DEMO_TIME": "Which weekday and time would suit you for the demo?",
            "CONTACT_METHOD": "Should we send the meeting details by email or WhatsApp?",
            "CALLBACK_TIME": "When would be a better time to call?",
            "WRAP": "Is there anything else I can note for the consultant?",
        }.get(self.s.phase, "Sorry, could you say that again?")

    def _answer_question(self, text: str) -> str | None:
        hit = kb.find_capability(self.s.product, text)
        if hit is None:
            return None
        product, cap = hit
        self.s.questions_answered.append(f"{product.key}.{cap.key}")
        prefix = "" if product.key == self.s.product or self.s.product is None else f"On our {product.name}, "
        ans = kb.describe_capability(cap)
        return prefix + (ans[0].lower() + ans[1:] if prefix else ans)

    def _alternatives_prompt(self) -> str:
        alts = self.s.alternatives
        if not alts:
            return "I don't have an open slot near that time. Is there another weekday that suits you?"
        if len(alts) == 1:
            return f"That time isn't available. I can offer {speak_slot(alts[0])}. Would that work?"
        return f"That time isn't available. I can offer {speak_slot(alts[0])}, or {speak_slot(alts[1])}. Which suits you better?"

    # -- calendar callbacks from the orchestrator --
    def on_slot_checked(self, slot: datetime, available: bool, alternatives: list[datetime], reason: str | None = None) -> TurnResult:
        if available:
            self.s.proposed_slot = slot
            self.s.alternatives = []
            self.s.phase = "CONTACT_METHOD"
            return TurnResult(f"{speak_slot(slot)} is open. How should the consultant send you the meeting details, email or WhatsApp?",
                              intent="SLOT_AVAILABLE")
        self.s.alternatives = alternatives[:2]
        self.s.phase = "DEMO_TIME"
        if reason == "OUTSIDE_DEMO_HOURS":
            return TurnResult(f"Our demonstrations run {self.ctx.demo_hours}. " + self._alternatives_prompt().replace("That time isn't available. ", ""),
                              intent="SLOT_OUTSIDE_HOURS")
        return TurnResult(self._alternatives_prompt(), intent="SLOT_TAKEN")

    def on_booking_result(self, status: str, slot: datetime) -> TurnResult:
        """status: CONFIRMED (calendar event created) | PENDING (no calendar / failure)."""
        self.s.booking_status = status
        self.s.phase = "WRAP"
        via = {"EMAIL": "email", "WHATSAPP": "WhatsApp", "PHONE": "phone"}.get(self.s.contact_method or "", "your preferred channel")
        if status == "CONFIRMED":
            self.s.outcome = "DEMO_CONFIRMED"
            reply = (f"Thank you. You're booked for {speak_slot(slot)} with a NextGen consultant, and they'll send the details by {via}. "
                     "Is there anything else you'd like them to prepare?")
        else:
            self.s.outcome = "DEMO_REQUESTED"
            reply = (f"Thank you. I've put in a request for {speak_slot(slot)}, but it is not confirmed yet. "
                     f"A NextGen consultant will confirm the time with you by {via}. Is there anything else you'd like them to prepare?")
        return TurnResult(reply, intent=f"BOOKING_{status}")

    # -- main turn --
    def handle(self, tr: Transcript) -> TurnResult:
        s = self.s
        s.turns += 1
        text = (tr.text or "").strip()
        low = text.lower()

        if text and tr.confidence < LOW_CONFIDENCE and OPT_OUT.search(low):
            # A garbled "stop calling" is still treated as an opt-out: wrongly suppressing costs
            # one lead, wrongly continuing breaks POPIA. The call is flagged for human review.
            s.outcome = "OPTED_OUT"
            return self._end("Of course. I've removed your number and NextGen won't contact you again for marketing. Goodbye.",
                             "OPT_OUT_LOW_CONFIDENCE", [Action("SUPPRESS", {"reason": "OPT_OUT_ON_CALL"}),
                                                        Action("FLAG", {"reason": "Opt-out heard at low speech confidence"})])
        if not text or tr.confidence < LOW_CONFIDENCE:
            s.unclear_count += 1
            if s.unclear_count >= MAX_UNCLEAR:
                s.outcome = s.outcome or "UNCLEAR"
                return self._end("I'm sorry, the line isn't clear. A NextGen consultant can follow up another time. Goodbye.", "UNCLEAR")
            return TurnResult("Sorry, I didn't catch that. Could you say it again?", understood=False, intent="UNCLEAR")
        s.unclear_count = 0

        if OPT_OUT.search(low):
            s.outcome = "OPTED_OUT"
            return self._end("Of course. I've removed your number and NextGen won't contact you again for marketing. "
                             "Sorry for the interruption, goodbye.", "OPT_OUT",
                             [Action("SUPPRESS", {"reason": "OPT_OUT_ON_CALL"})])
        if WRONG_NUMBER.search(low):
            s.outcome = "WRONG_NUMBER"
            return self._end("I'm sorry about that, I'll remove this number so it isn't called again. Goodbye.", "WRONG_NUMBER",
                             [Action("SUPPRESS", {"reason": "WRONG_NUMBER"})])
        if HUMAN.search(low) and not re.search(r"\b(is this|am i talking to) a real person\b", low):
            s.human_callback = True
            if self.ctx.handover_available:
                s.outcome = "HANDOVER_REQUESTED"
                return self._end("Of course, I'll put you through to a NextGen consultant now.", "HUMAN", [Action("HANDOVER")])
            s.phase = "CALLBACK_TIME"
            return TurnResult("Of course. I can't transfer you right now, but a NextGen consultant can call you back. "
                              "When would suit you?", intent="HUMAN")
        if SENSITIVE_Q.search(low) and QUESTION.search(low):
            return TurnResult("No, we never need ID numbers, bank or card details on a call. " + self._reprompt(), intent="SENSITIVE_Q")
        if CLARIFY.search(low) and len(low.split()) <= 12:
            return TurnResult("Sorry. I'm Mia, an AI assistant calling for NextGen Intelligence, a Durban software company. "
                              + self._reprompt(), intent="CLARIFY")
        if ROBOT_Q.search(low) or re.search(r"\b(is this|am i talking to) a real person\b", low):
            return TurnResult("Yes, I'm an AI assistant, not a person, calling on behalf of NextGen Intelligence. "
                              "I'm happy to continue, or a consultant can call you instead. " + self._reprompt(), intent="ROBOT_Q")
        if PRICE.search(low) and s.phase not in ("CALLBACK_TIME", "DEMO_TIME", "CONTACT_METHOD"):
            p = self._product()
            note = "it depends on your setup"
            s.open_questions.append("pricing")
            reply = (f"I'm not able to quote prices on this call, because {note} and a NextGen consultant confirms pricing with you. "
                     "They can cover it in a demonstration.")
            if s.phase in ("AVAILABILITY", "ROLE_CHECK"):
                return TurnResult(reply + " " + self._reprompt(), intent="PRICE")
            s.phase = "DEMO_ASK"
            return TurnResult(reply + f" Would a short {DEMO_MINUTES}-minute online demonstration be useful?", intent="PRICE")
        if (NOT_INTERESTED.search(low) or SARCASM.search(low)) and s.phase != "WRAP" and affirm(low) is not True:
            s.outcome = "NOT_INTERESTED"
            s.interest = "NONE"
            # The refusal is recorded permanently (suppression list), so "we won't call again" is true.
            return self._end("Understood, thank you for your time. We won't call you about this again. Have a good day.",
                             "NOT_INTERESTED", [Action("SUPPRESS", {"reason": "REFUSED_ON_CALL"})])
        busy = BUSY.search(low) and (len(low.split()) <= 14 or re.search(r"\bcall (me |us )?(back|later)", low))
        if (busy or NO_TIME.search(low)) and s.phase not in ("DEMO_TIME", "CALLBACK_TIME", "CONTACT_METHOD", "DEMO_ASK"):
            d, tm = parse_when(low, self.now())
            if d and tm:
                return self._callback(to_slot(d, tm))
            s.phase = "CALLBACK_TIME"
            return TurnResult("No problem. When would be a better time for us to call back?", intent="BUSY")

        handler = getattr(self, f"_phase_{s.phase.lower()}")
        return handler(text, low)

    # -- phases --
    def _callback(self, when: datetime | None) -> TurnResult:
        s = self.s
        s.callback_at = when
        s.outcome = "HANDOVER_REQUESTED" if s.human_callback else "CALLBACK_REQUESTED"
        who = "a NextGen consultant" if s.human_callback else "we"
        if when:
            return self._end(f"Thank you, I've noted that {who} will call you on {speak_slot(when)}. Goodbye.", "CALLBACK",
                             [Action("CALLBACK", {"at": when.isoformat(), "human": s.human_callback})])
        return self._end(f"No problem, {who} will try another day. Thank you, goodbye.", "CALLBACK",
                         [Action("CALLBACK", {"at": None, "human": s.human_callback})])

    def _phase_callback_time(self, text: str, low: str) -> TurnResult:
        d, tm = parse_when(low, self.now())
        if d and not tm:
            tm = time(10, 0)
        if tm and not d:
            today = self.now().astimezone(SAST)
            d = today.date() if tm > today.time() else today.date() + timedelta(days=1)
        return self._callback(to_slot(d, tm) if d and tm else None)

    def _phase_availability(self, text: str, low: str) -> TurnResult:
        s = self.s
        if TRANSFER.search(low):
            s.phase = "TRANSFER_WAIT"
            return TurnResult("Thank you, I'll hold.", intent="TRANSFER")
        owner_too = re.search(r"\b(but|also|and) (i'?m|i am) (the )?(owner|manager|boss)\b|\bi'?m the owner\b", low)
        if GATEKEEPER.search(low) and not owner_too:
            return self._gatekeeper(low)
        yes = affirm(low)
        if yes is False and not OWNER_ROLE.search(low):
            s.phase = "CALLBACK_TIME"
            return TurnResult("No problem. When would be a better time to call?", intent="NOT_AVAILABLE")
        if yes or OWNER_ROLE.search(low):
            if OWNER_ROLE.search(low) or s.speaking_to_decision_maker:
                s.speaking_to_decision_maker = True
                s.phase = "DISCOVERY_BUSINESS"
                return TurnResult("Thank you. Could you tell me a little about the business and how it runs at the moment?", intent="AVAILABLE")
            s.phase = "ROLE_CHECK"
            return TurnResult("Thank you. Am I speaking with the owner or a manager who looks after the business's systems?", intent="AVAILABLE")
        if NO.search(low):
            s.phase = "CALLBACK_TIME"
            return TurnResult("No problem. When would be a better time to call?", intent="NOT_AVAILABLE")
        return TurnResult("Sorry, is now an okay time for a quick two minutes?", understood=False, intent="UNKNOWN")

    def _gatekeeper(self, low: str) -> TurnResult:
        s = self.s
        s.gatekeeper_seen = True
        if NO_SALES.search(low):
            s.outcome = "GATEKEEPER_NO_ACCESS"
            return self._end("I understand, thank you for your help. Goodbye.", "GATEKEEPER_REFUSED")
        d, tm = parse_when(low, self.now())
        if d or tm:
            return self._phase_callback_time(low, low)
        s.phase = "GATEKEEPER"
        return TurnResult("No problem. Could you put me through to the owner or manager, or let me know a better time to reach them?",
                          intent="GATEKEEPER")

    def _phase_gatekeeper(self, text: str, low: str) -> TurnResult:
        s = self.s
        if TRANSFER.search(low) or YES.search(low):
            s.phase = "TRANSFER_WAIT"
            return TurnResult("Thank you, I'll hold.", intent="TRANSFER")
        if NO_SALES.search(low) or NO.search(low):
            s.outcome = "GATEKEEPER_NO_ACCESS"
            return self._end("I understand, thank you for your help. Goodbye.", "GATEKEEPER_REFUSED")
        d, tm = parse_when(low, self.now())
        if d or tm:
            return self._phase_callback_time(text, low)
        s.outcome = "GATEKEEPER_NO_ACCESS"
        return self._end("Thank you. We'll try again another time. Goodbye.", "GATEKEEPER_UNRESOLVED")

    def _phase_transfer_wait(self, text: str, low: str) -> TurnResult:
        # A new person picked up: they have not heard the AI disclosure yet.
        self.s.phase = "AVAILABILITY"
        self.s.speaking_to_decision_maker = bool(OWNER_ROLE.search(low))
        return TurnResult(self.reintroduce(), intent="NEW_PERSON")

    def _phase_role_check(self, text: str, low: str) -> TurnResult:
        s = self.s
        if TRANSFER.search(low):
            s.phase = "TRANSFER_WAIT"
            return TurnResult("Thank you, I'll hold.", intent="TRANSFER")
        owner_too = re.search(r"\b(but|also|and) (i'?m|i am) (the )?(owner|manager|boss)\b|\bi'?m the owner\b", low)
        if (GATEKEEPER.search(low) or affirm(low) is False) and not owner_too:
            return self._gatekeeper(low)
        if OWNER_ROLE.search(low) or affirm(low):
            s.speaking_to_decision_maker = True
            s.phase = "DISCOVERY_BUSINESS"
            return TurnResult("Great. Could you tell me a little about the business and how it runs at the moment?", intent="ROLE_OK")
        if kb.detect_product(low):
            # They answered with the business itself; carry on with discovery.
            s.phase = "DISCOVERY_BUSINESS"
            return self._phase_discovery_business(text, low)
        return TurnResult("Sorry, are you the owner or a manager of the business?", understood=False, intent="UNKNOWN")

    def _phase_discovery_business(self, text: str, low: str) -> TurnResult:
        s = self.s
        s.discovery_attempts += 1
        detected = kb.detect_product(low)
        if detected:
            s.product = detected
        if s.product is None and s.discovery_attempts < 2:
            return TurnResult("Thanks. Is the business closer to hospitality, property, construction, transport and fleet, or retail and stock?",
                              intent="DISCOVERY_RETRY")
        if s.product is None:
            # Couldn't place the business: stay general and let a consultant scope it.
            s.product = self.ctx.products_of_interest[0] if self.ctx.products_of_interest else "INVENTORY"
            s.open_questions.append("Business type unclear: consultant to scope")
        s.business_description = text
        p = kb.PRODUCTS[s.product]
        if QUESTION.search(low):
            ans = self._answer_question(low)
            if ans:
                s.phase = "DISCOVERY_SOFTWARE"
                return TurnResult(f"{ans} And what are you using at the moment?", intent="QA")
        s.phase = "DISCOVERY_SOFTWARE"
        return TurnResult(f"Thank you, that helps. {p.discovery_questions[1]}", intent="DISCOVERY")

    def _phase_discovery_software(self, text: str, low: str) -> TurnResult:
        s = self.s
        s.current_software = text
        p = kb.PRODUCTS[s.product or "INVENTORY"]
        if QUESTION.search(low):
            ans = self._answer_question(low)
            if ans:
                s.phase = "PROBLEMS"
                return TurnResult(f"{ans} What would you most like to improve?", intent="QA")
        s.phase = "PROBLEMS"
        lead_in = "That makes sense, a lot of businesses keep what works. " if HAVE_SYSTEM.search(low) else "Thank you. "
        return TurnResult(f"{lead_in}Our {p.name} is {p.one_liner}. {p.pitch} What would you most like to improve?", intent="PITCH")

    def _phase_problems(self, text: str, low: str) -> TurnResult:
        s = self.s
        s.problems.append(text)
        s.interest = "MEDIUM" if s.interest in ("UNKNOWN", "LOW") else s.interest
        ans = self._answer_question(low)
        s.phase = "DEMO_ASK"
        lead = f"{ans} " if ans else "Thank you, I'll note that for the consultant. "
        if ans is None and QUESTION.search(low):
            s.open_questions.append(text)
            lead = "That's a good question, and I don't have a verified answer, so I'll note it for the consultant. "
        return TurnResult(f"{lead}Would a short {DEMO_MINUTES}-minute online demonstration be useful?", intent="DEMO_ASK")

    def _phase_demo_ask(self, text: str, low: str) -> TurnResult:
        s = self.s
        if EMAIL_INSTEAD.search(low):
            s.outcome = "INTERESTED"
            s.interest = "LOW" if s.interest == "UNKNOWN" else s.interest
            return self._end("Of course. I'll ask a consultant to follow up with information, if we're permitted to email you. "
                             "Thank you for your time, goodbye.", "EMAIL_INSTEAD", [Action("NOTE", {"next_action": "Send information (check e-mail consent first)"})])
        d, tm = parse_when(low, self.now())
        if d and tm and not NO.search(low):
            s.interest = "HIGH"
            return self._check(to_slot(d, tm))
        if QUESTION.search(low) and not YES.search(low):
            ans = self._answer_question(low)
            if ans is None:
                s.open_questions.append(text)
                ans = "That's a good question, and I don't have a verified answer, so I'll note it for the consultant."
            return TurnResult(f"{ans} Would a short demonstration be useful?", intent="QA")
        if HAVE_SYSTEM.search(low) and s.objections == 0:
            s.objections += 1
            return TurnResult("That makes sense. The demo would just show whether anything could save you time, with no obligation. "
                              "Would that be worth 30 minutes?", intent="OBJECTION")
        yes = affirm(low)
        if yes:
            s.interest = "HIGH"
            d, tm = parse_when(low, self.now())
            if d and tm:
                return self._check(to_slot(d, tm))
            s.pending_day, s.pending_time = d, tm
            s.phase = "DEMO_TIME"
            return TurnResult(f"Great. Which weekday and time would suit you? Our consultants are available {self.ctx.demo_hours}.",
                              intent="DEMO_YES")
        if yes is False or HAVE_SYSTEM.search(low):
            if not s.demo_declined_once:
                s.demo_declined_once = True
                s.phase = "DEMO_DECLINED"
                return TurnResult("Understood. Would it help if a consultant called you at a better time instead?", intent="DEMO_NO")
            s.outcome = "NOT_INTERESTED"
            return self._end("No problem at all. Thank you for your time, goodbye.", "DEMO_NO")
        return TurnResult("Sorry, would a short online demonstration be useful to you?", understood=False, intent="UNKNOWN")

    def _phase_demo_declined(self, text: str, low: str) -> TurnResult:
        s = self.s
        if affirm(low):
            s.phase = "CALLBACK_TIME"
            d, tm = parse_when(low, self.now())
            if d or tm:
                return self._phase_callback_time(text, low)
            return TurnResult("Sure. When would suit you?", intent="CALLBACK_YES")
        s.outcome = "NOT_INTERESTED"
        s.interest = "LOW"
        return self._end("No problem at all. Thank you for your time, goodbye.", "DEMO_NO")

    def _check(self, slot: datetime) -> TurnResult:
        self.s.phase = "DEMO_TIME_CHECKING"
        return TurnResult("", [Action("CHECK_SLOT", {"start": slot.isoformat()})], intent="CHECK_SLOT")

    def _phase_demo_time(self, text: str, low: str) -> TurnResult:
        s = self.s
        if s.alternatives:
            if SECOND_ALT.search(low) and len(s.alternatives) > 1:
                return self._check(s.alternatives[1])
            if FIRST_ALT.search(low) or (YES.search(low) and not NO.search(low) and not parse_when(low, self.now())[1]):
                return self._check(s.alternatives[0])
        d, tm = parse_when(low, self.now())
        d = d or s.pending_day
        tm = tm or s.pending_time
        if d and tm:
            s.pending_day = s.pending_time = None
            return self._check(to_slot(d, tm))
        if d:
            s.pending_day = d
            return TurnResult("And what time on that day suits you?", intent="NEED_TIME")
        if tm:
            s.pending_time = tm
            return TurnResult("And which day would that be?", intent="NEED_DAY")
        s.unclear_count += 1
        if s.unclear_count >= MAX_UNCLEAR:
            s.outcome = "DEMO_REQUESTED" if s.interest == "HIGH" else "INTERESTED"
            return self._end("I'll ask a consultant to arrange a time with you directly. Thank you, goodbye.", "TIME_UNRESOLVED",
                             [Action("NOTE", {"next_action": "Agree a demo time with the prospect"})])
        return TurnResult("Sorry, which day and time would suit you? For example, Tuesday at 10.", understood=False, intent="UNKNOWN")

    def _phase_contact_method(self, text: str, low: str) -> TurnResult:
        s = self.s
        hits = []
        for name, rx in (("WHATSAPP", WHATSAPP_M), ("EMAIL", EMAIL_M), ("PHONE", PHONE_M)):
            for m_ in rx.finditer(low):
                negated = re.search(r"\b(not|no|don'?t)\s+(by\s+|via\s+|use\s+)?$", low[max(0, m_.start() - 12):m_.start()])
                if not negated:
                    hits.append((m_.start(), name))
        method = max(hits)[1] if hits else None
        if method is None:
            return TurnResult("Sorry, would email or WhatsApp be better for the meeting details?", understood=False, intent="UNKNOWN")
        s.contact_method = method
        s.phase = "BOOKING"
        return TurnResult("", [Action("BOOK", {"start": s.proposed_slot.isoformat(), "contact_method": method})], intent="BOOK")

    def _phase_wrap(self, text: str, low: str) -> TurnResult:
        if not NO.search(low) and len(text) > 12 and not NOT_INTERESTED.search(low):
            self.s.open_questions.append(text)
            return self._end("Thank you, I've noted that for the consultant. Have a good day, goodbye.", "WRAP_NOTE")
        return self._end("Thank you for your time. Have a good day, goodbye.", "WRAP")

    # Phases that only the orchestrator advances; if speech arrives, re-ask.
    def _phase_demo_time_checking(self, text: str, low: str) -> TurnResult:
        return TurnResult("One moment while I check the diary.", intent="WAIT")

    _phase_booking = _phase_demo_time_checking
