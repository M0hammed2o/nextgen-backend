# Mia: configuration and the internal email pilot (prepared 2026-12-16)

Secrets go **only** into Render → service → Environment. Never put them in chat, email, GitHub or a committed `.env` file.
"Web" means the API service that runs `admin_api` and `backend`. "Worker" means the existing worker service. No new Render service is needed.

## 1. Mailbox (Migadu): owner

1. In Migadu, create the mailbox `mia@nextgenintelligence.co.za`, or confirm that it exists. **Unknown:** whether the current Migadu plan includes another mailbox at no extra cost; check the Migadu plan page before creating it.
2. Generate a unique password in Migadu, then paste it straight into Render (section 2).
3. Do not change any DNS records. The Migadu MX, SPF and DKIM records already exist for the domain. Leave them, and the `app.` and `api.` records, untouched.

## 2. Environment variables

| Variable | Value | Secret | Web | Worker |
|---|---|---|---|---|
| `MIA_SMTP_HOST` / `MIA_SMTP_PORT` | `smtp.migadu.com` / `465` (these are the code defaults) | no | ✔ | ✔ |
| `MIA_IMAP_HOST` / `MIA_IMAP_PORT` | `imap.migadu.com` / `993` (these are the code defaults) | no | ✔ | ✔ |
| `MIA_SMTP_USERNAME`, `MIA_IMAP_USERNAME` | `mia@nextgenintelligence.co.za` | no | ✔ | ✔ |
| `MIA_SMTP_PASSWORD`, `MIA_IMAP_PASSWORD` | the mailbox password | **yes** | ✔ | ✔ |
| `MIA_FROM_ADDRESS` / `MIA_FROM_NAME` | defaults: `mia@…` / `Mia, NextGen Intelligence AI assistant` | no | | |
| `MARKETING_CONTACT_NOTIFY_TO` | where founder notifications go (default `info@`). Set the founder's own address here if preferred | no | ✔ | ✔ |
| `SALES_ASSISTANT_ENABLED` | `true` (Mia admin pages and API) | no | ✔ | ✔ |
| `MIA_EMAIL_ENABLED` | `true` (the worker reads the inbox and drafts replies) | no | ✔ | ✔ |
| `MIA_EMAIL_LIVE` | `false` for step 1 of the pilot, then `true` | no | ✔ | ✔ |
| `MIA_PILOT_RECIPIENTS` | e.g. `@nextgenintelligence.co.za` or a list of named test addresses | no | ✔ | ✔ |
| `MIA_AUTO_SEND_CATEGORIES` | **empty**: every reply needs a person's approval | no | ✔ | ✔ |
| `MIA_CONSULTATION_REP_ID` | the admin user id of the person who takes consultations (from the admin suite's Users page) | no | ✔ | ✔ |
| `MIA_LLM_PROVIDER` | `none` at first; `openai` once AI drafting is approved | no | ✔ | ✔ |
| `MIA_LLM_DRAFTING` | `false` at first, then `true` | no | ✔ | ✔ |
| `OPENAI_API_KEY` | already set for the WhatsApp bot; Mia reuses it, so no new key is needed | **yes** (already present) | | |

Live mail needs **all** of these: `MIA_EMAIL_LIVE=true` plus all four IMAP and SMTP credentials. If any is missing, Mia silently stays on the simulated mailbox (`providers.live_configured`).

**AI budget:** set this in the admin suite under Mia → Controls, as `ai_monthly_budget_cents` (ZAR cents per SAST month). The default is 0, which means "never call". Suggested for the pilot: **R50**, that is `5000`. The calls-per-minute limit defaults to 20.

**Mac Mini (optional):** `MIA_LLM_PROVIDER=local`, `MIA_LLM_LOCAL_URL=<an OpenAI-compatible endpoint, e.g. Ollama>`, `MIA_LLM_LOCAL_MODEL`. Do **not** use this in production. If the Mac Mini times out or is off, Mia falls back to rule-based drafts, but production must use `openai` or `none`. Exposing a home machine to Render would also need a tunnel, which is out of scope.

**Consultation calendar:**
- Working hours default to Monday to Friday, 09:00–17:00 SAST. To change them, call `PUT /admin/sales-assistant/reps/{rep}/working-hours` on the admin API. There is no admin page for this yet. Meetings are 30 minutes (`MIA_CONSULTATION_MINUTES`) with a 15-minute buffer (`MIA_CONSULTATION_BUFFER_MINUTES`).
- No external calendar is connected; the Google and Microsoft adapters are placeholders. Every confirmation therefore needs the "I checked my own calendar" tick.

## 3. Internal pilot (only authorised NextGen test recipients)

Before you start, make sure contact form step 3 in `MIA_RELEASE_PLAN.md` §4 has been deployed, together with PRs #14 and #15. Then:

1. **Simulated run in production:** `SALES_ASSISTANT_ENABLED=true`, `MIA_EMAIL_ENABLED=true`, `MIA_EMAIL_LIVE=false`. In the admin suite, use "Simulate inbound" to see classification, drafts and approvals. Nothing leaves the system.
2. **Live, pilot-limited:** set the mailbox credentials, `MIA_PILOT_RECIPIENTS=<test addresses>` and `MIA_EMAIL_LIVE=true`. From a test address, email `mia@`. The worker's email cycle runs every 3 minutes, so it is read within about 3 minutes. Then:
   - a draft appears in Mia → Drafts, and a person approves it;
   - it is sent to the test address only;
   - reply from the test address and check that the conversation threads.

   A reply to anyone not on the pilot list is **cancelled at send time** (`pilot: recipient is not on MIA_PILOT_RECIPIENTS`). Founder notifications still go to `MARKETING_CONTACT_NOTIFY_TO`.
3. **Check:**
   - the founder notice arrives;
   - SPF and DKIM pass on the received message (view its headers);
   - an "unsubscribe" email from a test address is either suppressed automatically, or escalated for one-click confirmation (when it is not tied to the conversation and not DMARC-authenticated);
   - the daily summary arrives;
   - Mia → Failures is empty.
4. **AI drafting (optional):** set `MIA_LLM_PROVIDER=openai`, `MIA_LLM_DRAFTING=true` and the budget above. AI drafts are always reviewed by a person and never sent automatically.
5. **End of the pilot:** to open Mia to real customers, a person still approves every reply. Remove `MIA_PILOT_RECIPIENTS` only after you approve that step explicitly. Autonomy (`MIA_AUTO_SEND_CATEGORIES`) is a later, separate decision.

**Rollback at any point:** `MIA_EMAIL_LIVE=false`, or pause Mia from Controls (the emergency stop). Queued mail is held, not lost.

## 4. What Claude can test once credentials exist

Once the owner has entered the secrets in Render and authorises a test window, run the full live loop between two NextGen addresses: inbound, draft, approve, send, reply, threading. This has **not** been run yet. Every live test so far used simulated mailbox and sender providers.
