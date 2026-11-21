from typing import Literal

import click

from pytidb.ext.mcp import auth as mcp_auth
from pytidb.ext.mcp.server import AUTH_ENABLED, mcp, log


@click.command()
@click.option(
    "--transport",
    type=click.Choice(["stdio", "sse"]),
    default="stdio",
    help="Transport type",
)
@click.option(
    "--host",
    default="127.0.0.1",
    help="Host to bind to (SSE transport only)",
)
@click.option(
    "--port",
    type=int,
    default=8000,
    help="Port to bind to (SSE transport only)",
)
def main(
    transport: Literal["stdio", "sse"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
):
    log.info("Starting tidb mcp server...")
    if transport == "sse":
        if not AUTH_ENABLED:
            log.warning(
                "SSE transport is running without authentication. "
                "Set TIDB_MCP_RESOURCE_URL to require a bearer token."
            )
        # In mcp 2.x, transport-specific params (host/port) moved off the
        # MCPServer constructor onto run().
        mcp.run(transport="sse", host=host, port=port)
    else:
        if AUTH_ENABLED:
            log.warning(
                "Authentication is configured but only enforced on the SSE transport; "
                "stdio runs unauthenticated."
            )
            mcp_auth.configure_permissions(enabled=False)
        mcp.run(transport="stdio")
