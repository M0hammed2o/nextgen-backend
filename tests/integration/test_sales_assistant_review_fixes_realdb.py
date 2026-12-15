"""
Fixes from the independent review of 8278bbe..4b3c6ad (M1-M4, L1-L6) plus the tri-state qualification clear.
Real Postgres; shares helpers with test_sales_assistant_realdb.py. Nothing is sent or dialled.
"""
from __future__ import annotations

import importlib
import json
import os
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from admin_api.app.sales import calendar as cal
from admin_api.app.sales import compliance, crm, identity, merge, service
from admin_api.app.sales import qualification as qual
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError
from backend.app.core.security import create_admin_access_token
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesConsentRecord,
    SalesLead,
    SalesLeadNote,
    SalesQualification,
    SalesSuppression,
)
from tests.integration.test_sales_assistant_compliance_realdb import _rotate  # noqa: F401
from tests.integration.test_sales_assistant_realdb import (  # noqa: F401  (fixtures + helpers shared with the base module)
    BASE,
    EXPIRES,
    PAST,
    SAST,
    T0,
    _admin,
    _call,
    _client,
    _keys,
    _lead,
    _verify,
    clean,
)


def _hdr(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


# ── M1: rotation must not un-suppress anybody ────────────────────────────────

async def test_readding_a_suppressed_number_is_refused_even_after_a_key_rotation(db, clean, monkeypatch):
    admin = await _admin(db)
    await service.add_suppression(db, phone="082 555 7001", email=None, reason="ERASURE_REQUEST", note=None, actor=None)
    await service.add_suppression(db, phone=None, email="gone@example.test", reason="COMPLAINT", note=None, actor=None)
    await db.commit()
    _rotate(monkeypatch)                                    # new key current, old key kept as PREVIOUS
    with pytest.raises(AppError) as e:
        await service.create_lead(db, {"business_name": "Back Again", "phone": "082 555 7001"}, None)
    assert e.value.code == "CONTACT_SUPPRESSED" and e.value.status_code == 409 and "SUPPRESSED" in e.value.details["codes"]
    with pytest.raises(AppError) as e:
        await service.create_lead(db, {"business_name": "Back Again 2", "email": "GONE@example.test"}, None)
    assert e.value.code == "CONTACT_SUPPRESSED"
    async with _client() as c:
        r = await c.post(f"{BASE}/leads", headers=_hdr(admin), json={"business_name": "Back Again 3", "phone": "0825557001"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "CONTACT_SUPPRESSED"
    # CSV import already agreed: the two paths now give the same answer
    res = await service.import_csv(db, b"business_name,phone\nCsv Back,082 555 7001\n", None, dry_run=True)
    assert res["suppressed"] == 1
    assert (await db.execute(select(SalesLead.id))).first() is None            # nothing was created


async def test_eligibility_suppression_check_uses_every_key_not_just_the_stored_hash(db, clean, monkeypatch):
    lead = await _lead(db, phone="+27825550777", consent=True)
    # a suppression made under the OLD key that does not (yet) have the lead flagged
    db.add(SalesSuppression(phone_hash=identity.phone_hash("+27825550777"), hmac_key_id="v1", reason="MANUAL"))
    await db.commit()
    lead_id = lead.id
    _rotate(monkeypatch)
    lead = await service.get_lead(db, lead_id, for_update=True)
    service.rehash_lead(lead)                               # the lead's own hash is now under the NEW key
    await db.commit()
    assert lead.hmac_key_id == "v2"
    assert await compliance.is_suppressed(db, lead) == ["SUPPRESSED"]
    st = await compliance.get_settings_row(db)
    assert "SUPPRESSED" in (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes


async def test_changing_a_leads_number_to_a_suppressed_one_is_refused(db, clean):
    await service.add_suppression(db, phone="082 555 7002", email=None, reason="OPT_OUT_REQUEST", note=None, actor=None)
    lead = await _lead(db, consent=False)
    await db.commit()
    with pytest.raises(AppError) as e:
        await service.update_lead(db, lead, {"phone": "082 555 7002"}, None)
    assert e.value.code == "CONTACT_SUPPRESSED"
    await service.update_lead(db, lead, {"next_action": "call"}, None)          # unrelated edits are unaffected


# ── M2: an opt-out is never blocked by a legacy MOCK appointment ─────────────

async def _mock_appt(db, lead, days=2):
    appt, st = await service.book_appointment(db, lead=lead, call_id=None, rep_id=None, start=T0 + timedelta(days=days), minutes=30,
                                              demo_type="POS", meeting_format="VIDEO", contact_method=None,
                                              calendar=cal.get_calendar("MOCK"), actor=None, now=T0)
    assert appt.calendar_provider == "MOCK" and appt.status == "CONFIRMED"
    return appt


async def test_opt_out_and_cancel_work_outside_dev_with_a_mock_confirmed_appointment(db, clean, monkeypatch):
    lead = await _lead(db)
    a1, a2 = await _mock_appt(db, lead, 2), await _mock_appt(db, lead, 3)
    await db.commit()
    ids = (lead.id, a1.id, a2.id)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    get_settings.cache_clear()
    assert not cal.mock_calendar_allowed()
    # cancel path
    appt = await service.get_appointment(db, ids[1])
    await service.change_appointment(db, appt, "cancel", actor=None, now=T0)
    await db.commit()
    # opt-out path: the whole transaction used to roll back with MOCK_CALENDAR_NOT_ALLOWED
    lead = await service.get_lead(db, ids[0], for_update=True)
    await service.mark_do_not_contact(db, lead, "OPT_OUT_REQUEST", None)
    await db.commit()
    rows = {a.id: a.status for a in (await db.execute(select(SalesAppointment))).scalars().all()}
    assert rows == {ids[1]: "CANCELLED", ids[2]: "CANCELLED"} and lead.do_not_contact


async def test_reschedule_a_mock_appointment_outside_dev_leaves_a_pending_request(db, clean, monkeypatch):
    lead = await _lead(db)
    a1 = await _mock_appt(db, lead)
    await db.commit()
    a1_id = a1.id
    monkeypatch.setenv("ENVIRONMENT", "staging")
    get_settings.cache_clear()
    new = await service.change_appointment(db, await service.get_appointment(db, a1_id), "reschedule", actor=None, now=T0,
                                           new_start=T0 + timedelta(days=7))
    assert new.status == "PENDING_REQUEST" and new.calendar_provider == "NONE"


# ── M3: call-derived discovery text follows the transcript retention ─────────

async def test_call_derived_qualification_text_is_purged_with_the_transcript(db, clean):
    lead = await _lead(db)
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")
    manual = await crm.record_manual_qualification(db, lead, {"current_system": "consultant typed this", "problems": ["manual problem"]}, None)
    await db.commit()
    await db.refresh(lead)
    score_before, band_before, manual_id = lead.fit_score, lead.fit_band, manual.id
    call_row = (await db.execute(select(SalesQualification).where(SalesQualification.call_id == call.id))).scalar_one()
    assert call_row.problems_enc and call_row.current_system_enc and call_row.redacted_at is None
    early = await service.purge_expired(db, T0 + timedelta(days=10))
    assert early["qualifications_redacted"] == 0
    res = await service.purge_expired(db, T0 + timedelta(days=91))
    await db.commit()
    assert res["transcripts_purged"] == 1 and res["qualifications_redacted"] == 1
    row = (await db.execute(select(SalesQualification).where(SalesQualification.call_id == call.id))).scalar_one()
    await db.refresh(row)
    for col in ("business_type_enc", "business_description_enc", "current_system_enc", "problems_enc", "open_questions_enc", "timeline_text_enc"):
        assert getattr(row, col) is None, col
    assert row.redacted_at is not None and row.decision_maker is True and row.product == "POS" and row.problems_count >= 1
    mrow = (await db.execute(select(SalesQualification).where(SalesQualification.id == manual_id))).scalar_one()
    assert mrow.redacted_at is None and mrow.current_system_enc and mrow.problems_enc          # a consultant's own entry stays
    # the score survives a re-score even though the text is gone
    await crm.rescore(db, await service.get_lead(db, lead.id))
    await db.refresh(lead)
    assert (lead.fit_score, lead.fit_band) == (score_before, band_before)
    audit = (await db.execute(select(AuditEvent.diff_json).where(AuditEvent.action == "sales.retention.purged"))).scalars().all()
    assert any(a.get("qualifications_redacted") == 1 for a in audit)


# ── M4: a merge cannot carry consent to a different number ───────────────────

async def test_merge_withdraws_consent_that_belongs_to_a_different_number(db, clean):
    admin = await _admin(db)
    primary = await _lead(db, consent=False, phone="+27825550801", synthetic=False)
    dup = await _lead(db, consent=True, phone="+27825550802", synthetic=False)
    st = await compliance.get_settings_row(db)
    assert "NO_LAWFUL_BASIS" in (await compliance.check_eligibility(db, primary, now=T0, settings=st)).codes
    p_id = primary.id
    res = await merge.merge_leads(db, await service.get_lead(db, p_id, for_update=True), await service.get_lead(db, dup.id, for_update=True), admin.id)
    await db.commit()
    lead = res["lead"]
    assert res["moved"]["consents_withdrawn"] == 1
    recs = (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.lead_id == p_id))).scalars().all()
    assert [r.status for r in recs] == ["WITHDRAWN"] and "different number" in recs[0].withdrawn_reason
    st = await compliance.get_settings_row(db)
    codes = (await compliance.check_eligibility(db, lead, now=T0, settings=st)).codes
    assert "NO_LAWFUL_BASIS" in codes                                       # still not callable
    ev = (await db.execute(select(AuditEvent).where(AuditEvent.action == "sales.lead.merge_consents_withdrawn"))).scalar_one()
    assert ev.actor_user_id == admin.id and ev.diff_json["count"] == 1 and "5550802" not in json.dumps(ev.diff_json)
    assert "CONSENT_WITHDRAWN" in (await db.execute(select(SalesLeadNote.event_type).where(SalesLeadNote.lead_id == p_id))).scalars().all()


async def test_merge_keeps_consent_when_the_survivor_takes_the_same_number(db, clean):
    admin = await _admin(db)
    primary = await _lead(db, consent=False, synthetic=False)
    primary.phone_enc = primary.phone_hash = primary.phone_last4 = None            # no number of its own
    dup = await _lead(db, consent=True, phone="+27825550811", synthetic=False)
    await db.commit()
    p_id = primary.id
    res = await merge.merge_leads(db, await service.get_lead(db, p_id, for_update=True), await service.get_lead(db, dup.id, for_update=True), admin.id)
    await db.commit()
    assert res["moved"]["consents_withdrawn"] == 0
    st = await compliance.get_settings_row(db)
    assert "NO_LAWFUL_BASIS" not in (await compliance.check_eligibility(db, res["lead"], now=T0, settings=st)).codes


async def test_merge_withdraws_email_consent_for_a_different_address(db, clean):
    admin = await _admin(db)
    primary = await _lead(db, consent=False, email="one@example.test", synthetic=False)
    dup = await _lead(db, consent=False, email="two@example.test", synthetic=False)
    rec = await service.add_consent(db, dup, {"channel": "EMAIL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM",
                                              "evidence_reference": "e", "obtained_at": PAST, "expires_at": EXPIRES}, None)
    await _verify(db, rec)
    await db.commit()
    p_id, rec_id = primary.id, rec.id
    await merge.merge_leads(db, await service.get_lead(db, p_id, for_update=True), await service.get_lead(db, dup.id, for_update=True), admin.id)
    await db.commit()
    assert (await db.execute(select(SalesConsentRecord.status).where(SalesConsentRecord.id == rec_id))).scalar_one() == "WITHDRAWN"


# ── L1-L3, L5, L6 ────────────────────────────────────────────────────────────

def test_the_0088_downgrade_refuses_outside_dev_unless_explicitly_allowed(monkeypatch):
    mod = importlib.import_module("shared.migrations.versions.0058c_sales_crm_qualification")

    class _Ctx:
        as_sql = False

    class _Op:
        @staticmethod
        def get_context():
            return _Ctx()

    monkeypatch.setattr(mod, "op", _Op)
    monkeypatch.delenv("SALES_0088_ALLOW_DESTRUCTIVE_DOWNGRADE", raising=False)
    for env in ("staging", "production", ""):
        monkeypatch.setenv("ENVIRONMENT", env)
        with pytest.raises(RuntimeError, match="Refusing to downgrade"):
            mod._guard_downgrade()
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("SALES_0088_ALLOW_DESTRUCTIVE_DOWNGRADE", "1")
    mod._guard_downgrade()
    monkeypatch.delenv("SALES_0088_ALLOW_DESTRUCTIVE_DOWNGRADE")
    for env in ("development", "test"):
        monkeypatch.setenv("ENVIRONMENT", env)
        mod._guard_downgrade()


async def test_put_qualification_response_is_an_audited_read(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, consent=False)
    async with _client() as c:
        r = await c.put(f"{BASE}/leads/{lead.id}/qualification", headers=_hdr(admin), json={"business_description": "Burger bar"})
        assert r.status_code == 200
    ev = (await db.execute(select(AuditEvent).where(AuditEvent.action == "sales.read.qualification"))).scalars().all()
    assert ev and all(e.actor_user_id == admin.id for e in ev) and "Burger" not in json.dumps([e.diff_json for e in ev])


async def test_a_verification_without_a_named_verifier_does_not_count_for_a_real_lead(db, clean):
    real = await _lead(db, synthetic=False)
    synth = await _lead(db, synthetic=True)
    # the recording admin is unknown (NULL) and so is the verifier: only a SYNTHETIC lead may rely on a system verification
    await db.execute(text("UPDATE sales_consent_records SET verified_by_admin_user_id = NULL"))
    await db.commit()
    got_real, flag = await compliance.valid_voice_consent(db, real.id, T0)
    got_synth, _ = await compliance.valid_voice_consent(db, synth.id, T0)
    assert got_real is None and flag is True                                  # reported as unverified
    assert got_synth is not None                                              # recorded by the system too (actor None)


async def test_append_only_timeline_cannot_be_re_parented_or_truncated_outside_a_merge(db, clean):
    a, b = await _lead(db, consent=False), await _lead(db, consent=False)
    crm.add_note(db, a, "a note", None)
    await db.commit()
    a_id, b_id = a.id, b.id
    with pytest.raises(DBAPIError):
        await db.execute(text("UPDATE sales_lead_notes SET lead_id = :b WHERE lead_id = :a AND kind = 'NOTE'"), {"a": a_id, "b": b_id})
    await db.rollback()
    with pytest.raises(DBAPIError):
        await db.execute(text("TRUNCATE sales_lead_notes"))
    await db.rollback()
    # the same re-parenting is allowed when (and only when) the merge setting is on in the transaction
    await db.execute(text("SELECT set_config('app.sales_merge', 'on', true)"))
    await db.execute(text("UPDATE sales_lead_notes SET lead_id = :b WHERE lead_id = :a AND kind = 'NOTE'"), {"a": a_id, "b": b_id})
    with pytest.raises(DBAPIError):                                             # ... but content stays immutable even then
        await db.execute(text("UPDATE sales_lead_notes SET body_enc = 'x' WHERE kind = 'NOTE'"))
    await db.rollback()


async def test_seeding_stops_with_a_clear_error_when_the_number_space_is_exhausted(db, clean, monkeypatch):
    monkeypatch.setattr(service, "SYNTHETIC_NUMBER_SPACE", 3)
    made = await service.seed_synthetic_leads(db, count=3, product="POS", actor=None, with_consent=False)
    await db.commit()
    assert len(made) == 3
    with pytest.raises(AppError) as e:
        await service.seed_synthetic_leads(db, count=1, product="POS", actor=None, with_consent=False)
    assert e.value.code == "SYNTHETIC_NUMBERS_EXHAUSTED" and e.value.status_code == 409


# ── Tri-state qualification: explicit null clears, unsent fields are untouched ──

async def test_qualification_put_can_clear_a_field_back_to_not_established(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, consent=False)
    async with _client() as c:
        h = _hdr(admin)
        url = f"{BASE}/leads/{lead.id}/qualification"
        r = await c.put(url, headers=h, json={"product": "POS", "decision_maker": True, "timeline_bucket": "SHORT",
                                              "current_system": "spreadsheet", "problems": ["lost orders"],
                                              "business_description": "Takeaway"})
        assert r.json()["qualification"]["decision_maker"] is True
        base_score = r.json()["fit"]["score"]
        # only the changed field is sent: decision_maker -> null
        r = await c.put(url, headers=h, json={"decision_maker": None})
        assert r.status_code == 200, r.text
        q = r.json()["qualification"]
        assert q["decision_maker"] is None and q["product"] == "POS" and q["timeline_bucket"] == "SHORT"
        assert q["current_system"] == "spreadsheet" and q["problems"] == ["lost orders"]
        assert r.json()["fit"]["score"] == base_score - 20                       # the decision-maker points went with it
        # false is a value, not a clear
        q = (await c.put(url, headers=h, json={"decision_maker": False})).json()["qualification"]
        assert q["decision_maker"] is False
        # set again, then clear several at once, including text, the timeline and the lists
        await c.put(url, headers=h, json={"decision_maker": True})
        r = await c.put(url, headers=h, json={"timeline_bucket": "UNKNOWN", "product": None, "current_system": "", "problems": None})
        q = r.json()["qualification"]
        assert (q["decision_maker"], q["product"], q["timeline_bucket"], q["current_system"], q["problems"]) == (True, None, "UNKNOWN", None, [])
        assert q["business_description"] == "Takeaway"                           # not sent, not touched
        # a later value after a clear wins again
        q = (await c.put(url, headers=h, json={"product": "FLEET"})).json()["qualification"]
        assert q["product"] == "FLEET"
        # nothing sent is still an error
        r = await c.put(url, headers=h, json={})
        assert r.status_code == 422 and r.json()["error"]["code"] == "NOTHING_TO_RECORD"
        entries = (await c.get(url, headers=h)).json()["entries"]
        assert any(e["cleared"] == ["decision_maker"] for e in entries)
    ev = (await db.execute(select(AuditEvent.diff_json).where(AuditEvent.action == "sales.qualification.recorded"))).scalars().all()
    assert any(e.get("cleared") == ["decision_maker"] for e in ev)


def test_merge_qualification_honours_an_explicit_clear():
    class Row:
        def __init__(self, t, **kw):
            self.id, self.source, self.call_id = f"r{t}", "MANUAL", None
            self.created_at = datetime(2026, 12, 1, t, 0, tzinfo=SAST)
            self.product = kw.get("product")
            self.business_type_enc = self.business_description_enc = self.current_system_enc = self.timeline_text_enc = None
            self.problems_enc = self.open_questions_enc = None
            self.decision_maker = kw.get("decision_maker")
            self.timeline_bucket = kw.get("timeline_bucket", "UNKNOWN")
            self.cleared = kw.get("cleared", [])

    m = qual.merge_qualification([Row(9, decision_maker=True, timeline_bucket="SHORT", product="POS"),
                                  Row(10, cleared=["decision_maker", "timeline_bucket"])])
    assert m["decision_maker"] is None and m["timeline_bucket"] == "UNKNOWN" and m["product"] == "POS"
    m = qual.merge_qualification([Row(9, decision_maker=True), Row(10, cleared=["decision_maker"]), Row(11, decision_maker=False)])
    assert m["decision_maker"] is False
