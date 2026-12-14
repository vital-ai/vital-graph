/**
 * Live round trip of the prototype editor's save path against a running server (skipped unless VG_LIVE_URL is set).
 *
 *   VG_LIVE_URL=http://localhost:8001 VG_LIVE_USER=… VG_LIVE_PASSWORD=… VG_LIVE_SPACE=… npx vitest run \
 *     src/utils/PrototypeQuads.live.test.ts
 *
 * Writes a scratch frame prototype through the API, then does what the detail page does: read it, rebuild the
 * request with frameSaveQuads / entitySaveQuads, save. Cleans up.
 */
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { createClient, type VitalGraphClient } from '@vital-ai/vitalgraph-client';
import { C, P, entitySaveQuads, frameSaveQuads, intTerm, newObject, uriTerm, type SlotEdit } from './PrototypeQuads';

const URL = process.env.VG_LIVE_URL;
const SPACE = process.env.VG_LIVE_SPACE || 'kgproto_ui_live';
const G = 'urn:test:ui:types';
const FP = 'urn:test:ui:fp:a';
const EP = 'urn:test:ui:ep:a';
const ST = (k: string) => `urn:test:ui:st:${k}`;

describe.skipIf(!URL)('prototype editor save path (live)', () => {
  let c: VitalGraphClient;

  beforeAll(async () => {
    c = await createClient({ serverUrl: URL!, username: process.env.VG_LIVE_USER, password: process.env.VG_LIVE_PASSWORD });
    const spaces = await c.spaces.list();
    const ids = ((spaces as unknown as { spaces?: { space: string }[] }).spaces || []).map(s => s.space);
    if (ids.includes(SPACE)) await c.spaces.delete(SPACE);
    await c.spaces.create({ space: SPACE, space_name: SPACE, space_description: 'scratch: prototype UI live test' } as never);
    const slot = (k: string, seq: number) => [
      ...newObject(`urn:test:ui:sp:${k}`, C.slotProto, [[P.slotType, uriTerm(ST(k))]], G),
      ...newObject(`urn:test:ui:se:${k}`, C.slotEdge, [
        [P.source, uriTerm(FP)], [P.dest, uriTerm(`urn:test:ui:sp:${k}`)], [P.sequence, intTerm(seq)],
        [P.min, intTerm(seq === 1 ? 1 : 0)], ['http://vital.ai/ontology/haley-ai-kg#hasKGAllowedValues', '"keep-me"'],
      ], G),
    ];
    const fp = [...newObject(FP, C.frameProto, [['http://vital.ai/ontology/haley-ai-kg#hasKGFrameType', uriTerm('urn:test:ui:ft:a')]], G),
      ...slot('x', 1), ...slot('y', 2)];
    const r = await c.kgprototypes.upsertFramePrototype(SPACE, fp, { graphId: G });
    expect(r.status).toBe('created');
    const ep = [...newObject(EP, C.entityProto, [['http://vital.ai/ontology/haley-ai-kg#hasKGEntityType', uriTerm('urn:test:ui:et:a')]], G),
      ...newObject('urn:test:ui:fe:a', C.frameEdge, [[P.source, uriTerm(EP)], [P.dest, uriTerm(FP)], [P.listIndex, intTerm(0)]], G)];
    expect((await c.kgprototypes.upsertEntityPrototype(SPACE, ep, { graphId: G })).status).toBe('created');
  });

  afterAll(async () => { if (c) await c.spaces.delete(SPACE); });

  const read = async () => (await c.kgprototypes.getFramePrototypes(SPACE, { uri: FP, graphId: G }));
  const edits = (v: Awaited<ReturnType<typeof read>>) =>
    v.prototypes[0].slots.map(s => ({ edgeUri: s.edge_uri, slotProtoUri: s.slot_prototype_uri!, slotTypeUri: s.slot_type!.uri,
                                      min: s.min, max: s.max ?? null }) as SlotEdit);

  it('saving an unchanged frame is a no-op', async () => {
    const r0 = await read();
    const r = await c.kgprototypes.upsertFramePrototype(SPACE, frameSaveQuads(r0.results, FP, edits(r0), r0.graph_id), { graphId: G });
    expect(r.status).toBe('no_op');
  });

  it('reorder + cardinality + an added slot read back; unseen properties survive', async () => {
    const r0 = await read();
    const e = edits(r0).reverse();
    e[0].max = 4;
    e.push({ edgeUri: `${FP}:slot-edge:new1`, slotProtoUri: `${FP}:slot:new1`, slotTypeUri: ST('z'), min: 0, max: null, isNew: true });
    const r = await c.kgprototypes.upsertFramePrototype(SPACE, frameSaveQuads(r0.results, FP, e, r0.graph_id), { graphId: G });
    expect(r.status).toBe('updated');
    const v = (await read()).prototypes[0];
    expect(v.slots.map(s => s.slot_type!.uri)).toEqual([ST('y'), ST('x'), ST('z')]);
    expect(v.slots[0].max).toBe(4);
    expect(v.slots[1].allowed_values).toEqual(['keep-me']);
  });

  it('unlinking a frame from the entity keeps the frame prototype', async () => {
    const r0 = await c.kgprototypes.getEntityPrototypes(SPACE, { uri: EP, graphId: G });
    const r = await c.kgprototypes.upsertEntityPrototype(SPACE, entitySaveQuads(r0.results, EP, [], r0.graph_id), { graphId: G });
    expect(r.status).toBe('updated');
    expect((await c.kgprototypes.getEntityPrototypes(SPACE, { uri: EP, graphId: G })).prototypes[0].frames).toEqual([]);
    expect((await read()).prototypes.length).toBe(1);
  });
});
