"""Mia business development: controls, lead research, AI usage; e-mail campaigns on the existing campaign tables.

Revision ID: 0058g_mia_growth
Revises: 0058f_mia_email

DDL for the new tables frozen from shared/models/mia_growth.py at authoring time (2026-12-15). Every new table:
RLS on, Supabase API roles revoked (same standard as 0058a/0058d/0058f). sales_campaigns keeps its
mode = 'SIMULATION' constraint: e-mail campaigns cannot send for real until a reviewed migration widens it.
"""

from alembic import op

revision = "0058g_mia_growth"
down_revision = "0058f_mia_email"
branch_labels = None
depends_on = None

TABLES = ("mia_controls", "mia_research_runs", "mia_research_companies", "mia_research_sources", "mia_research_contacts", "mia_ai_usage")
OLD_LEAD_STATUSES = ("QUEUED", "DONE", "SKIPPED_INELIGIBLE", "REMOVED")
NEW_LEAD_STATUSES = OLD_LEAD_STATUSES + ("REPLIED", "UNSUBSCRIBED", "BOUNCED", "SUSPENDED")
OLD_SOURCES = ("MANUAL", "CSV_IMPORT", "INBOUND_ENQUIRY", "REFERRAL", "EXISTING_CUSTOMER", "EVENT", "SYNTHETIC")
NEW_SOURCES = OLD_SOURCES + ("PUBLIC_RESEARCH",)
OLD_KINDS = ("REPLY", "FOLLOW_UP", "FOUNDER_NOTIFICATION", "DAILY_SUMMARY")
NEW_KINDS = OLD_KINDS + ("CAMPAIGN",)

DDL = """
CREATE TABLE mia_controls (
    id INTEGER NOT NULL,
    paused BOOLEAN NOT NULL,
    paused_reason VARCHAR(300),
    paused_at TIMESTAMP WITH TIME ZONE,
    paused_by UUID,
    auto_send_enabled BOOLEAN NOT NULL,
    auto_send_categories JSONB DEFAULT '[]'::jsonb NOT NULL,
    auto_send_daily_cap INTEGER NOT NULL,
    auto_send_min_confidence INTEGER NOT NULL,
    research_enabled BOOLEAN NOT NULL,
    research_monthly_requests INTEGER NOT NULL,
    research_per_run INTEGER NOT NULL,
    research_sectors JSONB DEFAULT '[]'::jsonb NOT NULL,
    research_regions JSONB DEFAULT '["KZN"]'::jsonb NOT NULL,
    ai_monthly_budget_cents INTEGER NOT NULL,
    ai_calls_per_minute INTEGER NOT NULL,
    campaign_daily_email_cap INTEGER NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT pk_mia_controls PRIMARY KEY (id),
    CONSTRAINT ck_mia_controls_singleton CHECK (id = 1),
    CONSTRAINT ck_mia_controls_auto_cap CHECK (auto_send_daily_cap BETWEEN 0 AND 200),
    CONSTRAINT ck_mia_controls_auto_conf CHECK (auto_send_min_confidence BETWEEN 50 AND 100),
    CONSTRAINT ck_mia_controls_research_budget CHECK (research_monthly_requests BETWEEN 0 AND 100000),
    CONSTRAINT ck_mia_controls_research_per_run CHECK (research_per_run BETWEEN 0 AND 500),
    CONSTRAINT ck_mia_controls_ai_budget CHECK (ai_monthly_budget_cents >= 0),
    CONSTRAINT ck_mia_controls_ai_rate CHECK (ai_calls_per_minute BETWEEN 0 AND 600),
    CONSTRAINT ck_mia_controls_campaign_cap CHECK (campaign_daily_email_cap BETWEEN 0 AND 500)
);
CREATE TABLE mia_research_runs (
    started_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    finished_at TIMESTAMP WITH TIME ZONE,
    trigger VARCHAR(16) NOT NULL,
    provider VARCHAR(32) NOT NULL,
    sector VARCHAR(40),
    region VARCHAR(24),
    status VARCHAR(20) NOT NULL,
    requests_used INTEGER NOT NULL,
    found INTEGER NOT NULL,
    created INTEGER NOT NULL,
    duplicates INTEGER NOT NULL,
    rejected INTEGER NOT NULL,
    errors INTEGER NOT NULL,
    cost_cents INTEGER NOT NULL,
    note VARCHAR(300),
    id UUID NOT NULL,
    CONSTRAINT pk_mia_research_runs PRIMARY KEY (id),
    CONSTRAINT ck_mia_research_runs_status CHECK (status IN ('RUNNING', 'COMPLETED', 'BUDGET_EXHAUSTED', 'FAILED', 'SKIPPED'))
);
CREATE INDEX ix_mia_research_runs_started ON mia_research_runs (started_at);
CREATE TABLE mia_research_companies (
    name VARCHAR(255) NOT NULL,
    name_key VARCHAR(255) NOT NULL,
    domain VARCHAR(255),
    website VARCHAR(512),
    sector VARCHAR(40) NOT NULL,
    region VARCHAR(24) NOT NULL,
    city VARCHAR(128),
    city_key VARCHAR(128) NOT NULL,
    summary TEXT,
    observed_signals JSONB NOT NULL,
    recommendations JSONB NOT NULL,
    confidence INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL,
    outreach_eligibility VARCHAR(24) NOT NULL,
    eligibility_note VARCHAR(300),
    lead_id UUID,
    first_run_id UUID,
    researched_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    last_verified_at TIMESTAMP WITH TIME ZONE,
    reviewed_by UUID,
    is_synthetic BOOLEAN NOT NULL,
    id UUID NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT pk_mia_research_companies PRIMARY KEY (id),
    CONSTRAINT ck_mia_research_companies_sector CHECK (sector IN ('CONSTRUCTION', 'AI_CAMERAS_SECURITY', 'PROPERTY_MANAGEMENT', 'INVENTORY', 'RESTAURANT_RETAIL_POS', 'FLEET_GOVERNANCE', 'GYMS_PRIVATE_ESTABLISHMENTS', 'CUSTOM_SOFTWARE_AI')),
    CONSTRAINT ck_mia_research_companies_region CHECK (region IN ('KZN', 'GAUTENG', 'WESTERN_CAPE', 'EASTERN_CAPE', 'FREE_STATE', 'LIMPOPO', 'MPUMALANGA', 'NORTH_WEST', 'NORTHERN_CAPE')),
    CONSTRAINT ck_mia_research_companies_status CHECK (status IN ('NEW', 'VERIFIED', 'REJECTED', 'PROMOTED')),
    CONSTRAINT ck_mia_research_companies_eligibility CHECK (outreach_eligibility IN ('NO_CONSENT', 'SUPPRESSED', 'PROMOTED_CHECK_LEAD')),
    CONSTRAINT ck_mia_research_companies_confidence CHECK (confidence BETWEEN 0 AND 100),
    CONSTRAINT fk_mia_research_companies_lead_id_sales_leads FOREIGN KEY(lead_id) REFERENCES sales_leads (id) ON DELETE SET NULL,
    CONSTRAINT fk_mia_research_companies_first_run_id_mia_research_runs FOREIGN KEY(first_run_id) REFERENCES mia_research_runs (id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX uq_mia_research_companies_name_city ON mia_research_companies (name_key, city_key);
CREATE UNIQUE INDEX uq_mia_research_companies_domain ON mia_research_companies (domain) WHERE domain IS NOT NULL;
CREATE INDEX ix_mia_research_companies_sector_region ON mia_research_companies (sector, region, status);
CREATE TABLE mia_research_sources (
    company_id UUID NOT NULL,
    url VARCHAR(1024) NOT NULL,
    source_type VARCHAR(16) NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    http_status INTEGER,
    content_hash VARCHAR(64),
    verified BOOLEAN NOT NULL,
    excerpt TEXT,
    id UUID NOT NULL,
    CONSTRAINT pk_mia_research_sources PRIMARY KEY (id),
    CONSTRAINT ck_mia_research_sources_source_type CHECK (source_type IN ('WEBSITE', 'DIRECTORY', 'REGISTRY', 'MANUAL', 'SIMULATED')),
    CONSTRAINT fk_mia_research_sources_company_id_mia_research_companies FOREIGN KEY(company_id) REFERENCES mia_research_companies (id) ON DELETE CASCADE
);
CREATE INDEX ix_mia_research_sources_company ON mia_research_sources (company_id);
CREATE UNIQUE INDEX uq_mia_research_sources_company_url ON mia_research_sources (company_id, url);
CREATE TABLE mia_research_contacts (
    company_id UUID NOT NULL,
    source_id UUID,
    kind VARCHAR(16) NOT NULL,
    role VARCHAR(128),
    name_enc TEXT,
    email_enc TEXT,
    email_hash VARCHAR(64),
    phone_enc TEXT,
    phone_hash VARCHAR(64),
    is_personal BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    id UUID NOT NULL,
    CONSTRAINT pk_mia_research_contacts PRIMARY KEY (id),
    CONSTRAINT ck_mia_research_contacts_kind CHECK (kind IN ('GENERIC_EMAIL', 'GENERIC_PHONE', 'ROLE_CONTACT')),
    CONSTRAINT fk_mia_research_contacts_company_id_mia_research_companies FOREIGN KEY(company_id) REFERENCES mia_research_companies (id) ON DELETE CASCADE,
    CONSTRAINT fk_mia_research_contacts_source_id_mia_research_sources FOREIGN KEY(source_id) REFERENCES mia_research_sources (id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX uq_mia_research_contacts_company_email ON mia_research_contacts (company_id, email_hash) WHERE email_hash IS NOT NULL;
CREATE INDEX ix_mia_research_contacts_company ON mia_research_contacts (company_id);
CREATE TABLE mia_ai_usage (
    at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    provider VARCHAR(32) NOT NULL,
    model VARCHAR(64),
    purpose VARCHAR(32) NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_cents INTEGER NOT NULL,
    latency_ms INTEGER,
    outcome VARCHAR(24) NOT NULL,
    id UUID NOT NULL,
    CONSTRAINT pk_mia_ai_usage PRIMARY KEY (id),
    CONSTRAINT ck_mia_ai_usage_outcome CHECK (outcome IN ('OK', 'FALLBACK_DISABLED', 'FALLBACK_BUDGET', 'FALLBACK_RATE', 'FALLBACK_ERROR', 'FALLBACK_INVALID'))
);
CREATE INDEX ix_mia_ai_usage_at ON mia_ai_usage (at);
"""


def _in(vals):
    return "(" + ", ".join(f"'{v}'" for v in vals) + ")"


def _run(sql: str) -> None:
    """asyncpg runs one statement per execute; none of these plain statements contains a ';' of its own."""
    for stmt in [x.strip() for x in sql.split(";") if x.strip()]:
        op.execute(stmt)


def _harden(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"""
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN EXECUTE 'REVOKE ALL ON {table} FROM anon'; END IF;
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN EXECUTE 'REVOKE ALL ON {table} FROM authenticated'; END IF;
    END $$""")


def upgrade() -> None:
    _run(DDL)
    op.execute("""INSERT INTO mia_controls (id, paused, auto_send_enabled, auto_send_categories, auto_send_daily_cap,
        auto_send_min_confidence, research_enabled, research_monthly_requests, research_per_run, research_sectors,
        research_regions, ai_monthly_budget_cents, ai_calls_per_minute, campaign_daily_email_cap, created_at, updated_at)
        VALUES (1, false, false, '[]', 20, 85, false, 500, 25, '[]', '["KZN"]', 0, 20, 50, now(), now())""")
    for t in TABLES:
        _harden(t)
    _run("""
    ALTER TABLE sales_campaigns
      ADD COLUMN channel VARCHAR(8) NOT NULL DEFAULT 'CALL',
      ADD COLUMN audience JSONB NOT NULL DEFAULT '{}'::jsonb,
      ADD COLUMN sector VARCHAR(40),
      ADD COLUMN subject VARCHAR(200),
      ADD COLUMN intro TEXT,
      ADD COLUMN max_follow_ups INTEGER NOT NULL DEFAULT 1,
      ADD COLUMN follow_up_days INTEGER NOT NULL DEFAULT 5,
      ADD COLUMN daily_send_cap INTEGER NOT NULL DEFAULT 25,
      ADD COLUMN starts_at TIMESTAMP WITH TIME ZONE,
      ADD CONSTRAINT ck_sales_campaigns_channel CHECK (channel IN ('CALL', 'EMAIL')),
      ADD CONSTRAINT ck_sales_campaigns_follow_ups CHECK (max_follow_ups BETWEEN 0 AND 2),
      ADD CONSTRAINT ck_sales_campaigns_follow_up_days CHECK (follow_up_days BETWEEN 2 AND 30),
      ADD CONSTRAINT ck_sales_campaigns_daily_send_cap CHECK (daily_send_cap BETWEEN 0 AND 500);
    ALTER TABLE sales_campaign_leads
      ADD COLUMN stage INTEGER NOT NULL DEFAULT 0,
      ADD COLUMN next_send_at TIMESTAMP WITH TIME ZONE,
      ADD COLUMN thread_id UUID,
      ADD COLUMN replied_at TIMESTAMP WITH TIME ZONE,
      ADD COLUMN suspended_reason VARCHAR(120);
    CREATE INDEX ix_sales_campaign_leads_due ON sales_campaign_leads (campaign_id, status, next_send_at);
    CREATE INDEX ix_sales_campaign_leads_thread ON sales_campaign_leads (thread_id) WHERE thread_id IS NOT NULL;
    """)
    op.execute(f"ALTER TABLE sales_campaign_leads DROP CONSTRAINT ck_sales_campaign_leads_status, "
               f"ADD CONSTRAINT ck_sales_campaign_leads_status CHECK (status IN {_in(NEW_LEAD_STATUSES)})")
    op.execute(f"ALTER TABLE mia_email_outbox DROP CONSTRAINT ck_mia_email_outbox_kind, "
               f"ADD CONSTRAINT ck_mia_email_outbox_kind CHECK (kind IN {_in(NEW_KINDS)})")
    op.execute(f"ALTER TABLE sales_leads DROP CONSTRAINT ck_sales_leads_source, "
               f"ADD CONSTRAINT ck_sales_leads_source CHECK (source IN {_in(NEW_SOURCES)})")


def downgrade() -> None:
    op.execute("UPDATE sales_leads SET source = 'MANUAL' WHERE source = 'PUBLIC_RESEARCH'")
    op.execute(f"ALTER TABLE sales_leads DROP CONSTRAINT ck_sales_leads_source, "
               f"ADD CONSTRAINT ck_sales_leads_source CHECK (source IN {_in(OLD_SOURCES)})")
    op.execute("DELETE FROM mia_email_outbox WHERE kind = 'CAMPAIGN'")
    op.execute(f"ALTER TABLE mia_email_outbox DROP CONSTRAINT ck_mia_email_outbox_kind, "
               f"ADD CONSTRAINT ck_mia_email_outbox_kind CHECK (kind IN {_in(OLD_KINDS)})")
    op.execute("UPDATE sales_campaign_leads SET status = 'REMOVED' WHERE status IN ('REPLIED', 'UNSUBSCRIBED', 'BOUNCED', 'SUSPENDED')")
    op.execute(f"ALTER TABLE sales_campaign_leads DROP CONSTRAINT ck_sales_campaign_leads_status, "
               f"ADD CONSTRAINT ck_sales_campaign_leads_status CHECK (status IN {_in(OLD_LEAD_STATUSES)})")
    _run("""
    DROP INDEX IF EXISTS ix_sales_campaign_leads_thread;
    DROP INDEX IF EXISTS ix_sales_campaign_leads_due;
    ALTER TABLE sales_campaign_leads DROP COLUMN suspended_reason, DROP COLUMN replied_at, DROP COLUMN thread_id,
      DROP COLUMN next_send_at, DROP COLUMN stage;
    DELETE FROM sales_campaigns WHERE channel = 'EMAIL';
    ALTER TABLE sales_campaigns DROP CONSTRAINT ck_sales_campaigns_daily_send_cap, DROP CONSTRAINT ck_sales_campaigns_follow_up_days,
      DROP CONSTRAINT ck_sales_campaigns_follow_ups, DROP CONSTRAINT ck_sales_campaigns_channel,
      DROP COLUMN starts_at, DROP COLUMN daily_send_cap, DROP COLUMN follow_up_days, DROP COLUMN max_follow_ups,
      DROP COLUMN intro, DROP COLUMN subject, DROP COLUMN sector, DROP COLUMN audience, DROP COLUMN channel;
    """)
    for t in reversed(TABLES):
        op.execute(f"DROP TABLE {t}")
