"""KG Types Model Classes

Pydantic models for KG type management operations with Union support for 
both single objects and documents.
"""

from typing import Dict, List, Any, Optional, Union
from pydantic import BaseModel, Field, validator

from .quad_model import Quad, QuadRequest, QuadResponse, QuadResultsResponse
from .api_model import BasePaginatedResponse, BaseCreateResponse, BaseUpdateResponse, BaseDeleteResponse
from .result_status import ResultStatus, OperationStatus


class KGTypeFilter(BaseModel):
    """Filter criteria for KGType queries."""
    search_text: Optional[str] = Field(None, description="Text to search for in KGType properties")
    subject_uri: Optional[str] = Field(None, description="Specific subject URI to filter by")
    vitaltype_filter: Optional[str] = Field(None, description="Filter by vitaltype URI")


class KGTypeRequest(BaseModel):
    """
    Request model for KGType operations.
    """
    space_id: str = Field(..., description="Space identifier")
    graph_id: str = Field(..., description="Graph identifier")
    data: Optional[QuadRequest] = Field(None, description="KGType data as quads")


class KGTypeCreateRequest(KGTypeRequest):
    """Request model for creating KGTypes (POST /kgtypes)."""
    pass


class KGTypeUpdateRequest(KGTypeRequest):
    """Request model for updating KGTypes (PUT /kgtypes)."""
    pass


class KGTypeBatchDeleteRequest(BaseModel):
    """Request model for batch deleting KGTypes (DELETE /kgtypes with body)."""
    space_id: str = Field(..., description="Space identifier")
    graph_id: str = Field(..., description="Graph identifier")
    data: Union[QuadRequest, List[str]] = Field(
        ..., 
        description="KGType URIs to delete - as quads or list of URI strings"
    )


class KGTypeListRequest(BaseModel):
    """Request model for listing KG types with pagination and filtering."""
    space_id: str = Field(..., description="Space identifier")
    graph_id: str = Field(..., description="Graph identifier")
    page_size: int = Field(10, ge=1, le=100, description="Number of items per page")
    offset: int = Field(0, ge=0, description="Number of items to skip")
    filter: Optional[str] = Field(None, description="Filter criteria for KGTypes")


class KGTypeResponse(ResultStatus):
    """Base response model for KGType operations."""
    data: Optional[QuadResultsResponse] = Field(None, description="Response data as quad results")
    errors: Optional[List[str]] = Field(None, description="Error messages if any")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional metadata")


class KGTypeCreateResponse(KGTypeResponse):
    """Response model for KGType creation operations."""
    status: OperationStatus = Field(OperationStatus.CREATED, description="Outcome discriminator")
    created_count: Optional[int] = Field(None, description="Number of KGTypes created")
    created_uris: Optional[List[str]] = Field(None, description="URIs of created KGTypes")


class KGTypeUpdateResponse(KGTypeResponse):
    """Response model for KGType update operations."""
    status: OperationStatus = Field(OperationStatus.UPDATED, description="Outcome discriminator")
    updated_count: Optional[int] = Field(None, description="Number of KGTypes updated")
    updated_uris: Optional[List[str]] = Field(None, description="URIs of updated KGTypes")


class KGTypeDeleteResponse(KGTypeResponse):
    """Response model for KGType deletion operations."""
    status: OperationStatus = Field(OperationStatus.DELETED, description="Outcome discriminator")
    deleted_count: Optional[int] = Field(None, description="Number of KGTypes deleted")
    deleted_uris: Optional[List[str]] = Field(None, description="URIs of deleted KGTypes")


class KGTypeRelationshipEdge(BaseModel):
    """A single type-level edge in a relationship response."""
    uri: str = Field(..., description="Edge object URI")
    edgeType: str = Field(..., description="Edge vitaltype URI (e.g. Edge_hasSubKGFrameType)")
    sourceURI: str = Field(..., description="Source type URI")
    destinationURI: str = Field(..., description="Destination type URI")
    direction: str = Field(..., description="'outgoing' or 'incoming' relative to the queried type")


class KGTypeRelationshipType(BaseModel):
    """Summary of a connected type in a relationship response."""
    uri: str = Field(..., description="Type URI")
    name: str = Field(..., description="Type name (hasName)")
    vitaltype: str = Field(..., description="vitaltype URI of the connected type")


class KGTypeRelationshipsResponse(ResultStatus):
    """Response model for GET /api/graphs/kgtypes/relationships."""
    source_type: KGTypeRelationshipType = Field(..., description="The queried type")
    edges: List[KGTypeRelationshipEdge] = Field(default_factory=list, description="Type-level edges")
    connected_types: List[KGTypeRelationshipType] = Field(default_factory=list, description="Connected types")


class KGTypeRelationshipCreateRequest(BaseModel):
    """Request body for POST /api/graphs/kgtypes/relationships."""
    edge_type: str = Field(..., description="Edge vitaltype URI (e.g. Edge_hasSubKGFrameType)")
    target_uri: str = Field(..., description="URI of the target type to link to")


class KGTypeRelationshipCreateResponse(ResultStatus):
    """Response model for POST /api/graphs/kgtypes/relationships."""
    status: OperationStatus = Field(OperationStatus.CREATED, description="Outcome discriminator")
    edge_uri: str = Field("", description="URI of the created edge")
    edge_type: str = Field("", description="Edge vitaltype URI")
    source_uri: str = Field("", description="Source type URI")
    destination_uri: str = Field("", description="Destination type URI")


class KGTypeRelationshipDeleteResponse(ResultStatus):
    """Response model for DELETE /api/graphs/kgtypes/relationships."""
    status: OperationStatus = Field(OperationStatus.DELETED, description="Outcome discriminator")
    deleted: bool = Field(False, description="Whether the edge was deleted")
    edge_uri: str = Field("", description="URI of the deleted edge")


class KGTypeDocumentationRequest(BaseModel):
    """Request body for PUT /api/graphs/kgtypes/documentation."""
    content: str = Field(..., description="Markdown documentation content")


class KGTypeDocumentationResponse(ResultStatus):
    """Response model for GET /api/graphs/kgtypes/documentation."""
    type_uri: str = Field("", description="Type URI")
    content: Optional[str] = Field(None, description="Markdown documentation content")
    document_uri: Optional[str] = Field(None, description="KGDocument URI")
    has_documentation: bool = Field(False, description="Whether documentation exists")


class KGTypeDocumentationUpdateResponse(ResultStatus):
    """Response model for PUT /api/graphs/kgtypes/documentation."""
    status: OperationStatus = Field(OperationStatus.UPDATED, description="Outcome discriminator")
    type_uri: str = Field("", description="Type URI")
    document_uri: str = Field("", description="KGDocument URI")
    created: bool = Field(False, description="Whether a new document was created (vs updated)")


class KGTypeDocumentationDeleteResponse(ResultStatus):
    """Response model for DELETE /api/graphs/kgtypes/documentation."""
    status: OperationStatus = Field(OperationStatus.DELETED, description="Outcome discriminator")
    type_uri: str = Field("", description="Type URI")
    deleted: bool = Field(False, description="Whether the documentation was deleted")


class KGTypeSearchResponse(ResultStatus):
    """Response model for GET /api/graphs/kgtypes/search."""
    types: List[Dict[str, Any]] = Field(default_factory=list, description="Matching types")
    count: int = Field(0, description="Number of results on this page")
    total_count: int = Field(0, description="Total matching results across all pages")
    page_size: int = Field(25, description="Page size used")
    offset: int = Field(0, description="Offset used")
    search_mode: str = Field("keyword", description="Search mode used (keyword, fts, vector, hybrid)")
    query: str = Field("", description="Original search query")


class KGTypeDescriptionResponse(ResultStatus):
    """Response model for GET /api/graphs/kgtypes/description."""
    status: OperationStatus = Field(OperationStatus.FOUND, description="Outcome discriminator")
    type_uri: str = Field(..., description="The KGType URI queried")
    mapping_type: str = Field("kgentity", description="Mapping type used")
    description: Optional[str] = Field(None, description="Type description text")



class KGTypeSearchSetupResponse(ResultStatus):
    """KG type search in a space: the `kgtype_default` vector index, FTS index and
    search mappings (`/kgtypes/search`, `vg:` search functions over types, and
    `/kgprototypes/search` read them). GET: FOUND when ready, NOT_FOUND when any
    part is missing. POST: CREATED when the setup created something (and queued
    the space's existing types for indexing), UPDATED when only the
    documentation switch, the default field weights or the removal of the
    redundant KGEntityType/KGFrameType mappings changed something, ALREADY_EXISTS
    otherwise."""
    status: OperationStatus = Field(OperationStatus.FOUND)
    space_id: str
    vector_index: bool = False
    fts_index: bool = False
    mappings: int = 0
    mappings_expected: int = 2
    ready: bool = False
    documentation: bool = Field(False, description="Types' linked documentation is in their search text")
    field_weights: Optional[bool] = Field(
        None, description="The type mappings have FTS field weights (the defaults, or an operator's). "
                          "False: set up before field weighting (0.0.51 or earlier); POST applies the "
                          "default weights and re-indexes the types. None: the database lacks the "
                          "weight column (migrate_fts_field_weights not run)")
    queued_subjects: int = Field(0, description="Existing KG type objects queued for indexing (POST)")
