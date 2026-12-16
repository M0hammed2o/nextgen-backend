"""Multi-location POS: per-location stock, registers, cash movements, custom items

Revision ID: 0058c_multi_location_pos
Revises: 0058b_multi_location
Create Date: 2026-12-17

EXPAND-ONLY in the sense that matters for rollback: every new column is
nullable or server-defaulted, and nothing existing is renamed or dropped
except one index that is REPLACED by two narrower ones:

* stock_movements.location_id (nullable FK, SET NULL). NULL = the business's
  default location (lowest sort_order), which is how all existing
  single-location stock maps onto locations without a data migration.
* till_sessions.location_id (nullable FK), register_name (default 'Main'),
  notes, closing_summary (JSONB).
  uq_till_sessions_one_open_per_business is NARROWED (same name, so the
  rollback build still maps a racing double-open to 409) to
    - (business_id) WHERE OPEN AND location_id IS NULL -> the old invariant,
      unchanged, for every tenant without locations and any old build;
  and joined by
    - uq_till_sessions_one_open_per_register: (business_id, location_id,
      register_name) WHERE OPEN AND location_id IS NOT NULL.
* till_cash_movements: cash in/out and audited manual drawer openings.
* orders.refund_till_session_id: which drawer a cash refund left from.
* order_items.is_custom / custom_description / custom_created_by_user_id.
* businesses.pos_custom_items_enabled (default false: existing tenants unchanged).
* business_locations.printer_profile (JSONB, stored only) / qr_asset_url.

Rollback note: the bridge build must carry a byte-identical copy of THIS file
(and 0058a, 0058b). The old code keeps working on a DB at 0058c as long as a
multi-location tenant does not have two registers open at once (old code
looks for one OPEN session per business).
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0058c_multi_location_pos"
down_revision = "0058b_multi_location"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stock_movements", sa.Column(
        "location_id", postgresql.UUID(as_uuid=True), nullable=True,
        comment="NULL = the business's default location"))
    op.create_foreign_key(
        "fk_stock_movements_location_id_business_locations", "stock_movements",
        "business_locations", ["location_id"], ["id"], ondelete="SET NULL")
    # stock_movements is append-only and large: build CONCURRENTLY (no write
    # lock) outside the migration transaction; re-runnable via IF NOT EXISTS.
    with op.get_context().autocommit_block():
        op.create_index("ix_stock_movements_business_location_ingredient", "stock_movements",
                        ["business_id", "location_id", "ingredient_id"],
                        postgresql_concurrently=True, if_not_exists=True)

    op.add_column("till_sessions", sa.Column("location_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("till_sessions", sa.Column(
        "register_name", sa.String(length=64), nullable=False, server_default=sa.text("'Main'")))
    op.add_column("till_sessions", sa.Column("notes", sa.Text(), nullable=True))
    op.add_column("till_sessions", sa.Column(
        "closing_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.create_foreign_key(
        "fk_till_sessions_location_id_business_locations", "till_sessions",
        "business_locations", ["location_id"], ["id"], ondelete="SET NULL")
    op.execute("DROP INDEX IF EXISTS uq_till_sessions_one_open_per_business")
    op.execute("""
        CREATE UNIQUE INDEX uq_till_sessions_one_open_per_business
            ON till_sessions (business_id)
            WHERE status = 'OPEN' AND location_id IS NULL
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_till_sessions_one_open_per_register
            ON till_sessions (business_id, location_id, register_name)
            WHERE status = 'OPEN' AND location_id IS NOT NULL
    """)

    op.create_table(
        "till_cash_movements",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("till_session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("location_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="CASCADE",
                                name="fk_till_cash_movements_business_id_businesses"),
        sa.ForeignKeyConstraint(["till_session_id"], ["till_sessions.id"], ondelete="RESTRICT",
                                name="fk_till_cash_movements_till_session_id_till_sessions"),
        sa.ForeignKeyConstraint(["location_id"], ["business_locations.id"], ondelete="SET NULL",
                                name="fk_till_cash_movements_location_id_business_locations"),
        sa.PrimaryKeyConstraint("id", name="pk_till_cash_movements"),
        sa.CheckConstraint("kind IN ('CASH_IN','CASH_OUT','DRAWER_OPEN')", name="ck_till_cash_movements_kind"),
        sa.CheckConstraint(
            "(kind = 'DRAWER_OPEN' AND amount_cents = 0) OR (kind <> 'DRAWER_OPEN' AND amount_cents > 0)",
            name="ck_till_cash_movements_amount"),
        sa.UniqueConstraint("business_id", "idempotency_key",
                            name="uq_till_cash_movements_business_id_idempotency_key"),
    )
    op.create_index("ix_till_cash_movements_till_session_id", "till_cash_movements", ["till_session_id"])

    op.add_column("orders", sa.Column(
        "refund_till_session_id", postgresql.UUID(as_uuid=True), nullable=True,
        comment="Till session the cash refund was paid out of (not FK-enforced)"))

    op.add_column("order_items", sa.Column(
        "is_custom", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("order_items", sa.Column("custom_description", sa.Text(), nullable=True))
    op.add_column("order_items", sa.Column(
        "custom_created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True))

    op.add_column("businesses", sa.Column(
        "pos_custom_items_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")))

    op.add_column("business_locations", sa.Column(
        "printer_profile", postgresql.JSONB(astext_type=sa.Text()), nullable=True,
        comment="Stored only; consumed by the printing module"))
    op.add_column("business_locations", sa.Column("qr_asset_url", sa.String(length=500), nullable=True))


def downgrade() -> None:
    op.drop_column("business_locations", "qr_asset_url")
    op.drop_column("business_locations", "printer_profile")
    op.drop_column("businesses", "pos_custom_items_enabled")
    op.drop_column("order_items", "custom_created_by_user_id")
    op.drop_column("order_items", "custom_description")
    op.drop_column("order_items", "is_custom")
    op.drop_column("orders", "refund_till_session_id")
    op.drop_index("ix_till_cash_movements_till_session_id", table_name="till_cash_movements")
    op.drop_table("till_cash_movements")

    conn = op.get_bind()
    dup = conn.execute(sa.text(
        "SELECT business_id FROM till_sessions WHERE status = 'OPEN' "
        "GROUP BY business_id HAVING count(*) > 1")).fetchall()
    if dup:
        raise RuntimeError(
            "Cannot restore uq_till_sessions_one_open_per_business: close the extra OPEN "
            f"registers first (businesses: {[str(r[0]) for r in dup]})")
    op.execute("DROP INDEX IF EXISTS uq_till_sessions_one_open_per_register")
    op.execute("DROP INDEX IF EXISTS uq_till_sessions_one_open_per_business")
    op.execute("""
        CREATE UNIQUE INDEX uq_till_sessions_one_open_per_business
            ON till_sessions (business_id)
            WHERE status = 'OPEN'
    """)
    op.drop_constraint("fk_till_sessions_location_id_business_locations", "till_sessions", type_="foreignkey")
    op.drop_column("till_sessions", "closing_summary")
    op.drop_column("till_sessions", "notes")
    op.drop_column("till_sessions", "register_name")
    op.drop_column("till_sessions", "location_id")

    with op.get_context().autocommit_block():
        op.drop_index("ix_stock_movements_business_location_ingredient", table_name="stock_movements",
                      postgresql_concurrently=True, if_exists=True)
    op.drop_constraint("fk_stock_movements_location_id_business_locations", "stock_movements", type_="foreignkey")
    op.drop_column("stock_movements", "location_id")
