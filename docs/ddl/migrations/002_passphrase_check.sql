-- ============================================================
-- yomo MCP Server - meta schema migration 002: passphrase verification blob
--
-- Adds a `k_user_check` column to `user_keys` storing a sealed marker
-- (AES-256-GCM under the same DEK = HKDF(K_user || K_server)).  On each save
-- the backend tries to decrypt this marker with the caller's K_user; success
-- means the passphrase is correct.  The marker is created on first use, so a
-- brand-new user's first save always "succeeds" and seeds the check.
--
-- Storing a ciphertext (not a hash of K_user) means a database-only breach
-- does not enable offline passphrase guessing — K_server is also required.
-- ============================================================

USE yomo_mcp_meta;

ALTER TABLE user_keys
    ADD COLUMN k_user_check VARBINARY(256) NULL
        COMMENT 'Sealed passphrase verification marker (v2 serialized SealedCredential)';
