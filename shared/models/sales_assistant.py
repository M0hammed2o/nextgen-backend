"""
NextGen Intelligence internal AI sales assistant ("Mia") - CRM, consent,
suppression, campaigns, calls, appointments, prepared messages, settings.

Platform-plane data, like ai_email_leads: these rows describe NextGen's own
prospects, never a restaurant tenant's customers, so there is deliberately NO
business_id on any table here and every route that touches them is gated by
require_super_admin (docs/SALES_ASSISTANT.md, DECISIONS.md DECISION-0069).

Safety properties enforced by the schema itself, not only by application code:
- `sales_campaigns.mode` and `sales_calls.mode` are CHECK-limited to
  SIMULATION. A live campaign cannot even be stored until a reviewed migration
  widens the constraint (pilot plan, docs/SALES_ASSISTANT_PILOT_PLAN.md).
- `uq_sales_calls_active_lead` (partial unique index) allows at most ONE call
  in DIALING/IN_PROGRESS per lead, so two workers cannot ring the same lead.
- `sales_suppressions` keeps only a keyed hash of the number, and is never
  deleted when a lead is erased, so an opt-out outlives the lead's data.

Personal data at rest: phone, e-mail, contact name, notes and transcripts are
stored Fernet-encrypted (backend.app.core.crypto, "enc1:" prefix). Dedup and
suppression look-ups use a keyed HMAC (`phone_hash`), never the plaintext.
"""
from __future__ import annotations

import uuid
from datetime import datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

# ── Vocabularies (kept here so the model, the migration and the API agree) ──

LEAD_STATUSES = (
    "NEW",
    "CONTACT_PERMITTED",
    "CONTACT_NOT_PERMITTED",
    "ATTEMPTED",
    "NO_ANSWER",
    "VOICEMAIL",
    "REQUESTED_CALLBACK",
    "INTERESTED",
    "DEMO_REQUESTED",
    "DEMO_CONFIRMED",
    "NOT_INTERESTED",
    "CUSTOMER",
    "DO_NOT_CONTACT",
)
PRODUCT_KEYS = ("POS", "PROPERTY", "CONSTRUCTION", "FLEET", "INVENTORY")
LEAD_SOURCES = (
    "MANUAL",
    "CSV_IMPORT",
    "INBOUND_ENQUIRY",
    "REFERRAL",
    "EXISTING_CUSTOMER",
    "EVENT",
    "SYNTHETIC",
    "PUBLIC_RESEARCH",     # promoted from mia_research_companies (0058g); public data, never consent by itself
)
INTEREST_LEVELS = ("UNKNOWN", "NONE", "LOW", "MEDIUM", "HIGH")
CONSENT_CHANNELS = ("VOICE_CALL", "WHATSAPP", "EMAIL", "SMS")
CONSENT_BASES = ("EXPRESS_CONSENT", "EXISTING_CUSTOMER")
CONSENT_STATUSES = ("GRANTED", "WITHDRAWN")
CONSENT_EVIDENCE_TYPES = (
    "WEB_FORM",
    "EMAIL",
    "SIGNED_FORM",
    "RECORDED_CALL",
    "WHATSAPP_MESSAGE",
    "CUSTOMER_CONTRACT",
    "OTHER",
)
SUPPRESSION_REASONS = (
    "OPT_OUT_ON_CALL",
    "OPT_OUT_REQUEST",
    "WRONG_NUMBER",
    "COMPLAINT",
    "MANUAL",
    "ERASURE_REQUEST",
    "REFUSED_ON_CALL",     # "not interested": a refusal kept so the person is never called again (Guidance Note 7.3.5)
    "NCC_REGISTRY",        # imported from a National Consumer Commission opt-out registry file (file upload only)
    "HARD_BOUNCE",         # e-mail permanently undeliverable (5.x.x delivery report); never e-mailed again (0058f)
)
CAMPAIGN_STATUSES = ("DRAFT", "ACTIVE", "PAUSED", "COMPLETED", "CANCELLED")
CAMPAIGN_LEAD_STATUSES = ("QUEUED", "DONE", "SKIPPED_INELIGIBLE", "REMOVED",
                          # e-mail campaigns (0058g): a reply, unsubscribe or bounce suspends the sequence for that lead
                          "REPLIED", "UNSUBSCRIBED", "BOUNCED", "SUSPENDED")
CAMPAIGN_CHANNELS = ("CALL", "EMAIL")
CALL_STATUSES = ("DIALING", "IN_PROGRESS", "COMPLETED", "FAILED", "BLOCKED")
CALL_OUTCOMES = (
    "DEMO_CONFIRMED",
    "DEMO_REQUESTED",
    "INTERESTED",
    "CALLBACK_REQUESTED",
    "HANDOVER_REQUESTED",
    "NOT_INTERESTED",
    "OPTED_OUT",
    "WRONG_NUMBER",
    "GATEKEEPER_NO_ACCESS",
    "NO_ANSWER",
    "BUSY",
    "VOICEMAIL",
    "DISCONNECTED",
    "UNCLEAR",
    "PROVIDER_ERROR",
    "BLOCKED_INELIGIBLE",
    "BLOCKED_CAP",
    "BLOCKED_STOPPED",
)
REVIEW_STATUSES = ("NONE", "FLAGGED", "UPHELD", "CORRECTED")
APPOINTMENT_STATUSES = ("PENDING_REQUEST", "CONFIRMED", "CANCELLED", "RESCHEDULED", "COMPLETED", "NO_SHOW")
MEETING_FORMATS = ("VIDEO", "PHONE", "IN_PERSON")
CONTACT_METHODS = ("EMAIL", "WHATSAPP", "PHONE")
CALENDAR_PROVIDERS = ("NONE", "MOCK", "GOOGLE", "MICROSOFT")
MESSAGE_STATUSES = ("DRAFT", "BLOCKED_NOT_AUTHORISED", "VOIDED")   # VOIDED: superseded / opted out
MESSAGE_PURPOSES = ("CONFIRMATION", "REMINDER", "RESCHEDULE", "CANCELLATION", "FOLLOW_UP")
# Qualification and consultant hand-off (migration 0088, docs/SALES_ASSISTANT.md section 8)
HANDOFF_STATUSES = ("NONE", "READY", "CLAIMED", "COMPLETED")
FIT_BANDS = ("HOT", "WARM", "COLD", "DISQUALIFIED")
TIMELINE_BUCKETS = ("UNKNOWN", "IMMEDIATE", "SHORT", "LONG")
QUALIFICATION_SOURCES = ("CALL", "MANUAL")
LEAD_NOTE_KINDS = ("NOTE", "ACTIVITY")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


class SalesLead(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "sales_leads"
    __table_args__ = (
        CheckConstraint(_in("status", LEAD_STATUSES), name="status"),
        CheckConstraint(_in("source", LEAD_SOURCES), name="source"),
        CheckConstraint(_in("interest_level", INTEREST_LEVELS), name="interest"),
        # Dedup: one lead per telephone number (keyed hash), when a number is known.
        Index("uq_sales_leads_phone_hash", "phone_hash", unique=True,
              postgresql_where=text("phone_hash IS NOT NULL")),
        Index("ix_sales_leads_status", "status"),
        Index("ix_sales_leads_business_name_key", "business_name_key"),
        CheckConstraint(_in("handoff_status", HANDOFF_STATUSES), name="handoff_status"),
        CheckConstraint(f"fit_band IS NULL OR {_in('fit_band', FIT_BANDS)}", name="fit_band"),
        CheckConstraint("fit_score IS NULL OR fit_score BETWEEN 0 AND 100", name="fit_score"),
        # is_synthetic is decided by the server, never by a client: the only synthetic leads are SYNTHETIC-source ones
        # (the simulation seeding path), and a SYNTHETIC-source lead is always synthetic.
        CheckConstraint("is_synthetic = (source = 'SYNTHETIC')", name="synthetic_source"),
        Index("ix_sales_leads_handoff_status", "handoff_status", postgresql_where=text("handoff_status <> 'NONE'")),
        Index("ix_sales_leads_assigned_admin_user_id", "assigned_admin_user_id"),
        # E-mail de-dupe, like the telephone number: one lead per e-mail address (keyed hash).
        Index("uq_sales_leads_email_hash", "email_hash", unique=True, postgresql_where=text("email_hash IS NOT NULL")),
    )

    business_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # lower-cased, punctuation- and suffix-stripped name; dedup by business.
    business_name_key: Mapped[str] = mapped_column(String(255), nullable=False)
    industry: Mapped[str | None] = mapped_column(String(64), nullable=True)
    city: Mapped[str | None] = mapped_column(String(128), nullable=True)
    area: Mapped[str | None] = mapped_column(String(128), nullable=True)
    website: Mapped[str | None] = mapped_column(String(512), nullable=True)

    phone_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    phone_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    phone_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    # Which lookup key made phone_hash / email_hash (settings SALES_LOOKUP_HMAC_KEY_ID). Re-hash procedure:
    # docs/SALES_ASSISTANT_COMPLIANCE.md section 7 and scripts/sales_rehash_lookup_hashes.py.
    hmac_key_id: Mapped[str] = mapped_column(String(32), nullable=False, default="v1", server_default="v1")
    email_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    contact_name_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    contact_position: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # How the contact person's details were lawfully obtained (free text, ENCRYPTED, required
    # when a contact name is stored - enforced in the service layer).
    contact_provenance_enc: Mapped[str | None] = mapped_column(Text, nullable=True)

    products_of_interest: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="MANUAL")
    source_detail_enc: Mapped[str | None] = mapped_column(Text, nullable=True)     # free text, encrypted

    status: Mapped[str] = mapped_column(String(32), nullable=False, default="NEW")
    interest_level: Mapped[str] = mapped_column(String(16), nullable=False, default="UNKNOWN")
    demo_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    preferred_meeting_time: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assigned_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    next_action: Mapped[str | None] = mapped_column(String(255), nullable=True)
    next_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    follow_up_status: Mapped[str | None] = mapped_column(String(64), nullable=True)

    do_not_contact: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    do_not_contact_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    do_not_contact_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    notes_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    call_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_call_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Fit score (qualification.score_fit, criteria version below) and the consultant hand-off queue.
    fit_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fit_band: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fit_reasons: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    fit_criteria_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fit_scored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    handoff_status: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE", server_default="NONE")
    handoff_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    handoff_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    handoff_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )

    # Synthetic test data. SIMULATION campaigns may only ever dial these, so a
    # simulated call can never write a fake outcome onto a real prospect.
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )


class SalesConsentRecord(Base, UUIDPrimaryKeyMixin):
    """Lawful-basis evidence for contacting a lead on one channel.
    A record only counts for eligibility when GRANTED, verified by an admin,
    and not past expires_at (backend.app.sales... compliance.check_eligibility)."""
    __tablename__ = "sales_consent_records"
    __table_args__ = (
        CheckConstraint(_in("channel", CONSENT_CHANNELS), name="channel"),
        CheckConstraint(_in("basis", CONSENT_BASES), name="basis"),
        CheckConstraint(_in("status", CONSENT_STATUSES), name="status"),
        CheckConstraint(_in("evidence_type", CONSENT_EVIDENCE_TYPES), name="evidence_type"),
        CheckConstraint("evidence_reference_enc IS NOT NULL", name="evidence_present"),
        # Four-eyes: whoever recorded a consent cannot be the one who verified it.
        CheckConstraint("verified_by_admin_user_id IS NULL OR recorded_by_admin_user_id IS NULL "
                        "OR verified_by_admin_user_id <> recorded_by_admin_user_id", name="four_eyes"),
        # Every consent expires, within the maximum (compliance.MAX_CONSENT_DAYS = 365; 366 here for DST slack).
        CheckConstraint("expires_at IS NOT NULL AND expires_at > obtained_at "
                        "AND expires_at <= obtained_at + interval '366 days'", name="expiry_window"),
        Index("ix_sales_consent_records_lead_channel", "lead_id", "channel"),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    basis: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="GRANTED")
    evidence_type: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_reference_enc: Mapped[str | None] = mapped_column(Text, nullable=True)   # encrypted; never NULL (CHECK evidence_present)
    evidence_note_enc: Mapped[str | None] = mapped_column(Text, nullable=True)        # encrypted
    obtained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recorded_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    verified_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawn_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SalesSuppression(Base, UUIDPrimaryKeyMixin):
    """Do-not-contact list. Holds only keyed hashes, never the number itself,
    and survives the erasure of the lead it came from."""
    __tablename__ = "sales_suppressions"
    __table_args__ = (
        CheckConstraint(_in("reason", SUPPRESSION_REASONS), name="reason"),
        CheckConstraint("phone_hash IS NOT NULL OR email_hash IS NOT NULL", name="has_key"),
        Index("uq_sales_suppressions_phone_hash", "phone_hash", unique=True,
              postgresql_where=text("phone_hash IS NOT NULL")),
        Index("uq_sales_suppressions_email_hash", "email_hash", unique=True,
              postgresql_where=text("email_hash IS NOT NULL")),
    )

    phone_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    email_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    hmac_key_id: Mapped[str] = mapped_column(String(32), nullable=False, default="v1", server_default="v1")
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_call_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SalesCampaign(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "sales_campaigns"
    __table_args__ = (
        CheckConstraint(_in("status", CAMPAIGN_STATUSES), name="status"),
        # Widening this needs a reviewed migration plus the pilot sign-off.
        # 0058h: LIVE only for an EMAIL campaign with a recorded authorisation of the exact copy (campaign_mail.py).
        CheckConstraint("mode = 'SIMULATION' OR (mode = 'LIVE' AND channel = 'EMAIL' AND live_authorised_by_admin_user_id IS NOT NULL "
                        "AND live_authorised_at IS NOT NULL AND live_copy_sha256 IS NOT NULL)", name="mode_gate"),
        CheckConstraint("max_attempts_per_lead BETWEEN 1 AND 3", name="attempts_range"),
        CheckConstraint("min_hours_between_attempts >= 24", name="min_gap"),
        CheckConstraint("budget_cap_cents >= 0", name="budget_nonneg"),
        CheckConstraint(_in("channel", CAMPAIGN_CHANNELS), name="channel"),
        CheckConstraint("max_follow_ups BETWEEN 0 AND 2", name="follow_ups"),
        CheckConstraint("follow_up_days BETWEEN 2 AND 30", name="follow_up_days"),
        CheckConstraint("daily_send_cap BETWEEN 0 AND 500", name="daily_send_cap"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    product_focus: Mapped[str | None] = mapped_column(String(32), nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="SIMULATION")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    max_attempts_per_lead: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    min_hours_between_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=72)
    daily_call_cap: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    budget_cap_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=50000)
    spent_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    paused_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    # E-mail campaigns (0058g). mode stays SIMULATION-only (constraint above) until the owner authorises live sends.
    channel: Mapped[str] = mapped_column(String(8), nullable=False, default="CALL", server_default="CALL")
    audience: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    sector: Mapped[str | None] = mapped_column(String(40), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(200), nullable=True)
    intro: Mapped[str | None] = mapped_column(Text, nullable=True)            # owner-written opening, guard-checked
    max_follow_ups: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    follow_up_days: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    daily_send_cap: Mapped[int] = mapped_column(Integer, nullable=False, default=25, server_default="25")
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    live_authorised_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    live_authorised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    live_copy_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


class SalesCampaignLead(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "sales_campaign_leads"
    __table_args__ = (
        CheckConstraint(_in("status", CAMPAIGN_LEAD_STATUSES), name="status"),
        Index("uq_sales_campaign_leads_campaign_lead", "campaign_id", "lead_id", unique=True),
    )

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="CASCADE"), nullable=False
    )
    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="QUEUED")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_eligibility_codes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # E-mail sequence state (0058g)
    stage: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")   # e-mails sent so far
    next_send_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    thread_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    suspended_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SalesCall(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "sales_calls"
    __table_args__ = (
        # 0058h: LIVE only for an EMAIL campaign with a recorded authorisation of the exact copy (campaign_mail.py).
        CheckConstraint("mode = 'SIMULATION' OR (mode = 'LIVE' AND channel = 'EMAIL' AND live_authorised_by_admin_user_id IS NOT NULL "
                        "AND live_authorised_at IS NOT NULL AND live_copy_sha256 IS NOT NULL)", name="mode_gate"),
        CheckConstraint(_in("status", CALL_STATUSES), name="status"),
        CheckConstraint(f"outcome IS NULL OR {_in('outcome', CALL_OUTCOMES)}", name="outcome"),
        CheckConstraint(_in("review_status", REVIEW_STATUSES), name="review_status"),
        CheckConstraint(_in("cost_basis", ("ESTIMATED", "MEASURED")), name="cost_basis"),
        # At most one live (dialing / in-progress) call per lead.
        Index("uq_sales_calls_active_lead", "lead_id", unique=True,
              postgresql_where=text("status IN ('DIALING', 'IN_PROGRESS')")),
        Index("ix_sales_calls_lead_id", "lead_id"),
        Index("ix_sales_calls_campaign_id", "campaign_id"),
        Index("ix_sales_calls_started_at", "started_at"),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="SET NULL"), nullable=True
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="SIMULATION")
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="mock")
    provider_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DIALING")
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    answered_by: Mapped[str | None] = mapped_column(String(16), nullable=True)  # HUMAN | MACHINE | NONE
    detected_product: Mapped[str | None] = mapped_column(String(32), nullable=True)
    blocked_codes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    billable_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Cost, in micro-rand (R1 = 1,000,000) per component, so cents rounding
    # never hides sub-cent STT/TTS/LLM costs. cost_basis says whether these
    # are rate-card estimates or provider-invoiced measurements.
    cost_telephony_micro: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_stt_micro: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_llm_micro: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_tts_micro: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_total_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_basis: Mapped[str] = mapped_column(String(16), nullable=False, default="ESTIMATED")
    cost_profile: Mapped[str | None] = mapped_column(String(64), nullable=True)
    usage_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    ai_disclosed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    recording_disclosed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    recording_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript_purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    transcript_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    guard_violations: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    review_status: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE")
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_note_enc: Mapped[str | None] = mapped_column(Text, nullable=True)     # encrypted
    original_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reviewed_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    initiated_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )


class SalesAppointment(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "sales_appointments"
    __table_args__ = (
        CheckConstraint(_in("status", APPOINTMENT_STATUSES), name="status"),
        CheckConstraint(_in("meeting_format", MEETING_FORMATS), name="format"),
        CheckConstraint(f"contact_method IS NULL OR {_in('contact_method', CONTACT_METHODS)}",
                        name="contact_method"),
        CheckConstraint(_in("calendar_provider", CALENDAR_PROVIDERS), name="calendar"),
        CheckConstraint("end_at > start_at", name="positive_span"),
        # CONFIRMED needs a calendar event that actually exists.
        CheckConstraint("status <> 'CONFIRMED' OR calendar_event_id IS NOT NULL",
                        name="confirmed_has_event"),
        Index("ix_sales_appointments_rep_start", "assigned_admin_user_id", "start_at"),
        Index("ix_sales_appointments_lead_id", "lead_id"),
        # All slot arithmetic (hours, holidays, "Tuesday at ten") is South African time. The column records the zone
        # honestly and is pinned to it: widening it means reviewing calendar.slot_reason first.
        CheckConstraint("timezone = 'Africa/Johannesburg'", name="timezone_sast"),
        # Backstop to the per-rep advisory lock: one rep can never hold two overlapping live bookings (unassigned
        # bookings share one pseudo-rep). Needs the btree_gist extension: migration 0088 installs it where the database
        # allows and otherwise leaves the advisory lock as the only guard (docs/SALES_ASSISTANT.md section 9).
        ExcludeConstraint(
            (text("coalesce(assigned_admin_user_id, '00000000-0000-0000-0000-000000000000'::uuid)"), "="),
            (text("tstzrange(start_at, end_at, '[)')"), "&&"),
            using="gist", where=text("status IN ('PENDING_REQUEST', 'CONFIRMED')"), name="ex_sales_appointments_rep_no_overlap",
        ),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_calls.id", ondelete="SET NULL"), nullable=True
    )
    demo_type: Mapped[str] = mapped_column(String(32), nullable=False)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Africa/Johannesburg")
    meeting_format: Mapped[str] = mapped_column(String(16), nullable=False, default="VIDEO")
    contact_method: Mapped[str | None] = mapped_column(String(16), nullable=True)
    assigned_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING_REQUEST")
    calendar_provider: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE")
    calendar_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rescheduled_from_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_appointments.id", ondelete="SET NULL"), nullable=True
    )
    reminder_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes_enc: Mapped[str | None] = mapped_column(Text, nullable=True)           # encrypted


class SalesRepWorkingHours(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A rep's demo hours for one weekday (0 = Monday ... 5 = Saturday, SAST). A rep with NO rows works the default:
    Monday-Friday 09:00-17:00. A rep with rows works exactly those days and hours. Public holidays always block."""
    __tablename__ = "sales_rep_working_hours"
    __table_args__ = (
        UniqueConstraint("admin_user_id", "weekday", name="uq_sales_rep_working_hours_admin_weekday"),
        CheckConstraint("weekday BETWEEN 0 AND 5", name="weekday"),
        CheckConstraint("start_time < end_time", name="span"),
        CheckConstraint("start_time >= time '06:00' AND end_time <= time '20:00'", name="bounds"),
    )

    admin_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False
    )
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)


class SalesCalendarBlock(Base, UUIDPrimaryKeyMixin):
    """Busy time on the MOCK calendar (development / simulation only)."""
    __tablename__ = "sales_calendar_blocks"
    __table_args__ = (
        CheckConstraint("end_at > start_at", name="positive_span"),
        Index("ix_sales_calendar_blocks_rep_start", "admin_user_id", "start_at"),
    )

    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=True
    )
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SalesPreparedMessage(Base, UUIDPrimaryKeyMixin):
    """A confirmation / reminder / follow-up PREPARED for a person to review.
    There is no send path in the code base: no status means "sent"."""
    __tablename__ = "sales_prepared_messages"
    __table_args__ = (
        CheckConstraint(_in("status", MESSAGE_STATUSES), name="status"),
        CheckConstraint(_in("purpose", MESSAGE_PURPOSES), name="purpose"),
        CheckConstraint(_in("channel", CONSENT_CHANNELS), name="channel"),
        Index("ix_sales_prepared_messages_lead_id", "lead_id"),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_appointments.id", ondelete="CASCADE"), nullable=True
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="DRAFT")
    block_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SalesQualification(Base, UUIDPrimaryKeyMixin):
    """Structured discovery facts about a lead, captured per call (source CALL) or typed in by a
    consultant (source MANUAL). Append-only; the lead's current picture is the merge of its rows,
    newest non-empty value winning (qualification.merge_qualification). Every free-text field is
    Fernet-encrypted, like the transcript it was taken from. Rows go with the lead on erasure."""
    __tablename__ = "sales_qualifications"
    __table_args__ = (
        CheckConstraint(_in("source", QUALIFICATION_SOURCES), name="source"),
        CheckConstraint(_in("timeline_bucket", TIMELINE_BUCKETS), name="timeline_bucket"),
        CheckConstraint(f"product IS NULL OR {_in('product', PRODUCT_KEYS)}", name="product"),
        CheckConstraint("current_system_flag IS NULL OR current_system_flag IN ('CAPTURED', 'REPLACEABLE')", name="current_system_flag"),
        Index("ix_sales_qualifications_lead_id", "lead_id", "created_at"),
        Index("uq_sales_qualifications_call_id", "call_id", unique=True, postgresql_where=text("call_id IS NOT NULL")),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_calls.id", ondelete="CASCADE"), nullable=True
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="CALL")
    product: Mapped[str | None] = mapped_column(String(32), nullable=True)
    business_type_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    business_description_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_system_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    problems_enc: Mapped[str | None] = mapped_column(Text, nullable=True)          # encrypted JSON list of strings
    open_questions_enc: Mapped[str | None] = mapped_column(Text, nullable=True)    # encrypted JSON list of strings
    timeline_text_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_maker: Mapped[bool | None] = mapped_column(Boolean, nullable=True)    # None = not established
    timeline_bucket: Mapped[str] = mapped_column(String(16), nullable=False, default="UNKNOWN", server_default="UNKNOWN")
    # Structured facts that SURVIVE the retention redaction of call-derived free text (so the fit score stays explainable):
    # how many problems were stated, whether a current system was captured (and whether it is a replaceable one), whether the
    # business type was known. No personal data in any of them.
    problems_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    current_system_flag: Mapped[str | None] = mapped_column(String(16), nullable=True)
    business_type_known: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Fields a consultant explicitly CLEARED in this manual entry (sent as null / "" / []): the merge resets them before applying
    # the row, so "not established" can be set again (decision_maker, product, timeline ...).
    cleared: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    # Set when the free text of a call-derived row was purged on the transcript retention schedule (purge_expired).
    redacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SalesLeadNote(Base, UUIDPrimaryKeyMixin):
    """Notes and activity timeline for a lead. APPEND-ONLY: a database trigger refuses UPDATE and any
    stand-alone DELETE (only a lead's erasure removes its rows, by cascade). Author and time are recorded;
    a note's free text is Fernet-encrypted. ACTIVITY rows carry ids/codes in `meta`, never personal data."""
    __tablename__ = "sales_lead_notes"
    __table_args__ = (
        CheckConstraint(_in("kind", LEAD_NOTE_KINDS), name="kind"),
        CheckConstraint("kind <> 'NOTE' OR body_enc IS NOT NULL", name="note_has_body"),
        Index("ix_sales_lead_notes_lead_id", "lead_id", "created_at"),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    body_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    author_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class SalesSettings(Base, TimestampMixin):
    """Singleton (id = 1). Emergency stop, calling window, caps, retention."""
    __tablename__ = "sales_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("max_call_seconds BETWEEN 60 AND 900", name="call_len"),
        CheckConstraint("transcript_retention_days BETWEEN 1 AND 365", name="transcript_ret"),
        CheckConstraint("unconsented_lead_retention_days BETWEEN 30 AND 730",
                        name="lead_ret"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    emergency_stop: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    emergency_stop_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    emergency_stop_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    emergency_stop_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Calling window. Validated so it can only NARROW the statutory window
    # (backend.app.sales.compliance.LEGAL_WINDOW); never widen it.
    calling_window: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    public_holidays: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    daily_call_cap: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    monthly_budget_cap_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=100000)
    max_call_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=480)
    transcript_retention_days: Mapped[int] = mapped_column(Integer, nullable=False, default=90)
    unconsented_lead_retention_days: Mapped[int] = mapped_column(Integer, nullable=False, default=365)
    recording_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    leave_voicemail: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    follow_up_rules: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    cost_profile: Mapped[str] = mapped_column(String(64), nullable=False, default="twilio_deepgram_azure_mini")
