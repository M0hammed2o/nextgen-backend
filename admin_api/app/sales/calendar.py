"""
Calendar abstraction for demo bookings.

Providers:
- MockCalendar: busy time = sales_calendar_blocks + the rep's PENDING/CONFIRMED
  appointments; "events" are ids it mints. Development/simulation only.
- NoCalendar: not connected -> bookings stay PENDING_REQUEST.
- GoogleCalendar / Microsoft365Calendar: contract placeholders that ALWAYS
  report not connected. Connecting them needs an OAuth app registration and
  per-rep authorisation (docs/SALES_ASSISTANT_PILOT_PLAN.md); no token or
  network code exists here, so a booking can never be claimed through them.

A booking is CONFIRMED only after create_event() returned an event id; the
DB enforces this too (ck_sales_appointments_confirmed_has_event).
"""
from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import compliance
from admin_api.app.sales.compliance import sa_public_holidays
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError
from shared.models.sales_assistant import CALENDAR_PROVIDERS, SalesAppointment, SalesCalendarBlock, SalesRepWorkingHours

SAST = ZoneInfo("Africa/Johannesburg")
DEMO_START_HOUR, DEMO_END_HOUR = 9, 17
# A rep with no configured hours works Monday-Friday 09:00-17:00 (weekday 0 = Monday ... 5 = Saturday, SAST).
DEFAULT_HOURS: dict[int, tuple[time, time]] = {d: (time(DEMO_START_HOUR, 0), time(DEMO_END_HOUR, 0)) for d in range(5)}
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
SLOT_STEP = timedelta(minutes=30)
BUSY_STATUSES = ("PENDING_REQUEST", "CONFIRMED")


class CalendarError(Exception):
    pass


class CalendarNotConnected(CalendarError):
    pass


class BaseCalendar:
    name = "NONE"
    connected = False

    async def busy(self, db: AsyncSession, rep_id: uuid.UUID | None, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        # Even without a calendar, never double-book our own pending requests.
        return await _appointment_busy(db, rep_id, start, end)

    async def create_event(self, db: AsyncSession, rep_id, start: datetime, end: datetime, title: str) -> str:
        raise CalendarNotConnected(f"{self.name} calendar is not connected")

    async def cancel_event(self, event_id: str) -> None:
        raise CalendarNotConnected(f"{self.name} calendar is not connected")


class NoCalendar(BaseCalendar):
    name = "NONE"


class GoogleCalendar(BaseCalendar):
    name = "GOOGLE"   # not connected: no OAuth client registered


class Microsoft365Calendar(BaseCalendar):
    name = "MICROSOFT"   # not connected: no Entra app registered


class MockCalendar(BaseCalendar):
    name = "MOCK"
    connected = True

    def __init__(self, *, fail_create: bool = False):
        self.fail_create = fail_create

    async def busy(self, db, rep_id, start, end):
        rows = (await db.execute(select(SalesCalendarBlock).where(
            and_(SalesCalendarBlock.start_at < end, SalesCalendarBlock.end_at > start,
                 (SalesCalendarBlock.admin_user_id == rep_id) if rep_id else SalesCalendarBlock.admin_user_id.is_(None))
        ))).scalars().all()
        return [(r.start_at, r.end_at) for r in rows] + await _appointment_busy(db, rep_id, start, end)

    async def create_event(self, db, rep_id, start, end, title):
        if self.fail_create:
            raise CalendarError("mock calendar refused the event")
        return f"mock-evt-{uuid.uuid4().hex[:16]}"

    async def cancel_event(self, event_id: str) -> None:
        return None


async def _appointment_busy(db, rep_id, start, end):
    cond = [SalesAppointment.start_at < end, SalesAppointment.end_at > start, SalesAppointment.status.in_(BUSY_STATUSES)]
    cond.append(SalesAppointment.assigned_admin_user_id == rep_id if rep_id else SalesAppointment.assigned_admin_user_id.is_(None))
    rows = (await db.execute(select(SalesAppointment.start_at, SalesAppointment.end_at).where(*cond))).all()
    return [(a, b) for a, b in rows]


def mock_calendar_allowed() -> bool:
    """The MOCK calendar mints event ids that do not exist anywhere: development/test only.
    Anywhere else a booking without a connected calendar must stay PENDING_REQUEST."""
    return get_settings().ENVIRONMENT in ("development", "test")


def default_calendar_name() -> str:
    return "MOCK" if mock_calendar_allowed() else "NONE"


def resolve_calendar_name(requested: str | None, *, fails: bool = False) -> str:
    """The calendar a request may use. None -> the environment default. Raises 422 for MOCK /
    `calendar_fails` outside development/test (BUG-0252 / pre-staging fix 1)."""
    if fails and not mock_calendar_allowed():
        raise AppError("TEST_FLAG_NOT_ALLOWED", "calendar_fails is a test switch and is only available in development/test", 422)
    name = (requested or default_calendar_name()).upper()
    if name not in CALENDAR_PROVIDERS:
        raise AppError("INVALID_VALUE", f"calendar must be one of {', '.join(CALENDAR_PROVIDERS)}", 422)
    if name == "MOCK" and not mock_calendar_allowed():
        raise AppError("MOCK_CALENDAR_NOT_ALLOWED", "The MOCK calendar is only available in development/test; "
                       "with no calendar connected a booking stays a pending request", 422)
    return name


def provider_connected(name: str | None) -> bool:
    """Whether a stored provider name can currently confirm bookings. Only the MOCK calendar
    (development/test) is ever connected: the Google / Microsoft adapters do not exist yet."""
    return (name or "").upper() == "MOCK" and mock_calendar_allowed()


def stored_calendar(name: str | None, *, fail_create: bool = False) -> BaseCalendar:
    """The calendar that holds an EXISTING event, for cancelling or changing it. A MOCK calendar that is not allowed here
    (a legacy row from development) simply means "not connected": a no-op, never an error. An opt-out or a cancellation
    must never be blocked by it (review M2)."""
    if (name or "").upper() == "MOCK" and not mock_calendar_allowed():
        return NoCalendar()
    return get_calendar(name, fail_create=fail_create)


def get_calendar(name: str | None, *, fail_create: bool = False) -> BaseCalendar:
    n = (name or "NONE").upper()
    if n == "MOCK":
        if not mock_calendar_allowed():
            raise AppError("MOCK_CALENDAR_NOT_ALLOWED", "The MOCK calendar is only available in development/test", 422)
        return MockCalendar(fail_create=fail_create)
    if n == "GOOGLE":
        return GoogleCalendar()
    if n == "MICROSOFT":
        return Microsoft365Calendar()
    return NoCalendar()


def slot_reason(start: datetime, minutes: int, now: datetime, extra_holidays: frozenset | set = frozenset(),
                hours: dict[int, tuple[time, time]] | None = None) -> str | None:
    """Why a demo slot cannot be offered (None = fine). `hours` is the rep's configured working hours
    (weekday -> (start, end)); None means the default Monday-Friday 09:00-17:00."""
    local = start.astimezone(SAST)
    end = local + timedelta(minutes=minutes)
    if start <= now + timedelta(hours=1):
        return "TOO_SOON"
    if local.date() in sa_public_holidays(local.year) or local.date() in extra_holidays:
        return "OUTSIDE_DEMO_HOURS"
    window = (hours or DEFAULT_HOURS).get(local.weekday())
    if window is None:
        return "OUTSIDE_DEMO_HOURS"
    if local.time() < window[0] or end.time() > window[1] or end.date() != local.date():
        return "OUTSIDE_DEMO_HOURS"
    return None


async def rep_hours(db: AsyncSession, rep_id) -> dict[int, tuple[time, time]] | None:
    """The rep's configured hours, or None when they have none (then the default applies)."""
    if rep_id is None:
        return None
    rows = (await db.execute(select(SalesRepWorkingHours).where(SalesRepWorkingHours.admin_user_id == rep_id))).scalars().all()
    return {r.weekday: (r.start_time, r.end_time) for r in rows} or None


def _say_time(t: time) -> str:
    return f"{t.hour % 12 or 12}" if t.minute == 0 else f"{t.hour % 12 or 12}:{t.minute:02d}"


def describe_hours(hours: dict[int, tuple[time, time]] | None) -> str:
    """How Mia says the rep's hours: "weekdays between 9 and 5" for the default, otherwise the real days and times."""
    if not hours:
        return "weekdays between 9 and 5"
    groups: list[list] = []
    for d in sorted(hours):
        if groups and groups[-1][2] == hours[d] and groups[-1][1] == d - 1:
            groups[-1][1] = d
        else:
            groups.append([d, d, hours[d]])
    parts = []
    for a, b, (st, en) in groups:
        days = DAY_NAMES[a] if a == b else f"{DAY_NAMES[a]} to {DAY_NAMES[b]}"
        parts.append(f"{days} between {_say_time(st)} and {_say_time(en)}")
    return " and ".join(parts)


def _overlaps(start, end, busy) -> bool:
    return any(s < end and e > start for s, e in busy)


async def check_slot(cal: BaseCalendar, db: AsyncSession, rep_id, start: datetime, minutes: int, now: datetime
                     ) -> tuple[bool, str | None, list[datetime]]:
    """(available, reason, up to 2 alternative starts)."""
    end = start + timedelta(minutes=minutes)
    holidays = await _extra_holidays(db)
    hours = await rep_hours(db, rep_id)
    reason = slot_reason(start, minutes, now, holidays, hours)
    if reason is None:
        if not _overlaps(start, end, await cal.busy(db, rep_id, start, end)):
            return True, None, []
        reason = "CONFLICT"
    return False, reason, await find_alternatives(cal, db, rep_id, start, minutes, now)


async def _extra_holidays(db: AsyncSession) -> set:
    """Ad hoc proclaimed days from settings: they block demo slots exactly as they block calls."""
    return compliance.extra_holidays(await compliance.get_settings_row(db))


async def find_alternatives(cal, db, rep_id, near: datetime, minutes: int, now: datetime, limit: int = 2) -> list[datetime]:
    holidays = await _extra_holidays(db)
    hours = await rep_hours(db, rep_id)
    local = near.astimezone(SAST)
    base = max(local, now.astimezone(SAST) + timedelta(hours=2))
    cursor = base.replace(minute=0 if base.minute < 30 else 30, second=0, microsecond=0)
    horizon_end = cursor + timedelta(days=14)
    busy = await cal.busy(db, rep_id, cursor, horizon_end)
    out: list[datetime] = []
    while cursor < horizon_end and len(out) < limit:
        if slot_reason(cursor, minutes, now, holidays, hours) is None and not _overlaps(cursor, cursor + timedelta(minutes=minutes), busy):
            out.append(cursor)
            busy.append((cursor, cursor + timedelta(minutes=minutes)))   # keep the two offers apart
            cursor += timedelta(minutes=minutes)
            continue
        cursor += SLOT_STEP
    return out


async def lock_rep(db: AsyncSession, rep_id) -> None:
    """Serialise bookings per rep for the rest of the transaction."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"sales-rep:{rep_id or 'unassigned'}"})
