"""
Multi-location POS core (migration 0058c) against a REAL Postgres through the
real FastAPI app.

What must hold:
* a till sale carries a location validated against the JWT's business; a
  foreign / unknown location is refused and writes nothing;
* STAFF cannot mutate another location's order; OWNER/MANAGER can;
* tenants never see or touch each other's locations, registers, stock;
* stock is deducted and restored per location, exactly once;
* custom items: priced as typed within bounds, gated per tenant, no stock;
* registers: one OPEN per (location, register), cash in/out, drawer audit,
  close with expected / counted / over-short and a summary, any staff;
* concurrent checkouts and duplicate payment keys never double-charge.
"""
from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from fastapi import Request
from sqlalchemy import func, select

from backend.app.core import rbac
from backend.app.core.rbac import AuthUser
from backend.app.db.session import get_db
from backend.app.inventory.units import to_milli
from backend.app.main import app
from shared.models.inventory import Ingredient, StockMovement
from shared.models.location import BusinessLocation
from shared.models.order import Order, OrderItem
from shared.models.recipe import Recipe, RecipeItem
from shared.models.till import TillCashMovement, TillSession
from tests.integration.test_online_ordering_realdb import (  # noqa: F401
    _drop, _make_tenant, _test_db,
)

pytestmark = pytest.mark.asyncio

STAFF_ID = uuid.UUID(int=7)


def _user_from_header(request: Request) -> AuthUser:
    biz = request.headers.get("x-test-business")
    role = request.headers.get("x-test-role", "OWNER")
    if not biz:
        from backend.app.core.errors import AppError
        raise AppError("UNAUTHORIZED", "no test user", 401)
    uid = STAFF_ID if role == "STAFF" else uuid.UUID(int=9 if role == "OWNER" else 10)
    if request.headers.get("x-test-user"):
        uid = uuid.UUID(request.headers["x-test-user"])
    return AuthUser(user_id=uid, business_id=uuid.UUID(biz), role=role, token_type="access")


async def _noop():
    return None


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _test_db
    app.dependency_overrides[rbac.get_current_user] = _user_from_header
    app.dependency_overrides[rbac.require_owner_or_manager] = _user_from_header
    app.dependency_overrides[rbac.require_staff_or_above] = _user_from_header
    app.dependency_overrides[rbac.require_pos_enabled] = _noop
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _tenant(db, label, *, custom=True, inventory=True):
    t = await _make_tenant(db, label, inventory=inventory)
    b = t["biz"]
    b.pos_custom_items_enabled = custom
    dubai = BusinessLocation(business_id=b.id, slug="dubai-souk", name="Dubai Souk", sort_order=0)
    summer = BusinessLocation(business_id=b.id, slug="summer-souk", name="Summer Souk", sort_order=1)
    db.add_all([dubai, summer])
    await db.flush()
    milk = Ingredient(business_id=b.id, name=f"Water stock {uuid.uuid4().hex[:5]}", canonical_unit="UNIT",
                      count_method="UNIT_COUNT", cost_per_canonical_micro_cents=1000)
    db.add(milk)
    await db.flush()
    rec = Recipe(business_id=b.id, menu_item_id=t["plain"].id, yield_qty=1)
    db.add(rec)
    await db.flush()
    db.add(RecipeItem(business_id=b.id, recipe_id=rec.id, ingredient_id=milk.id, quantity_milli=to_milli(1, "unit")))
    await db.commit()
    t.update(dubai=dubai, summer=summer, ing=milk)
    return t


@pytest.fixture
async def aicha(db):
    t = await _tenant(db, "PA")
    yield t
    await _drop_all(db, t)


@pytest.fixture
async def rival(db):
    t = await _tenant(db, "PB")
    yield t
    await _drop_all(db, t)


async def _drop_all(db, t):
    from sqlalchemy import delete
    bid = t["biz"].id
    await db.execute(delete(TillCashMovement).where(TillCashMovement.business_id == bid))
    await db.execute(delete(StockMovement).where(StockMovement.business_id == bid))
    await db.commit()
    await _drop(db, t["biz"])


def _h(t, role="STAFF", loc=None, register=None):
    h = {"x-test-business": str(t["biz"].id), "x-test-role": role}
    if loc is not None:
        h["X-Location-Id"] = str(loc.id)
    if register:
        h["X-Register-Name"] = register
    return h


async def _open(client, t, loc, role="STAFF", float_cents=10000, register="Main"):
    r = await client.post("/v1/business/pos/till/open", headers=_h(t, role, loc),
                          json={"opening_float_cents": float_cents, "location_id": str(loc.id),
                                "register_name": register})
    assert r.status_code == 201, r.text
    return r.json()


def _sale(t, qty=1, **over):
    body = {"items": [{"menu_item_id": str(t["plain"].id), "quantity": qty}],
            "payment_method": "CASH", "cash_tendered_cents": 1500 * qty,
            "idempotency_key": uuid.uuid4().hex}
    body.update(over)
    return body


async def _on_hand(db, t, loc):
    q = select(func.coalesce(func.sum(StockMovement.quantity_milli), 0)).where(
        StockMovement.business_id == t["biz"].id, StockMovement.ingredient_id == t["ing"].id)
    if loc is not None:
        q = q.where(StockMovement.location_id == loc.id)
    return (await db.execute(q)).scalar_one()


class TestLocationOnSales:
    async def test_sale_carries_validated_location_and_deducts_that_locations_stock(self, db, client, aicha):
        await _open(client, aicha, aicha["summer"])
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["summer"]), json=_sale(aicha, 2))
        assert r.status_code == 201, r.text
        assert r.json()["location_id"] == str(aicha["summer"].id)
        assert await _on_hand(db, aicha, aicha["summer"]) == -to_milli(2, "unit")
        assert await _on_hand(db, aicha, aicha["dubai"]) == 0
        # Stock endpoint, per location and combined.
        per = (await client.get("/v1/business/inventory/stock", headers=_h(aicha, "MANAGER"),
                                params={"location_id": str(aicha["summer"].id)})).json()
        assert [s["on_hand_milli"] for s in per if s["ingredient_id"] == str(aicha["ing"].id)] == [-2000]
        other = (await client.get("/v1/business/inventory/stock", headers=_h(aicha, "MANAGER"),
                                  params={"location_id": str(aicha["dubai"].id)})).json()
        assert [s["on_hand_milli"] for s in other if s["ingredient_id"] == str(aicha["ing"].id)] == [0]

    async def test_legacy_null_stock_belongs_to_default_location(self, db, client, aicha):
        db.add(StockMovement(business_id=aicha["biz"].id, ingredient_id=aicha["ing"].id, quantity_milli=5000,
                             movement_type="OPENING_BALANCE"))
        await db.commit()
        dubai = (await client.get("/v1/business/inventory/stock", headers=_h(aicha, "MANAGER"),
                                  params={"location_id": str(aicha["dubai"].id)})).json()
        summer = (await client.get("/v1/business/inventory/stock", headers=_h(aicha, "MANAGER"),
                                   params={"location_id": str(aicha["summer"].id)})).json()
        pick = lambda rows: [s["on_hand_milli"] for s in rows if s["ingredient_id"] == str(aicha["ing"].id)]
        assert pick(dubai) == [5000] and pick(summer) == [0]

    async def test_foreign_location_refused_and_writes_nothing(self, db, client, aicha, rival):
        await _open(client, aicha, aicha["dubai"])
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=rival["dubai"]), json=_sale(aicha))
        assert r.status_code == 404 and r.json()["error"]["code"] == "LOCATION_NOT_FOUND"
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha),
                              json=_sale(aicha, location_id=str(rival["summer"].id)))
        assert r.status_code == 404
        n = (await db.execute(select(func.count(Order.id)).where(Order.business_id == aicha["biz"].id))).scalar_one()
        assert n == 0

    async def test_body_and_header_location_must_agree(self, client, aicha):
        await _open(client, aicha, aicha["dubai"])
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["dubai"]),
                              json=_sale(aicha, location_id=str(aicha["summer"].id)))
        assert r.status_code == 403 and r.json()["error"]["code"] == "LOCATION_MISMATCH"

    async def test_sale_needs_an_open_register_at_its_own_location(self, client, aicha):
        await _open(client, aicha, aicha["dubai"])
        # STAFF is bound server-side to the location of their own register.
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["summer"]), json=_sale(aicha))
        assert r.status_code == 403 and r.json()["error"]["code"] == "LOCATION_MISMATCH"
        # A manager is unrestricted, and then needs an open register at that location.
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, "MANAGER", aicha["summer"]),
                              json=_sale(aicha))
        assert r.status_code == 409 and r.json()["error"]["code"] == "TILL_NOT_OPEN"


class TestCrossLocationMutation:
    async def _order_at(self, client, t, loc):
        await _open(client, t, loc, role="OWNER")
        r = await client.post("/v1/business/pos/orders", headers=_h(t, "OWNER", loc),
                              json=_sale(t, items=[], custom_items=[
                                  {"name": "Platter", "unit_price_cents": 5000, "quantity": 1,
                                   "prep_instructions": "extra sauce"}], cash_tendered_cents=5000))
        assert r.status_code == 201, r.text
        return r.json()

    async def test_staff_at_other_location_cannot_change_status(self, client, aicha):
        order = await self._order_at(client, aicha, aicha["summer"])
        assert order["status"] == "ACCEPTED"  # prep instructions -> kitchen
        # No register of their own yet: refused outright (final review, 2026-12-17: 409 REGISTER_REQUIRED).
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(aicha, "STAFF", aicha["dubai"]), json={"status": "IN_PROGRESS"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "REGISTER_REQUIRED"
        # Bound to Dubai Souk: Summer Souk's order is another location's.
        dubai_till = await _open(client, aicha, aicha["dubai"], register="Front")
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(aicha, "STAFF", aicha["dubai"]), json={"status": "IN_PROGRESS"})
        assert r.status_code == 403 and r.json()["error"]["code"] == "LOCATION_MISMATCH"
        assert r.json()["error"]["details"]["location_name"] == "Summer Souk"
        # No header at all is refused for STAFF too (cannot bypass by omission).
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(aicha, "STAFF"), json={"status": "IN_PROGRESS"})
        assert r.status_code == 403
        # Own location (the staff user has their own register there): allowed. They end the Dubai
        # register first (a bound STAFF user cannot open at a second location).
        r = await client.post(f"/v1/business/pos/till/{dubai_till['id']}/close", headers=_h(aicha, "STAFF", aicha["dubai"]),
                              json={"counted_cash_cents": 10000})
        assert r.status_code == 200, r.text
        # Manager elsewhere: allowed.
        await _open(client, aicha, aicha["summer"], register="Front")
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(aicha, "STAFF", aicha["summer"]), json={"status": "IN_PROGRESS"})
        assert r.status_code == 200, r.text
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(aicha, "MANAGER", aicha["dubai"]), json={"status": "READY"})
        assert r.status_code == 200, r.text

    async def test_other_tenant_cannot_see_or_touch(self, client, aicha, rival):
        order = await self._order_at(client, aicha, aicha["dubai"])
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(rival, "OWNER", rival["dubai"]), json={"status": "IN_PROGRESS"})
        assert r.status_code == 404
        locs = (await client.get("/v1/business/locations", headers=_h(rival))).json()
        assert {l["id"] for l in locs} == {str(rival["dubai"].id), str(rival["summer"].id)}
        r = await client.patch(f"/v1/business/locations/{aicha['dubai'].id}", headers=_h(rival, "OWNER"),
                               json={"online_paused": True})
        assert r.status_code == 404
        rows = (await client.get("/v1/business/orders", headers=_h(rival, "OWNER"),
                                 params={"location_id": str(aicha["dubai"].id)})).json()
        assert rows["data"] == []
        sess = (await client.get("/v1/business/pos/till/sessions", headers=_h(rival, "OWNER"))).json()
        assert sess == []


class TestCustomItems:
    async def test_custom_line_recorded_no_stock_and_in_cashup(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"])
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["dubai"]), json=_sale(
            aicha, cash_tendered_cents=1500 + 2 * 4250,
            custom_items=[{"name": " Gift box ", "description": "Wrapped", "unit_price_cents": 4250,
                           "quantity": 2}]))
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["total_cents"] == 1500 + 8500
        custom = [i for i in body["items"] if i["is_custom"]]
        assert custom and custom[0]["name_snapshot"] == "Gift box" and custom[0]["custom_description"] == "Wrapped"
        row = (await db.execute(select(OrderItem).where(OrderItem.is_custom.is_(True),
                                                         OrderItem.business_id == aicha["biz"].id))).scalar_one()
        assert row.menu_item_id is None and row.is_ad_hoc_price and row.custom_created_by_user_id == STAFF_ID
        # Only the catalogue Water deducted stock.
        assert await _on_hand(db, aicha, aicha["dubai"]) == -1000
        closed = (await client.post(f"/v1/business/pos/till/{till['id']}/close", headers=_h(aicha, loc=aicha["dubai"]),
                                    json={"counted_cash_cents": 10000 + 10000})).json()
        assert closed["closing_summary"]["custom_line_count"] == 1
        assert closed["expected_cash_cents"] == 20000 and closed["variance_cents"] == 0

    @pytest.mark.parametrize("bad", [
        {"name": "x", "unit_price_cents": 0, "quantity": 1},
        {"name": "x", "unit_price_cents": 5_000_001, "quantity": 1},
        {"name": "x", "unit_price_cents": 100, "quantity": 0},
        {"name": "x", "unit_price_cents": 100, "quantity": 1.5},
        {"name": "   ", "unit_price_cents": 100, "quantity": 1},
    ])
    async def test_invalid_custom_lines_refused(self, client, aicha, bad):
        await _open(client, aicha, aicha["dubai"])
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["dubai"]),
                              json=_sale(aicha, items=[], custom_items=[bad], cash_tendered_cents=10_000_000))
        assert r.status_code == 422, r.text

    async def test_custom_items_off_by_default(self, db, client):
        t = await _tenant(db, "PC", custom=False)
        try:
            await _open(client, t, t["dubai"])
            r = await client.post("/v1/business/pos/orders", headers=_h(t, loc=t["dubai"]), json=_sale(
                t, items=[], custom_items=[{"name": "x", "unit_price_cents": 100, "quantity": 1}]))
            assert r.status_code == 409 and r.json()["error"]["code"] == "CUSTOM_ITEMS_NOT_ENABLED"
            s = (await client.get("/v1/business/pos/settings", headers=_h(t))).json()
            assert s["custom_items_enabled"] is False
        finally:
            await _drop_all(db, t)

    async def test_catalogue_price_still_server_side(self, client, aicha):
        await _open(client, aicha, aicha["dubai"])
        body = _sale(aicha)
        body["items"][0]["unit_price_cents"] = 1  # ignored / rejected, never trusted
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["dubai"]), json=body)
        assert r.status_code in (201, 422)
        if r.status_code == 201:
            assert r.json()["total_cents"] == 1500


class TestRegisters:
    async def test_one_open_per_register_two_registers_per_location(self, client, aicha):
        await _open(client, aicha, aicha["dubai"], register="Main")
        r = await client.post("/v1/business/pos/till/open", headers=_h(aicha, loc=aicha["dubai"]),
                              json={"opening_float_cents": 0, "location_id": str(aicha["dubai"].id),
                                    "register_name": "Main"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "TILL_ALREADY_OPEN"
        await _open(client, aicha, aicha["dubai"], register="Front")
        await _open(client, aicha, aicha["summer"], role="MANAGER", register="Main")
        # Two open at Dubai: a sale must name its register.
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["dubai"]), json=_sale(aicha))
        assert r.status_code == 409 and r.json()["error"]["code"] == "REGISTER_REQUIRED"
        r = await client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["dubai"], register="Front"),
                              json=_sale(aicha))
        assert r.status_code == 201

    async def test_concurrent_open_same_register_one_wins(self, client, aicha):
        body = {"opening_float_cents": 0, "location_id": str(aicha["dubai"].id), "register_name": "Main"}
        rs = await asyncio.gather(*[client.post("/v1/business/pos/till/open", headers=_h(aicha, loc=aicha["dubai"]),
                                                json=body) for _ in range(4)])
        assert sorted(r.status_code for r in rs) == [201, 409, 409, 409]

    async def test_full_cycle_cash_in_out_drawer_refund_close(self, db, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], float_cents=20000)
        h = _h(aicha, loc=aicha["dubai"])
        sale = (await client.post("/v1/business/pos/orders", headers=h, json=_sale(aicha, 2))).json()
        card = await client.post("/v1/business/pos/orders", headers=h,
                                 json=_sale(aicha, payment_method="CARD", cash_tendered_cents=None))
        assert card.status_code == 201, card.text
        key = uuid.uuid4().hex
        for _ in range(2):  # idempotent
            r = await client.post(f"/v1/business/pos/till/{till['id']}/cash-movements", headers=h,
                                  json={"kind": "CASH_IN", "amount_cents": 5000, "reason": "Change top-up",
                                        "idempotency_key": key})
            assert r.status_code == 201
        r = await client.post(f"/v1/business/pos/till/{till['id']}/cash-movements", headers=h,
                              json={"kind": "CASH_OUT", "amount_cents": 2000, "reason": "Ice"})
        assert r.status_code == 201
        r = await client.post("/v1/business/pos/drawer-events", headers=h,
                              json={"reason": "Give change", "location_id": str(aicha["dubai"].id),
                                    "client_event_id": "evt-1"})
        assert r.status_code == 201 and r.json()["kind"] == "DRAWER_OPEN"
        r = await client.post("/v1/business/pos/drawer-events", headers=h,
                              json={"reason": "Give change", "location_id": str(aicha["dubai"].id),
                                    "client_event_id": "evt-1"})
        assert r.status_code == 201  # retry recorded once
        # Manager refunds the cash sale at this location (stock restored once).
        rr = await client.post(f"/v1/business/pos/orders/{sale['id']}/void",
                               headers=_h(aicha, "MANAGER", aicha["dubai"]), json={"reason": "mis-ring"})
        assert rr.status_code == 200, rr.text
        assert await _on_hand(db, aicha, aicha["dubai"]) == -1000  # card sale's 1 unit remains
        rr2 = await client.post(f"/v1/business/pos/orders/{sale['id']}/void",
                                headers=_h(aicha, "MANAGER", aicha["dubai"]), json={"reason": "again"})
        assert rr2.status_code == 422
        assert await _on_hand(db, aicha, aicha["dubai"]) == -1000
        moves = (await client.get(f"/v1/business/pos/till/{till['id']}/cash-movements", headers=h)).json()
        assert [m["kind"] for m in moves] == ["CASH_IN", "CASH_OUT", "DRAWER_OPEN"]
        # Expected = 20000 float + 3000 cash sale + 5000 in - 2000 out - 3000 refund = 23000.
        closed = await client.post(f"/v1/business/pos/till/{till['id']}/close", headers=h,
                                   json={"counted_cash_cents": 22500, "notes": "R5 short"})
        assert closed.status_code == 200, closed.text  # STAFF may close a location register
        c = closed.json()
        assert c["expected_cash_cents"] == 23000 and c["variance_cents"] == -500
        s = c["closing_summary"]
        assert (s["cash_sales_cents"], s["card_sales_cents"], s["cash_refunds_cents"], s["cash_in_cents"],
                s["cash_out_cents"], s["drawer_opens"], s["order_count"]) == (3000, 1500, 3000, 5000, 2000, 1, 2)
        assert c["notes"] == "R5 short" and c["location_name"] == "Dubai Souk"
        again = await client.post(f"/v1/business/pos/till/{till['id']}/close", headers=h,
                                  json={"counted_cash_cents": 1})
        assert again.status_code == 422
        hist = (await client.get("/v1/business/pos/till/sessions", headers=_h(aicha, "MANAGER"),
                                 params={"location_id": str(aicha["dubai"].id)})).json()
        assert len(hist) == 1 and hist[0]["variance_cents"] == -500 and hist[0]["register_name"] == "Main"

    async def test_staff_cannot_close_another_locations_register(self, client, aicha):
        till = await _open(client, aicha, aicha["summer"], role="MANAGER")
        await _open(client, aicha, aicha["dubai"])  # the staff user's own register
        r = await client.post(f"/v1/business/pos/till/{till['id']}/close", headers=_h(aicha, loc=aicha["dubai"]),
                              json={"counted_cash_cents": 0})
        assert r.status_code == 403


class TestConcurrencyAndDuplicates:
    async def test_duplicate_payment_key_is_one_sale_one_deduction(self, db, client, aicha):
        await _open(client, aicha, aicha["dubai"])
        body = _sale(aicha)
        rs = await asyncio.gather(*[client.post("/v1/business/pos/orders", headers=_h(aicha, loc=aicha["dubai"]),
                                                json=body) for _ in range(5)])
        assert all(r.status_code in (200, 201) for r in rs), [r.text for r in rs]
        assert len({r.json()["id"] for r in rs}) == 1
        assert await _on_hand(db, aicha, aicha["dubai"]) == -1000

    async def test_concurrent_orders_at_both_locations(self, db, client, aicha):
        await _open(client, aicha, aicha["dubai"], role="MANAGER")
        await _open(client, aicha, aicha["summer"], role="MANAGER")
        calls = [client.post("/v1/business/pos/orders", headers=_h(aicha, "MANAGER", loc), json=_sale(aicha))
                 for loc in [aicha["dubai"], aicha["summer"]] * 4]
        rs = await asyncio.gather(*calls)
        assert all(r.status_code == 201 for r in rs), [r.text for r in rs]
        assert len({r.json()["order_number"] for r in rs}) == 8
        assert await _on_hand(db, aicha, aicha["dubai"]) == -4000
        assert await _on_hand(db, aicha, aicha["summer"]) == -4000
        per_loc = (await client.get("/v1/business/analytics/locations", headers=_h(aicha, "OWNER"))).json()
        got = {p["location_name"]: p["in_person_orders"] for p in per_loc}
        assert got == {"Dubai Souk": 4, "Summer Souk": 4}

    async def test_cancel_restores_once_at_the_orders_location(self, db, client, aicha):
        await _open(client, aicha, aicha["summer"], role="MANAGER")
        db_order = await client.post("/v1/business/pos/orders", headers=_h(aicha, "MANAGER", aicha["summer"]),
                                     json=_sale(aicha, custom_items=[{"name": "Prep", "unit_price_cents": 100,
                                                                       "quantity": 1, "prep_instructions": "x"}],
                                                cash_tendered_cents=1600))
        oid = db_order.json()["id"]
        rs = await asyncio.gather(*[client.post(f"/v1/business/orders/{oid}/status",
                                                headers=_h(aicha, "MANAGER", aicha["summer"]),
                                                json={"status": "CANCELLED", "reason": "test"}) for _ in range(3)])
        assert sorted(r.status_code for r in rs)[0] == 200
        assert await _on_hand(db, aicha, aicha["summer"]) == 0
        n = (await db.execute(select(func.count(StockMovement.id)).where(
            StockMovement.business_id == aicha["biz"].id, StockMovement.movement_type == "SALE_REVERSAL"))).scalar_one()
        assert n == 1


class TestLegacyTenantUnchanged:
    async def test_no_locations_tenant_keeps_single_till(self, db, client):
        t = await _make_tenant(db, "PL")
        try:
            h = {"x-test-business": str(t["biz"].id), "x-test-role": "STAFF"}
            r = await client.post("/v1/business/pos/till/open", headers=h, json={"opening_float_cents": 0})
            assert r.status_code == 201 and r.json()["location_id"] is None
            r = await client.post("/v1/business/pos/till/open", headers=h, json={"opening_float_cents": 0})
            assert r.status_code == 409
            till = (await client.get("/v1/business/pos/till/current", headers=h)).json()
            r = await client.post(f"/v1/business/pos/till/{till['id']}/close", headers=h,
                                  json={"counted_cash_cents": 0})
            assert r.status_code == 403  # manager sign-off still required here
            r = await client.post(f"/v1/business/pos/till/{till['id']}/cash-movements", headers=h,
                                  json={"kind": "CASH_IN", "amount_cents": 1, "reason": "x"})
            assert r.status_code == 409
            assert (await client.get("/v1/business/locations", headers=h)).json() == []
        finally:
            from sqlalchemy import delete
            await db.execute(delete(TillSession).where(TillSession.business_id == t["biz"].id))
            await db.commit()
            await _drop(db, t["biz"])
