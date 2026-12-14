import { BaseEndpoint } from './BaseEndpoint.js';
import { validateRequired } from '../utils/params.js';
import type { VitalGraphResponse } from '../response/types.js';

/** A referenced type. `resolved: false` means it is not in the graph read (e.g. a global type
 * referenced from an account's prototype): only `uri` is set, resolve it elsewhere. */
export interface KGPrototypeTypeRef {
  uri: string;
  resolved: boolean;
  name?: string | null;
  description?: string | null;
  /** Slot types only. */
  slot_type_name?: string | null;
  label?: string | null;
  /** Slot types only: the KGSlot subclass URI (value kind). */
  slot_class?: string | null;
}

export interface KGSlotPrototypeView {
  slot_prototype_uri: string | null;
  edge_uri: string;
  sequence: number | null;
  /** Default 0 (optional). Required is min >= 1. */
  min: number;
  /** null = unbounded. */
  max: number | null;
  role: string | null;
  participation: string | null;
  allowed_entity_types: string[];
  allowed_values: string[];
  allowed_value_taxonomy: string | null;
  /** kGJSON on the slot edge. */
  constraints: string | null;
  notes: string | null;
  slot_type: KGPrototypeTypeRef | null;
}

export interface KGFramePrototypeView {
  frame_prototype_uri: string;
  name: string | null;
  version: string | null;
  notes: string | null;
  frame_type: KGPrototypeTypeRef | null;
  /** Entity-valued slots among those whose slot type resolved. */
  arity: number;
  /** false if a slot type could not be resolved in this graph, so `arity` may undercount. */
  arity_complete: boolean;
  slots: KGSlotPrototypeView[];
  /** Present when nested in an entity prototype. */
  edge_uri?: string;
  list_index?: number | null;
  min?: number;
  max?: number | null;
  documentation?: string | null;
}

export interface KGEntityPrototypeView {
  entity_prototype_uri: string;
  name: string | null;
  version: string | null;
  notes: string | null;
  entity_type: KGPrototypeTypeRef | null;
  frames: KGFramePrototypeView[];
  documentation?: string | null;
}

export interface KGPrototypesResponse<V = KGEntityPrototypeView | KGFramePrototypeView>
  extends VitalGraphResponse {
  kind: 'entity' | 'frame';
  space_id: string;
  graph_id: string;
  prototypes: V[];
  missing_uris: string[];
  total_count: number;
  page_size?: number | null;
  offset?: number | null;
  has_more?: boolean | null;
  /** The objects the view was built from, as JSON quads. */
  results: { s: string; p: string; o: string; g?: string | null }[];
}

export interface JsonQuad {
  s: string;
  p: string;
  o: string;
  g?: string | null;
}

/** Outcome of a prototype upsert or delete. Upsert: created / updated / no_op / invalid_request
 * (`errors`, nothing written). Delete: deleted / not_found / invalid_request (`referenced_by`). */
export interface KGPrototypeWriteResponse extends VitalGraphResponse {
  kind: 'entity' | 'frame';
  space_id: string;
  graph_id: string;
  roots: string[];
  created_roots: string[];
  added_count: number;
  removed_count: number;
  deleted_uris: string[];
  referenced_by: string[];
  errors: string[];
}

export interface KGPrototypeSearchHit {
  prototype_uri: string;
  type_uri: string;
  type_name?: string | null;
  score?: number | null;
}

export interface KGPrototypeSearchResponse extends VitalGraphResponse {
  kind: 'entity' | 'frame';
  space_id: string;
  graph_id: string;
  query: string;
  /** The mode used: the one asked for, or 'name' when the space has no KG type
   * search index (type names containing every word; hits carry no score). */
  mode: 'hybrid' | 'fts' | 'vector' | 'name';
  hits: KGPrototypeSearchHit[];
  prototypes: (KGEntityPrototypeView | KGFramePrototypeView)[];
}

export interface KGPrototypeGetOptions {
  graphId?: string;
  uri?: string;
  uriList?: string[];
  /** entity_type_uri or frame_type_uri, by method. */
  typeUri?: string;
  includeDocumentation?: boolean;
  /** false: omit the stored quads (`results`), views only, a much smaller response. Default true. */
  includeResults?: boolean;
}

export class KGPrototypesEndpoint extends BaseEndpoint {
  private params(spaceId: string, typeKey: string, o: KGPrototypeGetOptions): Record<string, string> {
    const p: Record<string, string> = { space_id: spaceId };
    if (o.graphId) p.graph_id = o.graphId;
    if (o.uri) p.uri = o.uri;
    if (o.uriList && o.uriList.length) p.uri_list = o.uriList.join(',');
    if (o.typeUri) p[typeKey] = o.typeUri;
    if (o.includeDocumentation) p.include_documentation = 'true';
    if (o.includeResults === false) p.include_results = 'false';
    return p;
  }

  /** Entity prototypes, complete and ordered. Give exactly one of uri, uriList, typeUri. */
  async getEntityPrototypes(
    spaceId: string = 'sp_kg_types',
    options: KGPrototypeGetOptions = {},
  ): Promise<KGPrototypesResponse<KGEntityPrototypeView>> {
    validateRequired({ space_id: spaceId });
    return this.request('GET', '/api/graphs/kgprototypes/entity', {
      params: this.params(spaceId, 'entity_type_uri', options),
    });
  }

  /** Frame prototypes with their slots, ordered. Give exactly one of uri, uriList, typeUri. */
  async getFramePrototypes(
    spaceId: string = 'sp_kg_types',
    options: KGPrototypeGetOptions = {},
  ): Promise<KGPrototypesResponse<KGFramePrototypeView>> {
    validateRequired({ space_id: spaceId });
    return this.request('GET', '/api/graphs/kgprototypes/frame', {
      params: this.params(spaceId, 'frame_type_uri', options),
    });
  }

  /** A page of entity or frame prototypes, each complete. */
  async listPrototypes(
    spaceId: string = 'sp_kg_types',
    options: { kind?: 'entity' | 'frame'; graphId?: string; pageSize?: number; offset?: number;
               /** false: views only (no stored quads), a much smaller response. Default true. */
               includeResults?: boolean } = {},
  ): Promise<KGPrototypesResponse> {
    validateRequired({ space_id: spaceId });
    const params: Record<string, string> = {
      space_id: spaceId,
      kind: options.kind ?? 'entity',
      page_size: String(options.pageSize ?? 20),
      offset: String(options.offset ?? 0),
    };
    if (options.graphId) params.graph_id = options.graphId;
    if (options.includeResults === false) params.include_results = 'false';
    return this.request('GET', '/api/graphs/kgprototypes', { params });
  }

  private writeParams(spaceId: string, graphId?: string): Record<string, string> {
    const p: Record<string, string> = { space_id: spaceId };
    if (graphId) p.graph_id = graphId;
    return p;
  }

  /** Replace one entity prototype and its frame edges (plus any frame prototypes included, with
   * their slots), as JSON quads. Only the difference is written; the same request twice is no_op. */
  async upsertEntityPrototype(
    spaceId: string,
    quads: JsonQuad[],
    options: { graphId?: string } = {},
  ): Promise<KGPrototypeWriteResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('POST', '/api/graphs/kgprototypes/entity', {
      params: this.writeParams(spaceId, options.graphId),
      json: { quads },
    });
  }

  /** Replace one frame prototype with its slot edges and slot prototypes, as JSON quads. */
  async upsertFramePrototype(
    spaceId: string,
    quads: JsonQuad[],
    options: { graphId?: string } = {},
  ): Promise<KGPrototypeWriteResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('POST', '/api/graphs/kgprototypes/frame', {
      params: this.writeParams(spaceId, options.graphId),
      json: { quads },
    });
  }

  /** Delete an entity prototype and its frame edges. Frame prototypes are never deleted with it
   * (delete them with deleteFramePrototype). */
  async deleteEntityPrototype(
    spaceId: string,
    uri: string,
    options: { graphId?: string } = {},
  ): Promise<KGPrototypeWriteResponse> {
    validateRequired({ space_id: spaceId, uri });
    const params = { ...this.writeParams(spaceId, options.graphId), uri };
    return this.request('DELETE', '/api/graphs/kgprototypes/entity', { params });
  }

  /** Delete a frame prototype with its slots; refused while entity prototypes use it unless force. */
  async deleteFramePrototype(
    spaceId: string,
    uri: string,
    options: { graphId?: string; force?: boolean } = {},
  ): Promise<KGPrototypeWriteResponse> {
    validateRequired({ space_id: spaceId, uri });
    const params = { ...this.writeParams(spaceId, options.graphId), uri,
      force: options.force ? 'true' : 'false' };
    return this.request('DELETE', '/api/graphs/kgprototypes/frame', { params });
  }

  /** Prototypes whose type matches `q`, best first; a type's several scenarios all appear. */
  async searchPrototypes(
    spaceId: string,
    q: string,
    options: { kind?: 'entity' | 'frame'; graphId?: string; mode?: 'hybrid' | 'fts' | 'vector';
      limit?: number; includePrototypes?: boolean } = {},
  ): Promise<KGPrototypeSearchResponse> {
    validateRequired({ space_id: spaceId, q });
    const params: Record<string, string> = {
      space_id: spaceId, q, kind: options.kind ?? 'frame', mode: options.mode ?? 'hybrid',
      limit: String(options.limit ?? 10),
    };
    if (options.graphId) params.graph_id = options.graphId;
    if (options.includePrototypes) params.include_prototypes = 'true';
    return this.request('GET', '/api/graphs/kgprototypes/search', { params });
  }
}
