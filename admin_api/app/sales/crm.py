"""
CRM operations beyond the core lead lifecycle in service.py: qualification persistence,
fit scoring, and the consultant hand-off queue and packet. (Notes/timeline, merge and the
other CRM additions live here too.)

Same rules as service.py: ids and codes in audit rows (never personal data); personal data
only ever stored Fernet-encrypted; nothing here contacts a person or any provider.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import func, select

from admin_api.app.sales import compliance, identity
from admin_api.app.sales import knowledge_base as kb
from admin_api.app.sales import qualification as qual
from admin_api.app.sales.auditlog import audit, timeline
from backend.app.core.errors import AppError
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    PRODUCT_KEYS,
    TIMELINE_BUCKETS,
    SalesAppointment,
    SalesCall,
    SalesLead,
    SalesLeadNote,
    SalesQualification,
)
from shared.utils.time import utc_now

OPEN_HANDOFF = ("READY", "CLAIMED")


def _iso(dt):
    return dt.isoformat() if dt else None


# ── Qualification persistence ────────────────────────────────────────────────

async def load_qualifications(db, lead_id: uuid.UUID) -> list[SalesQualification]:
    return list((await db.execute(select(SalesQualification).where(SalesQualification.lead_id == lead_id)
                                  .order_by(SalesQualification.created_at))).scalars().all())


async def current_qualification(db, lead_id: uuid.UUID) -> dict:
    return qual.merge_qualification(await load_qualifications(db, lead_id))


async def rescore(db, lead: SalesLead, *, now: datetime | None = None) -> qual.FitResult:
    """Recompute and store the lead's fit score from everything known. Deterministic."""
    await db.flush()   # autoflush is off platform-wide: make pending qualification rows visible
    merged = await current_qualification(db, lead.id)
    result = qual.score_fit(qual.fit_inputs_from(
        merged, interest_level=lead.interest_level, do_not_contact=lead.do_not_contact, lead_status=lead.status,
        industry=lead.industry))
    lead.fit_score, lead.fit_band, lead.fit_reasons = result.score, result.band, result.reasons
    lead.fit_criteria_version, lead.fit_scored_at = result.version, now or utc_now()
    return result


def _decision_maker_from(state) -> bool | None:
    if state.speaking_to_decision_maker:
        return True
    return False if state.gatekeeper_seen else None


async def record_call_qualification(db, lead: SalesLead, call: SalesCall, state, transcript: list[dict] | None,
                                    now: datetime) -> SalesQualification | None:
    """Persist what Mia learned on a call as structured, encrypted fields. Nothing is written for a
    call that produced no discovery data (no answer, voicemail, immediate refusal)."""
    prospect_text = " ".join(t.get("text", "") for t in (transcript or []) if t.get("speaker") == "PROSPECT")
    bucket, phrase = qual.detect_timeline(prospect_text)
    dm = _decision_maker_from(state)
    has_data = any((state.business_description, state.current_software, state.problems, state.open_questions,
                    dm is not None, phrase))
    if not has_data:
        return None
    existing = (await db.execute(select(SalesQualification.id).where(SalesQualification.call_id == call.id))).scalar_one_or_none()
    if existing:
        return None
    product = state.product if state.product in PRODUCT_KEYS else None
    btype = lead.industry or (kb.PRODUCTS[product].name if product and state.business_description else None)
    row = SalesQualification(
        lead_id=lead.id, call_id=call.id, source="CALL", product=product,
        business_type_enc=identity.enc(btype), business_description_enc=identity.enc(state.business_description),
        current_system_enc=identity.enc(state.current_software), problems_enc=qual.enc_list(state.problems),
        open_questions_enc=qual.enc_list(state.open_questions), timeline_text_enc=identity.enc(phrase),
        decision_maker=dm, timeline_bucket=bucket, created_at=now, problems_count=len(dict.fromkeys(p.strip() for p in (state.problems or []) if p and p.strip())),
        current_system_flag=qual.system_flag(state.current_software), business_type_known=bool(btype or state.business_description),
    )
    db.add(row)
    await db.flush()
    return row


def entry_view(r: SalesQualification) -> dict:
    """One stored qualification row, decrypted (the caller audits the read)."""
    dec = lambda v: identity.dec(v) if v else None   # noqa: E731
    return {"id": str(r.id), "source": r.source, "call_id": str(r.call_id) if r.call_id else None, "product": r.product,
            "business_type": dec(r.business_type_enc), "business_description": dec(r.business_description_enc),
            "current_system": dec(r.current_system_enc), "problems": qual.dec_list(r.problems_enc),
            "open_questions": qual.dec_list(r.open_questions_enc), "decision_maker": r.decision_maker,
            "timeline_bucket": r.timeline_bucket, "timeline_text": dec(r.timeline_text_enc),
            "cleared": list(r.cleared or []), "redacted_at": _iso(r.redacted_at), "created_at": _iso(r.created_at),
            "created_by_admin_user_id": str(r.created_by_admin_user_id) if r.created_by_admin_user_id else None}


QUAL_TEXT_FIELDS = {"business_type": "business_type_enc", "business_description": "business_description_enc",
                    "current_system": "current_system_enc", "timeline_text": "timeline_text_enc"}


async def record_manual_qualification(db, lead: SalesLead, data: dict, actor: uuid.UUID | None) -> SalesQualification:
    unknown = set(data) - set(QUAL_TEXT_FIELDS) - {"problems", "open_questions", "decision_maker", "timeline_bucket", "product"}
    if unknown:
        raise AppError("UNKNOWN_FIELDS", f"Cannot set: {', '.join(sorted(unknown))}", 422)
    if data.get("timeline_bucket") is not None and data["timeline_bucket"] not in TIMELINE_BUCKETS:
        raise AppError("INVALID_VALUE", f"timeline_bucket must be one of {', '.join(TIMELINE_BUCKETS)}", 422)
    if data.get("product") is not None and data["product"] not in PRODUCT_KEYS:
        raise AppError("INVALID_VALUE", f"product must be one of {', '.join(PRODUCT_KEYS)}", 422)
    # Tri-state: a field sent as null (or "" / [] / "UNKNOWN" for the timeline) is an explicit CLEAR, e.g. decision_maker back to
    # "not established". Fields that are not sent are untouched.
    cleared = [k for k, v in data.items() if v is None or v == "" or v == [] or (k == "timeline_bucket" and v == "UNKNOWN")]
    if not cleared and not any(v not in (None, "", []) for v in data.values()):
        raise AppError("NOTHING_TO_RECORD", "Give at least one qualification field", 422)
    row = SalesQualification(
        lead_id=lead.id, call_id=None, source="MANUAL", product=data.get("product"),
        problems_enc=qual.enc_list(data.get("problems")), open_questions_enc=qual.enc_list(data.get("open_questions")),
        decision_maker=data.get("decision_maker"), timeline_bucket=data.get("timeline_bucket") or "UNKNOWN",
        cleared=sorted(cleared), created_by_admin_user_id=actor, created_at=utc_now(),
        problems_count=len(dict.fromkeys((x or "").strip() for x in (data.get("problems") or []) if (x or "").strip())),
        current_system_flag=qual.system_flag(data.get("current_system")),
        business_type_known=bool((data.get("business_type") or "").strip() or (data.get("business_description") or "").strip()),
        **{col: identity.enc((data.get(k) or "").strip() or None) for k, col in QUAL_TEXT_FIELDS.items()},
    )
    db.add(row)
    await db.flush()
    await rescore(db, lead)
    fields = sorted(k for k, v in data.items() if v not in (None, "", []))
    audit(db, actor, "qualification.recorded", "sales_lead", lead.id, {"source": "MANUAL", "fields": fields, "cleared": sorted(cleared)})
    timeline(db, lead.id, "QUALIFICATION_RECORDED", actor=actor, meta={"fields": fields})
    return row


# ── Consultant hand-off ──────────────────────────────────────────────────────

HANDOFF_ACTIONS = {
    "ready": ({"NONE", "COMPLETED"}, "READY"),
    "claim": ({"READY"}, "CLAIMED"),
    "release": ({"CLAIMED"}, "READY"),
    "complete": ({"READY", "CLAIMED"}, "COMPLETED"),
}


def auto_handoff_reason(*, outcome: str | None, human_requested: bool, lead: SalesLead, merged: dict) -> str | None:
    """Why a finished call should land in the consultant queue (None = it should not)."""
    if lead.do_not_contact or lead.status in qual.DISQUALIFIED_STATUSES:
        return None
    if outcome == "HANDOVER_REQUESTED" or human_requested:
        return "HUMAN_REQUESTED"
    if outcome == "DEMO_CONFIRMED":
        return "DEMO_BOOKED"
    if outcome == "DEMO_REQUESTED":
        return "DEMO_REQUESTED"
    if lead.fit_band == "HOT" and lead.interest_level in ("MEDIUM", "HIGH"):
        return "HOT_FIT"
    if merged["open_questions"] and lead.interest_level in ("MEDIUM", "HIGH"):
        return "OPEN_QUESTIONS"
    return None


async def apply_auto_handoff(db, lead: SalesLead, *, outcome: str | None, human_requested: bool, now: datetime) -> str | None:
    merged = await current_qualification(db, lead.id)
    reason = auto_handoff_reason(outcome=outcome, human_requested=human_requested, lead=lead, merged=merged)
    if reason and lead.handoff_status in ("NONE", "COMPLETED"):
        lead.handoff_status, lead.handoff_reason, lead.handoff_at, lead.handoff_by_admin_user_id = "READY", reason, now, None
        audit(db, None, "handoff.ready", "sales_lead", lead.id, {"reason": reason, "auto": True})
        timeline(db, lead.id, "HANDOFF_READY", meta={"reason": reason, "auto": True})
        return reason
    return None


def on_do_not_contact(lead: SalesLead) -> None:
    """An opted-out person is never queued for a consultant: fit is disqualified and the hand-off is closed."""
    lead.fit_score, lead.fit_band = 0, "DISQUALIFIED"
    lead.fit_reasons = [{"criterion": "disqualified", "points": 0, "max": 0, "detail": "Opted out"}]
    lead.fit_criteria_version, lead.fit_scored_at = qual.FIT_CRITERIA_VERSION, utc_now()
    if lead.handoff_status in OPEN_HANDOFF:
        lead.handoff_status, lead.handoff_reason = "NONE", "DO_NOT_CONTACT"


async def handoff_action(db, lead: SalesLead, action: str, actor: uuid.UUID | None) -> SalesLead:
    if action not in HANDOFF_ACTIONS:
        raise AppError("INVALID_ACTION", f"action must be one of {', '.join(HANDOFF_ACTIONS)}", 422)
    allowed, target = HANDOFF_ACTIONS[action]
    if lead.handoff_status not in allowed:
        raise AppError("INVALID_HANDOFF_TRANSITION", f"Cannot {action} a lead whose hand-off is {lead.handoff_status}", 409)
    if target in ("READY", "CLAIMED") and (lead.do_not_contact or lead.status in qual.DISQUALIFIED_STATUSES):
        raise AppError("DO_NOT_CONTACT", "This lead opted out, refused or is a customer: it cannot go to a consultant", 409)
    if action == "claim" and actor is None:
        raise AppError("ACTOR_REQUIRED", "Claiming needs a signed-in consultant", 422)
    now = utc_now()
    lead.handoff_status = target
    if action == "ready":
        lead.handoff_reason, lead.handoff_at, lead.handoff_by_admin_user_id = "MANUAL", now, None
    elif action == "claim":
        lead.handoff_by_admin_user_id = actor
        if lead.assigned_admin_user_id is None:
            lead.assigned_admin_user_id = actor
    elif action == "release":
        lead.handoff_by_admin_user_id = None
    lead.updated_at = now
    audit(db, actor, f"handoff.{action}", "sales_lead", lead.id, {"status": target})
    timeline(db, lead.id, f"HANDOFF_{action.upper()}", actor=actor, meta={"status": target})
    return lead


async def latest_call(db, lead_id: uuid.UUID) -> SalesCall | None:
    return (await db.execute(select(SalesCall).where(SalesCall.lead_id == lead_id, SalesCall.status != "BLOCKED")
                             .order_by(SalesCall.started_at.desc()).limit(1))).scalar_one_or_none()


def fit_view(lead: SalesLead) -> dict:
    return {"score": lead.fit_score, "band": lead.fit_band, "reasons": lead.fit_reasons or [],
            "criteria_version": lead.fit_criteria_version, "scored_at": _iso(lead.fit_scored_at)}


def handoff_view_of(lead: SalesLead) -> dict:
    return {"status": lead.handoff_status, "reason": lead.handoff_reason, "at": _iso(lead.handoff_at),
            "claimed_by_admin_user_id": str(lead.handoff_by_admin_user_id) if lead.handoff_by_admin_user_id else None}


async def handoff_queue_rows(db, *, statuses: tuple[str, ...], assignee, band: str | None, product: str | None,
                             limit: int, offset: int, me: uuid.UUID | None) -> tuple[list[SalesLead], int]:
    stmt = select(SalesLead).where(SalesLead.handoff_status.in_(statuses), SalesLead.do_not_contact.is_(False))
    if assignee == "unassigned":
        stmt = stmt.where(SalesLead.assigned_admin_user_id.is_(None))
    elif assignee == "me":
        stmt = stmt.where(SalesLead.assigned_admin_user_id == me)
    elif assignee:
        stmt = stmt.where(SalesLead.assigned_admin_user_id == assignee)
    if band:
        stmt = stmt.where(SalesLead.fit_band == band)
    if product:
        stmt = stmt.where(SalesLead.products_of_interest.contains([product]))
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.order_by(SalesLead.fit_score.desc().nulls_last(), SalesLead.handoff_at)
                             .limit(limit).offset(offset))).scalars().all()
    return list(rows), total


def qualification_view(merged: dict) -> dict:
    return {k: merged[k] for k in ("product", "business_type", "business_description", "current_system", "problems",
                                   "open_questions", "decision_maker", "timeline_bucket", "timeline_text")}


async def handoff_summary(db, lead: SalesLead) -> dict:
    """What the queue shows per lead: hand-off, fit, qualification and the last call's summary.
    Contains decrypted discovery text: the caller records the read in the audit trail."""
    merged = await current_qualification(db, lead.id)
    call = await latest_call(db, lead.id)
    return {"handoff": handoff_view_of(lead), "fit": fit_view(lead), "qualification": qualification_view(merged),
            "latest_call": ({"id": str(call.id), "outcome": call.outcome, "started_at": _iso(call.started_at),
                             "summary": call.summary, "review_status": call.review_status} if call else None)}


async def handoff_packet(db, lead: SalesLead, *, now: datetime) -> dict:
    """Everything a consultant needs to pick the lead up cold. Decrypted: the caller audits the read."""
    st = await compliance.get_settings_row(db)
    el = await compliance.check_eligibility(db, lead, now=now, settings=st)
    consent, _ = await compliance.valid_voice_consent(db, lead.id, now)
    calls = (await db.execute(select(SalesCall).where(SalesCall.lead_id == lead.id, SalesCall.status != "BLOCKED")
                              .order_by(SalesCall.started_at.desc()).limit(5))).scalars().all()
    appts = (await db.execute(select(SalesAppointment).where(
        SalesAppointment.lead_id == lead.id, SalesAppointment.status.in_(("PENDING_REQUEST", "CONFIRMED")))
        .order_by(SalesAppointment.start_at))).scalars().all()
    merged = await current_qualification(db, lead.id)
    return {
        "lead_id": str(lead.id),
        "business": {"name": lead.business_name, "industry": lead.industry, "city": lead.city, "area": lead.area,
                     "website": lead.website},
        "contact": {"name": identity.dec(lead.contact_name_enc), "position": lead.contact_position,
                    "phone": identity.dec(lead.phone_enc), "email": identity.dec(lead.email_enc)},
        "status": lead.status, "interest_level": lead.interest_level, "products_of_interest": lead.products_of_interest or [],
        "assigned_admin_user_id": str(lead.assigned_admin_user_id) if lead.assigned_admin_user_id else None,
        "handoff": handoff_view_of(lead), "fit": fit_view(lead), "qualification": qualification_view(merged),
        "next_action": lead.next_action, "next_action_at": _iso(lead.next_action_at), "callback_at": _iso(lead.callback_at),
        "preferred_meeting_time": lead.preferred_meeting_time,
        "calls": [{"id": str(c.id), "outcome": c.outcome, "started_at": _iso(c.started_at), "summary": c.summary,
                   "review_status": c.review_status, "guard_violations": c.guard_violations,
                   "kb_version": (c.usage_json or {}).get("kb_version")} for c in calls],
        "appointments": [{"id": str(a.id), "start_at": _iso(a.start_at), "status": a.status, "demo_type": a.demo_type,
                          "confirmed": a.status == "CONFIRMED" and bool(a.calendar_event_id)} for a in appts],
        "contact_permission": {"voice_consent_valid": consent is not None,
                               "consent_expires_at": _iso(consent.expires_at) if consent else None,
                               "eligible_to_call_now": el.eligible, "blocking_codes": el.codes},
        "kb_version": kb.KB_VERSION,
        "kb_stale": kb.freshness(now)["stale"],
        "generated_at": now.isoformat(),
    }


# ── Notes + activity timeline ────────────────────────────────────────────────

MAX_NOTE_CHARS = 5000


def add_note(db, lead: SalesLead, body: str, actor: uuid.UUID | None) -> None:
    """Append a note. Notes are never edited or deleted (the database refuses both); the text is encrypted."""
    text_ = (body or "").strip()
    if not text_:
        raise AppError("NOTE_EMPTY", "A note cannot be empty", 422)
    if len(text_) > MAX_NOTE_CHARS:
        raise AppError("NOTE_TOO_LONG", f"A note can be at most {MAX_NOTE_CHARS} characters", 422)
    timeline(db, lead.id, "NOTE", actor=actor, body_enc=identity.enc(text_), kind="NOTE")
    audit(db, actor, "note.added", "sales_lead", lead.id, {})


def note_view(n: SalesLeadNote) -> dict:
    """A timeline entry; the body of a NOTE is decrypted (the caller audits the read)."""
    return {"id": str(n.id), "lead_id": str(n.lead_id), "kind": n.kind, "event_type": n.event_type,
            "body": identity.dec(n.body_enc) if n.body_enc else None, "meta": n.meta or {},
            "author_admin_user_id": str(n.author_admin_user_id) if n.author_admin_user_id else None,
            "created_at": _iso(n.created_at)}


async def timeline_rows(db, lead_id: uuid.UUID, *, kind: str | None, limit: int, offset: int) -> tuple[list[SalesLeadNote], int]:
    stmt = select(SalesLeadNote).where(SalesLeadNote.lead_id == lead_id)
    if kind:
        if kind not in ("NOTE", "ACTIVITY"):
            raise AppError("INVALID_VALUE", "kind must be NOTE or ACTIVITY", 422)
        stmt = stmt.where(SalesLeadNote.kind == kind)
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.order_by(SalesLeadNote.created_at.desc(), SalesLeadNote.id).limit(limit).offset(offset))).scalars().all()
    return list(rows), total


# ── Queue (a rep's work list) ────────────────────────────────────────────────

QUEUE_EXCLUDED_STATUSES = ("CUSTOMER", "NOT_INTERESTED", "DO_NOT_CONTACT")


async def queue_rows(db, *, assignee, me: uuid.UUID | None, limit: int, offset: int) -> tuple[list[SalesLead], int]:
    """Leads with something to do, soonest first: a next action, or an open consultant hand-off. Never an opted-out lead."""
    stmt = select(SalesLead).where(
        SalesLead.do_not_contact.is_(False), SalesLead.status.notin_(QUEUE_EXCLUDED_STATUSES),
        (SalesLead.next_action.is_not(None)) | (SalesLead.handoff_status.in_(OPEN_HANDOFF)))
    target = me if assignee in (None, "me") else assignee
    stmt = stmt.where(SalesLead.assigned_admin_user_id.is_(None) if target == "unassigned" else SalesLead.assigned_admin_user_id == target)
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.order_by(SalesLead.next_action_at.asc().nulls_last(), SalesLead.created_at)
                             .limit(limit).offset(offset))).scalars().all()
    return list(rows), total


# ── Per-lead audit view ──────────────────────────────────────────────────────

async def lead_audit(db, lead_id: uuid.UUID, limit: int) -> list[AuditEvent]:
    """Audit events about this lead: it is the target, or the event's detail names it (calls, consents,
    appointments). Ids and codes only: the audit trail never holds the lead's personal data."""
    return list((await db.execute(
        select(AuditEvent).where(
            AuditEvent.action.like("sales.%"),
            (AuditEvent.target_id == lead_id) | (AuditEvent.diff_json["lead_id"].astext == str(lead_id)))
        .order_by(AuditEvent.created_at.desc()).limit(limit))).scalars().all())
