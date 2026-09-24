from typing import Literal

import click

from pytidb.ext.mcp.server import mcp, log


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
        # In mcp 2.x, transport-specific params (host/port) moved off the
        # MCPServer constructor onto run().
        mcp.run(transport="sse", host=host, port=port)
    else:
        mcp.run(transport="stdio")
