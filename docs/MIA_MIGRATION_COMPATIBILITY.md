# Mia migration line: compatibility with the other backend lines, merge procedure, and rollback rule

Date: 2026-12-16. Status: NOT COMMITTED (written for the owner and the Mia session to review).
Evidence level: every "Observed" block below is real output from disposable Postgres 16 containers on
localhost:55692, app role `app_owner` (LOGIN, NOSUPERUSER, NOBYPASSRLS), Alembic 1.14.0. No production or
shared database was touched. Seed rows were inserted as the container superuser.

Refs tested: `feat/mia-hardening` @ `8f265ce` (its `shared/` is identical to `3a4ada0`); release candidate
`integration/release-hardening` @ `30178c3` (head `0087_provider_refund_gate`); `origin/main` @ `a78a436`
(head `0058_business_menu_images`). Note `origin/feat/mia-hardening` is still `12bb617`; `8f265ce` and later are local only.

## 1. What conflicts with what

Scan: every local and remote ref (162), migration files that differ from `origin/main`, parsed with `ast`
(105 refs add or change migration files; most are stacked on the release line).

### 1.1 Mia line (adds, all on top of 0058)

```
0058_business_menu_images -> 0058a_marketing_enquiries -> 0058b_sales_assistant -> 0058c_sales_crm_qualification
  -> 0058d_sales_rls -> 0058f_mia_email -> 0058g_mia_growth -> 0058h_mia_live_ready      (single head, 0058e removed)
```
Mia also adds `shared/migrations/lock_safety.py` (needed by 0058c). It is byte-identical to the release candidate's
copy (git blob `675f1f8`), so it does not conflict. Mia creates only `marketing_*`, `sales_*`, `mia_*` tables.

### 1.2 Other lines, grouped by head (a line is any ref whose chain ends there)

| Head of the ref | Refs (examples) | Relation to Mia |
|---|---|---|
| `0058_business_menu_images` | `wave0a/*` | no migration changes |
| `0058a_online_ordering` | `feat/online-ordering`, `release/online-ordering-bridge` | second head off 0058 (different revision id, no table overlap) |
| `0058_business_menu_images` + `0058_receipt_status_widen` | `fix/whatsapp-receipt-text-fallback-demo` | adds a second 0058-parented revision (it adds `0058_receipt_status_widen`) |
| `0059_delivery_kitchen_flow` | `feat/marketplace-integrations` (PR #4), `feat/sales-wallets` | second head off 0058; file byte-identical to release candidate's 0059 (same revision id, same content: safe) |
| `0059_whatsapp_routing_generation` | `fix/whatsapp-routing-generation-binding` | second head off 0058; DUPLICATE of the release candidate's `0060_whatsapp_routing_generation` (same column, different revision id) |
| `0060_whatsapp_routing_generation` | `integration/migration-reconcile-20261118` | prefix of the release chain |
| `0071_event_wa_ready_template` | `feat/souk-event-foundation` (PR #11), `feat/souk-*`, `fix/souk-*` | prefix of the release chain, BUT 0065/0066/0067 have different content from the release candidate under the same revision ids |
| `0087_provider_refund_gate` | `integration/release-hardening` (RC), `souk-ready/*`, `feat/provider-refund-gate` | the release candidate |
| `0100_wa_bot_mode`, `0101_wa_hybrid_mode` | `release/souk-2026`, `feat/online-ordering-mvp`, `feat/hybrid-whatsapp-ordering`, `chore/*` | later release lines, ahead of RC |
| `0086_sales_assistant` / `0088_sales_crm_qualification` / `0089_sales_crm_qualification` | `feat/sales-assistant`, `-rh`, `-staging` | DUPLICATE of Mia's 0058b/0058c (see 1.4) |
| (no migration change vs `origin/main`) | `security/bug-0184-remove-hardcoded-credentials` (PR #10) | none |

### 1.3 Same revision id, different file content (a hazard for ANY order of merging)

`0065_order_notify_when_ready`, `0066_product_variants`, `0067_offline_pos_capture`, `0070_vendor_email_verification`,
`0071_event_wa_ready_template`, `0073`..`0079` (parent differs), `0082_weighted_checkout`, `0083_pos_perf_indexes`,
`0085_refund_attempts`, `0086_pos_retry_keys`, `0091_support_requests`, `0096_kitchen_ticket_mode`,
`0098_print_jobs`, `0099_print_job_uncertain`, `0100_wa_bot_mode` each exist in two or more different versions
across branches. For PR #11 vs the release candidate: 0065 (+2/-1), 0066 (+38/-10), 0067 (+26/-6) lines differ.
None of these involve Mia. Consequence for Mia: none directly, but if PR #11 reaches production first with the
older 0065-0067, the release candidate's reworked versions of those files would be edits to already-applied
revisions. That is the other lines' problem to resolve; it is listed so nobody is surprised.

### 1.4 Duplicate execution (same tables, different revision ids)

- The release candidate does NOT contain any `sales_*`, `mia_*` or `marketing_*` table. Mia and RC are disjoint.
- Old sales-assistant lines create the same tables as Mia's 0058b/0058c under other ids:
  `feat/sales-assistant` (`0086_sales_assistant`), `feat/sales-assistant-rh` (`0087_sales_assistant`,
  `0088_sales_crm_qualification`), `feat/sales-assistant-staging` (`0088_sales_assistant`, `0089_sales_crm_qualification`).
  Mia's 0058b equals 0088 and 0058c equals 0089 apart from the header (docstring says "Schema unchanged"; diff is 18 and 16 lines of header/ids).
  These tables: sales_appointments, sales_calendar_blocks, sales_calls, sales_campaign_leads, sales_campaigns,
  sales_consent_records, sales_leads, sales_prepared_messages, sales_settings, sales_suppressions, sales_lead_notes,
  sales_qualifications, sales_rep_working_hours, and their indexes.
  None of those branches is in `origin/main`. Unknown: whether any staging database is stamped at 0086/0087/0088/0089.
  If one is, see section 2.4 (observed to need a one-time re-baseline; otherwise `Can't locate revision`).
- Other (non-Mia) duplicate creators: `usage_events`, `plan_definitions`, `business_plan_assignments`, `usage_meter_alerts` under
  `0077_usage_metering` and `0080_usage_metering` (two usage-metering lines). Not Mia-related.
- `0059_whatsapp_routing_generation` (fix branch) and `0060_whatsapp_routing_generation` (RC) both do an unguarded
  `add_column("businesses", whatsapp_routing_generation)` (RC's file has no existence guard, verified by grep). Whichever is applied
  first makes the other fail with a duplicate column; and a database stamped with the id the other tree lacks fails with `Can't locate revision`
  (observed for the stamp case, see 4.9). Not Mia-related; needs its own decision.

### 1.5 Multi-head result

Combining Mia with any line that contains a revision parented on `0058_business_menu_images` (RC, marketplace,
whatsapp-routing fix, online-ordering, receipt-widen) gives two or more heads. Observed with RC:

```
$ alembic heads          (RC tree + Mia migration files, no merge revision)
0058h_mia_live_ready (head)
0087_provider_refund_gate (head)
$ alembic upgrade head
FAILED: Multiple head revisions are present for given argument 'head'; please specify a specific target revision ...
```
The release candidate's own `tests/test_migration_chain_single_head.py::test_exactly_one_head` fails in that state
(observed: `1 failed, 5 passed`) and passes with the merge revision below (`6 passed`).

A real `git merge 8f265ce` into the release candidate has NO conflicts in `shared/migrations/` (files are disjoint; lock_safety.py identical)
but does conflict in three non-migration files: `shared/models/__init__.py` (both sides add imports), `tests/integration/_db.py`,
`tests/test_arq_worker.py`. Resolution of those is code work for the second-merging line.

## 2. Compatibility design

### 2.1 Rule

Both lines keep their own revision ids and parents unchanged (never edit an applied revision). The line that merges SECOND
adds one Alembic merge revision with `down_revision = (<other line's head>, <this line's head>)` and no operations.
Because the two lines touch disjoint tables, the merge is operation-free and ORDER INDEPENDENT.

Observed: both orders produce byte-identical schemas (pg_dump -s of s1 vs s2, ignoring the random `\restrict` token lines).

### 2.2 Merge revision file (identical for both orders)

File: `shared/migrations/versions/0087a_merge_mia_and_release.py`. The `0087a` prefix is deliberate: the release candidate's
guard tests match `^(\d{4})_.*\.py$`, so this name does not collide with any numbered revision, and Mia's `0058a`..`0058h` names are
likewise outside that regex. (A numbered name such as `0102_...` would also work but then the lock-order lint applies to it; it has no operations.)

```python
"""Merge the Mia line (0058a..0058h) with the release line (0059..0087). No schema changes.

Revision ID: 0087a_merge_mia_and_release
Revises: 0087_provider_refund_gate, 0058h_mia_live_ready
Create Date: 2026-12-16

Both lines start from 0058_business_menu_images and touch disjoint tables (Mia: marketing_*,
sales_*, mia_*; release: everything else), so the merge needs no operations. The same file is
correct whichever line reached production first: a database stamped at 0058h runs 0059..0087
and then this revision; a database stamped at 0087 runs 0058a..0058h and then this revision.
Never edit a revision that has been applied; add a new merge revision instead.
"""
from typing import Sequence, Union

revision: str = "0087a_merge_mia_and_release"
down_revision: Union[str, Sequence[str], None] = ("0087_provider_refund_gate", "0058h_mia_live_ready")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
```

IMPORTANT: the first tuple member must be the head of the other line AT THE TIME OF MERGING. If by then `main` has moved on
(the survey shows later lines ending at `0100_wa_bot_mode` / `0101_wa_hybrid_mode`), regenerate instead of copying:

```
python -m alembic heads                      # must list exactly two heads: the other line's head and 0058h_mia_live_ready
python -m alembic merge -m "merge mia and release" --rev-id 0NNNa_merge_mia_and_release <other_head> 0058h_mia_live_ready
python -m alembic heads                      # must now list exactly one head
python -m pytest tests/test_migration_chain_single_head.py tests/test_migration_lock_safety.py
```
If three or more lines are pending (marketplace 0059, whatsapp 0059/0060, online-ordering 0058a), merge them in ONE merge revision
listing every head, or merge pairwise, but always end with one head. Every merge revision, once deployed, is permanent.

### 2.3 Order A: Mia first, then the release candidate (production at 0058h, RC arrives second)

RC's PR (or the integration branch) carries: RC files + Mia files (already on main) + the merge file above.
`start.sh` runs `alembic upgrade head` (with `set -e`): it applies 0059..0087 then the merge revision. Observed (scenario S1).

### 2.4 Order B: release candidate first, then Mia (production at 0087, Mia arrives second)

Mia's PR #13/#14/#15 stack (rebased on main) carries the merge file. `upgrade head` applies 0058a..0058h then the merge. Observed (S2).
Mia's 0058c uses `CREATE INDEX CONCURRENTLY` in an autocommit block; it works under the RC's `transaction_per_migration` + `lock_timeout` env.py (observed).
Note: if Mia merges after RC, the three conflicting non-migration files in 1.5 also need resolving.

### 2.5 Duplicate sales-assistant tables (retire one copy; guard for databases that ran the old copy)

Proposal: retire the old copy. Do not merge `feat/sales-assistant*`; Mia's 0058b/0058c are the single owner of `sales_*`. Do not make
0058b conditional (`IF NOT EXISTS`): it would hide drift and 0058c already tolerates re-runs only for its own artefacts.
For any non-production database that already ran 0088/0089 (Unknown whether one exists; staging is the likely candidate), the cheapest
safe path is to recreate it from a snapshot. If its data must be kept, the one-time re-baseline below was proven on a disposable DB
(S6) and ends with a schema identical to the S2 result. It is NOT for production.

```
# Only on a database stamped 0089_sales_crm_qualification (old sales line). Take a backup first.
alembic stamp --purge 0087_provider_refund_gate        # alembic cannot locate 0089 in the new tree, so --purge
alembic upgrade 0058a_marketing_enquiries              # marketing tables are not in the old line
alembic stamp 0058c_sales_crm_qualification            # old 0088+0089 already created exactly 0058b+0058c
alembic upgrade head                                   # 0058d..0058h + merge revision
```

## 3. Rollback rule

1. Never remove or rename any file under `shared/migrations/versions/` (and never remove `shared/migrations/lock_safety.py`, which
   0058c imports) once any database may be stamped at it. This includes the merge revision.
   Observed (4a): DB stamped `0058h`, code without the Mia files: `FAILED: Can't locate revision identified by '0058h_mia_live_ready'`.
   `start.sh` has `set -e`, so the container exits on boot (non-zero exit observed: 127) and the deploy does not come up.
2. Preferred rollback = turn the feature off, not the schema. Mia is off by default (autonomy off, email/campaign sends need
   `MIA_EMAIL_LIVE` and `MIA_CAMPAIGNS_LIVE`, AI provider none). Clear those env vars and redeploy the same image.
3. If code must be reverted, revert the code and keep the migration files:
   ```
   git revert -m 1 --no-commit <merge-commit-of-the-PR>
   # put back everything the migrations need, taken from the reverted merge commit:
   git checkout <merge-commit> -- $(git diff --name-only <merge-commit>^1 <merge-commit> -- shared/migrations)
   git status                                  # versions/0058*.py (and merge file, lock_safety.py) must NOT show as deleted
   python -m alembic heads                     # exactly one head
   git commit
   ```
   Observed (4d): origin/main + Mia migration files + `lock_safety.py` with DB stamped 0058h: `alembic current` = `0058h_mia_live_ready (head)`, `upgrade head` exit 0 (no-op).
   Without `lock_safety.py` it fails: `ModuleNotFoundError: No module named 'shared.migrations.lock_safety'`.
   A later "revert the revert" to bring the feature back will show the migration files as unchanged; expected.
4. Forward-fix instead of downgrade in production: add a new migration (never edit 0058a..0058h) that undoes only what must be undone.
5. When to run `alembic downgrade`: only on a disposable, dev or test database, or a restored copy, with a verified backup, from the NEW code
   image (the files must still be present to downgrade), with no application instance running against it, never from `start.sh`.
   Never against a production database that holds real Mia data: the downgrades DROP `sales_*`, `mia_*` and `marketing_*` tables
   (leads, consent records, suppressions, calls, email threads, enquiries). 0058c refuses unless `ENVIRONMENT` is `development`/`test`
   or `SALES_0088_ALLOW_DESTRUCTIVE_DOWNGRADE=1`, and it writes personal data back as plaintext. Treat those switches as a last resort.
6. 0058h downgrade refuses while any campaign has `mode <> 'SIMULATION'` (i.e. LIVE exists). Observed:
   `refusing to downgrade 0058h: LIVE campaigns exist; cancel and convert them first`; the transaction rolled back and the DB stayed at 0058h.
   Do not "convert" a LIVE campaign that has sent mail to make the downgrade pass: that rewrites history. Stay at 0058h and forward-fix.
7. Downgrading a merged database (observed, S3):
   - `alembic downgrade 0087_provider_refund_gate` only removes the merge revision (DB then stamped at both 0087 and 0058h). Schema unchanged.
   - Remove just the Mia branch: `ENVIRONMENT=development alembic downgrade 0058h_mia_live_ready@-7` (7 = 0058h,g,f,d,c,b,a). DB ends at 0087 with the release schema intact.
   - WARNING: `alembic downgrade 0058a_marketing_enquiries-1` (or `downgrade 0058_business_menu_images`) targets the common ancestor and unwinds BOTH branches
     (observed: 0058h..0058a and then 0087..0059, 0058 reached).
   - After a branch-only downgrade, `alembic upgrade head` re-applies Mia and the merge cleanly (observed).
8. A DB stamped at the merge revision with code that lacks the merge file fails (`Can't locate revision identified by '0087a_merge_mia_and_release'`)
   or, if the Mia files are present but the merge file is not, fails with `Multiple head revisions` (observed 4e, 4g). Same rule 1.

## 4. Observed runs (disposable containers)

Setup: container `mc-pg` (postgres:16, port 55692), roles anon/authenticated/service_role + `app_owner` (NOSUPERUSER NOBYPASSRLS), base DB
`base0058` = `origin/main` upgraded to `0058_business_menu_images` with 2 seed `businesses` rows, cloned with `CREATE DATABASE ... TEMPLATE`.
Trees (scratch git worktrees): `main`=a78a436, `rc`=30178c3, `mia`=8f265ce, `comb`=rc + Mia migration files + merge file (+ no model changes; the
real merge conflicts are listed in 1.5).
All commands: `DATABASE_URL=postgresql+asyncpg://app_owner:...@localhost:55692/<db> python -m alembic ...`

4.1 Step a: origin/main to 0058, then Mia head (tree `mia`):
```
Running upgrade 0058_business_menu_images -> 0058a_marketing_enquiries ... (then b, c, d, f, g)
Running upgrade 0058g_mia_growth -> 0058h_mia_live_ready
0058h_mia_live_ready (head)          # 7 revisions applied; Mia seed rows inserted (1 lead, 1 enquiry, 2 campaigns incl. 1 LIVE)
```
4.2 Step b (S1, Mia first, then RC + merge), DB stamped 0058h, tree `comb`:
```
Running upgrade 0059_delivery_kitchen_flow ... (28 revisions to 0087_provider_refund_gate)
Running upgrade 0087_provider_refund_gate, 0058h_mia_live_ready -> 0087a_merge_mia_and_release
0087a_merge_mia_and_release (head)
businesses=2 sales_leads=1 alembic_version=0087a_merge_mia_and_release     # seed rows and the LIVE campaign (count 1) survived; RLS still on for sales_leads, mia_email_outbox, marketing_enquiries
```
4.3 Step c (S2, RC first, then Mia + merge): RC tree `upgrade head` applied 28 revisions to `0087_provider_refund_gate` (businesses=2); then tree `comb`:
```
Running upgrade 0058_business_menu_images -> 0058a_marketing_enquiries ... -> 0058h_mia_live_ready
Running upgrade 0087_provider_refund_gate, 0058h_mia_live_ready -> 0087a_merge_mia_and_release
0087a_merge_mia_and_release (head)   businesses=2
```
4.4 Order independence: `pg_dump -s` of S1 and S2 are identical (3798 lines each; only the random `\restrict` token lines differ).
4.5 Step d, downgrade from merged head (S3, Mia seed rows incl. one LIVE campaign present):
```
$ alembic downgrade 0087_provider_refund_gate
Running downgrade 0087a_merge_mia_and_release -> 0087_provider_refund_gate, 0058h_mia_live_ready
current: 0087_provider_refund_gate, 0058h_mia_live_ready   (Mia tables still present)

$ ENVIRONMENT=development alembic downgrade 0058a_marketing_enquiries-1          # LIVE campaign exists
Running downgrade 0058h_mia_live_ready -> 0058g_mia_growth
RaiseError: refusing to downgrade 0058h: LIVE campaigns exist; cancel and convert them first
current: 0087_provider_refund_gate, 0058h_mia_live_ready   live campaigns=1     # rolled back, nothing changed

(LIVE row deleted, test DB only)  alembic downgrade 0058a_marketing_enquiries-1
Running downgrade 0058h .. 0058a -> 0058_business_menu_images, then 0087 .. 0059 -> 0058_business_menu_images   # BOTH branches unwound
sales_leads=absent marketing_enquiries=absent events=absent businesses=2

$ ENVIRONMENT=development alembic downgrade 0058h_mia_live_ready@-7             # on a copy still at 0087+0058h, no LIVE rows
Running downgrade 0058h .. 0058a -> 0058_business_menu_images
current: 0087_provider_refund_gate     sales_leads=absent marketing_enquiries=absent events=events businesses=2
$ alembic upgrade head      -> re-applies 0058a..0058h and 0087a_merge_mia_and_release (head)
```
Without `ENVIRONMENT=development`, the first Mia-branch downgrade stops at 0058c with
`RuntimeError: Refusing to downgrade 0058c_sales_crm_qualification outside development/test` (observed; the DB was left stamped `0058c`).
The release line's downgrades 0087 -> 0058 all ran without error in this test (empty tables except `businesses`).
4.6 Step e, "code reverted, DB stamped 0058h":
```
4a code = origin/main (Mia files gone)                 -> FAILED: Can't locate revision identified by '0058h_mia_live_ready'   exit=127
4b code = release candidate without Mia files           -> same error                                                          exit=127
4c/4g code = RC + Mia files, merge file removed         -> FAILED: Multiple head revisions are present ...                     exit=127
                                                         alembic heads: 0058h_mia_live_ready (head), 0087_provider_refund_gate (head)
4e code = origin/main + Mia files, DB stamped at merge  -> FAILED: Can't locate revision identified by '0087a_merge_mia_and_release'   exit=127
4d code = origin/main + Mia files + lock_safety.py kept -> current: 0058h_mia_live_ready (head); upgrade head exit=0 (no-op)
4d' code = origin/main + Mia files WITHOUT lock_safety.py -> ModuleNotFoundError: No module named 'shared.migrations.lock_safety'
4f code = RC + Mia + merge, DB stamped 0087             -> applies 0058a..0058h + merge, exit=0
```
4.7 Guard tests (release candidate's own): without merge file `1 failed, 5 passed` (`2 heads`); with merge file `6 passed`.
4.8 Old sales-assistant line (S6): RC + `0088_sales_assistant` + `0089_sales_crm_qualification` applied (DB at 0089), then the new combined tree:
```
alembic upgrade head   -> FAILED: Can't locate revision identified by '0089_sales_crm_qualification'
re-baseline (2.5)      -> stamp --purge 0087; upgrade 0058a; stamp 0058c; upgrade head -> 0058d..0058h + 0087a_merge (head)
pg_dump -s of the result identical to S2
```
4.9 RC tree against a DB stamped `0059_whatsapp_routing_generation` (column added by hand + stamp): `Can't locate revision identified by '0059_whatsapp_routing_generation'` (observed).
The duplicate-column failure when the same column is added by both ids is Derived from the code (unguarded add_column), not executed.

## 5. What was not verified

- No production or staging database was inspected. Which revision any real environment is stamped at is Unknown.
- Models and routes were not combined: the three real merge conflicts (1.5) were not resolved, so application start-up of the merged tree was not run; only migrations were proven.
- Seed data was minimal (2 businesses, a handful of Mia rows); lock behaviour under live traffic and large-table timings were not tested.
- Lines past 0087 (0090..0101) were surveyed for ids and heads only; Mia + those lines were not run together. The merge revision must be regenerated against the real head at merge time.
- The 0058c/0058h behaviours were run in the Mia tree and in the combined tree only against empty or tiny tables.
