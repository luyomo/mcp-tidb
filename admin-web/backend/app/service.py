"""Domain logic for managing connection profiles and credentials.

Thin layer over the MCP meta store (``pytidb.ext.mcp.store``): it enforces
ownership (every row belongs to the caller's OIDC ``sub``) and verifies new
credentials with a live connection test before anything is persisted.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from pytidb import TiDBClient
from pytidb.ext.mcp.store import MetaStore, connect_meta_client

log = logging.getLogger("mcp_admin.service")

#: A connection probe provided by the admin route, executed through this
#: region's internal MCP listener.
ConnectionProbe = Callable[..., str]


class NotFoundError(Exception):
    """The requested profile / user does not exist."""


class ForbiddenError(Exception):
    """The resource exists but belongs to a different owner."""


class ConflictError(Exception):
    """The request conflicts with current state (e.g. in-use resource)."""


class ConnectionTestError(Exception):
    """The supplied credentials failed a live connection test."""


class InvalidRequestError(Exception):
    """The request is malformed (maps to HTTP 400)."""


#: States from which a user DELETE is accepted (PE5).  ``creating`` / ``deleting``
#: are mid-flight worker states and ``deleted`` is terminal; a DELETE from any of
#: them is a 409 (``deleted`` rows are filtered out earlier and return 404).
_DELETABLE_ENDPOINT_STATES = frozenset(
    {"requested", "pending_acceptance", "ready", "failed", "rejected", "expired"}
)


class AdminService:
    """Owns the meta-database client and the ownership rules for the API."""

    def __init__(
        self,
        *,
        mcp_server_url: str | None = None,
        region: str | None = None,
        private_endpoints_enabled: bool = False,
        default_plan: str = "free",
    ) -> None:
        self._client = connect_meta_client()
        self._meta = MetaStore(self._client, region=region)
        self.mcp_server_url = (mcp_server_url or "").rstrip("/") or None
        self.region = region
        self.private_endpoints_enabled = private_endpoints_enabled
        self.default_plan = default_plan

    def close(self) -> None:
        self._client.disconnect()

    def assert_deployment_region(self) -> None:
        """Fail startup unless the meta DB is bound to this admin's region."""
        if not self.region:
            raise RuntimeError("MCP_ADMIN_REGION is required")
        configured_region = self._meta.get_deployment_region()
        if configured_region != self.region:
            raise RuntimeError(
                "Meta DB region mismatch: "
                f"deployment_info.region={configured_region!r}, "
                f"MCP_ADMIN_REGION={self.region!r}"
            )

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
            log.warning("passphrase verification failed (cause=%s)", type(exc).__name__)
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

    def saved_target(self, sub: str, db_id: int, k_user: bytes) -> dict[str, Any]:
        """Return the decrypted connection target of a saved connection.

        Opens the (two-layer) stored password with the caller-supplied
        ``k_user``; the connection's first saved credential is used.  The
        caller (the route) then runs the reachability test -- possibly from the
        connection's own region rather than from the admin backend.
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
        return {
            "endpoint": target.endpoint,
            "port": int(target.port),
            "user_name": target.user_name,
            "password": target.password,
            "db_name": target.db_name,
        }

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
        region: str = "",
        is_public: bool = False,
        private_endpoint_id: int | None = None,
        verify: ConnectionProbe | None = None,
    ) -> dict[str, Any]:
        # If a private endpoint is selected, validate it is ready, in this
        # region, owned by the caller (or shared), and that the connection host
        # matches one of its private DNS names. Force is_public off.
        if private_endpoint_id is not None:
            is_public = False
            self._validate_private_endpoint_for_connection(
                sub, private_endpoint_id, endpoint
            )
        # Verify before persisting: never store unreachable credentials. The
        # probe always runs through this deployment's regional MCP.
        (verify or self.test_connection)(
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
            region=self.region or "",
            is_public=is_public,
            private_endpoint_id=private_endpoint_id,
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
        region: str = "",
        is_public: bool = False,
        private_endpoint_id: int | None = None,
    ) -> dict[str, Any]:
        self._owned_connection(sub, db_id)
        if private_endpoint_id is not None:
            is_public = False
            self._validate_private_endpoint_for_connection(
                sub, private_endpoint_id, endpoint
            )
        self._meta.update_connection(
            db_id,
            db_name=db_name,
            db_type=db_type,
            endpoint=endpoint,
            port=port,
            description=description,
            cluster_name=cluster_name,
            region=self.region or "",
            is_public=is_public,
            private_endpoint_id=private_endpoint_id,
        )
        return self._owned_connection(sub, db_id)

    def delete_connection(self, sub: str, db_id: int) -> None:
        self._owned_connection(sub, db_id)
        self._meta.delete_connection(db_id)

    # -- private endpoints ----------------------------------------------------

    def _owned_private_endpoint(self, sub: str, endpoint_id: int) -> dict[str, Any]:
        row = self._meta.get_private_endpoint(endpoint_id, sub=sub)
        if row is None:
            raise NotFoundError(f"No private endpoint with id={endpoint_id}")
        return row

    @staticmethod
    def _private_endpoint_out(row: dict[str, Any]) -> dict[str, Any]:
        """Shape a private_endpoint row for the API (no internal columns)."""
        return {
            "id": int(row["id"]),
            "display_name": row["display_name"],
            "cluster_type": row["cluster_type"],
            "service_name": row["service_name"],
            "state": row["state"],
            "vpce_id": row.get("vpce_id"),
            "private_dns_names": list(row.get("private_dns_names") or []),
            "az_count": row.get("az_count"),
            "error_message": row.get("error_message"),
            "kind": row["kind"],
            "used_by": int(row.get("used_by") or 0),
            "requested_at": (
                row["requested_at"].isoformat() if row.get("requested_at") else None
            ),
            "ready_at": (row["ready_at"].isoformat() if row.get("ready_at") else None),
        }

    def _validate_private_endpoint_for_connection(
        self, sub: str, endpoint_id: int, endpoint_host: str
    ) -> None:
        """Check an endpoint is ready, in-region, owned/shared, and host matches."""
        row = self._owned_private_endpoint(sub, endpoint_id)
        if row["state"] != "ready":
            raise ForbiddenError(
                f"Private endpoint {endpoint_id} is not ready (state={row['state']})"
            )
        if row.get("region") and self.region and row["region"] != self.region:
            raise ForbiddenError("Private endpoint belongs to a different region")
        dns_names = row.get("private_dns_names") or []
        host = endpoint_host.strip().lower()
        if not any(
            host == d.lower() or host.endswith("." + d.lower()) for d in dns_names
        ):
            raise ForbiddenError(
                "Connection host does not match the private endpoint's DNS names"
            )

    def list_private_endpoints(self, sub: str) -> list[dict[str, Any]]:
        return [
            self._private_endpoint_out(row)
            for row in self._meta.list_private_endpoints(sub)
        ]

    def get_private_endpoint_options(self, sub: str) -> dict[str, Any]:
        plan = self._meta.get_plan(sub, default_plan=self.default_plan)
        used = self._meta.count_dedicated_endpoints(sub)
        # Find the region's shared_starter row (if seeded).
        shared = None
        for row in self._meta.list_private_endpoints(sub):
            if row["kind"] == "shared_starter":
                shared = {
                    "id": int(row["id"]),
                    "private_dns_names": list(row.get("private_dns_names") or []),
                }
                break
        return {
            "region": self.region or "",
            "plan": plan["code"],
            "limit": int(plan["max_private_endpoints"]),
            "used": used,
            "allowed_cluster_types": ["essential", "dedicated", "premium"],
            "shared_starter": shared,
        }

    def create_private_endpoint(
        self,
        sub: str,
        *,
        display_name: str,
        cluster_type: str,
        service_name: str,
    ) -> dict[str, Any]:
        if not self.region:
            raise RuntimeError("MCP_ADMIN_REGION is required")
        # Reject a service name from another region with a clear 400 (fast
        # feedback); the worker re-checks this authoritatively.
        expected_prefix = f"com.amazonaws.vpce.{self.region}."
        if not service_name.startswith(expected_prefix):
            raise InvalidRequestError(
                f"service_name must belong to region {self.region} "
                f"({expected_prefix}...)."
            )
        if cluster_type == "starter":
            raise ForbiddenError(
                "Starter clusters use the shared endpoint; do not create a dedicated one."
            )
        # Plan limit + pending-request throttle.
        plan = self._meta.get_plan(sub, default_plan=self.default_plan)
        limit = int(plan["max_private_endpoints"])
        used = self._meta.count_dedicated_endpoints(sub)
        if used >= limit:
            raise ForbiddenError(
                f"Plan '{plan['code']}' allows {limit} private endpoint(s); "
                f"you already have {used}."
            )
        pending = self._meta.count_pending_private_endpoints(sub)
        if pending >= 2:
            raise ForbiddenError(
                "You already have 2 private endpoint requests in progress; "
                "wait for them to finish."
            )
        endpoint_id = self._meta.insert_private_endpoint(
            sub=sub,
            region=self.region,
            kind="dedicated",
            cluster_type=cluster_type,
            display_name=display_name,
            service_name=service_name,
        )
        self._meta.insert_private_endpoint_event(
            endpoint_id=endpoint_id,
            actor=sub,
            action="requested",
            detail=f"service_name={service_name}",
        )
        row = self._meta.get_private_endpoint(endpoint_id, sub=sub)
        assert row is not None
        return self._private_endpoint_out(row)

    def get_private_endpoint(self, sub: str, endpoint_id: int) -> dict[str, Any]:
        return self._private_endpoint_out(
            self._owned_private_endpoint(sub, endpoint_id)
        )

    def delete_private_endpoint(self, sub: str, endpoint_id: int) -> None:
        row = self._owned_private_endpoint(sub, endpoint_id)
        if row["kind"] == "shared_starter":
            raise ForbiddenError("The shared starter endpoint cannot be deleted.")
        if row["state"] not in _DELETABLE_ENDPOINT_STATES:
            raise ConflictError(
                f"A private endpoint in state '{row['state']}' cannot be deleted."
            )
        if self._meta.count_connections_using_endpoint(endpoint_id) > 0:
            raise ConflictError(
                "This private endpoint is used by one or more connections; "
                "remove them before deleting."
            )
        # Compare-and-set: only move the row if it is still in the state we just
        # read. The worker may have advanced it (e.g. recorded a vpce_id) in the
        # meantime; a 0-row write means it moved on, so return 409 instead of
        # clobbering the newer state and orphaning a live endpoint (PE21).
        if not self._meta.set_private_endpoint_state(
            endpoint_id, "delete_requested", expected=row["state"]
        ):
            raise ConflictError(
                "The private endpoint changed state; refresh and try again."
            )
        self._meta.insert_private_endpoint_event(
            endpoint_id=endpoint_id,
            actor=sub,
            action="delete_requested",
        )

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
        verify: ConnectionProbe | None = None,
    ) -> dict[str, Any]:
        profile = self._owned_connection(sub, db_id)
        (verify or self.test_connection)(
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
        verify: ConnectionProbe | None = None,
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
            (verify or self.test_connection)(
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

    def connection_for_user(self, sub: str, user_id: int) -> dict[str, Any]:
        """Return the connection profile a credential belongs to (ownership-checked).

        Used by the admin route to pick the right region's MCP when verifying a
        credential update.
        """
        profile, _ = self._owned_user(sub, user_id)
        return profile

    def delete_user(self, sub: str, user_id: int) -> None:
        self._owned_user(sub, user_id)
        self._meta.delete_connection_user(user_id)

    # -- API keys (generic typed credential pattern) -------------------------

    def _owned_api_key(self, sub: str, api_key_id: int) -> dict[str, Any]:
        row = self._meta.get_api_key(api_key_id)
        if row is None:
            raise NotFoundError(f"No API key with id={api_key_id}")
        if row["sub"] != sub:
            raise ForbiddenError("API key belongs to another user")
        return row

    @staticmethod
    def _api_key_out(row: dict[str, Any]) -> dict[str, Any]:
        """Shape an API-key row for the API (metadata only, no envelope)."""
        return {
            "id": int(row["id"]),
            "sub": row["sub"],
            "name": row["name"],
            "kind": row["kind"],
            "key_id": row["key_id"] or "",
            "description": row["description"] or "",
            "has_secret": bool(row["has_secret"]),
        }

    def list_api_keys(
        self, sub: str, *, include_pending: bool = False
    ) -> list[dict[str, Any]]:
        """List the caller's API keys (secrets omitted)."""
        return self._meta.list_api_keys(sub, include_pending=include_pending)

    def get_api_key(self, sub: str, api_key_id: int) -> dict[str, Any]:
        return self._api_key_out(self._owned_api_key(sub, api_key_id))

    def create_api_key(
        self,
        sub: str,
        *,
        name: str,
        kind: str,
        key_id: str,
        description: str,
        secret: str,
        k_user: bytes,
    ) -> dict[str, Any]:
        # Unlike a database credential there is no live connection to test, so
        # the key is sealed and stored as-is.
        api_key_id = self._meta.insert_api_key_v2(
            sub=sub,
            name=name,
            kind=kind,
            key_id=key_id,
            secret=secret,
            k_user=k_user,
            description=description,
        )
        row = self._meta.get_api_key(api_key_id)
        assert row is not None
        return self._api_key_out(row)

    def update_api_key(
        self,
        sub: str,
        api_key_id: int,
        *,
        name: str | None,
        kind: str | None,
        key_id: str | None,
        description: str | None,
        secret: str | None,
        k_user: bytes | None,
    ) -> dict[str, Any]:
        row = self._owned_api_key(sub, api_key_id)
        new_name = name if name is not None else row["name"]
        new_kind = kind if kind is not None else row["kind"]
        new_key_id = key_id if key_id is not None else (row["key_id"] or "")
        new_description = (
            description if description is not None else (row["description"] or "")
        )
        if secret:
            if k_user is None:
                raise ForbiddenError(
                    "A master passphrase is required to update a sealed secret"
                )
            self._meta.update_api_key_v2(
                api_key_id,
                name=new_name,
                kind=new_kind,
                key_id=new_key_id,
                secret=secret,
                k_user=k_user,
                description=new_description,
            )
        else:
            # `kind` is bound into the envelope's AAD, so changing it would make
            # the stored secret undecryptable; a metadata-only update must leave
            # it alone.
            if new_kind != row["kind"]:
                raise ForbiddenError(
                    "Changing the key kind requires re-entering the secret"
                )
            self._meta.update_api_key_meta(
                api_key_id,
                name=new_name,
                key_id=new_key_id,
                description=new_description,
            )
        updated = self._meta.get_api_key(api_key_id)
        assert updated is not None
        return self._api_key_out(updated)

    def delete_api_key(self, sub: str, api_key_id: int) -> None:
        self._owned_api_key(sub, api_key_id)
        self._meta.delete_api_key(api_key_id)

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
        for key_row in self._meta.list_api_key_envelopes(sub):
            secret = self._meta.open_api_key_secret(key_row, old_k_user)
            self._meta.update_api_key_v2(
                int(key_row["id"]),
                name=key_row["name"],
                kind=key_row["kind"],
                key_id=key_row["key_id"] or "",
                secret=secret,
                k_user=new_k_user,
                description=key_row["description"] or "",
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
