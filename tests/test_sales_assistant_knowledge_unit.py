"""
Area E (product knowledge): the per-product price guard, the knowledge-base claim allowlist in ReplyGuard, and the
KB version / evidence / freshness. Pure unit tests: no database, no network.
No price is approved anywhere: the price tests approve one in a monkeypatched COPY of the knowledge base.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from admin_api.app.sales import knowledge_base as kb
from admin_api.app.sales.conversation import run_call
from admin_api.app.sales.dialogue import LeadContext, MiaEngine, ReplyGuard, TurnResult
from admin_api.app.sales.telephony import MockTelephony, Say, get_speech
from tests.test_sales_assistant_unit import NOW, FakeBooker  # noqa: F401  (shared test doubles)


def check(reply, product=None, **kw):
    return ReplyGuard.check(reply, is_opening=False, booking_confirmed=kw.pop("confirmed", False), product=product)


# ── Per-product price guard ──────────────────────────────────────────────────

@pytest.fixture
def pos_price_approved(monkeypatch):
    """A test-only copy of the KB in which ONLY the POS price is approved (the owner has approved none)."""
    prods = dict(kb.PRODUCTS)
    prods["POS"] = dataclasses.replace(prods["POS"], approved_price="R799 per month")
    monkeypatch.setattr(kb, "PRODUCTS", prods)
    return prods


def test_no_price_is_approved_in_the_real_knowledge_base():
    assert all(p.approved_price is None for p in kb.PRODUCTS.values())
    for product in (None, "POS", "PROPERTY"):
        assert "UNAPPROVED_PRICE" in check("It is R799 per month.", product)


def test_an_approved_price_is_allowed_only_for_its_own_product(pos_price_approved):
    assert check("The restaurant system is R799 per month.", "POS") == []
    assert "UNAPPROVED_PRICE" in check("The restaurant system is R799 per month.", "PROPERTY")      # same words, other product's call
    assert "UNAPPROVED_PRICE" in check("It is R799 per month.", None)                                 # no product in focus
    assert "UNAPPROVED_PRICE" in check("It is R799 per month.", "FLEET")


def test_one_approved_price_never_unlocks_a_different_figure(pos_price_approved):
    assert "UNAPPROVED_PRICE" in check("The restaurant system is R899 per month.", "POS")
    assert "UNAPPROVED_PRICE" in check("It is R799 per month, or R1 500 once-off.", "POS")
    assert check("It is R 799 per month.", "POS") == []                                               # formatting does not matter


def test_an_approved_price_does_not_travel_to_another_product_named_in_the_same_reply(pos_price_approved):
    assert "UNAPPROVED_PRICE" in check("The restaurant system is R799 per month and Proplyst is the same.", "POS")
    assert "UNAPPROVED_PRICE" in check("It is R799 per month for the restaurant system, and fleet is R799 per month too.", "POS")


async def test_run_call_blocks_a_figure_quoted_for_the_wrong_product(pos_price_approved):
    class PriceyEngine(MiaEngine):
        def handle(self, tr):
            self.s.ended, self.s.outcome = True, "INTERESTED"
            return TurnResult("It is R799 per month.", end_call=True)

    ctx = LeadContext("Synthetic Test Co", None, ("PROPERTY",), None, "EXPRESS_CONSENT", False, False)
    eng = PriceyEngine(ctx, lambda: NOW)
    assert eng.s.product == "PROPERTY"
    line = MockTelephony(steps=[Say("hello")])
    stt, tts = get_speech()
    res = await run_call(engine=eng, line=line, stt=stt, tts=tts, booker=FakeBooker(), to_e164="+27820000001", call_ref="t",
                         max_call_seconds=480, leave_voicemail=False, handover_number=None, is_mobile=True, recorded=False, clock=lambda: NOW)
    assert "UNAPPROVED_PRICE" in res.guard_violations and "R799" not in " ".join(line.played)


# ── Claim allowlist ──────────────────────────────────────────────────────────

def test_every_knowledge_base_answer_passes_its_own_allowlist():
    """Mia only ever says what the KB says, so the guard must never fire on the KB's own wording."""
    for key, p in kb.PRODUCTS.items():
        for cap in p.capabilities:
            reply = kb.describe_capability(cap)
            assert kb.claim_violations(reply, key) == [], (key, cap.key, reply)
        for text in (f"Our {p.name} is {p.one_liner}.", p.pitch, *p.limitations):
            assert kb.claim_violations(text, key) == [], (key, text)
        for q in p.discovery_questions:
            assert kb.claim_violations(q, key) == []


@pytest.mark.parametrize("reply,product", [
    ("Yes, it has a Xero integration.", "POS"),                       # built but not released
    ("It can take orders on a self-order kiosk.", "POS"),
    ("Yes, we do multiple branches and franchise reporting.", "POS"),
    ("It supports AI phone ordering.", "POS"),                         # in development
    ("It handles payroll and UIF.", "POS"),                            # not found
    ("It tracks vehicles with GPS.", "FLEET"),                         # planned
    ("It handles fuel cards.", "FLEET"),
    ("Yes, the tender estimating tools are included.", "CONSTRUCTION"),
    ("Proplyst includes smart utility meter billing.", "PROPERTY"),
])
def test_claiming_a_capability_that_is_not_live_is_blocked(reply, product):
    assert "KB_CLAIM_NOT_PERMITTED" in kb.claim_violations(reply, product)
    assert "KB_CLAIM_NOT_PERMITTED" in check(reply, product)


@pytest.mark.parametrize("reply,product", [
    ("It integrates with SAP and Salesforce.", "POS"),
    ("Our software connects to your biometric turnstiles.", "FLEET"),
    ("The system can generate holiday itineraries.", "PROPERTY"),
])
def test_claiming_something_the_knowledge_base_has_never_heard_of_is_blocked(reply, product):
    assert "KB_CLAIM_UNKNOWN" in kb.claim_violations(reply, product)


@pytest.mark.parametrize("reply,product", [
    ("Yes, customers can order from your menu on WhatsApp.", "POS"),                        # live
    ("Not yet: a Xero integration is built and in testing, but it is not available yet.", "POS"),   # honest
    ("No, payroll and UIF are not part of the restaurant system.", "POS"),
    ("It doesn't do fuel cards today.", "FLEET"),
    ("A consultant will confirm the time with you by WhatsApp.", "PROPERTY"),             # channel, not a capability claim
    ("Yes, I'm an AI assistant, not a person, calling for NextGen Intelligence.", None),
    ("Does it handle payroll?", "POS"),                                                    # a question is not a claim
    ("I can note that for the consultant.", "POS"),
    ("That's a good question, and I don't have a verified answer, so I'll note it for the consultant.", "POS"),
])
def test_honest_and_live_wording_is_never_flagged(reply, product):
    assert kb.claim_violations(reply, product) == []


def test_without_a_product_in_focus_only_named_products_are_checked():
    assert kb.claim_violations("Yes, it has a Xero integration.", None) == []          # ambiguous: nothing to resolve against
    assert "KB_CLAIM_NOT_PERMITTED" in kb.claim_violations("Yes, the restaurant till has a Xero integration.", None)


async def test_run_call_replaces_an_unsupported_claim_and_records_it():
    class OverpromisingEngine(MiaEngine):
        def handle(self, tr):
            self.s.ended, self.s.outcome = True, "INTERESTED"
            return TurnResult("Yes, it has a Xero integration and handles payroll.", end_call=True)

    ctx = LeadContext("Synthetic Test Co", None, ("POS",), None, "EXPRESS_CONSENT", False, False)
    eng = OverpromisingEngine(ctx, lambda: NOW)
    line = MockTelephony(steps=[Say("hello")])
    stt, tts = get_speech()
    res = await run_call(engine=eng, line=line, stt=stt, tts=tts, booker=FakeBooker(), to_e164="+27820000001", call_ref="t",
                         max_call_seconds=480, leave_voicemail=False, handover_number=None, is_mobile=True, recorded=False, clock=lambda: NOW)
    assert "KB_CLAIM_NOT_PERMITTED" in res.guard_violations
    assert "Xero" not in " ".join(line.played) and ReplyGuard.SAFE_FALLBACK in line.played


# ── Version, evidence, freshness ─────────────────────────────────────────────

def test_every_product_has_evidence_and_a_verification_date():
    assert set(kb.PRODUCT_EVIDENCE) == set(kb.PRODUCTS)
    for key, ev in kb.PRODUCT_EVIDENCE.items():
        assert ev["repos"] and ev["evidence"].strip() and ev["verified_on"] == kb.KB_VERIFIED_ON, key


def test_the_version_carries_the_verification_date():
    """Bumping KB_VERIFIED_ON without KB_VERSION (or the reverse) is a half-done refresh: refuse it."""
    assert kb.KB_VERSION.startswith(kb.KB_VERIFIED_ON + ".")


def test_freshness_flags_a_stale_knowledge_base():
    verified = datetime.fromisoformat(kb.KB_VERIFIED_ON).replace(tzinfo=timezone.utc)
    fresh = kb.freshness(verified + timedelta(days=kb.KB_REVIEW_EVERY_DAYS))
    stale = kb.freshness(verified + timedelta(days=kb.KB_REVIEW_EVERY_DAYS + 1))
    assert fresh["stale"] is False and stale["stale"] is True and stale["age_days"] == kb.KB_REVIEW_EVERY_DAYS + 1
    assert fresh["next_review_due"] == (verified + timedelta(days=kb.KB_REVIEW_EVERY_DAYS)).date().isoformat()


def test_admin_view_exposes_version_evidence_and_freshness():
    d = kb.as_dict(datetime(2026, 12, 30, tzinfo=timezone.utc))
    assert d["version"] == kb.KB_VERSION and d["freshness"]["stale"] is True
    assert all(p["evidence"] and p["evidence"]["evidence"] for p in d["products"])
    assert all(p["approved_price"] is None for p in d["products"])


# ── Review L4: the price detector is wider ───────────────────────────────────

@pytest.mark.parametrize("reply", [
    "It is ZAR 799.", "That is zar799 a month.", "It costs 799 monthly.", "About 799/month.", "799 per month.", "1 200 a year.",
    "It is five hundred rand.", "Seven hundred and ninety-nine rand a month.", "Two thousand rands.", "R799.", "about 500 rand",
])
def test_price_detector_catches_the_common_ways_to_say_a_price(reply):
    assert "UNAPPROVED_PRICE" in check(reply, "POS"), reply


@pytest.mark.parametrize("reply", [
    "How about Tuesday at 10 pm?", "Thursday, 3 December at 2:30 pm.", "A 30-minute online demonstration.", "weekdays between 9 and 5",
    "We run on a monthly basis.", "Our brand is trusted.", "One moment please.", "I have two minutes of your time",
])
def test_price_detector_does_not_fire_on_times_and_ordinary_words(reply):
    assert "UNAPPROVED_PRICE" not in check(reply, "POS"), reply
