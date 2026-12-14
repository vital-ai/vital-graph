"""Write and delete KG prototypes as whole units (prototype plan phase 3).

Plan: planning/planning_visualization/prototype_kg_types_plan.md §2.4, §3.

OWNERSHIP decides what a write may replace and a delete may remove:
  - a FRAME prototype owns itself, its slot edges (Edge_hasKGSlotProtoType with
    it as source) and the slot prototypes those edges point at;
  - an ENTITY prototype owns itself and its frame edges
    (Edge_hasKGFrameProtoType with it as source) — NOT the frame prototypes,
    which several entity prototypes may share;
  - types (entity, frame, slot) are never written or deleted here.

UPSERT replaces each root's owned set with the request's, in ONE transaction,
holding the roots' entity locks, and writes only the difference: quads in the
request and not stored are added, stored owned quads not in the request are
removed. The same request twice changes nothing (NO_OP). An entity request may
carry frame prototypes (with their slots); each is upserted as a frame root in
the same transaction.

`plan_upsert` is a pure function of the request and of what is stored, so the
rules are unit-tested without a database.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from rdflib import Literal, URIRef
from rdflib.namespace import XSD

from .kgprototypes_read_impl import (
    ALLOWED_ENTITY_TYPES, ALLOWED_TAXONOMY, ALLOWED_VALUES, EDGE_DEST, EDGE_FRAME_PROTO,
    EDGE_SLOT_PROTO, EDGE_SOURCE, ENTITY_PROTO, ENTITY_SLOT_CLASS, FRAME_PROTO, HAS_ENTITY_TYPE,
    HAS_FRAME_TYPE, HAS_SLOT_TYPE, KG, LIST_INDEX, MAX_CARD, MIN_CARD, PARTICIPATION, PREFIXES,
    SLOT_PROTO, SLOT_SEQUENCE, SLOT_TYPE_CLASS, VITALTYPE, BySubject, _values, index_by_subject)

logger = logging.getLogger(__name__)

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
CHOICE_LIKE = {KG + c for c in ("KGChoiceSlot", "KGMultiChoiceSlot", "KGChoiceOptionSlot",
                                "KGMultiChoiceOptionSlot", "KGTaxonomySlot", "KGMultiTaxonomySlot",
                                "KGTaxonomyOptionSlot", "KGMultiTaxonomyOptionSlot")}
ALLOWED_CLASSES = {
    "entity": {ENTITY_PROTO, EDGE_FRAME_PROTO, FRAME_PROTO, EDGE_SLOT_PROTO, SLOT_PROTO},
    "frame": {FRAME_PROTO, EDGE_SLOT_PROTO, SLOT_PROTO},
}


class PrototypeRequestInvalid(Exception):
    def __init__(self, errors: List[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


# ── term normalisation (so an unchanged quad compares equal) ──────────────

def term_key(t) -> Tuple:
    if isinstance(t, Literal):
        dt = str(t.datatype) if t.datatype else (None if t.language else str(XSD.string))
        return ("L", str(t), dt, t.language)
    return ("U", str(t))


def quad_key(q) -> Tuple:
    s, p, o = q[0], q[1], q[2]
    return (str(s), str(p), term_key(o))


# ── what is stored (filled from the graph under the lock) ─────────────────

@dataclass
class Stored:
    """The graph's current state, as far as a write needs it."""
    triples: BySubject = field(default_factory=dict)            # owned subjects of the roots, + context
    frame_edges_of: Dict[str, List[str]] = field(default_factory=dict)   # ep -> its frame edges
    slot_edges_of: Dict[str, List[str]] = field(default_factory=dict)    # fp -> its slot edges
    slot_proto_owner: Dict[str, str] = field(default_factory=dict)       # sp -> fp owning it
    existing_frame_protos: Set[str] = field(default_factory=set)         # in the graph
    slot_type_class: Dict[str, str] = field(default_factory=dict)        # st -> slot class


@dataclass
class UpsertPlan:
    roots: List[str]
    created_roots: List[str]
    add: List[Tuple]
    remove: List[Tuple]

    @property
    def changed(self) -> bool:
        return bool(self.add or self.remove)


def _types(props) -> Set[str]:
    return {str(x) for x in props.get(VITALTYPE, [])}


def _one(props, p) -> Optional[str]:
    v = props.get(p) or []
    return str(v[0]) if v else None


def _int(props, p) -> Optional[int]:
    v = _one(props, p)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def _class_of(props) -> Optional[str]:
    ts = _types(props) & (ALLOWED_CLASSES["entity"] | {KG + "KGEntityType", KG + "KGFrameType",
                                                       KG + "KGSlotType", KG + "KGType"})
    return next(iter(ts)) if len(ts) == 1 else (next(iter(_types(props)), None))


def _check_card(errors, where, props):
    mn, mx = _int(props, MIN_CARD), _int(props, MAX_CARD)
    if mn is not None and mn < 0:
        errors.append(f"{where}: min cardinality {mn} < 0")
    if mx is not None and mx < 1:
        errors.append(f"{where}: max cardinality {mx} < 1")
    if mn is not None and mx is not None and mn > mx:
        errors.append(f"{where}: min cardinality {mn} > max {mx}")


def _owned_now(stored: Stored, kind: str, root: str) -> Set[str]:
    owned = {root}
    if kind == "entity":
        owned |= set(stored.frame_edges_of.get(root, []))
    else:
        for e in stored.slot_edges_of.get(root, []):
            owned.add(e)
            dest = _one(stored.triples.get(e, {}), EDGE_DEST)
            if dest:
                owned.add(dest)
    return owned


def plan_upsert(kind: str, payload: BySubject, graph_id: str, stored: Stored) -> UpsertPlan:
    """Validate the request and compute the quads to add and remove.

    Raises PrototypeRequestInvalid with every problem found (nothing written)."""
    errors: List[str] = []
    allowed = ALLOWED_CLASSES[kind]
    by_class: Dict[str, List[str]] = {}
    for s, props in payload.items():
        cls = next((c for c in _types(props) if c in allowed), None)
        if cls is None:
            errors.append(f"{s}: class {sorted(_types(props)) or '?'} is not part of a {kind} prototype "
                          f"(types are written through /kgtypes or /objects)")
            continue
        by_class.setdefault(cls, []).append(s)

    root_class = ENTITY_PROTO if kind == "entity" else FRAME_PROTO
    if kind == "entity":
        eps = by_class.get(ENTITY_PROTO, [])
        if len(eps) != 1:
            errors.append(f"an entity prototype request carries exactly one KGEntityProtoType, got {len(eps)}")
        frame_roots = list(by_class.get(FRAME_PROTO, []))
        roots = eps[:1]
    else:
        fps = by_class.get(FRAME_PROTO, [])
        if len(fps) != 1:
            errors.append(f"a frame prototype request carries exactly one KGFrameProtoType, got {len(fps)}")
        frame_roots = fps[:1]
        roots = []
    # Without exactly one root nothing below can be checked against it; any
    # other problem (an unexpected class, say) is reported with the rest.
    if (kind == "entity" and len(by_class.get(ENTITY_PROTO, [])) != 1) or \
            (kind == "frame" and len(by_class.get(FRAME_PROTO, [])) != 1):
        raise PrototypeRequestInvalid(errors)

    # type references
    for ep in roots:
        if not _one(payload[ep], HAS_ENTITY_TYPE):
            errors.append(f"{ep}: hasKGEntityType is required")
    for fp in frame_roots:
        if not _one(payload[fp], HAS_FRAME_TYPE):
            errors.append(f"{fp}: hasKGFrameType is required")
    for sp in by_class.get(SLOT_PROTO, []):
        if not _one(payload[sp], HAS_SLOT_TYPE):
            errors.append(f"{sp}: hasKGSlotType is required")

    # frame edges (entity requests)
    frame_edges = by_class.get(EDGE_FRAME_PROTO, [])
    seen_index: Dict[int, str] = {}
    for e in frame_edges:
        props = payload[e]
        src, dest = _one(props, EDGE_SOURCE), _one(props, EDGE_DEST)
        if src not in roots:
            errors.append(f"{e}: a frame edge's source must be the entity prototype {roots[0] if roots else ''}")
        if not dest or (dest not in frame_roots and dest not in stored.existing_frame_protos):
            errors.append(f"{e}: destination {dest} is not a frame prototype in the request or the graph")
        li = _int(props, LIST_INDEX)
        if li is not None:
            if li in seen_index:
                errors.append(f"{e}: list index {li} also used by {seen_index[li]}")
            seen_index[li] = e
        _check_card(errors, e, props)

    # slot edges and slot prototypes
    slot_edges = by_class.get(EDGE_SLOT_PROTO, [])
    edges_by_frame: Dict[str, List[str]] = {}
    sp_edge_count: Dict[str, int] = {}
    for e in slot_edges:
        props = payload[e]
        src, dest = _one(props, EDGE_SOURCE), _one(props, EDGE_DEST)
        if src not in frame_roots:
            errors.append(f"{e}: a slot edge's source must be a frame prototype in the request")
            continue
        edges_by_frame.setdefault(src, []).append(e)
        if dest not in payload or SLOT_PROTO not in _types(payload[dest]):
            errors.append(f"{e}: destination {dest} must be a KGSlotProtoType in the request")
        else:
            sp_edge_count[dest] = sp_edge_count.get(dest, 0) + 1
            owner = stored.slot_proto_owner.get(dest)
            if owner and owner != src:
                errors.append(f"{dest}: slot prototype already belongs to frame prototype {owner}")
        _check_card(errors, e, props)
        st = _one(payload.get(dest, {}), HAS_SLOT_TYPE)
        cls = stored.slot_type_class.get(st) if st else None
        if cls:
            if (_one(props, PARTICIPATION) or props.get(ALLOWED_ENTITY_TYPES)) and cls != ENTITY_SLOT_CLASS:
                errors.append(f"{e}: participation / allowed entity types only apply to entity-valued slots "
                              f"(slot type {st} is {cls.rsplit('#', 1)[-1]})")
            if (props.get(ALLOWED_VALUES) or _one(props, ALLOWED_TAXONOMY)) and cls not in CHOICE_LIKE:
                errors.append(f"{e}: allowed values / taxonomy only apply to choice or taxonomy slots "
                              f"(slot type {st} is {cls.rsplit('#', 1)[-1]})")
    for fp, es in edges_by_frame.items():
        seqs: Dict[int, str] = {}
        for e in es:
            q = _int(payload[e], SLOT_SEQUENCE)
            if q is not None:
                if q in seqs:
                    errors.append(f"{e}: slot sequence {q} also used by {seqs[q]} in {fp}")
                seqs[q] = e
    for sp in by_class.get(SLOT_PROTO, []):
        n = sp_edge_count.get(sp, 0)
        if n != 1:
            errors.append(f"{sp}: a slot prototype is the destination of exactly one slot edge in the "
                          f"request, found {n}")
    if errors:
        raise PrototypeRequestInvalid(errors)

    # diff, per root
    g = URIRef(graph_id)
    new_quads, old_quads = {}, {}
    created = []
    for kind_, root in [("entity", r) for r in roots] + [("frame", r) for r in frame_roots]:
        owned_new = {root}
        if kind_ == "entity":
            owned_new |= {e for e in frame_edges if _one(payload[e], EDGE_SOURCE) == root}
        else:
            for e in edges_by_frame.get(root, []):
                owned_new |= {e, _one(payload[e], EDGE_DEST)}
        for s in owned_new:
            for p, vals in payload[s].items():
                for o in vals:
                    q = (URIRef(s), URIRef(p), o, g)
                    new_quads[quad_key(q)] = q
        owned_old = _owned_now(stored, kind_, root)
        if root not in stored.triples:
            created.append(root)
        for s in owned_old:
            for p, vals in stored.triples.get(s, {}).items():
                for o in vals:
                    q = (URIRef(s), URIRef(p), o, g)
                    old_quads[quad_key(q)] = q
    add = [q for k, q in new_quads.items() if k not in old_quads]
    remove = [q for k, q in old_quads.items() if k not in new_quads]
    return UpsertPlan(roots=roots + frame_roots, created_roots=created, add=add, remove=remove)


# ── reads used by the executor (SPARQL, graph-scoped) ──────────────────────

def owned_query(graph_id: str, entity_roots: Sequence[str], frame_roots: Sequence[str]) -> str:
    parts = []
    if entity_roots:
        parts.append(f"""{{ {_values("ep", entity_roots)}
      ?e vc:hasEdgeSource ?ep . ?e vc:vitaltype haley:Edge_hasKGFrameProtoType .
      BIND(?ep AS ?root) BIND("fe" AS ?kind) }}""")
    if frame_roots:
        parts.append(f"""{{ {_values("fp", frame_roots)}
      ?e vc:hasEdgeSource ?fp . ?e vc:vitaltype haley:Edge_hasKGSlotProtoType .
      OPTIONAL {{ ?e vc:hasEdgeDestination ?sp . }}
      BIND(?fp AS ?root) BIND("se" AS ?kind) }}""")
    return PREFIXES + f"""SELECT ?root ?kind ?e ?sp WHERE {{
  GRAPH <{graph_id}> {{
    {" UNION ".join(parts)}
  }}
}}"""


def slot_owner_query(graph_id: str, slot_protos: Sequence[str]) -> str:
    return PREFIXES + f"""SELECT ?sp ?fp WHERE {{
  GRAPH <{graph_id}> {{
    {_values("sp", slot_protos)}
    ?e vc:hasEdgeDestination ?sp . ?e vc:vitaltype haley:Edge_hasKGSlotProtoType .
    ?e vc:hasEdgeSource ?fp .
  }}
}}"""


def frame_protos_query(graph_id: str, uris: Sequence[str]) -> str:
    return PREFIXES + f"""SELECT ?fp WHERE {{
  GRAPH <{graph_id}> {{ {_values("fp", uris)} ?fp vc:vitaltype haley:KGFrameProtoType . }}
}}"""


def slot_type_class_query(graph_id: str, uris: Sequence[str]) -> str:
    return PREFIXES + f"""SELECT ?st ?cls WHERE {{
  GRAPH <{graph_id}> {{ {_values("st", uris)} ?st haley:hasKGSlotTypeClassURI ?cls . }}
}}"""


def referencing_entities_query(graph_id: str, frame_protos: Sequence[str]) -> str:
    return PREFIXES + f"""SELECT ?fp ?ep ?e WHERE {{
  GRAPH <{graph_id}> {{
    {_values("fp", frame_protos)}
    ?e vc:hasEdgeDestination ?fp . ?e vc:vitaltype haley:Edge_hasKGFrameProtoType .
    ?e vc:hasEdgeSource ?ep .
  }}
}}"""


class KGPrototypesWriteImpl:
    """Executes upserts and deletes with the backend adapter (reads) and the
    space's db_ops (writes), in one locked transaction."""

    def __init__(self, space_manager):
        self.space_manager = space_manager
        self.logger = logging.getLogger(f"{__name__}.KGPrototypesWriteImpl")

    async def _select(self, backend, space_id, q):
        from .kgtypes_read_impl import KGTypesReadProcessor
        return KGTypesReadProcessor._extract_bindings(await backend.execute_sparql_query(space_id, q))

    async def _triples_of(self, backend, space_id, graph_id, subjects) -> BySubject:
        from .kgprototypes_read_impl import bindings_to_triples, triples_query
        triples = []
        subjects = sorted(set(subjects))
        for i in range(0, len(subjects), 500):
            triples += bindings_to_triples(
                await self._select(backend, space_id, triples_query(graph_id, subjects[i:i + 500])))
        return index_by_subject(triples)

    async def load_stored(self, backend, space_id, graph_id, kind, payload: BySubject) -> Stored:
        entity_roots = [s for s, p in payload.items() if ENTITY_PROTO in _types(p)] if kind == "entity" else []
        frame_roots = [s for s, p in payload.items() if FRAME_PROTO in _types(p)]
        st = Stored()
        rows = await self._select(backend, space_id, owned_query(graph_id, entity_roots, frame_roots)) \
            if (entity_roots or frame_roots) else []
        subjects = set(entity_roots) | set(frame_roots)
        for r in rows:
            root, k, e = r["root"]["value"], r["kind"]["value"], r["e"]["value"]
            subjects.add(e)
            if k == "fe":
                st.frame_edges_of.setdefault(root, []).append(e)
            else:
                st.slot_edges_of.setdefault(root, []).append(e)
                if "sp" in r:
                    subjects.add(r["sp"]["value"])
        st.triples = await self._triples_of(backend, space_id, graph_id, subjects)
        st.triples = {s: p for s, p in st.triples.items()}
        sps = [s for s, p in payload.items() if SLOT_PROTO in _types(p)]
        if sps:
            for r in await self._select(backend, space_id, slot_owner_query(graph_id, sps)):
                st.slot_proto_owner[r["sp"]["value"]] = r["fp"]["value"]
        dests = sorted({_one(p, EDGE_DEST) for p in payload.values()
                        if EDGE_FRAME_PROTO in _types(p) and _one(p, EDGE_DEST)})
        if dests:
            st.existing_frame_protos = {r["fp"]["value"] for r in
                                        await self._select(backend, space_id, frame_protos_query(graph_id, dests))}
        sts = sorted({_one(p, HAS_SLOT_TYPE) for p in payload.values()
                      if SLOT_PROTO in _types(p) and _one(p, HAS_SLOT_TYPE)})
        if sts:
            st.slot_type_class = {r["st"]["value"]: r["cls"]["value"] for r in
                                  await self._select(backend, space_id, slot_type_class_query(graph_id, sts))}
        return st

    async def _run_locked(self, space_id, lock_keys, work):
        """`work(transaction, db_ops)` inside one transaction holding the locks."""
        from ..endpoint.impl.impl_utils import execute_with_transaction, get_db_space_impl
        from ..db.sparql_sql.entity_lock import lock_entities

        async def op(transaction):
            await lock_entities(transaction.connection, sorted(set(lock_keys)))
            db = await get_db_space_impl(self.space_manager, space_id)
            return await work(transaction, db.db_ops)
        return await execute_with_transaction(self.space_manager, space_id, op)

    async def upsert(self, backend, space_id: str, graph_id: str, kind: str,
                     payload: BySubject) -> UpsertPlan:
        """Validate, lock the roots, read what is stored, write the difference.
        Raises PrototypeRequestInvalid (nothing written)."""
        roots = [s for s, p in payload.items() if {ENTITY_PROTO, FRAME_PROTO} & _types(p)]
        # Early validation (no lock needed for a malformed request).
        plan_upsert(kind, payload, graph_id, Stored(
            existing_frame_protos={_one(p, EDGE_DEST) for p in payload.values()
                                   if EDGE_FRAME_PROTO in _types(p)}))
        all_quads = [(URIRef(s), URIRef(p), o, URIRef(graph_id))
                     for s, props in payload.items() for p, vals in props.items() for o in vals]
        from ..endpoint.impl.impl_utils import get_db_space_impl
        ops = (await get_db_space_impl(self.space_manager, space_id)).db_ops
        if hasattr(ops, "precommit_terms"):          # issues/358
            await ops.precommit_terms(space_id, all_quads)

        async def work(transaction, db_ops):
            stored = await self.load_stored(backend, space_id, graph_id, kind, payload)
            plan = plan_upsert(kind, payload, graph_id, stored)
            if plan.remove:
                await db_ops.remove_rdf_quads_batch(space_id, plan.remove, auto_commit=False,
                                                    transaction=transaction)
            if plan.add:
                await db_ops.add_rdf_quads_batch(space_id, plan.add, auto_commit=False,
                                                 transaction=transaction)
            return plan
        return await self._run_locked(space_id, roots, work)

    async def delete(self, backend, space_id: str, graph_id: str, kind: str, uri: str,
                     force: bool = False) -> Dict[str, Any]:
        """Delete a prototype and what it owns. Returns {status, deleted, referenced_by}.

        An ENTITY prototype owns only itself and its frame edges: deleting it
        never deletes frame prototypes (a library of their own, possibly shared)
        — there is deliberately no cascade. A FRAME prototype owns its slot edges
        and slot prototypes; it is refused while entity prototypes link to it,
        unless `force`, which removes those links too. Types and instance data
        (KGEntity / KGFrame / KGSlot) are never touched."""

        async def work(transaction, db_ops):
            root = await self._triples_of(backend, space_id, graph_id, [uri])
            want = ENTITY_PROTO if kind == "entity" else FRAME_PROTO
            if want not in _types(root.get(uri, {})):
                return {"status": "not_found", "deleted": [], "referenced_by": []}
            subjects: Set[str] = {uri}
            referenced_by: List[str] = []
            if kind == "frame":
                refs = await self._select(backend, space_id, referencing_entities_query(graph_id, [uri]))
                referenced_by = sorted({r["ep"]["value"] for r in refs})
                if referenced_by and not force:
                    return {"status": "refused", "deleted": [], "referenced_by": referenced_by}
                subjects |= {r["e"]["value"] for r in refs}           # force: unlink them too
                rows = await self._select(backend, space_id, owned_query(graph_id, [], [uri]))
                subjects |= {r["e"]["value"] for r in rows}
                subjects |= {r["sp"]["value"] for r in rows if "sp" in r}
            else:
                rows = await self._select(backend, space_id, owned_query(graph_id, [uri], []))
                subjects |= {r["e"]["value"] for r in rows}
            triples = await self._triples_of(backend, space_id, graph_id, subjects)
            g = URIRef(graph_id)
            quads = [(URIRef(s), URIRef(p), o, g) for s, props in triples.items()
                     for p, vals in props.items() for o in vals]
            if quads:
                await db_ops.remove_rdf_quads_batch(space_id, quads, auto_commit=False,
                                                    transaction=transaction)
            return {"status": "deleted", "deleted": sorted(triples), "referenced_by": referenced_by}
        return await self._run_locked(space_id, [uri], work)
