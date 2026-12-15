import { BaseEndpoint } from './BaseEndpoint.js';
import { validateRequired } from '../utils/params.js';
import type {
  KGTypeResponse,
  KGTypesListResponse,
  KGTypeCreateResponse,
  KGTypeUpdateResponse,
  KGTypeDeleteResponse,
  KGTypeRelationshipsResponse,
  KGTypeRelationshipCreateResponse,
  KGTypeRelationshipDeleteResponse,
  KGTypeDocumentationResponse,
  KGTypeDocumentationUpdateResponse,
  KGTypeDocumentationDeleteResponse,
  KGTypeSearchResponse,
  KGTypeSearchSetupResponse,
} from '../response/types.js';

export class KGTypesEndpoint extends BaseEndpoint {
  async list(
    spaceId: string,
    pageSize = 10,
    offset = 0,
    search?: string,
    typeUri?: string,
    /** The graph to read (e.g. an account's types graph). Default: the space's types graph. */
    graphId?: string,
  ): Promise<KGTypesListResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('GET', '/api/graphs/kgtypes', {
      params: { space_id: spaceId, page_size: pageSize, offset, search, type_uri: typeUri, graph_id: graphId },
    });
  }

  async get(spaceId: string, uri: string, graphId?: string): Promise<KGTypeResponse> {
    validateRequired({ space_id: spaceId, uri });
    return this.request('GET', '/api/graphs/kgtypes', {
      params: { space_id: spaceId, uri, graph_id: graphId },
    });
  }

  async create(spaceId: string, data: unknown): Promise<KGTypeCreateResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('POST', '/api/graphs/kgtypes', {
      params: { space_id: spaceId },
      json: data,
    });
  }

  async update(spaceId: string, uri: string, data: unknown): Promise<KGTypeUpdateResponse> {
    validateRequired({ space_id: spaceId, uri });
    return this.request('PUT', '/api/graphs/kgtypes', {
      params: { space_id: spaceId, uri },
      json: data,
    });
  }

  async delete(spaceId: string, uri: string): Promise<KGTypeDeleteResponse> {
    validateRequired({ space_id: spaceId, uri });
    return this.request('DELETE', '/api/graphs/kgtypes', {
      params: { space_id: spaceId, uri },
    });
  }

  async getByUris(spaceId: string, uris: string[], graphId?: string): Promise<KGTypesListResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('GET', '/api/graphs/kgtypes', {
      // The server's parameter is `uri_list` (this sent `uris`, which it ignored).
      params: { space_id: spaceId, uri_list: uris.join(','), graph_id: graphId },
    });
  }

  async batchDelete(spaceId: string, uris: string[]): Promise<KGTypeDeleteResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('DELETE', '/api/graphs/kgtypes', {
      params: { space_id: spaceId },
      json: { uris },
    });
  }

  async getRelationships(spaceId: string, typeUri: string): Promise<KGTypeRelationshipsResponse> {
    validateRequired({ space_id: spaceId, id: typeUri });
    return this.request('GET', '/api/graphs/kgtypes/relationships', {
      params: { space_id: spaceId, id: typeUri },
    });
  }

  async createRelationship(
    spaceId: string, typeUri: string,
    edgeType: string, targetUri: string,
  ): Promise<KGTypeRelationshipCreateResponse> {
    validateRequired({ space_id: spaceId, id: typeUri });
    return this.request('POST', '/api/graphs/kgtypes/relationships', {
      params: { space_id: spaceId, id: typeUri },
      json: { edge_type: edgeType, target_uri: targetUri },
    });
  }

  async deleteRelationship(
    spaceId: string, typeUri: string, edgeUri: string,
  ): Promise<KGTypeRelationshipDeleteResponse> {
    validateRequired({ space_id: spaceId, id: typeUri, edge_uri: edgeUri });
    return this.request('DELETE', '/api/graphs/kgtypes/relationships', {
      params: { space_id: spaceId, id: typeUri, edge_uri: edgeUri },
    });
  }

  // ── Documentation ──────────────────────────────────────────────────

  async getDocumentation(spaceId: string, typeUri: string, graphId?: string): Promise<KGTypeDocumentationResponse> {
    validateRequired({ space_id: spaceId, id: typeUri });
    return this.request('GET', '/api/graphs/kgtypes/documentation', {
      params: { space_id: spaceId, id: typeUri, graph_id: graphId },
    });
  }

  async updateDocumentation(
    spaceId: string, typeUri: string, content: string,
  ): Promise<KGTypeDocumentationUpdateResponse> {
    validateRequired({ space_id: spaceId, id: typeUri });
    return this.request('PUT', '/api/graphs/kgtypes/documentation', {
      params: { space_id: spaceId, id: typeUri },
      json: { content },
    });
  }

  async deleteDocumentation(spaceId: string, typeUri: string): Promise<KGTypeDocumentationDeleteResponse> {
    validateRequired({ space_id: spaceId, id: typeUri });
    return this.request('DELETE', '/api/graphs/kgtypes/documentation', {
      params: { space_id: spaceId, id: typeUri },
    });
  }

  // ── Search ─────────────────────────────────────────────────────────

  async search(
    spaceId: string, query: string,
    options?: { type?: string; search_mode?: 'keyword' | 'fts' | 'vector' | 'hybrid'; alpha?: number; page_size?: number; offset?: number;
               /** Search only this graph (e.g. an account's types graph), same scoring. Default: every graph of the space. */
               graph_id?: string },
  ): Promise<KGTypeSearchResponse> {
    validateRequired({ space_id: spaceId, q: query });
    return this.request('GET', '/api/graphs/kgtypes/search', {
      params: {
        space_id: spaceId, q: query,
        type: options?.type, search_mode: options?.search_mode, alpha: options?.alpha,
        page_size: options?.page_size, offset: options?.offset, graph_id: options?.graph_id,
      },
    });
  }

  // ── Search setup (per space) ───────────────────────────────────────

  /** Whether the space has KG type search: status `found` when ready, `not_found` otherwise. */
  async getSearchSetup(spaceId: string): Promise<KGTypeSearchSetupResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('GET', '/api/graphs/kgtypes/search-setup', { params: { space_id: spaceId } });
  }

  /** Give the space KG type search, idempotently: `created` (existing types queued
   * for indexing) or `already_exists`. `includeDocumentation` true / false includes /
   * excludes each type's linked documentation in its search text (`updated` when only
   * that changed); omitted leaves it as it is. */
  async setupSearch(spaceId: string, options: { includeDocumentation?: boolean } = {}): Promise<KGTypeSearchSetupResponse> {
    validateRequired({ space_id: spaceId });
    return this.request('POST', '/api/graphs/kgtypes/search-setup', {
      params: { space_id: spaceId, include_documentation: options.includeDocumentation },
    });
  }
}
