"""FTS field weighting: add its two columns and the weighted tsv trigger.

WHAT. For every space on the database:

  * `{space}_search_mapping_property` gets `weight CHAR(1)` (A-D, NULL = D);
  * every FTS data table `{space}_fts_{index}` gets `search_text_weighted
    TEXT[]`, and its tsv trigger is replaced by one that reads it
    (`vitalgraph/db/sparql_sql/fts_weights.py`);
  * the entity registry's `entity_registry_fts_entity`, if this database has
    one, gets the same column and trigger (name A, aliases B). Its rows
    re-rank at the registry's next vector rebuild or per-entity sync.

CHANGES NO RANKING ON ITS OWN. Both columns start NULL. A NULL
`search_text_weighted` makes the new trigger compute exactly the old tsvector,
and no stored tsvector is rewritten. Weights take effect when a mapping
property is given one and the index is re-populated (KG type search: the
`POST /api/kgtypes/search-setup` call sets its default weights and re-queues
the types).

A server that runs before this step indexes unweighted and logs that the step
is missing; setting a weight through the API is refused with its name. So it
can run before or after a deploy, but run it on every install.

ROLLBACK-SAFE. The trigger uses a row's weighted texts only while their
fingerprint matches its `search_text`, so an older server that rewrites
`search_text` alone gets the row re-indexed from that text, not ranked by stale
weighted texts. Nothing to undo before a rollback.

IDEMPOTENT. A table that has its column, and a trigger whose body already
checks the fingerprint, is reported `ok` and left alone. A weighted trigger
from before the fingerprint is replaced. Each table is altered in its own short
transaction. `ADD COLUMN` without a default is a catalog change, but it still
needs a brief ACCESS EXCLUSIVE lock, so `--lock-timeout` bounds the wait and a
table that times out is reported and can be retried by re-running.

    python -m vitalgraph.db.migrations.migrate_fts_field_weights \\
        --dsn postgresql://... [--apply] [--lock-timeout 10s]
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from typing import List, Tuple

_PROP_SUFFIX = "_search_mapping_property"
_REGISTRY_SUFFIX = "_fts_index"


async def _tables(conn, suffix: str) -> List[str]:
    pattern = "%" + suffix.replace("_", "\\_")
    rows = await conn.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relname LIKE $1 "
        "ORDER BY 1", pattern)
    return [r["relname"] for r in rows]


async def _has_column(conn, table: str, column: str) -> bool:
    return bool(await conn.fetchval(
        "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass($1) "
        "AND attname = $2 AND NOT attisdropped AND attnum > 0", table, column))


async def _fts_tables(conn) -> List[Tuple[str, str, List[str]]]:
    """(prefix, index_name, languages) for every registered FTS index whose
    data table exists."""
    out = []
    for reg in await _tables(conn, _REGISTRY_SUFFIX):
        prefix = reg[: -len(_REGISTRY_SUFFIX)]
        for r in await conn.fetch(f"SELECT index_name, languages FROM {reg} ORDER BY 1"):
            table = f"{prefix}_fts_{r['index_name']}"
            if await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table):
                out.append((prefix, r["index_name"], list(r["languages"] or [])))
    return out


# A current weighted trigger checks the weighted texts' fingerprint
# (`fts_weights.tsv_expr`). A body without it is an earlier weighted trigger
# and is replaced.
_CURRENT_TRIGGER_MARKER = "sha256("


def _is_current_body(body) -> bool:
    return bool(body) and "search_text_weighted" in body and _CURRENT_TRIGGER_MARKER in body


async def _trigger_reads_weights(conn, prefix: str, index_name: str) -> bool:
    body = await conn.fetchval(
        "SELECT prosrc FROM pg_proc WHERE proname = $1",
        f"{prefix}_fts_{index_name}_tsv_trigger")
    return _is_current_body(body)


async def run(dsn: str, apply: bool, lock_timeout: str, statement_timeout: str) -> int:
    import asyncpg
    from vitalgraph.db.sparql_sql.fts_weights import WEIGHT_COLUMN, WEIGHTED_COLUMN
    from vitalgraph.db.sparql_sql.sparql_sql_schema import SparqlSQLSchema

    conn = await asyncpg.connect(dsn)
    failed = 0
    try:
        # Session-level, so this script does not inherit a database-wide
        # timeout set for application traffic.
        await conn.execute(f"SET lock_timeout = '{lock_timeout}'")
        await conn.execute(f"SET statement_timeout = '{statement_timeout}'")

        prop_todo = [t for t in await _tables(conn, _PROP_SUFFIX)
                     if not await _has_column(conn, t, WEIGHT_COLUMN)]
        fts_all = await _fts_tables(conn)
        fts_todo = []
        for prefix, name, langs in fts_all:
            table = f"{prefix}_fts_{name}"
            if (await _has_column(conn, table, WEIGHTED_COLUMN)
                    and await _trigger_reads_weights(conn, prefix, name)):
                continue
            fts_todo.append((prefix, name, langs))

        from vitalgraph.entity_registry.entity_registry_vector_schema import (
            FTS_ENTITY_TABLE, fts_entity_trigger_sql)
        registry_todo = False
        if await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", FTS_ENTITY_TABLE):
            body = await conn.fetchval(
                "SELECT prosrc FROM pg_proc WHERE proname = "
                "'entity_registry_fts_entity_tsv_trigger'")
            registry_todo = not (await _has_column(conn, FTS_ENTITY_TABLE, WEIGHTED_COLUMN)
                                 and _is_current_body(body))

        print(f"{len(prop_todo)} search_mapping_property table(s) need `{WEIGHT_COLUMN}`")
        print(f"{len(fts_all)} FTS data table(s); {len(fts_todo)} need "
              f"`{WEIGHTED_COLUMN}` or the current weighted trigger")
        print(f"entity registry FTS table: "
              f"{'needs migrating' if registry_todo else 'ok or absent'}")
        if not prop_todo and not fts_todo and not registry_todo:
            return 0
        if not apply:
            for t in prop_todo:
                print(f"  WOULD ALTER {t}")
            for prefix, name, _ in fts_todo:
                print(f"  WOULD ALTER {prefix}_fts_{name} + replace its trigger")
            if registry_todo:
                print(f"  WOULD ALTER {FTS_ENTITY_TABLE} + replace its trigger")
            print("\nre-run with --apply")
            return 0

        for t in prop_todo:
            try:
                await conn.execute(
                    f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS {WEIGHT_COLUMN} CHAR(1) "
                    f"CHECK ({WEIGHT_COLUMN} IN ('A', 'B', 'C', 'D'))")
                print(f"  ALTERED {t}")
            except Exception as e:
                failed += 1
                print(f"  FAILED  {t}: {e}")

        schema = SparqlSQLSchema()
        for prefix, name, langs in fts_todo:
            table = f"{prefix}_fts_{name}"
            try:
                async with conn.transaction():
                    await conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "
                        f"{WEIGHTED_COLUMN} TEXT[]")
                    for stmt in schema.fts_trigger_sql_for_prefix(
                            prefix, name, langs, weighted=True):
                        await conn.execute(stmt)
                print(f"  ALTERED {table} + trigger")
            except Exception as e:
                failed += 1
                print(f"  FAILED  {table}: {e}")
        if registry_todo:
            try:
                async with conn.transaction():
                    await conn.execute(
                        f"ALTER TABLE {FTS_ENTITY_TABLE} ADD COLUMN IF NOT EXISTS "
                        f"{WEIGHTED_COLUMN} TEXT[]")
                    for stmt in fts_entity_trigger_sql():
                        await conn.execute(stmt)
                print(f"  ALTERED {FTS_ENTITY_TABLE} + trigger")
            except Exception as e:
                failed += 1
                print(f"  FAILED  {FTS_ENTITY_TABLE}: {e}")
        if failed:
            print(f"\n{failed} table(s) failed; re-run to retry them")
        return 1 if failed else 0
    finally:
        await conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--lock-timeout", default="10s",
                    help="per-statement wait for a table lock (default 10s)")
    ap.add_argument("--statement-timeout", default="0",
                    help="per-statement limit (default 0 = none)")
    a = ap.parse_args()
    for v in (a.lock_timeout, a.statement_timeout):
        if not v.replace(" ", "").isalnum():
            ap.error(f"invalid timeout {v!r}")
    return asyncio.run(run(a.dsn, a.apply, a.lock_timeout, a.statement_timeout))


if __name__ == "__main__":
    sys.exit(main())
