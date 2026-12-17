"""
POST /business/orders/{id}/refund hardening (unit level, fake DB) + the
accounting-only external refund. A provider refund is money movement:

* business.provider_refunds_enabled=false  -> 403 PROVIDER_REFUNDS_DISABLED,
  the provider is never called;
* a reason and an idempotency key are mandatory;
* amount <= remaining refundable; an IN_FLIGHT/COMPLETED record counts.
"""
import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.api.v1.routes_orders import RefundRequest, refund_order_payment
from backend.app.core.errors import AppError
from backend.app.core.rbac import AuthUser


class R:
    def __init__(self, scalar=None):
        self._s = scalar

    def scalar_one_or_none(self):
        return self._s

    def scalar_one(self):
        return self._s


class FakeDB:
    def __init__(self, results):
        self._r = list(results)
        self.added, self.commits = [], 0

    async def execute(self, stmt):
        return self._r.pop(0)

    def add(self, o):
        self.added.append(o)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1

    async def refresh(self, o):
        pass


def user():
    return AuthUser(user_id=uuid.uuid4(), business_id=uuid.uuid4(), role="OWNER", token_type="access")


def order(bid, **o):
    ns = types.SimpleNamespace(
        id=uuid.uuid4(), business_id=bid, order_number="BO-000001", payment_status="PAID", total_cents=9000,
        payment_reference=None, refund_reference=None, refund_amount_cents=None, refunded_at=None, status="NEW",
        payment_required=False, payment_method="CARD", payment_link_url=None, paid_at=None, order_mode="PICKUP",
        source="WEB", subtotal_cents=9000, delivery_fee_cents=0, discount_cents=0, tax_cents=0, discount_reason=None,
        currency="ZAR", customer_name=None, phone_number=None, delivery_address=None, estimated_ready_at=None,
        confirmed_at=None, accepted_at=None, ready_at=None, completed_at=None, special_instructions=None,
        cancelled_reason=None, items=[], created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        location_id=None)
    for k, v in o.items():
        setattr(ns, k, v)
    return ns


def biz(bid, **o):
    ns = types.SimpleNamespace(id=bid, payment_provider="MOCK", provider_refunds_enabled=True)
    for k, v in o.items():
        setattr(ns, k, v)
    return ns


BODY = dict(reason="customer paid twice", idempotency_key="refund-key-0001")


async def test_disabled_flag_refuses_before_any_provider_call():
    u = user()
    o = order(u.business_id)
    db = FakeDB([R(o), R(None), R(biz(u.business_id, provider_refunds_enabled=False))])
    with patch("backend.app.payments.mock_provider.MockPaymentProvider.refund_payment", new=AsyncMock()) as spy:
        with pytest.raises(AppError) as e:
            await refund_order_payment(order_id=o.id, body=RefundRequest(**BODY), user=u, db=db)
    assert e.value.code == "PROVIDER_REFUNDS_DISABLED" and e.value.status_code == 403
    spy.assert_not_called()


async def test_reason_is_required_for_provider_refund():
    u = user()
    o = order(u.business_id)
    db = FakeDB([R(o), R(None), R(biz(u.business_id))])
    with pytest.raises(AppError) as e:
        await refund_order_payment(order_id=o.id, body=RefundRequest(idempotency_key="refund-key-0001"), user=u, db=db)
    assert e.value.code == "REFUND_REASON_REQUIRED"


async def test_idempotency_key_is_required_for_provider_refund():
    u = user()
    o = order(u.business_id)
    db = FakeDB([R(o), R(biz(u.business_id))])
    with pytest.raises(AppError) as e:
        await refund_order_payment(order_id=o.id, body=RefundRequest(reason="duplicate charge"), user=u, db=db)
    assert e.value.code == "IDEMPOTENCY_KEY_REQUIRED"


async def test_amount_over_remaining_is_refused():
    u = user()
    o = order(u.business_id, total_cents=9000)
    # results: order (locked), idempotency lookup (none), business, already-reserved sum
    db = FakeDB([R(o), R(None), R(biz(u.business_id)), R(6000)])
    with pytest.raises(AppError) as e:
        await refund_order_payment(order_id=o.id, body=RefundRequest(amount_cents=4000, **BODY), user=u, db=db)
    assert e.value.code == "REFUND_EXCEEDS_REMAINING"


async def test_success_commits_in_flight_record_before_calling_provider():
    u = user()
    o = order(u.business_id)
    db = FakeDB([R(o), R(None), R(biz(u.business_id)), R(0)])
    commits_at_call = {}

    async def fake_refund(self, order, business, amount_cents):
        commits_at_call["n"] = db.commits
        from backend.app.payments.base import RefundResult
        return RefundResult(success=True, status="COMPLETED", provider_reference="mock_refund_x")

    with patch("backend.app.payments.mock_provider.MockPaymentProvider.refund_payment", new=fake_refund):
        res = await refund_order_payment(order_id=o.id, body=RefundRequest(**BODY), user=u, db=db)
    assert commits_at_call["n"] == 1, "the IN_FLIGHT guard row must be durable before the provider is called"
    assert res.success and o.payment_status == "REFUNDED" and o.refund_amount_cents == 9000
    assert db.commits == 2


async def test_provider_exception_leaves_in_flight_record_and_does_not_mark_refunded():
    u = user()
    o = order(u.business_id)
    db = FakeDB([R(o), R(None), R(biz(u.business_id)), R(0)])

    async def boom(self, order, business, amount_cents):
        raise RuntimeError("timeout")

    with patch("backend.app.payments.mock_provider.MockPaymentProvider.refund_payment", new=boom):
        with pytest.raises(AppError) as e:
            await refund_order_payment(order_id=o.id, body=RefundRequest(**BODY), user=u, db=db)
    assert e.value.code == "REFUND_OUTCOME_UNKNOWN"
    assert o.payment_status == "PAID"


async def test_confirm_manual_path_never_calls_provider_even_when_provider_refunds_disabled():
    u = user()
    o = order(u.business_id)
    db = FakeDB([R(o)])
    with patch("backend.app.payments.mock_provider.MockPaymentProvider.refund_payment", new=AsyncMock()) as spy:
        res = await refund_order_payment(
            order_id=o.id, body=RefundRequest(confirm_manual=True, reference="EFT-1"), user=u, db=db)
    assert res.status == "REFUNDED"
    spy.assert_not_called()
