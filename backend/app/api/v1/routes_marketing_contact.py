"""
POST /v1/marketing/contact — the website contact form.

The browser posts same-origin to https://nextgenintelligence.co.za/api/contact; the marketing
host router (backend/app/marketing_site.py) forwards exactly that path, and only that path, here.
No other API route is reachable through the marketing hostnames.

Public and unauthenticated, so: Origin allowlist, slowapi rate limit (fixed scope, per IP),
honeypot + minimum fill time, optional Turnstile, body size cap, duplicate suppression.
Responses mirror the website's expectations: {"ok": true} | {"ok": false, "error"| "fields"}.
Success is only returned after the enquiry is committed to the database.
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import get_settings
from backend.app.core.ratelimit import limiter
from backend.app.db.session import get_db
from backend.app.marketing.contact import ContactSubmission, hash_ip, is_spam, store_enquiry, verify_turnstile

router = APIRouter(tags=["marketing-contact"])
settings = get_settings()
logger = logging.getLogger("nextgen.marketing.contact")

MAX_BODY = 16 * 1024
_NO_STORE = {"Cache-Control": "no-store"}


def _err(status: int, error: str | None = None, fields: dict | None = None) -> JSONResponse:
    body: dict = {"ok": False}
    if error:
        body["error"] = error
    if fields:
        body["fields"] = fields
    return JSONResponse(body, status_code=status, headers=_NO_STORE)


@router.post("/marketing/contact")
@limiter.limit(settings.MARKETING_CONTACT_RATE_LIMIT)
async def submit_contact(request: Request, db: AsyncSession = Depends(get_db)):
    if not settings.MARKETING_CONTACT_ENABLED:
        return _err(503, "not_configured")

    allowed = {o.strip() for o in settings.MARKETING_CONTACT_ALLOWED_ORIGINS.split(",") if o.strip()}
    if request.headers.get("origin", "") not in allowed:
        return _err(403, "forbidden_origin")

    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _err(413, "too_large")
    try:
        sub = ContactSubmission.model_validate_json(raw)
    except ValidationError as exc:
        fields: dict[str, str] = {}
        for issue in exc.errors():
            key = str(issue["loc"][0]) if issue.get("loc") else "form"
            msg = str(issue.get("msg", "Invalid value")).removeprefix("Value error, ")
            fields.setdefault(key, msg)
        return _err(400, fields=fields or {"form": "Please check the form."})

    ip = request.client.host if request.client else ""
    if is_spam(sub, int(time.time() * 1000)):
        logger.info("contact: spam heuristics matched; nothing stored")
        return JSONResponse({"ok": True}, headers=_NO_STORE)

    if settings.TURNSTILE_SECRET_KEY and not await verify_turnstile(settings.TURNSTILE_SECRET_KEY, sub.turnstileToken, ip):
        return _err(400, "verification_failed")

    enquiry, created = await store_enquiry(
        db, sub, ip_hash=hash_ip(ip, settings.JWT_SECRET_KEY), user_agent=request.headers.get("user-agent", "")
    )
    logger.info("contact: enquiry %s %s", enquiry.id, "stored" if created else "duplicate")
    return JSONResponse({"ok": True}, headers=_NO_STORE)
