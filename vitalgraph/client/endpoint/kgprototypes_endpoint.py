"""Client for the KG prototype read API (`/api/graphs/kgprototypes`).

Each call returns the server's `KGPrototypesResponse`: `prototypes` is the
ordered view (frames by list index, slots by sequence, cardinality defaults
applied, arity computed), `results` the objects as JSON quads. Use
`graph_objects(response)` to get them as VitalSigns objects.

Writes take the prototype as VitalSigns objects and return a
`KGPrototypeWriteResponse` (CREATED / UPDATED / NO_OP / INVALID_REQUEST with
`errors`; delete: DELETED / NOT_FOUND / INVALID_REQUEST with `referenced_by`).
"""
from typing import List, Optional

from .base_endpoint import BaseEndpoint
from ..utils.client_utils import validate_required_params
from ...model.kgprototypes_model import (KGPrototypesResponse, KGPrototypeWriteResponse,
                                         KGPrototypeSearchResponse)


class KGPrototypesEndpoint(BaseEndpoint):

    def _url(self, path: str = "") -> str:
        return f"{self._get_server_url().rstrip('/')}/api/graphs/kgprototypes{path}"

    @staticmethod
    def _params(space_id, graph_id, uri, uri_list, type_key, type_uri, include_documentation,
                include_results=True):
        params = {"space_id": space_id}
        if graph_id:
            params["graph_id"] = graph_id
        if uri:
            params["uri"] = uri
        if uri_list:
            params["uri_list"] = ",".join(uri_list)
        if type_uri:
            params[type_key] = type_uri
        if include_documentation:
            params["include_documentation"] = "true"
        if not include_results:
            params["include_results"] = "false"
        return params

    async def get_entity_prototypes(self, space_id: str = "sp_kg_types", *,
                                    uri: Optional[str] = None,
                                    uri_list: Optional[List[str]] = None,
                                    entity_type_uri: Optional[str] = None,
                                    graph_id: Optional[str] = None,
                                    include_documentation: bool = False,
                                    include_results: bool = True) -> KGPrototypesResponse:
        """Entity prototypes, complete and ordered. Give exactly one of
        `uri`, `uri_list`, `entity_type_uri`."""
        self._check_connection()
        validate_required_params(space_id=space_id)
        return await self._make_typed_request(
            "GET", self._url("/entity"), KGPrototypesResponse,
            params=self._params(space_id, graph_id, uri, uri_list, "entity_type_uri",
                                entity_type_uri, include_documentation, include_results),
            idempotent=True)

    async def get_frame_prototypes(self, space_id: str = "sp_kg_types", *,
                                   uri: Optional[str] = None,
                                   uri_list: Optional[List[str]] = None,
                                   frame_type_uri: Optional[str] = None,
                                   graph_id: Optional[str] = None,
                                   include_documentation: bool = False,
                                   include_results: bool = True) -> KGPrototypesResponse:
        """Frame prototypes with their slots, ordered. Give exactly one of
        `uri`, `uri_list`, `frame_type_uri`."""
        self._check_connection()
        validate_required_params(space_id=space_id)
        return await self._make_typed_request(
            "GET", self._url("/frame"), KGPrototypesResponse,
            params=self._params(space_id, graph_id, uri, uri_list, "frame_type_uri",
                                frame_type_uri, include_documentation, include_results),
            idempotent=True)

    async def list_prototypes(self, space_id: str = "sp_kg_types", *, kind: str = "entity",
                              graph_id: Optional[str] = None, page_size: int = 20,
                              offset: int = 0, include_results: bool = True) -> KGPrototypesResponse:
        """A page of entity or frame prototypes, each complete. `include_results=False`
        omits the stored quads (`results`): views only, a much smaller response."""
        self._check_connection()
        validate_required_params(space_id=space_id)
        params = {"space_id": space_id, "kind": kind, "page_size": page_size, "offset": offset}
        if graph_id:
            params["graph_id"] = graph_id
        if not include_results:
            params["include_results"] = "false"
        return await self._make_typed_request("GET", self._url(), KGPrototypesResponse,
                                              params=params, idempotent=True)

    async def search_prototypes(self, space_id: str, q: str, *, kind: str = "frame",
                                graph_id: Optional[str] = None, mode: str = "hybrid", limit: int = 10,
                                include_prototypes: bool = False) -> KGPrototypeSearchResponse:
        """Prototypes whose type matches `q`, best first (one hit per prototype:
        a type's several scenarios all appear). In a space without the KG type
        search index the server matches type names instead and says so: the
        response's `mode` is "name" and its hits have no score."""
        self._check_connection()
        validate_required_params(space_id=space_id, q=q)
        params = {"space_id": space_id, "q": q, "kind": kind, "mode": mode, "limit": limit}
        if graph_id:
            params["graph_id"] = graph_id
        if include_prototypes:
            params["include_prototypes"] = "true"
        return await self._make_typed_request("GET", self._url("/search"), KGPrototypeSearchResponse,
                                              params=params, idempotent=True)

    async def _write(self, path: str, space_id: str, graph_id: Optional[str], objects: List) -> KGPrototypeWriteResponse:
        from ..utils.format_helpers import ClientWireFormat, serialize_graphobjects_for_request
        self._check_connection()
        validate_required_params(space_id=space_id, objects=objects)
        body, _ = serialize_graphobjects_for_request(objects, ClientWireFormat.JSON_QUADS)
        params = {"space_id": space_id}
        if graph_id:
            params["graph_id"] = graph_id
        # Idempotent by construction (the same request twice is NO_OP): safe to replay.
        return await self._make_typed_request("POST", self._url(path), KGPrototypeWriteResponse,
                                              params=params, json=body, idempotent=True)

    async def upsert_entity_prototype(self, space_id: str, objects: List, *,
                                      graph_id: Optional[str] = None) -> KGPrototypeWriteResponse:
        """Replace one entity prototype and its frame edges (plus any frame
        prototypes included, with their slots). `objects`: the KGEntityProtoType,
        its Edge_hasKGFrameProtoType edges, optionally KGFrameProtoType +
        Edge_hasKGSlotProtoType + KGSlotProtoType objects. Never types."""
        return await self._write("/entity", space_id, graph_id, objects)

    async def upsert_frame_prototype(self, space_id: str, objects: List, *,
                                     graph_id: Optional[str] = None) -> KGPrototypeWriteResponse:
        """Replace one frame prototype with its slot edges and slot prototypes."""
        return await self._write("/frame", space_id, graph_id, objects)

    async def delete_entity_prototype(self, space_id: str, uri: str, *,
                                      graph_id: Optional[str] = None) -> KGPrototypeWriteResponse:
        """Delete an entity prototype and its frame edges. Frame prototypes are
        never deleted with it (delete them with `delete_frame_prototype`)."""
        self._check_connection()
        validate_required_params(space_id=space_id, uri=uri)
        params = {"space_id": space_id, "uri": uri}
        if graph_id:
            params["graph_id"] = graph_id
        return await self._make_typed_request("DELETE", self._url("/entity"), KGPrototypeWriteResponse,
                                              params=params)

    async def delete_frame_prototype(self, space_id: str, uri: str, *, graph_id: Optional[str] = None,
                                     force: bool = False) -> KGPrototypeWriteResponse:
        """Delete a frame prototype with its slot edges and slot prototypes.
        Refused (INVALID_REQUEST, `referenced_by`) while entity prototypes use it,
        unless `force`, which unlinks them."""
        self._check_connection()
        validate_required_params(space_id=space_id, uri=uri)
        params = {"space_id": space_id, "uri": uri, "force": "true" if force else "false"}
        if graph_id:
            params["graph_id"] = graph_id
        return await self._make_typed_request("DELETE", self._url("/frame"), KGPrototypeWriteResponse,
                                              params=params)

    @staticmethod
    def graph_objects(response: KGPrototypesResponse) -> list:
        """The response's objects as VitalSigns GraphObjects."""
        from ...utils.quad_format_utils import quad_list_to_graphobjects
        return quad_list_to_graphobjects(response.results) if response.results else []
