"""`/objects` writes commit their terms before their transaction, and report a
lock timeout as a domain outcome (`issues/358`).

Four concurrent 200-object `POST /objects` into one space failed with HTTP 500
"canceling statement due to lock timeout": a new term inserted by one write's
open transaction blocks every other write inserting the same term until the
first commits, and `/objects` holds its transaction for seconds. Pinned here,
without a database:
- create and update call `db_ops.precommit_terms` with the write's quads
  BEFORE the write's transaction opens (and update before taking the locks);
- a lock timeout anywhere on the exception chain (the impl layer re-wraps it)
  is recognised, so the endpoint can answer STORE_FAILED instead of 500.
"""
from __future__ import annotations

import pytest

from vitalgraph.endpoint import objects_endpoint
from vitalgraph.endpoint.impl import impl_utils, objects_impl
from vitalgraph.endpoint.impl.impl_utils import ImplValidationError
from vitalgraph.db.sparql_sql.entity_lock import EntityLockTimeout, LOCK_NOT_AVAILABLE


class _Obj:
    def __init__(self, uri):
        self.URI = uri


QUADS = [("urn:s", "urn:p", "a new literal", "urn:g")]


@pytest.fixture
def recorder(monkeypatch):
    events = []

    class Ops:
        async def precommit_terms(self, space_id, quads):
            events.append(("precommit", list(quads)))
            return 1

        async def add_rdf_quads_batch(self, space_id, quads, auto_commit=False, transaction=None):
            events.append(("insert", list(quads)))
            return len(quads)

        async def remove_rdf_quads_batch(self, space_id, quads, auto_commit=False, transaction=None):
            events.append(("delete", list(quads)))
            return len(quads)

    class DbSpaceImpl:
        db_ops = Ops()

    async def get_db_space_impl(space_manager, space_id):
        return DbSpaceImpl()

    class Tx:
        connection = object()

    async def execute_with_transaction(space_manager, space_id, op):
        events.append(("begin", None))
        r = await op(Tx())
        events.append(("commit", None))
        return r

    async def no_conflicts(*a, **k):
        return []

    async def to_quads(objs, graph_id):
        return list(QUADS)

    async def existing(space_manager, space_id, graph_id, uris):
        return [("urn:s", "urn:p", "old", "urn:g")]

    async def lock_entities(conn, keys):
        events.append(("lock", sorted(keys)))

    monkeypatch.setattr(impl_utils, "get_db_space_impl", get_db_space_impl)
    monkeypatch.setattr(objects_impl, "execute_with_transaction", execute_with_transaction)
    monkeypatch.setattr(objects_impl, "batch_check_subject_uri_conflicts", no_conflicts)
    monkeypatch.setattr(objects_impl, "batch_graphobjects_to_quads", to_quads)
    monkeypatch.setattr(objects_impl, "batch_get_existing_quads_for_uris", existing)
    import vitalgraph.db.sparql_sql.entity_lock as el
    monkeypatch.setattr(el, "lock_entities", lock_entities)
    impl = objects_impl.ObjectsImpl.__new__(objects_impl.ObjectsImpl)
    impl.space_manager = object()
    import logging
    impl.logger = logging.getLogger("test")
    return impl, events


async def test_create_commits_terms_before_its_transaction(recorder):
    impl, events = recorder
    await impl.create_objects_batch("sp", [_Obj("urn:s")], "urn:g")
    kinds = [k for k, _ in events]
    assert kinds == ["precommit", "begin", "insert", "commit"]
    assert events[0][1] == QUADS


async def test_update_commits_terms_before_locking(recorder):
    impl, events = recorder
    await impl.update_objects_batch("sp", [_Obj("urn:s")], "urn:g")
    kinds = [k for k, _ in events]
    assert kinds.index("precommit") < kinds.index("begin") < kinds.index("lock") < kinds.index("insert")
    assert events[kinds.index("precommit")][1] == QUADS


def _wrapped(inner: BaseException) -> BaseException:
    """As execute_with_transaction does: re-raise as ImplValidationError while
    handling the database error, so the original is on __context__."""
    try:
        try:
            raise inner
        except Exception as e:
            raise ImplValidationError(f"Transaction execution failed: {e}")
    except ImplValidationError as outer:
        return outer


def test_lock_timeout_found_through_the_wrapping():
    db_err = Exception("canceling statement due to lock timeout")
    db_err.sqlstate = LOCK_NOT_AVAILABLE
    assert objects_endpoint._lock_timeout_in(_wrapped(db_err))


def test_entity_lock_timeout_is_a_lock_timeout():
    assert objects_endpoint._lock_timeout_in(_wrapped(EntityLockTimeout("urn:e", 1, 10.0)))


def test_other_errors_are_not_lock_timeouts():
    other = Exception("duplicate key")
    other.sqlstate = "23505"
    assert not objects_endpoint._lock_timeout_in(_wrapped(other))
    assert not objects_endpoint._lock_timeout_in(RuntimeError("boom"))
