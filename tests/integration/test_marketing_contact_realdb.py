"""Website contact form against a real Postgres (migration 0058a).

Proves: the enquiry is committed before {"ok": true}; idempotency key and 24 h content duplicates
create no second row; marketing consent is stored separately with timestamp and wording (DB CHECK
refuses consent without a timestamp); the email sweep sends once and records the audit trail.
"""

import time
import uuid
from datetime import datetime, timezone

import pytest
import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from backend.app.marketing import mailer
from backend.app.marketing.contact import MARKETING_CONSENT_WORDING, ContactSubmission, store_enquiry
from shared.models.marketing_enquiry import MarketingEnquiry, MarketingEnquiryEvent
from tests.integration._db import get_session_factory

ORIGIN = {"origin": "https://nextgenintelligence.co.za"}


def payload(**kw):
    base = {
        "name": "Thandi Nkosi", "email": f"t{uuid.uuid4().hex[:8]}@example.co.za", "phone": "+27 82 000 0000",
        "company": "Example Builders", "topic": "construction", "industry": "Construction",
        "preferredContact": "email", "message": "We need help with procurement approvals across three sites.",
        "consultation": True, "marketingConsent": False, "idempotencyKey": str(uuid.uuid4()),
        "startedAt": int(time.time() * 1000) - 30000,
    }
    base.update(kw)
    return base


@pytest.fixture
async def clean(db):
    yield
    await db.execute(delete(MarketingEnquiry).where(MarketingEnquiry.email.like("%@example.co.za")))
    await db.commit()


@pytest.fixture
async def client(monkeypatch):
    from backend.app.api.v1 import routes_marketing_contact as route
    from backend.app.db.session import get_db
    from backend.app.main import app

    monkeypatch.setattr(route.settings, "MARKETING_CONTACT_ENABLED", True)

    async def _db():
        async with get_session_factory()() as s:
            yield s

    app.dependency_overrides[get_db] = _db
    route.limiter.enabled = False
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 1234)), base_url="https://api.nextgenintelligence.co.za") as c:
        yield c
    route.limiter.enabled = True
    app.dependency_overrides.pop(get_db, None)


async def _count(db, email):
    return (await db.execute(select(func.count()).select_from(MarketingEnquiry).where(MarketingEnquiry.email == email))).scalar_one()


async def test_submit_persists_then_confirms(client, db, clean):
    p = payload()
    r = await client.post("/v1/marketing/contact", json=p, headers=ORIGIN)
    assert r.status_code == 200 and r.json() == {"ok": True}
    row = (await db.execute(select(MarketingEnquiry).where(MarketingEnquiry.email == p["email"]))).scalar_one()
    assert row.consultation_requested and not row.marketing_consent and row.marketing_consent_at is None
    assert row.ack_status == row.notify_status == "pending" and len(row.client_ip_hash) == 64
    events = (await db.execute(select(MarketingEnquiryEvent.event).where(MarketingEnquiryEvent.enquiry_id == row.id))).scalars().all()
    assert events == ["received"]


async def test_duplicates_create_no_second_row(client, db, clean):
    p = payload()
    assert (await client.post("/v1/marketing/contact", json=p, headers=ORIGIN)).json() == {"ok": True}
    assert (await client.post("/v1/marketing/contact", json=p, headers=ORIGIN)).json() == {"ok": True}  # same key
    assert (await client.post("/v1/marketing/contact", json={**p, "idempotencyKey": str(uuid.uuid4())}, headers=ORIGIN)).json() == {"ok": True}  # same content
    assert await _count(db, p["email"]) == 1


async def test_rejections(client, db, clean):
    p = payload()
    assert (await client.post("/v1/marketing/contact", json=p, headers={"origin": "https://evil.example"})).json()["error"] == "forbidden_origin"
    assert (await client.post("/v1/marketing/contact", json=p)).status_code == 403
    bad = await client.post("/v1/marketing/contact", json={**p, "email": "nope"}, headers=ORIGIN)
    assert bad.status_code == 400 and "email" in bad.json()["fields"]
    assert (await client.post("/v1/marketing/contact", content=b"x" * 20000, headers={**ORIGIN, "content-type": "application/json"})).status_code == 413
    spam = await client.post("/v1/marketing/contact", json={**p, "website": "http://spam"}, headers=ORIGIN)
    assert spam.json() == {"ok": True}
    assert await _count(db, p["email"]) == 0


async def test_disabled_returns_not_configured(client, monkeypatch, db, clean):
    from backend.app.api.v1 import routes_marketing_contact as route
    monkeypatch.setattr(route.settings, "MARKETING_CONTACT_ENABLED", False)
    r = await client.post("/v1/marketing/contact", json=payload(), headers=ORIGIN)
    assert r.status_code == 503 and r.json()["error"] == "not_configured"


async def test_marketing_consent_recorded_separately(db, clean):
    sub = ContactSubmission.model_validate(payload(marketingConsent=True))
    row, created = await store_enquiry(db, sub, ip_hash="", user_agent="ua")
    assert created and row.marketing_consent and row.marketing_consent_at is not None
    assert row.marketing_consent_wording == MARKETING_CONSENT_WORDING
    db.add(MarketingEnquiry(
        idempotency_key=str(uuid.uuid4()), dedupe_hash="x", name="X Y", email="bad@example.co.za", topic="other",
        message="0123456789", marketing_consent=True, marketing_consent_at=None,
    ))
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


async def test_email_sweep_sends_once_and_audits(db, clean):
    sub = ContactSubmission.model_validate(payload())
    row, _ = await store_enquiry(db, sub, ip_hash="", user_agent="")
    sent = []

    async def sender(_s, msg):
        sent.append(msg["To"])

    import types
    settings = types.SimpleNamespace(
        MIA_SMTP_HOST="h", MIA_SMTP_PORT=465, MIA_SMTP_USERNAME="u", MIA_SMTP_PASSWORD="p",
        MIA_FROM_ADDRESS="mia@nextgenintelligence.co.za", MIA_FROM_NAME="Mia", MARKETING_CONTACT_NOTIFY_TO="info@nextgenintelligence.co.za", MARKETING_ACK_REPLY_TO="mia@nextgenintelligence.co.za",
    )
    await mailer.send_due(db, settings, now=datetime.now(timezone.utc), sender=sender)
    await mailer.send_due(db, settings, now=datetime.now(timezone.utc), sender=sender)
    assert sorted(sent) == sorted(["info@nextgenintelligence.co.za", sub.email])
    await db.refresh(row)
    assert row.ack_status == row.notify_status == "sent"
    events = (await db.execute(select(MarketingEnquiryEvent.event).where(MarketingEnquiryEvent.enquiry_id == row.id))).scalars().all()
    assert sorted(events) == ["ack_sent", "notify_sent", "received"]


# ── concurrency ────────────────────────────────────────────────────────────

async def _store_in_own_session(sub):
    async with get_session_factory()() as s:
        row, created = await store_enquiry(s, sub, ip_hash="", user_agent="")
        return row.id, created


async def test_concurrent_same_key_stores_one_row(db, clean):
    import asyncio
    sub = ContactSubmission.model_validate(payload())
    results = await asyncio.gather(*[_store_in_own_session(sub) for _ in range(5)])
    assert len({rid for rid, _ in results}) == 1 and sum(c for _, c in results) == 1
    assert await _count(db, sub.email) == 1


async def test_concurrent_same_content_different_keys_stores_one_row(db, clean):
    import asyncio
    base = payload()
    subs = [ContactSubmission.model_validate({**base, "idempotencyKey": str(uuid.uuid4())}) for _ in range(5)]
    results = await asyncio.gather(*[_store_in_own_session(s) for s in subs])
    assert sum(c for _, c in results) == 1
    assert await _count(db, base["email"]) == 1


async def test_concurrent_email_sweeps_send_each_email_once(db, clean):
    import asyncio
    import types
    for _ in range(3):
        await store_enquiry(db, ContactSubmission.model_validate(payload()), ip_hash="", user_agent="")
    sent = []

    async def slow_sender(_s, msg):
        await asyncio.sleep(0.05)
        body = msg.get_content()
        ident = next((l.split(":", 1)[1].strip() for l in body.splitlines() if l.startswith("Enquiry ID:")), msg["To"])
        sent.append(("notify" if msg["To"] == "info@nextgenintelligence.co.za" else "ack", ident))

    settings = types.SimpleNamespace(
        MIA_SMTP_HOST="h", MIA_SMTP_PORT=465, MIA_SMTP_USERNAME="u", MIA_SMTP_PASSWORD="p",
        MIA_FROM_ADDRESS="mia@nextgenintelligence.co.za", MIA_FROM_NAME="Mia", MARKETING_CONTACT_NOTIFY_TO="info@nextgenintelligence.co.za", MARKETING_ACK_REPLY_TO="mia@nextgenintelligence.co.za",
    )

    async def sweep():
        async with get_session_factory()() as s:
            return await mailer.send_due(s, settings, sender=slow_sender)

    await asyncio.gather(sweep(), sweep(), sweep())
    assert len(sent) == 6 and len(set(sent)) == 6  # 3 enquiries x (ack + notify), no duplicates


async def test_crash_after_provider_accepts_is_retried_after_the_lease_with_the_same_message_id(db, clean):
    """A worker dies after SMTP accepted the founder notification but before the commit. Nothing is
    re-sent while the lease runs; afterwards the same email is re-sent with the SAME Message-ID
    (at-least-once; receivers can collapse it). The other email is unaffected."""
    import types
    from datetime import timedelta
    row, _ = await store_enquiry(db, ContactSubmission.model_validate(payload()), ip_hash="", user_agent="")
    rid = row.id
    settings = types.SimpleNamespace(
        MIA_SMTP_HOST="h", MIA_SMTP_PORT=465, MIA_SMTP_USERNAME="u", MIA_SMTP_PASSWORD="p",
        MIA_FROM_ADDRESS="mia@nextgenintelligence.co.za", MIA_FROM_NAME="Mia", MARKETING_CONTACT_NOTIFY_TO="info@nextgenintelligence.co.za", MARKETING_ACK_REPLY_TO="mia@nextgenintelligence.co.za",
    )
    accepted = []

    class WorkerDied(BaseException):
        pass

    async def accepts_then_dies(_s, msg):
        accepted.append(msg["Message-ID"])
        raise WorkerDied()      # provider has the message; our process dies before committing

    t0 = datetime.now(timezone.utc)
    async with get_session_factory()() as s:
        with pytest.raises(WorkerDied):
            await mailer.send_due(s, settings, now=t0, sender=accepts_then_dies)
    ok = []

    async def sender(_s, msg):
        ok.append(msg["Message-ID"])

    async with get_session_factory()() as s:   # restarted worker, inside the lease: nothing
        await mailer.send_due(s, settings, now=t0 + mailer.LEASE - timedelta(seconds=1), sender=sender)
    assert ok == []
    async with get_session_factory()() as s:   # after the lease: re-sent once, same Message-ID
        await mailer.send_due(s, settings, now=t0 + mailer.LEASE + timedelta(seconds=1), sender=sender)
    assert ok[0] == accepted[0] and len(ok) == 2
    async with get_session_factory()() as s:
        fresh = await s.get(MarketingEnquiry, rid)
        assert fresh.ack_status == fresh.notify_status == "sent"


# ── isolation from the Supabase REST roles ───────────────────────────────

async def test_rls_enabled_and_api_roles_have_no_access(db):
    from sqlalchemy import text
    rls = (await db.execute(text(
        "select relname, relrowsecurity from pg_class where relname in ('marketing_enquiries','marketing_enquiry_events')"
    ))).all()
    assert len(rls) == 2 and all(on for _, on in rls)
    roles = (await db.execute(text("select rolname from pg_roles where rolname in ('anon','authenticated')"))).scalars().all()
    if not roles:
        pytest.skip("no Supabase API roles in this database")
    for role in roles:
        for table in ("marketing_enquiries", "marketing_enquiry_events"):
            ok = (await db.execute(text("select has_table_privilege(:r, :t, 'SELECT')"), {"r": role, "t": table})).scalar_one()
            assert ok is False, f"{role} can read {table}"
