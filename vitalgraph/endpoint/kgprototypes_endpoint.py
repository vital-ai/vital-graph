"""KG prototype read API (`/kgprototypes`).

Plan: planning/planning_visualization/prototype_kg_types_plan.md §3. Follows the
`/kgtypes` conventions: `space_id` defaults to `sp_kg_types` and `graph_id` to
that space's types graph; in a shared space `graph_id` names the account's
types graph. Reads need read access to the space. Every domain outcome is HTTP
200 with the status in the body; a failed query is QUERY_FAILED, not EMPTY.

    GET /kgprototypes/entity   uri | uri_list | entity_type_uri ; include_documentation
    GET /kgprototypes/frame    uri | uri_list | frame_type_uri  ; include_documentation
    GET /kgprototypes          kind=entity|frame, page_size, offset
    GET /kgprototypes/search   q, kind=frame|entity, mode=hybrid|fts|vector, limit, include_prototypes
    POST /kgprototypes/entity  body: JSON quads of one entity prototype, its frame edges,
                               optionally its frame prototypes with their slots
    POST /kgprototypes/frame   body: JSON quads of one frame prototype, its slot edges and slots
    DELETE /kgprototypes/entity  uri  (the entity prototype and its frame edges; never frame prototypes)
    DELETE /kgprototypes/frame   uri, force

Writes need write access, and admin for a protected space (`sp_kg_types`).
"""

import asyncio
import logging
from typing import Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from ..auth.role_dependencies import require_space_read, require_space_write, require_system_space_write
from ..kg_impl.kg_backend_utils import create_backend_adapter
from ..kg_impl.kgprototypes_read_impl import KGPrototypesReadImpl
from ..model.kgprototypes_model import (KGPrototypesResponse, KGPrototypeWriteResponse,
                                        KGPrototypeSearchResponse, KGPrototypeSearchHit)
from ..model.quad_model import QuadRequest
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
        from ..kg_impl.kgprototypes_write_impl import KGPrototypesWriteImpl
        self.writer = KGPrototypesWriteImpl(space_manager)
        self.router = APIRouter()
        self._setup_routes()

    @staticmethod
    def _graph(space_id: str, graph_id: Optional[str]) -> str:
        if graph_id:
            return graph_id
        from .kgtypes_endpoint import KGTypesEndpoint
        return KGTypesEndpoint._types_graph(space_id)

    async def _global_types_backend(self):
        """The `sp_kg_types` backend, for types a prototype references but its
        graph does not hold. No access check: the global types are shared
        definitions, resolved for anyone who can read the prototype."""
        from vitalgraph.constants import SP_KG_TYPES
        return await self._backend(SP_KG_TYPES)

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
            include_results: bool = Query(True, description="Also return the stored objects as JSON quads "
                                                    "(`results`; an editor needs them). False: views only, "
                                                    "a much smaller response"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_space_read(current_user, space_id)
            return await self._get("entity", space_id, graph_id, uri, uri_list, entity_type_uri,
                                   include_documentation, include_results)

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
            include_results: bool = Query(True, description="Also return the stored objects as JSON quads "
                                                    "(`results`; an editor needs them). False: views only, "
                                                    "a much smaller response"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_space_read(current_user, space_id)
            return await self._get("frame", space_id, graph_id, uri, uri_list, frame_type_uri,
                                   include_documentation, include_results)

        @self.router.get("/kgprototypes", response_model=KGPrototypesResponse,
                         tags=["KG Prototypes"], summary="List prototypes",
                         description="A page of entity or frame prototypes in a graph, each complete.")
        async def list_prototypes(
            space_id: str = Query("sp_kg_types", description="Space ID (defaults to the KG Types space)"),
            graph_id: Optional[str] = Query(None, description="Graph (defaults to the space's types graph)"),
            kind: str = Query("entity", description="'entity' or 'frame'"),
            page_size: int = Query(20, ge=1, le=100),
            offset: int = Query(0, ge=0),
            include_results: bool = Query(True, description="Also return the stored objects as JSON quads "
                                                    "(`results`; an editor needs them). False: views only, "
                                                    "a much smaller response"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_space_read(current_user, space_id)
            return await self._list(space_id, graph_id, kind, page_size, offset, include_results)

        @self.router.get("/kgprototypes/search", response_model=KGPrototypeSearchResponse,
                         tags=["KG Prototypes"], summary="Search prototypes by their type",
                         description="Prototypes whose frame or entity type matches the text (the space's "
                                     "type search over type names and descriptions), best first.")
        async def search_prototypes(
            q: str = Query(..., min_length=1, description="Search text"),
            space_id: str = Query("sp_kg_types"),
            graph_id: Optional[str] = Query(None),
            kind: str = Query("frame", description="'frame' or 'entity'"),
            mode: str = Query("hybrid", description="'hybrid', 'fts' or 'vector'"),
            limit: int = Query(10, ge=1, le=100),
            include_prototypes: bool = Query(False, description="Also return the hits' complete views"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_space_read(current_user, space_id)
            return await self._search(space_id, graph_id, kind, q, mode, limit, include_prototypes)

        @self.router.post("/kgprototypes/entity", response_model=KGPrototypeWriteResponse,
                          tags=["KG Prototypes"], summary="Upsert an entity prototype",
                          description="Replace one entity prototype and its frame edges (and any frame "
                                      "prototypes included, with their slots) in one transaction; only the "
                                      "difference is written. Types are never written here.")
        async def upsert_entity_prototype(
            space_id: str = Query("sp_kg_types"),
            graph_id: Optional[str] = Query(None),
            body: QuadRequest = Body(..., description="The prototype objects as JSON quads"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_system_space_write(current_user, space_id)
            require_space_write(current_user, space_id)
            return await self._upsert("entity", space_id, graph_id, body.quads)

        @self.router.post("/kgprototypes/frame", response_model=KGPrototypeWriteResponse,
                          tags=["KG Prototypes"], summary="Upsert a frame prototype",
                          description="Replace one frame prototype, its slot edges and slot prototypes in "
                                      "one transaction; only the difference is written.")
        async def upsert_frame_prototype(
            space_id: str = Query("sp_kg_types"),
            graph_id: Optional[str] = Query(None),
            body: QuadRequest = Body(..., description="The prototype objects as JSON quads"),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_system_space_write(current_user, space_id)
            require_space_write(current_user, space_id)
            return await self._upsert("frame", space_id, graph_id, body.quads)

        @self.router.delete("/kgprototypes/entity", response_model=KGPrototypeWriteResponse,
                            tags=["KG Prototypes"], summary="Delete an entity prototype",
                            description="Delete an entity prototype and its frame edges. Frame prototypes "
                                        "are never deleted with it (they are shared; delete them through "
                                        "/kgprototypes/frame).")
        async def delete_entity_prototype(
            uri: str = Query(...),
            space_id: str = Query("sp_kg_types"),
            graph_id: Optional[str] = Query(None),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_system_space_write(current_user, space_id)
            require_space_write(current_user, space_id)
            return await self._delete("entity", space_id, graph_id, uri)

        @self.router.delete("/kgprototypes/frame", response_model=KGPrototypeWriteResponse,
                            tags=["KG Prototypes"], summary="Delete a frame prototype",
                            description="Delete a frame prototype with its slot edges and slot prototypes; "
                                        "refused while entity prototypes use it, unless force (which unlinks them).")
        async def delete_frame_prototype(
            uri: str = Query(...),
            space_id: str = Query("sp_kg_types"),
            graph_id: Optional[str] = Query(None),
            force: bool = Query(False),
            current_user: Dict = Depends(self.auth_dependency),
        ):
            require_system_space_write(current_user, space_id)
            require_space_write(current_user, space_id)
            return await self._delete("frame", space_id, graph_id, uri, force=force)

    @staticmethod
    def _invalid_inside(e: BaseException):
        """The PrototypeRequestInvalid on `e`'s chain (raised under the lock and
        re-wrapped by the transaction helper), if any."""
        from ..kg_impl.kgprototypes_write_impl import PrototypeRequestInvalid
        seen = set()
        while e is not None and id(e) not in seen:
            seen.add(id(e))
            if isinstance(e, PrototypeRequestInvalid):
                return e
            e = e.__cause__ or e.__context__
        return None

    async def _upsert(self, kind, space_id, graph_id, quads):
        from ..kg_impl.kgprototypes_read_impl import index_by_subject
        from ..utils.quad_format_utils import quad_list_to_graphobjects
        from ..utils.data_format_utils import batch_graphobjects_to_quads
        graph_id = self._graph(space_id, graph_id)
        base = dict(kind=kind, space_id=space_id, graph_id=graph_id)
        objs = await asyncio.to_thread(quad_list_to_graphobjects, quads) if quads else []
        if not objs:
            return KGPrototypeWriteResponse(status=OperationStatus.INVALID_REQUEST,
                                            message="No objects in the request", **base)
        # The quad form /objects writes, so stored and requested quads compare equal.
        payload = index_by_subject([q[:3] for q in await batch_graphobjects_to_quads(objs, graph_id)])
        backend = await self._backend(space_id)
        if backend is None:
            return KGPrototypeWriteResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"Space {space_id} not found", **base)
        try:
            plan = await self.writer.upsert(backend, space_id, graph_id, kind, payload)
        except Exception as e:
            invalid = self._invalid_inside(e)
            if invalid is not None:
                return KGPrototypeWriteResponse(status=OperationStatus.INVALID_REQUEST, errors=invalid.errors,
                                                message=f"{len(invalid.errors)} problem(s); nothing written",
                                                **base)
            from .objects_endpoint import _lock_timeout_in, _LOCK_TIMEOUT_MESSAGE
            if _lock_timeout_in(e):
                return KGPrototypeWriteResponse(status=OperationStatus.STORE_FAILED,
                                                message=_LOCK_TIMEOUT_MESSAGE, **base)
            self.logger.error("kgprototypes %s upsert failed: %s", kind, e)
            raise HTTPException(status_code=500, detail=f"Error writing prototype: {e}")
        root = plan.roots[0] if plan.roots else None
        if not plan.changed:
            status = OperationStatus.NO_OP
        elif root in plan.created_roots:
            status = OperationStatus.CREATED
        else:
            status = OperationStatus.UPDATED
        return KGPrototypeWriteResponse(status=status, roots=plan.roots, created_roots=plan.created_roots,
                                        added_count=len(plan.add), removed_count=len(plan.remove), **base)

    async def _delete(self, kind, space_id, graph_id, uri, force=False):
        graph_id = self._graph(space_id, graph_id)
        base = dict(kind=kind, space_id=space_id, graph_id=graph_id, roots=[uri])
        backend = await self._backend(space_id)
        if backend is None:
            return KGPrototypeWriteResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"Space {space_id} not found", **base)
        try:
            r = await self.writer.delete(backend, space_id, graph_id, kind, uri, force=force)
        except Exception as e:
            from .objects_endpoint import _lock_timeout_in, _LOCK_TIMEOUT_MESSAGE
            if _lock_timeout_in(e):
                return KGPrototypeWriteResponse(status=OperationStatus.STORE_FAILED,
                                                message=_LOCK_TIMEOUT_MESSAGE, **base)
            self.logger.error("kgprototypes %s delete failed: %s", kind, e)
            raise HTTPException(status_code=500, detail=f"Error deleting prototype: {e}")
        if r["status"] == "not_found":
            return KGPrototypeWriteResponse(status=OperationStatus.NOT_FOUND,
                                            message=f"No {kind} prototype {uri} in {graph_id}", **base)
        if r["status"] == "refused":
            return KGPrototypeWriteResponse(
                status=OperationStatus.INVALID_REQUEST, referenced_by=r["referenced_by"],
                message=f"Frame prototype {uri} is used by {len(r['referenced_by'])} entity prototype(s); "
                        f"pass force=true to unlink them and delete it", **base)
        return KGPrototypeWriteResponse(status=OperationStatus.DELETED, deleted_uris=r["deleted"],
                                        referenced_by=r["referenced_by"], **base)

    async def _search(self, space_id, graph_id, kind, q, mode, limit, include_prototypes):
        from ..kg_impl.kgprototypes_read_impl import SEARCH_FUNCS
        graph_id = self._graph(space_id, graph_id)
        base = dict(kind=kind, space_id=space_id, graph_id=graph_id, query=q, mode=mode)
        if kind not in ("entity", "frame") or mode not in SEARCH_FUNCS:
            return KGPrototypeSearchResponse(status=OperationStatus.INVALID_REQUEST,
                                             message="kind must be entity|frame; mode hybrid|fts|vector", **base)
        from ..model.kgentities_model import validate_search_text
        err = validate_search_text(q)
        if err:
            return KGPrototypeSearchResponse(status=OperationStatus.INVALID_REQUEST, message=err, **base)
        backend = await self._backend(space_id)
        if backend is None:
            return KGPrototypeSearchResponse(status=OperationStatus.NOT_FOUND,
                                             message=f"Space {space_id} not found", **base)
        try:
            hits, used = await self.reader.search(backend, space_id, graph_id, kind, q, mode, limit)
            note = {}
            if used != mode:
                base["mode"] = used
                note["message"] = (f"Space {space_id} has no KG type search index; "
                                   "matched type names instead")
            views = []
            if include_prototypes and hits:
                views, _ = await self.reader.fetch(backend, space_id, graph_id, kind,
                                                   [h["prototype_uri"] for h in hits],
                                                   global_backend=self._global_types_backend)
            return KGPrototypeSearchResponse(
                status=OperationStatus.FOUND if hits else OperationStatus.EMPTY,
                hits=[KGPrototypeSearchHit(**h) for h in hits], prototypes=views, **note, **base)
        except SparqlQueryFailed as e:
            self.logger.error("kgprototypes search failed on %s: %s", space_id, e)
            return KGPrototypeSearchResponse(status=OperationStatus.QUERY_FAILED,
                                             message=f"Query failed: {e.error or e}", **base)
        except Exception as e:
            self.logger.error("kgprototypes search failed: %s", e)
            raise HTTPException(status_code=500, detail=f"Error searching prototypes: {e}")

    async def _views_response(self, kind, space_id, graph_id, views, triples, requested,
                              **extra) -> KGPrototypesResponse:
        # The stored triples as JSON quads, encoded directly: no VitalSigns
        # object round trip (which cost ~150 ms for a page of 20 frame
        # prototypes at FrameNet scale), and exactly what is stored.
        from ..model.quad_model import Quad
        from ..utils.quad_format_utils import rdflib_term_to_nquads as enc
        g = f"<{graph_id}>"
        quads = [Quad(s=enc(s), p=enc(p), o=enc(o), g=g) for s, p, o in triples]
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

    async def _get(self, kind, space_id, graph_id, uri, uri_list, type_uri, include_documentation,
                   include_results=True):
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
                                                     include_documentation=include_documentation,
                                                     global_backend=self._global_types_backend)
            resp = await self._views_response(kind, space_id, graph_id, views,
                                              triples if include_results else [],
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

    async def _list(self, space_id, graph_id, kind, page_size, offset, include_results=True):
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
            views, triples = await self.reader.fetch(backend, space_id, graph_id, kind, uris,
                                                     global_backend=self._global_types_backend)
            return await self._views_response(
                kind, space_id, graph_id, views, triples if include_results else [], [],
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
