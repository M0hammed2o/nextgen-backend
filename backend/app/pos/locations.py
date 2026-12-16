"""Multi-location POS helpers (migration 0058c).

One rule set, used by every till/order mutation:

* A location id from the client (body field or the till's ``X-Location-Id``
  header) is only ever a *hint*: it must belong to ``user.business_id`` (from
  the JWT) and be active, or the request is refused (404 LOCATION_NOT_FOUND).
* A business with no ``business_locations`` rows is a single-location tenant:
  location ids are ignored entirely and behaviour is exactly as before 0058c.
* A request that claims no location takes the exact pre-0058c code path.
* A STAFF user is bound SERVER-side: the location of the OPEN register(s)
  they opened (till_sessions.opened_by_user_id = JWT user) is authoritative.
  The header / body location is only a hint and can never move a STAFF user
  to another location (403 LOCATION_MISMATCH). A STAFF user with no open
  register of their own can bind (open a register) at the location they ask
  for, but cannot mutate a located order or register. OWNER / MANAGER may act
  across locations within their business.
"""
from __future__ import annotations

import uuid

from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.errors import AppError
from backend.app.core.rbac import get_current_user
from backend.app.db.session import get_db
from shared.models.location import BusinessLocation
from shared.models.till import TillSession

CROSS_LOCATION_ROLES = ("OWNER", "MANAGER")
MAX_CUSTOM_UNIT_PRICE_CENTS = 5_000_000  # R50,000 per unit: sane upper bound for a typed price
MAX_CUSTOM_QUANTITY = 999
MAX_CUSTOM_LINE_TOTAL_CENTS = 20_000_000  # R200,000 per custom line
MAX_POS_ORDER_SUBTOTAL_CENTS = 900_000_000  # R9m: far inside int32 even with fees/VAT
REGISTER_NAME_MAX = 64


class PosLocationContext:
    """The till's claimed location/register (request headers) plus, for STAFF,
    the server-side binding: locations of the user's own OPEN registers.

    ``bound_location_ids`` is None for direct (non-HTTP) callers and for
    OWNER/MANAGER (unrestricted); an HTTP request by STAFF always has a set
    (possibly empty) filled by the ``pos_location_context`` dependency.
    """

    def __init__(self, location_id: str | None, register_name: str | None,
                 bound_location_ids: frozenset | None = None):
        self.raw_location_id = (location_id or "").strip() or None
        name = (register_name or "").strip()
        self.register_name = name[:REGISTER_NAME_MAX] if name else None
        self.bound_location_ids = bound_location_ids


async def pos_location_context(
    x_location_id: str | None = Header(default=None, alias="X-Location-Id"),
    x_register_name: str | None = Header(default=None, alias="X-Register-Name"),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PosLocationContext:
    bound = None
    if _is_bound_role(user):
        bound = frozenset(await staff_bound_location_ids(db, user))
    return PosLocationContext(x_location_id, x_register_name, bound)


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


async def staff_bound_location_ids(db: AsyncSession, user) -> set[uuid.UUID]:
    """Locations of the user's own OPEN registers (server-side binding for STAFF)."""
    rows = await db.execute(
        select(TillSession.location_id).where(
            TillSession.business_id == user.business_id,
            TillSession.opened_by_user_id == user.user_id,
            TillSession.status == "OPEN",
            TillSession.location_id.is_not(None),
        )
    )
    return {r for r in rows.scalars().all() if isinstance(r, uuid.UUID)}


def _is_bound_role(user) -> bool:
    return user is not None and getattr(user, "role", None) not in CROSS_LOCATION_ROLES


async def resolve_sale_location(
    db: AsyncSession, business_id: uuid.UUID, body_location_id, ctx: PosLocationContext | None,
    user=None,
) -> uuid.UUID | None:
    """Location a new till sale belongs to.

    Single-location tenant -> None (unchanged). Multi-location tenant -> the
    body's location_id, else the header; one of them is required, and when
    both are given they must agree.
    """
    ctx = _ctx(ctx)
    header_id = _parse_uuid(ctx.raw_location_id) if ctx else None
    body_id = _parse_uuid(body_location_id)
    bound = ctx.bound_location_ids if ctx is not None else None
    if bound:  # STAFF with an own open register (non-empty implies the tenant has locations)
        # An unknown/foreign id is a 404 first (never a hint it exists);
        # then the claim may only name the location of the user's own register.
        for claimed in (body_id, header_id):
            if claimed is not None:
                await validate_location(db, business_id, claimed)
                if claimed not in bound:
                    raise AppError("LOCATION_MISMATCH", "This till is bound to another location", 403)
        if len(bound) == 1 and body_id is None and header_id is None:
            body_id = next(iter(bound))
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
    if order_location_id is None or user.role in CROSS_LOCATION_ROLES:
        return
    # Server-side: the location of the user's own open register, never the header.
    ctx = _ctx(ctx)
    bound = ctx.bound_location_ids if ctx is not None and ctx.bound_location_ids is not None \
        else await staff_bound_location_ids(db, user)
    if order_location_id in bound:
        return
    loc = await validate_location(db, user.business_id, order_location_id, require_active=False)
    raise AppError(
        "LOCATION_MISMATCH",
        f"This order belongs to {loc.name if loc else 'another location'}. Ask a manager.",
        403,
        details={"location_id": str(order_location_id), "location_name": loc.name if loc else None},
    )
