"""Incremental and full sync for the {space}_entity_slot_sort table.

WHAT IT IS. One row per SLOT reachable by the two-hop membership walk
`entity -Edge_hasEntityKGFrame-> frame -Edge_hasKGSlot-> slot`, carrying that
slot's value and the three types the walk was discriminated by. It exists so a
sort on a slot value — `SortCriteria(sort_type="entity_frame_slot")`, the
"sort leads by Company" shape — becomes an ordered index scan instead of a
six-way join.

WHY, with the number. `issues/096`. Sorting 2,863 KGLeads by a CompanyName slot
walked entity -> frame -> EVERY slot (~24 per frame), fetched the text value for
all 68,683, and only then asked which were CompanyName: 360 ms and 423,742
buffers for 25 rows. Against this table the same page is **4.2 ms and 58
buffers**, and — because the index is ordered by value — it stays flat as the
page deepens (9.5 ms at offset 500, 6.1 ms at offset 2000) rather than growing
with OFFSET. Prototyped on `prod_kg` before being built: 126,452 rows, 38 MB,
1.6% of that space's quad table, covering all 99 of its slot types.

WHY NOT THE OTHER OPTIONS, since a derived table is the expensive answer:

  * Extended statistics on `(predicate_uuid, object_uuid)` are already in place
    and already working — the SCAN estimates are good. The misplan is JOIN
    selectivity collapsing to `rows=1` across six joins, which per-table
    statistics do not describe.
  * The semi-join rewrite, which is what rescued the analogous high-cardinality
    FILTER queries, is structurally unavailable to a SORT. `semijoin.py:736`:
    "a semi-join collapses the right side to its join key, so a projected value
    could not be produced from it" — and a sort must project the value it sorts
    by. `:753` refuses to cross a GROUP BY at all.
  * `frame_entity` indexes CONNECTOR frames (a frame joining two entities), not
    entity->frame membership. Different relation; it cannot serve this walk.

CATEGORY: STRUCTURAL MIRROR (`planning_sql/derived_table_maintenance.md`).
Absence is a WRONG ORDER, not a slow one, so there is no acceptable staleness
window and this is maintained incrementally on every write path. It is the third
such table, and the two that came before it have both shipped stale in
production — `issues/041` (empty on every space) and an edge table once ~25%
incomplete — which is why the drift probe and the resync exist here from the
start rather than being added after the first incident.

COVERAGE: NESTED FRAMES, to `MAX_FRAME_DEPTH`. The walk is
`entity -Edge_hasEntityKGFrame-> frame ( -Edge_hasKGFrame-> frame )*
-Edge_hasKGSlot-> slot`, and `frame_type_path` holds the ordered frame types
from the entity down to the slot's parent.

The first version stopped at ONE hop and stored a single `frame_type_uuid`. That
silently excluded every slot under a child frame — on `prod_kg`,
`GuarantorEmail` and `GuarantorPhone`, 2,863 each, reachable only through
`PersonalGuarantorContactFrame`, which is reached by `Edge_hasKGFrame` 2,863
times and by `Edge_hasEntityKGFrame` zero times. Two of the eight columns the
portal's lead list renders were simply absent, and nothing about the table said
so. Storing the PATH rather than one level is what fixed it.

STILL NOT A GENERAL SLOT PROJECTION, for a different reason now. Every row is
reached through at least one frame, so a slot attached DIRECTLY to an entity
(`entity -Edge_hasKGSlot-> slot`, which `sort_type="frame_slot"` with an empty
`frame_path` describes) is not here. `fast_slot_sort` declines that shape rather
than answering it from frame-borne rows, which would be a wrong answer rather
than a slow one.

DEPENDS ON `edge`, so edge sync runs first, exactly as `frame_entity` does. An
incomplete edge table yields an incomplete table here; that is inherited, not
introduced.

All functions take an asyncpg connection already inside a transaction.
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import List, Optional
from .space_names import space_prefix

logger = logging.getLogger(__name__)

HALEY = "http://vital.ai/ontology/haley-ai-kg#"
CORE = "http://vital.ai/ontology/vital-core#"

ENTITY_FRAME_EDGE_URI = f"{HALEY}Edge_hasEntityKGFrame"
SLOT_EDGE_URI = f"{HALEY}Edge_hasKGSlot"
CHILD_FRAME_EDGE_URI = f"{HALEY}Edge_hasKGFrame"
SLOT_TYPE_URI = f"{HALEY}hasKGSlotType"
FRAME_TYPE_URI = f"{HALEY}hasKGFrameType"
ENTITY_TYPE_URI = f"{HALEY}hasKGEntityType"

# Every predicate a KGSlot can carry its value under. Enumerated rather than
# matched by name: a `LIKE '%SlotValue'` would also pick up a future predicate
# nobody has considered, and this table's rows would silently change meaning.
# Kept in sync with `KGQueryCriteriaBuilder._get_slot_value_property`.
SLOT_VALUE_URIS = (
    f"{HALEY}hasTextSlotValue",
    f"{HALEY}hasBooleanSlotValue",
    f"{HALEY}hasDateTimeSlotValue",
    f"{HALEY}hasIntegerSlotValue",
    f"{HALEY}hasDoubleSlotValue",
    f"{HALEY}hasCurrencySlotValue",
    f"{HALEY}hasUriSlotValue",
    f"{HALEY}hasChoiceSlotValue",
    f"{HALEY}hasJsonSlotValue",
    f"{HALEY}hasLongSlotValue",
)

# Deterministic UUID namespace (same as sparql_sql_space_impl).
_VITALGRAPH_NS = uuid.UUID('6ba7b810-9dad-11d1-80b4-00c04fd430c8')


def _u(uri: str) -> uuid.UUID:
    """Term uuid for a URI, by the same rule the write path uses."""
    return uuid.uuid5(_VITALGRAPH_NS, f"{uri}\x00U")


_ENTITY_FRAME_EDGE = _u(ENTITY_FRAME_EDGE_URI)
# Literals for `entity_slot_sort_coverage`, which takes no parameters (`issues/309`).
_VITALTYPE_UUID = _u(f"{CORE}vitaltype")
_EDGE_SOURCE_UUID = _u(f"{CORE}hasEdgeSource")
_SLOT_EDGE = _u(SLOT_EDGE_URI)
_CHILD_FRAME_EDGE = _u(CHILD_FRAME_EDGE_URI)
_SLOT_TYPE = _u(SLOT_TYPE_URI)
_FRAME_TYPE = _u(FRAME_TYPE_URI)
_ENTITY_TYPE = _u(ENTITY_TYPE_URI)
_SLOT_VALUE_PREDS = [_u(x) for x in SLOT_VALUE_URIS]


# How many frame hops the walk will follow below the entity. Measured on
# `prod_kg`: real nesting reaches depth 3 (41,730 frames at 1, 18,551 at 2,
# 6 at 3) and terminates, so 6 is slack rather than a limit anyone is near.
#
# It exists because nothing in the model forbids a frame cycle, and a recursive
# CTE that meets one does not return. A bounded walk that misses a hypothetical
# depth-7 frame degrades to "the sort falls back to SPARQL for it"; an unbounded
# one that meets a cycle takes the connection down.
MAX_FRAME_DEPTH = 6


def _select_rows(space_id: str, where: str, *, seed_param: str = None) -> str:
    """The derivation itself: the walk, as one SELECT.

    Used verbatim by the full resync, the backfill and the incremental
    re-derive, so those three cannot disagree about what the table means. That
    they CAN disagree is how `edge` ended up with an `ensure` path and a
    `resync` path that were both defective in different ways
    (`edge_table_integrity_bug.md`).

    The walk is `entity -Edge_hasEntityKGFrame-> frame ( -Edge_hasKGFrame->
    frame )* -Edge_hasKGSlot-> slot`, and `frame_type_path` records the ordered
    frame types from the entity down to the slot's parent — which is exactly
    what a `SortCriteria.frame_path` names, so the read side matches the whole
    array rather than one level.

    Storing a PATH rather than the immediate frame type is what makes nested
    frames representable at all. The first version stored a single
    `frame_type_uuid`, which silently excluded every slot under a child frame:
    on `prod_kg` that was `GuarantorEmail` and `GuarantorPhone`, 2,863 each,
    reachable only through `PersonalGuarantorContactFrame` — a child frame.

    `$1..$5` are the discriminating type uuids, `$6` the value predicates.
    `where` supplies the incremental restriction and its own parameters.
    """
    t_edge = f"{space_prefix(space_id)}_edge"
    t_quad = f"{space_prefix(space_id)}_rdf_quad"
    t_term = f"{space_prefix(space_id)}_term"
    # SEEDS the recursion; it used not to, and that was the whole cost.
    #
    # The base case selected EVERY entity->frame edge in the space, and the
    # touched-set filter sat in the outer SELECT where PostgreSQL cannot push
    # it into a recursive CTE. So an incremental write materialised the entire
    # frame graph and discarded nearly all of it. Measured on production:
    # 9,147 ms to produce 15 rows for 16 subjects, and the statement had burned
    # 3.7 hours of database time within hours of the deploy (mean 9,575 ms,
    # max 58,173 ms). Cost tracked the SPACE, not the change — lead_prod, a
    # quarter the size, cost a quarter as much.
    #
    # Seeded from the affected roots: 107 ms for the same 15 rows, and 1,011 ms
    # against 20,844 ms for 323 rows at 64 subjects. Row-identical to the
    # unseeded form in both, verified on production data.
    #
    # `seed_param` stays None for the full resync and the backfill, which must
    # walk everything. `_frame_roots` explains why a SUPERSET of roots is what
    # makes the seeded form provably equivalent.
    _seed = f" AND fe.source_node_uuid = ANY({seed_param})" if seed_param else ""
    # THE SLOT EDGES PER WALKED FRAME, WHEN SEEDED (`issues/273`). The recursive
    # CTE's row estimate is a guess, and with a plain join the planner
    # merge-joined the seeded walk against EVERY slot edge of the space read in
    # `idx_edge_type_src` order: 149,251 edges and 128k buffers to derive 372
    # rows for one decision write on a UW-sized space (111-150 ms), again a cost
    # tracking the space. LATERAL makes it one `(edge_type, source)` index probe
    # per walked frame; `OFFSET 0` is load-bearing — without it the planner
    # pulls the subquery back up into a plain join and picks the merge join
    # again (measured: identical plan). The full resync and the backfill walk everything, where
    # the set-based join is the right plan, so they keep it.
    if seed_param:
        _slot_join = f"""JOIN LATERAL (
            SELECT se.edge_uuid, se.dest_node_uuid, se.context_uuid, se.source_node_uuid
            FROM {t_edge} se
            WHERE se.source_node_uuid = frame_w.frame_uuid
              AND se.context_uuid = frame_w.context_uuid
              AND se.edge_type_uuid = $2
            OFFSET 0
        ) slot_e ON TRUE"""
    else:
        _slot_join = f"""JOIN {t_edge} slot_e
          ON slot_e.source_node_uuid = frame_w.frame_uuid
         AND slot_e.context_uuid = frame_w.context_uuid
         AND slot_e.edge_type_uuid = $2"""
    return f"""
        WITH RECURSIVE frame_walk AS (
            -- Level 1: frames hanging directly off an entity.
            SELECT
                fe.source_node_uuid AS entity_uuid,
                fe.dest_node_uuid   AS frame_uuid,
                fe.context_uuid     AS context_uuid,
                ARRAY[ft.object_uuid] AS frame_type_path,
                -- The frame UUIDs walked, not stored — the incremental
                -- re-derive needs to match a touched INTERMEDIATE frame, and
                -- only the slot's immediate parent survives into the row.
                ARRAY[fe.dest_node_uuid] AS frame_uuid_path,
                1 AS depth
            FROM {t_edge} fe
            LEFT JOIN {t_quad} ft
              ON ft.subject_uuid = fe.dest_node_uuid
             AND ft.predicate_uuid = $4
             AND ft.context_uuid = fe.context_uuid
            WHERE fe.edge_type_uuid = $1{_seed}

            UNION ALL

            -- Child frames, appending their type to the path.
            SELECT
                w.entity_uuid,
                ce.dest_node_uuid,
                ce.context_uuid,
                w.frame_type_path || ft2.object_uuid,
                w.frame_uuid_path || ce.dest_node_uuid,
                w.depth + 1
            FROM frame_walk w
            JOIN {t_edge} ce
              ON ce.source_node_uuid = w.frame_uuid
             AND ce.context_uuid = w.context_uuid
             AND ce.edge_type_uuid = $7
            LEFT JOIN {t_quad} ft2
              ON ft2.subject_uuid = ce.dest_node_uuid
             AND ft2.predicate_uuid = $4
             AND ft2.context_uuid = ce.context_uuid
            WHERE w.depth < {MAX_FRAME_DEPTH}
        )
        SELECT
            slot_e.dest_node_uuid          AS slot_uuid,
            slot_e.context_uuid            AS context_uuid,
            frame_w.entity_uuid            AS entity_uuid,
            slot_e.source_node_uuid        AS frame_uuid,
            ent_t.object_uuid              AS entity_type_uuid,
            frame_w.frame_type_path        AS frame_type_path,
            slt_t.object_uuid              AS slot_type_uuid,
            val_t.term_text                AS value_text,
            val_t.num_val                  AS value_num,
            val_t.dt_val                   AS value_dt
        FROM frame_walk frame_w
        {_slot_join}
        -- The slot's type. INNER: a slot with no type cannot be selected by a
        -- sort criterion, so a row for it would never be read.
        JOIN {t_quad} slt_t
          ON slt_t.subject_uuid = slot_e.dest_node_uuid
         AND slt_t.predicate_uuid = $3
         AND slt_t.context_uuid = slot_e.context_uuid
        -- The value. INNER for the same reason: the sort orders BY this, and
        -- the generated SPARQL joins it as a required triple, so a valueless
        -- slot is absent from the answer either way.
        JOIN {t_quad} val_q
          ON val_q.subject_uuid = slot_e.dest_node_uuid
         AND val_q.predicate_uuid = ANY($6)
         AND val_q.context_uuid = slot_e.context_uuid
        JOIN {t_term} val_t ON val_t.term_uuid = val_q.object_uuid
        -- Entity type is LEFT for the same reason the frame types are, and the
        -- frame types are LEFT inside the walk above: an untyped entity or
        -- frame is still part of the graph, and an inner join would DROP it
        -- from the table — changing which rows it describes rather than only
        -- how fast it answers. An untyped level leaves a NULL in the path,
        -- which no typed criterion can match, which is the same answer SPARQL
        -- gives since it joins `hasKGFrameType` as a required triple.
        LEFT JOIN {t_quad} ent_t
          ON ent_t.subject_uuid = frame_w.entity_uuid
         AND ent_t.predicate_uuid = $5
         AND ent_t.context_uuid = frame_w.context_uuid
        WHERE {where}
    """


_INSERT_COLS = ("slot_uuid, context_uuid, entity_uuid, frame_uuid, "
                "entity_type_uuid, frame_type_path, slot_type_uuid, "
                "value_text, value_num, value_dt")

# One row per (slot, context). A slot carrying two different value predicates
# would otherwise produce two rows and double-count in a MIN/MAX; keeping the
# first is deterministic and matches what the SPARQL form returns, which also
# takes one value per slot.
_ON_CONFLICT = "ON CONFLICT (slot_uuid, context_uuid) DO NOTHING"


async def _type_args(space_id: str):
    return [_ENTITY_FRAME_EDGE, _SLOT_EDGE, _SLOT_TYPE, _FRAME_TYPE,
            _ENTITY_TYPE, _SLOT_VALUE_PREDS, _CHILD_FRAME_EDGE]


# ---------------------------------------------------------------------------
# Incremental — drop and re-derive, the same shape frame_entity uses
# ---------------------------------------------------------------------------

# A write can touch any node on the walk. Resolving a touched SLOT or EDGE back
# to the rows it invalidates is what makes an UPDATE work: repointing a slot's
# value touches only the slot, so a delete keyed on the entity would match
# nothing, the re-derive would hit ON CONFLICT DO NOTHING, and the row would
# keep the OLD value forever. The row COUNT never changes in that failure, so no
# drift check can see it — exactly the defect `sync_frame_entity_before_delete`
# documents having shipped.
#
# EVERY ARM IS `= ANY(array)` SO THE PLANNER CAN BitmapOr THEM (`issues/238`).
# The two edge indirections used to be `IN (SELECT dest_node_uuid FROM edge
# WHERE edge_uuid = ANY($1))`, evaluated inside this DELETE. A BitmapOr can only
# combine INDEXABLE conditions, and a subquery arm compiles to a hashed SubPlan,
# which is not one — so a single unindexable arm forced the whole disjunction to
# a SEQUENTIAL SCAN of the table. Measured on production: 647,255 calls, 59.6
# hours, and a per-call cost tracking TABLE SIZE (59 ms / 249 ms / 721 ms across
# 224k / 958k / 3.03M rows) while deleting eleven to thirty-five rows. The
# planner estimated 718,210 rows — 75% of the table — for a filter matching ~11.
#
# Resolving the edge destinations into `$2` first costs one index scan on
# the edge pkey (edge_uuid, context_uuid) and makes the cost proportional to the uuids passed in
# rather than to the table. All five reachability arms survive; see above for
# why each is load-bearing.
_TOUCHED_FILTER = """
    (slot_uuid = ANY($1::uuid[])
     OR entity_uuid = ANY($1::uuid[])
     OR frame_uuid = ANY($1::uuid[])
     OR slot_uuid = ANY($2::uuid[])
     OR frame_uuid = ANY($2::uuid[]))
"""


async def _edge_dest_nodes(conn, space_id: str,
                           touched_uuids: List[uuid.UUID]) -> List[uuid.UUID]:
    """Destinations of any edge whose `edge_uuid` is in *touched_uuids*.

    The eager half of `_TOUCHED_FILTER`. Runs in the caller's transaction and
    immediately before the DELETE, so it reads exactly the edge rows the
    subquery form would have read.
    """
    rows = await conn.fetch(
        f"SELECT dest_node_uuid FROM {space_prefix(space_id)}_edge WHERE edge_uuid = ANY($1::uuid[])",
        touched_uuids)
    return [r["dest_node_uuid"] for r in rows]


async def sync_entity_slot_sort_before_delete(
    conn, space_id: str, subject_uuids: List[uuid.UUID],
    context_uuid: Optional[uuid.UUID] = None,
) -> int:
    """Before quads are deleted, drop the rows they invalidate."""
    if not subject_uuids:
        return 0
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    edge_dests = await _edge_dest_nodes(conn, space_id, subject_uuids)
    if context_uuid:
        result = await conn.execute(
            f"DELETE FROM {t} WHERE {_TOUCHED_FILTER} AND context_uuid = $3",
            subject_uuids, edge_dests, context_uuid)
    else:
        result = await conn.execute(
            f"DELETE FROM {t} WHERE {_TOUCHED_FILTER}",
            subject_uuids, edge_dests)
    deleted = int(result.split()[-1]) if result else 0
    if deleted:
        logger.debug("entity_slot_sort before_delete(%s): %d rows",
                     space_id, deleted)
    return deleted



async def _frame_roots(conn, space_id: str, touched_uuids: List[uuid.UUID]):
    """Entity roots whose frame walk could reach anything in *touched_uuids*.

    Climbs UP the edge table — dest_node_uuid -> source_node_uuid — from every
    touched node, and from the destination of every touched EDGE uuid, to
    `MAX_FRAME_DEPTH`. Uses `idx_{space}_edge_dst_src`; measured 58-164 ms on a
    3.2M-row edge table.

    DELIBERATELY A SUPERSET. The climb returns intermediate frames as well as
    true entity roots, and it does not try to mirror the six disjuncts of the
    caller's WHERE (touched slot, touched entity, touched frame in the path,
    touched slot edge, and two edge_uuid -> dest_node_uuid indirections).
    Matching those one for one is where this would go wrong: a disjunct missed
    is a row not derived, and `issues/096` records that a wrong
    entity_slot_sort produces wrong SORT RESULTS, not merely a slow query.

    Over-approximating is safe by construction. Extra seeds only add candidate
    walks, and the outer WHERE that selects rows is unchanged, so a superset
    cannot lose a row — it can only do slightly more work. That property is
    what makes the seeded walk provably equivalent rather than equivalent-by-
    inspection, and it is what the equivalence test pins.
    """
    if not touched_uuids:
        return []
    t_edge = f"{space_prefix(space_id)}_edge"
    rows = await conn.fetch(f"""
        WITH RECURSIVE seed AS (
            SELECT unnest($1::uuid[]) AS n
            UNION
            SELECT dest_node_uuid FROM {t_edge} WHERE edge_uuid = ANY($1)
        ), climb AS (
            SELECT n, 0 AS d FROM seed
            UNION ALL
            SELECT e.source_node_uuid, c.d + 1
              FROM climb c
              JOIN {t_edge} e ON e.dest_node_uuid = c.n
             WHERE c.d < {MAX_FRAME_DEPTH}
        )
        SELECT DISTINCT n FROM climb
    """, touched_uuids)
    return [r["n"] for r in rows]


def _climb_new_edges(seeds, new_edges) -> set:
    """`_frame_roots`' climb, over the write's own new edge rows only."""
    up: dict = {}
    for _e, src, dst, _g, _vt in new_edges:
        up.setdefault(dst, []).append(src)
    reached = set(seeds)
    frontier = set(seeds)
    for _ in range(MAX_FRAME_DEPTH):
        frontier = {s for n in frontier for s in up.get(n, ())} - reached
        if not frontier:
            break
        reached |= frontier
    return reached


async def _new_subjects_delete_and_roots(conn, space_id: str, touched_uuids,
                                         new_subjects, new_edges):
    """The delete and the walk roots when every touched uuid is NEW TO THE SPACE.

    Same rows as `sync_entity_slot_sort_before_delete` + `_frame_roots`, without
    their probes. A new uuid had no term until this write, so no stored row of
    this table, and no stored edge row, names it (`bulk_load._insert_terms_unnest`).
    Hence:

    * `_edge_dest_nodes(touched)` is the destinations of the write's own new
      edges, the only edge rows whose `edge_uuid` is a touched uuid;
    * of `_TOUCHED_FILTER`'s five arms only the two over those destinations can
      match, and only for a destination that is NOT new (a new edge pointing at
      an existing slot or frame). For a decision write every destination is
      new, so the 1.1 s DELETE that deleted nothing is not run at all;
    * the climb from the touched set runs over the new edges in Python. A node
      it reaches that is not new may have stored edges above it, so the stored
      climb (`_frame_roots`) runs from those nodes only. Roots are a superset by
      design (see `_frame_roots`), so the union is safe.
    """
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    edge_dests = list(dict.fromkeys(e[2] for e in new_edges))
    old_dests = [d for d in edge_dests if d not in new_subjects]
    if old_dests:
        await conn.execute(
            f"DELETE FROM {t} WHERE slot_uuid = ANY($1::uuid[]) "
            f"OR frame_uuid = ANY($1::uuid[])", old_dests)
    reached = _climb_new_edges(set(touched_uuids) | set(edge_dests), new_edges)
    old_reached = [n for n in reached if n not in new_subjects]
    if old_reached:
        reached |= set(await _frame_roots(conn, space_id, old_reached))
    return list(reached)


def _seedable_roots(roots, new_subjects, new_edges) -> list:
    """The superset roots, less the new nodes that cannot start a walk.

    A root only matters at the walk's first level, as the SOURCE of an
    entity->frame edge (`fe.source_node_uuid = ANY(roots)`, probing
    `idx_edge_type_src`). A node new to the space has no stored edge row, so the
    only entity->frame edges it can be the source of are among the write's own
    new edges. A new node that is not such a source is dropped: on a decision
    write that is every slot, frame and edge uuid, around 1,100 probes for keys
    that cannot exist and ~160-220 cold index reads, against the one entity that
    can. Nodes that are not new keep the full superset (`_frame_roots`), since
    their stored edges are not known here.
    """
    sources = {e[1] for e in new_edges if e[4] == _ENTITY_FRAME_EDGE}
    return [r for r in roots if r not in new_subjects or r in sources]


async def sync_entity_slot_sort_after_edge_insert(
    conn, space_id: str, touched_uuids: List[uuid.UUID],
    new_subjects: Optional[set] = None,
    new_edges: Optional[List[tuple]] = None,
    warm=None,
) -> int:
    """After edge rows are inserted, derive the rows the write created.

    Deletes first, so a CHANGED value replaces its row rather than losing to
    ON CONFLICT DO NOTHING. Insert-only would make an update a silent no-op.

    `new_subjects` / `new_edges`: the bulk write passes these only when EVERY
    touched uuid is new to the space, with the edge rows it built from its own
    quads (`sync_edge_table.edge_rows_from_quads`). The delete and the roots
    then come from `_new_subjects_delete_and_roots` instead of probes.

    `warm`: the bulk write's `write_prefetch.DerivedWarmer` (index leaves for
    the rows the INSERT is about to write). None derives exactly as before.
    """
    if not touched_uuids:
        return 0
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    t_edge = f"{space_prefix(space_id)}_edge"

    all_new = (new_subjects is not None and new_edges is not None
               and all(u in new_subjects for u in touched_uuids))
    if all_new:
        roots = await _new_subjects_delete_and_roots(
            conn, space_id, touched_uuids, new_subjects, new_edges)
    else:
        await sync_entity_slot_sort_before_delete(conn, space_id, touched_uuids)

    # Re-derive over exactly the reach the delete used. The two are written to
    # mirror each other on purpose: a re-derive narrower than its delete drops
    # rows silently, and one wider than its delete is merely wasted work. The
    # `edge_uuid` sub-selects are the same resolution `_TOUCHED_FILTER` does.
    #
    # `frame_uuid_path && ...` is array OVERLAP, which is what catches a touched
    # INTERMEDIATE frame: only the slot's immediate parent reaches the row, so
    # matching on `frame_uuid` alone would miss a change two levels up and leave
    # every descendant slot describing the old graph.
    where = f"""
        (slot_e.dest_node_uuid = ANY($8)
         OR frame_w.entity_uuid = ANY($8)
         OR frame_w.frame_uuid_path && $8
         OR slot_e.edge_uuid = ANY($8)
         OR slot_e.dest_node_uuid IN (
              SELECT dest_node_uuid FROM {t_edge} WHERE edge_uuid = ANY($8))
         OR frame_w.frame_uuid_path && ARRAY(
              SELECT dest_node_uuid FROM {t_edge} WHERE edge_uuid = ANY($8)))
    """
    args = await _type_args(space_id)
    if all_new:
        roots = _seedable_roots(roots, new_subjects, new_edges)
    else:
        roots = await _frame_roots(conn, space_id, touched_uuids)
    if not roots:
        # Nothing in the graph reaches the touched set, so the walk would
        # derive nothing. The delete above still stands, which is correct:
        # rows that referenced these subjects are gone.
        return 0
    sel = _select_rows(space_id, where, seed_param='$9')
    if warm is not None:
        await warm(conn, t, sel, (*args, touched_uuids, roots), _INSERT_COLS)
    result = await conn.execute(
        f"INSERT INTO {t} ({_INSERT_COLS}) {sel} {_ON_CONFLICT}",
        *args, touched_uuids, roots)
    inserted = int(result.split()[-1]) if result else 0
    if inserted:
        logger.debug("entity_slot_sort after_insert(%s): %d rows",
                     space_id, inserted)
    return inserted


async def delete_entity_slot_sort_for_context(conn, space_id: str,
                                              context_uuid: uuid.UUID) -> int:
    """Drop every row for one graph. Pairs with clear/drop graph."""
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    result = await conn.execute(
        f"DELETE FROM {t} WHERE context_uuid = $1", context_uuid)
    return int(result.split()[-1]) if result else 0


# ---------------------------------------------------------------------------
# Full rebuild and repair
# ---------------------------------------------------------------------------

async def resync_entity_slot_sort(conn, space_id: str) -> int:
    """TRUNCATE and rebuild from the graph. For bulk loads and recovery."""
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    await conn.execute(f"TRUNCATE {t}")
    args = await _type_args(space_id)
    result = await conn.execute(
        f"INSERT INTO {t} ({_INSERT_COLS}) "
        f"{_select_rows(space_id, 'TRUE')} {_ON_CONFLICT}", *args)
    rows = int(result.split()[-1]) if result else 0
    logger.info("resync_entity_slot_sort(%s): %d rows", space_id, rows)
    return rows


async def backfill_entity_slot_sort(conn, space_id: str,
                                    timeout: float | None = None) -> int:
    """Insert missing rows WITHOUT truncating. **NOT on the maintenance loop.**

    `issues/151` replaced this with `backfill_entity_slot_sort_batch` there,
    because the full walk measured 216-303s and could not be run often enough to
    converge without starving reads (`issues/150`). Kept as an operator escape
    hatch for "fill everything now, I accept the cost" — which is a legitimate
    thing to want and has no other implementation. Do not put it back on a
    schedule.

    Takes only ROW EXCLUSIVE, so the maintenance job can repair drift while
    queries keep reading — the same reason `backfill_edge_table` exists rather
    than the drift detector calling the resync.

    `timeout` is asyncpg's CLIENT-side bound and is needed for the same reason
    `entity_slot_sort_drift` needs it: this is the SAME full walk, as an INSERT,
    and it measures ~133s on a 45M-quad space. The pool's `command_timeout=60`
    fires in the driver regardless of any server-side SET.

    Caller must ALSO raise the server fences (`maintenance_timeouts`).
    `issues/149` fixed the probe and left this running on the read path's, so it
    completed the diagnosis and then died on the repair — 3 statement timeouts
    at 60s and 43 LockNotAvailableError at the 10s lock fence, leaving the table
    at 40k rows against a ~2.83M target.
    """
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    args = await _type_args(space_id)
    result = await conn.execute(
        f"INSERT INTO {t} ({_INSERT_COLS}) "
        f"{_select_rows(space_id, 'TRUE')} {_ON_CONFLICT}", *args, timeout=timeout)
    rows = int(result.split()[-1]) if result else 0
    if rows:
        logger.info("backfill_entity_slot_sort(%s): %d rows added", space_id, rows)
    return rows


# How many entities one backfill batch derives. `issues/151` S3.
#
# The point of batching is that the walk becomes O(batch) instead of O(graph):
# the unseeded walk measured 216-303s on production and consumed 54% of
# wall-clock (`issues/150`), which is why the previous design could never
# finish. Seeded, the write path measured 32-1,473ms for its (smaller) seed
# sets.
#
# 500 is a STARTING POINT, not a measured optimum. Establish the real number
# from P2 in `issues/151` before trusting it.
ESS_BACKFILL_BATCH = int(os.getenv("VG_ESS_BACKFILL_BATCH", "500"))


async def backfill_entity_slot_sort_batch(
        conn, space_id: str, entity_type_uuid, batch_size: int = None,
        timeout: float | None = None) -> tuple[int, int]:
    """Derive slot-sort rows for ONE batch of entities of ONE type.

    `issues/151` S3. Replaces the O(graph) `backfill_entity_slot_sort` on the
    maintenance loop, which re-walks the entire graph to add whatever is
    missing and therefore cannot be run often enough to converge without
    starving reads (`issues/150`: 216-303s per walk, 54% duty cycle).

    Selects entities OF THIS TYPE with no rows in the table, then seeds
    `_select_rows` with them — the same seed the write path has used in
    production since `045988f`, measured row-identical against the full walk.
    Not new derivation logic; the existing seed pointed at a different source
    of UUIDs.

    Returns `(entities_selected, rows_inserted)`.

    Both numbers, because they answer different questions and the caller needs
    both to terminate correctly:

      selected == 0   this type is DONE. Nothing left that is absent.
      selected  > 0
        inserted > 0  progress.
        inserted == 0 the batch's entities derive nothing -- no frames, or no
                      slot VALUES. They stay absent, so they will be selected
                      again next cycle, forever. The caller must treat this as
                      "stop working on this type", not "keep going", or the
                      maintenance job spins on the same batch indefinitely.

    That second case is not hypothetical: the outer SELECT joins slot values
    and their terms as INNER, so an entity whose slots have types but no values
    derives nothing at all. The seeded-walk fixture originally hit exactly this
    and made every equivalence assertion vacuous.
    """
    n = int(batch_size or ESS_BACKFILL_BATCH)
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    rows = await conn.fetch(
        f"SELECT DISTINCT q.subject_uuid FROM {space_prefix(space_id)}_rdf_quad q "
        f"WHERE q.predicate_uuid = $1 AND q.object_uuid = $2 "
        f"  AND NOT EXISTS (SELECT 1 FROM {t} e "
        f"                   WHERE e.entity_uuid = q.subject_uuid) "
        f"LIMIT {n}",
        _ENTITY_TYPE, entity_type_uuid, timeout=timeout)
    seeds = [r["subject_uuid"] for r in rows]
    if not seeds:
        return 0, 0
    args = await _type_args(space_id)
    result = await conn.execute(
        f"INSERT INTO {t} ({_INSERT_COLS}) "
        f"{_select_rows(space_id, 'TRUE', seed_param=f'${len(args) + 1}')} "
        f"{_ON_CONFLICT}",
        *args, seeds, timeout=timeout)
    return len(seeds), (int(result.split()[-1]) if result else 0)


async def backfill_entity_slot_sort_missing_slots(
        conn, space_id: str, batch_size: int = None,
        timeout: float | None = None) -> dict:
    """Repair absent SLOTS, including for entities that already have rows.

    `issues/194`. `backfill_entity_slot_sort_batch` seeds on entities with NO
    rows at all (`NOT EXISTS ... WHERE e.entity_uuid = q.subject_uuid`), so an
    entity holding rows for slot type A while missing type B is never selected
    and the gap cannot heal. Without this, the slot-level alarm added alongside
    it would fire every cycle forever with nothing able to act on it — which is
    the state `entity_prop_sort` was in, and the reason fixing only the probe
    there would have produced a permanent, correct, unactionable error.

    Runs in three bounded steps:

      1. Absent slots. The `NOT EXISTS` probes the table's PRIMARY KEY
         `(slot_uuid, context_uuid)`, so it is one index probe per candidate and
         `LIMIT` stops it early. Only worth calling when
         `entity_slot_sort_row_shortfall` has already reported a REAL gap: with
         nothing missing this scans every slot-type quad to find none.
      2. Their entities, by climbing the EDGE table: slot -> frame, through
         any parent frames to `MAX_FRAME_DEPTH`, -> entity. That is the walk
         the derivation makes, run upward. `frame_slot` stores
         `(slot_uuid, entity_uuid)` directly and was used first, until a
         production check found that column NULL for every row on all three
         live spaces — see the note at the query.
      3. Re-derive those entities. `_ON_CONFLICT` makes it idempotent, so rows
         that already exist are simply rewritten.

    Returns `{slots, entities, rows, unattributed, orphaned}`. A slot the climb
    reaches no entity from is one of two things, and only one is a fault:

      `unattributed`  the QUADS hold an edge on its path that the edge table
                      lacks. The edge table is short; this cannot repair it,
                      and `resync_all_auxiliary_tables` is the remedy.
      `orphaned`      the edge table is complete along its path and no entity
                      owns it. Its absence is CORRECT — the derivation walks
                      down from entities and never reaches it. The edge
                      integrity check reports these as UNREACHABLE OBJECTS.

    Counting the second as the first is what made the maintenance job log an
    ERROR every cycle on five local spaces, for 93 slots that were all orphans
    (2026-10-24, `issues/277`).
    """
    n = int(batch_size or ESS_BACKFILL_BATCH)
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    # ONLY SLOTS THAT CAN HAVE A ROW (`issues/277`): absent AND carrying a value
    # this table sorts on. A slot with no value, or only an entity-slot value,
    # derives nothing here, so it can never be repaired — it used to fill the
    # batch anyway, and the ones under nested frames were reported every cycle
    # as "unattributed", an ERROR about rows that should not exist.
    rows = await conn.fetch(
        f"SELECT q.subject_uuid AS slot_uuid FROM {space_prefix(space_id)}_rdf_quad q "
        f" WHERE q.predicate_uuid = $1 "
        f"   AND NOT EXISTS (SELECT 1 FROM {t} e "
        f"                    WHERE e.slot_uuid = q.subject_uuid "
        f"                      AND e.context_uuid = q.context_uuid) "
        f"   AND EXISTS (SELECT 1 FROM {space_prefix(space_id)}_rdf_quad v "
        f"                WHERE v.subject_uuid = q.subject_uuid "
        f"                  AND v.predicate_uuid = ANY($2::uuid[])) "
        f" LIMIT {n}",
        _SLOT_TYPE, _SLOT_VALUE_PREDS, timeout=timeout)
    slots = [r["slot_uuid"] for r in rows]
    if not slots:
        return {"slots": 0, "entities": 0, "rows": 0, "unattributed": 0,
                "orphaned": 0}
    t_edge = f"{space_prefix(space_id)}_edge"

    # RESOLVED THROUGH THE EDGE TABLE, not `frame_slot.entity_uuid`.
    #
    # That column looked ideal — one indexed lookup for slot -> entity — and it
    # is NULL FOR EVERY ROW on all three live production spaces (`<space>`,
    # `lead_data`, `lead_prod`); only `wordnet_frames`, loaded later, has it
    # populated. A repair keyed on it finds nothing and reports every slot
    # `unattributed`, which is silent and total failure on exactly the spaces
    # that matter. Checked against production before this shipped.
    #
    # The edge table carries the same path and is the source the derivation
    # itself walks, so it cannot be less populated than the rows being
    # rebuilt: slot <- Edge_hasKGSlot <- frame (<- Edge_hasKGFrame <- frame)*
    # <- Edge_hasEntityKGFrame <- entity. The frame hops are bounded the way
    # `_select_rows` bounds them — its level-1 frame is depth 1 and it descends
    # while `depth < MAX_FRAME_DEPTH` — so this climbs to exactly the frames
    # the derivation can come down through. Bounded by the batch, so every hop
    # is an `idx_{space}_edge_dst_src` probe.
    #
    # It used to stop after ONE frame, so a valued slot under a child frame
    # was never repaired — the open item `issues/277` left.
    ents = await conn.fetch(f"""
        WITH RECURSIVE up AS (
            SELECT se.dest_node_uuid AS slot_uuid, se.source_node_uuid AS node,
                   se.context_uuid, 1 AS d
              FROM {t_edge} se
             WHERE se.dest_node_uuid = ANY($1) AND se.edge_type_uuid = $3
            UNION
            SELECT u.slot_uuid, ce.source_node_uuid, u.context_uuid, u.d + 1
              FROM up u
              JOIN {t_edge} ce
                ON ce.dest_node_uuid = u.node
               AND ce.context_uuid = u.context_uuid
               AND ce.edge_type_uuid = $4
             WHERE u.d < {MAX_FRAME_DEPTH}
        )
        SELECT DISTINCT u.slot_uuid, ef.source_node_uuid AS entity_uuid
          FROM up u
          JOIN {t_edge} ef
            ON ef.dest_node_uuid = u.node
           AND ef.context_uuid = u.context_uuid
           AND ef.edge_type_uuid = $2
    """, slots, _ENTITY_FRAME_EDGE, _SLOT_EDGE, _CHILD_FRAME_EDGE,
        timeout=timeout)
    seeds = list({r["entity_uuid"] for r in ents})
    reached = {r["slot_uuid"] for r in ents}
    unreached = [s for s in slots if s not in reached]

    # ORPHANED OR SHORT? Climb the same edges from each unreached slot, with no
    # type filter, and ask the QUADS whether any node on the way is the
    # destination of an edge the edge table does not hold. If none is, the
    # edge table is complete along the whole path and the slot has no owner:
    # its absence is correct. An edge of an unrelated type missing also counts
    # as short — it is, and the remedy is the same.
    unattributed = 0
    if unreached:
        unattributed = int(await conn.fetchval(f"""
            WITH RECURSIVE up AS (
                SELECT s AS slot_uuid, s AS node, 0 AS d
                  FROM unnest($1::uuid[]) s
                UNION
                SELECT u.slot_uuid, e.source_node_uuid, u.d + 1
                  FROM up u
                  JOIN {t_edge} e ON e.dest_node_uuid = u.node
                 WHERE u.d < {MAX_FRAME_DEPTH}
            )
            SELECT count(DISTINCT u.slot_uuid)
              FROM up u
             WHERE EXISTS (
                   SELECT 1
                     FROM {space_prefix(space_id)}_rdf_quad dq
                     JOIN {space_prefix(space_id)}_rdf_quad sq
                       ON sq.subject_uuid = dq.subject_uuid
                      AND sq.context_uuid = dq.context_uuid
                      AND sq.predicate_uuid = $3
                    WHERE dq.predicate_uuid = $2
                      AND dq.object_uuid = u.node
                      AND NOT EXISTS (
                          SELECT 1 FROM {t_edge} x
                           WHERE x.edge_uuid = dq.subject_uuid
                             AND x.context_uuid = dq.context_uuid))
        """, unreached, _u(f"{CORE}hasEdgeDestination"),
            _u(f"{CORE}hasEdgeSource"), timeout=timeout) or 0)
    orphaned = len(unreached) - unattributed
    if not seeds:
        return {"slots": len(slots), "entities": 0, "rows": 0,
                "unattributed": unattributed, "orphaned": orphaned}

    args = await _type_args(space_id)
    result = await conn.execute(
        f"INSERT INTO {t} ({_INSERT_COLS}) "
        f"{_select_rows(space_id, 'TRUE', seed_param=f'${len(args) + 1}')} "
        f"{_ON_CONFLICT}", *args, seeds, timeout=timeout)
    written = int(result.split()[-1]) if result else 0
    logger.info(
        "backfill_entity_slot_sort_missing_slots(%s): %d absent slots -> "
        "%d entities -> %d rows (%d unattributed, %d orphaned)",
        space_id, len(slots), len(seeds), written, unattributed, orphaned)
    return {"slots": len(slots), "entities": len(seeds), "rows": written,
            "unattributed": unattributed, "orphaned": orphaned}


async def entity_slot_sort_row_shortfall(conn, space_id: str,
                                          timeout: float | None = None) -> dict:
    """Is ANY row missing from this table — including a missing SLOT TYPE?

    `issues/194`. `entity_slot_sort_coverage` tests presence per ENTITY
    (`EXISTS ... WHERE e.entity_uuid = o.entity_uuid`), so an entity holding
    rows for slot type A while missing type B reads as fully covered, and a sort
    on B returns a short page with nothing reporting it. Its sibling
    `entity_prop_sort_coverage` had the identical flaw and was measured
    certifying a 60%-empty table as complete.

    This counts at the grain the table is keyed on. The primary key is
    `(slot_uuid, context_uuid)` — one row per slot per graph — so `count(*)` IS
    the number of covered slots and no DISTINCT is needed.

    CHEAP, which is the point. Measured on `sp_lead_synth_100k` (3,877,000 rows):

        quad side, count by predicate      3,388 buffers
        table side, count(*)               3,065 buffers
        the exact INTERSECT of the two    33,929,100 buffers

    So this is ~6.5k buffers where the precise question is ~34M, and it belongs
    on a maintenance loop where `issues/151` removed an O(graph) walk for costing
    216-303s and 54% of wall-clock.

    THE NUMBER IS AN UPPER BOUND ON THE GAP, not the gap. `shortfall` also counts
    slots that are legitimately absent: the derivation joins the slot's value as
    INNER, so a slot carrying a type but NO value derives nothing at all. On
    `<space>` that is 10 slots of 304,933 (0.003%) — real, and correctly
    excluded. Use `entity_slot_sort_valueless_slots` to resolve a nonzero
    shortfall into the two causes; it is the expensive form, so only run it when
    this says there is something to explain.
    """
    # ONE STATEMENT, so both counts see the same snapshot (`issues/277`, the
    # `issues/268` lesson). As two statements, writes landing between them
    # moved the difference: deletes made a phantom gap, and inserts could hide
    # a real one — which `fast_slot_filter` reads as "complete" and releases a
    # block on.
    row = await conn.fetchrow(
        f"SELECT (SELECT count(*) FROM {space_prefix(space_id)}_rdf_quad WHERE predicate_uuid = $1) "
        f"         AS quad_slots, "
        f"       (SELECT count(*) FROM {space_prefix(space_id)}_entity_slot_sort) AS table_rows",
        _SLOT_TYPE, timeout=timeout)
    quad_slots, table_rows = row["quad_slots"], row["table_rows"]
    return {"quad_slots": int(quad_slots or 0),
            "table_rows": int(table_rows or 0),
            "shortfall": max(0, int(quad_slots or 0) - int(table_rows or 0))}


async def entity_slot_sort_valueless_slots(conn, space_id: str,
                                           timeout: float | None = None) -> int:
    """Slots carrying a type but NO value — legitimately absent from the table.

    The expensive half of the pair above, and the reason that one is only an
    upper bound. Enumerates `SLOT_VALUE_URIS` rather than matching
    `LIKE '%SlotValue'`, for the reason stated where that tuple is defined: a
    name match would silently admit a future predicate and change what this
    number means.

    Only worth running when `entity_slot_sort_row_shortfall` reports a shortfall,
    because subtracting this from it gives the REAL gap.
    """
    return int(await conn.fetchval(
        f"SELECT count(*) FROM {space_prefix(space_id)}_rdf_quad q "
        f" WHERE q.predicate_uuid = $1 "
        f"   AND NOT EXISTS (SELECT 1 FROM {space_prefix(space_id)}_rdf_quad v "
        f"                    WHERE v.subject_uuid = q.subject_uuid "
        f"                      AND v.predicate_uuid = ANY($2))",
        _SLOT_TYPE, _SLOT_VALUE_PREDS, timeout=timeout) or 0)


# An entity slot's value: a URI naming an entity, in this space and graph or in
# another. Not one of SLOT_VALUE_URIS — this table does not sort on it, and
# `frame_slot.entity_uuid` is where it is derived — so an entity slot is
# CORRECTLY absent here, but it is not "valueless" (`issues/277`).
_ENTITY_SLOT_VALUE = _u(f"{HALEY}hasEntitySlotValue")


async def entity_slot_sort_gap(conn, space_id: str,
                               timeout: float | None = None) -> dict:
    """The real gap, with every count taken in ONE snapshot (`issues/277`).

    `shortfall` (quad slots minus table rows) splits into:

      * `no_value`      — a type and no value of any kind: derives nothing;
      * `entity_slots`  — an entity-slot value (`hasEntitySlotValue`) and no
                          value this table sorts on: derives nothing HERE;
      * `real`          — what remains, slots that should have a row and do not.

    One statement, so the counts cannot drift apart. As separate statements
    during a mass delete on production (2026-10-17, ~60 entity-graph deletes a
    minute) they did: shortfall 3,368 against valueless 3,339 claimed a 29-slot
    gap, where one snapshot showed shortfall = valueless = 3,339 and a gap of 0.

    "Has a value" is the presence of the value quad only. It never asks whether
    an entity slot's target exists in this space or graph: it may name an entity
    in another, and that is a value all the same.

    The expensive count; run it only when the cheap
    `entity_slot_sort_row_shortfall` reports something to explain.

    Set-based, not one probe per slot (`issues/380`). The correlated form, two
    `EXISTS (... v.subject_uuid = q.subject_uuid ...)` per slot-type quad, is
    about 1.7M random index probes on a 14.4M-quad space (858k slots). From a
    cold cache that took 83 s through `quad_subj`, and 85 s when it was
    index-only through the pkey: the probing is the cost, whatever it probes.
    Here each side is one index-only range read of `quad_ps` (predicate,
    subject), and the three are joined: 1.7 s cold, 1.1 s warm, same counts.
    `hv` and `he` are DISTINCT so a subject with several value quads still joins
    once; `s` is not, because the count is per slot-type QUAD, as before.
    """
    t = f"{space_prefix(space_id)}_rdf_quad"
    row = await conn.fetchrow(
        f"""
        WITH s  AS (SELECT subject_uuid FROM {t} WHERE predicate_uuid = $1),
             hv AS (SELECT DISTINCT subject_uuid FROM {t}
                     WHERE predicate_uuid = ANY($2::uuid[])),
             he AS (SELECT DISTINCT subject_uuid FROM {t} WHERE predicate_uuid = $3),
             slots AS (
            SELECT s.subject_uuid,
                   hv.subject_uuid IS NOT NULL AS has_value,
                   he.subject_uuid IS NOT NULL AS has_entity
              FROM s
              LEFT JOIN hv ON hv.subject_uuid = s.subject_uuid
              LEFT JOIN he ON he.subject_uuid = s.subject_uuid)
        SELECT count(*) AS quad_slots,
               count(*) FILTER (WHERE NOT has_value AND NOT has_entity) AS no_value,
               count(*) FILTER (WHERE NOT has_value AND has_entity) AS entity_slots,
               (SELECT count(*) FROM {space_prefix(space_id)}_entity_slot_sort) AS table_rows
          FROM slots
        """, _SLOT_TYPE, _SLOT_VALUE_PREDS, _ENTITY_SLOT_VALUE, timeout=timeout)
    quad_slots, table_rows = int(row["quad_slots"] or 0), int(row["table_rows"] or 0)
    no_value, entity_slots = int(row["no_value"] or 0), int(row["entity_slots"] or 0)
    shortfall = max(0, quad_slots - table_rows)
    return {"quad_slots": quad_slots, "table_rows": table_rows,
            "shortfall": shortfall, "no_value": no_value,
            "entity_slots": entity_slots,
            "real": max(0, shortfall - no_value - entity_slots)}


async def entity_slot_sort_coverage(conn, space_id: str, limit: int = 5,
                                    timeout: float | None = None) -> list[dict]:
    """Entities IN the table against entities OF THAT TYPE in the quads.

    `entity_slot_sort_drift` cannot see this, and the reason is structural: it
    compares the table against `_select_rows`, which is the same walk that
    POPULATED the table. When the walk is the thing at fault the two agree
    perfectly and it reports converged — a probe that can only confirm its own
    input. That is exactly `issues/141`'s defect on the stats side ("samples the
    end that cannot be wrong"), and it hid this one just as long.

    Measured on production 2026-09-03, `issues/149`:

        entity type          in table   of type    coverage
        NurtureAction             809    76,996       1.05%

    while the drift probe was satisfied. The listing for that type therefore has
    no fast path and does a full frame-walk, measured at 22.7s.

    This counts from the QUADS, which no derived table can influence, so it is
    independent of the walk in the way the drift probe is not. Returns the worst
    `limit` types by absolute shortfall, each with `in_table`, `of_type` and
    `ratio`, so a caller can act on the biggest gap first. Empty when every type
    is fully covered.
    """
    # PRESENCE IS TESTED BY entity_uuid, NOT by the table's own type column.
    #
    # The first version grouped `{space}_entity_slot_sort` by its
    # `entity_type_uuid` and joined that against the type from the quads. When
    # the two disagree the join misses and the probe reports a false shortfall.
    # Measured on production 2026-09-03: it claimed 1,188 of 77,369 entities
    # (1.54%) while all 77,468 were present — the table holds only 5 distinct
    # type uuids across 80,102 entities, so the join key was wrong for almost
    # everything.
    #
    # That is the exact defect this probe exists to avoid (`issues/149`): a
    # check that trusts the derived table's own account of itself. Routing the
    # DENOMINATOR through the quads was right; routing the NUMERATOR through the
    # table's type column put the dependency straight back.
    # NO PARAMETERS (`issues/309`): every value here is a fixed constant, and as
    # `$1`-`$4` they let PostgreSQL switch this prepared statement to a generic
    # plan, which on the largest production space took 51.0 s and 3,299,947
    # buffers against the custom plan's 3.2 s (production: mean 3.5 s, max
    # 310 s over 41,430 calls). With none, the generic plan IS the custom one.
    entity_type = ENTITY_TYPE_URI.replace("'", "''")
    rows = await conn.fetch(f"""
        WITH of_type AS (
            SELECT DISTINCT q.object_uuid AS ty, q.subject_uuid AS entity_uuid
              FROM {space_prefix(space_id)}_rdf_quad q
              JOIN {space_prefix(space_id)}_term p ON p.term_uuid = q.predicate_uuid
               AND p.term_text = '{entity_type}'
             -- AN ENTITY OWNING NO FRAMES HAS NO ROWS BY CONSTRUCTION, so
             -- counting it here asks the table for something it can never hold.
             -- Production, 2026-09-08: one such entity (5 quads, no frames) held
             -- its type at 0/1 forever. That took a per-type block, the backfill
             -- correctly produced nothing, coverage stayed 0/1, and the block was
             -- re-taken every cycle -- observed churning every 30-50 s with no
             -- path to convergence.
             --
             -- ONLY "owns no frames at all" is excluded. An entity whose frames
             -- yield no valued slots stays in the denominator: excluding it would
             -- need the walk, and a one-level approximation would drop entities
             -- whose slots hang off CHILD frames -- blinding the probe, which is
             -- a far worse failure than the false shortfall being fixed.
             --
             -- Tested through the QUADS that make up an `Edge_hasEntityKGFrame`
             -- -- not through `{space_prefix(space_id)}_edge`, and not through the table being
             -- checked. Independence is the point of this probe (`issues/149`),
             -- and `entity_slot_sort` is itself derived from `edge`, so routing
             -- this through `edge` would let one incomplete table excuse another.
             --
             -- CORRELATED rather than a materialised set of every frame-owning
             -- entity: measured on production (46.9M quads), correlated costs
             -- 984 ms against 2,234 ms for the CTE form, because it probes only
             -- the 82k typed entities instead of building the whole set.
             AND EXISTS (
                SELECT 1 FROM {space_prefix(space_id)}_rdf_quad src
                  JOIN {space_prefix(space_id)}_rdf_quad vt
                    ON vt.subject_uuid = src.subject_uuid
                   AND vt.context_uuid = src.context_uuid
                   AND vt.predicate_uuid = '{_VITALTYPE_UUID}'::uuid
                   AND vt.object_uuid = '{_ENTITY_FRAME_EDGE}'::uuid
                 WHERE src.predicate_uuid = '{_EDGE_SOURCE_UUID}'::uuid
                   AND src.object_uuid = q.subject_uuid))
        SELECT t.term_text AS entity_type,
               o.ty        AS entity_type_uuid,
               count(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM {space_prefix(space_id)}_entity_slot_sort e
                    WHERE e.entity_uuid = o.entity_uuid)) AS in_table,
               count(*) AS of_type
          FROM of_type o
          JOIN {space_prefix(space_id)}_term t ON t.term_uuid = o.ty
         GROUP BY 1, 2
        HAVING count(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM {space_prefix(space_id)}_entity_slot_sort e
                    WHERE e.entity_uuid = o.entity_uuid)) < count(*)
         ORDER BY (count(*) - count(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM {space_prefix(space_id)}_entity_slot_sort e
                    WHERE e.entity_uuid = o.entity_uuid))) DESC
         LIMIT {int(limit)}
    """, timeout=timeout)
    return [
        {"entity_type": r["entity_type"],
         # The UUID, so a caller can act on the gap without re-resolving the
         # term. `backfill_entity_slot_sort_batch` seeds on it (`issues/151`).
         "entity_type_uuid": r["entity_type_uuid"],
         "in_table": int(r["in_table"]),
         "of_type": int(r["of_type"]),
         "ratio": (int(r["in_table"]) / int(r["of_type"])) if r["of_type"] else 1.0}
        for r in rows
    ]


async def entity_slot_sort_drift(conn, space_id: str,
                                 timeout: float | None = None
                                 ) -> tuple[int, int]:
    """`(expected, actual)` row counts — the order `frame_entity_drift` uses,
    so `_run_*_integrity` reads `drift = expected - actual` for both.

    Counts the derivation rather than sampling it. A cheaper probe would have to
    assume which direction drift takes, and both have been seen: `041` left
    tables EMPTY, while a delete path that does not clean up leaves them TOO
    FULL.

    WHAT THIS CANNOT SEE: a row whose key is intact but whose VALUE is stale —
    the count is identical, so no count-based probe can detect it. That is the
    failure mode `sync_frame_entity_before_delete` documents having shipped, and
    it is prevented at the write path by deleting before re-deriving rather than
    detected here. The backfill cannot repair it either: `backfill` only ADDS.
    A space suspected of it needs `resync_entity_slot_sort`.

    WHAT THIS ALSO CANNOT SEE, and it is worse: this compares the table against
    the SAME walk that populated it. If the walk itself is incomplete the two
    agree and it reports converged, however empty the table is relative to the
    data. Measured on production 2026-09-03: 809 entities in the table against
    76,996 of that type, with this probe satisfied (`issues/149`). Use
    `entity_slot_sort_coverage`, which counts from the quads and so cannot be
    confirmed by its own input.

    **NOT ON THE MAINTENANCE LOOP.** `issues/151` S2 took this off the repair
    path — coverage answers the same question in ~1.4s on a 46.9M-quad space
    (130ms before its denominator was corrected on 2026-09-08), against 73s mean
    for this walk. The recommendation there
    was to keep this ADVISORY at a daily cadence so a ROW-LEVEL regression stays
    visible (coverage counts ENTITIES; this counts SLOT ROWS). **That advisory
    caller is not written.** Until it is, this has no caller at all and the
    row-level signal is simply absent.
    """
    # `timeout` is asyncpg's CLIENT-side bound, and it is not optional here.
    #
    # The pool is built with `command_timeout=60`. That fires in the client,
    # independently of the server, so raising `statement_timeout` with SET --
    # which is what `maintenance_job.probe_timeouts` does -- cannot help: the
    # driver abandons the call at 60s regardless and raises a bare
    # `TimeoutError`. Measured on production 2026-09-03, this probe takes
    # **97-133s** on a 45M-quad space, so it had NEVER completed there, and the
    # backfill it gates had never run (`issues/149`). The table sat at 812
    # entities against 79,630 the walk actually yields.
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    actual = await conn.fetchval(f"SELECT count(*) FROM {t}", timeout=timeout)
    args = await _type_args(space_id)
    expected = await conn.fetchval(
        f"SELECT count(*) FROM (SELECT DISTINCT slot_uuid, context_uuid FROM ("
        f"{_select_rows(space_id, 'TRUE')}) s) d", *args, timeout=timeout)
    return int(expected or 0), int(actual or 0)


async def entity_slot_sort_all_types(conn, space_id: str,
                                     timeout: float | None = None) -> list[dict]:
    """Coverage for EVERY entity type, complete ones included.

    `entity_slot_sort_coverage` answers "where is the worst gap" and carries
    `HAVING in_table < of_type`, so it is empty exactly when everything is
    covered. That makes it useless for the opposite question — "is this type
    safe to serve a FILTER from" — which needs a positive statement of
    completeness, not the absence of a complaint (`issues/161`).

    Same shape and the same deliberate choice about the numerator: presence is
    tested by `entity_uuid`, never by the table's own `entity_type_uuid`, so the
    probe cannot be fooled by a derived column disagreeing with the quads. That
    mistake measured 1.54% against a true 100% (`issues/149`).

    No LIMIT: a caller recording markers needs all of them, and the row count is
    the number of distinct entity types in the space, which is small.
    """
    rows = await conn.fetch(f"""
        WITH of_type AS (
            SELECT DISTINCT q.object_uuid AS ty, q.subject_uuid AS entity_uuid
              FROM {space_prefix(space_id)}_rdf_quad q
              JOIN {space_prefix(space_id)}_term p ON p.term_uuid = q.predicate_uuid
               AND p.term_text = $1)
        SELECT t.term_text AS entity_type,
               o.ty        AS entity_type_uuid,
               count(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM {space_prefix(space_id)}_entity_slot_sort e
                    WHERE e.entity_uuid = o.entity_uuid)) AS in_table,
               count(*) AS of_type
          FROM of_type o
          JOIN {space_prefix(space_id)}_term t ON t.term_uuid = o.ty
         GROUP BY 1, 2
    """, ENTITY_TYPE_URI, timeout=timeout)
    return [
        {"entity_type": r["entity_type"],
         "entity_type_uuid": r["entity_type_uuid"],
         "in_table": int(r["in_table"]),
         "of_type": int(r["of_type"])}
        for r in rows
    ]


async def rebuild_entity_slot_sort_batched(
        conn, space_id: str, batch_size: int = None,
        max_batches_per_type: int = 100_000) -> int:
    """Rebuild the slot-sort table in BOUNDED batches. For bulk loads.

    Same result as `resync_entity_slot_sort`, reached without holding the
    table exclusively or materialising the whole walk at once.

    WHY THIS EXISTS RATHER THAN THE ONE-SHOT RESYNC

    `resync_entity_slot_sort` is `TRUNCATE` + one `INSERT ... WITH RECURSIVE`
    over the entire graph, inside one transaction. Three consequences, all of
    which the import path was paying:

      * it holds ACCESS EXCLUSIVE on the table for the whole run, so every
        reader blocks — and a blocked reader makes later readers queue behind
        IT;
      * the recursive walk is materialised in one backend's private memory,
        which grows with the graph rather than with any batch;
      * a failure anywhere loses all of it.

    Measured 2026-09-21 on a 48.1M-quad space (84,291 entity graphs, 3.4M
    edges): the one-shot form ran **43 minutes without inserting a single
    row**, CPU-bound with no buffer reads — still expanding the CTE — and the
    backend was killed with the host out of memory and swap. That is ~10x the
    216-303s `issues/150` measured for the full walk, and it never completed.

    `backfill_entity_slot_sort_batch` already solved this for the maintenance
    loop (`issues/151`) and is sized at 100 -> 53ms, 500 -> 30ms, 2000 ->
    151ms. It was simply never wired into import. This walks every entity type
    with it.

    TRUNCATE FIRST, then batch. The batch primitive seeds on entities with NO
    rows, so it adds what is missing and would otherwise leave stale rows from
    a previous load behind. The TRUNCATE is its own transaction and returns
    immediately; the exclusive lock is not held across the walk.

    Returns total rows inserted.
    """
    t = f"{space_prefix(space_id)}_entity_slot_sort"
    await conn.execute(f"TRUNCATE {t}")

    types = await entity_slot_sort_all_types(conn, space_id)
    n = int(batch_size or ESS_BACKFILL_BATCH)
    total = 0

    for row in types:
        type_uuid = row["entity_type_uuid"]
        for _ in range(max_batches_per_type):
            selected, inserted = await backfill_entity_slot_sort_batch(
                conn, space_id, type_uuid, batch_size=n)
            total += inserted
            # The termination contract is the batch function's own, and both
            # halves matter: `selected == 0` means this type is done, and
            # `inserted == 0` with entities still selected means those entities
            # derive nothing (no frames, or slots with no values). Treating the
            # second as "keep going" spins on the same batch forever.
            if selected == 0 or inserted == 0:
                break
        else:
            logger.warning(
                "rebuild_entity_slot_sort_batched(%s): type %s hit the batch "
                "ceiling (%d x %d); stopping this type rather than looping",
                space_id, row.get("entity_type"), max_batches_per_type, n)

    logger.info("rebuild_entity_slot_sort_batched(%s): %d rows across %d types",
                space_id, total, len(types))
    return total
