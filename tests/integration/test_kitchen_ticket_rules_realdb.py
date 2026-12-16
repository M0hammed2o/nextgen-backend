"""
Real-Postgres checks for migration 0058e_kitchen_ticket_overrides (menu_categories.kitchen_ticket_mode and
menu_items.kitchen_ticket_mode, nullable overrides of businesses.kitchen_ticket_mode):

* schema: both columns nullable with no default, both CHECKs present and VALIDATED;
* the CHECK rejects anything outside NULL / CONSOLIDATED / PER_LINE / PER_UNIT on both tables;
* a real ``python -m alembic`` downgrade to 0058d, rows inserted while the columns do not exist, then upgrade to
  head: those pre-existing rows read NULL (= exactly the tickets they printed before), and downgrade/upgrade both
  work;
* the menu routes round-trip through real rows (create, list as STAFF, explicit null clears, omitted keeps);
* tenant isolation (business_id only from the JWT);
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from backend.app.api.v1.routes_menu import (
    CategoryCreate, CategoryUpdate, ItemCreate, ItemUpdate,
    create_category, create_item, list_categories, list_items, update_category, update_item,
)
from backend.app.core.errors import NotFoundError
from backend.app.core.rbac import AuthUser
from shared.models.business import Business
from shared.models.menu import MenuCategory, MenuItem
from shared.utils import generate_business_code
from tests.integration._db import dispose_engine
from tests.integration._env import get_test_database_url
from tests.integration.conftest import db  # noqa: F401

pytestmark = pytest.mark.asyncio

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TABLES = ("menu_categories", "menu_items")


def _user(business_id, role="MANAGER") -> AuthUser:
    return AuthUser(user_id=uuid.uuid4(), business_id=business_id, role=role, token_type="access")


async def _mk(db) -> uuid.UUID:  # noqa: F811
    u = uuid.uuid4().hex[:8]
    biz = Business(name=f"KRules {u}", slug=f"krules-{u}", business_code=generate_business_code(),
                   currency="ZAR", timezone="Africa/Johannesburg")
    db.add(biz)
    await db.commit()
    return biz.id


async def _cleanup(db, *ids):  # noqa: F811
    await db.rollback()
    await db.execute(delete(Business).where(Business.id.in_(ids)))  # cascades to categories and items
    await db.commit()


async def _raw_category(db, business_id, mode: str | None = None, *, with_mode_column=True) -> uuid.UUID:  # noqa: F811
    """A genuine SQL INSERT (no ORM, so no Python-side default can fill anything in)."""
    cid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    cols = {"id": cid, "business_id": business_id, "name": "Raw drinks", "sort_order": 0, "is_active": True,
            "created_at": now, "updated_at": now}
    if with_mode_column and mode is not None:
        cols["kitchen_ticket_mode"] = mode
    await db.execute(text(f"INSERT INTO menu_categories ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"), cols)
    await db.commit()
    return cid


async def _raw_item(db, business_id, category_id=None, mode: str | None = None, *, with_mode_column=True) -> uuid.UUID:  # noqa: F811
    iid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    cols = {"id": iid, "business_id": business_id, "category_id": category_id, "name": "Raw lemonade",
            "price_cents": 1500, "currency": "ZAR", "is_active": True, "is_deleted": False, "sort_order": 0,
            "requires_preparation": True, "created_at": now, "updated_at": now}
    if with_mode_column and mode is not None:
        cols["kitchen_ticket_mode"] = mode
    await db.execute(text(f"INSERT INTO menu_items ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"), cols)
    await db.commit()
    return iid


async def _column(db, table):  # noqa: F811
    return (await db.execute(text(
        "SELECT is_nullable, column_default, character_maximum_length FROM information_schema.columns "
        "WHERE table_name=:t AND column_name='kitchen_ticket_mode'"), {"t": table})).one_or_none()


async def _check_validated(db, table):  # noqa: F811
    return (await db.execute(text("SELECT convalidated FROM pg_constraint WHERE conname=:n"),
                             {"n": f"ck_{table}_kitchen_ticket_mode_valid"})).scalar_one_or_none()


def _alembic(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": get_test_database_url()}
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=300)


# ── schema and CHECK ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("table", TABLES)
async def test_schema_nullable_no_default_and_validated_check(db, table):  # noqa: F811
    col = await _column(db, table)
    assert col is not None and col.is_nullable == "YES" and col.column_default is None
    assert col.character_maximum_length == 16
    assert await _check_validated(db, table) is True


async def test_database_rejects_values_outside_the_check_on_both_tables(db):  # noqa: F811
    bid = await _mk(db)
    try:
        cid = await _raw_category(db, bid)
        iid = await _raw_item(db, bid, cid)
        for table, rid in (("menu_categories", cid), ("menu_items", iid)):
            for bad in ("PER_ORDER", "per_unit", ""):
                with pytest.raises(IntegrityError):
                    await db.execute(text(f"UPDATE {table} SET kitchen_ticket_mode=:m WHERE id=:i"), {"m": bad, "i": rid})
                await db.rollback()
            for good in ("CONSOLIDATED", "PER_LINE", "PER_UNIT", None):
                await db.execute(text(f"UPDATE {table} SET kitchen_ticket_mode=:m WHERE id=:i"), {"m": good, "i": rid})
            await db.commit()
        with pytest.raises(IntegrityError):
            await _raw_item(db, bid, mode="ONE_PER_ITEM")
        await db.rollback()
        with pytest.raises(IntegrityError):
            await _raw_category(db, bid, mode="per_line")
        await db.rollback()
    finally:
        await _cleanup(db, bid)


# ── real alembic downgrade / upgrade over pre-existing rows ───────────────────────────────────────────

async def test_alembic_down_then_up_keeps_preexisting_rows_null(db):  # noqa: F811
    """The real migration, not a replay of its DDL: rows that exist before 0058e runs must read NULL after it."""
    current = _alembic("current")
    assert current.returncode == 0, current.stderr[-2000:]
    if "0058e_kitchen_ticket_overrides" not in current.stdout:
        pytest.fail("test database must be at head 0058e_kitchen_ticket_overrides before this test (alembic upgrade head)")
    bid = await _mk(db)
    upgraded = False
    try:
        await db.rollback()
        await db.close()
        await dispose_engine()  # no pooled connection may hold a lock while alembic takes ACCESS EXCLUSIVE
        down = _alembic("downgrade", "0058d_kitchen_ticket_mode")
        assert down.returncode == 0, down.stderr[-2000:]
        for table in TABLES:
            assert await _column(db, table) is None, f"downgrade left {table}.kitchen_ticket_mode"
            assert await _check_validated(db, table) is None
        # rows created while the columns do not exist (an existing tenant's menu before the deploy)
        cid = await _raw_category(db, bid, with_mode_column=False)
        iid = await _raw_item(db, bid, cid, with_mode_column=False)
        await db.rollback()
        await db.close()
        await dispose_engine()
        up = _alembic("upgrade", "head")
        upgraded = up.returncode == 0
        assert upgraded, up.stderr[-2000:]
        for table in TABLES:
            col = await _column(db, table)
            assert col.is_nullable == "YES" and col.column_default is None
            assert await _check_validated(db, table) is True
        assert (await db.execute(text("SELECT kitchen_ticket_mode FROM menu_categories WHERE id=:i"), {"i": cid})).scalar_one() is None
        assert (await db.execute(text("SELECT kitchen_ticket_mode FROM menu_items WHERE id=:i"), {"i": iid})).scalar_one() is None
        # and the till's read of them says "no override"
        cats = await list_categories(user=_user(bid, "STAFF"), db=db)
        items = await list_items(category_id=None, include_inactive=False, user=_user(bid, "STAFF"), db=db)
        assert [c.kitchen_ticket_mode for c in cats] == [None] and [i.kitchen_ticket_mode for i in items] == [None]
        # re-running upgrade at head is a no-op
        again = _alembic("upgrade", "head")
        assert again.returncode == 0, again.stderr[-2000:]
    finally:
        if not upgraded:
            await db.rollback()
            await db.close()
            await dispose_engine()
            _alembic("upgrade", "head")
        await _cleanup(db, bid)


# ── routes through real rows ──────────────────────────────────────────────────────────────────────────

async def test_routes_round_trip_and_the_till_reads_the_overrides(db):  # noqa: F811
    bid = await _mk(db)
    mgr, staff = _user(bid), _user(bid, "STAFF")
    try:
        drinks = await create_category(body=CategoryCreate(name="Drinks", kitchen_ticket_mode="PER_UNIT"), user=mgr, db=db)
        cones = await create_category(body=CategoryCreate(name="Ice cream"), user=mgr, db=db)
        cone = await create_item(body=ItemCreate(name="Cone", price_cents=3000, category_id=cones.id,
                                                 kitchen_ticket_mode="CONSOLIDATED"), user=mgr, db=db)
        tea = await create_item(body=ItemCreate(name="Milk tea", price_cents=2500, category_id=drinks.id), user=mgr, db=db)
        db.expire_all()
        cats = {c.name: c.kitchen_ticket_mode for c in await list_categories(user=staff, db=db)}
        items = {i.name: i.kitchen_ticket_mode for i in await list_items(category_id=None, include_inactive=False, user=staff, db=db)}
        assert cats == {"Drinks": "PER_UNIT", "Ice cream": None}
        assert items == {"Cone": "CONSOLIDATED", "Milk tea": None}

        # omitted key keeps; explicit null clears; a value sets
        await update_category(category_id=drinks.id, body=CategoryUpdate(name="Cold drinks"), user=mgr, db=db)
        await update_item(item_id=cone.id, body=ItemUpdate(price_cents=3200), user=mgr, db=db)
        db.expire_all()
        assert (await db.get(MenuCategory, drinks.id)).kitchen_ticket_mode == "PER_UNIT"
        assert (await db.get(MenuItem, cone.id)).kitchen_ticket_mode == "CONSOLIDATED"
        await update_category(category_id=drinks.id, body=CategoryUpdate(kitchen_ticket_mode=None), user=mgr, db=db)
        await update_item(item_id=cone.id, body=ItemUpdate(kitchen_ticket_mode=None), user=mgr, db=db)
        await update_item(item_id=tea.id, body=ItemUpdate(kitchen_ticket_mode="PER_LINE"), user=mgr, db=db)
        db.expire_all()
        assert (await db.get(MenuCategory, drinks.id)).kitchen_ticket_mode is None
        assert (await db.get(MenuItem, cone.id)).kitchen_ticket_mode is None
        assert (await db.get(MenuItem, tea.id)).kitchen_ticket_mode == "PER_LINE"
        # the business-wide mode is untouched by any of this
        assert (await db.get(Business, bid)).kitchen_ticket_mode is None
    finally:
        await _cleanup(db, bid)


async def test_tenant_isolation_overrides_never_cross_businesses(db):  # noqa: F811
    a, b = await _mk(db), await _mk(db)
    try:
        cat = await create_category(body=CategoryCreate(name="A drinks", kitchen_ticket_mode="PER_UNIT"), user=_user(a), db=db)
        item = await create_item(body=ItemCreate(name="A cone", price_cents=1, kitchen_ticket_mode="CONSOLIDATED"),
                                 user=_user(a), db=db)
        # B's manager cannot read or change A's rows, even knowing their ids
        with pytest.raises(NotFoundError):
            await update_category(category_id=cat.id, body=CategoryUpdate(kitchen_ticket_mode=None), user=_user(b), db=db)
        await db.rollback()
        with pytest.raises(NotFoundError):
            await update_item(item_id=item.id, body=ItemUpdate(kitchen_ticket_mode="PER_LINE"), user=_user(b), db=db)
        await db.rollback()
        assert await list_categories(user=_user(b, "STAFF"), db=db) == []
        assert await list_items(category_id=None, include_inactive=False, user=_user(b, "STAFF"), db=db) == []
        db.expire_all()
        assert (await db.get(MenuCategory, cat.id)).kitchen_ticket_mode == "PER_UNIT"
        assert (await db.get(MenuItem, item.id)).kitchen_ticket_mode == "CONSOLIDATED"
    finally:
        await _cleanup(db, a, b)
