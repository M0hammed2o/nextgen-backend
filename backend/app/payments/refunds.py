"""Refund ledger helpers (migration 0058g, table ``order_refunds``).

The ledger is the single source of truth for "how much of this order is already refunded or
reserved": IN_FLIGHT (a provider call is being made / its outcome is unknown), COMPLETED and
PENDING provider refunds, and accounting-only EXTERNAL refunds all count. FAILED and
MANUAL_REQUIRED provider attempts moved no money and do not.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.order_refund import ACTIVE_REFUND_STATUSES, OrderRefund


async def active_refunded_cents(db: AsyncSession, business_id: uuid.UUID, order_id: uuid.UUID) -> int:
    v = (await db.execute(
        select(func.coalesce(func.sum(OrderRefund.amount_cents), 0)).where(
            OrderRefund.business_id == business_id, OrderRefund.order_id == order_id,
            OrderRefund.status.in_(ACTIVE_REFUND_STATUSES))
    )).scalar_one_or_none()
    return int(v or 0)


async def refund_by_key(db: AsyncSession, business_id: uuid.UUID, key: str) -> OrderRefund | None:
    return (await db.execute(select(OrderRefund).where(
        OrderRefund.business_id == business_id, OrderRefund.idempotency_key == key
    ))).scalar_one_or_none()


async def external_cash_refunds_cents(db: AsyncSession, business_id: uuid.UUID, till_session_id: uuid.UUID) -> int:
    """Cash paid out of THIS register for externally recorded refunds. Card/EFT/other never touch a drawer."""
    v = (await db.execute(
        select(func.coalesce(func.sum(OrderRefund.amount_cents), 0)).where(
            OrderRefund.business_id == business_id, OrderRefund.kind == "EXTERNAL",
            OrderRefund.method == "CASH", OrderRefund.status == "COMPLETED",
            OrderRefund.till_session_id == till_session_id)
    )).scalar_one_or_none()
    return int(v or 0)
