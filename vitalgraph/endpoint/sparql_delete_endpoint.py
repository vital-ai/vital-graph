"""SPARQL Delete Endpoint for VitalGraph

Implements SPARQL 1.1 delete operations (DELETE DATA, DELETE WHERE)
following the SPARQL 1.1 Update specification.
"""

from typing import Dict, List, Any, Optional
from fastapi import APIRouter, HTTPException, Depends, Form, Body, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import logging

from ..model.sparql_model import (
    SPARQLDeleteRequest,
    SPARQLDeleteResponse
)
from ..model.result_status import OperationStatus
from ..auth.role_dependencies import require_space_write


class SPARQLDeleteEndpoint:
    """SPARQL Delete endpoint handler."""
    
    def __init__(self, space_manager, auth_dependency):
        self.space_manager = space_manager
        self.auth_dependency = auth_dependency
        self.logger = logging.getLogger(f"{__name__}.SPARQLDeleteEndpoint")
        self.router = APIRouter()
        self._setup_routes()
    
    def _setup_routes(self):
        """Setup SPARQL delete routes."""
        
        # POST endpoint for SPARQL deletes
        @self.router.post(
            "/delete",
            response_model=SPARQLDeleteResponse,
            tags=["SPARQL"],
            summary="Execute SPARQL Delete",
            description="Execute a SPARQL delete operation (DELETE DATA or DELETE WHERE) against the specified space"
        )
        async def sparql_delete_post(
            space_id: str = Query(..., description="Space ID"),
            request: SPARQLDeleteRequest = Body(...),
            current_user: Dict = Depends(self.auth_dependency)
        ):
            require_space_write(current_user, space_id)
            return await self._execute_delete(space_id, request.update, current_user, request.graph_uri)
        
        # Form-based endpoint for SPARQL deletes
        @self.router.post(
            "/delete-form",
            response_model=SPARQLDeleteResponse,
            tags=["SPARQL"],
            summary="Execute SPARQL Delete (Form)",
            description="Execute a SPARQL delete operation via form data"
        )
        async def sparql_delete_form(
            space_id: str = Query(..., description="Space ID"),
            update: str = Form(..., description="SPARQL update string"),
            graph_uri: Optional[str] = Form(None, description="Target graph URI"),
            current_user: Dict = Depends(self.auth_dependency)
        ):
            require_space_write(current_user, space_id)
            return await self._execute_delete(space_id, update, current_user, graph_uri)
        

    
    async def _execute_delete(
        self,
        space_id: str,
        update: str,
        current_user: Dict,
        graph_uri: Optional[str] = None
    ) -> SPARQLDeleteResponse:
        """Execute a SPARQL update (delete) and return results."""
        
        try:
            self.logger.info(f"Executing SPARQL update (delete) in space '{space_id}' for user '{current_user.get('username', 'unknown')}'")
            if graph_uri:
                self.logger.info(f"Target graph: {graph_uri}")
            self.logger.debug(f"Update: {update[:200]}{'...' if len(update) > 200 else ''}")
            
            # Validate space manager
            if self.space_manager is None:
                raise HTTPException(
                    status_code=500,
                    detail="Space manager not available"
                )
        
            # Validate space exists (with DB fallback on cache miss)
            space_record = await self.space_manager.get_space_or_load(space_id)
            if not space_record:
                return SPARQLDeleteResponse(
                    status=OperationStatus.NOT_FOUND,
                    message=f"Space '{space_id}' not found",
                    error=f"Space '{space_id}' not found"
                )
        
            space_impl = space_record.space_impl
        
            # Get the database-specific PostgreSQL implementation for the orchestrator
            db_space_impl = space_impl.get_db_space_impl()
            if not db_space_impl:
                raise HTTPException(
                    status_code=500,
                    detail="Database-specific space implementation not available"
                )
        
            # Execute SPARQL delete using orchestrator with PostgreSQL implementation
            import time
            start_time = time.time()
        
            from vitalgraph.endpoint.sparql_update_result import run_sparql_update
            success, reason = await run_sparql_update(db_space_impl, space_id, update)
            
            delete_time = time.time() - start_time
            
            if success:
                return SPARQLDeleteResponse(
                    status=OperationStatus.DELETED,
                    message="Delete executed successfully",
                    delete_time=delete_time
                )
            else:
                return SPARQLDeleteResponse(
                    status=OperationStatus.STORE_FAILED,
                    message="Delete failed",
                    delete_time=delete_time,
                    error=reason or "Delete operation returned false"
                )

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Error executing SPARQL delete: {e}")
            return SPARQLDeleteResponse(
                status=OperationStatus.ERROR,
                message=f"SPARQL delete failed: {str(e)}",
                error=str(e)
            )


def create_sparql_delete_router(space_manager, auth_dependency) -> APIRouter:
    """Create and return the SPARQL delete router."""
    endpoint = SPARQLDeleteEndpoint(space_manager, auth_dependency)
    return endpoint.router
