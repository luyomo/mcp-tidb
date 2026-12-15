"""Two-layer envelope encryption for MCP-stored credentials.

Target model (see ``README.md`` §4 and ``docs/design/credential-protection.md``):
a stored password is sealed with **two** AES-256-GCM layers so the user-bound
secret and the server key rotate independently::

    K_user    = Argon2id(master_passphrase, argon2_salt)      # held by the user
    K_inner   = HKDF-SHA256(ikm = K_user, salt = hkdf_salt,
                            info = "db-cred-inner-v1")
    C_inner   = AES-256-GCM(K_inner, nonce_inner, password, inner_aad)
    C_outer   = AES-256-GCM(K_server, nonce_outer,
                            nonce_inner || C_inner, outer_aad)

Neither ``K_user`` nor ``K_server`` alone can recover the password, and because
the inner layer carries no ``key_version``, ``K_server`` can be rotated
(``V1`` -> ``V2``) by re-wrapping ``C_inner`` alone -- no passphrase required.

This module holds only the pure primitives; persistence lives in
``pytidb.ext.mcp.store``.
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

#: HKDF ``info`` for the inner (user-bound) key of the two-layer scheme.  It
#: deliberately carries no ``key_version``: the inner layer must stay stable
#: across ``K_server`` rotations so a rotation needs no passphrase.
INNER_INFO_PREFIX = b"db-cred-inner-v1"

#: Canonical AAD prefixes for the two layers of the two-layer scheme.
INNER_AAD_SCHEME = b"db-cred-aad-inner-v1"
OUTER_AAD_SCHEME = b"db-cred-aad-outer-v1"

#: Canonical AAD prefixes for a generic API-key credential.  An API key carries
#: no endpoint/port/database context; its AAD binds the owner, the row id and
#: the key's ``kind`` instead.  ``name``/``key_id``/``description`` stay freely
#: editable metadata because they are not bound.  The distinct scheme prefix is
#: what keeps an API-key envelope from ever being opened as a database
#: credential, and vice versa.
APIKEY_INNER_AAD_SCHEME = b"apikey-aad-inner-v1"
APIKEY_OUTER_AAD_SCHEME = b"apikey-aad-outer-v1"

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


def derive_inner_key(k_user: bytes, hkdf_salt: bytes) -> bytearray:
    """Derive the inner (user-bound) key of the two-layer scheme.

    Returns a :class:`bytearray` the caller must :func:`zeroize`.  The result
    depends only on ``K_user`` and the per-record salt -- never on
    ``key_version`` -- so it can be re-derived after a ``K_server`` rotation
    without the passphrase.
    """
    if len(k_user) != KEY_LEN:
        raise ValueError(f"K_user must be {KEY_LEN} bytes")
    if len(hkdf_salt) != SALT_LEN:
        raise ValueError(f"hkdf_salt must be {SALT_LEN} bytes")

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return bytearray(
        HKDF(
            algorithm=hashes.SHA256(),
            length=KEY_LEN,
            salt=hkdf_salt,
            info=INNER_INFO_PREFIX,
        ).derive(k_user)
    )


def _length_prefixed(value: object) -> bytes:
    raw = str(value).encode("utf-8")
    if len(raw) > 0xFFFF:
        raise ValueError("AAD field too long to encode")
    return len(raw).to_bytes(2, "big") + raw


def build_inner_aad(
    *,
    sub: str,
    cred_id: object,
    db_type: str,
    endpoint: str,
    port: object,
    db_name: str,
    user_name: str,
) -> bytes:
    """Build the AAD of the **inner** (user-bound) layer.

    Binds the record context **except** ``key_version``: the inner ciphertext
    must survive a ``K_server`` rotation untouched, so its AAD must not depend
    on the server key version.
    """
    fields = (sub, cred_id, db_type, endpoint, port, db_name, user_name)
    return INNER_AAD_SCHEME + b"".join(_length_prefixed(f) for f in fields)


def build_outer_aad(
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
    """Build the AAD of the **outer** (server-key) layer.

    Binds ``key_version`` (so a wrap cannot be replayed under a different
    ``K_server`` version) plus the row context (so the outer blob cannot be
    moved to another row).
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
    return OUTER_AAD_SCHEME + b"".join(_length_prefixed(f) for f in fields)


def build_apikey_inner_aad(
    *,
    sub: str,
    cred_id: object,
    kind: str,
) -> bytes:
    """Build the AAD of the **inner** (user-bound) layer of an API key.

    Binds the owner, the row id and the key's ``kind`` -- but *not*
    ``key_version`` (so the inner layer survives a ``K_server`` rotation) and
    not ``name``/``key_id``/``description`` (so those stay editable without
    re-sealing the secret).
    """
    fields = (sub, cred_id, kind)
    return APIKEY_INNER_AAD_SCHEME + b"".join(_length_prefixed(f) for f in fields)


def build_apikey_outer_aad(
    *,
    sub: str,
    cred_id: object,
    key_version: object,
    kind: str,
) -> bytes:
    """Build the AAD of the **outer** (server-key) layer of an API key.

    Binds ``key_version`` (so a wrap cannot be replayed under a different
    ``K_server`` version) plus the owner / row id / ``kind``.
    """
    fields = (sub, cred_id, key_version, kind)
    return APIKEY_OUTER_AAD_SCHEME + b"".join(_length_prefixed(f) for f in fields)


@dataclass(frozen=True)
class SealedCredential:
    """A sealed two-layer envelope as stored in the meta table's columns.

    The four fields map onto the four credential columns: ``cred_key_version``,
    ``hkdf_salt`` (the inner salt), ``aes_nonce`` (the outer nonce) and
    ``ciphertext`` (``C_outer``).
    """

    key_version: int
    hkdf_salt: bytes
    aes_nonce: bytes
    ciphertext: bytes  # ciphertext || authentication tag


# ---------------------------------------------------------------------------
# Two-layer scheme
#
# The inner layer (``C_inner``) is bound to ``K_user`` and the record context;
# the outer layer wraps ``nonce_inner || C_inner`` under ``K_server``.  Because
# the outer layer is separate, ``K_server`` rotates without the passphrase.
# ---------------------------------------------------------------------------


def seal_two_layer(
    *,
    plaintext: bytes,
    k_user: bytes,
    keyring: ServerKeyring,
    inner_aad: bytes,
    outer_aad: bytes,
    key_version: Optional[int] = None,
) -> SealedCredential:
    """Seal ``plaintext`` into a fresh two-layer envelope.

    ``outer_aad`` must be built for the same ``key_version`` this envelope is
    sealed under (i.e. :func:`build_outer_aad` with that version).
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    version = keyring.active_version if key_version is None else int(key_version)
    if version is None:
        raise RuntimeError(
            f"no active server key version configured ({ACTIVE_VERSION_ENV})"
        )
    k_server = keyring.key_for(version)

    hkdf_salt = os.urandom(SALT_LEN)
    inner_nonce = os.urandom(NONCE_LEN)
    inner_key = derive_inner_key(k_user, hkdf_salt)
    try:
        c_inner = AESGCM(inner_key).encrypt(inner_nonce, plaintext, inner_aad)
    finally:
        zeroize(inner_key)

    outer_nonce = os.urandom(NONCE_LEN)
    c_outer = AESGCM(k_server).encrypt(outer_nonce, inner_nonce + c_inner, outer_aad)
    return SealedCredential(
        key_version=version,
        hkdf_salt=hkdf_salt,
        aes_nonce=outer_nonce,
        ciphertext=c_outer,
    )


def open_two_layer(
    sealed: SealedCredential,
    *,
    k_user: bytes,
    keyring: ServerKeyring,
    inner_aad: bytes,
    outer_aad: bytes,
) -> bytes:
    """Open a two-layer envelope with an explicit ``K_user``."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    k_server = keyring.key_for(sealed.key_version)
    inner_blob = AESGCM(k_server).decrypt(
        sealed.aes_nonce, sealed.ciphertext, outer_aad
    )
    inner_nonce, c_inner = inner_blob[:NONCE_LEN], inner_blob[NONCE_LEN:]

    inner_key = derive_inner_key(k_user, sealed.hkdf_salt)
    try:
        return AESGCM(inner_key).decrypt(inner_nonce, c_inner, inner_aad)
    finally:
        zeroize(inner_key)


def open_two_layer_with_inner_key(
    sealed: SealedCredential,
    *,
    inner_key: bytes,
    keyring: ServerKeyring,
    inner_aad: bytes,
    outer_aad: bytes,
) -> bytes:
    """Open a two-layer envelope with a cached inner key (unlock read path).

    The outer layer still needs ``K_server`` from the keyring; only the
    user-gated inner key comes from the in-memory unlock cache.  The caller's
    buffer is left untouched; a scratch copy is zeroized here.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    k_server = keyring.key_for(sealed.key_version)
    inner_blob = AESGCM(k_server).decrypt(
        sealed.aes_nonce, sealed.ciphertext, outer_aad
    )
    inner_nonce, c_inner = inner_blob[:NONCE_LEN], inner_blob[NONCE_LEN:]

    scratch = bytearray(inner_key)
    try:
        return AESGCM(scratch).decrypt(inner_nonce, c_inner, inner_aad)
    finally:
        zeroize(scratch)


def rewrap_outer(
    sealed: SealedCredential,
    *,
    keyring: ServerKeyring,
    to_version: int,
    outer_aad_from: bytes,
    outer_aad_to: bytes,
) -> SealedCredential:
    """Re-wrap a two-layer envelope's outer layer under a new ``K_server``.

    Only the outer layer changes: ``C_inner`` (and the inner salt) is carried
    over untouched, so this needs no ``K_user`` and no passphrase.  The
    ``outer_aad_from`` / ``outer_aad_to`` must be built for the envelope's
    current ``key_version`` and ``to_version`` respectively.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    k_from = keyring.key_for(sealed.key_version)
    inner_blob = AESGCM(k_from).decrypt(
        sealed.aes_nonce, sealed.ciphertext, outer_aad_from
    )
    k_to = keyring.key_for(to_version)
    outer_nonce = os.urandom(NONCE_LEN)
    c_outer = AESGCM(k_to).encrypt(outer_nonce, inner_blob, outer_aad_to)
    return SealedCredential(
        key_version=int(to_version),
        hkdf_salt=sealed.hkdf_salt,
        aes_nonce=outer_nonce,
        ciphertext=c_outer,
    )


# ---------------------------------------------------------------------------
# Unlock wrapping
#
# When a user unlocks, the MCP server derives each credential's user-gated key
# (the inner key) and wraps it under a *fresh random key generated for that
# unlock* -- never ``K_server`` -- held only in the server's memory.  The wrap
# keeps a plaintext key out of a long-lived cache buffer; nothing here is ever
# persisted.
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
# A known marker sealed under the *two-layer* scheme.  Decrypting it proves the
# supplied K_user (and therefore the passphrase) is correct.  Because the marker
# is a ciphertext (not a hash of K_user) that additionally requires K_server, a
# database-only breach does not enable offline passphrase guessing.
# ---------------------------------------------------------------------------

#: Known plaintext sealed into the check blob.
CHECK_MARKER = b"MCP-PASS-CHECK-v1"

#: Two-layer AAD prefixes for the check blob (bind it to a specific ``sub``).
_CHECK_INNER_AAD_PREFIX = b"db-cred-check-inner-v1:"
_CHECK_OUTER_AAD_PREFIX = b"db-cred-check-outer-v1:"


def _check_inner_aad(sub: str) -> bytes:
    return _CHECK_INNER_AAD_PREFIX + sub.encode("utf-8")


def _check_outer_aad(sub: str, key_version: object) -> bytes:
    return (
        _CHECK_OUTER_AAD_PREFIX + _length_prefixed(sub) + _length_prefixed(key_version)
    )


def seal_check_blob(
    *, k_user: bytes, keyring: ServerKeyring, sub: str
) -> SealedCredential:
    """Seal the check marker (two-layer) so only the correct K_user opens it."""
    version = keyring.active_version
    if version is None:
        raise RuntimeError(
            f"no active server key version configured ({ACTIVE_VERSION_ENV})"
        )
    return seal_two_layer(
        plaintext=CHECK_MARKER,
        k_user=k_user,
        keyring=keyring,
        inner_aad=_check_inner_aad(sub),
        outer_aad=_check_outer_aad(sub, version),
        key_version=version,
    )


def open_check_blob(
    sealed: SealedCredential, *, k_user: bytes, keyring: ServerKeyring, sub: str
) -> bool:
    """Return ``True`` if the two-layer check blob decrypts to the check marker.

    A wrong K_user (or tampered blob) raises ``InvalidTag``; any failure is
    reported as ``False`` so callers get a simple pass/fail.
    """
    try:
        return (
            open_two_layer(
                sealed,
                k_user=k_user,
                keyring=keyring,
                inner_aad=_check_inner_aad(sub),
                outer_aad=_check_outer_aad(sub, sealed.key_version),
            )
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
