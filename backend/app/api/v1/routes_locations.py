"""Business-plane location list + per-location settings (migration 0058c).

Rows are still created by a platform admin (slug changes would orphan
printed QR codes). Owners/managers edit only operational settings here.
business_id always comes from the JWT.
"""
import uuid
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import get_settings
from backend.app.core.errors import NotFoundError
from backend.app.core.rbac import AuthUser, require_owner_or_manager, require_staff_or_above
from backend.app.db.session import get_db
from shared.models.audit import AuditEvent
from shared.enums import AuditScope
from shared.models.business import Business
from shared.models.location import BusinessLocation

router = APIRouter(prefix="/business/locations", tags=["locations"])
DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class DayHoursIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    open: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    close: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class PrinterProfileIn(BaseModel):
    """Stored only; the printing module reads it. Unknown keys are kept so
    the printing module can extend the shape without a backend change."""
    model_config = ConfigDict(extra="allow")
    printer_name: str | None = Field(default=None, max_length=120)
    connection: Literal["network", "usb", "bluetooth", "browser"] | None = None
    ip_address: str | None = Field(default=None, max_length=64)
    paper_width_mm: Literal[58, 80] | None = None
    auto_print_kitchen: bool | None = None


class LocationOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    address_label: str | None
    is_active: bool
    online_enabled: bool
    online_paused: bool
    hours: dict | None
    prep_minutes: int | None
    sort_order: int
    printer_profile: dict | None
    qr_asset_url: str | None
    public_url: str | None = None


class LocationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    address_label: str | None = Field(default=None, max_length=200)
    online_enabled: bool | None = None
    online_paused: bool | None = None
    hours: dict[str, DayHoursIn | None] | None = None
    use_business_hours: bool | None = None
    prep_minutes: int | None = Field(default=None, ge=1, le=240)
    clear_prep_minutes: bool | None = None
    printer_profile: PrinterProfileIn | None = None
    qr_asset_url: str | None = Field(default=None, max_length=500, pattern=r"^(https://|/).*")

    @field_validator("hours")
    @classmethod
    def _days(cls, v):
        if v is not None and any(k not in DAY_KEYS for k in v):
            raise ValueError("hours keys must be mon..sun")
        return v


def _out(loc: BusinessLocation, business: Business | None) -> LocationOut:
    base = (get_settings().ONLINE_ORDERING_PUBLIC_BASE_URL or "").rstrip("/")
    slug = business.slug if business else None
    public = f"{base}/{slug}/{loc.slug}" if base and slug else None
    return LocationOut(
        id=loc.id, slug=loc.slug, name=loc.name, address_label=loc.address_label,
        is_active=loc.is_active, online_enabled=loc.online_enabled, online_paused=loc.online_paused,
        hours=loc.hours, prep_minutes=loc.prep_minutes, sort_order=loc.sort_order,
        printer_profile=loc.printer_profile, qr_asset_url=loc.qr_asset_url, public_url=public,
    )


@router.get("", response_model=list[LocationOut])
async def list_locations(
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """This business's locations (empty = single-location tenant)."""
    rows = (await db.execute(
        select(BusinessLocation).where(BusinessLocation.business_id == user.business_id)
        .order_by(BusinessLocation.sort_order, BusinessLocation.name)
    )).scalars().all()
    business = await db.get(Business, user.business_id) if rows else None
    return [_out(r, business) for r in rows]


@router.patch("/{location_id}", response_model=LocationOut)
async def update_location(
    location_id: uuid.UUID,
    body: LocationPatch,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    loc = (await db.execute(
        select(BusinessLocation).where(
            BusinessLocation.id == location_id, BusinessLocation.business_id == user.business_id)
    )).scalar_one_or_none()
    if loc is None:
        raise NotFoundError("Location", str(location_id))
    data = body.model_dump(exclude_unset=True)
    changed: dict = {}
    for field in ("name", "address_label", "online_enabled", "online_paused", "prep_minutes", "qr_asset_url"):
        if field in data and data[field] is not None:
            setattr(loc, field, data[field])
            changed[field] = data[field]
    if body.clear_prep_minutes:
        loc.prep_minutes = None
        changed["prep_minutes"] = None
    if body.use_business_hours:
        loc.hours = None
        changed["hours"] = None
    elif body.hours is not None:
        loc.hours = {k: (v.model_dump() if v else None) for k, v in body.hours.items()}
        changed["hours"] = loc.hours
    if body.printer_profile is not None:
        loc.printer_profile = body.printer_profile.model_dump(exclude_none=True)
        changed["printer_profile"] = loc.printer_profile
    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
        action="location.settings.updated", target_type="business_location", target_id=loc.id,
        diff_json=changed,
    ))
    await db.commit()
    await db.refresh(loc)
    return _out(loc, await db.get(Business, user.business_id))
