"""
Re-hash the Mia lookup hashes after rotating SALES_LOOKUP_HMAC_KEY (docs/SALES_ASSISTANT_COMPLIANCE.md section 7).

Why this exists: sales_leads.phone_hash / email_hash and sales_suppressions.phone_hash / email_hash are HMACs of the
number / address under SALES_LOOKUP_HMAC_KEY. Rotating the key makes every existing hash unmatchable, which would
silently un-suppress people. Each row therefore carries `hmac_key_id`, and during a rotation the app looks up under
BOTH keys. This script finishes the rotation:

  * leads: the number / address is stored encrypted, so it is decrypted and re-hashed under the current key.
  * suppressions: only a hash is kept (by design), so a suppression can only be re-hashed when a lead still holds the
    number. Suppressions that cannot be re-hashed (the lead was erased, or the entry came from a registry file) are
    REPORTED, and the previous key must stay configured for them - or re-import the source list (e.g. the registry
    CSV) under the new key and then remove the old rows.

Usage (dry run is the default; nothing is written without --apply):

    export DATABASE_URL=postgresql+asyncpg://...            # the database to migrate
    export CREDENTIALS_ENCRYPTION_KEY=...                   # the platform Fernet key
    export SALES_LOOKUP_HMAC_KEY=<new key>      SALES_LOOKUP_HMAC_KEY_ID=v2
    export SALES_LOOKUP_HMAC_KEY_PREVIOUS=<old key>  SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID=v1
    python -m scripts.sales_rehash_lookup_hashes            # report
    python -m scripts.sales_rehash_lookup_hashes --apply    # do it

The script prints counts only: never a number, an address or a hash. Take a database backup before --apply.
Only when its report shows "suppressions still under an older key: 0" may SALES_LOOKUP_HMAC_KEY_PREVIOUS be removed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from admin_api.app.sales import identity
from shared.models.sales_assistant import SalesLead, SalesSuppression


async def run(apply: bool) -> dict:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL is required")
    identity.assert_configured()
    current = identity.current_key_id()
    engine = create_async_engine(url)
    report = {"current_key_id": current, "apply": apply, "leads_rehashed": 0, "suppressions_rehashed": 0,
              "suppressions_dropped_as_duplicates": 0, "suppressions_still_under_older_key": 0}
    try:
        async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as db:
            remap_phone: dict[str, str] = {}
            remap_email: dict[str, str] = {}
            leads = (await db.execute(select(SalesLead).where(SalesLead.hmac_key_id != current))).scalars().all()
            for lead in leads:
                ph = identity.dec(lead.phone_enc) if lead.phone_enc else None
                em = identity.dec(lead.email_enc) if lead.email_enc else None
                if ph and lead.phone_hash:
                    remap_phone[lead.phone_hash] = identity.phone_hash(ph)
                if em and lead.email_hash:
                    remap_email[lead.email_hash] = identity.email_hash(em)
                if apply:
                    lead.phone_hash = identity.phone_hash(ph) if ph else None
                    lead.email_hash = identity.email_hash(em) if em else None
                    lead.hmac_key_id = current
                report["leads_rehashed"] += 1
            if apply:
                await db.flush()
            sups = (await db.execute(select(SalesSuppression).where(SalesSuppression.hmac_key_id != current))).scalars().all()
            for sup in sups:
                new_phone = remap_phone.get(sup.phone_hash) if sup.phone_hash else None
                new_email = remap_email.get(sup.email_hash) if sup.email_hash else None
                if (sup.phone_hash and not new_phone) or (sup.email_hash and not new_email):
                    report["suppressions_still_under_older_key"] += 1
                    continue
                if apply:
                    clash = None
                    for col, val in ((SalesSuppression.phone_hash, new_phone), (SalesSuppression.email_hash, new_email)):
                        if val:
                            clash = (await db.execute(select(SalesSuppression.id).where(col == val, SalesSuppression.id != sup.id))).scalar_one_or_none() or clash
                    if clash:
                        await db.delete(sup)         # the current-key entry already exists: this one is redundant
                        report["suppressions_dropped_as_duplicates"] += 1
                    else:
                        await db.execute(update(SalesSuppression).where(SalesSuppression.id == sup.id).values(
                            phone_hash=new_phone, email_hash=new_email, hmac_key_id=current))
                        report["suppressions_rehashed"] += 1
                else:
                    report["suppressions_rehashed"] += 1
            if apply:
                await db.commit()
            else:
                await db.rollback()
    finally:
        await engine.dispose()
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--apply", action="store_true", help="write the changes (default: report only)")
    r = asyncio.run(run(ap.parse_args().apply))
    for k, v in r.items():
        print(f"{k}: {v}")
    if r["suppressions_still_under_older_key"]:
        print("NOTE: keep SALES_LOOKUP_HMAC_KEY_PREVIOUS configured, or re-import the source list under the new key.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
