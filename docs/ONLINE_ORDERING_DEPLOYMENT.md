# Online ordering: deployment package (NOT executed)

Prepared 2026-12-14. Nothing below has been run against production. Every step needs the owner's go-ahead.

## 0. What ships
| Repo | Branch | Head |
|---|---|---|
| Backend | `feat/online-ordering` | see `git log` (114f756 + docs) |
| Customer site (new repo, push to GitHub first) | `feat/online-ordering` | c9f60e3 |
| Staff till | `feat/online-ordering-web` | 1572eb7 |
| Manager | `feat/online-ordering-web` | 214df77 |

## 1. Migration 0058a and the release (0059-0100)
Verified locally (2026-12-14):
- A fresh DB migrated to production's head `0058_business_menu_images` with origin/main code (a78a436, contains 29f56ab),
  then `alembic upgrade head` on this branch applied `0058a_online_ordering` cleanly.
- origin/main's own real-DB suite against that DB (0058a applied): 226 passed, 1 failed
  (`test_digital_receipts_realdb::...two_simultaneous_requests...`, a concurrency test that passed when re-run alone and
  touches no online-ordering table: flaky, not caused by 0058a). So the production code runs with the new columns/table present.
- **Rollback hazard: exact cause (verified 2026-12-15).** `start.sh:2` sets `set -e` and `start.sh:5` runs
  `alembic upgrade head` before uvicorn starts (the Dockerfile CMD is `/app/start.sh`). A build of 29f56ab has no
  `0058a_online_ordering` file in `shared/migrations/versions/`, so Alembic aborts with
  `Can't locate revision identified by '0058a_online_ordering'` (exit non-zero) and the container never serves.
  It is NOT a model, enum or column problem: there is no application-level head check in 29f56ab, and the old
  application code itself runs fine on a DB at 0058a (proved by booting uvicorn directly, see the matrix below).
  `orders.source` is a plain String, so the new `WEB` value is read and written by old code without error;
  the 5 new `businesses` columns all have server defaults and `online_orders` is a new table the old code never touches.
  The 0058a migration is already expand-only, so no change to it was needed.
- **Fix: a "bridge" build for rollback.** `start.sh` cannot be changed in an already-deployed build, so the safe
  rollback target is old code PLUS the migration file. Branch `release/online-ordering-bridge` (commit `c1b6dc5`,
  local, not pushed) is 29f56ab plus one byte-identical copy of `0058a_online_ordering.py` (git blob
  `143547dd1e13...` on both branches). It has no code change. Because it is one added file it can be cherry-picked
  onto any other base (e.g. a78a436 minus the feature) if production turns out to run a different commit.
  Once `feat/online-ordering` is merged to main the file is in main and the bridge is no longer needed
  (identical content merges cleanly).

**Safe sequence (zero downtime) and rollback**
1. Deploy: merge `feat/online-ordering`. The new instance's `start.sh` runs 0058 -> 0058a while the old instance
   keeps serving (verified: 29f56ab's running app works on a DB at 0058a). Then it takes traffic.
2. Rollback (code only, no data loss): redeploy the bridge commit `c1b6dc5` (or any build that contains
   `0058a_online_ordering.py`). It boots on a DB at 0058a, `alembic upgrade head` is a no-op, and old code serves
   normally, including existing WEB orders. The 0058a tables/columns stay in place, unused.
3. Optional later cleanup: `alembic downgrade 0058_business_menu_images` using any build that has the file (bridge or
   new code). This DROPS `online_orders` (tracking tokens, idempotency keys) and the 5 `businesses.online_ordering_*`
   settings; `orders` rows, including WEB ones, are untouched. After this, plain 29f56ab boots again.
4. NEVER redeploy plain 29f56ab (or a78a436 without the feature) while the DB is at 0058a: it fails at `start.sh:5`.
   (Alternative that avoids the bridge: temporarily change the Render start command to skip `alembic upgrade head`;
   not recommended, it hides real migration failures.)

Verification matrix, isolated Postgres (db `ogcompat_2`, never production), schema built from 29f56ab's migrations to
0058, seeded business + 3 WhatsApp orders:
| Step | Result |
|---|---|
| (a) 29f56ab at 0058: health, owner login, orders list | PASS (200 / token / 200) |
| (b) upgrade to 0058a using the bridge build | PASS |
| (c1) plain 29f56ab `alembic upgrade head` at 0058a (= start.sh:5) | FAIL as predicted: "Can't locate revision" |
| (c2) plain 29f56ab app (uvicorn) at 0058a: health, login, list | PASS |
| (c3) bridge build at 0058a: `alembic upgrade head` no-op, health, login, list | PASS |
| (d) new code at 0058a: enable tenant, public menu, place WEB order (201, BO-000001) | PASS |
| (e) bridge and plain-29f56ab app at 0058a with that WEB order present: list shows it; advance its status; create a manual order | PASS (200/200/201) |
| (f) `alembic downgrade -1` (0058a -> 0058): orders MANUAL=1 WEB=1 WHATSAPP=3 identical before/after; online_orders gone; plain 29f56ab `alembic upgrade head` no-op, boots, list, status change, manual order create | PASS |
| (g) re-upgrade to 0058a, downgrade/upgrade again, new code places another web order (201) | PASS |

**Which ships first.** Recommended: ship this branch first (it is based on production; the release is still blocked on
security steps). Then re-chain the release, not this file:
1. In `release/souk-2026`, edit `shared/migrations/versions/0059_delivery_kitchen_flow.py` (the release's first migration, currently `down_revision = "0058_business_menu_images"`):
   `down_revision = "0058a_online_ordering"`.
2. Merge `feat/online-ordering` into the release branch; resolve `shared/enums.py`, `shared/models/business.py`,
   `shared/models/__init__.py`, `backend/app/main.py`, `requirements.txt` by keeping both sides (the release also adds
   `KIOSK`, `VOICE` sources; keep `WEB`). Drop the duplicated netguard commit (ec967d3 = release 9efeaf5).
3. `alembic heads` must print exactly one head (`0100_wa_bot_mode`); run `alembic upgrade head` from 0058a and
   `downgrade 0058a_online_ordering` / `upgrade head` on a scratch DB; run unit, replay and real-DB suites.

If the release ships first instead: set this file's `down_revision = "0100_wa_bot_mode"` (one line), confirm
`alembic heads` shows `0058a_online_ordering` as the single head, re-run the tests. (Revision ids are opaque; the
`0058a` name stays.)

## 2. Backend (Render, existing web service)
Env vars to add:
```
ONLINE_ORDERING_PUBLIC_BASE_URL=https://order.nextgenintelligence.co.za
ALLOWED_ORIGINS=<existing value>,https://order.nextgenintelligence.co.za
```
Deploy = merge to main; the existing boot runs `alembic upgrade head` (0058 -> 0058a). New dependency `segno==1.6.6`
installs from requirements.txt. Every business stays OFF (server default false). Smoke after deploy (GET only):
`GET /v1/online/<any-slug>/menu` -> 404 STOREFRONT_NOT_FOUND for every tenant until one is switched on.

## 3. Customer site hosting (R0, commercially permitted)
Terms read on 2026-12-14:
- **Vercel Hobby: not allowed.** Vercel Terms of Service (last updated 2026-10-19), section 4 "Hobby Plan": "You shall
  only use the Services under a Hobby plan for your personal or non-commercial use." (https://vercel.com/legal/terms).
  The existing Vercel projects need checking against this too (owner action).
- **Render static site:** https://render.com/docs/free: "Static sites are free to deploy on Render" and "they count against
  your monthly included amounts of outbound bandwidth and pipeline minutes"; https://render.com/pricing: Hobby includes
  5 GB outbound/month, then $0.15/GB; the Hobby tier is described as "For individuals building personal projects and
  prototypes" but the page states no formal commercial-use ban. A ~55 KB site + menu images is well under 5 GB for one
  stall. `render.yaml` is in the site repo.
- **Cloudflare Pages Free:** https://developers.cloudflare.com/pages/platform/limits/ lists 500 builds/month, 100 custom
  domains per project, 20,000 files; it states no bandwidth limit for static assets and I found no commercial-use
  restriction on the pages read. Unknown: the Cloudflare self-serve terms text itself was not read.
- **Recommended:** Render static site in the same Render workspace as the backend (one vendor, no Vercel-Hobby issue,
  R0 within 5 GB/month). Fallback: Cloudflare Pages. Either is a no-cost sign-up the owner must do; none was made.

Render steps: New -> Static Site -> repo `nextgen-online-ordering`, build `npm ci && npm run build`, publish `dist`,
env `VITE_API_BASE_URL=https://api.nextgenintelligence.co.za`, rewrite `/*` -> `/index.html` (in render.yaml).

## 4. DNS
At the DNS host for nextgenintelligence.co.za: `CNAME order -> <service>.onrender.com` (or the Pages target), then add
`order.nextgenintelligence.co.za` as a custom domain on the static site; TLS is issued automatically.

## 5. Staff and manager
Merge both `feat/online-ordering-web` branches; their hosts redeploy. No env change.

## 6. Turn on for one tenant
Manager -> Online Ordering -> switch on, check hours/payment/prep, download or print the QR poster.
Slug changes are admin-only (admin API), by design.

## 7. Rollback (in this order)
1. Switch the tenant off in the manager (instant).
2. Remove/park the static site or its custom domain; remove the `order` CNAME.
3. Backend: redeploy the bridge build (`release/online-ordering-bridge` @ `c1b6dc5`, section 1): old code that still
   contains the 0058a migration file, so it boots on a DB at 0058a. Do NOT redeploy plain 29f56ab/a78a436 while the DB
   is at 0058a. Downgrading the schema (`alembic downgrade 0058_business_menu_images`, drops `online_orders` and the 5
   columns; web orders stay as ordinary orders with source WEB, their tracking links stop) is optional and can be done
   later from the bridge or the new code; only after it can plain 29f56ab be deployed.
4. Revert staff/manager merges if wanted (they only add a badge and a page).

## 8. Multi-location + custom domain (migration 0058b, 2026-12-16)
Branch `feat/multi-location-online` (backend a08a815, on top of 18cc81e). Local only; nothing pushed or deployed.

**Migration `0058b_multi_location`** (down_revision `0058a_online_ordering`), expand-only:
- new table `business_locations` (business_id, slug unique per business, name, address_label, is_active,
  online_enabled, online_paused, hours JSONB NULL = follow business online hours, prep_minutes NULL = follow business,
  sort_order);
- new table `business_domains` (hostname unique, lower-case CHECK, verified default false, business_id);
- `orders.location_id` UUID NULL, FK `ON DELETE SET NULL`, indexed.
Old code (0058a and 29f56ab) never reads these, and every existing row gets NULL/defaults.

Verified on isolated docker Postgres (127.0.0.1:56010):
- fresh DB `ml_online_1`: 0 -> 0058b, downgrade to 0058a, upgrade to 0058b again: clean; constraint names follow the
  naming convention (`ck_business_locations_prep_minutes_range`, `ck_business_domains_hostname_lower`, ...).
- this branch's real-DB suite on it: 282 passed (263 previous + 19 new in `test_online_multilocation_realdb.py`).
- fresh DB `ml_bridge_1` at 0058b: the new bridge build's `alembic upgrade head` (the start.sh boot step) is a no-op
  and its real-DB suite passes 227/227; the old bridge `c1b6dc5` fails with "Can't locate revision
  '0058b_multi_location'" exactly as the 0058a hazard predicted.

**Bridge must carry 0058b too.** New branch `release/online-ordering-bridge-0058b` @ `416f85d` = `c1b6dc5` + a
byte-identical `0058b_multi_location.py` (git blob `e6bfac7f...` on both branches). Once the DB is at 0058b, the
rollback target is 416f85d, never c1b6dc5 or plain 29f56ab. Schema rollback: `alembic downgrade 0058a_online_ordering`
(drops the two tables and `orders.location_id`; location on past orders is lost, orders stay) from 416f85d or new code.

**Order of production changes:** backup -> deploy backend (start.sh migrates 0058 -> 0058a -> 0058b) -> insert the
tenant's location and domain rows (SQL, admin only) -> `ALLOWED_ORIGINS` += `https://aicha.africa,https://www.aicha.africa`
-> site on Cloudflare Pages with custom domain -> staff till build (location label). Exact commands and rows:
`C:\Users\junsm\Downloads\NextGen-Client-AiCHA\DOMAIN_SETUP_aicha.africa.md` (RELEASE_APPROVAL_CHECKPOINT).

**CORS:** `ALLOWED_ORIGINS` is read from env (config.py:144) and split on commas in main.py; no code change is needed,
only the Render env var. Product images are plain `<img>` loads of public storage URLs and need no CORS.
