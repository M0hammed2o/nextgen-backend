"""
What Mia may say about NextGen Intelligence's offerings and clients in OUTREACH.

Source of truth: the website that is ACTUALLY LIVE on nextgenintelligence.co.za. Verified 2026-12-15:
  * the live index.html references assets/index-CwerGBcS.js + index-NBBL-3Od.css, identical to
    nextgen-backend origin/main marketing_site/dist (served by the backend since PR #12, merge a78a436);
  * that build is commit 819ce82 "production build (nextgen-website f1280a1)";
  * f1280a1 is on the website repo's `redesign/2026-enterprise` branch (NOT `main`, which is the older site).
Client facts come from that commit's src/content/clients.ts (owner confirmed name permission for every named
business on 2026-12-11; logos, screenshots and case studies are NOT approved and are never used). Each reference
`statement` is the client's approved `publicDescription`, verbatim. Offerings are condensed from
src/content/catalogue/*.ts and src/pages/Pricing.tsx of the same commit.

Ownership (src/content/genbridge.ts): Proplyst, GenBridge Fleet Governance and GenBridge Construction are built,
owned and developed by GENBRIDGE (Pty) Ltd, a separate company. The live site describes NO commercial arrangement
between NextGen and GenBridge, so Mia must not offer, sell or quote those platforms. PROPERTY_MANAGEMENT and
FLEET_GOVERNANCE therefore stay NOT campaign-ready until the owner records, in writing, what may be said.
Construction campaigns promote only NextGen's own custom contractor platforms.

When the live website changes, re-verify the deployed asset hashes, update PUBLISHED_SOURCE and these entries in one
reviewed change.
"""
from __future__ import annotations

from dataclasses import dataclass

PUBLISHED_SOURCE = ("nextgenintelligence.co.za as deployed (backend marketing_site/dist @ 819ce82 = website "
                    "redesign/2026-enterprise f1280a1), verified 2026-12-15")
CONTACT_LINE = "info@nextgenintelligence.co.za | 083 786 6021"     # src/content/site.ts
CONSULTATION = ("We offer a free consultation: a no-obligation conversation about your business and what would help.")  # Pricing.tsx (title + body)
PRICING_POLICY = ("We don't publish one-size-fits-all prices. Pricing depends on the product, the number of locations "
                  "and any integrations you need, and we quote after understanding your business.")          # Pricing.tsx
GENBRIDGE_NOTE = ("Proplyst, GenBridge Fleet Governance and GenBridge Construction are platforms of GENBRIDGE (Pty) Ltd, "
                  "a separate South African technology company. NextGen Intelligence does not own them.")   # genbridge.ts


@dataclass(frozen=True)
class Reference:
    client: str
    statement: str      # approved publicDescription, verbatim
    source: str = "src/content/clients.ts"


REFERENCES = {
    "minerat": Reference("Minerat Construction",
                         "Minerat Construction works with NextGen Intelligence's construction management technology."),
    "kukhanya": Reference("Kukhanya Kabusha",
                          "Kukhanya Kabusha works with NextGen Intelligence's construction management technology and "
                          "AI camera monitoring."),
    "premium": Reference("Premium Structures",
                         "Premium Structures works with NextGen Intelligence's construction management technology and "
                         "AI camera monitoring."),
    "ophezulu": Reference("Ophezulu",
                          "Ophezulu works with NextGen Intelligence's construction management technology and AI camera "
                          "monitoring."),
    "hmh": Reference("HMH Group",
                     "HMH Group uses a NextGen construction and business process automation platform that connects "
                     "previously disconnected procurement and administrative processes — material requests, approvals, "
                     "supplier administration, purchase orders, invoices and delivery documentation — into one "
                     "structured digital workflow."),
    "bevline": Reference("Bevline",
                         "For Bevline, NextGen Intelligence combines industrial AI camera monitoring with 3D engineering "
                         "visualisation — technical construction-sequence animations of industrial tank construction — "
                         "and is developing AI-assisted progress monitoring."),
    "musclefactory": Reference("Muscle Factory",
                               "Muscle Factory uses NextGen's gym management system for member registration, fingerprint "
                               "check-in, membership tracking and automated email communication."),
    "marburg": Reference("Marburg Sweets", "Marburg Sweets uses NextGen's inventory management technology."),
    "southcoastwire": Reference("South Coast Wire", "South Coast Wire uses NextGen's inventory management technology."),
    "midlands": Reference("Midlands Builders Supply",
                          "Midlands Builders Supply uses custom software built around its existing operations — product "
                          "information, barcode scanning, product lookup and instant price checking — reducing manual "
                          "product enquiries at the counter."),
    "mnj": Reference("MNJ Systems", "MNJ Systems uses NextGen's digital attendance and payroll-support technology."),
}
# Deliberately absent: Paintech (its public description pairs NextGen inventory with GenBridge Fleet Governance; quoting
# it in outreach would blur the ownership line), and the unnamed groups (private gyms, Proplyst users).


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
        "NextGen's hospitality platform brings point of sale, AI-assisted WhatsApp ordering, online payments, receipts, "
        "loyalty and stock control together, so the owner sees one version of the truth instead of five.", ()),
    "INVENTORY": Offering(
        "INVENTORY", True, "INVENTORY",
        "We provide retail and inventory management: a product and SKU database, price checking and product lookup, and "
        "recorded stock movements and adjustments.", ("marburg", "southcoastwire"),),
    # "Barcode scanning" is published as live (catalogue/operations.ts) but knowledge_base.py (verified 2026-11-24) holds
    # barcode traceability as BUILT_NOT_RELEASED; the stricter source wins until the owner re-verifies the KB.
    "GYMS_PRIVATE_ESTABLISHMENTS": Offering(
        "GYMS_PRIVATE_ESTABLISHMENTS", True, None,
        "We provide gym management: member registration, fingerprint check-in, membership tracking and automated email "
        "communication.", ("musclefactory",)),
    "CUSTOM_SOFTWARE_AI": Offering(
        "CUSTOM_SOFTWARE_AI", True, None,
        "We design and build custom software around how a business already works, and connect it to the tools the "
        "business already uses.", ("midlands", "mnj", "hmh")),
    "CONSTRUCTION": Offering(
        "CONSTRUCTION", True, "CONSTRUCTION",
        "NextGen builds custom platforms for individual contractors: milestones, procurement, workforce attendance and "
        "site security, configured to how each business works.", ("minerat", "hmh", "kukhanya")),
    "AI_CAMERAS_SECURITY": Offering(
        "AI_CAMERAS_SECURITY", True, None,
        "NextGen's AI camera monitoring brings many camera feeds into one platform, with alerts, dashboards and a dated "
        "visual record, and a person always decides how to respond. We do not guarantee that monitoring will prevent "
        "crime or eliminate false alarms.", ("bevline", "premium", "ophezulu")),
    "PROPERTY_MANAGEMENT": Offering(
        "PROPERTY_MANAGEMENT", False, "PROPERTY",
        "Proplyst is a property-management platform of GENBRIDGE (Pty) Ltd, a separate company.", (),
        "Proplyst is owned by GENBRIDGE (Pty) Ltd; no NextGen-GenBridge commercial arrangement is published. Owner "
        "must record what Mia may offer before any campaign"),
    "FLEET_GOVERNANCE": Offering(
        "FLEET_GOVERNANCE", False, "FLEET",
        "GenBridge Fleet Governance is a platform of GENBRIDGE (Pty) Ltd, a separate company.", (),
        "GenBridge Fleet Governance is owned by GENBRIDGE (Pty) Ltd; no NextGen-GenBridge commercial arrangement is "
        "published. Owner must record what Mia may offer before any campaign"),
}


def reference_line(key: str) -> str:
    return REFERENCES[key].statement


def as_dict() -> dict:
    return {
        "source": PUBLISHED_SOURCE,
        "consultation": CONSULTATION,
        "pricing_policy": PRICING_POLICY,
        "genbridge_note": GENBRIDGE_NOTE,
        "offerings": [{"sector": o.sector, "campaign_ready": o.campaign_ready, "kb_product": o.kb_product,
                       "headline": o.headline, "references": [REFERENCES[k].client for k in o.references],
                       "hold_reason": o.hold_reason} for o in OFFERINGS.values()],
        "references": [r.__dict__ for r in REFERENCES.values()],
    }
