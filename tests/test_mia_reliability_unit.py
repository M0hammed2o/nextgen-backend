"""Workload isolation for the contact-form mailer and Mia's email cycle: hard deadlines, lease bound, IMAP fetch budget."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from backend.app.marketing import mailer
from admin_api.app.sales.mail import engine, providers


def test_lease_outlives_the_slowest_abandoned_smtp_thread_and_is_shorter_than_before():
    worst_thread = mailer.SMTP_TIMEOUT * mailer.SMTP_MAX_OPS
    assert mailer.LEASE.total_seconds() > worst_thread
    assert mailer.LEASE.total_seconds() <= 5 * 60          # recovered within minutes, not the old 10
    assert engine.LEASE == mailer.LEASE                       # one definition for both senders


def test_hard_deadline_never_interrupts_a_send_that_has_started():
    # the last send can start at RUN_BUDGET_SECONDS and take SMTP_TIMEOUT * SMTP_MAX_OPS at worst (review F1)
    assert mailer.RUN_BUDGET_SECONDS + mailer.SMTP_TIMEOUT * mailer.SMTP_MAX_OPS < mailer.HARD_DEADLINE_SECONDS
    assert mailer.HARD_DEADLINE_SECONDS < mailer.CRON_TIMEOUT_SECONDS
    from backend.app.worker import WorkerSettings
    jobs = {c.name: c for c in WorkerSettings.cron_jobs}
    for name in ("cron:send_due_marketing_enquiry_emails", "cron:run_mia_email_cycle"):
        assert jobs[name].timeout_s >= mailer.CRON_TIMEOUT_SECONDS
    mins = sorted(jobs["cron:run_mia_email_cycle"].minute)
    assert min(b - a for a, b in zip(mins, mins[1:])) * 60 > mailer.CRON_TIMEOUT_SECONDS    # cycles never overlap


def _worker_settings(**kw):
    base = dict(MIA_EMAIL_ENABLED=True, SALES_ASSISTANT_ENABLED=True, MIA_EMAIL_LIVE=False,
                MARKETING_CONTACT_ENABLED=True, MIA_SMTP_USERNAME="u", MIA_SMTP_PASSWORD="p", MIA_FROM_ADDRESS="mia@x.test")
    base.update(kw)
    return SimpleNamespace(**base)


class _Session:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *a):
        return False


async def test_mia_cycle_is_cancelled_at_the_hard_deadline_without_raising(monkeypatch):
    from backend.app import worker
    import backend.app.db.session as sess

    cancelled = asyncio.Event()

    async def slow_cycle(*a, **k):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(worker, "get_settings", lambda: _worker_settings())
    monkeypatch.setattr(engine, "run_cycle", slow_cycle)
    monkeypatch.setattr(sess, "async_session_factory", lambda: _Session())
    monkeypatch.setattr(mailer, "HARD_DEADLINE_SECONDS", 0.05)
    await worker.run_mia_email_cycle({})          # returns; does not raise or hang
    assert cancelled.is_set()


async def test_contact_sweep_is_cancelled_at_the_hard_deadline_without_raising(monkeypatch):
    from backend.app import worker
    import backend.app.core.config as cfg
    import backend.app.db.session as sess

    async def slow_send_due(*a, **k):
        await asyncio.sleep(10)

    monkeypatch.setattr(cfg, "get_settings", lambda: _worker_settings())
    monkeypatch.setattr(mailer, "send_due", slow_send_due)
    monkeypatch.setattr(sess, "async_session_factory", lambda: _Session())
    monkeypatch.setattr(mailer, "HARD_DEADLINE_SECONDS", 0.05)
    await asyncio.wait_for(worker.send_due_marketing_enquiry_emails({}), 2)


def test_disabled_flags_do_no_work(monkeypatch):
    from backend.app import worker
    monkeypatch.setattr(worker, "get_settings", lambda: _worker_settings(MIA_EMAIL_ENABLED=False))
    monkeypatch.setattr(engine, "run_cycle", lambda *a, **k: pytest.fail("must not run"))
    asyncio.run(worker.run_mia_email_cycle({}))


def test_imap_fetch_stops_taking_messages_after_its_budget(monkeypatch):
    fetched: list[str] = []

    class FakeImap:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, *a):
            pass

        def select(self, *a, **k):
            pass

        def response(self, *_):
            return ("UIDVALIDITY", [b"7"])

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"1 2 3 4 5"]
            if "RFC822.SIZE" in args[-1]:
                return "OK", [b"1 (RFC822.SIZE 100)"]
            fetched.append(args[0])
            return "OK", [(b"x", b"Subject: hi\r\n\r\nbody")]

    monkeypatch.setattr(providers.imaplib, "IMAP4_SSL", FakeImap)
    ticks = iter([0, 0, 1, providers.IMAP_FETCH_BUDGET_SECONDS + 1, 99, 99])
    mb = providers.ImapMailbox("h", 993, "u", "p")
    res = mb._fetch_sync(0, 7, 50, clock=lambda: next(ticks))
    assert fetched == ["1", "2"] and len(res.messages) == 2
