"""
Entity Registry REST API Endpoint.

Provides CRUD operations for entities, aliases, identifiers,
same-as mappings, entity types, and change logs.
"""

import asyncio
import json
import logging

import asyncpg
from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status

from ..model.result_status import OperationStatus
from ..model.entity_registry_model import (
    AliasCreateRequest,
    AliasResponse,
    CategoryCreateRequest,
    CategoryResponse,
    ChangeLogEntry,
    ChangeLogResponse,
    EntityCategoryRequest,
    EntityCategoryResponse,
    EntityCreateRequest,
    EntityResolveRequest,
    EntityCreateResponse,
    EntityListResponse,
    EntityResponse,
    EntityTypeCreateRequest,
    EntityTypeResponse,
    EntityUpdateRequest,
    IdentifierCreateRequest,
    IdentifierResponse,
    LocationCategoryRequest,
    LocationCategoryResponse,
    LocationCreateRequest,
    LocationResponse,
    LocationTypeCreateRequest,
    LocationTypeResponse,
    LocationUpdateRequest,
    MetadataItemResponse,
    MetadataCreateRequest,
    MetadataUpdateRequest,
    RelationshipCreateRequest,
    RelationshipResponse,
    RelationshipTypeCreateRequest,
    RelationshipTypeResponse,
    RelationshipUpdateRequest,
    SameAsCreateRequest,
    SameAsResponse,
    SameAsRetractRequest,
    SimilarEntityResponse,
    SimilarEntityResult,
    EntitySearchResponse,
    EntitySearchResult,
    EntitySearchLocationResult,
    LocationSearchResponse,
    LocationSearchResult,
    AdminRebuildResponse,
    SubsystemRebuildResult,
    # list envelopes + their plain item types
    IdentifierListResponse,
    AliasListResponse,
    LocationListResponse,
    LocationTypeListResponse,
    LocationTypeItem,
    LocationCategoryListResponse,
    RelationshipListResponse,
    RelationshipTypeListResponse,
    RelationshipTypeItem,
    SameAsListResponse,
    EntityTypeListResponse,
    EntityTypeItem,
    CategoryListResponse,
    CategoryItem,
    EntityCategoryListResponse,
    RegistryWriteResponse,
    EntityEnvelope,
    IdentifierEnvelope,
    AliasEnvelope,
    LocationEnvelope,
    RelationshipEnvelope,
    EntityCategoryEnvelope,
    LocationCategoryEnvelope,
    SameAsEnvelope,
    EntityLookupResponse,
    MetadataListResponse,
    IdentifierLookupBatchRequest,
    IdentifierLookupBatchResponse,
    IdentifierCountBatchRequest,
    IdentifierCountBatchResponse,
    IdentifierAddBatchResponse,
    RegistryCapabilitiesResponse,
)
from ..entity_registry.entity_registry_id import entity_id_to_uri
from ..entity_registry.entity_identifier_ops import (
    IdentifierAlreadyHeld, IdentifierClaimed, IdentifierStoreFailed)
from ..entity_registry.entity_identifier_batch_ops import (
    BatchQueryFailed, BatchRequestInvalid, LIMITS as BATCH_LIMITS)
from ..entity_registry.entity_registry_search import EntityRegistrySearch
from ..utils.db_retry import DatabaseUnavailableError


logger = logging.getLogger(__name__)

# G12: the contract features this release implements. Static per release, not
# per install: a client checks for `idempotent_identifier_add` before it stops
# reading before it adds, and for an endpoint's feature before calling it.
REGISTRY_FEATURES = [
    "lookup_batch", "count_batch", "add_batch", "idempotent_identifier_add",
    "holder_entity_id", "resolve_merged",
]


def _parse_body(model, body):
    """Parse a request body into `model`; (instance, None) or (None, message).

    Done in the handler rather than by FastAPI so a malformed body is an
    INVALID_REQUEST in a 200 body (G1), never a 422.
    """
    from pydantic import ValidationError
    if not isinstance(body, dict):
        return None, "request body must be a JSON object"
    try:
        return model.model_validate(body), None
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()))
        return None, f"malformed request: {where}: {first.get('msg', str(e))}"


def _entity_to_response(entity: dict) -> EntityResponse:
    """Convert an entity dict from the impl layer to an EntityResponse."""
    identifiers = None
    if entity.get('identifiers'):
        identifiers = [IdentifierResponse(**ident) for ident in entity['identifiers']]

    aliases = None
    if entity.get('aliases'):
        aliases = [AliasResponse(**alias) for alias in entity['aliases']]

    locations = None
    if entity.get('locations'):
        locations = [LocationResponse(**loc) for loc in entity['locations']]

    relationships = None
    if entity.get('relationships'):
        relationships = [RelationshipResponse(**rel) for rel in entity['relationships']]

    return EntityResponse(
        entity_id=entity['entity_id'],
        entity_uri=entity.get('entity_uri', entity_id_to_uri(entity['entity_id'])),
        type_key=entity.get('type_key'),
        type_label=entity.get('type_label'),
        primary_name=entity['primary_name'],
        description=entity.get('description'),
        country=entity.get('country'),
        region=entity.get('region'),
        locality=entity.get('locality'),
        website=entity.get('website'),
        latitude=entity.get('latitude'),
        longitude=entity.get('longitude'),
        metadata=json.loads(entity['metadata']) if isinstance(entity.get('metadata'), str) else (entity.get('metadata') or {}),
        verified=entity.get('verified', False),
        verified_by=entity.get('verified_by'),
        verified_time=entity.get('verified_time'),
        is_placeholder_name=bool(entity.get('is_placeholder_name', False)),
        status=entity['status'],
        created_time=entity.get('created_time'),
        updated_time=entity.get('updated_time'),
        created_by=entity.get('created_by'),
        notes=entity.get('notes'),
        identifiers=identifiers,
        aliases=aliases,
        locations=locations,
        relationships=relationships,
    )


class EntityRegistryEndpoint:
    """FastAPI endpoint handler for the Entity Registry."""

    def __init__(self, app_impl, auth_dependency):
        """
        Args:
            app_impl: VitalGraphAppImpl instance (provides self.entity_registry at runtime).
            auth_dependency: FastAPI dependency for JWT auth.
        """
        self.app_impl = app_impl
        self.auth_dependency = auth_dependency
        self.logger = logging.getLogger(f"{__name__}.EntityRegistryEndpoint")
        self.router = APIRouter()
        self._setup_routes()

    @property
    def registry(self):
        """Get the EntityRegistryImpl from app_impl (set during startup)."""
        reg = getattr(self.app_impl, 'entity_registry', None)
        if reg is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Entity Registry not initialized"
            )
        return reg

    @property
    def search(self) -> EntityRegistrySearch:
        """Get the EntityRegistrySearch instance (lazy, cached)."""
        cached = getattr(self, '_search_instance', None)
        if cached is not None:
            return cached
        pool = self.registry.pool
        instance = EntityRegistrySearch(pool)
        self._search_instance = instance
        return instance

    # ------------------------------------------------------------------
    # Route setup
    # ------------------------------------------------------------------

    def _setup_routes(self):
        auth = self.auth_dependency

        # -- Entity CRUD --

        @self.router.post("/entities", response_model=EntityCreateResponse, tags=["Entity Registry"])
        async def create_entity_route(request: EntityCreateRequest, current_user: Dict = Depends(auth)):
            try:
                aliases = [a.model_dump() for a in request.aliases] if request.aliases else None
                identifiers = [i.model_dump() for i in request.identifiers] if request.identifiers else None
                locations = [l.model_dump() for l in request.locations] if request.locations else None
                entity = await self.registry.create_entity(
                    type_key=request.type_key, primary_name=request.primary_name,
                    description=request.description, country=request.country,
                    region=request.region, locality=request.locality,
                    website=request.website, latitude=request.latitude,
                    longitude=request.longitude, metadata=request.metadata,
                    created_by=request.created_by,
                    notes=request.notes, aliases=aliases, identifiers=identifiers,
                    is_placeholder_name=request.is_placeholder_name,
                    locations=locations,
                )
                full = await self.registry.get_entity(entity['entity_id'])
                return EntityCreateResponse(
                    status=OperationStatus.CREATED, entity_id=entity['entity_id'],
                    entity_uri=entity['entity_uri'], entity=_entity_to_response(full),
                )
            except IdentifierClaimed as e:
                # A declared identifier already held: name the holder, so the
                # caller uses it rather than minting a duplicate (`issues/227`).
                return EntityCreateResponse(status=OperationStatus.ALREADY_EXISTS,
                                            message=str(e), entity_id=e.holder)
            except ValueError as e:
                return EntityCreateResponse(status=OperationStatus.INVALID_REQUEST, message=str(e))
            except HTTPException:
                raise
            except Exception as e:
                self.logger.error(f"Error creating entity: {e}")
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

        @self.router.post("/entities/resolve", response_model=EntityCreateResponse, tags=["Entity Registry"])
        async def resolve_entity_route(request: EntityResolveRequest, current_user: Dict = Depends(auth)):
            """The entity holding a DECLARED-unique identifier, or a new one (`issues/227`).

            CREATED when this call minted it, FOUND when an entity already held
            the identifier — in which case every creation field is IGNORED, not
            merged. Concurrent calls for one identifier all answer the same
            entity. INVALID_REQUEST if the (type_key, namespace) pair is not
            declared unique.
            """
            try:
                kwargs = request.model_dump(exclude={'identifier_namespace', 'identifier_value',
                                                     'type_key', 'primary_name'})
                kwargs['aliases'] = [a.model_dump() for a in request.aliases] if request.aliases else None
                kwargs['identifiers'] = ([i.model_dump() for i in request.identifiers]
                                         if request.identifiers else None)
                entity, created = await self.registry.resolve_or_create_entity(
                    request.identifier_namespace, request.identifier_value,
                    request.type_key, request.primary_name, **kwargs)
                return EntityCreateResponse(
                    status=OperationStatus.CREATED if created else OperationStatus.FOUND,
                    entity_id=entity['entity_id'], entity_uri=entity.get('entity_uri'),
                    entity=_entity_to_response(entity))
            except IdentifierClaimed as e:
                # One of the EXTRA identifiers is held by another entity.
                return EntityCreateResponse(status=OperationStatus.ALREADY_EXISTS,
                                            message=str(e), entity_id=e.holder)
            except ValueError as e:     # IdentifierNotDeclared, unknown type
                return EntityCreateResponse(status=OperationStatus.INVALID_REQUEST, message=str(e))
            except HTTPException:
                raise
            except Exception as e:
                self.logger.error(f"Error resolving entity: {e}")
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

        @self.router.get("/entities", response_model=EntityListResponse, tags=["Entity Registry"])
        async def list_entities_route(
            query: Optional[str] = Query(None, description="Search text (ILIKE on name/aliases)"),
            type_key: Optional[str] = Query(None),
            country: Optional[str] = Query(None),
            region: Optional[str] = Query(None),
            entity_status: Optional[str] = Query('active', alias="status"),
            page: int = Query(1, ge=1),
            page_size: int = Query(20, ge=1, le=100),
            current_user: Dict = Depends(auth),
        ):
            try:
                entities, total = await self.registry.search_entities(
                    query=query, type_key=type_key, country=country, region=region,
                    status=entity_status, page=page, page_size=page_size,
                )
            except ValueError as e:
                return EntityListResponse(
                    status=OperationStatus.INVALID_REQUEST, message=str(e),
                    entities=[], total_count=0, page=page, page_size=page_size,
                )
            return EntityListResponse(
                status=OperationStatus.FOUND if entities else OperationStatus.EMPTY,
                entities=[_entity_to_response(e) for e in entities],
                total_count=total, page=page, page_size=page_size,
            )

        @self.router.get("/entities/get", response_model=EntityEnvelope, tags=["Entity Registry"])
        async def get_entity_route(
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            entity = await self.registry.get_entity(entity_id)
            if entity is None:
                return EntityEnvelope(status=OperationStatus.NOT_FOUND, message=f"Entity not found: {entity_id}", entity=None)
            return EntityEnvelope(status=OperationStatus.FOUND, entity=_entity_to_response(entity))

        @self.router.put("/entities/update", response_model=EntityEnvelope, tags=["Entity Registry"])
        async def update_entity_route(
            request: EntityUpdateRequest,
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                entity = await self.registry.update_entity(
                    entity_id=entity_id, primary_name=request.primary_name,
                    description=request.description, country=request.country,
                    region=request.region, locality=request.locality,
                    website=request.website, latitude=request.latitude,
                    longitude=request.longitude, metadata=request.metadata,
                    verified=request.verified, verified_by=request.verified_by,
                    status=request.status,
                    updated_by=request.updated_by, notes=request.notes,
                    is_placeholder_name=request.is_placeholder_name,
                )
                if entity is None:
                    return EntityEnvelope(status=OperationStatus.NOT_FOUND, message=f"Entity not found: {entity_id}", entity=None)
                return EntityEnvelope(status=OperationStatus.UPDATED, entity=_entity_to_response(entity))
            except ValueError as e:
                return EntityEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), entity=None)

        @self.router.delete("/entities/delete", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def delete_entity_route(
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            deleted = await self.registry.delete_entity(entity_id)
            if not deleted:
                return RegistryWriteResponse(status=OperationStatus.NOT_FOUND, message=f"Entity not found: {entity_id}", entity_id=entity_id)
            return RegistryWriteResponse(status=OperationStatus.DELETED, entity_id=entity_id)

        # -- Identifiers --

        @self.router.post("/identifiers/add", response_model=IdentifierEnvelope, tags=["Entity Registry"])
        async def add_identifier_route(
            request: IdentifierCreateRequest,
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                ident = await self.registry.add_identifier(
                    entity_id=entity_id, identifier_namespace=request.identifier_namespace,
                    identifier_value=request.identifier_value, is_primary=request.is_primary,
                    created_by=request.created_by, notes=request.notes,
                )
                return IdentifierEnvelope(status=OperationStatus.CREATED, identifier=IdentifierResponse(**ident))
            except IdentifierAlreadyHeld as e:
                # G2: this entity already holds the value; nothing was written.
                return IdentifierEnvelope(status=OperationStatus.ALREADY_EXISTS, message=str(e),
                                          identifier=IdentifierResponse(**e.identifier),
                                          holder_entity_id=e.holder)
            except IdentifierClaimed as e:
                # G3: another entity holds a declared-unique value.
                return IdentifierEnvelope(status=OperationStatus.ALREADY_EXISTS,
                                          message=str(e), identifier=None,
                                          holder_entity_id=e.holder)
            except IdentifierStoreFailed as e:
                return IdentifierEnvelope(status=OperationStatus.STORE_FAILED, message=str(e),
                                          identifier=None)
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError,
                    asyncio.TimeoutError, DatabaseUnavailableError) as e:
                # A write the database could not complete: retryable, not a fault (G8a).
                self.logger.warning("identifier add failed in the database: %s", e)
                return IdentifierEnvelope(status=OperationStatus.STORE_FAILED,
                                          message=f"{type(e).__name__}: {e}", identifier=None)
            except ValueError as e:
                return IdentifierEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), identifier=None)

        @self.router.get("/identifiers/list", response_model=IdentifierListResponse, tags=["Entity Registry"])
        async def list_identifiers_route(
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            idents = await self.registry.list_identifiers(entity_id)
            items = [IdentifierResponse(**i) for i in idents]
            return IdentifierListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                identifiers=items, total_count=len(items),
            )

        @self.router.delete("/identifiers/retract", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def retract_identifier_route(
            identifier_id: int = Query(..., description="Identifier ID"),
            current_user: Dict = Depends(auth),
        ):
            removed = await self.registry.retract_identifier(identifier_id)
            if not removed:
                return RegistryWriteResponse(status=OperationStatus.NOT_FOUND, message=f"Identifier not found: {identifier_id}", identifier_id=identifier_id)
            return RegistryWriteResponse(status=OperationStatus.DELETED, identifier_id=identifier_id)

        @self.router.get("/identifiers/lookup", response_model=EntityLookupResponse, tags=["Entity Registry"])
        async def lookup_by_identifier_route(
            namespace: str = Query(..., description="Identifier namespace"),
            value: str = Query(..., description="Identifier value"),
            current_user: Dict = Depends(auth),
        ):
            entities = await self.registry.lookup_by_identifier(namespace, value)
            if not entities:
                return EntityLookupResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"No entity found for {namespace}:{value}", entities=[])
            return EntityLookupResponse(status=OperationStatus.FOUND,
                                        entities=[_entity_to_response(e) for e in entities])

        # -- Batch identifier operations (R1, R2, R4) and capabilities (G12) --

        @self.router.post("/identifiers/lookup-batch", response_model=IdentifierLookupBatchResponse,
                          tags=["Entity Registry"])
        async def lookup_identifiers_batch_route(
            body: Any = Body(..., description="IdentifierLookupBatchRequest"),
            current_user: Dict = Depends(auth),
        ):
            req, err = _parse_body(IdentifierLookupBatchRequest, body)
            if err:
                return IdentifierLookupBatchResponse(status=OperationStatus.INVALID_REQUEST,
                                                     message=err, complete=False)
            try:
                result = await self.registry.lookup_identifiers_batch(
                    [(p.namespace, p.value) for p in req.pairs],
                    include_identifiers=req.include_identifiers,
                    include_counts=req.include_counts,
                    max_entities_per_pair=req.max_entities_per_pair,
                    max_identifiers_per_entity=req.max_identifiers_per_entity,
                    resolve_merged=req.resolve_merged,
                )
            except BatchQueryFailed as e:
                self.logger.warning("lookup-batch read failed: %s", e)
                return IdentifierLookupBatchResponse(status=OperationStatus.QUERY_FAILED,
                                                     message=str(e), complete=False)
            except BatchRequestInvalid as e:
                return IdentifierLookupBatchResponse(status=OperationStatus.INVALID_REQUEST,
                                                     message=str(e), complete=False)
            return IdentifierLookupBatchResponse(**result)

        @self.router.post("/identifiers/count-batch", response_model=IdentifierCountBatchResponse,
                          tags=["Entity Registry"])
        async def count_identifiers_batch_route(
            body: Any = Body(..., description="IdentifierCountBatchRequest"),
            current_user: Dict = Depends(auth),
        ):
            req, err = _parse_body(IdentifierCountBatchRequest, body)
            if err:
                return IdentifierCountBatchResponse(status=OperationStatus.INVALID_REQUEST, message=err)
            try:
                result = await self.registry.count_identifiers_batch(req.entity_ids, req.namespaces)
            except BatchQueryFailed as e:
                self.logger.warning("count-batch read failed: %s", e)
                return IdentifierCountBatchResponse(status=OperationStatus.QUERY_FAILED, message=str(e))
            except BatchRequestInvalid as e:
                return IdentifierCountBatchResponse(status=OperationStatus.INVALID_REQUEST, message=str(e))
            return IdentifierCountBatchResponse(**result)

        @self.router.post("/identifiers/add-batch", response_model=IdentifierAddBatchResponse,
                          tags=["Entity Registry"])
        async def add_identifiers_batch_route(
            body: Any = Body(..., description="IdentifierAddBatchRequest"),
            current_user: Dict = Depends(auth),
        ):
            # Items are validated one by one by the registry, so a bad item is that
            # item's `invalid_request`, not the whole request's. Only the request's
            # own shape (a JSON object with an `items` list) is checked here.
            items = body.get("items") if isinstance(body, dict) else None
            if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
                return IdentifierAddBatchResponse(
                    status=OperationStatus.INVALID_REQUEST,
                    message="request body must be {\"items\": [ {...}, ... ]}")
            try:
                result = await self.registry.add_identifiers_batch(items)
            except BatchRequestInvalid as e:
                return IdentifierAddBatchResponse(status=OperationStatus.INVALID_REQUEST, message=str(e))
            return IdentifierAddBatchResponse(**result)

        @self.router.get("/capabilities", response_model=RegistryCapabilitiesResponse,
                         tags=["Entity Registry"])
        async def capabilities_route(current_user: Dict = Depends(auth)):
            from ..build_info import detect_version
            return RegistryCapabilitiesResponse(
                features=list(REGISTRY_FEATURES), limits=dict(BATCH_LIMITS),
                server_version=detect_version() or None)

        # -- Aliases --

        @self.router.post("/aliases/add", response_model=AliasEnvelope, tags=["Entity Registry"])
        async def add_alias_route(
            request: AliasCreateRequest,
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                alias = await self.registry.add_alias(
                    entity_id=entity_id, alias_name=request.alias_name,
                    alias_type=request.alias_type, is_primary=request.is_primary,
                    created_by=request.created_by, notes=request.notes,
                    is_placeholder_name=request.is_placeholder_name,
                )
                return AliasEnvelope(status=OperationStatus.CREATED, alias=AliasResponse(**alias))
            except ValueError as e:
                return AliasEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), alias=None)

        @self.router.get("/aliases/list", response_model=AliasListResponse, tags=["Entity Registry"])
        async def list_aliases_route(
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            aliases = await self.registry.list_aliases(entity_id)
            items = [AliasResponse(**a) for a in aliases]
            return AliasListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                aliases=items, total_count=len(items),
            )

        @self.router.delete("/aliases/retract", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def retract_alias_route(
            alias_id: int = Query(..., description="Alias ID"),
            current_user: Dict = Depends(auth),
        ):
            removed = await self.registry.retract_alias(alias_id)
            if not removed:
                return RegistryWriteResponse(status=OperationStatus.NOT_FOUND, message=f"Alias not found: {alias_id}", alias_id=alias_id)
            return RegistryWriteResponse(status=OperationStatus.DELETED, alias_id=alias_id)

        # -- Categories --

        @self.router.get("/categories", response_model=CategoryListResponse, tags=["Entity Registry"])
        async def list_categories_route(current_user: Dict = Depends(auth)):
            categories = await self.registry.list_categories()
            items = [CategoryItem(**c) for c in categories]
            return CategoryListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                categories=items, total_count=len(items),
            )

        @self.router.post("/categories", response_model=CategoryResponse, tags=["Entity Registry"])
        async def create_category_route(request: CategoryCreateRequest, current_user: Dict = Depends(auth)):
            try:
                category = await self.registry.create_category(
                    category_key=request.category_key,
                    category_label=request.category_label,
                    category_description=request.category_description,
                )
                return CategoryResponse(status=OperationStatus.CREATED, **category)
            except HTTPException:
                raise
            except Exception as e:
                return CategoryResponse(status=OperationStatus.INVALID_REQUEST, message=str(e))

        @self.router.get("/categories/entity", response_model=EntityCategoryListResponse,
                         tags=["Entity Registry"])
        async def list_entity_categories_route(
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            cats = await self.registry.list_entity_categories(entity_id)
            items = [EntityCategoryResponse(**c) for c in cats]
            return EntityCategoryListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                entity_categories=items, total_count=len(items),
            )

        @self.router.post("/categories/assign", response_model=EntityCategoryEnvelope,
                          tags=["Entity Registry"])
        async def add_entity_category_route(
            request: EntityCategoryRequest,
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                result = await self.registry.add_entity_category(
                    entity_id=entity_id, category_key=request.category_key,
                    created_by=request.created_by, notes=request.notes,
                )
                return EntityCategoryEnvelope(status=OperationStatus.CREATED, entity_category=EntityCategoryResponse(**result))
            except ValueError as e:
                return EntityCategoryEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), entity_category=None)

        @self.router.delete("/categories/retract", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def retract_entity_category_route(
            entity_id: str = Query(..., description="Entity ID"),
            category_key: str = Query(..., description="Category key"),
            current_user: Dict = Depends(auth),
        ):
            try:
                removed = await self.registry.retract_entity_category(entity_id, category_key)
                if not removed:
                    return RegistryWriteResponse(status=OperationStatus.NOT_FOUND,
                                                 message=f"Category mapping not found: {entity_id}/{category_key}",
                                                 entity_id=entity_id, category_key=category_key)
                return RegistryWriteResponse(status=OperationStatus.DELETED, entity_id=entity_id, category_key=category_key)
            except ValueError as e:
                return RegistryWriteResponse(status=OperationStatus.INVALID_REQUEST, message=str(e),
                                             entity_id=entity_id, category_key=category_key)

        @self.router.get("/categories/entities", response_model=EntityListResponse,
                         tags=["Entity Registry"])
        async def list_entities_by_category_route(
            category_key: str = Query(..., description="Category key"),
            page: int = Query(1, ge=1),
            page_size: int = Query(20, ge=1, le=100),
            current_user: Dict = Depends(auth),
        ):
            entities, total = await self.registry.list_entities_by_category(
                category_key, page=page, page_size=page_size,
            )
            return EntityListResponse(
                status=OperationStatus.FOUND if entities else OperationStatus.EMPTY,
                entities=[_entity_to_response(e) for e in entities],
                total_count=total, page=page, page_size=page_size,
            )

        # -- Location Types --

        @self.router.get("/location/types", response_model=LocationTypeListResponse, tags=["Entity Registry"])
        async def list_location_types_route(current_user: Dict = Depends(auth)):
            types = await self.registry.list_location_types()
            items = [LocationTypeItem(**t) for t in types]
            return LocationTypeListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                location_types=items, total_count=len(items),
            )

        @self.router.post("/location/types", response_model=LocationTypeResponse, tags=["Entity Registry"])
        async def create_location_type_route(request: LocationTypeCreateRequest, current_user: Dict = Depends(auth)):
            try:
                lt = await self.registry.create_location_type(
                    type_key=request.type_key, type_label=request.type_label,
                    type_description=request.type_description,
                )
                return LocationTypeResponse(status=OperationStatus.CREATED, **lt)
            except HTTPException:
                raise
            except Exception as e:
                if 'duplicate key' in str(e).lower() or 'unique' in str(e).lower():
                    return LocationTypeResponse(status=OperationStatus.ALREADY_EXISTS,
                                                message=f"Location type already exists: {request.type_key}")
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

        # -- Locations --

        @self.router.post("/locations/add", response_model=LocationEnvelope, tags=["Entity Registry"])
        async def create_location_route(
            request: LocationCreateRequest,
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                loc = await self.registry.create_location(
                    entity_id=entity_id, location_type_key=request.location_type_key,
                    created_by=None, **request.model_dump(exclude={'location_type_key'}),
                )
                return LocationEnvelope(status=OperationStatus.CREATED, location=LocationResponse(**loc))
            except ValueError as e:
                return LocationEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), location=None)

        @self.router.get("/locations/get", response_model=LocationEnvelope, tags=["Entity Registry"])
        async def get_location_route(
            location_id: int = Query(..., description="Location ID"),
            current_user: Dict = Depends(auth),
        ):
            loc = await self.registry.get_location(location_id)
            if loc is None:
                return LocationEnvelope(status=OperationStatus.NOT_FOUND,
                                        message=f"Location not found: {location_id}", location=None)
            return LocationEnvelope(status=OperationStatus.FOUND, location=LocationResponse(**loc))

        @self.router.get("/locations/list", response_model=LocationListResponse, tags=["Entity Registry"])
        async def list_locations_route(
            entity_id: str = Query(..., description="Entity ID"),
            include_expired: bool = Query(False, description="Include expired locations"),
            current_user: Dict = Depends(auth),
        ):
            locs = await self.registry.list_locations(entity_id, include_expired=include_expired)
            items = [LocationResponse(**loc) for loc in locs]
            return LocationListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                locations=items, total_count=len(items),
            )

        @self.router.put("/locations/update", response_model=LocationEnvelope, tags=["Entity Registry"])
        async def update_location_route(
            request: LocationUpdateRequest,
            location_id: int = Query(..., description="Location ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                loc = await self.registry.update_location(
                    location_id=location_id, updated_by=request.updated_by,
                    **request.model_dump(exclude={'updated_by'}, exclude_none=True),
                )
                if loc is None:
                    return LocationEnvelope(status=OperationStatus.NOT_FOUND,
                                            message=f"Location not found: {location_id}", location=None)
                return LocationEnvelope(status=OperationStatus.UPDATED, location=LocationResponse(**loc))
            except ValueError as e:
                return LocationEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), location=None)

        @self.router.delete("/locations/retract", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def retract_location_route(
            location_id: int = Query(..., description="Location ID"),
            current_user: Dict = Depends(auth),
        ):
            removed = await self.registry.retract_location(location_id)
            if not removed:
                return RegistryWriteResponse(status=OperationStatus.NOT_FOUND,
                                             message=f"Location not found: {location_id}", location_id=location_id)
            return RegistryWriteResponse(status=OperationStatus.DELETED, location_id=location_id)

        # -- Location Categories --

        @self.router.post("/locations/categories/assign", response_model=LocationCategoryEnvelope,
                          tags=["Entity Registry"])
        async def add_location_category_route(
            request: LocationCategoryRequest,
            location_id: int = Query(..., description="Location ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                result = await self.registry.add_location_category(
                    location_id=location_id, category_key=request.category_key,
                    created_by=request.created_by, notes=request.notes,
                )
                return LocationCategoryEnvelope(status=OperationStatus.CREATED, location_category=LocationCategoryResponse(**result))
            except ValueError as e:
                return LocationCategoryEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), location_category=None)

        @self.router.delete("/locations/categories/retract", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def retract_location_category_route(
            location_id: int = Query(..., description="Location ID"),
            category_key: str = Query(..., description="Category key"),
            current_user: Dict = Depends(auth),
        ):
            try:
                removed = await self.registry.retract_location_category(location_id, category_key)
                if not removed:
                    return RegistryWriteResponse(status=OperationStatus.NOT_FOUND,
                                                 message=f"Location category mapping not found: {location_id}/{category_key}",
                                                 location_id=location_id, category_key=category_key)
                return RegistryWriteResponse(status=OperationStatus.DELETED, location_id=location_id, category_key=category_key)
            except ValueError as e:
                return RegistryWriteResponse(status=OperationStatus.INVALID_REQUEST, message=str(e),
                                             location_id=location_id, category_key=category_key)

        @self.router.get("/locations/categories/list", response_model=LocationCategoryListResponse, tags=["Entity Registry"])
        async def list_location_categories_route(
            location_id: int = Query(..., description="Location ID"),
            current_user: Dict = Depends(auth),
        ):
            cats = await self.registry.list_location_categories(location_id)
            items = [LocationCategoryResponse(**c) for c in cats]
            return LocationCategoryListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                location_categories=items, total_count=len(items),
            )

        # -- Relationship Types --

        @self.router.get("/relationship/types", response_model=RelationshipTypeListResponse, tags=["Entity Registry"])
        async def list_relationship_types_route(current_user: Dict = Depends(auth)):
            types = await self.registry.list_relationship_types()
            items = [RelationshipTypeItem(**t) for t in types]
            return RelationshipTypeListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                relationship_types=items, total_count=len(items),
            )

        @self.router.post("/relationship/types", response_model=RelationshipTypeResponse,
                          tags=["Entity Registry"])
        async def create_relationship_type_route(
            request: RelationshipTypeCreateRequest, current_user: Dict = Depends(auth),
        ):
            try:
                rt = await self.registry.create_relationship_type(
                    type_key=request.type_key, type_label=request.type_label,
                    type_description=request.type_description,
                    inverse_key=request.inverse_key,
                )
                return RelationshipTypeResponse(status=OperationStatus.CREATED, **rt)
            except HTTPException:
                raise
            except Exception as e:
                if 'duplicate key' in str(e).lower() or 'unique' in str(e).lower():
                    return RelationshipTypeResponse(status=OperationStatus.ALREADY_EXISTS,
                                                    message=f"Relationship type already exists: {request.type_key}")
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

        # -- Relationships --

        @self.router.post("/relationships", response_model=RelationshipEnvelope, tags=["Entity Registry"])
        async def create_relationship_route(
            request: RelationshipCreateRequest, current_user: Dict = Depends(auth),
        ):
            try:
                rel = await self.registry.create_relationship(
                    entity_source=request.entity_source,
                    entity_destination=request.entity_destination,
                    relationship_type_key=request.relationship_type_key,
                    start_datetime=request.start_datetime,
                    end_datetime=request.end_datetime,
                    description=request.description,
                    created_by=request.created_by,
                    notes=request.notes,
                )
                return RelationshipEnvelope(status=OperationStatus.CREATED, relationship=RelationshipResponse(**rel))
            except ValueError as e:
                return RelationshipEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), relationship=None)

        @self.router.get("/relationships/get", response_model=RelationshipEnvelope, tags=["Entity Registry"])
        async def get_relationship_route(
            relationship_id: int = Query(..., description="Relationship ID"),
            current_user: Dict = Depends(auth),
        ):
            rel = await self.registry.get_relationship(relationship_id)
            if rel is None:
                return RelationshipEnvelope(status=OperationStatus.NOT_FOUND,
                                            message=f"Relationship not found: {relationship_id}", relationship=None)
            return RelationshipEnvelope(status=OperationStatus.FOUND, relationship=RelationshipResponse(**rel))

        @self.router.get("/relationships/list", response_model=RelationshipListResponse,
                         tags=["Entity Registry"])
        async def list_relationships_route(
            entity_id: str = Query(..., description="Entity ID"),
            direction: str = Query('both', description="outgoing, incoming, or both"),
            include_expired: bool = Query(False, description="Include non-current relationships"),
            page: int = Query(1, ge=1, description="1-based page number"),
            page_size: int = Query(20, ge=1, le=100, description="Rows per page (max 100)"),
            current_user: Dict = Depends(auth),
        ):
            rels, total = await self.registry.list_relationships(
                entity_id, direction=direction, include_expired=include_expired,
                page=page, page_size=page_size,
            )
            items = [RelationshipResponse(**r) for r in rels]
            return RelationshipListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                relationships=items, total_count=total,
                page=page, page_size=page_size,
            )

        @self.router.put("/relationships/update", response_model=RelationshipEnvelope,
                         tags=["Entity Registry"])
        async def update_relationship_route(
            request: RelationshipUpdateRequest,
            relationship_id: int = Query(..., description="Relationship ID"),
            current_user: Dict = Depends(auth),
        ):
            try:
                rel = await self.registry.update_relationship(
                    relationship_id=relationship_id, updated_by=request.updated_by,
                    **request.model_dump(exclude={'updated_by'}, exclude_none=True),
                )
                if rel is None:
                    return RelationshipEnvelope(status=OperationStatus.NOT_FOUND,
                                                message=f"Relationship not found: {relationship_id}", relationship=None)
                return RelationshipEnvelope(status=OperationStatus.UPDATED, relationship=RelationshipResponse(**rel))
            except ValueError as e:
                return RelationshipEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), relationship=None)

        @self.router.delete("/relationships/retract", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def retract_relationship_route(
            relationship_id: int = Query(..., description="Relationship ID"),
            current_user: Dict = Depends(auth),
        ):
            removed = await self.registry.retract_relationship(relationship_id)
            if not removed:
                return RegistryWriteResponse(status=OperationStatus.NOT_FOUND,
                                             message=f"Relationship not found or already retracted: {relationship_id}",
                                             relationship_id=relationship_id)
            return RegistryWriteResponse(status=OperationStatus.DELETED, relationship_id=relationship_id)

        # -- Same-As --

        @self.router.post("/sameas", response_model=SameAsEnvelope, tags=["Entity Registry"])
        async def create_same_as_route(request: SameAsCreateRequest, current_user: Dict = Depends(auth)):
            try:
                mapping = await self.registry.create_same_as(
                    source_entity_id=request.source_entity_id,
                    target_entity_id=request.target_entity_id,
                    relationship_type=request.relationship_type,
                    confidence=request.confidence, reason=request.reason,
                    created_by=request.created_by, notes=request.notes,
                )
                return SameAsEnvelope(status=OperationStatus.CREATED, same_as=SameAsResponse(**mapping))
            except ValueError as e:
                return SameAsEnvelope(status=OperationStatus.INVALID_REQUEST, message=str(e), same_as=None)

        @self.router.get("/sameas/list", response_model=SameAsListResponse, tags=["Entity Registry"])
        async def get_same_as_route(
            entity_id: str = Query(..., description="Entity ID"),
            current_user: Dict = Depends(auth),
        ):
            mappings = await self.registry.get_same_as(entity_id)
            items = [SameAsResponse(**m) for m in mappings]
            return SameAsListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                same_as=items, total_count=len(items),
            )

        @self.router.put("/sameas/retract", response_model=SameAsEnvelope, tags=["Entity Registry"])
        async def retract_same_as_route(
            request: SameAsRetractRequest,
            same_as_id: int = Query(..., description="Same-as mapping ID"),
            current_user: Dict = Depends(auth),
        ):
            retracted = await self.registry.retract_same_as(
                same_as_id=same_as_id, retracted_by=request.retracted_by, reason=request.reason,
            )
            if not retracted:
                return SameAsEnvelope(status=OperationStatus.NOT_FOUND,
                                      message=f"Same-as mapping not found or already retracted: {same_as_id}", same_as=None)
            async with self.registry.pool.acquire() as conn:
                row = await conn.fetchrow("SELECT * FROM entity_same_as WHERE same_as_id = $1", same_as_id)
                return SameAsEnvelope(status=OperationStatus.UPDATED, same_as=SameAsResponse(**dict(row)))

        @self.router.get("/sameas/resolve", response_model=EntityEnvelope, tags=["Entity Registry"])
        async def resolve_entity_route(
            entity_id: str = Query(..., description="Entity ID to resolve"),
            current_user: Dict = Depends(auth),
        ):
            try:
                entity = await self.registry.resolve_entity(entity_id)
                return EntityEnvelope(status=OperationStatus.FOUND, entity=_entity_to_response(entity))
            except ValueError as e:
                return EntityEnvelope(status=OperationStatus.NOT_FOUND, message=str(e), entity=None)

        # -- Entity Types --

        @self.router.get("/entity/types", response_model=EntityTypeListResponse, tags=["Entity Registry"])
        async def list_entity_types_route(current_user: Dict = Depends(auth)):
            types = await self.registry.list_entity_types()
            items = [EntityTypeItem(**t) for t in types]
            return EntityTypeListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                entity_types=items, total_count=len(items),
            )

        @self.router.post("/entity/types", response_model=EntityTypeResponse, tags=["Entity Registry"])
        async def create_entity_type_route(request: EntityTypeCreateRequest, current_user: Dict = Depends(auth)):
            try:
                et = await self.registry.create_entity_type(
                    type_key=request.type_key, type_label=request.type_label,
                    type_description=request.type_description,
                )
                return EntityTypeResponse(status=OperationStatus.CREATED, **et)
            except HTTPException:
                raise
            except Exception as e:
                if 'duplicate key' in str(e).lower() or 'unique' in str(e).lower():
                    return EntityTypeResponse(status=OperationStatus.ALREADY_EXISTS,
                                              message=f"Entity type already exists: {request.type_key}")
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

        # -- Unified metadata management (all six vocabularies) --
        # kind ∈ entity-types | categories | relationship-types | location-types
        #        | identifier-types | alias-types
        # Query-param keyed per the no-path-IDs URL convention.

        from vitalgraph.entity_registry.entity_metadata_ops import (
            MetadataInUseError, UnknownMetadataKindError,
        )

        def _kind_ok(kind: str) -> bool:
            from vitalgraph.entity_registry.entity_metadata_ops import METADATA_KINDS
            return kind in METADATA_KINDS

        @self.router.get("/metadata/{kind}", response_model=MetadataListResponse,
                         tags=["Entity Registry"])
        async def list_metadata_route(
            kind: str,
            include_inactive: bool = Query(False, description="Include retired values"),
            include_usage: bool = Query(False, description="Add usage_count per row"),
            q: Optional[str] = Query(None, description="Prefix filter on key/label"),
            current_user: Dict = Depends(auth),
        ):
            """Dropdown-friendly list. Active-only and count-free by default."""
            if not _kind_ok(kind):
                return MetadataListResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"Unknown metadata kind: {kind}", items=[])
            items = await self.registry.list_metadata(
                kind, include_inactive=include_inactive,
                include_usage=include_usage, q=q)
            return MetadataListResponse(
                status=OperationStatus.FOUND if items else OperationStatus.EMPTY,
                items=[MetadataItemResponse(**i) for i in items])

        @self.router.get("/metadata/{kind}/get", response_model=MetadataItemResponse,
                         tags=["Entity Registry"])
        async def get_metadata_route(
            kind: str, key: str = Query(..., description="Metadata key"),
            current_user: Dict = Depends(auth),
        ):
            if not _kind_ok(kind):
                return MetadataItemResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"Unknown metadata kind: {kind}")
            item = await self.registry.get_metadata(kind, key)
            if item is None:
                return MetadataItemResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"{kind} not found: {key}")
            return MetadataItemResponse(status=OperationStatus.FOUND, **item)

        @self.router.post("/metadata/{kind}", response_model=MetadataItemResponse,
                          tags=["Entity Registry"])
        async def create_metadata_route(
            kind: str, request: MetadataCreateRequest,
            current_user: Dict = Depends(auth),
        ):
            if not _kind_ok(kind):
                return MetadataItemResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"Unknown metadata kind: {kind}")
            try:
                item = await self.registry.create_metadata(
                    kind, key=request.key, label=request.label,
                    description=request.description, inverse_key=request.inverse_key)
                return MetadataItemResponse(status=OperationStatus.CREATED, **item)
            except ValueError as e:
                # duplicate key is a conflict (already-exists); a bad inverse_key is
                # an invalid request.
                op = (OperationStatus.ALREADY_EXISTS if 'already exists' in str(e)
                      else OperationStatus.INVALID_REQUEST)
                return MetadataItemResponse(status=op, message=str(e))

        @self.router.put("/metadata/{kind}/update", response_model=MetadataItemResponse,
                         tags=["Entity Registry"])
        async def update_metadata_route(
            kind: str, request: MetadataUpdateRequest,
            key: str = Query(..., description="Metadata key (immutable)"),
            current_user: Dict = Depends(auth),
        ):
            if not _kind_ok(kind):
                return MetadataItemResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"Unknown metadata kind: {kind}")
            try:
                item = await self.registry.update_metadata(
                    kind, key, label=request.label,
                    description=request.description, is_active=request.is_active,
                    inverse_key=request.inverse_key)
            except ValueError as e:
                return MetadataItemResponse(status=OperationStatus.INVALID_REQUEST, message=str(e))
            if item is None:
                return MetadataItemResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"{kind} not found: {key}")
            return MetadataItemResponse(status=OperationStatus.UPDATED, **item)

        @self.router.delete("/metadata/{kind}/delete", response_model=RegistryWriteResponse, tags=["Entity Registry"])
        async def delete_metadata_route(
            kind: str, key: str = Query(..., description="Metadata key"),
            current_user: Dict = Depends(auth),
        ):
            if not _kind_ok(kind):
                return RegistryWriteResponse(status=OperationStatus.NOT_FOUND,
                                             message=f"Unknown metadata kind: {kind}", kind=kind, key=key)
            try:
                deleted = await self.registry.delete_metadata(kind, key)
            except MetadataInUseError as e:
                return RegistryWriteResponse(
                    status=OperationStatus.ALREADY_EXISTS,
                    message=f"Metadata in use: {e.key} (usage_count={e.usage_count})",
                    kind=kind, key=e.key)
            if not deleted:
                return RegistryWriteResponse(status=OperationStatus.NOT_FOUND,
                                             message=f"{kind} not found: {key}", kind=kind, key=key)
            return RegistryWriteResponse(status=OperationStatus.DELETED, kind=kind, key=key)

        # -- Change Log --

        @self.router.get("/changelog/entity", response_model=ChangeLogResponse, tags=["Entity Registry"])
        async def get_entity_changelog_route(
            entity_id: str = Query(..., description="Entity ID"),
            change_type: Optional[str] = Query(None),
            limit: int = Query(50, ge=1, le=500),
            offset: int = Query(0, ge=0),
            current_user: Dict = Depends(auth),
        ):
            entries, total = await self.registry.get_change_log(
                entity_id=entity_id, change_type=change_type, limit=limit, offset=offset,
            )
            return ChangeLogResponse(
                status=OperationStatus.FOUND if entries else OperationStatus.EMPTY,
                entries=[ChangeLogEntry(**e) for e in entries], total_count=total,
            )

        @self.router.get("/changelog", response_model=ChangeLogResponse, tags=["Entity Registry"])
        async def get_recent_changelog_route(
            change_type: Optional[str] = Query(None),
            limit: int = Query(50, ge=1, le=500),
            current_user: Dict = Depends(auth),
        ):
            entries = await self.registry.get_recent_changes(limit=limit, change_type=change_type)
            return ChangeLogResponse(
                status=OperationStatus.FOUND if entries else OperationStatus.EMPTY,
                entries=[ChangeLogEntry(**e) for e in entries], total_count=len(entries),
            )

        # -- Admin: Index Rebuild --

        @self.router.post("/admin/rebuild", response_model=AdminRebuildResponse, tags=["Entity Registry Admin"])
        async def admin_rebuild_route(
            rebuild_fuzzy: bool = Query(True, description="Rebuild the in-memory fuzzy index"),
            rebuild_weaviate: bool = Query(False, description="Full Weaviate entity + location sync"),
            notify_workers: bool = Query(True, description="Send pg NOTIFY so other workers also rebuild"),
            current_user: Dict = Depends(auth),
        ):
            """Rebuild secondary indexes (fuzzy, Weaviate) and notify all workers.

            Intended for use after bulk data loads or manual data corrections.
            The fuzzy rebuild reloads the entire MinHash LSH index from PostgreSQL.
            The Weaviate rebuild does a full entity + location sync (upsert, not drop/recreate).
            """
            import time as _time
            reg = self.registry
            results: List[SubsystemRebuildResult] = []

            if rebuild_fuzzy and reg.fuzzy_index:
                start = _time.time()
                errors: List[str] = []
                count = 0
                try:
                    count = await reg.fuzzy_index.initialize(reg.pool)
                except Exception as e:
                    errors.append(f"fuzzy rebuild failed: {e}")
                    logger.exception("Admin rebuild: fuzzy index rebuild failed")
                duration = _time.time() - start

                if not errors:
                    logger.info(f"Admin rebuild: fuzzy index rebuilt — {count} entities in {duration:.1f}s")
                    if notify_workers:
                        try:
                            await reg._notify_fuzzy_reload()
                            logger.info("Admin rebuild: notified workers to reload fuzzy index")
                        except Exception as e:
                            errors.append(f"worker notify failed: {e}")
                            logger.exception("Admin rebuild: fuzzy worker notify failed")

                results.append(SubsystemRebuildResult(
                    subsystem='fuzzy',
                    duration_seconds=round(duration, 1),
                    counts={'entities_indexed': count},
                    errors=errors,
                ))
            elif rebuild_fuzzy:
                results.append(SubsystemRebuildResult(subsystem='fuzzy', enabled=False))

            if rebuild_weaviate:
                weaviate_index = getattr(reg, 'weaviate_index', None)
                if weaviate_index:
                    start = _time.time()
                    errors = []
                    ent_count = ent_deleted = loc_count = loc_deleted = 0
                    try:
                        await weaviate_index.ensure_collection()
                        ent_count, ent_deleted = await weaviate_index.full_sync(
                            reg.pool, batch_size=200)
                        loc_count, loc_deleted = await weaviate_index.location_sync(
                            reg.pool, batch_size=200)
                    except Exception as e:
                        errors.append(f"weaviate sync failed: {e}")
                        logger.exception("Admin rebuild: Weaviate sync failed")
                    duration = _time.time() - start

                    if not errors:
                        logger.info(
                            f"Admin rebuild: Weaviate sync — {ent_count} entities, "
                            f"{loc_count} locations in {duration:.1f}s"
                        )

                    results.append(SubsystemRebuildResult(
                        subsystem='weaviate',
                        duration_seconds=round(duration, 1),
                        counts={
                            'entities_upserted': ent_count,
                            'entities_deleted': ent_deleted,
                            'locations_upserted': loc_count,
                            'locations_deleted': loc_deleted,
                        },
                        errors=errors,
                    ))
                else:
                    results.append(SubsystemRebuildResult(subsystem='weaviate', enabled=False))

            return AdminRebuildResponse.from_results(results)

        # -- Similar / Fuzzy --

        @self.router.get("/search/similar", response_model=SimilarEntityResponse, tags=["Entity Registry"])
        async def find_similar_route(
            name: str = Query(..., description="Entity name to search for"),
            type_key: Optional[str] = Query(None, description="Filter by entity type"),
            country: Optional[str] = Query(None),
            region: Optional[str] = Query(None),
            locality: Optional[str] = Query(None),
            limit: int = Query(10, ge=1, le=100),
            min_score: float = Query(50.0, ge=0, le=100),
            current_user: Dict = Depends(auth),
        ):
            candidates = await self.registry.find_similar(
                name=name, country=country, region=region, locality=locality,
                type_key=type_key, limit=limit, min_score=min_score,
            )
            return SimilarEntityResponse(
                status=OperationStatus.FOUND if candidates else OperationStatus.EMPTY,
                candidates=[SimilarEntityResult(**c) for c in candidates],
            )

        # -- Entity Search (unified semantic + geo) --

        @self.router.get("/search/entity", response_model=EntitySearchResponse, tags=["Entity Registry"])
        async def search_entity_route(
            q: Optional[str] = Query(None, description="Free-text query (vectorized). Omit for geo-only search."),
            identifier_value: Optional[str] = Query(None, description="Search by external identifier value"),
            identifier_namespace: Optional[str] = Query(None, description="Identifier namespace (requires identifier_value)"),
            type_key: Optional[str] = Query(None),
            category_key: Optional[str] = Query(None),
            country: Optional[str] = Query(None),
            region: Optional[str] = Query(None),
            locality: Optional[str] = Query(None),
            latitude: Optional[float] = Query(None, ge=-90, le=90, description="Center latitude for geo range"),
            longitude: Optional[float] = Query(None, ge=-180, le=180, description="Center longitude for geo range"),
            radius_km: Optional[float] = Query(None, gt=0, description="Radius in km for geo range filter"),
            limit: int = Query(20, ge=1, le=100),
            min_certainty: float = Query(0.7, ge=0, le=1),
            current_user: Dict = Depends(auth),
        ):
            search = self.search

            has_geo = latitude is not None and longitude is not None and radius_km is not None
            has_query = q is not None and q.strip()
            has_identifier = identifier_value is not None and identifier_value.strip()

            if not has_query and not has_geo and not has_identifier:
                return EntitySearchResponse(
                    status=OperationStatus.INVALID_REQUEST,
                    message="Must provide 'q' (semantic), geo params (latitude/longitude/radius_km), "
                            "identifier_value, or a combination",
                    query=None, filters={}, results=[],
                )

            filters = {}
            if type_key:
                filters["type_key"] = type_key
            if category_key:
                filters["category_key"] = category_key
            if country:
                filters["country"] = country
            if region:
                filters["region"] = region
            if locality:
                filters["locality"] = locality
            if has_geo:
                filters["geo_range"] = {"latitude": latitude, "longitude": longitude, "radius_km": radius_km}
            if has_identifier:
                filters["identifier"] = {"value": identifier_value}
                if identifier_namespace:
                    filters["identifier"]["namespace"] = identifier_namespace

            id_kw = {}
            if has_identifier:
                id_kw = {"identifier_value": identifier_value, "identifier_namespace": identifier_namespace}

            if has_query and has_geo:
                # Combined: semantic + geo radius
                raw = await search.search_topic_near(
                    query=q, latitude=latitude, longitude=longitude, radius_km=radius_km,
                    type_key=type_key, category_key=category_key,
                    limit=limit, min_certainty=min_certainty, **id_kw,
                )
                results = [EntitySearchResult(
                    **{k: v for k, v in r.items() if k != 'locations'},
                    locations=[EntitySearchLocationResult(**loc) for loc in r.get('locations', [])],
                ) for r in raw]
            elif has_query:
                # Semantic only
                raw = await search.search_topic(
                    query=q, type_key=type_key, category_key=category_key,
                    country=country, region=region, locality=locality,
                    limit=limit, min_certainty=min_certainty, **id_kw,
                )
                results = [EntitySearchResult(**r) for r in raw]
            elif has_geo:
                # Geo only — entities with a location within radius
                raw = await search.search_entities_near(
                    latitude=latitude, longitude=longitude, radius_km=radius_km,
                    type_key=type_key, limit=limit, **id_kw,
                )
                results = [EntitySearchResult(
                    **{k: v for k, v in r.items() if k != 'locations'},
                    locations=[EntitySearchLocationResult(**loc) for loc in r.get('locations', [])],
                ) for r in raw]
            else:
                # Identifier-only: exact match, no vector
                raw = await search.search_by_identifier(
                    identifier_value=identifier_value,
                    identifier_namespace=identifier_namespace,
                    type_key=type_key, category_key=category_key,
                    country=country, region=region, locality=locality,
                    limit=limit,
                )
                results = [EntitySearchResult(**r) for r in raw]

            return EntitySearchResponse(
                status=OperationStatus.FOUND if results else OperationStatus.EMPTY,
                query=q if has_query else None,
                filters=filters,
                results=results,
            )

        # -- Location Search (geo-radius on LocationIndex) --

        @self.router.get("/search/location", response_model=LocationSearchResponse, tags=["Entity Registry"])
        async def search_location_route(
            external_location_id: Optional[str] = Query(None, description="Business-assigned location reference"),
            latitude: Optional[float] = Query(None, ge=-90, le=90, description="Center latitude"),
            longitude: Optional[float] = Query(None, ge=-180, le=180, description="Center longitude"),
            radius_km: Optional[float] = Query(None, gt=0, description="Radius in km"),
            q: Optional[str] = Query(None, description="Semantic search on location name/description"),
            address: Optional[str] = Query(None, description="Keyword search on address lines (BM25)"),
            location_type_key: Optional[str] = Query(None, description="Filter by location type"),
            country_code: Optional[str] = Query(None, description="Filter by country code (e.g. US, GB)"),
            locality: Optional[str] = Query(None, description="Filter by city/locality"),
            admin_area_1: Optional[str] = Query(None, description="Filter by state/province"),
            postal_code: Optional[str] = Query(None, description="Filter by postal code"),
            location_name: Optional[str] = Query(None, description="Filter by exact location name"),
            entity_id: Optional[str] = Query(None, description="Filter to a specific entity"),
            is_primary: Optional[bool] = Query(None, description="Filter primary locations only"),
            include_expired: bool = Query(False, description="Include locations outside effective dates (PostgreSQL only)"),
            min_certainty: float = Query(0.5, ge=0.0, le=1.0, description="Min certainty for semantic search"),
            limit: int = Query(20, ge=1, le=100),
            current_user: Dict = Depends(auth),
        ):
            has_geo = latitude is not None and longitude is not None and radius_km is not None
            has_semantic = q is not None and q.strip()
            has_address = address is not None and address.strip()
            has_external_id = external_location_id is not None and external_location_id.strip()

            if not has_geo and not has_semantic and not has_address and not has_external_id:
                return LocationSearchResponse(
                    status=OperationStatus.INVALID_REQUEST,
                    message="Must provide at least one of: external_location_id, "
                            "geo params (latitude/longitude/radius_km), q (semantic), or address (BM25)",
                    results=[],
                )

            # PostgreSQL path: external_location_id without geo/semantic/address
            if has_external_id and not has_geo and not has_semantic and not has_address:
                assert external_location_id is not None
                rows = await self.registry.search_locations_by_external_id(
                    external_location_id=external_location_id.strip(),
                    entity_id=entity_id,
                    include_expired=include_expired,
                )
                return LocationSearchResponse(
                    status=OperationStatus.FOUND if rows else OperationStatus.EMPTY,
                    results=[LocationSearchResult(**r) for r in rows],
                )

            # PostgreSQL path: geo, semantic, address, or combinations
            raw = await self.search.search_locations_near(
                latitude=latitude, longitude=longitude, radius_km=radius_km,
                q=q, address=address,
                location_type_key=location_type_key,
                country_code=country_code, locality=locality,
                admin_area_1=admin_area_1, postal_code=postal_code,
                location_name=location_name, entity_id=entity_id,
                is_primary=is_primary,
                external_location_id=external_location_id.strip() if external_location_id else None,
                min_certainty=min_certainty,
                limit=limit,
            )
            return LocationSearchResponse(
                status=OperationStatus.FOUND if raw else OperationStatus.EMPTY,
                results=[LocationSearchResult(**r) for r in raw],
            )


        # -- Admin: Populate vectors/FTS/geo --

        @self.router.post(
            "/admin/populate-vectors",
            response_model=AdminRebuildResponse,
            tags=["Entity Registry"],
            summary="Rebuild all vector/FTS/geo data for entity registry",
        )
        async def populate_vectors_route(current_user: Dict = Depends(auth)):
            from ..entity_registry.entity_registry_vector_populator import (
                EntityRegistryVectorPopulator,
            )
            pool = self.registry.pool
            populator = EntityRegistryVectorPopulator(pool)
            stats = await populator.full_rebuild()

            # stats.errors is a COUNT of records that failed, not a list of
            # messages; surface it both as a counter and as one descriptive error
            # string so the contract status derives correctly.
            vector_errors: List[str] = []
            if stats.errors:
                vector_errors.append(f"{stats.errors} record(s) failed to vectorize")

            return AdminRebuildResponse.from_results([
                SubsystemRebuildResult(
                    subsystem='vectors',
                    duration_seconds=round(stats.elapsed_seconds, 1),
                    counts={
                        'entities_processed': stats.entities_processed,
                        'entities_vectorized': stats.entities_vectorized,
                        'locations_processed': stats.locations_processed,
                        'locations_vectorized': stats.locations_vectorized,
                        'failed_records': stats.errors,
                    },
                    errors=vector_errors,
                ),
                SubsystemRebuildResult(
                    subsystem='geo',
                    counts={'geo_rows_inserted': stats.geo_rows_inserted},
                ),
            ])


def create_entity_registry_router(app_impl, auth_dependency) -> APIRouter:
    """Factory function to create the entity registry router."""
    endpoint = EntityRegistryEndpoint(app_impl, auth_dependency)
    return endpoint.router
