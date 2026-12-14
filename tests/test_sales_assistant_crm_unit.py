"""
Unit tests (no database, no network) for the Mia CRM / compliance / booking hardening that ships with
migration 0058c_sales_crm_qualification. Real-Postgres coverage is in tests/integration/test_sales_assistant_*_realdb.py.
"""
from __future__ import annotations

import uuid

import pytest

from admin_api.app.sales import crm
from backend.app.core.errors import AppError


class _FakeDb:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)


class _Lead:
    id = uuid.uuid4()


# ── B. Notes ────────────────────────────────────────────────────────────────

def test_note_is_trimmed_encrypted_and_audited():
    db = _FakeDb()
    crm.add_note(db, _Lead(), "  hello there  ", uuid.uuid4())
    note = next(o for o in db.added if getattr(o, "kind", None) == "NOTE")
    assert note.event_type == "NOTE" and note.body_enc is not None and note.author_admin_user_id is not None
    assert any(getattr(o, "action", "") == "sales.note.added" for o in db.added)
    # the audit row never carries the text
    audit_row = next(o for o in db.added if getattr(o, "action", "") == "sales.note.added")
    assert audit_row.diff_json is None


@pytest.mark.parametrize("body,code", [("", "NOTE_EMPTY"), ("   \n ", "NOTE_EMPTY"), ("x" * 5001, "NOTE_TOO_LONG")])
def test_note_validation(body, code):
    with pytest.raises(AppError) as e:
        crm.add_note(_FakeDb(), _Lead(), body, None)
    assert e.value.code == code


# ── C. Calling window covers the whole call ─────────────────────────────────

from datetime import datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from admin_api.app.sales import compliance  # noqa: E402

_SAST = ZoneInfo("Africa/Johannesburg")


class _Settings:
    calling_window: dict = {}
    public_holidays: list = []


def _at(y, m, d, h, mi):
    return datetime(y, m, d, h, mi, tzinfo=_SAST)


@pytest.mark.parametrize("when,seconds,expect", [
    (_at(2026, 12, 1, 10, 0), 480, "OK"),            # Tuesday, default window 09:00-17:00
    (_at(2026, 12, 1, 16, 52), 480, "OK"),           # ends 17:00 exactly
    (_at(2026, 12, 1, 16, 53), 480, "OVERRUN"),
    (_at(2026, 12, 1, 16, 55), 0, "OK"),             # a start-only check (old behaviour) would have allowed this
    (_at(2026, 12, 1, 8, 59), 480, "OUTSIDE"),
    (_at(2026, 12, 1, 17, 0), 480, "OUTSIDE"),
    (_at(2026, 12, 5, 10, 0), 480, "OUTSIDE"),       # Saturday: closed by default
    (_at(2026, 12, 25, 10, 0), 480, "OUTSIDE"),      # public holiday
    (_at(2026, 12, 1, 23, 58), 480, "OUTSIDE"),
])
def test_window_status_checks_the_expected_end_of_the_call(when, seconds, expect):
    assert compliance.window_status(when, _Settings(), seconds) == expect
    assert compliance.within_calling_window(when, _Settings(), seconds) is (expect == "OK")


def test_window_overrun_on_a_narrowed_saturday_window():
    st = _Settings()
    st.calling_window = {"weekday": ["09:00", "17:00"], "saturday": ["09:00", "13:00"], "sunday": None}
    assert compliance.window_status(_at(2026, 12, 5, 12, 55), st, 480) == "OVERRUN"
    assert compliance.window_status(_at(2026, 12, 5, 12, 40), st, 480) == "OK"
    # a configured ad hoc holiday closes the window too
    st.public_holidays = ["2026-12-01"]
    assert compliance.window_status(_at(2026, 12, 1, 10, 0), st, 60) == "OUTSIDE"


def test_consent_maximum_is_one_year():
    assert compliance.MAX_CONSENT_DAYS == 365


# ── C. Lookup keys ───────────────────────────────────────────────────────────

def test_dev_fallback_key_has_its_own_id(monkeypatch):
    from admin_api.app.sales import identity
    from backend.app.core.config import get_settings
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "")
    get_settings.cache_clear()
    assert identity.current_key_id() == "dev"
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "k" * 40)
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_ID", "v7")
    get_settings.cache_clear()
    assert identity.current_key_id() == "v7"
    get_settings.cache_clear()


def test_phone_and_email_hashes_differ_by_kind_and_key(monkeypatch):
    from admin_api.app.sales import identity
    from backend.app.core.config import get_settings
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "a" * 40)
    monkeypatch.delenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS", raising=False)
    get_settings.cache_clear()
    one = identity.phone_hash("+27825550101")
    assert one != identity.email_hash("+27825550101") and identity.phone_hashes("+27825550101") == [one]
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "b" * 40)
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_ID", "v2")
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS", "a" * 40)
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID", "v1")
    get_settings.cache_clear()
    both = identity.phone_hashes("+27825550101")
    assert len(both) == 2 and both[1] == one and both[0] != one
    get_settings.cache_clear()


# ── D. Rep working hours ────────────────────────────────────────────────────

from datetime import time  # noqa: E402

from admin_api.app.sales import calendar as _cal  # noqa: E402

_NOW = datetime(2026, 11, 24, 10, 0, tzinfo=_SAST)


def test_default_hours_are_monday_to_friday_nine_to_five():
    assert _cal.slot_reason(_at(2026, 12, 2, 9, 0), 30, _NOW) is None
    assert _cal.slot_reason(_at(2026, 12, 2, 16, 30), 30, _NOW) is None
    assert _cal.slot_reason(_at(2026, 12, 2, 16, 45), 30, _NOW) == "OUTSIDE_DEMO_HOURS"
    assert _cal.slot_reason(_at(2026, 12, 2, 8, 30), 30, _NOW) == "OUTSIDE_DEMO_HOURS"
    assert _cal.slot_reason(_at(2026, 12, 5, 10, 0), 30, _NOW) == "OUTSIDE_DEMO_HOURS"     # Saturday


def test_configured_hours_replace_the_default_for_that_rep():
    hours = {5: (time(9, 0), time(12, 0)), 1: (time(13, 0), time(15, 0))}
    assert _cal.slot_reason(_at(2026, 12, 5, 9, 0), 30, _NOW, hours=hours) is None            # Saturday
    assert _cal.slot_reason(_at(2026, 12, 5, 11, 45), 30, _NOW, hours=hours) == "OUTSIDE_DEMO_HOURS"
    assert _cal.slot_reason(_at(2026, 12, 1, 13, 0), 30, _NOW, hours=hours) is None            # Tuesday afternoon
    assert _cal.slot_reason(_at(2026, 12, 1, 10, 0), 30, _NOW, hours=hours) == "OUTSIDE_DEMO_HOURS"
    assert _cal.slot_reason(_at(2026, 12, 2, 10, 0), 30, _NOW, hours=hours) == "OUTSIDE_DEMO_HOURS"   # Wednesday: no row
    assert _cal.slot_reason(_at(2026, 12, 25, 9, 0), 30, _NOW, hours={4: (time(9, 0), time(17, 0))}) == "OUTSIDE_DEMO_HOURS"   # Christmas Friday


@pytest.mark.parametrize("hours,spoken", [
    (None, "weekdays between 9 and 5"),
    ({d: (time(8, 0), time(16, 0)) for d in range(5)}, "Monday to Friday between 8 and 4"),
    ({0: (time(8, 0), time(16, 0)), 1: (time(8, 0), time(16, 0)), 3: (time(9, 30), time(12, 0))},
     "Monday to Tuesday between 8 and 4 and Thursday between 9:30 and 12"),
])
def test_describe_hours_is_spoken_naturally(hours, spoken):
    assert _cal.describe_hours(hours) == spoken


def test_mia_says_the_configured_hours_when_a_slot_is_outside_them():
    from admin_api.app.sales.dialogue import LeadContext, MiaEngine
    ctx = LeadContext("Synthetic Test Co", None, ("POS",), None, "EXPRESS_CONSENT", False, False, demo_hours="Monday to Thursday between 8 and 4")
    eng = MiaEngine(ctx, lambda: _NOW)
    out = eng.on_slot_checked(_at(2026, 12, 5, 10, 0), False, [], "OUTSIDE_DEMO_HOURS")
    assert "Monday to Thursday between 8 and 4" in out.reply and "weekdays between 9 and 5" not in out.reply
    default = MiaEngine(LeadContext("Synthetic Test Co", None, ("POS",), None, "EXPRESS_CONSENT", False, False), lambda: _NOW)
    assert "weekdays between 9 and 5" in default.on_slot_checked(_at(2026, 12, 5, 10, 0), False, [], "OUTSIDE_DEMO_HOURS").reply
