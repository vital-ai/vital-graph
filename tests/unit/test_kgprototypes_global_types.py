"""A prototype's types not in its graph resolve from the global types graph.

A per-account prototype may use a global slot type held in `sp_kg_types`. The
read used to return such a type as `{uri, resolved: false}`, so its slot was
left out of `arity` and `arity_complete` was false; every client had to
resolve it and recompute. The read now looks the missing types up once in
`SP_KG_TYPES_GRAPH`, for anyone who can read the prototype.

Uses the hand-built fixture (`tests/fixtures/kgprototype_fixture.py`): its
`origin-place` slot uses `FOREIGN_SLOT_TYPE`, which is not in the fixture graph.
"""
from __future__ import annotations

import asyncio

import pytest
from rdflib import Literal, URIRef

from tests.fixtures import kgprototype_fixture as F
from vitalgraph.constants import SP_KG_TYPES, SP_KG_TYPES_GRAPH
from vitalgraph.kg_impl import kgprototypes_read_impl as R

GLOBAL_SLOT_TYPE = [
    (URIRef(F.FOREIGN_SLOT_TYPE), URIRef(R.VITALTYPE), URIRef(R.KG + "KGSlotType")),
    (URIRef(F.FOREIGN_SLOT_TYPE), URIRef(R.HAS_NAME), Literal("Location")),
    (URIRef(F.FOREIGN_SLOT_TYPE), URIRef(R.SLOT_TYPE_NAME), Literal("location")),
    (URIRef(F.FOREIGN_SLOT_TYPE), URIRef(R.SLOT_TYPE_CLASS), URIRef(R.ENTITY_SLOT_CLASS)),
]


@pytest.fixture(scope="module")
def local_triples():
    from vital_ai_vitalsigns.vitalsigns import VitalSigns
    VitalSigns()
    return [t for o in F.build_objects() for t in o.to_triples()]


class Reader(R.KGPrototypesReadImpl):
    """The SQL fetch replaced by the fixture's triples; the global lookup recorded."""

    def __init__(self, local, global_triples):
        super().__init__()
        self.local, self.global_triples, self.lookups = local, global_triples, []

    @staticmethod
    def _sql_context(backend, space_id):
        return "pool", {}

    async def _fetch_sql(self, pool, t, graph_id, kind, uris):
        return list(self.local)

    async def fetch_subjects(self, backend, space_id, graph_id, subjects):
        self.lookups.append((backend, space_id, graph_id, sorted(subjects)))
        return [t for t in self.global_triples if str(t[0]) in set(subjects)]


def _origin(view):
    return next(f for f in view["frames"] if f["frame_prototype_uri"] == F.P + "fp:origin")


def _run(reader, space="sp_account", graph=F.GRAPH, gb=True):
    async def global_backend():
        return "global-backend"
    return asyncio.run(reader.fetch("account-backend", space, graph, "entity", [F.ENTITY_PROTO],
                                    global_backend=global_backend if gb else None))


def test_a_global_slot_type_resolves_and_counts_towards_arity(local_triples):
    r = Reader(local_triples, GLOBAL_SLOT_TYPE)
    (view,), _ = _run(r)
    place = _origin(view)["slots"][1]["slot_type"]
    assert place["uri"] == F.FOREIGN_SLOT_TYPE and place["resolved"] is True
    assert place["slot_class"] == R.ENTITY_SLOT_CLASS and place["name"] == "Location"
    assert (place["space_id"], place["graph_id"]) == (SP_KG_TYPES, SP_KG_TYPES_GRAPH)
    origin = _origin(view)
    assert origin["arity"] == 2 and origin["arity_complete"] is True   # was 1 / False


def test_only_the_missing_types_are_looked_up_once_in_the_global_graph(local_triples):
    r = Reader(local_triples, GLOBAL_SLOT_TYPE)
    _run(r)
    assert r.lookups == [("global-backend", SP_KG_TYPES, SP_KG_TYPES_GRAPH, [F.FOREIGN_SLOT_TYPE])]


def test_a_local_type_is_not_marked_global(local_triples):
    (view,), _ = _run(Reader(local_triples, GLOBAL_SLOT_TYPE))
    cook = _origin(view)["slots"][0]["slot_type"]
    assert cook["resolved"] is True and "space_id" not in cook
    assert "space_id" not in view["entity_type"]


def test_results_hold_the_prototype_graphs_own_objects_only(local_triples):
    _, triples = _run(Reader(local_triples, GLOBAL_SLOT_TYPE))
    assert triples and F.FOREIGN_SLOT_TYPE not in {str(t[0]) for t in triples}


def test_a_type_found_nowhere_stays_unresolved(local_triples):
    (view,), _ = _run(Reader(local_triples, []))
    assert _origin(view)["slots"][1]["slot_type"] == {"uri": F.FOREIGN_SLOT_TYPE, "resolved": False}
    assert _origin(view)["arity_complete"] is False


def test_without_a_global_backend_nothing_is_looked_up(local_triples):
    r = Reader(local_triples, GLOBAL_SLOT_TYPE)
    (view,), _ = _run(r, gb=False)
    assert r.lookups == [] and _origin(view)["slots"][1]["slot_type"]["resolved"] is False


def test_the_global_graph_itself_does_not_look_itself_up(local_triples):
    r = Reader(local_triples, GLOBAL_SLOT_TYPE)
    _run(r, space=SP_KG_TYPES, graph=SP_KG_TYPES_GRAPH)
    assert r.lookups == []


def test_a_failed_global_lookup_still_answers(local_triples):
    class Failing(Reader):
        async def fetch_subjects(self, *a, **k):
            raise RuntimeError("sp_kg_types unavailable")
    (view,), triples = _run(Failing(local_triples, GLOBAL_SLOT_TYPE))
    assert _origin(view)["slots"][1]["slot_type"]["resolved"] is False and triples


def test_nothing_missing_means_no_lookup(local_triples):
    local = [t for t in local_triples if str(t[1]) != R.HAS_SLOT_TYPE or str(t[2]) != F.FOREIGN_SLOT_TYPE]
    r = Reader(local, GLOBAL_SLOT_TYPE)
    _run(r)
    assert r.lookups == []


def test_unresolved_type_uris():
    idx = {"urn:a": {R.HAS_SLOT_TYPE: [URIRef("urn:t1"), URIRef("urn:t2")]},
           "urn:t1": {R.HAS_NAME: [Literal("x")]}}
    assert R.unresolved_type_uris(idx) == ["urn:t2"]
