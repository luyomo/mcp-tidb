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
import ipaddress
import os
import signal
import sys
import time
import types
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


# --- R10: Keycloak doc/script provision the regional audience -------------


def test_keycloak_doc_provisions_regional_audience():
    """R10: a realm default client scope carries the regional audience mappers."""
    doc = (REPO_ROOT / "docs" / "keycloak-mcp-realm.md").read_text()
    assert "mcp-resource-audience" in doc
    # The regional audience scope is added to the realm default scopes so that
    # dynamically registered clients inherit it.
    assert "default-default-client-scopes/$AUD_SCOPE_ID" in doc
    # One audience mapper per region, driven by $REGION.
    assert "$REGION.tidbkit.com" in doc
    # The legacy single-hostname per-client mapper must be gone.
    assert '"included.custom.audience": "https://mcp.tidbkit.com"' not in doc
