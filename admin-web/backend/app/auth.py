"""OIDC bearer-token verification for the admin API.

The backend is an OAuth 2.0 resource server: it validates the Keycloak access
token the SPA sends as ``Authorization: Bearer`` against the realm's JWKS
(discovered through OIDC) and exposes the ``sub`` claim as the owner identity
used for every meta row.

This mirrors ``pytidb.ext.mcp.auth.OIDCTokenVerifier`` but stays free of the
``mcp`` SDK so the admin API only depends on FastAPI + PyJWT.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.request
from typing import Any, Sequence

import jwt
from jwt import PyJWKClient

from .config import Settings

log = logging.getLogger("mcp_admin.auth")

#: Some deployments (Cloudflare WAF) reject the default urllib agent with 403.
_HTTP_USER_AGENT = "mcp-admin-backend/1.0"


class OIDCVerifier:
    """Validate Keycloak access tokens against the issuer's JWKS.

    Discovery + JWKS are fetched lazily on the first token and cached, so
    constructing the verifier performs no network I/O.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        algorithms: Sequence[str] | None = None,
        leeway: int = 60,
        timeout: float = 10.0,
    ) -> None:
        self._discovery_url = settings.oidc_discovery_url
        self._audience = settings.audience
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
            log.info("Fetching OIDC discovery document: %s", self._discovery_url)
            request = urllib.request.Request(
                self._discovery_url, headers={"User-Agent": _HTTP_USER_AGENT}
            )
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                config = json.loads(response.read().decode("utf-8"))
            issuer = config.get("issuer")
            jwks_uri = config.get("jwks_uri")
            if not issuer or not jwks_uri:
                raise RuntimeError(
                    "OIDC discovery document is missing 'issuer' or 'jwks_uri'"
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

    def verify(self, token: str) -> dict[str, Any]:
        """Return the verified claims, raising on any validation failure."""
        self._load_config()
        assert self._jwks_client is not None
        signing_key = self._jwks_client.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=self._algorithms,
            audience=self._audience,
            issuer=self._issuer,
            leeway=self._leeway,
            options={"verify_aud": self._audience is not None},
        )
