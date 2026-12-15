from typing import Literal

import click
import asyncio

from pytidb.ext.mcp import auth as mcp_auth
from pytidb.ext.mcp.server import (
    AUTH_ENABLED,
    configure_internal_listener,
    mcp,
    log,
    run_regional_http_servers,
)


@click.command()
@click.option(
    "--transport",
    type=click.Choice(["stdio", "streamable-http"]),
    default="stdio",
    help="Transport type",
)
@click.option(
    "--host",
    default="127.0.0.1",
    help="Host to bind to (streamable-http transport only)",
)
@click.option(
    "--port",
    type=int,
    default=8000,
    help="Port to bind to (streamable-http transport only)",
)
@click.option(
    "--path",
    default="/mcp",
    help="HTTP path of the MCP endpoint (streamable-http transport only)",
)
def main(
    transport: Literal["stdio", "streamable-http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp",
):
    log.info("Starting yomo mcp server...")
    if transport == "streamable-http":
        if not AUTH_ENABLED:
            log.warning(
                "streamable-http transport is running without authentication. "
                "Set YOMO_MCP_RESOURCE_URL to require a bearer token."
            )
        # In mcp 2.x, transport-specific params (host/port) moved off the
        # MCPServer constructor onto run().
        if configure_internal_listener():
            asyncio.run(
                run_regional_http_servers(
                    host=host, port=port, streamable_http_path=path
                )
            )
        else:
            mcp.run(
                transport="streamable-http",
                host=host,
                port=port,
                streamable_http_path=path,
            )
    else:
        if AUTH_ENABLED:
            log.warning(
                "Authentication is configured but only enforced on the "
                "streamable-http transport; stdio runs unauthenticated."
            )
            mcp_auth.configure_permissions(enabled=False)
        mcp.run(transport="stdio")
