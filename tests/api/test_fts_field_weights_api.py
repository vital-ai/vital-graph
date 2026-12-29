"""API: FTS field weights rank a name match above a description match.

`vitalgraph/db/sparql_sql/fts_weights.py`. KG type search in a fresh space gets
the default weights (name A, descriptions B) on its two mappings (base and
KGSlotType; entity and frame types use the base). In full-text mode a type whose
NAME holds the query word now outranks one whose description repeats it.
Unweighted, the description type won: each occurrence scored the same 0.1, so
two mentions beat one.

Hybrid search ignores field weights by design (its lexical arm passes equal
weights to `ts_rank_cd`); the emitted SQL is pinned in
`tests/unit/test_fts_field_weights.py`.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio

from ai_haley_kg_domain.model.KGFrameType import KGFrameType
from vitalgraph.db.sparql_sql.space_names import space_prefix
from vitalgraph.model.result_status import OperationStatus

pytestmark = [pytest.mark.api, pytest.mark.asyncio(loop_scope="session")]

NS = "http://example.org/apitest/fts_weights/"
NAME = "http://vital.ai/ontology/vital-core#hasName"
DESC = "http://vital.ai/ontology/haley-ai-kg#hasKGraphDescription"
FRAME_TYPE_DESC = "http://vital.ai/ontology/haley-ai-kg#hasKGFrameTypeDescription"
FRAME = "http://vital.ai/ontology/haley-ai-kg#KGFrameType"
SLOT = "http://vital.ai/ontology/haley-ai-kg#KGSlotType"
# A word no other type in the space contains, so only these two match.
WORD = f"zq{uuid.uuid4().hex[:10]}"


def _frame_type(name: str, description: str) -> KGFrameType:
    t = KGFrameType()
    t.URI = f"{NS}{uuid.uuid4().hex[:12]}"
    t.name = name
    t.kGraphDescription = description
    t.kGTypeVersion = "1.0"
    t.kGModelVersion = "2024.1"
    return t


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def weighted_types(vg_client, test_space, pg_conn):
    setup = await vg_client.kgtypes.setup_search(test_space)
    assert setup.is_success, setup.message

    by_name = _frame_type(f"{WORD} Frame", "A frame with a plain description.")
    by_desc = _frame_type("Other Frame", f"Mentions {WORD} here and {WORD} again.")
    cr = await vg_client.kgtypes.create_kgtypes(test_space, [by_name, by_desc])
    assert cr.is_success, cr.error_message

    # The index-sync worker indexes the types after the write returns.
    found = []
    for _ in range(120):
        r = await vg_client.kgtypes.search_types(test_space, query=WORD, search_mode="fts")
        found = [t.get("uri") for t in (r.types or [])]
        if str(by_name.URI) in found and str(by_desc.URI) in found:
            break
        await asyncio.sleep(0.5)
    assert {str(by_name.URI), str(by_desc.URI)} <= set(found), f"not indexed: {found}"
    yield {"space_id": test_space, "by_name": str(by_name.URI), "by_desc": str(by_desc.URI)}


async def _kgtype_properties(vg_client, space_id):
    r = await vg_client.search_mappings.list_mappings(space_id, index_name="kgtype_default")
    assert r.success, r.message
    return {(m.type_uri, p.property_uri): p for m in r.mappings for p in m.properties}


async def test_kgtype_mappings_get_the_default_weights(vg_client, weighted_types):
    props = await _kgtype_properties(vg_client, weighted_types["space_id"])
    assert props[(None, NAME)].weight == "A"
    assert props[(None, DESC)].weight == "B"
    assert props[(SLOT, NAME)].weight == "A"


async def test_entity_and_frame_types_use_the_base_mapping(vg_client, weighted_types):
    types = {t for t, _ in await _kgtype_properties(vg_client, weighted_types["space_id"])}
    assert types == {None, SLOT}


async def test_the_row_stores_per_weight_texts(pg_conn, weighted_types):
    table = f"{space_prefix(weighted_types['space_id'])}_fts_kgtype_default"
    row = await pg_conn.fetchrow(
        f"SELECT f.search_text, f.search_text_weighted, f.tsv::text AS tsv "
        f"FROM {table} f WHERE f.search_text LIKE $1", f"{WORD} Frame%")
    assert row is not None
    assert row["search_text_weighted"][0] == f"{WORD} Frame"
    assert row["search_text"].startswith(f"{WORD} Frame. A frame with a plain description")
    assert f"'{WORD}':1A" in row["tsv"]


async def test_full_text_ranks_the_name_match_first(vg_client, weighted_types):
    r = await vg_client.kgtypes.search_types(
        weighted_types["space_id"], query=WORD, search_mode="fts")
    assert r.is_success, r.error_message
    uris = [t.get("uri") for t in r.types]
    assert uris.index(weighted_types["by_name"]) < uris.index(weighted_types["by_desc"]), uris


async def test_weights_are_refused_unless_a_to_d(vg_client, weighted_types):
    space_id = weighted_types["space_id"]
    props = await _kgtype_properties(vg_client, space_id)
    p = props[(None, DESC)]
    bad = await vg_client.search_mappings.set_property_weight(
        space_id, p.mapping_id, p.property_id, "E")
    assert bad.status == OperationStatus.INVALID_REQUEST, bad.message
    assert (await _kgtype_properties(vg_client, space_id))[(None, DESC)].weight == "B"


async def test_a_weight_can_be_changed_and_cleared(vg_client, weighted_types):
    space_id = weighted_types["space_id"]
    p = (await _kgtype_properties(vg_client, space_id))[(None, DESC)]
    try:
        r = await vg_client.search_mappings.set_property_weight(
            space_id, p.mapping_id, p.property_id, "c")
        assert r.status == OperationStatus.UPDATED, r.message
        assert r.weight == "C"
        r = await vg_client.search_mappings.set_property_weight(
            space_id, p.mapping_id, p.property_id, None)
        assert r.status == OperationStatus.UPDATED and r.weight is None
    finally:
        await vg_client.search_mappings.set_property_weight(
            space_id, p.mapping_id, p.property_id, "B")


async def test_unknown_property_is_not_found(vg_client, weighted_types):
    space_id = weighted_types["space_id"]
    p = (await _kgtype_properties(vg_client, space_id))[(None, DESC)]
    r = await vg_client.search_mappings.set_property_weight(
        space_id, p.mapping_id, 987654321, "A")
    assert r.status == OperationStatus.NOT_FOUND


async def _old_frame_type_mapping(vg_client, space_id, extra):
    """A KGFrameType mapping as older versions created it, plus `extra`."""
    m = await vg_client.search_mappings.create_mapping(
        space_id, "kgtype_default", "kgtype", type_uri=FRAME, source_type="properties")
    for i, (uri, weight) in enumerate([(NAME, "A"), (DESC, "B"), (FRAME_TYPE_DESC, "B")] + extra, 1):
        await vg_client.search_mappings.add_property(space_id, m.mapping_id, uri,
                                                     ordinal=i, weight=weight)
    assert (FRAME, NAME) in await _kgtype_properties(vg_client, space_id)
    return m


async def test_setup_removes_an_old_frame_type_mapping(vg_client, weighted_types):
    """It indexed what the base mapping does: removed, nothing re-indexed."""
    space_id = weighted_types["space_id"]
    await _old_frame_type_mapping(vg_client, space_id, [])
    r = await vg_client.kgtypes.setup_search(space_id)
    assert r.status == OperationStatus.UPDATED, r.message
    assert "1 redundant" in r.message and r.queued_subjects == 0, r.message
    assert r.ready and r.mappings == r.mappings_expected == 2
    types = {t for t, _ in await _kgtype_properties(vg_client, space_id)}
    assert FRAME not in types


async def test_setup_reindexes_after_removing_a_customised_one(vg_client, weighted_types):
    space_id = weighted_types["space_id"]
    await _old_frame_type_mapping(
        vg_client, space_id, [("http://vital.ai/ontology/haley-ai-kg#hasKGFrameTypeExternIdentifier", None)])
    r = await vg_client.kgtypes.setup_search(space_id)
    assert r.status == OperationStatus.UPDATED, r.message
    assert r.queued_subjects >= 2, r.message
    assert FRAME not in {t for t, _ in await _kgtype_properties(vg_client, space_id)}


async def test_setup_again_keeps_operator_weights(vg_client, weighted_types):
    """Defaults fill only mappings with no weights; a re-run changes nothing."""
    space_id = weighted_types["space_id"]
    r = await vg_client.kgtypes.setup_search(space_id)
    assert r.status == OperationStatus.ALREADY_EXISTS, r.message


async def test_the_setup_status_reports_whether_the_weights_are_set(vg_client, weighted_types):
    """`field_weights` lets a check spot a space set up before field weighting.

    A space set up on 0.0.51 has kgtype mappings with no weight on any
    property; it is ready (search works, unweighted) but POST would still
    apply the defaults. Clearing every weight reproduces that space."""
    space_id = weighted_types["space_id"]
    st = await vg_client.kgtypes.get_search_setup(space_id)
    assert st.ready and st.field_weights is True, st

    props = await _kgtype_properties(vg_client, space_id)
    weighted = [p for p in props.values() if p.weight]
    assert weighted
    try:
        for p in weighted:
            r = await vg_client.search_mappings.set_property_weight(space_id, p.mapping_id, p.property_id, None)
            assert r.status == OperationStatus.UPDATED, r.message
        st = await vg_client.kgtypes.get_search_setup(space_id)
        assert st.ready is True and st.field_weights is False, st

        r = await vg_client.kgtypes.setup_search(space_id)
        assert r.status == OperationStatus.UPDATED, r.message
        assert "default full-text field weights set" in r.message.lower(), r.message
        assert r.field_weights is True
        props = await _kgtype_properties(vg_client, space_id)
        assert props[(None, NAME)].weight == "A" and props[(None, DESC)].weight == "B"
        st = await vg_client.kgtypes.get_search_setup(space_id)
        assert st.field_weights is True
    finally:
        for p in weighted:                      # the defaults, whatever happened above
            await vg_client.search_mappings.set_property_weight(space_id, p.mapping_id, p.property_id,
                                                                p.weight)
