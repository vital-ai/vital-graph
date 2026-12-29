"""API: a read-only login can run SPARQL search; dropping or clearing a graph removes its index rows.

Both were confirmed by hand before; these pin them.

1. A `reader`-role login with an `r` grant on the space runs `vg:textSearch`,
   `vg:vectorSimilarity` and `vg:hybridSearch` through `/sparql/query` and finds
   the type it searched for, and still cannot write.
2. KG type search indexes a type in both the FTS and the vector table of
   `kgtype_default`, keyed by (subject, graph). `DROP GRAPH` and `CLEAR GRAPH`
   remove the graph's rows from both; another graph's rows stay.

The index rows are read directly from the test stack's database (`pg_conn`).
"""
from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
import pytest_asyncio

from ai_haley_kg_domain.model.KGEntityType import KGEntityType
from vitalgraph.db.sparql_sql.space_names import space_prefix
from vitalgraph.model.users_model import UserCreate

from .conftest import SERVER_URL, _is_local_target

pytestmark = [
    pytest.mark.api,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(not _is_local_target(),
                       reason="creates a user and reads the database; local stacks only"),
]

INDEX = "kgtype_default"
KG = "http://vital.ai/ontology/haley-ai-kg#"
NS = f"http://example.org/apitest/search_access/{uuid.uuid4().hex[:8]}/"
G_READ, G_DROP, G_CLEAR = NS + "g/read", NS + "g/drop", NS + "g/clear"
# A word no other type contains, so the searches can only match these.
WORD = f"zq{uuid.uuid4().hex[:10]}"


def _etype(graph: str) -> KGEntityType:
    t = KGEntityType()
    t.URI = f"{NS}type/{graph.rsplit('/', 1)[-1]}"
    t.name = f"{WORD} {graph.rsplit('/', 1)[-1]} vessel"
    t.kGraphDescription = f"A sailing ship used for {WORD} trade across the ocean."
    return t


def _uid(uri: str):
    from vitalgraph.db.sparql_sql.sparql_sql_space_impl import _generate_term_uuid
    return _generate_term_uuid(uri, "U")


async def _rows(pg_conn, space_id: str, graph: str) -> dict:
    p = space_prefix(space_id)
    g = _uid(graph)
    return {kind: await pg_conn.fetchval(f"SELECT count(*) FROM {p}_{kind}_{INDEX} WHERE context_uuid = $1", g)
            for kind in ("fts", "vec")}


async def _until(pred, timeout=120.0):
    for _ in range(int(timeout / 0.5)):
        if await pred():
            return True
        await asyncio.sleep(0.5)
    return await pred()


async def _login(http, username, password):
    r = await http.post("/api/login", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def indexed(vg_client, test_space, pg_conn):
    """Type search on the test space, one indexed type in each of three graphs."""
    setup = await vg_client.kgtypes.setup_search(test_space)
    assert setup.is_success, setup.message
    types = {}
    for g in (G_READ, G_DROP, G_CLEAR):
        await vg_client.graphs.create_graph(test_space, g)
        t = _etype(g)
        r = await vg_client.objects.create_objects(test_space, g, [t])
        assert r.is_success, r
        types[g] = str(t.URI)
    for g in types:
        async def both():
            n = await _rows(pg_conn, test_space, g)
            return n["fts"] >= 1 and n["vec"] >= 1
        assert await _until(both), f"{g} never indexed: {await _rows(pg_conn, test_space, g)}"
    yield {"space_id": test_space, "types": types}


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def reader(vg_client, indexed):
    uc = UserCreate(username=f"search_reader_{uuid.uuid4().hex[:8]}", password="TestPass123!",
                    full_name="search reader", email=f"sr_{uuid.uuid4().hex[:8]}@example.com", role="reader")
    await vg_client.users.add_user(uc)
    try:
        g = await vg_client.users.grant_space_access(user_id=uc.username, space_id=indexed["space_id"],
                                                     access_level="r")
        assert str(g.get("status", "")).lower().endswith("updated"), g
        async with httpx.AsyncClient(base_url=SERVER_URL, timeout=60) as http:
            yield http, await _login(http, uc.username, uc.password)
    finally:
        await vg_client.users.delete_user(uc.username)


def _search(fn: str) -> str:
    args = {"textSearch": f'"{WORD}", "{INDEX}"',
            "vectorSimilarity": f'"sailing ship for ocean trade", "{INDEX}"',
            "hybridSearch": f'"{WORD} sailing ship", "{INDEX}", 0.5'}[fn]
    return f"""PREFIX vc: <http://vital.ai/ontology/vital-core#>
PREFIX vg: <http://vital.ai/ontology/vitalgraph#>
SELECT ?s ?score WHERE {{
  GRAPH <{G_READ}> {{
    ?s vc:vitaltype <{KG}KGEntityType> .
    BIND(vg:{fn}(?s, {args}) AS ?score)
    FILTER(BOUND(?score))
  }}
}} ORDER BY DESC(?score)"""


@pytest.mark.parametrize("fn", ["textSearch", "vectorSimilarity", "hybridSearch"])
async def test_a_read_only_login_runs_sparql_search(reader, indexed, fn):
    http, headers = reader
    r = await http.post("/api/graphs/sparql/query", params={"space_id": indexed["space_id"]},
                        headers=headers, json={"query": _search(fn)})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    rows = (body.get("results") or {}).get("bindings") or body.get("bindings") or []
    hits = [b["s"]["value"] for b in rows]
    assert indexed["types"][G_READ] in hits, (fn, hits, body.get("message"))


async def test_the_read_only_login_still_cannot_write(reader, indexed):
    http, headers = reader
    r = await http.post("/api/graphs/sparql/update", params={"space_id": indexed["space_id"]}, headers=headers,
                        json={"update": f"INSERT DATA {{ GRAPH <{G_READ}> {{ <urn:x> <urn:p> <urn:o> }} }}"})
    assert r.status_code == 403, r.text[:300]


async def _admin(http):
    return await _login(http, "admin", "admin")


async def test_dropping_a_graph_removes_its_index_rows(indexed, pg_conn):
    space = indexed["space_id"]
    async with httpx.AsyncClient(base_url=SERVER_URL, timeout=120) as http:
        r = await http.delete("/api/graphs/graph", headers=await _admin(http),
                              params={"space_id": space, "graph_uri": G_DROP})
        assert r.status_code == 200 and r.json().get("success") is not False, r.text[:300]

    async def gone():
        return await _rows(pg_conn, space, G_DROP) == {"fts": 0, "vec": 0}
    assert await _until(gone), await _rows(pg_conn, space, G_DROP)
    kept = await _rows(pg_conn, space, G_READ)
    assert kept["fts"] >= 1 and kept["vec"] >= 1, kept


async def test_clearing_a_graph_removes_its_index_rows(indexed, pg_conn):
    space = indexed["space_id"]
    async with httpx.AsyncClient(base_url=SERVER_URL, timeout=120) as http:
        r = await http.post("/api/graphs/graph", headers=await _admin(http), params={"space_id": space},
                            json={"operation": "CLEAR", "target_graph_uri": G_CLEAR})
        assert r.status_code == 200 and r.json().get("success") is not False, r.text[:300]

    async def gone():
        return await _rows(pg_conn, space, G_CLEAR) == {"fts": 0, "vec": 0}
    assert await _until(gone), await _rows(pg_conn, space, G_CLEAR)
    kept = await _rows(pg_conn, space, G_READ)
    assert kept["fts"] >= 1 and kept["vec"] >= 1, kept
