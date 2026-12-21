"""`hasKGFormType`: no entity stamping, the frame backfill's classification, the filter.

`planning_kg_model/kg_model_plan.md` §3.5 / §3.6. The backfill's SQL is
exercised against the vg test stack; what is pinned here is the logic that
decides WHAT it writes, and the server-side stamping, neither of which needs a
database.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from vitalgraph.model.kg_form_types import (
    FORM_TYPE_PROPERTY_URI, KGFORMTYPE_ASPECT, KGFORMTYPE_ASSERTION,
    KGFORMTYPE_DYNAMIC, KGFORMTYPE_STRUCTURED,
    frame_form_type, frame_read_default, resolve_form_type, resolve_form_types,
)

NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def KGEntity():
    from vital_ai_vitalsigns.vitalsigns import VitalSigns
    VitalSigns()
    from ai_haley_kg_domain.model.KGEntity import KGEntity as _E
    return _E


def _stamp(entity, **kw):
    from vitalgraph.kg_impl.kg_server_properties import stamp_entity_server_properties
    stamp_entity_server_properties(entity, NOW, **kw)
    return str(entity.kGFormType)


# --- no entity stamping -----------------------------------------------------

def test_entities_get_no_form_type_from_the_server(KGEntity):
    """The ontology has no KGFormType for "entity"; the server sets none."""
    from vitalgraph.kg_impl.kg_server_properties import stamp_entity_server_properties
    for is_create in (True, False):
        e = KGEntity()
        stamp_entity_server_properties(e, NOW, is_create=is_create)
        assert not e.kGFormType


def test_a_client_form_type_is_kept(KGEntity):
    from vitalgraph.kg_impl.kg_server_properties import stamp_entity_server_properties
    e = KGEntity()
    e.kGFormType = KGFORMTYPE_DYNAMIC
    stamp_entity_server_properties(e, NOW, is_create=True)
    assert str(e.kGFormType) == KGFORMTYPE_DYNAMIC


def test_no_entity_value_is_coined():
    import vitalgraph.model.kg_form_types as m
    assert "Entity" not in m.FORM_TYPE_LABELS
    assert not hasattr(m, "KGFORMTYPE_ENTITY")


# --- aliases ----------------------------------------------------------------

@pytest.mark.parametrize("label,uri", [
    ("Assertion", KGFORMTYPE_ASSERTION),
    ("Aspect", KGFORMTYPE_ASPECT), ("DYNAMIC", KGFORMTYPE_DYNAMIC),
    ("STRUCTURED", KGFORMTYPE_STRUCTURED),
])
def test_labels_resolve(label, uri):
    assert resolve_form_type(label) == uri
    assert resolve_form_type(uri) == uri


def test_resolve_passes_unknowns_and_none_through():
    assert resolve_form_type(None) is None
    assert resolve_form_type("urn:x") == "urn:x"
    assert resolve_form_types(["DYNAMIC", "urn:x"]) == [KGFORMTYPE_DYNAMIC, "urn:x"]


def test_frame_labels_agree_with_the_frames_model():
    from vitalgraph.model.kgframes_model import resolve_form_type as frames_resolve
    for label in ("Assertion", "Aspect"):
        assert frames_resolve(label) == resolve_form_type(label)


# --- classification ------------------------------------------------------------

def test_structure_decides_the_frame_form_type():
    assert frame_form_type(True) == KGFORMTYPE_ASPECT
    assert frame_form_type(False) == KGFORMTYPE_ASSERTION


def test_read_default_mirrors_the_listing():
    assert frame_read_default(True) == KGFORMTYPE_ASPECT
    assert frame_read_default(False) == KGFORMTYPE_ASSERTION


def test_tally_counts_frames_that_move_tab():
    from vitalgraph.db.sparql_sql.kg_form_type_backfill import tally_frames
    # (enclosed, has_frame_graph_uri)
    c = tally_frames([
        (True, True),     # Aspect, listed Aspect
        (False, False),   # Assertion, listed Assertion
        (True, False),    # Aspect, listed Assertion -> moves (child, no frame graph uri)
        (False, True),    # Assertion, listed Aspect -> moves
        (True, False),    # moves
    ])
    assert (c.aspect, c.assertion, c.changed) == (3, 2, 3)


def test_term_uuid_matches_the_write_path():
    from vitalgraph.db.sparql_sql.kg_form_type_backfill import term_uuid
    from vitalgraph.db.sparql_sql.sparql_sql_space_impl import _generate_term_uuid
    for uri in (FORM_TYPE_PROPERTY_URI, KGFORMTYPE_ASSERTION, KGFORMTYPE_ASPECT):
        assert term_uuid(uri) == _generate_term_uuid(uri, "U")


def test_backfill_never_overwrites():
    """Both the survey and the INSERT exclude subjects that have any form type:
    the INSERT re-checks, so a value a client writes mid-run survives."""
    from vitalgraph.db.sparql_sql import kg_form_type_backfill as m
    assert "NOT EXISTS" in m._CANDIDATES_SQL
    assert "NOT EXISTS" in m._INSERT_SQL


def test_batches_cover_every_item_once():
    from vitalgraph.db.sparql_sql.kg_form_type_backfill import batches
    items = list(range(12))
    out = list(batches(items, 5))
    assert [len(b) for b in out] == [5, 5, 2]
    assert sum(out, []) == items


# --- the filter -----------------------------------------------------------------

def test_form_type_is_filterable_on_entities():
    from vitalgraph.model.kgentities_model import (
        EntityPropertyFilter, _FILTERABLE_ENTITY_PROPERTIES)
    assert _FILTERABLE_ENTITY_PROPERTIES[FORM_TYPE_PROPERTY_URI] == "uri"
    EntityPropertyFilter(property_uri=FORM_TYPE_PROPERTY_URI, operator="eq",
                         value=KGFORMTYPE_DYNAMIC)


def test_listing_sparql_filters_on_form_type():
    from vitalgraph.kg_impl.kgentity_list_impl import KGEntityListProcessor
    sparql = KGEntityListProcessor()._build_property_filter_clauses(
        form_type=KGFORMTYPE_DYNAMIC)
    assert f"?entity <{FORM_TYPE_PROPERTY_URI}> <{KGFORMTYPE_DYNAMIC}> ." in sparql


def test_fast_path_expresses_the_form_type_filter():
    """The table path must take `form_type`, not decline the whole listing."""
    from vitalgraph.db.sparql_sql.fast_prop_sort import _filter_terms
    assert _filter_terms({"form_type": KGFORMTYPE_DYNAMIC}) == [
        (FORM_TYPE_PROPERTY_URI, "eq", KGFORMTYPE_DYNAMIC)]
