"""
Order routes — list (live + history), detail, status update.
Staff, Manager, and Owner can access. Status transitions are validated.
"""

import uuid
from datetime import datetime, timezone

from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import AliasChoices, BaseModel, Field, model_validator
from sqlalchemy import select, func, and_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import get_settings
from backend.app.core.errors import AppError, InvalidTransitionError, NotFoundError
from backend.app.pos.locations import (
    CROSS_LOCATION_ROLES,
    PosLocationContext,
    assert_can_mutate_order_location,
    pos_location_context,
)
from backend.app.core.ownership import require_owned
from backend.app.core.pagination import CursorParams, PaginatedResponse, PaginationMeta, encode_cursor
from backend.app.core.rbac import AuthUser, require_owner_or_manager, require_staff_or_above
from backend.app.db.session import get_db
from backend.app.pos.pricing import POSAddOnSelection, POSItemInput, resolve_pos_items
from backend.app.receipts.whatsapp_receipt import (
    ReceiptDestinationUnavailable,
    resolve_receipt_customer_and_phone,
    send_digital_receipt,
)
from backend.app.utils.phone import normalize_sa_mobile
from shared.enums import ORDER_STATUS_TRANSITIONS, AuditScope, OrderSource, OrderStatus
from backend.app.payments.base import NotConfigured
from backend.app.payments.refunds import active_refunded_cents, refund_by_key
from backend.app.payments.registry import get_provider
from shared.models.audit import AuditEvent
from shared.models.business import Business
from shared.models.order import Order, OrderEvent, OrderItem
from shared.models.online_payment import OnlinePayment
from shared.models.order_refund import OrderRefund
from shared.models.pos_payment import POSPaymentAllocation
from shared.models.till import TillSession, TillSessionOperator
from shared.pricing.engine import apply_vat_to_total
from shared.utils import format_order_number

settings = get_settings()

router = APIRouter(prefix="/business/orders", tags=["orders"])


# ── Schemas ──────────────────────────────────────────────────────────────────

class OrderItemResponse(BaseModel):
    id: uuid.UUID
    menu_item_id: uuid.UUID | None = None
    name_snapshot: str
    unit_price_cents: int
    quantity: int
    line_total_cents: int
    options_snapshot: dict | None
    add_ons_snapshot: list | None = None
    selected_options_snapshot: list | None = None
    removed_ingredients_snapshot: list | None = None
    special_instructions: str | None
    # BUG-0016 fix — True for a manually-typed name+price_cents line with no
    # catalog backing (unverified, caller-asserted price); False for every
    # other line, which was resolved and priced server-side from the live
    # menu catalog (POS orders, and dashboard orders that set menu_item_id).
    is_ad_hoc_price: bool = False
    is_custom: bool = False
    custom_description: str | None = None
    model_config = {"from_attributes": True}


class PaymentAllocationResponse(BaseModel):
    """
    One settled payment allocation (migration 0055) — only meaningfully
    populated for payment_method == 'SPLIT'; never exposes internal UUIDs
    (payment_link_intent_id) or a raw payment link URL.
    """
    payment_method: str
    amount_cents: int
    cash_tendered_cents: int | None = None
    change_due_cents: int | None = None
    payment_reference: str | None = None
    provider: str | None = None
    paid_at: datetime | None = None
    # Financial-safety closeout (migration 0056). PAY_BY_LINK only — NULL
    # unless this allocation's order has been refunded/voided. See
    # shared/models/pos_payment.py's own comment for the full reasoning:
    # NextGen has no verified-safe way to call a real provider refund API
    # from the till-native refund flow, so this is never set to CONFIRMED
    # automatically — only by a manager's explicit confirmation.
    provider_refund_status: str | None = None
    provider_refund_confirmed_at: datetime | None = None
    model_config = {"from_attributes": True}


class OnlinePaymentStaffView(BaseModel):
    """Online-payment state of a public-storefront order for staff. No card data, no secrets."""
    provider: str
    status: str
    reference: str
    provider_reference: str | None = None
    amount_cents: int
    flag_reason: str | None = None
    expires_at: datetime
    paid_at: datetime | None = None
    model_config = {"from_attributes": True}


class OrderResponse(BaseModel):
    id: uuid.UUID
    order_number: str
    status: str
    payment_status: str
    payment_method: str | None = None
    payment_reference: str | None = None
    payment_link_url: str | None = None
    payment_required: bool = False
    paid_at: datetime | None = None
    order_mode: str
    table_number: str | None = None
    source: str
    # Location the order is for (online orders at a multi-location business,
    # migration 0058b). Read through Order.safe_* so serialising never lazy-loads.
    location_id: uuid.UUID | None = Field(
        default=None, validation_alias=AliasChoices("safe_location_id", "location_id"))
    location_name: str | None = Field(
        default=None, validation_alias=AliasChoices("safe_location_name", "location_name"))
    cash_tendered_cents: int | None = None
    change_due_cents: int | None = None
    till_session_id: uuid.UUID | None = None
    created_by_user_id: uuid.UUID | None = None
    subtotal_cents: int
    delivery_fee_cents: int
    discount_cents: int = 0
    tax_cents: int = 0
    discount_reason: str | None = None
    # Loyalty redemption snapshot (migration 0050). Declared nullable here
    # even though the DB columns are NOT NULL DEFAULT 0/nullable-with-no-
    # default — a test or other caller may hand this schema an Order
    # instance that was constructed directly in Python and never flushed
    # (SQLAlchemy only applies a column's Python-side default at INSERT
    # time), which reads back as None rather than 0 for an unset int column.
    # In production, `db.refresh(order)` always runs first, so these are
    # real values by the time a client sees them.
    loyalty_discount_cents: int | None = 0
    loyalty_reward_id: uuid.UUID | None = None
    loyalty_points_redeemed: int | None = 0
    loyalty_reward_name: str | None = None
    total_cents: int
    currency: str
    refund_reference: str | None = None
    refund_amount_cents: int | None = None
    refunded_at: datetime | None = None
    customer_name: str | None
    phone_number: str | None
    delivery_address: str | None
    estimated_ready_at: datetime | None
    confirmed_at: datetime | None
    accepted_at: datetime | None
    ready_at: datetime | None
    completed_at: datetime | None
    special_instructions: str | None = None
    cancelled_reason: str | None
    items: list[OrderItemResponse] = []
    payment_allocations: list[PaymentAllocationResponse] = []
    # Only for orders paid online through the public storefront (migration 0058g).
    online_payment: OnlinePaymentStaffView | None = None
    created_at: datetime
    updated_at: datetime
    model_config = {"from_attributes": True}


async def _with_online_payments(db: AsyncSession, business_id: uuid.UUID, orders: list[Order]) -> list[OrderResponse]:
    """OrderResponse for each order; online-paid ones carry their payment state (one batched query, and
    none at all when the page has no online-paid order)."""
    responses = [OrderResponse.model_validate(o) for o in orders]
    ids = [o.id for o in orders if o.payment_method == "ONLINE"]
    if ids:
        rows = (await db.execute(select(OnlinePayment).where(
            OnlinePayment.business_id == business_id, OnlinePayment.order_id.in_(ids)))).scalars().all()
        by_order = {p.order_id: p for p in rows}
        for r in responses:
            p = by_order.get(r.id)
            if p is not None:
                r.online_payment = OnlinePaymentStaffView.model_validate(p)
    return responses


class StatusUpdateRequest(BaseModel):
    status: str
    reason: str | None = None
    estimated_ready_minutes: int | None = Field(default=None, ge=1, le=180)


class OrderListParams(BaseModel):
    status: str | None = None
    live: bool = False  # Only active statuses (NEW, ACCEPTED, IN_PROGRESS, READY)
    cursor: str | None = None
    limit: int = Field(default=25, ge=1, le=100)


# ── Create Order (manual / dashboard) ────────────────────────────────────────

class OrderItemAddOnSelection(BaseModel):
    add_on_id: uuid.UUID
    quantity: int = Field(default=1, ge=1, le=99)


class OrderItemCreate(BaseModel):
    """
    Single line item in a manually created (dashboard) order.

    Two mutually exclusive ways to price a line (BUG-0016 fix):

      * Catalog (preferred) — set `menu_item_id` (+ optionally
        `selected_option_ids` / `add_on_selections` / `removed_ingredient_ids`).
        The item, its options and add-ons are resolved and priced
        server-side from this business's live menu catalog, via the exact
        same `backend/app/pos/pricing.py` path POS checkout uses — any
        `price_cents`/`name` the client also sends is ignored. A
        `menu_item_id` belonging to another business, or a disabled/deleted
        item, is rejected (404/422) — see `resolve_pos_items`.

      * Ad hoc (fallback, unchanged legacy behaviour) — omit `menu_item_id`
        and set `name` + `price_cents` for a genuinely one-off line with no
        catalog equivalent (e.g. a hand-typed "delivery surcharge"). This
        price is caller-asserted, not catalog-verified — the resulting
        OrderItem is flagged `is_ad_hoc_price=True` in the response so it
        stays visibly distinct from a catalog-priced line.

    `menu_item_id` is additive/optional specifically so the current
    manager-dashboard "Create Order" form (which only ever sends
    name+price_cents today — no menu picker) keeps working unchanged.
    """
    menu_item_id: uuid.UUID | None = None
    selected_option_ids: dict[str, str] = Field(default_factory=dict)
    add_on_selections: list[OrderItemAddOnSelection] = Field(default_factory=list)
    removed_ingredient_ids: list[str] = Field(default_factory=list)

    name: str | None = Field(default=None, max_length=255)
    price_cents: int | None = Field(
        default=None, ge=0,
        description="Unit price in cents — ad hoc lines only (no menu_item_id); "
                     "ignored when menu_item_id is set",
    )

    qty: int = Field(ge=1, le=999)
    options: dict | None = None
    special_instructions: str | None = None

    @model_validator(mode="after")
    def _validate_pricing_shape(self) -> "OrderItemCreate":
        if self.menu_item_id is None and (not self.name or self.price_cents is None):
            raise ValueError(
                "Each item needs either menu_item_id (catalog-priced) or "
                "both name and price_cents (ad hoc)"
            )
        return self


# Sources this dashboard endpoint may be asked to record an order under.
# Deliberately excludes OrderSource.POS — POS orders are always priced and
# created via POST /business/pos/orders, never claimed here.
_MANUAL_ORDER_SOURCES = (OrderSource.MANUAL, OrderSource.ADMIN, OrderSource.WHATSAPP)


class OrderCreate(BaseModel):
    """Create an order from the dashboard (manual order)."""
    customer_name: str | None = Field(default=None, max_length=255)
    customer_phone: str | None = Field(default=None, max_length=32)
    delivery_address: str | None = None
    items: list[OrderItemCreate] = Field(min_length=1)
    notes: str | None = None
    order_mode: str = Field(default="PICKUP", pattern=r"^(PICKUP|DELIVERY|DINE_IN)$")
    source: str = Field(
        default=OrderSource.MANUAL.value,
        pattern=r"^(" + "|".join(s.value for s in _MANUAL_ORDER_SOURCES) + r")$",
    )


# ── Routes ───────────────────────────────────────────────────────────────────

LIVE_STATUSES = [
    OrderStatus.PENDING_DELIVERY_FEE.value,
    OrderStatus.FEE_SENT.value,
    OrderStatus.NEW.value,
    OrderStatus.ACCEPTED.value,
    OrderStatus.IN_PROGRESS.value,
    OrderStatus.READY.value,
]


# ═════════════════════════════════════════════════════════════════════════════
# NEW: Feature 4 — Create order from dashboard
# ═════════════════════════════════════════════════════════════════════════════

@router.post("", response_model=OrderResponse, status_code=201)
async def create_order(
    body: OrderCreate,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """
    Create a manual order from the dashboard.
    Calculates totals, assigns order number, creates items.

    BUG-0016 fix: catalog-priced items (menu_item_id set) are resolved and
    priced server-side against the live menu, via the same
    `backend/app/pos/pricing.py::resolve_pos_items` POS checkout uses — the
    client's price_cents is never trusted for those lines. Ad hoc lines
    (no menu_item_id) keep the legacy caller-priced behaviour but are
    flagged `is_ad_hoc_price=True`. The order total is run through the same
    VAT engine as POS (`shared/pricing/engine.py::apply_vat_to_total`) so a
    VAT-registered business's manually-created orders carry real tax_cents
    instead of always 0.
    """
    from sqlalchemy import update as sa_update

    # ── Resolve every catalog-priced item against the live menu BEFORE any
    #    mutation — an invalid menu_item_id/option/add-on must never consume
    #    an order number or leave a partial order behind (same rule as POS
    #    checkout). Ad hoc items (no menu_item_id) skip this entirely, so an
    #    all-ad-hoc order (today's only real caller) triggers no extra query.
    catalog_entries = [
        (idx, item) for idx, item in enumerate(body.items) if item.menu_item_id is not None
    ]
    resolved_by_index: dict[int, object] = {}
    if catalog_entries:
        item_inputs = [
            POSItemInput(
                menu_item_id=item.menu_item_id,
                quantity=item.qty,
                selected_option_ids=item.selected_option_ids,
                add_on_selections=[
                    POSAddOnSelection(add_on_id=sel.add_on_id, quantity=sel.quantity)
                    for sel in item.add_on_selections
                ],
                removed_ingredient_ids=item.removed_ingredient_ids,
                special_instructions=item.special_instructions,
            )
            for _, item in catalog_entries
        ]
        resolved_items = await resolve_pos_items(db, user.business_id, item_inputs)
        resolved_by_index = {
            idx: resolved for (idx, _), resolved in zip(catalog_entries, resolved_items)
        }

    # Atomic increment of business order_number_sequence — also pulls the
    # VAT configuration needed below in the same round trip.
    result = await db.execute(
        sa_update(Business)
        .where(Business.id == user.business_id)
        .values(order_number_sequence=Business.order_number_sequence + 1)
        .returning(
            Business.order_number_sequence,
            Business.currency,
            Business.delivery_fee_cents,
            Business.vat_registered,
            Business.vat_rate_basis_points,
            Business.vat_inclusive_pricing,
        )
    )
    row = result.one_or_none()
    if not row:
        raise NotFoundError("Business")

    (
        seq, currency, biz_delivery_fee,
        vat_registered, vat_rate_basis_points, vat_inclusive_pricing,
    ) = row

    # ── Build order item rows (preserving submitted order) and totals ─────
    subtotal_cents = 0
    item_rows: list[dict] = []
    for idx, item in enumerate(body.items):
        resolved = resolved_by_index.get(idx)
        if resolved is not None:
            subtotal_cents += resolved.breakdown.line_total_cents
            item_rows.append(dict(
                menu_item_id=resolved.menu_item_id,
                name_snapshot=resolved.name,
                base_price_cents=resolved.breakdown.base_price_cents,
                option_adjustment_cents=resolved.breakdown.option_adjustment_cents,
                add_on_total_cents=resolved.breakdown.add_on_total_cents,
                unit_price_cents=resolved.breakdown.unit_price_cents,
                quantity=resolved.breakdown.quantity,
                line_total_cents=resolved.breakdown.line_total_cents,
                selected_options_snapshot=resolved.selected_options_snapshot or None,
                add_ons_snapshot=resolved.add_ons_snapshot or None,
                removed_ingredients_snapshot=resolved.removed_ingredients_snapshot or None,
                special_instructions=resolved.special_instructions or body.notes,
                is_ad_hoc_price=False,
            ))
        else:
            line_total = item.qty * item.price_cents
            subtotal_cents += line_total
            item_rows.append(dict(
                menu_item_id=None,
                name_snapshot=item.name,
                base_price_cents=item.price_cents,
                option_adjustment_cents=0,
                add_on_total_cents=0,
                unit_price_cents=item.price_cents,
                quantity=item.qty,
                line_total_cents=line_total,
                options_snapshot=item.options,
                special_instructions=item.special_instructions or body.notes,
                is_ad_hoc_price=True,
            ))

    delivery_fee = biz_delivery_fee if body.order_mode == "DELIVERY" else 0
    net_total_cents = max(0, subtotal_cents + delivery_fee)

    # ── VAT — same engine and same inclusive/exclusive semantics as POS
    #    checkout (shared/pricing/engine.py::apply_vat_to_total). Previously
    #    this endpoint hardcoded tax_cents=0 regardless of VAT registration.
    if vat_registered:
        total_cents, tax_cents = apply_vat_to_total(
            net_total_cents, vat_rate_basis_points, vat_inclusive_pricing,
        )
    else:
        total_cents, tax_cents = net_total_cents, 0

    order = Order(
        business_id=user.business_id,
        order_number=format_order_number(seq),
        status=OrderStatus.NEW.value,
        order_mode=body.order_mode,
        source=body.source,
        subtotal_cents=subtotal_cents,
        delivery_fee_cents=delivery_fee,
        tax_cents=tax_cents,
        total_cents=total_cents,
        currency=currency,
        customer_name=body.customer_name,
        phone_number=body.customer_phone,
        delivery_address=body.delivery_address,
        confirmed_at=datetime.now(timezone.utc),
    )
    db.add(order)
    await db.flush()

    # Create order items
    for row_kwargs in item_rows:
        db.add(OrderItem(
            order_id=order.id,
            business_id=user.business_id,
            **row_kwargs,
        ))

    # Create initial event
    event = OrderEvent(
        order_id=order.id,
        business_id=user.business_id,
        old_status=None,
        new_status=OrderStatus.NEW.value,
        changed_by_user_id=user.user_id,
        reason="Manual order created from dashboard",
    )
    db.add(event)

    await db.commit()
    await db.refresh(order)

    # Record usage (fire and forget) — feeds the monthly order-quota/pack
    # tracking (backend/app/billing/usage.py). Every order-creation path
    # (WhatsApp, manual, POS) must call this — previously only the bot did.
    # `increment_usage` only flushes, it never commits — this call used to
    # run after the handler's only commit, so the increment was flushed
    # into a session that then closed without ever committing it, silently
    # discarding it (BUG-0050). Committing here, inside this same
    # try/except, means a usage-tracking failure still can never fail the
    # order itself (the order already committed above).
    try:
        from backend.app.bot.usage_tracker import increment_usage
        biz_tz_row = await db.execute(
            select(Business.timezone).where(Business.id == user.business_id)
        )
        biz_timezone = biz_tz_row.scalar_one_or_none() or "Africa/Johannesburg"
        await increment_usage(
            db, user.business_id, biz_timezone,
            orders_created=1, revenue_cents=order.total_cents,
        )
        await db.commit()
    except Exception:
        import logging
        logging.getLogger("nextgen").warning("Failed to record usage for manual order %s", order.id)

    # Publish SSE (fire and forget)
    try:
        from backend.app.db.session import get_redis
        import json
        redis = await get_redis()
        await redis.publish(
            f"orders:{user.business_id}",
            json.dumps({
                "type": "new_order",
                "order_id": str(order.id),
                "order_number": order.order_number,
                "status": order.status,
                "total_cents": order.total_cents,
                "created_at": order.created_at.isoformat(),
            }),
        )
    except Exception:
        pass

    return OrderResponse.model_validate(order)


@router.get("", response_model=PaginatedResponse)
async def list_orders(
    status: str | None = None,
    live: bool = False,
    source: str | None = Query(default=None, max_length=32, pattern=r"^[A-Z_]+$"),
    cursor: str | None = None,
    limit: int = Query(default=25, ge=1, le=100),
    location_id: uuid.UUID | None = Query(default=None, description="0058c: one location's orders"),
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """
    List orders for the business.
    - ?live=true: only active orders (for staff dashboard)
    - ?status=NEW: filter by specific status
    - Cursor-based pagination
    """
    query = select(Order).where(Order.business_id == user.business_id)
    if source:
        # Optional channel filter, e.g. ?source=WEB for the online-orders list.
        query = query.where(Order.source == source)
    if isinstance(location_id, uuid.UUID):  # direct callers may pass the Query default
        # Filter only; tenant scope is the business_id clause above.
        query = query.where(Order.location_id == location_id)

    if live:
        query = query.where(Order.status.in_(LIVE_STATUSES))
    elif status:
        # Support comma-separated values e.g. ?status=COLLECTED,DELIVERED
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        if len(statuses) == 1:
            query = query.where(Order.status == statuses[0])
        else:
            query = query.where(Order.status.in_(statuses))

    if cursor:
        from backend.app.core.pagination import decode_cursor
        cursor_ts, cursor_id = decode_cursor(cursor)
        query = query.where(
            (Order.created_at < cursor_ts) |
            (and_(Order.created_at == cursor_ts, Order.id < cursor_id))
        )

    query = query.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit + 1)
    result = await db.execute(query)
    orders = list(result.scalars().all())

    has_more = len(orders) > limit
    if has_more:
        orders = orders[:limit]

    next_cursor = None
    if has_more and orders:
        last = orders[-1]
        next_cursor = encode_cursor(last.created_at, last.id)

    return PaginatedResponse(
        data=await _with_online_payments(db, user.business_id, orders),
        pagination=PaginationMeta(
            per_page=limit,
            next_cursor=next_cursor,
            has_more=has_more,
        ),
    )


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """Get order details including items."""
    result = await db.execute(
        select(Order).where(
            Order.id == order_id,
            Order.business_id == user.business_id,
        )
    )
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))
    return (await _with_online_payments(db, user.business_id, [order]))[0]


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: uuid.UUID,
    body: StatusUpdateRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    Update order status with transition validation.
    Creates an OrderEvent audit record.
    Publishes to Redis for SSE live updates.
    """
    # FOR UPDATE (0058c): two concurrent cancels serialise here, so the
    # second sees CANCELLED, fails transition validation, and stock is
    # restored exactly once.
    result = await db.execute(
        select(Order).where(
            Order.id == order_id,
            Order.business_id == user.business_id,
        ).with_for_update()
    )
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))
    await assert_can_mutate_order_location(db, user, order.location_id, pos_ctx)

    # ── Validate transition ──────────────────────────────────────────────
    current = OrderStatus(order.status)
    requested = OrderStatus(body.status)

    allowed = ORDER_STATUS_TRANSITIONS.get(current, [])
    if requested not in allowed:
        raise InvalidTransitionError(current.value, requested.value)

    # ── Payment gate: block IN_PROGRESS if online payment required ───────
    if requested == OrderStatus.IN_PROGRESS and order.payment_required:
        if order.payment_status != "PAID":
            raise InvalidTransitionError(
                current.value, requested.value,
                detail="Payment must be confirmed before the order can move to IN_PROGRESS."
            )

    old_status = order.status
    order.status = requested.value
    now = datetime.now(timezone.utc)

    # Set milestone timestamps
    if requested == OrderStatus.ACCEPTED:
        order.accepted_at = now
        if body.estimated_ready_minutes:
            from datetime import timedelta
            order.estimated_ready_at = now + timedelta(minutes=body.estimated_ready_minutes)
    elif requested == OrderStatus.READY:
        order.ready_at = now
    elif requested in (OrderStatus.COLLECTED, OrderStatus.DELIVERED):
        order.completed_at = now
    elif requested == OrderStatus.CANCELLED:
        order.cancelled_reason = body.reason
        order.cancelled_by_user_id = user.user_id

        # Reverse any stock consumption posted at sale time — but only if the
        # order never reached the kitchen (see backend/app/inventory/cancellation.py
        # for the full rule and the exact pre-preparation status set).
        from backend.app.inventory.cancellation import reverse_consumption_on_cancel
        inv_row = await db.execute(
            select(Business.inventory_enabled).where(Business.id == user.business_id)
        )
        inventory_enabled = bool(inv_row.scalar_one_or_none())
        await reverse_consumption_on_cancel(
            db,
            business_id=user.business_id,
            inventory_enabled=inventory_enabled,
            order_id=order.id,
            previous_status=old_status,
            created_by_user_id=user.user_id,
        )

    if requested == OrderStatus.CANCELLED and old_status == OrderStatus.PENDING_PAYMENT.value:
        # Staff cancelled an unpaid online order: close its payment session so a late payment is flagged.
        from backend.app.payments.online import close_for_staff_cancel
        await close_for_staff_cancel(db, order, actor=user.user_id)

    # ── When accepted with online payment required → set PENDING ────────
    if requested == OrderStatus.ACCEPTED and order.payment_required:
        order.payment_status = "PENDING"

    # ── Create audit event ───────────────────────────────────────────────
    event = OrderEvent(
        order_id=order.id,
        business_id=user.business_id,
        old_status=old_status,
        new_status=requested.value,
        changed_by_user_id=user.user_id,
        reason=body.reason,
    )
    db.add(event)

    await db.commit()
    await db.refresh(order)

    # ── Payment link creation (ACCEPTED + payment_required + provider set) ─
    if requested == OrderStatus.ACCEPTED and order.payment_required:
        try:
            from backend.app.payments.registry import get_provider
            biz_result = await db.execute(select(Business).where(Business.id == order.business_id))
            biz_for_payment = biz_result.scalar_one_or_none()
            if biz_for_payment and biz_for_payment.payment_provider:
                provider = get_provider(biz_for_payment.payment_provider)
                if provider:
                    link_url = await provider.create_payment_link(order, biz_for_payment)
                    if link_url:
                        order.payment_link_url = link_url
                        await db.commit()
                        await db.refresh(order)
        except Exception:
            import logging as _log
            _log.getLogger("nextgen").warning(
                "Payment link creation failed for order %s — continuing without link",
                order.order_number,
            )

    # ── Publish SSE event (fire and forget) ──────────────────────────────
    try:
        from backend.app.db.session import get_redis
        redis = await get_redis()
        import json
        await redis.publish(
            f"orders:{user.business_id}",
            json.dumps({
                "type": "order_status_changed",
                "order_id": str(order.id),
                "order_number": order.order_number,
                "old_status": old_status,
                "new_status": requested.value,
                "total_cents": order.total_cents,
                "updated_at": now.isoformat(),
            }),
        )
    except Exception:
        import logging
        logging.getLogger("nextgen").warning("Failed to publish SSE event for order %s", order.id)

    # ── Notify customer via WhatsApp (fire and forget) ────────────────────
    try:
        if order.customer_id:
            from shared.models.customer import Customer
            from backend.app.bot.whatsapp_sender import send_notification_message
            from backend.app.payments.messages import build_payment_message

            cust_row = await db.execute(
                select(Customer.wa_id).where(Customer.id == order.customer_id)
            )
            wa_id = cust_row.scalar_one_or_none()

            biz_row = await db.execute(
                select(Business).where(Business.id == order.business_id)
            )
            business_obj = biz_row.scalar_one_or_none()
            phone_number_id = business_obj.whatsapp_phone_number_id if business_obj else None

            if wa_id and phone_number_id:
                # For online-payment-required orders accepted: send payment instructions
                # instead of (or in addition to) the generic accepted message.
                if requested == OrderStatus.ACCEPTED and order.payment_required and business_obj:
                    payment_msg = build_payment_message(order, business_obj)
                    if payment_msg:
                        await send_notification_message(
                            phone_number_id=phone_number_id,
                            recipient_wa_id=wa_id,
                            text=payment_msg,
                            db=db, business=business_obj,
                            order_id=order.id, business_id=order.business_id,
                            order_status=order.status,
                        )
                else:
                    msg = _customer_status_message(
                        status=requested.value,
                        order_number=order.order_number,
                        estimated_ready_minutes=body.estimated_ready_minutes,
                        reason=body.reason,
                    )
                    if msg:
                        await send_notification_message(
                            phone_number_id=phone_number_id,
                            recipient_wa_id=wa_id,
                            text=msg,
                            db=db, business=business_obj,
                            order_id=order.id, business_id=order.business_id,
                            order_status=order.status,
                        )
    except Exception:
        import logging
        logging.getLogger("nextgen").warning(
            "Failed to send customer WhatsApp notification for order %s", order.id
        )

    # ── Digital receipt for a cash-on-collection WhatsApp order (fire and
    #    forget) ────────────────────────────────────────────────────────
    #
    # A CASH_ON_COLLECTION order's payment_status never becomes PAID (see
    # backend/app/api/v1/routes_payments.py — that path is exclusively for
    # online-payment-provider orders); the genuine "this sale is now final"
    # moment for a cash-on-collection order IS this exact status transition
    # into COLLECTED/DELIVERED. Triggered only on the specific transition
    # INTO one of those two states (never on a repeat/duplicate update) —
    # `old_status not in (...)` here is defence in depth: ORDER_STATUS_
    # TRANSITIONS above already makes COLLECTED/DELIVERED terminal (no
    # outbound transitions at all), so a genuine duplicate call would have
    # already raised InvalidTransitionError before this line is ever
    # reached; this check guards against that invariant changing later
    # without this trigger being re-audited.
    #
    # Idempotency beyond that: send_digital_receipt() itself is idempotent
    # per order_id (get-or-create + already-SENT short-circuit), so even a
    # hypothetical second call here could never double-send.
    if (
        requested in (OrderStatus.COLLECTED, OrderStatus.DELIVERED)
        and old_status not in (OrderStatus.COLLECTED.value, OrderStatus.DELIVERED.value)
        and order.payment_status == "CASH_ON_COLLECTION"
    ):
        try:
            from shared.models.customer import Customer
            from backend.app.receipts.whatsapp_receipt import send_digital_receipt

            biz_row = await db.execute(select(Business).where(Business.id == order.business_id))
            business_obj = biz_row.scalar_one_or_none()

            customer_obj = None
            if order.customer_id:
                cust_row = await db.execute(
                    select(Customer).where(
                        Customer.id == order.customer_id, Customer.business_id == order.business_id,
                    )
                )
                customer_obj = cust_row.scalar_one_or_none()

            if business_obj is not None:
                # No phone re-entry needed — this is a WhatsApp-originated
                # order, so the identity is already known via the linked
                # Customer's wa_id (send_digital_receipt resolves it).
                await send_digital_receipt(
                    db, order, business_obj, channels={"WHATSAPP"}, customer=customer_obj,
                )
        except Exception:
            import logging
            logging.getLogger("nextgen").warning(
                "Failed to send digital receipt for cash-on-collection order %s", order.id
            )

    return OrderResponse.model_validate(order)


def _customer_status_message(
    status: str,
    order_number: str,
    estimated_ready_minutes: int | None,
    reason: str | None,
) -> str | None:
    """Return a customer-facing WhatsApp notification text, or None to skip."""
    if status == "ACCEPTED":
        msg = f"✅ Your order *{order_number}* has been accepted!"
        if estimated_ready_minutes:
            msg += f" Estimated ready time: *{estimated_ready_minutes} minutes*."
        return msg
    if status == "IN_PROGRESS":
        return f"👨‍🍳 Your order *{order_number}* is being prepared."
    if status == "READY":
        return f"🎉 Your order *{order_number}* is ready for collection!"
    if status == "DELIVERED":
        return f"🛵 Your order *{order_number}* has been delivered. Enjoy! 🙏"
    if status == "COLLECTED":
        return f"Thank you! Your order *{order_number}* has been collected. Enjoy! 🙏"
    if status == "CANCELLED":
        msg = f"❌ Sorry, your order *{order_number}* has been cancelled."
        if reason:
            msg += f"\nReason: {reason}"
        return msg
    return None


class DeliveryFeeRequest(BaseModel):
    delivery_fee_cents: int = Field(ge=0, description="Delivery fee in cents")


@router.post("/{order_id}/delivery-fee", response_model=OrderResponse)
async def set_delivery_fee(
    order_id: uuid.UUID,
    body: DeliveryFeeRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """
    Staff sets the delivery fee on a PENDING_DELIVERY_FEE order.
    Stores the fee in the order AND sends a WhatsApp message to the customer
    asking them to approve it. Order status moves to FEE_SENT.
    """
    result = await db.execute(
        select(Order).where(
            Order.id == order_id,
            Order.business_id == user.business_id,
        )
    )
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))

    if order.status != OrderStatus.PENDING_DELIVERY_FEE.value:
        from backend.app.core.errors import InvalidTransitionError
        raise InvalidTransitionError(order.status, "FEE_SENT")

    biz_result = await db.execute(select(Business).where(Business.id == user.business_id))
    business = biz_result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")

    fee = body.delivery_fee_cents
    order.delivery_fee_cents = fee

    # Recompute total through the same VAT/discount path used at order
    # creation (shared/pricing/engine.py::apply_vat_to_total) instead of
    # `subtotal + fee`, which silently dropped discount_cents and never
    # applied VAT at all — for an exclusive-VAT, VAT-registered business
    # that meant total_cents came out short of what the customer actually
    # owes once a delivery fee is added.
    #
    # Also nets out loyalty_discount_cents (migration 0050) — this endpoint
    # is reached only via the WhatsApp PENDING_DELIVERY_FEE flow, which a POS
    # loyalty redemption never goes through today, but the formula must stay
    # consistent with document.py::_vat_rate_display's reconstruction of the
    # same net total, or a future order that somehow carries both would
    # silently drop its VAT rate label on reprint.
    net_total_cents = max(
        0, order.subtotal_cents - order.discount_cents - (order.loyalty_discount_cents or 0) + fee
    )
    if business.vat_registered:
        total_cents, tax_cents = apply_vat_to_total(
            net_total_cents, business.vat_rate_basis_points, business.vat_inclusive_pricing,
        )
    else:
        total_cents, tax_cents = net_total_cents, 0
    order.total_cents = total_cents
    order.tax_cents = tax_cents
    order.status = "FEE_SENT"

    event = OrderEvent(
        order_id=order.id,
        business_id=user.business_id,
        old_status=OrderStatus.PENDING_DELIVERY_FEE.value,
        new_status="FEE_SENT",
        changed_by_user_id=user.user_id,
        reason=f"Delivery fee set: {fee} cents",
    )
    db.add(event)
    await db.flush()

    # Send WhatsApp message to customer asking them to approve the fee
    try:
        if order.customer_id:
            from shared.models.customer import Customer
            from backend.app.bot.whatsapp_sender import send_notification_message
            from shared.utils.money import format_currency

            cust_row = await db.execute(
                select(Customer.wa_id).where(Customer.id == order.customer_id)
            )
            wa_id = cust_row.scalar_one_or_none()

            if wa_id and business.whatsapp_phone_number_id:
                fee_str = format_currency(fee, business.currency)
                msg = (
                    f"🚗 *Delivery Fee for Order {order.order_number}*\n\n"
                    f"Your delivery fee is *{fee_str}*.\n\n"
                    f"Reply *yes* to confirm and place your order, or *no* to cancel."
                )
                await send_notification_message(
                    phone_number_id=business.whatsapp_phone_number_id,
                    recipient_wa_id=wa_id,
                    text=msg,
                    db=db, business=business,
                    order_id=order.id, business_id=order.business_id,
                    order_status=order.status,
                )

            # Store fee in customer's conversation session so pipeline can finalise
            from shared.models.customer import ConversationSession
            from sqlalchemy.orm.attributes import flag_modified
            sess_row = await db.execute(
                select(ConversationSession).where(
                    ConversationSession.business_id == order.business_id,
                    ConversationSession.customer_id == order.customer_id,
                )
            )
            conv = sess_row.scalar_one_or_none()
            if conv:
                ctx = dict(conv.context_json or {})
                ctx["delivery_fee_cents"] = fee
                ctx["delivery_fee_status"] = "FEE_SENT"
                ctx["pending_order_id"] = str(order.id)
                conv.context_json = ctx
                flag_modified(conv, "context_json")
                from shared.enums import ConversationState
                conv.state = ConversationState.WAITING_DELIVERY_FEE_APPROVAL.value
    except Exception:
        import logging as _log
        _log.getLogger("nextgen").warning(
            "Failed to send delivery fee WhatsApp message for order %s", order.id
        )

    await db.commit()
    await db.refresh(order)

    # Publish SSE so dashboard refreshes
    try:
        from backend.app.db.session import get_redis
        import json
        redis = await get_redis()
        await redis.publish(
            f"orders:{user.business_id}",
            json.dumps({
                "type": "order_status_changed",
                "order_id": str(order.id),
                "order_number": order.order_number,
                "old_status": OrderStatus.PENDING_DELIVERY_FEE.value,
                "new_status": "FEE_SENT",
                "total_cents": order.total_cents,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }),
        )
    except Exception:
        pass

    return OrderResponse.model_validate(order)


class PaymentUpdateRequest(BaseModel):
    # REFUNDED/PARTIALLY_REFUNDED/VOIDED are accepted here only so the
    # handler can reject them with a clear, actionable message pointing at
    # the refund/void endpoints — see update_payment_status.
    payment_status: str = Field(
        pattern=r"^(UNPAID|PENDING|PAID|FAILED|REFUNDED|PARTIALLY_REFUNDED|VOIDED|CASH_ON_COLLECTION)$"
    )
    payment_method: str | None = Field(
        default=None,
        # MANUAL: the staff app's "mark paid" button on an order awaiting
        # ONLINE payment (payment_required=True, e.g. YOCO/PAYFAST/STITCH) —
        # staff confirming, outside the online flow, that payment was
        # received some other way (cash on collection, EFT proof shown in
        # person, etc.). Distinct from the specific provider values, which
        # record how an online payment actually cleared.
        pattern=r"^(CASH|CARD|PAY_ON_COLLECTION|DIRECT_EFT|PAYSHAP|YOCO|PAYFAST|STITCH|MANUAL)$",
        description="Payment method used",
    )
    payment_reference: str | None = Field(
        default=None, max_length=255,
        description="Transaction reference, EFT pop number, etc.",
    )


# Methods that put money into a register when staff record them on collection.
_REGISTER_PAYMENT_METHODS = ("CASH", "CARD")


async def _resolve_collection_register(
    db: AsyncSession, user: AuthUser, order: Order, pos_ctx: PosLocationContext | None,
) -> TillSession | None:
    """
    The OPEN register that takes money staff collect on an already-placed
    (online) order, scoped to the ORDER'S location. business_id comes from the
    JWT only; the location is the order's own, never a header/body claim.

    - STAFF: only a register they opened or joined at that location (their
      server-side binding; `assert_can_mutate_order_location` has already
      refused unbound/other-location staff with 409/403).
    - OWNER/MANAGER: the X-Register-Name register if given, else their own
      open register there, else the only one open there; several open and no
      way to tell -> 409 REGISTER_REQUIRED; none -> 409 REGISTER_REQUIRED.
    - An order without a location uses the legacy single till; if no till is
      open there the payment is recorded unattributed exactly as before
      (tenants that never run the till keep working).
    """
    query = select(TillSession).where(
        TillSession.business_id == user.business_id,
        TillSession.status == "OPEN",
    ).with_for_update()
    if order.location_id is not None:
        query = query.where(TillSession.location_id == order.location_id)
    sessions = list((await db.execute(query.order_by(TillSession.opened_at))).scalars().all())
    name = pos_ctx.register_name if isinstance(pos_ctx, PosLocationContext) else None

    if order.location_id is None:
        if not sessions:
            return None
        pool = [s for s in sessions if s.register_name == name] if name else sessions
    else:
        staff = user.role not in CROSS_LOCATION_ROLES
        mine = [s for s in sessions if s.opened_by_user_id == user.user_id]
        if staff and sessions:
            joined = set((await db.execute(
                select(TillSessionOperator.till_session_id).where(
                    TillSessionOperator.business_id == user.business_id,
                    TillSessionOperator.user_id == user.user_id,
                    TillSessionOperator.left_at.is_(None),
                    TillSessionOperator.till_session_id.in_([s.id for s in sessions]),
                ))).scalars().all())
            mine = [s for s in sessions if s.opened_by_user_id == user.user_id or s.id in joined]
        if staff:
            pool = mine
        elif name:
            pool = sessions
        else:
            pool = mine or sessions
        if len(pool) > 1 and name:
            pool = [s for s in pool if s.register_name == name]
    if len(pool) == 1:
        return pool[0]
    raise AppError(
        "REGISTER_REQUIRED",
        "More than one register is open here - choose your register" if pool else
        "Open a register at this order's location before recording cash or card taken on collection.",
        409,
        details={"location_id": str(order.location_id) if order.location_id else None},
    )


@router.patch("/{order_id}/payment", response_model=OrderResponse)
async def update_payment_status(
    order_id: uuid.UUID,
    body: PaymentUpdateRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    Record HOW and WHEN payment was taken on an order — not a general-purpose
    payment_status setter.

    Staff/Manager/Owner may record UNPAID/PENDING -> PAID (the "customer paid
    at collection" flow the staff app actually uses). REFUNDED/
    PARTIALLY_REFUNDED/VOIDED are rejected here — those carry their own
    money-movement bookkeeping (refund amount, stock-reversal decision) that
    only `POST /{order_id}/refund` and the POS refund/void endpoints collect.
    Moving an already-PAID order back to any non-PAID status (e.g. a
    correction) requires an owner/manager and is audited — a cashier
    shouldn't be able to reverse a completed sale outside that audited path.
    """
    result = await db.execute(
        select(Order).where(
            Order.id == order_id,
            Order.business_id == user.business_id,
        ).with_for_update()  # serialises concurrent payment PATCHes: the guards below see committed state
    )
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))
    await assert_can_mutate_order_location(db, user, order.location_id, pos_ctx)

    if order.status == "PENDING_PAYMENT":
        raise AppError(
            "ORDER_PENDING_ONLINE_PAYMENT",
            "This order is waiting for the customer's online payment; it cannot be marked paid "
            "manually. Cancel it, or wait for the payment provider to confirm.",
            409,
        )

    new_status = body.payment_status
    old_payment_status = order.payment_status

    if new_status in ("REFUNDED", "PARTIALLY_REFUNDED", "VOIDED"):
        raise AppError(
            "USE_REFUND_ENDPOINT",
            "Use POST /orders/{id}/refund (or the POS refund/void endpoints) "
            "to record a refund or void — this endpoint only records how and "
            "when payment was taken.",
            422,
        )

    if old_payment_status == "PAID" and new_status != "PAID" and user.role not in ("OWNER", "MANAGER"):
        raise AppError(
            "OWNER_OR_MANAGER_REQUIRED",
            "Moving a PAID order back to an unpaid status requires an owner or manager.",
            403,
        )

    # A register already holds this order's cash/card (till_session_id + allocation): moving it back
    # to unpaid would leave the till expecting money for an unpaid order. Refuse; the refund/void
    # flow is the audited way to reverse a till-attributed sale.
    if old_payment_status == "PAID" and new_status != "PAID" and order.till_session_id is not None:
        raise AppError(
            "PAYMENT_ATTRIBUTED_TO_REGISTER",
            "This payment was recorded against a register; it cannot be set back to unpaid. "
            "Use the refund or void flow instead.",
            409,
        )

    was_unpaid = old_payment_status in ("UNPAID", "PENDING")
    payment_required = order.payment_required

    # Cash/card taken at collection on an online order is register money:
    # resolve the register BEFORE mutating, so a refusal (409/403) leaves the
    # order untouched. Only the first transition to PAID attributes (a repeat
    # PATCH is a replay and never adds a second allocation); orders already
    # PAID (e.g. cleared by the payment provider) and orders already tied to a
    # register are never touched.
    attribute_to: TillSession | None = None
    if (
        new_status == "PAID"
        and old_payment_status != "PAID"
        and body.payment_method in _REGISTER_PAYMENT_METHODS
        and order.till_session_id is None
        and (order.total_cents or 0) > 0
    ):
        attribute_to = await _resolve_collection_register(db, user, order, pos_ctx)

    order.payment_status = new_status
    if body.payment_method is not None:
        order.payment_method = body.payment_method
    if body.payment_reference is not None:
        order.payment_reference = body.payment_reference
    if new_status == "PAID" and order.paid_at is None:
        order.paid_at = datetime.now(timezone.utc)

    if attribute_to is not None:
        # Same mechanism POS checkout uses: Order.till_session_id plus exactly
        # one pos_payment_allocations row stamped with the register, which is
        # what till close sums into cash/card totals.
        # Conditional write: only the request that actually flips till_session_id NULL -> register
        # adds the allocation (belt and braces on top of the row lock above).
        claimed = await db.execute(
            update(Order)
            .where(Order.id == order.id, Order.business_id == user.business_id,
                   Order.till_session_id.is_(None))
            .values(till_session_id=attribute_to.id)
        )
        if claimed.rowcount == 1:
            order.till_session_id = attribute_to.id
            attribute_to_claimed = True
        else:
            attribute_to_claimed = False
    if attribute_to is not None and attribute_to_claimed:
        db.add(POSPaymentAllocation(
            order_id=order.id,
            business_id=user.business_id,
            till_session_id=attribute_to.id,
            payment_method=body.payment_method,
            amount_cents=order.total_cents,
            # The PATCH carries no tender figure: record the exact amount as
            # tendered (ck_pos_payment_allocations_cash_covers_amount requires
            # a CASH row to have cash_tendered_cents >= amount_cents).
            cash_tendered_cents=(order.total_cents if body.payment_method == "CASH" else None),
            change_due_cents=(0 if body.payment_method == "CASH" else None),
            payment_reference=body.payment_reference,
            created_by_user_id=user.user_id,
            created_at=order.paid_at,
        ))

    # A MANUAL confirmation overrides the online-payment flow the order was
    # actually placed under (payment_required=True) — worth its own event
    # so staff/owner can see, on the order timeline, that this PAID status
    # came from a staff override rather than the payment provider clearing.
    if body.payment_method == "MANUAL":
        db.add(OrderEvent(
            order_id=order.id,
            business_id=user.business_id,
            old_status=order.status,
            new_status=order.status,
            changed_by_user_id=user.user_id,
            reason=(
                f"Payment marked {new_status} manually by staff "
                f"(payment_reference={body.payment_reference!r})"
                if body.payment_reference else
                f"Payment marked {new_status} manually by staff"
            ),
        ))

    # A PAID -> non-PAID correction is rare and money-affecting enough to
    # leave its own audit trail, same as a refund would.
    if old_payment_status == "PAID" and new_status != "PAID":
        db.add(AuditEvent(
            scope=AuditScope.BUSINESS.value,
            business_id=user.business_id,
            actor_user_id=user.user_id,
            action="order.payment.reverted_from_paid",
            target_type="order",
            target_id=order.id,
            diff_json={
                "old_payment_status": old_payment_status,
                "new_payment_status": new_status,
                "actor_role": user.role,
            },
        ))

    await db.commit()
    await db.refresh(order)

    # ── Award loyalty points if this business has loyalty enabled ────────
    if body.payment_status == "PAID" and was_unpaid:
        from backend.app.loyalty.engine import award_loyalty_points_if_enabled
        await award_loyalty_points_if_enabled(db, user.business_id, order)

    # ── Send WhatsApp payment confirmation if online payment was required ─
    if body.payment_status == "PAID" and was_unpaid and payment_required:
        try:
            from shared.models.customer import Customer
            from backend.app.bot.whatsapp_sender import send_notification_message
            from backend.app.payments.messages import build_payment_confirmed_message

            cust_row = await db.execute(
                select(Customer.wa_id).where(Customer.id == order.customer_id)
            )
            wa_id = cust_row.scalar_one_or_none()

            biz_row = await db.execute(
                select(Business).where(Business.id == order.business_id)
            )
            business_obj = biz_row.scalar_one_or_none()
            phone_number_id = business_obj.whatsapp_phone_number_id if business_obj else None

            if wa_id and phone_number_id:
                await send_notification_message(
                    phone_number_id=phone_number_id,
                    recipient_wa_id=wa_id,
                    text=build_payment_confirmed_message(order),
                    db=db, business=business_obj,
                    order_id=order.id, business_id=order.business_id,
                    order_status=order.status,
                )
        except Exception:
            import logging
            logging.getLogger("nextgen").warning(
                "Failed to send payment confirmation WhatsApp for order %s", order.id
            )

    return OrderResponse.model_validate(order)


# ── Refund (Payment Provider Framework) ──────────────────────────────────────

class RefundRequest(BaseModel):
    amount_cents: int | None = Field(default=None, ge=1, description="Defaults to a full refund of what remains")
    reason: str | None = Field(
        default=None, max_length=255,
        description="REQUIRED for a provider refund (it is money movement): why the customer is refunded.")
    # Required for a provider refund: a retry or double-click with the same key never refunds twice.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")

    # ── Manual refund confirmation (F3 fix, Wave 0A verifier) ─────────────
    # For providers whose refund is MANUAL_REQUIRED (Direct EFT, Stitch),
    # this endpoint's provider path above never sets REFUNDED — there is no
    # provider call to confirm it. OWNER/MANAGER set confirm_manual=true
    # (with a reference for the manual transfer they already completed
    # outside NextGen) to record that fact directly. Never calls a payment
    # provider. Mutually the ONLY way left to record such a refund — the
    # PATCH .../payment endpoint intentionally rejects REFUNDED/
    # PARTIALLY_REFUNDED (see update_payment_status's USE_REFUND_ENDPOINT).
    confirm_manual: bool = Field(
        default=False,
        description="Set true to record a refund already completed manually "
                     "outside NextGen (e.g. a MANUAL_REQUIRED provider like "
                     "Direct EFT/Stitch) — requires `reference`. Never calls "
                     "the payment provider.",
    )
    reference: str | None = Field(
        default=None, max_length=255,
        description="Required when confirm_manual=true — proof/reference for "
                     "the manual transfer (EFT proof-of-payment number, etc).",
    )
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _confirm_manual_requires_reference(self) -> "RefundRequest":
        if self.confirm_manual and not self.reference:
            raise ValueError("reference is required when confirm_manual is true")
        return self


class RefundResponse(BaseModel):
    success: bool
    status: str
    provider_reference: str | None = None
    error: str | None = None
    order: OrderResponse


def _apply_refund_to_order(order: Order, amount_cents: int, already_cents: int, reference: str | None) -> None:
    """Cumulative refund bookkeeping on the order row. REFUNDED only when the whole total is back."""
    total_refunded = max(int(order.refund_amount_cents or 0), already_cents) + amount_cents
    order.payment_status = "REFUNDED" if total_refunded >= order.total_cents else "PARTIALLY_REFUNDED"
    order.refund_amount_cents = total_refunded
    order.refund_reference = reference
    order.refunded_at = datetime.now(timezone.utc)


@router.post("/{order_id}/refund", response_model=RefundResponse)
async def refund_order_payment(
    order_id: uuid.UUID,
    body: RefundRequest,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """
    Refund a paid order through its business's configured payment provider
    (the Payment Provider Framework, `backend/app/payments/base.py`) — the
    route never contains provider-specific logic, it only asks the provider
    to "process this refund."

    OWNER/MANAGER only. A provider refund is money movement, so it is gated:

    * `businesses.provider_refunds_enabled = false` -> 403 PROVIDER_REFUNDS_DISABLED and the
      provider is never contacted (Ai-CHA: refunds are made in the provider's own dashboard and
      recorded with POST /{id}/external-refund);
    * `reason` and `idempotency_key` are mandatory; the same key replays the original result;
    * amount <= what remains refundable (the `order_refunds` ledger, which also counts refunds
      that are IN_FLIGHT or whose outcome is unknown);
    * the IN_FLIGHT ledger row is committed BEFORE the provider is called, so a concurrent request,
      a double click or a crash cannot cause a second refund of the same money;
    * every attempt is audited.

    A MANUAL_REQUIRED or FAILED result does NOT change payment_status —
    only a provider-confirmed COMPLETED refund does. For MANUAL_REQUIRED
    providers (Direct EFT, Stitch), where there is no provider call left to
    confirm, staff record the refund by calling this same endpoint again
    with `confirm_manual=true` and a `reference` — see RefundRequest.
    (`PATCH /{order_id}/payment` intentionally rejects REFUNDED/
    PARTIALLY_REFUNDED and always has — it only records HOW and WHEN a
    payment was taken, not a refund.)
    """
    # Locked FOR UPDATE before any provider call — two concurrent refund
    # requests on the same order must not both read the same refundable balance
    # and both ask the provider to refund it. The second call blocks until the
    # first has committed its IN_FLIGHT row, then sees it counted below.
    result = await db.execute(
        select(Order)
        .where(Order.id == order_id, Order.business_id == user.business_id)
        .with_for_update()
    )
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))

    if body.confirm_manual:
        if order.payment_status in ("REFUNDED", "PARTIALLY_REFUNDED"):
            raise AppError(
                "REFUND_ALREADY_RECORDED",
                f"This order's payment is already {order.payment_status} — "
                "a manual refund confirmation cannot be recorded twice.",
                409,
            )
        if order.payment_status != "PAID":
            raise AppError(
                "ORDER_NOT_PAID",
                f"Cannot refund an order with payment_status={order.payment_status!r} — only PAID orders can be refunded",
                422,
            )

        amount_cents = body.amount_cents or order.total_cents
        if amount_cents > order.total_cents:
            raise AppError("REFUND_EXCEEDS_TOTAL", "Refund amount cannot exceed the order total", 422)

        order.payment_status = "REFUNDED" if amount_cents == order.total_cents else "PARTIALLY_REFUNDED"
        order.refund_amount_cents = amount_cents
        order.refund_reference = body.reference
        order.refunded_at = datetime.now(timezone.utc)

        # Ledger row so later refund-balance checks see this refund (accounting only: no provider call).
        db.add(OrderRefund(
            business_id=user.business_id, order_id=order.id, location_id=getattr(order, "location_id", None),
            kind="EXTERNAL", status="COMPLETED", amount_cents=amount_cents, method="OTHER",
            reason=(body.note or body.reason or "Manual refund confirmed")[:255],
            idempotency_key=f"manual:{order.id}:{uuid.uuid4().hex}", external_reference=body.reference,
            created_by_user_id=user.user_id,
        ))
        db.add(OrderEvent(
            order_id=order.id,
            business_id=user.business_id,
            old_status=order.status,
            new_status=order.status,
            changed_by_user_id=user.user_id,
            reason=(
                f"Manual refund confirmed by staff — R{amount_cents / 100:.2f} "
                f"(reference={body.reference!r})"
                + (f" — {body.note}" if body.note else "")
            ),
        ))
        db.add(AuditEvent(
            scope=AuditScope.BUSINESS.value,
            business_id=user.business_id,
            actor_user_id=user.user_id,
            action="order.payment.manual_refund_confirmed",
            target_type="order",
            target_id=order.id,
            diff_json={
                "amount_cents": amount_cents,
                "reference": body.reference,
                "note": body.note,
                "resulting_status": order.payment_status,
            },
        ))

        await db.commit()
        await db.refresh(order)

        return RefundResponse(
            success=True,
            status=order.payment_status,
            provider_reference=body.reference,
            error=None,
            order=OrderResponse.model_validate(order),
        )

    # ── Provider refund ──────────────────────────────────────────────────
    if body.idempotency_key:
        prior = await refund_by_key(db, user.business_id, body.idempotency_key)
        if prior is not None:
            if (prior.order_id != order.id or prior.kind != "PROVIDER"
                    or (body.amount_cents is not None and body.amount_cents != prior.amount_cents)):
                raise AppError("IDEMPOTENCY_KEY_REUSED", "This key was already used for a different refund", 409)
            if prior.status == "IN_FLIGHT":
                raise AppError("REFUND_IN_FLIGHT", "This refund is still being processed", 409)
            return RefundResponse(
                success=prior.status == "COMPLETED", status=prior.status,
                provider_reference=prior.provider_reference, error=None,
                order=OrderResponse.model_validate(order))

    if order.payment_status not in ("PAID", "PARTIALLY_REFUNDED"):
        raise AppError(
            "ORDER_NOT_PAID",
            f"Cannot refund an order with payment_status={order.payment_status!r} — only PAID orders can be refunded",
            422,
        )

    amount_cents = body.amount_cents or order.total_cents
    if amount_cents > order.total_cents:
        raise AppError("REFUND_EXCEEDS_TOTAL", "Refund amount cannot exceed the order total", 422)

    biz_result = await db.execute(select(Business).where(Business.id == user.business_id))
    business = biz_result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")

    if getattr(business, "provider_refunds_enabled", True) is False:
        raise AppError(
            "PROVIDER_REFUNDS_DISABLED",
            "Refunds through the payment provider are switched off for this business. Refund in the "
            "provider's own dashboard and record it with 'record external refund'.",
            403,
        )

    provider = get_provider(business.payment_provider)
    if not provider:
        raise AppError(
            "NO_PAYMENT_PROVIDER",
            "This business has no payment provider configured — cannot process a refund",
            422,
        )

    reason = (body.reason or "").strip()
    if len(reason) < 3:
        raise AppError("REFUND_REASON_REQUIRED", "A reason is required for a provider refund", 422)
    if not body.idempotency_key:
        raise AppError("IDEMPOTENCY_KEY_REQUIRED", "An idempotency_key is required for a provider refund", 422)

    already = max(await active_refunded_cents(db, user.business_id, order.id), int(order.refund_amount_cents or 0))
    remaining = order.total_cents - already
    if body.amount_cents is None:
        amount_cents = remaining
    if remaining <= 0 or amount_cents > remaining or amount_cents <= 0:
        raise AppError(
            "REFUND_EXCEEDS_REMAINING",
            f"Only {max(remaining, 0)} cents remain refundable on this order (refunds recorded or in progress "
            "are counted)",
            422, details={"remaining_cents": max(remaining, 0)},
        )

    record = OrderRefund(
        business_id=user.business_id, order_id=order.id, location_id=getattr(order, "location_id", None),
        kind="PROVIDER", status="IN_FLIGHT", amount_cents=amount_cents, reason=reason[:255],
        idempotency_key=body.idempotency_key, provider=business.payment_provider,
        created_by_user_id=user.user_id,
    )
    db.add(record)
    try:
        # Durable BEFORE the provider is contacted: this row is the in-flight guard and idempotency record.
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AppError("IDEMPOTENCY_KEY_REUSED", "This refund key is already in use", 409)

    audit = {"amount_cents": amount_cents, "reason": reason, "idempotency_key": body.idempotency_key,
             "provider": business.payment_provider}
    try:
        refund_result = await provider.refund_payment(order, business, amount_cents)
    except NotConfigured:
        record.status = "FAILED"
        db.add(AuditEvent(
            scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
            action="order.payment.refund_attempted", target_type="order", target_id=order.id,
            diff_json={**audit, "result_status": "NOT_CONFIGURED", "success": False}))
        await db.commit()
        raise AppError("PAYMENT_PROVIDER_NOT_CONFIGURED", "This payment provider cannot process refunds yet", 422)
    except Exception:
        # Outcome unknown (timeout, network): the IN_FLIGHT row stays and keeps counting against the
        # refundable balance until a human resolves it, so a blind retry cannot refund twice.
        db.add(AuditEvent(
            scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
            action="order.payment.refund_attempted", target_type="order", target_id=order.id,
            diff_json={**audit, "result_status": "UNKNOWN", "success": False}))
        await db.commit()
        raise AppError(
            "REFUND_OUTCOME_UNKNOWN",
            "The payment provider did not confirm this refund. Check the provider dashboard before trying again.",
            502)

    record.provider_reference = refund_result.provider_reference
    if refund_result.success and refund_result.status == "COMPLETED":
        record.status = "COMPLETED"
        _apply_refund_to_order(order, amount_cents, already, refund_result.provider_reference)
    elif refund_result.success and refund_result.status == "PENDING":
        record.status = "PENDING"
    elif refund_result.status == "MANUAL_REQUIRED":
        record.status = "MANUAL_REQUIRED"
    else:
        record.status = "FAILED"

    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value,
        business_id=user.business_id,
        actor_user_id=user.user_id,
        action="order.payment.refund_attempted",
        target_type="order",
        target_id=order.id,
        diff_json={**audit, "result_status": refund_result.status, "success": refund_result.success},
    ))

    await db.commit()
    await db.refresh(order)

    return RefundResponse(
        success=refund_result.success,
        status=refund_result.status,
        provider_reference=refund_result.provider_reference,
        error=refund_result.error,
        order=OrderResponse.model_validate(order),
    )


# ── Record an external refund (accounting only, never calls a provider) ─────────

class ExternalRefundRequest(BaseModel):
    amount_cents: int = Field(ge=1, le=2_147_483_647)
    reason: str = Field(min_length=3, max_length=255)
    external_reference: str = Field(min_length=1, max_length=255,
                                    description="The provider dashboard / bank reference of the refund made outside NextGen")
    method: Literal["CASH", "CARD", "EFT", "OTHER"]
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    till_session_id: uuid.UUID | None = Field(
        default=None, description="REQUIRED for CASH: the open register the cash was paid out of")


class ExternalRefundResponse(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    kind: str
    status: str
    amount_cents: int
    method: str | None
    external_reference: str | None
    reason: str
    location_id: uuid.UUID | None
    till_session_id: uuid.UUID | None
    order_payment_status: str
    remaining_cents: int
    created_at: datetime


def _external_out(r: OrderRefund, order: Order, remaining: int) -> ExternalRefundResponse:
    return ExternalRefundResponse(
        id=r.id, order_id=r.order_id, kind=r.kind, status=r.status, amount_cents=r.amount_cents, method=r.method,
        external_reference=r.external_reference, reason=r.reason, location_id=r.location_id,
        till_session_id=r.till_session_id, order_payment_status=order.payment_status, remaining_cents=remaining,
        created_at=r.created_at)


@router.post("/{order_id}/external-refund", response_model=ExternalRefundResponse, status_code=201)
async def record_external_refund(
    order_id: uuid.UUID,
    body: ExternalRefundRequest,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """
    Record a refund that was made OUTSIDE NextGen (the payment provider's own dashboard, an EFT, cash
    from a drawer). Accounting only: it NEVER calls a payment provider, so it works when
    `provider_refunds_enabled` is false. Idempotent per `idempotency_key`; the amount cannot exceed
    what remains refundable; every record is audited with who, when, where and why.

    Only a CASH refund touches a register: it must name an OPEN register at the order's location
    (`till_session_id`) and is subtracted from that register's expected cash at close. Card, EFT and
    other refunds never move a drawer figure.
    """
    order = (await db.execute(
        select(Order).where(Order.id == order_id, Order.business_id == user.business_id).with_for_update()
    )).scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))

    prior = await refund_by_key(db, user.business_id, body.idempotency_key)
    if prior is not None:
        if (prior.order_id != order.id or prior.kind != "EXTERNAL" or prior.amount_cents != body.amount_cents
                or prior.method != body.method or (prior.external_reference or "") != body.external_reference):
            raise AppError("IDEMPOTENCY_KEY_REUSED", "This key was already used for a different refund", 409)
        remaining = order.total_cents - max(
            await active_refunded_cents(db, user.business_id, order.id), int(order.refund_amount_cents or 0))
        return _external_out(prior, order, max(remaining, 0))

    if order.payment_status not in ("PAID", "PARTIALLY_REFUNDED"):
        raise AppError(
            "ORDER_NOT_PAID",
            f"Cannot refund an order with payment_status={order.payment_status!r} — only PAID orders can be refunded",
            422)

    till_id = None
    if body.method == "CASH":
        if body.till_session_id is None:
            raise AppError("REGISTER_REQUIRED_FOR_CASH_REFUND",
                           "A cash refund must name the open register the cash was paid out of", 422)
        till = (await db.execute(select(TillSession).where(
            TillSession.id == body.till_session_id, TillSession.business_id == user.business_id
        ))).scalar_one_or_none()
        if till is None:
            raise NotFoundError("Register", str(body.till_session_id))
        if till.status != "OPEN":
            raise AppError("TILL_NOT_OPEN", "This register is closed", 409)
        if order.location_id is not None and till.location_id is not None and till.location_id != order.location_id:
            raise AppError("REGISTER_LOCATION_MISMATCH",
                           "That register belongs to a different location than the order", 422)
        till_id = till.id

    already = max(await active_refunded_cents(db, user.business_id, order.id), int(order.refund_amount_cents or 0))
    remaining = order.total_cents - already
    if body.amount_cents > remaining:
        raise AppError("REFUND_EXCEEDS_REMAINING",
                       f"Only {max(remaining, 0)} cents remain refundable on this order", 422,
                       details={"remaining_cents": max(remaining, 0)})

    record = OrderRefund(
        business_id=user.business_id, order_id=order.id, location_id=order.location_id, kind="EXTERNAL",
        status="COMPLETED", amount_cents=body.amount_cents, reason=body.reason.strip(),
        idempotency_key=body.idempotency_key, method=body.method, external_reference=body.external_reference,
        till_session_id=till_id, created_by_user_id=user.user_id)
    db.add(record)
    # Deliberately NOT order.refund_cash_cents: that column is the POS till-native cash figure; external cash
    # refunds reach the register through the ledger row's till_session_id instead (no double counting).
    _apply_refund_to_order(order, body.amount_cents, already, body.external_reference)
    db.add(OrderEvent(
        order_id=order.id, business_id=user.business_id, old_status=order.status, new_status=order.status,
        changed_by_user_id=user.user_id,
        reason=f"External refund recorded - R{body.amount_cents / 100:.2f} via {body.method} "
               f"(ref {body.external_reference})"))
    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
        action="order.payment.external_refund_recorded", target_type="order", target_id=order.id,
        diff_json={"amount_cents": body.amount_cents, "method": body.method, "reason": body.reason.strip(),
                   "external_reference": body.external_reference, "idempotency_key": body.idempotency_key,
                   "till_session_id": str(till_id) if till_id else None,
                   "location_id": str(order.location_id) if order.location_id else None,
                   "resulting_status": order.payment_status}))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        prior = await refund_by_key(db, user.business_id, body.idempotency_key)
        if prior is None:
            raise
        return _external_out(prior, order, 0)
    await db.refresh(record)
    return _external_out(record, order, max(remaining - body.amount_cents, 0))


# ── Digital receipt resend (manager dashboard) ──────────────────────────────

class ReceiptResendRequest(BaseModel):
    phone_number: str | None = Field(default=None, max_length=32)


class ReceiptResendResponse(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    receipt_url: str
    whatsapp_status: str
    whatsapp_failure_reason: str | None = None


@router.post("/{order_id}/receipt/resend", response_model=ReceiptResendResponse)
async def resend_order_receipt(
    order_id: uuid.UUID,
    body: ReceiptResendRequest,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """
    Resend an order's digital receipt over WhatsApp — any order type/source
    (not just POS), for after-the-fact recovery (customer says they never
    got it, staff wants to re-trigger after fixing a phone number, etc.).
    OWNER/MANAGER only, since this always forces a resend even if the
    receipt already shows SENT/DELIVERED — see
    backend/app/receipts/whatsapp_receipt.py::FORCE_RESEND_ROLES, enforced
    here at the route layer (STAFF cannot reach this endpoint at all).

    Reuses the exact same underlying function every other trigger point
    uses — no second implementation of "build and send a digital receipt".
    """
    order = await require_owned(db, Order, order_id, user.business_id, label="Order")

    biz_result = await db.execute(select(Business).where(Business.id == user.business_id))
    business = biz_result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")

    explicit_phone = None
    if body.phone_number:
        explicit_phone = normalize_sa_mobile(body.phone_number)
        if explicit_phone is None:
            raise AppError(
                "INVALID_PHONE_NUMBER",
                "Enter a valid South African mobile number",
                422,
            )

    customer, phone_number_e164 = await resolve_receipt_customer_and_phone(
        db, order, user.business_id, explicit_phone,
    )

    try:
        receipt = await send_digital_receipt(
            db, order, business,
            channels={"WHATSAPP"},
            phone_number_e164=phone_number_e164,
            customer=customer,
            requested_by_user_id=user.user_id,
            force_resend=True,
        )
    except ReceiptDestinationUnavailable:
        # BUG-0073: the already-successful delivery record was left exactly
        # as it was rather than being downgraded to FAILED. Tell the caller
        # to supply a number instead of returning a misleading 200.
        raise AppError(
            "RECEIPT_NO_DESTINATION",
            "No phone number available to resend this receipt to — enter one to resend.",
            422,
        )

    receipt_url = f"{settings.BACKEND_PUBLIC_URL}{settings.API_V1_PREFIX}/r/{receipt.token}"
    return ReceiptResendResponse(
        id=receipt.id,
        order_id=receipt.order_id,
        receipt_url=receipt_url,
        whatsapp_status=receipt.whatsapp_status,
        whatsapp_failure_reason=receipt.whatsapp_failure_reason,
    )
