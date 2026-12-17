"""
Till sessions — cash-up (open/close, variance reconciliation) for POS.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, UUIDPrimaryKeyMixin


class TillSession(Base, UUIDPrimaryKeyMixin):
    """
    One cash-up period for a business: opened with a starting float,
    closed with a counted cash amount and manager sign-off.

    Closing is a one-way transition — the app layer never updates a
    CLOSED session in place, so historical cash-up records can't be
    silently altered after the fact.

    At most one OPEN session per business — today's product invariant is
    "one till per business" (no per-terminal/drawer concept exists anywhere
    in this model, `_get_open_till`, or the staff/manager frontends), so a
    second open is a conflict, not a second drawer. Enforced in the DB via
    a partial unique index (migration 0032) — see BUG-0042 in KNOWN_BUGS.md.
    """
    __tablename__ = "till_sessions"

    __table_args__ = (
        # Migration 0058c narrowed uq_till_sessions_one_open_per_business (name kept):
        # a tenant without locations keeps exactly one OPEN session; a
        # multi-location tenant gets one OPEN session per (location, register).
        Index(
            "uq_till_sessions_one_open_per_business",
            "business_id",
            unique=True,
            postgresql_where=text("status = 'OPEN' AND location_id IS NULL"),
        ),
        Index(
            "uq_till_sessions_one_open_per_register",
            "business_id", "location_id", "register_name",
            unique=True,
            postgresql_where=text("status = 'OPEN' AND location_id IS NOT NULL"),
        ),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    opened_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False,
        comment="business_users.id — not FK-enforced, same pattern as Order.cancelled_by_user_id"
    )
    closed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True,
        comment="Manager/owner who signed off the close (require_owner_or_manager enforces this)"
    )

    location_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True,
    )
    register_name: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Main", server_default="Main",
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    closing_summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    opening_float_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_cash_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    counted_cash_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    variance_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status: Mapped[str] = mapped_column(
        String(16), default="OPEN", nullable=False, index=True,
        comment="OPEN / CLOSED"
    )

    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )

    def __repr__(self) -> str:
        return f"<TillSession {self.id} [{self.status}]>"


class TillCashMovement(Base, UUIDPrimaryKeyMixin):
    """Cash paid into / out of a drawer, or an audited manual drawer opening
    (migration 0058c). Append-only; DRAWER_OPEN always has amount 0."""
    __tablename__ = "till_cash_movements"
    __table_args__ = (
        CheckConstraint("kind IN ('CASH_IN','CASH_OUT','DRAWER_OPEN')", name="ck_till_cash_movements_kind"),
        UniqueConstraint("business_id", "idempotency_key",
                         name="uq_till_cash_movements_business_id_idempotency_key"),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False)
    till_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("till_sessions.id", ondelete="RESTRICT"), nullable=False, index=True)
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )


class TillSessionOperator(Base, UUIDPrimaryKeyMixin):
    """A STAFF user who explicitly JOINED an open register (migration 0058f).

    The server-side authorisation for STAFF is: locations of the OPEN registers
    they opened plus those they currently joined (left_at IS NULL). Never
    deleted by the app; leaving or closing the register sets ``left_at``."""
    __tablename__ = "till_session_operators"
    __table_args__ = (
        Index("uq_till_session_operators_one_active", "till_session_id", "user_id", unique=True,
              postgresql_where=text("left_at IS NULL")),
        Index("ix_till_session_operators_business_user_active", "business_id", "user_id",
              postgresql_where=text("left_at IS NULL")),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False)
    till_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("till_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
