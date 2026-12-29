"""The trigram pending list on a real space (write-performance plan P1.2 T1).

* A new space's trigram index carries the pending-list limit.
* `clean_pending_list` merges what a write left pending, and the maintenance
  step does the same through the job.
* The migration sets the limit on an index created before it, and is a no-op
  the second time.
"""

from __future__ import annotations

import pytest
from rdflib import Literal, URIRef

from .conftest import skip_no_infra

from vitalgraph.db.sparql_sql import trgm_pending as tp
from vitalgraph.db.sparql_sql.space_names import space_prefix
from vitalgraph.process.maintenance_job import MaintenanceJob

pytestmark = [
    pytest.mark.integration,
    skip_no_infra,
    pytest.mark.asyncio(loop_scope="session"),
]

EX = "http://example.org/trgm-pending/"


def _quads(tag: str, n: int = 200):
    g = URIRef(f"{EX}graph")
    return [(URIRef(f"{EX}{tag}/s{i}"), URIRef(f"{EX}label"),
             Literal(f"a searchable label {tag} number {i}"), g) for i in range(n)]


async def test_a_new_space_has_the_limit(test_space, pg_pool):
    async with pg_pool.acquire() as c:
        assert await tp.pending_limit_kb(c, test_space) == tp.LIMIT_KB


async def test_a_write_leaves_entries_pending_and_the_clean_merges_them(
        space_impl, test_space, pg_pool):
    await space_impl.add_rdf_quads_batch_bulk(test_space, _quads("w"))
    async with pg_pool.acquire() as c:
        assert await tp.clean_pending_list(c, test_space) > 0
        assert await tp.clean_pending_list(c, test_space) == 0
        # The merged entries are searchable through the index.
        n = await c.fetchval(
            f"SELECT count(*) FROM {space_prefix(test_space)}_term "
            f"WHERE term_text LIKE '%label w number 1%'")
    assert n == 111     # 1, 10-19, 100-199


async def test_the_maintenance_step_merges_the_list(space_impl, test_space, pg_pool):
    await space_impl.add_rdf_quads_batch_bulk(test_space, _quads("m"))
    job = MaintenanceJob(pg_pool)
    out = await job._run_trgm_pending_clean([test_space])
    assert out and out[test_space] > 0, out
    assert await job._run_trgm_pending_clean([test_space]) is None


async def test_the_migration_sets_the_limit_once(test_space, pg_pool):
    import importlib.util
    import pathlib
    path = pathlib.Path(__file__).parents[2] / "scripts" / "migrate_trgm_pending_list_limit.py"
    spec = importlib.util.spec_from_file_location("migrate_trgm", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    name = tp.trgm_index_name(test_space)
    async with pg_pool.acquire() as c:
        await c.execute(f"ALTER INDEX {name} RESET (gin_pending_list_limit)")
        assert await tp.pending_limit_kb(c, test_space) is None
        assert await mig.find_targets(c, test_space) == [(test_space, name, None)]
        assert await mig.alter_with_retries(c, name, tp.LIMIT_KB, 2000, 3) == 1
        assert await tp.pending_limit_kb(c, test_space) == tp.LIMIT_KB
        assert await mig.find_targets(c, test_space) == [(test_space, name, tp.LIMIT_KB)]
