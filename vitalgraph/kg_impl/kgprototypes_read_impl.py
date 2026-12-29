"""Read KG prototypes: an entity or frame prototype, complete and ordered.

Plan: planning/planning_visualization/prototype_kg_types_plan.md (§2.6, §3).

A prototype is ordinary graph objects in one graph:

    KGEntityProtoType --Edge_hasKGFrameProtoType--> KGFrameProtoType
    KGFrameProtoType  --Edge_hasKGSlotProtoType-->  KGSlotProtoType
    prototype --hasKGEntityType / hasKGFrameType / hasKGSlotType--> type

Frames are ordered by the frame edge's `hasListIndex`, slots by the slot
edge's `hasKGSlotRoleSequence`. Cardinality, semantic role, participation and
allowed types/values sit on the edges (`vital-ai-haley-kg` >= 0.1.26).

FETCH is two SPARQL queries, every pattern inside `GRAPH <g>`:
  1. `subjects_query`: every object of the prototypes at every level (entity
     prototype, frame edges, frame prototypes, slot edges, slot prototypes, and
     the types they reference), as URIs only;
  2. `triples_query`: all triples of those subjects (`VALUES ?s`).

GLOBAL TYPES. A type not found in the prototype's graph (a per-account
prototype using a global slot type) is looked up once more in the global types
graph (`sp_kg_types`, `SP_KG_TYPES_GRAPH`), for anyone who can read the
prototype: the global types are shared definitions. A type resolved there
carries `space_id` / `graph_id` naming it, counts towards `arity`, and is not
added to `results` (those are the prototype graph's own objects). A type found
in neither stays `{uri, resolved: false}`.

ASSEMBLY is a pure function of the fetched triples (`assemble_*`), so it is
unit-tested without a database.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from rdflib import Literal, URIRef

logger = logging.getLogger(__name__)

VC = "http://vital.ai/ontology/vital-core#"
KG = "http://vital.ai/ontology/haley-ai-kg#"

VITALTYPE = VC + "vitaltype"
HAS_NAME = VC + "hasName"
EDGE_SOURCE = VC + "hasEdgeSource"
EDGE_DEST = VC + "hasEdgeDestination"
LIST_INDEX = VC + "hasListIndex"

ENTITY_PROTO = KG + "KGEntityProtoType"
FRAME_PROTO = KG + "KGFrameProtoType"
SLOT_PROTO = KG + "KGSlotProtoType"
EDGE_FRAME_PROTO = KG + "Edge_hasKGFrameProtoType"
EDGE_SLOT_PROTO = KG + "Edge_hasKGSlotProtoType"
ENTITY_SLOT_CLASS = KG + "KGEntitySlot"

HAS_ENTITY_TYPE = KG + "hasKGEntityType"
HAS_FRAME_TYPE = KG + "hasKGFrameType"
HAS_SLOT_TYPE = KG + "hasKGSlotType"
DESCRIPTION = KG + "hasKGraphDescription"
VERSION = KG + "hasKGVersion"
SLOT_SEQUENCE = KG + "hasKGSlotRoleSequence"
SLOT_ROLE = KG + "hasKGSlotRoleType"
MIN_CARD = KG + "hasKGMinCardinality"
MAX_CARD = KG + "hasKGMaxCardinality"
PARTICIPATION = KG + "hasKGParticipationType"
ALLOWED_ENTITY_TYPES = KG + "hasKGAllowedEntityTypes"
ALLOWED_VALUES = KG + "hasKGAllowedValues"
ALLOWED_TAXONOMY = KG + "hasKGAllowedValueTaxonomy"
KG_JSON = KG + "hasKGJSON"
SLOT_TYPE_NAME = KG + "hasKGSlotTypeName"
SLOT_TYPE_LABEL = KG + "hasKGSlotTypeLabel"
SLOT_TYPE_CLASS = KG + "hasKGSlotTypeClassURI"

PREFIXES = f"PREFIX vc: <{VC}>\nPREFIX haley: <{KG}>\n"

Triples = List[Tuple[URIRef, URIRef, Any]]
BySubject = Dict[str, Dict[str, List[Any]]]


# ── fetch ──────────────────────────────────────────────────────────────────

def _values(var: str, uris: Iterable[str]) -> str:
    return f"VALUES ?{var} {{ " + " ".join(f"<{u}>" for u in uris) + " }"


SUBJECT_VARS = ("et", "fe", "fp", "ft", "se", "sp", "st")


def subjects_query(graph_id: str, kind: str, proto_uris: Sequence[str]) -> str:
    """Every object of the prototypes below the roots, as URIs in columns.

    One chain of nested OPTIONALs, one row per path root -> frame edge -> frame
    prototype -> slot edge -> slot prototype, with the types each references;
    the distinct URIs across the columns are the subjects. (Earlier versions
    were a UNION per level: 57,000-91,000 characters of SQL and ~100 ms.)
    The roots are not returned; the caller adds the requested URIs."""
    slot = """OPTIONAL { ?se vc:hasEdgeSource ?fp . ?se vc:vitaltype haley:Edge_hasKGSlotProtoType .
                 ?se vc:hasEdgeDestination ?sp .
                 OPTIONAL { ?sp haley:hasKGSlotType ?st . } }"""
    frame = f"""OPTIONAL {{ ?fp haley:hasKGFrameType ?ft . }}
      {slot}"""
    if kind == "entity":
        body = f"""{_values("ep", proto_uris)}
    OPTIONAL {{ ?ep haley:hasKGEntityType ?et . }}
    OPTIONAL {{ ?fe vc:hasEdgeSource ?ep . ?fe vc:vitaltype haley:Edge_hasKGFrameProtoType .
               ?fe vc:hasEdgeDestination ?fp .
      {frame} }}"""
    else:
        body = f"""{_values("fp", proto_uris)}
    {frame}"""
    return PREFIXES + f"""SELECT {" ".join("?" + v for v in SUBJECT_VARS)} WHERE {{
  GRAPH <{graph_id}> {{
    {body}
  }}
}}"""


def triples_query(graph_id: str, subjects: Sequence[str]) -> str:
    return PREFIXES + f"""SELECT ?s ?p ?o WHERE {{
  GRAPH <{graph_id}> {{
    {_values("s", subjects)}
    ?s ?p ?o .
  }}
}}"""


def by_type_query(graph_id: str, proto_class: str, type_prop: str, type_uris: Sequence[str]) -> str:
    return PREFIXES + f"""SELECT DISTINCT ?proto WHERE {{
  GRAPH <{graph_id}> {{
    {_values("t", type_uris)}
    ?proto vc:vitaltype <{proto_class}> .
    ?proto <{type_prop}> ?t .
  }}
}}"""


def list_query(graph_id: str, proto_class: str, page_size: int, offset: int) -> str:
    return PREFIXES + f"""SELECT ?proto WHERE {{
  GRAPH <{graph_id}> {{ ?proto vc:vitaltype <{proto_class}> . }}
}} ORDER BY ?proto LIMIT {int(page_size)} OFFSET {int(offset)}"""


def count_query(graph_id: str, proto_class: str) -> str:
    return PREFIXES + f"""SELECT (COUNT(?proto) AS ?n) WHERE {{
  GRAPH <{graph_id}> {{ ?proto vc:vitaltype <{proto_class}> . }}
}}"""


SEARCH_FUNCS = {"hybrid": "hybridSearch", "fts": "textSearch", "vector": "vectorSimilarity"}


def _sparql_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def search_query(graph_id: str, kind: str, text: str, mode: str = "hybrid", limit: Optional[int] = 10,
                 index: str = "kgtype_default", alpha: float = 0.5) -> str:
    """Prototypes whose TYPE matches `text`, best first (prototype plan §4).

    The type search the space already has (`index`, over the type's name and
    descriptions) scores the frame or entity types in the graph; each scored
    type is joined to its prototypes by `hasKGFrameType` / `hasKGEntityType`.
    A type with several prototypes (scenarios) yields one row per prototype."""
    type_cls, proto_cls, prop = ((KG + "KGFrameType", FRAME_PROTO, HAS_FRAME_TYPE) if kind == "frame"
                                 else (KG + "KGEntityType", ENTITY_PROTO, HAS_ENTITY_TYPE))
    fn = SEARCH_FUNCS[mode]
    args = f'{_sparql_string(text)}, "{index}"' + (f", {float(alpha)}" if mode == "hybrid" else "")
    return PREFIXES + f"""PREFIX vg: <http://vital.ai/ontology/vitalgraph#>
SELECT ?proto ?type ?name ?score WHERE {{
  GRAPH <{graph_id}> {{
    ?type vc:vitaltype <{type_cls}> .
    ?type vc:hasName ?name .
    BIND(vg:{fn}(?type, {args}) AS ?score)
    FILTER(BOUND(?score))
    ?proto <{prop}> ?type .
    ?proto vc:vitaltype <{proto_cls}> .
  }}
}} ORDER BY DESC(?score) ?proto{f" LIMIT {int(limit)}" if limit is not None else ""}"""


def name_search_query(graph_id: str, kind: str, text: str, limit: int = 10) -> str:
    """Prototypes whose type NAME contains every word of `text` (case-insensitive),
    by name. For a space without the type search index (`kgtype_default` is set up
    per space as an explicit step; only `sp_kg_types` gets it at creation)."""
    type_cls, proto_cls, prop = ((KG + "KGFrameType", FRAME_PROTO, HAS_FRAME_TYPE) if kind == "frame"
                                 else (KG + "KGEntityType", ENTITY_PROTO, HAS_ENTITY_TYPE))
    words = [w for w in text.lower().split() if w] or [text.lower()]
    filters = " && ".join(f"CONTAINS(LCASE(STR(?name)), {_sparql_string(w)})" for w in words)
    return PREFIXES + f"""SELECT ?proto ?type ?name WHERE {{
  GRAPH <{graph_id}> {{
    ?type vc:vitaltype <{type_cls}> .
    ?type vc:hasName ?name .
    FILTER({filters})
    ?proto <{prop}> ?type .
    ?proto vc:vitaltype <{proto_cls}> .
  }}
}} ORDER BY ?name ?proto LIMIT {int(limit)}"""


KGTYPE_INDEX = "kgtype_default"
SEARCH_INDEX_TABLES = {"hybrid": ("vec", "fts"), "fts": ("fts",), "vector": ("vec",)}


def documentation_query(graph_id: str, type_uris: Sequence[str]) -> str:
    """The guide linked from each type, as `/kgtypes/documentation` writes it
    (type --Edge_hasKGEdge--> KGDocument), in this graph."""
    return PREFIXES + f"""SELECT ?t ?content WHERE {{
  GRAPH <{graph_id}> {{
    {_values("t", type_uris)}
    ?edge vc:hasEdgeSource ?t .
    ?edge vc:vitaltype haley:Edge_hasKGEdge .
    ?edge vc:hasEdgeDestination ?doc .
    ?doc vc:vitaltype haley:KGDocument .
    ?doc haley:hasKGDocumentContent ?content .
  }}
}}"""


def binding_to_term(b: Dict[str, Any]):
    v = b.get("value")
    if b.get("type") == "uri":
        return URIRef(v)
    lang = b.get("xml:lang") or b.get("lang")
    if lang:
        return Literal(v, lang=lang)
    dt = b.get("datatype")
    return Literal(v, datatype=URIRef(dt)) if dt else Literal(v)


def bindings_to_triples(bindings: List[Dict[str, Any]]) -> Triples:
    out, seen = [], set()
    for row in bindings:
        s, p, o = row.get("s"), row.get("p"), row.get("o")
        if not (s and p and o):
            continue
        t = (URIRef(s["value"]), URIRef(p["value"]), binding_to_term(o))
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def index_by_subject(triples: Triples) -> BySubject:
    idx: BySubject = defaultdict(lambda: defaultdict(list))
    for s, p, o in triples:
        idx[str(s)][str(p)].append(o)
    return idx


# ── assemble (pure) ────────────────────────────────────────────────────────

def _one(props: Dict[str, List[Any]], p: str) -> Optional[str]:
    vals = props.get(p) or []
    return str(vals[0]) if vals else None


def _all(props: Dict[str, List[Any]], p: str) -> List[str]:
    return sorted(str(v) for v in (props.get(p) or []))


def _int(props: Dict[str, List[Any]], p: str) -> Optional[int]:
    v = _one(props, p)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def _type_view(idx: BySubject, uri: Optional[str], kind: str) -> Optional[Dict[str, Any]]:
    if not uri:
        return None
    props = idx.get(uri)
    view: Dict[str, Any] = {"uri": uri, "resolved": props is not None}
    if props is None:          # lives in another graph or space
        return view
    view["name"] = _one(props, HAS_NAME)
    view["description"] = _one(props, DESCRIPTION)
    if kind == "slot":
        view["slot_type_name"] = _one(props, SLOT_TYPE_NAME)
        view["label"] = _one(props, SLOT_TYPE_LABEL)
        view["slot_class"] = _one(props, SLOT_TYPE_CLASS)
    return view


def _edges_from(idx: BySubject, source: str, edge_class: str) -> List[str]:
    return [s for s, props in idx.items()
            if source in [str(x) for x in props.get(EDGE_SOURCE, [])]
            and edge_class in [str(x) for x in props.get(VITALTYPE, [])]]


def _seq_key(value: Optional[int], uri: str):
    # Unsequenced items go last, then by URI, so the order is total and stable.
    return (value is None, value if value is not None else 0, uri)


def assemble_frame_prototype(idx: BySubject, frame_proto_uri: str) -> Dict[str, Any]:
    fp = idx.get(frame_proto_uri, {})
    slots = []
    for e in _edges_from(idx, frame_proto_uri, EDGE_SLOT_PROTO):
        ep = idx[e]
        sp_uri = _one(ep, EDGE_DEST)
        sp = idx.get(sp_uri, {}) if sp_uri else {}
        slots.append({
            "slot_prototype_uri": sp_uri,
            "edge_uri": e,
            "sequence": _int(ep, SLOT_SEQUENCE),
            "min": _int(ep, MIN_CARD) or 0,
            "max": _int(ep, MAX_CARD),
            "role": _one(ep, SLOT_ROLE),
            "participation": _one(ep, PARTICIPATION),
            "allowed_entity_types": _all(ep, ALLOWED_ENTITY_TYPES),
            "allowed_values": _all(ep, ALLOWED_VALUES),
            "allowed_value_taxonomy": _one(ep, ALLOWED_TAXONOMY),
            "constraints": _one(ep, KG_JSON),
            "notes": _one(sp, DESCRIPTION),
            "slot_type": _type_view(idx, _one(sp, HAS_SLOT_TYPE), "slot"),
        })
    slots.sort(key=lambda s: _seq_key(s["sequence"], s["edge_uri"]))
    arity = sum(1 for s in slots
                if (s["slot_type"] or {}).get("slot_class") == ENTITY_SLOT_CLASS)
    return {
        "frame_prototype_uri": frame_proto_uri,
        "name": _one(fp, HAS_NAME),
        "version": _one(fp, VERSION),
        "notes": _one(fp, DESCRIPTION),
        "frame_type": _type_view(idx, _one(fp, HAS_FRAME_TYPE), "frame"),
        # Entity-valued slots whose slot type resolved (here or in the global
        # types graph); an unresolved one is not counted, and `arity_complete`
        # says so.
        "arity": arity,
        "arity_complete": all((s["slot_type"] or {}).get("resolved") for s in slots),
        "slots": slots,
    }


def assemble_entity_prototype(idx: BySubject, entity_proto_uri: str) -> Dict[str, Any]:
    ep = idx.get(entity_proto_uri, {})
    frames = []
    for e in _edges_from(idx, entity_proto_uri, EDGE_FRAME_PROTO):
        edge = idx[e]
        fp_uri = _one(edge, EDGE_DEST)
        frame = assemble_frame_prototype(idx, fp_uri) if fp_uri else {"frame_prototype_uri": None}
        frame.update({
            "edge_uri": e,
            "list_index": _int(edge, LIST_INDEX),
            "min": _int(edge, MIN_CARD) or 0,
            "max": _int(edge, MAX_CARD),
        })
        frames.append(frame)
    frames.sort(key=lambda f: _seq_key(f["list_index"], f["edge_uri"]))
    return {
        "entity_prototype_uri": entity_proto_uri,
        "name": _one(ep, HAS_NAME),
        "version": _one(ep, VERSION),
        "notes": _one(ep, DESCRIPTION),
        "entity_type": _type_view(idx, _one(ep, HAS_ENTITY_TYPE), "entity"),
        "frames": frames,
    }


def prototype_subjects(idx: BySubject, view: Dict[str, Any]) -> List[str]:
    """Every object the view was built from (for the quad form), types included
    when they resolved in this graph."""
    out = []

    def add(u):
        if u and u in idx and u not in out:
            out.append(u)

    def frame(f):
        add(f.get("frame_prototype_uri"))
        add(f.get("edge_uri"))
        add((f.get("frame_type") or {}).get("uri"))
        for s in f.get("slots", []):
            add(s["edge_uri"])
            add(s["slot_prototype_uri"])
            add((s["slot_type"] or {}).get("uri"))

    if "entity_prototype_uri" in view:
        add(view["entity_prototype_uri"])
        add((view.get("entity_type") or {}).get("uri"))
        for f in view["frames"]:
            frame(f)
    else:
        frame(view)
    return out


# ── direct SQL fetch (sparql_sql backend) ─────────────────────────────────
#
# The two SPARQL queries above go through SPARQL->SQL generation; at FrameNet
# scale (1,221 frame / 11,428 slot prototypes) a page of 20 frame prototypes
# spent ~150 ms executing the discovery query and ~40-90 ms generating SQL for
# a VALUES list of ~470 subjects. Every lookup here is simple — "edges of this
# class whose source is one of these", "all triples of these subjects" — and
# a URI's term id is deterministic (`_generate_term_uuid`), so they run as
# indexed SQL on the space's quad and term tables (the pattern the
# vectorization modules use).

_EDGES_SQL = """SELECT q.subject_uuid AS edge, d.object_uuid AS dest
FROM {quad} q
JOIN {quad} v ON v.subject_uuid = q.subject_uuid AND v.context_uuid = $1
             AND v.predicate_uuid = $2 AND v.object_uuid = $3
LEFT JOIN {quad} d ON d.subject_uuid = q.subject_uuid AND d.context_uuid = $1
                  AND d.predicate_uuid = $4
WHERE q.context_uuid = $1 AND q.predicate_uuid = $5 AND q.object_uuid = ANY($6::uuid[])"""

_TRIPLES_SQL = """SELECT s.term_text AS s, p.term_text AS p, o.term_text AS o, o.term_type AS ot,
       o.lang AS lang, dt.datatype_uri AS dt
FROM {quad} q
JOIN {term} s ON s.term_uuid = q.subject_uuid
JOIN {term} p ON p.term_uuid = q.predicate_uuid
JOIN {term} o ON o.term_uuid = q.object_uuid
LEFT JOIN {datatype} dt ON dt.datatype_id = o.datatype_id
WHERE q.context_uuid = $1 AND q.subject_uuid = ANY($2::uuid[])"""


TYPE_PROPS = (HAS_ENTITY_TYPE, HAS_FRAME_TYPE, HAS_SLOT_TYPE)


def unresolved_type_uris(idx: BySubject) -> List[str]:
    """Types referenced by the fetched objects but not among them."""
    refs = {str(v) for props in idx.values() for p in TYPE_PROPS for v in props.get(p, [])}
    return sorted(refs - set(idx))


def mark_global_types(view: Dict[str, Any], global_uris: set, space_id: str, graph_id: str) -> None:
    """Name the space and graph of every type view resolved from the global graph."""
    def mark(t):
        if t and t.get("uri") in global_uris:
            t["space_id"], t["graph_id"] = space_id, graph_id

    def frame(f):
        mark(f.get("frame_type"))
        for s in f.get("slots", []):
            mark(s.get("slot_type"))

    mark(view.get("entity_type"))
    if "frames" in view:
        for f in view["frames"]:
            frame(f)
    else:
        frame(view)


def _uid(uri: str):
    from vitalgraph.db.sparql_sql.sparql_sql_space_impl import _generate_term_uuid
    return _generate_term_uuid(uri, "U")


def _row_to_triple(r):
    from rdflib import BNode
    ot = r["ot"]
    if ot == "U":
        o = URIRef(r["o"])
    elif ot == "B":
        o = BNode(r["o"])
    elif r["lang"]:
        o = Literal(r["o"], lang=r["lang"])
    elif r["dt"]:
        o = Literal(r["o"], datatype=URIRef(r["dt"]))
    else:
        o = Literal(r["o"])
    return (URIRef(r["s"]), URIRef(r["p"]), o)


# ── reader ─────────────────────────────────────────────────────────────────

class KGPrototypesReadImpl:
    """Fetch + assemble. `backend` is a KG backend adapter (execute_sparql_query)."""

    def __init__(self):
        self.logger = logging.getLogger(f"{__name__}.KGPrototypesReadImpl")

    async def _select(self, backend, space_id: str, query: str) -> List[Dict[str, Any]]:
        from .kgtypes_read_impl import KGTypesReadProcessor
        results = await backend.execute_sparql_query(space_id, query)
        return KGTypesReadProcessor._extract_bindings(results)   # raises on a failed query

    async def _triples(self, backend, space_id: str, query: str) -> Triples:
        return bindings_to_triples(await self._select(backend, space_id, query))

    async def resolve_by_type(self, backend, space_id: str, graph_id: str, kind: str,
                              type_uris: Sequence[str]) -> List[str]:
        cls, prop = ((ENTITY_PROTO, HAS_ENTITY_TYPE) if kind == "entity"
                     else (FRAME_PROTO, HAS_FRAME_TYPE))
        rows = await self._select(backend, space_id, by_type_query(graph_id, cls, prop, type_uris))
        return sorted({r["proto"]["value"] for r in rows if "proto" in r})

    @staticmethod
    def _sql_context(backend, space_id: str):
        """(pool, table names) when the backend is the sparql_sql space impl."""
        impl = getattr(backend, "backend", None)
        pool = getattr(getattr(impl, "db_impl", None), "connection_pool", None)
        schema = getattr(impl, "schema", None)
        if pool is None or schema is None:
            return None, None
        try:
            t = schema.get_table_names(space_id)
        except Exception:
            return None, None
        if not all(k in t for k in ("rdf_quad", "term", "datatype")):
            return None, None
        return pool, t

    async def _fetch_sql(self, pool, t, graph_id: str, kind: str, uris: Sequence[str]) -> Triples:
        """All triples of the prototypes' objects, level by level, in SQL."""
        g = _uid(graph_id)
        vt, src, dst = _uid(VITALTYPE), _uid(EDGE_SOURCE), _uid(EDGE_DEST)
        edges_sql = _EDGES_SQL.format(quad=t["rdf_quad"])
        triples_sql = _TRIPLES_SQL.format(quad=t["rdf_quad"], term=t["term"], datatype=t["datatype"])
        triples: Triples = []

        async with pool.acquire() as conn, conn.transaction():
            # CUSTOM PLANS for every statement here (`issues/309`): asyncpg
            # prepares them, and after five runs PostgreSQL may switch to a
            # generic plan that cannot see the size of the uuid array. Measured
            # at FrameNet scale, the slot-edge lookup for a page of 20 frames went
            # from ~4 ms to ~18 ms on every call from the sixth on; custom-planned
            # it stays ~4-5 ms, and planning each costs well under a millisecond.
            await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")

            async def edges(sources, edge_cls):
                if not sources:
                    return [], []
                rows = await conn.fetch(edges_sql, g, vt, _uid(edge_cls), dst, src, list(sources))
                return [r["edge"] for r in rows], [r["dest"] for r in rows if r["dest"] is not None]

            async def fetch_triples(subject_uuids):
                subject_uuids = list(dict.fromkeys(subject_uuids))
                out = []
                for i in range(0, len(subject_uuids), 1000):
                    out += [_row_to_triple(r) for r in
                            await conn.fetch(triples_sql, g, subject_uuids[i:i + 1000])]
                return out

            def objects_of(trs, prop):
                return {str(o) for s, p, o in trs if str(p) == prop}

            roots = [_uid(u) for u in uris]
            if kind == "entity":
                fe, fps = await edges(roots, EDGE_FRAME_PROTO)
                level = await fetch_triples(roots + fe + fps)
                types = objects_of(level, HAS_ENTITY_TYPE) | objects_of(level, HAS_FRAME_TYPE)
            else:
                fps = roots
                level = await fetch_triples(fps)
                types = objects_of(level, HAS_FRAME_TYPE)
            triples += level
            se, sps = await edges(fps, EDGE_SLOT_PROTO)
            slot_level = await fetch_triples(se + sps)
            triples += slot_level
            types |= objects_of(slot_level, HAS_SLOT_TYPE)
            if types:
                triples += await fetch_triples([_uid(u) for u in sorted(types)])
        return triples

    async def fetch_subjects(self, backend, space_id: str, graph_id: str,
                             subjects: Sequence[str]) -> Triples:
        """All triples of `subjects` in one graph."""
        subjects = sorted(set(subjects))
        if not subjects:
            return []
        pool, t = self._sql_context(backend, space_id)
        if pool is not None:
            sql = _TRIPLES_SQL.format(quad=t["rdf_quad"], term=t["term"], datatype=t["datatype"])
            g, ids = _uid(graph_id), [_uid(u) for u in subjects]
            out: Triples = []
            async with pool.acquire() as conn:
                for i in range(0, len(ids), 1000):
                    out += [_row_to_triple(r) for r in await conn.fetch(sql, g, ids[i:i + 1000])]
            return out
        out = []
        for i in range(0, len(subjects), 500):
            out += await self._triples(backend, space_id, triples_query(graph_id, subjects[i:i + 500]))
        return out

    async def _global_types(self, global_backend, space_id: str, graph_id: str,
                            missing: Sequence[str]) -> Tuple[Any, BySubject]:
        """(backend, index) of the `missing` types found in the global types graph."""
        from vitalgraph.constants import SP_KG_TYPES, SP_KG_TYPES_GRAPH
        if not missing or global_backend is None or (space_id, graph_id) == (SP_KG_TYPES, SP_KG_TYPES_GRAPH):
            return None, {}
        try:
            gb = await global_backend()
            if gb is None:
                return None, {}
            return gb, index_by_subject(await self.fetch_subjects(gb, SP_KG_TYPES, SP_KG_TYPES_GRAPH, missing))
        except Exception as e:      # the read still answers; those types stay unresolved
            self.logger.warning("global type lookup for %d type(s) failed: %s", len(missing), e)
            return None, {}

    async def fetch(self, backend, space_id: str, graph_id: str, kind: str,
                    uris: Sequence[str], include_documentation: bool = False,
                    global_backend=None) -> Tuple[List[Dict[str, Any]], Triples]:
        """Views (in the order of `uris`, missing ones omitted) and the triples
        of every object they were built from.

        `global_backend`: an async callable returning the `sp_kg_types` backend,
        called only when a referenced type is not in this graph; types found
        there resolve in the views (module docstring, GLOBAL TYPES)."""
        from vitalgraph.constants import SP_KG_TYPES, SP_KG_TYPES_GRAPH
        uris = list(dict.fromkeys(uris))
        if not uris:
            return [], []
        pool, tables = self._sql_context(backend, space_id)
        if pool is not None:
            triples = await self._fetch_sql(pool, tables, graph_id, kind, uris)
        else:
            rows = await self._select(backend, space_id, subjects_query(graph_id, kind, uris))
            subjects = sorted({r[v]["value"] for r in rows for v in SUBJECT_VARS
                               if r.get(v, {}).get("type") == "uri"} | set(uris))
            triples = []
            for i in range(0, len(subjects), 500):
                triples += await self._triples(backend, space_id, triples_query(graph_id, subjects[i:i + 500]))
        idx = index_by_subject(triples)
        local = set(idx)
        gb, global_idx = await self._global_types(global_backend, space_id, graph_id,
                                                  unresolved_type_uris(idx))
        idx.update(global_idx)
        want_class = ENTITY_PROTO if kind == "entity" else FRAME_PROTO
        views = []
        for u in uris:
            if want_class not in [str(x) for x in idx.get(u, {}).get(VITALTYPE, [])]:
                continue
            views.append(assemble_entity_prototype(idx, u) if kind == "entity"
                         else assemble_frame_prototype(idx, u))
            if global_idx:
                mark_global_types(views[-1], set(global_idx), SP_KG_TYPES, SP_KG_TYPES_GRAPH)
        if include_documentation and views:
            type_uris = sorted({(v.get("entity_type") or v.get("frame_type") or {}).get("uri")
                                for v in views} - {None})
            docs = {}
            here = [u for u in type_uris if u not in global_idx]
            if here:
                rows = await self._select(backend, space_id, documentation_query(graph_id, here))
                docs = {r["t"]["value"]: r["content"]["value"] for r in rows if "t" in r and "content" in r}
            there = [u for u in type_uris if u in global_idx]
            if there and gb is not None:
                rows = await self._select(gb, SP_KG_TYPES, documentation_query(SP_KG_TYPES_GRAPH, there))
                docs.update({r["t"]["value"]: r["content"]["value"]
                             for r in rows if "t" in r and "content" in r})
            for v in views:
                t = (v.get("entity_type") or v.get("frame_type") or {}).get("uri")
                v["documentation"] = docs.get(t)
        # `results` is this graph's own objects: a global type is in the view, not here.
        keep = set()
        for v in views:
            keep.update(s for s in prototype_subjects(idx, v) if s in local)
        return views, [t for t in triples if str(t[0]) in keep]

    async def search(self, backend, space_id: str, graph_id: str, kind: str, text: str,
                     mode: str = "hybrid", limit: int = 10) -> Tuple[List[Dict[str, Any]], str]:
        """Hits, and the mode actually used: `mode`, or "name" when the space has
        no type search index for it (a name match instead of a failed query)."""
        if not await self.has_type_search(backend, space_id, mode):
            rows = await self._select(backend, space_id, name_search_query(graph_id, kind, text, limit))
            mode = "name"
        elif mode == "hybrid":
            # Every candidate, then the type-name term (as hybrid type search
            # ranks: `kgtype_name_match`), then the limit.
            from .kgtype_name_match import NAME_WEIGHT, name_match
            rows = await self._select(backend, space_id, search_query(graph_id, kind, text, mode, None))
            for r in rows:
                if "score" in r:
                    r["score"] = {"value": float(r["score"]["value"])
                                  + NAME_WEIGHT * name_match(text, r.get("name", {}).get("value", ""))}
            rows.sort(key=lambda r: (-float(r.get("score", {}).get("value", 0)), r.get("proto", {}).get("value", "")))
            rows = rows[:limit]
        else:
            rows = await self._select(backend, space_id, search_query(graph_id, kind, text, mode, limit))
        return [{"prototype_uri": r["proto"]["value"], "type_uri": r["type"]["value"],
                 "type_name": r.get("name", {}).get("value"),
                 "score": float(r["score"]["value"]) if "score" in r else None}
                for r in rows if "proto" in r and "type" in r], mode

    async def has_type_search(self, backend, space_id: str, mode: str) -> bool:
        """Whether the space has the `kgtype_default` tables `mode` reads. Without a
        SQL context (another backend) assume it does and let the query decide."""
        pool, _ = self._sql_context(backend, space_id)
        if pool is None:
            return True
        from ..db.sparql_sql.space_names import space_prefix
        names = [f"{space_prefix(space_id)}_{kind}_{KGTYPE_INDEX}" for kind in SEARCH_INDEX_TABLES[mode]]
        async with pool.acquire() as conn:
            found = await conn.fetchval(
                "SELECT count(*) FROM unnest($1::text[]) n WHERE to_regclass(n) IS NOT NULL", names)
        return found == len(names)

    async def list(self, backend, space_id: str, graph_id: str, kind: str,
                   page_size: int, offset: int) -> Tuple[List[str], int]:
        cls = ENTITY_PROTO if kind == "entity" else FRAME_PROTO
        rows = await self._select(backend, space_id, list_query(graph_id, cls, page_size, offset))
        total_rows = await self._select(backend, space_id, count_query(graph_id, cls))
        total = int(total_rows[0]["n"]["value"]) if total_rows and "n" in total_rows[0] else 0
        return [r["proto"]["value"] for r in rows if "proto" in r], total
