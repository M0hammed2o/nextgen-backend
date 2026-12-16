"""
Kitchen ticket rules (feat/kitchen-print-rules, migration 0058e_kitchen_ticket_overrides): nullable
``kitchen_ticket_mode`` overrides on menu categories and menu items. NULL = no override (inherit: item ->
category -> business, resolved by the staff till). Same values as businesses.kitchen_ticket_mode (0058d).

Covers: request validation (422 on anything outside the three values), create/update persistence through the
real route handlers (explicit null clears an override, an omitted key leaves it alone), the read models the till
and the manager use (null when unset, including for stand-ins that predate the column), tenant scoping
(business_id only from the JWT), the model CHECK, and the shape of the migration (chain, lock-safety pattern,
downgrade). The real-Postgres side is tests/integration/test_kitchen_ticket_rules_realdb.py.
"""
import ast
import os
import types
import uuid

import pytest
from pydantic import ValidationError

from backend.app.api.v1 import routes_menu
from backend.app.api.v1.routes_menu import (
    CategoryCreate,
    CategoryResponse,
    CategoryUpdate,
    ItemCreate,
    ItemResponse,
    ItemUpdate,
    create_category,
    create_item,
    list_categories,
    list_items,
    update_category,
    update_item,
)
from backend.app.core.errors import NotFoundError
from backend.app.core.rbac import AuthUser
from shared.models.menu import MenuCategory, MenuItem

MODES = ["CONSOLIDATED", "PER_LINE", "PER_UNIT"]
INVALID = ["per_line", "PER_ORDER", "", "CONSOLIDATED ", "ONE_PER_ITEM"]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATION = os.path.join(ROOT, "shared", "migrations", "versions", "0058e_kitchen_ticket_overrides.py")


def make_user(role="MANAGER", business_id=None) -> AuthUser:
    return AuthUser(user_id=uuid.uuid4(), business_id=business_id or uuid.uuid4(), role=role, token_type="access")


class _Result:
    def __init__(self, one=None, rows=None, scalar=None):
        self._one, self._rows, self._scalar = one, rows or [], scalar

    def scalar_one_or_none(self):
        return self._one

    def scalar(self):
        return self._scalar

    def scalars(self):
        return types.SimpleNamespace(all=lambda: list(self._rows))

    def all(self):
        return list(self._rows)


class FakeDB:
    """Records every statement; answers execute() from a queue of _Result objects."""

    def __init__(self, results=(), business=None):
        self._results = list(results)
        self._business = business
        self.statements = []
        self.added = []
        self.committed = False

    async def execute(self, stmt):
        self.statements.append(stmt)
        return self._results.pop(0) if self._results else _Result()

    async def get(self, model, id_):
        return self._business

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    async def commit(self):
        self.committed = True

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "is_active", None) is None:
            obj.is_active = True
        if getattr(obj, "sort_order", None) is None:
            obj.sort_order = 0


def _params(stmt) -> list:
    return list(stmt.compile().params.values())


def _category(business_id, mode=None) -> MenuCategory:
    return MenuCategory(id=uuid.uuid4(), business_id=business_id, name="Drinks", description=None, sort_order=0,
                        is_active=True, kitchen_ticket_mode=mode)


def _item(business_id, mode=None) -> MenuItem:
    return MenuItem(id=uuid.uuid4(), business_id=business_id, category_id=None, name="Ice cream cone", description=None,
                    price_cents=3000, currency="AED", options_json=None, is_active=True, is_deleted=False, sort_order=0,
                    image_url=None, requires_preparation=True, kitchen_ticket_mode=mode)


# ── 1. request validation: same values as the business field, 422 on anything else ─────────────────────

@pytest.mark.parametrize("schema", [CategoryCreate, ItemCreate])
@pytest.mark.parametrize("mode", MODES + [None])
def test_create_schemas_accept_each_mode_and_null(schema, mode):
    extra = {"price_cents": 100} if schema is ItemCreate else {}
    assert schema(name="X", kitchen_ticket_mode=mode, **extra).kitchen_ticket_mode == mode


@pytest.mark.parametrize("schema", [CategoryCreate, ItemCreate, CategoryUpdate, ItemUpdate])
@pytest.mark.parametrize("bad", INVALID)
def test_every_schema_rejects_a_value_outside_the_three_modes(schema, bad):
    extra = {"name": "X", "price_cents": 100} if schema is ItemCreate else {"name": "X"} if schema is CategoryCreate else {}
    with pytest.raises(ValidationError):
        schema(kitchen_ticket_mode=bad, **extra)


@pytest.mark.parametrize("schema", [CategoryCreate, ItemCreate])
def test_create_without_the_field_means_no_override(schema):
    extra = {"price_cents": 100} if schema is ItemCreate else {}
    assert schema(name="X", **extra).kitchen_ticket_mode is None


@pytest.mark.parametrize("schema", [CategoryUpdate, ItemUpdate])
def test_update_distinguishes_explicit_null_from_omitted(schema):
    assert "kitchen_ticket_mode" not in schema().model_dump(exclude_unset=True)
    assert schema(kitchen_ticket_mode=None).model_dump(exclude_unset=True) == {"kitchen_ticket_mode": None}


# ── 2. read models: the till and the manager read the override; absent/unset = null ───────────────────

def test_responses_default_to_null_for_objects_without_the_attribute():
    """A stand-in or row loaded without the column still serialises (additive field, older data)."""
    cat = types.SimpleNamespace(id=uuid.uuid4(), name="Mains", description=None, sort_order=0, is_active=True)
    assert CategoryResponse.model_validate(cat).kitchen_ticket_mode is None
    item = types.SimpleNamespace(id=uuid.uuid4(), category_id=None, name="Burger", description=None, price_cents=1,
                                 currency="ZAR", options_json=None, add_ons=[], is_active=True, sort_order=0,
                                 image_url=None, requires_preparation=True)
    dumped = ItemResponse.model_validate(item).model_dump(mode="json")
    assert dumped["kitchen_ticket_mode"] is None


@pytest.mark.parametrize("mode", MODES + [None])
def test_responses_carry_the_stored_value(mode):
    bid = uuid.uuid4()
    assert CategoryResponse.model_validate(_category(bid, mode)).model_dump(mode="json")["kitchen_ticket_mode"] == mode
    assert ItemResponse.model_validate(_item(bid, mode)).model_dump(mode="json")["kitchen_ticket_mode"] == mode


async def test_list_categories_and_items_serve_the_override_to_staff_scoped_by_jwt_business():
    staff = make_user(role="STAFF")
    cats = [_category(staff.business_id, "PER_UNIT"), _category(staff.business_id, None)]
    db = FakeDB([_Result(rows=cats)])
    out = await list_categories(user=staff, db=db)
    assert [c.kitchen_ticket_mode for c in out] == ["PER_UNIT", None]
    assert staff.business_id in _params(db.statements[0])

    items = [_item(staff.business_id, "CONSOLIDATED"), _item(staff.business_id, None)]
    db = FakeDB([_Result(rows=items)])
    out = await list_items(category_id=None, include_inactive=False, user=staff, db=db)
    assert [i.kitchen_ticket_mode for i in out] == ["CONSOLIDATED", None]
    assert staff.business_id in _params(db.statements[0])


# ── 3. categories: create / update through the handlers ───────────────────────────────────────────────

@pytest.mark.parametrize("mode", MODES)
async def test_create_category_persists_the_override_under_the_jwt_business(mode):
    user = make_user()
    db = FakeDB()
    out = await create_category(body=CategoryCreate(name="Drinks", kitchen_ticket_mode=mode), user=user, db=db)
    assert out.kitchen_ticket_mode == mode
    (row,) = db.added
    assert row.kitchen_ticket_mode == mode and row.business_id == user.business_id and db.committed


async def test_create_category_without_override_stores_null():
    db = FakeDB()
    out = await create_category(body=CategoryCreate(name="Mains"), user=make_user(), db=db)
    assert out.kitchen_ticket_mode is None and db.added[0].kitchen_ticket_mode is None


async def test_update_category_sets_clears_and_leaves_the_override():
    user = make_user()
    cat = _category(user.business_id, None)

    out = await update_category(category_id=cat.id, body=CategoryUpdate(kitchen_ticket_mode="PER_UNIT"),
                                user=user, db=FakeDB([_Result(one=cat)]))
    assert out.kitchen_ticket_mode == "PER_UNIT" and cat.kitchen_ticket_mode == "PER_UNIT"

    # renaming only (key omitted) keeps the override
    out = await update_category(category_id=cat.id, body=CategoryUpdate(name="Cold drinks"), user=user,
                                db=FakeDB([_Result(one=cat)]))
    assert out.kitchen_ticket_mode == "PER_UNIT" and out.name == "Cold drinks"

    # explicit null = "Use business default": the override is removed
    out = await update_category(category_id=cat.id, body=CategoryUpdate(kitchen_ticket_mode=None), user=user,
                                db=FakeDB([_Result(one=cat)]))
    assert out.kitchen_ticket_mode is None and cat.kitchen_ticket_mode is None


async def test_update_category_of_another_business_is_not_found_and_scoped_by_jwt():
    user = make_user()
    db = FakeDB([_Result(one=None)])  # the business_id filter finds nothing for a foreign id
    with pytest.raises(NotFoundError):
        await update_category(category_id=uuid.uuid4(), body=CategoryUpdate(kitchen_ticket_mode="PER_LINE"),
                              user=user, db=db)
    assert user.business_id in _params(db.statements[0])


# ── 4. items: create / update through the handlers ────────────────────────────────────────────────────

class _Biz:
    currency = "AED"
    industry = "EVENT_FOOD"


@pytest.mark.parametrize("mode", MODES)
async def test_create_item_persists_the_override(mode):
    user = make_user()
    db = FakeDB(business=_Biz())
    out = await create_item(body=ItemCreate(name="Cone", price_cents=3000, kitchen_ticket_mode=mode), user=user, db=db)
    (row,) = db.added
    assert out.kitchen_ticket_mode == mode and row.kitchen_ticket_mode == mode and row.business_id == user.business_id


async def test_create_item_without_override_stores_null():
    db = FakeDB(business=_Biz())
    out = await create_item(body=ItemCreate(name="Lemonade", price_cents=1500), user=make_user(), db=db)
    assert out.kitchen_ticket_mode is None and db.added[0].kitchen_ticket_mode is None


async def test_update_item_sets_clears_and_leaves_the_override():
    user = make_user()
    item = _item(user.business_id, None)

    def db():  # update_item: the SELECT, then the has_variants probe
        return FakeDB([_Result(one=item), _Result(scalar=False)])

    out = await update_item(item_id=item.id, body=ItemUpdate(kitchen_ticket_mode="CONSOLIDATED"), user=user, db=db())
    assert out.kitchen_ticket_mode == "CONSOLIDATED"

    out = await update_item(item_id=item.id, body=ItemUpdate(price_cents=3500), user=user, db=db())
    assert out.kitchen_ticket_mode == "CONSOLIDATED" and out.price_cents == 3500

    # explicit null = "Use category default"
    out = await update_item(item_id=item.id, body=ItemUpdate(kitchen_ticket_mode=None), user=user, db=db())
    assert out.kitchen_ticket_mode is None and item.kitchen_ticket_mode is None


async def test_update_item_of_another_business_is_not_found_and_scoped_by_jwt():
    user = make_user()
    db = FakeDB([_Result(one=None)])
    with pytest.raises(NotFoundError):
        await update_item(item_id=uuid.uuid4(), body=ItemUpdate(kitchen_ticket_mode="PER_UNIT"), user=user, db=db)
    assert user.business_id in _params(db.statements[0])


def test_write_routes_stay_owner_or_manager_and_reads_staff():
    """The override is written by OWNER/MANAGER only (like the business field); the till (STAFF) only reads."""
    from fastapi.params import Depends as DependsParam
    import inspect
    from backend.app.core.rbac import require_owner_or_manager, require_staff_or_above

    def dep(fn):
        return inspect.signature(fn).parameters["user"].default.dependency

    assert isinstance(inspect.signature(create_category).parameters["user"].default, DependsParam)
    for fn in (create_category, update_category, create_item, update_item):
        assert dep(fn) is require_owner_or_manager, fn.__name__
    for fn in (list_categories, list_items):
        assert dep(fn) is require_staff_or_above, fn.__name__


# ── 5. model CHECK and migration shape ────────────────────────────────────────────────────────────────

def test_model_check_constraints_match_the_business_one():
    from shared.models.business import Business

    def ck(model):
        (c,) = [c for c in model.__table__.constraints if c.name and str(c.name).endswith("kitchen_ticket_mode_valid")]
        return str(c.name), str(c.sqltext)

    business_sql = ck(Business)[1]
    assert ck(MenuCategory) == ("ck_menu_categories_kitchen_ticket_mode_valid", business_sql)
    assert ck(MenuItem) == ("ck_menu_items_kitchen_ticket_mode_valid", business_sql)
    for model in (MenuCategory, MenuItem):
        col = model.__table__.c.kitchen_ticket_mode
        assert col.nullable and col.default is None and col.server_default is None and col.type.length == 16


def _migration_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("m0058e", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_chains_onto_0058d_and_matches_the_model():
    mod = _migration_module()
    assert mod.revision == "0058e_kitchen_ticket_overrides" and mod.down_revision == "0058d_kitchen_ticket_mode"
    assert mod._TABLES == ("menu_categories", "menu_items")  # categories first: same order as the ORM's selectin load
    assert mod._ck("menu_items") == "ck_menu_items_kitchen_ticket_mode_valid"
    assert mod._CONDITION == str(next(c for c in MenuItem.__table__.constraints
                                      if str(c.name) == "ck_menu_items_kitchen_ticket_mode_valid").sqltext)


def test_migration_is_expand_only_with_a_real_downgrade():
    src = open(MIGRATION, encoding="utf-8").read()
    tree = ast.parse(src)
    fns = {n.name: ast.get_source_segment(src, n) for n in tree.body if isinstance(n, ast.FunctionDef)}
    up, down = fns["upgrade"], fns["downgrade"]
    # metadata-only nullable column, guarded for re-runs; CHECK NOT VALID then VALIDATE outside the transaction
    assert "ADD COLUMN IF NOT EXISTS kitchen_ticket_mode VARCHAR(16)" in up and "NOT NULL" not in up
    assert "DEFAULT" not in up
    assert "NOT VALID" in up and "VALIDATE CONSTRAINT" in up
    assert "CREATE INDEX" not in src and "op.create_index" not in src and "UPDATE " not in up
    # downgrade removes both constraints and both columns, re-run safe
    assert "DROP CONSTRAINT IF EXISTS" in down and "DROP COLUMN IF EXISTS kitchen_ticket_mode" in down
    assert "for table in _TABLES" in down


    assert routes_menu.KitchenTicketMode.__args__ == tuple(MODES)
