"""Give existing frames an explicit `hasKGFormType`.

`planning_kg_model/kg_model_plan.md` §3.5. The frame create paths stamp a
form type (§3.2); frames written before that carry none. Entities are not
touched: the server gives them no form type (no ontology value fits). This module classifies and writes it. The operator command
is `scripts/backfill_kg_form_types.py`.

WHAT IT WRITES, ONLY WHERE NOTHING IS SET. `hasKGFormType` is single-valued and
a client may have set `KGFormType_DYNAMIC` / `KGFormType_STRUCTURED`, so a
subject that already has ANY form type is never touched, and the INSERT re-checks
that in the same statement, so a value a client writes mid-run is kept too.

  * KGFrame -> Aspect if the frame is the DESTINATION of an
    `Edge_hasEntityKGFrame` or `Edge_hasKGFrame` in its own graph, else
    Assertion.

CLASSIFIED BY STRUCTURE, NOT BY THE READ-SIDE PROXY. A frame with no form type
is listed by `kgframes_endpoint` (and `frame_prop_sort`) as an Assertion when it
has no `hasFrameGraphURI` and an Aspect when it has one. That is a stand-in for
"enclosed by an entity or a parent frame", and the two disagree: on the test
stack `sp_lead_dup` lists 5,500 Assertions of which 4,500 have a parent frame.
Writing the explicit value moves those frames to the tab the model says they
belong in, and the survey counts exactly how many move (`changed`) before
anything is written.

EDGES COME FROM THE QUADS, never the `{space}_edge` table, which has been found
incomplete on an install (an edge table ~25% short). An edge is a subject with
`vitaltype` in the two edge classes and a `hasEdgeDestination`.

DERIVED TABLES. A form type is a URI, so no FTS or vector text changes and the
index sync queue is suppressed. `hasKGFormType` IS indexed by `frame_prop_sort`
(which also resolves it into `form_type_uuid`), so every batch re-derives its
frames with the sync function every write path uses, in the same transaction. The edge, frame-slot and entity-slot tables do not read
it. `rdf_stats` is recomputed by the maintenance job from the quads.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from vitalgraph.model.kg_form_types import (
    FORM_TYPE_PROPERTY_URI, KGFORMTYPE_ASPECT, KGFORMTYPE_ASSERTION,
    frame_form_type, frame_read_default,
)
from .space_names import space_prefix

logger = logging.getLogger(__name__)

HALEY = "http://vital.ai/ontology/haley-ai-kg#"
CORE = "http://vital.ai/ontology/vital-core#"

VITALTYPE_URI = f"{CORE}vitaltype"
EDGE_DEST_URI = f"{CORE}hasEdgeDestination"
FRAME_GRAPH_URI = f"{HALEY}hasFrameGraphURI"
KGFRAME_URI = f"{HALEY}KGFrame"
ENCLOSING_EDGE_URIS = (f"{HALEY}Edge_hasEntityKGFrame", f"{HALEY}Edge_hasKGFrame")

#: The channel `vitalgraphapp_impl` listens on to drop cached entity graphs
#: (`signal_manager.CHANNEL_ENTITY_GRAPH`). Named here rather than imported so
#: an operator script does not import the signal stack.
ENTITY_GRAPH_CHANNEL = "vitalgraph_entity_graph"

DEFAULT_BATCH_SIZE = 5000


_VITALGRAPH_NS = uuid.UUID('6ba7b810-9dad-11d1-80b4-00c04fd430c8')


def term_uuid(uri: str) -> uuid.UUID:
    """A URI's term uuid, by the write path's rule (`_generate_term_uuid` with
    type 'U'), spelled out as the property-sort modules do so an operator
    script need not import the space implementation. A unit test pins the two
    together."""
    return uuid.uuid5(_VITALGRAPH_NS, f"{uri}\x00U")


@dataclass
class SpacePlan:
    """What the survey found in one space."""
    space_id: str
    frames: Dict[uuid.UUID, List[uuid.UUID]] = field(default_factory=dict)
    frames_with_form_type: int = 0

    @property
    def n_frames(self) -> int:
        return sum(len(v) for v in self.frames.values())


@dataclass
class FrameCounts:
    """Frames classified, and how many move tab against the read default."""
    aspect: int = 0
    assertion: int = 0
    changed: int = 0

    def add(self, other: "FrameCounts") -> None:
        self.aspect += other.aspect
        self.assertion += other.assertion
        self.changed += other.changed


def tally_frames(rows: Sequence[Tuple[bool, bool]]) -> FrameCounts:
    """`(enclosed, has_frame_graph_uri)` per frame -> counts.

    `changed` = the structural form type differs from what the listings show
    for the same frame while it has none.
    """
    c = FrameCounts()
    for enclosed, has_fg in rows:
        ft = frame_form_type(bool(enclosed))
        if ft == KGFORMTYPE_ASPECT:
            c.aspect += 1
        else:
            c.assertion += 1
        if ft != frame_read_default(bool(has_fg)):
            c.changed += 1
    return c


def batches(items: Sequence, size: int):
    for i in range(0, len(items), size):
        yield list(items[i:i + size])


async def _table_exists(conn, table: str) -> bool:
    return await conn.fetchval("SELECT to_regclass($1)", table) is not None


_CANDIDATES_SQL = """
    SELECT DISTINCT f.context_uuid, f.subject_uuid
      FROM {quad} f
     WHERE f.predicate_uuid = $1 AND f.object_uuid = ANY($2::uuid[])
       AND NOT EXISTS (SELECT 1 FROM {quad} x
                        WHERE x.predicate_uuid = $3
                          AND x.subject_uuid = f.subject_uuid
                          AND x.context_uuid = f.context_uuid)
"""

_ALREADY_SET_SQL = """
    SELECT count(*) FROM (
        SELECT DISTINCT f.context_uuid, f.subject_uuid
          FROM {quad} f
         WHERE f.predicate_uuid = $1 AND f.object_uuid = ANY($2::uuid[])
           AND EXISTS (SELECT 1 FROM {quad} x
                        WHERE x.predicate_uuid = $3
                          AND x.subject_uuid = f.subject_uuid
                          AND x.context_uuid = f.context_uuid)) s
"""


async def survey_space(conn, space_id: str) -> Optional[SpacePlan]:
    """Subjects with no form type, grouped by graph. None if not a KG space."""
    quad = f"{space_prefix(space_id)}_rdf_quad"
    if not await _table_exists(conn, quad):
        return None
    vt, ft = term_uuid(VITALTYPE_URI), term_uuid(FORM_TYPE_PROPERTY_URI)
    plan = SpacePlan(space_id)
    for classes, target, attr in (
            ([term_uuid(KGFRAME_URI)], plan.frames, "frames_with_form_type"),):
        for r in await conn.fetch(_CANDIDATES_SQL.format(quad=quad), vt, classes, ft):
            target.setdefault(r["context_uuid"], []).append(r["subject_uuid"])
        setattr(plan, attr, int(await conn.fetchval(
            _ALREADY_SET_SQL.format(quad=quad), vt, classes, ft) or 0))
    for v in plan.frames.values():
        v.sort()
    return plan


_CLASSIFY_FRAMES_SQL = """
    SELECT s.subject_uuid,
           EXISTS (SELECT 1 FROM {quad} d
                     JOIN {quad} et
                       ON et.subject_uuid = d.subject_uuid
                      AND et.context_uuid = d.context_uuid
                      AND et.predicate_uuid = $3
                      AND et.object_uuid = ANY($4::uuid[])
                    WHERE d.predicate_uuid = $2
                      AND d.object_uuid = s.subject_uuid
                      AND d.context_uuid = $1) AS enclosed,
           EXISTS (SELECT 1 FROM {quad} g
                    WHERE g.predicate_uuid = $5
                      AND g.subject_uuid = s.subject_uuid
                      AND g.context_uuid = $1) AS has_fg
      FROM unnest($6::uuid[]) AS s(subject_uuid)
"""


async def classify_frames(conn, space_id: str, context_uuid: uuid.UUID,
                          frame_uuids: List[uuid.UUID]) -> List[Tuple[uuid.UUID, bool, bool]]:
    """`(frame, enclosed, has_frame_graph_uri)` for each frame in one graph."""
    quad = f"{space_prefix(space_id)}_rdf_quad"
    rows = await conn.fetch(
        _CLASSIFY_FRAMES_SQL.format(quad=quad),
        context_uuid, term_uuid(EDGE_DEST_URI), term_uuid(VITALTYPE_URI),
        [term_uuid(u) for u in ENCLOSING_EDGE_URIS],
        term_uuid(FRAME_GRAPH_URI), frame_uuids)
    return [(r["subject_uuid"], bool(r["enclosed"]), bool(r["has_fg"])) for r in rows]


async def ensure_terms(conn, space_id: str) -> None:
    """The predicate and the three values, as the write path would store them."""
    rows = sorted((term_uuid(u), u) for u in (
        FORM_TYPE_PROPERTY_URI, KGFORMTYPE_ASSERTION,
        KGFORMTYPE_ASPECT))
    await conn.executemany(
        f"INSERT INTO {space_prefix(space_id)}_term "
        f"(term_uuid, term_text, term_type, lang, datatype_id) "
        f"VALUES ($1, $2, 'U', NULL, NULL) ON CONFLICT DO NOTHING", rows)


_INSERT_SQL = """
    INSERT INTO {quad} (subject_uuid, predicate_uuid, object_uuid, context_uuid)
    SELECT v.s, $1, v.o, $2
      FROM unnest($3::uuid[], $4::uuid[]) AS v(s, o)
     WHERE NOT EXISTS (SELECT 1 FROM {quad} x
                        WHERE x.predicate_uuid = $1
                          AND x.subject_uuid = v.s
                          AND x.context_uuid = $2)
    ON CONFLICT DO NOTHING
"""


async def write_batch(conn, space_id: str, context_uuid: uuid.UUID,
                      pairs: List[Tuple[uuid.UUID, str]]) -> int:
    """Write `(subject, form type uri)` in one graph, then re-derive the
    property-sort rows for those subjects. The caller owns the transaction."""
    from vitalgraph.vectorization.index_sync_trigger import suppress
    await suppress(conn)
    quad = f"{space_prefix(space_id)}_rdf_quad"
    subjects = [s for s, _ in pairs]
    result = await conn.execute(
        _INSERT_SQL.format(quad=quad), term_uuid(FORM_TYPE_PROPERTY_URI),
        context_uuid, subjects, [term_uuid(o) for _, o in pairs])
    written = int(result.split()[-1]) if result else 0
    from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
    await sync_frame_prop_sort_after_change(conn, space_id, subjects, context_uuid)
    return written


async def notify_graph_changed(conn, space_id: str, context_uuid: uuid.UUID) -> None:
    """Tell running servers to drop their cached entity graphs for this graph.

    The same payload `signal_manager.notify_entity_graph_changed` sends with an
    empty entity URI, which `vitalgraphapp_impl` reads as "the whole graph".
    """
    graph_id = await conn.fetchval(
        f"SELECT term_text FROM {space_prefix(space_id)}_term WHERE term_uuid = $1",
        context_uuid)
    if not graph_id:
        return
    await conn.execute("SELECT pg_notify($1, $2)", ENTITY_GRAPH_CHANNEL, json.dumps({
        "type": "updated", "space_id": space_id, "graph_id": graph_id,
        "entity_uri": "", "timestamp": "backfill_kg_form_types"}))


async def backfill_space(conn, plan: SpacePlan, *, apply: bool,
                         batch_size: int = DEFAULT_BATCH_SIZE) -> dict:
    """Classify (always) and write (with `apply`) one space's subjects.

    One transaction per batch, so a long space neither holds locks for its
    whole run nor loses finished batches to an interruption, and a rerun picks
    up exactly what is still unset.
    """
    sid = plan.space_id
    counts = FrameCounts()
    written_frames = 0
    if apply and plan.frames:
        async with conn.transaction():
            await ensure_terms(conn, sid)
    for ctx, frames in plan.frames.items():
        for chunk in batches(frames, batch_size):
            rows = await classify_frames(conn, sid, ctx, chunk)
            counts.add(tally_frames([(e, g) for _, e, g in rows]))
            if apply:
                async with conn.transaction():
                    written_frames += await write_batch(
                        conn, sid, ctx, [(s, frame_form_type(e)) for s, e, _ in rows])
    if apply:
        for ctx in plan.frames:
            await notify_graph_changed(conn, sid, ctx)
    return {"space": sid, "frames": plan.n_frames,
            "aspect": counts.aspect, "assertion": counts.assertion,
            "changed": counts.changed,
            "frames_already_set": plan.frames_with_form_type,
            "written_frames": written_frames}
