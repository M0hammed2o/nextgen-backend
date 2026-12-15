"""
Area B (migration 0088): CRM completeness - notes + activity timeline (append-only, encrypted),
assignee filter and queue, exact phone / e-mail search by keyed hash, e-mail de-dupe, audited
duplicate merge, per-lead audit view, suppression check at CSV import.
Real Postgres; shares helpers with test_sales_assistant_realdb.py. Nothing is sent or dialled.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from admin_api.app.sales import crm, identity, merge, service
from backend.app.core.errors import AppError
from backend.app.core.security import create_admin_access_token
from shared.models.ai_emails import AiEmailLead
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesCall,
    SalesCampaign,
    SalesCampaignLead,
    SalesConsentRecord,
    SalesLead,
    SalesLeadNote,
)
from tests.integration.test_sales_assistant_realdb import (  # noqa: F401  (fixtures + helpers shared with the base module)
    BASE,
    PAST,
    SAST,
    T0,
    _admin,
    _call,
    _client,
    _keys,
    _lead,
    clean,
)


async def _strip_phone(db, lead):
    """_lead() always invents a number; a few merge tests need a lead that has none."""
    lead.phone_enc = lead.phone_hash = lead.phone_last4 = None
    await db.commit()


def _hdr(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


# ── Notes + activity timeline ────────────────────────────────────────────────

async def test_notes_are_encrypted_attributed_and_append_only(db, clean):
    a = await _admin(db)
    lead = await _lead(db)
    a_id, lead_id = a.id, lead.id          # a rollback below expires the ORM objects
    async with _client() as c:
        h = _hdr(a)
        r = await c.post(f"{BASE}/leads/{lead.id}/notes", headers=h, json={"body": "Owner Thandi prefers WhatsApp after 3pm"})
        assert r.status_code == 201, r.text
        note = r.json()
        assert note["kind"] == "NOTE" and note["author_admin_user_id"] == str(a.id) and note["created_at"]
        assert (await c.post(f"{BASE}/leads/{lead.id}/notes", headers=h, json={"body": "  "})).status_code == 422
        tl = (await c.get(f"{BASE}/leads/{lead.id}/timeline?kind=NOTE", headers=h)).json()
        assert [e["body"] for e in tl["data"]] == ["Owner Thandi prefers WhatsApp after 3pm"]
    raw = (await db.execute(text("SELECT body_enc FROM sales_lead_notes WHERE kind='NOTE'"))).scalar_one()
    assert raw.startswith("enc1:") and "Thandi" not in raw
    # append-only in the database itself: no UPDATE, no stand-alone DELETE
    with pytest.raises(DBAPIError):
        await db.execute(text("UPDATE sales_lead_notes SET body_enc = 'x' WHERE kind='NOTE'"))
    await db.rollback()
    with pytest.raises(DBAPIError):
        await db.execute(text("DELETE FROM sales_lead_notes WHERE kind='NOTE'"))
    await db.rollback()
    # ... but a lead's erasure (right to erasure) still removes its notes
    lead = await service.get_lead(db, lead_id, for_update=True)
    await service.erase_lead(db, lead, a_id)
    await db.commit()
    assert (await db.execute(select(func.count(SalesLeadNote.id)))).scalar_one() == 0


async def test_timeline_records_what_happened_without_personal_data(db, clean):
    a = await _admin(db)
    b = await _admin(db)
    lead = await _lead(db, consent=False, phone="+27825550177")
    rec = await service.add_consent(db, lead, {"channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                               "evidence_reference": "form-1", "obtained_at": PAST,
                                               "expires_at": PAST + timedelta(days=300)}, a.id)
    await service.verify_consent(db, rec, b.id)
    await service.update_lead(db, lead, {"assigned_admin_user_id": a.id, "status": "INTERESTED"}, a.id)
    await db.commit()
    await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", actor=a.id)
    async with _client() as c:
        tl = (await c.get(f"{BASE}/leads/{lead.id}/timeline", headers=_hdr(a))).json()["data"]
    types = [e["event_type"] for e in tl]
    for expected in ("LEAD_CREATED", "CONSENT_RECORDED", "CONSENT_VERIFIED", "ASSIGNED", "STATUS_CHANGED", "CALL_COMPLETED"):
        assert expected in types, types
    assert all(e["kind"] == "ACTIVITY" for e in tl)
    assert "5550177" not in json.dumps(tl) and "Synthetic" not in json.dumps([e["meta"] for e in tl])
    status = next(e for e in tl if e["event_type"] == "STATUS_CHANGED")
    assert status["meta"]["to"] == "INTERESTED" and status["author_admin_user_id"] == str(a.id)


# ── Assignee filter + queue ──────────────────────────────────────────────────

async def test_assignee_filter_and_queue(db, clean):
    a, b = await _admin(db), await _admin(db)
    mine1 = await _lead(db, consent=False, assigned_admin_user_id=a.id)
    mine2 = await _lead(db, consent=False, assigned_admin_user_id=a.id)
    theirs = await _lead(db, consent=False, assigned_admin_user_id=b.id)
    free = await _lead(db, consent=False)
    await db.execute(update(SalesLead).where(SalesLead.id == mine1.id).values(next_action="Call back", next_action_at=datetime.now(SAST) - timedelta(days=1)))
    await db.execute(update(SalesLead).where(SalesLead.id == mine2.id).values(next_action="Send info", next_action_at=datetime.now(SAST) + timedelta(days=5)))
    await db.commit()
    async with _client() as c:
        h = _hdr(a)
        ids = lambda r: {x["id"] for x in r.json()["data"]}   # noqa: E731
        assert ids(await c.get(f"{BASE}/leads?assignee=me", headers=h)) == {str(mine1.id), str(mine2.id)}
        assert ids(await c.get(f"{BASE}/leads?assignee={b.id}", headers=h)) == {str(theirs.id)}
        assert ids(await c.get(f"{BASE}/leads?assignee=unassigned", headers=h)) == {str(free.id)}
        assert (await c.get(f"{BASE}/leads?assignee=nobody", headers=h)).status_code == 422
        q = (await c.get(f"{BASE}/queue", headers=h)).json()          # default: my queue
        assert [x["id"] for x in q["data"]] == [str(mine1.id), str(mine2.id)]   # soonest action first
        assert q["total"] == 2 and q["data"][0]["overdue"] is True and q["data"][1]["overdue"] is False
        qb = (await c.get(f"{BASE}/queue?assignee={b.id}", headers=h)).json()
        assert [x["id"] for x in qb["data"]] == []                      # theirs has no next action
        r = await c.patch(f"{BASE}/leads/{free.id}", headers=h, json={"assigned_admin_user_id": str(uuid.uuid4())})
        assert r.status_code == 422 and r.json()["error"]["code"] == "ADMIN_NOT_FOUND"


async def test_opted_out_leads_are_not_in_a_queue(db, clean):
    a = await _admin(db)
    lead = await _lead(db, consent=False, assigned_admin_user_id=a.id)
    lead.next_action, lead.next_action_at = "Call", T0
    await db.commit()
    lead = await service.get_lead(db, lead.id, for_update=True)
    await service.mark_do_not_contact(db, lead, "OPT_OUT_REQUEST", a.id)
    await db.commit()
    async with _client() as c:
        assert (await c.get(f"{BASE}/queue", headers=_hdr(a))).json()["total"] == 0


# ── Exact search by keyed hash, e-mail de-dupe ───────────────────────────────

async def test_exact_phone_and_email_search_uses_the_lookup_hash(db, clean):
    a = await _admin(db)
    x = await _lead(db, consent=False, phone="082 555 0199", email="Owner@Example.test")
    await _lead(db, consent=False, phone="082 555 0198")
    async with _client() as c:
        h = _hdr(a)
        for phone in ("082 555 0199", "+27 82 555 0199", "0825550199", "+27 (0)82 555 0199"):
            r = await c.get(f"{BASE}/leads", params={"phone": phone}, headers=h)
            assert [l["id"] for l in r.json()["data"]] == [str(x.id)], phone
        assert (await c.get(f"{BASE}/leads", params={"phone": "082 555 0100"}, headers=h)).json()["total"] == 0
        assert (await c.get(f"{BASE}/leads", params={"phone": "not a number"}, headers=h)).status_code == 422
        r = await c.get(f"{BASE}/leads", params={"email": " OWNER@example.test "}, headers=h)
        assert [l["id"] for l in r.json()["data"]] == [str(x.id)]
        assert (await c.get(f"{BASE}/leads", params={"email": "other@example.test"}, headers=h)).json()["total"] == 0
        assert (await c.get(f"{BASE}/leads", params={"email": "bad"}, headers=h)).status_code == 422
        assert "+27825550199" not in json.dumps(r.json()) and "owner@example.test" not in json.dumps(r.json())


async def test_email_is_deduplicated_by_hash(db, clean):
    a = await _lead(db, consent=False, email="Shared@Example.test")
    with pytest.raises(service.DuplicateLead) as e:
        await _lead(db, consent=False, email="shared@example.TEST", business_name="Another Business Entirely")
    assert e.value.details["match"] == "e-mail address" and e.value.details["existing_lead_id"] == str(a.id)
    other = await _lead(db, consent=False, email="different@example.test")
    with pytest.raises(service.DuplicateLead):
        await service.update_lead(db, other, {"email": "SHARED@example.test"}, None)
    await db.rollback()
    # the unique index is the backstop for a race that slips past the application check
    with pytest.raises(IntegrityError):
        await db.execute(text("INSERT INTO sales_leads (id, business_name, business_name_key, email_hash, products_of_interest, "
                              "source, status, interest_level, demo_requested, do_not_contact, call_attempts, is_synthetic, "
                              "fit_reasons, handoff_status, created_at, updated_at) SELECT gen_random_uuid(), 'x', 'x', email_hash, "
                              "'[]'::jsonb, 'MANUAL', 'NEW', 'UNKNOWN', false, false, 0, false, '[]'::jsonb, 'NONE', now(), now() "
                              "FROM sales_leads WHERE email_hash IS NOT NULL LIMIT 1"))
    await db.rollback()


async def test_duplicate_suggestions(db, clean):
    a = await _admin(db)
    one = await _lead(db, consent=False, business_name="Durban Grill (Pty) Ltd", city="Durban", email="grill@example.test")
    two = await _lead(db, consent=False, business_name="Durban Grill", city="Umhlanga")        # same name key, other city
    three = await _lead(db, consent=False, business_name="Unrelated Cafe", city="Pretoria")
    async with _client() as c:
        r = (await c.get(f"{BASE}/leads/{one.id}/duplicates", headers=_hdr(a))).json()
    assert [x["id"] for x in r["data"]] == [str(two.id)] and "business name" in r["data"][0]["match"]
    assert str(three.id) not in json.dumps(r)


# ── Merge ────────────────────────────────────────────────────────────────────

async def test_merge_moves_everything_to_the_primary_and_is_audited(db, clean):
    a = await _admin(db)
    primary = await _lead(db, consent=False, business_name="Merge Primary Cafe", city="Durban")
    await _strip_phone(db, primary)
    dup = await _lead(db, business_name="Merge Dup Cafe", phone="+27825550123", email="dup@example.test",
                      contact_name="Sipho Test", contact_provenance="Business card", notes="Likes WhatsApp")
    await _call(db, dup, "INTERESTED_RESTAURANT_OWNER", actor=a.id)
    crm.add_note(db, dup, "A note on the duplicate", a.id)
    await db.commit()
    dup_id, dup_consents = dup.id, (await db.execute(select(func.count(SalesConsentRecord.id)).where(SalesConsentRecord.lead_id == dup.id))).scalar_one()
    async with _client() as c:      # (no row locks may be held by this session while the route takes its own)
        r = await c.post(f"{BASE}/leads/{primary.id}/merge", headers=_hdr(a), json={"duplicate_id": str(dup_id)})
        assert r.status_code == 200, r.text
        out = r.json()
    assert out["lead"]["id"] == str(primary.id) and out["moved"]["calls"] == 1 and out["moved"]["consents"] == dup_consents
    assert (await db.execute(select(SalesLead).where(SalesLead.id == dup_id))).scalar_one_or_none() is None
    await db.refresh(primary)
    assert identity.dec(primary.phone_enc) == "+27825550123" and identity.dec(primary.email_enc) == "dup@example.test"
    assert identity.dec(primary.contact_name_enc) == "Sipho Test" and primary.phone_hash and primary.email_hash
    assert (await db.execute(select(func.count(SalesCall.id)).where(SalesCall.lead_id == primary.id))).scalar_one() == 1
    assert (await db.execute(select(func.count(SalesConsentRecord.id)).where(SalesConsentRecord.lead_id == primary.id))).scalar_one() == dup_consents
    notes = (await db.execute(select(SalesLeadNote).where(SalesLeadNote.lead_id == primary.id, SalesLeadNote.kind == "NOTE"))).scalars().all()
    assert len(notes) == 1 and identity.dec(notes[0].body_enc) == "A note on the duplicate"
    assert "Likes WhatsApp" in identity.dec(primary.notes_enc)
    ev = (await db.execute(select(AuditEvent).where(AuditEvent.action == "sales.lead.merged"))).scalar_one()
    assert ev.actor_user_id == a.id and ev.target_id == primary.id and ev.diff_json["duplicate_id"] == str(dup_id)
    assert "dup@example.test" not in json.dumps(ev.diff_json) and "5550123" not in json.dumps(ev.diff_json)
    types = (await db.execute(select(SalesLeadNote.event_type).where(SalesLeadNote.lead_id == primary.id))).scalars().all()
    assert "MERGED" in types


async def test_merge_keeps_an_opt_out_and_refuses_unsafe_merges(db, clean):
    a = await _admin(db)
    primary = await _lead(db, consent=False, business_name="Keep Me Cafe")
    await _strip_phone(db, primary)
    dup = await _lead(db, consent=False, business_name="Opted Out Cafe", phone="+27825550456")
    dup = await service.get_lead(db, dup.id, for_update=True)
    await service.mark_do_not_contact(db, dup, "OPT_OUT_REQUEST", a.id)
    await db.commit()
    primary = await service.get_lead(db, primary.id, for_update=True)
    await merge.merge_leads(db, primary, await service.get_lead(db, dup.id, for_update=True), a.id)
    await db.commit()
    assert primary.do_not_contact and primary.do_not_contact_reason == "OPT_OUT_REQUEST"   # an opt-out survives a merge
    with pytest.raises(AppError) as e:
        await merge.merge_leads(db, primary, primary, a.id)
    assert e.value.code == "MERGE_SELF"
    real = await _lead(db, consent=False, synthetic=False)
    synth = await _lead(db, consent=False, synthetic=True)
    with pytest.raises(AppError) as e:
        await merge.merge_leads(db, real, synth, a.id)
    assert e.value.code == "MERGE_SYNTHETIC_MISMATCH"
    busy = await _lead(db, consent=False)
    db.add(SalesCall(lead_id=busy.id, mode="SIMULATION", provider="mock", status="IN_PROGRESS"))
    await db.commit()
    other = await _lead(db, consent=False)
    with pytest.raises(AppError) as e:
        await merge.merge_leads(db, other, busy, a.id)
    assert e.value.code == "MERGE_ACTIVE_CALL"


async def test_merge_handles_a_lead_in_the_same_campaign_twice(db, clean):
    a = await _admin(db)
    p, d = await _lead(db, consent=False), await _lead(db, consent=False)
    camp = SalesCampaign(name="c", mode="SIMULATION")
    db.add(camp)
    await db.flush()
    other_camp = SalesCampaign(name="o", mode="SIMULATION")
    db.add(other_camp)
    await db.flush()
    db.add_all([SalesCampaignLead(campaign_id=camp.id, lead_id=p.id), SalesCampaignLead(campaign_id=camp.id, lead_id=d.id),
                SalesCampaignLead(campaign_id=other_camp.id, lead_id=d.id)])
    await db.commit()
    await merge.merge_leads(db, await service.get_lead(db, p.id, for_update=True), await service.get_lead(db, d.id, for_update=True), a.id)
    await db.commit()
    rows = (await db.execute(select(SalesCampaignLead.campaign_id).where(SalesCampaignLead.lead_id == p.id))).scalars().all()
    assert sorted(map(str, rows)) == sorted(map(str, [camp.id, other_camp.id]))


# ── Per-lead audit view ──────────────────────────────────────────────────────

async def test_per_lead_audit_view_is_scoped_and_free_of_personal_data(db, clean):
    a = await _admin(db)
    one = await _lead(db, phone="+27825550188", email="audit@example.test")
    two = await _lead(db)
    await _call(db, one, "INTERESTED_RESTAURANT_OWNER", actor=a.id)
    await _call(db, two, "NOT_INTERESTED", actor=a.id)
    async with _client() as c:
        r = (await c.get(f"{BASE}/leads/{one.id}/audit", headers=_hdr(a))).json()
    actions = [e["action"] for e in r["data"]]
    assert "sales.lead.created" in actions and "sales.consent.recorded" in actions and "sales.call.completed" in actions
    assert all(e["target_id"] == str(one.id) or (e["detail"] or {}).get("lead_id") == str(one.id) for e in r["data"])
    assert str(two.id) not in json.dumps(r)
    assert "5550188" not in json.dumps(r) and "audit@example.test" not in json.dumps(r)


# ── Suppression check at CSV import ──────────────────────────────────────────

CSV = (b"business_name,phone,email,city\n"
       b"Clean Cafe,082 555 0301,clean@example.test,Durban\n"
       b"Phone Opted Out,082 555 0302,,Durban\n"
       b"Email Opted Out,082 555 0303,gone@example.test,Durban\n"
       b"Other Channel Optout,082 555 0304,,Durban\n"
       b"Email Only Optout,,optout-only@example.test,Durban\n")


async def test_csv_import_reports_and_skips_suppressed_contacts(db, clean):
    a = await _admin(db)
    await service.add_suppression(db, phone="082 555 0302", email=None, reason="OPT_OUT_REQUEST", note=None, actor=a.id)
    await service.add_suppression(db, phone=None, email="gone@example.test", reason="COMPLAINT", note=None, actor=a.id)
    db.add(AiEmailLead(business_name="SalesIT Other", phone="+27825550304", unsubscribed_at=T0))
    db.add(AiEmailLead(business_name="SalesIT OtherMail", email="optout-only@example.test", do_not_contact=True))
    await db.commit()
    async with _client() as c:
        h = _hdr(a)
        dry = (await c.post(f"{BASE}/leads/import", headers=h, files={"file": ("l.csv", CSV, "text/csv")},
                            data={"dry_run": "true"})).json()
        by_name = {r["business_name"]: r for r in dry["rows"]}
        assert dry["suppressed"] == 4 and dry["valid"] == 1 and dry["created"] == 0
        assert by_name["Clean Cafe"]["status"] == "VALID"
        for name in ("Phone Opted Out", "Email Opted Out", "Other Channel Optout", "Email Only Optout"):
            assert by_name[name]["status"] == "SUPPRESSED" and "opted out" in by_name[name]["reason"].lower(), name
        assert (await db.execute(select(func.count(SalesLead.id)))).scalar_one() == 0     # a dry run writes nothing
        real = (await c.post(f"{BASE}/leads/import", headers=h, files={"file": ("l.csv", CSV, "text/csv")},
                             data={"dry_run": "false"})).json()
        assert real["created"] == 1 and real["suppressed"] == 4
    names = (await db.execute(select(SalesLead.business_name))).scalars().all()
    assert names == ["Clean Cafe"]
