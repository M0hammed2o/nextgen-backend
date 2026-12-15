"""E-mail campaigns (0058g) against a real Postgres: simulated sender, synthetic leads only."""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select

from admin_api.app.sales import campaign_mail, controls, service
from admin_api.app.sales.mail import engine
from admin_api.app.sales.mail.providers import SimulatedMailbox, SimulatedSender
from backend.app.core import crypto
from backend.app.core.config import get_settings
from shared.models.mia_email import MiaConsultationRequest, MiaEmailMessage, MiaEmailOutbox, MiaEmailThread, MiaMailboxState
from shared.models.sales_assistant import (SalesCampaign, SalesCampaignLead, SalesConsentRecord, SalesLead, SalesSettings,
                                           SalesSuppression)

NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)      # Tuesday 10:00 SAST


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "integration-test-lookup-key-0123456789abcdef")
    monkeypatch.setenv("SALES_ASSISTANT_ENABLED", "true")
    get_settings.cache_clear()
    crypto._fernet.cache_clear()
    yield
    get_settings.cache_clear()
    crypto._fernet.cache_clear()


@pytest.fixture
async def clean(db):
    async def wipe():
        for t in (SalesCampaignLead, SalesCampaign, MiaConsultationRequest, MiaEmailOutbox, MiaEmailMessage, MiaEmailThread,
                  MiaMailboxState, SalesSuppression, SalesConsentRecord):
            await db.execute(delete(t))
        await db.execute(delete(SalesLead).where(SalesLead.is_synthetic.is_(True)))
        await db.commit()
        await controls.set_paused(db, False, None, None, NOW)
        await controls.update(db, {"campaign_daily_email_cap": 50}, None)
        st = (await db.execute(select(SalesSettings).where(SalesSettings.id == 1))).scalar_one_or_none()
        if st is not None:
            st.emergency_stop = False
        await db.commit()
    await wipe()
    yield
    await wipe()


def settings(**kw):
    base = dict(MIA_FROM_ADDRESS="mia@nextgenintelligence.co.za", MIA_FROM_NAME="Mia, NextGen Intelligence AI assistant",
                MARKETING_CONTACT_NOTIFY_TO="info@nextgenintelligence.co.za", MIA_AUTO_SEND_CATEGORIES="", MIA_FOLLOW_UP_DAYS=3,
                MIA_DAILY_SUMMARY_HOUR=23, MIA_CONSULTATION_REP_ID="")
    base.update(kw)
    return types.SimpleNamespace(**base)


async def _campaign(db, n=2, **kw):
    leads = await service.seed_synthetic_leads(db, count=n, product="POS", actor=None)
    c = await campaign_mail.create(db, {"name": "Durban restaurants", "sector": "RESTAURANT_RETAIL_POS", **kw}, None)
    res = await campaign_mail.add_leads(db, c, [l.id for l in leads], None, NOW)
    assert res["added"] == n
    await service.transition_campaign(db, c, "start", None, None)
    await db.commit()
    return c, leads


def reply(to_msg_id: str, frm: str, body: str) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, "mia@nextgenintelligence.co.za", "Re: hello"
    m["Message-ID"], m["In-Reply-To"], m["References"] = f"<{uuid.uuid4()}@x.test>", to_msg_id, to_msg_id
    m.set_content(body)
    return m.as_bytes()


async def test_sectors_without_a_live_published_offering_cannot_be_campaigned(db, clean):
    # Proplyst and GenBridge Fleet Governance belong to GENBRIDGE (Pty) Ltd (live site, genbridge.ts): never campaigned.
    for sector in ("PROPERTY_MANAGEMENT", "FLEET_GOVERNANCE"):
        with pytest.raises(campaign_mail.CampaignError) as e:
            await campaign_mail.create(db, {"sector": sector}, None)
        assert e.value.code == "SECTOR_NOT_CAMPAIGN_READY"
    with pytest.raises(campaign_mail.CampaignError) as e:
        await campaign_mail.create(db, {"sector": "INVENTORY", "mode": "LIVE"}, None)
    assert e.value.code == "LIVE_MODE_NOT_AVAILABLE"


async def test_every_campaign_ready_offering_passes_the_claim_checks(db, clean):
    """Every published offering, with EVERY one of its client references, must compose to copy Mia's own outbound guard
    accepts - otherwise a campaign for that sector would always be held. AI camera monitoring is live on the deployed
    site (ai-security.ts); Proplyst/Fleet are GenBridge's and stay out."""
    import dataclasses
    from admin_api.app.sales import portfolio
    ready = [s for s, o in portfolio.OFFERINGS.items() if o.campaign_ready]
    assert "AI_CAMERAS_SECURITY" in ready and "PROPERTY_MANAGEMENT" not in ready and "FLEET_GOVERNANCE" not in ready
    lead = types.SimpleNamespace(business_name="Example Trading", city="Durban", email_enc=None)
    for sector in ready:
        c = await campaign_mail.create(db, {"name": f"t-{sector}", "sector": sector}, None)
        off = portfolio.OFFERINGS[sector]
        for ref in off.references or ((),):
            variant = dataclasses.replace(off, references=(ref,) if ref else ())
            orig = portfolio.OFFERINGS[sector]
            portfolio.OFFERINGS[sector] = variant
            try:
                for stage in (0, 1):
                    _, body, flags = campaign_mail.compose(c, lead, stage=stage)
                    assert flags == [], (sector, ref, stage, flags)
                    assert "GenBridge" not in body and "GENBRIDGE" not in body
            finally:
                portfolio.OFFERINGS[sector] = orig


async def test_owner_copy_with_a_price_or_link_is_refused(db, clean):
    for intro in ("Only R499 per month!", "See https://evil.example.com/offer"):
        with pytest.raises(campaign_mail.CampaignError) as e:
            await campaign_mail.create(db, {"sector": "INVENTORY", "intro": intro}, None)
        assert e.value.code == "COPY_NOT_APPROVED"


async def test_preview_discloses_ai_offers_the_free_consultation_and_passes_the_guard(db, clean):
    c, leads = await _campaign(db, 1)
    p = await campaign_mail.preview(db, c, leads[0].id, NOW)
    first = p["emails"][0]
    assert "AI assistant" in first["body"] and "free consultation" in first["body"].lower()
    assert "unsubscribe" in first["body"].lower() and first["guard_flags"] == []
    assert len(p["emails"]) == 1 + c.max_follow_ups


async def test_real_leads_are_refused_in_simulation(db, clean):
    real = await service.create_lead(db, {"business_name": "Real Cafe", "email": "owner@realcafe.co.za", "city": "Durban"}, None)
    c = await campaign_mail.create(db, {"sector": "RESTAURANT_RETAIL_POS"}, None)
    res = await campaign_mail.add_leads(db, c, [real.id], None, NOW)
    assert res["added"] == 0 and "REAL_LEAD_IN_SIMULATION" in res["skipped"][0]["codes"]
    await db.delete(real)
    await db.commit()


async def test_campaign_sends_in_business_hours_then_a_reply_suspends_the_lead(db, clean):
    c, leads = await _campaign(db, 2)
    box, out, st = SimulatedMailbox(), SimulatedSender(), settings()
    r = await engine.run_cycle(db, st, box, out, NOW)
    assert r["campaigns"]["queued"] == 2 and len(out.sent) == 2
    assert all(m["To"].endswith("@synthetic.example.test") for m in out.sent)
    first = out.sent[0]
    # the prospect replies: sequence suspended, no follow-up for them
    box.deliver(reply(first["Message-ID"], first["To"], "Yes please, interested in a consultation."))
    await engine.run_cycle(db, st, box, out, NOW + timedelta(minutes=2))
    rows = {cl.status for cl in (await db.execute(select(SalesCampaignLead))).scalars().all()}
    assert "REPLIED" in rows
    out.sent.clear()
    later = NOW + timedelta(days=8)          # past the follow-up date, still Tuesday-ish business hours
    later = later.replace(hour=8)
    await engine.run_cycle(db, st, box, out, later)
    campaign_to = [m["To"] for m in out.sent if m["Subject"].startswith("Re:")]
    assert first["To"] not in campaign_to and len(campaign_to) == 1     # only the lead who did not reply is followed up


async def test_unsubscribe_reply_suppresses_and_stops_the_sequence(db, clean):
    c, leads = await _campaign(db, 1)
    box, out, st = SimulatedMailbox(), SimulatedSender(), settings()
    await engine.run_cycle(db, st, box, out, NOW)
    m = out.sent[0]
    box.deliver(reply(m["Message-ID"], m["To"], "unsubscribe"))
    await engine.run_cycle(db, st, box, out, NOW + timedelta(minutes=2))
    [cl] = (await db.execute(select(SalesCampaignLead))).scalars().all()
    assert cl.status == "UNSUBSCRIBED"
    assert (await db.execute(select(SalesSuppression))).scalars().first() is not None


async def test_outside_business_hours_paused_and_emergency_stop_send_nothing(db, clean):
    c, _ = await _campaign(db, 1)
    st = settings()
    saturday = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
    assert (await campaign_mail.run(db, st, saturday))["reason"] == "outside business hours"
    await controls.set_paused(db, True, "test", None, NOW)
    assert (await campaign_mail.run(db, st, NOW))["reason"] == "paused"
    await controls.set_paused(db, False, None, None, NOW)
    await service.set_emergency_stop(db, True, "test", None)
    await db.commit()
    assert (await campaign_mail.run(db, st, NOW))["reason"] == "emergency_stop"
    await db.refresh(c)
    assert c.status == "PAUSED"            # the emergency stop pauses active campaigns too
    await service.set_emergency_stop(db, False, None, None)
    await db.commit()


async def test_daily_cap_limits_campaign_email(db, clean):
    await controls.update(db, {"campaign_daily_email_cap": 1}, None)
    await db.commit()
    c, _ = await _campaign(db, 3)
    r = await campaign_mail.run(db, settings(), NOW)
    assert r["queued"] == 1 and r["reason"] == "daily e-mail cap reached"
    rep = await campaign_mail.report(db, c)
    assert rep["simulated"] is True and rep["leads"]["QUEUED"] == 3
