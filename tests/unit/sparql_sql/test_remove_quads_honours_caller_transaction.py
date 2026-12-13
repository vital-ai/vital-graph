"""`db_ops.remove_rdf_quads_batch` runs on the caller's transaction (issues/357).

`ObjectsImpl.update_objects_batch` locks the entities, re-reads them, deletes the
old quads and inserts the new ones "in one transaction". The `db_ops` wrapper
used to drop the caller's transaction for the delete, and the implementation
acquired its own pooled connection — so every `/objects` update committed its
delete on its own, before the insert: not atomic, a reader saw the object
missing, the entity lock did not cover the delete, and the index-sync queue saw
two commits (update-to-searchable took ~10 s instead of ~0.3 s).

These pin the delegation, both ways, without a database:
- with a transaction, the implementation is handed THAT connection;
- the implementation, given a connection, never touches the pool;
- without one, it still runs in a pooled connection's own transaction.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from vitalgraph.db.sparql_sql.sparql_sql_space_impl import (
    SparqlSQLSpaceImpl,
    _SparqlSQLDbOpsAdapter,
)


class _Tx:
    def __init__(self, conn):
        self._conn = conn

    def get_connection(self):
        return self._conn


class _RecordingImpl:
    def __init__(self):
        self.calls = []

    async def remove_rdf_quads_batch(self, space_id, quads, connection=None):
        self.calls.append((space_id, len(quads), connection))
        return len(quads)


def test_wrapper_passes_the_callers_connection():
    impl = _RecordingImpl()
    ops = _SparqlSQLDbOpsAdapter(impl)
    caller_conn = object()
    n = asyncio.run(ops.remove_rdf_quads_batch(
        "sp", [("s", "p", "o", "g")], auto_commit=False, transaction=_Tx(caller_conn)))
    assert n == 1
    assert impl.calls == [("sp", 1, caller_conn)]


def test_wrapper_without_transaction_passes_none():
    impl = _RecordingImpl()
    ops = _SparqlSQLDbOpsAdapter(impl)
    asyncio.run(ops.remove_rdf_quads_batch("sp", [("s", "p", "o", "g")]))
    assert impl.calls == [("sp", 1, None)]


class _Pool:
    def __init__(self):
        self.acquired = 0

    @contextlib.asynccontextmanager
    async def acquire(self):
        self.acquired += 1
        yield _Conn()


class _Conn:
    def __init__(self):
        self.transactions = 0

    @contextlib.asynccontextmanager
    async def _tx(self):
        self.transactions += 1
        yield

    def transaction(self):
        return self._tx()


def _impl_with_pool(monkeypatch):
    """A SparqlSQLSpaceImpl shell whose delete body is replaced by a recorder,
    so only the connection routing around it is exercised."""
    impl = SparqlSQLSpaceImpl.__new__(SparqlSQLSpaceImpl)
    pool = _Pool()

    class _DB:
        _pool = pool
    impl.db_impl = _DB()

    class _Schema:
        @staticmethod
        def get_table_names(space_id):
            return {"rdf_quad": "x_rdf_quad"}
    impl.schema = _Schema()
    impl._invalidate_counts_for_quads = lambda *a, **k: None
    return impl, pool


def test_impl_uses_given_connection_and_not_the_pool(monkeypatch):
    impl, pool = _impl_with_pool(monkeypatch)
    seen = []

    # Stop at the first DB touch inside the body and record which connection it got.
    async def _stop(conn, *a, **k):
        seen.append(conn)
        raise _Stop()
    monkeypatch.setattr(
        "vitalgraph.db.sparql_sql.sync_frame_slot_table.sync_frame_slot_before_delete", _stop)
    given = _Conn()
    with pytest.raises(_Stop):
        asyncio.run(impl.remove_rdf_quads_batch("sp", [], connection=given))
    assert seen == [given]
    assert pool.acquired == 0


def test_impl_without_connection_uses_its_own_transaction(monkeypatch):
    impl, pool = _impl_with_pool(monkeypatch)
    seen = []

    async def _stop(conn, *a, **k):
        seen.append(conn)
        raise _Stop()
    monkeypatch.setattr(
        "vitalgraph.db.sparql_sql.sync_frame_slot_table.sync_frame_slot_before_delete", _stop)
    with pytest.raises(_Stop):
        asyncio.run(impl.remove_rdf_quads_batch("sp", []))
    assert pool.acquired == 1
    assert len(seen) == 1 and seen[0].transactions == 1


class _Stop(Exception):
    pass
