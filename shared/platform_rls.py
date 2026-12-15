"""BUG-0293 platform-wide Data API hardening, as an owner-run operation (NOT an Alembic migration).

Why not a migration: start.sh runs `alembic upgrade head` on every deploy, and the owner ruled (2026-12-15)
that the broad hardening must not ship automatically with an unrelated release. The Mia / contact-form
tables are hardened by their own migrations (0058a, 0058d, 0058f); this module covers everything else
and is applied with scripts/platform_rls_hardening.py after a read-only audit of the real database.

Every statement here touches the `public` schema only. It never reads a data row: the audit counts
objects and privileges from the catalogue.

Pre-flight (all must pass, else nothing changes - the apply runs in one transaction):
  P1 the role applying it owns, or bypasses RLS on, every ordinary public table (RLS does not restrict
     the owner; any other table would lock the application out)
  P2 no OTHER login role (besides anon/authenticated/the owner/Supabase internals) holds table
     privileges in public unless it bypasses RLS - such a role would silently start seeing zero rows.
     Allow-listed roles can be passed explicitly after the owner has checked what uses them.
Reported (not blocking): SECURITY DEFINER functions, views without security_invoker, tables in the
realtime publication, storage.objects RLS state and policy count.

Apply: RLS on every non-extension table; REVOKE ALL on tables/views/matviews/sequences from anon/authenticated, and EXECUTE
on non-extension, non-trigger functions from PUBLIC and the API roles (the owner keeps it); revoke their default privileges.
Rollback: disable RLS on the tables this enabled it on. Grants are NOT restored - re-exposing data
is not a rollback step; if a real dependency appears, grant that single object deliberately.
"""
from __future__ import annotations

API_ROLES = ("anon", "authenticated")
# Supabase-managed roles that never serve application traffic through PostgREST.
INTERNAL_ROLES = ("postgres", "supabase_admin", "supabase_auth_admin", "supabase_storage_admin",
                  "supabase_realtime_admin", "supabase_replication_admin", "supabase_read_only_user",
                  "authenticator", "service_role", "dashboard_user", "pgbouncer", "pgsodium_keyholder",
                  "pgsodium_keyiduser", "pgsodium_keymaker", "supabase_functions_admin")

# Tables hardened by their own migrations; rollback leaves them alone.
OWN_HARDENING = frozenset({
    "marketing_enquiries", "marketing_enquiry_events",
    "sales_settings", "sales_leads", "sales_lead_notes", "sales_consent_records", "sales_suppressions",
    "sales_campaigns", "sales_campaign_leads", "sales_calls", "sales_appointments", "sales_calendar_blocks",
    "sales_prepared_messages", "sales_qualifications", "sales_rep_working_hours",
    "mia_email_threads", "mia_email_messages", "mia_email_outbox", "mia_consultation_requests", "mia_mailbox_state",
    "mia_controls", "mia_research_runs", "mia_research_companies", "mia_research_sources", "mia_research_contacts", "mia_ai_usage",
})

_NOT_EXT = "NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e')"

# Read-only catalogue queries. Each returns (label, value) rows; no data row is ever selected.
AUDIT_QUERIES: dict[str, str] = {
    "tables_total": f"""SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND {_NOT_EXT}""",
    "tables_without_rls": f"""SELECT coalesce(string_agg(c.relname, ', ' ORDER BY c.relname), '') FROM pg_class c
                        JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND NOT c.relrowsecurity AND {_NOT_EXT}""",
    "api_readable_relations": """SELECT coalesce(string_agg(DISTINCT c.relname, ', '), '') FROM pg_class c
                        JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN pg_roles r
                        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m') AND r.rolname IN ('anon','authenticated')
                          AND has_table_privilege(r.oid, c.oid, 'SELECT')""",
    "api_executable_functions": f"""SELECT coalesce(string_agg(DISTINCT p.proname, ', '), '') FROM pg_proc p
                        JOIN pg_namespace n ON n.oid=p.pronamespace CROSS JOIN pg_roles r
                        WHERE n.nspname='public' AND r.rolname IN ('anon','authenticated')
                          AND has_function_privilege(r.oid, p.oid, 'EXECUTE') AND p.prorettype <> 'trigger'::regtype
                          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')""",
    "security_definer_functions": """SELECT coalesce(string_agg(p.proname, ', '), '') FROM pg_proc p
                        JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.prosecdef""",
    "views_without_security_invoker": """SELECT coalesce(string_agg(c.relname, ', '), '') FROM pg_class c
                        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='v'
                          AND NOT coalesce('security_invoker=true' = ANY(c.reloptions), false)""",
    "realtime_published_tables": """SELECT coalesce(string_agg(tablename, ', '), '') FROM pg_publication_tables
                        WHERE pubname='supabase_realtime' AND schemaname='public'""",
    "storage_objects_rls": """SELECT coalesce((SELECT CASE WHEN c.relrowsecurity THEN 'on' ELSE 'OFF' END FROM pg_class c
                        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='storage' AND c.relname='objects'), 'no storage schema')""",
    "storage_policy_count": """SELECT count(*) FROM pg_policies WHERE schemaname='storage'""",
    "current_role": """SELECT current_user || CASE WHEN rolbypassrls THEN ' (BYPASSRLS)' ELSE '' END
                        || CASE WHEN rolsuper THEN ' (SUPERUSER)' ELSE '' END FROM pg_roles WHERE rolname=current_user""",
    "other_roles_with_table_privileges": f"""SELECT coalesce(string_agg(DISTINCT r.rolname, ', '), '') FROM pg_roles r
                        CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND {_NOT_EXT}
                          AND r.rolname <> current_user AND r.rolname NOT IN ({", ".join(repr(x) for x in API_ROLES + INTERNAL_ROLES)})
                          AND r.rolname NOT LIKE 'pg\\_%' AND NOT r.rolbypassrls AND NOT r.rolsuper
                          AND NOT pg_has_role(r.oid, c.relowner, 'USAGE')
                          AND has_table_privilege(r.oid, c.oid, 'SELECT')""",
}


def preflight_sql(allow_roles: tuple[str, ...] = ()) -> str:
    internal = ", ".join(repr(x) for x in API_ROLES + INTERNAL_ROLES + tuple(allow_roles))
    return f"""
DO $$
DECLARE bad text;
BEGIN
  IF NOT (SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = current_user) THEN
    SELECT string_agg(c.relname, ', ') INTO bad FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND NOT pg_has_role(current_user, c.relowner, 'USAGE')
       AND {_NOT_EXT};
    IF bad IS NOT NULL THEN
      RAISE EXCEPTION 'P1 refused: role % neither owns nor bypasses RLS on: %', current_user, bad;
    END IF;
  END IF;
  SELECT string_agg(DISTINCT r.rolname, ', ') INTO bad FROM pg_roles r
   CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND {_NOT_EXT}
     AND r.rolname <> current_user AND r.rolname NOT IN ({internal}) AND r.rolname NOT LIKE 'pg\\_%'
     AND NOT r.rolbypassrls AND NOT r.rolsuper AND NOT pg_has_role(r.oid, c.relowner, 'USAGE')
     AND has_table_privilege(r.oid, c.oid, 'SELECT');
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION 'P2 refused: role(s) % read public tables and would see zero rows under RLS; check what uses them, then allow-list explicitly', bad;
  END IF;
END $$;
"""


APPLY_SQL = f"""
DO $$
DECLARE t record; r text;
BEGIN
  FOR t IN SELECT c.oid, c.relname, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','S') AND {_NOT_EXT} LOOP
    IF t.relkind IN ('r','p') THEN
      EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t.relname);
    END IF;
    FOREACH r IN ARRAY ARRAY['anon','authenticated'] LOOP
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('REVOKE ALL ON public.%I FROM %I', t.relname, r);
      END IF;
    END LOOP;
  END LOOP;
  FOR t IN SELECT p.oid FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND p.prokind IN ('f','p') AND p.prorettype <> 'trigger'::regtype
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e') LOOP
    -- EXECUTE is granted to PUBLIC by default, so revoking anon/authenticated alone is not enough.
    -- The owner keeps EXECUTE; trigger functions are skipped (not callable over the API).
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', t.oid::regprocedure);
    FOREACH r IN ARRAY ARRAY['anon','authenticated'] LOOP
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM %I', t.oid::regprocedure, r);
      END IF;
    END LOOP;
  END LOOP;
  -- PUBLIC's EXECUTE default is global (per creating role), so it can only be revoked without IN SCHEMA.
  ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
  FOREACH r IN ARRAY ARRAY['anon','authenticated'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM %I', r);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I', r);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM %I', r);
    END IF;
  END LOOP;
END $$;
"""


def rollback_sql() -> str:
    keep = ", ".join(f"'{t}'" for t in sorted(OWN_HARDENING))
    return f"""
DO $$
DECLARE t text;
BEGIN
  FOR t IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND c.relrowsecurity
              AND c.relname NOT IN ({keep}) LOOP
    EXECUTE format('ALTER TABLE public.%I DISABLE ROW LEVEL SECURITY', t);
  END LOOP;
END $$;
"""
