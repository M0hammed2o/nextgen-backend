"""Kitchen ticket mode per business (nullable, no default)

Revision ID: 0058d_kitchen_ticket_mode
Revises: 0058c_multi_location_pos
Create Date: 2026-12-17

EXPAND-ONLY. Re-chained copy of release/souk-2026's ``0096_kitchen_ticket_mode``
(souk-ready/kitchen-tickets b62361c + 2127cd6). Different revision id on purpose, so
that this chain never carries the souk release's 0096/0097 ids (duplicate-head risk).
Mapping: souk 0096_kitchen_ticket_mode -> 0058d_kitchen_ticket_mode (this file).

Adds ``businesses.kitchen_ticket_mode``: NULLABLE, NO server default. NULL = "not
chosen" = legacy behaviour (no automatic kitchen printing). Every existing tenant
gets NULL; no ``print_kitchen_receipt`` value is modified. Metadata-only ADD COLUMN;
the CHECK is added NOT VALID (catalog-only) and then validated. Re-run safe.

Rollback: an old build ignores the column, so a DB at 0058d is readable by the 0058c
build. The bridge build carries a byte-identical copy of this file.
"""
import sqlalchemy as sa
from alembic import op

revision = "0058d_kitchen_ticket_mode"
down_revision = "0058c_multi_location_pos"
branch_labels = None
depends_on = None

_CK = "ck_businesses_kitchen_ticket_mode_valid"
_COND = "kitchen_ticket_mode IS NULL OR kitchen_ticket_mode IN ('CONSOLIDATED', 'PER_LINE', 'PER_UNIT')"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE businesses ADD COLUMN IF NOT EXISTS kitchen_ticket_mode VARCHAR(16)"
    )
    op.execute(
        "COMMENT ON COLUMN businesses.kitchen_ticket_mode IS "
        "'NULL = not chosen (legacy: no automatic kitchen printing); CONSOLIDATED = one slip per order; "
        "PER_LINE = one slip per order line; PER_UNIT = one slip per physical unit'"
    )
    op.execute(f'ALTER TABLE businesses DROP CONSTRAINT IF EXISTS "{_CK}"')
    op.execute(f'ALTER TABLE businesses ADD CONSTRAINT "{_CK}" CHECK ({_COND}) NOT VALID')
    op.execute(f'ALTER TABLE businesses VALIDATE CONSTRAINT "{_CK}"')


def downgrade() -> None:
    op.execute(f'ALTER TABLE businesses DROP CONSTRAINT IF EXISTS "{_CK}"')
    op.execute("ALTER TABLE businesses DROP COLUMN IF EXISTS kitchen_ticket_mode")
