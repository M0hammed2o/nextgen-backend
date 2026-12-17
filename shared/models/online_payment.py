"""Online payment sessions for the public storefront (migration 0058g).

One ``online_payments`` row per payment session created for an order placed
through /v1/online with the "pay online" option. The order itself lives in
``orders`` (status PENDING_PAYMENT until verified paid). Nothing here holds card
data: only our reference, the provider's reference, amounts and state.

``online_payment_events`` is the webhook idempotency ledger: one row per
(provider, event_id), whatever the outcome, so a provider retrying a
notification can never be processed twice.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

ONLINE_PAYMENT_STATUSES = ("PENDING", "PAID", "FAILED", "CANCELLED", "EXPIRED")


class OnlinePayment(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "online_payments"
    __table_args__ = (
        CheckConstraint("status IN ('PENDING','PAID','FAILED','CANCELLED','EXPIRED')", name="status_valid"),
        CheckConstraint("amount_cents >= 0", name="amount_nonneg"),
        Index("ix_online_payments_pending_expiry", "expires_at", postgresql_where="status = 'PENDING'"),
        Index("ix_online_payments_business_created", "business_id", "created_at"),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, unique=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    reference: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, comment="Our unique merchant reference sent to the provider")
    provider_session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_reference: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="The provider's own transaction id (for reconciliation / refunds)")
    provider_status: Mapped[str | None] = mapped_column(
        String(32), nullable=True,
        comment="What the provider side last reported (SIMULATED: set by the hosted page); used by the status poll")
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="ZAR")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    flag_reason: Mapped[str | None] = mapped_column(
        String(48), nullable=True,
        comment="AMOUNT_MISMATCH | CURRENCY_MISMATCH | DUPLICATE_PAYMENT | PAID_AFTER_CLOSE: needs manual review")
    return_origin: Mapped[str] = mapped_column(String(255), nullable=False)
    redirect_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OnlinePaymentEvent(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "online_payment_events"
    __table_args__ = (UniqueConstraint("provider", "event_id", name="uq_online_payment_events_provider_event"),)

    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    business_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=True, index=True)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("online_payments.id", ondelete="CASCADE"), nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="WEBHOOK", comment="WEBHOOK | POLL")
    outcome: Mapped[str] = mapped_column(String(48), nullable=False)
    amount_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
