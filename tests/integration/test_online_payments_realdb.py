"""
Online payments for the public storefront (/v1/online/*) against a REAL
Postgres through the real FastAPI app, using the SIMULATED provider (local/test
only; no network, no real provider).

Invariants under test:
* default OFF; production refuses enabling a provider without the verified flag;
* the order is PENDING_PAYMENT (invisible to kitchen, cannot be advanced) until a
  signature-verified webhook or an authenticated status poll says paid -- never
  the customer return URL;
* server-authoritative amount; amount/currency mismatch is flagged, not paid;
* webhook processing is idempotent by event id; a second success on a paid order
  is flagged for manual refund, never double-paid; expiry cancels;
* open-redirect safe return origin; tenant isolation; POS/cash paths unchanged.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select, update

from backend.app.payments.online import expire_overdue
from backend.app.payments.simulated import sign_body
from shared.models.location import BusinessDomain, BusinessLocation
from shared.models.online_payment import OnlinePayment, OnlinePaymentEvent
from shared.models.order import Order
from tests.integration._db import get_session_factory
from tests.integration.test_online_ordering_realdb import (  # noqa: F401
    _drop, _make_tenant, _mgr, _order_body, other, shop,
)
from tests.integration.test_multilocation_pos_realdb import client  # noqa: F401  (also overrides get_current_user)

pytestmark = pytest.mark.asyncio

GOOD_ORIGIN = "https://order.nextgenintelligence.co.za"
WEBHOOK = "/v1/online/payments/simulated/webhook"


async def _enable(db, t, *, provider="SIMULATED", enabled=True, verified=False):
    b = t["biz"]
    b.online_payment_enabled = enabled
    b.online_payment_provider = provider
    b.online_payment_credentials_verified = verified
    await db.commit()


def _online_body(t, **over):
    return _order_body(t, payment_method="ONLINE", return_origin=GOOD_ORIGIN, **over)


async def _place(client, db, t, **over):
    await _enable(db, t)
    r = await client.post(f"/v1/online/{t['biz'].slug}/orders", json=_online_body(t, **over))
    assert r.status_code == 201, r.text
    return r.json()


async def _order(db, t, number):
    return (await db.execute(select(Order).where(
        Order.business_id == t["biz"].id, Order.order_number == number
    ).execution_options(populate_existing=True))).scalar_one()


async def _payment(db, t, number):
    o = await _order(db, t, number)
    return (await db.execute(select(OnlinePayment).where(
        OnlinePayment.order_id == o.id).execution_options(populate_existing=True))).scalar_one()


def _event(ref, *, event_id=None, status="SUCCESS", amount=None, currency="ZAR", total=None):
    return {"event_id": event_id or uuid.uuid4().hex, "reference": ref, "status": status,
            "amount_cents": total if amount is None else amount, "currency": currency}


async def _send(client, payload, *, sig=True, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"content-type": "application/json"}
    if sig:
        headers["X-Simulated-Signature"] = sign_body(body)
    return await client.post(WEBHOOK, content=body, headers=headers)


class TestConfigAndCheckoutOptions:
    async def test_default_off_and_menu_options(self, db, client, shop):
        r = await client.get(f"/v1/online/{shop['biz'].slug}/menu")
        assert r.status_code == 200
        assert r.json()["checkout_options"] == ["pay_at_collection_cash", "pay_at_collection_card"]
        assert shop["biz"].online_payment_enabled is False

    async def test_pay_online_listed_only_when_enabled(self, db, client, shop):
        await _enable(db, shop)
        j = (await client.get(f"/v1/online/{shop['biz'].slug}/menu")).json()
        assert j["checkout_options"][0] == "pay_online"
        assert "pay_at_collection_cash" in j["checkout_options"]

    async def test_pay_online_hidden_in_production_without_verified_credentials(self, db, client, shop, monkeypatch):
        await _enable(db, shop, provider="YOCO", verified=False)
        from backend.app.payments import online
        monkeypatch.setattr(online, "_environment", lambda: "production")
        j = (await client.get(f"/v1/online/{shop['biz'].slug}/menu")).json()
        assert "pay_online" not in j["checkout_options"]

    async def test_cash_card_options_follow_business_payment_methods(self, db, client, shop):
        shop["biz"].online_ordering_payment_methods = ["CARD"]
        await db.commit()
        j = (await client.get(f"/v1/online/{shop['biz'].slug}/menu")).json()
        assert j["checkout_options"] == ["pay_at_collection_card"]

    async def test_manager_cannot_enable_in_production_without_verified_flag(self, db, client, shop, monkeypatch):
        from backend.app.payments import online
        monkeypatch.setattr(online, "_environment", lambda: "production")
        r = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(shop["biz"]),
                               json={"online_payment_enabled": True, "online_payment_provider": "YOCO"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "PAYMENT_CREDENTIALS_NOT_VERIFIED"
        await db.refresh(shop["biz"])
        assert shop["biz"].online_payment_enabled is False

    async def test_simulated_cannot_be_enabled_in_production(self, db, client, shop, monkeypatch):
        from backend.app.payments import online
        monkeypatch.setattr(online, "_environment", lambda: "production")
        shop["biz"].online_payment_credentials_verified = True
        await db.commit()
        r = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(shop["biz"]),
                               json={"online_payment_enabled": True, "online_payment_provider": "SIMULATED"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "PAYMENT_PROVIDER_NOT_ALLOWED"

    async def test_manager_can_enable_simulated_outside_production_but_cannot_set_verified_flag(self, db, client, shop):
        r = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(shop["biz"]),
                               json={"online_payment_enabled": True, "online_payment_provider": "SIMULATED",
                                     "online_payment_expiry_minutes": 20})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["online_payment_enabled"] is True and j["online_payment_provider"] == "SIMULATED"
        assert j["online_payment_expiry_minutes"] == 20 and j["online_payment_credentials_verified"] is False
        r2 = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(shop["biz"]),
                                json={"online_payment_credentials_verified": True})
        assert r2.status_code == 422  # extra=forbid: not writable through the API

    async def test_unknown_provider_rejected(self, db, client, shop):
        r = await client.patch("/v1/business/online-ordering/settings", headers=_mgr(shop["biz"]),
                               json={"online_payment_provider": "BITCOIN"})
        assert r.status_code == 422

    async def test_location_override_can_switch_online_payment_off(self, db, client, shop):
        await _enable(db, shop)
        loc = BusinessLocation(business_id=shop["biz"].id, slug="dubai-souk", name="Dubai", sort_order=0,
                               online_payment_enabled=False)
        loc2 = BusinessLocation(business_id=shop["biz"].id, slug="summer-souk", name="Summer", sort_order=1)
        db.add_all([loc, loc2])
        await db.commit()
        a = (await client.get(f"/v1/online/{shop['biz'].slug}/menu", params={"location": "dubai-souk"})).json()
        b = (await client.get(f"/v1/online/{shop['biz'].slug}/menu", params={"location": "summer-souk"})).json()
        assert "pay_online" not in a["checkout_options"] and "pay_online" in b["checkout_options"]
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                              json=_online_body(shop, location_slug="dubai-souk"))
        assert r.status_code == 422 and r.json()["error"]["code"] == "PAYMENT_METHOD_NOT_AVAILABLE"
        await db.execute(delete(BusinessLocation).where(BusinessLocation.business_id == shop["biz"].id))
        await db.commit()


class TestSupportContact:
    async def test_support_hidden_unless_set_and_notice_names_business(self, db, client, shop):
        j = (await client.get(f"/v1/online/{shop['biz'].slug}/menu")).json()
        assert j["support"] == {"phone": None, "whatsapp": None, "email": None}
        name = shop["biz"].brand_display_name or shop["biz"].name
        assert j["refund_notice"] == (
            f"For assistance with refunds, cancellations or payment-related enquiries, "
            f"please contact {name} directly.")
        shop["biz"].support_phone = "+27 21 555 0100"
        shop["biz"].support_email = "help@aicha.example"
        await db.commit()
        j = (await client.get(f"/v1/online/{shop['biz'].slug}/menu")).json()
        assert j["support"] == {"phone": "+27 21 555 0100", "whatsapp": None, "email": "help@aicha.example"}

    async def test_location_support_overrides_business(self, db, client, shop):
        shop["biz"].support_phone = "+27 21 555 0100"
        loc = BusinessLocation(business_id=shop["biz"].id, slug="dubai-souk", name="Dubai", sort_order=0,
                               support_whatsapp="+27 82 555 0199")
        db.add(loc)
        await db.commit()
        j = (await client.get(f"/v1/online/{shop['biz'].slug}/menu", params={"location": "dubai-souk"})).json()
        assert j["support"]["whatsapp"] == "+27 82 555 0199" and j["support"]["phone"] == "+27 21 555 0100"
        await db.execute(delete(BusinessLocation).where(BusinessLocation.business_id == shop["biz"].id))
        await db.commit()

    async def test_location_patch_sets_support_contact_for_own_business_only(self, db, client, shop, other):
        loc = BusinessLocation(business_id=shop["biz"].id, slug="dubai-souk", name="Dubai", sort_order=0)
        db.add(loc)
        await db.commit()
        r = await client.patch(f"/v1/business/locations/{loc.id}", headers=_mgr(shop["biz"]),
                               json={"support_phone": "+27 21 555 0100"})
        assert r.status_code == 200 and r.json()["support_phone"] == "+27 21 555 0100"
        r = await client.patch(f"/v1/business/locations/{loc.id}", headers=_mgr(other["biz"]),
                               json={"support_phone": "+27 11 000 0000"})
        assert r.status_code == 404
        await db.execute(delete(BusinessLocation).where(BusinessLocation.business_id == shop["biz"].id))
        await db.commit()


class TestPlacingAnOnlinePaidOrder:
    async def test_online_order_is_pending_payment_with_server_total_and_unique_reference(self, db, client, shop):
        j = await _place(client, db, shop)
        assert j["status"] == "PENDING_PAYMENT" and j["payment_status"] == "PENDING"
        assert j["payment_method"] == "ONLINE"
        p = j["payment"]
        assert p["provider"] == "SIMULATED" and p["status"] == "PENDING"
        assert f"/v1/online/simulated-checkout/{p['reference']}" in p["redirect_url"]
        o = await _order(db, shop, j["order_number"])
        assert o.total_cents == j["total_cents"] and o.payment_required is False
        row = await _payment(db, shop, j["order_number"])
        assert row.amount_cents == o.total_cents and row.currency == "ZAR"
        assert row.business_id == shop["biz"].id and row.reference == p["reference"]
        assert row.expires_at > datetime.now(timezone.utc)
        j2 = await _place(client, db, shop)
        assert j2["payment"]["reference"] != p["reference"]

    async def test_client_amount_is_never_trusted(self, db, client, shop):
        await _enable(db, shop)
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                              json=_online_body(shop, expected_total_cents=1))
        assert r.status_code == 409 and r.json()["error"]["code"] == "PRICE_CHANGED"
        assert (await db.execute(select(func.count(OnlinePayment.id)).where(
            OnlinePayment.business_id == shop["biz"].id))).scalar_one() == 0

    async def test_replay_returns_same_payment_not_a_second_session(self, db, client, shop):
        await _enable(db, shop)
        body = _online_body(shop)
        a = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        b = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)
        assert a.status_code == 201 and b.status_code == 201 and b.json()["replayed"] is True
        assert a.json()["payment"]["reference"] == b.json()["payment"]["reference"]
        assert (await db.execute(select(func.count(OnlinePayment.id)).where(
            OnlinePayment.business_id == shop["biz"].id))).scalar_one() == 1

    async def test_online_not_available_when_disabled(self, db, client, shop):
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_online_body(shop))
        assert r.status_code == 422 and r.json()["error"]["code"] == "PAYMENT_METHOD_NOT_AVAILABLE"

    @pytest.mark.parametrize("origin", [
        "https://evil.example", "javascript:alert(1)", "https://order.nextgenintelligence.co.za.evil.example",
        "https://order.nextgenintelligence.co.za/path", "//evil.example", "http://order.nextgenintelligence.co.za",
        "https://user@evil.example", "",
    ])
    async def test_return_origin_open_redirect_is_refused(self, db, client, shop, origin):
        await _enable(db, shop)
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                              json=_order_body(shop, payment_method="ONLINE", return_origin=origin))
        assert r.status_code == 422, r.text
        assert (await db.execute(select(func.count(Order.id)).where(Order.business_id == shop["biz"].id))
                ).scalar_one() == 0

    async def test_return_origin_required_for_online(self, db, client, shop):
        await _enable(db, shop)
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                              json=_order_body(shop, payment_method="ONLINE"))
        assert r.status_code == 422

    async def test_verified_custom_domain_origin_is_allowed(self, db, client, shop):
        await _enable(db, shop)
        host = f"aicha-{uuid.uuid4().hex[:6]}.example.com"
        db.add(BusinessDomain(business_id=shop["biz"].id, hostname=host, verified=True))
        await db.commit()
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                              json=_order_body(shop, payment_method="ONLINE", return_origin=f"https://{host}"))
        assert r.status_code == 201, r.text
        await db.execute(delete(BusinessDomain).where(BusinessDomain.business_id == shop["biz"].id))
        await db.commit()

    async def test_unverified_or_foreign_domain_origin_refused(self, db, client, shop, other):
        await _enable(db, shop)
        host = f"theirs-{uuid.uuid4().hex[:6]}.example.com"
        db.add(BusinessDomain(business_id=other["biz"].id, hostname=host, verified=True))
        db.add(BusinessDomain(business_id=shop["biz"].id, hostname=f"un-{host}", verified=False))
        await db.commit()
        for h in (host, f"un-{host}"):
            r = await client.post(f"/v1/online/{shop['biz'].slug}/orders",
                                  json=_order_body(shop, payment_method="ONLINE", return_origin=f"https://{h}"))
            assert r.status_code == 422
        await db.execute(delete(BusinessDomain).where(BusinessDomain.business_id.in_(
            [shop["biz"].id, other["biz"].id])))
        await db.commit()


class TestKitchenInvisibilityUntilPaid:
    async def test_pending_payment_not_in_live_and_cannot_be_advanced(self, db, client, shop):
        j = await _place(client, db, shop)
        o = await _order(db, shop, j["order_number"])
        live = (await client.get("/v1/business/orders", headers=_mgr(shop["biz"]), params={"live": "true"})).json()
        assert str(o.id) not in [x["id"] for x in live["data"]]
        for nxt in ("NEW", "ACCEPTED", "IN_PROGRESS", "READY"):
            r = await client.post(f"/v1/business/orders/{o.id}/status", headers=_mgr(shop["biz"]),
                                  json={"status": nxt})
            assert r.status_code in (409, 422), (nxt, r.text)
        await db.refresh(o)
        assert o.status == "PENDING_PAYMENT"

    async def test_staff_can_see_pending_payment_orders_with_payment_fields(self, db, client, shop):
        j = await _place(client, db, shop)
        o = await _order(db, shop, j["order_number"])
        r = await client.get("/v1/business/orders", headers=_mgr(shop["biz"]), params={"status": "PENDING_PAYMENT"})
        row = next(x for x in r.json()["data"] if x["id"] == str(o.id))
        assert row["payment_status"] == "PENDING"
        assert row["online_payment"]["status"] == "PENDING" and row["online_payment"]["provider"] == "SIMULATED"
        assert row["online_payment"]["reference"] == j["payment"]["reference"]
        blob = json.dumps(row).lower()
        assert "secret" not in blob and "signature" not in blob and "card_number" not in blob

    async def test_tracking_shows_awaiting_payment_without_sensitive_data(self, db, client, shop):
        j = await _place(client, db, shop)
        t = (await client.get(f"/v1/online/track/{j['tracking_token']}")).json()
        assert t["payment_status"] == "PENDING" and t["payment_label"] == "Awaiting payment"
        assert t["payment"]["status"] == "PENDING" and "reference" not in t["payment"]
        assert t["status"] == "PENDING_PAYMENT"


class TestWebhookSettlement:
    async def test_signed_success_pays_order_and_releases_it_to_kitchen(self, db, client, shop):
        j = await _place(client, db, shop)
        ref = j["payment"]["reference"]
        r = await _send(client, _event(ref, total=j["total_cents"]))
        assert r.status_code == 200 and r.json()["result"] == "PAID"
        o = await _order(db, shop, j["order_number"])
        assert o.status == "NEW" and o.payment_status == "PAID" and o.paid_at is not None
        assert o.payment_reference
        p = await _payment(db, shop, j["order_number"])
        assert p.status == "PAID" and p.paid_at is not None
        live = (await client.get("/v1/business/orders", headers=_mgr(shop["biz"]), params={"live": "true"})).json()
        assert str(o.id) in [x["id"] for x in live["data"]]

    async def test_bad_or_missing_signature_rejected_and_nothing_changes(self, db, client, shop):
        j = await _place(client, db, shop)
        ev = _event(j["payment"]["reference"], total=j["total_cents"])
        assert (await _send(client, ev, sig=False)).status_code == 400
        body = json.dumps(ev).encode()
        r = await client.post(WEBHOOK, content=body, headers={"X-Simulated-Signature": "0" * 64})
        assert r.status_code == 400
        r = await client.post(WEBHOOK, content=body + b" ", headers={"X-Simulated-Signature": sign_body(body)})
        assert r.status_code == 400
        assert (await _order(db, shop, j["order_number"])).status == "PENDING_PAYMENT"

    async def test_duplicate_event_id_is_processed_once(self, db, client, shop):
        j = await _place(client, db, shop)
        ev = _event(j["payment"]["reference"], total=j["total_cents"])
        a = await _send(client, ev)
        b = await _send(client, ev)
        assert a.json()["result"] == "PAID" and b.json()["result"] == "DUPLICATE_EVENT"
        n = (await db.execute(select(func.count(OnlinePaymentEvent.id)).where(
            OnlinePaymentEvent.provider == "SIMULATED", OnlinePaymentEvent.event_id == ev["event_id"]))).scalar_one()
        assert n == 1
        p = await _payment(db, shop, j["order_number"])
        assert p.flag_reason is None

    async def test_amount_mismatch_is_flagged_not_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        r = await _send(client, _event(j["payment"]["reference"], amount=j["total_cents"] - 1))
        assert r.json()["result"] == "FLAGGED_AMOUNT_MISMATCH"
        o = await _order(db, shop, j["order_number"])
        assert o.status == "PENDING_PAYMENT" and o.payment_status == "PENDING"
        assert (await _payment(db, shop, j["order_number"])).flag_reason == "AMOUNT_MISMATCH"

    async def test_currency_mismatch_is_flagged_not_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        r = await _send(client, _event(j["payment"]["reference"], total=j["total_cents"], currency="USD"))
        assert r.json()["result"] == "FLAGGED_CURRENCY_MISMATCH"
        assert (await _order(db, shop, j["order_number"])).payment_status == "PENDING"

    async def test_missing_amount_is_never_enough_to_mark_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        ev = {"event_id": uuid.uuid4().hex, "reference": j["payment"]["reference"], "status": "SUCCESS"}
        r = await _send(client, ev)
        assert r.json()["result"] == "FLAGGED_AMOUNT_MISMATCH"
        assert (await _order(db, shop, j["order_number"])).payment_status == "PENDING"

    async def test_second_success_on_paid_order_is_flagged_not_double_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        ref = j["payment"]["reference"]
        await _send(client, _event(ref, total=j["total_cents"]))
        r = await _send(client, _event(ref, total=j["total_cents"]))
        assert r.json()["result"] == "FLAGGED_DUPLICATE_PAYMENT"
        o = await _order(db, shop, j["order_number"])
        assert o.payment_status == "PAID" and o.status == "NEW"
        p = await _payment(db, shop, j["order_number"])
        assert p.flag_reason == "DUPLICATE_PAYMENT" and p.status == "PAID"
        rec = (await client.get("/v1/business/online-ordering/payments/reconciliation",
                                headers=_mgr(shop["biz"]))).json()
        assert rec["flagged"] and rec["flagged"][0]["reason"] == "DUPLICATE_PAYMENT"
        assert rec["flagged"][0]["order_number"] == j["order_number"]

    async def test_failed_and_cancelled_events_cancel_the_order(self, db, client, shop):
        for status, pay_status in (("FAILED", "FAILED"), ("CANCELLED", "CANCELLED")):
            j = await _place(client, db, shop)
            r = await _send(client, _event(j["payment"]["reference"], status=status, total=j["total_cents"]))
            assert r.json()["result"] == pay_status
            o = await _order(db, shop, j["order_number"])
            assert o.status == "CANCELLED" and o.payment_status == pay_status
            assert (await _payment(db, shop, j["order_number"])).status == pay_status

    async def test_success_after_failure_is_flagged_not_resurrected(self, db, client, shop):
        j = await _place(client, db, shop)
        ref = j["payment"]["reference"]
        await _send(client, _event(ref, status="FAILED", total=j["total_cents"]))
        r = await _send(client, _event(ref, total=j["total_cents"]))
        assert r.json()["result"] == "FLAGGED_AFTER_CLOSE"
        o = await _order(db, shop, j["order_number"])
        assert o.status == "CANCELLED" and o.payment_status == "FAILED"

    async def test_unknown_reference_acknowledged_without_effect(self, db, client, shop):
        r = await _send(client, _event("NG-NOPE-00000000", total=100))
        assert r.status_code == 200 and r.json()["result"] == "UNKNOWN_REFERENCE"

    async def test_business_id_in_payload_is_ignored(self, db, client, shop, other):
        j = await _place(client, db, shop)
        ev = _event(j["payment"]["reference"], total=j["total_cents"])
        ev["business_id"] = str(other["biz"].id)
        r = await _send(client, ev)
        assert r.json()["result"] == "PAID"
        assert (await _order(db, shop, j["order_number"])).payment_status == "PAID"

    async def test_signed_event_for_a_payment_of_another_provider_is_refused(self, db, client, shop):
        j = await _place(client, db, shop)
        await db.execute(update(OnlinePayment).where(OnlinePayment.reference == j["payment"]["reference"])
                         .values(provider="YOCO"))
        await db.commit()
        r = await _send(client, _event(j["payment"]["reference"], total=j["total_cents"]))
        assert r.json()["result"] == "UNKNOWN_REFERENCE"
        assert (await _order(db, shop, j["order_number"])).payment_status == "PENDING"


class TestExpiry:
    async def test_overdue_pending_payment_expires_and_order_is_cancelled(self, db, client, shop):
        j = await _place(client, db, shop)
        await db.execute(update(OnlinePayment).where(OnlinePayment.reference == j["payment"]["reference"])
                         .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        await db.commit()
        async with get_session_factory()() as s:
            assert await expire_overdue(s) >= 1
        o = await _order(db, shop, j["order_number"])
        assert o.status == "CANCELLED" and o.payment_status == "EXPIRED"
        assert (await _payment(db, shop, j["order_number"])).status == "EXPIRED"
        async with get_session_factory()() as s:
            await expire_overdue(s)  # idempotent
        assert (await _order(db, shop, j["order_number"])).status == "CANCELLED"

    async def test_not_yet_due_is_left_alone(self, db, client, shop):
        j = await _place(client, db, shop)
        async with get_session_factory()() as s:
            await expire_overdue(s)
        assert (await _order(db, shop, j["order_number"])).status == "PENDING_PAYMENT"

    async def test_success_after_expiry_is_flagged_for_manual_refund_not_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        await db.execute(update(OnlinePayment).where(OnlinePayment.reference == j["payment"]["reference"])
                         .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        await db.commit()
        # no sweep has run yet: the webhook itself must enforce the deadline
        r = await _send(client, _event(j["payment"]["reference"], total=j["total_cents"]))
        assert r.json()["result"] == "FLAGGED_AFTER_CLOSE"
        o = await _order(db, shop, j["order_number"])
        assert o.status == "CANCELLED" and o.payment_status == "EXPIRED"
        assert (await _payment(db, shop, j["order_number"])).flag_reason == "PAID_AFTER_CLOSE"

    async def test_expiry_minutes_follow_business_setting(self, db, client, shop):
        shop["biz"].online_payment_expiry_minutes = 5
        await db.commit()
        j = await _place(client, db, shop)
        p = await _payment(db, shop, j["order_number"])
        delta = p.expires_at - datetime.now(timezone.utc)
        assert timedelta(minutes=4) < delta <= timedelta(minutes=5, seconds=5)

    async def test_stock_is_restored_when_unpaid_order_expires(self, db, client):
        t = await _make_tenant(db, "Inv", inventory=True)
        from backend.app.inventory.units import to_milli
        from shared.models.inventory import Ingredient, StockMovement
        from shared.models.recipe import Recipe, RecipeItem
        try:
            ing = Ingredient(business_id=t["biz"].id, name="Cups", canonical_unit="UNIT", count_method="UNIT_COUNT",
                             cost_per_canonical_micro_cents=1000)
            db.add(ing)
            await db.flush()
            rec = Recipe(business_id=t["biz"].id, menu_item_id=t["plain"].id, yield_qty=1)
            db.add(rec)
            await db.flush()
            db.add(RecipeItem(business_id=t["biz"].id, recipe_id=rec.id, ingredient_id=ing.id,
                              quantity_milli=to_milli(1, "unit")))
            await db.commit()
            await _enable(db, t)
            body = _order_body(t, payment_method="ONLINE", return_origin=GOOD_ORIGIN,
                               items=[{"menu_item_id": str(t["plain"].id), "quantity": 1}])
            r = await client.post(f"/v1/online/{t['biz'].slug}/orders", json=body)
            assert r.status_code == 201, r.text
            ref = r.json()["payment"]["reference"]
            await db.execute(update(OnlinePayment).where(OnlinePayment.reference == ref)
                             .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
            await db.commit()
            async with get_session_factory()() as s:
                await expire_overdue(s)
            net = (await db.execute(select(func.coalesce(func.sum(StockMovement.quantity_milli), 0)).where(
                StockMovement.business_id == t["biz"].id, StockMovement.ingredient_id == ing.id))).scalar_one()
            assert net == 0
        finally:
            await db.execute(delete(StockMovement).where(StockMovement.business_id == t["biz"].id))
            await db.commit()
            await _drop(db, t["biz"])


class TestReturnUrlAndPoll:
    async def test_customer_return_or_query_params_never_mark_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        tok = j["tracking_token"]
        for q in ({"payment": "success"}, {"status": "PAID"}, {"result": "success"}):
            r = await client.get(f"/v1/online/track/{tok}", params=q)
            assert r.status_code == 200 and r.json()["payment_status"] == "PENDING"
        assert (await _order(db, shop, j["order_number"])).status == "PENDING_PAYMENT"

    async def test_refresh_poll_without_provider_confirmation_stays_pending(self, db, client, shop):
        j = await _place(client, db, shop)
        r = await client.post(f"/v1/online/track/{j['tracking_token']}/payment/refresh")
        assert r.status_code == 200 and r.json()["payment"]["status"] == "PENDING"
        assert (await _order(db, shop, j["order_number"])).status == "PENDING_PAYMENT"

    async def test_hosted_checkout_page_lists_amount_and_three_outcomes(self, db, client, shop):
        j = await _place(client, db, shop)
        r = await client.get(f"/v1/online/simulated-checkout/{j['payment']['reference']}")
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert "SIMULATED" in r.text and "success" in r.text and "fail" in r.text and "cancel" in r.text
        assert r.headers.get("referrer-policy") == "no-referrer"

    async def test_hosted_checkout_csp_form_action_allows_only_the_validated_return_origin(self, db, client, shop):
        """Chrome applies form-action to the redirect after the POST, so 'self' alone blocks the 303 back."""
        j = await _place(client, db, shop)
        r = await client.get(f"/v1/online/simulated-checkout/{j['payment']['reference']}")
        csp = r.headers["content-security-policy"]
        assert f"form-action 'self' {GOOD_ORIGIN}" in csp
        assert "*" not in csp.split("form-action", 1)[1]

    async def test_hosted_checkout_success_settles_through_signed_webhook_and_redirects_to_origin(self, db, client, shop):
        j = await _place(client, db, shop)
        ref = j["payment"]["reference"]
        r = await client.post(f"/v1/online/simulated-checkout/{ref}/success", follow_redirects=False)
        assert r.status_code == 303
        loc = r.headers["location"]
        assert loc.startswith(GOOD_ORIGIN + "/") and ref in loc and "result=success" in loc
        o = await _order(db, shop, j["order_number"])
        assert o.status == "NEW" and o.payment_status == "PAID"

    async def test_hosted_checkout_fail_and_cancel(self, db, client, shop):
        for outcome, st in (("fail", "FAILED"), ("cancel", "CANCELLED")):
            j = await _place(client, db, shop)
            r = await client.post(f"/v1/online/simulated-checkout/{j['payment']['reference']}/{outcome}",
                                  follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"].startswith(GOOD_ORIGIN + "/")
            o = await _order(db, shop, j["order_number"])
            assert o.status == "CANCELLED" and o.payment_status == st

    async def test_hosted_checkout_unknown_reference_404_and_bad_outcome_rejected(self, db, client, shop):
        assert (await client.get("/v1/online/simulated-checkout/NG-NOPE")).status_code == 404
        j = await _place(client, db, shop)
        r = await client.post(f"/v1/online/simulated-checkout/{j['payment']['reference']}/explode")
        assert r.status_code in (404, 422)

    async def test_authenticated_poll_settles_when_provider_reports_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        ref = j["payment"]["reference"]
        # The provider side records success (what a hosted page would do) without the webhook arriving.
        await db.execute(update(OnlinePayment).where(OnlinePayment.reference == ref)
                         .values(provider_status="SUCCESS"))
        await db.commit()
        r = await client.post(f"/v1/online/track/{j['tracking_token']}/payment/refresh")
        assert r.status_code == 200 and r.json()["payment"]["status"] == "PAID"
        o = await _order(db, shop, j["order_number"])
        assert o.status == "NEW" and o.payment_status == "PAID"
        # repeat poll + later webhook with the same facts must not double-pay
        await client.post(f"/v1/online/track/{j['tracking_token']}/payment/refresh")
        r = await _send(client, _event(ref, total=j["total_cents"]))
        assert r.json()["result"] == "FLAGGED_DUPLICATE_PAYMENT"
        assert (await _order(db, shop, j["order_number"])).payment_status == "PAID"

    async def test_poll_unknown_token_404(self, db, client, shop):
        r = await client.post("/v1/online/track/" + "a" * 43 + "/payment/refresh")
        assert r.status_code == 404


class TestReconciliation:
    async def test_manager_sees_paid_pending_and_flagged_only_for_own_business(self, db, client, shop, other):
        j = await _place(client, db, shop)
        await _send(client, _event(j["payment"]["reference"], total=j["total_cents"]))
        j2 = await _place(client, db, shop)  # stays pending
        jo = await _place(client, db, other)
        await _send(client, _event(jo["payment"]["reference"], total=jo["total_cents"]))
        rec = (await client.get("/v1/business/online-ordering/payments/reconciliation",
                                headers=_mgr(shop["biz"]))).json()
        nums = {r["order_number"] for r in rec["payments"]}
        assert j["order_number"] in nums and j2["order_number"] in nums
        refs = {r["reference"] for r in rec["payments"]}
        assert jo["payment"]["reference"] not in refs
        paid = next(r for r in rec["payments"] if r["order_number"] == j["order_number"])
        assert paid["status"] == "PAID" and paid["amount_cents"] == j["total_cents"] and paid["provider_reference"]
        assert paid["order_payment_status"] == "PAID" and paid["matches_order_total"] is True
        assert rec["totals"]["paid_cents"] == j["total_cents"] and rec["totals"]["paid_count"] == 1
        assert rec["totals"]["pending_count"] == 1

    async def test_requires_owner_or_manager(self, db, client, shop):
        # The fixture overrides the role dependency; drop the override to exercise the REAL guard.
        from backend.app.core import rbac
        from backend.app.main import app
        app.dependency_overrides.pop(rbac.require_owner_or_manager, None)
        r = await client.get("/v1/business/online-ordering/payments/reconciliation")
        assert r.status_code == 401

    async def test_location_and_date_filters(self, db, client, shop):
        await _place(client, db, shop)
        r = await client.get("/v1/business/online-ordering/payments/reconciliation", headers=_mgr(shop["biz"]),
                             params={"date_from": "2999-01-01"})
        assert r.status_code == 200 and r.json()["payments"] == []
        r = await client.get("/v1/business/online-ordering/payments/reconciliation", headers=_mgr(shop["biz"]),
                             params={"location_id": str(uuid.uuid4())})
        assert r.status_code == 200 and r.json()["payments"] == []


class TestUnchangedPaths:
    async def test_cash_online_order_unchanged_and_creates_no_payment_session(self, db, client, shop):
        await _enable(db, shop)
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop))
        assert r.status_code == 201
        j = r.json()
        assert j["status"] == "NEW" and j["payment_status"] == "UNPAID" and j["payment"] is None
        assert (await db.execute(select(func.count(OnlinePayment.id)).where(
            OnlinePayment.business_id == shop["biz"].id))).scalar_one() == 0

    async def test_old_clients_without_return_origin_can_still_place_card_orders(self, db, client, shop):
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_order_body(shop, payment_method="CARD"))
        assert r.status_code == 201 and r.json()["status"] == "NEW"


class TestProviderRoutingAndBenignDuplicates:
    async def test_same_provider_charge_notified_twice_is_benign_not_flagged(self, db, client, shop):
        j = await _place(client, db, shop)
        ref = j["payment"]["reference"]
        a = _event(ref, total=j["total_cents"])
        b = _event(ref, total=j["total_cents"])
        a["provider_reference"] = b["provider_reference"] = "chr_same_charge"
        assert (await _send(client, a)).json()["result"] == "PAID"
        assert (await _send(client, b)).json()["result"] == "DUPLICATE_NOTIFICATION"
        assert (await _payment(db, shop, j["order_number"])).flag_reason is None

    async def test_real_provider_webhook_may_only_settle_its_own_business(self, db, client, shop, other):
        """routes_payments._mark_online_paid: the webhook URL's business (whose secret verified the call)
        scopes the settlement, so business B's secret cannot settle business A's payment."""
        from backend.app.api.v1.routes_payments import _mark_online_paid
        j = await _place(client, db, shop)
        result = {"reference": "chr_abc", "amount_cents": j["total_cents"], "currency": "ZAR"}
        ref = "online_pay:" + j["payment"]["reference"]
        await db.execute(update(OnlinePayment).where(OnlinePayment.reference == j["payment"]["reference"])
                         .values(provider="YOCO"))
        await db.commit()
        async with get_session_factory()() as s:
            await _mark_online_paid(s, ref, other["biz"].id, "Yoco", result)  # wrong tenant
        assert (await _order(db, shop, j["order_number"])).payment_status == "PENDING"
        async with get_session_factory()() as s:
            await _mark_online_paid(s, ref, shop["biz"].id, "Yoco", result)   # right tenant
        o = await _order(db, shop, j["order_number"])
        assert o.status == "NEW" and o.payment_status == "PAID" and o.payment_reference == "chr_abc"
        async with get_session_factory()() as s:
            await _mark_online_paid(s, ref, shop["biz"].id, "Yoco", result)   # provider retries: idempotent
        n = (await db.execute(select(func.count(OnlinePaymentEvent.id)).where(
            OnlinePaymentEvent.provider == "YOCO", OnlinePaymentEvent.event_id == "chr_abc:PAID"))).scalar_one()
        assert n == 1

    async def test_capitec_configured_business_fails_closed_and_cancels_the_order(self, db, client, shop):
        await _enable(db, shop, provider="CAPITEC")
        r = await client.post(f"/v1/online/{shop['biz'].slug}/orders", json=_online_body(shop))
        assert r.status_code == 503 and r.json()["error"]["code"] == "PAYMENT_PROVIDER_UNAVAILABLE"
        o = (await db.execute(select(Order).where(Order.business_id == shop["biz"].id)
                              .execution_options(populate_existing=True))).scalar_one()
        assert o.status == "CANCELLED" and o.payment_status == "FAILED"

    async def test_staff_cancel_of_pending_payment_order_flags_a_late_payment(self, db, client, shop):
        j = await _place(client, db, shop)
        o = await _order(db, shop, j["order_number"])
        r = await client.post(f"/v1/business/orders/{o.id}/status", headers=_mgr(shop["biz"]),
                              json={"status": "CANCELLED", "reason": "customer asked"})
        assert r.status_code == 200, r.text
        assert (await _payment(db, shop, j["order_number"])).status == "CANCELLED"
        late = await _send(client, _event(j["payment"]["reference"], total=j["total_cents"]))
        assert late.json()["result"] == "FLAGGED_AFTER_CLOSE"
        assert (await _order(db, shop, j["order_number"])).status == "CANCELLED"


class TestSummaryExcludesUnpaidOnlineOrders:
    async def test_pending_payment_order_is_not_counted_as_a_sale_until_paid(self, db, client, shop):
        j = await _place(client, db, shop)
        s0 = (await client.get("/v1/business/online-ordering/summary", headers=_mgr(shop["biz"]))).json()
        assert s0["online_orders"] == 0 and s0["online_sales_cents"] == 0 and s0["online_open_orders"] == 0
        await _send(client, _event(j["payment"]["reference"], total=j["total_cents"]))
        s1 = (await client.get("/v1/business/online-ordering/summary", headers=_mgr(shop["biz"]))).json()
        assert s1["online_orders"] == 1 and s1["online_sales_cents"] == j["total_cents"]


class TestManualPaymentCannotBypassPendingOnlinePayment:
    async def test_patch_payment_on_pending_payment_order_is_409(self, db, client, shop):
        j = await _place(client, db, shop)
        o = await _order(db, shop, j["order_number"])
        assert o.status == "PENDING_PAYMENT"
        r = await client.patch(f"/v1/business/orders/{o.id}/payment", headers=_mgr(shop["biz"]),
                               json={"payment_status": "PAID", "payment_method": "MANUAL"})
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "ORDER_PENDING_ONLINE_PAYMENT"
        assert (await _order(db, shop, j["order_number"])).payment_status != "PAID"


class TestLockOrdering:
    async def test_apply_event_does_not_hold_the_payment_lock_while_waiting_for_the_order(self, db, client, shop):
        """L2: staff cancel locks order -> payment; apply_event must also take the order lock
        first. Session A holds the order lock (as the cancel route does); webhook B blocks on it.
        A must still be able to lock the payment row NOWAIT -- if B had already locked the
        payment (old order: payment -> order) that would fail, i.e. a deadlock in the making."""
        import asyncio
        from sqlalchemy import text
        from backend.app.payments.online import apply_event

        j = await _place(client, db, shop)
        o = await _order(db, shop, j["order_number"])
        ref = j["payment"]["reference"]
        factory = get_session_factory()

        async def webhook():
            async with factory() as s:
                return await apply_event(
                    s, provider="SIMULATED", event_id=uuid.uuid4().hex, reference=ref, outcome="PAID",
                    amount_cents=j["total_cents"], currency="ZAR", provider_reference="sim-1")

        async with factory() as a:
            await a.execute(select(Order).where(Order.id == o.id).with_for_update())
            task = asyncio.create_task(webhook())
            for _ in range(100):
                await asyncio.sleep(0.05)
                waiting = (await a.execute(text(
                    "select count(*) from pg_stat_activity where wait_event_type='Lock' "
                    "and datname=current_database()"))).scalar_one()
                if waiting:
                    break
            assert waiting, "webhook never blocked on the order lock"
            got = await a.execute(select(OnlinePayment.id).where(
                OnlinePayment.order_id == o.id).with_for_update(nowait=True))
            assert got.scalar_one() is not None
            await a.commit()
        assert await asyncio.wait_for(task, 10) == "PAID"

    async def test_concurrent_staff_cancel_and_webhook_never_deadlock(self, db, client, shop):
        import asyncio
        results = []
        for _ in range(4):
            j = await _place(client, db, shop)
            o = await _order(db, shop, j["order_number"])
            cancel = client.post(f"/v1/business/orders/{o.id}/status", headers=_mgr(shop["biz"]),
                                 json={"status": "CANCELLED", "reason": "race"})
            hook = _send(client, _event(j["payment"]["reference"], total=j["total_cents"]))
            c, h = await asyncio.gather(cancel, hook)
            results.append((c.status_code, h.status_code))
            assert c.status_code in (200, 409), c.text
            assert h.status_code == 200, h.text
