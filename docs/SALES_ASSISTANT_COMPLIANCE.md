# Mia: security and compliance review

**This is not legal advice.** It is an engineering summary of web research done on 2026-11-24, with sources. Before any live call, a POPIA/CPA attorney must review it (pilot plan, gate G1).

Confidence labels:
- **Verified**: the primary text was read.
- **Likely**: from secondary sources.
- **Unknown**: not confirmed; what would settle it is stated.

## 1. The rules that shape the design

| Rule | Source | Confidence | What the code does |
|---|---|---|---|
| Direct marketing by "any form of electronic communication, including automatic calling machines" needs consent, or the existing-customer exception | POPIA s69(1) | Verified | Eligibility requires a GRANTED, admin-verified, unexpired **VOICE_CALL** consent record (`NO_LAWFUL_BASIS` / `CONSENT_UNVERIFIED` otherwise). |
| The Regulator's view: "telephone calling is electronic communication". The first contact with a non-customer may only *request* consent; opt-out is not consent | Information Regulator, *Guidance Note on Direct Marketing*, paras 7.1.1, 7.2.1, 8.3 to 8.4 (Dec 2024); FT Rams enforcement notice (27 Feb 2024) | Verified (advisory note; industry disputes it; no court ruling found) | **Cold pitching is impossible in the system**: no consent record means no call. The consent-request call (read Form 4, record the call, approach each person only once) is **not built**. The recommended routes are inbound/web demo requests and existing customers. |
| Juristic persons are data subjects ("his, her **or its** consent"), so a business's listed number is protected | POPIA s1 definitions, s69(1) | Verified (definitions); its B2B application is Likely | `is_synthetic` and the consent gate apply to every lead, business or not. A public listing is recorded as `source`, never as consent. |
| Existing-customer exception: details obtained in a sale, marketing of own similar products, a chance to object at collection **and on every communication** | POPIA s69(3); Guidance Note 7.3 | Verified | Basis `EXISTING_CUSTOMER` is supported but still needs evidence and verification. The opening says why Mia is calling and how to stop. **Similarity of products is a human judgement recorded in the evidence note.** |
| Every marketing communication must identify the sender and give contact details for stopping it | POPIA s69(4) | Verified | The opening, the re-introduction after a transfer, and the voicemail all identify NextGen and give "just say so, or email info@nextgenintelligence.co.za". Unit tests assert this on every answered call. |
| Keep a database of people who refused or objected | Guidance Note 7.3.5 | Verified | `sales_suppressions` (keyed hash), kept after erasure. Opt-out on a call → suppress, set DNC, withdraw consents, remove from queues, all in the same transaction. Refusing a demo ("not interested") blocks all future calls (`LEAD_NOT_INTERESTED`). |
| Right to refuse, stop or pre-emptively block direct marketing; new national opt-out registry (NCC launched it 7 Oct 2026; marketer registration due about mid-Dec 2026; consumer registration from May 2027; enforcement after 15 Apr 2027) | CPA s11; CPA Amendment Regulations 2026 (GN R.7380, Gazette 54521) | Launch Verified; deadlines Likely; whether it applies to juristic persons Unknown | **No network registry integration.** A registry file can be imported (section 8; format Likely). Registering with the NCC and monthly cleansing are **live prerequisites** (pilot gate G2). |
| Direct-marketing calls only Mon to Fri 08:00 to 20:00 and Sat 09:00 to 13:00; never on Sundays or public holidays | CPA Regulations (GN R.293 of 2011), "prohibited times" | Text Verified; whether it covers calls to business premises is Unknown, so it is applied anyway | `LEGAL_WINDOW` is hard-coded, and the configurable window can only narrow it. The default is weekdays 09:00 to 17:00, no weekends. SA public holidays are computed, including the Sunday → Monday rule, plus ad hoc dates. |
| Recording one's own calls is lawful for a party to the call; disclose it in advance | RICA s4 and s6; POPIA s18 | Likely | Recording is **off** (`recording_enabled = false`, no recording code). When it's on, the opening adds "This call is recorded..." and `recording_disclosed` is stored per call. |
| No SA rule found that requires disclosing AI, but CPA s41 forbids misleading representations | Search; CPA s41 | Likely | Mia always says "an AI assistant" in the first sentence and again to every new person after a transfer, and answers "are you a robot?" truthfully. The guard blocks any "I'm a person" reply. (For comparison: the US FCC ruled in 2024 (FCC 24-17) that AI voices are "artificial" under the TCPA, and EU AI Act Art. 50 requires disclosure.) |
| ECTA s45 is repealed (by the POPIA Schedule, in force 30 Jun 2021) | POPIA s110 Schedule | Verified | Not relied on. |
| Penalties: failing an enforcement notice is an offence, with fines up to R10m or 10 years; civil damages. CPA: up to R1m or 10% of turnover | POPIA ss 95, 99, 103, 107, 109; CPA | Verified (POPIA); Likely (CPA) | The reason for fail-closed defaults. |

Sources (URLs) are in the research appendix, `docs/SALES_ASSISTANT_RESEARCH_2026-11-24.md`.

## 2. Security controls (implemented and tested)

| Control | Implementation | Test evidence |
|---|---|---|
| Role-based access | Every route `require_super_admin`, with the DB role over the token role | `test_http_requires_super_admin` (401, ONBOARDER 403, forged-role 403) |
| Feature flag and safe configuration | 404 while off; 503 in staging/production without `SALES_LOOKUP_HMAC_KEY` | `test_http_flag_off_is_404_and_missing_key_in_production_is_503` |
| Encryption at rest | Fernet (`enc1:`) on phone, e-mail, contact name, notes and transcripts | `test_create_lead_encrypts_contact_data_and_dedupes`, `test_interested_owner_...` (raw columns checked) |
| Look-ups without plaintext | HMAC-SHA256 keyed hashes for dedup and suppression | same, and the suppression list API never shows hashes |
| Minimal exposure | Lists show `*** *** 1234`; only the lead detail decrypts; the calls list excludes transcripts | `test_http_full_flow_and_no_personal_data_leaks` |
| Audit without personal data | `audit_events` `sales.*` rows hold IDs and codes | same (no number or business name in audit output) |
| Strict input | Pydantic `extra="forbid"`; vocabulary checks; CHECK constraints | 422 on `mode: LIVE` and unknown fields |
| Emergency stop | One switch blocks every call and pauses every active campaign; campaigns can't start while it's on; a reason is required | `test_emergency_stop_halts_everything` |
| Pause / resume per campaign | State machine with explicit transitions | `test_campaign_lifecycle_skips_ineligible_leads` |
| Usage limits | Daily call cap, monthly budget, campaign budget and daily cap, max call length; auto-pause | `test_daily_cap_...`, `test_budget_caps_block_calls`, `test_time_limit_wraps_up_politely` |
| No duplicate concurrent calls | Partial unique index plus an eligibility check | `test_partial_unique_index_...`, `test_concurrent_simulated_calls_on_one_lead_dial_once` |
| Human override | Review workflow (uphold / correct); manual DNC; manual suppression; erasure | `test_disputed_outcome_review_...`, `test_wrong_number_and_manual_suppression` |
| Retention and deletion | Transcript purge, erasure of unconsented leads, right-to-erasure endpoint (suppression hash kept) | `test_retention_purges_...`, `test_opt_out_suppresses_and_survives_erasure` |
| No outbound side effects | No live telephony, OAuth or send code; DB refuses non-simulation modes | `test_live_campaigns_are_refused_by_service_and_by_the_database` |

## 3. Independent review (2026-11-24) and what changed

Six independent reviewers (architecture, speech, security/privacy, CRM/scheduling, cost, end-to-end acceptance) found **no Critical security issue and no path to a real call or message**. These fixes went in the same day, each with regression tests:

| Finding | Severity | Fix |
|---|---|---|
| Many everyday opt-out phrasings missed; booking phases didn't let a person out | Critical (speech) | Much wider opt-out vocabulary, honoured in every phase; 13 phrasings × 7 phases tested |
| "Not interested" promised no more calls but recorded no refusal | High | Refusal → `REFUSED_ON_CALL` suppression + DNC (status stays NOT_INTERESTED); a manual NOT_INTERESTED does the same |
| Garbled opt-out (low recognition confidence) was dropped | Low/High impact | Opt-out honoured even at low confidence, and the call is flagged for review |
| Encryption silently off if `CREDENTIALS_ENCRYPTION_KEY` missing on admin_api | High (security) | Routes return 503 outside development/test without the key |
| Sarcasm / self-corrections read as yes; wrong-product answers from stray words | High (speech) | Last-clause yes/no resolution; word-boundary KB matching; other products only when named |
| Status edits, review corrections, reschedules and opt-outs could contradict appointments; drafts survived opt-out | High (CRM) | Demo statuses derived from appointments; restricted manual statuses; opt-out cancels future demos and voids drafts (`VOIDED`) |
| Cap checks not serialised | Medium | Settings row locked during eligibility + insert |
| Reminders missing; naive datetimes → 500; "+27 (0)" dedup hole; Sunday-rule holiday bug; suppression notes kept personal text forever | Medium/Low | Reminder drafting; aware datetimes (422); normalisation; holiday fix; notes no longer stored |

## 4. Residual risks (open)

1. **Legal interpretation (high).** The Regulator's opt-in reading for calls is advisory and contested. The design assumes the strict reading.
2. **Consent evidence quality (high).** The system checks that verified evidence *exists*, not that it is genuine. Since 0088 a consent must be verified by a **different** admin than the one who recorded it (service and CHECK) and must expire within 365 days. **Still open:** `EXISTING_CUSTOMER` is not checked against real customer records.
3. **Speech misrecognition (medium).** The rule-based engine passes scripted and adversarial text tests only. Real-audio accuracy on SA accents is Unknown, so pilot gate G6 requires 100% opt-out detection on recorded test calls.
4. **Free-text fields in plaintext (medium): closed for the six named fields in 0088** (consent `evidence_note` / `evidence_reference`, call `review_note`, appointment `notes`, `contact_provenance`, `source_detail`; existing rows were encrypted in the migration). **Still plaintext, deferred:** `call.review_reason` (a reviewer's flag reason), `consent.withdrawn_reason`, `appointment.status_reason`. Do not type personal data into them; encrypting them is a small follow-up of the same pattern.
5. **Opt-outs between tools: closed for AI Email Outreach in 0088.** Its send list, a send-eligibility endpoint, its import and the future sender's check (`assert_sendable`) all honour `sales_suppressions` by number and by e-mail address. Outreach still sends nothing.
6. **HMAC key rotation: closed in 0088** (key id column, previous-key look-ups, re-hash script; section 7). Limitation: a suppression that no lead backs (an erased lead, or a registry import) cannot be re-hashed because only its hash exists; the previous key must stay configured for those, or the source list must be re-imported.
7. **Cross-border processing (medium).** Every candidate speech/LLM vendor processes data outside SA (POPIA s72). A DPA is required before live use.
8. **Lower:** `is_synthetic` is now server-side (closed in 0088); reads of decrypted data are audited (closed in 0088); the dashboard aggregates in Python (fine for simulation, needs SQL aggregation at scale); `simulated_at` must not reach any live path (pilot gate G5g); the call loop still runs inline (pilot gate G5g).

## 5. Added in migration 0088 (2026-11-25)

Compliance controls, each with a test (`tests/integration/test_sales_assistant_compliance_realdb.py` unless noted):

| Control | Behaviour |
|---|---|
| Four-eyes consent verification | The verifier must be a signed-in admin different from the recorder (409 `SELF_VERIFICATION_NOT_ALLOWED`, 422 `VERIFIER_REQUIRED`); `ck_sales_consent_records_four_eyes` backs it up. Records the migration found self-verified were reset to unverified. |
| Required consent expiry | 365 days from `obtained_at` at most (`compliance.MAX_CONSENT_DAYS`; Assumption, counsel to confirm). `ck_sales_consent_records_expiry_window` allows 366 days for daylight-saving slack. The migration set a missing expiry to `obtained_at + 365 days` and clamped longer ones. |
| Encrypted free text | See risk 4 above. |
| Audited decrypted reads | `sales.read.*` events with actor and counts, never the data. |
| Server-side `is_synthetic` | Only `POST simulation/leads` creates synthetic leads. |
| Callbacks count | A requested callback respects the attempt cap and the gap. |
| Whole-call window | Start plus `max_call_seconds` must end inside the window (`CALL_WOULD_END_AFTER_WINDOW`). |
| Suppression at import | CSV rows on the suppression list (or opted out in AI Email Outreach) are `SUPPRESSED` and never created, in the dry run too. |
| One lead per e-mail | Hash de-dupe, unique index backstop, audited merge. |

## 7. HMAC key rotation procedure

Why: `phone_hash` / `email_hash` are HMACs under `SALES_LOOKUP_HMAC_KEY`. A new key makes every old hash unmatchable, which would silently un-suppress people. Each row therefore carries `hmac_key_id`, and during a rotation look-ups try both keys.

1. **Back up** the database and both keys.
2. Set `SALES_LOOKUP_HMAC_KEY` (new, at least 32 characters) and `SALES_LOOKUP_HMAC_KEY_ID` (new, for example `v2`). Move the old key and id to `SALES_LOOKUP_HMAC_KEY_PREVIOUS` and `SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID`. The app refuses to start the sales routes if the previous key is shorter than 32 characters, has no id, or has the same id or value as the current one.
3. Deploy. From now on new hashes use the new key and id; look-ups (suppression, de-dupe, search, CSV import, AI Email Outreach) match under either.
4. Run `python -m scripts.sales_rehash_lookup_hashes` (report only), then `--apply`. It re-hashes every lead (the number is stored encrypted), and every suppression a lead still backs. It prints counts only.
5. If it reports **suppressions still under an older key** above zero, those entries have no lead behind them (an erased lead, or a registry import). Only their hash exists, so they cannot be re-hashed. Either keep the previous key configured indefinitely, or re-import the source list (the registry CSV) under the new key and then delete the old rows.
6. Only when that count is zero may `SALES_LOOKUP_HMAC_KEY_PREVIOUS` be removed.

Tested end to end (`test_hashes_carry_the_key_id_and_rotation_does_not_unsuppress_anybody`, `test_rehash_script_finishes_a_rotation_and_reports_what_it_cannot_do`).

## 8. NCC opt-out registry import (file only)

`POST /v1/admin/sales-assistant/suppressions/import` (multipart `file`, `dry_run` defaulting to true). **No network call is made**; the file is read from the request and discarded. Every valid number or e-mail address becomes a `sales_suppressions` row (keyed hash, reason `NCC_REGISTRY`, current key id), and any existing lead that matches is opted out through the normal path (consents withdrawn, queue and demos cancelled). Re-importing is idempotent. The response reports `rows, blank_rows, invalid_rows, invalid_samples (row numbers only), duplicates_in_file, unique_numbers, unique_emails, already_suppressed, to_add, added, leads_opted_out, leads_that_would_be_opted_out`. Values from the file are never echoed or logged.

**Expected file format. Confidence: Likely (the real registry format must be confirmed against an actual file before the first real import).** UTF-8 CSV, one header row, one contact per row, at most 100,000 rows and 10 MB. Number column header, any of `phone, cell, cellphone, cell_phone, mobile, number, telephone, tel, msisdn, cell_number, contact_number, phone_number` (case and spaces ignored; `+27`, `27` and `0` prefixes, spaces and dashes accepted). Optional e-mail column `email, e_mail, e-mail, email_address`. Other columns are ignored and nothing from them is stored. A row that is neither a valid number nor a valid e-mail is counted as invalid, never stored. A file with neither column is rejected (422 `MISSING_COLUMN`).

What is **Unknown**: whether the registry is distributed as a file at all, whether it covers business (juristic) numbers, and whether it uses hashed or plain numbers. If it ships hashed numbers, this import cannot use it.
