"""
Test-suite network guard (BUG-0284). Default-deny, always on, for EVERY pytest run of this repo.

What it does (full policy: docs/TEST_NETWORK_POLICY.md):

  1. Refuses every name lookup and every connection that is not loopback or explicitly allow-listed, at the socket
     layer BEFORE any DNS or TCP traffic: socket.getaddrinfo / gethostbyname*, socket.socket.connect / connect_ex /
     sendto, socket.create_connection, and the asyncio loop's create_connection / sock_connect (plus the Windows
     proactor's connect). httpx, aiohttp, requests, urllib and asyncpg/redis all bottom out in these.
  2. Records every refused attempt (host, port, test id, call site) and FAILS the test in teardown even when the
     application code swallowed the exception, and fails the session at the end for attempts made outside a test.
  3. Forces ENVIRONMENT=test and test/blank values for every provider credential, and aborts the session if the
     developer's shell or an .env file holds a value that looks like a real credential (the value is never printed).
  4. Keeps live-model tests behind an explicit double opt-in (marker `live_llm` AND NEXTGEN_ALLOW_LIVE_LLM=1).

Wiring (so a subset run cannot bypass it): pytest.ini `addopts = -p tests._netguard` loads this module as a plugin
for every invocation, and tests/conftest.py imports it, installs it and registers it again if `-p no:` removed it,
and aborts the session if the socket layer is not patched. Only `--noconftest` plus `-p no:tests._netguard` or
running outside this repo's rootdir avoids it; CI additionally asserts the guard banner (see the workflow).

Allow-list: loopback (127.0.0.0/8, ::1, localhost) always; anything else ONLY via TEST_NETWORK_ALLOW, a comma
separated list of `host`, `host:port` or `[v6]:port`. A non-loopback host in TEST_DATABASE_URL / TEST_REDIS_URL /
REDIS_URL / DATABASE_URL is never allowed implicitly.
"""
from __future__ import annotations

import asyncio
import asyncio.base_events
import base64
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_THIS_FILE = os.path.abspath(__file__)

LIVE_LLM_MARKER = "live_llm"
LIVE_LLM_ENV_FLAG = "NEXTGEN_ALLOW_LIVE_LLM"
LIVE_LLM_HOSTS = frozenset({"api.openai.com"})
ALLOW_ENV = "TEST_NETWORK_ALLOW"

# Every provider credential the application settings can load. Forced to these values for the whole session
# regardless of the developer's shell or any .env file (environment variables outrank env files in pydantic-settings).
# Values mirror the Settings defaults / tests/conftest.py defaults, so the suite behaves as it does in a clean CI box.
FORCED_TEST_ENV: dict[str, str] = {
    "ENVIRONMENT": "test",
    "JWT_SECRET_KEY": "test-secret-key-for-unit-tests",
    "JWT_ADMIN_SECRET_KEY": "test-admin-secret-key-for-unit-tests",
    "META_VERIFY_TOKEN": "test-verify-token",
    "META_APP_SECRET": "CHANGE-ME",
    "WHATSAPP_DEFAULT_ACCESS_TOKEN": "test-token",
    "CREDENTIALS_ENCRYPTION_KEY": "",
    "CREDENTIALS_ENCRYPTION_KEYS_OLD": "",
    "OPENAI_API_KEY": "",
    "STRIPE_SECRET_KEY": "",
    "STRIPE_WEBHOOK_SECRET": "",
    "PAYFAST_BILLING_MERCHANT_ID": "",
    "PAYFAST_BILLING_MERCHANT_KEY": "",
    "PAYFAST_BILLING_PASSPHRASE": "",
    "YOCO_SECRET_KEY": "",
    "YOCO_WEBHOOK_SECRET": "",
    "IKHOKA_APP_ID": "",
    "IKHOKA_APP_SECRET": "",
    "SUPABASE_SERVICE_KEY": "",
    "XERO_CLIENT_ID": "",
    "XERO_CLIENT_SECRET": "",
    "UBER_EATS_CLIENT_ID": "",
    "UBER_EATS_CLIENT_SECRET": "",
    "UBER_EATS_WEBHOOK_SIGNING_KEY": "",
    "UBER_EATS_WEBHOOK_SECONDARY_SIGNING_KEY": "",
    "UBER_EATS_SANDBOX_CLIENT_ID": "",
    "UBER_EATS_SANDBOX_CLIENT_SECRET": "",
    "UBER_EATS_SANDBOX_WEBHOOK_SIGNING_KEY": "",
    "UBER_EATS_SANDBOX_WEBHOOK_SECONDARY_SIGNING_KEY": "",
    "VAPID_PRIVATE_KEY": "",
    "VAPID_PUBLIC_KEY": "",
}
# Names checked for "looks like a real provider credential" even without a recognisable prefix.
_PROVIDER_NAMES = frozenset(FORCED_TEST_ENV) - {"ENVIRONMENT", "VAPID_PUBLIC_KEY", "UBER_EATS_CLIENT_ID",
                                                "UBER_EATS_SANDBOX_CLIENT_ID", "XERO_CLIENT_ID"}
_PLACEHOLDER_PREFIXES = ("test", "ci-", "ci_", "change-me", "changeme", "placeholder", "dummy", "fake", "example",
                         "your-", "your_", "xxx", "not-a-real", "unit-test", "mock")

_PLACEHOLDER_WORDS = ("placeholder", "change-me", "changeme", "dummy", "not-a-real", "do-not-use", "unit-test")

# (kind, regex) - matched against any env var value or env-file value, whatever its name.
_CRED_PATTERNS = (
    ("OpenAI-style API key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{32,}")),
    ("Meta/WhatsApp access token", re.compile(r"\bEAA[A-Za-z0-9]{40,}")),
    ("Supabase secret key", re.compile(r"\bsb_secret_[A-Za-z0-9_\-]{20,}")),
    ("Supabase access token", re.compile(r"\bsbp_[0-9a-f]{40}\b")),
    ("Stripe secret/restricted key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("Stripe webhook secret", re.compile(r"\bwhsec_[A-Za-z0-9]{24,}")),
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.(eyJ[A-Za-z0-9_\-]{8,})\.[A-Za-z0-9_\-]{8,}")

_LOOPBACK_NAMES = frozenset({"", "localhost", "ip6-localhost"})
_state = {
    "installed": False,
    "nodeid": None,
    "extra_allowed_names": frozenset(),  # per-test (live_llm opt-in)
    "live_selected": False,
}
_attempts: list[dict] = []
_reported_through = [0]
_dynamic_ips: set[str] = set()
_lock = threading.Lock()
_orig: dict[str, object] = {}


class NetworkBlockedError(OSError):
    """Raised at the call site of a refused outbound connection / lookup."""


# --------------------------------------------------------------------------------------------------------------
# allow-list
# --------------------------------------------------------------------------------------------------------------
def _parse_allow(raw: str) -> list[tuple[str, int | None]]:
    out: list[tuple[str, int | None]] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        host, port = part, None
        if part.startswith("["):  # [v6]:port
            h, _, rest = part[1:].partition("]")
            host, port = h, (int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else None)
        elif part.count(":") == 1:
            h, _, p = part.partition(":")
            host, port = h, (int(p) if p.isdigit() else None)
        out.append((host.lower(), port))
    return out


def _allow_entries() -> list[tuple[str, int | None]]:
    return _parse_allow(os.environ.get(ALLOW_ENV, ""))


def _norm(host) -> str:
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "ignore")
    h = str(host).strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h.split("%", 1)[0]


def _is_loopback_ip(h: str) -> bool:
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _is_ip(h: str) -> bool:
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def is_allowed(host, port=None) -> bool:
    """Policy decision for one host (name or IP literal) and optional port. Pure; exposed for the regression tests."""
    if host is None:
        return True
    h = _norm(host)
    if h in _LOOPBACK_NAMES or h.endswith(".localhost") or _is_loopback_ip(h):
        return True
    if h in _dynamic_ips:
        return True
    if h in _state["extra_allowed_names"]:
        return True
    for ah, ap in _allow_entries():
        if ah == h and (ap is None or port is None or ap == port):
            return True
    return False


# --------------------------------------------------------------------------------------------------------------
# recording / raising
# --------------------------------------------------------------------------------------------------------------
def _is_library_frame(filename: str) -> bool:
    fn = os.path.abspath(filename)
    if "site-packages" in fn or fn.startswith("<"):
        return True
    return any(fn.startswith(os.path.abspath(p) + os.sep) for p in {sys.base_prefix, sys.prefix, sys.base_exec_prefix}
               if p and os.path.join(p, "Lib") in fn or os.path.join(p, "lib") in fn)


def _callsite() -> str:
    """Innermost two non-library frames (application / test code) of the attempting call chain."""
    frames = [f for f in traceback.extract_stack()[:-1] if os.path.abspath(f.filename) != _THIS_FILE]
    own = [f for f in frames if not _is_library_frame(f.filename)]
    pick = (own or frames)[-2:]

    def label(f):
        fn = os.path.abspath(f.filename)
        rel = os.path.relpath(fn, PROJECT_ROOT) if fn.startswith(PROJECT_ROOT + os.sep) else os.path.basename(fn)
        return f"{rel}:{f.lineno}:{f.name}"

    return " <- ".join(label(f) for f in reversed(pick)) or "<unknown>"


def _block(what: str, host, port=None):
    entry = {
        "what": what, "host": _norm(host), "port": port, "test": _state["nodeid"], "site": _callsite(),
        "pid": os.getpid(), "time": time.strftime("%H:%M:%S"),
    }
    with _lock:
        _attempts.append(entry)
    log = os.environ.get("NETGUARD_LOG")
    if log:
        try:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"{entry['time']} BLOCKED {what} host={entry['host']!r} port={port!r} pid={entry['pid']} "
                         f"test={entry['test']} site={entry['site']}\n")
        except Exception:
            pass
    raise NetworkBlockedError(
        f"test network guard: outbound network access to {entry['host']!r}:{port!r} blocked ({what}). Tests must "
        f"mock external services (see docs/TEST_NETWORK_POLICY.md)."
    )


def attempts() -> list[dict]:
    return list(_attempts)


def pop_attempts() -> list[dict]:
    """Return and clear the recorded attempts. The guard's own regression tests call this after asserting the block,
    so that a DELIBERATE attempt does not fail their own teardown. Ordinary tests must never call it."""
    with _lock:
        out = list(_attempts)
        del _attempts[:]
        _reported_through[0] = 0
    return out


def is_active() -> bool:
    return bool(_state["installed"]) and getattr(socket.getaddrinfo, "_netguard", False) \
        and getattr(socket.socket.connect, "_netguard", False)


# --------------------------------------------------------------------------------------------------------------
# patches
# --------------------------------------------------------------------------------------------------------------
def _addr_hp(address):
    if isinstance(address, tuple) and address:
        return address[0], (address[1] if len(address) > 1 else None)
    return None, None  # AF_UNIX path, bytes etc.


def _mark(fn):
    fn._netguard = True
    return fn


def install() -> None:
    """Idempotent. Patches the socket layer for the whole process."""
    if _state["installed"]:
        return
    _orig["getaddrinfo"] = socket.getaddrinfo
    _orig["gethostbyname"] = socket.gethostbyname
    _orig["gethostbyname_ex"] = socket.gethostbyname_ex
    _orig["gethostbyaddr"] = socket.gethostbyaddr
    _orig["connect"] = socket.socket.connect
    _orig["connect_ex"] = socket.socket.connect_ex
    _orig["sendto"] = socket.socket.sendto
    _orig["create_connection"] = socket.create_connection

    @_mark
    def getaddrinfo(host, port, *a, **kw):
        if host is not None and not is_allowed(host, port if isinstance(port, int) else None):
            _block("getaddrinfo", host, port)
        res = _orig["getaddrinfo"](host, port, *a, **kw)
        if host is not None and not _is_loopback_ip(_norm(host)) and not _is_ip(_norm(host)):
            # an explicitly allowed NAME: remember the addresses it resolved to so the later connect() is allowed
            for r in res:
                _dynamic_ips.add(_norm(r[4][0]))
        return res

    @_mark
    def gethostbyname(host):
        if not is_allowed(host):
            _block("gethostbyname", host)
        return _orig["gethostbyname"](host)

    @_mark
    def gethostbyname_ex(host):
        if not is_allowed(host):
            _block("gethostbyname_ex", host)
        return _orig["gethostbyname_ex"](host)

    @_mark
    def gethostbyaddr(host):
        if not is_allowed(host):
            _block("gethostbyaddr", host)
        return _orig["gethostbyaddr"](host)

    @_mark
    def connect(self, address):
        h, p = _addr_hp(address)
        if h is not None and not is_allowed(h, p):
            _block("socket.connect", h, p)
        return _orig["connect"](self, address)

    @_mark
    def connect_ex(self, address):
        h, p = _addr_hp(address)
        if h is not None and not is_allowed(h, p):
            _block("socket.connect_ex", h, p)
        return _orig["connect_ex"](self, address)

    @_mark
    def sendto(self, data, *args):
        address = args[-1] if args else None
        h, p = _addr_hp(address)
        if h is not None and not is_allowed(h, p):
            _block("socket.sendto", h, p)
        return _orig["sendto"](self, data, *args)

    @_mark
    def create_connection(address, *a, **kw):
        h, p = _addr_hp(address)
        if h is not None and not is_allowed(h, p):
            _block("socket.create_connection", h, p)
        return _orig["create_connection"](address, *a, **kw)

    socket.getaddrinfo = getaddrinfo
    socket.gethostbyname = gethostbyname
    socket.gethostbyname_ex = gethostbyname_ex
    socket.gethostbyaddr = gethostbyaddr
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.socket.sendto = sendto
    socket.create_connection = create_connection

    # asyncio: every loop class that defines its own create_connection / sock_connect gets wrapped
    loop_classes = [asyncio.base_events.BaseEventLoop]
    try:
        import asyncio.selector_events as _se
        loop_classes.append(_se.BaseSelectorEventLoop)
    except Exception:  # pragma: no cover
        pass
    try:
        import asyncio.proactor_events as _pe
        loop_classes.append(_pe.BaseProactorEventLoop)
    except Exception:  # pragma: no cover
        pass
    orig_loop_gai = asyncio.base_events.BaseEventLoop.getaddrinfo

    async def loop_getaddrinfo(self, host, port, *a, **kw):
        if host is not None and not is_allowed(host, port if isinstance(port, int) else None):
            _block("loop.getaddrinfo", host, port)
        return await orig_loop_gai(self, host, port, *a, **kw)

    loop_getaddrinfo._netguard = True
    asyncio.base_events.BaseEventLoop.getaddrinfo = loop_getaddrinfo
    for cls in loop_classes:
        if "create_connection" in cls.__dict__:
            _wrap_loop_create_connection(cls)
        if "sock_connect" in cls.__dict__:
            _wrap_loop_sock_connect(cls)
    try:  # Windows proactor: ConnectEx bypasses socket.connect entirely
        import asyncio.windows_events as _we
        _wrap_proactor_connect(_we.IocpProactor)
    except Exception:
        pass
    _guard_pycares()
    _state["installed"] = True


def _guard_pycares() -> None:
    """aiodns/pycares (a c-ares resolver aiohttp picks up automatically when installed) sends DNS queries from C
    and never touches socket.getaddrinfo; refuse to create a resolver channel at all."""
    try:
        import pycares
    except Exception:
        return
    orig_init = pycares.Channel.__init__

    def __init__(self, *a, **kw):
        _block("pycares.Channel (c-ares DNS)", "<dns>", 53)

    __init__._netguard = True
    try:
        pycares.Channel.__init__ = __init__
    except Exception:  # pragma: no cover - extension type that cannot be patched
        pass
    _orig["pycares_init"] = orig_init


def _wrap_loop_create_connection(cls):
    orig = cls.__dict__["create_connection"]

    async def create_connection(self, protocol_factory, host=None, port=None, *a, **kw):
        if host is not None and not is_allowed(host, port if isinstance(port, int) else None):
            _block("loop.create_connection", host, port)
        return await orig(self, protocol_factory, host, port, *a, **kw)

    create_connection._netguard = True
    cls.create_connection = create_connection


def _wrap_loop_sock_connect(cls):
    orig = cls.__dict__["sock_connect"]

    async def sock_connect(self, sock, address):
        h, p = _addr_hp(address)
        if h is not None and not is_allowed(h, p):
            _block("loop.sock_connect", h, p)
        return await orig(self, sock, address)

    sock_connect._netguard = True
    cls.sock_connect = sock_connect


def _wrap_proactor_connect(cls):
    orig = cls.__dict__.get("connect")
    if orig is None:
        return

    def connect(self, conn, address):
        h, p = _addr_hp(address)
        if h is not None and not is_allowed(h, p):
            _block("proactor.connect", h, p)
        return orig(self, conn, address)

    connect._netguard = True
    cls.connect = connect


# --------------------------------------------------------------------------------------------------------------
# credential hygiene
# --------------------------------------------------------------------------------------------------------------
def _looks_like_placeholder(value: str) -> bool:
    v = value.strip().lower()
    return (not v) or v.startswith(_PLACEHOLDER_PREFIXES) or any(w in v for w in _PLACEHOLDER_WORDS)


def _jwt_is_service_role(value: str) -> bool:
    for m in _JWT_RE.finditer(value):
        seg = m.group(1)
        try:
            payload = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
        except Exception:
            continue
        if isinstance(payload, dict) and payload.get("role") == "service_role":
            return True
    return False


def classify_secret(name: str, value: str) -> str | None:
    """Return a kind label if (name, value) looks like a real credential, else None. Never returns the value."""
    if not value:
        return None
    for kind, rx in _CRED_PATTERNS:
        if rx.search(value):
            return kind
    if _jwt_is_service_role(value):
        return "Supabase service_role JWT"
    if name.upper() in _PROVIDER_NAMES and len(value.strip()) >= 16 and not _looks_like_placeholder(value):
        return "provider credential (non-placeholder value)"
    return None


def _env_file_candidates() -> list[str]:
    dirs = {os.getcwd(), PROJECT_ROOT}
    found = []
    for d in sorted(dirs):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in sorted(names):
            if (n == ".env" or n.startswith(".env.")) and not n.endswith((".example", ".sample", ".template")):
                p = os.path.join(d, n)
                if os.path.isfile(p):
                    found.append(p)
    return found


def _iter_env_file(path: str):
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, _, v = s.partition("=")
                k = k.strip()
                if k.lower().startswith("export "):
                    k = k[7:].strip()
                yield k, v.strip().strip("'\"")
    except OSError:
        return


def find_real_credentials(environ=None, env_files=None) -> list[str]:
    """Locations (variable NAME / file path only, never values) holding something that looks like a real credential."""
    environ = os.environ if environ is None else environ
    live_ok = os.environ.get(LIVE_LLM_ENV_FLAG) == "1"
    hits: list[str] = []
    for k, v in environ.items():
        if live_ok and k == "OPENAI_API_KEY":
            continue
        kind = classify_secret(k, v)
        if kind:
            hits.append(f"environment variable {k} ({kind})")
    for path in (_env_file_candidates() if env_files is None else env_files):
        for k, v in _iter_env_file(path):
            if live_ok and k == "OPENAI_API_KEY":
                continue
            kind = classify_secret(k, v)
            if kind:
                hits.append(f"{path} variable {k} ({kind})")
    for var in ("DATABASE_URL", "REDIS_URL", "TEST_DATABASE_URL", "TEST_REDIS_URL"):
        url = environ.get(var)
        if not url:
            continue
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = "<unparseable>"
        if host and not is_allowed(host):
            hits.append(f"environment variable {var} points at non-loopback host {host!r} (not in {ALLOW_ENV})")
    return hits


def apply_test_environment() -> None:
    """Force the test environment. Runs at import time, before any Settings object can be built."""
    for k, v in FORCED_TEST_ENV.items():
        if k == "OPENAI_API_KEY" and os.environ.get(LIVE_LLM_ENV_FLAG) == "1":
            continue  # kept ONLY so live_llm-marked tests can authenticate; blanked again in configure if unused
        os.environ[k] = v
    os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost/nextgen")
    os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
    os.environ.setdefault("RATE_LIMIT_ENABLED", "false")


# The scan must see the developer's ORIGINAL environment, so it is computed before apply_test_environment().
_CREDENTIAL_HITS = find_real_credentials()
install()
apply_test_environment()


# --------------------------------------------------------------------------------------------------------------
# pytest plugin hooks
# --------------------------------------------------------------------------------------------------------------
def _live_selected(config) -> bool:
    expr = (config.getoption("markexpr", default="") or "")
    return LIVE_LLM_MARKER in expr and f"not {LIVE_LLM_MARKER}" not in expr


def live_llm_enabled(config) -> bool:
    return os.environ.get(LIVE_LLM_ENV_FLAG) == "1" and _live_selected(config)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        f"{LIVE_LLM_MARKER}: calls the real LLM provider. Skipped unless run with -m {LIVE_LLM_MARKER} AND "
        f"{LIVE_LLM_ENV_FLAG}=1 (see docs/TEST_NETWORK_POLICY.md).",
    )
    if _CREDENTIAL_HITS:
        raise pytest.UsageError(
            "test network guard: a value that looks like a REAL credential is present, so the test session refuses "
            "to start (values are never printed):\n  - " + "\n  - ".join(_CREDENTIAL_HITS)
            + "\nRemove it from the shell / move the env file away; tests run with blank or placeholder credentials."
        )
    if os.environ.get(LIVE_LLM_ENV_FLAG) == "1" and not live_llm_enabled(config):
        os.environ["OPENAI_API_KEY"] = ""  # flag alone is not enough: -m live_llm is required too
    _state["live_selected"] = live_llm_enabled(config)


def pytest_report_header(config):
    allow = ",".join(f"{h}:{p}" if p else h for h, p in _allow_entries()) or "none"
    return (f"netguard ACTIVE: loopback only, extra allow-list={allow}, "
            f"live_llm={'ENABLED' if _state['live_selected'] else 'off'}")


def pytest_sessionstart(session):
    if not is_active():
        raise pytest.UsageError("test network guard is not installed; refusing to run tests unguarded")


def pytest_collection_modifyitems(config, items):
    if _state["live_selected"]:
        return
    skip = pytest.mark.skip(
        reason=f"live LLM test: needs -m {LIVE_LLM_MARKER} AND {LIVE_LLM_ENV_FLAG}=1 (docs/TEST_NETWORK_POLICY.md)"
    )
    for item in items:
        if LIVE_LLM_MARKER in item.keywords:
            item.add_marker(skip)


def pytest_runtest_setup(item):
    _state["nodeid"] = item.nodeid
    if _state["live_selected"] and item.get_closest_marker(LIVE_LLM_MARKER):
        _state["extra_allowed_names"] = LIVE_LLM_HOSTS
    else:
        _state["extra_allowed_names"] = frozenset()


def _format(entries) -> str:
    return "\n".join(
        f"  - {e['what']} to {e['host']!r}:{e['port']!r} at {e['site']}" for e in entries
    )


@pytest.fixture(autouse=True)
def _netguard_teardown_check(request):
    """Fail the test (ERROR at teardown) if anything tried to leave the machine, even if the app swallowed it."""
    with _lock:
        start = len(_attempts)
    yield
    with _lock:
        new = _attempts[start:]
        _reported_through[0] = max(_reported_through[0], len(_attempts))
    if new:
        pytest.fail(
            f"EXTERNAL NETWORK ATTEMPT during {request.node.nodeid} (BUG-0284 guard). Tests must mock external "
            f"services; the application code may have swallowed the error, but the attempt is a failure:\n"
            + _format(new),
            pytrace=False,
        )


def pytest_sessionfinish(session, exitstatus):
    unreported = _attempts[_reported_through[0]:]
    if unreported:
        session.exitstatus = 1
        sys.stderr.write("\nnetguard: external network attempts outside any test teardown (collection/import/"
                         "background thread):\n" + _format(unreported) + "\n")


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_line(f"netguard: {len(_attempts)} external network attempt(s) recorded this session")
