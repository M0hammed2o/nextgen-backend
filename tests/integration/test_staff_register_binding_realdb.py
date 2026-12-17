"""
Every STAFF location-scoped mutation runs against a SERVER-AUTHORISED active
register at that location (final review, 2026-12-17), real Postgres.

Binding = locations of the OPEN registers the user opened PLUS those they have
explicitly JOINED (till_session_operators, left_at IS NULL). Empty binding at a
multi-location tenant -> 409 REGISTER_REQUIRED for sales, payment intents,
payment/status changes on located orders, cash movements, drawer events and
cash-up. A header or body location that is not bound -> 403 LOCATION_MISMATCH.
OWNER / MANAGER stay unrestricted inside their business.

Also: per-business STAFF cash-out limit, mandatory movement reasons, and the
manager cash-movement listing.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from backend.app.main import app
from shared.models.audit import AuditEvent
from shared.models.order import Order
from tests.integration.test_multilocation_pos_realdb import _sale, _tenant, aicha, rival  # noqa: F401
from tests.integration.test_multilocation_pos_security_realdb import (  # noqa: F401
    MGR, U1, U2, _code, _h, _open, client,
)
from tests.integration.test_online_ordering_realdb import _drop, _make_tenant  # noqa: F401

pytestmark = pytest.mark.asyncio

POS = "/v1/business/pos"


async def _join(client, t, till_id, user=U2, role="STAFF", loc=None):
    return await client.post(f"{POS}/till/{till_id}/join", headers=_h(t, user, role, loc))


async def _leave(client, t, till_id, user=U2, role="STAFF", loc=None):
    return await client.post(f"{POS}/till/{till_id}/leave", headers=_h(t, user, role, loc))


async def _manager_register(client, t, loc, register="Main"):
    """A register opened by the manager: the staff user under test did NOT open it."""
    return await _open(client, t, loc, user=MGR, role="MANAGER", register=register)


class TestUnboundStaffIsRefused:
    async def test_sale_without_register_is_409_whatever_the_claim(self, client, aicha):
        await _manager_register(client, aicha, aicha["dubai"])  # an open register exists, but not mine
        for headers, body in (
            (_h(aicha, U2, loc=aicha["dubai"]), _sale(aicha)),                                     # header
            (_h(aicha, U2), _sale(aicha)),                                                         # no claim
            (_h(aicha, U2), _sale(aicha, location_id=str(aicha["dubai"].id))),                     # body only
            (_h(aicha, U2, loc=aicha["summer"]), _sale(aicha, location_id=str(aicha["dubai"].id))),  # mixed
        ):
            r = await client.post(f"{POS}/orders", headers=headers, json=body)
            assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text

    async def test_no_sale_row_is_written_for_a_refused_sale(self, db, client, aicha):
        await _manager_register(client, aicha, aicha["dubai"])
        key = uuid.uuid4().hex
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["dubai"]),
                              json=_sale(aicha, idempotency_key=key))
        assert r.status_code == 409
        rows = (await db.execute(select(Order).where(Order.idempotency_key == key))).scalars().all()
        assert rows == []

    async def test_status_and_payment_changes_on_a_located_order_are_409(self, client, aicha):
        till = await _manager_register(client, aicha, aicha["dubai"])
        order = (await client.post(f"{POS}/orders", headers=_h(aicha, MGR, "MANAGER", aicha["dubai"]),
                                   json=_sale(aicha))).json()
        assert till["id"]
        r = await client.post(f"/v1/business/orders/{order['id']}/status",
                              headers=_h(aicha, U2, loc=aicha["dubai"]), json={"status": "IN_PROGRESS"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        r = await client.patch(f"/v1/business/orders/{order['id']}/payment",
                               headers=_h(aicha, U2, loc=aicha["dubai"]), json={"payment_status": "PAID"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text

    async def test_cash_movement_drawer_event_and_cash_up_on_someone_elses_register_are_409(self, client, aicha):
        till = await _manager_register(client, aicha, aicha["dubai"])
        h = _h(aicha, U2, loc=aicha["dubai"])
        r = await client.post(f"{POS}/till/{till['id']}/cash-movements", headers=h,
                              json={"kind": "CASH_IN", "amount_cents": 500, "reason": "float"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        r = await client.post(f"{POS}/till/{till['id']}/drawer-open", headers=h, json={"reason": "change"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        r = await client.post(f"{POS}/drawer-events", headers=h,
                              json={"reason": "change", "register_id": till["id"], "client_event_id": "e-1"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        r = await client.post(f"{POS}/till/{till['id']}/close", headers=h, json={"counted_cash_cents": 10000})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text

    async def test_payment_link_request_without_register_is_409(self, client, aicha):
        await _manager_register(client, aicha, aicha["dubai"])
        r = await client.post(f"{POS}/payment-intents", headers=_h(aicha, U2, loc=aicha["dubai"]),
                              json={"amount_cents": 1000, "customer_phone": "0821234567"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text

    async def test_staff_cannot_open_an_unlocated_register_at_a_multi_location_tenant(self, client, aicha):
        r = await client.post(f"{POS}/till/open", headers=_h(aicha, U2), json={"opening_float_cents": 0})
        assert r.status_code == 422 and _code(r) == "LOCATION_REQUIRED", r.text

    async def test_staff_can_open_a_register_with_no_binding_and_is_then_bound(self, client, aicha):
        till = await _open(client, aicha, aicha["summer"], user=U2)
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["summer"]), json=_sale(aicha))
        assert r.status_code == 201, r.text
        assert r.json()["location_id"] == str(aicha["summer"].id)
        assert r.json()["till_session_id"] == till["id"] if "till_session_id" in r.json() else True

    async def test_two_registers_open_by_one_user_without_claim_is_ambiguous(self, client, aicha):
        await _open(client, aicha, aicha["dubai"], user=U2, register="A")
        await _open(client, aicha, aicha["dubai"], user=U2, register="B")
        # bound to ONE location (two registers there): the location is implied, the register is not.
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2), json=_sale(aicha))
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text


class TestJoinSharedRegister:
    async def test_join_binds_the_staff_member_to_that_location_only(self, client, aicha):
        till = await _manager_register(client, aicha, aicha["dubai"])
        r = await _join(client, aicha, till["id"])
        assert r.status_code == 200, r.text
        assert r.json()["till_session_id"] == till["id"] and r.json()["left_at"] is None
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["dubai"]), json=_sale(aicha))
        assert r.status_code == 201, r.text
        assert r.json()["location_id"] == str(aicha["dubai"].id)
        # Other location: header, body and mixed are all 403.
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["summer"]), json=_sale(aicha))
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH", r.text
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2),
                              json=_sale(aicha, location_id=str(aicha["summer"].id)))
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH", r.text

    async def test_joined_staff_can_do_cash_movements_drawer_events_and_status_changes(self, client, aicha):
        till = await _manager_register(client, aicha, aicha["dubai"])
        await _join(client, aicha, till["id"])
        h = _h(aicha, U2, loc=aicha["dubai"])
        r = await client.post(f"{POS}/till/{till['id']}/cash-movements", headers=h,
                              json={"kind": "CASH_OUT", "amount_cents": 700, "reason": "Ice"})
        assert r.status_code == 201, r.text
        r = await client.post(f"{POS}/till/{till['id']}/drawer-open", headers=h, json={"reason": "Change"})
        assert r.status_code == 201, r.text
        r = await client.post(f"{POS}/drawer-events", headers=h,
                              json={"reason": "No sale", "register_id": till["id"], "client_event_id": "e-2"})
        assert r.status_code == 201, r.text
        order = (await client.post(f"{POS}/orders", headers=h, json=_sale(aicha))).json()
        r = await client.post(f"/v1/business/orders/{order['id']}/status", headers=h, json={"status": "IN_PROGRESS"})
        assert r.status_code == 200, r.text

    async def test_join_is_idempotent_and_audited(self, db, client, aicha):
        till = await _manager_register(client, aicha, aicha["dubai"])
        first = await _join(client, aicha, till["id"])
        again = await _join(client, aicha, till["id"])
        assert first.status_code == again.status_code == 200
        assert first.json()["id"] == again.json()["id"]
        ops = (await client.get(f"{POS}/till/{till['id']}/operators", headers=_h(aicha, MGR, "MANAGER"))).json()
        assert [o["user_id"] for o in ops] == [str(U2)] and ops[0]["left_at"] is None
        events = (await db.execute(select(AuditEvent).where(
            AuditEvent.business_id == aicha["biz"].id, AuditEvent.action == "pos.till.joined"))).scalars().all()
        assert len(events) == 1 and events[0].actor_user_id == U2
        assert events[0].diff_json["location_id"] == str(aicha["dubai"].id)

    async def test_left_register_no_longer_authorises(self, db, client, aicha):
        till = await _manager_register(client, aicha, aicha["dubai"])
        await _join(client, aicha, till["id"])
        r = await _leave(client, aicha, till["id"])
        assert r.status_code == 200 and r.json()["left_at"] is not None, r.text
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["dubai"]), json=_sale(aicha))
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        r = await client.post(f"{POS}/till/{till['id']}/cash-movements", headers=_h(aicha, U2, loc=aicha["dubai"]),
                              json={"kind": "CASH_IN", "amount_cents": 5, "reason": "x"})
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        # leaving twice is a 404, a re-join works and is a NEW row
        assert (await _leave(client, aicha, till["id"])).status_code == 404
        again = await _join(client, aicha, till["id"])
        assert again.status_code == 200 and again.json()["left_at"] is None
        events = (await db.execute(select(AuditEvent).where(
            AuditEvent.business_id == aicha["biz"].id, AuditEvent.action == "pos.till.left"))).scalars().all()
        assert len(events) == 1

    async def test_closed_register_no_longer_authorises_and_cannot_be_joined(self, client, aicha):
        till = await _manager_register(client, aicha, aicha["dubai"])
        await _join(client, aicha, till["id"])
        closed = await client.post(f"{POS}/till/{till['id']}/close", headers=_h(aicha, MGR, "MANAGER"),
                                   json={"counted_cash_cents": 10000})
        assert closed.status_code == 200, closed.text
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["dubai"]), json=_sale(aicha))
        assert r.status_code == 409 and _code(r) == "REGISTER_REQUIRED", r.text
        r = await _join(client, aicha, till["id"], user=U1)
        assert r.status_code == 409 and _code(r) == "TILL_NOT_OPEN", r.text

    async def test_cannot_join_another_tenants_register(self, client, aicha, rival):
        theirs = await _open(client, rival, rival["dubai"], user=MGR, role="MANAGER")
        r = await _join(client, aicha, theirs["id"])
        assert r.status_code == 404, r.text
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=rival["dubai"]), json=_sale(aicha))
        assert r.status_code in (404, 409), r.text

    async def test_cannot_join_an_unlocated_legacy_register(self, db, client):
        t = await _make_tenant(db, "PLG")  # no locations at all
        try:
            h = {"x-test-business": str(t["biz"].id), "x-test-role": "MANAGER", "x-test-user": str(MGR)}
            till = (await client.post(f"{POS}/till/open", headers=h, json={"opening_float_cents": 0})).json()
            r = await client.post(f"{POS}/till/{till['id']}/join",
                                  headers={**h, "x-test-role": "STAFF", "x-test-user": str(U2)})
            assert r.status_code == 409 and _code(r) == "REGISTER_NOT_LOCATED", r.text
        finally:
            from sqlalchemy import delete
            from shared.models.till import TillSession
            await db.execute(delete(TillSession).where(TillSession.business_id == t["biz"].id))
            await db.commit()
            await _drop(db, t["biz"])

    async def test_staff_bound_to_one_location_cannot_join_another(self, client, aicha):
        # CONTRACT CHANGE (owner decision 2026-12-17, M1): the earlier behaviour
        # let one STAFF user bind two locations at once. Staff now operate only
        # at their own location.
        a = await _manager_register(client, aicha, aicha["dubai"])
        b = await _manager_register(client, aicha, aicha["summer"])
        assert (await _join(client, aicha, a["id"])).status_code == 200
        r = await _join(client, aicha, b["id"])
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH", r.text
        assert "leave" in r.json()["error"]["message"].lower()
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["summer"]), json=_sale(aicha))
        assert r.status_code == 403 and _code(r) == "LOCATION_MISMATCH", r.text

    async def test_leave_then_join_another_location_is_allowed(self, client, aicha):
        a = await _manager_register(client, aicha, aicha["dubai"])
        b = await _manager_register(client, aicha, aicha["summer"])
        assert (await _join(client, aicha, a["id"])).status_code == 200
        assert (await _leave(client, aicha, a["id"])).status_code == 200
        assert (await _join(client, aicha, b["id"])).status_code == 200
        r = await client.post(f"{POS}/orders", headers=_h(aicha, U2, loc=aicha["summer"]), json=_sale(aicha))
        assert r.status_code == 201, r.text

    async def test_second_register_at_the_same_location_is_allowed(self, client, aicha):
        a = await _manager_register(client, aicha, aicha["dubai"], register="Main")
        b = await _manager_register(client, aicha, aicha["dubai"], register="Second")
        assert (await _join(client, aicha, a["id"])).status_code == 200
        assert (await _join(client, aicha, b["id"])).status_code == 200

    async def test_cannot_join_a_register_at_an_inactive_location(self, db, client, aicha):
        a = await _manager_register(client, aicha, aicha["dubai"])
        aicha["dubai"].is_active = False
        await db.commit()
        try:
            r = await _join(client, aicha, a["id"])
            assert r.status_code == 404 and _code(r) == "LOCATION_NOT_FOUND", r.text
        finally:
            aicha["dubai"].is_active = True
            await db.commit()

    async def test_manager_may_join_registers_at_two_locations(self, client, aicha):
        a = await _manager_register(client, aicha, aicha["dubai"])
        b = await _manager_register(client, aicha, aicha["summer"])
        for t in (a, b):
            assert (await _join(client, aicha, t["id"], user=MGR, role="MANAGER")).status_code == 200


class TestManagersAreUnrestricted:
    async def test_manager_sells_and_changes_orders_at_any_location_without_joining(self, client, aicha):
        await _manager_register(client, aicha, aicha["dubai"])
        await _open(client, aicha, aicha["summer"], user=U1)  # a staff user's register
        for loc in (aicha["dubai"], aicha["summer"]):
            h = _h(aicha, MGR, "MANAGER", loc)
            r = await client.post(f"{POS}/orders", headers=h, json=_sale(aicha))
            assert r.status_code == 201 and r.json()["location_id"] == str(loc.id), r.text
            r = await client.post(f"/v1/business/orders/{r.json()['id']}/status", headers=h,
                                  json={"status": "IN_PROGRESS"})
            assert r.status_code == 200, r.text


class TestCashOutLimitAndReasons:
    async def _till(self, client, t, user=U1):
        till = await _open(client, t, t["dubai"], user=user)
        return till, _h(t, user, loc=t["dubai"])

    async def _set_limit(self, client, t, value):
        r = await client.put("/v1/business/settings", headers=_h(t, MGR, "MANAGER"),
                             json={"staff_cash_out_limit_cents": value})
        assert r.status_code == 200, r.text
        return r.json()

    async def test_default_is_no_limit(self, client, aicha):
        got = (await client.get(f"{POS}/settings", headers=_h(aicha, U1))).json()
        assert got["staff_cash_out_limit_cents"] is None
        till, h = await self._till(client, aicha)
        r = await client.post(f"{POS}/till/{till['id']}/cash-movements", headers=h,
                              json={"kind": "CASH_OUT", "amount_cents": 5_000_000, "reason": "Supplier cash"})
        assert r.status_code == 201, r.text

    async def test_limit_is_enforced_on_staff_cash_out_only(self, client, aicha):
        out = await self._set_limit(client, aicha, 10_000)
        assert out["staff_cash_out_limit_cents"] == 10_000
        till, h = await self._till(client, aicha)
        url = f"{POS}/till/{till['id']}/cash-movements"
        r = await client.post(url, headers=h, json={"kind": "CASH_OUT", "amount_cents": 10_001, "reason": "x"})
        assert r.status_code == 422 and _code(r) == "CASH_OUT_LIMIT_EXCEEDED", r.text
        assert r.json()["error"]["details"]["limit_cents"] == 10_000
        r = await client.post(url, headers=h, json={"kind": "CASH_OUT", "amount_cents": 10_000, "reason": "x"})
        assert r.status_code == 201, r.text
        r = await client.post(url, headers=h, json={"kind": "CASH_IN", "amount_cents": 50_000, "reason": "x"})
        assert r.status_code == 201, r.text  # cash IN is never limited
        # A manager is above the limit.
        r = await client.post(url, headers=_h(aicha, MGR, "MANAGER", aicha["dubai"]),
                              json={"kind": "CASH_OUT", "amount_cents": 50_000, "reason": "Bank run"})
        assert r.status_code == 201, r.text
        # The refused attempt wrote nothing.
        listed = (await client.get(url, headers=h)).json()
        assert sorted(m["amount_cents"] for m in listed) == [10_000, 50_000, 50_000]

    async def test_limit_zero_blocks_staff_cash_out_and_null_clears_it(self, client, aicha):
        await self._set_limit(client, aicha, 0)
        till, h = await self._till(client, aicha)
        url = f"{POS}/till/{till['id']}/cash-movements"
        r = await client.post(url, headers=h, json={"kind": "CASH_OUT", "amount_cents": 1, "reason": "x"})
        assert r.status_code == 422 and _code(r) == "CASH_OUT_LIMIT_EXCEEDED"
        cleared = await self._set_limit(client, aicha, None)
        assert cleared["staff_cash_out_limit_cents"] is None
        r = await client.post(url, headers=h, json={"kind": "CASH_OUT", "amount_cents": 99_999, "reason": "x"})
        assert r.status_code == 201, r.text

    async def test_limit_validation_and_tenant_scope(self, client, aicha, rival):
        r = await client.put("/v1/business/settings", headers=_h(aicha, MGR, "MANAGER"),
                             json={"staff_cash_out_limit_cents": -1})
        assert r.status_code == 422
        await self._set_limit(client, aicha, 100)
        other = (await client.get(f"{POS}/settings", headers=_h(rival, U1))).json()
        assert other["staff_cash_out_limit_cents"] is None  # another tenant is untouched

    @pytest.mark.parametrize("reason", ["", "   ", "\t\n"])
    async def test_every_movement_needs_a_non_empty_reason(self, client, aicha, reason):
        till, h = await self._till(client, aicha)
        url = f"{POS}/till/{till['id']}/cash-movements"
        for kind in ("CASH_IN", "CASH_OUT"):
            r = await client.post(url, headers=h, json={"kind": kind, "amount_cents": 100, "reason": reason})
            assert r.status_code == 422, (kind, r.text)
        r = await client.post(url, headers=h, json={"kind": "CASH_IN", "amount_cents": 100})
        assert r.status_code == 422
        r = await client.post(f"{POS}/till/{till['id']}/drawer-open", headers=h, json={"reason": reason})
        assert r.status_code == 422, r.text
        r = await client.post(f"{POS}/drawer-events", headers=h,
                              json={"reason": reason, "register_id": till["id"], "client_event_id": "e-r"})
        assert r.status_code == 422, r.text

    async def test_movement_is_audited_with_user_location_register_and_time(self, db, client, aicha):
        till, h = await self._till(client, aicha)
        r = await client.post(f"{POS}/till/{till['id']}/cash-movements", headers=h,
                              json={"kind": "CASH_OUT", "amount_cents": 1234, "reason": "  Milk run  "})
        assert r.status_code == 201 and r.json()["reason"] == "Milk run"
        ev = (await db.execute(select(AuditEvent).where(
            AuditEvent.business_id == aicha["biz"].id, AuditEvent.action == "pos.till.cash_out"))).scalar_one()
        assert ev.actor_user_id == U1 and ev.created_at is not None
        assert ev.diff_json["reason"] == "Milk run" and ev.diff_json["amount_cents"] == 1234
        assert ev.diff_json["location_id"] == str(aicha["dubai"].id) and ev.diff_json["register_name"] == "Main"


class TestManagerCashMovementListing:
    async def _seed(self, client, t):
        d = await _open(client, t, t["dubai"], user=U1)
        s = await _open(client, t, t["summer"], user=U2)
        for till, user, loc, kind, amt, why in (
            (d, U1, t["dubai"], "CASH_IN", 1000, "Float"),
            (d, U1, t["dubai"], "CASH_OUT", 300, "Ice"),
            (s, U2, t["summer"], "CASH_OUT", 700, "Gas"),
        ):
            r = await client.post(f"{POS}/till/{till['id']}/cash-movements", headers=_h(t, user, loc=loc),
                                  json={"kind": kind, "amount_cents": amt, "reason": why})
            assert r.status_code == 201, r.text
        return d, s

    async def test_lists_with_location_and_kind_filters_and_register_details(self, client, aicha):
        d, s = await self._seed(client, aicha)
        mgr = _h(aicha, MGR, "MANAGER")
        allrows = (await client.get(f"{POS}/cash-movements", headers=mgr)).json()
        assert sorted(r["amount_cents"] for r in allrows) == [300, 700, 1000]
        row = next(r for r in allrows if r["reason"] == "Gas")
        assert row["location_name"] == "Summer Souk" and row["register_name"] == "Main"
        assert row["till_session_id"] == s["id"] and row["created_by_user_id"] == str(U2)
        assert row["kind"] == "CASH_OUT" and row["created_at"]
        only = (await client.get(f"{POS}/cash-movements", headers=mgr,
                                 params={"location_id": str(aicha["dubai"].id)})).json()
        assert sorted(r["amount_cents"] for r in only) == [300, 1000]
        outs = (await client.get(f"{POS}/cash-movements", headers=mgr, params={"kind": "CASH_OUT"})).json()
        assert sorted(r["amount_cents"] for r in outs) == [300, 700]

    async def test_date_filters(self, client, aicha):
        await self._seed(client, aicha)
        mgr = _h(aicha, MGR, "MANAGER")
        future = (await client.get(f"{POS}/cash-movements", headers=mgr, params={"date_from": "2999-01-01"})).json()
        assert future == []
        past = (await client.get(f"{POS}/cash-movements", headers=mgr, params={"date_to": "2000-01-01"})).json()
        assert past == []
        within = (await client.get(f"{POS}/cash-movements", headers=mgr,
                                   params={"date_from": "2000-01-01", "date_to": "2999-01-01"})).json()
        assert len(within) == 3
        bad = await client.get(f"{POS}/cash-movements", headers=mgr, params={"date_from": "nonsense"})
        assert bad.status_code == 422

    async def test_never_shows_another_tenants_movements(self, client, aicha, rival):
        await self._seed(client, aicha)
        theirs = (await client.get(f"{POS}/cash-movements", headers=_h(rival, MGR, "MANAGER"))).json()
        assert theirs == []
        foreign = await client.get(f"{POS}/cash-movements", headers=_h(rival, MGR, "MANAGER"),
                                   params={"location_id": str(aicha["dubai"].id)})
        assert foreign.status_code == 200 and foreign.json() == []

    async def test_route_is_owner_or_manager_only(self):
        from backend.app.core import rbac
        route = next(r for r in app.routes if getattr(r, "path", "") == f"{POS}/cash-movements"
                     and "GET" in r.methods)
        calls = {d.call for d in route.dependant.dependencies}
        assert rbac.require_owner_or_manager in calls and rbac.require_staff_or_above not in calls
