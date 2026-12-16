"""
Security-review fixes for the multi-location POS (0058c), real Postgres.

1. STAFF location binding is SERVER-side: the location of the staff user's own
   OPEN register is authoritative; X-Location-Id / body.location_id are hints
   that may never move a STAFF user to another location.
2. Legacy (no-location) refund path always stamps refund_till_session_id and
   never 500s when several registers are open (409 REGISTER_REQUIRED).
3. A legacy till cash-up ignores refunds stamped to another session.
5. Custom lines are capped (line and order totals) well inside int32.
6. Cash-movement idempotency keys cannot be replayed with different content.
"""
from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi import Request
from sqlalchemy import select

from backend.app.core import rbac
from backend.app.core.rbac import AuthUser
from backend.app.db.session import get_db
from backend.app.main import app
from shared.models.order import Order
from shared.models.till import TillSession
from tests.integration.test_multilocation_pos_realdb import (  # noqa: F401
    _drop_all, _sale, _tenant, aicha, rival,
)
from tests.integration.test_online_ordering_realdb import _make_tenant, _drop, _test_db  # noqa: F401

pytestmark = pytest.mark.asyncio

U1 = uuid.UUID(int=101)
U2 = uuid.UUID(int=102)
MGR = uuid.UUID(int=103)


def _user(request: Request) -> AuthUser:
    biz = request.headers.get("x-test-business")
    if not biz:
        from backend.app.core.errors import AppError
        raise AppError("UNAUTHORIZED", "no test user", 401)
    return AuthUser(user_id=uuid.UUID(request.headers["x-test-user"]), business_id=uuid.UUID(biz),
                    role=request.headers.get("x-test-role", "STAFF"), token_type="access")


async def _noop():
    return None


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _test_db
    app.dependency_overrides[rbac.get_current_user] = _user
    app.dependency_overrides[rbac.require_owner_or_manager] = _user
    app.dependency_overrides[rbac.require_staff_or_above] = _user
    app.dependency_overrides[rbac.require_pos_enabled] = _noop
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


def _h(t, user=U1, role="STAFF", loc=None, register=None):
    h = {"x-test-business": str(t["biz"].id), "x-test-role": role, "x-test-user": str(user)}
    if loc is not None:
        h["X-Location-Id"] = str(loc.id)
    if register:
        h["X-Register-Name"] = register
    return h


async def _open(client, t, loc, user=U1, role="STAFF", float_cents=10000, register="Main", header_loc=True):
    r = await client.post("/v1/business/pos/till/open",
                          headers=_h(t, user, role, loc if header_loc else None),
                          json={"opening_float_cents": float_cents, "location_id": str(loc.id),
                                "register_name": register})
    assert r.status_code == 201, r.text
    return r.json()


def _code(r):
    return r.json()["error"]["code"]


class TestStaffServerSideBinding:
    async def test_staff_cannot_sell_at_another_location_by_changing_header(self, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=U1)
        await _open(client, aicha, aicha["summer"], user=MGR, role="MANAGER")
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, U1, loc=aicha["summer"]),
                              json=_sale(aicha))
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"
        # Body location bypass (no header at all) is refused too.
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, U1),
                              json=_sale(aicha, location_id=str(aicha["summer"].id)))
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"
        # Own location still works, with or without the header.
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, U1, loc=aicha["dubai"]), json=_sale(aicha))
        assert r.status_code == 201, r.text
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, U1), json=_sale(aicha))
        assert r.status_code == 201 and r.json()["location_id"] == str(aicha["dubai"].id), r.text

    async def test_staff_cannot_open_a_second_location_while_bound(self, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=U1)
        r = await client.post("/v1/business/pos/till/open", headers=_h(aicha, U1, loc=aicha["summer"]),
                              json={"opening_float_cents": 0, "location_id": str(aicha["summer"].id)})
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"
        r = await client.post("/v1/business/pos/till/open", headers=_h(aicha, U1),
                              json={"opening_float_cents": 0, "location_id": str(aicha["summer"].id)})
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"

    async def test_staff_cannot_cash_up_or_move_cash_on_another_locations_register(self, client, aicha):
        mine = await _open(client, aicha, aicha["dubai"], user=U1)
        other = await _open(client, aicha, aicha["summer"], user=MGR, role="MANAGER")
        spoof = _h(aicha, U1, loc=aicha["summer"])  # header lies about the location
        r = await client.post(f"/v1/business/pos/till/{other['id']}/close", headers=spoof,
                              json={"counted_cash_cents": 0})
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"
        r = await client.post(f"/v1/business/pos/till/{other['id']}/cash-movements", headers=spoof,
                              json={"kind": "CASH_OUT", "amount_cents": 500, "reason": "x"})
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"
        r = await client.post("/v1/business/pos/drawer-events", headers=spoof,
                              json={"reason": "x", "register_id": other["id"], "client_event_id": "e1"})
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"
        # Own register fine (header irrelevant), and a manager is unrestricted.
        r = await client.post(f"/v1/business/pos/till/{mine['id']}/cash-movements", headers=spoof,
                              json={"kind": "CASH_IN", "amount_cents": 500, "reason": "x"})
        assert r.status_code == 201, r.text
        r = await client.post(f"/v1/business/pos/till/{other['id']}/cash-movements",
                              headers=_h(aicha, MGR, "MANAGER", aicha["dubai"]),
                              json={"kind": "CASH_IN", "amount_cents": 500, "reason": "x"})
        assert r.status_code == 201, r.text

    async def test_staff_cannot_change_status_of_another_locations_order_via_header(self, client, aicha):
        await _open(client, aicha, aicha["summer"], user=MGR, role="MANAGER")
        order = (await client.post(
            "/v1/business/pos/orders", headers=_h(aicha, MGR, "MANAGER", aicha["summer"]),
            json=_sale(aicha, items=[], cash_tendered_cents=5000, custom_items=[
                {"name": "Platter", "unit_price_cents": 5000, "quantity": 1, "prep_instructions": "x"}]))).json()
        await _open(client, aicha, aicha["dubai"], user=U1)
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(aicha, U1, loc=aicha["summer"]), json={"status": "IN_PROGRESS"})
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"

    async def test_staff_binding_is_per_user_not_per_business(self, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=U1)
        # A different staff user may bind to the other location.
        await _open(client, aicha, aicha["summer"], user=U2)
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, U2, loc=aicha["summer"]), json=_sale(aicha))
        assert r.status_code == 201, r.text
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, U2, loc=aicha["dubai"]), json=_sale(aicha))
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH"


class TestLegacyRefundPath:
    async def _legacy_tenant(self, db):
        return await _make_tenant(db, "PLR")

    async def test_legacy_refund_stamps_refund_till_session(self, db, client):
        t = await self._legacy_tenant(db)
        try:
            h = {"x-test-business": str(t["biz"].id), "x-test-role": "MANAGER", "x-test-user": str(MGR)}
            till = (await client.post("/v1/business/pos/till/open", headers=h,
                                      json={"opening_float_cents": 0})).json()
            sale = (await client.post("/v1/business/pos/orders", headers=h, json=_sale(t))).json()
            r = await client.post(f"/v1/business/pos/orders/{sale['id']}/refund", headers=h,
                                  json={"amount_cents": 500, "reason": "x"})
            assert r.status_code == 200, r.text
            row = (await db.execute(select(Order).where(Order.id == uuid.UUID(sale["id"])))).scalar_one()
            await db.refresh(row)
            assert str(row.refund_till_session_id) == till["id"]
        finally:
            from sqlalchemy import delete
            await db.execute(delete(TillSession).where(TillSession.business_id == t["biz"].id))
            await db.commit()
            await _drop(db, t["biz"])

    async def test_unlocated_order_with_two_open_registers_is_409_not_500(self, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER", register="Main")
        # A sale with no location claim at all (old till build): unlocated order.
        h = _h(aicha, MGR, "MANAGER")
        sale = await client.post("/v1/business/pos/orders", headers=h, json=_sale(aicha))
        assert sale.status_code == 201, sale.text
        assert sale.json()["location_id"] is None
        await _open(client, aicha, aicha["summer"], user=MGR, role="MANAGER", register="Main")
        r = await client.post(f"/v1/business/pos/orders/{sale.json()['id']}/refund", headers=h,
                              json={"amount_cents": 100, "reason": "x"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text


class TestLegacyCashUpIgnoresOtherDrawerRefunds:
    async def test_refund_stamped_to_another_session_is_not_netted(self, client, aicha):
        # A legacy (no-location) session is open first; a register opens at Dubai after it.
        legacy = await client.post("/v1/business/pos/till/open", headers=_h(aicha, MGR, "MANAGER"),
                                   json={"opening_float_cents": 5000})
        assert legacy.status_code == 201 and legacy.json()["location_id"] is None, legacy.text
        loc_till = await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER")
        hm = _h(aicha, MGR, "MANAGER", aicha["dubai"])
        sale = (await client.post("/v1/business/pos/orders", headers=hm, json=_sale(aicha))).json()
        r = await client.post(f"/v1/business/pos/orders/{sale['id']}/void", headers=hm, json={"reason": "mis-ring"})
        assert r.status_code == 200, r.text  # cash left the DUBAI drawer
        closed = await client.post(f"/v1/business/pos/till/{legacy.json()['id']}/close",
                                   headers=_h(aicha, MGR, "MANAGER"), json={"counted_cash_cents": 5000})
        assert closed.status_code == 200, closed.text
        assert closed.json()["cash_refunds_cents"] == 0
        assert closed.json()["expected_cash_cents"] == 5000 and closed.json()["variance_cents"] == 0
        assert loc_till["id"] != legacy.json()["id"]


class TestCustomItemCaps:
    async def _post(self, client, t, custom, **over):
        return await client.post(
            "/v1/business/pos/orders", headers=_h(t, U1, loc=t["dubai"]),
            json=_sale(t, items=[], payment_method="CARD", cash_tendered_cents=None, custom_items=custom, **over))

    async def test_line_total_over_cap_is_422(self, client, aicha):
        await _open(client, aicha, aicha["dubai"])
        r = await self._post(client, aicha, [{"name": "x", "unit_price_cents": 5_000_000, "quantity": 999}])
        assert r.status_code == 422, r.text
        r = await self._post(client, aicha, [{"name": "x", "unit_price_cents": 4_000_000, "quantity": 6}])
        assert r.status_code == 422, r.text
        assert _code(r) == "CUSTOM_LINE_TOO_LARGE"

    async def test_line_at_cap_is_accepted(self, client, aicha):
        await _open(client, aicha, aicha["dubai"])
        r = await self._post(client, aicha, [{"name": "x", "unit_price_cents": 4_000_000, "quantity": 5}])
        assert r.status_code == 201, r.text
        assert r.json()["total_cents"] == 20_000_000

    async def test_order_total_over_cap_is_422(self, client, aicha):
        await _open(client, aicha, aicha["dubai"])
        lines = [{"name": f"x{i}", "unit_price_cents": 4_000_000, "quantity": 5} for i in range(50)]
        r = await self._post(client, aicha, lines)
        assert r.status_code == 422 and _code(r) == "ORDER_TOTAL_TOO_LARGE", r.text


class TestCashMovementIdempotency:
    async def test_same_key_different_content_is_409(self, client, aicha):
        till = await _open(client, aicha, aicha["dubai"])
        h = _h(aicha, U1, loc=aicha["dubai"])
        url = f"/v1/business/pos/till/{till['id']}/cash-movements"
        body = {"kind": "CASH_IN", "amount_cents": 500, "reason": "Float top-up", "idempotency_key": "k-1"}
        assert (await client.post(url, headers=h, json=body)).status_code == 201
        again = await client.post(url, headers=h, json=body)
        assert again.status_code == 201  # exact replay is idempotent
        for change in ({"amount_cents": 900}, {"reason": "Something else"}, {"kind": "CASH_OUT"}):
            r = await client.post(url, headers=h, json={**body, **change})
            assert r.status_code == 409 and _code(r) == "IDEMPOTENCY_KEY_REUSED", (change, r.text)
