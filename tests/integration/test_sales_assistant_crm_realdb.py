"""
Real-Postgres tests for the Mia CRM / compliance / booking hardening
(migration 0058c_sales_crm_qualification). Shares helpers and the per-test clean
slate with test_sales_assistant_realdb.py. Simulation clock: Tuesday
2026-12-01 10:00 SAST. No network, no provider client, nothing is sent.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from admin_api.app.sales import calendar as cal
from admin_api.app.sales import compliance, identity, service
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError
from backend.app.core.security import create_admin_access_token
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesCall,
    SalesConsentRecord,
    SalesLead,
    SalesSettings,
)
from tests.integration.test_sales_assistant_realdb import (  # noqa: F401  (fixtures + helpers shared with the base module)
    BASE,
    PAST,
    SAST,
    T0,
    _admin,
    _call,
    _client,
    _keys,
    _lead,
    _reset,
    clean,
)


def _hdr(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


# ── Pre-staging fixes ────────────────────────────────────────────────────────

async def test_mock_calendar_and_calendar_fails_are_refused_outside_development(db, clean, monkeypatch):
    admin = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=admin.id)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    get_settings.cache_clear()
    async with _client() as c:
        h = _hdr(admin)
        body = {"persona": "INTERESTED_RESTAURANT_OWNER", "simulated_at": T0.isoformat()}
        r = await c.post(f"{BASE}/leads/{lead.id}/simulate-call", headers=h, json={**body, "calendar": "MOCK"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "MOCK_CALENDAR_NOT_ALLOWED", r.text
        r = await c.post(f"{BASE}/leads/{lead.id}/simulate-call", headers=h, json={**body, "calendar_fails": True})
        assert r.status_code == 422 and r.json()["error"]["code"] == "TEST_FLAG_NOT_ALLOWED", r.text
        s = (await c.get(f"{BASE}/settings", headers=h)).json()
        assert s["calendars"]["MOCK"] is False and s["calendar_default"] == "NONE"


async def test_without_a_calendar_bookings_stay_pending_and_the_response_says_so(db, clean, monkeypatch):
    admin = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=admin.id)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    get_settings.cache_clear()
    async with _client() as c:
        h = _hdr(admin)
        r = await c.post(f"{BASE}/leads/{lead.id}/simulate-call", headers=h,
                         json={"persona": "INTERESTED_RESTAURANT_OWNER", "simulated_at": T0.isoformat()})
        assert r.status_code == 200, r.text
        assert r.json()["outcome"] == "DEMO_REQUESTED"
        appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalar_one()
        assert appt.status == "PENDING_REQUEST" and appt.calendar_event_id is None and appt.calendar_provider == "NONE"
        r = await c.post(f"{BASE}/appointments", headers=h, json={
            "lead_id": str(lead.id), "demo_type": "POS", "start_at": (T0 + timedelta(days=3)).isoformat()})
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["status"] == "PENDING_REQUEST" and out["confirmed"] is False and out["calendar_connected"] is False
        assert "not confirmed" in out["confirmation_note"].lower()
        r = await c.post(f"{BASE}/appointments", headers=h, json={
            "lead_id": str(lead.id), "demo_type": "POS", "start_at": (T0 + timedelta(days=4)).isoformat(), "calendar": "MOCK"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "MOCK_CALENDAR_NOT_ALLOWED"
        r = await c.get(f"{BASE}/availability?day=2026-12-03", headers=h)
        assert r.json()["calendar"] == "NONE"


async def test_mock_calendar_is_still_the_default_in_test_environment(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=admin.id)
    async with _client() as c:
        r = await c.post(f"{BASE}/leads/{lead.id}/simulate-call", headers=_hdr(admin),
                         json={"persona": "INTERESTED_RESTAURANT_OWNER", "simulated_at": T0.isoformat()})
        assert r.json()["outcome"] == "DEMO_CONFIRMED"


async def test_a_slot_taken_between_check_and_booking_does_not_roll_back_the_batch(db, clean):
    rep = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=rep.id)
    other = await _lead(db)
    slot = T0 + timedelta(days=1)
    call = SalesCall(lead_id=lead.id, mode="SIMULATION", provider="mock", status="IN_PROGRESS")
    db.add(call)
    await db.flush()
    booker = service.DbBooker(db, lead=lead, call=call, rep_id=rep.id, calendar_name="MOCK", calendar_fails=False, now=T0,
                              product="POS")
    ok, _, _ = await booker.check(slot)
    assert ok
    # a competing booking lands between Mia's check and her booking
    await service.book_appointment(db, lead=other, call_id=None, rep_id=rep.id, start=slot, minutes=30, demo_type="POS",
                                   meeting_format="VIDEO", contact_method=None, calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    status = await booker.book(slot, "EMAIL")
    assert status == "SLOT_TAKEN" and booker.appointment is None
    assert len(booker.taken_alternatives) >= 1
    await db.commit()   # the transaction is still usable: nothing was rolled back
    assert (await db.execute(select(func.count(SalesAppointment.id)))).scalar_one() == 1


async def test_a_campaign_batch_survives_a_slot_race_for_one_lead(db, clean, monkeypatch):
    rep = await _admin(db)
    a = await _lead(db, assigned_admin_user_id=rep.id)
    b = await _lead(db, assigned_admin_user_id=rep.id)
    real_check = cal.check_slot
    first = {"done": False}

    async def racy_check(calendar, db_, rep_id, start, minutes, now):
        res = await real_check(calendar, db_, rep_id, start, minutes, now)
        if res[0] and not first["done"]:       # the first "free" answer is stale by the time it is booked
            first["done"] = True
            await service.book_appointment(db_, lead=b, call_id=None, rep_id=rep_id, start=start, minutes=minutes,
                                           demo_type="POS", meeting_format="VIDEO", contact_method=None,
                                           calendar=cal.get_calendar("MOCK"), actor=None, now=now)
        return res

    monkeypatch.setattr(cal, "check_slot", racy_check)
    call_a = await _call(db, a, "INTERESTED_RESTAURANT_OWNER", actor=rep.id)
    assert call_a.status == "COMPLETED"                       # no exception, no rollback
    # the scripted persona does not answer the offer, so nothing is booked for `a`; the point is that Mia offered
    # alternatives instead of the whole call (and a campaign batch) aborting
    said = " ".join(t["text"] for t in json.loads(identity.dec(call_a.transcript_enc)) if t["speaker"] == "MIA")
    assert "can offer" in said or "open slot" in said
    assert (await db.execute(select(func.count(SalesAppointment.id)))).scalar_one() == 1   # only the competing booking
    assert call_a.outcome != "PROVIDER_ERROR"


async def test_ad_hoc_holidays_block_demo_slots_too(db, clean):
    rep = await _admin(db)
    day = (T0 + timedelta(days=2)).date()   # Thursday 3 Dec 2026
    slot = datetime(day.year, day.month, day.day, 10, 0, tzinfo=SAST)
    ok, _, _ = await cal.check_slot(cal.get_calendar("MOCK"), db, rep.id, slot, 30, T0)
    assert ok
    await service.update_settings(db, {"public_holidays": [day.isoformat()]}, None)
    await db.commit()
    ok, reason, alts = await cal.check_slot(cal.get_calendar("MOCK"), db, rep.id, slot, 30, T0)
    assert not ok and reason == "OUTSIDE_DEMO_HOURS"
    assert all(a.astimezone(SAST).date() != day for a in alts)


async def test_get_settings_does_not_write_the_singleton(db, clean):
    admin = await _admin(db)
    await db.execute(text("DELETE FROM sales_settings"))
    await db.commit()
    async with _client() as c:
        r = await c.get(f"{BASE}/settings", headers=_hdr(admin))
        assert r.status_code == 200 and r.json()["daily_call_cap"] == 100
    assert (await db.execute(select(func.count()).select_from(SalesSettings))).scalar_one() == 0
    # an explicit write path creates it
    await service.update_settings(db, {"daily_call_cap": 7}, None)
    await db.commit()
    assert (await db.execute(select(SalesSettings.daily_call_cap))).scalar_one() == 7


# ── E. Knowledge base: version, evidence, freshness ──────────────────────────

async def test_knowledge_base_endpoint_exposes_version_evidence_and_freshness(db, clean):
    admin = await _admin(db)
    async with _client() as c:
        kbd = (await c.get(f"{BASE}/knowledge-base", headers=_hdr(admin))).json()
        assert kbd["version"] == kbd["freshness"]["version"] and kbd["freshness"]["review_every_days"] == 30
        assert isinstance(kbd["freshness"]["stale"], bool) and kbd["freshness"]["verified_on"] == "2026-11-24"
        assert all(p["evidence"]["evidence"] and p["approved_price"] is None for p in kbd["products"])
        lead = await _lead(db)
        await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
        pk = (await c.get(f"{BASE}/leads/{lead.id}/handoff-packet", headers=_hdr(admin))).json()
        assert pk["kb_version"] == kbd["version"] and isinstance(pk["kb_stale"], bool)


async def test_no_persona_trips_the_claim_or_price_guard_through_the_real_pipeline(db, clean):
    from admin_api.app.sales.simulation import PERSONAS
    seen: set[str] = set()
    for key in PERSONAS:
        lead = await _lead(db)
        call = await _call(db, lead, key)
        seen |= {v for v in (call.guard_violations or []) if v.startswith("KB_") or v == "UNAPPROVED_PRICE"}
    assert seen == set()
