"""Online-payment routes for the public storefront.

Public (no auth), under /v1/online:
  POST /online/track/{token}/payment/refresh      authenticated status poll (never the return URL)
  POST /online/payments/simulated/webhook         SIMULATED provider's signed webhook   (non-production only)
  GET  /online/simulated-checkout/{reference}     SIMULATED hosted checkout page         (non-production only)
  POST /online/simulated-checkout/{reference}/{outcome}  success | fail | cancel         (non-production only)

Real providers (Yoco/PayFast/iKhoka/Stitch) post to the existing /v1/payments/webhooks/{provider}/{business_id};
those handlers route an ``online_pay:<reference>`` payment here (routes_payments.py).

Manager (JWT, owner/manager), under /v1/business/online-ordering:
  GET /payments/reconciliation   paid / pending / flagged online payments and external refunds

Tenant isolation: public routes resolve the payment by its unguessable reference (or the order's tracking
token) and take business_id from that row, never from the request. Manager queries filter by the JWT's
business_id only.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.v1.routes_online_ordering import (
    TOKEN_RE, TRACK_IP_LIMIT, TRACK_MISS_LIMIT, TRACK_TOKEN_LIMIT, TrackingPayment, _client_ip, _hit,
)
from backend.app.core.errors import NotFoundError
from backend.app.core.ratelimit import limiter
from backend.app.core.rbac import AuthUser, require_owner_or_manager
from backend.app.db.session import get_db
from backend.app.payments import online as online_pay
from backend.app.payments import simulated
from shared.models.business import Business
from shared.models.online_ordering import OnlineOrder
from shared.models.online_payment import OnlinePayment, OnlinePaymentEvent
from shared.models.order import Order
from shared.models.order_refund import OrderRefund

logger = logging.getLogger("nextgen.payments.online")

public_router = APIRouter(prefix="/online", tags=["online-payments-public"])
manager_router = APIRouter(prefix="/business/online-ordering/payments", tags=["online-payments-manager"])

_SIM_STATUS = {"SUCCESS": "PAID", "FAILED": "FAILED", "CANCELLED": "CANCELLED"}
_OUTCOME_TO_SIM = {"success": "SUCCESS", "fail": "FAILED", "cancel": "CANCELLED"}


# ── public: authenticated status poll ────────────────────────────────────────

class RefreshOut(BaseModel):
    status: str
    payment_status: str
    payment: TrackingPayment | None = None


@public_router.post("/track/{token}/payment/refresh", response_model=RefreshOut)
@limiter.shared_limit(TRACK_IP_LIMIT, scope="online_track_refresh")
async def refresh_payment(token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Ask the provider (server to server) where this order's payment stands. Only a provider that can
    answer authoritatively, with a matching amount/currency, can move the order to paid here."""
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
        .where(OnlineOrder.tracking_token == token)
    )).one_or_none()
    if row is None:
        _hit(TRACK_MISS_LIMIT, "online_track_miss", ip, code="TOO_MANY_REQUESTS",
             message="Too many lookups. Please wait a moment.")
        raise NotFoundError("Order")
    _, order, business = row
    payment = (await db.execute(select(OnlinePayment).where(
        OnlinePayment.order_id == order.id, OnlinePayment.business_id == order.business_id))).scalar_one_or_none()
    if payment is not None and payment.status == "PENDING":
        if payment.expires_at <= datetime.now(timezone.utc):
            await online_pay.expire_overdue(db)
        else:
            await online_pay.poll_status(db, payment, business)
        await db.refresh(order)
        await db.refresh(payment)
    return RefreshOut(
        status=order.status, payment_status=order.payment_status,
        payment=(TrackingPayment(provider=payment.provider, status=payment.status, expires_at=payment.expires_at,
                                 redirect_url=payment.redirect_url if payment.status == "PENDING" else None)
                 if payment else None))


# ── SIMULATED provider (local / test only) ───────────────────────────────────

async def process_simulated_webhook(db: AsyncSession, raw: bytes, signature: str | None) -> dict:
    """Verify the signature, then settle through the same state machine every provider uses."""
    if not simulated.verify_signature(raw, signature):
        raise HTTPException(status_code=400, detail="Invalid signature")
    try:
        payload = json.loads(raw)
        event_id = str(payload["event_id"])
        reference = str(payload["reference"])
        outcome = _SIM_STATUS[str(payload["status"]).upper()]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid payload")
    amount = payload.get("amount_cents")
    result = await online_pay.apply_event(
        db, provider="SIMULATED", event_id=event_id, reference=reference, outcome=outcome,
        amount_cents=int(amount) if isinstance(amount, int) and not isinstance(amount, bool) else None,
        currency=payload.get("currency"),
        provider_reference=str(payload.get("provider_reference") or f"SIM-{event_id}")[:255], source="WEBHOOK")
    return {"received": True, "result": result}


_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SIMULATED payment</title>
<style>body{{font-family:system-ui,sans-serif;max-width:28rem;margin:2rem auto;padding:0 1rem}}
.banner{{background:#fde68a;border:2px solid #b45309;padding:.75rem;border-radius:.5rem;font-weight:600}}
button{{display:block;width:100%;padding:.8rem;margin:.5rem 0;font-size:1rem;border-radius:.4rem;border:1px solid #444}}
</style></head><body>
<p class="banner">SIMULATED PAYMENT - local/test only. No real money moves.</p>
<h1>{amount}</h1><p>Reference: <code>{reference}</code></p>{body}
</body></html>"""


def _page_headers(return_origin: str | None = None) -> dict:
    # Chrome checks form-action against the redirect that follows the POST, so the validated
    # return origin (fixed at payment creation, never request input) must be allowed as well.
    action = f"'self' {return_origin}" if return_origin else "'self'"
    return {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "X-Frame-Options": "DENY",
            "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; form-action {action}"}


async def _sim_payment(db: AsyncSession, reference: str) -> OnlinePayment:
    p = (await db.execute(select(OnlinePayment).where(
        OnlinePayment.reference == reference, OnlinePayment.provider == "SIMULATED"))).scalar_one_or_none()
    if p is None:
        raise HTTPException(status_code=404, detail="Unknown payment")
    return p


def _mount_simulated() -> None:
    @public_router.post("/payments/simulated/webhook", include_in_schema=False)
    async def simulated_webhook(request: Request, db: AsyncSession = Depends(get_db)):
        return await process_simulated_webhook(db, await request.body(), request.headers.get(simulated.SIGNATURE_HEADER))

    @public_router.get("/simulated-checkout/{reference}", include_in_schema=False, response_class=HTMLResponse)
    async def simulated_checkout_page(reference: str, db: AsyncSession = Depends(get_db)):
        p = await _sim_payment(db, reference)
        amount = f"{p.currency} {p.amount_cents / 100:.2f}"
        if p.status != "PENDING":
            body = f"<p>This payment is {html.escape(p.status)}.</p>"
        else:
            ref = quote(p.reference, safe="")
            body = "".join(
                f'<form method="post" action="/v1/online/simulated-checkout/{ref}/{o}">'
                f"<button type=\"submit\">Simulate {o}</button></form>"
                for o in ("success", "fail", "cancel"))
        return HTMLResponse(_PAGE.format(amount=html.escape(amount), reference=html.escape(p.reference), body=body),
                            headers=_page_headers(p.return_origin))

    @public_router.post("/simulated-checkout/{reference}/{outcome}", include_in_schema=False)
    async def simulated_checkout_outcome(reference: str, outcome: Literal["success", "fail", "cancel"],
                                         db: AsyncSession = Depends(get_db)):
        p = await _sim_payment(db, reference)
        sim = _OUTCOME_TO_SIM[outcome]
        if p.status == "PENDING" and not p.provider_status:
            p.provider_status = sim  # the provider side's own record (what a status poll would read)
            await db.commit()
        body = json.dumps({
            "event_id": uuid.uuid4().hex, "reference": p.reference, "status": sim,
            "amount_cents": p.amount_cents, "currency": p.currency}).encode()
        await process_simulated_webhook(db, body, simulated.sign_body(body))
        # The page only redirects. Whether the order is paid was decided by the verified event above.
        return RedirectResponse(
            f"{p.return_origin}/payment/return?ref={quote(p.reference, safe='')}&result={outcome}", status_code=303,
            headers=_page_headers())


if simulated.simulated_enabled():
    _mount_simulated()


# ── manager: reconciliation ──────────────────────────────────────────────────

class ReconPayment(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    order_number: str
    reference: str
    provider: str
    provider_reference: str | None
    status: str
    amount_cents: int
    currency: str
    order_status: str
    order_payment_status: str
    matches_order_total: bool
    flag_reason: str | None
    location_id: uuid.UUID | None
    created_at: datetime
    paid_at: datetime | None
    expires_at: datetime


class ReconFlag(BaseModel):
    payment_id: uuid.UUID
    order_number: str
    reference: str
    reason: str
    outcome: str
    amount_cents: int | None
    created_at: datetime


class ReconExternalRefund(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    order_number: str
    amount_cents: int
    method: str | None
    external_reference: str | None
    reason: str
    location_id: uuid.UUID | None
    created_at: datetime


class ReconExternalRefunds(BaseModel):
    count: int
    total_cents: int
    by_method: dict[str, int]
    items: list[ReconExternalRefund]


class ReconTotals(BaseModel):
    paid_count: int = 0
    paid_cents: int = 0
    pending_count: int = 0
    pending_cents: int = 0
    failed_count: int = 0
    cancelled_count: int = 0
    expired_count: int = 0
    flagged_count: int = 0


class ReconOut(BaseModel):
    payments: list[ReconPayment]
    totals: ReconTotals
    flagged: list[ReconFlag]
    external_refunds: ReconExternalRefunds


@manager_router.get("/reconciliation", response_model=ReconOut)
async def reconciliation(
    date_from: date | None = Query(default=None), date_to: date | None = Query(default=None),
    location_id: uuid.UUID | None = Query(default=None), provider: str | None = Query(default=None, max_length=32),
    user: AuthUser = Depends(require_owner_or_manager), db: AsyncSession = Depends(get_db),
):
    """Paid online orders against provider references, pending sessions, flagged anomalies (amount/currency
    mismatch, duplicate payment, paid after expiry: manual refund needed) and externally recorded refunds."""
    bid = user.business_id
    conds = [OnlinePayment.business_id == bid]
    rconds = [OrderRefund.business_id == bid, OrderRefund.kind == "EXTERNAL"]
    if date_from:
        start = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
        conds.append(OnlinePayment.created_at >= start)
        rconds.append(OrderRefund.created_at >= start)
    if date_to:
        end = datetime.combine(date_to, time.min, tzinfo=timezone.utc) + timedelta(days=1)
        conds.append(OnlinePayment.created_at < end)
        rconds.append(OrderRefund.created_at < end)
    if location_id:
        conds.append(OnlinePayment.location_id == location_id)
        rconds.append(OrderRefund.location_id == location_id)
    if provider:
        conds.append(OnlinePayment.provider == provider.upper())

    rows = (await db.execute(
        select(OnlinePayment, Order).join(
            Order, (Order.id == OnlinePayment.order_id) & (Order.business_id == OnlinePayment.business_id))
        .where(*conds).order_by(OnlinePayment.created_at.desc()).limit(500))).all()
    payments, totals = [], ReconTotals()
    for p, o in rows:
        payments.append(ReconPayment(
            id=p.id, order_id=o.id, order_number=o.order_number, reference=p.reference, provider=p.provider,
            provider_reference=p.provider_reference, status=p.status, amount_cents=p.amount_cents,
            currency=p.currency, order_status=o.status, order_payment_status=o.payment_status,
            matches_order_total=(p.amount_cents == o.total_cents), flag_reason=p.flag_reason,
            location_id=p.location_id, created_at=p.created_at, paid_at=p.paid_at, expires_at=p.expires_at))
        if p.status == "PAID":
            totals.paid_count += 1
            totals.paid_cents += p.amount_cents
        elif p.status == "PENDING":
            totals.pending_count += 1
            totals.pending_cents += p.amount_cents
        elif p.status == "FAILED":
            totals.failed_count += 1
        elif p.status == "CANCELLED":
            totals.cancelled_count += 1
        elif p.status == "EXPIRED":
            totals.expired_count += 1

    flag_rows = (await db.execute(
        select(OnlinePaymentEvent, OnlinePayment, Order)
        .join(OnlinePayment, OnlinePayment.id == OnlinePaymentEvent.payment_id)
        .join(Order, (Order.id == OnlinePayment.order_id) & (Order.business_id == OnlinePayment.business_id))
        .where(*conds, OnlinePaymentEvent.business_id == bid, OnlinePaymentEvent.outcome.like("FLAGGED_%"))
        .order_by(OnlinePaymentEvent.created_at.desc()).limit(200))).all()
    flagged = [ReconFlag(
        payment_id=p.id, order_number=o.order_number, reference=p.reference,
        reason=online_pay.FLAG_BY_RESULT.get(e.outcome, e.outcome), outcome=e.outcome,
        amount_cents=e.amount_cents, created_at=e.created_at) for e, p, o in flag_rows]
    totals.flagged_count = len(flagged)

    ext_rows = (await db.execute(
        select(OrderRefund, Order.order_number)
        .join(Order, (Order.id == OrderRefund.order_id) & (Order.business_id == OrderRefund.business_id))
        .where(*rconds, OrderRefund.status.in_(("COMPLETED", "PENDING")))
        .order_by(OrderRefund.created_at.desc()).limit(500))).all()
    by_method: dict[str, int] = {}
    items = []
    for r, number in ext_rows:
        by_method[r.method or "OTHER"] = by_method.get(r.method or "OTHER", 0) + r.amount_cents
        items.append(ReconExternalRefund(
            id=r.id, order_id=r.order_id, order_number=number, amount_cents=r.amount_cents, method=r.method,
            external_reference=r.external_reference, reason=r.reason, location_id=r.location_id,
            created_at=r.created_at))
    return ReconOut(
        payments=payments, totals=totals, flagged=flagged,
        external_refunds=ReconExternalRefunds(
            count=len(items), total_cents=sum(i.amount_cents for i in items), by_method=by_method, items=items))
