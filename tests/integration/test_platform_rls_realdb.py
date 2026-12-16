"""BUG-0293: shared/platform_rls (owner-run, not a migration). Each test applies it inside the session's
transaction and rolls back, so the database is left as migrations made it. Meaningful as a plain owner role
with the Supabase API roles emulated (see TESTING.md / the ledger)."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from shared import platform_rls as pr


async def _roles(db):
    return (await db.execute(text("select rolname from pg_roles where rolname in ('anon','authenticated')"))).scalars().all()


async def _apply(db, revoke_public=True):
    await db.execute(text(pr.preflight_sql()))
    if revoke_public:
        await db.execute(text(pr.p3_sql()))
    manifest = (await db.execute(text(pr.MANIFEST_SQL))).scalar_one()
    await db.execute(text(pr.APPLY_SQL))
    if revoke_public:
        await db.execute(text(pr.REVOKE_PUBLIC_EXECUTE_SQL))
    return manifest


async def test_audit_is_catalogue_only_and_runs_read_only(db):
    await db.execute(text("SET TRANSACTION READ ONLY"))
    out = {k: (await db.execute(text(q))).scalar_one() for k, q in pr.AUDIT_QUERIES.items()}
    assert set(out) == set(pr.AUDIT_QUERIES)
    await db.rollback()


async def test_apply_enables_rls_everywhere_and_revokes_api_roles(db):
    roles = await _roles(db)
    if not roles:
        pytest.skip("no Supabase API roles in this database (create anon/authenticated to emulate Supabase)")
    try:
        await _apply(db)
        off = (await db.execute(text(pr.AUDIT_QUERIES["tables_without_rls"]))).scalar_one()
        readable = (await db.execute(text(pr.AUDIT_QUERIES["api_readable_relations"]))).scalar_one()
        funcs = (await db.execute(text(pr.AUDIT_QUERIES["api_executable_functions"]))).scalar_one()
        assert (off, readable, funcs) == ("", "", "")
        # new objects do not inherit API grants
        await db.execute(text("create table public.zz_rls_probe (id int)"))
        await db.execute(text("create function public.zz_rls_fn() returns int language sql as 'select 1'"))
        for r in roles:
            assert (await db.execute(text("select has_table_privilege(:r, 'public.zz_rls_probe', 'SELECT')"), {"r": r})).scalar_one() is False
            assert (await db.execute(text("select has_function_privilege(:r, 'public.zz_rls_fn()', 'EXECUTE')"), {"r": r})).scalar_one() is False
    finally:
        await db.rollback()


async def test_application_role_still_reads_after_apply(db):
    me = (await db.execute(text("select rolsuper, rolbypassrls from pg_roles where rolname = current_user"))).one()
    try:
        await _apply(db)
        assert (await db.execute(text("select count(*) from businesses"))).scalar_one() >= 0
    finally:
        await db.rollback()
    if me.rolsuper or me.rolbypassrls:
        pytest.skip("running as superuser/BYPASSRLS: run as a plain owner role to prove the owner path")


async def test_preflight_refuses_an_unknown_reader_role_unless_allow_listed(db):
    me = (await db.execute(text("select rolsuper, rolcreaterole from pg_roles where rolname = current_user"))).one()
    if not (me.rolsuper or me.rolcreaterole):
        pytest.skip("needs CREATEROLE to create a probe role")
    try:
        await db.execute(text("create role zz_reporting_probe nologin"))
        await db.execute(text("grant select on businesses to zz_reporting_probe"))
        with pytest.raises(Exception, match="P2 refused"):
            await db.execute(text(pr.preflight_sql()))
        await db.rollback()
        await db.execute(text("create role zz_reporting_probe nologin"))
        await db.execute(text("grant select on businesses to zz_reporting_probe"))
        await db.execute(text(pr.preflight_sql(("zz_reporting_probe",))))   # explicit allow-list passes
    finally:
        await db.rollback()


async def test_default_apply_leaves_public_execute_and_reports_it(db):
    try:
        await db.execute(text("create function public.zz_rpc() returns int language sql as 'select 1'"))
        await _apply(db, revoke_public=False)
        # the API roles' own grants are gone, but PUBLIC still executes: reported so the owner can decide (review F4)
        assert "zz_rpc" in (await db.execute(text(pr.AUDIT_QUERIES["public_executable_functions"]))).scalar_one()
    finally:
        await db.rollback()


async def test_p3_refuses_when_another_role_is_granted_a_public_function(db):
    me = (await db.execute(text("select rolsuper, rolcreaterole from pg_roles where rolname = current_user"))).one()
    if not (me.rolsuper or me.rolcreaterole):
        pytest.skip("needs CREATEROLE")
    try:
        await db.execute(text("create role zz_auth_hook nologin"))
        await db.execute(text("create function public.zz_hook() returns int language sql as 'select 1'"))
        await db.execute(text("grant execute on function public.zz_hook() to zz_auth_hook"))
        with pytest.raises(Exception, match="P3 refused"):
            await db.execute(text(pr.p3_sql()))
    finally:
        await db.rollback()


async def test_rollback_touches_only_manifest_tables(db):
    try:
        await db.execute(text("create table public.zz_hand_rls (id int)"))
        await db.execute(text("alter table public.zz_hand_rls enable row level security"))   # RLS set by hand before
        manifest = await _apply(db)
        assert "zz_hand_rls" not in manifest and "businesses" in manifest
        await db.execute(text(pr.rollback_sql(manifest)))
        rows = dict((await db.execute(text(
            "select c.relname, c.relrowsecurity from pg_class c join pg_namespace n on n.oid=c.relnamespace "
            "where n.nspname='public' and c.relname in ('businesses','zz_hand_rls','sales_leads')"))).all())
        assert rows == {"businesses": False, "zz_hand_rls": True, "sales_leads": True}
    finally:
        await db.rollback()


async def test_rollback_disables_platform_rls_but_keeps_mia_and_contact_tables(db):
    try:
        manifest = await _apply(db)
        await db.execute(text(pr.rollback_sql(manifest + ["sales_leads", "mia_email_outbox", "marketing_enquiries"])))
        rows = dict((await db.execute(text(
            "select c.relname, c.relrowsecurity from pg_class c join pg_namespace n on n.oid=c.relnamespace "
            "where n.nspname='public' and c.relname in ('businesses','sales_leads','mia_email_outbox','marketing_enquiries')"))).all())
        assert rows["businesses"] is False
        assert rows["sales_leads"] and rows["mia_email_outbox"] and rows["marketing_enquiries"]
    finally:
        await db.rollback()


# ── privilege snapshot, exact restoration (owner request 2026-12-15) ──────────────────────────────────────────

async def _snap(db):
    import json
    v = (await db.execute(text(pr.SNAPSHOT_SQL))).scalar_one()
    return v if isinstance(v, dict) else json.loads(v)


async def test_rollback_restores_exactly_the_recorded_privileges_and_nothing_else(db):
    roles = await _roles(db)
    if not roles:
        pytest.skip("no Supabase API roles in this database")
    try:
        await db.execute(text("create sequence public.zz_seq"))
        await db.execute(text("create function public.zz_rpc(x int) returns int language sql as 'select x'"))
        await db.execute(text("create view public.zz_view as select 1 as x"))
        await db.execute(text("create table public.zz_cols (a int, b int)"))
        await db.execute(text("revoke all on public.zz_cols from anon"))
        await db.execute(text("grant select (a) on public.zz_cols to anon"))           # a column-level grant
        before = await _snap(db)
        await _apply(db, revoke_public=True)
        after = await _snap(db)
        m = pr.diff(before, after)
        types = {c["type"] for c in m["changes"]}
        assert {"rel", "col", "fn", "dacl", "rls"} <= types
        assert all(c["restore"].startswith(("GRANT ", "ALTER DEFAULT PRIVILEGES", "ALTER TABLE")) for c in m["changes"])
        assert any(c["type"] == "rel" and c["relkind"] == "S" and c["object"] == "zz_seq" for c in m["changes"])
        assert any(c["type"] == "fn" and c["grantee"] == "PUBLIC" for c in m["changes"])
        assert any(c["type"] == "dacl" and c["grantee"] == "PUBLIC" and "FUNCTIONS" in c["restore"] for c in m["changes"])
        # a table created while hardened must NOT be opened by rollback (it had no grants before apply)
        await db.execute(text("create table public.zz_later (id int)"))
        for s in pr.restore_statements(m | {"kind": "applied"}):
            await db.execute(text(s))
        now = await _snap(db)
        assert pr.residual(before, now, m) == []
        for r in roles:
            assert (await db.execute(text("select has_table_privilege(:r, 'public.zz_later', 'SELECT')"), {"r": r})).scalar_one() is False
        assert (await db.execute(text("select has_column_privilege('anon', 'public.zz_cols', 'a', 'SELECT')"))).scalar_one() is True
        assert (await db.execute(text("select has_column_privilege('anon', 'public.zz_cols', 'b', 'SELECT')"))).scalar_one() is False
        assert (await db.execute(text("select has_function_privilege('anon', 'public.zz_rpc(integer)', 'EXECUTE')"))).scalar_one() is True
        # Mia / contact tables keep their migration hardening
        for t in ("mia_email_threads", "marketing_enquiries", "sales_leads"):
            assert (await db.execute(text("select relrowsecurity from pg_class where oid = to_regclass(:t)"), {"t": f"public.{t}"})).scalar_one()
            for r in roles:
                assert (await db.execute(text("select has_table_privilege(:r, :t, 'SELECT')"), {"r": r, "t": f"public.{t}"})).scalar_one() is False
    finally:
        await db.rollback()


def test_a_tampered_manifest_cannot_open_migration_hardened_tables():
    m = {"kind": "applied", "changes": [
        {"type": "rel", "object": "mia_email_messages", "relkind": "r", "grantee": "anon", "privilege": "SELECT",
         "restore": 'GRANT SELECT ON TABLE public."mia_email_messages" TO "anon"'},
        {"type": "rls", "object": "marketing_enquiries", "restore": 'ALTER TABLE public."marketing_enquiries" DISABLE ROW LEVEL SECURITY'},
        {"type": "rel", "object": "businesses", "relkind": "r", "grantee": "anon", "privilege": "SELECT",
         "restore": 'GRANT SELECT ON TABLE public."businesses" TO "anon"'}]}
    assert pr.restore_statements(m) == ['GRANT SELECT ON TABLE public."businesses" TO "anon"']


def test_residual_reports_a_privilege_that_rollback_failed_to_restore():
    before = {"rel": [["r", "t1", "anon", "SELECT", False]], "rls": {"t1": [False, False]}}
    m = {"changes": [{"type": "rel", "object": "t1"}, {"type": "rls", "object": "t1"}]}
    now = {"rel": [["r", "t1", "anon", "INSERT", False]], "rls": {"t1": [True, False]}}
    problems = pr.residual(before, now, m)
    assert any("missing rel" in p for p in problems) and any("extra rel" in p for p in problems) and any(p.startswith("rls t1") for p in problems)


async def test_cli_dry_run_changes_nothing_and_its_manifest_cannot_be_rolled_back(db, tmp_path, monkeypatch):
    import importlib.util, json, os
    if not await _roles(db):
        pytest.skip("no Supabase API roles in this database")
    spec = importlib.util.spec_from_file_location("prh", "scripts/platform_rls_hardening.py")
    prh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prh)
    await db.commit()
    before = (await db.execute(text(pr.AUDIT_QUERIES["api_readable_relations"]))).scalar_one()
    await db.commit()
    plan = tmp_path / "plan.json"
    assert await prh.run(["apply", "--dry-run", "--manifest", str(plan)]) == 0
    data = json.loads(plan.read_text())
    assert data["kind"] == "dry-run" and data["changes"] and data["before"]["rel"]
    assert (await db.execute(text(pr.AUDIT_QUERIES["api_readable_relations"]))).scalar_one() == before   # nothing committed
    await db.commit()
    assert await prh.run(["rollback", "--confirm", "--manifest", str(plan)]) == 2
    assert await prh.run(["apply", "--manifest", str(plan)]) == 2                                      # no --confirm


# ── BUG-0299 L2: rollback never replays free-text SQL from the manifest ─────────────────────────────────────────

@pytest.mark.parametrize("entry", [
    {"type": "rel", "object": "orders", "relkind": "r", "grantee": "anon", "privilege": "SELECT",
     "restore": "GRANT SELECT ON TABLE public.\"orders\" TO \"anon\"; DROP TABLE orders"},              # appended statement
    {"type": "rel", "object": "orders", "relkind": "r", "grantee": "anon", "privilege": "SELECT; DROP TABLE orders"},
    {"type": "rel", "object": "orders", "relkind": "r", "grantee": "anon\"; DROP TABLE orders; --", "privilege": "SELECT"},
    {"type": "fn", "object": "f(); DROP TABLE orders; --()", "grantee": "anon", "privilege": "EXECUTE"},
    {"type": "dacl", "role": "app_owner", "schema": "other", "objtype": "r", "grantee": "anon", "privilege": "SELECT"},
    {"type": "sql", "object": "x", "restore": "DROP TABLE orders"},
])
def test_an_edited_manifest_is_refused_before_anything_runs(entry):
    with pytest.raises(pr.ManifestError):
        pr.restore_statements({"changes": [entry]})


def test_identifiers_are_quoted_when_rebuilt():
    [sql] = pr.restore_statements({"changes": [{"type": "rel", "object": 'odd"name', "relkind": "r", "grantee": "anon",
                                                 "privilege": "SELECT", "grantable": False}]})
    assert sql == 'GRANT SELECT ON TABLE public."odd""name" TO "anon"'
