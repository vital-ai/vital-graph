"""Prefetch the index pages a write is about to touch, in parallel, before it runs.

Write-performance plan P1.3 (`planning/planning_performance/
uw_write_random_key_locality_plan.md`, §6 2a). Term uuids are uuid5 hashes, so
every new quad lands on a random leaf page of every quad index, and in a space
larger than memory most of those leaves are on disk. The insert then reads them
ONE AT A TIME: measured locally, a cold decision-sized insert issued ~20,000
serial reads. Production's tq_insert of ~12 s for 10,286 quads is mostly that.

Before the write's transaction (and so before any entity lock), this runs one
read-only probe per index with the write's own keys, split over a few
connections, so the same leaves are read CONCURRENTLY and are in
`shared_buffers` when the insert needs them. Measured locally (cold): the
insert's disk reads fell 87-89%, the insert from 2.2-2.4 s to 0.7-1.0 s.

RULES

* Best effort. It cannot change a result: it only reads. A timeout, a missing
  table or any error skips it, and the write runs exactly as it would have.
* Its own small pool (`VG_WRITE_PREFETCH_POOL`, default 4), created on first
  use with `min_size=0`, so it never takes a connection a reader is waiting
  for, and an install that never prefetches holds none. Two writes prefetching
  at once share it; one that cannot get a connection within the timeout skips.
* Only for writes of at least `VG_WRITE_PREFETCH_MIN_QUADS` quads (default
  1,000). `VG_WRITE_PREFETCH=0` turns it off per install.
* Probes are first-match (`EXISTS`), not counts: counting reads a shared
  object's whole run of index entries (production's plan estimated 1.09M rows
  for the object probe), which made the local prefetch 3-6x slower.

DERIVED TABLES (P1.3 step 2). The edge table's rows are a pure function of the
write's quads (`sync_edge_table.edge_rows_from_quads`), so its indexes are
probed the same way, with the rows the write will insert. Once the quad and
term inserts were prefetched, the edge sync became the largest phase of a
large write: every new edge lands on a random leaf of most of its seven
indexes, read one at a time. Measured cold on a 14.4M-quad space (5 runs per
arm): the edge insert's disk reads fell ~94% and the edge sync ~11x, with no
added prefetch time (the edge probes run alongside the others).

WHICH INDEXES. Read from the catalog for the quad, term and edge tables, once per
table per process, so a new index is covered without a code change and an
index an install has dropped is not probed. Only plain btree/hash indexes
whose key columns are all write keys (subject/predicate/object/context uuid,
term uuid, term text) are probed. The value indexes (`term_num`, `term_dt`,
`term_type`) are skipped: a new URI term puts NULL there, at the same hot
right-hand leaf each time. The trigram GIN is skipped: its insert goes to the
pending list.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


def _env_flag(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() not in ("0", "false", "no", "off", "")


ENABLED = _env_flag("VG_WRITE_PREFETCH", True)
POOL_SIZE = int(os.getenv("VG_WRITE_PREFETCH_POOL", "4"))
MIN_QUADS = int(os.getenv("VG_WRITE_PREFETCH_MIN_QUADS", "1000"))
TIMEOUT_S = float(os.getenv("VG_WRITE_PREFETCH_TIMEOUT", "5"))
#: The derived-table probes (edge table, P1.3 step 2); `VG_WRITE_PREFETCH_DERIVED=0`
#: keeps only the quad and term probes.
DERIVED = _env_flag("VG_WRITE_PREFETCH_DERIVED", True)

#: Columns a probe can key on, with their SQL array type. An index with any
#: other key column is not probed.
QUAD_KEY_COLS = {"subject_uuid": "uuid", "predicate_uuid": "uuid",
                 "object_uuid": "uuid", "context_uuid": "uuid"}
TERM_KEY_COLS = {"term_uuid": "uuid", "term_text": "text"}
EDGE_KEY_COLS = {"edge_uuid": "uuid", "source_node_uuid": "uuid", "dest_node_uuid": "uuid",
                 "context_uuid": "uuid", "edge_type_uuid": "uuid"}
PROBED_AMS = ("btree", "hash")

# One prefetch, one write. A caller that prefetches EARLY (before its own
# transaction and entity lock) marks its task; the bulk write it then calls
# consumes the mark instead of prefetching again. A write whose caller did not
# prefetch finds no mark and prefetches itself, so every write path is covered
# without each caller having to remember a hook. Task-local (a ContextVar), so
# one request's mark is never seen by another.
_prefetched: contextvars.ContextVar = contextvars.ContextVar(
    "vg_write_prefetched", default=None)
#: A mark older than this is ignored (a long-lived worker task that prefetched
#: once must not suppress its later writes' prefetch).
MARK_TTL_S = 30.0


def mark_prefetched(space_id: str) -> None:
    _prefetched.set((space_id, time.monotonic()))


def consume_prefetched(space_id: str) -> bool:
    """True, once, if this task prefetched for `space_id` moments ago."""
    mark = _prefetched.get()
    if mark is None:
        return False
    _prefetched.set(None)
    return mark[0] == space_id and time.monotonic() - mark[1] < MARK_TTL_S


# (table name) -> list of key-column tuples, one per probed index.
_index_cache: Dict[str, List[Tuple[str, ...]]] = {}


def reset_index_cache() -> None:
    _index_cache.clear()


async def probed_indexes(conn, table: str, key_cols: Dict[str, str]) -> List[Tuple[str, ...]]:
    """Key-column tuples of `table`'s indexes that a probe can warm.

    Distinct tuples only: two indexes on the same columns are one probe (the
    planner can use only one of them for it anyway).
    """
    hit = _index_cache.get(table)
    if hit is not None:
        return hit
    rows = await conn.fetch("""
        SELECT i.indkey::int2[] AS keys, i.indnkeyatts AS nkeys, am.amname AS am,
               i.indpred IS NOT NULL AS partial, i.indexprs IS NOT NULL AS expr,
               (SELECT array_agg(a.attname ORDER BY a.attnum) FROM pg_attribute a
                 WHERE a.attrelid = i.indrelid AND a.attnum > 0) AS names,
               (SELECT array_agg(a.attnum ORDER BY a.attnum) FROM pg_attribute a
                 WHERE a.attrelid = i.indrelid AND a.attnum > 0) AS nums
        FROM pg_index i
        JOIN pg_class ic ON ic.oid = i.indexrelid
        JOIN pg_am am ON am.oid = ic.relam
        WHERE i.indrelid = to_regclass($1)
        ORDER BY i.indexrelid""", table)
    out: List[Tuple[str, ...]] = []
    for r in rows:
        if r["am"] not in PROBED_AMS or r["partial"] or r["expr"]:
            continue
        by_num = dict(zip(r["nums"] or [], r["names"] or []))
        cols = tuple(by_num.get(k) for k in list(r["keys"])[:r["nkeys"]])
        if cols and all(c in key_cols for c in cols) and cols not in out:
            out.append(cols)
    _index_cache[table] = out
    return out


def probe_sql(table: str, cols: Sequence[str], key_cols: Dict[str, str]) -> str:
    """One first-match probe of `table` on `cols`, keys from parallel arrays."""
    arrays = ", ".join(f"${i + 1}::{key_cols[c]}[]" for i, c in enumerate(cols))
    names = ", ".join(cols)
    cond = " AND ".join(f"x.{c} = k.{c}" for c in cols)
    return (f"SELECT count(*) FROM unnest({arrays}) AS k({names}) "
            f"WHERE EXISTS (SELECT 1 FROM {table} x WHERE {cond})")


_QUAD_POS = {"subject_uuid": 0, "predicate_uuid": 1, "object_uuid": 2, "context_uuid": 3}
_TERM_POS = {"term_uuid": 0, "term_text": 1}
#: `edge_rows_from_quads` row layout.
_EDGE_POS = {"edge_uuid": 0, "source_node_uuid": 1, "dest_node_uuid": 2,
             "context_uuid": 3, "edge_type_uuid": 4}


def probe_jobs(quad_table: str, quad_indexes, quad_rows,
               term_table: str, term_indexes, term_rows,
               parts: int, extra: Sequence[tuple] = ()) -> List[Tuple[str, list]]:
    """`(sql, args)` per probe and part.

    Keys are deduplicated and SORTED, so each part reads a contiguous key range
    and neighbouring keys share leaves. `parts` splits every probe so the pool's
    connections all work at once.
    """
    jobs: List[Tuple[str, list]] = []

    def add(table, cols, key_cols, rows, pos):
        keys = sorted({tuple(r[pos[c]] for c in cols) for r in rows
                       if all(r[pos[c]] is not None for c in cols)})
        if not keys:
            return
        sql = probe_sql(table, cols, key_cols)
        step = max(1, -(-len(keys) // max(1, parts)))
        for i in range(0, len(keys), step):
            part = keys[i:i + step]
            jobs.append((sql, [list(c) for c in zip(*part)]))

    for cols in quad_indexes:
        add(quad_table, cols, QUAD_KEY_COLS, quad_rows, _QUAD_POS)
    for cols in term_indexes:
        add(term_table, cols, TERM_KEY_COLS, term_rows, _TERM_POS)
    # `extra`: (table, indexes, key_cols, rows, pos) for the derived tables.
    for table, indexes, key_cols, rows, pos in extra:
        for cols in indexes:
            add(table, cols, key_cols, rows, pos)
    return jobs


async def _run_jobs(pool, jobs, timeout: float) -> None:
    async def one(sql, args, timeout):
        async with pool.acquire(timeout=timeout) as c:
            await c.fetchval(sql, *args)
    await asyncio.gather(*(one(s, a, timeout) for s, a in jobs))


async def prefetch(db_impl, space_id: str, quad_rows: Sequence[tuple],
                   term_rows: Sequence[tuple]) -> Optional[dict]:
    """Warm the pages a write of `quad_rows` / `term_rows` will touch.

    `quad_rows`: `(s, p, o, c)` uuids. `term_rows`: `(term_uuid, term_text, ...)`.
    Returns a summary for the caller's log, or None if it did not run. Never
    raises.
    """
    if not ENABLED or POOL_SIZE <= 0 or len(quad_rows) < MIN_QUADS:
        return None
    t0 = time.monotonic()
    try:
        pool = await db_impl.write_prefetch_pool(POOL_SIZE, TIMEOUT_S)
        if pool is None:
            return None
        from .space_names import space_prefix
        from .sync_edge_table import edge_rows_from_quads
        quad_table = f"{space_prefix(space_id)}_rdf_quad"
        term_table = f"{space_prefix(space_id)}_term"
        edge_table = f"{space_prefix(space_id)}_edge"
        async with pool.acquire(timeout=TIMEOUT_S) as c:
            q_idx = await probed_indexes(c, quad_table, QUAD_KEY_COLS)
            t_idx = await probed_indexes(c, term_table, TERM_KEY_COLS)
            e_idx = await probed_indexes(c, edge_table, EDGE_KEY_COLS) if DERIVED else []
        # Every subject, new or not: probing an existing edge's keys only
        # warms pages the write's edge sync may read anyway.
        edge_rows = (edge_rows_from_quads(quad_rows, {r[0] for r in quad_rows})
                     if e_idx else [])
        jobs = probe_jobs(quad_table, q_idx, quad_rows, term_table, t_idx,
                          term_rows, parts=max(1, POOL_SIZE // 2),
                          extra=[(edge_table, e_idx, EDGE_KEY_COLS, edge_rows, _EDGE_POS)])
        await asyncio.wait_for(_run_jobs(pool, jobs, TIMEOUT_S), TIMEOUT_S)
        out = {"ms": round((time.monotonic() - t0) * 1000), "probes": len(jobs)}
        logger.info("⏱️  write prefetch %s: %d quads, %d terms, %d edges, %d probes over %d "
                    "indexes in %d ms", space_id, len(quad_rows), len(term_rows), len(edge_rows),
                    len(jobs), len(q_idx) + len(t_idx) + len(e_idx), out["ms"])
        return out
    except Exception as exc:  # best effort: the write runs as it would have
        from ...utils.exception_detail import describe_exception
        logger.info("write prefetch skipped for %s after %.0f ms: %s", space_id,
                    (time.monotonic() - t0) * 1000, describe_exception(exc))
        return None


async def prefetch_quads(db_impl, space_id: str, quads: Iterable[tuple]) -> Optional[dict]:
    """`prefetch` for rdflib quads, classified exactly as the bulk write does.

    Literals whose datatype the space has not seen yet hash as untyped here (see
    `classify_term`) and probe the wrong key. That only wastes one probe: such
    a literal is a new term, and the write resolves its datatype itself.
    """
    quads = list(quads)
    if not ENABLED or POOL_SIZE <= 0 or len(quads) < MIN_QUADS:
        return None
    try:
        from rdflib import Literal
        from .space_names import space_prefix
        from .sparql_sql_space_impl import classify_term
        dt_uris = {str(o.datatype) for _s, _p, o, *_ in quads
                   if isinstance(o, Literal) and o.datatype}
        dt_map: Dict[str, int] = {}
        if dt_uris:
            pool = await db_impl.write_prefetch_pool(POOL_SIZE, TIMEOUT_S)
            if pool is None:
                return None
            async with pool.acquire(timeout=TIMEOUT_S) as c:
                for r in await c.fetch(
                        f"SELECT datatype_uri, datatype_id FROM {space_prefix(space_id)}_datatype "
                        f"WHERE datatype_uri = ANY($1::text[])", list(dt_uris)):
                    dt_map[r["datatype_uri"]] = r["datatype_id"]
        terms: Dict = {}

        def cls(t):
            row = terms.get(t)
            if row is None:
                row = terms[t] = classify_term(t, dt_map)
            return row[0]
        quad_rows = [(cls(s), cls(p), cls(o), cls(g)) for s, p, o, g in quads]
    except Exception as exc:
        from ...utils.exception_detail import describe_exception
        logger.info("write prefetch skipped for %s: %s", space_id, describe_exception(exc))
        return None
    return await prefetch(db_impl, space_id, quad_rows, list(terms.values()))
