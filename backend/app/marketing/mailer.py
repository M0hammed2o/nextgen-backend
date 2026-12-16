"""
Enquiry emails over Migadu SMTP (stdlib smtplib in a thread; no new dependency).

Run by the ARQ worker every minute (worker.py `send_due_marketing_enquiry_emails`):
  * customer acknowledgement, from Mia, which says it is an automated AI-assistant message and
    promises nothing beyond a human reply (no prices, no meeting times);
  * founder notification with the enquiry details (Reply-To = the customer).
Retries with backoff (1, 2, 4 … min, capped at 6 h); after MAX_ATTEMPTS the status becomes
"failed" and the row stays visible for manual follow-up. With SMTP unconfigured nothing is
attempted and rows stay "pending" — they are sent once credentials are set.

Delivery semantics (at-least-once, NOT exactly-once):
  * Rows are claimed with a short FOR UPDATE SKIP LOCKED transaction that pushes
    next_email_attempt_at forward by LEASE and commits, so no row lock is held during SMTP and a
    concurrent or restarted worker does not pick the row up until the lease expires.
  * Each successful send is committed on its own, immediately. The only duplicate window is a
    crash between the provider accepting the message and that commit (milliseconds); the row is
    then retried after the lease.
  * Every email carries a deterministic Message-ID (enquiry id + kind), identical on every
    attempt, so a resend is recognisable as the same message (mail clients and Gmail collapse
    duplicate Message-IDs in one mailbox; this is receiver behaviour, not a guarantee).
  * A run stops claiming new rows after RUN_BUDGET_SECONDS, so the job is bounded and cannot
    hold a worker slot that POS/WhatsApp jobs need.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
import time

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.marketing_enquiry import MarketingEnquiry, MarketingEnquiryEvent

logger = logging.getLogger("nextgen.marketing.mailer")

MAX_ATTEMPTS = 8
BATCH = 20
RUN_BUDGET_SECONDS = 45          # soft: checked between messages, no new send starts after it
# SMTP runs in a thread (asyncio.to_thread). Cancelling the coroutine does NOT stop that thread: it runs until it
# finishes or a socket operation times out. SMTP_TIMEOUT bounds each blocking operation; an SMTP send is at most
# SMTP_MAX_OPS of them (connect, STARTTLS, EHLO, AUTH, MAIL, RCPT, DATA). The lease must outlive the slowest possible
# abandoned thread, or a row could be re-sent while the first attempt is still in flight; beyond that it should be
# as short as possible so a crashed run is recovered quickly (was 10 min).
SMTP_TIMEOUT = 15
SMTP_MAX_OPS = 7
LEASE = timedelta(seconds=SMTP_TIMEOUT * SMTP_MAX_OPS + 60)
# Hard deadline (asyncio.wait_for in the worker; ARQ cron timeout = CRON_TIMEOUT_SECONDS). It must outlive the last
# send that can START (at RUN_BUDGET_SECONDS) plus the slowest possible send, so a cancellation never lands between
# a provider accepting an e-mail and the row being marked sent (security review F1, 2026-12-15).
HARD_DEADLINE_SECONDS = RUN_BUDGET_SECONDS + SMTP_TIMEOUT * SMTP_MAX_OPS + 10     # 160
CRON_TIMEOUT_SECONDS = HARD_DEADLINE_SECONDS + 10


def smtp_configured(settings) -> bool:
    return bool(settings.MIA_SMTP_USERNAME and settings.MIA_SMTP_PASSWORD and settings.MIA_FROM_ADDRESS)


def _send_sync(settings, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    if settings.MIA_SMTP_PORT == 465:
        with smtplib.SMTP_SSL(settings.MIA_SMTP_HOST, settings.MIA_SMTP_PORT, context=ctx, timeout=SMTP_TIMEOUT) as s:
            s.login(settings.MIA_SMTP_USERNAME, settings.MIA_SMTP_PASSWORD)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.MIA_SMTP_HOST, settings.MIA_SMTP_PORT, timeout=SMTP_TIMEOUT) as s:
            s.starttls(context=ctx)
            s.login(settings.MIA_SMTP_USERNAME, settings.MIA_SMTP_PASSWORD)
            s.send_message(msg)


async def send_email(settings, msg: EmailMessage) -> None:
    await asyncio.to_thread(_send_sync, settings, msg)


def message_id(settings, enquiry_id, kind: str) -> str:
    """Stable across retries: the same enquiry/kind always gets the same Message-ID."""
    return f"<enquiry-{enquiry_id}-{kind}@{settings.MIA_FROM_ADDRESS.split('@')[-1]}>"


def _base(settings, to: str, subject: str, body: str, reply_to: str | None = None, msg_id: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((settings.MIA_FROM_NAME, settings.MIA_FROM_ADDRESS))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = msg_id or make_msgid(domain=settings.MIA_FROM_ADDRESS.split("@")[-1])
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    return msg


def acknowledgement(settings, e: MarketingEnquiry) -> EmailMessage:
    first = e.name.split(" ")[0]
    consult = (
        "\nYou asked about a free, no-obligation consultation. A member of our team will contact you to "
        "arrange a time that suits you; no meeting is booked until they confirm it with you.\n"
        if e.consultation_requested
        else ""
    )
    body = f"""Hi {first},

Thank you for contacting NextGen Intelligence. This is an automated acknowledgement from Mia, NextGen Intelligence's AI assistant.

We have received your enquiry and a member of our team will reply, usually within one business day.
{consult}
For reference, you wrote:
---
{e.message}
---

If anything is urgent, you can reach us on +27 83 786 6021 or info@nextgenintelligence.co.za.

Kind regards,
Mia
AI assistant, NextGen Intelligence (Pty) Ltd
https://nextgenintelligence.co.za
Privacy policy: https://nextgenintelligence.co.za/privacy
"""
    return _base(settings, e.email, "We've received your enquiry | NextGen Intelligence", body, reply_to=settings.MARKETING_ACK_REPLY_TO)


def founder_notification(settings, e: MarketingEnquiry) -> EmailMessage:
    flags = []
    if e.consultation_requested:
        flags.append("CONSULTATION REQUESTED")
    if e.topic in ("demo",):
        flags.append("DEMO REQUESTED")
    if e.topic in ("partnership", "research-partnership"):
        flags.append("PARTNERSHIP")
    if e.topic == "technical-support":
        flags.append("EXISTING CUSTOMER SUPPORT")
    created = e.created_at.astimezone(timezone(timedelta(hours=2))).strftime("%Y-%m-%d %H:%M SAST")
    body = f"""New website enquiry {('[' + ', '.join(flags) + ']') if flags else ''}

Name:              {e.name}
Company:           {e.company or '-'}
Email:             {e.email}
Phone:             {e.phone or '-'}
Industry:          {e.industry or '-'}
Service:           {e.topic}
Preferred contact: {e.preferred_contact or '-'}
Consultation:      {'yes' if e.consultation_requested else 'no'}
Marketing consent: {'yes (' + e.marketing_consent_at.isoformat() + ')' if e.marketing_consent and e.marketing_consent_at else 'no — do not add to marketing'}
Received:          {created}
Source:            {e.source or '-'}
Enquiry ID:        {e.id}

Requirements:
{e.message}

Reply to this email to answer the customer directly. The customer received an automated acknowledgement from Mia.
"""
    subject = f"Website enquiry: {e.company or e.name} ({e.topic})"
    return _base(settings, settings.MARKETING_CONTACT_NOTIFY_TO, subject[:150], body, reply_to=e.email)


def _backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(2 ** max(attempts - 1, 0), 360))


async def send_due(db: AsyncSession, settings, now: datetime | None = None, sender=send_email,
                   clock=time.monotonic) -> int:
    """Send due acknowledgements/notifications. Returns the number of enquiries processed."""
    if not smtp_configured(settings):
        return 0
    now = now or datetime.now(timezone.utc)
    started = clock()
    # 1) claim: short transaction, lease committed before any SMTP traffic
    rows = (
        await db.execute(
            select(MarketingEnquiry)
            .where(
                or_(MarketingEnquiry.ack_status == "pending", MarketingEnquiry.notify_status == "pending"),
                MarketingEnquiry.next_email_attempt_at <= now,
            )
            .order_by(MarketingEnquiry.next_email_attempt_at)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    ).scalars().all()
    for e in rows:
        e.next_email_attempt_at = now + LEASE
    await db.commit()
    processed = 0
    for e in rows:
        if clock() - started > RUN_BUDGET_SECONDS:
            break   # unprocessed rows keep their lease and are picked up on a later run
        processed += 1
        errors = []
        for kind, build, field in (("notify", founder_notification, "notify_status"), ("ack", acknowledgement, "ack_status")):
            if getattr(e, field) != "pending":
                continue
            try:
                msg = build(settings, e)
                msg.replace_header("Message-ID", message_id(settings, e.id, kind))
                await sender(settings, msg)
            except Exception as exc:  # SMTP/network/auth: retry later; never log the address or body
                errors.append(f"{kind}: {type(exc).__name__}")
                continue
            # 2) commit each accepted email at once: the duplicate window is this commit only
            setattr(e, field, "sent")
            db.add(MarketingEnquiryEvent(enquiry_id=e.id, event=f"{kind}_sent"))
            await db.commit()
        if errors:
            e.email_attempts += 1
            e.last_email_error = "; ".join(errors)[:300]
            if e.email_attempts >= MAX_ATTEMPTS:
                for field in ("ack_status", "notify_status"):
                    if getattr(e, field) == "pending":
                        setattr(e, field, "failed")
                db.add(MarketingEnquiryEvent(enquiry_id=e.id, event="email_failed", detail=e.last_email_error))
                logger.error("enquiry %s: email delivery failed permanently (%s)", e.id, e.last_email_error)
            else:
                e.next_email_attempt_at = now + _backoff(e.email_attempts)
                db.add(MarketingEnquiryEvent(enquiry_id=e.id, event="email_retry", detail=e.last_email_error))
                logger.warning("enquiry %s: email attempt %d failed (%s)", e.id, e.email_attempts, e.last_email_error)
            await db.commit()
    return processed
