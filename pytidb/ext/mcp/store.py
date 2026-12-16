"""Read-only access to the MCP meta database.

The MCP server keeps its connection registry in a small "meta" schema
(``yomo_mcp_meta``, see ``docs/ddl/yomo_mcp_meta.sql``):

* ``connections``       - connection profiles (endpoint / port / database ...)
* ``connection_users``  - the database users (credentials) of a profile
* ``user_keys``         - per-user Argon2id salt and passphrase check blob

The schema is **read-only** from the server's point of view: rows are written by
an external provisioning process.  This module only reads them and decrypts the
stored credentials, so tools can open a connection on the user's behalf.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional

from pytidb import TiDBClient
from pytidb.ext.mcp.crypto import (
    KEY_LEN,
    SALT_LEN,
    SealedCredential,
    ServerKeyring,
    build_apikey_inner_aad,
    build_apikey_outer_aad,
    build_inner_aad,
    build_outer_aad,
    derive_inner_key,
    deserialize_sealed,
    keyring_from_env,
    open_check_blob,
    open_two_layer,
    open_two_layer_with_inner_key,
    rewrap_outer,
    seal_check_blob,
    seal_two_layer,
    serialize_sealed,
    unwrap_dek,
    wrap_dek,
    zeroize,
)

log = logging.getLogger("yomo_mcp_server.store")

#: Database holding the meta tables.  Overridable with ``YOMO_MCP_META_DATABASE``.
DEFAULT_META_DATABASE = "yomo_mcp_meta"


class CredentialLockedError(RuntimeError):
    """A sealed credential was requested without an unlock for its owner."""


@dataclass
class _UnlockSession:
    """One user's live unlock: a per-unlock wrapping key and their wrapped keys."""

    kek: bytearray  # 32-byte random key, generated per unlock -- never K_server
    # cred_id -> (wrapped_key, key_version)
    entries: dict[int, tuple[bytearray, int]]
    expires_at: Optional[float]  # monotonic deadline; ``None`` means never


class UnlockStore:
    """Process-wide, RAM-only store of unlocked per-credential inner keys.

    An unlock derives each of the owner's user-gated inner keys once and
    immediately re-wraps it under a **fresh random key** (the session ``kek``)
    generated for that unlock -- never ``K_server`` and never persisted.  Both
    the ``kek`` and the wrapped keys live only in this process's memory, keyed
    by ``sub`` so one user's unlock can never satisfy another's request, and are
    zeroized when their TTL lapses, when invalidated, on :meth:`lock` /
    :meth:`clear`, or at process exit.

    The TTL is **absolute**: the deadline is fixed at unlock time and is never
    refreshed by reads, so a session auto-locks once the chosen window elapses.
    A TTL of ``None`` (or any non-positive value) means *forever* -- the session
    stays unlocked until invalidated, manually locked, or process exit.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, _UnlockSession] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _deadline(ttl_seconds: Optional[float]) -> Optional[float]:
        """Absolute monotonic deadline for a TTL, or ``None`` for *forever*."""
        if ttl_seconds is None or float(ttl_seconds) <= 0:
            return None
        return time.monotonic() + float(ttl_seconds)

    @staticmethod
    def _is_expired(session: _UnlockSession) -> bool:
        return session.expires_at is not None and time.monotonic() >= session.expires_at

    def put_session(
        self,
        sub: str,
        *,
        kek: bytes,
        entries: dict[int, tuple[bytes, int]],
        ttl_seconds: Optional[float] = None,
    ) -> None:
        """Install (replacing any previous) the unlock session for ``sub``."""
        session = _UnlockSession(
            kek=bytearray(kek),
            entries={
                int(cred_id): (bytearray(wrapped), int(version))
                for cred_id, (wrapped, version) in entries.items()
            },
            expires_at=self._deadline(ttl_seconds),
        )
        with self._lock:
            self._drop(sub)
            self._sessions[sub] = session

    def get_key(self, sub: str, cred_id: int, key_version: int) -> Optional[bytearray]:
        """Return a live inner key for one of ``sub``'s credentials.

        Returns a freshly allocated :class:`bytearray` the caller must zeroize
        after use, or ``None`` when there is no live unlock for that credential
        (or the cached entry was sealed under a different version).  The
        absolute deadline is not refreshed by reads.
        """
        with self._lock:
            session = self._sessions.get(sub)
            if session is None:
                return None
            if self._is_expired(session):
                self._drop(sub)
                return None
            entry = session.entries.get(int(cred_id))
            if entry is None or entry[1] != key_version:
                return None
            wrapped, version = entry
            try:
                key = bytearray(
                    unwrap_dek(
                        wrapped=wrapped,
                        kek=session.kek,
                        sub=sub,
                        cred_id=cred_id,
                        key_version=version,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - a bad entry just misses
                log.warning(
                    "failed to unwrap key for cred %s (cause=%s)",
                    cred_id,
                    type(exc).__name__,
                )
                return None
            return key

    def list_unlocked(self, sub: str) -> list[int]:
        """Return the credential ids with a live (non-expired) key for ``sub``."""
        with self._lock:
            session = self._sessions.get(sub)
            if session is None:
                return []
            if self._is_expired(session):
                self._drop(sub)
                return []
            return sorted(session.entries)

    def remaining_seconds(self, sub: str) -> Optional[int]:
        """Seconds until ``sub``'s unlock auto-locks, or ``None`` if *forever*.

        Returns ``None`` when there is no live session or the session never
        expires; auto-locks (and drops) an already-expired session first.
        """
        with self._lock:
            session = self._sessions.get(sub)
            if session is None:
                return None
            if self._is_expired(session):
                self._drop(sub)
                return None
            if session.expires_at is None:
                return None
            return max(0, int(session.expires_at - time.monotonic()))

    def lock(self, sub: str, cred_id: Optional[int] = None) -> int:
        """Drop and zeroize ``sub``'s unlock session (or a single credential).

        With ``cred_id`` set only that credential's wrapped key is dropped
        (returns 0 or 1); otherwise the whole session is dropped.
        """
        with self._lock:
            session = self._sessions.get(sub)
            if session is None:
                return 0
            if cred_id is None:
                count = len(session.entries)
                self._drop(sub)
                return count
            entry = session.entries.pop(int(cred_id), None)
            if entry is None:
                return 0
            zeroize(entry[0])
            if not session.entries:
                self._drop(sub)
            return 1

    def evict_expired(self) -> int:
        """Drop and zeroize every expired session; returns how many were removed."""
        with self._lock:
            expired = [s for s, x in self._sessions.items() if self._is_expired(x)]
            for sub in expired:
                self._drop(sub)
        return len(expired)

    def clear(self) -> None:
        """Zeroize and drop every session (process shutdown)."""
        with self._lock:
            for sub in list(self._sessions):
                self._drop(sub)

    def _drop(self, sub: str) -> None:
        session = self._sessions.pop(sub, None)
        if session is None:
            return
        zeroize(session.kek)
        for wrapped, _version in session.entries.values():
            zeroize(wrapped)


#: Process-wide instance shared by every :class:`MetaStore` and the unlock route.
_UNLOCK_STORE = UnlockStore()


def get_unlock_store() -> UnlockStore:
    """Return the process-wide, RAM-only unlock store."""
    return _UNLOCK_STORE


def connect_meta_client() -> TiDBClient:
    """Open a client on the meta database using the standard ``TIDB_*`` env vars.

    Shared by the MCP server and the admin CLI so both always target the same
    meta database (``YOMO_MCP_META_DATABASE``, default ``yomo_mcp_meta``).
    """
    meta_database = os.getenv("YOMO_MCP_META_DATABASE", DEFAULT_META_DATABASE)
    database_url = os.getenv("TIDB_DATABASE_URL") or None
    client = TiDBClient.connect(
        url=database_url,
        host=os.getenv("TIDB_HOST", "127.0.0.1"),
        port=int(os.getenv("TIDB_PORT", "4000")),
        username=os.getenv("TIDB_USERNAME", "root"),
        password=os.getenv("TIDB_PASSWORD", ""),
        database=meta_database,
    )
    if database_url:
        client.use_database(meta_database)
    return client


@dataclass
class TargetConnection:
    """A resolved connection: profile + credentials for one database user."""

    user_id: int
    pt_id: int
    endpoint: str
    port: int
    db_name: str
    db_type: str
    user_name: str
    password: str


class MetaStore:
    """Access to the meta tables.

    The MCP server only uses the read methods; the write helpers at the bottom
    of this class are used by the admin CLI (``yomo-mcp-admin``) until the web UI
    replaces it.
    """

    def __init__(
        self,
        client: TiDBClient,
        keyring: Optional[ServerKeyring] = None,
        unlock_store: Optional[UnlockStore] = None,
        region: Optional[str] = None,
    ):
        self._client = client
        self._region = region
        self._keyring = keyring if keyring is not None else keyring_from_env()
        self._unlock_store = (
            unlock_store if unlock_store is not None else get_unlock_store()
        )

    def list_connections(self, sub: Optional[str] = None) -> list[dict]:
        """List connection profiles, optionally filtered to one owner (``sub``)."""
        region_clause = ""
        params: dict[str, object] = {}
        if self._region:
            region_clause = " AND (region = :region OR is_public = 1)"
            params["region"] = self._region
        if sub:
            params["sub"] = sub
            return self._client.query(
                "SELECT id, sub, cluster_name, db_name, db_type, description, "
                "endpoint, port, region, is_public "
                f"FROM connections WHERE sub = :sub{region_clause} ORDER BY id",
                params,
            ).to_list()
        return self._client.query(
            "SELECT id, sub, cluster_name, db_name, db_type, description, "
            "endpoint, port, region, is_public "
            f"FROM connections WHERE 1 = 1{region_clause} ORDER BY id",
            params,
        ).to_list()

    def get_connection(
        self, db_id: int, *, sub: Optional[str] = None
    ) -> Optional[dict]:
        """Return a single connection profile by id, or ``None``.

        When ``sub`` is given the profile must belong to that owner, so a
        foreign id resolves to ``None`` exactly like a missing one.
        """
        clauses = ""
        params: dict[str, object] = {"id": db_id}
        if sub is not None:
            clauses += " AND sub = :sub"
            params["sub"] = sub
        if self._region:
            clauses += " AND (region = :region OR is_public = 1)"
            params["region"] = self._region
        rows = self._client.query(
            "SELECT id, sub, cluster_name, db_name, db_type, description, "
            "endpoint, port, region, is_public "
            f"FROM connections WHERE id = :id{clauses}",
            params,
        ).to_list()
        return rows[0] if rows else None

    def get_deployment_region(self) -> str:
        """Return the region bound to this meta DB; require exactly one row."""
        rows = self._client.query(
            "SELECT region FROM deployment_info WHERE id = 1"
        ).to_list()
        if len(rows) != 1:
            raise RuntimeError("deployment_info must contain exactly one row with id=1")
        return str(rows[0]["region"])

    def get_connection_user(
        self, user_id: int, *, sub: Optional[str] = None
    ) -> Optional[dict]:
        """Return a single database user row (including ``pt_id``), or ``None``.

        When ``sub`` is given the row's profile must belong to that owner, so a
        foreign id resolves to ``None`` exactly like a missing one.
        """
        clauses = ""
        params: dict[str, object] = {"id": user_id}
        if sub is not None:
            clauses += " AND c.sub = :sub"
            params["sub"] = sub
        if self._region:
            clauses += " AND (c.region = :region OR c.is_public = 1)"
            params["region"] = self._region
        rows = self._client.query(
            "SELECT u.id, u.pt_id, u.user_name, u.description "
            "FROM connection_users u JOIN connections c ON c.id = u.pt_id "
            f"WHERE u.id = :id{clauses}",
            params,
        ).to_list()
        return rows[0] if rows else None

    def list_connection_users(
        self, db_id: int, *, sub: Optional[str] = None
    ) -> list[dict]:
        """List the database users of a connection profile (credentials omitted).

        When ``sub`` is given the profile must belong to that owner, so a
        foreign ``db_id`` returns an empty list exactly like an empty profile.
        """
        clauses = ""
        params: dict[str, object] = {"pt_id": db_id}
        if sub is not None:
            clauses += " AND c.sub = :sub"
            params["sub"] = sub
        if self._region:
            clauses += " AND (c.region = :region OR c.is_public = 1)"
            params["region"] = self._region
        return self._client.query(
            "SELECT u.id, u.pt_id, u.user_name, u.description "
            "FROM connection_users u JOIN connections c ON c.id = u.pt_id "
            f"WHERE u.pt_id = :pt_id{clauses} ORDER BY u.id",
            params,
        ).to_list()

    def resolve(
        self,
        user_id: int,
        *,
        k_user: Optional[bytes] = None,
        sub: Optional[str] = None,
    ) -> TargetConnection:
        """Resolve a database user id into the info needed to connect.

        The row is opened with an explicit ``k_user`` when given, otherwise from
        the cached user key / a shared unlock record; if neither is available it
        raises :class:`CredentialLockedError` so the caller can prompt for an
        unlock.

        When ``sub`` is given the row's profile must belong to that owner, so a
        foreign id raises the same "not found" error as a missing one (the row
        is never opened).
        """
        clauses = ""
        params: dict[str, object] = {"user_id": user_id}
        if sub is not None:
            clauses += " AND c.sub = :sub"
            params["sub"] = sub
        if self._region:
            clauses += " AND (c.region = :region OR c.is_public = 1)"
            params["region"] = self._region
        rows = self._client.query(
            "SELECT u.id AS user_id, u.pt_id, u.user_name, "
            "       u.cred_key_version, u.hkdf_salt, u.aes_nonce, u.ciphertext, "
            "       c.sub, c.endpoint, c.port, c.db_name, c.db_type "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            f"WHERE u.id = :user_id{clauses}",
            params,
        ).to_list()
        if not rows:
            raise ValueError(f"No database user found with id {user_id}")
        row = rows[0]
        return TargetConnection(
            user_id=row["user_id"],
            pt_id=row["pt_id"],
            endpoint=row["endpoint"],
            port=row["port"],
            db_name=row["db_name"],
            db_type=row["db_type"],
            user_name=row["user_name"],
            password=self._open_password(row, k_user),
        )

    def _open_password(self, row: dict, k_user: Optional[bytes]) -> str:
        """Open a two-layer credential row (inner-then-outer).

        The row is opened with an explicitly supplied ``k_user`` (the admin
        write/verify path) or, on the MCP read path, with the user-gated inner
        key held in this process's :class:`UnlockStore` from the owner's last
        unlock; without either the row stays locked.
        """
        sealed = SealedCredential(
            key_version=int(row["cred_key_version"]),
            hkdf_salt=bytes(row["hkdf_salt"]),
            aes_nonce=bytes(row["aes_nonce"]),
            ciphertext=bytes(row["ciphertext"]),
        )
        inner_aad = self._row_inner_aad(row)
        outer_aad = self._row_outer_aad(row)
        if k_user is not None:
            return open_two_layer(
                sealed,
                k_user=k_user,
                keyring=self._keyring,
                inner_aad=inner_aad,
                outer_aad=outer_aad,
            ).decode("utf-8")
        inner_key = self._unlock_store.get_key(
            row["sub"], int(row["user_id"]), sealed.key_version
        )
        if inner_key is None:
            raise CredentialLockedError(
                f"credential {row['user_id']} is locked; unlock it first"
            )
        try:
            try:
                return open_two_layer_with_inner_key(
                    sealed,
                    inner_key=inner_key,
                    keyring=self._keyring,
                    inner_aad=inner_aad,
                    outer_aad=outer_aad,
                ).decode("utf-8")
            except Exception as exc:
                # A passphrase change/reset can replace a credential envelope
                # while this process still holds its old key for the same id.
                self._unlock_store.lock(row["sub"], int(row["user_id"]))
                raise CredentialLockedError(
                    f"credential {row['user_id']} changed; unlock it again"
                ) from exc
        finally:
            zeroize(inner_key)

    @staticmethod
    def _row_inner_aad(row: dict) -> bytes:
        """Rebuild the inner-layer AAD that binds a row's context (two-layer)."""
        return build_inner_aad(
            sub=row["sub"],
            cred_id=row["user_id"],
            db_type=row["db_type"],
            endpoint=row["endpoint"],
            port=row["port"],
            db_name=row["db_name"],
            user_name=row["user_name"],
        )

    def _row_outer_aad(self, row: dict, key_version: object = None) -> bytes:
        """Rebuild the outer-layer AAD that binds a row's context (two-layer).

        ``key_version`` defaults to the row's stored version; pass an explicit
        value to build the AAD for a *target* ``K_server`` version (rotation).
        """
        return build_outer_aad(
            sub=row["sub"],
            cred_id=row["user_id"],
            key_version=(
                row["cred_key_version"] if key_version is None else key_version
            ),
            db_type=row["db_type"],
            endpoint=row["endpoint"],
            port=row["port"],
            db_name=row["db_name"],
            user_name=row["user_name"],
        )

    # Write helpers (used by the admin CLI only) -------------------------------

    def insert_connection(
        self,
        *,
        sub: str,
        db_name: str,
        db_type: str,
        endpoint: str,
        port: int,
        description: str = "",
        cluster_name: str = "",
        region: str = "",
        is_public: bool = False,
    ) -> int:
        """Insert a connection profile and return its new id."""
        with self._client.session():
            self._client.execute(
                "INSERT INTO connections "
                "(sub, cluster_name, db_name, db_type, description, endpoint, port, "
                "region, is_public) "
                "VALUES (:sub, :cluster_name, :db_name, :db_type, :description, "
                ":endpoint, :port, :region, :is_public)",
                {
                    "sub": sub,
                    "cluster_name": cluster_name or None,
                    "db_name": db_name,
                    "db_type": db_type,
                    "description": description,
                    "endpoint": endpoint,
                    "port": port,
                    "region": region,
                    "is_public": 1 if is_public else 0,
                },
                raise_error=True,
            )
            return int(self._client.query("SELECT LAST_INSERT_ID()").scalar())

    def get_or_create_argon2_salt(self, sub: str) -> bytes:
        """Return the per-``sub`` Argon2id salt, creating it on first use."""
        rows = self._client.query(
            "SELECT argon2_salt FROM user_keys WHERE sub = :sub", {"sub": sub}
        ).to_list()
        if rows:
            return bytes(rows[0]["argon2_salt"])
        salt = os.urandom(SALT_LEN)
        with self._client.session():
            self._client.execute(
                "INSERT INTO user_keys (sub, argon2_salt) VALUES (:sub, :salt)",
                {"sub": sub, "salt": salt},
                raise_error=True,
            )
        return salt

    def get_k_user_check(self, sub: str) -> Optional[SealedCredential]:
        """Return the stored passphrase check blob, or ``None`` if not set."""
        rows = self._client.query(
            "SELECT k_user_check FROM user_keys WHERE sub = :sub", {"sub": sub}
        ).to_list()
        if not rows or not rows[0]["k_user_check"]:
            return None
        return deserialize_sealed(bytes(rows[0]["k_user_check"]))

    def set_k_user_check(self, sub: str, sealed: SealedCredential) -> None:
        """Store (overwrite) the passphrase check blob for ``sub``."""
        with self._client.session():
            self._client.execute(
                "UPDATE user_keys SET k_user_check = :check WHERE sub = :sub",
                {"sub": sub, "check": serialize_sealed(sealed)},
                raise_error=True,
            )

    def overwrite_k_user_check(self, sub: str, k_user: bytes) -> None:
        """Re-seal (overwrite) the passphrase check blob for ``sub``.

        Unlike :meth:`verify_k_user` (which only seeds a missing blob), this
        replaces the existing one.  Used by the change-passphrase flow, where
        the check blob must move to the new ``K_user``.
        """
        self.set_k_user_check(
            sub,
            seal_check_blob(k_user=k_user, keyring=self._keyring, sub=sub),
        )

    def clear_k_user_check(self, sub: str) -> None:
        """Drop the stored passphrase check blob for ``sub``.

        Used by the forgotten-passphrase reset so the next verification seeds a
        fresh check blob from the new passphrase.
        """
        with self._client.session():
            self._client.execute(
                "UPDATE user_keys SET k_user_check = NULL WHERE sub = :sub",
                {"sub": sub},
                raise_error=True,
            )

    def verify_k_user(self, sub: str, k_user: bytes) -> bool:
        """Verify ``k_user`` against the stored check blob.

        If no check blob exists yet (first save), seed it from ``k_user`` and
        return ``True``.
        """
        stored = self.get_k_user_check(sub)
        if stored is None:
            self.set_k_user_check(
                sub,
                seal_check_blob(k_user=k_user, keyring=self._keyring, sub=sub),
            )
            return True
        return open_check_blob(stored, k_user=k_user, keyring=self._keyring, sub=sub)

    def insert_connection_user_v2(
        self,
        *,
        pt_id: int,
        user_name: str,
        password: str,
        k_user: bytes,
        description: str = "",
        key_version: Optional[int] = None,
    ) -> int:
        """Insert a database user sealed with the two-layer envelope.

        The envelope binds ``cred_id`` in its AAD, so the row is inserted first
        and its ciphertext written in a second statement inside the same
        transaction.
        """
        profile = self.get_connection(pt_id)
        if profile is None:
            raise ValueError(f"No connection profile with id {pt_id}")
        version = self._keyring.active_version if key_version is None else key_version
        with self._client.session():
            self._client.execute(
                "INSERT INTO connection_users "
                "(pt_id, user_name, description, cred_key_version, ciphertext) "
                "VALUES (:pt_id, :user_name, :description, :version, :empty)",
                {
                    "pt_id": pt_id,
                    "user_name": user_name,
                    "description": description,
                    "version": version,
                    "empty": b"",
                },
                raise_error=True,
            )
            user_id = int(self._client.query("SELECT LAST_INSERT_ID()").scalar())
            sealed = seal_two_layer(
                plaintext=password.encode("utf-8"),
                k_user=k_user,
                keyring=self._keyring,
                inner_aad=self._insert_inner_aad(
                    profile=profile, user_id=user_id, user_name=user_name
                ),
                outer_aad=self._insert_outer_aad(
                    profile=profile,
                    user_id=user_id,
                    user_name=user_name,
                    key_version=version,
                ),
                key_version=version,
            )
            self._client.execute(
                "UPDATE connection_users SET hkdf_salt = :s, aes_nonce = :n, "
                "ciphertext = :c WHERE id = :id",
                {
                    "s": sealed.hkdf_salt,
                    "n": sealed.aes_nonce,
                    "c": sealed.ciphertext,
                    "id": user_id,
                },
                raise_error=True,
            )
            return user_id

    def update_connection_user_v2(
        self,
        user_id: int,
        *,
        user_name: str,
        password: str,
        k_user: bytes,
        description: str = "",
        key_version: Optional[int] = None,
    ) -> None:
        """Re-seal an existing database user with a fresh two-layer envelope."""
        profile = self.get_connection_user_profile(user_id)
        if profile is None:
            raise ValueError(f"No database user with id {user_id}")
        version = self._keyring.active_version if key_version is None else key_version
        sealed = seal_two_layer(
            plaintext=password.encode("utf-8"),
            k_user=k_user,
            keyring=self._keyring,
            inner_aad=self._insert_inner_aad(
                profile=profile, user_id=user_id, user_name=user_name
            ),
            outer_aad=self._insert_outer_aad(
                profile=profile,
                user_id=user_id,
                user_name=user_name,
                key_version=version,
            ),
            key_version=version,
        )
        with self._client.session():
            self._client.execute(
                "UPDATE connection_users SET user_name = :user_name, "
                "cred_key_version = :version, "
                "hkdf_salt = :s, aes_nonce = :n, ciphertext = :c, "
                "description = :description WHERE id = :id",
                {
                    "id": user_id,
                    "user_name": user_name,
                    "version": version,
                    "s": sealed.hkdf_salt,
                    "n": sealed.aes_nonce,
                    "c": sealed.ciphertext,
                    "description": description,
                },
                raise_error=True,
            )

    def get_connection_user_profile(self, user_id: int) -> Optional[dict]:
        """Return a credential row joined with its profile's context fields."""
        region_clause = ""
        params: dict[str, object] = {"id": user_id}
        if self._region:
            region_clause = " AND (c.region = :region OR c.is_public = 1)"
            params["region"] = self._region
        rows = self._client.query(
            "SELECT u.id AS user_id, u.pt_id, u.user_name, c.sub, c.db_name, "
            "       c.db_type, c.endpoint, c.port "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            f"WHERE u.id = :id{region_clause}",
            params,
        ).to_list()
        return rows[0] if rows else None

    @staticmethod
    def _insert_inner_aad(*, profile: dict, user_id: int, user_name: str) -> bytes:
        """Build the inner-layer AAD for a write, from the profile + row id."""
        return build_inner_aad(
            sub=profile["sub"],
            cred_id=user_id,
            db_type=profile["db_type"],
            endpoint=profile["endpoint"],
            port=profile["port"],
            db_name=profile["db_name"],
            user_name=user_name,
        )

    @staticmethod
    def _insert_outer_aad(
        *, profile: dict, user_id: int, user_name: str, key_version: int
    ) -> bytes:
        """Build the outer-layer AAD for a write, from the profile + row id."""
        return build_outer_aad(
            sub=profile["sub"],
            cred_id=user_id,
            key_version=key_version,
            db_type=profile["db_type"],
            endpoint=profile["endpoint"],
            port=profile["port"],
            db_name=profile["db_name"],
            user_name=user_name,
        )

    def update_connection(
        self,
        db_id: int,
        *,
        db_name: str,
        db_type: str,
        endpoint: str,
        port: int,
        description: str = "",
        cluster_name: str = "",
        region: str = "",
        is_public: bool = False,
    ) -> None:
        """Update an existing connection profile in place."""
        with self._client.session():
            self._client.execute(
                "UPDATE connections SET cluster_name = :cluster_name, "
                "db_name = :db_name, db_type = :db_type, "
                "endpoint = :endpoint, port = :port, description = :description, "
                "region = :region, is_public = :is_public "
                "WHERE id = :id",
                {
                    "id": db_id,
                    "cluster_name": cluster_name or None,
                    "db_name": db_name,
                    "db_type": db_type,
                    "endpoint": endpoint,
                    "port": port,
                    "description": description,
                    "region": region,
                    "is_public": 1 if is_public else 0,
                },
                raise_error=True,
            )

    def delete_connection(self, db_id: int) -> None:
        """Delete a connection profile; its users cascade via the FK."""
        with self._client.session():
            self._client.execute(
                "DELETE FROM connections WHERE id = :id",
                {"id": db_id},
                raise_error=True,
            )

    def update_connection_user(
        self,
        user_id: int,
        *,
        user_name: str,
        description: str = "",
    ) -> None:
        """Update a database user's name/description (the password is unchanged)."""
        with self._client.session():
            self._client.execute(
                "UPDATE connection_users SET user_name = :user_name, "
                "description = :description WHERE id = :id",
                {"id": user_id, "user_name": user_name, "description": description},
                raise_error=True,
            )

    def delete_connection_user(self, user_id: int) -> None:
        """Delete a database user (credential) row."""
        with self._client.session():
            self._client.execute(
                "DELETE FROM connection_users WHERE id = :id",
                {"id": user_id},
                raise_error=True,
            )

    # API keys (generic typed credential pattern) ----------------------------
    #
    # An API key is a second credential *type*: a single sealed secret plus
    # free-form metadata (`name` / `kind` / `key_id` / `description`).  It reuses
    # the same two-layer envelope as a database credential but with its own AAD
    # namespace (see `crypto.build_apikey_*`), so the two types can never be
    # opened for each other.

    def list_api_keys(self, sub: str, *, include_pending: bool = False) -> list[dict]:
        """List ``sub``'s API keys (secret omitted), oldest first.

        ``has_secret`` reports whether each row still holds a sealed key; rows
        cleared by a forgotten-passphrase reset (``has_secret`` = ``False``) are
        excluded unless ``include_pending`` is set.
        """
        where = "sub = :sub"
        if not include_pending:
            where += " AND ciphertext IS NOT NULL"
        return self._client.query(
            "SELECT id, sub, name, kind, key_id, description, "
            "       ciphertext IS NOT NULL AS has_secret "
            f"FROM api_keys WHERE {where} ORDER BY id",
            {"sub": sub},
        ).to_list()

    def get_api_key(self, api_key_id: int) -> Optional[dict]:
        """Return a full API-key row (metadata + envelope) by id, or ``None``."""
        rows = self._client.query(
            "SELECT id, sub, name, kind, key_id, description, "
            "       cred_key_version, hkdf_salt, aes_nonce, ciphertext, "
            "       ciphertext IS NOT NULL AS has_secret "
            "FROM api_keys WHERE id = :id",
            {"id": api_key_id},
        ).to_list()
        return rows[0] if rows else None

    def list_api_key_envelopes(self, sub: str) -> list[dict]:
        """List ``sub``'s API-key rows that hold a sealed secret.

        Used by the re-encrypt / rotation flows, which need the envelope plus
        the context fields to rebuild the AAD.
        """
        return self._client.query(
            "SELECT id, sub, name, kind, key_id, description, "
            "       cred_key_version, hkdf_salt, aes_nonce, ciphertext "
            "FROM api_keys WHERE sub = :sub AND ciphertext IS NOT NULL ORDER BY id",
            {"sub": sub},
        ).to_list()

    def open_api_key_secret(self, row: dict, k_user: bytes) -> str:
        """Open a two-layer API-key row with an explicit ``k_user``."""
        sealed = SealedCredential(
            key_version=int(row["cred_key_version"]),
            hkdf_salt=bytes(row["hkdf_salt"]),
            aes_nonce=bytes(row["aes_nonce"]),
            ciphertext=bytes(row["ciphertext"]),
        )
        return open_two_layer(
            sealed,
            k_user=k_user,
            keyring=self._keyring,
            inner_aad=self._apikey_inner_aad(row),
            outer_aad=self._apikey_outer_aad(row),
        ).decode("utf-8")

    @staticmethod
    def _apikey_inner_aad(row: dict) -> bytes:
        """Rebuild the inner-layer AAD of an API-key row."""
        return build_apikey_inner_aad(
            sub=row["sub"], cred_id=int(row["id"]), kind=row["kind"]
        )

    @staticmethod
    def _apikey_outer_aad(row: dict, key_version: object = None) -> bytes:
        """Rebuild the outer-layer AAD of an API-key row.

        ``key_version`` defaults to the row's stored version; pass an explicit
        value to build the AAD for a *target* ``K_server`` version (rotation).
        """
        return build_apikey_outer_aad(
            sub=row["sub"],
            cred_id=int(row["id"]),
            key_version=(
                row["cred_key_version"] if key_version is None else key_version
            ),
            kind=row["kind"],
        )

    def insert_api_key_v2(
        self,
        *,
        sub: str,
        name: str,
        kind: str,
        secret: str,
        k_user: bytes,
        key_id: str = "",
        description: str = "",
        key_version: Optional[int] = None,
    ) -> int:
        """Insert a generic API key sealed with the two-layer envelope.

        The envelope binds the row id in its AAD, so the row is inserted first
        and its ciphertext written in a second statement in the same
        transaction.
        """
        version = self._keyring.active_version if key_version is None else key_version
        key_id = key_id or ""
        with self._client.session():
            self._client.execute(
                "INSERT INTO api_keys "
                "(sub, name, kind, key_id, description, cred_key_version, "
                " ciphertext) "
                "VALUES (:sub, :name, :kind, :key_id, :description, :version, "
                ":empty)",
                {
                    "sub": sub,
                    "name": name,
                    "kind": kind,
                    "key_id": key_id,
                    "description": description,
                    "version": version,
                    "empty": b"",
                },
                raise_error=True,
            )
            api_key_id = int(self._client.query("SELECT LAST_INSERT_ID()").scalar())
            sealed = seal_two_layer(
                plaintext=secret.encode("utf-8"),
                k_user=k_user,
                keyring=self._keyring,
                inner_aad=build_apikey_inner_aad(
                    sub=sub, cred_id=api_key_id, kind=kind
                ),
                outer_aad=build_apikey_outer_aad(
                    sub=sub, cred_id=api_key_id, key_version=version, kind=kind
                ),
                key_version=version,
            )
            self._client.execute(
                "UPDATE api_keys SET hkdf_salt = :s, aes_nonce = :n, "
                "ciphertext = :c WHERE id = :id",
                {
                    "s": sealed.hkdf_salt,
                    "n": sealed.aes_nonce,
                    "c": sealed.ciphertext,
                    "id": api_key_id,
                },
                raise_error=True,
            )
            return api_key_id

    def update_api_key_v2(
        self,
        api_key_id: int,
        *,
        name: str,
        kind: str,
        secret: str,
        k_user: bytes,
        key_id: str = "",
        description: str = "",
        key_version: Optional[int] = None,
    ) -> None:
        """Re-seal an existing API key with a fresh two-layer envelope."""
        row = self.get_api_key(api_key_id)
        if row is None:
            raise ValueError(f"No API key with id {api_key_id}")
        sub = row["sub"]
        version = self._keyring.active_version if key_version is None else key_version
        key_id = key_id or ""
        sealed = seal_two_layer(
            plaintext=secret.encode("utf-8"),
            k_user=k_user,
            keyring=self._keyring,
            inner_aad=build_apikey_inner_aad(sub=sub, cred_id=api_key_id, kind=kind),
            outer_aad=build_apikey_outer_aad(
                sub=sub, cred_id=api_key_id, key_version=version, kind=kind
            ),
            key_version=version,
        )
        with self._client.session():
            self._client.execute(
                "UPDATE api_keys SET name = :name, kind = :kind, "
                "key_id = :key_id, description = :description, "
                "cred_key_version = :version, hkdf_salt = :s, aes_nonce = :n, "
                "ciphertext = :c WHERE id = :id",
                {
                    "id": api_key_id,
                    "name": name,
                    "kind": kind,
                    "key_id": key_id,
                    "description": description,
                    "version": version,
                    "s": sealed.hkdf_salt,
                    "n": sealed.aes_nonce,
                    "c": sealed.ciphertext,
                },
                raise_error=True,
            )

    def update_api_key_meta(
        self,
        api_key_id: int,
        *,
        name: str,
        key_id: str = "",
        description: str = "",
    ) -> None:
        """Update an API key's editable metadata (the sealed secret is unchanged).

        Only non-AAD fields are touched, so the envelope stays valid without
        re-sealing; ``kind`` is AAD-bound and is not updated here.
        """
        with self._client.session():
            self._client.execute(
                "UPDATE api_keys SET name = :name, key_id = :key_id, "
                "description = :description WHERE id = :id",
                {
                    "id": api_key_id,
                    "name": name,
                    "key_id": key_id or "",
                    "description": description,
                },
                raise_error=True,
            )

    def delete_api_key(self, api_key_id: int) -> None:
        """Delete an API key row."""
        with self._client.session():
            self._client.execute(
                "DELETE FROM api_keys WHERE id = :id",
                {"id": api_key_id},
                raise_error=True,
            )

    def clear_owned_envelopes(self, sub: str) -> int:
        """NULL out every sealed credential envelope owned by ``sub``.

        Covers both credential types -- database users and API keys.  Metadata
        (connection profiles, user names, key names) is kept so the owner can
        re-register each credential (one by one) after a forgotten passphrase.
        Returns how many rows still held a sealed secret, i.e. were cleared.
        """
        rows = self._client.query(
            "SELECT "
            "  (SELECT COUNT(*) FROM connection_users u JOIN connections c "
            "   ON u.pt_id = c.id WHERE c.sub = :sub AND u.ciphertext IS NOT NULL) "
            "  + (SELECT COUNT(*) FROM api_keys "
            "     WHERE sub = :sub AND ciphertext IS NOT NULL) AS n",
            {"sub": sub},
        ).to_list()
        cleared = int(rows[0]["n"]) if rows else 0
        with self._client.session():
            self._client.execute(
                "UPDATE connection_users u JOIN connections c ON u.pt_id = c.id "
                "SET u.cred_key_version = NULL, u.hkdf_salt = NULL, "
                "    u.aes_nonce = NULL, u.ciphertext = NULL "
                "WHERE c.sub = :sub",
                {"sub": sub},
                raise_error=True,
            )
            self._client.execute(
                "UPDATE api_keys SET cred_key_version = NULL, hkdf_salt = NULL, "
                "aes_nonce = NULL, ciphertext = NULL WHERE sub = :sub",
                {"sub": sub},
                raise_error=True,
            )
        return cleared

    # Unlock (RAM-only) ------------------------------------------------------

    def list_credential_envelopes(self, sub: str) -> list[dict]:
        """List the credential envelopes owned by ``sub`` (id/version/salt)."""
        region_clause = ""
        params: dict[str, object] = {"sub": sub}
        if self._region:
            region_clause = " AND (c.region = :region OR c.is_public = 1)"
            params["region"] = self._region
        return self._client.query(
            "SELECT u.id AS user_id, u.cred_key_version, u.hkdf_salt "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            f"WHERE c.sub = :sub AND u.ciphertext IS NOT NULL{region_clause}",
            params,
        ).to_list()

    def list_keys(self, sub: str, *, include_pending: bool = False) -> list[dict]:
        """List ``sub``'s credential rows joined with their profile context.

        Used by the admin API to show which keys exist, which connection each
        belongs to, and (with a live unlock) their unlock status.  Rows without
        a sealed ciphertext are excluded unless ``include_pending`` is set; in
        that case they are returned too, with ``has_secret`` reporting whether
        each row still holds a sealed password (``False`` after a forgotten
        passphrase reset, i.e. pending re-registration).
        """
        where = "c.sub = :sub"
        params: dict[str, object] = {"sub": sub}
        if not include_pending:
            where += " AND u.ciphertext IS NOT NULL"
        if self._region:
            where += " AND (c.region = :region OR c.is_public = 1)"
            params["region"] = self._region
        return self._client.query(
            "SELECT u.id AS user_id, u.pt_id, u.user_name, u.description, "
            "       c.cluster_name, c.db_name, c.db_type, c.endpoint, c.port, "
            "       c.region, c.is_public, "
            "       u.ciphertext IS NOT NULL AS has_secret "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            f"WHERE {where} "
            "ORDER BY c.id, u.id",
            params,
        ).to_list()

    def unlock(
        self,
        sub: str,
        k_user: bytes,
        *,
        cred_ids: Optional[list[int]] = None,
        ttl_seconds: Optional[float] = None,
    ) -> int:
        """Derive and cache, in memory only, the inner keys for ``sub``'s rows.

        ``K_user`` is used only long enough to derive each user-gated inner key
        and is never stored.  Every key is immediately re-wrapped under a fresh
        random key generated for this unlock (never ``K_server``) and held in
        the process-wide :class:`UnlockStore`.  Returns how many were unlocked.

        ``cred_ids`` selects a subset of the owner's credentials to unlock;
        when omitted every credential owned by ``sub`` is unlocked.  An unknown
        or non-owned id is silently ignored (it simply is not unlocked).  The
        resulting session replaces any previous unlock for ``sub``.  ``ttl_seconds``
        sets the absolute window after which the session auto-locks; ``None``
        means *forever*.
        """
        wanted = None if cred_ids is None else {int(c) for c in cred_ids}
        kek = os.urandom(KEY_LEN)
        entries: dict[int, tuple[bytes, int]] = {}
        for row in self.list_credential_envelopes(sub):
            cred_id = int(row["user_id"])
            if wanted is not None and cred_id not in wanted:
                continue
            version = int(row["cred_key_version"])
            # The inner key needs only K_user; K_server is applied at read time
            # from the keyring, so a later rotation does not invalidate a live
            # unlock.
            key = derive_inner_key(k_user, bytes(row["hkdf_salt"]))
            try:
                wrapped = wrap_dek(
                    dek=key,
                    kek=kek,
                    sub=sub,
                    cred_id=cred_id,
                    key_version=version,
                )
            finally:
                zeroize(key)
            entries[cred_id] = (wrapped, version)
        self._unlock_store.put_session(
            sub, kek=kek, entries=entries, ttl_seconds=ttl_seconds
        )
        return len(entries)

    # Rotation ---------------------------------------------------------------

    def _joined_credential_rows(self, sub: Optional[str] = None) -> list[dict]:
        """Return credential rows joined with the profile context they bind.

        Includes ``user_id`` so callers can rebuild the AAD; optionally filtered
        to a single owner.
        """
        where = "u.ciphertext IS NOT NULL"
        params: dict[str, object] = {}
        if sub is not None:
            where += " AND c.sub = :sub"
            params["sub"] = sub
        return self._client.query(
            "SELECT u.id AS user_id, u.cred_key_version, u.hkdf_salt, "
            "       u.aes_nonce, u.ciphertext, "
            "       c.sub, c.endpoint, c.port, c.db_name, c.db_type, u.user_name "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            f"WHERE {where}",
            params,
        ).to_list()

    def _api_key_rows_for_rewrap(self, sub: Optional[str] = None) -> list[dict]:
        """Return sealed API-key rows (context + envelope) for rotation."""
        where = "ciphertext IS NOT NULL"
        params: dict[str, object] = {}
        if sub is not None:
            where += " AND sub = :sub"
            params["sub"] = sub
        return self._client.query(
            "SELECT id, sub, kind, cred_key_version, hkdf_salt, aes_nonce, "
            "       ciphertext "
            f"FROM api_keys WHERE {where}",
            params,
        ).to_list()

    def rewrap_all(self, *, to_version: int, sub: Optional[str] = None) -> int:
        """Re-wrap every row's outer layer under ``to_version``.

        This is the passphrase-free ``K_server`` rotation: only ``C_outer`` is
        rewritten (old version -> ``to_version``); ``C_inner`` and its salt are
        carried over untouched.  Both versions must be present in the keyring
        (``K_SERVER_V<old>`` and ``K_SERVER_V<to_version>``).  Covers every
        credential type (database users and API keys).  Returns the number of
        rows re-wrapped; already-current rows are skipped.
        """
        count = 0
        for row in self._joined_credential_rows(sub):
            from_version = int(row["cred_key_version"])
            if from_version == int(to_version):
                continue
            sealed = SealedCredential(
                key_version=from_version,
                hkdf_salt=bytes(row["hkdf_salt"]),
                aes_nonce=bytes(row["aes_nonce"]),
                ciphertext=bytes(row["ciphertext"]),
            )
            re_sealed = rewrap_outer(
                sealed,
                keyring=self._keyring,
                to_version=to_version,
                outer_aad_from=self._row_outer_aad(row, from_version),
                outer_aad_to=self._row_outer_aad(row, to_version),
            )
            with self._client.session():
                self._client.execute(
                    "UPDATE connection_users SET cred_key_version = :v, "
                    "aes_nonce = :n, ciphertext = :c WHERE id = :id",
                    {
                        "id": int(row["user_id"]),
                        "v": re_sealed.key_version,
                        "n": re_sealed.aes_nonce,
                        "c": re_sealed.ciphertext,
                    },
                    raise_error=True,
                )
            count += 1
        for row in self._api_key_rows_for_rewrap(sub):
            from_version = int(row["cred_key_version"])
            if from_version == int(to_version):
                continue
            sealed = SealedCredential(
                key_version=from_version,
                hkdf_salt=bytes(row["hkdf_salt"]),
                aes_nonce=bytes(row["aes_nonce"]),
                ciphertext=bytes(row["ciphertext"]),
            )
            re_sealed = rewrap_outer(
                sealed,
                keyring=self._keyring,
                to_version=to_version,
                outer_aad_from=self._apikey_outer_aad(row, from_version),
                outer_aad_to=self._apikey_outer_aad(row, to_version),
            )
            with self._client.session():
                self._client.execute(
                    "UPDATE api_keys SET cred_key_version = :v, "
                    "aes_nonce = :n, ciphertext = :c WHERE id = :id",
                    {
                        "id": int(row["id"]),
                        "v": re_sealed.key_version,
                        "n": re_sealed.aes_nonce,
                        "c": re_sealed.ciphertext,
                    },
                    raise_error=True,
                )
            count += 1
        return count
