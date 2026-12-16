from typing import Literal

import click
import asyncio

from pytidb.ext.mcp import auth as mcp_auth
from pytidb.ext.mcp.server import (
    AUTH_ENABLED,
    configure_http_authentication,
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
@click.option(
    "--insecure-no-auth",
    is_flag=True,
    default=False,
    help="Allow streamable-http without YOMO_MCP_RESOURCE_URL (local tests only).",
)
def main(
    transport: Literal["stdio", "streamable-http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp",
    insecure_no_auth: bool = False,
):
    log.info("Starting yomo mcp server...")
    if transport == "streamable-http":
        if not AUTH_ENABLED and not insecure_no_auth:
            # Fail closed (R37): without a bearer token the ownership filter would
            # be skipped, so every reachable credential could be used by anyone.
            raise click.ClickException(
                "streamable-http requires authentication: set YOMO_MCP_RESOURCE_URL "
                "to this server's public URL, or pass --insecure-no-auth for local "
                "tests only."
            )
        # With authentication on, a request without a token must not resolve a
        # credential; with --insecure-no-auth we deliberately allow it for tests.
        configure_http_authentication(require_subject=not insecure_no_auth)
        if not AUTH_ENABLED:
            log.warning(
                "streamable-http is running WITHOUT authentication "
                "(--insecure-no-auth); do not expose it beyond local tests."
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
