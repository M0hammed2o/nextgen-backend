"""Owner-run BUG-0293 hardening. See shared/platform_rls.py for what it does and why it is not a migration.

    python scripts/platform_rls_hardening.py audit                     # read-only, catalogue only, default
    python scripts/platform_rls_hardening.py apply --confirm --manifest out.json     # pre-flight + apply, ONE transaction
    python scripts/platform_rls_hardening.py rollback --confirm --manifest out.json  # disable RLS only where apply enabled it

Optional, NOT reversible by rollback: `--revoke-public-execute` also revokes function EXECUTE from PUBLIC (closes RPC
access the API roles inherit through PUBLIC) after pre-flight P3 finds no other caller in the catalogue.

DATABASE_URL comes from the environment (never from the command line). Use the application's own role:
P1 requires it to own the tables. `--allow-role NAME` (repeatable) accepts a non-API role that reads public
tables, only after you have confirmed what that role is used for.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from shared import platform_rls as pr  # noqa: E402


def _url() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        sys.exit("DATABASE_URL is not set")
    return url.replace("postgresql://", "postgresql+asyncpg://", 1) if url.startswith("postgresql://") else url


async def audit(conn) -> dict:
    out = {}
    for label, q in pr.AUDIT_QUERIES.items():
        out[label] = (await conn.execute(text(q))).scalar_one()
    return out


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["audit", "apply", "rollback"], nargs="?", default="audit")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--allow-role", action="append", default=[])
    ap.add_argument("--manifest", help="apply: where to write the list of tables it enables RLS on; rollback: that file")
    ap.add_argument("--revoke-public-execute", action="store_true")
    a = ap.parse_args()
    if a.action != "audit" and not a.confirm:
        print("refusing: pass --confirm for", a.action)
        return 2
    if a.action != "audit" and not a.manifest:
        print("refusing: pass --manifest FILE (apply writes it, rollback reads it)")
        return 2
    import json
    tables = json.load(open(a.manifest, encoding="utf-8")) if a.action == "rollback" else None
    eng = create_async_engine(_url())
    try:
        async with eng.begin() as conn:     # one transaction: any failure changes nothing
            if a.action == "audit":
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            before = await audit(conn)
            for k, v in before.items():
                print(f"{k:36} {v}")
            if a.action == "apply":
                await conn.execute(text(pr.preflight_sql(tuple(a.allow_role))))
                if a.revoke_public_execute:
                    await conn.execute(text(pr.p3_sql()))
                enabled = (await conn.execute(text(pr.MANIFEST_SQL))).scalar_one()
                await conn.execute(text(pr.APPLY_SQL))
                if a.revoke_public_execute:
                    await conn.execute(text(pr.REVOKE_PUBLIC_EXECUTE_SQL))
                with open(a.manifest, "w", encoding="utf-8") as f:     # written before commit; a failed commit leaves a superset
                    json.dump(enabled, f, indent=1)
                print(f"manifest: {len(enabled)} tables -> {a.manifest}")
            elif a.action == "rollback":
                await conn.execute(text(pr.rollback_sql(tables)))
            if a.action != "audit":
                after = await audit(conn)
                print("--- after", a.action)
                for k in ("tables_without_rls", "api_readable_relations", "api_executable_functions", "public_executable_functions"):
                    print(f"{k:36} {after[k]}")
    finally:
        await eng.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
