"""Refund ledger per order (migration 0058g).

``kind=PROVIDER``: a refund NextGen asked a payment provider to make. The row is
committed as IN_FLIGHT *before* the provider is called (the in-flight guard and
the idempotency record), then moved to COMPLETED / PENDING / FAILED /
MANUAL_REQUIRED. An unknown outcome (provider call raised) stays IN_FLIGHT and
counts against the refundable balance until a human resolves it.

``kind=EXTERNAL``: accounting-only record of a refund made OUTSIDE NextGen (the
provider's own dashboard, an EFT). It never calls a provider. Only
``method=CASH`` refunds, stamped with the register they were paid from
(``till_session_id``), affect that register's expected cash.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, UUIDPrimaryKeyMixin

ACTIVE_REFUND_STATUSES = ("IN_FLIGHT", "COMPLETED", "PENDING")


class OrderRefund(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "order_refunds"
    __table_args__ = (
        UniqueConstraint("business_id", "idempotency_key", name="uq_order_refunds_business_id_idempotency_key"),
        CheckConstraint("amount_cents > 0", name="amount_positive"),
        CheckConstraint("kind IN ('PROVIDER','EXTERNAL')", name="kind_valid"),
        CheckConstraint("status IN ('IN_FLIGHT','COMPLETED','PENDING','FAILED','MANUAL_REQUIRED')", name="status_valid"),
        CheckConstraint("method IS NULL OR method IN ('CASH','CARD','EFT','OTHER')", name="method_valid"),
        Index("ix_order_refunds_order", "business_id", "order_id"),
        Index("ix_order_refunds_till", "till_session_id", postgresql_where="till_session_id IS NOT NULL"),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    method: Mapped[str | None] = mapped_column(String(8), nullable=True, comment="EXTERNAL only")
    external_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    till_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("till_sessions.id", ondelete="SET NULL"), nullable=True,
        comment="EXTERNAL CASH only: the register the cash was paid out of")
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
