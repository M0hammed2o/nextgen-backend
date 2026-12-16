# Mia and contact form: release plan (prepared 2026-12-15, nothing deployed)

Every step below that touches production, `main`, DNS, money or an external party needs the owner's explicit approval at the time it is taken.
Every flag stays at its default (off) until its own gate in section 4 is passed.

## 1. Pull requests (separate and scoped)

| # | Repo | Branch → base | Contents | Migrations | State |
|---|---|---|---|---|---|
| A | backend | `feat/mia-contact` → `main` (PR #13) | Contact form endpoint, enquiry store, acknowledgement mail, RLS on its two tables | `0058a` | Open, ready for review |
| B | backend | `feat/mia-port` → `feat/mia-contact` | Mia sales assistant ported onto production main, off by default | `0058b`, `0058c` | Pushed, no PR yet; it is stacked on A |
| C | backend | `feat/mia-hardening` → `feat/mia-port` | Hardening, email engine, research and discovery, campaigns (live gate), AI drafting, consultations calendar, inbound voice (mock), RLS script | `0058d`, `0058f`, `0058g`, `0058h` | Pushed after this session's commits; no PR yet |
| D | admin suite | `feat/mia-dashboard` → `main` | Mia pages (super-admin only) | none | Pushed; no PR yet |
| E | website | `reconcile/main-to-live` → `main` (draft PR #1) | Makes website `main` equal the deployed build `f1280a1` | none | Draft; changes nothing live |
| F | website | `legal/privacy-2.1` | Privacy Policy 2.1 **draft** | none | Must not be published until the owner approves the text |
| G | backend | (inside C) `scripts/platform_rls_hardening.py` | Platform-wide RLS/grant hardening with snapshot and verified rollback | none (script) | **Owner-run only, never on deploy.** BUG-0293 stays unverified on production |

`feat/sales-assistant-staging` is not merged directly. Its useful parts were ported in B.

## 2. Merge and deploy order

1. **E** (website reconcile). This has no runtime effect: the live site is served from the backend's `marketing_site/dist`, not from website `main`.
2. **A** into `main`, then deploy with `MARKETING_CONTACT_ENABLED=false`. `start.sh` runs `alembic upgrade head`, which applies `0058a`.
3. **B**, then **C**: retarget each PR to `main` once its parent has merged. Deploy with every `MIA_*` and `SALES_ASSISTANT_ENABLED` flag off. The migrations from `0058b` to `0058h` run on deploy; they only add tables, columns and constraints.
4. **D** (admin suite). Deploy it after C, because the pages call C's endpoints.
5. **Migration clash:** the release candidate (`0059`–`0087`) also branches from `0058`. Whichever line merges second must add an Alembic merge revision before it deploys, otherwise `upgrade head` fails because there are two heads.

No new Render service is needed. The worker cron that already exists sends the mail. **Not verified:** whether that cron is already deployed on production; check the Render dashboard.

## 3. Environment variables (web service and worker)

| Variable | Default | Purpose |
|---|---|---|
| `MARKETING_CONTACT_ENABLED` | false | Contact form endpoint |
| `MARKETING_CONTACT_NOTIFY_TO` | info@ | Where founder notices go |
| `MIA_SMTP_USERNAME` / `MIA_SMTP_PASSWORD` | empty | Migadu `mia@` mailbox. A **secret**: Render only, never chat or git |
| `MIA_IMAP_USERNAME` / `MIA_IMAP_PASSWORD` | empty | Inbox reading. Secret |
| `SALES_ASSISTANT_ENABLED` | false | Mia admin API |
| `MIA_EMAIL_ENABLED`, `MIA_EMAIL_LIVE` | false | Email engine; live sending |
| `MIA_AUTO_SEND_CATEGORIES` | empty | Autonomy. Stays empty until the pilot is approved |
| `MIA_CAMPAIGNS_LIVE` | false | Live campaign sending. Each campaign also needs its own authorisation |
| `MIA_RESEARCH_LIVE`, `MIA_RESEARCH_DISCOVERY` | false | Live fetching; OSM discovery |
| `MIA_OSM_EXTRACT_PATH` / `MIA_OVERPASS_URL` | empty | Discovery source. The public FOSSGIS Overpass hosts are refused in code |
| `MIA_LLM_PROVIDER` | none | `openai` or `local` (Mac Mini). Production must never depend on `local` |
| `MIA_LLM_DRAFTING` | false | AI email drafts. These are always reviewed by a person, never auto-sent |
| `MIA_CONSULTATION_REP_ID`, `MIA_CONSULTATION_MINUTES` (30), `MIA_CONSULTATION_BUFFER_MINUTES` (15) | | Consultation calendar |

## 4. Activation gates (each one is a separate owner decision)

**Contact form** (section 6 of the brief):

1. The owner approves the Privacy Policy 2.1 text (website `docs/legal/PROPOSED_PRIVACY_2.1_CONTACT_FORM.md`).
2. The owner confirms or creates the Migadu `mia@nextgenintelligence.co.za` mailbox and sets its password **in Render**. **Unknown:** whether the plan includes it at no extra cost.
3. A is merged and deployed with the flag off (section 2, step 2), and migration `0058a` is confirmed with `alembic current`.
4. Publish Privacy 2.1. Build the website with `npm run build:backend` from the branch that holds the form, which is `redesign/2026-enterprise`, containing `90d4019` on top of the live build `f1280a1`. Sync it into the backend with `tools/sync_marketing_site.py` and deploy.
5. Run an internal SMTP test (`docs/CONTACT_FORM_OPERATIONS.md` §2) to the owner's own address only.
6. Set `MARKETING_CONTACT_ENABLED=true`. Submit one real enquiry. Check that the founder notice and the acknowledgement arrive, that the row reads `sent`/`sent`, and that SPF/DKIM pass.
7. Regression: run `check-hosted --production` and the browser suite. Confirm that POS, payments and WhatsApp health are unchanged.

Rollback: set the flag to false. The form then shows "temporarily unavailable", and stored enquiries are kept.

**Mia email:** (1) mailbox credentials set; (2) `MIA_EMAIL_ENABLED=true` with `MIA_EMAIL_LIVE=false`, then review drafts in simulation; (3) the owner approves `MIA_EMAIL_LIVE=true`. Autonomy (`MIA_AUTO_SEND_CATEGORIES`) is a later, separate decision.

**Campaigns:** `MIA_CAMPAIGNS_LIVE=true` and `MIA_EMAIL_LIVE=true`, and then per campaign:

- four-eyes consent;
- the owner presses "Authorise live", which pins the SHA-256 of the copy, so any later edit voids the authorisation;
- before each send, a final check runs over suppression, consent, unsubscribe, the 7-day frequency limit and the daily budget.

Rollback: revoke the campaign's authorisation or clear the flag.

**Research and discovery:** first decide the source, a Geofabrik extract (ODbL; free) or an owner-hosted Overpass server. Then set `MIA_RESEARCH_LIVE` and `MIA_RESEARCH_DISCOVERY`. Discovered businesses are only *candidates*: public contact details are not consent.

**AI:** `MIA_LLM_PROVIDER=openai` with a key in Render, and a budget set in the admin AI settings. `MIA_LLM_DRAFTING=true` comes only after reviewing simulated drafts. Every AI draft is reviewed by a person.

**Voice:** there is no activation path. Only mock providers exist. Buying a number, signing up with a carrier or placing a real call each needs a separate owner decision (`docs/MIA_VOICE_EVALUATION.md`).

**DB hardening (G):**

1. The owner runs `audit`.
2. The owner runs `snapshot`, after a verified backup.
3. The owner runs `apply --dry-run` and reviews the output.
4. The owner runs `apply` in a quiet window.
5. Smoke-test the POS, the bot and payments.
6. If anything breaks, run `rollback`. It refuses to run unless the snapshot verifies a full restore.

Function EXECUTE is revoked from PUBLIC only when `--revoke-public-execute` is passed explicitly, so the default run does not do it. When it is used, the snapshot records the function ACLs, including PostgreSQL's implicit PUBLIC default, and `rollback` restores them. This restore was tested on the local test DB only.

## 5. Rollback per PR

- **A–C:** revert the merge commit, then redeploy. Downgrading the migrations is not needed, because the extra tables and columns are inert. If a downgrade is ever wanted, `0058h` refuses to downgrade while any campaign is LIVE.
- **D:** revert or redeploy the previous admin build.
- **E:** revert the PR. Nothing live changes either way.
- **G:** `scripts/platform_rls_hardening.py rollback` from the manifest.
