"""
Website contact enquiries (nextgenintelligence.co.za/contact) — NextGen's OWN inbound sales data.

Platform-internal: deliberately no business_id. These rows are NextGen Intelligence's prospects,
never a restaurant tenant's customers, and no business-plane route reads them. Mia (the sales
assistant) links to them later; nothing here depends on Mia.

Marketing consent is recorded separately from the enquiry itself (POPIA s69): asking a question is
not consent to direct marketing.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class MarketingEnquiry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "marketing_enquiries"
    __table_args__ = (
        CheckConstraint("ack_status IN ('pending','sent','failed')", name="ack_status"),
        CheckConstraint("notify_status IN ('pending','sent','failed')", name="notify_status"),
        CheckConstraint("marketing_consent = false OR marketing_consent_at IS NOT NULL", name="consent_timestamped"),
        Index(
            "ix_marketing_enquiries_email_due",
            "next_email_attempt_at",
            postgresql_where=text("ack_status = 'pending' OR notify_status = 'pending'"),
        ),
    )

    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    dedupe_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    company: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(254), nullable=False, index=True)
    phone: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    industry: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    topic: Mapped[str] = mapped_column(String(60), nullable=False)
    preferred_contact: Mapped[str] = mapped_column(String(10), nullable=False, default="")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    consultation_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    marketing_consent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    marketing_consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    marketing_consent_wording: Mapped[str] = mapped_column(String(300), nullable=False, default="")

    source: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    client_ip_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    user_agent: Mapped[str] = mapped_column(String(300), nullable=False, default="")

    # pending -> sent | failed (after max attempts). Without SMTP configured, rows stay pending.
    ack_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    notify_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    email_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_email_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_email_error: Mapped[str] = mapped_column(String(300), nullable=False, default="")


class MarketingEnquiryEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only audit trail for an enquiry (received, duplicate, ack_sent, notify_sent, email_failed…)."""

    __tablename__ = "marketing_enquiry_events"

    enquiry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("marketing_enquiries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    detail: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
