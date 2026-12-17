-- ============================================================
-- yomo MCP Server - Meta DB schema
--
-- Stores per-user TiDB connection profiles and their credentials
-- for the "Bring Your Own Credentials" (BYO-credentials) model.
-- Identity is keyed by the OIDC `sub` claim (stable user id).
--
-- Flow covered by this schema:
--   1. A user fills in the connection info and runs a connection test.
--   2. Only after a successful test, the profile (primary table) and
--      the matching credential (user table) are written here.
--
-- Credentials are sealed with the two-layer envelope (see README.md §4
-- and docs/design/credential-protection.md):
--
--   K_user  = Argon2id(passphrase, argon2_salt)     -- derived client-side
--   K_inner = HKDF-SHA256(K_user, hkdf_salt, "db-cred-inner-v1")
--   C_inner = AES-256-GCM(K_inner, nonce_inner, password, inner_aad)
--   C_outer = AES-256-GCM(K_server, aes_nonce, nonce_inner || C_inner, outer_aad)
--
-- `connection_users` stores the outer envelope (cred_key_version / hkdf_salt /
-- aes_nonce / ciphertext); `user_keys` stores the per-user Argon2id salt and
-- the sealed passphrase check blob.
-- ============================================================

CREATE DATABASE IF NOT EXISTS yomo_mcp_meta
    DEFAULT CHARACTER SET utf8mb4
    DEFAULT COLLATE utf8mb4_general_ci;

USE yomo_mcp_meta;

-- ------------------------------------------------------------
-- Deployment binding: one row per regional meta database.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS deployment_info (
    id          TINYINT      NOT NULL PRIMARY KEY DEFAULT 1 COMMENT 'Always 1: single row',
    region      VARCHAR(64)  NOT NULL                COMMENT 'AWS region this meta DB serves, e.g. us-east-1',
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_deployment_info_single CHECK (id = 1)
) COMMENT 'Binds this meta DB to one region; servers refuse to start on mismatch';

-- Insert once in each regional database, e.g.:
--   INSERT INTO deployment_info (id, region) VALUES (1, 'us-east-1');

-- ------------------------------------------------------------
-- Primary table: connection profile (target database instance)
-- One row per saved connection, owned by an OIDC `sub`.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS connections (
    id           BIGINT       NOT NULL AUTO_INCREMENT COMMENT 'Connection profile id',
    sub          VARCHAR(255) NOT NULL                COMMENT 'OIDC sub claim of the owner (stable user id)',
    cluster_name VARCHAR(255)     NULL                COMMENT 'Logical cluster name (human readable), for the admin UI',
    db_name      VARCHAR(255) NOT NULL                COMMENT 'Target database name',
    db_type      VARCHAR(64)  NOT NULL                COMMENT 'Target database type, e.g. tidb / mysql',
    description  VARCHAR(512)     NULL                COMMENT 'Human readable description',
    endpoint     VARCHAR(255) NOT NULL                COMMENT 'Hostname or IP of the target database',
    port         INT          NOT NULL                COMMENT 'TCP port of the target database',
    region       VARCHAR(64)  NOT NULL DEFAULT ''     COMMENT 'AWS region served by this deployment; assigned by the admin backend',
    is_public    TINYINT(1)   NOT NULL DEFAULT 0      COMMENT '1 = endpoint is reachable from any region; 0 = private (only `region`)',
    created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_connections_sub (sub),
    UNIQUE KEY uk_connections_owner_target (sub, endpoint, port, db_name)
) COMMENT 'Per-user TiDB connection profiles';

-- ------------------------------------------------------------
-- User table: credentials for a connection profile
-- One row per database user used to reach a connection profile.
-- `pt_id` references the primary table (connections.id).
--
-- The envelope columns bind the row via its AAD fields (cred_id = this
-- row's id), so a row is inserted first and its envelope written by a
-- follow-up UPDATE in the same transaction; the crypto columns are
-- therefore nullable until that update runs.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS connection_users (
    id               BIGINT          NOT NULL AUTO_INCREMENT COMMENT 'Credential id',
    pt_id            BIGINT          NOT NULL                COMMENT 'Parent connection id -> connections.id',
    user_name        VARCHAR(255)    NOT NULL                COMMENT 'Database user name',
    description      VARCHAR(512)        NULL                COMMENT 'Human readable description',
    cred_key_version INT                 NULL                COMMENT 'K_server version wrapping C_inner (outer layer)',
    hkdf_salt        BINARY(16)          NULL                COMMENT 'Per-record inner HKDF salt',
    aes_nonce        BINARY(12)          NULL                COMMENT 'Outer AES-GCM nonce (aes_nonce)',
    ciphertext       VARBINARY(1024)     NULL                COMMENT 'Outer AES-GCM ciphertext+tag wrapping the inner envelope',
    created_at       TIMESTAMP       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_connection_users_pt_id (pt_id),
    UNIQUE KEY uk_connection_users_parent_user (pt_id, user_name),
    CONSTRAINT fk_connection_users_parent
        FOREIGN KEY (pt_id) REFERENCES connections (id) ON DELETE CASCADE
) COMMENT 'Per-user two-layer sealed credentials for a connection profile';

-- ------------------------------------------------------------
-- API keys: generic typed credentials
-- One row per saved API key, owned by an OIDC `sub`.  Unlike a database
-- credential there is no target endpoint/port/database; `kind` names the
-- provider (e.g. tidbcloud / openai / generic) and `key_id` optionally holds
-- the public half of a key pair.  The secret is sealed with the same
-- two-layer envelope (AAD namespace `apikey-aad-*`), so the row is inserted
-- first and its envelope written by a follow-up UPDATE in the same
-- transaction (cred_id is bound in the AAD); the crypto columns are therefore
-- nullable until that update runs.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS api_keys (
    id               BIGINT          NOT NULL AUTO_INCREMENT COMMENT 'API key id',
    sub              VARCHAR(255)    NOT NULL                COMMENT 'OIDC sub claim of the owner (stable user id)',
    name             VARCHAR(255)    NOT NULL                COMMENT 'Human readable key name, unique per owner',
    kind             VARCHAR(64)     NOT NULL                COMMENT 'Key kind/provider, e.g. tidbcloud / openai / generic',
    key_id           VARCHAR(255)    NOT NULL DEFAULT ''     COMMENT 'Optional public key id (e.g. cloud public key / access key id)',
    description      VARCHAR(512)        NULL                COMMENT 'Human readable description',
    cred_key_version INT                 NULL                COMMENT 'K_server version wrapping C_inner (outer layer)',
    hkdf_salt        BINARY(16)          NULL                COMMENT 'Per-record inner HKDF salt',
    aes_nonce        BINARY(12)          NULL                COMMENT 'Outer AES-GCM nonce',
    ciphertext       VARBINARY(2048)     NULL                COMMENT 'Outer AES-GCM ciphertext+tag wrapping the inner envelope',
    created_at       TIMESTAMP       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_api_keys_sub (sub),
    UNIQUE KEY uk_api_keys_owner_name (sub, name)
) COMMENT 'Per-user two-layer sealed API keys';

-- ------------------------------------------------------------
-- Per-user key material
-- `sub` lives on `connections`/`api_keys`, not on the credential row, and
-- the Argon2id salt is per user (not per credential), so it is stored once.
-- `k_user_check` is a sealed marker (two-layer, requires K_server too), so
-- a database-only breach does not enable offline passphrase guessing.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_keys (
    sub          VARCHAR(255)   NOT NULL COMMENT 'OIDC sub claim (stable user id)',
    argon2_salt  BINARY(16)     NOT NULL COMMENT 'Per-user Argon2id salt',
    k_user_check VARBINARY(256)     NULL COMMENT 'Sealed passphrase verification marker',
    created_at   TIMESTAMP      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (sub)
) COMMENT 'Per-user Argon2id salt and passphrase check blob';

-- ------------------------------------------------------------
-- Upgrade note (existing installs)
-- `CREATE TABLE IF NOT EXISTS` never alters an existing table, so a database
-- created before `cluster_name` / `region` / `is_public` existed needs them
-- added once by hand:
--
--   ALTER TABLE connections
--       ADD COLUMN IF NOT EXISTS cluster_name VARCHAR(255) NULL
--       COMMENT 'Logical cluster name (human readable), for the admin UI';
--   ALTER TABLE connections
--       ADD COLUMN IF NOT EXISTS region VARCHAR(64) NOT NULL DEFAULT ''
--       COMMENT 'AWS region served by this deployment; assigned by the admin backend';
--   ALTER TABLE connections
--       ADD COLUMN IF NOT EXISTS is_public TINYINT(1) NOT NULL DEFAULT 0
--       COMMENT '1 = endpoint is reachable from any region; 0 = private (only `region`)';
--
-- (drop `IF NOT EXISTS` for MySQL 8, which does not support it here.)
--
-- Each regional database also needs exactly one deployment binding row:
--
--   INSERT INTO deployment_info (id, region) VALUES (1, 'ap-northeast-1');
--
-- Rows that predate the `region` column keep the DEFAULT '' and would then be
-- filtered out of every query (`region = :region OR is_public = 1`), so run
-- this backfill once per regional database, right after inserting the binding
-- row, substituting that database's region:
--
--   UPDATE connections SET region = 'ap-northeast-1' WHERE region = '';
--
-- Create this row once after applying the schema. MCP and admin startup fail
-- closed when the row is missing or does not match their configured region.
-- ------------------------------------------------------------

-- ------------------------------------------------------------
-- Private endpoints (AWS PrivateLink to TiDB Cloud)
--
-- The admin backend inserts a `requested` row; the isolated endpoint worker
-- polls the table, claims the row with a lease, drives CreateVpcEndpoint /
-- ModifyVpcEndpoint / DeleteVpcEndpoints, and records state + events here.
-- The worker never trusts the backend's validation (P4): it re-checks the
-- service owner allowlist, AZ overlap, plan limits and region.
--
-- `shared_starter` rows (sub = __system__) are seeded by Terraform for the
-- regional meta-DB endpoint and are read-only / never deleted by the worker.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS private_endpoints (
    id                BIGINT       NOT NULL AUTO_INCREMENT,
    request_uuid      CHAR(36)     NOT NULL                COMMENT 'Idempotency token for CreateVpcEndpoint',
    sub               VARCHAR(255) NOT NULL                COMMENT 'Owner sub, or __system__ for shared_starter',
    region            VARCHAR(64)  NOT NULL,
    kind              VARCHAR(32)  NOT NULL                COMMENT 'shared_starter | dedicated',
    cluster_type      VARCHAR(32)  NOT NULL                COMMENT 'starter | essential | dedicated | premium',
    display_name      VARCHAR(255) NOT NULL,
    service_name      VARCHAR(255) NOT NULL,
    state             VARCHAR(32)  NOT NULL DEFAULT 'requested',
    vpce_id           VARCHAR(64)      NULL,
    private_dns_names JSON             NULL                COMMENT 'From DescribeVpcEndpointServices once ready',
    az_count          INT              NULL                COMMENT 'For cost reporting',
    error_message     VARCHAR(1024)    NULL                COMMENT 'Safe to show to the user',
    lease_owner       VARCHAR(128)     NULL,
    lease_until       TIMESTAMP        NULL,
    requested_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ready_at          TIMESTAMP        NULL,
    deleted_at        TIMESTAMP        NULL,
    updated_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_pe_request (request_uuid),
    KEY idx_pe_sub (sub),
    KEY idx_pe_state (state, lease_until)
) COMMENT 'TiDB Cloud private endpoints in this region (requests + state)';

CREATE TABLE IF NOT EXISTS private_endpoint_events (
    id          BIGINT       NOT NULL AUTO_INCREMENT,
    endpoint_id BIGINT       NOT NULL,
    at          TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor       VARCHAR(255) NOT NULL COMMENT 'sub of the user, or worker:<task id>',
    action      VARCHAR(64)  NOT NULL COMMENT 'requested | state:<from>-><to> | delete_requested | reconcile',
    detail      VARCHAR(1024)    NULL,
    PRIMARY KEY (id),
    KEY idx_pe_events_endpoint (endpoint_id)
) COMMENT 'Audit trail for private endpoints';

CREATE TABLE IF NOT EXISTS plans (
    code                    VARCHAR(32) NOT NULL,
    max_private_endpoints   INT         NOT NULL DEFAULT 0 COMMENT 'Dedicated endpoints per user per region',
    PRIMARY KEY (code)
) COMMENT 'Plan entitlements';

CREATE TABLE IF NOT EXISTS account_plans (
    sub        VARCHAR(255) NOT NULL,
    plan_code  VARCHAR(32)  NOT NULL,
    updated_at TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (sub)
) COMMENT 'Which plan a user is on; users without a row get DEFAULT_PLAN';

-- Seed per region (operator, once):
--   INSERT INTO plans (code, max_private_endpoints) VALUES ('free', 0), ('pro', 3);
-- And one shared_starter row for the existing meta DB endpoint:
--   INSERT INTO private_endpoints
--     (request_uuid, sub, region, kind, cluster_type, display_name, service_name,
--      state, vpce_id, private_dns_names)
--   VALUES
--     (UUID(), '__system__', 'us-east-1', 'shared_starter', 'starter',
--      'Shared (TiDB Cloud Starter, this region)',
--      'com.amazonaws.vpce.us-east-1.vpce-svc-...', 'ready', 'vpce-...',
--      JSON_ARRAY('gateway01-privatelink.us-east-1.prod.aws.tidbcloud.com'));

-- Link a connection profile to the private endpoint it is reached through.
ALTER TABLE connections ADD COLUMN IF NOT EXISTS private_endpoint_id BIGINT NULL
    COMMENT 'private_endpoints.id when reached over PrivateLink; NULL = public';

-- ------------------------------------------------------------
-- Separate DB users (MUST). Document the GRANTs here; do not run them.
--
-- TiDB Cloud user names carry the cluster prefix (e.g. "12abcd.mcp_admin");
-- use the *prefixed* name of each user below, not the bare suffix.
--
-- Admin backend (existing user "<PREFIX>.mcp_admin"):
--   GRANT SELECT, INSERT, UPDATE ON yomo_mcp_meta.private_endpoints TO '<PREFIX>.mcp_admin'@'%';
--   GRANT INSERT ON yomo_mcp_meta.private_endpoint_events TO '<PREFIX>.mcp_admin'@'%';
--   GRANT SELECT ON yomo_mcp_meta.plans TO '<PREFIX>.mcp_admin'@'%';
--   GRANT SELECT ON yomo_mcp_meta.account_plans TO '<PREFIX>.mcp_admin'@'%';
--   GRANT UPDATE (private_endpoint_id) ON yomo_mcp_meta.connections TO '<PREFIX>.mcp_admin'@'%';
--
-- Endpoint worker (new user "<PREFIX>.mcp_endpoint_worker"):
--   GRANT SELECT, UPDATE ON yomo_mcp_meta.private_endpoints TO '<PREFIX>.mcp_endpoint_worker'@'%';
--   GRANT INSERT ON yomo_mcp_meta.private_endpoint_events TO '<PREFIX>.mcp_endpoint_worker'@'%';
--   GRANT SELECT ON yomo_mcp_meta.plans TO '<PREFIX>.mcp_endpoint_worker'@'%';
--   GRANT SELECT ON yomo_mcp_meta.account_plans TO '<PREFIX>.mcp_endpoint_worker'@'%';
--   -- Table-level: TiDB does not enforce column-level privileges, so a column
--   -- grant leaves the worker unable to count the connections using an endpoint.
--   GRANT SELECT ON yomo_mcp_meta.connections TO '<PREFIX>.mcp_endpoint_worker'@'%';
--
-- The worker gets NO access to connection_users, api_keys, or user_keys.
-- ------------------------------------------------------------
