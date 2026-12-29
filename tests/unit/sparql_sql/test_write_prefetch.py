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


# ---------------------------------------------------------------------------
# Pinned probes and the syncs' own tables (P1.3 step 3)
# ---------------------------------------------------------------------------


def test_a_btree_index_gets_the_pinned_descent_and_a_hash_index_exists():
    """`(source, dest)` must read `src_dst`; an EXISTS probe let `dst_src` answer it."""
    wp.reset_index_cache()
    wp._index_am[("e", ("source_node_uuid", "dest_node_uuid"))] = "btree"
    wp._index_am[("t", ("term_text",))] = "hash"
    rows = [(_u(1), _u(2), _u(3), _u(4), _u(5))]
    jobs = wp.probe_jobs("q", [], [], "t", [("term_text",)], [(_u(9), "x")], parts=1,
                         extra=[("e", [("source_node_uuid", "dest_node_uuid")],
                                 wp.EDGE_KEY_COLS, rows, wp._EDGE_POS)])
    by_table = {sql.split(" FROM ")[-1].split()[0]: sql for sql, _ in jobs}
    edge = next(s for s, _ in jobs if "source_node_uuid" in s)
    assert ("(x.source_node_uuid, x.dest_node_uuid) >= (k.source_node_uuid, k.dest_node_uuid)"
            in edge)
    assert "ORDER BY x.source_node_uuid, x.dest_node_uuid LIMIT 1" in edge
    term = next(s for s, _ in jobs if "term_text" in s)
    assert "WHERE EXISTS (SELECT 1 FROM t x WHERE x.term_text = k.term_text)" in term
    assert by_table
    wp.reset_index_cache()


def test_the_descent_honours_collation_direction_and_the_partial_predicate():
    sql = wp.ordered_probe_sql("fps", {
        "cols": [("context_uuid", None), ("value_key", "C"), ("frame_uri", None)],
        "pred": "value_num IS NOT NULL"}, "src AS k")
    assert ('(x.context_uuid, x.value_key COLLATE "C", x.frame_uri) >= '
            '(k.context_uuid, k.value_key COLLATE "C", k.frame_uri) AND (value_num IS NOT NULL)'
            in sql)
    assert 'ORDER BY x.context_uuid, x.value_key COLLATE "C", x.frame_uri LIMIT 1' in sql
    desc = wp.ordered_probe_sql("t", {"cols": [("a", None)], "desc": True}, "src AS k")
    assert "(x.a) <= (k.a)" in desc and "ORDER BY x.a DESC LIMIT 1" in desc


class _LayoutConn:
    """Catalog for a table: a=1 (text, collation 100), b=2, c=3 (generated)."""

    def __init__(self, indexes, generated=None):
        self.indexes = indexes
        self.generated = generated or {}
        self.sql = []
        self.savepoints = 0

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        if "FROM pg_index" in sql:
            return self.indexes
        if "FROM pg_attribute a JOIN pg_attrdef" in sql:
            return [{"attname": k, "expr": v} for k, v in self.generated.items()]
        if "FROM pg_attribute" in sql:
            return [{"attnum": 1, "attname": "a", "attcollation": 100},
                    {"attnum": 2, "attname": "b", "attcollation": 0},
                    {"attnum": 3, "attname": "c", "attcollation": 100}]
        if "pg_collation" in sql:
            return [{"oid": 100, "collname": "default"}, {"oid": 950, "collname": "C"}]
        if "row_to_json" in sql:
            return [('{"a": "x", "b": 1}',), ('{"a": "y", "b": 2}',)]
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        self.sql.append(sql)

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                conn.savepoints += 1

            async def __aexit__(self, *a):
                return False
        return _Tx()


def _idx(name, keys, colls=None, opts=None, pred=None, expr=False):
    return {"name": name, "keys": keys, "nkeys": len(keys), "colls": colls or [0] * len(keys),
            "opts": opts or [0] * len(keys), "pred": pred, "expr": expr}


def test_layouts_keep_plain_btree_indexes_with_their_collation_and_predicate():
    wp.reset_index_cache()
    conn = _LayoutConn([
        _idx("i_ab", [1, 2], colls=[950, 0]),                 # a COLLATE "C"
        _idx("i_b_part", [2], pred="(b IS NOT NULL)"),
        _idx("i_expr", [0], expr=True),                       # expression: skipped
        _idx("i_mixed", [1, 2], opts=[1, 0]),                 # DESC + ASC: skipped
        _idx("i_desc", [2], opts=[3]),                        # DESC NULLS FIRST
    ])
    lay = asyncio.run(wp.btree_layouts(conn, "tbl"))
    assert [x["name"] for x in lay] == ["i_ab", "i_b_part", "i_desc"]
    assert lay[0]["cols"] == [("a", "C"), ("b", None)] and lay[0]["desc"] is False
    assert lay[1]["pred"] == "(b IS NOT NULL)"
    assert lay[2]["desc"] is True
    wp.reset_index_cache()


class _Pool:
    def __init__(self):
        self.calls = []

    def acquire(self, timeout=None):
        import contextlib
        pool = self

        @contextlib.asynccontextmanager
        async def ctx():
            class C:
                async def fetchval(self, sql, *args):
                    pool.calls.append((sql, args))
                    return 0
            yield C()
        return ctx()


class _Db:
    def __init__(self):
        self.pool = _Pool()

    async def write_prefetch_pool(self, size, timeout):
        return self.pool


def test_the_warmer_derives_in_a_savepoint_and_probes_every_index(monkeypatch):
    wp.reset_index_cache()
    monkeypatch.setattr(wp, "POOL_SIZE", 4)                   # 2 parts
    conn = _LayoutConn([_idx("i_a", [1]), _idx("i_bc", [2, 3])],
                       generated={"c": "\"left\"(a, 256)"})
    db = _Db()
    out = asyncio.run(wp.warm_derived(db, conn, "tbl", "SELECT $1::text, $2::int", ("x", 1),
                                      "a, b"))
    assert out["rows"] == 2 and out["indexes"] == 2 and out["probes"] == 4
    assert conn.savepoints == 1
    assert "SET LOCAL plan_cache_mode = force_custom_plan" in conn.sql
    derive = next(s for s in conn.sql if "row_to_json" in s)
    # The generated column comes from the table's own expression over the derived rows.
    assert 'a, b, "left"(a, 256) AS c FROM (SELECT $1::text, $2::int) AS r(a, b)' in derive
    sqls = {sql for sql, _ in db.pool.calls}
    assert all("json_populate_recordset(NULL::tbl, $1::json) AS k" in s for s in sqls)
    assert len(sqls) == 2                                     # one probe per index
    payloads = sorted(a[0] for _s, a in db.pool.calls)
    assert payloads == sorted(['[{"a": "x", "b": 1}]', '[{"a": "y", "b": 2}]'] * 2)
    wp.reset_index_cache()


def test_an_index_on_a_column_the_insert_does_not_supply_is_not_probed(monkeypatch):
    wp.reset_index_cache()
    conn = _LayoutConn([_idx("i_a", [1]), _idx("i_c", [3])])  # c: neither inserted nor generated
    db = _Db()
    out = asyncio.run(wp.warm_derived(db, conn, "tbl", "SELECT 1", (), "a"))
    assert out["indexes"] == 1
    assert {s for s, _ in db.pool.calls} == {wp.ordered_probe_sql(
        "tbl", {"cols": [("a", None)], "desc": False, "pred": None},
        "json_populate_recordset(NULL::tbl, $1::json) AS k")}
    wp.reset_index_cache()


def test_a_failing_derivation_never_raises():
    wp.reset_index_cache()

    class Failing(_LayoutConn):
        async def fetch(self, sql, *args):
            if "row_to_json" in sql:
                raise RuntimeError("boom")
            return await super().fetch(sql, *args)
    assert asyncio.run(wp.warm_derived(_Db(), Failing([_idx("i_a", [1])]), "tbl",
                                       "SELECT 1", (), "a")) is None
    wp.reset_index_cache()


def test_the_warmer_follows_the_prefetch_gate(monkeypatch):
    monkeypatch.setattr(wp, "MIN_QUADS", 10)
    monkeypatch.setattr(wp, "ENABLED", True)
    monkeypatch.setattr(wp, "DERIVED", True)
    assert wp.derived_warmer(_Db(), "sp", 9) is None
    assert wp.derived_warmer(_Db(), "sp", 10) is not None
    monkeypatch.setattr(wp, "DERIVED", False)
    assert wp.derived_warmer(_Db(), "sp", 10) is None
