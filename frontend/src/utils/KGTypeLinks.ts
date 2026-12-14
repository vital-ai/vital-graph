/**
 * Where a KG type's page is, given the space (and graph) it was found in.
 *
 * The KG type page reads through `/kgtypes`, which always uses the space's
 * types graph (`urn:vitalgraph:<space>:kg_types`). A type in another graph is
 * opened as a plain graph object instead.
 */

export const SP_KG_TYPES = 'sp_kg_types';

export const typesGraphOf = (space: string) => `urn:vitalgraph:${space}:kg_types`;

export function kgTypePath(space: string | undefined, typeUri: string, graph?: string | null): string {
  const s = space || SP_KG_TYPES;
  const u = encodeURIComponent(typeUri);
  if (graph && graph !== typesGraphOf(s)) {
    return `/space/${encodeURIComponent(s)}/graph/${encodeURIComponent(graph)}/objects/${u}?mode=view`;
  }
  return s === SP_KG_TYPES ? `/kg-types/${u}?mode=view` : `/space/${encodeURIComponent(s)}/kg-types/${u}?mode=view`;
}
