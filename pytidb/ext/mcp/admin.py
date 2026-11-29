"""Temporary admin CLI for the MCP meta database.

Registers database connection profiles and their credentials into the meta
tables read by the MCP server (see ``docs/ddl/yomo_mcp_meta.sql``).  Two storage
formats are supported:

* legacy (v1): the password is sealed with AES-256-GCM under the single static
  key ``YOMO_MCP_CREDENTIAL_KEY``;
* split-key (v2): the password is sealed under a per-record DEK derived from the
  operator's master passphrase (``K_user``, via Argon2id) and the versioned
  server key (``K_server``).  Pass ``--split-key`` to use it.

Every credential is verified with a live connection test before it is saved.

This is a stop-gap for the future web UI and can be retired once it exists.

Usage:
    yomo-mcp-admin register    # create a profile + its database user
    yomo-mcp-admin add-user    # add a database user to a profile
    yomo-mcp-admin list        # show what is stored

    # seal a credential with the split-key envelope (prompts for the passphrase)
    yomo-mcp-admin register --split-key
    yomo-mcp-admin add-user --split-key
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import click

from pytidb import TiDBClient
from pytidb.ext.mcp.crypto import derive_k_user, keyring_from_env, zeroize
from pytidb.ext.mcp.store import CredentialCipher, MetaStore, connect_meta_client


@contextmanager
def _meta_store() -> Iterator[MetaStore]:
    client = connect_meta_client()
    try:
        yield MetaStore(client, CredentialCipher(), keyring_from_env())
    finally:
        client.disconnect()


def _prompt_k_user(meta: MetaStore, sub: str) -> bytes:
    """Prompt for the master passphrase and derive ``K_user`` locally.

    The passphrase is never sent anywhere: it is turned into ``K_user`` with
    Argon2id here, on the operator's machine, and only ``K_user`` is used to
    derive the ``DEK`` that seals the credential.
    """
    passphrase = click.prompt(
        "Master passphrase", hide_input=True, confirmation_prompt=True
    )
    argon2_salt = meta.get_or_create_argon2_salt(sub)
    k_user = derive_k_user(passphrase, argon2_salt)
    zeroize(passphrase)
    return k_user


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
@click.option("--db-type", prompt="Database type", default="tidb", show_default=True)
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
@click.option(
    "--split-key",
    is_flag=True,
    help="Seal the credential with the v2 split-key envelope "
    "(prompts for the master passphrase).",
)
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
    split_key: bool,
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
        if split_key:
            k_user = _prompt_k_user(meta, sub)
            user_id = meta.insert_connection_user_v2(
                pt_id=db_id,
                user_name=user_name,
                password=password,
                k_user=k_user,
                description=user_description,
            )
        else:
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
@click.option(
    "--split-key",
    is_flag=True,
    help="Seal the credential with the v2 split-key envelope "
    "(prompts for the master passphrase).",
)
def add_user(
    db_id: int,
    user_name: str,
    password: str,
    description: str,
    split_key: bool,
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
        if split_key:
            k_user = _prompt_k_user(meta, profile["sub"])
            user_id = meta.insert_connection_user_v2(
                pt_id=db_id,
                user_name=user_name,
                password=password,
                k_user=k_user,
                description=description,
            )
        else:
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
