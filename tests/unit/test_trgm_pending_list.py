"""The trigram index's pending list is merged by maintenance (write plan P1.2 T1).

* New spaces create the index with the pending-list limit; 0 leaves the default.
* The maintenance step merges every space's list and reports what it merged.
* A space without the limit is reported once per process, and still merged.

The catalog and `gin_clean_pending_list` on a real space are pinned by
`tests/integration/test_trgm_pending_list.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from vitalgraph.db.sparql_sql import trgm_pending as tp
from vitalgraph.db.sparql_sql.space_indexes import schema_indexes
from vitalgraph.process import maintenance_job as M
from vitalgraph.process.maintenance_job import MaintenanceJob


def _trgm_statement(space="abc"):
    return next(stmt for name, _t, stmt in schema_indexes(space) if name.endswith("_term_trgm"))


def test_a_new_space_creates_the_index_with_the_limit(monkeypatch):
    monkeypatch.setattr(tp, "LIMIT_KB", 32768)
    stmt = _trgm_statement()
    assert "USING gin (term_text gin_trgm_ops)" in stmt
    assert "WITH (gin_pending_list_limit = 32768)" in stmt
    # issues/383: literal terms only, and the WHERE follows the WITH.
    assert stmt.endswith("WITH (gin_pending_list_limit = 32768) WHERE term_type = 'L'")


def test_a_zero_limit_leaves_the_server_default(monkeypatch):
    monkeypatch.setattr(tp, "LIMIT_KB", 0)
    assert "WITH" not in _trgm_statement()


class _Conn:
    """One space's catalog: whether the index exists, its limit, its pending pages,
    and (optionally, 4th item) whether it is the literal-only index (default yes)."""

    def __init__(self, spaces):
        self.spaces = spaces            # space -> (exists, limit_kb | None, pages[, literal_only])
        self.cleaned = []

    def _space(self, args):
        name = args[0].removeprefix("public.")
        return next(s for s in self.spaces if tp.trgm_index_name(s) == name)

    async def fetchval(self, sql, *args):
        space = self._space(args)
        exists, limit, pages, *rest = self.spaces[space]
        literal_only = rest[0] if rest else True
        if "pg_get_indexdef" in sql:
            if not exists:
                return None
            return ("CREATE INDEX x ON public.t USING gin (term_text gin_trgm_ops)"
                    + (" WHERE (term_type = 'L'::bpchar)" if literal_only else ""))
        if "to_regclass" in sql:
            return exists
        if "gin_clean_pending_list" in sql:
            self.cleaned.append(space)
            return pages
        if "reloptions" in sql:
            return [f"gin_pending_list_limit={limit}"] if limit else None
        raise AssertionError(sql)


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *a):
                return False
        return _Ctx()


@pytest.fixture
def job(monkeypatch):
    @contextlib.asynccontextmanager
    async def no_timeouts(conn):
        yield conn
    monkeypatch.setattr(M, "maintenance_timeouts", no_timeouts)
    monkeypatch.setattr(tp, "LIMIT_KB", 32768)

    def make(spaces):
        j = MaintenanceJob.__new__(MaintenanceJob)      # no __init__, as other tests build it
        j._pool = _Pool(_Conn(spaces))
        return j
    return make


def test_every_space_is_merged_and_the_pages_reported(job):
    j = job({"a": (True, 32768, 420), "b": (True, 32768, 0), "c": (False, None, 0)})
    out = asyncio.run(j._run_trgm_pending_clean(["a", "b", "c"]))
    assert j._pool.conn.cleaned == ["a", "b"]           # c has no trigram index
    assert out == {"a": 420}                            # an empty list is not reported


def test_nothing_pending_returns_none(job):
    j = job({"a": (True, 32768, 0)})
    assert asyncio.run(j._run_trgm_pending_clean(["a"])) is None


def test_a_space_without_the_limit_is_reported_once_and_still_merged(job, caplog):
    j = job({"old": (True, None, 50)})
    with caplog.at_level(logging.WARNING, logger=M.logger.name):
        for _ in range(3):
            assert asyncio.run(j._run_trgm_pending_clean(["old"])) == {"old": 50}
    warned = [r for r in caplog.records if "gin_pending_list_limit" in r.getMessage()]
    assert len(warned) == 1
    assert "migrate_trgm_pending_list_limit.py --space old" in warned[0].getMessage()
    assert j._pool.conn.cleaned == ["old"] * 3


def test_a_failing_space_does_not_stop_the_others(job, monkeypatch):
    j = job({"a": (True, 32768, 7), "b": (True, 32768, 9)})
    orig = j._pool.conn.fetchval

    async def failing(sql, *args):
        if "gin_clean_pending_list" in sql and args[0].endswith(tp.trgm_index_name("a")):
            raise RuntimeError("boom")
        return await orig(sql, *args)
    j._pool.conn.fetchval = failing
    assert asyncio.run(j._run_trgm_pending_clean(["a", "b"])) == {"b": 9}


def test_an_index_still_covering_uris_is_reported_once_and_still_merged(job, caplog):
    """issues/383: a space whose index predates the literal-only rebuild."""
    j = job({"old": (True, 32768, 50, False)})
    with caplog.at_level(logging.WARNING, logger=M.logger.name):
        for _ in range(3):
            assert asyncio.run(j._run_trgm_pending_clean(["old"])) == {"old": 50}
    warned = [r for r in caplog.records if "migrate_trgm_literal_only" in r.getMessage()]
    assert len(warned) == 1 and "issues/383" in warned[0].getMessage()


def test_a_literal_only_index_is_not_reported(job, caplog):
    j = job({"new": (True, 32768, 5, True)})
    with caplog.at_level(logging.WARNING, logger=M.logger.name):
        asyncio.run(j._run_trgm_pending_clean(["new"]))
    assert not [r for r in caplog.records if "migrate_trgm_literal_only" in r.getMessage()]


@pytest.mark.parametrize("indexdef,expected", [
    ("CREATE INDEX i ON public.t USING gin (term_text gin_trgm_ops) "
     "WITH (gin_pending_list_limit='32768') WHERE (term_type = 'L'::bpchar)", True),
    ("CREATE INDEX i ON public.t USING gin (term_text gin_trgm_ops)", False),
    ("CREATE INDEX i ON public.t USING gin (term_text gin_trgm_ops) "
     "WHERE (term_type = 'U'::bpchar)", False),
    ("CREATE INDEX i ON public.t USING gin (term_text gin_trgm_ops) "
     "WHERE ((term_type = 'L'::bpchar) AND (datatype_id IS NULL))", False),
])
def test_is_literal_only_reads_the_predicate_back(indexdef, expected):
    assert tp.is_literal_only(indexdef) is expected
