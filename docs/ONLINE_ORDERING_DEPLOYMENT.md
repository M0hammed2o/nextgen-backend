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
- **Rollback hazard (verified):** production code without 0058a cannot boot against a DB at 0058a: `start.sh` (`set -e`)
  runs `alembic upgrade head`, which fails with "Can't locate revision identified by '0058a_online_ordering'".
  To roll back the code you must FIRST run `alembic downgrade 0058_business_menu_images` with this branch's code.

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
3. Backend: with THIS branch's code still deployed, run `alembic downgrade 0058_business_menu_images` (drops
   `online_orders` and the 5 columns; web orders stay as ordinary orders with source WEB, their tracking links stop),
   then revert the backend merge. Never revert the code first (boot would fail, see section 1).
4. Revert staff/manager merges if wanted (they only add a badge and a page).
