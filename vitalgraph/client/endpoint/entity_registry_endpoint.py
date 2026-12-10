"""
VitalGraph Client - Entity Registry Endpoint

Client-side endpoint for Entity Registry REST API operations.
"""

import logging
from typing import Any, Dict, List, Optional

from .base_endpoint import BaseEndpoint
from ...model.entity_registry_model import (
    AdminRebuildResponse,
    AliasCreateRequest,
    AliasEnvelope,
    AliasListResponse,
    AliasResponse,
    CategoryListResponse,
    EntityCategoryListResponse,
    EntityTypeListResponse,
    IdentifierListResponse,
    LocationCategoryListResponse,
    LocationListResponse,
    LocationTypeListResponse,
    RelationshipListResponse,
    RelationshipTypeListResponse,
    SameAsListResponse,
    CategoryCreateRequest,
    CategoryResponse,
    ChangeLogResponse,
    EntityCategoryEnvelope,
    EntityCategoryRequest,
    EntityCategoryResponse,
    EntityCreateRequest,
    EntityResolveRequest,
    EntityCreateResponse,
    EntityEnvelope,
    EntityListResponse,
    EntityLookupResponse,
    EntityResponse,
    EntityTypeCreateRequest,
    EntityTypeResponse,
    EntityUpdateRequest,
    IdentifierCreateRequest,
    IdentifierEnvelope,
    IdentifierResponse,
    LocationCategoryEnvelope,
    LocationCategoryRequest,
    LocationCategoryResponse,
    LocationCreateRequest,
    LocationEnvelope,
    LocationResponse,
    LocationTypeCreateRequest,
    LocationTypeResponse,
    LocationUpdateRequest,
    RelationshipCreateRequest,
    RelationshipEnvelope,
    RelationshipResponse,
    RelationshipTypeCreateRequest,
    RelationshipTypeResponse,
    RelationshipUpdateRequest,
    SameAsCreateRequest,
    SameAsEnvelope,
    SameAsResponse,
    SameAsRetractRequest,
    SimilarEntityResponse,
    EntitySearchResponse,
    LocationSearchResponse,
    IdentifierAddBatchItem,
    IdentifierAddBatchResponse,
    IdentifierCountBatchResponse,
    IdentifierLookupBatchResponse,
    IdentifierPair,
    RegistryCapabilitiesResponse,
)
from ..utils.client_utils import VitalGraphClientError


logger = logging.getLogger(__name__)


class EntityRegistryClientEndpoint(BaseEndpoint):
    """Client endpoint for Entity Registry operations."""

    def __init__(self, client):
        super().__init__(client)
        self._base_path = "/api/registry"

    def _url(self, path: str) -> str:
        return f"{self._get_server_url()}{self._base_path}{path}"

    # ------------------------------------------------------------------
    # Entity CRUD
    # ------------------------------------------------------------------

    async def create_entity(self, request: EntityCreateRequest) -> EntityCreateResponse:
        """Create a new entity."""
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/entities"), EntityCreateResponse,
            json=request.model_dump(exclude_none=True),
        )

    async def resolve_or_create_entity(self, request: EntityResolveRequest) -> EntityCreateResponse:
        """The entity holding a declared-unique identifier, or a new one (`issues/227`).

        Not `resolve_entity`, which is the same-as resolution further down.
        `status` is "created" when this call made it and "found" when an entity
        already held the identifier — then every creation field is IGNORED, not
        merged (get-or-create, not upsert). Concurrent calls for one identifier
        all answer the same entity. "invalid_request" when the
        (type_key, namespace) pair is not declared unique. Safe to replay: a
        repeat finds the entity the first call made.
        """
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/entities/resolve"), EntityCreateResponse,
            json=request.model_dump(exclude_none=True), idempotent=True,
        )

    async def get_entity(self, entity_id: str) -> EntityEnvelope:
        """Get entity by ID.

        Returns:
            The full EntityEnvelope. The nested ``.entity`` is None when not
            found; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "GET", self._url("/entities/get"), EntityEnvelope,
            params={"entity_id": entity_id},
        )
        return resp

    async def search_entities(
        self,
        query: Optional[str] = None,
        type_key: Optional[str] = None,
        country: Optional[str] = None,
        region: Optional[str] = None,
        status: Optional[str] = 'active',
        page: int = 1,
        page_size: int = 20,
    ) -> EntityListResponse:
        """Search/list entities with filters."""
        self._check_connection()
        params: Dict[str, Any] = {"page": page, "page_size": page_size}
        if query:
            params["query"] = query
        if type_key:
            params["type_key"] = type_key
        if country:
            params["country"] = country
        if region:
            params["region"] = region
        if status:
            params["status"] = status
        return await self._make_typed_request(
            "GET", self._url("/entities"), EntityListResponse, params=params,
        )

    async def update_entity(self, entity_id: str, request: EntityUpdateRequest) -> EntityEnvelope:
        """Update an entity.

        Returns:
            The full EntityEnvelope. The nested ``.entity`` is None when not
            found; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "PUT", self._url("/entities/update"), EntityEnvelope,
            params={"entity_id": entity_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def delete_entity(self, entity_id: str) -> Dict[str, Any]:
        """Soft-delete an entity."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "DELETE", self._url("/entities/delete"),
            params={"entity_id": entity_id},
        )
        return response.json()

    # ------------------------------------------------------------------
    # Identifiers
    # ------------------------------------------------------------------

    async def add_identifier(self, entity_id: str, request: IdentifierCreateRequest) -> IdentifierEnvelope:
        """Add an external identifier to an entity.

        Returns:
            The full IdentifierEnvelope. The nested ``.identifier`` is None when
            not created; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "POST", self._url("/identifiers/add"), IdentifierEnvelope,
            params={"entity_id": entity_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def list_identifiers(self, entity_id: str) -> IdentifierListResponse:
        """List all active identifiers for an entity."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/identifiers/list"),
            params={"entity_id": entity_id},
        )
        return IdentifierListResponse.model_validate(response.json())

    async def remove_identifier(self, identifier_id: int) -> Dict[str, Any]:
        """Retract an identifier."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "DELETE", self._url("/identifiers/retract"),
            params={"identifier_id": identifier_id},
        )
        return response.json()

    async def lookup_by_identifier(self, namespace: str, value: str) -> EntityLookupResponse:
        """Lookup entities by external identifier (identifiers are not unique).

        Returns:
            The full EntityLookupResponse. The nested ``.entities`` is an
            (possibly empty) list of matches; ``.status``/``.success``/
            ``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "GET", self._url("/identifiers/lookup"), EntityLookupResponse,
            params={"namespace": namespace, "value": value},
        )
        return resp

    # ------------------------------------------------------------------
    # Batch identifier operations (R1, R2, R4) and capabilities (G12)
    # ------------------------------------------------------------------

    async def lookup_by_identifiers(
        self,
        pairs: List[Any],
        include_identifiers: Optional[List[str]] = None,
        include_counts: Optional[List[str]] = None,
        max_entities_per_pair: Optional[int] = None,
        max_identifiers_per_entity: Optional[int] = None,
        resolve_merged: bool = False,
    ) -> IdentifierLookupBatchResponse:
        """Who holds each (namespace, value) pair, in one call (`/identifiers/lookup-batch`).

        `pairs`: IdentifierPair objects, dicts with namespace/value, or (namespace, value)
        tuples. One response may answer only a prefix of the pairs (`complete` false, the
        rest in `unanswered`); `lookup_by_identifiers_all` resubmits until done.
        `status` is found / empty, or invalid_request (fix the request) / query_failed
        (retry).
        """
        self._check_connection()
        body: Dict[str, Any] = {"pairs": [self._pair_dict(p) for p in pairs],
                                "resolve_merged": bool(resolve_merged)}
        if include_identifiers is not None:
            body["include_identifiers"] = list(include_identifiers)
        if include_counts is not None:
            body["include_counts"] = list(include_counts)
        if max_entities_per_pair is not None:
            body["max_entities_per_pair"] = max_entities_per_pair
        if max_identifiers_per_entity is not None:
            body["max_identifiers_per_entity"] = max_identifiers_per_entity
        return await self._make_typed_request(
            "POST", self._url("/identifiers/lookup-batch"), IdentifierLookupBatchResponse,
            json=body, idempotent=True,
        )

    async def lookup_by_identifiers_all(self, pairs: List[Any], **options) -> IdentifierLookupBatchResponse:
        """`lookup_by_identifiers`, resubmitting `unanswered` until every pair is answered.

        Merges the responses into one (`complete` true). Stops and returns the failing
        response as-is if a call fails (invalid_request / query_failed). The server guarantees the first
        pair of every request fits, so each round makes progress.
        """
        merged = IdentifierLookupBatchResponse(status="empty", complete=True)
        remaining = list(pairs)
        while remaining:
            resp = await self.lookup_by_identifiers(remaining, **options)
            if resp.status not in ("found", "empty"):
                return resp
            merged.matches.extend(resp.matches)
            for eid, ent in resp.entities.items():
                merged.entities.setdefault(eid, ent)
            merged.not_found.extend(resp.not_found)
            merged.capped.extend(resp.capped)
            if resp.status == "found":
                merged.status = resp.status
            if resp.complete or not resp.unanswered:
                break
            if len(resp.unanswered) >= len(remaining):     # no progress: never loop
                merged.complete = False
                merged.unanswered = list(resp.unanswered)
                break
            remaining = [(p.namespace, p.value) for p in resp.unanswered]
        return merged

    @staticmethod
    def _pair_dict(p: Any) -> Dict[str, str]:
        if isinstance(p, IdentifierPair):
            return {"namespace": p.namespace, "value": p.value}
        if isinstance(p, dict):
            return {"namespace": p["namespace"], "value": p["value"]}
        namespace, value = p
        return {"namespace": namespace, "value": value}

    async def count_identifiers(self, entity_ids: List[str],
                                namespaces: List[str]) -> IdentifierCountBatchResponse:
        """Distinct active values per namespace for each entity (`/identifiers/count-batch`).

        Ids with no entity are in `unknown_ids`, deleted entities in `deleted_ids`.
        """
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/identifiers/count-batch"), IdentifierCountBatchResponse,
            json={"entity_ids": list(entity_ids), "namespaces": list(namespaces)},
            idempotent=True,
        )

    async def add_identifiers(self, items: List[Any]) -> IdentifierAddBatchResponse:
        """Many idempotent identifier adds in one call (`/identifiers/add-batch`).

        Each item is independent (its own transaction); `results` is in request order.
        Item status: created / already_exists / invalid_request (don't retry) /
        store_failed (retry). `results` is None when the request itself was rejected.
        Safe to replay: a repeat answers `already_exists` for what the first one added.
        """
        self._check_connection()
        body = {"items": [i.model_dump(exclude_none=True) if isinstance(i, IdentifierAddBatchItem)
                          else dict(i) for i in items]}
        return await self._make_typed_request(
            "POST", self._url("/identifiers/add-batch"), IdentifierAddBatchResponse,
            json=body, idempotent=True,
        )

    async def get_capabilities(self) -> RegistryCapabilitiesResponse:
        """The registry contract features this server implements, its limits and version.

        A server older than this API answers 404; that is returned as status
        `not_found` with no features, meaning "none of these".
        """
        self._check_connection()
        try:
            return await self._make_typed_request(
                "GET", self._url("/capabilities"), RegistryCapabilitiesResponse, idempotent=True,
            )
        except VitalGraphClientError as e:
            if getattr(e, "status_code", None) == 404:
                return RegistryCapabilitiesResponse(
                    status="not_found", features=[],
                    message="server predates /api/registry/capabilities")
            raise

    # ------------------------------------------------------------------
    # Aliases
    # ------------------------------------------------------------------

    async def add_alias(self, entity_id: str, request: AliasCreateRequest) -> AliasEnvelope:
        """Add an alias to an entity.

        Returns:
            The full AliasEnvelope. The nested ``.alias`` is None when not
            created; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "POST", self._url("/aliases/add"), AliasEnvelope,
            params={"entity_id": entity_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def list_aliases(self, entity_id: str) -> AliasListResponse:
        """List all active aliases for an entity."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/aliases/list"),
            params={"entity_id": entity_id},
        )
        return AliasListResponse.model_validate(response.json())

    async def remove_alias(self, alias_id: int) -> Dict[str, Any]:
        """Retract an alias."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "DELETE", self._url("/aliases/retract"),
            params={"alias_id": alias_id},
        )
        return response.json()

    # ------------------------------------------------------------------
    # Categories
    # ------------------------------------------------------------------

    async def list_categories(self) -> CategoryListResponse:
        """List all entity categories."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/categories"),
        )
        return CategoryListResponse.model_validate(response.json())

    async def create_category(self, request: CategoryCreateRequest) -> CategoryResponse:
        """Create a new entity category."""
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/categories"), CategoryResponse,
            json=request.model_dump(exclude_none=True),
        )

    async def list_entity_categories(self, entity_id: str) -> EntityCategoryListResponse:
        """List all active categories for an entity."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/categories/entity"),
            params={"entity_id": entity_id},
        )
        return EntityCategoryListResponse.model_validate(response.json())

    async def add_entity_category(self, entity_id: str, request: EntityCategoryRequest) -> EntityCategoryEnvelope:
        """Assign a category to an entity.

        Returns:
            The full EntityCategoryEnvelope. The nested ``.entity_category`` is
            None when not assigned; ``.status``/``.success``/``.message`` carry
            the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "POST", self._url("/categories/assign"), EntityCategoryEnvelope,
            params={"entity_id": entity_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def remove_entity_category(self, entity_id: str, category_key: str) -> Dict[str, Any]:
        """Remove a category from an entity."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "DELETE", self._url("/categories/retract"),
            params={"entity_id": entity_id, "category_key": category_key},
        )
        return response.json()

    async def list_entities_by_category(
        self, category_key: str, page: int = 1, page_size: int = 20,
    ) -> EntityListResponse:
        """List entities in a given category (paginated)."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/categories/entities"),
            params={"category_key": category_key, "page": page, "page_size": page_size},
        )
        return EntityListResponse.model_validate(response.json())

    # ------------------------------------------------------------------
    # Location Types
    # ------------------------------------------------------------------

    async def list_location_types(self) -> LocationTypeListResponse:
        """List all location types."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/location/types"),
        )
        return LocationTypeListResponse.model_validate(response.json())

    async def create_location_type(self, request: LocationTypeCreateRequest) -> LocationTypeResponse:
        """Create a new location type."""
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/location/types"), LocationTypeResponse,
            json=request.model_dump(exclude_none=True),
        )

    # ------------------------------------------------------------------
    # Locations
    # ------------------------------------------------------------------

    async def create_location(self, entity_id: str, request: LocationCreateRequest) -> LocationEnvelope:
        """Add a location to an entity.

        Returns:
            The full LocationEnvelope. The nested ``.location`` is None when not
            created; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "POST", self._url("/locations/add"), LocationEnvelope,
            params={"entity_id": entity_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def get_location(self, location_id: int) -> LocationEnvelope:
        """Get a location by ID.

        Returns:
            The full LocationEnvelope. The nested ``.location`` is None when not
            found; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "GET", self._url("/locations/get"), LocationEnvelope,
            params={"location_id": location_id},
        )
        return resp

    async def list_locations(self, entity_id: str, include_expired: bool = False) -> LocationListResponse:
        """List locations for an entity."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/locations/list"),
            params={"entity_id": entity_id, "include_expired": include_expired},
        )
        return LocationListResponse.model_validate(response.json())

    async def update_location(self, location_id: int, request: LocationUpdateRequest) -> LocationEnvelope:
        """Update a location.

        Returns:
            The full LocationEnvelope. The nested ``.location`` is None when not
            found; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "PUT", self._url("/locations/update"), LocationEnvelope,
            params={"location_id": location_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def remove_location(self, location_id: int) -> Dict[str, Any]:
        """Remove a location."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "DELETE", self._url("/locations/retract"),
            params={"location_id": location_id},
        )
        return response.json()

    # ------------------------------------------------------------------
    # Location Categories
    # ------------------------------------------------------------------

    async def add_location_category(self, location_id: int, request: LocationCategoryRequest) -> LocationCategoryEnvelope:
        """Assign a category to a location.

        Returns:
            The full LocationCategoryEnvelope. The nested ``.location_category``
            is None when not assigned; ``.status``/``.success``/``.message``
            carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "POST", self._url("/locations/categories/assign"), LocationCategoryEnvelope,
            params={"location_id": location_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def remove_location_category(self, location_id: int, category_key: str) -> Dict[str, Any]:
        """Remove a category from a location."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "DELETE", self._url("/locations/categories/retract"),
            params={"location_id": location_id, "category_key": category_key},
        )
        return response.json()

    async def list_location_categories(self, location_id: int) -> LocationCategoryListResponse:
        """List categories for a location."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/locations/categories/list"),
            params={"location_id": location_id},
        )
        return LocationCategoryListResponse.model_validate(response.json())

    # ------------------------------------------------------------------
    # Relationship Types
    # ------------------------------------------------------------------

    async def list_relationship_types(self) -> RelationshipTypeListResponse:
        """List all relationship types."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/relationship/types"),
        )
        return RelationshipTypeListResponse.model_validate(response.json())

    async def create_relationship_type(self, request: RelationshipTypeCreateRequest) -> RelationshipTypeResponse:
        """Create a new relationship type."""
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/relationship/types"), RelationshipTypeResponse,
            json=request.model_dump(exclude_none=True),
        )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------

    async def create_relationship(self, request: RelationshipCreateRequest) -> RelationshipEnvelope:
        """Create a relationship between two entities, or return the existing one.

        The server handles duplicates idempotently — if the relationship
        already exists it returns the existing one directly.

        Returns:
            The full RelationshipEnvelope. The nested ``.relationship`` is None
            when not created; ``.status``/``.success``/``.message`` carry the
            outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "POST", self._url("/relationships"), RelationshipEnvelope,
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def get_relationship(self, relationship_id: int) -> RelationshipEnvelope:
        """Get a relationship by ID.

        Returns:
            The full RelationshipEnvelope. The nested ``.relationship`` is None
            when not found; ``.status``/``.success``/``.message`` carry the
            outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "GET", self._url("/relationships/get"), RelationshipEnvelope,
            params={"relationship_id": relationship_id},
        )
        return resp

    async def list_relationships(
        self, entity_id: str, direction: str = 'both', include_expired: bool = False,
        page: int = 1, page_size: int = 20,
    ) -> RelationshipListResponse:
        """List relationships for an entity, paginated.

        Returns a RelationshipListResponse (``.relationships``/``.total_count``/
        ``.page``/``.page_size``) rather than a bare list: a hub entity's
        adjacency list is unbounded, so this route pages (page_size max 100).
        """
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/relationships/list"),
            params={
                "entity_id": entity_id, "direction": direction,
                "include_expired": include_expired,
                "page": page, "page_size": page_size,
            },
        )
        return RelationshipListResponse.model_validate(response.json())

    async def update_relationship(self, relationship_id: int, request: RelationshipUpdateRequest) -> RelationshipEnvelope:
        """Update a relationship.

        Returns:
            The full RelationshipEnvelope. The nested ``.relationship`` is None
            when not found; ``.status``/``.success``/``.message`` carry the
            outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "PUT", self._url("/relationships/update"), RelationshipEnvelope,
            params={"relationship_id": relationship_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def remove_relationship(self, relationship_id: int) -> Dict[str, Any]:
        """Remove (retract) a relationship."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "DELETE", self._url("/relationships/retract"),
            params={"relationship_id": relationship_id},
        )
        return response.json()

    # ------------------------------------------------------------------
    # Same-As
    # ------------------------------------------------------------------

    async def create_same_as(self, request: SameAsCreateRequest) -> SameAsEnvelope:
        """Create a same-as mapping between two entities.

        Returns:
            The full SameAsEnvelope. The nested ``.same_as`` is None when not
            created; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "POST", self._url("/sameas"), SameAsEnvelope,
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def get_same_as(self, entity_id: str) -> SameAsListResponse:
        """Get all active same-as mappings for an entity."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/sameas/list"),
            params={"entity_id": entity_id},
        )
        return SameAsListResponse.model_validate(response.json())

    async def retract_same_as(self, same_as_id: int, request: SameAsRetractRequest) -> SameAsEnvelope:
        """Retract a same-as mapping.

        Returns:
            The full SameAsEnvelope. The nested ``.same_as`` is None when not
            found; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "PUT", self._url("/sameas/retract"), SameAsEnvelope,
            params={"same_as_id": same_as_id},
            json=request.model_dump(exclude_none=True),
        )
        return resp

    async def resolve_entity(self, entity_id: str) -> EntityEnvelope:
        """Resolve entity to canonical ID via transitive same-as chain.

        Returns:
            The full EntityEnvelope. The nested ``.entity`` is None when not
            found; ``.status``/``.success``/``.message`` carry the outcome.
        """
        self._check_connection()
        resp = await self._make_typed_request(
            "GET", self._url("/sameas/resolve"), EntityEnvelope,
            params={"entity_id": entity_id},
        )
        return resp

    # ------------------------------------------------------------------
    # Entity Types
    # ------------------------------------------------------------------

    async def list_entity_types(self) -> EntityTypeListResponse:
        """List all entity types."""
        self._check_connection()
        response = await self._make_authenticated_request(
            "GET", self._url("/entity/types"),
        )
        return EntityTypeListResponse.model_validate(response.json())

    async def create_entity_type(self, request: EntityTypeCreateRequest) -> EntityTypeResponse:
        """Create a new entity type."""
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/entity/types"), EntityTypeResponse,
            json=request.model_dump(exclude_none=True),
        )

    # ------------------------------------------------------------------
    # Change Log
    # ------------------------------------------------------------------

    async def get_entity_changelog(
        self, entity_id: str,
        change_type: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ChangeLogResponse:
        """Get change log for a specific entity."""
        self._check_connection()
        params: Dict[str, Any] = {"entity_id": entity_id, "limit": limit, "offset": offset}
        if change_type:
            params["change_type"] = change_type
        return await self._make_typed_request(
            "GET", self._url("/changelog/entity"), ChangeLogResponse,
            params=params,
        )

    async def get_recent_changelog(
        self, limit: int = 50, change_type: Optional[str] = None,
    ) -> ChangeLogResponse:
        """Get recent changes across all entities."""
        self._check_connection()
        params: Dict[str, Any] = {"limit": limit}
        if change_type:
            params["change_type"] = change_type
        return await self._make_typed_request(
            "GET", self._url("/changelog"), ChangeLogResponse,
            params=params,
        )

    # ------------------------------------------------------------------
    # Similar / Fuzzy
    # ------------------------------------------------------------------

    async def find_similar(
        self, name: str,
        type_key: Optional[str] = None,
        country: Optional[str] = None,
        region: Optional[str] = None,
        locality: Optional[str] = None,
        limit: int = 10,
        min_score: float = 50.0,
    ) -> SimilarEntityResponse:
        """Find entities similar to the given name."""
        self._check_connection()
        params: Dict[str, Any] = {"name": name, "limit": limit, "min_score": min_score}
        if type_key:
            params["type_key"] = type_key
        if country:
            params["country"] = country
        if region:
            params["region"] = region
        if locality:
            params["locality"] = locality
        return await self._make_typed_request(
            "GET", self._url("/search/similar"), SimilarEntityResponse,
            params=params,
        )

    # ------------------------------------------------------------------
    # Entity Search (unified semantic + geo)
    # ------------------------------------------------------------------

    async def search_entity(
        self,
        q: Optional[str] = None,
        identifier_value: Optional[str] = None,
        identifier_namespace: Optional[str] = None,
        type_key: Optional[str] = None,
        category_key: Optional[str] = None,
        country: Optional[str] = None,
        region: Optional[str] = None,
        locality: Optional[str] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        radius_km: Optional[float] = None,
        limit: int = 20,
        min_certainty: float = 0.7,
    ) -> EntitySearchResponse:
        """Unified entity search: semantic (q), geo (lat/lon/radius), identifier, or combinations.

        - q only: semantic vector search on entities
        - geo only: entities with a location within the radius
        - identifier_value: find entities by external identifier
        - combinations: results are intersected
        """
        self._check_connection()
        params: Dict[str, Any] = {"limit": limit, "min_certainty": min_certainty}
        if q:
            params["q"] = q
        if identifier_value:
            params["identifier_value"] = identifier_value
        if identifier_namespace:
            params["identifier_namespace"] = identifier_namespace
        if type_key:
            params["type_key"] = type_key
        if category_key:
            params["category_key"] = category_key
        if country:
            params["country"] = country
        if region:
            params["region"] = region
        if locality:
            params["locality"] = locality
        if latitude is not None:
            params["latitude"] = latitude
        if longitude is not None:
            params["longitude"] = longitude
        if radius_km is not None:
            params["radius_km"] = radius_km
        return await self._make_typed_request(
            "GET", self._url("/search/entity"), EntitySearchResponse,
            params=params,
        )

    # ------------------------------------------------------------------
    # Location Search (geo-radius on LocationIndex)
    # ------------------------------------------------------------------

    async def search_location(
        self,
        external_location_id: Optional[str] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        radius_km: Optional[float] = None,
        q: Optional[str] = None,
        address: Optional[str] = None,
        location_type_key: Optional[str] = None,
        country_code: Optional[str] = None,
        locality: Optional[str] = None,
        admin_area_1: Optional[str] = None,
        postal_code: Optional[str] = None,
        location_name: Optional[str] = None,
        entity_id: Optional[str] = None,
        is_primary: Optional[bool] = None,
        include_expired: bool = False,
        min_certainty: float = 0.5,
        limit: int = 20,
    ) -> LocationSearchResponse:
        """Search locations by external ID, geo-radius, semantic query, or combinations.

        Args:
            external_location_id: Business-assigned location reference (PostgreSQL exact match
                when used alone; Weaviate filter when combined with geo/semantic/address).
            latitude: Center latitude for geo search.
            longitude: Center longitude for geo search.
            radius_km: Radius in km for geo search.
            q: Semantic search on location name/description (near_text).
            address: Keyword search on address_line_1/address_line_2 (BM25).
            include_expired: Include locations outside effective dates (PostgreSQL path only).
        """
        self._check_connection()
        params: Dict[str, Any] = {"limit": limit, "min_certainty": min_certainty}
        if external_location_id:
            params["external_location_id"] = external_location_id
        if latitude is not None:
            params["latitude"] = latitude
        if longitude is not None:
            params["longitude"] = longitude
        if radius_km is not None:
            params["radius_km"] = radius_km
        if q:
            params["q"] = q
        if address:
            params["address"] = address
        if location_type_key:
            params["location_type_key"] = location_type_key
        if country_code:
            params["country_code"] = country_code
        if locality:
            params["locality"] = locality
        if admin_area_1:
            params["admin_area_1"] = admin_area_1
        if postal_code:
            params["postal_code"] = postal_code
        if location_name:
            params["location_name"] = location_name
        if entity_id:
            params["entity_id"] = entity_id
        if is_primary is not None:
            params["is_primary"] = is_primary
        if include_expired:
            params["include_expired"] = include_expired
        return await self._make_typed_request(
            "GET", self._url("/search/location"), LocationSearchResponse,
            params=params,
        )

    # ------------------------------------------------------------------
    # Admin: Populate vectors/FTS/geo
    # ------------------------------------------------------------------

    async def populate_vectors(self) -> AdminRebuildResponse:
        """Trigger a full rebuild of entity registry vector/FTS/geo tables.

        Returns an AdminRebuildResponse carrying the unified status contract plus a
        per-subsystem breakdown (``vectors``, ``geo``). Previously returned the raw
        response dict.
        """
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/admin/populate-vectors"), AdminRebuildResponse,
        )

    async def admin_rebuild(
        self,
        rebuild_fuzzy: bool = True,
        rebuild_weaviate: bool = False,
        notify_workers: bool = True,
    ) -> AdminRebuildResponse:
        """Rebuild entity-registry secondary indexes (fuzzy, Weaviate).

        POST /api/registry/admin/rebuild. Shares AdminRebuildResponse with
        populate_vectors().
        """
        self._check_connection()
        return await self._make_typed_request(
            "POST", self._url("/admin/rebuild"), AdminRebuildResponse,
            params={
                "rebuild_fuzzy": rebuild_fuzzy,
                "rebuild_weaviate": rebuild_weaviate,
                "notify_workers": notify_workers,
            },
        )
