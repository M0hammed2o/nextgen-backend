# Online ordering (public storefront)

Status (2026-12-14): built and tested **locally only**. Not pushed, not deployed, no production migration.
`order.nextgenintelligence.co.za` is a **proposed** host; no DNS or hosting has been configured.

## 1. What it is

A guest, mobile-first ordering page per tenant at `/{slug}` (for example `/ai-cha`). There is no customer
account and no app. The customer opens the link or scans the QR code, browses the branded menu, picks
sizes/options/extras, adds special instructions, enters a name (phone optional), chooses **cash or card at
collection**, and submits. They get a collection order number and a tracking page at
`/{slug}/order/{token}` that refreshes itself every 10 seconds.

Payment is never taken online and an order is never marked paid on submit. Online payment links are not
offered: no supported provider is wired into this flow yet, so the option is hidden (see §9).

## 2. Architecture

```
customer phone ──> static SPA (repo nextgen-online-ordering, Vercel/Render static, R0)
                     │  GET  /v1/online/{slug}/menu
                     │  POST /v1/online/{slug}/orders
                     │  GET  /v1/online/track/{token}
                     ▼
backend (existing FastAPI app, routes_online_ordering.py)
   slug ──> Business (must be active + online_ordering_enabled)
   lines ──> backend/app/pos/pricing.py resolve_pos_items ──> shared/pricing/engine.py (+ VAT engine)
   order ──> orders (source WEB, UNPAID, PICKUP) + order_items + order_events
             + inventory/ledger.post_sale_consumption (when the tenant has inventory on)
             + online_orders (idempotency key, request hash, tracking token)
             + Redis "orders:{business_id}" new_order event (existing live-order channel)
staff till ──> existing /v1/business/orders list + status + payment endpoints (unchanged lifecycle)
manager   ──> /v1/business/online-ordering/* (settings, QR, summary) + /v1/business/orders?source=WEB
```

Nothing is duplicated: there is no second order table, pricing path, ticket system or stock ledger. A WEB
order is an ordinary `orders` row; the existing cancel path (`routes_orders.update_order_status` →
`inventory/cancellation.py`) reverses its stock exactly as it does for WhatsApp orders. On this production
line (origin/main) kitchen slips are printed by staff from the order screen, so a web order creates no
ticket by itself and cannot create a duplicate one.

## 3. Endpoints

Public (no auth, CORS must allow the storefront origin):

| Method | Path | Notes |
|---|---|---|
| GET | `/v1/online/{slug}/menu` | Name, logo, brand colours, status (OPEN/PAUSED/CLOSED), prep minutes, payment methods, VAT-exclusive rate, active categories, active items (with enabled option groups/options only) and their active add-ons. 404 `STOREFRONT_NOT_FOUND` for unknown **and** switched-off slugs (same answer). 120/min per IP. |
| POST | `/v1/online/{slug}/orders` | Body: `idempotency_key`, `customer_name`, optional `customer_phone`, `payment_method` (CASH/CARD), `items[]` (`menu_item_id`, `quantity`, `selected_option_ids`, `add_on_ids`, `special_instructions`), optional `special_instructions`, optional `expected_total_cents`, honeypot `website`. Any price/total/business_id field sent is ignored. 201 with order number + tracking token; same key + same body replays (`replayed: true`); same key + different body 409 `IDEMPOTENCY_KEY_REUSED`; total differs from `expected_total_cents` 409 `PRICE_CHANGED` (nothing written); paused/closed 409 `STORE_NOT_ACCEPTING_ORDERS`; inactive item/add-on/option or missing required option 422. 10/min per IP and 600/min per store (charged only for real, accepting stores). |
| GET | `/v1/online/track/{token}` | Order number, status + label, payment status + label (separate), first name only, items, totals, ETA. `Cache-Control: private, no-store`, `Referrer-Policy: no-referrer`. 120/min per IP. |

Manager (JWT, OWNER/MANAGER, `business_id` from the token only):

| Method | Path | Notes |
|---|---|---|
| GET/PATCH | `/v1/business/online-ordering/settings` | `enabled`, `paused`, `hours` (same shape as `business_hours`) or `use_business_hours`, `payment_methods` (CASH/CARD), `prep_minutes` (1-240). Every change writes an `online_ordering.settings_updated` audit event. The slug is **not** editable here (a freed slug could be claimed by another tenant and capture its printed QR codes); a platform admin sets it via the admin API. |
| GET | `/v1/business/online-ordering/qr.png?scale=` / `qr.svg` | QR of the public link (segno, error correction M). |
| GET | `/v1/business/online-ordering/summary?days=` | Online (WEB) vs in-person (POS/WhatsApp/manual/admin) orders and sales; cancelled/voided/refunded excluded; marketplace excluded. |
| GET | `/v1/business/orders?source=WEB` | New optional filter on the existing list. |

Status labels: NEW → Received, ACCEPTED → Accepted, IN_PROGRESS → Preparing, READY → Ready,
COLLECTED/COMPLETED/DELIVERED → Completed, CANCELLED → Cancelled. Payment: UNPAID/PENDING → "Pay at collection",
PAID → "Paid".

## 4. Settings (per tenant) and migration

Migration `0058a_online_ordering` (down_revision `0058_business_menu_images`, production's head):

| Column (businesses) | Default | Meaning |
|---|---|---|
| `online_ordering_enabled` | false | Storefront on/off. **Off for every existing business.** |
| `online_ordering_paused` | false | Menu still visible, orders refused. |
| `online_ordering_hours` | NULL | NULL = follow `business_hours`; both empty = always open. Fails closed on unreadable hours. |
| `online_ordering_payment_methods` | `["CASH","CARD"]` | Methods offered at collection. |
| `online_ordering_prep_minutes` | 15 (CHECK 1-240) | Shown to customers; sets `estimated_ready_at`. |

New table `online_orders` (`business_id`, `order_id` unique, `idempotency_key` unique per business,
`request_hash`, `tracking_token` unique). `orders.source` gains the value `WEB` (plain String, no CHECK; added
to `IN_STORE_ORDER_SOURCES` so till/analytics treat it as an in-store sale).

Reversible: `alembic downgrade 0058_business_menu_images` drops the table and the five columns (verified
down → up on the local `rd_online` database). Downgrading after real web orders exist deletes their
`online_orders` rows (tracking links stop working); the orders themselves stay.

**Chain:** the unreleased `release/souk-2026` runs 0059 → 0100. If the release ships first, change this
file's `down_revision` to the release head before deploying (the migration touches nothing the release changes).

## 5. Security and tenant isolation

- Tenant comes only from the slug; every later query uses that business's id. Item, add-on and option ids
  from another tenant fail (404/422) and write nothing (tested).
- The server prices every line; client price fields are ignored, and `expected_total_cents` only ever causes
  a refusal, never a different charge.
- Inactive items, items in inactive categories, inactive add-ons, disabled option groups and disabled options
  are hidden from the menu **and** refused at submit (the POS resolver alone would accept an option in a
  disabled group; the public route adds that check).
- Idempotency: unique `(business_id, idempotency_key)`; concurrent duplicates resolve to one order (tested
  with 5 parallel submits). The storefront keeps one key per checkout attempt across retries.
- Tracking token: 32 random bytes (`secrets.token_urlsafe`), the only public lookup key; not in staff
  responses; format-checked before any query; no-store, no-referrer.
- Spam: honeypot field, per-IP and per-tenant limits (slowapi on the existing Redis limiter, fixed scopes so
  a path parameter cannot multiply buckets, BUG-0077), input length limits, max 30 lines × 50 quantity.
- The storefront sends `credentials: "omit"` and never holds a JWT.
- The tracking token is redacted from access logs by the same path pattern as the receipt token (BUG-0076 pattern, `core/middleware.py`).
- Free text (name, notes) has control, zero-width and bidi-override characters stripped; option selections are capped (20 entries, 64 chars).
- Per-store ceiling (BUG-0292, fixed): 600 new orders/min per store, charged only after the store is found, the honeypot passed and the request is not a replay; plus 10/min per IP.

## 6. POPIA notes

- Collected: a name for collection (required) and a phone number (optional, only for problems with the
  order). Stored on the order like any other channel. No account, no email, no address, no marketing consent,
  no cookies; the storefront uses sessionStorage (cart, checkout key) and localStorage (last tracking link) on
  the customer's own device only.
- The tracking page shows the first name only, never the phone number, and never per-item notes (they can hold allergy/health details).
- Purpose limitation: the phone is shown to staff on the order; it is not added to the WhatsApp customer
  list or used for marketing.
- Retention follows the existing order retention (none is defined platform-wide yet; same gap as every
  channel). The tenant is the responsible party; NextGen is the operator. A privacy notice line on the
  checkout page is still needed before production (see §10).

## 7. Deployment (not done; for the owner)

1. Backend: merge `feat/online-ordering`; Render installs `segno` from requirements.txt. Set env
   `ONLINE_ORDERING_PUBLIC_BASE_URL=https://order.nextgenintelligence.co.za` and add that origin to
   `ALLOWED_ORIGINS`. The migration runs with the normal boot migration. Every business stays OFF.
2. Storefront (`v9/nextgen-online-ordering`, needs its own GitHub repo): Vercel project (Vite preset,
   `npm run build`, output `dist`, env `VITE_API_BASE_URL=https://api.nextgenintelligence.co.za`;
   `vercel.json` already rewrites every path to `index.html`) **or** Render static site (`render.yaml` included).
3. DNS: CNAME `order` → the Vercel/Render target, then add the domain in that host (TLS is automatic).
4. Staff and manager: merge their `feat/online-ordering-web` branches (Vercel redeploys).
5. Enable per tenant from Manager → Online Ordering, print the QR poster.

Rollback: switch the tenant off (instant, no deploy); revert the storefront deploy; revert the backend
commit and, only if needed, `alembic downgrade 0058_business_menu_images` (loses tracking links, keeps orders);
remove the DNS record.

## 8. Cost

Target R0 extra per month (Derived, not billed yet): the storefront is ~55 KB gzipped static files on the
existing free Vercel/Render tier; the API runs inside the existing backend; QR codes are generated by a
pure-Python library; no AI, no paid service, no SMS/email. Unknown: Vercel/Render free-tier bandwidth limits
at real traffic (settle by checking the host's usage page after launch).

## 9. Not built / limits

- Online payment links (only when a tenant has a supported provider configured) are not implemented; the
  storefront offers cash/card at collection only.
- No push/SMS/WhatsApp notification to the customer; the tracking page polls.
- No per-item "sold out" flag beyond `is_active` (the existing catalogue has none).
- Delivery and scheduled (later-today) orders are out of scope.

## 10. Before production

Owner review of the checkout privacy notice (added) and copy; owner review of copy; real-device test on a slow network; decide
whether managers or only super admins may switch the module on (built: owner/manager, per the requirement);
re-chain the migration if the release ships first.

## 11. Local demo and tests

Demo kit: `C:\Users\junsm\Downloads\NextGen-Client-AiCHA\online_ordering_demo\` (`scripts/demo.py up|stop`,
`scripts/journey.js`, `scripts/qr_export.py`). Tests: `tests/integration/test_online_ordering_realdb.py`
(31 real-Postgres tests over HTTP), plus the storefront's `npx vitest run`.

Deployment package: docs/ONLINE_ORDERING_DEPLOYMENT.md.

## 12. Locations and custom domains (2026-12-16, migration 0058b)
- One business, several **locations** sharing one catalogue (`business_locations`). A location has its own slug,
  name, address label, online on/off, pause, hours and prep time; a business-level pause pauses all of them.
- Public: `GET /online/{slug}/menu?location=<loc>` returns `locations[]` and the selected `location`; without
  `?location` at a multi-location business the status is `CHOOSE_LOCATION`. `POST /online/{slug}/orders` takes
  `location_slug`, **required** when the business has active locations. It must be one of THAT business's active
  locations (`LOCATION_NOT_FOUND` 404 otherwise, including another tenant's slug), and that location must be enabled,
  unpaused and open (`STORE_NOT_ACCEPTING_ORDERS` 409, reason PAUSED / UNAVAILABLE / CLOSED). The order is written with
  that `location_id`; there is no fallback to another location. `location_slug` is part of the idempotency request
  hash, so re-using a key for another location is `IDEMPOTENCY_KEY_REUSED`.
- `GET /online/resolve?domain=<host>` (or the Origin header): hostname -> storefront slug + locations, from
  **verified** `business_domains` rows only (a `www.` prefix falls back to the bare domain). Tenant resolution stays
  server-side; the slug is public data.
- Tracking response and the staff `OrderResponse` carry the location (`location` / `location_id`, `location_name`).
  `location_name` is a column_property read through `Order.safe_location_name`, so serialising never lazy-loads.
- Per-location stock is NOT built (Friday scope). It attaches later as a nullable `location_id` on the stock ledger
  plus a per-location availability check in `_check_lines_public`; the storefront already revalidates the cart
  against the chosen location's menu.
- Locations and domains are inserted by a platform admin (SQL; no manager UI yet).
