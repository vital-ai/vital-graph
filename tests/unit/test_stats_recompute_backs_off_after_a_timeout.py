"""A stats recompute that timed out is backed off, not rerun every cycle.

`issues/351`. On a large space the recompute reached the maintenance statement
limit. A failed recompute stays due (so a transient error is retried), so the
identical full scan ran again the next cycle and timed out again: a full-table
aggregate every cycle that produced nothing. It now backs off on a timeout,
as the probes do (`issues/270`); any other failure still retries next cycle.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from vitalgraph.db.sparql_sql import sync_stats_tables as S
from vitalgraph.process import maintenance_job as M

SPACE = "sp_big"


class _Conn:
    async def fetchval(self, *_a, **_k):
        return False            # rdf_stats empty: due on first sight


class _Pool:
    def acquire(self):
        @contextlib.asynccontextmanager
        async def ctx():
            yield _Conn()
        return ctx()


@contextlib.asynccontextmanager
async def _no_timeouts(_conn):
    yield


@pytest.fixture
def job(monkeypatch):
    M.reset_probe_gate()
    M.reset_stats_recompute_schedule()
    j = M.MaintenanceJob.__new__(M.MaintenanceJob)
    j._pool = _Pool()

    async def no_yield(_before):
        return 0.0
    j._yield_to_writes = no_yield
    monkeypatch.setattr(M, "maintenance_timeouts", _no_timeouts)

    async def changed(*_a, **_k):
        return True
    monkeypatch.setattr(M, "probe_data_changed", changed)
    monkeypatch.setattr(M, "stats_recompute_due", lambda *_a, **_k: True)
    yield j
    M.reset_probe_gate()
    M.reset_stats_recompute_schedule()


def _recompute_raising(monkeypatch, exc, calls):
    async def fake(conn, space_id, **_k):
        calls.append(space_id)
        if exc is not None:
            raise exc
        return {"pred_stats": 1, "quad_stats": 1}
    monkeypatch.setattr(S, "recompute_stats_tables", fake)


def test_a_timeout_is_backed_off(job, monkeypatch):
    calls = []
    _recompute_raising(monkeypatch, asyncio.TimeoutError(), calls)
    asyncio.run(job._run_stats_recompute([SPACE]))
    assert calls == [SPACE]
    assert M.probe_backed_off("stats_recompute", SPACE)

    # The next cycle does not rerun the scan.
    asyncio.run(job._run_stats_recompute([SPACE]))
    assert calls == [SPACE], "a timed-out recompute ran again the next cycle"


def test_a_server_side_cancel_counts_as_a_timeout(job, monkeypatch):
    import asyncpg
    calls = []
    _recompute_raising(monkeypatch, asyncpg.QueryCanceledError(
        "canceling statement due to statement timeout"), calls)
    asyncio.run(job._run_stats_recompute([SPACE]))
    assert M.probe_backed_off("stats_recompute", SPACE)


def test_any_other_failure_retries_next_cycle(job, monkeypatch):
    calls = []
    _recompute_raising(monkeypatch, RuntimeError("a bug"), calls)
    asyncio.run(job._run_stats_recompute([SPACE]))
    asyncio.run(job._run_stats_recompute([SPACE]))
    assert calls == [SPACE, SPACE]
    assert not M.probe_backed_off("stats_recompute", SPACE)


def test_an_operator_forced_run_ignores_the_back_off(job, monkeypatch):
    calls = []
    _recompute_raising(monkeypatch, asyncio.TimeoutError(), calls)
    asyncio.run(job._run_stats_recompute([SPACE]))
    _recompute_raising(monkeypatch, None, calls)
    asyncio.run(job._run_stats_recompute([SPACE], force=True))
    assert calls == [SPACE, SPACE]


def test_a_success_clears_the_back_off(job, monkeypatch):
    calls = []
    _recompute_raising(monkeypatch, asyncio.TimeoutError(), calls)
    asyncio.run(job._run_stats_recompute([SPACE]))
    _recompute_raising(monkeypatch, None, calls)
    asyncio.run(job._run_stats_recompute([SPACE], force=True))
    assert not M.probe_backed_off("stats_recompute", SPACE)
