"""KG prototype read API (`/kgprototypes`).

Plan: planning/planning_visualization/prototype_kg_types_plan.md §3. Follows the
`/kgtypes` conventions: `space_id` defaults to `sp_kg_types` and `graph_id` to
that space's types graph; in a shared space `graph_id` names the account's
types graph. Reads need read access to the space. Every domain outcome is HTTP
200 with the status in the body; a failed query is QUERY_FAILED, not EMPTY.

    GET /kgprototypes/entity   uri | uri_list | entity_type_uri ; include_documentation
    GET /kgprototypes/frame    uri | uri_list | frame_type_uri  ; include_documentation
    GET /kgprototypes          kind=entity|frame, page_size, offset
"""

import asyncio
import logging
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth.role_dependencies import require_space_read
from ..kg_impl.kg_backend_utils import create_backend_adapter
from ..kg_impl.kgprototypes_read_impl import KGPrototypesReadImpl
from ..model.kgprototypes_model import KGPrototypesResponse
from ..model.result_status import OperationStatus
from ..utils.db_retry import SparqlQueryFailed

MAX_URIS = 100


def _split(uri_list: Optional[str]) -> List[str]:
    return [u.strip() for u in (uri_list or "").split(",") if u.strip()]


class KGPrototypesEndpoint:
    def __init__(self, space_manager, auth_dependency):
        self.space_manager = space_manager
        self.auth_dependency = auth_dependency
        self.logger = logging.getLogger(f"{__name__}.KGPrototypesEndpoint")
        self.reader = KGPrototypesReadImpl()
        self.router = APIRouter()
        self._setup_routes()

    @staticmethod
    def _graph(space_id: str, graph_id: Optional[str]) -> str:
        if graph_id:
            return graph_id
        from .kgtypes_endpoint import KGTypesEndpoint
        return KGTypesEndpoint._types_graph(space_id)

    async def _backend(self, space_id: str):
        record = await self.space_manager.get_space_or_load(space_id)
        if not record:
            return None
        backend = record.space_impl.get_db_space_impl()
        return create_backend_adapter(backend) if backend else None

    def _setup_routes(self):
        @self.router.get("/kgprototypes/entity", response_model=KGPrototypesResponse,
                         tags=["KG Prototypes"], summary="Get entity prototypes",
                         description="Entity prototypes with their frame and slot prototypes, ordered, "
                                     "by URI, URI list, or entity type URI.")
        async def get_entity_prototypes(
            space_id: str = Query("sp_kg_types", description="Space ID (defaults to the KG Types space)"),
            graph_id: Optional[str] = Query(None, description="Graph (defaults to the space's types graph)"),
            uri: Optional[str] = Query(None, description="Entity prototype URI"),
            uri_list: Optional[str] = Query(None, description="Comma-separated entity prototype URIs"),
            entity_type_uri: Optional[str] = Query(None, description="Entity type URI: its prototype(s)"),
            include_documentation: bool = Query(False, description="Add the entity type's guide text"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_space_read(current_user, space_id)
            return await self._get("entity", space_id, graph_id, uri, uri_list, entity_type_uri,
                                   include_documentation)

        @self.router.get("/kgprototypes/frame", response_model=KGPrototypesResponse,
                         tags=["KG Prototypes"], summary="Get frame prototypes",
                         description="Frame prototypes with their slot prototypes, ordered, "
                                     "by URI, URI list, or frame type URI.")
        async def get_frame_prototypes(
            space_id: str = Query("sp_kg_types", description="Space ID (defaults to the KG Types space)"),
            graph_id: Optional[str] = Query(None, description="Graph (defaults to the space's types graph)"),
            uri: Optional[str] = Query(None, description="Frame prototype URI"),
            uri_list: Optional[str] = Query(None, description="Comma-separated frame prototype URIs"),
            frame_type_uri: Optional[str] = Query(None, description="Frame type URI: its prototype(s)"),
            include_documentation: bool = Query(False, description="Add the frame type's guide text"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_space_read(current_user, space_id)
            return await self._get("frame", space_id, graph_id, uri, uri_list, frame_type_uri,
                                   include_documentation)

        @self.router.get("/kgprototypes", response_model=KGPrototypesResponse,
                         tags=["KG Prototypes"], summary="List prototypes",
                         description="A page of entity or frame prototypes in a graph, each complete.")
        async def list_prototypes(
            space_id: str = Query("sp_kg_types", description="Space ID (defaults to the KG Types space)"),
            graph_id: Optional[str] = Query(None, description="Graph (defaults to the space's types graph)"),
            kind: str = Query("entity", description="'entity' or 'frame'"),
            page_size: int = Query(20, ge=1, le=100),
            offset: int = Query(0, ge=0),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_space_read(current_user, space_id)
            return await self._list(space_id, graph_id, kind, page_size, offset)

    async def _views_response(self, kind, space_id, graph_id, views, triples, requested,
                              **extra) -> KGPrototypesResponse:
        from vital_ai_vitalsigns.model.GraphObject import GraphObject
        from ..utils.quad_format_utils import graphobjects_to_quad_list
        objs = (await asyncio.to_thread(GraphObject.from_triples_list, triples)) if triples else []
        quads = await asyncio.to_thread(graphobjects_to_quad_list, objs, graph_id) if objs else []
        found = {v.get("entity_prototype_uri") or v.get("frame_prototype_uri") for v in views}
        missing = [u for u in requested if u not in found]
        if views:
            status = OperationStatus.FOUND
        else:
            status = OperationStatus.NOT_FOUND if requested and not extra else OperationStatus.EMPTY
        return KGPrototypesResponse(
            status=status, kind=kind, space_id=space_id, graph_id=graph_id,
            prototypes=views, missing_uris=missing, results=quads,
            total_count=extra.pop("total_count", len(views)), **extra)

    async def _get(self, kind, space_id, graph_id, uri, uri_list, type_uri, include_documentation):
        graph_id = self._graph(space_id, graph_id)
        chosen = [x for x in (uri, uri_list, type_uri) if x]
        if len(chosen) != 1:
            return KGPrototypesResponse(
                status=OperationStatus.INVALID_REQUEST, kind=kind, space_id=space_id, graph_id=graph_id,
                message=f"Give exactly one of uri, uri_list, {kind}_type_uri")
        uris = [uri] if uri else _split(uri_list)
        if len(uris) > MAX_URIS or (type_uri and len(_split(type_uri)) > MAX_URIS):
            return KGPrototypesResponse(
                status=OperationStatus.INVALID_REQUEST, kind=kind, space_id=space_id, graph_id=graph_id,
                message=f"At most {MAX_URIS} URIs per request")
        backend = await self._backend(space_id)
        if backend is None:
            return KGPrototypesResponse(status=OperationStatus.NOT_FOUND, kind=kind, space_id=space_id,
                                        graph_id=graph_id, message=f"Space {space_id} not found")
        try:
            if type_uri:
                uris = await self.reader.resolve_by_type(backend, space_id, graph_id, kind, _split(type_uri))
            views, triples = await self.reader.fetch(backend, space_id, graph_id, kind, uris,
                                                     include_documentation=include_documentation)
            resp = await self._views_response(kind, space_id, graph_id, views, triples,
                                              [] if type_uri else uris)
            if type_uri and not views:
                resp.status = OperationStatus.NOT_FOUND
                resp.message = f"No {kind} prototype for {type_uri} in {graph_id}"
            return resp
        except SparqlQueryFailed as e:
            self.logger.error("kgprototypes %s query failed on %s: %s", kind, space_id, e)
            return KGPrototypesResponse(status=OperationStatus.QUERY_FAILED, kind=kind, space_id=space_id,
                                        graph_id=graph_id, message=f"Query failed: {e.error or e}")
        except Exception as e:
            self.logger.error("kgprototypes %s get failed: %s", kind, e)
            raise HTTPException(status_code=500, detail=f"Error reading prototypes: {e}")

    async def _list(self, space_id, graph_id, kind, page_size, offset):
        graph_id = self._graph(space_id, graph_id)
        if kind not in ("entity", "frame"):
            return KGPrototypesResponse(status=OperationStatus.INVALID_REQUEST, kind=kind,
                                        space_id=space_id, graph_id=graph_id,
                                        message="kind must be 'entity' or 'frame'")
        backend = await self._backend(space_id)
        if backend is None:
            return KGPrototypesResponse(status=OperationStatus.NOT_FOUND, kind=kind, space_id=space_id,
                                        graph_id=graph_id, message=f"Space {space_id} not found")
        try:
            uris, total = await self.reader.list(backend, space_id, graph_id, kind, page_size, offset)
            views, triples = await self.reader.fetch(backend, space_id, graph_id, kind, uris)
            return await self._views_response(
                kind, space_id, graph_id, views, triples, [],
                total_count=total, page_size=page_size, offset=offset,
                has_more=offset + len(uris) < total)
        except SparqlQueryFailed as e:
            self.logger.error("kgprototypes list failed on %s: %s", space_id, e)
            return KGPrototypesResponse(status=OperationStatus.QUERY_FAILED, kind=kind, space_id=space_id,
                                        graph_id=graph_id, message=f"Query failed: {e.error or e}")
        except Exception as e:
            self.logger.error("kgprototypes list failed: %s", e)
            raise HTTPException(status_code=500, detail=f"Error listing prototypes: {e}")


def create_kgprototypes_router(space_manager, auth_dependency) -> APIRouter:
    return KGPrototypesEndpoint(space_manager, auth_dependency).router
