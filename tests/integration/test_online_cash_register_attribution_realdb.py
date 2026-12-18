"""
Cash/card taken on collection for an ONLINE order via
PATCH /v1/business/orders/{id}/payment is attributed exactly once to the acting
user's open register AT THE ORDER'S LOCATION (orders.till_session_id + one
pos_payment_allocations row), the same mechanism POS checkout uses, so the till
close's expected cash includes it. Real Postgres. DECISION-0067: written before
the fix.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from backend.app.main import app  # noqa: F401
from shared.models.order import Order
from shared.models.pos_payment import POSPaymentAllocation
from tests.integration.test_multilocation_pos_realdb import _sale, _tenant, aicha, rival  # noqa: F401
from tests.integration.test_multilocation_pos_security_realdb import (  # noqa: F401
    MGR, U1, U2, _code, _h, _open, client,
)
from tests.integration.test_online_ordering_realdb import _drop, _make_tenant  # noqa: F401

pytestmark = pytest.mark.asyncio

POS = "/v1/business/pos"
ORD = "/v1/business/orders"


async def _online_order(db, t, loc, total=3600, **kw):
    """An online pay-on-collection order, as the storefront creates it."""
    defaults = dict(
        business_id=t["biz"].id, order_number=f"ON-{uuid.uuid4().hex[:8]}", status="NEW",
        payment_status="UNPAID", payment_required=False, payment_method="PAY_ON_COLLECTION",
        order_mode="PICKUP", source="ONLINE", subtotal_cents=total, total_cents=total, tax_cents=0,
        currency="ZAR", location_id=loc.id if loc is not None else None,
    )
    defaults.update(kw)
    o = Order(**defaults)
    db.add(o)
    await db.commit()
    await db.refresh(o)
    return o


async def _pay(client, t, order, user=U1, role="STAFF", loc=None, method="CASH", status="PAID"):
    body = {"payment_status": status}
    if method is not None:
        body["payment_method"] = method
    return await client.patch(f"{ORD}/{order.id}/payment", headers=_h(t, user, role, loc), json=body)


async def _close(client, t, till, user=U1, role="STAFF", loc=None, counted=0):
    r = await client.post(f"{POS}/till/{till['id']}/close", headers=_h(t, user, role, loc),
                          json={"counted_cash_cents": counted})
    assert r.status_code == 200, r.text
    return r.json()


async def _allocs(db, order):
    return (await db.execute(select(POSPaymentAllocation).where(POSPaymentAllocation.order_id == order.id))).scalars().all()


class TestOnlineCashAttribution:
    async def test_staff_cash_is_in_expected_cash_exactly_once(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=U1, float_cents=10000)
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, loc=aicha["dubai"])
        assert r.status_code == 200, r.text
        assert r.json()["payment_status"] == "PAID"
        allocs = await _allocs(db, order)
        assert len(allocs) == 1
        assert allocs[0].payment_method == "CASH" and allocs[0].amount_cents == 3600
        assert str(allocs[0].till_session_id) == till["id"] and allocs[0].business_id == aicha["biz"].id
        await db.refresh(order)
        assert str(order.till_session_id) == till["id"]
        closed = await _close(client, aicha, till, loc=aicha["dubai"], counted=13600)
        assert closed["expected_cash_cents"] == 13600 and closed["variance_cents"] == 0
        assert closed["cash_sales_cents"] == 3600

    async def test_repeat_patch_is_idempotent_and_keeps_paid_at(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=U1, float_cents=10000)
        order = await _online_order(db, aicha, aicha["dubai"])
        first = await _pay(client, aicha, order, loc=aicha["dubai"])
        second = await _pay(client, aicha, order, loc=aicha["dubai"])
        assert first.status_code == second.status_code == 200
        assert first.json()["paid_at"] == second.json()["paid_at"]
        assert len(await _allocs(db, order)) == 1
        closed = await _close(client, aicha, till, loc=aicha["dubai"], counted=13600)
        assert closed["expected_cash_cents"] == 13600

    async def test_staff_without_register_is_409_and_nothing_is_written(self, db, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER")  # someone else's register
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, user=U2, loc=aicha["dubai"])
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        assert await _allocs(db, order) == []
        await db.refresh(order)
        assert order.payment_status == "UNPAID" and order.till_session_id is None and order.paid_at is None

    async def test_staff_bound_to_another_location_is_403(self, db, client, aicha):
        await _open(client, aicha, aicha["summer"], user=U1)
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, loc=aicha["summer"])
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH", r.text
        assert await _allocs(db, order) == []

    async def test_manager_uses_own_open_register_at_the_location(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER")
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, user=MGR, role="MANAGER")
        assert r.status_code == 200, r.text
        (alloc,) = await _allocs(db, order)
        assert str(alloc.till_session_id) == till["id"]

    async def test_manager_with_no_register_at_the_location_is_409(self, db, client, aicha):
        await _open(client, aicha, aicha["summer"], user=MGR, role="MANAGER")  # other location only
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, user=MGR, role="MANAGER")
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        assert await _allocs(db, order) == []

    async def test_manager_with_two_registers_open_by_others_is_409_ambiguous(self, db, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=U1, register="A")
        await _open(client, aicha, aicha["dubai"], user=U2, register="B")
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, user=MGR, role="MANAGER")
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        r = await client.patch(f"{ORD}/{order.id}/payment", headers=_h(aicha, MGR, "MANAGER", register="B"),
                               json={"payment_status": "PAID", "payment_method": "CASH"})
        assert r.status_code == 200, r.text

    async def test_card_on_collection_is_a_card_allocation_not_expected_cash(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=U1, float_cents=10000)
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, loc=aicha["dubai"], method="CARD")
        assert r.status_code == 200, r.text
        (alloc,) = await _allocs(db, order)
        assert alloc.payment_method == "CARD" and alloc.amount_cents == 3600
        closed = await _close(client, aicha, till, loc=aicha["dubai"], counted=10000)
        assert closed["expected_cash_cents"] == 10000 and closed["variance_cents"] == 0
        assert closed["closing_summary"]["card_sales_cents"] == 3600

    async def test_non_register_methods_are_not_attributed(self, db, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=U1)
        for method in ("MANUAL", "DIRECT_EFT", "PAY_ON_COLLECTION"):
            order = await _online_order(db, aicha, aicha["dubai"])
            r = await _pay(client, aicha, order, loc=aicha["dubai"], method=method)
            assert r.status_code == 200, r.text
            assert await _allocs(db, order) == []

    async def test_already_paid_online_order_is_never_attributed_to_a_register(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=U1)
        order = await _online_order(db, aicha, aicha["dubai"], payment_status="PAID", payment_method="YOCO",
                                    payment_required=True)
        r = await _pay(client, aicha, order, loc=aicha["dubai"])
        assert r.status_code == 200, r.text
        assert await _allocs(db, order) == []
        await db.refresh(order)
        assert order.till_session_id is None
        closed = await _close(client, aicha, till, loc=aicha["dubai"], counted=10000)
        assert closed["expected_cash_cents"] == 10000

    async def test_other_tenants_register_is_never_used(self, db, client, aicha, rival):
        await _open(client, rival, rival["dubai"], user=U1)
        await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER")
        order = await _online_order(db, aicha, aicha["dubai"])
        r = await _pay(client, aicha, order, user=MGR, role="MANAGER")
        assert r.status_code == 200, r.text
        (alloc,) = await _allocs(db, order)
        rival_ids = [x for x in (await db.execute(
            select(POSPaymentAllocation.till_session_id).where(POSPaymentAllocation.business_id == rival["biz"].id)
        )).scalars().all()]
        assert alloc.business_id == aicha["biz"].id and alloc.till_session_id not in rival_ids


class TestUnchangedBehaviour:
    async def test_walk_in_pos_cash_sale_is_unchanged(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=U1, float_cents=10000)
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U1, loc=aicha["dubai"]), json=_sale(aicha))
        assert r.status_code in (200, 201), r.text
        total = r.json()["total_cents"]
        closed = await _close(client, aicha, till, loc=aicha["dubai"], counted=10000 + total)
        assert closed["expected_cash_cents"] == 10000 + total

    async def test_external_cash_refund_of_an_attributed_online_order_is_counted_once(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER", float_cents=10000)
        order = await _online_order(db, aicha, aicha["dubai"])
        assert (await _pay(client, aicha, order, user=MGR, role="MANAGER")).status_code == 200
        r = await client.post(f"{ORD}/{order.id}/external-refund", headers=_h(aicha, MGR, "MANAGER"),
                              json={"amount_cents": 1000, "method": "CASH", "reason": "short portion",
                                    "external_reference": "R1", "idempotency_key": uuid.uuid4().hex,
                                    "till_session_id": till["id"]})
        assert r.status_code == 201, r.text
        closed = await _close(client, aicha, till, user=MGR, role="MANAGER", counted=12600)
        assert closed["expected_cash_cents"] == 10000 + 3600 - 1000


class TestReviewFindings:
    async def test_concurrent_pays_write_exactly_one_allocation(self, db, client, aicha):
        import asyncio
        till = await _open(client, aicha, aicha["dubai"], user=U1, float_cents=10000)
        order = await _online_order(db, aicha, aicha["dubai"])
        rs = await asyncio.gather(*[_pay(client, aicha, order, loc=aicha["dubai"]) for _ in range(4)])
        assert [r.status_code for r in rs] == [200] * 4, [r.text for r in rs]
        assert len(await _allocs(db, order)) == 1
        closed = await _close(client, aicha, till, loc=aicha["dubai"], counted=13600)
        assert closed["expected_cash_cents"] == 13600 and closed["variance_cents"] == 0

    async def test_reversing_an_attributed_payment_is_refused_and_nothing_changes(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER", float_cents=10000)
        order = await _online_order(db, aicha, aicha["dubai"])
        assert (await _pay(client, aicha, order, user=MGR, role="MANAGER")).status_code == 200
        r = await _pay(client, aicha, order, user=MGR, role="MANAGER", status="UNPAID", method=None)
        assert r.status_code == 409 and _code(r) == "PAYMENT_ATTRIBUTED_TO_REGISTER", r.text
        await db.refresh(order)
        assert order.payment_status == "PAID" and str(order.till_session_id) == till["id"]
        assert len(await _allocs(db, order)) == 1
        closed = await _close(client, aicha, till, user=MGR, role="MANAGER", counted=13600)
        assert closed["expected_cash_cents"] == 13600

    async def test_reversing_an_unattributed_paid_order_still_works_for_a_manager(self, db, client, aicha):
        order = await _online_order(db, aicha, aicha["dubai"], payment_status="PAID", payment_method="YOCO",
                                    payment_required=True)
        r = await _pay(client, aicha, order, user=MGR, role="MANAGER", status="UNPAID", method=None)
        assert r.status_code == 200, r.text
