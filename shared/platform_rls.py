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

Apply: RLS on every non-extension table; REVOKE ALL on tables/views/matviews/sequences, and EXECUTE on functions,
from anon/authenticated; revoke their default privileges.
Function EXECUTE via PUBLIC is revoked only with the explicit opt-in (REVOKE_PUBLIC_EXECUTE_SQL after P3).
Rollback (manifest v2, below): every privilege apply removed - including PUBLIC EXECUTE and default privileges - is
recorded with its restoring statement; rollback replays exactly those, verifies the touched objects match the
before-apply snapshot, and never re-opens the migration-hardened tables. `--rls-only` keeps grants revoked.
"""
from __future__ import annotations

import re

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
    "public_executable_functions": f"""SELECT coalesce(string_agg(p.proname, ', '), '') FROM pg_proc p
                        JOIN pg_namespace n ON n.oid=p.pronamespace,
                        aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                        WHERE n.nspname='public' AND a.grantee = 0 AND a.privilege_type='EXECUTE'
                          AND p.prorettype <> 'trigger'::regtype
                          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')""",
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


# Tables without RLS before apply: the manifest. Rollback disables RLS on exactly these (review F5), never on a
# table that had RLS for another reason.
MANIFEST_SQL = f"""SELECT coalesce(json_agg(c.relname ORDER BY c.relname), '[]'::json) FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND NOT c.relrowsecurity AND {_NOT_EXT}"""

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
    FOREACH r IN ARRAY ARRAY['anon','authenticated'] LOOP
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM %I', t.oid::regprocedure, r);
      END IF;
    END LOOP;
  END LOOP;
  FOREACH r IN ARRAY ARRAY['anon','authenticated'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM %I', r);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I', r);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM %I', r);
    END IF;
  END LOOP;
END $$;
"""

# OPT-IN (--revoke-public-execute), review F4. Function EXECUTE is granted to PUBLIC by default, so the API roles can
# still call public functions through PUBLIC after the revoke above (RPC). Revoking from PUBLIC closes that, but it
# also blocks every other non-owner caller and is NOT undone by rollback. P3 refuses when a caller is visible in the
# catalogue: an explicit EXECUTE grant to another role (e.g. an auth hook granted to supabase_auth_admin) or an RLS
# policy anywhere that calls a public function.
def p3_sql() -> str:
    return f"""
DO $$
DECLARE bad text;
BEGIN
  SELECT string_agg(DISTINCT p.proname || ' -> ' || a.grantee::regrole::text, ', ') INTO bad
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
   WHERE n.nspname = 'public' AND a.privilege_type = 'EXECUTE' AND a.grantee <> 0 AND a.grantee <> p.proowner
     AND a.grantee::regrole::text NOT IN ('anon', 'authenticated')
     AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e');
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION 'P3 refused: public functions are granted to other roles: %', bad;
  END IF;
  SELECT string_agg(DISTINCT pol.schemaname || '.' || pol.tablename || ':' || pol.policyname, ', ') INTO bad
    FROM pg_policies pol JOIN pg_proc p ON true JOIN pg_namespace n ON n.oid = p.pronamespace AND n.nspname = 'public'
   WHERE p.prorettype <> 'trigger'::regtype
     AND (coalesce(pol.qual, '') ~* ('\m' || p.proname || '\s*\(') OR coalesce(pol.with_check, '') ~* ('\m' || p.proname || '\s*\('));
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION 'P3 refused: RLS policies call public functions: %', bad;
  END IF;
END $$;
"""


REVOKE_PUBLIC_EXECUTE_SQL = """
DO $$
DECLARE t record;
BEGIN
  FOR t IN SELECT p.oid FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND p.prokind IN ('f','p') AND p.prorettype <> 'trigger'::regtype
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e') LOOP
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', t.oid::regprocedure);
  END LOOP;
  ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;   -- global per creating role (cannot be IN SCHEMA)
END $$;
"""


def rollback_sql(tables: list[str]) -> str:
    """Disable RLS on exactly the tables listed in the apply manifest, except the contact/Mia tables."""
    import json
    keep = set(OWN_HARDENING)
    names = [t for t in tables if t not in keep and isinstance(t, str)]
    arr = json.dumps(names).replace("'", "''")
    return f"""
DO $$
DECLARE t text;
BEGIN
  FOR t IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND c.relrowsecurity
              AND c.relname IN (SELECT json_array_elements_text('{arr}'::json)) LOOP
    EXECUTE format('ALTER TABLE public.%I DISABLE ROW LEVEL SECURITY', t);
  END LOOP;
END $$;
"""


# ── Privilege snapshot, diff and exact restoration (owner request 2026-12-15) ────────────────────────────────────
# `apply` snapshots EVERY privilege it could touch before and after, inside its transaction. The difference is
# exactly what it changed; each removed privilege is written to the manifest WITH the statement that restores it.
# `rollback` replays only those statements (never on OWN_HARDENING tables), then re-snapshots and refuses to commit
# unless the touched objects match the "before" snapshot again - so it restores the original access and cannot
# open anything that was not open before apply.
#
# Recorded (public schema, non-extension objects; every grantee, including PUBLIC):
#   rel   - table/partitioned/view/matview/foreign-table/sequence privileges (relacl, or the owner default)
#   col   - column privileges (attacl)
#   fn    - function/procedure EXECUTE (proacl, or the default, which includes PUBLIC)
#   dacl  - default privileges (pg_default_acl, global and IN SCHEMA public), and the implicit global function
#           default (EXECUTE to PUBLIC) of the applying role, which becomes explicit when revoked
#   rls   - RLS enabled/forced per table
#   member- role memberships involving anon/authenticated (inherited privileges), informational: never changed
SNAPSHOT_SQL = f"""
SELECT json_build_object(
 'rel', (SELECT coalesce(json_agg(json_build_array(c.relkind::text, c.relname, coalesce(a.grantee::regrole::text, 'PUBLIC'),
                a.privilege_type, a.is_grantable) ORDER BY 1), '[]'::json)
         FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
              aclexplode(coalesce(c.relacl, acldefault(CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END::"char", c.relowner))) a
         WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','f','S') AND {_NOT_EXT}
           AND a.grantee <> c.relowner),
 'col', (SELECT coalesce(json_agg(json_build_array(c.relname, att.attname, coalesce(a.grantee::regrole::text, 'PUBLIC'),
                a.privilege_type, a.is_grantable)), '[]'::json)
         FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace,
              aclexplode(att.attacl) a
         WHERE n.nspname = 'public' AND att.attacl IS NOT NULL AND att.attnum > 0 AND NOT att.attisdropped AND {_NOT_EXT}),
 'fn', (SELECT coalesce(json_agg(json_build_array(p.oid::regprocedure::text, CASE WHEN a.grantee = 0 THEN 'PUBLIC'
                ELSE a.grantee::regrole::text END, a.privilege_type, a.is_grantable)), '[]'::json)
         FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace,
              aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
         WHERE n.nspname = 'public' AND p.prokind IN ('f','p') AND a.grantee <> p.proowner
           AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')),
 'dacl', (SELECT coalesce(json_agg(x), '[]'::json) FROM (
           SELECT json_build_array(d.defaclrole::regrole::text, CASE WHEN d.defaclnamespace = 0 THEN '' ELSE 'public' END,
                  d.defaclobjtype::text, CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END,
                  a.privilege_type, a.is_grantable) AS x
             FROM pg_default_acl d, aclexplode(d.defaclacl) a
            WHERE (d.defaclnamespace = 0 OR d.defaclnamespace = 'public'::regnamespace) AND a.grantee <> d.defaclrole
           UNION ALL
           SELECT json_build_array(current_user::text, '', 'f', 'PUBLIC', 'EXECUTE', false)
            WHERE NOT EXISTS (SELECT 1 FROM pg_default_acl d WHERE d.defaclrole = current_user::regrole
                                AND d.defaclnamespace = 0 AND d.defaclobjtype = 'f')) s),
 'rls', (SELECT coalesce(json_object_agg(c.relname, json_build_array(c.relrowsecurity, c.relforcerowsecurity)), '{{}}'::json)
         FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND {_NOT_EXT}),
 'member', (SELECT coalesce(json_agg(json_build_array(m.member::regrole::text, m.roleid::regrole::text, r.rolinherit)), '[]'::json)
         FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
         WHERE m.roleid::regrole::text IN ('anon', 'authenticated') OR m.member::regrole::text IN ('anon', 'authenticated'))
)"""

_OBJ = {"r": "TABLE", "p": "TABLE", "v": "TABLE", "m": "TABLE", "f": "TABLE", "S": "SEQUENCE"}
_DOBJ = {"r": "TABLES", "S": "SEQUENCES", "f": "FUNCTIONS", "T": "TYPES", "n": "SCHEMAS"}


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _grantee(g: str) -> str:
    return "PUBLIC" if g == "PUBLIC" else _q(g)


def _tuples(snap: dict, key: str) -> set[tuple]:
    return {tuple(x) for x in snap.get(key) or []}


_PRIVS = {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "USAGE", "EXECUTE", "CREATE",
          "MAINTAIN"}
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")
_FN_SIG = re.compile(r"^(public\.)?[A-Za-z_][A-Za-z0-9_$]{0,62}\([A-Za-z0-9_ ,.\[\]\"]{0,500}\)$")


class ManifestError(ValueError):
    """A rollback manifest entry that is not one of the shapes `apply` writes. Nothing is executed."""


def _ident(v, what: str) -> str:
    if not isinstance(v, str) or not v or len(v) > 63 or "\x00" in v:
        raise ManifestError(f"bad {what}: {v!r}")
    return _q(v)


def _role(v) -> str:
    if v == "PUBLIC":
        return "PUBLIC"
    if not isinstance(v, str) or not _NAME.match(v):
        raise ManifestError(f"bad grantee: {v!r}")
    return _q(v)


def _priv(v) -> str:
    if v not in _PRIVS:
        raise ManifestError(f"bad privilege: {v!r}")
    return v


def restore_sql(ch: dict) -> str:
    """The restoring statement for one change, rebuilt ONLY from its validated structured fields (never from free text
    in the manifest), so an edited manifest cannot smuggle arbitrary SQL into a privileged rollback."""
    t = ch.get("type")
    opt = " WITH GRANT OPTION" if ch.get("grantable") is True else ""
    if t == "rel":
        if ch.get("relkind") not in _OBJ:
            raise ManifestError(f"bad relkind: {ch.get('relkind')!r}")
        return f"GRANT {_priv(ch.get('privilege'))} ON {_OBJ[ch['relkind']]} public.{_ident(ch.get('object'), 'object')} TO {_role(ch.get('grantee'))}{opt}"
    if t == "col":
        return (f"GRANT {_priv(ch.get('privilege'))} ({_ident(ch.get('column'), 'column')}) ON TABLE public.{_ident(ch.get('object'), 'object')} "
                f"TO {_role(ch.get('grantee'))}{opt}")
    if t == "fn":
        sig = ch.get("object")
        if not isinstance(sig, str) or not _FN_SIG.match(sig):
            raise ManifestError(f"bad function signature: {sig!r}")
        return f"GRANT {_priv(ch.get('privilege'))} ON FUNCTION public.{sig.removeprefix('public.')} TO {_role(ch.get('grantee'))}{opt}"
    if t == "dacl":
        role, schema, objtype = ch.get("role"), ch.get("schema"), ch.get("objtype")
        if objtype not in _DOBJ or schema not in (None, "", "public"):
            raise ManifestError(f"bad default-privilege entry: {ch!r}")
        scope = " IN SCHEMA public" if schema else ""
        return f"ALTER DEFAULT PRIVILEGES FOR ROLE {_role(role)}{scope} GRANT {_priv(ch.get('privilege'))} ON {_DOBJ[objtype]} TO {_role(ch.get('grantee'))}{opt}"
    if t == "rls":
        return f"ALTER TABLE public.{_ident(ch.get('object'), 'object')} DISABLE ROW LEVEL SECURITY"
    raise ManifestError(f"unknown change type: {t!r}")


def diff(before: dict, after: dict) -> dict:
    """What `apply` changed, as structured entries. `restore` is informational; rollback rebuilds it (restore_sql)."""
    changes = []
    for kind, name, grantee, priv, grantable in sorted(_tuples(before, "rel") - _tuples(after, "rel")):
        changes.append({"type": "rel", "object": name, "relkind": kind, "grantee": grantee, "privilege": priv, "grantable": bool(grantable)})
    for name, col, grantee, priv, grantable in sorted(_tuples(before, "col") - _tuples(after, "col")):
        changes.append({"type": "col", "object": name, "column": col, "grantee": grantee, "privilege": priv, "grantable": bool(grantable)})
    for sig, grantee, priv, grantable in sorted(_tuples(before, "fn") - _tuples(after, "fn")):
        changes.append({"type": "fn", "object": sig, "grantee": grantee, "privilege": priv, "grantable": bool(grantable)})
    for role, schema, objtype, grantee, priv, grantable in sorted(_tuples(before, "dacl") - _tuples(after, "dacl")):
        changes.append({"type": "dacl", "object": f"{role}/{schema or 'global'}/{objtype}", "role": role, "schema": schema,
                        "objtype": objtype, "grantee": grantee, "privilege": priv, "grantable": bool(grantable)})
    b, a = before.get("rls") or {}, after.get("rls") or {}
    for t in sorted(b):
        if t in a and b[t][0] is False and a[t][0] is True:
            changes.append({"type": "rls", "object": t})
    for ch in changes:
        ch["restore"] = restore_sql(ch)
    return {"changes": changes}


def restore_statements(manifest: dict) -> list[str]:
    """Statements that undo `apply`, skipping the tables hardened by migrations (contact form, Mia, sales). Every one is
    rebuilt from validated fields; a stored `restore` that differs from the rebuild means the manifest was edited, and
    the whole rollback is refused before anything runs."""
    out = []
    for ch in manifest.get("changes") or []:
        if not isinstance(ch, dict):
            raise ManifestError("manifest change is not an object")
        if ch.get("type") in ("rel", "col", "rls") and ch.get("object") in OWN_HARDENING:
            continue
        sql = restore_sql(ch)
        if "restore" in ch and ch["restore"] != sql:
            raise ManifestError(f"manifest entry was altered: {ch.get('type')} {ch.get('object')!r}")
        out.append(sql)
    return out


def residual(before: dict, now: dict, manifest: dict) -> list[str]:
    """After rollback: touched objects whose privileges/RLS differ from the before-apply snapshot (must be empty)."""
    touched = {(c["type"], c["object"]) for c in manifest.get("changes") or []
               if not (c["type"] in ("rel", "col", "rls") and c["object"] in OWN_HARDENING)}
    problems = []
    keyed = {"rel": lambda t: ("rel", t[1]), "col": lambda t: ("col", t[0]), "fn": lambda t: ("fn", t[0]),
             "dacl": lambda t: ("dacl", f"{t[0]}/{t[1] or 'global'}/{t[2]}")}
    for key, k in keyed.items():
        b = {t for t in _tuples(before, key) if k(t) in touched}
        n = {t for t in _tuples(now, key) if k(t) in touched}
        problems += [f"missing {key} {t}" for t in sorted(b - n)] + [f"extra {key} {t}" for t in sorted(n - b)]
    for t in [o for typ, o in touched if typ == "rls"]:
        if (before.get("rls") or {}).get(t) != (now.get("rls") or {}).get(t):
            problems.append(f"rls {t}: {(before.get('rls') or {}).get(t)} -> {(now.get('rls') or {}).get(t)}")
    return problems
