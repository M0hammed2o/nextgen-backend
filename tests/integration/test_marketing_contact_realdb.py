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
        MIA_FROM_ADDRESS="mia@nextgenintelligence.co.za", MIA_FROM_NAME="Mia", MARKETING_CONTACT_NOTIFY_TO="info@nextgenintelligence.co.za",
    )
    await mailer.send_due(db, settings, now=datetime.now(timezone.utc), sender=sender)
    await mailer.send_due(db, settings, now=datetime.now(timezone.utc), sender=sender)
    assert sorted(sent) == sorted(["info@nextgenintelligence.co.za", sub.email])
    await db.refresh(row)
    assert row.ack_status == row.notify_status == "sent"
    events = (await db.execute(select(MarketingEnquiryEvent.event).where(MarketingEnquiryEvent.enquiry_id == row.id))).scalars().all()
    assert sorted(events) == ["ack_sent", "notify_sent", "received"]
