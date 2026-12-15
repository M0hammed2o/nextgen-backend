"""Website contact form — unit level (no DB).

Requirements: only POST /api/contact on the apex reaches the API from the marketing hosts;
validation mirrors the website; spam answers ok without storing; header injection is impossible;
emails identify Mia as an AI assistant and promise nothing; SMTP failures retry, then fail visibly.
"""

import json
import time
import types
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.app.marketing import mailer
from backend.app.marketing.contact import ContactSubmission, dedupe_hash, is_spam
from backend.app.marketing_site import MarketingSiteMiddleware
from tests.test_marketing_site import HOSTS, make_dist

GOOD = {
    "name": "Thandi Nkosi",
    "email": "thandi@example.co.za",
    "phone": "+27 82 000 0000",
    "company": "Example Builders",
    "topic": "construction",
    "industry": "Construction",
    "preferredContact": "email",
    "message": "We need help with procurement approvals across three sites.",
    "consultation": True,
    "marketingConsent": False,
    "idempotencyKey": str(uuid.uuid4()),
}


# ── validation ────────────────────────────────────────────────────────────

def test_valid_submission_parses():
    s = ContactSubmission.model_validate(GOOD)
    assert s.topic == "construction" and s.consultation and not s.marketingConsent


@pytest.mark.parametrize(
    "field,value",
    [("email", "not-an-email"), ("email", "a@b.co\r\nBcc: x@y.z"), ("topic", "free-money"), ("message", "short"),
     ("phone", "call me maybe"), ("name", "A"), ("industry", "Casinos"), ("preferredContact", "fax")],
)
def test_invalid_fields_rejected(field, value):
    with pytest.raises(ValidationError):
        ContactSubmission.model_validate({**GOOD, field: value})


def test_single_line_fields_cannot_carry_newlines():
    s = ContactSubmission.model_validate({**GOOD, "name": "Eve\r\nBcc: victim@x.com", "company": "Co\nX"})
    assert "\n" not in s.name and "\r" not in s.name and "\n" not in s.company


def test_bad_idempotency_key_is_dropped_not_trusted():
    assert ContactSubmission.model_validate({**GOOD, "idempotencyKey": "../../x"}).idempotencyKey == ""


def test_spam_heuristics():
    now = int(time.time() * 1000)
    assert is_spam(ContactSubmission.model_validate({**GOOD, "website": "http://spam"}), now)
    assert is_spam(ContactSubmission.model_validate({**GOOD, "startedAt": now - 500}), now)
    assert not is_spam(ContactSubmission.model_validate({**GOOD, "startedAt": now - 20000}), now)


def test_dedupe_hash_ignores_case_and_spacing():
    a = ContactSubmission.model_validate(GOOD)
    b = ContactSubmission.model_validate({**GOOD, "email": GOOD["email"].upper(), "message": "  " + GOOD["message"].upper().replace(" ", "   ")})
    assert dedupe_hash(a) == dedupe_hash(b)


def test_topics_match_the_website_options():
    from pathlib import Path
    site = Path(__file__).resolve().parents[3] / "nextgen-site-v2" / "nextgen-intelligence-site-main" / "src" / "lib" / "contact-options.ts"
    if not site.is_file():
        pytest.skip("website repo not checked out alongside")
    import re
    from backend.app.marketing.contact import INDUSTRIES, TOPICS
    text = site.read_text(encoding="utf-8")
    assert set(re.findall(r'value: "([a-z-]+)"', text)) == TOPICS
    block = text.split("contactIndustries = [")[1].split("]")[0]
    assert set(re.findall(r'"([^"]+)"', block)) == INDUSTRIES


# ── marketing host forwarding ────────────────────────────────────────────

def _client(tmp_path):
    api = FastAPI()
    seen = {}

    @api.post("/v1/marketing/contact")
    async def contact(request: Request):
        seen["body"] = await request.body()
        seen["host"] = request.headers.get("host")
        return {"ok": True}

    @api.post("/v1/auth/login")
    async def login():
        return {"token": "x"}

    api.add_middleware(MarketingSiteMiddleware, root=str(make_dist(tmp_path / "dist")), hosts=HOSTS, contact_path="/v1/marketing/contact")
    return TestClient(api, follow_redirects=False), seen


def test_only_api_contact_is_forwarded(tmp_path):
    c, seen = _client(tmp_path)
    site = {"host": "nextgenintelligence.co.za"}
    r = c.post("/api/contact", content=b'{"a":1}', headers=site)
    assert r.json() == {"ok": True} and seen["body"] == b'{"a":1}'
    assert c.post("/v1/auth/login", headers=site).status_code == 405  # API not exposed
    assert c.post("/v1/marketing/contact", headers=site).status_code == 405  # internal path not exposed either
    assert c.get("/api/contact", headers=site).status_code == 405
    assert c.post("/api/contact", headers={"host": "www.nextgenintelligence.co.za"}).status_code == 421


# ── mail ─────────────────────────────────────────────────────────────────

def _settings(**kw):
    base = dict(
        MIA_SMTP_HOST="smtp.migadu.com", MIA_SMTP_PORT=465, MIA_SMTP_USERNAME="mia@nextgenintelligence.co.za",
        MIA_SMTP_PASSWORD="x", MIA_FROM_ADDRESS="mia@nextgenintelligence.co.za",
        MIA_FROM_NAME="Mia, NextGen Intelligence AI assistant", MARKETING_CONTACT_NOTIFY_TO="info@nextgenintelligence.co.za", MARKETING_ACK_REPLY_TO="mia@nextgenintelligence.co.za",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


def _enquiry(**kw):
    e = types.SimpleNamespace(
        id=uuid.uuid4(), name="Thandi Nkosi", company="Example Builders", email="thandi@example.co.za", phone="",
        industry="Construction", topic="construction", preferred_contact="email", message=GOOD["message"],
        consultation_requested=True, marketing_consent=False, marketing_consent_at=None, source="",
        created_at=datetime.now(timezone.utc), ack_status="pending", notify_status="pending", email_attempts=0,
        next_email_attempt_at=datetime.now(timezone.utc), last_email_error="",
    )
    e.__dict__.update(kw)
    return e


def test_acknowledgement_replies_go_to_mia_and_notifications_to_info():
    ack = mailer.acknowledgement(_settings(), _enquiry())
    assert ack["Reply-To"] == "mia@nextgenintelligence.co.za"       # owner decision 2026-12-15: Mia keeps the thread
    note = mailer.founder_notification(_settings(), _enquiry())
    assert note["To"] == "info@nextgenintelligence.co.za"


def test_acknowledgement_discloses_ai_and_promises_nothing():
    body = mailer.acknowledgement(_settings(), _enquiry()).get_content()
    assert "Mia, NextGen Intelligence's AI assistant" in body
    assert "no meeting is booked until they confirm" in body
    assert "R " not in body and "price" not in body.lower()


def test_founder_notification_flags_and_reply_to():
    msg = mailer.founder_notification(_settings(), _enquiry())
    assert msg["To"] == "info@nextgenintelligence.co.za" and msg["Reply-To"] == "thandi@example.co.za"
    assert "CONSULTATION REQUESTED" in msg.get_content()
    assert "do not add to marketing" in msg.get_content()


class _FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class _FakeDB:
    def __init__(self, rows):
        self.rows, self.added, self.commits = rows, [], 0

    async def execute(self, _):
        return _FakeResult(self.rows)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


async def test_send_due_marks_sent():
    sent = []

    async def sender(_s, msg):
        sent.append(msg["To"])

    e = _enquiry()
    db = _FakeDB([e])
    assert await mailer.send_due(db, _settings(), sender=sender) == 1
    # claim (lease) commit + one commit per accepted email: a crash can only duplicate the email in flight
    assert e.ack_status == e.notify_status == "sent" and len(sent) == 2 and db.commits == 3


async def test_lease_is_committed_before_any_email_is_sent():
    db = _FakeDB([_enquiry()])
    seen = []

    async def sender(_s, _m):
        seen.append(db.commits)

    now = datetime.now(timezone.utc)
    await mailer.send_due(db, _settings(), now=now, sender=sender)
    assert seen[0] == 1  # the lease commit happened before the first SMTP call


async def test_message_id_is_stable_across_retries():
    ids = []

    async def broken(_s, msg):
        ids.append(msg["Message-ID"])
        raise ConnectionError()

    e = _enquiry()
    await mailer.send_due(_FakeDB([e]), _settings(), sender=broken)
    e.next_email_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await mailer.send_due(_FakeDB([e]), _settings(), sender=broken)
    assert len(ids) == 4 and ids[0] == ids[2] and ids[1] == ids[3] and ids[0] != ids[1]
    assert ids[0] == f"<enquiry-{e.id}-notify@nextgenintelligence.co.za>"


async def test_run_stops_claiming_work_after_its_time_budget():
    rows = [_enquiry(), _enquiry()]
    ticks = iter([0, 0, mailer.RUN_BUDGET_SECONDS + 1])

    async def sender(_s, _m):
        pass

    n = await mailer.send_due(_FakeDB(rows), _settings(), sender=sender, clock=lambda: next(ticks))
    assert n == 1 and rows[0].ack_status == "sent" and rows[1].ack_status == "pending"


async def test_send_due_retries_then_fails_visibly():
    async def broken(_s, _m):
        raise ConnectionError("smtp down")

    e = _enquiry()
    now = datetime.now(timezone.utc)
    await mailer.send_due(_FakeDB([e]), _settings(), now=now, sender=broken)
    assert e.ack_status == "pending" and e.email_attempts == 1 and e.next_email_attempt_at > now
    assert "ConnectionError" in e.last_email_error and "thandi" not in e.last_email_error
    e.email_attempts = mailer.MAX_ATTEMPTS - 1
    await mailer.send_due(_FakeDB([e]), _settings(), sender=broken)
    assert e.ack_status == e.notify_status == "failed"


async def test_nothing_attempted_without_smtp_credentials():
    db = _FakeDB([_enquiry()])
    assert await mailer.send_due(db, _settings(MIA_SMTP_PASSWORD=""), sender=None) == 0
    assert db.commits == 0


async def test_partial_failure_only_retries_the_failed_email():
    calls = []

    async def flaky(_s, msg):
        calls.append(msg["To"])
        if msg["To"] == "thandi@example.co.za":
            raise TimeoutError()

    e = _enquiry()
    await mailer.send_due(_FakeDB([e]), _settings(), sender=flaky)
    assert e.notify_status == "sent" and e.ack_status == "pending"
    e.next_email_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    calls.clear()
    await mailer.send_due(_FakeDB([e]), _settings(), sender=flaky)
    assert calls == ["thandi@example.co.za"]  # founder not notified twice


def test_consent_wording_matches_the_website_checkbox():
    from pathlib import Path
    from backend.app.marketing.contact import MARKETING_CONSENT_WORDING
    page = Path(__file__).resolve().parents[3] / "nextgen-site-v2" / "nextgen-intelligence-site-main" / "src" / "pages" / "Contact.tsx"
    if not page.is_file():
        pytest.skip("website repo not checked out alongside")
    assert f'"{MARKETING_CONSENT_WORDING}"' in page.read_text(encoding="utf-8")
