# Kitchen ticket backend (Ai-CHA integrated line)

Ported from release/souk-2026's kitchen work (souk-ready/kitchen-tickets b62361c + 2127cd6, feat/kitchen-print-rules 24f9c5f)
onto `feat/aicha-pos-integrated`. No other souk commit is ported.

## Migration mapping (revision ids differ on purpose)

| This line (after 0058c) | release/souk-2026 | Content |
|---|---|---|
| `0058d_kitchen_ticket_mode` (down: `0058c_multi_location_pos`) | `0096_kitchen_ticket_mode` | `businesses.kitchen_ticket_mode`, nullable, no default, CHECK NULL or CONSOLIDATED/PER_LINE/PER_UNIT |
| `0058e_kitchen_ticket_overrides` (down: `0058d_kitchen_ticket_mode`) | `0097_kitchen_ticket_rules` | `menu_categories.kitchen_ticket_mode`, `menu_items.kitchen_ticket_mode`, same CHECK |

The resulting schema is identical (same columns, types, CHECK condition; constraint names `ck_businesses_kitchen_ticket_mode_valid`,
`ck_menu_categories_...`, `ck_menu_items_...`). Both new revisions are EXPAND-ONLY: nullable columns, no default, no data change.

Never put both id sets in one chain: a database stamped with `0096_kitchen_ticket_mode` and one stamped with
`0058d_kitchen_ticket_mode` carry the same columns, so release/souk-2026 must either drop its 0096/0097 (and take 0058d/0058e) or be
re-chained so that its 0096 becomes a no-op `ADD COLUMN IF NOT EXISTS`. These files use `IF NOT EXISTS` / `IF EXISTS`, so either order of application is safe.

## API contract (matches the staff till `src/lib/kitchenTickets.ts`)
- `GET /v1/business/pos/settings` and `GET/PUT /v1/business/settings`: `kitchen_ticket_mode` (`null` = not chosen = no automatic kitchen printing; PUT ignores an explicit null).
- `/v1/business/menu/categories` and `/items` create/update/list: `kitchen_ticket_mode` (explicit null clears the override; omitted = unchanged). Writes owner/manager only; `business_id` only from the JWT.
- Order item responses (`OrderItemResponse`, also used by `POST /v1/business/pos/orders`) carry `menu_item_id`.

## Not ported
`admin_api` branch_template copy of the new fields (the file does not exist on this line).
