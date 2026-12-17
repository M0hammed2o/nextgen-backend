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
