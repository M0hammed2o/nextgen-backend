"""
Personal-data handling for sales leads: normalise, hash (for de-dup and
suppression look-ups) and encrypt (at rest) phone numbers, e-mails, names,
notes and transcripts.

- Encryption reuses backend.app.core.crypto (Fernet, "enc1:" prefix, the
  platform's single CREDENTIALS_ENCRYPTION_KEY with rotation support).
- Look-ups use HMAC-SHA256 under SALES_LOOKUP_HMAC_KEY, so the database can
  answer "is this number suppressed / already a lead?" without holding it in
  clear. Outside development/test a missing or short key is a hard error,
  never a silent fallback.
"""
from __future__ import annotations

import hashlib
import hmac
import re

from backend.app.core.config import get_settings
from backend.app.core.crypto import decrypt_credential, encrypt_credential
from admin_api.app.sales.voice import normalize_number

_DEV_ONLY_KEY = "nextgen-sales-dev-only-lookup-key-not-for-production"
_LEGAL_SUFFIXES = re.compile(r"\b(pty|ltd|limited|cc|inc|proprietary|t/a|trading as)\b")


class SalesConfigError(Exception):
    """The sales module is not safely configured for this environment."""


def _lookup_key() -> bytes:
    s = get_settings()
    key = (s.SALES_LOOKUP_HMAC_KEY or "").strip()
    if key:
        if len(key) < 32:
            raise SalesConfigError("SALES_LOOKUP_HMAC_KEY must be at least 32 characters")
        return key.encode("utf-8")
    if s.ENVIRONMENT in ("development", "test"):
        return _DEV_ONLY_KEY.encode("utf-8")
    raise SalesConfigError("SALES_LOOKUP_HMAC_KEY is required outside development/test")


def current_key_id() -> str:
    """The id stored in hmac_key_id next to every hash made with the current key."""
    s = get_settings()
    if not (s.SALES_LOOKUP_HMAC_KEY or "").strip():
        return "dev"           # the development-only fallback key
    return (s.SALES_LOOKUP_HMAC_KEY_ID or "").strip() or "v1"


def _previous_key() -> tuple[str, bytes] | None:
    """(id, key) of the previous key while a rotation is in progress, else None."""
    s = get_settings()
    key = (s.SALES_LOOKUP_HMAC_KEY_PREVIOUS or "").strip()
    if not key:
        return None
    pid = (s.SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID or "").strip()
    if len(key) < 32:
        raise SalesConfigError("SALES_LOOKUP_HMAC_KEY_PREVIOUS must be at least 32 characters")
    if not pid or pid == current_key_id():
        raise SalesConfigError("SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID is required and must differ from SALES_LOOKUP_HMAC_KEY_ID")
    if key == (s.SALES_LOOKUP_HMAC_KEY or "").strip():
        raise SalesConfigError("SALES_LOOKUP_HMAC_KEY_PREVIOUS must differ from SALES_LOOKUP_HMAC_KEY")
    return pid, key.encode("utf-8")


def assert_configured() -> None:
    _lookup_key()
    _previous_key()
    s = get_settings()
    if s.ENVIRONMENT not in ("development", "test") and not (s.CREDENTIALS_ENCRYPTION_KEY or "").strip():
        # crypto.encrypt_credential() stores plaintext without a key; never let personal data land in clear.
        raise SalesConfigError("CREDENTIALS_ENCRYPTION_KEY is required outside development/test")


def _hmac(kind: str, value: str, key: bytes | None = None) -> str:
    return hmac.new(key or _lookup_key(), f"{kind}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()


def normalize_phone(raw: str | None) -> str | None:
    if raw:
        raw = raw.replace("(0)", "")   # "+27 (0)82 ..." is the same number as "082 ..."
    return normalize_number(raw)


def phone_hash(e164: str) -> str:
    return _hmac("phone", e164)


def phone_hashes(e164: str) -> list[str]:
    """Every hash a number may be stored under: the current key, plus the previous key during a rotation.
    Look-ups (suppression, de-dupe, search) use this list; new hashes are written with phone_hash()."""
    prev = _previous_key()
    return [phone_hash(e164)] + ([_hmac("phone", e164, prev[1])] if prev else [])


def email_hashes(email: str) -> list[str]:
    prev = _previous_key()
    return [email_hash(email)] + ([_hmac("email", email, prev[1])] if prev else [])


def normalize_email(raw: str | None) -> str | None:
    if not raw:
        return None
    e = raw.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e):
        return None
    return e


def email_hash(email: str) -> str:
    return _hmac("email", email)


def business_name_key(name: str) -> str:
    k = name.lower().replace("&", " and ")
    k = _LEGAL_SUFFIXES.sub(" ", k)
    k = re.sub(r"[^a-z0-9]+", " ", k)
    return re.sub(r"\s+", " ", k).strip()


def enc(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    return encrypt_credential(value)


def dec(value: str | None) -> str | None:
    if value is None:
        return None
    return decrypt_credential(value)


def mask_phone(last4: str | None) -> str | None:
    return f"*** *** {last4}" if last4 else None
