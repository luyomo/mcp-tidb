-- ============================================================
-- yomo MCP Server - meta schema migration 001: split-key credential envelope
--
-- Adds storage for the v2 (split-key) credential envelope described in
-- docs/design/credential-protection.md:
--
--   DEK        = HKDF-SHA256(ikm = K_user || K_server,
--                            salt = hkdf_salt,
--                            info = "db-cred-dek-v1:<key_version>")
--   ciphertext = AES-256-GCM(DEK, aes_nonce, password,
--                            aad = sub || cred_id || key_version || db_type ||
--                                  endpoint || port || db_name || user_name)
--
-- The migration is additive and safe to run on a live database:
--   * existing rows keep their legacy blob in `masked_credentials` and are
--     detected as v1 because their v2 columns are NULL;
--   * new v2 rows write the envelope columns and store an empty
--     `masked_credentials` (the column stays NOT NULL); a non-empty
--     `ciphertext` is what marks a row as v2.
--
-- Prerequisite for the split-key write path only; the legacy read path keeps
-- working without it.
-- ============================================================

USE yomo_mcp_meta;

-- ------------------------------------------------------------
-- v2 envelope columns on connection_users
-- ------------------------------------------------------------
ALTER TABLE connection_users
    ADD COLUMN cred_key_version INT           NULL COMMENT 'K_server version used to derive the DEK (v2 rows)',
    ADD COLUMN hkdf_salt        BINARY(16)    NULL COMMENT 'Per-record HKDF salt (v2 rows)',
    ADD COLUMN aes_nonce        BINARY(12)    NULL COMMENT 'Per-encryption AES-GCM nonce (v2 rows)',
    ADD COLUMN ciphertext       VARBINARY(1024) NULL COMMENT 'AES-256-GCM ciphertext+tag of the password (v2 rows)';

-- ------------------------------------------------------------
-- Per-sub Argon2id salt
--
-- `sub` lives on `connections`, not on the credential row, and the salt is
-- per user (not per credential), so it is stored once here.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_keys (
    sub         VARCHAR(255) NOT NULL COMMENT 'OIDC sub claim (stable user id)',
    argon2_salt BINARY(16)   NOT NULL COMMENT 'Per-user Argon2id salt',
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (sub)
) COMMENT 'Per-user Argon2id salts for split-key credentials';
