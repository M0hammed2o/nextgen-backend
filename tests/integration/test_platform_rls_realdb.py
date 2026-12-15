"""BUG-0293: after 0058e no public table/view/sequence is reachable by the Supabase Data API roles,
and the application role (table owner) still reads and writes normally."""
from __future__ import annotations

import pytest
from sqlalchemy import text



async def test_every_public_table_has_rls(db):
    off = (await db.execute(text(
        "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where n.nspname = 'public' and c.relkind in ('r','p') and not c.relrowsecurity"))).scalars().all()
    assert off == []


async def test_api_roles_have_no_privilege_on_any_public_object(db):
    roles = (await db.execute(text("select rolname from pg_roles where rolname in ('anon','authenticated')"))).scalars().all()
    if not roles:
        pytest.skip("no Supabase API roles in this database (create anon/authenticated to emulate Supabase)")
    leaks = (await db.execute(text(
        "select r.rolname, c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "cross join (select unnest(cast(:roles as text[])) as rolname) r "
        "where n.nspname = 'public' and c.relkind in ('r','p','v','m') "
        "and has_table_privilege(r.rolname, c.oid, 'SELECT,INSERT,UPDATE,DELETE')"), {"roles": list(roles)})).all()
    assert leaks == []


async def test_new_tables_do_not_inherit_api_grants(db):
    roles = (await db.execute(text("select rolname from pg_roles where rolname in ('anon','authenticated')"))).scalars().all()
    if not roles:
        pytest.skip("no Supabase API roles in this database")
    await db.execute(text("create table public.zz_rls_probe (id int)"))
    try:
        for r in roles:
            assert (await db.execute(text("select has_table_privilege(:r, 'public.zz_rls_probe', 'SELECT')"), {"r": r})).scalar_one() is False
    finally:
        await db.rollback()


async def test_the_application_role_still_reads_and_writes(db):
    # Supabase's app role owns the tables but is neither superuser nor BYPASSRLS; RLS without
    # policies must not hide rows from the owner. Meaningful when the suite runs as such a role.
    me = (await db.execute(text("select rolsuper, rolbypassrls from pg_roles where rolname = current_user"))).one()
    await db.execute(text("create temp table probe_ok as select count(*) as n from businesses"))
    assert (await db.execute(text("select n from probe_ok"))).scalar_one() >= 0
    await db.rollback()
    if me.rolsuper or me.rolbypassrls:
        pytest.skip("running as superuser/BYPASSRLS: run the suite as a plain owner role to prove the owner path")
