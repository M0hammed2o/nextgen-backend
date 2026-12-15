"""Mia email management: threads, messages, outbox, consultation requests, mailbox state; HARD_BOUNCE suppression.

Revision ID: 0058f_mia_email
Revises: 0058e_platform_rls

DDL frozen from shared/models/mia_email.py at authoring time (2026-12-15). Every table gets RLS on and
the Supabase API roles revoked, the same standard as 0058a/0058d/0058e. Personal data columns (*_enc)
are Fernet-encrypted by the application.
"""

from alembic import op

revision = "0058f_mia_email"
down_revision = "0058e_platform_rls"
branch_labels = None
depends_on = None

TABLES = ("mia_email_threads", "mia_email_messages", "mia_email_outbox", "mia_consultation_requests", "mia_mailbox_state")
OLD_REASONS = ('OPT_OUT_ON_CALL', 'OPT_OUT_REQUEST', 'WRONG_NUMBER', 'COMPLAINT', 'MANUAL', 'ERASURE_REQUEST', 'REFUSED_ON_CALL', 'NCC_REGISTRY')
NEW_REASONS = OLD_REASONS + ("HARD_BOUNCE",)

DDL = """
CREATE TABLE mia_email_threads (
    subject_enc TEXT, 
    counterpart_email_enc TEXT NOT NULL, 
    counterpart_email_hash VARCHAR(64) NOT NULL, 
    lead_id UUID, 
    enquiry_id UUID, 
    category VARCHAR(32), 
    status VARCHAR(24) NOT NULL, 
    escalation_reason VARCHAR(300), 
    last_message_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    last_inbound_at TIMESTAMP WITH TIME ZONE, 
    last_outbound_at TIMESTAMP WITH TIME ZONE, 
    id UUID NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    CONSTRAINT pk_mia_email_threads PRIMARY KEY (id), 
    CONSTRAINT ck_mia_email_threads_status CHECK (status IN ('OPEN', 'AWAITING_REVIEW', 'ESCALATED', 'WAITING_CUSTOMER', 'CLOSED', 'SUPPRESSED')), 
    CONSTRAINT ck_mia_email_threads_category CHECK (category IS NULL OR category IN ('SALES_ENQUIRY', 'CONSULTATION_REQUEST', 'MEETING_RESCHEDULE', 'PRICING', 'SUPPORT', 'PARTNERSHIP', 'LEGAL', 'COMPLAINT', 'UNSUBSCRIBE', 'BOUNCE', 'AUTO_REPLY', 'SPAM', 'OTHER')), 
    CONSTRAINT fk_mia_email_threads_lead_id_sales_leads FOREIGN KEY(lead_id) REFERENCES sales_leads (id) ON DELETE SET NULL, 
    CONSTRAINT fk_mia_email_threads_enquiry_id_marketing_enquiries FOREIGN KEY(enquiry_id) REFERENCES marketing_enquiries (id) ON DELETE SET NULL
);
CREATE INDEX ix_mia_email_threads_counterpart_hash ON mia_email_threads (counterpart_email_hash);
CREATE INDEX ix_mia_email_threads_status_last ON mia_email_threads (status, last_message_at);
CREATE TABLE mia_email_messages (
    thread_id UUID NOT NULL, 
    direction VARCHAR(3) NOT NULL, 
    message_id VARCHAR(998) NOT NULL, 
    in_reply_to VARCHAR(998), 
    "references" JSONB, 
    from_enc TEXT, 
    subject_enc TEXT, 
    body_enc TEXT, 
    attachments JSONB, 
    received_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    classification VARCHAR(32), 
    confidence FLOAT, 
    classifier VARCHAR(32), 
    injection_flags JSONB, 
    is_auto_reply BOOLEAN NOT NULL, 
    imap_uid INTEGER, 
    id UUID NOT NULL, 
    CONSTRAINT pk_mia_email_messages PRIMARY KEY (id), 
    CONSTRAINT ck_mia_email_messages_direction CHECK (direction IN ('IN', 'OUT')), 
    CONSTRAINT ck_mia_email_messages_classification CHECK (classification IS NULL OR classification IN ('SALES_ENQUIRY', 'CONSULTATION_REQUEST', 'MEETING_RESCHEDULE', 'PRICING', 'SUPPORT', 'PARTNERSHIP', 'LEGAL', 'COMPLAINT', 'UNSUBSCRIBE', 'BOUNCE', 'AUTO_REPLY', 'SPAM', 'OTHER')), 
    CONSTRAINT fk_mia_email_messages_thread_id_mia_email_threads FOREIGN KEY(thread_id) REFERENCES mia_email_threads (id) ON DELETE CASCADE
);
CREATE INDEX ix_mia_email_messages_thread ON mia_email_messages (thread_id, received_at);
CREATE UNIQUE INDEX uq_mia_email_messages_message_id ON mia_email_messages (message_id);
CREATE TABLE mia_email_outbox (
    thread_id UUID, 
    kind VARCHAR(24) NOT NULL, 
    status VARCHAR(16) NOT NULL, 
    to_enc TEXT NOT NULL, 
    to_hash VARCHAR(64), 
    subject_enc TEXT NOT NULL, 
    body_enc TEXT NOT NULL, 
    message_id VARCHAR(998) NOT NULL, 
    in_reply_to VARCHAR(998), 
    "references" JSONB, 
    requires_approval BOOLEAN NOT NULL, 
    approved_by_admin_user_id UUID, 
    approved_at TIMESTAMP WITH TIME ZONE, 
    next_attempt_at TIMESTAMP WITH TIME ZONE, 
    attempts INTEGER NOT NULL, 
    last_error VARCHAR(300), 
    sent_at TIMESTAMP WITH TIME ZONE, 
    bounced_at TIMESTAMP WITH TIME ZONE, 
    bounce_detail VARCHAR(300), 
    guard_flags JSONB, 
    simulated BOOLEAN NOT NULL, 
    id UUID NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    CONSTRAINT pk_mia_email_outbox PRIMARY KEY (id), 
    CONSTRAINT ck_mia_email_outbox_kind CHECK (kind IN ('REPLY', 'FOLLOW_UP', 'FOUNDER_NOTIFICATION', 'DAILY_SUMMARY')), 
    CONSTRAINT ck_mia_email_outbox_status CHECK (status IN ('DRAFT', 'APPROVED', 'SENT', 'FAILED', 'CANCELLED', 'BOUNCED')), 
    CONSTRAINT ck_mia_email_outbox_sent_has_time CHECK (status <> 'SENT' OR sent_at IS NOT NULL), 
    CONSTRAINT ck_mia_email_outbox_approved_before_send CHECK (status NOT IN ('APPROVED', 'SENT') OR NOT requires_approval OR approved_at IS NOT NULL), 
    CONSTRAINT fk_mia_email_outbox_thread_id_mia_email_threads FOREIGN KEY(thread_id) REFERENCES mia_email_threads (id) ON DELETE CASCADE
);
CREATE INDEX ix_mia_email_outbox_due ON mia_email_outbox (status, next_attempt_at);
CREATE INDEX ix_mia_email_outbox_thread ON mia_email_outbox (thread_id);
CREATE UNIQUE INDEX uq_mia_email_outbox_message_id ON mia_email_outbox (message_id);
CREATE TABLE mia_consultation_requests (
    thread_id UUID NOT NULL, 
    lead_id UUID, 
    status VARCHAR(16) NOT NULL, 
    proposed_slots JSONB, 
    confirmed_start_at TIMESTAMP WITH TIME ZONE, 
    confirmed_by_admin_user_id UUID, 
    note_enc TEXT, 
    id UUID NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    CONSTRAINT pk_mia_consultation_requests PRIMARY KEY (id), 
    CONSTRAINT ck_mia_consultation_requests_status CHECK (status IN ('REQUESTED', 'SLOTS_PROPOSED', 'CONFIRMED', 'DECLINED', 'CANCELLED')), 
    CONSTRAINT fk_mia_consultation_requests_thread_id_mia_email_threads FOREIGN KEY(thread_id) REFERENCES mia_email_threads (id) ON DELETE CASCADE, 
    CONSTRAINT fk_mia_consultation_requests_lead_id_sales_leads FOREIGN KEY(lead_id) REFERENCES sales_leads (id) ON DELETE SET NULL
);
CREATE INDEX ix_mia_consultation_requests_status ON mia_consultation_requests (status);
CREATE TABLE mia_mailbox_state (
    id INTEGER NOT NULL, 
    uidvalidity INTEGER, 
    last_uid INTEGER NOT NULL, 
    last_polled_at TIMESTAMP WITH TIME ZONE, 
    last_summary_date VARCHAR(10), 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
    CONSTRAINT pk_mia_mailbox_state PRIMARY KEY (id), 
    CONSTRAINT ck_mia_mailbox_state_singleton CHECK (id = 1)
);

"""


def _reason_check(reasons) -> str:
    return "reason IN (" + ", ".join(f"'{r}'" for r in reasons) + ")"


def upgrade() -> None:
    for stmt in [s.strip() for s in DDL.split(";") if s.strip()]:
        op.execute(stmt)
    for table in TABLES:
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
    op.execute("ALTER TABLE sales_suppressions DROP CONSTRAINT ck_sales_suppressions_reason")
    op.execute(f"ALTER TABLE sales_suppressions ADD CONSTRAINT ck_sales_suppressions_reason CHECK ({_reason_check(NEW_REASONS)})")


def downgrade() -> None:
    # A HARD_BOUNCE row cannot satisfy the old CHECK; keep the address suppressed as MANUAL rather than delete it.
    op.execute("UPDATE sales_suppressions SET reason = 'MANUAL', note = coalesce(note, 'was HARD_BOUNCE') WHERE reason = 'HARD_BOUNCE'")
    op.execute("ALTER TABLE sales_suppressions DROP CONSTRAINT ck_sales_suppressions_reason")
    op.execute(f"ALTER TABLE sales_suppressions ADD CONSTRAINT ck_sales_suppressions_reason CHECK ({_reason_check(OLD_REASONS)})")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
