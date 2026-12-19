"""Public online ordering: per-tenant settings + online_orders

Revision ID: 0058a_online_ordering
Revises: 0058_business_menu_images
Create Date: 2026-12-14

Purely additive and reversible.

* businesses: five new columns, all with server defaults, so every existing
  business is unaffected and online ordering is OFF for all of them.
* online_orders: one row per order placed through the public storefront
  (idempotency key, request hash, tracking token). The order itself stays in
  `orders` with source = 'WEB' (orders.source is a plain String, no CHECK, so
  the new value needs no constraint change).

Chain note: this branches from production's head (0058) so it can ship
without the unreleased release/souk-2026 (0059..0100). If that release ships
first, change `down_revision` to the release head before deploying this; the
migration touches nothing the release changes.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0058a_online_ordering"
down_revision = "0058_business_menu_images"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("businesses", sa.Column(
        "online_ordering_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false"),
        comment="Public online ordering storefront on/off (owner/manager)"))
    op.add_column("businesses", sa.Column(
        "online_ordering_paused", sa.Boolean(), nullable=False, server_default=sa.text("false"),
        comment="Temporary pause; the storefront shows the menu but refuses orders"))
    op.add_column("businesses", sa.Column(
        "online_ordering_hours", postgresql.JSONB(astext_type=sa.Text()), nullable=True,
        comment="Same shape as business_hours. NULL = follow business_hours"))
    op.add_column("businesses", sa.Column(
        "online_ordering_payment_methods", postgresql.JSONB(astext_type=sa.Text()), nullable=False,
        server_default=sa.text("'[\"CASH\", \"CARD\"]'::jsonb"),
        comment="Pay-at-collection methods offered online: CASH and/or CARD"))
    op.add_column("businesses", sa.Column(
        "online_ordering_prep_minutes", sa.Integer(), nullable=False, server_default=sa.text("15"),
        comment="Estimated preparation time shown to the customer"))
    op.create_check_constraint(
        "online_ordering_prep_minutes_range", "businesses",
        "online_ordering_prep_minutes BETWEEN 1 AND 240")

    op.create_table(
        "online_orders",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("tracking_token", sa.String(length=64), nullable=False,
                  comment="Bearer capability for the public tracking page; never logged or shown to staff"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="CASCADE",
                                name="fk_online_orders_business_id_businesses"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE",
                                name="fk_online_orders_order_id_orders"),
        sa.PrimaryKeyConstraint("id", name="pk_online_orders"),
        sa.UniqueConstraint("business_id", "idempotency_key", name="uq_online_orders_business_id"),
        sa.UniqueConstraint("order_id", name="uq_online_orders_order_id"),
        sa.UniqueConstraint("tracking_token", name="uq_online_orders_tracking_token"),
    )
    op.create_index("ix_online_orders_business_id", "online_orders", ["business_id"])


def downgrade() -> None:
    op.drop_index("ix_online_orders_business_id", table_name="online_orders")
    op.drop_table("online_orders")
    op.drop_constraint(op.f("ck_businesses_online_ordering_prep_minutes_range"), "businesses", type_="check")
    for col in ("online_ordering_prep_minutes", "online_ordering_payment_methods",
                "online_ordering_hours", "online_ordering_paused", "online_ordering_enabled"):
        op.drop_column("businesses", col)
