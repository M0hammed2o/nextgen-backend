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
    Automated DISCOVERY (finding new businesses without a URL) needs an authorised integration such as a places or
    company-registry API - a paid service the owner has not approved, so it is not built.
  * Budget: every fetch counts as a request against mia_controls.research_monthly_requests / research_per_run.
"""
from __future__ import annotations

import hashlib
import html
import ipaddress
import re
import socket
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
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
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


def _public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return True


class PublicWebsiteSource:
    name = "PUBLIC_WEBSITE"
    simulated = False

    def candidates(self, sector: str, region: str, n: int, offset: int = 0) -> list[Candidate]:
        return []         # no automated discovery without an authorised integration (see module docstring)

    async def _get(self, client, url: str):
        for _ in range(4):
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.hostname or not _public_host(p.hostname):
                raise ResearchError("URL_NOT_ALLOWED", "Only public http(s) websites can be researched")
            r = await client.get(url, follow_redirects=False)
            if r.is_redirect and r.headers.get("location"):
                url = urljoin(url, r.headers["location"])
                continue
            return r, url
        raise ResearchError("TOO_MANY_REDIRECTS", "The website redirected too many times")

    async def fetch(self, url: str) -> Page:
        import httpx
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}) as client:
                p = urlparse(url)
                robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
                rp = RobotFileParser()
                try:
                    rr, _ = await self._get(client, robots_url)
                    rp.parse(rr.text.splitlines() if rr.status_code == 200 else [])
                except ResearchError:
                    raise
                except Exception:
                    rp.parse([])
                if not rp.can_fetch(USER_AGENT, url):
                    return Page(url, None, requests=2, error="disallowed by robots.txt")
                r, final = await self._get(client, url)
                body = r.content[:MAX_BYTES].decode(r.encoding or "utf-8", errors="replace")
                page = extract(final, r.status_code, body)
                page.requests = 2
                return page
        except ResearchError:
            raise
        except Exception as exc:
            return Page(url, None, requests=2, error=type(exc).__name__)


def get_source(settings):
    return PublicWebsiteSource() if getattr(settings, "MIA_RESEARCH_LIVE", False) else SimulatedSource()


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
            have = (await db.execute(select(func.count(MiaResearchCompany.id)).where(
                MiaResearchCompany.sector == sec, MiaResearchCompany.region == reg))).scalar_one()
            for cand in source.candidates(sec, reg, 3, offset=int(have)):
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
    lead = await service.create_lead(db, {
        "business_name": co.name, "city": co.city, "website": co.website, "industry": co.sector.lower(),
        "source": "PUBLIC_RESEARCH", "products_of_interest": [product] if product in PRODUCT_KEYS else [],
    }, actor)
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
