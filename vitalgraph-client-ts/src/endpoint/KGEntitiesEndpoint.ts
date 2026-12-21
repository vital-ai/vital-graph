import { BaseEndpoint } from './BaseEndpoint.js';
import { validateRequired } from '../utils/params.js';
import type {
  VitalGraphResponse,
  PaginatedGraphObjectResponse,
  MultiEntityGraphResponse,
  EntityGraphResponse,
  EntityResponse,
  CreateEntityResponse,
  UpdateEntityResponse,
  DeleteResponse,
  QueryResponse,
} from '../response/types.js';

export interface ListKGEntitiesOptions {
  pageSize?: number;
  offset?: number;
  entityTypeUri?: string;
  search?: string;
  includeEntityGraph?: boolean;
  sortBy?: string;
  sortOrder?: 'asc' | 'desc';
  status?: string;
  excludeStatus?: string;
  createdAfter?: string;
  createdBefore?: string;
  modifiedAfter?: string;
  modifiedBefore?: string;
  actionType?: string;
  provenanceType?: string;
  /** `hasKGFormType`: 'DYNAMIC', 'STRUCTURED' (the ontology's KGFormType values) or a full URI. */
  formType?: string;
  /** Batch-fetch by id, the `id`/`uri` pair's list form. */
  idList?: string[];
}

export class KGEntitiesEndpoint extends BaseEndpoint {
  async list(
    spaceId: string,
    graphId: string,
    options: ListKGEntitiesOptions = {},
  ): Promise<PaginatedGraphObjectResponse | MultiEntityGraphResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('GET', '/api/graphs/kgentities', {
      params: {
        space_id: spaceId,
        graph_id: graphId,
        page_size: options.pageSize ?? 10,
        offset: options.offset ?? 0,
        entity_type_uri: options.entityTypeUri,
        search: options.search,
        include_entity_graph: options.includeEntityGraph,
        sort_by: options.sortBy,
        sort_order: options.sortBy ? (options.sortOrder ?? 'asc') : undefined,
        status: options.status,
        exclude_status: options.excludeStatus,
        created_after: options.createdAfter,
        created_before: options.createdBefore,
        modified_after: options.modifiedAfter,
        modified_before: options.modifiedBefore,
        action_type: options.actionType,
        provenance_type: options.provenanceType,
        form_type: options.formType,
        id_list: options.idList?.length ? options.idList.join(',') : undefined,
      },
    });
  }

  async get(
    spaceId: string,
    graphId: string,
    uri: string,
    includeEntityGraph = false,
  ): Promise<EntityResponse | EntityGraphResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, uri });
    return this.request('GET', '/api/graphs/kgentities', {
      params: {
        space_id: spaceId,
        graph_id: graphId,
        uri,
        include_entity_graph: includeEntityGraph || undefined,
      },
    });
  }

  async create(
    spaceId: string,
    graphId: string,
    data: unknown,
  ): Promise<CreateEntityResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('POST', '/api/graphs/kgentities', {
      params: { space_id: spaceId, graph_id: graphId },
      json: data,
    });
  }

  async update(
    spaceId: string,
    graphId: string,
    uri: string,
    data: unknown,
  ): Promise<UpdateEntityResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, uri });
    return this.request('POST', '/api/graphs/kgentities', {
      params: { space_id: spaceId, graph_id: graphId, operation_mode: 'update' },
      json: data,
    });
  }

  async delete(
    spaceId: string,
    graphId: string,
    uri: string,
    /** Also delete the entity's graph, not just the entity. */
    deleteEntityGraph?: boolean,
  ): Promise<DeleteResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, uri });
    return this.request('DELETE', '/api/graphs/kgentities', {
      params: {
        space_id: spaceId, graph_id: graphId, uri,
        delete_entity_graph: deleteEntityGraph,
      },
    });
  }

  async batchDelete(
    spaceId: string,
    graphId: string,
    uris: string[],
    /** Also delete each entity's graph, not just the entities. */
    deleteEntityGraph?: boolean,
  ): Promise<DeleteResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('DELETE', '/api/graphs/kgentities', {
      params: {
        space_id: spaceId, graph_id: graphId, uri_list: uris.join(','),
        delete_entity_graph: deleteEntityGraph,
      },
    });
  }

  async getByUris(
    spaceId: string,
    graphId: string,
    uris: string[],
    includeEntityGraph = false,
  ): Promise<MultiEntityGraphResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('GET', '/api/graphs/kgentities', {
      params: {
        space_id: spaceId,
        graph_id: graphId,
        uris: uris.join(','),
        include_entity_graph: includeEntityGraph || undefined,
      },
    });
  }

  async getByReferenceIds(
    spaceId: string,
    graphId: string,
    referenceIds: string[],
    includeEntityGraph = false,
  ): Promise<MultiEntityGraphResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('GET', '/api/graphs/kgentities', {
      params: {
        space_id: spaceId,
        graph_id: graphId,
        reference_ids: referenceIds.join(','),
        include_entity_graph: includeEntityGraph || undefined,
      },
    });
  }

  async updateEntityOnly(
    spaceId: string,
    graphId: string,
    uri: string,
    data: unknown,
  ): Promise<UpdateEntityResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, uri });
    return this.request('POST', '/api/graphs/kgentities', {
      params: { space_id: spaceId, graph_id: graphId, operation_mode: 'update', entity_only: true },
      json: data,
    });
  }

  /**
   * Frames for an entity, optionally sorted and paged.
   *
   * `sortBy` takes a property URI — use hasFrameSequence to order frames by
   * their declared sequence. Frames without one sort last, in both directions.
   */
  async getFrames(
    spaceId: string,
    graphId: string,
    entityUri: string,
    options?: {
      pageSize?: number;
      offset?: number;
      search?: string;
      parentFrameUri?: string;
      sortBy?: string;
      sortOrder?: 'asc' | 'desc';
      /**
       * Ask for a `slot_counts` map (frame URI → slot count) covering the
       * returned page, so the caller can tell which frames need slot
       * pagination without fetching their slots. Frames with zero slots are
       * omitted from the map — read a missing key as 0, not as unknown.
       */
      includeSlotCounts?: boolean;
    },
  ): Promise<PaginatedGraphObjectResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, entity_uri: entityUri });
    return this.request('GET', '/api/graphs/kgentities/kgframes', {
      params: {
        space_id: spaceId,
        graph_id: graphId,
        entity_uri: entityUri,
        page_size: options?.pageSize,
        offset: options?.offset,
        search: options?.search,
        parent_frame_uri: options?.parentFrameUri,
        sort_by: options?.sortBy,
        sort_order: options?.sortOrder,
        include_slot_counts: options?.includeSlotCounts,
      },
    });
  }

  async createFrames(
    spaceId: string,
    graphId: string,
    entityUri: string,
    data: unknown,
  ): Promise<CreateEntityResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, entity_uri: entityUri });
    return this.request('POST', '/api/graphs/kgentities/kgframes', {
      params: { space_id: spaceId, graph_id: graphId, entity_uri: entityUri },
      json: data,
    });
  }

  async updateFrames(
    spaceId: string,
    graphId: string,
    entityUri: string,
    data: unknown,
  ): Promise<UpdateEntityResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, entity_uri: entityUri });
    return this.request('POST', '/api/graphs/kgentities/kgframes', {
      params: { space_id: spaceId, graph_id: graphId, entity_uri: entityUri },
      json: data,
    });
  }

  async deleteFrames(
    spaceId: string,
    graphId: string,
    entityUri: string,
    frameUris?: string[],
  ): Promise<DeleteResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId, entity_uri: entityUri });
    return this.request('DELETE', '/api/graphs/kgentities/kgframes', {
      params: { space_id: spaceId, graph_id: graphId, entity_uri: entityUri },
      json: frameUris ? { frame_uris: frameUris } : undefined,
    });
  }

  async queryEntities(
    spaceId: string,
    graphId: string,
    queryCriteria: Record<string, unknown>,
  ): Promise<QueryResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('POST', '/api/graphs/kgentities/query', {
      params: { space_id: spaceId, graph_id: graphId },
      json: queryCriteria,
    });
  }

  async count(
    spaceId: string,
    graphId: string,
    entityTypeUri?: string,
  ): Promise<VitalGraphResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('GET', '/api/graphs/kgentities/count', {
      params: {
        space_id: spaceId,
        graph_id: graphId,
        entity_type_uri: entityTypeUri,
      },
    });
  }

  /**
   * One count per entity type, labelled by the type URI.
   *
   * The server's body is `{ space_id, graph_id, count_requests: [{ label, ... }] }`.
   * This used to send `{ entity_type_uris }` with the ids as query params, which
   * the server rejects as a validation error before counting anything. A label
   * whose count failed carries `error` in the response, and the response status
   * is `partial` (some failed) or `query_failed` (all failed) — its `count` is
   * then NOT a zero result (vital-graph issues/228).
   */
  async batchCount(
    spaceId: string,
    graphId: string,
    entityTypeUris: string[],
  ): Promise<VitalGraphResponse> {
    validateRequired({ space_id: spaceId, graph_id: graphId });
    return this.request('POST', '/api/graphs/kgentities/counts', {
      json: {
        space_id: spaceId,
        graph_id: graphId,
        count_requests: entityTypeUris.map((uri) => ({ label: uri, entity_type_uri: uri })),
      },
    });
  }
}
