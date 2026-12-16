"""
Free-consultation booking for e-mail conversations, on top of the existing demo-booking service (service.py:
book_appointment / change_appointment - rep advisory lock, working hours, public holidays, calendar busy time, and the
no-overlap exclusion constraint). Nothing here books, moves or cancels anything on its own: every action is a
super-admin's, through routes_mia_mail.

Rules:
  * Never confirm without (a) an availability check that passes, including the buffer around the meeting, and
    (b) the customer's confirmation - the admin must state that the customer chose this time (`customer_confirmed`).
  * Times are Africa/Johannesburg. Duration MIA_CONSULTATION_MINUTES, buffer MIA_CONSULTATION_BUFFER_MINUTES before and
    after, working hours from sales_rep_working_hours for MIA_CONSULTATION_REP_ID (default Mon-Fri 09:00-17:00).
  * No calendar connected (production today: the Google/Microsoft adapters are placeholders) -> the appointment is a
    PENDING_REQUEST that still blocks the slot; the admin must additionally confirm they checked their own calendar.
  * Customer e-mails (confirmation, reschedule, cancellation, reminder) go through the Mia outbox, so every send-time
    check applies (pause, suppression). The founder is notified of every change.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import calendar as cal
from admin_api.app.sales import identity, service
from admin_api.app.sales.auditlog import audit
from admin_api.app.sales.mail import engine, respond
from backend.app.core.errors import AppError
from shared.models.mia_email import MiaConsultationRequest, MiaEmailOutbox, MiaEmailThread
from shared.models.sales_assistant import PRODUCT_KEYS, SalesAppointment, SalesLead

REMINDER_BEFORE = timedelta(hours=24)


def minutes(settings) -> int:
    return int(getattr(settings, "MIA_CONSULTATION_MINUTES", 30) or 30)


def buffer(settings) -> timedelta:
    return timedelta(minutes=int(getattr(settings, "MIA_CONSULTATION_BUFFER_MINUTES", 15) or 0))


def rep_id(settings) -> uuid.UUID:
    raw = getattr(settings, "MIA_CONSULTATION_REP_ID", "") or ""
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise AppError("NO_CONSULTANT", "Set MIA_CONSULTATION_REP_ID to the admin whose calendar takes consultations", 409) from None


async def buffer_clear(db: AsyncSession, calendar, rep, start: datetime, settings, *, ignore: uuid.UUID | None = None) -> bool:
    b = buffer(settings)
    if not b:
        return True
    end = start + timedelta(minutes=minutes(settings))
    busy = await calendar.busy(db, rep, start - b, end + b)
    if ignore is not None:
        own = await db.get(SalesAppointment, ignore)
        busy = [x for x in busy if not (own and x == (own.start_at, own.end_at))]
    return not any(s < end + b and e > start - b for s, e in busy)


async def free_slots(db: AsyncSession, settings, now: datetime, near: datetime, limit: int = 3) -> list[datetime]:
    """Real open slots (hours, holidays, calendar, buffer) - the only times Mia ever offers."""
    rep = rep_id(settings)
    calendar = cal.get_calendar(cal.default_calendar_name())
    out = []
    for s in await cal.find_alternatives(calendar, db, rep, near, minutes(settings), now, limit=limit * 4):
        if await buffer_clear(db, calendar, rep, s, settings):
            out.append(s)
        if len(out) >= limit:
            break
    return out


async def _lead_for_thread(db: AsyncSession, th: MiaEmailThread) -> SalesLead:
    """The thread's lead, or a new INBOUND_ENQUIRY lead for the person who wrote to us (they contacted us; this records
    them so the appointment has an owner - it is NOT marketing consent)."""
    if th.lead_id:
        return await service.get_lead(db, th.lead_id)
    email = identity.dec(th.counterpart_email_enc) or ""
    domain = email.split("@")[-1] if "@" in email else "unknown"
    try:
        lead = await service.create_lead(db, {"business_name": f"E-mail enquiry ({domain})", "email": email,
                                              "source": "INBOUND_ENQUIRY", "source_detail": "Mia e-mail consultation request"}, None)
    except service.DuplicateLead as e:
        lead = await service.get_lead(db, uuid.UUID(e.details["existing_lead_id"]))
    th.lead_id = lead.id
    return lead


def _demo_type(lead: SalesLead) -> str:
    for p in lead.products_of_interest or []:
        if p in PRODUCT_KEYS:
            return p
    return "POS"


def _mail(db, settings, th: MiaEmailThread, subject: str, lines: list[str], now: datetime, *, kind: str = "REPLY",
          due: datetime | None = None, simulated: bool) -> MiaEmailOutbox:
    body = "\n".join(lines + ["", respond.SIGNATURE])
    return engine.queue(db, settings, kind=kind, to=identity.dec(th.counterpart_email_enc) or "", subject=subject, body=body,
                        thread=th, requires_approval=False, due=due or now, simulated=simulated)


async def _cancel_reminders(db: AsyncSession, th: MiaEmailThread) -> None:
    await db.execute(update(MiaEmailOutbox).where(MiaEmailOutbox.thread_id == th.id, MiaEmailOutbox.kind == "REMINDER",
                                                  MiaEmailOutbox.status.in_(("DRAFT", "APPROVED")))
                     .values(status="CANCELLED", last_error="consultation changed"))


def _schedule_reminder(db, settings, th, start: datetime, now: datetime, simulated: bool) -> None:
    at = start - REMINDER_BEFORE
    if at > now:
        _mail(db, settings, th, "Reminder: your NextGen Intelligence consultation",
              [f"Good day,", "", "I'm Mia, NextGen Intelligence's AI assistant. This is a reminder of your free consultation "
               f"on {respond._when(start)} (South African time).", "If you need to change it, simply reply to this e-mail."],
              now, kind="REMINDER", due=at, simulated=simulated)


async def confirm(db: AsyncSession, settings, r: MiaConsultationRequest, *, start: datetime, actor: uuid.UUID, now: datetime,
                  customer_confirmed: bool, own_calendar_checked: bool = False, meeting_format: str = "VIDEO",
                  simulated: bool = True) -> SalesAppointment:
    if not customer_confirmed:
        raise AppError("CUSTOMER_CONFIRMATION_REQUIRED", "Confirm only a time the customer has chosen or agreed to", 422)
    if r.status in ("CONFIRMED", "DECLINED", "CANCELLED"):
        raise AppError("ALREADY_DECIDED", f"This request is already {r.status.lower()}", 409)
    rep = rep_id(settings)
    calendar = cal.get_calendar(cal.default_calendar_name())
    if not calendar.connected and not own_calendar_checked:
        raise AppError("CHECK_OWN_CALENDAR", "No calendar is connected: confirm that you checked your own calendar", 422)
    th = await db.get(MiaEmailThread, r.thread_id)
    lead = await _lead_for_thread(db, th)
    await cal.lock_rep(db, rep)
    if not await buffer_clear(db, calendar, rep, start, settings):
        raise AppError("SLOT_UNAVAILABLE", "That time is too close to another meeting (buffer)", 409, details={"reason": "BUFFER"})
    appt, _ = await service.book_appointment(db, lead=lead, call_id=None, rep_id=rep, start=start, minutes=minutes(settings),
                                             demo_type=_demo_type(lead), meeting_format=meeting_format, contact_method="EMAIL",
                                             calendar=calendar, actor=actor, now=now, notes="Free consultation (Mia e-mail)")
    r.status, r.confirmed_start_at, r.confirmed_by_admin_user_id, r.appointment_id = "CONFIRMED", start, actor, appt.id
    _mail(db, settings, th, "Your NextGen Intelligence consultation is confirmed",
          ["Good day,", "", "I'm Mia, NextGen Intelligence's AI assistant. Thank you for confirming. Your free consultation is "
           f"booked for {respond._when(start)} (South African time), {meeting_format.lower().replace('_', ' ')}, for about "
           f"{minutes(settings)} minutes.", "If you need to change or cancel it, simply reply to this e-mail."], now, simulated=simulated)
    _schedule_reminder(db, settings, th, start, now, simulated)
    engine._founder(db, settings, th, "Consultation confirmed", [f"Time: {respond._when(start)} SAST", f"Appointment: {appt.id}",
                                                                 f"Calendar: {appt.calendar_provider} ({appt.status})"], now, simulated)
    audit(db, actor, "mail.consultation_confirmed", "mia_consultation_request", r.id, {"appointment_id": str(appt.id)})
    return appt


async def reschedule(db: AsyncSession, settings, r: MiaConsultationRequest, *, start: datetime, actor: uuid.UUID, now: datetime,
                     customer_confirmed: bool, own_calendar_checked: bool = False, simulated: bool = True) -> SalesAppointment:
    if not customer_confirmed:
        raise AppError("CUSTOMER_CONFIRMATION_REQUIRED", "Move it only to a time the customer has agreed to", 422)
    if r.status != "CONFIRMED" or r.appointment_id is None:
        raise AppError("NOT_CONFIRMED", "Only a confirmed consultation can be rescheduled", 409)
    rep = rep_id(settings)
    calendar = cal.get_calendar(cal.default_calendar_name())
    if not calendar.connected and not own_calendar_checked:
        raise AppError("CHECK_OWN_CALENDAR", "No calendar is connected: confirm that you checked your own calendar", 422)
    await cal.lock_rep(db, rep)
    if not await buffer_clear(db, calendar, rep, start, settings, ignore=r.appointment_id):
        raise AppError("SLOT_UNAVAILABLE", "That time is too close to another meeting (buffer)", 409, details={"reason": "BUFFER"})
    old = await service.get_appointment(db, r.appointment_id)
    new = await service.change_appointment(db, old, "reschedule", actor=actor, now=now, new_start=start, reason="customer asked",
                                           calendar_name=cal.default_calendar_name())
    th = await db.get(MiaEmailThread, r.thread_id)
    r.confirmed_start_at, r.appointment_id = start, new.id
    await _cancel_reminders(db, th)
    _mail(db, settings, th, "Your NextGen Intelligence consultation has moved",
          ["Good day,", "", f"I'm Mia, NextGen Intelligence's AI assistant. As agreed, your free consultation is now on "
           f"{respond._when(start)} (South African time).", "If this does not suit you, simply reply to this e-mail."], now, simulated=simulated)
    _schedule_reminder(db, settings, th, start, now, simulated)
    engine._founder(db, settings, th, "Consultation rescheduled", [f"New time: {respond._when(start)} SAST"], now, simulated)
    audit(db, actor, "mail.consultation_rescheduled", "mia_consultation_request", r.id, {"appointment_id": str(new.id)})
    return new


async def cancel(db: AsyncSession, settings, r: MiaConsultationRequest, *, actor: uuid.UUID, now: datetime, reason: str | None,
                 notify_customer: bool = True, simulated: bool = True) -> None:
    if r.status == "CANCELLED":
        return
    th = await db.get(MiaEmailThread, r.thread_id)
    if r.appointment_id:
        appt = await service.get_appointment(db, r.appointment_id)
        if appt.status in ("PENDING_REQUEST", "CONFIRMED"):
            await service.change_appointment(db, appt, "cancel", actor=actor, now=now, reason=reason or "cancelled")
    was_confirmed = r.status == "CONFIRMED"
    r.status = "CANCELLED"
    await _cancel_reminders(db, th)
    if was_confirmed and notify_customer:
        _mail(db, settings, th, "Your NextGen Intelligence consultation has been cancelled",
              ["Good day,", "", "I'm Mia, NextGen Intelligence's AI assistant. Your free consultation has been cancelled. "
               "If you would like a new time, simply reply to this e-mail."], now, simulated=simulated)
    engine._founder(db, settings, th, "Consultation cancelled", [f"Reason: {reason or 'not given'}"], now, simulated)
    audit(db, actor, "mail.consultation_cancelled", "mia_consultation_request", r.id, {})
