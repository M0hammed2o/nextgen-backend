"""
Mia's product knowledge base - the ONLY source of product claims she may make.

Every capability carries a status taken from a code-level inventory of each
product's repository on 2026-11-24 (docs/SALES_ASSISTANT_KNOWLEDGE_BASE.md
lists the evidence per row). Rules the dialogue engine applies:

- LIVE                -> may be described as available today (with its caveat).
- BUILT_NOT_RELEASED  -> "built and in testing, not available yet; no date promised".
- IN_DEVELOPMENT      -> "in development; I can't promise it".
- PLANNED / NOT_FOUND -> "not something it does today".

Pricing: NO price is approved for quoting on any product as of 2026-11-24
(conflicting or unconfirmed figures exist; see the doc). `approved_price` is
None everywhere, so Mia always defers pricing to a consultant. Setting a price
here is an owner decision and must cite the approving DECISIONS.md entry.

Brand: the restaurant product is NextGen Intelligence's own. Proplyst, fleet,
construction and standalone inventory are currently marketed under the
GenBridge brand; `brand_note` records this and the owner must confirm how Mia
should present them before any live pilot (OWNER ACTION in the pilot plan).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

LIVE = "LIVE"
BUILT_NOT_RELEASED = "BUILT_NOT_RELEASED"
IN_DEVELOPMENT = "IN_DEVELOPMENT"
PLANNED = "PLANNED"
NOT_FOUND = "NOT_FOUND"
AVAILABLE_STATUSES = {LIVE}

KB_VERSION = "2026-11-24.1"


@dataclass(frozen=True)
class Capability:
    key: str
    label: str
    status: str
    say: str                       # how Mia describes it (LIVE) or the honest status line
    keywords: tuple[str, ...] = ()
    caveat: str = ""


@dataclass(frozen=True)
class Product:
    key: str
    name: str
    one_liner: str
    stage: str
    industries: tuple[str, ...]
    keywords: tuple[str, ...]
    capabilities: tuple[Capability, ...]
    limitations: tuple[str, ...]
    discovery_questions: tuple[str, ...]
    brand_note: str = ""
    approved_price: str | None = None
    pricing_note: str = "Pricing is tailored and confirmed by a NextGen consultant."
    pitch: str = ""
    extra: dict = field(default_factory=dict)


C = Capability

PRODUCTS: dict[str, Product] = {
    "POS": Product(
        key="POS",
        name="Restaurant POS and WhatsApp AI ordering",
        one_liner="a WhatsApp AI ordering assistant, a touch-screen till, a manager dashboard and kitchen order screen for South African restaurants",
        stage="In production with restaurants.",
        industries=("restaurant", "takeaway", "cafe", "coffee", "pizza", "burger", "food", "bakery", "fast food", "franchise", "grill", "kitchen"),
        keywords=("pos", "till", "point of sale", "whatsapp order", "menu", "orders", "restaurant"),
        pitch="Customers order on WhatsApp in plain English, the order lands on your till and kitchen screen, and you see sales and stock in one dashboard.",
        capabilities=(
            C("whatsapp_ordering", "WhatsApp AI ordering", LIVE,
              "customers can order from your menu on WhatsApp, including options and add-ons, and the order goes straight to your staff",
              ("whatsapp", "order online", "online order", "chat"),
              "English only, it needs your own WhatsApp Business number, and Meta's message fees are yours."),
            C("notifications", "WhatsApp order-status notifications", LIVE,
              "customers get WhatsApp updates when the order is accepted, being prepared and ready",
              ("notification", "update", "status", "ready message"),
              "Order updates only, not marketing broadcasts."),
            C("till", "POS till", LIVE,
              "the till handles cash-up, refunds and voids, split payments, VAT and receipts",
              ("till", "pos", "point of sale", "cash up", "cashup", "refund", "split"), ""),
            C("payments", "Payments", LIVE,
              "you can take cash, record card and EFT payments, and send payment links through Yoco, PayFast, Stitch or iKhokha",
              ("card", "payment", "yoco", "payfast", "ikhokha", "stitch", "eft", "speedpoint", "card machine"),
              "Card machines are not integrated: you keep your own machine and staff record the payment."),
            C("inventory", "Inventory", LIVE,
              "inventory tracks ingredients and recipes, deducts stock per sale, and covers goods received, wastage and stocktakes",
              ("stock", "inventory", "ingredient", "recipe", "wastage", "stocktake"),
              "There are no purchase orders yet."),
            C("kitchen", "Kitchen order screen", LIVE,
              "the kitchen sees a live order queue and can print kitchen slips",
              ("kitchen", "kds", "kitchen display", "chef"),
              "It is a live order queue rather than a dedicated kitchen display system."),
            C("staff_permissions", "Staff permissions", LIVE,
              "staff log in with PINs under owner, manager or staff roles",
              ("staff", "permission", "role", "pin", "employee"), "Three fixed roles."),
            C("loyalty", "Loyalty", LIVE,
              "there is a points and rewards loyalty programme that works at the till",
              ("loyalty", "points", "rewards"), ""),
            C("digital_receipts", "Digital receipts", LIVE,
              "WhatsApp and payment-link orders get a WhatsApp text receipt",
              ("receipt", "digital receipt", "slip"), "No PDF receipts yet."),
            C("analytics", "Sales analytics", LIVE,
              "the dashboard shows sales summaries, top items and daily trends, with CSV export",
              ("report", "analytics", "sales report", "dashboard", "insight"), ""),
            C("delivery_csv", "Uber Eats and Mr D reconciliation", LIVE,
              "you can upload Uber Eats and Mr D reports to reconcile those sales",
              ("uber", "mr d", "mr delivery", "delivery app"),
              "This is CSV upload. Orders do not flow in automatically yet."),
            C("multi_branch", "Multiple branches", BUILT_NOT_RELEASED,
              "multi-branch management is built and in testing, but it is not available yet",
              ("branch", "branches", "multiple stores", "franchise", "locations")),
            C("xero", "Xero accounting", BUILT_NOT_RELEASED,
              "a Xero integration is built and in testing, but it is not available yet",
              ("xero", "accounting", "sage", "accountant")),
            C("offline", "Offline till", BUILT_NOT_RELEASED,
              "an offline till mode is in testing, but it is not available yet",
              ("offline", "load shedding", "loadshedding", "internet down", "no internet")),
            C("uber_live", "Live Uber Eats order feed", BUILT_NOT_RELEASED,
              "automatic Uber Eats order feeds are not available yet",
              ("uber integration",)),
            C("kiosk", "Self-order kiosk", BUILT_NOT_RELEASED,
              "a self-order kiosk is in testing, but it is not available yet", ("kiosk", "self order")),
            C("voice_ordering", "Phone ordering by AI", IN_DEVELOPMENT,
              "AI phone ordering is still a prototype", ("phone order", "voice order")),
            C("payroll", "Payroll", NOT_FOUND,
              "payroll and UIF are not part of the restaurant system", ("payroll", "uif", "wages", "salaries")),
            C("other_accounting", "Sage / Pastel / QuickBooks", NOT_FOUND,
              "there is no Sage, Pastel or QuickBooks integration; a Xero integration is in testing",
              ("sage", "pastel", "quickbooks", "quick books")),
            C("multilanguage", "Other languages", NOT_FOUND,
              "the ordering assistant works in English only today",
              ("zulu", "afrikaans", "language", "xhosa")),
        ),
        limitations=(
            "Your own WhatsApp Business number is needed, and Meta's fees are yours.",
            "Card machines are not integrated.",
            "Single location only for now.",
            "English-only ordering assistant.",
        ),
        discovery_questions=(
            "How do customers order from you at the moment, walk-in, phone, WhatsApp or delivery apps?",
            "What are you using for your till today?",
            "What takes up most of your time at the moment, orders, stock or reporting?",
        ),
        brand_note="NextGen Intelligence product.",
        pricing_note=("A monthly price exists in owner decisions but is not confirmed for quoting "
                      "(unconfirmed amount and VAT treatment). A consultant confirms pricing."),
    ),
    "PROPERTY": Product(
        key="PROPERTY",
        name="Proplyst property management",
        one_liner="a web-based property management system for owners and agencies: properties, tenants, leases, rent invoicing, trust accounting, maintenance and inspections",
        stage="Live web application; mobile apps not yet released.",
        industries=("property", "rental", "landlord", "letting", "estate agent", "agency", "body corporate", "trust", "real estate", "flats", "apartments"),
        keywords=("property", "tenant", "rent", "lease", "landlord", "units", "proplyst"),
        pitch="It keeps your properties, tenants, leases, rent invoices and maintenance in one place, with portals for owners and tenants.",
        capabilities=(
            C("portfolio", "Portfolios, properties and units", LIVE,
              "you manage properties and units in one portfolio", ("portfolio", "properties", "units", "buildings"),
              "Plans have property limits."),
            C("owner_types", "Individual, company and trust owners", LIVE,
              "owners can be individuals, companies or trusts, and agencies can manage for several owners",
              ("trust", "family trust", "owner types", "agency", "property manager"),
              "There is no separate family type; families use multiple owners on one account."),
            C("tenants_portals", "Tenants, owners and portals", LIVE,
              "there are tenant and owner records, a tenant portal and an owner portal",
              ("tenant", "landlord", "portal"), "The owner portal is on the higher plans."),
            C("leases", "Applications and leases", LIVE,
              "you can take applications and manage leases from templates", ("lease", "application", "contract"), ""),
            C("rent_billing", "Rent and billing", LIVE,
              "it handles rent schedules, invoices, payment tracking and bank-transaction matching",
              ("rent", "billing", "invoice", "arrears", "payment"),
              "Tenants report payments; rent is not collected online by card or debit order."),
            C("trust_accounting", "Trust accounting and owner statements", LIVE,
              "it produces trust accounting, owner statements and a tax pack",
              ("trust account", "statement", "accounting", "tax"), "It does not replace your accountant's sign-off."),
            C("maintenance", "Maintenance requests", LIVE,
              "tenants can log maintenance requests that become tickets you assign to vendors",
              ("maintenance", "repair", "ticket", "plumber"), ""),
            C("inspections", "Inspections", LIVE,
              "you can run property inspections", ("inspection", "move in", "move out"), ""),
            C("reports", "Property reports", LIVE,
              "there are portfolio and property reports", ("report",), ""),
            C("smart_utilities", "Smart utilities and meter readings", BUILT_NOT_RELEASED,
              "smart utility monitoring is in testing, and meter-based billing is not available",
              ("meter", "utilities", "electricity", "water", "prepaid", "smart meter")),
            C("whatsapp_tenant", "WhatsApp tenant communication", BUILT_NOT_RELEASED,
              "WhatsApp tenant messaging is built but not switched on yet; today it uses in-app and email notifications",
              ("whatsapp",)),
            C("ai_assistant", "AI assistance", IN_DEVELOPMENT,
              "an AI assistant is in development and not available yet", ("ai", "assistant", "chatbot")),
            C("mobile_apps", "Mobile apps", BUILT_NOT_RELEASED,
              "the mobile apps are not publicly released; it is a web app today", ("app", "android", "iphone", "ios")),
        ),
        limitations=(
            "Rent is not collected online by card or debit order.",
            "WhatsApp messaging and the AI assistant are not live.",
            "Smart-meter billing is not available.",
            "Web app only for now.",
        ),
        discovery_questions=(
            "Roughly how many properties or units do you manage?",
            "How are you tracking rent and maintenance at the moment?",
            "Are you managing your own portfolio, a family trust, or for other owners?",
        ),
        brand_note="Currently marketed under the GenBridge brand. Owner to confirm presentation before any live pilot.",
        pricing_note="Plan prices exist in code but conflict with a decision document. A consultant confirms pricing.",
    ),
    "CONSTRUCTION": Product(
        key="CONSTRUCTION",
        name="Construction management systems",
        one_liner="custom construction operations software covering purchasing, materials, stock, document processing and project cost reporting",
        stage="Custom build in production for one construction client; implemented per customer.",
        industries=("construction", "contractor", "civils", "building", "builder", "engineering", "fabrication", "plumbing contractor"),
        keywords=("construction", "site", "project", "purchase order", "boq", "materials", "contractor"),
        pitch="We build construction operations systems around how your company actually works, for example purchasing from request to payment, site stock and project cost reports.",
        capabilities=(
            C("purchasing", "Purchasing workflow", LIVE,
              "a purchasing workflow from material request to quote, purchase order, delivery, invoice and payment",
              ("purchase", "purchasing", "procurement", "po", "quote", "supplier"),
              "It is running for one client and is implemented per customer."),
            C("materials", "Materials and bills of quantities", LIVE,
              "materials, bills of quantities and BOQ templates", ("boq", "materials", "quantities"),
              "Implemented per customer."),
            C("stock", "Site and warehouse stock", LIVE,
              "warehouse stock with a full movement history and transfers between sites",
              ("stock", "inventory", "warehouse", "store"), "Implemented per customer."),
            C("documents", "Document processing", LIVE,
              "AI-assisted reading of invoices and delivery notes, always checked by a person",
              ("invoice", "document", "delivery note", "scan", "paperwork"),
              "A person reviews every extracted document."),
            C("financial_reporting", "Project financial reporting", LIVE,
              "project cost summaries, payment reports and procurement analytics",
              ("cost", "report", "financial", "budget"), "It is not an accounting package."),
            C("progress_claims", "Progress claims and programme", LIVE,
              "progress claims, a project programme and weekly plans", ("claim", "programme", "gantt", "schedule"),
              "Implemented per customer."),
            C("tenders", "Tendering and estimating", IN_DEVELOPMENT,
              "tendering and estimating tools are in development", ("tender", "estimate", "estimating")),
            C("qaqc", "QA/QC", IN_DEVELOPMENT,
              "quality control tools are in development", ("quality", "qa", "qc", "ncr", "inspection")),
            C("payroll", "Payroll", PLANNED, "payroll is not something we offer today", ("payroll", "wages")),
        ),
        limitations=(
            "Each construction system is a customer-specific implementation project, not an off-the-shelf package.",
            "Tendering and QA/QC tools are not yet deployed.",
        ),
        discovery_questions=(
            "What kind of construction work does your company do?",
            "How are you handling purchasing and site stock at the moment?",
            "What is the biggest operational headache on your projects right now?",
        ),
        brand_note="Marketed as GenBridge Construction. Owner to confirm presentation before any live pilot.",
        pricing_note="No pricing exists: it is scoped per project by a consultant.",
    ),
    "FLEET": Product(
        key="FLEET",
        name="Fleet governance",
        one_liner="gate-controlled vehicle movement governance: departures and returns, inspections with photo evidence, driver and vehicle compliance, approvals and an audit trail",
        stage="Built and tested on demonstration data; no customer deployment yet.",
        industries=("fleet", "logistics", "transport", "trucking", "courier", "haulage", "bus", "taxi", "delivery fleet", "vehicles"),
        keywords=("fleet", "vehicle", "driver", "truck", "licence", "gate", "inspection"),
        pitch="It controls every vehicle movement through the gate, with inspections, photo evidence, driver and licence compliance and a full audit trail. I can show it on demonstration data.",
        capabilities=(
            C("records", "Fleet, vehicle and driver records", BUILT_NOT_RELEASED,
              "vehicle and driver records with assignments", ("vehicle", "driver", "records", "register"),
              "Built and tested; shown on demonstration data."),
            C("inspections", "Vehicle inspections", BUILT_NOT_RELEASED,
              "guided gate inspections with photo evidence, comparing departure and return",
              ("inspection", "check", "damage", "photo"), "Built and tested; shown on demonstration data."),
            C("licences", "Licence and permit tracking", BUILT_NOT_RELEASED,
              "licence, PrDP, licence disc and roadworthy expiry tracking",
              ("licence", "license", "prdp", "permit", "roadworthy", "disc", "expiry"),
              "Expiry alerts show in the system; they are not sent by SMS or WhatsApp."),
            C("governance", "Governance workflows", BUILT_NOT_RELEASED,
              "movement authorisations, exception approvals, investigations and an audit trail",
              ("approval", "governance", "audit", "authorisation", "investigation", "theft", "control"),
              "Built and tested; shown on demonstration data."),
            C("reporting", "Operational reporting", BUILT_NOT_RELEASED,
              "dashboards with CSV and PDF exports", ("report", "dashboard"), "Built and tested."),
            C("gps", "GPS / tracker integration", PLANNED,
              "tracker integrations are not connected yet; they would need your tracking provider's authorised access",
              ("gps", "tracker", "tracking", "cartrack", "ctrack", "netstar", "mix telematics", "telematics")),
            C("fuel", "Fuel records", IN_DEVELOPMENT,
              "fuel transaction tracking is not available; there is only an estimate",
              ("fuel", "diesel", "petrol", "fuel card")),
            C("maintenance", "Fleet maintenance", NOT_FOUND,
              "fleet maintenance scheduling is not something it does today", ("maintenance", "service", "workshop")),
        ),
        limitations=(
            "No live customer deployment yet: demonstrations use demonstration data.",
            "Tracker, fuel transaction and maintenance features are not available.",
            "It needs a connection; it does not work offline.",
        ),
        discovery_questions=(
            "Roughly how many vehicles and drivers do you run?",
            "How do you control vehicles leaving and returning at the moment?",
            "Are licence and roadworthy expiries a problem for you?",
        ),
        brand_note="Marketed under the GenBridge brand. Owner to confirm presentation before any live pilot.",
        pricing_note="A price sheet exists but has never been billed; a consultant confirms pricing.",
    ),
    "INVENTORY": Product(
        key="INVENTORY",
        name="Inventory and purchasing systems",
        one_liner="stock control tailored to the business: stock items, suppliers, movements and multi-location stock, built around your process",
        stage="Inventory runs inside our restaurant and construction systems; the standalone product is in pilot testing.",
        industries=("retail", "shop", "store", "wholesale", "distributor", "warehouse", "manufactur", "hardware", "supplier", "butchery"),
        keywords=("stock", "inventory", "warehouse", "purchase", "supplier", "stock take"),
        pitch="We tailor inventory systems to how your business actually runs: stock, suppliers, movements and stock across locations.",
        capabilities=(
            C("stock", "Stock management", LIVE,
              "stock tracking with a full movement history, running today inside our restaurant and construction systems",
              ("stock", "inventory", "items"), "The standalone inventory product is still in pilot testing."),
            C("suppliers", "Supplier records", LIVE,
              "supplier records and goods received", ("supplier", "vendor", "goods received"), ""),
            C("multi_location", "Multi-location stock", LIVE,
              "multi-site warehouses and transfers in our construction system", ("location", "warehouse", "site", "branch", "transfer"),
              "Implemented per customer."),
            C("purchase_orders", "Purchase orders", LIVE,
              "purchase orders, in our construction purchasing workflow", ("purchase order", "po", "ordering"),
              "Not in the restaurant or standalone inventory product."),
            C("documents", "Document and invoice uploads", LIVE,
              "invoice and delivery-note uploads, with AI-assisted reading checked by a person, in our construction system",
              ("invoice", "document", "upload", "scan"), "Automated extraction is not working in the standalone product."),
            C("valuation", "Stock valuation", BUILT_NOT_RELEASED,
              "stock valuation at standard cost is in the standalone product, which is in pilot testing",
              ("valuation", "value", "fifo", "average cost"), "No FIFO or weighted-average costing."),
            C("traceability", "Manufacturing traceability", BUILT_NOT_RELEASED,
              "production and batch traceability is in pilot testing", ("traceability", "batch", "lot", "barcode")),
        ),
        limitations=(
            "The standalone inventory product is in pilot testing, not production.",
            "Systems are tailored to each customer's process.",
        ),
        discovery_questions=(
            "What kind of stock do you hold, and across how many locations?",
            "How are you tracking stock and purchasing today?",
            "Where do stock problems cost you the most?",
        ),
        brand_note="Standalone inventory is marketed under GenBridge. Owner to confirm presentation before any live pilot.",
        pricing_note="No pricing exists: it is scoped per customer by a consultant.",
    ),
}


def get_product(key: str) -> Product:
    return PRODUCTS[key]


def detect_product(text: str) -> str | None:
    """Best product match for a free-text business description, or None."""
    t = f" {text.lower()} "
    best, best_score = None, 0
    for key, p in PRODUCTS.items():
        score = 3 * sum(1 for w in p.industries if w in t) + sum(1 for w in p.keywords if w in t)
        if score > best_score:
            best, best_score = key, score
    return best


def _question_segment(text: str) -> str | None:
    """The sentence that carries the question, e.g. "Can it take card payments?" in
    "Taking WhatsApp orders by hand is a mess. Can it take card payments?"."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    asked = [p for p in parts if p.endswith("?") or re.match(r"(can|does|do|is|are|will|what|how)\b", p, re.I)]
    return asked[-1] if asked and len(parts) > 1 else None


def find_capability(product_key: str | None, text: str) -> tuple[Product, Capability] | None:
    """The capability a question is about: the current product first, then any product.
    The question sentence is searched before the whole utterance, so context the
    prospect gave first ("WhatsApp orders are a mess") can't hijack the answer."""
    low = text.lower()
    # Another product is only answered for when the prospect names it (its industry or
    # product words); otherwise a stray word like "company" would answer for Proplyst.
    named = [k for k, p in PRODUCTS.items() if k != product_key and _mentions(low, p.keywords + p.industries)]
    order = ([product_key] if product_key else list(PRODUCTS)) + named
    segments = [s for s in (_question_segment(text), text) if s]
    for seg in segments:
        t = seg.lower()
        for key in dict.fromkeys(order):
            p = PRODUCTS[key]
            hit = max(((len(kw), c) for c in p.capabilities for kw in c.keywords if _mentions(t, (kw,))),
                      key=lambda x: x[0], default=None)
            if hit:
                return p, hit[1]
    return None


def _mentions(text: str, words) -> bool:
    return any(re.search(rf"\b{re.escape(w)}", text) for w in words)


def describe_capability(cap: Capability) -> str:
    if cap.status in AVAILABLE_STATUSES:
        line = f"Yes, {cap.say}."
        return f"{line} {cap.caveat}".strip() if cap.caveat else line
    if cap.status == BUILT_NOT_RELEASED:
        return f"Not yet: {cap.say}."
    if cap.status == IN_DEVELOPMENT:
        return f"Not yet: {cap.say}, so I can't promise it."
    return f"No, {cap.say}."


def as_dict(now=None) -> dict:
    """Read-only view for the admin UI (what Mia is allowed to say)."""
    return {
        "version": KB_VERSION,
        "freshness": freshness(now),
        "products": [
            {
                "key": p.key, "name": p.name, "one_liner": p.one_liner, "stage": p.stage, "evidence": PRODUCT_EVIDENCE.get(p.key),
                "brand_note": p.brand_note, "approved_price": p.approved_price, "pricing_note": p.pricing_note,
                "limitations": list(p.limitations), "discovery_questions": list(p.discovery_questions),
                "capabilities": [
                    {"key": c.key, "label": c.label, "status": c.status, "say": c.say, "caveat": c.caveat}
                    for c in p.capabilities
                ],
            }
            for p in PRODUCTS.values()
        ],
    }


# ── Version, evidence and freshness ──────────────────────────────────────────
# The refresh procedure is in docs/SALES_ASSISTANT_KNOWLEDGE_BASE.md ("Refresh procedure"). In short: re-inventory each
# product repository, change statuses only with cited evidence, then bump KB_VERSION and KB_VERIFIED_ON TOGETHER (a unit
# test refuses a version whose date differs from KB_VERIFIED_ON). The admin UI shows `freshness`; once the KB is older than
# KB_REVIEW_EVERY_DAYS it is flagged stale and a person must re-verify it before any live pilot call.
KB_VERIFIED_ON = "2026-11-24"
KB_REVIEW_EVERY_DAYS = 30

PRODUCT_EVIDENCE: dict[str, dict] = {
    "POS": {"repos": ["v9/nextgen-* (main + integration/phase-b)"], "verified_on": KB_VERIFIED_ON,
            "evidence": "Live WhatsApp orders and an iKhokha payment (NEXTGEN_DEVELOPMENT_BACKUP.md section 2, KNOWN_BUGS.md); multi-branch, "
                        "Xero, offline, kiosk, live Uber feed, AI assistant and voice exist only on unmerged branches."},
    "PROPERTY": {"repos": ["PropValt (Property App)"], "verified_on": KB_VERIFIED_ON,
                 "evidence": "Live routes for properties, leases, rent, trust accounting, maintenance and inspections; the AI provider is a mock on "
                             "main; no production WhatsApp messages; utilities billing is NO-GO."},
    "CONSTRUCTION": {"repos": ["HMH-System (one client, live)", "Bevline (prototype, not deployed)"], "verified_on": KB_VERIFIED_ON,
                     "evidence": "Live purchasing, stock, AI document import (human-reviewed) and cost reports for one client; tenders and QA/QC "
                                 "exist only in the undeployed prototype."},
    "FLEET": {"repos": ["Enterprise Governance Platform"], "verified_on": KB_VERIFIED_ON,
              "evidence": "Gate inspections, licence/PrDP tracking, approvals and audit built and tested on demonstration data; GPS is simulated, "
                          "fuel is an estimate, no maintenance module."},
    "INVENTORY": {"repos": ["restaurant inventory (live)", "HMH stock (live, one client)", "standalone GenBridge inventory (staging pilot)"],
                  "verified_on": KB_VERIFIED_ON,
                  "evidence": "The standalone product states it is NOT production-ready; its document extraction stubs fail; it has no purchase orders."},
}


def freshness(now=None) -> dict:
    """How old the knowledge base is. `stale` once it is past KB_REVIEW_EVERY_DAYS since it was last verified."""
    from datetime import date, datetime, timedelta, timezone
    today = (now or datetime.now(timezone.utc)).date()
    verified = date.fromisoformat(KB_VERIFIED_ON)
    age = (today - verified).days
    return {"version": KB_VERSION, "verified_on": KB_VERIFIED_ON, "age_days": age, "review_every_days": KB_REVIEW_EVERY_DAYS,
            "next_review_due": (verified + timedelta(days=KB_REVIEW_EVERY_DAYS)).isoformat(), "stale": age > KB_REVIEW_EVERY_DAYS}


# ── Reply guard support: prices and claims ───────────────────────────────────

PRICE_FIGURE = re.compile(
    r"\bR\s?\d|\d[\d ,.]*\s?(rand|rands|zar)\b|\bzar\s?\d|\$\s?\d|"
    r"\d+\s?(per|a|/)\s?(month|mo|year|annum)\b|\d+\s?(monthly|annually|p/m)\b|"
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
    r"hundred|thousand)\b[\w\s,-]{0,60}?\b(rand|rands|zar)\b", re.IGNORECASE)
_NUMBER = re.compile(r"\d[\d ,.]*\d|\d")


def _norm_number(raw: str) -> str:
    n = raw.replace(" ", "").replace(",", "")
    return n[:-3] if n.endswith(".00") else n


def _product_named(text: str, p: Product) -> bool:
    low = text.lower()
    first = p.name.split()[0].lower()
    return bool(re.search(rf"\b({re.escape(p.key.lower())}|{re.escape(first)})\b", low))


def price_violation(reply: str, product_key: str | None) -> bool:
    """True when the reply quotes a figure it may not. A price is approved PER PRODUCT: a figure is allowed only if it is
    the one approved for the product this call is about, and only when no other product is named alongside it, so one
    approved price never unlocks figures for a different product."""
    figures = list(PRICE_FIGURE.finditer(reply))
    if not figures:
        return False
    focus = PRODUCTS.get(product_key or "")
    if focus is None or not focus.approved_price:
        return True
    approved = {_norm_number(n) for n in _NUMBER.findall(focus.approved_price)}
    numbers = list(_NUMBER.finditer(reply))
    for m in figures:
        # The whole figure ("1 500", "799"), not the few characters the marker regex happened to match: the first number
        # that reaches past the start of the match.
        number = next((n for n in numbers if n.end() > m.start()), None)
        if number is None or _norm_number(number.group(0)) not in approved:
            return True
    return any(_product_named(reply, p) for k, p in PRODUCTS.items() if k != focus.key)


_SENTENCES = re.compile(r"(?<=[.!?])\s+")
_SHORT_KEYWORDS = {"pos", "kds", "uif", "boq", "gps", "prdp", "ncr", "ios"}
_ASSERTS = re.compile(r"\b(yes,? (we|it|the|our|you|customers|there|inventory)|we (do|can|offer|have|support|handle|cover)|it (does|can|has|supports|offers|handles|integrates|"
                      r"connects|includes|tracks|comes with)|you can|customers can|comes with|is available|are available|"
                      r"available (now|today)|supports?|integrates? with|connects? to|includes?|offers?|provides?|handles?|tracks?)\b", re.IGNORECASE)
_HEDGE = re.compile(r"\b(not yet|isn'?t|is not|aren'?t|are not|can'?t|cannot|can not|no,|not something|not available|in development|"
                    r"in testing|prototype|don'?t|doesn'?t|do not|does not|planned|not part of|not connected|not switched on|"
                    r"not publicly|unavailable|no date|would need|not today|only an estimate|not integrated)\b", re.IGNORECASE)
_CLAIM_SUBJECT = re.compile(r"\b(it|this|our (software|system|product|platform|app)|the (system|software|platform|app|till|product)|nextgen)"
                            r"\s+(can|does|supports?|integrates? with|connects? to|includes?|offers?|handles?|provides?|has|tracks?|works? with)\b",
                            re.IGNORECASE)


# Statements about Mia herself ("I'm an AI assistant", "I can note that") are not claims about the software.
_ABOUT_MIA = re.compile(r"^\W*(yes,?\s+|sure,?\s+|of course,?\s+)?i('m| am|'ll|'d|'ve| can| will| have| would)\b", re.IGNORECASE)


def _kw_pattern(kw: str):
    return re.compile(rf"\b{re.escape(kw)}\w*", re.IGNORECASE) if (len(kw) >= 4 or kw in _SHORT_KEYWORDS) else None


_CAP_PATTERNS: list[tuple[str, Capability, list]] = []   # filled lazily: (product key, capability, [compiled keyword patterns])


def _capability_patterns():
    if not _CAP_PATTERNS:
        for key, p in PRODUCTS.items():
            for c in p.capabilities:
                pats = [pt for pt in (_kw_pattern(k) for k in (c.keywords + (c.label,))) if pt is not None]
                _CAP_PATTERNS.append((key, c, pats))
    return _CAP_PATTERNS


def claim_violations(reply: str, product_key: str | None = None) -> list[str]:
    """The allowlist: a sentence that ASSERTS what the software does must be backed by the knowledge base.
    - KB_CLAIM_NOT_PERMITTED: it asserts (without the honest "not yet / in development / not something it does" wording) a
      capability whose status is not LIVE.
    - KB_CLAIM_UNKNOWN: it asserts something about the software that matches no capability in the knowledge base at all.
    Questions, the consultant hand-off and honest "not available" wording are never flagged. Capabilities are resolved for
    the product the call is about (and any product named in the sentence), like find_capability()."""
    out: list[str] = []
    for sentence in _SENTENCES.split(reply):
        low = sentence.lower()
        if "?" in sentence or _HEDGE.search(low) or _ABOUT_MIA.search(low):
            continue
        if not (_ASSERTS.search(low) or _CLAIM_SUBJECT.search(low)):
            continue
        named = {k for k, p in PRODUCTS.items() if _product_named(low, p)}
        scope = ({product_key} | named) if product_key else named      # no product in focus: only products the sentence names
        hit = [(k, c) for k, c, pats in _capability_patterns() if k in scope and any(pt.search(low) for pt in pats)]
        if any(c.status not in AVAILABLE_STATUSES for _, c in hit):
            out.append("KB_CLAIM_NOT_PERMITTED")
        elif not hit and _CLAIM_SUBJECT.search(low):
            anywhere = any(pt.search(low) for _, _, pats in _capability_patterns() for pt in pats)
            if not anywhere:
                out.append("KB_CLAIM_UNKNOWN")
    return list(dict.fromkeys(out))
