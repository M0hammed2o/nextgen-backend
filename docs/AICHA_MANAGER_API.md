# Ai-CHA manager / till API contracts (2026-12-17)

Base: `/v1/business`. Auth: business JWT. `business_id` always comes from the JWT; no endpoint below accepts it from the client.
Errors are `{"error": {"code", "message", "details"}}`. Roles: OWNER/MANAGER = "manager"; STAFF = staff.

## 1. Locations (`routes_locations.py`)

`GET /locations` (staff or above) -> `LocationOut[]`:
```json
{"id": "uuid", "slug": "dubai-souk", "name": "Dubai Souk", "address_label": "Stall 5", "is_active": true,
 "online_enabled": true, "online_paused": false, "online_mode": "open",
 "hours": null, "prep_minutes": null, "sort_order": 0,
 "printer_profile": null, "qr_asset_url": null, "public_url": "https://.../slug/dubai-souk"}
```
`hours` / `prep_minutes` / `printer_profile` are `null` until someone sets them (null hours = follow the business's online hours; nothing is invented).
`online_mode` is derived: `closed` when `online_enabled=false`, else `paused` when `online_paused=true`, else `open`.

`PATCH /locations/{id}` (manager) -> `LocationOut`. Every field optional; unknown fields are 422. Audited as `location.settings.updated`.

| Field | Shape | Effect |
|---|---|---|
| `online_mode` | `"open" \| "paused" \| "closed"` | one switch: closed = not taking online orders (reopen = `"open"`); paused = temporary pause |
| `online_enabled`, `online_paused` | bool | raw flags (still accepted) |
| `hours` | `{"mon": {"open":"09:00","close":"17:00"}, ..., "sun": null}` | keys `mon..sun`, 24h `HH:MM`; a `null` day = closed that day; missing key = day not set |
| `use_business_hours` | `true` | clears `hours` back to null (follow business hours) |
| `prep_minutes` / `clear_prep_minutes` | int 1..240 / `true` | prep time; clear = follow the business value |
| `printer_profile` | see below | REPLACES the whole stored profile |
| `name`, `address_label`, `qr_asset_url` | string | `qr_asset_url` must start `https://` or `/` |

`printer_profile`:
```json
{"protocol": "escpos", "paper_width_mm": 80, "cutter": true, "bridge_printer": "CUSTOMER_RECEIPT",
 "drawer": {"enabled": true, "pin": 2, "on_ms": 50, "off_ms": 500}}
```
`protocol` `browser|escpos`; `paper_width_mm` `58|80`; `cutter` strict bool; `bridge_printer` 1..120 chars (a profile name in the print bridge config);
`drawer.pin` `2|5`, `on_ms`/`off_ms` 1..510 (the bridge sends ms/2 as one byte), `drawer` has no other keys. Older keys `printer_name`,
`connection` (`network|usb|bluetooth|browser`), `ip_address`, `auto_print_kitchen` are still validated; other keys are kept as given.
Each location has its own profile; pausing/closing/editing one location never changes the other, and the public storefront and orders obey it
(`409 STORE_NOT_ACCEPTING_ORDERS`, `details.reason` = `PAUSED` / `UNAVAILABLE` / `CLOSED`).

## 2. Business POS settings (`PUT /settings`, manager; `GET /pos/settings`, staff)

New field `staff_cash_out_limit_cents: int | null` (>= 0). `null` = no limit (Ai-CHA default). `PUT` with an explicit `null` clears it;
omitting it leaves it unchanged. `GET /settings` (manager) and `GET /pos/settings` (till) both return it.
Rule: a STAFF `CASH_OUT` whose `amount_cents` is greater than the limit is `422 CASH_OUT_LIMIT_EXCEEDED`
(`details: {limit_cents, amount_cents}`), per movement. OWNER/MANAGER and `CASH_IN` are never limited.

## 3. Registers: open, share, close (staff or above)

* `POST /pos/till/open {opening_float_cents, location_id, register_name?}` -> `TillSessionResponse` 201. STAFF: with an empty binding any active
  location of the business may be named (`location_id` required on a multi-location business, else `422 LOCATION_REQUIRED`); with a binding, only
  a bound location (`403 LOCATION_MISMATCH`). One OPEN register per (location, register name): `409 TILL_ALREADY_OPEN`.
* `POST /pos/till/{id}/join` -> `TillOperatorResponse` 200 (idempotent). `404` other business / unknown; `409 TILL_NOT_OPEN`; `409 REGISTER_NOT_LOCATED`.
* `POST /pos/till/{id}/leave` -> `TillOperatorResponse` (`left_at` set); `404` if not currently joined.
* `GET /pos/till/{id}/operators` -> `TillOperatorResponse[]` (active and past).
```json
{"id": "uuid", "till_session_id": "uuid", "location_id": "uuid", "user_id": "uuid", "user_name": "Name",
 "joined_at": "2026-12-17T08:00:00Z", "left_at": null}
```
* `POST /pos/till/{id}/close {counted_cash_cents, notes?}`; closing ends every operator's join.

Binding rule (server-side, never the header): a STAFF user is authorised for the locations of the OPEN registers they opened plus those they
joined and have not left. At a multi-location business, every located STAFF mutation (till sale, payment intent, order status / payment change on
a located order, cash movement, drawer event, cash-up) with an EMPTY binding is `409 REGISTER_REQUIRED`; a location claim (header `X-Location-Id` or
body `location_id`) outside the binding is `403 LOCATION_MISMATCH`; a sale with no claim and several bound locations is `409 REGISTER_REQUIRED`.
OWNER/MANAGER are unrestricted inside the business. Audit actions: `pos.till.opened|joined|left|closed`.

## 4. Cash movements

* `POST /pos/till/{id}/cash-movements {kind: "CASH_IN"|"CASH_OUT", amount_cents > 0, reason, idempotency_key?}` -> 201
  `{id, till_session_id, location_id, kind, amount_cents, reason, created_by_user_id, created_by_name, created_at}`.
* `POST /pos/till/{id}/drawer-open {reason?, idempotency_key?}` and `POST /pos/drawer-events {reason?, location_id?, register_id?, client_event_id?}`.
* `reason` is required and trimmed; empty or whitespace-only is `422`. Every movement writes an audit event (`pos.till.cash_in|cash_out|drawer_open`)
  with user, location, register name, amount and reason; the movement row itself carries the time.
* `GET /pos/cash-movements` (manager only): query `location_id`, `kind` (`CASH_IN|CASH_OUT|DRAWER_OPEN`), `date_from`, `date_to` (inclusive UTC dates
  `YYYY-MM-DD`; invalid = 422), `limit` (1..1000, default 200). Newest first. Rows:
```json
{"id": "uuid", "till_session_id": "uuid", "register_name": "Main", "location_id": "uuid", "location_name": "Summer Souk",
 "kind": "CASH_OUT", "amount_cents": 700, "reason": "Gas", "created_by_user_id": "uuid", "created_by_name": "Name",
 "created_at": "2026-12-17T09:30:00Z"}
```
* Existing: `GET /pos/till/sessions?location_id=` (manager, cash-up history with variance), `GET /pos/till/{id}/cash-movements` (staff).

## 5. Public online ordering limits (no auth)

Per IP: menu/resolve 1200/min, order create 120/min, tracking 1200/min. Strict keys: order create 6/min per (IP, idempotency key);
tracking 12/min per token; unknown/malformed tracking tokens 60/min per IP. Over a limit: `429`.

## 6. Online payment configuration (owner/manager; migration 0058g; default OFF)

`GET/PATCH /v1/business/online-ordering/settings` gained (PATCH has `extra=forbid`):

| Field | Writable | Notes |
|---|---|---|
| `online_payment_enabled` | yes | default `false`. In production: 422 `PAYMENT_CREDENTIALS_NOT_VERIFIED` unless the flag below is true. |
| `online_payment_provider` | yes | `SIMULATED` (non-production only, else 422 `PAYMENT_PROVIDER_NOT_ALLOWED`) \| `YOCO` \| `PAYFAST` \| `IKHOKA` \| `STITCH` \| `CAPITEC` (stub: orders fail closed with 503). Enabling without one: 422 `PAYMENT_PROVIDER_REQUIRED`. |
| `online_payment_expiry_minutes` | yes | 5..120, default 15 |
| `online_payment_credentials_verified` | **read-only** | set by a platform admin / release SQL only |
| `online_payment_available` | read-only | what the storefront will actually offer right now |
| `provider_refunds_enabled` | **read-only** | release SQL / admin only (see section 8) |
| `support_phone`, `support_whatsapp`, `support_email` | yes | explicit `null` clears; phone `^\+?[0-9 ()-]{7,20}$`, email validated |

Per location: `PATCH /v1/business/locations/{id}` accepts `online_payment_enabled` (`null` = follow the business), `online_payment_provider`
(`null` = follow), `support_phone`, `support_whatsapp`, `support_email` (location value overrides the business value, field by field);
`LocationOut` returns them. A location can switch online payment off for itself; it can only switch it on if the business-level rules pass.

`GET /v1/business/online-ordering/payments/reconciliation` (owner/manager; query `date_from`, `date_to` inclusive UTC dates, `location_id`,
`provider`; business from the JWT only):

```json
{"payments": [{"id":"uuid","order_id":"uuid","order_number":"BO-000012","reference":"NG-BO-000012-9F3A...","provider":"SIMULATED",
  "provider_reference":"SIM-...","status":"PAID","amount_cents":4100,"currency":"ZAR","order_status":"NEW","order_payment_status":"PAID",
  "matches_order_total":true,"flag_reason":null,"location_id":"uuid|null","created_at":"..","paid_at":"..","expires_at":".."}],
 "totals": {"paid_count":1,"paid_cents":4100,"pending_count":0,"pending_cents":0,"failed_count":0,"cancelled_count":0,"expired_count":0,"flagged_count":0},
 "flagged": [{"payment_id":"uuid","order_number":"BO-000012","reference":"NG-...","reason":"DUPLICATE_PAYMENT|AMOUNT_MISMATCH|CURRENCY_MISMATCH|PAID_AFTER_CLOSE",
   "outcome":"FLAGGED_DUPLICATE_PAYMENT","amount_cents":4100,"created_at":".."}],
 "external_refunds": {"count":1,"total_cents":700,"by_method":{"EFT":700},"items":[{"id":"uuid","order_id":"uuid","order_number":"BO-000012",
   "amount_cents":700,"method":"EFT","external_reference":"...","reason":"...","location_id":null,"created_at":".."}]}}
```
Each `flagged` row is money that arrived and must be refunded by hand in the provider's dashboard, then recorded as an external refund.

## 7. Public storefront contract (no auth) and staff payment fields

`GET /v1/online/{slug}/menu[?location=]` adds:
* `checkout_options`: subset of `["pay_online","pay_at_collection_cash","pay_at_collection_card"]` (`pay_online` only when enabled and usable for that
  business/location; the cash/card entries follow `online_ordering_payment_methods`). `payment_methods` (CASH/CARD) is unchanged for old clients.
* `support`: `{"phone":null|str,"whatsapp":null|str,"email":null|str}` (only what is set; location overrides business).
* `refund_notice`: `"For assistance with refunds, cancellations or payment-related enquiries, please contact <business name> directly."`

`POST /v1/online/{slug}/orders`: `payment_method` is now `CASH | CARD | ONLINE`. For `ONLINE` send `return_origin` (e.g. `https://aicha.africa`; exact
origin, validated, else 422 `INVALID_RETURN_ORIGIN`; `PAYMENT_METHOD_NOT_AVAILABLE` if online payment is off for that location). Response adds
`payment: {"provider","status":"PENDING","reference","redirect_url","expires_at"}` (null for CASH/CARD) and `status:"PENDING_PAYMENT"`,
`payment_status:"PENDING"`. Redirect the browser to `redirect_url`. After the provider, the browser lands on
`{return_origin}/payment/return?ref=<reference>&result=success|fail|cancel`; that is **display only**: poll `GET /v1/online/track/{token}`
(or `POST /v1/online/track/{token}/payment/refresh`, which asks the provider server-side) until `payment.status` is `PAID`, `FAILED`,
`CANCELLED` or `EXPIRED`. 503 `PAYMENT_PROVIDER_UNAVAILABLE` if the provider session could not be created (the order is cancelled).

`GET /v1/online/track/{token}` adds `payment: {"provider","status","expires_at","redirect_url"(only while PENDING)}` (no reference, no provider
internals), `status` may be `PENDING_PAYMENT` (label "Awaiting payment"), and `payment_label` is "Awaiting payment" / "Payment failed" /
"Payment expired" / "Payment cancelled" / "Paid".

Staff: `GET /v1/business/orders` and `GET /v1/business/orders/{id}` add `online_payment: {"provider","status","reference","provider_reference",
"amount_cents","flag_reason","expires_at","paid_at"}` for online-paid orders (null otherwise). `?status=PENDING_PAYMENT` lists unpaid online orders;
they are never in `?live=true` and cannot be advanced (only cancelled). Order `payment_status` values for these: `PENDING`, `PAID`, `FAILED`,
`CANCELLED`, `EXPIRED`.

## 8. Refunds (owner/manager)

`POST /v1/business/orders/{id}/refund` (provider refund) body: `amount_cents?` (default = what remains), `reason` (**required**, 3..255),
`idempotency_key` (**required**, 8..128 of `[A-Za-z0-9_.:-]`), or the existing `confirm_manual` + `reference` form (never calls a provider).
Errors: `403 PROVIDER_REFUNDS_DISABLED` (business flag false; provider never called; checked before reason/key), `422 REFUND_REASON_REQUIRED`,
`422 IDEMPOTENCY_KEY_REQUIRED`, `422 REFUND_EXCEEDS_REMAINING` (`details.remaining_cents`), `409 IDEMPOTENCY_KEY_REUSED`, `409 REFUND_IN_FLIGHT`,
`422 NO_PAYMENT_PROVIDER`, `422 PAYMENT_PROVIDER_NOT_CONFIGURED`, `502 REFUND_OUTCOME_UNKNOWN` (check the provider dashboard; do not retry blindly).
Same key + same amount replays the recorded result without contacting the provider. A completed partial refund now sets `PARTIALLY_REFUNDED`
(previously `REFUNDED`).

`POST /v1/business/orders/{id}/external-refund` (record a refund made outside NextGen; **never calls a provider**; works when provider refunds are disabled):
```json
{"amount_cents": 1500, "reason": "item unavailable", "external_reference": "YOCO-DASH-8841", "method": "CASH|CARD|EFT|OTHER",
 "idempotency_key": "client-generated-unique", "till_session_id": "uuid (required only for CASH)"}
```
`201` -> `{"id","order_id","kind":"EXTERNAL","status":"COMPLETED","amount_cents","method","external_reference","reason","location_id",
"till_session_id","order_payment_status":"REFUNDED|PARTIALLY_REFUNDED","remaining_cents","created_at"}`. Order must be `PAID`/`PARTIALLY_REFUNDED`;
amount <= remaining (422 `REFUND_EXCEEDS_REMAINING`); same key + same body replays (201, same id), different body 409. `CASH` requires an
`OPEN` register of this business (404 unknown, 409 `TILL_NOT_OPEN`, 422 `REGISTER_REQUIRED_FOR_CASH_REFUND`, 422 `REGISTER_LOCATION_MISMATCH` when
the order's location differs from the register's); only CASH rows reduce that register's expected cash at close (`cash_refunds_cents` in the closing
summary). Card/EFT/other never touch a drawer. Audited as `order.payment.external_refund_recorded` (who, when, where, why, reference).
Totals by method are in the reconciliation endpoint (`external_refunds`).

## 9. Client IP for rate limiting

`start.sh` no longer runs uvicorn with `--forwarded-allow-ips "*"` (which made the LEFTMOST, client-forgeable `X-Forwarded-For` entry the IP).
`TRUSTED_PROXY_HOPS` (default 1) names how many trusted proxies sit in front of the app; the client IP is that many entries from the RIGHT.
Malformed values or a shorter chain fall back to the socket peer. `TRUSTED_PROXY_HOPS=0` ignores the header.
