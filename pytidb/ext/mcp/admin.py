"""Temporary admin CLI for the MCP meta database.

Registers database connection profiles and their credentials into the meta
tables read by the MCP server (see ``docs/ddl/yomo_mcp_meta.sql``).  Credentials
are sealed with AES-256-GCM before they are stored, using the same key as the
server (``YOMO_MCP_CREDENTIAL_KEY``).

Every credential is verified with a live connection test before it is saved.

This is a stop-gap for the future web UI and can be retired once it exists.

Usage:
    yomo-mcp-admin register    # create a profile + its database user
    yomo-mcp-admin add-user    # add a database user to a profile
    yomo-mcp-admin list        # show what is stored
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import click

from pytidb import TiDBClient
from pytidb.ext.mcp.store import CredentialCipher, MetaStore, connect_meta_client


@contextmanager
def _meta_store() -> Iterator[MetaStore]:
    client = connect_meta_client()
    try:
        yield MetaStore(client, CredentialCipher())
    finally:
        client.disconnect()


def _test_connection(
    endpoint: str, port: int, user_name: str, password: str, db_name: str
) -> None:
    """Verify the credentials with a live connection; abort on failure."""
    click.echo(f"Testing {user_name}@{endpoint}:{port}/{db_name} ...")
    client = TiDBClient.connect(
        host=endpoint,
        port=port,
        username=user_name,
        password=password,
        database=db_name,
    )
    try:
        client.query("SELECT 1").scalar()
    except Exception as exc:
        raise click.ClickException(f"Connection test failed: {exc}")
    finally:
        client.disconnect()
    click.secho("Connection test succeeded.", fg="green")


@click.group()
def main() -> None:
    """Manage yomo MCP connection profiles and credentials in the meta database."""


@main.command("register")
@click.option("--sub", prompt="OIDC sub (owner)")
@click.option("--db-name", prompt="Database name")
@click.option(
    "--db-type", prompt="Database type", default="tidb", show_default=True
)
@click.option("--endpoint", prompt="Endpoint (host)")
@click.option("--port", prompt="Port", default=4000, type=int, show_default=True)
@click.option("--description", prompt="Profile description", default="")
@click.option("--user-name", prompt="Database user name")
@click.option(
    "--password",
    prompt="Database password",
    hide_input=True,
    confirmation_prompt=True,
)
@click.option("--user-description", prompt="User description", default="")
def register(
    sub: str,
    db_name: str,
    db_type: str,
    endpoint: str,
    port: int,
    description: str,
    user_name: str,
    password: str,
    user_description: str,
) -> None:
    """Create a connection profile and its database user, after a successful test."""
    _test_connection(endpoint, port, user_name, password, db_name)
    with _meta_store() as meta:
        db_id = meta.insert_connection(
            sub=sub,
            db_name=db_name,
            db_type=db_type,
            endpoint=endpoint,
            port=port,
            description=description,
        )
        user_id = meta.insert_connection_user(
            pt_id=db_id,
            user_name=user_name,
            password=password,
            description=user_description,
        )
    click.secho(
        f"Saved: connection profile id={db_id}, database user id={user_id}",
        fg="green",
    )


@main.command("add-user")
@click.option("--db-id", prompt="Connection profile id (see `list`)", type=int)
@click.option("--user-name", prompt="Database user name")
@click.option(
    "--password",
    prompt="Database password",
    hide_input=True,
    confirmation_prompt=True,
)
@click.option("--description", prompt="User description", default="")
def add_user(
    db_id: int, user_name: str, password: str, description: str
) -> None:
    """Add a database user (credential) to an existing connection profile."""
    with _meta_store() as meta:
        profile = meta.get_connection(db_id)
        if profile is None:
            raise click.ClickException(f"No connection profile with id={db_id}")
        _test_connection(
            profile["endpoint"],
            profile["port"],
            user_name,
            password,
            profile["db_name"],
        )
        user_id = meta.insert_connection_user(
            pt_id=db_id,
            user_name=user_name,
            password=password,
            description=description,
        )
    click.secho(
        f"Saved: database user id={user_id} for connection profile id={db_id}",
        fg="green",
    )


@main.command("list")
@click.option("--sub", default=None, help="Only show profiles owned by this sub")
def list_cmd(sub: str | None) -> None:
    """List connection profiles and their database users."""
    with _meta_store() as meta:
        connections = meta.list_connections(sub)
        if not connections:
            click.echo("No connection profiles found.")
            return
        for conn in connections:
            click.echo(
                f"[{conn['id']}] {conn['db_name']} ({conn['db_type']}) "
                f"-> {conn['endpoint']}:{conn['port']} "
                f"owner={conn['sub']} {conn['description'] or ''}".rstrip()
            )
            for user in meta.list_connection_users(conn["id"]):
                click.echo(
                    f"    - user id={user['id']} user_name={user['user_name']} "
                    f"credentials={user['masked_credentials']} "
                    f"{user['description'] or ''}".rstrip()
                )


if __name__ == "__main__":
    main()
