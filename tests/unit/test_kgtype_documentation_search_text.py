"""A KG type's linked documentation in its search text (kgtypes_as_graph_objects V3)."""
import asyncio

from rdflib import Literal, URIRef

from vitalgraph.vectorization import kgtype_documentation as D
from vitalgraph.vectorization.search_text_builder import MappingRule, build_search_text

NAME = "http://vital.ai/ontology/vital-core#hasName"
DESC = "http://vital.ai/ontology/haley-ai-kg#hasKGraphDescription"


def rule(*uris):
    return MappingRule(source_type="properties", include_uris=list(uris))


def test_only_a_mapping_that_lists_the_content_wants_it():
    assert D.wants_documentation(rule(NAME, D.DOC_CONTENT))
    assert not D.wants_documentation(rule(NAME, DESC))
    assert not D.wants_documentation(None)


def test_documentation_lands_at_its_ordinal_and_only_where_listed():
    props = [(NAME, "Commerce buy"), (DESC, "A buyer acquires goods"), (D.DOC_CONTENT, "# Guide\nThe buyer pays.")]
    assert build_search_text(props, rule(NAME, DESC, D.DOC_CONTENT)) == \
        "Commerce buy. A buyer acquires goods. # Guide\nThe buyer pays."
    assert build_search_text(props, rule(NAME, DESC)) == "Commerce buy. A buyer acquires goods"


class _Conn:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self.rows


def test_add_linked_documentation_appends_per_subject_in_order():
    import uuid
    a, b = uuid.uuid4(), uuid.uuid4()
    conn = _Conn([{"subject_uuid": a, "content": "one"}, {"subject_uuid": a, "content": "two"},
                  {"subject_uuid": b, "content": "only b"}])
    props = {a: [(NAME, "A")]}
    asyncio.run(D.add_linked_documentation(conn, "sp", props, [a, b], uuid.uuid4()))
    assert props[a] == [(NAME, "A"), (D.DOC_CONTENT, "one"), (D.DOC_CONTENT, "two")]
    assert props[b] == [(D.DOC_CONTENT, "only b")]
    sql = conn.calls[0][0]
    assert "$1" in sql and "$2" in sql and "$3" not in sql   # only graph + subjects vary (issues/309)


def test_edge_sources_in_finds_only_documentation_edges():
    vt = URIRef(D._VITALTYPE)
    quads = [
        (URIRef("urn:e1"), vt, URIRef(D.DOC_EDGE), URIRef("urn:g")),
        (URIRef("urn:e1"), URIRef(D._SRC), URIRef("urn:type:a"), URIRef("urn:g")),
        (URIRef("urn:e1"), URIRef(D._DST), URIRef("urn:doc:a"), URIRef("urn:g")),
        (URIRef("urn:e2"), vt, URIRef("http://vital.ai/ontology/haley-ai-kg#Edge_hasKGSlot"), URIRef("urn:g")),
        (URIRef("urn:e2"), URIRef(D._SRC), URIRef("urn:frame:x"), URIRef("urn:g")),
        (URIRef("urn:doc:a"), URIRef(D.DOC_CONTENT), Literal("text"), URIRef("urn:g")),
    ]
    assert D.edge_sources_in(quads) == ["urn:type:a"]
