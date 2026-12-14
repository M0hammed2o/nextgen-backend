# Mia / business development: implementation ledger

This is the single running record for the Mia programme. Update it at the end of every work session. Dates are SAST.

## Production baseline (verified 2026-12-14)

- Backend `origin/main` = `a78a436`, the PR #12 merge. Alembic head is `0058_business_menu_images`. Render: Starter instance (512 MiB, 0.5 CPU), per the owner.
- Website live on the backend. `nextgenintelligence.co.za` resolves to 216.24.57.1, and `www` is a CNAME to the backend's onrender address.
- Live checks, pinned to Render's IP while the local resolver was stale:
  - `check-hosted --production`: 60 pages, 0 problems.
  - Browser suite at 390 px and 1440 px: 63 routes, 126 page checks, 0 failures.
  - API `/health` and `/ready` return 200, and `app.` returns 200.
- Not checked:
  - Business Hub verification status (owner dashboard).
  - A POS login/order smoke test (needs credentials).

## Phase status

| # | Phase | Status | Branch / commits | Tests |
|---|---|---|---|---|
| 1 | Production website regression | **Done** (above) | – | live checks above |
| 2 | Contact form | **Built, release-prepped, not deployed** (PR #13) | backend `feat/mia-contact` `1c423da`; website `90d4019` (form) + `legal/privacy-2.1` `fbc3a57` (draft policy) | full suite 3854/0/90; contact unit 22 + isolation 2 + router 14; real-DB 10 (incl. concurrency + RLS); website 133/133; browser E2E pass |
| 3 | Existing Mia branch integration | **Ported (backend), not deployed** | backend `feat/mia-port` (stacked on `feat/mia-contact`) | Mia unit 330 pass; Mia real-DB 141 pass / 4 fail (pre-existing date-bound, identical on 139e433) / 3 skipped (RC-only AI-email integration) |
| 4–8 | Email agent, AI replies, consultations, lead research, campaigns | Not started | – | – |
| 9 | Dashboard | Not started (UI exists on admin `feat/sales-assistant-ui` `0ba8155`, simulation only) | – | – |
| 10 | Voice | Not started (Mia's voice/telephony modules are mocks) | – | – |
| 11 | Integration and controlled release | Not started | – | – |

## Phase 2: contact form

- **Flow:** the browser sends `POST /api/contact`, same-origin on the apex. The marketing router forwards **only** that path, and only on the apex, to `/v1/marketing/contact`. Every other API path on the marketing hosts still returns 404/405.
- **Checks on each submission:**
  - Origin allowlist; body capped at 16 KB; validation that mirrors the website's zod schema.
  - CR/LF are stripped from single-line fields, so nothing can be injected into email headers.
  - Honeypot and a 3-second minimum fill time.
  - Optional Turnstile.
  - Rate limit of `5/minute;20/day` per IP, on top of the router's 240 requests per minute.
  - Duplicates: same idempotency key, or the same email and message within 24 h.
- **Storage:** the enquiry and a `received` event are committed **before** `{"ok": true}` is returned.
- **Marketing consent:** a separate, never pre-ticked checkbox. It is stored with a timestamp and the exact wording, and a DB CHECK refuses consent without a timestamp. Tests check that the wording matches the website.
- **Emails:** a worker cron runs every minute and sends the founder notification and Mia's acknowledgement over Migadu SMTP (stdlib `smtplib`, no new dependency).
  - Retries use exponential backoff capped at 6 hours. After 8 attempts the status becomes `failed`.
  - The two emails have independent statuses, so the founder is never notified twice.
  - With no SMTP credentials, rows stay `pending` and are sent once credentials are set.
- **Migration:** `0058a_marketing_enquiries`. It only creates two tables: `marketing_enquiries` and `marketing_enquiry_events`. There is no `business_id`; this is platform-internal data, not tenant data.

### Activation, in order (each step needs owner action or approval)

1. Owner approves the Privacy Policy 2.1 text (website `docs/legal/PROPOSED_PRIVACY_2.1_CONTACT_FORM.md`). The published 2.0 text describes Cloudflare and Resend, which would become inaccurate.
2. The `mia@nextgenintelligence.co.za` mailbox must exist in Migadu. **Unknown:** whether it exists, and whether the plan includes it at no extra cost. Migadu prices per domain or account rather than per mailbox (likely, not verified for this account).
3. Merge and deploy `feat/mia-contact` with `MARKETING_CONTACT_ENABLED=false`. Migration `0058a` runs on deploy.
4. Publish Privacy 2.1. Then build the website with `npm run build:backend` and sync it with `tools/sync_marketing_site.py`.
5. Set these env vars on the web service **and the worker**:
   - `MARKETING_CONTACT_ENABLED=true`
   - `MIA_SMTP_USERNAME=mia@nextgenintelligence.co.za`
   - `MIA_SMTP_PASSWORD` (a secret; store it in Render only)
   - optionally `MARKETING_CONTACT_NOTIFY_TO` (default `info@`)
6. Submit one real test enquiry. Check that the founder notification and the acknowledgement arrive, that the row reads `sent`/`sent`, and that SPF/DKIM pass for mail from `mia@`.

**Rollback:** set `MARKETING_CONTACT_ENABLED=false`. The form then shows "temporarily unavailable", nothing is lost, and stored enquiries are kept.

## Phase 3: the existing Mia branch

**Finding (2026-12-14):** `feat/sales-assistant-staging` sits on top of the unreleased release candidate: 301 commits and migrations `0059`–`0087`. It cannot be merged without shipping that whole candidate. Two things tie it there:

- Its migrations `0088` and `0089` revise `0087`.
- Its modules import `backend/app/voice/*`, which exists only on the candidate line.

It is simulation-only: DB CHECKs force `mode='SIMULATION'`, and it has no SMTP, IMAP, telephony or LLM code.

**Plan (no rebuild):**

- Port the `admin_api/app/sales` module, its model, routes, tests and the admin UI onto `origin/main`.
- Re-chain the migrations after `0058a`.
- Vendor or replace the few `backend/app/voice` types it uses: `Transcript`, `EventType`, `Audio`, `CallEvent`, `normalize_number` and the fakes.
- Re-run its 98 unit and 134 real-DB tests.

Then extend it with a real email channel next to its simulated call channel, keeping its compliance engine (POPIA s69, CPA, suppression, caps, emergency stop) as the single gate.

## Phase 3: port record (2026-12-14)

- Copied from `139e433`, unchanged:
  - `admin_api/app/sales/*` and `routes_sales_assistant.py`
  - `admin_api/app/schemas/sales_assistant.py` and `shared/models/sales_assistant.py`
  - tests and docs, the cost-model scripts
  - `shared/migrations/lock_safety.py` (a migration helper)
- **Migrations re-chained:** `0088` → `0058b_sales_assistant` (revises `0058a`) and `0089` → `0058c_sales_crm_qualification`. The schema is unchanged. Up/down/up was verified on a fresh Postgres that has Supabase-style roles.
- **Voice dependency isolated:** `backend/app/voice/{types,synthetic}` and `normalize_number` are vendored into `admin_api/app/sales/voice.py`. They are pure Python. The release candidate's voice-ordering prototype is **not** ported. When the candidate merges, consolidate onto `backend/app/voice`.
- **Settings and wiring:**
  - `SALES_ASSISTANT_ENABLED` (default false) and the `SALES_LOOKUP_HMAC_KEY*` settings were added to config.
  - Admin start-up refuses to run with Mia on unless `CREDENTIALS_ENCRYPTION_KEY` is set and `SALES_LOOKUP_HMAC_KEY` is at least 32 characters.
  - The router is mounted under `/admin/sales-assistant`, behind `require_super_admin`.
- **Test harness:** `tests/integration/_db.py` now uses `autoflush=False`, matching production `backend/app/db/session.py`. That was the release candidate's own fix.
- **Not ported:**
  - `admin_api/app/services/ai_email_suppression.py`, which would be unused on main. Its 3 tests are skipped with the reason stated.
  - Sales wallets, the voice-ordering prototype and all other release-candidate features.
- **Pre-existing defect (BUG-0294):** 4 Mia real-DB tests hard-code dates around 2026-12-01, while the database stamps `now()`. Since 2026-12-14 they fail, and they fail the same way on `139e433`. Fix: inject a clock or move the fixtures to dates relative to today.
- **Admin UI:** `feat/sales-assistant-ui` `0ba8155` is mixed with release-candidate UI (events, organisations, and others). It needs the same selective port, which is scheduled with Phase 9 (dashboard).

## Migration chain note

Production is at `0058`; these branches add `0058a` (contact) and `0058b`/`0058c` (Mia). The release candidate also branches from `0058` (`0059`–`0087`). Whichever merges second needs an Alembic merge revision, because `start.sh` runs `upgrade head`, which fails with two heads. Both sides only add tables or columns, so merge order is free.

## Environment variables added

| Variable | Default | Purpose |
|---|---|---|
| `MARKETING_SITE_ENABLED` / `_HOSTS` / `_ROOT` / `_RATE_LIMIT_PER_MINUTE` | false / apex, www / `/app/marketing_site/dist` / 240 | Website hosting (PR #12, live) |
| `MARKETING_CONTACT_ENABLED` | false | Contact endpoint |
| `MARKETING_CONTACT_ALLOWED_ORIGINS` | apex, www (https) | Origin allowlist |
| `MARKETING_CONTACT_RATE_LIMIT` | `5/minute;20/day` | Per-IP limit |
| `MARKETING_CONTACT_NOTIFY_TO` | `info@nextgenintelligence.co.za` | Founder notifications |
| `TURNSTILE_SECRET_KEY` | blank | Optional bot check (needs a matching `VITE_TURNSTILE_SITE_KEY` in the website build) |
| `MIA_SMTP_HOST` / `_PORT` / `_USERNAME` / `_PASSWORD` | `smtp.migadu.com` / 465 / blank / blank | Mia outbound mail |
| `MIA_FROM_ADDRESS` / `MIA_FROM_NAME` | `mia@…` / "Mia, NextGen Intelligence AI assistant" | Sender identity |

## Operating cost estimate (contact form)

No new services. Each enquiry costs one DB insert, two SMTP sends and no AI calls. The worker cron does no work at all when disabled, and a single indexed query per minute when enabled. **Derived:** negligible against the existing Starter instance and the Supabase plan.

## Known limitations

- No reply handling yet; inbound IMAP is Phase 4. Replies to Mia's acknowledgement go to `info@` (Reply-To).
- No unsubscribe link yet. Acknowledgements are transactional, not marketing. Marketing sends must wait for the Phase 8 suppression and unsubscribe handling.
- The founder notification goes to `info@`. The owner's personal address was not supplied.
