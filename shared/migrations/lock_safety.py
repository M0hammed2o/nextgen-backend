"""Lock-safety helpers for Alembic migrations on hot tables (orders, order_items, ...).

Why this exists (docs/MIGRATION_LOCK_SAFETY.md): `start.sh` runs `alembic upgrade head`
on boot while the previous instance is still serving sales. A plain
`ADD CONSTRAINT ... CHECK/FOREIGN KEY` scans the whole table while holding a lock that
blocks writes (CHECK: ACCESS EXCLUSIVE, blocks reads too; FK: SHARE ROW EXCLUSIVE), and a
plain `CREATE INDEX` holds SHARE (blocks writes) for the whole build.

Pattern for a hot table, inside one revision:
  1. in the revision's transaction: add the constraint `NOT VALID` (catalog-only, instant);
  2. then, at the END of upgrade(), in an autocommit block: `VALIDATE CONSTRAINT`
     (SHARE UPDATE EXCLUSIVE: reads and writes keep flowing) and
     `CREATE INDEX CONCURRENTLY`.
The autocommit block commits the revision's transaction first, so the short ACCESS
EXCLUSIVE locks from step 1 are released before the long scan/build starts.

Retry safety: if a revision fails after that commit, alembic has not stamped it, so a
re-run starts at the top again. Revisions that use the pattern therefore guard their
transactional part with `column_exists(...)` and finish with the idempotent steps below.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


def column_exists(table: str, column: str) -> bool:
    """True when `table.column` is already in the database. Always False in offline
    (--sql) mode, where no connection exists and the full script must be emitted."""
    if op.get_context().as_sql:
        return False
    insp = sa.inspect(op.get_bind())
    return any(c["name"] == column for c in insp.get_columns(table))


def add_check_not_valid(name: str, table: str, condition: str) -> None:
    """ADD CONSTRAINT ... CHECK (...) NOT VALID. Takes ACCESS EXCLUSIVE only for the
    catalog update (no table scan). Pair with `validate_constraints` at the end of upgrade()."""
    op.execute(f'ALTER TABLE {table} ADD CONSTRAINT "{name}" CHECK ({condition}) NOT VALID')


def add_fk_not_valid(name: str, table: str, column: str, ref_table: str, ref_column: str, ondelete: str) -> None:
    """ADD CONSTRAINT ... FOREIGN KEY ... NOT VALID (no scan of `table`)."""
    op.execute(
        f'ALTER TABLE {table} ADD CONSTRAINT "{name}" FOREIGN KEY ({column}) '
        f"REFERENCES {ref_table} ({ref_column}) ON DELETE {ondelete} NOT VALID"
    )


def validate_constraints_and_build_indexes(
    constraints: tuple[tuple[str, str], ...] = (),
    indexes: tuple[tuple[str, str, str, str | None], ...] = (),
) -> None:
    """Run the long, non-blocking steps outside any transaction. Idempotent.

    constraints: (table, constraint_name)
    indexes:     (index_name, table, "col1, col2", partial_where_or_None)
    """
    with op.get_context().autocommit_block():
        # A CONCURRENTLY build has to wait for older transactions to finish; that wait is
        # a lock wait, so the per-transaction lock_timeout must not apply to it.
        op.execute("SET lock_timeout = 0")
        try:
            for table, name in constraints:
                op.execute(f'ALTER TABLE {table} VALIDATE CONSTRAINT "{name}"')
            for index_name, table, cols, where in indexes:
                # An interrupted CONCURRENTLY build leaves an INVALID index of this name,
                # and IF NOT EXISTS would then silently skip it. Drop it first.
                if not op.get_context().as_sql and op.get_bind().execute(
                    sa.text(
                        "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE c.relname = :n AND NOT i.indisvalid"
                    ),
                    {"n": index_name},
                ).first():
                    op.execute(f'DROP INDEX CONCURRENTLY "{index_name}"')
                where_sql = f" WHERE {where}" if where else ""
                op.execute(
                    f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{index_name}" ON {table} ({cols}){where_sql}'
                )
        finally:
            op.execute("RESET lock_timeout")
