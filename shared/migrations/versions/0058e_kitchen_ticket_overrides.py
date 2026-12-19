"""Kitchen ticket rules: per-category and per-item kitchen_ticket_mode overrides

Revision ID: 0058e_kitchen_ticket_overrides
Revises: 0058d_kitchen_ticket_mode
Create Date: 2026-12-17

EXPAND-ONLY. Re-chained copy of release/souk-2026's ``0097_kitchen_ticket_rules``
(souk-ready/kitchen-print-rules 24f9c5f).
Mapping: souk 0097_kitchen_ticket_rules -> 0058e_kitchen_ticket_overrides (this file).

Adds ``menu_categories.kitchen_ticket_mode`` and ``menu_items.kitchen_ticket_mode``:
NULLABLE, no default; NULL = no override (item -> category -> business). Every existing
row gets NULL, so existing tenants print exactly as before. Metadata-only ADD COLUMN;
each CHECK is added NOT VALID then validated. Categories before items in both
directions. Re-run safe.

Rollback: old builds ignore the columns. The bridge build carries a byte-identical copy.
"""
from alembic import op

revision = "0058e_kitchen_ticket_overrides"
down_revision = "0058d_kitchen_ticket_mode"
branch_labels = None
depends_on = None

_CONDITION = "kitchen_ticket_mode IS NULL OR kitchen_ticket_mode IN ('CONSOLIDATED', 'PER_LINE', 'PER_UNIT')"
_TABLES = ("menu_categories", "menu_items")


def _ck(table: str) -> str:
    return f"ck_{table}_kitchen_ticket_mode_valid"


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS kitchen_ticket_mode VARCHAR(16)")
        op.execute(
            f"COMMENT ON COLUMN {table}.kitchen_ticket_mode IS "
            "'NULL = no override (inherit: item -> category -> business); CONSOLIDATED = on the order''s one "
            "combined ticket; PER_LINE = one ticket per identical product+modifier line; PER_UNIT = one ticket "
            "per physical unit'"
        )
        op.execute(f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{_ck(table)}"')
        op.execute(f'ALTER TABLE {table} ADD CONSTRAINT "{_ck(table)}" CHECK ({_CONDITION}) NOT VALID')
    for table in _TABLES:
        op.execute(f'ALTER TABLE {table} VALIDATE CONSTRAINT "{_ck(table)}"')


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{_ck(table)}"')
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS kitchen_ticket_mode")
