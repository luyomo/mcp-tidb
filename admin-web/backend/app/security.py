"""FastAPI dependencies that resolve the authenticated owner (OIDC ``sub``)."""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt.exceptions import InvalidAudienceError

from .config import Settings

log = logging.getLogger("mcp_admin.security")

_bearer = HTTPBearer(auto_error=False)

_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}

#: Machine-readable code the SPA uses to trigger a Keycloak step-up.
MFA_REQUIRED_CODE = "mfa_required"
AUTH_TOO_OLD_CODE = "auth_too_old"

#: Machine-readable 401 codes (R25).  The SPA uses ``invalid_audience`` to stop
#: a login redirect loop and point the operator at the Keycloak audience mapper.
INVALID_TOKEN_CODE = "invalid_token"
INVALID_AUDIENCE_CODE = "invalid_audience"


def get_claims(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    """Validate the bearer token and return its claims."""
    if credentials is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail={"code": INVALID_TOKEN_CODE, "message": "Missing bearer token"},
            headers=_UNAUTHORIZED,
        )
    try:
        return request.app.state.verifier.verify(credentials.credentials)
    except InvalidAudienceError:
        # ``aud`` does not contain the configured MCP_ADMIN_AUDIENCE.  This is a
        # permanent misconfiguration (e.g. the Keycloak client is missing the
        # ``tidb-mcp-unlock`` audience mapper), so the SPA must stop retrying.
        log.warning("Rejected token (cause=InvalidAudienceError)")
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": INVALID_AUDIENCE_CODE,
                "message": "Token audience does not match this service",
            },
            headers=_UNAUTHORIZED,
        )
    except Exception as exc:
        log.warning("Rejected token (cause=%s)", type(exc).__name__)
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail={"code": INVALID_TOKEN_CODE, "message": "Invalid or expired token"},
            headers=_UNAUTHORIZED,
        )


def subject_from_claims(claims: dict[str, Any]) -> str:
    """Return the stable owner id (``sub`` claim), or raise 401."""
    subject = claims.get("sub")
    if not subject:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail={"code": INVALID_TOKEN_CODE, "message": "Token has no 'sub' claim"},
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
            detail={"code": INVALID_TOKEN_CODE, "message": "Missing bearer token"},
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


def get_subject_fresh_mfa(
    request: Request, claims: dict[str, Any] = Depends(get_claims)
) -> str:
    """Require MFA and a recent interactive login for sensitive unlocks."""
    require_mfa(request, claims)
    settings: Settings = request.app.state.settings
    auth_time = claims.get("auth_time")
    now = int(time.time())
    if (
        not isinstance(auth_time, (int, float))
        or isinstance(auth_time, bool)
        or auth_time > now + 60
        or now - auth_time > settings.unlock_max_auth_age
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={
                "code": AUTH_TOO_OLD_CODE,
                "message": "Recent authentication required. Sign in again to unlock.",
            },
        )
    return subject_from_claims(claims)
