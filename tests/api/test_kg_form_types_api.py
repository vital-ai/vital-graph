"""API: entity form type, the entity form-type filter, and the frame backfill.

`planning_kg_model/kg_model_plan.md` §3. `/kgentities` sets NO form type on an
entity (the ontology's KGFormType has no "entity" value) and keeps a value the
client sent. The listing filters on it. The backfill
(`scripts/backfill_kg_form_types.py`) fills frames written without one, by
STRUCTURE (Aspect when an entity or a parent frame encloses them, else
Assertion), never touching an existing value or any entity.

The backfill runs here against this module's own space only, through the
module the script drives, so the shared fixture spaces are never changed.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio

from ai_haley_kg_domain.model.KGEntity import KGEntity
from vitalgraph.db.sparql_sql.kg_form_type_backfill import backfill_space, survey_space
from vitalgraph.model.kg_form_types import (
    FORM_TYPE_PROPERTY_URI, KGFORMTYPE_ASPECT, KGFORMTYPE_ASSERTION,
    KGFORMTYPE_DYNAMIC, KGFORMTYPE_STRUCTURED,
)
from vitalgraph.model.result_status import OperationStatus

pytestmark = [pytest.mark.api, pytest.mark.asyncio(loop_scope="session")]

NS = "http://example.org/apitest/formtype/"
KG = "http://vital.ai/ontology/haley-ai-kg#"
VT = "http://vital.ai/ontology/vital-core#vitaltype"
NAME = "http://vital.ai/ontology/vital-core#hasName"
SRC = "http://vital.ai/ontology/vital-core#hasEdgeSource"
DST = "http://vital.ai/ontology/vital-core#hasEdgeDestination"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


def _uri(kind):
    return f"{NS}{kind}/{uuid.uuid4().hex[:10]}"


async def _form_types(vg_client, space_id, graph_id, uris):
    """{uri: form type} read back through SPARQL."""
    values = " ".join(f"<{u}>" for u in uris)
    q = (f"SELECT ?s ?ft WHERE {{ GRAPH <{graph_id}> {{ VALUES ?s {{ {values} }} "
         f"OPTIONAL {{ ?s <{FORM_TYPE_PROPERTY_URI}> ?ft }} }} }}")
    r = await vg_client.sparql.execute_sparql_query_get(space_id, q)
    out = {}
    for b in (r.results or {}).get("bindings", []):
        out[b["s"]["value"]] = (b.get("ft") or {}).get("value")
    return out


class TestEntityStamp:
    async def test_create_sets_no_form_type(self, vg_client, test_space, test_graph):
        e = KGEntity()
        e.URI, e.name = _uri("entity"), "No stamp"
        cr = await vg_client.kgentities.create_kgentities(
            space_id=test_space, graph_id=test_graph, objects=[e])
        assert cr.is_success, cr.error_message
        got = await _form_types(vg_client, test_space, test_graph, [str(e.URI)])
        assert got[str(e.URI)] is None

    async def test_a_client_value_is_kept(self, vg_client, test_space, test_graph):
        e = KGEntity()
        e.URI, e.name = _uri("entity"), "Dynamic one"
        e.kGFormType = KGFORMTYPE_DYNAMIC
        cr = await vg_client.kgentities.create_kgentities(
            space_id=test_space, graph_id=test_graph, objects=[e])
        assert cr.is_success, cr.error_message
        got = await _form_types(vg_client, test_space, test_graph, [str(e.URI)])
        assert got[str(e.URI)] == KGFORMTYPE_DYNAMIC

    async def test_filter_by_label_and_uri(self, vg_client, test_space, test_graph):
        word = f"ftfilter{uuid.uuid4().hex[:6]}"
        plain, dyn, st = KGEntity(), KGEntity(), KGEntity()
        plain.URI, plain.name = _uri("entity"), f"{word} plain"
        dyn.URI, dyn.name, dyn.kGFormType = _uri("entity"), f"{word} dyn", KGFORMTYPE_DYNAMIC
        st.URI, st.name, st.kGFormType = _uri("entity"), f"{word} st", KGFORMTYPE_STRUCTURED
        for e in (plain, dyn, st):
            cr = await vg_client.kgentities.create_kgentities(
                space_id=test_space, graph_id=test_graph, objects=[e])
            assert cr.is_success, cr.error_message
        for value, want in (("STRUCTURED", st), ("DYNAMIC", dyn), (KGFORMTYPE_DYNAMIC, dyn)):
            r = await vg_client.kgentities.list_kgentities(
                space_id=test_space, graph_id=test_graph, page_size=50,
                search=word, form_type=value)
            assert r.is_success, r.error_message
            assert {str(o.URI) for o in r.objects} == {str(want.URI)}, value

    async def test_a_malformed_filter_is_refused(self, vg_client, test_space, test_graph):
        r = await vg_client.kgentities.list_kgentities(
            space_id=test_space, graph_id=test_graph, page_size=10,
            form_type="x> } ; DROP")
        assert not r.is_success
        assert r.status == OperationStatus.INVALID_REQUEST


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def unstamped(vg_client, test_space, test_graph):
    """Objects written by raw SPARQL, so no create path stamps them.

        entity --hasEntityKGFrame--> top --hasKGFrame--> child
        standalone            (a frame nothing encloses)
        kept                  (a frame that already has DYNAMIC)
        bare_entity           (an entity with no form type)

    No frame carries `hasFrameGraphURI`, so the read side lists ALL of them as
    Assertions today; by structure `top` and `child` are Aspects.
    """
    u = {k: _uri(k) for k in ("entity", "top", "child", "standalone", "kept",
                              "bare_entity", "e1", "e2")}
    def obj(s, cls):
        return f"<{s}> <{VT}> <{KG}{cls}> . <{s}> <{RDF_TYPE}> <{KG}{cls}> . <{s}> <{NAME}> \"{cls}\" ."
    def edge(e, cls, s, d):
        return f"{obj(e, cls)} <{e}> <{SRC}> <{s}> . <{e}> <{DST}> <{d}> ."
    triples = " ".join([
        obj(u["entity"], "KGEntity"), obj(u["bare_entity"], "KGEntity"),
        obj(u["top"], "KGFrame"), obj(u["child"], "KGFrame"),
        obj(u["standalone"], "KGFrame"), obj(u["kept"], "KGFrame"),
        f"<{u['kept']}> <{FORM_TYPE_PROPERTY_URI}> <{KGFORMTYPE_DYNAMIC}> .",
        edge(u["e1"], "Edge_hasEntityKGFrame", u["entity"], u["top"]),
        edge(u["e2"], "Edge_hasKGFrame", u["top"], u["child"]),
    ])
    r = await vg_client.sparql.execute_sparql_update_form(
        test_space, f"INSERT DATA {{ GRAPH <{test_graph}> {{ {triples} }} }}")
    assert r.success, r.message
    return u


class TestBackfill:
    async def test_dry_run_counts_and_writes_nothing(
            self, vg_client, pg_conn, test_space, test_graph, unstamped):
        plan = await survey_space(pg_conn, test_space)
        report = await backfill_space(pg_conn, plan, apply=False)
        assert report["written_frames"] == 0
        # top + child move Assertion -> Aspect; standalone stays Assertion.
        assert report["changed"] >= 2
        got = await _form_types(vg_client, test_space, test_graph,
                                [unstamped["top"], unstamped["child"]])
        assert got == {unstamped["top"]: None, unstamped["child"]: None}

    async def test_apply_classifies_by_structure_and_keeps_existing(
            self, vg_client, pg_conn, test_space, test_graph, unstamped):
        plan = await survey_space(pg_conn, test_space)
        report = await backfill_space(pg_conn, plan, apply=True)
        assert report["written_frames"] >= 3
        got = await _form_types(vg_client, test_space, test_graph, list(unstamped.values()))
        assert got[unstamped["top"]] == KGFORMTYPE_ASPECT
        assert got[unstamped["child"]] == KGFORMTYPE_ASPECT
        assert got[unstamped["standalone"]] == KGFORMTYPE_ASSERTION
        assert got[unstamped["kept"]] == KGFORMTYPE_DYNAMIC
        # Entities are never given a form type.
        assert got[unstamped["entity"]] is None
        assert got[unstamped["bare_entity"]] is None

    async def test_frames_move_tab(self, vg_client, test_space, test_graph, unstamped):
        aspects = await vg_client.kgframes.list_kgframes(
            space_id=test_space, graph_id=test_graph, page_size=200,
            form_type=KGFORMTYPE_ASPECT)
        assertions = await vg_client.kgframes.list_kgframes(
            space_id=test_space, graph_id=test_graph, page_size=200,
            form_type=KGFORMTYPE_ASSERTION)
        a = {str(o.URI) for o in aspects.objects or []}
        s = {str(o.URI) for o in assertions.objects or []}
        assert {unstamped["top"], unstamped["child"]} <= a
        assert unstamped["standalone"] in s and unstamped["top"] not in s

    async def test_rerun_writes_nothing(self, pg_conn, test_space, unstamped):
        plan = await survey_space(pg_conn, test_space)
        report = await backfill_space(pg_conn, plan, apply=True)
        assert report["written_frames"] == 0
