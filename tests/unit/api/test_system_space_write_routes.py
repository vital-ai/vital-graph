"""Every write route refuses a non-admin write to a system space (`issues/363`).

`sp_kg_types` holds the global KG types. Its REST type routes were admin-only,
but the ten SPARQL write routes and the two `/triples` write routes checked
`require_space_write` alone, which a wildcard `{'*': 'rw'}` grant passes. So a
non-admin could `CLEAR ALL` the global types with one request. The system-space
check now runs inside `require_space_write`, so every write route has it.

Each case asserts the refusal happens BEFORE the space manager is touched:
nothing is read or written for a refused request.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Header, HTTPException
from starlette.testclient import TestClient

from vitalgraph.auth.role_dependencies import require_space_write
from vitalgraph.constants import SP_KG_TYPES
from vitalgraph.endpoint.sparql_delete_endpoint import SPARQLDeleteEndpoint
from vitalgraph.endpoint.sparql_graph_endpoint import SPARQLGraphEndpoint
from vitalgraph.endpoint.sparql_insert_endpoint import SPARQLInsertEndpoint
from vitalgraph.endpoint.sparql_update_endpoint import SPARQLUpdateEndpoint
from vitalgraph.endpoint.triples_endpoint import TriplesEndpoint

USERS = {
    "admin": {"username": "a", "role": "admin", "spaces": {}},
    "wildcard": {"username": "w", "role": "user", "spaces": {"*": "rw"}},
    "named": {"username": "n", "role": "user", "spaces": {SP_KG_TYPES: "rw"}},
}

PROBE_G = "http://vital.ai/test/issue363/probe"
UPDATE = f"INSERT DATA {{ GRAPH <{PROBE_G}> {{ <urn:s> <urn:p> <urn:o> }} }}"
QUADS = {"quads": [{"s": "<urn:s>", "p": "<urn:p>", "o": "<urn:o>", "g": f"<{PROBE_G}>"}]}

# (method, path, kwargs) for every write route; the space goes in `space_id`.
ROUTES = [
    ("post", "/sparql/update", {"json": {"update": UPDATE}}),
    ("post", "/sparql/update-form", {"data": {"update": UPDATE}}),
    ("post", "/sparql/insert", {"json": {"update": UPDATE}}),
    ("post", "/sparql/insert-form", {"data": {"update": UPDATE}}),
    ("post", "/sparql/insert-data", {"json": {"rdf_data": "<urn:s> <urn:p> <urn:o> ."}}),
    ("post", "/sparql/delete", {"json": {"update": UPDATE}}),
    ("post", "/sparql/delete-form", {"data": {"update": UPDATE}}),
    ("post", "/graph", {"json": {"operation": "CREATE", "target_graph_uri": PROBE_G}}),
    ("put", "/graph", {"params": {"graph_uri": PROBE_G}}),
    ("delete", "/graph", {"params": {"graph_uri": PROBE_G}}),
    ("post", "/triples", {"params": {"graph_id": PROBE_G}, "json": QUADS}),
    ("delete", "/triples", {"params": {"graph_id": PROBE_G}, "json": QUADS}),
]
IDS = [f"{m.upper()} {p}" for m, p, _ in ROUTES]


async def fake_auth(authorization: str = Header(default="")):
    user = USERS.get(authorization.removeprefix("Bearer "))
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


@pytest.fixture()
def space_manager():
    return MagicMock(name="space_manager")


@pytest.fixture()
def client(space_manager):
    app = FastAPI()
    for cls in (SPARQLUpdateEndpoint, SPARQLInsertEndpoint, SPARQLDeleteEndpoint):
        app.include_router(cls(space_manager, fake_auth).router, prefix="/sparql")
    for cls in (SPARQLGraphEndpoint, TriplesEndpoint):
        app.include_router(cls(space_manager, fake_auth).router)
    return TestClient(app, raise_server_exceptions=False)


def _send(client, method, path, kwargs, space_id, who):
    kw = {k: (dict(v) if isinstance(v, dict) else v) for k, v in kwargs.items()}
    params = kw.pop("params", {})
    params["space_id"] = space_id
    return client.request(method.upper(), path, params=params,
                          headers={"Authorization": f"Bearer {who}"}, **kw)


@pytest.mark.parametrize("who", ["wildcard", "named"])
@pytest.mark.parametrize("method,path,kwargs", ROUTES, ids=IDS)
def test_a_non_admin_write_to_the_types_space_is_refused_before_any_work(
        client, space_manager, method, path, kwargs, who):
    r = _send(client, method, path, kwargs, SP_KG_TYPES, who)
    assert r.status_code == 403, (r.status_code, r.text)
    assert "requires admin" in r.json()["detail"]
    assert space_manager.mock_calls == [], "a refused write reached the space manager"


@pytest.mark.parametrize("method,path,kwargs", ROUTES, ids=IDS)
def test_the_same_grant_still_writes_an_ordinary_space(
        client, space_manager, method, path, kwargs):
    r = _send(client, method, path, kwargs, "sp_ordinary", "wildcard")
    assert r.status_code != 403, r.text
    assert space_manager.mock_calls, "the route never reached the space manager"


@pytest.mark.parametrize("method,path,kwargs", ROUTES, ids=IDS)
def test_an_admin_passes_the_check_on_the_types_space(
        client, space_manager, method, path, kwargs):
    r = _send(client, method, path, kwargs, SP_KG_TYPES, "admin")
    assert r.status_code != 403, r.text
    assert space_manager.mock_calls


def test_the_check_itself():
    with pytest.raises(HTTPException) as e:
        require_space_write(USERS["wildcard"], SP_KG_TYPES)
    assert e.value.status_code == 403
    require_space_write(USERS["admin"], SP_KG_TYPES)
    require_space_write(USERS["wildcard"], "sp_ordinary")
