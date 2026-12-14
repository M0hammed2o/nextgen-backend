"""Website contact enquiries (platform-internal, no business_id).

Revision ID: 0058a_marketing_enquiries
Revises: 0058_business_menu_images

REVISION-CHAIN NOTE: production main is at 0058. The unreleased release candidate
(integration/release-hardening) also descends from 0058 with 0059..0087. When that candidate
merges, add an Alembic merge revision joining both heads (start.sh runs `upgrade head`, which
fails on two heads). This migration only creates two new tables, so the merge is order-free.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0058a_marketing_enquiries"
down_revision = "0058_business_menu_images"
branch_labels = None
depends_on = None

_TABLES = ("marketing_enquiries", "marketing_enquiry_events")


def upgrade() -> None:
    op.create_table(
        "marketing_enquiries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("dedupe_hash", sa.String(64), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("company", sa.String(120), nullable=False, server_default=""),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("phone", sa.String(30), nullable=False, server_default=""),
        sa.Column("industry", sa.String(60), nullable=False, server_default=""),
        sa.Column("topic", sa.String(60), nullable=False),
        sa.Column("preferred_contact", sa.String(10), nullable=False, server_default=""),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("consultation_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("marketing_consent", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("marketing_consent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("marketing_consent_wording", sa.String(300), nullable=False, server_default=""),
        sa.Column("source", sa.String(200), nullable=False, server_default=""),
        sa.Column("client_ip_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("user_agent", sa.String(300), nullable=False, server_default=""),
        sa.Column("ack_status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("notify_status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("email_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_email_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_email_error", sa.String(300), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_marketing_enquiries_idempotency_key"),
        sa.CheckConstraint("ack_status IN ('pending','sent','failed')", name="ck_marketing_enquiries_ack_status"),
        sa.CheckConstraint("notify_status IN ('pending','sent','failed')", name="ck_marketing_enquiries_notify_status"),
        sa.CheckConstraint(
            "marketing_consent = false OR marketing_consent_at IS NOT NULL",
            name="ck_marketing_enquiries_consent_timestamped",
        ),
    )
    op.create_index("ix_marketing_enquiries_dedupe_hash", "marketing_enquiries", ["dedupe_hash"])
    op.create_index("ix_marketing_enquiries_email", "marketing_enquiries", ["email"])
    op.create_index(
        "ix_marketing_enquiries_email_due",
        "marketing_enquiries",
        ["next_email_attempt_at"],
        postgresql_where=sa.text("ack_status = 'pending' OR notify_status = 'pending'"),
    )
    op.create_table(
        "marketing_enquiry_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "enquiry_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("marketing_enquiries.id", ondelete="CASCADE", name="fk_marketing_enquiry_events_enquiry_id_marketing_enquiries"),
            nullable=False,
        ),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("detail", sa.String(300), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_marketing_enquiry_events_enquiry_id", "marketing_enquiry_events", ["enquiry_id"])

    # Supabase exposes the public schema through its REST API (PostgREST) to the `anon` and
    # `authenticated` roles. These tables hold NextGen's own prospects' personal information and are
    # only ever read by the backend (the table owner, which RLS does not restrict). Enable RLS with no
    # policies (= deny for every non-owner role) and revoke the API roles' grants where they exist.
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"""
            DO $$
            DECLARE r text;
            BEGIN
              FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                  EXECUTE format('REVOKE ALL ON TABLE {table} FROM %I', r);
                END IF;
              END LOOP;
            END $$;
            """
        )


def downgrade() -> None:
    op.drop_index("ix_marketing_enquiry_events_enquiry_id", table_name="marketing_enquiry_events")
    op.drop_table("marketing_enquiry_events")
    op.drop_index("ix_marketing_enquiries_email_due", table_name="marketing_enquiries")
    op.drop_index("ix_marketing_enquiries_email", table_name="marketing_enquiries")
    op.drop_index("ix_marketing_enquiries_dedupe_hash", table_name="marketing_enquiries")
    op.drop_table("marketing_enquiries")
