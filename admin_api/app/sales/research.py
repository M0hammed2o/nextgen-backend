"""
Lead research: identify businesses in the eight approved sectors, record what public sources say about them, and
recommend relevant NextGen offerings. Starts in KwaZulu-Natal (Durban); regions are owner-configurable.

Rules:
  * Facts only from a cited source. A company row's summary/signals come from a fetched page; each signal names the
    source it was seen on. Nothing is inferred into a fact; recommendations are labelled as recommendations.
  * Public contact details never imply consent. Every researched company is NO_CONSENT (or SUPPRESSED); promoting it
    creates a lead with no consent record, so the existing compliance checks keep it out of every campaign.
  * Sources: SimulatedSource (default; synthetic companies on example.test, is_synthetic) and PublicWebsiteSource
    (MIA_RESEARCH_LIVE): fetches only URLs the owner submits or that are already on record - no search API, no
    scraping of directories, no purchased lists. robots.txt honoured; http(s) only; private/loopback/link-local
    addresses refused (SSRF); 10 s timeout; 500 KB cap; 3 redirects.
    OsmDiscoverySource (MIA_RESEARCH_LIVE + MIA_RESEARCH_DISCOVERY): automated discovery in OpenStreetMap data (ODbL)
    from a local Geofabrik-derived extract (default, no network) or an owner-provided Overpass server - never the
    public FOSSGIS servers, whose policy excludes commercial use. A listing is only a lead: the
    company is recorded only after its own website is fetched and names it. Target towns first, then the province.
  * Budget: every fetch counts as a request against mia_controls.research_monthly_requests / research_per_run.
"""
from __future__ import annotations

import hashlib
import html
import ipaddress
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_api.app.sales import controls, identity, portfolio
from admin_api.app.sales.auditlog import audit
from shared.models.mia_growth import (REGIONS, SECTORS, MiaResearchCompany, MiaResearchContact, MiaResearchRun,
                                      MiaResearchSource)
from shared.models.sales_assistant import PRODUCT_KEYS

USER_AGENT = "NextGenIntelligence-Research/1.0 (+https://nextgenintelligence.co.za; info@nextgenintelligence.co.za)"
MAX_BYTES = 500_000
TIMEOUT = 10
REVERIFY_AFTER = timedelta(days=90)

SIGNALS: dict[str, tuple[str, ...]] = {
    "CONSTRUCTION": ("construction", "civil engineering", "building contractor", "cidb", "plant hire", "earthworks", "contractor"),
    "AI_CAMERAS_SECURITY": ("security", "cctv", "armed response", "guarding", "surveillance", "access control"),
    "PROPERTY_MANAGEMENT": ("property management", "rental", "letting", "body corporate", "sectional title", "estate agent", "leasing"),
    "INVENTORY": ("wholesale", "distribution", "warehouse", "stock", "supplier", "hardware", "building supply"),
    "RESTAURANT_RETAIL_POS": ("restaurant", "cafe", "café", "takeaway", "menu", "bistro", "retail", "shop", "store"),
    "FLEET_GOVERNANCE": ("logistics", "transport", "fleet", "trucking", "courier", "haulage", "freight"),
    "GYMS_PRIVATE_ESTABLISHMENTS": ("gym", "fitness", "crossfit", "martial arts", "personal training", "health club", "spa"),
    "CUSTOM_SOFTWARE_AI": ("manufacturing", "engineering", "professional services", "consulting", "operations", "automation"),
}
GENERIC_LOCALPARTS = {"info", "sales", "admin", "hello", "contact", "enquiries", "enquiry", "office", "reception",
                      "bookings", "orders", "accounts", "support", "marketing"}
# Bounded quantifiers: an unbounded `[...]+@` is quadratic on long letter runs (a 500 KB page took minutes and blocked
# the event loop - found by test_body_is_capped_while_streaming). RFC 5321 limits: local 64, domain 255.
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}")
_PHONE = re.compile(r"(?:\+27|0)[\s-]?\d{2}[\s-]?\d{3}[\s-]?\d{4}")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META = re.compile(r"<meta[^>]+name=[\"']description[\"'][^>]+content=[\"']([^\"']*)", re.I)
_TAGS = re.compile(r"<[^>]+>")


class ResearchError(ValueError):
    def __init__(self, code: str, msg: str, status: int = 422):
        super().__init__(msg)
        self.code, self.status = code, status


@dataclass
class Page:
    url: str
    status: int | None
    title: str = ""
    description: str = ""
    text: str = ""
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    requests: int = 1
    error: str | None = None


@dataclass
class Candidate:
    name: str
    url: str
    sector: str
    region: str
    city: str | None
    listing_url: str | None = None      # where the business was discovered (directory listing), if not the site itself


# ── extraction (pure) ───────────────────────────────────────────────────────

def extract(url: str, status: int | None, raw: str) -> Page:
    raw = raw[:MAX_BYTES]
    title = html.unescape((_TITLE.search(raw).group(1) if _TITLE.search(raw) else "")).strip()[:255]
    desc = html.unescape((_META.search(raw).group(1) if _META.search(raw) else "")).strip()[:500]
    cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"\s+", " ", html.unescape(_TAGS.sub(" ", cleaned))).strip()
    emails = sorted({e.lower().rstrip(".") for e in _EMAIL.findall(raw) if not e.lower().endswith((".png", ".jpg", ".svg", ".webp"))})[:10]
    phones = sorted({re.sub(r"[\s-]", "", p) for p in _PHONE.findall(text)})[:5]
    return Page(url, status, title, desc, text[:20000], emails, phones)


def signals_for(sector: str, page: Page) -> list[str]:
    blob = f"{page.title} {page.description} {page.text}".lower()
    return [s for s in SIGNALS[sector] if s in blob][:6]


def name_appears(name: str, page: Page) -> bool:
    key = identity.business_name_key(name)
    blob = identity.business_name_key(f"{page.title} {page.description} {page.text[:5000]}")
    return bool(key) and key in blob


def confidence(*, verified: bool, n_signals: int, domain_matches: bool) -> int:
    return min(100, 20 + (30 if verified else 0) + min(30, 10 * n_signals) + (20 if domain_matches else 0))


def recommend(sector: str, signals: list[str]) -> list[dict]:
    off = portfolio.OFFERINGS[sector]
    rec = {"offering": off.headline, "kb_product": off.kb_product, "campaign_ready": off.campaign_ready,
           "reasons": [f"public source mentions '{s}'" for s in signals] or ["listed under this sector by the researcher"],
           "next_step": "free consultation"}
    if not off.campaign_ready:
        rec["note"] = off.hold_reason
    return [rec]


def domain_of(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else (host or None)


# ── sources ─────────────────────────────────────────────────────────────────

class SimulatedSource:
    """Deterministic synthetic businesses on example.test. Nothing leaves the process."""
    name = "SIMULATED"
    simulated = True

    def candidates(self, sector: str, region: str, n: int, offset: int = 0) -> list[Candidate]:
        label = sector.replace("_", " ").title()
        return [Candidate(f"Synthetic {label} {region} {i:03d}", f"https://synthetic-{sector.lower().replace('_', '-')}-{region.lower()}-{i:03d}.example.test",
                          sector, region, "Durban" if region == "KZN" else None) for i in range(offset + 1, offset + n + 1)]

    async def fetch(self, url: str) -> Page:
        dom = domain_of(url) or ""
        m = re.match(r"synthetic-(.+)-([a-z_]+)-(\d{3})\.example\.test", dom)
        if not m:
            return Page(url, 404, error="not a synthetic address")
        sector = m.group(1).upper().replace("-", "_")
        region, i = m.group(2).upper(), m.group(3)
        label = sector.replace("_", " ").title()
        kws = ", ".join(SIGNALS.get(sector, ())[:3])
        raw = (f"<title>Synthetic {label} {region} {i}</title><meta name=\"description\" content=\"A synthetic test business ({kws}).\">"
               f"<p>Synthetic {label} {region} {i} - {kws}. Contact info@{dom} or 031 000 {i}0.</p>")
        return extract(url, 200, raw)


async def _resolve_public(host: str) -> str:
    """Resolve once (off the event loop) and return an address that is globally routable; refuse anything else
    (private, loopback, link-local/metadata, CGNAT 100.64/10, reserved, multicast). The caller connects to THIS
    address, so a second DNS answer cannot redirect the connection (DNS rebinding, review F2)."""
    import asyncio
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError:
        raise ResearchError("URL_NOT_ALLOWED", "The website's address could not be resolved")
    addrs = [ipaddress.ip_address(i[4][0]) for i in infos]
    if not addrs or not all(ip.is_global for ip in addrs):
        raise ResearchError("URL_NOT_ALLOWED", "Only public http(s) websites can be researched")
    return str(addrs[0])


FETCH_DEADLINE = 20      # seconds for one page including robots.txt and redirects (review F3)


class PublicWebsiteSource:
    name = "PUBLIC_WEBSITE"
    simulated = False

    def candidates(self, sector: str, region: str, n: int, offset: int = 0) -> list[Candidate]:
        return []         # no automated discovery without an authorised integration (see module docstring)

    async def _get(self, client, url: str) -> tuple[int, str, str]:
        """(status, body text capped at MAX_BYTES, final url). Every hop is re-validated and pinned."""
        for _ in range(4):
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.hostname or p.port not in ALLOWED_PORTS:
                raise ResearchError("URL_NOT_ALLOWED", "Only public http(s) websites can be researched")
            ip = await _resolve_public(p.hostname)
            netloc_ip = f"[{ip}]" if ":" in ip else ip
            pinned = p._replace(netloc=f"{netloc_ip}:{p.port}" if p.port else netloc_ip).geturl()
            host_header = p.hostname + (f":{p.port}" if p.port else "")
            # Connect to the vetted address; Host header and TLS SNI/certificate check still use the real name.
            async with client.stream("GET", pinned, headers={"Host": host_header}, follow_redirects=False,
                                     extensions={"sni_hostname": p.hostname}) as r:
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                chunks, size = [], 0
                async for chunk in r.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= MAX_BYTES:          # stop reading: never hold more than the cap in memory
                        break
                body = b"".join(chunks)[:MAX_BYTES].decode(r.encoding or "utf-8", errors="replace")
                return r.status_code, body, url
        raise ResearchError("TOO_MANY_REDIRECTS", "The website redirected too many times")

    async def _fetch(self, url: str) -> Page:
        import httpx
        async with httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}) as client:
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.hostname:
                raise ResearchError("URL_NOT_ALLOWED", "Only public http(s) websites can be researched")
            rp = RobotFileParser()
            try:
                st, txt, _ = await self._get(client, f"{p.scheme}://{p.netloc}/robots.txt")
                rp.parse(txt.splitlines() if st == 200 else [])
            except ResearchError:
                raise
            except Exception:
                rp.parse([])
            if not rp.can_fetch(USER_AGENT, url):
                return Page(url, None, requests=2, error="disallowed by robots.txt")
            status, body, final = await self._get(client, url)
            import asyncio
            page = await asyncio.to_thread(extract, final, status, body)     # parsing never runs on the event loop
            page.requests = 2
            return page

    async def fetch(self, url: str) -> Page:
        import asyncio
        try:
            return await asyncio.wait_for(self._fetch(url), FETCH_DEADLINE)
        except ResearchError:
            raise
        except asyncio.TimeoutError:
            return Page(url, None, requests=2, error="timed out")
        except Exception as exc:
            return Page(url, None, requests=2, error=type(exc).__name__)


# ── automated discovery: OpenStreetMap data (ODbL: commercial use permitted with attribution) ─
# Terms checked 2026-12-15 (docs/MIA_DISCOVERY_SOURCES.md):
#  * The public FOSSGIS Overpass servers (overpass-api.de) allow only "non-substantial use" - "usage in commercial apps
#    ... is against the usage policy in pretty much all cases" (wiki.openstreetmap.org/wiki/Overpass_API). A daily
#    commercial job is therefore NOT allowed there, and those hosts are refused below.
#  * Compliant routes: (1) DEFAULT - a local extract filtered from Geofabrik's free South Africa download
#    (scripts/mia_osm_extract.py), read with no network call; (2) an Overpass server the owner runs or pays for
#    (MIA_OVERPASS_URL). Neither is a purchase made by this code.
# OSM gives a business's name, type and (if mapped) website. It is a LEAD to research, never a fact on its own:
# a company is recorded only after its own website is fetched (robots.txt honoured) and names the business.
OSM_ATTRIBUTION = "Business listing (c) OpenStreetMap contributors, ODbL 1.0"
OVERPASS_TIMEOUT = 25
ALLOWED_PORTS = {None, 80, 443}     # researched sites: standard web ports only
FORBIDDEN_OVERPASS_HOSTS = {"overpass-api.de", "lz4.overpass-api.de", "z.overpass-api.de", "dev.overpass-api.de"}

# Owner's initial target areas (bbox: south, west, north, east), searched before the province as a whole.
TARGET_AREAS: dict[str, list[tuple[str, tuple[float, float, float, float]]]] = {
    "KZN": [("Durban", (-29.95, 30.90, -29.78, 31.07)), ("Westville", (-29.86, 30.89, -29.81, 30.95)),
            ("Pinetown", (-29.84, 30.82, -29.79, 30.89)), ("Umhlanga", (-29.75, 31.03, -29.69, 31.11)),
            ("Pietermaritzburg", (-29.66, 30.33, -29.55, 30.43))],
}
PROVINCE_ISO = {"KZN": "ZA-KZN", "GAUTENG": "ZA-GP", "WESTERN_CAPE": "ZA-WC", "EASTERN_CAPE": "ZA-EC", "FREE_STATE": "ZA-FS",
                "LIMPOPO": "ZA-LP", "MPUMALANGA": "ZA-MP", "NORTH_WEST": "ZA-NW", "NORTHERN_CAPE": "ZA-NC"}
# APPROXIMATE province boxes for the local extract (provinces are not rectangles; boxes overlap at borders). Only used to
# pick candidates - region is a research label, and the website check decides what is recorded.
PROVINCE_BBOX = {"KZN": (-31.1, 28.8, -26.8, 32.9), "GAUTENG": (-26.95, 27.1, -25.1, 29.1),
                 "WESTERN_CAPE": (-34.9, 17.7, -30.4, 24.3), "EASTERN_CAPE": (-34.3, 22.7, -30.0, 30.2),
                 "FREE_STATE": (-30.7, 24.3, -26.6, 29.8), "LIMPOPO": (-25.4, 26.4, -22.1, 31.9),
                 "MPUMALANGA": (-27.5, 28.1, -24.0, 32.1), "NORTH_WEST": (-28.0, 22.6, -24.6, 28.3),
                 "NORTHERN_CAPE": (-32.9, 16.4, -24.7, 25.6)}
# OSM tags per sector (key, regex of values). Kept narrow: a wrong match costs one budgeted fetch and is then rejected.
OSM_TAGS: dict[str, list[tuple[str, str]]] = {
    "CONSTRUCTION": [("craft", "^(builder|roofer|scaffolder)$"), ("office", "^(construction_company|engineer)$")],
    "AI_CAMERAS_SECURITY": [("office", "^security$"), ("shop", "^security$")],
    "PROPERTY_MANAGEMENT": [("office", "^(estate_agent|property_management)$")],
    "INVENTORY": [("shop", "^(wholesale|hardware|trade|doityourself)$"), ("industrial", "^(warehouse|distributor)$")],
    "RESTAURANT_RETAIL_POS": [("amenity", "^(restaurant|cafe|fast_food)$")],
    "FLEET_GOVERNANCE": [("office", "^(logistics|courier|moving_company)$")],
    "GYMS_PRIVATE_ESTABLISHMENTS": [("leisure", "^fitness_centre$"), ("sport", "^fitness$")],
    "CUSTOM_SOFTWARE_AI": [("office", "^(company|consulting|accountant|insurance)$")],
}
_SITE_KEYS = ("website", "contact:website", "url")


def sector_of(tags: dict) -> str | None:
    for sector, rules in OSM_TAGS.items():
        if any(tags.get(k) and re.match(rx, tags[k]) for k, rx in rules):
            return sector
    return None


def _in_box(el: dict, box: tuple[float, float, float, float]) -> bool:
    lat, lon = el.get("lat"), el.get("lon")
    return lat is not None and lon is not None and box[0] <= lat <= box[2] and box[1] <= lon <= box[3]


def overpass_query(sector: str, region: str, area: tuple[float, float, float, float] | None, limit: int) -> str:
    """Only elements with a name AND a website: without a site there is nothing to verify, so nothing to record."""
    scope = "({},{},{},{})".format(*area) if area else "(area.a)"
    head = "" if area else f'area["ISO3166-2"="{PROVINCE_ISO[region]}"]->.a;\n'
    parts = []
    for k, rx in OSM_TAGS[sector]:
        for site in _SITE_KEYS:
            parts.append(f'nwr["{k}"~"{rx}"]["name"]["{site}"]{scope};')
    return f"[out:json][timeout:{OVERPASS_TIMEOUT}];\n{head}(\n" + "\n".join(parts) + f"\n);\nout tags {max(1, limit)};"


def candidates_from_overpass(payload: dict, sector: str, region: str, default_city: str | None) -> list[Candidate]:
    out, seen = [], set()
    for el in payload.get("elements") or []:
        t = el.get("tags") or {}
        name = (t.get("name") or "").strip()
        site = next((t[k].strip() for k in _SITE_KEYS if t.get(k)), "")
        if not name or not site:
            continue
        if not site.startswith(("http://", "https://")):
            site = "https://" + site
        if urlparse(site).scheme not in ("http", "https") or not urlparse(site).hostname:
            continue
        key = (domain_of(site), name.lower())
        if key in seen:
            continue
        seen.add(key)
        c = Candidate(name[:255], site[:512], sector, region, (t.get("addr:city") or default_city or None))
        c.listing_url = f"https://www.openstreetmap.org/{el.get('type', 'node')}/{el.get('id')}"
        out.append(c)
    return out


class OsmDiscoverySource(PublicWebsiteSource):
    """Discovers candidates in OpenStreetMap data, then verifies each on the business's own website (inherited fetch).
    Backends: `extract_path` (local filtered extract; no network; default) or `overpass_url` (owner-provided server)."""
    name = "OSM_DISCOVERY"
    simulated = False

    def __init__(self, *, extract_path: str | None = None, overpass_url: str | None = None, transport=None):
        host = (urlparse(overpass_url).hostname or "").lower().rstrip(".") if overpass_url else ""
        if overpass_url and any(host == h or host.endswith("." + h) for h in FORBIDDEN_OVERPASS_HOSTS):
            raise ResearchError("OVERPASS_NOT_PERMITTED",
                                "The public FOSSGIS Overpass servers do not permit commercial use: use the local extract "
                                "or an Overpass server you run or pay for")
        self.extract_path, self.overpass_url, self._transport = extract_path, overpass_url, transport
        self._elements: list[dict] | None = None

    def _extract(self) -> list[dict]:
        if self._elements is None:
            import json
            with open(self.extract_path, encoding="utf-8") as f:
                data = json.load(f)
            self._elements = list(data.get("elements") or [])
        return self._elements

    async def discover(self, sector: str, region: str, n: int, *, area_index: int = 0) -> tuple[list[Candidate], int]:
        """(candidates, network requests used)."""
        areas = TARGET_AREAS.get(region, [])
        area = areas[area_index] if area_index < len(areas) else None
        city = area[0] if area else None
        if self.extract_path:
            box = area[1] if area else PROVINCE_BBOX[region]
            import asyncio
            els = await asyncio.to_thread(self._extract)
            hits = [e for e in els if sector_of(e.get("tags") or {}) == sector and _in_box(e, box)]
            return candidates_from_overpass({"elements": hits[: n * 4]}, sector, region, city), 0
        if not self.overpass_url:
            return [], 0
        import httpx
        q = overpass_query(sector, region, area[1] if area else None, n * 4)
        try:
            async with httpx.AsyncClient(timeout=OVERPASS_TIMEOUT + 5, headers={"User-Agent": USER_AGENT},
                                         transport=self._transport) as client:
                r = await client.post(self.overpass_url, data={"data": q})
                if r.status_code != 200 or len(r.content) > 5 * MAX_BYTES:
                    return [], 1
                return candidates_from_overpass(r.json(), sector, region, city), 1
        except Exception:
            return [], 1


def get_source(settings):
    if not getattr(settings, "MIA_RESEARCH_LIVE", False):
        return SimulatedSource()
    if not getattr(settings, "MIA_RESEARCH_DISCOVERY", False):
        return PublicWebsiteSource()
    return OsmDiscoverySource(extract_path=getattr(settings, "MIA_OSM_EXTRACT_PATH", "") or None,
                              overpass_url=getattr(settings, "MIA_OVERPASS_URL", "") or None)


# ── persistence ─────────────────────────────────────────────────────────────

async def requests_this_month(db: AsyncSession, now: datetime) -> int:
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int((await db.execute(select(func.coalesce(func.sum(MiaResearchRun.requests_used), 0))
                                 .where(MiaResearchRun.started_at >= start))).scalar_one())


async def _existing(db: AsyncSession, name: str, domain: str | None, city: str | None) -> MiaResearchCompany | None:
    if domain:
        hit = (await db.execute(select(MiaResearchCompany).where(MiaResearchCompany.domain == domain))).scalar_one_or_none()
        if hit:
            return hit
    return (await db.execute(select(MiaResearchCompany).where(
        MiaResearchCompany.name_key == identity.business_name_key(name),
        MiaResearchCompany.city_key == (city or "").strip().lower()))).scalar_one_or_none()


async def record(db: AsyncSession, cand: Candidate, page: Page, *, run: MiaResearchRun | None, simulated: bool, now: datetime) -> tuple[str, MiaResearchCompany | None]:
    """('created'|'duplicate'|'rejected', company). A page that failed or does not name the business is not a fact."""
    from admin_api.app.services.ai_email_suppression import suppression_for
    domain = domain_of(cand.url)
    dup = await _existing(db, cand.name, domain, cand.city)
    if dup is not None:
        return "duplicate", dup
    if page.error or not page.status or page.status >= 400:
        return "rejected", None
    verified = name_appears(cand.name, page)
    if cand.listing_url and not verified:
        return "rejected", None          # a directory listing is only a lead: its own website must confirm it
    sig = signals_for(cand.sector, page)
    co = MiaResearchCompany(
        id=uuid.uuid4(), name=cand.name[:255], name_key=identity.business_name_key(cand.name), domain=domain, website=page.url[:512],
        sector=cand.sector, region=cand.region, city=cand.city, city_key=(cand.city or "").strip().lower(),
        summary=(page.description or page.title or None), recommendations=recommend(cand.sector, sig),
        confidence=confidence(verified=verified, n_signals=len(sig), domain_matches=bool(domain)),
        status="NEW", outreach_eligibility="NO_CONSENT",
        eligibility_note="Public contact details are not consent (POPIA s69). Outreach needs a recorded, verified consent.",
        first_run_id=run.id if run else None, researched_at=now, last_verified_at=now if verified else None, is_synthetic=simulated,
    )
    db.add(co)
    await db.flush()
    src = MiaResearchSource(company_id=co.id, url=page.url[:1024], source_type="SIMULATED" if simulated else "WEBSITE", fetched_at=now,
                            http_status=page.status, content_hash=hashlib.sha256(page.text.encode()).hexdigest(), verified=verified,
                            excerpt=(page.description or page.text)[:1000] or None)
    db.add(src)
    await db.flush()
    co.observed_signals = [{"signal": s, "source_id": str(src.id)} for s in sig]
    if cand.listing_url:
        db.add(MiaResearchSource(company_id=co.id, url=cand.listing_url[:1024], source_type="DIRECTORY", fetched_at=now,
                                 http_status=200, content_hash=hashlib.sha256(cand.listing_url.encode()).hexdigest(),
                                 verified=False, excerpt=f"{OSM_ATTRIBUTION}. Listed as {cand.name}"[:1000]))
    suppressed = False
    for e in page.emails:
        local = e.split("@")[0]
        generic = local in GENERIC_LOCALPARTS
        db.add(MiaResearchContact(company_id=co.id, source_id=src.id, kind="GENERIC_EMAIL" if generic else "ROLE_CONTACT",
                                  email_enc=identity.enc(e), email_hash=identity.email_hash(e), is_personal=not generic))
        if await suppression_for(db, email=e, phone=None):
            suppressed = True
    for ph in page.phones:
        e164 = identity.normalize_phone(ph)
        if e164:
            db.add(MiaResearchContact(company_id=co.id, source_id=src.id, kind="GENERIC_PHONE", phone_enc=identity.enc(e164),
                                      phone_hash=identity.phone_hash(e164)))
    if suppressed:
        co.outreach_eligibility, co.eligibility_note = "SUPPRESSED", "An address on this company's site is on the do-not-contact list."
    return "created", co


async def _discover_new(db: AsyncSession, source, sector: str, region: str, r: MiaResearchRun, *, per_pair: int,
                        budget: int) -> tuple[list[Candidate], int]:
    """Query the target areas in order (towns first, then the province) until `per_pair` candidates not yet on record are
    found. Each directory query is one budgeted request; known businesses are dropped BEFORE any website fetch."""
    fresh: list[Candidate] = []
    spent = 0
    for i in range(len(TARGET_AREAS.get(region, [])) + 1):
        if len(fresh) >= per_pair or spent >= budget:
            break
        found, used = await source.discover(sector, region, per_pair, area_index=i)
        spent += used
        for c in found:
            if len(fresh) >= per_pair:
                break
            if any(f.url == c.url for f in fresh):
                continue
            if await _existing(db, c.name, domain_of(c.url), c.city) is not None:
                r.duplicates += 1
                continue
            fresh.append(c)
    return fresh, spent


async def run(db: AsyncSession, settings, now: datetime, *, trigger: str = "SCHEDULED", source=None,
              sector: str | None = None, region: str | None = None) -> MiaResearchRun:
    ctl = await controls.get(db)
    source = source or get_source(settings)
    r = MiaResearchRun(id=uuid.uuid4(), trigger=trigger, provider=source.name, sector=sector, region=region, started_at=now)
    db.add(r)
    await db.flush()
    if trigger == "SCHEDULED" and not ctl.research_enabled:
        r.status, r.note, r.finished_at = "SKIPPED", "research is switched off", now
        return r
    if await controls.halted(db):
        r.status, r.note, r.finished_at = "SKIPPED", "Mia is paused", now
        return r
    left = min(ctl.research_per_run, max(0, ctl.research_monthly_requests - await requests_this_month(db, now)))
    sectors = [sector] if sector else list(ctl.research_sectors or [])
    regions = [region] if region else list(ctl.research_regions or ["KZN"])
    for sec in sectors:
        for reg in regions:
            if sec not in SECTORS or reg not in REGIONS:
                continue
            if left <= 0:
                break
            if hasattr(source, "discover"):
                cands, used = await _discover_new(db, source, sec, reg, r, per_pair=3, budget=left)
                left -= used
                r.requests_used += used
            else:
                have = (await db.execute(select(func.count(MiaResearchCompany.id)).where(
                    MiaResearchCompany.sector == sec, MiaResearchCompany.region == reg))).scalar_one()
                cands = source.candidates(sec, reg, 3, offset=int(have))
            for cand in cands:
                if left <= 0:
                    break
                page = await source.fetch(cand.url)
                left -= page.requests
                r.requests_used += page.requests
                r.found += 1
                outcome, _ = await record(db, cand, page, run=r, simulated=source.simulated, now=now)
                r.created += outcome == "created"
                r.duplicates += outcome == "duplicate"
                r.rejected += outcome == "rejected"
                r.errors += bool(page.error)
    r.status = "BUDGET_EXHAUSTED" if left <= 0 else "COMPLETED"
    r.finished_at = now
    audit(db, None, "research.run", "mia_research_run", r.id, {"created": r.created, "requests": r.requests_used, "provider": r.provider})
    return r


async def add_from_url(db: AsyncSession, settings, *, name: str, url: str, sector: str, region: str, city: str | None,
                       actor: uuid.UUID | None, now: datetime, source=None) -> tuple[str, MiaResearchCompany | None, MiaResearchRun]:
    if sector not in SECTORS or region not in REGIONS:
        raise ResearchError("BAD_SECTOR_OR_REGION", "Choose an approved sector and a South African province")
    if not (name or "").strip():
        raise ResearchError("MISSING_NAME", "Business name is required")
    ctl = await controls.get(db)
    if await requests_this_month(db, now) + 2 > ctl.research_monthly_requests:
        raise ResearchError("RESEARCH_BUDGET_EXHAUSTED", "This month's research budget is used up", 409)
    source = source or get_source(settings)
    r = MiaResearchRun(id=uuid.uuid4(), trigger="MANUAL", provider=source.name, sector=sector, region=region, started_at=now)
    db.add(r)
    await db.flush()
    page = await source.fetch(url)
    r.requests_used, r.found = page.requests, 1
    outcome, co = await record(db, Candidate(name.strip(), url, sector, region, city), page, run=r, simulated=source.simulated, now=now)
    r.created, r.duplicates, r.rejected, r.errors = outcome == "created", outcome == "duplicate", outcome == "rejected", bool(page.error)
    r.status, r.finished_at, r.note = "COMPLETED", now, page.error
    audit(db, actor, "research.add_url", "mia_research_run", r.id, {"outcome": outcome})
    return outcome, co, r


async def promote(db: AsyncSession, co: MiaResearchCompany, actor: uuid.UUID | None) -> uuid.UUID:
    """Create a CRM lead from a researched company. No consent is created: the lead cannot be contacted until a
    person records a lawful basis through the existing consent workflow."""
    from admin_api.app.sales import service
    if co.status == "PROMOTED" and co.lead_id:
        return co.lead_id
    if co.status == "REJECTED":
        raise ResearchError("REJECTED", "This company was rejected", 409)
    product = portfolio.OFFERINGS[co.sector].kb_product
    data = {"business_name": co.name, "city": co.city, "website": co.website, "industry": co.sector.lower(),
            "products_of_interest": [product] if product in PRODUCT_KEYS else []}
    if co.is_synthetic:      # simulated research stays synthetic in the CRM (never counted or worked as a real lead)
        lead = await service.create_synthetic_lead(db, data, actor)
    else:
        lead = await service.create_lead(db, {**data, "source": "PUBLIC_RESEARCH"}, actor)
    co.lead_id, co.status, co.outreach_eligibility = lead.id, "PROMOTED", "PROMOTED_CHECK_LEAD"
    audit(db, actor, "research.promoted", "mia_research_company", co.id, {"lead_id": str(lead.id)})
    return lead.id


def company_out(co: MiaResearchCompany, *, sources=(), contacts=()) -> dict:
    return {
        "id": str(co.id), "name": co.name, "sector": co.sector, "region": co.region, "city": co.city, "website": co.website,
        "summary": co.summary, "signals": co.observed_signals, "recommendations": co.recommendations, "confidence": co.confidence,
        "status": co.status, "outreach_eligibility": co.outreach_eligibility, "eligibility_note": co.eligibility_note,
        "lead_id": str(co.lead_id) if co.lead_id else None, "researched_at": co.researched_at.isoformat() if co.researched_at else None,
        "last_verified_at": co.last_verified_at.isoformat() if co.last_verified_at else None, "is_synthetic": co.is_synthetic,
        "sources": [{"id": str(s.id), "url": s.url, "type": s.source_type, "fetched_at": s.fetched_at.isoformat(),
                     "http_status": s.http_status, "verified": s.verified, "excerpt": s.excerpt} for s in sources],
        "contacts": [{"id": str(c.id), "kind": c.kind, "role": c.role, "is_personal": c.is_personal,
                      "email": identity.dec(c.email_enc) if c.email_enc else None,
                      "phone": identity.dec(c.phone_enc) if c.phone_enc else None} for c in contacts],
    }
