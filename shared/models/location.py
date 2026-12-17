"""Business locations (stalls/branches) and verified custom domains (migration 0058b).

A location is a place where one business takes orders: same catalogue, same
prices, same business_id. It carries only what differs per place today:
public slug, name, address label, online enabled/paused, hours and prep time.
Per-location stock (FRIDAY scope) can attach later through a
`location_id` column on the stock ledger; nothing here assumes it does not.

A custom domain maps a public hostname (e.g. aicha.africa) to one business.
Only rows with verified = true resolve; a platform admin inserts/verifies them.
"""

import uuid

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class BusinessLocation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "business_locations"
    __table_args__ = (
        UniqueConstraint("business_id", "slug"),
        CheckConstraint("prep_minutes IS NULL OR prep_minutes BETWEEN 1 AND 240", name="prep_minutes_range"),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    slug: Mapped[str] = mapped_column(String(48), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    address_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    online_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    online_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    hours: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="Same shape as business_hours. NULL = follow the business's online hours")
    prep_minutes: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="NULL = follow businesses.online_ordering_prep_minutes")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Migration 0058c. Stored only: the printing module reads printer_profile.
    printer_profile: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    qr_asset_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Migration 0058g. NULL = follow the business.
    online_payment_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    online_payment_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    support_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    support_whatsapp: Mapped[str | None] = mapped_column(String(32), nullable=True)
    support_email: Mapped[str | None] = mapped_column(String(255), nullable=True)


class BusinessDomain(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "business_domains"
    __table_args__ = (CheckConstraint("hostname = lower(hostname)", name="hostname_lower"),)

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    hostname: Mapped[str] = mapped_column(
        String(253), nullable=False, unique=True, comment="Lower-case, no scheme/port/trailing dot")
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
