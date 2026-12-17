import atexit
import asyncio
import base64
import binascii
import contextlib
import ipaddress
import logging
import os
import re
import signal
import socket
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlencode

import anyio
from dotenv import load_dotenv
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional
from mcp.server.mcpserver import MCPServer, Context
from mcp.server.mcpserver.exceptions import ToolError
from dataclasses import dataclass

from pydantic import MySQLDsn
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.applications import Starlette

from pytidb import TiDBClient
from pytidb.utils import TIDB_SERVERLESS_HOST_PATTERN
from pytidb.ext.mcp import auth as mcp_auth
from pytidb.ext.mcp.crypto import KEY_LEN
from pytidb.ext.mcp.store import (
    CredentialLockedError,
    MetaStore,
    connect_meta_client,
    get_unlock_store,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
log = logging.getLogger("yomo_mcp_server")

# Load environment variables
load_dotenv()

# Constants
TIDB_SERVERLESS_USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+$")

# Public base URL of the admin-web SPA.  When set, tools that hit a locked
# credential hand the user a link to approve it (Keycloak sign-in + master
# passphrase) without leaving the MCP client.  Leave unset to disable the links.
ADMIN_WEB_URL = os.getenv("YOMO_MCP_ADMIN_WEB_URL", "").rstrip("/")

#: How long `unlock_connection` waits for a client to acknowledge a URL
#: elicitation before falling back to returning the link in the tool result.
ELICITATION_GRACE_SECONDS = 5.0

#: How often `unlock_connection` re-checks the unlock store while waiting.
UNLOCK_POLL_INTERVAL_SECONDS = 2.0
INTERNAL_PORT = int(os.getenv("YOMO_MCP_INTERNAL_PORT", "8081") or "0")
REGION = os.getenv("YOMO_MCP_REGION", "").strip()
UNLOCK_AUDIENCE = os.getenv("YOMO_MCP_UNLOCK_AUDIENCE", "").strip()
UNLOCK_MFA_AMR = mcp_auth.split_csv(os.getenv("YOMO_MCP_UNLOCK_MFA_AMR", "otp")) or [
    "otp"
]
UNLOCK_MAX_AUTH_AGE = int(os.getenv("YOMO_MCP_UNLOCK_MAX_AUTH_AGE", "600"))

#: Ports `/test-connection` is allowed to probe (TiDB Cloud and MySQL only).
TEST_CONNECTION_ALLOWED_PORTS = {4000, 3306}
#: Connect timeout for the one-off probe, so a blackholed host cannot stall it.
TEST_CONNECTION_CONNECT_TIMEOUT = 5
#: Per-subject probe budget, so the route cannot be used to sweep the VPC.
TEST_CONNECTION_RATE_LIMIT = 30
TEST_CONNECTION_RATE_WINDOW_SECONDS = 60.0
_probe_attempts: dict[str, deque[float]] = {}
_probe_attempts_lock = threading.Lock()
_internal_listener_enabled = False
_internal_token_verifier = None
_regional_app_ready = threading.Event()


# TiDB Connector
class TiDBConnector:
    def __init__(
        self,
        database_url: Optional[str] = None,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        database: Optional[str] = None,
    ):
        self.tidb_client = TiDBClient.connect(
            url=database_url,
            host=host,
            port=port,
            username=username,
            password=password,
            database=database,
        )
        if database_url:
            uri = MySQLDsn(database_url)
            self.host = uri.host
            self.port = uri.port
            self.username = uri.username
            self.password = uri.password
            self.database = uri.path.lstrip("/")
        else:
            self.host = host
            self.port = port
            self.username = username
            self.password = password
            self.database = database

    def show_databases(self) -> list[dict]:
        return self.tidb_client.query("SHOW DATABASES").to_list()

    def show_tables(self) -> list[str]:
        return self.tidb_client.list_tables()

    def query(self, sql_stmt: str) -> list[dict]:
        return self.tidb_client.query(sql_stmt).to_list()

    def execute(self, sql_stmts: str | list[str]) -> list[dict]:
        results = []
        with self.tidb_client.session():
            if isinstance(sql_stmts, str):
                result = self.tidb_client.execute(sql_stmts)
                results.append(result.model_dump())
            elif isinstance(sql_stmts, list):
                for stmt in sql_stmts:
                    result = self.tidb_client.execute(stmt)
                    results.append(result.model_dump())
        return results

    @property
    def is_tidb_serverless(self) -> bool:
        return TIDB_SERVERLESS_HOST_PATTERN.match(self.host)

    def current_username(self) -> str:
        return self.tidb_client.query("SELECT CURRENT_USER()").scalar()

    def current_username_prefix(self) -> str:
        current_username = self.current_username()
        if TIDB_SERVERLESS_USERNAME_PATTERN.match(current_username):
            return current_username.split(".")[0]
        else:
            return current_username

    def create_user(self, username: str, password: str) -> str:
        if self.is_tidb_serverless:
            if not TIDB_SERVERLESS_USERNAME_PATTERN.match(username):
                username = f"{self.current_username_prefix()}.{username}"

        self.tidb_client.execute(
            "CREATE USER :username IDENTIFIED BY :password",
            {
                "username": username,
                "password": password,
            },
        )
        return username

    def remove_user(self, username: str) -> None:
        # Auto append the username prefix for tidb serverless.
        if self.is_tidb_serverless:
            if not TIDB_SERVERLESS_USERNAME_PATTERN.match(username):
                username = f"{self.current_username_prefix()}.{username}"

        self.tidb_client.execute(
            "DROP USER :username",
            {
                "username": username,
            },
            raise_error=True,
        )

    def disconnect(self) -> None:
        self.tidb_client.disconnect()


# Connection registry
#
# Tools no longer share a single TiDB connection.  Every database operation is
# addressed by a `user_id` (a row in the meta `connection_users` table); the
# registry resolves that id to its connection profile + credentials and opens
# (and caches) a connector on the user's behalf.
class ConnectionRegistry:
    def __init__(self, meta: MetaStore):
        self._meta = meta
        # Keyed by (sub, user_id): a connector is only ever reused for the same
        # owner, so two callers can never share one user's database session.
        self._connectors: dict[tuple[str, int], TiDBConnector] = {}
        self._lock = threading.Lock()

    def get(self, sub: str, user_id: int) -> TiDBConnector:
        key = (sub, user_id)
        with self._lock:
            connector = self._connectors.get(key)
            if connector is None:
                connector = self._connect(sub, user_id)
                self._connectors[key] = connector
            return connector

    def switch_database(self, sub: str, user_id: int, db_name: str) -> TiDBConnector:
        with self._lock:
            self._drop(sub, user_id)
            target = self._meta.resolve(user_id, sub=sub)
            connector = TiDBConnector(
                host=target.endpoint,
                port=target.port,
                username=target.user_name,
                password=target.password,
                database=db_name or target.db_name,
            )
            self._connectors[(sub, user_id)] = connector
            return connector

    def _connect(self, sub: str, user_id: int) -> TiDBConnector:
        target = self._meta.resolve(user_id, sub=sub)
        return TiDBConnector(
            host=target.endpoint,
            port=target.port,
            username=target.user_name,
            password=target.password,
            database=target.db_name,
        )

    def _drop(self, sub: str, user_id: int) -> None:
        connector = self._connectors.pop((sub, user_id), None)
        if connector is not None:
            connector.disconnect()

    def close_all(self) -> None:
        with self._lock:
            for connector in self._connectors.values():
                connector.disconnect()
            self._connectors.clear()


# App Context
@dataclass
class AppContext:
    meta: MetaStore
    registry: ConnectionRegistry


#: How often the background sweeper drops expired unlock sessions, in seconds.
UNLOCK_SWEEP_INTERVAL_SECONDS = 30


def _start_unlock_sweeper() -> threading.Event:
    """Start a daemon that drops expired unlock sessions, returning its stop flag.

    The unlock store also enforces its deadline lazily on every read, but the
    sweeper makes the auto-lock happen on time (and zeroizes the keys) even when
    nobody touches the credentials in between.
    """
    stop = threading.Event()
    store = get_unlock_store()

    def _sweep() -> None:
        while not stop.wait(UNLOCK_SWEEP_INTERVAL_SECONDS):
            try:
                store.evict_expired()
            except Exception as exc:  # noqa: BLE001 - never kill the sweeper
                log.warning("unlock sweeper failed (cause=%s)", type(exc).__name__)

    threading.Thread(target=_sweep, name="unlock-sweeper", daemon=True).start()
    return stop


@asynccontextmanager
async def app_lifespan(app: MCPServer) -> AsyncIterator[AppContext]:
    meta_client = None
    meta = None
    registry = None
    sweeper_stop = _start_unlock_sweeper()
    try:
        log.info("Connecting to meta database...")
        meta_client = connect_meta_client()
        meta = MetaStore(meta_client, region=REGION or None)
        if _internal_listener_enabled:
            configured_region = meta.get_deployment_region()
            if configured_region != REGION:
                raise RuntimeError(
                    "Meta DB region mismatch: "
                    f"deployment_info.region={configured_region!r}, "
                    f"YOMO_MCP_REGION={REGION!r}"
                )
        registry = ConnectionRegistry(meta)
        _regional_app_ready.set()
        yield AppContext(meta=meta, registry=registry)
    except Exception as exc:
        log.error("MCP startup failed (cause=%s)", type(exc).__name__)
        raise
    finally:
        _regional_app_ready.clear()
        sweeper_stop.set()
        if registry:
            registry.close_all()
        if meta_client:
            meta_client.disconnect()


# Authentication / authorization (enforced on the streamable-http transport)
#
# Authentication is enabled by setting YOMO_MCP_RESOURCE_URL to this server's
# public URL. The server then acts as an OAuth 2.0 resource server: requests without
# a valid Keycloak-issued bearer token are rejected with 401 + protected-resource
# metadata. Per-tool permissions are declared on each tool below.
AUTH_ENABLED = bool(os.getenv("YOMO_MCP_RESOURCE_URL"))
TOOL_PERMISSIONS = mcp_auth.parse_tool_permissions(
    os.getenv("YOMO_MCP_TOOL_PERMISSIONS")
)

_auth_settings = None
_token_verifier = None
if AUTH_ENABLED:
    discovery_url = os.getenv(
        "YOMO_MCP_OIDC_DISCOVERY_URL", mcp_auth.DEFAULT_DISCOVERY_URL
    )
    issuer_url = os.getenv("YOMO_MCP_ISSUER_URL") or mcp_auth.derive_issuer_url(
        discovery_url
    )
    _token_verifier = mcp_auth.OIDCTokenVerifier(
        discovery_url,
        audience=os.getenv("YOMO_MCP_AUDIENCE") or None,
        reject_audience=os.getenv("YOMO_MCP_UNLOCK_AUDIENCE") or None,
    )
    _auth_settings = mcp_auth.build_auth_settings(
        issuer_url=issuer_url,
        resource_url=os.environ["YOMO_MCP_RESOURCE_URL"],
        required_scopes=mcp_auth.split_csv(os.getenv("YOMO_MCP_REQUIRED_SCOPES")),
    )
    log.info(
        "Authentication enabled: issuer=%s resource=%s",
        issuer_url,
        _auth_settings.resource_server_url,
    )
else:
    log.info(
        "Authentication disabled: set YOMO_MCP_RESOURCE_URL to require a bearer token."
    )

mcp_auth.configure_permissions(enabled=AUTH_ENABLED, overrides=TOOL_PERMISSIONS)

#: Fail-closed guard for the HTTP transports (R37).  On stdio there is no bearer
#: token, so ``sub`` is legitimately ``None``; on an HTTP transport running
#: without authentication a missing ``sub`` would otherwise skip the ownership
#: filter and let any caller reach any unlocked credential.  ``main()`` turns
#: this on for streamable-http (unless ``--insecure-no-auth`` is given).
_require_subject = False


def configure_http_authentication(*, require_subject: bool) -> None:
    """Require a caller ``sub`` on the HTTP transports (R37, fail closed)."""
    global _require_subject
    _require_subject = require_subject


# MCP Server
mcp = MCPServer(
    "yomo_mcp",
    instructions="""You are a tidb database expert, you can help me query, create, and execute sql
statements on the tidb database.

Workflow:
- The connection info (endpoint / port / database) is read-only and lives in the meta database.
  Call `list_db_info` to list the connection profiles you own. Each profile has an `id`.
- Call `list_db_users(db_id=<id>)` to list the database users of a profile. Each user has an
  `id` that is the `user_id` used by every database operation below.
- Every database operation (db_query / db_execute / show_databases / show_tables /
  switch_database / db_create_user / db_remove_user) accepts an optional `user_id`. When it is
  omitted the server uses your only database user if you own exactly one in total; otherwise it
  raises an error listing the candidates and asks you to pass `user_id`. The operation opens a
  connection using that user's profile and credentials, and every result reports the `user_id`,
  user name and cluster it ran as.
- A credential can be **locked**: the server keeps the decrypted key only in memory for a
  limited time, so an operation may fail with a "locked" error. When that happens, call
  `unlock_connection` to get an `approval_url`, ask the user to open that link and approve
  (Keycloak sign-in + master passphrase), then retry the operation.

Choosing the database user (there is no session state -- select per call):
- Prefer the user's explicit choice. If they named a cluster, database or description, match it
  against the `cluster_name`, `db_name`, `user_name`, and connection/user `description` fields
  returned by `list_db_info` / `list_db_users`, and pass the matching `user_id`.
- Apply least privilege: use a read-only user for reads and a writable user only for writes.
- Among equally good matches, prefer a user that is already `unlocked` (see `unlocked` /
  `expires_in` in `list_db_users`); otherwise pick the best match and call `unlock_connection`
  for it.
- If the choice is still ambiguous, ask the person which one to use -- always ask before any
  write (db_execute / db_create_user / db_remove_user).

Notice:
- use TiDB instead of MySQL syntax for sql statements
- use `show_databases(user_id=...)` to get the databases reachable via a user.
- use switch_database tool only if there's explicit instruction, you can reference different databases
via the `<db_name>.<table_name>` syntax.
- TiDB using VECTOR to store the vector data

    ```sql
    # Create a table with a vector column, HNSW index supports both `VEC_COSINE_DISTANCE` and `VEC_L2_DISTANCE` functions
    CREATE TABLE documents (
        id INT PRIMARY KEY,
        embedding VECTOR(3),
        VECTOR INDEX idx_embedding ((VEC_COSINE_DISTANCE(embedding)))
    );

    # Insert a vector into the table
    INSERT INTO documents (id, embedding) VALUES (1, '[1,2,3]');

    # Search for similar vectors using cosine similarity:

    SELECT id, document, 1 - VEC_COSINE_DISTANCE(embedding, '[1,2,3]') AS similarity
    FROM documents
    ORDER BY similarity DESC
    LIMIT 3;
    ```

    """,
    lifespan=app_lifespan,
    auth=_auth_settings,
    token_verifier=_token_verifier,
)


# Unlock / lock (RAM-only)
#
# The MCP server runs as a separate process from the admin API and has no
# passphrase of its own, so a user delivers ``K_user`` here once: the server
# derives each selected credential's inner key, re-wraps every one under a fresh
# random key generated for that unlock (never K_server), and keeps the result
# only in this process's memory -- see ``pytidb.ext.mcp.store.UnlockStore``.
# Cached keys expire by TTL or are cleared when stale credentials are detected.
#
# Each unlock carries an absolute TTL (5 minutes / 1 hour / 1 day / forever);
# a background sweeper drops and zeroizes sessions once their TTL elapses, so
# the password is re-locked automatically without another request.
#
# Internal routes use a separate verifier and derive the owner (``sub``) from
# the verified token; the public MCP listener never exposes them.


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        {"error": "authentication required"},
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _internal_identity(
    request: Request,
    *,
    require_mfa: bool = True,
    require_freshness: bool = True,
) -> tuple[str | None, JSONResponse | None]:
    """Authenticate one request using the dedicated internal-route audience.

    ``require_mfa`` demands an accepted ``amr`` method (e.g. ``otp``);
    ``require_freshness`` additionally demands a recent ``auth_time``.  Both
    default on, so a route must opt out explicitly (``/lock`` needs neither,
    ``/test-connection`` needs MFA but not freshness).
    """
    if not _regional_app_ready.is_set():
        return None, JSONResponse(
            {"error": "regional MCP is starting"}, status_code=503
        )
    if _internal_token_verifier is None:
        return None, JSONResponse(
            {"error": "internal auth is unavailable"}, status_code=401
        )
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None, _unauthorized()
    try:
        access_token = await anyio.to_thread.run_sync(
            _internal_token_verifier._verify, token
        )
        claims = access_token.claims if access_token is not None else {}
    except Exception:  # noqa: BLE001 - do not log token or JWT parser details
        return None, _unauthorized()
    sub = claims.get("sub")
    if not sub:
        return None, _unauthorized()
    if require_mfa:
        amr = claims.get("amr") or []
        if isinstance(amr, str):
            amr = [amr]
        if not any(str(method) in UNLOCK_MFA_AMR for method in amr):
            return None, JSONResponse({"error": "MFA required"}, status_code=403)
    if require_freshness:
        auth_time = claims.get("auth_time")
        now = int(time.time())
        if (
            not isinstance(auth_time, (int, float))
            or isinstance(auth_time, bool)
            or auth_time > now + 60
            or now - auth_time > UNLOCK_MAX_AUTH_AGE
        ):
            return None, JSONResponse(
                {"error": "fresh authentication required"}, status_code=403
            )
    return str(sub), None


def _invalid_user_ids(raw: object) -> bool:
    """Return ``True`` when ``raw`` is present but is not a list of ints."""
    if raw is None:
        return False
    return not isinstance(raw, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) for item in raw
    )


def _invalid_ttl(raw: object) -> bool:
    """Return ``True`` when ``raw`` is present but is not a non-negative int."""
    if raw is None:
        return False
    return not isinstance(raw, int) or isinstance(raw, bool) or raw < 0


def _resolve_addresses(
    host: str,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address] | None:
    """Resolve ``host`` to IP addresses, or ``None`` when it does not resolve."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return None
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            addresses.append(ipaddress.ip_address(info[4][0]))
        except ValueError:
            continue
    return addresses


def _is_forbidden_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    return (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
    )


def _user_prefix(user_name: Optional[str]) -> Optional[str]:
    """Return the TiDB Cloud Starter/Essential cluster prefix of ``user_name``.

    Starter and Essential clusters share one gateway per region (public and
    PrivateLink) and route each login by the ``<prefix>.<user>`` user name, so
    the prefix -- not the host -- identifies the cluster.  Returns ``None``
    when the name has no prefix.  Compared case-insensitively (conservative).
    """
    prefix, sep, rest = (user_name or "").strip().partition(".")
    if not sep or not prefix or not rest:
        return None
    return prefix.lower()


def _probe_target_error(
    endpoint: str, port: int, user_name: Optional[str] = None
) -> str | None:
    """Reject `/test-connection` targets that expose VPC internals.

    Returns an error message, or ``None`` when the target is acceptable.  Only
    the supported database ports are probed, and loopback / link-local /
    unspecified / reserved addresses (e.g. the EC2 metadata address
    ``169.254.169.254``) are refused.  A DNS name is resolved first, so a name
    that points back at a forbidden address is refused too.

    The meta DB is refused as well.  When it is a Starter/Essential cluster
    (``TIDB_USERNAME`` has a ``<prefix>.`` part) its host is the region's
    *shared* gateway, which every other Starter cluster in the region also
    uses, so the cluster is identified by the user-name prefix:

    * a user name with the meta DB's prefix is refused on any host (the public
      gateway, the PrivateLink gateway or a raw IP all reach the same cluster);
    * on the meta DB host itself (by name or resolved address) only a user
      name carrying another cluster's prefix is accepted.

    When the meta DB has no prefix (e.g. Dedicated), its host is its own and
    is refused outright.  Resolution is blocking, so the caller runs this in a
    worker thread.
    """
    if port not in TEST_CONNECTION_ALLOWED_PORTS:
        return "port is not allowed"
    meta_host = (os.getenv("TIDB_HOST") or "").strip().strip("[]").lower()
    meta_prefix = _user_prefix(os.getenv("TIDB_USERNAME"))
    user_prefix = _user_prefix(user_name)
    if meta_prefix is not None and user_prefix == meta_prefix:
        return "endpoint is not allowed"
    # Only a login routed to another Starter cluster may share the meta host.
    may_share_meta_host = meta_prefix is not None and user_prefix is not None

    host = endpoint.strip().strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return "endpoint is not allowed"
    if meta_host and host == meta_host and not may_share_meta_host:
        return "endpoint is not allowed"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        resolved = _resolve_addresses(host)
        if resolved is None:
            # Unresolvable name: there is nothing to connect to, let the probe
            # fail on its own rather than block the caller.
            return None
        addresses = resolved
    else:
        addresses = [address]
    if any(_is_forbidden_address(addr) for addr in addresses):
        return "endpoint is not allowed"
    if meta_host and not may_share_meta_host:
        meta_addresses = {meta_host}
        try:
            ipaddress.ip_address(meta_host)
        except ValueError:
            meta_addresses.update(str(a) for a in (_resolve_addresses(meta_host) or []))
        if any(str(addr) in meta_addresses for addr in addresses):
            return "endpoint is not allowed"
    return None


def _probe_rate_limited(sub: str) -> bool:
    """Record one probe attempt for ``sub``; return True when over budget."""
    now = time.monotonic()
    with _probe_attempts_lock:
        attempts = _probe_attempts.setdefault(sub, deque())
        while attempts and now - attempts[0] > TEST_CONNECTION_RATE_WINDOW_SECONDS:
            attempts.popleft()
        if len(attempts) >= TEST_CONNECTION_RATE_LIMIT:
            return True
        attempts.append(now)
        return False


async def unlock_route(request: Request) -> Response:
    """Unlock the authenticated caller's credentials for the requested TTL.

    Body: ``{"k_user": "<base64 of 32 bytes>", "user_ids": [<int>, ...]?,
    "ttl_seconds": <int>?}``.  ``user_ids`` selects which credentials to unlock;
    when omitted every credential the caller owns is unlocked.  ``ttl_seconds``
    is the absolute window after which the unlock auto-locks; omit it (or pass
    ``0``) for *forever*.  The owner is taken from the verified bearer token --
    never from the body -- so no request can unlock another user's credentials.
    ``K_user`` is used only to derive the inner keys and is never stored.
    """
    sub, failure = await _internal_identity(request)
    if failure:
        log.info("unlock sub=unknown creds=0 ttl=0 result=denied")
        return failure

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    raw = body.get("k_user")
    if not isinstance(raw, str):
        return JSONResponse(
            {"error": "k_user must be a base64 string"}, status_code=400
        )
    try:
        k_user = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return JSONResponse({"error": "k_user must be valid base64"}, status_code=400)
    if len(k_user) != KEY_LEN:
        return JSONResponse(
            {"error": f"k_user must decode to {KEY_LEN} bytes"}, status_code=400
        )

    user_ids = body.get("user_ids")
    if _invalid_user_ids(user_ids):
        return JSONResponse(
            {"error": "user_ids must be a list of integers"}, status_code=400
        )

    ttl_seconds = body.get("ttl_seconds")
    if _invalid_ttl(ttl_seconds):
        return JSONResponse(
            {"error": "ttl_seconds must be a non-negative integer"}, status_code=400
        )

    def _do_unlock() -> int:
        meta_client = connect_meta_client()
        try:
            meta = MetaStore(meta_client, region=REGION or None)
            return meta.unlock(sub, k_user, cred_ids=user_ids, ttl_seconds=ttl_seconds)
        finally:
            meta_client.disconnect()

    try:
        # The DB driver is synchronous and the public/internal servers share one
        # event loop, so run it in a worker thread to keep /mcp responsive.
        count = await anyio.to_thread.run_sync(_do_unlock)
    except Exception:  # noqa: BLE001 - never leak internals to the caller
        log.error("unlock sub=%s creds=0 ttl=%s result=error", sub, ttl_seconds or 0)
        return JSONResponse({"error": "unlock failed"}, status_code=500)

    log.info(
        "unlock sub=%s creds=%s ttl=%s result=ok",
        sub,
        count,
        ttl_seconds or 0,
    )
    return JSONResponse(
        {
            "ok": True,
            "credentials": count,
            "expires_in": get_unlock_store().remaining_seconds(sub),
        }
    )


async def unlock_status_route(request: Request) -> Response:
    """Report which of the caller's credentials are currently unlocked in RAM.

    Read-only, so it needs a valid internal token and MFA but no freshness: the
    admin SPA renews tokens silently (which never advances ``auth_time``), and
    requiring freshness here made every status call fail 10 minutes after login
    (R23).  Freshness stays on ``/unlock`` only.
    """
    sub, failure = await _internal_identity(request, require_freshness=False)
    if failure:
        return failure
    store = get_unlock_store()
    store.evict_expired()
    return JSONResponse(
        {
            "ok": True,
            "unlocked": store.list_unlocked(sub),
            "expires_in": store.remaining_seconds(sub),
        }
    )


async def lock_route(request: Request) -> Response:
    """Drop the caller's in-RAM unlock state (revoke before its TTL).

    Needs a valid internal bearer token and derives the owner from it, but no
    MFA and no freshness -- revoking an unlock must stay possible at any time.
    Body (optional): ``{"user_ids": [<int>, ...]}`` to drop only those
    credentials; omit it to drop the whole session.
    """
    sub, failure = await _internal_identity(
        request, require_mfa=False, require_freshness=False
    )
    if failure:
        return failure

    user_ids: object = None
    if await request.body():
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        user_ids = body.get("user_ids")
        if _invalid_user_ids(user_ids):
            return JSONResponse(
                {"error": "user_ids must be a list of integers"}, status_code=400
            )

    store = get_unlock_store()
    removed = 0
    if user_ids is None:
        # No user_ids key at all -> drop the whole session.
        removed = store.lock(sub)
    else:
        # An explicit (possibly empty) list selects exactly those credentials;
        # [] must lock nothing, not everything.
        for user_id in user_ids:
            removed += store.lock(sub, int(user_id))
    log.info("lock sub=%s creds=%s result=ok", sub, removed)
    return JSONResponse({"ok": True, "locked": removed})


async def test_connection_route(request: Request) -> Response:
    """Open a one-off TiDB connection to probe reachability from this region.

    Body: ``{"endpoint", "port", "user_name", "password", "db_name"}``.  Used
    by the admin backend to validate a private endpoint from the region whose
    MCP can actually reach it (the admin backend itself may not).  The
    credentials are used only for this probe and are never stored.  Requires a
    valid bearer token plus MFA (freshness is not required, since testing a
    connection is not a credential disclosure).  Only the supported database
    ports are probed, loopback/link-local/meta-DB targets are refused, and each
    subject has a small probe budget -- otherwise this route would be a port
    scanner against the VPC.
    """
    sub, failure = await _internal_identity(
        request, require_mfa=True, require_freshness=False
    )
    if failure:
        return failure

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    endpoint = body.get("endpoint")
    port = body.get("port")
    user_name = body.get("user_name")
    password = body.get("password")
    db_name = body.get("db_name")
    if not isinstance(endpoint, str) or not endpoint:
        return JSONResponse({"error": "endpoint is required"}, status_code=400)
    if not isinstance(port, int) or isinstance(port, bool):
        return JSONResponse({"error": "port must be an integer"}, status_code=400)
    if not isinstance(user_name, str) or not user_name:
        return JSONResponse({"error": "user_name is required"}, status_code=400)
    if not isinstance(password, str):
        return JSONResponse({"error": "password is required"}, status_code=400)
    if not isinstance(db_name, str) or not db_name:
        return JSONResponse({"error": "db_name is required"}, status_code=400)

    # DNS resolution inside the target check is blocking; keep it off the loop.
    target_error = await anyio.to_thread.run_sync(
        _probe_target_error, endpoint, port, user_name
    )
    if target_error:
        return JSONResponse({"error": target_error}, status_code=400)
    if _probe_rate_limited(sub or ""):
        return JSONResponse({"error": "too many requests"}, status_code=429)

    def _probe() -> str:
        client = TiDBClient.connect(
            host=endpoint,
            port=port,
            username=user_name,
            password=password,
            database=db_name,
            connect_args={"connect_timeout": TEST_CONNECTION_CONNECT_TIMEOUT},
        )
        try:
            return str(client.query("SELECT VERSION()").scalar())
        finally:
            client.disconnect()

    try:
        # Synchronous driver + shared event loop: probe in a worker thread so an
        # unreachable host cannot stall /mcp for the whole TCP timeout.
        version = await anyio.to_thread.run_sync(_probe)
    except Exception:  # noqa: BLE001 - surfaced to the caller as ok=False
        return JSONResponse({"ok": False, "error": "Connection failed"})
    return JSONResponse({"ok": True, "server_version": version})


# The unlock store is process-wide (the route runs outside any MCP session), so
# it is NOT cleared when an HTTP session closes -- other sessions may still
# need it.  Wipe it once, at process exit.
atexit.register(get_unlock_store().clear)


# Unlock approval links
#
# An operation against a locked credential cannot proceed until its owner
# unlocks it -- which needs the owner's Keycloak login and master passphrase,
# i.e. a browser.  `unlock_connection` (below) therefore hands the caller a link
# to the admin-web SPA, which reuses its existing sign-in + passphrase flow to
# POST /unlock.  Completion is then detected by polling the in-memory unlock
# store, so no callback route is required.


def _build_unlock_url(
    cred_ids: Optional[list[int]] = None, ttl_seconds: Optional[int] = None
) -> Optional[str]:
    """Return the admin-web approval link for unlocking ``cred_ids``.

    Returns ``None`` when no SPA URL is configured (``YOMO_MCP_ADMIN_WEB_URL``),
    so callers can fall back to a generic instruction.  The link carries only
    non-secret routing hints (which credentials and the desired TTL); the
    passphrase is still typed in the browser and never travels in the URL.
    """
    if not ADMIN_WEB_URL:
        return None
    params: dict[str, str] = {"unlock": "1"}
    if cred_ids:
        params["user_ids"] = ",".join(str(int(c)) for c in cred_ids)
    if ttl_seconds:
        params["ttl"] = str(int(ttl_seconds))
    return f"{ADMIN_WEB_URL}/?{urlencode(params)}"


def _locked_tool_error(user_id: Optional[int] = None) -> ToolError:
    """A :class:`ToolError` telling the user how to unlock a locked credential."""
    url = _build_unlock_url([int(user_id)] if user_id is not None else None)
    what = f"Credential {user_id}" if user_id is not None else "The credential"
    if url:
        return ToolError(
            f"{what} is locked. Open {url} to approve it (sign in to Keycloak and "
            "enter your master passphrase), then retry. You can also call the "
            "`unlock_connection` tool to get the link and wait for approval."
        )
    return ToolError(
        f"{what} is locked. Call the `unlock_connection` tool to obtain an "
        "approval link, or unlock directly through the regional admin UI."
    )


# Tools


def _caller_sub() -> Optional[str]:
    """Return the authenticated caller's ``sub`` (``None`` on the stdio transport).

    ``None`` is only legitimate on stdio.  On the HTTP transports the server
    fails closed (R37): without a subject the ownership filter would be skipped,
    so every database tool refuses the call instead of reaching an arbitrary
    unlocked credential.
    """
    sub = mcp_auth.current_subject()
    if sub is None and _require_subject:
        raise ToolError(
            "Authentication required: no subject for this streamable-http request. "
            "Set YOMO_MCP_RESOURCE_URL and send a bearer token (or run stdio "
            "locally)."
        )
    return sub


def _caller_users(ctx: Context, sub: str) -> list[dict]:
    """Return the credential rows the caller owns (id, cluster, database, user...)."""
    meta: MetaStore = ctx.request_context.lifespan_context.meta
    return meta.list_keys(sub)


def _format_candidates(rows: list[dict]) -> str:
    """Render the caller's database users as a one-line candidate list."""
    parts = []
    for row in rows:
        parts.append(
            f"user_id={row.get('user_id')} "
            f"(cluster={row.get('cluster_name') or '-'}, "
            f"database={row.get('db_name') or '-'}, "
            f"user={row.get('user_name') or '-'}, "
            f"description={row.get('description') or 'none'})"
        )
    return "; ".join(parts)


def _resolve_user_id(ctx: Context, sub: Optional[str], user_id: Optional[int]) -> int:
    """Return the caller's database user id.

    ``user_id`` wins when given.  Otherwise, when the caller owns exactly one
    database user it is used, and when they own several a :class:`ToolError`
    lists the candidates so the model can ask the person which one to use.  The
    server never guesses among several users and never auto-picks "the only
    unlocked one".
    """
    if user_id is not None:
        return int(user_id)
    if not sub:
        raise ToolError(
            "No authenticated subject; pass `user_id` explicitly to choose a connection."
        )
    rows = _caller_users(ctx, sub)
    if not rows:
        raise ToolError("You have no database users yet; create a connection first.")
    if len(rows) == 1:
        return int(rows[0]["user_id"])
    raise ToolError(
        f"You own {len(rows)} database users; pass `user_id` to choose one: "
        f"{_format_candidates(rows)}"
    )


def _get_connector(ctx: Context, sub: Optional[str], user_id: int) -> TiDBConnector:
    """Resolve and open the connector for the caller's ``user_id``.

    The row must belong to ``sub`` (the ownership gate), so a foreign id fails
    exactly like a missing one.  A locked credential
    (:class:`CredentialLockedError`) maps to a helpful :class:`ToolError` that
    carries an approval link instead of leaking the raw "is locked" message.
    """
    registry: ConnectionRegistry = ctx.request_context.lifespan_context.registry
    try:
        return registry.get(sub, user_id)
    except CredentialLockedError:
        raise _locked_tool_error(user_id)
    except ValueError:
        raise ToolError(f"No database user found with id {user_id}.")


def _connection_context(ctx: Context, sub: Optional[str], user_id: int) -> dict:
    """Which database user / cluster a tool ran as, for the tool result."""
    meta: MetaStore = ctx.request_context.lifespan_context.meta
    context: dict = {"user_id": user_id}
    row = meta.get_connection_user(user_id, sub=sub)
    if row is None:
        return context
    context["user_name"] = row.get("user_name")
    profile = meta.get_connection(row["pt_id"], sub=sub)
    if profile is not None:
        context["cluster_name"] = profile.get("cluster_name")
        context["db_name"] = profile.get("db_name")
        context["region"] = profile.get("region")
    return context


def _annotate_unlock(rows: list[dict], sub: Optional[str]) -> list[dict]:
    """Add ``unlocked`` + ``expires_in`` to each credential row (per caller)."""
    if not sub:
        return rows
    store = get_unlock_store()
    store.evict_expired()
    unlocked = set(store.list_unlocked(sub))
    expires_in = store.remaining_seconds(sub)
    for row in rows:
        row["unlocked"] = int(row["id"]) in unlocked
        row["expires_in"] = expires_in if row["unlocked"] else None
    return rows


@mcp.tool(
    description="""
    List the database connection profiles owned by the current user (read-only).

    Returns one entry per profile with its `id`, `cluster_name`, `region`,
    `db_name`, `db_type`, `description`, `endpoint` and `port`. Use the returned
    `id` with `list_db_users` to get that profile's database users.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def list_db_info(ctx: Context) -> list[dict]:
    meta: MetaStore = ctx.request_context.lifespan_context.meta
    subject = _caller_sub()
    if not subject:
        raise ToolError("No authenticated subject; cannot list connection profiles.")
    try:
        return meta.list_connections(subject)
    except Exception as e:
        log.error("Failed to list db info (cause=%s)", type(e).__name__)
        raise e


@mcp.tool(
    description="""
    Get an approval link to unlock the database credential(s) so the other tools
    can use them (read-only).

    The server never stores your database passwords: it keeps only a
    passphrase-derived key, in memory, for a limited time. When that key has
    expired (or after a server restart) every operation against the credential
    fails until it is unlocked again -- which needs a browser (Keycloak sign-in
    plus your master passphrase).

    Call this tool when an operation reports that a credential is locked. It
    returns an `approval_url`: open that link in a browser, sign in to Keycloak,
    enter your master passphrase, and approve. This tool then waits up to
    `wait_seconds` for the approval before reporting the outcome.

    - `user_id` (optional) selects one credential to unlock; when omitted every
      credential you own is unlocked.
    - `ttl_seconds` (optional) is the auto-lock window for the resulting unlock
      (omit or 0 for no expiry); it is also suggested to the approval page.
    - `wait_seconds` (optional) is how long to wait for the approval, clamped to
      0-60 seconds (default 45) so the request completes before proxy timeouts.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
async def unlock_connection(
    ctx: Context,
    user_id: Optional[int] = None,
    ttl_seconds: Optional[int] = None,
    wait_seconds: int = 45,
) -> dict:
    wait_seconds = max(0, min(60, int(wait_seconds)))
    sub = _caller_sub()
    if not sub:
        raise ToolError("No authenticated subject; cannot unlock credentials.")

    meta: MetaStore = ctx.request_context.lifespan_context.meta
    if user_id is not None:
        # Ownership gate: never build an approval link for another user's row.
        if meta.get_connection_user(int(user_id), sub=sub) is None:
            raise ToolError(f"No database user found with id {user_id}.")
        targets = [int(user_id)]
    else:
        targets = [int(row["user_id"]) for row in meta.list_keys(sub)]
    if not targets:
        return {"status": "unlocked", "unlocked": [], "message": "No credentials."}

    store = get_unlock_store()
    store.evict_expired()
    wanted = set(targets)

    def _unlocked() -> list[int]:
        return store.list_unlocked(sub)

    if wanted.issubset(set(_unlocked())):
        return {
            "status": "unlocked",
            "unlocked": _unlocked(),
            "expires_in": store.remaining_seconds(sub),
        }

    approval_url = _build_unlock_url(targets, ttl_seconds)
    if not approval_url:
        raise ToolError(
            "Credential(s) are locked and no admin web URL is configured; set "
            "YOMO_MCP_ADMIN_WEB_URL so this tool can provide an approval link, or "
            "unlock directly through the regional admin UI."
        )

    message = (
        "Your database credentials are locked. Open the approval link, sign in to "
        "Keycloak, and enter your master passphrase to unlock them."
    )

    # Best-effort: hand the link to clients that support URL elicitation. It is
    # never awaited to completion -- the browser approval is instead detected by
    # polling the unlock store below, so a client that ignores the elicitation
    # still gets the link in the tool result.
    try:
        with anyio.move_on_after(ELICITATION_GRACE_SECONDS):
            await ctx.elicit_url(message, approval_url, uuid.uuid4().hex)
    except Exception as exc:  # noqa: BLE001 - elicitation is optional
        log.info("url elicitation unavailable (cause=%s)", type(exc).__name__)

    deadline = time.monotonic() + max(0, int(wait_seconds))
    while time.monotonic() < deadline:
        unlocked = _unlocked()
        if wanted.issubset(set(unlocked)):
            return {
                "status": "unlocked",
                "unlocked": unlocked,
                "expires_in": store.remaining_seconds(sub),
                "approval_url": approval_url,
            }
        await anyio.sleep(UNLOCK_POLL_INTERVAL_SECONDS)

    unlocked = _unlocked()
    return {
        "status": "unlocked" if wanted.issubset(set(unlocked)) else "pending",
        "unlocked": unlocked,
        "expires_in": store.remaining_seconds(sub),
        "approval_url": approval_url,
        "message": message,
    }


def configure_internal_listener() -> bool:
    """Validate regional settings and prepare the dedicated unlock verifier."""
    global _internal_listener_enabled, _internal_token_verifier
    if INTERNAL_PORT == 0:
        _internal_listener_enabled = False
        _internal_token_verifier = None
        return False
    if INTERNAL_PORT < 0 or INTERNAL_PORT > 65535:
        raise RuntimeError("YOMO_MCP_INTERNAL_PORT must be 0 or a valid TCP port")
    if not REGION:
        raise RuntimeError(
            "YOMO_MCP_REGION is required when the internal listener is enabled"
        )
    if not AUTH_ENABLED:
        raise RuntimeError(
            "YOMO_MCP_RESOURCE_URL is required for a regional public MCP listener"
        )
    if not UNLOCK_AUDIENCE:
        raise RuntimeError(
            "YOMO_MCP_UNLOCK_AUDIENCE is required when the internal listener is enabled"
        )
    public_audience = (os.getenv("YOMO_MCP_AUDIENCE") or "").strip()
    if not public_audience:
        raise RuntimeError(
            "YOMO_MCP_AUDIENCE is required when the internal listener is enabled: "
            "without it the public listener cannot tell an admin token from an MCP "
            "client token"
        )
    if public_audience == UNLOCK_AUDIENCE:
        raise RuntimeError(
            "YOMO_MCP_UNLOCK_AUDIENCE must differ from YOMO_MCP_AUDIENCE"
        )
    discovery_url = os.getenv(
        "YOMO_MCP_OIDC_DISCOVERY_URL", mcp_auth.DEFAULT_DISCOVERY_URL
    )
    _internal_token_verifier = mcp_auth.OIDCTokenVerifier(
        discovery_url, audience=UNLOCK_AUDIENCE
    )
    _internal_listener_enabled = True
    return True


async def run_regional_http_servers(
    *, host: str, port: int, streamable_http_path: str
) -> None:
    """Serve public MCP and internal routes on separate ports in one process."""
    import uvicorn

    from starlette.responses import JSONResponse as StarletteJSONResponse

    if INTERNAL_PORT == port:
        raise RuntimeError("YOMO_MCP_INTERNAL_PORT must differ from the public port")

    public_app = mcp.streamable_http_app(
        streamable_http_path=streamable_http_path,
        host=host,
    )

    async def healthz(_request: Request) -> Response:
        if not _regional_app_ready.is_set():
            return StarletteJSONResponse({"ok": False}, status_code=503)
        return StarletteJSONResponse({"ok": True})

    internal_app = Starlette(
        routes=[
            Route("/unlock", unlock_route, methods=["POST"]),
            Route("/unlock-status", unlock_status_route, methods=["GET"]),
            Route("/lock", lock_route, methods=["POST"]),
            Route("/test-connection", test_connection_route, methods=["POST"]),
            Route("/healthz", healthz, methods=["GET"]),
        ]
    )

    class _NoSignalServer(uvicorn.Server):
        """Uvicorn server that leaves signal handling to the caller.

        Two servers share this process, so a single handler must set
        ``should_exit`` on both; letting each capture SIGTERM/SIGINT would race.
        """

        def capture_signals(self):  # noqa: D102 - intentional no-op
            # uvicorn runs `with self.capture_signals(): ...`, so this must
            # return a context manager (returning None raises TypeError and
            # crashes every regional startup).
            return contextlib.nullcontext()

    public_server = _NoSignalServer(
        uvicorn.Config(
            public_app,
            host=host,
            port=port,
            log_level=mcp.settings.log_level.lower(),
        )
    )
    internal_server = _NoSignalServer(
        uvicorn.Config(
            internal_app,
            host="0.0.0.0",
            port=INTERNAL_PORT,
            log_level=mcp.settings.log_level.lower(),
        )
    )
    servers = (public_server, internal_server)
    tasks = [asyncio.create_task(server.serve()) for server in servers]

    loop = asyncio.get_running_loop()
    shutdown_requested = False

    def _request_shutdown() -> None:
        nonlocal shutdown_requested
        shutdown_requested = True
        for server in servers:
            server.should_exit = True

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError):  # non-main thread
            signal.signal(sig, lambda *_: _request_shutdown())

    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        # A listener that stops on its own is a failure; a stop we asked for
        # (SIGTERM / scale-in) is a clean shutdown and must exit 0.
        if not shutdown_requested:
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None:
                    raise exc
            raise RuntimeError("An MCP HTTP listener stopped unexpectedly")
    finally:
        _request_shutdown()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for sig in installed_signals:
            loop.remove_signal_handler(sig)


@mcp.tool(
    description="""
    List all the database users registered for a connection profile (read-only).

    `db_id` is required: it is the `id` returned by `list_db_info`. Use a
    returned `id` as the `user_id` of the other database operation tools. Each
    entry also reports `description` and whether the credential is currently
    `unlocked` (with `expires_in`).
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def list_db_users(ctx: Context, db_id: int) -> list[dict]:
    meta: MetaStore = ctx.request_context.lifespan_context.meta
    sub = _caller_sub()
    if meta.get_connection(db_id, sub=sub) is None:
        raise ToolError(f"No connection found with id {db_id}.")
    try:
        rows = meta.list_connection_users(db_id, sub=sub)
    except Exception as e:
        log.error("Failed to list db users (cause=%s)", type(e).__name__)
        raise e
    return _annotate_unlock(rows, sub)


@mcp.tool(
    description="""
    Show all databases reachable via the given database user.

    `user_id` is optional: when omitted and you own exactly one database user it
    is used; otherwise the call fails and lists your users so you can choose.
    The result reports which user_id / user name / cluster it ran as.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def show_databases(ctx: Context, user_id: Optional[int] = None) -> dict:
    sub = _caller_sub()
    user_id = _resolve_user_id(ctx, sub, user_id)
    tidb: TiDBConnector = _get_connector(ctx, sub, user_id)
    try:
        rows = tidb.show_databases()
    except Exception as e:
        log.error("Failed to show databases (cause=%s)", type(e).__name__)
        raise e
    return {"connection": _connection_context(ctx, sub, user_id), "result": rows}


@mcp.tool(
    description="""
    Switch to a specific database for the given database user.

    `user_id` is optional (see show_databases for how it is chosen).

    Note:
    - The user has already specified the database in the configuration, so you don't need to switch
    database before you execute the sql statements.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def switch_database(ctx: Context, db_name: str, user_id: Optional[int] = None) -> dict:
    sub = _caller_sub()
    user_id = _resolve_user_id(ctx, sub, user_id)
    registry: ConnectionRegistry = ctx.request_context.lifespan_context.registry
    try:
        registry.switch_database(sub, user_id, db_name)
    except CredentialLockedError:
        raise _locked_tool_error(user_id)
    except ValueError:
        raise ToolError(f"No database user found with id {user_id}.")
    except Exception as e:
        log.error("Failed to switch database (cause=%s)", type(e).__name__)
        raise e
    return {"connection": _connection_context(ctx, sub, user_id), "db_name": db_name}


@mcp.tool(
    description="""
    Show all tables in the database of the given database user.

    `user_id` is optional (see show_databases for how it is chosen). The result
    reports which user_id / user name / cluster it ran as.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def show_tables(ctx: Context, user_id: Optional[int] = None) -> dict:
    sub = _caller_sub()
    user_id = _resolve_user_id(ctx, sub, user_id)
    tidb: TiDBConnector = _get_connector(ctx, sub, user_id)
    try:
        rows = tidb.show_tables()
    except Exception as e:
        log.error("Failed to show tables (cause=%s)", type(e).__name__)
        raise e
    return {"connection": _connection_context(ctx, sub, user_id), "result": rows}


# db_query only requires tidb-mcp:read, so it must not be able to run a write
# and bypass db_execute's tidb-mcp:write permission (R36).  Only a single
# read-only statement is accepted: SELECT / SHOW / DESCRIBE / DESC / EXPLAIN /
# WITH ... SELECT.  Statements are split on top-level semicolons after comments
# and string literals are accounted for, so a smuggled second statement fails.
_READ_ONLY_LEADING_KEYWORDS = {
    "SELECT",
    "SHOW",
    "DESCRIBE",
    "DESC",
    "EXPLAIN",
    "WITH",
    "TABLE",
    "VALUES",
}
_STATEMENT_KEYWORDS = _READ_ONLY_LEADING_KEYWORDS | {
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "MERGE",
    "DROP",
    "CREATE",
    "ALTER",
    "TRUNCATE",
    "RENAME",
    "GRANT",
    "REVOKE",
    "SET",
    "CALL",
    "LOAD",
    "IMPORT",
    "LOCK",
    "UNLOCK",
    "COMMIT",
    "ROLLBACK",
    "START",
    "BEGIN",
    "SAVEPOINT",
    "ANALYZE",
    "OPTIMIZE",
    "REPAIR",
    "FLUSH",
    "USE",
    "DO",
    "HANDLER",
    "PREPARE",
    "EXECUTE",
    "DEALLOCATE",
}
#: Every `EXPLAIN` statement's option tokens before the statement keyword.
_EXPLAIN_OPTIONS = {
    "ANALYZE",
    "FORMAT",
    "JSON",
    "TREE",
    "VERBOSE",
    "TRADITIONAL",
    "EXTENDED",
    "PARTITIONS",
}

#: MySQL/TiDB execute the body of these comments, so they must be rejected
#: outright (``/*+ ... */`` optimizer hints are comments and stay allowed).
_EXECUTABLE_COMMENT_OPENERS = ("/*!", "/*m!", "/*t!")

#: Read-looking constructs that still write or lock; rejected anywhere in the
#: de-quoted statement (R36).  ``INTO @var`` is the user-variable form because
#: ``@`` is not part of an identifier.
_READ_ONLY_FORBIDDEN_PATTERNS = (
    (re.compile(r"\bfor\s+update\b"), "FOR UPDATE"),
    (re.compile(r"\bfor\s+share\b"), "FOR SHARE"),
    (re.compile(r"\block\s+in\s+share\s+mode\b"), "LOCK IN SHARE MODE"),
    (re.compile(r"\binto\s+outfile\b"), "INTO OUTFILE"),
    (re.compile(r"\binto\s+dumpfile\b"), "INTO DUMPFILE"),
    (re.compile(r"\binto\s+@"), "INTO @var"),
)


def _executable_comment_error(sql_stmt: str) -> Optional[str]:
    """Reject statements carrying a ``/*!`` / ``/*M!`` / ``/*T!`` comment."""
    lowered = sql_stmt.lower()
    for opener in _EXECUTABLE_COMMENT_OPENERS:
        if opener in lowered:
            return (
                "db_query rejects MySQL/TiDB executable comments (`/*!`, `/*M!`, "
                "`/*T!`): the database runs their contents, so they can hide a "
                "write. Use db_execute for writes."
            )
    return None


def _strip_quoted(statement: str) -> str:
    """Blank out ``'...'`` / ``"..."`` / `` `...` `` contents.

    Quoted strings and identifiers must never be read as keywords, so their
    bodies are replaced by a space before tokenising.  Backslashes escape the
    next character inside ``'...'`` and ``"..."`` only; a backtick is escaped by
    doubling it (MySQL/TiDB rules).
    """
    out: list[str] = []
    i = 0
    n = len(statement)
    quote: Optional[str] = None
    while i < n:
        ch = statement[i]
        nxt = statement[i + 1] if i + 1 < n else ""
        if quote is None:
            if ch in ("'", '"', "`"):
                quote = ch
                out.append(" ")
            else:
                out.append(ch)
            i += 1
            continue
        if quote != "`" and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == quote:
            if quote == "`" and nxt == "`":
                i += 2
                continue
            quote = None
            out.append(" ")
        i += 1
    return "".join(out)


def _locking_read_error(statement: str) -> Optional[str]:
    """Reject reads that take locks or write to files/variables (R36)."""
    stripped = _strip_quoted(statement).lower()
    for pattern, label in _READ_ONLY_FORBIDDEN_PATTERNS:
        if pattern.search(stripped):
            return (
                f"db_query only runs plain read-only queries; `{label}` is not "
                "allowed (use db_execute for writes)."
            )
    return None


def _split_sql_statements(sql_stmt: str) -> list[str]:
    """Split ``sql_stmt`` on top-level ``;`` (comments and literals respected)."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql_stmt)
    quote: Optional[str] = None
    while i < n:
        ch = sql_stmt[i]
        nxt = sql_stmt[i + 1] if i + 1 < n else ""
        if quote is not None:
            buf.append(ch)
            # MySQL/TiDB: a backslash escapes the next char only inside '...'
            # and "..." (never inside a backtick identifier).
            if quote != "`" and ch == "\\" and i + 1 < n:
                buf.append(nxt)
                i += 2
                continue
            if ch == quote:
                if quote == "`" and nxt == "`":  # doubled backtick = literal `
                    buf.append(nxt)
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "-" and nxt == "-":
            # MySQL/TiDB: `--` starts a comment only when followed by whitespace
            # or a control character (or end of input).  `--1` is two minus
            # operators (TiDB runs `1 --1` as `1 - (-1)`), so the text after it
            # must still be scanned -- otherwise a trailing `FOR UPDATE` /
            # `INTO @v` / `DELETE` would be hidden from the guard.
            after = sql_stmt[i + 2] if i + 2 < n else ""
            if after == "" or after.isspace() or ord(after) < 0x20:
                while i < n and sql_stmt[i] != "\n":
                    i += 1
                continue
            # Not a comment: fall through and keep the '-' as an ordinary char.
        if ch == "#":  # # line comment
            while i < n and sql_stmt[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":  # /* block comment */
            i += 2
            while i + 1 < n and not (sql_stmt[i] == "*" and sql_stmt[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch == ";":
            statements.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    statements.append("".join(buf))
    return [piece.strip() for piece in statements if piece.strip()]


def _tokenize(statement: str) -> list[str]:
    """Words plus parentheses, so ``WITH`` bodies can be skipped by depth."""
    return re.findall(r"[A-Za-z_][A-Za-z0-9_]*|[()]", statement)


def _with_statement_keyword(tokens: list[str]) -> Optional[str]:
    """The top-level statement keyword that follows a ``WITH`` CTE header."""
    depth = 0
    for token in tokens[1:]:
        if token == "(":
            depth += 1
        elif token == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and token.upper() in _STATEMENT_KEYWORDS:
            return token.upper()
    return None


def _explain_read_only_error(tokens: list[str]) -> Optional[str]:
    """Reject only ``EXPLAIN ANALYZE`` of a statement that writes.

    ``EXPLAIN`` on its own merely plans the statement, so it is safe for any
    statement; ``ANALYZE`` actually executes it, so a write must not slip
    through the read-only gate that way.
    """
    analyze = False
    inner: Optional[str] = None
    for token in tokens[1:]:
        upper = token.upper()
        if upper in _EXPLAIN_OPTIONS:
            if upper == "ANALYZE":
                analyze = True
            continue
        if upper in _STATEMENT_KEYWORDS:
            inner = upper
            break
    if inner is None or inner in _READ_ONLY_LEADING_KEYWORDS:
        return None
    if analyze:
        return (
            f"EXPLAIN ANALYZE executes the statement, so db_query refuses to run "
            f"`{inner}`; use db_execute for writes."
        )
    return None  # EXPLAIN of a write only plans it; no data changes.


def _read_only_query_error(sql_stmt: str) -> Optional[str]:
    """Return why ``sql_stmt`` is not a single read-only statement, else ``None``."""
    if not sql_stmt or not sql_stmt.strip():
        return "The SQL statement is empty."
    # Executable comments are checked first: the splitter drops them as comments,
    # but TiDB runs their body (R36).
    executable = _executable_comment_error(sql_stmt)
    if executable:
        return executable
    statements = _split_sql_statements(sql_stmt)
    if not statements:
        return "The SQL statement is empty."
    if len(statements) > 1:
        return (
            "db_query accepts a single read-only statement; multiple statements "
            "are not allowed (use db_execute)."
        )
    locking = _locking_read_error(statements[0])
    if locking:
        return locking
    # Blank quoted strings/identifiers first, so a quoted name is never read as
    # the statement keyword (R36).
    tokens = _tokenize(_strip_quoted(statements[0]))
    if not tokens:
        return "The SQL statement is empty."
    first = tokens[0].upper()
    if first == "EXPLAIN":
        return _explain_read_only_error(tokens)
    if first == "WITH":
        inner = _with_statement_keyword(tokens)
        if inner is None:
            return (
                "db_query could not find the statement after WITH; only "
                "read-only queries are allowed."
            )
        if inner not in _READ_ONLY_LEADING_KEYWORDS:
            return (
                f"db_query only runs read-only queries; `{inner}` after WITH is "
                f"not allowed (use db_execute)."
            )
        return None
    if first in _READ_ONLY_LEADING_KEYWORDS:
        return None
    return (
        "db_query only runs read-only queries (SELECT / SHOW / DESCRIBE / DESC / "
        f"EXPLAIN / WITH ... SELECT); `{first}` is not allowed. Use db_execute "
        "for writes."
    )


@mcp.tool(
    description="""
    Query data from TiDB database via SQL, best practices:
    - using LIMIT for SELECT statements to avoid too many rows returned
    - db_query runs exactly one READ-ONLY statement: SELECT / SHOW / DESCRIBE /
      DESC / EXPLAIN / WITH ... SELECT. Any write (INSERT / UPDATE / DELETE /
      DROP / CREATE / GRANT ...), an executable comment (`/*!`), a locking read
      (FOR UPDATE / LOCK IN SHARE MODE) or multiple statements is rejected; use
      db_execute for those.
    - `user_id` (optional) is the database user to run the query as; when omitted
      and you own exactly one user it is used, otherwise the call fails and lists
      your users. The result reports which user_id / user name / cluster it ran as.
    - Prefer a least-privileged, read-only database user for reads: the SQL guard
      is only a second line of defence, the read-only grant is the first.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def db_query(ctx: Context, sql_stmt: str, user_id: Optional[int] = None) -> dict:
    sub = _caller_sub()
    error = _read_only_query_error(sql_stmt)
    if error:
        raise ToolError(error)
    user_id = _resolve_user_id(ctx, sub, user_id)
    tidb: TiDBConnector = _get_connector(ctx, sub, user_id)
    try:
        rows = tidb.query(sql_stmt)
    except Exception as e:
        log.error("Failed to execute query (cause=%s)", type(e).__name__)
        raise e
    return {"connection": _connection_context(ctx, sub, user_id), "result": rows}


@mcp.tool(
    description="""
    Execute operations on TiDB database via SQL, best practices:
    - sql_stmts can be a sql statement string or a array of sql statement strings
    - using db_execute to execute INSERT / UPDATE / DELETE / CREATE / DROP ... statements
    - the sql statements will be executed in the same transaction
    - `user_id` (optional) is the database user to run the statements as; when
      omitted and you own exactly one user it is used. The result reports which
      user_id / user name / cluster it ran as.
    """
)
@mcp_auth.require_permissions(mcp_auth.WRITE, mcp_auth.ADMIN)
def db_execute(ctx: Context, sql_stmts, user_id: Optional[int] = None) -> dict:
    sub = _caller_sub()
    user_id = _resolve_user_id(ctx, sub, user_id)
    tidb: TiDBConnector = _get_connector(ctx, sub, user_id)
    try:
        results = tidb.execute(sql_stmts)
    except Exception as e:
        log.error("Failed to execute operation (cause=%s)", type(e).__name__)
        raise e
    return {"connection": _connection_context(ctx, sub, user_id), "result": results}


@mcp.tool(
    description="""
    Create a new database user, will return the username with prefix.

    `user_id` is optional (see show_databases for how it is chosen).
    """
)
@mcp_auth.require_permissions(mcp_auth.ADMIN)
def db_create_user(
    ctx: Context, username: str, password: str, user_id: Optional[int] = None
) -> dict:
    sub = _caller_sub()
    user_id = _resolve_user_id(ctx, sub, user_id)
    tidb: TiDBConnector = _get_connector(ctx, sub, user_id)
    try:
        fullname = tidb.create_user(username, password)
    except Exception as e:
        log.error("Failed to create database user (cause=%s)", type(e).__name__)
        raise e
    return {
        "connection": _connection_context(ctx, sub, user_id),
        "result": f"success, username: {fullname}",
    }


@mcp.tool(
    description="""
    Remove a database user in TiDB cluster.

    `user_id` is optional (see show_databases for how it is chosen).
    """
)
@mcp_auth.require_permissions(mcp_auth.ADMIN)
def db_remove_user(ctx: Context, username: str, user_id: Optional[int] = None) -> dict:
    sub = _caller_sub()
    user_id = _resolve_user_id(ctx, sub, user_id)
    tidb: TiDBConnector = _get_connector(ctx, sub, user_id)
    try:
        tidb.remove_user(username)
    except Exception as e:
        log.error("Failed to remove database user (cause=%s)", type(e).__name__)
        raise e
    return {
        "connection": _connection_context(ctx, sub, user_id),
        "result": f"success, deleted user with username {username}",
    }
