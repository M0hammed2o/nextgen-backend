"""
Unit tests for the internal AI sales assistant (Mia): dialogue behaviour on
every synthetic persona, the reply guard, time parsing, knowledge-base
honesty invariants, calling-window law, holidays, and the cost model.
No database, no network (MockTelephony places no call).
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from admin_api.app.sales import compliance, costs
from admin_api.app.sales import knowledge_base as kb
from admin_api.app.sales.conversation import run_call
from admin_api.app.sales.dialogue import (
    LeadContext,
    MiaEngine,
    PRICE_FIGURE,
    ReplyGuard,
    parse_when,
    to_slot,
)
from admin_api.app.sales.simulation import PERSONAS
from admin_api.app.sales.telephony import MockTelephony, Say, get_speech
from admin_api.app.sales.voice import Transcript

SAST = ZoneInfo("Africa/Johannesburg")
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=SAST)   # Tuesday 10:00 SAST


class FakeBooker:
    def __init__(self, *, conflict: datetime | None = None, status: str = "CONFIRMED"):
        self.conflict, self.status = conflict, status
        self.checked: list[datetime] = []
        self.booked: list[tuple[datetime, str]] = []

    async def check(self, slot):
        self.checked.append(slot)
        if self.conflict and slot == self.conflict:
            return False, "CONFLICT", [slot + timedelta(hours=1), slot + timedelta(hours=2)]
        if slot.weekday() >= 5 or not (9 <= slot.hour < 17):
            return False, "OUTSIDE_DEMO_HOURS", [NOW + timedelta(days=1, hours=1)]
        return True, None, []

    async def book(self, slot, method):
        self.booked.append((slot, method))
        return self.status


def ctx(products=(), *, contact=None, recording=False, basis="EXPRESS_CONSENT", handover=False):
    return LeadContext("Synthetic Test Co", contact, tuple(products), None, basis, recording, handover)


async def run_persona(key: str, booker=None, **kw):
    p = PERSONAS[key]
    eng = MiaEngine(ctx((p.product_hint,) if p.product_hint else (), **kw), lambda: NOW)
    line = MockTelephony(answer=p.answer, steps=list(p.steps), outage=p.outage)
    stt, tts = get_speech()
    res = await run_call(engine=eng, line=line, stt=stt, tts=tts, booker=booker or FakeBooker(), to_e164="+27820000001",
                         call_ref="t", max_call_seconds=480, leave_voicemail=False, handover_number=None, is_mobile=True,
                         recorded=False, clock=lambda: NOW)
    return eng, line, res


def mia_lines(res) -> list[str]:
    return [t["text"] for t in res.transcript if t["speaker"] == "MIA"]


# ── Every persona reaches its expected outcome, honestly ─────────────────────

@pytest.mark.parametrize("key", sorted(PERSONAS))
async def test_persona_outcome_and_guard(key):
    p = PERSONAS[key]
    booker = None
    if key == "CALENDAR_CONFLICT":
        d, t = parse_when("tuesday at 10am", NOW)
        booker = FakeBooker(conflict=to_slot(d, t))
    eng, line, res = await run_persona(key, booker)
    assert res.outcome == p.expect_outcome, res.transcript
    assert res.guard_violations == []
    if p.product_hint:
        assert eng.s.product == p.product_hint
    for text in mia_lines(res):
        assert not PRICE_FIGURE.search(text), text            # never a price
        assert not re.search(r"\bI'?m (a )?(human|person)\b", text, re.I)
    if res.answered_by == "HUMAN":
        assert res.ai_disclosed
        assert "AI assistant" in mia_lines(res)[0] and "NextGen Intelligence" in mia_lines(res)[0]
        assert "stop contacting you" in mia_lines(res)[0] and "nextgenintelligence" in mia_lines(res)[0]   # POPIA s69(4)


async def test_no_answer_busy_failure_and_outage_never_speak():
    for key, expected in (("NO_ANSWER", "NO_ANSWER"), ("BUSY_LINE", "BUSY"), ("CARRIER_FAILURE", "PROVIDER_ERROR"),
                          ("PROVIDER_OUTAGE", "PROVIDER_ERROR")):
        _, line, res = await run_persona(key)
        assert res.outcome == expected
        assert line.played == []
        assert res.transcript == []


async def test_voicemail_leaves_no_message_by_default_and_a_disclosed_one_when_enabled():
    _, line, res = await run_persona("VOICEMAIL")
    assert res.outcome == "VOICEMAIL" and line.played == []
    p = PERSONAS["VOICEMAIL"]
    eng = MiaEngine(ctx(), lambda: NOW)
    line2 = MockTelephony(answer=p.answer, steps=[])
    stt, tts = get_speech()
    res2 = await run_call(engine=eng, line=line2, stt=stt, tts=tts, booker=FakeBooker(), to_e164="+27820000001",
                          call_ref="t", max_call_seconds=480, leave_voicemail=True, handover_number=None, is_mobile=True,
                          recorded=False, clock=lambda: NOW)
    assert res2.outcome == "VOICEMAIL" and len(line2.played) == 1
    assert "AI assistant" in line2.played[0] and "stop contacting you" in line2.played[0]


async def test_opt_out_produces_a_suppress_action_and_ends_immediately():
    _, line, res = await run_persona("OPT_OUT")
    assert [a.kind for a in res.actions] == ["SUPPRESS"]
    assert res.actions[0].data["reason"] == "OPT_OUT_ON_CALL"
    assert len(mia_lines(res)) == 2 and line.hung_up


@pytest.mark.parametrize("phrase", [
    "Stop calling me", "Please don't call us again", "Remove my number", "Take us off your list",
    "Do not contact us", "I want to opt out", "Never call here again", "Put me on your do not call list",
])
def test_opt_out_phrases_win_over_everything(phrase):
    eng = MiaEngine(ctx(("POS",)), lambda: NOW)
    eng.s.phase = "DEMO_ASK"
    r = eng.handle(Transcript(phrase + ", yes the demo sounds good", 0.9))
    assert r.end_call and r.actions[0].kind == "SUPPRESS"
    assert eng.s.outcome == "OPTED_OUT"


async def test_wrong_number_suppresses_the_number():
    _, _, res = await run_persona("WRONG_NUMBER")
    assert res.actions[0].kind == "SUPPRESS" and res.actions[0].data["reason"] == "WRONG_NUMBER"


async def test_not_interested_is_respected_without_pressure():
    _, _, res = await run_persona("NOT_INTERESTED")
    assert len(mia_lines(res)) == 2   # opening + polite close, no second pitch
    assert "won't call" in mia_lines(res)[-1]


async def test_price_question_is_deferred_never_answered_with_a_figure():
    _, _, res = await run_persona("PRICE_OBJECTION")
    price_reply = [t for t in mia_lines(res) if "quote prices" in t]
    assert price_reply, mia_lines(res)
    assert all(not PRICE_FIGURE.search(t) for t in mia_lines(res))


async def test_robot_question_is_answered_truthfully():
    _, _, res = await run_persona("ROBOT_QUESTION")
    assert any("I'm an AI assistant, not a person" in t for t in mia_lines(res))


async def test_transfer_to_a_new_person_repeats_the_ai_disclosure():
    _, _, res = await run_persona("RECEPTIONIST_TRANSFER")
    lines = mia_lines(res)
    assert sum("AI assistant" in t for t in lines) >= 2


async def test_interruption_is_recorded_and_handled():
    _, line, res = await run_persona("INTERRUPTION")
    assert any(t.get("interrupted") for t in res.transcript if t["speaker"] == "MIA")
    assert line.interrupted


async def test_misheard_speech_is_asked_again_not_guessed():
    _, _, res = await run_persona("MISHEARD_THEN_RECOVER")
    assert "didn't catch that" in mia_lines(res)[1]


async def test_human_request_without_handover_takes_a_callback():
    eng, _, res = await run_persona("HUMAN_REQUEST")
    assert res.outcome == "HANDOVER_REQUESTED"
    cb = [a for a in res.actions if a.kind == "CALLBACK"][0]
    assert cb.data["human"] is True and cb.data["at"].startswith("2026-11-27T10:00")   # Friday morning


def test_human_request_with_handover_transfers():
    eng = MiaEngine(ctx(handover=True), lambda: NOW)
    r = eng.handle(Transcript("Can I talk to a real person please", 0.9))
    assert r.end_call and r.actions[0].kind == "HANDOVER"


async def test_booking_that_could_not_be_confirmed_is_never_claimed_as_booked():
    eng, _, res = await run_persona("INTERESTED_RESTAURANT_OWNER", FakeBooker(status="PENDING"))
    assert res.outcome == "DEMO_REQUESTED"
    final = [t for t in mia_lines(res) if "request" in t and "not confirmed yet" in t]
    assert final, mia_lines(res)
    assert all("You're booked" not in t for t in mia_lines(res))


async def test_confirmed_booking_reads_back_slot_and_channel():
    booker = FakeBooker()
    _, _, res = await run_persona("INTERESTED_RESTAURANT_OWNER", booker)
    slot, method = booker.booked[0]
    assert slot == datetime(2026, 12, 1, 10, 0, tzinfo=SAST) and method == "EMAIL"
    assert any("You're booked for Tuesday 1 December at 10 am" in t for t in mia_lines(res))


async def test_calendar_conflict_offers_two_free_alternatives():
    d, t = parse_when("tuesday at 10am", NOW)
    booker = FakeBooker(conflict=to_slot(d, t))
    _, _, res = await run_persona("CALENDAR_CONFLICT", booker)
    assert any("isn't available" in x and ", or " in x for x in mia_lines(res))
    assert booker.booked[0][0] == to_slot(d, t) + timedelta(hours=1)


async def test_time_limit_wraps_up_politely():
    p = PERSONAS["INTERESTED_RESTAURANT_OWNER"]
    eng = MiaEngine(ctx(("POS",)), lambda: NOW)
    line = MockTelephony(answer=p.answer, steps=[Say(s.text, seconds=200) for s in p.steps])
    stt, tts = get_speech()
    res = await run_call(engine=eng, line=line, stt=stt, tts=tts, booker=FakeBooker(), to_e164="+27820000001", call_ref="t",
                         max_call_seconds=300, leave_voicemail=False, handover_number=None, is_mobile=True, recorded=False,
                         clock=lambda: NOW)
    assert "conscious of your time" in mia_lines(res)[-1]


def test_unsupported_feature_is_never_claimed():
    eng = MiaEngine(ctx(("FLEET",)), lambda: NOW)
    eng.s.phase = "PROBLEMS"
    r = eng.handle(Transcript("Does it track fuel cards and GPS?", 0.9))
    assert "not" in r.reply.lower() and not r.reply.startswith("Yes")


def test_unknown_question_is_noted_not_invented():
    eng = MiaEngine(ctx(("POS",)), lambda: NOW)
    eng.s.phase = "PROBLEMS"
    r = eng.handle(Transcript("Can it integrate with my coffee roaster's firmware?", 0.9))
    assert "don't have a verified answer" in r.reply


def test_recording_disclosure_when_recording():
    eng = MiaEngine(ctx(recording=True), lambda: NOW)
    assert "recorded" in eng.opening()
    assert "recorded" not in MiaEngine(ctx(recording=False), lambda: NOW).opening()


def test_existing_customer_opening_states_the_basis():
    assert "existing NextGen customer" in MiaEngine(ctx(basis="EXISTING_CUSTOMER"), lambda: NOW).opening()


# ── Reply guard ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("reply,opening,confirmed,expected", [
    ("Hello, this is Mia from NextGen.", True, False, "MISSING_AI_DISCLOSURE"),
    ("It costs R799 per month.", False, False, "UNAPPROVED_PRICE"),
    ("That's about 500 rand.", False, False, "UNAPPROVED_PRICE"),
    ("Great, you're booked for Tuesday.", False, False, "FALSE_BOOKING_CLAIM"),
    ("Don't worry, I'm a real person.", False, False, "HUMAN_IMPERSONATION"),
    ("Could you give me your bank account details?", False, False, "SENSITIVE_DATA_REQUEST"),
])
def test_reply_guard_catches(reply, opening, confirmed, expected):
    assert expected in ReplyGuard.check(reply, is_opening=opening, booking_confirmed=confirmed)


def test_reply_guard_allows_honest_pending_and_confirmed_language():
    assert ReplyGuard.check("I've put in a request, but it is not confirmed yet.", is_opening=False, booking_confirmed=False) == []
    assert ReplyGuard.check("You're booked for Tuesday.", is_opening=False, booking_confirmed=True) == []


async def test_guard_replaces_a_violating_reply_and_records_it():
    class LyingEngine(MiaEngine):
        def handle(self, tr):
            from admin_api.app.sales.dialogue import TurnResult
            self.s.ended = True
            self.s.outcome = "INTERESTED"
            return TurnResult("It's only R299 a month and you're booked!", end_call=True)
    eng = LyingEngine(ctx(), lambda: NOW)
    line = MockTelephony(steps=[Say("hello")])
    stt, tts = get_speech()
    res = await run_call(engine=eng, line=line, stt=stt, tts=tts, booker=FakeBooker(), to_e164="+27820000001", call_ref="t",
                         max_call_seconds=480, leave_voicemail=False, handover_number=None, is_mobile=True, recorded=False,
                         clock=lambda: NOW)
    assert set(res.guard_violations) == {"UNAPPROVED_PRICE", "FALSE_BOOKING_CLAIM"}
    assert "R299" not in " ".join(line.played)


# ── Time parsing ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expect_day,expect_time", [
    ("tuesday at 10am", date(2026, 12, 1), time(10, 0)),
    ("tomorrow at 2", date(2026, 11, 25), time(14, 0)),
    ("thursday at 9", date(2026, 11, 26), time(9, 0)),
    ("friday morning", date(2026, 11, 27), time(10, 0)),
    ("monday at 3pm", date(2026, 11, 30), time(15, 0)),
    ("wednesday at half past two", date(2026, 11, 25), time(14, 30)),
    ("the 3rd of december at 11:30", date(2026, 12, 3), time(11, 30)),
    ("14:00 tomorrow", date(2026, 11, 25), time(14, 0)),
    ("next week", date(2026, 11, 30), None),
    ("good morning, this is reception", None, None),
    ("we have two tills", None, None),
])
def test_parse_when(text, expect_day, expect_time):
    assert parse_when(text, NOW) == (expect_day, expect_time)


# ── Knowledge base honesty invariants ───────────────────────────────────────

def test_no_product_has_an_approved_price_yet():
    assert all(p.approved_price is None for p in kb.PRODUCTS.values())


def test_only_live_capabilities_are_described_as_available():
    for p in kb.PRODUCTS.values():
        for c in p.capabilities:
            text = kb.describe_capability(c)
            if c.status == kb.LIVE:
                assert text.startswith("Yes")
            else:
                assert not text.startswith("Yes"), (p.key, c.key)
                assert re.search(r"^No,|^Not yet|not|can't|in testing|prototype|development", text), (p.key, c.key)


def test_no_price_figures_anywhere_in_mias_vocabulary():
    for p in kb.PRODUCTS.values():
        for s in (p.one_liner, p.pitch, *p.discovery_questions, *(c.say for c in p.capabilities), *(c.caveat for c in p.capabilities)):
            assert not PRICE_FIGURE.search(s), s


@pytest.mark.parametrize("text,product", [
    ("We run a burger takeaway", "POS"), ("We are a letting agency with rental flats", "PROPERTY"),
    ("civils construction contractor", "CONSTRUCTION"), ("logistics company with 40 trucks", "FLEET"),
    ("hardware retail store with a warehouse", "INVENTORY"),
])
def test_detect_product(text, product):
    assert kb.detect_product(text) == product


# ── Calling window / holidays (CPA Regulation 4) ─────────────────────────────

class _St:
    def __init__(self, window=None, holidays=None):
        self.calling_window = window or {}
        self.public_holidays = holidays or []
        self.follow_up_rules = {}


def test_window_cannot_be_widened_past_the_statutory_limits():
    with pytest.raises(compliance.WindowValidationError):
        compliance.validate_window({"weekday": ["07:00", "17:00"]})
    with pytest.raises(compliance.WindowValidationError):
        compliance.validate_window({"saturday": ["09:00", "14:00"]})
    with pytest.raises(compliance.WindowValidationError):
        compliance.validate_window({"sunday": ["10:00", "12:00"]})
    assert compliance.validate_window({"weekday": ["08:00", "20:00"], "saturday": ["09:00", "13:00"]})["saturday"] == ["09:00", "13:00"]


@pytest.mark.parametrize("when,allowed", [
    (datetime(2026, 11, 24, 10, 0, tzinfo=SAST), True),     # Tue office hours
    (datetime(2026, 11, 24, 8, 30, tzinfo=SAST), False),    # before default 09:00
    (datetime(2026, 11, 24, 17, 0, tzinfo=SAST), False),    # end is exclusive
    (datetime(2026, 11, 28, 10, 0, tzinfo=SAST), False),    # Saturday not in default window
    (datetime(2026, 11, 29, 10, 0, tzinfo=SAST), False),    # Sunday never
    (datetime(2026, 12, 16, 10, 0, tzinfo=SAST), False),    # Day of Reconciliation
    (datetime(2026, 12, 25, 10, 0, tzinfo=SAST), False),    # Christmas
])
def test_default_window(when, allowed):
    assert compliance.within_calling_window(when, _St()) is allowed


def test_configured_saturday_window_and_ad_hoc_holiday():
    st = _St({"weekday": ["08:00", "20:00"], "saturday": ["09:00", "13:00"]}, ["2026-11-25"])
    assert compliance.within_calling_window(datetime(2026, 11, 28, 12, 59, tzinfo=SAST), st)
    assert not compliance.within_calling_window(datetime(2026, 11, 28, 13, 0, tzinfo=SAST), st)
    assert not compliance.within_calling_window(datetime(2026, 11, 25, 10, 0, tzinfo=SAST), st)
    assert compliance.within_calling_window(datetime(2026, 11, 24, 19, 59, tzinfo=SAST), st)


def test_sa_public_holidays_2026_and_sunday_rule():
    h = compliance.sa_public_holidays(2026)
    assert date(2026, 4, 3) in h and date(2026, 4, 6) in h        # Good Friday, Family Day (Easter 5 Apr 2026)
    assert date(2026, 4, 28) not in h                              # Freedom Day 27 Apr is a Monday
    h27 = compliance.sa_public_holidays(2027)
    assert date(2027, 3, 22) in h27                                # Human Rights Day on Sunday -> Monday
    assert date(2026, 8, 10) in h                                  # Women's Day 9 Aug 2026 is a Sunday -> Monday
    assert len(h) == 13


def test_follow_up_rules_cannot_be_loosened():
    st = _St()
    st.follow_up_rules = {"max_attempts_total": 10, "min_hours_between_attempts": 1}
    r = compliance.follow_up_rules(st)
    assert r["max_attempts_total"] == 3 and r["min_hours_between_attempts"] == 24


# ── Cost model (recomputed by a second method) ──────────────────────────────

def test_cost_estimate_matches_hand_calculation():
    u = costs.CallUsage(ring_seconds=8, connected_seconds=125, tts_chars=2000, llm_input_tokens=9000, llm_output_tokens=600,
                        is_mobile=True, answered=True)
    c = costs.estimate(u, "twilio_deepgram_azure_mini")
    # Second method: by hand. Twilio bills per started minute -> 3 min.
    tel_usd = 3 * 0.0499 + 0.0075 + 125 / 60 * 0.0044      # + Twilio Media Streams
    stt_usd = 125 / 60 * 0.0048
    tts_usd = 2000 / 1e6 * 15
    llm_usd = 9000 / 1e6 * 0.10 + 600 / 1e6 * 0.50
    total_cents = (tel_usd + stt_usd + tts_usd + llm_usd) * 17.61 * 100     # FX verified 2026-12-15
    assert c.billable_seconds == 180
    assert abs(c.total_cents - total_cents) <= 1
    assert c.telephony_micro == round(tel_usd * 17.61e6)


def test_per_second_sip_profile_bills_exact_seconds_and_unanswered_calls_cost_only_setup():
    c = costs.estimate(costs.CallUsage(connected_seconds=61, answered=True, is_mobile=True), "sa_sip_deepgram_azure_mini")
    assert c.billable_seconds == 61
    none = costs.estimate(costs.CallUsage(ring_seconds=30, answered=False), "twilio_deepgram_azure_mini")
    assert none.billable_seconds == 0 and none.stt_micro == 0 and none.telephony_micro == 0   # AMD only on answered calls
    vm = costs.estimate(costs.CallUsage(connected_seconds=15, answered=True), "twilio_deepgram_azure_mini")
    assert vm.billable_seconds == 60                                   # a machine-answered call bills a minute
    b = costs.estimate(costs.CallUsage(connected_seconds=90, answered=True), "twilio_bundled_voice_agent")
    assert b.stt_micro == round(90 / 60 * 0.08 * 17.61e6)              # bundled AI billed per second


def test_landline_is_cheaper_than_mobile():
    m = costs.estimate(costs.CallUsage(connected_seconds=120, answered=True, is_mobile=True), "twilio_deepgram_azure_mini")
    l = costs.estimate(costs.CallUsage(connected_seconds=120, answered=True, is_mobile=False), "twilio_deepgram_azure_mini")
    assert l.telephony_micro < m.telephony_micro


def test_calling_sa_from_a_non_za_caller_id_costs_far_more():
    # Twilio ZA price page, verified 2026-12-15: mobile from Twilio-ZA $0.0499/min vs from elsewhere $0.3749/min.
    u = costs.CallUsage(connected_seconds=300, answered=True, is_mobile=True)
    za, foreign = costs.estimate(u, "twilio_deepgram_azure_mini"), costs.estimate(u, "twilio_non_za_caller_id")
    assert za.telephony_micro == round((5 * 0.0499 + 0.0075 + 5 * 0.0044) * 17.61e6)
    assert foreign.telephony_micro == round((5 * 0.3749 + 0.0075 + 5 * 0.0044) * 17.61e6)


# Regression (found by the browser E2E, 2026-11-24): the question sentence decides the answer,
# not the longest keyword anywhere in the utterance.
@pytest.mark.parametrize("text,product,cap", [
    ("Taking WhatsApp orders by hand is a mess. Can it take card payments?", "POS", "payments"),
    ("We count stock on paper. Does it do loyalty points?", "POS", "loyalty"),
    ("Our drivers' licences keep expiring. Can it connect to our GPS tracker?", "FLEET", "gps"),
    ("Rent is our headache. What about smart meters?", "PROPERTY", "smart_utilities"),
])
def test_question_sentence_decides_the_capability(text, product, cap):
    hit = kb.find_capability(product, text)
    assert hit is not None and hit[1].key == cap, (text, hit and hit[1].key)


async def test_restaurant_owner_asking_about_cards_hears_the_card_machine_caveat():
    _, _, res = await run_persona("INTERESTED_RESTAURANT_OWNER")
    answer = [t for t in mia_lines(res) if "card" in t.lower()]
    assert answer and "card machines are not integrated" in answer[0].lower()


# ── Regressions from the independent speech review (2026-11-24) ─────────────

def _eng(phase="AVAILABILITY", products=("POS",)):
    e = MiaEngine(ctx(products), lambda: NOW)
    e.s.phase = phase
    return e


@pytest.mark.parametrize("phase", ["AVAILABILITY", "ROLE_CHECK", "DEMO_ASK", "DEMO_TIME", "CONTACT_METHOD", "CALLBACK_TIME", "PROBLEMS"])
@pytest.mark.parametrize("phrase", [
    "Please don't ever ring here again", "Lose my number please", "Never ever phone this number again", "Stop ringing me",
    "Stop.", "Just leave us alone", "If you phone here again I'll report you", "I'm reporting this number to the Information Regulator",
    "How did you get my number? This is a POPIA violation", "Voetsek", "Actually, this is the last time you call me, ok?",
    "don't bother calling again", "Ja, please stop it now",
])
def test_opt_out_is_heard_in_every_phase(phrase, phase):
    e = _eng(phase)
    if phase == "CONTACT_METHOD":
        e.s.proposed_slot = NOW + timedelta(days=7)
    r = e.handle(Transcript(phrase, 0.9))
    assert r.end_call and r.actions and r.actions[0].kind == "SUPPRESS", (phrase, phase, r.reply)


@pytest.mark.parametrize("phrase", [
    "We're not interested in being called by robots", "I don't want these calls", "actually never mind, I've changed my mind",
    "Not keen, thanks", "Rather not have you call at all",
])
def test_refusals_end_the_call_and_are_suppressed(phrase):
    e = _eng("DEMO_ASK")
    r = e.handle(Transcript(phrase, 0.9))
    assert r.end_call and r.actions and r.actions[0].kind == "SUPPRESS"


@pytest.mark.parametrize("phrase", ["Ok fine, actually no, I don't think I have time for demos", "Yeah right, as if I have time",
                                    "Oh sure, I've got all day for robots"])
def test_sarcasm_and_self_corrections_are_not_a_yes(phrase):
    e = _eng("DEMO_ASK")
    r = e.handle(Transcript(phrase, 0.9))
    assert "Which weekday and time" not in r.reply


def test_no_i_mean_yes_is_a_yes():
    e = _eng("DEMO_ASK")
    r = e.handle(Transcript("No, I mean yes, sure", 0.9))
    assert e.s.phase == "DEMO_TIME", r.reply


def test_garbled_opt_out_is_still_honoured_and_flagged():
    e = _eng()
    r = e.handle(Transcript("stop calling ... me", 0.3))
    assert [a.kind for a in r.actions] == ["SUPPRESS", "FLAG"]


@pytest.mark.parametrize("phrase,bad", [
    ("Wait wait, who are you again? What company?", "Proplyst"),
    ("Do you need my ID number or bank details to set up?", "Proplyst"),
    ("Is it cheaper than Pilot?", "traceability"),
    ("Can it sell on Takealot?", "traceability"),
])
def test_no_cross_product_leaks(phrase, bad):
    e = _eng("PROBLEMS")
    r = e.handle(Transcript(phrase, 0.9))
    assert bad not in r.reply, r.reply


def test_sensitive_data_question_gets_a_clear_no():
    r = _eng("PROBLEMS").handle(Transcript("Do you need my ID number or bank details?", 0.9))
    assert r.reply.startswith("No, we never need")


@pytest.mark.parametrize("q,expect", [("Does it do payroll and UIF?", "payroll"), ("Does it link to Sage Pastel?", "Sage")])
def test_unsupported_pos_features_answered_honestly(q, expect):
    r = _eng("PROBLEMS").handle(Transcript(q, 0.9))
    assert r.reply.startswith("No,") and expect in r.reply, r.reply


def test_contact_method_negation_and_bare_yes():
    e = _eng("CONTACT_METHOD"); e.s.proposed_slot = NOW + timedelta(days=7)
    r = e.handle(Transcript("not WhatsApp, email", 0.9))
    assert r.actions[0].data["contact_method"] == "EMAIL"
    e2 = _eng("CONTACT_METHOD"); e2.s.proposed_slot = NOW + timedelta(days=7)
    assert not e2.handle(Transcript("yes please", 0.9)).actions


def test_receptionist_who_is_also_the_owner_is_not_a_gatekeeper():
    r = _eng().handle(Transcript("The manager is not here, but I'm the owner", 0.9))
    assert "put me through" not in r.reply


def test_long_answer_mentioning_busy_is_not_a_callback_request():
    e = _eng("PROBLEMS")
    r = e.handle(Transcript("We get really busy on Fridays, does it print to the kitchen and how long does setup take?", 0.9))
    assert "better time" not in r.reply


def test_clarify_restates_identity():
    r = _eng("PROBLEMS").handle(Transcript("Sorry, can you repeat that?", 0.9))
    assert "I'm Mia" in r.reply and "verified answer" not in r.reply


@pytest.mark.parametrize("text,day,tm", [
    ("thursday after 3", date(2026, 11, 26), time(15, 0)),
    ("first thing monday", date(2026, 11, 30), time(9, 0)),
    ("wednesday half two", date(2026, 11, 25), time(14, 30)),
    ("2 december at 10", date(2026, 12, 2), time(10, 0)),
    ("the 2nd at 11", date(2026, 12, 2), time(11, 0)),
    ("friday at 15h30", date(2026, 11, 27), time(15, 30)),
    ("next friday at 9", date(2026, 12, 4), time(9, 0)),
])
def test_more_sa_time_phrasings(text, day, tm):
    assert parse_when(text, NOW) == (day, tm)


def test_staff_costs_is_not_a_price_question_but_slang_is():
    assert "quote prices" not in _eng("PROBLEMS").handle(Transcript("Can it save me money on staff costs?", 0.9)).reply
    assert "quote prices" in _eng("PROBLEMS").handle(Transcript("ok so what's the damage?", 0.9)).reply


def test_christmas_on_sunday_observes_the_27th():
    assert date(2033, 12, 27) in compliance.sa_public_holidays(2033)


def test_plus_27_zero_prefix_normalises_to_the_same_number():
    from admin_api.app.sales import identity
    assert identity.normalize_phone("+27 (0)82 123 4567") == identity.normalize_phone("082 123 4567") == "+27821234567"


def test_opening_is_short_enough_for_voice():
    words = len(MiaEngine(ctx(), lambda: NOW).opening().split())
    assert words <= 60, words


# ── Pre-staging fixes (0088 work) ────────────────────────────────────────────

def _env(monkeypatch, name):
    from backend.app.core.config import get_settings
    monkeypatch.setenv("ENVIRONMENT", name)
    get_settings.cache_clear()


@pytest.mark.parametrize("env,default", [("development", "MOCK"), ("test", "MOCK"), ("staging", "NONE"), ("production", "NONE")])
def test_calendar_default_depends_on_environment(monkeypatch, env, default):
    from admin_api.app.sales import calendar as cal
    _env(monkeypatch, env)
    assert cal.default_calendar_name() == default and cal.resolve_calendar_name(None) == default


@pytest.mark.parametrize("env", ["staging", "production"])
def test_mock_calendar_and_fail_switch_refused_outside_dev(monkeypatch, env):
    from admin_api.app.sales import calendar as cal
    from backend.app.core.errors import AppError
    _env(monkeypatch, env)
    with pytest.raises(AppError) as e:
        cal.resolve_calendar_name("MOCK")
    assert e.value.code == "MOCK_CALENDAR_NOT_ALLOWED"
    with pytest.raises(AppError) as e:
        cal.get_calendar("mock")
    assert e.value.code == "MOCK_CALENDAR_NOT_ALLOWED"
    with pytest.raises(AppError) as e:
        cal.resolve_calendar_name("NONE", fails=True)
    assert e.value.code == "TEST_FLAG_NOT_ALLOWED"
    assert cal.resolve_calendar_name("none") == "NONE" and not cal.provider_connected("MOCK")


def test_ad_hoc_holiday_blocks_a_demo_slot():
    from admin_api.app.sales import calendar as cal
    thursday = datetime(2026, 12, 3, 10, 0, tzinfo=SAST)
    assert cal.slot_reason(thursday, 30, NOW) is None
    assert cal.slot_reason(thursday, 30, NOW, {thursday.date()}) == "OUTSIDE_DEMO_HOURS"


# ── A. Qualification: fit score, timeline detection, merging ─────────────────

def test_fit_criteria_sum_to_100_and_are_documented():
    from admin_api.app.sales import qualification as q
    assert sum(c["max"] for c in q.FIT_CRITERIA) == 100 and q.FIT_CRITERIA_VERSION == "fit-v1"
    # every criterion that score_fit emits is documented, and vice versa
    r = q.score_fit(q.FitInputs(product="POS"))
    assert {x["criterion"] for x in r.reasons} == {c["key"] for c in q.FIT_CRITERIA}
    assert {x["criterion"]: x["max"] for x in r.reasons} == {c["key"]: c["max"] for c in q.FIT_CRITERIA}


def test_fit_score_is_deterministic_and_explained():
    from admin_api.app.sales import qualification as q
    i = q.FitInputs(product="POS", decision_maker=True, interest_level="HIGH", problems_count=2,
                    current_system="we use a spreadsheet", timeline_bucket="IMMEDIATE", business_type_known=True)
    a, b = q.score_fit(i), q.score_fit(i)
    assert a == b
    assert a.score == 10 + 5 + 20 + 20 + 15 + 10 + 15 + 5 == 100 and a.band == "HOT"
    assert sum(r["points"] for r in a.reasons) == a.score
    assert all({"criterion", "points", "max", "detail"} <= set(r) for r in a.reasons)


@pytest.mark.parametrize("kw,score,band", [
    (dict(), 15, "COLD"),                                                    # product known and deliverable, nothing else
    (dict(decision_maker=True, interest_level="MEDIUM", problems_count=1), 15 + 20 + 10 + 8, "WARM"),
    (dict(decision_maker=True, interest_level="HIGH", problems_count=2, timeline_bucket="SHORT"), 15 + 20 + 20 + 15 + 10, "HOT"),
    (dict(decision_maker=False, interest_level="LOW"), 15 + 3, "COLD"),
])
def test_fit_bands(kw, score, band):
    from admin_api.app.sales import qualification as q
    r = q.score_fit(q.FitInputs(product="POS", **kw))
    assert (r.score, r.band) == (score, band)


@pytest.mark.parametrize("kw,why", [(dict(do_not_contact=True), "Opted out"), (dict(lead_status="NOT_INTERESTED"), "Refused"),
                                    (dict(lead_status="CUSTOMER"), "customer")])
def test_disqualified_leads_score_zero_whatever_else_is_true(kw, why):
    from admin_api.app.sales import qualification as q
    r = q.score_fit(q.FitInputs(product="POS", decision_maker=True, interest_level="HIGH", problems_count=3,
                                timeline_bucket="IMMEDIATE", **kw))
    assert r.score == 0 and r.band == "DISQUALIFIED" and why.lower() in r.reasons[0]["detail"].lower()


def test_unknown_product_gets_no_product_points():
    from admin_api.app.sales import qualification as q
    assert q.score_fit(q.FitInputs(product=None)).score == 0


@pytest.mark.parametrize("text,bucket", [
    ("we need it asap", "IMMEDIATE"), ("hopefully this month", "IMMEDIATE"), ("sometime next quarter", "SHORT"),
    ("in a couple of months", "SHORT"), ("no rush at all", "LONG"), ("maybe next year", "LONG"),
    ("we run a restaurant", "UNKNOWN"), ("", "UNKNOWN"), (None, "UNKNOWN"),
])
def test_detect_timeline(text, bucket):
    from admin_api.app.sales import qualification as q
    assert q.detect_timeline(text)[0] == bucket


def test_merge_newest_value_wins_and_lists_accumulate():
    from admin_api.app.sales import identity
    from admin_api.app.sales import qualification as q

    class Row:
        def __init__(self, t, **kw):
            self.id, self.source, self.call_id = f"r{t}", "CALL", None
            self.created_at = datetime(2026, 12, 1, t, 0, tzinfo=SAST)
            self.product = kw.get("product")
            self.business_type_enc = identity.enc(kw.get("business_type"))
            self.business_description_enc = identity.enc(kw.get("business_description"))
            self.current_system_enc = identity.enc(kw.get("current_system"))
            self.timeline_text_enc = identity.enc(kw.get("timeline_text"))
            self.problems_enc = q.enc_list(kw.get("problems"))
            self.open_questions_enc = q.enc_list(kw.get("open_questions"))
            self.decision_maker = kw.get("decision_maker")
            self.timeline_bucket = kw.get("timeline_bucket", "UNKNOWN")

    rows = [Row(11, current_system="spreadsheet", problems=["slow orders"], decision_maker=False),
            Row(9, product="POS", problems=["slow orders", "stock"], open_questions=["Does it do X?"]),
            Row(12, current_system="Excel", decision_maker=True, timeline_bucket="SHORT")]
    m = q.merge_qualification(rows)
    assert m["current_system"] == "Excel" and m["decision_maker"] is True and m["timeline_bucket"] == "SHORT"
    assert m["product"] == "POS" and m["problems"] == ["slow orders", "stock"]      # oldest first, de-duplicated
    assert m["open_questions"] == ["Does it do X?"]


# ── Inbound calls (mock provider only) ───────────────────────────────────────

async def _inbound(steps, *, recording=False, outage=False):
    c = LeadContext("Unknown caller", None, (), None, None, recording, False, inbound=True)
    eng = MiaEngine(c, lambda: NOW)
    line = MockTelephony(steps=steps, outage=outage)
    stt, tts = get_speech()
    res = await run_call(engine=eng, line=line, stt=stt, tts=tts, booker=FakeBooker(), to_e164="",
                         call_ref="in", max_call_seconds=480, leave_voicemail=False, handover_number=None,
                         is_mobile=True, recorded=recording, clock=lambda: NOW, inbound=True)
    return eng, line, res


async def test_inbound_call_is_answered_not_dialled_and_discloses_ai():
    eng, line, res = await _inbound([Say("We run a small restaurant in Pinetown"), Say("that's all, thanks bye")], recording=True)
    assert line.dialled == []                                   # no outbound call placed
    assert res.dial_status == "ANSWERED" and res.ai_disclosed
    first = mia_lines(res)[0]
    assert "AI assistant" in first and "NextGen Intelligence" in first and "recorded" in first
    assert "ask for a person" in first
    assert "calling because" not in first                       # never claims a reason it rang them
    for text in mia_lines(res):
        assert not PRICE_FIGURE.search(text), text


async def test_inbound_outage_never_speaks():
    _, line, res = await _inbound([Say("hello")], outage=True)
    assert res.outcome == "PROVIDER_ERROR" and line.played == [] and res.transcript == []
