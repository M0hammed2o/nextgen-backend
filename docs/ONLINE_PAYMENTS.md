# Online payments for the public storefront (migration 0058g)

Scope: **only** the public online-ordering flow (`/v1/online/*`). The physical POS payment flow, WhatsApp pay-by-link and POS
Pay-by-Link intents are unchanged (asserted by the unchanged existing suites; the new tests also assert a CASH/CARD online order
creates no payment session). Default is **OFF** for every business.

## 1. Architecture

```
storefront                  backend (/v1/online)                         provider
  | POST /{slug}/orders  (payment_method=ONLINE, return_origin)            |
  |---------------------------> price server-side, order PENDING_PAYMENT   |
  |                             online_payments row (PENDING, reference)   |
  |                             provider.create_online_session() --------->|
  | <-- {payment:{redirect_url,reference,expires_at}}                      |
  | redirect customer ------------------------------------------------->  | hosted checkout
  |                          signed webhook  <-----------------------------|  (or authenticated status poll)
  |                          apply_event(): verify amount+currency, idempotent
  |                          order NEW + PAID  -> kitchen sees it, usage + SSE event
  | <- browser returns to {return_origin}/payment/return?ref=..&result=..  (DISPLAY ONLY, never trusted)
```

Code: `backend/app/payments/online.py` (state machine), `backend/app/api/v1/routes_online_payments.py` (poll, simulated provider routes,
reconciliation), `routes_online_ordering.py` (checkout options, order creation, tracking), `routes_payments.py` (real providers' webhooks
route `online_pay:<reference>` payments to the same state machine, scoped to the business in the webhook URL), `worker.py`
(`expire_online_payments`, every minute), tables `online_payments`, `online_payment_events` (idempotency ledger).

State machine (`online_payments.status`): `PENDING -> PAID | FAILED | CANCELLED | EXPIRED`. Order: `PENDING_PAYMENT -> NEW` (paid) or
`CANCELLED` (failed/cancelled/expired; stock restored; payment_status = FAILED/CANCELLED/EXPIRED).

Rules enforced (each has a real-DB test in `tests/integration/test_online_payments_realdb.py`):

* The server prices the order; the client total is only an `expected_total_cents` check (409 `PRICE_CHANGED`). The payment row stores the
  server amount. A unique `reference` (`NG-<order number>-<16 hex>`) goes to the provider with business + location kept on our side.
* `PENDING_PAYMENT` orders are not in `?live=true`, cannot be moved by `POST /orders/{id}/status` (only CANCELLED), emit no SSE `new_order`
  event and no usage count. They are listed with `?status=PENDING_PAYMENT`. Stock is reserved at creation and restored on cancel/expiry.
* Paid only by (a) a webhook whose signature the route verified or (b) an authenticated server-to-server status query. Query strings and the
  return URL are never an input. A provider without `query_online_status` can only be settled by webhook.
* Idempotent by `(provider, event_id)` (`DUPLICATE_EVENT`). The same provider charge notified twice is `DUPLICATE_NOTIFICATION` (benign).
* Amount or currency mismatch, or a missing amount: **flagged**, order stays unpaid (`FLAGGED_AMOUNT_MISMATCH` / `_CURRENCY_MISMATCH`).
* A second, different success on a paid order: `FLAGGED_DUPLICATE_PAYMENT`. Success after failure/cancel/expiry: `FLAGGED_AFTER_CLOSE`
  (the webhook enforces the deadline itself; it does not wait for the sweep). Flags appear in the reconciliation endpoint for **manual refund**.
* Expiry: `businesses.online_payment_expiry_minutes` (default 15, range 5..120). A cancelled-by-staff `PENDING_PAYMENT` order closes its session.
* Open redirect: `return_origin` must be exactly an origin (scheme://host[:port], no path/userinfo) in: `ONLINE_ORDERING_PUBLIC_BASE_URL`,
  `ALLOWED_ORIGINS`, `ONLINE_PAYMENT_RETURN_ORIGINS`, or this business's own **verified** custom domains. Else 422 `INVALID_RETURN_ORIGIN`.
* No card data is stored or logged: only references, amounts, state.
* Configuration: business default plus a per-location override (`business_locations.online_payment_enabled/provider`, NULL = follow the
  business). In **production** a provider can be enabled only when `online_payment_credentials_verified = true`, which no API can set
  (platform admin / release SQL only); `SIMULATED` is refused in production at every layer.

## 2. Providers

| Slot | Status |
|---|---|
| `IKHOKA`, `STITCH` | **Not enableable for online ordering (review finding M1).** Their webhook parsers return `amount_cents=None`, and the state machine treats a missing amount as a mismatch, so every payment would be flagged `AMOUNT_MISMATCH` and no order could ever settle. They are absent from `ONLINE_PROVIDER_NAMES`; `validate_enable` returns 422 `PAYMENT_PROVIDER_NOT_ALLOWED` with the reason, and `online_payment_available` is false for a row configured earlier. Re-add each only after its webhook parses and verifies the paid amount (and a test proves it settles). Their ordinary (non-online) billing/payment-link use is unchanged. |
| `YOCO`, `PAYFAST` | Existing providers. Default `create_online_session` = their ordinary payment link tagged `online_pay:<reference>`; their existing webhook handlers route it to the state machine. **Not exercised against a live provider in this change** (no credentials, no network). Return-URL parameters are provider-specific and not wired for them yet. Do not enable until a sandbox end-to-end run. |
| `SIMULATED` | Local/test only. Refuses to load when `ENVIRONMENT=production` (constructor raises, registry returns `None`, routes not mounted). Hosted page `GET /v1/online/simulated-checkout/{reference}`, buttons `POST .../{success|fail|cancel}` which settle through a **signed webhook** (`X-Simulated-Signature`, HMAC-SHA256 over the raw body, key derived from the JWT secret) on `POST /v1/online/payments/simulated/webhook`, and then redirect `303` to the validated return origin. The page is bannered "SIMULATED PAYMENT". The hosted-page URL uses the request's own base URL outside production/staging (so the local demo works); set `BACKEND_PUBLIC_URL` in staging. |
| `CAPITEC` | **Stub.** Every operation raises `NotConfigured`; `check_health` reports unhealthy. No endpoint, field or signature scheme has been invented. |

### Capitec readiness checklist

Two **distinct** Capitec products are candidates and it is not yet known which (or both) applies:
1. **Capitec Pay** (in-app approval payment product), and
2. **Capitec merchant payment links** (link-based collection).

Needed from Capitec before any code is written: the **product name** (exact), the **official API documentation**, **sandbox credentials**,
the **webhook signing method** (header, algorithm, replay window, event id field), the **settlement account** (who is paid, schedule, which
legal entity), the **refund API** (or confirmation there is none and refunds are dashboard-only), the **fees**, and whether the amount and
currency are echoed back in the notification (we refuse to mark paid without a matching amount). Then: implement `capitec.py`
(`create_online_session`, `query_online_status`, `handle_webhook`), register its webhook, run the sandbox end-to-end, have NextGen
verify credentials and set `online_payment_credentials_verified`, then enable per business.

## 3. Refunds (see also AICHA_MANAGER_API.md section 8)

`POST /v1/business/orders/{id}/refund` (owner/manager) is the only route that asks a provider to refund. It is now gated:
`businesses.provider_refunds_enabled=false` -> `403 PROVIDER_REFUNDS_DISABLED`, provider never contacted; `reason` and `idempotency_key`
mandatory; amount <= remaining (ledger `order_refunds`, which counts IN_FLIGHT/COMPLETED/PENDING and external refunds); the IN_FLIGHT row
is committed before the provider call; an unknown outcome stays IN_FLIGHT (`502 REFUND_OUTCOME_UNKNOWN`) and blocks a blind retry.
Default stays **true** (existing behaviour for every other client). Ai-CHA: set **false** by release SQL.
`POST /v1/business/orders/{id}/external-refund` records a refund made outside NextGen and never calls a provider.
(The POS till-native refund/void endpoints never call a provider and are unchanged.)

## 4. Operational notes and limits

* Order stock is reserved at order creation; an unpaid order holds stock for up to the expiry window.
* A failed/cancelled payment cancels the order (the customer places a new one); there is no in-place "retry payment" yet.
* `expire_online_payments` runs in the ARQ worker (`start-worker.sh`). Without the worker, expiry still happens lazily when a late event
  arrives or the customer polls, but unpaid orders would stay `PENDING_PAYMENT` and hold stock.
* The sweep does not ask the provider "did they actually pay?" before expiring; a payment completing right at the deadline is flagged
  (`PAID_AFTER_CLOSE`) for manual refund.
* Real-provider webhook event ids are `<provider_reference>:PAID` (those providers send no event id); verified only for the signatures the
  existing handlers already check.

## 5. Review findings addressed / deployment notes (2026-12-17)

* **L1 (fixed):** `PATCH /orders/{id}/payment` returns 409 `ORDER_PENDING_ONLINE_PAYMENT` while the order is `PENDING_PAYMENT`, so staff cannot mark an unpaid online order paid by hand (it would start the kitchen without money having moved). Cancel it, or wait for the provider.
* **L2 (fixed):** lock order is ORDER then PAYMENT everywhere: staff cancel (route locks the order, then `close_for_staff_cancel` locks the payment), `apply_event` (reads the payment unlocked, locks the order, then locks and refreshes the payment) and `expire_overdue` (lists candidates unlocked, locks order then payment SKIP LOCKED, commits per row). Previously `apply_event`/`expire_overdue` took payment then order, so a staff cancel racing a webhook could deadlock.
* **M2 (OPEN until checked on staging): Render hop count.** `TRUSTED_PROXY_HOPS` defaults to 1 (the client IP is the last `X-Forwarded-For` entry). Whether Render appends exactly one entry could not be confirmed from the build machine. Wrong in one direction (hops too small): the entry is client-supplied, so the rate-limit bucket is forgeable. Wrong in the other (hops too large, or a shorter chain): the code fails closed to the socket peer, so every customer shares the proxy's bucket and a busy venue could throttle itself. Run the staging check in `NextGen-Client-AiCHA/CHATGPT_PRODUCTION_CHECKS.md` (section "Staging checks", S1-S4) before go-live; set `TRUSTED_PROXY_HOPS` to the observed value.
* **L3 (accepted, non-production only):** the SIMULATED hosted checkout (`GET/POST /v1/online/simulated-checkout/{reference}[/{outcome}]`) is unauthenticated and signs the webhook itself, so anyone holding a payment reference can "pay" it. This is acceptable only because the provider refuses to load, and the routes are not mounted, when `ENVIRONMENT=production` (`validate_enable` also rejects it there). Therefore: never run a shared or customer-facing staging environment with `ENVIRONMENT` other than `production` and real customer traffic, and never enable SIMULATED on a tenant with real orders. Staging check S3 confirms the routes 404 in production.

## Cash/card taken on collection is register money (2026-12-18)

`PATCH /v1/business/orders/{id}/payment` with `payment_status=PAID` and `payment_method` `CASH` or `CARD`,
on the first transition to PAID, attributes the money to an OPEN register at the ORDER's location, using the
POS checkout mechanism: `orders.till_session_id` plus exactly one `pos_payment_allocations` row (CASH rows record
tendered = amount, change 0, because the PATCH carries no tender figure). Till close therefore counts it in
`expected_cash_cents` (cash) or `closing_summary.card_sales_cents` (card). No migration.

- STAFF: only a register they opened or joined at that location. No register -> 409 `REGISTER_REQUIRED`;
  bound to another location -> 403 `LOCATION_MISMATCH` (the existing order-location check, unchanged).
- OWNER/MANAGER: the register named by `X-Register-Name`, else their own open register there, else the only
  register open there. None open, or several and no way to tell -> 409 `REGISTER_REQUIRED`.
- An order with no location uses the legacy single till; if none is open the payment is recorded unattributed
  exactly as before (tenants that never run the till keep working); several open -> 409.
- Refusals happen before any change: the order stays UNPAID. A repeat PATCH, an order already PAID (provider
  webhook, or earlier attribution) or already tied to a register is never attributed again (no second row).
- Other methods (MANUAL, DIRECT_EFT, PAY_ON_COLLECTION, ...) never touch a register. `business_id` is from the JWT.
- Concurrency: the order row is locked (`SELECT ... FOR UPDATE`) for the whole PATCH, and the attribution is a
  conditional `UPDATE orders SET till_session_id=... WHERE till_session_id IS NULL`; only the request that
  changes the row writes the allocation, so simultaneous PATCHes produce exactly one row.
- Reversal: moving a PAID order that is attributed to a register (`till_session_id` set; this includes POS sales)
  back to a non-PAID status is refused with 409 `PAYMENT_ATTRIBUTED_TO_REGISTER`; use the refund/void flow. This
  keeps the till's expected cash consistent with the order. Unattributed PAID orders can still be corrected by an
  owner/manager as before.
- Accepted behaviour: an order with no location and a STAFF user uses the legacy single till (any open legacy
  till; several open -> 409 unless `X-Register-Name` picks one).
