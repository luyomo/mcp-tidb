import logging
import os
import re
import threading

from dotenv import load_dotenv
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional
from mcp.server.mcpserver import MCPServer, Context
from dataclasses import dataclass

from pydantic import MySQLDsn

from pytidb import TiDBClient
from pytidb.utils import TIDB_SERVERLESS_HOST_PATTERN
from pytidb.ext.mcp import auth as mcp_auth
from pytidb.ext.mcp.store import (
    CredentialCipher,
    MetaStore,
    connect_meta_client,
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
        self._connectors: dict[int, TiDBConnector] = {}
        self._lock = threading.Lock()

    def get(self, user_id: int) -> TiDBConnector:
        with self._lock:
            connector = self._connectors.get(user_id)
            if connector is None:
                connector = self._connect(user_id)
                self._connectors[user_id] = connector
            return connector

    def switch_database(self, user_id: int, db_name: str) -> TiDBConnector:
        with self._lock:
            self._drop(user_id)
            target = self._meta.resolve(user_id)
            connector = TiDBConnector(
                host=target.endpoint,
                port=target.port,
                username=target.user_name,
                password=target.password,
                database=db_name or target.db_name,
            )
            self._connectors[user_id] = connector
            return connector

    def _connect(self, user_id: int) -> TiDBConnector:
        target = self._meta.resolve(user_id)
        return TiDBConnector(
            host=target.endpoint,
            port=target.port,
            username=target.user_name,
            password=target.password,
            database=target.db_name,
        )

    def _drop(self, user_id: int) -> None:
        connector = self._connectors.pop(user_id, None)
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


@asynccontextmanager
async def app_lifespan(app: MCPServer) -> AsyncIterator[AppContext]:
    meta_client = None
    registry = None
    try:
        log.info("Connecting to meta database...")
        meta_client = connect_meta_client()
        meta = MetaStore(meta_client, CredentialCipher())
        registry = ConnectionRegistry(meta)
        yield AppContext(meta=meta, registry=registry)
    except Exception as e:
        log.error(f"Failed to connect to meta database: {e}")
        raise e
    finally:
        if registry:
            registry.close_all()
        if meta_client:
            meta_client.disconnect()


# Authentication / authorization (enforced on the SSE transport)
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
  switch_database / db_create_user / db_remove_user) requires this `user_id`; the operation
  opens a connection using that user's profile and credentials.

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


# Tools


@mcp.tool(
    description="""
    List the database connection profiles owned by the current user (read-only).

    Returns the connection info (id, db_name, db_type, description, endpoint, port).
    Use the returned `id` with `list_db_users` to get the database users.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def list_db_info(ctx: Context, sub: Optional[str] = None) -> list[dict]:
    meta = ctx.request_context.lifespan_context.meta
    subject = sub or mcp_auth.current_subject()
    if not subject:
        raise RuntimeError(
            "No authenticated subject available; pass `sub` explicitly."
        )
    try:
        return meta.list_connections(subject)
    except Exception as e:
        log.error(f"Failed to list db info for {subject}: {e}")
        raise e


@mcp.tool(
    description="""
    List all the database users registered for a connection profile (read-only).

    `db_id` is the `id` returned by `list_db_info`. Use the returned `id` as the
    `user_id` required by the other database operation tools.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def list_db_users(ctx: Context, db_id: int) -> list[dict]:
    meta = ctx.request_context.lifespan_context.meta
    try:
        return meta.list_connection_users(db_id)
    except Exception as e:
        log.error(f"Failed to list db users for connection {db_id}: {e}")
        raise e


@mcp.tool(
    description="Show all databases reachable via the given database user (`user_id`)."
)
@mcp_auth.require_permissions(mcp_auth.READ)
def show_databases(ctx: Context, user_id: int) -> list[dict]:
    tidb = ctx.request_context.lifespan_context.registry.get(user_id)
    try:
        return tidb.show_databases()
    except Exception as e:
        log.error(f"Failed to show databases for user {user_id}: {e}")
        raise e


@mcp.tool(
    description="""
    Switch to a specific database for the given database user (`user_id`).

    Note:
    - The user has already specified the database in the configuration, so you don't need to switch
    database before you execute the sql statements.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def switch_database(ctx: Context, user_id: int, db_name: str) -> None:
    registry: ConnectionRegistry = ctx.request_context.lifespan_context.registry
    try:
        registry.switch_database(user_id, db_name)
    except Exception as e:
        log.error(f"Failed to switch database for user {user_id} to {db_name}: {e}")
        raise e


@mcp.tool(description="Show all tables in the database of the given database user.")
@mcp_auth.require_permissions(mcp_auth.READ)
def show_tables(ctx: Context, user_id: int) -> list[str]:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.registry.get(user_id)
    try:
        return tidb.show_tables()
    except Exception as e:
        log.error(f"Failed to show tables for user {user_id}: {e}")
        raise e


@mcp.tool(
    description="""
    Query data from TiDB database via SQL, best practices:
    - using LIMIT for SELECT statements to avoid too many rows returned
    - using db_query to execute SELECT / SHOW / DESCRIBE / EXPLAIN ... read-only statements
    - `user_id` selects the connection profile + credentials to run the query with
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def db_query(ctx: Context, user_id: int, sql_stmt: str) -> list[dict]:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.registry.get(user_id)
    try:
        return tidb.query(sql_stmt)
    except Exception as e:
        log.error(f"Failed to execute query sql for user {user_id}: {sql_stmt}, error: {e}")
        raise e


@mcp.tool(
    description="""
    Execute operations on TiDB database via SQL, best practices:
    - sql_stmts can be a sql statement string or a array of sql statement strings
    - using db_execute to execute INSERT / UPDATE / DELETE / CREATE / DROP ... statements
    - the sql statements will be executed in the same transaction
    - `user_id` selects the connection profile + credentials to run the statements with
    """
)
@mcp_auth.require_permissions(mcp_auth.WRITE, mcp_auth.ADMIN)
def db_execute(ctx: Context, user_id: int, sql_stmts) -> list[dict]:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.registry.get(user_id)
    try:
        results = tidb.execute(sql_stmts)
        return results
    except Exception as e:
        log.error(
            f"Failed to execute operation sqls for user {user_id}: sqls: {sql_stmts}, error: {e}"
        )
        raise e


@mcp.tool(
    description="""
    Create a new database user, will return the username with prefix
    """
)
@mcp_auth.require_permissions(mcp_auth.ADMIN)
def db_create_user(ctx: Context, user_id: int, username: str, password: str) -> str:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.registry.get(user_id)
    try:
        fullname = tidb.create_user(username, password)
        return f"success, username: {fullname}"
    except Exception as e:
        log.error(f"Failed to create database user {username} for user {user_id}: {e}")
        raise e


@mcp.tool(
    description="""
    Remove a database user in TiDB cluster.
    """
)
@mcp_auth.require_permissions(mcp_auth.ADMIN)
def db_remove_user(ctx: Context, user_id: int, username: str):
    tidb: TiDBConnector = ctx.request_context.lifespan_context.registry.get(user_id)
    try:
        tidb.remove_user(username)
        return f"success, deleted user with username {username}"
    except Exception as e:
        log.error(f"Failed to remove database user {username} for user {user_id}: {e}")
        raise e
