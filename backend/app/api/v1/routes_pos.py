"""
POS routes — order creation, checkout, till (cash-up), and till-native
refund/void, for staff ringing up in-person orders at a physical till.

Unlike the existing dashboard manual-order endpoint (POST /business/orders),
every price here is computed server-side from the live menu catalog via
shared/pricing/engine.py — the client never submits a price_cents value.

Restaurant POS redesign (Phase 2): checkout is now atomic AND pays the order
in full at the till — a POS order is created already PAID, with the correct
initial fulfilment status (ACCEPTED for items needing kitchen prep, COMPLETED
for a pure grab-and-go sale), instead of being created UNPAID/NEW and forced
through the same NEW→ACCEPTED→…→payment-prompt lifecycle a remote WhatsApp
order uses. See KNOWN_BUGS.md BUG-0035 and DECISIONS.md for the full
rationale.
"""

import uuid
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError, MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.v1.routes_orders import OrderResponse
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError, NotFoundError
from backend.app.core.ownership import require_owned
from backend.app.core.rbac import (
    AuthUser,
    require_owner_or_manager,
    require_pos_enabled,
    require_staff_or_above,
)
from backend.app.db.session import get_db
from backend.app.inventory.ledger import post_sale_consumption, reverse_sale_consumption
from backend.app.pos.pricing import POSAddOnSelection, POSItemInput, resolve_pos_items
from backend.app.payments.refunds import external_cash_refunds_cents
from backend.app.pos.till import compute_expected_cash_cents, compute_variance_cents
from backend.app.pos.locations import (
    MAX_CUSTOM_LINE_TOTAL_CENTS,
    MAX_CUSTOM_QUANTITY,
    MAX_POS_ORDER_SUBTOTAL_CENTS,
    MAX_CUSTOM_UNIT_PRICE_CENTS,
    CROSS_LOCATION_ROLES,
    PosLocationContext,
    assert_can_mutate_order_location,
    business_has_locations,
    pos_location_context,
    resolve_sale_location,
    staff_bound_location_ids,
    validate_location,
)
from backend.app.receipts.whatsapp_receipt import (
    ReceiptDestinationUnavailable,
    resolve_receipt_customer_and_phone,
    send_digital_receipt,
)
from backend.app.utils.phone import normalize_sa_mobile
from shared.enums import AuditScope, OrderSource, OrderStatus, POSPaymentMethod
from shared.pricing.engine import apply_vat_to_total
from shared.models.audit import AuditEvent
from shared.models.business import Business
from shared.models.order import Order, OrderEvent, OrderItem
from shared.models.pos_payment import POSPaymentAllocation, POSPaymentLinkIntent
from shared.models.location import BusinessLocation
from shared.models.till import TillCashMovement, TillSession, TillSessionOperator
from shared.models.user import BusinessUser
from shared.utils import format_order_number

# Pay-by-Link is only safe with a provider whose webhook verifies an exact
# amount — see docs/SPLIT_PAYMENTS_CONTRACT.md's support matrix. iKhoka and
# Stitch are deliberately excluded, not "not yet gotten to."
_POS_LINK_ELIGIBLE_PROVIDERS = ("YOCO", "PAYFAST")

router = APIRouter(prefix="/business/pos", tags=["pos"])
settings = get_settings()


# ── Schemas ──────────────────────────────────────────────────────────────────

class POSAddOnSelectionRequest(BaseModel):
    add_on_id: uuid.UUID
    quantity: int = Field(default=1, ge=1, le=99)


class POSOrderItemRequest(BaseModel):
    menu_item_id: uuid.UUID
    quantity: int = Field(ge=1, le=999)
    selected_option_ids: dict[str, str] = Field(default_factory=dict)
    add_on_selections: list[POSAddOnSelectionRequest] = Field(default_factory=list)
    removed_ingredient_ids: list[str] = Field(default_factory=list)
    special_instructions: str | None = None


class POSPaymentAllocationRequest(BaseModel):
    """
    One entry of a split-payment checkout's `payments` array. See
    docs/SPLIT_PAYMENTS_CONTRACT.md for the full design — amount_cents is
    always the portion of the order total this allocation settles, never
    the amount physically tendered (that's cash_tendered_cents, CASH only).
    """
    payment_method: str = Field(pattern=r"^(CASH|CARD|OTHER|PAY_BY_LINK)$")
    amount_cents: int = Field(gt=0)
    cash_tendered_cents: int | None = Field(default=None, ge=0)
    payment_reference: str | None = Field(default=None, max_length=255)
    payment_intent_id: uuid.UUID | None = Field(
        default=None, description="PAY_BY_LINK only — a PAID POSPaymentLinkIntent"
    )

    @model_validator(mode="after")
    def validate_shape(self) -> "POSPaymentAllocationRequest":
        if self.payment_method == "CASH":
            if self.cash_tendered_cents is None or self.cash_tendered_cents < self.amount_cents:
                raise ValueError(
                    "cash_tendered_cents is required and must be >= amount_cents for a CASH allocation"
                )
        elif self.cash_tendered_cents is not None:
            raise ValueError("cash_tendered_cents is only valid for a CASH allocation")

        if self.payment_method == "PAY_BY_LINK":
            if self.payment_intent_id is None:
                raise ValueError("payment_intent_id is required for a PAY_BY_LINK allocation")
        elif self.payment_intent_id is not None:
            raise ValueError("payment_intent_id is only valid for a PAY_BY_LINK allocation")
        return self


class POSCustomItemRequest(BaseModel):
    """A till "Add Custom Item" line (0058c): transaction-only, no catalogue
    product, staff-typed price. Never deducts stock."""
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    unit_price_cents: int = Field(gt=0, le=MAX_CUSTOM_UNIT_PRICE_CENTS)
    quantity: int = Field(ge=1, le=MAX_CUSTOM_QUANTITY)
    prep_instructions: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _strip(self) -> "POSCustomItemRequest":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("name is required")
        return self


class POSOrderCreateRequest(BaseModel):
    # min_length dropped to 0 in 0058c so a sale of only custom items is
    # possible; validate_has_lines below still requires >= 1 line overall.
    items: list[POSOrderItemRequest] = Field(default_factory=list)
    custom_items: list[POSCustomItemRequest] = Field(default_factory=list, max_length=50)
    location_id: uuid.UUID | None = None
    order_mode: str = Field(default="PICKUP", pattern=r"^(PICKUP|DELIVERY|DINE_IN)$")
    table_number: str | None = Field(default=None, max_length=32)
    customer_name: str | None = Field(default=None, max_length=255)
    customer_phone: str | None = Field(default=None, max_length=32)
    discount_cents: int = Field(default=0, ge=0)
    discount_reason: str | None = Field(default=None, max_length=255)

    # ── Loyalty redemption (POS checkout) ──────────────────────────────────
    # Deliberately no customer_id field — customer_phone is already the
    # till's identity handle (see get_or_create_customer_by_phone); accepting
    # both would invite redeeming customer A's points onto customer B's
    # receipt.
    loyalty_reward_id: uuid.UUID | None = Field(
        default=None, description="A LoyaltyReward to redeem against this sale"
    )

    # ── Payment (Phase 2 — paid at checkout, not after fulfilment) ────────
    # Exactly ONE of (payment_method) or (payments) must be given — see
    # validate_payment_shape below. `payments` is the new split-payment shape
    # (migration 0055); everything else about this endpoint is unchanged for
    # the legacy single-payment shape.
    #
    # min_length=1, not 2: PAY_BY_LINK is only ever expressed through this
    # array (the legacy `payment_method` field only accepts CASH/CARD/OTHER
    # — a payment-link intent has no equivalent top-level field), and the
    # Staff app's own "Pay by Link" option — used on its own, covering the
    # WHOLE sale, not combined with anything else — therefore sends exactly
    # one entry here. Requiring >= 2 made a standalone Pay-by-Link sale
    # impossible to complete even after the customer had actually paid
    # (BUG-0127: the intent reached PAID with no way to ever consume it into
    # an order). A single-entry array is processed by exactly the same
    # per-allocation code below as any larger one — nothing assumes N >= 2.
    payment_method: str | None = Field(default=None, pattern=r"^(CASH|CARD|OTHER)$")
    cash_tendered_cents: int | None = Field(default=None, ge=0)
    payment_reference: str | None = Field(default=None, max_length=255)
    payments: list[POSPaymentAllocationRequest] | None = Field(default=None, min_length=1)

    # A client-generated key; retrying the same checkout with the same key
    # returns the original order instead of ringing up a second sale.
    idempotency_key: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_has_lines(self) -> "POSOrderCreateRequest":
        if not self.items and not self.custom_items:
            raise ValueError("items must contain at least 1 item")
        return self

    @model_validator(mode="after")
    def validate_payment_shape(self) -> "POSOrderCreateRequest":
        if self.payments is not None and self.payment_method is not None:
            raise ValueError("Use either payment_method or payments, not both")
        if self.payments is None and self.payment_method is None:
            raise ValueError("payment_method or payments is required")
        return self

    @model_validator(mode="after")
    def validate_cash_tender(self) -> "POSOrderCreateRequest":
        if self.payment_method is None:
            # Split-payment shape — each allocation validates its own cash
            # tender via POSPaymentAllocationRequest.validate_shape above.
            return self
        if self.payment_method == POSPaymentMethod.CASH.value:
            if self.cash_tendered_cents is None:
                raise ValueError("cash_tendered_cents is required for a CASH payment")
        elif self.cash_tendered_cents is not None:
            raise ValueError("cash_tendered_cents is only valid for a CASH payment")
        return self

    @model_validator(mode="after")
    def validate_loyalty_redemption(self) -> "POSOrderCreateRequest":
        if self.loyalty_reward_id is not None:
            if not self.customer_phone:
                raise ValueError("customer_phone is required to redeem a loyalty reward")
            if not self.idempotency_key:
                # Every other field on this request tolerates a keyless
                # double-tap (the worst case is a duplicate order, itself
                # already a real problem but not a double points deduction).
                # A keyless double-tapped redemption would deduct points
                # twice for what the till operator experienced as one
                # checkout — require the same guard the order itself gets.
                raise ValueError("idempotency_key is required to redeem a loyalty reward")
        return self


class TillOpenRequest(BaseModel):
    opening_float_cents: int = Field(ge=0)
    location_id: uuid.UUID | None = None
    register_name: str | None = Field(default=None, max_length=64)


class TillCloseRequest(BaseModel):
    counted_cash_cents: int = Field(ge=0)
    notes: str | None = Field(default=None, max_length=1000)


def _non_blank_reason(v: str) -> str:
    v = (v or "").strip()
    if not v:
        raise ValueError("A reason is required")
    return v


class TillCashMovementRequest(BaseModel):
    kind: str = Field(pattern=r"^(CASH_IN|CASH_OUT)$")
    amount_cents: int = Field(gt=0, le=100_000_000)
    reason: str = Field(min_length=1, max_length=255)
    idempotency_key: str | None = Field(default=None, max_length=128)

    _reason = field_validator("reason")(_non_blank_reason)


class DrawerOpenRequest(BaseModel):
    reason: str = Field(default="No sale", min_length=1, max_length=255)
    idempotency_key: str | None = Field(default=None, max_length=128)

    _reason = field_validator("reason")(_non_blank_reason)


class DrawerEventRequest(BaseModel):
    """Contract of the printing module (pos-hooks.ts DrawerAuditSink)."""
    reason: str = Field(default="No sale", min_length=1, max_length=255)
    location_id: uuid.UUID | None = None
    register_id: str | None = Field(default=None, max_length=64,
                                    description="Till session id, or register name")
    client_event_id: str | None = Field(default=None, max_length=128)

    _reason = field_validator("reason")(_non_blank_reason)


class TillOperatorResponse(BaseModel):
    id: uuid.UUID
    till_session_id: uuid.UUID
    location_id: uuid.UUID | None
    user_id: uuid.UUID
    user_name: str | None = None
    joined_at: datetime
    left_at: datetime | None
    model_config = {"from_attributes": True}


class CashMovementListEntry(BaseModel):
    """Manager cash-movement audit row (GET /pos/cash-movements)."""
    id: uuid.UUID
    till_session_id: uuid.UUID
    register_name: str
    location_id: uuid.UUID | None
    location_name: str | None
    kind: str
    amount_cents: int
    reason: str | None
    created_by_user_id: uuid.UUID
    created_by_name: str | None
    created_at: datetime


class TillCashMovementResponse(BaseModel):
    id: uuid.UUID
    till_session_id: uuid.UUID
    location_id: uuid.UUID | None
    kind: str
    amount_cents: int
    reason: str | None
    created_by_user_id: uuid.UUID
    created_by_name: str | None = None
    created_at: datetime
    model_config = {"from_attributes": True}


class TillSessionResponse(BaseModel):
    id: uuid.UUID
    status: str
    opening_float_cents: int
    expected_cash_cents: int | None
    counted_cash_cents: int | None
    variance_cents: int | None
    # Populated only in the response returned directly by POST /close (this
    # session's own object never stores them — they're derived at close time
    # from the linked orders, same as expected_cash_cents itself).
    cash_sales_cents: int | None = None
    cash_refunds_cents: int | None = None
    opened_at: datetime
    closed_at: datetime | None
    location_id: uuid.UUID | None = None
    location_name: str | None = None
    register_name: str | None = "Main"
    notes: str | None = None
    closing_summary: dict | None = None
    # Who opened this register (Ai-CHA 2026-12-17): the name is resolved
    # server-side from business_users of the same business.
    opened_by_user_id: uuid.UUID | None = None
    opened_by_name: str | None = None
    model_config = {"from_attributes": True}


class OpenRegisterEntry(BaseModel):
    """
    One OPEN register at a location, for the staff "join a register" list.
    Deliberately minimal: no float, expected cash, variance or notes, so any
    STAFF member at the business may see it.
    """
    id: uuid.UUID
    register_name: str
    location_id: uuid.UUID | None
    location_name: str | None
    opened_by_user_id: uuid.UUID | None
    opened_by_name: str | None
    opened_at: datetime


class TillSessionHistoryEntry(BaseModel):
    """
    One past cash-up, for the owner/manager history view. Carries the staff
    names resolved server-side so the client never has to hold a user
    directory to render an audit trail.
    """
    id: uuid.UUID
    status: str
    opening_float_cents: int
    expected_cash_cents: int | None
    counted_cash_cents: int | None
    variance_cents: int | None
    opened_at: datetime
    closed_at: datetime | None
    opened_by_name: str | None = None
    closed_by_name: str | None = None
    location_id: uuid.UUID | None = None
    location_name: str | None = None
    register_name: str = "Main"
    notes: str | None = None
    closing_summary: dict | None = None


class POSRefundRequest(BaseModel):
    amount_cents: int | None = Field(default=None, ge=1, description="Defaults to a full refund of total_cents")
    reason: str | None = Field(default=None, max_length=255)

    # Money moving back to the customer does NOT imply food coming back to
    # the shelf. A refunded pizza that was already made and handed over is
    # gone; restoring its ingredients would invent stock that does not
    # physically exist. So this defaults to False and the manager must say
    # so explicitly — see void() for the case where nothing was ever made.
    restore_stock: bool = Field(
        default=False,
        description="Only true when the food physically came back and is still usable",
    )

    # Points are a marketing liability, not physical stock — giving them
    # back costs the business nothing the way un-cooking a meal would, and
    # withholding them by default would punish an honest full refund. So
    # this default is deliberately the OPPOSITE of restore_stock's default
    # above. Only takes effect on a FULL refund (amount_cents == order
    # total) — a partial refund never touches points regardless of this
    # flag, because there is no honest pro-rata answer. NOTE: as of this
    # change there is no manual points-adjustment endpoint anywhere in this
    # codebase (verified — see TODO.md) — a manager wanting to hand-correct
    # a partial-refund customer's balance today has no API to do it with;
    # that gap is real, not a documentation oversight.
    restore_loyalty_points: bool = Field(
        default=True,
        description="Full refund only — restore any loyalty points redeemed on this order. "
                     "Ignored on a partial refund.",
    )

    # Split payments (migration 0055). A FULL refund/void's cash portion is
    # always deterministic (the order's own cash allocation(s), or the
    # whole amount for a legacy single-CASH order) and this field is ignored
    # for it. A PARTIAL refund of a split order that mixes cash and
    # non-cash methods is genuinely ambiguous — which method's money is
    # being handed back is a real-world fact only the manager at the till
    # knows, not something this endpoint should guess — so it's required in
    # exactly that one case (see refund_pos_order's own comment).
    cash_refund_cents: int | None = Field(
        default=None, ge=0,
        description="Required for a PARTIAL refund of a split order that mixes cash and "
                     "non-cash payment methods — how much of THIS refund is physical cash.",
    )


class POSVoidRequest(BaseModel):
    reason: str = Field(max_length=255)


_RECEIPT_CHANNELS = {"PRINT", "WHATSAPP"}


class POSReceiptRequest(BaseModel):
    channels: list[str] = Field(min_length=1, max_length=2)
    phone_number: str | None = Field(default=None, max_length=32)
    force_resend: bool = False

    @model_validator(mode="after")
    def _validate_channels(self) -> "POSReceiptRequest":
        cleaned = [c.upper() for c in self.channels]
        unknown = sorted(set(cleaned) - _RECEIPT_CHANNELS)
        if unknown:
            raise ValueError(f"Unknown receipt channel(s): {unknown}")
        self.channels = cleaned
        return self


class POSReceiptResponse(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    receipt_url: str
    print_requested: bool
    whatsapp_requested: bool
    whatsapp_status: str
    whatsapp_failure_reason: str | None = None


class POSSettingsResponse(BaseModel):
    """
    Staff-readable subset of Business's POS settings — GET /business/settings
    itself is owner/manager-only, but a cashier needs to know which payment
    buttons to show and whether a table number is required. Never exposes
    anything beyond these till-facing toggles.
    """
    cash_enabled: bool
    card_enabled: bool
    other_payment_enabled: bool
    table_number_required: bool
    delivery_fee_cents: int
    max_staff_discount_cents: int
    # Migration 0058f. NULL = no limit on a STAFF cash-out (owner/manager are never limited).
    staff_cash_out_limit_cents: int | None = None

    # VAT — the till needs these to show a correct tax line before checkout
    vat_registered: bool = False
    vat_rate_basis_points: int = 0
    vat_inclusive_pricing: bool = True

    # Receipt/printing — drives auto-print behaviour and paper width in the UI
    receipt_paper_width_mm: int = 80
    receipt_auto_print: bool = True
    receipt_copies: int = 1
    print_kitchen_receipt: bool = False
    kitchen_ticket_mode: str | None = None

    # Inventory — the till shows the quick-wastage action only when enabled
    inventory_enabled: bool = False

    # Digital receipts — the till shows the WhatsApp receipt option only when
    # the business is actually entitled to it. Without this the cashier can
    # only discover the module is off by tapping WhatsApp and watching the
    # send come back NOT_REQUESTED, which looks like a failure to a customer
    # standing at the counter. Read-only here, exactly like inventory_enabled
    # above: this is a platform-admin-managed entitlement and the business
    # plane never writes it.
    digital_receipts_enabled: bool = False

    # Loyalty — the till shows the Loyalty staff page/nav entry only when the
    # business is actually entitled to it (UI V2.1 follow-up). Read-only
    # here, exactly like inventory_enabled/digital_receipts_enabled above:
    # this is a platform-admin-managed entitlement and the business plane
    # never writes it. Mirrors Business.loyalty_enabled directly — the ONE
    # source of truth, same column routes_loyalty.py's
    # `_require_loyalty_enabled()` reads. Replaces the earlier
    # useLoyaltyEnabled() probe (which inferred entitlement from a
    # LOYALTY_NOT_ENABLED API error) with a real field.
    loyalty_enabled: bool = False

    # Staff navigation — which tabs this tenant's bottom bar should show.
    # Display configuration only: a hidden tab never disables the underlying
    # feature, and the API for each still enforces its own permissions.
    staff_live_orders_tab_enabled: bool = True
    staff_wastage_tab_enabled: bool = True
    staff_stocktake_tab_enabled: bool = False

    # Pay by Link (migration 0055) — true only when a Pay-by-Link-eligible
    # provider (Yoco or PayFast — see docs/SPLIT_PAYMENTS_CONTRACT.md) is
    # configured. This does NOT verify WhatsApp deliverability (WABA
    # connection, approved template) — that's checked per-request when a
    # link is actually created, since it can depend on live Meta state this
    # settings snapshot can't reflect. "Split payment" itself only needs
    # >= 2 of cash_enabled/card_enabled/other_payment_enabled/
    # pay_by_link_enabled to be true — that comparison happens client-side.
    pay_by_link_enabled: bool = False

    # POS entitlement itself (migration 0057_pos_entitlement). Exposed on
    # THIS route deliberately — the one POS route a WhatsApp-only tenant
    # (pos_enabled=False) can still reach — so the Staff PWA can detect
    # "POS is off for this tenant" and adjust its own nav/till UI, instead
    # of discovering it only by having every other POS call come back 409.
    pos_enabled: bool = True
    # 0058c: the till's "Add Custom Item" button.
    custom_items_enabled: bool = False
    max_custom_unit_price_cents: int = MAX_CUSTOM_UNIT_PRICE_CENTS


class POSPaymentIntentCreateRequest(BaseModel):
    amount_cents: int = Field(gt=0)
    customer_phone: str = Field(max_length=32)


class POSPaymentIntentResponse(BaseModel):
    """
    Safe, Staff-facing state of a WhatsApp Pay-by-Link request. Deliberately
    never includes `payment_link_url` — the product requirement is
    WhatsApp-delivery-only; the cashier never sees, copies, or opens the
    raw link (see docs/SPLIT_PAYMENTS_CONTRACT.md).
    """
    id: uuid.UUID
    status: str
    amount_cents: int
    currency: str
    provider: str
    whatsapp_status: str | None
    whatsapp_failure_reason: str | None
    customer_phone_masked: str | None
    expires_at: datetime
    created_at: datetime
    paid_at: datetime | None
    # Financial-safety closeout: none of these are secrets like the raw
    # payment-link URL — a provider transaction reference, a till/cashier
    # id, and whether this intent is already attached to an order are
    # exactly what a manager/cashier resolving a paid-but-unconsumed intent
    # needs to see. Defaults keep every existing response shape additive.
    provider_reference: str | None = None
    till_session_id: uuid.UUID | None = None
    created_by_user_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None


# ── Helpers ──────────────────────────────────────────────────────────────────

def _pos_link_provider(business: Business) -> str | None:
    """
    Which Pay-by-Link-eligible provider (if any) this business has
    configured. YOCO is preferred when both are enabled — an arbitrary but
    documented tie-break; a business is expected to configure one "other"
    provider for till use, same assumption `_payment_method_enabled`'s
    OTHER bucket already makes.
    """
    if getattr(business, "pos_yoco_enabled", False):
        return "YOCO"
    if getattr(business, "pos_payfast_enabled", False):
        return "PAYFAST"
    return None


def _mask_phone(phone: str | None) -> str | None:
    """E.164 '+27821234567' -> '+27 •• ••• 1234'. Never log/return the full number elsewhere."""
    if not phone:
        return None
    digits = phone[-4:] if len(phone) >= 4 else phone
    prefix = phone[:3] if phone.startswith("+") else ""
    return f"{prefix} •• ••• {digits}".strip()


def _intent_to_response(intent: POSPaymentLinkIntent) -> POSPaymentIntentResponse:
    return POSPaymentIntentResponse(
        id=intent.id,
        status=intent.status,
        amount_cents=intent.amount_cents,
        currency=intent.currency,
        provider=intent.provider,
        whatsapp_status=intent.whatsapp_status,
        whatsapp_failure_reason=intent.whatsapp_failure_reason,
        customer_phone_masked=_mask_phone(intent.customer_phone),
        expires_at=intent.expires_at,
        created_at=intent.created_at,
        paid_at=intent.paid_at,
        provider_reference=intent.provider_reference,
        till_session_id=intent.till_session_id,
        created_by_user_id=intent.created_by_user_id,
        order_id=intent.order_id,
    )


async def _flag_pay_by_link_provider_refund_pending(
    db: AsyncSession, order: Order, amount_cents: int, cash_refund_cents: int,
) -> int:
    """
    Financial-safety closeout (Issue 3): NextGen has no verified-safe way to
    call a real Yoco/PayFast refund API from this till-native refund flow
    (see docs/SPLIT_PAYMENTS_CONTRACT.md) — recording a refund here must
    never be allowed to imply the customer's actual Pay-by-Link payment was
    returned. If any non-cash portion of this refund/void could touch a
    PAY_BY_LINK allocation, flag it PENDING_MANUAL so the Manager Dashboard
    shows an explicit "provider refund still required" state instead of a
    bare "refunded." A manager confirms the real provider-side refund
    separately via confirm_pos_order_provider_refund below — never set
    automatically.

    Returns the number of allocations flagged (0 if none — the common case
    for a cash/card-only order).
    """
    non_cash_refunded_cents = amount_cents - cash_refund_cents
    if non_cash_refunded_cents <= 0:
        return 0
    result = await db.execute(
        select(POSPaymentAllocation).where(
            POSPaymentAllocation.order_id == order.id,
            POSPaymentAllocation.payment_method == "PAY_BY_LINK",
            POSPaymentAllocation.provider_refund_status.is_(None),
        )
    )
    allocations = result.scalars().all()
    for alloc in allocations:
        alloc.provider_refund_status = "PENDING_MANUAL"
    return len(allocations)


@router.post(
    "/orders/{order_id}/confirm-provider-refund", response_model=OrderResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def confirm_pos_order_provider_refund(
    order_id: uuid.UUID,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """
    A manager's explicit statement that the REAL Yoco/PayFast refund for
    this order's Pay-by-Link allocation(s) has actually been completed
    outside NextGen (in the provider's own dashboard) — see
    _flag_pay_by_link_provider_refund_pending's docstring. Never inferred,
    never automatic; idempotent (confirming twice is a no-op, not an error,
    so a double-tap can't fail or double-log).
    """
    result = await db.execute(
        select(Order)
        .where(Order.id == order_id, Order.business_id == user.business_id)
        .with_for_update()
    )
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))

    alloc_result = await db.execute(
        select(POSPaymentAllocation).where(
            POSPaymentAllocation.order_id == order.id,
            POSPaymentAllocation.payment_method == "PAY_BY_LINK",
            POSPaymentAllocation.provider_refund_status == "PENDING_MANUAL",
        )
    )
    allocations = alloc_result.scalars().all()
    if not allocations:
        raise AppError(
            "NO_PENDING_PROVIDER_REFUND",
            "This order has no Pay-by-Link refund awaiting provider confirmation",
            422,
        )

    now = datetime.now(timezone.utc)
    for alloc in allocations:
        alloc.provider_refund_status = "CONFIRMED"
        alloc.provider_refund_confirmed_at = now
        alloc.provider_refund_confirmed_by_user_id = user.user_id

    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value,
        business_id=user.business_id,
        actor_user_id=user.user_id,
        action="order.pos.provider_refund_confirmed",
        target_type="order",
        target_id=order.id,
        diff_json={"allocation_ids": [str(a.id) for a in allocations]},
    ))

    await db.commit()
    await db.refresh(order)
    return OrderResponse.model_validate(order)


async def _compute_cash_portion(db: AsyncSession, order: Order, requested_cents: int) -> int:
    """
    How much of `requested_cents` (an amount being refunded or voided) is
    physical cash, for till reconciliation (Order.refund_cash_cents).
    Deterministic in every case this is called for — see refund_pos_order's
    own comment for the one case (a partial refund of a split order mixing
    cash and non-cash methods) this function is deliberately NOT used for.
    """
    if order.payment_method == POSPaymentMethod.CASH.value:
        return requested_cents
    if order.payment_method == "SPLIT":
        alloc_result = await db.execute(
            select(func.coalesce(func.sum(POSPaymentAllocation.amount_cents), 0)).where(
                POSPaymentAllocation.order_id == order.id,
                POSPaymentAllocation.payment_method == "CASH",
            )
        )
        cash_allocated = alloc_result.scalar_one_or_none() or 0
        return min(cash_allocated, requested_cents)
    return 0


async def _get_open_till(
    db: AsyncSession, business_id: uuid.UUID,
    location_id: uuid.UUID | None = None, register_name: str | None = None,
) -> TillSession:
    """
    Load (and lock) this business's OPEN till session.

    Locked FOR UPDATE for the rest of the caller's transaction so a checkout
    cannot attach to a session that a concurrent `close_till` is in the
    middle of totalling (see `close_till`, which locks the same row) — one
    of the two commits will simply wait for the other instead of both
    reading a stale/half-computed state.

    `uq_till_sessions_one_open_per_business` (migration 0032) should make
    more than one OPEN row impossible, but this is belt-and-braces: if it
    ever happens anyway (e.g. a row inserted before that migration ran),
    `scalar_one_or_none()` raises `MultipleResultsFound` rather than 500ing
    every checkout for this business — fall back to the most recently
    opened session and log it as the real bug it would be.
    """
    # 0058c: a multi-location sale attaches to an OPEN register of ITS
    # location (named register, or the only one open there); a tenant
    # without locations keeps the single legacy session.
    query = (
        select(TillSession)
        .where(
            TillSession.business_id == business_id,
            TillSession.status == "OPEN",
        )
        .with_for_update()
    )
    if location_id is not None:
        query = query.where(TillSession.location_id == location_id)
        if register_name:
            query = query.where(TillSession.register_name == register_name)
        else:
            count = (await db.execute(
                select(func.count(TillSession.id)).where(
                    TillSession.business_id == business_id,
                    TillSession.status == "OPEN",
                    TillSession.location_id == location_id,
                )
            )).scalar_one()
            if count > 1:
                raise AppError("REGISTER_REQUIRED",
                               "More than one register is open here - choose your register", 409)
    try:
        session = (await db.execute(query)).scalar_one_or_none()
    except MultipleResultsFound:
        import logging
        logging.getLogger("nextgen").error(
            "Multiple OPEN till sessions found for business %s — this should "
            "be impossible after uq_till_sessions_one_open_per_business; "
            "falling back to the most recently opened session",
            business_id,
        )
        fallback = await db.execute(
            query.order_by(TillSession.opened_at.desc()).limit(1)
        )
        session = fallback.scalars().first()

    if not session:
        raise AppError(
            "TILL_NOT_OPEN",
            "Open the till before ringing up a sale",
            409,
        )
    return session


def _is_unique_violation(exc: IntegrityError, constraint_name: str) -> bool:
    """
    True if this IntegrityError is a violation of the named unique
    constraint/index — checked against the driver's own error text (what
    Postgres actually reports for a unique_violation) rather than an
    asyncpg-specific attribute, so this stays driver-agnostic.
    """
    return constraint_name in str(getattr(exc, "orig", exc))


async def _replay_idempotent_checkout(
    db: AsyncSession,
    business_id: uuid.UUID,
    idempotency_key: str | None,
    exc: IntegrityError,
    attempted_total_cents: int,
    attempted_item_count: int,
) -> Order | None:
    """
    A double-tapped checkout with the SAME idempotency key can both pass the
    initial "does this key already exist?" lookup before either has
    committed — `uq_orders_business_idempotency_key` (migration 0023) is
    what actually decides the winner, and the loser must replay the
    winner's order instead of 500ing.

    Returns the winning order, or None if this IntegrityError was NOT an
    idempotency-key collision — the caller must re-raise in that case, since
    any other constraint violation is a real bug this must never mask.
    """
    if not idempotency_key or not _is_unique_violation(exc, "uq_orders_business_idempotency_key"):
        return None

    existing = await db.execute(
        select(Order).where(
            Order.business_id == business_id,
            Order.idempotency_key == idempotency_key,
        )
    )
    existing_order = existing.scalar_one_or_none()
    if not existing_order:
        # The row that won the race committed strictly before this insert
        # could fail against it, so it should be visible by now. If it
        # somehow isn't, this wasn't a clean replay — let the original
        # error propagate rather than silently returning nothing useful.
        return None

    if existing_order.total_cents != attempted_total_cents or len(existing_order.items) != attempted_item_count:
        import logging
        logging.getLogger("nextgen").warning(
            "Idempotency replay for key=%s returned a different order than "
            "this request would have created: existing total_cents=%s "
            "items=%s vs this request's total_cents=%s items=%s",
            idempotency_key, existing_order.total_cents, len(existing_order.items),
            attempted_total_cents, attempted_item_count,
        )
    return existing_order


_POS_METHOD_SETTING = {
    POSPaymentMethod.CASH.value: "pos_cash_enabled",
    POSPaymentMethod.CARD.value: "pos_card_enabled",
    # OTHER is a catch-all for whichever specific "other" provider a business
    # has switched on (PayFast/Yoco/iKhokha/Direct EFT) — any one of them
    # being enabled is enough to show/accept the generic "Other" button.
}


def _payment_method_enabled(business: Business, payment_method: str) -> bool:
    if payment_method == POSPaymentMethod.CASH.value:
        return business.pos_cash_enabled
    if payment_method == POSPaymentMethod.CARD.value:
        return business.pos_card_enabled
    return (
        business.pos_payfast_enabled
        or business.pos_yoco_enabled
        or business.pos_ikhoka_enabled
        or business.pos_direct_eft_enabled
        or business.pos_other_payment_enabled
    )


@router.get("/settings", response_model=POSSettingsResponse)
async def get_pos_settings(
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """Which payment buttons the till should show, and whether it must collect a table number."""
    result = await db.execute(select(Business).where(Business.id == user.business_id))
    business = result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")
    return POSSettingsResponse(
        pos_enabled=business.pos_enabled,
        digital_receipts_enabled=business.digital_receipts_enabled,
        cash_enabled=business.pos_cash_enabled,
        card_enabled=business.pos_card_enabled,
        other_payment_enabled=(
            business.pos_payfast_enabled
            or business.pos_yoco_enabled
            or business.pos_ikhoka_enabled
            or business.pos_direct_eft_enabled
            or business.pos_other_payment_enabled
        ),
        table_number_required=business.pos_table_number_required,
        delivery_fee_cents=business.delivery_fee_cents,
        max_staff_discount_cents=business.max_staff_discount_cents,
        staff_cash_out_limit_cents=getattr(business, "staff_cash_out_limit_cents", None),
        vat_registered=business.vat_registered,
        vat_rate_basis_points=business.vat_rate_basis_points,
        vat_inclusive_pricing=business.vat_inclusive_pricing,
        receipt_paper_width_mm=business.receipt_paper_width_mm,
        receipt_auto_print=business.receipt_auto_print,
        receipt_copies=business.receipt_copies,
        print_kitchen_receipt=business.print_kitchen_receipt,
        kitchen_ticket_mode=business.kitchen_ticket_mode,
        inventory_enabled=business.inventory_enabled,
        loyalty_enabled=business.loyalty_enabled,
        staff_live_orders_tab_enabled=business.staff_live_orders_tab_enabled,
        staff_wastage_tab_enabled=business.staff_wastage_tab_enabled,
        # A stocktake tab is only useful if there is stock to count. Gating the
        # display on both flags means enabling the tab before the inventory
        # module cannot strand staff on a tab whose API will refuse them.
        staff_stocktake_tab_enabled=(
            business.staff_stocktake_tab_enabled and business.inventory_enabled
        ),
        pay_by_link_enabled=_pos_link_provider(business) is not None,
        custom_items_enabled=bool(getattr(business, "pos_custom_items_enabled", False)),
    )


# ── WhatsApp Pay by Link — payment-link intents ───────────────────────────────
# A payment-link intent is created BEFORE any order exists (the customer may
# take anywhere from seconds to never to pay a link sent to their phone).
# It becomes a POSPaymentAllocation row only once PAID and consumed by a
# final checkout — see shared/models/pos_payment.py and
# docs/SPLIT_PAYMENTS_CONTRACT.md for the full design.

async def _load_pos_payment_intent(
    db: AsyncSession, business_id: uuid.UUID, intent_id: uuid.UUID, *, for_update: bool = False,
) -> POSPaymentLinkIntent:
    query = select(POSPaymentLinkIntent).where(
        POSPaymentLinkIntent.id == intent_id,
        POSPaymentLinkIntent.business_id == business_id,
    )
    if for_update:
        query = query.with_for_update()
    result = await db.execute(query)
    intent = result.scalar_one_or_none()
    if not intent:
        raise NotFoundError("POSPaymentLinkIntent", str(intent_id))
    return intent


def _maybe_expire(intent: POSPaymentLinkIntent) -> bool:
    """Lazy expiry — PENDING past expires_at becomes EXPIRED. Returns True if changed."""
    if intent.status == "PENDING" and intent.expires_at <= datetime.now(timezone.utc):
        intent.status = "EXPIRED"
        return True
    return False


@router.post(
    "/payment-intents", response_model=POSPaymentIntentResponse, status_code=201,
    dependencies=[Depends(require_pos_enabled)],
)
async def create_pos_payment_intent(
    body: POSPaymentIntentCreateRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    Create a WhatsApp-delivered payment-link request for a POS split-payment
    allocation. Never returns the raw payment link — only a safe status the
    Staff app can poll (GET .../{id}).
    """
    biz_result = await db.execute(select(Business).where(Business.id == user.business_id))
    business = biz_result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")

    till_query = select(TillSession.id).where(
        TillSession.business_id == user.business_id,
        TillSession.status == "OPEN",
    )
    # 0058c: with several registers open, use this till's location/register.
    if not isinstance(pos_ctx, PosLocationContext):
        pos_ctx = PosLocationContext(None, None)
    intent_location_id = await resolve_sale_location(db, user.business_id, None, pos_ctx, user) \
        if (pos_ctx.raw_location_id or pos_ctx.bound_location_ids is not None) else None
    if intent_location_id is not None:
        till_query = till_query.where(TillSession.location_id == intent_location_id)
        if pos_ctx.register_name:
            till_query = till_query.where(TillSession.register_name == pos_ctx.register_name)
    till_result = await db.execute(till_query.order_by(TillSession.opened_at.desc()).limit(1))
    till_session_id = till_result.scalar_one_or_none()
    if not till_session_id:
        raise AppError("TILL_NOT_OPEN", "Open the till before requesting a payment link", 409)

    provider_name = _pos_link_provider(business)
    if not provider_name:
        raise AppError(
            "PAY_BY_LINK_NOT_AVAILABLE",
            "No Pay-by-Link-eligible payment provider (Yoco or PayFast) is configured for this business",
            409,
        )

    try:
        normalized_phone = normalize_sa_mobile(body.customer_phone)
    except ValueError as exc:
        raise AppError("INVALID_PHONE_NUMBER", str(exc), 422)

    now = datetime.now(timezone.utc)
    intent = POSPaymentLinkIntent(
        business_id=user.business_id,
        till_session_id=till_session_id,
        created_by_user_id=user.user_id,
        amount_cents=body.amount_cents,
        currency=business.currency or "ZAR",
        provider=provider_name,
        status="PENDING",
        customer_phone=normalized_phone,
        whatsapp_status="NOT_SENT",
        created_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    db.add(intent)
    await db.flush()  # assigns intent.id, needed for the provider correlation reference below

    from backend.app.payments.registry import get_provider
    provider = get_provider(provider_name, business)
    payment_link_url = await provider.create_payment_link(
        None, business,
        amount_cents=intent.amount_cents,
        external_reference=f"pos_intent:{intent.id}",
    )
    if not payment_link_url:
        intent.status = "FAILED"
        intent.whatsapp_status = "FAILED"
        intent.whatsapp_failure_reason = "Payment provider did not return a payment link"
        await db.commit()
        await db.refresh(intent)
        return _intent_to_response(intent)

    intent.payment_link_url = payment_link_url

    from backend.app.payments.pos_link_whatsapp import send_pos_payment_link
    await send_pos_payment_link(db, intent, business, payment_link_url)

    await db.commit()
    await db.refresh(intent)
    return _intent_to_response(intent)


@router.get(
    "/payment-intents/unconsumed-paid", response_model=list[POSPaymentIntentResponse],
    dependencies=[Depends(require_pos_enabled)],
)
async def list_unconsumed_paid_pos_payment_intents(
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """
    Financial-safety closeout (Issue 2): a Pay-by-Link intent that reached
    PAID but was never consumed into an order (the cashier backed out of
    the payment screen, the browser crashed, etc.) is real, received money
    with nowhere to go — it must never silently disappear. The Staff app
    polls this on load/till-open and shows a persistent "Payment received
    but sale not completed" warning with a resume path for anything it
    returns; see docs/SPLIT_PAYMENTS_CONTRACT.md.

    Registered BEFORE GET /payment-intents/{intent_id} below — FastAPI
    matches path routes in registration order, and "unconsumed-paid" would
    otherwise be swallowed by {intent_id} and fail UUID validation.

    Deliberately business-wide, not scoped to the currently-open till — the
    till that created the intent may since have been closed (or a new one
    opened), but the money doesn't stop being real just because the till
    session changed. Ordered oldest-first so the longest-stuck payment is
    the one a cashier/manager sees first.
    """
    result = await db.execute(
        select(POSPaymentLinkIntent)
        .where(
            POSPaymentLinkIntent.business_id == user.business_id,
            POSPaymentLinkIntent.status == "PAID",
            POSPaymentLinkIntent.order_id.is_(None),
        )
        .order_by(POSPaymentLinkIntent.paid_at.asc())
    )
    intents = result.scalars().all()
    return [_intent_to_response(i) for i in intents]


@router.get(
    "/payment-intents/{intent_id}", response_model=POSPaymentIntentResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def get_pos_payment_intent(
    intent_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    intent = await _load_pos_payment_intent(db, user.business_id, intent_id)
    if _maybe_expire(intent):
        await db.commit()
        await db.refresh(intent)
    return _intent_to_response(intent)


@router.post(
    "/payment-intents/{intent_id}/resend", response_model=POSPaymentIntentResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def resend_pos_payment_intent(
    intent_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """Re-sends the SAME link for a still-PENDING intent — never creates a second payable link."""
    intent = await _load_pos_payment_intent(db, user.business_id, intent_id, for_update=True)
    if _maybe_expire(intent):
        await db.commit()
        await db.refresh(intent)
        return _intent_to_response(intent)
    if intent.status != "PENDING":
        raise AppError("PAYMENT_INTENT_NOT_PENDING", f"Cannot resend — this payment link is {intent.status}", 422)
    if not intent.payment_link_url:
        raise AppError("PAYMENT_LINK_UNAVAILABLE", "No payment link exists to resend", 422)

    # Best-effort resend rate limit — protects against a double-tapped resend
    # button creating WhatsApp send spam. Redis-backed so it holds across
    # multiple backend instances; if Redis is unreachable, fail open rather
    # than block a legitimate resend over an unrelated infra hiccup.
    try:
        from backend.app.db.session import get_redis
        redis = await get_redis()
        allowed = await redis.set(f"pos_intent_resend:{intent.id}", "1", nx=True, ex=10)
        if not allowed:
            raise AppError("RESEND_TOO_SOON", "Please wait a few seconds before resending", 429)
    except AppError:
        raise
    except Exception:
        pass

    biz_result = await db.execute(select(Business).where(Business.id == user.business_id))
    business = biz_result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")

    from backend.app.payments.pos_link_whatsapp import send_pos_payment_link
    await send_pos_payment_link(db, intent, business, intent.payment_link_url)
    await db.commit()
    await db.refresh(intent)
    return _intent_to_response(intent)


@router.post(
    "/payment-intents/{intent_id}/cancel", response_model=POSPaymentIntentResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def cancel_pos_payment_intent(
    intent_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    intent = await _load_pos_payment_intent(db, user.business_id, intent_id, for_update=True)
    if _maybe_expire(intent):
        await db.commit()
        await db.refresh(intent)
        return _intent_to_response(intent)
    if intent.status != "PENDING":
        raise AppError("PAYMENT_INTENT_NOT_PENDING", f"Cannot cancel — this payment link is {intent.status}", 422)
    intent.status = "CANCELLED"
    intent.cancelled_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(intent)
    return _intent_to_response(intent)


# ── Order creation / checkout ─────────────────────────────────────────────────

@router.post(
    "/orders", response_model=OrderResponse, status_code=201,
    dependencies=[Depends(require_pos_enabled)],
)
async def create_pos_order(
    body: POSOrderCreateRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    Ring up and PAY for an order at the till in one atomic operation. Every
    menu item / option / add-on ID is re-validated against this business's
    live catalog and priced via shared/pricing/engine.py — no client-
    submitted price is ever trusted. Unlike a WhatsApp/manual order, a POS
    order is created already payment_status=PAID; its fulfilment status
    starts at ACCEPTED (if any item needs kitchen prep) or COMPLETED
    (grab-and-go) — never NEW, since ringing it up at the till already IS
    the acceptance moment.
    """
    # ── Idempotency: a retried/double-tapped checkout must never create a
    #    second sale — return the original order unchanged instead. ───────
    if body.idempotency_key:
        existing = await db.execute(
            select(Order).where(
                Order.business_id == user.business_id,
                Order.idempotency_key == body.idempotency_key,
            )
        )
        existing_order = existing.scalar_one_or_none()
        if existing_order:
            return OrderResponse.model_validate(existing_order)

    # ── 0058c: which location is this sale for? Validated against the JWT's
    #    business; None for a tenant without locations (unchanged path). ──
    sale_location_id = await resolve_sale_location(db, user.business_id, body.location_id, pos_ctx, user)

    # ── Till must be open before any sale can be rung up ──────────────────
    till_session = await _get_open_till(
        db, user.business_id, sale_location_id,
        pos_ctx.register_name if sale_location_id and isinstance(pos_ctx, PosLocationContext) else None,
    )

    biz_check_result = await db.execute(
        select(Business).where(Business.id == user.business_id)
    )
    business = biz_check_result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")

    # Loyalty commercial-package gate (migration 0051, KNOWN_BUGS.md
    # BUG-0107) — checked as early as possible, right after the business is
    # loaded and before ANY mutation (customer creation, item resolution,
    # the order-number sequence increment, or redemption itself), so a
    # request carrying loyalty_reward_id from a non-entitled business is
    # refused with nothing touched. Deliberately scoped to loyalty_reward_id
    # only, not to customer_phone alone — a plain customer lookup/points
    # EARNING is NOT gated (see routes_loyalty.py's module docstring and
    # DECISIONS.md for the earning-vs-redemption carve-out reasoning).
    if body.loyalty_reward_id is not None and not business.loyalty_enabled:
        raise AppError(
            "LOYALTY_NOT_ENABLED",
            "The loyalty module is not enabled for this business",
            409,
        )

    if body.payments is not None:
        for p in body.payments:
            if p.payment_method == "PAY_BY_LINK":
                if not _pos_link_provider(business):
                    raise AppError(
                        "PAYMENT_METHOD_NOT_ACCEPTED",
                        "This business does not accept Pay by Link at the till",
                        422,
                    )
            elif not _payment_method_enabled(business, p.payment_method):
                raise AppError(
                    "PAYMENT_METHOD_NOT_ACCEPTED",
                    f"This business does not accept {p.payment_method} at the till",
                    422,
                )
    elif not _payment_method_enabled(business, body.payment_method):
        raise AppError(
            "PAYMENT_METHOD_NOT_ACCEPTED",
            f"This business does not accept {body.payment_method} at the till",
            422,
        )

    if business.pos_table_number_required and body.order_mode == "DINE_IN" and not body.table_number:
        raise AppError("TABLE_NUMBER_REQUIRED", "A table number is required for dine-in orders", 422)

    item_inputs = [
        POSItemInput(
            menu_item_id=item.menu_item_id,
            quantity=item.quantity,
            selected_option_ids=item.selected_option_ids,
            add_on_selections=[
                POSAddOnSelection(add_on_id=sel.add_on_id, quantity=sel.quantity)
                for sel in item.add_on_selections
            ],
            removed_ingredient_ids=item.removed_ingredient_ids,
            special_instructions=item.special_instructions,
        )
        for item in body.items
    ]

    # Resolve and price every line item against the live menu BEFORE any
    # mutation — an invalid item/option/add-on must never consume an order
    # number or leave a partial order behind.
    resolved_items = await resolve_pos_items(db, user.business_id, item_inputs) if item_inputs else []
    subtotal_cents = sum(r.breakdown.line_total_cents for r in resolved_items)

    # 0058c custom lines: only when the tenant switched the feature on. The
    # price is the staff-typed one (bounded by POSCustomItemRequest); every
    # catalogue line above is still priced server-side.
    if body.custom_items and not business.pos_custom_items_enabled:
        raise AppError("CUSTOM_ITEMS_NOT_ENABLED", "Custom items are not enabled for this business", 409)
    custom_line_totals = [c.unit_price_cents * c.quantity for c in body.custom_items]
    if any(t > MAX_CUSTOM_LINE_TOTAL_CENTS for t in custom_line_totals):
        raise AppError(
            "CUSTOM_LINE_TOO_LARGE",
            f"A custom line cannot exceed R{MAX_CUSTOM_LINE_TOTAL_CENTS // 100:,}",
            422,
        )
    subtotal_cents += sum(custom_line_totals)
    if subtotal_cents > MAX_POS_ORDER_SUBTOTAL_CENTS:
        raise AppError(
            "ORDER_TOTAL_TOO_LARGE",
            f"An order cannot exceed R{MAX_POS_ORDER_SUBTOTAL_CENTS // 100:,}",
            422,
        )

    if body.discount_cents > subtotal_cents:
        raise AppError(
            "DISCOUNT_EXCEEDS_SUBTOTAL",
            "Discount cannot exceed the order subtotal",
            422,
        )

    max_staff_discount = business.max_staff_discount_cents or 0
    if body.discount_cents > 0 and user.role != "OWNER" and body.discount_cents > max_staff_discount:
        raise AppError(
            "DISCOUNT_LIMIT_EXCEEDED",
            f"This discount requires owner approval (staff limit is {max_staff_discount} cents)",
            403,
        )

    # ── Loyalty: link the Customer record BEFORE any money math or the
    #    order-number increment below. Moved here from after the order-
    #    number increment for two reasons: (1) a reward redemption (below)
    #    needs a resolved customer before the discount/total can be
    #    computed, and (2) get_or_create_customer_by_phone's own flush used
    #    to run AFTER the order-number sequence had already been
    #    incremented, so a failure inside it (e.g. an invalid phone number)
    #    burned an order number permanently — moving the whole block earlier
    #    fixes that defect too (see KNOWN_BUGS.md). ───────────────────────
    order_id = uuid.uuid4()
    customer = None
    customer_id = None
    program = None
    if body.customer_phone:
        from backend.app.loyalty.engine import get_or_create_customer_by_phone
        from shared.models.loyalty import LoyaltyProgram
        program_result = await db.execute(
            select(LoyaltyProgram).where(LoyaltyProgram.business_id == user.business_id)
        )
        program = program_result.scalar_one_or_none()
        if program and program.is_enabled:
            customer = await get_or_create_customer_by_phone(
                db, user.business_id, body.customer_phone, body.customer_name,
            )
            customer_id = customer.id

    # ── Loyalty: redeem a reward, if requested. Resolved AFTER subtotal (the
    #    clamp below needs it) but BEFORE delivery fee/VAT/net_total_cents —
    #    "the money" — are computed, so the redemption's clamped discount is
    #    already baked into total_cents rather than bolted on afterwards.
    #    Deliberately excluded from the max_staff_discount_cents check
    #    above: a reward the owner configured in the catalogue already
    #    carries the owner's authorisation — routing every reward through
    #    owner sign-off at the till would make the feature unusable. ──────
    redemption = None
    reward = None
    loyalty_discount_cents = 0
    if body.loyalty_reward_id is not None:
        from backend.app.loyalty.engine import redeem_reward_for_checkout
        from shared.models.loyalty import LoyaltyReward

        if not program or not program.is_enabled:
            raise AppError("LOYALTY_DISABLED", "Loyalty programme is not enabled for this business", 422)

        reward_result = await db.execute(
            select(LoyaltyReward).where(
                LoyaltyReward.id == body.loyalty_reward_id,
                LoyaltyReward.business_id == user.business_id,
            )
        )
        reward = reward_result.scalar_one_or_none()
        if not reward:
            raise NotFoundError("LoyaltyReward", str(body.loyalty_reward_id))

        max_discountable_cents = max(0, subtotal_cents - body.discount_cents)
        redemption = await redeem_reward_for_checkout(
            db, user.business_id, customer, reward, program,
            order_id=order_id,
            max_discountable_cents=max_discountable_cents,
        )
        loyalty_discount_cents = redemption.discount_cents

    delivery_fee_cents = business.delivery_fee_cents if body.order_mode == "DELIVERY" else 0
    net_total_cents = max(
        0, subtotal_cents - body.discount_cents - loyalty_discount_cents + delivery_fee_cents
    )

    # ── VAT ───────────────────────────────────────────────────────────────
    # Computed BEFORE cash validation because exclusive VAT increases what
    # the customer actually owes. Inclusive (the SA norm) leaves the total
    # untouched and only reports the tax portion inside it, so switching VAT
    # on never silently reprices a tenant's menu.
    if business.vat_registered:
        total_cents, tax_cents = apply_vat_to_total(
            net_total_cents,
            business.vat_rate_basis_points,
            business.vat_inclusive_pricing,
        )
    else:
        total_cents, tax_cents = net_total_cents, 0

    # ── Payment validation — computed here, never trusted from the client ─
    # total_cents already nets the loyalty discount out, so any payment
    # allocation only ever needs to cover what's actually owed after
    # redemption.
    now = datetime.now(timezone.utc)
    change_due_cents = None
    pay_by_link_intents: list[POSPaymentLinkIntent] = []  # locked + validated; consumed below on success

    if body.payments is not None:
        sum_cents = sum(p.amount_cents for p in body.payments)
        if sum_cents != total_cents:
            raise AppError(
                "PAYMENT_TOTAL_MISMATCH",
                f"Payment allocations sum to {sum_cents} cents but the order total is {total_cents} cents",
                422,
            )
        for p in body.payments:
            if p.payment_method != "PAY_BY_LINK":
                continue
            # Locked for the rest of this transaction — a concurrent checkout
            # trying to consume the SAME intent blocks here until this one
            # commits or rolls back, so a paid intent can never be attached
            # to two orders (see docs/SPLIT_PAYMENTS_CONTRACT.md).
            intent_result = await db.execute(
                select(POSPaymentLinkIntent)
                .where(
                    POSPaymentLinkIntent.id == p.payment_intent_id,
                    POSPaymentLinkIntent.business_id == user.business_id,
                )
                .with_for_update()
            )
            intent = intent_result.scalar_one_or_none()
            if not intent:
                raise NotFoundError("POSPaymentLinkIntent", str(p.payment_intent_id))

            if intent.status == "CONSUMED":
                # A double-tapped retry of THIS SAME checkout (identical
                # idempotency_key) can race itself past the early
                # idempotency lookup above before either side has committed.
                # If the order this intent was already consumed into
                # carries the same idempotency_key, replay it instead of
                # erroring — a genuinely different checkout trying to reuse
                # an already-spent intent is rejected below.
                if body.idempotency_key and intent.order_id:
                    existing_result = await db.execute(
                        select(Order).where(Order.id == intent.order_id)
                    )
                    existing_order = existing_result.scalar_one_or_none()
                    if existing_order and existing_order.idempotency_key == body.idempotency_key:
                        return OrderResponse.model_validate(existing_order)
                raise AppError(
                    "PAYMENT_INTENT_ALREADY_CONSUMED",
                    "This payment link has already been used for a completed sale",
                    409,
                )
            if intent.status != "PAID":
                raise AppError(
                    "PAYMENT_INTENT_NOT_PAID",
                    f"This payment link is {intent.status.lower()}, not paid",
                    422,
                )
            if intent.amount_cents != p.amount_cents:
                raise AppError(
                    "PAYMENT_INTENT_AMOUNT_MISMATCH",
                    "This payment link's confirmed amount does not match the allocation",
                    422,
                )
            pay_by_link_intents.append(intent)

        # All allocations validated — consume every PAY_BY_LINK intent now.
        # These mutations ride in the same session/transaction as the order
        # insert below and commit (or roll back) together with it.
        for intent in pay_by_link_intents:
            intent.status = "CONSUMED"
            intent.order_id = order_id
            intent.consumed_at = now
    elif body.payment_method == POSPaymentMethod.CASH.value:
        if body.cash_tendered_cents < total_cents:
            raise AppError(
                "INSUFFICIENT_CASH_TENDERED",
                f"Cash received ({body.cash_tendered_cents} cents) is less than the total ({total_cents} cents)",
                422,
            )
        change_due_cents = body.cash_tendered_cents - total_cents

    # A sale containing ANY item that needs kitchen prep goes to the kitchen
    # (starting at ACCEPTED — no separate "accept" click, since paying for
    # it at the till already is the acceptance). A pure grab-and-go sale
    # (drinks, packaged snacks) completes immediately with no kitchen ticket.
    needs_kitchen = any(r.requires_preparation for r in resolved_items) or any(
        bool((c.prep_instructions or "").strip()) for c in body.custom_items
    )
    initial_status = OrderStatus.ACCEPTED if needs_kitchen else OrderStatus.COMPLETED

    # ── Atomic order-number increment (same pattern as the manual-order route) ─
    result = await db.execute(
        sa_update(Business)
        .where(Business.id == user.business_id)
        .values(order_number_sequence=Business.order_number_sequence + 1)
        .returning(Business.order_number_sequence, Business.currency)
    )
    row = result.one_or_none()
    if not row:
        raise NotFoundError("Business")
    seq, currency = row

    # Legacy single-payment sale: Order's own payment_method/reference/
    # cash fields are populated exactly as before this feature shipped.
    # Split sale: Order.payment_method becomes the "SPLIT" summary marker
    # and these per-order fields are left null — the real breakdown lives
    # only in the pos_payment_allocations rows created below (unified
    # design, see shared/models/pos_payment.py's module docstring).
    #
    # DECISION (financial-safety closeout, Issue 5): a `payments[]` checkout
    # with exactly one PAY_BY_LINK entry (the standalone-Pay-by-Link case,
    # BUG-0127) is ALSO labelled "SPLIT" here, not "PAY_BY_LINK" — reviewed
    # and deliberately left as-is, not an oversight. "SPLIT" is the literal
    # string every other reader of this column already keys off to decide
    # "read the real breakdown from pos_payment_allocations instead of my
    # own single-method fields": receipts/document.py::build_receipt_
    # document, the Manager Dashboard's order-detail breakdown block, and
    # (for a legacy-fallback order) till cash-up / refund's own
    # _compute_cash_portion / _require_open_till_for_cash_reversal.
    # Introducing a second string with the identical meaning would require
    # touching every one of those to also recognise it, multiplying
    # regression risk across several files purely for a cosmetic label —
    # exactly the "risky compatibility change merely for aesthetics" this
    # task explicitly said not to make. Every actual money question
    # (amount, provider, till impact, refund honesty) is already answered
    # correctly from the allocation row itself regardless of this label.
    order_payment_method = "SPLIT" if body.payments is not None else body.payment_method

    order = Order(
        id=order_id,
        business_id=user.business_id,
        customer_id=customer_id,
        order_number=format_order_number(seq),
        status=initial_status.value,
        payment_status="PAID",
        payment_required=False,
        payment_method=order_payment_method,
        payment_reference=(body.payment_reference if body.payments is None else None),
        paid_at=now,
        cash_tendered_cents=(body.cash_tendered_cents if body.payments is None else None),
        change_due_cents=(change_due_cents if body.payments is None else None),
        till_session_id=till_session.id,
        location_id=sale_location_id,
        idempotency_key=body.idempotency_key,
        created_by_user_id=user.user_id,
        order_mode=body.order_mode,
        table_number=body.table_number if body.order_mode == "DINE_IN" else None,
        source=OrderSource.POS.value,
        subtotal_cents=subtotal_cents,
        delivery_fee_cents=delivery_fee_cents,
        discount_cents=body.discount_cents,
        tax_cents=tax_cents,
        discount_reason=body.discount_reason,
        discount_approved_by_user_id=user.user_id if body.discount_cents > 0 else None,
        loyalty_discount_cents=loyalty_discount_cents,
        loyalty_reward_id=reward.id if redemption else None,
        loyalty_points_redeemed=redemption.points_cost if redemption else 0,
        loyalty_reward_name=redemption.reward_name if redemption else None,
        total_cents=total_cents,
        currency=currency,
        customer_name=body.customer_name,
        phone_number=body.customer_phone,
        confirmed_at=now,
        accepted_at=now if initial_status == OrderStatus.ACCEPTED else None,
        completed_at=now if initial_status == OrderStatus.COMPLETED else None,
    )
    db.add(order)

    # ── Everything from here to the final commit is one all-or-nothing
    #    attempt. A double-tapped checkout with the SAME idempotency_key can
    #    race past the early replay-lookup above before either side has
    #    committed — the partial unique index on (business_id,
    #    idempotency_key) is what actually decides the winner. The loser's
    #    flush/commit raises IntegrityError here (Postgres enforces a
    #    non-deferred unique index immediately, so this most often surfaces
    #    at the `db.flush()` right after `db.add(order)`, not at the final
    #    commit) — caught below and replayed into the winner's order instead
    #    of propagating as an unhandled 500. ───────────────────────────────
    try:
        await db.flush()

        for resolved in resolved_items:
            db.add(OrderItem(
                order_id=order.id,
                business_id=user.business_id,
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
                special_instructions=resolved.special_instructions,
            ))

        for custom, line_total in zip(body.custom_items, custom_line_totals):
            db.add(OrderItem(
                order_id=order.id,
                business_id=user.business_id,
                menu_item_id=None,
                name_snapshot=custom.name,
                base_price_cents=custom.unit_price_cents,
                option_adjustment_cents=0,
                add_on_total_cents=0,
                unit_price_cents=custom.unit_price_cents,
                quantity=custom.quantity,
                line_total_cents=line_total,
                special_instructions=(custom.prep_instructions or None),
                is_ad_hoc_price=True,
                is_custom=True,
                custom_description=(custom.description or None),
                custom_created_by_user_id=user.user_id,
            ))

        db.add(OrderEvent(
            order_id=order.id,
            business_id=user.business_id,
            old_status=None,
            new_status=initial_status.value,
            changed_by_user_id=user.user_id,
            reason=(
                f"POS checkout — paid by SPLIT ({'+'.join(p.payment_method for p in body.payments)})"
                if body.payments is not None
                else f"POS checkout — paid by {body.payment_method}"
            ),
        ))

        # ── Payment allocations — every order with real money owed gets >= 1
        #    row (unified design): a legacy single-method sale gets exactly
        #    one, a split sale gets one per entry. The financial source of
        #    truth for a split sale from here on is these rows, never
        #    Order's own payment_method/cash_tendered_cents/payment_reference
        #    columns (left null for a split sale — see the Order(...) comment
        #    above). EXCEPTION: a legacy sale fully covered by a loyalty
        #    reward has total_cents == 0 — no money actually changed hands,
        #    so it gets ZERO allocation rows rather than a zero-amount one,
        #    which would violate ck_pos_payment_allocations_amount_positive
        #    (an allocation row's whole meaning is "real money was
        #    collected"). The split path can never hit this: each entry's
        #    amount_cents is already constrained > 0 by
        #    POSPaymentAllocationRequest, so >= 2 of them can never sum to 0.
        if body.payments is not None:
            for p in body.payments:
                alloc = POSPaymentAllocation(
                    order_id=order.id,
                    business_id=user.business_id,
                    till_session_id=till_session.id,
                    payment_method=p.payment_method,
                    amount_cents=p.amount_cents,
                    created_by_user_id=user.user_id,
                    created_at=now,
                )
                if p.payment_method == "CASH":
                    alloc.cash_tendered_cents = p.cash_tendered_cents
                    alloc.change_due_cents = p.cash_tendered_cents - p.amount_cents
                elif p.payment_method == "PAY_BY_LINK":
                    intent = next(i for i in pay_by_link_intents if i.id == p.payment_intent_id)
                    alloc.provider = intent.provider
                    alloc.payment_link_intent_id = intent.id
                    alloc.payment_reference = intent.provider_reference
                    alloc.paid_at = intent.paid_at
                else:  # CARD / OTHER
                    alloc.payment_reference = p.payment_reference
                db.add(alloc)
        elif total_cents > 0:
            db.add(POSPaymentAllocation(
                order_id=order.id,
                business_id=user.business_id,
                till_session_id=till_session.id,
                payment_method=body.payment_method,
                amount_cents=total_cents,
                cash_tendered_cents=(body.cash_tendered_cents if body.payment_method == "CASH" else None),
                change_due_cents=(change_due_cents if body.payment_method == "CASH" else None),
                payment_reference=body.payment_reference,
                created_by_user_id=user.user_id,
                created_at=now,
            ))

        if body.discount_cents > 0:
            db.add(AuditEvent(
                scope=AuditScope.BUSINESS.value,
                business_id=user.business_id,
                actor_user_id=user.user_id,
                action="order.pos.discount_applied",
                target_type="order",
                target_id=order.id,
                diff_json={
                    "discount_cents": body.discount_cents,
                    "discount_reason": body.discount_reason,
                    "actor_role": user.role,
                },
            ))

        if redemption is not None:
            # shortfall_cents > 0 means the reward's full value_cents could
            # not be absorbed by this sale (clamp-and-warn) — recorded here
            # so the audit trail explains why the applied discount is less
            # than the reward's configured value, even though the full
            # points cost was still deducted.
            db.add(AuditEvent(
                scope=AuditScope.BUSINESS.value,
                business_id=user.business_id,
                actor_user_id=user.user_id,
                action="order.pos.loyalty_redeemed",
                target_type="order",
                target_id=order.id,
                diff_json={
                    "reward_id": str(reward.id),
                    "reward_name": redemption.reward_name,
                    "reward_value_cents": reward.value_cents,
                    "discount_applied_cents": redemption.discount_cents,
                    "points_redeemed": redemption.points_cost,
                    "shortfall_cents": redemption.shortfall_cents,
                    "customer_id": str(customer.id) if customer else None,
                },
            ))

        # ── Theoretical stock consumption ───────────────────────────────
        # Staged inside this same transaction so a sale and its stock
        # deduction commit together or not at all — a sale that silently
        # failed to deduct would show up later as unexplained variance,
        # which is exactly what this subsystem exists to eliminate.
        #
        # Deliberately atomic rather than best-effort: resolution reads the
        # recipes and costs BEFORE staging any movement, so the only way it
        # can fail is a database problem that would have failed the order
        # insert too. A menu item with no recipe is NOT an error — it
        # resolves to nothing and is reported back, because blocking a sale
        # over missing reference data would be far worse than a known
        # reporting gap.
        #
        # Skipped entirely for tenants without the inventory module, so
        # every existing restaurant's checkout behaves exactly as before.
        consumption = None
        if business.inventory_enabled:
            consumption = await post_sale_consumption(
                db,
                business_id=user.business_id,
                order_id=order.id,
                resolved_items=resolved_items,
                created_by_user_id=user.user_id,
                occurred_at=now,
                location_id=sale_location_id,
            )
            if consumption.menu_items_without_recipe:
                db.add(AuditEvent(
                    scope=AuditScope.BUSINESS.value,
                    business_id=user.business_id,
                    actor_user_id=user.user_id,
                    action="inventory.sale.missing_recipe",
                    target_type="order",
                    target_id=order.id,
                    diff_json={
                        "menu_item_ids": [
                            str(i) for i in consumption.menu_items_without_recipe
                        ],
                        "note": "Sold with no active recipe — no stock was deducted "
                                "for these items, so variance will understate usage",
                    },
                ))

        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        replayed = await _replay_idempotent_checkout(
            db, user.business_id, body.idempotency_key, exc,
            attempted_total_cents=total_cents, attempted_item_count=len(resolved_items),
        )
        if replayed is not None:
            return OrderResponse.model_validate(replayed)
        raise

    await db.refresh(order)

    # ── Award loyalty points — POS orders are already PAID at creation, so
    #    this fires once, right here, instead of waiting for a later
    #    payment-confirmation event (award_loyalty_points_if_enabled is
    #    itself idempotent-safe against re-invocation since it only ever
    #    runs once per order creation call, never on the idempotent-replay
    #    branch above which returns before reaching this line). ───────────
    if customer_id:
        from backend.app.loyalty.engine import award_loyalty_points_if_enabled
        await award_loyalty_points_if_enabled(db, user.business_id, order)
        await db.refresh(order)

    # Record usage (fire and forget) — see routes_orders.py::create_order
    # for why every order-creation path must call this, not just the bot.
    # `increment_usage` only flushes, it never commits (by design, so a
    # caller mid-transaction isn't forced to commit early) — this was the
    # entire bug (BUG-0050): every previous caller committed BEFORE calling
    # it, so the increment was flushed into a session that then closed
    # without ever committing it, silently discarding it. Committing here,
    # inside this same try/except, means a usage-tracking failure still can
    # never fail the sale itself (the sale already committed above).
    try:
        from backend.app.bot.usage_tracker import increment_usage
        await increment_usage(
            db, user.business_id, business.timezone or "Africa/Johannesburg",
            orders_created=1, revenue_cents=order.total_cents,
        )
        await db.commit()
    except Exception:
        import logging
        logging.getLogger("nextgen").warning("Failed to record usage for POS order %s", order.id)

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


# ── Till-native refund / void (POS payment methods only — a business with
#    no online payment provider configured still needs to be able to
#    reverse a cash/card till sale; routes_orders.py's /refund endpoint is
#    provider-dependent and is not appropriate for a physical till sale) ──

async def _load_pos_order_for_reversal(db: AsyncSession, business_id: uuid.UUID, order_id: uuid.UUID) -> Order:
    # Locked FOR UPDATE for the rest of the caller's transaction so two
    # concurrent refund/void calls on the same order can't both read it as
    # still PAID and both reverse it — the second call blocks until the
    # first commits, then sees the already-reversed payment_status and is
    # correctly rejected by the check below instead of double-reversing.
    result = await db.execute(
        select(Order)
        .where(Order.id == order_id, Order.business_id == business_id)
        .with_for_update()
    )
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", str(order_id))
    if order.source != OrderSource.POS.value:
        raise AppError(
            "NOT_A_POS_ORDER",
            "This endpoint only reverses POS-sourced orders — use the standard refund endpoint for other sources",
            422,
        )
    if order.payment_status != "PAID":
        raise AppError(
            "ORDER_NOT_PAID",
            f"Cannot reverse an order with payment_status={order.payment_status!r} — only PAID orders can be refunded or voided",
            422,
        )
    return order


async def _require_open_till_for_cash_reversal(
    db: AsyncSession, business_id: uuid.UUID, order: Order, pos_ctx: PosLocationContext | None = None,
) -> None:
    """
    A CASH refund/void hands physical cash back out of a drawer — if no
    till is open, that cash-out has nowhere to be reconciled against at the
    next cash-up (`close_till`'s expected-cash calculation only nets
    refunds against whichever session happens to be OPEN when it closes).
    Non-cash reversals (card/other) never touch a physical drawer, so they
    are unaffected. A SPLIT order (migration 0055) counts as a cash
    reversal too if ANY of its allocations was CASH — a Cash+Card split
    still hands physical cash back out of the same drawer for its cash
    portion.
    """
    has_cash = order.payment_method == POSPaymentMethod.CASH.value
    if not has_cash and order.payment_method == "SPLIT":
        alloc_result = await db.execute(
            select(POSPaymentAllocation.id)
            .where(
                POSPaymentAllocation.order_id == order.id,
                POSPaymentAllocation.payment_method == "CASH",
            )
            .limit(1)
        )
        has_cash = alloc_result.scalar_one_or_none() is not None
    if not has_cash:
        return
    # Locked FOR UPDATE — same row/lock close_till() takes on this session.
    # Without this, a cash refund committing just after close_till has
    # already computed its expected-cash totals (but before this refund
    # existed) would land in no till session at all: this SELECT would
    # still see status="OPEN" (read before close_till's commit) and pass,
    # then the refund's own commit races close_till's — whichever commits
    # last silently wins, and the loser's cash movement is reconciled
    # against nothing (F4 fix, Wave 0A verifier).
    # 0058c: the cash leaves the drawer of the till doing the refund (its
    # header location/register), else the order's own location; a tenant
    # without locations keeps the single legacy drawer.
    till_query = (
        select(TillSession)
        .where(
            TillSession.business_id == business_id,
            TillSession.status == "OPEN",
        )
        .with_for_update()
    )
    if not isinstance(pos_ctx, PosLocationContext):
        pos_ctx = None
    claimed = pos_ctx.raw_location_id if pos_ctx is not None else None
    order_location_id = getattr(order, "location_id", None)
    if claimed is None and order_location_id is None:
        # Pre-0058c path. Several OPEN registers (multi-location tenant, an
        # unlocated order, no claimed location) is ambiguous: the caller must
        # name the register instead of the refund hitting a random drawer or
        # a MultipleResultsFound 500.
        try:
            drawer = (await db.execute(till_query)).scalar_one_or_none()
        except MultipleResultsFound:
            raise AppError(
                "REGISTER_REQUIRED",
                "More than one register is open - send the register's X-Location-Id / X-Register-Name "
                "so the cash refund comes out of the right drawer.",
                409,
            )
        if drawer is not None:
            order.refund_till_session_id = drawer.id
    else:
        drawer_location_id = (
            (await validate_location(db, business_id, claimed)).id if claimed else order_location_id
        )
        till_query = till_query.where(TillSession.location_id == drawer_location_id)
        if pos_ctx is not None and pos_ctx.register_name:
            till_query = till_query.where(TillSession.register_name == pos_ctx.register_name)
        drawer = (await db.execute(
            till_query.order_by(TillSession.opened_at.desc()).limit(1))).scalars().first()
        if drawer is not None:
            order.refund_till_session_id = drawer.id
    if drawer is None:
        raise AppError(
            "TILL_NOT_OPEN",
            "A cash refund or void requires an open till session so the "
            "cash paid out is reconciled at the next cash-up — open the till first.",
            409,
        )


@router.post(
    "/orders/{order_id}/refund", response_model=OrderResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def refund_pos_order(
    order_id: uuid.UUID,
    body: POSRefundRequest,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    Refund a paid POS sale (full or partial). No external payment provider
    is involved — cash is handed back physically, a card refund is
    processed on the same terminal the sale used — this endpoint only
    records that it happened, same philosophy as Phase 7's manually
    confirmed card payments. OWNER/MANAGER only, same as a POS discount
    above the staff limit.
    """
    order = await _load_pos_order_for_reversal(db, user.business_id, order_id)
    await _require_open_till_for_cash_reversal(db, user.business_id, order, pos_ctx)

    amount_cents = body.amount_cents or order.total_cents
    if amount_cents > order.total_cents:
        raise AppError("REFUND_EXCEEDS_TOTAL", "Refund amount cannot exceed the order total", 422)

    is_full_refund = amount_cents == order.total_cents

    # Split payments (migration 0055) — how much of THIS refund is physical
    # cash, for till reconciliation. A full refund/void is always
    # deterministic (the order's own cash allocation(s)); a partial refund
    # of a split order mixing cash and non-cash methods is genuinely
    # ambiguous (which method's money is being handed back is a real-world
    # fact only the manager at the till knows) so it's required explicitly
    # in exactly that one case — never guessed.
    if is_full_refund:
        cash_refund_cents = await _compute_cash_portion(db, order, amount_cents)
    elif order.payment_method == "SPLIT":
        alloc_result = await db.execute(
            select(POSPaymentAllocation.payment_method, POSPaymentAllocation.amount_cents)
            .where(POSPaymentAllocation.order_id == order.id)
        )
        allocations = alloc_result.all()
        cash_allocated = sum(a for m, a in allocations if m == "CASH")
        non_cash_allocated = sum(a for m, a in allocations if m != "CASH")
        if cash_allocated > 0 and non_cash_allocated > 0:
            if body.cash_refund_cents is None:
                raise AppError(
                    "CASH_REFUND_PORTION_REQUIRED",
                    "This order was paid by a mix of cash and non-cash methods — "
                    "specify cash_refund_cents for a partial refund so till "
                    "cash-up stays accurate",
                    422,
                )
            if body.cash_refund_cents > amount_cents or body.cash_refund_cents > cash_allocated:
                raise AppError(
                    "CASH_REFUND_PORTION_INVALID",
                    "cash_refund_cents cannot exceed the refund amount or the order's cash allocation",
                    422,
                )
            cash_refund_cents = body.cash_refund_cents
        else:
            # All-cash or all-non-cash split — unambiguous even though partial.
            cash_refund_cents = min(cash_allocated, amount_cents)
    else:
        cash_refund_cents = await _compute_cash_portion(db, order, amount_cents)

    order.payment_status = "REFUNDED" if is_full_refund else "PARTIALLY_REFUNDED"
    order.refund_amount_cents = amount_cents
    order.refund_cash_cents = cash_refund_cents
    order.refund_reference = body.reason
    order.refunded_at = datetime.now(timezone.utc)

    pay_by_link_flagged = await _flag_pay_by_link_provider_refund_pending(
        db, order, amount_cents, cash_refund_cents,
    )

    # Money going back does not mean food came back. A refunded pizza that
    # was made and handed over is gone, and restoring its ingredients would
    # invent stock that does not physically exist — so this only happens
    # when the manager explicitly says the food returned usable.
    reversed_lines = 0
    if body.restore_stock:
        business_result = await db.execute(
            select(Business).where(Business.id == user.business_id)
        )
        business = business_result.scalar_one_or_none()
        if business and business.inventory_enabled:
            reversed_lines = await reverse_sale_consumption(
                db,
                business_id=user.business_id,
                order_id=order.id,
                created_by_user_id=user.user_id,
                notes=f"Refund with stock returned: {body.reason}",
            )

    # Points, unlike stock, default to coming back — see POSRefundRequest.
    # restore_loyalty_points' own docstring for why the default is flipped
    # relative to restore_stock above. Only a FULL refund is eligible; a
    # partial refund never touches points, and order.loyalty_reward_id is
    # never rewritten so this stays discoverable on any future refund
    # attempt regardless of what happened here.
    loyalty_points_restored = 0
    if is_full_refund and body.restore_loyalty_points and order.loyalty_reward_id is not None:
        from backend.app.loyalty.engine import reverse_redemption
        loyalty_points_restored = await reverse_redemption(
            db, user.business_id, order.id, notes=f"Refund: {body.reason}",
        )

    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value,
        business_id=user.business_id,
        actor_user_id=user.user_id,
        action="order.pos.refunded",
        target_type="order",
        target_id=order.id,
        diff_json={
            "amount_cents": amount_cents,
            "cash_refund_cents": cash_refund_cents,
            "reason": body.reason,
            "restore_stock": body.restore_stock,
            "stock_lines_reversed": reversed_lines,
            "restore_loyalty_points": body.restore_loyalty_points,
            "loyalty_points_restored": loyalty_points_restored,
            "pay_by_link_allocations_pending_provider_refund": pay_by_link_flagged,
        },
    ))

    await db.commit()
    await db.refresh(order)
    return OrderResponse.model_validate(order)


@router.post(
    "/orders/{order_id}/void", response_model=OrderResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def void_pos_order(
    order_id: uuid.UUID,
    body: POSVoidRequest,
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    Void a mis-rung POS sale — a full reversal distinct from a refund in
    intent (nothing should have happened at all) though identical in effect
    on till accounting. Cancels fulfilment and marks payment VOIDED rather
    than REFUNDED so reporting can tell the two apart. OWNER/MANAGER only.
    """
    order = await _load_pos_order_for_reversal(db, user.business_id, order_id)
    await _require_open_till_for_cash_reversal(db, user.business_id, order, pos_ctx)

    # Always a full reversal, so the cash portion is unambiguous — unlike a
    # partial refund, there's no "which method's money is this" question
    # (see refund_pos_order's own comment).
    cash_refund_cents = await _compute_cash_portion(db, order, order.total_cents)

    order.payment_status = "VOIDED"
    order.refund_amount_cents = order.total_cents
    order.refund_cash_cents = cash_refund_cents
    order.refund_reference = body.reason
    order.refunded_at = datetime.now(timezone.utc)
    order.status = OrderStatus.CANCELLED.value
    order.cancelled_reason = body.reason
    order.cancelled_by_user_id = user.user_id

    pay_by_link_flagged = await _flag_pay_by_link_provider_refund_pending(
        db, order, order.total_cents, cash_refund_cents,
    )

    # A void means the sale should never have happened, so the ingredients
    # go back. Reversal mirrors the ORIGINAL ledger rows rather than
    # re-resolving the recipe — if the recipe changed between the sale and
    # the void, re-resolving would put back a different quantity and invent
    # stock. It is also idempotent: a second void writes nothing.
    reversed_lines = 0
    business_result = await db.execute(
        select(Business).where(Business.id == user.business_id)
    )
    business = business_result.scalar_one_or_none()
    if business and business.inventory_enabled:
        reversed_lines = await reverse_sale_consumption(
            db,
            business_id=user.business_id,
            order_id=order.id,
            created_by_user_id=user.user_id,
            notes=f"Void: {body.reason}",
        )

    # A void always returns points — unlike a refund, there is no flag: a
    # sale that should never have happened never earned its points-spent
    # status either. order.loyalty_reward_id (never rewritten by refund/
    # void) stays the single source of truth for whether there is anything
    # to reverse; reverse_redemption itself is idempotent, so a double-
    # tapped void cannot credit points twice (see its own docstring — the
    # order-row FOR UPDATE lock above is the primary guard, this is belt-
    # and-braces).
    loyalty_points_restored = 0
    if order.loyalty_reward_id is not None:
        from backend.app.loyalty.engine import reverse_redemption
        loyalty_points_restored = await reverse_redemption(
            db, user.business_id, order.id, notes=f"Void: {body.reason}",
        )

    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value,
        business_id=user.business_id,
        actor_user_id=user.user_id,
        action="order.pos.voided",
        target_type="order",
        target_id=order.id,
        diff_json={
            "cash_refund_cents": cash_refund_cents,
            "reason": body.reason,
            "stock_lines_reversed": reversed_lines,
            "loyalty_points_restored": loyalty_points_restored,
            "pay_by_link_allocations_pending_provider_refund": pay_by_link_flagged,
        },
    ))

    await db.commit()
    await db.refresh(order)
    return OrderResponse.model_validate(order)


# ── Digital receipt ──────────────────────────────────────────────────────────

@router.post(
    "/orders/{order_id}/receipt", response_model=POSReceiptResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def request_pos_receipt(
    order_id: uuid.UUID,
    body: POSReceiptRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """
    Request a receipt for a POS sale — print (audit only, till printing
    itself is unchanged/client-side) and/or WhatsApp (template-based, see
    backend/app/receipts/whatsapp_receipt.py::send_digital_receipt).

    STAFF may request a receipt for the first time; only OWNER/MANAGER may
    set force_resend=True to re-trigger a WhatsApp send that already shows
    SENT/DELIVERED (checked here at the route layer — send_digital_receipt
    itself does not know or enforce roles).
    """
    order = await require_owned(db, Order, order_id, user.business_id, label="Order")

    biz_result = await db.execute(select(Business).where(Business.id == user.business_id))
    business = biz_result.scalar_one_or_none()
    if not business:
        raise NotFoundError("Business")

    if body.force_resend and user.role not in ("OWNER", "MANAGER"):
        raise AppError(
            "FORBIDDEN",
            "Only an owner or manager can force a receipt resend",
            403,
        )

    explicit_phone = None
    if body.phone_number:
        explicit_phone = normalize_sa_mobile(body.phone_number)
        if explicit_phone is None:
            raise AppError(
                "INVALID_PHONE_NUMBER",
                "Enter a valid South African mobile number",
                422,
            )

    customer = None
    phone_number_e164 = explicit_phone
    if "WHATSAPP" in body.channels:
        customer, phone_number_e164 = await resolve_receipt_customer_and_phone(
            db, order, user.business_id, explicit_phone,
        )

    try:
        receipt = await send_digital_receipt(
            db, order, business,
            channels=set(body.channels),
            phone_number_e164=phone_number_e164,
            customer=customer,
            requested_by_user_id=user.user_id,
            force_resend=body.force_resend,
        )
    except ReceiptDestinationUnavailable:
        # BUG-0073: see routes_orders.py::resend_order_receipt — the
        # already-SENT/DELIVERED row is untouched, so report the caller
        # error rather than a delivery failure that never happened.
        raise AppError(
            "RECEIPT_NO_DESTINATION",
            "No phone number available to resend this receipt to — enter one to resend.",
            422,
        )

    receipt_url = f"{settings.BACKEND_PUBLIC_URL}{settings.API_V1_PREFIX}/r/{receipt.token}"
    return POSReceiptResponse(
        id=receipt.id,
        order_id=receipt.order_id,
        receipt_url=receipt_url,
        print_requested=receipt.print_requested,
        whatsapp_requested=receipt.whatsapp_requested,
        whatsapp_status=receipt.whatsapp_status,
        whatsapp_failure_reason=receipt.whatsapp_failure_reason,
    )


# ── Till (cash-up) ───────────────────────────────────────────────────────────
#
# 0058c: a "till session" is now one REGISTER session. A tenant without
# locations keeps exactly one OPEN session per business (legacy index); a
# multi-location tenant has one OPEN session per (location, register_name).
# Opening and closing need no manager approval (owner brief 2026-12-16);
# every close is audited with who/when/expected/counted/over-short.

async def _location_names(db: AsyncSession, business_id: uuid.UUID, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = await db.execute(
        select(BusinessLocation.id, BusinessLocation.name).where(
            BusinessLocation.business_id == business_id, BusinessLocation.id.in_(ids)))
    return {r[0]: r[1] for r in rows.all()}


async def _session_response(db: AsyncSession, session: TillSession) -> TillSessionResponse:
    resp = TillSessionResponse.model_validate(session)
    if session.opened_by_user_id:
        resp.opened_by_name = (await _staff_names(db, session.business_id, [session.opened_by_user_id])).get(
            session.opened_by_user_id)
    if session.location_id:
        resp.location_name = (await _location_names(db, session.business_id, [session.location_id])).get(
            session.location_id)
    return resp


async def _load_session_for_mutation(
    db: AsyncSession, user: AuthUser, session_id: uuid.UUID, pos_ctx: PosLocationContext,
) -> TillSession:
    result = await db.execute(
        select(TillSession)
        .where(TillSession.id == session_id, TillSession.business_id == user.business_id)
        .with_for_update()
    )
    session = result.scalar_one_or_none()
    if not session:
        raise NotFoundError("TillSession", str(session_id))
    # STAFF may only act on a register at the location of THEIR OWN open
    # register (server-side, not the header). A CLOSED register cannot be
    # mutated by any handler (each rejects it), so the check is skipped there
    # to keep "already closed" answers and idempotent replays working.
    if session.status == "OPEN":
        await assert_can_mutate_order_location(db, user, session.location_id, pos_ctx)
    return session


@router.get(
    "/till/current", response_model=TillSessionResponse | None,
    dependencies=[Depends(require_pos_enabled)],
)
async def get_current_till(
    location_id: uuid.UUID | None = Query(None),
    register_name: str | None = Query(None, max_length=64),
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    The OPEN register session for this till, or null — lets the cash-up UI
    know whether to show "Open Till" or "Close Till". A multi-location
    tenant is scoped to the location (query param, else X-Location-Id) and
    register (query param, else X-Register-Name, else "Main").
    """
    if not isinstance(pos_ctx, PosLocationContext):  # direct (non-HTTP) callers
        pos_ctx = PosLocationContext(None, None)
    location_id = location_id if isinstance(location_id, uuid.UUID) else None
    register_name = register_name if isinstance(register_name, str) else None
    loc_raw = location_id or pos_ctx.raw_location_id
    if not loc_raw:
        # Pre-0058c path, unchanged.
        result = await db.execute(
            select(TillSession).where(
                TillSession.business_id == user.business_id,
                TillSession.status == "OPEN",
            )
        )
        session = result.scalar_one_or_none()
        return TillSessionResponse.model_validate(session) if session else None
    query = select(TillSession).where(
        TillSession.business_id == user.business_id,
        TillSession.status == "OPEN",
    )
    if await business_has_locations(db, user.business_id):
        loc = await validate_location(db, user.business_id, loc_raw, require_active=False)
        query = query.where(
            TillSession.location_id == loc.id,
            TillSession.register_name == (register_name or pos_ctx.register_name or "Main"),
        )
    elif await business_has_locations(db, user.business_id):
        query = query.where(TillSession.location_id.is_(None))
    session = (await db.execute(query.order_by(TillSession.opened_at.desc()).limit(1))).scalars().first()
    return await _session_response(db, session) if session else None


@router.get(
    "/till/open-registers", response_model=list[OpenRegisterEntry],
    dependencies=[Depends(require_pos_enabled)],
)
async def list_open_registers(
    location_id: uuid.UUID = Query(..., description="Location whose OPEN registers to list"),
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """
    OPEN registers at one location of the caller's business (business from
    the JWT only; the location is validated against it). Lets staff join a
    register from a list instead of typing its name.
    """
    loc = await validate_location(db, user.business_id, location_id, require_active=False)
    rows = (await db.execute(select(TillSession).where(
        TillSession.business_id == user.business_id,
        TillSession.status == "OPEN",
        TillSession.location_id == loc.id,
    ).order_by(TillSession.register_name, TillSession.opened_at))).scalars().all()
    names = await _staff_names(db, user.business_id, {s.opened_by_user_id for s in rows})
    return [
        OpenRegisterEntry(
            id=s.id, register_name=s.register_name or "Main", location_id=s.location_id,
            location_name=loc.name, opened_by_user_id=s.opened_by_user_id,
            opened_by_name=names.get(s.opened_by_user_id) if s.opened_by_user_id else None,
            opened_at=s.opened_at,
        )
        for s in rows
    ]


@router.post(
    "/till/open", response_model=TillSessionResponse, status_code=201,
    dependencies=[Depends(require_pos_enabled)],
)
async def open_till(
    body: TillOpenRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    if not isinstance(pos_ctx, PosLocationContext):  # direct (non-HTTP) callers
        pos_ctx = PosLocationContext(None, None)
    location_id = await resolve_sale_location(db, user.business_id, body.location_id, pos_ctx, user, for_open=True)
    if location_id is None:
        # Pre-0058c path, unchanged (one till per business).
        existing = await db.execute(
            select(TillSession).where(
                TillSession.business_id == user.business_id,
                TillSession.status == "OPEN",
            )
        )
        if existing.scalar_one_or_none():
            raise AppError("TILL_ALREADY_OPEN", "A till session is already open for this business", 409)

        session = TillSession(
            business_id=user.business_id,
            opened_by_user_id=user.user_id,
            opening_float_cents=body.opening_float_cents,
            status="OPEN",
        )
        db.add(session)
        # The SELECT above is a friendly pre-check for the common (non-racing)
        # case — the actual guarantee is `uq_till_sessions_one_open_per_business`
        # (migration 0032). Two simultaneous opens can both pass that pre-check;
        # the loser's commit then raises IntegrityError here instead of a 500.
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if _is_unique_violation(exc, "uq_till_sessions_one_open_per_business"):
                raise AppError("TILL_ALREADY_OPEN", "A till is already open.", 409)
            raise
        await db.refresh(session)
        return TillSessionResponse.model_validate(session)
    register_name = ((body.register_name or pos_ctx.register_name or "Main").strip() or "Main")[:64]
    if location_id is not None and user.role not in ("OWNER", "MANAGER"):
        # Staff open a register only at the location their till is bound to.
        header = pos_ctx.raw_location_id
        if header and str(location_id) != str(header):
            raise AppError("LOCATION_MISMATCH", "This till is bound to another location", 403)

    existing_q = select(TillSession).where(
        TillSession.business_id == user.business_id,
        TillSession.status == "OPEN",
    )
    if location_id is None:
        existing_q = existing_q.where(TillSession.location_id.is_(None))
    else:
        existing_q = existing_q.where(
            TillSession.location_id == location_id, TillSession.register_name == register_name)
    if (await db.execute(existing_q.limit(1))).scalars().first():
        raise AppError("TILL_ALREADY_OPEN", "A till session is already open for this register", 409)

    session = TillSession(
        business_id=user.business_id,
        opened_by_user_id=user.user_id,
        opening_float_cents=body.opening_float_cents,
        status="OPEN",
        location_id=location_id,
        register_name=register_name,
    )
    db.add(session)
    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
        action="pos.till.opened", target_type="till_session", target_id=session.id,
        diff_json={"opening_float_cents": body.opening_float_cents,
                   "location_id": str(location_id) if location_id else None,
                   "register_name": register_name},
    ))
    # The SELECT above is a friendly pre-check; the guarantee is the partial
    # unique indexes (0058c). A racing loser gets 409, not a 500.
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if (_is_unique_violation(exc, "uq_till_sessions_one_open_per_business")
                or _is_unique_violation(exc, "uq_till_sessions_one_open_per_register")):
            raise AppError("TILL_ALREADY_OPEN", "A till is already open.", 409)
        raise
    await db.refresh(session)
    return await _session_response(db, session)


async def _compute_session_totals(db: AsyncSession, session: TillSession) -> dict:
    """Everything a close needs, scoped to THIS register session."""
    # Cash/card/other collected, from allocations stamped with this session
    # (every order since 0055 has >= 1), plus legacy orders with none.
    alloc_rows = (await db.execute(
        select(POSPaymentAllocation.payment_method, func.coalesce(func.sum(POSPaymentAllocation.amount_cents), 0))
        .where(POSPaymentAllocation.till_session_id == session.id)
        .group_by(POSPaymentAllocation.payment_method)
    )).all()
    by_method: dict[str, int] = {m: int(t or 0) for m, t in alloc_rows}
    legacy_rows = (await db.execute(
        select(Order.payment_method, Order.total_cents)
        .outerjoin(POSPaymentAllocation, POSPaymentAllocation.order_id == Order.id)
        .where(
            Order.till_session_id == session.id,
            Order.payment_status.in_(["PAID", "REFUNDED", "PARTIALLY_REFUNDED", "VOIDED"]),
            POSPaymentAllocation.id.is_(None),
        )
    )).all()
    for method, total in legacy_rows:
        by_method[method or "OTHER"] = by_method.get(method or "OTHER", 0) + int(total or 0)
    cash_sales = by_method.get("CASH", 0)
    card_sales = by_method.get("CARD", 0)
    other_sales = sum(v for k, v in by_method.items() if k not in ("CASH", "CARD"))

    # Cash refunds paid out of THIS drawer (0058c stamps refund_till_session_id).
    stamped = (await db.execute(
        select(func.coalesce(func.sum(Order.refund_cash_cents), 0)).where(
            Order.business_id == session.business_id,
            Order.refund_till_session_id == session.id,
            Order.refund_cash_cents.is_not(None),
        )
    )).scalar_one()
    cash_refunds = int(stamped or 0)
    # Cash refunds recorded as EXTERNAL against this register (0058g). Only CASH ones; never card/EFT.
    cash_refunds += await external_cash_refunds_cents(db, session.business_id, session.id)
    if session.location_id is None:
        # Legacy (pre-0058c, unstamped) refunds: the old rule, valid because
        # a tenant without locations has only one drawer.
        legacy = (await db.execute(
            select(func.coalesce(func.sum(Order.refund_cash_cents), 0)).where(
                Order.business_id == session.business_id,
                Order.payment_status.in_(["REFUNDED", "PARTIALLY_REFUNDED", "VOIDED"]),
                Order.refund_cash_cents.is_not(None),
                Order.refund_till_session_id.is_(None),
                Order.refunded_at >= session.opened_at,
            )
        )).scalar_one()
        cash_refunds += int(legacy or 0)

    move_rows = (await db.execute(
        select(TillCashMovement.kind, func.coalesce(func.sum(TillCashMovement.amount_cents), 0),
               func.count(TillCashMovement.id))
        .where(TillCashMovement.till_session_id == session.id)
        .group_by(TillCashMovement.kind)
    )).all()
    moves = {k: (int(a or 0), int(c or 0)) for k, a, c in move_rows}
    cash_in = moves.get("CASH_IN", (0, 0))[0]
    cash_out = moves.get("CASH_OUT", (0, 0))[0]
    drawer_opens = moves.get("DRAWER_OPEN", (0, 0))[1]

    order_count = (await db.execute(
        select(func.count(Order.id)).where(Order.till_session_id == session.id))).scalar_one()
    custom_lines = (await db.execute(
        select(func.count(OrderItem.id)).join(Order, Order.id == OrderItem.order_id).where(
            Order.till_session_id == session.id, OrderItem.is_custom.is_(True))
    )).scalar_one()
    return {
        "cash_sales_cents": cash_sales,
        "card_sales_cents": card_sales,
        "other_sales_cents": other_sales,
        "cash_refunds_cents": cash_refunds,
        "cash_in_cents": cash_in,
        "cash_out_cents": cash_out,
        "drawer_opens": drawer_opens,
        "order_count": int(order_count or 0),
        "custom_line_count": int(custom_lines or 0),
    }


async def _legacy_close_role_gate(
    session_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
) -> None:
    """A register without a location (every tenant without locations) keeps
    the pre-0058c rule: closing needs OWNER/MANAGER sign-off. Location
    registers may be closed by any staff member (owner brief 2026-12-16)."""
    if user.role in ("OWNER", "MANAGER"):
        return
    loc = (await db.execute(select(TillSession.location_id).where(
        TillSession.id == session_id, TillSession.business_id == user.business_id))).first()
    if loc is not None and loc[0] is None:
        raise HTTPException(status_code=403, detail={
            "code": "INSUFFICIENT_ROLE",
            "message": f"Required role: OWNER, MANAGER. Your role: {user.role}",
        })


@router.post(
    "/till/{session_id}/close", response_model=TillSessionResponse,
    dependencies=[Depends(require_pos_enabled), Depends(_legacy_close_role_gate)],
)
async def close_till(
    session_id: uuid.UUID,
    body: TillCloseRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """
    Close a register: counted cash vs expected (float + cash sales + cash in
    - cash out - cash refunds). Any staff member may close (0058c, owner
    brief: no manager approval); approved_by_user_id stays NULL unless an
    owner/manager closed it. One-way: a CLOSED session is never re-mutated.
    Locked FOR UPDATE so a concurrent checkout (which locks the same row in
    `_get_open_till`) cannot attach a sale after the totals are taken.
    """
    if not isinstance(pos_ctx, PosLocationContext):  # direct (non-HTTP) callers
        pos_ctx = PosLocationContext(None, None)
    session = await _load_session_for_mutation(db, user, session_id, pos_ctx)
    if session.status != "OPEN":
        raise AppError("TILL_ALREADY_CLOSED", "This till session has already been closed", 422)
    if session.location_id is None:
        return await _close_legacy_till(db, user, session, body)

    totals = await _compute_session_totals(db, session)
    expected = compute_expected_cash_cents(
        session.opening_float_cents, totals["cash_sales_cents"], totals["cash_refunds_cents"],
        cash_in_cents=totals["cash_in_cents"], cash_out_cents=totals["cash_out_cents"],
    )
    variance = compute_variance_cents(expected, body.counted_cash_cents)
    summary = {**totals, "opening_float_cents": session.opening_float_cents,
               "expected_cash_cents": expected, "counted_cash_cents": body.counted_cash_cents,
               "variance_cents": variance}

    session.status = "CLOSED"
    session.closed_by_user_id = user.user_id
    session.approved_by_user_id = user.user_id if user.role in ("OWNER", "MANAGER") else None
    session.closed_at = datetime.now(timezone.utc)
    session.expected_cash_cents = expected
    session.counted_cash_cents = body.counted_cash_cents
    session.variance_cents = variance
    session.notes = body.notes
    session.closing_summary = summary
    # Everyone who joined this register is off it now.
    await db.execute(sa_update(TillSessionOperator).where(
        TillSessionOperator.till_session_id == session.id,
        TillSessionOperator.business_id == user.business_id,
        TillSessionOperator.left_at.is_(None),
    ).values(left_at=session.closed_at))

    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value,
        business_id=user.business_id,
        actor_user_id=user.user_id,
        action="pos.till.closed",
        target_type="till_session",
        target_id=session.id,
        diff_json={**summary, "location_id": str(session.location_id) if session.location_id else None,
                   "register_name": session.register_name, "closed_by_role": user.role},
    ))

    await db.commit()
    await db.refresh(session)
    response = await _session_response(db, session)
    response.cash_sales_cents = totals["cash_sales_cents"]
    response.cash_refunds_cents = totals["cash_refunds_cents"]
    return response


async def _close_legacy_till(db: AsyncSession, user: AuthUser, session: TillSession, body: TillCloseRequest):
    """Pre-0058c close arithmetic, verbatim, for sessions without a location."""
    # Split payments (migration 0055): every order created after this
    # migration gets >= 1 pos_payment_allocations row, including an
    # ordinary single-CASH sale — so cash collected is summed from
    # allocations (exact, works for a Cash+Card split too), scoped to this
    # till session via the allocation's OWN till_session_id (set at
    # checkout, same column Order.till_session_id uses). An allocation
    # row, once it exists, is never deleted by a later refund/void — the
    # cash physically went into this drawer at sale time regardless of
    # what happened to it later, exactly like the legacy query below.
    alloc_cash_result = await db.execute(
        select(func.coalesce(func.sum(POSPaymentAllocation.amount_cents), 0)).where(
            POSPaymentAllocation.till_session_id == session.id,
            POSPaymentAllocation.payment_method == "CASH",
        )
    )
    allocation_cash_cents = alloc_cash_result.scalar_one_or_none() or 0

    # Legacy fallback: orders in this session with ZERO allocation rows at
    # all. Every order created after migration 0055 gets >= 1 allocation
    # row, so an order with none is, by construction, from before this
    # feature shipped — same Order.total_cents/payment_method query as
    # before this migration, unchanged.
    legacy_cash_result = await db.execute(
        select(Order.total_cents)
        .outerjoin(POSPaymentAllocation, POSPaymentAllocation.order_id == Order.id)
        .where(
            Order.till_session_id == session.id,
            Order.payment_method == "CASH",
            Order.payment_status.in_(["PAID", "REFUNDED", "PARTIALLY_REFUNDED", "VOIDED"]),
            POSPaymentAllocation.id.is_(None),
        )
    )
    legacy_cash_cents = sum(legacy_cash_result.scalars().all())

    cash_sales_cents = allocation_cash_cents + legacy_cash_cents

    # NOT filtered by till_session_id: Order.till_session_id records which
    # session rang the ORIGINAL sale up, but the cash physically leaves
    # THIS drawer at refund time, which may be a later session than the
    # one that took the original sale (e.g. a next-day refund). Only one
    # till session can ever be OPEN at once, so "refunded after this
    # session opened" unambiguously means "refunded during this session"
    # for the currently-open session being closed.
    #
    # Uses Order.refund_cash_cents (migration 0055) instead of the old
    # payment_method=="CASH" filter — populated for BOTH a legacy
    # single-CASH order (today's exact behaviour) and a split order's cash
    # allocation(s) by refund_pos_order/void_pos_order; a non-cash
    # refund/void leaves it NULL/0 and contributes nothing here.
    cash_refund_result = await db.execute(
        select(Order.refund_cash_cents).where(
            Order.business_id == user.business_id,
            Order.payment_status.in_(["REFUNDED", "PARTIALLY_REFUNDED", "VOIDED"]),
            Order.refund_cash_cents.is_not(None),
            Order.refunded_at >= session.opened_at,
            # A refund stamped to another register's drawer is not this one's.
            or_(Order.refund_till_session_id.is_(None), Order.refund_till_session_id == session.id),
        )
    )
    cash_refunds_cents = sum(cash_refund_result.scalars().all())
    cash_refunds_cents += await external_cash_refunds_cents(db, user.business_id, session.id)

    expected = compute_expected_cash_cents(
        session.opening_float_cents, cash_sales_cents, cash_refunds_cents,
    )
    variance = compute_variance_cents(expected, body.counted_cash_cents)

    session.status = "CLOSED"
    session.closed_by_user_id = user.user_id
    session.approved_by_user_id = user.user_id
    session.closed_at = datetime.now(timezone.utc)
    session.expected_cash_cents = expected
    session.counted_cash_cents = body.counted_cash_cents
    session.variance_cents = variance

    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value,
        business_id=user.business_id,
        actor_user_id=user.user_id,
        action="pos.till.closed",
        target_type="till_session",
        target_id=session.id,
        diff_json={
            "expected_cash_cents": expected,
            "counted_cash_cents": body.counted_cash_cents,
            "variance_cents": variance,
            "cash_sales_cents": cash_sales_cents,
            "cash_refunds_cents": cash_refunds_cents,
        },
    ))

    await db.commit()
    await db.refresh(session)
    response = TillSessionResponse.model_validate(session)
    response.cash_sales_cents = cash_sales_cents
    response.cash_refunds_cents = cash_refunds_cents
    return response


async def _add_cash_movement(
    db: AsyncSession, user: AuthUser, session: TillSession, *, kind: str, amount_cents: int,
    reason: str | None, idempotency_key: str | None,
) -> TillCashMovement:
    if idempotency_key:
        existing = (await db.execute(select(TillCashMovement).where(
            TillCashMovement.business_id == user.business_id,
            TillCashMovement.idempotency_key == idempotency_key,
        ))).scalar_one_or_none()
        if existing:
            if (existing.till_session_id != session.id or existing.kind != kind
                    or existing.amount_cents != amount_cents or (existing.reason or "") != (reason or "")):
                raise AppError("IDEMPOTENCY_KEY_REUSED", "This key was already used for another entry", 409)
            return existing
    if session.status != "OPEN":
        raise AppError("TILL_NOT_OPEN", "This register is closed", 409)
    if session.location_id is None:
        # Cash in/out and drawer audit ship with location registers (0058c);
        # a tenant without locations keeps today's till unchanged.
        raise AppError("REGISTER_NOT_LOCATED", "Cash movements need a location register", 409)
    if kind == "CASH_OUT" and user.role not in ("OWNER", "MANAGER"):
        limit = (await db.execute(select(Business.staff_cash_out_limit_cents).where(
            Business.id == user.business_id))).scalar_one_or_none()
        if isinstance(limit, int) and amount_cents > limit:
            raise AppError(
                "CASH_OUT_LIMIT_EXCEEDED",
                "This cash-out is over the limit set for staff. Ask a manager.", 422,
                details={"limit_cents": limit, "amount_cents": amount_cents})
    movement = TillCashMovement(
        business_id=user.business_id, till_session_id=session.id, location_id=session.location_id,
        kind=kind, amount_cents=amount_cents, reason=reason, created_by_user_id=user.user_id,
        idempotency_key=idempotency_key,
    )
    db.add(movement)
    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
        action=f"pos.till.{kind.lower()}", target_type="till_session", target_id=session.id,
        diff_json={"amount_cents": amount_cents, "reason": reason,
                   "location_id": str(session.location_id) if session.location_id else None,
                   "register_name": session.register_name},
    ))
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if idempotency_key and _is_unique_violation(exc, "uq_till_cash_movements_business_id_idempotency_key"):
            return (await db.execute(select(TillCashMovement).where(
                TillCashMovement.business_id == user.business_id,
                TillCashMovement.idempotency_key == idempotency_key))).scalar_one()
        raise
    await db.refresh(movement)
    return movement


@router.post(
    "/till/{session_id}/cash-movements", response_model=TillCashMovementResponse, status_code=201,
    dependencies=[Depends(require_pos_enabled)],
)
async def add_till_cash_movement(
    session_id: uuid.UUID,
    body: TillCashMovementRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """Cash paid in / out of an OPEN register (counted in the close)."""
    if not isinstance(pos_ctx, PosLocationContext):  # direct (non-HTTP) callers
        pos_ctx = PosLocationContext(None, None)
    session = await _load_session_for_mutation(db, user, session_id, pos_ctx)
    movement = await _add_cash_movement(
        db, user, session, kind=body.kind, amount_cents=body.amount_cents,
        reason=body.reason.strip(), idempotency_key=body.idempotency_key)
    return TillCashMovementResponse.model_validate(movement)


@router.get(
    "/till/{session_id}/cash-movements", response_model=list[TillCashMovementResponse],
    dependencies=[Depends(require_pos_enabled)],
)
async def list_till_cash_movements(
    session_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    session = await require_owned(db, TillSession, session_id, user.business_id, label="TillSession")
    rows = (await db.execute(
        select(TillCashMovement).where(
            TillCashMovement.business_id == user.business_id,
            TillCashMovement.till_session_id == session.id,
        ).order_by(TillCashMovement.created_at)
    )).scalars().all()
    names = await _staff_names(db, user.business_id, {r.created_by_user_id for r in rows})
    out = []
    for r in rows:
        item = TillCashMovementResponse.model_validate(r)
        item.created_by_name = names.get(r.created_by_user_id)
        out.append(item)
    return out


@router.post(
    "/till/{session_id}/drawer-open", response_model=TillCashMovementResponse, status_code=201,
    dependencies=[Depends(require_pos_enabled)],
)
async def record_drawer_open(
    session_id: uuid.UUID,
    body: DrawerOpenRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """Audit a manual cash-drawer opening (no sale). Records staff, location,
    register and time; does not open any hardware."""
    if not isinstance(pos_ctx, PosLocationContext):  # direct (non-HTTP) callers
        pos_ctx = PosLocationContext(None, None)
    session = await _load_session_for_mutation(db, user, session_id, pos_ctx)
    movement = await _add_cash_movement(
        db, user, session, kind="DRAWER_OPEN", amount_cents=0,
        reason=body.reason.strip(), idempotency_key=body.idempotency_key)
    return TillCashMovementResponse.model_validate(movement)


async def _active_operator(db: AsyncSession, business_id: uuid.UUID, session_id: uuid.UUID, user_id: uuid.UUID):
    return (await db.execute(select(TillSessionOperator).where(
        TillSessionOperator.business_id == business_id,
        TillSessionOperator.till_session_id == session_id,
        TillSessionOperator.user_id == user_id,
        TillSessionOperator.left_at.is_(None),
    ))).scalar_one_or_none()


@router.post(
    "/till/{session_id}/join", response_model=TillOperatorResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def join_till(
    session_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """Join an OPEN register as a shared operator (several staff share one
    drawer at a stall). Server-side authorisation: afterwards this user may
    work at the register's location until they leave or the register closes.
    Idempotent; business and user come from the JWT. Audited."""
    session = (await db.execute(
        select(TillSession).where(TillSession.id == session_id, TillSession.business_id == user.business_id)
        .with_for_update()
    )).scalar_one_or_none()
    if session is None:
        raise NotFoundError("TillSession", str(session_id))
    if session.status != "OPEN":
        raise AppError("TILL_NOT_OPEN", "This register is closed", 409)
    if session.location_id is None:
        raise AppError("REGISTER_NOT_LOCATED", "Only location registers can be shared", 409)
    existing = await _active_operator(db, user.business_id, session.id, user.user_id)
    if existing is not None:
        return TillOperatorResponse.model_validate(existing)
    # An inactive location cannot be joined (404, same as every other claim).
    await validate_location(db, user.business_id, session.location_id)
    # STAFF operate only at their own location (owner rule, M1): joining is
    # allowed when their server-side binding is empty or already this location.
    if user.role not in CROSS_LOCATION_ROLES:
        bound = await staff_bound_location_ids(db, user)
        if bound and bound != {session.location_id}:
            raise AppError(
                "LOCATION_MISMATCH",
                "You are already working at another location - leave or close your current register first", 403)
    op = TillSessionOperator(
        business_id=user.business_id, till_session_id=session.id, location_id=session.location_id,
        user_id=user.user_id, joined_at=datetime.now(timezone.utc),
    )
    db.add(op)
    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
        action="pos.till.joined", target_type="till_session", target_id=session.id,
        diff_json={"location_id": str(session.location_id), "register_name": session.register_name,
                   "role": user.role},
    ))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await _active_operator(db, user.business_id, session_id, user.user_id)
        if existing is None:
            raise
        return TillOperatorResponse.model_validate(existing)
    await db.refresh(op)
    return TillOperatorResponse.model_validate(op)


@router.post(
    "/till/{session_id}/leave", response_model=TillOperatorResponse,
    dependencies=[Depends(require_pos_enabled)],
)
async def leave_till(
    session_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """Stop working at a shared register (the register itself stays open)."""
    op = await _active_operator(db, user.business_id, session_id, user.user_id)
    if op is None:
        raise NotFoundError("TillSessionOperator", str(session_id))
    op.left_at = datetime.now(timezone.utc)
    reg = (await db.execute(select(TillSession).where(
        TillSession.id == session_id, TillSession.business_id == user.business_id))).scalar_one_or_none()
    db.add(AuditEvent(
        scope=AuditScope.BUSINESS.value, business_id=user.business_id, actor_user_id=user.user_id,
        action="pos.till.left", target_type="till_session", target_id=session_id,
        diff_json={"location_id": str(op.location_id) if op.location_id else None,
                   "register_name": reg.register_name if reg else None},
    ))
    await db.commit()
    await db.refresh(op)
    return TillOperatorResponse.model_validate(op)


@router.get(
    "/till/{session_id}/operators", response_model=list[TillOperatorResponse],
    dependencies=[Depends(require_pos_enabled)],
)
async def list_till_operators(
    session_id: uuid.UUID,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
):
    """Who has joined this register (active and past), oldest first."""
    session = await require_owned(db, TillSession, session_id, user.business_id, label="TillSession")
    rows = (await db.execute(select(TillSessionOperator).where(
        TillSessionOperator.business_id == user.business_id,
        TillSessionOperator.till_session_id == session.id,
    ).order_by(TillSessionOperator.joined_at))).scalars().all()
    names = await _staff_names(db, user.business_id, {r.user_id for r in rows})
    out = []
    for r in rows:
        item = TillOperatorResponse.model_validate(r)
        item.user_name = names.get(r.user_id)
        out.append(item)
    return out


@router.get(
    "/cash-movements", response_model=list[CashMovementListEntry],
    dependencies=[Depends(require_pos_enabled)],
)
async def list_cash_movements(
    location_id: uuid.UUID | None = Query(None),
    kind: str | None = Query(None, pattern=r"^(CASH_IN|CASH_OUT|DRAWER_OPEN)$"),
    date_from: date | None = Query(None, description="Inclusive UTC calendar date (YYYY-MM-DD)"),
    date_to: date | None = Query(None, description="Inclusive UTC calendar date (YYYY-MM-DD)"),
    limit: int = Query(200, ge=1, le=1000),
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """Manager audit of every cash in / cash out / drawer opening, newest
    first, filtered by location, kind and date. Business from the JWT only."""
    location_id = location_id if isinstance(location_id, uuid.UUID) else None
    query = (
        select(TillCashMovement, TillSession.register_name)
        .join(TillSession, TillSession.id == TillCashMovement.till_session_id)
        .where(TillCashMovement.business_id == user.business_id, TillSession.business_id == user.business_id)
    )
    if location_id is not None:
        query = query.where(TillCashMovement.location_id == location_id)
    if isinstance(kind, str):
        query = query.where(TillCashMovement.kind == kind)
    if isinstance(date_from, date):
        query = query.where(TillCashMovement.created_at >= datetime.combine(date_from, time.min, tzinfo=timezone.utc))
    if isinstance(date_to, date):
        query = query.where(TillCashMovement.created_at < datetime.combine(date_to + timedelta(days=1), time.min,
                                                                            tzinfo=timezone.utc))
    rows = (await db.execute(query.order_by(TillCashMovement.created_at.desc()).limit(
        limit if isinstance(limit, int) else 200))).all()
    names = await _staff_names(db, user.business_id, {m.created_by_user_id for m, _ in rows})
    loc_names = await _location_names(db, user.business_id, {m.location_id for m, _ in rows})
    return [
        CashMovementListEntry(
            id=m.id, till_session_id=m.till_session_id, register_name=reg or "Main",
            location_id=m.location_id, location_name=loc_names.get(m.location_id), kind=m.kind,
            amount_cents=m.amount_cents, reason=m.reason, created_by_user_id=m.created_by_user_id,
            created_by_name=names.get(m.created_by_user_id), created_at=m.created_at,
        )
        for m, reg in rows
    ]


@router.post(
    "/drawer-events", response_model=TillCashMovementResponse, status_code=201,
    dependencies=[Depends(require_pos_enabled)],
)
async def record_drawer_event(
    body: DrawerEventRequest,
    user: AuthUser = Depends(require_staff_or_above),
    db: AsyncSession = Depends(get_db),
    pos_ctx: PosLocationContext = Depends(pos_location_context),
):
    """The printing module's DrawerAuditSink endpoint (pos-hooks.ts):
    {reason, location_id, register_id, client_event_id}. Staff/time from the
    JWT and clock, business from the JWT. register_id may be the till
    session id or the register name. Needs an OPEN register."""
    if not isinstance(pos_ctx, PosLocationContext):  # direct (non-HTTP) callers
        pos_ctx = PosLocationContext(None, None)
    session = None
    if body.register_id:
        try:
            sid = uuid.UUID(body.register_id)
        except ValueError:
            sid = None
        if sid is not None:
            session = (await db.execute(select(TillSession).where(
                TillSession.id == sid, TillSession.business_id == user.business_id))).scalar_one_or_none()
    if session is None:
        loc_id = await resolve_sale_location(db, user.business_id, body.location_id, pos_ctx, user)
        reg = body.register_id if body.register_id and session is None and not _looks_uuid(body.register_id) \
            else pos_ctx.register_name
        session = await _get_open_till(db, user.business_id, loc_id, reg if loc_id else None)
    session = await _load_session_for_mutation(db, user, session.id, pos_ctx)
    movement = await _add_cash_movement(
        db, user, session, kind="DRAWER_OPEN", amount_cents=0,
        reason=body.reason.strip(), idempotency_key=body.client_event_id)
    return TillCashMovementResponse.model_validate(movement)


def _looks_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


async def _staff_names(db: AsyncSession, business_id: uuid.UUID, user_ids) -> dict:
    user_ids = {u for u in user_ids if u}
    if not user_ids:
        return {}
    rows = (await db.execute(select(BusinessUser).where(
        BusinessUser.business_id == business_id, BusinessUser.id.in_(user_ids)))).scalars().all()
    return {bu.id: (bu.staff_name or bu.email or "Unknown") for bu in rows}


@router.get(
    "/till/sessions", response_model=list[TillSessionHistoryEntry],
    dependencies=[Depends(require_pos_enabled)],
)
async def list_till_sessions(
    limit: int = Query(50, ge=1, le=200),
    location_id: uuid.UUID | None = Query(None, description="0058c: one location's registers"),
    user: AuthUser = Depends(require_owner_or_manager),
    db: AsyncSession = Depends(get_db),
):
    """
    Cash-up history, newest first — owner/manager only, because a variance is
    a statement about a named cashier's drawer. Read-only: a closed session
    is never mutated, so this is the durable reconciliation record.
    """
    location_id = location_id if isinstance(location_id, uuid.UUID) else None
    query = select(TillSession).where(TillSession.business_id == user.business_id)
    if location_id is not None:
        query = query.where(TillSession.location_id == location_id)
    rows = (await db.execute(query.order_by(TillSession.opened_at.desc()).limit(limit))).scalars().all()

    names = await _staff_names(
        db, user.business_id,
        {s.opened_by_user_id for s in rows} | {s.closed_by_user_id for s in rows})
    loc_names = await _location_names(db, user.business_id, {s.location_id for s in rows})

    return [
        TillSessionHistoryEntry(
            id=s.id,
            status=s.status,
            opening_float_cents=s.opening_float_cents,
            expected_cash_cents=s.expected_cash_cents,
            counted_cash_cents=s.counted_cash_cents,
            variance_cents=s.variance_cents,
            opened_at=s.opened_at,
            closed_at=s.closed_at,
            opened_by_name=names.get(s.opened_by_user_id) if s.opened_by_user_id else None,
            closed_by_name=names.get(s.closed_by_user_id) if s.closed_by_user_id else None,
            location_id=s.location_id,
            location_name=loc_names.get(s.location_id),
            register_name=s.register_name or "Main",
            notes=s.notes,
            closing_summary=s.closing_summary,
        )
        for s in rows
    ]
