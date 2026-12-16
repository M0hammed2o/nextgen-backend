"""Owner-run BUG-0293 hardening. See shared/platform_rls.py for what it does and why it is not a migration.

    python scripts/platform_rls_hardening.py audit                                       # read-only, catalogue only (default)
    python scripts/platform_rls_hardening.py snapshot --manifest privileges.json         # read-only: record every privilege
    python scripts/platform_rls_hardening.py apply --dry-run --manifest plan.json        # do it, record the diff, ROLL BACK
    python scripts/platform_rls_hardening.py apply --confirm --manifest out.json         # pre-flight + apply, ONE transaction
    python scripts/platform_rls_hardening.py rollback --confirm --manifest out.json      # restore exactly what apply removed

The manifest (version 2) holds the full before/after privilege snapshots and, for every change, the statement that
restores it. Rollback replays only those statements (never on the Mia/contact/sales tables, which their migrations
harden), re-snapshots, and refuses to commit unless every touched object matches its before-apply state - so it
restores the original access without opening anything that was not open before. `rollback --rls-only` restores RLS
state but keeps the API grants revoked. Version-1 manifests (a plain table list) still roll back RLS only.

`--revoke-public-execute` (opt-in, after pre-flight P3) also revokes function EXECUTE from PUBLIC. It is recorded in
the manifest like every other change and rollback restores it, but other callers can break while it is in force:
do not use it on production without the owner's explicit approval.

DATABASE_URL comes from the environment (never from the command line). Use the application's own role: P1 requires
it to own the tables. `--allow-role NAME` (repeatable) accepts a non-API role that reads public tables, only after
you have confirmed what that role is used for. No data row is ever read.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from shared import platform_rls as pr  # noqa: E402


class RollbackMismatch(RuntimeError):
    pass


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


async def snapshot(conn) -> dict:
    v = (await conn.execute(text(pr.SNAPSHOT_SQL))).scalar_one()
    return v if isinstance(v, dict) else json.loads(v)


def _write(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, default=str)


async def run(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["audit", "snapshot", "apply", "rollback"], nargs="?", default="audit")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="apply: record what would change, then roll back")
    ap.add_argument("--rls-only", action="store_true", help="rollback: restore RLS state only, keep API grants revoked")
    ap.add_argument("--allow-role", action="append", default=[])
    ap.add_argument("--manifest", help="snapshot/apply: file to write; rollback: the manifest apply wrote")
    ap.add_argument("--revoke-public-execute", action="store_true")
    a = ap.parse_args(argv)
    if a.action in ("apply", "rollback") and not (a.confirm or (a.action == "apply" and a.dry_run)):
        print("refusing: pass --confirm for", a.action, "(or apply --dry-run)")
        return 2
    if a.action != "audit" and not a.manifest:
        print("refusing: pass --manifest FILE")
        return 2
    manifest = json.load(open(a.manifest, encoding="utf-8")) if a.action == "rollback" else None
    if a.action == "rollback" and isinstance(manifest, dict) and manifest.get("kind") != "applied":
        print("refusing: this manifest is not from a committed apply")
        return 2
    eng = create_async_engine(_url())
    try:
        async with eng.connect() as conn:
            trans = await conn.begin()          # one transaction: any failure (or a dry run) changes nothing
            try:
                if a.action in ("audit", "snapshot"):
                    await conn.execute(text("SET TRANSACTION READ ONLY"))
                for k, v in (await audit(conn)).items():
                    print(f"{k:36} {v}")
                role = (await conn.execute(text("SELECT current_user"))).scalar_one()
                if a.action == "snapshot":
                    snap = await snapshot(conn)
                    _write(a.manifest, {"version": 2, "kind": "snapshot", "taken_at": datetime.now(timezone.utc),
                                        "role": role, "snapshot": snap})
                    print(f"snapshot: {sum(len(snap[k]) for k in ('rel', 'col', 'fn', 'dacl'))} privileges -> {a.manifest}")
                elif a.action == "apply":
                    before = await snapshot(conn)
                    await conn.execute(text(pr.preflight_sql(tuple(a.allow_role))))
                    if a.revoke_public_execute:
                        await conn.execute(text(pr.p3_sql()))
                    await conn.execute(text(pr.APPLY_SQL))
                    if a.revoke_public_execute:
                        await conn.execute(text(pr.REVOKE_PUBLIC_EXECUTE_SQL))
                    after = await snapshot(conn)
                    d = pr.diff(before, after)
                    _write(a.manifest, {"version": 2, "kind": "dry-run" if a.dry_run else "applied",
                                        "applied_at": datetime.now(timezone.utc), "role": role,
                                        "database": (await conn.execute(text("SELECT current_database()"))).scalar_one(),
                                        "revoke_public_execute": a.revoke_public_execute,
                                        "before": before, "after": after, **d})
                    counts: dict[str, int] = {}
                    for c in d["changes"]:
                        counts[c["type"]] = counts.get(c["type"], 0) + 1
                    print(f"{'DRY RUN - nothing committed. ' if a.dry_run else ''}{len(d['changes'])} changes {counts} -> {a.manifest}")
                elif a.action == "rollback":
                    if isinstance(manifest, list):                       # version-1 manifest: table names only
                        await conn.execute(text(pr.rollback_sql(manifest)))
                    else:
                        stmts = pr.restore_statements(manifest)
                        if a.rls_only:
                            stmts = [s for s in stmts if "DISABLE ROW LEVEL SECURITY" in s]
                        for s in stmts:
                            await conn.execute(text(s))
                        if not a.rls_only:
                            problems = pr.residual(manifest["before"], await snapshot(conn), manifest)
                            if problems:
                                raise RollbackMismatch("rollback did not reproduce the before-apply state: " + "; ".join(problems[:20]))
                        print(f"rollback: {len(stmts)} statements replayed" + ("" if a.rls_only else
                              "; every touched object matches the before-apply snapshot"))
                if a.action != "audit":
                    after_a = await audit(conn)
                    print("--- after", a.action)
                    for k in ("tables_without_rls", "api_readable_relations", "api_executable_functions", "public_executable_functions"):
                        print(f"{k:36} {after_a[k]}")
                if a.dry_run or a.action in ("audit", "snapshot"):
                    await trans.rollback()
                else:
                    await trans.commit()
            except BaseException:
                if trans.is_active:
                    await trans.rollback()
                raise
    finally:
        await eng.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
