import { describe, expect, it } from 'vitest';
import {
  C, P, entitySaveQuads, frameSaveQuads, intTerm, quadsOf, uriTerm, type WireQuad,
} from './PrototypeQuads';

const G = 'urn:g';
const FP = 'urn:fp';
const q = (s: string, p: string, o: string): WireQuad => ({ s: uriTerm(s), p: uriTerm(p), o, g: uriTerm(G) });

// A stored frame prototype with two slots, as the read API returns it.
const stored: WireQuad[] = [
  q(FP, P.vitaltype, uriTerm(C.frameProto)),
  q('urn:se1', P.vitaltype, uriTerm(C.slotEdge)), q('urn:se1', P.source, uriTerm(FP)),
  q('urn:se1', P.dest, uriTerm('urn:sp1')), q('urn:se1', P.sequence, intTerm(1)), q('urn:se1', P.min, intTerm(1)),
  q('urn:se1', 'urn:allowedValues', '"a"'),                     // a property the editor does not show
  q('urn:sp1', P.vitaltype, uriTerm(C.slotProto)), q('urn:sp1', P.slotType, uriTerm('urn:st1')),
  q('urn:se2', P.vitaltype, uriTerm(C.slotEdge)), q('urn:se2', P.source, uriTerm(FP)),
  q('urn:se2', P.dest, uriTerm('urn:sp2')), q('urn:se2', P.sequence, intTerm(2)), q('urn:se2', P.max, intTerm(1)),
  q('urn:sp2', P.vitaltype, uriTerm(C.slotProto)), q('urn:sp2', P.slotType, uriTerm('urn:st2')),
  q('urn:st1', P.vitaltype, uriTerm(KGSlotType())),               // a type: never sent
];
function KGSlotType() { return 'http://vital.ai/ontology/haley-ai-kg#KGSlotType'; }

const value = (quads: WireQuad[], s: string, p: string) =>
  quads.filter(x => x.s === uriTerm(s) && x.p === uriTerm(p)).map(x => x.o);

describe('frameSaveQuads', () => {
  it('reorders by position, edits cardinality, keeps unseen properties, never sends types', () => {
    const out = frameSaveQuads(stored, FP, [
      { edgeUri: 'urn:se2', slotProtoUri: 'urn:sp2', slotTypeUri: 'urn:st2', min: 1, max: null },
      { edgeUri: 'urn:se1', slotProtoUri: 'urn:sp1', slotTypeUri: 'urn:st1', min: 0, max: 3 },
    ], G);
    expect(value(out, 'urn:se2', P.sequence)).toEqual([intTerm(1)]);
    expect(value(out, 'urn:se1', P.sequence)).toEqual([intTerm(2)]);
    expect(value(out, 'urn:se2', P.max)).toEqual([]);              // null max = unbounded: removed
    expect(value(out, 'urn:se1', P.min)).toEqual([intTerm(0)]);
    expect(value(out, 'urn:se1', P.max)).toEqual([intTerm(3)]);
    expect(value(out, 'urn:se1', 'urn:allowedValues')).toEqual(['"a"']);
    expect(out.some(x => x.s === uriTerm('urn:st1'))).toBe(false);
  });

  it('drops a removed slot and builds a new one with rdf:type, vitaltype, URIProp', () => {
    const out = frameSaveQuads(stored, FP, [
      { edgeUri: 'urn:se1', slotProtoUri: 'urn:sp1', slotTypeUri: 'urn:st1', min: 1, max: null },
      { edgeUri: 'urn:se9', slotProtoUri: 'urn:sp9', slotTypeUri: 'urn:st9', min: 0, max: null, isNew: true },
    ], G);
    expect(quadsOf(out, ['urn:se2', 'urn:sp2'])).toEqual([]);
    expect(value(out, 'urn:sp9', P.vitaltype)).toEqual([uriTerm(C.slotProto)]);
    expect(value(out, 'urn:sp9', P.uriProp)).toEqual([uriTerm('urn:sp9')]);
    expect(value(out, 'urn:se9', P.dest)).toEqual([uriTerm('urn:sp9')]);
    expect(value(out, 'urn:se9', P.source)).toEqual([uriTerm(FP)]);
    expect(value(out, 'urn:se9', P.sequence)).toEqual([intTerm(2)]);
    expect(out.every(x => x.g === uriTerm(G))).toBe(true);
  });
});

describe('entitySaveQuads', () => {
  const EP = 'urn:ep';
  const st: WireQuad[] = [
    q(EP, P.vitaltype, uriTerm(C.entityProto)),
    q('urn:fe1', P.vitaltype, uriTerm(C.frameEdge)), q('urn:fe1', P.source, uriTerm(EP)),
    q('urn:fe1', P.dest, uriTerm('urn:fpA')), q('urn:fe1', P.listIndex, intTerm(0)),
    q('urn:fpA', P.vitaltype, uriTerm(C.frameProto)),               // a frame prototype: not owned, not sent
  ];
  it('orders frame links by position and never sends frame prototypes', () => {
    const out = entitySaveQuads(st, EP, [
      { edgeUri: 'urn:fe2', frameProtoUri: 'urn:fpB', min: 0, max: null, isNew: true },
      { edgeUri: 'urn:fe1', frameProtoUri: 'urn:fpA', min: 1, max: 1 },
    ], G);
    expect(value(out, 'urn:fe2', P.listIndex)).toEqual([intTerm(0)]);
    expect(value(out, 'urn:fe1', P.listIndex)).toEqual([intTerm(1)]);
    expect(value(out, 'urn:fe1', P.max)).toEqual([intTerm(1)]);
    expect(out.some(x => x.s === uriTerm('urn:fpA'))).toBe(false);
  });
});
