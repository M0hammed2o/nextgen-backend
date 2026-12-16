"""
/admin/sales-assistant/mia - Mia's business-development dashboard API: controls (pause, autonomy, budgets), lead
research, e-mail campaigns, AI usage, costs, failures and performance.

SUPER_ADMIN only, same gate as the rest of Mia (404 while SALES_ASSISTANT_ENABLED is off); platform plane, no
business_id, no access to any restaurant tenant's data. Decrypted contact details are returned only by detail routes,
and every such read is audited (ids only). Everything here is simulation unless the owner flips the documented flags.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.api.v1.routes_sales_assistant import campaign_out, sales_admin
from admin_api.app.sales import ai, campaign_mail, controls, portfolio, research
from admin_api.app.sales.auditlog import audit_read
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError, NotFoundError
from backend.app.core.rbac import AuthUser
from backend.app.db.session import get_db
from shared.models.audit import AuditEvent
from shared.models.mia_email import MiaConsultationRequest, MiaEmailOutbox, MiaEmailThread
from shared.models.mia_growth import MiaAiUsage, MiaResearchCompany, MiaResearchContact, MiaResearchRun, MiaResearchSource
from shared.models.sales_assistant import SalesCampaign, SalesCampaignLead, SalesLead
from shared.utils.time import utc_now

router = APIRouter(prefix="/admin/sales-assistant/mia", tags=["admin-mia"], dependencies=[Depends(sales_admin)])
SAST = ZoneInfo("Africa/Johannesburg")


def _err(e):
    raise AppError(getattr(e, "code", "INVALID"), str(e), getattr(e, "status", 422))


# ── controls ────────────────────────────────────────────────────────────────

class PauseBody(BaseModel):
    reason: str | None = Field(None, max_length=300)


@router.get("/controls")
async def get_controls(db: AsyncSession = Depends(get_db)):
    return controls.as_dict(await controls.get(db), get_settings())


@router.patch("/controls")
async def patch_controls(body: dict, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    try:
        c = await controls.update(db, body, user.user_id)
    except controls.ControlError as e:
        raise AppError("INVALID_CONTROL", str(e), 422)
    await db.commit()
    return controls.as_dict(c, get_settings())


@router.post("/pause")
async def pause(body: PauseBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await controls.set_paused(db, True, body.reason, user.user_id, utc_now())
    await db.commit()
    return controls.as_dict(c, get_settings())


@router.post("/resume")
async def resume(user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await controls.set_paused(db, False, None, user.user_id, utc_now())
    await db.commit()
    return controls.as_dict(c, get_settings())


@router.get("/portfolio")
async def get_portfolio():
    return portfolio.as_dict()


# ── research ────────────────────────────────────────────────────────────────

class ResearchUrlBody(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    url: str = Field(..., min_length=8, max_length=1024)
    sector: str
    region: str = "KZN"
    city: str | None = Field("Durban", max_length=128)


class RunBody(BaseModel):
    sector: str | None = None
    region: str | None = None


class RejectBody(BaseModel):
    reason: str = Field(..., min_length=3, max_length=300)


@router.get("/research/companies")
async def list_companies(sector: str | None = None, region: str | None = None, status: str | None = None,
                         min_confidence: int = Query(0, ge=0, le=100), limit: int = Query(50, ge=1, le=200),
                         offset: int = Query(0, ge=0), db: AsyncSession = Depends(get_db)):
    q = select(MiaResearchCompany).where(MiaResearchCompany.confidence >= min_confidence)
    for col, val in ((MiaResearchCompany.sector, sector), (MiaResearchCompany.region, region), (MiaResearchCompany.status, status)):
        if val:
            q = q.where(col == val)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(MiaResearchCompany.confidence.desc(), MiaResearchCompany.researched_at.desc())
                             .limit(limit).offset(offset))).scalars().all()
    return {"data": [research.company_out(c) for c in rows], "total": total}


async def _company(db, cid, for_update=False) -> MiaResearchCompany:
    q = select(MiaResearchCompany).where(MiaResearchCompany.id == cid)
    if for_update:
        q = q.with_for_update()
    c = (await db.execute(q)).scalar_one_or_none()
    if c is None:
        raise NotFoundError("Company")
    return c


@router.get("/research/companies/{company_id}")
async def company_detail(company_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await _company(db, company_id)
    sources = (await db.execute(select(MiaResearchSource).where(MiaResearchSource.company_id == c.id))).scalars().all()
    contacts = (await db.execute(select(MiaResearchContact).where(MiaResearchContact.company_id == c.id))).scalars().all()
    audit_read(db, user.user_id, "research_company", "mia_research_company", c.id, {"contacts": len(contacts)})
    await db.commit()
    return research.company_out(c, sources=sources, contacts=contacts)


@router.post("/research/companies", status_code=201)
async def add_company(body: ResearchUrlBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    try:
        outcome, co, run = await research.add_from_url(db, get_settings(), name=body.name, url=body.url, sector=body.sector,
                                                       region=body.region, city=body.city, actor=user.user_id, now=utc_now())
    except research.ResearchError as e:
        _err(e)
    await db.commit()
    return {"outcome": outcome, "note": run.note, "company": research.company_out(co) if co else None}


@router.post("/research/companies/{company_id}/promote")
async def promote_company(company_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    co = await _company(db, company_id, for_update=True)
    try:
        lead_id = await research.promote(db, co, user.user_id)
    except research.ResearchError as e:
        _err(e)
    await db.commit()
    return {"lead_id": str(lead_id), "company": research.company_out(co)}


@router.post("/research/companies/{company_id}/reject")
async def reject_company(company_id: uuid.UUID, body: RejectBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    co = await _company(db, company_id, for_update=True)
    if co.status == "PROMOTED":
        raise AppError("ALREADY_PROMOTED", "Promoted companies are managed as leads", 409)
    co.status, co.eligibility_note, co.reviewed_by = "REJECTED", body.reason, user.user_id
    from admin_api.app.sales.auditlog import audit
    audit(db, user.user_id, "research.rejected", "mia_research_company", co.id, {})
    await db.commit()
    return research.company_out(co)


@router.get("/research/runs")
async def list_runs(limit: int = Query(30, ge=1, le=200), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(MiaResearchRun).order_by(MiaResearchRun.started_at.desc()).limit(limit))).scalars().all()
    ctl = await controls.get(db)
    used = await research.requests_this_month(db, utc_now())
    return {"data": [{"id": str(r.id), "started_at": r.started_at.isoformat(), "status": r.status, "trigger": r.trigger,
                      "provider": r.provider, "sector": r.sector, "region": r.region, "requests_used": r.requests_used,
                      "found": r.found, "created": r.created, "duplicates": r.duplicates, "rejected": r.rejected,
                      "errors": r.errors, "note": r.note} for r in rows],
            "budget": {"monthly_requests": ctl.research_monthly_requests, "used_this_month": used, "per_run": ctl.research_per_run},
            "live": bool(get_settings().MIA_RESEARCH_LIVE),
            "discovery": bool(get_settings().MIA_RESEARCH_LIVE and get_settings().MIA_RESEARCH_DISCOVERY)}


@router.post("/research/run")
async def run_research(body: RunBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    r = await research.run(db, get_settings(), utc_now(), trigger="MANUAL", sector=body.sector, region=body.region)
    await db.commit()
    return {"id": str(r.id), "status": r.status, "created": r.created, "duplicates": r.duplicates, "requests_used": r.requests_used,
            "note": r.note}


# ── e-mail campaigns ────────────────────────────────────────────────────────

class EmailCampaignBody(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    sector: str
    subject: str | None = Field(None, max_length=200)
    intro: str | None = Field(None, max_length=1200)
    audience: dict = Field(default_factory=dict)
    max_follow_ups: int = Field(1, ge=0, le=2)
    follow_up_days: int = Field(5, ge=2, le=30)
    daily_send_cap: int = Field(25, ge=0, le=500)
    mode: Literal["SIMULATION"] = "SIMULATION"


class LeadIdsBody(BaseModel):
    lead_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=500)


async def _ecampaign(db, cid, for_update=False) -> SalesCampaign:
    q = select(SalesCampaign).where(SalesCampaign.id == cid, SalesCampaign.channel == "EMAIL")
    if for_update:
        q = q.with_for_update()
    c = (await db.execute(q)).scalar_one_or_none()
    if c is None:
        raise NotFoundError("E-mail campaign")
    return c


@router.get("/campaigns")
async def list_email_campaigns(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(SalesCampaign).where(SalesCampaign.channel == "EMAIL")
                             .order_by(SalesCampaign.created_at.desc()))).scalars().all()
    return {"data": [{**campaign_out(c), "report": await campaign_mail.report(db, c)} for c in rows]}


@router.post("/campaigns", status_code=201)
async def create_email_campaign(body: EmailCampaignBody, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    try:
        c = await campaign_mail.create(db, body.model_dump(), user.user_id)
    except campaign_mail.CampaignError as e:
        _err(e)
    await db.commit()
    return campaign_out(c)


@router.get("/campaigns/{campaign_id}")
async def email_campaign_detail(campaign_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    c = await _ecampaign(db, campaign_id)
    cls = (await db.execute(select(SalesCampaignLead, SalesLead.business_name).join(SalesLead, SalesLead.id == SalesCampaignLead.lead_id)
                            .where(SalesCampaignLead.campaign_id == c.id).order_by(SalesCampaignLead.added_at))).all()
    return {"campaign": campaign_out(c), "report": await campaign_mail.report(db, c),
            "leads": [{"lead_id": str(cl.lead_id), "business_name": name, "status": cl.status, "stage": cl.stage,
                       "next_send_at": cl.next_send_at.isoformat() if cl.next_send_at else None,
                       "replied_at": cl.replied_at.isoformat() if cl.replied_at else None, "suspended_reason": cl.suspended_reason,
                       "thread_id": str(cl.thread_id) if cl.thread_id else None, "codes": cl.last_eligibility_codes}
                      for cl, name in cls]}


@router.get("/campaigns/{campaign_id}/audience")
async def email_campaign_audience(campaign_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    c = await _ecampaign(db, campaign_id)
    return {"data": await campaign_mail.audience(db, c, utc_now())}


@router.post("/campaigns/{campaign_id}/leads")
async def email_campaign_add(campaign_id: uuid.UUID, body: LeadIdsBody, user: AuthUser = Depends(sales_admin),
                             db: AsyncSession = Depends(get_db)):
    c = await _ecampaign(db, campaign_id, for_update=True)
    try:
        res = await campaign_mail.add_leads(db, c, body.lead_ids, user.user_id, utc_now())
    except campaign_mail.CampaignError as e:
        _err(e)
    await db.commit()
    return res


@router.get("/campaigns/{campaign_id}/preview")
async def email_campaign_preview(campaign_id: uuid.UUID, lead_id: uuid.UUID | None = None, db: AsyncSession = Depends(get_db)):
    c = await _ecampaign(db, campaign_id)
    return await campaign_mail.preview(db, c, lead_id, utc_now())


@router.post("/campaigns/{campaign_id}/run")
async def email_campaign_run(campaign_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await _ecampaign(db, campaign_id)
    res = await campaign_mail.run(db, get_settings(), utc_now(), campaign_id=campaign_id)
    await db.commit()
    return res


@router.post("/campaigns/{campaign_id}/authorise-live")
async def email_campaign_authorise_live(campaign_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    """Owner's authorisation of THIS campaign's exact copy for live sending. Refused unless MIA_CAMPAIGNS_LIVE and
    MIA_EMAIL_LIVE are set; even then every e-mail passes the final pre-send check."""
    c = await _ecampaign(db, campaign_id, for_update=True)
    try:
        await campaign_mail.authorise_live(db, get_settings(), c, user.user_id, utc_now())
    except campaign_mail.CampaignError as e:
        _err(e)
    await db.commit()
    return campaign_out(c)


@router.post("/campaigns/{campaign_id}/revoke-live")
async def email_campaign_revoke_live(campaign_id: uuid.UUID, user: AuthUser = Depends(sales_admin), db: AsyncSession = Depends(get_db)):
    c = await _ecampaign(db, campaign_id, for_update=True)
    await campaign_mail.revoke_live(db, c, user.user_id, utc_now())
    await db.commit()
    return campaign_out(c)


# ── AI, costs, failures, performance ───────────────────────────────────────

@router.get("/ai/usage")
async def ai_usage(limit: int = Query(50, ge=1, le=500), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    rows = (await db.execute(select(MiaAiUsage).order_by(MiaAiUsage.at.desc()).limit(limit))).scalars().all()
    return {"provider": s.MIA_LLM_PROVIDER, "configured": ai.provider(s) is not None, "summary": await ai.usage_summary(db, utc_now()),
            "recent": [{"at": r.at.isoformat(), "provider": r.provider, "model": r.model, "purpose": r.purpose, "outcome": r.outcome,
                        "input_tokens": r.input_tokens, "output_tokens": r.output_tokens, "cost_cents": r.cost_cents,
                        "latency_ms": r.latency_ms} for r in rows]}


def _period(now: datetime, period: str) -> datetime:
    local = now.astimezone(SAST)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.replace(day=1) if period == "month" else start


async def _count(db, model, *conds) -> int:
    return int((await db.execute(select(func.count()).select_from(model).where(*conds))).scalar_one())


@router.get("/performance")
async def performance(period: Literal["day", "month"] = "day", db: AsyncSession = Depends(get_db)):
    now = utc_now()
    since = _period(now, period)
    return {
        "period": period, "since": since.isoformat(),
        "researched_companies": await _count(db, MiaResearchCompany, MiaResearchCompany.researched_at >= since),
        "promoted_to_leads": await _count(db, MiaResearchCompany, MiaResearchCompany.status == "PROMOTED", MiaResearchCompany.updated_at >= since),
        "new_leads": await _count(db, SalesLead, SalesLead.created_at >= since, SalesLead.is_synthetic.is_(False)),
        "inbound_conversations": await _count(db, MiaEmailThread, MiaEmailThread.created_at >= since),
        "replies_sent": await _count(db, MiaEmailOutbox, MiaEmailOutbox.kind == "REPLY", MiaEmailOutbox.status == "SENT", MiaEmailOutbox.sent_at >= since),
        "campaign_emails_sent": await _count(db, MiaEmailOutbox, MiaEmailOutbox.kind == "CAMPAIGN", MiaEmailOutbox.status == "SENT", MiaEmailOutbox.sent_at >= since),
        "campaign_replies": await _count(db, SalesCampaignLead, SalesCampaignLead.replied_at >= since),
        "consultations_requested": await _count(db, MiaConsultationRequest, MiaConsultationRequest.created_at >= since),
        "consultations_confirmed": await _count(db, MiaConsultationRequest, MiaConsultationRequest.status == "CONFIRMED", MiaConsultationRequest.updated_at >= since),
        "escalations_open": await _count(db, MiaEmailThread, MiaEmailThread.status == "ESCALATED"),
        "drafts_awaiting_review": await _count(db, MiaEmailOutbox, MiaEmailOutbox.status == "DRAFT"),
        "follow_ups_due_7d": await _count(db, MiaEmailOutbox, MiaEmailOutbox.kind == "FOLLOW_UP", MiaEmailOutbox.status == "DRAFT",
                                          MiaEmailOutbox.next_attempt_at <= now + timedelta(days=7)),
    }


@router.get("/costs")
async def costs(db: AsyncSession = Depends(get_db)):
    now = utc_now()
    ctl = await controls.get(db)
    used = await research.requests_this_month(db, now)
    return {
        "month_start": _period(now, "month").isoformat(),
        "ai": await ai.usage_summary(db, now),
        "research": {"requests_used": used, "monthly_budget": ctl.research_monthly_requests,
                     "cost_cents": 0, "note": "public-website fetches only; no paid data source is connected"},
        "email": {"cost_cents": 0, "note": "sent through the existing Migadu mailbox; no per-message charge"},
        "voice": {"cost_cents": 0, "note": "simulation only; see docs/MIA_VOICE_EVALUATION.md for live estimates"},
        "estimate_disclaimer": "AI cost is estimated from token counts and rounded up per call; not an invoice.",
    }


@router.get("/failures")
async def failures(limit: int = Query(50, ge=1, le=200), db: AsyncSession = Depends(get_db)):
    ob = (await db.execute(select(MiaEmailOutbox).where(
        (MiaEmailOutbox.status.in_(("FAILED", "BOUNCED"))) | (MiaEmailOutbox.attempts > 0) | (MiaEmailOutbox.last_error.is_not(None)))
        .order_by(MiaEmailOutbox.updated_at.desc()).limit(limit))).scalars().all()
    runs = (await db.execute(select(MiaResearchRun).where((MiaResearchRun.errors > 0) | (MiaResearchRun.status == "FAILED"))
                             .order_by(MiaResearchRun.started_at.desc()).limit(limit))).scalars().all()
    aif = (await db.execute(select(MiaAiUsage).where(MiaAiUsage.outcome != "OK").order_by(MiaAiUsage.at.desc()).limit(limit))).scalars().all()
    return {
        "email": [{"id": str(r.id), "kind": r.kind, "status": r.status, "attempts": r.attempts, "last_error": r.last_error,
                   "bounce_detail": r.bounce_detail, "updated_at": r.updated_at.isoformat()} for r in ob],
        "research": [{"id": str(r.id), "status": r.status, "errors": r.errors, "note": r.note, "started_at": r.started_at.isoformat()} for r in runs],
        "ai": [{"at": r.at.isoformat(), "outcome": r.outcome, "purpose": r.purpose, "provider": r.provider} for r in aif],
    }


@router.get("/audit")
async def mia_audit(limit: int = Query(100, ge=1, le=500), action_prefix: str | None = Query(None, max_length=64),
                    db: AsyncSession = Depends(get_db)):
    """All Mia/sales audit events (every action is recorded as 'sales.<action>'), optionally filtered, e.g. 'mail.'."""
    q = select(AuditEvent).where(AuditEvent.action.like("sales.%"))
    if action_prefix:
        q = q.where(AuditEvent.action.startswith("sales." + action_prefix))
    rows = (await db.execute(q.order_by(AuditEvent.created_at.desc()).limit(limit))).scalars().all()
    return {"data": [{"id": str(e.id), "at": e.created_at.isoformat(), "action": e.action, "target_type": e.target_type,
                      "target_id": str(e.target_id) if e.target_id else None,
                      "actor_user_id": str(e.actor_user_id) if e.actor_user_id else None, "detail": e.diff_json} for e in rows]}
