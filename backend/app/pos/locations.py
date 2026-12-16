"""Multi-location POS helpers (migration 0058c).

One rule set, used by every till/order mutation:

* A location id from the client (body field or the till's ``X-Location-Id``
  header) is only ever a *hint*: it must belong to ``user.business_id`` (from
  the JWT) and be active, or the request is refused (404 LOCATION_NOT_FOUND).
* A business with no ``business_locations`` rows is a single-location tenant:
  location ids are ignored entirely and behaviour is exactly as before 0058c.
* A request that claims no location takes the exact pre-0058c code path.
* A STAFF user may only mutate an order of the location their till is bound
  to (the header). OWNER / MANAGER may act across locations. A located order
  mutated by STAFF without a header is refused too, so an old or tampered
  client cannot bypass the check by omitting it.
"""
from __future__ import annotations

import uuid

from fastapi import Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.errors import AppError
from shared.models.location import BusinessLocation

CROSS_LOCATION_ROLES = ("OWNER", "MANAGER")
MAX_CUSTOM_UNIT_PRICE_CENTS = 5_000_000  # R50,000 per unit: sane upper bound for a typed price
MAX_CUSTOM_QUANTITY = 999
REGISTER_NAME_MAX = 64


class PosLocationContext:
    """The till's claimed location/register, read from request headers."""

    def __init__(self, location_id: str | None, register_name: str | None):
        self.raw_location_id = (location_id or "").strip() or None
        name = (register_name or "").strip()
        self.register_name = name[:REGISTER_NAME_MAX] if name else None


def pos_location_context(
    x_location_id: str | None = Header(default=None, alias="X-Location-Id"),
    x_register_name: str | None = Header(default=None, alias="X-Register-Name"),
) -> PosLocationContext:
    return PosLocationContext(x_location_id, x_register_name)


def _ctx(ctx) -> "PosLocationContext | None":
    # Direct (non-FastAPI) callers may pass nothing or a Depends marker.
    return ctx if isinstance(ctx, PosLocationContext) else None


def _parse_uuid(raw: str | uuid.UUID | None) -> uuid.UUID | None:
    if raw is None or isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise AppError("LOCATION_NOT_FOUND", "Unknown location", 404)


async def business_has_locations(db: AsyncSession, business_id: uuid.UUID) -> bool:
    row = await db.execute(
        select(BusinessLocation.id).where(BusinessLocation.business_id == business_id).limit(1)
    )
    return isinstance(row.scalar_one_or_none(), uuid.UUID)


async def default_location_id(db: AsyncSession, business_id: uuid.UUID) -> uuid.UUID | None:
    """The location that owns legacy (NULL location) stock: lowest sort_order, then name."""
    row = await db.execute(
        select(BusinessLocation.id)
        .where(BusinessLocation.business_id == business_id)
        .order_by(BusinessLocation.sort_order, BusinessLocation.name, BusinessLocation.id)
        .limit(1)
    )
    return row.scalar_one_or_none()


async def validate_location(
    db: AsyncSession, business_id: uuid.UUID, location_id: str | uuid.UUID | None,
    *, require_active: bool = True,
) -> BusinessLocation | None:
    """Return the tenant's location for this id, or raise 404. None in -> None out."""
    loc_id = _parse_uuid(location_id)
    if loc_id is None:
        return None
    row = await db.execute(
        select(BusinessLocation).where(
            BusinessLocation.id == loc_id,
            BusinessLocation.business_id == business_id,
        )
    )
    loc = row.scalar_one_or_none()
    if loc is None or (require_active and not loc.is_active):
        raise AppError("LOCATION_NOT_FOUND", "Unknown location", 404)
    return loc


async def resolve_sale_location(
    db: AsyncSession, business_id: uuid.UUID, body_location_id, ctx: PosLocationContext | None,
) -> uuid.UUID | None:
    """Location a new till sale belongs to.

    Single-location tenant -> None (unchanged). Multi-location tenant -> the
    body's location_id, else the header; one of them is required, and when
    both are given they must agree.
    """
    ctx = _ctx(ctx)
    header_id = _parse_uuid(ctx.raw_location_id) if ctx else None
    body_id = _parse_uuid(body_location_id)
    if body_id is None and header_id is None:
        # No location claimed: the pre-0058c path, with no extra query. An
        # old till build at a multi-location tenant therefore records an
        # unlocated sale (stock = default location) - documented risk.
        return None
    if not await business_has_locations(db, business_id):
        return None
    if body_id and header_id and body_id != header_id:
        raise AppError("LOCATION_MISMATCH", "The sale's location does not match this till's location", 403)
    chosen = body_id or header_id
    loc = await validate_location(db, business_id, chosen)
    return loc.id


async def assert_can_mutate_order_location(
    db: AsyncSession, user, order_location_id: uuid.UUID | None, ctx: PosLocationContext | None,
) -> None:
    """Refuse a STAFF mutation of another location's order (403 LOCATION_MISMATCH)."""
    ctx = _ctx(ctx)
    if order_location_id is None or user.role in CROSS_LOCATION_ROLES:
        return
    header_id = _parse_uuid(ctx.raw_location_id) if ctx else None
    if header_id == order_location_id:
        return
    loc = await validate_location(db, user.business_id, order_location_id, require_active=False)
    raise AppError(
        "LOCATION_MISMATCH",
        f"This order belongs to {loc.name if loc else 'another location'}. Ask a manager.",
        403,
        details={"location_id": str(order_location_id), "location_name": loc.name if loc else None},
    )
