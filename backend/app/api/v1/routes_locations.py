"""Business-plane location list + per-location settings (migration 0058c).

Rows are still created by a platform admin (slug changes would orphan
printed QR codes). Owners/managers edit only operational settings here.
business_id always comes from the JWT.
"""
import uuid
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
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


class DrawerProfileIn(BaseModel):
    """Cash-drawer kick for this location's receipt printer (ESC p m t1 t2)."""
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = False
    pin: Literal[2, 5] = 2
    on_ms: int = Field(default=50, ge=1, le=510)    # the bridge sends ms/2 as one byte (0..255)
    off_ms: int = Field(default=500, ge=1, le=510)


class PrinterProfileIn(BaseModel):
    """Per-location printer profile read by the staff till and the print bridge.

    Known keys are validated. Other keys (written by the printing module) are
    kept as given. PATCH replaces the whole profile."""
    model_config = ConfigDict(extra="allow")
    protocol: Literal["browser", "escpos"] | None = None
    paper_width_mm: Literal[58, 80] | None = None
    cutter: StrictBool | None = None
    bridge_printer: str | None = Field(default=None, min_length=1, max_length=120)
    drawer: DrawerProfileIn | None = None
    # Earlier keys, still accepted and validated.
    printer_name: str | None = Field(default=None, max_length=120)
    connection: Literal["network", "usb", "bluetooth", "browser"] | None = None
    ip_address: str | None = Field(default=None, max_length=64)
    auto_print_kitchen: StrictBool | None = None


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
    # 0058g: NULL online_payment_* = follow the business; support_* shown on the public storefront.
    online_payment_enabled: bool | None = None
    online_payment_provider: str | None = None
    support_phone: str | None = None
    support_whatsapp: str | None = None
    support_email: str | None = None
    public_url: str | None = None
    # open | paused | closed (online ordering only; hours apply on top of 'open')
    online_mode: Literal["open", "paused", "closed"] = "open"


class LocationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    address_label: str | None = Field(default=None, max_length=200)
    online_enabled: bool | None = None
    online_paused: bool | None = None
    online_mode: Literal["open", "paused", "closed"] | None = None
    hours: dict[str, DayHoursIn | None] | None = None
    use_business_hours: bool | None = None
    prep_minutes: int | None = Field(default=None, ge=1, le=240)
    clear_prep_minutes: bool | None = None
    printer_profile: PrinterProfileIn | None = None
    qr_asset_url: str | None = Field(default=None, max_length=500, pattern=r"^(https://|/).*")
    # 0058g. An explicit null clears the override / the contact.
    online_payment_enabled: bool | None = None
    online_payment_provider: Literal["SIMULATED", "YOCO", "PAYFAST", "IKHOKA", "STITCH", "CAPITEC"] | None = None
    support_phone: str | None = Field(default=None, max_length=32)
    support_whatsapp: str | None = Field(default=None, max_length=32)
    support_email: str | None = Field(default=None, max_length=255)

    @field_validator("support_phone", "support_whatsapp")
    @classmethod
    def _phones(cls, v):
        from backend.app.api.v1.routes_online_ordering import _clean_phone
        return _clean_phone(v)

    @field_validator("support_email")
    @classmethod
    def _email(cls, v):
        from backend.app.api.v1.routes_online_ordering import _clean_email
        return _clean_email(v)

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
        online_payment_enabled=loc.online_payment_enabled, online_payment_provider=loc.online_payment_provider,
        support_phone=loc.support_phone, support_whatsapp=loc.support_whatsapp, support_email=loc.support_email,
        online_mode="closed" if not loc.online_enabled else ("paused" if loc.online_paused else "open"),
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
    if body.online_mode is not None:
        # One switch for the UI; the two raw flags stay writable for old clients.
        data["online_enabled"] = body.online_mode != "closed"
        data["online_paused"] = body.online_mode == "paused"
    data.pop("online_mode", None)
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
    fields = body.model_fields_set
    if "online_payment_enabled" in fields or "online_payment_provider" in fields:
        business = await db.get(Business, user.business_id)
        from backend.app.payments.online import validate_enable
        new_enabled = body.online_payment_enabled if "online_payment_enabled" in fields else loc.online_payment_enabled
        new_provider = body.online_payment_provider if "online_payment_provider" in fields else loc.online_payment_provider
        validate_enable(new_provider or business.online_payment_provider, bool(new_enabled),
                        verified=business.online_payment_credentials_verified)
        loc.online_payment_enabled = new_enabled
        loc.online_payment_provider = new_provider
        changed["online_payment_enabled"] = new_enabled
        changed["online_payment_provider"] = new_provider
    for fld in ("support_phone", "support_whatsapp", "support_email"):
        if fld in fields:
            setattr(loc, fld, getattr(body, fld))
            changed[fld] = getattr(body, fld)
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
