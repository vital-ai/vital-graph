"""Subjects new to the space skip the existing-row probes; derived tables stay exact.

Write-performance plan P1.1. A bulk write learns from its term insert's
RETURNING which terms it created. A subject whose term it created is new to the
space: no stored quad, edge row or derived row can name it. For such subjects
the edge rows are built from the write's own quads, and when EVERY touched
subject is new, `frame_slot` and `entity_slot_sort` skip their edge-table
probes and pre-delete.

Newness is never taken from the caller. A client may point an edge at an object
before writing that object, and may reuse an object's URI under another entity
or graph. Each case below ends with every derived table compared row for row
against a from-scratch rebuild of the same quads, and two pin the mechanism:

* a brand-new entity graph takes the fast path (the probes are not called);
* an edge stored before its destination object is written makes that object
  NOT new, and a version of the check that trusted "every term is new" would
  lose the earlier frame's `frame_slot` row, which the last test demonstrates.
"""

from __future__ import annotations

import pytest
from rdflib import Literal, URIRef

from .conftest import skip_no_infra

from vitalgraph.kg_impl.kg_backend_utils import create_backend_adapter
from vitalgraph.db.sparql_sql.space_names import space_prefix

pytestmark = [
    pytest.mark.integration,
    skip_no_infra,
    pytest.mark.asyncio(loop_scope="session"),
]

KG = "http://vital.ai/ontology/haley-ai-kg#"
CORE = "http://vital.ai/ontology/vital-core#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
EX = "http://example.org/new-subject-sync/"

DERIVED = ("edge", "frame_slot", "entity_slot_sort", "entity_prop_sort",
           "frame_prop_sort")


class _Obj:
    def __init__(self, triples):
        self._triples = triples

    def to_triples(self):
        return self._triples


class _G:
    """An entity graph under construction; every subject names the entity."""

    def __init__(self, entity: str):
        self.entity = entity
        self.subjects: dict = {}
        self.add(entity, RDF_TYPE, URIRef(f"{KG}KGEntity"))
        self.add(entity, f"{KG}hasKGEntityType", URIRef(f"{EX}LeadType"))
        self.add(entity, f"{CORE}hasName", Literal(f"name of {entity}"))

    def add(self, s, p, o):
        self.subjects.setdefault(s, []).append((URIRef(s), URIRef(p), o))

    def edge(self, e, vitaltype, src, dst):
        self.add(e, f"{CORE}vitaltype", URIRef(f"{KG}{vitaltype}"))
        self.add(e, f"{CORE}hasEdgeSource", URIRef(src))
        self.add(e, f"{CORE}hasEdgeDestination", URIRef(dst))

    def frame(self, f):
        self.add(f, RDF_TYPE, URIRef(f"{KG}KGFrame"))
        self.add(f, f"{KG}hasKGFrameType", URIRef(f"{EX}DecisionFrame"))
        self.edge(f"{f}/e_ef", "Edge_hasEntityKGFrame", self.entity, f)

    def slot(self, s, value):
        self.add(s, f"{KG}hasKGSlotType", URIRef(f"{EX}SlotType"))
        self.add(s, f"{KG}hasTextSlotValue", Literal(value))

    def objects(self):
        member = f"{KG}hasKGGraphURI"
        for s in list(self.subjects):
            self.add(s, member, URIRef(self.entity))
        return [_Obj(t) for t in self.subjects.values()]


def _simple(p: str) -> _G:
    """Entity, frame, two slots, and the edges between them."""
    g = _G(f"{p}entity")
    g.frame(f"{p}frame")
    for n in ("a", "b"):
        g.slot(f"{p}slot_{n}", f"value {n}")
        g.edge(f"{p}e_slot_{n}", "Edge_hasKGSlot", f"{p}frame", f"{p}slot_{n}")
    return g


async def _snapshot(conn, space: str) -> dict:
    return {name: sorted(r[0] for r in await conn.fetch(
                f"SELECT to_jsonb(x)::text FROM {space_prefix(space)}_{name} x"))
            for name in DERIVED}


async def _derived_vs_rebuild(pool, space: str):
    from vitalgraph.db.sparql_sql.sync_edge_table import resync_edge_table
    from vitalgraph.db.sparql_sql.sync_frame_slot_table import resync_frame_slot_table
    from vitalgraph.db.sparql_sql.sync_entity_slot_sort import resync_entity_slot_sort
    from vitalgraph.db.sparql_sql.sync_entity_prop_sort import resync_entity_prop_sort
    from vitalgraph.db.sparql_sql.sync_frame_prop_sort import resync_frame_prop_sort

    async with pool.acquire() as c:
        live = await _snapshot(c, space)
        tr = c.transaction()
        await tr.start()
        try:
            await resync_edge_table(c, space)
            await resync_frame_slot_table(c, space)
            await resync_entity_slot_sort(c, space)
            await resync_entity_prop_sort(c, space)
            await resync_frame_prop_sort(c, space)
            rebuilt = await _snapshot(c, space)
        finally:
            await tr.rollback()
    return live, rebuilt


async def _assert_derived_exact(pool, space: str):
    live, rebuilt = await _derived_vs_rebuild(pool, space)
    for name in DERIVED:
        assert live[name] == rebuilt[name], (
            f"{space_prefix(space)}_{name} differs from a rebuild of the same quads:\n"
            f"  live    {live[name]}\n  rebuilt {rebuilt[name]}")
    assert any(live[n] for n in DERIVED), "the fixture derived nothing at all"


@pytest.fixture
def upsert(test_space, space_impl):
    adapter = create_backend_adapter(space_impl)

    async def _do(graph_uri: str, g: _G):
        assert await adapter.upsert_objects_atomic(
            test_space, graph_uri, [g.entity], g.objects()) is True
    return _do


@pytest.fixture
def probes(monkeypatch):
    """Count calls of the probes the new-subject path replaces."""
    from vitalgraph.db.sparql_sql import sync_entity_slot_sort as ess
    from vitalgraph.db.sparql_sql import sync_frame_slot_table as fs
    calls = {"edge_owners": 0, "ess_before_delete": 0, "frame_roots": 0}

    def spy(mod, name, key):
        orig = getattr(mod, name)

        async def wrapped(*a, **kw):
            calls[key] += 1
            return await orig(*a, **kw)
        monkeypatch.setattr(mod, name, wrapped)

    spy(fs, "_edge_owners", "edge_owners")
    spy(ess, "sync_entity_slot_sort_before_delete", "ess_before_delete")
    spy(ess, "_frame_roots", "frame_roots")
    return calls


async def test_a_new_entity_graph_takes_the_fast_path(upsert, probes, test_space, pg_pool):
    p = f"{EX}t1/"
    await upsert(f"{p}graph", _simple(p))
    assert probes == {"edge_owners": 0, "ess_before_delete": 0, "frame_roots": 0}, (
        f"a write of subjects all new to the space still ran the probes: {probes}")
    await _assert_derived_exact(pg_pool, test_space)


async def test_a_reupsert_takes_the_full_path(upsert, probes, test_space, pg_pool):
    p = f"{EX}t2/"
    await upsert(f"{p}graph", _simple(p))
    probes.update(edge_owners=0, ess_before_delete=0, frame_roots=0)
    g = _simple(p)
    g.subjects[f"{p}slot_a"][1] = (URIRef(f"{p}slot_a"), URIRef(f"{KG}hasTextSlotValue"),
                                   Literal("changed"))
    await upsert(f"{p}graph", g)
    assert probes["edge_owners"] > 0, "a rewrite of stored subjects skipped the probes"
    await _assert_derived_exact(pg_pool, test_space)


def _dangling_pair(p: str):
    """Entity A's frame has a slot edge to `slot_x`, which A does not write.
    Entity B later writes `slot_x` as one of its own subjects."""
    a = _G(f"{p}A")
    a.frame(f"{p}A/frame")
    a.slot(f"{p}A/slot", "a's own slot")
    a.edge(f"{p}A/e_slot", "Edge_hasKGSlot", f"{p}A/frame", f"{p}A/slot")
    a.edge(f"{p}A/e_dangle", "Edge_hasKGSlot", f"{p}A/frame", f"{p}slot_x")

    b = _G(f"{p}B")
    b.frame(f"{p}B/frame")
    b.slot(f"{p}slot_x", "written later, by B")
    return a, b


async def test_an_edge_stored_before_its_destination_makes_it_not_new(
        upsert, probes, test_space, pg_pool):
    p = f"{EX}t3/"
    a, b = _dangling_pair(p)
    await upsert(f"{p}graph", a)
    probes.update(edge_owners=0, ess_before_delete=0, frame_roots=0)
    await upsert(f"{p}graph", b)
    assert probes["edge_owners"] > 0, (
        "slot_x was named by A's stored edge, so B's write is not all-new")
    async with pg_pool.acquire() as c:
        n = await c.fetchval(
            f"SELECT count(*) FROM {space_prefix(test_space)}_frame_slot fs "
            f"JOIN {space_prefix(test_space)}_term f ON f.term_uuid = fs.frame_uuid "
            f"JOIN {space_prefix(test_space)}_term s ON s.term_uuid = fs.slot_uuid "
            f"WHERE f.term_text = $1 AND s.term_text = $2", f"{p}A/frame", f"{p}slot_x")
    assert n == 1, "A's frame did not get its frame_slot row for the slot B wrote"
    await _assert_derived_exact(pg_pool, test_space)


async def test_trusting_every_term_as_new_would_lose_a_row(
        upsert, test_space, pg_pool, monkeypatch):
    """The scenario above is sensitive to the check: report every term of the
    batch as new (what trusting "the entity has no members" amounts to) and
    A's frame_slot row for slot_x is never derived."""
    from vitalgraph.db.sparql_sql import bulk_load
    p = f"{EX}t4/"
    a, b = _dangling_pair(p)
    await upsert(f"{p}graph", a)

    orig = bulk_load._insert_terms_unnest

    async def every_term_new(conn, t, term_args, new_terms_out):
        await orig(conn, t, term_args, new_terms_out)
        if new_terms_out is not None:
            new_terms_out.update(r[0] for r in term_args)
    monkeypatch.setattr(bulk_load, "_insert_terms_unnest", every_term_new)
    await upsert(f"{p}graph", b)
    monkeypatch.undo()

    live, rebuilt = await _derived_vs_rebuild(pg_pool, test_space)
    assert live["frame_slot"] != rebuilt["frame_slot"], (
        "with every term reported new the derived tables still matched, so this "
        "scenario no longer exercises the newness check")
    # Leave the shared space exact for the tests after this one.
    async with pg_pool.acquire() as c:
        from vitalgraph.db.sparql_sql.sync_frame_slot_table import resync_frame_slot_table
        from vitalgraph.db.sparql_sql.sync_entity_slot_sort import resync_entity_slot_sort
        await resync_frame_slot_table(c, test_space)
        await resync_entity_slot_sort(c, test_space)


async def test_the_same_uris_in_a_second_graph(upsert, test_space, pg_pool):
    p = f"{EX}t5/"
    await upsert(f"{p}graph1", _simple(p))
    await upsert(f"{p}graph2", _simple(p))
    await _assert_derived_exact(pg_pool, test_space)


async def test_a_new_edge_to_an_existing_slot(upsert, probes, test_space, pg_pool):
    """Every subject of B's write is new, but its new slot edge points at a slot
    stored earlier (by A, unreachable from A's frame): the delete and the climb
    have to start from that existing destination too."""
    p = f"{EX}t6/"
    a = _G(f"{p}A")
    a.slot(f"{p}shared_slot", "stored first")
    await upsert(f"{p}graph", a)

    b = _G(f"{p}B")
    b.frame(f"{p}B/frame")
    b.edge(f"{p}B/e_slot", "Edge_hasKGSlot", f"{p}B/frame", f"{p}shared_slot")
    probes.update(edge_owners=0, ess_before_delete=0, frame_roots=0)
    await upsert(f"{p}graph", b)
    assert probes["edge_owners"] == 0 and probes["ess_before_delete"] == 0, probes
    assert probes["frame_roots"] == 1, "the stored climb did not start from the old slot"
    async with pg_pool.acquire() as c:
        n = await c.fetchval(
            f"SELECT count(*) FROM {space_prefix(test_space)}_entity_slot_sort x "
            f"JOIN {space_prefix(test_space)}_term s ON s.term_uuid = x.slot_uuid "
            f"WHERE s.term_text = $1", f"{p}shared_slot")
    assert n == 1, "the existing slot did not get its entity_slot_sort row through B"
    await _assert_derived_exact(pg_pool, test_space)
