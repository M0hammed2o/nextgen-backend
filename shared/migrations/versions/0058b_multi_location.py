"""Multi-location online ordering + verified custom domains

Revision ID: 0058b_multi_location
Revises: 0058a_online_ordering
Create Date: 2026-12-16

EXPAND-ONLY (additive, every new column nullable or server-defaulted), so the
code at 0058a and the rollback bridge build keep running on a DB at 0058b:

* business_locations: places of one business (slug unique per business).
* business_domains: hostname -> business, only verified rows resolve.
* orders.location_id: nullable FK (ON DELETE SET NULL), NULL for every
  existing and every non-online order.

orders.location_id belongs to the same business: enforced by the application
(validate_location filters on the JWT business). A composite FK is not added:
it needs a new unique key on business_locations plus a validated constraint
on the large orders table; recorded as accepted risk in DATABASE.md.

Rollback note: the bridge build (release/online-ordering-bridge) must carry a
byte-identical copy of THIS file as well as 0058a, otherwise `alembic upgrade
head` in start.sh fails with "Can't locate revision" on a DB at 0058b.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0058b_multi_location"
down_revision = "0058a_online_ordering"
branch_labels = None
depends_on = None


def _ts():
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "business_locations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slug", sa.String(length=48), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("address_label", sa.String(length=200), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("online_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("online_paused", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("hours", postgresql.JSONB(astext_type=sa.Text()), nullable=True,
                  comment="Same shape as business_hours. NULL = follow the business's online hours"),
        sa.Column("prep_minutes", sa.Integer(), nullable=True,
                  comment="NULL = follow businesses.online_ordering_prep_minutes"),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
        *_ts(),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="CASCADE",
                                name="fk_business_locations_business_id_businesses"),
        sa.PrimaryKeyConstraint("id", name="pk_business_locations"),
        sa.UniqueConstraint("business_id", "slug", name="uq_business_locations_business_id"),
        sa.CheckConstraint("prep_minutes IS NULL OR prep_minutes BETWEEN 1 AND 240",
                           name="prep_minutes_range"),
    )
    op.create_index("ix_business_locations_business_id", "business_locations", ["business_id"])

    op.create_table(
        "business_domains",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("hostname", sa.String(length=253), nullable=False,
                  comment="Lower-case, no scheme/port/trailing dot"),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        *_ts(),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="CASCADE",
                                name="fk_business_domains_business_id_businesses"),
        sa.PrimaryKeyConstraint("id", name="pk_business_domains"),
        sa.UniqueConstraint("hostname", name="uq_business_domains_hostname"),
        sa.CheckConstraint("hostname = lower(hostname)", name="hostname_lower"),
    )
    op.create_index("ix_business_domains_business_id", "business_domains", ["business_id"])

    op.add_column("orders", sa.Column(
        "location_id", postgresql.UUID(as_uuid=True), nullable=True,
        comment="Location the order was placed for (online orders); NULL = business-level"))
    op.create_foreign_key("fk_orders_location_id_business_locations", "orders", "business_locations",
                          ["location_id"], ["id"], ondelete="SET NULL")
    # orders is the biggest table: build the index CONCURRENTLY (no write lock)
    # outside the migration transaction. IF NOT EXISTS makes a re-run after a
    # partial failure safe (a failed CONCURRENTLY build leaves an INVALID
    # index: drop it by hand before re-running).
    with op.get_context().autocommit_block():
        op.create_index("ix_orders_location_id", "orders", ["location_id"],
                        postgresql_concurrently=True, if_not_exists=True)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index("ix_orders_location_id", table_name="orders",
                      postgresql_concurrently=True, if_exists=True)
    op.drop_constraint("fk_orders_location_id_business_locations", "orders", type_="foreignkey")
    op.drop_column("orders", "location_id")
    op.drop_index("ix_business_domains_business_id", table_name="business_domains")
    op.drop_table("business_domains")
    op.drop_index("ix_business_locations_business_id", table_name="business_locations")
    op.drop_table("business_locations")
