"""Online payments for the public storefront, refund ledger, support contact

Revision ID: 0058g_online_payments
Revises: 0058f_staff_register_binding
Create Date: 2026-12-17

EXPAND-ONLY. Old builds never read or write any of these objects.

* ``businesses``: online_payment_enabled (default false), online_payment_provider,
  online_payment_credentials_verified (default false), online_payment_expiry_minutes
  (default 15, 5..120), provider_refunds_enabled (default TRUE = today's behaviour for
  every other client), support_phone / support_whatsapp / support_email.
* ``business_locations``: nullable per-location override of online_payment_enabled /
  online_payment_provider, and support_phone / support_whatsapp / support_email.
* ``online_payments``: one payment session per online-paid order (no card data).
* ``online_payment_events``: webhook/poll idempotency ledger, unique (provider, event_id).
* ``order_refunds``: refund ledger (provider refunds with an in-flight guard + idempotency
  key, and accounting-only external refunds).

Release SQL for Ai-CHA (see RELEASE_CHECKPOINT_FRIDAY.md): online payment stays OFF and
``provider_refunds_enabled = false``.

Rollback: ``downgrade`` drops the three tables and the added columns (payment sessions,
the event ledger and the refund ledger are lost; audit_events remain).
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0058g_online_payments"
down_revision = "0058f_staff_register_binding"
branch_labels = None
depends_on = None

_BIZ = (
    "online_payment_enabled BOOLEAN NOT NULL DEFAULT false",
    "online_payment_provider VARCHAR(32)",
    "online_payment_credentials_verified BOOLEAN NOT NULL DEFAULT false",
    "online_payment_expiry_minutes INTEGER NOT NULL DEFAULT 15",
    "provider_refunds_enabled BOOLEAN NOT NULL DEFAULT true",
    "support_phone VARCHAR(32)",
    "support_whatsapp VARCHAR(32)",
    "support_email VARCHAR(255)",
)
_LOC = (
    "online_payment_enabled BOOLEAN",
    "online_payment_provider VARCHAR(32)",
    "support_phone VARCHAR(32)",
    "support_whatsapp VARCHAR(32)",
    "support_email VARCHAR(255)",
)


def upgrade() -> None:
    for col in _BIZ:
        op.execute(f"ALTER TABLE businesses ADD COLUMN IF NOT EXISTS {col}")
    op.execute('ALTER TABLE businesses DROP CONSTRAINT IF EXISTS "ck_businesses_online_payment_expiry_range"')
    op.execute(
        'ALTER TABLE businesses ADD CONSTRAINT "ck_businesses_online_payment_expiry_range" '
        "CHECK (online_payment_expiry_minutes BETWEEN 5 AND 120) NOT VALID"
    )
    op.execute('ALTER TABLE businesses VALIDATE CONSTRAINT "ck_businesses_online_payment_expiry_range"')
    for col in _LOC:
        op.execute(f"ALTER TABLE business_locations ADD COLUMN IF NOT EXISTS {col}")

    op.create_table(
        "online_payments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("business_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("location_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("reference", sa.String(64), nullable=False),
        sa.Column("provider_session_id", sa.String(255), nullable=True),
        sa.Column("provider_reference", sa.String(255), nullable=True),
        sa.Column("provider_status", sa.String(32), nullable=True),
        sa.Column("amount_cents", sa.Integer, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="ZAR"),
        sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("flag_reason", sa.String(48), nullable=True),
        sa.Column("return_origin", sa.String(255), nullable=False),
        sa.Column("redirect_url", sa.String(1024), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("status IN ('PENDING','PAID','FAILED','CANCELLED','EXPIRED')",
                           name="ck_online_payments_status_valid"),
        sa.CheckConstraint("amount_cents >= 0", name="ck_online_payments_amount_nonneg"),
        sa.UniqueConstraint("order_id", name="uq_online_payments_order_id"),
        sa.UniqueConstraint("reference", name="uq_online_payments_reference"),
        if_not_exists=True,
    )
    op.create_index("ix_online_payments_business_id", "online_payments", ["business_id"], if_not_exists=True)
    op.create_index("ix_online_payments_business_created", "online_payments", ["business_id", "created_at"],
                    if_not_exists=True)
    op.create_index("ix_online_payments_pending_expiry", "online_payments", ["expires_at"],
                    postgresql_where=sa.text("status = 'PENDING'"), if_not_exists=True)

    op.create_table(
        "online_payment_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("event_id", sa.String(128), nullable=False),
        sa.Column("business_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("businesses.id", ondelete="CASCADE"), nullable=True),
        sa.Column("payment_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("online_payments.id", ondelete="CASCADE"), nullable=True),
        sa.Column("source", sa.String(16), nullable=False, server_default="WEBHOOK"),
        sa.Column("outcome", sa.String(48), nullable=False),
        sa.Column("amount_cents", sa.Integer, nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("provider", "event_id", name="uq_online_payment_events_provider_event"),
        if_not_exists=True,
    )
    op.create_index("ix_online_payment_events_business_id", "online_payment_events", ["business_id"],
                    if_not_exists=True)
    op.create_index("ix_online_payment_events_payment_id", "online_payment_events", ["payment_id"],
                    if_not_exists=True)

    op.create_table(
        "order_refunds",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("business_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("location_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("business_locations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("amount_cents", sa.Integer, nullable=False),
        sa.Column("reason", sa.String(255), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("method", sa.String(8), nullable=True),
        sa.Column("external_reference", sa.String(255), nullable=True),
        sa.Column("till_session_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("till_sessions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("provider", sa.String(32), nullable=True),
        sa.Column("provider_reference", sa.String(255), nullable=True),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("business_id", "idempotency_key", name="uq_order_refunds_business_id_idempotency_key"),
        sa.CheckConstraint("amount_cents > 0", name="ck_order_refunds_amount_positive"),
        sa.CheckConstraint("kind IN ('PROVIDER','EXTERNAL')", name="ck_order_refunds_kind_valid"),
        sa.CheckConstraint("status IN ('IN_FLIGHT','COMPLETED','PENDING','FAILED','MANUAL_REQUIRED')",
                           name="ck_order_refunds_status_valid"),
        sa.CheckConstraint("method IS NULL OR method IN ('CASH','CARD','EFT','OTHER')",
                           name="ck_order_refunds_method_valid"),
        if_not_exists=True,
    )
    op.create_index("ix_order_refunds_order", "order_refunds", ["business_id", "order_id"], if_not_exists=True)
    op.create_index("ix_order_refunds_till", "order_refunds", ["till_session_id"],
                    postgresql_where=sa.text("till_session_id IS NOT NULL"), if_not_exists=True)


def downgrade() -> None:
    op.drop_table("order_refunds")
    op.drop_table("online_payment_events")
    op.drop_table("online_payments")
    for col in ("support_email", "support_whatsapp", "support_phone", "online_payment_provider",
                "online_payment_enabled"):
        op.execute(f"ALTER TABLE business_locations DROP COLUMN IF EXISTS {col}")
    op.execute('ALTER TABLE businesses DROP CONSTRAINT IF EXISTS "ck_businesses_online_payment_expiry_range"')
    for col in ("support_email", "support_whatsapp", "support_phone", "provider_refunds_enabled",
                "online_payment_expiry_minutes", "online_payment_credentials_verified",
                "online_payment_provider", "online_payment_enabled"):
        op.execute(f"ALTER TABLE businesses DROP COLUMN IF EXISTS {col}")
