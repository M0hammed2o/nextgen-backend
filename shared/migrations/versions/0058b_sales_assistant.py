"""Internal AI sales assistant (Mia): CRM, consent, suppression, campaigns, calls, appointments

Revision ID: 0058b_sales_assistant
Revises: 0058a_marketing_enquiries
Create Date: 2026-11-24

Platform-plane tables (no business_id), admin-only. See shared/models/sales_assistant.py
and docs/SALES_ASSISTANT.md. Only new tables and their indexes: nothing existing is altered.

Schema-level guarantees: campaigns and calls are CHECK-limited to mode = 'SIMULATION';
one DIALING/IN_PROGRESS call per lead (partial unique index); a CONFIRMED appointment must
carry a calendar event id; the settings table is a singleton (id = 1).

REVISION-CHAIN NOTE (2026-12-14, feat/mia-port): ported off the release candidate onto production main and
re-chained after 0058a_marketing_enquiries as 0058b (was 0088); 0089 became 0058c. Schema unchanged.
Earlier history: renumbered again on 2026-11-25 to 0088 (after 0087_provider_refund_gate) for feat/sales-assistant-staging. Originally 0086_sales_assistant (down_revision 0083) on
feat/sales-assistant af318bc. Renumbered to 0087 and re-chained onto
0086_pos_retry_keys on 2026-11-25 when merged onto integration/release-hardening
(0084_tenant_module_gates -> 0085_refund_attempts -> 0086_pos_retry_keys). Only ever
applied to disposable test databases; any such DB must be rebuilt, not re-stamped.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0058b_sales_assistant"
down_revision = "0058a_marketing_enquiries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('sales_leads',
    sa.Column('business_name', sa.String(length=255), nullable=False),
    sa.Column('business_name_key', sa.String(length=255), nullable=False),
    sa.Column('industry', sa.String(length=64), nullable=True),
    sa.Column('city', sa.String(length=128), nullable=True),
    sa.Column('area', sa.String(length=128), nullable=True),
    sa.Column('website', sa.String(length=512), nullable=True),
    sa.Column('phone_enc', sa.Text(), nullable=True),
    sa.Column('phone_hash', sa.String(length=64), nullable=True),
    sa.Column('phone_last4', sa.String(length=4), nullable=True),
    sa.Column('email_enc', sa.Text(), nullable=True),
    sa.Column('email_hash', sa.String(length=64), nullable=True),
    sa.Column('contact_name_enc', sa.Text(), nullable=True),
    sa.Column('contact_position', sa.String(length=128), nullable=True),
    sa.Column('contact_provenance', sa.Text(), nullable=True),
    sa.Column('products_of_interest', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('source', sa.String(length=32), nullable=False),
    sa.Column('source_detail', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('interest_level', sa.String(length=16), nullable=False),
    sa.Column('demo_requested', sa.Boolean(), nullable=False),
    sa.Column('preferred_meeting_time', sa.String(length=255), nullable=True),
    sa.Column('assigned_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('next_action', sa.String(length=255), nullable=True),
    sa.Column('next_action_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('follow_up_status', sa.String(length=64), nullable=True),
    sa.Column('do_not_contact', sa.Boolean(), nullable=False),
    sa.Column('do_not_contact_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('do_not_contact_reason', sa.String(length=64), nullable=True),
    sa.Column('notes_enc', sa.Text(), nullable=True),
    sa.Column('call_attempts', sa.Integer(), nullable=False),
    sa.Column('last_call_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_outcome', sa.String(length=32), nullable=True),
    sa.Column('callback_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('is_synthetic', sa.Boolean(), nullable=False),
    sa.Column('created_by_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("interest_level IN ('UNKNOWN', 'NONE', 'LOW', 'MEDIUM', 'HIGH')", name=op.f('ck_sales_leads_interest')),
    sa.CheckConstraint("source IN ('MANUAL', 'CSV_IMPORT', 'INBOUND_ENQUIRY', 'REFERRAL', 'EXISTING_CUSTOMER', 'EVENT', 'SYNTHETIC')", name=op.f('ck_sales_leads_source')),
    sa.CheckConstraint("status IN ('NEW', 'CONTACT_PERMITTED', 'CONTACT_NOT_PERMITTED', 'ATTEMPTED', 'NO_ANSWER', 'VOICEMAIL', 'REQUESTED_CALLBACK', 'INTERESTED', 'DEMO_REQUESTED', 'DEMO_CONFIRMED', 'NOT_INTERESTED', 'CUSTOMER', 'DO_NOT_CONTACT')", name=op.f('ck_sales_leads_status')),
    sa.ForeignKeyConstraint(['assigned_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_leads_assigned_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['created_by_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_leads_created_by_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_leads'))
    )

    op.create_table('sales_settings',
    sa.Column('id', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('emergency_stop', sa.Boolean(), nullable=False),
    sa.Column('emergency_stop_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('emergency_stop_by', sa.UUID(), nullable=True),
    sa.Column('emergency_stop_reason', sa.Text(), nullable=True),
    sa.Column('calling_window', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('public_holidays', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('daily_call_cap', sa.Integer(), nullable=False),
    sa.Column('monthly_budget_cap_cents', sa.Integer(), nullable=False),
    sa.Column('max_call_seconds', sa.Integer(), nullable=False),
    sa.Column('transcript_retention_days', sa.Integer(), nullable=False),
    sa.Column('unconsented_lead_retention_days', sa.Integer(), nullable=False),
    sa.Column('recording_enabled', sa.Boolean(), nullable=False),
    sa.Column('leave_voicemail', sa.Boolean(), nullable=False),
    sa.Column('follow_up_rules', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('cost_profile', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('id = 1', name=op.f('ck_sales_settings_singleton')),
    sa.CheckConstraint('max_call_seconds BETWEEN 60 AND 900', name=op.f('ck_sales_settings_call_len')),
    sa.CheckConstraint('transcript_retention_days BETWEEN 1 AND 365', name=op.f('ck_sales_settings_transcript_ret')),
    sa.CheckConstraint('unconsented_lead_retention_days BETWEEN 30 AND 730', name=op.f('ck_sales_settings_lead_ret')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_settings'))
    )

    op.create_table('sales_suppressions',
    sa.Column('phone_hash', sa.String(length=64), nullable=True),
    sa.Column('email_hash', sa.String(length=64), nullable=True),
    sa.Column('reason', sa.String(length=32), nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('source_call_id', sa.UUID(), nullable=True),
    sa.Column('created_by_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint("reason IN ('OPT_OUT_ON_CALL', 'OPT_OUT_REQUEST', 'WRONG_NUMBER', 'COMPLAINT', 'MANUAL', 'ERASURE_REQUEST', 'REFUSED_ON_CALL')", name=op.f('ck_sales_suppressions_reason')),
    sa.CheckConstraint('phone_hash IS NOT NULL OR email_hash IS NOT NULL', name=op.f('ck_sales_suppressions_has_key')),
    sa.ForeignKeyConstraint(['created_by_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_suppressions_created_by_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_suppressions'))
    )

    op.create_table('sales_campaigns',
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('product_focus', sa.String(length=32), nullable=True),
    sa.Column('mode', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('max_attempts_per_lead', sa.Integer(), nullable=False),
    sa.Column('min_hours_between_attempts', sa.Integer(), nullable=False),
    sa.Column('daily_call_cap', sa.Integer(), nullable=False),
    sa.Column('budget_cap_cents', sa.Integer(), nullable=False),
    sa.Column('spent_cents', sa.Integer(), nullable=False),
    sa.Column('paused_reason', sa.String(length=255), nullable=True),
    sa.Column('created_by_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("mode = 'SIMULATION'", name=op.f('ck_sales_campaigns_simulation_only')),
    sa.CheckConstraint("status IN ('DRAFT', 'ACTIVE', 'PAUSED', 'COMPLETED', 'CANCELLED')", name=op.f('ck_sales_campaigns_status')),
    sa.CheckConstraint('budget_cap_cents >= 0', name=op.f('ck_sales_campaigns_budget_nonneg')),
    sa.CheckConstraint('max_attempts_per_lead BETWEEN 1 AND 3', name=op.f('ck_sales_campaigns_attempts_range')),
    sa.CheckConstraint('min_hours_between_attempts >= 24', name=op.f('ck_sales_campaigns_min_gap')),
    sa.ForeignKeyConstraint(['created_by_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_campaigns_created_by_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_campaigns'))
    )

    op.create_table('sales_consent_records',
    sa.Column('lead_id', sa.UUID(), nullable=False),
    sa.Column('channel', sa.String(length=16), nullable=False),
    sa.Column('basis', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('evidence_type', sa.String(length=32), nullable=False),
    sa.Column('evidence_reference', sa.Text(), nullable=False),
    sa.Column('evidence_note', sa.Text(), nullable=True),
    sa.Column('obtained_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('recorded_by_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('verified_by_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('withdrawn_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('withdrawn_reason', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint("basis IN ('EXPRESS_CONSENT', 'EXISTING_CUSTOMER')", name=op.f('ck_sales_consent_records_basis')),
    sa.CheckConstraint("channel IN ('VOICE_CALL', 'WHATSAPP', 'EMAIL', 'SMS')", name=op.f('ck_sales_consent_records_channel')),
    sa.CheckConstraint("evidence_type IN ('WEB_FORM', 'EMAIL', 'SIGNED_FORM', 'RECORDED_CALL', 'WHATSAPP_MESSAGE', 'CUSTOMER_CONTRACT', 'OTHER')", name=op.f('ck_sales_consent_records_evidence_type')),
    sa.CheckConstraint("status IN ('GRANTED', 'WITHDRAWN')", name=op.f('ck_sales_consent_records_status')),
    sa.CheckConstraint('length(trim(evidence_reference)) > 0', name=op.f('ck_sales_consent_records_evidence_present')),
    sa.ForeignKeyConstraint(['lead_id'], ['sales_leads.id'], name=op.f('fk_sales_consent_records_lead_id_sales_leads'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['recorded_by_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_consent_records_recorded_by_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['verified_by_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_consent_records_verified_by_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_consent_records'))
    )

    op.create_table('sales_campaign_leads',
    sa.Column('campaign_id', sa.UUID(), nullable=False),
    sa.Column('lead_id', sa.UUID(), nullable=False),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('last_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_eligibility_codes', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('added_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint("status IN ('QUEUED', 'DONE', 'SKIPPED_INELIGIBLE', 'REMOVED')", name=op.f('ck_sales_campaign_leads_status')),
    sa.ForeignKeyConstraint(['campaign_id'], ['sales_campaigns.id'], name=op.f('fk_sales_campaign_leads_campaign_id_sales_campaigns'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['lead_id'], ['sales_leads.id'], name=op.f('fk_sales_campaign_leads_lead_id_sales_leads'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_campaign_leads'))
    )

    op.create_table('sales_calls',
    sa.Column('lead_id', sa.UUID(), nullable=False),
    sa.Column('campaign_id', sa.UUID(), nullable=True),
    sa.Column('mode', sa.String(length=16), nullable=False),
    sa.Column('provider', sa.String(length=32), nullable=False),
    sa.Column('provider_call_id', sa.String(length=128), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('outcome', sa.String(length=32), nullable=True),
    sa.Column('answered_by', sa.String(length=16), nullable=True),
    sa.Column('detected_product', sa.String(length=32), nullable=True),
    sa.Column('blocked_codes', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('answered_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('duration_seconds', sa.Integer(), nullable=False),
    sa.Column('billable_seconds', sa.Integer(), nullable=False),
    sa.Column('cost_telephony_micro', sa.Integer(), nullable=False),
    sa.Column('cost_stt_micro', sa.Integer(), nullable=False),
    sa.Column('cost_llm_micro', sa.Integer(), nullable=False),
    sa.Column('cost_tts_micro', sa.Integer(), nullable=False),
    sa.Column('cost_total_cents', sa.Integer(), nullable=False),
    sa.Column('cost_basis', sa.String(length=16), nullable=False),
    sa.Column('cost_profile', sa.String(length=64), nullable=True),
    sa.Column('usage_json', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('ai_disclosed', sa.Boolean(), nullable=False),
    sa.Column('recording_disclosed', sa.Boolean(), nullable=False),
    sa.Column('recording_ref', sa.Text(), nullable=True),
    sa.Column('transcript_enc', sa.Text(), nullable=True),
    sa.Column('transcript_purge_after', sa.DateTime(timezone=True), nullable=True),
    sa.Column('transcript_purged_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.Column('guard_violations', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('review_status', sa.String(length=16), nullable=False),
    sa.Column('review_reason', sa.Text(), nullable=True),
    sa.Column('review_note', sa.Text(), nullable=True),
    sa.Column('original_outcome', sa.String(length=32), nullable=True),
    sa.Column('reviewed_by_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('initiated_by_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint("cost_basis IN ('ESTIMATED', 'MEASURED')", name=op.f('ck_sales_calls_cost_basis')),
    sa.CheckConstraint("mode = 'SIMULATION'", name=op.f('ck_sales_calls_simulation_only')),
    sa.CheckConstraint("outcome IS NULL OR outcome IN ('DEMO_CONFIRMED', 'DEMO_REQUESTED', 'INTERESTED', 'CALLBACK_REQUESTED', 'HANDOVER_REQUESTED', 'NOT_INTERESTED', 'OPTED_OUT', 'WRONG_NUMBER', 'GATEKEEPER_NO_ACCESS', 'NO_ANSWER', 'BUSY', 'VOICEMAIL', 'DISCONNECTED', 'UNCLEAR', 'PROVIDER_ERROR', 'BLOCKED_INELIGIBLE', 'BLOCKED_CAP', 'BLOCKED_STOPPED')", name=op.f('ck_sales_calls_outcome')),
    sa.CheckConstraint("review_status IN ('NONE', 'FLAGGED', 'UPHELD', 'CORRECTED')", name=op.f('ck_sales_calls_review_status')),
    sa.CheckConstraint("status IN ('DIALING', 'IN_PROGRESS', 'COMPLETED', 'FAILED', 'BLOCKED')", name=op.f('ck_sales_calls_status')),
    sa.ForeignKeyConstraint(['campaign_id'], ['sales_campaigns.id'], name=op.f('fk_sales_calls_campaign_id_sales_campaigns'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['initiated_by_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_calls_initiated_by_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['lead_id'], ['sales_leads.id'], name=op.f('fk_sales_calls_lead_id_sales_leads'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['reviewed_by_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_calls_reviewed_by_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_calls'))
    )

    op.create_table('sales_appointments',
    sa.Column('lead_id', sa.UUID(), nullable=False),
    sa.Column('call_id', sa.UUID(), nullable=True),
    sa.Column('demo_type', sa.String(length=32), nullable=False),
    sa.Column('start_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('end_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('timezone', sa.String(length=64), nullable=False),
    sa.Column('meeting_format', sa.String(length=16), nullable=False),
    sa.Column('contact_method', sa.String(length=16), nullable=True),
    sa.Column('assigned_admin_user_id', sa.UUID(), nullable=True),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('calendar_provider', sa.String(length=16), nullable=False),
    sa.Column('calendar_event_id', sa.String(length=255), nullable=True),
    sa.Column('status_reason', sa.Text(), nullable=True),
    sa.Column('rescheduled_from_id', sa.UUID(), nullable=True),
    sa.Column('reminder_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("calendar_provider IN ('NONE', 'MOCK', 'GOOGLE', 'MICROSOFT')", name=op.f('ck_sales_appointments_calendar')),
    sa.CheckConstraint("contact_method IS NULL OR contact_method IN ('EMAIL', 'WHATSAPP', 'PHONE')", name=op.f('ck_sales_appointments_contact_method')),
    sa.CheckConstraint("meeting_format IN ('VIDEO', 'PHONE', 'IN_PERSON')", name=op.f('ck_sales_appointments_format')),
    sa.CheckConstraint("status <> 'CONFIRMED' OR calendar_event_id IS NOT NULL", name=op.f('ck_sales_appointments_confirmed_has_event')),
    sa.CheckConstraint("status IN ('PENDING_REQUEST', 'CONFIRMED', 'CANCELLED', 'RESCHEDULED', 'COMPLETED', 'NO_SHOW')", name=op.f('ck_sales_appointments_status')),
    sa.CheckConstraint('end_at > start_at', name=op.f('ck_sales_appointments_positive_span')),
    sa.ForeignKeyConstraint(['assigned_admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_appointments_assigned_admin_user_id_admin_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['call_id'], ['sales_calls.id'], name=op.f('fk_sales_appointments_call_id_sales_calls'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['lead_id'], ['sales_leads.id'], name=op.f('fk_sales_appointments_lead_id_sales_leads'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['rescheduled_from_id'], ['sales_appointments.id'], name=op.f('fk_sales_appointments_rescheduled_from_id_sales_appointments'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_appointments'))
    )

    op.create_table('sales_calendar_blocks',
    sa.Column('admin_user_id', sa.UUID(), nullable=True),
    sa.Column('start_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('end_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('label', sa.String(length=255), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint('end_at > start_at', name=op.f('ck_sales_calendar_blocks_positive_span')),
    sa.ForeignKeyConstraint(['admin_user_id'], ['admin_users.id'], name=op.f('fk_sales_calendar_blocks_admin_user_id_admin_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_calendar_blocks'))
    )

    op.create_table('sales_prepared_messages',
    sa.Column('lead_id', sa.UUID(), nullable=False),
    sa.Column('appointment_id', sa.UUID(), nullable=True),
    sa.Column('channel', sa.String(length=16), nullable=False),
    sa.Column('purpose', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('block_reason', sa.Text(), nullable=True),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint("channel IN ('VOICE_CALL', 'WHATSAPP', 'EMAIL', 'SMS')", name=op.f('ck_sales_prepared_messages_channel')),
    sa.CheckConstraint("purpose IN ('CONFIRMATION', 'REMINDER', 'RESCHEDULE', 'CANCELLATION', 'FOLLOW_UP')", name=op.f('ck_sales_prepared_messages_purpose')),
    sa.CheckConstraint("status IN ('DRAFT', 'BLOCKED_NOT_AUTHORISED', 'VOIDED')", name=op.f('ck_sales_prepared_messages_status')),
    sa.ForeignKeyConstraint(['appointment_id'], ['sales_appointments.id'], name=op.f('fk_sales_prepared_messages_appointment_id_sales_appointments'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['lead_id'], ['sales_leads.id'], name=op.f('fk_sales_prepared_messages_lead_id_sales_leads'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sales_prepared_messages'))
    )

    op.create_index('ix_sales_calendar_blocks_rep_start', 'sales_calendar_blocks', ['admin_user_id', 'start_at'], unique=False)
    op.create_index('ix_sales_leads_business_name_key', 'sales_leads', ['business_name_key'], unique=False)
    op.create_index('ix_sales_leads_status', 'sales_leads', ['status'], unique=False)
    op.create_index('uq_sales_leads_phone_hash', 'sales_leads', ['phone_hash'], unique=True, postgresql_where=sa.text('phone_hash IS NOT NULL'))
    op.create_index('uq_sales_suppressions_email_hash', 'sales_suppressions', ['email_hash'], unique=True, postgresql_where=sa.text('email_hash IS NOT NULL'))
    op.create_index('uq_sales_suppressions_phone_hash', 'sales_suppressions', ['phone_hash'], unique=True, postgresql_where=sa.text('phone_hash IS NOT NULL'))
    op.create_index('ix_sales_calls_campaign_id', 'sales_calls', ['campaign_id'], unique=False)
    op.create_index('ix_sales_calls_lead_id', 'sales_calls', ['lead_id'], unique=False)
    op.create_index('ix_sales_calls_started_at', 'sales_calls', ['started_at'], unique=False)
    op.create_index('uq_sales_calls_active_lead', 'sales_calls', ['lead_id'], unique=True, postgresql_where=sa.text("status IN ('DIALING', 'IN_PROGRESS')"))
    op.create_index('uq_sales_campaign_leads_campaign_lead', 'sales_campaign_leads', ['campaign_id', 'lead_id'], unique=True)
    op.create_index('ix_sales_consent_records_lead_channel', 'sales_consent_records', ['lead_id', 'channel'], unique=False)
    op.create_index('ix_sales_appointments_lead_id', 'sales_appointments', ['lead_id'], unique=False)
    op.create_index('ix_sales_appointments_rep_start', 'sales_appointments', ['assigned_admin_user_id', 'start_at'], unique=False)
    op.create_index('ix_sales_prepared_messages_lead_id', 'sales_prepared_messages', ['lead_id'], unique=False)
    op.execute("INSERT INTO sales_settings (id, emergency_stop, calling_window, public_holidays, daily_call_cap, monthly_budget_cap_cents, max_call_seconds, transcript_retention_days, unconsented_lead_retention_days, recording_enabled, leave_voicemail, follow_up_rules, cost_profile, created_at, updated_at) VALUES (1, false, '{}'::jsonb, '[]'::jsonb, 100, 100000, 480, 90, 365, false, false, '{}'::jsonb, 'twilio_deepgram_azure_mini', now(), now()) ON CONFLICT (id) DO NOTHING")


def downgrade() -> None:
    op.drop_table("sales_prepared_messages")
    op.drop_table("sales_calendar_blocks")
    op.drop_table("sales_appointments")
    op.drop_table("sales_calls")
    op.drop_table("sales_campaign_leads")
    op.drop_table("sales_consent_records")
    op.drop_table("sales_campaigns")
    op.drop_table("sales_suppressions")
    op.drop_table("sales_settings")
    op.drop_table("sales_leads")
