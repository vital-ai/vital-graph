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
  2. `triples_query`: all triples of those subjects (`VALUES ?s`). Types that live in another
space (a per-account prototype using a global slot type) simply are not found
in this graph: the view then carries the type's URI only, and the caller
resolves it elsewhere.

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
        # Entity-valued slots whose slot type resolved here; a slot type held
        # elsewhere (another space) is not counted, and `arity_complete` says so.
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

    async def fetch(self, backend, space_id: str, graph_id: str, kind: str,
                    uris: Sequence[str], include_documentation: bool = False
                    ) -> Tuple[List[Dict[str, Any]], Triples]:
        """Views (in the order of `uris`, missing ones omitted) and the triples
        of every object they were built from."""
        uris = list(dict.fromkeys(uris))
        if not uris:
            return [], []
        rows = await self._select(backend, space_id, subjects_query(graph_id, kind, uris))
        subjects = sorted({r[v]["value"] for r in rows for v in SUBJECT_VARS
                           if r.get(v, {}).get("type") == "uri"} | set(uris))
        triples: Triples = []
        for i in range(0, len(subjects), 500):
            triples += await self._triples(backend, space_id, triples_query(graph_id, subjects[i:i + 500]))
        idx = index_by_subject(triples)
        want_class = ENTITY_PROTO if kind == "entity" else FRAME_PROTO
        views = []
        for u in uris:
            if want_class not in [str(x) for x in idx.get(u, {}).get(VITALTYPE, [])]:
                continue
            views.append(assemble_entity_prototype(idx, u) if kind == "entity"
                         else assemble_frame_prototype(idx, u))
        if include_documentation and views:
            type_uris = sorted({(v.get("entity_type") or v.get("frame_type") or {}).get("uri")
                                for v in views} - {None})
            docs = {}
            if type_uris:
                rows = await self._select(backend, space_id, documentation_query(graph_id, type_uris))
                docs = {r["t"]["value"]: r["content"]["value"] for r in rows if "t" in r and "content" in r}
            for v in views:
                t = (v.get("entity_type") or v.get("frame_type") or {}).get("uri")
                v["documentation"] = docs.get(t)
        keep = set()
        for v in views:
            keep.update(prototype_subjects(idx, v))
        return views, [t for t in triples if str(t[0]) in keep]

    async def list(self, backend, space_id: str, graph_id: str, kind: str,
                   page_size: int, offset: int) -> Tuple[List[str], int]:
        cls = ENTITY_PROTO if kind == "entity" else FRAME_PROTO
        rows = await self._select(backend, space_id, list_query(graph_id, cls, page_size, offset))
        total_rows = await self._select(backend, space_id, count_query(graph_id, cls))
        total = int(total_rows[0]["n"]["value"]) if total_rows and "n" in total_rows[0] else 0
        return [r["proto"]["value"] for r in rows if "proto" in r], total
