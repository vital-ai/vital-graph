"""`/objects` create conflicts are per graph, a failed check is not "no conflict",
and a conflict is a domain outcome.

An object is (subject, graph): every per-space table is keyed by context too. The
create-conflict check asked about the whole space, so the same URI could not be
created in a second graph (a types graph per account in one shared space). Its
query failing returned [] — "no conflicts" — and let a duplicate through. And a
conflict was answered with HTTP 500.
"""
from __future__ import annotations

import pytest

from vitalgraph.db.sparql_sql.sparql_sql_db_objects import SparqlSQLDbObjects
from vitalgraph.endpoint import objects_endpoint
from vitalgraph.endpoint.impl import objects_impl
from vitalgraph.endpoint.impl.impl_utils import ImplConflictError
from vitalgraph.model.result_status import OperationStatus
from vitalgraph.utils.db_retry import SparqlQueryFailed


class _SpaceImpl:
    def __init__(self, result):
        self.queries = []
        self.result = result

    async def execute_sparql_query(self, space_id, query):
        self.queries.append(query)
        return self.result


def _db_objects(result):
    o = SparqlSQLDbObjects.__new__(SparqlSQLDbObjects)
    o.space_impl = _SpaceImpl(result)
    import logging
    o.logger = logging.getLogger("t")
    return o


OK = {"results": {"bindings": [{"s": {"type": "uri", "value": "urn:a"}}]}}


async def test_check_is_scoped_to_the_graph_when_given():
    o = _db_objects(OK)
    assert await o.get_existing_object_uris("sp", ["urn:a", "urn:b"], graph_id="urn:g:1") == ["urn:a"]
    assert "GRAPH <urn:g:1>" in o.space_impl.queries[0]


async def test_check_without_a_graph_spans_the_space():
    o = _db_objects(OK)
    await o.get_existing_object_uris("sp", ["urn:a"])
    assert "GRAPH" not in o.space_impl.queries[0]


async def test_a_failed_check_raises_instead_of_reporting_no_conflicts():
    o = _db_objects({"results": {"bindings": []}, "success": False, "error": "statement timeout"})
    with pytest.raises(SparqlQueryFailed):
        await o.get_existing_object_uris("sp", ["urn:a"], graph_id="urn:g:1")


async def test_objects_create_checks_its_own_graph(monkeypatch):
    seen = {}

    async def check(space_manager, space_id, uris, graph_id=None):
        seen["graph_id"] = graph_id
        return ["urn:a"]

    monkeypatch.setattr(objects_impl, "batch_check_subject_uri_conflicts", check)
    impl = objects_impl.ObjectsImpl.__new__(objects_impl.ObjectsImpl)
    impl.space_manager = object()
    import logging
    impl.logger = logging.getLogger("t")

    class O:
        URI = "urn:a"
    with pytest.raises(ImplConflictError):
        await impl.create_objects_batch("sp", [O()], "urn:g:2")
    assert seen["graph_id"] == "urn:g:2"


async def test_a_conflict_is_already_exists_not_500(monkeypatch):
    ep = objects_endpoint.GraphObjectsEndpoint.__new__(objects_endpoint.GraphObjectsEndpoint)
    import logging
    ep.logger = logging.getLogger("t")

    class Impl:
        async def create_objects_batch(self, **kw):
            raise ImplConflictError("Objects with URIs already exist: urn:a")
    ep.object_impl = Impl()
    monkeypatch.setattr(objects_endpoint, "quad_list_to_graphobjects", lambda quads: [object()])
    r = await ep._create_objects("sp", "urn:g:1", [], {"username": "u"})
    assert r.status == OperationStatus.ALREADY_EXISTS
    assert r.success is False and r.created_count == 0 and "urn:a" in r.message
