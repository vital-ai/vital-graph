"""The maintenance job waits for in-flight large writes (write-performance plan P1.5).

The lock itself, taken by a real write and seen across connections, is pinned by
`tests/integration/test_maintenance_yields_to_large_writes.py`.
"""

from __future__ import annotations

import asyncio

import pytest

from vitalgraph.db.sparql_sql import write_activity as wa
from vitalgraph.process import maintenance_job as M
from vitalgraph.process.maintenance_job import MaintenanceJob


class _Conn:
    def __init__(self, counts):
        self._counts = counts

    async def fetchval(self, sql, *args):
        assert "pg_locks" in sql and args == (wa.LOCK_CLASS, wa.LOCK_OBJ)
        return self._counts.pop(0) if self._counts else 0


class _Pool:
    def __init__(self, counts):
        self.conn = _Conn(counts)
        self.acquired = 0

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                pool.acquired += 1
                return pool.conn

            async def __aexit__(self, *a):
                return False
        return _Ctx()


def _job(counts):
    job = MaintenanceJob.__new__(MaintenanceJob)
    job._pool = _Pool(counts)
    return job


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(M, "YIELD_POLL_S", 0.01)
    monkeypatch.setattr(M, "YIELD_MAX_WAIT_S", 5.0)


def test_no_write_in_flight_costs_one_check():
    job = _job([0])
    assert asyncio.run(job._yield_to_writes("step")) == 0.0
    assert job._pool.acquired == 1


def test_it_waits_until_the_writes_finish():
    job = _job([2, 1, 1, 0])
    assert asyncio.run(job._yield_to_writes("step")) > 0
    assert job._pool.acquired == 4          # a connection per poll, none held between


def test_the_wait_is_bounded(monkeypatch):
    monkeypatch.setattr(M, "YIELD_MAX_WAIT_S", 0.05)
    job = _job([1] * 10_000)
    waited = asyncio.run(job._yield_to_writes("step"))
    assert 0.05 <= waited < 1.0


def test_off_does_not_check(monkeypatch):
    monkeypatch.setattr(M, "YIELD_MAX_WAIT_S", 0)
    job = _job([5])
    assert asyncio.run(job._yield_to_writes("step")) == 0.0
    assert job._pool.acquired == 0


def test_a_failing_check_never_blocks():
    job = MaintenanceJob.__new__(MaintenanceJob)      # no pool at all
    assert asyncio.run(job._yield_to_writes("step")) == 0.0


def test_a_non_count_reads_as_no_writes():
    job = _job([object()])
    assert asyncio.run(job._yield_to_writes("step")) == 0.0


def test_the_wait_is_timed_apart_from_the_step(monkeypatch):
    job = _job([1, 0])

    async def step():
        return "ok"
    timings: dict = {}
    assert asyncio.run(job._timed(timings, "stats_recompute", step())) == "ok"
    assert timings["yield_to_writes"] > 0
    assert "stats_recompute" in timings


def test_small_writes_do_not_announce_themselves(monkeypatch):
    seen = []

    class C:
        async def execute(self, sql, *a):
            seen.append((sql, a))
    monkeypatch.setattr(wa, "MIN_QUADS", 1000)
    assert asyncio.run(wa.mark_large_write(C(), 999)) is False
    assert asyncio.run(wa.mark_large_write(C(), 1000)) is True
    assert seen == [("SELECT pg_advisory_xact_lock_shared($1, $2)",
                     (wa.LOCK_CLASS, wa.LOCK_OBJ))]
    monkeypatch.setattr(wa, "MIN_QUADS", 0)
    assert asyncio.run(wa.mark_large_write(C(), 10**6)) is False
