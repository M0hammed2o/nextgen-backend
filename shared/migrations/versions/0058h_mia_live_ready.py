"""Mia controlled-release schema: consultation <-> appointment link, REMINDER e-mails, gated LIVE e-mail campaigns.

Revision ID: 0058h_mia_live_ready
Revises: 0058g_mia_growth

* mia_consultation_requests.appointment_id -> sales_appointments (the booking made through the existing calendar
  service: rep lock, availability check, no-overlap exclusion constraint).
* mia_email_outbox kind REMINDER (consultation reminders; a customer e-mail, so every send-time check applies).
* sales_campaigns: ck_sales_campaigns_simulation_only is REPLACED by ck_sales_campaigns_mode_gate. SIMULATION stays
  valid for every channel; LIVE is valid only for an EMAIL campaign that carries a recorded authorisation (who, when,
  and the SHA-256 of the exact copy authorised). CALL campaigns remain simulation-only. A LIVE row still sends
  nothing unless MIA_CAMPAIGNS_LIVE and MIA_EMAIL_LIVE are set and the send-time checks pass (campaign_mail.py).
Downgrade refuses while any LIVE campaign exists, so the stricter constraint can always be restored.
"""

from alembic import op

revision = "0058h_mia_live_ready"
down_revision = "0058g_mia_growth"
branch_labels = None
depends_on = None

OLD_KINDS = ("REPLY", "FOLLOW_UP", "FOUNDER_NOTIFICATION", "DAILY_SUMMARY", "CAMPAIGN")
NEW_KINDS = OLD_KINDS + ("REMINDER",)
MODE_GATE = ("mode = 'SIMULATION' OR (mode = 'LIVE' AND channel = 'EMAIL' AND live_authorised_by_admin_user_id IS NOT NULL "
             "AND live_authorised_at IS NOT NULL AND live_copy_sha256 IS NOT NULL)")


def _in(vals):
    return "(" + ", ".join(f"'{v}'" for v in vals) + ")"


def upgrade() -> None:
    op.execute("ALTER TABLE mia_consultation_requests ADD COLUMN appointment_id UUID "
               "CONSTRAINT fk_mia_consultation_requests_appointment_id_sales_appointments "
               "REFERENCES sales_appointments (id) ON DELETE SET NULL")
    op.execute("ALTER TABLE mia_email_outbox DROP CONSTRAINT ck_mia_email_outbox_kind, "
               f"ADD CONSTRAINT ck_mia_email_outbox_kind CHECK (kind IN {_in(NEW_KINDS)})")
    op.execute("ALTER TABLE sales_campaigns ADD COLUMN live_authorised_by_admin_user_id UUID "
               "CONSTRAINT fk_sales_campaigns_live_authorised_by_admin_user_id_admin_users "
               "REFERENCES admin_users (id) ON DELETE SET NULL")
    op.execute("ALTER TABLE sales_campaigns ADD COLUMN live_authorised_at TIMESTAMPTZ")
    op.execute("ALTER TABLE sales_campaigns ADD COLUMN live_copy_sha256 VARCHAR(64)")
    op.execute("ALTER TABLE sales_campaigns DROP CONSTRAINT ck_sales_campaigns_simulation_only")
    op.execute(f"ALTER TABLE sales_campaigns ADD CONSTRAINT ck_sales_campaigns_mode_gate CHECK ({MODE_GATE})")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM sales_campaigns WHERE mode <> 'SIMULATION') THEN
        RAISE EXCEPTION 'refusing to downgrade 0058h: LIVE campaigns exist; cancel and convert them first';
      END IF; END $$""")
    op.execute("ALTER TABLE sales_campaigns DROP CONSTRAINT ck_sales_campaigns_mode_gate")
    op.execute("ALTER TABLE sales_campaigns ADD CONSTRAINT ck_sales_campaigns_simulation_only CHECK (mode = 'SIMULATION')")
    op.execute("ALTER TABLE sales_campaigns DROP COLUMN live_copy_sha256")
    op.execute("ALTER TABLE sales_campaigns DROP COLUMN live_authorised_at")
    op.execute("ALTER TABLE sales_campaigns DROP COLUMN live_authorised_by_admin_user_id")
    op.execute("DELETE FROM mia_email_outbox WHERE kind = 'REMINDER'")
    op.execute("ALTER TABLE mia_email_outbox DROP CONSTRAINT ck_mia_email_outbox_kind, "
               f"ADD CONSTRAINT ck_mia_email_outbox_kind CHECK (kind IN {_in(OLD_KINDS)})")
    op.execute("ALTER TABLE mia_consultation_requests DROP COLUMN appointment_id")
