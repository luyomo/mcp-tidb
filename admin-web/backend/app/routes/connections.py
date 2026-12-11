"""Connection profile + credential management endpoints.

Every endpoint is scoped to the authenticated caller (``sub``): a user can only
see and mutate the rows they own.
"""

from __future__ import annotations

import base64
import binascii
import json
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
from ..security import get_bearer_token, get_subject, get_subject_mfa
from ..service import AdminService, ConnectionTestError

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


def _proxy_mcp(
    request: Request,
    token: str,
    path: str,
    *,
    method: str = "POST",
    body: dict | None = None,
) -> dict:
    """Call the MCP server, replaying the caller's own bearer token.

    The browser never talks to the MCP origin directly (no CORS), so the admin
    API forwards the caller's access token and the MCP server derives the owner
    (``sub``) from it.  ``K_user`` is passed through unchanged and never stored.
    """
    target = request.app.state.settings.mcp_server_url
    if not target:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MCP server URL is not configured (set MCP_ADMIN_MCP_SERVER_URL)",
        )
    data = None if body is None else json.dumps(body).encode("utf-8")
    upstream = urllib.request.Request(
        f"{target.rstrip('/')}{path}",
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


@router.post("/unlock", response_model=UnlockResult)
def unlock(
    payload: UnlockRequest,
    request: Request,
    token: str = Depends(get_bearer_token),
    _sub: str = Depends(get_subject_mfa),
) -> UnlockResult:
    """Unlock the caller's credentials on the MCP server (proxy).

    ``user_ids`` selects which credentials to unlock; when omitted every
    credential the caller owns is unlocked.  ``ttl_seconds`` is the absolute
    window after which the unlock auto-locks (omit or 0 for forever).
    """
    try:
        data = _proxy_mcp(
            request,
            token,
            "/unlock",
            body={
                "k_user": payload.k_user,
                "user_ids": payload.user_ids,
                "ttl_seconds": payload.ttl_seconds,
            },
        )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", detail)
        except ValueError:
            pass
        return UnlockResult(
            ok=False, message=f"MCP server rejected unlock ({exc.code}): {detail}"
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return UnlockResult(ok=False, message=f"Could not reach the MCP server: {exc}")
    return UnlockResult(
        ok=bool(data.get("ok")),
        message="Unlocked" if data.get("ok") else data.get("error"),
        credentials=data.get("credentials"),
        expires_in=data.get("expires_in"),
    )


@router.post("/lock", response_model=LockResult)
def lock(
    payload: LockRequest,
    request: Request,
    token: str = Depends(get_bearer_token),
    _sub: str = Depends(get_subject),
) -> LockResult:
    """Lock the caller's credentials on the MCP server (proxy).

    Drops the derived inner keys from the MCP server's memory.  ``user_ids``
    selects which credentials to lock; when omitted every credential the caller
    owns is locked.
    """
    try:
        data = _proxy_mcp(request, token, "/lock", body={"user_ids": payload.user_ids})
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", detail)
        except ValueError:
            pass
        return LockResult(
            ok=False, message=f"MCP server rejected lock ({exc.code}): {detail}"
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return LockResult(ok=False, message=f"Could not reach the MCP server: {exc}")
    return LockResult(ok=bool(data.get("ok")), locked=data.get("locked"))


@router.get("/unlock-status", response_model=UnlockStatusOut)
def unlock_status(
    request: Request,
    token: str = Depends(get_bearer_token),
    _sub: str = Depends(get_subject),
) -> UnlockStatusOut:
    """Report which of the caller's credentials are unlocked on the MCP server."""
    try:
        data = _proxy_mcp(request, token, "/unlock-status", method="GET")
    except HTTPException as exc:
        return UnlockStatusOut(available=False, message=str(exc.detail))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
        return UnlockStatusOut(
            available=False, message=f"Could not reach the MCP server: {exc}"
        )
    return UnlockStatusOut(
        available=True,
        unlocked=[int(item) for item in data.get("unlocked", [])],
        expires_in=data.get("expires_in"),
    )


@router.get("/keys", response_model=KeysOut)
def list_keys(
    request: Request,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
    include_pending: bool = False,
) -> KeysOut:
    """List the caller's keys, each with its connection profile and unlock state.

    The unlock state is read from the MCP server and is best-effort: when it
    cannot be reached the keys are still returned, all reported as locked.
    ``include_pending`` also returns credentials whose sealed password was
    cleared by a passphrase reset (``has_secret`` = ``False``).
    """
    keys = service.list_keys(sub, include_pending=include_pending)
    unlocked: set[int] = set()
    available = False
    try:
        data = _proxy_mcp(request, token, "/unlock-status", method="GET")
        unlocked = {int(item) for item in data.get("unlocked", [])}
        available = True
    except Exception:  # noqa: BLE001 - status is best-effort, keys still list
        available = False
    return KeysOut(
        unlock_available=available,
        keys=[{**key, "unlocked": int(key["user_id"]) in unlocked} for key in keys],
    )


# -- master passphrase reset -------------------------------------------------


def _mcp_lock_all(request: Request, token: str) -> None:
    """Best-effort: drop the caller's live unlock keys on the MCP server.

    Re-sealing (change) or clearing (reset) the envelopes makes any keys the
    MCP server already holds stale, so they are dropped.  Failures are ignored:
    the meta-database change has already been applied.
    """
    try:
        _proxy_mcp(request, token, "/lock", body={"user_ids": None})
    except Exception:  # noqa: BLE001 - best-effort; never fail the reset
        pass


@router.post("/passphrase/change", response_model=PassphraseChangeResult)
def change_passphrase(
    payload: PassphraseChange,
    request: Request,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> PassphraseChangeResult:
    """Re-encrypt every stored credential under a new master passphrase.

    The current passphrase (``old_k_user``) must verify; on success every
    credential the caller owns is decrypted and re-sealed with ``new_k_user``.
    Target database passwords are unchanged.
    """
    count = service.change_passphrase(
        sub,
        old_k_user=_decode_k_user(payload.old_k_user),
        new_k_user=_decode_k_user(payload.new_k_user),
    )
    _mcp_lock_all(request, token)
    return PassphraseChangeResult(ok=True, credentials=count)


@router.post("/passphrase/reset", response_model=PassphraseResetResult)
def reset_passphrase(
    request: Request,
    token: str = Depends(get_bearer_token),
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> PassphraseResetResult:
    """Reset the master passphrase after it was forgotten.

    Clears the caller's passphrase check blob and every sealed credential
    envelope they own.  The stored passwords are unrecoverable, so the caller
    re-registers each credential, one by one, under a new passphrase.
    """
    cleared = service.reset_all_credentials(sub)
    _mcp_lock_all(request, token)
    return PassphraseResetResult(ok=True, cleared=cleared)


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


@router.post("/connections/{db_id}/test", response_model=ConnectionTestResult)
def test_saved_connection(
    db_id: int,
    payload: ConnectionTestSavedRequest,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> ConnectionTestResult:
    """Test a saved connection using its stored credential, decrypted in-memory."""
    try:
        version = service.test_saved_connection(
            sub, db_id, _decode_k_user(payload.k_user)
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
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.create_connection(
        sub,
        db_name=payload.db_name,
        db_type=payload.db_type,
        endpoint=payload.endpoint,
        port=payload.port,
        description=payload.description or "",
        cluster_name=payload.cluster_name or "",
        user_name=payload.user_name,
        password=payload.password,
        user_description=payload.user_description,
        k_user=_decode_k_user(payload.k_user),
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
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    return service.add_user(
        sub,
        db_id,
        user_name=payload.user_name,
        password=payload.password,
        description=payload.description,
        k_user=_decode_k_user(payload.k_user),
    )


@router.put("/users/{user_id}", response_model=ConnectionUserOut)
def update_user(
    user_id: int,
    payload: ConnectionUserUpdate,
    sub: str = Depends(get_subject_mfa),
    service: AdminService = Depends(get_service),
) -> dict:
    k_user = _decode_k_user(payload.k_user) if payload.k_user else None
    return service.update_user(
        sub,
        user_id,
        user_name=payload.user_name,
        password=payload.password,
        description=payload.description,
        k_user=k_user,
    )


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(
    user_id: int,
    sub: str = Depends(get_subject),
    service: AdminService = Depends(get_service),
) -> None:
    service.delete_user(sub, user_id)
