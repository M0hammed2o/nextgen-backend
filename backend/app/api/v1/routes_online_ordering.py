"""Public online ordering (guest storefront) + owner/manager settings.

Public surface (no auth), all under /v1/online:
  GET  /online/{slug}/menu        branded menu of one tenant
  POST /online/{slug}/orders      guest checkout (idempotent)
  GET  /online/track/{token}      order tracking by unguessable token
  GET  /online/resolve?domain=    verified custom domain -> storefront slug (+ locations)

Locations (migration 0058b): a business may have several active locations
sharing one catalogue. Then the menu takes ?location=<slug>, and an order
MUST name a location_slug that belongs to that same business, is active,
online-enabled, not paused and open; the order is written with that
location_id and is never re-routed to another location.

Manager surface (JWT, owner/manager), under /v1/business/online-ordering:
  GET/PATCH /settings, GET /qr.svg, GET /qr.png, GET /summary

Tenant isolation: the only client-supplied tenant input is the public slug,
resolved once to a Business row that must have online ordering switched on.
Every later query uses that row's id. Prices, totals, tax, payment status
and business_id are never taken from the browser: lines are priced by the
same resolver every other order path uses (backend/app/pos/pricing.py ->
shared/pricing/engine.py) and the order is written into the ordinary
`orders` table with source WEB, so the existing staff screens, status
lifecycle, stock ledger and cancellation reversal all apply unchanged.
"""


import hashlib
import io
import json
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.api.v1.routes_assets import resolve_business_logo_url
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError, NotFoundError
from backend.app.core.ratelimit import limiter
from backend.app.core.rbac import AuthUser, require_owner_or_manager
from backend.app.db.session import get_db
from backend.app.inventory.ledger import post_sale_consumption
from backend.app.payments import online as online_pay
from backend.app.pos.pricing import POSAddOnSelection, POSItemInput, resolve_pos_items
from shared.enums import AuditScope, OrderSource, OrderStatus
from shared.models.audit import AuditEvent
from shared.models.business import Business
from shared.models.location import BusinessDomain, BusinessLocation
from shared.models.menu import MenuAddOn, MenuCategory, MenuItem
from shared.models.online_ordering import OnlineOrder
from shared.models.online_payment import OnlinePayment
from shared.models.order import Order, OrderEvent, OrderItem
from shared.pricing.engine import apply_vat_to_total
from shared.utils import format_order_number
from shared.utils.time import is_business_open, utc_now

logger = logging.getLogger("nextgen")
settings = get_settings()

public_router = APIRouter(prefix="/online", tags=["online-ordering-public"])
manager_router = APIRouter(prefix="/business/online-ordering", tags=["online-ordering-manager"])

# Per-client-IP limits (shared buckets so a path parameter cannot multiply
# them, same reasoning as the delivery webhook, BUG-0077), plus a per-tenant
# ceiling on order submission so one storefront cannot be flooded from many IPs.
#
# Souk venues put many customers behind ONE public IP (shared Wi-Fi), so the
# per-IP numbers are high ceilings sized for ~50 customers (a tracking poll
# every 10 s = ~300/min), not per-customer limits. The strict limits are keyed
# on what identifies ONE customer's behaviour: the tracking token, and
# (IP + idempotency key) for order submission.
MENU_IP_LIMIT = "1200/minute"
ORDER_IP_LIMIT = "120/minute"
ORDER_KEY_LIMIT = "6/minute"      # per (IP, idempotency key): a retry storm on one order
TRACK_TOKEN_LIMIT = "12/minute"   # per tracking token (a poll every 10 s is 6/min)
TRACK_MISS_LIMIT = "60/minute"    # per IP: unknown/malformed tokens (guessing)
# BUG-0292: the per-store ceiling is NOT a slowapi decorator any more. As a
# decorator it was keyed by the raw slug and charged before the store was
# looked up, so ~6 IPs at the per-IP cap could exhaust a real store's 60/min
# and every random slug created a Redis key. It is now charged inside the
# handler, only for an existing, enabled store, only for a request that passed
# the honeypot and is not an idempotent replay, and it is much higher (the
# per-IP cap above remains the main brake).
ORDER_TENANT_LIMIT = "600/minute"
TRACK_IP_LIMIT = "1200/minute"

PAYMENT_METHODS = ("CASH", "CARD")
ONLINE_PAYMENT_LABELS = {"PENDING": "Awaiting payment"}
DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")
HOST_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
INT32_MAX = 2_147_483_647

# Customer-facing status (preparation) — deliberately separate from payment.
STATUS_LABELS = {
    "NEW": "Received",
    "ACCEPTED": "Accepted",
    "IN_PROGRESS": "Preparing",
    "READY": "Ready",
    "COLLECTED": "Completed",
    "COMPLETED": "Completed",
    "DELIVERED": "Completed",
    "CANCELLED": "Cancelled",
    "PENDING_PAYMENT": "Awaiting payment",
}
PAYMENT_LABELS = {
    "UNPAID": "Pay at collection",
    "PENDING": "Pay at collection",
    "FAILED": "Payment failed",
    "EXPIRED": "Payment expired",
    "CANCELLED": "Payment cancelled",
    "PAID": "Paid",
    "REFUNDED": "Refunded",
    "PARTIALLY_REFUNDED": "Partially refunded",
    "VOIDED": "Voided",
}


_CTRL = re.compile(r"[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def _clean(v: str | None) -> str | None:
    """Strip control, zero-width and bidi-override characters (they reach staff screens and printers)."""
    if v is None:
        return None
    return _CTRL.sub("", v).strip() or None


def _charge_tenant_limit(business_id: uuid.UUID) -> None:
    """Per-store ceiling on new online orders (BUG-0292). No-op when the limiter
    is disabled (tests/dev), same switch as every other limit."""
    if not limiter.enabled:
        return
    from limits import parse
    if not limiter.limiter.hit(parse(ORDER_TENANT_LIMIT), "online_order_tenant", str(business_id)):
        raise AppError("STORE_BUSY", "This store is receiving a lot of orders. Please try again in a minute.", 429)


def _hit(limit: str, scope: str, *identity: str, code: str, message: str) -> None:
    """Charge a keyed bucket; 429 when exhausted. No-op when the limiter is off."""
    if not limiter.enabled:
        return
    from limits import parse
    if not limiter.limiter.hit(parse(limit), scope, *identity):
        raise AppError(code, message, 429)


def _public_base(request: Request) -> str:
    """Base URL the provider/customer can reach this API on: the configured public URL in
    production/staging, the request's own base URL for local development and tests."""
    if settings.ENVIRONMENT in ("production", "staging"):
        return settings.BACKEND_PUBLIC_URL
    return str(request.base_url).rstrip("/")


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "unknown")


# ── Schemas ──────────────────────────────────────────────────────────────────

class PublicAddOn(BaseModel):
    id: uuid.UUID
    name: str
    price_cents: int
    min_qty: int
    max_qty: int
    default_qty: int


class PublicItem(BaseModel):
    id: uuid.UUID
    category_id: uuid.UUID | None
    name: str
    description: str | None
    price_cents: int
    image_url: str | None
    option_groups: list[dict]
    add_ons: list[PublicAddOn]


class PublicCategory(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None


class StorefrontStatus(BaseModel):
    accepting_orders: bool
    reason: Literal["OPEN", "PAUSED", "CLOSED", "UNAVAILABLE", "CHOOSE_LOCATION"]


class LocationOut(BaseModel):
    slug: str
    name: str
    address_label: str | None
    prep_minutes: int
    hours: dict | None
    status: StorefrontStatus


class LocationBrief(BaseModel):
    slug: str
    name: str
    address_label: str | None


class ResolveOut(BaseModel):
    slug: str
    name: str
    locations: list[LocationOut]


class SupportOut(BaseModel):
    phone: str | None = None
    whatsapp: str | None = None
    email: str | None = None


class OnlinePaymentOut(BaseModel):
    """Checkout response: where to send the customer. No provider internals."""
    provider: str
    status: str
    reference: str
    redirect_url: str | None
    expires_at: datetime


class TrackingPayment(BaseModel):
    provider: str
    status: str
    expires_at: datetime
    redirect_url: str | None = None


class StorefrontOut(BaseModel):
    slug: str
    name: str
    logo_url: str | None
    primary_colour: str | None
    accent_colour: str | None
    currency: str
    prep_minutes: int
    payment_methods: list[str]
    # What the checkout may offer: pay_online (only when online payment is enabled and
    # usable for this business/location), pay_at_collection_cash, pay_at_collection_card.
    checkout_options: list[str] = []
    # Public support contact (only the fields that are set) and the refund notice.
    support: SupportOut = SupportOut()
    refund_notice: str = ""
    # Non-zero only for a VAT-registered tenant with VAT-exclusive prices:
    # the rate (basis points) added on top of the subtotal at checkout, so
    # the storefront can show the same total the server will charge.
    vat_added_rate_bps: int
    status: StorefrontStatus
    hours: dict | None
    # Active locations of a multi-location business ([] for a single-site
    # business), and the one selected with ?location=, if any.
    locations: list[LocationOut] = []
    location: LocationOut | None = None
    categories: list[PublicCategory]
    items: list[PublicItem]


class LineIn(BaseModel):
    # extra="ignore": a client that sends price_cents / line_total_cents etc.
    # simply has them dropped; the server price is the only price.
    model_config = ConfigDict(extra="ignore")
    menu_item_id: uuid.UUID
    quantity: int = Field(ge=1, le=50)
    selected_option_ids: dict[str, str] = Field(default_factory=dict)
    add_on_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    special_instructions: str | None = Field(default=None, max_length=200)

    @field_validator("selected_option_ids")
    @classmethod
    def _opts(cls, v: dict[str, str]) -> dict[str, str]:
        if len(v) > 20 or any(len(k) > 64 or len(x) > 64 for k, x in v.items()):
            raise ValueError("too many or too long option selections")
        return v

    @field_validator("special_instructions")
    @classmethod
    def _line_note(cls, v: str | None) -> str | None:
        return _clean(v)


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    idempotency_key: str = Field(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    customer_name: str = Field(min_length=1, max_length=60)
    customer_phone: str | None = Field(default=None, max_length=20)
    payment_method: Literal["CASH", "CARD", "ONLINE"]
    # Required for ONLINE: the site origin the customer is sent back to after paying
    # (validated against the allowed origins; never an arbitrary URL).
    return_origin: str | None = Field(default=None, max_length=255)
    # Required when the business has locations; must belong to this business.
    location_slug: str | None = Field(default=None, max_length=48, pattern=r"^[a-z0-9-]+$")
    items: list[LineIn] = Field(min_length=1, max_length=30)
    special_instructions: str | None = Field(default=None, max_length=300)
    # Total the customer was shown. If the server's price differs (menu
    # changed, or the client was tampered with) the order is refused with
    # the current total rather than created at a price nobody agreed to.
    expected_total_cents: int | None = Field(default=None, ge=0, le=INT32_MAX)
    # Honeypot: real customers never see this field; bots fill it in.
    website: str | None = Field(default=None, max_length=200)

    @field_validator("customer_name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join((_clean(v) or "").split())
        if not v:
            raise ValueError("Please enter your name")
        return v

    @field_validator("customer_phone")
    @classmethod
    def _phone(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        v = v.strip()
        if not re.fullmatch(r"\+?[0-9 ()-]{7,20}", v):
            raise ValueError("Phone number looks invalid")
        return v

    @field_validator("special_instructions")
    @classmethod
    def _notes(cls, v: str | None) -> str | None:
        return _clean(v)


class OrderOut(BaseModel):
    order_number: str
    tracking_token: str
    status: str
    status_label: str
    payment_status: str
    payment_method: str
    total_cents: int
    currency: str
    location: LocationBrief | None = None
    replayed: bool = False
    payment: OnlinePaymentOut | None = None


class TrackingItem(BaseModel):
    name: str
    quantity: int
    line_total_cents: int
    options: list[str]
    special_instructions: str | None


class TrackingOut(BaseModel):
    business_name: str
    business_slug: str
    order_number: str
    status: str
    status_label: str
    payment_status: str
    payment_label: str
    payment_method: str | None
    customer_first_name: str | None
    subtotal_cents: int
    tax_cents: int
    total_cents: int
    currency: str
    estimated_ready_at: datetime | None
    created_at: datetime
    updated_at: datetime
    location: LocationBrief | None = None
    payment: TrackingPayment | None = None
    items: list[TrackingItem]


class DayHours(BaseModel):
    open: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    close: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class SettingsOut(BaseModel):
    enabled: bool
    paused: bool
    slug: str
    business_name: str
    public_url: str
    hours: dict | None
    uses_business_hours: bool
    payment_methods: list[str]
    prep_minutes: int
    status: StorefrontStatus
    # Online payment (0058g). credentials_verified and provider_refunds_enabled are read-only here.
    online_payment_enabled: bool = False
    online_payment_provider: str | None = None
    online_payment_credentials_verified: bool = False
    online_payment_expiry_minutes: int = 15
    online_payment_available: bool = False
    provider_refunds_enabled: bool = True
    support_phone: str | None = None
    support_whatsapp: str | None = None
    support_email: str | None = None


_PHONE_RE = re.compile(r"^\+?[0-9 ()-]{7,20}$")
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")


def _clean_phone(v: str | None) -> str | None:
    if v is None or not v.strip():
        return None
    v = v.strip()
    if not _PHONE_RE.fullmatch(v):
        raise ValueError("Phone number looks invalid")
    return v


def _clean_email(v: str | None) -> str | None:
    if v is None or not v.strip():
        return None
    v = v.strip()
    if not _EMAIL_RE.fullmatch(v):
        raise ValueError("Email address looks invalid")
    return v


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    paused: bool | None = None
    # The public slug is NOT editable here: a freed slug could be claimed by
    # another tenant and capture printed QR codes. It is set by a platform
    # admin (admin API) only.
    # dict of day -> {open, close} | null; send use_business_hours=true to clear.
    hours: dict[str, DayHours | None] | None = None
    use_business_hours: bool | None = None
    payment_methods: list[Literal["CASH", "CARD"]] | None = Field(default=None, min_length=1, max_length=2)
    prep_minutes: int | None = Field(default=None, ge=1, le=240)
    online_payment_enabled: bool | None = None
    online_payment_provider: Literal["SIMULATED", "YOCO", "PAYFAST", "IKHOKA", "STITCH", "CAPITEC"] | None = None
    online_payment_expiry_minutes: int | None = Field(default=None, ge=5, le=120)
    support_phone: str | None = Field(default=None, max_length=32)
    support_whatsapp: str | None = Field(default=None, max_length=32)
    support_email: str | None = Field(default=None, max_length=255)

    @field_validator("support_phone", "support_whatsapp")
    @classmethod
    def _phones(cls, v):
        return _clean_phone(v)

    @field_validator("support_email")
    @classmethod
    def _email(cls, v):
        return _clean_email(v)

    @field_validator("hours")
    @classmethod
    def _days(cls, v):
        if v is not None and any(k not in DAY_KEYS for k in v):
            raise ValueError("hours keys must be mon..sun")
        return v


class SummaryOut(BaseModel):
    days: int
    online_orders: int
    online_sales_cents: int
    in_person_orders: int
    in_person_sales_cents: int
    total_orders: int
    total_sales_cents: int
    online_open_orders: int


# ── Helpers ──────────────────────────────────────────────────────────────────

def _hours(business: Business) -> dict | None:
    return business.online_ordering_hours if business.online_ordering_hours is not None else business.business_hours


def _status(business: Business) -> StorefrontStatus:
    if business.online_ordering_paused:
        return StorefrontStatus(accepting_orders=False, reason="PAUSED")
    try:
        open_now = is_business_open(_hours(business) or {}, business.timezone)
    except Exception:  # malformed hours or timezone: fail closed, never 500
        logger.warning("online ordering: unreadable hours for business %s", business.id)
        open_now = False
    if not open_now:
        return StorefrontStatus(accepting_orders=False, reason="CLOSED")
    return StorefrontStatus(accepting_orders=True, reason="OPEN")


def _location_status(business: Business, loc: BusinessLocation) -> StorefrontStatus:
    """A location is only as open as its business (a business-level pause
    pauses every location), then its own switch, pause and hours."""
    if business.online_ordering_paused or loc.online_paused:
        return StorefrontStatus(accepting_orders=False, reason="PAUSED")
    if not loc.online_enabled:
        return StorefrontStatus(accepting_orders=False, reason="UNAVAILABLE")
    hours = loc.hours if loc.hours is not None else _hours(business)
    try:
        open_now = is_business_open(hours or {}, business.timezone)
    except Exception:  # fail closed
        logger.warning("online ordering: unreadable hours for location %s", loc.id)
        open_now = False
    if not open_now:
        return StorefrontStatus(accepting_orders=False, reason="CLOSED")
    return StorefrontStatus(accepting_orders=True, reason="OPEN")


def _location_out(business: Business, loc: BusinessLocation) -> LocationOut:
    return LocationOut(
        slug=loc.slug, name=loc.name, address_label=loc.address_label,
        prep_minutes=loc.prep_minutes or business.online_ordering_prep_minutes,
        hours=loc.hours if loc.hours is not None else _hours(business),
        status=_location_status(business, loc),
    )


async def _active_locations(db: AsyncSession, business_id: uuid.UUID) -> list[BusinessLocation]:
    return list((await db.execute(select(BusinessLocation).where(
        BusinessLocation.business_id == business_id, BusinessLocation.is_active.is_(True),
    ).order_by(BusinessLocation.sort_order, BusinessLocation.name))).scalars().all())


def _pick_location(locs: list[BusinessLocation], slug: str | None) -> BusinessLocation | None:
    """The location with that slug among THIS business's active locations
    (the list was loaded by business_id). Unknown / other tenant's -> 404."""
    if slug is None:
        return None
    for loc in locs:
        if loc.slug == slug:
            return loc
    raise AppError("LOCATION_NOT_FOUND", "This location is not available", 404)


def normalise_host(raw: str | None) -> str | None:
    """'https://WWW.Aicha.Africa:443/x' -> 'www.aicha.africa'; None if not a hostname."""
    if not raw:
        return None
    h = raw.strip().lower()
    if "://" in h:
        h = h.split("://", 1)[1]
    h = h.split("/", 1)[0].split("?", 1)[0].split("@")[-1]
    h = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    h = h.rstrip(".")
    return h if HOST_RE.fullmatch(h) else None


def _public_url(slug: str) -> str:
    return f"{settings.ONLINE_ORDERING_PUBLIC_BASE_URL.rstrip('/')}/{slug}"


async def _storefront_business(db: AsyncSession, slug: str) -> Business:
    if not SLUG_RE.fullmatch(slug or ""):
        raise AppError("STOREFRONT_NOT_FOUND", "This store is not available", 404)
    business = (await db.execute(select(Business).where(
        Business.slug == slug,
        Business.is_active.is_(True),
        Business.online_ordering_enabled.is_(True),
    ))).scalar_one_or_none()
    if business is None:
        # Same answer for "no such slug" and "exists but switched off".
        raise AppError("STOREFRONT_NOT_FOUND", "This store is not available", 404)
    return business


def _public_option_groups(options_json: dict | None) -> list[dict]:
    """Only enabled groups and enabled options; internal fields dropped."""
    out = []
    for g in (options_json or {}).get("option_groups", []) or []:
        if not g.get("is_enabled", True):
            continue
        opts = [
            {"id": o["id"], "name": o["name"], "price_delta_cents": int(o.get("price_delta_cents") or 0)}
            for o in sorted(g.get("options", []), key=lambda o: o.get("sort_order", 0))
            if o.get("is_enabled", True)
        ]
        if not opts:
            continue
        out.append({
            "id": g["id"], "name": g["name"], "required": bool(g.get("required")),
            "min_selections": int(g.get("min_selections") or 0),
            "max_selections": int(g.get("max_selections") or 1),
            "default_option_id": g.get("default_option_id") if g.get("default_option_id") in {o["id"] for o in opts} else None,
            "options": opts, "_sort": g.get("sort_order", 0),
        })
    out.sort(key=lambda g: g.pop("_sort"))
    return out


def _request_hash(body: OrderIn) -> str:
    canonical = body.model_dump(mode="json", exclude={"idempotency_key", "website"})
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _brief(loc: BusinessLocation | None) -> LocationBrief | None:
    return LocationBrief(slug=loc.slug, name=loc.name, address_label=loc.address_label) if loc else None


async def _order_location(db: AsyncSession, order: Order) -> BusinessLocation | None:
    if order.location_id is None:
        return None
    return (await db.execute(select(BusinessLocation).where(
        BusinessLocation.id == order.location_id, BusinessLocation.business_id == order.business_id,
    ))).scalar_one_or_none()


def _payment_out(p: OnlinePayment | None) -> OnlinePaymentOut | None:
    if p is None:
        return None
    return OnlinePaymentOut(provider=p.provider, status=p.status, reference=p.reference,
                            redirect_url=p.redirect_url if p.status == "PENDING" else None, expires_at=p.expires_at)


async def _payment_for(db: AsyncSession, order: Order) -> OnlinePayment | None:
    if order.payment_method != "ONLINE":
        return None
    return (await db.execute(select(OnlinePayment).where(
        OnlinePayment.order_id == order.id, OnlinePayment.business_id == order.business_id
    ))).scalar_one_or_none()


def _order_out(order: Order, online: OnlineOrder, *, replayed: bool = False,
               location: LocationBrief | None = None, payment: OnlinePayment | None = None) -> OrderOut:
    return OrderOut(
        order_number=order.order_number,
        tracking_token=online.tracking_token,
        status=order.status,
        status_label=STATUS_LABELS.get(order.status, "Received"),
        payment_status=order.payment_status,
        payment_method=order.payment_method or "",
        total_cents=order.total_cents,
        currency=order.currency,
        location=location,
        replayed=replayed,
        payment=_payment_out(payment),
    )


async def _replay(db: AsyncSession, business_id: uuid.UUID, key: str, request_hash: str) -> OrderOut | None:
    online = (await db.execute(select(OnlineOrder).where(
        OnlineOrder.business_id == business_id, OnlineOrder.idempotency_key == key,
    ))).scalar_one_or_none()
    if online is None:
        return None
    if online.request_hash != request_hash:
        raise AppError("IDEMPOTENCY_KEY_REUSED", "This checkout was already used for a different order", 409)
    order = (await db.execute(select(Order).where(
        Order.id == online.order_id, Order.business_id == business_id,
    ))).scalar_one()
    return _order_out(order, online, replayed=True, location=_brief(await _order_location(db, order)),
                      payment=await _payment_for(db, order))


async def _price(db: AsyncSession, business: Business, lines: list[LineIn]):
    resolved = await resolve_pos_items(db, business.id, [
        POSItemInput(
            menu_item_id=line.menu_item_id,
            quantity=line.quantity,
            selected_option_ids=line.selected_option_ids,
            add_on_selections=[POSAddOnSelection(add_on_id=a, quantity=1) for a in line.add_on_ids],
            removed_ingredient_ids=[],
            special_instructions=(line.special_instructions or "").strip() or None,
        )
        for line in lines
    ])
    subtotal = sum(r.breakdown.line_total_cents for r in resolved)
    if subtotal > INT32_MAX:
        raise AppError("ORDER_TOTAL_TOO_LARGE", "This order is too large", 422)
    if business.vat_registered:
        total, tax = apply_vat_to_total(subtotal, business.vat_rate_basis_points, business.vat_inclusive_pricing)
    else:
        total, tax = subtotal, 0
    return resolved, subtotal, tax, total


async def _check_lines_public(db: AsyncSession, business_id: uuid.UUID, lines: list[LineIn]) -> None:
    """The POS resolver lets staff ring up anything on the menu. The public
    storefront must additionally refuse inactive items and inactive add-ons
    (they are hidden from the menu, so a request naming one was crafted)."""
    item_ids = {line.menu_item_id for line in lines}
    rows = (await db.execute(select(MenuItem.id, MenuItem.options_json).where(
        MenuItem.business_id == business_id, MenuItem.id.in_(item_ids),
        MenuItem.is_active.is_(True), MenuItem.is_deleted.is_(False),
    ))).all()
    if {r[0] for r in rows} != item_ids:
        raise AppError("ITEM_UNAVAILABLE", "An item in your cart is no longer available", 422)
    # Only options the public menu shows may be chosen: an option in a
    # disabled group (which the POS resolver tolerates) is refused here.
    public_options = {
        r[0]: {g["id"]: {o["id"] for o in g["options"]} for g in _public_option_groups(r[1])} for r in rows
    }
    for line in lines:
        groups = public_options[line.menu_item_id]
        for group_id, option_id in line.selected_option_ids.items():
            if option_id not in groups.get(group_id, set()):
                raise AppError("OPTION_UNAVAILABLE", "A choice in your cart is no longer available", 422)
    add_on_ids = {a for line in lines for a in line.add_on_ids}
    if add_on_ids:
        active_add_ons = set((await db.execute(select(MenuAddOn.id).where(
            MenuAddOn.business_id == business_id, MenuAddOn.id.in_(add_on_ids),
            MenuAddOn.is_active.is_(True), MenuAddOn.is_deleted.is_(False),
        ))).scalars().all())
        if active_add_ons != add_on_ids:
            raise AppError("ADD_ON_UNAVAILABLE", "An extra in your cart is no longer available", 422)
    for line in lines:
        if len(set(line.add_on_ids)) != len(line.add_on_ids):
            raise AppError("DUPLICATE_ADD_ON", "Each extra can be chosen once per item", 422)


# ── Public routes ────────────────────────────────────────────────────────────

@public_router.get("/{slug}/menu", response_model=StorefrontOut)
@limiter.shared_limit(MENU_IP_LIMIT, scope="online_menu")
async def storefront_menu(
    slug: str, request: Request,
    location: str | None = Query(default=None, max_length=48),
    db: AsyncSession = Depends(get_db),
):
    business = await _storefront_business(db, slug)
    locs = await _active_locations(db, business.id)
    selected = _pick_location(locs, location)
    cats = (await db.execute(select(MenuCategory).where(
        MenuCategory.business_id == business.id, MenuCategory.is_active.is_(True),
    ).order_by(MenuCategory.sort_order, MenuCategory.name))).scalars().all()
    active_cat_ids = {c.id for c in cats}
    items = (await db.execute(select(MenuItem).options(selectinload(MenuItem.add_ons)).where(
        MenuItem.business_id == business.id,
        MenuItem.is_deleted.is_(False),
        MenuItem.is_active.is_(True),
    ).order_by(MenuItem.sort_order, MenuItem.name))).scalars().all()
    public_items = []
    for it in items:
        # An item in a hidden category is hidden too; uncategorised items show.
        if it.category_id is not None and it.category_id not in active_cat_ids:
            continue
        public_items.append(PublicItem(
            id=it.id, category_id=it.category_id, name=it.name, description=it.description,
            price_cents=it.price_cents, image_url=it.image_url,
            option_groups=_public_option_groups(it.options_json),
            add_ons=[
                PublicAddOn(id=a.id, name=a.name, price_cents=a.price_cents,
                            min_qty=a.min_qty, max_qty=a.max_qty, default_qty=a.default_qty)
                for a in sorted(it.add_ons, key=lambda a: (a.sort_order, a.name))
                if a.is_active and not a.is_deleted and a.business_id == business.id
            ],
        ))
    return StorefrontOut(
        slug=business.slug,
        name=business.brand_display_name or business.name,
        logo_url=await resolve_business_logo_url(db, business),
        primary_colour=business.brand_primary_colour,
        accent_colour=business.brand_accent_colour,
        currency=business.currency,
        prep_minutes=(selected.prep_minutes or business.online_ordering_prep_minutes)
        if selected else business.online_ordering_prep_minutes,
        payment_methods=[m for m in (business.online_ordering_payment_methods or []) if m in PAYMENT_METHODS],
        checkout_options=online_pay.checkout_options(
            business, selected, [m for m in (business.online_ordering_payment_methods or []) if m in PAYMENT_METHODS]),
        support=SupportOut(**online_pay.support_contact(business, selected)),
        refund_notice=online_pay.refund_notice(business),
        vat_added_rate_bps=(business.vat_rate_basis_points or 0)
        if business.vat_registered and not business.vat_inclusive_pricing else 0,
        status=_location_status(business, selected) if selected else (
            StorefrontStatus(accepting_orders=False, reason="CHOOSE_LOCATION") if locs and not
            business.online_ordering_paused else _status(business)),
        hours=_location_out(business, selected).hours if selected else _hours(business),
        locations=[_location_out(business, loc) for loc in locs],
        location=_location_out(business, selected) if selected else None,
        categories=[PublicCategory(id=c.id, name=c.name, description=c.description) for c in cats],
        items=public_items,
    )


@public_router.post("/{slug}/orders", response_model=OrderOut, status_code=201)
@limiter.shared_limit(ORDER_IP_LIMIT, scope="online_order_ip")
async def submit_order(slug: str, request: Request, body: OrderIn, db: AsyncSession = Depends(get_db)):
    # Strict, per (IP, idempotency key): stops a retry/replay storm on one order
    # without limiting the other customers sharing this IP.
    _hit(ORDER_KEY_LIMIT, "online_order_key", _client_ip(request), body.idempotency_key,
         code="TOO_MANY_REQUESTS", message="Too many attempts for this order. Please wait a moment.")
    business = await _storefront_business(db, slug)
    business_id = business.id
    if body.website:
        raise AppError("ORDER_REJECTED", "This order could not be placed", 400)

    request_hash = _request_hash(body)
    replayed = await _replay(db, business.id, body.idempotency_key, request_hash)
    if replayed is not None:
        return replayed

    locs = await _active_locations(db, business.id)
    if locs and body.location_slug is None:
        raise AppError("LOCATION_REQUIRED", "Please choose where you will collect your order", 422)
    location = _pick_location(locs, body.location_slug)

    _charge_tenant_limit(business_id)
    status = _location_status(business, location) if location else _status(business)
    if not status.accepting_orders:
        raise AppError("STORE_NOT_ACCEPTING_ORDERS", "This store is not taking online orders right now", 409,
                       {"reason": status.reason})
    pay_online = body.payment_method == "ONLINE"
    return_origin = None
    if pay_online:
        if not online_pay.online_payment_available(business, location):
            raise AppError("PAYMENT_METHOD_NOT_AVAILABLE", "That payment method is not available", 422)
        # No open redirect: the customer is only ever sent back to an allowed site origin.
        return_origin = await online_pay.validate_return_origin(db, business, body.return_origin)
    elif body.payment_method not in (business.online_ordering_payment_methods or []):
        raise AppError("PAYMENT_METHOD_NOT_AVAILABLE", "That payment method is not available", 422)

    await _check_lines_public(db, business.id, body.items)
    resolved, subtotal, tax, total = await _price(db, business, body.items)
    if body.expected_total_cents is not None and body.expected_total_cents != total:
        raise AppError("PRICE_CHANGED", "Prices have changed. Please review your order total.", 409,
                       {"current_total_cents": total})

    seq = (await db.execute(
        update(Business).where(Business.id == business.id)
        .values(order_number_sequence=Business.order_number_sequence + 1)
        .returning(Business.order_number_sequence)
    )).scalar_one()

    now = utc_now()
    order_id = uuid.uuid4()
    online = OnlineOrder(
        business_id=business.id, order_id=order_id, idempotency_key=body.idempotency_key,
        request_hash=request_hash, tracking_token=secrets.token_urlsafe(32),
    )
    order = Order(
        id=order_id,
        business_id=business.id,
        order_number=format_order_number(seq),
        # Online-paid orders wait, invisible to the kitchen, for a VERIFIED payment
        # (backend/app/payments/online.py); every other order is NEW at once.
        status=OrderStatus.PENDING_PAYMENT.value if pay_online else OrderStatus.NEW.value,
        # Never paid on submit: the customer pays at collection and staff
        # record it through the ordinary PATCH /orders/{id}/payment.
        payment_status="PENDING" if pay_online else "UNPAID",
        payment_method=body.payment_method,
        payment_required=False,
        order_mode="PICKUP",
        source=OrderSource.WEB.value,
        location_id=location.id if location else None,
        subtotal_cents=subtotal,
        delivery_fee_cents=0,
        discount_cents=0,
        tax_cents=tax,
        total_cents=total,
        currency=business.currency,
        customer_name=body.customer_name,
        phone_number=body.customer_phone,
        special_instructions=body.special_instructions,
        confirmed_at=None if pay_online else now,
        estimated_ready_at=None if pay_online else now + timedelta(
            minutes=(location.prep_minutes if location and location.prep_minutes else
                     business.online_ordering_prep_minutes)),
        idempotency_key=f"web:{body.idempotency_key}",
    )
    try:
        db.add(order)
        await db.flush()
        for r in resolved:
            db.add(OrderItem(
                order_id=order_id, business_id=business.id, menu_item_id=r.menu_item_id,
                name_snapshot=r.name,
                base_price_cents=r.breakdown.base_price_cents,
                option_adjustment_cents=r.breakdown.option_adjustment_cents,
                add_on_total_cents=r.breakdown.add_on_total_cents,
                unit_price_cents=r.breakdown.unit_price_cents,
                quantity=r.breakdown.quantity,
                line_total_cents=r.breakdown.line_total_cents,
                selected_options_snapshot=r.selected_options_snapshot or None,
                add_ons_snapshot=r.add_ons_snapshot or None,
                removed_ingredients_snapshot=r.removed_ingredients_snapshot or None,
                special_instructions=r.special_instructions,
                is_ad_hoc_price=False,
            ))
        if business.inventory_enabled:
            # Same single ledger write every other sale channel makes; the
            # existing cancel path (routes_orders.update_order_status ->
            # inventory/cancellation.py) reverses it, idempotently.
            consumption = await post_sale_consumption(
                db, business_id=business.id, order_id=order_id, resolved_items=resolved, occurred_at=now,
                location_id=location.id if location else None,  # 0058c per-location stock
            )
            if consumption.menu_items_without_recipe:
                db.add(AuditEvent(
                    scope=AuditScope.BUSINESS.value, business_id=business.id, actor_user_id=None,
                    action="inventory.sale.missing_recipe", target_type="order", target_id=order_id,
                    diff_json={"menu_item_ids": [str(i) for i in consumption.menu_items_without_recipe],
                               "channel": "WEB"},
                ))
        db.add(OrderEvent(
            order_id=order_id, business_id=business.id, old_status=None,
            new_status=OrderStatus.PENDING_PAYMENT.value if pay_online else OrderStatus.NEW.value,
            changed_by_user_id=None,
            reason="Order placed online - awaiting payment" if pay_online else "Order placed online",
        ))
        db.add(online)
        payment = online_pay.prepare_payment(
            db, order=order, business=business, location=location, return_origin=return_origin,
        ) if pay_online else None
        await db.commit()
    except IntegrityError:
        # A concurrent submit with the same key won the unique constraint.
        # (rollback expires `business`, so use the id captured up front.)
        await db.rollback()
        replayed = await _replay(db, business_id, body.idempotency_key, request_hash)
        if replayed is not None:
            return replayed
        raise

    await db.refresh(order)
    if pay_online:
        # No usage / kitchen event until the payment is verified (online_pay.apply_event).
        await online_pay.attach_session(db, payment, business, public_base_url=_public_base(request))
        await db.refresh(payment)
        return _order_out(order, online, location=_brief(location), payment=payment)
    try:
        from backend.app.bot.usage_tracker import increment_usage
        await increment_usage(db, business.id, business.timezone, orders_created=1, revenue_cents=order.total_cents)
        await db.commit()
    except Exception:
        logger.warning("Failed to record usage for web order %s", order_id)
    try:
        from backend.app.db.session import get_redis
        redis = await get_redis()
        await redis.publish(f"orders:{business.id}", json.dumps({
            "type": "new_order", "order_id": str(order_id), "order_number": order.order_number,
            "status": order.status, "source": OrderSource.WEB.value, "total_cents": order.total_cents,
            "created_at": order.created_at.isoformat(),
            "location_id": str(location.id) if location else None,
        }))
    except Exception:
        logger.warning("Could not publish realtime event for web order %s", order_id)
    return _order_out(order, online, location=_brief(location))


@public_router.get("/resolve", response_model=ResolveOut)
@limiter.shared_limit(MENU_IP_LIMIT, scope="online_resolve")
async def resolve_domain(
    request: Request, response: Response,
    domain: str | None = Query(default=None, max_length=300),
    db: AsyncSession = Depends(get_db),
):
    """Custom domain -> storefront. The tenant is decided here, server-side,
    from a VERIFIED business_domains row only: `domain` (the SPA sends its
    own window.location.hostname), else the request's Origin header. A
    'www.' prefix falls back to the bare domain. Unknown, unverified, or a
    business with online ordering off -> the same 404."""
    response.headers["Cache-Control"] = "public, max-age=60"
    host = normalise_host(domain) or normalise_host(request.headers.get("origin"))
    if host is None:
        raise AppError("STOREFRONT_NOT_FOUND", "This store is not available", 404)
    candidates = [host] + ([host[4:]] if host.startswith("www.") else [])
    row = None
    for h in candidates:
        row = (await db.execute(select(Business).join(
            BusinessDomain, BusinessDomain.business_id == Business.id).where(
            BusinessDomain.hostname == h, BusinessDomain.verified.is_(True),
            Business.is_active.is_(True), Business.online_ordering_enabled.is_(True),
        ))).scalar_one_or_none()
        if row is not None:
            break
    if row is None:
        raise AppError("STOREFRONT_NOT_FOUND", "This store is not available", 404)
    locs = await _active_locations(db, row.id)
    return ResolveOut(slug=row.slug, name=row.brand_display_name or row.name,
                      locations=[_location_out(row, loc) for loc in locs])


@public_router.get("/track/{token}", response_model=TrackingOut)
@limiter.shared_limit(TRACK_IP_LIMIT, scope="online_track")
async def track_order(token: str, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    ip = _client_ip(request)
    if not TOKEN_RE.fullmatch(token or ""):
        _hit(TRACK_MISS_LIMIT, "online_track_miss", ip, code="TOO_MANY_REQUESTS",
             message="Too many lookups. Please wait a moment.")
        raise NotFoundError("Order")
    _hit(TRACK_TOKEN_LIMIT, "online_track_token", hashlib.sha256(token.encode()).hexdigest()[:32],
         code="TOO_MANY_REQUESTS", message="Please wait a few seconds before refreshing again.")
    row = (await db.execute(
        select(OnlineOrder, Order, Business)
        .join(Order, (Order.id == OnlineOrder.order_id) & (Order.business_id == OnlineOrder.business_id))
        .join(Business, Business.id == OnlineOrder.business_id)
        .options(selectinload(Order.items))
        .where(OnlineOrder.tracking_token == token)
    )).one_or_none()
    if row is None:
        _hit(TRACK_MISS_LIMIT, "online_track_miss", ip, code="TOO_MANY_REQUESTS",
             message="Too many lookups. Please wait a moment.")
        raise NotFoundError("Order")
    _, order, business = row
    payment = await _payment_for(db, order)
    items = []
    for it in order.items:
        opts = [str(o.get("option_name") or o.get("name") or "") for o in (it.selected_options_snapshot or [])]
        opts += ["+ " + str(a.get("name") or "") for a in (it.add_ons_snapshot or [])]
        items.append(TrackingItem(name=it.name_snapshot, quantity=it.quantity, line_total_cents=it.line_total_cents,
                                  options=[o for o in opts if o.strip("+ ")],
                                  # Item notes can hold allergy/health details (POPIA special
                                  # information); staff see them, the public token holder does not.
                                  special_instructions=None))
    return TrackingOut(
        business_name=business.brand_display_name or business.name,
        business_slug=business.slug,
        order_number=order.order_number,
        status=order.status,
        status_label=STATUS_LABELS.get(order.status, "Received"),
        payment_status=order.payment_status,
        payment_label=(ONLINE_PAYMENT_LABELS.get(order.payment_status)
                       if order.payment_method == "ONLINE" and order.payment_status in ONLINE_PAYMENT_LABELS
                       else PAYMENT_LABELS.get(order.payment_status, order.payment_status)),
        payment_method=order.payment_method,
        # POPIA minimisation: the token holder sees a first name, never the phone.
        customer_first_name=(order.customer_name or "").split(" ")[0] or None,
        subtotal_cents=order.subtotal_cents,
        tax_cents=order.tax_cents,
        total_cents=order.total_cents,
        currency=order.currency,
        estimated_ready_at=order.estimated_ready_at,
        created_at=order.created_at,
        updated_at=order.updated_at,
        location=_brief(await _order_location(db, order)),
        payment=(TrackingPayment(provider=payment.provider, status=payment.status, expires_at=payment.expires_at,
                                 redirect_url=payment.redirect_url if payment.status == "PENDING" else None)
                 if payment else None),
        items=items,
    )


# ── Manager routes ───────────────────────────────────────────────────────────

def _settings_out(b: Business) -> SettingsOut:
    return SettingsOut(
        enabled=b.online_ordering_enabled, paused=b.online_ordering_paused, slug=b.slug,
        business_name=b.brand_display_name or b.name, public_url=_public_url(b.slug),
        hours=_hours(b), uses_business_hours=b.online_ordering_hours is None,
        payment_methods=list(b.online_ordering_payment_methods or []),
        prep_minutes=b.online_ordering_prep_minutes, status=_status(b),
        online_payment_enabled=b.online_payment_enabled, online_payment_provider=b.online_payment_provider,
        online_payment_credentials_verified=b.online_payment_credentials_verified,
        online_payment_expiry_minutes=b.online_payment_expiry_minutes,
        online_payment_available=online_pay.online_payment_available(b, None),
        provider_refunds_enabled=b.provider_refunds_enabled,
        support_phone=b.support_phone, support_whatsapp=b.support_whatsapp, support_email=b.support_email,
    )


async def _own_business(db: AsyncSession, user: AuthUser, *, lock: bool = False) -> Business:
    q = select(Business).where(Business.id == user.business_id)
    if lock:
        q = q.with_for_update()
    b = (await db.execute(q)).scalar_one_or_none()
    if b is None:
        raise NotFoundError("Business")
    return b


@manager_router.get("/settings", response_model=SettingsOut)
async def get_settings_route(user: AuthUser = Depends(require_owner_or_manager), db: AsyncSession = Depends(get_db)):
    return _settings_out(await _own_business(db, user))


@manager_router.patch("/settings", response_model=SettingsOut)
async def update_settings(
    body: SettingsUpdate,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    b = await _own_business(db, user, lock=True)
    before = _settings_out(b).model_dump(mode="json")
    if body.enabled is not None:
        b.online_ordering_enabled = body.enabled
    if body.paused is not None:
        b.online_ordering_paused = body.paused
    if body.use_business_hours:
        b.online_ordering_hours = None
    elif body.hours is not None:
        b.online_ordering_hours = {d: (body.hours[d].model_dump() if body.hours.get(d) else None) for d in DAY_KEYS}
    if body.payment_methods is not None:
        if len(set(body.payment_methods)) != len(body.payment_methods):
            raise AppError("VALIDATION_ERROR", "payment_methods must not repeat", 422)
        b.online_ordering_payment_methods = list(body.payment_methods)
    if body.prep_minutes is not None:
        b.online_ordering_prep_minutes = body.prep_minutes
    fields = body.model_fields_set
    if "online_payment_enabled" in fields or "online_payment_provider" in fields:
        new_enabled = b.online_payment_enabled if body.online_payment_enabled is None else body.online_payment_enabled
        new_provider = b.online_payment_provider if body.online_payment_provider is None else body.online_payment_provider
        online_pay.validate_enable(new_provider, new_enabled, verified=b.online_payment_credentials_verified)
        b.online_payment_enabled = new_enabled
        b.online_payment_provider = new_provider
    if body.online_payment_expiry_minutes is not None:
        b.online_payment_expiry_minutes = body.online_payment_expiry_minutes
    for fld in ("support_phone", "support_whatsapp", "support_email"):
        if fld in fields:  # an explicit null clears it
            setattr(b, fld, getattr(body, fld))
    await db.flush()
    after = _settings_out(b).model_dump(mode="json")
    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
        action="online_ordering.settings_updated", target_type="business", target_id=b.id,
        diff_json={"before": before, "after": after},
    ))
    await db.commit()
    await db.refresh(b)
    return _settings_out(b)


def _qr(url: str):
    import segno  # pure-python, no system deps
    return segno.make(url, error="m")


@manager_router.get("/qr.svg")
async def qr_svg(user: AuthUser = Depends(require_owner_or_manager), db: AsyncSession = Depends(get_db)):
    b = await _own_business(db, user)
    buf = io.BytesIO()
    _qr(_public_url(b.slug)).save(buf, kind="svg", scale=10, border=4, xmldecl=False, svgns=True)
    return Response(buf.getvalue(), media_type="image/svg+xml",
                    headers={"Content-Disposition": f'attachment; filename="{b.slug}-order-qr.svg"'})


@manager_router.get("/qr.png")
async def qr_png(
    scale: int = Query(default=16, ge=4, le=40),
    user: AuthUser = Depends(require_owner_or_manager), db: AsyncSession = Depends(get_db),
):
    b = await _own_business(db, user)
    buf = io.BytesIO()
    _qr(_public_url(b.slug)).save(buf, kind="png", scale=scale, border=4)
    return Response(buf.getvalue(), media_type="image/png",
                    headers={"Content-Disposition": f'attachment; filename="{b.slug}-order-qr.png"'})


@manager_router.get("/summary", response_model=SummaryOut)
async def summary(
    days: int = Query(default=30, ge=1, le=366),
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """Online (WEB) vs in-person sales. Cancelled/voided orders are excluded
    from sales; marketplace orders (Uber Eats etc.) are not in-person."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    from shared.enums import IN_STORE_ORDER_SOURCES
    in_person_sources = sorted(s for s in IN_STORE_ORDER_SOURCES if s != OrderSource.WEB.value)
    # An unpaid online order (PENDING_PAYMENT) is not a sale until a verified payment releases it.
    counted = Order.status.notin_((OrderStatus.CANCELLED.value, OrderStatus.PENDING_PAYMENT.value)) & (
        Order.payment_status.notin_(("VOIDED", "REFUNDED")))
    is_web = Order.source == OrderSource.WEB.value
    is_in_person = Order.source.in_(in_person_sources)
    row = (await db.execute(select(
        func.count(Order.id).filter(counted & is_web),
        func.coalesce(func.sum(Order.total_cents).filter(counted & is_web), 0),
        func.count(Order.id).filter(counted & is_in_person),
        func.coalesce(func.sum(Order.total_cents).filter(counted & is_in_person), 0),
    ).where(Order.business_id == user.business_id, Order.created_at >= since))).one()
    open_web = (await db.execute(select(func.count(Order.id)).where(
        Order.business_id == user.business_id, Order.source == OrderSource.WEB.value,
        Order.status.in_(("NEW", "ACCEPTED", "IN_PROGRESS", "READY")),
    ))).scalar_one()
    on, on_c, ip, ip_c = (int(x or 0) for x in row)
    return SummaryOut(days=days, online_orders=on, online_sales_cents=on_c, in_person_orders=ip,
                      in_person_sales_cents=ip_c, total_orders=on + ip, total_sales_cents=on_c + ip_c,
                      online_open_orders=int(open_web or 0))
