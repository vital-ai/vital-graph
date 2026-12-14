"""A KG type's documentation in its search text (kgtypes_as_graph_objects V3).

A type's documentation is a `KGDocument` linked from the type by an
`Edge_hasKGEdge` (`/kgtypes/documentation` writes it so; `/objects` may too).
A `kgtype` search mapping that lists `hasKGDocumentContent` among its include
properties gets that content in the type's search text, at the mapping's
ordinal, as if it were a property of the type. A type never has
`hasKGDocumentContent` itself, so there is no ambiguity. Mappings that do not
list it are unaffected.

Keeping it current needs a cross-subject dependency: editing the document
changes no quad of the type. The index-sync worker therefore adds, to every
batch, the types documented by the documents and edges in it
(`documented_types`), when the space indexes documentation at all.
"""
from __future__ import annotations

import functools
import logging
import time
import uuid
from typing import Dict, Iterable, List, Optional, Set, Tuple

from vitalgraph.db.sparql_sql.space_names import space_prefix

logger = logging.getLogger(__name__)

VC = "http://vital.ai/ontology/vital-core#"
KG = "http://vital.ai/ontology/haley-ai-kg#"
DOC_CONTENT = KG + "hasKGDocumentContent"
DOC_EDGE = KG + "Edge_hasKGEdge"
KG_DOCUMENT = KG + "KGDocument"
_VITALTYPE = VC + "vitaltype"
_SRC = VC + "hasEdgeSource"
_DST = VC + "hasEdgeDestination"


def _u(uri: str) -> uuid.UUID:
    from .auto_sync import _generate_term_uuid
    return _generate_term_uuid(uri)


def wants_documentation(rule) -> bool:
    """The resolved mapping rule includes the linked documentation."""
    return bool(rule) and DOC_CONTENT in (getattr(rule, "include_uris", None) or ())


# The documentation of each subject: content of KGDocuments linked from it by an
# Edge_hasKGEdge, in the same graph, in document order. Types are literals, not
# parameters (`issues/309`); only the graph and the subjects vary.
_CONTENT_TEMPLATE = """
SELECT es.object_uuid AS subject_uuid, t.term_text AS content
FROM {quad} es
JOIN {quad} et ON et.subject_uuid = es.subject_uuid AND et.context_uuid = $1
              AND et.predicate_uuid = '{vt}'::uuid AND et.object_uuid = '{edge}'::uuid
JOIN {quad} ed ON ed.subject_uuid = es.subject_uuid AND ed.context_uuid = $1
              AND ed.predicate_uuid = '{dst}'::uuid
JOIN {quad} dt ON dt.subject_uuid = ed.object_uuid AND dt.context_uuid = $1
              AND dt.predicate_uuid = '{vt}'::uuid AND dt.object_uuid = '{doc}'::uuid
JOIN {quad} dc ON dc.subject_uuid = ed.object_uuid AND dc.context_uuid = $1
              AND dc.predicate_uuid = '{content}'::uuid
JOIN {term} t ON t.term_uuid = dc.object_uuid
WHERE es.context_uuid = $1 AND es.predicate_uuid = '{src}'::uuid
  AND es.object_uuid = ANY($2::uuid[])
ORDER BY es.object_uuid, ed.object_uuid
"""


@functools.lru_cache(maxsize=None)
def _content_sql(quad: str, term: str) -> str:
    return _CONTENT_TEMPLATE.format(
        quad=quad, term=term, vt=_u(_VITALTYPE), edge=_u(DOC_EDGE), dst=_u(_DST),
        doc=_u(KG_DOCUMENT), content=_u(DOC_CONTENT), src=_u(_SRC))


async def add_linked_documentation(conn, space_id: str, props_by_subject: Dict,
                                   subject_uuids: Iterable, context_uuid) -> None:
    """Append `(hasKGDocumentContent, content)` to each subject's literal
    properties for its linked documents. Mutates `props_by_subject`, whose keys
    are the subjects' uuids (as `fetch_literal_properties_batch` returns them)."""
    subjects = list(dict.fromkeys(subject_uuids))
    if not subjects:
        return
    p = space_prefix(space_id)
    rows = await conn.fetch(_content_sql(f"{p}_rdf_quad", f"{p}_term"), context_uuid, subjects)
    keyed = {str(k): k for k in props_by_subject}
    for r in rows:
        key = keyed.get(str(r["subject_uuid"]), r["subject_uuid"])
        props_by_subject.setdefault(key, []).append((DOC_CONTENT, r["content"]))


# The KG types documented by these subjects: the source of an Edge_hasKGEdge
# among them, or of one whose destination is among them (a document). Sources
# are kept only if they are KG types. `{types}` is the KGType class list.
_DOCUMENTED_TEMPLATE = """
WITH e AS (
  SELECT q.subject_uuid AS edge FROM {quad} q
  WHERE q.context_uuid = $1 AND q.subject_uuid = ANY($2::uuid[])
    AND q.predicate_uuid = '{vt}'::uuid AND q.object_uuid = '{edge}'::uuid
  UNION
  SELECT qd.subject_uuid FROM {quad} qd
  JOIN {quad} qt ON qt.subject_uuid = qd.subject_uuid AND qt.context_uuid = $1
                AND qt.predicate_uuid = '{vt}'::uuid AND qt.object_uuid = '{edge}'::uuid
  WHERE qd.context_uuid = $1 AND qd.predicate_uuid = '{dst}'::uuid
    AND qd.object_uuid = ANY($2::uuid[])
)
SELECT DISTINCT s.object_uuid AS type_uuid FROM e
JOIN {quad} s ON s.subject_uuid = e.edge AND s.context_uuid = $1
             AND s.predicate_uuid = '{src}'::uuid
JOIN {quad} k ON k.subject_uuid = s.object_uuid AND k.context_uuid = $1
             AND k.predicate_uuid = '{vt}'::uuid AND k.object_uuid IN ({types})
"""


@functools.lru_cache(maxsize=None)
def _documented_sql(quad: str) -> str:
    from .vector_populator import _resolve_vitaltype_filter
    classes = _resolve_vitaltype_filter("kgtype") or [KG + "KGEntityType", KG + "KGFrameType",
                                                      KG + "KGSlotType", KG + "KGRelationType"]
    return _DOCUMENTED_TEMPLATE.format(
        quad=quad, vt=_u(_VITALTYPE), edge=_u(DOC_EDGE), dst=_u(_DST), src=_u(_SRC),
        types=", ".join(f"'{_u(c)}'::uuid" for c in classes))


async def documented_types(conn, space_id: str, context_uuid,
                           subject_uuids: List[uuid.UUID]) -> Set[uuid.UUID]:
    """KG types whose documentation these subjects (documents, edges) are."""
    if not subject_uuids or not await indexes_documentation(conn, space_id):
        return set()
    quad = f"{space_prefix(space_id)}_rdf_quad"
    async with conn.transaction():
        await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
        rows = await conn.fetch(_documented_sql(quad), context_uuid, list(subject_uuids))
    return {r["type_uuid"] for r in rows}


# Per-process cache: whether a space has any kgtype mapping including the
# documentation. Short-lived, like `index_sync_trigger.installed_cached`: a stale
# False delays a re-derive by at most this long after documentation is switched on
# (the switch itself re-queues every type).
_CACHE: Dict[str, Tuple[bool, float]] = {}
_CACHE_SECONDS = 30.0


async def indexes_documentation(conn, space_id: str) -> bool:
    hit = _CACHE.get(space_id)
    now = time.monotonic()
    if hit is not None and now - hit[1] < _CACHE_SECONDS:
        return hit[0]
    p = space_prefix(space_id)
    try:
        ok = bool(await conn.fetchval(
            f"SELECT EXISTS (SELECT 1 FROM {p}_search_mapping m "
            f"JOIN {p}_search_mapping_property mp ON mp.mapping_id = m.mapping_id "
            f"WHERE m.mapping_type = 'kgtype' AND mp.property_uri = $1 "
            f"AND mp.property_role = 'include')", DOC_CONTENT))
    except Exception:
        ok = False
    _CACHE[space_id] = (ok, now)
    return ok


def forget(space_id: Optional[str] = None) -> None:
    """Drop the cached answer (after switching documentation on or off)."""
    if space_id is None:
        _CACHE.clear()
    else:
        _CACHE.pop(space_id, None)


def edge_sources_in(quads) -> List[str]:
    """Sources of the Edge_hasKGEdge objects among `quads` ((s, p, o, g) terms or
    strings), as bare URIs — the types whose documentation link these quads are."""
    def bare(t):
        return str(t).strip("<>")
    edges = {bare(q[0]) for q in quads if bare(q[1]) == _VITALTYPE and bare(q[2]) == DOC_EDGE}
    return sorted({bare(q[2]) for q in quads if bare(q[0]) in edges and bare(q[1]) == _SRC})


def schedule_rederive(db_impl, space_id: str, graph_uri: str, type_uris: List[str]) -> None:
    """Re-derive these types' index rows after their documentation link was
    DELETED. The worker cannot find the type then: the edge naming it is gone.
    Fire-and-forget, like every other `schedule_sync`."""
    if not type_uris or db_impl is None:
        return
    from .auto_sync import schedule_sync
    schedule_sync(db_impl=db_impl, space_id=space_id, subject_uris=list(type_uris),
                  graph_uri=graph_uri, operation="upsert", rederive=True)
