# BUG-0293 — Supabase Data API exposure: verification, remediation, rollback

Status (2026-12-15): **unconfirmed on production**. Remediation prepared and tested locally only:
migrations `0058a`/`0058d`/`0058f` harden the contact-form and Mia tables they create (they ship with those features).
Everything else is covered by an **owner-run operation, not a migration**: `shared/platform_rls.py` +
`scripts/platform_rls_hardening.py` (2026-12-15 change: the former `0058e_platform_rls` migration was removed so the
broad hardening can never run automatically on deploy or ride along with the contact-form release).

## Why this matters

Supabase serves every table in an exposed schema (default: `public`) through its Data API
(PostgREST). Anyone holding the project's publishable/anon key can call it. What they can read
is decided only by Postgres grants to `anon`/`authenticated` plus RLS. Supabase's default
privileges grant those roles access to new `public` tables. Migrations before `0058a` never
enabled RLS or revoked those grants.

In a local emulation of those default privileges, **53 of 68 tables** (every platform table
except the contact-form and Mia tables) were readable by `anon`. Whether production matches
depends on project settings that only the dashboard or a read-only query can show.

## 1. Read-only production check (owner, or an assistant with read-only access)

Run in the Supabase SQL editor. All five queries only read catalogue metadata; none returns customer rows.

```sql
-- a) Which schemas does the Data API expose? (also: Dashboard → Project Settings → Data API → Exposed schemas)
show pgrst.db_schemas;          -- may be unset; the dashboard value is authoritative

-- b) Tables/views the API roles can touch, and whether RLS is on
select c.relname, c.relkind, c.relrowsecurity as rls,
       has_table_privilege('anon', c.oid, 'SELECT')          as anon_select,
       has_table_privilege('authenticated', c.oid, 'SELECT') as auth_select
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind in ('r','p','v','m')
order by anon_select desc, c.relname;

-- c) Policies (if any table has RLS with permissive policies)
select schemaname, tablename, policyname, roles, cmd, qual from pg_policies where schemaname = 'public';

-- d) Functions callable by anon through /rpc
select p.proname from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'public' and has_function_privilege('anon', p.oid, 'EXECUTE');

-- e) The app role: does it own the tables / bypass RLS? (decides whether the hardening is safe; P1)
select current_user, rolsuper, rolbypassrls from pg_roles where rolname = current_user;
select distinct pg_get_userbyid(c.relowner) as owner from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind in ('r','p');
```

Also check: Dashboard → Advisors → Security ("RLS disabled in public") and Storage → Policies
for the `nextgen-assets` bucket (the backend uses the service-role key, so no anon policy is needed
by the app; a public-read policy for images may be intentional).

**Confirmed exposure** = query (b) shows `anon_select = true` with `rls = false` AND `public` is in the
exposed schemas. Then the anon key (which is public by design) reads those tables.

Do **not** test by fetching real rows through the API; the catalogue query is sufficient evidence.

## 2. Dependencies (verified 2026-12-15, by code search)

- Manager, staff, admin-suite and website frontends: no `@supabase/supabase-js`, no `supabase.from()`, no anon key.
- Backend, admin API, worker: connect to Postgres directly with `DATABASE_URL`; never use PostgREST.
- Storage: service-role key server-side. Untouched by these migrations (they only affect `public` schema tables).

So no NextGen application depends on `anon`/`authenticated` table access.

## 3. Remediation (owner-run; not applied to production)

```
python scripts/platform_rls_hardening.py audit                 # read-only, catalogue only (default)
python scripts/platform_rls_hardening.py apply --confirm       # pre-flight + apply, ONE transaction
python scripts/platform_rls_hardening.py rollback --confirm
```
`DATABASE_URL` from the environment (the application's own role). The audit selects no data rows.

Pre-flight (refuses, nothing changes):
- **P1** the applying role owns, or bypasses RLS on, every non-extension `public` table.
- **P2** no other login role (beyond `anon`/`authenticated`, the owner and Supabase's internal roles) reads `public`
  tables without BYPASSRLS. Such a role (a BI tool, a reporting user) would silently see zero rows. Allow-list it with
  `--allow-role NAME` only after confirming what it is.

Reported by the audit for a human to judge: SECURITY DEFINER functions, views without `security_invoker`, tables in
the `supabase_realtime` publication, `storage.objects` RLS state and storage policy count (storage is never modified),
API-executable functions.

Apply: RLS on every non-extension table; REVOKE ALL from `anon`/`authenticated` on tables, views, materialised views
and sequences; REVOKE EXECUTE on non-extension, non-trigger functions from `PUBLIC` and the API roles (PostgreSQL
grants function EXECUTE to PUBLIC by default, so revoking `anon` alone leaves RPC open - found by the test); revoke
the matching default privileges.

Tested locally (Postgres 16, `anon`/`authenticated` emulated with Supabase-style default grants, run as a
non-superuser, non-BYPASSRLS owner): `tests/integration/test_platform_rls_realdb.py` 5/5 - after apply no table
without RLS, nothing API-readable, no API-executable function, new tables/functions inherit nothing, the owner still
reads, P2 refuses an unknown reader role and passes when it is allow-listed, rollback keeps the contact/Mia tables.

## 4. Rollback

`python scripts/platform_rls_hardening.py rollback --confirm` disables RLS on every table except the contact/Mia
ones; or per table: `alter table public.<table> disable row level security;` (immediately effective).
Grants (API roles, PUBLIC EXECUTE) are not restored: nothing in NextGen needs them; if a real dependency appears,
grant that single object deliberately.

## 5. If production shows the exposure before the release ships

Not tied to any release: run `audit`, review it with me, then `apply --confirm` from a machine holding the
production `DATABASE_URL` (or paste `shared/platform_rls.py`'s SQL into the SQL editor). That is a production change and needs the owner's explicit approval.
