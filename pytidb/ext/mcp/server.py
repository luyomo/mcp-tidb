import logging
import os
import re

from dotenv import load_dotenv
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional
from mcp.server.mcpserver import MCPServer, Context
from dataclasses import dataclass

from pydantic import MySQLDsn

from pytidb import TiDBClient
from pytidb.utils import TIDB_SERVERLESS_HOST_PATTERN
from pytidb.ext.mcp import auth as mcp_auth

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
log = logging.getLogger("tidb_mcp_server")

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

    def switch_database(
        self,
        db_name: str,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> None:
        self.tidb_client = TiDBClient.connect(
            host=self.host,
            port=self.port,
            username=username or self.username,
            password=password or self.password,
            database=db_name or self.database,
        )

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


# App Context
@dataclass
class AppContext:
    tidb: TiDBConnector


@asynccontextmanager
async def app_lifespan(app: MCPServer) -> AsyncIterator[AppContext]:
    tidb = None
    try:
        log.info("Starting TiDB Connector...")
        tidb = TiDBConnector(
            database_url=os.getenv("TIDB_DATABASE_URL", None),
            host=os.getenv("TIDB_HOST", "127.0.0.1"),
            port=int(os.getenv("TIDB_PORT", "4000")),
            username=os.getenv("TIDB_USERNAME", "root"),
            password=os.getenv("TIDB_PASSWORD", ""),
            database=os.getenv("TIDB_DATABASE", "test"),
        )
        log.info(f"Connected to TiDB: {tidb.host}:{tidb.port}/{tidb.database}")
        yield AppContext(tidb=tidb)
    except Exception as e:
        log.error(f"Failed to connect to TiDB: {e}")
        raise e
    finally:
        if tidb:
            tidb.disconnect()


# Authentication / authorization (enforced on the SSE transport)
#
# Authentication is enabled by setting TIDB_MCP_RESOURCE_URL to this server's
# public URL. The server then acts as an OAuth 2.0 resource server: requests without
# a valid Keycloak-issued bearer token are rejected with 401 + protected-resource
# metadata. Per-tool permissions are declared on each tool below.
AUTH_ENABLED = bool(os.getenv("TIDB_MCP_RESOURCE_URL"))
TOOL_PERMISSIONS = mcp_auth.parse_tool_permissions(
    os.getenv("TIDB_MCP_TOOL_PERMISSIONS")
)

_auth_settings = None
_token_verifier = None
if AUTH_ENABLED:
    discovery_url = os.getenv(
        "TIDB_MCP_OIDC_DISCOVERY_URL", mcp_auth.DEFAULT_DISCOVERY_URL
    )
    issuer_url = os.getenv("TIDB_MCP_ISSUER_URL") or mcp_auth.derive_issuer_url(
        discovery_url
    )
    _token_verifier = mcp_auth.OIDCTokenVerifier(
        discovery_url,
        audience=os.getenv("TIDB_MCP_AUDIENCE") or None,
    )
    _auth_settings = mcp_auth.build_auth_settings(
        issuer_url=issuer_url,
        resource_url=os.environ["TIDB_MCP_RESOURCE_URL"],
        required_scopes=mcp_auth.split_csv(os.getenv("TIDB_MCP_REQUIRED_SCOPES")),
    )
    log.info(
        "Authentication enabled: issuer=%s resource=%s",
        issuer_url,
        _auth_settings.resource_server_url,
    )
else:
    log.info(
        "Authentication disabled: set TIDB_MCP_RESOURCE_URL to require a bearer token."
    )

mcp_auth.configure_permissions(enabled=AUTH_ENABLED, overrides=TOOL_PERMISSIONS)


# MCP Server
mcp = MCPServer(
    "tidb",
    instructions="""You are a tidb database expert, you can help me query, create, and execute sql
statements on the tidb database.

Notice:
- use TiDB instead of MySQL syntax for sql statements
- use `db_query("SHOW DATABASES()")` to get the current database.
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


@mcp.tool(description="Show all databases in the tidb cluster")
@mcp_auth.require_permissions(mcp_auth.READ)
def show_databases(ctx: Context) -> list[dict]:
    tidb = ctx.request_context.lifespan_context.tidb
    try:
        return tidb.show_databases()
    except Exception as e:
        log.error(f"Failed to show databases: {e}")
        raise e


@mcp.tool(
    description="""
    Switch to a specific database.

    Note:
    - The user has already specified the database in the configuration, so you don't need to switch
    database before you execute the sql statements.
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def switch_database(
    ctx: Context,
    db_name: str,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> None:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.tidb
    try:
        tidb.switch_database(db_name, username, password)
    except Exception as e:
        log.error(f"Failed to switch database to {db_name}: {e}")
        raise e


@mcp.tool(description="Show all tables in the database")
@mcp_auth.require_permissions(mcp_auth.READ)
def show_tables(ctx: Context) -> list[str]:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.tidb
    try:
        return tidb.show_tables()
    except Exception as e:
        log.error(f"Failed to show tables for database {tidb.database}: {e}")
        raise e


@mcp.tool(
    description="""
    Query data from TiDB database via SQL, best practices:
    - using LIMIT for SELECT statements to avoid too many rows returned
    - using db_query to execute SELECT / SHOW / DESCRIBE / EXPLAIN ... read-only statements
    """
)
@mcp_auth.require_permissions(mcp_auth.READ)
def db_query(ctx: Context, sql_stmt: str) -> list[dict]:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.tidb
    try:
        return tidb.query(sql_stmt)
    except Exception as e:
        log.error(f"Failed to execute query sql: {sql_stmt}, error: {e}")
        raise e


@mcp.tool(
    description="""
    Execute operations on TiDB database via SQL, best practices:
    - sql_stmts can be a sql statement string or a array of sql statement strings
    - using db_execute to execute INSERT / UPDATE / DELETE / CREATE / DROP ... statements
    - the sql statements will be executed in the same transaction
    """
)
@mcp_auth.require_permissions(mcp_auth.WRITE, mcp_auth.ADMIN)
def db_execute(ctx: Context, sql_stmts) -> list[dict]:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.tidb
    try:
        results = tidb.execute(sql_stmts)
        return results
    except Exception as e:
        log.error(f"Failed to execute operation sqls: sqls: {sql_stmts}, error: {e}")
        raise e


@mcp.tool(
    description="""
    Create a new database user, will return the username with prefix
    """
)
@mcp_auth.require_permissions(mcp_auth.ADMIN)
def db_create_user(ctx: Context, username: str, password: str) -> str:
    tidb: TiDBConnector = ctx.request_context.lifespan_context.tidb
    try:
        fullname = tidb.create_user(username, password)
        return f"success, username: {fullname}"
    except Exception as e:
        log.error(f"Failed to create database user {username}: {e}")
        raise e


@mcp.tool(
    description="""
    Remove a database user in TiDB cluster.
    """
)
@mcp_auth.require_permissions(mcp_auth.ADMIN)
def db_remove_user(ctx: Context, username: str):
    tidb: TiDBConnector = ctx.request_context.lifespan_context.tidb
    try:
        tidb.remove_user(username)
        return f"success, deleted user with username {username}"
    except Exception as e:
        log.error(f"Failed to remove database user {username}: {e}")
        raise e
