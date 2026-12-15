"""Consultation booking for Mia e-mail conversations (consultations.py, 0058h) against a real Postgres.
ENVIRONMENT=test -> the MOCK calendar (development/test only) is the connected calendar; nothing external is touched."""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select

from admin_api.app.sales import consultations, identity
from backend.app.core import crypto
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError
from shared.models.admin import AdminUser
from shared.models.mia_email import MiaConsultationRequest, MiaEmailOutbox, MiaEmailThread
from shared.models.sales_assistant import SalesAppointment, SalesLead, SalesPreparedMessage

SAST = ZoneInfo("Africa/Johannesburg")
NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)                       # Tuesday 10:00 SAST
THU_10 = datetime(2026, 12, 17, 10, 0, tzinfo=SAST)                           # a normal working slot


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


@pytest.fixture
async def env(db):
    rep = AdminUser(email=f"sales-it-{uuid.uuid4().hex[:8]}@example.test", password_hash="x", display_name="Consultant", role="SUPER_ADMIN")
    db.add(rep)
    await db.commit()
    st = types.SimpleNamespace(MIA_FROM_ADDRESS="mia@nextgenintelligence.co.za", MIA_FROM_NAME="Mia",
                               MARKETING_CONTACT_NOTIFY_TO="info@nextgenintelligence.co.za", MIA_CONSULTATION_REP_ID=str(rep.id),
                               MIA_CONSULTATION_MINUTES=30, MIA_CONSULTATION_BUFFER_MINUTES=15)
    yield st, rep
    await db.rollback()
    await db.execute(delete(MiaEmailOutbox))
    await db.execute(delete(MiaConsultationRequest))
    await db.execute(delete(MiaEmailThread))
    await db.execute(delete(SalesPreparedMessage))
    await db.execute(delete(SalesAppointment))
    await db.execute(delete(SalesLead).where(SalesLead.source == "INBOUND_ENQUIRY"))
    await db.execute(delete(AdminUser).where(AdminUser.email.like("sales-it-%")))
    await db.commit()


async def _request(db, email="thandi@example.co.za"):
    th = MiaEmailThread(id=uuid.uuid4(), subject_enc=identity.enc("Consultation"), counterpart_email_enc=identity.enc(email),
                        counterpart_email_hash=uuid.uuid4().hex, category="CONSULTATION_REQUEST", status="OPEN", last_message_at=NOW)
    db.add(th)
    await db.flush()
    r = MiaConsultationRequest(thread_id=th.id, status="SLOTS_PROPOSED", proposed_slots=[THU_10.isoformat()])
    db.add(r)
    await db.flush()
    return th, r


async def _out(db, kind):
    return (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.kind == kind).order_by(MiaEmailOutbox.created_at))).scalars().all()


async def test_never_confirmed_without_the_customer_s_confirmation(db, env):
    st, rep = env
    _, r = await _request(db)
    with pytest.raises(AppError) as e:
        await consultations.confirm(db, st, r, start=THU_10, actor=rep.id, now=NOW, customer_confirmed=False)
    assert e.value.code == "CUSTOMER_CONFIRMATION_REQUIRED" and r.status == "SLOTS_PROPOSED"


async def test_confirm_books_the_calendar_emails_the_customer_reminds_and_tells_the_founder(db, env):
    st, rep = env
    th, r = await _request(db)
    appt = await consultations.confirm(db, st, r, start=THU_10, actor=rep.id, now=NOW, customer_confirmed=True)
    await db.commit()
    assert appt.status == "CONFIRMED" and appt.calendar_event_id and appt.assigned_admin_user_id == rep.id
    assert appt.end_at - appt.start_at == timedelta(minutes=30) and appt.timezone == "Africa/Johannesburg"
    assert r.status == "CONFIRMED" and r.appointment_id == appt.id and th.lead_id is not None
    [mail] = await _out(db, "REPLY")
    body = identity.dec(mail.body_enc)
    assert "Thursday 17 December at 10:00" in body and "AI assistant" in body and not mail.guard_flags
    [rem] = await _out(db, "REMINDER")
    assert rem.next_attempt_at == THU_10 - timedelta(hours=24) and rem.status == "APPROVED"
    assert [f.kind for f in await _out(db, "FOUNDER_NOTIFICATION")] == ["FOUNDER_NOTIFICATION"]


@pytest.mark.parametrize("when,why", [
    (THU_10 + timedelta(minutes=40), "BUFFER"),                                  # 10 min after the first one ends
    (datetime(2026, 12, 17, 18, 0, tzinfo=SAST), "OUTSIDE_DEMO_HOURS"),          # after working hours
    (datetime(2026, 12, 25, 10, 0, tzinfo=SAST), "OUTSIDE_DEMO_HOURS"),          # Christmas Day
    (datetime(2026, 12, 19, 10, 0, tzinfo=SAST), "OUTSIDE_DEMO_HOURS"),          # Saturday (default hours)
    (THU_10, "CONFLICT"),                                                        # exact double booking, buffer off:
])                                                                               # proves the calendar check on its own
async def test_availability_hours_holidays_and_buffer_are_enforced(db, env, when, why):
    st, rep = env
    _, r1 = await _request(db, "a@example.co.za")
    await consultations.confirm(db, st, r1, start=THU_10, actor=rep.id, now=NOW, customer_confirmed=True)
    _, r2 = await _request(db, "b@example.co.za")
    st2 = types.SimpleNamespace(**{**vars(st), "MIA_CONSULTATION_BUFFER_MINUTES": 0}) if why == "CONFLICT" else st
    with pytest.raises(AppError) as e:
        await consultations.confirm(db, st2, r2, start=when, actor=rep.id, now=NOW, customer_confirmed=True)
    assert e.value.code == "SLOT_UNAVAILABLE" and why in str(e.value.details or e.value)


async def test_reschedule_moves_the_booking_and_the_reminder(db, env):
    st, rep = env
    th, r = await _request(db)
    old = await consultations.confirm(db, st, r, start=THU_10, actor=rep.id, now=NOW, customer_confirmed=True)
    new_start = THU_10 + timedelta(days=1, hours=4)                              # Friday 14:00
    with pytest.raises(AppError):
        await consultations.reschedule(db, st, r, start=new_start, actor=rep.id, now=NOW, customer_confirmed=False)
    from admin_api.app.sales import calendar as cal
    real = cal.get_calendar(cal.default_calendar_name())
    with pytest.MonkeyPatch.context() as mp:                                      # no calendar connected: must check own
        mp.setattr(consultations.cal, "get_calendar", lambda name: cal.NoCalendar())
        with pytest.raises(AppError) as e:
            await consultations.reschedule(db, st, r, start=new_start, actor=rep.id, now=NOW, customer_confirmed=True)
        assert e.value.code == "CHECK_OWN_CALENDAR"
    assert real.connected                                                         # the rest of the test uses the mock calendar
    new = await consultations.reschedule(db, st, r, start=new_start, actor=rep.id, now=NOW, customer_confirmed=True,
                                         own_calendar_checked=True)
    await db.commit()
    await db.refresh(old)
    assert old.status == "RESCHEDULED" and new.status == "CONFIRMED" and r.appointment_id == new.id
    rems = await _out(db, "REMINDER")
    assert sorted(x.status for x in rems) == ["APPROVED", "CANCELLED"]
    assert [x.next_attempt_at for x in rems if x.status == "APPROVED"] == [new_start - timedelta(hours=24)]


async def test_cancel_frees_the_slot_cancels_the_reminder_and_tells_the_customer(db, env):
    st, rep = env
    _, r = await _request(db)
    appt = await consultations.confirm(db, st, r, start=THU_10, actor=rep.id, now=NOW, customer_confirmed=True)
    await consultations.cancel(db, st, r, actor=rep.id, now=NOW, reason="customer asked")
    await db.commit()
    await db.refresh(appt)
    assert r.status == "CANCELLED" and appt.status == "CANCELLED"
    assert [x.status for x in await _out(db, "REMINDER")] == ["CANCELLED"]
    assert any("cancelled" in identity.dec(m.body_enc) for m in await _out(db, "REPLY"))
    _, r2 = await _request(db, "next@example.co.za")                           # the slot is free again
    await consultations.confirm(db, st, r2, start=THU_10, actor=rep.id, now=NOW, customer_confirmed=True)


async def test_offered_slots_keep_the_buffer_around_existing_meetings(db, env):
    st, rep = env
    _, r = await _request(db)
    await consultations.confirm(db, st, r, start=THU_10, actor=rep.id, now=NOW, customer_confirmed=True)
    slots = await consultations.free_slots(db, st, NOW, THU_10 - timedelta(hours=1), limit=4)
    assert slots
    for s in slots:
        assert not (THU_10 - timedelta(minutes=45) < s < THU_10 + timedelta(minutes=45)), s


async def test_no_consultant_configured_refuses(db, env):
    st, rep = env
    _, r = await _request(db)
    with pytest.raises(AppError) as e:
        await consultations.confirm(db, types.SimpleNamespace(**{**vars(st), "MIA_CONSULTATION_REP_ID": ""}), r,
                                    start=THU_10, actor=rep.id, now=NOW, customer_confirmed=True)
    assert e.value.code == "NO_CONSULTANT"
