"""
Duplicate-lead handling: find likely duplicates and merge one lead INTO another (audited).

Rules that make a merge safe:
- An opt-out always survives: if either lead opted out, the merged lead is opted out and every
  marketing consent is withdrawn. A merge can never un-suppress anybody.
- Real and synthetic leads never merge (a simulation must not touch a real prospect).
- A lead with a live call is refused; so is merging a lead into itself.
- Nothing is lost: calls, consents, appointments, prepared messages, qualification rows and the
  whole timeline (author and time intact) move to the surviving lead; campaign membership moves
  unless the survivor is already in that campaign. Contact details the survivor lacks are filled
  from the duplicate; where both have one, the survivor's is kept.
- Audited: one `sales.lead.merged` row (ids and counts only) and a MERGED entry on the timeline.
"""
from __future__ import annotations

import uuid

from sqlalchemy import delete, func, select, text, update

from admin_api.app.sales import compliance, crm, identity, service
from admin_api.app.sales.auditlog import audit, timeline
from backend.app.core.errors import AppError
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesCall,
    SalesCampaignLead,
    SalesConsentRecord,
    SalesLead,
    SalesLeadNote,
    SalesPreparedMessage,
    SalesQualification,
)
from shared.utils.time import utc_now

_PIPELINE_RANK = {"NEW": 0, "CONTACT_NOT_PERMITTED": 0, "CONTACT_PERMITTED": 1, "ATTEMPTED": 2, "NO_ANSWER": 2, "VOICEMAIL": 2,
                  "REQUESTED_CALLBACK": 3, "INTERESTED": 4, "DEMO_REQUESTED": 5, "DEMO_CONFIRMED": 6, "CUSTOMER": 7}
_INTEREST_RANK = {"UNKNOWN": 0, "NONE": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}


async def find_duplicates(db, lead: SalesLead) -> list[dict]:
    """Other leads sharing this lead's number, e-mail address or business name (any city)."""
    out: dict[uuid.UUID, str] = {}
    for col, value, label in ((SalesLead.phone_hash, lead.phone_hash, "telephone number"),
                              (SalesLead.email_hash, lead.email_hash, "e-mail address"),
                              (SalesLead.business_name_key, lead.business_name_key, "business name")):
        if not value:
            continue
        rows = (await db.execute(select(SalesLead).where(col == value, SalesLead.id != lead.id).limit(20))).scalars().all()
        for r in rows:
            out.setdefault(r.id, label)
    leads = {r.id: r for r in (await db.execute(select(SalesLead).where(SalesLead.id.in_(list(out))))).scalars().all()} if out else {}
    return [{"id": str(i), "business_name": leads[i].business_name, "city": leads[i].city, "status": leads[i].status,
             "match": label, "is_synthetic": leads[i].is_synthetic} for i, label in out.items() if i in leads]


async def merge_leads(db, primary: SalesLead, duplicate: SalesLead, actor: uuid.UUID | None) -> dict:
    if primary.id == duplicate.id:
        raise AppError("MERGE_SELF", "A lead cannot be merged into itself", 422)
    if primary.is_synthetic != duplicate.is_synthetic:
        raise AppError("MERGE_SYNTHETIC_MISMATCH", "A real lead and a synthetic test lead cannot be merged", 409)
    await db.flush()
    live = (await db.execute(select(SalesCall.id).where(
        SalesCall.lead_id.in_([primary.id, duplicate.id]), SalesCall.status.in_(("DIALING", "IN_PROGRESS"))).limit(1))).scalar_one_or_none()
    if live:
        raise AppError("MERGE_ACTIVE_CALL", "One of these leads has a call in progress", 409)

    d = duplicate
    dup_id, now = d.id, utc_now()
    # Capture everything from the duplicate BEFORE it is deleted (the unique indexes on phone / e-mail hash
    # forbid two leads holding the same value, even briefly).
    carry = {k: getattr(d, k) for k in ("phone_enc", "phone_hash", "phone_last4", "email_enc", "email_hash", "contact_name_enc",
                                        "contact_position", "contact_provenance_enc", "website", "industry", "city", "area",
                                        "assigned_admin_user_id", "next_action", "next_action_at", "callback_at", "notes_enc",
                                        "status", "interest_level", "last_call_at", "last_outcome", "handoff_status",
                                        "handoff_reason", "handoff_at", "handoff_by_admin_user_id")}
    dup_products, dup_attempts = list(d.products_of_interest or []), d.call_attempts
    dup_dnc, dup_dnc_reason = d.do_not_contact, d.do_not_contact_reason
    dup_refused = d.status == "NOT_INTERESTED"

    # A consent is evidence about ONE number (or e-mail address). It only stays valid on the surviving lead if that is the same
    # contact point: when the survivor already has a different number, the duplicate's phone-bound consents are withdrawn
    # (re-verify against the survivor's number), likewise e-mail consents for a different address (review M4).
    pri_phone = identity.dec(primary.phone_enc) if primary.phone_enc else None
    pri_email = identity.dec(primary.email_enc) if primary.email_enc else None
    dup_phone = identity.dec(carry["phone_enc"]) if carry["phone_enc"] else None
    dup_email = identity.dec(carry["email_enc"]) if carry["email_enc"] else None
    keep_phone_consents = pri_phone == dup_phone or (pri_phone is None and dup_phone is not None)
    keep_email_consents = pri_email == dup_email or (pri_email is None and dup_email is not None)
    dup_consents = [(cid, ch) for cid, ch in (await db.execute(
        select(SalesConsentRecord.id, SalesConsentRecord.channel).where(SalesConsentRecord.lead_id == dup_id))).all()]

    moved = {}
    for label, model in (("calls", SalesCall), ("consents", SalesConsentRecord), ("appointments", SalesAppointment),
                         ("messages", SalesPreparedMessage), ("qualifications", SalesQualification)):
        res = await db.execute(update(model).where(model.lead_id == dup_id).values(lead_id=primary.id))
        moved[label] = res.rowcount or 0
    # The timeline is append-only; the database lets only a merge change a note's lead_id, signalled by this setting
    # (local to the transaction, switched off again straight away).
    await db.execute(text("SELECT set_config('app.sales_merge', 'on', true)"))
    res = await db.execute(update(SalesLeadNote).where(SalesLeadNote.lead_id == dup_id).values(lead_id=primary.id))
    moved["timeline"] = res.rowcount or 0
    await db.execute(text("SELECT set_config('app.sales_merge', 'off', true)"))
    # campaign membership: keep one row per (campaign, lead)
    mine = select(SalesCampaignLead.campaign_id).where(SalesCampaignLead.lead_id == primary.id)
    res = await db.execute(delete(SalesCampaignLead).where(SalesCampaignLead.lead_id == dup_id, SalesCampaignLead.campaign_id.in_(mine)))
    moved["campaign_rows_dropped"] = res.rowcount or 0
    res = await db.execute(update(SalesCampaignLead).where(SalesCampaignLead.lead_id == dup_id).values(lead_id=primary.id))
    moved["campaigns"] = res.rowcount or 0

    await db.flush()
    await db.delete(d)
    await db.flush()

    other_phone_dropped = bool(primary.phone_hash and carry["phone_hash"] and primary.phone_hash != carry["phone_hash"])
    other_email_dropped = bool(primary.email_hash and carry["email_hash"] and primary.email_hash != carry["email_hash"])
    if not primary.phone_hash and carry["phone_hash"]:
        primary.phone_enc, primary.phone_hash, primary.phone_last4 = carry["phone_enc"], carry["phone_hash"], carry["phone_last4"]
    if not primary.email_hash and carry["email_hash"]:
        primary.email_enc, primary.email_hash = carry["email_enc"], carry["email_hash"]
    if not primary.contact_name_enc and carry["contact_name_enc"]:
        primary.contact_name_enc, primary.contact_provenance_enc = carry["contact_name_enc"], carry["contact_provenance_enc"]
        primary.contact_position = primary.contact_position or carry["contact_position"]
    for k in ("website", "industry", "city", "area", "assigned_admin_user_id", "callback_at"):
        if getattr(primary, k) is None and carry[k] is not None:
            setattr(primary, k, carry[k])
    if primary.next_action is None and carry["next_action"]:
        primary.next_action, primary.next_action_at = carry["next_action"], carry["next_action_at"]
    service.rehash_lead(primary)    # hashes carried over from the duplicate are re-made under the current key
    primary.products_of_interest = list(dict.fromkeys(list(primary.products_of_interest or []) + dup_products))
    if _INTEREST_RANK.get(carry["interest_level"], 0) > _INTEREST_RANK.get(primary.interest_level, 0):
        primary.interest_level = carry["interest_level"]
    primary.call_attempts += dup_attempts
    if carry["last_call_at"] and (primary.last_call_at is None or carry["last_call_at"] > primary.last_call_at):
        primary.last_call_at, primary.last_outcome = carry["last_call_at"], carry["last_outcome"]
    if primary.notes_enc and carry["notes_enc"]:
        primary.notes_enc = identity.enc(identity.dec(primary.notes_enc) + "\n---\n" + identity.dec(carry["notes_enc"]))
    elif carry["notes_enc"]:
        primary.notes_enc = carry["notes_enc"]
    if primary.handoff_status in ("NONE", "COMPLETED") and carry["handoff_status"] in crm.OPEN_HANDOFF:
        primary.handoff_status, primary.handoff_reason = carry["handoff_status"], carry["handoff_reason"]
        primary.handoff_at, primary.handoff_by_admin_user_id = carry["handoff_at"], carry["handoff_by_admin_user_id"]
    if not primary.do_not_contact and _PIPELINE_RANK.get(carry["status"], -1) > _PIPELINE_RANK.get(primary.status, 99):
        primary.status = carry["status"]
    primary.updated_at = now
    await db.flush()
    await service.sync_demo_status(db, primary, now)

    dnc_applied = False
    if dup_dnc and not primary.do_not_contact:
        await service.mark_do_not_contact(db, primary, dup_dnc_reason or "MANUAL", actor,
                                          keep_status="NOT_INTERESTED" if dup_refused else None)
        dnc_applied = True
    withdrawn = [cid for cid, ch in dup_consents if not (keep_email_consents if ch == "EMAIL" else keep_phone_consents)]
    if withdrawn:
        await db.execute(update(SalesConsentRecord).where(
            SalesConsentRecord.id.in_(withdrawn), SalesConsentRecord.status == "GRANTED"
        ).values(status="WITHDRAWN", withdrawn_at=now,
                 withdrawn_reason="Merged from a lead with a different number or address: record fresh evidence for this contact"))
        await db.flush()
        still, _ = await compliance.valid_voice_consent(db, primary.id, now)
        if still is None and primary.status == "CONTACT_PERMITTED":
            primary.status = "CONTACT_NOT_PERMITTED"
        audit(db, actor, "lead.merge_consents_withdrawn", "sales_lead", primary.id,
              {"duplicate_id": str(dup_id), "count": len(withdrawn), "reason": "CONTACT_POINT_MISMATCH"})
        timeline(db, primary.id, "CONSENT_WITHDRAWN", actor=actor, meta={"reason": "MERGE_CONTACT_POINT_MISMATCH", "count": len(withdrawn)})
    if primary.do_not_contact:
        # The merged-in consents must not outlive an opt-out.
        await db.execute(update(SalesConsentRecord).where(
            SalesConsentRecord.lead_id == primary.id, SalesConsentRecord.status == "GRANTED"
        ).values(status="WITHDRAWN", withdrawn_at=now, withdrawn_reason="Do not contact (merged lead)"))
    await crm.rescore(db, primary, now=now)

    moved["consents_withdrawn"] = len(withdrawn)
    detail = {"duplicate_id": str(dup_id), "moved": moved, "dnc_applied": dnc_applied,
              "other_phone_dropped": other_phone_dropped, "other_email_dropped": other_email_dropped}
    audit(db, actor, "lead.merged", "sales_lead", primary.id, detail)
    timeline(db, primary.id, "MERGED", actor=actor, meta=detail)
    await db.flush()
    return {"lead": primary, "moved": moved, "dnc_applied": dnc_applied}
