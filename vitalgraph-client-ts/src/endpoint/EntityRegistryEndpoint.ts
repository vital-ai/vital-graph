import { BaseEndpoint } from './BaseEndpoint.js';
import { validateRequired } from '../utils/params.js';
import { VitalGraphClientError } from '../utils/errors.js';
import type { VitalGraphResponse } from '../response/types.js';

/** A registry data record (entity, location, relationship, …). Shape is
 *  domain-specific and validated server-side, so it is left open here. */
export type RegistryRecord = Record<string, unknown>;

/**
 * Server envelope for registry routes that wrap their payload in a named data
 * field. HTTP is always 200; success/failure is read from `status`/`success`
 * and the data field is null on failure.
 */
type RegistryEnvelope<K extends string> = VitalGraphResponse &
  Partial<Record<K, RegistryRecord | null>>;

/**
 * Server envelope for registry LIST routes. These previously returned a bare
 * JSON array; they now return `{ success, status, message, <field>: [...],
 * total_count }` so a read that matched nothing (`status: 'empty'`) is
 * distinguishable from one that failed or whose parent was not found.
 *
 * The list methods below return this envelope RATHER than unwrapping it — the
 * whole point of the response-status contract is that callers can read
 * `status`/`success`/`message`, not just the rows.
 */
export type RegistryListEnvelope<K extends string> = VitalGraphResponse &
  Partial<Record<K, RegistryRecord[] | null>> & { total_count?: number };

/** Paginated list envelope (currently only relationships). */
export type RegistryPagedEnvelope<K extends string> = RegistryListEnvelope<K> & {
  page?: number;
  page_size?: number;
};

export interface SearchEntitiesOptions {
  query?: string;
  typeKey?: string;
  country?: string;
  region?: string;
  status?: string;
  page?: number;
  pageSize?: number;
}

export interface ListEntitiesByCategoryOptions {
  page?: number;
  pageSize?: number;
}

export interface SearchEntityOptions {
  q?: string;
  identifierValue?: string;
  identifierNamespace?: string;
  typeKey?: string;
  categoryKey?: string;
  country?: string;
  region?: string;
  locality?: string;
  latitude?: number;
  longitude?: number;
  radiusKm?: number;
  limit?: number;
  minCertainty?: number;
}

export interface SearchLocationOptions {
  externalLocationId?: string;
  latitude?: number;
  longitude?: number;
  radiusKm?: number;
  q?: string;
  address?: string;
  locationTypeKey?: string;
  countryCode?: string;
  locality?: string;
  adminArea1?: string;
  postalCode?: string;
  locationName?: string;
  entityId?: string;
  isPrimary?: boolean;
  includeExpired?: boolean;
  minCertainty?: number;
  limit?: number;
}

export interface FindSimilarOptions {
  name: string;
  typeKey?: string;
  country?: string;
  region?: string;
  locality?: string;
  limit?: number;
  minScore?: number;
}

// ----------------------------------------------------------------------
// Batch identifier operations (server 0.0.50+)
// ----------------------------------------------------------------------

/** One identifier row as the registry returns it. */
export interface IdentifierRecord {
  identifier_id: number;
  entity_id: string;
  identifier_namespace: string;
  identifier_value: string;
  is_primary: boolean;
  status: string;
  created_time?: string | null;
}

/**
 * `POST /identifiers/add` (and `addIdentifierWithStatus`). On `already_exists`,
 * `holder_entity_id` names the holder: with `identifier` set it is this entity
 * (the add was a no-op); with `identifier` null it is ANOTHER entity holding a
 * declared-unique value. `store_failed` is a database failure (retryable).
 */
export type IdentifierEnvelope = VitalGraphResponse & {
  identifier?: IdentifierRecord | null;
  holder_entity_id?: string | null;
};

/** A `(namespace, value)` pair to look up. */
export interface IdentifierPair {
  namespace: string;
  value: string;
}

/** A pair as accepted by `lookupByIdentifiers`: an object or a `[namespace, value]` tuple. */
export type IdentifierPairInput = IdentifierPair | [string, string];

/** Merge-chain outcome of a merged entity, with `resolveMerged`. */
export type MergeResolution = 'resolved' | 'ambiguous' | 'cycle' | 'depth_limit' | 'deleted';

/**
 * One entity in a lookup-batch response. `type_key` and `entity_status` are
 * always present; every other field is present ONLY when the request asked for
 * it (absent, not null, otherwise).
 */
export interface BatchEntity {
  type_key: string | null;
  entity_status: string | null;
  /** resolveMerged, merged entities only. */
  resolution?: MergeResolution;
  /** resolveMerged, merged entities only: set only when `resolution` is `resolved`. */
  canonical_entity_id?: string | null;
  /** A canonical entity that matched no pair itself. */
  via_merge?: boolean;
  /** includeIdentifiers: active identifiers in those namespaces, at most maxIdentifiersPerEntity. */
  identifiers?: IdentifierRecord[];
  identifiers_truncated?: boolean;
  /** includeCounts: distinct active values per namespace. */
  counts?: Record<string, number>;
}

export interface LookupIdentifiersOptions {
  /** Return each matched entity's active identifiers in these namespaces (max 10). */
  includeIdentifiers?: string[];
  /** Return each matched entity's count of distinct active values per namespace (max 10). */
  includeCounts?: string[];
  /** Holders returned per pair (default 20, max 100; live entities kept first). */
  maxEntitiesPerPair?: number;
  /** Identifiers returned per entity (default 100, max 100). */
  maxIdentifiersPerEntity?: number;
  /** Classify merged entities' same-as chains and include the canonical entity. */
  resolveMerged?: boolean;
}

/**
 * `POST /identifiers/lookup-batch`. `status`: `found` / `empty` for the pairs
 * answered, `invalid_request` (fix the request) or `query_failed` (retry).
 * Completeness is `complete` + `unanswered`, never a status: resubmit
 * `unanswered` (or use `lookupByIdentifiersAll`).
 */
export type IdentifierLookupBatchResponse = VitalGraphResponse & {
  complete: boolean;
  matches: Array<IdentifierPair & { entity_id: string }>;
  entities: Record<string, BatchEntity>;
  not_found: IdentifierPair[];
  capped: IdentifierPair[];
  unanswered: IdentifierPair[];
};

/** `POST /identifiers/count-batch`: distinct active values per namespace by entity id. */
export type IdentifierCountBatchResponse = VitalGraphResponse & {
  counts: Record<string, Record<string, number>>;
  unknown_ids: string[];
  deleted_ids: string[];
};

export interface IdentifierAddBatchItem {
  entity_id: string;
  identifier_namespace: string;
  identifier_value: string;
  is_primary?: boolean;
  created_by?: string;
  notes?: string;
}

/**
 * One add-batch item, in request order. `status`: `created`, `already_exists`
 * (see `holder_entity_id` / `identifier`), `invalid_request` (don't retry the
 * item as is) or `store_failed` (retry).
 */
export interface IdentifierAddBatchResult {
  index: number;
  status: string;
  entity_id: string | null;
  identifier_namespace: string | null;
  identifier_value: string | null;
  identifier: IdentifierRecord | null;
  holder_entity_id: string | null;
  message: string;
}

/**
 * `POST /identifiers/add-batch`. Top-level `status`: `ok`, `partial`,
 * `store_failed` (no item succeeded and one is retryable) or `invalid_request`.
 * `results` is null when the request itself was rejected (no item looked at).
 */
export type IdentifierAddBatchResponse = VitalGraphResponse & {
  results: IdentifierAddBatchResult[] | null;
};

/** `GET /capabilities`. `status: 'not_found'` and no features: a server predating it. */
export type RegistryCapabilitiesResponse = VitalGraphResponse & {
  features: string[];
  limits: Record<string, unknown>;
  server_version?: string | null;
};

function pairObject(p: IdentifierPairInput): IdentifierPair {
  return Array.isArray(p) ? { namespace: p[0], value: p[1] } : { namespace: p.namespace, value: p.value };
}

export class EntityRegistryEndpoint extends BaseEndpoint {
  // ------------------------------------------------------------------
  // Entity CRUD
  // ------------------------------------------------------------------

  async createEntity(data: Record<string, unknown>): Promise<VitalGraphResponse> {
    return this.request('POST', '/api/registry/entities', { json: data });
  }

  async getEntity(entityId: string): Promise<RegistryRecord | null> {
    validateRequired({ entity_id: entityId });
    const body = await this.request<RegistryEnvelope<'entity'>>('GET', '/api/registry/entities/get', {
      params: { entity_id: entityId },
    });
    return body.entity ?? null;
  }

  async searchEntities(options: SearchEntitiesOptions = {}): Promise<VitalGraphResponse> {
    return this.request('GET', '/api/registry/entities', {
      params: {
        query: options.query,
        type_key: options.typeKey,
        country: options.country,
        region: options.region,
        status: options.status ?? 'active',
        page: options.page ?? 1,
        page_size: options.pageSize ?? 20,
      },
    });
  }

  async updateEntity(entityId: string, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    validateRequired({ entity_id: entityId });
    const body = await this.request<RegistryEnvelope<'entity'>>('PUT', '/api/registry/entities/update', {
      params: { entity_id: entityId },
      json: data,
    });
    return body.entity ?? null;
  }

  async deleteEntity(entityId: string): Promise<VitalGraphResponse> {
    validateRequired({ entity_id: entityId });
    return this.request('DELETE', '/api/registry/entities/delete', {
      params: { entity_id: entityId },
    });
  }

  // ------------------------------------------------------------------
  // Identifiers
  // ------------------------------------------------------------------

  /**
   * Add an identifier; returns the identifier, or null when nothing came back.
   *
   * From server 0.0.50 a re-add of a value the entity already holds returns the
   * EXISTING identifier (status `already_exists`) rather than creating a second
   * row, so this result alone can't tell created from already held. Use
   * `addIdentifierWithStatus` for the status and `holder_entity_id`.
   */
  async addIdentifier(entityId: string, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    const body = await this.addIdentifierWithStatus(entityId, data);
    return (body.identifier as RegistryRecord | null | undefined) ?? null;
  }

  /**
   * Add an identifier and return the whole envelope: `status` (`created`,
   * `already_exists`, `invalid_request`, `store_failed`), `identifier`, and on
   * `already_exists` the `holder_entity_id`. Idempotent on server 0.0.50+.
   */
  async addIdentifierWithStatus(entityId: string, data: Record<string, unknown>): Promise<IdentifierEnvelope> {
    validateRequired({ entity_id: entityId });
    return this.request<IdentifierEnvelope>('POST', '/api/registry/identifiers/add', {
      params: { entity_id: entityId },
      json: data,
    });
  }

  async listIdentifiers(entityId: string): Promise<RegistryListEnvelope<'identifiers'>> {
    validateRequired({ entity_id: entityId });
    return this.request('GET', '/api/registry/identifiers/list', {
      params: { entity_id: entityId },
    });
  }

  async removeIdentifier(identifierId: number): Promise<VitalGraphResponse> {
    return this.request('DELETE', '/api/registry/identifiers/retract', {
      params: { identifier_id: identifierId },
    });
  }

  async lookupByIdentifier(namespace: string, value: string): Promise<RegistryRecord[]> {
    validateRequired({ namespace, value });
    const body = await this.request<VitalGraphResponse & { entities?: RegistryRecord[] }>(
      'GET', '/api/registry/identifiers/lookup', {
        params: { namespace, value },
      });
    return body.entities ?? [];
  }

  // ------------------------------------------------------------------
  // Batch identifier operations (server 0.0.50+; check getCapabilities)
  // ------------------------------------------------------------------

  /**
   * Who holds each `(namespace, value)` pair, in one call (up to 1,000 pairs).
   * A response may answer only a prefix of the pairs (`complete: false`, the rest
   * in `unanswered`); `lookupByIdentifiersAll` resubmits until done.
   */
  async lookupByIdentifiers(
    pairs: IdentifierPairInput[],
    options: LookupIdentifiersOptions = {},
  ): Promise<IdentifierLookupBatchResponse> {
    const json: Record<string, unknown> = {
      pairs: pairs.map(pairObject),
      resolve_merged: options.resolveMerged ?? false,
    };
    if (options.includeIdentifiers !== undefined) json.include_identifiers = options.includeIdentifiers;
    if (options.includeCounts !== undefined) json.include_counts = options.includeCounts;
    if (options.maxEntitiesPerPair !== undefined) json.max_entities_per_pair = options.maxEntitiesPerPair;
    if (options.maxIdentifiersPerEntity !== undefined) {
      json.max_identifiers_per_entity = options.maxIdentifiersPerEntity;
    }
    return this.request<IdentifierLookupBatchResponse>('POST', '/api/registry/identifiers/lookup-batch', { json });
  }

  /**
   * `lookupByIdentifiers`, resubmitting `unanswered` until every pair is answered,
   * merged into one response (`complete: true`). Returns a failing response
   * (`invalid_request` / `query_failed`) as is. The server guarantees the first
   * pair of every request fits, so each round makes progress; a round that makes
   * none stops with `complete: false`.
   */
  async lookupByIdentifiersAll(
    pairs: IdentifierPairInput[],
    options: LookupIdentifiersOptions = {},
  ): Promise<IdentifierLookupBatchResponse> {
    let merged: IdentifierLookupBatchResponse | null = null;
    let remaining = pairs.map(pairObject);
    while (remaining.length) {
      const resp = await this.lookupByIdentifiers(remaining, options);
      if (resp.status !== 'found' && resp.status !== 'empty') return resp;
      if (merged === null) {
        merged = { ...resp, matches: [...resp.matches], entities: { ...resp.entities },
                   not_found: [...resp.not_found], capped: [...resp.capped], unanswered: [] };
      } else {
        merged.matches.push(...resp.matches);
        for (const [id, ent] of Object.entries(resp.entities)) {
          if (!(id in merged.entities)) merged.entities[id] = ent;
        }
        merged.not_found.push(...resp.not_found);
        merged.capped.push(...resp.capped);
        if (resp.status === 'found') merged.status = 'found';
      }
      if (resp.complete || !resp.unanswered.length) {
        merged.complete = true;
        merged.unanswered = [];
        break;
      }
      if (resp.unanswered.length >= remaining.length) {   // no progress: never loop
        merged.complete = false;
        merged.unanswered = [...resp.unanswered];
        break;
      }
      remaining = resp.unanswered;
    }
    return merged ?? this.lookupByIdentifiers(pairs, options);
  }

  /**
   * Distinct active values per namespace for each entity (up to 1,000 ids,
   * 10 namespaces). Ids with no entity are in `unknown_ids`, deleted ones in
   * `deleted_ids`.
   */
  async countIdentifiers(entityIds: string[], namespaces: string[]): Promise<IdentifierCountBatchResponse> {
    return this.request<IdentifierCountBatchResponse>('POST', '/api/registry/identifiers/count-batch', {
      json: { entity_ids: entityIds, namespaces },
    });
  }

  /**
   * Up to 500 idempotent identifier adds in one call, each in its own
   * transaction; `results` in request order. Safe to replay: a repeat answers
   * `already_exists` for what the first one added.
   */
  async addIdentifiers(items: IdentifierAddBatchItem[]): Promise<IdentifierAddBatchResponse> {
    return this.request<IdentifierAddBatchResponse>('POST', '/api/registry/identifiers/add-batch', {
      json: { items },
    });
  }

  /**
   * The registry contract features this server implements, its limits and
   * version. A server older than 0.0.50 answers 404, returned here as status
   * `not_found` with no features, meaning "none of these". Check for
   * `idempotent_identifier_add` before dropping a read-before-add.
   */
  async getCapabilities(): Promise<RegistryCapabilitiesResponse> {
    try {
      return await this.request<RegistryCapabilitiesResponse>('GET', '/api/registry/capabilities');
    } catch (err) {
      if (err instanceof VitalGraphClientError && err.statusCode === 404) {
        return {
          error_code: 0, status_code: 404, metadata: {},
          status: 'not_found', success: false, features: [], limits: {},
          message: 'server predates /api/registry/capabilities',
        };
      }
      throw err;
    }
  }

  // ------------------------------------------------------------------
  // Aliases
  // ------------------------------------------------------------------

  async addAlias(entityId: string, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    validateRequired({ entity_id: entityId });
    const body = await this.request<RegistryEnvelope<'alias'>>('POST', '/api/registry/aliases/add', {
      params: { entity_id: entityId },
      json: data,
    });
    return body.alias ?? null;
  }

  async listAliases(entityId: string): Promise<RegistryListEnvelope<'aliases'>> {
    validateRequired({ entity_id: entityId });
    return this.request('GET', '/api/registry/aliases/list', {
      params: { entity_id: entityId },
    });
  }

  async removeAlias(aliasId: number): Promise<VitalGraphResponse> {
    return this.request('DELETE', '/api/registry/aliases/retract', {
      params: { alias_id: aliasId },
    });
  }

  // ------------------------------------------------------------------
  // Categories
  // ------------------------------------------------------------------

  async listCategories(): Promise<RegistryListEnvelope<'categories'>> {
    return this.request('GET', '/api/registry/categories');
  }

  async createCategory(data: Record<string, unknown>): Promise<VitalGraphResponse> {
    return this.request('POST', '/api/registry/categories', { json: data });
  }

  async listEntityCategories(entityId: string): Promise<RegistryListEnvelope<'entity_categories'>> {
    validateRequired({ entity_id: entityId });
    return this.request('GET', '/api/registry/categories/entity', {
      params: { entity_id: entityId },
    });
  }

  async addEntityCategory(entityId: string, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    validateRequired({ entity_id: entityId });
    const body = await this.request<RegistryEnvelope<'entity_category'>>('POST', '/api/registry/categories/assign', {
      params: { entity_id: entityId },
      json: data,
    });
    return body.entity_category ?? null;
  }

  async removeEntityCategory(entityId: string, categoryKey: string): Promise<VitalGraphResponse> {
    validateRequired({ entity_id: entityId, category_key: categoryKey });
    return this.request('DELETE', '/api/registry/categories/retract', {
      params: { entity_id: entityId, category_key: categoryKey },
    });
  }

  /**
   * List entities in a category. Paginated — the response carries
   * `entities`, `total_count`, `page` and `page_size`.
   *
   * `page_size` is capped at 100 server-side; larger values are rejected.
   */
  async listEntitiesByCategory(
    categoryKey: string,
    options: ListEntitiesByCategoryOptions = {},
  ): Promise<VitalGraphResponse> {
    validateRequired({ category_key: categoryKey });
    return this.request('GET', '/api/registry/categories/entities', {
      params: {
        category_key: categoryKey,
        page: options.page ?? 1,
        page_size: options.pageSize ?? 20,
      },
    });
  }

  // ------------------------------------------------------------------
  // Location Types
  // ------------------------------------------------------------------

  async listLocationTypes(): Promise<RegistryListEnvelope<'location_types'>> {
    return this.request('GET', '/api/registry/location/types');
  }

  async createLocationType(data: Record<string, unknown>): Promise<VitalGraphResponse> {
    return this.request('POST', '/api/registry/location/types', { json: data });
  }

  // ------------------------------------------------------------------
  // Locations
  // ------------------------------------------------------------------

  async createLocation(entityId: string, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    validateRequired({ entity_id: entityId });
    const body = await this.request<RegistryEnvelope<'location'>>('POST', '/api/registry/locations/add', {
      params: { entity_id: entityId },
      json: data,
    });
    return body.location ?? null;
  }

  async getLocation(locationId: number): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'location'>>('GET', '/api/registry/locations/get', {
      params: { location_id: locationId },
    });
    return body.location ?? null;
  }

  async listLocations(entityId: string, includeExpired = false): Promise<RegistryListEnvelope<'locations'>> {
    validateRequired({ entity_id: entityId });
    return this.request('GET', '/api/registry/locations/list', {
      params: { entity_id: entityId, include_expired: includeExpired || undefined },
    });
  }

  async updateLocation(locationId: number, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'location'>>('PUT', '/api/registry/locations/update', {
      params: { location_id: locationId },
      json: data,
    });
    return body.location ?? null;
  }

  async removeLocation(locationId: number): Promise<VitalGraphResponse> {
    return this.request('DELETE', '/api/registry/locations/retract', {
      params: { location_id: locationId },
    });
  }

  // ------------------------------------------------------------------
  // Location Categories
  // ------------------------------------------------------------------

  async addLocationCategory(locationId: number, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'location_category'>>('POST', '/api/registry/locations/categories/assign', {
      params: { location_id: locationId },
      json: data,
    });
    return body.location_category ?? null;
  }

  async removeLocationCategory(locationId: number, categoryKey: string): Promise<VitalGraphResponse> {
    return this.request('DELETE', '/api/registry/locations/categories/retract', {
      params: { location_id: locationId, category_key: categoryKey },
    });
  }

  async listLocationCategories(locationId: number): Promise<RegistryListEnvelope<'location_categories'>> {
    return this.request('GET', '/api/registry/locations/categories/list', {
      params: { location_id: locationId },
    });
  }

  // ------------------------------------------------------------------
  // Relationship Types
  // ------------------------------------------------------------------

  async listRelationshipTypes(): Promise<RegistryListEnvelope<'relationship_types'>> {
    return this.request('GET', '/api/registry/relationship/types');
  }

  async createRelationshipType(data: Record<string, unknown>): Promise<VitalGraphResponse> {
    return this.request('POST', '/api/registry/relationship/types', { json: data });
  }

  // ------------------------------------------------------------------
  // Relationships
  // ------------------------------------------------------------------

  async createRelationship(data: Record<string, unknown>): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'relationship'>>('POST', '/api/registry/relationships', { json: data });
    return body.relationship ?? null;
  }

  async getRelationship(relationshipId: number): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'relationship'>>('GET', '/api/registry/relationships/get', {
      params: { relationship_id: relationshipId },
    });
    return body.relationship ?? null;
  }

  /**
   * List relationships for an entity — PAGINATED (page_size max 100), because a
   * hub entity's adjacency list is unbounded.
   *
   * Returns the full envelope: read `relationships` for the rows and
   * `total_count` / `page` / `page_size` to drive paging, plus
   * `status`/`success`/`message` for the outcome.
   */
  async listRelationships(
    entityId: string,
    direction = 'both',
    includeExpired = false,
    opts: { page?: number; pageSize?: number } = {},
  ): Promise<RegistryPagedEnvelope<'relationships'>> {
    validateRequired({ entity_id: entityId });
    return this.request('GET', '/api/registry/relationships/list', {
      params: {
        entity_id: entityId,
        direction,
        include_expired: includeExpired || undefined,
        page: opts.page ?? 1,
        page_size: Math.min(opts.pageSize ?? 100, 100),
      },
    });
  }

  async updateRelationship(relationshipId: number, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'relationship'>>('PUT', '/api/registry/relationships/update', {
      params: { relationship_id: relationshipId },
      json: data,
    });
    return body.relationship ?? null;
  }

  async removeRelationship(relationshipId: number): Promise<VitalGraphResponse> {
    return this.request('DELETE', '/api/registry/relationships/retract', {
      params: { relationship_id: relationshipId },
    });
  }

  // ------------------------------------------------------------------
  // Same-As
  // ------------------------------------------------------------------

  async createSameAs(data: Record<string, unknown>): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'same_as'>>('POST', '/api/registry/sameas', { json: data });
    return body.same_as ?? null;
  }

  async getSameAs(entityId: string): Promise<RegistryListEnvelope<'same_as'>> {
    validateRequired({ entity_id: entityId });
    return this.request('GET', '/api/registry/sameas/list', {
      params: { entity_id: entityId },
    });
  }

  async retractSameAs(sameAsId: number, data: Record<string, unknown>): Promise<RegistryRecord | null> {
    const body = await this.request<RegistryEnvelope<'same_as'>>('PUT', '/api/registry/sameas/retract', {
      params: { same_as_id: sameAsId },
      json: data,
    });
    return body.same_as ?? null;
  }

  async resolveEntity(entityId: string): Promise<RegistryRecord | null> {
    validateRequired({ entity_id: entityId });
    const body = await this.request<RegistryEnvelope<'entity'>>('GET', '/api/registry/sameas/resolve', {
      params: { entity_id: entityId },
    });
    return body.entity ?? null;
  }

  // ------------------------------------------------------------------
  // Entity Types
  // ------------------------------------------------------------------

  async listEntityTypes(): Promise<RegistryListEnvelope<'entity_types'>> {
    return this.request('GET', '/api/registry/entity/types');
  }

  async createEntityType(data: Record<string, unknown>): Promise<VitalGraphResponse> {
    return this.request('POST', '/api/registry/entity/types', { json: data });
  }

  // ------------------------------------------------------------------
  // Unified metadata management
  //   kind ∈ entity-types | categories | relationship-types | location-types
  //          | identifier-types | alias-types
  // ------------------------------------------------------------------

  /** List a metadata vocabulary. Active-only and count-free by default (dropdowns). */
  async listMetadata(
    kind: string,
    opts: { includeInactive?: boolean; includeUsage?: boolean; q?: string } = {},
  ): Promise<RegistryRecord[]> {
    const body = await this.request<VitalGraphResponse & { items?: RegistryRecord[] }>(
      'GET', `/api/registry/metadata/${kind}`, {
        params: {
          include_inactive: opts.includeInactive || undefined,
          include_usage: opts.includeUsage || undefined,
          q: opts.q,
        },
      });
    return body.items ?? [];
  }

  async getMetadata(kind: string, key: string): Promise<VitalGraphResponse> {
    validateRequired({ key });
    return this.request('GET', `/api/registry/metadata/${kind}/get`, { params: { key } });
  }

  async createMetadata(kind: string, data: Record<string, unknown>): Promise<VitalGraphResponse> {
    return this.request('POST', `/api/registry/metadata/${kind}`, { json: data });
  }

  async updateMetadata(kind: string, key: string, data: Record<string, unknown>): Promise<VitalGraphResponse> {
    validateRequired({ key });
    return this.request('PUT', `/api/registry/metadata/${kind}/update`, {
      params: { key }, json: data,
    });
  }

  async deleteMetadata(kind: string, key: string): Promise<VitalGraphResponse> {
    validateRequired({ key });
    return this.request('DELETE', `/api/registry/metadata/${kind}/delete`, { params: { key } });
  }

  // ------------------------------------------------------------------
  // Change Log
  // ------------------------------------------------------------------

  async getEntityChangelog(
    entityId: string,
    changeType?: string,
    limit = 50,
    offset = 0,
  ): Promise<VitalGraphResponse> {
    validateRequired({ entity_id: entityId });
    return this.request('GET', '/api/registry/changelog/entity', {
      params: { entity_id: entityId, change_type: changeType, limit, offset },
    });
  }

  async getRecentChangelog(limit = 50, changeType?: string): Promise<VitalGraphResponse> {
    return this.request('GET', '/api/registry/changelog', {
      params: { limit, change_type: changeType },
    });
  }

  // ------------------------------------------------------------------
  // Similar / Search
  // ------------------------------------------------------------------

  async findSimilar(options: FindSimilarOptions): Promise<VitalGraphResponse> {
    validateRequired({ name: options.name });
    return this.request('GET', '/api/registry/search/similar', {
      params: {
        name: options.name,
        type_key: options.typeKey,
        country: options.country,
        region: options.region,
        locality: options.locality,
        limit: options.limit ?? 10,
        min_score: options.minScore ?? 50.0,
      },
    });
  }

  async searchEntity(options: SearchEntityOptions = {}): Promise<VitalGraphResponse> {
    return this.request('GET', '/api/registry/search/entity', {
      params: {
        q: options.q,
        identifier_value: options.identifierValue,
        identifier_namespace: options.identifierNamespace,
        type_key: options.typeKey,
        category_key: options.categoryKey,
        country: options.country,
        region: options.region,
        locality: options.locality,
        latitude: options.latitude,
        longitude: options.longitude,
        radius_km: options.radiusKm,
        limit: options.limit ?? 20,
        min_certainty: options.minCertainty ?? 0.7,
      },
    });
  }

  async searchLocation(options: SearchLocationOptions = {}): Promise<VitalGraphResponse> {
    return this.request('GET', '/api/registry/search/location', {
      params: {
        external_location_id: options.externalLocationId,
        latitude: options.latitude,
        longitude: options.longitude,
        radius_km: options.radiusKm,
        q: options.q,
        address: options.address,
        location_type_key: options.locationTypeKey,
        country_code: options.countryCode,
        locality: options.locality,
        admin_area_1: options.adminArea1,
        postal_code: options.postalCode,
        location_name: options.locationName,
        entity_id: options.entityId,
        is_primary: options.isPrimary,
        include_expired: options.includeExpired || undefined,
        min_certainty: options.minCertainty ?? 0.5,
        limit: options.limit ?? 20,
      },
    });
  }
}
