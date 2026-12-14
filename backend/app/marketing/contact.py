"""
Website contact enquiries: validation, spam/duplicate handling and persistence.

Order of operations on submit (the visitor only sees success after the row is committed):
  1. validate (mirrors the website's zod schema; single-line fields lose CR/LF so nothing can
     reach an email header);
  2. spam: honeypot or a form submitted in < 3 s -> answer ok, store nothing;
  3. optional Cloudflare Turnstile when TURNSTILE_SECRET_KEY is set;
  4. duplicates: same idempotency key, or the same email+message within 24 h -> answer ok,
     record a "duplicate" event on the original, send nothing new;
  5. insert enquiry + "received" event, commit. Emails go out from the worker (mailer.py),
     with retries, so an SMTP outage never loses an enquiry.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.marketing_enquiry import MarketingEnquiry, MarketingEnquiryEvent

logger = logging.getLogger("nextgen.marketing.contact")

# Keep in step with nextgen-website src/lib/contact-options.ts (a test checks a sample).
TOPICS = {
    "general-consultation", "demo", "restaurant-pos", "whatsapp-ordering", "inventory-management",
    "gym-management", "proplyst", "smart-utility-metering", "cemetery-management", "construction",
    "ai-procurement", "industrial-ai-monitoring", "construction-visualisation", "fleet-governance",
    "workforce-payroll", "ai-agents", "ai-vision-security", "custom-software", "systems-integration",
    "cybersecurity", "research-partnership", "partnership", "technical-support", "other",
}
INDUSTRIES = {
    "Hospitality", "Retail or wholesale", "Property", "Construction", "Industrial or manufacturing",
    "Security", "Logistics or transport", "Professional services", "Fitness", "Other",
}
# Shown next to the website's optional checkbox; stored with each consent (POPIA s69 evidence).
MARKETING_CONSENT_WORDING = (
    "I would like to receive occasional emails from NextGen Intelligence about relevant products "
    "and services. I can unsubscribe at any time."
)
MIN_FILL_MS = 3000
DUPLICATE_WINDOW = timedelta(hours=24)
_EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_PHONE = re.compile(r"^[+()\d\s-]*$")
_KEY = re.compile(r"^[A-Za-z0-9-]{16,64}$")


def _single_line(v: str) -> str:
    return re.sub(r"\s{2,}", " ", re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", v)).strip()


class ContactSubmission(BaseModel):
    model_config = {"extra": "ignore", "str_max_length": 4000}

    name: str
    email: str
    phone: str = ""
    company: str = ""
    topic: str
    industry: str = ""
    preferredContact: str = ""
    message: str
    consultation: bool = False
    marketingConsent: bool = False
    source: str = ""
    website: str = ""  # honeypot
    startedAt: int | None = None
    turnstileToken: str | None = Field(default=None, max_length=2048)
    idempotencyKey: str = ""

    @field_validator("name", "company", "source", mode="before")
    @classmethod
    def _line(cls, v):
        return _single_line(str(v or ""))

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not 2 <= len(v) <= 100:
            raise ValueError("Please enter your name.")
        return v

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v) -> str:
        v = str(v or "").strip()
        if len(v) > 254 or not _EMAIL.match(v):
            raise ValueError("Please enter a valid email address.")
        return v

    @field_validator("phone", mode="before")
    @classmethod
    def _phone(cls, v) -> str:
        v = str(v or "").strip()
        if len(v) > 30 or not _PHONE.match(v):
            raise ValueError("Use digits, spaces and + only.")
        return v

    @field_validator("company")
    @classmethod
    def _company(cls, v: str) -> str:
        if len(v) > 120:
            raise ValueError("Company name is too long.")
        return v

    @field_validator("topic")
    @classmethod
    def _topic(cls, v: str) -> str:
        if v not in TOPICS:
            raise ValueError("Please choose a topic.")
        return v

    @field_validator("industry")
    @classmethod
    def _industry(cls, v: str) -> str:
        if v and v not in INDUSTRIES:
            raise ValueError("Please choose an industry.")
        return v

    @field_validator("preferredContact")
    @classmethod
    def _pref(cls, v: str) -> str:
        if v not in ("", "email", "phone"):
            raise ValueError("Please choose email or phone.")
        return v

    @field_validator("message", mode="before")
    @classmethod
    def _message(cls, v) -> str:
        v = str(v or "").replace("\x00", "").strip()
        if len(v) < 10:
            raise ValueError("Please tell us a little more (at least 10 characters).")
        if len(v) > 3000:
            raise ValueError("Message is too long (3000 characters max).")
        return v

    @field_validator("source")
    @classmethod
    def _source(cls, v: str) -> str:
        return v[:200]

    @field_validator("idempotencyKey", mode="before")
    @classmethod
    def _key(cls, v) -> str:
        v = str(v or "")
        return v if _KEY.match(v) else ""


def is_spam(sub: ContactSubmission, now_ms: int) -> bool:
    if sub.website:
        return True
    return sub.startedAt is not None and 0 <= now_ms - sub.startedAt < MIN_FILL_MS


async def verify_turnstile(secret: str, token: str | None, ip: str) -> bool:
    if not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data={"secret": secret, "response": token, "remoteip": ip},
            )
        return bool(r.json().get("success"))
    except Exception:  # network/JSON failure: fail closed, visitor can retry
        logger.warning("turnstile verification unavailable")
        return False


def hash_ip(ip: str, key: str) -> str:
    return hmac.new(key.encode(), ip.encode(), hashlib.sha256).hexdigest() if ip else ""


def dedupe_hash(sub: ContactSubmission) -> str:
    norm = re.sub(r"\s+", " ", sub.message.lower()).strip()
    return hashlib.sha256(f"{sub.email.lower()}\n{norm}".encode()).hexdigest()


async def store_enquiry(
    db: AsyncSession, sub: ContactSubmission, *, ip_hash: str, user_agent: str, now: datetime | None = None
) -> tuple[MarketingEnquiry, bool]:
    """Persist the enquiry. Returns (enquiry, created); created=False for a duplicate."""
    now = now or datetime.now(timezone.utc)
    digest = dedupe_hash(sub)
    key = sub.idempotencyKey or f"h-{digest[:60]}"
    # Serialise concurrent submissions of the same content (different keys) for this transaction, so
    # the 24 h content check below cannot be raced into two rows. Same-key races are caught by the
    # unique constraint. Transaction-scoped: released at commit/rollback.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:d))"), {"d": digest})

    existing = (await db.execute(select(MarketingEnquiry).where(MarketingEnquiry.idempotency_key == key))).scalar_one_or_none()
    if existing is None:
        existing = (
            await db.execute(
                select(MarketingEnquiry)
                .where(MarketingEnquiry.dedupe_hash == digest, MarketingEnquiry.created_at >= now - DUPLICATE_WINDOW)
                .order_by(MarketingEnquiry.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if existing is not None:
        db.add(MarketingEnquiryEvent(enquiry_id=existing.id, event="duplicate", detail="resubmission ignored"))
        await db.commit()
        return existing, False

    enquiry = MarketingEnquiry(
        idempotency_key=key,
        dedupe_hash=digest,
        name=sub.name,
        company=sub.company,
        email=sub.email,
        phone=sub.phone,
        industry=sub.industry,
        topic=sub.topic,
        preferred_contact=sub.preferredContact,
        message=sub.message,
        consultation_requested=sub.consultation or sub.topic == "general-consultation",
        marketing_consent=sub.marketingConsent,
        marketing_consent_at=now if sub.marketingConsent else None,
        marketing_consent_wording=MARKETING_CONSENT_WORDING if sub.marketingConsent else "",
        source=sub.source,
        client_ip_hash=ip_hash,
        user_agent=user_agent[:300],
        next_email_attempt_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(enquiry)
    try:
        await db.flush()
    except IntegrityError:  # concurrent double-submit with the same key
        await db.rollback()
        winner = (await db.execute(select(MarketingEnquiry).where(MarketingEnquiry.idempotency_key == key))).scalar_one()
        return winner, False
    db.add(MarketingEnquiryEvent(enquiry_id=enquiry.id, event="received", detail=f"topic={sub.topic}"))
    if sub.marketingConsent:
        db.add(MarketingEnquiryEvent(enquiry_id=enquiry.id, event="marketing_consent_given", detail="website contact form"))
    await db.commit()
    return enquiry, True
