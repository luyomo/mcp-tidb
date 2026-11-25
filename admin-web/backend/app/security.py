"""FastAPI dependencies that resolve the authenticated owner (OIDC ``sub``)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

log = logging.getLogger("mcp_admin.security")

_bearer = HTTPBearer(auto_error=False)

_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}


def get_claims(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    """Validate the bearer token and return its claims."""
    if credentials is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers=_UNAUTHORIZED,
        )
    try:
        return request.app.state.verifier.verify(credentials.credentials)
    except Exception as exc:
        log.warning("Rejected token: %s", exc)
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers=_UNAUTHORIZED,
        )


def get_subject(claims: dict[str, Any] = Depends(get_claims)) -> str:
    """Return the stable owner id (``sub`` claim) of the authenticated caller."""
    subject = claims.get("sub")
    if not subject:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Token has no 'sub' claim",
            headers=_UNAUTHORIZED,
        )
    return str(subject)
