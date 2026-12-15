"""E-mail campaigns (0058g) against a real Postgres: simulated sender, synthetic leads only."""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select

from admin_api.app.sales import campaign_mail, controls, identity, service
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


# ── LIVE campaigns (0058h): gated, authorised copy, final pre-send check. A fake LIVE sender: nothing leaves. ──

class LiveSender:
    simulated = False

    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(msg)


LIVE = dict(MIA_CAMPAIGNS_LIVE=True, MIA_EMAIL_LIVE=True)


async def _real_consented_lead(db, email, name):
    """A real lead with EMAIL consent recorded by one admin and verified by ANOTHER (the four-eyes rule)."""
    from admin_api.app.sales.service import create_lead
    from tests.integration.test_sales_assistant_realdb import _admin
    recorder, verifier = await _admin(db), await _admin(db)
    lead = await create_lead(db, {"business_name": name, "email": email, "city": "Durban", "source": "INBOUND_ENQUIRY"}, None)
    db.add(SalesConsentRecord(lead_id=lead.id, channel="EMAIL", basis="EXPRESS_CONSENT", status="GRANTED", evidence_type="OTHER",
                              evidence_reference_enc=identity.enc("test form"), obtained_at=NOW - timedelta(days=1),
                              expires_at=NOW + timedelta(days=300), verified_at=NOW,
                              recorded_by_admin_user_id=recorder.id, verified_by_admin_user_id=verifier.id))
    lead.status = "CONTACT_PERMITTED"
    await db.flush()
    return lead


@pytest.fixture
async def live_clean(db):
    from shared.models.admin import AdminUser
    yield
    await db.execute(delete(SalesCampaignLead))
    await db.execute(delete(SalesCampaign))
    await db.execute(delete(SalesConsentRecord))
    await db.execute(delete(SalesLead).where(SalesLead.business_name.like("LiveTest %")))
    await db.execute(delete(AdminUser).where(AdminUser.email.like("sales-it-%")))
    await db.commit()


async def _live_campaign(db, st, leads, **kw):
    from tests.integration.test_sales_assistant_realdb import _admin
    admin = await _admin(db)
    c = await campaign_mail.create(db, {"name": "Live test", "sector": "INVENTORY", "max_follow_ups": 1, **kw}, None)
    await campaign_mail.authorise_live(db, st, c, admin.id, NOW)
    res = await campaign_mail.add_leads(db, c, [l.id for l in leads], None, NOW)
    assert res["added"] == len(leads), res
    await service.transition_campaign(db, c, "start", None, None)
    await db.commit()
    return c, admin


async def test_live_authorisation_needs_the_deployment_switches(db, clean, live_clean):
    from tests.integration.test_sales_assistant_realdb import _admin
    admin = await _admin(db)
    c = await campaign_mail.create(db, {"name": "x", "sector": "INVENTORY"}, None)
    for st in (settings(), settings(MIA_CAMPAIGNS_LIVE=True), settings(MIA_EMAIL_LIVE=True)):
        with pytest.raises(campaign_mail.CampaignError) as e:
            await campaign_mail.authorise_live(db, st, c, admin.id, NOW)
        assert e.value.code == "LIVE_NOT_ENABLED"
    assert c.mode == "SIMULATION"


async def test_authorised_live_campaign_reaches_a_consented_real_lead_once(db, clean, live_clean):
    st = settings(**LIVE)
    lead = await _real_consented_lead(db, "buyer@livetest.example.co.za", "LiveTest Wholesale")
    c, _ = await _live_campaign(db, st, [lead])
    assert c.mode == "LIVE" and len(c.live_copy_sha256) == 64 and c.live_authorised_at
    r = await campaign_mail.run(db, st, NOW)
    await db.commit()
    cl = (await db.execute(select(SalesCampaignLead).where(SalesCampaignLead.campaign_id == c.id))).scalar_one()
    assert r["queued"] == 1, (r, cl.status, cl.last_eligibility_codes)
    [row] = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.kind == "CAMPAIGN"))).scalars().all()
    assert row.simulated is False
    out = LiveSender()
    res = await engine.send_due(db, st, out, NOW)
    assert res["sent"] == 1 and [m["To"] for m in out.sent] == ["buyer@livetest.example.co.za"]
    assert out.sent[0]["List-Unsubscribe"] and "AI assistant" in out.sent[0].get_content()


@pytest.mark.parametrize("change", ["copy_changed", "switch_off", "suppressed", "consent_withdrawn", "unsubscribed", "paused_campaign",
                                    "cancelled_campaign"])
async def test_final_check_stops_a_queued_live_email(db, clean, live_clean, change):
    st = settings(**LIVE)
    lead = await _real_consented_lead(db, "ops@livetest.example.co.za", "LiveTest Supplies")
    c, _ = await _live_campaign(db, st, [lead])
    await campaign_mail.run(db, st, NOW)
    await db.commit()
    [row] = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.kind == "CAMPAIGN"))).scalars().all()
    send_st = st
    if change == "copy_changed":
        c.intro = "A new opening line nobody authorised."
    elif change == "switch_off":
        send_st = settings(MIA_CAMPAIGNS_LIVE=False, MIA_EMAIL_LIVE=True)
    elif change == "suppressed":
        await service.add_suppression(db, phone=None, email="ops@livetest.example.co.za", reason="OPT_OUT_REQUEST", note="t", actor=None)
    elif change == "consent_withdrawn":
        for rec in (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.lead_id == lead.id))).scalars():
            rec.status = "WITHDRAWN"
    elif change == "unsubscribed":
        cl = (await db.execute(select(SalesCampaignLead).where(SalesCampaignLead.campaign_id == c.id))).scalar_one()
        cl.status = "UNSUBSCRIBED"
    elif change == "paused_campaign":
        await service.transition_campaign(db, c, "pause", "owner paused", None)
    elif change == "cancelled_campaign":
        await service.transition_campaign(db, c, "cancel", "owner cancelled", None)
    await db.commit()
    out = LiveSender()
    res = await engine.send_due(db, send_st, out, NOW)
    assert out.sent == [] and res["sent"] == 0
    await db.refresh(row)
    if change == "paused_campaign":
        assert row.status == "APPROVED" and row.next_attempt_at > NOW            # held, not lost
    else:
        assert row.status == "CANCELLED" and row.last_error


async def test_frequency_limit_holds_a_second_campaign_to_the_same_address(db, clean, live_clean):
    st = settings(**LIVE)
    lead = await _real_consented_lead(db, "freq@livetest.example.co.za", "LiveTest Freq")
    await _live_campaign(db, st, [lead])
    await campaign_mail.run(db, st, NOW)
    await db.commit()
    out = LiveSender()
    assert (await engine.send_due(db, st, out, NOW))["sent"] == 1
    await _live_campaign(db, st, [lead], name="Second")
    await campaign_mail.run(db, st, NOW + timedelta(hours=1))
    await db.commit()
    res = await engine.send_due(db, st, out, NOW + timedelta(hours=1))
    assert res["sent"] == 0 and res["held"] == 1 and len(out.sent) == 1


async def test_synthetic_leads_never_join_a_live_campaign(db, clean, live_clean):
    st = settings(**LIVE)
    from tests.integration.test_sales_assistant_realdb import _admin
    admin = await _admin(db)
    c = await campaign_mail.create(db, {"name": "x", "sector": "INVENTORY", "max_follow_ups": 0}, None)
    await campaign_mail.authorise_live(db, st, c, admin.id, NOW)
    synth = await service.seed_synthetic_leads(db, count=1, product="POS", actor=None)
    res = await campaign_mail.add_leads(db, c, [synth[0].id], None, NOW)
    assert res["added"] == 0 and "SYNTHETIC_IN_LIVE" in res["skipped"][0]["codes"]


# ── Security review 2026-12-15: M1 (edited copy), M2 (revoke/re-authorise), M3 (concurrent sends) ─────────────────

async def _queued_live(db):
    st = settings(**LIVE)
    lead = await _real_consented_lead(db, "sec@livetest.example.co.za", "LiveTest Security")
    c, admin = await _live_campaign(db, st, [lead])
    await campaign_mail.run(db, st, NOW)
    await db.commit()
    [row] = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.kind == "CAMPAIGN"))).scalars().all()
    return st, c, admin, row


async def test_campaign_email_body_cannot_be_edited_on_approval(db, clean, live_clean):
    from backend.app.core.errors import AppError
    _, _, admin, row = await _queued_live(db)
    row.status = "DRAFT"
    await db.commit()
    with pytest.raises(AppError) as e:
        await engine.approve(db, row, admin.id, NOW, body="Different words nobody authorised.", acknowledge_flags=True)
    assert e.value.code == "CAMPAIGN_COPY_LOCKED"


async def test_live_email_with_acknowledged_safety_flags_is_not_sent(db, clean, live_clean):
    st, _, _, row = await _queued_live(db)
    row.guard_flags = ["PRICE_FIGURE"]
    await db.commit()
    out = LiveSender()
    res = await engine.send_due(db, st, out, NOW)
    await db.refresh(row)
    assert out.sent == [] and res["sent"] == 0 and row.status == "CANCELLED"


async def test_revoke_cancels_queued_mail_so_reauthorising_cannot_release_it(db, clean, live_clean):
    st, c, admin, row = await _queued_live(db)
    await campaign_mail.revoke_live(db, c, admin.id, NOW)
    await db.commit()
    await db.refresh(row)
    assert row.status == "CANCELLED"
    await service.transition_campaign(db, c, "pause", "re-authorising", None)
    await campaign_mail.authorise_live(db, st, c, admin.id, NOW)
    await service.transition_campaign(db, c, "resume", None, None)
    await db.commit()
    assert c.mode == "LIVE" and c.status == "ACTIVE"
    out = LiveSender()
    assert (await engine.send_due(db, st, out, NOW))["sent"] == 0 and out.sent == []


async def test_live_campaign_sends_are_serialised_by_an_advisory_lock(db, clean, live_clean):
    import asyncio
    from sqlalchemy import text
    from tests.integration._db import get_session_factory
    st, _, _, row = await _queued_live(db)
    async with get_session_factory()() as other:
        await other.execute(text("SELECT pg_advisory_xact_lock(hashtext('mia-campaign-send'))"))   # another sender mid-send
        task = asyncio.create_task(engine.send_due(db, st, LiveSender(), NOW))
        await asyncio.sleep(1.0)
        assert not task.done()                     # waits rather than counting the frequency/cap concurrently
        await other.rollback()
    assert (await asyncio.wait_for(task, 10))["sent"] == 1
