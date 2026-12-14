"""Planning a KG prototype write (prototype plan phase 3), without a database.

`plan_upsert(kind, payload, graph, stored)` validates the request and computes the quads to add and remove for each
root's OWNED set: a frame prototype owns itself, its slot edges and slot prototypes; an entity prototype owns itself
and its frame edges, never the (shareable) frame prototypes; types are never written.
"""
from __future__ import annotations

import asyncio
import copy

import pytest
from rdflib import Literal, URIRef
from rdflib.namespace import XSD

from tests.fixtures import kgprototype_fixture as F
from vitalgraph.kg_impl import kgprototypes_write_impl as W
from vitalgraph.kg_impl.kgprototypes_read_impl import (
    EDGE_DEST, EDGE_SOURCE, ENTITY_SLOT_CLASS, FRAME_PROTO, LIST_INDEX, MAX_CARD, MIN_CARD, SLOT_PROTO,
    SLOT_SEQUENCE, ALLOWED_VALUES, VITALTYPE, index_by_subject)

KG = "http://vital.ai/ontology/haley-ai-kg#"


@pytest.fixture(scope="module")
def objs():
    from vital_ai_vitalsigns.vitalsigns import VitalSigns
    VitalSigns()
    return F.build_objects()


def _payload(objs, keep):
    from vitalgraph.utils.data_format_utils import batch_graphobjects_to_quads
    chosen = [o for o in objs if keep(str(o.URI))]
    quads = asyncio.run(batch_graphobjects_to_quads(chosen, F.GRAPH))
    return {s: {p: list(v) for p, v in props.items()}
            for s, props in index_by_subject([q[:3] for q in quads]).items()}


def _is_proto(u):
    return any(k in u for k in (":ep:", ":fe:", ":fp:", ":se:", ":sp:"))


def _frame_only(fp_key):
    fp = F.P + "fp:" + fp_key
    def keep(u):
        return u == fp or (":se:" in u or ":sp:" in u) and u.split(":")[-1].startswith(
            {"ingredients": "ing-", "origin": "origin-", "steps": "steps-"}[fp_key])
    return keep


def _stored_from(payload, frame_edges=None, slot_edges=None, owners=None, frames=(), classes=None):
    st = W.Stored()
    st.triples = copy.deepcopy(payload)
    st.frame_edges_of = frame_edges or {}
    st.slot_edges_of = slot_edges or {}
    st.slot_proto_owner = owners or {}
    st.existing_frame_protos = set(frames)
    st.slot_type_class = classes or {}
    return st


def test_new_entity_prototype_with_its_frames_adds_everything(objs):
    payload = _payload(objs, _is_proto)
    plan = W.plan_upsert("entity", payload, F.GRAPH, W.Stored())
    assert plan.roots[0] == F.ENTITY_PROTO and set(plan.roots[1:]) == set(F.FRAMES)
    assert set(plan.created_roots) == {F.ENTITY_PROTO, *F.FRAMES}
    assert not plan.remove
    assert {str(q[0]) for q in plan.add} == set(payload)                  # every requested object, nothing else
    assert all(str(q[3]) == F.GRAPH for q in plan.add)


def test_the_same_request_again_changes_nothing(objs):
    payload = _payload(objs, _frame_only("ingredients"))
    fp = F.P + "fp:ingredients"
    edges = [s for s in payload if ":se:" in s]
    stored = _stored_from(payload, slot_edges={fp: edges}, owners={F.P + "sp:" + e.split(":")[-1]: fp for e in edges})
    plan = W.plan_upsert("frame", payload, F.GRAPH, stored)
    assert not plan.changed and plan.created_roots == []


def test_an_update_writes_only_the_difference_and_drops_a_removed_slot(objs):
    full = _payload(objs, _frame_only("ingredients"))
    fp = F.P + "fp:ingredients"
    edges = [s for s in full if ":se:" in s]
    stored = _stored_from(full, slot_edges={fp: edges})
    new = copy.deepcopy(full)
    for k in [F.P + "se:ing-unit", F.P + "sp:ing-unit"]:                  # remove a slot
        del new[k]
    new[F.P + "se:ing-qty"][MAX_CARD] = [Literal(5, datatype=XSD.int)]   # change a cardinality
    plan = W.plan_upsert("frame", new, F.GRAPH, stored)
    removed_subjects = {str(q[0]) for q in plan.remove}
    assert {F.P + "se:ing-unit", F.P + "sp:ing-unit"} <= removed_subjects
    assert {str(q[0]) for q in plan.add} == {F.P + "se:ing-qty"}
    assert [str(q[2]) for q in plan.add if str(q[1]) == MAX_CARD] == ["5"]
    assert F.P + "st:unit" not in removed_subjects                       # the slot TYPE is never touched


def test_an_entity_update_does_not_own_its_frame_prototypes(objs):
    payload = _payload(objs, lambda u: u == F.ENTITY_PROTO or ":fe:" in u)
    stored = _stored_from(payload, frame_edges={F.ENTITY_PROTO: [s for s in payload if ":fe:" in s]},
                          frames=F.FRAMES)
    new = copy.deepcopy(payload)
    del new[F.P + "fe:steps"]                                            # unlink one frame
    plan = W.plan_upsert("entity", new, F.GRAPH, stored)
    assert {str(q[0]) for q in plan.remove} == {F.P + "fe:steps"}        # the edge, not the frame prototype


def test_frame_edges_must_point_at_known_frame_prototypes(objs):
    payload = _payload(objs, lambda u: u == F.ENTITY_PROTO or ":fe:" in u)
    with pytest.raises(W.PrototypeRequestInvalid) as ei:
        W.plan_upsert("entity", payload, F.GRAPH, W.Stored())            # frames neither sent nor stored
    assert len([e for e in ei.value.errors if "is not a frame prototype" in e]) == 3


def test_every_problem_is_reported_and_nothing_planned(objs):
    payload = _payload(objs, _frame_only("ingredients"))
    payload[F.P + "se:ing-qty"][SLOT_SEQUENCE] = [Literal(1, datatype=XSD.int)]     # duplicate sequence
    payload[F.P + "se:ing-text"][MIN_CARD] = [Literal(3, datatype=XSD.int)]         # min > max? (max unset: ok)
    payload[F.P + "se:ing-qty"][MIN_CARD] = [Literal(2, datatype=XSD.int)]          # min 2 > max 1
    payload[F.P + "se:ing-text"][ALLOWED_VALUES] = [Literal("x")]                   # values on a text slot
    payload[F.P + "st:text"] = {VITALTYPE: [URIRef(KG + "KGSlotType")]}             # a type in the payload
    stored = W.Stored(slot_type_class={F.P + "st:text": KG + "KGTextSlot"},
                      slot_proto_owner={F.P + "sp:ing-unit": F.P + "fp:other"})     # owned elsewhere
    with pytest.raises(W.PrototypeRequestInvalid) as ei:
        W.plan_upsert("frame", payload, F.GRAPH, stored)
    errs = " | ".join(ei.value.errors)
    assert "slot sequence 1 also used" in errs
    assert "min cardinality 2 > max 1" in errs
    assert "allowed values / taxonomy only apply" in errs
    assert "is not part of a frame prototype" in errs
    assert "already belongs to frame prototype" in errs


def test_one_root_per_request(objs):
    payload = _payload(objs, lambda u: ":fp:" in u)                     # three frame prototypes
    with pytest.raises(W.PrototypeRequestInvalid, match="exactly one KGFrameProtoType"):
        W.plan_upsert("frame", payload, F.GRAPH, W.Stored())


def test_an_orphan_slot_prototype_is_refused(objs):
    payload = _payload(objs, _frame_only("steps"))
    del payload[F.P + "se:steps-text"]
    with pytest.raises(W.PrototypeRequestInvalid, match="destination of exactly one slot edge"):
        W.plan_upsert("frame", payload, F.GRAPH, W.Stored())


def test_literal_forms_compare_equal():
    assert W.term_key(Literal("a")) == W.term_key(Literal("a", datatype=XSD.string))
    assert W.term_key(Literal("a", lang="en")) != W.term_key(Literal("a"))
    assert W.term_key(URIRef("urn:a")) != W.term_key(Literal("urn:a"))
