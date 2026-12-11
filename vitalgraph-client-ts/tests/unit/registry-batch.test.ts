import { describe, it, expect, vi, afterEach } from 'vitest';
import { VitalGraphClient } from '../../src/VitalGraphClient.js';
import { OperationStatus } from '../../src/response/types.js';

/**
 * Entity registry batch identifier methods (server 0.0.50+): request bodies match
 * the server routes, `lookupByIdentifiersAll` resubmits `unanswered`, `getCapabilities`
 * treats a 404 as "no features", and `addIdentifierWithStatus` keeps the status and
 * `holder_entity_id` that `addIdentifier` drops.
 */

type Handler = (url: string, body: any) => { status?: number; json: unknown };

function mockServer(handler: Handler) {
  const calls: Array<{ url: string; method: string; body: any }> = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (u, init) => {
    const url = typeof u === 'string' ? u : u.toString();
    const body = init?.body ? JSON.parse(String(init.body)) : null;
    if (!url.includes('/api/login')) calls.push({ url, method: String(init?.method), body });
    const { status = 200, json } = handler(url, body);
    return new Response(typeof json === 'string' ? json : JSON.stringify(json),
      { status, headers: { 'Content-Type': 'application/json' } });
  });
  return calls;
}

async function openClient() {
  const client = new VitalGraphClient({ serverUrl: 'http://localhost:8001', apiKey: 'vg_test_key' });
  await client.open();
  return client;
}

describe('entityRegistry batch identifier methods', () => {
  afterEach(() => vi.restoreAllMocks());

  it('lookupByIdentifiers sends pairs (objects or tuples) and the options in snake_case', async () => {
    const calls = mockServer(() => ({
      json: { status: 'found', complete: true, matches: [], entities: {}, not_found: [], capped: [], unanswered: [] },
    }));
    const client = await openClient();
    await client.entityRegistry.lookupByIdentifiers(
      [{ namespace: 'NS_A', value: 'v1' }, ['NS_B', 'v2']],
      { includeIdentifiers: ['NS_C'], includeCounts: ['NS_A'], maxEntitiesPerPair: 50,
        maxIdentifiersPerEntity: 10, resolveMerged: true });
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toContain('/api/registry/identifiers/lookup-batch');
    expect(calls[0].method).toBe('POST');
    expect(calls[0].body).toEqual({
      pairs: [{ namespace: 'NS_A', value: 'v1' }, { namespace: 'NS_B', value: 'v2' }],
      include_identifiers: ['NS_C'], include_counts: ['NS_A'],
      max_entities_per_pair: 50, max_identifiers_per_entity: 10, resolve_merged: true,
    });
  });

  it('lookupByIdentifiers leaves unset options out', async () => {
    const calls = mockServer(() => ({ json: { status: 'empty', complete: true, matches: [], entities: {},
      not_found: [], capped: [], unanswered: [] } }));
    const client = await openClient();
    await client.entityRegistry.lookupByIdentifiers([['NS_A', 'v1']]);
    expect(calls[0].body).toEqual({ pairs: [{ namespace: 'NS_A', value: 'v1' }], resolve_merged: false });
  });

  it('lookupByIdentifiersAll resubmits unanswered pairs and merges the responses', async () => {
    const calls = mockServer((_url, body) => {
      const values = body.pairs.map((p: any) => p.value);
      if (values.length === 3) {
        return { json: { status: 'found', complete: false,
          matches: [{ namespace: 'N', value: 'a', entity_id: 'e1' }],
          entities: { e1: { type_key: 'person', entity_status: 'active' } },
          not_found: [], capped: [],
          unanswered: [{ namespace: 'N', value: 'b' }, { namespace: 'N', value: 'c' }] } };
      }
      return { json: { status: 'found', complete: true,
        matches: [{ namespace: 'N', value: 'b', entity_id: 'e2' }],
        entities: { e2: { type_key: 'business', entity_status: 'active' } },
        not_found: [{ namespace: 'N', value: 'c' }], capped: [], unanswered: [] } };
    });
    const client = await openClient();
    const r = await client.entityRegistry.lookupByIdentifiersAll([['N', 'a'], ['N', 'b'], ['N', 'c']]);
    expect(calls).toHaveLength(2);
    expect(calls[1].body.pairs).toEqual([{ namespace: 'N', value: 'b' }, { namespace: 'N', value: 'c' }]);
    expect(r.complete).toBe(true);
    expect(r.unanswered).toEqual([]);
    expect(r.matches.map((m) => m.entity_id)).toEqual(['e1', 'e2']);
    expect(Object.keys(r.entities).sort()).toEqual(['e1', 'e2']);
    expect(r.not_found).toEqual([{ namespace: 'N', value: 'c' }]);
  });

  it('lookupByIdentifiersAll returns a failing response as is', async () => {
    const calls = mockServer(() => ({ json: { status: 'query_failed', complete: false, message: 'timeout',
      matches: [], entities: {}, not_found: [], capped: [], unanswered: [] } }));
    const client = await openClient();
    const r = await client.entityRegistry.lookupByIdentifiersAll([['N', 'a']]);
    expect(calls).toHaveLength(1);
    expect(r.status).toBe(OperationStatus.QUERY_FAILED);
  });

  it('lookupByIdentifiersAll stops when a round makes no progress', async () => {
    const calls = mockServer((_url, body) => ({ json: { status: 'empty', complete: false, matches: [],
      entities: {}, not_found: [], capped: [], unanswered: body.pairs } }));
    const client = await openClient();
    const r = await client.entityRegistry.lookupByIdentifiersAll([['N', 'a'], ['N', 'b']]);
    expect(calls).toHaveLength(1);
    expect(r.complete).toBe(false);
    expect(r.unanswered).toHaveLength(2);
  });

  it('countIdentifiers and addIdentifiers send the route bodies', async () => {
    const calls = mockServer((url) => url.includes('count-batch')
      ? { json: { status: 'found', counts: { e1: { N: 2 } }, unknown_ids: ['e9'], deleted_ids: [] } }
      : { json: { status: 'partial', results: [
          { index: 0, status: 'created', entity_id: 'e1', identifier_namespace: 'N', identifier_value: '1',
            identifier: { identifier_id: 5 }, holder_entity_id: null, message: '' },
          { index: 1, status: 'invalid_request', entity_id: 'e9', identifier_namespace: 'N',
            identifier_value: '1', identifier: null, holder_entity_id: null, message: 'Entity not found' }] } });
    const client = await openClient();
    const counts = await client.entityRegistry.countIdentifiers(['e1', 'e9'], ['N']);
    expect(calls[0].url).toContain('/api/registry/identifiers/count-batch');
    expect(calls[0].body).toEqual({ entity_ids: ['e1', 'e9'], namespaces: ['N'] });
    expect(counts.unknown_ids).toEqual(['e9']);

    const items = [{ entity_id: 'e1', identifier_namespace: 'N', identifier_value: '1' },
                   { entity_id: 'e9', identifier_namespace: 'N', identifier_value: '1', is_primary: true }];
    const added = await client.entityRegistry.addIdentifiers(items);
    expect(calls[1].url).toContain('/api/registry/identifiers/add-batch');
    expect(calls[1].body).toEqual({ items });
    expect(added.results?.map((r) => r.status)).toEqual(['created', 'invalid_request']);
  });

  it('getCapabilities returns the features, and treats a 404 as none', async () => {
    mockServer(() => ({ json: { status: 'ok', features: ['lookup_batch', 'idempotent_identifier_add'],
      limits: { max_pairs_per_lookup: 1000 }, server_version: '0.0.50' } }));
    const client = await openClient();
    const caps = await client.entityRegistry.getCapabilities();
    expect(caps.features).toContain('idempotent_identifier_add');

    vi.restoreAllMocks();
    mockServer((url) => url.includes('/capabilities')
      ? { status: 404, json: { detail: 'Not Found' } } : { json: {} });
    const old = await openClient();
    const none = await old.entityRegistry.getCapabilities();
    expect(none.status).toBe(OperationStatus.NOT_FOUND);
    expect(none.features).toEqual([]);
  });

  it('getCapabilities rethrows other errors', async () => {
    mockServer((url) => url.includes('/capabilities') ? { status: 500, json: 'boom' } : { json: {} });
    const client = await openClient();
    await expect(client.entityRegistry.getCapabilities()).rejects.toThrow(/500/);
  });

  it('addIdentifierWithStatus keeps status and holder; addIdentifier still returns the identifier', async () => {
    const existing = { identifier_id: 7, entity_id: 'e1', identifier_namespace: 'N', identifier_value: 'v',
      is_primary: false, status: 'active' };
    mockServer(() => ({ json: { status: 'already_exists', success: false, identifier: existing,
      holder_entity_id: 'e1', message: 'already holds' } }));
    const client = await openClient();
    const env = await client.entityRegistry.addIdentifierWithStatus('e1',
      { identifier_namespace: 'N', identifier_value: 'v' });
    expect(env.status).toBe(OperationStatus.ALREADY_EXISTS);
    expect(env.holder_entity_id).toBe('e1');
    expect(env.identifier?.identifier_id).toBe(7);
    expect(await client.entityRegistry.addIdentifier('e1', { identifier_namespace: 'N', identifier_value: 'v' }))
      .toEqual(existing);
  });
});
