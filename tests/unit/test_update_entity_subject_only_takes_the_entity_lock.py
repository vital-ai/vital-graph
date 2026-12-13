"""`update_entity_subject_only` serializes on the entity, as `update_entity_graph` does (`issues/173`).

Its delete-then-insert was atomic but not exclusive: two concurrent subject-only updates of one entity each deleted
what the other had not inserted yet, so both inserts landed and the entity carried two values of single-valued
properties (two modification times), which reads back as nothing.

Pinned here, without a database:
- the entity lock is taken inside the write's own transaction, before the delete, with the entity's usual key;
- an entity that no longer exists under the lock (zero quads deleted) is NOT recreated: the transaction rolls back,
  nothing is inserted, and the outcome is NOT_FOUND (the caller's existence check runs before the lock);
- a lock timeout writes nothing, names the entity in the log, and is reported as LOCK_TIMEOUT, not a generic failure.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import pytest

from vitalgraph.db.sparql_sql import sync_entity_prop_sort
from vitalgraph.db.sparql_sql.entity_lock import LOCK_NOT_AVAILABLE, entity_lock_key
from vitalgraph.kg_impl.kg_backend_utils import SparqlSQLBackendAdapter, SubjectOnlyUpdate

ENTITY = "urn:test:entity:a"
GRAPH = "urn:test:graph:1"


class FakeConn:
    """Records what the write runs, in order; can refuse the lock as PostgreSQL does on a lock timeout, and
    can report that the delete found nothing."""

    def __init__(self, lock_times_out: bool = False, deletes: int = 3):
        self.statements: list[str] = []
        self.locked: list[int] = []
        self.in_transaction = False
        self.rolled_back = False
        self.committed = False
        self.lock_times_out = lock_times_out
        self.deletes = deletes

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        try:
            yield
        except BaseException:
            self.rolled_back = True
            raise
        else:
            self.committed = True
        finally:
            self.in_transaction = False

    async def execute(self, sql, *args):
        self.statements.append(sql)
        if "pg_advisory_xact_lock" in sql:
            assert self.in_transaction, "the lock must be taken inside the write's transaction"
            if self.lock_times_out:
                err = Exception("canceling statement due to lock timeout")
                err.sqlstate = LOCK_NOT_AVAILABLE
                raise err
            self.locked.append(args[0])
            return "SELECT 1"
        if sql.startswith("DELETE"):
            return f"DELETE {self.deletes}"
        return "OK"


class FakeBackend:
    def __init__(self, conn: FakeConn):
        self.conn = conn
        self.inserted: list = []

        class Schema:
            @staticmethod
            def get_table_names(space_id):
                return {"rdf_quad": f"{space_id}_rdf_quad"}

        class Pool:
            @asynccontextmanager
            async def acquire(inner):
                yield conn

        class DbImpl:
            connection_pool = Pool()

        self.schema = Schema()
        self.db_impl = DbImpl()

    async def add_rdf_quads_batch_bulk(self, space_id, quads, connection=None):
        self.conn.statements.append("INSERT quads")
        self.inserted.extend(quads)


@pytest.fixture(autouse=True)
def no_prop_sort_sync(monkeypatch):
    async def noop(*args, **kwargs):
        return None
    monkeypatch.setattr(sync_entity_prop_sort, "sync_entity_prop_sort_after_change", noop)


async def test_the_entity_is_locked_before_its_quads_are_deleted():
    conn = FakeConn()
    adapter = SparqlSQLBackendAdapter(FakeBackend(conn))
    outcome = await adapter.update_entity_subject_only("sp1", GRAPH, ENTITY, [("s", "p", "o", GRAPH)])
    assert outcome == SubjectOnlyUpdate.UPDATED
    assert conn.committed and not conn.rolled_back
    assert conn.locked == [entity_lock_key(ENTITY)]           # the same key every write to this entity takes
    lock_at = next(i for i, s in enumerate(conn.statements) if "pg_advisory_xact_lock" in s)
    delete_at = next(i for i, s in enumerate(conn.statements) if s.startswith("DELETE"))
    insert_at = conn.statements.index("INSERT quads")
    assert lock_at < delete_at < insert_at


async def test_an_entity_gone_under_the_lock_is_not_recreated():
    conn = FakeConn(deletes=0)
    backend = FakeBackend(conn)
    adapter = SparqlSQLBackendAdapter(backend)
    outcome = await adapter.update_entity_subject_only("sp1", GRAPH, ENTITY, [("s", "p", "o", GRAPH)])
    assert outcome == SubjectOnlyUpdate.NOT_FOUND
    assert backend.inserted == []                             # no bare, frameless entity
    assert conn.rolled_back and not conn.committed


async def test_a_lock_timeout_names_the_entity_and_writes_nothing(caplog):
    conn = FakeConn(lock_times_out=True)
    backend = FakeBackend(conn)
    adapter = SparqlSQLBackendAdapter(backend)
    with caplog.at_level(logging.ERROR):
        outcome = await adapter.update_entity_subject_only("sp1", GRAPH, ENTITY, [("s", "p", "o", GRAPH)])
    assert outcome == SubjectOnlyUpdate.LOCK_TIMEOUT
    assert not any(s.startswith("DELETE") for s in conn.statements)
    assert backend.inserted == []
    assert any("LOCK TIMEOUT" in r.message and ENTITY in r.message for r in caplog.records)


async def test_any_other_failure_is_failed_and_rolled_back():
    conn = FakeConn()
    backend = FakeBackend(conn)

    async def boom(*a, **k):
        raise RuntimeError("insert failed")
    backend.add_rdf_quads_batch_bulk = boom
    adapter = SparqlSQLBackendAdapter(backend)
    outcome = await adapter.update_entity_subject_only("sp1", GRAPH, ENTITY, [("s", "p", "o", GRAPH)])
    assert outcome == SubjectOnlyUpdate.FAILED
    assert conn.rolled_back and not conn.committed


def test_every_outcome_is_truthy_so_callers_must_compare():
    # Guards the caller: `if outcome:` would treat NOT_FOUND / FAILED as success.
    assert all(bool(o) for o in SubjectOnlyUpdate)
