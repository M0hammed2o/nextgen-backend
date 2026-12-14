# Mia knowledge base: evidence and maintenance

`admin_api/app/sales/knowledge_base.py` is the **only** source of product claims Mia makes. Its statuses come from a read-only, code-level inventory of each product's repository taken on 2026-11-24, where code beat documentation whenever they disagreed. KB version: `2026-11-24.1`.

## Rules

- **LIVE** capabilities are described as available, with their caveat.
- **BUILT_NOT_RELEASED**: "built and in testing, not available yet; I can't promise a date."
- **IN_DEVELOPMENT**: "in development; I can't promise it."
- **PLANNED** and **NOT_FOUND**: "not something it does today."
- **No prices.** `approved_price` is None for every product (see below). Mia always defers pricing to a consultant, and the reply guard blocks any figure.
- A question the KB can't answer is noted for a consultant ("I don't have a verified answer"), never guessed.
- **Changing a status or adding a price needs evidence.** Cite the commit, branch or document in this file, bump `KB_VERSION`, and for prices cite the `DECISIONS.md` entry that approved it. The unit tests enforce the honesty rules (`test_only_live_capabilities_are_described_as_available`, `test_no_price_figures_anywhere_in_mias_vocabulary`).

## Reply-guard rules that protect the KB (migration 0088)

- **Per-product prices.** A price is approved for one product at a time (`Product.approved_price`). A figure in a reply is allowed only if it is the one approved for the product the call is about, and only if no other product is named in the same reply; one approved price never unlocks a figure for another product. **No price is approved.** Approving one is an owner decision that must cite the `DECISIONS.md` entry; the tests use a monkeypatched copy of the KB, never the real one.
- **Claim allowlist.** A sentence asserting what the software does must be backed by a KB capability. Asserting a capability that is not LIVE (without the honest "not yet / in development / not something it does" wording) is `KB_CLAIM_NOT_PERMITTED`; asserting something no KB capability matches is `KB_CLAIM_UNKNOWN`. The guard replaces the reply and flags the call for review. It is keyword-based, so it is a backstop for a future model-backed engine, not a proof against paraphrase. Every KB answer, pitch, limitation and discovery question is tested against it.

## Version, evidence and freshness

`KB_VERSION` starts with the date the KB was last verified (`KB_VERIFIED_ON`); a unit test refuses a mismatch. `PRODUCT_EVIDENCE` gives per product the repositories inspected and the evidence (the table below, in code). `GET /admin/sales-assistant/knowledge-base` returns `version`, `freshness` (`verified_on`, `age_days`, `review_every_days = 30`, `next_review_due`, `stale`) and per-product `evidence`; the hand-off packet carries `kb_version` and `kb_stale`. A stale KB must be re-verified before any live pilot call.

## Refresh procedure (every 30 days, and before any live pilot call)

1. For each product, re-inventory the repository at its current head (routes, models, migrations, tests), exactly as in the 2026-11-24 inventory: **code beats documentation** when they disagree. Note the commit or branch inspected.
2. For each capability, set the status the evidence supports: LIVE only with working code in a deployed build; BUILT_NOT_RELEASED, IN_DEVELOPMENT, PLANNED or NOT_FOUND otherwise. Move a capability to LIVE only with cited evidence, never because a document says so. Update `say` and `caveat` to match.
3. Update `PRODUCT_EVIDENCE` (repos, evidence text) and the evidence table in this file with the commits inspected.
4. Bump **both** `KB_VERIFIED_ON` and `KB_VERSION` (`YYYY-MM-DD.n`).
5. Prices: leave `approved_price = None` unless the owner has approved one in `DECISIONS.md`; cite the entry.
6. Run `tests/test_sales_assistant_knowledge_unit.py` and `tests/test_sales_assistant_unit.py`. The first proves the guard never fires on the KB's own wording; the second proves the honesty invariants.
7. Record the refresh in `WORKLOG.md`. Calls store `kb_version` in `usage_json`, so a later review can tell which KB a call used.

## Evidence summary per product

| Product | Repo (local) | Stage | Main evidence | Why no price |
|---|---|---|---|---|
| Restaurant POS + WhatsApp AI (NextGen) | `v9/nextgen-*` (main + `integration/phase-b`) | In production with restaurants | Live WhatsApp orders and an iKhokha payment (`NEXTGEN_DEVELOPMENT_BACKUP.md` §2, `KNOWN_BUGS.md`). Multi-branch, Xero, offline, kiosk, live Uber feed, AI assistant and voice are only on unmerged branches. | R799 is owner-approved (DECISION-0061) but still listed as unconfirmed (`FINAL_REPORT_2026-11-23.md` §4.3); PayFast code charges a different amount; VAT status unknown. |
| Proplyst property management | `PropValt (Property App)` | Live web app; no confirmed paying customers; mobile apps unreleased | Live routes for properties, leases, rent, trust accounting, maintenance and inspections. The AI provider is a mock on main. No production WhatsApp messages. Utilities billing is NO-GO. | Plan prices in code conflict with a decision document. |
| Construction | `HMH-System` (one client, live), `Bevline` (prototype, not deployed) | Custom per-client build | Live purchasing, stock, AI document import (human-reviewed) and cost reports for one client. Tenders and QA/QC exist only in the undeployed prototype. | None exists (bespoke). |
| Fleet governance | `Enterprise Governance Platform` | Built and tested; demo data only | Gate inspections, licence/PrDP tracking, approvals and audit. GPS is simulated, fuel is an estimate, no maintenance module. | A price sheet exists but has never been billed. |
| Inventory | Restaurant inventory (live), HMH stock (live, one client), standalone GenBridge inventory (staging pilot) | Mixed | The standalone product says "NOT production-ready". Its document extraction stubs fail. It has no purchase orders. | None exists. |

## Owner decisions this exposed

1. **Brand.** Proplyst, fleet, construction and standalone inventory are marketed as **GenBridge** products, not NextGen Intelligence ones. The brief asks Mia to represent them for NextGen. Each product carries a `brand_note`. **Confirm how Mia should present them before any live pilot.**
2. **Pricing.** Approve a quotable price per product (with VAT treatment), or keep "a consultant confirms pricing".
3. **Marketing site.** The NextGen site's contact form discards submissions (`KNOWN_BUGS.md` BUG-0004), and it makes claims the code doesn't support: appointment booking, multi-language, kitchen display system, multi-branch and 24/7 uptime. Mia's KB does **not** repeat them. Leads Mia sends to the website would be lost until BUG-0004 is fixed.
