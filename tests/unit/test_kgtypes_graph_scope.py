"""`/kgtypes` search and documentation reads scope to a graph when asked, and
cover the whole space (unchanged) when not."""
import asyncio

from vitalgraph.kg_impl.kgtypes_read_impl import KGTypesReadProcessor


class _Backend:
    def __init__(self):
        self.queries = []

    async def execute_sparql_query(self, space_id, query):
        self.queries.append(query)
        return {"results": {"bindings": []}}


def _run(**kw):
    b = _Backend()
    asyncio.run(KGTypesReadProcessor().search_types(backend=b, space_id="sp", graph_id="urn:g:types", **kw))
    return b.queries


def test_scoped_search_wraps_the_pattern_in_the_graph():
    for mode in ("hybrid", "fts", "vector", "keyword"):
        qs = _run(query="heron", search_mode=mode, scope_graph="urn:acct:1:types")
        assert qs and all("GRAPH <urn:acct:1:types> {" in q for q in qs), mode


def test_unscoped_search_is_unchanged():
    for mode in ("hybrid", "keyword"):
        assert all("GRAPH" not in q for q in _run(query="heron", search_mode=mode))


def test_documentation_read_scopes_only_when_asked():
    b = _Backend()
    p = KGTypesReadProcessor()
    asyncio.run(p.get_type_documentation(b, "sp", "urn:g:types", "urn:t", scope_graph="urn:acct:1:types"))
    asyncio.run(p.get_type_documentation(b, "sp", "urn:g:types", "urn:t"))
    assert "GRAPH <urn:acct:1:types> {" in b.queries[0]
    assert "GRAPH" not in b.queries[1]
