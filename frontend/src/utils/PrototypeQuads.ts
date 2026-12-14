/**
 * Building the request for a prototype save (`POST /kgprototypes/frame|entity`).
 *
 * The editor starts from the STORED quads the read API returned (`results`), so
 * every property the editor does not show (allowed values, constraints,
 * participation, extern ids, …) survives a save untouched. Edits replace single
 * values; removed slots or frame links drop their objects' quads; new ones are
 * built with the three triples every stored object carries (rdf:type,
 * vitaltype, URIProp). The server writes only the difference.
 */

export interface WireQuad {
  s: string;
  p: string;
  o: string;
  g?: string | null;
}

export const VC = 'http://vital.ai/ontology/vital-core#';
export const KG = 'http://vital.ai/ontology/haley-ai-kg#';
export const RDF_TYPE = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#type';
export const P = {
  vitaltype: VC + 'vitaltype',
  uriProp: VC + 'URIProp',
  source: VC + 'hasEdgeSource',
  dest: VC + 'hasEdgeDestination',
  listIndex: VC + 'hasListIndex',
  sequence: KG + 'hasKGSlotRoleSequence',
  min: KG + 'hasKGMinCardinality',
  max: KG + 'hasKGMaxCardinality',
  slotType: KG + 'hasKGSlotType',
  role: KG + 'hasKGSlotRoleType',
};
export const C = {
  frameProto: KG + 'KGFrameProtoType',
  entityProto: KG + 'KGEntityProtoType',
  slotProto: KG + 'KGSlotProtoType',
  slotEdge: KG + 'Edge_hasKGSlotProtoType',
  frameEdge: KG + 'Edge_hasKGFrameProtoType',
};
const XSD_INTEGER = 'http://www.w3.org/2001/XMLSchema#integer';

export const uriTerm = (u: string) => `<${u}>`;
export const intTerm = (n: number) => `"${Math.trunc(n)}"^^<${XSD_INTEGER}>`;
const bare = (t: string) => t.replace(/^<|>$/g, '');

/** Quads whose subject is one of `subjects` (bare URIs). */
export function quadsOf(quads: WireQuad[], subjects: Iterable<string>): WireQuad[] {
  const want = new Set([...subjects].map(uriTerm));
  return quads.filter(q => want.has(q.s));
}

/** Replace the values of (subject, predicate); `value` null removes them. */
export function setValue(quads: WireQuad[], subject: string, predicate: string,
                         value: string | null, graph?: string | null): WireQuad[] {
  const s = uriTerm(subject), p = uriTerm(predicate);
  const kept = quads.filter(q => !(q.s === s && q.p === p));
  if (value === null) return kept;
  return [...kept, { s, p, o: value, ...(graph ? { g: uriTerm(graph) } : {}) }];
}

/** The three triples every stored object carries, plus `props`. */
export function newObject(uri: string, cls: string, props: Array<[string, string]>,
                          graph?: string | null): WireQuad[] {
  const g = graph ? { g: uriTerm(graph) } : {};
  return [
    { s: uriTerm(uri), p: uriTerm(RDF_TYPE), o: uriTerm(cls), ...g },
    { s: uriTerm(uri), p: uriTerm(P.vitaltype), o: uriTerm(cls), ...g },
    { s: uriTerm(uri), p: uriTerm(P.uriProp), o: uriTerm(uri), ...g },
    ...props.map(([p, o]) => ({ s: uriTerm(uri), p: uriTerm(p), o, ...g })),
  ];
}

export interface SlotEdit {
  edgeUri: string;
  slotProtoUri: string;
  slotTypeUri: string;
  min: number;
  max: number | null;
  isNew?: boolean;
}

/** The request for a frame prototype save: the frame prototype, then each slot
 * in the given ORDER (sequence = position + 1). */
export function frameSaveQuads(stored: WireQuad[], frameUri: string, slots: SlotEdit[],
                               graph?: string | null): WireQuad[] {
  let out = quadsOf(stored, [frameUri]);
  slots.forEach((s, i) => {
    if (s.isNew) {
      out = out.concat(
        newObject(s.slotProtoUri, C.slotProto, [[P.slotType, uriTerm(s.slotTypeUri)]], graph),
        newObject(s.edgeUri, C.slotEdge, [
          [P.source, uriTerm(frameUri)], [P.dest, uriTerm(s.slotProtoUri)],
        ], graph));
    } else {
      out = out.concat(quadsOf(stored, [s.edgeUri, s.slotProtoUri]));
    }
    out = setValue(out, s.edgeUri, P.sequence, intTerm(i + 1), graph);
    out = setValue(out, s.edgeUri, P.min, intTerm(s.min), graph);
    out = setValue(out, s.edgeUri, P.max, s.max === null ? null : intTerm(s.max), graph);
  });
  return out;
}

export interface FrameLinkEdit {
  edgeUri: string;
  frameProtoUri: string;
  min: number;
  max: number | null;
  isNew?: boolean;
}

/** The request for an entity prototype save: the entity prototype and its frame
 * edges in the given ORDER (list index = position). Frame prototypes are not
 * sent: the entity does not own them. */
export function entitySaveQuads(stored: WireQuad[], entityUri: string, links: FrameLinkEdit[],
                                graph?: string | null): WireQuad[] {
  let out = quadsOf(stored, [entityUri]);
  links.forEach((l, i) => {
    out = out.concat(l.isNew
      ? newObject(l.edgeUri, C.frameEdge, [[P.source, uriTerm(entityUri)], [P.dest, uriTerm(l.frameProtoUri)]], graph)
      : quadsOf(stored, [l.edgeUri]));
    out = setValue(out, l.edgeUri, P.listIndex, intTerm(i), graph);
    out = setValue(out, l.edgeUri, P.min, intTerm(l.min), graph);
    out = setValue(out, l.edgeUri, P.max, l.max === null ? null : intTerm(l.max), graph);
  });
  return out;
}

/** A fresh URI under the prototype's own URI, so new parts stay recognisable. */
export function childUri(parentUri: string, kind: string): string {
  const rand = (globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2)).replace(/-/g, '').slice(0, 12);
  return `${parentUri}:${kind}:${rand}`;
}

/** Where prototypes live: a space and (optionally) a graph, kept in the URL so
 * links from other pages (a KG type, a frame) land on the same set. */
export function protoParams(space: string, graph: string | undefined, extra: Record<string, string> = {}) {
  const p = new URLSearchParams({ space_id: space, ...extra });
  if (graph) p.set('graph_id', graph);
  return p.toString();
}

export { bare };
