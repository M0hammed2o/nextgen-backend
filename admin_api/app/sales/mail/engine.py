"""
Mia's email cycle: ingest -> thread -> classify -> act -> send approved -> follow-ups -> daily summary.

What Mia may do is fixed here, by category (never by anything written in an email or returned by a model):

  UNSUBSCRIBE          -> add to the shared do-not-contact list (sales_suppressions), cancel queued mail, no reply
  BOUNCE               -> mark the outbound message bounced; permanent (5.x.x) -> HARD_BOUNCE suppression
  AUTO_REPLY / SPAM    -> recorded, no reply
  escalated categories -> thread ESCALATED + founder notification; no reply drafted
  CONSULTATION_REQUEST -> consultation request (+ real free slots when a rep calendar is configured), draft reply,
                          founder notification
  SALES_ENQUIRY        -> knowledge-grounded draft reply
  anything flagged by the injection guard -> escalated, never auto-answered

Customer-facing mail is a DRAFT a super-admin approves, unless its category is in MIA_AUTO_SEND_CATEGORIES and the
outbound guard raised nothing. Founder notifications and the daily summary go to our own address without approval.
The do-not-contact list is re-checked immediately before every customer-facing send.

Delivery is at-least-once with a stable Message-ID per outbox row (lease-claimed, committed per message), the
same model as backend/app/marketing/mailer.py.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import identity, service
from admin_api.app.sales.auditlog import audit
from admin_api.app.sales.mail import respond
from admin_api.app.sales.mail.classify import ESCALATE, Classification, ModelClassifier, classify
from admin_api.app.sales.mail.guard import outbound_flags
from admin_api.app.sales.mail.parse import ParsedEmail, parse
from admin_api.app.sales.mail.providers import Mailbox, Sender
from admin_api.app.services.ai_email_suppression import suppression_for
from shared.models.mia_email import (
    MiaConsultationRequest,
    MiaEmailMessage,
    MiaEmailOutbox,
    MiaEmailThread,
    MiaMailboxState,
)
from shared.models.sales_assistant import SalesLead

logger = logging.getLogger("nextgen.mia.mail")
SAST = ZoneInfo("Africa/Johannesburg")
FETCH_LIMIT = 50
SEND_BATCH = 20
from backend.app.marketing.mailer import LEASE  # noqa: E402  derived from SMTP timeouts; see mailer.py
MAX_ATTEMPTS = 8
RUN_BUDGET_SECONDS = 45
_ENQUIRY_REF = re.compile(r"<enquiry-([0-9a-f-]{36})-(?:ack|notify)@", re.I)
CUSTOMER_KINDS = ("REPLY", "FOLLOW_UP", "CAMPAIGN", "REMINDER")


# ── helpers ─────────────────────────────────────────────────────────────────

def _domain(settings) -> str:
    return settings.MIA_FROM_ADDRESS.split("@")[-1]


def _hash(addr: str | None) -> str | None:
    em = identity.normalize_email(addr) if addr else None
    return identity.email_hash(em) if em else None


def add_business_days(start: datetime, days: int) -> datetime:
    from admin_api.app.sales.compliance import sa_public_holidays
    d = start.astimezone(SAST)
    left = days
    while left > 0:
        d += timedelta(days=1)
        if d.weekday() < 5 and d.date() not in sa_public_holidays(d.year):
            left -= 1
    return d.replace(hour=9, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


async def _state(db: AsyncSession) -> MiaMailboxState:
    st = (await db.execute(select(MiaMailboxState).where(MiaMailboxState.id == 1).with_for_update())).scalar_one_or_none()
    if st is None:
        st = MiaMailboxState(id=1, last_uid=0)
        db.add(st)
        await db.flush()
    return st


async def _find_thread(db: AsyncSession, p: ParsedEmail) -> MiaEmailThread | None:
    refs = [r for r in ([p.in_reply_to] + list(reversed(p.references))) if r]
    if not refs:
        return None
    tid = (await db.execute(select(MiaEmailMessage.thread_id).where(MiaEmailMessage.message_id.in_(refs)).limit(1))).scalar_one_or_none()
    if tid is None:
        tid = (await db.execute(select(MiaEmailOutbox.thread_id).where(MiaEmailOutbox.message_id.in_(refs),
                                                                        MiaEmailOutbox.thread_id.is_not(None)).limit(1))).scalar_one_or_none()
    return await db.get(MiaEmailThread, tid) if tid else None


def _enquiry_from_refs(p: ParsedEmail) -> uuid.UUID | None:
    for r in [p.in_reply_to or ""] + p.references:
        m = _ENQUIRY_REF.search(r)
        if m:
            return uuid.UUID(m.group(1))
    return None


async def _lead_for(db: AsyncSession, addr: str | None) -> uuid.UUID | None:
    em = identity.normalize_email(addr) if addr else None
    if not em:
        return None
    return (await db.execute(select(SalesLead.id).where(SalesLead.email_hash.in_(identity.email_hashes(em))).limit(1))).scalar_one_or_none()


def queue(db: AsyncSession, settings, *, kind: str, to: str, subject: str, body: str, thread: MiaEmailThread | None,
          in_reply_to: str | None = None, references: list[str] | None = None, requires_approval: bool,
          due: datetime, simulated: bool, product_key: str | None = None) -> MiaEmailOutbox:
    oid = uuid.uuid4()
    flags = outbound_flags(body, counterparty=to, product_key=product_key) if kind in CUSTOMER_KINDS else []
    if flags:
        requires_approval = True       # a flagged draft always goes to a person
    row = MiaEmailOutbox(
        id=oid, thread_id=thread.id if thread else None, kind=kind, to_enc=identity.enc(to), to_hash=_hash(to),
        subject_enc=identity.enc(subject[:300]), body_enc=identity.enc(body), message_id=f"<mia-{oid}@{_domain(settings)}>",
        in_reply_to=in_reply_to, references=references or None, requires_approval=requires_approval,
        status="DRAFT" if requires_approval else "APPROVED", next_attempt_at=due, guard_flags=flags or None,
        simulated=simulated,
    )
    db.add(row)
    return row


def _founder(db, settings, thread: MiaEmailThread | None, subject: str, lines: list[str], now: datetime, simulated: bool) -> None:
    queue(db, settings, kind="FOUNDER_NOTIFICATION", to=settings.MARKETING_CONTACT_NOTIFY_TO, subject=f"[Mia] {subject}",
          body="\n".join(lines + ["", "Open the Mia inbox in the admin suite to review."]), thread=thread,
          requires_approval=False, due=now, simulated=simulated)


async def _cancel_queued(db: AsyncSession, *, thread_id=None, to_hash: str | None = None, kinds=CUSTOMER_KINDS, why: str) -> int:
    conds = [MiaEmailOutbox.status.in_(("DRAFT", "APPROVED")), MiaEmailOutbox.kind.in_(kinds)]
    target = [c for c in ((MiaEmailOutbox.thread_id == thread_id) if thread_id else None,
                          (MiaEmailOutbox.to_hash == to_hash) if to_hash else None) if c is not None]
    if not target:
        return 0
    res = await db.execute(update(MiaEmailOutbox).where(*conds, or_(*target)).values(status="CANCELLED", last_error=why[:300]))
    return res.rowcount or 0


# ── ingest ──────────────────────────────────────────────────────────────────

async def _handle_bounce(db: AsyncSession, p: ParsedEmail, now: datetime) -> str:
    """Acts only on a delivery report for a message WE sent (matched by its Message-ID), and only ever on the address
    we recorded for that message. Anyone can forge a mailer-daemon email; an unmatched report changes nothing."""
    b = p.bounce
    row = None
    if b.original_message_id:
        row = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.message_id == b.original_message_id,
                                                             MiaEmailOutbox.status == "SENT"))).scalar_one_or_none()
    if row is None:
        logger.info("mia mail: delivery report not matching a sent message ignored")
        return "bounce_unmatched"
    if not b.permanent:
        row.bounce_detail = f"{b.status or 'unknown'} temporary"[:300]
        return "bounce"
    row.status, row.bounced_at = "BOUNCED", now
    row.bounce_detail = f"{b.status or 'unknown'} permanent"[:300]
    addr = identity.dec(row.to_enc)
    if row.kind in CUSTOMER_KINDS and addr:
        await service.add_suppression(db, phone=None, email=addr, reason="HARD_BOUNCE", note="delivery report", actor=None)
        await _cancel_queued(db, to_hash=_hash(addr), why="address bounced permanently")
        if row.thread_id:
            from admin_api.app.sales import campaign_mail
            await campaign_mail.on_thread_event(db, row.thread_id, "BOUNCED", now)
    return "bounce"


async def _history(db: AsyncSession, thread_id: uuid.UUID, exclude_message_id: str, limit: int = 6) -> list[str]:
    """Earlier messages of this conversation, oldest first, for the model's context (decrypted; never logged)."""
    rows = (await db.execute(select(MiaEmailMessage).where(MiaEmailMessage.thread_id == thread_id,
                                                            MiaEmailMessage.message_id != exclude_message_id)
                             .order_by(MiaEmailMessage.received_at.desc()).limit(limit))).scalars().all()
    out = []
    for m in reversed(rows):
        who = "Customer" if m.direction == "IN" else "NextGen"
        out.append(f"{who}: {(identity.dec(m.body_enc) or '')[:1200]}")
    return out


async def ingest_one(db: AsyncSession, settings, raw: bytes, uid: int | None, now: datetime, *, model: ModelClassifier | None,
                     simulated: bool, drafter=None) -> str:
    p = parse(raw, now=now)
    if (await db.execute(select(MiaEmailMessage.id).where(MiaEmailMessage.message_id == p.message_id))).scalar_one_or_none():
        return "duplicate"
    c: Classification = await classify(p, model)
    if p.from_addr and p.from_addr == settings.MIA_FROM_ADDRESS.lower():
        c.escalate, c.reasons = True, c.reasons + ["claims to be from Mia's own address (possible forgery)"]
    if c.category == "BOUNCE":
        return await _handle_bounce(db, p, now)
    thread = await _find_thread(db, p)
    spoof, new_thread = False, thread is None
    if thread is None:
        thread = MiaEmailThread(
            id=uuid.uuid4(), subject_enc=identity.enc(p.subject), counterpart_email_enc=identity.enc(p.from_addr or ""),
            counterpart_email_hash=_hash(p.from_addr) or "", lead_id=await _lead_for(db, p.from_addr),
            enquiry_id=_enquiry_from_refs(p), category=c.category, status="OPEN", last_message_at=now,
        )
        db.add(thread)
        await db.flush()      # no ORM relationship: the thread row must exist before its messages/outbox rows
    elif thread.counterpart_email_hash != (_hash(p.from_addr) or ""):
        # A reply into an existing conversation from a DIFFERENT address: possible spoofing. It is recorded and a
        # person is told; it changes nothing in the conversation (no cancel, no unsubscribe, no status change).
        spoof = True
        c.escalate, c.reasons = True, c.reasons + ["sender differs from the conversation's address"]
    db.add(MiaEmailMessage(
        thread_id=thread.id, direction="IN", message_id=p.message_id, in_reply_to=p.in_reply_to, references=p.references or None,
        from_enc=identity.enc(p.from_addr), subject_enc=identity.enc(p.subject), body_enc=identity.enc(p.text),
        attachments=p.attachments or None, received_at=p.date or now, classification=c.category, confidence=c.confidence,
        classifier=c.classifier, injection_flags=c.injection_flags or None, is_auto_reply=p.auto_reply, imap_uid=uid,
    ))
    if spoof:
        await db.flush()
        await _notify_escalation(db, settings, thread, c, p, now, simulated, reason="; ".join(c.reasons)[:300])
        return "escalated"
    thread.last_message_at = thread.last_inbound_at = now
    thread.category = c.category if c.category not in ("AUTO_REPLY", "OTHER") else (thread.category or c.category)
    await db.flush()
    # An unsubscribe is acted on automatically only when we can tie it to the address: a reply inside a conversation we
    # started with that same address, or a sender our mail server authenticated (DMARC pass). Anything else could be a
    # forgery aimed at silencing someone else, so a person confirms it (one click) -- it is never just ignored.
    verified_sender = (not new_thread and not spoof) or p.sender_authenticated
    if c.category == "UNSUBSCRIBE" and not verified_sender:
        await _cancel_queued(db, thread_id=thread.id, kinds=("FOLLOW_UP", "CAMPAIGN", "REPLY"), why="unsubscribe request under review")
        thread.status, thread.escalation_reason = "ESCALATED", "Unverified unsubscribe request: confirm it to add the address to do-not-contact"
        await db.flush()
        await _notify_escalation(db, settings, thread, c, p, now, simulated, reason=thread.escalation_reason)
        audit(db, None, "mail.unsubscribe_unverified", "mia_email_thread", thread.id, {})
        return "unsubscribe_review"
    if c.category not in ("AUTO_REPLY", "SPAM"):
        await _cancel_queued(db, thread_id=thread.id, kinds=("FOLLOW_UP", "CAMPAIGN"), why="the person replied")
        # A reply to a campaign e-mail suspends that lead's sequence: a person (or Mia's reply flow) takes over.
        from admin_api.app.sales import campaign_mail
        await campaign_mail.on_thread_event(db, thread.id, "UNSUBSCRIBED" if c.category == "UNSUBSCRIBE" else "REPLIED", now)
    if c.category == "UNSUBSCRIBE":
        if p.from_addr:
            await service.add_suppression(db, phone=None, email=p.from_addr, reason="OPT_OUT_REQUEST", note="email request", actor=None)
            await _cancel_queued(db, to_hash=_hash(p.from_addr), why="unsubscribed")
        thread.status = "SUPPRESSED"
        audit(db, None, "mail.unsubscribed", "mia_email_thread", thread.id, {})
        return "unsubscribe"
    if c.category in ("AUTO_REPLY", "SPAM"):
        if c.category == "SPAM":
            thread.status = "CLOSED"
        return c.category.lower()
    on_list = bool(await suppression_for(db, email=p.from_addr, phone=None))
    subject = p.subject if p.subject.lower().startswith("re:") else f"Re: {p.subject or 'your enquiry'}"
    refs = (p.references + [p.message_id])[-20:]
    if c.escalate or on_list:
        reason = "; ".join((["on the do-not-contact list: a person must decide whether to answer"] if on_list else []) + c.reasons)[:300]
        thread.status, thread.escalation_reason = "ESCALATED", reason
        await _notify_escalation(db, settings, thread, c, p, now, simulated, reason=reason)
        return "escalated"
    prior_out = (await db.execute(select(func.count(MiaEmailMessage.id)).where(MiaEmailMessage.thread_id == thread.id,
                                                                               MiaEmailMessage.direction == "OUT"))).scalar_one()
    slots: list[datetime] = []
    if c.category == "CONSULTATION_REQUEST":
        slots = await _free_slots(db, settings, now)
        db.add(MiaConsultationRequest(thread_id=thread.id, lead_id=thread.lead_id,
                                      status="SLOTS_PROPOSED" if slots else "REQUESTED",
                                      proposed_slots=[s.isoformat() for s in slots] or None))
        _founder(db, settings, thread, "Consultation requested",
                 [f"From: {p.from_name or ''} <{p.from_addr}>", f"Subject: {p.subject}",
                  "Proposed times: " + (", ".join(respond._when(s) for s in slots) if slots else "none (no rep calendar configured)"),
                  "", "Message (untrusted, as received):", p.new_text[:3000]], now, simulated)
    body, product_key = respond.draft(c.category, name=p.from_name, text=p.new_text, prior_outbound=prior_out, slots=slots)
    ai_meta = None
    if drafter is not None and not c.injection_flags:
        history = await _history(db, thread.id, p.message_id)
        got = await drafter.draft(category=c.category, name=p.from_name, text=p.new_text, history=history,
                                  product_key=product_key, to=p.from_addr or "", tail=respond.tail_lines(c.category, slots=slots))
        if got is not None:
            body, ai_meta = got
            audit(db, None, "mail.ai_drafted", "mia_email_thread", thread.id,
                  {"sources": ai_meta["sources"], "needs_human": ai_meta["needs_human"], "reason": ai_meta["reason"]})
    from admin_api.app.sales import controls
    decision = await controls.auto_send_decision(
        db, settings, category=c.category, confidence=c.confidence, injection_flags=c.injection_flags,
        guard_flags=outbound_flags(body, counterparty=p.from_addr or "", product_key=product_key), suppressed=on_list, now=now)
    auto = decision.auto and ai_meta is None          # a model-written draft is ALWAYS reviewed by a person
    if not auto:
        why = decision.reasons[:6] + (["model-written draft: a person must review it"] if ai_meta else [])
        audit(db, None, "mail.held_for_review", "mia_email_thread", thread.id, {"why": why})
    queue(db, settings, kind="REPLY", to=p.from_addr or "", subject=subject, body=body, thread=thread, in_reply_to=p.message_id,
          references=refs, requires_approval=not auto, due=now, simulated=simulated, product_key=product_key)
    thread.status = "AWAITING_REVIEW"
    return "drafted"


NOTIFY_PER_SENDER_PER_DAY = 3


async def _notify_escalation(db, settings, thread, c, p, now, simulated, *, reason: str) -> None:
    """Founder notification, at most NOTIFY_PER_SENDER_PER_DAY per sender address per 24 h (a flood still lands in the
    escalation queue, it just doesn't flood the founder's inbox)."""
    recent = (await db.execute(select(func.count(MiaEmailOutbox.id)).join(MiaEmailThread, MiaEmailOutbox.thread_id == MiaEmailThread.id)
                               .where(MiaEmailOutbox.kind == "FOUNDER_NOTIFICATION",
                                      MiaEmailThread.counterpart_email_hash == (_hash(p.from_addr) or ""),
                                      MiaEmailOutbox.created_at >= now - timedelta(hours=24)))).scalar_one()
    if recent < NOTIFY_PER_SENDER_PER_DAY:
        _founder(db, settings, thread, f"Needs a person: {c.category.replace('_', ' ').lower()}",
                 [f"Category: {c.category}", f"Why: {reason}", f"From: {p.from_name or ''} <{p.from_addr}>",
                  f"Subject: {p.subject}", "", "Message (untrusted, as received):", p.new_text[:3000]], now, simulated)
    audit(db, None, "mail.escalated", "mia_email_thread", thread.id, {"category": c.category, "flags": c.injection_flags,
                                                                       "notified": recent < NOTIFY_PER_SENDER_PER_DAY})


async def _free_slots(db: AsyncSession, settings, now: datetime) -> list[datetime]:
    if not settings.MIA_CONSULTATION_REP_ID:
        return []
    try:
        from admin_api.app.sales import consultations
        near = add_business_days(now, 2).astimezone(SAST).replace(hour=10)
        return await consultations.free_slots(db, settings, now, near, limit=3)       # hours, holidays, calendar, buffer
    except Exception:
        logger.warning("consultation slots unavailable", exc_info=True)
        return []


async def ingest(db: AsyncSession, settings, mailbox: Mailbox, now: datetime, *, model: ModelClassifier | None = None,
                 clock=time.monotonic, drafter=None) -> dict:
    started = clock()
    st = await _state(db)
    res = await mailbox.fetch_since(st.last_uid, st.uidvalidity, FETCH_LIMIT)
    if res.uidvalidity != st.uidvalidity:
        st.uidvalidity, st.last_uid = res.uidvalidity, 0      # mailbox was rebuilt: Message-ID de-duplication protects us
    counts: dict[str, int] = {}
    for m in res.messages:
        if clock() - started > RUN_BUDGET_SECONDS:
            break                       # last_uid not advanced past this message: picked up next cycle
        async with db.begin_nested():
            try:
                outcome = await ingest_one(db, settings, m.raw, m.uid, now, model=model, simulated=mailbox.simulated,
                                           drafter=drafter if clock() - started < RUN_BUDGET_SECONDS / 2 else None)
            except Exception as exc:  # one bad message must not block the mailbox
                logger.exception("mia mail: message uid %s could not be processed", m.uid)
                outcome = f"error:{type(exc).__name__}"
        counts[outcome] = counts.get(outcome, 0) + 1
        st.last_uid = max(st.last_uid, m.uid)
    st.last_polled_at = now
    await db.commit()
    return counts


# ── send ────────────────────────────────────────────────────────────────────

def build_message(settings, row: MiaEmailOutbox) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((settings.MIA_FROM_NAME, settings.MIA_FROM_ADDRESS))
    msg["To"] = identity.dec(row.to_enc)
    msg["Subject"] = identity.dec(row.subject_enc)
    msg["Message-ID"] = row.message_id
    if row.in_reply_to:
        msg["In-Reply-To"] = row.in_reply_to
    if row.references:
        msg["References"] = " ".join(row.references)
    if row.kind in CUSTOMER_KINDS:
        msg["List-Unsubscribe"] = f"<mailto:{settings.MIA_FROM_ADDRESS}?subject=unsubscribe>"
        msg["Auto-Submitted"] = "auto-generated" if not row.requires_approval else "no"
    else:
        msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(identity.dec(row.body_enc))
    return msg



def pilot_allows(settings, to: str | None) -> bool:
    """True when no pilot list is configured, or `to` is on it (exact address or @domain)."""
    raw = (getattr(settings, "MIA_PILOT_RECIPIENTS", "") or "").strip()
    if not raw:
        return True
    addr = (to or "").strip().lower()
    for item in (x.strip().lower() for x in raw.split(",")):
        if item and (addr == item or (item.startswith("@") and addr.endswith(item))):
            return True
    return False

SEND_STARTED = "send started"      # set (and committed) immediately before a customer e-mail is handed to the server
UNCERTAIN = "delivery uncertain: the send was interrupted after reaching the mail server; check Sent before re-queueing"

async def send_due(db: AsyncSession, settings, sender: Sender, now: datetime, clock=time.monotonic,
                   started: float | None = None) -> dict:
    """No send STARTS later than RUN_BUDGET_SECONDS after `started` (the cycle's start when called from run_cycle), so the
    worker's hard deadline (mailer.HARD_DEADLINE_SECONDS) always outlives a send in progress."""
    started = clock() if started is None else started
    if clock() - started > RUN_BUDGET_SECONDS:
        return {"sent": 0, "failed": 0, "blocked": 0, "held": 0, "skipped": "send budget for this cycle used"}
    rows = (await db.execute(
        select(MiaEmailOutbox).where(MiaEmailOutbox.status == "APPROVED", MiaEmailOutbox.next_attempt_at <= now)
        .order_by(MiaEmailOutbox.next_attempt_at).limit(SEND_BATCH).with_for_update(skip_locked=True))).scalars().all()
    for r in rows:
        if r.kind in CUSTOMER_KINDS and r.last_error == SEND_STARTED:
            # The previous attempt reached the mail server and was then interrupted before it could record the outcome
            # (crash / hard deadline). The e-mail may already have been delivered, so it is NOT sent again automatically:
            # a person checks the Sent folder and re-queues it if needed. (At-most-once for customer mail.)
            r.status, r.last_error = "FAILED", UNCERTAIN
            continue
        r.next_attempt_at = now + LEASE
    await db.commit()
    rows = [r for r in rows if r.status == "APPROVED"]
    out = {"sent": 0, "failed": 0, "blocked": 0, "held": 0}
    from admin_api.app.sales import controls
    for r in rows:
        if clock() - started > RUN_BUDGET_SECONDS:
            break
        stop = await controls.halted(db) if r.kind in CUSTOMER_KINDS else None   # re-read per e-mail: a pause takes effect mid-batch
        if r.simulated and not sender.simulated:
            # Queued in simulation (test conversations, synthetic campaign leads): never delivered for real.
            r.status, r.last_error = "CANCELLED", "simulated message is never sent through a live mailbox"
            out["blocked"] += 1
            await db.commit()
            continue
        if stop and r.kind in CUSTOMER_KINDS:
            r.next_attempt_at = now        # paused / emergency stop: held, released on resume; founder mail still flows
            out["held"] += 1
            await db.commit()
            continue
        if r.kind in CUSTOMER_KINDS:
            r.last_error = SEND_STARTED        # durable marker: an interrupted send is detected next cycle, never repeated
            await db.commit()
        if r.kind == "CAMPAIGN" and not r.simulated:
            from admin_api.app.sales import campaign_mail
            verdict = await campaign_mail.final_check(db, settings, r, now)      # immediately before the hand-off
            if verdict is not None:
                action, why = verdict
                if action == "cancel":
                    r.status, r.last_error = "CANCELLED", why[:300]
                    out["blocked"] += 1
                else:
                    r.next_attempt_at, r.last_error = now + timedelta(hours=1), why[:300]
                    out["held"] += 1
                await db.commit()
                continue
        if r.kind in CUSTOMER_KINDS:
            to = identity.dec(r.to_enc)
            if not sender.simulated and not pilot_allows(settings, to):
                r.status, r.last_error = "CANCELLED", "pilot: recipient is not on MIA_PILOT_RECIPIENTS"
                out["blocked"] += 1
                await db.commit()
                continue
            if await suppression_for(db, email=to, phone=None):
                r.status, r.last_error = "CANCELLED", "on the do-not-contact list at send time"
                out["blocked"] += 1
                await db.commit()
                continue
            if r.guard_flags and r.requires_approval and r.approved_at is None:
                r.last_error = None
                out["blocked"] += 1
                await db.commit()
                continue
        try:
            await sender.send(build_message(settings, r))
        except Exception as exc:
            r.attempts += 1
            r.last_error = type(exc).__name__[:300]
            if r.attempts >= MAX_ATTEMPTS:
                r.status = "FAILED"
            else:
                r.next_attempt_at = now + min(timedelta(minutes=2 ** (r.attempts - 1)), timedelta(hours=6))
            out["failed"] += 1
            await db.commit()
            continue
        r.status, r.sent_at, r.simulated, r.last_error = "SENT", now, bool(sender.simulated), None
        if r.thread_id and r.kind in CUSTOMER_KINDS:
            th = await db.get(MiaEmailThread, r.thread_id)
            # Already recorded (e.g. a re-queued message): the send is still SENT; a duplicate record must not raise and
            # stall every later message in this and all following cycles.
            recorded = (await db.execute(select(MiaEmailMessage.id).where(MiaEmailMessage.message_id == r.message_id))).first()
            if not recorded:
                db.add(MiaEmailMessage(thread_id=r.thread_id, direction="OUT", message_id=r.message_id, in_reply_to=r.in_reply_to,
                                       references=r.references, from_enc=identity.enc(settings.MIA_FROM_ADDRESS),
                                       subject_enc=r.subject_enc, body_enc=r.body_enc, received_at=now))
            th.status, th.last_outbound_at, th.last_message_at = "WAITING_CUSTOMER", now, now
            if r.kind == "REPLY" and th.category in ("SALES_ENQUIRY", "CONSULTATION_REQUEST"):
                await _schedule_follow_up(db, settings, th, r, now)
        out["sent"] += 1
        await db.commit()
    return out


async def _schedule_follow_up(db: AsyncSession, settings, th: MiaEmailThread, reply: MiaEmailOutbox, now: datetime) -> None:
    """One courtesy follow-up per conversation, never automatic: a person approves it when it falls due."""
    exists = (await db.execute(select(MiaEmailOutbox.id).where(MiaEmailOutbox.thread_id == th.id,
                                                               MiaEmailOutbox.kind == "FOLLOW_UP").limit(1))).scalar_one_or_none()
    if exists:
        return
    to = identity.dec(reply.to_enc)
    name = None
    queue(db, settings, kind="FOLLOW_UP", to=to, subject=identity.dec(reply.subject_enc), body=respond.follow_up(name), thread=th,
          in_reply_to=reply.message_id, references=((reply.references or []) + [reply.message_id])[-20:], requires_approval=True,
          due=add_business_days(now, settings.MIA_FOLLOW_UP_DAYS), simulated=reply.simulated)


# ── human actions ───────────────────────────────────────────────────────────

async def approve(db: AsyncSession, row: MiaEmailOutbox, actor: uuid.UUID, now: datetime, *, body: str | None = None,
                  acknowledge_flags: bool = False) -> MiaEmailOutbox:
    from backend.app.core.errors import AppError
    if row.status != "DRAFT":
        raise AppError("NOT_A_DRAFT", "Only a draft can be approved", 409)
    if body is not None and row.kind == "CAMPAIGN":
        raise AppError("CAMPAIGN_COPY_LOCKED", "Campaign e-mails use the campaign's approved copy; change the campaign instead", 409)
    if body is not None:
        to = identity.dec(row.to_enc)
        row.body_enc = identity.enc(body)
        from admin_api.app.sales import knowledge_base as kb
        row.guard_flags = outbound_flags(body, counterparty=to, product_key=kb.detect_product(body)) or None
    if row.guard_flags and not acknowledge_flags:
        raise AppError("GUARD_FLAGS", "This draft has safety flags; edit it or confirm you have checked them", 409,
                       details={"flags": row.guard_flags})
    if row.kind in CUSTOMER_KINDS and await suppression_for(db, email=identity.dec(row.to_enc), phone=None):
        raise AppError("EMAIL_SUPPRESSED", "This person is on the do-not-contact list", 409)
    row.status, row.approved_at, row.approved_by_admin_user_id = "APPROVED", now, actor
    row.next_attempt_at = max(row.next_attempt_at or now, now)
    audit(db, actor, "mail.approved", "mia_email_outbox", row.id, {"kind": row.kind, "edited": body is not None,
                                                                    "flags": row.guard_flags})
    return row


# ── daily summary ───────────────────────────────────────────────────────────

async def summary_lines(db: AsyncSession, now: datetime) -> list[str]:
    since = now - timedelta(hours=24)
    q = lambda *w: select(func.count()).select_from(MiaEmailThread).where(*w)  # noqa: E731
    inbound = (await db.execute(select(func.count(MiaEmailMessage.id)).where(MiaEmailMessage.direction == "IN",
                                                                             MiaEmailMessage.received_at >= since))).scalar_one()
    sent = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(MiaEmailOutbox.status == "SENT",
                                                                         MiaEmailOutbox.kind.in_(CUSTOMER_KINDS),
                                                                         MiaEmailOutbox.sent_at >= since))).scalar_one()
    drafts = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(MiaEmailOutbox.status == "DRAFT",
                                                                           MiaEmailOutbox.next_attempt_at <= now))).scalar_one()
    escalated = (await db.execute(q(MiaEmailThread.status == "ESCALATED"))).scalar_one()
    consult = (await db.execute(select(func.count(MiaConsultationRequest.id)).where(
        MiaConsultationRequest.status.in_(("REQUESTED", "SLOTS_PROPOSED"))))).scalar_one()
    bounced = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(MiaEmailOutbox.bounced_at >= since))).scalar_one()
    failed = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(MiaEmailOutbox.status == "FAILED",
                                                                           MiaEmailOutbox.updated_at >= since))).scalar_one()
    return [f"Mia daily summary for {now.astimezone(SAST):%A %d %B %Y} (last 24 hours)", "",
            f"Emails received: {inbound}", f"Replies sent: {sent}", f"Drafts waiting for your approval: {drafts}",
            f"Conversations escalated to a person (open): {escalated}", f"Consultation requests not yet confirmed: {consult}",
            f"Bounced: {bounced}", f"Failed to send: {failed}"]


async def maybe_daily_summary(db: AsyncSession, settings, now: datetime, simulated: bool) -> bool:
    local = now.astimezone(SAST)
    if local.hour < settings.MIA_DAILY_SUMMARY_HOUR:
        return False
    st = await _state(db)
    today = local.date().isoformat()
    if st.last_summary_date == today:
        return False
    st.last_summary_date = today
    queue(db, settings, kind="DAILY_SUMMARY", to=settings.MARKETING_CONTACT_NOTIFY_TO,
          subject=f"[Mia] Daily summary {local:%d %b %Y}", body="\n".join(await summary_lines(db, now)), thread=None,
          requires_approval=False, due=now, simulated=simulated)
    await db.commit()
    return True


# ── the cycle ───────────────────────────────────────────────────────────────

async def run_cycle(db: AsyncSession, settings, mailbox: Mailbox, sender: Sender, now: datetime | None = None,
                    model: ModelClassifier | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if model is None:
        from admin_api.app.sales import ai
        model = ai.classifier(db, settings)       # None unless MIA_LLM_PROVIDER is configured: rules only
    # Sending is the only step a cancellation must never interrupt. Both send passes share ONE budget counted from the
    # start of the cycle, so no send starts after RUN_BUDGET_SECONDS and the worker's hard deadline (budget + one
    # slowest send) always outlives it (security review F1). Everything else is transactional and safe to cancel.
    started = time.monotonic()
    first = await send_due(db, settings, sender, now, started=started)
    from admin_api.app.sales.mail import compose_ai
    received = await ingest(db, settings, mailbox, now, model=model, drafter=compose_ai.drafter(db, settings))
    summary = await maybe_daily_summary(db, settings, now, mailbox.simulated)
    from admin_api.app.sales import campaign_mail
    campaigns = await campaign_mail.run(db, settings, now)
    await db.commit()
    second = await send_due(db, settings, sender, now, started=started)
    sent = {k: first.get(k, 0) + second.get(k, 0) for k in ("sent", "failed", "blocked", "held")}
    return {"received": received, "daily_summary_queued": summary, "campaigns": campaigns, "send": sent,
            "live": not (mailbox.simulated and sender.simulated)}
