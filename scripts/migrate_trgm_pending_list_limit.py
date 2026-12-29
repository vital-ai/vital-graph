#!/usr/bin/env python
"""Give every space's trigram index its pending-list limit (write plan P1.2 T1).

    ALTER INDEX idx_{space}_term_trgm SET (gin_pending_list_limit = <kB>)

Why: at the server's 4 MB default the GIN pending list is merged inside the
large write that fills it, ~1.0 s cold on four large writes in five. With the
larger limit the maintenance cycle merges it instead (`vitalgraph/db/sparql_sql/
trgm_pending.py` has the measurements). New spaces get the limit in their CREATE
INDEX; this sets it on the ones created before.

Idempotent: an index that already has the limit is skipped, so it can run as a
pre-deploy step on every install, and again.

Safety:

  * DRY RUN BY DEFAULT. `--apply` alters; without it the script lists each
    index, its current limit and its pending pages, and touches nothing.
  * The ALTER is catalog-only (no rewrite, no rebuild), but it takes an ACCESS
    EXCLUSIVE lock on the INDEX: it waits for queries using it, and while it
    waits, term inserts queue behind it. So each attempt has a short
    `lock_timeout` (`--lock-timeout-ms`, 2 s) and is retried (`--retries`, 10),
    rather than one long wait that stalls writes.
  * Run as the role that OWNS the tables (`vitalgraph_user` on production).
  * Reversible: `ALTER INDEX ... RESET (gin_pending_list_limit)`.

    python scripts/migrate_trgm_pending_list_limit.py --dsn "..."                 # dry run, all spaces
    python scripts/migrate_trgm_pending_list_limit.py --dsn "..." --space prod_kg --apply
    python scripts/migrate_trgm_pending_list_limit.py --dsn "..." --apply
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from devtools.target import dsn  # noqa: E402

from vitalgraph.db.sparql_sql.space_names import space_id_for_prefix  # noqa: E402
from vitalgraph.db.sparql_sql.space_storage_key import load_storage_keys  # noqa: E402
from vitalgraph.db.sparql_sql.trgm_pending import (  # noqa: E402
    LIMIT_KB, pending_limit_kb, trgm_index_name)


async def find_targets(conn, only_space: str | None):
    """`[(space_id, index_name, current_limit_kb | None)]` for spaces with the index."""
    rows = await conn.fetch(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = 'public' AND tablename LIKE '%\\_term' "
        "ORDER BY tablename")
    out = []
    for r in rows:
        space = space_id_for_prefix(r["tablename"][:-len("_term")])
        if only_space and space != only_space:
            continue
        name = trgm_index_name(space)
        if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{name}"):
            continue
        out.append((space, name, await pending_limit_kb(conn, space)))
    return out


async def alter_with_retries(conn, name: str, limit_kb: int, lock_timeout_ms: int,
                             retries: int) -> int:
    """Run the ALTER, retrying a lock timeout. Returns the attempts taken."""
    for attempt in range(1, retries + 1):
        try:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}")
                await conn.execute(
                    f"ALTER INDEX {name} SET (gin_pending_list_limit = {int(limit_kb)})")
            return attempt
        except asyncpg.exceptions.LockNotAvailableError:
            if attempt == retries:
                raise
            await asyncio.sleep(min(2.0 * attempt, 10.0))
    return retries


async def run(dsn: str, only_space: str | None, apply: bool, limit_kb: int,
              lock_timeout_ms: int, retries: int) -> int:
    conn = await asyncpg.connect(dsn)
    await load_storage_keys(conn)
    try:
        db = await conn.fetchval("SELECT current_database()")
        host = await conn.fetchval("SELECT inet_server_addr()::text")
        print(f"target: {db} on {host or 'local socket'}"
              f"{'' if apply else '  [DRY RUN]'}; limit {limit_kb} kB\n")
        targets = await find_targets(conn, only_space)
        if not targets:
            print("no trigram indexes found" + (f" for space {only_space}" if only_space else ""))
            return 0
        failed = 0
        for space, name, current in targets:
            if current == limit_kb:
                print(f"  ⏭️  {space}: {name} already at {current} kB")
                continue
            print(f"  ➕ {space}: {name} {current if current is not None else 'server default'}"
                  f" -> {limit_kb} kB")
            if not apply:
                continue
            t0 = time.time()
            try:
                n = await alter_with_retries(conn, name, limit_kb, lock_timeout_ms, retries)
            except asyncpg.exceptions.LockNotAvailableError:
                failed += 1
                print(f"    ❌ {space}: lock not granted in {retries} attempts; rerun later")
                continue
            print(f"    ✅ {space}: set in {time.time() - t0:.1f}s ({n} attempt(s))")
        return 1 if failed else 0
    finally:
        await conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=None, help="postgresql://... (defaults to VG_TEST_PG_* env)")
    ap.add_argument("--space", action="append", help="only this space")
    ap.add_argument("--apply", action="store_true", help="alter (default: dry run)")
    ap.add_argument("--limit-kb", type=int, default=LIMIT_KB,
                    help=f"gin_pending_list_limit in kB (default {LIMIT_KB}, "
                         "VG_TRGM_PENDING_LIST_LIMIT_KB)")
    ap.add_argument("--lock-timeout-ms", type=int, default=2000)
    ap.add_argument("--retries", type=int, default=10)
    a = ap.parse_args()
    if a.space and len(a.space) > 1:
        ap.error("--space was given more than once; this script works on one space")
    if a.limit_kb < 64:
        ap.error("--limit-kb must be at least 64 (PostgreSQL's minimum)")
    return asyncio.run(run(a.dsn or dsn(), a.space[0] if a.space else None, a.apply,
                           a.limit_kb, a.lock_timeout_ms, a.retries))


if __name__ == "__main__":
    sys.exit(main())
