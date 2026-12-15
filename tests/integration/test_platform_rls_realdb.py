"""BUG-0293: shared/platform_rls (owner-run, not a migration). Each test applies it inside the session's
transaction and rolls back, so the database is left as migrations made it. Meaningful as a plain owner role
with the Supabase API roles emulated (see TESTING.md / the ledger)."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from shared import platform_rls as pr


async def _roles(db):
    return (await db.execute(text("select rolname from pg_roles where rolname in ('anon','authenticated')"))).scalars().all()


async def _apply(db):
    await db.execute(text(pr.preflight_sql()))
    await db.execute(text(pr.APPLY_SQL))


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


async def test_rollback_disables_platform_rls_but_keeps_mia_and_contact_tables(db):
    try:
        await _apply(db)
        await db.execute(text(pr.rollback_sql()))
        rows = dict((await db.execute(text(
            "select c.relname, c.relrowsecurity from pg_class c join pg_namespace n on n.oid=c.relnamespace "
            "where n.nspname='public' and c.relname in ('businesses','sales_leads','mia_email_outbox','marketing_enquiries')"))).all())
        assert rows["businesses"] is False
        assert rows["sales_leads"] and rows["mia_email_outbox"] and rows["marketing_enquiries"]
    finally:
        await db.rollback()
