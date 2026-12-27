"""SPARQL Query Endpoint for VitalGraph

Implements SPARQL 1.1 query operations (SELECT, CONSTRUCT, ASK, DESCRIBE)
following the SPARQL 1.1 Protocol specification.
"""

from typing import Dict, List, Any, Optional
from fastapi import APIRouter, HTTPException, Depends, Form, Body, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import logging

from ..model.sparql_model import (
    SPARQLQueryRequest,
    SPARQLQueryResponse
)
from ..auth.role_dependencies import require_space_read


class SPARQLQueryEndpoint:
    """SPARQL Query endpoint handler."""
    
    def __init__(self, space_manager, auth_dependency):
        self.space_manager = space_manager
        self.auth_dependency = auth_dependency
        self.logger = logging.getLogger(f"{__name__}.SPARQLQueryEndpoint")
        self.router = APIRouter()
        self._setup_routes()
    
    def _setup_routes(self):
        """Setup SPARQL query routes."""
        
        # POST endpoint for SPARQL queries (recommended)
        @self.router.post(
            "/query",
            response_model=SPARQLQueryResponse,
            tags=["SPARQL"],
            summary="Execute SPARQL Query (POST)",
            description="Execute a SPARQL query (SELECT, CONSTRUCT, ASK, DESCRIBE) against the specified space"
        )
        async def sparql_query_post(
            space_id: str = Query(..., description="Space ID"),
            request: SPARQLQueryRequest = Body(...),
            current_user: Dict = Depends(self.auth_dependency)
        ):
            require_space_read(current_user, space_id)
            return await self._execute_query(space_id, request.query, current_user, request.format)
        
        # GET endpoint for SPARQL queries (for simple queries)
        @self.router.get(
            "/query",
            response_model=SPARQLQueryResponse,
            tags=["SPARQL"],
            summary="Execute SPARQL Query (GET)",
            description="Execute a simple SPARQL query via GET parameters"
        )
        async def sparql_query_get(
            space_id: str = Query(..., description="Space ID"),
            query: str = Query(..., description="SPARQL query string"),
            format: str = Query(
                "application/sparql-results+json",
                description="Response format"
            ),
            current_user: Dict = Depends(self.auth_dependency)
        ):
            require_space_read(current_user, space_id)
            return await self._execute_query(space_id, query, current_user, format)
    
    async def _execute_query(
        self,
        space_id: str,
        query: str,
        current_user: Dict,
        response_format: str = "application/sparql-results+json"
    ) -> SPARQLQueryResponse:
        """Execute a SPARQL query and return formatted results."""
        
        try:
            self.logger.info(f"Executing SPARQL query in space '{space_id}' for user '{current_user.get('username', 'unknown')}'")
            self.logger.debug(f"Query: {query[:200]}{'...' if len(query) > 200 else ''}")
            
            # Validate space manager with more detailed error information
            if self.space_manager is None:
                raise HTTPException(
                    status_code=500,
                    detail="Space manager not available - server may need restart after recent updates. Please restart the VitalGraph server."
                )
            
            # Validate space exists (with DB fallback on cache miss)
            space_record = await self.space_manager.get_space_or_load(space_id)
            if not space_record:
                raise HTTPException(
                    status_code=404,
                    detail=f"Space '{space_id}' not found"
                )
            
            space_impl = space_record.space_impl
            
            # Use the backend's native SPARQL query execution
            backend = space_impl.get_db_space_impl()
            if not backend:
                raise HTTPException(
                    status_code=500,
                    detail="Backend implementation not available"
                )
            
            # Execute SPARQL query using backend's native method
            import time
            start_time = time.time()
            self.logger.debug(f" ENDPOINT: About to execute SPARQL query with backend: {type(backend).__name__}")
            from vitalgraph.utils.text_guard import bad_text_reason
            bad = bad_text_reason(query)
            if bad:
                # A NUL broke the PostgreSQL wire protocol ("insufficient data
                # left in message") instead of being refused (`issues/376` item 7).
                return SPARQLQueryResponse(error=f"SPARQL query {bad}")
            result_dict = await backend.execute_sparql_query(space_id, query)
            # Never log the result itself: it is user data, unbounded in size.
            self.logger.debug(" ENDPOINT: Backend returned success=%s", result_dict.get("success"))
            
            query_time = time.time() - start_time
            # Server-side stage breakdown, forwarded verbatim from the
            # backend. Always on: timing that only appears when you
            # remember to ask for it is absent exactly when needed.
            timing = result_dict.get('timing')
            
            # Check if query was successful
            if not result_dict.get('success', False):
                error_msg = result_dict.get('error', 'Unknown error')
                self.logger.error(f"SPARQL query failed: {error_msg}")
                return SPARQLQueryResponse(
                    error=error_msg,
                    query_time=query_time,
                    timing=timing
                )
            
            # Extract bindings from result structure
            bindings = result_dict.get('results', {}).get('bindings', [])
            self.logger.debug(f" ENDPOINT: Extracted {len(bindings)} bindings")
            
            # Dispatch on the parser-derived query form, never on the raw text.
            # A SPARQL query does not start with its form keyword - BASE, PREFIX
            # and comments all precede it - so string matching misclassifies any
            # query carrying a prologue. See issues/024.
            query_type = result_dict.get('query_type')

            if query_type == 'ASK':
                # The backend derives the boolean; do not recompute it here.
                return SPARQLQueryResponse(
                    boolean=result_dict.get('boolean', False),
                    query_time=query_time,
                    timing=timing
                )

            elif query_type == 'SELECT':
                # Extract variables from results
                variables = []
                if bindings:
                    variables = list(bindings[0].keys())

                return SPARQLQueryResponse(
                    head={"vars": variables},
                    results={"bindings": bindings},
                    query_time=query_time,
                    timing=timing
                )

            elif query_type in ('CONSTRUCT', 'DESCRIBE'):
                # The backend instantiates the template / resolves the describe
                # targets and returns real triples (issues/025). These used to
                # be rejected precisely because the rows were WHERE-pattern
                # bindings; only forward them once they are actually triples.
                triples = result_dict.get('triples')
                if triples is None:
                    self.logger.error(
                        "%s returned no 'triples' key — backend did not build "
                        "them; refusing to present bindings as triples",
                        query_type)
                    return SPARQLQueryResponse(
                        error=f"{query_type} queries are not supported by this backend",
                        query_time=query_time,
                    timing=timing
                    )
                return SPARQLQueryResponse(
                    triples=triples,
                    query_time=query_time,
                    timing=timing
                )

            else:
                # Fail closed rather than assuming SELECT, so an unrecognised or
                # future form cannot silently take the wrong response shape.
                self.logger.error(f"Unrecognised SPARQL query form: {query_type!r}")
                return SPARQLQueryResponse(
                    error=f"Unrecognised SPARQL query form: {query_type!r}",
                    query_time=query_time,
                    timing=timing
                )
        
        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Error executing SPARQL query: {e}")
            return SPARQLQueryResponse(
                error=str(e)
            )


def create_sparql_query_router(space_manager, auth_dependency) -> APIRouter:
    """Create and return the SPARQL query router."""
    endpoint = SPARQLQueryEndpoint(space_manager, auth_dependency)
    return endpoint.router
