"""
Parse raw RFC 5322 messages into what Mia needs. Pure functions; no I/O.

Attachments are listed by name/type/size only. Their content is never decoded, stored, or shown to any model.
HTML is reduced to text; only the first MAX_BODY characters are kept.
"""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime

MAX_BODY = 20_000
MAX_RAW = 1_000_000        # larger messages: headers only (body replaced by a note)
MAX_HTML = 200_000
_MSGID = re.compile(r"<[^<>\s]+>")
_TAGS = re.compile(r"<[^>]+>")
_SCRIPTS = re.compile(r"<(script|style)\b.*?</\1>", re.I | re.S)
_QUOTE_HEADER = re.compile(r"^\s*On .{3,200} wrote:\s*$", re.M)
_BOUNCE_SENDERS = re.compile(r"^(mailer-daemon|postmaster)@", re.I)
_STATUS = re.compile(r"^Status:\s*([245]\.\d{1,3}\.\d{1,3})", re.M | re.I)
_FINAL_RCPT = re.compile(r"^(?:Final|Original)-Recipient:\s*rfc822;\s*(\S+)", re.M | re.I)
_ORIG_MSGID = re.compile(r"^Message-ID:\s*(<[^>]+>)", re.M | re.I)


@dataclass
class Bounce:
    permanent: bool
    status: str | None
    recipient: str | None
    original_message_id: str | None


@dataclass
class ParsedEmail:
    message_id: str
    in_reply_to: str | None
    references: list[str]
    from_addr: str | None
    from_name: str | None
    to: list[str]
    subject: str
    text: str
    new_text: str                       # text without the quoted earlier conversation
    attachments: list[dict] = field(default_factory=list)
    date: datetime | None = None
    auto_reply: bool = False
    list_mail: bool = False
    bounce: Bounce | None = None
    # DMARC pass recorded by OUR receiving server. Only the topmost Authentication-Results header counts: the receiving
    # MTA prepends it, so anything below it was supplied by the sender and is ignored.
    sender_authenticated: bool = False


def _ids(value: str | None) -> list[str]:
    return _MSGID.findall(value or "")


def _drop_scripts(s: str) -> str:
    """Remove <script>/<style> blocks in one linear pass (a backtracking regex is quadratic on unclosed tags)."""
    low, out, i = s.lower(), [], 0
    while True:
        j = min((k for k in (low.find("<script", i), low.find("<style", i)) if k != -1), default=-1)
        if j == -1:
            out.append(s[i:])
            return " ".join(out)
        out.append(s[i:j])
        tag = "</script" if low.startswith("<script", j) else "</style"
        end = low.find(tag, j)
        if end == -1:
            return " ".join(out)          # unclosed: drop the rest
        close = low.find(">", end)
        i = len(s) if close == -1 else close + 1


def _html_to_text(s: str) -> str:
    s = _drop_scripts(s[:MAX_HTML])
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", s, flags=re.I)
    return html.unescape(_TAGS.sub(" ", s))


def _strip_quoted(text: str) -> str:
    m = _QUOTE_HEADER.search(text)
    if m:
        text = text[: m.start()]
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(">")).strip()


def _body_and_attachments(msg: EmailMessage) -> tuple[str, list[dict]]:
    plain, htm, atts = None, None, []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = part.get_content_disposition()
        ctype = part.get_content_type()
        if disp == "attachment" or (disp == "inline" and part.get_filename()):
            payload = part.get_payload(decode=True) or b""
            atts.append({"name": (part.get_filename() or "")[:200], "type": ctype, "size": len(payload)})
            continue
        if ctype == "text/plain" and plain is None:
            try:
                plain = part.get_content()
            except Exception:
                plain = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
        elif ctype == "text/html" and htm is None:
            try:
                htm = part.get_content()
            except Exception:
                htm = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    text = plain if plain is not None else (_html_to_text(htm) if htm else "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_BODY], atts


def _bounce(msg: EmailMessage, from_addr: str | None) -> Bounce | None:
    is_report = msg.get_content_type() == "multipart/report" and (msg.get_param("report-type") or "").lower() == "delivery-status"
    if not is_report and not (from_addr and _BOUNCE_SENDERS.match(from_addr)):
        return None
    blob = msg.as_string(policy=policy.default.clone(max_line_length=0))
    status = (m.group(1) if (m := _STATUS.search(blob)) else None)
    rcpt = (m.group(1) if (m := _FINAL_RCPT.search(blob)) else None) or msg.get("X-Failed-Recipients")
    orig = None
    for part in msg.walk():
        if part.get_content_type() in ("message/rfc822", "text/rfc822-headers"):
            try:
                content = part.get_content()          # decoded (quoted-printable soft breaks removed)
            except Exception:
                content = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
            if not isinstance(content, str):          # message/rfc822 -> the embedded message
                orig = (_ids(str(content.get("Message-ID", ""))) or [None])[0]
            else:
                m = _ORIG_MSGID.search(content)
                orig = m.group(1) if m else None
            if orig:
                break
    return Bounce(permanent=bool(status and status.startswith("5")), status=status,
                  recipient=(rcpt or "").strip("<>").lower() or None, original_message_id=orig)


_DMARC_PASS = re.compile(r"(?:^|[;\s])dmarc=pass\b", re.IGNORECASE)


def _dmarc_pass(msg) -> bool:
    headers = msg.get_all("Authentication-Results") or []
    return bool(headers) and bool(_DMARC_PASS.search(str(headers[0])[:2000]))


def parse(raw: bytes, *, now: datetime | None = None) -> ParsedEmail:
    too_big = len(raw) > MAX_RAW
    if too_big:
        head = raw.split(b"\r\n\r\n", 1)[0] if b"\r\n\r\n" in raw[:MAX_RAW] else raw[:MAX_RAW].split(b"\n\n", 1)[0]
        raw_for_parse = head[:MAX_RAW] + b"\r\n\r\n[message too large to read: " + str(len(raw)).encode() + b" bytes]\r\n"
    else:
        raw_for_parse = raw
    msg: EmailMessage = message_from_bytes(raw_for_parse, policy=policy.default)  # type: ignore[assignment]
    from_list = getaddresses([str(msg.get("From", ""))])
    from_name, from_addr = (from_list[0] if from_list else ("", ""))
    from_addr = (from_addr or "").strip().lower() or None
    mid = (_ids(str(msg.get("Message-ID", ""))) or [None])[0]
    if not mid:  # stable synthetic id so a message without one is still de-duplicated
        mid = f"<sha256-{hashlib.sha256(raw).hexdigest()}@mia.invalid>"
    text, atts = _body_and_attachments(msg)
    try:
        date = parsedate_to_datetime(str(msg["Date"])) if msg.get("Date") else None
        if date and date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
    except Exception:
        date = None
    auto = (str(msg.get("Auto-Submitted", "no")).lower() not in ("", "no")) or bool(msg.get("X-Autoreply")) \
        or str(msg.get("Precedence", "")).lower() in ("auto_reply", "bulk", "junk")
    return ParsedEmail(
        message_id=mid[:998],
        in_reply_to=(_ids(str(msg.get("In-Reply-To", ""))) or [None])[0],
        references=_ids(str(msg.get("References", "")))[-50:],
        from_addr=from_addr,
        from_name=(from_name or None),
        to=[a.lower() for _, a in getaddresses([str(msg.get("To", ""))]) if a],
        subject=str(msg.get("Subject", "") or "")[:300],
        text=text,
        new_text=_strip_quoted(text)[:MAX_BODY] or text[:2000],
        attachments=atts,
        date=date or now,
        auto_reply=auto,
        list_mail=bool(msg.get("List-Id") or msg.get("List-Unsubscribe")),
        bounce=_bounce(msg, from_addr),
        sender_authenticated=_dmarc_pass(msg),
    )
