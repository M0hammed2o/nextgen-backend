"""
AI Email Outreach honours the Mia do-not-contact list (sales_suppressions).

An opt-out recorded anywhere (Mia call, complaint, NCC registry import, erasure request) must also stop an
outreach e-mail to the same person: the same keyed-hash look-up Mia uses, by phone AND by e-mail address.
Outreach has no sender yet ("Phase 1: no sending"); this module is the single place the future sender, the
send list and the importer all ask:

- assert_sendable(db, lead)        raises 409 EMAIL_SUPPRESSED for a lead that must not be e-mailed
- blocked_lead_ids(db)             ids of every outreach lead that is suppressed (the "send list" excludes them)
- suppression_for(db, email=, phone=)   the codes behind a decision

Fail-closed: if sales_suppressions has rows but the lookup key is not configured here, the answer is a 503, never
"nobody is suppressed". With no suppression rows there is nothing to honour and no key is needed.
"""
from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import identity
from backend.app.core.errors import AppError
from shared.models.ai_emails import AiEmailLead
from shared.models.sales_assistant import SalesSuppression


async def _has_suppressions(db: AsyncSession) -> bool:
    return (await db.execute(select(SalesSuppression.id).limit(1))).scalar_one_or_none() is not None


def _unavailable(e: Exception) -> AppError:
    return AppError("SUPPRESSION_CHECK_UNAVAILABLE",
                    "The do-not-contact list cannot be checked (SALES_LOOKUP_HMAC_KEY is not configured); nothing is sent "
                    f"until it is: {e}", 503)


async def suppression_for(db: AsyncSession, *, email: str | None, phone: str | None) -> list[str]:
    """Codes: SUPPRESSED_EMAIL / SUPPRESSED_PHONE when the address / number is on the do-not-contact list."""
    em = identity.normalize_email(email) if email else None
    ph = identity.normalize_phone(phone) if phone else None
    if not (em or ph) or not await _has_suppressions(db):
        return []
    try:
        codes = []
        if em:
            hit = (await db.execute(select(SalesSuppression.id).where(
                SalesSuppression.email_hash.in_(identity.email_hashes(em))).limit(1))).scalar_one_or_none()
            if hit:
                codes.append("SUPPRESSED_EMAIL")
        if ph:
            hit = (await db.execute(select(SalesSuppression.id).where(
                SalesSuppression.phone_hash.in_(identity.phone_hashes(ph))).limit(1))).scalar_one_or_none()
            if hit:
                codes.append("SUPPRESSED_PHONE")
        return codes
    except identity.SalesConfigError as e:
        raise _unavailable(e) from None


async def assert_sendable(db: AsyncSession, lead: AiEmailLead) -> None:
    if lead.do_not_contact or lead.unsubscribed_at is not None:
        raise AppError("EMAIL_SUPPRESSED", "This outreach lead opted out", 409, details={"codes": ["DO_NOT_CONTACT"]})
    codes = await suppression_for(db, email=lead.email, phone=lead.phone)
    if codes:
        raise AppError("EMAIL_SUPPRESSED", "This person is on the do-not-contact list", 409, details={"codes": codes})


async def blocked_lead_ids(db: AsyncSession) -> set[uuid.UUID]:
    """Every outreach lead whose e-mail address or number is on the do-not-contact list. Scans the leads that have an
    address or number (a prospect table of hundreds / low thousands); at much larger scale move to an indexed hash column."""
    if not await _has_suppressions(db):
        return set()
    rows = (await db.execute(select(AiEmailLead.id, AiEmailLead.email, AiEmailLead.phone).where(
        (AiEmailLead.email.is_not(None)) | (AiEmailLead.phone.is_not(None)),
        AiEmailLead.do_not_contact.is_(False)))).all()
    out: set[uuid.UUID] = set()
    for lead_id, email, phone in rows:
        if await suppression_for(db, email=email, phone=phone):
            out.add(lead_id)
    return out
