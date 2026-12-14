"""Client for the KG prototype read API (`/api/graphs/kgprototypes`).

Each call returns the server's `KGPrototypesResponse`: `prototypes` is the
ordered view (frames by list index, slots by sequence, cardinality defaults
applied, arity computed), `results` the objects as JSON quads. Use
`graph_objects(response)` to get them as VitalSigns objects.
"""
from typing import List, Optional

from .base_endpoint import BaseEndpoint
from ..utils.client_utils import validate_required_params
from ...model.kgprototypes_model import KGPrototypesResponse


class KGPrototypesEndpoint(BaseEndpoint):

    def _url(self, path: str = "") -> str:
        return f"{self._get_server_url().rstrip('/')}/api/graphs/kgprototypes{path}"

    @staticmethod
    def _params(space_id, graph_id, uri, uri_list, type_key, type_uri, include_documentation):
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
        return params

    async def get_entity_prototypes(self, space_id: str = "sp_kg_types", *,
                                    uri: Optional[str] = None,
                                    uri_list: Optional[List[str]] = None,
                                    entity_type_uri: Optional[str] = None,
                                    graph_id: Optional[str] = None,
                                    include_documentation: bool = False) -> KGPrototypesResponse:
        """Entity prototypes, complete and ordered. Give exactly one of
        `uri`, `uri_list`, `entity_type_uri`."""
        self._check_connection()
        validate_required_params(space_id=space_id)
        return await self._make_typed_request(
            "GET", self._url("/entity"), KGPrototypesResponse,
            params=self._params(space_id, graph_id, uri, uri_list, "entity_type_uri",
                                entity_type_uri, include_documentation),
            idempotent=True)

    async def get_frame_prototypes(self, space_id: str = "sp_kg_types", *,
                                   uri: Optional[str] = None,
                                   uri_list: Optional[List[str]] = None,
                                   frame_type_uri: Optional[str] = None,
                                   graph_id: Optional[str] = None,
                                   include_documentation: bool = False) -> KGPrototypesResponse:
        """Frame prototypes with their slots, ordered. Give exactly one of
        `uri`, `uri_list`, `frame_type_uri`."""
        self._check_connection()
        validate_required_params(space_id=space_id)
        return await self._make_typed_request(
            "GET", self._url("/frame"), KGPrototypesResponse,
            params=self._params(space_id, graph_id, uri, uri_list, "frame_type_uri",
                                frame_type_uri, include_documentation),
            idempotent=True)

    async def list_prototypes(self, space_id: str = "sp_kg_types", *, kind: str = "entity",
                              graph_id: Optional[str] = None, page_size: int = 20,
                              offset: int = 0) -> KGPrototypesResponse:
        """A page of entity or frame prototypes, each complete."""
        self._check_connection()
        validate_required_params(space_id=space_id)
        params = {"space_id": space_id, "kind": kind, "page_size": page_size, "offset": offset}
        if graph_id:
            params["graph_id"] = graph_id
        return await self._make_typed_request("GET", self._url(), KGPrototypesResponse,
                                              params=params, idempotent=True)

    @staticmethod
    def graph_objects(response: KGPrototypesResponse) -> list:
        """The response's objects as VitalSigns GraphObjects."""
        from ...utils.quad_format_utils import quad_list_to_graphobjects
        return quad_list_to_graphobjects(response.results) if response.results else []
