"""The write prefetch (write-performance plan P1.3): probes, rules, failure.

Database behaviour (that the probes warm the right indexes on a real space, and
that a write is unchanged with prefetch on, off, or failing) is pinned by
`tests/integration/test_write_prefetch.py`.
"""

import asyncio
import uuid

import pytest

from vitalgraph.db.sparql_sql import write_prefetch as wp


def _u(n):
    return uuid.UUID(int=n)


def test_a_probe_is_first_match_over_parallel_arrays():
    sql = wp.probe_sql("t", ("predicate_uuid", "subject_uuid"), wp.QUAD_KEY_COLS)
    assert sql == ("SELECT count(*) FROM unnest($1::uuid[], $2::uuid[]) "
                   "AS k(predicate_uuid, subject_uuid) WHERE EXISTS (SELECT 1 FROM t x "
                   "WHERE x.predicate_uuid = k.predicate_uuid AND x.subject_uuid = k.subject_uuid)")
    assert "$1::text[]" in wp.probe_sql("t", ("term_text",), wp.TERM_KEY_COLS)


def test_jobs_cover_every_index_with_sorted_distinct_keys_in_parts():
    rows = [(_u(3), _u(9), _u(5), _u(1)), (_u(1), _u(9), _u(5), _u(1)),
            (_u(3), _u(9), _u(5), _u(1)), (_u(2), _u(8), _u(6), _u(1))]
    terms = [(_u(10), "a"), (_u(11), "b")]
    jobs = wp.probe_jobs("q", [("subject_uuid",), ("predicate_uuid", "subject_uuid")], rows,
                         "t", [("term_uuid",), ("term_text",)], terms, parts=2)
    by_sql: dict = {}
    for sql, args in jobs:
        by_sql.setdefault(sql, []).append(args)
    subj = by_sql[wp.probe_sql("q", ("subject_uuid",), wp.QUAD_KEY_COLS)]
    assert subj == [[[_u(1), _u(2)]], [[_u(3)]]]      # distinct, sorted, 2 parts
    ps = by_sql[wp.probe_sql("q", ("predicate_uuid", "subject_uuid"), wp.QUAD_KEY_COLS)]
    assert sum(len(a[0]) for a in ps) == 3
    assert [a for a in by_sql[wp.probe_sql("t", ("term_text",), wp.TERM_KEY_COLS)]] == [[["a"]], [["b"]]]
    assert len(by_sql) == 4


def test_the_edge_rows_are_probed_on_every_edge_index():
    """P1.3 step 2: the edge table's rows come from the write's quads."""
    from vitalgraph.db.sparql_sql.sync_edge_table import (
        _EDGE_DST_UUID, _EDGE_SRC_UUID, _VITALTYPE_UUID, edge_rows_from_quads)
    g, e1, e2, a, b, et = (_u(n) for n in (1, 20, 21, 30, 31, 40))
    quads = [(e1, _EDGE_SRC_UUID, a, g), (e1, _EDGE_DST_UUID, b, g), (e1, _VITALTYPE_UUID, et, g),
             (e2, _EDGE_SRC_UUID, b, g), (e2, _EDGE_DST_UUID, a, g)]        # e2: no vitaltype
    rows = edge_rows_from_quads(quads, {q[0] for q in quads})
    edge_idx = [("edge_uuid", "context_uuid"), ("source_node_uuid", "dest_node_uuid"),
                ("edge_type_uuid", "dest_node_uuid"), ("context_uuid",)]
    jobs = wp.probe_jobs("q", [], [], "t", [], [], parts=1,
                         extra=[("e", edge_idx, wp.EDGE_KEY_COLS, rows, wp._EDGE_POS)])
    by_sql = {sql: args for sql, args in jobs}
    assert by_sql[wp.probe_sql("e", ("edge_uuid", "context_uuid"), wp.EDGE_KEY_COLS)] == [[e1, e2], [g, g]]
    assert by_sql[wp.probe_sql("e", ("source_node_uuid", "dest_node_uuid"), wp.EDGE_KEY_COLS)] == [[a, b], [b, a]]
    # The untyped edge has no type key: only e1 is probed there.
    assert by_sql[wp.probe_sql("e", ("edge_type_uuid", "dest_node_uuid"), wp.EDGE_KEY_COLS)] == [[et], [b]]
    assert by_sql[wp.probe_sql("e", ("context_uuid",), wp.EDGE_KEY_COLS)] == [[g]]


def test_null_keys_are_not_probed():
    jobs = wp.probe_jobs("q", [], [], "t", [("term_text",)], [(_u(1), None)], parts=1)
    assert jobs == []


def test_a_mark_is_consumed_once_and_only_for_its_space():
    async def go():
        wp.mark_prefetched("s1")
        assert wp.consume_prefetched("s2") is False
        assert wp.consume_prefetched("s1") is False   # consumed by the s2 check
        wp.mark_prefetched("s1")
        assert wp.consume_prefetched("s1") is True
        assert wp.consume_prefetched("s1") is False
    asyncio.run(go())


def test_a_stale_mark_is_ignored(monkeypatch):
    async def go():
        wp.mark_prefetched("s1")
        monkeypatch.setattr(wp, "MARK_TTL_S", -1.0)
        assert wp.consume_prefetched("s1") is False
    asyncio.run(go())


def test_a_mark_does_not_leak_into_another_task():
    async def other():
        return wp.consume_prefetched("s1")

    async def go():
        wp.mark_prefetched("s1")
        seen_elsewhere = await asyncio.create_task(other())
        # The child task saw a COPY of the context; its consume did not clear ours.
        assert wp.consume_prefetched("s1") is True
        return seen_elsewhere
    asyncio.run(go())


class _BoomDb:
    async def write_prefetch_pool(self, size, timeout_s):
        raise RuntimeError("no pool for you")


class _NoPoolDb:
    async def write_prefetch_pool(self, size, timeout_s):
        return None


def _rows(n):
    return [(_u(i), _u(1), _u(2), _u(3)) for i in range(n)]


def test_below_the_threshold_or_disabled_it_does_not_run(monkeypatch):
    monkeypatch.setattr(wp, "MIN_QUADS", 10)
    assert asyncio.run(wp.prefetch(_BoomDb(), "s", _rows(9), [])) is None
    monkeypatch.setattr(wp, "ENABLED", False)
    assert asyncio.run(wp.prefetch(_BoomDb(), "s", _rows(50), [])) is None
    monkeypatch.setattr(wp, "ENABLED", True)
    monkeypatch.setattr(wp, "POOL_SIZE", 0)
    assert asyncio.run(wp.prefetch(_BoomDb(), "s", _rows(50), [])) is None


def test_a_failing_pool_never_raises(monkeypatch):
    monkeypatch.setattr(wp, "MIN_QUADS", 1)
    assert asyncio.run(wp.prefetch(_BoomDb(), "s", _rows(5), [])) is None
    assert asyncio.run(wp.prefetch(_NoPoolDb(), "s", _rows(5), [])) is None


class _CatalogConn:
    """pg_index rows for a table with columns a=1, subject_uuid=2, term_text=3."""

    def __init__(self, rows):
        self._rows = rows

    async def fetch(self, sql, *args):
        base = {"names": ["a", "subject_uuid", "term_text"], "nums": [1, 2, 3]}
        return [{**base, **r} for r in self._rows]


def test_only_plain_key_column_btree_and_hash_indexes_are_probed():
    wp.reset_index_cache()
    conn = _CatalogConn([
        {"keys": [2], "nkeys": 1, "am": "btree", "partial": False, "expr": False},
        {"keys": [2], "nkeys": 1, "am": "btree", "partial": False, "expr": False},  # duplicate
        {"keys": [3], "nkeys": 1, "am": "hash", "partial": False, "expr": False},
        {"keys": [3], "nkeys": 1, "am": "gin", "partial": False, "expr": False},     # trigram
        {"keys": [1], "nkeys": 1, "am": "btree", "partial": False, "expr": False},   # value col
        {"keys": [2], "nkeys": 1, "am": "btree", "partial": True, "expr": False},
        {"keys": [2, 1], "nkeys": 1, "am": "btree", "partial": False, "expr": False},  # INCLUDE a
    ])
    cols = asyncio.run(wp.probed_indexes(conn, "tbl", {**wp.QUAD_KEY_COLS, **wp.TERM_KEY_COLS}))
    assert cols == [("subject_uuid",), ("term_text",)]
    wp.reset_index_cache()


def test_the_derived_probes_can_be_switched_off(monkeypatch):
    """`VG_WRITE_PREFETCH_DERIVED=0`: the edge table's catalog is not even read."""
    seen = []

    async def fake_indexes(conn, table, key_cols):
        seen.append(table)
        return [("subject_uuid",)] if key_cols is wp.QUAD_KEY_COLS else []

    class Pool:
        def acquire(self, timeout=None):
            import contextlib

            @contextlib.asynccontextmanager
            async def ctx():
                class C:
                    async def fetchval(self, *a):
                        return 0
                yield C()
            return ctx()

    class Db:
        async def write_prefetch_pool(self, size, timeout):
            return Pool()

    monkeypatch.setattr(wp, "probed_indexes", fake_indexes)
    monkeypatch.setattr(wp, "MIN_QUADS", 1)
    monkeypatch.setattr(wp, "ENABLED", True)
    rows = [(_u(1), _u(2), _u(3), _u(4))]
    monkeypatch.setattr(wp, "DERIVED", False)
    assert asyncio.run(wp.prefetch(Db(), "sp", rows, []))
    assert not any(t.endswith("_edge") for t in seen), seen
    seen.clear()
    monkeypatch.setattr(wp, "DERIVED", True)
    assert asyncio.run(wp.prefetch(Db(), "sp", rows, []))
    assert any(t.endswith("_edge") for t in seen), seen
