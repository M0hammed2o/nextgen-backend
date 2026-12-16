"""
Real-Postgres checks for migration 0058d_kitchen_ticket_mode: nullable column with no default, the validated CHECK, and the
settings routes round-tripping through a real Business row. (Upgrade/downgrade/re-upgrade itself is exercised
with `python -m alembic` against the test DB; see docs/KITCHEN_TICKET_BACKEND.md.)
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError

from backend.app.api.v1.routes_business import BusinessSettingsUpdate, get_business_settings, update_business_settings
from backend.app.api.v1.routes_pos import get_pos_settings
from backend.app.core.rbac import AuthUser
from shared.models.business import Business
from shared.utils import generate_business_code
from tests.integration.conftest import db  # noqa: F401

pytestmark = pytest.mark.asyncio


def _user(business_id, role="OWNER") -> AuthUser:
    return AuthUser(user_id=uuid.uuid4(), business_id=business_id, role=role, token_type="access")


async def _mk(db) -> uuid.UUID:  # noqa: F811
    u = uuid.uuid4().hex[:8]
    biz = Business(name=f"Kitchen {u}", slug=f"kitchen-{u}", business_code=generate_business_code(),
                   currency="ZAR", timezone="Africa/Johannesburg")
    db.add(biz)
    await db.commit()
    return biz.id


async def _cleanup(db, *ids):  # noqa: F811
    await db.rollback()
    await db.execute(delete(Business).where(Business.id.in_(ids)))
    await db.commit()


async def _raw_insert(db, *, print_kitchen_receipt: bool | None = None, mode: str | None = None) -> uuid.UUID:  # noqa: F811
    """A genuine SQL INSERT that never goes through the ORM, so no Python-side default can fill the column."""
    u = uuid.uuid4().hex[:8]
    bid = uuid.uuid4()
    cols = {"id": bid, "name": f"Raw {u}", "slug": f"raw-{u}", "business_code": generate_business_code(),
            # the other NOT NULL columns that only have Python-side ORM defaults (no server default)
            "is_active": True, "timezone": "Africa/Johannesburg", "order_in_only": False, "delivery_enabled": False,
            "delivery_fee_cents": 0, "currency": "ZAR", "plan": "STARTER", "billing_status": "TRIAL",
            "daily_message_limit": 800, "daily_llm_call_limit": 400, "daily_order_limit": 200,
            "order_number_sequence": 0, "require_customer_name": False, "require_phone_number": True,
            "require_delivery_address": True, "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc)}
    if print_kitchen_receipt is not None:
        cols["print_kitchen_receipt"] = print_kitchen_receipt
    if mode is not None:
        cols["kitchen_ticket_mode"] = mode
    names = ", ".join(cols)
    params = ", ".join(f":{c}" for c in cols)
    await db.execute(text(f"INSERT INTO businesses ({names}) VALUES ({params})"), cols)
    await db.commit()
    return bid


async def test_schema_has_nullable_column_no_default_and_validated_check(db):  # noqa: F811
    col = (await db.execute(text(
        "SELECT is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name='businesses' AND column_name='kitchen_ticket_mode'"))).one()
    assert col.is_nullable == "YES" and col.column_default is None
    ck = (await db.execute(text(
        "SELECT convalidated FROM pg_constraint WHERE conname='ck_businesses_kitchen_ticket_mode_valid'"))).one()
    assert ck.convalidated is True


async def test_raw_insert_without_the_column_gets_null_and_keeps_print_kitchen_receipt(db):  # noqa: F811
    on, off = await _raw_insert(db, print_kitchen_receipt=True), await _raw_insert(db)
    try:
        rows = {r.id: r for r in (await db.execute(text(
            "SELECT id, kitchen_ticket_mode, print_kitchen_receipt FROM businesses WHERE id IN (:a, :b)"),
            {"a": on, "b": off})).all()}
        assert rows[on].kitchen_ticket_mode is None and rows[on].print_kitchen_receipt is True
        assert rows[off].kitchen_ticket_mode is None and rows[off].print_kitchen_receipt is False
        assert (await get_business_settings(user=_user(on), db=db)).kitchen_ticket_mode is None
        assert (await get_pos_settings(user=_user(on, "STAFF"), db=db)).kitchen_ticket_mode is None
    finally:
        await _cleanup(db, on, off)


async def test_adding_the_column_to_preexisting_rows_gives_null_and_leaves_print_kitchen_receipt(db):  # noqa: F811
    """Replays the migration's DDL (nullable column, no default, NOT VALID then VALIDATE CHECK) over rows that
    existed before the column did, inside one transaction that is rolled back (Postgres DDL is transactional).
    The real alembic upgrade over pre-existing rows is recorded in docs/KITCHEN_TICKET_BACKEND.md."""
    on, off = await _raw_insert(db, print_kitchen_receipt=True), await _raw_insert(db)
    try:
        await db.execute(text("ALTER TABLE businesses DROP CONSTRAINT ck_businesses_kitchen_ticket_mode_valid"))
        await db.execute(text("ALTER TABLE businesses DROP COLUMN kitchen_ticket_mode"))
        await db.execute(text("ALTER TABLE businesses ADD COLUMN kitchen_ticket_mode VARCHAR(16)"))
        await db.execute(text(
            "ALTER TABLE businesses ADD CONSTRAINT ck_businesses_kitchen_ticket_mode_valid CHECK "
            "(kitchen_ticket_mode IS NULL OR kitchen_ticket_mode IN ('CONSOLIDATED', 'PER_LINE', 'PER_UNIT')) NOT VALID"))
        await db.execute(text("ALTER TABLE businesses VALIDATE CONSTRAINT ck_businesses_kitchen_ticket_mode_valid"))
        rows = {r.id: r for r in (await db.execute(text(
            "SELECT id, kitchen_ticket_mode, print_kitchen_receipt FROM businesses WHERE id IN (:a, :b)"),
            {"a": on, "b": off})).all()}
        assert rows[on].kitchen_ticket_mode is None and rows[on].print_kitchen_receipt is True
        assert rows[off].kitchen_ticket_mode is None and rows[off].print_kitchen_receipt is False
    finally:
        await db.rollback()  # undoes the DDL, restoring the real column and constraint
        await _cleanup(db, on, off)


@pytest.mark.parametrize("mode", ["PER_LINE", "PER_UNIT", "CONSOLIDATED"])
async def test_put_persists_and_till_reads_it_back(db, mode):  # noqa: F811
    bid = await _mk(db)
    try:
        await update_business_settings(body=BusinessSettingsUpdate(kitchen_ticket_mode=mode), user=_user(bid, "MANAGER"), db=db)
        db.expire_all()
        assert (await get_pos_settings(user=_user(bid, "STAFF"), db=db)).kitchen_ticket_mode == mode
    finally:
        await _cleanup(db, bid)


async def test_tenant_isolation_one_business_mode_does_not_leak(db):  # noqa: F811
    a, b = await _mk(db), await _mk(db)
    try:
        await update_business_settings(body=BusinessSettingsUpdate(kitchen_ticket_mode="PER_UNIT"), user=_user(a), db=db)
        db.expire_all()
        assert (await get_pos_settings(user=_user(b, "STAFF"), db=db)).kitchen_ticket_mode is None
    finally:
        await _cleanup(db, a, b)


async def test_database_rejects_a_value_outside_the_check(db):  # noqa: F811
    bid = await _mk(db)
    try:
        with pytest.raises(IntegrityError):
            await db.execute(text("UPDATE businesses SET kitchen_ticket_mode='PER_ORDER' WHERE id=:i"), {"i": bid})
        await db.rollback()
        with pytest.raises(IntegrityError):
            await _raw_insert(db, mode="per_line")
        await db.rollback()
        # NULL and each valid value are accepted
        await db.execute(text("UPDATE businesses SET kitchen_ticket_mode='PER_UNIT' WHERE id=:i"), {"i": bid})
        await db.execute(text("UPDATE businesses SET kitchen_ticket_mode=NULL WHERE id=:i"), {"i": bid})
    finally:
        await _cleanup(db, bid)
