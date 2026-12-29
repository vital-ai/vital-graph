"""Build `{space}_frame_slot` — the frame collapse without hardcoded roles.

`frame_entity` names two `hasKGSlotType` VALUES in its columns
(`source_entity_uuid`, `dest_entity_uuid`) and its builder filters to them.
Those values are data, not schema: another frame schema uses different ones, or
more than two slots per frame, and gets no collapse and no warning
(`issues/183`).

This table keeps the role as data — one row per (frame, slot):

    frame_uuid  slot_uuid  role_uuid  entity_uuid  context_uuid  frame_type_uuid

so a query arm collapses to one join carrying `role_uuid = <that arm's
constant>`, whatever the constant happens to be.

WHAT IT DOES NOT DO. It does not decide which slots are "interesting". Every
slot reachable from a frame through `Edge_hasKGSlot` and carrying a
`hasKGSlotType` gets a row, including one with no `hasEntitySlotValue` — that
slot is still a slot of that frame, and filtering it out here would change which
frames the table describes rather than only how fast it answers.
"""

from __future__ import annotations

import logging
import uuid
from typing import Dict, List, Optional
from .space_names import space_prefix

logger = logging.getLogger(__name__)

SLOT_TYPE_URI = "http://vital.ai/ontology/haley-ai-kg#hasKGSlotType"
SLOT_VALUE_URI = "http://vital.ai/ontology/haley-ai-kg#hasEntitySlotValue"
VITALTYPE_URI = "http://vital.ai/ontology/vital-core#vitaltype"

_VITALGRAPH_NS = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


def _term_uuid(text: str) -> uuid.UUID:
    return uuid.uuid5(_VITALGRAPH_NS, f"{text}\x00U")


_SLOT_TYPE_UUID = _term_uuid(SLOT_TYPE_URI)
_SLOT_VALUE_UUID = _term_uuid(SLOT_VALUE_URI)
_VITALTYPE_UUID = _term_uuid(VITALTYPE_URI)


def _secondary_index_ddl(space_id: str) -> List[tuple]:
    """`(index_name, CREATE INDEX statement)` for frame_slot's secondary indexes.

    From the schema, not the catalogue: the rebuild restores what the schema
    declares, so an index missing before the rebuild exists after it.
    """
    from .sparql_sql_schema import SparqlSQLSchema
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    out = []
    for stmt in SparqlSQLSchema().create_space_indexes_sql(space_id):
        if stmt.startswith("CREATE INDEX") and f" ON {t_fs} " in stmt:
            name = stmt.split("IF NOT EXISTS ", 1)[1].split(" ON ", 1)[0].strip()
            out.append((name, stmt))
    return out


# The rebuild's index builds sort in memory up to this; it only RAISES the
# setting (production's parameter group sets 2 GB).
_REBUILD_MAINTENANCE_WORK_MEM = "1GB"


async def resync_frame_slot_table(conn, space_id: str) -> int:
    """Rebuild the whole table. Returns rows inserted.

    DROPS THE SECONDARY INDEXES FOR THE LOAD and rebuilds them after
    (`issues/289`). Measured on a 50.6M-quad / 5M-edge space, 3,877,000 rows:

        insert with all 7 indexes in place          357 s
        drop 6, insert (pkey only), rebuild 6        79 s   (64 s + 15 s)

    The six secondaries are keyed on UUIDs, so maintaining them row by row is a
    random write per index per row; built afterwards each is one sorted pass.
    The primary key stays: `DISTINCT ON` already emits rows in its order, so it
    is appended to, and the per-write sync's `ON CONFLICT` keeps working.

    ONE TRANSACTION. Readers wait on the TRUNCATE's lock rather than seeing a
    half-built table or one without its indexes, and a failure rolls everything
    back -- the old rows and the old indexes -- so nothing is left un-indexed.
    Inside a caller's transaction this is a savepoint, with the same effect.

    The statement itself was always the efficient shape (hash joins over
    index-only scans: 53 s for the SELECT alone). A 30-minute timeout on this
    space was a machine swapping, not a slow query; see the issue.
    """
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    t_edge = f"{space_prefix(space_id)}_edge"
    t_quad = f"{space_prefix(space_id)}_rdf_quad"
    secondaries = _secondary_index_ddl(space_id)

    async with conn.transaction():
        if await conn.fetchval(
                "SELECT pg_size_bytes(current_setting('maintenance_work_mem')) "
                "< pg_size_bytes($1)", _REBUILD_MAINTENANCE_WORK_MEM):
            await conn.execute(
                f"SET LOCAL maintenance_work_mem = '{_REBUILD_MAINTENANCE_WORK_MEM}'")
        await conn.execute(f"TRUNCATE {t_fs}")
        for name, _ddl in secondaries:
            await conn.execute(f"DROP INDEX IF EXISTS {name}")
        result = await conn.execute(f"""
        INSERT INTO {t_fs} (frame_uuid, slot_uuid, role_uuid, entity_uuid,
                            context_uuid, frame_type_uuid)
        SELECT DISTINCT ON (emv.source_node_uuid, emv.dest_node_uuid, emv.context_uuid)
            emv.source_node_uuid,
            emv.dest_node_uuid,
            st.object_uuid,          -- the ROLE, as data. No filter.
            sv.object_uuid,
            emv.context_uuid,
            vt.object_uuid
        FROM {t_edge} emv
        JOIN {t_quad} st
          ON st.subject_uuid = emv.dest_node_uuid
         AND st.predicate_uuid = $1
        -- LEFT, deliberately: a slot with a role but no value is still a slot
        -- of this frame (see the module docstring).
        LEFT JOIN {t_quad} sv
          ON sv.subject_uuid = emv.dest_node_uuid
         AND sv.predicate_uuid = $2
        LEFT JOIN {t_quad} vt
          ON vt.subject_uuid = emv.source_node_uuid
         AND vt.context_uuid = emv.context_uuid
         AND vt.predicate_uuid = $3
    """, _SLOT_TYPE_UUID, _SLOT_VALUE_UUID, _VITALTYPE_UUID)
        for _name, ddl in secondaries:
            await conn.execute(ddl)
        await conn.execute(f"ANALYZE {t_fs}")

    n = int(result.split()[-1]) if result else 0
    logger.info("resync_frame_slot_table(%s): %d rows inserted, %d indexes rebuilt",
                space_id, n, len(secondaries))
    return n


async def backfill_frame_slot_table(
        conn, space_id: str, timeout: float | None = None) -> int:
    """Add only the MISSING frame_slot rows — no TRUNCATE, no rebuild.

    The non-blocking counterpart of `resync_frame_slot_table`, which TRUNCATEs
    and holds ACCESS EXCLUSIVE: a plain `INSERT ... ON CONFLICT DO NOTHING`
    taking only ROW EXCLUSIVE, so concurrent frame-slot queries keep running.

    Omitted when `frame_entity` was retired (`issues/183`), along with
    `cleanup_stale_frame_slot`, which left the maintenance self-heal path with
    only the blocking rebuild. Row validity is defined exactly as the resync
    defines it, and the role is carried as DATA — `st.object_uuid` is selected,
    never compared against a URI this module names.
    """
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    t_edge = f"{space_prefix(space_id)}_edge"
    t_quad = f"{space_prefix(space_id)}_rdf_quad"

    result = await conn.execute(f"""
        INSERT INTO {t_fs} (frame_uuid, slot_uuid, role_uuid, entity_uuid,
                            context_uuid, frame_type_uuid)
        SELECT DISTINCT ON (emv.source_node_uuid, emv.dest_node_uuid, emv.context_uuid)
            emv.source_node_uuid,
            emv.dest_node_uuid,
            st.object_uuid,
            sv.object_uuid,
            emv.context_uuid,
            vt.object_uuid
        FROM {t_edge} emv
        JOIN {t_quad} st
          ON st.subject_uuid = emv.dest_node_uuid
         AND st.predicate_uuid = $1
        LEFT JOIN {t_quad} sv
          ON sv.subject_uuid = emv.dest_node_uuid
         AND sv.predicate_uuid = $2
        LEFT JOIN {t_quad} vt
          ON vt.subject_uuid = emv.source_node_uuid
         AND vt.context_uuid = emv.context_uuid
         AND vt.predicate_uuid = $3
        ON CONFLICT DO NOTHING
    """, _SLOT_TYPE_UUID, _SLOT_VALUE_UUID, _VITALTYPE_UUID, timeout=timeout)

    inserted = int(result.split()[-1]) if result else 0
    if inserted:
        await conn.execute(f"ANALYZE {t_fs}", timeout=timeout)
    logger.info("backfill_frame_slot_table(%s): %d rows inserted",
                space_id, inserted)
    return inserted


async def frame_slot_row_count(conn, space_id: str) -> int:
    return await conn.fetchval(f"SELECT count(*) FROM {space_prefix(space_id)}_frame_slot")


# Spaces whose `{space}_frame_slot` is known to exist. Only a True short-circuits,
# so a space migrated while the process is running is picked up on its next write
# rather than needing a restart -- the same convention `ensure_frame_slot_table`
# uses for its readiness cache.
_frame_slot_present: Dict[str, bool] = {}


def reset_present_cache() -> None:
    _frame_slot_present.clear()


async def _table_present(conn, space_id: str) -> bool:
    """Whether the derived table exists at all, so a write may maintain it.

    NOT `ensure_frame_slot_table`, which is the READ gate and answers "exists AND
    holds rows". A table that exists and is empty must still be maintained by
    writes or it would never fill, so the write side asks the weaker question.

    WHY THIS EXISTS. `migrate_frame_slot_table` states the contract plainly: "a
    space that is NOT migrated keeps working ... the rewrite declines, and queries
    fall back to the quad joins". That held for reads and NOT for writes -- the
    sync helpers named the table unconditionally, so on an unmigrated space every
    delete failed with `relation "{space}_frame_slot" does not exist`. Observed on
    the dev instance with 38 of 41 spaces unmigrated, which made the contract
    false for the majority of them.

    Checked with `to_regclass` rather than `information_schema`: it is a single
    catalogue lookup, and it must not be a failed statement that gets caught,
    because these run inside the caller's write transaction and a raised error
    would poison it.
    """
    if _frame_slot_present.get(space_id):
        return True
    present = await conn.fetchval(
        "SELECT to_regclass($1)", f"public.{space_prefix(space_id)}_frame_slot") is not None
    _frame_slot_present[space_id] = present
    if not present:
        logger.debug(
            "%s_frame_slot absent — not maintaining it for this write. Run "
            "`python scripts/migrate_frame_slot_table.py --space %s --apply` "
            "to enable the frame-slot collapse for this space.",
            space_id, space_id)
    return present


async def _forced(conn, sql, *args):
    """Run with a CUSTOM plan.

    `sync_frame_entity_table` measured the reason: PostgreSQL switches a
    prepared statement to a GENERIC plan after five executions, and for this
    shape — an array of touched uuids, where the right plan depends entirely on
    how many there are — it is catastrophically wrong. Measured there: ~1 ms for
    runs 1-5, then EIGHT SECONDS from run six onward, permanently, because a
    prepared statement lives as long as the pooled connection.
    """
    if conn.is_in_transaction():
        await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
        return await conn.execute(sql, *args)
    async with conn.transaction():
        await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
        return await conn.execute(sql, *args)


async def sync_frame_slot_after_edge_insert(conn, space_id: str,
                                            touched_uuids: List[uuid.UUID],
                                            frames: Optional[List[uuid.UUID]] = None,
                                            warm=None) -> int:
    """Re-derive `frame_slot` rows for every frame a write touched.

    A frame is affected if the write touched the frame, one of its slots, or the
    edge joining them — all three positions are matched. `sync_frame_entity_table`
    records what matching only the frame cost: repointing a slot's
    `hasEntitySlotValue` touches the SLOT, nothing matched, and the derived table
    kept naming the old entity — silently, with the row count unchanged, so no
    drift check could see it.

    `DO UPDATE`, not `DO NOTHING`. The frame-entity path pairs DO NOTHING with a
    delete-first call; if that delete is ever missed the stale row survives. An
    upsert cannot go stale that way and costs nothing when the row is unchanged.

    `frames`, when given, is the caller's exact answer to "which frames own an
    edge that starts at, ends at, or is a touched uuid", and replaces the
    `_edge_owners` probe (2.1 s on a production decision write). The bulk write
    passes it only when every touched subject is new to the space: no stored
    edge can then name one, so the owners are the sources of the edge rows the
    write itself just inserted.

    `warm`: the bulk write's `write_prefetch.DerivedWarmer`, which warms the
    table's index leaves for the rows each INSERT is about to write. None
    derives exactly as before.
    """
    if not touched_uuids:
        return 0
    if frames is not None and not frames:
        return 0
    if not await _table_present(conn, space_id):
        return 0
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    t_edge = f"{space_prefix(space_id)}_edge"
    t_quad = f"{space_prefix(space_id)}_rdf_quad"

    from .sync_edge_table import chunk_uuids

    async def _frame_chunks():
        if frames is not None:
            for chunk in chunk_uuids(list(dict.fromkeys(frames))):
                yield chunk
            return
        for chunk in chunk_uuids(touched_uuids):
            yield await _edge_owners(conn, space_id, chunk)

    n = 0
    async for frames_chunk in _frame_chunks():
        # THE FRAMES FIRST, AS AN ARRAY (`issues/273`). This was
        # `emv.source_node_uuid IN (SELECT source_node_uuid FROM edge WHERE ...)`
        # inside the INSERT, and the planner hash-joined it against a SEQUENTIAL
        # scan of the whole edge table, plus every slot-type quad in the space:
        # on a UW-sized space (200,880 edges) 62-72 ms to derive 372 rows for one
        # decision write, a cost tracking the space rather than the write. The
        # same set resolved by its own BitmapOr lookup and passed as `= ANY` is
        # an index probe per frame. Same rows: the subquery's result IS this set.
        if not frames_chunk:
            continue
        sel = f"""
            SELECT DISTINCT ON (emv.source_node_uuid, emv.dest_node_uuid, emv.context_uuid)
                emv.source_node_uuid, emv.dest_node_uuid, st.object_uuid,
                sv.object_uuid, emv.context_uuid, vt.object_uuid
            FROM {t_edge} emv
            JOIN {t_quad} st
              ON st.subject_uuid = emv.dest_node_uuid AND st.predicate_uuid = $1
            LEFT JOIN {t_quad} sv
              ON sv.subject_uuid = emv.dest_node_uuid AND sv.predicate_uuid = $2
            LEFT JOIN {t_quad} vt
              ON vt.subject_uuid = emv.source_node_uuid
             AND vt.context_uuid = emv.context_uuid
             AND vt.predicate_uuid = $3
            WHERE emv.source_node_uuid = ANY($4::uuid[])"""
        args = (_SLOT_TYPE_UUID, _SLOT_VALUE_UUID, _VITALTYPE_UUID, frames_chunk)
        cols = "frame_uuid, slot_uuid, role_uuid, entity_uuid, context_uuid, frame_type_uuid"
        if warm is not None:
            await warm(conn, t_fs, sel, args, cols)
        result = await _forced(conn, f"""
            INSERT INTO {t_fs} ({cols})
            {sel}
            ON CONFLICT (frame_uuid, slot_uuid, context_uuid) DO UPDATE
               SET role_uuid       = EXCLUDED.role_uuid,
                   entity_uuid     = EXCLUDED.entity_uuid,
                   frame_type_uuid = EXCLUDED.frame_type_uuid
        """, *args)
        n += int(result.split()[-1]) if result else 0
    if n:
        logger.debug("sync_frame_slot_after_edge_insert(%s): %d row(s)", space_id, n)
    return n


async def _edge_owners(conn, space_id: str,
                       touched_uuids: List[uuid.UUID]) -> List[uuid.UUID]:
    """Source nodes of every edge that starts at, ends at, or IS a touched uuid.

    Exactly the set the after-insert re-derive used to compute in a subquery;
    resolved on its own so the INSERT can probe the edge table by `= ANY`.
    """
    if not touched_uuids:
        return []
    rows = await conn.fetch(
        f"SELECT DISTINCT source_node_uuid FROM {space_prefix(space_id)}_edge "
        f"WHERE source_node_uuid = ANY($1::uuid[]) "
        f"   OR dest_node_uuid = ANY($1::uuid[]) "
        f"   OR edge_uuid = ANY($1::uuid[])",
        touched_uuids)
    return [r["source_node_uuid"] for r in rows]


async def _edge_source_nodes(conn, space_id: str,
                             touched_uuids: List[uuid.UUID]) -> List[uuid.UUID]:
    """Frames that own any touched slot or touched edge (`issues/253`).

    The eager half of `sync_frame_slot_before_delete`'s filter: the frames a
    pending delete can reach INDIRECTLY, because a write that repoints a slot
    touches the slot and not the frame. Runs in the caller's transaction and
    immediately before the DELETE, so it reads exactly the edge rows the
    subquery form would have read.

    Both arms are indexable — `dest_node_uuid` by `idx_{space}_edge_dst_src` and
    `edge_uuid` by `idx_{space}_edge_edge` — so this is the cheap half of the
    trade: one bitmap lookup instead of a table scan downstream.
    """
    if not touched_uuids:
        return []
    rows = await conn.fetch(
        f"SELECT DISTINCT source_node_uuid FROM {space_prefix(space_id)}_edge "
        f"WHERE dest_node_uuid = ANY($1::uuid[]) OR edge_uuid = ANY($1::uuid[])",
        touched_uuids)
    return [r["source_node_uuid"] for r in rows]


async def sync_frame_slot_before_delete(conn, space_id: str,
                                        subject_uuids: List[uuid.UUID],
                                        context_uuid: Optional[uuid.UUID] = None) -> int:
    """Drop `frame_slot` rows a pending delete invalidates.

    Resolves slots and edges back to their frame, for the reason the
    frame-entity twin records: deleting only `frame_uuid = ANY(subjects)` misses
    an UPDATE that repoints a slot, because that write touches the slot, not the
    frame.
    """
    if not subject_uuids:
        return 0
    if not await _table_present(conn, space_id):
        return 0
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    # BOTH ARMS `= ANY(array)` SO THE PLANNER CAN BitmapOr THEM (`issues/253`,
    # applying `issues/238`'s fix to this table). The second arm used to be
    #
    #     OR frame_uuid IN (SELECT source_node_uuid FROM {space}_edge
    #                       WHERE dest_node_uuid = ANY($1) OR edge_uuid = ANY($1))
    #
    # evaluated inside this DELETE. A BitmapOr can only combine INDEXABLE
    # conditions and a subquery arm compiles to a hashed SubPlan, which is not
    # one — so a single unindexable arm forced the whole disjunction to a
    # SEQUENTIAL SCAN, giving this statement a cost proportional to TABLE SIZE
    # while it deletes a handful of rows. 238 fixed its twin in
    # `sync_entity_slot_sort` and this one was left behind; production logs on
    # 2026-09-30 then showed it as 96.6% of the four pre-delete scans.
    #
    # Measured locally on a real 401,543-row `frame_slot` (474,031-row edge
    # table), realistic 15-subject write, 5 runs, both forms deleting the same 7
    # rows: Seq Scan 37.0/38.0/348.3 ms and 11,260 buffers, against 0.045 ms and
    # 215 buffers plus a 0.054 ms resolve — 384x including the resolve.
    roots = await _edge_source_nodes(conn, space_id, subject_uuids)
    where = "(frame_uuid = ANY($1::uuid[]) OR frame_uuid = ANY($2::uuid[]))"
    if context_uuid is not None:
        result = await _forced(conn,
            f"DELETE FROM {t_fs} WHERE {where} AND context_uuid = $3",
            subject_uuids, roots, context_uuid)
    else:
        result = await _forced(conn, f"DELETE FROM {t_fs} WHERE {where}",
                               subject_uuids, roots)
    n = int(result.split()[-1]) if result else 0
    if n:
        logger.debug("sync_frame_slot_before_delete(%s): %d row(s)", space_id, n)
    return n


_FS_SWEEP_SCAN_ROWS = 50_000
_fs_sweep_cursor: dict = {}


async def cleanup_stale_frame_slot(conn, space_id: str,
                                   limit: int = 50_000,
                                   scan_rows: int = _FS_SWEEP_SCAN_ROWS) -> int:
    """Remove frame_slot rows whose defining chain is gone. Bounded.

    The delete-side counterpart. `sync_frame_slot_before_delete` needs a frame
    uuid list, which a SPARQL UPDATE cannot produce for WHERE-bound subjects, so
    without this those deletions leave rows asserting a slot that no longer
    exists (`issues/064` for the table this replaces). Omitting it when
    `frame_entity` was retired for `frame_slot` reintroduced exactly that
    defect: 14 rows survived a DROP GRAPH, and 14 more kept naming the old
    entity after a slot was repointed — invisible to any drift check, because a
    stale row is an EXTRA row and the counts still matched.

    Validity is defined exactly as `resync_frame_slot_table` defines it, and
    ROLE-AGNOSTICALLY: the frame must still reach THIS slot, and the slot must
    still carry the recorded role and the recorded entity. The role is read from
    the row, never named here — it is a data value, not schema (`issues/183`).

    Bounded and a plain DELETE, so it takes ROW EXCLUSIVE and does not block
    readers the way the resync's TRUNCATE does.

    THE ENTITY COMPARISON IS NULL-SAFE (`issues/265`). `entity_uuid` is NULL by
    design for a value slot — the builders LEFT JOIN `hasEntitySlotValue` — and
    this used to INNER JOIN it with `=`, which no NULL satisfies. So every
    value-slot row was "stale": production lost 50,000 valid rows per pass from
    `prod_kg_actions` on 2026-09-28, restored minutes later only because the
    backfill threshold happened to be cleared. `IS NOT DISTINCT FROM` keeps a
    value-slot row and still rejects one whose slot gained, lost or changed its
    entity.
    """
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    t_edge = f"{space_prefix(space_id)}_edge"
    t_quad = f"{space_prefix(space_id)}_rdf_quad"

    cursor = _fs_sweep_cursor.get(space_id) or "(0,0)"
    rows = await conn.fetch(f"""
        SELECT fs.ctid::text AS ctid,
               (NOT EXISTS (
                    SELECT 1
                    FROM {t_edge} emv
                    JOIN {t_quad} st ON st.subject_uuid = emv.dest_node_uuid
                        AND st.predicate_uuid = $1
                        AND st.object_uuid = fs.role_uuid
                    LEFT JOIN {t_quad} sv ON sv.subject_uuid = emv.dest_node_uuid
                        AND sv.predicate_uuid = $2
                    WHERE emv.source_node_uuid = fs.frame_uuid
                      AND emv.dest_node_uuid = fs.slot_uuid
                      AND emv.context_uuid = fs.context_uuid
                      AND sv.object_uuid IS NOT DISTINCT FROM fs.entity_uuid))
                   AS stale
        FROM (
            SELECT ctid, frame_uuid, slot_uuid, role_uuid, entity_uuid,
                   context_uuid
            FROM {t_fs}
            WHERE ctid > $3::text::tid
            ORDER BY ctid
            LIMIT {int(scan_rows)}
        ) fs
    """, _SLOT_TYPE_UUID, _SLOT_VALUE_UUID, cursor)

    if not rows:
        _fs_sweep_cursor[space_id] = None       # end of table: wrap next pass
        return 0
    _fs_sweep_cursor[space_id] = rows[-1]["ctid"]

    stale_ctids = [r["ctid"] for r in rows if r["stale"]][:int(limit)]
    if not stale_ctids:
        return 0

    result = await conn.execute(
        f"DELETE FROM {t_fs} WHERE ctid = ANY($1::text[]::tid[])", stale_ctids)
    deleted = int(result.split()[-1]) if result else 0
    if deleted:
        logger.info("cleanup_stale_frame_slot(%s): removed %d stale row(s) "
                    "from a %d-row window", space_id, deleted, len(rows))
    return deleted


async def delete_frame_slot_for_context(conn, space_id: str,
                                        context_uuid: uuid.UUID) -> int:
    """Drop every row for one graph — the counterpart of a graph-level delete."""
    if not await _table_present(conn, space_id):
        return 0
    result = await conn.execute(
        f"DELETE FROM {space_prefix(space_id)}_frame_slot WHERE context_uuid = $1", context_uuid)
    return int(result.split()[-1]) if result else 0


async def frame_slot_drift(conn, space_id: str, timeout: float = None) -> tuple:
    """(expected, actual) row counts for `{space}_frame_slot`.

    Expected is one row per (frame, slot, context) reachable through
    `Edge_hasKGSlot` where the slot carries a `hasKGSlotType` — the same
    condition the builder uses, with no role filter, because there is no
    privileged role (`issues/183`).

    ONE STATEMENT, SO ONE SNAPSHOT (`issues/268`). The two counts were two
    statements, each with its own snapshot under READ COMMITTED. The expected
    count is a multi-second scan, so rows written during it were counted by the
    `count(*)` that ran after it and not by the scan: a phantom SURPLUS of 2-30
    rows on a 3.05M-row production table under write load, reported as drift.

    `timeout` is the CLIENT-side cancel (`issues/149`); it was accepted and never
    passed to the driver.
    """
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    t_edge = f"{space_prefix(space_id)}_edge"
    t_quad = f"{space_prefix(space_id)}_rdf_quad"
    row = await conn.fetchrow(f"""
        SELECT
          (SELECT count(*) FROM (
             SELECT DISTINCT emv.source_node_uuid, emv.dest_node_uuid, emv.context_uuid
             FROM {t_edge} emv
             JOIN {t_quad} st ON st.subject_uuid = emv.dest_node_uuid
              AND st.predicate_uuid = $1) x) AS expected,
          (SELECT count(*) FROM {t_fs}) AS actual""",
        _SLOT_TYPE_UUID, timeout=timeout)
    return int(row["expected"] or 0), int(row["actual"] or 0)


async def frame_slot_orphan_rate(conn, space_id: str) -> float:
    """Fraction of rows whose frame no longer has the edge that produced them.

    Counts agreeing does NOT mean the rows are right. A space reloaded in place,
    or under a new graph URI, leaves this table a faithful materialisation of
    the PREVIOUS contents: same size, disjoint set, drift zero, every traversal
    empty. `issues/041` is that failure, and only a referential probe sees it.
    """
    t_fs = f"{space_prefix(space_id)}_frame_slot"
    t_edge = f"{space_prefix(space_id)}_edge"
    total = await conn.fetchval(f"SELECT count(*) FROM {t_fs}")
    if not total:
        return 0.0
    orphans = await conn.fetchval(f"""
        SELECT count(*) FROM {t_fs} fs
        WHERE NOT EXISTS (
          SELECT 1 FROM {t_edge} e
          WHERE e.source_node_uuid = fs.frame_uuid
            AND e.dest_node_uuid  = fs.slot_uuid
            AND e.context_uuid    = fs.context_uuid)""")
    return float(orphans or 0) / float(total)
