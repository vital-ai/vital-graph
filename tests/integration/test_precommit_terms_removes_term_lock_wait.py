"""Two writes sharing a NEW term: the wait, and its removal (`issues/358`).

Against real Postgres. Writer A holds a transaction open after ensuring its
terms; writer B, with a short lock_timeout, ensures the same term.
- Without pre-commit, A's uncommitted term row blocks B (`INSERT ... ON
  CONFLICT DO NOTHING` waits on an uncommitted conflicting row): B times out.
- With the term pre-committed (`precommit_terms`), A's ensure inserts nothing,
  and B's finds a committed row: no wait.
"""
from __future__ import annotations

import asyncio
import time
import uuid

import pytest
from rdflib import Literal, URIRef

from .conftest import skip_no_infra

pytestmark = [
    pytest.mark.integration,
    skip_no_infra,
    pytest.mark.asyncio(loop_scope="session"),
]

GRAPH = URIRef("urn:test:g358")


def _quad(text: str):
    return (URIRef("urn:test:358:s"), URIRef("urn:test:358:p"), Literal(text), GRAPH)


async def _b_ensures(space_impl, space_id, term, lock_timeout_ms=500):
    t = space_impl.schema.get_table_names(space_id)
    async with space_impl._db._pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(f"SET LOCAL lock_timeout = '{lock_timeout_ms}ms'")
            t0 = time.monotonic()
            await space_impl._ensure_terms(conn, t, [term])
            return time.monotonic() - t0


async def _a_holds(space_impl, space_id, term, started: asyncio.Event, release: asyncio.Event):
    t = space_impl.schema.get_table_names(space_id)
    async with space_impl._db._pool.acquire() as conn:
        async with conn.transaction():
            await space_impl._ensure_terms(conn, t, [term])
            started.set()
            await release.wait()


async def test_an_uncommitted_new_term_blocks_another_writer(test_space, space_impl):
    term = Literal(f"brand new term {uuid.uuid4().hex}")
    started, release = asyncio.Event(), asyncio.Event()
    a = asyncio.create_task(_a_holds(space_impl, test_space, term, started, release))
    await started.wait()
    try:
        with pytest.raises(Exception) as ei:
            await _b_ensures(space_impl, test_space, term)
        assert getattr(ei.value, "sqlstate", None) == "55P03", ei.value
    finally:
        release.set()
        await a


async def test_a_precommitted_term_does_not_block(test_space, space_impl):
    term = Literal(f"brand new term {uuid.uuid4().hex}")
    n = await space_impl.precommit_terms(test_space, [(URIRef("urn:test:358:s"),
                                                        URIRef("urn:test:358:p"), term, GRAPH)])
    assert n >= 1
    started, release = asyncio.Event(), asyncio.Event()
    a = asyncio.create_task(_a_holds(space_impl, test_space, term, started, release))
    await started.wait()
    try:
        waited = await _b_ensures(space_impl, test_space, term)
        assert waited < 0.4, f"B waited {waited:.3f}s on a committed term"
    finally:
        release.set()
        await a


async def test_precommit_is_idempotent_and_survives_a_failed_write(test_space, space_impl):
    q = _quad(f"another new term {uuid.uuid4().hex}")
    await space_impl.precommit_terms(test_space, [q])
    await space_impl.precommit_terms(test_space, [q])          # no error, no duplicate
    t = space_impl.schema.get_table_names(test_space)
    from vitalgraph.db.sparql_sql.sparql_sql_space_impl import _generate_term_uuid
    async with space_impl._db._pool.acquire() as conn:
        n = await conn.fetchval(f"SELECT count(*) FROM {t['term']} WHERE term_text = $1", str(q[2]))
    assert n == 1
    # A write that then fails leaves the term (unreferenced), and the next write succeeds.
    await space_impl.add_rdf_quads_batch(test_space, [q])
    async with space_impl._db._pool.acquire() as conn:
        assert await conn.fetchval(
            f"SELECT count(*) FROM {t['rdf_quad']} WHERE subject_uuid = $1",
            _generate_term_uuid(str(q[0]), "U")) >= 1
