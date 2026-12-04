"""FastAPI dependencies that resolve the authenticated owner (OIDC ``sub``)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings

log = logging.getLogger("mcp_admin.security")

_bearer = HTTPBearer(auto_error=False)

_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}

#: Machine-readable code the SPA uses to trigger a Keycloak step-up.
MFA_REQUIRED_CODE = "mfa_required"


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


def subject_from_claims(claims: dict[str, Any]) -> str:
    """Return the stable owner id (``sub`` claim), or raise 401."""
    subject = claims.get("sub")
    if not subject:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Token has no 'sub' claim",
            headers=_UNAUTHORIZED,
        )
    return str(subject)


def get_subject(claims: dict[str, Any] = Depends(get_claims)) -> str:
    """Return the stable owner id (``sub`` claim) of the authenticated caller."""
    return subject_from_claims(claims)


def get_bearer_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    """Return the raw bearer token so it can be forwarded to another service.

    Used by the unlock proxy, which replays the caller's own token against the
    MCP server's ``/unlock`` endpoint.
    """
    if credentials is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers=_UNAUTHORIZED,
        )
    return credentials.credentials


def token_satisfies_mfa(claims: dict[str, Any], settings: Settings) -> bool:
    """Whether the token carries a second-factor assertion.

    MFA is enforced at login (every login requires OTP), so a token is
    considered MFA-satisfied when its ``amr`` claim lists a configured method
    (e.g. ``["pwd", "otp"]`` or ``["google", "otp"]``).
    """
    amr = claims.get("amr") or []
    if isinstance(amr, str):
        amr = [amr]
    return any(str(method) in settings.mfa_amr for method in amr)


def _mfa_challenge(settings: Settings) -> dict[str, str]:
    """``WWW-Authenticate`` header for a missing-MFA response."""
    return {"WWW-Authenticate": 'Bearer error="insufficient_user_authentication"'}


def require_mfa(request: Request, claims: dict[str, Any]) -> None:
    """Raise 403 unless the caller presented an MFA-elevated token."""
    settings: Settings = request.app.state.settings
    if not settings.require_mfa or token_satisfies_mfa(claims, settings):
        return
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        detail={
            "code": MFA_REQUIRED_CODE,
            "message": "Multi-factor authentication is required to save credentials",
        },
        headers=_mfa_challenge(settings),
    )


def get_subject_mfa(
    request: Request, claims: dict[str, Any] = Depends(get_claims)
) -> str:
    """Like :func:`get_subject`, but also require an MFA-elevated token."""
    require_mfa(request, claims)
    return subject_from_claims(claims)
