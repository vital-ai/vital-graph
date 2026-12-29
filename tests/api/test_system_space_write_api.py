"""Live: a non-admin cannot write to `sp_kg_types` through any write route (`issues/363`).

The unit test (`tests/unit/api/test_system_space_write_routes.py`) mounts the
routers with a fake login. This one runs against the real server and database:
a real `user`-role login granted `sp_kg_types: rw` sends a harmless write
(an `INSERT DATA` into, or a graph operation on, a probe graph) through each of
the 12 write routes. Every one must answer 403, and the probe graph must stay
empty. The same login still writes its own space.

A `'*'` grant cannot be stored through the users API (`user_space_access`
references `space`), so it is exercised only in the unit test; a direct grant
takes the same `require_space_write` path.

Never sends CLEAR or DROP on a real graph. Cleans up as admin.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio

from vitalgraph.constants import SP_KG_TYPES
from vitalgraph.model.users_model import UserCreate

from .conftest import SERVER_URL, _is_local_target

pytestmark = [
    pytest.mark.api,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(not _is_local_target(),
                       reason="creates a user; local stacks only, as test_users_api.py"),
]

PROBE_G = f"http://vital.ai/test/issue363/{uuid.uuid4().hex[:8]}"
UPDATE = f"INSERT DATA {{ GRAPH <{PROBE_G}> {{ <urn:issue363:s> <urn:issue363:p> <urn:issue363:o> }} }}"
QUADS = {"quads": [{"s": "<urn:issue363:s>", "p": "<urn:issue363:p>",
                    "o": "<urn:issue363:o>", "g": f"<{PROBE_G}>"}]}

ROUTES = [
    ("POST", "/api/graphs/sparql/update", {"json": {"update": UPDATE}}),
    ("POST", "/api/graphs/sparql/update-form", {"data": {"update": UPDATE}}),
    ("POST", "/api/graphs/sparql/insert", {"json": {"update": UPDATE}}),
    ("POST", "/api/graphs/sparql/insert-form", {"data": {"update": UPDATE}}),
    ("POST", "/api/graphs/sparql/insert-data",
     {"json": {"rdf_data": "<urn:issue363:s> <urn:issue363:p> <urn:issue363:o> ."}}),
    ("POST", "/api/graphs/sparql/delete", {"json": {"update": UPDATE.replace("INSERT", "DELETE")}}),
    ("POST", "/api/graphs/sparql/delete-form", {"data": {"update": UPDATE.replace("INSERT", "DELETE")}}),
    ("POST", "/api/graphs/graph", {"json": {"operation": "CREATE", "target_graph_uri": PROBE_G}}),
    ("PUT", "/api/graphs/graph", {"params": {"graph_uri": PROBE_G}}),
    ("DELETE", "/api/graphs/graph", {"params": {"graph_uri": PROBE_G, "silent": "true"}}),
    ("POST", "/api/graphs/triples", {"params": {"graph_id": PROBE_G}, "json": QUADS}),
    ("DELETE", "/api/graphs/triples", {"params": {"graph_id": PROBE_G}, "json": QUADS}),
]
IDS = [f"{m} {p.removeprefix('/api/graphs')}" for m, p, _ in ROUTES]


async def _login(http, username, password):
    r = await http.post("/api/login", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _send(http, headers, method, path, kwargs, space_id):
    kw = {k: (dict(v) if isinstance(v, dict) else v) for k, v in kwargs.items()}
    params = kw.pop("params", {})
    params["space_id"] = space_id
    return await http.request(method, path, params=params, headers=headers, **kw)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def writer(vg_client, test_space):
    """A `user`-role login with rw on sp_kg_types and on its own test space."""
    spaces = [s.space for s in (await vg_client.spaces.list_spaces()).spaces]
    assert SP_KG_TYPES in spaces, f"{SP_KG_TYPES} is not on this stack"
    uc = UserCreate(username=f"issue363_{uuid.uuid4().hex[:8]}", password="TestPass123!",
                    full_name="issue 363 probe", email=f"issue363_{uuid.uuid4().hex[:8]}@example.com",
                    role="user")
    await vg_client.users.add_user(uc)
    try:
        for sp in (SP_KG_TYPES, test_space):
            g = await vg_client.users.grant_space_access(user_id=uc.username, space_id=sp,
                                                         access_level="rw")
            assert str(g.get("status", "")).lower().endswith("updated"), g
        async with httpx.AsyncClient(base_url=SERVER_URL, timeout=60) as http:
            yield http, await _login(http, uc.username, uc.password), test_space
    finally:
        await vg_client.users.delete_user(uc.username)


async def _probe_count(vg_client) -> int:
    """Triples in the probe graph of sp_kg_types, read as admin."""
    async with httpx.AsyncClient(base_url=SERVER_URL, timeout=60) as http:
        admin = await _login(http, "admin", "admin")
        r = await http.post("/api/graphs/sparql/query", params={"space_id": SP_KG_TYPES},
                            headers=admin, json={"query":
                            f"SELECT (COUNT(*) AS ?n) WHERE {{ GRAPH <{PROBE_G}> {{ ?s ?p ?o }} }}"})
        assert r.status_code == 200, r.text
        body = r.json()
        rows = (body.get("results") or {}).get("bindings") or body.get("bindings") or []
        return int(rows[0]["n"]["value"]) if rows else 0


@pytest.mark.parametrize("method,path,kwargs", ROUTES, ids=IDS)
async def test_a_non_admin_write_to_the_types_space_is_refused(writer, vg_client, method, path, kwargs):
    http, headers, _ = writer
    r = await _send(http, headers, method, path, kwargs, SP_KG_TYPES)
    assert r.status_code == 403, (r.status_code, r.text[:300])
    assert "requires admin" in r.json()["detail"]
    assert await _probe_count(vg_client) == 0, "a refused write reached sp_kg_types"


async def test_the_same_login_still_writes_its_own_space(writer):
    http, headers, space = writer
    r = await _send(http, headers, "POST", "/api/graphs/sparql/update",
                    {"json": {"update": UPDATE}}, space)
    assert r.status_code == 200, r.text[:300]
    r = await http.post("/api/graphs/sparql/query", params={"space_id": space}, headers=headers,
                        json={"query": f"ASK {{ GRAPH <{PROBE_G}> {{ <urn:issue363:s> ?p ?o }} }}"})
    assert r.status_code == 200 and r.json().get("boolean") is True, r.text[:300]
