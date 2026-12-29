"""Response models for the KG prototype read API (`/kgprototypes`)."""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from .quad_model import Quad
from .result_status import OperationStatus, ResultStatus


class KGPrototypesResponse(ResultStatus):
    """Prototypes, complete and ordered, plus the objects they were built from.

    `prototypes` is the derived, ordered view (frames by `hasListIndex`, slots
    by `hasKGSlotRoleSequence`, cardinality defaults applied: min 0, max null =
    unbounded, `arity` computed). `results` is the authoritative graph objects
    as JSON quads. A referenced type not in the graph is looked up in the global
    types graph (`sp_kg_types`): found there, its view resolves and names that
    `space_id` / `graph_id` (it is not in `results`); found nowhere, it appears
    with its `uri` and `resolved: false`.
    """
    status: OperationStatus = Field(
        OperationStatus.FOUND, description="FOUND / EMPTY / NOT_FOUND / INVALID_REQUEST / QUERY_FAILED")
    kind: str = Field(description="'entity' or 'frame'")
    space_id: str = Field(description="Space read from")
    graph_id: str = Field(description="Graph read from")
    prototypes: List[Dict[str, Any]] = Field(default_factory=list,
                                             description="Ordered prototype views")
    missing_uris: List[str] = Field(default_factory=list,
                                    description="Requested prototype URIs not found in the graph")
    total_count: int = Field(0, description="Prototypes returned (list: total in the graph)")
    page_size: Optional[int] = Field(None, description="List only")
    offset: Optional[int] = Field(None, description="List only")
    has_more: Optional[bool] = Field(None, description="List only")
    results: List[Quad] = Field(default_factory=list, description="The objects, as JSON quads")


class KGPrototypeWriteResponse(ResultStatus):
    """Outcome of a prototype upsert or delete.

    Upsert: CREATED (the root did not exist), UPDATED (stored quads changed),
    NO_OP (the request matched what was stored), INVALID_REQUEST (nothing
    written; `errors` lists every problem). Delete: DELETED, NOT_FOUND, or
    INVALID_REQUEST when a frame prototype is still used by entity prototypes
    (`referenced_by`; pass force=true to unlink them and delete it).
    """
    status: OperationStatus = Field(OperationStatus.UPDATED, description="Outcome")
    kind: str = Field(description="'entity' or 'frame'")
    space_id: str = Field(description="Space written")
    graph_id: str = Field(description="Graph written")
    roots: List[str] = Field(default_factory=list, description="Prototype roots written or deleted")
    created_roots: List[str] = Field(default_factory=list, description="Roots that did not exist before")
    added_count: int = Field(0, description="Quads added")
    removed_count: int = Field(0, description="Quads removed")
    deleted_uris: List[str] = Field(default_factory=list, description="Objects deleted (delete)")
    referenced_by: List[str] = Field(default_factory=list,
                                     description="Entity prototypes using the frame prototype (delete)")
    errors: List[str] = Field(default_factory=list, description="Validation problems (nothing written)")


class KGPrototypeSearchHit(BaseModel):
    prototype_uri: str
    type_uri: str
    type_name: Optional[str] = None
    score: Optional[float] = None


class KGPrototypeSearchResponse(ResultStatus):
    """Prototypes whose type matches the search text, best first. A type with
    several prototypes (scenarios) yields one hit per prototype. With
    `include_prototypes`, `prototypes` holds the hits' complete ordered views."""
    status: OperationStatus = Field(OperationStatus.FOUND, description="FOUND / EMPTY / INVALID_REQUEST / QUERY_FAILED")
    kind: str
    space_id: str
    graph_id: str
    query: str
    mode: str = Field(description="The mode used: hybrid / fts / vector, or \"name\" when the space has "
                      "no KG type search index (type names containing every word; no score)")
    hits: List[KGPrototypeSearchHit] = Field(default_factory=list)
    prototypes: List[Dict[str, Any]] = Field(default_factory=list)
