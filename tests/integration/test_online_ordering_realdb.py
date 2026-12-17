"""
Public online ordering (routes_online_ordering.py) against a REAL Postgres,
driven over HTTP through the real FastAPI app (httpx ASGITransport), so
routing, validation, the limiter decorators and the JSON contract are all
exercised. Only two things are substituted: get_db is pointed at the test
database, and the two business-plane role dependencies return a fixed
AuthUser chosen by a test header (JWT verification itself is covered by the
existing auth tests and is not what this file is about).

    TEST_DATABASE_URL=... TEST_REDIS_URL=... REDIS_URL=<same redis, non-zero db> \
    python -m pytest tests/integration/test_online_ordering_realdb.py -q
"""
from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from fastapi import Request
from sqlalchemy import delete, func, select

from backend.app.core import rbac
from backend.app.core.rbac import AuthUser
from backend.app.core.ratelimit import limiter
from backend.app.db.session import get_db
from backend.app.inventory.ledger import stock_on_hand
from backend.app.inventory.units import to_milli
from backend.app.main import app
from backend.app.api.v1.routes_orders import list_orders, update_order_status, update_payment_status
from shared.models.audit import AuditEvent
from shared.models.business import Business
from shared.models.inventory import Ingredient, StockMovement
from shared.models.menu import MenuAddOn, MenuCategory, MenuItem
from shared.models.online_ordering import OnlineOrder
from shared.models.order import Order
from shared.models.recipe import Recipe, RecipeItem
from shared.pricing.engine import SelectedAddOn, SelectedOption, calculate_line_item
from shared.utils import generate_business_code
from tests.integration._db import get_session_factory

ALWAYS_OPEN = None  # business_hours None => always open


# ── app wiring ───────────────────────────────────────────────────────────────

async def _test_db():
    async with get_session_factory()() as s:
        yield s


def _user_from_header(request: Request) -> AuthUser:
    biz = request.headers.get("x-test-business")
    role = request.headers.get("x-test-role", "OWNER")
    if not biz:
        from backend.app.core.errors import AppError
        raise AppError("UNAUTHORIZED", "no test user", 401)
    return AuthUser(user_id=uuid.UUID(int=1), business_id=uuid.UUID(biz), role=role, token_type="access")


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _test_db
    app.dependency_overrides[rbac.require_owner_or_manager] = _user_from_header
    app.dependency_overrides[rbac.require_staff_or_above] = _user_from_header
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


def _mgr(b: Business) -> dict:
    return {"x-test-business": str(b.id), "x-test-role": "MANAGER"}


def _staff_user(b: Business) -> AuthUser:
    return AuthUser(user_id=uuid.uuid4(), business_id=b.id, role="STAFF", token_type="access")


# ── catalogue fixtures ───────────────────────────────────────────────────────

SIZE_GROUP = {
    "id": "cup_size", "name": "Size", "required": True, "min_selections": 1, "max_selections": 1,
    "sort_order": 0, "is_enabled": True,
    "options": [
        {"id": "M", "name": "M", "price_delta_cents": 0, "sort_order": 0, "is_enabled": True},
        {"id": "L", "name": "L", "price_delta_cents": 1000, "sort_order": 1, "is_enabled": True},
        {"id": "XL", "name": "XL (retired)", "price_delta_cents": 2000, "sort_order": 2, "is_enabled": False},
    ],
}
SUGAR_GROUP = {
    "id": "sugar", "name": "Sugar", "required": False, "min_selections": 0, "max_selections": 1,
    "sort_order": 1, "is_enabled": False,
    "options": [{"id": "s0", "name": "0%", "price_delta_cents": 0, "sort_order": 0, "is_enabled": True}],
}


async def _make_tenant(db, label: str, *, enabled=True, inventory=False) -> dict:
    u = uuid.uuid4().hex[:8]
    b = Business(name=f"OO {label} {u}", slug=f"oo-{label.lower()}-{u}", business_code=generate_business_code(),
                 currency="ZAR", timezone="Africa/Johannesburg", online_ordering_enabled=enabled,
                 inventory_enabled=inventory)
    db.add(b)
    await db.flush()
    cat = MenuCategory(business_id=b.id, name="Teas", sort_order=0)
    hidden_cat = MenuCategory(business_id=b.id, name="Hidden", sort_order=1, is_active=False)
    db.add_all([cat, hidden_cat])
    await db.flush()
    boba = MenuAddOn(business_id=b.id, name="Boba", price_cents=600)
    jelly_off = MenuAddOn(business_id=b.id, name="Jelly (off)", price_cents=500, is_active=False)
    db.add_all([boba, jelly_off])
    await db.flush()
    tea = MenuItem(business_id=b.id, category_id=cat.id, name="Milk Tea", description="Classic",
                   price_cents=3500, currency="ZAR", options_json={"option_groups": [SIZE_GROUP, SUGAR_GROUP],
                                                                     "removable_ingredients": []})
    tea.add_ons = [boba, jelly_off]
    plain = MenuItem(business_id=b.id, category_id=cat.id, name="Water", price_cents=1500, currency="ZAR")
    off = MenuItem(business_id=b.id, category_id=cat.id, name="Old Drink", price_cents=999, currency="ZAR",
                   is_active=False)
    in_hidden = MenuItem(business_id=b.id, category_id=hidden_cat.id, name="Secret", price_cents=100, currency="ZAR")
    db.add_all([tea, plain, off, in_hidden])
    await db.commit()
    return dict(biz=b, tea=tea, plain=plain, off=off, boba=boba, jelly_off=jelly_off, in_hidden=in_hidden)


async def _drop(db, b: Business):
    await db.execute(delete(AuditEvent).where(AuditEvent.business_id == b.id))
    await db.execute(delete(Business).where(Business.id == b.id))
    await db.commit()


@pytest.fixture
async def shop(db):
    t = await _make_tenant(db, "A")
    yield t
    await _drop(db, t["biz"])


@pytest.fixture
async def other(db):
    t = await _make_tenant(db, "B")
    yield t
    await _drop(db, t["biz"])


def _order_body(t, **over) -> dict:
    body = {
        "idempotency_key": uuid.uuid4().hex,
        "customer_name": "Thandi Mokoena",
        "customer_phone": "082 555 0101",
        "payment_method": "CASH",
        "items": [{"menu_item_id": str(t["tea"].id), "quantity": 1,
                   "selected_option_ids": {"cup_size": "L"}, "add_on_ids": [str(t["boba"].id)],
                   "special_instructions": "less ice"}],
        "special_instructions": "Collecting at 3pm",
    }
    body.update(over)
    return body


async def _count_orders(db, b) -> int:
    return (await db.execute(select(func.count(Order.id)).where(Order.business_id == b.id))).scalar_one()


# ── tests ────────────────────────────────────────────────────────────────────

class TestDefaultOffAndSettings:
    async def test_new_business_is_off_by_default_and_storefront_404(self, db, client):
        t = await _make_tenant(db, "Off", enabled=False)
        try:
            fresh = Business(name="Fresh", slug=f"fresh-{uuid.uuid4().hex[:8]}", business_code=generate_business_code())
            db.add(fresh)
            await db.commit()
            await db.refresh(fresh)
            assert fresh.online_ordering_enabled is False
            assert fresh.online_ordering_payment_methods == ["CASH", "CARD"]
            assert fresh.online_ordering_prep_minutes == 15
            await _drop(db, fresh)

            r = await client.get(f"/v1/online/{t['biz'].slug}/menu")
            assert r.status_code == 404
            r = await client.post(f"/v1/online/{t['biz'].slug}/orders", json=_order_body(t))
            assert r.status_code == 404, r.text
            # Unknown slug gets the identical answer (no existence oracle).
            r2 = await client.get("/v1/online/no-such-store-xyz/menu")
            assert r2.status_code == 404 and r2.json()["error"]["code"] == r.json()["error"]["code"]
        finally:
            await _drop(db, t["biz"])

    async def test_manager_controls_round_trip_and_audit(self, db, client, shop):
        b = shop["biz"]
        r = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b), json={
            "enabled": True, "paused": True, "prep_minutes": 25, "payment_methods": ["CASH"],
            "hours": {"mon": {"open": "08:00", "close": "17:00"}, "sun": None},
        })
        assert r.status_code == 200, r.text
        s = r.json()
        assert s["enabled"] and s["paused"] and s["prep_minutes"] == 25 and s["payment_methods"] == ["CASH"]
        assert s["hours"]["mon"] == {"open": "08:00", "close": "17:00"} and s["hours"]["sun"] is None
        assert s["uses_business_hours"] is False
        assert s["public_url"].endswith("/" + b.slug)
        r = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b),
                               json={"use_business_hours": True, "paused": False})
        assert r.json()["uses_business_hours"] is True and r.json()["paused"] is False
        audits = (await db.execute(select(func.count(AuditEvent.id)).where(
            AuditEvent.business_id == b.id, AuditEvent.action == "online_ordering.settings_updated"))).scalar_one()
        assert audits == 2
        # validation
        assert (await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b),
                                   json={"prep_minutes": 0})).status_code == 422
        assert (await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b),
                                   json={"payment_methods": ["BITCOIN"]})).status_code == 422
        assert (await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b),
                                   json={"slug": "Bad Slug!"})).status_code == 422

    async def test_slug_not_manager_editable(self, client, shop, other):
        # A freed slug could be claimed by another tenant and capture printed QR codes.
        r = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(shop["biz"]),
                               json={"slug": f"oo-renamed-{uuid.uuid4().hex[:6]}"})
        assert r.status_code == 422
        s = (await client.get("/v1/business/online-ordering/settings", headers=_mgr(shop["biz"]))).json()
        assert s["slug"] == shop["biz"].slug

    async def test_tracking_hides_item_notes_and_control_chars_stripped(self, db, client, shop):
        body = _order_body(shop, customer_name="Th\u202eandi\u200b Mokoena")
        body["items"][0]["special_instructions"] = "nut allergy"
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        t = (await client.get(f"/v1/online/track/{r.json()['tracking_token']}")).text
        assert "nut allergy" not in t
        order = (await db.execute(select(Order).where(Order.business_id == shop["biz"].id))).scalar_one()
        assert order.customer_name == "Thandi Mokoena"
        body2 = _order_body(shop)
        body2["items"][0]["selected_option_ids"] = {f"g{i}": "x" for i in range(25)}
        assert (await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body2)).status_code == 422

    def test_tracking_token_redacted_from_access_logs(self):
        from backend.app.core.middleware import _mask_string
        tok = "LtiM2W44scfiou1JRV25rS7weJujSZxEYeadp7FcrGo"
        assert tok not in _mask_string(f'"GET /v1/online/track/{tok} HTTP/1.1" 200')

    async def test_staff_role_cannot_use_manager_settings(self, client, shop):
        # The real dependency (no override) must reject; prove by removing the override.
        app.dependency_overrides.pop(rbac.require_owner_or_manager)
        r = await client.get("/v1/business/online-ordering/settings")
        assert r.status_code in (401, 403)

    async def test_qr_png_svg(self, client, shop):
        import segno
        b = shop["biz"]
        png = await client.get("/v1/business/online-ordering/qr.png", headers=_mgr(b))
        assert png.status_code == 200 and png.headers["content-type"] == "image/png"
        assert png.content[:8] == b"\x89PNG\r\n\x1a\n"
        svg = await client.get("/v1/business/online-ordering/qr.svg", headers=_mgr(b))
        assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
        assert b"<svg" in svg.content
        settings = (await client.get("/v1/business/online-ordering/settings", headers=_mgr(b))).json()
        # The QR encodes exactly the public link the manager sees.
        expected = segno.make(settings["public_url"], error="m")
        import io
        buf = io.BytesIO()
        expected.save(buf, kind="svg", scale=10, border=4, xmldecl=False, svgns=True)
        assert buf.getvalue() == svg.content


class TestMenu:
    async def test_menu_shows_only_active_and_enabled(self, client, shop):
        r = await client.get(f"/v1/online/{shop['biz'].slug}/menu")
        assert r.status_code == 200
        m = r.json()
        names = {i["name"] for i in m["items"]}
        assert names == {"Milk Tea", "Water"}  # inactive item + item in inactive category hidden
        assert [c["name"] for c in m["categories"]] == ["Teas"]
        tea = next(i for i in m["items"] if i["name"] == "Milk Tea")
        assert [g["id"] for g in tea["option_groups"]] == ["cup_size"]  # disabled group hidden
        assert [o["id"] for o in tea["option_groups"][0]["options"]] == ["M", "L"]  # disabled option hidden
        assert [a["name"] for a in tea["add_ons"]] == ["Boba"]
        assert m["status"] == {"accepting_orders": True, "reason": "OPEN"}
        assert m["payment_methods"] == ["CASH", "CARD"]
        # No internal fields leak.
        body = r.text
        for leaked in ("business_id", "is_enabled", "inventory_item_id", "cost"):
            assert leaked not in body


class TestCheckoutPricingAndValidation:
    async def test_server_price_equals_engine_and_tamper_ignored(self, db, client, shop):
        expected = calculate_line_item(
            base_price_cents=3500, quantity=2,
            selected_options=[SelectedOption(group_id="cup_size", group_name="Size", option_id="L",
                                             option_name="L", price_delta_cents=1000)],
            add_ons=[SelectedAddOn(add_on_id=str(shop["boba"].id), name="Boba", price_cents=600, quantity=1)],
        ).line_total_cents
        assert expected == 2 * (3500 + 1000 + 600)
        body = _order_body(shop)
        body["items"][0].update(quantity=2, price_cents=1, unit_price_cents=1, line_total_cents=2)
        body["total_cents"] = 2
        body["business_id"] = str(uuid.uuid4())
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["total_cents"] == expected
        assert out["payment_status"] == "UNPAID" and out["status"] == "NEW" and out["status_label"] == "Received"
        order = (await db.execute(select(Order).where(Order.business_id == shop["biz"].id))).scalar_one()
        assert order.source == "WEB" and order.total_cents == expected and order.payment_required is False
        assert order.paid_at is None

    async def test_expected_total_mismatch_refused_and_nothing_written(self, db, client, shop):
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                              json=_order_body(shop, expected_total_cents=100))
        assert r.status_code == 409 and r.json()["error"]["code"] == "PRICE_CHANGED"
        assert r.json()["error"]["details"]["current_total_cents"] == 5100
        assert await _count_orders(db, shop["biz"]) == 0
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                              json=_order_body(shop, expected_total_cents=5100))
        assert r.status_code == 201

    @pytest.mark.parametrize("mutate,code", [
        (lambda t, b: b["items"][0].update(menu_item_id=str(t["off"].id), selected_option_ids={}, add_on_ids=[]), 422),
        (lambda t, b: b["items"][0].update(add_on_ids=[str(t["jelly_off"].id)]), 422),
        (lambda t, b: b["items"][0].update(selected_option_ids={"cup_size": "XL"}), 422),
        (lambda t, b: b["items"][0].update(selected_option_ids={}), 422),  # required size missing
        (lambda t, b: b["items"][0].update(selected_option_ids={"cup_size": "L", "sugar": "s0"}), 422),
        (lambda t, b: b["items"][0].update(quantity=0), 422),
        (lambda t, b: b.update(customer_name="   "), 422),
        (lambda t, b: b.update(customer_phone="call me"), 422),
        (lambda t, b: b.update(payment_method="ONLINE"), 422),
        (lambda t, b: b.update(items=[]), 422),
    ])
    async def test_invalid_orders_rejected(self, db, client, shop, mutate, code):
        body = _order_body(shop)
        mutate(shop, body)
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        assert r.status_code == code, r.text
        assert await _count_orders(db, shop["biz"]) == 0

    async def test_phone_optional(self, client, shop):
        body = _order_body(shop)
        body.pop("customer_phone")
        assert (await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)).status_code == 201

    async def test_honeypot(self, db, client, shop):
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop, website="http://spam"))
        assert r.status_code == 400 and await _count_orders(db, shop["biz"]) == 0

    async def test_paused_closed_and_method_not_offered(self, db, client, shop):
        b = shop["biz"]
        await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b), json={"paused": True})
        r = await client.post(f"/v1/online/{b.slug}/orders", json=_order_body(shop))
        assert r.status_code == 409 and r.json()["error"]["details"]["reason"] == "PAUSED"
        m = (await client.get(f"/v1/online/{b.slug}/menu")).json()
        assert m["status"]["reason"] == "PAUSED" and m["items"]  # menu still browsable
        closed = {d: None for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
        await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b),
                           json={"paused": False, "hours": closed})
        r = await client.post(f"/v1/online/{b.slug}/orders", json=_order_body(shop))
        assert r.status_code == 409 and r.json()["error"]["details"]["reason"] == "CLOSED"
        await client.patch("/v1/business/online-ordering/settings", headers=_mgr(b),
                           json={"use_business_hours": True, "payment_methods": ["CASH"]})
        r = await client.post(f"/v1/online/{b.slug}/orders", json=_order_body(shop, payment_method="CARD"))
        assert r.status_code == 422 and r.json()["error"]["code"] == "PAYMENT_METHOD_NOT_AVAILABLE"
        assert await _count_orders(db, b) == 0


class TestIdempotency:
    async def test_same_key_replays_same_order(self, db, client, shop):
        body = _order_body(shop)
        r1 = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        r2 = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        assert r1.status_code == 201 and r2.status_code == 201
        assert r1.json()["order_number"] == r2.json()["order_number"]
        assert r1.json()["tracking_token"] == r2.json()["tracking_token"]
        assert r2.json()["replayed"] is True
        assert await _count_orders(db, shop["biz"]) == 1

    async def test_same_key_different_body_conflicts(self, db, client, shop):
        body = _order_body(shop)
        assert (await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)).status_code == 201
        body["customer_name"] = "Someone Else"
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert await _count_orders(db, shop["biz"]) == 1

    async def test_concurrent_double_submit_creates_one_order(self, db, client, shop):
        body = _order_body(shop)
        rs = await asyncio.gather(*[client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body) for _ in range(5)])
        assert all(r.status_code == 201 for r in rs), [r.text for r in rs]
        assert len({r.json()["order_number"] for r in rs}) == 1
        assert await _count_orders(db, shop["biz"]) == 1


class TestTenantIsolation:
    async def test_cannot_order_other_tenants_items_via_own_slug(self, db, client, shop, other):
        body = _order_body(other)  # B's item/add-on ids
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        assert r.status_code in (404, 422)
        assert await _count_orders(db, shop["biz"]) == 0 and await _count_orders(db, other["biz"]) == 0

    async def test_menu_and_tracking_and_manager_views_are_tenant_scoped(self, db, client, shop, other):
        ra = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop))
        token_a = ra.json()["tracking_token"]
        ma = (await client.get(f"/v1/online/{shop['biz'].slug}/menu")).json()
        mb = (await client.get(f"/v1/online/{other['biz'].slug}/menu")).json()
        assert {i["id"] for i in ma["items"]}.isdisjoint({i["id"] for i in mb["items"]})
        tr = (await client.get(f"/v1/online/track/{token_a}")).json()
        assert tr["business_slug"] == shop["biz"].slug
        # B's manager sees none of A's orders, and B's summary counts none of them.
        rows = await list_orders(status=None, live=False, source="WEB", cursor=None, limit=25,
                                 user=_staff_user(other["biz"]), db=db)
        assert rows.data == []
        s = (await client.get("/v1/business/online-ordering/summary", headers=_mgr(other["biz"]))).json()
        assert s["online_orders"] == 0
        # Same idempotency key in two tenants = two independent orders.
        key = uuid.uuid4().hex
        r1 = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop, idempotency_key=key))
        r2 = await client.post(f"/v1/online/{other['biz'].slug}/orders", json=_order_body(other, idempotency_key=key))
        assert r1.status_code == r2.status_code == 201 and r2.json()["replayed"] is False


class TestTracking:
    async def test_token_secrecy_and_minimal_pii(self, db, client, shop):
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop))
        token = r.json()["tracking_token"]
        assert len(token) >= 43  # 32 random bytes, url-safe
        t = await client.get(f"/v1/online/track/{token}")
        assert t.status_code == 200 and t.headers["cache-control"] == "private, no-store"
        j = t.json()
        assert j["customer_first_name"] == "Thandi"
        assert "082" not in t.text and "Mokoena" not in t.text and "phone" not in t.text
        assert "id" not in j and "order_id" not in t.text
        for bad in (token[:-1] + ("A" if token[-1] != "A" else "B"), "x" * 43, "short", r.json()["order_number"]):
            assert (await client.get(f"/v1/online/track/{bad}")).status_code == 404
        # Token is not exposed to staff in the ordinary order response.
        order = (await db.execute(select(Order).where(Order.business_id == shop["biz"].id))).scalar_one()
        staff_view = await list_orders(status=None, live=False, source=None, cursor=None, limit=25,
                                       user=_staff_user(shop["biz"]), db=db)
        assert token not in staff_view.model_dump_json()
        assert order.idempotency_key.startswith("web:")


class TestPosLifecycleInventory:
    async def test_full_lifecycle_payment_separate_from_prep(self, db, client, shop):
        from backend.app.api.v1.routes_orders import PaymentUpdateRequest, StatusUpdateRequest
        b = shop["biz"]
        r = await client.post(f"/v1/online/{b.slug}/orders", json=_order_body(shop, payment_method="CARD"))
        token = r.json()["tracking_token"]
        staff = _staff_user(b)
        live = await list_orders(status=None, live=True, source=None, cursor=None, limit=25, user=staff, db=db)
        web = [o for o in live.data if o.source == "WEB"]
        assert len(web) == 1 and web[0].customer_name == "Thandi Mokoena" and web[0].special_instructions
        oid = web[0].id
        seen = []
        for st in ("ACCEPTED", "IN_PROGRESS", "READY"):
            await update_order_status(order_id=oid, body=StatusUpdateRequest(status=st), user=staff, db=db)
            j = (await client.get(f"/v1/online/track/{token}")).json()
            seen.append((j["status_label"], j["payment_label"]))
        assert seen == [("Accepted", "Pay at collection"), ("Preparing", "Pay at collection"),
                        ("Ready", "Pay at collection")]
        await update_payment_status(order_id=oid, body=PaymentUpdateRequest(payment_status="PAID", payment_method="CARD"),
                                    user=staff, db=db)
        j = (await client.get(f"/v1/online/track/{token}")).json()
        assert (j["status_label"], j["payment_label"]) == ("Ready", "Paid")
        await update_order_status(order_id=oid, body=StatusUpdateRequest(status="COLLECTED"), user=staff, db=db)
        j = (await client.get(f"/v1/online/track/{token}")).json()
        assert j["status_label"] == "Completed" and j["payment_status"] == "PAID"
        s = (await client.get("/v1/business/online-ordering/summary", headers=_mgr(b))).json()
        assert s["online_orders"] == 1 and s["online_sales_cents"] == 5100 and s["total_sales_cents"] == 5100

    async def test_cancel_shows_cancelled_and_excluded_from_sales(self, db, client, shop):
        from backend.app.api.v1.routes_orders import StatusUpdateRequest
        b = shop["biz"]
        r = await client.post(f"/v1/online/{b.slug}/orders", json=_order_body(shop))
        oid = (await db.execute(select(OnlineOrder.order_id).where(OnlineOrder.business_id == b.id))).scalar_one()
        await update_order_status(order_id=oid, body=StatusUpdateRequest(status="CANCELLED", reason="Out of boba"),
                                  user=_staff_user(b), db=db)
        j = (await client.get(f"/v1/online/track/{r.json()['tracking_token']}")).json()
        assert j["status_label"] == "Cancelled"
        s = (await client.get("/v1/business/online-ordering/summary", headers=_mgr(b))).json()
        assert s["online_orders"] == 0 and s["online_sales_cents"] == 0

    async def test_inventory_deducted_once_and_reversed_on_cancel(self, db, client):
        from backend.app.api.v1.routes_orders import StatusUpdateRequest
        t = await _make_tenant(db, "Inv", inventory=True)
        b = t["biz"]
        bid, slug = b.id, b.slug
        try:
            milk = Ingredient(business_id=b.id, name=f"Milk {uuid.uuid4().hex[:5]}", canonical_unit="MILLILITRE",
                              count_method="VOLUME", cost_per_canonical_micro_cents=1000)
            db.add(milk)
            await db.flush()
            rec = Recipe(business_id=b.id, menu_item_id=t["tea"].id, yield_qty=1)
            db.add(rec)
            await db.flush()
            db.add(RecipeItem(business_id=b.id, recipe_id=rec.id, ingredient_id=milk.id,
                              quantity_milli=to_milli(200, "ml")))
            await db.commit()
            mid = milk.id
            body = _order_body(t)
            body["items"][0]["quantity"] = 2
            r1 = await client.post(f"/v1/online/{b.slug}/orders", json=body)
            r2 = await client.post(f"/v1/online/{b.slug}/orders", json=body)  # replay: no second deduction
            assert r1.status_code == r2.status_code == 201
            pos = await stock_on_hand(db, b.id, ingredient_ids=[milk.id])
            assert pos[milk.id] == -to_milli(400, "ml")
            oid = (await db.execute(select(OnlineOrder.order_id).where(OnlineOrder.business_id == b.id))).scalar_one()
            await update_order_status(order_id=oid, body=StatusUpdateRequest(status="CANCELLED", reason="test"),
                                      user=_staff_user(b), db=db)
            db.expire_all()
            pos = await stock_on_hand(db, bid, ingredient_ids=[mid])
            assert pos.get(mid, 0) == 0
            n = (await db.execute(select(func.count(StockMovement.id)).where(StockMovement.business_id == bid))).scalar_one()
            assert n == 2  # one sale movement + one reversal, nothing duplicated
        finally:
            await db.rollback()
            await db.execute(delete(StockMovement).where(StockMovement.business_id == bid))
            await db.execute(delete(AuditEvent).where(AuditEvent.business_id == bid))
            await db.execute(delete(Business).where(Business.id == bid))
            await db.commit()


class TestRateLimit:
    async def test_order_submit_is_rate_limited_per_ip(self, db, client, shop):
        limiter.reset()
        limiter.enabled = True
        try:
            # Per-IP ceiling is 120/min (venue Wi-Fi: many customers behind one IP; see
            # test_online_rate_limits_realdb.py). The strict limit is per (IP, idempotency key).
            codes = []
            for _ in range(124):
                r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                                      json=_order_body(shop, customer_name="Rate Test"))
                codes.append(r.status_code)
            assert codes[:120] == [201] * 120
            assert 429 in codes[120:]
            assert await _count_orders(db, shop["biz"]) == 120
        finally:
            limiter.enabled = False
            limiter.reset()


class TestTenantLimitBug0292:
    """BUG-0292: a few IPs must not be able to exhaust a real store's order budget."""

    async def _client_from(self, ip):
        transport = httpx.ASGITransport(app=app, client=(ip, 40000))
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    async def test_bogus_slug_and_honeypot_floods_do_not_consume_store_budget(self, db, client, shop, monkeypatch):
        from backend.app.api.v1 import routes_online_ordering as ro
        monkeypatch.setattr(ro, "ORDER_TENANT_LIMIT", "3/minute")
        limiter.reset()
        limiter.enabled = True
        try:
            for n in range(6):  # 6 attacker IPs, each under the per-IP cap
                async with await self._client_from(f"10.9.0.{n + 1}") as c:
                    for _ in range(3):
                        await c.post("/v1/online/no-such-store-zz/orders", json=_order_body(shop))
                        await c.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop, website="x"))
            async with await self._client_from("10.9.1.1") as real:
                r = await real.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop))
            assert r.status_code == 201, r.text
        finally:
            limiter.enabled = False
            limiter.reset()

    async def test_store_ceiling_still_applies_across_ips(self, db, client, shop, monkeypatch):
        from backend.app.api.v1 import routes_online_ordering as ro
        monkeypatch.setattr(ro, "ORDER_TENANT_LIMIT", "3/minute")
        limiter.reset()
        limiter.enabled = True
        try:
            codes = []
            for n in range(5):
                async with await self._client_from(f"10.9.2.{n + 1}") as c:
                    codes.append((await c.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop))).status_code)
            assert codes[:3] == [201] * 3 and codes[3:] == [429, 429]
            assert await _count_orders(db, shop["biz"]) == 3
        finally:
            limiter.enabled = False
            limiter.reset()

    async def test_replay_not_charged(self, db, client, shop, monkeypatch):
        from backend.app.api.v1 import routes_online_ordering as ro
        monkeypatch.setattr(ro, "ORDER_TENANT_LIMIT", "1/minute")
        limiter.reset()
        limiter.enabled = True
        try:
            body = _order_body(shop)
            async with await self._client_from("10.9.3.1") as c:
                assert (await c.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)).status_code == 201
                r = await c.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
            assert r.status_code == 201 and r.json()["replayed"] is True
        finally:
            limiter.enabled = False
            limiter.reset()
