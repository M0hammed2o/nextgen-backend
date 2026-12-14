"""
Shared fixtures for all tests.

Patches SQLAlchemy's flag_modified so state_machine functions work
without a live database session.

Also sets required env vars before any imports so pydantic-settings
doesn't fail without a .env.backend file.
"""
import sys
import os
import uuid
from unittest.mock import MagicMock, patch

import pytest

# ── Ensure project root is importable ────────────────────────────────────────
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# ── BUG-0284: network guard + test-credential hygiene (must be imported before anything reads Settings) ─────
# pytest.ini loads tests/_netguard.py with `-p` and the root conftest.py with `pytest_plugins`; importing it here
# installs the guard even if both were disabled, and registering it below restores its hooks/fixture.
from tests import _netguard  # noqa: E402


def pytest_configure(config):
    if not config.pluginmanager.is_registered(_netguard):
        config.pluginmanager.register(_netguard, "netguard-enforced-by-conftest")


# ── Provide minimal env vars so pydantic-settings doesn't need .env.backend ──
# Most of these have defaults already, but setting them explicitly avoids any
# validation surprise from a missing file. ENVIRONMENT has NO default (see
# backend/app/core/config.py) — it MUST be set here or every test importing
# Settings/AdminSettings fails at collection time.
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost/nextgen")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("JWT_ADMIN_SECRET_KEY", "test-admin-secret-key-for-unit-tests")
os.environ.setdefault("META_VERIFY_TOKEN", "test-verify-token")
os.environ.setdefault("WHATSAPP_DEFAULT_ACCESS_TOKEN", "test-token")
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")


# ── BUG-0284: no test may reach the real LLM provider ──────────────────────────────────────────────────────────
# Before this, a bot test whose message fell through to the LLM built a real OpenAIProvider and tried to reach
# api.openai.com; the pipeline's "LLM_CALL_FAILED" fallback swallowed the connection error so the test still passed.
# The offline provider raises the same kind of failure (a connection error) without any network attempt, so the
# pipeline takes the identical fallback path. Tests that need a specific LLM reply still patch `get_llm_provider`
# (that patch wins); `live_llm`-marked tests (explicit double opt-in) get the real provider.
class OfflineLLMProvider:
    """Stands in for OpenAIProvider in tests: every call fails like an unreachable provider, offline."""

    async def complete(self, *args, **kwargs):
        raise ConnectionError("LLM unavailable in tests (offline provider, BUG-0284)")

    async def complete_with_history(self, *args, **kwargs):
        raise ConnectionError("LLM unavailable in tests (offline provider, BUG-0284)")


@pytest.fixture(autouse=True)
def _offline_llm_provider(request):
    if request.node.get_closest_marker(_netguard.LIVE_LLM_MARKER) and _netguard.live_llm_enabled(request.config):
        yield
        return
    import backend.app.llm.provider as provider_module
    saved = provider_module._provider_instance
    provider_module._provider_instance = OfflineLLMProvider()
    try:
        yield
    finally:
        provider_module._provider_instance = saved


# ── Silence flag_modified globally so unit tests don't need a real SA session ─
@pytest.fixture(autouse=True)
def _patch_flag_modified():
    with patch("backend.app.bot.state_machine.flag_modified"):
        yield


# ── Minimal ConversationSession mock ──────────────────────────────────────────
class FakeSession:
    """
    A plain-Python stand-in for ConversationSession.
    Supports attribute access exactly like the real model,
    without requiring a DB connection.
    """
    def __init__(self, state: str = "IDLE"):
        self.state = state
        self.context_json: dict = {}


@pytest.fixture
def session():
    return FakeSession()


@pytest.fixture
def building_cart_session():
    return FakeSession(state="BUILDING_CART")
