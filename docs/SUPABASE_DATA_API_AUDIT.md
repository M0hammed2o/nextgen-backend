# BUG-0293 — Supabase Data API exposure: verification, remediation, rollback

Status (2026-12-15): **unconfirmed on production**. Remediation prepared and tested locally only:
migrations `0058d_sales_rls` (Mia tables) and `0058e_platform_rls` (every other `public` object).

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

-- e) The app role: does it own the tables / bypass RLS? (decides whether 0058e is safe)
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

## 3. Remediation (in the release, not applied to production)

`0058e_platform_rls`: pre-flight refuses unless the migrating role (= app role) owns every table or has
BYPASSRLS; then enables RLS (no policies) on every `public` table, revokes all from `anon`/`authenticated`
on tables, views and sequences, and revokes those roles from this role's default privileges.

Tested locally (Postgres 16, Supabase roles emulated, default privileges granting the API roles):
- migrated and ran the whole integration suite as a **non-superuser, non-BYPASSRLS owner** (as on Supabase): 383 passed; the only error was an SSE test needing Redis, which was not started.
- After the migration: 68/68 tables RLS on, 0 readable by `anon`; a newly created table inherits no API grant.
- Pre-flight refused a role that did not own the tables, before changing anything.
- Down to 0058 and back up: clean.

## 4. Rollback

If the app cannot read a table after deploy (should be impossible given the pre-flight):

```sql
alter table public.<table> disable row level security;   -- per affected table, immediately effective
```
or `alembic downgrade 0058d_sales_rls` (disables RLS on all tables except the contact/Mia ones).
Neither re-grants `anon`/`authenticated`; nothing in NextGen needs them.

## 5. If production shows the exposure before the release ships

Do not wait for the release: the owner can run 0058e's SQL by hand in the SQL editor after reviewing
query (e). That is a production change and needs the owner's explicit approval.
