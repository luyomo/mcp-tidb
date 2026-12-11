"""Domain logic for managing connection profiles and credentials.

Thin layer over the MCP meta store (``pytidb.ext.mcp.store``): it enforces
ownership (every row belongs to the caller's OIDC ``sub``) and verifies new
credentials with a live connection test before anything is persisted.
"""

from __future__ import annotations

import logging
from typing import Any

from pytidb import TiDBClient
from pytidb.ext.mcp.store import MetaStore, connect_meta_client

log = logging.getLogger("mcp_admin.service")


class NotFoundError(Exception):
    """The requested profile / user does not exist."""


class ForbiddenError(Exception):
    """The resource exists but belongs to a different owner."""


class ConnectionTestError(Exception):
    """The supplied credentials failed a live connection test."""


class AdminService:
    """Owns the meta-database client and the ownership rules for the API."""

    def __init__(self) -> None:
        self._client = connect_meta_client()
        self._meta = MetaStore(self._client)

    def close(self) -> None:
        self._client.disconnect()

    def argon2_salt(self, sub: str) -> bytes:
        """Return (create on first use) the caller's per-``sub`` Argon2id salt.

        The SPA fetches this to derive ``K_user`` in the browser; the salt is
        not secret but must be stable per user.
        """
        return self._meta.get_or_create_argon2_salt(sub)

    def verify_passphrase(self, sub: str, k_user: bytes) -> bool:
        """Check whether ``k_user`` matches the caller's stored passphrase.

        On first use the check blob is seeded from ``k_user`` (returns True);
        subsequent calls compare against the stored blob.  A wrong passphrase
        (or a missing server key) returns ``False``.
        """
        try:
            return self._meta.verify_k_user(sub, k_user)
        except Exception as exc:  # noqa: BLE001 - never leak crypto internals
            log.warning("passphrase verification failed: %s", exc)
            return False

    # -- ownership helpers ---------------------------------------------------

    def _owned_connection(self, sub: str, db_id: int) -> dict[str, Any]:
        profile = self._meta.get_connection(db_id)
        if profile is None:
            raise NotFoundError(f"No connection profile with id={db_id}")
        if profile["sub"] != sub:
            raise ForbiddenError("Connection profile belongs to another user")
        return profile

    def _owned_user(
        self, sub: str, user_id: int
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        user = self._meta.get_connection_user(user_id)
        if user is None:
            raise NotFoundError(f"No database user with id={user_id}")
        profile = self._owned_connection(sub, int(user["pt_id"]))
        return profile, user

    # -- connection test -----------------------------------------------------

    def test_connection(
        self,
        *,
        endpoint: str,
        port: int,
        user_name: str,
        password: str,
        db_name: str,
    ) -> str:
        """Open a live connection and return the server version, or raise."""
        client = None
        try:
            client = TiDBClient.connect(
                host=endpoint,
                port=port,
                username=user_name,
                password=password,
                database=db_name,
            )
            return str(client.query("SELECT VERSION()").scalar())
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller as 400
            raise ConnectionTestError(str(exc)) from exc
        finally:
            if client is not None:
                client.disconnect()

    def test_saved_connection(self, sub: str, db_id: int, k_user: bytes) -> str:
        """Test a saved connection by decrypting its stored credential.

        Opens the (two-layer) stored password with the caller-supplied
        ``k_user`` and runs a live connection test.  The connection's first
        saved credential is used.
        """
        self._owned_connection(sub, db_id)
        users = self._meta.list_connection_users(db_id)
        if not users:
            raise ConnectionTestError("No credential is saved for this connection")
        try:
            target = self._meta.resolve(int(users[0]["id"]), k_user=k_user)
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller as 400
            raise ConnectionTestError(
                f"Could not decrypt the stored credential: {exc}"
            ) from exc
        return self.test_connection(
            endpoint=target.endpoint,
            port=int(target.port),
            user_name=target.user_name,
            password=target.password,
            db_name=target.db_name,
        )

    # -- connection profiles -------------------------------------------------

    def list_connections(self, sub: str) -> list[dict[str, Any]]:
        return self._meta.list_connections(sub)

    def list_keys(
        self, sub: str, *, include_pending: bool = False
    ) -> list[dict[str, Any]]:
        """List the caller's credential keys with their connection context.

        Each key is a row in ``connection_users`` joined with its profile, so the
        UI can show which connection a key opens and let the user pick which
        keys to unlock on the MCP server.  ``include_pending`` also returns rows
        whose sealed password was cleared by a passphrase reset (reported via
        ``has_secret`` = ``False``), so the UI can prompt for re-registration.
        """
        return self._meta.list_keys(sub, include_pending=include_pending)

    def get_connection(self, sub: str, db_id: int) -> dict[str, Any]:
        return self._owned_connection(sub, db_id)

    def create_connection(
        self,
        sub: str,
        *,
        db_name: str,
        db_type: str,
        endpoint: str,
        port: int,
        description: str,
        user_name: str,
        password: str,
        user_description: str,
        k_user: bytes,
        cluster_name: str = "",
    ) -> dict[str, Any]:
        # Verify before persisting: never store unreachable credentials.
        self.test_connection(
            endpoint=endpoint,
            port=port,
            user_name=user_name,
            password=password,
            db_name=db_name,
        )
        db_id = self._meta.insert_connection(
            sub=sub,
            db_name=db_name,
            db_type=db_type,
            endpoint=endpoint,
            port=port,
            description=description,
            cluster_name=cluster_name,
        )
        self._meta.insert_connection_user_v2(
            pt_id=db_id,
            user_name=user_name,
            password=password,
            k_user=k_user,
            description=user_description,
        )
        return self._owned_connection(sub, db_id)

    def update_connection(
        self,
        sub: str,
        db_id: int,
        *,
        db_name: str,
        db_type: str,
        endpoint: str,
        port: int,
        description: str,
        cluster_name: str = "",
    ) -> dict[str, Any]:
        self._owned_connection(sub, db_id)
        self._meta.update_connection(
            db_id,
            db_name=db_name,
            db_type=db_type,
            endpoint=endpoint,
            port=port,
            description=description,
            cluster_name=cluster_name,
        )
        return self._owned_connection(sub, db_id)

    def delete_connection(self, sub: str, db_id: int) -> None:
        self._owned_connection(sub, db_id)
        self._meta.delete_connection(db_id)

    # -- database users (credentials) ----------------------------------------

    def list_users(self, sub: str, db_id: int) -> list[dict[str, Any]]:
        self._owned_connection(sub, db_id)
        return self._meta.list_connection_users(db_id)

    def add_user(
        self,
        sub: str,
        db_id: int,
        *,
        user_name: str,
        password: str,
        description: str,
        k_user: bytes,
    ) -> dict[str, Any]:
        profile = self._owned_connection(sub, db_id)
        self.test_connection(
            endpoint=profile["endpoint"],
            port=profile["port"],
            user_name=user_name,
            password=password,
            db_name=profile["db_name"],
        )
        user_id = self._meta.insert_connection_user_v2(
            pt_id=db_id,
            user_name=user_name,
            password=password,
            k_user=k_user,
            description=description,
        )
        user = self._meta.get_connection_user(user_id)
        assert user is not None
        return user

    def update_user(
        self,
        sub: str,
        user_id: int,
        *,
        user_name: str | None,
        password: str | None,
        description: str | None,
        k_user: bytes | None,
    ) -> dict[str, Any]:
        profile, user = self._owned_user(sub, user_id)
        new_name = user_name or user["user_name"]
        new_description = (
            description if description is not None else (user["description"] or "")
        )
        new_password = password or None
        if new_password:
            if k_user is None:
                raise ForbiddenError(
                    "A master passphrase is required to update a credential"
                )
            self.test_connection(
                endpoint=profile["endpoint"],
                port=profile["port"],
                user_name=new_name,
                password=new_password,
                db_name=profile["db_name"],
            )
            self._meta.update_connection_user_v2(
                user_id,
                user_name=new_name,
                password=new_password,
                k_user=k_user,
                description=new_description,
            )
        else:
            self._meta.update_connection_user(
                user_id,
                user_name=new_name,
                description=new_description,
            )
        updated = self._meta.get_connection_user(user_id)
        assert updated is not None
        return updated

    def delete_user(self, sub: str, user_id: int) -> None:
        self._owned_user(sub, user_id)
        self._meta.delete_connection_user(user_id)

    # -- master passphrase reset ---------------------------------------------

    def change_passphrase(
        self, sub: str, *, old_k_user: bytes, new_k_user: bytes
    ) -> int:
        """Re-encrypt every credential the caller owns under a new passphrase.

        Verifies the current passphrase (``old_k_user``), then decrypts and
        re-seals each stored credential with ``new_k_user`` and moves the
        passphrase check blob to the new key.  Returns how many credentials were
        re-encrypted.  The target database passwords are never changed.
        """
        if self._meta.get_k_user_check(sub) is None:
            raise ForbiddenError(
                "No master passphrase is set yet; use the reset flow instead"
            )
        if not self._meta.verify_k_user(sub, old_k_user):
            raise ForbiddenError("The current passphrase is incorrect")
        rows = self._meta.list_keys(sub)
        count = 0
        for row in rows:
            user_id = int(row["user_id"])
            target = self._meta.resolve(user_id, k_user=old_k_user)
            self._meta.update_connection_user_v2(
                user_id,
                user_name=target.user_name,
                password=target.password,
                k_user=new_k_user,
                description=row["description"] or "",
            )
            count += 1
        self._meta.overwrite_k_user_check(sub, new_k_user)
        return count

    def reset_all_credentials(self, sub: str) -> int:
        """Reset the caller's passphrase material after a forgotten passphrase.

        Drops the passphrase check blob and clears every sealed credential
        envelope the caller owns.  The sealed passwords are unrecoverable
        without the old passphrase, so they are removed and the owner
        re-registers each credential (one by one) under a new passphrase.
        Connection profiles and user names are kept.  Returns how many sealed
        credentials were cleared.
        """
        cleared = self._meta.clear_owned_envelopes(sub)
        self._meta.clear_k_user_check(sub)
        return cleared
