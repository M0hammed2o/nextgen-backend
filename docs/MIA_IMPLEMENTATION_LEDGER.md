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
| 3 | Existing Mia branch integration | **Ported (backend), not deployed** | backend `feat/mia-port` `8ddbd98` (stacked on `feat/mia-contact`) | see 2026-12-15 below |
| 3a | Hardening (BUG-0294, shared suppression, RLS, BUG-0293 remediation, send reliability) | **Done locally, not deployed** | backend `feat/mia-hardening` `07dd400`, `81a567c`, `305d8d9` | see 2026-12-15 below |
| 4–6 | Email management (IMAP, threading, classification, grounded drafts, consultations, notifications, follow-ups, bounces, unsubscribe, daily summary) | **Built, simulation only, not deployed** | `feat/mia-hardening` `c284185` | unit 33 + real-DB 12 |
| 3b | Autonomy controls, Reply-To `mia@`, pause/resume | **Built, not deployed** | `9107f32` | real-DB (auto-send, pause, simulated-row guard) |
| 7 | Lead research (8 sectors, KZN first) | **Built, simulated source; live fetcher off** | `ef8cc81` | real-DB 6 research tests |
| 8 | E-mail campaigns | **Built, SIMULATION-only by DB constraint** | `9107f32` | real-DB 8 |
| 8a | AI provider layer (budget, rate, usage, fallbacks) | **Built; provider `none` by default** | `ef8cc81` | real-DB 4 AI tests |
| 9 | Dashboard | **Built, not deployed.** Backend API `/admin/sales-assistant/mia/*` (`ef8cc81`); admin suite `feat/mia-dashboard`: `60b95d9` (selective port of `0ba8155`), `fc15754`, `58250ec` (10 Mia pages) | admin + backend | admin typecheck clean, vitest 206/206, build OK; no browser run |
| 10 | Voice | **Evaluation only** (`docs/MIA_VOICE_EVALUATION.md`); voice/telephony modules remain mocks; nothing purchased | `ef8cc81` | – |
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

## 2026-12-15: hardening and email management (branch `feat/mia-hardening`, stacked on `feat/mia-port`)

| Commit | What |
|---|---|
| `07dd400` | **BUG-0294 fixed.** `T0` is now the next Tuesday at least 7 days ahead with two holiday-free weeks, derived from the real clock; every hard-coded December 2026 date is `T0`-relative. No assertion removed or weakened. **One shared do-not-contact list:** `admin_api/app/services/ai_email_suppression.py` ported with its wiring in AI Email Outreach (send list, send-eligibility, import-confirm). The 3 previously skipped tests now run and pass. |
| `81a567c` | `0058d_sales_rls`: RLS + API-role revoke on all 13 `sales_*` tables. `0058e_platform_rls`: the BUG-0293 remediation for every other `public` table, view and sequence, with a pre-flight that refuses unless the app role owns the tables or bypasses RLS. `docs/SUPABASE_DATA_API_AUDIT.md`: read-only production check, dependencies, rollback. |
| `305d8d9` | Contact-form sending: lease-claimed, per-email commit, stable Message-ID, 45 s run budget. At-least-once, not exactly-once. |
| `c284185` | Mia email management, `0058f_mia_email` (see below). |
| `49fe353` | Fixes from an independent security review (read-only reviewer agent): forged bounces can no longer suppress anyone; size and time bounds on inbound mail; founder notifications capped at 3 per sender per day; spoofed thread replies change nothing; mail claiming to be from Mia is escalated; 0058e pre-flight ignores extension-owned tables. 7 regression tests. Unit 4232/0; Mia mail + RLS real-DB 56/0. |

### What Mia's email engine does (`admin_api/app/sales/mail/`)

- Read-only IMAP (UID, `BODY.PEEK`, UIDVALIDITY); Message-ID de-duplication; threading by `In-Reply-To`/`References` only. A reply into a thread from a different address is escalated.
- A rule classifier always runs. A model may refine the result but can never remove an escalation. No model is called by default.
- Permissions are fixed per category in code. Pricing, support, partnership, legal, complaint, rescheduling, unclear, possible injection, and anyone on the do-not-contact list go to a person.
- Drafts are knowledge-grounded and say Mia is an AI. They contain no prices and no invented times.
- An outbound guard checks every draft for prices, claims the knowledge base doesn't back, foreign links or addresses, secret-like strings, and a missing AI disclosure.
- Every customer email waits for a super-admin's approval unless `MIA_AUTO_SEND_CATEGORIES` lists its category (default: empty).
- Unsubscribe and permanent bounces go to the shared `sales_suppressions` list. The list is re-checked at approval and again at send.
- Other behaviour:
  - one follow-up per conversation, approved by a person and cancelled when the person replies;
  - consultation requests, with times only from a configured rep calendar;
  - founder notifications;
  - a daily summary at 07:00 Africa/Johannesburg.
- Super-admin routes under `/v1/admin/sales-assistant/mail/*`. Lists never decrypt; detail reads are audited.
- The worker cron (every 2 minutes) does nothing unless `MIA_EMAIL_ENABLED` and `SALES_ASSISTANT_ENABLED` are both on. Each run is bounded to 50 messages and 45 s.

### Test results (local Postgres 16; Supabase roles and default grants emulated; run as a non-superuser, non-BYPASSRLS owner, as on Supabase)

- Unit suite: 4230 passed, 0 failed, 90 skipped.
- Integration suite: 398 passed + 1 skipped (btree_gist fallback). The first run had 1 failure: a probe table I created by hand for the refusal test. After dropping it, the RLS file passes 4/4.
- Migrations `0058` → `0058f`: down and up clean.
- Not tested: real IMAP or SMTP (no credentials); a real Supabase project; production.

## 2026-12-15 (second pass): research, campaigns, autonomy, AI, dashboard API, reliability

| Commit | What |
|---|---|
| `151a6e4` | **BUG-0293 hardening is no longer a migration.** `0058e_platform_rls` removed from the chain (`0058f` now follows `0058d`), so it can never apply on deploy or ride with the contact-form release. Replaced by `shared/platform_rls.py` + `scripts/platform_rls_hardening.py` (`audit` read-only and catalogue-only / `apply --confirm` in one transaction / `rollback --confirm`). Pre-flight P1 (applying role owns or bypasses RLS on every table) and P2 (no other reader role would silently lose rows; explicit `--allow-role`). The audit also reports SECURITY DEFINER functions, views without `security_invoker`, realtime-published tables, storage RLS and policies. New finding: function EXECUTE is granted to PUBLIC by default, so revoking `anon` alone left RPC callable; apply now revokes EXECUTE from PUBLIC on non-trigger, non-extension functions. Real-DB 5/5. |
| `aecd4ea` | **Workload isolation.** Hard deadline (`asyncio.wait_for`, 55 s) inside the contact-mail and Mia jobs plus ARQ `timeout=60`; SMTP and IMAP socket timeouts 15 s; IMAP fetch stops taking messages after 20 s; `LEASE` derived from the slowest possible abandoned SMTP thread (7 operations x 15 s + 60 s = 165 s, was 10 min), shared by both senders. Unit 7. |
| `9107f32` | Reply-To `mia@` (`MARKETING_ACK_REPLY_TO`); `mia_controls` (pause, autonomy, budgets); e-mail campaigns; `0058g_mia_growth`. |
| `ef8cc81` | Lead research, AI provider layer, `/admin/sales-assistant/mia/*` routes, research cron, voice evaluation. |
| `c6f4738` | Independent security review (read-only agent): 4 Medium, 4 Low, all fixed (BUG-0296), plus BUG-0295 (quadratic e-mail regexes) found while testing. Self-verified fixes. |

**Final regression (2026-12-15, local Postgres 16, Supabase roles emulated, non-superuser owner):** whole default collection `pytest` 4246 passed / 0 failed / 90 skipped (was 4232); integration 429 passed / 0 failed / 1 skipped (btree_gist fallback). Migrations `0058f` <-> `0058g` round trip clean. Not tested: production, real Supabase, real IMAP/SMTP, real model, browser run of the admin UI. One real outbound request was made during testing: a read-only GET of https://example.com to prove the pinned-IP fetch still verifies TLS.

### Autonomy (owner decision 2026-12-15: off until the pilot is approved)

A customer reply is sent without a person only if ALL hold: Mia not paused and no emergency stop; the category is in the env ceiling `MIA_AUTO_SEND_CATEGORIES` (blank in production = nothing); the owner switched auto-send on in the dashboard and ticked the category; the category is routine (`SALES_ENQUIRY`, `CONSULTATION_REQUEST` only); confidence >= the owner threshold (default 85; a model opinion is capped at 80); no prompt-injection signal; the drafted reply passes the outbound guard; the sender is not suppressed; today's cap (default 20) is not used up. Pricing/quotations, legal and contractual wording (contract, agreement, NDA, SLA, purchase order, liability), complaints, support/technical, partnerships, reschedules and unclassified mail always go to a person. Every held draft records why (`sales.mail.held_for_review`).

### Is the email intelligence rules, generative or hybrid?

**Hybrid with a hard boundary** (verified in code). Rules decide categories, escalation, eligibility and every word a customer receives (templates + knowledge base + published website wording). A model, if configured (`MIA_LLM_PROVIDER`), returns only a category from a fixed list as a second opinion; it can add an escalation, never remove one, and never writes customer text. Default provider is `none`: no model is called in this release.

### Lead research

Sectors: construction, AI cameras/security, property management, inventory, restaurant/retail POS, fleet governance, gyms/private establishments, custom software/AI. Regions: the nine provinces, KZN by default. Each company row cites its source (URL, fetch time, HTTP status, content hash, whether the name appeared on it); each observed signal points to its source; confidence is a stated formula; recommendations come from `portfolio.py`. De-duplication by domain and by normalised name + city. Monthly and per-run request budgets. Daily job 03:15 SAST, off until switched on. Every company is `NO_CONSENT`; promotion creates a lead without consent, so it cannot be e-mailed or called until a person records a lawful basis.

**Not built:** automated discovery. Finding businesses without a URL needs a places/company-registry API, a paid service. The live fetcher (`MIA_RESEARCH_LIVE`) reads only URLs the owner submits: robots.txt honoured, public http(s) only, private and metadata addresses refused, 10 s, 500 KB, 3 redirects.

### What Mia may say in outreach (`admin_api/app/sales/portfolio.py`)

Only the live website (`main`) and the verified knowledge base. The live site names three clients (Midlands Builders Supply, Muscle Factory Gym, MNJ Systems) and publishes no prices. The approved redesign (`12eaee3`, unmerged) names more clients and states that Proplyst and GenBridge Fleet Governance are owned by GENBRIDGE (Pty) Ltd; Mia does not cite it until it is live. Campaign-ready sectors: restaurant/retail POS, inventory, gyms, custom software, construction. Held: AI cameras (published as In Development), property management and fleet (not on the live site; ownership and terms need the owner's confirmation).

### E-mail campaigns

On the existing `sales_campaigns`/`sales_campaign_leads` tables (`channel = EMAIL`). Audience filters, eligibility per lead (verified EMAIL consent, shared do-not-contact list, lead status), preview of every e-mail in the sequence, business hours only (Mon to Fri 08:00 to 17:00 SAST, excluding public holidays), campaign and global daily caps, up to 2 follow-ups, reply/unsubscribe/bounce suspend the lead immediately, report (sent, replies, unsubscribes, bounces, reply rate), pause/resume/cancel, and the emergency stop pauses them. `mode = 'SIMULATION'` is a database constraint; simulation reaches only synthetic leads on `synthetic.example.test`; a simulated row is never handed to a live sender.

### Reconciliation with the release candidate

The RC (`integration/release-hardening`) branches from `0058` with `0059`–`0087`. These branches add `0058a`–`0058f` on the same parent. When the RC merges, add one Alembic merge revision joining both heads. The RC's own `0088`/`0089` are the originals of `0058b`/`0058c`; those must **not** be applied twice. Drop them from the RC (the schema is identical) or make them no-ops when the tables exist. The chain on this branch is now `0058a`, `0058b`, `0058c`, `0058d`, `0058f`, `0058g` (`0058e` was removed). Platform-wide hardening is applied separately with `scripts/platform_rls_hardening.py` after the RC merge, so RC tables are covered too.

### Owner decisions

- Decided 2026-12-15: Reply-To `mia@` (done); founder notifications stay on `info@`; automatic replies stay off until the pilot is approved (`MIA_AUTO_SEND_CATEGORIES` blank in Render; dashboard auto-send off).
- Open: `MIA_CONSULTATION_REP_ID`; whether property management and fleet may be promoted (ownership/terms); merging the website redesign (unlocks the larger client list); any paid discovery source; the voice approvals listed in `docs/MIA_VOICE_EVALUATION.md`; a correction to `costs.py`'s Twilio mobile rate (the evaluation found it about 7.5 times too low).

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
| `MIA_EMAIL_ENABLED` | false | Worker runs the Mia email cycle (worker service) |
| `MIA_EMAIL_LIVE` | false | Real IMAP/SMTP instead of the simulated mailbox (owner approval) |
| `MIA_IMAP_HOST` / `_PORT` / `_USERNAME` / `_PASSWORD` | `imap.migadu.com` / 993 / blank / blank | Mia inbox (password = Render secret, worker only) |
| `MIA_AUTO_SEND_CATEGORIES` | blank | Categories Mia may send without approval (blank = none) |
| `MIA_FOLLOW_UP_DAYS` / `MIA_DAILY_SUMMARY_HOUR` | 3 / 7 | Follow-up delay (business days); summary hour (SAST) |
| `MIA_CONSULTATION_REP_ID` | blank | Admin user whose calendar hours Mia may offer |
| `MARKETING_ACK_REPLY_TO` | `mia@nextgenintelligence.co.za` | Reply-To on the contact acknowledgement |
| `MIA_RESEARCH_LIVE` | false | Live fetcher for owner-submitted URLs (else simulated source) |
| `MIA_LLM_PROVIDER` / `_MODEL` | `none` / `gpt-4o-mini` | `none`, `openai` (existing key), `local` |
| `MIA_LLM_LOCAL_URL` / `_LOCAL_MODEL` / `_TIMEOUT_SECONDS` | blank / `llama3.1:8b` / 12 | Optional OpenAI-compatible endpoint (Mac Mini); never required |

Dashboard-owned settings (table `mia_controls`, not env): pause, auto-send switch/categories/threshold/cap, research on/off/sectors/regions/budgets, AI monthly budget (default 0 = no model call) and rate, global campaign daily cap.

## Operating cost estimate (contact form)

No new services. Each enquiry costs one DB insert, two SMTP sends and no AI calls. The worker cron does no work at all when disabled, and a single indexed query per minute when enabled. **Derived:** negligible against the existing Starter instance and the Supabase plan.

## Operating cost estimate (email engine)

No new services and no AI calls (rule classifier, template drafts). With `MIA_EMAIL_ENABLED`, the worker does one IMAP poll and a few indexed queries every 2 minutes. Migadu IMAP/SMTP is included in the existing mailbox plan (**Likely**: confirm the plan's limits in Migadu). **Derived:** negligible on the Starter instance. A model classifier, if approved later, would be the first per-email cost.

## Operating cost estimate (research, campaigns, AI)

- Research: public-website fetches only; R0 per request. **Derived** at the default 500 requests/month: negligible bandwidth.
- Campaigns: through the existing Migadu mailbox; R0 per message (**Likely**; confirm Migadu's sending limits before any live campaign).
- AI (if enabled with `openai`): about 200 input + 10 output tokens per classification. At R2.70/R10.80 per million tokens (**Assumption**: USD 0.15/0.60, R18/USD, as in `backend/app/llm/provider.py`), that is about R0.0006 per e-mail; 1,000 e-mails a month is about R0.60. The tracker rounds each call up to 1 cent, so its figure overstates (about R10 for 1,000 calls). Default budget is R0: no calls.
- Voice: see `docs/MIA_VOICE_EVALUATION.md` (about R3.59 per 5-minute mobile call on the recommended stack; nothing purchased).

## Known limitations

- Inbound handling, campaigns and research run in simulation only; nothing has been tested against real IMAP/SMTP, a real website fetch in production, or a real model.
- Live campaigns: the gate now exists (`0058h`, see below); live sending still needs both flags and the owner's per-campaign authorisation.
- Discovery is built (OSM); it needs an owner-chosen source (Geofabrik extract or own Overpass server) before it can run.
- Duplicate-delivery risk remains (at-least-once): a crash between the provider accepting a message and the commit re-sends it once after `LEASE` (165 s), with the same Message-ID. A job cancelled at its hard deadline cannot stop an SMTP thread already running; the lease outlives it.
- The worker has no queue priorities (ARQ). Mia's jobs hold at most 3 of the default 10 job slots (contact mail, e-mail cycle, research), each for at most 60 s, with blocking I/O in threads, so the event loop serving WhatsApp/POS jobs is never blocked.
- The founder notification goes to `info@`. The owner's personal address was not supplied.


## 2026-12-15 (final pass): discovery, website, AI drafting, DB security, calendar, live gate, voice, release

These commits are on `feat/mia-hardening` after `341854c`. All are local until pushed, and nothing is deployed.

| Commit | What |
|---|---|
| `6f22e05` | `portfolio.py` rebuilt from the **live** website (`f1280a1`): verbatim client statements. Property and fleet are attributed to GenBridge (Pty) Ltd and held back from campaigns; no commercial arrangement is stated |
| `d5fd466` | OSM business discovery: 8 sectors; KZN towns first, then the province, configurable nationally; dedupe; directory listing confirmed against the business's own site; budgets. The public FOSSGIS Overpass is refused (it forbids commercial use) |
| `ea8a1f7` | Hybrid AI drafting (`mail/compose_ai.py`): retrieval of approved knowledge, cited structured output, claim check (citations, times, commitments, names), outbound guard, budget, rules fallback. AI drafts are never auto-sent |
| `95f26a6` | RLS hardening script v2: a full privilege snapshot (including inherited and implicit PUBLIC function defaults), a per-change restore, and a verified rollback. Test DB: 824 changes applied and rolled back, with identical before/after snapshots |
| `f95da59`, `df7e254` | `0058h`: consultation calendar (hours, 30-min slots, 15-min buffer, customer confirmation required, reschedule/cancel, 24 h reminder, founder notices) and the live campaign gate (flags, a per-campaign authorisation pinned to a copy hash, a final check before each send, 7-day frequency). Also a model/migration drift test |
| `89f5609` | `costs.py`: FX 17.61; non-ZA caller-ID Twilio profile |
| `529bbb5`, `c5a6ae3` | Inbound voice on the mock provider (`accept()`, AI disclosure, no read-back of caller data). **Correction:** the earlier "Twilio mobile understated 7.5×" finding was wrong. 0.0499 USD/min is the ZA caller-ID rate |
| `eb51cea` | `docs/MIA_RELEASE_PLAN.md`: PR and merge order, env vars, activation gates, rollback |

**Website, corrected:** the live site is backend `marketing_site/dist`, built from website `f1280a1` (branch `redesign/2026-enterprise`), **not** website `main`. Draft PR M0hammed2o/nextgen-website#1 (`reconcile/main-to-live`) makes `main` equal to the live tree and changes nothing live.

**Migrations:** `0058h_mia_live_ready` (head of this line). Its upgrade/downgrade round trip was checked on the test DB. The downgrade refuses while LIVE campaigns exist.

**Costs, Derived at R17.61/USD:** an inbound/outbound 5-minute mobile call costs about R6.12 on a Twilio ZA number, about R3.66 on an SA SIP trunk, and about R34.74 on Twilio with a non-ZA caller ID. Nothing has been purchased.

**Owner actions:** see `docs/MIA_RELEASE_PLAN.md` §4.

### Final security review and fixes (2026-12-15/16)

An independent read-only reviewer found 0 Critical/High, 3 Medium and 6 Low issues (BUG-0299). M1–M3 and L3–L5 are fixed in backend `e3d789e` and admin `379cede`; L1, L2 and L6 remain open (Low).

**Admin suite (`feat/mia-dashboard`):**
- `8bb07a6`: consultation confirm requires the customer-agreed and own-calendar boxes; meeting format; reschedule; cancel reason; live authorise/revoke with the copy fingerprint shown; Discovery on/off.
- `015231e`: mobile action layout; LIVE pill.
- `379cede`: reschedule also requires the own-calendar box.

**Tests (local, 2026-12-16):**

| Suite | Result |
|---|---|
| Backend outside the integration tier (unit + replay) | 4251 passed, 0 failed, 90 skipped (after `e3d789e`) |
| Integration tier (real Postgres 16 as a non-superuser, NOBYPASSRLS owner) | 485 passed, 1 skipped (before `e3d789e`). After `e3d789e`: Mia campaigns + consultations 35/35; the Mia/sales/research/marketing unit set 438/0 |
| Admin | typecheck clean; vitest 216/216; build OK |
| Playwright (API mocked; 1440, 820, 390 px) | 18/18 passed; 78 screenshots in `v9/e2e-tests/evidence/mia-2026-12-15/` |

**Access boundary:**
- By grep, the manager and staff apps have no Mia or sales-assistant routes or calls.
- In the backend, every Mia router depends on `sales_admin`, which is `require_super_admin`.
- In the admin suite, the Mia routes are wrapped in `RoleRoute SUPER_ADMIN`.

**Not verified:**
- No real backend round trip from the browser.
- A successful live authorisation (the flags are off by design).


## 2026-12-16: final integration and controlled release

See `docs/MIA_RELEASE_REPORT_2026-12-16.md` (the single release report).

| Commit | What |
|---|---|
| `8f265ce` | BUG-0299 L1, L2, L6 fixed |
| `0ff150f` | `MIA_PILOT_RECIPIENTS` guard; KZN extract workflow |
| `3a4ada0` | Pilot and configuration guide |
| `f3aa25a` | Migration compatibility |
| `c9633c6` | Send-queue stall found by the real-backend E2E |

Admin: `5662bc0`.

Tests: backend 4320/0/22; integration 496/0/1; admin vitest 224/224; real-backend browser 13/13; mocked browser 18/18.
