"""Connection profile + credential management endpoints.

Every endpoint is scoped to the authenticated caller (``sub``): a user can only
see and mutate the rows they own.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status

from ..schemas import (
    ConnectionCreate,
    ConnectionOut,
    ConnectionTestRequest,
    ConnectionTestResult,
    ConnectionUpdate,
    ConnectionUserCreate,
    ConnectionUserOut,
    ConnectionUserUpdate,
    IdentityOut,
)
from ..security import get_subject
from ..service import AdminService, ConnectionTestError

router = APIRouter(prefix="/api", tags=["connections"])


def get_service(request: Request) -> AdminService:
    """Return the process-wide service bound to the app lifespan."""
    return request.app.state.service


@router.get("/me", response_model=IdentityOut)
def whoami(sub: str = Depends(get_subject)) -> IdentityOut:
    """Return the authenticated owner identity."""
    return IdentityOut(sub=sub)


# -- connection test (declared before the /{db_id} routes) -------------------


@router.post("/connections/test", response_model=ConnectionTestResult)
def test_connection(
    payload: ConnectionTestRequest,
    _: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> ConnectionTestResult:
    """Try the supplied credentials without persisting anything."""
    try:
        version = service.test_connection(
            endpoint=payload.endpoint,
            port=payload.port,
            user_name=payload.user_name,
            password=payload.password,
            db_name=payload.db_name,
        )
    except ConnectionTestError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    return ConnectionTestResult(
        ok=True, message="Connection succeeded", server_version=version
    )


# -- connection profiles -----------------------------------------------------


@router.get("/connections", response_model=list[ConnectionOut])
def list_connections(
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> list[dict]:
    return service.list_connections(sub)


@router.post(
    "/connections", response_model=ConnectionOut, status_code=status.HTTP_201_CREATED
)
def create_connection(
    payload: ConnectionCreate,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.create_connection(
        sub,
        db_name=payload.db_name,
        db_type=payload.db_type,
        endpoint=payload.endpoint,
        port=payload.port,
        description=payload.description or "",
        user_name=payload.user_name,
        password=payload.password,
        user_description=payload.user_description,
    )


@router.get("/connections/{db_id}", response_model=ConnectionOut)
def get_connection(
    db_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.get_connection(sub, db_id)


@router.put("/connections/{db_id}", response_model=ConnectionOut)
def update_connection(
    db_id: int,
    payload: ConnectionUpdate,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.update_connection(
        sub,
        db_id,
        db_name=payload.db_name,
        db_type=payload.db_type,
        endpoint=payload.endpoint,
        port=payload.port,
        description=payload.description or "",
    )


@router.delete("/connections/{db_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_connection(
    db_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> None:
    service.delete_connection(sub, db_id)


# -- database users (credentials) --------------------------------------------


@router.get("/connections/{db_id}/users", response_model=list[ConnectionUserOut])
def list_users(
    db_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> list[dict]:
    return service.list_users(sub, db_id)


@router.post(
    "/connections/{db_id}/users",
    response_model=ConnectionUserOut,
    status_code=status.HTTP_201_CREATED,
)
def add_user(
    db_id: int,
    payload: ConnectionUserCreate,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.add_user(
        sub,
        db_id,
        user_name=payload.user_name,
        password=payload.password,
        description=payload.description,
    )


@router.put("/users/{user_id}", response_model=ConnectionUserOut)
def update_user(
    user_id: int,
    payload: ConnectionUserUpdate,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.update_user(
        sub,
        user_id,
        user_name=payload.user_name,
        password=payload.password,
        description=payload.description,
    )


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(
    user_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> None:
    service.delete_user(sub, user_id)
