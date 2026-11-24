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
-- ============================================================

CREATE DATABASE IF NOT EXISTS yomo_mcp_meta
    DEFAULT CHARACTER SET utf8mb4
    DEFAULT COLLATE utf8mb4_general_ci;

USE yomo_mcp_meta;

-- ------------------------------------------------------------
-- Primary table: connection profile (target database instance)
-- One row per saved connection, owned by an OIDC `sub`.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS connections (
    id          BIGINT       NOT NULL AUTO_INCREMENT COMMENT 'Connection profile id',
    sub         VARCHAR(255) NOT NULL                COMMENT 'OIDC sub claim of the owner (stable user id)',
    db_name     VARCHAR(255) NOT NULL                COMMENT 'Target database name',
    db_type     VARCHAR(64)  NOT NULL                COMMENT 'Target database type, e.g. tidb / mysql',
    description VARCHAR(512)     NULL                COMMENT 'Human readable description',
    endpoint    VARCHAR(255) NOT NULL                COMMENT 'Hostname or IP of the target database',
    port        INT          NOT NULL                COMMENT 'TCP port of the target database',
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_connections_sub (sub),
    UNIQUE KEY uk_connections_owner_target (sub, endpoint, port, db_name)
) COMMENT 'Per-user TiDB connection profiles';

-- ------------------------------------------------------------
-- User table: credentials for a connection profile
-- One row per database user used to reach a connection profile.
-- `pt_id` references the primary table (connections.id).
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS connection_users (
    id                 BIGINT          NOT NULL AUTO_INCREMENT COMMENT 'Credential id',
    pt_id              BIGINT          NOT NULL                COMMENT 'Parent connection id -> connections.id',
    user_name          VARCHAR(255)    NOT NULL                COMMENT 'Database user name',
    masked_credentials VARBINARY(1024) NOT NULL                COMMENT 'Credentials encrypted at rest (AES-GCM), masked when returned to clients',
    description        VARCHAR(512)        NULL                COMMENT 'Human readable description',
    created_at         TIMESTAMP       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at         TIMESTAMP       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_connection_users_pt_id (pt_id),
    UNIQUE KEY uk_connection_users_parent_user (pt_id, user_name),
    CONSTRAINT fk_connection_users_parent
        FOREIGN KEY (pt_id) REFERENCES connections (id) ON DELETE CASCADE
) COMMENT 'Per-user credentials for a connection profile';
