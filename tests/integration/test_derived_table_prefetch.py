"""The syncs' own tables are warmed before their INSERTs (write plan P1.3 step 3).

* Every btree index of the derived tables gets a probe that reads THAT index
  (EXPLAIN), including the partial, `COLLATE "C"` and array-keyed ones. A plain
  `EXISTS` probe let the planner pick any index on the same columns: the edge
  `(source, dest)` probe read `dst_src`, never `src_dst`.
* A warmed write derives exactly what a rebuild of the same quads does, and the
  warmer ran on all three tables with rows to probe.
* A warmer whose probes fail changes nothing.
"""

from __future__ import annotations

import json

import pytest
from rdflib import Literal, URIRef
from rdflib.namespace import XSD

from .conftest import skip_no_infra
from .test_new_subject_syncs_match_a_rebuild import CORE, EX, KG, _assert_derived_exact, _G

from vitalgraph.db.sparql_sql import write_prefetch as wp
from vitalgraph.db.sparql_sql.space_names import space_prefix
from vitalgraph.kg_impl.kg_backend_utils import create_backend_adapter

pytestmark = [
    pytest.mark.integration,
    skip_no_infra,
    pytest.mark.asyncio(loop_scope="session"),
]

# The tables the write prefetch probes (quad, edge) or warms (the other three).
TABLES = ("rdf_quad", "edge", "frame_slot", "entity_slot_sort", "frame_prop_sort")


def _graph(p: str, frames: int = 3, slots: int = 4) -> _G:
    g = _G(f"{p}entity")
    for f in range(frames):
        fu = f"{p}frame{f}"
        g.frame(fu)
        # What makes it a frame for `frame_prop_sort`, and two of the
        # properties that table sorts on (a text and a dateTime lane).
        g.add(fu, f"{CORE}vitaltype", URIRef(f"{KG}KGFrame"))
        g.add(fu, f"{CORE}hasName", Literal(f"frame {f} of {p}"))
        g.add(fu, "http://vital.ai/ontology/vital#hasObjectModificationDateTime",
              Literal(f"2026-12-{10 + f:02d}T10:00:00", datatype=XSD.dateTime))
        for s in range(slots):
            su = f"{p}frame{f}/slot{s}"
            g.slot(su, f"value {f}.{s}")
            g.edge(f"{su}/e", "Edge_hasKGSlot", fu, su)
        # One numeric slot per frame, so the numeric lanes have rows. Its own
        # slot: a slot with two value predicates has no single sort value.
        nu = f"{fu}/num"
        g.add(nu, f"{KG}hasKGSlotType", URIRef(f"{EX}NumSlotType"))
        g.add(nu, f"{KG}hasIntegerSlotValue", Literal(f * 10))
        g.edge(f"{nu}/e", "Edge_hasKGSlot", fu, nu)
    return g


@pytest.fixture
def write(test_space, space_impl, monkeypatch):
    monkeypatch.setattr(wp, "MIN_QUADS", 1)
    monkeypatch.setattr(wp, "ENABLED", True)
    monkeypatch.setattr(wp, "DERIVED", True)
    adapter = create_backend_adapter(space_impl)

    async def _do(tag: str, **kw):
        g = _graph(f"{EX}{tag}/", **kw)
        assert await adapter.upsert_objects_atomic(
            test_space, f"{EX}{tag}/graph", [g.entity], g.objects()) is True
    return _do


@pytest.fixture
def warmed(monkeypatch):
    """Every `warm_derived` result, by table."""
    seen = {}
    orig = wp.warm_derived

    async def spy(db_impl, conn, table, *a, **kw):
        out = await orig(db_impl, conn, table, *a, **kw)
        seen[table] = out
        return out
    monkeypatch.setattr(wp, "warm_derived", spy)
    return seen


def _scans(node, out):
    if "Index Name" in node:
        out.append(node["Index Name"])
    for ch in node.get("Plans", []):
        _scans(ch, out)
    return out


async def test_every_btree_index_gets_a_probe_that_reads_it(write, test_space, pg_pool):
    await write("pin")
    wp.reset_index_cache()
    async with pg_pool.acquire() as c, c.transaction():
        # On a fixture this small a seq scan plus a sort is the cheapest plan
        # for any probe, which says nothing about WHICH index the probe pins.
        # Without them, only an index that supplies the probe's order can
        # serve it; the assertion is that the intended one is the one chosen.
        await c.execute("SET LOCAL enable_seqscan = off")
        await c.execute("SET LOCAL enable_sort = off")
        for name in TABLES:
            table = f"{space_prefix(test_space)}_{name}"
            await c.execute(f"ANALYZE {table}")
            sample = await c.fetchval(
                f"SELECT json_agg(x)::text FROM (SELECT * FROM {table} LIMIT 20) x")
            assert sample, f"{table} is empty; the fixture wrote nothing to it"
            layouts = await wp.btree_layouts(c, table)
            assert layouts, table
            for lay in layouts:
                sql = wp.ordered_probe_sql(
                    table, lay, f"json_populate_recordset(NULL::{table}, $1::json) AS k")
                plan = json.loads(await c.fetchval("EXPLAIN (FORMAT JSON) " + sql, sample))
                used = _scans(plan[0]["Plan"], [])
                assert lay["name"] in used, f"{lay['name']}: the probe read {used}\n{sql}"
    wp.reset_index_cache()


async def test_a_warmed_write_derives_what_a_rebuild_does(write, warmed, test_space, pg_pool):
    await write("exact")
    p = space_prefix(test_space)
    for name in ("frame_slot", "entity_slot_sort", "frame_prop_sort"):
        out = warmed.get(f"{p}_{name}")
        assert out and out["rows"] > 0 and out["probes"] >= out["indexes"] > 0, (name, warmed)
    await _assert_derived_exact(pg_pool, test_space)


async def test_a_failing_warmer_changes_nothing(write, test_space, pg_pool, monkeypatch):
    async def boom(pool, jobs, timeout):
        raise RuntimeError("prefetch pool unavailable")
    monkeypatch.setattr(wp, "_run_jobs", boom)
    await write("boom")
    await _assert_derived_exact(pg_pool, test_space)
