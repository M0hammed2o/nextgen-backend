"""
Enquiry emails over Migadu SMTP (stdlib smtplib in a thread; no new dependency).

Run by the ARQ worker every minute (worker.py `send_due_marketing_enquiry_emails`):
  * customer acknowledgement, from Mia, which says it is an automated AI-assistant message and
    promises nothing beyond a human reply (no prices, no meeting times);
  * founder notification with the enquiry details (Reply-To = the customer).
Retries with backoff (1, 2, 4 … min, capped at 6 h); after MAX_ATTEMPTS the status becomes
"failed" and the row stays visible for manual follow-up. With SMTP unconfigured nothing is
attempted and rows stay "pending" — they are sent once credentials are set.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.marketing_enquiry import MarketingEnquiry, MarketingEnquiryEvent

logger = logging.getLogger("nextgen.marketing.mailer")

MAX_ATTEMPTS = 8
BATCH = 20


def smtp_configured(settings) -> bool:
    return bool(settings.MIA_SMTP_USERNAME and settings.MIA_SMTP_PASSWORD and settings.MIA_FROM_ADDRESS)


def _send_sync(settings, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    if settings.MIA_SMTP_PORT == 465:
        with smtplib.SMTP_SSL(settings.MIA_SMTP_HOST, settings.MIA_SMTP_PORT, context=ctx, timeout=20) as s:
            s.login(settings.MIA_SMTP_USERNAME, settings.MIA_SMTP_PASSWORD)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.MIA_SMTP_HOST, settings.MIA_SMTP_PORT, timeout=20) as s:
            s.starttls(context=ctx)
            s.login(settings.MIA_SMTP_USERNAME, settings.MIA_SMTP_PASSWORD)
            s.send_message(msg)


async def send_email(settings, msg: EmailMessage) -> None:
    await asyncio.to_thread(_send_sync, settings, msg)


def _base(settings, to: str, subject: str, body: str, reply_to: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((settings.MIA_FROM_NAME, settings.MIA_FROM_ADDRESS))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=settings.MIA_FROM_ADDRESS.split("@")[-1])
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
    return _base(settings, e.email, "We've received your enquiry | NextGen Intelligence", body, reply_to="info@nextgenintelligence.co.za")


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


async def send_due(db: AsyncSession, settings, now: datetime | None = None, sender=send_email) -> int:
    """Send due acknowledgements/notifications. Returns the number of enquiries processed."""
    if not smtp_configured(settings):
        return 0
    now = now or datetime.now(timezone.utc)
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
        errors = []
        for kind, build, field in (("notify", founder_notification, "notify_status"), ("ack", acknowledgement, "ack_status")):
            if getattr(e, field) != "pending":
                continue
            try:
                await sender(settings, build(settings, e))
                setattr(e, field, "sent")
                db.add(MarketingEnquiryEvent(enquiry_id=e.id, event=f"{kind}_sent"))
            except Exception as exc:  # SMTP/network/auth: retry later; never log the address or body
                errors.append(f"{kind}: {type(exc).__name__}")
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
    return len(rows)
