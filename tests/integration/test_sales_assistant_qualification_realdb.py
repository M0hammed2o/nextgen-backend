"""
Area A (migration 0088): qualification persistence, fit score and the consultant hand-off queue.
Real Postgres; shares helpers with test_sales_assistant_realdb.py. Nothing is sent or dialled.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select, text

from admin_api.app.sales import crm, service
from admin_api.app.sales import qualification as qual
from backend.app.core.errors import AppError
from backend.app.core.security import create_admin_access_token
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import SalesQualification
from tests.integration.test_sales_assistant_realdb import (  # noqa: F401  (fixtures + helpers shared with the base module)
    BASE,
    _admin,
    _call,
    _client,
    _keys,
    _lead,
    clean,
)


def _hdr(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


async def test_a_call_persists_encrypted_structured_discovery_and_a_fit_score(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, assigned_admin_user_id=admin.id)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", actor=admin.id)
    assert call.outcome == "DEMO_CONFIRMED"
    q = (await db.execute(select(SalesQualification).where(SalesQualification.call_id == call.id))).scalar_one()
    raw = (await db.execute(text("SELECT business_description_enc, current_system_enc, problems_enc FROM sales_qualifications "
                                 "WHERE id=:i"), {"i": q.id})).one()
    assert all(v is not None and v.startswith("enc1:") for v in raw)       # nothing in clear
    assert q.product == "POS" and q.decision_maker is True
    rows = (await db.execute(select(SalesQualification).where(SalesQualification.lead_id == lead.id))).scalars().all()
    m = qual.merge_qualification(rows)
    assert m["business_description"] and m["current_system"] and m["problems"]
    await db.refresh(lead)
    assert lead.fit_score and lead.fit_band in ("HOT", "WARM") and lead.fit_criteria_version == "fit-v1"
    assert sum(r["points"] for r in lead.fit_reasons) == lead.fit_score
    assert lead.handoff_status == "READY" and lead.handoff_reason == "DEMO_BOOKED"


async def test_calls_without_discovery_write_no_qualification_row(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "NO_ANSWER")
    assert (await db.execute(select(func.count(SalesQualification.id)))).scalar_one() == 0
    await db.refresh(lead)
    assert lead.handoff_status == "NONE"


async def test_a_human_request_lands_in_the_consultant_queue(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "HUMAN_REQUEST")
    await db.refresh(lead)
    assert lead.handoff_status == "READY" and lead.handoff_reason == "HUMAN_REQUESTED"


async def test_opted_out_lead_is_never_queued_and_cannot_be_sent_to_a_consultant(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "OPT_OUT_MID_CALL")
    await db.refresh(lead)
    assert lead.do_not_contact and lead.handoff_status == "NONE" and lead.fit_band == "DISQUALIFIED" and lead.fit_score == 0
    with pytest.raises(AppError) as e:
        await crm.handoff_action(db, lead, "ready", None)
    assert e.value.code == "DO_NOT_CONTACT"


async def test_opting_out_closes_an_open_handoff(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "HUMAN_REQUEST")
    lead = await service.get_lead(db, lead.id, for_update=True)
    assert lead.handoff_status == "READY"
    await service.mark_do_not_contact(db, lead, "OPT_OUT_REQUEST", None)
    await db.commit()
    assert lead.handoff_status == "NONE" and lead.handoff_reason == "DO_NOT_CONTACT"


async def test_handoff_http_flow_queue_packet_claim_complete_and_read_audit(db, clean):
    a = await _admin(db)
    b = await _admin(db)
    lead = await _lead(db, contact_name="Thandi Test", contact_provenance="Trade show card", email="thandi@example.test",
                       phone="+27825550142")
    await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", actor=a.id)
    async with _client() as c:
        h = _hdr(a)
        q = (await c.get(f"{BASE}/handoff", headers=h)).json()
        assert q["total"] == 1
        item = q["data"][0]
        assert item["lead"]["id"] == str(lead.id) and item["fit"]["band"] in ("HOT", "WARM")
        assert item["qualification"]["problems"] and item["latest_call"]["summary"]
        assert "+27825550142" not in json.dumps(item) and item["lead"]["phone_masked"].endswith("0142")   # list view stays masked
        pk = (await c.get(f"{BASE}/leads/{lead.id}/handoff-packet", headers=h)).json()
        assert pk["contact"]["email"] == "thandi@example.test" and pk["contact"]["name"] == "Thandi Test"
        assert pk["qualification"]["decision_maker"] is True and pk["fit"]["reasons"] and pk["kb_version"]
        assert pk["contact_permission"]["voice_consent_valid"] is True and pk["calls"] and pk["handoff"]["status"] == "READY"
        r = await c.post(f"{BASE}/leads/{lead.id}/handoff", headers=h, json={"action": "claim"})
        assert r.json()["handoff"]["status"] == "CLAIMED" and r.json()["assigned_admin_user_id"] == str(a.id)
        r = await c.post(f"{BASE}/leads/{lead.id}/handoff", headers=_hdr(b), json={"action": "claim"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "INVALID_HANDOFF_TRANSITION"
        assert (await c.get(f"{BASE}/handoff?status=READY", headers=h)).json()["total"] == 0
        assert (await c.get(f"{BASE}/handoff?status=OPEN&assignee=me", headers=h)).json()["total"] == 1
        assert (await c.get(f"{BASE}/handoff?status=OPEN&assignee=unassigned", headers=h)).json()["total"] == 0
        assert (await c.get(f"{BASE}/handoff?status=NOPE", headers=h)).status_code == 422
        r = await c.post(f"{BASE}/leads/{lead.id}/handoff", headers=h, json={"action": "complete"})
        assert r.json()["handoff"]["status"] == "COMPLETED"
        assert (await c.post(f"{BASE}/leads/{lead.id}/handoff", headers=h, json={"action": "nope"})).status_code == 422
    reads = (await db.execute(select(AuditEvent.action, AuditEvent.actor_user_id).where(AuditEvent.action.like("sales.read.%")))).all()
    assert ("sales.read.handoff_packet", a.id) in reads and ("sales.read.handoff_queue", a.id) in reads
    detail = (await db.execute(select(AuditEvent.diff_json).where(AuditEvent.action.like("sales.read.%")))).scalars().all()
    assert "Thandi" not in json.dumps(detail) and "example.test" not in json.dumps(detail)


async def test_manual_qualification_rescoring_and_validation(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, consent=False)
    async with _client() as c:
        h = _hdr(admin)
        r = await c.put(f"{BASE}/leads/{lead.id}/qualification", headers=h, json={})
        assert r.status_code == 422 and r.json()["error"]["code"] == "NOTHING_TO_RECORD"
        r = await c.put(f"{BASE}/leads/{lead.id}/qualification", headers=h, json={"timeline_bucket": "SOON"})
        assert r.status_code == 422
        r = await c.put(f"{BASE}/leads/{lead.id}/qualification", headers=h, json={
            "product": "POS", "business_type": "Takeaway", "current_system": "pen and paper",
            "problems": ["lost orders", "no stock view"], "decision_maker": True, "timeline_bucket": "IMMEDIATE",
            "open_questions": ["Does it print kitchen slips?"]})
        assert r.status_code == 200, r.text
        fit = r.json()["fit"]
        assert fit["score"] == 10 + 5 + 20 + 0 + 15 + 10 + 15 + 5 and fit["band"] == "HOT"
        got = (await c.get(f"{BASE}/leads/{lead.id}/qualification", headers=h)).json()
        assert got["qualification"]["problems"] == ["lost orders", "no stock view"] and got["entries"][0]["source"] == "MANUAL"
        assert (await c.get(f"{BASE}/qualification/criteria", headers=h)).json()["version"] == "fit-v1"
    raw = (await db.execute(text("SELECT problems_enc, current_system_enc FROM sales_qualifications"))).one()
    assert all(v.startswith("enc1:") for v in raw)


async def test_erasing_a_lead_erases_its_qualification(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    assert (await db.execute(select(func.count(SalesQualification.id)))).scalar_one() >= 1
    lead = await service.get_lead(db, lead.id, for_update=True)
    await service.erase_lead(db, lead, None)
    await db.commit()
    assert (await db.execute(select(func.count(SalesQualification.id)))).scalar_one() == 0
