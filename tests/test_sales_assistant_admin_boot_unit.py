"""Review L8: admin_api refuses to boot a staging/production deployment that enables Mia without its keys, and only then."""
from __future__ import annotations

import pytest

import admin_api.app.main as admin_main
from backend.app.core.config import get_settings


@pytest.fixture
def prod(monkeypatch):
    s = get_settings()
    seed = lambda x: (x * 40)[:64]  # noqa: E731
    for k, v in {
        "ENVIRONMENT": "production",
        "DATABASE_URL": "postgresql+asyncpg://nextgen:realpassword@db.prod.internal:5432/nextgen",
        "REDIS_URL": "redis://:realpassword@redis.prod.internal:6379/0",
        "JWT_SECRET_KEY": seed("a1"), "JWT_ADMIN_SECRET_KEY": seed("b2"), "CREDENTIALS_ENCRYPTION_KEY": seed("c3"),
        "SQL_ECHO_ENABLED": False, "SALES_ASSISTANT_ENABLED": False, "SALES_LOOKUP_HMAC_KEY": "",
    }.items():
        monkeypatch.setattr(s, k, v)
    return s


def test_other_deployments_still_boot_without_the_sales_keys(prod, monkeypatch):
    monkeypatch.setattr(prod, "CREDENTIALS_ENCRYPTION_KEY", "")
    admin_main._validate_production_secrets()


def test_enabling_mia_requires_both_keys(prod, monkeypatch):
    monkeypatch.setattr(prod, "SALES_ASSISTANT_ENABLED", True)
    monkeypatch.setattr(prod, "CREDENTIALS_ENCRYPTION_KEY", "")
    with pytest.raises(RuntimeError) as e:
        admin_main._validate_production_secrets()
    assert "CREDENTIALS_ENCRYPTION_KEY" in str(e.value) and "SALES_LOOKUP_HMAC_KEY" in str(e.value)
    monkeypatch.setattr(prod, "CREDENTIALS_ENCRYPTION_KEY", "c" * 44)
    monkeypatch.setattr(prod, "SALES_LOOKUP_HMAC_KEY", "short")
    with pytest.raises(RuntimeError) as e:
        admin_main._validate_production_secrets()
    assert "SALES_LOOKUP_HMAC_KEY" in str(e.value) and "CREDENTIALS_ENCRYPTION_KEY" not in str(e.value)
    monkeypatch.setattr(prod, "SALES_LOOKUP_HMAC_KEY", "k" * 40)
    admin_main._validate_production_secrets()


def test_development_is_never_blocked(prod, monkeypatch):
    monkeypatch.setattr(prod, "ENVIRONMENT", "development")
    monkeypatch.setattr(prod, "SALES_ASSISTANT_ENABLED", True)
    admin_main._validate_production_secrets()
