"""
Area C (migration 0088): compliance hardening - four-eyes consent, required expiry, encrypted free text, HMAC key id and
rotation, AI Email Outreach honouring sales_suppressions, audited decrypted reads, server-side is_synthetic, callbacks
counting toward the cap and gap, whole-call calling window, NCC registry import (file only).
Real Postgres; shares helpers with test_sales_assistant_realdb.py. Nothing is sent or dialled.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from admin_api.app.sales import calendar as cal
from admin_api.app.sales import compliance, identity, service
from backend.app.core.config import get_settings
from backend.app.core.errors import AppError
from backend.app.core.security import create_admin_access_token
from shared.models.ai_emails import AiEmailImportBatch, AiEmailLead
from shared.models.audit import AuditEvent
from shared.models.sales_assistant import (
    SalesAppointment,
    SalesCall,
    SalesConsentRecord,
    SalesLead,
    SalesSuppression,
)
from tests.integration.test_sales_assistant_realdb import (  # noqa: F401  (fixtures + helpers shared with the base module)
    BASE,
    EXPIRES,
    PAST,
    SAST,
    T0,
    at,
    _admin,
    _call,
    _client,
    _keys,
    _lead,
    _verify,
    clean,
)

AI = "/v1/admin/ai-emails"


def _hdr(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


def _consent_data(**kw):
    return {"channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM", "evidence_reference": "form-9",
            "obtained_at": PAST, "expires_at": EXPIRES, **kw}


# ── Four-eyes consent verification ───────────────────────────────────────────

async def test_the_recorder_cannot_verify_their_own_consent(db, clean):
    a, b = await _admin(db), await _admin(db)
    lead = await _lead(db, consent=False)
    rec = await service.add_consent(db, lead, _consent_data(), a.id)
    with pytest.raises(AppError) as e:
        await service.verify_consent(db, rec, a.id)
    assert e.value.code == "SELF_VERIFICATION_NOT_ALLOWED" and e.value.status_code == 409
    with pytest.raises(AppError) as e:
        await service.verify_consent(db, rec, None)
    assert e.value.code == "VERIFIER_REQUIRED"
    assert rec.verified_at is None
    await service.verify_consent(db, rec, b.id)
    assert rec.verified_by_admin_user_id == b.id and rec.verified_at is not None
    await db.flush()
    audit = (await db.execute(select(AuditEvent.diff_json).where(AuditEvent.action == "sales.consent.verified"))).scalar_one()
    assert audit["recorded_by"] == str(a.id)


async def test_four_eyes_is_also_enforced_by_the_database(db, clean):
    a, b = await _admin(db), await _admin(db)
    lead = await _lead(db, consent=False)
    rec = await service.add_consent(db, lead, _consent_data(), a.id)
    await db.commit()
    rec_id, a_id = rec.id, a.id
    with pytest.raises(DBAPIError):
        await db.execute(text("UPDATE sales_consent_records SET verified_by_admin_user_id = recorded_by_admin_user_id, "
                              "verified_at = now() WHERE id = :i"), {"i": rec_id})
    await db.rollback()


async def test_four_eyes_over_http(db, clean):
    a, b = await _admin(db), await _admin(db)
    lead = await _lead(db, consent=False)
    async with _client() as c:
        r = await c.post(f"{BASE}/leads/{lead.id}/consents", headers=_hdr(a), json={
            "channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM", "evidence_reference": "w",
            "expires_at": (datetime.now(SAST) + timedelta(days=30)).isoformat()})
        cid = r.json()["id"]
        r = await c.post(f"{BASE}/consents/{cid}/verify", headers=_hdr(a))
        assert r.status_code == 409 and r.json()["error"]["code"] == "SELF_VERIFICATION_NOT_ALLOWED"
        assert (await c.post(f"{BASE}/consents/{cid}/verify", headers=_hdr(b))).status_code == 200


# ── Required, bounded consent expiry ─────────────────────────────────────────

async def test_consent_must_expire_within_the_maximum(db, clean):
    lead = await _lead(db, consent=False)
    base = {"channel": "VOICE_CALL", "basis": "EXPRESS_CONSENT", "evidence_type": "WEB_FORM", "evidence_reference": "f"}
    now = datetime.now(SAST)

    async def code(**kw):
        with pytest.raises(AppError) as e:
            await service.add_consent(db, lead, {**base, **kw}, None)
        return e.value

    err = await code()
    assert err.code == "CONSENT_EXPIRY_REQUIRED" and err.details["max_days"] == compliance.MAX_CONSENT_DAYS == 365
    assert (await code(obtained_at=PAST, expires_at=PAST - timedelta(hours=1))).code == "CONSENT_EXPIRY_INVALID"
    assert (await code(obtained_at=PAST - timedelta(days=30), expires_at=now - timedelta(days=1))).code == "CONSENT_ALREADY_EXPIRED"
    err = await code(obtained_at=PAST, expires_at=PAST + timedelta(days=366))
    assert err.code == "CONSENT_EXPIRY_TOO_LONG" and err.status_code == 422 and "max_expires_at" in err.details
    ok = await service.add_consent(db, lead, {**base, "obtained_at": PAST, "expires_at": PAST + timedelta(days=365)}, None)
    assert ok.expires_at == PAST + timedelta(days=365)


async def test_the_database_refuses_a_consent_without_a_valid_expiry(db, clean):
    lead = await _lead(db, consent=False)
    rec = await service.add_consent(db, lead, _consent_data(), None)
    await db.commit()
    rec_id = rec.id
    for bad in ("NULL", "obtained_at - interval '1 day'", "obtained_at + interval '400 days'"):
        with pytest.raises(DBAPIError):
            await db.execute(text(f"UPDATE sales_consent_records SET expires_at = {bad} WHERE id = :i"), {"i": rec_id})
        await db.rollback()


# ── Encrypted free text ──────────────────────────────────────────────────────

async def test_free_text_fields_are_encrypted_at_rest_and_the_plaintext_columns_are_gone(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, admin.id, contact_name="Naledi Test", contact_provenance="Met at the Durban trade fair, stand 12",
                       source_detail="Expo list 2026 row 41", assigned_admin_user_id=admin.id)
    rec = (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.lead_id == lead.id))).scalar_one()
    await service.update_lead(db, lead, {"source_detail": "Updated detail text"}, admin.id)
    rec2 = await service.add_consent(db, lead, _consent_data(evidence_reference="email-77", evidence_note="Owner replied yes"), admin.id)
    appt, _ = await service.book_appointment(
        db, lead=lead, call_id=None, rep_id=admin.id, start=T0 + timedelta(days=2), minutes=30, demo_type="POS", meeting_format="VIDEO",
        contact_method=None, calendar=cal.get_calendar("MOCK"), actor=admin.id,
        now=T0, notes="Prefers the demo after lunch")
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", actor=admin.id)
    await service.flag_call(db, call, "check", admin.id)
    await service.review_call(db, call, "UPHOLD", None, "Reviewed: guard was fine, customer asked about Naledi's cousin", admin.id)
    await db.commit()
    raw = {
        "provenance": (await db.execute(text("SELECT contact_provenance_enc FROM sales_leads WHERE id=:i"), {"i": lead.id})).scalar_one(),
        "source_detail": (await db.execute(text("SELECT source_detail_enc FROM sales_leads WHERE id=:i"), {"i": lead.id})).scalar_one(),
        "evidence_ref": (await db.execute(text("SELECT evidence_reference_enc FROM sales_consent_records WHERE id=:i"), {"i": rec2.id})).scalar_one(),
        "evidence_note": (await db.execute(text("SELECT evidence_note_enc FROM sales_consent_records WHERE id=:i"), {"i": rec2.id})).scalar_one(),
        "appt_notes": (await db.execute(text("SELECT notes_enc FROM sales_appointments WHERE id=:i"), {"i": appt.id})).scalar_one(),
        "review_note": (await db.execute(text("SELECT review_note_enc FROM sales_calls WHERE id=:i"), {"i": call.id})).scalar_one(),
    }
    assert all(v and v.startswith("enc1:") for v in raw.values()), raw
    blob = json.dumps(raw)
    for secret in ("trade fair", "Updated detail", "email-77", "replied yes", "after lunch", "cousin"):
        assert secret not in blob
    assert identity.dec(raw["evidence_note"]) == "Owner replied yes" and identity.dec(raw["appt_notes"]) == "Prefers the demo after lunch"
    cols = {(t, c) for t, c in (await db.execute(text(
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_name LIKE 'sales_%'"))).all()}
    for gone in (("sales_consent_records", "evidence_reference"), ("sales_consent_records", "evidence_note"), ("sales_calls", "review_note"),
                 ("sales_appointments", "notes"), ("sales_leads", "contact_provenance"), ("sales_leads", "source_detail")):
        assert gone not in cols, gone
    # the API still hands the text back to the admin (and only to them)
    async with _client() as c:
        d = (await c.get(f"{BASE}/leads/{lead.id}", headers=_hdr(admin))).json()
    assert d["lead"]["contact_provenance"].startswith("Met at the Durban") and d["lead"]["source_detail"] == "Updated detail text"
    assert {x["evidence_reference"] for x in d["consents"]} >= {"email-77"}
    assert any(a_["notes"] == "Prefers the demo after lunch" for a_ in d["appointments"])
    assert any((c_.get("review_note") or "").startswith("Reviewed") for c_ in d["calls"])


async def test_lists_do_not_carry_decrypted_free_text(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, admin.id, assigned_admin_user_id=admin.id)
    await service.book_appointment(
        db, lead=lead, call_id=None, rep_id=admin.id, start=T0 + timedelta(days=2), minutes=30, demo_type="POS", meeting_format="VIDEO",
        contact_method=None, calendar=cal.get_calendar("MOCK"), actor=admin.id,
        now=T0, notes="secret appointment note")
    await db.commit()
    async with _client() as c:
        lst = (await c.get(f"{BASE}/appointments", headers=_hdr(admin))).json()
    assert "secret appointment note" not in json.dumps(lst) and lst["data"][0]["has_notes"] is True


# ── HMAC key id and rotation ─────────────────────────────────────────────────

NEW_KEY = "rotated-lookup-key-0123456789abcdefXYZ"


def _rotate(monkeypatch, *, previous=True):
    old = os.environ["SALES_LOOKUP_HMAC_KEY"]
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", NEW_KEY)
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_ID", "v2")
    if previous:
        monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS", old)
        monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID", "v1")
    else:
        monkeypatch.delenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS", raising=False)
        monkeypatch.delenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID", raising=False)
    get_settings.cache_clear()


async def test_hashes_carry_the_key_id_and_rotation_does_not_unsuppress_anybody(db, clean, monkeypatch):
    lead = await _lead(db, consent=False, phone="+27825550201", email="rot@example.test")
    await service.add_suppression(db, phone="082 555 0202", email=None, reason="OPT_OUT_REQUEST", note=None, actor=None)
    await db.commit()
    assert lead.hmac_key_id == "v1"
    assert (await db.execute(select(SalesSuppression.hmac_key_id))).scalar_one() == "v1"
    _rotate(monkeypatch)
    # old entries still match under the previous key: suppression, search, de-dupe
    assert await service.import_csv(db, b"business_name,phone\nAfter Rotation Cafe,082 555 0202\n", None, dry_run=True) \
        and (await service.import_csv(db, b"business_name,phone\nAfter Rotation Cafe,082 555 0202\n", None, dry_run=True))["suppressed"] == 1
    with pytest.raises(service.DuplicateLead):
        await service.create_lead(db, {"business_name": "Other Name", "phone": "082 555 0201"}, None)
    assert await compliance.is_suppressed(db, lead) == []
    # new data is written under the new key and says so
    fresh = await service.create_lead(db, {"business_name": "Fresh Cafe", "phone": "082 555 0203", "email": "fresh@example.test"}, None)
    await service.add_suppression(db, phone="082 555 0204", email=None, reason="MANUAL", note=None, actor=None)
    await db.commit()
    assert fresh.hmac_key_id == "v2"
    ids = (await db.execute(select(SalesSuppression.hmac_key_id).order_by(SalesSuppression.created_at))).scalars().all()
    assert ids == ["v1", "v2"]
    # without the previous key the OLD suppression would silently stop matching: that is the failure this guards against
    _rotate(monkeypatch, previous=False)
    assert (await service.import_csv(db, b"business_name,phone\nAfter Rotation Cafe,082 555 0202\n", None, dry_run=True))["suppressed"] == 0


async def test_rehash_script_finishes_a_rotation_and_reports_what_it_cannot_do(db, clean, monkeypatch):
    from scripts import sales_rehash_lookup_hashes as script
    lead = await _lead(db, consent=False, phone="+27825550211")
    lead = await service.get_lead(db, lead.id, for_update=True)
    await service.mark_do_not_contact(db, lead, "OPT_OUT_REQUEST", None)                  # suppression that a lead still backs
    await service.add_suppression(db, phone="082 555 0299", email=None, reason="COMPLAINT", note=None, actor=None)   # orphan
    await db.commit()
    old_phone_hash, lead_id = lead.phone_hash, lead.id
    _rotate(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    dry = await script.run(apply=False)
    assert dry["leads_rehashed"] == 1 and dry["suppressions_rehashed"] == 1 and dry["suppressions_still_under_older_key"] == 1
    assert (await db.execute(select(SalesLead.hmac_key_id).where(SalesLead.id == lead_id))).scalar_one() == "v1"   # dry run wrote nothing
    done = await script.run(apply=True)
    assert done["leads_rehashed"] == 1 and done["suppressions_rehashed"] == 1 and done["suppressions_still_under_older_key"] == 1
    await db.rollback()
    row = (await db.execute(select(SalesLead.hmac_key_id, SalesLead.phone_hash).where(SalesLead.id == lead_id))).one()
    assert row[0] == "v2" and row[1] != old_phone_hash and row[1] == identity.phone_hash("+27825550211")
    sup = (await db.execute(select(SalesSuppression.hmac_key_id, SalesSuppression.reason).order_by(SalesSuppression.reason))).all()
    assert sup == [("v1", "COMPLAINT"), ("v2", "OPT_OUT_REQUEST")]
    assert "+27825550211" not in json.dumps(done) and old_phone_hash not in json.dumps(done)


def test_rotation_misconfiguration_is_refused(monkeypatch):
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "integration-test-lookup-key-0123456789abcdef")
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_ID", "v1")
    for prev, pid in (("short", "v0"), (NEW_KEY, ""), (NEW_KEY, "v1"), ("integration-test-lookup-key-0123456789abcdef", "v0")):
        monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS", prev)
        monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID", pid)
        get_settings.cache_clear()
        with pytest.raises(identity.SalesConfigError):
            identity.assert_configured()
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID", "v0")
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS", NEW_KEY)
    get_settings.cache_clear()
    identity.assert_configured()
    assert len(identity.phone_hashes("+27825550101")) == 2 and identity.phone_hashes("+27825550101")[0] == identity.phone_hash("+27825550101")


# ── AI Email Outreach honours the do-not-contact list ────────────────────────


async def test_ai_email_outreach_never_emails_somebody_on_the_suppression_list(db, clean):
    admin = await _admin(db)
    await service.add_suppression(db, phone="082 555 0301", email=None, reason="OPT_OUT_REQUEST", note=None, actor=admin.id)
    await service.add_suppression(db, phone=None, email="stop@example.test", reason="COMPLAINT", note=None, actor=admin.id)
    by_phone = AiEmailLead(business_name="SalesIT ByPhone", email="a@example.test", phone="+27825550301")
    by_mail = AiEmailLead(business_name="SalesIT ByMail", email="STOP@example.test", phone="+27825550999")
    fine = AiEmailLead(business_name="SalesIT Fine", email="fine@example.test", phone="+27825550888")
    db.add_all([by_phone, by_mail, fine])
    await db.commit()
    ids = {k: v.id for k, v in {"phone": by_phone, "mail": by_mail, "fine": fine}.items()}
    async with _client() as c:
        h = _hdr(admin)
        for key, expect in (("phone", ["SUPPRESSED_PHONE"]), ("mail", ["SUPPRESSED_EMAIL"]), ("fine", [])):
            r = (await c.get(f"{AI}/leads/{ids[key]}/send-eligibility", headers=h)).json()
            assert r["codes"] == expect and r["eligible"] is (not expect), (key, r)
        send_list = (await c.get(f"{AI}/leads?has_email=true&per_page=100", headers=h)).json()
        names = {x["business_name"] for x in send_list["data"]}
        assert "SalesIT Fine" in names and "SalesIT ByPhone" not in names and "SalesIT ByMail" not in names
        everyone = (await c.get(f"{AI}/leads?per_page=100", headers=h)).json()          # the plain list still shows them
        assert {"SalesIT ByPhone", "SalesIT ByMail"} <= {x["business_name"] for x in everyone["data"]}
    from admin_api.app.services.ai_email_suppression import assert_sendable
    with pytest.raises(AppError) as e:
        await assert_sendable(db, by_mail)
    assert e.value.code == "EMAIL_SUPPRESSED" and e.value.status_code == 409
    await assert_sendable(db, fine)



async def test_ai_email_import_confirm_flags_suppressed_contacts(db, clean):
    admin = await _admin(db)
    await service.add_suppression(db, phone="082 555 0311", email=None, reason="OPT_OUT_REQUEST", note=None, actor=admin.id)
    rows = [{"row_number": 2, "status": "valid", "data": {"business_name": "SalesIT ImpSup", "phone": "+27825550311", "email": "i1@example.test"}},
            {"row_number": 3, "status": "valid", "data": {"business_name": "SalesIT ImpOk", "phone": "+27825550312", "email": "i2@example.test"}}]
    batch = AiEmailImportBatch(filename="x.csv", file_type="csv", status="previewed", column_mapping_json={}, preview_rows_json=rows,
                               total_rows=2, valid_rows=2, uploaded_by_admin_user_id=admin.id)
    db.add(batch)
    await db.commit()
    batch_id = batch.id
    try:
        async with _client() as c:
            r = await c.post(f"{AI}/import/confirm", headers=_hdr(admin), json={"batch_id": str(batch_id)})
            assert r.status_code == 200, r.text
            assert r.json()["created_count"] == 2 and r.json()["suppressed_count"] == 1
        got = {l.business_name: (l.do_not_contact, l.lead_status) for l in (await db.execute(
            select(AiEmailLead).where(AiEmailLead.business_name.like("SalesIT Imp%")))).scalars().all()}
        assert got["SalesIT ImpSup"] == (True, "do_not_contact") and got["SalesIT ImpOk"][0] is False
    finally:
        await db.execute(delete(AiEmailLead).where(AiEmailLead.import_batch_id == batch_id))
        await db.execute(delete(AiEmailImportBatch).where(AiEmailImportBatch.id == batch_id))
        await db.commit()



async def test_ai_email_send_list_fails_closed_when_the_lookup_key_is_missing(db, clean, monkeypatch):
    admin = await _admin(db)
    await service.add_suppression(db, phone="082 555 0321", email=None, reason="OPT_OUT_REQUEST", note=None, actor=admin.id)
    db.add(AiEmailLead(business_name="SalesIT NoKey", email="nokey@example.test"))
    await db.commit()
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "")
    get_settings.cache_clear()
    async with _client() as c:
        r = await c.get(f"{AI}/leads?has_email=true", headers=_hdr(admin))
    assert r.status_code == 503 and r.json()["error"]["code"] == "SUPPRESSION_CHECK_UNAVAILABLE"


async def test_mia_also_honours_ai_email_outreach_opt_outs_by_email(db, clean):
    lead = await _lead(db, email="shared@example.test")
    db.add(AiEmailLead(business_name="SalesIT OptedOut", email="Shared@Example.test", do_not_contact=True))
    await db.commit()
    assert "SUPPRESSED_OTHER_CHANNEL" in (await _call(db, lead, "INTERESTED_RESTAURANT_OWNER")).blocked_codes


# ── Audited decrypted reads ──────────────────────────────────────────────────

async def test_decrypted_reads_are_audited_with_actor_and_no_personal_data(db, clean):
    admin = await _admin(db)
    lead = await _lead(db, admin.id, contact_name="Zodwa Test", contact_provenance="Business card", email="zodwa@example.test")
    call = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", actor=admin.id)
    async with _client() as c:
        h = _hdr(admin)
        assert (await c.get(f"{BASE}/leads/{lead.id}", headers=h)).status_code == 200
        assert (await c.get(f"{BASE}/calls/{call.id}", headers=h)).status_code == 200
        r = await c.patch(f"{BASE}/leads/{lead.id}", headers=h, json={"next_action": "Call back"})
        assert r.status_code == 200
    rows = (await db.execute(select(AuditEvent).where(AuditEvent.action.like("sales.read.%")))).scalars().all()
    by = {(e.action, e.target_type): e for e in rows}
    assert ("sales.read.lead_details", "sales_lead") in by and ("sales.read.call_transcript", "sales_call") in by
    assert all(e.actor_user_id == admin.id for e in rows)
    blob = json.dumps([e.diff_json for e in rows])
    assert "Zodwa" not in blob and "zodwa@example.test" not in blob and "Business card" not in blob


# ── is_synthetic is decided by the server ────────────────────────────────────

async def test_clients_cannot_create_or_flip_synthetic_leads(db, clean):
    admin = await _admin(db)
    async with _client() as c:
        h = _hdr(admin)
        r = await c.post(f"{BASE}/leads", headers=h, json={"business_name": "Real Co", "phone": "082 555 0401", "is_synthetic": True})
        assert r.status_code == 422                                       # field does not exist on the request
        r = await c.post(f"{BASE}/leads", headers=h, json={"business_name": "Real Co", "phone": "082 555 0401", "source": "SYNTHETIC"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "SOURCE_NOT_SETTABLE"
        r = await c.post(f"{BASE}/leads", headers=h, json={"business_name": "Real Co", "phone": "082 555 0401"})
        assert r.status_code == 201 and r.json()["is_synthetic"] is False and r.json()["source"] == "MANUAL"
        lead_id = r.json()["id"]
        r = await c.patch(f"{BASE}/leads/{lead_id}", headers=h, json={"is_synthetic": True})
        assert r.status_code == 422
        csv = b"business_name,phone\nImported Co,082 555 0402\n"
        r = await c.post(f"{BASE}/leads/import", headers=h, files={"file": ("l.csv", csv, "text/csv")}, data={"dry_run": "false", "synthetic": "true"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "SYNTHETIC_NOT_SETTABLE"
        r = await c.post(f"{BASE}/leads/import", headers=h, files={"file": ("l.csv", csv, "text/csv")}, data={"dry_run": "false"})
        assert r.json()["created"] == 1
    flags = (await db.execute(select(SalesLead.business_name, SalesLead.is_synthetic))).all()
    assert all(f is False for _, f in flags)
    with pytest.raises(DBAPIError):                                       # and the database refuses the combination
        await db.execute(update(SalesLead).values(is_synthetic=True))
        await db.flush()
    await db.rollback()


async def test_only_the_seeding_path_creates_synthetic_leads_and_they_can_be_simulated(db, clean):
    admin = await _admin(db)
    async with _client() as c:
        h = _hdr(admin)
        r = await c.post(f"{BASE}/simulation/leads", headers=h, json={"count": 3, "product": "PROPERTY"})
        assert r.status_code == 201, r.text
        data = r.json()["data"]
        assert len(data) == 3 and all(l["is_synthetic"] and l["source"] == "SYNTHETIC" for l in data)
        assert (await c.post(f"{BASE}/simulation/leads", headers=h, json={"count": 1, "product": "NOPE"})).status_code == 422
        assert (await c.post(f"{BASE}/simulation/leads", headers=h, json={"count": 99})).status_code == 422
        r = await c.post(f"{BASE}/leads/{data[0]['id']}/simulate-call", headers=h,
                         json={"persona": "NOT_INTERESTED", "simulated_at": T0.isoformat()})
        assert r.json()["status"] == "COMPLETED"
    more = await service.seed_synthetic_leads(db, count=2, product="POS", actor=None, with_consent=False)
    await db.commit()
    assert len({l.business_name for l in more}) == 2
    recs = (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.evidence_type == "OTHER"))).scalars().all()
    # 3 seeded leads x (VOICE_CALL + EMAIL): since 0058g synthetic leads also carry a synthetic e-mail consent
    assert sorted(r_.channel for r_ in recs) == ["EMAIL"] * 3 + ["VOICE_CALL"] * 3
    assert all(r_.recorded_by_admin_user_id is None and r_.verified_by_admin_user_id is None for r_ in recs)


# ── Callbacks count toward the cap and gap; the window holds the whole call ──

async def test_a_due_callback_still_respects_the_attempt_cap(db, clean):
    lead = await _lead(db)
    await _call(db, lead, "BUSY_CALLBACK")
    await db.execute(update(SalesLead).where(SalesLead.id == lead.id).values(call_attempts=3))
    await db.commit()
    due = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=at(7, 10, 0))
    assert due.status == "BLOCKED" and "MAX_ATTEMPTS_REACHED" in due.blocked_codes and "CALLBACK_NOT_DUE" not in due.blocked_codes


async def test_the_calling_window_covers_the_whole_call(db, clean):
    lead = await _lead(db)
    await service.update_settings(db, {"max_call_seconds": 480}, None)
    await db.commit()
    tue = lambda h, m: at(0, h, m)   # noqa: E731  Tuesday, default window 09:00-17:00
    late = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=tue(16, 55))
    assert late.status == "BLOCKED" and late.blocked_codes == ["CALL_WOULD_END_AFTER_WINDOW"]
    inside = await _call(db, lead, "INTERESTED_RESTAURANT_OWNER", at=tue(16, 50))        # ends 16:58 at the latest
    assert inside.status == "COMPLETED"


async def test_next_window_respects_the_call_length(db, clean):
    st = await compliance.get_settings_row(db)
    nxt = compliance.next_window_open(at(0, 16, 55), st, st.max_call_seconds)
    # first slot of the next working morning on the 15-minute grid: the whole 8-minute call fits, tonight's 16:55 does not
    assert at(1, 9, 0) <= nxt < at(1, 9, 15)


# ── NCC opt-out registry import (file only) ──────────────────────────────────

REGISTRY = (b"Cell Number,Registered,Notes\n"
            b"082 555 0501,2026-01-01,x\n"
            b"+27 82 555 0502,2026-01-02,\n"
            b"0825550501,2026-01-03,duplicate in file\n"
            b"not-a-number,2026-01-04,\n"
            b",,\n"
            b"082 555 0503,2026-01-05,\n")


async def test_registry_import_dry_run_then_apply(db, clean):
    admin = await _admin(db)
    await service.add_suppression(db, phone="082 555 0503", email=None, reason="MANUAL", note=None, actor=admin.id)
    matching = await _lead(db, consent=False, phone="+27825550502")
    await db.commit()
    async with _client() as c:
        h = _hdr(admin)
        dry = (await c.post(f"{BASE}/suppressions/import", headers=h, files={"file": ("ncc.csv", REGISTRY, "text/csv")})).json()
        assert dry["dry_run"] is True and dry["rows"] == 6 and dry["invalid_rows"] == 1 and dry["blank_rows"] == 1
        assert dry["duplicates_in_file"] == 1 and dry["unique_numbers"] == 3 and dry["already_suppressed"] == 1
        assert dry["to_add"] == 2 and dry["added"] == 0 and dry["leads_that_would_be_opted_out"] == 1
        assert "not-a-number" not in json.dumps(dry) and "5550501" not in json.dumps(dry)          # values are never echoed
        assert (await db.execute(select(func.count(SalesSuppression.id)))).scalar_one() == 1       # a dry run wrote nothing
        done = (await c.post(f"{BASE}/suppressions/import", headers=h, data={"dry_run": "false"},
                             files={"file": ("ncc.csv", REGISTRY, "text/csv")})).json()
        assert done["added"] == 2 and done["leads_opted_out"] == 1
        again = (await c.post(f"{BASE}/suppressions/import", headers=h, data={"dry_run": "false"},
                              files={"file": ("ncc.csv", REGISTRY, "text/csv")})).json()
        assert again["added"] == 0 and again["already_suppressed"] == 3                              # idempotent
        bad = await c.post(f"{BASE}/suppressions/import", headers=h, files={"file": ("x.csv", b"foo,bar\n1,2\n", "text/csv")})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "MISSING_COLUMN"
    rows = (await db.execute(select(SalesSuppression.reason, SalesSuppression.hmac_key_id))).all()
    assert sorted(rows) == [("MANUAL", "v1"), ("NCC_REGISTRY", "v1"), ("NCC_REGISTRY", "v1")]
    await db.refresh(matching)
    assert matching.do_not_contact and matching.do_not_contact_reason == "NCC_REGISTRY" and matching.status == "DO_NOT_CONTACT"
    # imported numbers now block an import of the same contact
    r = await service.import_csv(db, b"business_name,phone\nBlocked Cafe,082 555 0501\n", None, dry_run=True)
    assert r["suppressed"] == 1
    audit = (await db.execute(select(AuditEvent.diff_json).where(AuditEvent.action == "sales.suppression.registry_imported"))).scalars().all()
    assert audit and "5550501" not in json.dumps(audit)


# ── The simulation-only guarantee: calls untouched; campaigns LIVE only with a recorded e-mail authorisation (0058h) ──

async def test_simulation_only_constraints_are_unchanged(db, clean):
    defs = dict((await db.execute(text(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conname IN "
        "('ck_sales_campaigns_simulation_only', 'ck_sales_calls_simulation_only', 'ck_sales_campaigns_mode_gate')"))).all())
    assert set(defs) == {"ck_sales_calls_simulation_only", "ck_sales_campaigns_mode_gate"}
    assert defs["ck_sales_calls_simulation_only"] == "CHECK (((mode)::text = 'SIMULATION'::text))"
    lead = await _lead(db)
    with pytest.raises(DBAPIError):
        await db.execute(text("INSERT INTO sales_calls (id, lead_id, mode, provider, status, review_status, cost_basis) "
                              "SELECT gen_random_uuid(), :l, 'LIVE', 'x', 'DIALING', 'NONE', 'ESTIMATED'"), {"l": lead.id})
    await db.rollback()
    ins = ("INSERT INTO sales_campaigns (id, name, mode, status, channel, max_attempts_per_lead, min_hours_between_attempts, "
           "daily_call_cap, budget_cap_cents, spent_cents, audience, max_follow_ups, follow_up_days, daily_send_cap, "
           "live_authorised_by_admin_user_id, live_authorised_at, live_copy_sha256, created_at, updated_at) "
           "VALUES (gen_random_uuid(), 'x', :mode, 'DRAFT', :ch, 1, 48, 0, 0, 0, '{}', 1, 5, 10, :by, :at, :h, now(), now())")
    admin = (await db.execute(text("SELECT id FROM admin_users LIMIT 1"))).scalar_one_or_none()
    full = {"by": admin, "at": datetime.now(timezone.utc), "h": "0" * 64}
    for mode, ch, auth in (("LIVE", "EMAIL", {"by": None, "at": None, "h": None}),      # no authorisation
                           ("LIVE", "EMAIL", full | {"h": None}),                     # no copy fingerprint
                           ("LIVE", "CALL", full)):                                    # calls never go live
        with pytest.raises(DBAPIError, match="ck_sales_campaigns_mode_gate"):
            await db.execute(text(ins), {"mode": mode, "ch": ch, **auth})
        await db.rollback()
    if admin is not None:                                                             # the one valid LIVE shape
        await db.execute(text(ins), {"mode": "LIVE", "ch": "EMAIL", **full})
        await db.rollback()
