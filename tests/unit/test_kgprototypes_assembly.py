"""Assembly of KG prototype views from triples (prototype plan phase 2), without a database.

Uses the hand-built fixture in tests/fixtures/kgprototype_fixture.py: frames stored out of order, a shared slot
type, a slot type held in another graph, cardinalities, role, participation, allowed types/values, constraints.
"""
from __future__ import annotations

import pytest
from rdflib import Literal, URIRef
from rdflib.namespace import XSD

from tests.fixtures import kgprototype_fixture as F
from vitalgraph.kg_impl import kgprototypes_read_impl as R


@pytest.fixture(scope="module")
def idx():
    from vital_ai_vitalsigns.vitalsigns import VitalSigns
    VitalSigns()
    triples = [t for o in F.build_objects() for t in o.to_triples()]
    return R.index_by_subject(triples)


@pytest.fixture(scope="module")
def view(idx):
    return R.assemble_entity_prototype(idx, F.ENTITY_PROTO)


def _frame(view, fp):
    return next(f for f in view["frames"] if f["frame_prototype_uri"] == fp)


def test_entity_prototype_header(view):
    assert view["entity_prototype_uri"] == F.ENTITY_PROTO
    assert view["version"] == "3"
    assert view["entity_type"] == {"uri": F.ENTITY_TYPE, "resolved": True, "name": "Recipe",
                                   "description": "A dish and how to make it"}


def test_frames_follow_list_index_not_storage_order(view):
    assert [f["frame_prototype_uri"] for f in view["frames"]] == F.EXPECTED_FRAME_ORDER
    assert [f["list_index"] for f in view["frames"]] == [0, 1, 2]


def test_frame_cardinality_defaults(view):
    assert (_frame(view, F.P + "fp:ingredients")["min"], _frame(view, F.P + "fp:ingredients")["max"]) == (1, 1)
    assert (_frame(view, F.P + "fp:origin")["min"], _frame(view, F.P + "fp:origin")["max"]) == (0, 1)
    steps = _frame(view, F.P + "fp:steps")
    assert (steps["min"], steps["max"]) == (1, None)          # absent max = unbounded


def test_slots_follow_sequence_with_their_constraints(view):
    ing = _frame(view, F.P + "fp:ingredients")
    assert [s["slot_prototype_uri"] for s in ing["slots"]] == [F.P + "sp:ing-text", F.P + "sp:ing-qty",
                                                                F.P + "sp:ing-unit"]
    text, qty, unit = ing["slots"]
    assert (text["sequence"], text["min"], text["max"]) == (1, 1, None)
    assert text["notes"] == "main ingredients, not garnish"
    assert (qty["min"], qty["max"]) == (1, 1)
    assert unit["allowed_values"] == ["cup", "g", "ml"]
    assert unit["slot_type"]["slot_class"] == F.CHOICE_SLOT


def test_shared_slot_type_resolves_in_both_frames(view):
    a = _frame(view, F.P + "fp:ingredients")["slots"][0]["slot_type"]
    b = _frame(view, F.P + "fp:steps")["slots"][0]["slot_type"]
    assert a == b and a["uri"] == F.P + "st:text" and a["resolved"] and a["slot_class"] == F.TEXT_SLOT


def test_entity_slot_constraints_and_a_foreign_slot_type(view):
    origin = _frame(view, F.P + "fp:origin")
    cook, place = origin["slots"]
    assert cook["allowed_entity_types"] == sorted([F.P + "et:person", F.P + "et:org"])
    assert cook["participation"].endswith("KGParticipationType_SOURCE")
    assert cook["role"] == F.P + "role:author"
    assert place["slot_type"] == {"uri": F.FOREIGN_SLOT_TYPE, "resolved": False}
    assert place["constraints"] == '{"maxLength": 80}'
    assert origin["arity"] == 1                                # the cook slot is entity-valued
    assert origin["arity_complete"] is False                   # the foreign slot type could not be checked
    assert _frame(view, F.P + "fp:steps")["arity_complete"] is True


def test_frame_prototype_on_its_own(idx):
    v = R.assemble_frame_prototype(idx, F.P + "fp:steps")
    assert v["frame_type"]["uri"] == F.P + "ft:steps" and v["frame_type"]["resolved"]
    assert [s["slot_prototype_uri"] for s in v["slots"]] == [F.P + "sp:steps-text"]
    assert v["arity"] == 0


def test_subjects_are_the_prototype_objects_and_resolved_types_only(idx, view):
    subjects = set(R.prototype_subjects(idx, view))
    assert F.ENTITY_PROTO in subjects and F.ENTITY_TYPE in subjects
    assert {F.P + "fe:ingredients", F.P + "se:origin-cook", F.P + "sp:origin-cook", F.P + "st:cook"} <= subjects
    assert F.FOREIGN_SLOT_TYPE not in subjects                 # not in this graph
    assert F.P + "doc:recipe-guide" not in subjects            # documentation is a separate field


def test_bindings_become_typed_terms_once():
    rows = [
        {"s": {"type": "uri", "value": "urn:s"}, "p": {"type": "uri", "value": "urn:p"},
         "o": {"type": "literal", "value": "2", "datatype": str(XSD.int)}},
        {"s": {"type": "uri", "value": "urn:s"}, "p": {"type": "uri", "value": "urn:p"},
         "o": {"type": "literal", "value": "2", "datatype": str(XSD.int)}},
        {"s": {"type": "uri", "value": "urn:s"}, "p": {"type": "uri", "value": "urn:q"},
         "o": {"type": "literal", "value": "chat", "xml:lang": "fr"}},
        {"s": {"type": "uri", "value": "urn:s"}, "p": {"type": "uri", "value": "urn:r"},
         "o": {"type": "uri", "value": "urn:o"}},
    ]
    t = R.bindings_to_triples(rows)
    assert len(t) == 3
    assert t[0][2] == Literal("2", datatype=XSD.int)
    assert t[1][2] == Literal("chat", lang="fr")
    assert t[2][2] == URIRef("urn:o")


def test_every_query_is_scoped_to_the_graph():
    g = "urn:test:acct:7:types"
    for q in (R.subjects_query(g, "entity", ["urn:a"]), R.subjects_query(g, "frame", ["urn:b"]),
              R.triples_query(g, ["urn:s"]),
              R.by_type_query(g, R.ENTITY_PROTO, R.HAS_ENTITY_TYPE, ["urn:t"]),
              R.list_query(g, R.FRAME_PROTO, 10, 0), R.count_query(g, R.FRAME_PROTO),
              R.documentation_query(g, ["urn:t"])):
        assert f"GRAPH <{g}>" in q


def test_search_query_scores_types_and_joins_their_prototypes():
    q = R.search_query("urn:g:1", "frame", 'buy "goods" \\ now', "hybrid", 5)
    assert "GRAPH <urn:g:1>" in q
    assert "vg:hybridSearch(?type, \"buy \\\"goods\\\" \\\\ now\", \"kgtype_default\", 0.5)" in q
    assert f"?proto <{R.HAS_FRAME_TYPE}> ?type" in q and f"<{R.FRAME_PROTO}>" in q
    assert "LIMIT 5" in q
    e = R.search_query("urn:g:1", "entity", "recipe", "fts", 3)
    assert "vg:textSearch(?type, \"recipe\", \"kgtype_default\")" in e
    assert f"?proto <{R.HAS_ENTITY_TYPE}> ?type" in e


def test_name_search_query_needs_every_word_and_escapes():
    q = R.name_search_query("urn:g:1", "frame", 'Buy  "Goods"', 7)
    assert "GRAPH <urn:g:1>" in q
    assert 'CONTAINS(LCASE(STR(?name)), "buy") && CONTAINS(LCASE(STR(?name)), "\\"goods\\"")' in q
    assert f"?proto <{R.HAS_FRAME_TYPE}> ?type" in q and "LIMIT 7" in q
    assert "vg:" not in q   # no search function: works in any space


def test_search_falls_back_to_names_without_the_type_index():
    import asyncio

    seen = []

    class Reader(R.KGPrototypesReadImpl):
        def __init__(self, indexed):
            super().__init__()
            self.indexed = indexed

        async def has_type_search(self, backend, space_id, mode):
            return self.indexed

        async def _select(self, backend, space_id, query):
            seen.append(query)
            return [{"proto": {"value": "urn:p"}, "type": {"value": "urn:t"}, "name": {"value": "Buy"}}]

    hits, mode = asyncio.run(Reader(False).search(None, "sp", "urn:g", "frame", "buy", "hybrid", 5))
    assert mode == "name" and "vg:hybridSearch" not in seen[-1] and "CONTAINS" in seen[-1]
    assert hits == [{"prototype_uri": "urn:p", "type_uri": "urn:t", "type_name": "Buy", "score": None}]
    _, mode = asyncio.run(Reader(True).search(None, "sp", "urn:g", "frame", "buy", "fts", 5))
    assert mode == "fts" and "vg:textSearch" in seen[-1]
