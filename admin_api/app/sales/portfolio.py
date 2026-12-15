"""
What Mia may say about NextGen Intelligence's offerings and clients in OUTREACH - sourced only from the published
website (nextgen-intelligence-site, branch `main`, read 2026-12-15) and the verified product knowledge base
(knowledge_base.py). Every statement below is quoted or closely condensed from that source and carries its path.

Deliberately NOT used: the approved-but-unmerged website redesign (12eaee3) - its larger client list (Minerat,
Kukhanya Kabusha, Premium Structures, Ophezulu, HMH Group, Bevline, Marburg Sweets, South Coast Wire, Paintech) and
its statements that Proplyst and GenBridge Fleet Governance are owned by GENBRIDGE (Pty) Ltd. When the redesign is
live, update PUBLISHED_SOURCE and these entries in one reviewed change; until then Mia does not cite them.

A sector is CAMPAIGN_READY only when a LIVE offering is published or verified. The others are researched and may
be recommended a free consultation, but no campaign promotes them:
  * AI_CAMERAS_SECURITY - site: "AI Vision Systems", badge "In Development";
  * PROPERTY_MANAGEMENT, FLEET_GOVERNANCE - not on the live site, and the redesign says NextGen does not own these
    platforms: the owner must confirm what may be offered and on whose terms.
"""
from __future__ import annotations

from dataclasses import dataclass

PUBLISHED_SOURCE = "nextgen-intelligence-site main (live website), read 2026-12-15"
CONTACT_LINE = "info@nextgenintelligence.co.za | 083 786 6021"     # src/pages/Contact.tsx, Footer.tsx
CONSULTATION = ("We offer a free consultation to understand your business needs and recommend the right solution. "
                "No obligations, no hidden fees - just an honest conversation about how we can help.")  # src/pages/Pricing.tsx
PRICING_POLICY = "We'll provide a tailored quote after understanding your requirements."             # src/pages/Pricing.tsx


@dataclass(frozen=True)
class Reference:
    client: str
    project: str
    statement: str
    status: str
    source: str


REFERENCES = {
    "midlands": Reference("Midlands Builders Supply", "Retail Support System",
                          "a custom-built system for a building supply business: product price checking, lookup tools and "
                          "operational workflow automation that replaced slow manual processes", "Deployed", "src/pages/OurWork.tsx"),
    "musclefactory": Reference("Muscle Factory Gym", "Gym Management System",
                               "member registrations, check-ins, membership tracking and communication tools", "Deployed",
                               "src/pages/OurWork.tsx"),
    "mnj": Reference("MNJ Systems", "Attendance & Payroll Support",
                     "staff clock in and out digitally, with data exported to support payroll calculations", "Deployed",
                     "src/pages/OurWork.tsx"),
}


@dataclass(frozen=True)
class Offering:
    sector: str
    campaign_ready: bool
    kb_product: str | None          # knowledge_base product key, when one applies (claim checks use it)
    headline: str                   # what we offer, in published words
    references: tuple[str, ...]
    hold_reason: str | None = None


OFFERINGS: dict[str, Offering] = {
    "RESTAURANT_RETAIL_POS": Offering(
        "RESTAURANT_RETAIL_POS", True, "POS",
        "For restaurants and cafés we provide WhatsApp ordering, menu management and kitchen display systems; for retail, "
        "tools for price checking, product lookup, stock queries and workflow automation.", ("midlands",)),
    "INVENTORY": Offering(
        "INVENTORY", True, "INVENTORY",
        "We build retail support tools for price checking, product search, stock management and barcode integration, and "
        "real-time dashboards to monitor sales, staff activity, inventory and key metrics from any device.", ("midlands",)),
    "GYMS_PRIVATE_ESTABLISHMENTS": Offering(
        "GYMS_PRIVATE_ESTABLISHMENTS", True, None,
        "For gyms and fitness businesses we provide member management, check-in systems and communication tools.",
        ("musclefactory",)),
    "CUSTOM_SOFTWARE_AI": Offering(
        "CUSTOM_SOFTWARE_AI", True, None,
        "We build bespoke software designed around your business processes - what off-the-shelf products can't offer - "
        "including WhatsApp AI assistants, operations dashboards and custom integrations.", ("mnj", "midlands")),
    "CONSTRUCTION": Offering(
        "CONSTRUCTION", True, "CONSTRUCTION",
        "We build custom construction operations software - purchasing, stock and cost reporting - implemented around "
        "each contractor's way of working.", ()),
    "AI_CAMERAS_SECURITY": Offering(
        "AI_CAMERAS_SECURITY", False, None, "AI vision systems for security and operations (in development).", (),
        "published as In Development: not promoted until it is live"),
    "PROPERTY_MANAGEMENT": Offering(
        "PROPERTY_MANAGEMENT", False, "PROPERTY", "Property management software.", (),
        "not on the live website; ownership and terms to be confirmed by the owner before it is promoted"),
    "FLEET_GOVERNANCE": Offering(
        "FLEET_GOVERNANCE", False, "FLEET", "Fleet governance software.", (),
        "not on the live website; ownership and terms to be confirmed by the owner before it is promoted"),
}


def reference_line(key: str) -> str:
    r = REFERENCES[key]
    return f"For example, our {r.project} for {r.client} ({r.status.lower()}) provides {r.statement}."


def as_dict() -> dict:
    return {
        "source": PUBLISHED_SOURCE,
        "consultation": CONSULTATION,
        "offerings": [{"sector": o.sector, "campaign_ready": o.campaign_ready, "kb_product": o.kb_product,
                       "headline": o.headline, "references": [REFERENCES[k].client for k in o.references],
                       "hold_reason": o.hold_reason} for o in OFFERINGS.values()],
        "references": [r.__dict__ for r in REFERENCES.values()],
    }
