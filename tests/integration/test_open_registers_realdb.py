"""
Staff-visible list of OPEN registers at a location, and opener fields on
TillSessionResponse (Ai-CHA final integration, 2026-12-17), real Postgres.

GET /v1/business/pos/till/open-registers?location_id=...
- business comes from the JWT only; the location is validated against it
  (another tenant's location -> 404/422, never a leak);
- only OPEN sessions at that location;
- the response carries only id, register name, location, opener and opened_at
  (no float, expected cash, variance or notes), so STAFF can pick a register
  to join without seeing drawer figures.
"""
from __future__ import annotations

import pytest

from tests.integration.test_multilocation_pos_realdb import aicha, rival  # noqa: F401
from tests.integration.test_multilocation_pos_security_realdb import (  # noqa: F401
    MGR, U1, U2, _h, _open, client,
)

pytestmark = pytest.mark.asyncio

POS = "/v1/business/pos"
ALLOWED_KEYS = {"id", "register_name", "location_id", "location_name",
                "opened_by_user_id", "opened_by_name", "opened_at"}


async def _list(client, t, loc, user=U2, role="STAFF"):
    return await client.get(f"{POS}/till/open-registers", params={"location_id": str(loc.id)},
                            headers=_h(t, user, role))


class TestOpenRegisters:
    async def test_till_open_response_carries_opener(self, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=U1, register="Front")
        assert till["opened_by_user_id"] == str(U1)
        assert "opened_by_name" in till

    async def test_staff_lists_open_registers_at_location_only(self, client, aicha):
        a = await _open(client, aicha, aicha["dubai"], user=U1, register="Front")
        b = await _open(client, aicha, aicha["dubai"], user=MGR, role="MANAGER", register="Back")
        await _open(client, aicha, aicha["summer"], user=MGR, role="MANAGER", register="Main")
        r = await _list(client, aicha, aicha["dubai"])
        assert r.status_code == 200, r.text
        rows = r.json()
        assert {x["id"] for x in rows} == {a["id"], b["id"]}
        for x in rows:
            assert set(x) == ALLOWED_KEYS, x  # no drawer figures for STAFF
            assert x["location_id"] == str(aicha["dubai"].id)
        assert {x["opened_by_user_id"] for x in rows} == {str(U1), str(MGR)}

    async def test_closed_register_is_not_listed(self, client, aicha):
        till = await _open(client, aicha, aicha["dubai"], user=U1)
        r = await client.post(f"{POS}/till/{till['id']}/close", headers=_h(aicha, U1, loc=aicha["dubai"]),
                              json={"counted_cash_cents": 10000})
        assert r.status_code == 200, r.text
        r = await _list(client, aicha, aicha["dubai"])
        assert r.status_code == 200 and r.json() == []

    async def test_other_tenants_location_is_refused_and_not_leaked(self, client, aicha, rival):
        await _open(client, rival, rival["dubai"], user=U1)
        r = await client.get(f"{POS}/till/open-registers", params={"location_id": str(rival["dubai"].id)},
                             headers=_h(aicha, U2))
        assert r.status_code in (404, 422), r.text

    async def test_location_is_required(self, client, aicha):
        r = await client.get(f"{POS}/till/open-registers", headers=_h(aicha, U2))
        assert r.status_code == 422, r.text
