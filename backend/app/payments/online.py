"""
Online payments for the PUBLIC storefront (/v1/online/*) ONLY.

Reuses the provider framework (backend/app/payments: interface, registry, mock/Yoco/PayFast/
iKhoka/Stitch webhook handlers). The physical POS payment flow, WhatsApp pay-by-link and the
POS Pay-by-Link intents are untouched.

State machine (one ``online_payments`` row per online-paid order):

    order PENDING_PAYMENT / payment PENDING
        --verified paid, amount+currency match, before expiry-->  order NEW / payment PAID
        --failed | cancelled (provider event, or staff cancel)-->  order CANCELLED / FAILED | CANCELLED
        --deadline passes (sweep, or the late event itself)------>  order CANCELLED / EXPIRED

"Paid" is only ever decided here, from (a) a webhook whose signature the route has verified, or
(b) an authenticated server-to-server status query. The customer's return URL, query strings and
anything the browser sends are never an input. Money that arrives when the order can no longer be
fulfilled (second success, success after expiry/failure, amount or currency mismatch) is FLAGGED
for manual review/refund, never silently accepted and never double-counted.
"""

from __future__ import annotations

import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import get_settings
from backend.app.core.errors import AppError
from backend.app.payments.base import NotConfigured
from backend.app.payments.registry import get_provider
from shared.models.business import Business
from shared.models.location import BusinessDomain, BusinessLocation
from shared.models.online_payment import OnlinePayment, OnlinePaymentEvent
from shared.models.order import Order, OrderEvent

logger = logging.getLogger("nextgen.payments.online")

# Providers a business may be configured with for online payment. SIMULATED is local/test only.
# IKHOKA and STITCH are deliberately NOT here (review finding M1): their webhook parsers return
# amount_cents=None, so apply_event would flag every payment AMOUNT_MISMATCH and an online order
# could never settle. Re-add each only once its webhook parses and verifies the paid amount.
ONLINE_PROVIDER_NAMES = ("SIMULATED", "YOCO", "PAYFAST", "CAPITEC")
ONLINE_PROVIDERS_PENDING_AMOUNT_PARSING = ("IKHOKA", "STITCH")
ONLINE_ORDER_PREFIX = "online_pay:"

OPT_ONLINE = "pay_online"
OPT_CASH = "pay_at_collection_cash"
OPT_CARD = "pay_at_collection_card"

REFUND_NOTICE = ("For assistance with refunds, cancellations or payment-related enquiries, "
                 "please contact {name} directly.")

FLAG_BY_RESULT = {
    "FLAGGED_AMOUNT_MISMATCH": "AMOUNT_MISMATCH",
    "FLAGGED_CURRENCY_MISMATCH": "CURRENCY_MISMATCH",
    "FLAGGED_DUPLICATE_PAYMENT": "DUPLICATE_PAYMENT",
    "FLAGGED_AFTER_CLOSE": "PAID_AFTER_CLOSE",
}


def _environment() -> str:
    return get_settings().ENVIRONMENT


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── configuration ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class OnlinePaymentConfig:
    enabled: bool
    provider: str | None
    verified: bool


def effective_config(business: Business, location: BusinessLocation | None) -> OnlinePaymentConfig:
    enabled = business.online_payment_enabled
    provider = business.online_payment_provider
    if location is not None:
        if location.online_payment_enabled is not None:
            enabled = location.online_payment_enabled
        if location.online_payment_provider:
            provider = location.online_payment_provider
    return OnlinePaymentConfig(bool(enabled), provider.upper() if provider else None,
                               bool(business.online_payment_credentials_verified))


def online_payment_available(business: Business, location: BusinessLocation | None) -> bool:
    cfg = effective_config(business, location)
    if not cfg.enabled or cfg.provider not in ONLINE_PROVIDER_NAMES:
        return False
    if _environment() == "production" and (cfg.provider == "SIMULATED" or not cfg.verified):
        return False
    return get_provider(cfg.provider, business) is not None


def checkout_options(business: Business, location: BusinessLocation | None, methods: list[str]) -> list[str]:
    out = []
    if online_payment_available(business, location):
        out.append(OPT_ONLINE)
    if "CASH" in methods:
        out.append(OPT_CASH)
    if "CARD" in methods:
        out.append(OPT_CARD)
    return out


def validate_enable(provider: str | None, enabling: bool, *, verified: bool) -> None:
    """Manager/owner switching online payment on (or changing the provider while on)."""
    if provider is not None and provider.upper() in ONLINE_PROVIDERS_PENDING_AMOUNT_PARSING:
        raise AppError("PAYMENT_PROVIDER_NOT_ALLOWED",
                       f"{provider.upper()} cannot be used for online ordering yet: its payment "
                       "notifications do not carry a verifiable paid amount, so orders could not be "
                       "confirmed. Choose another provider.", 422)
    if provider is not None and provider.upper() not in ONLINE_PROVIDER_NAMES:
        raise AppError("PAYMENT_PROVIDER_NOT_ALLOWED", "That payment provider is not supported", 422)
    if not enabling:
        return
    if not provider:
        raise AppError("PAYMENT_PROVIDER_REQUIRED", "Choose a payment provider first", 422)
    if _environment() == "production":
        if provider.upper() == "SIMULATED":
            raise AppError("PAYMENT_PROVIDER_NOT_ALLOWED", "The simulated provider cannot be used in production", 422)
        if not verified:
            raise AppError("PAYMENT_CREDENTIALS_NOT_VERIFIED",
                           "Online payment cannot be enabled until the provider credentials have been verified "
                           "by NextGen. Contact support.", 422)


def support_contact(business: Business, location: BusinessLocation | None) -> dict:
    def pick(field: str):
        v = getattr(location, field, None) if location is not None else None
        return (v or getattr(business, field, None)) or None
    return {"phone": pick("support_phone"), "whatsapp": pick("support_whatsapp"), "email": pick("support_email")}


def refund_notice(business: Business) -> str:
    return REFUND_NOTICE.format(name=business.brand_display_name or business.name)


# ── return origin (no open redirect) ─────────────────────────────────────────

def _origin_of(url: str) -> str | None:
    """'https://host[:port]' only when `url` is exactly an origin (no path/query/userinfo)."""
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    if p.scheme not in ("https", "http") or not p.hostname or p.username or p.password:
        return None
    if p.path not in ("", "/") or p.query or p.fragment:
        return None
    host = p.hostname.lower()
    port = f":{p.port}" if p.port else ""
    return f"{p.scheme}://{host}{port}"


def normalise_origin(raw: str | None) -> str | None:
    if not raw or raw != raw.strip():
        return None
    o = _origin_of(raw)
    if o is None or raw.rstrip("/").lower() != o:
        return None
    return o


async def allowed_return_origins(db: AsyncSession, business: Business) -> set[str]:
    s = get_settings()
    out: set[str] = set()
    for raw in [s.ONLINE_ORDERING_PUBLIC_BASE_URL, *s.ALLOWED_ORIGINS.split(","),
                *(s.ONLINE_PAYMENT_RETURN_ORIGINS or "").split(",")]:
        o = _origin_of(raw.strip()) if raw and raw.strip() else None
        if o:
            out.add(o)
    hosts = (await db.execute(select(BusinessDomain.hostname).where(
        BusinessDomain.business_id == business.id, BusinessDomain.verified.is_(True)))).scalars().all()
    for h in hosts:
        out.add(f"https://{h}")
        if not h.startswith("www."):
            out.add(f"https://www.{h}")
    return out


async def validate_return_origin(db: AsyncSession, business: Business, raw: str | None) -> str:
    o = normalise_origin(raw)
    if o is None or o not in await allowed_return_origins(db, business):
        raise AppError("INVALID_RETURN_ORIGIN", "That return address is not allowed", 422)
    return o


# ── creating a payment session ───────────────────────────────────────────────

def new_reference(order_number: str) -> str:
    return f"NG-{order_number}-{secrets.token_hex(8).upper()}"[:64]


def prepare_payment(db: AsyncSession, *, order: Order, business: Business, location: BusinessLocation | None,
                    return_origin: str) -> OnlinePayment:
    """Add the PENDING payment row (same transaction as the order). Server-authoritative amount."""
    cfg = effective_config(business, location)
    minutes = int(business.online_payment_expiry_minutes or 15)
    payment = OnlinePayment(
        id=uuid.uuid4(), business_id=business.id, location_id=location.id if location else None,
        order_id=order.id, provider=cfg.provider, reference=new_reference(order.order_number),
        amount_cents=order.total_cents, currency=order.currency, status="PENDING",
        return_origin=return_origin, expires_at=_now() + timedelta(minutes=minutes),
    )
    db.add(payment)
    return payment


async def attach_session(db: AsyncSession, payment: OnlinePayment, business: Business, *, public_base_url: str) -> None:
    """Ask the provider for the hosted-checkout URL. On failure the order is cancelled (nothing was charged)."""
    provider = get_provider(payment.provider, business)
    try:
        if provider is None:
            raise NotConfigured(payment.provider)
        session = await provider.create_online_session(
            business, reference=payment.reference, amount_cents=payment.amount_cents, currency=payment.currency,
            return_origin=payment.return_origin, public_base_url=public_base_url)
        if not session or not session.redirect_url:
            raise NotConfigured("provider returned no checkout URL")
    except Exception as exc:  # NotConfigured, provider/network error: fail closed
        logger.warning("online payment session failed for %s via %s: %s", payment.reference, payment.provider,
                       type(exc).__name__)
        order = (await db.execute(select(Order).where(
            Order.id == payment.order_id, Order.business_id == payment.business_id).with_for_update())).scalar_one()
        await _close_unpaid(db, payment, order, business.inventory_enabled, "FAILED",
                            "Payment provider unavailable")
        await db.commit()
        raise AppError("PAYMENT_PROVIDER_UNAVAILABLE",
                       "Online payment is not available right now. Please pay at collection or try again.", 503)
    payment.redirect_url = session.redirect_url
    payment.provider_session_id = session.provider_session_id
    await db.commit()


# ── state machine ────────────────────────────────────────────────────────────

async def _close_unpaid(db: AsyncSession, payment: OnlinePayment, order: Order, inventory_enabled: bool,
                        new_status: str, reason: str, *, actor: uuid.UUID | None = None) -> None:
    """PENDING -> FAILED | CANCELLED | EXPIRED and cancel the order (stock restored: nothing was cooked)."""
    now = _now()
    payment.status = new_status
    payment.closed_at = now
    if order.status == "PENDING_PAYMENT":
        old = order.status
        order.status = "CANCELLED"
        order.payment_status = new_status
        order.cancelled_reason = reason
        db.add(OrderEvent(order_id=order.id, business_id=order.business_id, old_status=old,
                          new_status="CANCELLED", changed_by_user_id=actor, reason=reason))
        from backend.app.inventory.cancellation import reverse_consumption_on_cancel
        await reverse_consumption_on_cancel(
            db, business_id=order.business_id, inventory_enabled=bool(inventory_enabled),
            order_id=order.id, previous_status=old, created_by_user_id=actor)


def _flag(payment: OnlinePayment, reason: str) -> None:
    payment.flag_reason = reason


async def _record_event(db: AsyncSession, *, provider: str, event_id: str, payment: OnlinePayment | None,
                        source: str, outcome: str, amount_cents: int | None, currency: str | None) -> None:
    db.add(OnlinePaymentEvent(
        provider=provider, event_id=event_id[:128], business_id=payment.business_id if payment else None,
        payment_id=payment.id if payment else None, source=source, outcome=outcome,
        amount_cents=amount_cents, currency=currency))


async def apply_event(
    db: AsyncSession, *, provider: str, event_id: str, reference: str, outcome: str,
    amount_cents: int | None, currency: str | None, provider_reference: str | None, source: str = "WEBHOOK",
    business_id: uuid.UUID | None = None,
) -> str:
    """Apply one VERIFIED provider event. Returns a result code; commits.

    ``outcome`` is PAID | FAILED | CANCELLED. The caller has already authenticated the event
    (webhook signature / authenticated status query); business_id comes from the payment row,
    never from the payload. Idempotent per (provider, event_id)."""
    provider = provider.upper()
    # Lock order is ORDER then PAYMENT everywhere (staff cancel locks the order first): find the
    # payment unlocked, lock its order, then lock + refresh the payment.
    payment = (await db.execute(select(OnlinePayment).where(
        OnlinePayment.reference == reference, OnlinePayment.provider == provider))).scalar_one_or_none()
    if payment is not None and (business_id is None or payment.business_id == business_id):
        order = (await db.execute(select(Order).where(
            Order.id == payment.order_id, Order.business_id == payment.business_id).with_for_update()
        )).scalar_one()
        payment = (await db.execute(select(OnlinePayment).where(OnlinePayment.id == payment.id)
                                    .with_for_update().execution_options(populate_existing=True))).scalar_one()
    if payment is None or (business_id is not None and payment.business_id != business_id):
        # A provider webhook is verified with ONE business's secret (its URL carries that business_id):
        # it may only settle that business's own payments.
        await db.rollback()
        return "UNKNOWN_REFERENCE"

    seen = (await db.execute(select(OnlinePaymentEvent.id).where(
        OnlinePaymentEvent.provider == provider, OnlinePaymentEvent.event_id == event_id[:128]))).first()
    if seen is not None:
        await db.rollback()
        return "DUPLICATE_EVENT"

    inventory_enabled = bool((await db.execute(select(Business.inventory_enabled).where(
        Business.id == payment.business_id))).scalar_one())
    now = _now()
    result: str

    if outcome == "PAID":
        if payment.status == "PAID":
            if provider_reference and payment.provider_reference == provider_reference:
                result = "DUPLICATE_NOTIFICATION"  # same charge, notified again: benign
            else:
                _flag(payment, "DUPLICATE_PAYMENT")
                result = "FLAGGED_DUPLICATE_PAYMENT"
        elif payment.status != "PENDING":
            _flag(payment, "PAID_AFTER_CLOSE")
            result = "FLAGGED_AFTER_CLOSE"
        elif payment.expires_at <= now or order.status != "PENDING_PAYMENT":
            if payment.status == "PENDING":
                await _close_unpaid(db, payment, order, inventory_enabled, "EXPIRED", "Payment not received in time")
            _flag(payment, "PAID_AFTER_CLOSE")
            result = "FLAGGED_AFTER_CLOSE"
        elif amount_cents is None or int(amount_cents) != int(payment.amount_cents) \
                or int(payment.amount_cents) != int(order.total_cents):
            _flag(payment, "AMOUNT_MISMATCH")
            result = "FLAGGED_AMOUNT_MISMATCH"
        elif currency and str(currency).upper() != (payment.currency or "ZAR").upper():
            _flag(payment, "CURRENCY_MISMATCH")
            result = "FLAGGED_CURRENCY_MISMATCH"
        else:
            payment.status = "PAID"
            payment.paid_at = now
            payment.closed_at = now
            payment.provider_reference = provider_reference
            old = order.status
            order.status = "NEW"
            order.payment_status = "PAID"
            order.paid_at = now
            order.payment_reference = provider_reference or payment.reference
            order.confirmed_at = now
            db.add(OrderEvent(order_id=order.id, business_id=order.business_id, old_status=old, new_status="NEW",
                              changed_by_user_id=None,
                              reason=f"Online payment confirmed via {provider} ({source.lower()})"))
            result = "PAID"
    elif outcome in ("FAILED", "CANCELLED"):
        if payment.status == "PENDING":
            await _close_unpaid(db, payment, order, inventory_enabled, outcome,
                                "Online payment failed" if outcome == "FAILED" else "Online payment cancelled")
            result = outcome
        elif payment.status == "PAID":
            result = "IGNORED_ALREADY_PAID"
        else:
            result = "IGNORED_ALREADY_CLOSED"
    else:
        await db.rollback()
        return "IGNORED_UNKNOWN_OUTCOME"

    await _record_event(db, provider=provider, event_id=event_id, payment=payment, source=source,
                        outcome=result, amount_cents=amount_cents, currency=currency)
    await db.commit()
    if result == "PAID":
        await _after_paid(db, payment.business_id, payment.order_id)
    return result


async def _after_paid(db: AsyncSession, business_id: uuid.UUID, order_id: uuid.UUID) -> None:
    """Best-effort side effects once the order is genuinely paid and released to the kitchen."""
    try:
        order = (await db.execute(select(Order).where(
            Order.id == order_id, Order.business_id == business_id))).scalar_one()
        business = (await db.execute(select(Business).where(Business.id == business_id))).scalar_one()
        loc = None
        if order.location_id:
            loc = (await db.execute(select(BusinessLocation).where(
                BusinessLocation.id == order.location_id, BusinessLocation.business_id == business_id)
            )).scalar_one_or_none()
        prep = (loc.prep_minutes if loc and loc.prep_minutes else business.online_ordering_prep_minutes)
        order.estimated_ready_at = _now() + timedelta(minutes=prep)
        await db.commit()
        try:
            from backend.app.bot.usage_tracker import increment_usage
            await increment_usage(db, business.id, business.timezone, orders_created=1,
                                  revenue_cents=order.total_cents)
            await db.commit()
        except Exception:
            logger.warning("Failed to record usage for online-paid order %s", order_id)
        from backend.app.db.session import get_redis
        redis = await get_redis()
        await redis.publish(f"orders:{business_id}", json.dumps({
            "type": "new_order", "order_id": str(order_id), "order_number": order.order_number,
            "status": order.status, "source": order.source, "total_cents": order.total_cents,
            "created_at": order.created_at.isoformat(),
            "location_id": str(order.location_id) if order.location_id else None,
        }))
    except Exception:
        logger.warning("post-payment side effects failed for order %s", order_id)


async def expire_overdue(db: AsyncSession, *, now: datetime | None = None, limit: int = 200) -> int:
    """Sweep: PENDING payments past their deadline -> EXPIRED, order CANCELLED, stock restored.
    Safe to run concurrently (SKIP LOCKED) and repeatedly. Returns how many were expired."""
    now = now or _now()
    # Lock order is ORDER then PAYMENT (same as staff cancel / apply_event): list candidates
    # unlocked, then per row lock the order, then the payment (SKIP LOCKED + re-check).
    rows = (await db.execute(select(OnlinePayment.id, OnlinePayment.order_id, OnlinePayment.business_id).where(
        OnlinePayment.status == "PENDING", OnlinePayment.expires_at <= now,
    ).order_by(OnlinePayment.expires_at).limit(limit))).all()
    n = 0
    for pid, order_id, business_id in rows:
        order = (await db.execute(select(Order).where(
            Order.id == order_id, Order.business_id == business_id).with_for_update())).scalar_one()
        payment = (await db.execute(select(OnlinePayment).where(
            OnlinePayment.id == pid, OnlinePayment.status == "PENDING", OnlinePayment.expires_at <= now)
            .with_for_update(skip_locked=True).execution_options(populate_existing=True))).scalar_one_or_none()
        if payment is None:  # settled / closed / taken by another sweeper meanwhile
            await db.rollback()
            continue
        inv = bool((await db.execute(select(Business.inventory_enabled).where(
            Business.id == business_id))).scalar_one())
        await _close_unpaid(db, payment, order, inv, "EXPIRED", "Payment not received in time")
        await db.commit()
        n += 1
    return n


async def close_for_staff_cancel(db: AsyncSession, order: Order, *, actor: uuid.UUID | None) -> None:
    """Staff cancelled a PENDING_PAYMENT order: close its payment session so a late payment is flagged."""
    payment = (await db.execute(select(OnlinePayment).where(
        OnlinePayment.order_id == order.id, OnlinePayment.business_id == order.business_id,
        OnlinePayment.status == "PENDING").with_for_update())).scalar_one_or_none()
    if payment is not None:
        payment.status = "CANCELLED"
        payment.closed_at = _now()
        order.payment_status = "CANCELLED"


async def poll_status(db: AsyncSession, payment: OnlinePayment, business: Business) -> str | None:
    """Authenticated server-to-server status check (not the customer return URL). Providers that
    cannot answer (no ``query_online_status``) never mark anything paid through this path."""
    if payment.status != "PENDING":
        return None
    provider = get_provider(payment.provider, business)
    if provider is None:
        return None
    try:
        st = await provider.query_online_status(payment, business)
    except NotConfigured:
        return None
    except Exception:
        logger.warning("status poll failed for %s", payment.reference)
        return None
    if st is None or st.outcome == "PENDING":
        return None
    return await apply_event(
        db, provider=payment.provider, event_id=st.event_id or f"poll:{payment.reference}:{st.outcome}",
        reference=payment.reference, outcome=st.outcome, amount_cents=st.amount_cents, currency=st.currency,
        provider_reference=st.provider_reference, source="POLL")


def public_payment_view(payment: OnlinePayment | None, *, include_reference: bool = False) -> dict | None:
    """What the public (token holder / checkout response) may see: no provider internals."""
    if payment is None:
        return None
    out = {"provider": payment.provider, "status": payment.status, "expires_at": payment.expires_at,
           "redirect_url": payment.redirect_url if payment.status == "PENDING" else None}
    if include_reference:
        out["reference"] = payment.reference
    return out
