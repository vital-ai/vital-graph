"""Remove the KGEntityType and KGFrameType kgtype_default search mappings.

WHAT. Older versions gave every space with KG type search four mappings: a
base one (hasName + hasKGraphDescription), KGSlotType, and KGEntityType /
KGFrameType overrides that each added hasKGEntityTypeDescription /
hasKGFrameTypeDescription. The ontology declares those two properties on
instances (KGEntity, KGFrame), not on the type classes, and VitalSigns refuses
them on a type object, so the overrides indexed exactly what the base mapping
does. New spaces get only the base and KGSlotType mappings. This deletes the
two overrides, with their property and index-routing rows, in every space
on the database (`kg_impl.kgtype_index_setup.remove_redundant_type_mappings`).

SEARCH RESULTS. An override as older versions created it changes nothing when
removed. One an operator customised (other properties, weights or settings)
indexed different text; the script then queues the space's KG types for
re-indexing, in the same transaction, and says so.

ORDER. Run it after the new server is serving. The old server counts four
mappings for readiness, so on a space without the overrides it reports KG type
search as not set up, and its search-setup call would create them again.
`POST /api/kgtypes/search-setup` on the new server does the same removal for
the one space it is called on.

IDEMPOTENT. A re-run finds nothing. One short transaction per space.

    python -m vitalgraph.db.migrations.migrate_kgtype_redundant_mappings \\
        --dsn postgresql://... [--apply] [--lock-timeout 10s]
"""
from __future__ import annotations

import argparse
import asyncio
import sys


async def run(dsn: str, apply: bool, lock_timeout: str) -> int:
    import asyncpg
    from vitalgraph.db.sparql_sql.space_names import space_prefix
    from vitalgraph.db.sparql_sql.space_storage_key import load_storage_keys
    from vitalgraph.kg_impl.kgtype_index_setup import (
        _enqueue_existing_types, plan_redundant_type_mappings,
        remove_redundant_type_mappings)

    conn = await asyncpg.connect(dsn)
    failed = 0
    try:
        await conn.execute(f"SET lock_timeout = '{lock_timeout}'")
        await load_storage_keys(conn)
        todo = []
        for (space_id,) in await conn.fetch("SELECT space_id FROM space ORDER BY 1"):
            if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL",
                                       f"{space_prefix(space_id)}_search_mapping"):
                continue
            plan = await plan_redundant_type_mappings(conn, space_id)
            if plan["mapping_ids"]:
                todo.append((space_id, plan))
        print(f"{len(todo)} space(s) have {sum(len(p['mapping_ids']) for _, p in todo)} "
              f"redundant KGEntityType/KGFrameType mapping(s)")
        for space_id, plan in todo:
            note = ("customised: types will be re-indexed" if plan["text_changed"]
                    else "same text as the base mapping")
            print(f"  {'' if apply else 'WOULD '}DELETE {len(plan['mapping_ids'])} "
                  f"in {space_id} ({note})")
            if not apply:
                continue
            try:
                async with conn.transaction():
                    r = await remove_redundant_type_mappings(conn, space_id)
                    if r["text_changed"]:
                        n = await _enqueue_existing_types(conn, space_id)
                        print(f"    queued {n} type object(s) for re-indexing")
            except Exception as e:
                failed += 1
                print(f"  FAILED  {space_id}: {e}")
        if todo and not apply:
            print("\nre-run with --apply")
        if failed:
            print(f"\n{failed} space(s) failed; re-run to retry them")
        return 1 if failed else 0
    finally:
        await conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--lock-timeout", default="10s",
                    help="per-statement wait for a lock (default 10s)")
    a = ap.parse_args()
    if not a.lock_timeout.replace(" ", "").isalnum():
        ap.error(f"invalid timeout {a.lock_timeout!r}")
    return asyncio.run(run(a.dsn, a.apply, a.lock_timeout))


if __name__ == "__main__":
    sys.exit(main())
