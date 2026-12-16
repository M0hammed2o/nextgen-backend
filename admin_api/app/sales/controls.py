"""
Mia's owner controls (mia_controls singleton): pause/resume, autonomy, research and AI budgets.

Autonomy - when may Mia send a customer e-mail without a person approving it? ALL of these, every time:
  1. not paused, and the sales emergency stop is off;
  2. the deploy-level ceiling allows the category (env MIA_AUTO_SEND_CATEGORIES - empty by default, so nothing is
     ever automatic until the owner sets it in Render for the approved pilot);
  3. the owner switched auto-send on in the dashboard AND ticked the category;
  4. the category is one Mia may ever handle alone (ROUTINE). Never: pricing/quotations, legal/contractual,
     complaints, support/technical, partnerships, reschedules, unclassified mail - those always escalate;
  5. the classification is confident enough (owner threshold), with no prompt-injection signal;
  6. the drafted reply passed the outbound guard (no price, no unverified capability claim, no link, AI disclosed);
  7. the sender is not on the do-not-contact list and today's automatic-send cap is not used up.
Anything else becomes a draft for a person. The answer and its reasons are returned so the dashboard can show why.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales.auditlog import audit
from shared.models.mia_email import MiaEmailOutbox
from shared.models.mia_growth import REGIONS, SECTORS, MiaControl
from shared.models.sales_assistant import SalesSettings

# The only categories that can ever be automatic. Everything in classify.ESCALATE, NO_REPLY and OTHER is excluded.
ROUTINE = ("SALES_ENQUIRY", "CONSULTATION_REQUEST")

EDITABLE = {
    "auto_send_enabled": bool, "auto_send_categories": list, "auto_send_daily_cap": int, "auto_send_min_confidence": int,
    "research_enabled": bool, "research_monthly_requests": int, "research_per_run": int, "research_sectors": list,
    "research_regions": list, "ai_monthly_budget_cents": int, "ai_calls_per_minute": int, "campaign_daily_email_cap": int,
}
RANGES = {"auto_send_daily_cap": (0, 200), "auto_send_min_confidence": (50, 100), "research_monthly_requests": (0, 100000),
          "research_per_run": (0, 500), "ai_monthly_budget_cents": (0, 10_000_000), "ai_calls_per_minute": (0, 600),
          "campaign_daily_email_cap": (0, 500)}


class ControlError(ValueError):
    pass


async def get(db: AsyncSession, *, for_update: bool = False) -> MiaControl:
    q = select(MiaControl).where(MiaControl.id == 1)
    if for_update:
        q = q.with_for_update()
    c = (await db.execute(q)).scalar_one_or_none()
    if c is None:          # migration seeds it; recreate defensively with the safe defaults
        c = MiaControl(id=1, paused=False, auto_send_enabled=False, auto_send_categories=[], auto_send_daily_cap=20,
                       auto_send_min_confidence=85, research_enabled=False, research_monthly_requests=500, research_per_run=25,
                       research_sectors=[], research_regions=["KZN"], ai_monthly_budget_cents=0, ai_calls_per_minute=20,
                       campaign_daily_email_cap=50)
        db.add(c)
        await db.flush()
    return c


def env_ceiling(settings) -> set[str]:
    return {c.strip().upper() for c in (getattr(settings, "MIA_AUTO_SEND_CATEGORIES", "") or "").split(",") if c.strip()}


def as_dict(c: MiaControl, settings) -> dict:
    return {
        "paused": c.paused, "paused_reason": c.paused_reason, "paused_at": c.paused_at.isoformat() if c.paused_at else None,
        **{k: getattr(c, k) for k in EDITABLE},
        "routine_categories": list(ROUTINE), "env_auto_send_ceiling": sorted(env_ceiling(settings)),
        "effective_auto_send_categories": sorted(effective_categories(c, settings)),
        "sectors": list(SECTORS), "regions": list(REGIONS),
    }


def effective_categories(c: MiaControl, settings) -> set[str]:
    if not c.auto_send_enabled or c.paused:
        return set()
    return set(c.auto_send_categories or []) & env_ceiling(settings) & set(ROUTINE)


async def update(db: AsyncSession, data: dict, actor: uuid.UUID | None) -> MiaControl:
    c = await get(db, for_update=True)
    changed = {}
    for k, v in data.items():
        if k not in EDITABLE:
            raise ControlError(f"{k} is not editable")
        t = EDITABLE[k]
        if t is int and (isinstance(v, bool) or not isinstance(v, int)):
            raise ControlError(f"{k} must be a whole number")
        if t is bool and not isinstance(v, bool):
            raise ControlError(f"{k} must be true or false")
        if t is list:
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ControlError(f"{k} must be a list of names")
            allowed = {"auto_send_categories": ROUTINE, "research_sectors": SECTORS, "research_regions": REGIONS}[k]
            bad = [x for x in v if x not in allowed]
            if bad:
                raise ControlError(f"{k}: not allowed: {', '.join(bad)}")
            v = sorted(set(v))
        if k in RANGES and not (RANGES[k][0] <= v <= RANGES[k][1]):
            raise ControlError(f"{k} must be between {RANGES[k][0]} and {RANGES[k][1]}")
        if getattr(c, k) != v:
            changed[k] = v
            setattr(c, k, v)
    if changed:
        audit(db, actor, "mia.controls_changed", "mia_controls", None, {"changed": sorted(changed)})
    return c


async def set_paused(db: AsyncSession, paused: bool, reason: str | None, actor: uuid.UUID | None, now: datetime) -> MiaControl:
    c = await get(db, for_update=True)
    c.paused = paused
    c.paused_reason = (reason or "").strip()[:300] or None if paused else None
    c.paused_at = now if paused else None
    c.paused_by = actor if paused else None
    audit(db, actor, "mia.paused" if paused else "mia.resumed", "mia_controls", None, {"reason": c.paused_reason})
    return c


async def halted(db: AsyncSession) -> str | None:
    """Why Mia must not send customer mail or run outreach right now (None = she may)."""
    c = await get(db)
    if c.paused:
        return "paused"
    st = (await db.execute(select(SalesSettings).where(SalesSettings.id == 1))).scalar_one_or_none()
    if st is not None and st.emergency_stop:
        return "emergency_stop"
    return None


@dataclass
class AutoDecision:
    auto: bool
    reasons: list[str] = field(default_factory=list)


async def auto_send_decision(db: AsyncSession, settings, *, category: str, confidence: float, injection_flags: list[str],
                             guard_flags: list[str], suppressed: bool, now: datetime) -> AutoDecision:
    c = await get(db)
    why: list[str] = []
    stop = await halted(db)
    if stop:
        why.append(stop)
    if category not in ROUTINE:
        why.append(f"{category} always needs a person")
    if category not in env_ceiling(settings):
        why.append("not allowed by the deployment ceiling (MIA_AUTO_SEND_CATEGORIES)")
    if not c.auto_send_enabled:
        why.append("automatic replies are switched off")
    elif category not in (c.auto_send_categories or []):
        why.append(f"{category} is not enabled for automatic replies")
    if confidence * 100 < c.auto_send_min_confidence:
        why.append(f"classification confidence {round(confidence * 100)} below {c.auto_send_min_confidence}")
    if injection_flags:
        why.append("possible prompt injection")
    if guard_flags:
        why.append("reply needs checking: " + ", ".join(guard_flags))
    if suppressed:
        why.append("on the do-not-contact list")
    if not why:
        from zoneinfo import ZoneInfo
        start = now.astimezone(ZoneInfo("Africa/Johannesburg")).replace(hour=0, minute=0, second=0, microsecond=0)   # SAST day
        used = (await db.execute(select(func.count(MiaEmailOutbox.id)).where(
            MiaEmailOutbox.kind == "REPLY", MiaEmailOutbox.requires_approval.is_(False), MiaEmailOutbox.created_at >= start))).scalar_one()
        if used >= c.auto_send_daily_cap:
            why.append(f"daily automatic-reply cap ({c.auto_send_daily_cap}) reached")
    return AutoDecision(auto=not why, reasons=why)
