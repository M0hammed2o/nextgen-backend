"""Model <-> migration drift guard for the Mia / sales tables: every CHECK constraint declared on a model exists, under
the same name, in the migrated database (and vice versa). Added 2026-12-15 after a model edit put the e-mail campaign
gate on sales_calls in the model only - the database was right, the model was not, and no test noticed."""
from __future__ import annotations

from sqlalchemy import CheckConstraint, text

import shared.models  # noqa: F401  (registers every model on Base.metadata)
from shared.models.base import Base

PREFIXES = ("sales_", "mia_", "marketing_enquir")
# Known, recorded name drift (KNOWN_BUGS BUG-0297, Low): migration 0058a passed already-prefixed names through the naming
# convention, so the database names are double-prefixed (one truncated with a hash). The CHECK definitions are identical
# to the model's. Model name -> database name. Anything NOT listed here must match exactly.
KNOWN_NAME_DRIFT = {
    "ck_marketing_enquiries_ack_status": "ck_marketing_enquiries_ck_marketing_enquiries_ack_status",
    "ck_marketing_enquiries_notify_status": "ck_marketing_enquiries_ck_marketing_enquiries_notify_status",
    "ck_marketing_enquiries_consent_timestamped": "ck_marketing_enquiries_ck_marketing_enquiries_consent_t_f2c1",
}


async def test_check_constraints_match_between_models_and_database(db):
    problems = []
    for t in Base.metadata.sorted_tables:
        if not t.name.startswith(PREFIXES):
            continue
        model = {c.name for c in t.constraints if isinstance(c, CheckConstraint) and c.name}
        model = {n if str(n).startswith("ck_") else f"ck_{t.name}_{n}" for n in model}
        model = {KNOWN_NAME_DRIFT.get(n, n) for n in model}
        rows = (await db.execute(text("SELECT conname FROM pg_constraint WHERE contype = 'c' AND conrelid = to_regclass(:t)"),
                                 {"t": f"public.{t.name}"})).scalars().all()
        dbset = {r for r in rows if not r.endswith("_not_null")}
        if model - dbset:
            problems.append(f"{t.name}: in model only {sorted(model - dbset)}")
        if dbset - model:
            problems.append(f"{t.name}: in database only {sorted(dbset - model)}")
    assert problems == []
