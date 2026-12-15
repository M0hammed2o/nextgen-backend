"""Live research fetcher against a local HTTP server (security review F2/F3). Address resolution is stubbed to the
loopback server ONLY inside these tests; production resolution refuses loopback (asserted below)."""
from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from admin_api.app.sales import research

SEEN_HOSTS: list[str] = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        SEEN_HOSTS.append(self.headers.get("Host", ""))
        if self.path == "/robots.txt":
            body = b"User-agent: *\nDisallow: /private\n"
        elif self.path == "/big":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>Big</title>" + b"x" * 3_000_000)
            return
        elif self.path == "/to-internal":
            self.send_response(302)
            self.send_header("Location", "http://internal.example/secret")
            self.end_headers()
            return
        else:
            body = b"<title>Acme Gym</title><p>fitness in Durban, info@acme.co.za</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    async def fake_resolve(host):
        if host == "internal.example":
            raise research.ResearchError("URL_NOT_ALLOWED", "Only public http(s) websites can be researched")
        return "127.0.0.1"
    monkeypatch.setattr(research, "_resolve_public", fake_resolve)
    monkeypatch.setattr(research, "ALLOWED_PORTS", research.ALLOWED_PORTS | {srv.server_address[1]})   # the local test server only
    SEEN_HOSTS.clear()
    yield srv.server_address[1]
    srv.shutdown()


async def test_connects_to_the_vetted_address_with_the_real_host_header(server):
    page = await research.PublicWebsiteSource().fetch(f"http://acme.example:{server}/")
    assert page.error is None and page.title == "Acme Gym"
    assert all(h == f"acme.example:{server}" for h in SEEN_HOSTS)      # pinned IP, original Host


async def test_body_is_capped_while_streaming(server):
    page = await research.PublicWebsiteSource().fetch(f"http://acme.example:{server}/big")
    assert page.error is None and len(page.text) <= research.MAX_BYTES


async def test_robots_disallow_is_honoured(server):
    page = await research.PublicWebsiteSource().fetch(f"http://acme.example:{server}/private/page")
    assert page.error == "disallowed by robots.txt"


async def test_redirect_to_a_non_public_host_is_refused(server):
    with pytest.raises(research.ResearchError):
        await research.PublicWebsiteSource().fetch(f"http://acme.example:{server}/to-internal")


async def test_real_resolution_refuses_loopback_cgnat_and_metadata():
    for host in ("127.0.0.1", "100.64.0.1", "169.254.169.254", "::1", "10.1.2.3"):
        with pytest.raises(research.ResearchError):
            await research._resolve_public(host)


async def test_non_standard_ports_are_refused():
    for url in ("http://acme.example:8080/", "https://acme.example:5432/", "http://acme.example:22/"):
        with pytest.raises(research.ResearchError) as e:
            await research.PublicWebsiteSource().fetch(url)
        assert e.value.code == "URL_NOT_ALLOWED"


def test_fossgis_overpass_hosts_are_refused_in_any_spelling():
    for url in ("https://overpass-api.de./api/interpreter", "https://OVERPASS-API.DE/api/interpreter",
                "https://lz4.overpass-api.de/api/interpreter", "https://x.z.overpass-api.de/api/interpreter"):
        with pytest.raises(research.ResearchError) as e:
            research.OsmDiscoverySource(overpass_url=url)
        assert e.value.code == "OVERPASS_NOT_PERMITTED"
    research.OsmDiscoverySource(overpass_url="https://overpass.example.co.za/api/interpreter")   # an owner-run server is fine
