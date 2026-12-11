import { describe, it, expect, beforeAll, afterAll } from 'vitest';
import type { VitalGraphClient } from '../../src/VitalGraphClient.js';
import { createTestClient, shouldSkip } from './setup.js';

/**
 * Entity registry batch identifier methods against a live server (0.0.50+).
 * Creates two small entities; registry entities are soft-deleted afterwards.
 */
describe.skipIf(shouldSkip())('Entity registry batch identifiers (integration)', () => {
  let client: VitalGraphClient;
  const uid = Math.random().toString(36).slice(2, 10);
  const ns = `TS_BATCH_${uid.toUpperCase()}`;
  const ids: string[] = [];

  beforeAll(async () => {
    client = await createTestClient();
    for (const [typeKey, name] of [['person', 'TS Batch Person'], ['business', 'TS Batch Business']]) {
      const r = (await client.entityRegistry.createEntity({
        type_key: typeKey, primary_name: `${name} ${uid}`,
        identifiers: [{ identifier_namespace: ns, identifier_value: uid }],
      })) as unknown as { status: string; entity_id: string };
      expect(r.status).toBe('created');
      ids.push(r.entity_id);
    }
  });

  afterAll(async () => {
    for (const id of ids) await client.entityRegistry.deleteEntity(id).catch(() => {});
    await client?.close().catch(() => {});
  });

  it('getCapabilities lists the batch features', async () => {
    const caps = await client.entityRegistry.getCapabilities();
    expect(caps.status).toBe('ok');
    expect(caps.features).toEqual(expect.arrayContaining(
      ['lookup_batch', 'count_batch', 'add_batch', 'idempotent_identifier_add']));
  });

  it('lookupByIdentifiers agrees with lookupByIdentifier', async () => {
    const r = await client.entityRegistry.lookupByIdentifiers(
      [[ns, uid], [ns, 'missing']], { includeCounts: [ns], includeIdentifiers: [ns] });
    expect(r.status).toBe('found');
    expect(r.complete).toBe(true);
    const single = await client.entityRegistry.lookupByIdentifier(ns, uid);
    expect(r.matches.map((m) => m.entity_id)).toEqual(single.map((e) => e.entity_id));
    expect(r.matches.map((m) => m.entity_id).sort()).toEqual([...ids].sort());
    expect(r.not_found).toEqual([{ namespace: ns, value: 'missing' }]);
    for (const id of ids) {
      expect(r.entities[id].counts).toEqual({ [ns]: 1 });
      expect(r.entities[id].identifiers?.map((i) => i.identifier_value)).toEqual([uid]);
      expect('resolution' in r.entities[id]).toBe(false);
    }
  });

  it('re-adding a held value is already_exists with the holder, and add-batch reports per item', async () => {
    const [a] = ids;
    const env = await client.entityRegistry.addIdentifierWithStatus(a,
      { identifier_namespace: ns, identifier_value: uid });
    expect(env.status).toBe('already_exists');
    expect(env.holder_entity_id).toBe(a);
    expect(env.identifier?.identifier_value).toBe(uid);

    const fresh = `${uid}_2`;
    const r = await client.entityRegistry.addIdentifiers([
      { entity_id: a, identifier_namespace: ns, identifier_value: fresh },
      { entity_id: a, identifier_namespace: ns, identifier_value: fresh },
      { entity_id: 'e_does_not_exist', identifier_namespace: ns, identifier_value: fresh },
    ]);
    expect(r.status).toBe('partial');
    expect(r.results?.map((x) => x.status)).toEqual(['created', 'already_exists', 'invalid_request']);

    const counts = await client.entityRegistry.countIdentifiers([a, 'e_does_not_exist'], [ns]);
    expect(counts.counts[a][ns]).toBe(2);
    expect(counts.unknown_ids).toEqual(['e_does_not_exist']);
  });

  it('an over-limit request is invalid_request in a 200', async () => {
    const pairs: Array<[string, string]> = Array.from({ length: 1001 }, (_, i) => [ns, String(i)]);
    const r = await client.entityRegistry.lookupByIdentifiers(pairs);
    expect(r.status).toBe('invalid_request');
  });
});
