"""Mia research, AI provider layer and dashboard API (0058g) against a real Postgres. Simulated sources only."""
from __future__ import annotations

import types
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, func, select

from admin_api.app.sales import ai, compliance, controls, research
from backend.app.core import crypto
from backend.app.core.config import get_settings
from backend.app.core.security import create_admin_access_token
from shared.models.mia_growth import MiaAiUsage, MiaResearchCompany, MiaResearchContact, MiaResearchRun, MiaResearchSource
from shared.models.sales_assistant import SalesConsentRecord, SalesLead

NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SALES_LOOKUP_HMAC_KEY", "integration-test-lookup-key-0123456789abcdef")
    monkeypatch.setenv("SALES_ASSISTANT_ENABLED", "true")
    get_settings.cache_clear()
    crypto._fernet.cache_clear()
    yield
    get_settings.cache_clear()
    crypto._fernet.cache_clear()


DEFAULTS = dict(research_enabled=False, research_sectors=[], research_regions=["KZN"], research_monthly_requests=500,
                research_per_run=25, ai_monthly_budget_cents=0, ai_calls_per_minute=20)


@pytest.fixture
async def clean(db):
    async def wipe():
        for t in (MiaResearchContact, MiaResearchSource, MiaResearchCompany, MiaResearchRun, MiaAiUsage):
            await db.execute(delete(t))
        await db.execute(delete(SalesLead).where(SalesLead.source.in_(("PUBLIC_RESEARCH", "SYNTHETIC"))))
        await db.commit()
        await controls.set_paused(db, False, None, None, NOW)
        await controls.update(db, dict(DEFAULTS), None)
        await db.commit()
    await wipe()
    yield
    await wipe()


ST = types.SimpleNamespace(MIA_RESEARCH_LIVE=False, MIA_LLM_PROVIDER="none", MIA_LLM_TIMEOUT_SECONDS=2)


# ── research ────────────────────────────────────────────────────────────────

async def test_scheduled_research_does_nothing_until_switched_on(db, clean):
    r = await research.run(db, ST, NOW)
    assert r.status == "SKIPPED" and r.requests_used == 0


async def test_research_records_sourced_facts_dedupes_and_never_implies_consent(db, clean):
    await controls.update(db, {"research_enabled": True, "research_sectors": ["GYMS_PRIVATE_ESTABLISHMENTS", "CONSTRUCTION"]}, None)
    r = await research.run(db, ST, NOW)
    await db.commit()
    assert r.status == "COMPLETED" and r.created == 6 and r.requests_used == 6
    cos = (await db.execute(select(MiaResearchCompany))).scalars().all()
    assert {c.region for c in cos} == {"KZN"} and all(c.is_synthetic for c in cos)
    for c in cos:
        assert c.outreach_eligibility == "NO_CONSENT" and "not consent" in c.eligibility_note
        srcs = (await db.execute(select(MiaResearchSource).where(MiaResearchSource.company_id == c.id))).scalars().all()
        assert len(srcs) == 1 and srcs[0].verified and srcs[0].url == c.website
        assert c.observed_signals and all(s["source_id"] == str(srcs[0].id) for s in c.observed_signals)
        assert c.recommendations[0]["next_step"] == "free consultation" and c.confidence >= 80
    # same companies again are duplicates, not new rows (offset moves past existing ones, so force the same candidates)
    src = research.SimulatedSource()
    dup = 0
    for cand in src.candidates("CONSTRUCTION", "KZN", 3):
        outcome, _ = await research.record(db, cand, await src.fetch(cand.url), run=None, simulated=True, now=NOW)
        dup += outcome == "duplicate"
    assert dup == 3


async def test_research_budget_is_enforced(db, clean):
    await controls.update(db, {"research_enabled": True, "research_sectors": ["INVENTORY"], "research_monthly_requests": 2}, None)
    r = await research.run(db, ST, NOW)
    assert r.requests_used == 2 and r.status == "BUDGET_EXHAUSTED"
    await db.commit()
    with pytest.raises(research.ResearchError) as e:
        await research.add_from_url(db, ST, name="X", url="https://synthetic-inventory-kzn-099.example.test", sector="INVENTORY",
                                    region="KZN", city="Durban", actor=None, now=NOW)
    assert e.value.code == "RESEARCH_BUDGET_EXHAUSTED"


async def test_promoting_creates_a_lead_that_still_cannot_be_emailed(db, clean):
    await controls.update(db, {"research_enabled": True, "research_sectors": ["RESTAURANT_RETAIL_POS"]}, None)
    await research.run(db, ST, NOW)
    co = (await db.execute(select(MiaResearchCompany).limit(1))).scalar_one()
    lead_id = await research.promote(db, co, None)
    await db.commit()
    lead = await db.get(SalesLead, lead_id)
    assert lead.is_synthetic and lead.source == "SYNTHETIC" and co.status == "PROMOTED"   # simulated research stays synthetic
    assert (await db.execute(select(SalesConsentRecord).where(SalesConsentRecord.lead_id == lead_id))).first() is None
    st = await compliance.get_settings_row(db)
    el = await compliance.email_eligibility(db, lead, now=NOW, settings=st, mode="SIMULATION")
    assert not el.eligible and "NO_LAWFUL_BASIS" in el.codes


async def test_live_source_refuses_private_addresses_and_non_http(db, clean):
    src = research.PublicWebsiteSource()
    for url in ("http://127.0.0.1/admin", "http://localhost:8000/", "file:///etc/passwd", "http://169.254.169.254/latest"):
        with pytest.raises(research.ResearchError) as e:
            await src.fetch(url)
        assert e.value.code == "URL_NOT_ALLOWED"
    assert src.candidates("CONSTRUCTION", "KZN", 5) == []        # no discovery without an authorised integration


async def test_paused_mia_does_not_research(db, clean):
    await controls.update(db, {"research_enabled": True, "research_sectors": ["INVENTORY"]}, None)
    await controls.set_paused(db, True, "x", None, NOW)
    r = await research.run(db, ST, NOW)
    assert r.status == "SKIPPED" and r.requests_used == 0


# ── AI provider layer ───────────────────────────────────────────────────────

class FakeProv:
    name = "openai"
    model = "fake"

    def __init__(self, text='{"category": "SALES_ENQUIRY"}', fail=False):
        self.text, self.fail, self.calls = text, fail, 0

    async def complete(self, system, user, max_tokens):
        self.calls += 1
        if self.fail:
            raise RuntimeError("down")
        return ai.Completion(self.text, 200, 10, "fake")


async def _classify(db, prov):
    return await ai.complete_json(db, ST, purpose="classify", system="s", user="u", validate=ai._valid_category, now=NOW, prov=prov)


async def test_model_is_never_called_without_a_budget(db, clean):
    p = FakeProv()
    assert await _classify(db, p) is None and p.calls == 0
    assert (await db.execute(select(MiaAiUsage.outcome))).scalar_one() == "FALLBACK_DISABLED"


async def test_structured_output_budget_rate_and_failure_fallbacks(db, clean):
    await controls.update(db, {"ai_monthly_budget_cents": 100, "ai_calls_per_minute": 10}, None)
    assert await _classify(db, FakeProv()) == "SALES_ENQUIRY"                       # OK, costs 1 cent (rounded up)
    assert await _classify(db, FakeProv('{"category": "SEND_ME_MONEY"}')) is None  # value outside the list -> rules decide
    assert await _classify(db, FakeProv("not json")) is None                       # unparseable -> rules decide (still charged)
    assert await _classify(db, FakeProv(fail=True)) is None                        # provider down -> rules decide
    outcomes = [o for (o,) in (await db.execute(select(MiaAiUsage.outcome).order_by(MiaAiUsage.at))).all()]
    assert outcomes.count("OK") == 1 and outcomes.count("FALLBACK_INVALID") == 2 and outcomes.count("FALLBACK_ERROR") == 1
    spent = await ai.month_spend(db, NOW)
    assert spent == 3                                                              # failed call not charged
    await controls.update(db, {"ai_monthly_budget_cents": spent}, None)            # budget now used up
    p = FakeProv()
    assert await _classify(db, p) is None and p.calls == 0
    assert (await db.execute(select(func.count()).select_from(MiaAiUsage).where(MiaAiUsage.outcome == "FALLBACK_BUDGET"))).scalar_one() == 1


async def test_rate_limit(db, clean):
    await controls.update(db, {"ai_monthly_budget_cents": 1000, "ai_calls_per_minute": 1}, None)
    assert await _classify(db, FakeProv()) == "SALES_ENQUIRY"
    p = FakeProv()
    assert await _classify(db, p) is None and p.calls == 0


async def test_model_cannot_remove_an_escalation():
    from admin_api.app.sales.mail.classify import classify
    from admin_api.app.sales.mail.parse import parse
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = "a@b.co.za", "Quote", "<x@y>"
    m.set_content("Please send a quotation for three branches.")

    class SaysSales:
        name = "MODEL:fake"

        async def classify(self, prompt):
            return "SALES_ENQUIRY"
    c = await classify(parse(m.as_bytes(), now=NOW), SaysSales())
    assert c.escalate is True and c.confidence < 0.85


# ── HTTP ────────────────────────────────────────────────────────────────────

async def test_dashboard_api_is_super_admin_only_and_works_in_simulation(db, clean):
    from tests.integration.test_sales_assistant_realdb import _admin, _client
    admin, onboarder = await _admin(db), await _admin(db, "ONBOARDER")
    base = "/v1/admin/sales-assistant/mia"
    h = {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}
    bad = {"Authorization": f"Bearer {create_admin_access_token(onboarder.id, 'ONBOARDER')}"}
    async with _client() as c:
        assert (await c.get(f"{base}/controls")).status_code == 401
        assert (await c.get(f"{base}/controls", headers=bad)).status_code == 403
        ctl = (await c.get(f"{base}/controls", headers=h)).json()
        assert ctl["auto_send_enabled"] is False and ctl["effective_auto_send_categories"] == []
        r = await c.patch(f"{base}/controls", headers=h, json={"auto_send_categories": ["PRICING"]})
        assert r.status_code == 422                                   # pricing can never be automatic
        r = await c.patch(f"{base}/controls", headers=h, json={"research_enabled": True, "research_sectors": ["CONSTRUCTION"]})
        assert r.status_code == 200, r.text
        run = (await c.post(f"{base}/research/run", headers=h, json={})).json()
        assert run["created"] == 3
        lst = (await c.get(f"{base}/research/companies", headers=h)).json()
        assert lst["total"] == 3 and lst["data"][0]["contacts"] == []          # lists never decrypt contacts
        detail = (await c.get(f"{base}/research/companies/{lst['data'][0]['id']}", headers=h)).json()
        assert detail["sources"] and detail["contacts"][0]["email"].endswith(".example.test")
        assert (await c.post(f"{base}/pause", headers=h, json={"reason": "review"})).json()["paused"] is True
        assert (await c.post(f"{base}/resume", headers=h)).json()["paused"] is False
        for path in ("performance", "performance?period=month", "costs", "failures", "ai/usage", "audit", "portfolio",
                     "research/runs", "campaigns"):
            assert (await c.get(f"{base}/{path}", headers=h)).status_code == 200, path
        audit = (await c.get(f"{base}/audit?action_prefix=read.", headers=h)).json()["data"]
        assert any(e["action"] == "sales.read.research_company" for e in audit)
        r = await c.post(f"{base}/campaigns", headers=h, json={"name": "Props", "sector": "PROPERTY_MANAGEMENT"})
        assert r.status_code == 409


# ── automated discovery (OpenStreetMap) - no network: Overpass and websites are faked ──

class _FakeOsm(research.OsmDiscoverySource):
    """Overpass answered by an httpx MockTransport; websites answered in-process."""
    def __init__(self, elements, pages):
        import httpx
        self.queries = []

        def handler(req):
            self.queries.append(req.content.decode())
            return httpx.Response(200, json={"elements": elements})
        super().__init__(overpass_url="https://overpass.owner.example.test/api/interpreter", transport=httpx.MockTransport(handler))
        self.pages, self.fetched = pages, []

    async def fetch(self, url):
        self.fetched.append(url)
        raw = self.pages.get(url)
        page = research.Page(url, 404, error="missing") if raw is None else research.extract(url, 200, raw)
        page.requests = 2                     # like PublicWebsiteSource: robots.txt + the page
        return page


def _el(i, name, site, **tags):
    return {"type": "node", "id": i, "tags": {"name": name, "website": site, "leisure": "fitness_centre", **tags}}


async def test_discovery_finds_verifies_on_the_own_website_and_cites_osm(db, clean):
    await controls.update(db, {"research_enabled": True, "research_sectors": ["GYMS_PRIVATE_ESTABLISHMENTS"]}, None)
    src = _FakeOsm(
        [_el(1, "Berea Strength Gym", "bereastrength.example.org"),
         _el(2, "Umhlanga Fit Club", "https://umhlangafit.example.org", **{"addr:city": "Umhlanga"}),
         _el(3, "No Site Gym", ""),                                                # no website: never a candidate
         _el(4, "Mismatch Gym", "https://other.example.org")],                     # site does not name it: rejected
        {"https://bereastrength.example.org": "<title>Berea Strength Gym</title><p>Gym, fitness, membership. info@bereastrength.example.org</p>",
         "https://umhlangafit.example.org": "<title>Umhlanga Fit Club</title><p>Fitness and gym classes.</p>",
         "https://other.example.org": "<title>Something else entirely</title>"})
    r = await research.run(db, ST, NOW, source=src)
    await db.commit()
    assert r.provider == "OSM_DISCOVERY" and r.status == "COMPLETED"
    assert "No Site" not in " ".join(src.fetched) and len(src.fetched) == 3
    from urllib.parse import parse_qs
    q0 = parse_qs(src.queries[0])["data"][0]
    assert '"leisure"~"^fitness_centre$"' in q0 and "(-29.95,30.9,-29.78,31.07)" in q0        # Durban first
    cos = {c.name: c for c in (await db.execute(select(MiaResearchCompany))).scalars().all()}
    assert set(cos) == {"Berea Strength Gym", "Umhlanga Fit Club"}       # a listing its own site does not confirm is not a fact
    assert r.rejected == 1 and r.created == 2
    berea = cos["Berea Strength Gym"]
    assert berea.city == "Durban" and cos["Umhlanga Fit Club"].city == "Umhlanga" and not berea.is_synthetic
    assert berea.outreach_eligibility == "NO_CONSENT"
    srcs = (await db.execute(select(MiaResearchSource).where(MiaResearchSource.company_id == berea.id))).scalars().all()
    kinds = {s.source_type: s for s in srcs}
    assert set(kinds) == {"WEBSITE", "DIRECTORY"} and kinds["WEBSITE"].verified and not kinds["DIRECTORY"].verified
    assert kinds["DIRECTORY"].url == "https://www.openstreetmap.org/node/1" and "OpenStreetMap contributors" in kinds["DIRECTORY"].excerpt
    # the directory query and every website fetch count against the research budget
    assert r.requests_used == len(src.queries) + 2 * len(src.fetched)


async def test_discovery_skips_known_businesses_before_fetching_and_respects_the_budget(db, clean):
    await controls.update(db, {"research_enabled": True, "research_sectors": ["GYMS_PRIVATE_ESTABLISHMENTS"]}, None)
    els = [_el(1, "Berea Strength Gym", "https://bereastrength.example.org")]
    pages = {"https://bereastrength.example.org": "<title>Berea Strength Gym</title><p>gym</p>"}
    await research.run(db, ST, NOW, source=_FakeOsm(els, pages))
    await db.commit()
    again = _FakeOsm(els, pages)
    r = await research.run(db, ST, NOW, source=again)
    assert again.fetched == [] and r.created == 0 and r.duplicates >= 1      # known: no website request spent on it
    await controls.update(db, {"research_per_run": 1}, None)
    tight = _FakeOsm([_el(9, "New Gym", "https://newgym.example.org")], {"https://newgym.example.org": "<title>New Gym</title>"})
    r = await research.run(db, ST, NOW, source=tight)
    assert r.requests_used <= 1 and tight.fetched == [] and r.status == "BUDGET_EXHAUSTED"


def test_overpass_query_targets_the_owner_towns_then_the_province():
    towns = [a[0] for a in research.TARGET_AREAS["KZN"]]
    assert towns == ["Durban", "Westville", "Pinetown", "Umhlanga", "Pietermaritzburg"]
    q_town = research.overpass_query("CONSTRUCTION", "KZN", research.TARGET_AREAS["KZN"][0][1], 12)
    q_prov = research.overpass_query("CONSTRUCTION", "GAUTENG", None, 12)
    assert "(-29.95,30.9,-29.78,31.07)" in q_town and "area[" not in q_town
    assert 'area["ISO3166-2"="ZA-GP"]' in q_prov and '["name"]["website"]' in q_prov and "out tags 12;" in q_prov
    assert set(research.OSM_TAGS) == set(research.SECTORS)


def test_discovery_needs_both_flags():
    off = types.SimpleNamespace(MIA_RESEARCH_LIVE=False, MIA_RESEARCH_DISCOVERY=True)
    url_only = types.SimpleNamespace(MIA_RESEARCH_LIVE=True, MIA_RESEARCH_DISCOVERY=False)
    both = types.SimpleNamespace(MIA_RESEARCH_LIVE=True, MIA_RESEARCH_DISCOVERY=True)
    assert research.get_source(off).name == "SIMULATED"
    assert research.get_source(url_only).name == "PUBLIC_WEBSITE"
    assert research.get_source(both).name == "OSM_DISCOVERY"


def test_public_fossgis_overpass_is_refused_because_its_policy_excludes_commercial_use():
    with pytest.raises(research.ResearchError) as e:
        research.OsmDiscoverySource(overpass_url="https://overpass-api.de/api/interpreter")
    assert e.value.args and "commercial" in str(e.value)


async def test_local_extract_discovery_needs_no_network_and_filters_by_town_sector_and_website(db, clean, tmp_path):
    import json
    els = [{"type": "node", "id": 11, "lat": -29.85, "lon": 31.00, "tags": {"name": "Durban Gym", "website": "https://dgym.example.org", "leisure": "fitness_centre"}},
           {"type": "node", "id": 12, "lat": -29.60, "lon": 30.38, "tags": {"name": "PMB Gym", "website": "https://pmbgym.example.org", "leisure": "fitness_centre"}},
           {"type": "node", "id": 13, "lat": -29.85, "lon": 31.00, "tags": {"name": "Durban Cafe", "website": "https://cafe.example.org", "amenity": "cafe"}},
           {"type": "node", "id": 14, "lat": -26.2, "lon": 28.0, "tags": {"name": "Joburg Gym", "website": "https://jgym.example.org", "leisure": "fitness_centre"}}]
    path = tmp_path / "x.json"
    path.write_text(json.dumps({"elements": els}))
    src = research.OsmDiscoverySource(extract_path=str(path))
    first, used = await src.discover("GYMS_PRIVATE_ESTABLISHMENTS", "KZN", 3, area_index=0)
    assert used == 0 and [(c.name, c.city) for c in first] == [("Durban Gym", "Durban")]
    pmb, _ = await src.discover("GYMS_PRIVATE_ESTABLISHMENTS", "KZN", 3, area_index=4)
    assert [(c.name, c.city) for c in pmb] == [("PMB Gym", "Pietermaritzburg")]
    gp, _ = await src.discover("GYMS_PRIVATE_ESTABLISHMENTS", "GAUTENG", 3)
    assert [c.name for c in gp] == ["Joburg Gym"] and gp[0].listing_url == "https://www.openstreetmap.org/node/14"


def test_extract_converter_keeps_named_sector_businesses_with_a_website():
    import importlib.util, json, pathlib
    spec = importlib.util.spec_from_file_location("mox", pathlib.Path("scripts/mia_osm_extract.py"))
    mox = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mox)
    feats = [{"type": "Feature", "id": "n5", "geometry": {"type": "Point", "coordinates": [31.0, -29.85]},
              "properties": {"name": "A Gym", "website": "a.example.org", "leisure": "fitness_centre", "phone": "+27 31 000 0000"}},
             {"type": "Feature", "id": "w6", "geometry": {"type": "Polygon", "coordinates": [[[30.0, -29.0], [30.2, -29.0], [30.2, -29.2], [30.0, -29.2]]]},
              "properties": {"name": "B Builders", "contact:website": "https://b.example.org", "craft": "builder"}},
             {"type": "Feature", "id": "n7", "geometry": {"type": "Point", "coordinates": [31.0, -29.85]},
              "properties": {"name": "No Site Gym", "leisure": "fitness_centre"}},
             {"type": "Feature", "id": "n8", "geometry": {"type": "Point", "coordinates": [31.0, -29.85]},
              "properties": {"name": "A School", "website": "s.example.org", "amenity": "school"}}]
    out = mox.convert("\x1e" + json.dumps(f) for f in feats)
    assert [(e["type"], e["id"], e["tags"]["name"]) for e in out] == [("node", 5, "A Gym"), ("way", 6, "B Builders")]
    assert "phone" not in out[0]["tags"]          # only what discovery needs is kept
    assert out[1]["lat"] == pytest.approx(-29.1, abs=0.06)
