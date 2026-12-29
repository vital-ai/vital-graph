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
* Probes are first-match (`EXISTS`, or the ordered `LIMIT 1` descent below),
  not counts: counting reads a shared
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

PINNED PROBES. A btree probe is an ORDERED descent, `(x.a, x.b) >= (k.a, k.b)
ORDER BY x.a, x.b LIMIT 1`, which only the index with exactly that column order
can serve without a sort. A plain `EXISTS` probe let the planner answer from any
index on the same columns: the edge `(source, dest)` probe was served by
`dst_src`, so `src_dst` was never warmed (EXPLAIN on a 14.4M-quad space). The
ordered descent lands on the exact leaf the insert of that key will use. Hash
indexes (`term_tt`) keep the `EXISTS` form.

THE SYNCS' OWN TABLES (P1.3 step 3: frame_slot, entity_slot_sort,
frame_prop_sort). Their rows are derived in SQL, so they are not computed here.
`warm_derived` runs a sync's own derivation SELECT on the write's connection
just before its INSERT (it reads only what the write just inserted, all
cached), and probes every btree index of the target table with those rows, in
parallel on this pool, so the INSERT that follows finds its leaves in
`shared_buffers`. The rows reach the probes as JSON and are read back with
`json_populate_recordset(NULL::table, ...)`, so every column has its real type,
arrays included, and generated columns (`value_key`) are computed with the
table's own expression. Partial indexes are probed with their predicate, and a
column whose index collation differs from its own (`COLLATE "C"`) is compared
in the index's.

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
# (table name, key-column tuple) -> index access method ("btree" / "hash").
_index_am: Dict[Tuple[str, Tuple[str, ...]], str] = {}
# (table name) -> btree index layouts for the derived-table probes.
_layout_cache: Dict[str, List[dict]] = {}
# (table name) -> {generated column: its expression}.
_generated_cache: Dict[str, Dict[str, str]] = {}


def reset_index_cache() -> None:
    _index_cache.clear()
    _index_am.clear()
    _layout_cache.clear()
    _generated_cache.clear()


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
            _index_am[(table, cols)] = r["am"]
    _index_cache[table] = out
    return out


def probe_sql(table: str, cols: Sequence[str], key_cols: Dict[str, str],
              ordered: bool = False) -> str:
    """One probe of `table` on `cols`, keys from parallel arrays.

    `ordered` (btree): the pinned descent (`ordered_probe_sql`). Otherwise a
    first-match `EXISTS`, which any index on the columns may serve (hash).
    """
    arrays = ", ".join(f"${i + 1}::{key_cols[c]}[]" for i, c in enumerate(cols))
    names = ", ".join(cols)
    source = f"unnest({arrays}) AS k({names})"
    if ordered:
        return ordered_probe_sql(table, {"cols": [(c, None) for c in cols]}, source)
    cond = " AND ".join(f"x.{c} = k.{c}" for c in cols)
    return (f"SELECT count(*) FROM {source} "
            f"WHERE EXISTS (SELECT 1 FROM {table} x WHERE {cond})")


def ordered_probe_sql(table: str, layout: dict, source: str) -> str:
    """Descend `layout`'s index once per key in `source` (alias `k`).

    `(x.a, x.b) >= (k.a, k.b) ORDER BY x.a, x.b LIMIT 1` can be served without a
    sort only by an index with exactly these leading columns in this order, so
    the planner uses it, and the descent stops at the leaf where `k` sorts --
    the leaf an insert of `k` writes. `layout`: `cols` as `(name, collation or
    None)`, optional `desc` (every column descending) and `pred` (a partial
    index's predicate; its bare column names resolve to `x`, the innermost
    FROM).
    """
    def ref(alias, col, coll):
        return f'{alias}.{col}' + (f' COLLATE "{coll}"' if coll else "")
    cols = layout["cols"]
    desc = layout.get("desc", False)
    lhs = ", ".join(ref("x", c, k) for c, k in cols)
    rhs = ", ".join(ref("k", c, k) for c, k in cols)
    order = ", ".join(ref("x", c, k) + (" DESC" if desc else "") for c, k in cols)
    pred = f" AND ({layout['pred']})" if layout.get("pred") else ""
    return (f"SELECT count(*) FROM {source} CROSS JOIN LATERAL ("
            f"SELECT 1 FROM {table} x WHERE ({lhs}) {'<=' if desc else '>='} ({rhs}){pred} "
            f"ORDER BY {order} LIMIT 1) p")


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
        sql = probe_sql(table, cols, key_cols,
                        ordered=_index_am.get((table, tuple(cols))) == "btree")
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


# ---------------------------------------------------------------------------
# The syncs' own tables (P1.3 step 3)
# ---------------------------------------------------------------------------


async def btree_layouts(conn, table: str) -> List[dict]:
    """Every valid btree index of `table` an ordered probe can pin.

    `{"name", "cols": [(column, collation or None)], "desc", "pred"}`. The
    collation is given only where the index's differs from the column's.
    Skipped: expression indexes and indexes mixing ASC and DESC columns.
    """
    hit = _layout_cache.get(table)
    if hit is not None:
        return hit
    rows = await conn.fetch("""
        SELECT ic.relname AS name, i.indkey::int2[] AS keys, i.indnkeyatts AS nkeys,
               i.indcollation::oid[] AS colls, i.indoption::int2[] AS opts,
               pg_get_expr(i.indpred, i.indrelid) AS pred,
               i.indexprs IS NOT NULL AS expr
        FROM pg_index i
        JOIN pg_class ic ON ic.oid = i.indexrelid
        JOIN pg_am am ON am.oid = ic.relam
        WHERE i.indrelid = to_regclass($1) AND am.amname = 'btree'
          AND i.indisvalid AND i.indisready
        ORDER BY i.indexrelid""", table)
    atts = {r["attnum"]: (r["attname"], r["attcollation"]) for r in await conn.fetch(
        "SELECT attnum, attname, attcollation FROM pg_attribute "
        "WHERE attrelid = to_regclass($1) AND attnum > 0 AND NOT attisdropped", table)}
    collname = {r["oid"]: r["collname"] for r in await conn.fetch(
        "SELECT oid, collname FROM pg_collation")}
    out: List[dict] = []
    for r in rows:
        keys = list(r["keys"])[:r["nkeys"]]
        if r["expr"] or not keys or any(k == 0 or k not in atts for k in keys):
            continue
        desc = {bool(o & 1) for o in list(r["opts"])[:r["nkeys"]]}
        if len(desc) != 1:
            continue
        cols = []
        for k, coll in zip(keys, list(r["colls"])[:r["nkeys"]]):
            name, att_coll = atts[k]
            cols.append((name, collname.get(coll) if coll and coll != att_coll else None))
        out.append({"name": r["name"], "cols": cols, "desc": desc.pop(), "pred": r["pred"]})
    _layout_cache[table] = out
    return out


async def generated_columns(conn, table: str) -> Dict[str, str]:
    """`{column: expression}` for `table`'s stored generated columns."""
    hit = _generated_cache.get(table)
    if hit is not None:
        return hit
    out = {r["attname"]: r["expr"] for r in await conn.fetch(
        "SELECT a.attname, pg_get_expr(d.adbin, d.adrelid) AS expr "
        "FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "WHERE a.attrelid = to_regclass($1) AND a.attgenerated = 's'", table)}
    _generated_cache[table] = out
    return out


async def warm_derived(db_impl, conn, table: str, select_sql: str, args: Sequence,
                       insert_cols: str) -> Optional[dict]:
    """Warm `table`'s btree leaves for the rows `select_sql` derives. Never raises.

    `select_sql` / `args` / `insert_cols`: exactly what the sync is about to
    `INSERT INTO table (insert_cols) select_sql`. The SELECT runs here first, on
    the write's connection (it must see the write's uncommitted rows), inside a
    savepoint so a failure cannot abort the write. Its rows go to the prefetch
    pool, one ordered probe per index, all at once.
    """
    if not (ENABLED and DERIVED and POOL_SIZE > 0):
        return None
    t0 = time.monotonic()
    try:
        pool = await db_impl.write_prefetch_pool(POOL_SIZE, TIMEOUT_S)
        if pool is None:
            return None
        layouts = await btree_layouts(conn, table)
        generated = await generated_columns(conn, table)
        names = [c.strip() for c in insert_cols.split(",")]
        usable = [lay for lay in layouts
                  if all(c in names or c in generated for c, _ in lay["cols"])]
        if not usable:
            return None
        need = sorted({c for lay in usable for c, _ in lay["cols"]})
        exprs = ", ".join(c if c in names else f"{generated[c]} AS {c}" for c in need)
        wrapped = (f"SELECT row_to_json(s)::text FROM (SELECT {exprs} FROM ({select_sql}) "
                   f"AS r({', '.join(names)})) s")
        async with conn.transaction():          # a savepoint inside the write
            # A custom plan, as `_forced` gives the syncs: the right plan
            # depends on the arrays' sizes, and a pooled connection's cached
            # generic plan for this text would not.
            await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
            rows = [r[0] for r in await conn.fetch(wrapped, *args)]
        if not rows:
            return {"ms": round((time.monotonic() - t0) * 1000), "rows": 0, "probes": 0}
        parts = max(1, POOL_SIZE // 2)
        step = max(1, -(-len(rows) // parts))
        source = f"json_populate_recordset(NULL::{table}, $1::json) AS k"
        jobs = []
        for lay in usable:
            sql = ordered_probe_sql(table, lay, source)
            for i in range(0, len(rows), step):
                jobs.append((sql, ["[" + ",".join(rows[i:i + step]) + "]"]))
        await asyncio.wait_for(_run_jobs(pool, jobs, TIMEOUT_S), TIMEOUT_S)
        return {"ms": round((time.monotonic() - t0) * 1000), "rows": len(rows),
                "probes": len(jobs), "indexes": len(usable)}
    except Exception as exc:  # best effort: the INSERT runs as it would have
        from ...utils.exception_detail import describe_exception
        logger.info("derived-table prefetch skipped for %s after %.0f ms: %s", table,
                    (time.monotonic() - t0) * 1000, describe_exception(exc))
        return None


class DerivedWarmer:
    """`warm_derived` bound to one write; collects a summary for its log line.

    The bulk write creates one when its prefetch would run (same gate) and
    passes it to the syncs; a sync given None derives exactly as before.
    """

    def __init__(self, db_impl, space_id: str):
        from .space_names import space_prefix
        self._db = db_impl
        self._prefix = space_prefix(space_id) + "_"
        self.done: List[Tuple[str, dict]] = []

    async def __call__(self, conn, table, select_sql, args, insert_cols) -> None:
        out = await warm_derived(self._db, conn, table, select_sql, args, insert_cols)
        if out:
            self.done.append((table, out))

    def summary(self) -> str:
        return ", ".join(f"{t.removeprefix(self._prefix)}={o['rows']} rows/"
                         f"{o['probes']} probes/{o['ms']} ms" for t, o in self.done)


def derived_warmer(db_impl, space_id: str, n_quads: int) -> Optional[DerivedWarmer]:
    """A warmer for a write of `n_quads`, or None below the prefetch's gate."""
    if not (ENABLED and DERIVED and POOL_SIZE > 0) or n_quads < MIN_QUADS:
        return None
    return DerivedWarmer(db_impl, space_id)
