"""`db_ops.remove_rdf_quads_batch(transaction=...)` is part of the caller's
transaction, against a real database (issues/357).

`ObjectsImpl.update_objects_batch` deletes an object's old quads and inserts the
new ones in one transaction. The delete used to run on its own pooled
connection and commit on its own, so a failure after it lost the object, and a
reader saw it missing between the two commits. Here:

- caller rolls back after the delete  -> the quads are all still there;
- caller commits                      -> they are gone;
- while the caller's transaction is open, another connection still sees them
  (the delete is not committed early).
"""
from __future__ import annotations

import pytest
from rdflib import Literal, URIRef

from .conftest import skip_no_infra

pytestmark = [
    pytest.mark.integration,
    skip_no_infra,
    pytest.mark.asyncio(loop_scope="session"),
]

GRAPH = URIRef("urn:test:g357")
NAME = URIRef("http://vital.ai/ontology/vital-core#hasName")
VT = URIRef("http://vital.ai/ontology/vital-core#vitaltype")
ETYPE = URIRef("http://vital.ai/ontology/haley-ai-kg#KGEntityType")


class _Tx:
    def __init__(self, conn):
        self._conn = conn

    def get_connection(self):
        return self._conn


def _quads(tag: str):
    s = URIRef(f"urn:test:357:{tag}")
    return s, [(s, VT, ETYPE, GRAPH), (s, NAME, Literal(f"type {tag}"), GRAPH)]


async def _count(space_impl, space_id: str, s: URIRef) -> int:
    """Committed quads for subject `s`, read on a fresh pooled connection.

    Plain SQL on purpose: the SPARQL path needs the compiler sidecar, and a
    query that cannot reach it returns no rows rather than failing — which would
    make the rollback test pass for the wrong reason."""
    from vitalgraph.db.sparql_sql.sparql_sql_space_impl import _generate_term_uuid
    t = space_impl.schema.get_table_names(space_id)
    async with space_impl._db._pool.acquire() as c:
        return await c.fetchval(
            f"SELECT count(*) FROM {t['rdf_quad']} WHERE subject_uuid = $1",
            _generate_term_uuid(str(s), "U"))


class _Abort(Exception):
    pass


async def test_rollback_after_delete_keeps_the_quads(test_space, space_impl):
    s, quads = _quads("rollback")
    await space_impl.add_rdf_quads_batch(test_space, quads)
    assert await _count(space_impl, test_space, s) == 2
    with pytest.raises(_Abort):
        async with space_impl._db._pool.acquire() as conn:
            async with conn.transaction():
                removed = await space_impl.db_ops.remove_rdf_quads_batch(
                    test_space, quads, auto_commit=False, transaction=_Tx(conn))
                assert removed == 2
                raise _Abort()
    assert await _count(space_impl, test_space, s) == 2, \
        "the delete committed outside the caller's transaction"


async def test_commit_after_delete_removes_the_quads(test_space, space_impl):
    s, quads = _quads("commit")
    await space_impl.add_rdf_quads_batch(test_space, quads)
    async with space_impl._db._pool.acquire() as conn:
        async with conn.transaction():
            await space_impl.db_ops.remove_rdf_quads_batch(
                test_space, quads, auto_commit=False, transaction=_Tx(conn))
    assert await _count(space_impl, test_space, s) == 0


async def test_delete_is_not_visible_before_the_caller_commits(test_space, space_impl):
    s, quads = _quads("visibility")
    await space_impl.add_rdf_quads_batch(test_space, quads)
    async with space_impl._db._pool.acquire() as conn:
        async with conn.transaction():
            await space_impl.db_ops.remove_rdf_quads_batch(
                test_space, quads, auto_commit=False, transaction=_Tx(conn))
            # another connection must still see both quads
            assert await _count(space_impl, test_space, s) == 2
    assert await _count(space_impl, test_space, s) == 0
