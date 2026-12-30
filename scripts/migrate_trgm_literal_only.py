#!/usr/bin/env python
"""Rebuild each space's trigram index over literal terms only — issues/383.

    idx_{space}_term_trgm ON {space}_term USING gin (term_text gin_trgm_ops)
        -> the same, WHERE term_type = 'L'

Why: the index covered every term's text, and on a large space ~98% of that
text is URIs (a 1% sample of a 13.9M-term table: 95% URIs by count, 98% by
bytes). Text search targets literal values, so the index was ~50x larger than
what it serves, and every new URI term paid a trigram write. New spaces get the
partial index from the schema; this converts existing ones.

Per space, without blocking reads or writes:

  1. CREATE INDEX CONCURRENTLY idx_{space}_term_trgm_lit ... WHERE term_type = 'L'
     (with the pending-list limit, `trgm_pending.LIMIT_KB`);
  2. DROP INDEX CONCURRENTLY idx_{space}_term_trgm;
  3. ALTER INDEX idx_{space}_term_trgm_lit RENAME TO idx_{space}_term_trgm.

Between 1 and 3 both indexes exist and text search keeps an index throughout.
The rename takes SHARE UPDATE EXCLUSIVE, which does not block reads or writes.

Safety, because this is meant to be run against production:

  * DRY RUN BY DEFAULT. `--apply` converts; without it the script prints each
    index, whether it is already literal-only, and its size.
  * Idempotent and restartable. An index whose definition already carries the
    predicate is skipped. A run interrupted after step 1 or 2 is finished on the
    next run: a leftover INVALID `_lit` (a cancelled build) is dropped and
    rebuilt; a valid `_lit` with the old index gone is renamed.
  * Waits instead of timing out: the session sets `statement_timeout = 0` and
    `lock_timeout = 0` (production's parameter group cancels long waits, and a
    cancelled CONCURRENTLY build leaves an INVALID index, `issues/271`/`272`).
  * Run as the role that OWNS the tables (`vitalgraph_user` on production).
  * Reversible: recreate the full index with the old definition, e.g.
    `CREATE INDEX CONCURRENTLY ... USING gin (term_text gin_trgm_ops)`.

    python scripts/migrate_trgm_literal_only.py --dsn "..."                 # dry run, all spaces
    python scripts/migrate_trgm_literal_only.py --dsn "..." --space prod_kg --apply
    python scripts/migrate_trgm_literal_only.py --dsn "..." --apply
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncpg  # noqa: E402

from devtools.target import dsn  # noqa: E402
from vitalgraph.db.sparql_sql.trgm_pending import (  # noqa: E402
    INDEX_PREDICATE, index_definition_sql, is_literal_only)

SUFFIX = "_term_trgm"
STAGING = "_lit"
SESSION_SETTINGS = (("statement_timeout", "0"), ("lock_timeout", "0"))


async def configure_session(conn) -> dict:
    for name, value in SESSION_SETTINGS:
        await conn.execute(f"SET {name} = {value}")
    return {name: await conn.fetchval(f"SHOW {name}") for name, _ in SESSION_SETTINGS}


async def _index(conn, name: str):
    """`(indexdef, valid, size)` for an index by name, or None."""
    return await conn.fetchrow(
        "SELECT pg_get_indexdef(i.indexrelid) AS def, i.indisvalid AS valid, "
        "       pg_size_pretty(pg_relation_size(i.indexrelid)) AS size "
        "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = $1", name)


async def plan(conn, only_prefix: str | None):
    """`[(prefix, state, size)]`, state in done / convert / finish-rename / rebuild-staging."""
    names = [r[0] for r in await conn.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'i' "
        "  AND (c.relname LIKE 'idx\\_%\\_term\\_trgm' OR c.relname LIKE 'idx\\_%\\_term\\_trgm\\_lit') "
        "ORDER BY 1")]
    prefixes = sorted({n[len("idx_"):].split(SUFFIX)[0] for n in names})
    out = []
    for p in prefixes:
        if only_prefix and p != only_prefix:
            continue
        main = await _index(conn, f"idx_{p}{SUFFIX}")
        lit = await _index(conn, f"idx_{p}{SUFFIX}{STAGING}")
        if main and is_literal_only(main["def"]) and main["valid"] and not lit:
            out.append((p, "done", main["size"]))
        elif main is None and lit is not None and lit["valid"]:
            out.append((p, "finish-rename", lit["size"]))
        else:
            out.append((p, "convert", main["size"] if main else "-"))
    return out


async def convert(conn, prefix: str) -> str:
    """Bring one space to the literal-only index. Returns what it did."""
    main_name = f"idx_{prefix}{SUFFIX}"
    lit_name = f"{main_name}{STAGING}"
    term = f"{prefix}_term"
    lit = await _index(conn, lit_name)
    if lit is not None and not lit["valid"]:
        await conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{lit_name}"')
        lit = None
    main = await _index(conn, main_name)
    if main is not None and is_literal_only(main["def"]) and main["valid"]:
        if lit is not None:
            await conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{lit_name}"')
        return "already literal-only"
    if lit is None:
        await conn.execute(index_definition_sql(prefix, term, name=lit_name, concurrently=True))
        lit = await _index(conn, lit_name)
        if lit is None or not lit["valid"]:
            raise RuntimeError(f"{lit_name} was not built valid; re-run to retry")
    if main is not None:
        await conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{main_name}"')
    await conn.execute(f'ALTER INDEX "{lit_name}" RENAME TO "{main_name}"')
    return f"rebuilt literal-only ({lit['size']})"


async def run(target: str, only_prefix: str | None, apply: bool) -> int:
    conn = await asyncpg.connect(target)          # autocommit: CONCURRENTLY needs it
    try:
        who = await conn.fetchval("SELECT current_user || '@' || current_database()")
        settings = await configure_session(conn)
        print(f"target: {who} ({'APPLY' if apply else 'dry run'}); "
              + ", ".join(f"{k}={v}" for k, v in settings.items())
              + f"; predicate: {INDEX_PREDICATE}")
        items = await plan(conn, only_prefix)
        if not items:
            print("nothing to do: no idx_*_term_trgm indexes")
            return 0
        todo = [i for i in items if i[1] != "done"]
        for prefix, state, size in items:
            if state == "done" or not apply:
                print(f"  {state:14} idx_{prefix}{SUFFIX:20} {size:>9}")
                continue
            t0 = time.time()
            what = await convert(conn, prefix)
            print(f"  ✅ idx_{prefix}{SUFFIX}: {what} in {time.time() - t0:.1f}s")
        if not todo:
            print("nothing to do: every trigram index is literal-only")
        elif not apply:
            print(f"\n{len(todo)} to convert; re-run with --apply")
        return 0
    finally:
        await conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=None, help="postgresql://... (defaults to VG_TEST_PG_* env)")
    ap.add_argument("--space", action="append",
                    help="only this space, by its table prefix (e.g. vgs_ab12cd34)")
    ap.add_argument("--apply", action="store_true", help="convert; without it, report only")
    a = ap.parse_args()
    if a.space and len(a.space) > 1:
        ap.error("--space was given more than once; this script works on one space")
    return asyncio.run(run(a.dsn or dsn(), a.space[0] if a.space else None, a.apply))


if __name__ == "__main__":
    sys.exit(main())
