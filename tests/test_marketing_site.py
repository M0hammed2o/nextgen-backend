"""Marketing website host router (backend/app/marketing_site.py).

Requirements: marketing hostnames get the prerendered site with its security headers and 301s;
the API is never reachable on them; every other Host reaches the API untouched; a missing or
invalid build never takes the API down.
"""

import gzip
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.marketing_site import MarketingSiteMiddleware

HOSTS = "nextgenintelligence.co.za,www.nextgenintelligence.co.za"
REAL_DIST = Path(__file__).resolve().parent.parent / "marketing_site" / "dist"
CSP = "default-src 'self'"


def make_dist(root: Path) -> Path:
    (root / "assets").mkdir(parents=True)
    (root / "payment").mkdir()
    (root / "index.html").write_text("<html>home" + "x" * 2000 + "</html>", encoding="utf-8")
    (root / "about.html").write_text("<html>about</html>", encoding="utf-8")
    (root / "privacy.html").write_text("<html>privacy policy</html>", encoding="utf-8")
    (root / "404.html").write_text("<html>not found</html>", encoding="utf-8")
    (root / "payment" / "success.html").write_text("<html>paid</html>", encoding="utf-8")
    (root / "assets" / "app-abc.js").write_text("console.log(1)", encoding="utf-8")
    (root / "robots.txt").write_text("User-agent: *\nAllow: /\n", encoding="utf-8")
    (root / "_headers").write_text("secret build metadata", encoding="utf-8")
    (root / "hosting.json").write_text(
        json.dumps(
            {
                "securityHeaders": [{"name": "Content-Security-Policy", "value": CSP}, {"name": "X-Frame-Options", "value": "DENY"}, {"name": "Strict-Transport-Security", "value": "max-age=31536000; includeSubDomains"}],
                "redirects": {"/industries": "/solutions", "/how-it-works": "/about#approach"},
                "immutablePrefixes": ["/assets/"],
            }
        ),
        encoding="utf-8",
    )
    return root


def make_client(root: Path, rate_limit: int = 240) -> TestClient:
    api = FastAPI()

    @api.get("/health")
    async def health():
        return {"status": "ok"}

    @api.get("/v1/orders")
    async def orders():
        return {"orders": []}

    @api.post("/v1/webhook")
    async def webhook():
        return {"received": True}

    api.add_middleware(MarketingSiteMiddleware, root=str(root), hosts=HOSTS, rate_limit=rate_limit)
    return TestClient(api, base_url="https://nextgenintelligence.co.za", follow_redirects=False)


@pytest.fixture
def client(tmp_path):
    return make_client(make_dist(tmp_path / "dist"))


SITE = {"host": "nextgenintelligence.co.za"}
API = {"host": "api.nextgenintelligence.co.za"}


def test_api_host_reaches_api_untouched(client):
    assert client.get("/health", headers=API).json() == {"status": "ok"}
    assert client.get("/v1/orders", headers=API).json() == {"orders": []}
    assert client.post("/v1/webhook", headers=API).json() == {"received": True}
    assert "content-security-policy" not in client.get("/health", headers=API).headers


def test_render_internal_host_and_health_checks_reach_api(client):
    assert client.get("/health", headers={"host": "nextgen-backend-l2zx.onrender.com"}).status_code == 200
    assert client.get("/health", headers={"host": "10.0.0.5:10000"}).status_code == 200


def test_api_unreachable_on_marketing_host(client):
    for path in ("/health", "/v1/orders", "/docs"):
        r = client.get(path, headers=SITE)
        assert r.status_code == 404 and "not found" in r.text, path
    assert client.post("/v1/webhook", headers=SITE).status_code == 405


def test_pages_and_clean_urls(client):
    r = client.get("/", headers=SITE)
    assert r.status_code == 200 and r.text.startswith("<html>home")
    assert r.headers["content-type"].startswith("text/html")
    assert client.get("/about", headers=SITE).text == "<html>about</html>"
    assert client.get("/privacy", headers=SITE).text == "<html>privacy policy</html>"
    assert client.get("/privacy.html", headers=SITE).status_code == 200


def test_payment_return_keeps_query_string(client):
    r = client.get("/payment/success?ref=ABC123&status=paid", headers=SITE)
    assert r.status_code == 200 and r.text == "<html>paid</html>"


def test_security_headers_and_caching(client):
    page = client.get("/about", headers=SITE)
    assert page.headers["content-security-policy"] == CSP
    assert page.headers["x-frame-options"] == "DENY"
    assert "max-age=0" in page.headers["cache-control"]
    asset = client.get("/assets/app-abc.js", headers=SITE)
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert asset.headers["content-type"].startswith("text/javascript")


def test_legacy_redirects_and_www(client):
    r = client.get("/industries?x=1", headers=SITE)
    assert r.status_code == 301 and r.headers["location"] == "/solutions?x=1"
    assert client.get("/how-it-works", headers=SITE).headers["location"] == "/about#approach"
    r = client.get("/about?a=b", headers={"host": "www.nextgenintelligence.co.za"})
    assert r.status_code == 301 and r.headers["location"] == "https://nextgenintelligence.co.za/about?a=b"
    assert client.get("/about/", headers=SITE).headers["location"] == "/about"


def test_unknown_path_is_real_404_and_metadata_hidden(client):
    for path in ("/nope", "/hosting.json", "/_headers", "/../../etc/passwd", "/assets/../hosting.json", "/assets/"):
        r = client.get(path, headers=SITE)
        assert r.status_code == 404, path
        assert "secret build metadata" not in r.text


def test_gzip_and_head(client):
    r = client.get("/", headers={**SITE, "accept-encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip"
    assert r.text.startswith("<html>home")  # client decodes
    h = client.head("/", headers=SITE)
    assert h.status_code == 200 and h.content == b""


def test_missing_build_leaves_api_working(tmp_path):
    c = make_client(tmp_path / "does-not-exist")
    assert c.get("/health", headers=API).json() == {"status": "ok"}
    # site not mounted: marketing host falls through to the API (not a crash)
    assert c.get("/health", headers=SITE).status_code == 200


def test_build_without_csp_is_refused(tmp_path):
    root = make_dist(tmp_path / "dist")
    (root / "hosting.json").write_text(json.dumps({"securityHeaders": [], "redirects": {}}), encoding="utf-8")
    c = make_client(root)
    assert c.get("/", headers=SITE).status_code == 404  # API's own 404: site refused, nothing half-served
    assert c.get("/health", headers=API).status_code == 200


@pytest.mark.skipif(not (REAL_DIST / "hosting.json").is_file(), reason="marketing_site/dist not synced")
def test_real_build_serves_policies_tag_and_routes():
    c = make_client(REAL_DIST)
    index = c.get("/", headers=SITE).text
    assert index.count('name="business-profile-verification"') == 1
    for path in ("/privacy", "/terms", "/data-deletion", "/cookies", "/acceptable-use", "/responsible-ai"):
        r = c.get(path, headers=SITE)
        assert r.status_code == 200, path
        assert "not published on this preview" not in r.text, path
    assert "2025/617826/07" in c.get("/privacy", headers=SITE).text
    for path in ("/solutions/proplyst", "/payment/success", "/payment/cancelled", "/sitemap.xml", "/robots.txt", "/llms.txt"):
        assert c.get(path, headers=SITE).status_code == 200, path
    assert c.get("/solutions/property-management", headers=SITE).status_code == 301
    assert "https://app.nextgenintelligence.co.za" in index


def test_hsts_scoped_to_marketing_host_only(client):
    hsts = client.get("/about", headers=SITE).headers["strict-transport-security"]
    assert hsts == "max-age=63072000"  # no includeSubDomains/preload: other subdomains unaffected
    assert "strict-transport-security" not in client.get("/health", headers=API).headers


def test_crawler_limit_applies_to_marketing_host_only(tmp_path):
    c = make_client(make_dist(tmp_path / "dist"), rate_limit=5)
    codes = [c.get("/about", headers=SITE).status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[5:] == [429, 429]
    assert c.get("/about", headers=SITE).headers["retry-after"] == "60"
    assert all(c.get("/health", headers=API).status_code == 200 for _ in range(20))  # API never limited here
