"""
Database-backed operations for the sales assistant. Routes stay thin; every
rule that matters (eligibility, suppression, booking honesty, caps, audit)
lives here so it is enforced identically for the UI, the campaign runner and
any future worker.

Audit: every state change writes an audit_events row (scope PLATFORM,
action "sales.*") holding ids and codes only - never a phone number, e-mail,
name or transcript - so the audit trail survives a lead's erasure without
keeping their personal data.
"""
from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import calendar as cal
from admin_api.app.sales import compliance, costs, crm, identity
from admin_api.app.sales.auditlog import audit, audit_read, timeline  # noqa: F401  (re-exported for routes)
from admin_api.app.sales import knowledge_base as kb
from admin_api.app.sales.conversation import run_call
from admin_api.app.sales.dialogue import LeadContext, MiaEngine, speak_slot
from admin_api.app.sales.simulation import PERSONAS
from admin_api.app.sales.telephony import MockTelephony, get_speech
from backend.app.core.errors import AppError, NotFoundError
from shared.models.admin import AdminUser
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    CONSENT_BASES,
    CONSENT_CHANNELS,
    CONSENT_EVIDENCE_TYPES,
    INTEREST_LEVELS,
    LEAD_SOURCES,
    LEAD_STATUSES,
    PRODUCT_KEYS,
    SUPPRESSION_REASONS,
    SalesAppointment,
    SalesCall,
    SalesCampaign,
    SalesCampaignLead,
    SalesConsentRecord,
    SalesLead,
    SalesPreparedMessage,
    SalesQualification,
    SalesRepWorkingHours,
    SalesSettings,
    SalesSuppression,
)
from shared.utils.time import utc_now

SAST = ZoneInfo("Africa/Johannesburg")
MAX_IMPORT_ROWS = 2000

OUTCOME_TO_STATUS = {
    "DEMO_CONFIRMED": "DEMO_CONFIRMED",
    "DEMO_REQUESTED": "DEMO_REQUESTED",
    "INTERESTED": "INTERESTED",
    "CALLBACK_REQUESTED": "REQUESTED_CALLBACK",
    "HANDOVER_REQUESTED": "REQUESTED_CALLBACK",
    "NOT_INTERESTED": "NOT_INTERESTED",
    "OPTED_OUT": "DO_NOT_CONTACT",
    "WRONG_NUMBER": "DO_NOT_CONTACT",
    "NO_ANSWER": "NO_ANSWER",
    "BUSY": "NO_ANSWER",
    "VOICEMAIL": "VOICEMAIL",
    "GATEKEEPER_NO_ACCESS": "ATTEMPTED",
    "DISCONNECTED": "ATTEMPTED",
    "UNCLEAR": "ATTEMPTED",
}
INTEREST_BY_OUTCOME = {"DEMO_CONFIRMED": "HIGH", "DEMO_REQUESTED": "HIGH", "INTERESTED": "MEDIUM", "NOT_INTERESTED": "NONE",
                       "OPTED_OUT": "NONE"}
# Codes that will never clear by waiting: the lead leaves the campaign queue.
PERMANENT_CODES = {"DO_NOT_CONTACT", "SUPPRESSED", "SUPPRESSED_OTHER_CHANNEL", "LEAD_NOT_INTERESTED", "CONTACT_NOT_PERMITTED",
                   "ALREADY_CUSTOMER", "DEMO_ALREADY_CONFIRMED", "NO_PHONE", "REAL_LEAD_IN_SIMULATION",
                   "MAX_ATTEMPTS_REACHED", "CAMPAIGN_MAX_ATTEMPTS_REACHED", "NO_LAWFUL_BASIS", "CONSENT_UNVERIFIED"}
CAP_CODES = {"DAILY_CALL_CAP_REACHED", "MONTHLY_BUDGET_REACHED", "CAMPAIGN_BUDGET_REACHED", "CAMPAIGN_DAILY_CAP_REACHED"}


# ── Audit ────────────────────────────────────────────────────────────────────

# ── Leads ────────────────────────────────────────────────────────────────────

class DuplicateLead(AppError):
    def __init__(self, existing_id: uuid.UUID, reason: str):
        super().__init__("DUPLICATE_LEAD", f"A lead with the same {reason} already exists", 409,
                         details={"existing_lead_id": str(existing_id), "match": reason})


def _validate_choice(value, allowed, field_name):
    if value is not None and value not in allowed:
        raise AppError("INVALID_VALUE", f"{field_name} must be one of {', '.join(allowed)}", 422)


async def find_duplicate(db: AsyncSession, *, phone_hashes=(), email_hashes=(), name_key: str, city: str | None,
                         exclude_id: uuid.UUID | None = None) -> tuple[uuid.UUID, str] | None:
    """An existing lead with the same number, e-mail address (keyed hashes, every key in rotation) or the
    same business name in the same city."""
    for col, values, label in ((SalesLead.phone_hash, list(phone_hashes), "telephone number"),
                               (SalesLead.email_hash, list(email_hashes), "e-mail address")):
        if values:
            q = select(SalesLead.id).where(col.in_(values))
            if exclude_id:
                q = q.where(SalesLead.id != exclude_id)
            hit = (await db.execute(q.limit(1))).scalar_one_or_none()
            if hit:
                return hit, label
    q = select(SalesLead.id).where(SalesLead.business_name_key == name_key,
                                   func.lower(func.coalesce(SalesLead.city, "")) == (city or "").strip().lower())
    if exclude_id:
        q = q.where(SalesLead.id != exclude_id)
    hit = (await db.execute(q.limit(1))).scalar_one_or_none()
    return (hit, "business name and city") if hit else None


def lead_hash_lists(lead: SalesLead) -> tuple[list[str], list[str]]:
    """(phone hashes, e-mail hashes) to search for this lead, under every key in rotation."""
    ph = identity.dec(lead.phone_enc) if lead.phone_enc else None
    em = identity.dec(lead.email_enc) if lead.email_enc else None
    return (identity.phone_hashes(ph) if ph else []), (identity.email_hashes(em) if em else [])


def rehash_lead(lead: SalesLead) -> None:
    """Recompute both lookup hashes from the stored (encrypted) values under the CURRENT key."""
    ph = identity.dec(lead.phone_enc) if lead.phone_enc else None
    em = identity.dec(lead.email_enc) if lead.email_enc else None
    lead.phone_hash = identity.phone_hash(ph) if ph else None
    lead.email_hash = identity.email_hash(em) if em else None
    lead.hmac_key_id = identity.current_key_id()


async def validate_assignee(db: AsyncSession, admin_id: uuid.UUID | None) -> None:
    """The assignee must be a real, active admin (the FK would otherwise surface as a 500)."""
    if admin_id is None:
        return
    ok = (await db.execute(select(AdminUser.id).where(AdminUser.id == admin_id, AdminUser.is_active.is_(True)))).scalar_one_or_none()
    if ok is None:
        raise AppError("ADMIN_NOT_FOUND", "No active admin user with that id", 422)


async def _refuse_if_suppressed(db: AsyncSession, lead: SalesLead, *, phone: bool = True, email: bool = True) -> None:
    """A number or e-mail address on the do-not-contact list (any key in rotation, AI Email Outreach opt-outs included) cannot
    be put on a lead: 409 CONTACT_SUPPRESSED, nothing is created or changed. (Chosen over "create it as DNC": a suppressed
    person should not get a new CRM record at all. CSV import reports the same rows as SUPPRESSED.)"""
    ph = identity.dec(lead.phone_enc) if (phone and lead.phone_enc) else None
    em = identity.dec(lead.email_enc) if (email and lead.email_enc) else None
    codes = await compliance.suppression_codes(
        db, phone_hashes=identity.phone_hashes(ph) if ph else [], email_hashes=identity.email_hashes(em) if em else [], phone=ph, email=em)
    if codes:
        raise AppError("CONTACT_SUPPRESSED", "This number or e-mail address is on the do-not-contact list", 409, details={"codes": codes})


def _apply_contact_fields(lead: SalesLead, data: dict) -> None:
    touched = False
    if "phone" in data:
        e164 = identity.normalize_phone(data["phone"]) if data["phone"] else None
        if data["phone"] and not e164:
            raise AppError("INVALID_PHONE", "Telephone number is not a valid South African or international number", 422)
        lead.phone_enc = identity.enc(e164)
        lead.phone_last4 = e164[-4:] if e164 else None
        touched = True
    if "email" in data:
        em = identity.normalize_email(data["email"]) if data["email"] else None
        if data["email"] and not em:
            raise AppError("INVALID_EMAIL", "E-mail address is not valid", 422)
        lead.email_enc = identity.enc(em)
        touched = True
    if touched:
        rehash_lead(lead)    # both hashes under the current key, so one hmac_key_id describes the row
    if "contact_name" in data:
        lead.contact_name_enc = identity.enc((data["contact_name"] or "").strip() or None)
    if "notes" in data:
        lead.notes_enc = identity.enc(data["notes"] or None)


async def create_lead(db: AsyncSession, data: dict, actor: uuid.UUID | None, *, _synthetic: bool = False) -> SalesLead:
    """Create a REAL lead. is_synthetic is decided here, never by the caller: only create_synthetic_lead (the
    simulation seeding path) passes _synthetic=True. A request that tries to set it is refused."""
    if not _synthetic:
        if data.get("is_synthetic"):
            raise AppError("SYNTHETIC_NOT_SETTABLE", "Synthetic test leads can only be created by the simulation seeding tool", 422)
        if data.get("source") == "SYNTHETIC":
            raise AppError("SOURCE_NOT_SETTABLE", "source SYNTHETIC is reserved for the simulation seeding tool", 422)
    name = (data.get("business_name") or "").strip()
    if not name:
        raise AppError("MISSING_BUSINESS_NAME", "Business name is required", 422)
    source = "SYNTHETIC" if _synthetic else data.get("source", "MANUAL")
    _validate_choice(source, LEAD_SOURCES, "source")
    products = data.get("products_of_interest") or []
    for p in products:
        _validate_choice(p, PRODUCT_KEYS, "products_of_interest")
    if data.get("contact_name") and not (data.get("contact_provenance") or "").strip():
        raise AppError("PROVENANCE_REQUIRED", "Say how the contact person's details were lawfully obtained", 422)
    lead = SalesLead(
        business_name=name, business_name_key=identity.business_name_key(name),
        industry=data.get("industry"), city=data.get("city"), area=data.get("area"), website=data.get("website"),
        contact_position=data.get("contact_position"),
        contact_provenance_enc=identity.enc((data.get("contact_provenance") or "").strip() or None),
        products_of_interest=products, source=source,
        source_detail_enc=identity.enc((data.get("source_detail") or "").strip() or None),
        is_synthetic=_synthetic, status="NEW", interest_level="UNKNOWN", hmac_key_id=identity.current_key_id(),
        assigned_admin_user_id=data.get("assigned_admin_user_id"), created_by_admin_user_id=actor,
    )
    _apply_contact_fields(lead, {k: data[k] for k in ("phone", "email", "contact_name", "notes") if k in data})
    await validate_assignee(db, lead.assigned_admin_user_id)
    ph_l, em_l = lead_hash_lists(lead)
    dup = await find_duplicate(db, phone_hashes=ph_l, email_hashes=em_l, name_key=lead.business_name_key, city=lead.city)
    if dup:
        raise DuplicateLead(*dup)
    if not _synthetic:
        await _refuse_if_suppressed(db, lead)
    try:
        async with db.begin_nested():     # add INSIDE the SAVEPOINT (begin_nested flushes pending objects first)
            db.add(lead)
            await db.flush()
    except IntegrityError:
        dup = await find_duplicate(db, phone_hashes=ph_l, email_hashes=em_l, name_key=lead.business_name_key, city=lead.city)
        raise DuplicateLead(*(dup or (uuid.UUID(int=0), "telephone number"))) from None
    audit(db, actor, "lead.created", "sales_lead", lead.id, {"source": lead.source, "synthetic": lead.is_synthetic})
    timeline(db, lead.id, "LEAD_CREATED", actor=actor, meta={"source": lead.source})
    return lead


async def create_synthetic_lead(db: AsyncSession, data: dict, actor: uuid.UUID | None) -> SalesLead:
    """The ONLY way to make a synthetic lead (used by the simulation seeding route). Simulated calls may only
    ever dial these, so a simulated outcome can never land on a real prospect."""
    return await create_lead(db, {k: v for k, v in data.items() if k not in ("is_synthetic", "source")}, actor, _synthetic=True)


SYNTHETIC_NUMBER_SPACE = 10000     # numbers +2799555 0000 .. 9999
SYNTHETIC_EMAIL_DOMAIN = "synthetic.example.test"
SYNTHETIC_PHONE_PREFIX = "+2799555"   # ASSUMPTION: +27 99 is not an allocated range; nothing is ever dialled in simulation anyway


async def seed_synthetic_leads(db: AsyncSession, *, count: int, product: str, actor: uuid.UUID | None,
                               with_consent: bool = True) -> list[SalesLead]:
    """The simulation seeding path: `count` clearly-labelled synthetic leads for `product`, each with a system-recorded,
    system-verified synthetic consent so simulated campaigns can run. Never touches or reuses a real lead."""
    _validate_choice(product, PRODUCT_KEYS, "product")
    now = utc_now()
    existing = (await db.execute(select(func.count(SalesLead.id)).where(SalesLead.is_synthetic.is_(True)))).scalar_one()
    out: list[SalesLead] = []
    n = int(existing)
    tries = 0
    while len(out) < count:
        n += 1
        tries += 1
        if tries > SYNTHETIC_NUMBER_SPACE + count:     # every number in the space has been tried: stop, do not spin
            raise AppError("SYNTHETIC_NUMBERS_EXHAUSTED", "The synthetic test-number space is used up; erase old synthetic leads first", 409)
        phone = f"{SYNTHETIC_PHONE_PREFIX}{n % SYNTHETIC_NUMBER_SPACE:04d}"
        try:
            lead = await create_synthetic_lead(db, {
                "business_name": f"Synthetic Test Co {product.title()} {n:04d}", "city": "Durban", "industry": "synthetic",
                "phone": phone, "products_of_interest": [product],
                # RFC 2606 reserved TLD: undeliverable by definition, so a simulated e-mail can never reach a person.
                "email": f"synthetic-{n % SYNTHETIC_NUMBER_SPACE:04d}@{SYNTHETIC_EMAIL_DOMAIN}"}, actor)
        except DuplicateLead:
            continue
        if with_consent:
            for channel in ("VOICE_CALL", "EMAIL"):
                db.add(SalesConsentRecord(
                    lead_id=lead.id, channel=channel, basis="EXPRESS_CONSENT", status="GRANTED", evidence_type="OTHER",
                    evidence_reference_enc=identity.enc("synthetic-seed"), obtained_at=now - timedelta(days=1),
                    expires_at=now + timedelta(days=300), verified_at=now))   # recorded/verified by the system: no admin ids
            lead.status = "CONTACT_PERMITTED"
        out.append(lead)
    await db.flush()
    audit(db, actor, "simulation.seeded", "sales_lead", None, {"count": len(out), "product": product})
    return out


async def get_lead(db: AsyncSession, lead_id: uuid.UUID, *, for_update: bool = False) -> SalesLead:
    q = select(SalesLead).where(SalesLead.id == lead_id)
    if for_update:
        q = q.with_for_update()
    lead = (await db.execute(q)).scalar_one_or_none()
    if lead is None:
        raise NotFoundError("Lead")
    return lead


UPDATABLE = {"business_name", "industry", "city", "area", "website", "contact_position", "contact_provenance",
             "products_of_interest", "interest_level", "preferred_meeting_time", "assigned_admin_user_id", "next_action",
             "next_action_at", "follow_up_status", "status", "phone", "email", "contact_name", "notes", "source_detail"}
_ENCRYPTED_TEXT = {"contact_provenance": "contact_provenance_enc", "source_detail": "source_detail_enc"}
# Statuses a person may set by hand. Contact permission comes only from consent
# records and DO_NOT_CONTACT only from the opt-out path, never a status edit.
MANUAL_STATUSES = {"NEW", "ATTEMPTED", "INTERESTED", "REQUESTED_CALLBACK", "NOT_INTERESTED", "CUSTOMER"}
DEMO_STATUSES = {"DEMO_REQUESTED", "DEMO_CONFIRMED"}


async def update_lead(db: AsyncSession, lead: SalesLead, data: dict, actor: uuid.UUID | None) -> SalesLead:
    unknown = set(data) - UPDATABLE
    if unknown:
        raise AppError("UNKNOWN_FIELDS", f"Cannot update: {', '.join(sorted(unknown))}", 422)
    if "status" in data:
        if lead.do_not_contact and data["status"] != "DO_NOT_CONTACT":
            raise AppError("DO_NOT_CONTACT_IS_FINAL", "An opted-out lead cannot be moved back into the pipeline", 409)
        if data["status"] not in MANUAL_STATUSES:
            raise AppError("STATUS_NOT_SETTABLE", "Contact permission comes from consent records, demo statuses from "
                           "appointments, and do-not-contact from the opt-out action", 422)
        if lead.status in DEMO_STATUSES and data["status"] not in ("CUSTOMER",):
            raise AppError("STATUS_FROM_APPOINTMENTS", "Cancel or complete the appointment instead", 409)
    _validate_choice(data.get("interest_level"), INTEREST_LEVELS, "interest_level")
    for p in data.get("products_of_interest") or []:
        _validate_choice(p, PRODUCT_KEYS, "products_of_interest")
    changed = []
    old_status, old_assignee = lead.status, lead.assigned_admin_user_id
    if "assigned_admin_user_id" in data:
        await validate_assignee(db, data["assigned_admin_user_id"])
    refusal = data.get("status") == "NOT_INTERESTED" and lead.status != "NOT_INTERESTED"
    for k in ("business_name", "industry", "city", "area", "website", "contact_position",
              "products_of_interest", "interest_level", "preferred_meeting_time", "assigned_admin_user_id", "next_action",
              "next_action_at", "follow_up_status", "status"):
        if k in data:
            setattr(lead, k, data[k].strip() if isinstance(data[k], str) else data[k])
            changed.append(k)
    for k, col in _ENCRYPTED_TEXT.items():
        if k in data:
            setattr(lead, col, identity.enc((data[k] or "").strip() or None))
            changed.append(k)
    if "business_name" in data:
        lead.business_name_key = identity.business_name_key(data["business_name"])
    contact = {k: data[k] for k in ("phone", "email", "contact_name", "notes") if k in data}
    old_phone = identity.dec(lead.phone_enc) if lead.phone_enc else None
    old_email = identity.dec(lead.email_enc) if lead.email_enc else None
    if contact:
        _apply_contact_fields(lead, contact)
        changed += list(contact)
    if lead.contact_name_enc and not lead.contact_provenance_enc:
        raise AppError("PROVENANCE_REQUIRED", "Say how the contact person's details were lawfully obtained", 422)
    if "phone" in data or "email" in data:
        await _refuse_if_suppressed(db, lead, phone="phone" in data, email="email" in data)
    if "phone" in data or "email" in data or "business_name" in data or "city" in data:
        ph_l, em_l = lead_hash_lists(lead)
        dup = await find_duplicate(db, phone_hashes=ph_l, email_hashes=em_l, name_key=lead.business_name_key, city=lead.city,
                                   exclude_id=lead.id)
        if dup:
            raise DuplicateLead(*dup)
    lead.updated_at = utc_now()
    audit(db, actor, "lead.updated", "sales_lead", lead.id, {"fields": sorted(changed)})
    # A consent is evidence about ONE number / address (same rule as a merge): changing the contact point withdraws it.
    new_phone = identity.dec(lead.phone_enc) if lead.phone_enc else None
    new_email = identity.dec(lead.email_enc) if lead.email_enc else None
    lead.consents_withdrawn = await _withdraw_consents_for_changed_contact(
        db, lead, actor, phone_changed=("phone" in data and new_phone != old_phone),
        email_changed=("email" in data and new_email != old_email))
    if lead.status != old_status:
        timeline(db, lead.id, "STATUS_CHANGED", actor=actor, meta={"from": old_status, "to": lead.status})
    if lead.assigned_admin_user_id != old_assignee:
        timeline(db, lead.id, "ASSIGNED", actor=actor,
                 meta={"to_admin_user_id": str(lead.assigned_admin_user_id) if lead.assigned_admin_user_id else None})
    if changed and set(changed) - {"status", "assigned_admin_user_id"}:
        timeline(db, lead.id, "LEAD_UPDATED", actor=actor, meta={"fields": sorted(set(changed) - {"status", "assigned_admin_user_id"})})
    if refusal:   # recorded refusal: permanent, like a refusal heard on a call
        await mark_do_not_contact(db, lead, "REFUSED_ON_CALL", actor, keep_status="NOT_INTERESTED")
    await crm.rescore(db, lead)
    return lead


PHONE_BOUND_CHANNELS = ("VOICE_CALL", "WHATSAPP", "SMS")


async def _withdraw_consents_for_changed_contact(db: AsyncSession, lead: SalesLead, actor, *, phone_changed: bool,
                                                 email_changed: bool) -> int:
    """Withdraw the GRANTED consents that belonged to a phone number / e-mail address that has just changed (or been cleared).
    Phone-bound: VOICE_CALL, WHATSAPP, SMS. E-mail: EMAIL. The lead falls back to CONTACT_NOT_PERMITTED until fresh evidence is
    recorded and verified for the new contact point. Audited (ids and counts, never the numbers) and on the timeline."""
    channels = (PHONE_BOUND_CHANNELS if phone_changed else ()) + (("EMAIL",) if email_changed else ())
    if not channels:
        return 0
    await db.flush()
    res = await db.execute(update(SalesConsentRecord).where(
        SalesConsentRecord.lead_id == lead.id, SalesConsentRecord.channel.in_(channels), SalesConsentRecord.status == "GRANTED"
    ).values(status="WITHDRAWN", withdrawn_at=utc_now(),
             withdrawn_reason="Contact detail changed: record fresh evidence for the new number or address"))
    n = res.rowcount or 0
    if n:
        await db.flush()
        still, _ = await compliance.valid_voice_consent(db, lead.id, utc_now())
        if still is None and lead.status == "CONTACT_PERMITTED":
            lead.status = "CONTACT_NOT_PERMITTED"
        fields = (["phone"] if phone_changed else []) + (["email"] if email_changed else [])
        audit(db, actor, "lead.contact_change_consents_withdrawn", "sales_lead", lead.id, {"fields": fields, "count": n})
        timeline(db, lead.id, "CONSENT_WITHDRAWN", actor=actor, meta={"reason": "CONTACT_DETAIL_CHANGED", "count": n, "fields": fields})
    return n


async def mark_do_not_contact(db: AsyncSession, lead: SalesLead, reason: str, actor: uuid.UUID | None,
                              call_id: uuid.UUID | None = None, note: str | None = None,
                              keep_status: str | None = None) -> None:
    if reason not in SUPPRESSION_REASONS:
        raise AppError("INVALID_VALUE", f"reason must be one of {', '.join(SUPPRESSION_REASONS)}", 422)
    now = utc_now()
    lead.do_not_contact = True
    lead.do_not_contact_at = lead.do_not_contact_at or now
    lead.do_not_contact_reason = reason
    lead.status = keep_status or "DO_NOT_CONTACT"
    lead.next_action = None
    lead.callback_at = None
    crm.on_do_not_contact(lead)
    # Notes are free text that could hold personal data, and suppression rows live forever: never stored.
    await _suppress(db, phone=identity.dec(lead.phone_enc) if lead.phone_enc else None,
                    email=identity.dec(lead.email_enc) if lead.email_enc else None, reason=reason, actor=actor, call_id=call_id)
    await db.flush()   # pending consent / queue rows must exist before the bulk updates below (autoflush is off)
    # Withdraw every marketing permission and take the lead out of any queue.
    await db.execute(update(SalesConsentRecord).where(
        SalesConsentRecord.lead_id == lead.id, SalesConsentRecord.status == "GRANTED"
    ).values(status="WITHDRAWN", withdrawn_at=now, withdrawn_reason=f"Do not contact: {reason}"))
    await db.execute(update(SalesCampaignLead).where(
        SalesCampaignLead.lead_id == lead.id, SalesCampaignLead.status == "QUEUED"
    ).values(status="REMOVED", last_eligibility_codes=["DO_NOT_CONTACT"]))
    # Nothing prepared for this person may go out, and future demos are cancelled.
    await db.execute(update(SalesPreparedMessage).where(
        SalesPreparedMessage.lead_id == lead.id, SalesPreparedMessage.status == "DRAFT"
    ).values(status="VOIDED", block_reason=f"Lead opted out ({reason})"))
    future = (await db.execute(select(SalesAppointment).where(
        SalesAppointment.lead_id == lead.id, SalesAppointment.status.in_(("PENDING_REQUEST", "CONFIRMED")),
        SalesAppointment.start_at > now))).scalars().all()
    for appt in future:
        await _cancel_calendar_event(appt)
        appt.status, appt.status_reason = "CANCELLED", f"Lead opted out ({reason})"
    audit(db, actor, "lead.do_not_contact", "sales_lead", lead.id, {"reason": reason, "call_id": str(call_id) if call_id else None})
    timeline(db, lead.id, "DO_NOT_CONTACT", actor=actor, meta={"reason": reason})


async def _suppress(db, *, phone: str | None, email: str | None, reason: str, actor, call_id=None) -> None:
    """Add the number / e-mail (normalised, plaintext in memory only) to the suppression list as keyed hashes under
    the CURRENT key. An entry already present under any key in rotation is not duplicated."""
    for col, value, hashes, current in (
        ("phone_hash", phone, identity.phone_hashes, identity.phone_hash),
        ("email_hash", email, identity.email_hashes, identity.email_hash),
    ):
        if not value:
            continue
        exists = (await db.execute(select(SalesSuppression.id).where(getattr(SalesSuppression, col).in_(hashes(value))))).scalar_one_or_none()
        if exists:
            continue
        db.add(SalesSuppression(**{col: current(value)}, hmac_key_id=identity.current_key_id(), reason=reason, note=None,
                                source_call_id=call_id, created_by_admin_user_id=actor))
    await db.flush()


async def add_suppression(db: AsyncSession, *, phone: str | None, email: str | None, reason: str, note: str | None,
                          actor: uuid.UUID | None) -> int:
    if reason not in SUPPRESSION_REASONS:
        raise AppError("INVALID_VALUE", f"reason must be one of {', '.join(SUPPRESSION_REASONS)}", 422)
    ph = identity.normalize_phone(phone) if phone else None
    em = identity.normalize_email(email) if email else None
    if not ph and not em:
        raise AppError("NOTHING_TO_SUPPRESS", "Give a valid telephone number or e-mail address", 422)
    await _suppress(db, phone=ph, email=em, reason=reason, actor=actor)
    # Apply to any existing lead with the same number / address (under any key in rotation).
    conds = [c for c in ((SalesLead.phone_hash.in_(identity.phone_hashes(ph))) if ph else None,
                         (SalesLead.email_hash.in_(identity.email_hashes(em))) if em else None) if c is not None]
    hits = 0
    for cond in conds:
        for lead in (await db.execute(select(SalesLead).where(cond))).scalars().all():
            if not lead.do_not_contact:
                await mark_do_not_contact(db, lead, reason, actor, note=note)
                hits += 1
    audit(db, actor, "suppression.added", "sales_suppression", None, {"reason": reason, "leads_updated": hits})
    return hits


async def erase_lead(db: AsyncSession, lead: SalesLead, actor: uuid.UUID | None, *, keep_suppression: bool = True) -> None:
    """Right-to-erasure: deletes the lead and (by cascade) its consents, calls,
    transcripts, appointments and prepared messages. A keyed hash of the number
    is kept on the suppression list so the person is not contacted again."""
    if keep_suppression:
        await _suppress(db, phone=identity.dec(lead.phone_enc) if lead.phone_enc else None,
                        email=identity.dec(lead.email_enc) if lead.email_enc else None, reason="ERASURE_REQUEST", actor=actor)
    lead_id = lead.id
    await db.delete(lead)
    await db.flush()
    audit(db, actor, "lead.erased", "sales_lead", lead_id, {"suppression_kept": keep_suppression})


# ── CSV import ───────────────────────────────────────────────────────────────

CSV_FIELDS = {
    "business_name": ("business_name", "business", "name", "company"),
    "industry": ("industry", "category", "sector"),
    "city": ("city", "town"),
    "area": ("area", "suburb", "region"),
    "phone": ("phone", "telephone", "tel", "phone_number", "number"),
    "email": ("email", "e-mail", "email_address"),
    "website": ("website", "url", "web"),
    "contact_name": ("contact_name", "contact", "contact_person"),
    "contact_position": ("contact_position", "position", "title", "role"),
    "contact_provenance": ("contact_provenance", "provenance", "how_obtained"),
    "products_of_interest": ("products", "products_of_interest", "product"),
    "source_detail": ("source_detail", "source"),
}


def _map_headers(headers: list[str]) -> dict[str, str]:
    norm = {h: h.strip().lower().replace(" ", "_") for h in headers}
    out = {}
    for field_name, aliases in CSV_FIELDS.items():
        for h, n in norm.items():
            if n in aliases and field_name not in out:
                out[field_name] = h
    return out


async def import_csv(db: AsyncSession, content: bytes, actor: uuid.UUID | None, *, dry_run: bool) -> dict:
    """Imported leads are always REAL (is_synthetic is never set from a file or a flag)."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AppError("BAD_ENCODING", "CSV must be UTF-8", 422) from None
    reader = csv.DictReader(io.StringIO(text))
    headers = reader.fieldnames or []
    mapping = _map_headers(headers)
    if "business_name" not in mapping:
        raise AppError("MISSING_COLUMN", "CSV needs a business name column", 422)
    rows = list(reader)
    if len(rows) > MAX_IMPORT_ROWS:
        raise AppError("TOO_MANY_ROWS", f"At most {MAX_IMPORT_ROWS} rows per import", 422)
    results, seen_phone, seen_email, seen_name = [], set(), set(), set()
    created = 0
    for i, raw in enumerate(rows, start=2):
        data = {f: (raw.get(h) or "").strip() for f, h in mapping.items()}
        data = {k: v for k, v in data.items() if v}
        if "products_of_interest" in data:
            data["products_of_interest"] = [p.strip().upper() for p in data["products_of_interest"].replace(";", ",").split(",") if p.strip()]
        data["source"] = "CSV_IMPORT"
        row = {"row": i, "business_name": data.get("business_name", ""), "status": "VALID", "reason": None}
        try:
            if not data.get("business_name"):
                raise AppError("MISSING_BUSINESS_NAME", "Business name is required", 422)
            ph = identity.normalize_phone(data.get("phone")) if data.get("phone") else None
            if data.get("phone") and not ph:
                raise AppError("INVALID_PHONE", "Telephone number is not valid", 422)
            em = identity.normalize_email(data.get("email")) if data.get("email") else None
            if data.get("email") and not em:
                raise AppError("INVALID_EMAIL", "E-mail address is not valid", 422)
            key = identity.business_name_key(data["business_name"])
            ph_h = identity.phone_hash(ph) if ph else None
            em_h = identity.email_hash(em) if em else None
            # A person who opted out must not come back in through a file: check before anything else.
            sup = await compliance.suppression_codes(
                db, phone_hashes=identity.phone_hashes(ph) if ph else [], email_hashes=identity.email_hashes(em) if em else [],
                phone=ph, email=em)
            if sup:
                row.update(status="SUPPRESSED", reason=("Opted out: this number or e-mail address is on the suppression list"
                                                         if "SUPPRESSED" in sup else
                                                         "Opted out in AI Email Outreach (same number or e-mail address)"))
            elif (ph_h and ph_h in seen_phone) or (em_h and em_h in seen_email) or (key, (data.get("city") or "").lower()) in seen_name:
                row.update(status="DUPLICATE", reason="Duplicate of an earlier row in this file")
            elif await find_duplicate(db, phone_hashes=identity.phone_hashes(ph) if ph else [],
                                      email_hashes=identity.email_hashes(em) if em else [], name_key=key, city=data.get("city")):
                row.update(status="DUPLICATE", reason="Already in the CRM")
            else:
                for p in data.get("products_of_interest", []):
                    _validate_choice(p, PRODUCT_KEYS, "products")
                if data.get("contact_name") and not data.get("contact_provenance"):
                    raise AppError("PROVENANCE_REQUIRED", "contact_provenance is required when a contact name is given", 422)
                if not dry_run:
                    await create_lead(db, data, actor)
                    created += 1
            if ph_h:
                seen_phone.add(ph_h)
            if em_h:
                seen_email.add(em_h)
            seen_name.add((key, (data.get("city") or "").lower()))
        except AppError as e:
            row.update(status="REJECTED", reason=e.message)
        results.append(row)
    summary = {
        "dry_run": dry_run, "mapping": mapping, "total": len(rows), "created": created,
        "valid": sum(r["status"] == "VALID" for r in results),
        "duplicates": sum(r["status"] == "DUPLICATE" for r in results),
        "suppressed": sum(r["status"] == "SUPPRESSED" for r in results),
        "rejected": sum(r["status"] == "REJECTED" for r in results),
        "rows": results[:500],
        # Imported leads are never callable until consent evidence is recorded and verified.
        "note": "Imported leads start as NEW and cannot be called until a verified consent record exists.",
    }
    if not dry_run:
        audit(db, actor, "lead.imported", "sales_lead", None,
              {k: summary[k] for k in ("total", "created", "duplicates", "rejected", "suppressed")})
    return summary


# ── Consent ──────────────────────────────────────────────────────────────────

async def add_consent(db: AsyncSession, lead: SalesLead, data: dict, actor: uuid.UUID | None) -> SalesConsentRecord:
    if lead.do_not_contact:
        raise AppError("DO_NOT_CONTACT_IS_FINAL", "This lead opted out; record a new lead only with fresh, documented consent", 409)
    _validate_choice(data.get("channel"), CONSENT_CHANNELS, "channel")
    _validate_choice(data.get("basis"), CONSENT_BASES, "basis")
    _validate_choice(data.get("evidence_type"), CONSENT_EVIDENCE_TYPES, "evidence_type")
    ref = (data.get("evidence_reference") or "").strip()
    if not ref:
        raise AppError("EVIDENCE_REQUIRED", "Consent needs an evidence reference (form id, e-mail id, recording id ...)", 422)
    now = utc_now()
    obtained = data.get("obtained_at") or now
    if obtained > now + timedelta(minutes=5):
        raise AppError("FUTURE_CONSENT", "Consent cannot be obtained in the future", 422)
    # Every consent expires, within a maximum counted from the day it was obtained.
    expires = data.get("expires_at")
    max_exp = obtained + timedelta(days=compliance.MAX_CONSENT_DAYS)
    if expires is None:
        raise AppError("CONSENT_EXPIRY_REQUIRED", f"Give an expiry date: at most {compliance.MAX_CONSENT_DAYS} days after the consent "
                       "was obtained", 422, details={"max_days": compliance.MAX_CONSENT_DAYS, "max_expires_at": max_exp.isoformat()})
    if expires <= obtained:
        raise AppError("CONSENT_EXPIRY_INVALID", "The expiry date must be after the date the consent was obtained", 422)
    if expires <= now:
        raise AppError("CONSENT_ALREADY_EXPIRED", "That consent has already expired; record fresh evidence", 422)
    if expires > max_exp:
        raise AppError("CONSENT_EXPIRY_TOO_LONG", f"A consent can last at most {compliance.MAX_CONSENT_DAYS} days from the day it was "
                       "obtained", 422, details={"max_days": compliance.MAX_CONSENT_DAYS, "max_expires_at": max_exp.isoformat()})
    rec = SalesConsentRecord(
        lead_id=lead.id, channel=data["channel"], basis=data["basis"], status="GRANTED",
        evidence_type=data["evidence_type"], evidence_reference_enc=identity.enc(ref),
        evidence_note_enc=identity.enc((data.get("evidence_note") or "").strip() or None),
        obtained_at=obtained, expires_at=expires, recorded_by_admin_user_id=actor,
    )
    db.add(rec)
    await db.flush()
    audit(db, actor, "consent.recorded", "sales_consent", rec.id, {"lead_id": str(lead.id), "channel": rec.channel, "basis": rec.basis})
    timeline(db, lead.id, "CONSENT_RECORDED", actor=actor, meta={"consent_id": str(rec.id), "channel": rec.channel})
    return rec


async def verify_consent(db: AsyncSession, rec: SalesConsentRecord, actor: uuid.UUID | None) -> SalesConsentRecord:
    if rec.status != "GRANTED":
        raise AppError("CONSENT_WITHDRAWN", "A withdrawn consent cannot be verified", 409)
    if rec.expires_at is not None and rec.expires_at <= utc_now():
        raise AppError("CONSENT_EXPIRED", "This consent has expired; record fresh evidence", 409)
    if rec.verified_at is None:
        # Four-eyes: the verifier must be a signed-in admin and must differ from the recorder.
        if actor is None:
            raise AppError("VERIFIER_REQUIRED", "A signed-in admin must verify a consent", 422)
        if rec.recorded_by_admin_user_id is not None and rec.recorded_by_admin_user_id == actor:
            raise AppError("SELF_VERIFICATION_NOT_ALLOWED",
                           "The person who recorded a consent cannot verify it: ask a colleague to check the evidence", 409)
        rec.verified_at = utc_now()
        rec.verified_by_admin_user_id = actor
        lead = await get_lead(db, rec.lead_id)
        if rec.channel == "VOICE_CALL" and lead.status in ("NEW", "CONTACT_NOT_PERMITTED"):
            lead.status = "CONTACT_PERMITTED"
        audit(db, actor, "consent.verified", "sales_consent", rec.id,
              {"lead_id": str(rec.lead_id), "recorded_by": str(rec.recorded_by_admin_user_id) if rec.recorded_by_admin_user_id else None})
        timeline(db, rec.lead_id, "CONSENT_VERIFIED", actor=actor, meta={"consent_id": str(rec.id), "channel": rec.channel})
    return rec


async def withdraw_consent(db: AsyncSession, rec: SalesConsentRecord, reason: str | None, actor: uuid.UUID | None) -> None:
    if rec.status == "WITHDRAWN":
        return
    rec.status = "WITHDRAWN"
    rec.withdrawn_at = utc_now()
    rec.withdrawn_reason = reason
    await db.flush()   # autoflush is off: the re-check below must see the withdrawal
    lead = await get_lead(db, rec.lead_id)
    still, _ = await compliance.valid_voice_consent(db, lead.id, utc_now())
    if rec.channel == "VOICE_CALL" and still is None and lead.status in ("NEW", "CONTACT_PERMITTED"):
        lead.status = "CONTACT_NOT_PERMITTED"
    audit(db, actor, "consent.withdrawn", "sales_consent", rec.id, {"lead_id": str(rec.lead_id)})
    timeline(db, rec.lead_id, "CONSENT_WITHDRAWN", actor=actor, meta={"consent_id": str(rec.id), "channel": rec.channel})


async def channel_authorised(db: AsyncSession, lead_id: uuid.UUID, channel: str, now: datetime) -> bool:
    rows = (await db.execute(select(SalesConsentRecord).where(
        SalesConsentRecord.lead_id == lead_id, SalesConsentRecord.channel == channel,
        SalesConsentRecord.status == "GRANTED", SalesConsentRecord.verified_at.is_not(None),
    ))).scalars().all()
    return any(r.expires_at is None or r.expires_at > now for r in rows)


# ── Settings / emergency stop ────────────────────────────────────────────────

async def set_emergency_stop(db: AsyncSession, on: bool, reason: str | None, actor: uuid.UUID | None) -> SalesSettings:
    # autoflush is off platform-wide: flush pending changes first, or a campaign
    # activated earlier in this transaction would escape the bulk pause below.
    await db.flush()
    st = await compliance.get_settings_row(db, for_update=True)
    st.emergency_stop = on
    st.emergency_stop_at = utc_now() if on else None
    st.emergency_stop_by = actor if on else None
    st.emergency_stop_reason = reason if on else None
    paused = 0
    if on:
        res = await db.execute(update(SalesCampaign).where(SalesCampaign.status == "ACTIVE").values(
            status="PAUSED", paused_reason="Emergency stop"))
        paused = res.rowcount or 0
    audit(db, actor, "emergency_stop." + ("on" if on else "off"), "sales_settings", None, {"campaigns_paused": paused})
    return st


SETTINGS_FIELDS = {"calling_window", "public_holidays", "daily_call_cap", "monthly_budget_cap_cents", "max_call_seconds",
                   "transcript_retention_days", "unconsented_lead_retention_days", "leave_voicemail", "follow_up_rules",
                   "cost_profile"}


async def update_settings(db: AsyncSession, data: dict, actor: uuid.UUID | None) -> SalesSettings:
    unknown = set(data) - SETTINGS_FIELDS
    if unknown:
        raise AppError("UNKNOWN_FIELDS", f"Cannot update: {', '.join(sorted(unknown))}", 422)
    st = await compliance.get_settings_row(db, for_update=True)
    if "calling_window" in data:
        try:
            data["calling_window"] = compliance.validate_window(data["calling_window"] or {})
        except compliance.WindowValidationError as e:
            raise AppError("INVALID_CALLING_WINDOW", str(e), 422) from None
    if "cost_profile" in data and data["cost_profile"] not in costs.PROFILES:
        raise AppError("INVALID_VALUE", "Unknown cost profile", 422)
    if "follow_up_rules" in data:
        rules = dict(compliance.DEFAULT_FOLLOW_UP_RULES)
        rules.update({k: v for k, v in (data["follow_up_rules"] or {}).items() if k in rules})
        if int(rules["max_attempts_total"]) > 3 or int(rules["min_hours_between_attempts"]) < 24:
            raise AppError("RULES_TOO_AGGRESSIVE", "At most 3 attempts per lead and at least 24 hours between attempts", 422)
        data["follow_up_rules"] = rules
    for k in ("daily_call_cap", "monthly_budget_cap_cents"):
        if k in data and int(data[k]) < 0:
            raise AppError("INVALID_VALUE", f"{k} cannot be negative", 422)
    for k, v in data.items():
        setattr(st, k, v)
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError:
        raise AppError("INVALID_SETTINGS", "A value is outside its permitted range", 422) from None
    audit(db, actor, "settings.updated", "sales_settings", None, {"fields": sorted(data)})
    return st


# ── Campaigns ────────────────────────────────────────────────────────────────

async def create_campaign(db: AsyncSession, data: dict, actor: uuid.UUID | None) -> SalesCampaign:
    if data.get("mode", "SIMULATION") != "SIMULATION":
        raise AppError("LIVE_MODE_NOT_AVAILABLE", "Only SIMULATION campaigns exist until the live pilot is approved", 422)
    if data.get("product_focus"):
        _validate_choice(data["product_focus"], PRODUCT_KEYS, "product_focus")
    c = SalesCampaign(name=(data.get("name") or "").strip() or "Untitled campaign", product_focus=data.get("product_focus"),
                      mode="SIMULATION", status="DRAFT",
                      max_attempts_per_lead=data.get("max_attempts_per_lead", 2),
                      min_hours_between_attempts=data.get("min_hours_between_attempts", 72),
                      daily_call_cap=data.get("daily_call_cap", 50), budget_cap_cents=data.get("budget_cap_cents", 50000),
                      created_by_admin_user_id=actor)
    db.add(c)
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError:
        raise AppError("INVALID_CAMPAIGN", "Attempts must be 1-3, at least 24 hours apart, budget not negative", 422) from None
    audit(db, actor, "campaign.created", "sales_campaign", c.id, {"product_focus": c.product_focus})
    return c


async def get_campaign(db: AsyncSession, cid: uuid.UUID, *, for_update: bool = False) -> SalesCampaign:
    q = select(SalesCampaign).where(SalesCampaign.id == cid)
    if for_update:
        q = q.with_for_update()
    c = (await db.execute(q)).scalar_one_or_none()
    if c is None:
        raise NotFoundError("Campaign")
    return c


async def add_campaign_leads(db: AsyncSession, c: SalesCampaign, lead_ids: list[uuid.UUID], actor, now: datetime) -> dict:
    if c.channel == "EMAIL":
        raise AppError("EMAIL_CAMPAIGN", "Use the Mia e-mail campaign tools for this campaign", 422)
    if c.status in ("COMPLETED", "CANCELLED"):
        raise AppError("CAMPAIGN_CLOSED", "This campaign is closed", 409)
    st = await compliance.get_settings_row(db)
    added, skipped = 0, []
    for lid in lead_ids:
        lead = (await db.execute(select(SalesLead).where(SalesLead.id == lid))).scalar_one_or_none()
        if lead is None:
            skipped.append({"lead_id": str(lid), "codes": ["NOT_FOUND"]})
            continue
        exists = (await db.execute(select(SalesCampaignLead.id).where(
            SalesCampaignLead.campaign_id == c.id, SalesCampaignLead.lead_id == lid))).scalar_one_or_none()
        if exists:
            skipped.append({"lead_id": str(lid), "codes": ["ALREADY_IN_CAMPAIGN"]})
            continue
        el = await compliance.check_eligibility(db, lead, now=now, settings=st, campaign=None)
        permanent = [x for x in el.codes if x in PERMANENT_CODES]
        if permanent:
            skipped.append({"lead_id": str(lid), "codes": permanent})
            continue
        db.add(SalesCampaignLead(campaign_id=c.id, lead_id=lid, status="QUEUED", last_eligibility_codes=el.codes))
        added += 1
    await db.flush()
    audit(db, actor, "campaign.leads_added", "sales_campaign", c.id, {"added": added, "skipped": len(skipped)})
    return {"added": added, "skipped": skipped}


TRANSITIONS = {
    "start": ({"DRAFT", "PAUSED"}, "ACTIVE"),
    "pause": ({"ACTIVE"}, "PAUSED"),
    "resume": ({"PAUSED"}, "ACTIVE"),
    "complete": ({"ACTIVE", "PAUSED"}, "COMPLETED"),
    "cancel": ({"DRAFT", "ACTIVE", "PAUSED"}, "CANCELLED"),
}


async def transition_campaign(db: AsyncSession, c: SalesCampaign, action: str, reason: str | None, actor) -> SalesCampaign:
    if action not in TRANSITIONS:
        raise AppError("INVALID_ACTION", "Unknown campaign action", 422)
    allowed, target = TRANSITIONS[action]
    if c.status not in allowed:
        raise AppError("INVALID_TRANSITION", f"Cannot {action} a {c.status} campaign", 409)
    if target == "ACTIVE":
        st = await compliance.get_settings_row(db)
        if st.emergency_stop:
            raise AppError("EMERGENCY_STOP_ACTIVE", "Release the emergency stop before starting campaigns", 409)
    c.status = target
    c.paused_reason = reason if target == "PAUSED" else None
    audit(db, actor, f"campaign.{action}", "sales_campaign", c.id, {"status": target})
    return c


# ── Booking (real-DB implementation of the conversation's Booker port) ───────

class DbBooker:
    def __init__(self, db: AsyncSession, *, lead: SalesLead, call: SalesCall, rep_id, calendar_name: str | None,
                 calendar_fails: bool, now: datetime, product: str | None):
        self.db, self.lead, self.call, self.rep = db, lead, call, rep_id
        self.cal = cal.get_calendar(cal.resolve_calendar_name(calendar_name, fails=calendar_fails), fail_create=calendar_fails)
        self.now = now
        self.product_fn = lambda: product
        self.appointment: SalesAppointment | None = None
        self.taken_alternatives: list[datetime] = []

    async def check(self, slot):
        return await cal.check_slot(self.cal, self.db, self.rep, slot, 30, self.now)

    async def book(self, slot, contact_method):
        """CONFIRMED | PENDING | SLOT_TAKEN. A slot that was free at check time but is gone now
        (another booking landed in between) must not abort the call or the campaign batch: the
        attempt runs in a savepoint, and the lead is offered alternatives (SLOT_TAKEN) or, when
        none exist, a pending request that a person confirms (PENDING, no appointment row)."""
        try:
            async with self.db.begin_nested():
                appt, status = await book_appointment(
                    self.db, lead=self.lead, call_id=self.call.id, rep_id=self.rep, start=slot, minutes=30,
                    demo_type=self.product_fn() or (self.lead.products_of_interest or ["POS"])[0], meeting_format="VIDEO",
                    contact_method=contact_method, calendar=self.cal, actor=None, now=self.now)
        except AppError as e:
            if e.code != "SLOT_UNAVAILABLE":
                raise
            _, _, alts = await cal.check_slot(self.cal, self.db, self.rep, slot, 30, self.now)
            self.taken_alternatives = alts
            self.appointment = None
            return "SLOT_TAKEN" if alts else "PENDING"
        self.appointment = appt
        return "CONFIRMED" if status == "CONFIRMED" else "PENDING"


async def book_appointment(db: AsyncSession, *, lead: SalesLead, call_id, rep_id, start: datetime, minutes: int,
                           demo_type: str, meeting_format: str, contact_method: str | None, calendar: cal.BaseCalendar,
                           actor, now: datetime, notes: str | None = None, rescheduled_from: uuid.UUID | None = None
                           ) -> tuple[SalesAppointment, str]:
    _validate_choice(demo_type, PRODUCT_KEYS, "demo_type")
    _validate_choice(meeting_format, ("VIDEO", "PHONE", "IN_PERSON"), "meeting_format")
    _validate_choice(contact_method, ("EMAIL", "WHATSAPP", "PHONE"), "contact_method")
    end = start + timedelta(minutes=minutes)
    await cal.lock_rep(db, rep_id)
    ok, reason, _ = await cal.check_slot(calendar, db, rep_id, start, minutes, now)
    if not ok:
        raise AppError("SLOT_UNAVAILABLE", f"That slot is not available ({reason})", 409, details={"reason": reason})
    appt = SalesAppointment(lead_id=lead.id, call_id=call_id, demo_type=demo_type, start_at=start, end_at=end,
                            meeting_format=meeting_format, contact_method=contact_method, assigned_admin_user_id=rep_id,
                            status="PENDING_REQUEST", calendar_provider=calendar.name, timezone="Africa/Johannesburg",
                            notes_enc=identity.enc((notes or "").strip() or None),
                            reminder_at=max(start - timedelta(hours=24), now), rescheduled_from_id=rescheduled_from)
    if calendar.connected:
        try:
            appt.calendar_event_id = await calendar.create_event(db, rep_id, start, end, f"NextGen demo: {lead.business_name}")
            appt.status = "CONFIRMED"
        except cal.CalendarError as e:
            appt.status_reason = f"Calendar did not accept the event: {e}. Needs manual confirmation."
    else:
        appt.status_reason = "No calendar connected: saved as a request for a person to confirm."
    try:
        async with db.begin_nested():     # the add happens INSIDE: begin_nested() flushes whatever is pending before the SAVEPOINT
            db.add(appt)
            await db.flush()
    except IntegrityError as e:
        # Backstop: the database refused an overlapping booking that slipped past the advisory lock + check.
        if "ex_sales_appointments_rep_no_overlap" in str(getattr(e, "orig", e)):
            raise AppError("SLOT_UNAVAILABLE", "That slot is not available (CONFLICT)", 409, details={"reason": "CONFLICT"}) from None
        raise
    lead.demo_requested = True
    lead.preferred_meeting_time = speak_slot(start)
    await sync_demo_status(db, lead, now)
    if rescheduled_from is None:
        await prepare_message(db, lead, appt, "CONFIRMATION" if appt.status == "CONFIRMED" else "FOLLOW_UP", now)
    audit(db, actor, "appointment.created", "sales_appointment", appt.id,
          {"lead_id": str(lead.id), "status": appt.status, "calendar": calendar.name})
    timeline(db, lead.id, "APPOINTMENT_CREATED", actor=actor, meta={"appointment_id": str(appt.id), "status": appt.status})
    return appt, appt.status


def _message_body(lead: SalesLead, appt: SalesAppointment | None, purpose: str) -> str:
    when = speak_slot(appt.start_at) if appt else ""
    product = kb.PRODUCTS.get(appt.demo_type).name if appt and appt.demo_type in kb.PRODUCTS else "NextGen software"
    if purpose == "CONFIRMATION":
        return (f"Hello, this confirms your {product} demonstration with NextGen Intelligence on {when} (SAST), "
                f"{appt.meeting_format.lower().replace('_', ' ')}. Reply to reschedule. Reply STOP to opt out of marketing.")
    if purpose == "REMINDER":
        return f"Reminder: your NextGen Intelligence {product} demonstration is on {when} (SAST). Reply to reschedule."
    if purpose == "RESCHEDULE":
        if appt and appt.status != "CONFIRMED":
            return (f"We have asked to move your NextGen Intelligence demonstration to {when} (SAST). This is not confirmed yet; "
                    "a consultant will confirm it with you.")
        return f"Your NextGen Intelligence demonstration has moved to {when} (SAST). Reply if this does not suit you."
    if purpose == "CANCELLATION":
        return "Your NextGen Intelligence demonstration has been cancelled. Reply if you would like a new time."
    return (f"Hello, thank you for your interest in {product}. A NextGen consultant will contact you to confirm a demonstration "
            f"time{(' (you requested ' + when + ')') if when else ''}. Reply STOP to opt out of marketing.")


async def prepare_message(db: AsyncSession, lead: SalesLead, appt: SalesAppointment | None, purpose: str, now: datetime
                          ) -> SalesPreparedMessage:
    """Prepare (never send) a message. DRAFT only when the channel has a
    verified permission for this lead; otherwise BLOCKED_NOT_AUTHORISED."""
    channel = {"EMAIL": "EMAIL", "WHATSAPP": "WHATSAPP"}.get((appt.contact_method if appt else None) or "", "EMAIL")
    ok = not lead.do_not_contact and await channel_authorised(db, lead.id, channel, now)
    msg = SalesPreparedMessage(lead_id=lead.id, appointment_id=appt.id if appt else None, channel=channel, purpose=purpose,
                               status="DRAFT" if ok else "BLOCKED_NOT_AUTHORISED",
                               block_reason=None if ok else f"No verified {channel} permission for this lead",
                               body=_message_body(lead, appt, purpose))
    db.add(msg)
    await db.flush()
    return msg


async def get_appointment(db: AsyncSession, aid: uuid.UUID) -> SalesAppointment:
    a = (await db.execute(select(SalesAppointment).where(SalesAppointment.id == aid).with_for_update())).scalar_one_or_none()
    if a is None:
        raise NotFoundError("Appointment")
    return a


async def change_appointment(db: AsyncSession, appt: SalesAppointment, action: str, *, actor, now: datetime,
                             new_start: datetime | None = None, reason: str | None = None,
                             calendar_name: str | None = None, calendar_fails: bool = False) -> SalesAppointment:
    lead = await get_lead(db, appt.lead_id)
    # Existing events are cancelled on the calendar that holds them, never a request-chosen one.
    stored = cal.stored_calendar(appt.calendar_provider, fail_create=calendar_fails)      # a disallowed MOCK is just "not connected"
    calendar = (cal.get_calendar(cal.resolve_calendar_name(calendar_name, fails=calendar_fails), fail_create=calendar_fails)
                if action in ("confirm", "reschedule") else stored)
    if appt.status in ("CANCELLED", "RESCHEDULED", "COMPLETED", "NO_SHOW"):
        raise AppError("APPOINTMENT_CLOSED", f"This appointment is {appt.status}", 409)
    if action == "cancel":
        await _cancel_calendar_event(appt, strict=True)
        appt.status, appt.status_reason = "CANCELLED", reason
        await _void_drafts(db, appt.id, "Appointment cancelled")
        await db.flush()
        await sync_demo_status(db, lead, now)
        await prepare_message(db, lead, appt, "CANCELLATION", now)
    elif action == "confirm":
        if appt.status != "PENDING_REQUEST":
            raise AppError("INVALID_TRANSITION", "Only a pending request can be confirmed", 409)
        if not calendar.connected:
            raise AppError("CALENDAR_NOT_CONNECTED", "Connect a calendar before confirming; the request stays pending", 409)
        try:
            appt.calendar_event_id = await calendar.create_event(db, appt.assigned_admin_user_id, appt.start_at, appt.end_at,
                                                                 f"NextGen demo: {lead.business_name}")
        except cal.CalendarError as e:
            raise AppError("CALENDAR_FAILED", f"Calendar did not accept the event ({e}); still pending", 502) from None
        appt.calendar_provider = calendar.name
        appt.status, appt.status_reason = "CONFIRMED", None
        await db.flush()
        await sync_demo_status(db, lead, now)
        await _void_drafts(db, appt.id, "Superseded by confirmation")
        await prepare_message(db, lead, appt, "CONFIRMATION", now)
    elif action == "reschedule":
        if new_start is None:
            raise AppError("NEW_TIME_REQUIRED", "Give the new start time", 422)
        minutes = int((appt.end_at - appt.start_at).total_seconds() // 60)
        old_status = appt.status
        appt.status = "RESCHEDULED"        # frees its own slot for the conflict check
        await db.flush()
        try:
            new, _ = await book_appointment(db, lead=lead, call_id=appt.call_id, rep_id=appt.assigned_admin_user_id,
                                            start=new_start, minutes=minutes, demo_type=appt.demo_type,
                                            meeting_format=appt.meeting_format, contact_method=appt.contact_method,
                                            calendar=calendar, actor=actor, now=now, notes=identity.dec(appt.notes_enc) if appt.notes_enc else None,
                                            rescheduled_from=appt.id)
        except AppError:
            appt.status = old_status
            await db.flush()
            raise
        await _cancel_calendar_event(appt)
        appt.status_reason = reason or "Rescheduled"
        await _void_drafts(db, appt.id, "Appointment rescheduled")
        await prepare_message(db, lead, new, "RESCHEDULE", now)
        audit(db, actor, "appointment.rescheduled", "sales_appointment", appt.id, {"new_id": str(new.id), "lead_id": str(lead.id)})
        timeline(db, lead.id, "APPOINTMENT_RESCHEDULED", actor=actor, meta={"appointment_id": str(appt.id), "new_id": str(new.id)})
        return new
    elif action in ("complete", "no_show"):
        if appt.status != "CONFIRMED":
            raise AppError("INVALID_TRANSITION", "Only a confirmed appointment can be completed or marked no-show", 409)
        appt.status = "COMPLETED" if action == "complete" else "NO_SHOW"
        await db.flush()
        await sync_demo_status(db, lead, now)
        lead.next_action = "Follow up after the demo" if action == "complete" else "Re-arrange the missed demo"
        lead.next_action_at = now
    else:
        raise AppError("INVALID_ACTION", "Unknown appointment action", 422)
    audit(db, actor, f"appointment.{action}", "sales_appointment", appt.id, {"status": appt.status, "lead_id": str(lead.id)})
    timeline(db, lead.id, f"APPOINTMENT_{action.upper()}", actor=actor, meta={"appointment_id": str(appt.id), "status": appt.status})
    return appt


# ── Simulated calls ──────────────────────────────────────────────────────────

def _blocked_outcome(codes: list[str]) -> str:
    if "EMERGENCY_STOP" in codes:
        return "BLOCKED_STOPPED"
    if any(c in CAP_CODES for c in codes):
        return "BLOCKED_CAP"
    return "BLOCKED_INELIGIBLE"


def _default_persona(lead: SalesLead) -> str:
    prods = lead.products_of_interest or []
    return {"POS": "INTERESTED_RESTAURANT_OWNER", "PROPERTY": "PROPERTY_MANAGER", "CONSTRUCTION": "CONSTRUCTION_FIRM",
            "FLEET": "FLEET_OPERATOR_GPS", "INVENTORY": "RETAIL_INVENTORY"}.get(prods[0] if prods else "", "INTERESTED_RESTAURANT_OWNER")


async def place_simulated_call(
    db: AsyncSession,
    lead: SalesLead,
    *,
    actor: uuid.UUID | None,
    persona_key: str | None = None,
    campaign: SalesCampaign | None = None,
    now: datetime | None = None,
    calendar_name: str | None = None,
    calendar_fails: bool = False,
    clock_for_engine=None,
) -> SalesCall:
    now = now or utc_now()
    # Row lock: daily/monthly cap checks and the call insert are serialised across workers.
    st = await compliance.get_settings_row(db, for_update=True)
    persona = PERSONAS.get(persona_key or _default_persona(lead))
    if persona is None:
        raise AppError("UNKNOWN_PERSONA", "Unknown synthetic persona", 422)

    el = await compliance.check_eligibility(db, lead, now=now, settings=st, campaign=campaign, mode="SIMULATION")
    if not el.eligible:
        call = SalesCall(lead_id=lead.id, campaign_id=campaign.id if campaign else None, mode="SIMULATION", provider="mock",
                         status="BLOCKED", outcome=_blocked_outcome(el.codes), blocked_codes=el.codes, started_at=now,
                         ended_at=now, initiated_by_admin_user_id=actor, cost_profile=st.cost_profile)
        db.add(call)
        await db.flush()
        audit(db, actor, "call.blocked", "sales_call", call.id, {"lead_id": str(lead.id), "codes": el.codes})
        if campaign is not None and any(c in CAP_CODES for c in el.codes) and campaign.status == "ACTIVE":
            campaign.status, campaign.paused_reason = "PAUSED", "Usage cap reached: " + ", ".join(c for c in el.codes if c in CAP_CODES)
            audit(db, None, "campaign.auto_paused", "sales_campaign", campaign.id, {"codes": [c for c in el.codes if c in CAP_CODES]})
        return call

    call = SalesCall(lead_id=lead.id, campaign_id=campaign.id if campaign else None, mode="SIMULATION", provider="mock",
                     status="DIALING", started_at=now, initiated_by_admin_user_id=actor, cost_profile=st.cost_profile)
    db.add(call)
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError:
        # Another worker already holds this lead's only active-call slot.
        call = SalesCall(lead_id=lead.id, campaign_id=campaign.id if campaign else None, mode="SIMULATION", provider="mock",
                         status="BLOCKED", outcome="BLOCKED_INELIGIBLE", blocked_codes=["CALL_IN_PROGRESS"], started_at=now,
                         ended_at=now, initiated_by_admin_user_id=actor)
        db.add(call)
        await db.flush()
        audit(db, actor, "call.blocked", "sales_call", call.id, {"lead_id": str(lead.id), "codes": ["CALL_IN_PROGRESS"]})
        return call
    call.status = "IN_PROGRESS"
    await db.flush()

    consent = await db.get(SalesConsentRecord, el.consent_id) if el.consent_id else None
    contact = identity.dec(lead.contact_name_enc) if lead.contact_name_enc else None
    ctx = LeadContext(
        business_name=lead.business_name, contact_first_name=(contact.split()[0] if contact else None),
        products_of_interest=tuple(lead.products_of_interest or ()), industry=lead.industry,
        consent_basis=consent.basis if consent else None, recording=bool(st.recording_enabled), handover_available=False,
        demo_hours=cal.describe_hours(await cal.rep_hours(db, lead.assigned_admin_user_id or actor)),
    )
    engine_clock = clock_for_engine or (lambda: now)
    engine = MiaEngine(ctx, engine_clock)
    line = MockTelephony(answer=persona.answer, steps=list(persona.steps), outage=persona.outage)
    stt, tts = get_speech()
    rep = lead.assigned_admin_user_id or actor
    booker = DbBooker(db, lead=lead, call=call, rep_id=rep, calendar_name=calendar_name, calendar_fails=calendar_fails,
                      now=now, product=None)
    phone = identity.dec(lead.phone_enc) or ""
    # Mobile vs landline: SA mobile prefixes 06x/07x/08x (+27 6/7/8).
    is_mobile = phone[3:4] in ("6", "7", "8")

    booker.product_fn = lambda: engine.s.product   # the demo type is whatever product Mia identified

    result = await run_call(engine=engine, line=line, stt=stt, tts=tts, booker=booker, to_e164=phone,
                            call_ref=str(call.id), max_call_seconds=st.max_call_seconds, leave_voicemail=st.leave_voicemail,
                            handover_number=None, is_mobile=is_mobile, recorded=bool(st.recording_enabled), clock=engine_clock)

    cost = costs.estimate(result.usage, st.cost_profile)
    call.status = "FAILED" if result.outcome == "PROVIDER_ERROR" else "COMPLETED"
    call.outcome = result.outcome
    call.answered_by = result.answered_by
    call.provider_call_id = result.provider_call_id
    call.detected_product = engine.s.product
    call.answered_at = now if result.dial_status == "ANSWERED" else None
    call.duration_seconds = result.duration_seconds
    call.ended_at = now + timedelta(seconds=result.duration_seconds)
    call.billable_seconds = cost.billable_seconds
    call.cost_telephony_micro, call.cost_stt_micro = cost.telephony_micro, cost.stt_micro
    call.cost_llm_micro, call.cost_tts_micro = cost.llm_micro, cost.tts_micro
    # A call the provider never connected costs nothing to estimate.
    call.cost_total_cents = 0 if result.outcome == "PROVIDER_ERROR" else cost.total_cents
    call.cost_basis = "ESTIMATED"
    call.usage_json = {"connected_seconds": result.usage.connected_seconds, "ring_seconds": result.usage.ring_seconds,
                       "tts_chars": result.usage.tts_chars, "llm_input_tokens": result.usage.llm_input_tokens,
                       "llm_output_tokens": result.usage.llm_output_tokens, "is_mobile": is_mobile, "persona": persona.key,
                       "engine": engine.name, "kb_version": kb.KB_VERSION}
    call.ai_disclosed = result.ai_disclosed
    call.recording_disclosed = bool(st.recording_enabled) and result.ai_disclosed
    call.guard_violations = result.guard_violations
    if result.transcript:
        call.transcript_enc = identity.enc(json.dumps(result.transcript))
        call.transcript_purge_after = now + timedelta(days=st.transcript_retention_days)
    call.summary = _summary(engine, result)
    if result.guard_violations:
        call.review_status = "FLAGGED"
        call.review_reason = "Reply guard intervened: " + ", ".join(sorted(set(result.guard_violations)))

    # CRM update
    if result.outcome != "PROVIDER_ERROR":
        lead.call_attempts += 1
        lead.last_call_at = now
    lead.last_outcome = result.outcome
    if result.outcome in INTEREST_BY_OUTCOME:
        lead.interest_level = INTEREST_BY_OUTCOME[result.outcome]
    new_status = OUTCOME_TO_STATUS.get(result.outcome)
    if new_status and lead.status not in ("DEMO_CONFIRMED", "DO_NOT_CONTACT") and result.outcome not in ("DEMO_CONFIRMED", "DEMO_REQUESTED"):
        lead.status = new_status
    if result.outcome == "DEMO_REQUESTED" and (result.booking_slot is None or booker.appointment is None) and lead.status not in DEMO_STATUSES:
        # The person asked for a demo but no appointment row exists (no time agreed, or the slot was taken
        # at booking and nothing else was free): record the request so a consultant confirms a time.
        lead.status, lead.demo_requested = "DEMO_REQUESTED", True
        if result.booking_slot is not None:
            lead.preferred_meeting_time = speak_slot(result.booking_slot)
            lead.next_action, lead.next_action_at = "Confirm a demo time (the requested slot was taken)", now
    if engine.s.product and engine.s.product not in (lead.products_of_interest or []):
        lead.products_of_interest = list(lead.products_of_interest or []) + [engine.s.product]
    lead.follow_up_status = _follow_up(result.outcome)
    for a in result.actions:
        if a.kind == "SUPPRESS":
            reason = a.data.get("reason", "OPT_OUT_ON_CALL")
            await mark_do_not_contact(db, lead, reason, actor, call_id=call.id,
                                      keep_status="NOT_INTERESTED" if reason == "REFUSED_ON_CALL" else None)
        elif a.kind == "FLAG":
            call.review_status = "FLAGGED"
            call.review_reason = a.data.get("reason")
        elif a.kind == "CALLBACK":
            lead.callback_at = datetime.fromisoformat(a.data["at"]) if a.data.get("at") else None
            lead.next_action = ("Consultant to call back (person requested)" if a.data.get("human") else "Call back as requested")
            lead.next_action_at = lead.callback_at
        elif a.kind == "NOTE":
            lead.next_action = a.data.get("next_action")
            lead.next_action_at = now
        elif a.kind == "HANDOVER":
            lead.next_action = "Consultant to take over the conversation"
            lead.next_action_at = now
    if result.outcome in ("NO_ANSWER", "BUSY", "VOICEMAIL"):
        rules = compliance.follow_up_rules(st)
        lead.next_action = "Retry later" if lead.call_attempts < rules["max_attempts_total"] else "No further calls (attempt limit)"
        lead.next_action_at = now + timedelta(hours=rules["min_hours_between_attempts"]) if lead.call_attempts < rules["max_attempts_total"] else None
    if result.outcome == "NOT_INTERESTED":
        lead.next_action, lead.next_action_at = None, None
    # Qualification: what was learned goes into structured, encrypted rows (not only the transcript),
    # the fit score is recomputed, and a lead worth a person's time lands in the consultant queue.
    await crm.record_call_qualification(db, lead, call, engine.s, result.transcript, now)
    await crm.rescore(db, lead, now=now)
    human = any(a.kind == "HANDOVER" or (a.kind == "CALLBACK" and a.data.get("human")) for a in result.actions)
    await crm.apply_auto_handoff(db, lead, outcome=result.outcome, human_requested=human, now=now)
    lead.updated_at = utc_now()

    if campaign is not None:
        campaign.spent_cents += call.cost_total_cents
        cl = (await db.execute(select(SalesCampaignLead).where(
            SalesCampaignLead.campaign_id == campaign.id, SalesCampaignLead.lead_id == lead.id))).scalar_one_or_none()
        if cl is not None:
            cl.attempts += 1 if result.outcome != "PROVIDER_ERROR" else 0
            cl.last_attempt_at = now
            retry = result.outcome in ("NO_ANSWER", "BUSY", "VOICEMAIL", "PROVIDER_ERROR", "CALLBACK_REQUESTED", "HANDOVER_REQUESTED")
            if not retry or cl.attempts >= campaign.max_attempts_per_lead:
                cl.status = "DONE"
    await db.flush()
    audit(db, actor, "call.completed", "sales_call", call.id,
          {"lead_id": str(lead.id), "outcome": call.outcome, "cost_cents": call.cost_total_cents,
           "guard_violations": len(result.guard_violations), "persona": persona.key})
    timeline(db, lead.id, "CALL_COMPLETED", actor=actor, meta={"call_id": str(call.id), "outcome": call.outcome})
    return call


def _follow_up(outcome: str) -> str:
    return {"DEMO_CONFIRMED": "DEMO_BOOKED", "DEMO_REQUESTED": "CONFIRM_DEMO_TIME", "INTERESTED": "SEND_INFO",
            "CALLBACK_REQUESTED": "CALLBACK_DUE", "HANDOVER_REQUESTED": "CONSULTANT_CALLBACK", "NO_ANSWER": "RETRY",
            "BUSY": "RETRY", "VOICEMAIL": "RETRY", "NOT_INTERESTED": "CLOSED", "OPTED_OUT": "CLOSED_DO_NOT_CONTACT",
            "WRONG_NUMBER": "CLOSED_DO_NOT_CONTACT", "GATEKEEPER_NO_ACCESS": "REVIEW", "DISCONNECTED": "REVIEW",
            "UNCLEAR": "REVIEW", "PROVIDER_ERROR": "RETRY"}.get(outcome, "REVIEW")


def _summary(engine: MiaEngine, r) -> str:
    s = engine.s
    parts = [f"Outcome {r.outcome}."]
    if s.product:
        parts.append(f"Product: {kb.PRODUCTS[s.product].name}.")
    if s.business_description:
        parts.append("Business described.")
    if s.current_software:
        parts.append("Current system captured.")
    if s.problems:
        parts.append(f"{len(s.problems)} problem(s) noted.")
    if s.questions_answered:
        parts.append("Answered: " + ", ".join(s.questions_answered) + ".")
    if s.open_questions:
        parts.append(f"{len(s.open_questions)} question(s) for a consultant.")
    if r.booking_slot:
        parts.append(f"Demo {r.booking_status.lower()} for {speak_slot(r.booking_slot)}.")
    if s.callback_at:
        parts.append(f"Callback {speak_slot(s.callback_at)}.")
    return " ".join(parts)


async def run_campaign_batch(db: AsyncSession, c: SalesCampaign, *, actor, limit: int, now: datetime,
                             persona_overrides: dict[str, str] | None = None, calendar_name: str | None = None) -> dict:
    """Process up to `limit` queued leads. A lead that is temporarily ineligible
    (hours, gap, caps) stays QUEUED; a permanently ineligible one is skipped."""
    if c.channel == "EMAIL":
        raise AppError("EMAIL_CAMPAIGN", "E-mail campaigns are sent by Mia's e-mail cycle, not the call runner", 422)
    if c.status != "ACTIVE":
        raise AppError("CAMPAIGN_NOT_ACTIVE", "Start or resume the campaign first", 409)
    queued = (await db.execute(select(SalesCampaignLead).where(
        SalesCampaignLead.campaign_id == c.id, SalesCampaignLead.status == "QUEUED"
    ).order_by(SalesCampaignLead.added_at).limit(limit))).scalars().all()
    out = {"processed": 0, "called": 0, "blocked": 0, "skipped": 0, "calls": []}
    for cl in queued:
        if c.status != "ACTIVE":
            break
        lead = await get_lead(db, cl.lead_id, for_update=True)
        call = await place_simulated_call(db, lead, actor=actor, campaign=c, now=now, calendar_name=calendar_name,
                                          persona_key=(persona_overrides or {}).get(str(lead.id)))
        out["processed"] += 1
        out["calls"].append({"lead_id": str(lead.id), "call_id": str(call.id), "status": call.status, "outcome": call.outcome,
                             "codes": call.blocked_codes})
        if call.status == "BLOCKED":
            out["blocked"] += 1
            cl.last_eligibility_codes = call.blocked_codes
            if any(code in PERMANENT_CODES for code in call.blocked_codes):
                cl.status = "SKIPPED_INELIGIBLE"
                out["skipped"] += 1
        else:
            out["called"] += 1
    await db.flush()
    return out


# ── Review workflow ──────────────────────────────────────────────────────────

async def flag_call(db: AsyncSession, call: SalesCall, reason: str, actor) -> SalesCall:
    if call.review_status in ("UPHELD", "CORRECTED"):
        raise AppError("ALREADY_REVIEWED", "This call has already been reviewed", 409)
    call.review_status = "FLAGGED"
    call.review_reason = reason
    audit(db, actor, "call.flagged", "sales_call", call.id, {"lead_id": str(call.lead_id)})
    return call


async def review_call(db: AsyncSession, call: SalesCall, decision: str, corrected_outcome: str | None, note: str | None,
                      actor) -> SalesCall:
    if call.review_status != "FLAGGED":
        raise AppError("NOT_FLAGGED", "Flag the call before reviewing it", 409)
    if decision == "UPHOLD":
        call.review_status = "UPHELD"
    elif decision == "CORRECT":
        allowed = set(OUTCOME_TO_STATUS) - {"DEMO_CONFIRMED"}   # a confirmed demo needs a real calendar event
        if corrected_outcome not in allowed:
            raise AppError("INVALID_VALUE", "corrected_outcome must be a conversation outcome (not DEMO_CONFIRMED)", 422)
        call.original_outcome = call.original_outcome or call.outcome
        call.outcome = corrected_outcome
        call.review_status = "CORRECTED"
        lead = await get_lead(db, call.lead_id)
        if corrected_outcome in ("OPTED_OUT", "WRONG_NUMBER", "NOT_INTERESTED"):
            reason = {"OPTED_OUT": "OPT_OUT_ON_CALL", "WRONG_NUMBER": "WRONG_NUMBER", "NOT_INTERESTED": "REFUSED_ON_CALL"}[corrected_outcome]
            await mark_do_not_contact(db, lead, reason, actor, call_id=call.id,
                                      keep_status="NOT_INTERESTED" if corrected_outcome == "NOT_INTERESTED" else None)
        elif not lead.do_not_contact:
            # A reviewer cannot un-suppress someone; anything else re-derives the status.
            lead.status = OUTCOME_TO_STATUS[corrected_outcome]
            if corrected_outcome in INTEREST_BY_OUTCOME:
                lead.interest_level = INTEREST_BY_OUTCOME[corrected_outcome]
            await sync_demo_status(db, lead, utc_now())
    else:
        raise AppError("INVALID_VALUE", "decision must be UPHOLD or CORRECT", 422)
    call.review_note_enc = identity.enc((note or "").strip() or None)
    call.reviewed_by_admin_user_id = actor
    call.reviewed_at = utc_now()
    audit(db, actor, "call.reviewed", "sales_call", call.id,
          {"decision": decision, "from": call.original_outcome, "to": call.outcome, "lead_id": str(call.lead_id)})
    return call


# ── Dashboard ────────────────────────────────────────────────────────────────

def _rate(n, d):
    return round(n / d, 4) if d else None


async def dashboard(db: AsyncSession, *, product: str | None, since: datetime | None, now: datetime) -> dict:
    lead_q = select(SalesLead)
    if product:
        lead_q = lead_q.where(SalesLead.products_of_interest.contains([product]))
    leads = (await db.execute(lead_q)).scalars().all()
    lead_ids = {l.id for l in leads}
    st = await compliance.get_settings_row(db)

    call_q = select(SalesCall)
    if since:
        call_q = call_q.where(SalesCall.started_at >= since)
    calls = [c for c in (await db.execute(call_q)).scalars().all() if (not product or c.lead_id in lead_ids)]
    dialled = [c for c in calls if c.status != "BLOCKED"]
    conversations = [c for c in dialled if c.answered_by == "HUMAN" and c.outcome not in ("DISCONNECTED", "UNCLEAR")]
    interested = [c for c in dialled if c.outcome in ("INTERESTED", "DEMO_REQUESTED", "DEMO_CONFIRMED")]
    appt_q = select(SalesAppointment)
    if since:
        appt_q = appt_q.where(SalesAppointment.created_at >= since)
    appts = [a for a in (await db.execute(appt_q)).scalars().all() if (not product or a.lead_id in lead_ids)]
    confirmed = [a for a in appts if a.status in ("CONFIRMED", "COMPLETED")]
    requested = [a for a in appts if a.status != "CANCELLED"]
    total_cost = sum(c.cost_total_cents for c in dialled)

    eligible = 0
    for l in leads:
        if l.do_not_contact or l.status in compliance.BLOCKING_STATUSES:
            continue
        consent, _ = await compliance.valid_voice_consent(db, l.id, now)
        if consent is not None:
            eligible += 1

    by_product: dict[str, dict] = {k: {"leads": 0, "interested": 0, "demos": 0} for k in PRODUCT_KEYS}
    for l in leads:
        for p in l.products_of_interest or []:
            if p in by_product:
                by_product[p]["leads"] += 1
                by_product[p]["interested"] += int(l.status in ("INTERESTED", "DEMO_REQUESTED", "DEMO_CONFIRMED"))
                by_product[p]["demos"] += int(l.status == "DEMO_CONFIRMED")
    by_industry: dict[str, dict] = {}
    for l in leads:
        key = (l.industry or "Unspecified").strip().title()
        row = by_industry.setdefault(key, {"leads": 0, "interested": 0, "demos": 0})
        row["leads"] += 1
        row["interested"] += int(l.status in ("INTERESTED", "DEMO_REQUESTED", "DEMO_CONFIRMED"))
        row["demos"] += int(l.status == "DEMO_CONFIRMED")
    outcomes: dict[str, int] = {}
    for c in calls:
        outcomes[c.outcome or c.status] = outcomes.get(c.outcome or c.status, 0) + 1
    statuses: dict[str, int] = {}
    for l in leads:
        statuses[l.status] = statuses.get(l.status, 0) + 1

    calls_today, month_cost = await compliance.usage_today_and_month(db, now)
    follow = sorted([l for l in leads if l.next_action and not l.do_not_contact],
                    key=lambda l: l.next_action_at or now)[:25]
    return {
        "generated_at": now.isoformat(),
        "filters": {"product": product, "since": since.isoformat() if since else None},
        "cost_basis": "ESTIMATED",
        "totals": {
            "leads": len(leads), "eligible_leads": eligible, "calls_attempted": len(dialled),
            "calls_blocked": len(calls) - len(dialled), "conversations": len(conversations),
            "interested": len(interested), "demos_requested": len(requested), "demos_confirmed": len(confirmed),
            "flagged_for_review": sum(c.review_status == "FLAGGED" for c in calls),
        },
        "rates": {
            "connect_rate": _rate(len(conversations), len(dialled)),
            "interest_rate": _rate(len(interested), len(conversations)),
            "demo_conversion": _rate(len(confirmed), len(conversations)),
        },
        "costs": {
            "total_cents": total_cost,
            "per_call_cents": _rate(total_cost, len(dialled)),
            "per_interested_cents": _rate(total_cost, len(interested)),
            "per_confirmed_demo_cents": _rate(total_cost, len(confirmed)),
        },
        "usage": {"calls_today": calls_today, "daily_call_cap": st.daily_call_cap, "month_cost_cents": month_cost,
                  "monthly_budget_cap_cents": st.monthly_budget_cap_cents, "emergency_stop": st.emergency_stop},
        "by_product": by_product,
        "by_industry": by_industry,
        "outcomes": outcomes,
        "lead_statuses": statuses,
        "follow_up_queue": [{"lead_id": str(l.id), "business_name": l.business_name, "status": l.status,
                             "next_action": l.next_action, "next_action_at": l.next_action_at.isoformat() if l.next_action_at else None}
                            for l in follow],
    }


# ── Retention ────────────────────────────────────────────────────────────────

async def purge_expired(db: AsyncSession, now: datetime, actor=None) -> dict:
    """Transcripts past their retention date are deleted (the call's outcome
    and cost stay). Leads that never gained any consent and have been idle
    past the configured period are erased (their suppression hashes stay)."""
    st = await compliance.get_settings_row(db)
    res = await db.execute(update(SalesCall).where(
        SalesCall.transcript_purge_after.is_not(None), SalesCall.transcript_purge_after <= now,
        SalesCall.transcript_enc.is_not(None),
    ).values(transcript_enc=None, transcript_purged_at=now))
    transcripts = res.rowcount or 0
    # The discovery text taken from those calls (description, current system, problems, questions, timeline phrase) is personal
    # data too: it goes on the same schedule. Structured facts (product, decision-maker flag, timeline bucket, counts) and the
    # lead's fit score stay; a consultant's own manual entries are not call-derived and are not touched.
    red = await db.execute(update(SalesQualification).where(
        SalesQualification.call_id.is_not(None), SalesQualification.redacted_at.is_(None),
        SalesQualification.call_id.in_(select(SalesCall.id).where(
            or_(SalesCall.transcript_purged_at.is_not(None), and_(SalesCall.transcript_purge_after.is_not(None),
                                                                  SalesCall.transcript_purge_after <= now)))),
    ).values(business_type_enc=None, business_description_enc=None, current_system_enc=None, problems_enc=None,
             open_questions_enc=None, timeline_text_enc=None, redacted_at=now))
    qualifications = red.rowcount or 0
    cutoff = now - timedelta(days=st.unconsented_lead_retention_days)
    stale = (await db.execute(select(SalesLead).where(
        SalesLead.updated_at < cutoff,
        ~select(SalesConsentRecord.id).where(SalesConsentRecord.lead_id == SalesLead.id).exists(),
        SalesLead.status.notin_(("CUSTOMER", "DEMO_CONFIRMED", "DEMO_REQUESTED", "REQUESTED_CALLBACK")),
        ~select(SalesAppointment.id).where(SalesAppointment.lead_id == SalesLead.id,
                                           SalesAppointment.status.in_(("PENDING_REQUEST", "CONFIRMED"))).exists(),
    ))).scalars().all()
    for lead in stale:
        await erase_lead(db, lead, actor, keep_suppression=lead.do_not_contact)
    audit(db, actor, "retention.purged", "sales_settings", None,
          {"transcripts": transcripts, "qualifications_redacted": qualifications, "leads": len(stale)})
    return {"transcripts_purged": transcripts, "qualifications_redacted": qualifications, "leads_erased": len(stale)}


# ── Appointment/status consistency helpers ───────────────────────────────────

async def sync_demo_status(db: AsyncSession, lead: SalesLead, now: datetime) -> None:
    """Demo statuses are derived from the lead's appointments, never set freely:
    a confirmed future demo -> DEMO_CONFIRMED; a pending one -> DEMO_REQUESTED;
    none left -> back to INTERESTED (unless the lead is closed)."""
    if lead.do_not_contact or lead.status in ("CUSTOMER", "NOT_INTERESTED"):
        return
    rows = (await db.execute(select(SalesAppointment.status, SalesAppointment.start_at).where(
        SalesAppointment.lead_id == lead.id, SalesAppointment.status.in_(("PENDING_REQUEST", "CONFIRMED"))))).all()
    if any(st == "CONFIRMED" for st, _ in rows):
        lead.status = "DEMO_CONFIRMED"
        nxt = min(start for st, start in rows if st == "CONFIRMED")
        lead.next_action, lead.next_action_at = "Run the demo", nxt
    elif rows:
        lead.status = "DEMO_REQUESTED"
        lead.next_action, lead.next_action_at = "Confirm the requested demo time with the prospect", now
    elif lead.status in DEMO_STATUSES:
        lead.status = "INTERESTED"


async def _void_drafts(db: AsyncSession, appointment_id, why: str) -> None:
    await db.execute(update(SalesPreparedMessage).where(
        SalesPreparedMessage.appointment_id == appointment_id, SalesPreparedMessage.status == "DRAFT"
    ).values(status="VOIDED", block_reason=why))


async def _cancel_calendar_event(appt: SalesAppointment, *, strict: bool = False) -> None:
    if not appt.calendar_event_id:
        return
    provider = cal.stored_calendar(appt.calendar_provider)       # never raises: an opt-out must not be blocked by a legacy MOCK row
    if not provider.connected:
        return
    try:
        await provider.cancel_event(appt.calendar_event_id)
    except cal.CalendarError as e:
        if strict:
            raise AppError("CALENDAR_FAILED", f"The calendar did not cancel the event ({e}); nothing changed", 502) from None


async def prepare_due_reminders(db: AsyncSession, now: datetime) -> int:
    """Prepare (never send) a REMINDER for every confirmed demo whose reminder time has
    come and that has no reminder yet. Run from the admin action; a cron is pilot gate G5f."""
    due = (await db.execute(select(SalesAppointment).where(
        SalesAppointment.status == "CONFIRMED", SalesAppointment.reminder_at <= now, SalesAppointment.start_at > now,
        ~select(SalesPreparedMessage.id).where(SalesPreparedMessage.appointment_id == SalesAppointment.id,
                                               SalesPreparedMessage.purpose == "REMINDER").exists(),
    ))).scalars().all()
    for appt in due:
        lead = await get_lead(db, appt.lead_id)
        await prepare_message(db, lead, appt, "REMINDER", now)
    audit(db, None, "reminders.prepared", "sales_appointment", None, {"count": len(due)})
    return len(due)


# ── NCC opt-out registry import (file upload only: no network, no scraping) ──
# EXPECTED FORMAT - Likely, NOT confirmed (the real registry format must be checked against an actual file before
# the first real import): UTF-8 CSV with a header row and one contact per row. Phone column header, any of:
# phone, cell, cellphone, mobile, number, telephone, tel, msisdn, cell_number, contact_number (+27 / 27 / 0 prefixes,
# spaces and dashes allowed). Optional e-mail column: email, e_mail, email_address. Other columns are ignored and
# nothing from them is stored. Rows that are neither a valid number nor a valid e-mail are counted, never stored.
REGISTRY_ALIASES = {
    "phone": ("phone", "cell", "cellphone", "cell_phone", "mobile", "number", "telephone", "tel", "msisdn", "cell_number",
              "contact_number", "phone_number"),
    "email": ("email", "e_mail", "e-mail", "email_address"),
}
MAX_REGISTRY_ROWS = 100_000
_CHUNK = 1000


def _chunks(items: list, n: int = _CHUNK):
    for i in range(0, len(items), n):
        yield items[i:i + n]


async def import_suppression_registry(db: AsyncSession, content: bytes, actor: uuid.UUID | None, *, dry_run: bool) -> dict:
    """Add every number / e-mail address in an opt-out registry file to the suppression list (keyed hashes only) and
    opt out any existing lead that matches. A dry run reports the same counts and writes nothing (the route rolls back)."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AppError("BAD_ENCODING", "The registry file must be UTF-8 CSV", 422) from None
    reader = csv.DictReader(io.StringIO(text))
    norm = {h: (h or "").strip().lower().replace(" ", "_") for h in (reader.fieldnames or [])}
    cols = {f: next((h for h, n in norm.items() if n in aliases), None) for f, aliases in REGISTRY_ALIASES.items()}
    if not cols["phone"] and not cols["email"]:
        raise AppError("MISSING_COLUMN", "The file needs a phone (cell / number / mobile ...) or e-mail column", 422,
                       details={"seen_columns": list(norm.values())[:30]})
    rows = list(reader)
    if len(rows) > MAX_REGISTRY_ROWS:
        raise AppError("TOO_MANY_ROWS", f"At most {MAX_REGISTRY_ROWS} rows per registry file", 422)
    phones: dict[str, None] = {}
    emails: dict[str, None] = {}
    invalid, blank, in_file_dupes, samples = 0, 0, 0, []
    for i, raw in enumerate(rows, start=2):
        p_raw = ((raw.get(cols["phone"]) if cols["phone"] else None) or "").strip()
        e_raw = ((raw.get(cols["email"]) if cols["email"] else None) or "").strip()
        if not p_raw and not e_raw:
            blank += 1
            continue
        got = False
        if p_raw:
            p = identity.normalize_phone(p_raw)
            if p:
                in_file_dupes += int(p in phones)
                phones[p] = None
                got = True
        if e_raw:
            e = identity.normalize_email(e_raw)
            if e:
                in_file_dupes += int(e in emails)
                emails[e] = None
                got = True
        if not got:
            invalid += 1
            if len(samples) < 20:
                samples.append({"row": i, "problem": "NOT_A_VALID_NUMBER_OR_EMAIL"})   # the value itself is never echoed
    new_phone: list[str] = []
    new_email: list[str] = []
    for kind, values, bucket, col in (("phone", list(phones), new_phone, SalesSuppression.phone_hash),
                                      ("email", list(emails), new_email, SalesSuppression.email_hash)):
        hashes_of = identity.phone_hashes if kind == "phone" else identity.email_hashes
        for chunk in _chunks(values):
            all_h = [h for v in chunk for h in hashes_of(v)]
            found = set((await db.execute(select(col).where(col.in_(all_h)))).scalars().all())
            bucket += [v for v in chunk if not any(h in found for h in hashes_of(v))]
    # existing leads that match anything in the file (any key in rotation) and are not yet opted out
    leads: dict[uuid.UUID, SalesLead] = {}
    for kind, values, col in (("phone", list(phones), SalesLead.phone_hash), ("email", list(emails), SalesLead.email_hash)):
        hashes_of = identity.phone_hashes if kind == "phone" else identity.email_hashes
        for chunk in _chunks(values):
            all_h = [h for v in chunk for h in hashes_of(v)]
            for lead in (await db.execute(select(SalesLead).where(col.in_(all_h), SalesLead.do_not_contact.is_(False)))).scalars().all():
                leads[lead.id] = lead
    added = 0
    if not dry_run:
        key_id = identity.current_key_id()
        for chunk in _chunks(new_phone):
            await db.execute(pg_insert(SalesSuppression).values([
                {"id": uuid.uuid4(), "phone_hash": identity.phone_hash(v), "hmac_key_id": key_id, "reason": "NCC_REGISTRY",
                 "created_by_admin_user_id": actor} for v in chunk]).on_conflict_do_nothing())
        for chunk in _chunks(new_email):
            await db.execute(pg_insert(SalesSuppression).values([
                {"id": uuid.uuid4(), "email_hash": identity.email_hash(v), "hmac_key_id": key_id, "reason": "NCC_REGISTRY",
                 "created_by_admin_user_id": actor} for v in chunk]).on_conflict_do_nothing())
        added = len(new_phone) + len(new_email)
        await db.flush()
        for lead in leads.values():
            await mark_do_not_contact(db, lead, "NCC_REGISTRY", actor)
    summary = {
        "dry_run": dry_run, "rows": len(rows), "blank_rows": blank, "invalid_rows": invalid, "invalid_samples": samples,
        "duplicates_in_file": in_file_dupes, "unique_numbers": len(phones), "unique_emails": len(emails),
        "already_suppressed": (len(phones) - len(new_phone)) + (len(emails) - len(new_email)),
        "to_add": len(new_phone) + len(new_email), "added": added, "leads_opted_out": len(leads) if not dry_run else 0,
        "leads_that_would_be_opted_out": len(leads),
        "format_note": "Expected CSV format is Likely, not confirmed: see docs/SALES_ASSISTANT_COMPLIANCE.md section 8.",
    }
    audit(db, actor, "suppression.registry_imported" if not dry_run else "suppression.registry_previewed", "sales_suppression", None,
          {k: summary[k] for k in ("rows", "invalid_rows", "to_add", "added", "leads_opted_out", "leads_that_would_be_opted_out")})
    return summary


# ── Rep working hours ────────────────────────────────────────────────────────

async def set_rep_hours(db: AsyncSession, rep_id: uuid.UUID, entries: list[dict], actor: uuid.UUID | None) -> dict:
    """Replace a rep's weekly demo hours. Slots sit on a 30-minute grid, so times must be on :00 or :30. An empty list
    removes the custom hours (the default Monday-Friday 09:00-17:00 applies again)."""
    await validate_assignee(db, rep_id)
    seen: set[int] = set()
    clean: list[tuple[int, time, time]] = []
    for e in entries:
        day = e["weekday"]
        if day in seen:
            raise AppError("INVALID_HOURS", f"{cal.DAY_NAMES[day]} appears twice", 422)
        seen.add(day)
        try:
            st, en = time.fromisoformat(e["start"]), time.fromisoformat(e["end"])
        except (ValueError, TypeError):
            raise AppError("INVALID_HOURS", "Use HH:MM for start and end", 422) from None
        if st.minute not in (0, 30) or en.minute not in (0, 30) or st.second or en.second:
            raise AppError("INVALID_HOURS", "Start and end must be on the 30-minute grid (:00 or :30)", 422)
        if st >= en:
            raise AppError("INVALID_HOURS", f"{cal.DAY_NAMES[day]}: start must be before end", 422)
        if st < time(6, 0) or en > time(20, 0):
            raise AppError("INVALID_HOURS", f"{cal.DAY_NAMES[day]}: demo hours must stay within 06:00-20:00", 422)
        clean.append((day, st, en))
    await db.execute(delete(SalesRepWorkingHours).where(SalesRepWorkingHours.admin_user_id == rep_id))
    await db.flush()
    for day, st, en in sorted(clean):
        db.add(SalesRepWorkingHours(admin_user_id=rep_id, weekday=day, start_time=st, end_time=en))
    await db.flush()
    audit(db, actor, "rep_hours.updated", "admin_user", rep_id, {"days": sorted(d for d, _, _ in clean)})
    return await rep_hours_view(db, rep_id)


async def rep_hours_view(db: AsyncSession, rep_id: uuid.UUID) -> dict:
    custom = await cal.rep_hours(db, rep_id)
    eff = custom or cal.DEFAULT_HOURS
    return {"rep": str(rep_id), "custom": custom is not None, "timezone": "Africa/Johannesburg",
            "hours": [{"weekday": d, "day": cal.DAY_NAMES[d], "start": eff[d][0].strftime("%H:%M"), "end": eff[d][1].strftime("%H:%M")}
                      for d in sorted(eff)],
            "spoken": cal.describe_hours(custom)}
