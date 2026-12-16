"""Runtime configuration for the MCP admin backend.

All values come from the environment (``.env`` is loaded in :mod:`app.main`).
The meta-database connection itself reuses the same ``TIDB_*`` / ``YOMO_MCP_*``
variables as the MCP server, so the admin UI always writes to the same registry.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

#: OIDC discovery document of the authorization server (Keycloak realm `mcp`).
DEFAULT_DISCOVERY_URL = (
    "https://auth.tidbkit.com/realms/mcp/.well-known/openid-configuration"
)

_DISCOVERY_SUFFIX = "/.well-known/openid-configuration"

#: Browser origins used only for local development; production is same-origin.
DEFAULT_CORS_ORIGINS = [
    "http://localhost:5173",
]


def csv(value: str | None) -> list[str]:
    """Split a comma-separated value, dropping empty entries."""
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def bool_env(value: str | None, default: bool) -> bool:
    """Parse a boolean environment value, falling back to ``default``."""
    if value is None or value == "":
        return default
    return value.strip().lower() in ("true", "1", "yes", "on")


def derive_issuer_url(discovery_url: str) -> str:
    """Best-effort derivation of the issuer from a Keycloak discovery URL."""
    if discovery_url.endswith(_DISCOVERY_SUFFIX):
        return discovery_url[: -len(_DISCOVERY_SUFFIX)]
    return discovery_url


@dataclass(frozen=True)
class Settings:
    oidc_discovery_url: str
    issuer_url: str
    audience: str | None
    required_scopes: list[str] = field(default_factory=list)
    cors_origins: list[str] = field(default_factory=list)
    #: Internal Service Connect URL of this region's MCP listener.
    mcp_server_url: str | None = None
    #: AWS region served by this admin stack.
    region: str | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    #: Whether a credential write (save/rotate a DB password) must carry an
    #: MFA assertion (the token's ``amr`` claim lists a second factor such as
    #: ``otp``). MFA is enforced at login by Keycloak, so a login token
    #: satisfies this automatically.
    require_mfa: bool = True
    #: Accepted ``amr`` values (authentication method references), e.g. ``otp``.
    mfa_amr: list[str] = field(default_factory=lambda: ["otp"])
    #: Maximum age of the user's last interactive authentication for unlock.
    unlock_max_auth_age: int = 600
    #: Optional natural-language admin assistant (read-only). Disabled unless
    #: both ``chat_model`` and ``chat_api_key`` are set. Any OpenAI-compatible
    #: ``/chat/completions`` endpoint works via ``chat_base_url``.
    chat_model: str | None = None
    chat_api_key: str | None = None
    chat_base_url: str = "https://api.openai.com/v1"
    #: Whether the private-endpoint (AWS PrivateLink) feature is enabled in
    #: this region. When false the API returns 404 and the UI hides the panel.
    private_endpoints_enabled: bool = False
    #: Fallback plan code used when a user has no row in ``account_plans``.
    default_plan: str = "free"

    @property
    def chat_enabled(self) -> bool:
        """Whether the chat assistant is configured."""
        return bool(self.chat_model and self.chat_api_key)


def load_settings() -> Settings:
    discovery_url = os.getenv("MCP_ADMIN_OIDC_DISCOVERY_URL", DEFAULT_DISCOVERY_URL)
    issuer_url = os.getenv("MCP_ADMIN_ISSUER_URL") or derive_issuer_url(discovery_url)
    return Settings(
        oidc_discovery_url=discovery_url,
        issuer_url=issuer_url,
        audience=os.getenv("MCP_ADMIN_AUDIENCE") or None,
        required_scopes=csv(os.getenv("MCP_ADMIN_REQUIRED_SCOPES")),
        cors_origins=(
            csv(os.getenv("MCP_ADMIN_CORS_ORIGINS"))
            if "MCP_ADMIN_CORS_ORIGINS" in os.environ
            else list(DEFAULT_CORS_ORIGINS)
        ),
        mcp_server_url=os.getenv("MCP_ADMIN_MCP_SERVER_URL") or None,
        region=os.getenv("MCP_ADMIN_REGION") or None,
        host=os.getenv("MCP_ADMIN_HOST", "127.0.0.1"),
        port=int(os.getenv("MCP_ADMIN_PORT", "8000")),
        require_mfa=bool_env(os.getenv("MCP_ADMIN_REQUIRE_MFA"), True),
        mfa_amr=csv(os.getenv("MCP_ADMIN_MFA_AMR")) or ["otp"],
        unlock_max_auth_age=int(os.getenv("MCP_ADMIN_UNLOCK_MAX_AUTH_AGE", "600")),
        chat_model=os.getenv("MCP_ADMIN_CHAT_MODEL") or None,
        chat_api_key=os.getenv("MCP_ADMIN_CHAT_API_KEY") or None,
        chat_base_url=os.getenv("MCP_ADMIN_CHAT_BASE_URL", "https://api.openai.com/v1"),
        private_endpoints_enabled=bool_env(
            os.getenv("MCP_ADMIN_PRIVATE_ENDPOINTS_ENABLED"), False
        ),
        default_plan=os.getenv("MCP_ADMIN_DEFAULT_PLAN", "free"),
    )
