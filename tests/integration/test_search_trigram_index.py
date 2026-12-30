"""Integration: CONTAINS/STRSTARTS/STRENDS use the GIN trigram index, and the
LIKE-metacharacter escaping preserves both index usage and correctness.

This is the EXPLAIN-based gate for
planning/planning_vector_geo/contains_like_metachar_escaping.md: it proves the
claim that escaping the needle (collect._like_escape) does NOT disable the
`idx_{space}_term_trgm` GIN index that makes substring search fast (the whole
reason CONTAINS compiles to LIKE rather than POSITION). Patterns are built with
the SAME helpers the emitter uses, so a regression in the escaping shows up here.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio

from .conftest import skip_no_infra, TEST_SPACE_PREFIX
from tests.performance.harness import (
    explain_json, uses_index, has_seq_scan_on, node_types)
from vitalgraph.db.sparql_sql.collect import _esc, _like_escape
from vitalgraph.db.sparql_sql.space_names import space_prefix
from vitalgraph.db.sparql_sql.trgm_pending import clean_pending_list

pytestmark = [pytest.mark.integration, skip_no_infra,
              pytest.mark.asyncio(loop_scope="session")]

# Enough rows that the planner prefers the GIN trigram index over a seq scan
# (proving it is *naturally chosen*, not forced).
N_FILLER = 15_000


def _needle(term: str) -> str:
    """The inlined LIKE needle exactly as filter_pushdown builds it."""
    return _esc(_like_escape(term))


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def trgm_space(pg_pool, make_space):
    sid = await make_space(f"{TEST_SPACE_PREFIX}trgm_{uuid.uuid4().hex[:8]}")
    async with pg_pool.acquire() as conn:
        rows = [(uuid.uuid4(), f"filler record {i} lorem ipsum dolor sit", "L")
                for i in range(N_FILLER)]
        rows += [
            (uuid.uuid4(), "promo save50%off today only", "L"),   # literal "50%"
            (uuid.uuid4(), "promo save500 off today only", "L"),  # wildcard decoy
            (uuid.uuid4(), "prefixtoken alpha starts here", "L"),  # STRSTARTS target
            (uuid.uuid4(), "beta ends with suffixtoken", "L"),     # STRENDS target
        ]
        await conn.copy_records_to_table(
            f"{space_prefix(sid)}_term", records=rows,
            columns=["term_uuid", "term_text", "term_type"])
        # Merge the GIN pending list, as the maintenance cycle does (plan P1.2
        # T1). The index's pending-list limit (32 MB) holds all 15k rows, and
        # with the whole index pending the planner rightly prefers a seq scan
        # over reading the list for a table this small. This test is about
        # the escaping, so it asks about the merged index.
        await clean_pending_list(conn, sid)
        await conn.execute(f"ANALYZE {space_prefix(sid)}_term")
    yield sid


def _literal_like(sid, pattern):
    """The term-set query exactly as filter_pushdown emits it for a non-STR search:
    `term_type = 'L' AND (...)`, which implies the index's predicate (issues/383)."""
    return (f"SELECT term_uuid FROM {space_prefix(sid)}_term "
            f"WHERE term_type = 'L' AND (term_text LIKE '{pattern}')")


async def _assert_uses_trgm(conn, sid, pattern):
    idx = f"idx_{space_prefix(sid)}_term_trgm"
    sql = _literal_like(sid, pattern)
    plan = await explain_json(conn, sql, analyze=True)
    assert uses_index(plan, idx), f"trgm index not used; nodes={node_types(plan)}\n{sql}"
    assert has_seq_scan_on(plan, [f"{space_prefix(sid)}_term"]) is None, (
        f"seq scan on term table; nodes={node_types(plan)}\n{sql}")
    return plan


async def test_contains_escaped_uses_trigram_index_and_is_correct(pg_pool, trgm_space):
    sid = trgm_space
    pattern = f"%{_needle('save50%off')}%"          # -> %save50\%off%
    async with pg_pool.acquire() as conn:
        await _assert_uses_trgm(conn, sid, pattern)
        # Correctness: the escaped % matches literally — the "save500" decoy,
        # which the old unescaped '%save50%off%' would have wrongly matched, is
        # excluded.
        texts = [r["term_text"] for r in await conn.fetch(
            f"SELECT term_text FROM {space_prefix(sid)}_term WHERE term_text LIKE '{pattern}'")]
    assert texts == ["promo save50%off today only"], texts


async def test_contains_plain_uses_trigram_index(pg_pool, trgm_space):
    sid = trgm_space
    async with pg_pool.acquire() as conn:
        await _assert_uses_trgm(conn, sid, f"%{_needle('save500')}%")


async def test_strstarts_uses_trigram_index(pg_pool, trgm_space):
    sid = trgm_space
    async with pg_pool.acquire() as conn:
        await _assert_uses_trgm(conn, sid, f"{_needle('prefixtoken')}%")


async def test_strends_uses_trigram_index(pg_pool, trgm_space):
    sid = trgm_space
    async with pg_pool.acquire() as conn:
        await _assert_uses_trgm(conn, sid, f"%{_needle('suffixtoken')}")


# -- literal terms only (issues/383) -------------------------------------------

async def test_the_index_holds_literal_terms_only(pg_pool, trgm_space):
    sid = trgm_space
    async with pg_pool.acquire() as conn:
        d = await conn.fetchval("SELECT pg_get_indexdef(to_regclass($1))",
                                f"idx_{space_prefix(sid)}_term_trgm")
    assert "WHERE (term_type = 'L'::bpchar)" in d, d


async def test_a_search_without_the_literal_predicate_cannot_use_it(pg_pool, trgm_space):
    """Why every pushed text search must carry `term_type = 'L'`: without it the
    planner cannot prove the partial index covers the rows."""
    sid = trgm_space
    idx = f"idx_{space_prefix(sid)}_term_trgm"
    sql = (f"SELECT term_uuid FROM {space_prefix(sid)}_term "
           f"WHERE term_text LIKE '%{_needle('save500')}%'")
    async with pg_pool.acquire() as conn:
        plan = await explain_json(conn, sql, analyze=False)
    assert not uses_index(plan, idx), node_types(plan)


async def test_sparql_text_search_literal_pushed_and_str_found_above_the_join(
        space_impl, make_space):
    """End to end. A plain CONTAINS matches literals only and is pushed down onto
    the literal-only index; CONTAINS / REGEX on STR(?s) still find URI matches,
    evaluated above the join instead."""
    from rdflib import Literal, URIRef
    sid = await make_space(f"{TEST_SPACE_PREFIX}trgmq_{uuid.uuid4().hex[:8]}")
    g = URIRef("urn:trgmq:g")
    name = URIRef("http://vital.ai/ontology/vital-core#hasName")
    await space_impl.add_rdf_quads_batch_bulk(sid, [
        (URIRef("urn:trgmq:alpha-needlezq-1"), name, Literal("plain one"), g),
        (URIRef("urn:trgmq:beta-2"), name, Literal("has needlezq inside"), g),
        (URIRef("urn:trgmq:gamma-3"), name, Literal("plain three"), g),
    ])

    async def run(flt):
        r = await space_impl.execute_sparql_query(
            sid, f"SELECT ?s WHERE {{ GRAPH <{g}> {{ ?s <{name}> ?n . FILTER({flt}) }} }}")
        return sorted(b["s"]["value"] for b in r["results"]["bindings"]), r.get("sql") or ""

    rows, sql = await run('CONTAINS(?n, "needlezq")')
    assert rows == ["urn:trgmq:beta-2"]
    assert "term_type = 'L'" in sql and "needlezq" in sql, sql

    rows, _ = await run('CONTAINS(STR(?s), "needlezq")')
    assert rows == ["urn:trgmq:alpha-needlezq-1"]
    rows, _ = await run('REGEX(STR(?s), "alpha-needle")')
    assert rows == ["urn:trgmq:alpha-needlezq-1"]
    # Without STR() a URI is a type error for CONTAINS: no row, as before.
    rows, _ = await run('CONTAINS(?s, "needlezq")')
    assert rows == []


async def test_a_class_translating_regex_keeps_the_index_and_its_answer(
        space_impl, make_space, pg_pool):
    """`\\p{L}` is matched COLLATE "und-x-icu", which the trigram index cannot
    serve; the push-down puts the pattern's required literal in front as a LIKE.
    Non-ASCII letters still match, which is what the collation is for."""
    import json
    from rdflib import Literal, URIRef
    sid = await make_space(f"{TEST_SPACE_PREFIX}trgmc_{uuid.uuid4().hex[:8]}")
    g = URIRef("urn:trgmc:g")
    name = URIRef("http://vital.ai/ontology/vital-core#hasName")
    await space_impl.add_rdf_quads_batch_bulk(sid, [
        (URIRef("urn:trgmc:1"), name, Literal("code-zq-é1"), g),     # \p{L} matches é
        (URIRef("urn:trgmc:2"), name, Literal("code-zq-a2"), g),
        (URIRef("urn:trgmc:3"), name, Literal("code-zq-12"), g),     # digit: no match
        (URIRef("urn:trgmc:4"), name, Literal("other-é1"), g),       # no literal run
    ])
    r = await space_impl.execute_sparql_query(
        sid, f'SELECT ?s WHERE {{ GRAPH <{g}> {{ ?s <{name}> ?n . '
             f'FILTER(REGEX(?n, "code-zq-\\\\p{{L}}")) }} }}')
    rows = sorted(b["s"]["value"] for b in r["results"]["bindings"])
    sql = r.get("sql") or ""
    assert rows == ["urn:trgmc:1", "urn:trgmc:2"], rows
    assert "LIKE '%code-zq-%'" in sql and "und-x-icu" in sql, sql

    # The literal the push-down leads with can be served by the index. On a
    # four-row table the planner would rather read `idx_term_type`, so that one
    # is dropped (rolled back) and sequential scans are off: what is left is
    # whether the trigram index is applicable at all.
    async with pg_pool.acquire() as conn:
        tr = conn.transaction()
        await tr.start()
        try:
            await conn.execute(f"DROP INDEX idx_{space_prefix(sid)}_term_type")
            await conn.execute("SET LOCAL enable_seqscan = off")
            raw = await conn.fetchval(
                f"EXPLAIN (FORMAT JSON) SELECT term_uuid FROM {space_prefix(sid)}_term "
                f"WHERE term_type = 'L' AND (term_text LIKE '%code-zq-%')")
        finally:
            await tr.rollback()
    plan = json.dumps(json.loads(raw) if isinstance(raw, str) else raw)
    assert f"idx_{space_prefix(sid)}_term_trgm" in plan, plan
