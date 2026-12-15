"""OAuth 2.0 / OIDC authentication and authorization for the yomo MCP server.

The MCP server acts as an OAuth 2.0 **Resource Server** (RFC 9728) while Keycloak
acts as the **Authorization Server**.  Access tokens issued by Keycloak are
validated locally against the realm's JWKS (discovered through OIDC), and every
tool declares the permissions that grant access to it.

A permission is satisfied by *either* an OAuth scope in the ``scope`` claim *or* a
Keycloak role (``realm_access.roles`` / ``resource_access.<client>.roles``), so the
same checks work for scope- and role-based Keycloak setups.

Configuration is read from the environment (``.env`` is loaded by ``server.py``):

``YOMO_MCP_OIDC_DISCOVERY_URL``
    OIDC discovery document of the authorization server.  Defaults to the TiDB
    Cloud Keycloak realm.

``YOMO_MCP_ISSUER_URL``
    Authorization server issuer (the token ``iss`` claim).  Derived from the
    discovery URL by default.

``YOMO_MCP_RESOURCE_URL``
    Public URL of this MCP server, used as the OAuth resource identifier.  Setting
    it enables authentication; leaving it unset runs the server unauthenticated.

``YOMO_MCP_AUDIENCE``
    Optional expected ``aud`` claim.  When unset the audience is not verified.

``YOMO_MCP_REQUIRED_SCOPES``
    Optional comma-separated scopes required on every request, advertised as
    ``scopes_supported`` in the protected-resource metadata.

``YOMO_MCP_TOOL_PERMISSIONS``
    Optional per-tool permission overrides, ``tool=perm1|perm2;tool2=perm``.
    Entries override the defaults declared on each tool.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import threading
import urllib.request
from typing import Any, Callable, Sequence

import anyio
import jwt
from jwt import PyJWKClient

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError

log = logging.getLogger("yomo_mcp_server.auth")

DEFAULT_DISCOVERY_URL = (
    "https://auth.tidbkit.com/realms/mcp/.well-known/openid-configuration"
)

_DISCOVERY_SUFFIX = "/.well-known/openid-configuration"

#: Outbound ``User-Agent`` for authorization-server requests.  Some deployments
#: (e.g. behind Cloudflare's WAF) reject the default ``Python-urllib`` agent with
#: HTTP 403, which would break OIDC discovery and JWKS retrieval.
_HTTP_USER_AGENT = "yomo-mcp-server/1.0"

#: Permissions used by the default tool matrix below.
READ = "tidb-mcp:read"
WRITE = "tidb-mcp:write"
ADMIN = "tidb-mcp:admin"


def derive_issuer_url(discovery_url: str) -> str:
    """Best-effort derivation of the issuer from a Keycloak discovery URL."""
    if discovery_url.endswith(_DISCOVERY_SUFFIX):
        return discovery_url[: -len(_DISCOVERY_SUFFIX)]
    return discovery_url


def split_csv(value: str | None) -> list[str]:
    """Split a comma-separated environment value, dropping empty entries."""
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_tool_permissions(value: str | None) -> dict[str, tuple[str, ...]]:
    """Parse ``YOMO_MCP_TOOL_PERMISSIONS`` into a tool -> permissions mapping."""
    permissions: dict[str, tuple[str, ...]] = {}
    if not value:
        return permissions
    for entry in value.split(";"):
        entry = entry.strip()
        if not entry:
            continue
        tool, sep, perms = entry.partition("=")
        if not sep:
            raise ValueError(
                "Invalid YOMO_MCP_TOOL_PERMISSIONS entry, expected 'tool=perm1|perm2': "
                f"{entry!r}"
            )
        permissions[tool.strip()] = tuple(
            p.strip() for p in perms.split("|") if p.strip()
        )
    return permissions


def build_auth_settings(
    *,
    issuer_url: str,
    resource_url: str,
    required_scopes: Sequence[str] | None = None,
) -> AuthSettings:
    """Build the SDK ``AuthSettings`` for this resource server.

    ``validate_token_resource`` is disabled: Keycloak stamps the client into the
    ``aud`` claim rather than the resource indicator, so the token's audience is
    verified inside :class:`OIDCTokenVerifier` (when ``YOMO_MCP_AUDIENCE`` is set)
    instead of by the SDK's bearer middleware.
    """
    return AuthSettings(
        issuer_url=issuer_url,
        resource_server_url=resource_url,
        required_scopes=list(required_scopes) if required_scopes else None,
        validate_token_resource=False,
    )


class OIDCTokenVerifier:
    """Validate Keycloak access tokens against the issuer's JWKS.

    Implements the SDK ``TokenVerifier`` protocol.  The OIDC discovery document and
    the JWK set are fetched lazily on the first token and cached, so constructing
    the verifier performs no network I/O.
    """

    def __init__(
        self,
        discovery_url: str,
        *,
        audience: str | None = None,
        reject_audience: str | None = None,
        algorithms: Sequence[str] | None = None,
        leeway: int = 60,
        timeout: float = 10.0,
    ) -> None:
        self.discovery_url = discovery_url
        self.audience = audience
        self.reject_audience = reject_audience
        self._algorithms = list(algorithms) if algorithms else ["RS256"]
        self._leeway = leeway
        self._timeout = timeout
        self._lock = threading.Lock()
        self._issuer: str | None = None
        self._jwks_client: PyJWKClient | None = None

    def _load_config(self) -> None:
        if self._jwks_client is not None:
            return
        with self._lock:
            if self._jwks_client is not None:
                return
            log.info("Fetching OIDC discovery document: %s", self.discovery_url)
            request = urllib.request.Request(
                self.discovery_url, headers={"User-Agent": _HTTP_USER_AGENT}
            )
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                config = json.loads(response.read().decode("utf-8"))
            issuer = config.get("issuer")
            jwks_uri = config.get("jwks_uri")
            if not issuer or not jwks_uri:
                raise RuntimeError(
                    "OIDC discovery document is missing 'issuer' or 'jwks_uri': "
                    f"{self.discovery_url}"
                )
            self._issuer = issuer
            self._jwks_client = PyJWKClient(
                jwks_uri,
                cache_keys=True,
                lifespan=300,
                timeout=self._timeout,
                headers={"User-Agent": _HTTP_USER_AGENT},
            )
            log.info("OIDC ready: issuer=%s jwks_uri=%s", issuer, jwks_uri)

    async def verify_token(self, token: str) -> AccessToken | None:
        """Verify a bearer token, returning ``None`` when it is not acceptable."""
        try:
            # JWKS lookup and signature checks are blocking; keep them off the loop.
            return await anyio.to_thread.run_sync(self._verify, token)
        except Exception as exc:
            log.warning("Rejected token (cause=%s)", type(exc).__name__)
            return None

    def _verify(self, token: str) -> AccessToken | None:
        self._load_config()
        assert self._jwks_client is not None
        signing_key = self._jwks_client.get_signing_key_from_jwt(token)
        claims: dict[str, Any] = jwt.decode(
            token,
            signing_key.key,
            algorithms=self._algorithms,
            audience=self.audience,
            issuer=self._issuer,
            leeway=self._leeway,
            options={"verify_aud": self.audience is not None},
        )
        if self.reject_audience:
            audiences = claims.get("aud", [])
            if isinstance(audiences, str):
                audiences = [audiences]
            # Reject a token that carries the internal audience at all, not just
            # one whose *only* audience is internal: an admin SPA token also
            # carries e.g. "account", so `aud == {unlock}` would let it through
            # when YOMO_MCP_AUDIENCE (and therefore verify_aud) is unset.
            if self.reject_audience in audiences:
                raise jwt.InvalidAudienceError(
                    "token carries the internal unlock audience"
                )
        return AccessToken(
            token=token,
            client_id=_client_id(claims),
            scopes=_permissions(claims),
            expires_at=claims.get("exp"),
            resource=_resource(claims),
            subject=claims.get("sub"),
            claims=claims,
        )


def _client_id(claims: dict[str, Any]) -> str:
    for key in ("azp", "client_id"):
        value = claims.get(key)
        if isinstance(value, str) and value:
            return value
    aud = claims.get("aud")
    if isinstance(aud, str):
        return aud
    if isinstance(aud, list) and aud:
        return str(aud[0])
    return str(claims.get("sub", "unknown"))


def _resource(claims: dict[str, Any]) -> str | None:
    aud = claims.get("aud")
    return aud if isinstance(aud, str) else None


def _permissions(claims: dict[str, Any]) -> list[str]:
    """Merge OAuth scopes and Keycloak roles into one permission set."""
    permissions: set[str] = set()

    scope = claims.get("scope")
    if isinstance(scope, str):
        permissions.update(scope.split())
    elif isinstance(scope, list):
        permissions.update(str(item) for item in scope)

    realm_access = claims.get("realm_access")
    if isinstance(realm_access, dict):
        permissions.update(str(role) for role in realm_access.get("roles", []) or [])

    resource_access = claims.get("resource_access")
    if isinstance(resource_access, dict):
        for client in resource_access.values():
            if isinstance(client, dict):
                permissions.update(str(role) for role in client.get("roles", []) or [])

    return sorted(permissions)


# Tool permission enforcement
_enforcement_enabled = False
_tool_permission_overrides: dict[str, tuple[str, ...]] = {}


def configure_permissions(
    *,
    enabled: bool,
    overrides: dict[str, tuple[str, ...]] | None = None,
) -> None:
    """Enable/disable per-tool permission checks and apply configuration overrides."""
    global _enforcement_enabled
    _enforcement_enabled = enabled
    if overrides:
        _tool_permission_overrides.update(overrides)


def _granted_permissions() -> set[str]:
    token = get_access_token()
    return set(token.scopes) if token else set()


def current_subject() -> str | None:
    """Return the stable identifier (``sub`` claim) of the authenticated caller.

    Returns ``None`` on the unauthenticated stdio transport.
    """
    token = get_access_token()
    if token is None:
        return None
    return token.subject or token.claims.get("sub")


def require_permissions(*permissions: str) -> Callable:
    """Allow a tool only when the caller holds at least one of ``permissions``.

    The check is a no-op while enforcement is disabled (stdio transport, or when
    ``YOMO_MCP_RESOURCE_URL`` is unset).  ``YOMO_MCP_TOOL_PERMISSIONS`` can override
    the required permissions for a tool by name.
    """

    def decorator(fn: Callable) -> Callable:
        tool_name = fn.__name__

        def _check() -> None:
            required = _tool_permission_overrides.get(tool_name, permissions)
            if _enforcement_enabled and required:
                if not _granted_permissions().intersection(required):
                    raise ToolError(
                        f"Permission denied for tool '{tool_name}': "
                        f"requires one of {', '.join(required)}."
                    )

        # Preserve async tools.  The SDK decides whether to await a tool by
        # inspecting the registered callable, so a plain ``def`` wrapper around an
        # ``async def`` would be treated as synchronous and its coroutine never
        # awaited.  Mirror the wrapped function's async-ness instead.
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                _check()
                return await fn(*args, **kwargs)

            return async_wrapper

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            _check()
            return fn(*args, **kwargs)

        return wrapper

    return decorator
