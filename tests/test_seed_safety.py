"""
BUG-0184: seed scripts must not carry live-tenant credentials, and must refuse
to write fixture accounts with publicly known passwords to a non-local
database unless the operator passes --yes.
"""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts._seed_safety import (  # noqa: E402
    declare_fixture_credential,
    looks_local,
    require_local_or_confirmed,
    required_fixture_credential,
)

LOCAL = "postgresql+asyncpg://u:p@localhost:5432/db"
REMOTE = "postgresql+asyncpg://u:p@db.example-pooler.supabase.com:6543/postgres"

GUARDED_SCRIPTS = [
    "scripts/seed.py",
    "scripts/seed_whatsapp_only_qa.py",
    "scripts/seed_split_payments_e2e.py",
    "scripts/seed_split_payments_e2e_tenant_b.py",
]


@pytest.mark.parametrize(
    "url",
    [
        LOCAL,
        "postgresql://u:p@127.0.0.1/db",
        "postgresql+asyncpg://nextgen_test:p@localhost:55677/nextgen_test",
        "postgresql://u:p@postgres:5432/db",
        "postgresql://u:p@[::1]:5432/db",
    ],
)
def test_local_urls_are_recognised(url):
    assert looks_local(url)


@pytest.mark.parametrize(
    "url",
    [
        REMOTE,
        "postgresql://u:p@api.nextgenintelligence.co.za/db",
        "",
        None,
        "not a url",
        # Security review 2026-11-18: each of these fooled the old substring check.
        "postgresql://u:p@dpg-abc123.oregon-postgres.render.com/nextgen_test",
        "postgresql://nextgen_test_user:p@db.abcdef.supabase.co:5432/postgres",
        "postgresql://u:has-localhost-in-it@db.abcdef.supabase.co:5432/postgres",
        "postgresql://u:p@db.abcdef.supabase.co:5432/postgres?application_name=from-localhost",
        "postgresql://u:p@localhost.evil.example.com/db",
        "postgresql://u:p@[2001:db8::1]:5432/db",
        "postgresql://u:p@127.0.0.10.nip.io/db",
        "postgresql://postgres.abcdef:p@aws-0-eu-central-1.pooler.supabase.com:6543/postgres",
    ],
)
def test_remote_or_empty_urls_are_not_local(url):
    assert not looks_local(url)


def test_remote_target_without_yes_exits_2_and_does_not_print_the_url(capsys):
    with pytest.raises(SystemExit) as exc:
        require_local_or_confirmed(REMOTE, "scripts/seed.py", argv=[])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "refusing to write" in err
    assert "supabase" not in err and "u:p@" not in err


def test_remote_target_with_yes_is_allowed_when_every_declared_credential_is_set(monkeypatch):
    from scripts import _seed_safety

    monkeypatch.setattr(_seed_safety, "_DECLARED_CREDENTIAL_ENV_VARS", ["NEXTGEN_TEST_SEED_PW"])
    monkeypatch.setenv("NEXTGEN_TEST_SEED_PW", "set-from-env")
    require_local_or_confirmed(REMOTE, "scripts/seed.py", argv=["--yes"])


def test_remote_target_with_yes_refuses_public_default_credentials(monkeypatch, capsys):
    """NF-B (owner security checklist 2026-11-25): --yes against a non-local DB must
    not fall back to a publicly known default password."""
    from scripts import _seed_safety

    monkeypatch.setattr(_seed_safety, "_DECLARED_CREDENTIAL_ENV_VARS", ["NEXTGEN_TEST_SEED_PW"])
    monkeypatch.delenv("NEXTGEN_TEST_SEED_PW", raising=False)
    with pytest.raises(SystemExit) as exc:
        require_local_or_confirmed(REMOTE, "scripts/seed.py", argv=["--yes"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "NEXTGEN_TEST_SEED_PW" in err
    assert "supabase" not in err and "u:p@" not in err


def test_local_target_may_use_defaults(monkeypatch):
    from scripts import _seed_safety

    monkeypatch.setattr(_seed_safety, "_DECLARED_CREDENTIAL_ENV_VARS", ["NEXTGEN_TEST_SEED_PW"])
    monkeypatch.delenv("NEXTGEN_TEST_SEED_PW", raising=False)
    require_local_or_confirmed(LOCAL, "scripts/seed.py", argv=[])


def test_seed_py_declares_its_credentials():
    import scripts.seed  # noqa: F401
    from scripts import _seed_safety

    assert "NEXTGEN_SEED_DEMO_SUPER_ADMIN_PASSWORD" in _seed_safety._DECLARED_CREDENTIAL_ENV_VARS


def test_local_target_needs_no_flag():
    require_local_or_confirmed(LOCAL, "scripts/seed.py", argv=[])


# Test-only sentinel; deliberately not a real-looking credential.
_SENTINEL = "unit-test-sentinel-value-0123456789"


def test_required_credential_missing_exits_2_names_variable_not_value(monkeypatch, capsys):
    monkeypatch.delenv("NEXTGEN_TEST_REQ_CRED", raising=False)
    with pytest.raises(SystemExit) as exc:
        required_fixture_credential("NEXTGEN_TEST_REQ_CRED")
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert "NEXTGEN_TEST_REQ_CRED" in out.err
    assert out.out == ""


def test_required_credential_too_short_exits_2_and_never_echoes_the_value(monkeypatch, capsys):
    monkeypatch.setenv("NEXTGEN_TEST_REQ_CRED", "short-sentinel")
    with pytest.raises(SystemExit) as exc:
        required_fixture_credential("NEXTGEN_TEST_REQ_CRED", min_length=16)
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert "NEXTGEN_TEST_REQ_CRED" in out.err
    assert "short-sentinel" not in out.err + out.out


def test_required_credential_present_is_returned_unchanged_and_nothing_printed(monkeypatch, capsys):
    monkeypatch.setenv("NEXTGEN_TEST_REQ_CRED", _SENTINEL)
    assert required_fixture_credential("NEXTGEN_TEST_REQ_CRED", min_length=16) == _SENTINEL
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_required_credential_has_no_default_parameter():
    import inspect

    params = inspect.signature(required_fixture_credential).parameters
    assert set(params) == {"env_var", "min_length"}
    assert not hasattr(sys.modules["scripts._seed_safety"], "fixture_credential")


def test_declare_fixture_credential_registers_without_reading_or_exiting(monkeypatch):
    monkeypatch.delenv("NEXTGEN_TEST_DECLARE_ONLY", raising=False)
    from scripts import _seed_safety

    monkeypatch.setattr(_seed_safety, "_DECLARED_CREDENTIAL_ENV_VARS", [])
    assert declare_fixture_credential("NEXTGEN_TEST_DECLARE_ONLY") == "NEXTGEN_TEST_DECLARE_ONLY"
    assert _seed_safety._DECLARED_CREDENTIAL_ENV_VARS == ["NEXTGEN_TEST_DECLARE_ONLY"]


@pytest.mark.parametrize("rel", GUARDED_SCRIPTS)
def test_scripts_import_without_side_effects_and_without_env(rel):
    """Importing a seed script must not exit, print, or need any credential variable."""
    import subprocess

    module = rel[:-3].replace("/", ".")
    env = {k: v for k, v in os.environ.items() if not k.startswith("NEXTGEN_SEED_")}
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module}"], cwd=REPO, env=env, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr[-500:]
    assert proc.stdout == ""


@pytest.mark.parametrize("rel", GUARDED_SCRIPTS)
def test_every_guarded_script_uses_required_fixture_credential_and_has_no_default(rel):
    src = (REPO / rel).read_text(encoding="utf-8")
    assert "required_fixture_credential(" in src
    assert "fixture_credential(\"" not in src.replace("declare_fixture_credential(\"", "").replace(
        "required_fixture_credential(\"", ""
    ), f"{rel} still passes a default to a credential helper"
    assert "NEXTGEN_SEED_" in src


@pytest.mark.parametrize("rel", GUARDED_SCRIPTS)
def test_guarded_scripts_never_print_a_credential(rel):
    """No print()/f-string in a guarded script interpolates a credential value (only the variable name)."""
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "print":
            for sub in ast.walk(node):
                if isinstance(sub, ast.FormattedValue) and isinstance(sub.value, ast.Name):
                    n = sub.value.id
                    if ("PASSWORD" in n or n.endswith("_PIN")) and not n.endswith("_ENV"):
                        offenders.append(n)
    assert offenders == [], f"{rel} prints credential values: {offenders}"


def test_super_admin_credentials_require_16_characters():
    for rel, var in (
        ("scripts/seed.py", "DEMO_SUPER_ADMIN_PASSWORD_ENV"),
        ("scripts/seed_whatsapp_only_qa.py", "SUPER_ADMIN_PASSWORD_ENV"),
    ):
        src = (REPO / rel).read_text(encoding="utf-8")
        assert f"required_fixture_credential({var}, min_length=SUPER_ADMIN_MIN_LENGTH)" in src


@pytest.mark.parametrize("module", ["scripts.seed", "scripts.seed_whatsapp_only_qa"])
async def test_seed_exits_2_naming_the_variable_when_a_credential_is_unset(module, monkeypatch, capsys):
    """Behavioural: a local DB with no credential variables set exits 2 before any engine is created."""
    import importlib

    mod = importlib.import_module(module)
    for var in list(os.environ):
        if var.startswith("NEXTGEN_SEED_"):
            monkeypatch.delenv(var)
    monkeypatch.setattr(sys, "argv", ["x"])
    with patch("backend.app.core.config.get_settings", return_value=SimpleNamespace(DATABASE_URL=LOCAL)), patch(
        "sqlalchemy.ext.asyncio.create_async_engine",
        side_effect=AssertionError("engine must not be created without credentials"),
    ):
        with pytest.raises(SystemExit) as exc:
            await mod.seed()
    assert exc.value.code == 2
    assert "NEXTGEN_SEED_" in capsys.readouterr().err


async def test_seed_py_refuses_remote_database_before_opening_a_connection(monkeypatch):
    """Behavioural: the guard runs before create_async_engine is ever reached."""
    import scripts.seed as seed_module

    monkeypatch.setattr(sys, "argv", ["seed.py"])
    fake_settings = SimpleNamespace(DATABASE_URL=REMOTE)
    with patch("backend.app.core.config.get_settings", return_value=fake_settings), patch(
        "sqlalchemy.ext.asyncio.create_async_engine",
        side_effect=AssertionError("engine must not be created for a remote target"),
    ):
        with pytest.raises(SystemExit) as exc:
            await seed_module.seed()
    assert exc.value.code == 2


@pytest.mark.parametrize("rel", GUARDED_SCRIPTS)
def test_every_fixture_seed_guards_before_creating_its_engine(rel):
    """Static: the guard call appears, and appears before the engine is created."""
    src = (REPO / rel).read_text(encoding="utf-8")
    guard = src.find("require_local_or_confirmed(settings.DATABASE_URL")
    engine = src.find("create_async_engine(settings.DATABASE_URL)")
    assert guard != -1, f"{rel} has no local-target guard"
    assert engine != -1 and guard < engine, f"{rel} creates its engine before the guard"


@pytest.mark.parametrize(
    "rel",
    [
        "scripts/verify_pilot_till_stocktake_e2e.py",
        "scripts/verify_ciao_e2e.py",
        "scripts/verify_external_orders_e2e.py",
        "scripts/verify_self_service_e2e.py",
    ],
)
def test_verify_scripts_guard_before_creating_their_engine(rel):
    src = (REPO / rel).read_text(encoding="utf-8")
    guard = src.find('require_local_or_confirmed(os.environ["DATABASE_URL"]')
    engine = src.find('create_async_engine(os.environ["DATABASE_URL"]')
    assert guard != -1 and engine != -1 and guard < engine


def _string_assignments(rel: str) -> dict[str, str]:
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    out[t.id] = node.value.value
    return out


def test_live_tenant_seed_has_no_credential_literals():
    """seed_mochachos_demo.py seeds a real production tenant: no password/PIN may be a literal."""
    assigned = _string_assignments("scripts/seed_mochachos_demo.py")
    offenders = [n for n in assigned if any(k in n.upper() for k in ("PASSWORD", "PIN", "SECRET", "TOKEN"))]
    assert offenders == [], f"credential-like literals in the live-tenant seed: {offenders}"


@pytest.mark.parametrize("rel", GUARDED_SCRIPTS)
def test_fixture_credentials_are_overridable(rel):
    """No fixture password/PIN constant in the guarded scripts is a bare literal any more."""
    assigned = _string_assignments(rel)
    bare = [n for n in assigned if n.isupper() and ("PASSWORD" in n or n.endswith("_PIN"))]
    assert bare == [], f"{rel}: bare credential literals {bare}"
