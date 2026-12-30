"""The write prefetch on a real space (write-performance plan P1.3).

* The probes come from the catalog and cover every plain index of the quad and
  term tables whose keys a write supplies.
* Every write prefetches exactly once: the write path prefetches unless its
  caller already did before taking its locks, including a write on a caller's
  connection.
* A prefetch that fails changes nothing: the write lands exactly as it would
  have.
"""

from __future__ import annotations

import pytest
from rdflib import Literal, URIRef

from .conftest import skip_no_infra

from vitalgraph.db.sparql_sql import write_prefetch as wp
from vitalgraph.db.sparql_sql.space_names import space_prefix

pytestmark = [
    pytest.mark.integration,
    skip_no_infra,
    pytest.mark.asyncio(loop_scope="session"),
]

EX = "http://example.org/write-prefetch/"


def _quads(tag: str, n: int = 30):
    g = URIRef(f"{EX}graph")
    out = []
    for i in range(n):
        s = URIRef(f"{EX}{tag}/s{i}")
        out.append((s, URIRef(f"{EX}p"), Literal(f"value {tag} {i}"), g))
        out.append((s, URIRef(f"{EX}q"), URIRef(f"{EX}{tag}/o{i % 3}"), g))
    return out


@pytest.fixture
def runs(monkeypatch):
    """Lower the threshold and count prefetches that actually ran."""
    monkeypatch.setattr(wp, "MIN_QUADS", 1)
    monkeypatch.setattr(wp, "ENABLED", True)
    seen = []
    orig = wp.prefetch

    async def counted(db_impl, space_id, quad_rows, term_rows):
        out = await orig(db_impl, space_id, quad_rows, term_rows)
        seen.append(out)
        return out
    monkeypatch.setattr(wp, "prefetch", counted)
    return seen


async def _count(pg_pool, space, tag):
    async with pg_pool.acquire() as c:
        return await c.fetchval(
            f"SELECT count(*) FROM {space_prefix(space)}_rdf_quad q "
            f"JOIN {space_prefix(space)}_term t ON t.term_uuid = q.subject_uuid "
            f"WHERE t.term_text LIKE $1", f"{EX}{tag}/%")


async def test_the_probes_cover_the_write_key_indexes(test_space, pg_pool):
    wp.reset_index_cache()
    q = f"{space_prefix(test_space)}_rdf_quad"
    t = f"{space_prefix(test_space)}_term"
    async with pg_pool.acquire() as c:
        q_idx = await wp.probed_indexes(c, q, wp.QUAD_KEY_COLS)
        t_idx = await wp.probed_indexes(c, t, wp.TERM_KEY_COLS)
        # Every index on the quad table whose definition names only key columns.
        defs = [r[0] for r in await c.fetch(
            "SELECT indexdef FROM pg_indexes WHERE tablename = $1", q)]
    assert ("subject_uuid", "predicate_uuid", "object_uuid", "context_uuid") in q_idx
    for d in defs:
        cols = d.split("(", 1)[1].rsplit(")", 1)[0]
        if " INCLUDE " in d:
            cols = d.split("(", 1)[1].split(")", 1)[0]
        key = tuple(c.strip() for c in cols.split(","))
        if all(k in wp.QUAD_KEY_COLS for k in key) and " WHERE " not in d:
            assert key in q_idx, f"{d} is not probed"
    assert set(t_idx) == {("term_uuid",), ("term_text",)}, t_idx


async def test_the_probes_cover_the_edge_tables_key_indexes(test_space, pg_pool):
    """P1.3 step 2: every plain edge index whose keys an edge row supplies."""
    wp.reset_index_cache()
    e = f"{space_prefix(test_space)}_edge"
    async with pg_pool.acquire() as c:
        e_idx = await wp.probed_indexes(c, e, wp.EDGE_KEY_COLS)
        defs = [r[0] for r in await c.fetch("SELECT indexdef FROM pg_indexes WHERE tablename = $1", e)]
    assert defs, f"no indexes on {e}"
    for d in defs:
        key = tuple(k.strip() for k in d.split("(", 1)[1].split(")", 1)[0].split(","))
        if all(k in wp.EDGE_KEY_COLS for k in key) and " WHERE " not in d:
            assert key in e_idx, f"{d} is not probed"
    # The edge_uuid probe goes through the pkey: there is no (edge_uuid)-only
    # index (issues/381).
    assert ("source_node_uuid", "dest_node_uuid") in e_idx, e_idx
    assert ("edge_uuid", "context_uuid") in e_idx and ("edge_uuid",) not in e_idx, e_idx


async def test_a_write_prefetches_once(runs, space_impl, test_space, pg_pool):
    await space_impl.add_rdf_quads_batch_bulk(test_space, _quads("a"))
    assert len(runs) == 1 and runs[0] and runs[0]["probes"] > 0, runs
    assert await _count(pg_pool, test_space, "a") == 60


async def test_an_early_prefetch_is_not_repeated(runs, space_impl, test_space, pg_pool):
    quads = _quads("b")
    await space_impl.prefetch_write(test_space, quads)
    await space_impl.add_rdf_quads_batch_bulk(test_space, quads)
    assert len(runs) == 1, runs
    assert await _count(pg_pool, test_space, "b") == 60


async def test_a_write_on_the_callers_connection_still_prefetches(
        runs, space_impl, test_space, pg_pool):
    async with pg_pool.acquire() as c:
        async with c.transaction():
            await space_impl.add_rdf_quads_batch_bulk(test_space, _quads("c"), connection=c)
    assert len(runs) == 1, runs
    assert await _count(pg_pool, test_space, "c") == 60


async def test_a_failed_prefetch_changes_nothing(
        runs, space_impl, test_space, pg_pool, monkeypatch):
    async def boom(size, timeout_s):
        raise RuntimeError("prefetch pool unavailable")
    monkeypatch.setattr(space_impl._db, "write_prefetch_pool", boom)
    await space_impl.add_rdf_quads_batch_bulk(test_space, _quads("d"))
    assert runs == [None], runs
    assert await _count(pg_pool, test_space, "d") == 60


async def test_the_non_bulk_write_prefetches_too(runs, space_impl, test_space, pg_pool):
    await space_impl.add_rdf_quads_batch(test_space, _quads("e"))
    assert len(runs) == 1, runs
    assert await _count(pg_pool, test_space, "e") == 60
