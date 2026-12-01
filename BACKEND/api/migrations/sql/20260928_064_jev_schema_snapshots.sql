-- =============================================================================
-- Migration: 20260928_064_jev_schema_snapshots.sql
-- Description: Persist compiled Jev join graphs per connection (catalog + edges).
-- Engine: InnoDB, utf8mb4_unicode_ci
-- Notes:
--   - No database-level FOREIGN KEY constraints (repository convention).
--   - Application code enforces that connection_id belongs to company_code.
--   - One current row per (company_code, connection_id); refresh replaces in place.
-- =============================================================================

CREATE TABLE IF NOT EXISTS jev_schema_snapshots (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code                 VARCHAR(100) NOT NULL,
    connection_id                INT NOT NULL,
    dialect                      VARCHAR(32) NOT NULL,
    compiler_version             VARCHAR(64) NOT NULL,
    catalog_fingerprint          CHAR(64) NOT NULL,
    status                       VARCHAR(32) NOT NULL,
    inclusion_enabled            TINYINT NOT NULL DEFAULT 0,
    table_count                  INT NOT NULL DEFAULT 0,
    edge_count                   INT NOT NULL DEFAULT 0,
    unresolved_structural_count  INT NOT NULL DEFAULT 0,
    catalog_json                 LONGTEXT NOT NULL,
    edges_json                   LONGTEXT NOT NULL,
    error                        TEXT NULL,
    built_at                     DATETIME NOT NULL,
    UNIQUE KEY uq_jev_snapshot_company_connection (company_code, connection_id),
    KEY ix_jev_snapshot_status (status),
    KEY ix_jev_snapshot_company_connection_status (company_code, connection_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
