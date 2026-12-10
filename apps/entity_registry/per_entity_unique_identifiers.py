#!/usr/bin/env python3
"""Report on, and build, per-entity identifier uniqueness — one database at a time.

The index `ux_identifier_entity_ns_value_active` allows at most one ACTIVE row
per (entity, namespace, value). It is NOT what makes adding an identifier
idempotent: the registry's add path does that on every install, index or not.
The index adds a database-level backstop against writers outside the API, a
cheaper add path, and — with the retraction below — removes the duplicates
written before adds were idempotent.

    --report   duplicate groups per namespace and the index state
               (absent / building / invalid / valid). Read only.
    --apply    1. valid → nothing to do; another session building it → stop;
               2. invalid (a failed earlier build) → DROP INDEX CONCURRENTLY;
               3. retract duplicates: per group keep the is_primary row, else the
                  lowest identifier_id; one change-log row per retraction naming
                  the kept row; batched by entity, one transaction per batch;
               4. CREATE UNIQUE INDEX CONCURRENTLY;  5. confirm it is valid.
               A duplicate written between 3 and 4 fails the build: drop, retract
               again, rebuild, at most 3 attempts.

Only operations that never block registry reads or writes: row updates and the
CONCURRENTLY forms of CREATE / DROP INDEX.

SESSION TIMEOUTS ARE THIS SCRIPT'S, NOT THE INSTALL'S. Whatever statement_timeout
or lock_timeout the server, database or role sets, this session uses
--statement-timeout (default 0: none) and --lock-timeout (default 30min). A
concurrent build waits for every transaction already running, and that wait
counts against lock_timeout: a long-running transaction delays the build, and
past the lock timeout fails it, reported with the blocking session.

    python apps/entity_registry/per_entity_unique_identifiers.py --report
    python apps/entity_registry/per_entity_unique_identifiers.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import asyncpg  # noqa: E402

from vitalgraph.entity_registry.entity_identifier_ops import (  # noqa: E402
    PER_ENTITY_INDEX, PER_ENTITY_INDEX_SQL)

NAME = PER_ENTITY_INDEX
CHANGED_BY = "per_entity_unique_identifiers"
MAX_BUILD_ATTEMPTS = 3
ENTITY_BATCH = 500


class Failed(Exception):
    """A step failed; the message says what and what to do."""


def session_settings(statement_timeout: str, lock_timeout: str) -> Dict[str, str]:
    return {"statement_timeout": statement_timeout, "lock_timeout": lock_timeout}


async def index_state(conn) -> str:
    """absent / building / invalid / valid."""
    row = await conn.fetchrow(
        "SELECT c.oid, i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
        "WHERE c.relname = $1", NAME)
    if row is None:
        # A build that has not created its catalog entry yet is indistinguishable
        # from no build; CREATE ... IF NOT EXISTS then waits for or skips it.
        return "absent"
    if row['indisvalid']:
        return "valid"
    building = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_progress_create_index "
        "WHERE index_relid = $1 AND pid <> pg_backend_pid())", row['oid'])
    return "building" if building else "invalid"


async def duplicate_groups(conn, entity_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Active (entity, namespace, value) groups with more than one row, rows in keep order."""
    where = "WHERE status = 'active'" + (" AND entity_id = ANY($1::varchar[])" if entity_ids else "")
    args = [entity_ids] if entity_ids else []
    rows = await conn.fetch(
        "SELECT entity_id, identifier_namespace AS ns, identifier_value AS value, "
        "array_agg(identifier_id ORDER BY is_primary DESC, identifier_id) AS ids "
        f"FROM entity_identifier {where} "
        "GROUP BY 1, 2, 3 HAVING count(*) > 1 ORDER BY 1, 2, 3", *args)
    return [dict(r) for r in rows]


async def report(pool, out=print) -> int:
    async with pool.acquire() as conn:
        await _print_session(conn, out)
        state = await index_state(conn)
        groups = await duplicate_groups(conn)
    by_ns: Dict[str, List[int]] = {}
    for g in groups:
        s = by_ns.setdefault(g['ns'], [0, 0])
        s[0] += 1
        s[1] += len(g['ids']) - 1
    out(f"index {NAME}: {state}")
    if not groups:
        out("no duplicate active (entity, namespace, value) rows")
        return 0
    out(f"{'namespace':30} {'groups':>8} {'to retract':>11}")
    for ns in sorted(by_ns):
        out(f"{ns:30} {by_ns[ns][0]:>8,} {by_ns[ns][1]:>11,}")
    out(f"{'total':30} {len(groups):>8,} {sum(v[1] for v in by_ns.values()):>11,}")
    out("first groups (kept row first):")
    for g in groups[:10]:
        out(f"  {g['entity_id']} {g['ns']} {g['value']!r}: {list(g['ids'])}")
    return 0


async def _print_session(conn, out) -> None:
    st = await conn.fetchval("SHOW statement_timeout")
    lt = await conn.fetchval("SHOW lock_timeout")
    out(f"session: statement_timeout={st} lock_timeout={lt}")


async def retract_duplicates(pool, out=print) -> int:
    """Retract every duplicate, batched by entity. Returns rows retracted. Raises Failed."""
    async with pool.acquire() as conn:
        groups = await duplicate_groups(conn)
    entity_ids = sorted({g['entity_id'] for g in groups})
    retracted = 0
    for start in range(0, len(entity_ids), ENTITY_BATCH):
        batch = entity_ids[start:start + ENTITY_BATCH]
        for attempt in (1, 2):
            try:
                retracted += await _retract_batch(pool, batch)
                break
            except asyncpg.LockNotAvailableError as e:
                if attempt == 2:
                    raise Failed(
                        f"retraction batch {batch[0]}..{batch[-1]} is blocked by row locks "
                        f"twice ({e}); stopped before building. Re-run when it is quiet.")
                out(f"retraction batch {batch[0]}..{batch[-1]} blocked; retrying once")
    return retracted


async def _retract_batch(pool, entity_ids: List[str]) -> int:
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Lock the batch's active rows, then decide from what is actually there.
            await conn.execute(
                "SELECT 1 FROM entity_identifier WHERE entity_id = ANY($1::varchar[]) "
                "AND status = 'active' FOR UPDATE", entity_ids)
            groups = await duplicate_groups(conn, entity_ids)
            log_rows = []
            to_retract = []
            for g in groups:
                keep, *rest = list(g['ids'])
                for ident in rest:
                    to_retract.append(ident)
                    log_rows.append((g['entity_id'], 'identifier_retracted', json.dumps({
                        'identifier_id': ident, 'namespace': g['ns'], 'value': g['value'],
                        'kept_identifier_id': keep, 'reason': 'duplicate of kept_identifier_id',
                    }), CHANGED_BY, 'per-entity uniqueness: duplicate retracted'))
            if not to_retract:
                return 0
            await conn.execute(
                "UPDATE entity_identifier SET status = 'retracted' "
                "WHERE identifier_id = ANY($1::int[]) AND status = 'active'", to_retract)
            await conn.executemany(
                "INSERT INTO entity_change_log (entity_id, change_type, change_detail, "
                "changed_by, comment) VALUES ($1, $2, $3::jsonb, $4, $5)", log_rows)
            return len(to_retract)


async def _drop_concurrently(pool, out) -> None:
    async with pool.acquire() as conn:
        await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {NAME}")


async def _build_watching_blockers(pool) -> Optional[List[Dict[str, Any]]]:
    """Run the CONCURRENTLY build; return the sessions it last waited on (for a lock timeout)."""
    last_blockers: List[Dict[str, Any]] = []
    async with pool.acquire() as build_conn, pool.acquire() as watch_conn:
        pid = build_conn.get_server_pid()
        build = asyncio.ensure_future(build_conn.execute(PER_ENTITY_INDEX_SQL))
        try:
            while not build.done():
                rows = await watch_conn.fetch(
                    "SELECT a.pid, a.xact_start, a.state, left(a.query, 200) AS query "
                    "FROM pg_stat_activity a WHERE a.pid = ANY(pg_blocking_pids($1))", pid)
                if rows:
                    last_blockers = [dict(r) for r in rows]
                await asyncio.wait({build}, timeout=1.0)
            await build
            return None
        except asyncpg.LockNotAvailableError:
            return last_blockers
        except BaseException:
            if not build.done():
                build.cancel()
            raise


async def apply(pool, out=print, retract_hook=None) -> int:
    """The --apply sequence. 0 when the index ends valid, 1 otherwise.

    `retract_hook` (tests only) runs after each retraction, before the build.
    """
    async with pool.acquire() as conn:
        await _print_session(conn, out)
        state = await index_state(conn)
    if state == "valid":
        out(f"index {NAME} valid; nothing to do")
        return 0
    if state == "building":
        out(f"index {NAME} is being built by another session; not interfering. Re-run later.")
        return 1
    if state == "invalid":
        try:
            await _drop_concurrently(pool, out)
        except asyncpg.LockNotAvailableError as e:
            out(f"invalid index {NAME} could not be dropped: lock timeout ({e}). It stays invalid, "
                f"which the API handles; re-run when the blocking transaction has ended.")
            return 1
        out(f"invalid index {NAME} found and dropped (repair)")
    else:
        out(f"index {NAME} absent; building")
    out("note: the build waits for every transaction already running; a long-running "
        "transaction delays it, and past --lock-timeout fails it")

    for attempt in range(1, MAX_BUILD_ATTEMPTS + 1):
        try:
            n = await retract_duplicates(pool, out)
        except Failed as e:
            out(f"FAILED: {e}")
            return 1
        out(f"attempt {attempt}: retracted {n} duplicate row(s)")
        if retract_hook:
            await retract_hook()
        try:
            blockers = await _build_watching_blockers(pool)
        except asyncpg.UniqueViolationError as e:
            await _drop_concurrently(pool, out)
            out(f"attempt {attempt}: build failed on a duplicate written meanwhile ({e.detail or e}); "
                f"dropped the invalid index")
            if attempt == MAX_BUILD_ATTEMPTS:
                async with pool.acquire() as conn:
                    groups = await duplicate_groups(conn)
                out(f"FAILED after {MAX_BUILD_ATTEMPTS} attempts; duplicates keep appearing:")
                for g in groups[:20]:
                    out(f"  {g['entity_id']} {g['ns']} {g['value']!r}: {list(g['ids'])}")
                return 1
            continue
        except Exception as e:
            await _drop_if_invalid(pool)
            out(f"FAILED: build error {type(e).__name__}: {e}")
            return 1
        if blockers is not None:
            await _drop_if_invalid(pool)
            out("FAILED: lock timeout while building; it was waiting on:")
            for b in blockers or [{'pid': '?', 'xact_start': '?', 'state': '?', 'query': '(not observed)'}]:
                out(f"  pid {b['pid']} xact_start={b['xact_start']} state={b['state']} query={b['query']!r}")
            return 1
        async with pool.acquire() as conn:
            state = await index_state(conn)
        if state == "valid":
            out(f"index {NAME} built and valid")
            return 0
        await _drop_if_invalid(pool)
        out(f"FAILED: index {NAME} is {state} after the build")
        return 1
    return 1


async def _drop_if_invalid(pool) -> None:
    async with pool.acquire() as conn:
        if await index_state(conn) == "invalid":
            try:
                await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {NAME}")
            except asyncpg.LockNotAvailableError:
                pass        # stays invalid; the API handles it and the next run repairs it


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--report", action="store_true")
    g.add_argument("--apply", action="store_true")
    ap.add_argument("--statement-timeout", default="0",
                    help="this session's statement_timeout (default 0: none)")
    ap.add_argument("--lock-timeout", default="30min",
                    help="this session's lock_timeout (default 30min)")
    ap.add_argument("--db", metavar="PREFIX",
                    help="target PREFIX_DB_HOST/_PORT/_NAME/_USER/_PASSWORD instead of the "
                         "config profile (as migrate.py). Run as the role that owns the tables.")
    ap.add_argument("--ssl", choices=["disable", "prefer", "require", "verify-ca", "verify-full"])
    a = ap.parse_args()
    from apps.entity_registry.migrate import connect_kwargs, describe_target, get_pool
    kw = connect_kwargs(a.db, a.ssl)
    pool = await get_pool(kw, server_settings=session_settings(a.statement_timeout, a.lock_timeout))
    await describe_target(pool, kw['host'])
    try:
        return await (report(pool) if a.report else apply(pool))
    finally:
        await pool.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
