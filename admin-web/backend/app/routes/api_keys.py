"""API-key credential management endpoints (generic typed credential pattern).

Mirrors the connection-credential endpoints and is scoped to the authenticated
caller (``sub``).  An API key is a second credential *type*: a single sealed
secret plus metadata (``name`` / ``kind`` / ``key_id`` / ``description``), all
sealed client-side with the same master passphrase as a database credential.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, status

from ..schemas import ApiKeyCreate, ApiKeyOut, ApiKeyUpdate
from ..security import get_subject, get_subject_mfa
from ..service import AdminService
from .connections import _decode_k_user, get_service

router = APIRouter(prefix="/api/api-keys", tags=["api-keys"])


@router.get("", response_model=list[ApiKeyOut])
def list_api_keys(
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
    include_pending: bool = False,
) -> list[dict]:
    """List the caller's API keys (secrets omitted).

    ``include_pending`` also returns keys whose sealed secret was cleared by a
    passphrase reset (``has_secret`` = ``False``).
    """
    return service.list_api_keys(sub, include_pending=include_pending)


@router.post("", response_model=ApiKeyOut, status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: ApiKeyCreate,
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    """Seal and store a new API key under the caller's master passphrase."""
    return service.create_api_key(
        sub,
        name=payload.name,
        kind=payload.kind,
        key_id=payload.key_id,
        description=payload.description,
        secret=payload.secret,
        k_user=_decode_k_user(payload.k_user),
    )


@router.get("/{api_key_id}", response_model=ApiKeyOut)
def get_api_key(
    api_key_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.get_api_key(sub, api_key_id)


@router.put("/{api_key_id}", response_model=ApiKeyOut)
def update_api_key(
    api_key_id: int,
    payload: ApiKeyUpdate,
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    """Update an API key: set ``secret`` to rotate it, or omit it to edit metadata.

    Rotating the secret (or changing the AAD-bound ``kind``) requires ``k_user``.
    """
    k_user = _decode_k_user(payload.k_user) if payload.k_user else None
    return service.update_api_key(
        sub,
        api_key_id,
        name=payload.name,
        kind=payload.kind,
        key_id=payload.key_id,
        description=payload.description,
        secret=payload.secret,
        k_user=k_user,
    )


@router.delete("/{api_key_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_api_key(
    api_key_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> None:
    service.delete_api_key(sub, api_key_id)
