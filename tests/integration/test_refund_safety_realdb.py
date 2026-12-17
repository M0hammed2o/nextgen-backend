"""
Provider-refund gate + accounting-only external refunds against a REAL Postgres.

Why: POST /business/orders/{id}/refund called provider.refund_payment with no
gate. For Ai-CHA no provider refund may ever be triggered from NextGen
(provider_refunds_enabled=false -> 403 PROVIDER_REFUNDS_DISABLED); refunds are
made in the payment provider's own dashboard and recorded here as an
accounting-only "external refund" that never calls a provider.
"""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, func, select

from backend.app.payments.base import RefundResult
from shared.models.audit import AuditEvent
from shared.models.order import Order
from shared.models.order_refund import OrderRefund
from tests.integration.test_multilocation_pos_realdb import (  # noqa: F401
    _drop_all, _h, _open, _tenant, aicha, client, rival,
)

pytestmark = pytest.mark.asyncio

SPY = "backend.app.payments.mock_provider.MockPaymentProvider.refund_payment"


async def _paid(db, t, *, total=5000, loc=None, method="CARD"):
    n = (await db.execute(select(func.count(Order.id)).where(Order.business_id == t["biz"].id))).scalar_one()
    o = Order(
        business_id=t["biz"].id, order_number=f"RF-{uuid.uuid4().hex[:8]}", status="COMPLETED", payment_status="PAID",
        payment_method=method, order_mode="PICKUP", source="WEB", subtotal_cents=total, total_cents=total,
        currency="ZAR", location_id=loc.id if loc else None, payment_reference=f"prov-{n}-{uuid.uuid4().hex[:6]}",
        idempotency_key=f"t:{uuid.uuid4().hex}")
    db.add(o)
    await db.commit()
    await db.refresh(o)
    return o


async def _provider(db, t, *, name="MOCK", enabled=True):
    t["biz"].payment_provider = name
    t["biz"].provider_refunds_enabled = enabled
    await db.commit()


def _ok(ref="mock_refund_1"):
    return AsyncMock(return_value=RefundResult(success=True, status="COMPLETED", provider_reference=ref))


def _body(**over):
    b = {"reason": "customer paid twice", "idempotency_key": uuid.uuid4().hex}
    b.update(over)
    return b


async def _records(db, o, kind=None):
    q = select(OrderRefund).where(OrderRefund.order_id == o.id).execution_options(populate_existing=True)
    if kind:
        q = q.where(OrderRefund.kind == kind)
    return list((await db.execute(q)).scalars().all())


class TestProviderRefundGate:
    async def test_default_for_existing_behaviour_is_enabled(self, db, aicha):
        await db.refresh(aicha["biz"])
        assert aicha["biz"].provider_refunds_enabled is True

    async def test_disabled_flag_refuses_every_provider_refund_and_never_calls_provider(self, db, client, aicha):
        await _provider(db, aicha, enabled=False)
        o = await _paid(db, aicha)
        with patch(SPY, new=_ok()) as spy:
            for body in (_body(), _body(amount_cents=100), {"reason": "x", "idempotency_key": "k" * 16}):
                r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=body)
                assert r.status_code == 403, r.text
                assert r.json()["error"]["code"] == "PROVIDER_REFUNDS_DISABLED"
        spy.assert_not_called()
        await db.refresh(o)
        assert o.payment_status == "PAID" and await _records(db, o) == []

    async def test_reason_and_idempotency_key_are_mandatory(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha)
        with patch(SPY, new=_ok()) as spy:
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"),
                                  json={"idempotency_key": uuid.uuid4().hex})
            assert r.status_code == 422 and r.json()["error"]["code"] == "REFUND_REASON_REQUIRED"
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"),
                                  json={"reason": "duplicate charge"})
            assert r.status_code == 422 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
        spy.assert_not_called()

    async def test_success_records_refund_audit_and_marks_refunded(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha, total=5000)
        body = _body()
        with patch(SPY, new=_ok("ref-A")) as spy:
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=body)
        assert r.status_code == 200, r.text
        assert r.json()["success"] is True and r.json()["status"] == "COMPLETED"
        assert spy.call_count == 1
        await db.refresh(o)
        assert o.payment_status == "REFUNDED" and o.refund_amount_cents == 5000
        recs = await _records(db, o, "PROVIDER")
        assert len(recs) == 1 and recs[0].status == "COMPLETED" and recs[0].provider_reference == "ref-A"
        assert recs[0].reason == body["reason"] and recs[0].idempotency_key == body["idempotency_key"]
        ev = (await db.execute(select(AuditEvent).where(
            AuditEvent.business_id == aicha["biz"].id, AuditEvent.target_id == o.id,
            AuditEvent.action == "order.payment.refund_attempted"))).scalars().all()
        assert len(ev) == 1 and ev[0].diff_json["reason"] == body["reason"]
        assert ev[0].diff_json["idempotency_key"] == body["idempotency_key"]

    async def test_replay_with_same_key_calls_provider_once(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha)
        body = _body()
        with patch(SPY, new=_ok()) as spy:
            a = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=body)
            b = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=body)
        assert a.status_code == 200 and b.status_code == 200
        assert b.json()["status"] == a.json()["status"] and b.json()["provider_reference"] == a.json()["provider_reference"]
        assert spy.call_count == 1 and len(await _records(db, o)) == 1

    async def test_same_key_with_different_amount_is_rejected(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha, total=5000)
        key = uuid.uuid4().hex
        with patch(SPY, new=_ok()):
            await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"),
                              json=_body(idempotency_key=key, amount_cents=1000))
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"),
                                  json=_body(idempotency_key=key, amount_cents=2000))
        assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    async def test_concurrent_double_click_with_different_keys_refunds_once(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha)

        async def slow(order, business, amount_cents):
            await asyncio.sleep(0.3)
            return RefundResult(success=True, status="COMPLETED", provider_reference="slow")

        with patch(SPY, new=AsyncMock(side_effect=slow)) as spy:
            rs = await asyncio.gather(*[
                client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=_body())
                for _ in range(3)])
        codes = sorted(r.status_code for r in rs)
        assert codes.count(200) == 1 and all(c in (200, 409, 422) for c in codes), [r.text for r in rs]
        assert spy.call_count == 1
        assert len([r for r in await _records(db, o) if r.status == "COMPLETED"]) == 1

    async def test_in_flight_record_blocks_a_second_refund(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha, total=5000)
        db.add(OrderRefund(business_id=aicha["biz"].id, order_id=o.id, kind="PROVIDER", status="IN_FLIGHT",
                           amount_cents=5000, reason="x", idempotency_key="old-key-0000000001",
                           created_by_user_id=uuid.uuid4()))
        await db.commit()
        with patch(SPY, new=_ok()) as spy:
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=_body())
        assert r.status_code in (409, 422) and spy.call_count == 0

    async def test_amount_over_remaining_is_refused(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha, total=5000)
        db.add(OrderRefund(business_id=aicha["biz"].id, order_id=o.id, kind="EXTERNAL", status="COMPLETED",
                           amount_cents=4000, reason="x", idempotency_key="ext-key-00000000001", method="EFT",
                           external_reference="e1", created_by_user_id=uuid.uuid4()))
        await db.commit()
        with patch(SPY, new=_ok()) as spy:
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"),
                                  json=_body(amount_cents=2000))
        assert r.status_code == 422 and r.json()["error"]["code"] == "REFUND_EXCEEDS_REMAINING"
        assert spy.call_count == 0

    async def test_provider_failure_keeps_order_paid_and_allows_retry_with_new_key(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha)
        fail = AsyncMock(return_value=RefundResult(success=False, status="FAILED", error="declined"))
        with patch(SPY, new=fail):
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=_body())
        assert r.status_code == 200 and r.json()["success"] is False
        await db.refresh(o)
        assert o.payment_status == "PAID"
        assert [x.status for x in await _records(db, o)] == ["FAILED"]
        with patch(SPY, new=_ok()):
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=_body())
        assert r.json()["success"] is True

    async def test_provider_exception_leaves_in_flight_and_blocks_blind_retry(self, db, client, aicha):
        await _provider(db, aicha)
        o = await _paid(db, aicha)
        with patch(SPY, new=AsyncMock(side_effect=RuntimeError("timeout"))):
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=_body())
        assert r.status_code == 502 and r.json()["error"]["code"] == "REFUND_OUTCOME_UNKNOWN"
        assert [x.status for x in await _records(db, o)] == ["IN_FLIGHT"]
        with patch(SPY, new=_ok()) as spy:
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(aicha, "OWNER"), json=_body())
        assert r.status_code in (409, 422) and spy.call_count == 0

    async def test_other_tenants_order_is_404(self, db, client, aicha, rival):
        await _provider(db, aicha)
        o = await _paid(db, aicha)
        with patch(SPY, new=_ok()) as spy:
            r = await client.post(f"/v1/business/orders/{o.id}/refund", headers=_h(rival, "OWNER"), json=_body())
        assert r.status_code == 404 and spy.call_count == 0

    async def test_unauthenticated_cannot_refund(self, db, client, aicha):
        # The fixture overrides the role dependency; drop it to exercise the REAL owner/manager guard.
        from backend.app.core import rbac
        from backend.app.main import app
        app.dependency_overrides.pop(rbac.require_owner_or_manager, None)
        await _provider(db, aicha)
        o = await _paid(db, aicha)
        with patch(SPY, new=_ok()) as spy:
            r = await client.post(f"/v1/business/orders/{o.id}/refund", json=_body())
        assert r.status_code == 401 and spy.call_count == 0


class TestExternalRefund:
    def _url(self, o):
        return f"/v1/business/orders/{o.id}/external-refund"

    def _b(self, **over):
        b = {"amount_cents": 1500, "reason": "item unavailable", "external_reference": "YOCO-DASH-8841",
             "method": "CARD", "idempotency_key": uuid.uuid4().hex}
        b.update(over)
        return b

    async def test_never_calls_a_provider_even_when_provider_refunds_are_enabled(self, db, client, aicha):
        await _provider(db, aicha, enabled=True)
        o = await _paid(db, aicha)
        with patch(SPY, new=_ok()) as spy, patch("backend.app.api.v1.routes_orders.get_provider") as gp:
            r = await client.post(self._url(o), headers=_h(aicha, "MANAGER"), json=self._b())
        assert r.status_code == 201, r.text
        spy.assert_not_called()
        gp.assert_not_called()

    async def test_works_when_provider_refunds_disabled_and_records_everything(self, db, client, aicha):
        await _provider(db, aicha, enabled=False)
        o = await _paid(db, aicha, total=5000, loc=aicha["dubai"])
        body = self._b(amount_cents=5000)
        with patch(SPY, new=_ok()) as spy:
            r = await client.post(self._url(o), headers=_h(aicha, "MANAGER"), json=body)
        assert r.status_code == 201, r.text
        j = r.json()
        assert j["kind"] == "EXTERNAL" and j["status"] == "COMPLETED" and j["amount_cents"] == 5000
        assert j["external_reference"] == "YOCO-DASH-8841" and j["location_id"] == str(aicha["dubai"].id)
        assert j["order_payment_status"] == "REFUNDED"
        spy.assert_not_called()
        await db.refresh(o)
        assert o.payment_status == "REFUNDED" and o.refund_amount_cents == 5000 and o.refunded_at is not None
        assert o.refund_cash_cents is None  # a non-cash refund must never touch the drawer figure
        ev = (await db.execute(select(AuditEvent).where(
            AuditEvent.target_id == o.id, AuditEvent.action == "order.payment.external_refund_recorded"))
              ).scalars().all()
        assert len(ev) == 1 and ev[0].diff_json["external_reference"] == "YOCO-DASH-8841"

    async def test_partial_then_remainder_then_over_refund_refused(self, db, client, aicha):
        o = await _paid(db, aicha, total=5000)
        h = _h(aicha, "MANAGER")
        r = await client.post(self._url(o), headers=h, json=self._b(amount_cents=2000))
        assert r.status_code == 201 and r.json()["order_payment_status"] == "PARTIALLY_REFUNDED"
        r = await client.post(self._url(o), headers=h, json=self._b(amount_cents=3001))
        assert r.status_code == 422 and r.json()["error"]["code"] == "REFUND_EXCEEDS_REMAINING"
        r = await client.post(self._url(o), headers=h, json=self._b(amount_cents=3000))
        assert r.status_code == 201 and r.json()["order_payment_status"] == "REFUNDED"
        r = await client.post(self._url(o), headers=h, json=self._b(amount_cents=1))
        assert r.status_code == 422
        await db.refresh(o)
        assert o.refund_amount_cents == 5000

    async def test_idempotent_replay_and_key_reuse(self, db, client, aicha):
        o = await _paid(db, aicha, total=5000)
        h = _h(aicha, "MANAGER")
        body = self._b()
        a = await client.post(self._url(o), headers=h, json=body)
        b = await client.post(self._url(o), headers=h, json=body)
        assert a.status_code == 201 and b.status_code in (200, 201) and a.json()["id"] == b.json()["id"]
        assert len(await _records(db, o, "EXTERNAL")) == 1
        c = await client.post(self._url(o), headers=h, json={**body, "amount_cents": 1600})
        assert c.status_code == 409 and c.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    async def test_concurrent_identical_submits_record_once(self, db, client, aicha):
        o = await _paid(db, aicha, total=5000)
        body = self._b(amount_cents=5000)
        rs = await asyncio.gather(*[client.post(self._url(o), headers=_h(aicha, "MANAGER"), json=body)
                                    for _ in range(4)])
        assert all(r.status_code in (200, 201) for r in rs), [r.text for r in rs]
        assert len({r.json()["id"] for r in rs}) == 1
        assert len(await _records(db, o, "EXTERNAL")) == 1

    @pytest.mark.parametrize("drop", ["reason", "external_reference", "idempotency_key", "amount_cents", "method"])
    async def test_required_fields(self, db, client, aicha, drop):
        o = await _paid(db, aicha)
        b = self._b()
        b.pop(drop)
        r = await client.post(self._url(o), headers=_h(aicha, "MANAGER"), json=b)
        assert r.status_code == 422

    async def test_only_paid_orders_and_owner_manager(self, db, client, aicha, rival):
        o = await _paid(db, aicha)
        o.payment_status = "UNPAID"
        await db.commit()
        r = await client.post(self._url(o), headers=_h(aicha, "MANAGER"), json=self._b())
        assert r.status_code == 422 and r.json()["error"]["code"] == "ORDER_NOT_PAID"
        o.payment_status = "PAID"
        await db.commit()
        assert (await client.post(self._url(o), headers=_h(rival, "OWNER"), json=self._b())).status_code == 404
        from backend.app.core import rbac
        from backend.app.main import app
        app.dependency_overrides.pop(rbac.require_owner_or_manager, None)  # real guard: no token -> 401
        assert (await client.post(self._url(o), json=self._b())).status_code == 401

    async def test_cash_external_refund_needs_an_open_register_at_the_orders_location(self, db, client, aicha):
        o = await _paid(db, aicha, loc=aicha["dubai"], method="CASH")
        h = _h(aicha, "MANAGER", aicha["dubai"])
        r = await client.post(self._url(o), headers=h, json=self._b(method="CASH"))
        assert r.status_code == 422 and r.json()["error"]["code"] == "REGISTER_REQUIRED_FOR_CASH_REFUND"
        other_till = await _open(client, aicha, aicha["summer"], role="MANAGER")
        r = await client.post(self._url(o), headers=h, json=self._b(method="CASH", till_session_id=other_till["id"]))
        assert r.status_code == 422 and r.json()["error"]["code"] == "REGISTER_LOCATION_MISMATCH"
        r = await client.post(self._url(o), headers=h, json=self._b(method="CASH", till_session_id=str(uuid.uuid4())))
        assert r.status_code == 404

    async def test_only_cash_external_refunds_move_the_drawer(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], role="MANAGER", float_cents=10000)
        h = _h(aicha, "MANAGER", aicha["dubai"])
        cash_o = await _paid(db, aicha, loc=aicha["dubai"], method="CASH", total=3000)
        card_o = await _paid(db, aicha, loc=aicha["dubai"], method="CARD", total=4000)
        r = await client.post(self._url(cash_o), headers=h,
                              json=self._b(method="CASH", amount_cents=2000, till_session_id=till["id"]))
        assert r.status_code == 201, r.text
        r = await client.post(self._url(card_o), headers=h, json=self._b(method="CARD", amount_cents=4000))
        assert r.status_code == 201, r.text
        r = await client.post(self._url(card_o), headers=h,
                              json=self._b(method="EFT", amount_cents=1, till_session_id=till["id"]))
        assert r.status_code == 422  # card order already fully refunded
        closed = await client.post(f"/v1/business/pos/till/{till['id']}/close", headers=h,
                                   json={"counted_cash_cents": 8000})
        assert closed.status_code == 200, closed.text
        c = closed.json()
        # float 10000 - R20 cash refund; the R40 card refund never touches the drawer
        assert c["expected_cash_cents"] == 8000 and c["variance_cents"] == 0
        assert c["closing_summary"]["cash_refunds_cents"] == 2000

    async def test_cash_refund_on_legacy_no_location_register_also_counts(self, db, client, aicha):
        # a register without a location (pre-0058c tenants) closes through the legacy path
        from shared.models.till import TillSession
        from datetime import datetime, timezone
        ts = TillSession(business_id=aicha["biz"].id, opened_by_user_id=uuid.uuid4(), opening_float_cents=5000,
                         status="OPEN", opened_at=datetime.now(timezone.utc))
        db.add(ts)
        await db.commit()
        o = await _paid(db, aicha, method="CASH", total=1000)
        r = await client.post(self._url(o), headers=_h(aicha, "MANAGER"),
                              json=self._b(method="CASH", amount_cents=1000, till_session_id=str(ts.id)))
        assert r.status_code == 201, r.text
        closed = await client.post(f"/v1/business/pos/till/{ts.id}/close", headers=_h(aicha, "MANAGER"),
                                   json={"counted_cash_cents": 4000})
        assert closed.status_code == 200, closed.text
        assert closed.json()["expected_cash_cents"] == 4000

    async def test_reconciliation_lists_external_refunds_per_method(self, db, client, aicha):
        o = await _paid(db, aicha, total=5000)
        await client.post(self._url(o), headers=_h(aicha, "MANAGER"), json=self._b(amount_cents=700, method="EFT"))
        r = await client.get("/v1/business/online-ordering/payments/reconciliation", headers=_h(aicha, "MANAGER"))
        assert r.status_code == 200
        ext = r.json()["external_refunds"]
        assert ext["count"] == 1 and ext["total_cents"] == 700 and ext["by_method"]["EFT"] == 700
        assert ext["items"][0]["external_reference"] == "YOCO-DASH-8841"
        rr = await client.get("/v1/business/online-ordering/payments/reconciliation", headers=_h(aicha, "MANAGER"))
        assert rr.json()["external_refunds"]["count"] == 1

    async def test_cleanup_marker(self, db):
        await db.execute(delete(OrderRefund).where(OrderRefund.reason == "__never__"))
        await db.commit()
