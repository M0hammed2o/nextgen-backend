"""Public online-ordering checkout record (migration 0058a).

One row per canonical ``orders`` row placed through the public storefront.
The order itself (items, pricing, status, payment, stock) lives in the
existing Order system; this row only carries what the public surface needs
and staff never see: the customer's idempotency key, a hash of the request
it was used with, and the high-entropy tracking token that is the ONLY
public lookup capability for the order.
"""

import uuid

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from shared.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class OnlineOrder(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "online_orders"
    __table_args__ = (
        UniqueConstraint("business_id", "idempotency_key"),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False, unique=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    tracking_token: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True,
        comment="Bearer capability for the public tracking page; never logged or shown to staff",
    )
