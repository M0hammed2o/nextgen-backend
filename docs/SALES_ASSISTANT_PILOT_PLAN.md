# Mia: limited live pilot plan and readiness assessment

**Status: NOT live-ready. Not authorised.** This plan describes what has to be true before the owner can authorise a small, supervised pilot. Nothing in it has been started.

## 1. Readiness today (2026-11-24)

| Area | State | Ready for |
|---|---|---|
| CRM, consent, suppression, eligibility, campaigns, caps, emergency stop, review, retention, dashboard | Built; unit, real-Postgres and browser tested (see WORKLOG) | Internal use with synthetic data |
| Conversation engine | Rule-based; passes 28 scripted personas | Simulation only. Real-speech robustness is **Unknown**. |
| Telephony, speech, calendar, messaging | Mocks only, by design | Nothing live |
| Legal review | Not done | Nothing live |
| **Staging** | Can be deployed with `SALES_ASSISTANT_ENABLED=true`, `SALES_LOOKUP_HMAC_KEY` and `CREDENTIALS_ENCRYPTION_KEY` set, `ENVIRONMENT=staging` (no MOCK calendar: bookings stay PENDING_REQUEST), and synthetic leads only (`POST simulation/leads`), after migrations 0058b_sales_assistant and 0058c_sales_crm_qualification (both local until the chain is renumbered at the final merge). The four pre-staging defects are fixed (MOCK calendar gated, slot race, ad hoc holidays, GET /settings). | **Staging-ready for simulation**, once the branches are merged and reviewed. Check that the staging database lets the migration install `btree_gist`; if not, the double-booking constraint is skipped (NOTICE) and the advisory lock is the only guard. |
| **Live pilot** | Blocked by gates G1 to G8 below. **Live calling remains disabled**: the schema still refuses any mode but SIMULATION and no provider client exists. | **Not ready** |

What 0088 changed for the gates (nothing here lifts a gate): four-eyes consent verification and a required consent expiry (supports G1(b)); encrypted free text, audited reads, key rotation and the re-hash script (supports G1(d)); AI Email Outreach honours the suppression list; a **file-only** opt-out registry import exists for G2, but its CSV format is Likely, not confirmed, and registration and cleansing are still owner actions; the calling window now holds the whole call (supports G1(c)); qualification, scoring and a consultant hand-off queue exist for the G7 supervisor workflow. Still open from the review: `EXISTING_CUSTOMER` consent is not checked against customer records; three free-text reason fields are still plaintext (compliance doc risk 4); the call loop is still inline (G5g).

## 2. Gates (all required, in order)

| Gate | Requirement | Owner action? |
|---|---|---|
| G1 | A POPIA/CPA attorney approves: (a) which lawful basis the pilot uses: inbound/web demo requests (preferred) or existing customers under s69(3); (b) the consent wording and evidence standard; (c) the opening script, including the AI disclosure, the s69(4) stop notice and recording; (d) retention periods; (e) whether business numbers fall under the CPA opt-out registry | Yes |
| G2 | NCC direct-marketer registration done, and pilot leads cleansed against the opt-out registry (once cleansing is available) | Yes |
| G3 | Brand presentation decided for GenBridge-marketed products (KB `brand_note`); pricing either approved for quoting or left as "consultant confirms" | Yes |
| G4 | Provider accounts approved and opened: Twilio ZA number with regulatory bundle (or an SA SIP contract) and a speech vendor with a DPA (no training, minimal retention, s72 transfer terms). Spending caps set **at the provider** as well as in Mia | Yes (purchase) |
| G5 | Engineering: (a) real `OutboundTelephony` adapter plus media bridge; (b) STT/TTS adapters; (c) a reviewed migration that widens the `mode` CHECK to allow `PILOT` for an allow-listed lead set only; (d) caller ID shows a real NextGen number; (e) recording code, if counsel requires recorded consent; (g) **asynchronous call architecture**: today a campaign batch runs every call inline in one HTTP request and one DB transaction, with a pull-style telephony interface. Real providers push call events by webhook and calls last minutes, so before any adapter: enqueue → worker (one short transaction per dial) → webhook-driven `SalesCall` state machine keyed on `provider_call_id` (architecture review H1); also remove the `simulated_at` simulation clock from any live path; (f) scheduled daily retention purge and 24-hour reminder drafting (today both exist only as functions and the admin "Run retention purge" action, not as a cron, because the worker does not import admin-plane code and that coupling needs its own decision) | No (dev work after G1/G4) |
| G6 | Call-quality validation: 30+ recorded test calls by NextGen staff and volunteers with SA accents (English, plus Afrikaans speakers speaking English). Measure word error rate, opt-out detection (**target 100% on the test set**), time to first response (target < 1.2 s), and wrong-claim rate (target 0) | Volunteers |
| G7 | Human oversight in place: a named supervisor; every pilot call reviewed within 24 h; emergency stop tested on live infrastructure; a complaint route (info@ mailbox monitored) | Yes |
| G8 | Owner gives written go-ahead for a specific lead list, dates and budget | Yes |

## 3. Pilot shape (once the gates pass)

- **Leads:** at most 20 businesses that *asked* for a demo (web form or inbound enquiry) or are existing NextGen customers, each with verified VOICE_CALL consent evidence.
- **Volume:** at most 10 calls a day, weekdays 09:00 to 16:00, one campaign, at most 2 attempts per lead, at least 72 h apart.
- **Budget:** campaign cap R200, monthly cap R500 in Mia, plus a matching cap at the provider.
- **Calendar:** MOCK stays off. Either connect one rep's Google or Microsoft calendar, or leave bookings as PENDING_REQUEST for a person to confirm by phone.
- **Messages:** confirmations stay drafts. A person sends them manually from their own mailbox, or they stay unsent until a mail/WhatsApp integration is approved.
- **Supervision:** a person listens in live to the first 5 calls, with a one-click handover or hang-up.
- **Duration:** 2 weeks, then a review.

## 4. Success and stop criteria

- **Stop immediately (emergency stop)** on:
  - any complaint;
  - any missed opt-out;
  - any claim not in the KB;
  - any booking claimed but not real;
  - provider cost more than 20% over estimate.
- **Success:**
  - zero compliance incidents;
  - at least 30% of answered calls end in a demo requested or confirmed;
  - measured cost per confirmed demo under R50.
- **Record:** real `cost_basis = MEASURED` from provider usage exports; actual funnel; transcript review findings.

## 5. Rollback

- The emergency stop halts all calls instantly.
- `SALES_ASSISTANT_ENABLED=false` hides the module.
- Revoking the provider API key stops dialling at the source.
- Data: erase pilot leads through the erasure endpoint (suppression hashes are kept).
