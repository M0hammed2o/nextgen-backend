"""
Area D (migration 0088): demo booking robustness - DB exclusion constraint per rep and time range as a backstop to the
advisory lock, configurable rep working hours, the pinned appointment timezone.
Real Postgres; shares helpers with test_sales_assistant_realdb.py. No calendar event is ever created for real.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from admin_api.app.sales import calendar as cal
from admin_api.app.sales import service
from backend.app.core.errors import AppError
from backend.app.core.security import create_admin_access_token
from shared.models.sales_assistant import SalesAppointment
from tests.integration.test_sales_assistant_realdb import (  # noqa: F401  (fixtures + helpers shared with the base module)
    BASE,
    SAST,
    T0,
    _admin,
    _call,
    _client,
    _keys,
    _lead,
    clean,
)


def _hdr(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


async def _have_gist(db) -> bool:
    return (await db.execute(text("SELECT 1 FROM pg_constraint WHERE conname = 'ex_sales_appointments_rep_no_overlap'"))).first() is not None


def _insert(rep, start, end, status="PENDING_REQUEST"):
    return text("INSERT INTO sales_appointments (id, lead_id, demo_type, start_at, end_at, timezone, meeting_format, status, calendar_provider, "
                "assigned_admin_user_id, created_at, updated_at) VALUES (gen_random_uuid(), :l, 'POS', :s, :e, 'Africa/Johannesburg', 'VIDEO', "
                f":st, 'NONE', {':r' if rep else 'NULL'}, now(), now())")


# ── Exclusion constraint ─────────────────────────────────────────────────────

async def test_database_refuses_overlapping_live_bookings_for_one_rep(db, clean):
    if not await _have_gist(db):
        pytest.skip("btree_gist unavailable here: the advisory lock is the only double-booking guard (documented fallback)")
    rep, other = await _admin(db), await _admin(db)
    lead = await _lead(db, consent=False)
    base = T0 + timedelta(days=2)
    lead_id, rep_id, other_id = lead.id, rep.id, other.id          # a rollback below expires the ORM objects
    ids = {id(rep): rep_id, id(other): other_id}
    p = lambda rep_, s, e, st="PENDING_REQUEST": {"l": lead_id, "s": s, "e": e, "st": st, "r": ids.get(id(rep_))}   # noqa: E731
    await db.execute(_insert(rep, 0, 0), p(rep, base, base + timedelta(minutes=30)))
    await db.commit()
    # overlapping, same rep: refused
    with pytest.raises(DBAPIError) as e:
        await db.execute(_insert(rep, 0, 0), p(rep, base + timedelta(minutes=15), base + timedelta(minutes=45)))
    assert "ex_sales_appointments_rep_no_overlap" in str(e.value)
    await db.rollback()
    # back to back (end == next start) is fine; another rep is fine; a CANCELLED row does not block
    for params in (p(rep, base + timedelta(minutes=30), base + timedelta(minutes=60)), p(other, base, base + timedelta(minutes=30)),
                   p(rep, base, base + timedelta(minutes=30), "CANCELLED")):
        await db.execute(_insert(rep, 0, 0), params)
        await db.commit()
    # unassigned bookings share one pseudo-rep: two overlapping unassigned ones are refused
    await db.execute(_insert(None, 0, 0), p(None, base + timedelta(hours=3), base + timedelta(hours=3, minutes=30)))
    await db.commit()
    with pytest.raises(DBAPIError):
        await db.execute(_insert(None, 0, 0), p(None, base + timedelta(hours=3), base + timedelta(hours=3, minutes=30)))
    await db.rollback()


async def test_a_booking_that_slips_past_the_lock_becomes_slot_unavailable_not_a_500(db, clean, monkeypatch):
    if not await _have_gist(db):
        pytest.skip("btree_gist unavailable here")
    rep = await _admin(db)
    a, b = await _lead(db, consent=False), await _lead(db, consent=False)
    slot = T0 + timedelta(days=2)
    await service.book_appointment(db, lead=a, call_id=None, rep_id=rep.id, start=slot, minutes=30, demo_type="POS", meeting_format="VIDEO",
                                   contact_method=None, calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    await db.commit()

    async def always_free(*args, **kwargs):          # as if the advisory lock + the free check had both been raced
        return True, None, []

    monkeypatch.setattr(cal, "check_slot", always_free)
    with pytest.raises(AppError) as e:
        await service.book_appointment(db, lead=b, call_id=None, rep_id=rep.id, start=slot, minutes=30, demo_type="POS",
                                       meeting_format="VIDEO", contact_method=None, calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    assert e.value.code == "SLOT_UNAVAILABLE" and e.value.status_code == 409 and e.value.details["reason"] == "CONFLICT"
    # only the failed insert was rolled back; the transaction is still usable and no half-booking was left behind
    assert (await db.execute(select(func.count(SalesAppointment.id)))).scalar_one() == 1


# ── Appointment timezone ─────────────────────────────────────────────────────

async def test_appointment_timezone_is_stored_honestly_and_pinned(db, clean):
    lead = await _lead(db, consent=False)
    appt, _ = await service.book_appointment(db, lead=lead, call_id=None, rep_id=None, start=T0 + timedelta(days=1), minutes=30, demo_type="POS",
                                             meeting_format="VIDEO", contact_method=None, calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    assert appt.timezone == "Africa/Johannesburg"
    await db.commit()
    with pytest.raises(DBAPIError):
        await db.execute(text("UPDATE sales_appointments SET timezone = 'UTC'"))
    await db.rollback()


# ── Rep working hours ────────────────────────────────────────────────────────

async def test_rep_hours_default_custom_and_reset(db, clean):
    rep, other = await _admin(db), await _admin(db)
    async with _client() as c:
        h = _hdr(rep)
        got = (await c.get(f"{BASE}/reps/me/working-hours", headers=h)).json()
        assert got["custom"] is False and [x["weekday"] for x in got["hours"]] == [0, 1, 2, 3, 4] and got["spoken"] == "weekdays between 9 and 5"
        put = await c.put(f"{BASE}/reps/me/working-hours", headers=h, json={"hours": [
            {"weekday": 0, "start": "08:00", "end": "16:00"}, {"weekday": 1, "start": "08:00", "end": "16:00"},
            {"weekday": 2, "start": "10:00", "end": "14:30"}, {"weekday": 5, "start": "09:00", "end": "12:00"}]})
        assert put.status_code == 200, put.text
        assert put.json()["custom"] is True and put.json()["spoken"] == \
            "Monday to Tuesday between 8 and 4 and Wednesday between 10 and 2:30 and Saturday between 9 and 12"
        # another rep is untouched
        assert (await c.get(f"{BASE}/reps/{other.id}/working-hours", headers=h)).json()["custom"] is False
        reset = (await c.put(f"{BASE}/reps/me/working-hours", headers=h, json={"hours": []})).json()
        assert reset["custom"] is False and len(reset["hours"]) == 5


async def test_rep_hours_validation(db, clean):
    rep = await _admin(db)
    bad = [
        ([{"weekday": 0, "start": "08:00", "end": "16:00"}, {"weekday": 0, "start": "09:00", "end": "10:00"}], "INVALID_HOURS"),   # twice
        ([{"weekday": 0, "start": "16:00", "end": "08:00"}], "INVALID_HOURS"),
        ([{"weekday": 0, "start": "08:00", "end": "08:00"}], "INVALID_HOURS"),
        ([{"weekday": 0, "start": "08:15", "end": "16:00"}], "INVALID_HOURS"),                                                      # off the grid
        ([{"weekday": 0, "start": "05:30", "end": "10:00"}], "INVALID_HOURS"),                                                      # before 06:00
        ([{"weekday": 0, "start": "10:00", "end": "20:30"}], "INVALID_HOURS"),                                                      # after 20:00
    ]
    async with _client() as c:
        h = _hdr(rep)
        for hours, code in bad:
            r = await c.put(f"{BASE}/reps/me/working-hours", headers=h, json={"hours": hours})
            assert r.status_code == 422 and r.json()["error"]["code"] == code, (hours, r.text)
        for hours in ([{"weekday": 6, "start": "09:00", "end": "10:00"}], [{"weekday": 0, "start": "9", "end": "10:00"}]):
            assert (await c.put(f"{BASE}/reps/me/working-hours", headers=h, json={"hours": hours})).status_code == 422   # schema level
        r = await c.put(f"{BASE}/reps/{uuid.uuid4()}/working-hours", headers=h, json={"hours": []})
        assert r.status_code == 422 and r.json()["error"]["code"] == "ADMIN_NOT_FOUND"
        assert (await c.put(f"{BASE}/reps/nobody/working-hours", headers=h, json={"hours": []})).status_code == 422
    assert (await db.execute(text("SELECT count(*) FROM sales_rep_working_hours"))).scalar_one() == 0


async def test_slots_follow_the_reps_hours_and_still_respect_holidays(db, clean):
    rep, plain = await _admin(db), await _admin(db)
    await service.set_rep_hours(db, rep.id, [{"weekday": 5, "start": "09:00", "end": "12:00"}, {"weekday": 0, "start": "13:00", "end": "17:00"}], None)
    await db.commit()
    mock = cal.get_calendar("MOCK")
    monday, saturday = datetime(2026, 12, 7, 0, 0, tzinfo=SAST), datetime(2026, 12, 12, 0, 0, tzinfo=SAST)
    at = lambda day, h, m=0: day.replace(hour=h, minute=m)   # noqa: E731
    ok = lambda r, s: cal.check_slot(mock, db, r.id, s, 30, T0)   # noqa: E731
    assert (await ok(rep, at(saturday, 10)))[0] is True                       # Saturday morning: this rep works it
    assert (await ok(rep, at(saturday, 11, 45)))[:2] == (False, "OUTSIDE_DEMO_HOURS")   # would end 12:15
    assert (await ok(rep, at(monday, 10)))[:2] == (False, "OUTSIDE_DEMO_HOURS")        # before this rep's 13:00 start
    assert (await ok(rep, at(monday, 13)))[0] is True
    tuesday = monday + timedelta(days=1)
    assert (await ok(rep, at(tuesday, 10)))[:2] == (False, "OUTSIDE_DEMO_HOURS")       # no row for Tuesday: not a working day
    assert (await ok(plain, at(tuesday, 10)))[0] is True and (await ok(plain, at(saturday, 10)))[:2] == (False, "OUTSIDE_DEMO_HOURS")
    # alternatives are offered inside the rep's own hours
    _, _, alts = await cal.check_slot(mock, db, rep.id, at(tuesday, 10), 30, T0)
    rep_hours = await cal.rep_hours(db, rep.id)
    assert alts and all(cal.slot_reason(a, 30, T0, hours=rep_hours) is None for a in alts)
    # a public holiday on a configured Saturday still blocks it
    await service.update_settings(db, {"public_holidays": ["2026-12-12"]}, None)
    await db.commit()
    assert (await ok(rep, at(saturday, 10)))[:2] == (False, "OUTSIDE_DEMO_HOURS")


async def test_availability_grid_uses_the_reps_hours(db, clean):
    rep = await _admin(db)
    await service.set_rep_hours(db, rep.id, [{"weekday": 5, "start": "09:00", "end": "11:00"}], None)
    await db.commit()
    async with _client() as c:
        h = _hdr(rep)
        sat = (await c.get(f"{BASE}/availability?day=2026-12-12", headers=h)).json()
        assert sat["closed"] is False and [s["start_at"][11:16] for s in sat["slots"]] == ["09:00", "09:30", "10:00", "10:30"]
        assert sat["hours"]["custom"] is True
        mon = (await c.get(f"{BASE}/availability?day=2026-12-07", headers=h)).json()
        assert mon["closed"] is True and mon["slots"] == []


async def test_mia_says_the_reps_real_hours_and_books_inside_them(db, clean):
    rep = await _admin(db)
    await service.set_rep_hours(db, rep.id, [{"weekday": d, "start": "08:00", "end": "13:00"} for d in range(5)], None)
    lead = await _lead(db, assigned_admin_user_id=rep.id)
    await db.commit()
    call = await _call(db, lead, "CALENDAR_CONFLICT", actor=rep.id)
    import json as _json
    from admin_api.app.sales import identity
    said = " ".join(t["text"] for t in _json.loads(identity.dec(call.transcript_enc)) if t["speaker"] == "MIA")
    assert "weekdays between 9 and 5" not in said
    appt = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead.id))).scalars().all()
    for a in appt:
        local = a.start_at.astimezone(SAST)
        assert 8 <= local.hour and a.end_at.astimezone(SAST).time() <= datetime(2000, 1, 1, 13, 0).time()
