"""Mia: qualification + consultant hand-off, CRM timeline/merge, compliance hardening, booking backstops

Revision ID: 0058c_sales_crm_qualification
Revises: 0058b_sales_assistant
Create Date: 2026-11-25

Platform-plane sales tables only (no business_id; super-admin routes). See
shared/models/sales_assistant.py and docs/SALES_ASSISTANT.md.

Built up in steps (A..E) matching the commits that introduced them; every step is guarded
so a re-run after a partial failure is safe (shared/migrations/lock_safety.py pattern:
constraints are added NOT VALID in the revision transaction, then VALIDATEd and indexes
built CONCURRENTLY in the autocommit block at the end of upgrade()).

The two simulation-only CHECKs (ck_sales_campaigns_simulation_only,
ck_sales_calls_simulation_only) are deliberately NOT touched by this revision.
"""
import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from shared.migrations.lock_safety import (
    add_check_not_valid,
    column_exists,
    validate_constraints_and_build_indexes,
)

revision = "0058c_sales_crm_qualification"
down_revision = "0058b_sales_assistant"
branch_labels = None
depends_on = None

# collected by the helpers below and finished in the autocommit block
_PENDING_CONSTRAINTS: list[tuple[str, str]] = []
_PENDING_INDEXES: list[tuple[str, str, str, str | None]] = []


# ── re-run-safe helpers ──────────────────────────────────────────────────────

def _bind():
    return op.get_bind()


def _has_table(name: str) -> bool:
    return not op.get_context().as_sql and sa.inspect(_bind()).has_table(name)


def _has_constraint(name: str) -> bool:
    if op.get_context().as_sql:
        return False
    return _bind().execute(sa.text("SELECT 1 FROM pg_constraint WHERE conname = :n"), {"n": name}).first() is not None


def _has_index(name: str) -> bool:
    if op.get_context().as_sql:
        return False
    return _bind().execute(sa.text("SELECT 1 FROM pg_class WHERE relkind = 'i' AND relname = :n"), {"n": name}).first() is not None


def _add_column(table: str, column: sa.Column) -> None:
    if not column_exists(table, column.name):
        op.add_column(table, column)


def _add_check(table: str, name: str, condition: str) -> None:
    """name is the FULL constraint name (ck_<table>_<x>)."""
    if not _has_constraint(name):
        add_check_not_valid(name, table, condition)
        _PENDING_CONSTRAINTS.append((table, name))


def _add_fk(table: str, name: str, column: str, ref_table: str, ondelete: str) -> None:
    if not _has_constraint(name):
        op.execute(
            f'ALTER TABLE {table} ADD CONSTRAINT "{name}" FOREIGN KEY ({column}) '
            f"REFERENCES {ref_table} (id) ON DELETE {ondelete} NOT VALID"
        )
        _PENDING_CONSTRAINTS.append((table, name))


def _index_later(name: str, table: str, cols: str, where: str | None = None) -> None:
    _PENDING_INDEXES.append((name, table, cols, where))


def _drop_check(table: str, name: str) -> None:
    op.execute(f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{name}"')


def _created_at() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False)


# ── Step A: qualification persistence + consultant hand-off ──────────────────

def _upgrade_a() -> None:
    for col in (
        sa.Column("fit_score", sa.Integer(), nullable=True),
        sa.Column("fit_band", sa.String(16), nullable=True),
        sa.Column("fit_reasons", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("fit_criteria_version", sa.String(16), nullable=True),
        sa.Column("fit_scored_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("handoff_status", sa.String(16), nullable=False, server_default="NONE"),
        sa.Column("handoff_reason", sa.String(64), nullable=True),
        sa.Column("handoff_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("handoff_by_admin_user_id", sa.UUID(), nullable=True),
    ):
        _add_column("sales_leads", col)
    _add_fk("sales_leads", "fk_sales_leads_handoff_by_admin_user_id_admin_users", "handoff_by_admin_user_id", "admin_users", "SET NULL")
    _add_check("sales_leads", "ck_sales_leads_handoff_status", "handoff_status IN ('NONE', 'READY', 'CLAIMED', 'COMPLETED')")
    _add_check("sales_leads", "ck_sales_leads_fit_band",
               "fit_band IS NULL OR fit_band IN ('HOT', 'WARM', 'COLD', 'DISQUALIFIED')")
    _add_check("sales_leads", "ck_sales_leads_fit_score", "fit_score IS NULL OR fit_score BETWEEN 0 AND 100")
    _index_later("ix_sales_leads_handoff_status", "sales_leads", "handoff_status", "handoff_status <> 'NONE'")

    if not _has_table("sales_qualifications"):
        op.create_table(
            "sales_qualifications",
            sa.Column("lead_id", sa.UUID(), nullable=False),
            sa.Column("call_id", sa.UUID(), nullable=True),
            sa.Column("source", sa.String(16), nullable=False),
            sa.Column("product", sa.String(32), nullable=True),
            sa.Column("business_type_enc", sa.Text(), nullable=True),
            sa.Column("business_description_enc", sa.Text(), nullable=True),
            sa.Column("current_system_enc", sa.Text(), nullable=True),
            sa.Column("problems_enc", sa.Text(), nullable=True),
            sa.Column("open_questions_enc", sa.Text(), nullable=True),
            sa.Column("timeline_text_enc", sa.Text(), nullable=True),
            sa.Column("decision_maker", sa.Boolean(), nullable=True),
            sa.Column("timeline_bucket", sa.String(16), server_default="UNKNOWN", nullable=False),
            sa.Column("problems_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("current_system_flag", sa.String(16), nullable=True),
            sa.Column("business_type_known", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("cleared", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
            sa.Column("redacted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_by_admin_user_id", sa.UUID(), nullable=True),
            sa.Column("id", sa.UUID(), nullable=False),
            _created_at(),
            sa.CheckConstraint("source IN ('CALL', 'MANUAL')", name=op.f("ck_sales_qualifications_source")),
            sa.CheckConstraint("timeline_bucket IN ('UNKNOWN', 'IMMEDIATE', 'SHORT', 'LONG')",
                               name=op.f("ck_sales_qualifications_timeline_bucket")),
            sa.CheckConstraint("product IS NULL OR product IN ('POS', 'PROPERTY', 'CONSTRUCTION', 'FLEET', 'INVENTORY')",
                               name=op.f("ck_sales_qualifications_product")),
            sa.CheckConstraint("current_system_flag IS NULL OR current_system_flag IN ('CAPTURED', 'REPLACEABLE')",
                               name=op.f("ck_sales_qualifications_current_system_flag")),
            sa.ForeignKeyConstraint(["lead_id"], ["sales_leads.id"], name=op.f("fk_sales_qualifications_lead_id_sales_leads"), ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["call_id"], ["sales_calls.id"], name=op.f("fk_sales_qualifications_call_id_sales_calls"), ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by_admin_user_id"], ["admin_users.id"],
                                    name=op.f("fk_sales_qualifications_created_by_admin_user_id_admin_users"), ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_qualifications")),
        )
    for col in (sa.Column("problems_count", sa.Integer(), server_default="0", nullable=False),
                sa.Column("current_system_flag", sa.String(16), nullable=True),
                sa.Column("business_type_known", sa.Boolean(), server_default=sa.text("false"), nullable=False),
                sa.Column("cleared", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
                sa.Column("redacted_at", sa.DateTime(timezone=True), nullable=True)):
        _add_column("sales_qualifications", col)       # no-op when create_table above just made them
    _add_check("sales_qualifications", "ck_sales_qualifications_current_system_flag",
               "current_system_flag IS NULL OR current_system_flag IN ('CAPTURED', 'REPLACEABLE')")
    if not _has_index("ix_sales_qualifications_lead_id"):
        op.create_index("ix_sales_qualifications_lead_id", "sales_qualifications", ["lead_id", "created_at"])
    if not _has_index("uq_sales_qualifications_call_id"):
        op.create_index("uq_sales_qualifications_call_id", "sales_qualifications", ["call_id"], unique=True,
                        postgresql_where=sa.text("call_id IS NOT NULL"))


def _downgrade_a() -> None:
    op.execute("DROP TABLE IF EXISTS sales_qualifications")
    op.execute("DROP INDEX IF EXISTS ix_sales_leads_handoff_status")
    for name in ("ck_sales_leads_handoff_status", "ck_sales_leads_fit_band", "ck_sales_leads_fit_score",
                 "fk_sales_leads_handoff_by_admin_user_id_admin_users"):
        _drop_check("sales_leads", name)
    for c in ("handoff_by_admin_user_id", "handoff_at", "handoff_reason", "handoff_status", "fit_scored_at",
              "fit_criteria_version", "fit_reasons", "fit_band", "fit_score"):
        op.execute(f"ALTER TABLE sales_leads DROP COLUMN IF EXISTS {c}")


# ── Step B: CRM completeness (notes + timeline, assignee queue, e-mail de-dupe) ──

_APPEND_ONLY_FN = """
CREATE OR REPLACE FUNCTION sales_lead_notes_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN
        RETURN OLD;   -- cascade from sales_leads: right to erasure must still work
    END IF;
    IF TG_OP = 'UPDATE' AND current_setting('app.sales_merge', true) = 'on'
       AND NEW.id = OLD.id AND NEW.kind = OLD.kind AND NEW.event_type = OLD.event_type
       AND NEW.body_enc IS NOT DISTINCT FROM OLD.body_enc AND NEW.meta = OLD.meta
       AND NEW.author_admin_user_id IS NOT DISTINCT FROM OLD.author_admin_user_id AND NEW.created_at = OLD.created_at THEN
        RETURN NEW;   -- only lead_id changed, and only inside a duplicate-lead merge (it sets app.sales_merge for its transaction)
    END IF;
    RAISE EXCEPTION 'sales_lead_notes is append-only (% refused)', TG_OP USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql
"""

_NO_TRUNCATE_FN = """
CREATE OR REPLACE FUNCTION sales_lead_notes_no_truncate() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'sales_lead_notes is append-only (TRUNCATE refused)' USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql
"""

_PENDING_UNIQUE: list[tuple[str, str, str, str | None]] = []


def _upgrade_b() -> None:
    if not _has_table("sales_lead_notes"):
        op.create_table(
            "sales_lead_notes",
            sa.Column("lead_id", sa.UUID(), nullable=False),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("event_type", sa.String(32), nullable=False),
            sa.Column("body_enc", sa.Text(), nullable=True),
            sa.Column("meta", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
            sa.Column("author_admin_user_id", sa.UUID(), nullable=True),
            sa.Column("id", sa.UUID(), nullable=False),
            _created_at(),
            sa.CheckConstraint("kind IN ('NOTE', 'ACTIVITY')", name=op.f("ck_sales_lead_notes_kind")),
            sa.CheckConstraint("kind <> 'NOTE' OR body_enc IS NOT NULL", name=op.f("ck_sales_lead_notes_note_has_body")),
            sa.ForeignKeyConstraint(["lead_id"], ["sales_leads.id"], name=op.f("fk_sales_lead_notes_lead_id_sales_leads"), ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["author_admin_user_id"], ["admin_users.id"],
                                    name=op.f("fk_sales_lead_notes_author_admin_user_id_admin_users"), ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_lead_notes")),
        )
    if not _has_index("ix_sales_lead_notes_lead_id"):
        op.create_index("ix_sales_lead_notes_lead_id", "sales_lead_notes", ["lead_id", "created_at"])
    op.execute(_APPEND_ONLY_FN)
    op.execute("DROP TRIGGER IF EXISTS trg_sales_lead_notes_append_only ON sales_lead_notes")
    op.execute("CREATE TRIGGER trg_sales_lead_notes_append_only BEFORE UPDATE OR DELETE ON sales_lead_notes "
               "FOR EACH ROW EXECUTE FUNCTION sales_lead_notes_append_only()")
    op.execute(_NO_TRUNCATE_FN)
    op.execute("DROP TRIGGER IF EXISTS trg_sales_lead_notes_no_truncate ON sales_lead_notes")
    op.execute("CREATE TRIGGER trg_sales_lead_notes_no_truncate BEFORE TRUNCATE ON sales_lead_notes "
               "FOR EACH STATEMENT EXECUTE FUNCTION sales_lead_notes_no_truncate()")

    _index_later("ix_sales_leads_assigned_admin_user_id", "sales_leads", "assigned_admin_user_id")
    # One lead per e-mail address (keyed hash). If duplicates already exist the unique index cannot be built:
    # fall back to a plain index and say so (merge the duplicates, then build the unique index by hand).
    dup = (not op.get_context().as_sql) and _bind().execute(sa.text(
        "SELECT 1 FROM sales_leads WHERE email_hash IS NOT NULL GROUP BY email_hash HAVING count(*) > 1 LIMIT 1")).first()
    if dup:
        op.execute("DO $$ BEGIN RAISE NOTICE 'sales_leads has duplicate email_hash values: uq_sales_leads_email_hash NOT built; "
                   "merge duplicates then CREATE UNIQUE INDEX CONCURRENTLY'; END $$")
        _index_later("ix_sales_leads_email_hash", "sales_leads", "email_hash", "email_hash IS NOT NULL")
    else:
        _PENDING_UNIQUE.append(("uq_sales_leads_email_hash", "sales_leads", "email_hash", "email_hash IS NOT NULL"))


def _build_unique_indexes() -> None:
    """CREATE UNIQUE INDEX CONCURRENTLY outside the revision transaction (idempotent, drops an INVALID leftover)."""
    if not _PENDING_UNIQUE:
        return
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = 0")
        try:
            for name, table, cols, where in _PENDING_UNIQUE:
                if not op.get_context().as_sql and op.get_bind().execute(sa.text(
                        "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :n AND NOT i.indisvalid"),
                        {"n": name}).first():
                    op.execute(f'DROP INDEX CONCURRENTLY "{name}"')
                w = f" WHERE {where}" if where else ""
                op.execute(f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "{name}" ON {table} ({cols}){w}')
        finally:
            op.execute("RESET lock_timeout")


def _downgrade_b() -> None:
    op.execute("DO $$ BEGIN IF to_regclass('sales_lead_notes') IS NOT NULL THEN DROP TRIGGER IF EXISTS trg_sales_lead_notes_append_only ON sales_lead_notes; "
               "DROP TRIGGER IF EXISTS trg_sales_lead_notes_no_truncate ON sales_lead_notes; END IF; END $$")
    op.execute("DROP FUNCTION IF EXISTS sales_lead_notes_append_only()")
    op.execute("DROP FUNCTION IF EXISTS sales_lead_notes_no_truncate()")
    op.execute("DROP TABLE IF EXISTS sales_lead_notes")
    op.execute("DROP INDEX IF EXISTS uq_sales_leads_email_hash")
    op.execute("DROP INDEX IF EXISTS ix_sales_leads_email_hash")
    op.execute("DROP INDEX IF EXISTS ix_sales_leads_assigned_admin_user_id")


# ── Step C: compliance hardening ─────────────────────────────────────────────

# (table, old plaintext column, new encrypted column)
_ENCRYPT = [
    ("sales_consent_records", "evidence_reference", "evidence_reference_enc"),
    ("sales_consent_records", "evidence_note", "evidence_note_enc"),
    ("sales_calls", "review_note", "review_note_enc"),
    ("sales_appointments", "notes", "notes_enc"),
    ("sales_leads", "contact_provenance", "contact_provenance_enc"),
    ("sales_leads", "source_detail", "source_detail_enc"),
]
_SUPPRESSION_REASONS = ("OPT_OUT_ON_CALL", "OPT_OUT_REQUEST", "WRONG_NUMBER", "COMPLAINT", "MANUAL", "ERASURE_REQUEST",
                        "REFUSED_ON_CALL", "NCC_REGISTRY")


def _crypto():
    """The platform's Fernet helper. Outside development/test a missing key is a hard error: personal data
    must never be 'encrypted' into plaintext by a migration."""
    from backend.app.core.config import get_settings
    from backend.app.core.crypto import decrypt_credential, encrypt_credential
    s = get_settings()
    if s.ENVIRONMENT not in ("development", "test") and not (s.CREDENTIALS_ENCRYPTION_KEY or "").strip():
        raise RuntimeError("CREDENTIALS_ENCRYPTION_KEY must be set before migration 0088 can encrypt existing sales data")
    return encrypt_credential, decrypt_credential


def _constraint_def(name: str) -> str | None:
    if op.get_context().as_sql:
        return None
    row = _bind().execute(sa.text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"), {"n": name}).first()
    return row[0] if row else None


def _replace_check(table: str, name: str, condition: str, marker: str) -> None:
    """Drop and re-add a CHECK whose definition changed (idempotent: skipped when the definition already has `marker`)."""
    current = _constraint_def(name)
    if current is not None and marker in current:
        return
    if current is not None:
        _drop_check(table, name)
    add_check_not_valid(name, table, condition)
    _PENDING_CONSTRAINTS.append((table, name))


def _upgrade_c() -> None:
    for table, old, new in _ENCRYPT:
        _add_column(table, sa.Column(new, sa.Text(), nullable=True))
    _add_column("sales_leads", sa.Column("hmac_key_id", sa.String(32), nullable=False, server_default="v1"))
    _add_column("sales_suppressions", sa.Column("hmac_key_id", sa.String(32), nullable=False, server_default="v1"))

    # Encrypt what is already stored, then drop the plaintext columns (their dependent CHECKs go with them).
    if not op.get_context().as_sql:
        enc = None
        for table, old, new in _ENCRYPT:
            if not column_exists(table, old):
                continue
            rows = _bind().execute(sa.text(f"SELECT id, {old} FROM {table} WHERE {old} IS NOT NULL AND {new} IS NULL")).fetchall()
            if rows and enc is None:
                enc = _crypto()[0]
            for row_id, value in rows:
                _bind().execute(sa.text(f"UPDATE {table} SET {new} = :v WHERE id = :i"), {"v": enc(value), "i": row_id})
            op.execute(f"ALTER TABLE {table} DROP COLUMN {old}")

    # Consents: a self-verified record does not count (four-eyes); every consent must expire within the maximum.
    op.execute("UPDATE sales_consent_records SET verified_at = NULL, verified_by_admin_user_id = NULL "
               "WHERE verified_by_admin_user_id IS NOT NULL AND verified_by_admin_user_id = recorded_by_admin_user_id")
    op.execute("UPDATE sales_consent_records SET expires_at = obtained_at + interval '365 days' "
               "WHERE expires_at IS NULL OR expires_at <= obtained_at OR expires_at > obtained_at + interval '366 days'")
    # is_synthetic and source must agree before the CHECK goes on.
    op.execute("UPDATE sales_leads SET source = 'SYNTHETIC' WHERE is_synthetic AND source <> 'SYNTHETIC'")
    op.execute("UPDATE sales_leads SET source = 'MANUAL' WHERE NOT is_synthetic AND source = 'SYNTHETIC'")

    _add_check("sales_consent_records", "ck_sales_consent_records_evidence_present", "evidence_reference_enc IS NOT NULL")
    _add_check("sales_consent_records", "ck_sales_consent_records_four_eyes",
               "verified_by_admin_user_id IS NULL OR recorded_by_admin_user_id IS NULL "
               "OR verified_by_admin_user_id <> recorded_by_admin_user_id")
    _add_check("sales_consent_records", "ck_sales_consent_records_expiry_window",
               "expires_at IS NOT NULL AND expires_at > obtained_at AND expires_at <= obtained_at + interval '366 days'")
    _add_check("sales_leads", "ck_sales_leads_synthetic_source", "is_synthetic = (source = 'SYNTHETIC')")
    _replace_check("sales_suppressions", "ck_sales_suppressions_reason",
                   "reason IN (" + ", ".join(f"'{r}'" for r in _SUPPRESSION_REASONS) + ")", "NCC_REGISTRY")


def _downgrade_c() -> None:
    _drop_check("sales_suppressions", "ck_sales_suppressions_reason")
    op.execute("UPDATE sales_suppressions SET reason = 'MANUAL' WHERE reason = 'NCC_REGISTRY'")
    old_reasons = tuple(r for r in _SUPPRESSION_REASONS if r != "NCC_REGISTRY")
    op.execute('ALTER TABLE sales_suppressions ADD CONSTRAINT "ck_sales_suppressions_reason" CHECK (reason IN ('
               + ", ".join(f"'{r}'" for r in old_reasons) + "))")
    for table, name in (("sales_leads", "ck_sales_leads_synthetic_source"),
                        ("sales_consent_records", "ck_sales_consent_records_expiry_window"),
                        ("sales_consent_records", "ck_sales_consent_records_four_eyes"),
                        ("sales_consent_records", "ck_sales_consent_records_evidence_present")):
        _drop_check(table, name)
    if not op.get_context().as_sql:
        dec = None
        for table, old, new in _ENCRYPT:
            if column_exists(table, old) or not column_exists(table, new):
                continue
            op.execute(f"ALTER TABLE {table} ADD COLUMN {old} text")
            rows = _bind().execute(sa.text(f"SELECT id, {new} FROM {table} WHERE {new} IS NOT NULL")).fetchall()
            if rows and dec is None:
                dec = _crypto()[1]
            for row_id, value in rows:
                _bind().execute(sa.text(f"UPDATE {table} SET {old} = :v WHERE id = :i"), {"v": dec(value), "i": row_id})
            op.execute(f"ALTER TABLE {table} DROP COLUMN {new}")
    op.execute("ALTER TABLE sales_consent_records ALTER COLUMN evidence_reference SET NOT NULL")
    op.execute('ALTER TABLE sales_consent_records ADD CONSTRAINT "ck_sales_consent_records_evidence_present" '
               "CHECK (length(trim(evidence_reference)) > 0)")
    op.execute("ALTER TABLE sales_leads DROP COLUMN IF EXISTS hmac_key_id")
    op.execute("ALTER TABLE sales_suppressions DROP COLUMN IF EXISTS hmac_key_id")


# ── Step D: demo booking robustness ─────────────────────────────────────────

_NIL = "'00000000-0000-0000-0000-000000000000'::uuid"


def _upgrade_d() -> None:
    if not _has_table("sales_rep_working_hours"):
        op.create_table(
            "sales_rep_working_hours",
            sa.Column("admin_user_id", sa.UUID(), nullable=False),
            sa.Column("weekday", sa.SmallInteger(), nullable=False),
            sa.Column("start_time", sa.Time(), nullable=False),
            sa.Column("end_time", sa.Time(), nullable=False),
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint("weekday BETWEEN 0 AND 5", name=op.f("ck_sales_rep_working_hours_weekday")),
            sa.CheckConstraint("start_time < end_time", name=op.f("ck_sales_rep_working_hours_span")),
            sa.CheckConstraint("start_time >= time '06:00' AND end_time <= time '20:00'", name=op.f("ck_sales_rep_working_hours_bounds")),
            sa.ForeignKeyConstraint(["admin_user_id"], ["admin_users.id"], name=op.f("fk_sales_rep_working_hours_admin_user_id_admin_users"),
                                    ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_rep_working_hours")),
            sa.UniqueConstraint("admin_user_id", "weekday", name=op.f("uq_sales_rep_working_hours_admin_weekday")),
        )
    _add_check("sales_appointments", "ck_sales_appointments_timezone_sast", "timezone = 'Africa/Johannesburg'")

    # The exclusion constraint needs btree_gist (uuid equality inside a GiST index). Try to install it; if the role may
    # not (managed Postgres without the privilege) carry on WITHOUT the constraint: the per-rep advisory lock in
    # calendar.lock_rep is then the only guard against a double booking.
    op.execute("DO $$ BEGIN CREATE EXTENSION IF NOT EXISTS btree_gist; EXCEPTION WHEN OTHERS THEN "
               "RAISE NOTICE 'btree_gist could not be installed (%): ex_sales_appointments_rep_no_overlap NOT created, the advisory "
               "lock remains the only double-booking guard', SQLERRM; END $$")
    if op.get_context().as_sql:
        return
    have_ext = _bind().execute(sa.text("SELECT 1 FROM pg_extension WHERE extname = 'btree_gist'")).first() is not None
    if not have_ext or _has_constraint("ex_sales_appointments_rep_no_overlap"):
        return
    clash = _bind().execute(sa.text(
        "SELECT count(*) FROM sales_appointments a JOIN sales_appointments b ON a.id < b.id "
        f"AND coalesce(a.assigned_admin_user_id, {_NIL}) = coalesce(b.assigned_admin_user_id, {_NIL}) "
        "AND a.status IN ('PENDING_REQUEST', 'CONFIRMED') AND b.status IN ('PENDING_REQUEST', 'CONFIRMED') "
        "AND tstzrange(a.start_at, a.end_at, '[)') && tstzrange(b.start_at, b.end_at, '[)')")).scalar_one()
    if clash:
        raise RuntimeError(f"{clash} overlapping live appointment pair(s) exist for the same rep: cancel or move them, then re-run "
                           "the migration (it will not change appointments by itself)")
    op.execute(
        'ALTER TABLE sales_appointments ADD CONSTRAINT "ex_sales_appointments_rep_no_overlap" EXCLUDE USING gist ('
        f"(coalesce(assigned_admin_user_id, {_NIL})) WITH =, tstzrange(start_at, end_at, '[)') WITH &&) "
        "WHERE (status IN ('PENDING_REQUEST', 'CONFIRMED'))")


def _downgrade_d() -> None:
    op.execute('ALTER TABLE sales_appointments DROP CONSTRAINT IF EXISTS "ex_sales_appointments_rep_no_overlap"')
    _drop_check("sales_appointments", "ck_sales_appointments_timezone_sast")
    op.execute("DROP TABLE IF EXISTS sales_rep_working_hours")


# ── upgrade / downgrade ──────────────────────────────────────────────────────

def upgrade() -> None:
    _PENDING_CONSTRAINTS.clear()
    _PENDING_INDEXES.clear()
    _PENDING_UNIQUE.clear()
    _upgrade_a()
    _upgrade_b()
    _upgrade_c()
    _upgrade_d()
    # the settings singleton is seeded by 0087; re-seed idempotently so a GET never needs to create it
    op.execute(
        "INSERT INTO sales_settings (id, emergency_stop, calling_window, public_holidays, daily_call_cap, "
        "monthly_budget_cap_cents, max_call_seconds, transcript_retention_days, unconsented_lead_retention_days, "
        "recording_enabled, leave_voicemail, follow_up_rules, cost_profile, created_at, updated_at) "
        "VALUES (1, false, '{}'::jsonb, '[]'::jsonb, 100, 100000, 480, 90, 365, false, false, '{}'::jsonb, "
        "'twilio_deepgram_azure_mini', now(), now()) ON CONFLICT (id) DO NOTHING"
    )
    validate_constraints_and_build_indexes(tuple(_PENDING_CONSTRAINTS), tuple(_PENDING_INDEXES))
    _build_unique_indexes()


def _guard_downgrade() -> None:
    """The downgrade is DESTRUCTIVE: it drops sales_lead_notes, sales_qualifications and sales_rep_working_hours (their data is
    lost) and writes the free text back as PLAINTEXT. Refuse it outside development/test unless it is explicitly allowed."""
    if op.get_context().as_sql:
        return
    if os.environ.get("ENVIRONMENT", "") in ("development", "test"):
        return
    if os.environ.get("SALES_0088_ALLOW_DESTRUCTIVE_DOWNGRADE") == "1":
        return
    raise RuntimeError(
        "Refusing to downgrade 0058c_sales_crm_qualification outside development/test: it deletes the notes/timeline, "
        "qualification and rep working-hours tables and writes personal data back as plaintext. Take a backup, then set "
        "SALES_0088_ALLOW_DESTRUCTIVE_DOWNGRADE=1 if you really mean it."
    )


def downgrade() -> None:
    _guard_downgrade()
    _downgrade_d()
    _downgrade_c()
    _downgrade_b()
    _downgrade_a()
