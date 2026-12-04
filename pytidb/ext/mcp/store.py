"""Read-only access to the MCP meta database.

The MCP server keeps its connection registry in a small "meta" schema
(``yomo_mcp_meta``, see ``docs/ddl/yomo_mcp_meta.sql``):

* ``connections``       - connection profiles (endpoint / port / database ...)
* ``connection_users``  - the database users (credentials) of a profile

The schema is **read-only** from the server's point of view: rows are written by
an external provisioning process.  This module only reads them and decrypts the
stored credentials, so tools can open a connection on the user's behalf.
"""

from __future__ import annotations

import base64
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

from pytidb import TiDBClient
from pytidb.ext.mcp.crypto import (
    KEY_LEN,
    SALT_LEN,
    SealedCredential,
    ServerKeyring,
    build_aad,
    derive_dek,
    deserialize_sealed,
    keyring_from_env,
    open_check_blob,
    open_credential,
    open_credential_with_dek,
    seal_check_blob,
    seal_credential,
    serialize_sealed,
    unwrap_dek,
    wrap_dek,
    zeroize,
)

log = logging.getLogger("yomo_mcp_server.store")

#: Database holding the meta tables.  Overridable with ``YOMO_MCP_META_DATABASE``.
DEFAULT_META_DATABASE = "yomo_mcp_meta"

#: Environment variable holding the base64-encoded AES-256 key.
CREDENTIAL_KEY_ENV = "YOMO_MCP_CREDENTIAL_KEY"

#: Nonce length used by :class:`CredentialCipher` (AES-GCM).
_NONCE_LEN = 12

#: Columns added by ``docs/ddl/migrations/001_credential_v2.sql``.
_V2_COLUMNS = ("cred_key_version", "hkdf_salt", "aes_nonce", "ciphertext")

#: Default idle TTL (seconds) for an unlock before its DEKs are dropped.
DEFAULT_DEK_TTL_SECONDS = 1800

#: Environment override for the unlock idle TTL, in seconds.
DEK_TTL_ENV = "YOMO_MCP_DEK_TTL_SECONDS"


def default_unlock_ttl_seconds() -> int:
    """Return the configured unlock idle TTL, in seconds."""
    return int(os.getenv(DEK_TTL_ENV, DEFAULT_DEK_TTL_SECONDS))


class CredentialLockedError(RuntimeError):
    """A v2 credential was requested without an unlock for its owner."""


@dataclass
class _UnlockSession:
    """One user's live unlock: a per-unlock wrapping key and their wrapped DEKs."""

    kek: bytearray  # 32-byte random key, generated per unlock -- never K_server
    entries: dict[int, tuple[bytearray, int]]  # cred_id -> (wrapped_dek, version)
    expires_at: float


class UnlockStore:
    """Process-wide, RAM-only store of unlocked per-credential ``DEK`` values.

    An unlock derives each of the owner's DEKs once and immediately re-wraps it
    under a **fresh random key** (the session ``kek``) generated for that unlock
    -- never ``K_server`` and never persisted.  Both the ``kek`` and the wrapped
    DEKs live only in this process's memory, keyed by ``sub`` so one user's
    unlock can never satisfy another's request, and are zeroized when their idle
    TTL lapses, on :meth:`lock` / :meth:`clear`, or at process exit.
    """

    def __init__(self, ttl_seconds: Optional[float] = None):
        if ttl_seconds is None:
            ttl_seconds = float(default_unlock_ttl_seconds())
        self._ttl = max(0.0, float(ttl_seconds))
        self._sessions: dict[str, _UnlockSession] = {}
        self._lock = threading.Lock()

    @property
    def ttl_seconds(self) -> float:
        """The idle TTL applied to each unlock, in seconds."""
        return self._ttl

    def put_session(
        self,
        sub: str,
        *,
        kek: bytes,
        entries: dict[int, tuple[bytes, int]],
        ttl_seconds: Optional[float] = None,
    ) -> None:
        """Install (replacing any previous) the unlock session for ``sub``."""
        ttl = self._ttl if ttl_seconds is None else max(0.0, float(ttl_seconds))
        session = _UnlockSession(
            kek=bytearray(kek),
            entries={
                int(cred_id): (bytearray(wrapped), int(version))
                for cred_id, (wrapped, version) in entries.items()
            },
            expires_at=time.monotonic() + ttl,
        )
        with self._lock:
            self._drop(sub)
            self._sessions[sub] = session

    def get_dek(self, sub: str, cred_id: int, key_version: int) -> Optional[bytearray]:
        """Return a live DEK for one of ``sub``'s credentials, unwrapping on demand.

        Returns a freshly allocated :class:`bytearray` the caller must zeroize
        after use, or ``None`` when there is no live unlock for that credential.
        A successful read refreshes the session's idle deadline.
        """
        with self._lock:
            session = self._sessions.get(sub)
            if session is None:
                return None
            if time.monotonic() >= session.expires_at:
                self._drop(sub)
                return None
            entry = session.entries.get(int(cred_id))
            if entry is None or entry[1] != key_version:
                return None
            wrapped, version = entry
            try:
                dek = bytearray(
                    unwrap_dek(
                        wrapped=wrapped,
                        kek=session.kek,
                        sub=sub,
                        cred_id=cred_id,
                        key_version=version,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - a bad entry just misses
                log.warning("failed to unwrap DEK for cred %s: %s", cred_id, exc)
                return None
            session.expires_at = time.monotonic() + self._ttl
            return dek

    def lock(self, sub: str) -> None:
        """Drop and zeroize ``sub``'s unlock session, if any."""
        with self._lock:
            self._drop(sub)

    def evict_expired(self) -> int:
        """Drop and zeroize every expired session; returns how many were removed."""
        now = time.monotonic()
        with self._lock:
            expired = [s for s, x in self._sessions.items() if now >= x.expires_at]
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


class CredentialCipher:
    """Decrypt credentials stored in ``connection_users.masked_credentials``.

    Credentials are sealed with AES-256-GCM.  The key is a base64-encoded
    32-byte value read from :data:`CREDENTIAL_KEY_ENV`; a sealed value is the
    base64 encoding of ``nonce(12 bytes) || ciphertext+tag``.
    """

    def __init__(self, key_b64: Optional[str] = None):
        key_b64 = key_b64 or os.getenv(CREDENTIAL_KEY_ENV)
        self._key: Optional[bytes] = None
        if key_b64:
            self._key = base64.b64decode(key_b64)
            if len(self._key) != 32:
                raise ValueError(
                    f"{CREDENTIAL_KEY_ENV} must decode to 32 bytes for AES-256-GCM"
                )

    def decrypt(self, sealed: Any) -> str:
        """Return the plaintext secret for a sealed value from the meta table."""
        if self._key is None:
            raise RuntimeError(
                f"{CREDENTIAL_KEY_ENV} is not set; cannot decrypt stored credentials"
            )
        # Lazy import keeps `cryptography` an optional runtime dependency.
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw = base64.b64decode(sealed)
        nonce, ciphertext = raw[:_NONCE_LEN], raw[_NONCE_LEN:]
        return AESGCM(self._key).decrypt(nonce, ciphertext, None).decode("utf-8")

    def encrypt(self, plaintext: str) -> str:
        """Seal a plaintext secret into the format expected by :meth:`decrypt`."""
        if self._key is None:
            raise RuntimeError(
                f"{CREDENTIAL_KEY_ENV} is not set; cannot encrypt credentials"
            )
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = os.urandom(_NONCE_LEN)
        ciphertext = AESGCM(self._key).encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.b64encode(nonce + ciphertext).decode("ascii")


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
        cipher: CredentialCipher,
        keyring: Optional[ServerKeyring] = None,
        unlock_store: Optional[UnlockStore] = None,
    ):
        self._client = client
        self._cipher = cipher
        self._keyring = keyring if keyring is not None else keyring_from_env()
        self._unlock_store = (
            unlock_store if unlock_store is not None else get_unlock_store()
        )
        self._v2_ready: Optional[bool] = None

    def _supports_v2(self) -> bool:
        """Whether the split-key envelope columns exist (migration 001 applied).

        Cached, so an un-migrated database keeps working on the legacy path
        instead of failing every read.
        """
        if self._v2_ready is None:
            placeholders = ", ".join(f":c{i}" for i in range(len(_V2_COLUMNS)))
            params = {f"c{i}": name for i, name in enumerate(_V2_COLUMNS)}
            rows = self._client.query(
                "SELECT COUNT(*) AS n FROM information_schema.columns "
                "WHERE table_schema = DATABASE() "
                "AND table_name = 'connection_users' "
                f"AND column_name IN ({placeholders})",
                params,
            ).to_list()
            found = int(rows[0]["n"]) if rows else 0
            self._v2_ready = found == len(_V2_COLUMNS)
        return self._v2_ready

    def _require_v2(self) -> None:
        if not self._supports_v2():
            raise RuntimeError(
                "split-key credential storage requires the schema migration "
                "docs/ddl/migrations/001_credential_v2.sql"
            )

    def list_connections(self, sub: Optional[str] = None) -> list[dict]:
        """List connection profiles, optionally filtered to one owner (``sub``)."""
        if sub:
            return self._client.query(
                "SELECT id, sub, db_name, db_type, description, endpoint, port "
                "FROM connections WHERE sub = :sub ORDER BY id",
                {"sub": sub},
            ).to_list()
        return self._client.query(
            "SELECT id, sub, db_name, db_type, description, endpoint, port "
            "FROM connections ORDER BY id"
        ).to_list()

    def get_connection(self, db_id: int) -> Optional[dict]:
        """Return a single connection profile by id, or ``None``."""
        rows = self._client.query(
            "SELECT id, sub, db_name, db_type, description, endpoint, port "
            "FROM connections WHERE id = :id",
            {"id": db_id},
        ).to_list()
        return rows[0] if rows else None

    def get_connection_user(self, user_id: int) -> Optional[dict]:
        """Return a single database user row (including ``pt_id``), or ``None``."""
        rows = self._client.query(
            "SELECT id, pt_id, user_name, description FROM connection_users "
            "WHERE id = :id",
            {"id": user_id},
        ).to_list()
        return rows[0] if rows else None

    def list_connection_users(self, db_id: int) -> list[dict]:
        """List the database users of a connection profile, credentials masked."""
        rows = self._client.query(
            "SELECT id, pt_id, user_name, description FROM connection_users "
            "WHERE pt_id = :pt_id ORDER BY id",
            {"pt_id": db_id},
        ).to_list()
        for row in rows:
            row["masked_credentials"] = "****"
        return rows

    def resolve(
        self, user_id: int, *, k_user: Optional[bytes] = None
    ) -> TargetConnection:
        """Resolve a database user id into the info needed to connect.

        Reads both storage formats: legacy v1 blobs (sealed with the single
        static key) and v2 split-key envelopes.  A v2 row is opened with an
        explicit ``k_user`` when given, otherwise from the DEK cache / a shared
        unlock record; if neither is available it raises
        :class:`CredentialLockedError` so the caller can prompt for an unlock.
        """
        v2_cols = (
            "u.cred_key_version, u.hkdf_salt, u.aes_nonce, u.ciphertext, "
            if self._supports_v2()
            else ""
        )
        rows = self._client.query(
            "SELECT u.id AS user_id, u.pt_id, u.user_name, u.masked_credentials, "
            f"       {v2_cols}"
            "       c.sub, c.endpoint, c.port, c.db_name, c.db_type "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            "WHERE u.id = :user_id",
            {"user_id": user_id},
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
        """Open a credential row, dispatching on its storage format.

        A v2 row is opened with an explicitly supplied ``k_user`` (the admin
        write path) or, on the MCP read path, with the DEK held in this process's
        :class:`UnlockStore` from the owner's last unlock; without either the row
        stays locked.
        """
        ciphertext = row.get("ciphertext")
        if not ciphertext:
            # Legacy v1 row, sealed with the single static key.
            return self._cipher.decrypt(row["masked_credentials"])

        sealed = SealedCredential(
            key_version=int(row["cred_key_version"]),
            hkdf_salt=bytes(row["hkdf_salt"]),
            aes_nonce=bytes(row["aes_nonce"]),
            ciphertext=bytes(ciphertext),
        )
        aad = self._row_aad(row)

        if k_user is not None:
            return open_credential(
                sealed, k_user=k_user, keyring=self._keyring, aad=aad
            ).decode("utf-8")

        dek = self._unlock_store.get_dek(
            row["sub"], int(row["user_id"]), sealed.key_version
        )
        if dek is None:
            raise CredentialLockedError(
                f"credential {row['user_id']} is locked; unlock it first"
            )
        try:
            return open_credential_with_dek(sealed, dek=dek, aad=aad).decode("utf-8")
        finally:
            zeroize(dek)

    @staticmethod
    def _row_aad(row: dict) -> bytes:
        """Rebuild the AAD that binds a row's ciphertext to its context."""
        return build_aad(
            sub=row["sub"],
            cred_id=row["user_id"],
            key_version=row["cred_key_version"],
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
    ) -> int:
        """Insert a connection profile and return its new id."""
        with self._client.session():
            self._client.execute(
                "INSERT INTO connections "
                "(sub, db_name, db_type, description, endpoint, port) "
                "VALUES (:sub, :db_name, :db_type, :description, :endpoint, :port)",
                {
                    "sub": sub,
                    "db_name": db_name,
                    "db_type": db_type,
                    "description": description,
                    "endpoint": endpoint,
                    "port": port,
                },
                raise_error=True,
            )
            return int(self._client.query("SELECT LAST_INSERT_ID()").scalar())

    def insert_connection_user(
        self,
        *,
        pt_id: int,
        user_name: str,
        password: str,
        description: str = "",
    ) -> int:
        """Seal ``password`` and insert a database user, returning its new id."""
        with self._client.session():
            self._client.execute(
                "INSERT INTO connection_users "
                "(pt_id, user_name, masked_credentials, description) "
                "VALUES (:pt_id, :user_name, :masked_credentials, :description)",
                {
                    "pt_id": pt_id,
                    "user_name": user_name,
                    "masked_credentials": self._cipher.encrypt(password),
                    "description": description,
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

    def verify_k_user(self, sub: str, k_user: bytes) -> bool:
        """Verify ``k_user`` against the stored check blob.

        If no check blob exists yet (first save), seed it from ``k_user`` and
        return ``True``.  Otherwise return whether the blob opens.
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
        """Insert a database user sealed with the split-key (v2) envelope.

        The envelope binds ``cred_id`` in its AAD, so the row is inserted first
        and its ciphertext written in a second statement inside the same
        transaction.
        """
        self._require_v2()
        profile = self.get_connection(pt_id)
        if profile is None:
            raise ValueError(f"No connection profile with id {pt_id}")
        version = self._keyring.active_version if key_version is None else key_version
        with self._client.session():
            self._client.execute(
                "INSERT INTO connection_users "
                "(pt_id, user_name, masked_credentials, description, "
                " cred_key_version, ciphertext) "
                "VALUES (:pt_id, :user_name, :masked_credentials, :description, "
                "        :version, :empty)",
                {
                    "pt_id": pt_id,
                    "user_name": user_name,
                    "masked_credentials": b"",
                    "description": description,
                    "version": version,
                    "empty": b"",
                },
                raise_error=True,
            )
            user_id = int(self._client.query("SELECT LAST_INSERT_ID()").scalar())
            sealed = seal_credential(
                plaintext=password.encode("utf-8"),
                k_user=k_user,
                keyring=self._keyring,
                aad=self._insert_aad(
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
        """Re-seal an existing database user with a fresh v2 envelope."""
        self._require_v2()
        profile = self.get_connection_user_profile(user_id)
        if profile is None:
            raise ValueError(f"No database user with id {user_id}")
        version = self._keyring.active_version if key_version is None else key_version
        sealed = seal_credential(
            plaintext=password.encode("utf-8"),
            k_user=k_user,
            keyring=self._keyring,
            aad=self._insert_aad(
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
                "masked_credentials = :empty, cred_key_version = :version, "
                "hkdf_salt = :s, aes_nonce = :n, ciphertext = :c, "
                "description = :description WHERE id = :id",
                {
                    "id": user_id,
                    "user_name": user_name,
                    "empty": b"",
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
        rows = self._client.query(
            "SELECT u.id AS user_id, u.pt_id, u.user_name, c.sub, c.db_name, "
            "       c.db_type, c.endpoint, c.port "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            "WHERE u.id = :id",
            {"id": user_id},
        ).to_list()
        return rows[0] if rows else None

    @staticmethod
    def _insert_aad(
        *, profile: dict, user_id: int, user_name: str, key_version: int
    ) -> bytes:
        """Build the AAD for a write, from the profile context + the row id."""
        return build_aad(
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
    ) -> None:
        """Update an existing connection profile in place."""
        with self._client.session():
            self._client.execute(
                "UPDATE connections SET db_name = :db_name, db_type = :db_type, "
                "endpoint = :endpoint, port = :port, description = :description "
                "WHERE id = :id",
                {
                    "id": db_id,
                    "db_name": db_name,
                    "db_type": db_type,
                    "endpoint": endpoint,
                    "port": port,
                    "description": description,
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
        password: Optional[str] = None,
        description: str = "",
    ) -> None:
        """Update a database user. ``password`` is left untouched when ``None``."""
        params: dict[str, Any] = {
            "id": user_id,
            "user_name": user_name,
            "description": description,
        }
        if password is None:
            sql = (
                "UPDATE connection_users SET user_name = :user_name, "
                "description = :description WHERE id = :id"
            )
        else:
            sql = (
                "UPDATE connection_users SET user_name = :user_name, "
                "masked_credentials = :masked_credentials, "
                "description = :description WHERE id = :id"
            )
            params["masked_credentials"] = self._cipher.encrypt(password)
        with self._client.session():
            self._client.execute(sql, params, raise_error=True)

    def delete_connection_user(self, user_id: int) -> None:
        """Delete a database user (credential) row."""
        with self._client.session():
            self._client.execute(
                "DELETE FROM connection_users WHERE id = :id",
                {"id": user_id},
                raise_error=True,
            )

    # Unlock (RAM-only) ------------------------------------------------------

    def list_credential_envelopes(self, sub: str) -> list[dict]:
        """List the v2 credential envelopes owned by ``sub`` (id/version/salt)."""
        self._require_v2()
        return self._client.query(
            "SELECT u.id AS user_id, u.cred_key_version, u.hkdf_salt "
            "FROM connection_users u JOIN connections c ON u.pt_id = c.id "
            "WHERE c.sub = :sub AND u.ciphertext IS NOT NULL",
            {"sub": sub},
        ).to_list()

    def unlock(
        self, sub: str, k_user: bytes, *, ttl_seconds: Optional[float] = None
    ) -> int:
        """Derive and cache, in memory only, the DEKs for ``sub``'s credentials.

        ``K_user`` is used only long enough to derive each DEK and is never
        stored.  Every DEK is immediately re-wrapped under a fresh random key
        generated for this unlock (never ``K_server``) and held in the
        process-wide :class:`UnlockStore`.  Returns how many were unlocked.
        """
        self._require_v2()
        kek = os.urandom(KEY_LEN)
        entries: dict[int, tuple[bytes, int]] = {}
        for row in self.list_credential_envelopes(sub):
            version = int(row["cred_key_version"])
            try:
                k_server = self._keyring.key_for(version)
            except KeyError as exc:
                log.warning("cannot unlock credential %s: %s", row["user_id"], exc)
                continue
            dek = bytearray(
                derive_dek(k_user, k_server, bytes(row["hkdf_salt"]), version)
            )
            try:
                wrapped = wrap_dek(
                    dek=dek,
                    kek=kek,
                    sub=sub,
                    cred_id=row["user_id"],
                    key_version=version,
                )
            finally:
                zeroize(dek)
            entries[int(row["user_id"])] = (wrapped, version)
        self._unlock_store.put_session(
            sub, kek=kek, entries=entries, ttl_seconds=ttl_seconds
        )
        return len(entries)
