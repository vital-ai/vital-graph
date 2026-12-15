#!/usr/bin/env python3
"""One search / fuzzy mapping per (index_name, mapping_type, type_uri) on existing spaces.

New spaces get the unique indexes from the schema's own statements
(`sparql_sql_schema.mapping_key_index_sql`):

  * `uq_{space}_search_mapping_key` on `{space}_search_mapping`;
  * `uq_{space}_fuzzy_mapping_key`  on `{space}_fuzzy_mapping`;

both on (index_name, mapping_type, COALESCE(type_uri, '')).

A space that predates them may hold duplicates (a re-run of a manual
`POST /search-mappings` sequence created one per run). Per space, in ONE
transaction, with both mapping tables locked against writes:

  * SEARCH duplicates: search-text resolution only ever uses the lowest
    mapping_id of an identity, so the others are unreachable. Their index
    associations (`{space}_search_mapping_index`, used by KGQuery alias
    resolution) are moved onto the kept mapping, then they are deleted
    (their properties go with them). No search result changes.
  * FUZZY duplicates: the space's fuzzy index is the UNION of its enabled
    mappings, so a duplicate's properties are in use. They are merged into the
    kept (lowest-id) mapping (a property already there keeps its role and
    ordinal), the kept mapping is enabled if any of the group was, then the
    others are deleted. Reported per group; the fuzzy settings (shingle_k, ...)
    come from the lowest enabled mapping id, which a merge can change only if
    the kept mapping was disabled.
  * then the unique indexes are created.

RUN IT AFTER THE NEW SERVER IS SERVING (0.0.51 or later), not before.
  * The new code needs no migration first. It serializes mapping creates under
    an advisory lock and returns an existing mapping instead of inserting, so an
    unmigrated space gets no NEW duplicates. The index then makes that hold for
    any writer.
  * The OLD code inserts on every mapping create. With the unique indexes in
    place while an old server is still running, a repeated create there hits
    the index and fails with a 500. That is unlikely, but avoided by this order.
  * The result is the same in either order; only that window differs.

Idempotent -- a space with both indexes and no duplicates is skipped.

RUN AS THE TABLES' OWNER, which on production is the app role, not the RDS
master: objects the master creates are unreadable by `vitalgraph_user`.

DEFAULT IS A DRY RUN.

    python scripts/migrate_mapping_key_unique.py --all
    python scripts/migrate_mapping_key_unique.py --space lead_prod --apply
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

# The repo root ahead of site-packages: an installed copy resolves a different
# cluster (see `migrate_quad_ctx_pred_index.py`).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from devtools.target import add_pg_arguments, describe_target  # noqa: E402
from vitalgraph.db.sparql_sql.space_names import space_id_for_prefix, space_prefix  # noqa: E402
from vitalgraph.db.sparql_sql.space_storage_key import load_storage_keys  # noqa: E402

logger = logging.getLogger("migrate_mapping_key_unique")

KINDS = ("search", "fuzzy")

_GROUPS_SQL = """
SELECT index_name, mapping_type, type_uri,
       array_agg(mapping_id ORDER BY mapping_id) AS ids,
       array_agg(enabled ORDER BY mapping_id)    AS enabled
FROM {t}
GROUP BY index_name, mapping_type, type_uri
HAVING count(*) > 1
ORDER BY 1, 2, 3
"""
# GROUP BY treats NULLs as equal, as the unique index's COALESCE does.


async def _exists(conn, name: str) -> bool:
    return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)


async def plan(conn, space_id: str) -> dict:
    """Per kind: the duplicate groups and whether the unique index is missing."""
    p = space_prefix(space_id)
    out = {}
    for kind in KINDS:
        table = f"{p}_{kind}_mapping"
        if not await _exists(conn, table):
            continue
        groups = [dict(r) for r in await conn.fetch(_GROUPS_SQL.format(t=table))]
        need_index = not await _exists(conn, f"uq_{p}_{kind}_mapping_key")
        if groups or need_index:
            out[kind] = {"table": table, "groups": groups, "need_index": need_index}
    return out


async def apply(conn, space_id: str, todo: dict) -> None:
    from vitalgraph.db.sparql_sql.sparql_sql_schema import mapping_key_index_sql
    p = space_prefix(space_id)
    index_sql = {k: s for k, s in zip(KINDS, mapping_key_index_sql(space_id))}
    async with conn.transaction():
        # The mapping tables are tiny; hold off writers while merging.
        await conn.execute("SET LOCAL lock_timeout = '60s'")
        await conn.execute("SET LOCAL statement_timeout = '300s'")
        for kind, item in todo.items():
            await conn.execute(f"LOCK TABLE {item['table']} IN SHARE ROW EXCLUSIVE MODE")
        for kind, item in todo.items():
            # Re-read under the lock: what plan() saw may have changed.
            groups = [dict(r) for r in await conn.fetch(_GROUPS_SQL.format(t=item["table"]))]
            for g in groups:
                keep, drop = g["ids"][0], g["ids"][1:]
                if kind == "search":
                    smi = f"{p}_search_mapping_index"
                    if await _exists(conn, smi):
                        await conn.execute(
                            f"INSERT INTO {smi} (mapping_id, index_type, index_name) "
                            f"SELECT $1, index_type, index_name FROM {smi} WHERE mapping_id = ANY($2::int[]) "
                            f"ON CONFLICT (mapping_id, index_type, index_name) DO NOTHING", keep, drop)
                else:
                    await conn.execute(
                        f"INSERT INTO {p}_fuzzy_mapping_property (mapping_id, property_uri, property_role, ordinal) "
                        f"SELECT $1, property_uri, property_role, ordinal FROM {p}_fuzzy_mapping_property "
                        f"WHERE mapping_id = ANY($2::int[]) ORDER BY mapping_id, ordinal, property_id "
                        f"ON CONFLICT (mapping_id, property_uri) DO NOTHING", keep, drop)
                    if any(g["enabled"]) and not g["enabled"][0]:
                        await conn.execute(f"UPDATE {item['table']} SET enabled = TRUE WHERE mapping_id = $1", keep)
                        logger.info("    fuzzy mapping %d enabled (a merged duplicate was): the space's "
                                    "fuzzy settings may now come from it", keep)
                await conn.execute(f"DELETE FROM {item['table']} WHERE mapping_id = ANY($1::int[])", drop)
            await conn.execute(index_sql[kind])


def describe(todo: dict) -> str:
    parts = []
    for kind, item in todo.items():
        for g in item["groups"]:
            parts.append(f"{kind} {g['index_name']}/{g['mapping_type']}/{g['type_uri'] or '-'}: "
                         f"keep {g['ids'][0]}, merge+drop {g['ids'][1:]}")
        if item["need_index"]:
            parts.append(f"{kind}: create unique index")
    return "; ".join(parts)


async def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--space", action="append")
    g.add_argument("--all", action="store_true")
    ap.add_argument("--apply", action="store_true",
                    help="merge duplicates and create the indexes (default is a dry run)")
    add_pg_arguments(ap)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(f"\U0001F5C4  target: {describe_target(a)}", flush=True)
    logger.info("%s", "APPLY" if a.apply else "DRY RUN")

    import asyncpg
    conn = await asyncpg.connect(host=a.host, port=a.port, database=a.database,
                                 user=a.user, password=a.password or None)
    await load_storage_keys(conn)
    try:
        spaces = ([space_id_for_prefix(r[0]) for r in await conn.fetch(
            "SELECT regexp_replace(tablename, '_rdf_quad$', '') FROM pg_tables "
            "WHERE schemaname='public' AND tablename LIKE '%\\_rdf\\_quad' "
            "ORDER BY 1")] if a.all else a.space)
        pending = done = dup_rows = 0
        for sp in spaces:
            todo = await plan(conn, sp)
            if not todo:
                continue
            pending += 1
            dup_rows += sum(len(gr["ids"]) - 1 for it in todo.values() for gr in it["groups"])
            logger.info("%s: %s", sp, describe(todo))
            if a.apply:
                await apply(conn, sp, todo)
                done += 1
        logger.info("\n%d of %d space(s) %s; %d duplicate mapping row(s)", done if a.apply else pending,
                    len(spaces), "migrated" if a.apply else "need migration", dup_rows)
        if not a.apply and pending:
            logger.info("Dry run. Re-run with --apply.")
    finally:
        await conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
