"""
Mia email management (platform plane, no business_id, super-admin only).

Personal data is stored encrypted (Fernet, CREDENTIALS_ENCRYPTION_KEY, via admin_api.app.sales.identity.enc) with a
keyed lookup hash for addresses, the same standard as sales_leads. Message-IDs are stored in clear: they are
needed for threading and de-duplication and carry no personal data of their own.

Tables (migration 0058f_mia_email): RLS on, Supabase API roles revoked.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


CATEGORIES = (
    "SALES_ENQUIRY", "CONSULTATION_REQUEST", "MEETING_RESCHEDULE", "PRICING", "SUPPORT", "PARTNERSHIP", "LEGAL",
    "COMPLAINT", "UNSUBSCRIBE", "BOUNCE", "AUTO_REPLY", "SPAM", "OTHER",
)
THREAD_STATUSES = ("OPEN", "AWAITING_REVIEW", "ESCALATED", "WAITING_CUSTOMER", "CLOSED", "SUPPRESSED")
DIRECTIONS = ("IN", "OUT")
OUTBOX_KINDS = ("REPLY", "FOLLOW_UP", "FOUNDER_NOTIFICATION", "DAILY_SUMMARY", "CAMPAIGN", "REMINDER")
OUTBOX_STATUSES = ("DRAFT", "APPROVED", "SENT", "FAILED", "CANCELLED", "BOUNCED")
CONSULTATION_STATUSES = ("REQUESTED", "SLOTS_PROPOSED", "CONFIRMED", "DECLINED", "CANCELLED")


class MiaEmailThread(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "mia_email_threads"
    __table_args__ = (
        CheckConstraint(_in("status", THREAD_STATUSES), name="status"),
        CheckConstraint(f"category IS NULL OR {_in('category', CATEGORIES)}", name="category"),
        Index("ix_mia_email_threads_status_last", "status", "last_message_at"),
        Index("ix_mia_email_threads_counterpart_hash", "counterpart_email_hash"),
    )
    subject_enc: Mapped[str | None] = mapped_column(Text)
    counterpart_email_enc: Mapped[str] = mapped_column(Text, nullable=False)
    counterpart_email_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="SET NULL"))
    enquiry_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("marketing_enquiries.id", ondelete="SET NULL"))
    category: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="OPEN")
    escalation_reason: Mapped[str | None] = mapped_column(String(300))
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MiaEmailMessage(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "mia_email_messages"
    __table_args__ = (
        CheckConstraint(_in("direction", DIRECTIONS), name="direction"),
        CheckConstraint(f"classification IS NULL OR {_in('classification', CATEGORIES)}", name="classification"),
        Index("uq_mia_email_messages_message_id", "message_id", unique=True),
        Index("ix_mia_email_messages_thread", "thread_id", "received_at"),
    )
    thread_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("mia_email_threads.id", ondelete="CASCADE"), nullable=False)
    direction: Mapped[str] = mapped_column(String(3), nullable=False)
    message_id: Mapped[str] = mapped_column(String(998), nullable=False)
    in_reply_to: Mapped[str | None] = mapped_column(String(998))
    references: Mapped[list | None] = mapped_column(JSONB)
    from_enc: Mapped[str | None] = mapped_column(Text)
    subject_enc: Mapped[str | None] = mapped_column(Text)
    body_enc: Mapped[str | None] = mapped_column(Text)
    attachments: Mapped[list | None] = mapped_column(JSONB)           # name/type/size only; content is never stored or read
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    classification: Mapped[str | None] = mapped_column(String(32))
    confidence: Mapped[float | None] = mapped_column(Float)
    classifier: Mapped[str | None] = mapped_column(String(32))
    injection_flags: Mapped[list | None] = mapped_column(JSONB)
    is_auto_reply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    imap_uid: Mapped[int | None] = mapped_column(Integer)


class MiaEmailOutbox(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "mia_email_outbox"
    __table_args__ = (
        CheckConstraint(_in("kind", OUTBOX_KINDS), name="kind"),
        CheckConstraint(_in("status", OUTBOX_STATUSES), name="status"),
        CheckConstraint("status <> 'SENT' OR sent_at IS NOT NULL", name="sent_has_time"),
        CheckConstraint("status NOT IN ('APPROVED', 'SENT') OR NOT requires_approval OR approved_at IS NOT NULL",
                        name="approved_before_send"),
        Index("uq_mia_email_outbox_message_id", "message_id", unique=True),
        Index("ix_mia_email_outbox_due", "status", "next_attempt_at"),
        Index("ix_mia_email_outbox_thread", "thread_id"),
    )
    thread_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("mia_email_threads.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    to_enc: Mapped[str] = mapped_column(Text, nullable=False)
    to_hash: Mapped[str | None] = mapped_column(String(64))
    subject_enc: Mapped[str] = mapped_column(Text, nullable=False)
    body_enc: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str] = mapped_column(String(998), nullable=False)
    in_reply_to: Mapped[str | None] = mapped_column(String(998))
    references: Mapped[list | None] = mapped_column(JSONB)
    requires_approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    approved_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bounce_detail: Mapped[str | None] = mapped_column(String(300))
    guard_flags: Mapped[list | None] = mapped_column(JSONB)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class MiaConsultationRequest(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "mia_consultation_requests"
    __table_args__ = (
        CheckConstraint(_in("status", CONSULTATION_STATUSES), name="status"),
        Index("ix_mia_consultation_requests_status", "status"),
    )
    thread_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("mia_email_threads.id", ondelete="CASCADE"), nullable=False)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="REQUESTED")
    proposed_slots: Mapped[list | None] = mapped_column(JSONB)       # ISO datetimes, only from real free calendar slots
    confirmed_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    note_enc: Mapped[str | None] = mapped_column(Text)
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("sales_appointments.id", ondelete="SET NULL"))  # 0058h


class MiaMailboxState(Base):
    __tablename__ = "mia_mailbox_state"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    uidvalidity: Mapped[int | None] = mapped_column(Integer)
    last_uid: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_summary_date: Mapped[str | None] = mapped_column(String(10))      # YYYY-MM-DD (Africa/Johannesburg)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
