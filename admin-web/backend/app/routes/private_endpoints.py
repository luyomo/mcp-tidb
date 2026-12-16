"""Private endpoint (AWS PrivateLink) management endpoints.

Private endpoints are created here (state = ``requested``) and driven by the
isolated endpoint worker.  This route only inserts requests and marks rows for
deletion; it never calls AWS.  All rows are scoped to the caller's ``sub``
(plus the region's ``shared_starter`` row, which is read-only).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..schemas import (
    PrivateEndpointCreate,
    PrivateEndpointOptions,
    PrivateEndpointOut,
)
from ..security import get_subject, get_subject_mfa
from ..service import AdminService

log = logging.getLogger("mcp_admin.private_endpoints")

router = APIRouter(prefix="/api/private-endpoints", tags=["private-endpoints"])


def get_service(request: Request) -> AdminService:
    """Return the process-wide service bound to the app lifespan."""
    return request.app.state.service


def _require_enabled(service: AdminService) -> None:
    if not service.private_endpoints_enabled:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Private endpoints are not enabled in this region",
        )


@router.get("", response_model=list[PrivateEndpointOut])
def list_private_endpoints(
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> list[dict]:
    """List the caller's private endpoints plus the region's shared starter."""
    _require_enabled(service)
    return service.list_private_endpoints(sub)


@router.get("/options", response_model=PrivateEndpointOptions)
def get_private_endpoint_options(
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    """Return plan usage and the shared starter endpoint for the create form."""
    _require_enabled(service)
    return service.get_private_endpoint_options(sub)


@router.post(
    "", response_model=PrivateEndpointOut, status_code=status.HTTP_202_ACCEPTED
)
def create_private_endpoint(
    payload: PrivateEndpointCreate,
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    """Request a new dedicated private endpoint (state = ``requested``)."""
    _require_enabled(service)
    return service.create_private_endpoint(
        sub,
        display_name=payload.display_name,
        cluster_type=payload.cluster_type,
        service_name=payload.service_name,
    )


@router.get("/{endpoint_id}", response_model=PrivateEndpointOut)
def get_private_endpoint(
    endpoint_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    _require_enabled(service)
    return service.get_private_endpoint(sub, endpoint_id)


@router.delete("/{endpoint_id}", status_code=status.HTTP_202_ACCEPTED)
def delete_private_endpoint(
    endpoint_id: int,
    # MFA is required, matching POST: both mutate the endpoint lifecycle.
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> None:
    """Mark a private endpoint for deletion (state = ``delete_requested``)."""
    _require_enabled(service)
    service.delete_private_endpoint(sub, endpoint_id)
