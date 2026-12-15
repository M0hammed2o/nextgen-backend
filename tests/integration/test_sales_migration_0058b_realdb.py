"""
Migration 0058c_sales_crm_qualification round trip on REAL data: downgrade to 0087, store plaintext the way 0087 did,
upgrade, and prove the data migration (encryption, four-eyes clean-up, expiry back-fill, synthetic/source alignment),
then re-run safety (stamp back and upgrade again over the already-migrated schema) and the downgrade path.

OPT-IN, because it rewrites the schema of the test database and must not run beside other tests:

    MIA_MIGRATION_ROUNDTRIP=1 python -m pytest tests/integration/test_sales_migration_0088_realdb.py -q

Without the variable the single test is skipped. It always leaves the database at head.
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from backend.app.core import crypto
from backend.app.core.config import get_settings
from shared.models.admin import AdminUser
from tests.integration._db import dispose_engine, get_session_factory

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not os.environ.get("MIA_MIGRATION_ROUNDTRIP"), reason="opt-in: rewrites the test schema")


def _alembic(*args: str) -> str:
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stderr[-2000:]}"
    return r.stderr


async def _sql(stmt: str, params: dict | None = None, *, fetch: bool = False):
    async with get_session_factory()() as s:
        res = await s.execute(text(stmt), params or {})
        out = res.fetchall() if fetch else None
        await s.commit()
    await dispose_engine()
    return out


async def test_0088_data_migration_rerun_safety_and_downgrade(monkeypatch):
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    crypto._fernet.cache_clear()
    try:
        await dispose_engine()
        _alembic("upgrade", "head")
        await _sql("DELETE FROM sales_leads")
        async with get_session_factory()() as sess:       # created at head with the ORM: the admin table is not part of 0088
            admin = AdminUser(email=f"sales-it-mig-{uuid.uuid4().hex[:6]}@example.test", password_hash="x", display_name="Mig", role="SUPER_ADMIN")
            sess.add(admin)
            await sess.commit()
            admin_id = admin.id
        await dispose_engine()
        _alembic("downgrade", "0058b_sales_assistant")

        lead_a, lead_b, lead_c, cons1, cons2, cons3, call_id, appt_id = (uuid.uuid4() for _ in range(8))
        lead_cols = ("(id, business_name, business_name_key, products_of_interest, source, status, interest_level, demo_requested, "
                     "do_not_contact, call_attempts, is_synthetic, contact_provenance, source_detail, created_at, updated_at)")
        for lid, name, synth, src in ((lead_a, "Mig A", False, "MANUAL"), (lead_b, "Mig B", True, "MANUAL"), (lead_c, "Mig C", False, "SYNTHETIC")):
            await _sql(f"INSERT INTO sales_leads {lead_cols} VALUES (:i, :n, :k, '[]'::jsonb, :src, 'NEW', 'UNKNOWN', false, false, 0, :syn, "
                       "'Met at the expo, stand 4', 'Expo list row 9', now(), now())",
                       {"i": lid, "n": name, "k": name.lower(), "src": src, "syn": synth})
        cons_cols = ("(id, lead_id, channel, basis, status, evidence_type, evidence_reference, evidence_note, obtained_at, expires_at, "
                     "recorded_by_admin_user_id, verified_by_admin_user_id, verified_at, created_at)")
        # 1: no expiry, verified by someone else   2: self-verified   3: expiry beyond the maximum
        await _sql(f"INSERT INTO sales_consent_records {cons_cols} VALUES (:i, :l, 'VOICE_CALL', 'EXPRESS_CONSENT', 'GRANTED', 'WEB_FORM', "
                   "'form-1', 'note one', now() - interval '10 days', NULL, NULL, NULL, NULL, now())", {"i": cons1, "l": lead_a})
        await _sql(f"INSERT INTO sales_consent_records {cons_cols} VALUES (:i, :l, 'VOICE_CALL', 'EXPRESS_CONSENT', 'GRANTED', 'WEB_FORM', "
                   "'form-2', NULL, now() - interval '10 days', now() + interval '100 days', :a, :a, now(), now())",
                   {"i": cons2, "l": lead_b, "a": admin_id})
        await _sql(f"INSERT INTO sales_consent_records {cons_cols} VALUES (:i, :l, 'EMAIL', 'EXPRESS_CONSENT', 'GRANTED', 'EMAIL', "
                   "'form-3', NULL, now() - interval '10 days', now() + interval '900 days', NULL, NULL, NULL, now())",
                   {"i": cons3, "l": lead_c})
        await _sql("INSERT INTO sales_calls (id, lead_id, mode, provider, status, blocked_codes, cost_telephony_micro, cost_stt_micro, "
                   "cost_llm_micro, cost_tts_micro, cost_total_cents, cost_basis, duration_seconds, billable_seconds, usage_json, "
                   "ai_disclosed, recording_disclosed, guard_violations, review_status, review_note, started_at) VALUES "
                   "(:i, :l, 'SIMULATION', 'mock', 'COMPLETED', '[]'::jsonb, 0, 0, 0, 0, 0, 'ESTIMATED', 0, 0, '{}'::jsonb, false, false, "
                   "'[]'::jsonb, 'NONE', 'reviewer wrote this', now())", {"i": call_id, "l": lead_a})
        await _sql("INSERT INTO sales_appointments (id, lead_id, demo_type, start_at, end_at, timezone, meeting_format, status, "
                   "calendar_provider, notes, created_at, updated_at) VALUES (:i, :l, 'POS', now() + interval '3 days', "
                   "now() + interval '3 days 30 minutes', 'Africa/Johannesburg', 'VIDEO', 'PENDING_REQUEST', 'NONE', 'bring the menu', now(), now())",
                   {"i": appt_id, "l": lead_a})

        _alembic("upgrade", "head")

        async def check_migrated():
            leads = await _sql("SELECT id, contact_provenance_enc, source_detail_enc, source, is_synthetic, hmac_key_id FROM sales_leads", fetch=True)
            by = {r[0]: r for r in leads}
            for lid in (lead_a, lead_b, lead_c):
                assert by[lid][1].startswith("enc1:") and by[lid][2].startswith("enc1:")
                assert crypto.decrypt_credential(by[lid][1]) == "Met at the expo, stand 4"
                assert crypto.decrypt_credential(by[lid][2]) == "Expo list row 9"
            assert by[lead_a][3] == "MANUAL" and by[lead_a][4] is False
            assert by[lead_b][3] == "SYNTHETIC" and by[lead_b][4] is True          # flagged synthetic -> source aligned
            assert by[lead_c][3] == "MANUAL" and by[lead_c][4] is False            # SYNTHETIC source without the flag -> not synthetic
            assert all(r[5] == "v1" for r in leads)
            cons = {r[0]: r for r in await _sql(
                "SELECT id, evidence_reference_enc, evidence_note_enc, expires_at - obtained_at, verified_at, verified_by_admin_user_id "
                "FROM sales_consent_records", fetch=True)}
            assert crypto.decrypt_credential(cons[cons1][1]) == "form-1" and crypto.decrypt_credential(cons[cons1][2]) == "note one"
            assert cons[cons1][3].days == 365                                       # NULL expiry back-filled to the maximum
            assert cons[cons3][3].days == 365                                       # beyond the maximum clamped to it
            assert cons[cons2][4] is None and cons[cons2][5] is None                # self-verification does not count
            assert cons[cons2][3].days in (109, 110)                                # an in-window expiry is left alone
            assert crypto.decrypt_credential((await _sql("SELECT review_note_enc FROM sales_calls", fetch=True))[0][0]) == "reviewer wrote this"
            assert crypto.decrypt_credential((await _sql("SELECT notes_enc FROM sales_appointments", fetch=True))[0][0]) == "bring the menu"
            cols = {(t, c) for t, c in await _sql("SELECT table_name, column_name FROM information_schema.columns "
                                                  "WHERE table_name LIKE 'sales_%'", fetch=True)}
            for gone in (("sales_leads", "contact_provenance"), ("sales_leads", "source_detail"), ("sales_calls", "review_note"),
                         ("sales_appointments", "notes"), ("sales_consent_records", "evidence_reference"),
                         ("sales_consent_records", "evidence_note")):
                assert gone not in cols
            assert (await _sql("SELECT count(*) FROM sales_settings", fetch=True))[0][0] == 1
            invalid = await _sql("SELECT conname FROM pg_constraint WHERE conname LIKE '%sales_%' AND NOT convalidated", fetch=True)
            assert invalid == []                                                    # every constraint validated
            bad_idx = await _sql("SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE NOT i.indisvalid", fetch=True)
            assert [r for r in bad_idx if r[0].startswith(("ix_sales", "uq_sales"))] == []

        await check_migrated()

        # RE-RUN SAFETY: forget the revision and apply it again over the already-migrated schema
        _alembic("stamp", "0058b_sales_assistant")
        _alembic("upgrade", "head")
        await check_migrated()

        # DOWNGRADE restores readable plaintext columns, then UPGRADE again
        _alembic("downgrade", "0058b_sales_assistant")
        row = (await _sql("SELECT contact_provenance, source_detail FROM sales_leads WHERE id = :i", {"i": lead_a}, fetch=True))[0]
        assert row == ("Met at the expo, stand 4", "Expo list row 9")
        assert (await _sql("SELECT evidence_reference FROM sales_consent_records WHERE id = :i", {"i": cons1}, fetch=True))[0][0] == "form-1"
        _alembic("upgrade", "head")
        await check_migrated()
    finally:
        _alembic("upgrade", "head")
        await _sql("DELETE FROM sales_leads")
        await _sql("DELETE FROM admin_users WHERE email LIKE 'sales-it-mig-%'")
        get_settings.cache_clear()
        crypto._fernet.cache_clear()
