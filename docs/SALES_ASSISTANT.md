# Mia: NextGen Intelligence's internal AI sales assistant

Status (2026-11-25): **built and tested in SIMULATION only.** No real number can be dialled, and no message can be sent, from this code. Live use needs the pilot plan (`SALES_ASSISTANT_PILOT_PLAN.md`) and an owner decision. **Live calling is still DISABLED and blocked by gates G1 to G8**; migration `0058c_sales_crm_qualification` adds CRM, compliance and booking hardening (section 8) and widens no simulation-only constraint.

Mia is an isolated internal module on the **admin plane**, beside AI Email Outreach. It never touches restaurant tenant data, and it is separate from restaurant voice ordering (`backend/app/voice`). From that module it reuses only the provider-neutral types (`Audio`, `Transcript`, `CallEvent`, the `Say`/`Silence`/`Hangup` script steps, `FakeSTT`/`FakeTTS`) and `normalize_number`.

Related documents:
- `SALES_ASSISTANT_COMPLIANCE.md`: law and controls.
- `SALES_ASSISTANT_COSTS.md`: cost model.
- `SALES_ASSISTANT_PROVIDERS.md`: telephony and speech options, and the accounts needed.
- `SALES_ASSISTANT_KNOWLEDGE_BASE.md`: the evidence behind every product claim.
- `SALES_ASSISTANT_PILOT_PLAN.md`: the live-pilot plan and readiness.

## 1. What it does (as built)

| Capability | Where | Notes |
|---|---|---|
| CRM: leads, CSV import (dry run, then confirm), dedup by number and by business name + city, statuses, interest, next action, follow-up status, assignment | `service.py`, `sales_leads` | Phone, e-mail, contact name and notes are encrypted at rest. Lists show only the last 4 digits. |
| Consent / lawful basis: channel, basis (express consent or existing customer), evidence type and reference, obtained and expiry dates, admin verification, withdrawal | `sales_consent_records` | **Only a GRANTED, VERIFIED, unexpired VOICE_CALL record makes a lead callable.** |
| Suppression (do-not-contact) | `sales_suppressions` | Keyed hashes only. Survives erasure. Opt-outs recorded in AI Email Outreach for the same number also block calls. |
| Eligibility engine (fail-closed, 25 codes) | `compliance.py` | Emergency stop; campaign state; synthetic-only in simulation; DNC; suppression; consent; CPA calling window; holidays; attempts and gap; callback due; active call; daily/monthly/campaign caps. |
| Campaigns (SIMULATION only) | `sales_campaigns`, `sales_campaign_leads` | Attempts 1 to 3, gap of at least 24 h, daily cap, budget. Auto-pause on caps; pause on emergency stop. |
| Mia's conversation engine | `dialogue.py` | Deterministic, slot-driven. Product claims come only from `knowledge_base.py`. Never quotes a price. |
| Reply guard on every utterance | `dialogue.ReplyGuard` | Missing AI disclosure, unapproved price, false booking claim, human impersonation, requests for sensitive data. A violating reply is replaced and the call is flagged for review. |
| Call loop: dial → human / voicemail / no answer / busy / failure → conversation → hang-up | `conversation.py`, `telephony.py` | Barge-in, silence, low-confidence speech, max call length, handover hook. |
| Demo booking with a calendar abstraction | `calendar.py` | MOCK (dev), NONE, GOOGLE and MICROSOFT (both report "not connected"). CONFIRMED only after a calendar event exists, and the DB enforces this. Per-rep advisory lock prevents double-booking. |
| Prepared confirmations, reminders and follow-ups | `sales_prepared_messages` | **No send path exists.** A DRAFT is created only if the channel has verified permission; otherwise the message is BLOCKED_NOT_AUTHORISED. |
| Cost recording per call | `costs.py`, `sales_calls.cost_*` | Micro-rand per component. `cost_basis = ESTIMATED` until provider invoices exist. |
| Human review of AI mistakes and disputed outcomes | `flag_call` / `review_call` | Uphold, or correct the outcome. A correction to opt-out suppresses the lead; a reviewer can never un-suppress. |
| Dashboard | `service.dashboard` | Totals, rates, costs per call / interested / confirmed demo, usage against caps, by product and industry, outcomes, follow-up queue. Filter by product and period. |
| Retention | `purge_expired` | Transcripts deleted after `transcript_retention_days` (default 90). Leads never given consent are erased after `unconsented_lead_retention_days` (default 365). |
| Audit | `audit_events` (`sales.*`) | IDs and codes only, never personal data. |
| Admin UI | admin suite, `/sales-assistant/*` | Built on branch `feat/sales-assistant-ui`. |

## 2. Hard safety properties (enforced in the schema or by construction)

1. `ck_sales_campaigns_simulation_only` and `ck_sales_calls_simulation_only`: the database refuses any mode except `SIMULATION`.
2. `uq_sales_calls_active_lead`: at most one DIALING or IN_PROGRESS call per lead, so two workers can never ring the same number.
3. `ck_sales_appointments_confirmed_has_event`: an appointment cannot be CONFIRMED without a calendar event id.
4. In simulation, only leads flagged `is_synthetic` can be "called". A simulated outcome can never land on a real prospect. Since 0088 the flag is set only by the server (`ck_sales_leads_synthetic_source`: `is_synthetic = (source = 'SYNTHETIC')`; only the simulation seeding route creates such leads), so an admin can no longer label a real lead synthetic.
5. There is no live telephony, calendar-OAuth or messaging-send code in the repository. `get_speech()` and `MockTelephony` are the only implementations.
6. The calling window and follow-up rules can only be **narrowed**. The service and the clamps reject anything wider than CPA Reg 4, more than 3 attempts, or a gap under 24 h.
7. Feature flag `SALES_ASSISTANT_ENABLED` defaults to false, and every route returns 404 while it is off. Outside development/test the routes return 503 unless `SALES_LOOKUP_HMAC_KEY` (at least 32 characters) is set.
8. Every route requires `require_super_admin`. The role is read from the database row, not the token (ONBOARDER gets 403).

## 3. Conversation design

Turn precedence, most protective first:
1. Unintelligible speech (ask again; end after 3).
2. **Opt-out** (end, suppress, withdraw consents, dequeue).
3. Wrong number (suppress).
4. A request for a person (handover if available, otherwise a consultant callback).
5. "Are you a robot?" (truthful answer).
6. Price question (deferred: never a figure).
7. Not interested (accepted at once; no repeat calls).
8. Busy (take a callback time).

After that, the phase logic runs: availability → role check (gatekeeper / transfer, with the AI disclosure repeated to each new person) → discovery (product detected from industry words) → current system → product pitch from the KB → problems (answered from the KB, or noted as "no verified answer") → demo ask (one objection reframe at most) → time (SA phrasing parser; calendar check, conflicts offer 2 alternatives) → contact method → booking → wrap.

The opening states that the caller is an AI assistant, that it calls for NextGen Intelligence, why it is calling (the consent basis), the recording notice when recording is on, and how to stop marketing (s69(4)).

The engine is pure, so a model-backed engine can replace it behind `handle()`. ReplyGuard would still check every reply.

## 4. API (`/v1/admin/sales-assistant`, SUPER_ADMIN)

| Area | Endpoints |
|---|---|
| Reference | `GET knowledge-base`, `personas`, `cost-profiles` |
| Settings | `GET/PATCH settings`, `POST emergency-stop {active, reason}` |
| Dashboard | `GET dashboard?product=&days=` |
| Leads | `GET/POST leads`; `POST leads/import` (multipart: `file`, `dry_run`, `synthetic`); `GET/PATCH/DELETE leads/{id}` (DELETE = erasure, `keep_suppression`); `GET leads/{id}/eligibility`; `POST leads/{id}/consents`, `consents/{id}/verify`, `consents/{id}/withdraw`; `POST leads/{id}/do-not-contact`; `POST leads/{id}/simulate-call` |
| Suppression | `GET/POST suppressions`; `POST suppressions/import` (multipart: `file`, `dry_run`; opt-out registry CSV, file only) |
| Qualification and hand-off (0088) | `GET qualification/criteria`; `GET/PUT leads/{id}/qualification`; `GET handoff?status=READY\|CLAIMED\|OPEN&assignee=&band=&product=`; `GET leads/{id}/handoff-packet`; `POST leads/{id}/handoff {action: ready\|claim\|release\|complete}` |
| CRM (0088) | `POST leads/{id}/notes`; `GET leads/{id}/timeline?kind=NOTE\|ACTIVITY`; `GET queue?assignee=me\|unassigned\|<id>`; `GET leads?assignee=&phone=&email=`; `GET leads/{id}/duplicates`; `POST leads/{id}/merge {duplicate_id}`; `GET leads/{id}/audit` |
| Simulation seeding (0088) | `POST simulation/leads {count, product, with_consent}`: the only way to create synthetic leads |
| Rep hours (0088) | `GET/PUT reps/{admin_id\|me}/working-hours` |
| Campaigns | `GET/POST campaigns`, `GET campaigns/{id}`, `POST campaigns/{id}/leads`, `POST campaigns/{id}/run`, `POST campaigns/{id}/{start, pause, resume, complete, cancel}` |
| Calls | `GET calls`, `GET calls/{id}` (decrypted transcript), `POST calls/{id}/flag`, `POST calls/{id}/review` |
| Appointments | `GET/POST appointments`, `POST appointments/{id}/{confirm, reschedule, cancel, complete, no_show}`, `GET availability?day=`, `GET/POST calendar/blocks` (mock) |
| Other | `GET messages`, `POST retention/purge`, `GET audit` |

`simulated_at` on simulate-call and campaign run sets the **simulation clock**. Eligibility, including calling hours, is still checked against it.

## 5. Configuration

- `SALES_ASSISTANT_ENABLED` (default false).
- `SALES_LOOKUP_HMAC_KEY`: required outside development/test. `SALES_LOOKUP_HMAC_KEY_ID` (default `v1`) is stored next to every hash. To rotate: set the new key and a new id, move the old pair to `SALES_LOOKUP_HMAC_KEY_PREVIOUS` / `SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID` (look-ups try both), then run `scripts/sales_rehash_lookup_hashes.py` (compliance doc section 7).
- `ENVIRONMENT`: the MOCK calendar and the `calendar_fails` test switch exist only when it is `development` or `test`. Anywhere else the default calendar is NONE (bookings stay PENDING_REQUEST) and asking for MOCK is a 422.
- Encryption uses the platform's `CREDENTIALS_ENCRYPTION_KEY` (existing rotation support).
- Runtime settings live in the `sales_settings` singleton: window, holidays, caps, retention, voicemail, follow-up rules and cost profile.

## 6. Tests (see the WORKLOG entry for exact counts)

| Suite | File | What |
|---|---|---|
| Unit | `tests/test_sales_assistant_unit.py` | All 28 personas (outcome, product, no price, AI disclosure, s69(4) notice); every precedence rule; reply guard; time parsing; KB honesty invariants; calling window and holidays; cost math recomputed by hand. |
| Real Postgres | `tests/integration/test_sales_assistant_realdb.py` | CRM, encryption at rest, dedup, CSV import; eligibility gates; every outcome → CRM; booking honesty (NONE / GOOGLE / MICROSOFT / failure → pending); DB constraints; conflicts and double-booking; opt-out, erasure and cross-tool suppression; retries, caps, emergency stop; concurrency (partial unique index, racing calls); campaigns; review; dashboard; retention; HTTP RBAC, flag, 503 and data-exposure checks. |
| Unit (0088) | `tests/test_sales_assistant_crm_unit.py`, `tests/test_sales_assistant_knowledge_unit.py` | Notes validation; calling window and call length; lookup keys; rep hours and how Mia says them; per-product price guard; claim allowlist (every KB answer passes its own check); KB version / evidence / freshness. |
| Real Postgres (0088) | `tests/integration/test_sales_assistant_{crm,qualification,timeline_merge,compliance,booking}_realdb.py` | Pre-staging fixes; qualification persistence, scoring and hand-off; notes, timeline, queue, search, merge, per-lead audit, import suppression; four-eyes, expiry, encryption, key rotation and the re-hash script, AI Email Outreach suppression, audited reads, synthetic leads, registry import; exclusion constraint, rep hours, timezone. |
| Migration round trip (opt-in) | `tests/integration/test_sales_migration_0088_realdb.py` | `MIA_MIGRATION_ROUNDTRIP=1`: downgrade to 0087, store plaintext, upgrade (encryption, four-eyes clean-up, expiry back-fill, synthetic alignment), re-run safety (stamp back and upgrade again), downgrade, upgrade. Rewrites the test schema, so it is skipped unless asked for. |
| Browser E2E | `e2e-tests/sales-assistant/` | Admin UI flow against the real admin API and a disposable DB. |

Run the real-DB tier against a disposable database only (see `tests/integration/_env.py`).

## 7. Known limitations (honest)

- The rule-based engine handles the scripted SA phrasings in the tests. Real speech will be messier. Accuracy on SA accents is **Unknown** until a pilot measures it.
- Simulated durations come from a synthetic speech model (2.5 words/s), not real calls.
- No consent-request call flow (the Regulator's Form 4 route) is built. The system only calls people who already gave verified consent.
- Reminder drafts are created on booking changes. There is no cron that drafts reminders 24 h before a demo (TODO).
- The national opt-out registry (NCC) has **no network integration**. A registry file can be imported (`POST suppressions/import`), but the file format is Likely, not confirmed (compliance doc section 8). Cleansing against it is a live-mode prerequisite.
- The fit-score weights (section 8) are a first calibration, not validated against won or lost deals.
- `EXISTING_CUSTOMER` consent is still not checked against real customer records.
- Review, withdrawal and status-reason free text (`call.review_reason`, `consent.withdrawn_reason`, `appointment.status_reason`) is still stored in plaintext: do not type personal data into them (deferred, BUG-0252).

## 8. Migration 0088 additions: qualification, CRM, compliance, booking, knowledge (2026-11-25)

Still SIMULATION only. Migration `0058c_sales_crm_qualification` (`down_revision = 0058b_sales_assistant`) was written in five steps (A to E) that match the commits; it is one file, every step is guarded so a re-run is safe, and constraints on existing tables go on `NOT VALID` then `VALIDATE` (`shared/migrations/lock_safety.py`). It does not touch `ck_sales_campaigns_simulation_only` or `ck_sales_calls_simulation_only` (a test asserts their exact definitions).

Errors use the platform shape `{"error": {"code", "message", "details"}}`. New codes are listed per area.

### A. Qualification and consultant hand-off

- **Where it is stored:** `sales_qualifications` (one row per call, or per manual entry; append-only; erased with the lead). Free text (`business_type`, `business_description`, `current_system`, `problems[]`, `open_questions[]`, `timeline_text`) is Fernet-encrypted. Plain columns: `product`, `decision_maker` (true / false / null = not established), `timeline_bucket` (`UNKNOWN | IMMEDIATE | SHORT | LONG`). The lead's current picture is the merge of its rows: the newest non-empty value wins; problems and questions accumulate.
- **What Mia captures on a call:** everything the conversation state holds (business description, current software, problems, questions Mia could not answer, whether the speaker decides) plus a timeline phrase if the prospect volunteered one (Mia does not ask). Nothing is written for a call with no discovery data.
- **Fit score `fit-v1`** (`qualification.py`; `GET qualification/criteria` returns the same table): product identified 10, product has at least 3 LIVE capabilities 5, decision-maker 20, interest (HIGH 20 / MEDIUM 10 / LOW 3) 20, problems (1 = 8, 2+ = 15) 15, current system (captured 5, replaceable +5) 10, timeline (IMMEDIATE 15 / SHORT 10 / LONG 3) 15, business type known 5 = 100. Bands: HOT >= 70, WARM 40 to 69, COLD 1 to 39, **DISQUALIFIED = 0** for an opted-out, refusing or customer lead. Deterministic: same facts, same score; `fit_reasons` lists points per criterion. The weights are an Assumption (first calibration).
- **Hand-off queue:** `handoff_status` `NONE | READY | CLAIMED | COMPLETED`. A finished call puts a lead in READY with `handoff_reason` `HUMAN_REQUESTED | DEMO_BOOKED | DEMO_REQUESTED | HOT_FIT | OPEN_QUESTIONS`; a person can add one (`MANUAL`). An opted-out lead is never queued, and opting out closes an open hand-off.

| Endpoint | Body / query | Result and errors |
|---|---|---|
| `GET /handoff` | `status=READY\|CLAIMED\|OPEN` (default READY), `assignee=me\|unassigned\|<admin id>`, `band`, `product`, `limit`, `offset` | `{data: [{lead, handoff, fit, qualification, latest_call}], total}`; 422 `INVALID_VALUE`. Best fit first. Audited read. |
| `GET /leads/{id}/handoff-packet` | | One packet for a consultant: business, decrypted contact, status, fit with reasons, qualification, last 5 calls (summary, review state, guard violations, KB version), pending / confirmed appointments (`confirmed` is real), `contact_permission` (valid consent, expiry, eligible now, blocking codes), `kb_version`, `kb_stale`. Audited read. |
| `POST /leads/{id}/handoff` | `{action: ready\|claim\|release\|complete}` | `{handoff, assigned_admin_user_id}`. `claim` assigns the lead to the claimant if unassigned. 409 `INVALID_HANDOFF_TRANSITION`, 409 `DO_NOT_CONTACT`; 422 `INVALID_ACTION`. |
| `GET /leads/{id}/qualification` | | `{qualification, fit, entries[]}` (decrypted; audited read). |
| `PUT /leads/{id}/qualification` | any of `product, business_type, business_description, current_system, problems[], open_questions[], decision_maker, timeline_bucket, timeline_text` | Records a MANUAL entry and re-scores. 422 `NOTHING_TO_RECORD`, `INVALID_VALUE`. |

`GET leads` and the lead object now include `fit_score`, `fit_band`, `handoff_status`, `handoff_reason`.

### B. CRM

- **Notes and timeline** (`sales_lead_notes`): append-only, enforced by a database trigger (no UPDATE of content, no stand-alone DELETE; deleting a lead still removes its rows, and a duplicate merge may re-parent them). Author and time are recorded; a note's text is encrypted. ACTIVITY rows are written automatically (lead created / updated, status changed, assigned, consent recorded / verified / withdrawn, call completed, appointment events, hand-off, qualification, do-not-contact, merge) and carry ids and codes only.
  - `POST /leads/{id}/notes {body}` (1 to 5000 chars; 422 `NOTE_EMPTY`, `NOTE_TOO_LONG`) returns the entry, 201.
  - `GET /leads/{id}/timeline?kind=&limit=&offset=` returns newest first (audited read).
- **Assignee and queue:** `GET /leads?assignee=me|unassigned|<id>`; `GET /queue?assignee=` (default me) lists a rep's leads that have a next action or an open hand-off, soonest first, with `overdue`; opted-out, refused and customer leads never appear. An assignee must be an active admin: 422 `ADMIN_NOT_FOUND`.
- **Exact search** by the lookup hash, any number format: `GET /leads?phone=` (422 `INVALID_PHONE`) and `?email=` (422 `INVALID_EMAIL`). Nothing is searched in plaintext.
- **E-mail de-dupe:** a second lead with the same e-mail address is 409 `DUPLICATE_LEAD` (`details.match = "e-mail address"`); `uq_sales_leads_email_hash` is the backstop. If duplicates already exist when the migration runs, a plain index is built instead and a NOTICE says to merge them.
- **Merge:** `GET /leads/{id}/duplicates` lists leads sharing a number, e-mail or business name. `POST /leads/{id}/merge {duplicate_id}` merges the duplicate **into** the lead in the path and returns `{lead, moved, dnc_applied}`. It moves calls, consents, appointments, prepared messages, qualification rows, timeline and campaign membership; fills contact details the survivor lacks; sums attempts; **keeps any opt-out** (and withdraws moved-in consents). Refused: 422 `MERGE_SELF`, 409 `MERGE_SYNTHETIC_MISMATCH`, 409 `MERGE_ACTIVE_CALL`. Audited (`sales.lead.merged`, ids and counts) and a MERGED timeline entry.
- **Per-lead audit:** `GET /leads/{id}/audit?limit=` returns the `sales.*` events that target the lead or name it in their detail (ids and codes only).
- **CSV import** checks every row against the suppression list (hash look-up, plus AI Email Outreach opt-outs by number and by e-mail) before duplicates: such rows are `SUPPRESSED` in the dry run and are never created. The summary has `suppressed`.

### C. Compliance

- **Four-eyes:** `POST consents/{id}/verify` by the recorder is 409 `SELF_VERIFICATION_NOT_ALLOWED`; 422 `VERIFIER_REQUIRED` without a signed-in admin. Also a CHECK (`ck_sales_consent_records_four_eyes`).
- **Consent expiry is required** and at most **365 days from `obtained_at`** (Assumption: POPIA sets no period; a year is a conservative refresh interval; counsel to confirm). 422 `CONSENT_EXPIRY_REQUIRED`, `CONSENT_EXPIRY_INVALID` (not after `obtained_at`), `CONSENT_ALREADY_EXPIRED`, `CONSENT_EXPIRY_TOO_LONG` (`details.max_expires_at`). DB: `ck_sales_consent_records_expiry_window`. `GET settings` returns `consent_max_days`.
- **Encrypted free text:** consent `evidence_reference` / `evidence_note`, call `review_note`, appointment `notes`, lead `contact_provenance` / `source_detail` are stored encrypted (`*_enc`). The migration encrypted existing rows and dropped the plaintext columns. Lists omit decrypted text (`has_review_note`, `has_notes`); detail responses carry it and are audited.
- **Audited decrypted reads:** `sales.read.<what>` events (actor, target, counts; never the data) for lead details, call transcripts and review notes, consent evidence, appointment notes, qualification, timeline, hand-off queue and packet.
- **`is_synthetic` is server-side:** `LeadCreate` has no such field (422), `source: SYNTHETIC` is 422 `SOURCE_NOT_SETTABLE`, a CSV import with `synthetic=true` is 422 `SYNTHETIC_NOT_SETTABLE`, and the DB requires `is_synthetic = (source = 'SYNTHETIC')`. The only creator is `POST /simulation/leads {count 1..25, product, with_consent}`, which also records a system-verified synthetic consent so simulated campaigns can run.
- **Callbacks:** a requested callback counts toward the global attempt cap and the minimum gap (it used to bypass both). Consequence: a callback requested for sooner than `min_hours_between_attempts` (default 72 h) is held until the gap has passed (`TOO_SOON_SINCE_LAST_ATTEMPT`). This is a policy choice the owner can revisit.
- **Calling window covers the whole call:** the call's expected end (start + `max_call_seconds`) must be inside the window and on the same day. New code `CALL_WOULD_END_AFTER_WINDOW` (temporary, like `OUTSIDE_CALLING_HOURS`).
- **Key id and rotation, registry import:** compliance doc sections 7 and 8.
- **AI Email Outreach honours `sales_suppressions`:** `has_email=true` (the send list) excludes suppressed leads; `GET /admin/ai-emails/leads/{id}/send-eligibility` returns `{eligible, codes}`; the import confirm flags suppressed contacts `do_not_contact` (`suppressed_count` in the response); `ai_email_suppression.assert_sendable` is the check the future sender must call. If the lookup key is missing while suppressions exist it fails closed (503 `SUPPRESSION_CHECK_UNAVAILABLE`).

### D. Demo booking

- **Exclusion constraint** `ex_sales_appointments_rep_no_overlap` (GiST on rep and time range, live bookings only; unassigned bookings share one pseudo-rep) is the backstop to the per-rep advisory lock. It needs `btree_gist`: the migration tries `CREATE EXTENSION` and, if the role may not, **continues without the constraint** and the advisory lock is then the only guard (a NOTICE says so; the migration also refuses to add the constraint over existing overlapping bookings rather than editing them). Verified on the local PostgreSQL where the extension was installable; **whether the production host permits it is Unknown** until the migration runs there. A booking that slips past the lock becomes 409 `SLOT_UNAVAILABLE` (`details.reason = CONFLICT`).
- **Rep working hours:** `GET/PUT /reps/{admin_id|me}/working-hours`, body `{hours: [{weekday 0..5, start "HH:MM", end "HH:MM"}]}` (0 = Monday ... 5 = Saturday, SAST). Times are on the 30-minute grid, within 06:00 to 20:00. A rep with no rows works Monday to Friday 09:00 to 17:00; `[]` resets. Public holidays and `settings.public_holidays` still block. 422 `INVALID_HOURS`, `ADMIN_NOT_FOUND`. `GET availability` follows the rep's hours (`closed`, `hours.spoken`), and Mia says the rep's real hours when a slot is outside them.
- **Appointment timezone:** kept, pinned to `Africa/Johannesburg` by `ck_sales_appointments_timezone_sast` and always written explicitly. All slot arithmetic is SAST; supporting another zone means reviewing `calendar.slot_reason` first.
- **Pre-staging fixes (same migration window):** MOCK calendar and `calendar_fails` only in development/test (422 `MOCK_CALENDAR_NOT_ALLOWED`, `TEST_FLAG_NOT_ALLOWED`); request bodies default `calendar` to the environment default; appointment responses carry `confirmed`, `calendar_connected`, `confirmation_note`; a slot taken between Mia's check and her booking offers alternatives for that lead instead of aborting the batch; ad hoc holidays block demo slots; `GET settings` never writes.

### E. Product knowledge

- **Per-product price guard:** `ReplyGuard.check(..., product=)`. A figure is allowed only if it equals the price approved **for that call's product**, and only if no other product is named in the same reply. No price is approved (owner decision); the tests approve one in a monkeypatched copy of the KB.
- **Claim allowlist:** a sentence that asserts what the software does must be backed by the KB: `KB_CLAIM_NOT_PERMITTED` (asserts a capability whose status is not LIVE without the honest "not yet / in development / not something it does" wording) and `KB_CLAIM_UNKNOWN` (asserts something that matches no KB capability). Questions, statements about Mia, and honest wording are not flagged. A violating reply is replaced and the call is flagged, like the other guard codes. The check is keyword-based: it catches the wording the KB knows, not a paraphrase of an invented feature.
- **Version, evidence, freshness:** `GET knowledge-base` returns `version`, `freshness {verified_on, age_days, review_every_days = 30, next_review_due, stale}` and per-product `evidence {repos, evidence, verified_on}`. Refresh procedure: `SALES_ASSISTANT_KNOWLEDGE_BASE.md`.

### F. Independent-review fixes (2026-11-25, same migration 0088)

API and behaviour changes the admin UI must know about:

| Change | Detail |
|---|---|
| **New error 409 `CONTACT_SUPPRESSED`** | `POST /leads` (and `PATCH /leads/{id}` when `phone` or `email` is changed) refuses a number or e-mail address that is on the do-not-contact list, under any key in rotation, or opted out in AI Email Outreach. `details.codes` is `["SUPPRESSED"]` and/or `["SUPPRESSED_OTHER_CHANNEL"]`. Nothing is created or changed (chosen over creating a DNC lead). CSV import reports the same rows as `SUPPRESSED`. Synthetic seeding is exempt. |
| Eligibility suppression check | `SUPPRESSED` / `SUPPRESSED_OTHER_CHANNEL` are now computed from the decrypted number and address under every configured key (current and previous), not only the lead's stored hash. |
| Opt-out, cancel, reschedule never blocked by a legacy MOCK appointment | Outside development/test a stored `MOCK` calendar means "not connected": the event cancel is a no-op. `POST appointments/{id}/cancel`, `.../reschedule` and `POST leads/{id}/do-not-contact` no longer fail with `MOCK_CALENDAR_NOT_ALLOWED`. (That code is still returned when a request itself asks for MOCK.) |
| Retention | `POST retention/purge` now returns `{transcripts_purged, qualifications_redacted, leads_erased}`. Call-derived qualification free text (`business_type`, `business_description`, `current_system`, `problems`, `open_questions`, `timeline_text`) is purged on the same schedule as the transcript (`transcript_retention_days`). Kept: `product`, `decision_maker`, `timeline_bucket`, the lead's `fit_*` and the counts the score needs. A consultant's own MANUAL entries are not call-derived and are not purged. A qualification entry (`GET leads/{id}/qualification` `entries[]`) now has `redacted_at` (null until purged) and `cleared`. After a purge those text fields are `null` / `[]`. |
| Merge and consent | When the survivor already has a different number, the duplicate's phone-bound consents (VOICE_CALL, WHATSAPP, SMS) are withdrawn (and EMAIL consents when the addresses differ): `POST leads/{id}/merge` returns `moved.consents_withdrawn` (0 when none), writes the audit event `sales.lead.merge_consents_withdrawn` and a CONSENT_WITHDRAWN timeline entry, and the lead stays not callable until fresh consent is recorded. If the survivor had no number and takes the duplicate's, the consents carry over. |
| **`PUT /leads/{id}/qualification`: explicit clear** | A field **sent as `null`** clears it back to "not established"; fields **not sent** are untouched ("send only what changed" still works). Clearable: `decision_maker` (`null` = not established; `false` is a value, not a clear), `product`, `timeline_bucket` (`null` or `"UNKNOWN"`), `business_type`, `business_description`, `current_system`, `timeline_text` (`null` or `""`), and `problems` / `open_questions` (`null` or `[]` clears everything accumulated so far). The cleared field names are recorded on the entry (`cleared: [...]`) and in the audit event (`cleared`). `{}` is still 422 `NOTHING_TO_RECORD`. A value sent after a clear applies again. The response is a decrypted read and is now audited (`sales.read.qualification`). |
| Seeding | `POST simulation/leads` returns 409 `SYNTHETIC_NUMBERS_EXHAUSTED` when the 10,000-number synthetic space is used up (it used to loop). |
| Price detector | Also catches `ZAR 799`, `799 monthly` / `annually`, `799/month`, `1 200 a year` and spelled-out amounts (`five hundred rand`); times such as `10 pm` are not prices. Guard code unchanged: `UNAPPROVED_PRICE`. |
| Consent re-check | `valid_voice_consent` also requires that a verification was made by a named admin who is not the recorder. Only a system-recorded consent on a SYNTHETIC lead (the seeding path) may have no verifier. A real lead whose verifier was deleted shows `CONSENT_UNVERIFIED`. |
| Timeline trigger | `sales_lead_notes.lead_id` can change only inside a merge (the merge sets `app.sales_merge` for its transaction); `TRUNCATE` is refused. |
| admin_api boot | With `SALES_ASSISTANT_ENABLED=true` in staging/production the process refuses to start unless `CREDENTIALS_ENCRYPTION_KEY` is set and `SALES_LOOKUP_HMAC_KEY` is at least 32 characters. Deployments with Mia off are unaffected. |
| Migration downgrade | `alembic downgrade` below 0088 **refuses outside `ENVIRONMENT` development/test** unless `SALES_0088_ALLOW_DESTRUCTIVE_DOWNGRADE=1`. It deletes `sales_lead_notes`, `sales_qualifications` and `sales_rep_working_hours` (the data is lost) and writes personal data back as plaintext. New columns on `sales_qualifications`: `problems_count`, `current_system_flag`, `business_type_known`, `cleared`, `redacted_at`. |

Not done: marking legacy MOCK-confirmed appointments unconfirmed with a data step (optional in the review); a legacy MOCK row simply stays as it is and can be cancelled or opted out normally.

### G. Second review round (2026-11-25)

| Change | Detail |
|---|---|
| **A contact-detail change withdraws consent (N1)** | `PATCH /leads/{id}` that actually changes `phone` withdraws the lead's GRANTED VOICE_CALL / WHATSAPP / SMS consents; one that changes `email` withdraws its EMAIL consents (same rule as a merge). Clearing a number or address counts as a change; writing the same number in another format does not (it is compared after normalisation). The lead drops to `CONTACT_NOT_PERMITTED` (eligibility `NO_LAWFUL_BASIS`) until fresh consent is recorded and verified for the new contact point. **Response:** the lead object plus a top-level `consents_withdrawn` (integer, 0 when nothing was withdrawn). Audit event `sales.lead.contact_change_consents_withdrawn` (`fields`, `count`; never the numbers) and a `CONSENT_WITHDRAWN` timeline entry with `meta.reason = "CONTACT_DETAIL_CHANGED"`. The UI should warn before saving a phone or e-mail edit on a lead that has consent. |
| **The fit score no longer drifts when text is redacted** | The score is computed only from structured facts that survive redaction, so it is identical before and after a retention purge: problems = the most any single entry stated (the same problem raised on two calls counts once); current system = the newest answer's flag (replaceable or not), the same rule as the text. A re-score after a purge can therefore not create a HOT_FIT hand-off. Scores of existing leads can differ slightly from the previous build for multi-call leads (the old rule double-counted). No field or endpoint changed. |
| **A clear is not an erasure (documented, by design)** | A field sent as `null` on `PUT /leads/{id}/qualification` resets the **current merged view** (`qualification`) and the fit score. It does **not** delete earlier entries: `GET .../qualification` `entries[]` still lists them with their text, and the entry that did the clearing shows `cleared`. Chosen over adding a redact option because the qualification log is append-only (like the timeline), a correction should be traceable, and real erasure already exists: call-derived text is purged on the transcript schedule (`POST retention/purge`), and `DELETE /leads/{id}` erases everything about a lead. The UI should say "cleared (history kept)" and must not offer it as a way to remove personal data. |
| **Empty strings mean clear** | On that PUT, `""` for a text field, `[]` for `problems` / `open_questions`, and `"UNKNOWN"` for `timeline_bucket` are clears, exactly like `null`. A form must therefore **omit** untouched fields and never send empty strings or empty lists for them. |
