"""
Owner/manager per-location settings API (PATCH /v1/business/locations/{id}),
real Postgres through the real app: weekly hours (NULL = not set), online
open/paused/closed + reopen, prep time, validated printer profile; and that
changing one location never touches the other, and public ordering obeys it.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from shared.models.audit import AuditEvent
from shared.models.location import BusinessLocation
from tests.integration.test_multilocation_pos_realdb import _tenant, aicha, rival  # noqa: F401
from tests.integration.test_multilocation_pos_security_realdb import MGR, U1, _code, _h, client  # noqa: F401
from tests.integration.test_online_ordering_realdb import _order_body, _drop  # noqa: F401

pytestmark = pytest.mark.asyncio

LOC = "/v1/business/locations"
FULL_WEEK = {d: {"open": "09:00", "close": "17:00"} for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}


def _mgr(t):
    return _h(t, MGR, "MANAGER")


async def _get(client, t, loc):
    rows = (await client.get(LOC, headers=_mgr(t))).json()
    return next(r for r in rows if r["id"] == str(loc.id))


class TestHoursAreNeverInvented:
    async def test_new_locations_have_no_hours_and_no_prep(self, client, aicha):
        for loc in (aicha["dubai"], aicha["summer"]):
            row = await _get(client, aicha, loc)
            assert row["hours"] is None and row["prep_minutes"] is None and row["printer_profile"] is None
            assert row["online_mode"] == "open"

    async def test_set_weekly_hours_then_return_to_not_set(self, client, aicha):
        r = await client.patch(f"{LOC}/{aicha['dubai'].id}", headers=_mgr(aicha), json={"hours": FULL_WEEK})
        assert r.status_code == 200 and r.json()["hours"]["mon"] == {"open": "09:00", "close": "17:00"}
        # a closed day is an explicit null day
        r = await client.patch(f"{LOC}/{aicha['dubai'].id}", headers=_mgr(aicha),
                               json={"hours": {**FULL_WEEK, "sun": None}})
        assert r.json()["hours"]["sun"] is None
        r = await client.patch(f"{LOC}/{aicha['dubai'].id}", headers=_mgr(aicha), json={"use_business_hours": True})
        assert r.json()["hours"] is None
        # the other location never changed
        assert (await _get(client, aicha, aicha["summer"]))["hours"] is None

    @pytest.mark.parametrize("hours", [
        {"mon": {"open": "25:00", "close": "17:00"}},
        {"mon": {"open": "9:00", "close": "17:00"}},
        {"funday": {"open": "09:00", "close": "17:00"}},
        {"mon": {"open": "09:00", "close": "17:00", "extra": 1}},
        {"mon": {"open": "09:00"}},
    ])
    async def test_bad_hours_are_422(self, client, aicha, hours):
        r = await client.patch(f"{LOC}/{aicha['dubai'].id}", headers=_mgr(aicha), json={"hours": hours})
        assert r.status_code == 422, r.text


class TestOnlineModeAndPrep:
    async def test_pause_close_reopen_one_location_leaves_the_other_alone(self, client, aicha):
        d, s = aicha["dubai"], aicha["summer"]
        url = f"/v1/online/{aicha['biz'].slug}"

        async def order(loc):
            return await client.post(f"{url}/orders", json=_order_body(aicha, location_slug=loc.slug))

        r = await client.patch(f"{LOC}/{d.id}", headers=_mgr(aicha), json={"online_mode": "paused"})
        assert r.status_code == 200 and r.json()["online_mode"] == "paused" and r.json()["online_paused"] is True
        assert (await order(d)).status_code == 409
        assert (await order(s)).status_code == 201
        r = await client.patch(f"{LOC}/{d.id}", headers=_mgr(aicha), json={"online_mode": "closed"})
        assert r.json()["online_mode"] == "closed" and r.json()["online_enabled"] is False
        assert r.json()["online_paused"] is False
        assert (await order(d)).status_code == 409
        assert (await order(s)).status_code == 201
        menu = (await client.get(f"{url}/menu", params={"location": d.slug})).json()
        assert menu["status"]["accepting_orders"] is False
        r = await client.patch(f"{LOC}/{d.id}", headers=_mgr(aicha), json={"online_mode": "open"})
        assert r.json()["online_mode"] == "open" and r.json()["online_enabled"] and not r.json()["online_paused"]
        assert (await order(d)).status_code == 201
        assert (await _get(client, aicha, s))["online_mode"] == "open"

    async def test_closing_a_location_via_raw_flags_still_works_and_reports_mode(self, client, aicha):
        r = await client.patch(f"{LOC}/{aicha['summer'].id}", headers=_mgr(aicha), json={"online_enabled": False})
        assert r.json()["online_mode"] == "closed"
        r = await client.patch(f"{LOC}/{aicha['summer'].id}", headers=_mgr(aicha),
                               json={"online_enabled": True, "online_paused": True})
        assert r.json()["online_mode"] == "paused"

    async def test_unknown_mode_is_422(self, client, aicha):
        r = await client.patch(f"{LOC}/{aicha['summer'].id}", headers=_mgr(aicha), json={"online_mode": "lunch"})
        assert r.status_code == 422

    async def test_prep_time_set_clear_and_range(self, client, aicha):
        u = f"{LOC}/{aicha['dubai'].id}"
        assert (await client.patch(u, headers=_mgr(aicha), json={"prep_minutes": 15})).json()["prep_minutes"] == 15
        assert (await client.patch(u, headers=_mgr(aicha), json={"clear_prep_minutes": True})).json()["prep_minutes"] is None
        for bad in (0, 241, -1):
            assert (await client.patch(u, headers=_mgr(aicha), json={"prep_minutes": bad})).status_code == 422
        assert (await _get(client, aicha, aicha["summer"]))["prep_minutes"] is None


class TestPrinterProfile:
    PROFILE = {"protocol": "escpos", "paper_width_mm": 80, "cutter": True, "bridge_printer": "KITCHEN",
               "drawer": {"enabled": True, "pin": 5, "on_ms": 50, "off_ms": 500}}

    async def test_valid_profile_round_trips_and_is_per_location(self, client, aicha):
        r = await client.patch(f"{LOC}/{aicha['dubai'].id}", headers=_mgr(aicha), json={"printer_profile": self.PROFILE})
        assert r.status_code == 200, r.text
        assert r.json()["printer_profile"] == self.PROFILE
        assert (await _get(client, aicha, aicha["summer"]))["printer_profile"] is None
        r = await client.patch(f"{LOC}/{aicha['summer'].id}", headers=_mgr(aicha),
                               json={"printer_profile": {"protocol": "browser", "paper_width_mm": 58}})
        assert r.json()["printer_profile"] == {"protocol": "browser", "paper_width_mm": 58}

    @pytest.mark.parametrize("bad", [
        {"protocol": "bluetooth"},
        {"paper_width_mm": 70},
        {"cutter": "maybe"},
        {"bridge_printer": ""},
        {"bridge_printer": "x" * 200},
        {"drawer": {"enabled": True, "pin": 3}},
        {"drawer": {"enabled": True, "pin": 2, "on_ms": 0}},
        {"drawer": {"enabled": True, "pin": 2, "on_ms": 600}},
        {"drawer": {"enabled": True, "pin": 2, "off_ms": 600}},
        {"drawer": {"enabled": "yes"}},
        {"drawer": {"enabled": True, "surprise": 1}},
    ])
    async def test_invalid_profiles_are_422_and_store_nothing(self, client, aicha, bad):
        r = await client.patch(f"{LOC}/{aicha['dubai'].id}", headers=_mgr(aicha), json={"printer_profile": bad})
        assert r.status_code == 422, r.text
        assert (await _get(client, aicha, aicha["dubai"]))["printer_profile"] is None


class TestTenancyAndAudit:
    async def test_cannot_patch_another_tenants_location(self, client, aicha, rival):
        r = await client.patch(f"{LOC}/{rival['dubai'].id}", headers=_mgr(aicha), json={"online_mode": "closed"})
        assert r.status_code == 404
        assert (await _get(client, rival, rival["dubai"]))["online_mode"] == "open"

    async def test_changes_are_audited(self, db, client, aicha):
        await client.patch(f"{LOC}/{aicha['dubai'].id}", headers=_mgr(aicha), json={"online_mode": "paused"})
        ev = (await db.execute(select(AuditEvent).where(
            AuditEvent.business_id == aicha["biz"].id, AuditEvent.action == "location.settings.updated"))).scalars().all()
        assert ev and ev[-1].actor_user_id == MGR and ev[-1].diff_json["online_paused"] is True

    async def test_route_is_owner_or_manager_only(self):
        from backend.app.core import rbac
        from backend.app.main import app
        route = next(r for r in app.routes if getattr(r, "path", "") == f"{LOC}/{{location_id}}"
                     and "PATCH" in r.methods)
        calls = {d.call for d in route.dependant.dependencies}
        assert rbac.require_owner_or_manager in calls
