"""Connection profile + credential management endpoints.

Every endpoint is scoped to the authenticated caller (``sub``): a user can only
see and mutate the rows they own.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import urllib.error
import urllib.request
from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..schemas import (
    Argon2SaltOut,
    ConnectionCreate,
    ConnectionOut,
    ConnectionTestRequest,
    ConnectionTestResult,
    ConnectionTestSavedRequest,
    ConnectionUpdate,
    ConnectionUserCreate,
    ConnectionUserOut,
    ConnectionUserUpdate,
    IdentityOut,
    KeysOut,
    LockRequest,
    LockResult,
    PassphraseChange,
    PassphraseChangeResult,
    PassphraseResetResult,
    PassphraseVerify,
    PassphraseVerifyOut,
    UnlockRequest,
    UnlockResult,
    UnlockStatusOut,
)
from ..security import (
    get_bearer_token,
    get_subject,
    get_subject_fresh_mfa,
    get_subject_mfa,
)
from ..service import AdminService, ConnectionTestError

log = logging.getLogger("mcp_admin.connections")

router = APIRouter(prefix="/api", tags=["connections"])

#: Some deployments (Cloudflare WAF) reject the default urllib agent with 403.
_HTTP_USER_AGENT = "mcp-admin-backend/1.0"


def get_service(request: Request) -> AdminService:
    """Return the process-wide service bound to the app lifespan."""
    return request.app.state.service


def _decode_k_user(value: str) -> bytes:
    """Decode the client-derived ``K_user`` (base64 of 32 raw bytes)."""
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="k_user must be valid base64"
        ) from exc
    if len(raw) != 32:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="k_user must decode to 32 bytes"
        )
    return raw


@router.get("/me", response_model=IdentityOut)
def whoami(sub: str = Depends(get_subject)) -> IdentityOut:
    """Return the authenticated owner identity."""
    return IdentityOut(sub=sub)


@router.get("/argon2-salt", response_model=Argon2SaltOut)
def argon2_salt(
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> Argon2SaltOut:
    """Return the caller's Argon2id salt for deriving ``K_user`` in the browser."""
    salt = service.argon2_salt(sub)
    return Argon2SaltOut(argon2_salt=base64.b64encode(salt).decode("ascii"))


@router.post("/verify-passphrase", response_model=PassphraseVerifyOut)
def verify_passphrase(
    payload: PassphraseVerify,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> PassphraseVerifyOut:
    """Verify that the supplied ``K_user`` matches the caller's passphrase.

    Seeds the check blob on first use (always returns ``ok``), then compares
    against the stored blob on subsequent calls.
    """
    ok = service.verify_passphrase(sub, _decode_k_user(payload.k_user))
    return PassphraseVerifyOut(ok=ok)


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    """Extract the JSON ``error`` message from an MCP HTTP error, or the body."""
    detail = exc.read().decode("utf-8", "replace")
    try:
        return json.loads(detail).get("error", detail)
    except ValueError:
        return detail


def _proxy_mcp(
    service: AdminService,
    token: str,
    path: str,
    *,
    method: str = "POST",
    body: dict | None = None,
) -> dict:
    """Call this region's internal MCP listener with the user's bearer token.

    The browser never talks to the MCP origin directly (no CORS), so the admin
    API forwards the caller's access token and the MCP server derives the owner
    (``sub``) from it. ``K_user`` is passed through unchanged and never stored.
    """
    if not service.mcp_server_url:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Regional MCP internal URL is not configured",
        )
    data = None if body is None else json.dumps(body).encode("utf-8")
    upstream = urllib.request.Request(
        f"{service.mcp_server_url}{path}",
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": _HTTP_USER_AGENT,
        },
    )
    with urllib.request.urlopen(upstream, timeout=15.0) as response:
        return json.loads(response.read().decode("utf-8"))


def _region_verifier(service: AdminService, token: str):
    """Return a probe that validates credentials through this region's MCP."""

    def probe(
        *, endpoint: str, port: int, user_name: str, password: str, db_name: str
    ) -> str:
        try:
            data = _proxy_mcp(
                service,
                token,
                "/test-connection",
                body={
                    "endpoint": endpoint,
                    "port": port,
                    "user_name": user_name,
                    "password": password,
                    "db_name": db_name,
                },
            )
        except urllib.error.HTTPError as exc:
            raise ConnectionTestError(
                f"MCP server rejected the probe ({exc.code}): {_http_error_detail(exc)}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ConnectionTestError(
                f"Could not reach this region's MCP server: {exc}"
            ) from exc
        if not data.get("ok"):
            raise ConnectionTestError(str(data.get("error") or "Connection failed"))
        return str(data.get("server_version") or "")

    return probe


def _probe(
    token: str,
    service: AdminService,
    *,
    endpoint: str,
    port: int,
    user_name: str,
    password: str,
    db_name: str,
) -> ConnectionTestResult:
    """Probe the target through this region's MCP listener."""
    verifier = _region_verifier(service, token)
    try:
        version = verifier(
            endpoint=endpoint,
            port=port,
            user_name=user_name,
            password=password,
            db_name=db_name,
        )
    except ConnectionTestError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    return ConnectionTestResult(
        ok=True, message="Connection succeeded", server_version=version or None
    )


def _aggregate_unlock_status(
    service: AdminService, token: str
) -> tuple[bool, set[int], int | None, str | None]:
    """Read unlock state from this region's sole MCP server.

    Returns ``(available, unlocked, expires_in, message)``.  An auth rejection
    (the MCP server answered but refused, e.g. 401/403 - a stale ``auth_time``
    or a missing audience) is distinguished from an unreachable server so the
    UI can show the real reason instead of a generic outage (R24).
    """
    try:
        data = _proxy_mcp(service, token, "/unlock-status", method="GET")
    except urllib.error.HTTPError as exc:
        reason = _http_error_detail(exc)
        log.warning(
            "MCP /unlock-status refused the request (status=%s): %s", exc.code, reason
        )
        return (
            False,
            set(),
            None,
            f"The MCP server refused the request ({exc.code}): {reason}",
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("MCP /unlock-status unreachable: %s", exc)
        return False, set(), None, "Could not reach this region's MCP server"
    except Exception:  # noqa: BLE001 - status is best-effort
        return False, set(), None, "Could not reach this region's MCP server"
    unlocked = {int(item) for item in data.get("unlocked", [])}
    expires_in = data.get("expires_in")
    return True, unlocked, int(expires_in) if expires_in is not None else None, None


def _upstream_http_exception(exc: urllib.error.HTTPError) -> HTTPException:
    """Preserve internal MCP auth failures so the SPA can handle re-auth."""
    try:
        raw = exc.read().decode("utf-8", "replace")
        payload = json.loads(raw)
    except Exception:
        payload = None
        raw = ""
    if (
        exc.code == status.HTTP_403_FORBIDDEN
        and isinstance(payload, dict)
        and payload.get("error") == "fresh authentication required"
    ):
        payload = {
            "code": "auth_too_old",
            "message": "Recent authentication required. Sign in again to unlock.",
        }
    return HTTPException(
        status_code=exc.code,
        detail=payload if isinstance(payload, dict) else (raw or exc.reason),
    )


@router.post("/unlock", response_model=UnlockResult)
def unlock(
    payload: UnlockRequest,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_fresh_mfa),
    service: AdminService = Depends(get_service),
) -> UnlockResult:
    """Unlock the caller's region-bound credentials through its MCP server."""
    owned = {int(key["user_id"]) for key in service.list_keys(sub)}
    selected = (
        sorted(owned)
        if payload.user_ids is None
        else sorted({int(uid) for uid in payload.user_ids if int(uid) in owned})
    )
    if not selected:
        return UnlockResult(ok=False, message="No matching credential to unlock")
    try:
        data = _proxy_mcp(
            service,
            token,
            "/unlock",
            body={
                "k_user": payload.k_user,
                "user_ids": selected,
                "ttl_seconds": payload.ttl_seconds,
            },
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise _upstream_http_exception(exc) from exc
        return UnlockResult(
            ok=False,
            message=f"MCP server rejected unlock ({exc.code}): {_http_error_detail(exc)}",
        )
    except (urllib.error.URLError, TimeoutError, OSError):
        return UnlockResult(
            ok=False, message="Could not reach this region's MCP server"
        )
    return UnlockResult(
        ok=bool(data.get("ok")),
        message="Unlocked"
        if data.get("ok")
        else str(data.get("error") or "Unlock failed"),
        credentials=int(data.get("credentials") or 0),
        expires_in=(
            int(data["expires_in"]) if data.get("expires_in") is not None else None
        ),
    )


@router.get("/unlock-status", response_model=UnlockStatusOut)
def unlock_status(
    token: str = Depends(get_bearer_token),
    _sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> UnlockStatusOut:
    """Report this region's MCP unlock state for the caller."""
    available, unlocked, expires_in, message = _aggregate_unlock_status(service, token)
    if not available:
        return UnlockStatusOut(
            available=False, message=message or "Could not reach any MCP server"
        )
    return UnlockStatusOut(
        available=True, unlocked=sorted(unlocked), expires_in=expires_in
    )


def _mcp_lock_all(service: AdminService, token: str) -> None:
    """Best-effort: drop every credential the caller unlocked in the region.

    Called after a passphrase change or reset so keys unlocked before the
    passphrase changed (possibly with TTL *forever*) stop being served.  The
    MCP server derives the owner from the token, so this can only lock the
    caller's own credentials.
    """
    try:
        _proxy_mcp(service, token, "/lock", body={"user_ids": None})
    except Exception as exc:  # noqa: BLE001 - locking is best-effort
        log.warning("Could not lock credentials after passphrase change: %s", exc)


@router.post("/lock", response_model=LockResult)
def lock(
    payload: LockRequest,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> LockResult:
    """Re-lock the caller's credentials in this region's MCP memory.

    Revoking an unlock is strictly safety-reducing, so MFA is not required;
    ``sub`` still comes from the verified token, so a caller can only lock
    their own credentials.  Omit ``user_ids`` to lock the whole session.
    """
    owned = {
        int(key["user_id"]) for key in service.list_keys(sub, include_pending=True)
    }
    if payload.user_ids is not None:
        selected = sorted({int(uid) for uid in payload.user_ids if int(uid) in owned})
        if not selected:
            return LockResult(
                ok=True, locked=0, message="No matching credential to lock"
            )
    else:
        selected = sorted(owned)
    try:
        data = _proxy_mcp(service, token, "/lock", body={"user_ids": selected})
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise _upstream_http_exception(exc) from exc
        return LockResult(
            ok=False,
            message=f"MCP server rejected lock ({exc.code}): {_http_error_detail(exc)}",
        )
    except (urllib.error.URLError, TimeoutError, OSError):
        return LockResult(ok=False, message="Could not reach this region's MCP server")
    return LockResult(
        ok=bool(data.get("ok")),
        locked=int(data.get("locked") or 0),
        message="Locked" if data.get("ok") else str(data.get("error") or "Lock failed"),
    )


@router.get("/keys", response_model=KeysOut)
def list_keys(
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
    include_pending: bool = False,
) -> KeysOut:
    """List the caller's region-bound keys and their unlock state.

    Unlock state is best-effort: when the regional MCP cannot be reached, keys
    are still returned and reported as locked.
    ``include_pending`` also returns credentials whose sealed password was
    cleared by a passphrase reset (``has_secret`` = ``False``).
    """
    keys = service.list_keys(sub, include_pending=include_pending)
    available, unlocked, _, message = _aggregate_unlock_status(service, token)
    return KeysOut(
        unlock_available=available,
        unlock_message=message,
        keys=[{**key, "unlocked": int(key["user_id"]) in unlocked} for key in keys],
    )


# -- master passphrase reset -------------------------------------------------


@router.post("/passphrase/change", response_model=PassphraseChangeResult)
def change_passphrase(
    payload: PassphraseChange,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> PassphraseChangeResult:
    """Re-encrypt every stored credential under a new master passphrase.

    The current passphrase (``old_k_user``) must verify; on success every
    credential the caller owns is decrypted and re-sealed with ``new_k_user``.
    Target database passwords are unchanged.  Any keys unlocked under the old
    passphrase are dropped best-effort so they stop being served.
    """
    count = service.change_passphrase(
        sub,
        old_k_user=_decode_k_user(payload.old_k_user),
        new_k_user=_decode_k_user(payload.new_k_user),
    )
    _mcp_lock_all(service, token)
    return PassphraseChangeResult(ok=True, credentials=count)


@router.post("/passphrase/reset", response_model=PassphraseResetResult)
def reset_passphrase(
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> PassphraseResetResult:
    """Reset the master passphrase after it was forgotten.

    Clears the caller's passphrase check blob and every sealed credential
    envelope they own.  The stored passwords are unrecoverable, so the caller
    re-registers each credential, one by one, under a new passphrase.  Any keys
    already unlocked are dropped best-effort so they stop being served.
    """
    cleared = service.reset_all_credentials(sub)
    _mcp_lock_all(service, token)
    return PassphraseResetResult(ok=True, cleared=cleared)


# -- connection test (declared before the /{db_id} routes) -------------------


@router.post("/connections/test", response_model=ConnectionTestResult)
def test_connection(
    payload: ConnectionTestRequest,
    token: str = Depends(get_bearer_token),
    _: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> ConnectionTestResult:
    """Try the supplied credentials through this region's MCP without saving.

    MFA is required because the probe reaches into the region's VPC.
    """
    return _probe(
        token,
        service,
        endpoint=payload.endpoint,
        port=payload.port,
        user_name=payload.user_name,
        password=payload.password,
        db_name=payload.db_name,
    )


@router.post("/connections/{db_id}/test", response_model=ConnectionTestResult)
def test_saved_connection(
    db_id: int,
    payload: ConnectionTestSavedRequest,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> ConnectionTestResult:
    """Test a saved connection using its stored credential, decrypted in-memory.

    MFA is required because the probe reaches into the region's VPC.
    """
    service.get_connection(sub, db_id)
    try:
        target = service.saved_target(sub, db_id, _decode_k_user(payload.k_user))
    except ConnectionTestError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    return _probe(
        token,
        service,
        **target,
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
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    verifier = _region_verifier(service, token)
    return service.create_connection(
        sub,
        db_name=payload.db_name,
        db_type=payload.db_type,
        endpoint=payload.endpoint,
        port=payload.port,
        description=payload.description or "",
        cluster_name=payload.cluster_name or "",
        region=service.region or "",
        is_public=payload.is_public,
        private_endpoint_id=payload.private_endpoint_id,
        user_name=payload.user_name,
        password=payload.password,
        user_description=payload.user_description,
        k_user=_decode_k_user(payload.k_user),
        verify=verifier,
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
        cluster_name=payload.cluster_name or "",
        region=service.region or "",
        is_public=payload.is_public,
        private_endpoint_id=payload.private_endpoint_id,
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
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    service.get_connection(sub, db_id)
    verifier = _region_verifier(service, token)
    return service.add_user(
        sub,
        db_id,
        user_name=payload.user_name,
        password=payload.password,
        description=payload.description,
        k_user=_decode_k_user(payload.k_user),
        verify=verifier,
    )


@router.put("/users/{user_id}", response_model=ConnectionUserOut)
def update_user(
    user_id: int,
    payload: ConnectionUserUpdate,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    k_user = _decode_k_user(payload.k_user) if payload.k_user else None
    verifier = None
    if payload.password:
        service.connection_for_user(sub, user_id)
        verifier = _region_verifier(service, token)
    return service.update_user(
        sub,
        user_id,
        user_name=payload.user_name,
        password=payload.password,
        description=payload.description,
        k_user=k_user,
        verify=verifier,
    )


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(
    user_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> None:
    service.delete_user(sub, user_id)
