"""
Multi-location online ordering + verified custom domains (migration 0058b),
against a REAL Postgres through the real FastAPI app. Same wiring and
fixtures as test_online_ordering_realdb.py.

What must hold:
* an order at a multi-location business names a location that belongs to the
  SAME business; it is written with exactly that location_id (no fallback);
* another tenant's location slug, an unknown slug, an inactive / disabled /
  paused / closed location are all refused and write nothing;
* a hostname resolves to a tenant only through a VERIFIED business_domains row;
* idempotent replay still works, and is location-bound;
* staff (list_orders) and the public tracking page both show the location.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from backend.app.api.v1.routes_online_ordering import normalise_host
from backend.app.api.v1.routes_orders import list_orders
from shared.models.location import BusinessDomain, BusinessLocation
from shared.models.order import Order
from tests.integration.test_online_ordering_realdb import (  # noqa: F401  (fixtures)
    _count_orders, _drop, _make_tenant, _order_body, _staff_user, client, shop,
)

CLOSED_ALL_WEEK = {d: None for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}


async def _add_locations(db, b):
    dubai = BusinessLocation(business_id=b.id, slug="dubai-souk", name="Dubai Souk",
                             address_label="Stall 5", sort_order=0, prep_minutes=12)
    summer = BusinessLocation(business_id=b.id, slug="summer-souk", name="Summer Souk",
                              address_label="Orange Side Souk", sort_order=1)
    db.add_all([dubai, summer])
    await db.commit()
    return dubai, summer


@pytest.fixture
async def multi(db):
    t = await _make_tenant(db, "ML")
    t["dubai"], t["summer"] = await _add_locations(db, t["biz"])
    yield t
    await _drop(db, t["biz"])


@pytest.fixture
async def other_multi(db):
    t = await _make_tenant(db, "MLB")
    t["dubai"], t["summer"] = await _add_locations(db, t["biz"])  # same slugs, other tenant
    yield t
    await _drop(db, t["biz"])


def _url(t):
    return f"/v1/online/{t['biz'].slug}"


class TestLocationRouting:
    async def test_menu_lists_locations_and_selected_one(self, client, multi):
        m = (await client.get(f"{_url(multi)}/menu")).json()
        assert [loc["slug"] for loc in m["locations"]] == ["dubai-souk", "summer-souk"]
        assert m["location"] is None and m["status"]["reason"] == "CHOOSE_LOCATION"
        m = (await client.get(f"{_url(multi)}/menu", params={"location": "summer-souk"})).json()
        assert m["location"]["name"] == "Summer Souk" and m["location"]["address_label"] == "Orange Side Souk"
        assert m["status"]["accepting_orders"] is True
        m = (await client.get(f"{_url(multi)}/menu", params={"location": "dubai-souk"})).json()
        assert m["prep_minutes"] == 12  # per-location prep time

    @pytest.mark.parametrize("loc_key", ["dubai", "summer"])
    async def test_order_lands_on_exactly_that_location(self, db, client, multi, loc_key):
        loc = multi[loc_key]
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug=loc.slug))
        assert r.status_code == 201, r.text
        assert r.json()["location"]["slug"] == loc.slug
        order = (await db.execute(select(Order).where(Order.business_id == multi["biz"].id))).scalar_one()
        assert order.location_id == loc.id
        # Staff till list shows the location name.
        rows = await list_orders(status=None, live=False, source="WEB", cursor=None, limit=25,
                                 user=_staff_user(multi["biz"]), db=db)
        assert [(o.location_id, o.location_name) for o in rows.data] == [(loc.id, loc.name)]
        # Public tracking shows the location.
        tr = (await client.get(f"/v1/online/track/{r.json()['tracking_token']}")).json()
        assert tr["location"] == {"slug": loc.slug, "name": loc.name, "address_label": loc.address_label}

    async def test_location_required_when_business_has_locations(self, db, client, multi):
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi))
        assert r.status_code == 422 and r.json()["error"]["code"] == "LOCATION_REQUIRED"
        assert await _count_orders(db, multi["biz"]) == 0

    async def test_unknown_location_refused(self, db, client, multi):
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug="nowhere"))
        assert r.status_code == 404 and r.json()["error"]["code"] == "LOCATION_NOT_FOUND"
        assert (await client.get(f"{_url(multi)}/menu", params={"location": "nowhere"})).status_code == 404
        assert await _count_orders(db, multi["biz"]) == 0

    async def test_single_site_business_rejects_a_location_and_works_without(self, db, client, shop):
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop, location_slug="dubai-souk"))
        assert r.status_code == 404
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop))
        assert r.status_code == 201 and r.json()["location"] is None
        m = (await client.get(f"/v1/online/{shop['biz'].slug}/menu")).json()
        assert m["locations"] == [] and m["status"]["reason"] == "OPEN"

    @pytest.mark.parametrize("change,reason", [
        ({"online_paused": True}, "PAUSED"),
        ({"online_enabled": False}, "UNAVAILABLE"),
        ({"hours": CLOSED_ALL_WEEK}, "CLOSED"),
    ])
    async def test_unavailable_location_refused_no_fallback(self, db, client, multi, change, reason):
        summer = multi["summer"]
        for k, v in change.items():
            setattr(summer, k, v)
        await db.commit()
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug="summer-souk"))
        assert r.status_code == 409 and r.json()["error"]["details"]["reason"] == reason
        assert await _count_orders(db, multi["biz"]) == 0  # NOT re-routed to Dubai Souk
        # The other location is unaffected.
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug="dubai-souk"))
        assert r.status_code == 201

    async def test_inactive_location_is_gone(self, db, client, multi):
        multi["summer"].is_active = False
        await db.commit()
        m = (await client.get(f"{_url(multi)}/menu")).json()
        assert [loc["slug"] for loc in m["locations"]] == ["dubai-souk"]
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug="summer-souk"))
        assert r.status_code == 404

    async def test_business_pause_pauses_every_location(self, db, client, multi):
        multi["biz"].online_ordering_paused = True
        await db.commit()
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug="dubai-souk"))
        assert r.status_code == 409 and r.json()["error"]["details"]["reason"] == "PAUSED"


class TestCrossTenant:
    async def test_same_slug_in_other_tenant_never_crosses(self, db, client, multi, other_multi):
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug="dubai-souk"))
        assert r.status_code == 201
        order = (await db.execute(select(Order).where(Order.business_id == multi["biz"].id))).scalar_one()
        assert order.location_id == multi["dubai"].id != other_multi["dubai"].id
        assert await _count_orders(db, other_multi["biz"]) == 0
        rows = await list_orders(status=None, live=False, source="WEB", cursor=None, limit=25,
                                 user=_staff_user(other_multi["biz"]), db=db)
        assert rows.data == []

    async def test_other_tenants_location_only_in_other_tenant_refused(self, db, client, multi, shop):
        # A location that exists ONLY at another business cannot be used here.
        extra = BusinessLocation(business_id=shop["biz"].id, slug="only-at-b", name="B only")
        db.add(extra)
        await db.commit()
        r = await client.post(f"{_url(multi)}/orders", json=_order_body(multi, location_slug="only-at-b"))
        assert r.status_code == 404 and await _count_orders(db, multi["biz"]) == 0


class TestIdempotencyWithLocation:
    async def test_replay_returns_same_order_and_location(self, db, client, multi):
        body = _order_body(multi, location_slug="summer-souk")
        r1 = await client.post(f"{_url(multi)}/orders", json=body)
        r2 = await client.post(f"{_url(multi)}/orders", json=body)
        assert r1.status_code == r2.status_code == 201
        assert r2.json()["replayed"] is True and r2.json()["order_number"] == r1.json()["order_number"]
        assert r2.json()["location"]["slug"] == "summer-souk"
        assert await _count_orders(db, multi["biz"]) == 1

    async def test_same_key_other_location_conflicts(self, db, client, multi):
        body = _order_body(multi, location_slug="summer-souk")
        assert (await client.post(f"{_url(multi)}/orders", json=body)).status_code == 201
        body["location_slug"] = "dubai-souk"
        r = await client.post(f"{_url(multi)}/orders", json=body)
        assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert await _count_orders(db, multi["biz"]) == 1


class TestDomainResolution:
    async def _domain(self, db, b, host, verified=True):
        d = BusinessDomain(business_id=b.id, hostname=host, verified=verified)
        db.add(d)
        await db.commit()
        return d

    async def test_verified_domain_resolves_with_locations(self, db, client, multi):
        host = f"t{uuid.uuid4().hex[:8]}.example"
        await self._domain(db, multi["biz"], host)
        for q in (host, f"www.{host}", f"https://{host.upper()}/dubai-souk", f"{host}:443"):
            r = await client.get("/v1/online/resolve", params={"domain": q})
            assert r.status_code == 200, (q, r.text)
            assert r.json()["slug"] == multi["biz"].slug
            assert [loc["slug"] for loc in r.json()["locations"]] == ["dubai-souk", "summer-souk"]
        # Origin header fallback (no explicit param).
        r = await client.get("/v1/online/resolve", headers={"origin": f"https://www.{host}"})
        assert r.status_code == 200 and r.json()["slug"] == multi["biz"].slug

    async def test_unverified_unknown_or_disabled_domain_404(self, db, client, multi, other_multi):
        host = f"u{uuid.uuid4().hex[:8]}.example"
        await self._domain(db, multi["biz"], host, verified=False)
        assert (await client.get("/v1/online/resolve", params={"domain": host})).status_code == 404
        assert (await client.get("/v1/online/resolve", params={"domain": "nobody.example"})).status_code == 404
        assert (await client.get("/v1/online/resolve", params={"domain": "not a host"})).status_code == 404
        host2 = f"v{uuid.uuid4().hex[:8]}.example"
        await self._domain(db, other_multi["biz"], host2)
        other_multi["biz"].online_ordering_enabled = False
        await db.commit()
        assert (await client.get("/v1/online/resolve", params={"domain": host2})).status_code == 404

    async def test_domain_maps_to_one_tenant_only(self, db, client, multi, other_multi):
        host = f"w{uuid.uuid4().hex[:8]}.example"
        await self._domain(db, multi["biz"], host)
        r = (await client.get("/v1/online/resolve", params={"domain": host})).json()
        assert r["slug"] == multi["biz"].slug != other_multi["biz"].slug


def test_normalise_host():
    assert normalise_host("https://WWW.Aicha.Africa:443/x?y") == "www.aicha.africa"
    assert normalise_host("aicha.africa.") == "aicha.africa"
    assert normalise_host("user@evil.example") == "evil.example"
    for bad in (None, "", "localhost", "a b.com", "http://", "-x.com"):
        assert normalise_host(bad) is None
