# Migration reconciliation: Ai-CHA line vs release/souk-2026

Written 2026-12-17. Nothing on `release/souk-2026` was modified. Verified by reading
`git ls-tree`/`git show` of `release/souk-2026` (head da026b4) and by a scratch simulation (below).

## The two chains

| Line | Chain after `0058_business_menu_images` |
|---|---|
| Ai-CHA (`feat/aicha-pos-integrated`) | `0058a_online_ordering` -> `0058b_multi_location` -> `0058c_multi_location_pos` -> `0058d_kitchen_ticket_mode` -> `0058e_kitchen_ticket_overrides` -> `0058f_staff_register_binding` (single head) |
| Souk (`release/souk-2026`) | `0059_delivery_kitchen_flow` ... `0091_support_requests` -> `0096_kitchen_ticket_mode` -> `0097_kitchen_ticket_rules` -> `0098_print_jobs` -> `0099_print_job_uncertain` -> `0100_wa_bot_mode` (0059..0100 with gaps; single head) |

Both start at 0058, so merging them as they are gives TWO HEADS (`0058f_...` and `0100_wa_bot_mode`);
`alembic upgrade head` then fails with "Multiple head revisions".

## Which souk revisions are superseded

| Souk revision | Superseded by | Why safe |
|---|---|---|
| `0096_kitchen_ticket_mode` | `0058d_kitchen_ticket_mode` | same column (`businesses.kitchen_ticket_mode`), same CHECK, IF NOT EXISTS-guarded |
| `0097_kitchen_ticket_rules` | `0058e_kitchen_ticket_overrides` | same columns on `menu_categories` / `menu_items`, same CHECK names |

No other souk revision touches an object the Ai-CHA chain creates. Checked by searching every souk
migration 0059..0100 for `business_locations`, `location_id`, `till_sessions`, `till_cash_movements`,
`pos_custom_items`, `printer_profile`, `refund_till_session`, `is_custom`, `business_domains`,
`online_orders`, `staff_cash_out`, `till_session_operators`: only 0096/0097 match (by their
`kitchen_ticket_mode` text). Both models can be merged: the SQLAlchemy column definitions are identical.

## Plan A (recommended): Ai-CHA ships first, souk is re-chained onto 0058f

Use when production is at `0058`..`0058f` (the Ai-CHA release goes out before souk, or souk was never deployed
to that database).

On `release/souk-2026` (or a merge branch off it), exactly four edits, no other migration touched:

1. `0059_delivery_kitchen_flow.py`: `down_revision = "0058f_staff_register_binding"` (was `"0058_business_menu_images"`).
2. DELETE `0096_kitchen_ticket_mode.py` and `0097_kitchen_ticket_rules.py` (superseded, see table).
3. `0098_print_jobs.py`: `down_revision = "0091_support_requests"` (was `"0097_kitchen_ticket_rules"`).
4. Bring in `0058a`..`0058f` byte for byte from `feat/aicha-pos-integrated` (check with `git hash-object`).

Result (simulated on a scratch copy, 97 revisions): `0058f -> 0059 -> ... -> 0091 -> 0098 -> 0099 -> 0100`,
exactly one head, `0100_wa_bot_mode`. A database at any of `0058`..`0058f` upgrades to it with `alembic upgrade head`.

Avoiding duplicate heads in practice:
* never carry both id sets (`0058d/e` and `0096/0097`) in one tree;
* run `alembic heads` (must print one line) in CI and before every deploy;
* a new migration on either line is `0101+` / `0058g+` only after this merge, with `down_revision` = the merged head.

## Plan B: souk ships first (a database already at souk `0100`)

`0058a`..`0058f` must then follow souk's head, so on the Ai-CHA side only: `0058a_online_ordering.down_revision =
"0100_wa_bot_mode"`, and delete `0058d`/`0058e` (the columns already exist from 0096/0097; the bridge copies go too).
Then `0058b`, `0058c`, `0058f` chain as they are. Caveat: `0058c` adds columns without IF NOT EXISTS, so
this works only on a database that never ran `0058c` out of band. A database that already ran any 0058a..f must NOT
be re-chained this way: stamp-and-guard individually instead. Plan B requires a fresh rehearsal on a copy of
production before use; it was not rehearsed.

## A database that already ran souk's 0096/0097 (for example a souk staging copy)

Its `alembic_version` is at or after `0097`. After Plan A the revision ids `0096`/`0097` no longer exist, so alembic
cannot place that database. Either rebuild the staging copy from production, or `alembic stamp 0091_support_requests`
first (valid only because 0096/0097 columns are identical to 0058d/0058e) and then `alembic upgrade head`; `0058d/e` are
IF NOT EXISTS-guarded so a repeat is harmless, but the `0058a..c` DDL is NOT guarded, so never stamp across them.

## Rollback bridge

`release/online-ordering-bridge-aicha` carries `0058a`..`0058f` byte-identical so an older build can boot on a database
already at `0058f` (old builds ignore the new objects). Verified with `git hash-object` (see
AICHA_FINAL_RELEASE_PROGRESS.md).
