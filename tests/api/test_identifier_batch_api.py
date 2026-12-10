"""Batch identifier endpoints and the idempotent add, through the API.

Plan: planning/planning_entity_registry/batch_identifier_endpoints_plan.md (§3 contract).
Index states, races and the operator script are pinned in-process on a scratch
database (tests/integration/test_identifier_batch_and_uniqueness.py); this module
pins what a client sees over HTTP:

* G1: malformed and over-limit requests are `invalid_request` in a 200 body;
* G2 / G3: a re-add is `already_exists` with the existing identifier and
  `holder_entity_id`; a declared value held elsewhere is `already_exists` with
  `identifier` null and the other holder;
* R1 agrees with `/identifiers/lookup`, reports misses as pairs, and the client's
  resubmitting helper completes;
* R2 separates unknown ids; R4 reports per item, in order;
* G8a: a read the database cancels is `query_failed` (HTTP 200), never `empty`;
* G12: `/capabilities` lists this release's features and limits.

Runs against the vg-test stack (:8002, Postgres :5433).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio

from vitalgraph.entity_registry.entity_identifier_batch_ops import LIMITS
from vitalgraph.entity_registry.entity_registry_schema import EntityRegistrySchema
from vitalgraph.model.entity_registry_model import EntityCreateRequest, IdentifierCreateRequest

pytestmark = [pytest.mark.api, pytest.mark.asyncio(loop_scope="session")]


def _uid():
    return uuid.uuid4().hex[:10]


async def _entity(vg_client, type_key="business", identifiers=None):
    r = await vg_client.entity_registry.create_entity(EntityCreateRequest(
        type_key=type_key, primary_name=f"Batch API {_uid()}", identifiers=identifiers))
    assert r.status == "created", f"{r.status}: {r.message}"
    return r.entity_id


async def _post(vg_client, path, body):
    reg = vg_client.entity_registry
    resp = await reg._make_authenticated_request("POST", reg._url(path), json=body)
    return resp.status_code, resp.json()


async def test_capabilities_lists_this_release(vg_client):
    r = await vg_client.entity_registry.get_capabilities()
    assert r.status == "ok"
    assert {"lookup_batch", "count_batch", "add_batch", "idempotent_identifier_add",
            "holder_entity_id", "resolve_merged"} <= set(r.features)
    assert r.limits == LIMITS


async def test_re_add_is_already_exists_with_the_identifier(vg_client, pg_conn):
    eid = await _entity(vg_client)
    req = IdentifierCreateRequest(identifier_namespace="BATCH_API_NS", identifier_value=_uid())
    first = await vg_client.entity_registry.add_identifier(eid, req)
    assert first.status == "created"
    again = await vg_client.entity_registry.add_identifier(eid, req)
    assert again.status == "already_exists", f"{again.status}: {again.message}"
    assert again.identifier is not None
    assert again.identifier.identifier_id == first.identifier.identifier_id
    assert again.holder_entity_id == eid
    n = await pg_conn.fetchval(
        "SELECT count(*) FROM entity_identifier WHERE entity_id = $1 AND identifier_value = $2 "
        "AND status = 'active'", eid, req.identifier_value)
    assert n == 1


@pytest_asyncio.fixture(loop_scope="session", scope="module")
async def declared_ns(pg_conn):
    ns = f"BATCH_DECL_{_uid().upper()}"
    type_id = await pg_conn.fetchval("SELECT type_id FROM entity_type WHERE type_key = 'business'")
    await pg_conn.execute(EntityRegistrySchema.declared_index_sql("business", ns, type_id)
                          .replace(" CONCURRENTLY", ""))
    yield ns
    await pg_conn.execute(
        f"DROP INDEX IF EXISTS {EntityRegistrySchema.declared_index_name('business', ns)}")


async def test_claim_names_the_other_holder(vg_client, declared_ns):
    a, b = await _entity(vg_client), await _entity(vg_client)
    req = IdentifierCreateRequest(identifier_namespace=declared_ns, identifier_value=_uid())
    assert (await vg_client.entity_registry.add_identifier(a, req)).status == "created"
    claim = await vg_client.entity_registry.add_identifier(b, req)
    assert claim.status == "already_exists"
    assert claim.identifier is None and claim.holder_entity_id == a


async def test_malformed_and_over_limit_requests_are_invalid_request_in_a_200(vg_client):
    cases = [
        ("/identifiers/lookup-batch", {"pairs": "nope"}),
        ("/identifiers/lookup-batch", ["not", "an", "object"]),
        ("/identifiers/lookup-batch", {"pairs": [{"namespace": "A", "value": str(i)}
                                                 for i in range(LIMITS["max_pairs_per_lookup"] + 1)]}),
        ("/identifiers/lookup-batch", {"pairs": [{"namespace": "A", "value": "1"}],
                                       "max_entities_per_pair": 101}),
        ("/identifiers/count-batch", {"entity_ids": "x", "namespaces": ["A"]}),
        ("/identifiers/count-batch", {"entity_ids": ["e"], "namespaces": [f"N{i}" for i in range(11)]}),
        ("/identifiers/add-batch", {"items": "x"}),
        ("/identifiers/add-batch", {"items": [{"entity_id": "e"}] * (LIMITS["max_items_per_add_batch"] + 1)}),
    ]
    for path, body in cases:
        code, data = await _post(vg_client, path, body)
        assert code == 200, (path, code, data)
        assert data["status"] == "invalid_request", (path, data)
        assert data["message"]
        if path.endswith("add-batch"):
            assert data["results"] is None, "a rejected request looked at no item"


async def test_lookup_batch_agrees_with_single_lookup(vg_client):
    v = _uid()
    a = await _entity(vg_client, "person", [IdentifierCreateRequest(
        identifier_namespace="BATCH_A", identifier_value=v)])
    b = await _entity(vg_client, "business", [IdentifierCreateRequest(
        identifier_namespace="BATCH_A", identifier_value=v), IdentifierCreateRequest(
        identifier_namespace="BATCH_B", identifier_value=v)])
    reg = vg_client.entity_registry
    r = await reg.lookup_by_identifiers(
        [("BATCH_A", v), ("BATCH_B", v), ("BATCH_A", v), ("BATCH_B", "missing")],
        include_identifiers=["BATCH_B"], include_counts=["BATCH_A"])
    assert r.status == "found" and r.complete is True
    single = await reg.lookup_by_identifier("BATCH_A", v)
    assert [m.entity_id for m in r.matches if m.namespace == "BATCH_A"] == \
        [e.entity_id for e in single.entities] == sorted([a, b])
    assert [(p.namespace, p.value) for p in r.not_found] == [("BATCH_B", "missing")]
    assert r.entities[a].type_key == "person" and r.entities[a].counts == {"BATCH_A": 1}
    assert [i.identifier_namespace for i in r.entities[b].identifiers] == ["BATCH_B"]
    assert r.entities[a].resolution is None, "not requested"

    # Over the wire, an entity carries only what was asked for.
    code, raw = await _post(vg_client, "/identifiers/lookup-batch",
                            {"pairs": [{"namespace": "BATCH_A", "value": v}]})
    assert code == 200 and set(raw["entities"][a]) == {"type_key", "entity_status"}

    empty = await reg.lookup_by_identifiers([("BATCH_A", f"none_{_uid()}")])
    assert empty.status == "empty" and empty.complete is True

    every = await reg.lookup_by_identifiers_all([("BATCH_A", v), ("BATCH_B", v)])
    assert every.complete and {m.entity_id for m in every.matches} == {a, b}


async def test_count_and_add_batch(vg_client):
    a = await _entity(vg_client)
    reg = vg_client.entity_registry
    v = _uid()
    r4 = await reg.add_identifiers([
        {"entity_id": a, "identifier_namespace": "BATCH_C", "identifier_value": v},
        {"entity_id": a, "identifier_namespace": "BATCH_C", "identifier_value": v},
        {"entity_id": "e_does_not_exist", "identifier_namespace": "BATCH_C", "identifier_value": v},
    ])
    assert r4.status == "partial"
    assert [(x.index, x.status) for x in r4.results] == [
        (0, "created"), (1, "already_exists"), (2, "invalid_request")]
    assert r4.results[1].identifier.identifier_id == r4.results[0].identifier.identifier_id

    r2 = await reg.count_identifiers([a, "e_does_not_exist"], ["BATCH_C"])
    assert r2.status == "found"
    assert r2.counts == {a: {"BATCH_C": 1}} and r2.unknown_ids == ["e_does_not_exist"]


async def test_a_cancelled_read_is_query_failed(vg_client, pg_conn):
    """The server's read is cancelled by the database: a 200 with query_failed, not empty."""
    tx = pg_conn.transaction()
    await tx.start()
    await pg_conn.execute("LOCK TABLE entity_identifier IN ACCESS EXCLUSIVE MODE")
    try:
        call = asyncio.ensure_future(_post(vg_client, "/identifiers/lookup-batch",
                                           {"pairs": [{"namespace": "BATCH_Q", "value": "1"}]}))
        cancelled = False
        mon = await _monitor_conn()
        try:
            for _ in range(200):
                pids = await mon.fetch(
                    "SELECT pid FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                    "AND datname = current_database() AND query ILIKE '%unnest%'")
                if pids:
                    for p in pids:
                        await mon.execute("SELECT pg_cancel_backend($1)", p["pid"])
                    cancelled = True
                    break
                await asyncio.sleep(0.05)
        finally:
            await mon.close()
        assert cancelled, "the server's read never waited on the lock"
        code, data = await call
    finally:
        await tx.rollback()
    assert code == 200
    assert data["status"] == "query_failed", data
    assert data["complete"] is False and data["matches"] == []


async def _monitor_conn():
    import asyncpg
    from .conftest import PG_DATABASE, PG_HOST, PG_PASSWORD, PG_PORT, PG_USER
    return await asyncpg.connect(host=PG_HOST, port=PG_PORT, database=PG_DATABASE,
                                 user=PG_USER, password=PG_PASSWORD)
