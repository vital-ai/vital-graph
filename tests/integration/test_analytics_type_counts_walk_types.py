"""The analytics type counts walk the types, and count the same (`issues/383`).

`_type_counts_sql` replaces four queries that joined the quads to every term
whose text matched a pattern, which only the trigram index made cheap. That
index now covers literal terms only. This pins the new form to the old one's
rows: whole space and one graph, a type used in one graph only, and instance
URIs that contain the pattern words and must not be counted as types.
"""

from __future__ import annotations

import uuid

import pytest
from rdflib import URIRef

from .conftest import skip_no_infra, TEST_SPACE_PREFIX
from vitalgraph.db.sparql_sql.space_names import space_prefix
from vitalgraph.process.analytics_job import _type_counts_sql, _VITALTYPE

pytestmark = [pytest.mark.integration, skip_no_infra,
              pytest.mark.asyncio(loop_scope="session")]

H = "http://vital.ai/ontology/haley-ai-kg#"
NAME = URIRef("http://vital.ai/ontology/vital-core#hasName")

FILTERS = [
    "o_term.term_text LIKE '%Entity%'",
    "o_term.term_text LIKE '%Frame%' AND o_term.term_text NOT LIKE '%Edge%'",
    "o_term.term_text LIKE '%Slot%'",
    "o_term.term_text LIKE '%Edge_%'",
]


def _old_sql(t_quad, t_term, type_filter, gf):
    """The form `_type_counts_sql` replaced, verbatim apart from the filter."""
    return f"""
        SELECT o_term.term_text AS type_uri, COUNT(DISTINCT q.subject_uuid) AS cnt
        FROM {t_quad} q
        JOIN {t_term} p_term ON q.predicate_uuid = p_term.term_uuid
        JOIN {t_term} o_term ON q.object_uuid = o_term.term_uuid
        WHERE p_term.term_text = $1
          AND {type_filter}{gf}
        GROUP BY o_term.term_text
        ORDER BY cnt DESC
        LIMIT 50"""


async def test_the_walk_counts_what_the_term_join_counted(space_impl, make_space, pg_pool):
    sid = await make_space(f"{TEST_SPACE_PREFIX}antc_{uuid.uuid4().hex[:8]}")
    vt = URIRef(_VITALTYPE)
    g1, g2 = URIRef("urn:antc:g1"), URIRef("urn:antc:g2")
    types = {
        g1: [(f"{H}KGEntity", 5), (f"{H}KGFrame", 3), (f"{H}KGTextSlot", 4),
             (f"{H}Edge_hasKGSlot", 2), (f"{H}Edge_hasEntityKGFrame", 1)],
        g2: [(f"{H}KGEntity", 2), (f"{H}KGDoubleSlot", 6)],     # DoubleSlot only in g2
    }
    quads = []
    for g, ts in types.items():
        for t, n in ts:
            for i in range(n):
                # Instance URIs that contain the pattern words: not types, so
                # never counted, whichever form runs.
                s = URIRef(f"urn:antc:{g[-2:]}:Entity-Frame-Slot-Edge_{t[-10:]}:{i}")
                quads.append((s, vt, URIRef(t), g))
                quads.append((s, NAME, URIRef(f"urn:antc:SlotEntityFrame:{i}"), g))
    await space_impl.add_rdf_quads_batch_bulk(sid, quads)

    t_quad, t_term = f"{space_prefix(sid)}_rdf_quad", f"{space_prefix(sid)}_term"
    async with pg_pool.acquire() as conn:
        g1_ctx = await conn.fetchval(f"SELECT term_uuid FROM {t_term} WHERE term_text = $1", str(g1))
        for flt in FILTERS:
            for gf in ("", f" AND q.context_uuid = '{g1_ctx}'::uuid"):
                old = [tuple(r) for r in await conn.fetch(_old_sql(t_quad, t_term, flt, gf), _VITALTYPE)]
                new = [tuple(r) for r in await conn.fetch(_type_counts_sql(t_quad, t_term, flt, gf), _VITALTYPE)]
                assert sorted(new) == sorted(old), (flt, gf, old, new)
                assert old, (flt, gf)      # each case counts something
