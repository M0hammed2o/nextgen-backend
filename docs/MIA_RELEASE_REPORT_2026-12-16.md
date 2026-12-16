# Mia and contact form: release report (2026-12-16)

**Status: ready for owner approval. Nothing is merged or deployed, and every flag is off.** Activation needs only the approvals and credentials listed in §7.

## 1. Commits and pull requests

| PR | Repo | Head → target | Head commit |
|---|---|---|---|
| #13 | backend | `feat/mia-contact` → `main` | `1c423da` |
| #14 (draft) | backend | `feat/mia-port` → `feat/mia-contact` | `8ddbd98` |
| #15 (draft) | backend | `feat/mia-hardening` → `feat/mia-port` | `c9633c6` |
| #2 (draft) | admin suite | `feat/mia-dashboard` → `main` | `5662bc0` |
| #1 (draft) | website | `reconcile/main-to-live` → `main` | tree identical to the live build `f1280a1` (Verified with `git diff`) |

Links: github.com/M0hammed2o/nextgen-backend/pull/13, /14, /15; github.com/M0hammed2o/nextgen-admin-dashboard/pull/2; github.com/M0hammed2o/nextgen-website/pull/1.

Commits since `12bb617`:

| Commit | Change |
|---|---|
| `8f265ce` | BUG-0299 L1, L2, L6 |
| `0ff150f` | Pilot recipient guard; KZN extract workflow |
| `3a4ada0` | Pilot and configuration guide |
| `f3aa25a` | Migration compatibility |
| `c9633c6` | Send-queue fix from the real-backend run |

Admin: `5662bc0` adds the confirm-unsubscribe and re-queue actions.

## 2. Migrations

Production is at `0058_business_menu_images`. Mia adds `0058a_marketing_enquiries`, `0058b`, `0058c`, `0058d_sales_rls`, `0058f_mia_email`, `0058g_mia_growth` and `0058h_mia_live_ready`.

**Release candidate (`0087_provider_refund_gate`):** the line merged second adds one merge revision with no operations, `0087a_merge_mia_and_release`.
- This was tested in both orders on disposable Postgres. Both orders produced the same schema, and the release candidate's guard tests passed 6 of 6 with the merge file.
- Rules and the file contents are in `docs/MIA_MIGRATION_COMPATIBILITY.md`.
- The Mia and release-candidate migrations share no tables. The old `feat/sales-assistant*` lines (0086–0089) duplicate Mia's tables, so they must be retired, not merged.

## 3. Test results (local, 2026-12-16)

| Suite | Result |
|---|---|
| Backend outside the integration tier | **4320 passed, 0 failed, 22 skipped** (on `3a4ada0`, with the test DB configured) |
| Integration tier: real Postgres 16, run as a non-superuser NOBYPASSRLS owner | **496 passed, 0 failed, 1 skipped** (on `3a4ada0`). After `c9633c6`, the mail file passed 24/24 |
| Admin | typecheck clean, vitest **224/224**, build OK |
| Browser, mocked API | 18/18 at 1440, 820 and 390 px (78 screenshots, `v9/e2e-tests/evidence/mia-2026-12-15/`) |
| **Browser, real backend** (admin_api, backend, worker, Postgres, Redis; email and telephony simulated) | **13/13 steps.** 45 screenshots in `v9/e2e-tests/evidence/mia-real-2026-12-16/` |

Access boundary on the real backend:
- Mia endpoints: super admin 200; restaurant manager 403; staff 403; no token 401.
- The business API exposes no Mia routes: every probe returned 404.

The send-queue fix's new test was shown to fail on the unfixed code. The BUG-0299 L1, L2 and L6 tests pass on the fixed code, but were not run against the unfixed code.

## 4. Local demonstration

The stack is left running:

| Service | Address |
|---|---|
| Admin suite | http://localhost:8080 (Mia under /sales-assistant/mia) |
| admin_api | http://localhost:8001 |
| Business backend | http://localhost:8000 |
| Postgres | localhost:55693 |
| Redis | localhost:56383 |

The login is the local seed account in `v9/e2e-tests/evidence/mia-real-2026-12-16/DEMO.md`, which also has the stop commands. The data is synthetic.

## 5. Outstanding risks

- **Live email untested:** real Migadu IMAP/SMTP has never been exercised. Every test used simulated providers. This is pilot step 2.
- **Real AI model untested:** no draft has come from one; the tests used a fake model.
- **Admin API path prefix:** the admin suite needs admin_api to run with `API_V1_PREFIX=/v1/admin`. *Likely* already set on Render, because the admin suite works in production today; check before deploy.
- **Simulated mailbox after restart:** the simulated mailbox restarts its UIDs after a restart, so simulated inbound can be ignored. Simulation only; logged in KNOWN_BUGS.
- **Merge conflicts with the release candidate:** non-migration conflicts in `shared/models/__init__.py`, `tests/integration/_db.py` and `tests/test_arq_worker.py`.
- **Release candidate's own clashes:** `0059`/`0060_whatsapp_routing_generation` (duplicate column) and the variants of PR #11's 0065–0067 are unresolved. They are outside Mia, but they block a clean combined deploy.
- **Duplicate emails:** at-most-once applies to customer email, so an interrupted send waits for a person instead of being repeated. Contact-form email stays at-least-once. Exactly-once delivery is not claimed.

## 6. Incremental operating cost (Derived; estimates, not quotes)

| Item | Monthly |
|---|---|
| Render | **R0 extra.** No new service; it uses the existing web and worker services |
| Migadu `mia@` mailbox | **Unknown:** depends on whether the plan includes another mailbox |
| OpenAI drafting (gpt-4o-mini; prices in `ai.py`: 270 / 1,080 ZAR cents per million input / output tokens) | About R0.012 per draft at roughly 3k input and 400 output tokens. **Hard-capped** by the admin budget; R50 suggested for the pilot |
| OSM discovery (Geofabrik) | R0. A 426 MB monthly download on the Mac Mini |
| Voice | R0: disabled. If activated later, about R3.66 per 5-minute mobile call on an SA SIP trunk, or about R6.12 on Twilio with an SA number (`MIA_VOICE_EVALUATION.md`) |

## 7. Deployment and rollback sequence

The full sequence is in `docs/MIA_RELEASE_PLAN.md`, the migrations in `docs/MIA_MIGRATION_COMPATIBILITY.md` and the configuration in `docs/MIA_PILOT_AND_CONFIGURATION.md`.

**Priority path: contact form, then the email pilot.**

1. The owner approves the Privacy Policy 2.1 text.
2. The owner creates the `mia@` mailbox in Migadu and enters its password in Render.
3. Merge PR #13 and deploy with `MARKETING_CONTACT_ENABLED=false`. Migration `0058a` runs.
4. Publish the policy. Build the website from `legal/privacy-2.1` (live `f1280a1` plus the form; no client references changed, Verified with `git diff --stat`), sync it and deploy.
5. Run the internal SMTP test, then set the flag to `true`.
6. Merge PRs #14, #15 and admin #2, and deploy with every Mia flag off. If the release candidate merged first, add the merge revision.
7. Run the pilot in `MIA_PILOT_AND_CONFIGURATION.md` §3, with `MIA_PILOT_RECIPIENTS` set.

**Rollback:**
- Flags off first.
- Code: revert the merge but **keep every file under `shared/migrations/`**. Otherwise boot fails with "Can't locate revision"; this was observed.
- Never run a downgrade on production while it holds real Mia data.

## 8. Not done, needing the owner

- The live email loop needs the credentials and a test window.
- Discovery needs the 426 MB Geofabrik download on the Mac Mini, which you have not yet approved.
- Real telephony stays off.
- Production DB hardening (`scripts/platform_rls_hardening.py`) needs separate approval. BUG-0293 is unverified on production.
