"""
Mia business development: controls (pause, autonomy, budgets), lead research, AI model usage.
Platform plane, no business_id, super-admin only. Migration 0058g_mia_growth: RLS on, Supabase API roles revoked.

Research stores only what a cited public source says. Every company row and every contact row points at the
source it came from; nothing is inferred into a fact. Contact details found in public do NOT imply marketing
consent: research never makes anyone eligible for outreach (POPIA s69) - eligibility comes only from the existing
consent records on a promoted lead (admin_api.app.sales.compliance).
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


# The eight owner-approved sectors (2026-12-15 brief).
SECTORS = (
    "CONSTRUCTION", "AI_CAMERAS_SECURITY", "PROPERTY_MANAGEMENT", "INVENTORY", "RESTAURANT_RETAIL_POS",
    "FLEET_GOVERNANCE", "GYMS_PRIVATE_ESTABLISHMENTS", "CUSTOM_SOFTWARE_AI",
)
# South African provinces; research starts in KZN (Durban) and expands.
REGIONS = ("KZN", "GAUTENG", "WESTERN_CAPE", "EASTERN_CAPE", "FREE_STATE", "LIMPOPO", "MPUMALANGA", "NORTH_WEST", "NORTHERN_CAPE")
COMPANY_STATUSES = ("NEW", "VERIFIED", "REJECTED", "PROMOTED")
OUTREACH_ELIGIBILITY = ("NO_CONSENT", "SUPPRESSED", "PROMOTED_CHECK_LEAD")
SOURCE_TYPES = ("WEBSITE", "DIRECTORY", "REGISTRY", "MANUAL", "SIMULATED")
CONTACT_KINDS = ("GENERIC_EMAIL", "GENERIC_PHONE", "ROLE_CONTACT")
RUN_STATUSES = ("RUNNING", "COMPLETED", "BUDGET_EXHAUSTED", "FAILED", "SKIPPED")
AI_OUTCOMES = ("OK", "FALLBACK_DISABLED", "FALLBACK_BUDGET", "FALLBACK_RATE", "FALLBACK_ERROR", "FALLBACK_INVALID")


class MiaControl(Base, TimestampMixin):
    """Singleton (id = 1). Owner-set controls the dashboard edits; env flags remain the deploy-level ceiling."""
    __tablename__ = "mia_controls"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("auto_send_daily_cap BETWEEN 0 AND 200", name="auto_cap"),
        CheckConstraint("auto_send_min_confidence BETWEEN 50 AND 100", name="auto_conf"),
        CheckConstraint("research_monthly_requests BETWEEN 0 AND 100000", name="research_budget"),
        CheckConstraint("research_per_run BETWEEN 0 AND 500", name="research_per_run"),
        CheckConstraint("ai_monthly_budget_cents >= 0", name="ai_budget"),
        CheckConstraint("ai_calls_per_minute BETWEEN 0 AND 600", name="ai_rate"),
        CheckConstraint("campaign_daily_email_cap BETWEEN 0 AND 500", name="campaign_cap"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    paused_reason: Mapped[str | None] = mapped_column(String(300))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # Autonomy: automatic customer replies. Off until the controlled pilot is approved.
    auto_send_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_send_categories: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    auto_send_daily_cap: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    auto_send_min_confidence: Mapped[int] = mapped_column(Integer, nullable=False, default=85)
    # Research budget (requests to sources per calendar month / per scheduled run) and enabled sectors/regions.
    research_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    research_monthly_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=500)
    research_per_run: Mapped[int] = mapped_column(Integer, nullable=False, default=25)
    research_sectors: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    research_regions: Mapped[list] = mapped_column(JSONB, nullable=False, default=lambda: ["KZN"], server_default=text("'[\"KZN\"]'::jsonb"))
    # AI model budget (ZAR cents per calendar month) and rate limit. 0 budget = model never called.
    ai_monthly_budget_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ai_calls_per_minute: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    campaign_daily_email_cap: Mapped[int] = mapped_column(Integer, nullable=False, default=50)


class MiaResearchRun(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "mia_research_runs"
    __table_args__ = (
        CheckConstraint(_in("status", RUN_STATUSES), name="status"),
        Index("ix_mia_research_runs_started", "started_at"),
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trigger: Mapped[str] = mapped_column(String(16), nullable=False, default="SCHEDULED")
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    sector: Mapped[str | None] = mapped_column(String(40))
    region: Mapped[str | None] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RUNNING")
    requests_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicates: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    errors: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str | None] = mapped_column(String(300))


class MiaResearchCompany(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "mia_research_companies"
    __table_args__ = (
        CheckConstraint(_in("sector", SECTORS), name="sector"),
        CheckConstraint(_in("region", REGIONS), name="region"),
        CheckConstraint(_in("status", COMPANY_STATUSES), name="status"),
        CheckConstraint(_in("outreach_eligibility", OUTREACH_ELIGIBILITY), name="eligibility"),
        CheckConstraint("confidence BETWEEN 0 AND 100", name="confidence"),
        # De-duplication: one row per registrable domain, and one per normalised name in a city.
        Index("uq_mia_research_companies_domain", "domain", unique=True, postgresql_where=text("domain IS NOT NULL")),
        Index("uq_mia_research_companies_name_city", "name_key", "city_key", unique=True),
        Index("ix_mia_research_companies_sector_region", "sector", "region", "status"),
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    name_key: Mapped[str] = mapped_column(String(255), nullable=False)
    domain: Mapped[str | None] = mapped_column(String(255))
    website: Mapped[str | None] = mapped_column(String(512))
    sector: Mapped[str] = mapped_column(String(40), nullable=False)
    region: Mapped[str] = mapped_column(String(24), nullable=False)
    city: Mapped[str | None] = mapped_column(String(128))
    city_key: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    # Short factual summary quoted/paraphrased only from the cited sources (public business information).
    summary: Mapped[str | None] = mapped_column(Text)
    observed_signals: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)       # [{signal, source_id}]
    recommendations: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)       # [{product_key|consultation, reasons, kb_status}]
    confidence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="NEW")
    outreach_eligibility: Mapped[str] = mapped_column(String(24), nullable=False, default="NO_CONSENT")
    eligibility_note: Mapped[str | None] = mapped_column(String(300))
    lead_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="SET NULL"))
    first_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("mia_research_runs.id", ondelete="SET NULL"))
    researched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class MiaResearchSource(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "mia_research_sources"
    __table_args__ = (
        CheckConstraint(_in("source_type", SOURCE_TYPES), name="source_type"),
        Index("ix_mia_research_sources_company", "company_id"),
        Index("uq_mia_research_sources_company_url", "company_id", "url", unique=True),
    )
    company_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("mia_research_companies.id", ondelete="CASCADE"), nullable=False)
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    http_status: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)   # fetched OK and the company name appears on it
    excerpt: Mapped[str | None] = mapped_column(Text)                                  # <= 1000 chars of public business text


class MiaResearchContact(Base, UUIDPrimaryKeyMixin):
    """A published business contact point. Personal data encrypted; never implies consent."""
    __tablename__ = "mia_research_contacts"
    __table_args__ = (
        CheckConstraint(_in("kind", CONTACT_KINDS), name="kind"),
        Index("ix_mia_research_contacts_company", "company_id"),
        Index("uq_mia_research_contacts_company_email", "company_id", "email_hash", unique=True, postgresql_where=text("email_hash IS NOT NULL")),
    )
    company_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("mia_research_companies.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("mia_research_sources.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    role: Mapped[str | None] = mapped_column(String(128))
    name_enc: Mapped[str | None] = mapped_column(Text)
    email_enc: Mapped[str | None] = mapped_column(Text)
    email_hash: Mapped[str | None] = mapped_column(String(64))
    phone_enc: Mapped[str | None] = mapped_column(Text)
    phone_hash: Mapped[str | None] = mapped_column(String(64))
    is_personal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)   # a named person's own address/number
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class MiaAiUsage(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "mia_ai_usage"
    __table_args__ = (
        CheckConstraint(_in("outcome", AI_OUTCOMES), name="outcome"),
        Index("ix_mia_ai_usage_at", "at"),
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str | None] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
