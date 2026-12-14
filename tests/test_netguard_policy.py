"""
Regression tests for the test-suite network guard (BUG-0284, tests/_netguard.py, docs/TEST_NETWORK_POLICY.md).

Everything here is local: the "external" targets are reserved/invalid addresses the guard must refuse BEFORE any
packet or DNS query leaves the machine, and a loopback listener started by the test itself.
"""
import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import textwrap

import httpx
import pytest

from tests import _netguard as ng

PROJECT_ROOT = ng.PROJECT_ROOT
PUBLIC_IP = "93.184.216.34"  # a literal public address: refused before any packet is sent


@pytest.fixture
def expect_block():
    """Run the body, then assert + clear the recorded attempts so the guard's own teardown check stays green."""
    yield
    got = ng.pop_attempts()
    assert got, "guard recorded nothing: the connection was not intercepted"


def test_guard_is_installed_for_this_run():
    assert ng.is_active()


def test_dns_name_lookup_is_refused_before_dns(expect_block):
    with pytest.raises(ng.NetworkBlockedError):
        socket.getaddrinfo("api.openai.com", 443)
    with pytest.raises(ng.NetworkBlockedError):
        socket.gethostbyname("graph.facebook.com")


def test_literal_public_ip_socket_connect_is_refused(expect_block):
    s = socket.socket()
    try:
        with pytest.raises(ng.NetworkBlockedError):
            s.connect((PUBLIC_IP, 443))
        with pytest.raises(ng.NetworkBlockedError):
            s.connect_ex((PUBLIC_IP, 443))
    finally:
        s.close()
    with pytest.raises(ng.NetworkBlockedError):
        socket.create_connection((PUBLIC_IP, 443), timeout=1)


def test_udp_sendto_public_ip_is_refused(expect_block):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(ng.NetworkBlockedError):
            s.sendto(b"x", (PUBLIC_IP, 53))
    finally:
        s.close()


async def test_asyncio_create_connection_and_sock_connect_are_refused(expect_block):
    loop = asyncio.get_running_loop()
    with pytest.raises(ng.NetworkBlockedError):
        await loop.create_connection(asyncio.Protocol, "graph.facebook.com", 443)
    with pytest.raises(ng.NetworkBlockedError):
        await loop.create_connection(asyncio.Protocol, PUBLIC_IP, 443)
    s = socket.socket()
    s.setblocking(False)
    try:
        with pytest.raises(ng.NetworkBlockedError):
            await loop.sock_connect(s, (PUBLIC_IP, 443))
    finally:
        s.close()
    with pytest.raises(ng.NetworkBlockedError):
        await asyncio.open_connection(PUBLIC_IP, 443)


async def test_httpx_async_by_name_and_by_ip_is_refused(expect_block):
    async with httpx.AsyncClient(timeout=2) as c:
        with pytest.raises(Exception) as e1:
            await c.get("https://api.openai.com/v1/models")
        with pytest.raises(Exception) as e2:
            await c.get(f"http://{PUBLIC_IP}/")
    # httpx wraps the OSError ('All connection attempts failed'); the recorded attempts (expect_block) are the proof.
    hosts = {x['host'] for x in ng.attempts()}
    assert {'api.openai.com', PUBLIC_IP} <= hosts


def test_httpx_sync_urllib_requests_are_refused(expect_block):
    with pytest.raises(Exception):
        httpx.get("https://graph.facebook.com/v20.0/me", timeout=2)
    import urllib.request
    with pytest.raises(Exception):
        urllib.request.urlopen("http://example.com/", timeout=2)
    try:
        import requests
    except ImportError:  # pragma: no cover
        return
    with pytest.raises(Exception):
        requests.get("https://example.com/", timeout=2)


async def test_aiohttp_is_refused(expect_block):
    aiohttp = pytest.importorskip("aiohttp")
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())) as s:
        with pytest.raises(Exception):
            await s.get("https://example.com/", timeout=aiohttp.ClientTimeout(total=2))
        with pytest.raises(Exception):
            await s.get(f"http://{PUBLIC_IP}/", timeout=aiohttp.ClientTimeout(total=2))


def test_c_ares_resolver_cannot_bypass_the_guard(expect_block):
    pycares = pytest.importorskip("pycares")
    with pytest.raises(ng.NetworkBlockedError):
        pycares.Channel()


def test_loopback_is_allowed():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    try:
        c = socket.create_connection(("127.0.0.1", port), timeout=2)
        c.close()
        c2 = socket.socket()
        assert c2.connect_ex(("127.0.0.1", port)) == 0
        c2.close()
        socket.getaddrinfo("localhost", port)
    finally:
        srv.close()


async def test_asyncio_loopback_allowed():
    async def handle(r, w):
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.close()
    server.close()
    await server.wait_closed()


async def test_in_process_transports_keep_working():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        assert (await c.get("/")).text == "ok"
    mock = httpx.MockTransport(lambda request: httpx.Response(200, json={"hi": 1}))
    async with httpx.AsyncClient(transport=mock) as c:
        assert (await c.get("https://api.openai.com/v1/x")).json() == {"hi": 1}


def test_allow_list_is_explicit_and_port_aware(monkeypatch):
    assert not ng.is_allowed("db.internal.example")
    assert not ng.is_allowed("10.1.2.3", 5432)
    monkeypatch.setenv("TEST_NETWORK_ALLOW", "db.internal.example:5432, 10.1.2.3 ,[2001:db8::1]:6379")
    assert ng.is_allowed("db.internal.example", 5432)
    assert not ng.is_allowed("db.internal.example", 22)
    assert ng.is_allowed("10.1.2.3", 1) and ng.is_allowed("2001:db8::1", 6379)
    assert not ng.is_allowed("2001:db8::1", 6380)
    assert not ng.is_allowed("api.openai.com", 443)  # never implicit


def test_datastore_url_with_non_loopback_host_is_not_allowed_implicitly():
    env = {"TEST_DATABASE_URL": "postgresql+asyncpg://u:p@db.prod.example:5432/x", "REDIS_URL": "redis://127.0.0.1:6379/1"}
    hits = ng.find_real_credentials(environ=env, env_files=[])
    assert len(hits) == 1 and "TEST_DATABASE_URL" in hits[0] and "p@" not in hits[0]


def _fake_openai():
    return "sk-" + "Ab1Cd2Ef3Gh4" * 4


def _fake_meta():
    return "EA" + "A" + "Zx9Yw8" * 10


def _fake_service_role_jwt():
    seg = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'HS256'})}.{seg({'role': 'service_role', 'iss': 'x'})}.{'s' * 20}"


@pytest.mark.parametrize("name,value,kind", [
    ("OPENAI_API_KEY", _fake_openai(), "OpenAI"),
    ("ANYTHING", _fake_openai(), "OpenAI"),
    ("WHATSAPP_DEFAULT_ACCESS_TOKEN", _fake_meta(), "Meta"),
    ("SUPABASE_SERVICE_KEY", "sb_secret_" + "q1w2e3r4t5" * 3, "Supabase"),
    ("SUPABASE_SERVICE_KEY", _fake_service_role_jwt(), "service_role"),
    ("STRIPE_SECRET_KEY", "sk_" + "live_" + "a1B2c3D4e5F6g7H8", "Stripe"),
    ("XERO_CLIENT_SECRET", "q" * 3 + "Z9x8W7v6U5t4S3r2", "provider credential"),
])
def test_credential_detector_flags_realistic_values_without_returning_them(name, value, kind):
    got = ng.classify_secret(name, value)
    assert got and kind in got and value not in got


@pytest.mark.parametrize("name,value", [
    ("OPENAI_API_KEY", ""), ("OPENAI_API_KEY", "ci-key"), ("WHATSAPP_DEFAULT_ACCESS_TOKEN", "test-token"),
    ("META_APP_SECRET", "CHANGE-ME"), ("STRIPE_SECRET_KEY", "sk_test_placeholder"), ("PATH", "/usr/bin"),
])
def test_credential_detector_ignores_placeholders(name, value):
    assert ng.classify_secret(name, value) is None


# ---- whole-session behaviour, in a child pytest so the real pytest.ini wiring is what is exercised --------------
def _child_env(extra=None):
    env = {k: v for k, v in os.environ.items()
           if not any(t in k.upper() for t in ("OPENAI", "META_", "WHATSAPP", "STRIPE", "SUPABASE", "NEXTGEN_ALLOW"))
           and k not in ("TEST_NETWORK_ALLOW", "NETGUARD_LOG", "ENVIRONMENT")}
    env["PYTHONPATH"] = PROJECT_ROOT
    env.update(extra or {})
    return env


def _run_child(tmp_path, src, extra_env=None, args=(), cwd=None):
    f = tmp_path / "test_child.py"
    f.write_text(textwrap.dedent(src))
    cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-c", os.path.join(PROJECT_ROOT, "pytest.ini"),
           f"--rootdir={PROJECT_ROOT}", str(f), "-q", "--tb=short", *args]
    return subprocess.run(cmd, cwd=cwd or PROJECT_ROOT, env=_child_env(extra_env), capture_output=True, text=True,
                          timeout=180)


SWALLOWED = """
    import httpx

    async def test_app_swallows_the_error():
        try:
            async with httpx.AsyncClient(timeout=2) as c:
                await c.post("https://api.openai.com/v1/chat/completions", json={})
        except Exception:
            pass  # exactly what the application code did (BUG-0284)
"""


def test_attempt_fails_the_test_even_when_the_app_swallows_it(tmp_path):
    r = _run_child(tmp_path, SWALLOWED)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "EXTERNAL NETWORK ATTEMPT" in out and "api.openai.com" in out and "test_child.py" in out, out


def test_guard_cannot_be_dropped_by_disabling_the_plugin_flag_for_a_run_under_tests_dir(tmp_path):
    # tests/conftest.py re-registers the guard when `-p no:tests._netguard` is given.
    sub = os.path.join(PROJECT_ROOT, "tests", "_netguard_child_probe.py")
    try:
        with open(sub, "w") as fh:
            fh.write("import socket\n\ndef test_probe():\n    try:\n        socket.getaddrinfo('api.openai.com', 443)\n"
                     "    except OSError:\n        pass\n")
        cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:tests._netguard", sub, "-q"]
        r = subprocess.run(cmd, cwd=PROJECT_ROOT, env=_child_env(), capture_output=True, text=True, timeout=180)
    finally:
        os.remove(sub)
    assert r.returncode != 0 and "EXTERNAL NETWORK ATTEMPT" in r.stdout + r.stderr, r.stdout + r.stderr


LIVE = """
    import pytest
    from tests import _netguard as ng

    @pytest.mark.live_llm
    def test_live():
        assert ng.is_allowed("api.openai.com", 443)
        assert not ng.is_allowed("graph.facebook.com", 443)

    def test_ordinary():
        assert not ng.is_allowed("api.openai.com", 443)
"""


def test_live_llm_is_off_by_default_and_needs_both_switches(tmp_path):
    r = _run_child(tmp_path, LIVE)
    assert r.returncode == 0 and "1 passed, 1 skipped" in r.stdout, r.stdout + r.stderr
    r = _run_child(tmp_path, LIVE, args=("-m", "live_llm"))  # marker without the env flag
    assert "1 skipped" in r.stdout and "passed" not in r.stdout.split("\n")[-2], r.stdout + r.stderr
    r = _run_child(tmp_path, LIVE, extra_env={"NEXTGEN_ALLOW_LIVE_LLM": "1"})  # env flag without the marker
    assert "1 passed, 1 skipped" in r.stdout, r.stdout + r.stderr
    r = _run_child(tmp_path, LIVE, extra_env={"NEXTGEN_ALLOW_LIVE_LLM": "1"}, args=("-m", "live_llm"))
    assert r.returncode == 0 and "1 passed" in r.stdout and "skipped" not in r.stdout, r.stdout + r.stderr


def test_session_refuses_to_start_with_a_realistic_key_and_never_prints_it(tmp_path):
    key = _fake_openai()
    r = _run_child(tmp_path, "def test_x():\n    pass\n", extra_env={"OPENAI_API_KEY": key})
    out = r.stdout + r.stderr
    assert r.returncode != 0 and "REAL credential" in out and "OPENAI_API_KEY" in out, out
    assert key not in out and key[3:15] not in out


def test_session_refuses_to_start_with_a_realistic_key_in_an_env_file(tmp_path):
    key = _fake_meta()
    (tmp_path / ".env.backend").write_text(f"WHATSAPP_DEFAULT_ACCESS_TOKEN={key}\n")
    r = _run_child(tmp_path, "def test_x():\n    pass\n", cwd=str(tmp_path))
    out = r.stdout + r.stderr
    assert r.returncode != 0 and "REAL credential" in out and ".env.backend" in out, out
    assert key not in out


def test_environment_and_provider_keys_are_forced_for_the_session(tmp_path):
    src = """
        import os
        def test_forced():
            assert os.environ["ENVIRONMENT"] == "test"
            from backend.app.core.config import get_settings
            s = get_settings()
            assert s.OPENAI_API_KEY == "" and s.STRIPE_SECRET_KEY == "" and s.SUPABASE_SERVICE_KEY == ""
    """
    r = _run_child(tmp_path, src, extra_env={"ENVIRONMENT": "production", "STRIPE_SECRET_KEY": "sk_test_placeholder"})
    assert r.returncode == 0, r.stdout + r.stderr
