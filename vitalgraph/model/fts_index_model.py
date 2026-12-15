"""
Pydantic request/response models for FTS Indexes endpoints.

FTS indexes manage per-space full-text search data tables with
multi-language tsvector triggers.
"""

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

from .result_status import ResultStatus, OperationStatus


# ---------------------------------------------------------------------------
# Output / response models
# ---------------------------------------------------------------------------

class FtsIndexOut(ResultStatus):
    """An FTS index entry (also serves as the create/update response envelope)."""
    status: OperationStatus = Field(
        OperationStatus.CREATED, description="Outcome discriminator (CREATED/UPDATED/...)"
    )
    index_id: int
    index_name: str
    languages: List[str] = ["english"]
    rank_normalization: int = Field(
        0, description="ts_rank_cd normalization bitmask used at query time (0 = PostgreSQL's "
                       "default, ignores document length)")
    created_time: Optional[str] = None
    row_count: Optional[int] = None


class FtsIndexListResponse(ResultStatus):
    status: OperationStatus = Field(
        OperationStatus.FOUND, description="Outcome discriminator (FOUND/EMPTY/...)"
    )
    indexes: List[FtsIndexOut]
    total_count: int


class FtsIndexStatsResponse(ResultStatus):
    status: OperationStatus = Field(
        OperationStatus.FOUND, description="Outcome discriminator (FOUND/NOT_FOUND/...)"
    )
    index_name: str
    row_count: int = 0
    distinct_entity_count: int = 0
    has_tsv_count: int = 0


# ---------------------------------------------------------------------------
# Create / update request models
# ---------------------------------------------------------------------------

class CreateFtsIndexRequest(BaseModel):
    index_name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="Lowercase alphanumeric + underscores, e.g. 'entity_default'",
    )
    languages: List[str] = Field(
        ["english"],
        min_length=1,
        description=("PostgreSQL text search configurations, e.g. ['english', 'spanish'], "
                     "plus the pseudo-language 'cjk' for Chinese/Japanese text "
                     "(indexed as character bigrams); validated by the server"),
    )


class UpdateFtsLanguagesRequest(BaseModel):
    languages: List[str] = Field(
        ...,
        min_length=1,
        description="New language list; same names as on create, including 'cjk'",
    )
    refresh_tsv: bool = Field(
        True,
        description="Re-compute tsvector values for all existing rows",
    )


class PopulateFtsRequest(BaseModel):
    graph_uri: str = Field(..., description="Graph URI to populate from")
    mapping_type: Optional[str] = Field(
        None,
        description="Filter: kgentity | kgdocument | kgframe | kgslot",
    )
    type_uri: Optional[str] = Field(
        None,
        description="Filter: specific KG Type URI (matched against rdf:type)",
    )
    slot_type_uri: Optional[str] = Field(
        None,
        description=(
            "Filter: specific slot type URI (matched against "
            "haley-ai-kg#hasKGSlotType). Use this to index ONE kind of slot. "
            "type_uri cannot express it — every text-bearing slot shares the "
            "rdf:type KGTextSlot, so type_uri alone indexes every text slot "
            "in the graph. Combines with type_uri when both are given."
        ),
    )
    batch_size: int = Field(100, ge=1, le=1000, description="Batch size")


class PopulateFtsResponse(ResultStatus):
    status: OperationStatus = Field(
        OperationStatus.OK, description="Outcome discriminator (OK/NOT_FOUND/...)"
    )
    index_name: str
    rows_populated: int = 0
    elapsed_seconds: float = 0.0
    errors: List[str] = []


class DeleteResponse(ResultStatus):
    status: OperationStatus = Field(
        OperationStatus.DELETED, description="Outcome discriminator (DELETED/NOT_FOUND/...)"
    )
    deleted: bool = False
