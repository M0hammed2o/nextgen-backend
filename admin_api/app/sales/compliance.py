"""
Lawful-contact eligibility for outbound sales calls. Fail-closed: a lead is
callable only when EVERY check passes; anything unknown blocks.

Legal basis (summarised; sources and confidence in
docs/SALES_ASSISTANT_COMPLIANCE.md - not legal advice, counsel review is a
pilot prerequisite):
- POPIA s69: direct marketing by electronic communication (which the
  Information Regulator treats as including telephone calls) needs the data
  subject's consent, or the existing-customer exception of s69(3). POPIA also
  protects juristic persons, so a business's listed number is NOT consent.
  -> a GRANTED, admin-VERIFIED, unexpired VOICE_CALL consent record is required.
- CPA s11 + Regulation 4: honour opt-outs; no direct-marketing calls on
  Sundays or public holidays, Saturdays only 09:00-13:00, weekdays only
  08:00-20:00. LEGAL_WINDOW below; settings may only narrow it.
- Opt-outs are permanent (sales_suppressions, keyed hash) and are also
  honoured from the separate AI Email Outreach list for the same number.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import identity
from shared.models.ai_emails import AiEmailLead
from shared.models.sales_assistant import (
    SalesCall,
    SalesCampaign,
    SalesCampaignLead,
    SalesConsentRecord,
    SalesLead,
    SalesSettings,
    SalesSuppression,
)

SAST = ZoneInfo("Africa/Johannesburg")

# CPA Regulation 4 (direct marketing): (start, end) local time; None = not allowed.
LEGAL_WINDOW: dict[str, tuple[str, str] | None] = {
    "weekday": ("08:00", "20:00"),
    "saturday": ("09:00", "13:00"),
    "sunday": None,
}
# Conservative B2B default: office hours on weekdays, no weekends.
DEFAULT_WINDOW: dict[str, list[str] | None] = {
    "weekday": ["09:00", "17:00"],
    "saturday": None,
    "sunday": None,
}
DEFAULT_FOLLOW_UP_RULES = {
    "max_attempts_total": 3,          # per lead, across all campaigns, for no-answer / voicemail / busy
    "min_hours_between_attempts": 72,
    "retry_no_answer": True,
    "retry_voicemail": True,
    "callback_grace_minutes": 30,     # a requested callback may be made up to this early
}
BLOCKING_STATUSES = {
    "NOT_INTERESTED": "LEAD_NOT_INTERESTED",
    "DO_NOT_CONTACT": "DO_NOT_CONTACT",
    "CONTACT_NOT_PERMITTED": "CONTACT_NOT_PERMITTED",
    "CUSTOMER": "ALREADY_CUSTOMER",
    "DEMO_CONFIRMED": "DEMO_ALREADY_CONFIRMED",
}
ACTIVE_CALL_STATUSES = ("DIALING", "IN_PROGRESS")
# Longest a marketing consent may last, counted from the day it was obtained. ASSUMPTION (counsel to confirm):
# POPIA sets no fixed period; a year is a conservative refresh interval for B2B marketing consent.
MAX_CONSENT_DAYS = 365


class WindowValidationError(ValueError):
    pass


# ── Calendar helpers ─────────────────────────────────────────────────────────

def _easter(year: int) -> date:
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def sa_public_holidays(year: int) -> set[date]:
    """Public Holidays Act 36 of 1994, incl. the Sunday -> Monday rule.
    Ad-hoc proclaimed days (e.g. election days) go in settings.public_holidays."""
    fixed = [(1, 1), (3, 21), (4, 27), (5, 1), (6, 16), (8, 9), (9, 24), (12, 16), (12, 25), (12, 26)]
    days = {date(year, m, d) for m, d in fixed}
    observed = set()
    for d in sorted(days):
        if d.weekday() == 6:          # Sunday -> next day that is not already a holiday (25 Dec on Sunday -> 27 Dec)
            nxt = d + timedelta(days=1)
            while nxt in days or nxt in observed:
                nxt += timedelta(days=1)
            observed.add(nxt)
    e = _easter(year)
    return days | observed | {e - timedelta(days=2), e + timedelta(days=1)}


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def validate_window(window: dict) -> dict:
    """A configured window may only be inside the statutory one."""
    out: dict = {}
    for day in ("weekday", "saturday", "sunday"):
        span = window.get(day)
        legal = LEGAL_WINDOW[day]
        if span in (None, [], ()):
            out[day] = None
            continue
        if legal is None:
            raise WindowValidationError(f"Direct-marketing calls are not permitted on {day}s")
        try:
            start, end = _hm(span[0]), _hm(span[1])
        except (ValueError, IndexError, TypeError):
            raise WindowValidationError(f"{day}: use [\"HH:MM\", \"HH:MM\"]") from None
        if start >= end:
            raise WindowValidationError(f"{day}: start must be before end")
        if start < _hm(legal[0]) or end > _hm(legal[1]):
            raise WindowValidationError(f"{day}: must stay within {legal[0]}-{legal[1]}")
        out[day] = [span[0], span[1]]
    return out


def effective_window(settings: SalesSettings) -> dict:
    w = settings.calling_window or {}
    return validate_window(w) if w else dict(DEFAULT_WINDOW)


def extra_holidays(settings: SalesSettings) -> set[date]:
    """Ad hoc proclaimed days (settings.public_holidays). They block calls AND demo slots."""
    extra: set[date] = set()
    for raw in settings.public_holidays or []:
        try:
            extra.add(date.fromisoformat(raw))
        except (TypeError, ValueError):
            continue
    return extra


def window_status(now: datetime, settings: SalesSettings, duration_seconds: int = 0) -> str:
    """OK | OUTSIDE (the call would start outside the window) | OVERRUN (it starts inside but its expected end,
    start + duration_seconds, is past the closing time or on another day)."""
    local = now.astimezone(SAST)
    if local.date() in sa_public_holidays(local.year) | extra_holidays(settings):
        return "OUTSIDE"
    day = "sunday" if local.weekday() == 6 else "saturday" if local.weekday() == 5 else "weekday"
    span = effective_window(settings).get(day)
    if not span:
        return "OUTSIDE"
    open_at, close_at = _hm(span[0]), _hm(span[1])
    if not (open_at <= local.time() < close_at):
        return "OUTSIDE"
    end = local + timedelta(seconds=max(0, int(duration_seconds)))
    if end.date() != local.date() or end.time() > close_at:
        return "OVERRUN"
    return "OK"


def within_calling_window(now: datetime, settings: SalesSettings, duration_seconds: int = 0) -> bool:
    return window_status(now, settings, duration_seconds) == "OK"


def next_window_open(now: datetime, settings: SalesSettings, duration_seconds: int = 0) -> datetime | None:
    """First permitted minute at or after `now` where a call of `duration_seconds` also ends inside the window
    (searches 14 days), for the UI."""
    local = now.astimezone(SAST).replace(second=0, microsecond=0)
    for i in range(14 * 24 * 4):
        cand = local + timedelta(minutes=15 * i)
        if within_calling_window(cand, settings, duration_seconds):
            return cand
    return None


def follow_up_rules(settings: SalesSettings) -> dict:
    rules = dict(DEFAULT_FOLLOW_UP_RULES)
    rules.update({k: v for k, v in (settings.follow_up_rules or {}).items() if k in rules})
    # Conservative clamps: settings may tighten, never loosen past these.
    rules["max_attempts_total"] = max(1, min(int(rules["max_attempts_total"]), 3))
    rules["min_hours_between_attempts"] = max(24, int(rules["min_hours_between_attempts"]))
    return rules


# ── Eligibility ──────────────────────────────────────────────────────────────

@dataclass
class Eligibility:
    eligible: bool
    codes: list[str] = field(default_factory=list)
    consent_id: uuid.UUID | None = None
    next_window: datetime | None = None

    def as_dict(self) -> dict:
        return {
            "eligible": self.eligible,
            "codes": self.codes,
            "consent_id": str(self.consent_id) if self.consent_id else None,
            "next_window": self.next_window.isoformat() if self.next_window else None,
        }


def default_settings() -> SalesSettings:
    """The factory defaults as a TRANSIENT object: never added to a session, so reading
    the settings can never write a row (BUG-0252: GET /settings used to insert it)."""
    return SalesSettings(
        id=1, emergency_stop=False, calling_window={}, public_holidays=[], daily_call_cap=100,
        monthly_budget_cap_cents=100000, max_call_seconds=480, transcript_retention_days=90,
        unconsented_lead_retention_days=365, recording_enabled=False, leave_voicemail=False, follow_up_rules={},
        cost_profile="twilio_deepgram_azure_mini",
    )


async def init_settings(db: AsyncSession) -> None:
    """Explicit, idempotent creation of the singleton (migrations 0087/0088 seed it too).
    Only write paths call this."""
    d = default_settings()
    now = datetime.now(SAST)
    await db.execute(pg_insert(SalesSettings).values(
        id=1, emergency_stop=False, calling_window={}, public_holidays=[], daily_call_cap=d.daily_call_cap,
        monthly_budget_cap_cents=d.monthly_budget_cap_cents, max_call_seconds=d.max_call_seconds,
        transcript_retention_days=d.transcript_retention_days,
        unconsented_lead_retention_days=d.unconsented_lead_retention_days, recording_enabled=False, leave_voicemail=False,
        follow_up_rules={}, cost_profile=d.cost_profile, created_at=now, updated_at=now,
    ).on_conflict_do_nothing(index_elements=["id"]))


async def get_settings_row(db: AsyncSession, *, for_update: bool = False) -> SalesSettings:
    """The settings singleton. A read (for_update=False) never writes: if the row is
    missing it returns the defaults as a transient object. Write paths pass
    for_update=True, which creates the row explicitly first."""
    stmt = select(SalesSettings).where(SalesSettings.id == 1)
    if for_update:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        if not for_update:
            return default_settings()
        await init_settings(db)
        row = (await db.execute(stmt)).scalar_one()
    return row


async def valid_voice_consent(db: AsyncSession, lead_id: uuid.UUID, now: datetime) -> tuple[SalesConsentRecord | None, bool]:
    """(usable consent, any_unverified_grant)."""
    return await valid_consent(db, lead_id, now, channel="VOICE_CALL")


async def valid_consent(db: AsyncSession, lead_id: uuid.UUID, now: datetime, *, channel: str) -> tuple[SalesConsentRecord | None, bool]:
    """(usable consent for this channel, any_unverified_grant). Same four-eyes and expiry rules for every channel."""
    rows = (await db.execute(
        select(SalesConsentRecord).where(
            SalesConsentRecord.lead_id == lead_id,
            SalesConsentRecord.channel == channel,
            SalesConsentRecord.status == "GRANTED",
        )
    )).scalars().all()
    synthetic = bool((await db.execute(select(SalesLead.is_synthetic).where(SalesLead.id == lead_id))).scalar_one_or_none())
    unverified = False
    for r in rows:
        # Re-check in Python too: an in-session withdrawal may not be flushed yet.
        if r.status != "GRANTED" or r.withdrawn_at is not None:
            continue
        if r.expires_at is not None and r.expires_at <= now:
            continue
        # Defence in depth for four-eyes (the service and a CHECK enforce it too): a verification only counts when it was made
        # by a named admin who is not the recorder. Only a system-recorded SYNTHETIC consent (seeding path) has no verifier.
        self_verified = r.verified_by_admin_user_id is not None and r.verified_by_admin_user_id == r.recorded_by_admin_user_id
        no_verifier = r.verified_by_admin_user_id is None and not (synthetic and r.recorded_by_admin_user_id is None)
        if r.verified_at is None or self_verified or no_verifier:
            unverified = True
            continue
        return r, unverified
    return None, unverified


async def suppression_codes(db: AsyncSession, *, phone_hashes: list[str], email_hashes: list[str],
                            phone: str | None, email: str | None) -> list[str]:
    """Why a number / e-mail address must not be contacted: the do-not-contact list (keyed hashes) and the
    opt-outs recorded in AI Email Outreach (matched on the normalised number and the e-mail address)."""
    codes: list[str] = []
    keys = []
    if phone_hashes:
        keys.append(SalesSuppression.phone_hash.in_(phone_hashes))
    if email_hashes:
        keys.append(SalesSuppression.email_hash.in_(email_hashes))
    if keys:
        hit = (await db.execute(select(SalesSuppression.id).where(or_(*keys)).limit(1))).scalar_one_or_none()
        if hit:
            codes.append("SUPPRESSED")
    other = False
    if phone:
        # Normalise both sides: the outreach tool stores numbers as typed ("082 555 0101").
        opted = (await db.execute(
            select(AiEmailLead.phone).where(
                AiEmailLead.phone.is_not(None),
                func.right(func.regexp_replace(AiEmailLead.phone, r"\D", "", "g"), 9) == phone[-9:],
                or_(AiEmailLead.do_not_contact.is_(True), AiEmailLead.unsubscribed_at.is_not(None)),
            ).limit(5)
        )).scalars().all()
        other = any(identity.normalize_phone(p) == phone for p in opted)
    if email and not other:
        other = (await db.execute(
            select(AiEmailLead.id).where(
                func.lower(func.trim(AiEmailLead.email)) == email,
                or_(AiEmailLead.do_not_contact.is_(True), AiEmailLead.unsubscribed_at.is_not(None)),
            ).limit(1)
        )).scalar_one_or_none() is not None
    if other:
        codes.append("SUPPRESSED_OTHER_CHANNEL")
    return codes


async def is_suppressed(db: AsyncSession, lead: SalesLead) -> list[str]:
    # Built from the DECRYPTED number / address under EVERY key in rotation (current + previous), plus the stored hash:
    # after a key rotation the stored hash may be under a different key than the suppression entry (review M1).
    phone = identity.dec(lead.phone_enc) if lead.phone_enc else None
    email = identity.dec(lead.email_enc) if lead.email_enc else None
    phone_hashes = list(dict.fromkeys(([lead.phone_hash] if lead.phone_hash else []) + (identity.phone_hashes(phone) if phone else [])))
    email_hashes = list(dict.fromkeys(([lead.email_hash] if lead.email_hash else []) + (identity.email_hashes(email) if email else [])))
    return await suppression_codes(db, phone_hashes=phone_hashes, email_hashes=email_hashes, phone=phone, email=email)


async def email_eligibility(db: AsyncSession, lead: SalesLead, *, now: datetime, settings: SalesSettings,
                            campaign: SalesCampaign | None = None, mode: str = "SIMULATION",
                            live_enabled: bool = False) -> Eligibility:
    """May Mia send this lead a marketing e-mail? POPIA s69: only with verified EMAIL consent (or an existing-customer
    basis recorded as consent). A published address is never consent. SIMULATION may only reach synthetic leads.
    LIVE (0058h) additionally needs the deployment switch (live_enabled = MIA_CAMPAIGNS_LIVE and MIA_EMAIL_LIVE) and a
    recorded authorisation on the campaign, and never reaches a synthetic lead."""
    codes: list[str] = []
    if settings.emergency_stop:
        codes.append("EMERGENCY_STOP")
    if campaign is not None and campaign.status != "ACTIVE":
        codes.append("CAMPAIGN_NOT_ACTIVE")
    if mode not in ("SIMULATION", "LIVE"):
        codes.append("LIVE_MODE_NOT_AVAILABLE")
    if mode == "LIVE":
        if not live_enabled:
            codes.append("LIVE_NOT_ENABLED")
        if campaign is not None and not (campaign.live_authorised_at and campaign.live_copy_sha256):
            codes.append("LIVE_NOT_AUTHORISED")
        if lead.is_synthetic:
            codes.append("SYNTHETIC_IN_LIVE")
    if mode == "SIMULATION" and not lead.is_synthetic:
        codes.append("REAL_LEAD_IN_SIMULATION")
    if not lead.email_hash:
        codes.append("NO_EMAIL")
    if lead.do_not_contact:
        codes.append("DO_NOT_CONTACT")
    if lead.status in BLOCKING_STATUSES and BLOCKING_STATUSES[lead.status] not in codes:
        codes.append(BLOCKING_STATUSES[lead.status])
    codes += [c for c in await is_suppressed(db, lead) if c not in codes]
    consent, unverified = await valid_consent(db, lead.id, now, channel="EMAIL")
    if consent is None:
        codes.append("CONSENT_UNVERIFIED" if unverified else "NO_LAWFUL_BASIS")
    return Eligibility(eligible=not codes, codes=codes, consent_id=consent.id if consent else None)


def _month_start(now: datetime) -> datetime:
    local = now.astimezone(SAST)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _day_start(now: datetime) -> datetime:
    return now.astimezone(SAST).replace(hour=0, minute=0, second=0, microsecond=0)


async def usage_today_and_month(db: AsyncSession, now: datetime) -> tuple[int, int]:
    """(calls dialled today SAST, cost cents this SAST month). Blocked attempts don't count."""
    calls_today = (await db.execute(
        select(func.count(SalesCall.id)).where(
            SalesCall.started_at >= _day_start(now), SalesCall.status != "BLOCKED"
        )
    )).scalar_one()
    month_cost = (await db.execute(
        select(func.coalesce(func.sum(SalesCall.cost_total_cents), 0)).where(
            SalesCall.started_at >= _month_start(now)
        )
    )).scalar_one()
    return int(calls_today), int(month_cost)


async def check_eligibility(
    db: AsyncSession,
    lead: SalesLead,
    *,
    now: datetime,
    settings: SalesSettings,
    campaign: SalesCampaign | None = None,
    mode: str = "SIMULATION",
) -> Eligibility:
    codes: list[str] = []

    if settings.emergency_stop:
        codes.append("EMERGENCY_STOP")
    if campaign is not None and campaign.status != "ACTIVE":
        codes.append("CAMPAIGN_NOT_ACTIVE")
    if mode != "SIMULATION":
        codes.append("LIVE_MODE_NOT_AVAILABLE")
    if mode == "SIMULATION" and not lead.is_synthetic:
        codes.append("REAL_LEAD_IN_SIMULATION")
    if not lead.phone_hash:
        codes.append("NO_PHONE")
    if lead.do_not_contact:
        codes.append("DO_NOT_CONTACT")
    if lead.status in BLOCKING_STATUSES and BLOCKING_STATUSES[lead.status] not in codes:
        codes.append(BLOCKING_STATUSES[lead.status])
    codes += [c for c in await is_suppressed(db, lead) if c not in codes]

    consent, unverified = await valid_voice_consent(db, lead.id, now)
    if consent is None:
        codes.append("CONSENT_UNVERIFIED" if unverified else "NO_LAWFUL_BASIS")

    # The window must hold the WHOLE call: its expected end (start + max_call_seconds) counts, not just its start.
    ws = window_status(now, settings, settings.max_call_seconds)
    in_window = ws == "OK"
    if ws == "OUTSIDE":
        codes.append("OUTSIDE_CALLING_HOURS")
    elif ws == "OVERRUN":
        codes.append("CALL_WOULD_END_AFTER_WINDOW")

    rules = follow_up_rules(settings)
    is_callback = lead.status == "REQUESTED_CALLBACK" and lead.callback_at is not None
    if is_callback and now < lead.callback_at - timedelta(minutes=rules["callback_grace_minutes"]):
        codes.append("CALLBACK_NOT_DUE")
    # A requested callback is an attempt like any other: it counts toward the global cap and the minimum gap
    # (BUG-0252). It is only exempt from the "do not retry after no-answer / voicemail" policy below.
    if lead.call_attempts >= rules["max_attempts_total"]:
        codes.append("MAX_ATTEMPTS_REACHED")
    if lead.last_call_at and now - lead.last_call_at < timedelta(hours=rules["min_hours_between_attempts"]):
        codes.append("TOO_SOON_SINCE_LAST_ATTEMPT")
    if not is_callback:
        if lead.last_outcome == "NO_ANSWER" and not rules["retry_no_answer"]:
            codes.append("NO_RETRY_AFTER_NO_ANSWER")
        if lead.last_outcome == "VOICEMAIL" and not rules["retry_voicemail"]:
            codes.append("NO_RETRY_AFTER_VOICEMAIL")

    active = (await db.execute(
        select(SalesCall.id).where(SalesCall.lead_id == lead.id, SalesCall.status.in_(ACTIVE_CALL_STATUSES)).limit(1)
    )).scalar_one_or_none()
    if active:
        codes.append("CALL_IN_PROGRESS")

    calls_today, month_cost = await usage_today_and_month(db, now)
    if calls_today >= settings.daily_call_cap:
        codes.append("DAILY_CALL_CAP_REACHED")
    if month_cost >= settings.monthly_budget_cap_cents:
        codes.append("MONTHLY_BUDGET_REACHED")
    if campaign is not None:
        if campaign.spent_cents >= campaign.budget_cap_cents:
            codes.append("CAMPAIGN_BUDGET_REACHED")
        camp_today = (await db.execute(
            select(func.count(SalesCall.id)).where(
                SalesCall.campaign_id == campaign.id, SalesCall.started_at >= _day_start(now),
                SalesCall.status != "BLOCKED",
            )
        )).scalar_one()
        if camp_today >= campaign.daily_call_cap:
            codes.append("CAMPAIGN_DAILY_CAP_REACHED")
        cl = (await db.execute(
            select(SalesCampaignLead).where(
                SalesCampaignLead.campaign_id == campaign.id, SalesCampaignLead.lead_id == lead.id
            )
        )).scalar_one_or_none()
        if cl is not None:
            if cl.attempts >= campaign.max_attempts_per_lead:
                codes.append("CAMPAIGN_MAX_ATTEMPTS_REACHED")
            if cl.last_attempt_at and now - cl.last_attempt_at < timedelta(hours=campaign.min_hours_between_attempts):
                if "TOO_SOON_SINCE_LAST_ATTEMPT" not in codes:
                    codes.append("TOO_SOON_SINCE_LAST_ATTEMPT")

    return Eligibility(
        eligible=not codes,
        codes=codes,
        consent_id=consent.id if consent else None,
        next_window=None if in_window else next_window_open(now, settings, settings.max_call_seconds),
    )
