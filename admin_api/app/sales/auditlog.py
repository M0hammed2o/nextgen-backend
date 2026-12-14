"""Audit helper shared by service.py and crm.py (kept separate to avoid an import cycle).

Every sales state change writes an audit_events row (scope PLATFORM, action "sales.*") holding
ids and codes only - never a phone number, e-mail, name, note or transcript - so the trail
survives a lead's erasure without keeping their personal data."""
from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.audit import AuditEvent
from shared.models.sales_assistant import SalesLeadNote
from shared.utils.time import utc_now


def audit(db: AsyncSession, actor: uuid.UUID | None, action: str, target_type: str, target_id: uuid.UUID | None,
          detail: dict | None = None) -> None:
    db.add(AuditEvent(scope="PLATFORM", actor_user_id=actor, action=f"sales.{action}", target_type=target_type,
                      target_id=target_id, diff_json=detail or None))


def audit_read(db: AsyncSession, actor: uuid.UUID | None, what: str, target_type: str, target_id: uuid.UUID | None,
               detail: dict | None = None) -> None:
    """Record that an admin read DECRYPTED personal data (lead details, a transcript, notes, a hand-off
    packet). Ids and counts only: never the data that was read."""
    audit(db, actor, f"read.{what}", target_type, target_id, detail)


def timeline(db: AsyncSession, lead_id: uuid.UUID, event_type: str, *, actor: uuid.UUID | None = None,
             meta: dict | None = None, body_enc: str | None = None, kind: str = "ACTIVITY") -> None:
    """Append an entry to a lead's timeline (SalesLeadNote). ACTIVITY rows carry ids and codes in `meta`
    only; a NOTE carries encrypted free text in `body_enc`. Written with an explicit timestamp so entries
    of one transaction keep their order."""
    db.add(SalesLeadNote(lead_id=lead_id, kind=kind, event_type=event_type, body_enc=body_enc, meta=meta or {},
                         author_admin_user_id=actor, created_at=utc_now()))
