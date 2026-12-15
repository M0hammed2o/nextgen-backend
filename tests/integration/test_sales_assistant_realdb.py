"""
Real-Postgres integration tests for the internal AI sales assistant (Mia).

Run against the dedicated disposable test database only (tests/integration/_env.py
refuses anything else). Every test starts from empty sales_* tables and a reset
settings row, and cleans up after itself. Simulation clock: Tuesday
2026-12-01 10:00 SAST unless a test says otherwise.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError

from admin_api.app.sales import compliance, identity, service
from admin_api.app.sales import calendar as cal
from backend.app.core.config import get_settings
from backend.app.core import crypto
from backend.app.core.errors import AppError
from backend.app.core.security import create_admin_access_token
from shared.models.admin import AdminUser
from shared.models.ai_emails import AiEmailLead
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesCalendarBlock,
    SalesCall,
    SalesCampaign,
    SalesCampaignLead,
    SalesConsentRecord,
    SalesLead,
    SalesPreparedMessage,
    SalesSettings,
    SalesSuppression,
)
from tests.integration._db import get_session_factory

SAST = ZoneInfo("Africa/Johannesburg")


def _next_clean_tuesday(start: datetime) -> datetime:
    """BUG-0294: a deterministic Tuesday 10:00 SAST at least 7 days after `start`, with no
    SA public holiday from that Tuesday through the following Monday. Tests offset T0 by up
    to +11 days and assume Tue=weekday, Sat=half day, so two whole weeks must be holiday-free.
    Derived from the real clock because rows are stamped by the database's now()."""
    d = (start + timedelta(days=7)).date()
    while True:
        if d.weekday() == 1:
            week = {d + timedelta(days=i) for i in range(14)}
            hols = set().union(*(compliance.sa_public_holidays(y) for y in {x.year for x in week}))
            if not week & hols:
                return datetime(d.year, d.month, d.day, 10, 0, tzinfo=SAST)
        d += timedelta(days=1)


T0 = _next_clean_tuesday(datetime.now(SAST))


def at(days: int, hour: int, minute: int = 0) -> datetime:
    """Local SAST wall-clock time `days` after T0's date (T0 is a Tuesday; +1 = Wednesday ...)."""
    d = T0.date() + timedelta(days=days)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=SAST)
# Consent is evidence of something that already happened: always in real past time.
PAST = datetime.now(SAST) - timedelta(days=3)
EXPIRES = PAST + timedelta(days=300)    # every consent now carries an expiry (<= 365 days from when it was obtained)
SALES_TABLES = ["sales_qualifications", "sales_prepared_messages", "sales_appointments", "sales_calendar_blocks", "sales_calls",
                "sales_campaign_leads", "sales_campaigns", "sales_consent_records", "sales_suppressions", "sales_leads"]


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "integration-test-lookup-key-0123456789abcdef")
    monkeypatch.setenv("SALES_ASSISTANT_ENABLED", "true")
    get_settings.cache_clear()
    crypto._fernet.cache_clear()
    yield
    get_settings.cache_clear()
    crypto._fernet.cache_clear()


async def _reset(db):
    for t in SALES_TABLES:   # children first; DELETE is far cheaper than TRUNCATE for tiny tables
        await db.execute(text(f"DELETE FROM {t}"))
    await db.execute(delete(AuditEvent).where(AuditEvent.action.like("sales.%")))
    await db.execute(delete(AiEmailLead).where(AiEmailLead.business_name.like("SalesIT %")))
    await db.execute(delete(AdminUser).where(AdminUser.email.like("sales-it-%")))
    await db.execute(update(SalesSettings).where(SalesSettings.id == 1).values(
        emergency_stop=False, emergency_stop_at=None, emergency_stop_by=None, emergency_stop_reason=None, calling_window={},
        public_holidays=[], daily_call_cap=100, monthly_budget_cap_cents=100000, max_call_seconds=480,
        transcript_retention_days=90, unconsented_lead_retention_days=365, recording_enabled=False, leave_voicemail=False,
        follow_up_rules={}, cost_profile="twilio_deepgram_azure_mini"))
    await db.commit()


@pytest.fixture
async def clean(db):
    await _reset(db)
    yield
    await db.rollback()
    await _reset(db)


async def _admin(db, role="SUPER_ADMIN") -> AdminUser:
    a = AdminUser(email=f"sales-it-{uuid.uuid4().hex[:8]}@example.test", password_hash="x", display_name="Sales IT", role=role)
    db.add(a)
    await db.commit()
    return a


_n = 0


async def _verify(db, rec):
    """Four-eyes: a consent is verified by a DIFFERENT admin than the one who recorded it."""
    verifier = await _admin(db)
    await service.verify_consent(db, rec, verifier.id)
    return verifier


async def _lead(db, actor=None, *, consent=True, verify=True, synthetic=True, products=("POS",), phone=None, **kw) -> SalesLead:
    global _n
    _n += 1
    data = {"business_name": kw.pop("business_name", f"SalesIT Synthetic {_n} {uuid.uuid4().hex[:4]}"),
            "phone": phone or f"+2782{uuid.uuid4().int % 10**7:07d}", "products_of_interest": list(products),
            "city": "Durban", **kw}
    # is_synthetic is server-side: synthetic leads come only from the seeding path (create_synthetic_lead).
    lead = await (service.create_synthetic_lead if synthetic else service.create_lead)(db, data, actor)
    if consent:
        rec = await service.add_consent(db, lead, {"channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                                   "evidence_reference": f"form-{_n}", "obtained_at": PAST,
                                                   "expires_at": EXPIRES}, actor)
        if verify:
            await _verify(db, rec)
    await db.commit()
    return lead


async def _call(db, lead, persona, *, at=T0, campaign=None, calendar="MOCK", fails=False, actor=None):
    lead = await service.get_lead(db, lead.id, for_update=True)
    c = await service.place_simulated_call(db, lead, actor=actor, persona_key=persona, campaign=campaign, now=at,
                                           calendar_name=calendar, calendar_fails=fails)
    await db.commit()
    return c


# ── CRM ──────────────────────────────────────────────────────────────────────

async def test_create_lead_encrypts_contact_data_and_dedupes(db, clean):
    lead = await _lead(db, consent=False, phone="031 555 0101", contact_name="Thandi Test",
                       contact_provenance="Business card at a trade show", email="Owner@Example.test")
    raw = (await db.execute(text("SELECT phone_enc, email_enc, contact_name_enc, phone_hash FROM sales_leads WHERE id=:i"),
                            {"i": lead.id})).one()
    assert all(v.startswith("enc1:") for v in raw[:3])
    assert "555" not in raw[0] and len(raw[3]) == 64
    assert identity.dec(raw[0]) == "+27315550101" and identity.dec(raw[1]) == "owner@example.test"
    name = lead.business_name
    with pytest.raises(AppError) as e:
        await service.create_lead(db, {"business_name": "Other name", "phone": "+27 31 555 0101"}, None)
    assert e.value.code == "DUPLICATE_LEAD" and e.value.details["match"] == "telephone number"
    await db.rollback()
    with pytest.raises(AppError) as e2:
        await service.create_lead(db, {"business_name": name.upper() + " (Pty) Ltd", "city": "durban"}, None)
    assert e2.value.details["match"] == "business name and city"


async def test_contact_name_requires_provenance(db, clean):
    with pytest.raises(AppError) as e:
        await service.create_lead(db, {"business_name": "SalesIT NoProv", "contact_name": "Someone"}, None)
    assert e.value.code == "PROVENANCE_REQUIRED"


async def test_csv_import_dry_run_then_confirm(db, clean):
    existing = await _lead(db, consent=False, phone="+27825550001")
    existing_id = existing.id
    csv_text = ("Business Name,Phone,City,Industry,Products,Contact Name,How Obtained\n"
                "SalesIT Pizza Place,082 555 0002,Durban,Restaurant,POS,,\n"
                "SalesIT Pizza Place,082 555 0002,Durban,Restaurant,POS,,\n"            # duplicate in file
                f"SalesIT Dup Of Existing,082 555 0001,Durban,Retail,INVENTORY,,\n"     # duplicate in CRM
                "SalesIT Bad Phone,12,Durban,Retail,,,\n"                               # rejected
                ",082 555 0003,Durban,,,,\n"                                            # rejected: no name
                "SalesIT Named,082 555 0004,Durban,Fleet,FLEET,Jo Test,\n"              # rejected: no provenance
                "SalesIT Agency,031 555 0005,Umhlanga,Property,PROPERTY,,\n")
    preview = await service.import_csv(db, csv_text.encode(), None, dry_run=True)
    await db.rollback()
    assert (preview["valid"], preview["duplicates"], preview["rejected"], preview["created"]) == (2, 2, 3, 0)
    assert (await db.execute(select(func.count(SalesLead.id)))).scalar_one() == 1
    done = await service.import_csv(db, csv_text.encode(), None, dry_run=False)
    await db.commit()
    assert done["created"] == 2
    new = (await db.execute(select(SalesLead).where(SalesLead.id != existing_id))).scalars().all()
    assert {l.status for l in new} == {"NEW"} and all(l.source == "CSV_IMPORT" for l in new)
    # CHANGED (0088): an import used to create synthetic leads when `synthetic=True` was passed; imports are now always real
    assert not any(l.is_synthetic for l in new)


# ── Eligibility (fail-closed) ────────────────────────────────────────────────

async def test_eligibility_requires_verified_unexpired_voice_consent(db, clean):
    st = await compliance.get_settings_row(db)
    lead = await _lead(db, consent=False)
    assert (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes == ["NO_LAWFUL_BASIS"]
    rec = await service.add_consent(db, lead, {"channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "EMAIL",
                                               "evidence_reference": "msg-1", "obtained_at": PAST, "expires_at": EXPIRES}, None)
    assert (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes == ["CONSENT_UNVERIFIED"]
    await _verify(db, rec)
    el = await compliance.check_eligibility(db, lead, now=T0, settings=st)
    assert el.eligible and el.consent_id == rec.id and lead.status == "CONTACT_PERMITTED"
    rec.expires_at = T0 - timedelta(minutes=1)
    await db.flush()
    assert "NO_LAWFUL_BASIS" in (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes
    rec.expires_at = EXPIRES          # (CHANGED 0088: a NULL expiry is no longer storable; use a valid one)
    await db.flush()
    await service.withdraw_consent(db, rec, "asked", None)
    assert "NO_LAWFUL_BASIS" in (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes
    assert lead.status == "CONTACT_NOT_PERMITTED"


async def test_whatsapp_or_email_consent_does_not_permit_calls(db, clean):
    st = await compliance.get_settings_row(db)
    lead = await _lead(db, consent=False)
    rec = await service.add_consent(db, lead, {"channel": "EMAIL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                               "evidence_reference": "f", "expires_at": EXPIRES + timedelta(days=60)}, None)
    await _verify(db, rec)
    assert "NO_LAWFUL_BASIS" in (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes


@pytest.mark.parametrize("when,code", [
    (datetime(2026, 12, 6, 10, 0, tzinfo=SAST), "OUTSIDE_CALLING_HOURS"),    # Sunday
    (datetime(2026, 12, 16, 10, 0, tzinfo=SAST), "OUTSIDE_CALLING_HOURS"),   # public holiday
    (datetime(2026, 12, 1, 7, 59, tzinfo=SAST), "OUTSIDE_CALLING_HOURS"),
])
async def test_calls_outside_permitted_hours_are_blocked(db, clean, when, code):
    lead = await _lead(db)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=when)
    assert call.status == "BLOCKED" and code in call.blocked_codes
    assert (await db.execute(select(func.count(SalesAppointment.id)))).scalar_one() == 0


async def test_real_leads_cannot_be_called_in_simulation(db, clean):
    lead = await _lead(db, synthetic=False)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    assert call.status == "BLOCKED" and call.blocked_codes == ["REAL_LEAD_IN_SIMULATION"]
    await db.refresh(lead)
    assert lead.call_attempts == 0 and lead.status == "CONTACT_PERMITTED"


# ── End-to-end simulated calls and CRM updates ───────────────────────────────

async def test_interested_owner_books_a_confirmed_demo_and_crm_updates(db, clean):
    rep = await _admin(db)
    lead = await _lead(db, rep.id, assigned_admin_user_id=rep.id)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", actor=rep.id)
    await db.refresh(lead)
    assert call.status == "COMPLETED" and call.outcome == "DEMO_CONFIRMED" and call.detected_product == "POS"
    assert call.ai_disclosed and call.cost_basis == "ESTIMATED" and call.cost_total_cents > 0
    assert call.transcript_enc.startswith("enc1:") and "burger" not in call.transcript_enc
    assert call.transcript_purge_after == T0 + timedelta(days=90)
    appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalar_one()
    assert appt.status == "CONFIRMED" and appt.calendar_event_id.startswith("mock-evt-")
    assert appt.start_at == at(7, 10, 0)      # "Tuesday" said on a Tuesday = next week
    assert appt.assigned_admin_user_id == rep.id and appt.demo_type == "POS" and appt.contact_method == "EMAIL"
    assert (lead.status, lead.interest_level, lead.call_attempts, lead.demo_requested) == ("DEMO_CONFIRMED", "HIGH", 1, True)
    msg = (await db.execute(select(SalesPreparedMessage).where(SalesPreparedMessage.lead_id == lead.id))).scalar_one()
    assert msg.purpose == "CONFIRMATION" and msg.status == "BLOCKED_NOT_AUTHORISED"   # no e-mail consent on file
    audit = (await db.execute(select(AuditEvent).where(AuditEvent.action == "sales.call.completed"))).scalar_one()
    assert lead.phone_last4 not in json.dumps(audit.diff_json)


@pytest.mark.parametrize("persona,product", [
    ("PROPERTY_MANAGER", "PROPERTY"), ("CONSTRUCTION_FIRM", "CONSTRUCTION"),
    ("FLEET_OPERATOR_GPS", "FLEET"), ("RETAIL_INVENTORY", "INVENTORY"),
])
async def test_each_product_is_identified_and_booked(db, clean, persona, product):
    lead = await _lead(db, products=())
    call = await _call(db, lead, persona)
    await db.refresh(lead)
    assert call.outcome == "DEMO_CONFIRMED" and call.detected_product == product and product in lead.products_of_interest


async def test_prepared_message_is_a_draft_only_with_verified_channel_permission(db, clean):
    lead = await _lead(db)
    rec = await service.add_consent(db, lead, {"channel": "EMAIL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                               "evidence_reference": "f-email", "expires_at": EXPIRES + timedelta(days=60)}, None)
    await _verify(db, rec)
    await db.commit()
    await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    msg = (await db.execute(select(SalesPreparedMessage).where(SalesPreparedMessage.lead_id == lead.id))).scalar_one()
    assert msg.status == "DRAFT" and msg.channel == "EMAIL" and "STOP" in msg.body


async def test_no_calendar_connected_saves_a_pending_request_not_a_booking(db, clean):
    lead = await _lead(db)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", calendar="NONE")
    await db.refresh(lead)
    appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalar_one()
    assert call.outcome == "DEMO_REQUESTED" and appt.status == "PENDING_REQUEST" and appt.calendar_event_id is None
    assert lead.status == "DEMO_REQUESTED"
    said = json.loads(identity.dec(call.transcript_enc))
    assert any("not confirmed yet" in t["text"] for t in said if t["speaker"] == "MIA")
    assert not any("You're booked" in t["text"] for t in said)


@pytest.mark.parametrize("calendar", ["GOOGLE", "MICROSOFT"])
async def test_unconnected_google_and_microsoft_never_confirm(db, clean, calendar):
    lead = await _lead(db)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", calendar=calendar)
    appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalar_one()
    assert call.outcome == "DEMO_REQUESTED" and appt.status == "PENDING_REQUEST"


async def test_calendar_failure_during_booking_stays_pending(db, clean):
    lead = await _lead(db)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", fails=True)
    appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalar_one()
    assert call.outcome == "DEMO_REQUESTED" and appt.status == "PENDING_REQUEST" and "did not accept" in appt.status_reason


async def test_db_refuses_a_confirmed_appointment_without_a_calendar_event(db, clean):
    lead = await _lead(db)
    db.add(SalesAppointment(lead_id=lead.id, demo_type="POS", start_at=T0 + timedelta(days=2),
                            end_at=T0 + timedelta(days=2, minutes=30), status="CONFIRMED", calendar_provider="MOCK"))
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()


async def test_calendar_conflict_offers_alternatives_and_books_one(db, clean):
    rep = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=rep.id)
    busy_start = at(7, 10, 0)
    db.add(SalesCalendarBlock(admin_user_id=rep.id, start_at=busy_start, end_at=busy_start + timedelta(hours=1), label="busy"))
    await db.commit()
    call = await _call(db, lead, "CALENDAR_CONFLICT")
    appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalar_one()
    assert call.outcome == "DEMO_CONFIRMED" and appt.start_at == busy_start + timedelta(hours=1)


async def test_two_leads_cannot_book_the_same_rep_slot(db, clean):
    rep = await _admin(db)
    a = await _lead(db, assigned_admin_user_id=rep.id)
    b = await _lead(db, assigned_admin_user_id=rep.id)
    await _call(db, a, "INTERESTED_RESTAURANT_OWNER")
    # The second prospect asks for the same Tuesday 10:00 slot and takes the offered alternative.
    second = await _call(db, b, "CALENDAR_CONFLICT")
    rows = (await db.execute(select(SalesAppointment.start_at).where(SalesAppointment.assigned_admin_user_id == rep.id))).scalars().all()
    assert second.outcome == "DEMO_CONFIRMED"
    assert len(rows) == 2 and len(set(rows)) == 2


async def test_a_prospect_who_cannot_take_an_alternative_is_not_double_booked(db, clean):
    rep = await _admin(db)
    a = await _lead(db, assigned_admin_user_id=rep.id)
    b = await _lead(db, assigned_admin_user_id=rep.id)
    await _call(db, a, "INTERESTED_RESTAURANT_OWNER")
    second = await _call(db, b, "INTERESTED_RESTAURANT_OWNER")
    rows = (await db.execute(select(SalesAppointment.start_at).where(SalesAppointment.assigned_admin_user_id == rep.id))).scalars().all()
    assert len(rows) == 1 and second.outcome != "DEMO_CONFIRMED"


async def test_emergency_stop_catches_a_campaign_activated_in_the_same_transaction(db, clean):
    c = await service.create_campaign(db, {"name": "SalesIT same-tx"}, None)
    await service.transition_campaign(db, c, "start", None, None)      # not flushed yet
    await service.set_emergency_stop(db, True, "drill", None)
    await db.commit()
    await db.refresh(c)
    assert c.status == "PAUSED"


async def test_opt_out_suppresses_and_survives_erasure(db, clean):
    lead = await _lead(db, phone="+27825551234")
    call = await _call(db, lead, "OPT_OUT")
    await db.refresh(lead)
    assert call.outcome == "OPTED_OUT" and lead.do_not_contact and lead.status == "DO_NOT_CONTACT"
    sup = (await db.execute(select(SalesSuppression))).scalar_one()
    assert sup.reason == "OPT_OUT_ON_CALL" and sup.source_call_id == call.id and sup.phone_hash == lead.phone_hash
    consents = (await db.execute(select(SalesConsentRecord.status).where(SalesConsentRecord.lead_id == lead.id))).scalars().all()
    assert consents == ["WITHDRAWN"]
    again = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=T0 + timedelta(days=10))
    assert again.status == "BLOCKED" and {"DO_NOT_CONTACT", "SUPPRESSED"} <= set(again.blocked_codes)
    with pytest.raises(AppError):
        await service.update_lead(db, lead, {"status": "NEW"}, None)
    await db.rollback()
    # Erasure removes the lead and its data, but the number stays suppressed.
    lead = await service.get_lead(db, lead.id, for_update=True)
    await service.erase_lead(db, lead, None)
    await db.commit()
    assert (await db.execute(select(func.count(SalesCall.id)))).scalar_one() == 0
    reborn = await _lead(db, phone="0825551234")
    blocked = await _call(db, reborn, "INTERESTED_RESTAURANT_OWNER")
    assert "SUPPRESSED" in blocked.blocked_codes


async def test_opt_out_recorded_in_the_email_outreach_tool_also_blocks_calls(db, clean):
    lead = await _lead(db, phone="+27825559876")
    db.add(AiEmailLead(business_name="SalesIT Email Side", phone="0825559876", do_not_contact=True))
    await db.commit()
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    assert call.status == "BLOCKED" and "SUPPRESSED_OTHER_CHANNEL" in call.blocked_codes


async def test_wrong_number_and_manual_suppression(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "WRONG_NUMBER")
    await db.refresh(lead)
    assert lead.do_not_contact and lead.do_not_contact_reason == "WRONG_NUMBER"
    other = await _lead(db, phone="+27825550777")
    hits = await service.add_suppression(db, phone="082 555 0777", email=None, reason="OPT_OUT_REQUEST", note="emailed", actor=None)
    await db.commit()
    await db.refresh(other)
    assert hits == 1 and other.do_not_contact


async def test_not_interested_is_never_called_again(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "NOT_INTERESTED")
    again = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=T0 + timedelta(days=30))
    assert again.status == "BLOCKED" and "LEAD_NOT_INTERESTED" in again.blocked_codes


async def test_no_answer_retries_are_spaced_and_capped(db, clean):
    lead = await _lead(db)
    c1 = await _call(db, lead, "NO_ANSWER")
    assert c1.outcome == "NO_ANSWER" and c1.billable_seconds == 0
    soon = await _call(db, lead, "NO_ANSWER", at=T0 + timedelta(hours=24))
    assert soon.status == "BLOCKED" and soon.blocked_codes == ["TOO_SOON_SINCE_LAST_ATTEMPT"]
    await _call(db, lead, "VOICEMAIL", at=T0 + timedelta(days=3, minutes=1))
    await _call(db, lead, "BUSY_LINE", at=T0 + timedelta(days=6, minutes=2))
    await db.refresh(lead)
    assert lead.call_attempts == 3
    fourth = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=T0 + timedelta(days=13))
    assert "MAX_ATTEMPTS_REACHED" in fourth.blocked_codes


async def test_callback_is_honoured_at_the_requested_time_only(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "BUSY_CALLBACK")
    await db.refresh(lead)
    assert lead.status == "REQUESTED_CALLBACK" and lead.callback_at == at(2, 9, 0)
    early = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=at(1, 10, 0))
    assert "CALLBACK_NOT_DUE" in early.blocked_codes
    # CHANGED (0088, BUG-0252): a callback is an attempt like any other, so it also respects the minimum gap between
    # attempts (default 72 h). Due at 09:05 on 3 Dec is only ~47 h after the 1 Dec call: held back until the gap has passed.
    due = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=at(2, 9, 5))
    assert due.status == "BLOCKED" and "TOO_SOON_SINCE_LAST_ATTEMPT" in due.blocked_codes and "CALLBACK_NOT_DUE" not in due.blocked_codes
    ok = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=at(3, 10, 5))
    assert ok.status == "COMPLETED"


@pytest.mark.parametrize("persona,outcome,status", [
    ("RECEPTIONIST_NO_SALES", "GATEKEEPER_NO_ACCESS", "ATTEMPTED"),
    ("DISCONNECT", "DISCONNECTED", "ATTEMPTED"),
    ("MISHEARD_REPEATEDLY", "UNCLEAR", "ATTEMPTED"),
    ("HUMAN_REQUEST", "HANDOVER_REQUESTED", "REQUESTED_CALLBACK"),
    ("EMAIL_INSTEAD", "INTERESTED", "INTERESTED"),
    ("VOICEMAIL", "VOICEMAIL", "VOICEMAIL"),
])
async def test_outcomes_map_to_lead_status(db, clean, persona, outcome, status):
    lead = await _lead(db)
    call = await _call(db, lead, persona)
    await db.refresh(lead)
    assert (call.outcome, lead.status) == (outcome, status)


async def test_provider_outage_records_no_attempt_and_no_cost(db, clean):
    lead = await _lead(db)
    call = await _call(db, lead, "PROVIDER_OUTAGE")
    await db.refresh(lead)
    assert call.status == "FAILED" and call.outcome == "PROVIDER_ERROR" and call.cost_total_cents == 0
    assert lead.call_attempts == 0 and lead.status == "CONTACT_PERMITTED"


# ── Concurrency ──────────────────────────────────────────────────────────────

async def test_partial_unique_index_allows_one_active_call_per_lead(db, clean):
    lead = await _lead(db)
    f = get_session_factory()
    async with f() as s1, f() as s2:
        s1.add(SalesCall(lead_id=lead.id, status="DIALING"))
        await s1.flush()
        s2.add(SalesCall(lead_id=lead.id, status="DIALING"))
        flush2 = asyncio.create_task(s2.flush())
        await asyncio.sleep(0.3)
        await s1.commit()
        with pytest.raises(IntegrityError):
            await flush2
        await s2.rollback()
        await s1.execute(delete(SalesCall).where(SalesCall.lead_id == lead.id))
        await s1.commit()


async def test_a_lead_with_an_active_call_is_not_dialled_again(db, clean):
    lead = await _lead(db)
    db.add(SalesCall(lead_id=lead.id, status="IN_PROGRESS", started_at=T0))
    await db.commit()
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    assert call.status == "BLOCKED" and "CALL_IN_PROGRESS" in call.blocked_codes


async def test_concurrent_simulated_calls_on_one_lead_dial_once(db, clean):
    lead = await _lead(db)
    f = get_session_factory()

    async def one():
        async with f() as s:
            l = await service.get_lead(s, lead.id, for_update=True)
            c = await service.place_simulated_call(s, l, actor=None, persona_key="INTERESTED_RESTAURANT_OWNER", now=T0)
            await s.commit()
            return c.status

    results = await asyncio.gather(one(), one())
    assert sorted(results) == ["BLOCKED", "COMPLETED"]
    assert (await db.execute(select(func.count(SalesAppointment.id)))).scalar_one() == 1


# ── Caps, emergency stop, campaigns ──────────────────────────────────────────

async def test_daily_cap_blocks_and_auto_pauses_the_campaign(db, clean):
    await service.update_settings(db, {"daily_call_cap": 1}, None)
    leads = [await _lead(db) for _ in range(3)]
    c = await service.create_campaign(db, {"name": "SalesIT cap"}, None)
    await service.add_campaign_leads(db, c, [l.id for l in leads], None, T0)
    await service.transition_campaign(db, c, "start", None, None)
    await db.commit()
    res = await service.run_campaign_batch(db, c, actor=None, limit=10, now=T0)
    await db.commit()
    assert res["called"] == 1 and res["blocked"] == 1 and c.status == "PAUSED" and "cap" in c.paused_reason.lower()
    assert res["calls"][1]["codes"] == ["DAILY_CALL_CAP_REACHED"]
    queued = (await db.execute(select(func.count()).where(SalesCampaignLead.status == "QUEUED"))).scalar_one()
    assert queued == 2   # a cap is temporary: the leads stay queued


async def test_budget_caps_block_calls(db, clean):
    await service.update_settings(db, {"monthly_budget_cap_cents": 1}, None)
    lead = await _lead(db)
    first = await _call(db, lead, "NOT_INTERESTED")
    assert first.status == "COMPLETED" and first.cost_total_cents >= 1
    other = await _lead(db)
    blocked = await _call(db, other, "INTERESTED_RESTAURANT_OWNER")
    assert blocked.outcome == "BLOCKED_CAP" and "MONTHLY_BUDGET_REACHED" in blocked.blocked_codes


async def test_emergency_stop_halts_everything(db, clean):
    lead = await _lead(db)
    c = await service.create_campaign(db, {"name": "SalesIT stop"}, None)
    await service.add_campaign_leads(db, c, [lead.id], None, T0)
    await service.transition_campaign(db, c, "start", None, None)
    await service.set_emergency_stop(db, True, "test", None)
    await db.commit()
    await db.refresh(c)
    assert c.status == "PAUSED" and c.paused_reason == "Emergency stop"
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    assert call.outcome == "BLOCKED_STOPPED"
    with pytest.raises(AppError) as e:
        await service.transition_campaign(db, c, "resume", None, None)
    assert e.value.code == "EMERGENCY_STOP_ACTIVE"
    await service.set_emergency_stop(db, False, None, None)
    await service.transition_campaign(db, c, "resume", None, None)
    assert c.status == "ACTIVE"


async def test_campaign_lifecycle_skips_ineligible_leads(db, clean):
    good = await _lead(db)
    no_consent = await _lead(db, consent=False)
    real = await _lead(db, synthetic=False)
    c = await service.create_campaign(db, {"name": "SalesIT run", "product_focus": "POS"}, None)
    res = await service.add_campaign_leads(db, c, [good.id, no_consent.id, real.id], None, T0)
    assert res["added"] == 1 and {tuple(s["codes"]) for s in res["skipped"]} == {("NO_LAWFUL_BASIS",), ("REAL_LEAD_IN_SIMULATION",)}
    with pytest.raises(AppError):
        await service.run_campaign_batch(db, c, actor=None, limit=5, now=T0)
    await service.transition_campaign(db, c, "start", None, None)
    run = await service.run_campaign_batch(db, c, actor=None, limit=5, now=T0)
    await db.commit()
    await db.refresh(c)
    assert run["called"] == 1 and c.spent_cents > 0
    cl = (await db.execute(select(SalesCampaignLead).where(SalesCampaignLead.campaign_id == c.id))).scalar_one()
    assert cl.status == "DONE" and cl.attempts == 1


async def test_live_campaigns_are_refused_by_service_and_by_the_database(db, clean):
    with pytest.raises(AppError) as e:
        await service.create_campaign(db, {"name": "x", "mode": "LIVE"}, None)
    assert e.value.code == "LIVE_MODE_NOT_AVAILABLE"
    db.add(SalesCampaign(name="direct", mode="LIVE"))
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()
    lead = await _lead(db)
    db.add(SalesCall(lead_id=lead.id, mode="LIVE", status="COMPLETED"))
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()


async def test_settings_cannot_widen_the_calling_window_or_loosen_follow_up(db, clean):
    with pytest.raises(AppError) as e:
        await service.update_settings(db, {"calling_window": {"weekday": ["07:00", "21:00"]}}, None)
    assert e.value.code == "INVALID_CALLING_WINDOW"
    with pytest.raises(AppError) as e2:
        await service.update_settings(db, {"follow_up_rules": {"max_attempts_total": 5}}, None)
    assert e2.value.code == "RULES_TOO_AGGRESSIVE"
    with pytest.raises(AppError):
        await service.update_settings(db, {"max_call_seconds": 5000}, None)


# ── Appointments ─────────────────────────────────────────────────────────────

async def test_reschedule_cancel_and_confirm_pending(db, clean):
    rep = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=rep.id)
    now = T0
    appt, status = await service.book_appointment(db, lead=lead, call_id=None, rep_id=rep.id, start=T0 + timedelta(days=1),
                                                  minutes=30, demo_type="POS", meeting_format="VIDEO", contact_method="EMAIL",
                                                  calendar=cal.get_calendar("NONE"), actor=rep.id, now=now)
    assert status == "PENDING_REQUEST"
    with pytest.raises(AppError) as e:
        await service.change_appointment(db, appt, "confirm", actor=rep.id, now=now, calendar_name="NONE")
    assert e.value.code == "CALENDAR_NOT_CONNECTED"
    await service.change_appointment(db, appt, "confirm", actor=rep.id, now=now, calendar_name="MOCK")
    assert appt.status == "CONFIRMED" and appt.calendar_event_id
    new = await service.change_appointment(db, appt, "reschedule", actor=rep.id, now=now, new_start=T0 + timedelta(days=2))
    assert appt.status == "RESCHEDULED" and new.status == "CONFIRMED" and new.rescheduled_from_id == appt.id
    with pytest.raises(AppError):
        await service.change_appointment(db, appt, "cancel", actor=rep.id, now=now)
    await service.change_appointment(db, new, "cancel", actor=rep.id, now=now, reason="prospect asked")
    assert new.status == "CANCELLED" and lead.status == "INTERESTED"
    purposes = (await db.execute(select(SalesPreparedMessage.purpose).where(SalesPreparedMessage.lead_id == lead.id))).scalars().all()
    assert set(purposes) >= {"FOLLOW_UP", "CONFIRMATION", "RESCHEDULE", "CANCELLATION"}


async def test_booking_refuses_weekends_and_conflicts(db, clean):
    rep = await _admin(db)
    lead = await _lead(db)
    for start in (at(4, 10, 0), at(1, 18, 0)):
        with pytest.raises(AppError) as e:
            await service.book_appointment(db, lead=lead, call_id=None, rep_id=rep.id, start=start, minutes=30, demo_type="POS",
                                           meeting_format="VIDEO", contact_method=None, calendar=cal.get_calendar("MOCK"),
                                           actor=None, now=T0)
        assert e.value.code == "SLOT_UNAVAILABLE"
    await service.book_appointment(db, lead=lead, call_id=None, rep_id=rep.id, start=T0 + timedelta(days=1), minutes=30,
                                   demo_type="POS", meeting_format="VIDEO", contact_method=None, calendar=cal.get_calendar("MOCK"),
                                   actor=None, now=T0)
    with pytest.raises(AppError):
        await service.book_appointment(db, lead=lead, call_id=None, rep_id=rep.id, start=T0 + timedelta(days=1, minutes=15),
                                       minutes=30, demo_type="POS", meeting_format="VIDEO", contact_method=None,
                                       calendar=cal.get_calendar("MOCK"), actor=None, now=T0)


# ── Review, dashboard, retention ─────────────────────────────────────────────

async def test_disputed_outcome_review_can_correct_to_opt_out(db, clean):
    lead = await _lead(db)
    call = await _call(db, lead, "NOT_INTERESTED")
    with pytest.raises(AppError):
        await service.review_call(db, call, "UPHOLD", None, None, None)
    await service.flag_call(db, call, "Prospect actually asked to be removed", None)
    await service.review_call(db, call, "CORRECT", "OPTED_OUT", "heard in transcript", None)
    await db.commit()
    await db.refresh(lead)
    assert call.review_status == "CORRECTED" and call.original_outcome == "NOT_INTERESTED" and call.outcome == "OPTED_OUT"
    assert lead.do_not_contact and (await db.execute(select(func.count(SalesSuppression.id)))).scalar_one() == 1


async def test_dashboard_counts_and_costs(db, clean):
    a = await _lead(db)
    b = await _lead(db, products=("PROPERTY",))
    c = await _lead(db, consent=False)
    await _call(db, a, "INTERESTED_RESTAURANT_OWNER")
    await _call(db, b, "NOT_INTERESTED")
    await _call(db, c, "INTERESTED_RESTAURANT_OWNER")           # blocked
    d = await service.dashboard(db, product=None, since=None, now=T0)
    t = d["totals"]
    assert (t["leads"], t["calls_attempted"], t["calls_blocked"], t["conversations"], t["interested"], t["demos_confirmed"]) == (3, 2, 1, 2, 1, 1)
    total = sum((await db.execute(select(SalesCall.cost_total_cents))).scalars().all())
    assert d["costs"]["total_cents"] == total and d["costs"]["per_confirmed_demo_cents"] == total
    assert d["by_product"]["POS"]["demos"] == 1 and d["cost_basis"] == "ESTIMATED"
    pos = await service.dashboard(db, product="PROPERTY", since=None, now=T0)
    assert pos["totals"]["leads"] == 1 and pos["totals"]["demos_confirmed"] == 0


async def test_retention_purges_transcripts_and_stale_unconsented_leads(db, clean):
    lead = await _lead(db)
    call = await _call(db, lead, "NOT_INTERESTED")
    stale = await _lead(db, consent=False)
    await db.execute(update(SalesLead).where(SalesLead.id == stale.id).values(updated_at=T0 - timedelta(days=400)))
    await db.commit()
    res = await service.purge_expired(db, T0 + timedelta(days=91))
    await db.commit()
    await db.refresh(call)
    assert res == {"transcripts_purged": 1, "qualifications_redacted": 0, "leads_erased": 1}
    assert call.transcript_enc is None and call.transcript_purged_at is not None and call.outcome == "NOT_INTERESTED"
    assert (await db.execute(select(SalesLead).where(SalesLead.id == stale.id))).scalar_one_or_none() is None


# ── HTTP: access control, feature flag, configuration, data exposure ─────────

@contextlib.asynccontextmanager
async def _client():
    from admin_api.app.main import app
    from backend.app.db.session import get_db

    async def _override():
        async with get_session_factory()() as s:
            yield s

    app.dependency_overrides[get_db] = _override
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_db, None)


BASE = "/v1/admin/sales-assistant"


async def test_http_requires_super_admin(db, clean):
    onboarder = await _admin(db, "ONBOARDER")
    async with _client() as c:
        assert (await c.get(f"{BASE}/dashboard")).status_code == 401
        r = await c.get(f"{BASE}/dashboard", headers={"Authorization": f"Bearer {create_admin_access_token(onboarder.id, 'ONBOARDER')}"})
        assert r.status_code == 403
        # Token claims SUPER_ADMIN but the DB row says ONBOARDER: the DB wins.
        r = await c.get(f"{BASE}/dashboard", headers={"Authorization": f"Bearer {create_admin_access_token(onboarder.id, 'SUPER_ADMIN')}"})
        assert r.status_code == 403


async def test_http_flag_off_is_404_and_missing_key_in_production_is_503(db, clean, monkeypatch):
    admin = await _admin(db)
    h = {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}
    monkeypatch.setenv("SALES_ASSISTANT_ENABLED", "false")
    get_settings.cache_clear()
    async with _client() as c:
        assert (await c.get(f"{BASE}/knowledge-base", headers=h)).status_code == 404
    monkeypatch.setenv("SALES_ASSISTANT_ENABLED", "true")
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "")
    monkeypatch.setenv("ENVIRONMENT", "staging")
    get_settings.cache_clear()
    async with _client() as c:
        r = await c.get(f"{BASE}/knowledge-base", headers=h)
        assert r.status_code == 503 and "SALES_LOOKUP_HMAC_KEY" in r.text


async def test_http_full_flow_and_no_personal_data_leaks(db, clean):
    admin = await _admin(db)
    h = {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}
    async with _client() as c:
        # is_synthetic is decided by the server: a client cannot set it (CHANGED 0088)
        r = await c.post(f"{BASE}/leads", headers=h, json={"business_name": "SalesIT HTTP Grill", "phone": "082 555 4321",
                                                           "products_of_interest": ["POS"], "is_synthetic": True})
        assert r.status_code == 422
        r = await c.post(f"{BASE}/leads", headers=h, json={"business_name": "SalesIT HTTP Grill", "phone": "082 555 4321",
                                                           "products_of_interest": ["POS"]})
        assert r.status_code == 201, r.text
        lead_id = r.json()["id"]
        assert r.json()["is_synthetic"] is False
        assert (await c.post(f"{BASE}/leads", headers=h, json={"business_name": "x", "mode": "LIVE"})).status_code == 422
        r = await c.post(f"{BASE}/leads/{lead_id}/simulate-call", headers=h, json={"simulated_at": T0.isoformat()})
        assert r.json()["status"] == "BLOCKED" and {"NO_LAWFUL_BASIS", "REAL_LEAD_IN_SIMULATION"} <= set(r.json()["blocked_codes"])
        r = await c.post(f"{BASE}/leads/{lead_id}/consents", headers=h, json={
            "channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM", "evidence_reference": "web-77",
            "expires_at": (datetime.now(SAST) + timedelta(days=90)).isoformat()})
        assert r.status_code == 201, r.text
        cid = r.json()["id"]
        r = await c.post(f"{BASE}/consents/{cid}/verify", headers=h)           # the recorder cannot verify
        assert r.status_code == 409 and r.json()["error"]["code"] == "SELF_VERIFICATION_NOT_ALLOWED"
        second = await _admin(db)
        r = await c.post(f"{BASE}/consents/{cid}/verify", headers={"Authorization": f"Bearer {create_admin_access_token(second.id)}"})
        assert r.status_code == 200 and r.json()["verified_at"]
        # Stand-in for the simulation seeding path (the HTTP API cannot create a synthetic lead): flip the flag in the DB
        # so this test can still drive the rest of the flow end to end.
        await db.execute(update(SalesLead).where(SalesLead.id == uuid.UUID(lead_id)).values(is_synthetic=True, source="SYNTHETIC"))
        await db.commit()
        r = await c.post(f"{BASE}/leads/{lead_id}/simulate-call", headers=h,
                         json={"persona": "INTERESTED_RESTAURANT_OWNER", "simulated_at": T0.isoformat()})
        body = r.json()
        assert body["outcome"] == "DEMO_CONFIRMED" and body["transcript"][0]["speaker"] == "MIA"
        lst = (await c.get(f"{BASE}/leads", headers=h)).json()
        assert "4321" in lst["data"][0]["phone_masked"] and "082" not in json.dumps(lst) and "+27825554321" not in json.dumps(lst)
        calls = (await c.get(f"{BASE}/calls", headers=h)).json()
        assert "transcript" not in calls["data"][0]
        dash = (await c.get(f"{BASE}/dashboard?product=POS", headers=h)).json()
        assert dash["totals"]["demos_confirmed"] == 1
        sup = await c.post(f"{BASE}/suppressions", headers=h, json={"phone": "0825554321", "reason": "OPT_OUT_REQUEST"})
        assert sup.json()["leads_updated"] == 1
        sl = (await c.get(f"{BASE}/suppressions", headers=h)).json()
        assert "hash" not in json.dumps(sl).replace("has_phone", "").replace("has_email", "")
        audit = (await c.get(f"{BASE}/audit", headers=h)).json()
        # (the bare last four digits can occur inside a random UUID once the trail holds enough events: check the number itself)
        blob = json.dumps(audit)
        assert audit["data"] and "5554321" not in blob and "Grill" not in blob
        # restored (review): the masked last-four form must not be in the audit rows either
        assert "*** 4321" not in blob and "*** *** 4321" not in blob and "phone_masked" not in blob
        s = (await c.get(f"{BASE}/settings", headers=h)).json()
        assert s["live_calling_available"] is False and s["messaging_send_available"] is False
        r = await c.post(f"{BASE}/campaigns", headers=h, json={"name": "x", "mode": "LIVE"})
        assert r.status_code == 422
        r = await c.post(f"{BASE}/emergency-stop", headers=h, json={"active": True})
        assert r.status_code == 422
        r = await c.post(f"{BASE}/emergency-stop", headers=h, json={"active": True, "reason": "drill"})
        assert r.json()["emergency_stop"] is True


# ── Regressions from the independent CRM / security / architecture reviews ──

async def test_not_interested_is_a_permanent_refusal_that_survives_status_edits_and_retention(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "NOT_INTERESTED")
    await db.refresh(lead)
    assert lead.status == "NOT_INTERESTED" and lead.do_not_contact and lead.do_not_contact_reason == "REFUSED_ON_CALL"
    assert (await db.execute(select(SalesSuppression.reason))).scalar_one() == "REFUSED_ON_CALL"
    with pytest.raises(AppError):
        await service.update_lead(db, lead, {"status": "NEW"}, None)


async def test_manual_status_edits_are_restricted(db, clean):
    lead = await _lead(db)
    for bad in ("DEMO_CONFIRMED", "CONTACT_PERMITTED", "DO_NOT_CONTACT"):
        with pytest.raises(AppError) as e:
            await service.update_lead(db, lead, {"status": bad}, None)
        assert e.value.code == "STATUS_NOT_SETTABLE"
    await service.update_lead(db, lead, {"status": "NOT_INTERESTED"}, None)
    await db.commit()
    assert lead.do_not_contact and (await db.execute(select(func.count(SalesSuppression.id)))).scalar_one() == 1


async def test_opt_out_after_booking_cancels_the_demo_and_voids_drafts(db, clean):
    lead = await _lead(db)
    rec = await service.add_consent(db, lead, {"channel": "EMAIL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                               "evidence_reference": "e", "expires_at": EXPIRES + timedelta(days=60)}, None)
    await _verify(db, rec)
    await db.commit()
    await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    lead = await service.get_lead(db, lead.id, for_update=True)
    await service.mark_do_not_contact(db, lead, "OPT_OUT_REQUEST", None)
    await db.commit()
    appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalar_one()
    msgs = (await db.execute(select(SalesPreparedMessage.status).where(SalesPreparedMessage.lead_id == lead.id))).scalars().all()
    assert appt.status == "CANCELLED" and "DRAFT" not in msgs and "VOIDED" in msgs


async def test_reschedule_to_an_unconfirmable_slot_does_not_claim_confirmed(db, clean):
    rep = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=rep.id)
    appt, _ = await service.book_appointment(db, lead=lead, call_id=None, rep_id=rep.id, start=T0 + timedelta(days=1), minutes=30,
                                             demo_type="POS", meeting_format="VIDEO", contact_method="EMAIL",
                                             calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    assert lead.status == "DEMO_CONFIRMED"
    new = await service.change_appointment(db, appt, "reschedule", actor=None, now=T0, new_start=T0 + timedelta(days=2),
                                           calendar_name="NONE")
    assert new.status == "PENDING_REQUEST" and lead.status == "DEMO_REQUESTED"
    body = (await db.execute(select(SalesPreparedMessage.body).where(SalesPreparedMessage.purpose == "RESCHEDULE"))).scalar_one()
    assert "not confirmed yet" in body
    await service.change_appointment(db, new, "cancel", actor=None, now=T0)
    assert lead.status == "INTERESTED"


async def test_completed_demo_moves_the_lead_on(db, clean):
    lead = await _lead(db)
    appt, _ = await service.book_appointment(db, lead=lead, call_id=None, rep_id=None, start=T0 + timedelta(days=1), minutes=30,
                                             demo_type="POS", meeting_format="VIDEO", contact_method=None,
                                             calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    await service.change_appointment(db, appt, "complete", actor=None, now=T0)
    assert lead.status == "INTERESTED" and lead.next_action == "Follow up after the demo"


async def test_reminders_are_prepared_once_and_never_sent(db, clean):
    lead = await _lead(db)
    await service.book_appointment(db, lead=lead, call_id=None, rep_id=None, start=T0 + timedelta(hours=30), minutes=30,
                                   demo_type="POS", meeting_format="VIDEO", contact_method="EMAIL",
                                   calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    assert await service.prepare_due_reminders(db, T0) == 0
    assert await service.prepare_due_reminders(db, T0 + timedelta(hours=7)) == 1
    assert await service.prepare_due_reminders(db, T0 + timedelta(hours=8)) == 0
    statuses = (await db.execute(select(SalesPreparedMessage.status).where(SalesPreparedMessage.purpose == "REMINDER"))).scalars().all()
    assert statuses == ["BLOCKED_NOT_AUTHORISED"]


async def test_cross_channel_opt_out_matches_formatted_numbers(db, clean):
    lead = await _lead(db, phone="+27825554455")
    db.add(AiEmailLead(business_name="SalesIT Spaced", phone="082-555 4455", unsubscribed_at=T0))
    await db.commit()
    assert "SUPPRESSED_OTHER_CHANNEL" in (await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")).blocked_codes


async def test_review_cannot_fake_a_confirmed_demo(db, clean):
    lead = await _lead(db)
    call = await _call(db, lead, "EMAIL_INSTEAD")
    await service.flag_call(db, call, "x", None)
    with pytest.raises(AppError):
        await service.review_call(db, call, "CORRECT", "DEMO_CONFIRMED", None, None)


async def test_http_missing_encryption_key_outside_dev_is_503(db, clean, monkeypatch):
    admin = await _admin(db)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", "")
    get_settings.cache_clear()
    async with _client() as c:
        r = await c.get(f"{BASE}/knowledge-base", headers={"Authorization": f"Bearer {create_admin_access_token(admin.id)}"})
        assert r.status_code == 503 and "CREDENTIALS_ENCRYPTION_KEY" in r.text


async def test_http_naive_datetime_is_rejected(db, clean):
    admin = await _admin(db)
    h = {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}
    lead = await _lead(db)
    async with _client() as c:
        r = await c.post(f"{BASE}/leads/{lead.id}/simulate-call", headers=h, json={"simulated_at": "2026-12-01T10:00:00"})
        assert r.status_code == 422


# ── Database security: same standard as the contact-form tables (0058d) ──────

async def test_every_sales_table_has_rls_and_no_api_role_access(db):
    import importlib.util
    import pathlib
    path = pathlib.Path(__file__).resolve().parents[2] / "shared" / "migrations" / "versions" / "0058d_sales_rls.py"
    spec = importlib.util.spec_from_file_location("m0058d", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    actual = set((await db.execute(text(
        "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where n.nspname = 'public' and c.relkind = 'r' and c.relname like 'sales\\_%'"))).scalars())
    assert actual == set(mod.TABLES), "a new sales_* table must be added to 0058d-style RLS hardening"
    rows = (await db.execute(text(
        "select relname, relrowsecurity from pg_class where relname = any(:t)"), {"t": list(actual)})).all()
    assert all(on for _, on in rows)
    roles = set((await db.execute(text("select rolname from pg_roles where rolname in ('anon','authenticated')"))).scalars())
    for role in roles:
        for t in actual:
            granted = (await db.execute(text("select has_table_privilege(:r, :t, 'SELECT,INSERT,UPDATE,DELETE')"),
                                        {"r": role, "t": f"public.{t}"})).scalar_one()
            assert granted is False, (role, t)
