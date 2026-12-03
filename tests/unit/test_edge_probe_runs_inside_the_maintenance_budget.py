"""The edge drift probe runs every statement under the maintenance budget (`issues/356`).

`_run_edge_integrity` raised `statement_timeout` (`maintenance_timeouts`) for the drift
count only. The orphan, untyped, dangling-endpoint and unreachable-object probes ran
after that block had restored the pool's fence, production's 60 s user-query limit.
`unreferenced_kg_objects` takes 65.4 s on the main KG space, so the probe was cancelled
on every attempt there, ~155 s each, and never reported.

The two report-only anti-joins also get their own interval-gated key,
`edge_referential`. Otherwise they would follow the drift count's convergence and run
every cycle while a backfill catches up on a continuously written space.
"""
# pyright: reportArgumentType=false

from __future__ import annotations

import asyncio

import pytest

import vitalgraph.db.sparql_sql.sync_edge_table as sync
from vitalgraph.process import maintenance_job as M

POOL_FENCE = "60s"


class _Conn:
    """Tracks the session's statement_timeout the way PostgreSQL would."""

    def __init__(self, st):
        self.st = st
        self.timeout = POOL_FENCE

    async def fetchval(self, sql, *a, **k):
        if sql.startswith("SHOW statement_timeout"):
            return self.timeout
        if sql.startswith("SHOW lock_timeout"):
            return "10s"
        if "pg_stat_user_tables" in sql:
            return self.st["wm"]
        return True

    async def fetch(self, *a, **k):
        return []

    async def execute(self, sql, *a, **k):
        if sql.startswith("SET statement_timeout"):
            self.timeout = sql.split("=", 1)[1].strip().strip("'")
        return "OK"


class _Acquire:
    def __init__(self, st):
        self.st = st

    async def __aenter__(self):
        return _Conn(self.st)

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, st):
        self.st = st

    def acquire(self):
        return _Acquire(self.st)


@pytest.fixture
def st(monkeypatch):
    M.reset_probe_gate()
    state = {"wm": 100, "now": 1000.0, "ran": []}
    monkeypatch.setattr(M, "_probe_clock", lambda: state["now"])
    monkeypatch.setattr(M, "PROBE_MIN_INTERVAL_S", 3600.0)

    def probe(name, result):
        async def fake(conn, space_id, **_k):
            state["ran"].append((name, conn.timeout))
            return result
        return fake

    monkeypatch.setattr(sync, "edge_table_drift", probe("drift", (10_000, 10_000)))
    monkeypatch.setattr(sync, "edge_table_orphan_rate", probe("orphan", 0.0))
    monkeypatch.setattr(sync, "edge_table_untyped_rate", probe("untyped", 0.0))
    monkeypatch.setattr(sync, "edge_table_dangling_endpoints",
                        probe("dangling", {"dangling_source": 0, "dangling_dest": 0}))
    monkeypatch.setattr(sync, "unreferenced_kg_objects",
                        probe("unref", {"frames": 0, "slots": 0}))
    yield state
    M.reset_probe_gate()


def _cycle(st):
    st["ran"].clear()
    asyncio.run(M.MaintenanceJob(_Pool(st))._run_edge_integrity(["sp"]))
    return [name for name, _ in st["ran"]]


def test_every_statement_runs_under_the_maintenance_budget(st):
    assert _cycle(st) == ["drift", "orphan", "untyped", "dangling", "unref"]
    budget = str(M.MAINTENANCE_STATEMENT_TIMEOUT_MS)
    wrong = [(name, t) for name, t in st["ran"] if t != budget]
    assert not wrong, f"ran on the pool's fence, not the maintenance budget: {wrong}"


def test_the_referential_probes_wait_out_the_interval_while_drift_is_unconverged(st):
    _cycle(st)
    # A backfill is catching up and the space is written continuously.
    M._probe_unconverged[("edge_table_drift", "sp")] = True
    st["wm"] += 1
    st["now"] += 600
    assert _cycle(st) == ["drift", "orphan", "untyped"]


def test_the_referential_probes_run_again_after_the_interval_on_a_written_space(st):
    _cycle(st)
    st["wm"] += 1
    st["now"] += 3600
    assert _cycle(st) == ["drift", "orphan", "untyped", "dangling", "unref"]


def test_the_referential_probes_do_not_run_when_the_drift_gate_is_closed(st):
    _cycle(st)
    st["now"] += 10 * 3600            # no write: nothing to re-derive
    assert _cycle(st) == []


def test_the_referential_key_is_interval_gated():
    assert "edge_referential" in M.INTERVAL_GATED_PROBES
