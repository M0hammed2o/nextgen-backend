"""
/admin/sales-assistant - NextGen's internal AI sales assistant (Mia).

SUPER_ADMIN only (platform plane, no tenant data). 404 for everything when
SALES_ASSISTANT_ENABLED is off; 503 if the module is not safely configured
(SALES_LOOKUP_HMAC_KEY outside development/test). SIMULATION ONLY: there is no
route, flag or parameter that dials a real number or sends a message.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.core.deps import require_super_admin
from admin_api.app.sales import calendar as cal
from admin_api.app.sales import compliance, costs, crm, identity, merge, service
from admin_api.app.sales import qualification as qual
from admin_api.app.sales.auditlog import audit_read
from admin_api.app.sales import knowledge_base as kb
from admin_api.app.sales.simulation import personas_as_list
from admin_api.app.schemas.sales_assistant import (
    SeedBody,
    WorkingHoursBody,
    AppointmentAction,
    AppointmentCreate,
    CalendarBlockCreate,
    CampaignCreate,
    CampaignLeadsBody,
    CampaignRunBody,
    ConsentCreate,
    DoNotContactBody,
    EmergencyStopBody,
    FlagBody,
    LeadCreate,
    LeadUpdate,
    HandoffBody,
    MergeBody,
    NoteCreate,
    QualificationUpdate,
    ReasonBody,
    ReviewBody,
    SettingsUpdate,
    SimulateCallBody,
    SuppressionCreate,
)
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError, NotFoundError
from backend.app.core.rbac import AuthUser
from backend.app.db.session import get_db
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesCalendarBlock,
    SalesCall,
    SalesCampaign,
    SalesCampaignLead,
    SalesConsentRecord,
    SalesLead,
    SalesPreparedMessage,
    SalesSuppression,
)
from shared.utils.time import utc_now


async def sales_admin(user: AuthUser = Depends(require_super_admin)) -> AuthUser:
    if not get_settings().SALES_ASSISTANT_ENABLED:
        raise AppError("NOT_FOUND", "Not found", 404)
    try:
        identity.assert_configured()
    except identity.SalesConfigError as e:
        raise AppError("SALES_NOT_CONFIGURED", str(e), 503) from None
    return user


router = APIRouter(prefix="/admin/sales-assistant", tags=["admin-sales-assistant"], dependencies=[Depends(sales_admin)])


def _iso(dt):
    return dt.isoformat() if dt else None


# ── Serialisers ──────────────────────────────────────────────────────────────

def lead_out(l: SalesLead, *, full: bool = False) -> dict:
    d = {
        "id": str(l.id), "business_name": l.business_name, "industry": l.industry, "city": l.city, "area": l.area,
        "website": l.website, "phone_masked": identity.mask_phone(l.phone_last4), "has_email": bool(l.email_hash),
        "contact_position": l.contact_position, "products_of_interest": l.products_of_interest or [],
        "source": l.source, "status": l.status, "interest_level": l.interest_level, "demo_requested": l.demo_requested,
        "preferred_meeting_time": l.preferred_meeting_time,
        "assigned_admin_user_id": str(l.assigned_admin_user_id) if l.assigned_admin_user_id else None,
        "next_action": l.next_action, "next_action_at": _iso(l.next_action_at), "follow_up_status": l.follow_up_status,
        "do_not_contact": l.do_not_contact, "do_not_contact_reason": l.do_not_contact_reason,
        "call_attempts": l.call_attempts, "last_call_at": _iso(l.last_call_at), "last_outcome": l.last_outcome,
        "callback_at": _iso(l.callback_at), "is_synthetic": l.is_synthetic,
        "fit_score": l.fit_score, "fit_band": l.fit_band, "handoff_status": l.handoff_status,
        "handoff_reason": l.handoff_reason,
        "created_at": _iso(l.created_at), "updated_at": _iso(l.updated_at),
    }
    if full:
        d.update(phone=identity.dec(l.phone_enc), email=identity.dec(l.email_enc), contact_name=identity.dec(l.contact_name_enc),
                 contact_provenance=identity.dec(l.contact_provenance_enc), notes=identity.dec(l.notes_enc),
                 source_detail=identity.dec(l.source_detail_enc))
    return d


def consent_out(c: SalesConsentRecord) -> dict:
    return {"id": str(c.id), "lead_id": str(c.lead_id), "channel": c.channel, "basis": c.basis, "status": c.status,
            "evidence_type": c.evidence_type, "evidence_reference": identity.dec(c.evidence_reference_enc),
            "evidence_note": identity.dec(c.evidence_note_enc),
            "obtained_at": _iso(c.obtained_at), "expires_at": _iso(c.expires_at), "verified_at": _iso(c.verified_at),
            "verified_by_admin_user_id": str(c.verified_by_admin_user_id) if c.verified_by_admin_user_id else None,
            "recorded_by_admin_user_id": str(c.recorded_by_admin_user_id) if c.recorded_by_admin_user_id else None,
            "withdrawn_at": _iso(c.withdrawn_at), "withdrawn_reason": c.withdrawn_reason, "created_at": _iso(c.created_at)}


def call_out(c: SalesCall, *, transcript: bool = False, notes: bool = False, business_name: str | None = None) -> dict:
    """Lists omit decrypted free text (has_review_note); `transcript` / `notes` add it and the caller audits the read."""
    d = {"id": str(c.id), "lead_id": str(c.lead_id), "business_name": business_name,
         "campaign_id": str(c.campaign_id) if c.campaign_id else None,
         "mode": c.mode, "provider": c.provider, "status": c.status, "outcome": c.outcome, "answered_by": c.answered_by,
         "detected_product": c.detected_product, "blocked_codes": c.blocked_codes, "started_at": _iso(c.started_at),
         "ended_at": _iso(c.ended_at), "duration_seconds": c.duration_seconds, "billable_seconds": c.billable_seconds,
         "cost": {"total_cents": c.cost_total_cents, "basis": c.cost_basis, "profile": c.cost_profile,
                  "telephony_micro_rand": c.cost_telephony_micro, "stt_micro_rand": c.cost_stt_micro,
                  "llm_micro_rand": c.cost_llm_micro, "tts_micro_rand": c.cost_tts_micro},
         "ai_disclosed": c.ai_disclosed, "recording_disclosed": c.recording_disclosed, "summary": c.summary,
         "guard_violations": c.guard_violations, "review_status": c.review_status, "review_reason": c.review_reason,
         "original_outcome": c.original_outcome, "reviewed_at": _iso(c.reviewed_at),
         "transcript_purged_at": _iso(c.transcript_purged_at), "transcript_purge_after": _iso(c.transcript_purge_after)}
    if transcript or notes:
        d["review_note"] = identity.dec(c.review_note_enc)
    else:
        d["has_review_note"] = bool(c.review_note_enc)
    if transcript:
        d["transcript"] = json.loads(identity.dec(c.transcript_enc)) if c.transcript_enc else None
        d["usage"] = c.usage_json
    return d


def appt_out(a: SalesAppointment, business_name: str | None = None, *, notes: bool = False) -> dict:
    connected = cal.provider_connected(a.calendar_provider)
    confirmed = a.status in ("CONFIRMED", "COMPLETED") and bool(a.calendar_event_id)
    if confirmed:
        note = "Confirmed: an event exists on the connected calendar."
    elif a.status == "PENDING_REQUEST":
        note = ("Not confirmed: this is a request. " + ("The calendar did not accept the event; a person must confirm it."
                if connected else "No calendar is connected, so a person must confirm it."))
    else:
        note = None
    base = _appt_base(a, business_name)
    if notes:
        base["notes"] = identity.dec(a.notes_enc)       # decrypted: the caller audits the read
    else:
        base["has_notes"] = bool(a.notes_enc)
    return {"confirmed": confirmed, "calendar_connected": connected, "confirmation_note": note, **base}


def _appt_base(a: SalesAppointment, business_name: str | None = None) -> dict:
    return {"id": str(a.id), "lead_id": str(a.lead_id), "business_name": business_name,
            "call_id": str(a.call_id) if a.call_id else None,
            "demo_type": a.demo_type, "start_at": _iso(a.start_at), "end_at": _iso(a.end_at), "timezone": a.timezone,
            "meeting_format": a.meeting_format, "contact_method": a.contact_method,
            "assigned_admin_user_id": str(a.assigned_admin_user_id) if a.assigned_admin_user_id else None,
            "status": a.status, "calendar_provider": a.calendar_provider, "calendar_event_id": a.calendar_event_id,
            "status_reason": a.status_reason, "rescheduled_from_id": str(a.rescheduled_from_id) if a.rescheduled_from_id else None,
            "reminder_at": _iso(a.reminder_at), "created_at": _iso(a.created_at)}


def campaign_out(c: SalesCampaign, counts: dict | None = None) -> dict:
    return {"id": str(c.id), "name": c.name, "product_focus": c.product_focus, "mode": c.mode, "status": c.status,
            "max_attempts_per_lead": c.max_attempts_per_lead, "min_hours_between_attempts": c.min_hours_between_attempts,
            "daily_call_cap": c.daily_call_cap, "budget_cap_cents": c.budget_cap_cents, "spent_cents": c.spent_cents,
            "paused_reason": c.paused_reason, "created_at": _iso(c.created_at), "lead_counts": counts or {},
            "channel": c.channel, "sector": c.sector, "subject": c.subject, "intro": c.intro, "audience": c.audience,
            "max_follow_ups": c.max_follow_ups, "follow_up_days": c.follow_up_days, "daily_send_cap": c.daily_send_cap,
            "live_authorised_at": _iso(getattr(c, "live_authorised_at", None)),
            "live_authorised_by": str(c.live_authorised_by_admin_user_id) if getattr(c, "live_authorised_by_admin_user_id", None) else None}


def settings_out(st) -> dict:
    return {"emergency_stop": st.emergency_stop, "emergency_stop_at": _iso(st.emergency_stop_at),
            "emergency_stop_reason": st.emergency_stop_reason,
            "calling_window": compliance.effective_window(st), "legal_window": compliance.LEGAL_WINDOW,
            "public_holidays": st.public_holidays or [], "daily_call_cap": st.daily_call_cap,
            "monthly_budget_cap_cents": st.monthly_budget_cap_cents, "max_call_seconds": st.max_call_seconds,
            "transcript_retention_days": st.transcript_retention_days,
            "unconsented_lead_retention_days": st.unconsented_lead_retention_days,
            "recording_enabled": st.recording_enabled, "leave_voicemail": st.leave_voicemail,
            "follow_up_rules": compliance.follow_up_rules(st), "cost_profile": st.cost_profile,
            "consent_max_days": compliance.MAX_CONSENT_DAYS,
            "mode": "SIMULATION", "live_calling_available": False,
            "calendars": {"MOCK": cal.mock_calendar_allowed(), "GOOGLE": False, "MICROSOFT": False},
            "calendar_default": cal.default_calendar_name(),
            "messaging_send_available": False}


async def _names(db: AsyncSession, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = (await db.execute(select(SalesLead.id, SalesLead.business_name).where(SalesLead.id.in_(ids)))).all()
    return {i: n for i, n in rows}


# ── Reference data ───────────────────────────────────────────────────────────

@router.get("/knowledge-base")
async def get_knowledge_base():
    return kb.as_dict(utc_now())


@router.get("/personas")
async def get_personas():
    return {"personas": personas_as_list()}


@router.get("/cost-profiles")
async def get_cost_profiles():
    return {"usd_to_zar": costs.USD_TO_ZAR, "profiles": costs.profiles_as_dict(), "basis": "ESTIMATED (vendor list prices)"}


# ── Settings / emergency stop ────────────────────────────────────────────────

@router.get("/settings")
async def get_sales_settings(db: AsyncSession = Depends(get_db)):
    st = await compliance.get_settings_row(db)   # a read: never writes (BUG-0252)
    return settings_out(st)


@router.patch("/settings")
async def patch_sales_settings(body: SettingsUpdate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    st = await service.update_settings(db, body.model_dump(exclude_unset=True), user.user_id)
    await db.commit()
    return settings_out(st)


@router.post("/emergency-stop")
async def emergency_stop(body: EmergencyStopBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    if body.active and not (body.reason or "").strip():
        raise AppError("REASON_REQUIRED", "Give a reason for the emergency stop", 422)
    st = await service.set_emergency_stop(db, body.active, body.reason, user.user_id)
    await db.commit()
    return settings_out(st)


# ── Dashboard ────────────────────────────────────────────────────────────────

@router.get("/dashboard")
async def get_dashboard(product: str | None = Query(None), days: int | None = Query(None, ge=1, le=366),
                        db: AsyncSession = Depends(get_db)):
    if product and product not in kb.PRODUCTS:
        raise AppError("INVALID_VALUE", "Unknown product", 422)
    now = utc_now()
    return await service.dashboard(db, product=product, since=now - timedelta(days=days) if days else None, now=now)


# ── Leads ────────────────────────────────────────────────────────────────────

@router.get("/leads")
async def list_leads(status: str | None = None, product: str | None = None, q: str | None = None,
                     synthetic: bool | None = None, do_not_contact: bool | None = None,
                     assignee: str | None = Query(None, description="admin user id, 'me' or 'unassigned'"),
                     phone: str | None = Query(None, description="exact number, any format (keyed-hash look-up)"),
                     email: str | None = Query(None, description="exact e-mail address (keyed-hash look-up)"),
                     user: AuthUser = Depends(sales_admin),
                     limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                     db: AsyncSession = Depends(get_db)):
    stmt = select(SalesLead)
    if status:
        stmt = stmt.where(SalesLead.status == status)
    if product:
        stmt = stmt.where(SalesLead.products_of_interest.contains([product]))
    if synthetic is not None:
        stmt = stmt.where(SalesLead.is_synthetic.is_(synthetic))
    who = _assignee_filter(assignee)
    if who == "unassigned":
        stmt = stmt.where(SalesLead.assigned_admin_user_id.is_(None))
    elif who == "me":
        stmt = stmt.where(SalesLead.assigned_admin_user_id == user.user_id)
    elif who:
        stmt = stmt.where(SalesLead.assigned_admin_user_id == who)
    if phone:
        e164 = identity.normalize_phone(phone)
        if not e164:
            raise AppError("INVALID_PHONE", "Telephone number is not a valid South African or international number", 422)
        stmt = stmt.where(SalesLead.phone_hash.in_(identity.phone_hashes(e164)))
    if email:
        em = identity.normalize_email(email)
        if not em:
            raise AppError("INVALID_EMAIL", "E-mail address is not valid", 422)
        stmt = stmt.where(SalesLead.email_hash.in_(identity.email_hashes(em)))
    if do_not_contact is not None:
        stmt = stmt.where(SalesLead.do_not_contact.is_(do_not_contact))
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(func.lower(SalesLead.business_name).like(like), func.lower(func.coalesce(SalesLead.city, "")).like(like)))
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.order_by(SalesLead.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    return {"data": [lead_out(l) for l in rows], "total": total, "limit": limit, "offset": offset}


@router.post("/leads", status_code=201)
async def create_lead(body: LeadCreate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.create_lead(db, body.model_dump(), user.user_id)
    audit_read(db, user.user_id, "lead_details", "sales_lead", lead.id)
    await db.commit()
    return lead_out(lead, full=True)


@router.post("/leads/import")
async def import_leads(file: UploadFile = File(...), dry_run: bool = Form(True), synthetic: bool | None = Form(None),
                       user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    if synthetic:
        raise AppError("SYNTHETIC_NOT_SETTABLE", "Imported leads are always real; synthetic test leads come only from the simulation seeding tool", 422)
    content = await file.read()
    if len(content) > 2_000_000:
        raise AppError("FILE_TOO_LARGE", "CSV must be under 2 MB", 413)
    result = await service.import_csv(db, content, user.user_id, dry_run=dry_run)
    if dry_run:
        await db.rollback()
    else:
        await db.commit()
    return result


@router.get("/leads/{lead_id}")
async def get_lead(lead_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id)
    st = await compliance.get_settings_row(db)
    el = await compliance.check_eligibility(db, lead, now=utc_now(), settings=st)
    consents = (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.lead_id == lead_id)
                                 .order_by(SalesConsentRecord.created_at.desc()))).scalars().all()
    calls = (await db.execute(select(SalesCall).where(SalesCall.lead_id == lead_id).order_by(SalesCall.started_at.desc()))).scalars().all()
    appts = (await db.execute(select(SalesAppointment).where(SalesAppointment.lead_id == lead_id)
                              .order_by(SalesAppointment.start_at.desc()))).scalars().all()
    msgs = (await db.execute(select(SalesPreparedMessage).where(SalesPreparedMessage.lead_id == lead_id)
                             .order_by(SalesPreparedMessage.created_at.desc()))).scalars().all()
    audit_read(db, user.user_id, "lead_details", "sales_lead", lead_id, {"consents": len(consents), "calls": len(calls)})
    await db.commit()
    return {"lead": lead_out(lead, full=True), "eligibility": el.as_dict(), "consents": [consent_out(c) for c in consents],
            "calls": [call_out(c, business_name=lead.business_name, notes=True) for c in calls],
            "appointments": [appt_out(a, lead.business_name, notes=True) for a in appts],
            "messages": [message_out(m) for m in msgs]}


@router.patch("/leads/{lead_id}")
async def patch_lead(lead_id: uuid.UUID, body: LeadUpdate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    await service.update_lead(db, lead, body.model_dump(exclude_unset=True), user.user_id)
    audit_read(db, user.user_id, "lead_details", "sales_lead", lead_id)
    await db.commit()
    return {**lead_out(lead, full=True), "consents_withdrawn": getattr(lead, "consents_withdrawn", 0)}


@router.delete("/leads/{lead_id}")
async def erase_lead(lead_id: uuid.UUID, keep_suppression: bool = Query(True), user: AuthUser = Depends(sales_admin),
                     db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    await service.erase_lead(db, lead, user.user_id, keep_suppression=keep_suppression)
    await db.commit()
    return {"erased": True, "suppression_kept": keep_suppression}


@router.get("/leads/{lead_id}/eligibility")
async def lead_eligibility(lead_id: uuid.UUID, at: datetime | None = None, db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id)
    st = await compliance.get_settings_row(db)
    el = await compliance.check_eligibility(db, lead, now=at or utc_now(), settings=st)
    await db.commit()
    return el.as_dict()


@router.post("/leads/{lead_id}/consents", status_code=201)
async def add_consent(lead_id: uuid.UUID, body: ConsentCreate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    rec = await service.add_consent(db, lead, body.model_dump(), user.user_id)
    audit_read(db, user.user_id, "consent_evidence", "sales_consent", rec.id)
    await db.commit()
    return consent_out(rec)


async def _consent(db, cid) -> SalesConsentRecord:
    rec = (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.id == cid).with_for_update())).scalar_one_or_none()
    if rec is None:
        raise NotFoundError("Consent")
    return rec


@router.post("/consents/{consent_id}/verify")
async def verify_consent(consent_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    rec = await service.verify_consent(db, await _consent(db, consent_id), user.user_id)
    audit_read(db, user.user_id, "consent_evidence", "sales_consent", rec.id)
    await db.commit()
    return consent_out(rec)


@router.post("/consents/{consent_id}/withdraw")
async def withdraw_consent(consent_id: uuid.UUID, body: ReasonBody, user: AuthUser = Depends(sales_admin),
                           db: AsyncSession = Depends(get_db)):
    rec = await _consent(db, consent_id)
    await service.withdraw_consent(db, rec, body.reason, user.user_id)
    audit_read(db, user.user_id, "consent_evidence", "sales_consent", rec.id)
    await db.commit()
    return consent_out(rec)


@router.post("/leads/{lead_id}/do-not-contact")
async def do_not_contact(lead_id: uuid.UUID, body: DoNotContactBody, user: AuthUser = Depends(sales_admin),
                         db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    await service.mark_do_not_contact(db, lead, body.reason, user.user_id, note=body.note)
    audit_read(db, user.user_id, "lead_details", "sales_lead", lead_id)
    await db.commit()
    return lead_out(lead, full=True)


@router.post("/leads/{lead_id}/simulate-call")
async def simulate_call(lead_id: uuid.UUID, body: SimulateCallBody, user: AuthUser = Depends(sales_admin),
                        db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    at = body.simulated_at or utc_now()
    call = await service.place_simulated_call(db, lead, actor=user.user_id, persona_key=body.persona, now=at,
                                              calendar_name=body.calendar, calendar_fails=body.calendar_fails)
    audit_read(db, user.user_id, "call_transcript", "sales_call", call.id)
    await db.commit()
    return call_out(call, transcript=True, business_name=lead.business_name)


# ── Simulation seeding (the ONLY way to create synthetic leads) ──────────────

@router.post("/simulation/leads", status_code=201)
async def seed_simulation_leads(body: SeedBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    leads = await service.seed_synthetic_leads(db, count=body.count, product=body.product, actor=user.user_id,
                                               with_consent=body.with_consent)
    await db.commit()
    return {"data": [lead_out(l) for l in leads], "note": "Synthetic test leads: simulated calls may only ever dial these."}


@router.post("/suppressions/import")
async def import_suppression_registry(file: UploadFile = File(...), dry_run: bool = Form(True),
                                      user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    """Opt-out registry (e.g. the NCC list) as a CSV FILE: no network call is ever made. Dry run by default."""
    content = await file.read()
    if len(content) > 10_000_000:
        raise AppError("FILE_TOO_LARGE", "The registry file must be under 10 MB", 413)
    result = await service.import_suppression_registry(db, content, user.user_id, dry_run=dry_run)
    if dry_run:
        await db.rollback()
    else:
        await db.commit()
    return result


# ── Qualification and consultant hand-off ───────────────────────────────────

@router.get("/qualification/criteria")
async def fit_criteria():
    return {"version": qual.FIT_CRITERIA_VERSION, "criteria": qual.FIT_CRITERIA, "max_score": 100,
            "bands": {"HOT": f">= {qual.HOT_AT}", "WARM": f"{qual.WARM_AT}-{qual.HOT_AT - 1}", "COLD": f"1-{qual.WARM_AT - 1}",
                      "DISQUALIFIED": "0 (opted out, refused, or already a customer)"},
            "handoff_reasons": ["HUMAN_REQUESTED", "DEMO_BOOKED", "DEMO_REQUESTED", "HOT_FIT", "OPEN_QUESTIONS", "MANUAL"],
            "note": "Deterministic: the same facts always give the same score and reasons. Weights are a first calibration."}


@router.get("/leads/{lead_id}/qualification")
async def get_qualification(lead_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id)
    rows = await crm.load_qualifications(db, lead_id)
    merged = qual.merge_qualification(rows)
    audit_read(db, user.user_id, "qualification", "sales_lead", lead_id, {"entries": len(rows)})
    await db.commit()
    return {"lead_id": str(lead_id), "qualification": crm.qualification_view(merged), "fit": crm.fit_view(lead),
            "entries": [crm.entry_view(r) for r in reversed(rows)]}


@router.put("/leads/{lead_id}/qualification")
async def put_qualification(lead_id: uuid.UUID, body: QualificationUpdate, user: AuthUser = Depends(sales_admin),
                            db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    await crm.record_manual_qualification(db, lead, body.model_dump(exclude_unset=True), user.user_id)
    merged = await crm.current_qualification(db, lead_id)
    audit_read(db, user.user_id, "qualification", "sales_lead", lead_id, {"entries": 1})     # the response is decrypted text
    await db.commit()
    return {"lead_id": str(lead_id), "qualification": crm.qualification_view(merged), "fit": crm.fit_view(lead),
            "handoff": crm.handoff_view_of(lead)}


def _assignee_filter(v: str | None):
    if v in (None, "", "me", "unassigned"):
        return v or None
    try:
        return uuid.UUID(v)
    except ValueError:
        raise AppError("INVALID_VALUE", "assignee must be an admin user id, 'me' or 'unassigned'", 422) from None


@router.get("/handoff")
async def handoff_queue(status: str = Query("READY", description="READY | CLAIMED | OPEN (both)"),
                        assignee: str | None = Query(None, description="admin user id, 'me' or 'unassigned'"),
                        band: str | None = Query(None), product: str | None = Query(None),
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    statuses = {"READY": ("READY",), "CLAIMED": ("CLAIMED",), "OPEN": crm.OPEN_HANDOFF}.get(status)
    if statuses is None:
        raise AppError("INVALID_VALUE", "status must be READY, CLAIMED or OPEN", 422)
    rows, total = await crm.handoff_queue_rows(db, statuses=statuses, assignee=_assignee_filter(assignee), band=band,
                                               product=product, limit=limit, offset=offset, me=user.user_id)
    data = [{"lead": lead_out(l), **await crm.handoff_summary(db, l)} for l in rows]
    audit_read(db, user.user_id, "handoff_queue", "sales_lead", None, {"count": len(rows)})
    await db.commit()
    return {"data": data, "total": total, "limit": limit, "offset": offset}


@router.get("/leads/{lead_id}/handoff-packet")
async def handoff_packet(lead_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id)
    packet = await crm.handoff_packet(db, lead, now=utc_now())
    audit_read(db, user.user_id, "handoff_packet", "sales_lead", lead_id)
    await db.commit()
    return packet


@router.post("/leads/{lead_id}/handoff")
async def handoff_action(lead_id: uuid.UUID, body: HandoffBody, user: AuthUser = Depends(sales_admin),
                         db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    await crm.handoff_action(db, lead, body.action, user.user_id)
    await db.commit()
    return {"lead_id": str(lead_id), "handoff": crm.handoff_view_of(lead),
            "assigned_admin_user_id": str(lead.assigned_admin_user_id) if lead.assigned_admin_user_id else None}


# ── Notes, timeline, queue, duplicates, merge, per-lead audit ────────────────

@router.post("/leads/{lead_id}/notes", status_code=201)
async def add_note(lead_id: uuid.UUID, body: NoteCreate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id, for_update=True)
    crm.add_note(db, lead, body.body, user.user_id)
    await db.flush()
    rows, _ = await crm.timeline_rows(db, lead_id, kind="NOTE", limit=1, offset=0)
    out = crm.note_view(rows[0])
    await db.commit()
    return out


@router.get("/leads/{lead_id}/timeline")
async def lead_timeline(lead_id: uuid.UUID, kind: str | None = Query(None, description="NOTE | ACTIVITY"),
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    await service.get_lead(db, lead_id)
    rows, total = await crm.timeline_rows(db, lead_id, kind=kind, limit=limit, offset=offset)
    audit_read(db, user.user_id, "lead_timeline", "sales_lead", lead_id, {"count": len(rows)})
    await db.commit()
    return {"data": [crm.note_view(r) for r in rows], "total": total, "limit": limit, "offset": offset}


@router.get("/queue")
async def my_queue(assignee: str | None = Query(None, description="admin user id, 'me' (default) or 'unassigned'"),
                   limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                   user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    now = utc_now()
    rows, total = await crm.queue_rows(db, assignee=_assignee_filter(assignee), me=user.user_id, limit=limit, offset=offset)
    return {"data": [{**lead_out(l), "overdue": bool(l.next_action_at and l.next_action_at <= now)} for l in rows],
            "total": total, "limit": limit, "offset": offset}


@router.get("/leads/{lead_id}/duplicates")
async def lead_duplicates(lead_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, lead_id)
    return {"data": await merge.find_duplicates(db, lead)}


@router.post("/leads/{lead_id}/merge")
async def merge_lead(lead_id: uuid.UUID, body: MergeBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    if lead_id == body.duplicate_id:
        raise AppError("MERGE_SELF", "A lead cannot be merged into itself", 422)
    first, second = sorted((lead_id, body.duplicate_id), key=str)          # lock in a fixed order: no deadlock
    locked = {first: await service.get_lead(db, first, for_update=True), second: await service.get_lead(db, second, for_update=True)}
    res = await merge.merge_leads(db, locked[lead_id], locked[body.duplicate_id], user.user_id)
    await db.commit()
    return {"lead": lead_out(res["lead"]), "moved": res["moved"], "dnc_applied": res["dnc_applied"]}


@router.get("/leads/{lead_id}/audit")
async def lead_audit_view(lead_id: uuid.UUID, limit: int = Query(100, ge=1, le=500), db: AsyncSession = Depends(get_db)):
    rows = await crm.lead_audit(db, lead_id, limit)
    return {"data": [{"id": str(e.id), "action": e.action, "actor_user_id": str(e.actor_user_id) if e.actor_user_id else None,
                      "target_type": e.target_type, "target_id": str(e.target_id) if e.target_id else None,
                      "detail": e.diff_json, "created_at": _iso(e.created_at)} for e in rows]}


# ── Suppression ──────────────────────────────────────────────────────────────

@router.get("/suppressions")
async def list_suppressions(limit: int = Query(50, ge=1, le=200), db: AsyncSession = Depends(get_db)):
    total = (await db.execute(select(func.count(SalesSuppression.id)))).scalar_one()
    rows = (await db.execute(select(SalesSuppression).order_by(SalesSuppression.created_at.desc()).limit(limit))).scalars().all()
    # Hashes are not shown: they are look-up keys, not something a person needs.
    return {"total": total, "data": [{"id": str(s.id), "reason": s.reason, "has_phone": bool(s.phone_hash),
                                      "has_email": bool(s.email_hash), "created_at": _iso(s.created_at),
                                      "source_call_id": str(s.source_call_id) if s.source_call_id else None} for s in rows]}


@router.post("/suppressions", status_code=201)
async def add_suppression(body: SuppressionCreate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    hits = await service.add_suppression(db, phone=body.phone, email=body.email, reason=body.reason, note=body.note,
                                         actor=user.user_id)
    await db.commit()
    return {"suppressed": True, "leads_updated": hits}


# ── Campaigns ────────────────────────────────────────────────────────────────

async def _campaign_counts(db, cid) -> dict:
    rows = (await db.execute(select(SalesCampaignLead.status, func.count()).where(SalesCampaignLead.campaign_id == cid)
                             .group_by(SalesCampaignLead.status))).all()
    return {s: n for s, n in rows}


@router.get("/campaigns")
async def list_campaigns(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(SalesCampaign).order_by(SalesCampaign.created_at.desc()))).scalars().all()
    return {"data": [campaign_out(c, await _campaign_counts(db, c.id)) for c in rows]}


@router.post("/campaigns", status_code=201)
async def create_campaign(body: CampaignCreate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await service.create_campaign(db, body.model_dump(), user.user_id)
    await db.commit()
    return campaign_out(c)


@router.get("/campaigns/{campaign_id}")
async def get_campaign(campaign_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    c = await service.get_campaign(db, campaign_id)
    cls = (await db.execute(select(SalesCampaignLead).where(SalesCampaignLead.campaign_id == campaign_id)
                            .order_by(SalesCampaignLead.added_at))).scalars().all()
    names = await _names(db, [x.lead_id for x in cls])
    calls = (await db.execute(select(SalesCall).where(SalesCall.campaign_id == campaign_id)
                              .order_by(SalesCall.started_at.desc()).limit(200))).scalars().all()
    return {"campaign": campaign_out(c, await _campaign_counts(db, c.id)),
            "leads": [{"lead_id": str(x.lead_id), "business_name": names.get(x.lead_id), "status": x.status,
                       "attempts": x.attempts, "last_attempt_at": _iso(x.last_attempt_at),
                       "last_eligibility_codes": x.last_eligibility_codes} for x in cls],
            "calls": [call_out(x, business_name=names.get(x.lead_id)) for x in calls]}


@router.post("/campaigns/{campaign_id}/leads")
async def add_campaign_leads(campaign_id: uuid.UUID, body: CampaignLeadsBody, user: AuthUser = Depends(sales_admin),
                             db: AsyncSession = Depends(get_db)):
    c = await service.get_campaign(db, campaign_id, for_update=True)
    res = await service.add_campaign_leads(db, c, body.lead_ids, user.user_id, utc_now())
    await db.commit()
    return res


@router.post("/campaigns/{campaign_id}/run")
async def run_campaign(campaign_id: uuid.UUID, body: CampaignRunBody, user: AuthUser = Depends(sales_admin),
                       db: AsyncSession = Depends(get_db)):
    c = await service.get_campaign(db, campaign_id, for_update=True)
    res = await service.run_campaign_batch(db, c, actor=user.user_id, limit=body.limit, now=body.simulated_at or utc_now(),
                                           persona_overrides=body.personas)
    await db.commit()
    res["campaign"] = campaign_out(c, await _campaign_counts(db, c.id))
    return res


@router.post("/campaigns/{campaign_id}/{action}")
async def campaign_action(campaign_id: uuid.UUID, action: str, body: ReasonBody, user: AuthUser = Depends(sales_admin),
                          db: AsyncSession = Depends(get_db)):
    c = await service.get_campaign(db, campaign_id, for_update=True)
    await service.transition_campaign(db, c, action, body.reason, user.user_id)
    await db.commit()
    return campaign_out(c, await _campaign_counts(db, c.id))


# ── Calls / review ───────────────────────────────────────────────────────────

@router.get("/calls")
async def list_calls(lead_id: uuid.UUID | None = None, campaign_id: uuid.UUID | None = None, review_status: str | None = None,
                     outcome: str | None = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                     db: AsyncSession = Depends(get_db)):
    stmt = select(SalesCall)
    for col, val in ((SalesCall.lead_id, lead_id), (SalesCall.campaign_id, campaign_id),
                     (SalesCall.review_status, review_status), (SalesCall.outcome, outcome)):
        if val is not None:
            stmt = stmt.where(col == val)
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.order_by(SalesCall.started_at.desc()).limit(limit).offset(offset))).scalars().all()
    names = await _names(db, [c.lead_id for c in rows])
    return {"data": [call_out(c, business_name=names.get(c.lead_id)) for c in rows], "total": total}


async def _call(db, call_id, for_update=False) -> SalesCall:
    q = select(SalesCall).where(SalesCall.id == call_id)
    if for_update:
        q = q.with_for_update()
    c = (await db.execute(q)).scalar_one_or_none()
    if c is None:
        raise NotFoundError("Call")
    return c


@router.get("/calls/{call_id}")
async def get_call(call_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await _call(db, call_id)
    names = await _names(db, [c.lead_id])
    audit_read(db, user.user_id, "call_transcript", "sales_call", c.id)
    await db.commit()
    return call_out(c, transcript=True, business_name=names.get(c.lead_id))


@router.post("/calls/{call_id}/flag")
async def flag_call(call_id: uuid.UUID, body: FlagBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await service.flag_call(db, await _call(db, call_id, True), body.reason, user.user_id)
    audit_read(db, user.user_id, "call_review_note", "sales_call", c.id)
    await db.commit()
    return call_out(c, notes=True)


@router.post("/calls/{call_id}/review")
async def review_call(call_id: uuid.UUID, body: ReviewBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await service.review_call(db, await _call(db, call_id, True), body.decision, body.corrected_outcome, body.note, user.user_id)
    audit_read(db, user.user_id, "call_review_note", "sales_call", c.id)
    await db.commit()
    return call_out(c, notes=True)


# ── Appointments / calendar ──────────────────────────────────────────────────

@router.get("/appointments")
async def list_appointments(status: str | None = None, start: datetime | None = None, end: datetime | None = None,
                            db: AsyncSession = Depends(get_db)):
    stmt = select(SalesAppointment)
    if status:
        stmt = stmt.where(SalesAppointment.status == status)
    if start:
        stmt = stmt.where(SalesAppointment.start_at >= start)
    if end:
        stmt = stmt.where(SalesAppointment.start_at < end)
    rows = (await db.execute(stmt.order_by(SalesAppointment.start_at).limit(500))).scalars().all()
    names = await _names(db, [a.lead_id for a in rows])
    return {"data": [appt_out(a, names.get(a.lead_id)) for a in rows]}


@router.post("/appointments", status_code=201)
async def create_appointment(body: AppointmentCreate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    lead = await service.get_lead(db, body.lead_id, for_update=True)
    if lead.do_not_contact:
        raise AppError("DO_NOT_CONTACT", "This lead opted out", 409)
    appt, _ = await service.book_appointment(
        db, lead=lead, call_id=None, rep_id=body.assigned_admin_user_id or user.user_id, start=body.start_at,
        minutes=body.duration_minutes, demo_type=body.demo_type, meeting_format=body.meeting_format,
        contact_method=body.contact_method, calendar=cal.get_calendar(cal.resolve_calendar_name(body.calendar)),
        actor=user.user_id, now=utc_now(),
        notes=body.notes)
    audit_read(db, user.user_id, "appointment_notes", "sales_appointment", appt.id)
    await db.commit()
    return appt_out(appt, lead.business_name, notes=True)


@router.post("/appointments/{appointment_id}/{action}")
async def appointment_action(appointment_id: uuid.UUID, action: str, body: AppointmentAction, user: AuthUser = Depends(sales_admin),
                             db: AsyncSession = Depends(get_db)):
    appt = await service.get_appointment(db, appointment_id)
    res = await service.change_appointment(db, appt, action, actor=user.user_id, now=utc_now(), new_start=body.new_start_at,
                                           reason=body.reason, calendar_name=body.calendar, calendar_fails=body.calendar_fails)
    audit_read(db, user.user_id, "appointment_notes", "sales_appointment", res.id)
    await db.commit()
    names = await _names(db, [res.lead_id])
    return appt_out(res, names.get(res.lead_id), notes=True)


# ── Rep working hours ────────────────────────────────────────────────────────

def _rep_id(rep: str, user: AuthUser) -> uuid.UUID:
    if rep == "me":
        return user.user_id
    try:
        return uuid.UUID(rep)
    except ValueError:
        raise AppError("INVALID_VALUE", "rep must be an admin user id or 'me'", 422) from None


@router.get("/reps/{rep}/working-hours")
async def get_rep_hours(rep: str, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    return await service.rep_hours_view(db, _rep_id(rep, user))


@router.put("/reps/{rep}/working-hours")
async def put_rep_hours(rep: str, body: WorkingHoursBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    out = await service.set_rep_hours(db, _rep_id(rep, user), [e.model_dump() for e in body.hours], user.user_id)
    await db.commit()
    return out


@router.get("/availability")
async def availability(day: str = Query(..., description="YYYY-MM-DD"), rep: uuid.UUID | None = None,
                       user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    try:
        d = datetime.fromisoformat(day).date()
    except ValueError:
        raise AppError("INVALID_DATE", "day must be YYYY-MM-DD", 422) from None
    rep_id = rep or user.user_id
    calendar = cal.get_calendar(cal.default_calendar_name())
    now = utc_now()
    hours = await cal.rep_hours(db, rep_id)
    window = (hours or cal.DEFAULT_HOURS).get(d.weekday())
    slots = []
    if window:
        start = datetime(d.year, d.month, d.day, window[0].hour, window[0].minute, tzinfo=cal.SAST)
        close = datetime(d.year, d.month, d.day, window[1].hour, window[1].minute, tzinfo=cal.SAST)
        while start + cal.SLOT_STEP <= close:
            ok, reason, _ = await cal.check_slot(calendar, db, rep_id, start, 30, now)
            slots.append({"start_at": start.isoformat(), "available": ok, "reason": reason})
            start += cal.SLOT_STEP
    return {"day": day, "rep": str(rep_id), "calendar": calendar.name, "closed": window is None, "slots": slots,
            "hours": {"custom": hours is not None, "spoken": cal.describe_hours(hours)}}


@router.get("/calendar/blocks")
async def list_blocks(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(SalesCalendarBlock).order_by(SalesCalendarBlock.start_at).limit(500))).scalars().all()
    return {"data": [{"id": str(b.id), "start_at": _iso(b.start_at), "end_at": _iso(b.end_at), "label": b.label,
                      "admin_user_id": str(b.admin_user_id) if b.admin_user_id else None} for b in rows]}


@router.post("/calendar/blocks", status_code=201)
async def add_block(body: CalendarBlockCreate, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    if body.end_at <= body.start_at:
        raise AppError("INVALID_RANGE", "end_at must be after start_at", 422)
    b = SalesCalendarBlock(admin_user_id=body.admin_user_id or user.user_id, start_at=body.start_at, end_at=body.end_at,
                           label=body.label)
    db.add(b)
    await db.flush()
    service.audit(db, user.user_id, "calendar.block_added", "sales_calendar_block", b.id, {})
    await db.commit()
    return {"id": str(b.id)}


# ── Messages / retention / audit ─────────────────────────────────────────────

def message_out(m: SalesPreparedMessage) -> dict:
    return {"id": str(m.id), "lead_id": str(m.lead_id), "appointment_id": str(m.appointment_id) if m.appointment_id else None,
            "channel": m.channel, "purpose": m.purpose, "status": m.status, "block_reason": m.block_reason, "body": m.body,
            "created_at": _iso(m.created_at), "sent": False}


@router.get("/messages")
async def list_messages(lead_id: uuid.UUID | None = None, db: AsyncSession = Depends(get_db)):
    stmt = select(SalesPreparedMessage)
    if lead_id:
        stmt = stmt.where(SalesPreparedMessage.lead_id == lead_id)
    rows = (await db.execute(stmt.order_by(SalesPreparedMessage.created_at.desc()).limit(200))).scalars().all()
    return {"data": [message_out(m) for m in rows], "sending_available": False}


@router.post("/reminders/prepare")
async def prepare_reminders(user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    n = await service.prepare_due_reminders(db, utc_now())
    await db.commit()
    return {"prepared": n, "sent": 0}


@router.post("/retention/purge")
async def purge(user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    res = await service.purge_expired(db, utc_now(), user.user_id)
    await db.commit()
    return res


@router.get("/audit")
async def sales_audit(limit: int = Query(100, ge=1, le=500), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(AuditEvent).where(AuditEvent.action.like("sales.%"))
                             .order_by(AuditEvent.created_at.desc()).limit(limit))).scalars().all()
    return {"data": [{"id": str(e.id), "action": e.action, "actor_user_id": str(e.actor_user_id) if e.actor_user_id else None,
                      "target_type": e.target_type, "target_id": str(e.target_id) if e.target_id else None,
                      "detail": e.diff_json, "created_at": _iso(e.created_at)} for e in rows]}
