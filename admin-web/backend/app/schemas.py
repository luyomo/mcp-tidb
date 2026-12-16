"""Request / response models for the admin API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ConnectionBase(BaseModel):
    cluster_name: str | None = Field(
        "", description="Logical cluster name (human readable), for the admin UI"
    )
    db_name: str = Field(..., description="Target database name")
    db_type: str = Field("tidb", description="Target database type, e.g. tidb / mysql")
    endpoint: str = Field(..., description="Hostname or IP of the target database")
    port: int = Field(4000, description="TCP port of the target database")
    description: str | None = Field("", description="Human readable description")
    region: str = Field(
        "",
        description="Deployment region assigned by the server; client input is ignored",
    )
    is_public: bool = Field(
        False,
        description="True when the endpoint is reachable from any region "
        "(a public endpoint); False when it is private and only reachable from "
        "``region``",
    )
    private_endpoint_id: int | None = Field(
        None,
        description="private_endpoints.id to reach the cluster over PrivateLink. "
        "When set the endpoint host must match one of the endpoint's private DNS "
        "names and ``is_public`` is forced to false.",
    )


class ConnectionCreate(ConnectionBase):
    user_name: str = Field(..., description="Database user used to reach the target")
    password: str = Field(..., description="Password for `user_name`")
    k_user: str = Field(
        ...,
        description="base64-encoded K_user, derived client-side from the master "
        "passphrase via Argon2id",
    )
    user_description: str = Field("", description="Description for the credential")


class ConnectionUpdate(ConnectionBase):
    pass


class ConnectionOut(ConnectionBase):
    id: int
    sub: str
    private_endpoint_id: int | None = None


class ConnectionUserCreate(BaseModel):
    user_name: str
    password: str
    k_user: str = Field(..., description="base64-encoded K_user derived client-side")
    description: str = ""


class ConnectionUserUpdate(BaseModel):
    """Partial update; omit a field (``None``) to leave it unchanged."""

    user_name: str | None = None
    password: str | None = None
    k_user: str | None = Field(
        None, description="Required when ``password`` is set: base64 K_user"
    )
    description: str | None = None


class ConnectionUserOut(BaseModel):
    id: int
    pt_id: int
    user_name: str
    description: str | None = ""


class Argon2SaltOut(BaseModel):
    """Per-user Argon2id salt used to derive ``K_user`` in the browser."""

    argon2_salt: str


class PassphraseVerify(BaseModel):
    """``K_user`` to verify against the stored passphrase check blob."""

    k_user: str = Field(
        ..., description="base64-encoded K_user derived client-side from the passphrase"
    )


class PassphraseVerifyOut(BaseModel):
    ok: bool


class ConnectionTestRequest(ConnectionBase):
    user_name: str
    password: str


class ConnectionTestSavedRequest(BaseModel):
    """``K_user`` used to decrypt a saved credential for an on-demand test."""

    k_user: str = Field(
        ..., description="base64-encoded K_user derived client-side from the passphrase"
    )


class ConnectionTestResult(BaseModel):
    ok: bool
    message: str
    server_version: str | None = None


class UnlockRequest(BaseModel):
    """``K_user`` used to unlock the caller's credentials on the MCP server."""

    k_user: str = Field(
        ..., description="base64-encoded K_user derived client-side from the passphrase"
    )
    user_ids: list[int] | None = Field(
        None,
        description="Credential ids to unlock; omit to unlock every credential owned",
    )
    ttl_seconds: int | None = Field(
        None,
        ge=0,
        description="Absolute seconds before the unlock auto-locks; omit or 0 for "
        "forever (5 min / 1 hour / 1 day / forever)",
    )


class UnlockResult(BaseModel):
    """Outcome of proxying an unlock to the MCP server."""

    ok: bool
    message: str | None = None
    credentials: int | None = None
    expires_in: int | None = None


class UnlockStatusOut(BaseModel):
    """Which credentials are currently unlocked in the MCP server's memory."""

    available: bool
    unlocked: list[int] = Field(default_factory=list)
    expires_in: int | None = None
    message: str | None = None


class LockRequest(BaseModel):
    """Credentials to re-lock; omit ``user_ids`` to drop the whole session."""

    user_ids: list[int] | None = Field(
        None,
        description="Credential ids to re-lock; omit to lock every credential owned",
    )


class LockResult(BaseModel):
    """Outcome of revoking the caller's in-RAM unlock state."""

    ok: bool
    locked: int = 0
    message: str | None = None


class KeyOut(BaseModel):
    """One credential (key) and the connection profile it belongs to."""

    user_id: int
    pt_id: int
    user_name: str
    description: str | None = ""
    cluster_name: str | None = ""
    db_name: str
    db_type: str
    endpoint: str
    port: int
    region: str = ""
    is_public: bool = False
    unlocked: bool = False
    #: ``False`` when the sealed password was cleared by a passphrase reset and
    #: the credential still needs re-registration.
    has_secret: bool = True


class KeysOut(BaseModel):
    """The caller's keys plus whether the MCP unlock state could be read."""

    unlock_available: bool
    #: Why the unlock state is unavailable (R24): an auth rejection or an
    #: unreachable server.  ``None`` when the state was read successfully.
    unlock_message: str | None = None
    keys: list[KeyOut] = Field(default_factory=list)


class PassphraseChange(BaseModel):
    """Rotate the master passphrase, re-encrypting every stored credential."""

    old_k_user: str = Field(
        ..., description="base64-encoded K_user of the current passphrase"
    )
    new_k_user: str = Field(
        ..., description="base64-encoded K_user of the new passphrase"
    )


class PassphraseChangeResult(BaseModel):
    """Outcome of re-encrypting every credential under a new passphrase."""

    ok: bool
    credentials: int = 0


class PassphraseResetResult(BaseModel):
    """Outcome of a forgotten-passphrase reset (cleared credential envelopes)."""

    ok: bool
    cleared: int = 0


class IdentityOut(BaseModel):
    sub: str


# -- API keys (generic typed credential pattern) -----------------------------


class ApiKeyBase(BaseModel):
    name: str = Field(..., description="Human readable key name, unique per owner")
    kind: str = Field(
        "generic", description="Key kind/provider, e.g. tidbcloud / openai / generic"
    )
    key_id: str = Field(
        "", description="Optional public key id (e.g. cloud public key / access key id)"
    )
    description: str = Field("", description="Human readable description")


class ApiKeyCreate(ApiKeyBase):
    secret: str = Field(..., description="The API key / secret to seal")
    k_user: str = Field(
        ...,
        description="base64-encoded K_user derived client-side from the master "
        "passphrase via Argon2id",
    )


class ApiKeyUpdate(BaseModel):
    """Partial update; omit a field (``None``) to leave it unchanged."""

    name: str | None = None
    kind: str | None = Field(
        None, description="AAD-bound; changing it requires re-entering the secret"
    )
    key_id: str | None = None
    description: str | None = None
    secret: str | None = Field(
        None, description="Set to rotate the sealed secret (requires ``k_user``)"
    )
    k_user: str | None = Field(
        None, description="Required when ``secret`` is set: base64-encoded K_user"
    )


class ApiKeyOut(ApiKeyBase):
    id: int
    sub: str
    #: ``False`` when the sealed secret was cleared by a passphrase reset and
    #: the key still needs re-registration.
    has_secret: bool = True


# -- AG-UI chat assistant -----------------------------------------------------


class AgUiRunInput(BaseModel):
    """One AG-UI run request (``RunAgentInput``).

    Only the fields the assistant reads are modelled; the rest of the envelope
    is ignored so future protocol additions do not break the endpoint.
    """

    model_config = ConfigDict(extra="ignore")

    threadId: str = ""
    runId: str = ""
    messages: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)
    state: Any = None
    forwardedProps: Any = None
    resume: list[dict[str, Any]] | None = None


# -- Private endpoints (AWS PrivateLink) --------------------------------------


class PrivateEndpointOut(BaseModel):
    id: int
    display_name: str
    cluster_type: str
    service_name: str
    state: str
    vpce_id: str | None = None
    private_dns_names: list[str] = Field(default_factory=list)
    az_count: int | None = None
    error_message: str | None = None
    kind: str
    used_by: int = 0
    requested_at: str | None = None
    ready_at: str | None = None


class PrivateEndpointCreate(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=255)
    cluster_type: str = Field(
        ...,
        description="Cluster tier: essential | dedicated | premium (starter uses the shared endpoint)",
    )
    service_name: str = Field(
        ...,
        pattern=r"^com\.amazonaws\.vpce\.[a-z0-9-]+\.vpce-svc-[0-9a-f]{17}$",
        description="TiDB Cloud endpoint service name, e.g. com.amazonaws.vpce.<region>.vpce-svc-...",
    )

    @field_validator("cluster_type")
    @classmethod
    def _check_cluster_type(cls, value: str) -> str:
        # "starter" is accepted here so ``create_private_endpoint`` can return
        # its specific 403 ("use the shared endpoint"); anything else is a 400.
        allowed = {"essential", "dedicated", "premium", "starter"}
        if value not in allowed:
            raise ValueError(f"cluster_type must be one of {sorted(allowed)}")
        return value


class PrivateEndpointOptions(BaseModel):
    """What the UI needs to render the create form and plan usage."""

    region: str
    plan: str
    limit: int
    used: int
    allowed_cluster_types: list[str]
    shared_starter: dict[str, Any] | None = None
