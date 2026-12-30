"""The stats recompute runs without parallel workers by default (plan P1.5).

Its aggregates stream ordered index scans, so a parallel plan only adds
Gather / merge work: cold, 14.4M quads 12.2 -> 10.0 s and 74.5M quads
61.7 -> 50.2 s serial, same reads. The setting is applied inside the
recompute's transaction and restored on success.
"""

from __future__ import annotations

import asyncio
import contextlib

from vitalgraph.db.sparql_sql import sync_stats_tables as S


class _Conn:
    def __init__(self):
        self.log = []

    @contextlib.asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()

    async def execute(self, sql, *a, **k):
        self.log.append(sql.strip())
        return "INSERT 0 1"

    async def fetchval(self, sql, *a, **k):
        if sql.startswith("SHOW max_parallel_workers_per_gather"):
            return "2"
        if sql.startswith("SHOW enable_hashagg"):
            return "on"
        return None


def _sets(log):
    return [l for l in log if l.startswith("SET max_parallel_workers_per_gather")]


def test_the_recompute_is_serial_and_restores_the_setting(monkeypatch):
    monkeypatch.setattr(S, "RECOMPUTE_MAX_PARALLEL_WORKERS", 0)
    c = _Conn()
    asyncio.run(S.recompute_stats_tables(c, "abc"))
    assert _sets(c.log) == ["SET max_parallel_workers_per_gather = 0",
                            "SET max_parallel_workers_per_gather = 2"]
    first_agg = next(i for i, l in enumerate(c.log) if "CREATE TEMP TABLE _new_stats" in l)
    assert c.log.index("SET max_parallel_workers_per_gather = 0") < first_agg
    restore = c.log.index("SET max_parallel_workers_per_gather = 2")
    last_agg = max(i for i, l in enumerate(c.log) if "CREATE TEMP TABLE" in l)
    assert restore > last_agg


def test_an_empty_setting_leaves_the_planner_alone(monkeypatch):
    monkeypatch.setattr(S, "RECOMPUTE_MAX_PARALLEL_WORKERS", None)
    c = _Conn()
    asyncio.run(S.recompute_stats_tables(c, "abc"))
    assert _sets(c.log) == []


def test_the_default_is_serial():
    import importlib
    import os
    old = os.environ.pop("VG_STATS_RECOMPUTE_MAX_PARALLEL_WORKERS", None)
    try:
        assert importlib.reload(S).RECOMPUTE_MAX_PARALLEL_WORKERS == 0
    finally:
        if old is not None:
            os.environ["VG_STATS_RECOMPUTE_MAX_PARALLEL_WORKERS"] = old
        importlib.reload(S)
