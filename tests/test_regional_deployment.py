"""Security-critical unit tests for the regional deployment change.

These tests run without a live TiDB or any AWS resource: the MCP internal routes
are exercised with an in-memory RSA key and a stubbed JWKS, and the admin
dependencies with a fake request.  They cover the items the review
``docs/review/regional-deployment-review.json`` (finding R12) calls out:

* the public listener does not expose the internal routes;
* the internal verifier enforces the unlock audience, ``amr`` and ``auth_time``;
* the public verifier rejects any token carrying the unlock audience;
* the meta store filters connections by region;
* a ``deployment_info`` mismatch aborts startup;
* ``/test-connection`` restricts the target host/port (probe hardening);
* the admin MFA / fresh-auth dependencies behave as specified.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import io
import ipaddress
import os
import signal
import sys
import time
import types
import urllib.error
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient

import pytidb.ext.mcp.server as server
from pytidb.ext.mcp.auth import OIDCTokenVerifier
from pytidb.ext.mcp.store import MetaStore

REPO_ROOT = Path(__file__).resolve().parents[1]
ADMIN_BACKEND = REPO_ROOT / "admin-web" / "backend"

UNLOCK_AUDIENCE = "tidb-mcp-unlock"
PUBLIC_AUDIENCE = "tidb-mcp-public"
ISSUER = "https://issuer.example/realms/mcp"


# --- fixtures / helpers ----------------------------------------------------


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def verifier_factory(rsa_key):
    """Build an ``OIDCTokenVerifier`` whose JWKS lookup is stubbed in memory."""

    def build(*, audience=None, reject_audience=None):
        verifier = OIDCTokenVerifier(
            "https://issuer.example/.well-known/openid-configuration",
            audience=audience,
            reject_audience=reject_audience,
        )
        verifier._issuer = ISSUER
        public_key = rsa_key.public_key()

        class _StubJWKClient:
            def get_signing_key_from_jwt(self, _token):
                return types.SimpleNamespace(key=public_key)

        verifier._jwks_client = _StubJWKClient()
        return verifier

    return build


def make_token(rsa_key, claims: dict) -> str:
    return jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": "test"})


def base_claims(**overrides) -> dict:
    claims = {
        "iss": ISSUER,
        "sub": "user-1",
        "aud": UNLOCK_AUDIENCE,
        "azp": "tidb-mcp-admin",
        "exp": int(time.time()) + 300,
        "iat": int(time.time()),
        "amr": ["pwd", "otp"],
        "auth_time": int(time.time()),
    }
    claims.update(overrides)
    return claims


def bearer_request(token: str | None = None) -> Request:
    """A minimal Starlette request that only carries the Authorization header."""
    headers = []
    if token:
        headers = [(b"authorization", f"Bearer {token}".encode())]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


@pytest.fixture(autouse=True)
def _restore_server_globals():
    """Snapshot and restore the module globals the tests monkey with."""
    enabled = server._internal_listener_enabled
    verifier = server._internal_token_verifier
    ready = server._regional_app_ready.is_set()
    yield
    server._internal_listener_enabled = enabled
    server._internal_token_verifier = verifier
    if ready:
        server._regional_app_ready.set()
    else:
        server._regional_app_ready.clear()


@pytest.fixture()
def internal_state(monkeypatch, verifier_factory):
    """Wire an unlock-audience verifier and mark the regional app ready."""
    verifier = verifier_factory(audience=UNLOCK_AUDIENCE)
    monkeypatch.setattr(server, "_internal_token_verifier", verifier)
    server._regional_app_ready.set()
    return verifier


# --- public listener hides the internal routes -----------------------------


def test_public_listener_hides_internal_routes():
    app = server.mcp.streamable_http_app(streamable_http_path="/mcp", host="127.0.0.1")
    # No context manager: the lifespan (and its DB connection) is not run.
    client = TestClient(app)
    for path in ("/unlock", "/unlock-status", "/test-connection", "/lock"):
        assert client.post(path).status_code == 404, path


# --- public verifier rejects the unlock audience ---------------------------


def test_public_verifier_rejects_unlock_audience(verifier_factory, rsa_key):
    verifier = verifier_factory(reject_audience=UNLOCK_AUDIENCE)
    token = make_token(rsa_key, base_claims(aud=[UNLOCK_AUDIENCE, "account"]))
    with pytest.raises(jwt.InvalidAudienceError):
        verifier._verify(token)


def test_public_verifier_accepts_mcp_client_token(verifier_factory, rsa_key):
    verifier = verifier_factory(reject_audience=UNLOCK_AUDIENCE)
    token = make_token(rsa_key, base_claims(aud="tidb-mcp-trae", amr=["pwd"]))
    access = verifier._verify(token)
    assert access is not None
    assert access.subject == "user-1"


# --- internal verifier: audience + amr + auth_time -------------------------


@pytest.mark.asyncio
async def test_internal_identity_requires_token(internal_state):
    sub, failure = await server._internal_identity(bearer_request())
    assert sub is None
    assert failure.status_code == 401


@pytest.mark.asyncio
async def test_internal_identity_rejects_wrong_audience(internal_state, rsa_key):
    token = make_token(rsa_key, base_claims(aud=PUBLIC_AUDIENCE))
    _, failure = await server._internal_identity(bearer_request(token))
    assert failure.status_code == 401


@pytest.mark.asyncio
async def test_internal_identity_requires_mfa(internal_state, rsa_key):
    token = make_token(rsa_key, base_claims(amr=["pwd"]))
    _, failure = await server._internal_identity(bearer_request(token))
    assert failure.status_code == 403


@pytest.mark.asyncio
async def test_internal_identity_requires_fresh_auth(internal_state, rsa_key):
    token = make_token(rsa_key, base_claims(auth_time=int(time.time()) - 10_000))
    _, failure = await server._internal_identity(bearer_request(token))
    assert failure.status_code == 403


@pytest.mark.asyncio
async def test_internal_identity_accepts_valid_token(internal_state, rsa_key):
    token = make_token(rsa_key, base_claims())
    sub, failure = await server._internal_identity(bearer_request(token))
    assert failure is None
    assert sub == "user-1"


# --- route-level: /lock and /test-connection opt-outs ----------------------


def _internal_app() -> Starlette:
    return Starlette(
        routes=[
            Route("/unlock", server.unlock_route, methods=["POST"]),
            Route("/unlock-status", server.unlock_status_route, methods=["GET"]),
            Route("/lock", server.lock_route, methods=["POST"]),
            Route("/test-connection", server.test_connection_route, methods=["POST"]),
        ]
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_lock_needs_no_mfa_or_freshness(internal_state, rsa_key):
    app = _internal_app()
    token = make_token(
        rsa_key, base_claims(amr=["pwd"], auth_time=int(time.time()) - 10_000)
    )
    client = TestClient(app)
    assert client.post("/lock", headers=_auth(token)).status_code == 200


def test_test_connection_requires_mfa(internal_state, rsa_key):
    app = _internal_app()
    token = make_token(rsa_key, base_claims(amr=["pwd"]))
    client = TestClient(app)
    resp = client.post(
        "/test-connection",
        headers=_auth(token),
        json={
            "endpoint": "10.0.0.5",
            "port": 4000,
            "user_name": "u",
            "password": "p",
            "db_name": "d",
        },
    )
    assert resp.status_code == 403


def test_test_connection_rejects_disallowed_port(internal_state, rsa_key):
    app = _internal_app()
    token = make_token(rsa_key, base_claims())
    client = TestClient(app)
    resp = client.post(
        "/test-connection",
        headers=_auth(token),
        json={
            "endpoint": "10.0.0.5",
            "port": 22,
            "user_name": "u",
            "password": "p",
            "db_name": "d",
        },
    )
    assert resp.status_code == 400


def test_test_connection_rejects_link_local(internal_state, rsa_key):
    app = _internal_app()
    token = make_token(rsa_key, base_claims())
    client = TestClient(app)
    resp = client.post(
        "/test-connection",
        headers=_auth(token),
        json={
            "endpoint": "169.254.169.254",
            "port": 4000,
            "user_name": "u",
            "password": "p",
            "db_name": "d",
        },
    )
    assert resp.status_code == 400


# --- probe target hardening (unit) -----------------------------------------


@pytest.mark.parametrize(
    "endpoint, port",
    [
        ("10.0.0.5", 22),  # port not in the allow-list
        ("169.254.169.254", 4000),  # link-local / EC2 metadata
        ("127.0.0.1", 4000),  # loopback
        ("localhost", 4000),  # loopback by name
        ("0.0.0.0", 4000),  # unspecified
    ],
)
def test_probe_target_rejected(endpoint, port):
    assert server._probe_target_error(endpoint, port) is not None


def test_probe_target_rejects_meta_db_host(monkeypatch):
    monkeypatch.setenv("TIDB_HOST", "gateway01.private.tidbcloud.com")
    assert (
        server._probe_target_error("gateway01.private.tidbcloud.com", 4000) is not None
    )


@pytest.mark.parametrize(
    "endpoint, port",
    [("10.0.0.5", 4000), ("10.0.0.5", 3306), ("gateway01.x.tidbcloud.com", 4000)],
)
def test_probe_target_accepted(endpoint, port):
    assert server._probe_target_error(endpoint, port) is None


# --- internal listener configuration ---------------------------------------


def test_internal_listener_disabled_on_port_zero(monkeypatch):
    monkeypatch.setattr(server, "INTERNAL_PORT", 0)
    assert server.configure_internal_listener() is False
    assert server._internal_token_verifier is None


def test_internal_listener_requires_region(monkeypatch):
    monkeypatch.setattr(server, "INTERNAL_PORT", 8081)
    monkeypatch.setattr(server, "REGION", "")
    with pytest.raises(RuntimeError, match="YOMO_MCP_REGION"):
        server.configure_internal_listener()


def test_internal_listener_requires_public_audience(monkeypatch):
    monkeypatch.setattr(server, "INTERNAL_PORT", 8081)
    monkeypatch.setattr(server, "REGION", "us-east-1")
    monkeypatch.setattr(server, "AUTH_ENABLED", True)
    monkeypatch.setattr(server, "UNLOCK_AUDIENCE", UNLOCK_AUDIENCE)
    monkeypatch.delenv("YOMO_MCP_AUDIENCE", raising=False)
    with pytest.raises(RuntimeError, match="YOMO_MCP_AUDIENCE"):
        server.configure_internal_listener()


def test_internal_listener_rejects_shared_audience(monkeypatch):
    monkeypatch.setattr(server, "INTERNAL_PORT", 8081)
    monkeypatch.setattr(server, "REGION", "us-east-1")
    monkeypatch.setattr(server, "AUTH_ENABLED", True)
    monkeypatch.setattr(server, "UNLOCK_AUDIENCE", UNLOCK_AUDIENCE)
    monkeypatch.setenv("YOMO_MCP_AUDIENCE", UNLOCK_AUDIENCE)
    with pytest.raises(RuntimeError, match="must differ"):
        server.configure_internal_listener()


def test_internal_listener_ok(monkeypatch):
    monkeypatch.setattr(server, "INTERNAL_PORT", 8081)
    monkeypatch.setattr(server, "REGION", "us-east-1")
    monkeypatch.setattr(server, "AUTH_ENABLED", True)
    monkeypatch.setattr(server, "UNLOCK_AUDIENCE", UNLOCK_AUDIENCE)
    monkeypatch.setenv("YOMO_MCP_AUDIENCE", PUBLIC_AUDIENCE)
    assert server.configure_internal_listener() is True
    assert server._internal_token_verifier.audience == UNLOCK_AUDIENCE


# --- region filter on the meta store ---------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def to_list(self):
        return self._rows


class _RecordingClient:
    def __init__(self):
        self.calls: list[tuple[str, dict | None]] = []

    def query(self, sql, params=None):
        self.calls.append((sql, params))
        return _FakeResult([])


def _meta_store(region):
    client = _RecordingClient()
    store = MetaStore(client, keyring=object(), unlock_store=object(), region=region)
    return store, client


def test_meta_store_filters_by_region():
    store, client = _meta_store("us-east-1")
    store.list_connections("user-1")
    sql, params = client.calls[-1]
    assert "region = :region OR is_public = 1" in sql
    assert params["region"] == "us-east-1"


def test_meta_store_without_region_has_no_clause():
    store, client = _meta_store(None)
    store.list_connections("user-1")
    sql, params = client.calls[-1]
    assert "region = :region" not in sql
    assert "region" not in params


# --- deployment_info mismatch aborts startup -------------------------------


@pytest.mark.asyncio
async def test_startup_aborts_on_region_mismatch(monkeypatch):
    class _DummyClient:
        def disconnect(self):
            return None

    class _FakeMetaStore:
        def __init__(self, client, region=None):
            pass

        def get_deployment_region(self):
            return "eu-west-1"

    monkeypatch.setattr(server, "connect_meta_client", lambda: _DummyClient())
    monkeypatch.setattr(server, "MetaStore", _FakeMetaStore)
    monkeypatch.setattr(server, "_internal_listener_enabled", True)
    monkeypatch.setattr(server, "REGION", "us-east-1")
    with pytest.raises(RuntimeError, match="region mismatch"):
        async with server.app_lifespan(None):
            pass


# --- admin MFA / fresh-auth dependencies -----------------------------------


@pytest.fixture(scope="module")
def admin_app_modules():
    sys.path.insert(0, str(ADMIN_BACKEND))
    try:
        import app.config as config  # noqa: PLC0415 - path set above
        import app.security as security  # noqa: PLC0415 - path set above
    finally:
        sys.path.remove(str(ADMIN_BACKEND))
    return types.SimpleNamespace(config=config, security=security)


@pytest.fixture(scope="module")
def admin_security(admin_app_modules):
    return admin_app_modules.security


def _admin_settings(admin_security, **overrides):
    settings = admin_security.Settings(
        oidc_discovery_url="https://issuer.example/discovery",
        issuer_url=ISSUER,
        audience=None,
    )
    return dataclasses.replace(settings, **overrides)


def _fake_request(admin_security, settings):
    return types.SimpleNamespace(
        app=types.SimpleNamespace(state=types.SimpleNamespace(settings=settings))
    )


def test_admin_token_satisfies_mfa(admin_security):
    settings = _admin_settings(admin_security)
    assert admin_security.token_satisfies_mfa({"amr": ["pwd", "otp"]}, settings)
    assert not admin_security.token_satisfies_mfa({"amr": ["pwd"]}, settings)


def test_admin_fresh_mfa_requires_mfa(admin_security):
    settings = _admin_settings(admin_security)
    request = _fake_request(admin_security, settings)
    claims = {"sub": "user-1", "amr": ["pwd"], "auth_time": int(time.time())}
    with pytest.raises(admin_security.HTTPException) as exc:
        admin_security.get_subject_fresh_mfa(request, claims)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == admin_security.MFA_REQUIRED_CODE


def test_admin_fresh_mfa_rejects_old_auth(admin_security):
    settings = _admin_settings(admin_security, unlock_max_auth_age=600)
    request = _fake_request(admin_security, settings)
    claims = {"sub": "user-1", "amr": ["otp"], "auth_time": int(time.time()) - 10_000}
    with pytest.raises(admin_security.HTTPException) as exc:
        admin_security.get_subject_fresh_mfa(request, claims)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == admin_security.AUTH_TOO_OLD_CODE


def test_admin_fresh_mfa_accepts_recent_otp_token(admin_security):
    settings = _admin_settings(admin_security)
    request = _fake_request(admin_security, settings)
    claims = {"sub": "user-1", "amr": ["otp"], "auth_time": int(time.time())}
    assert admin_security.get_subject_fresh_mfa(request, claims) == "user-1"


def test_admin_audience_loaded_from_env(admin_app_modules, monkeypatch):
    monkeypatch.setenv("MCP_ADMIN_AUDIENCE", UNLOCK_AUDIENCE)
    assert admin_app_modules.config.load_settings().audience == UNLOCK_AUDIENCE


# ===========================================================================
# Round 2 — tests for the reopened / new findings (R18, R07, R08, R10, R19, R20)
# ===========================================================================


def _free_port(exclude: set[int] | None = None) -> int:
    import socket as _socket

    exclude = exclude or set()
    for _ in range(50):
        probe = _socket.socket()
        try:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        finally:
            probe.close()
        if port not in exclude:
            return port
    raise RuntimeError("could not find a free TCP port")


async def _poll_http(url: str, *, attempts: int = 100):
    """GET ``url`` until it answers; used while a uvicorn listener warms up."""
    import httpx

    last_error: Exception | None = None
    async with httpx.AsyncClient() as client:
        for _ in range(attempts):
            try:
                return await client.get(url, timeout=1.0)
            except Exception as exc:  # noqa: BLE001 - not listening yet
                last_error = exc
                await asyncio.sleep(0.05)
    raise AssertionError(f"no HTTP response from {url}: {last_error!r}")


# --- R18: capture_signals must be a context manager (blocks any deployment) --


def test_uvicorn_uses_capture_signals_as_context_manager():
    """R18 root cause: uvicorn runs ``with self.capture_signals(): ...``.

    ``_NoSignalServer`` overrides ``capture_signals``; returning ``None`` (the
    old bug) makes the ``with`` raise TypeError and crash-loops every regional
    startup. Assert the installed uvicorn still calls it this way so the
    regression cannot silently reappear.
    """
    import inspect
    import uvicorn

    assert "with self.capture_signals()" in inspect.getsource(uvicorn.Server.serve)


@pytest.mark.asyncio
async def test_run_regional_http_servers_starts_and_shuts_down(monkeypatch):
    """R18 + R08: both listeners start, answer, and a shutdown request is clean.

    This actually starts ``run_regional_http_servers`` (the exact path R18 lived
    in): it builds ``_NoSignalServer`` and serves public + internal ports on one
    event loop. Before the fix it raised TypeError at startup. After a shutdown
    request (what SIGTERM triggers in production) the coroutine must return
    without the R08 "listener stopped unexpectedly" RuntimeError.
    """
    public_port = _free_port()
    internal_port = _free_port(exclude={public_port})
    monkeypatch.setattr(server, "INTERNAL_PORT", internal_port)
    server._regional_app_ready.set()

    from starlette.responses import JSONResponse as _JSON

    class _StubMCP:
        # The real public app runs app_lifespan (meta DB); this test targets the
        # two-listener startup/shutdown plumbing, so a trivial app is enough.
        settings = types.SimpleNamespace(log_level="info")

        def streamable_http_app(self, **_kwargs):
            async def _ok(_request):
                return _JSON({"ok": True})

            return Starlette(routes=[Route("/", _ok)])

    monkeypatch.setattr(server, "mcp", _StubMCP())

    task = asyncio.create_task(
        server.run_regional_http_servers(
            host="127.0.0.1", port=public_port, streamable_http_path="/mcp"
        )
    )
    try:
        internal = await _poll_http(f"http://127.0.0.1:{internal_port}/healthz")
        assert internal.status_code == 200
        public = await _poll_http(f"http://127.0.0.1:{public_port}/")
        assert public.status_code == 200

        # What SIGTERM does in production: the single installed handler sets
        # should_exit on both servers, and the coroutine must then return.
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, timeout=10)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert task.exception() is None


# --- R20: probe target DNS resolution + /lock None-vs-[] -------------------


def test_probe_target_rejects_name_resolving_to_loopback(monkeypatch):
    """R20: a DNS name that resolves to loopback must be refused, not allowed."""
    monkeypatch.setattr(
        server, "_resolve_addresses", lambda _host: [ipaddress.ip_address("127.0.0.1")]
    )
    assert server._probe_target_error("sneaky.example.com", 4000) is not None


def test_probe_target_rejects_name_resolving_to_meta_db(monkeypatch):
    monkeypatch.setenv("TIDB_HOST", "10.0.0.9")
    monkeypatch.setattr(
        server, "_resolve_addresses", lambda _host: [ipaddress.ip_address("10.0.0.9")]
    )
    assert server._probe_target_error("meta.example.com", 4000) is not None


def test_probe_target_accepts_name_resolving_to_public_address(monkeypatch):
    monkeypatch.delenv("TIDB_HOST", raising=False)
    monkeypatch.setattr(
        server, "_resolve_addresses", lambda _host: [ipaddress.ip_address("10.0.0.5")]
    )
    assert server._probe_target_error("db.internal", 4000) is None


class _FakeUnlockStore:
    def __init__(self):
        self.locked: list[int | None] = []

    def lock(self, sub, user_id=None):
        self.locked.append(user_id)
        return 1

    def evict_expired(self):
        return None

    def list_unlocked(self, sub):
        return []

    def remaining_seconds(self, sub):
        return None


def test_lock_with_empty_user_ids_locks_nothing(internal_state, rsa_key, monkeypatch):
    """R20: ``user_ids=[]`` selects no credentials (it must not lock them all)."""
    store = _FakeUnlockStore()
    monkeypatch.setattr(server, "get_unlock_store", lambda: store)
    client = TestClient(_internal_app())
    token = make_token(rsa_key, base_claims())
    resp = client.post("/lock", headers=_auth(token), json={"user_ids": []})
    assert resp.status_code == 200
    assert resp.json()["locked"] == 0
    assert store.locked == []


def test_lock_without_user_ids_locks_all(internal_state, rsa_key, monkeypatch):
    store = _FakeUnlockStore()
    monkeypatch.setattr(server, "get_unlock_store", lambda: store)
    client = TestClient(_internal_app())
    token = make_token(rsa_key, base_claims())
    resp = client.post("/lock", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["locked"] == 1
    assert store.locked == [None]  # whole-session lock


def test_lock_with_explicit_list_locks_selected(internal_state, rsa_key, monkeypatch):
    store = _FakeUnlockStore()
    monkeypatch.setattr(server, "get_unlock_store", lambda: store)
    client = TestClient(_internal_app())
    token = make_token(rsa_key, base_claims())
    resp = client.post("/lock", headers=_auth(token), json={"user_ids": [7, 9]})
    assert resp.status_code == 200
    assert store.locked == [7, 9]


# --- R19: docker-compose must not publish the internal listener -----------


def test_docker_compose_binds_internal_port_to_loopback():
    """R19: the internal unlock listener must bind 127.0.0.1, never 0.0.0.0."""
    text = (REPO_ROOT / "docker-compose.yml").read_text()
    assert "127.0.0.1:18084:8081" in text
    assert '"18084:8081"' not in text


# --- R07: rollout docs + new env vars are present -------------------------


def test_rollout_docs_and_env_cover_new_variables():
    compose = (REPO_ROOT / "docker-compose.yml").read_text()
    for var in (
        "YOMO_MCP_INTERNAL_PORT",
        "YOMO_MCP_REGION",
        "YOMO_MCP_UNLOCK_AUDIENCE",
        "YOMO_MCP_AUDIENCE",
    ):
        assert var in compose, var

    rollout = (REPO_ROOT / "deploy" / "terraform" / "README.md").read_text()
    assert "Rollout order" in rollout

    for env in ("us-east-1", "ap-northeast-1"):
        tfvars = (
            REPO_ROOT
            / "deploy"
            / "terraform"
            / "envs"
            / env
            / "terraform.tfvars.example"
        ).read_text()
        assert "YOMO_MCP_INTERNAL_PORT" in tfvars, env
        assert "YOMO_MCP_REGION" in tfvars, env
        assert "YOMO_MCP_AUDIENCE" in tfvars, env


# --- R21: Keycloak doc uses one shared audience + fixed clients -----------


def test_keycloak_doc_uses_shared_audience_and_fixed_clients():
    """R21: the doc must describe the live realm, not the old per-region design.

    One shared MCP audience on fixed clients, DCR disabled by a never-matching
    trusted host, the admin-only unlock mapper, and bare Web origins.
    """
    doc = (REPO_ROOT / "docs" / "keycloak-mcp-realm.md").read_text()
    # One shared audience for every region (the value every YOMO_MCP_AUDIENCE uses).
    assert "https://mcp.tidbkit.com" in doc
    # The old per-region default scope and per-region MCP audiences are gone.
    assert "mcp-resource-audience" not in doc
    assert "$REGION.tidbkit.com" not in doc
    # DCR is disabled through a trusted host (192.0.2.1, TEST-NET-1) that never
    # matches a real registration request.
    assert "192.0.2.1" in doc
    # The admin-only unlock audience mapper stays, on the access token.
    assert '"included.custom.audience": "tidb-mcp-unlock"' in doc
    # Web origins are bare origins with no path (redirect URIs keep the /* form).
    assert (
        '"webOrigins": ["http://localhost:5173", '
        '"https://mcp-admin-us-east-1.tidbkit.com", '
        '"https://mcp-admin-ap-northeast-1.tidbkit.com"]' in doc
    )
    # Fixed-client onboarding documented (DCR is off).
    assert "claude mcp add" in doc
    assert "--client-id" in doc and "--callback-port" in doc


# --- TLS for TiDB Cloud private endpoint hosts ------------------------------


def test_serverless_host_pattern_covers_private_endpoints():
    """Private endpoint hosts must get TLS like public ones (Starter rejects plaintext)."""
    from pytidb.utils import TIDB_SERVERLESS_HOST_PATTERN as pattern

    for host in (
        "gateway01.ap-northeast-1.prod.aws.tidbcloud.com",
        "gateway01.privatelink.us-east-1.prod.aws.tidbcloud.com",
        "gateway01-privatelink.us-east-1.prod.aws.tidbcloud.com",
    ):
        assert pattern.match(host), host
    for host in ("mydb.example.com", "127.0.0.1", "tidb.internal"):
        assert not pattern.match(host), host


# ===========================================================================
# Round 4 — tests for R23, R24, R25, R26, R27
# ===========================================================================


# --- R23: /unlock-status is read-only (no freshness), /unlock stays fresh ---


def test_unlock_status_needs_no_freshness_but_unlock_does(
    internal_state, rsa_key, monkeypatch
):
    """R23: a silently renewed token (stale ``auth_time``) must still read status.

    The admin SPA renews tokens without a new login, so ``auth_time`` stays put;
    requiring freshness on the read-only ``/unlock-status`` made every status
    call fail 10 minutes after login.  ``/unlock`` must still demand it.
    """
    store = _FakeUnlockStore()
    monkeypatch.setattr(server, "get_unlock_store", lambda: store)
    stale = make_token(rsa_key, base_claims(auth_time=int(time.time()) - 3600))
    client = TestClient(_internal_app())
    assert client.get("/unlock-status", headers=_auth(stale)).status_code == 200
    assert client.post("/unlock", headers=_auth(stale), json={}).status_code == 403


def test_unlock_status_still_requires_mfa(internal_state, rsa_key, monkeypatch):
    """R23 only relaxes freshness; ``/unlock-status`` stays MFA-gated."""
    monkeypatch.setattr(server, "get_unlock_store", lambda: _FakeUnlockStore())
    token = make_token(rsa_key, base_claims(amr=["pwd"]))
    client = TestClient(_internal_app())
    assert client.get("/unlock-status", headers=_auth(token)).status_code == 403


# --- R24: admin distinguishes an auth rejection from an outage ---------------


@pytest.fixture(scope="module")
def admin_connections():
    sys.path.insert(0, str(ADMIN_BACKEND))
    try:
        import app.routes.connections as connections  # noqa: PLC0415 - path set above
    finally:
        sys.path.remove(str(ADMIN_BACKEND))
    return connections


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="http://mcp-internal/unlock-status",
        code=code,
        msg="Forbidden",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


def test_aggregate_unlock_status_reports_auth_rejection(admin_connections, monkeypatch):
    """R24: an HTTPError is reported with the MCP reason, not as an outage."""

    def _raise(*_args, **_kwargs):
        raise _http_error(403, '{"error": "fresh authentication required"}')

    monkeypatch.setattr(admin_connections, "_proxy_mcp", _raise)
    available, unlocked, expires_in, message = (
        admin_connections._aggregate_unlock_status(object(), "token")
    )
    assert available is False
    assert unlocked == set()
    assert expires_in is None
    assert message is not None
    assert "403" in message
    assert "fresh authentication required" in message


def test_aggregate_unlock_status_reports_unreachable(admin_connections, monkeypatch):
    """R24: a connection error is still reported as an unreachable server."""

    def _raise(*_args, **_kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(admin_connections, "_proxy_mcp", _raise)
    _, _, _, message = admin_connections._aggregate_unlock_status(object(), "token")
    assert message == "Could not reach this region's MCP server"


# --- R25: machine-readable 401 codes + no silent SPA login loop -------------


def _fake_verifier_request(verifier):
    return types.SimpleNamespace(
        app=types.SimpleNamespace(state=types.SimpleNamespace(verifier=verifier))
    )


def _credentials(admin_security):
    return admin_security.HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="token"
    )


def test_admin_get_claims_reports_invalid_audience(admin_security):
    """R25: a wrong ``aud`` yields ``invalid_audience`` so the SPA stops looping."""

    def _verify(_token):
        raise jwt.exceptions.InvalidAudienceError("bad audience")

    request = _fake_verifier_request(types.SimpleNamespace(verify=_verify))
    with pytest.raises(admin_security.HTTPException) as exc:
        admin_security.get_claims(request, _credentials(admin_security))
    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == admin_security.INVALID_AUDIENCE_CODE


def test_admin_get_claims_reports_invalid_token(admin_security):
    """R25: any other verification failure yields the generic ``invalid_token``."""

    def _verify(_token):
        raise ValueError("expired")

    request = _fake_verifier_request(types.SimpleNamespace(verify=_verify))
    with pytest.raises(admin_security.HTTPException) as exc:
        admin_security.get_claims(request, _credentials(admin_security))
    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == admin_security.INVALID_TOKEN_CODE


def test_spa_redirects_at_most_once_on_persistent_401():
    """R25: the SPA guards against a silent Keycloak login loop."""
    client = (
        REPO_ROOT / "admin-web" / "frontend" / "src" / "api" / "client.ts"
    ).read_text()
    assert "hasRedirectedAfterUnauthorized" in client
    assert "markRedirectedAfterUnauthorized" in client
    assert "sessionStorage" in client

    mfa = (REPO_ROOT / "admin-web" / "frontend" / "src" / "auth" / "mfa.ts").read_text()
    assert "invalid_audience" in mfa
    assert "hasRedirectedAfterUnauthorized()" in mfa


def test_spa_offers_sign_in_again_and_routes_panel_401s():
    """R30: the hint has a working re-auth action and no panel bypasses the guard.

    The R25 flag stays in sessionStorage until a request succeeds, so after the
    operator fixes the audience mapper the tab must be able to fetch a new token
    in one click: the action clears the guard, drops the stale session
    (``removeUser``) and re-runs the login redirect.  The chat stream and the
    passphrase panel must funnel their 401s through the same guard instead of
    calling the bare redirect on every failure.
    """
    mfa = (REPO_ROOT / "admin-web" / "frontend" / "src" / "auth" / "mfa.ts").read_text()
    # One-click re-auth: clear the guard, sign out, redirect for a fresh token.
    assert "export function useSignInAgain" in mfa
    assert "clearUnauthorizedRedirectGuard" in mfa
    assert "removeUser()" in mfa
    assert "signinRedirect()" in mfa
    # The guard is a plain helper too, so the (non-hook) chat stream can reuse it.
    assert "export function guardUnauthorized" in mfa
    assert "export interface ApiErrorHandler" in mfa
    assert "needsSignIn" in mfa

    panel = (
        REPO_ROOT
        / "admin-web"
        / "frontend"
        / "src"
        / "components"
        / "PassphrasePanel.tsx"
    ).read_text()
    # Passphrase 401s go through the shared handler, not a bare redirect ...
    assert "onUnauthorized()" not in panel
    assert "handleError(err)" in panel
    assert "Sign in again" in panel

    chat = (
        REPO_ROOT / "admin-web" / "frontend" / "src" / "components" / "ChatPanel.tsx"
    ).read_text()
    # ... and the chat stream applies the guard on its own 401s.
    assert "guardUnauthorized" in chat
    assert "handleError(err)" in chat
    assert "useSignInAgain" in chat
    assert "Sign in again" in chat


# --- R26: cloudflared/internal clients redeploy on discovery-name change ----


def test_service_connect_redeploy_trigger_present():
    """R26: a discovery-name change redeploys cloudflared and each client, in order.

    ``triggers`` alone only makes the diff non-empty; ECS starts new tasks only
    when the update carries ForceNewDeployment, so ``force_new_deployment = true``
    must sit next to every trigger.  The redeploy is also ordered: the cloudflared
    module ``depends_on`` the service modules, and each client's
    ``service_connect_names`` references its server's ``internal_discovery_names``
    output, which orders the client after the server.
    """
    trigger = (
        "service_connect_names = sha1(jsonencode(sort(var.service_connect_names)))"
    )
    cloudflared_main = (
        REPO_ROOT / "deploy" / "terraform" / "modules" / "mcp-cloudflared" / "main.tf"
    ).read_text()
    service_main = (
        REPO_ROOT / "deploy" / "terraform" / "modules" / "mcp-service" / "main.tf"
    ).read_text()
    # Each redeployable service carries the trigger and pairs it with a force.
    for text in (cloudflared_main, service_main):
        assert "triggers = {" in text
        assert trigger in text
        assert "force_new_deployment = true" in text

    service_vars = (
        REPO_ROOT / "deploy" / "terraform" / "modules" / "mcp-service" / "variables.tf"
    ).read_text()
    assert 'variable "service_connect_names"' in service_vars

    for env in ("us-east-1", "ap-northeast-1"):
        env_main = (
            REPO_ROOT / "deploy" / "terraform" / "envs" / env / "main.tf"
        ).read_text()
        # cloudflared redeploys when any discovery name changes ...
        assert "local.all_discovery_names" in env_main, env
        # ... and only after the services it routes to exist.
        assert "depends_on = [module.service, module.service_client]" in env_main, env
        # Clients are ordered after the servers whose aliases they resolve.
        assert "module.service[server_name].internal_discovery_names" in env_main, env


# --- R27: example tfvars + placeholder validation ---------------------------


def test_tfvars_placeholder_validation_present():
    """R27: both envs reject any REPLACE placeholder in ``services.*`` at plan time."""
    for env in ("us-east-1", "ap-northeast-1"):
        text = (
            REPO_ROOT / "deploy" / "terraform" / "envs" / env / "variables.tf"
        ).read_text()
        assert "alltrue(flatten([" in text, env
        assert 'can(regex("REPLACE"' in text, env
        assert "REPLACE placeholder" in text, env


def test_tfvars_examples_match_the_live_region():
    """R27: examples deploy Docker Hub images, the shared audience, hyphenated host."""
    for env in ("us-east-1", "ap-northeast-1"):
        text = (
            REPO_ROOT
            / "deploy"
            / "terraform"
            / "envs"
            / env
            / "terraform.tfvars.example"
        ).read_text()
        assert "emaxchou/tidb-mcp:" in text, env
        assert "emaxchou/tidb-mcp-admin:" in text, env
        assert "REPLACE-TAG" not in text, env
        assert '"https://mcp.tidbkit.com"' in text, env
        assert "gateway01-privatelink." in text, env


# --- R32: Keycloak inventory and tfvars examples match the live setup --------


def test_keycloak_doc_marks_unconfirmed_clients_and_admin_host():
    """R32: unverified clients are marked "to create" and the live host is listed.

    The inventory must not present the fixed public MCP clients as existing when
    the reviewer could not confirm them, and it must list the non-regional
    ``https://mcp-admin.tidbkit.com`` host that is configured live.
    """
    doc = (REPO_ROOT / "docs" / "keycloak-mcp-realm.md").read_text()
    # (1) A maintainer TODO plus a "to create" marking for the unconfirmed clients.
    assert "TODO (maintainer)" in doc
    assert "Status: to create" in doc
    # (2) The live non-regional admin host is included (redirect + post-logout
    #     take the wildcard; the bare origin is used for CORS).
    assert "https://mcp-admin.tidbkit.com/*" in doc
    assert "`https://mcp-admin.tidbkit.com`" in doc


def test_tfvars_examples_use_the_starter_user_prefix():
    """R32: examples spell out TiDB Cloud Starter's ``<PREFIX>.mcp_meta`` user."""
    for env in ("us-east-1", "ap-northeast-1"):
        text = (
            REPO_ROOT
            / "deploy"
            / "terraform"
            / "envs"
            / env
            / "terraform.tfvars.example"
        ).read_text()
        assert '"<PREFIX>.mcp_meta"' in text, env
        assert '= "mcp_meta"' not in text, env


# --- R35: cross-user ownership gate ----------------------------------------


def _row(
    *,
    sub,
    user_id,
    pt_id,
    user_name="app",
    description="",
    cluster_name="c1",
    db_name="appdb",
    region="us-east-1",
    endpoint="h",
    port=4000,
    db_type="tidb",
):
    return {
        "sub": sub,
        "user_id": user_id,
        "pt_id": pt_id,
        "user_name": user_name,
        "description": description,
        "cluster_name": cluster_name,
        "db_name": db_name,
        "region": region,
        "endpoint": endpoint,
        "port": port,
        "db_type": db_type,
    }


def _profile(r):
    return {
        "id": r["pt_id"],
        "sub": r["sub"],
        "cluster_name": r["cluster_name"],
        "db_name": r["db_name"],
        "db_type": r["db_type"],
        "description": r["description"],
        "endpoint": r["endpoint"],
        "port": r["port"],
        "region": r["region"],
        "is_public": 0,
    }


class _FakeMeta:
    """MetaStore stand-in that enforces the sub ownership gate (R35)."""

    def __init__(self, rows):
        self._rows = rows
        self.seen_subs: list[object] = []

    def list_connections(self, sub=None):
        self.seen_subs.append(sub)
        return [_profile(r) for r in self._rows if sub is None or r["sub"] == sub]

    def get_connection(self, db_id, *, sub=None):
        self.seen_subs.append(sub)
        for r in self._rows:
            if r["pt_id"] == db_id and (sub is None or r["sub"] == sub):
                return _profile(r)
        return None

    def get_connection_user(self, user_id, *, sub=None):
        self.seen_subs.append(sub)
        for r in self._rows:
            if r["user_id"] == user_id and (sub is None or r["sub"] == sub):
                return {
                    "id": r["user_id"],
                    "pt_id": r["pt_id"],
                    "user_name": r["user_name"],
                    "description": r["description"],
                }
        return None

    def list_connection_users(self, db_id, *, sub=None):
        self.seen_subs.append(sub)
        return [
            {
                "id": r["user_id"],
                "pt_id": r["pt_id"],
                "user_name": r["user_name"],
                "description": r["description"],
            }
            for r in self._rows
            if r["pt_id"] == db_id and (sub is None or r["sub"] == sub)
        ]

    def list_keys(self, sub, *, include_pending=False):
        self.seen_subs.append(sub)
        return [
            {
                "user_id": r["user_id"],
                "pt_id": r["pt_id"],
                "user_name": r["user_name"],
                "description": r["description"],
                "cluster_name": r["cluster_name"],
                "db_name": r["db_name"],
                "db_type": r["db_type"],
            }
            for r in self._rows
            if r["sub"] == sub
        ]


class _FakeConnector:
    def __init__(self, user_id):
        self.user_id = user_id
        self.calls: list = []

    def show_databases(self):
        self.calls.append("show_databases")
        return [{"Database": "appdb"}]

    def show_tables(self):
        self.calls.append("show_tables")
        return ["t1"]

    def query(self, sql):
        self.calls.append(("query", sql))
        return [{"n": 1}]

    def execute(self, sqls):
        self.calls.append(("execute", sqls))
        return [{"ok": True}]

    def create_user(self, username, password):
        self.calls.append(("create_user", username))
        return f"prefix.{username}"

    def remove_user(self, username):
        self.calls.append(("remove_user", username))


class _FakeRegistry:
    """ConnectionRegistry stand-in mirroring the ``(sub, user_id)`` gate."""

    def __init__(self, meta):
        self._meta = meta
        self.connectors: dict = {}

    def _owned(self, sub, user_id):
        if self._meta.get_connection_user(user_id, sub=sub) is None:
            raise ValueError(f"No database user found with id {user_id}")
        return self.connectors.setdefault((sub, user_id), _FakeConnector(user_id))

    def get(self, sub, user_id):
        return self._owned(sub, user_id)

    def switch_database(self, sub, user_id, db_name):
        return self._owned(sub, user_id)


class _FakeCtx:
    def __init__(self, meta, registry):
        self.request_context = types.SimpleNamespace(
            lifespan_context=types.SimpleNamespace(meta=meta, registry=registry)
        )


def _ctx(rows):
    meta = _FakeMeta(rows)
    return _FakeCtx(meta, _FakeRegistry(meta)), meta


def _as_user(monkeypatch, sub):
    # Every tool reads the caller's sub via ``mcp_auth.current_subject``.
    monkeypatch.setattr(server.mcp_auth, "current_subject", lambda: sub)
    # Permission enforcement is transport/AUTH_ENABLED dependent; keep it off so
    # these tests exercise the ownership gate, not the scope check.
    monkeypatch.setattr(server.mcp_auth, "_enforcement_enabled", False)


ROWS_AB = [
    _row(sub="user-a", user_id=101, pt_id=1, cluster_name="a-cluster"),
    _row(sub="user-b", user_id=202, pt_id=2, cluster_name="b-cluster"),
]


def test_meta_store_gates_every_read_by_sub():
    """R35: each read method adds ``sub`` (or ``c.sub``) to the SQL + params."""
    store, client = _meta_store("us-east-1")

    store.get_connection(7, sub="user-a")
    sql, params = client.calls[-1]
    assert "sub = :sub" in sql and params["sub"] == "user-a"

    store.get_connection_user(7, sub="user-a")
    sql, params = client.calls[-1]
    assert "c.sub = :sub" in sql and params["sub"] == "user-a"

    store.list_connection_users(7, sub="user-a")
    sql, params = client.calls[-1]
    assert "c.sub = :sub" in sql and params["sub"] == "user-a"

    with pytest.raises(ValueError, match="No database user found with id 7"):
        store.resolve(7, sub="user-a")
    sql, params = client.calls[-1]
    assert "c.sub = :sub" in sql and params["sub"] == "user-a"


def test_meta_store_foreign_and_missing_ids_share_the_not_found_error():
    """R35: a foreign id fails exactly like a missing one (no row is opened)."""
    store, _ = _meta_store(None)
    with pytest.raises(ValueError) as foreign:
        store.resolve(7, sub="user-b")
    with pytest.raises(ValueError) as missing:
        store.resolve(7)
    assert str(foreign.value) == str(missing.value)
    assert str(missing.value) == "No database user found with id 7"


def test_tools_reject_a_foreign_user_id(monkeypatch):
    """R35: B cannot use A's user id on any database tool."""
    ctx, meta = _ctx(ROWS_AB)
    _as_user(monkeypatch, "user-b")
    calls = (
        lambda: server.show_databases(ctx, 101),
        lambda: server.switch_database(ctx, "appdb", 101),
        lambda: server.show_tables(ctx, 101),
        lambda: server.db_query(ctx, "SELECT 1", 101),
        lambda: server.db_execute(ctx, "DELETE FROM t", 101),
        lambda: server.db_create_user(ctx, "u", "p", 101),
        lambda: server.db_remove_user(ctx, "u", 101),
    )
    for call in calls:
        with pytest.raises(
            server.ToolError, match="No database user found with id 101"
        ):
            call()
    # The gate is what rejected it: the store was only ever asked as the caller.
    assert set(meta.seen_subs) == {"user-b"}


def test_owner_can_use_their_own_user_id(monkeypatch):
    """R35 (control): A's own id still works and reports the running user."""
    ctx, meta = _ctx(ROWS_AB)
    _as_user(monkeypatch, "user-a")
    out = server.show_databases(ctx, 101)
    assert out["connection"]["user_id"] == 101
    assert out["connection"]["cluster_name"] == "a-cluster"
    assert out["result"] == [{"Database": "appdb"}]
    assert "user-a" in meta.seen_subs and "user-b" not in meta.seen_subs


def test_list_tools_hide_foreign_rows(monkeypatch):
    """R35: list_db_info / list_db_users never expose another owner's rows."""
    ctx, _ = _ctx(ROWS_AB)
    _as_user(monkeypatch, "user-b")
    infos = server.list_db_info(ctx)
    assert [row["id"] for row in infos] == [2]
    assert [row["cluster_name"] for row in infos] == ["b-cluster"]
    # A's db_id is invisible -> the same "not found" as a missing id.
    with pytest.raises(server.ToolError, match="No connection found with id 1"):
        server.list_db_users(ctx, 1)
    # B's own db_id works and still carries the selection fields.
    users = server.list_db_users(ctx, 2)
    assert [u["id"] for u in users] == [202]
    assert users[0]["unlocked"] is False
    assert users[0]["expires_in"] is None


# --- R34: no session state; explicit per-call selection ---------------------


def test_use_connection_and_session_state_are_removed():
    """R34: the session-selection tool and its state are gone entirely."""
    assert not hasattr(server, "use_connection")
    assert not hasattr(server, "SESSION_USER_ID_KEY")
    assert not hasattr(server, "_selected_user_id")


def test_list_db_info_has_no_sub_parameter():
    """R34: list_db_info always uses the caller's own subject."""
    params = inspect.signature(server.list_db_info).parameters
    assert list(params) == ["ctx"]
    assert "sub" not in params


def test_list_db_users_requires_db_id():
    """R34: list_db_users takes a required db_id (no implicit default user)."""
    params = inspect.signature(server.list_db_users).parameters
    assert params["db_id"].default is inspect.Parameter.empty


def test_single_user_default_and_multi_user_error(monkeypatch):
    """R34: one owned user is used by default; several require an explicit id."""
    _as_user(monkeypatch, "user-a")

    one_ctx, _ = _ctx([_row(sub="user-a", user_id=101, pt_id=1)])
    out = server.show_databases(one_ctx)
    assert out["connection"]["user_id"] == 101

    many_ctx, _ = _ctx(
        [
            _row(sub="user-a", user_id=101, pt_id=1, cluster_name="a-cluster"),
            _row(sub="user-a", user_id=102, pt_id=2, cluster_name="b-cluster"),
        ]
    )
    with pytest.raises(server.ToolError) as err:
        server.show_databases(many_ctx)
    message = str(err.value)
    assert "pass `user_id` to choose one" in message
    assert "user_id=101" in message and "user_id=102" in message


def test_two_requests_with_explicit_user_id_both_work(monkeypatch):
    """R34: two separate (stateless) requests both work with an explicit id."""
    _as_user(monkeypatch, "user-a")
    for _ in range(2):
        ctx, _ = _ctx([_row(sub="user-a", user_id=101, pt_id=1)])
        out = server.show_databases(ctx, 101)
        assert out["connection"]["user_id"] == 101
        assert out["result"] == [{"Database": "appdb"}]


# --- R36: db_query is read-only --------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "SELECT * FROM t LIMIT 1",
        "SHOW TABLES",
        "DESCRIBE t",
        "DESC t",
        "EXPLAIN SELECT 1",
        "EXPLAIN ANALYZE SELECT 1",
        "EXPLAIN DELETE FROM t",  # plans a write, does not run it
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "-- a comment\nSELECT 1;",
        "SELECT 1 /* trailing comment */",
    ],
)
def test_read_only_query_accepts_reads(sql):
    assert server._read_only_query_error(sql) is None


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "INSERT INTO t VALUES (1)",
        "UPDATE t SET a = 1",
        "DELETE FROM t",
        "CREATE TABLE t (id INT)",
        "DROP TABLE t",
        "EXPLAIN ANALYZE DELETE FROM t",  # ANALYZE actually runs the write
        "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
        "SELECT 1; DROP TABLE t",
        "SELECT 1; SELECT 2",
    ],
)
def test_read_only_query_rejects_writes_and_multi_statements(sql):
    assert server._read_only_query_error(sql) is not None


def test_db_query_rejects_a_write_before_connecting(monkeypatch):
    """R36: a smuggled write is rejected before any credential is resolved."""
    ctx, meta = _ctx([_row(sub="user-a", user_id=101, pt_id=1)])
    _as_user(monkeypatch, "user-a")
    with pytest.raises(server.ToolError):
        server.db_query(ctx, "SELECT 1; DROP TABLE t", 101)
    assert meta.seen_subs == []


# --- R36 (reopen): the guard matches what TiDB actually executes ------------


@pytest.mark.parametrize(
    "sql",
    [
        # (1) executable comments: TiDB runs their body, so `SELECT 1 /*!...*/`
        # is not a read.
        "SELECT 1 /*! + 1 */",
        "/*!DELETE FROM t WHERE id IN (*/ SELECT id FROM t",
        "SELECT id FROM t /*T! UNION SELECT 1 */",
        "/*M!DELETE FROM t */ SELECT 1",
        # (2) a quoted identifier must not be read as the statement keyword.
        "WITH `select` AS (SELECT 1) DELETE FROM t",
        'WITH "delete" AS (SELECT 1) DELETE FROM t',
        # (3) locking reads / file writes / user-variable writes.
        "SELECT * FROM t FOR UPDATE",
        "SELECT * FROM t FOR SHARE",
        "SELECT * FROM t LOCK IN SHARE MODE",
        "SELECT * FROM t INTO OUTFILE '/tmp/x'",
        "SELECT * FROM t INTO DUMPFILE '/tmp/x'",
        "SELECT 1 INTO @a",
    ],
)
def test_read_only_query_rejects_r36_bypasses(sql):
    assert server._read_only_query_error(sql) is not None


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT `select` FROM t",
        "SELECT * FROM `order` WHERE id = 1",
        "SELECT /*+ MAX_EXECUTION_TIME(1000) */ 1",  # optimizer hint stays allowed
        "WITH `cte` AS (SELECT 1) SELECT * FROM `cte`",
    ],
)
def test_read_only_query_accepts_r36_controls(sql):
    assert server._read_only_query_error(sql) is None


def test_split_statements_backtick_backslash_is_literal():
    """R36: inside a backtick identifier a backslash does not escape the next
    character, so the closing backtick ends it and the following `;` splits --
    multi-statement smuggling through a backtick is not possible.
    """
    parts = server._split_sql_statements("SELECT `a\\` ; DROP TABLE t")
    assert len(parts) == 2
    assert parts[1] == "DROP TABLE t"
    assert server._read_only_query_error("SELECT `a\\` ; DROP TABLE t") is not None


# --- R36 (reopen 2): MySQL's `--` comment rule ------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM t WHERE b = 1 --1 FOR UPDATE",
        "SELECT b FROM t WHERE b = 1 --1 INTO @v",
        "WITH a AS (SELECT 1 --1) DELETE FROM t "
        "WHERE id IN ((SELECT 1\n) UNION SELECT id FROM a)",
    ],
)
def test_read_only_query_rejects_r36_review9_dash_bypasses(sql):
    """R36 (review 9): `--<non-space>` is not a comment, so the text after it is
    still scanned for writes/locks (TiDB runs `1 --1` as `1 - (-1)`)."""
    assert server._read_only_query_error(sql) is not None


@pytest.mark.parametrize("sql", ["SELECT 1 --1", "SELECT 1 -- x"])
def test_read_only_query_accepts_r36_review9_dash_controls(sql):
    assert server._read_only_query_error(sql) is None


def test_split_treats_dash_dash_non_space_as_not_a_comment():
    """R36 (review 9): `--` starts a comment only before whitespace/control."""
    assert server._split_sql_statements("SELECT 1 --1") == ["SELECT 1 --1"]
    assert server._split_sql_statements("SELECT 1 -- x") == ["SELECT 1"]
    assert server._split_sql_statements("SELECT 1; --2") == ["SELECT 1", "--2"]


# --- R37: fail closed when a HTTP request has no subject --------------------


def test_caller_sub_returns_none_on_stdio(monkeypatch):
    """R37: without the HTTP guard a missing sub is passed through (stdio)."""
    monkeypatch.setattr(server.mcp_auth, "current_subject", lambda: None)
    monkeypatch.setattr(server, "_require_subject", False)
    assert server._caller_sub() is None


def test_caller_sub_fails_closed_without_subject(monkeypatch):
    """R37: with the HTTP guard on, a missing sub raises before anything runs."""
    monkeypatch.setattr(server.mcp_auth, "current_subject", lambda: None)
    monkeypatch.setattr(server, "_require_subject", True)
    with pytest.raises(server.ToolError, match="Authentication required"):
        server._caller_sub()


def test_http_without_subject_refuses_database_tools(monkeypatch):
    """R37: a HTTP request with no subject cannot resolve any credential."""
    ctx, meta = _ctx(ROWS_AB)
    monkeypatch.setattr(server.mcp_auth, "current_subject", lambda: None)
    monkeypatch.setattr(server.mcp_auth, "_enforcement_enabled", False)
    monkeypatch.setattr(server, "_require_subject", True)
    calls = (
        lambda: server.list_db_info(ctx),
        lambda: server.list_db_users(ctx, 1),
        lambda: server.show_databases(ctx, 101),
        lambda: server.switch_database(ctx, "appdb", 101),
        lambda: server.show_tables(ctx, 101),
        lambda: server.db_query(ctx, "SELECT 1", 101),
        lambda: server.db_execute(ctx, "DELETE FROM t", 101),
        lambda: server.db_create_user(ctx, "u", "p", 101),
        lambda: server.db_remove_user(ctx, "u", 101),
        lambda: asyncio.run(server.unlock_connection(ctx, user_id=101)),
    )
    for call in calls:
        with pytest.raises(server.ToolError, match="Authentication required"):
            call()
    # Nothing ever reached the meta store -> no credential was resolved.
    assert meta.seen_subs == []


def test_configure_http_authentication_toggles_the_guard(monkeypatch):
    """R37: main() turns the guard on for HTTP, off with --insecure-no-auth."""
    monkeypatch.setattr(server, "_require_subject", False)
    server.configure_http_authentication(require_subject=True)
    assert server._require_subject is True
    server.configure_http_authentication(require_subject=False)
    assert server._require_subject is False


def test_cli_refuses_streamable_http_without_auth(monkeypatch):
    """R37: streamable-http refuses to start unauthenticated unless opted in."""
    import click

    import pytidb.ext.mcp as mcp_cli

    monkeypatch.setattr(mcp_cli, "AUTH_ENABLED", False)
    with pytest.raises(click.ClickException, match="requires authentication"):
        mcp_cli.main.main(["--transport", "streamable-http"], standalone_mode=False)


# --- probe target: meta DB on a shared Starter gateway ----------------------
#
# Starter/Essential clusters share one gateway per region and are routed by the
# ``<prefix>.<user>`` user name, so the meta DB is identified by its prefix, not
# its host.  Other Starter clusters behind the same (PrivateLink) gateway must
# stay reachable; the meta DB must not be, whatever host is used to reach it.

_PL_GATEWAY = "gateway01-privatelink.us-east-1.prod.aws.tidbcloud.com"
_PUBLIC_GATEWAY = "gateway01.us-east-1.prod.aws.tidbcloud.com"
_GATEWAY_IP = "10.0.12.34"
_META_PREFIX = "3s7bBNZgWjhCn7i"


@pytest.fixture
def starter_meta(monkeypatch):
    """Meta DB is a Starter cluster reached through the PrivateLink gateway."""
    monkeypatch.setenv("TIDB_HOST", _PL_GATEWAY)
    monkeypatch.setenv("TIDB_USERNAME", f"{_META_PREFIX}.mcpuser")
    # Every name resolves to the gateway's private IP (as the shared endpoint
    # does inside the VPC); no real DNS in tests.
    monkeypatch.setattr(
        server, "_resolve_addresses", lambda _h: [ipaddress.ip_address(_GATEWAY_IP)]
    )


def test_probe_allows_other_starter_cluster_on_shared_gateway(starter_meta):
    assert server._probe_target_error(_PL_GATEWAY, 4000, "4abcDEF123xyz.app") is None


def test_probe_allows_other_starter_cluster_by_gateway_ip(starter_meta):
    assert server._probe_target_error(_GATEWAY_IP, 4000, "4abcDEF123xyz.app") is None


@pytest.mark.parametrize(
    "endpoint",
    [_PL_GATEWAY, _PUBLIC_GATEWAY, _GATEWAY_IP, "db.example.com", "10.9.9.9"],
)
def test_probe_rejects_meta_prefix_on_any_host(starter_meta, endpoint):
    """The meta cluster is refused through its PrivateLink name, its public
    name, a raw IP or any other name -- the prefix alone routes to it."""
    assert (
        server._probe_target_error(endpoint, 4000, f"{_META_PREFIX}.someone")
        is not None
    )


def test_probe_meta_prefix_match_is_case_insensitive(starter_meta):
    assert (
        server._probe_target_error(_PUBLIC_GATEWAY, 4000, f"{_META_PREFIX.upper()}.x")
        is not None
    )


@pytest.mark.parametrize("user_name", [None, "", "root", ".root", "prefix."])
def test_probe_rejects_unprefixed_user_on_meta_host(starter_meta, user_name):
    assert server._probe_target_error(_PL_GATEWAY, 4000, user_name) is not None
    assert server._probe_target_error(_GATEWAY_IP, 4000, user_name) is not None


def test_probe_allows_unprefixed_user_on_unrelated_host(monkeypatch):
    """A Dedicated/Premium endpoint (own hostname) needs no prefix."""
    monkeypatch.setenv("TIDB_HOST", _PL_GATEWAY)
    monkeypatch.setenv("TIDB_USERNAME", f"{_META_PREFIX}.mcpuser")
    monkeypatch.setattr(
        server,
        "_resolve_addresses",
        lambda h: [
            ipaddress.ip_address(_GATEWAY_IP if h == _PL_GATEWAY else "10.0.50.5")
        ],
    )
    assert (
        server._probe_target_error(
            "vpce-0abc-xyz.vpce-svc-0123.us-east-1.vpce.amazonaws.com", 4000, "root"
        )
        is None
    )


def test_probe_dedicated_meta_host_refused_even_with_prefix(monkeypatch):
    """Meta DB without a prefix (Dedicated): its host is its own -- refuse it."""
    monkeypatch.setenv("TIDB_HOST", "meta.cluster.tidbcloud.com")
    monkeypatch.setenv("TIDB_USERNAME", "root")
    monkeypatch.setattr(
        server, "_resolve_addresses", lambda _h: [ipaddress.ip_address("10.0.7.7")]
    )
    assert (
        server._probe_target_error("meta.cluster.tidbcloud.com", 4000, "abc.user")
        is not None
    )
    assert server._probe_target_error("10.0.7.7", 4000, "abc.user") is not None


def test_probe_still_refuses_forbidden_address_with_valid_prefix(starter_meta):
    assert (
        server._probe_target_error("169.254.169.254", 4000, "4abcDEF123xyz.app")
        is not None
    )
    assert server._probe_target_error(_PL_GATEWAY, 22, "4abcDEF123xyz.app") is not None


def test_test_connection_route_passes_user_name(internal_state, rsa_key, monkeypatch):
    """The route must hand the user name to the target check."""
    seen = {}

    def fake_check(endpoint, port, user_name=None):
        seen["user_name"] = user_name
        return "endpoint is not allowed"

    monkeypatch.setattr(server, "_probe_target_error", fake_check)
    token = make_token(rsa_key, base_claims())
    resp = TestClient(_internal_app()).post(
        "/test-connection",
        headers=_auth(token),
        json={
            "endpoint": _PL_GATEWAY,
            "port": 4000,
            "user_name": "4abcDEF123xyz.app",
            "password": "p",
            "db_name": "d",
        },
    )
    assert resp.status_code == 400
    assert seen["user_name"] == "4abcDEF123xyz.app"
