"""The maintenance cycle reports quads in a graph the catalog does not list.

issues/116. Graph registration is implicit on three impl write functions rather
than on the act of landing quads, so any other path skips it silently: the data
stays queryable by URI while everything that LISTS graphs sees nothing. Two
writers did exactly that and were found one at a time, months apart —
load_wordnet_csv.py (31M quads across three fixtures) and
bulk_export.import_space.

This is the general guard those two instances argued for. It reports; it does
not repair, because registering from a sweep fixes the symptom on a schedule
and leaves every writer free to keep skipping it.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio

from rdflib import URIRef

from .conftest import skip_no_infra, TEST_SPACE_PREFIX

pytestmark = [pytest.mark.integration, skip_no_infra,
              pytest.mark.asyncio(loop_scope="session")]


@pytest_asyncio.fixture(loop_scope="session")
async def reg_space(make_space):
    return await make_space(f"{TEST_SPACE_PREFIX}greg_{uuid.uuid4().hex[:8]}")


def _job(space_impl):
    from vitalgraph.process.maintenance_job import MaintenanceJob
    return MaintenanceJob(pool=space_impl.db_impl.connection_pool)


async def test_a_registered_graph_is_not_reported(space_impl, reg_space):
    """The write path registers, so a normally-written space is clean."""
    g = URIRef("urn:graphreg:ok")
    await space_impl.add_rdf_quads_batch_bulk(reg_space, [
        (URIRef("urn:graphreg:s"), URIRef("urn:graphreg:p"),
         URIRef("urn:graphreg:o"), g)])

    assert await _job(space_impl)._run_graph_registration_check([reg_space]) is None


async def test_an_unlisted_graph_is_reported(space_impl, reg_space, caplog):
    """Delete the catalog row to simulate a writer that never made one."""
    g = URIRef("urn:graphreg:missing")
    await space_impl.add_rdf_quads_batch_bulk(reg_space, [
        (URIRef("urn:graphreg:s2"), URIRef("urn:graphreg:p"),
         URIRef("urn:graphreg:o2"), g)])

    async with space_impl.db_impl.connection_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM graph WHERE space_id = $1 AND graph_uri = $2",
            reg_space, str(g))

    with caplog.at_level("WARNING"):
        result = await _job(space_impl)._run_graph_registration_check([reg_space])

    assert result is not None, "an unlisted graph went unreported"
    assert str(g) in result["unlisted_graphs"], result
    assert any("issues/116" in r.getMessage() for r in caplog.records)

    # Reports only — the row must NOT have been recreated.
    async with space_impl.db_impl.connection_pool.acquire() as conn:
        still_missing = await conn.fetchval(
            "SELECT count(*) FROM graph WHERE space_id = $1 AND graph_uri = $2",
            reg_space, str(g))
    assert still_missing == 0, "the check repaired instead of reporting"


async def test_a_space_without_a_quad_table_is_not_a_finding(space_impl):
    """A space mid-creation must not read as a defect."""
    job = _job(space_impl)
    assert await job._run_graph_registration_check(["nosuchspace_zzz"]) is None


# -- the distinct-contexts walk (write plan P1.5) -------------------------------

async def _plain_and_walked(conn, space_id):
    from vitalgraph.db.sparql_sql.graph_registry import distinct_contexts_sql
    from vitalgraph.db.sparql_sql.space_names import space_prefix
    q = f"{space_prefix(space_id)}_rdf_quad"
    plain = {r[0] for r in await conn.fetch(f"SELECT DISTINCT context_uuid FROM {q}")}
    walked = [r[0] for r in await conn.fetch(distinct_contexts_sql(q))]
    return plain, walked


async def test_the_walk_returns_exactly_the_distinct_contexts(space_impl, make_space):
    """Many graphs, several quads each, and the default graph: same set, no repeats."""
    from vitalgraph.db.sparql_sql.default_graph import DEFAULT_GRAPH_URI
    sid = await make_space(f"{TEST_SPACE_PREFIX}gwalk_{uuid.uuid4().hex[:8]}")
    quads = []
    for g in range(30):
        for i in range(5):
            quads.append((URIRef(f"urn:gwalk:s{g}_{i}"), URIRef(f"urn:gwalk:p{i % 2}"),
                          URIRef(f"urn:gwalk:o{i}"), URIRef(f"urn:gwalk:g{g}")))
    quads.append((URIRef("urn:gwalk:d"), URIRef("urn:gwalk:p0"), URIRef("urn:gwalk:o0"),
                  URIRef(DEFAULT_GRAPH_URI)))
    await space_impl.add_rdf_quads_batch_bulk(sid, quads)

    async with space_impl.db_impl.connection_pool.acquire() as conn:
        plain, walked = await _plain_and_walked(conn, sid)
    assert len(plain) == 31
    assert len(walked) == len(set(walked)) and set(walked) == plain


async def test_the_walk_of_an_empty_space_is_empty(space_impl, make_space):
    sid = await make_space(f"{TEST_SPACE_PREFIX}gwalk_{uuid.uuid4().hex[:8]}")
    async with space_impl.db_impl.connection_pool.acquire() as conn:
        plain, walked = await _plain_and_walked(conn, sid)
    assert plain == set() and walked == []


async def test_the_walk_descends_the_context_index(space_impl, reg_space):
    """One index descent per graph: the plan never scans the quad table."""
    import json
    from vitalgraph.db.sparql_sql.graph_registry import distinct_contexts_from
    from vitalgraph.db.sparql_sql.space_names import space_prefix
    await space_impl.add_rdf_quads_batch_bulk(reg_space, [
        (URIRef("urn:graphreg:w"), URIRef("urn:graphreg:p"),
         URIRef("urn:graphreg:o"), URIRef("urn:graphreg:walk"))])
    q = f"{space_prefix(reg_space)}_rdf_quad"
    async with space_impl.db_impl.connection_pool.acquire() as conn:
        sql = await distinct_contexts_from(conn, reg_space, q)
        assert "RECURSIVE" in sql
        raw = await conn.fetchval("EXPLAIN (FORMAT JSON) " + sql)
        # The app pool decodes json itself; a bare connection returns text.
        plan = json.dumps(json.loads(raw) if isinstance(raw, str) else raw)
    assert "quad_ctx_pred" in plan, plan
    assert '"Seq Scan"' not in plan, plan


async def test_without_the_context_index_it_keeps_the_plain_distinct(space_impl, make_space):
    """A bulk import drops the index while it loads; the walk would then scan per graph."""
    from vitalgraph.db.sparql_sql.graph_registry import distinct_contexts_from
    from vitalgraph.db.sparql_sql.space_names import space_prefix
    sid = await make_space(f"{TEST_SPACE_PREFIX}gwalk_{uuid.uuid4().hex[:8]}")
    q = f"{space_prefix(sid)}_rdf_quad"
    async with space_impl.db_impl.connection_pool.acquire() as conn:
        tr = conn.transaction()
        await tr.start()
        try:
            await conn.execute(f"DROP INDEX idx_{space_prefix(sid)}_quad_ctx_pred")
            sql = await distinct_contexts_from(conn, sid, q)
        finally:
            await tr.rollback()
    assert sql.strip() == f"SELECT DISTINCT context_uuid FROM {q}"


async def test_the_repair_registers_an_unlisted_graph(space_impl, make_space):
    """register_graphs_from_data, now on the walk, still finds every graph."""
    from vitalgraph.db.sparql_sql.graph_registry import register_graphs_from_data
    sid = await make_space(f"{TEST_SPACE_PREFIX}gwalk_{uuid.uuid4().hex[:8]}")
    gs = [URIRef(f"urn:gwalk:r{i}") for i in range(3)]
    await space_impl.add_rdf_quads_batch_bulk(sid, [
        (URIRef(f"urn:gwalk:rs{i}"), URIRef("urn:gwalk:p"), URIRef("urn:gwalk:o"), g)
        for i, g in enumerate(gs)])
    async with space_impl.db_impl.connection_pool.acquire() as conn:
        await conn.execute("DELETE FROM graph WHERE space_id = $1", sid)
        assert await register_graphs_from_data(conn, sid) == 3
        listed = {r[0] for r in await conn.fetch(
            "SELECT graph_uri FROM graph WHERE space_id = $1", sid)}
    assert listed == {str(g) for g in gs}
