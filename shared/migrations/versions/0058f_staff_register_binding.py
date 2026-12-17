"""Staff register binding (till_session_operators) and per-business STAFF cash-out limit

Revision ID: 0058f_staff_register_binding
Revises: 0058e_kitchen_ticket_overrides
Create Date: 2026-12-17

EXPAND-ONLY. Old builds never read or write either object.

* ``till_session_operators``: which staff user has explicitly JOINED an open
  register (a shared register at a souk stall). A STAFF user is authorised for
  the locations of the OPEN registers they opened plus those they currently
  joined (``left_at IS NULL``). Rows are never deleted by the app; leaving or
  closing sets ``left_at``. One ACTIVE row per (session, user) via a partial
  unique index. ``location_id`` is denormalised from the session for the audit
  trail and a cheap binding lookup.
* ``businesses.staff_cash_out_limit_cents``: NULL = no limit (the default, and
  today's behaviour). When set, a STAFF CASH_OUT above it is refused (422);
  OWNER/MANAGER are never limited.

Rollback: ``downgrade`` drops both (the join history is lost; the audit_events
rows ``pos.till.joined`` / ``pos.till.left`` remain).
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0058f_staff_register_binding"
down_revision = "0058e_kitchen_ticket_overrides"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE businesses ADD COLUMN IF NOT EXISTS staff_cash_out_limit_cents INTEGER")
    op.execute(
        "COMMENT ON COLUMN businesses.staff_cash_out_limit_cents IS "
        "'NULL = no limit. Max single CASH_OUT a STAFF user may record on a register; owner/manager unlimited'"
    )
    op.execute('ALTER TABLE businesses DROP CONSTRAINT IF EXISTS "ck_businesses_staff_cash_out_limit_nonneg"')
    op.execute(
        'ALTER TABLE businesses ADD CONSTRAINT "ck_businesses_staff_cash_out_limit_nonneg" '
        "CHECK (staff_cash_out_limit_cents IS NULL OR staff_cash_out_limit_cents >= 0) NOT VALID"
    )
    op.execute('ALTER TABLE businesses VALIDATE CONSTRAINT "ck_businesses_staff_cash_out_limit_nonneg"')

    op.create_table(
        "till_session_operators",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("business_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("till_session_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("till_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("location_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("left_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    op.create_index("ix_till_session_operators_business_user_active", "till_session_operators",
                    ["business_id", "user_id"], postgresql_where=sa.text("left_at IS NULL"),
                    if_not_exists=True)
    op.create_index("ix_till_session_operators_till_session_id", "till_session_operators",
                    ["till_session_id"], if_not_exists=True)
    op.create_index("uq_till_session_operators_one_active", "till_session_operators",
                    ["till_session_id", "user_id"], unique=True,
                    postgresql_where=sa.text("left_at IS NULL"), if_not_exists=True)


def downgrade() -> None:
    op.drop_table("till_session_operators")
    op.execute('ALTER TABLE businesses DROP CONSTRAINT IF EXISTS "ck_businesses_staff_cash_out_limit_nonneg"')
    op.execute("ALTER TABLE businesses DROP COLUMN IF EXISTS staff_cash_out_limit_cents")
