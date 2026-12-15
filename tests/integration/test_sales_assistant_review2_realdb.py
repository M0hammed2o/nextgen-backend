"""
Second review round: N1 (a contact-detail change withdraws the consent that belonged to the old contact point), the
re-score drift after redaction, and the documented semantics of a qualification clear. Real Postgres.
"""
from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import select, update

from admin_api.app.sales import compliance, crm, identity, service
from admin_api.app.sales import qualification as qual
from backend.app.core.security import create_admin_access_token
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import SalesCall, SalesConsentRecord, SalesLead, SalesLeadNote, SalesQualification
from tests.integration.test_sales_assistant_realdb import (  # noqa: F401  (fixtures + helpers shared with the base module)
    BASE,
    EXPIRES,
    PAST,
    T0,
    _admin,
    _client,
    _keys,
    _lead,
    _verify,
    clean,
)


def _hdr(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


async def _codes(db, lead_id):
    lead = await service.get_lead(db, lead_id)
    st = await compliance.get_settings_row(db)
    return (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes


# ── N1 ───────────────────────────────────────────────────────────────────────

async def test_changing_the_phone_withdraws_voice_consent_and_the_lead_stops_being_callable(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, phone="+27825550901", email="n1@example.test")
    mail = await service.add_consent(db, lead, {"channel": "EMAIL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                                "evidence_reference": "e", "obtained_at": PAST, "expires_at": EXPIRES}, None)
    await _verify(db, mail)
    await db.commit()
    lead_id, mail_id = lead.id, mail.id
    assert await _codes(db, lead_id) == []                                     # callable for number A
    async with _client() as c:
        h = _hdr(admin)
        r = await c.patch(f"{BASE}/leads/{lead_id}", headers=h, json={"phone": "082 555 0902"})
        assert r.status_code == 200, r.text
        assert r.json()["consents_withdrawn"] == 1                            # the voice consent only
        # the same number written differently is not a change
        r = await c.patch(f"{BASE}/leads/{lead_id}", headers=h, json={"phone": "+27 82 555 0902"})
        assert r.json()["consents_withdrawn"] == 0
        # an unrelated edit withdraws nothing
        assert (await c.patch(f"{BASE}/leads/{lead_id}", headers=h, json={"next_action": "x"})).json()["consents_withdrawn"] == 0
    assert "NO_LAWFUL_BASIS" in await _codes(db, lead_id)
    lead = await service.get_lead(db, lead_id)
    await db.refresh(lead)                                                      # the HTTP calls used other sessions
    assert lead.status == "CONTACT_NOT_PERMITTED"
    statuses = {r.channel: r.status for r in (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.lead_id == lead_id))).scalars().all()}
    assert statuses == {"VOICE_CALL": "WITHDRAWN", "EMAIL": "GRANTED"}
    ev = (await db.execute(select(AuditEvent).where(AuditEvent.action == "sales.lead.contact_change_consents_withdrawn"))).scalar_one()
    assert ev.actor_user_id == admin.id and ev.diff_json["count"] == 1 and ev.diff_json["fields"] == ["phone"]
    assert "5550901" not in json.dumps(ev.diff_json) and "5550902" not in json.dumps(ev.diff_json)
    tl = (await db.execute(select(SalesLeadNote).where(SalesLeadNote.lead_id == lead_id, SalesLeadNote.event_type == "CONSENT_WITHDRAWN"))).scalars().all()
    assert tl and tl[0].meta["reason"] == "CONTACT_DETAIL_CHANGED"
    # fresh consent for the new number makes it callable again
    rec = await service.add_consent(db, lead, {"channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                               "evidence_reference": "new", "obtained_at": PAST, "expires_at": EXPIRES}, None)
    await _verify(db, rec)
    await db.commit()
    assert await _codes(db, lead_id) == []
    # an e-mail change withdraws the e-mail consent; clearing the phone withdraws the new voice consent
    async with _client() as c:
        r = await c.patch(f"{BASE}/leads/{lead_id}", headers=_hdr(admin), json={"email": "other@example.test"})
        assert r.json()["consents_withdrawn"] == 1
        r = await c.patch(f"{BASE}/leads/{lead_id}", headers=_hdr(admin), json={"phone": None})
        assert r.json()["consents_withdrawn"] == 1
    assert (await db.execute(select(SalesConsentRecord.status).where(SalesConsentRecord.id == mail_id))).scalar_one() == "WITHDRAWN"


async def test_service_level_update_reports_the_withdrawal(db, clean):
    lead = await _lead(db, phone="+27825550911")
    await service.update_lead(db, lead, {"phone": "+27825550912"}, None)
    assert lead.consents_withdrawn == 1


# ── Re-score drift ───────────────────────────────────────────────────────────

async def _call_row(db, lead, *, problems, system, when):
    call = SalesCall(lead_id=lead.id, mode="SIMULATION", provider="mock", status="COMPLETED", outcome="INTERESTED", started_at=when,
                     transcript_enc=identity.enc("[]"), transcript_purge_after=when + timedelta(days=90))
    db.add(call)
    await db.flush()
    db.add(SalesQualification(
        lead_id=lead.id, call_id=call.id, source="CALL", product="POS", decision_maker=True, timeline_bucket="SHORT",
        problems_enc=qual.enc_list(problems), current_system_enc=identity.enc(system), problems_count=len(problems),
        current_system_flag=qual.system_flag(system), business_type_known=True, created_at=when,
        business_description_enc=identity.enc("a restaurant")))
    await db.flush()


async def test_two_call_lead_scores_the_same_before_and_after_redaction(db, clean):
    lead = await _lead(db, consent=False)
    await _call_row(db, lead, problems=["slow orders"], system="we use a spreadsheet", when=T0)                      # replaceable
    await _call_row(db, lead, problems=["slow orders"], system="Square POS", when=T0 + timedelta(days=4))          # newest: not replaceable
    await db.commit()
    lead = await service.get_lead(db, lead.id)
    lead.interest_level = "MEDIUM"
    before = await crm.rescore(db, lead)
    await db.commit()
    res = await service.purge_expired(db, T0 + timedelta(days=100))
    await db.commit()
    assert res["qualifications_redacted"] == 2
    lead = await service.get_lead(db, lead.id)
    after = await crm.rescore(db, lead)
    assert (after.score, after.band) == (before.score, before.band), (before, after)
    # the same stated problem in two calls counts once; the newest system answer decides "replaceable"
    by = {r["criterion"]: r["points"] for r in after.reasons}
    assert by["problems"] == 8 and by["current_system"] == 5


async def test_a_redacted_rescore_does_not_fabricate_a_hot_fit_handoff(db, clean):
    lead = await _lead(db, consent=False)
    await _call_row(db, lead, problems=["a"], system="spreadsheet", when=T0)
    await _call_row(db, lead, problems=["a"], system="Square", when=T0 + timedelta(days=4))
    await db.commit()
    lead = await service.get_lead(db, lead.id)
    lead.interest_level = "MEDIUM"
    before = await crm.rescore(db, lead)
    await service.purge_expired(db, T0 + timedelta(days=100))
    await db.commit()
    lead = await service.get_lead(db, lead.id)
    after = await crm.rescore(db, lead)
    assert before.band == after.band
    merged = await crm.current_qualification(db, lead.id)
    assert crm.auto_handoff_reason(outcome="INTERESTED", human_requested=False, lead=lead, merged=merged) == \
        (None if after.band != "HOT" else "HOT_FIT")


# ── Clear semantics (documented): history keeps the text ─────────────────────

async def test_a_clear_resets_the_merged_view_but_earlier_entries_keep_their_text(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, consent=False)
    async with _client() as c:
        h = _hdr(admin)
        url = f"{BASE}/leads/{lead.id}/qualification"
        await c.put(url, headers=h, json={"current_system": "old spreadsheet"})
        await c.put(url, headers=h, json={"current_system": None})
        got = (await c.get(url, headers=h)).json()
    assert got["qualification"]["current_system"] is None
    assert any(e["current_system"] == "old spreadsheet" for e in got["entries"])      # history, by design (append-only)
