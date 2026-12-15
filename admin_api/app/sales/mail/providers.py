"""
Mailbox (inbound) and sender (outbound) providers.

Simulated providers are the default everywhere. The real IMAP/SMTP providers are used only when
MIA_EMAIL_LIVE is true AND the credentials are set (owner approval + the mailbox password in Render);
get_providers() never falls back from simulated to live on its own.
"""
from __future__ import annotations

import asyncio
import imaplib
import re
import ssl
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Protocol

MAX_FETCH = 1_000_000


@dataclass
class RawMessage:
    uid: int
    raw: bytes


@dataclass
class FetchResult:
    uidvalidity: int | None
    messages: list[RawMessage]


class Mailbox(Protocol):
    name: str
    simulated: bool

    async def fetch_since(self, last_uid: int, uidvalidity: int | None, limit: int) -> FetchResult: ...


class Sender(Protocol):
    name: str
    simulated: bool

    async def send(self, msg: EmailMessage) -> None: ...


@dataclass
class SimulatedMailbox:
    """In-memory inbox for development, tests and the admin 'simulate inbound' action."""
    name: str = "SIMULATED"
    simulated: bool = True
    uidvalidity: int = 1
    _items: list[RawMessage] = field(default_factory=list)

    def deliver(self, raw: bytes) -> int:
        uid = (self._items[-1].uid + 1) if self._items else 1
        self._items.append(RawMessage(uid, raw))
        return uid

    async def fetch_since(self, last_uid: int, uidvalidity: int | None, limit: int) -> FetchResult:
        start = last_uid if uidvalidity == self.uidvalidity else 0
        return FetchResult(self.uidvalidity, [m for m in self._items if m.uid > start][:limit])


@dataclass
class SimulatedSender:
    name: str = "SIMULATED"
    simulated: bool = True
    sent: list[EmailMessage] = field(default_factory=list)

    async def send(self, msg: EmailMessage) -> None:
        self.sent.append(msg)


# Each blocking IMAP operation is bounded by IMAP_TIMEOUT; a fetch stops taking new messages after
# IMAP_FETCH_BUDGET_SECONDS. The thread cannot be cancelled from asyncio, so these bound how long it can outlive
# a cancelled cycle (engine reads only the UIDs it actually processed, so a partial fetch loses nothing).
IMAP_TIMEOUT = 15
IMAP_FETCH_BUDGET_SECONDS = 20


class ImapMailbox:
    """Read-only IMAP over TLS. Fetches with BODY.PEEK (does not mark messages read) by UID; never deletes or moves."""
    name = "IMAP"
    simulated = False

    def __init__(self, host: str, port: int, username: str, password: str, folder: str = "INBOX"):
        self.host, self.port, self.username, self._password, self.folder = host, port, username, password, folder

    def _fetch_sync(self, last_uid: int, uidvalidity: int | None, limit: int, clock=time.monotonic) -> FetchResult:
        started = clock()
        with imaplib.IMAP4_SSL(self.host, self.port, ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT) as m:
            m.login(self.username, self._password)
            m.select(self.folder, readonly=True)
            status = m.response("UIDVALIDITY")[1]
            current = int(status[0]) if status and status[0] else None
            start = last_uid if (uidvalidity is not None and current == uidvalidity) else 0
            typ, data = m.uid("SEARCH", None, f"UID {start + 1}:*")
            uids = [int(u) for u in (data[0] or b"").split() if int(u) > start][:limit]
            out: list[RawMessage] = []
            for uid in uids:
                if clock() - started > IMAP_FETCH_BUDGET_SECONDS:   # stop between messages; the rest come next cycle
                    break
                typ, sz = m.uid("FETCH", str(uid), "(RFC822.SIZE)")
                size = int(re.search(rb"RFC822\.SIZE (\d+)", sz[0] or b"0").group(1)) if typ == "OK" and sz and sz[0] else 0
                if size > MAX_FETCH:   # headers only: the parser records it as too large to read
                    typ, parts = m.uid("FETCH", str(uid), "(BODY.PEEK[HEADER])")
                    raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                    if typ == "OK" and raw:
                        out.append(RawMessage(uid, raw + b"\r\n[message too large to read: " + str(size).encode() + b" bytes]\r\n"))
                    continue
                typ, parts = m.uid("FETCH", str(uid), "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if typ == "OK" and raw:
                    out.append(RawMessage(uid, raw))
            return FetchResult(current, out)

    async def fetch_since(self, last_uid: int, uidvalidity: int | None, limit: int) -> FetchResult:
        return await asyncio.to_thread(self._fetch_sync, last_uid, uidvalidity, limit)


class SmtpSender:
    name = "SMTP"
    simulated = False

    def __init__(self, settings):
        self.settings = settings

    async def send(self, msg: EmailMessage) -> None:
        from backend.app.marketing.mailer import send_email
        await send_email(self.settings, msg)


_SIM_MAILBOX = SimulatedMailbox()
_SIM_SENDER = SimulatedSender()


def live_configured(settings) -> bool:
    return bool(settings.MIA_EMAIL_LIVE and settings.MIA_IMAP_USERNAME and settings.MIA_IMAP_PASSWORD
                and settings.MIA_SMTP_USERNAME and settings.MIA_SMTP_PASSWORD)


def get_providers(settings) -> tuple[Mailbox, Sender]:
    if live_configured(settings):
        return (ImapMailbox(settings.MIA_IMAP_HOST, settings.MIA_IMAP_PORT, settings.MIA_IMAP_USERNAME, settings.MIA_IMAP_PASSWORD),
                SmtpSender(settings))
    return _SIM_MAILBOX, _SIM_SENDER


def simulated_mailbox() -> SimulatedMailbox:
    return _SIM_MAILBOX


def simulated_sender() -> SimulatedSender:
    return _SIM_SENDER
