"""Split-key envelope encryption for MCP-stored credentials.

Target model (see ``docs/design/credential-protection.md``): a stored password is
sealed with AES-256-GCM under a per-credential Data Encryption Key (``DEK``)
derived with HKDF-SHA256 from **two independent secrets**::

    K_user = Argon2id(master_passphrase, argon2_salt)          # held by the user
    DEK    = HKDF-SHA256(ikm = K_user || K_server,
                         salt = hkdf_salt,
                         info = "db-cred-dek-v1:<version>")

Neither ``K_user`` nor ``K_server`` alone can produce the ``DEK``, so neither a
leak of the meta database (ciphertext + public parameters) nor a leak of one
secret is enough to recover a stored password.

This module holds only the pure primitives; persistence lives in
``pytidb.ext.mcp.store``.  Legacy single-key blobs (``YOMO_MCP_CREDENTIAL_KEY``)
are still read by :class:`pytidb.ext.mcp.store.CredentialCipher`.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from typing import Mapping, Optional

#: Lengths, in bytes, fixed by the chosen primitives.
KEY_LEN = 32  # AES-256 / HKDF output / K_user / K_server
SALT_LEN = 16  # argon2_salt and hkdf_salt
NONCE_LEN = 12  # AES-GCM nonce
TAG_LEN = 16  # AES-GCM authentication tag

#: Argon2id parameters.  These shape how expensive guessing the passphrase is;
#: they are recorded implicitly (a change requires re-deriving ``K_user``).
ARGON2_TIME_COST = 3
ARGON2_MEMORY_COST = 64 * 1024  # KiB, i.e. 64 MiB
ARGON2_PARALLELISM = 1

#: HKDF ``info`` prefix; suffixed with ``:<key_version>`` for domain separation.
HKDF_INFO_PREFIX = b"db-cred-dek-v1"

#: Prefix for the canonical AAD encoding, so the binding can be versioned later.
AAD_SCHEME = b"db-cred-aad-v1"

#: Environment variables holding the versioned server keys and the active one.
SERVER_KEY_ENV_PREFIX = "K_SERVER_V"
ACTIVE_VERSION_ENV = "ACTIVE_SERVER_KEY_VERSION"


def zeroize(buffer: object) -> None:
    """Best-effort wipe of a mutable secret buffer.

    Only :class:`bytearray` (and other mutable buffers) can actually be wiped;
    immutable ``bytes``/``str`` are returned unchanged.  Treat this as risk
    reduction, not a guarantee, in a garbage-collected runtime.
    """
    if isinstance(buffer, bytearray):
        for i in range(len(buffer)):
            buffer[i] = 0


def _decode_key(value: str, name: str) -> bytes:
    try:
        key = base64.b64decode(value, validate=True)
    except Exception as exc:  # noqa: BLE001 - surfaced as a config error
        raise ValueError(f"{name} must be base64-encoded: {exc}") from exc
    if len(key) != KEY_LEN:
        raise ValueError(f"{name} must decode to {KEY_LEN} bytes for AES-256")
    return key


@dataclass(frozen=True)
class ServerKeyring:
    """The set of ``K_server`` versions the process can use.

    Holds every configured version so a rotation can decrypt old rows while
    writing new ones, and tracks which version is active for new writes.
    """

    keys: Mapping[int, bytes]
    active_version: Optional[int]

    def key_for(self, version: int) -> bytes:
        """Return ``K_server`` for ``version`` or raise ``KeyError``."""
        try:
            return self.keys[int(version)]
        except KeyError as exc:
            raise KeyError(
                f"no {SERVER_KEY_ENV_PREFIX}{version} configured; "
                f"available versions: {sorted(self.keys)}"
            ) from exc


def keyring_from_env(environ: Optional[Mapping[str, str]] = None) -> ServerKeyring:
    """Build a :class:`ServerKeyring` from ``K_SERVER_V*`` environment variables.

    Never raises on a partial configuration: a missing or unknown active version
    only surfaces when a credential is actually sealed or opened.
    """
    env = os.environ if environ is None else environ
    keys: dict[int, bytes] = {}
    for name, value in env.items():
        if not name.startswith(SERVER_KEY_ENV_PREFIX):
            continue
        suffix = name[len(SERVER_KEY_ENV_PREFIX) :]
        if suffix.isdigit() and value:
            keys[int(suffix)] = _decode_key(value, name)

    raw_active = env.get(ACTIVE_VERSION_ENV)
    active_version: Optional[int] = None
    if raw_active:
        active_version = int(raw_active)
    elif keys:
        active_version = max(keys)
    return ServerKeyring(keys=keys, active_version=active_version)


def derive_k_user(passphrase: str, argon2_salt: bytes) -> bytes:
    """Derive the 32-byte ``K_user`` from a passphrase with Argon2id.

    Runs client-side (browser WASM or the local admin CLI); the passphrase
    itself must never be sent to, or stored by, the backend.
    """
    if len(argon2_salt) != SALT_LEN:
        raise ValueError(f"argon2_salt must be {SALT_LEN} bytes")
    # Lazy import keeps `argon2-cffi` an optional runtime dependency.
    from argon2.low_level import Type, hash_secret_raw

    return hash_secret_raw(
        secret=passphrase.encode("utf-8"),
        salt=argon2_salt,
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST,
        parallelism=ARGON2_PARALLELISM,
        hash_len=KEY_LEN,
        type=Type.ID,
    )


def derive_dek(
    k_user: bytes, k_server: bytes, hkdf_salt: bytes, key_version: int
) -> bytes:
    """Combine ``K_user`` and ``K_server`` into the per-record ``DEK``."""
    if len(k_user) != KEY_LEN:
        raise ValueError(f"K_user must be {KEY_LEN} bytes")
    if len(k_server) != KEY_LEN:
        raise ValueError(f"K_server must be {KEY_LEN} bytes")
    if len(hkdf_salt) != SALT_LEN:
        raise ValueError(f"hkdf_salt must be {SALT_LEN} bytes")

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    info = HKDF_INFO_PREFIX + b":" + str(int(key_version)).encode("ascii")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_LEN,
        salt=hkdf_salt,
        info=info,
    ).derive(k_user + k_server)


def _length_prefixed(value: object) -> bytes:
    raw = str(value).encode("utf-8")
    if len(raw) > 0xFFFF:
        raise ValueError("AAD field too long to encode")
    return len(raw).to_bytes(2, "big") + raw


def build_aad(
    *,
    sub: str,
    cred_id: object,
    key_version: object,
    db_type: str,
    endpoint: str,
    port: object,
    db_name: str,
    user_name: str,
) -> bytes:
    """Build the canonical AAD binding a ciphertext to its row and context.

    Length-prefixing each field makes the encoding unambiguous (``"a" + "12"``
    can never collide with ``"a1" + "2"``).  Authenticating the connection
    targets means a tampered ``endpoint``/``port``/``user_name`` makes
    decryption fail instead of silently redirecting the connection.
    """
    fields = (
        sub,
        cred_id,
        key_version,
        db_type,
        endpoint,
        port,
        db_name,
        user_name,
    )
    return AAD_SCHEME + b"".join(_length_prefixed(f) for f in fields)


@dataclass(frozen=True)
class SealedCredential:
    """A v2 envelope as stored in the meta table's credential columns."""

    key_version: int
    hkdf_salt: bytes
    aes_nonce: bytes
    ciphertext: bytes  # ciphertext || authentication tag


def seal_credential(
    *,
    plaintext: bytes,
    k_user: bytes,
    keyring: ServerKeyring,
    aad: bytes,
    key_version: Optional[int] = None,
) -> SealedCredential:
    """Seal ``plaintext`` into a fresh v2 envelope under a new ``DEK``."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    version = keyring.active_version if key_version is None else int(key_version)
    if version is None:
        raise RuntimeError(
            f"no active server key version configured ({ACTIVE_VERSION_ENV})"
        )
    k_server = keyring.key_for(version)
    hkdf_salt = os.urandom(SALT_LEN)
    aes_nonce = os.urandom(NONCE_LEN)

    dek = bytearray(derive_dek(k_user, k_server, hkdf_salt, version))
    try:
        ciphertext = AESGCM(dek).encrypt(aes_nonce, plaintext, aad)
    finally:
        zeroize(dek)
    return SealedCredential(
        key_version=version,
        hkdf_salt=hkdf_salt,
        aes_nonce=aes_nonce,
        ciphertext=ciphertext,
    )


def open_credential(
    sealed: SealedCredential,
    *,
    k_user: bytes,
    keyring: ServerKeyring,
    aad: bytes,
) -> bytes:
    """Open a v2 envelope, raising ``InvalidTag`` if anything was tampered with."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    k_server = keyring.key_for(sealed.key_version)
    dek = bytearray(derive_dek(k_user, k_server, sealed.hkdf_salt, sealed.key_version))
    try:
        return AESGCM(dek).decrypt(sealed.aes_nonce, sealed.ciphertext, aad)
    finally:
        zeroize(dek)


def open_credential_with_dek(
    sealed: SealedCredential, *, dek: bytes, aad: bytes
) -> bytes:
    """Open a v2 envelope with an already-derived ``DEK``.

    Used on the MCP read path, where the ``DEK`` comes from the shared unlock
    cache/records instead of a freshly supplied ``K_user``.  The caller's buffer
    is left untouched; a scratch copy is zeroized here.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    scratch = bytearray(dek)
    try:
        return AESGCM(scratch).decrypt(sealed.aes_nonce, sealed.ciphertext, aad)
    finally:
        zeroize(scratch)


# ---------------------------------------------------------------------------
# Unlock wrapping
#
# When a user unlocks, the MCP server derives each credential's DEK and wraps it
# under a *fresh random key generated for that unlock* -- never ``K_server`` --
# held only in the server's memory.  The wrap keeps a plaintext DEK out of a
# long-lived cache buffer; nothing here is ever persisted.
# ---------------------------------------------------------------------------

#: AAD prefix for wrapped DEKs, so a wrap cannot be replayed to another row.
_UNLOCK_AAD_PREFIX = b"db-cred-unlock-v1"


def _unlock_aad(sub: str, cred_id: object, key_version: object) -> bytes:
    return _UNLOCK_AAD_PREFIX + b"".join(
        _length_prefixed(f) for f in (sub, cred_id, key_version)
    )


def wrap_dek(
    *,
    dek: bytes,
    kek: bytes,
    sub: str,
    cred_id: object,
    key_version: object,
) -> bytes:
    """Wrap a ``DEK`` under a per-unlock ``kek`` -> ``nonce(12) || ciphertext+tag``."""
    if len(kek) != KEY_LEN:
        raise ValueError(f"kek must be {KEY_LEN} bytes")

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(NONCE_LEN)
    ciphertext = AESGCM(kek).encrypt(
        nonce, bytes(dek), _unlock_aad(sub, cred_id, key_version)
    )
    return nonce + ciphertext


def unwrap_dek(
    *,
    wrapped: bytes,
    kek: bytes,
    sub: str,
    cred_id: object,
    key_version: object,
) -> bytes:
    """Reverse of :func:`wrap_dek`; raises ``InvalidTag`` if bound fields differ."""
    if len(kek) != KEY_LEN:
        raise ValueError(f"kek must be {KEY_LEN} bytes")

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce, ciphertext = wrapped[:NONCE_LEN], wrapped[NONCE_LEN:]
    return AESGCM(kek).decrypt(
        nonce, ciphertext, _unlock_aad(sub, cred_id, key_version)
    )


# ---------------------------------------------------------------------------
# Passphrase verification blob
#
# A known marker sealed under the same DEK as credentials.  Decrypting it
# successfully proves the supplied K_user (and therefore the passphrase) is
# correct.  Because the marker is a ciphertext (not a hash of K_user), a
# database-only breach does not enable offline passphrase guessing — K_server
# is required too.
# ---------------------------------------------------------------------------

#: Known plaintext sealed into the check blob.
CHECK_MARKER = b"MCP-PASS-CHECK-v1"

#: AAD prefix for the check blob (binds it to a specific ``sub``).
_CHECK_AAD_PREFIX = b"db-cred-pass-check-v1:"


def _check_aad(sub: str) -> bytes:
    return _CHECK_AAD_PREFIX + sub.encode("utf-8")


def seal_check_blob(
    *, k_user: bytes, keyring: ServerKeyring, sub: str
) -> SealedCredential:
    """Seal the check marker so it can only be opened by the correct K_user."""
    return seal_credential(
        plaintext=CHECK_MARKER,
        k_user=k_user,
        keyring=keyring,
        aad=_check_aad(sub),
    )


def open_check_blob(
    sealed: SealedCredential, *, k_user: bytes, keyring: ServerKeyring, sub: str
) -> bool:
    """Return ``True`` if ``sealed`` decrypts to the check marker.

    A wrong K_user (or tampered blob) raises ``InvalidTag``; any failure is
    reported as ``False`` so callers get a simple pass/fail.
    """
    try:
        return (
            open_credential(sealed, k_user=k_user, keyring=keyring, aad=_check_aad(sub))
            == CHECK_MARKER
        )
    except Exception:  # noqa: BLE001 - any failure means the passphrase is wrong
        return False


def serialize_sealed(sealed: SealedCredential) -> bytes:
    """Pack a :class:`SealedCredential` into a single byte string for storage."""
    return (
        sealed.key_version.to_bytes(2, "big")
        + sealed.hkdf_salt
        + sealed.aes_nonce
        + sealed.ciphertext
    )


def deserialize_sealed(data: bytes) -> SealedCredential:
    """Reverse of :func:`serialize_sealed`."""
    if len(data) < 2 + SALT_LEN + NONCE_LEN:
        raise ValueError("truncated sealed credential")
    key_version = int.from_bytes(data[:2], "big")
    hkdf_salt = data[2 : 2 + SALT_LEN]
    aes_nonce = data[2 + SALT_LEN : 2 + SALT_LEN + NONCE_LEN]
    ciphertext = data[2 + SALT_LEN + NONCE_LEN :]
    return SealedCredential(
        key_version=key_version,
        hkdf_salt=hkdf_salt,
        aes_nonce=aes_nonce,
        ciphertext=ciphertext,
    )
