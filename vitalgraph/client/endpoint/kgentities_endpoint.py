"""
VitalGraph Client KGEntities Endpoint - Refactored with Standardized Responses

Client-side implementation for KGEntities operations.
All responses contain VitalSigns GraphObjects, hiding wire format complexity.
"""

import httpx
import time
import logging
from typing import Dict, Any, Literal, Optional, List, Union, overload

from vital_ai_vitalsigns.vitalsigns import VitalSigns

from .base_endpoint import BaseEndpoint, http_status_of, replay_safe_mode
from ..utils.client_utils import VitalGraphClientError, validate_required_params, build_query_params
from ..utils.format_helpers import (
    ClientWireFormat,
    serialize_graphobjects_for_request,
    deserialize_response_to_graphobjects,
    extract_pagination_from_json_quads,
    is_json_quads_response,
    FORMAT_TO_CONTENT_TYPE,
)
from ..response.client_response import (
    EntityResponse,
    CreateEntityResponse,
    UpdateEntityResponse,
    EntityGraphResponse,
    FrameResponse,
    FrameGraphResponse,
    PaginatedGraphObjectResponse,
    MultiEntityGraphResponse,
    MultiFrameGraphResponse,
    DeleteResponse,
    QueryResponse,
    EntityGraph,
    FrameGraph
)
from ..response.response_builder import (
    build_success_response,
    build_error_response,
    extract_pagination_metadata,
    build_entity_graph,
    build_frame_graph,
    count_object_types,
    group_objects_by_entity_graph
)

logger = logging.getLogger(__name__)


class KGEntitiesEndpoint(BaseEndpoint):
    """Client endpoint for KGEntities operations with standardized responses."""
    
    def __init__(self, client):
        """Initialize the endpoint with VitalSigns instance."""
        super().__init__(client)
        self.vs = VitalSigns()
    
    async def _make_request(self, method: str, url: str, params=None, json=None, headers=None, content=None, idempotent=None):
        """
        Make authenticated HTTP request with automatic token refresh.
        Uses base endpoint's authenticated request method.
        """
        try:
            url_parts = url.split('/')
            operation = url_parts[-1] if url_parts else 'request'
            
            start_time = time.time()
            
            # Use base endpoint's authenticated request method for token refresh
            kwargs = {}
            if params:
                kwargs['params'] = params
            if json is not None:
                kwargs['json'] = json
            if headers:
                kwargs['headers'] = headers
            if content is not None:
                kwargs['content'] = content
            if idempotent is not None:
                # WHICH POSTS MAY BE REPLAYED, and this used to be read-only ones
                # only (`issues/253`). A POST is not idempotent by method, so the
                # retry policy refuses to replay one after a post-send failure —
                # which on production turned ~190 timed-out frame writes a week
                # into UNCERTAIN WRITES nobody could resolve.
                #
                # A WRITE may now opt in where the server path makes it true: the
                # subject-level write DELETES the subjects it is about to write
                # before writing them, and every server-minted edge URI is derived
                # from its endpoints rather than `uuid4()`, so a replay rewrites
                # the same rows instead of adding to them. All nine production
                # spaces were checked to carry the slim (s,p,o,c) quad key, so
                # `ON CONFLICT DO NOTHING` really dedupes.
                #
                # NOT `create_kgentities`: its server path is a pure INSERT behind
                # an existence check. A replay is safe for the DATA but answers
                # ALREADY_EXISTS — a reported failure for a write that in fact
                # succeeded — so it stays off until a caller can tell those apart.
                kwargs['idempotent'] = idempotent
            
            response = await self._make_authenticated_request(method, url, **kwargs)
            
            duration = time.time() - start_time
            logger.info(f"⏱️  {method} {operation}: {duration:.3f}s")
            
            return response
            
        except httpx.HTTPError as e:
            raise VitalGraphClientError(f"Request failed: {str(e)}")
    
    @overload
    async def list_kgentities(
        self, space_id: str, graph_id: str, page_size: int = ..., offset: int = ...,
        entity_type_uri: Optional[str] = ..., search: Optional[str] = ...,
        include_entity_graph: Literal[False] = ...,
        sort_by: Optional[str] = ..., sort_order: str = ...,
        status: Optional[str] = ..., exclude_status: Optional[str] = ...,
        created_after: Optional[str] = ..., created_before: Optional[str] = ...,
        modified_after: Optional[str] = ..., modified_before: Optional[str] = ...,
        action_type: Optional[str] = ..., provenance_type: Optional[str] = ...,
        form_type: Optional[str] = ...,
    ) -> PaginatedGraphObjectResponse: ...

    @overload
    async def list_kgentities(
        self, space_id: str, graph_id: str, page_size: int = ..., offset: int = ...,
        entity_type_uri: Optional[str] = ..., search: Optional[str] = ...,
        include_entity_graph: Literal[True] = ...,
        sort_by: Optional[str] = ..., sort_order: str = ...,
        status: Optional[str] = ..., exclude_status: Optional[str] = ...,
        created_after: Optional[str] = ..., created_before: Optional[str] = ...,
        modified_after: Optional[str] = ..., modified_before: Optional[str] = ...,
        action_type: Optional[str] = ..., provenance_type: Optional[str] = ...,
        form_type: Optional[str] = ...,
    ) -> MultiEntityGraphResponse: ...

    async def list_kgentities(
        self, 
        space_id: str, 
        graph_id: str, 
        page_size: int = 10, 
        offset: int = 0, 
        entity_type_uri: Optional[str] = None, 
        search: Optional[str] = None, 
        include_entity_graph: bool = False,
        sort_by: Optional[str] = None,
        sort_order: str = "asc",
        status: Optional[str] = None,
        exclude_status: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        modified_after: Optional[str] = None,
        modified_before: Optional[str] = None,
        action_type: Optional[str] = None,
        provenance_type: Optional[str] = None,
        form_type: Optional[str] = None,
    ) -> Union[PaginatedGraphObjectResponse, MultiEntityGraphResponse]:
        """
        List KGEntities with pagination and optional filtering.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            page_size: Number of items per page
            offset: Offset for pagination
            entity_type_uri: Optional entity type URI to filter by
            search: Optional search term
            include_entity_graph: If True, include complete entity graphs
            sort_by: Optional property URI to sort by (e.g. vital-core:hasName)
            sort_order: Sort direction — 'asc' or 'desc'
            status: Filter by status URI (exact match)
            exclude_status: Exclude entities with this status URI
            created_after: Entities created after this ISO 8601 datetime
            created_before: Entities created before this ISO 8601 datetime
            modified_after: Entities modified after this ISO 8601 datetime
            modified_before: Entities modified before this ISO 8601 datetime
            action_type: Filter by action type URI (entity has this value in hasKGActionTypeList)
            provenance_type: Filter by provenance type URI (exact match on hasKGProvenanceType)
            form_type: Filter by hasKGFormType: 'DYNAMIC', 'STRUCTURED' (the
                ontology's KGFormType values) or a full URI. The server sets
                no form type on entities.
            
        Returns:
            PaginatedGraphObjectResponse if include_entity_graph=False
            MultiEntityGraphResponse if include_entity_graph=True
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                page_size=page_size,
                offset=offset,
                entity_type_uri=entity_type_uri,
                search=search,
                include_entity_graph=include_entity_graph,
                sort_by=sort_by,
                sort_order=sort_order if sort_by else None,
                status=status,
                exclude_status=exclude_status,
                created_after=created_after,
                created_before=created_before,
                modified_after=modified_after,
                modified_before=modified_before,
                action_type=action_type,
                provenance_type=provenance_type,
                form_type=form_type,
            )
            
            response = await self._make_request('GET', url, params=params)
            response_data = response.json()
            
            # Use VitalSigns instance
            vs = self.vs
            
            objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS, vs)
            pagination = extract_pagination_from_json_quads(response_data)
            
            if include_entity_graph:
                entity_graphs_dict = group_objects_by_entity_graph(objects)
                entity_graphs = [build_entity_graph(eu, objs) for eu, objs in entity_graphs_dict.items()]
                return build_success_response(
                    MultiEntityGraphResponse,
                    graph_list=entity_graphs,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved {len(entity_graphs)} entity graphs",
                    space_id=space_id, graph_id=graph_id,
                    # The server sends the true total on this branch exactly as
                    # it does on the other one; until 2026-08-16 this branch
                    # computed `pagination` and then threw it away, so a caller
                    # asking for entity graphs got a page with no total. Passed
                    # through rather than recomputed — deriving it from
                    # `entity_graphs` would silently substitute the page length.
                    **pagination,
                    # Kept: this answers a different question from total_count,
                    # namely how many graphs are in THIS response.
                    metadata={'total_graphs': len(entity_graphs)}
                )
            else:
                return build_success_response(
                    PaginatedGraphObjectResponse,
                    objects=objects,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved {len(objects)} entities",
                    space_id=space_id, graph_id=graph_id,
                    entity_type_uri=entity_type_uri, search=search,
                    **pagination,
                    metadata={'object_types': count_object_types(objects)}
                )
                
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error listing entities: {e}")
            response_class = MultiEntityGraphResponse if include_entity_graph else PaginatedGraphObjectResponse
            return build_error_response(
                response_class,
                error_code=1,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )
    
    @overload
    async def get_kgentity(
        self, space_id: str, graph_id: str, uri: Optional[str] = ...,
        reference_id: Optional[str] = ..., include_entity_graph: Literal[False] = ...,
    ) -> EntityResponse: ...

    @overload
    async def get_kgentity(
        self, space_id: str, graph_id: str, uri: Optional[str] = ...,
        reference_id: Optional[str] = ..., include_entity_graph: Literal[True] = ...,
    ) -> EntityGraphResponse: ...

    async def get_kgentity(
        self, 
        space_id: str, 
        graph_id: str, 
        uri: Optional[str] = None, 
        reference_id: Optional[str] = None, 
        include_entity_graph: bool = False
    ) -> Union[EntityResponse, EntityGraphResponse]:
        """
        Get a specific KGEntity by URI or reference ID with optional complete graph.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            uri: KGEntity URI (mutually exclusive with reference_id)
            reference_id: Reference ID (mutually exclusive with uri)
            include_entity_graph: If True, include complete entity graph
            
        Returns:
            EntityResponse if include_entity_graph=False
            EntityGraphResponse if include_entity_graph=True
            
        Raises:
            VitalGraphClientError: If request fails or both uri and reference_id are provided
        """
        self._check_connection()
        
        if uri and reference_id:
            raise VitalGraphClientError("Cannot specify both uri and reference_id")
        if not uri and not reference_id:
            raise VitalGraphClientError("Must specify either uri or reference_id")
        
        validate_required_params(space_id=space_id, graph_id=graph_id)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            
            params_dict = {
                'space_id': space_id,
                'graph_id': graph_id,
                'include_entity_graph': include_entity_graph
            }
            
            if uri:
                params_dict['uri'] = uri
            else:
                params_dict['id'] = reference_id
            
            params = build_query_params(**params_dict)
            
            response = await self._make_request('GET', url, params=params)
            response_data = response.json()
            
            vs = self.vs
            
            objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS, vs)
            if include_entity_graph:
                entity_uri = uri or reference_id
                for obj in objects:
                    if hasattr(obj, 'URI'):
                        from ai_haley_kg_domain.model.KGEntity import KGEntity
                        if isinstance(obj, KGEntity):
                            entity_uri = str(obj.URI)
                            break
                entity_graph = build_entity_graph(entity_uri, objects)
                return build_success_response(
                    EntityGraphResponse,
                    objects=entity_graph,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved entity graph with {len(objects)} objects",
                    space_id=space_id, graph_id=graph_id,
                    requested_uri=uri, requested_reference_id=reference_id,
                    metadata={'object_types': count_object_types(objects)}
                )
            else:
                return build_success_response(
                    EntityResponse,
                    objects=objects,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved entity",
                    space_id=space_id,
                    graph_id=graph_id,
                    metadata={'object_types': count_object_types(objects)}
                )
                
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error getting entity: {e}")
            response_class = EntityGraphResponse if include_entity_graph else EntityResponse
            return build_error_response(
                response_class,
                error_code=2,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                requested_uri=uri,
                requested_reference_id=reference_id
            )
    
    async def get_kgentities_by_reference_ids(
        self, 
        space_id: str, 
        graph_id: str, 
        reference_ids: List[str], 
        include_entity_graph: bool = False
    ):
        """
        Get multiple KGEntities by reference ID list.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            reference_ids: List of reference IDs
            include_entity_graph: If True, include complete entity graphs
            
        Returns:
            PaginatedGraphObjectResponse if include_entity_graph=False
            MultiEntityGraphResponse if include_entity_graph=True
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, reference_ids=reference_ids)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                id_list=",".join(reference_ids),
                include_entity_graph=include_entity_graph
            )
            
            response = await self._make_request('GET', url, params=params)
            response_data = response.json()
            
            vs = self.vs
            
            if include_entity_graph:
                # Server returns EntitiesGraphResponse with complete_graphs dict
                # Each value is now QuadResultsResponse-shaped
                complete_graphs_dict = response_data.get('complete_graphs', {})
                entity_graphs = []
                
                for entity_uri, graph_data in complete_graphs_dict.items():
                    objects = deserialize_response_to_graphobjects(graph_data, ClientWireFormat.JSON_QUADS, vs)
                    entity_graphs.append(build_entity_graph(entity_uri, objects))
                
                return build_success_response(
                    MultiEntityGraphResponse,
                    graph_list=entity_graphs,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved {len(entity_graphs)} entity graphs",
                    space_id=space_id,
                    graph_id=graph_id,
                    requested_reference_ids=reference_ids,
                    metadata={'total_graphs': len(entity_graphs)}
                )
            else:
                objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS, vs)
                pagination = extract_pagination_from_json_quads(response_data)
                
                return build_success_response(
                    PaginatedGraphObjectResponse,
                    objects=objects,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved {len(objects)} entities",
                    space_id=space_id,
                    graph_id=graph_id,
                    **pagination,
                    metadata={'object_types': count_object_types(objects)}
                )
                
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error getting entities by reference IDs: {e}")
            response_class = MultiEntityGraphResponse if include_entity_graph else PaginatedGraphObjectResponse
            return build_error_response(
                response_class,
                error_code=3,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                requested_reference_ids=reference_ids
            )
    
    async def get_kgentities_by_uris(
        self,
        space_id: str,
        graph_id: str,
        uris: List[str],
        include_entity_graph: bool = False
    ):
        """
        Get multiple KGEntities by URI list.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            uris: List of entity URIs
            include_entity_graph: If True, include complete entity graphs
            
        Returns:
            PaginatedGraphObjectResponse if include_entity_graph=False
            MultiEntityGraphResponse if include_entity_graph=True
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, uris=uris)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                uri_list=",".join(uris),
                include_entity_graph=include_entity_graph
            )
            
            response = await self._make_request('GET', url, params=params)
            response_data = response.json()
            
            vs = self.vs
            
            objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS, vs)
            pagination = extract_pagination_from_json_quads(response_data)
            
            if include_entity_graph:
                entity_graphs_dict = group_objects_by_entity_graph(objects)
                entity_graphs = [build_entity_graph(eu, objs) for eu, objs in entity_graphs_dict.items()]
                return build_success_response(
                    MultiEntityGraphResponse,
                    graph_list=entity_graphs,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved {len(entity_graphs)} entity graphs",
                    space_id=space_id,
                    graph_id=graph_id,
                    metadata={'total_graphs': len(entity_graphs)}
                )
            else:
                return build_success_response(
                    PaginatedGraphObjectResponse,
                    objects=objects,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved {len(objects)} entities",
                    space_id=space_id,
                    graph_id=graph_id,
                    **pagination,
                    metadata={'object_types': count_object_types(objects)}
                )
                
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error getting entities by URIs: {e}")
            response_class = MultiEntityGraphResponse if include_entity_graph else PaginatedGraphObjectResponse
            return build_error_response(
                response_class,
                error_code=3,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )
    
    async def create_kgentities(
        self, 
        space_id: str, 
        graph_id: str, 
        objects: List,
        parent_uri: Optional[str] = None,
        preserve_object_properties: bool = False
    ) -> CreateEntityResponse:
        """
        Create KGEntities from GraphObjects.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            objects: List of GraphObject instances to create
            parent_uri: Optional parent URI for relationships
            preserve_object_properties: Keep the creation/modification
                timestamps carried by `objects` instead of stamping them with
                the current time. Default False, which is what every existing
                caller wants: a client minting a NEW entity should not be
                choosing its creation date.

                Set it when COPYING entities between spaces. Without it the
                server sets `objectCreationTime = now` unconditionally, so an
                archive copy dates every entity to the day it was copied — and
                if the originals are then deleted, the real dates exist
                nowhere. A property the objects do not carry is stamped as
                usual, so turning this on never leaves a timestamp unset.
            
        Returns:
            EntityResponse containing created entities
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, objects=objects)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                operation_mode="create",
                parent_uri=parent_uri,
                # Omitted entirely when False so the request is byte-identical
                # to what this client sent before the parameter existed, and a
                # server that predates it is unaffected.
                preserve_object_properties=(
                    "true" if preserve_object_properties else None),
            )
            
            body, content_type = serialize_graphobjects_for_request(objects, self.wire_format)
            response = await self._make_request('POST', url, params=params, json=body,
                                                headers={'Content-Type': content_type})
            response_data = response.json()
            
            created_count = response_data.get('created_count', 0)
            created_uris = response_data.get('created_uris', [])
            
            return build_success_response(
                CreateEntityResponse,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=response_data.get('message', f"Created {created_count} entities"),
                created_count=created_count,
                created_uris=created_uris
            )
            
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error creating entities: {e}")
            return build_error_response(
                CreateEntityResponse,
                error_code=4,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )
    
    async def update_kgentities(
        self, 
        space_id: str, 
        graph_id: str, 
        objects: List,
        parent_uri: Optional[str] = None
    ) -> UpdateEntityResponse:
        """
        Update KGEntities from GraphObjects.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            objects: List of GraphObject instances to update
            parent_uri: Optional parent URI for relationships
            
        Returns:
            EntityResponse containing updated entities
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, objects=objects)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                operation_mode="update",
                parent_uri=parent_uri
            )
            
            body, content_type = serialize_graphobjects_for_request(objects, self.wire_format)
            # idempotent=True below: replay-safe, see `_make_request`.
            response = await self._make_request('POST', url, params=params, json=body,
                                                headers={'Content-Type': content_type}, idempotent=True)
            response_data = response.json()
            
            # Server returns EntityUpdateResponse with metadata (updated_uri)
            # It doesn't return the actual entity data
            updated_uri = response_data.get('updated_uri')
            
            return build_success_response(
                UpdateEntityResponse,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=response_data.get('message', 'Updated entities'),
                updated_uri=updated_uri
            )
            
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error updating entities: {e}")
            return build_error_response(
                UpdateEntityResponse,
                error_code=5,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )

    async def upsert_kgentities(
        self,
        space_id: str,
        graph_id: str,
        objects: List,
        parent_uri: Optional[str] = None,
        preserve_object_properties: bool = False
    ) -> UpdateEntityResponse:
        """
        Create or replace KGEntities from GraphObjects.

        An entity that exists has its WHOLE entity graph replaced by `objects`,
        atomically and under the entity lock; one that does not is created. Its
        stored creation time is kept either way. Until this method the client
        had no way to send entity upsert (`issues/256` item 6).

        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            objects: List of GraphObject instances: each entity's whole graph
            parent_uri: Optional parent URI for relationships
            preserve_object_properties: As for `create_kgentities`.

        Returns:
            UpdateEntityResponse; `status` is "upserted" on success

        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, objects=objects)

        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"

            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                operation_mode="upsert",
                parent_uri=parent_uri,
                preserve_object_properties=(
                    "true" if preserve_object_properties else None),
            )

            body, content_type = serialize_graphobjects_for_request(objects, self.wire_format)
            # idempotent=True below: replay-safe, see `_make_request`. The server
            # path is a locked delete-then-insert of the named entities' graphs,
            # so a replay that lands writes the same graph again.
            response = await self._make_request('POST', url, params=params, json=body,
                                                headers={'Content-Type': content_type}, idempotent=True)
            response_data = response.json()

            return build_success_response(
                UpdateEntityResponse,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=response_data.get('message', 'Upserted entities'),
                updated_uri=response_data.get('updated_uri')
            )

        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error upserting entities: {e}")
            return build_error_response(
                UpdateEntityResponse,
                error_code=5,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )

    async def update_entity_only(
        self,
        space_id: str,
        graph_id: str,
        objects: List
    ) -> UpdateEntityResponse:
        """
        Update only entity properties without touching frames/slots/edges.
        
        Uses operation_mode=entity_only which scopes the delete to only the
        entity subject's quads, preserving the entire frame graph.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            objects: List containing exactly one KGEntity GraphObject
            
        Returns:
            UpdateEntityResponse with updated_uri on success
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, objects=objects)

        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"

            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                operation_mode="entity_only"
            )

            body, content_type = serialize_graphobjects_for_request(objects, self.wire_format)
            # idempotent=True below: replay-safe, see `_make_request`.
            response = await self._make_request('POST', url, params=params, json=body,
                                                headers={'Content-Type': content_type}, idempotent=True)
            response_data = response.json()

            # Check server-side success flag
            if not response_data.get('success', True):
                return build_error_response(
                    UpdateEntityResponse,
                    error_code=5,
                    error_message=response_data.get('message', 'entity_only update failed'),
                    status_code=response.status_code,
                    space_id=space_id,
                    graph_id=graph_id
                )

            updated_uri = response_data.get('updated_uri')

            return build_success_response(
                UpdateEntityResponse,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=response_data.get('message', 'Updated entity (entity_only)'),
                updated_uri=updated_uri
            )

        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error in update_entity_only: {e}")
            return build_error_response(
                UpdateEntityResponse,
                error_code=5,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )

    async def delete_kgentity(
        self, 
        space_id: str, 
        graph_id: str, 
        uri: str, 
        delete_entity_graph: bool = False,
        if_unmodified_since: Optional[str] = None
    ) -> DeleteResponse:
        """
        Delete a KGEntity by URI with optional complete graph deletion.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            uri: KGEntity URI to delete
            delete_entity_graph: If True, delete entire entity graph. If False,
                delete the entity alone; refused while it has members.
            if_unmodified_since: The entity's `hasObjectModificationDateTime` as
                you read it (`modification_stamp`). If it has moved, nothing is
                deleted and the response `is_conflict`: re-read before retrying.
                One entity per request.
            
        Returns:
            DeleteResponse containing deletion results
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        uri = str(uri)
        validate_required_params(space_id=space_id, graph_id=graph_id, uri=uri)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                uri=uri,
                delete_entity_graph=delete_entity_graph,
                if_unmodified_since=if_unmodified_since
            )
            
            response = await self._make_request('DELETE', url, params=params)
            response_data = response.json()
            
            # The SERVER's count, list and message. Defaulting the count to 1
            # and the list to the requested URI reported a delete that never
            # happened, and "Deleted N items" was the message even for a NO_OP
            # (`issues/256`). `or`, not a `get` default: the server sends null.
            deleted_count = response_data.get('deleted_count') or 0
            deleted_uris = response_data.get('deleted_uris') or []
            
            return build_success_response(
                DeleteResponse,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=(response_data.get('message')
                         or f"Deleted {deleted_count} items"),
                space_id=space_id,
                graph_id=graph_id,
                requested_uris=[uri],
                deleted_count=deleted_count,
                deleted_uris=deleted_uris,
                absent_uris=response_data.get('absent_uris') or [],
                metadata={'delete_entity_graph': delete_entity_graph}
            )
            
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error deleting entity: {e}")
            return build_error_response(
                DeleteResponse,
                error_code=6,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                requested_uris=[uri]
            )
    
    async def delete_kgentities_batch(
        self, 
        space_id: str, 
        graph_id: str, 
        uri_list: Union[List[str], str],
        delete_entity_graph: bool = False,
        if_unmodified_since: Optional[str] = None
    ) -> DeleteResponse:
        """
        Delete multiple KGEntities by URI list.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            uri_list: KGEntity URIs to delete, as a list or a comma-separated
                string (the form `VitalGraphClient.delete_kgentities_batch`
                and the frame batch delete take).
            delete_entity_graph: If True, delete each entity's entire graph.
                The server always accepted this; the client could not send it,
                so a client batch delete was always entity-only (`issues/256`).
            if_unmodified_since: The entity's `hasObjectModificationDateTime` as
                you read it (`modification_stamp`). If it has moved, nothing is
                deleted and the response `is_conflict`: re-read before retrying.
                One entity per request.
            
        Returns:
            DeleteResponse containing deletion results
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        # A STRING IS SPLIT, not iterated. `VitalGraphClient.delete_kgentities_batch`
        # passes a comma-separated string, and iterating one joined it back
        # character by character — "h,t,t,p,:,..." — so the server matched no
        # entity, answered NO_OP (a success), and nothing was deleted.
        if isinstance(uri_list, str):
            uri_list = [u.strip() for u in uri_list.split(",") if u.strip()]
        else:
            uri_list = [str(u) for u in uri_list]
        validate_required_params(space_id=space_id, graph_id=graph_id, uri_list=uri_list)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                uri_list=",".join(uri_list),
                delete_entity_graph=delete_entity_graph,
                if_unmodified_since=if_unmodified_since
            )
            
            response = await self._make_request('DELETE', url, params=params)
            response_data = response.json()
            
            # The server's count, list and message, as in `delete_kgentity`.
            deleted_count = response_data.get('deleted_count') or 0
            deleted_uris = response_data.get('deleted_uris') or []
            
            return build_success_response(
                DeleteResponse,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=(response_data.get('message')
                         or f"Deleted {deleted_count} entities"),
                space_id=space_id,
                graph_id=graph_id,
                requested_uris=uri_list,
                deleted_count=deleted_count,
                deleted_uris=deleted_uris,
                absent_uris=response_data.get('absent_uris') or [],
            )
            
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error deleting entities batch: {e}")
            return build_error_response(
                DeleteResponse,
                error_code=7,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                requested_uris=uri_list
            )
    
    async def get_kgentity_frames(
        self,
        space_id: str,
        graph_id: str,
        entity_uri: str,
        frame_uris: Optional[List[str]] = None,
        parent_frame_uri: Optional[str] = None,
        page_size: int = 10,
        offset: int = 0,
        search: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_order: str = "asc",
        include_slot_counts: bool = False
    ):
        """
        Get frames associated with a KGEntity.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            entity_uri: Entity URI to get frames for
            frame_uris: Specific frame URIs to retrieve (optional)
            parent_frame_uri: Parent frame URI for hierarchical filtering
            page_size: Number of items per page
            offset: Offset for pagination
            search: Optional search term
            sort_by: Optional property URI to order frames by, e.g.
                haley-ai-kg#hasFrameSequence. Must be an allowed sortable
                property or the server returns INVALID_REQUEST.
            sort_order: 'asc' or 'desc'
            include_slot_counts: ask the server for a slot_counts map
                (frame URI -> slot count) covering the returned page, so a
                caller can tell which frames need slot pagination without
                fetching their slots. Frames with zero slots are omitted —
                a missing key means 0.

        Returns:
            FrameResponse if frame_uris is None (list of frames)
            FrameGraphResponse if frame_uris contains one URI (single frame graph)
            MultiFrameGraphResponse if frame_uris contains multiple URIs
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, entity_uri=entity_uri)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities/kgframes"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                entity_uri=entity_uri,
                frame_uris=frame_uris,
                parent_frame_uri=parent_frame_uri,
                page_size=page_size,
                offset=offset,
                search=search,
                sort_by=sort_by,
                sort_order=sort_order,
                include_slot_counts=include_slot_counts
            )
            
            response = await self._make_request('GET', url, params=params)
            response_data = response.json()
            
            vs = self.vs
            
            if frame_uris:
                # Server returns FrameGraphsResponse with frame_graphs dict
                frame_graphs_dict = response_data.get('frame_graphs', {})
                
                if len(frame_uris) == 1:
                    # Single frame graph
                    frame_uri = frame_uris[0]
                    frame_data = frame_graphs_dict.get(frame_uri, {})
                    
                    # Check if it's an error response
                    if isinstance(frame_data, dict) and 'error' in frame_data:
                        # Frame returned an error
                        return build_error_response(
                            FrameGraphResponse,
                            error_code=3,
                            error_message=frame_data.get('message', 'Frame not found'),
                            status_code=404,
                            space_id=space_id,
                            graph_id=graph_id,
                            entity_uri=entity_uri,
                            requested_frame_uri=frame_uri
                        )
                    
                    # Convert Pydantic model to dict if needed
                    if hasattr(frame_data, 'model_dump'):
                        frame_data = frame_data.model_dump(by_alias=True)
                    
                    objects = deserialize_response_to_graphobjects(frame_data, ClientWireFormat.JSON_QUADS, vs)
                    
                    frame_graph = build_frame_graph(frame_uri, objects)
                    
                    return build_success_response(
                        FrameGraphResponse,
                        frame_graph=frame_graph,
                        status_code=response.status_code,
                        status=response_data.get('status'),
                        message=f"Retrieved frame graph with {len(objects)} objects",
                        space_id=space_id,
                        graph_id=graph_id,
                        entity_uri=entity_uri,
                        parent_frame_uri=parent_frame_uri,
                        requested_frame_uri=frame_uri,
                        metadata={'object_types': count_object_types(objects)}
                    )
                else:
                    # Multiple frame graphs - parse each from frame_graphs dict
                    frame_graphs = []
                    
                    for frame_uri in frame_uris:
                        frame_data = frame_graphs_dict.get(frame_uri, {})
                        if frame_data:
                            # Skip error responses
                            if isinstance(frame_data, dict) and 'error' in frame_data:
                                logger.debug(f"Skipping frame {frame_uri} - error: {frame_data.get('error')}")
                                continue
                            
                            # Convert Pydantic model to dict if needed
                            if hasattr(frame_data, 'model_dump'):
                                frame_data = frame_data.model_dump(by_alias=True)
                            
                            objects = deserialize_response_to_graphobjects(frame_data, ClientWireFormat.JSON_QUADS, vs)
                            if objects:  # Only add if we got objects
                                frame_graphs.append(build_frame_graph(frame_uri, objects))
                    
                    return build_success_response(
                        MultiFrameGraphResponse,
                        frame_graph_list=frame_graphs,
                        status_code=response.status_code,
                        status=response_data.get('status'),
                        message=f"Retrieved {len(frame_graphs)} frame graphs",
                        space_id=space_id,
                        graph_id=graph_id,
                        entity_uri=entity_uri,
                        requested_frame_uris=frame_uris,
                        metadata={'total_graphs': len(frame_graphs)}
                    )
            else:
                # Response contains flat list of frames
                objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS, vs)
                
                return build_success_response(
                    FrameResponse,
                    objects=objects,
                    status_code=response.status_code,
                    status=response_data.get('status'),
                    message=f"Retrieved {len(objects)} frames",
                    space_id=space_id,
                    graph_id=graph_id,
                    # Present only when include_slot_counts was requested; the
                    # server omits the key otherwise.
                    slot_counts=response_data.get('slot_counts'),
                    metadata={'object_types': count_object_types(objects)}
                )
                
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error getting frames: {e}")
            if frame_uris:
                response_class = FrameGraphResponse if len(frame_uris) == 1 else MultiFrameGraphResponse
            else:
                response_class = FrameResponse
            return build_error_response(
                response_class,
                error_code=8,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                entity_uri=entity_uri
            )
    
    async def create_entity_frames(
        self,
        space_id: str,
        graph_id: str,
        entity_uri: str,
        objects: List,
        parent_frame_uri: Optional[str] = None,
        operation_mode: str = "create",
        if_unmodified_since: Optional[str] = None,
    ) -> FrameResponse:
        """
        Create frames for a specific entity.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            entity_uri: Entity URI to create frames for
            objects: List of GraphObject instances (frames and slots)
            parent_frame_uri: Optional parent frame URI
            operation_mode: Operation mode (create, update, upsert, replace)
            
        Returns:
            FrameResponse containing created frames
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, entity_uri=entity_uri, objects=objects)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities/kgframes"
            
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                entity_uri=entity_uri,
                parent_frame_uri=parent_frame_uri,
                operation_mode=operation_mode,
                if_unmodified_since=if_unmodified_since,
            )
            
            body, content_type = serialize_graphobjects_for_request(objects, self.wire_format)
            # Replay-safe unless it is a create: see `replay_safe_mode`.
            response = await self._make_request('POST', url, params=params, json=body,
                                                headers={'Content-Type': content_type},
                                                idempotent=replay_safe_mode(operation_mode))
            response_data = response.json()
            
            # Parse created frames from response
            created_objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS)
            
            return build_success_response(
                FrameResponse,
                objects=created_objects,
                status_code=response.status_code,
                status=response_data.get('status'),
                # THE SERVER'S MESSAGE FIRST (`issues/253`). A composed one reads
                # "Created 0 frames" on a refused write and throws the server's
                # explanation away — and that explanation is the only place the
                # reason survives, since `raise_for_error` falls back to it.
                # Every sibling write method already does this; these two did not.
                message=response_data.get(
                    "message", f"Created {len(created_objects)} frames"),
                space_id=space_id,
                graph_id=graph_id,
                metadata={'object_types': count_object_types(created_objects)},
            )
            
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error creating frames: {e}")
            return build_error_response(
                FrameResponse,
                error_code=9,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )
    
    async def update_entity_frames(
        self,
        space_id: str,
        graph_id: str,
        entity_uri: str,
        objects: List,
        parent_frame_uri: Optional[str] = None,
        if_unmodified_since: Optional[str] = None,
    ) -> FrameResponse:
        """
        Update frames for a specific entity.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            entity_uri: Entity URI to update frames for
            objects: List of GraphObject instances (frames and slots)
            parent_frame_uri: Optional parent frame URI
            
        Returns:
            FrameResponse containing updated frames
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, entity_uri=entity_uri, objects=objects)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities/kgframes"
            
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                entity_uri=entity_uri,
                parent_frame_uri=parent_frame_uri,
                operation_mode="update",
                if_unmodified_since=if_unmodified_since,
            )
            
            body, content_type = serialize_graphobjects_for_request(objects, self.wire_format)
            # idempotent=True below: replay-safe, see `_make_request`.
            response = await self._make_request('POST', url, params=params, json=body,
                                                headers={'Content-Type': content_type}, idempotent=True)
            response_data = response.json()
            
            # Check if update actually succeeded (frames_updated > 0)
            frames_updated = response_data.get('frames_updated', 0)
            if frames_updated == 0:
                error_msg = response_data.get('message', 'Frame update failed')
                return build_error_response(
                    FrameResponse,
                    error_code=12,
                    error_message=error_msg,
                    status_code=response.status_code,
                    # CARRY THE SERVER'S VERDICT (`issues/253`). "Nothing was
                    # updated" is the shape of a refusal as much as a failure,
                    # and a refused write arrives here with `status="conflict"`
                    # and zero frames. Dropping the status collapsed the two,
                    # leaving `is_conflict` False on exactly the response that
                    # tells the caller to re-read and merge.
                    status=response_data.get('status'),
                    message=error_msg,
                    space_id=space_id,
                    graph_id=graph_id
                )
            
            # Parse updated frames from response
            updated_objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS)
            
            return build_success_response(
                FrameResponse,
                objects=updated_objects,
                status_code=response.status_code,
                status=response_data.get('status'),
                # THE SERVER'S MESSAGE FIRST (`issues/253`). A composed one reads
                # "Updated 0 frames" on a refused write and throws the server's
                # explanation away — and that explanation is the only place the
                # reason survives, since `raise_for_error` falls back to it.
                # Every sibling write method already does this; these two did not.
                message=response_data.get(
                    "message", f"Updated {len(updated_objects)} frames"),
                space_id=space_id,
                graph_id=graph_id,
                metadata={'object_types': count_object_types(updated_objects)},
            )
            
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error updating frames: {e}")
            return build_error_response(
                FrameResponse,
                error_code=10,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id
            )
    
    async def create_entity_frame_slots(
        self,
        space_id: str,
        graph_id: str,
        entity_uri: str,
        frame_uri: str,
        objects: List,
        operation_mode: str = "create",
        if_unmodified_since: Optional[str] = None,
    ) -> CreateEntityResponse:
        """
        Create, update or upsert slots of one of an entity's frames.

        `POST /kgentities/kgframes/kgslots` (`issues/256`): locked, guarded and
        stamped on the ENTITY, and the frame must be the entity's. Use this, not
        `kgframes.create_frame_slots`, for an entity's frame — the standalone
        route refuses those.

        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            entity_uri: The entity that owns the frame
            frame_uri: The frame whose slots are written
            objects: The slots (an `Edge_hasKGSlot` is added for a new slot)
            operation_mode: create (refuses an existing slot), update (refuses
                a missing one) or upsert
            if_unmodified_since: The ENTITY's `modification_stamp` as read; if it
                has moved nothing is written and the response `is_conflict`.

        Returns:
            CreateEntityResponse; `created_uris` holds the slot URIs written
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id,
                                 entity_uri=entity_uri, frame_uri=frame_uri, objects=objects)
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities/kgframes/kgslots"
            params = build_query_params(
                space_id=space_id, graph_id=graph_id, entity_uri=entity_uri,
                frame_uri=frame_uri, operation_mode=operation_mode,
                if_unmodified_since=if_unmodified_since)
            body, content_type = serialize_graphobjects_for_request(objects, self.wire_format)
            # Replay-safe unless it is a create: see `replay_safe_mode`.
            response = await self._make_request('POST', url, params=params, json=body,
                                                headers={'Content-Type': content_type},
                                                idempotent=replay_safe_mode(operation_mode))
            data = response.json()
            uris = data.get('created_uris') or data.get('updated_uris') or []
            return build_success_response(
                CreateEntityResponse, status_code=response.status_code,
                status=data.get('status'),
                message=data.get('message') or f"Wrote {len(uris)} slots",
                created_count=len(uris), created_uris=uris)
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error writing entity frame slots: {e}")
            return build_error_response(CreateEntityResponse, error_code=3,
                                        error_message=str(e), status_code=http_status_of(e))

    async def delete_entity_frame_slots(
        self,
        space_id: str,
        graph_id: str,
        entity_uri: str,
        frame_uri: str,
        slot_uris: List[str],
        if_unmodified_since: Optional[str] = None,
    ) -> DeleteResponse:
        """
        Delete slots of one of an entity's frames, with their edges.

        `DELETE /kgentities/kgframes/kgslots` (`issues/256`): one transaction
        under the entity lock. A slot already gone is reported in
        `absent_uris` (NO_OP); a slot of another frame refuses the request.

        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            entity_uri: The entity that owns the frame
            frame_uri: The frame to delete slots from
            slot_uris: Slot URIs to delete
            if_unmodified_since: The ENTITY's `modification_stamp` as read.
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id,
                                 entity_uri=entity_uri, frame_uri=frame_uri, slot_uris=slot_uris)
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities/kgframes/kgslots"
            params = build_query_params(
                space_id=space_id, graph_id=graph_id, entity_uri=entity_uri,
                frame_uri=frame_uri, slot_uris=','.join(slot_uris),
                if_unmodified_since=if_unmodified_since)
            response = await self._make_request('DELETE', url, params=params)
            data = response.json()
            deleted_count = data.get('deleted_count') or 0
            return build_success_response(
                DeleteResponse, status_code=response.status_code,
                status=data.get('status'),
                message=data.get('message') or f"Deleted {deleted_count} slots",
                deleted_count=deleted_count,
                deleted_uris=data.get('deleted_uris') or [],
                absent_uris=data.get('absent_uris') or [],
                space_id=space_id, graph_id=graph_id, requested_uris=slot_uris)
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error deleting entity frame slots: {e}")
            return build_error_response(
                DeleteResponse, error_code=5, error_message=str(e),
                status_code=http_status_of(e), space_id=space_id, graph_id=graph_id,
                requested_uris=slot_uris)

    async def delete_entity_frames(
        self,
        space_id: str,
        graph_id: str,
        entity_uri: str,
        frame_uris: List[str],
        parent_frame_uri: Optional[str] = None,
        recursive: bool = False,
        if_unmodified_since: Optional[str] = None
    ) -> DeleteResponse:
        """
        Delete specific frames from an entity.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            entity_uri: Entity URI to delete frames from
            frame_uris: List of frame URIs to delete
            parent_frame_uri: Optional parent frame URI for validation
            recursive: If True, recursively delete all descendant frames.
                       If False (default), fail if any frame has children.
            if_unmodified_since: The ENTITY's `hasObjectModificationDateTime` as
                you read it (`modification_stamp`). If it has moved, nothing is
                deleted and the response `is_conflict`. A delete advances it.
            
        Returns:
            DeleteResponse containing deletion results
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, entity_uri=entity_uri, frame_uris=frame_uris)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities/kgframes"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id,
                entity_uri=entity_uri,
                frame_uris=','.join(frame_uris),
                parent_frame_uri=parent_frame_uri,
                recursive=recursive,
                if_unmodified_since=if_unmodified_since
            )
            
            response = await self._make_request('DELETE', url, params=params)
            response_data = response.json()
            
            # Check if response indicates failure (success=false)
            if response_data.get('success') is False:
                error_msg = response_data.get('message') or 'Delete operation failed'
                error_code = response_data.get('error_code', 11)
                return build_error_response(
                    DeleteResponse,
                    error_code=error_code,
                    error_message=error_msg,
                    status_code=response.status_code,
                    # CARRY THE SERVER'S VERDICT (`issues/253`). A refused
                    # conditional write arrives here as `success=false` with
                    # `status="conflict"`; dropping the status collapses it into
                    # an ordinary failure, so `is_conflict` is False on exactly
                    # the response that tells the caller to re-read and merge.
                    status=response_data.get('status'),
                    space_id=space_id,
                    graph_id=graph_id,
                    requested_uris=frame_uris
                )
            
            # The server's count, list and message, as in `delete_kgentity`.
            deleted_count = response_data.get('deleted_count') or 0
            deleted_uris = response_data.get('deleted_uris') or []
            
            return build_success_response(
                DeleteResponse,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=(response_data.get('message')
                         or f"Deleted {deleted_count} frames"),
                space_id=space_id,
                graph_id=graph_id,
                requested_uris=frame_uris,
                deleted_count=deleted_count,
                deleted_uris=deleted_uris,
                absent_uris=response_data.get('absent_uris') or [],
                metadata={'entity_uri': entity_uri},
            )
            
        except VitalGraphClientError as e:
            logger.error(f"Error deleting frames: {e}")
            return build_error_response(
                DeleteResponse,
                error_code=11,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                requested_uris=frame_uris
            )
        except Exception as e:
            logger.error(f"Error deleting frames: {e}")
            return build_error_response(
                DeleteResponse,
                error_code=11,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                requested_uris=frame_uris
            )
    
    async def query_entities(
        self,
        space_id: str,
        graph_id: str,
        query_criteria: Dict[str, Any]
    ) -> QueryResponse:
        """
        Query KGEntities using criteria-based search.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            query_criteria: Query criteria dictionary
            
        Returns:
            QueryResponse containing matching entities
            
        Raises:
            VitalGraphClientError: If request fails
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id, query_criteria=query_criteria)
        
        try:
            url = f"{self._get_server_url()}/api/graphs/kgentities/query"
            params = build_query_params(
                space_id=space_id,
                graph_id=graph_id
            )
            
            # Read-only query expressed as a POST — safe to replay.
            response = await self._make_request('POST', url, params=params, json=query_criteria, idempotent=True)
            response_data = response.json()
            
            # Server returns QuadResponse-shaped JSON with results field
            objects = deserialize_response_to_graphobjects(response_data, ClientWireFormat.JSON_QUADS)
            
            query_info = {
                'execution_time': response_data.get('execution_time'),
                'total_results': response_data.get('total_count', len(objects))
            }
            
            return build_success_response(
                QueryResponse,
                objects=objects,
                status_code=response.status_code,
                status=response_data.get('status'),
                message=f"Query returned {len(objects)} results",
                space_id=space_id,
                graph_id=graph_id,
                query_criteria=query_criteria,
                query_info=query_info,
                metadata={'object_types': count_object_types(objects)}
            )
            
        except VitalGraphClientError:
            raise
        except Exception as e:
            logger.error(f"Error querying entities: {e}")
            return build_error_response(
                QueryResponse,
                error_code=12,
                error_message=str(e),
                status_code=http_status_of(e),
                space_id=space_id,
                graph_id=graph_id,
                query_criteria=query_criteria
            )
    
    async def count_kgentities(
        self,
        space_id: str,
        graph_id: str,
        entity_type_uri: Optional[str] = None,
        search: Optional[str] = None,
        sort_by: Optional[str] = None,
        status: Optional[str] = None,
        exclude_status: Optional[str] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        modified_after: Optional[str] = None,
        modified_before: Optional[str] = None,
    ) -> int:
        """
        Return count of entities matching the given filters.
        
        Returns:
            Integer count of matching entities.
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id)
        
        url = f"{self._get_server_url()}/api/graphs/kgentities/count"
        params = build_query_params(
            space_id=space_id,
            graph_id=graph_id,
            entity_type_uri=entity_type_uri,
            search=search,
            sort_by=sort_by,
            status=status,
            exclude_status=exclude_status,
            created_after=created_after,
            created_before=created_before,
            modified_after=modified_after,
            modified_before=modified_before,
        )
        response = await self._make_request('GET', url, params=params)
        data = response.json()
        # A FAILED COUNT IS NOT ZERO (`issues/228`). The server used to answer a
        # cancelled count with HTTP 500, which `_make_request` raised; it now
        # answers HTTP 200 with `status=query_failed` and `count: 0`, so reading
        # only `count` would turn a failure into a confident zero. Raise, as the
        # 500 did, so callers of this int-returning method see no change.
        if data.get("success") is False:
            raise VitalGraphClientError(
                f"Entity count failed ({data.get('status')}): {data.get('message')}")
        return data.get("count", 0)
    
    async def batch_count_kgentities(
        self,
        space_id: str,
        graph_id: str,
        count_requests: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """
        Return counts for multiple filter combinations in a single call.
        
        Args:
            space_id: Space identifier
            graph_id: Graph identifier
            count_requests: List of dicts, each with 'label' and optional filter keys
                (entity_type_uri, search, sort_by, status, exclude_status,
                 created_after, created_before, modified_after, modified_before)
        
        Returns:
            List of {'label': str, 'count': int, 'error': str | None} dicts. A
            label whose count could not be computed has `error` set and its
            `count` is NOT a zero result (`issues/228`); some labels may succeed
            while others fail (server status `partial`).

        Raises:
            VitalGraphClientError: if every count failed (`query_failed`).
        """
        self._check_connection()
        validate_required_params(space_id=space_id, graph_id=graph_id)
        
        url = f"{self._get_server_url()}/api/graphs/kgentities/counts"
        body = {
            "space_id": space_id,
            "graph_id": graph_id,
            "count_requests": count_requests,
        }
        # Read-only count aggregation expressed as a POST — safe to replay.
        response = await self._make_request('POST', url, json=body, idempotent=True)
        data = response.json()
        if data.get("status") == "query_failed":
            raise VitalGraphClientError(f"Every entity count failed: {data.get('message')}")
        return data.get("counts", [])
