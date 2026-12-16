"""Mia tables: RLS on, Supabase Data API roles revoked (same standard as 0058a).

Revision ID: 0058d_sales_rls
Revises: 0058c_sales_crm_qualification

The sales_* tables hold prospects' personal information and are only ever read by the
admin API / worker, which connect as the table owner (RLS does not restrict the owner).
On Supabase, default privileges grant `anon` and `authenticated` access to new tables in
`public`, which would expose them through the Data API. Enable RLS with no policies (deny
for every non-owner role) and revoke those roles' grants where the roles exist (they do
not exist on a plain Postgres test database, hence the conditional).

Downgrade disables RLS but deliberately does NOT re-grant the API roles: restoring public
exposure of personal data is never an automatic rollback step.
"""

from alembic import op

revision = "0058d_sales_rls"
down_revision = "0058c_sales_crm_qualification"
branch_labels = None
depends_on = None

TABLES = (
    "sales_settings", "sales_leads", "sales_lead_notes", "sales_consent_records", "sales_suppressions",
    "sales_campaigns", "sales_campaign_leads", "sales_calls", "sales_appointments", "sales_calendar_blocks",
    "sales_prepared_messages", "sales_qualifications", "sales_rep_working_hours",
)


def upgrade() -> None:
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


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
