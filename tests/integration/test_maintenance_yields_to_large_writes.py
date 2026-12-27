"""A large write announces itself, and the maintenance job waits for it (plan P1.5).

* A write of at least `write_activity.MIN_QUADS` quads holds a shared advisory
  lock for exactly its transaction, visible from any other connection.
* A smaller write does not.
* Two large writes at once never wait on each other's lock.
* The maintenance job's wait sees a real write in flight and ends when it
  commits.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from rdflib import Literal, URIRef

from .conftest import skip_no_infra

from vitalgraph.db.sparql_sql import write_activity as wa
from vitalgraph.process import maintenance_job as M
from vitalgraph.process.maintenance_job import MaintenanceJob

pytestmark = [
    pytest.mark.integration,
    skip_no_infra,
    pytest.mark.asyncio(loop_scope="session"),
]

EX = "http://example.org/write-activity/"


def _quads(tag: str, n: int):
    g = URIRef(f"{EX}graph")
    return [(URIRef(f"{EX}{tag}/s{i}"), URIRef(f"{EX}p"), Literal(f"v {tag} {i}"), g)
            for i in range(n)]


@pytest.fixture
def threshold(monkeypatch):
    monkeypatch.setattr(wa, "MIN_QUADS", 20)


async def _in_flight(pg_pool) -> int:
    async with pg_pool.acquire() as c:
        return await wa.large_writes_in_flight(c)


async def test_a_large_write_holds_the_signal_for_its_transaction(
        threshold, space_impl, test_space, pg_pool):
    assert await _in_flight(pg_pool) == 0
    async with pg_pool.acquire() as c:
        async with c.transaction():
            await space_impl.add_rdf_quads_batch_bulk(test_space, _quads("a", 30), connection=c)
            assert await _in_flight(pg_pool) == 1
    assert await _in_flight(pg_pool) == 0


async def test_a_small_write_does_not(threshold, space_impl, test_space, pg_pool):
    async with pg_pool.acquire() as c:
        async with c.transaction():
            await space_impl.add_rdf_quads_batch_bulk(test_space, _quads("b", 10), connection=c)
            assert await _in_flight(pg_pool) == 0


async def test_two_large_writes_do_not_wait_on_each_other(threshold, pg_pool):
    async with pg_pool.acquire() as c1, pg_pool.acquire() as c2:
        async with c1.transaction(), c2.transaction():
            await c2.execute("SET LOCAL lock_timeout = '1s'")
            assert await wa.mark_large_write(c1, 100)
            assert await wa.mark_large_write(c2, 100)     # would time out if it waited
            assert await _in_flight(pg_pool) == 2
    assert await _in_flight(pg_pool) == 0


async def test_maintenance_waits_for_a_write_in_flight(threshold, pg_pool, monkeypatch):
    monkeypatch.setattr(M, "YIELD_POLL_S", 0.05)
    monkeypatch.setattr(M, "YIELD_MAX_WAIT_S", 30.0)
    job = MaintenanceJob.__new__(MaintenanceJob)
    job._pool = pg_pool
    release = asyncio.Event()

    async def writer():
        async with pg_pool.acquire() as c:
            async with c.transaction():
                await wa.mark_large_write(c, 100)
                await release.wait()
    task = asyncio.create_task(writer())
    while await _in_flight(pg_pool) == 0:
        await asyncio.sleep(0.01)
    asyncio.get_running_loop().call_later(0.5, release.set)
    t0 = time.monotonic()
    waited = await job._yield_to_writes("stats_recompute(test)")
    await task
    assert 0.4 <= waited < 5.0 and time.monotonic() - t0 >= 0.4, waited
    assert await job._yield_to_writes("next") == 0.0
