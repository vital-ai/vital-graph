"""`update_entity_subject_only` serializes on the entity, as `update_entity_graph` does (`issues/173`).

Its delete-then-insert was atomic but not exclusive. vital-ai-api records a conversation's last activity with it, and
two messages sent at the same moment each deleted what the other hadn't inserted yet, leaving the entity with two
modification times: it then read back as nothing, the conversation looked deleted, and both replies were dropped after
they'd been charged. The lock must be taken inside the write's own transaction, before the delete; a timeout names the
entity and reports the write as failed.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import pytest

from vitalgraph.db.sparql_sql import sync_entity_prop_sort
from vitalgraph.db.sparql_sql.entity_lock import LOCK_NOT_AVAILABLE, entity_lock_key
from vitalgraph.kg_impl.kg_backend_utils import SparqlSQLBackendAdapter

ENTITY = "urn:vital:conversation:a"
GRAPH = "urn:graph:member:1"


class FakeConn:
    """Records what the write runs, in order; can refuse the lock as PostgreSQL does on a lock timeout."""

    def __init__(self, lock_times_out: bool = False):
        self.statements: list[str] = []
        self.locked: list[int] = []
        self.in_transaction = False
        self.lock_times_out = lock_times_out

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        try:
            yield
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
            return "DELETE 3"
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
    ok = await adapter.update_entity_subject_only("sp1", GRAPH, ENTITY, [("s", "p", "o", GRAPH)])
    assert ok is True
    assert conn.locked == [entity_lock_key(ENTITY)]           # the same key every write to this entity takes
    lock_at = next(i for i, s in enumerate(conn.statements) if "pg_advisory_xact_lock" in s)
    delete_at = next(i for i, s in enumerate(conn.statements) if s.startswith("DELETE"))
    insert_at = conn.statements.index("INSERT quads")
    assert lock_at < delete_at < insert_at


async def test_a_lock_timeout_names_the_entity_and_writes_nothing(caplog):
    conn = FakeConn(lock_times_out=True)
    backend = FakeBackend(conn)
    adapter = SparqlSQLBackendAdapter(backend)
    with caplog.at_level(logging.ERROR):
        ok = await adapter.update_entity_subject_only("sp1", GRAPH, ENTITY, [("s", "p", "o", GRAPH)])
    assert ok is False
    assert not any(s.startswith("DELETE") for s in conn.statements)
    assert backend.inserted == []
    assert any("LOCK TIMEOUT" in r.message and ENTITY in r.message for r in caplog.records)
