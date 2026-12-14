"""Response models for the KG prototype read API (`/kgprototypes`)."""

from typing import Any, Dict, List, Optional

from pydantic import Field

from .quad_model import Quad
from .result_status import OperationStatus, ResultStatus


class KGPrototypesResponse(ResultStatus):
    """Prototypes, complete and ordered, plus the objects they were built from.

    `prototypes` is the derived, ordered view (frames by `hasListIndex`, slots
    by `hasKGSlotRoleSequence`, cardinality defaults applied: min 0, max null =
    unbounded, `arity` computed). `results` is the authoritative graph objects
    as JSON quads. A referenced type held in another graph or space appears in
    the view with its `uri` and `resolved: false`.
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
