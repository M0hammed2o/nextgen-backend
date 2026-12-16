"""
/admin/sales-assistant/mail - Mia's email inbox, drafts, consultations and daily summary.
SUPER_ADMIN only, same gate as the rest of Mia (404 while SALES_ASSISTANT_ENABLED is off). Decrypted personal data
is only returned by the detail routes, and every such read is audited (ids only).
Simulation by default: 'simulate-inbound' is refused once the live mailbox is configured.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.api.v1.routes_sales_assistant import sales_admin
from admin_api.app.sales import identity
from admin_api.app.sales.auditlog import audit, audit_read
from admin_api.app.sales.mail import engine
from admin_api.app.sales.mail.providers import get_providers, live_configured, simulated_mailbox
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError, NotFoundError
from backend.app.core.rbac import AuthUser
from backend.app.db.session import get_db
from shared.models.mia_email import MiaConsultationRequest, MiaEmailMessage, MiaEmailOutbox, MiaEmailThread, MiaMailboxState
from shared.utils.time import utc_now

router = APIRouter(prefix="/admin/sales-assistant/mail", tags=["admin-mia-mail"], dependencies=[Depends(sales_admin)])


class ApproveBody(BaseModel):
    body: str | None = Field(None, min_length=20, max_length=10000)
    acknowledge_flags: bool = False


class ThreadStatusBody(BaseModel):
    status: Literal["OPEN", "ESCALATED", "CLOSED"]
    reason: str | None = Field(None, max_length=300)


class ConfirmBody(BaseModel):
    start_at: datetime | None = None
    note: str | None = Field(None, max_length=2000)
    customer_confirmed: bool = False          # the customer chose / agreed to this time (required to confirm or move)
    own_calendar_checked: bool = False        # required while no calendar is connected
    meeting_format: Literal["VIDEO", "PHONE", "IN_PERSON"] = "VIDEO"
    reason: str | None = Field(None, max_length=300)


class SimulateBody(BaseModel):
    from_address: EmailStr
    from_name: str = Field("Test Sender", max_length=100)
    subject: str = Field(..., max_length=300)
    body: str = Field(..., min_length=1, max_length=20000)
    in_reply_to: str | None = Field(None, max_length=998)


def _thread_out(t: MiaEmailThread, *, decrypt: bool) -> dict:
    return {"id": str(t.id), "status": t.status, "category": t.category, "escalation_reason": t.escalation_reason,
            "lead_id": str(t.lead_id) if t.lead_id else None, "enquiry_id": str(t.enquiry_id) if t.enquiry_id else None,
            "last_message_at": t.last_message_at.isoformat(),
            "subject": identity.dec(t.subject_enc) if decrypt else None,
            "counterpart": identity.dec(t.counterpart_email_enc) if decrypt else None}


def _outbox_out(o: MiaEmailOutbox, *, decrypt: bool) -> dict:
    return {"id": str(o.id), "kind": o.kind, "status": o.status, "requires_approval": o.requires_approval,
            "guard_flags": o.guard_flags or [], "due_at": o.next_attempt_at.isoformat() if o.next_attempt_at else None,
            "sent_at": o.sent_at.isoformat() if o.sent_at else None, "bounce_detail": o.bounce_detail, "simulated": o.simulated,
            "attempts": o.attempts, "last_error": o.last_error,
            "to": identity.dec(o.to_enc) if decrypt else None, "subject": identity.dec(o.subject_enc) if decrypt else None,
            "body": identity.dec(o.body_enc) if decrypt else None}


@router.get("/status")
async def mail_status(db: AsyncSession = Depends(get_db)):
    s = get_settings()
    st = await db.get(MiaMailboxState, 1)
    return {"enabled": s.MIA_EMAIL_ENABLED, "live": live_configured(s), "auto_send_categories": s.MIA_AUTO_SEND_CATEGORIES,
            "last_polled_at": st.last_polled_at.isoformat() if st and st.last_polled_at else None}


@router.get("/threads")
async def list_threads(status: str | None = Query(None), limit: int = Query(100, ge=1, le=500), db: AsyncSession = Depends(get_db)):
    q = select(MiaEmailThread).order_by(MiaEmailThread.last_message_at.desc()).limit(limit)
    if status:
        q = q.where(MiaEmailThread.status == status)
    return {"data": [_thread_out(t, decrypt=False) for t in (await db.execute(q)).scalars().all()]}


@router.get("/threads/{thread_id}")
async def get_thread(thread_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    t = await db.get(MiaEmailThread, thread_id)
    if t is None:
        raise NotFoundError("Thread not found")
    msgs = (await db.execute(select(MiaEmailMessage).where(MiaEmailMessage.thread_id == t.id).order_by(MiaEmailMessage.received_at))).scalars().all()
    outs = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.thread_id == t.id).order_by(MiaEmailOutbox.created_at))).scalars().all()
    audit_read(db, user.user_id, "mail.thread", "mia_email_thread", t.id, {"messages": len(msgs)})
    await db.commit()
    return {"thread": _thread_out(t, decrypt=True),
            "messages": [{"id": str(m.id), "direction": m.direction, "received_at": m.received_at.isoformat(),
                          "classification": m.classification, "confidence": m.confidence, "injection_flags": m.injection_flags or [],
                          "attachments": m.attachments or [], "from": identity.dec(m.from_enc), "subject": identity.dec(m.subject_enc),
                          "body": identity.dec(m.body_enc), "untrusted": m.direction == "IN"} for m in msgs],
            "outbox": [_outbox_out(o, decrypt=True) for o in outs]}


@router.get("/drafts")
async def list_drafts(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.status == "DRAFT", MiaEmailOutbox.next_attempt_at <= utc_now())
                             .order_by(MiaEmailOutbox.next_attempt_at))).scalars().all()
    return {"data": [_outbox_out(o, decrypt=False) | {"thread_id": str(o.thread_id) if o.thread_id else None} for o in rows]}


async def _outbox(db, oid: uuid.UUID) -> MiaEmailOutbox:
    o = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.id == oid).with_for_update())).scalar_one_or_none()
    if o is None:
        raise NotFoundError("Message not found")
    return o


@router.post("/outbox/{outbox_id}/approve")
async def approve(outbox_id: uuid.UUID, body: ApproveBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    o = await engine.approve(db, await _outbox(db, outbox_id), user.user_id, utc_now(), body=body.body,
                             acknowledge_flags=body.acknowledge_flags)
    await db.commit()
    return _outbox_out(o, decrypt=False)


class RequeueBody(BaseModel):
    checked_sent_folder: bool = False      # the person confirmed the e-mail is NOT in Mia's Sent folder


@router.post("/outbox/{outbox_id}/requeue")
async def requeue(outbox_id: uuid.UUID, body: RequeueBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    """Re-send a FAILED e-mail. When its delivery is uncertain (interrupted send), only after a person has checked that
    it is not already in the Sent folder. Every send-time check (suppression, pause, campaign final check) runs again."""
    o = await _outbox(db, outbox_id)
    if o.status != "FAILED":
        raise AppError("NOT_FAILED", "Only a failed message can be re-queued", 409)
    if (o.last_error or "").startswith("delivery uncertain") and not body.checked_sent_folder:
        raise AppError("CHECK_SENT_FOLDER", "This e-mail may already have been delivered: check the Sent folder first", 422)
    o.status, o.last_error, o.attempts, o.next_attempt_at = "APPROVED", None, 0, utc_now()
    audit(db, user.user_id, "mail.requeued", "mia_email_outbox", o.id, {"kind": o.kind, "checked_sent_folder": body.checked_sent_folder})
    await db.commit()
    return _outbox_out(o, decrypt=False)


@router.post("/outbox/{outbox_id}/cancel")
async def cancel(outbox_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    o = await _outbox(db, outbox_id)
    if o.status not in ("DRAFT", "APPROVED"):
        raise AppError("NOT_CANCELLABLE", "Only a draft or a queued message can be cancelled", 409)
    o.status = "CANCELLED"
    audit(db, user.user_id, "mail.cancelled", "mia_email_outbox", o.id, {"kind": o.kind})
    await db.commit()
    return _outbox_out(o, decrypt=False)


@router.post("/threads/{thread_id}/status")
async def set_thread_status(thread_id: uuid.UUID, body: ThreadStatusBody, user: AuthUser = Depends(sales_admin),
                            db: AsyncSession = Depends(get_db)):
    t = await db.get(MiaEmailThread, thread_id)
    if t is None:
        raise NotFoundError("Thread not found")
    if t.status == "SUPPRESSED":
        raise AppError("SUPPRESSED", "This person unsubscribed; the conversation stays closed to Mia", 409)
    t.status = body.status
    if body.status == "ESCALATED":
        t.escalation_reason = (body.reason or "escalated by an administrator")[:300]
    audit(db, user.user_id, "mail.thread_status", "mia_email_thread", t.id, {"status": body.status})
    await db.commit()
    return _thread_out(t, decrypt=False)


@router.post("/threads/{thread_id}/confirm-unsubscribe")
async def confirm_unsubscribe(thread_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    """A person confirms an opt-out Mia could not verify (no conversation tie, no DMARC pass)."""
    from admin_api.app.sales import service
    t = (await db.execute(select(MiaEmailThread).where(MiaEmailThread.id == thread_id).with_for_update())).scalar_one_or_none()
    if t is None:
        raise NotFoundError("Thread not found")
    addr = identity.dec(t.counterpart_email_enc)
    if not addr:
        raise AppError("NO_ADDRESS", "This conversation has no sender address", 409)
    await service.add_suppression(db, phone=None, email=addr, reason="OPT_OUT_REQUEST", note="email request (confirmed by admin)",
                                  actor=user.user_id)
    await engine._cancel_queued(db, to_hash=engine._hash(addr), why="unsubscribed")
    t.status = "SUPPRESSED"
    audit(db, user.user_id, "mail.unsubscribe_confirmed", "mia_email_thread", t.id, {})
    await db.commit()
    return _thread_out(t, decrypt=False)


@router.get("/consultations")
async def list_consultations(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(MiaConsultationRequest).order_by(MiaConsultationRequest.created_at.desc()).limit(200))).scalars().all()
    return {"data": [{"id": str(r.id), "thread_id": str(r.thread_id), "lead_id": str(r.lead_id) if r.lead_id else None,
                      "status": r.status, "proposed_slots": r.proposed_slots or [],
                      "confirmed_start_at": r.confirmed_start_at.isoformat() if r.confirmed_start_at else None,
                      "appointment_id": str(r.appointment_id) if r.appointment_id else None} for r in rows]}


@router.post("/consultations/{cid}/{action}")
async def consultation_action(cid: uuid.UUID, action: Literal["confirm", "reschedule", "decline", "cancel"],
                              body: ConfirmBody | None = None, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    from admin_api.app.sales import consultations
    r = (await db.execute(select(MiaConsultationRequest).where(MiaConsultationRequest.id == cid).with_for_update())).scalar_one_or_none()
    if r is None:
        raise NotFoundError("Consultation request not found")
    body = body or ConfirmBody()
    st, now, sim = get_settings(), utc_now(), not live_configured(get_settings())
    if action in ("confirm", "reschedule") and body.start_at is None:
        raise AppError("START_REQUIRED", "Give the agreed start time", 422)
    if action == "confirm":
        await consultations.confirm(db, st, r, start=body.start_at, actor=user.user_id, now=now, simulated=sim,
                                    customer_confirmed=body.customer_confirmed, own_calendar_checked=body.own_calendar_checked,
                                    meeting_format=body.meeting_format)
        r.note_enc = identity.enc(body.note) if body.note else r.note_enc
    elif action == "reschedule":
        await consultations.reschedule(db, st, r, start=body.start_at, actor=user.user_id, now=now, simulated=sim,
                                       customer_confirmed=body.customer_confirmed, own_calendar_checked=body.own_calendar_checked)
    elif action == "cancel":
        await consultations.cancel(db, st, r, actor=user.user_id, now=now, reason=body.reason, simulated=sim)
    else:
        if r.status in ("CONFIRMED", "DECLINED", "CANCELLED"):
            raise AppError("ALREADY_DECIDED", f"This request is already {r.status.lower()}", 409)
        r.status = "DECLINED"
        audit(db, user.user_id, "mail.consultation_decline", "mia_consultation_request", r.id, {})
    await db.commit()
    return {"id": str(r.id), "status": r.status, "appointment_id": str(r.appointment_id) if r.appointment_id else None,
            "confirmed_start_at": r.confirmed_start_at.isoformat() if r.confirmed_start_at else None}


@router.post("/simulate-inbound")
async def simulate_inbound(body: SimulateBody, user: AuthUser = Depends(sales_admin)):
    if live_configured(get_settings()):
        raise AppError("LIVE_MAILBOX", "Simulation is disabled while the live mailbox is configured", 409)
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"] = f"{body.from_name} <{body.from_address}>"
    m["To"], m["Subject"] = get_settings().MIA_FROM_ADDRESS, body.subject
    m["Message-ID"] = f"<sim-{uuid.uuid4()}@simulated.invalid>"
    if body.in_reply_to:
        m["In-Reply-To"] = m["References"] = body.in_reply_to
    m.set_content(body.body)
    uid = simulated_mailbox().deliver(m.as_bytes())
    return {"queued_uid": uid, "simulated": True}


@router.post("/run-cycle")
async def run_cycle(user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    mailbox, sender = get_providers(s)
    res = await engine.run_cycle(db, s, mailbox, sender, utc_now())
    audit(db, user.user_id, "mail.run_cycle", "mia_mailbox", None, {"live": res["live"]})
    await db.commit()
    return res


@router.get("/daily-summary")
async def daily_summary_preview(db: AsyncSession = Depends(get_db)):
    return {"lines": await engine.summary_lines(db, utc_now())}
