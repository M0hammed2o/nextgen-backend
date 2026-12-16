"""
Industry e-mail campaigns (channel EMAIL on the existing sales_campaigns / sales_campaign_leads tables).

Safety model:
  * Campaigns are created in SIMULATION: every e-mail is a simulated outbox row, engine.send_due never hands a simulated
    row to a live mailbox, and simulation may only include synthetic leads (REAL_LEAD_IN_SIMULATION).
  * LIVE (0058h) is a separate, gated step - all of these must hold, and the database enforces the second:
      1. deployment switches MIA_CAMPAIGNS_LIVE and MIA_EMAIL_LIVE (off by default);
      2. a super-admin authorises the campaign (authorise_live): recorded who/when and the SHA-256 of the exact copy
         (every stage, rendered); any later change to the copy or the published wording voids the authorisation;
      3. a FINAL check immediately before each send (final_check, called by engine.send_due): switches, campaign
         ACTIVE + LIVE + authorised + copy unchanged, Mia not paused, lead eligibility (verified EMAIL consent, shared
         suppression, unsubscribe/bounce status, do-not-contact), a frequency limit across campaigns, and the daily caps.
  * Eligibility is re-checked for every e-mail at send time: verified EMAIL consent (POPIA s69 - a published address
    is never consent), the shared do-not-contact list, lead status, emergency stop, Mia paused.
  * Content: the owner's guard-checked opening + published offering wording (portfolio.py) + the free-consultation
    offer + AI disclosure + unsubscribe. No prices, no invented claims; the outbound guard runs on every body and a
    flagged e-mail becomes a draft for a person instead of being sent.
  * A reply, unsubscribe or bounce suspends that lead's sequence immediately (engine calls on_thread_event).
  * Sending only on South African business days, 08:00-17:00 SAST, within the campaign's and Mia's daily caps.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import compliance, controls, identity, portfolio
from admin_api.app.sales.auditlog import audit
from admin_api.app.sales.mail.guard import outbound_flags
from admin_api.app.sales.mail.respond import SIGNATURE
from shared.models.mia_email import MiaEmailOutbox, MiaEmailThread
from shared.models.mia_growth import SECTORS
from shared.models.sales_assistant import SalesCampaign, SalesCampaignLead, SalesLead

SAST = ZoneInfo("Africa/Johannesburg")
SEND_HOURS = (8, 17)
# Eligibility codes that will not clear by waiting: the lead leaves the sequence.
PERMANENT = {"REAL_LEAD_IN_SIMULATION", "NO_EMAIL", "DO_NOT_CONTACT", "LEAD_NOT_INTERESTED", "CONTACT_NOT_PERMITTED",
             "ALREADY_CUSTOMER", "DEMO_ALREADY_CONFIRMED", "NO_LAWFUL_BASIS", "SUPPRESSED", "LIVE_MODE_NOT_AVAILABLE",
             "SYNTHETIC_IN_LIVE"}
FREQUENCY_DAYS = 7        # at most one campaign e-mail per address per 7 days across ALL campaigns (follow-ups included)


def live_enabled(settings) -> bool:
    return bool(getattr(settings, "MIA_CAMPAIGNS_LIVE", False) and getattr(settings, "MIA_EMAIL_LIVE", False))


def copy_fingerprint(c: SalesCampaign) -> str:
    """SHA-256 of every stage of the e-mail as it would render for a fixed placeholder business. Changes whenever the
    owner's subject/opening, the sector, the published wording (portfolio.py), the signature or the sequence change."""
    import hashlib
    lead = SalesLead(business_name="{business}", business_name_key="{business}", city=None)
    parts = [c.sector or "", str(c.max_follow_ups)]
    for stage in range(0, 1 + c.max_follow_ups):
        subject, body, _ = compose(c, lead, stage=stage)
        parts += [subject, body]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


class CampaignError(ValueError):
    def __init__(self, code: str, msg: str, status: int = 422):
        super().__init__(msg)
        self.code, self.status = code, status


# ── content ─────────────────────────────────────────────────────────────────

def compose(c: SalesCampaign, lead: SalesLead, *, stage: int) -> tuple[str, str, list[str]]:
    """(subject, body, guard flags) for e-mail number `stage` (0 = first) of the sequence."""
    off = portfolio.OFFERINGS[c.sector]
    name = lead.business_name
    if stage == 0:
        subject = (c.subject or f"A free consultation for {name}")[:200]
        parts = ["Good day,", "",
                 f"I'm Mia, NextGen Intelligence's AI assistant, writing on behalf of our team in Durban to {name}"
                 + (f" in {lead.city}" if lead.city else "") + "."]
        if c.intro:
            parts += ["", c.intro.strip()]
        parts += ["", off.headline]
        for k in off.references[:1]:
            parts += ["", portfolio.reference_line(k)]
        parts += ["", portfolio.CONSULTATION,
                  "If that would be useful, simply reply to this email and a member of our team will arrange a time with you."]
    else:
        subject = ("Re: " + (c.subject or f"A free consultation for {name}"))[:200]
        parts = ["Good day,", "",
                 "I'm following up on my earlier email in case it was missed. If a free, no-obligation consultation would "
                 "help your business, reply to this email and our team will arrange a time. If not, no problem at all - "
                 "this is the last time I'll follow up on this."]
    parts += ["", SIGNATURE, portfolio.CONTACT_LINE,
              "You are receiving this because you agreed to hear from NextGen Intelligence."]
    body = "\n".join(parts)
    to = identity.dec(lead.email_enc) if lead.email_enc else ""
    return subject, body, outbound_flags(body, counterparty=to, product_key=off.kb_product)


def check_copy(sector: str, subject: str | None, intro: str | None) -> list[str]:
    """Guard the owner-written parts on their own, so a problem is reported where it was introduced."""
    text = f"{subject or ''}\n{intro or ''}\n{SIGNATURE}"
    return outbound_flags(text, counterparty=None, product_key=portfolio.OFFERINGS[sector].kb_product)


# ── campaign lifecycle ──────────────────────────────────────────────────────

async def create(db: AsyncSession, data: dict, actor: uuid.UUID | None) -> SalesCampaign:
    sector = data.get("sector")
    if sector not in SECTORS:
        raise CampaignError("UNKNOWN_SECTOR", "Choose one of the approved sectors")
    off = portfolio.OFFERINGS[sector]
    if not off.campaign_ready:
        raise CampaignError("SECTOR_NOT_CAMPAIGN_READY", f"{sector}: {off.hold_reason}", 409)
    if (data.get("mode") or "SIMULATION") != "SIMULATION":
        raise CampaignError("LIVE_MODE_NOT_AVAILABLE", "Only SIMULATION e-mail campaigns exist until live sending is authorised")
    subject, intro = (data.get("subject") or "").strip() or None, (data.get("intro") or "").strip() or None
    if intro and len(intro) > 1200:
        raise CampaignError("INTRO_TOO_LONG", "Keep the opening under 1,200 characters")
    flags = check_copy(sector, subject, intro)
    if flags:
        raise CampaignError("COPY_NOT_APPROVED", "The subject/opening needs changing: " + ", ".join(flags))
    c = SalesCampaign(name=(data.get("name") or "").strip()[:255] or f"{sector.title()} e-mail campaign", channel="EMAIL",
                      sector=sector, product_focus=off.kb_product, mode="SIMULATION", status="DRAFT", subject=subject, intro=intro,
                      audience=data.get("audience") or {}, max_follow_ups=int(data.get("max_follow_ups", 1)),
                      follow_up_days=int(data.get("follow_up_days", 5)), daily_send_cap=int(data.get("daily_send_cap", 25)),
                      max_attempts_per_lead=1 + int(data.get("max_follow_ups", 1)), min_hours_between_attempts=48,
                      budget_cap_cents=0, created_by_admin_user_id=actor)
    if not (0 <= c.max_follow_ups <= 2 and 2 <= c.follow_up_days <= 30 and 0 <= c.daily_send_cap <= 500):
        raise CampaignError("OUT_OF_RANGE", "follow-ups 0-2, follow-up days 2-30, daily cap 0-500")
    c.max_attempts_per_lead = max(1, min(3, 1 + c.max_follow_ups))
    db.add(c)
    await db.flush()
    audit(db, actor, "campaign.created", "sales_campaign", c.id, {"channel": "EMAIL", "sector": sector})
    return c


async def audience(db: AsyncSession, c: SalesCampaign, now: datetime, *, limit: int = 200) -> list[dict]:
    """Candidate leads for the campaign's filters, each with its e-mail eligibility (nothing is added)."""
    a = c.audience or {}
    q = select(SalesLead).where(SalesLead.email_hash.is_not(None))
    if a.get("city"):
        q = q.where(func.lower(SalesLead.city) == str(a["city"]).lower())
    if a.get("industry"):
        q = q.where(func.lower(SalesLead.industry) == str(a["industry"]).lower())
    if a.get("fit_bands"):
        q = q.where(SalesLead.fit_band.in_(list(a["fit_bands"])))
    if a.get("synthetic_only", True):
        q = q.where(SalesLead.is_synthetic.is_(True))
    leads = (await db.execute(q.order_by(SalesLead.created_at).limit(limit))).scalars().all()
    st = await compliance.get_settings_row(db)
    out = []
    for lead in leads:
        el = await compliance.email_eligibility(db, lead, now=now, settings=st, campaign=None, mode=c.mode, live_enabled=True)
        out.append({"lead_id": str(lead.id), "business_name": lead.business_name, "city": lead.city,
                    "is_synthetic": lead.is_synthetic, "eligible": el.eligible, "codes": el.codes})
    return out


async def add_leads(db: AsyncSession, c: SalesCampaign, lead_ids: list[uuid.UUID], actor, now: datetime) -> dict:
    if c.channel != "EMAIL":
        raise CampaignError("NOT_EMAIL_CAMPAIGN", "Use the call campaign tools for this campaign")
    if c.status in ("COMPLETED", "CANCELLED"):
        raise CampaignError("CAMPAIGN_CLOSED", "This campaign is closed", 409)
    st = await compliance.get_settings_row(db)
    added, skipped = 0, []
    for lid in dict.fromkeys(lead_ids):
        lead = await db.get(SalesLead, lid)
        if lead is None:
            skipped.append({"lead_id": str(lid), "codes": ["NOT_FOUND"]})
            continue
        if (await db.execute(select(SalesCampaignLead.id).where(SalesCampaignLead.campaign_id == c.id,
                                                                SalesCampaignLead.lead_id == lid))).scalar_one_or_none():
            continue
        el = await compliance.email_eligibility(db, lead, now=now, settings=st, campaign=None, mode=c.mode, live_enabled=True)
        hard = [x for x in el.codes if x in PERMANENT]
        if hard:
            skipped.append({"lead_id": str(lid), "codes": hard})
            continue
        db.add(SalesCampaignLead(campaign_id=c.id, lead_id=lid, status="QUEUED", last_eligibility_codes=el.codes))
        added += 1
    audit(db, actor, "campaign.leads_added", "sales_campaign", c.id, {"added": added, "skipped": len(skipped)})
    return {"added": added, "skipped": skipped}


async def preview(db: AsyncSession, c: SalesCampaign, lead_id: uuid.UUID | None, now: datetime) -> dict:
    lead = await db.get(SalesLead, lead_id) if lead_id else None
    if lead is None:
        lead = SalesLead(business_name="Example Business (Pty) Ltd", business_name_key="example", city="Durban")
    out = []
    for stage in range(0, 1 + c.max_follow_ups):
        subject, body, flags = compose(c, lead, stage=stage)
        out.append({"stage": stage, "subject": subject, "body": body, "guard_flags": flags})
    return {"campaign_id": str(c.id), "lead": lead.business_name, "emails": out}


def _sendable_now(now: datetime) -> bool:
    local = now.astimezone(SAST)
    if local.weekday() >= 5 or local.date() in compliance.sa_public_holidays(local.year):
        return False
    return SEND_HOURS[0] <= local.hour < SEND_HOURS[1]


def _next_business_day(now: datetime, days: int) -> datetime:
    from admin_api.app.sales.mail.engine import add_business_days
    return add_business_days(now, days).astimezone(SAST).replace(hour=9, minute=0, second=0, microsecond=0)


async def run(db: AsyncSession, settings, now: datetime, *, campaign_id: uuid.UUID | None = None, limit: int = 100) -> dict:
    """Queue the campaign e-mails that are due. Idempotent per stage: a lead's stage only advances when its e-mail is
    queued, in the same transaction."""
    out = {"queued": 0, "held_for_review": 0, "skipped": 0, "deferred": 0, "reason": None}
    stop = await controls.halted(db)
    if stop:
        out["reason"] = stop
        return out
    if not _sendable_now(now):
        out["reason"] = "outside business hours"
        return out
    ctl = await controls.get(db)
    day_start = now.astimezone(SAST).replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(
        MiaEmailOutbox.kind == "CAMPAIGN", MiaEmailOutbox.created_at >= day_start))).scalar_one()
    global_left = max(0, ctl.campaign_daily_email_cap - sent_today)
    q = select(SalesCampaign).where(SalesCampaign.channel == "EMAIL", SalesCampaign.status == "ACTIVE")
    if campaign_id:
        q = q.where(SalesCampaign.id == campaign_id)
    st = await compliance.get_settings_row(db)
    for c in (await db.execute(q.with_for_update(skip_locked=True))).scalars().all():
        c_today = (await db.execute(select(func.count(SalesCampaignLead.id)).where(
            SalesCampaignLead.campaign_id == c.id, SalesCampaignLead.last_attempt_at >= day_start))).scalar_one()
        left = min(global_left, max(0, c.daily_send_cap - c_today), limit)
        due = (await db.execute(select(SalesCampaignLead).where(
            SalesCampaignLead.campaign_id == c.id, SalesCampaignLead.status == "QUEUED",
            (SalesCampaignLead.next_send_at.is_(None)) | (SalesCampaignLead.next_send_at <= now))
            .order_by(SalesCampaignLead.added_at).limit(max(left, 0)).with_for_update(skip_locked=True))).scalars().all()
        for cl in due:
            lead = await db.get(SalesLead, cl.lead_id)
            el = await compliance.email_eligibility(db, lead, now=now, settings=st, campaign=c, mode=c.mode,
                                                    live_enabled=live_enabled(settings))
            cl.last_eligibility_codes = el.codes
            if not el.eligible:
                if any(x in PERMANENT for x in el.codes):
                    cl.status, cl.suspended_reason = "SKIPPED_INELIGIBLE", ",".join(el.codes)[:120]
                    out["skipped"] += 1
                else:
                    out["deferred"] += 1
                continue
            await _queue_one(db, settings, c, cl, lead, now, out)
            global_left -= 1
        if not (await db.execute(select(SalesCampaignLead.id).where(SalesCampaignLead.campaign_id == c.id,
                                                                    SalesCampaignLead.status == "QUEUED").limit(1))).scalar_one_or_none():
            if (await db.execute(select(func.count(SalesCampaignLead.id)).where(SalesCampaignLead.campaign_id == c.id))).scalar_one():
                c.status = "COMPLETED"
                audit(db, None, "campaign.completed", "sales_campaign", c.id, {})
        if global_left <= 0:
            out["reason"] = "daily e-mail cap reached"
            break
    return out


async def _queue_one(db: AsyncSession, settings, c: SalesCampaign, cl: SalesCampaignLead, lead: SalesLead, now: datetime, out: dict) -> None:
    from admin_api.app.sales.mail import engine
    to = identity.dec(lead.email_enc)
    subject, body, flags = compose(c, lead, stage=cl.stage)
    thread = await db.get(MiaEmailThread, cl.thread_id) if cl.thread_id else None
    prev = None
    if thread is None:
        thread = MiaEmailThread(id=uuid.uuid4(), subject_enc=identity.enc(subject), counterpart_email_enc=identity.enc(to),
                                counterpart_email_hash=engine._hash(to) or "", lead_id=lead.id, category="SALES_ENQUIRY",
                                status="WAITING_CUSTOMER", last_message_at=now)
        db.add(thread)
        await db.flush()
        cl.thread_id = thread.id
    else:
        prev = (await db.execute(select(MiaEmailOutbox).where(MiaEmailOutbox.thread_id == thread.id, MiaEmailOutbox.kind == "CAMPAIGN")
                                 .order_by(MiaEmailOutbox.created_at.desc()).limit(1))).scalar_one_or_none()
    row = engine.queue(db, settings, kind="CAMPAIGN", to=to, subject=subject, body=body, thread=thread,
                       in_reply_to=prev.message_id if prev else None,
                       references=[prev.message_id] if prev else None,
                       requires_approval=bool(flags), due=now, simulated=(c.mode == "SIMULATION"),
                       product_key=portfolio.OFFERINGS[c.sector].kb_product)
    if row.requires_approval:
        out["held_for_review"] += 1
    else:
        out["queued"] += 1
    cl.stage += 1
    cl.attempts += 1
    cl.last_attempt_at = now
    if cl.stage > c.max_follow_ups:
        cl.status, cl.next_send_at = "DONE", None
    else:
        cl.next_send_at = _next_business_day(now, c.follow_up_days)
    await db.flush()


async def on_thread_event(db: AsyncSession, thread_id: uuid.UUID, event: str, now: datetime) -> int:
    """A reply / unsubscribe / bounce on a campaign thread ends that lead's sequence at once."""
    values = {"status": event, "next_send_at": None, "suspended_reason": event.lower()}
    if event == "REPLIED":
        values["replied_at"] = now
    res = await db.execute(update(SalesCampaignLead).where(
        SalesCampaignLead.thread_id == thread_id, SalesCampaignLead.status.in_(("QUEUED", "DONE"))).values(**values))
    if res.rowcount:
        audit(db, None, f"campaign.lead_{event.lower()}", "mia_email_thread", thread_id, {})
    return res.rowcount or 0


async def report(db: AsyncSession, c: SalesCampaign) -> dict:
    by = dict((await db.execute(select(SalesCampaignLead.status, func.count()).where(SalesCampaignLead.campaign_id == c.id)
                                .group_by(SalesCampaignLead.status))).all())
    threads = select(SalesCampaignLead.thread_id).where(SalesCampaignLead.campaign_id == c.id, SalesCampaignLead.thread_id.is_not(None))
    ob = dict((await db.execute(select(MiaEmailOutbox.status, func.count()).where(
        MiaEmailOutbox.kind == "CAMPAIGN", MiaEmailOutbox.thread_id.in_(threads)).group_by(MiaEmailOutbox.status))).all())
    sent = ob.get("SENT", 0) + ob.get("BOUNCED", 0)
    reached = sum(by.get(s, 0) for s in ("DONE", "REPLIED", "UNSUBSCRIBED", "BOUNCED")) + by.get("QUEUED", 0)
    return {"leads": by, "emails": ob, "sent": sent, "replies": by.get("REPLIED", 0), "unsubscribes": by.get("UNSUBSCRIBED", 0),
            "bounces": by.get("BOUNCED", 0), "reply_rate": round(by.get("REPLIED", 0) / reached, 3) if reached else 0.0,
            "simulated": c.mode == "SIMULATION"}


# ── live mode: authorisation and the final pre-send check ───────────────────

async def authorise_live(db: AsyncSession, settings, c: SalesCampaign, actor: uuid.UUID, now: datetime) -> SalesCampaign:
    if not live_enabled(settings):
        raise CampaignError("LIVE_NOT_ENABLED", "Live campaigns are switched off for this deployment (MIA_CAMPAIGNS_LIVE)", 409)
    if c.channel != "EMAIL":
        raise CampaignError("NOT_EMAIL_CAMPAIGN", "Only e-mail campaigns can go live")
    if c.status not in ("DRAFT", "PAUSED"):
        raise CampaignError("CAMPAIGN_NOT_EDITABLE", "Pause the campaign before authorising it", 409)
    if not portfolio.OFFERINGS[c.sector].campaign_ready:
        raise CampaignError("SECTOR_NOT_CAMPAIGN_READY", portfolio.OFFERINGS[c.sector].hold_reason or c.sector, 409)
    lead = SalesLead(business_name="Example Business (Pty) Ltd", business_name_key="example", city="Durban")
    for stage in range(0, 1 + c.max_follow_ups):
        _, _, flags = compose(c, lead, stage=stage)
        if flags:
            raise CampaignError("COPY_NOT_APPROVED", f"E-mail {stage + 1} needs changing: " + ", ".join(flags))
    c.mode, c.live_authorised_by_admin_user_id, c.live_authorised_at = "LIVE", actor, now
    c.live_copy_sha256 = copy_fingerprint(c)
    c.audience = {**(c.audience or {}), "synthetic_only": False}
    audit(db, actor, "campaign.live_authorised", "sales_campaign", c.id, {"copy_sha256": c.live_copy_sha256})
    return c


async def revoke_live(db: AsyncSession, c: SalesCampaign, actor: uuid.UUID, now: datetime) -> SalesCampaign:
    """Back to SIMULATION. Real leads already added are then skipped (REAL_LEAD_IN_SIMULATION); queued live e-mails
    are cancelled at their final check."""
    c.mode, c.live_authorised_by_admin_user_id, c.live_authorised_at, c.live_copy_sha256 = "SIMULATION", None, None, None
    # Cancel unsent live e-mails now, so a later re-authorisation can never release mail queued under this one.
    threads = select(SalesCampaignLead.thread_id).where(SalesCampaignLead.campaign_id == c.id, SalesCampaignLead.thread_id.is_not(None))
    res = await db.execute(update(MiaEmailOutbox).where(
        MiaEmailOutbox.kind == "CAMPAIGN", MiaEmailOutbox.simulated.is_(False), MiaEmailOutbox.status.in_(("DRAFT", "APPROVED")),
        MiaEmailOutbox.thread_id.in_(threads)).values(status="CANCELLED", last_error="live authorisation revoked")
        .execution_options(synchronize_session=False))
    audit(db, actor, "campaign.live_revoked", "sales_campaign", c.id, {"cancelled": res.rowcount})
    return c


async def final_check(db: AsyncSession, settings, row: MiaEmailOutbox, now: datetime) -> tuple[str, str] | None:
    """Immediately before a LIVE campaign e-mail is handed to the mail server. None = send. Otherwise (action, reason):
    action 'cancel' (will not clear by waiting) or 'hold' (try again later)."""
    if not live_enabled(settings):
        return "cancel", "live campaigns are switched off"
    # Serialise live campaign sends: the frequency and daily-cap counts below stay true until this e-mail is marked SENT
    # (send_due does not commit between this check and the send). Released at that commit.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('mia-campaign-send'))"))
    if row.guard_flags:
        return "cancel", "live campaign e-mail carries safety flags; only the authorised copy is sent"
    cl = (await db.execute(select(SalesCampaignLead).where(SalesCampaignLead.thread_id == row.thread_id))).scalar_one_or_none() \
        if row.thread_id else None
    # FOR SHARE: a revoke cannot commit between this check and the send.
    c = (await db.execute(select(SalesCampaign).where(SalesCampaign.id == cl.campaign_id).with_for_update(read=True)
                          .execution_options(populate_existing=True))).scalar_one_or_none() if cl else None
    if c is None or cl is None:
        return "cancel", "campaign e-mail without its campaign"
    if c.mode != "LIVE" or not c.live_authorised_at:
        return "cancel", "campaign is not authorised for live sending"
    if c.status == "CANCELLED":
        return "cancel", "campaign was cancelled"
    if c.status not in ("ACTIVE", "COMPLETED"):      # COMPLETED = nothing left to queue; what is queued still goes
        return "hold", f"campaign is {c.status.lower()}"
    if c.live_copy_sha256 != copy_fingerprint(c):
        return "cancel", "campaign copy changed after it was authorised"
    if cl.status in ("REPLIED", "UNSUBSCRIBED", "BOUNCED", "SUSPENDED", "SKIPPED_INELIGIBLE"):
        return "cancel", f"lead is {cl.status.lower()}"
    lead = await db.get(SalesLead, cl.lead_id)
    st = await compliance.get_settings_row(db)
    el = await compliance.email_eligibility(db, lead, now=now, settings=st, campaign=c, mode=c.mode, live_enabled=True)
    if not el.eligible:
        return ("cancel" if any(x in PERMANENT for x in el.codes) or "NO_LAWFUL_BASIS" in el.codes else "hold",
                "not eligible: " + ",".join(el.codes))
    recent = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(
        MiaEmailOutbox.kind == "CAMPAIGN", MiaEmailOutbox.status == "SENT", MiaEmailOutbox.to_hash == row.to_hash,
        MiaEmailOutbox.sent_at >= now - timedelta(days=FREQUENCY_DAYS)))).scalar_one()
    if recent:
        return "hold", f"frequency limit: a campaign e-mail reached this address in the last {FREQUENCY_DAYS} days"
    day_start = now.astimezone(SAST).replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(
        MiaEmailOutbox.kind == "CAMPAIGN", MiaEmailOutbox.status == "SENT", MiaEmailOutbox.simulated.is_(False),
        MiaEmailOutbox.sent_at >= day_start))).scalar_one()
    if sent_today >= (await controls.get(db)).campaign_daily_email_cap:
        return "hold", "daily campaign e-mail budget reached"
    if not _sendable_now(now):
        return "hold", "outside business hours"
    return None
