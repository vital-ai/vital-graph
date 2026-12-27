"""SPARQL Update Endpoint for VitalGraph

Implements SPARQL 1.1 update operations (INSERT, DELETE, LOAD, CLEAR, etc.)
following the SPARQL 1.1 Update specification.
"""

from typing import Dict, List, Any, Optional
from fastapi import APIRouter, HTTPException, Depends, Form, Body, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import logging

from ..model.sparql_model import (
    SPARQLUpdateRequest,
    SPARQLUpdateResponse
)
from ..model.result_status import OperationStatus
from ..auth.role_dependencies import require_space_write


class SPARQLUpdateEndpoint:
    """SPARQL Update endpoint handler."""
    
    def __init__(self, space_manager, auth_dependency):
        self.space_manager = space_manager
        self.auth_dependency = auth_dependency
        self.logger = logging.getLogger(f"{__name__}.SPARQLUpdateEndpoint")
        self.router = APIRouter()
        self._setup_routes()
    
    def _setup_routes(self):
        """Setup SPARQL update routes."""
        
        # POST endpoint for SPARQL updates
        @self.router.post(
            "/update",
            response_model=SPARQLUpdateResponse,
            tags=["SPARQL"],
            summary="Execute SPARQL Update",
            description="Execute a SPARQL update operation (INSERT, DELETE, LOAD, CLEAR, etc.) against the specified space"
        )
        async def sparql_update_post(
            space_id: str = Query(..., description="Space ID"),
            request: SPARQLUpdateRequest = Body(...),
            current_user: Dict = Depends(self.auth_dependency)
        ):
            require_space_write(current_user, space_id)
            return await self._execute_update(space_id, request.update, current_user)
        
        # Form-based endpoint for SPARQL updates (SPARQL 1.1 Protocol compatibility)
        @self.router.post(
            "/update-form",
            response_model=SPARQLUpdateResponse,
            tags=["SPARQL"],
            summary="Execute SPARQL Update (Form)",
            description="Execute a SPARQL update operation via form data"
        )
        async def sparql_update_form(
            space_id: str = Query(..., description="Space ID"),
            update: str = Form(..., description="SPARQL update string"),
            current_user: Dict = Depends(self.auth_dependency)
        ):
            require_space_write(current_user, space_id)
            return await self._execute_update(space_id, update, current_user)
    
    async def _execute_update(
        self,
        space_id: str,
        update: str,
        current_user: Dict
    ) -> SPARQLUpdateResponse:
        """Execute a SPARQL update and return results."""
        
        try:
            self.logger.info(f"Executing SPARQL update in space '{space_id}' for user '{current_user.get('username', 'unknown')}'")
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
                return SPARQLUpdateResponse(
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
            
            # Execute SPARQL update using existing dual write coordinator implementation
            import time
            start_time = time.time()
            
            from vitalgraph.endpoint.sparql_update_result import run_sparql_update
            success, reason = await run_sparql_update(db_space_impl, space_id, update)
            
            update_time = time.time() - start_time
            
            if success:
                # Nudge the backfill task — SPARQL updates may insert
                # quads that bypass inline server-property stamping.
                from vitalgraph.tasks.backfill_server_properties_task import nudge_backfill
                nudge_backfill(space_id)

                return SPARQLUpdateResponse(
                    status=OperationStatus.UPDATED,
                    message="Update executed successfully",
                    update_time=update_time
                )
            else:
                return SPARQLUpdateResponse(
                    status=OperationStatus.STORE_FAILED,
                    message="Update failed",
                    update_time=update_time,
                    error=reason or "Update operation returned false"
                )

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Error executing SPARQL update: {e}")
            return SPARQLUpdateResponse(
                status=OperationStatus.ERROR,
                message=f"SPARQL update failed: {str(e)}",
                error=str(e)
            )


def create_sparql_update_router(space_manager, auth_dependency) -> APIRouter:
    """Create and return the SPARQL update router."""
    endpoint = SPARQLUpdateEndpoint(space_manager, auth_dependency)
    return endpoint.router
