"""`/objects` writes to KG prototype objects take the prototype's entity lock.

The prototype API (`/kgprototypes`) locks each prototype ROOT (entity or frame prototype) and replaces what the root
owns. `/objects` wrote the same objects without that lock, so a slot edge written through `/objects` could interleave
with a prototype upsert. Now `/objects` create, update and delete lock the root that owns each prototype object, by
the prototype API's ownership rules; other objects are locked exactly as before.
"""
from __future__ import annotations

import logging

import pytest
from rdflib import Literal, URIRef

from vitalgraph.endpoint.impl import impl_utils, objects_impl
from vitalgraph.endpoint.impl.objects_impl import _prototype_roots

VC = "http://vital.ai/ontology/vital-core#"
KG = "http://vital.ai/ontology/haley-ai-kg#"
G = URIRef("urn:g")


def obj(uri, cls, **edge):
    q = [(URIRef(uri), URIRef(VC + "vitaltype"), URIRef(KG + cls), G)]
    if "src" in edge:
        q.append((URIRef(uri), URIRef(VC + "hasEdgeSource"), URIRef(edge["src"]), G))
    if "dst" in edge:
        q.append((URIRef(uri), URIRef(VC + "hasEdgeDestination"), URIRef(edge["dst"]), G))
    return q


def test_roots_follow_the_prototype_api_ownership():
    quads = (obj("urn:ep", "KGEntityProtoType") + obj("urn:fe", "Edge_hasKGFrameProtoType", src="urn:ep2", dst="urn:fp")
             + obj("urn:se", "Edge_hasKGSlotProtoType", src="urn:fp3", dst="urn:sp1")
             + obj("urn:sp1", "KGSlotProtoType") + obj("urn:sp2", "KGSlotProtoType")
             + obj("urn:t", "KGSlotType") + obj("urn:e", "KGEntity"))
    roots, unresolved = _prototype_roots(quads)
    assert roots == {"urn:ep", "urn:ep2", "urn:fp3"}
    assert unresolved == {"urn:sp2"}          # its slot edge is not in the request: looked up in the graph


def test_ordinary_objects_have_no_prototype_roots():
    assert _prototype_roots(obj("urn:e", "KGEntity") + obj("urn:t", "KGFrameType")) == (set(), set())


@pytest.fixture
def harness(monkeypatch):
    events = []

    class Ops:
        async def precommit_terms(self, *a):
            return 0

        async def add_rdf_quads_batch(self, space_id, quads, **k):
            events.append(("insert", len(quads)))
            return len(quads)

        async def remove_rdf_quads_batch(self, space_id, quads, **k):
            events.append(("delete", len(quads)))
            return len(quads)

    class DB:
        db_ops = Ops()

    async def get_db_space_impl(*a):
        return DB()

    class Tx:
        connection = object()

    async def execute_with_transaction(sm, space_id, op):
        events.append(("begin",))
        r = await op(Tx())
        events.append(("commit",))
        return r

    async def lock_entities(conn, keys):
        events.append(("lock", sorted(keys)))

    async def no_conflicts(*a, **k):
        return []

    state = {"quads": []}

    async def to_quads(objs, graph_id):
        return state["quads"]

    async def existing(*a, **k):
        return state["stored"]

    monkeypatch.setattr(impl_utils, "get_db_space_impl", get_db_space_impl)
    monkeypatch.setattr(objects_impl, "execute_with_transaction", execute_with_transaction)
    monkeypatch.setattr(objects_impl, "batch_check_subject_uri_conflicts", no_conflicts)
    monkeypatch.setattr(objects_impl, "batch_graphobjects_to_quads", to_quads)
    monkeypatch.setattr(objects_impl, "batch_get_existing_quads_for_uris", existing)
    monkeypatch.setattr(objects_impl, "get_existing_quads_for_uris", existing)
    import vitalgraph.db.sparql_sql.entity_lock as el
    monkeypatch.setattr(el, "lock_entities", lock_entities)
    impl = objects_impl.ObjectsImpl.__new__(objects_impl.ObjectsImpl)
    impl.space_manager = object()
    impl.logger = logging.getLogger("t")
    return impl, events, state


class _O:
    def __init__(self, uri):
        self.URI = uri


async def test_create_of_a_slot_edge_locks_its_frame_prototype(harness):
    impl, events, state = harness
    state["quads"] = obj("urn:se", "Edge_hasKGSlotProtoType", src="urn:fp", dst="urn:sp") + obj("urn:sp", "KGSlotProtoType")
    await impl.create_objects_batch("sp", [_O("urn:se"), _O("urn:sp")], "urn:g")
    kinds = [e[0] for e in events]
    assert ("lock", ["urn:fp"]) in events and kinds.index("lock") < kinds.index("insert")


async def test_create_of_ordinary_objects_takes_no_lock(harness):
    impl, events, state = harness
    state["quads"] = obj("urn:e", "KGEntity")
    await impl.create_objects_batch("sp", [_O("urn:e")], "urn:g")
    assert not [e for e in events if e[0] == "lock"]


async def test_update_of_a_frame_edge_locks_its_entity_prototype(harness):
    impl, events, state = harness
    state["quads"] = obj("urn:fe", "Edge_hasKGFrameProtoType", src="urn:ep", dst="urn:fp")
    state["stored"] = obj("urn:fe", "Edge_hasKGFrameProtoType", src="urn:ep", dst="urn:fp")
    await impl.update_objects_batch("sp", [_O("urn:fe")], "urn:g")
    lock = next(e for e in events if e[0] == "lock")
    assert "urn:ep" in lock[1] and "urn:fe" in lock[1]


async def test_delete_of_a_frame_prototype_locks_it_and_rereads_under_the_lock(harness):
    impl, events, state = harness
    state["stored"] = obj("urn:fp", "KGFrameProtoType")
    n = await impl.delete_objects("sp", ["urn:fp"], "urn:g")
    kinds = [e[0] for e in events]
    assert n == 1 and ("lock", ["urn:fp"]) in events and kinds.index("lock") < kinds.index("delete")


async def test_delete_of_ordinary_objects_takes_no_lock(harness):
    impl, events, state = harness
    state["stored"] = obj("urn:e", "KGEntity")
    await impl.delete_objects("sp", ["urn:e"], "urn:g")
    assert not [e for e in events if e[0] == "lock"]
