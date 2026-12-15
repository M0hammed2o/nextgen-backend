"""BUG-0293 remediation: no platform table is reachable through the Supabase Data API.

Revision ID: 0058e_platform_rls
Revises: 0058d_sales_rls

Why: on Supabase, default privileges grant `anon`/`authenticated` access to every new table
in `public`, and the Data API (PostgREST) serves them with the publishable anon key. No
NextGen app uses the Data API (verified 2026-12-15: no supabase-js / supabase.from() in the
four frontends; the backend, admin API and worker connect directly to Postgres; Storage
uses the service-role key, which this migration does not touch).

What: for every ordinary table, view, materialised view and sequence in `public`:
ENABLE ROW LEVEL SECURITY (tables only, no policies = deny for non-owner, non-BYPASSRLS
roles) and REVOKE ALL from `anon` and `authenticated` where those roles exist. Default
privileges for objects this role creates later are revoked too.

Safety pre-flight: RLS does not restrict a table's owner or a BYPASSRLS role. If the role
running migrations (= the application role, start.sh runs `alembic upgrade head` with the
app's DATABASE_URL) is neither for some table, enabling RLS would lock the app out of it,
so the migration raises BEFORE changing anything.

Downgrade: disables RLS on the tables this migration enabled it on (not the 0058a/0058d
tables). It never re-grants anon/authenticated: re-exposing data is not a rollback step.
"""

from alembic import op

revision = "0058e_platform_rls"
down_revision = "0058d_sales_rls"
branch_labels = None
depends_on = None

# Already hardened by their own migrations; left alone on downgrade.
OWN_HARDENING = {
    "marketing_enquiries", "marketing_enquiry_events",
    "sales_settings", "sales_leads", "sales_lead_notes", "sales_consent_records", "sales_suppressions",
    "sales_campaigns", "sales_campaign_leads", "sales_calls", "sales_appointments", "sales_calendar_blocks",
    "sales_prepared_messages", "sales_qualifications", "sales_rep_working_hours",
}

_PREFLIGHT = """
DO $$
DECLARE bad text;
BEGIN
  IF (SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user) THEN RETURN; END IF;
  SELECT string_agg(c.relname, ', ') INTO bad
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
     AND NOT pg_has_role(current_user, c.relowner, 'USAGE')
     AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e');
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '0058e refused: role % neither owns nor bypasses RLS on: %. Enabling RLS would lock the application out.', current_user, bad;
  END IF;
END $$;
"""

_APPLY = """
DO $$
DECLARE t record; r text;
BEGIN
  FOR t IN SELECT c.relname, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e') LOOP
    IF t.relkind IN ('r', 'p') THEN
      EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t.relname);
    END IF;
    FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('REVOKE ALL ON public.%I FROM %I', t.relname, r);
      END IF;
    END LOOP;
  END LOOP;
  FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM %I', r);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I', r);
    END IF;
  END LOOP;
END $$;
"""


def upgrade() -> None:
    op.execute(_PREFLIGHT)
    op.execute(_APPLY)


def downgrade() -> None:
    keep = ", ".join(f"'{t}'" for t in sorted(OWN_HARDENING))
    op.execute(f"""
    DO $$
    DECLARE t text;
    BEGIN
      FOR t IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relrowsecurity
                  AND c.relname NOT IN ({keep}) LOOP
        EXECUTE format('ALTER TABLE public.%I DISABLE ROW LEVEL SECURITY', t);
      END LOOP;
    END $$;
    """)
