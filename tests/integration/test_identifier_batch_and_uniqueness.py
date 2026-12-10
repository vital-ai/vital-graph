"""Integration: batch identifier reads, idempotent adds, and the per-entity unique index.

Plan: planning/planning_entity_registry/batch_identifier_endpoints_plan.md.

Everything here runs in-process against a SCRATCH database with its own registry
schema, on the vg-test cluster (:5433). Several cases need the per-entity unique
index on the whole `entity_identifier` table, in each of its states (absent,
building, invalid, valid), and some need a concurrent index build held open: none
of that may happen to the shared test database the API tests and the server use.

What is pinned:

* adds are idempotent in every index state (G2), including 20 concurrent adds of
  one new value and a row written by a non-API writer between the check and the
  insert (the backstop);
* a declared value held by another entity is still a claim (G3);
* the read-back race: retried once, `store_failed` on a second miss;
* `create_entity` and the JSONL import write a value listed twice once;
* R1 / R2 / R4 semantics: cap ranking, duplicate-tolerant reads, budgets with
  merge resolution, resolution outcomes, status values, `query_failed` on a
  cancelled read, `store_failed` on a failed write;
* `get_entities` equals `get_entity` (R5);
* the operator script (report, build, repair, retries, lock timeout, the script's
  own session timeouts) and availability while it runs;
* the same-as report and the `acquired_by` relationship types (R6, R7).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import uuid
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from .conftest import PG_HOST, PG_PORT, PG_USER, PG_PASSWORD, skip_no_infra

pytestmark = [pytest.mark.integration, skip_no_infra,
              pytest.mark.asyncio(loop_scope="session")]

ROOT = Path(__file__).resolve().parents[2]
CONN = dict(host=PG_HOST, port=PG_PORT, user=PG_USER, password=PG_PASSWORD)


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _uid():
    return uuid.uuid4().hex[:10]


@pytest_asyncio.fixture(loop_scope="session", scope="module")
async def scratch():
    """A scratch database with the registry schema, seeds and views. Yields its name."""
    from vitalgraph.entity_registry.entity_registry_schema import EntityRegistrySchema
    db = f"idbatch_{_uid()}"
    admin = await asyncpg.connect(database="postgres", **CONN)
    await admin.execute(f"CREATE DATABASE {db}")
    try:
        conn = await asyncpg.connect(database=db, **CONN)
        s = EntityRegistrySchema()
        for sql in (s.create_tables_sql() + s.migrations_sql() + s.create_indexes_sql()
                    + s.create_views_sql()):
            await conn.execute(sql)
        for seed in (s.seed_entity_types_sql(), s.seed_entity_categories_sql(),
                     s.seed_location_types_sql(), s.seed_relationship_types_sql()):
            await conn.execute(seed)
        await conn.close()
        yield db
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        await admin.close()


@pytest_asyncio.fixture(loop_scope="session", scope="module")
async def pool(scratch):
    p = await asyncpg.create_pool(database=scratch, min_size=2, max_size=30, **CONN)
    yield p
    await p.close()


@pytest_asyncio.fixture(loop_scope="session", scope="module")
async def registry(pool):
    from vitalgraph.entity_registry.entity_registry_impl import EntityRegistryImpl
    return EntityRegistryImpl(pool)


@pytest_asyncio.fixture(loop_scope="session")
async def no_index(pool):
    """Each index-state test starts and ends with the per-entity index absent."""
    from vitalgraph.entity_registry.entity_identifier_ops import PER_ENTITY_INDEX
    async with pool.acquire() as c:
        await c.execute(f"DROP INDEX IF EXISTS {PER_ENTITY_INDEX}")
    yield
    async with pool.acquire() as c:
        await c.execute(f"DROP INDEX IF EXISTS {PER_ENTITY_INDEX}")


async def _type_id(pool, key="business"):
    async with pool.acquire() as c:
        return await c.fetchval("SELECT type_id FROM entity_type WHERE type_key = $1", key)


async def _entity(pool, status="active", type_key="business", name="Probe"):
    eid = f"e_{_uid()}"
    tid = await _type_id(pool, type_key)
    async with pool.acquire() as c:
        await c.execute(
            "INSERT INTO entity (entity_id, entity_type_id, primary_name, status) "
            "VALUES ($1, $2, $3, $4)", eid, tid, name, status)
    return eid


async def _register_ns(pool, *namespaces):
    """identifier_type rows (a foreign key) for namespaces written by raw SQL."""
    async with pool.acquire() as c:
        await c.executemany("INSERT INTO identifier_type (type_key, type_label) VALUES ($1, $1) "
                            "ON CONFLICT (type_key) DO NOTHING", [(n,) for n in namespaces])


async def _raw_ident(pool, eid, ns, value, is_primary=False):
    """A row written outside the API (no check, no lock), as old code or SQL would."""
    await _register_ns(pool, ns)
    async with pool.acquire() as c:
        return await c.fetchval(
            "INSERT INTO entity_identifier (entity_id, identifier_namespace, identifier_value, "
            "is_primary, entity_type_id) VALUES ($1, $2, $3, $4, "
            "(SELECT entity_type_id FROM entity WHERE entity_id = $1::varchar)) "
            "RETURNING identifier_id", eid, ns, value, is_primary)


async def _active_rows(pool, eid, ns, value):
    async with pool.acquire() as c:
        return await c.fetchval(
            "SELECT count(*) FROM entity_identifier WHERE entity_id = $1 AND "
            "identifier_namespace = $2 AND identifier_value = $3 AND status = 'active'",
            eid, ns, value)


async def _log_count(pool, eid, change_type="identifier_added"):
    async with pool.acquire() as c:
        return await c.fetchval(
            "SELECT count(*) FROM entity_change_log WHERE entity_id = $1 AND change_type = $2",
            eid, change_type)


async def _index_state(pool):
    script = _load("pe_script", "apps/entity_registry/per_entity_unique_identifiers.py")
    async with pool.acquire() as c:
        return await script.index_state(c)


async def _build_index(pool):
    from vitalgraph.entity_registry.entity_identifier_ops import PER_ENTITY_INDEX_SQL
    async with pool.acquire() as c:
        await c.execute(PER_ENTITY_INDEX_SQL)


# ---------------------------------------------------------------------------
# G2 / G3: idempotent add, every index state
# ---------------------------------------------------------------------------

async def _assert_idempotent(registry, pool, eid, ns="NS_A"):
    from vitalgraph.entity_registry.entity_identifier_ops import IdentifierAlreadyHeld
    value = _uid()
    created = await registry.add_identifier(eid, ns, value)
    assert created['identifier_value'] == value
    with pytest.raises(IdentifierAlreadyHeld) as held:
        await registry.add_identifier(eid, ns, value)
    assert held.value.identifier['identifier_id'] == created['identifier_id']
    assert held.value.holder == eid
    assert await _active_rows(pool, eid, ns, value) == 1
    return value


async def test_absent_index_add_is_idempotent(registry, pool, no_index):
    assert await _index_state(pool) == "absent"
    eid = await _entity(pool)
    before = await _log_count(pool, eid)
    await _assert_idempotent(registry, pool, eid)
    assert await _log_count(pool, eid) == before + 1, "one change-log row for one real add"


async def test_absent_index_concurrent_adds_converge(registry, pool, no_index):
    from vitalgraph.entity_registry.entity_identifier_ops import IdentifierAlreadyHeld
    eid = await _entity(pool)
    value = _uid()
    results = await asyncio.gather(*[registry.add_identifier(eid, "NS_A", value)
                                     for _ in range(20)], return_exceptions=True)
    created = [r for r in results if isinstance(r, dict)]
    held = [r for r in results if isinstance(r, IdentifierAlreadyHeld)]
    others = [r for r in results if not isinstance(r, (dict, IdentifierAlreadyHeld))]
    assert not others, others
    assert len(created) == 1 and len(held) == 19
    assert await _active_rows(pool, eid, "NS_A", value) == 1


async def test_valid_index_add_is_idempotent_and_retract_allows_readd(registry, pool, no_index):
    await _build_index(pool)
    assert await _index_state(pool) == "valid"
    eid = await _entity(pool)
    before = await _log_count(pool, eid)
    value = await _assert_idempotent(registry, pool, eid)
    assert await _log_count(pool, eid) == before + 1
    async with pool.acquire() as c:
        iid = await c.fetchval(
            "SELECT identifier_id FROM entity_identifier WHERE entity_id = $1 AND "
            "identifier_value = $2 AND status = 'active'", eid, value)
    assert await registry.retract_identifier(iid)
    again = await registry.add_identifier(eid, "NS_A", value)
    assert again['identifier_id'] != iid
    assert await _active_rows(pool, eid, "NS_A", value) == 1


async def test_invalid_index_add_is_idempotent(registry, pool, no_index):
    # A build that fails on existing duplicates leaves an INVALID index.
    eid = await _entity(pool)
    dup = _uid()
    await _raw_ident(pool, eid, "NS_DUP", dup)
    await _raw_ident(pool, eid, "NS_DUP", dup)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _build_index(pool)
    assert await _index_state(pool) == "invalid"
    other = await _entity(pool)
    await _assert_idempotent(registry, pool, other)
    # Clean the planted duplicate so later index builds in this module succeed.
    async with pool.acquire() as c:
        await c.execute("UPDATE entity_identifier SET status = 'retracted' WHERE entity_id = $1", eid)


async def test_building_index_add_is_idempotent_and_backstop_holds(registry, pool, no_index,
                                                                   monkeypatch):
    """A real CONCURRENTLY build held between indisready and indisvalid."""
    from vitalgraph.entity_registry.entity_identifier_ops import (
        IdentifierAlreadyHeld, PER_ENTITY_INDEX, PER_ENTITY_INDEX_SQL)
    eid = await _entity(pool)
    held_value = _uid()
    await registry.add_identifier(eid, "NS_A", held_value)

    holder = await pool.acquire()       # an old snapshot keeps the build waiting
    builder = await pool.acquire()
    tx = holder.transaction(isolation="repeatable_read")
    await tx.start()
    await holder.fetchval("SELECT 1")
    build = asyncio.ensure_future(builder.execute(PER_ENTITY_INDEX_SQL))
    try:
        for _ in range(300):
            async with pool.acquire() as c:
                row = await c.fetchrow(
                    "SELECT i.indisready, i.indisvalid FROM pg_class c JOIN pg_index i "
                    "ON i.indexrelid = c.oid WHERE c.relname = $1", PER_ENTITY_INDEX)
            if row and row['indisready'] and not row['indisvalid']:
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("the build never reached ready-but-not-valid")
        assert await _index_state(pool) == "building"

        # Re-add of a held value, and a new value, while the index enforces but isn't valid.
        with pytest.raises(IdentifierAlreadyHeld):
            await registry.add_identifier(eid, "NS_A", held_value)
        await registry.add_identifier(eid, "NS_A", _uid())

        # Backstop: a non-API writer inserts the row between the check and the insert.
        sneaky = _uid()
        real_active = registry._active_identifier
        calls = {"n": 0}

        async def check_then_sneak(conn, e, ns, v):
            calls["n"] += 1
            if calls["n"] == 1:          # the serialized check inside _try_add
                await _raw_ident(pool, e, ns, v)
                return None
            return await real_active(conn, e, ns, v)

        monkeypatch.setattr(registry, "_active_identifier", check_then_sneak)
        with pytest.raises(IdentifierAlreadyHeld):
            await registry.add_identifier(eid, "NS_A", sneaky)
        monkeypatch.setattr(registry, "_active_identifier", real_active)
        assert await _active_rows(pool, eid, "NS_A", sneaky) == 1
    finally:
        await tx.commit()
        await pool.release(holder)
        await build
        await pool.release(builder)
    assert await _index_state(pool) == "valid"


async def test_declared_value_claims(registry, pool, no_index):
    from vitalgraph.entity_registry.entity_identifier_ops import (
        IdentifierAlreadyHeld, IdentifierClaimed)
    from vitalgraph.entity_registry.entity_registry_schema import EntityRegistrySchema
    ns = f"DECL_{_uid().upper()}"
    tid = await _type_id(pool)
    async with pool.acquire() as c:
        await c.execute(EntityRegistrySchema.declared_index_sql("business", ns, tid)
                        .replace(" CONCURRENTLY", ""))
    try:
        a, b = await _entity(pool), await _entity(pool)
        value = _uid()
        await registry.add_identifier(a, ns, value)
        for state in ("absent", "valid"):
            if state == "valid":
                await _build_index(pool)
            with pytest.raises(IdentifierAlreadyHeld) as same:
                await registry.add_identifier(a, ns, value)        # holder re-adds: G2
            assert same.value.identifier['entity_id'] == a
            with pytest.raises(IdentifierClaimed) as other:
                await registry.add_identifier(b, ns, value)        # another entity: G3
            assert not isinstance(other.value, IdentifierAlreadyHeld)
            assert other.value.holder == a
    finally:
        async with pool.acquire() as c:
            await c.execute(f"DROP INDEX IF EXISTS {EntityRegistrySchema.declared_index_name('business', ns)}")


async def test_read_back_race_retries_then_store_failed(registry, pool, no_index, monkeypatch):
    from vitalgraph.entity_registry.entity_identifier_ops import IdentifierStoreFailed
    eid = await _entity(pool)
    value = _uid()
    first = await registry.add_identifier(eid, "NS_A", value)
    real_active = registry._active_identifier
    calls = {"n": 0}

    async def vanishing(conn, e, ns, v):
        calls["n"] += 1
        if calls["n"] == 2:              # the read-back after the check found it held
            async with pool.acquire() as c:
                await c.execute("UPDATE entity_identifier SET status = 'retracted' "
                                "WHERE identifier_id = $1", first['identifier_id'])
            return None
        return await real_active(conn, e, ns, v)

    monkeypatch.setattr(registry, "_active_identifier", vanishing)
    again = await registry.add_identifier(eid, "NS_A", value)
    assert again['identifier_id'] != first['identifier_id'], "retried once, created anew"

    async def always_gone(conn, e, ns, v):
        return None

    # Every read-back empty while the add keeps conflicting: store_failed, not a loop.
    async def conflicting_try_add(*a, **k):
        return None
    monkeypatch.setattr(registry, "_try_add", conflicting_try_add)
    monkeypatch.setattr(registry, "_active_identifier", always_gone)
    with pytest.raises(IdentifierStoreFailed):
        await registry.add_identifier(eid, "NS_A", value)


async def test_create_entity_and_import_write_a_repeated_value_once(registry, pool, no_index,
                                                                    tmp_path):
    for state in ("absent", "valid"):
        if state == "valid":
            await _build_index(pool)
        value = _uid()
        ent = await registry.create_entity(
            "business", f"Dup {state}",
            identifiers=[{"identifier_namespace": "NS_A", "identifier_value": value},
                         {"identifier_namespace": "NS_A", "identifier_value": value,
                          "is_primary": True}])
        assert await _active_rows(pool, ent['entity_id'], "NS_A", value) == 1
        async with pool.acquire() as c:
            assert await c.fetchval(
                "SELECT is_primary FROM entity_identifier WHERE entity_id = $1",
                ent['entity_id']), "is_primary kept from the repeated entry"

        imp = _load("import_jsonl", "apps/entity_registry/entity_import_jsonl.py")
        eid = f"e_{_uid()}"
        path = tmp_path / f"import_{state}.jsonl"
        path.write_text(json.dumps({
            "entity_id": eid, "type_key": "business", "primary_name": "Imported",
            "identifiers": [{"namespace": "NS_A", "value": value},
                            {"namespace": "NS_A", "value": value}]}) + "\n")
        maps = await imp._resolve_type_id_maps(pool)
        assert await imp.insert_entities(pool, str(path), maps) == 1
        assert await _active_rows(pool, eid, "NS_A", value) == 1


# ---------------------------------------------------------------------------
# R1 / R2
# ---------------------------------------------------------------------------

async def test_lookup_cap_ranks_live_entities_and_ignores_duplicates_and_deleted(registry, pool):
    ns, value = f"CAP_{_uid()}", _uid()
    # 15 merged with the LOWEST ids, then 15 active.
    merged = [f"e_0{_uid()}" for _ in range(15)]
    active = [f"e_9{_uid()}" for _ in range(15)]
    tid = await _type_id(pool)
    async with pool.acquire() as c:
        for e in merged:
            await c.execute("INSERT INTO entity (entity_id, entity_type_id, primary_name, status) "
                            "VALUES ($1, $2, 'M', 'merged')", e, tid)
        for e in active:
            await c.execute("INSERT INTO entity (entity_id, entity_type_id, primary_name, status) "
                            "VALUES ($1, $2, 'A', 'active')", e, tid)
    for e in merged + active:
        await _raw_ident(pool, e, ns, value)
    await _raw_ident(pool, active[0], ns, value)          # a duplicate row: one match still
    r = await registry.lookup_identifiers_batch([(ns, value)], max_entities_per_pair=20)
    got = [m['entity_id'] for m in r['matches']]
    assert set(active) <= set(got) and len(got) == 20
    assert set(got) - set(active) == set(sorted(merged)[:5])
    assert got == sorted(got), "kept entities listed in entity_id order"
    assert r['capped'] == [{'namespace': ns, 'value': value}]
    assert r['status'] == 'found' and r['complete'] is True

    # Exactly the cap, plus deleted holders: not capped.
    ns2 = f"CAP2_{_uid()}"
    for e in active[:5] + merged[:15]:
        await _raw_ident(pool, e, ns2, value)
    for _ in range(5):
        await _raw_ident(pool, await _entity(pool, status="deleted"), ns2, value)
    r2 = await registry.lookup_identifiers_batch([(ns2, value)], max_entities_per_pair=20)
    assert len(r2['matches']) == 20 and r2['capped'] == []


async def test_lookup_pairs_namespaces_counts_and_repeats(registry, pool):
    a, b = await _entity(pool, type_key="person"), await _entity(pool)
    v = _uid()
    await _raw_ident(pool, a, "NS_A", v)
    await _raw_ident(pool, b, "NS_B", v)
    for i in range(3):
        await _raw_ident(pool, a, "NS_C", f"c{i}")
    await _raw_ident(pool, a, "NS_C", "c0")                # duplicate row
    r = await registry.lookup_identifiers_batch(
        [("NS_A", v), ("NS_B", v), ("NS_A", v), ("NS_A", "missing")],
        include_identifiers=["NS_C"], include_counts=["NS_C", "NS_Z"])
    assert [(m['namespace'], m['entity_id']) for m in r['matches']] == [("NS_A", a), ("NS_B", b)]
    assert r['not_found'] == [{'namespace': 'NS_A', 'value': 'missing'}]
    assert r['entities'][a]['counts'] == {'NS_C': 3, 'NS_Z': 0}, "distinct values (G6)"
    assert len(r['entities'][a]['identifiers']) == 4, "rows as stored, as /identifiers/list"
    assert r['entities'][a]['type_key'] == 'person'
    assert 'resolution' not in r['entities'][a]
    # Every match agrees with the single lookup.
    for ns in ("NS_A", "NS_B"):
        single = {e['entity_id'] for e in await registry.lookup_by_identifier(ns, v)}
        assert single == {m['entity_id'] for m in r['matches'] if m['namespace'] == ns}
    empty = await registry.lookup_identifiers_batch([("NS_A", "nope")])
    assert empty['status'] == 'empty' and empty['complete'] is True


async def test_lookup_budget_answers_a_prefix_and_resubmission_completes(registry, pool):
    holders = [await _entity(pool) for _ in range(100)]
    ns = f"BUD_{_uid()}"
    await _register_ns(pool, ns)
    async with pool.acquire() as c:
        await c.executemany(
            "INSERT INTO entity_identifier (entity_id, identifier_namespace, identifier_value) "
            "VALUES ($1, $2, $3)", [(e, ns, f"v{j}") for e in holders for j in range(51)])
    pairs = [(ns, f"v{j}") for j in range(51)]
    r = await registry.lookup_identifiers_batch(pairs, max_entities_per_pair=100)
    assert len(r['matches']) == 5000 and r['complete'] is False
    assert r['unanswered'] == [{'namespace': ns, 'value': 'v50'}]
    rest = await registry.lookup_identifiers_batch([(ns, "v50")], max_entities_per_pair=100)
    assert rest['complete'] and len(rest['matches']) == 100


async def test_lookup_budget_counts_canonical_entities(registry, pool):
    """A pair held by 100 merged entities, each resolving to its own canonical, every
    entity holding 100 identifiers: exactly 20,000, answered in one response. A second
    such pair (different entities) would exceed the budget, so it is unanswered."""
    ns, inc = f"RM_{_uid()}", f"INC_{_uid()}"
    await _register_ns(pool, ns, inc)

    async def group(value):
        holders = [await _entity(pool, status="merged") for _ in range(100)]
        canon = [await _entity(pool) for _ in range(100)]
        async with pool.acquire() as c:
            await c.executemany(
                "INSERT INTO entity_same_as (source_entity_id, target_entity_id) VALUES ($1, $2)",
                list(zip(holders, canon)))
            await c.executemany(
                "INSERT INTO entity_identifier (entity_id, identifier_namespace, identifier_value) "
                "VALUES ($1, $2, $3)",
                [(e, inc, f"i{j}") for e in holders + canon for j in range(100)]
                + [(e, ns, value) for e in holders])
        return holders

    holders = await group("one")
    await group("two")
    r = await registry.lookup_identifiers_batch(
        [(ns, "one"), (ns, "two")], include_identifiers=[inc],
        max_entities_per_pair=100, max_identifiers_per_entity=100, resolve_merged=True)
    assert r['unanswered'] == [{'namespace': ns, 'value': 'two'}], \
        "the second pair would exceed 20,000 identifiers"
    assert r['complete'] is False and r['status'] == 'found'
    assert len(r['entities']) == 200
    assert sum(len(e['identifiers']) for e in r['entities'].values()) == 20000
    for h in holders:
        assert r['entities'][h]['resolution'] == 'resolved'
        assert r['entities'][r['entities'][h]['canonical_entity_id']]['via_merge'] is True


async def test_resolution_outcomes(registry, pool):
    ns = f"RES_{_uid()}"

    async def chain(n_links, end_status="active", extra=None):
        ids = [await _entity(pool, status="merged") for _ in range(n_links)]
        end = await _entity(pool, status=end_status)
        links = list(zip(ids, ids[1:] + [end]))
        async with pool.acquire() as c:
            await c.executemany("INSERT INTO entity_same_as (source_entity_id, target_entity_id) "
                                "VALUES ($1, $2)", links + (extra(ids, end) if extra else []))
        await _raw_ident(pool, ids[0], ns, ids[0])
        return ids[0], end

    resolved, end = await chain(3)
    deep_ok, _ = await chain(10)
    deep, _ = await chain(11)
    dead, _ = await chain(2, end_status="deleted")
    amb, _ = await chain(2)
    # ambiguous: the first entity gets a second outgoing link
    other = await _entity(pool)
    async with pool.acquire() as c:
        await c.execute("INSERT INTO entity_same_as (source_entity_id, target_entity_id) "
                        "VALUES ($1, $2)", amb, other)
    cyc = await _entity(pool, status="merged")
    cyc2 = await _entity(pool, status="merged")
    async with pool.acquire() as c:
        await c.executemany("INSERT INTO entity_same_as (source_entity_id, target_entity_id) "
                            "VALUES ($1, $2)", [(cyc, cyc2), (cyc2, cyc)])
    await _raw_ident(pool, cyc, ns, cyc)

    seeds = [resolved, deep_ok, deep, dead, amb, cyc]
    r = await registry.lookup_identifiers_batch([(ns, s) for s in seeds], resolve_merged=True)
    outcome = {s: (r['entities'][s]['resolution'], r['entities'][s]['canonical_entity_id'])
               for s in seeds}
    assert outcome[resolved] == ('resolved', end)
    assert outcome[deep_ok][0] == 'resolved'
    assert outcome[deep] == ('depth_limit', None)
    assert outcome[dead] == ('deleted', None)
    assert outcome[amb] == ('ambiguous', None)
    assert outcome[cyc] == ('cycle', None)
    for s in (resolved, deep_ok):
        assert (await registry.resolve_entity(s))['entity_id'] == outcome[s][1]
    unresolved_canonicals = {e for e, ent in r['entities'].items() if ent.get('via_merge')}
    assert unresolved_canonicals == {end, outcome[deep_ok][1]}

    plain = await registry.lookup_identifiers_batch([(ns, resolved)])
    assert 'resolution' not in plain['entities'][resolved] and len(plain['entities']) == 1


async def test_count_batch_separates_unknown_and_deleted(registry, pool):
    a = await _entity(pool)
    gone = await _entity(pool, status="deleted")
    for v in ("x", "y", "x"):
        await _raw_ident(pool, a, "NS_CNT", v)
    r = await registry.count_identifiers_batch([a, gone, "e_nope"], ["NS_CNT", "NS_NONE"])
    assert r['counts'] == {a: {"NS_CNT": 2, "NS_NONE": 0}}
    assert r['unknown_ids'] == ["e_nope"] and r['deleted_ids'] == [gone]
    assert r['status'] == 'found'
    only_bad = await registry.count_identifiers_batch(["e_nope"], ["NS_CNT"])
    assert only_bad['status'] == 'empty'


async def test_limits_are_request_errors_and_other_value_errors_are_not(registry, monkeypatch):
    from vitalgraph.entity_registry.entity_identifier_batch_ops import BatchRequestInvalid
    assert not issubclass(BatchRequestInvalid, ValueError)
    with pytest.raises(BatchRequestInvalid):
        await registry.lookup_identifiers_batch([("A", str(i)) for i in range(1001)])
    with pytest.raises(BatchRequestInvalid):
        await registry.lookup_identifiers_batch([("A", "1")], include_counts=[f"N{i}" for i in range(11)])
    with pytest.raises(BatchRequestInvalid):
        await registry.lookup_identifiers_batch([("A", "1")], max_entities_per_pair=101)
    with pytest.raises(BatchRequestInvalid):
        await registry.lookup_identifiers_batch([("A", "1")], max_identifiers_per_entity=101)
    with pytest.raises(BatchRequestInvalid):
        await registry.count_identifiers_batch([f"e{i}" for i in range(1001)], ["A"])
    with pytest.raises(BatchRequestInvalid):
        await registry.add_identifiers_batch([{}] * 501)

    # A ValueError from inside the server is a server error, not the caller's fault.
    async def bug(*a, **k):
        raise ValueError("internal bug")
    monkeypatch.setattr(registry, "_lookup_batch", bug)
    with pytest.raises(ValueError, match="internal bug"):
        await registry.lookup_identifiers_batch([("A", "1")])
    monkeypatch.setattr(registry, "_add_identifier_on", bug)
    with pytest.raises(ValueError, match="internal bug"):
        await registry.add_identifiers_batch(
            [{"entity_id": "e_x", "identifier_namespace": "A", "identifier_value": "1"}])


async def test_add_batch_database_outage_is_store_failed(registry, monkeypatch):
    import vitalgraph.entity_registry.entity_identifier_batch_ops as batch

    async def down(conn):
        raise ConnectionResetError("connection reset by peer")
    monkeypatch.setattr(batch, "per_entity_index_valid", down)
    r = await registry.add_identifiers_batch([
        {"entity_id": "e_a", "identifier_namespace": "A", "identifier_value": "1"},
        {"entity_id": 7, "identifier_namespace": "A", "identifier_value": "2"}])
    assert r['status'] == 'store_failed'
    assert [x['status'] for x in r['results']] == ['store_failed', 'store_failed']
    assert r['results'][1]['entity_id'] is None, "a non-string field is not echoed"

    class _Down:                     # pool.acquire() that cannot connect
        async def __aenter__(self):
            raise ConnectionRefusedError("database is down")

        async def __aexit__(self, *a):
            return False
    class _DownPool:
        def acquire(self):
            return _Down()
    monkeypatch.setattr(registry, "pool", _DownPool())
    r = await registry.add_identifiers_batch(
        [{"entity_id": "e_a", "identifier_namespace": "A", "identifier_value": "1"}])
    assert r['status'] == 'store_failed' and r['results'][0]['status'] == 'store_failed'


async def test_lookup_reads_one_snapshot(registry, monkeypatch, pool):
    """R1's statements share one read-only REPEATABLE READ transaction."""
    seen = {}
    real = registry._classify_merge_chains

    async def spy(conn, seeds):
        seen['iso'] = await conn.fetchval("SHOW transaction_isolation")
        seen['ro'] = await conn.fetchval("SHOW transaction_read_only")
        return await real(conn, seeds)

    monkeypatch.setattr(registry, "_classify_merge_chains", spy)
    await registry.lookup_identifiers_batch([("A", "1")], resolve_merged=True)
    assert seen == {'iso': 'repeatable read', 'ro': 'on'}


async def test_a_cancelled_read_is_query_failed(registry, pool):
    from vitalgraph.entity_registry.entity_identifier_batch_ops import BatchQueryFailed
    locker = await pool.acquire()
    tx = locker.transaction()
    await tx.start()
    await locker.execute("LOCK TABLE entity, entity_identifier IN ACCESS EXCLUSIVE MODE")
    try:
        for call in (lambda: registry.lookup_identifiers_batch([("A", "1")]),
                     lambda: registry.count_identifiers_batch(["e_x"], ["A"])):
            task = asyncio.ensure_future(call())
            async with pool.acquire() as c:
                for _ in range(100):
                    pids = await c.fetch(
                        "SELECT pid FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                        "AND datname = current_database() AND pid <> pg_backend_pid()")
                    if pids:
                        break
                    await asyncio.sleep(0.05)
                assert pids, "the read never waited on the lock"
                for p in pids:
                    await c.execute("SELECT pg_cancel_backend($1)", p['pid'])
            with pytest.raises(BatchQueryFailed):
                await task
    finally:
        await tx.rollback()
        await pool.release(locker)


# ---------------------------------------------------------------------------
# R4
# ---------------------------------------------------------------------------

async def test_add_batch_statuses(registry, pool):
    from vitalgraph.entity_registry.entity_registry_schema import EntityRegistrySchema
    ns = f"DECLB_{_uid().upper()}"
    tid = await _type_id(pool)
    async with pool.acquire() as c:
        await c.execute(EntityRegistrySchema.declared_index_sql("business", ns, tid)
                        .replace(" CONCURRENTLY", ""))
    try:
        a, b = await _entity(pool), await _entity(pool)
        gone = await _entity(pool, status="deleted")
        held, claimed = _uid(), _uid()
        await registry.add_identifier(a, "NS_A", held)
        await registry.add_identifier(b, ns, claimed)
        r = await registry.add_identifiers_batch([
            {"entity_id": a, "identifier_namespace": "NS_A", "identifier_value": _uid()},
            {"entity_id": a, "identifier_namespace": "NS_A", "identifier_value": held},
            {"entity_id": a, "identifier_namespace": ns, "identifier_value": claimed},
            {"entity_id": "e_nope", "identifier_namespace": "NS_A", "identifier_value": "1"},
            {"entity_id": a, "identifier_namespace": "NS_A", "identifier_value": "x" * 501},
            {"entity_id": gone, "identifier_namespace": "NS_A", "identifier_value": "1"},
        ])
        st = [(x['index'], x['status']) for x in r['results']]
        assert st == [(0, 'created'), (1, 'already_exists'), (2, 'already_exists'),
                      (3, 'invalid_request'), (4, 'invalid_request'), (5, 'invalid_request')]
        assert r['results'][1]['identifier']['entity_id'] == a and r['results'][1]['holder_entity_id'] == a
        assert r['results'][2]['identifier'] is None and r['results'][2]['holder_entity_id'] == b
        assert r['status'] == 'partial'

        bad = await registry.add_identifiers_batch(
            [{"entity_id": "e_nope", "identifier_namespace": "N", "identifier_value": "1"}] * 2)
        assert bad['status'] == 'invalid_request' and len(bad['results']) == 2
        again = await registry.add_identifiers_batch(
            [{"entity_id": a, "identifier_namespace": "NS_A", "identifier_value": held}])
        assert again['status'] == 'ok'
    finally:
        async with pool.acquire() as c:
            await c.execute(f"DROP INDEX IF EXISTS {EntityRegistrySchema.declared_index_name('business', ns)}")


async def test_add_batch_write_failure_is_store_failed(registry, pool):
    a = await _entity(pool)
    boom = f"boom_{_uid()}"
    async with pool.acquire() as c:
        await c.execute(f"""
            CREATE OR REPLACE FUNCTION _test_boom() RETURNS trigger AS $$
            BEGIN IF NEW.identifier_value = '{boom}' THEN RAISE EXCEPTION 'forced write failure'; END IF;
            RETURN NEW; END $$ LANGUAGE plpgsql""")
        await c.execute("CREATE TRIGGER _test_boom BEFORE INSERT ON entity_identifier "
                        "FOR EACH ROW EXECUTE FUNCTION _test_boom()")
    try:
        mixed = await registry.add_identifiers_batch([
            {"entity_id": a, "identifier_namespace": "NS_A", "identifier_value": _uid()},
            {"entity_id": a, "identifier_namespace": "NS_A", "identifier_value": boom}])
        assert [x['status'] for x in mixed['results']] == ['created', 'store_failed']
        assert mixed['status'] == 'partial'
        none_ok = await registry.add_identifiers_batch([
            {"entity_id": "e_nope", "identifier_namespace": "NS_A", "identifier_value": "1"},
            {"entity_id": a, "identifier_namespace": "NS_A", "identifier_value": boom}])
        assert none_ok['status'] == 'store_failed'
    finally:
        async with pool.acquire() as c:
            await c.execute("DROP TRIGGER IF EXISTS _test_boom ON entity_identifier")
            await c.execute("DROP FUNCTION IF EXISTS _test_boom()")


# ---------------------------------------------------------------------------
# R5
# ---------------------------------------------------------------------------

async def test_get_entities_equals_get_entity(registry, pool):
    a = await registry.create_entity(
        "business", "Batch Equal",
        identifiers=[{"identifier_namespace": "NS_A", "identifier_value": _uid()}],
        aliases=[{"alias_name": "BE", "alias_type": "aka"}],
        locations=[{"location_type_key": "headquarters", "address_line_1": "1 Main",
                    "locality": "Tampa"}])
    b = await registry.create_entity("person", "Other")
    await registry.create_relationship(a['entity_id'], b['entity_id'], "partner_of")
    ids = [b['entity_id'], a['entity_id'], "e_missing", a['entity_id']]
    many = await registry.get_entities(ids)
    assert [e['entity_id'] for e in many] == [b['entity_id'], a['entity_id']]
    for e in many:
        assert e == await registry.get_entity(e['entity_id'])


# ---------------------------------------------------------------------------
# The operator script (G4)
# ---------------------------------------------------------------------------

def _collect():
    lines = []
    return lines, lines.append


async def _script_pool(scratch, lock_timeout="30min"):
    script = _load("pe_script", "apps/entity_registry/per_entity_unique_identifiers.py")
    p = await asyncpg.create_pool(database=scratch, min_size=1, max_size=4,
                                  server_settings=script.session_settings("0", lock_timeout), **CONN)
    return script, p


async def test_script_report_apply_rerun_and_repair(pool, scratch, no_index):
    eid = await _entity(pool)
    keep = await _raw_ident(pool, eid, "NS_S", "dup")
    primary = await _raw_ident(pool, eid, "NS_S", "dup", is_primary=True)
    await _raw_ident(pool, eid, "NS_S", "dup")
    script, sp = await _script_pool(scratch)
    try:
        lines, out = _collect()
        assert await script.report(sp, out) == 0
        assert any("index ux_identifier_entity_ns_value_active: absent" in l for l in lines)
        assert any(l.startswith("NS_S") for l in lines)

        lines, out = _collect()
        assert await script.apply(sp, out) == 0
        assert any("absent; building" in l for l in lines) and any("built and valid" in l for l in lines)
        async with pool.acquire() as c:
            active = await c.fetch("SELECT identifier_id FROM entity_identifier WHERE entity_id = $1 "
                                   "AND identifier_value = 'dup' AND status = 'active'", eid)
            logs = await c.fetch("SELECT change_detail FROM entity_change_log WHERE entity_id = $1 "
                                 "AND change_type = 'identifier_retracted'", eid)
        assert [r['identifier_id'] for r in active] == [primary], "is_primary kept"
        assert len(logs) == 2 and all(json.loads(l['change_detail'])['kept_identifier_id'] == primary
                                      for l in logs)
        assert keep != primary

        lines, out = _collect()
        assert await script.apply(sp, out) == 0
        assert any("valid; nothing to do" in l for l in lines)

        # Planted invalid index → repair.
        async with pool.acquire() as c:
            await c.execute("DROP INDEX ux_identifier_entity_ns_value_active")
        await _raw_ident(pool, eid, "NS_S", "dup2")
        await _raw_ident(pool, eid, "NS_S", "dup2")
        with pytest.raises(asyncpg.UniqueViolationError):
            await _build_index(pool)
        lines, out = _collect()
        assert await script.apply(sp, out) == 0
        assert any("found and dropped (repair)" in l for l in lines)
        assert await _index_state(pool) == "valid"
    finally:
        await sp.close()


async def test_script_retries_duplicates_written_meanwhile(pool, scratch, no_index):
    eid = await _entity(pool)
    script, sp = await _script_pool(scratch)
    try:
        writes = {"n": 0}

        async def write_once():
            writes["n"] += 1
            if writes["n"] == 1:
                await _raw_ident(pool, eid, "NS_R", "late")
                await _raw_ident(pool, eid, "NS_R", "late")

        lines, out = _collect()
        assert await script.apply(sp, out, retract_hook=write_once) == 0
        assert any("attempt 1: build failed" in l for l in lines)
        assert await _active_rows(pool, eid, "NS_R", "late") == 1

        async with pool.acquire() as c:
            await c.execute("DROP INDEX ux_identifier_entity_ns_value_active")

        async def write_always():
            v = f"always_{writes['n']}"
            writes["n"] += 1
            await _raw_ident(pool, eid, "NS_R", v)
            await _raw_ident(pool, eid, "NS_R", v)

        lines, out = _collect()
        assert await script.apply(sp, out, retract_hook=write_always) == 1
        assert any("FAILED after 3 attempts" in l for l in lines)
        assert any(eid in l and "NS_R" in l for l in lines), "the blocking group is listed"
        assert await _index_state(pool) == "absent", "no invalid index left behind"
        async with pool.acquire() as c:   # leave no duplicates for later tests
            await c.execute("UPDATE entity_identifier SET status = 'retracted' "
                            "WHERE entity_id = $1 AND identifier_namespace = 'NS_R'", eid)
    finally:
        await sp.close()


async def test_script_session_timeouts_and_lock_timeout(pool, scratch, no_index):
    # A short database-level lock_timeout does not apply: the script sets its own.
    admin = await asyncpg.connect(database="postgres", **CONN)
    await admin.execute(f"ALTER DATABASE {scratch} SET lock_timeout = '1ms'")
    try:
        script, sp = await _script_pool(scratch)
        try:
            async with sp.acquire() as c:
                assert await c.fetchval("SHOW lock_timeout") == "30min"
            lines, out = _collect()
            assert await script.apply(sp, out) == 0
        finally:
            await sp.close()
    finally:
        await admin.execute(f"ALTER DATABASE {scratch} RESET lock_timeout")
        await admin.close()
        await pool.expire_connections()     # none may keep the 1ms setting
    async with pool.acquire() as c:
        await c.execute("DROP INDEX ux_identifier_entity_ns_value_active")

    # A transaction holding a conflicting lock past --lock-timeout: fails, names the blocker.
    blocker = await pool.acquire()
    tx = blocker.transaction()
    await tx.start()
    await blocker.execute("LOCK TABLE entity_identifier IN ROW EXCLUSIVE MODE")
    blocker_pid = blocker.get_server_pid()
    try:
        script, sp = await _script_pool(scratch, lock_timeout="2s")
        try:
            lines, out = _collect()
            assert await script.apply(sp, out) == 1
            assert any("lock timeout" in l for l in lines)
            assert any(f"pid {blocker_pid}" in l for l in lines), lines
        finally:
            await sp.close()
    finally:
        await tx.rollback()
        await pool.release(blocker)
    # The drop of the invalid leftover also waits on the blocker, so it may stay
    # invalid until the next run (which repairs it); never valid.
    assert await _index_state(pool) in ("absent", "invalid")


async def test_registry_stays_available_during_apply(registry, pool, scratch, no_index):
    eid = await _entity(pool)
    await _raw_ident(pool, eid, "NS_L", "d")
    await _raw_ident(pool, eid, "NS_L", "d")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _build_index(pool)                       # an invalid index to repair
    errors, done = [], asyncio.Event()

    async def load():
        target = await _entity(pool)
        i = 0
        while not done.is_set():
            try:
                await registry.add_identifier(target, "NS_L", f"v{i % 7}")
            except Exception as e:
                if type(e).__name__ != "IdentifierAlreadyHeld":
                    errors.append(e)
            try:
                await registry.lookup_identifiers_batch([("NS_L", f"v{i % 7}")])
            except Exception as e:
                errors.append(e)
            i += 1
            await asyncio.sleep(0.01)

    workers = [asyncio.ensure_future(load()) for _ in range(4)]
    script, sp = await _script_pool(scratch)
    try:
        assert await script.apply(sp, lambda *_: None) == 0
    finally:
        done.set()
        await asyncio.gather(*workers)
        await sp.close()
    assert not errors, errors[:3]


# ---------------------------------------------------------------------------
# R6 / R7
# ---------------------------------------------------------------------------

async def test_same_as_report_and_acquisition_move(registry, pool):
    check = _load("check_same_as", "apps/entity_registry/check_same_as.py")
    src, t1, t2 = (await _entity(pool, status="merged"), await _entity(pool), await _entity(pool))
    async with pool.acquire() as c:
        await c.executemany("INSERT INTO entity_same_as (source_entity_id, target_entity_id) "
                            "VALUES ($1, $2)", [(src, t1), (src, t2)])
    acquired, acquirer = await _entity(pool), await _entity(pool)
    link = await registry.create_same_as(acquired, acquirer, relationship_type="acquired_by")
    async with pool.acquire() as c:
        before = await c.fetchval("SELECT count(*) FROM entity_same_as")
    lines, out = _collect()
    assert await check.check(pool, out) == 1
    text = "\n".join(lines)
    assert src in text and t1 in text and t2 in text
    assert f"same_as_id={link['same_as_id']}" in text and "relationship_type_key" in text
    async with pool.acquire() as c:
        assert await c.fetchval("SELECT count(*) FROM entity_same_as") == before, "read only"

    # R7: the relationship types exist, inverse of each other; the move un-merges.
    async with pool.acquire() as c:
        inv = dict(await c.fetch("SELECT type_key, inverse_key FROM relationship_type "
                                 "WHERE type_key IN ('acquired_by', 'acquirer_of')"))
    assert inv == {'acquired_by': 'acquirer_of', 'acquirer_of': 'acquired_by'}
    await registry.create_relationship(acquired, acquirer, "acquired_by")
    assert await registry.retract_same_as(link['same_as_id'])
    assert (await registry.get_entity(acquired))['status'] == 'active'
    assert (await registry.resolve_entity(acquired))['entity_id'] == acquired
    lines, out = _collect()
    await check.check(pool, out)
    assert f"same_as_id={link['same_as_id']}" not in "\n".join(lines)
    # With every multi-link source resolved (this module planted others), the report is clean.
    async with pool.acquire() as c:
        await c.execute(
            "UPDATE entity_same_as SET status = 'retracted' WHERE status = 'active' AND "
            "source_entity_id IN (SELECT source_entity_id FROM entity_same_as WHERE status = 'active' "
            "GROUP BY 1 HAVING count(*) > 1)")
    lines, out = _collect()
    assert await check.check(pool, out) == 0, lines
