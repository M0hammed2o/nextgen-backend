"""
Shared safety rails for the seed/QA scripts in this directory (BUG-0184).

Two rules:

1. A seed script must never write to a database that does not look local or
   disposable unless the operator explicitly passes ``--yes``. The fixture
   accounts these scripts create used to have well-known passwords; if they ever
   landed in production, anyone reading this public repository could log in.
2. Fixture credentials have NO built-in default (security checklist A4,
   2026-12). Every seed script takes them from the environment via
   ``required_fixture_credential`` and exits 2 when one is missing or too short.
   Scripts never print a credential; they print the variable name instead.

Live-tenant credentials never belong in this repository at all. Scripts that
seed a real tenant (``seed_mochachos_demo.py``) take them from the
environment or generate random ones, and have no default.

Nothing here reads, logs or prints a connection string or a credential.
"""
from __future__ import annotations

import os
import sys

# Exact hostnames only. Loopback addresses plus the docker-compose service
# names used by this repo's local stacks. Never a substring match: a remote
# database *named* nextgen_test, a password containing "localhost", or a host
# like localhost.evil.example.com must all count as remote.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "postgres", "db"})


def looks_local(database_url: str | None) -> bool:
    """True only when the URL's parsed host is exactly a known local host. Fails closed."""
    if not database_url:
        return False
    try:
        from sqlalchemy.engine import make_url

        host = make_url(database_url).host
    except Exception:
        return False
    return (host or "").strip("[]").lower() in _LOCAL_HOSTS


def require_local_or_confirmed(database_url: str, script_name: str, argv: list[str] | None = None) -> None:
    """Exit with status 2 unless the target looks local or ``--yes`` was passed."""
    args = sys.argv[1:] if argv is None else argv
    if looks_local(database_url):
        return
    if "--yes" in args:
        # A confirmed non-local target must never get a publicly known default
        # credential (owner security checklist 2026-11-25, NF-B): every fixture
        # credential this script declared must come from the environment.
        missing = [name for name in _DECLARED_CREDENTIAL_ENV_VARS if not os.environ.get(name)]
        if missing:
            print(
                f"{script_name}: refusing to write. The target is not local, so every fixture "
                "credential must be set in the environment instead of using its public default. "
                "Missing: " + ", ".join(sorted(missing)) + ". (The connection string is not printed.)",
                file=sys.stderr,
            )
            raise SystemExit(2)
        return
    print(
        f"{script_name}: refusing to write. DATABASE_URL does not look like a local or disposable "
        "database. This script creates fixture accounts with publicly known passwords. "
        "Re-run with --yes only if you really mean to seed this target, and set the credential "
        "environment variables first. (The connection string is not printed.)",
        file=sys.stderr,
    )
    raise SystemExit(2)


_DECLARED_CREDENTIAL_ENV_VARS: list[str] = []

DEFAULT_MIN_LENGTH = 12
SUPER_ADMIN_MIN_LENGTH = 16
PIN_MIN_LENGTH = 4


def declare_fixture_credential(env_var: str) -> str:
    """Register ``env_var`` as a required fixture credential WITHOUT reading it.

    Safe to call at import time: it never exits and never touches the value.
    Returns the variable name so a script can write ``X_ENV = declare_fixture_credential("...")``.
    """
    if env_var not in _DECLARED_CREDENTIAL_ENV_VARS:
        _DECLARED_CREDENTIAL_ENV_VARS.append(env_var)
    return env_var


def required_fixture_credential(env_var: str, *, min_length: int = DEFAULT_MIN_LENGTH) -> str:
    """Return a fixture credential from the environment. There is NO default.

    Exits with status 2 when the variable is unset or shorter than ``min_length``.
    The message names the variable and the minimum length only; the value is never
    printed or logged. Call it at run time (inside ``seed()``), never at import.
    """
    declare_fixture_credential(env_var)
    value = os.environ.get(env_var, "")
    if len(value) < min_length:
        print(
            f"{env_var} must be set in the environment (at least {min_length} characters). "
            "Seed/QA fixture credentials have no built-in default. (Value not shown.)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return value
