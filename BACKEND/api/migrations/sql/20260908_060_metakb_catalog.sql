-- =============================================================================
-- Migration: 20260908_060_metakb_catalog.sql
-- Description: MetaKB Phase 1 — tenant-scoped catalog tables, sync runs, and
--              transactional lifecycle outbox.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- Reference: backend/docs/metakb-ingestion-implementation-guide.md §7
-- Metabase parity: metabase_database, metabase_table, metabase_field,
--                  metabase_fieldvalues (init DDL + v64 data_sensitivity)
-- Notes:
--   - No database-level FOREIGN KEY constraints (repository convention).
--   - Referential integrity enforced in repository/application code.
--   - Phase 1 supports metakb_field_values.value_type = 'full' only.
--   - FK storage uses metakb_relationships (not metabase_field.fk_target_field_id).
-- =============================================================================

-- 7.1 Catalog root: one row per logical connection (tenant-scoped).
CREATE TABLE IF NOT EXISTS metakb_databases (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code                 VARCHAR(100) NOT NULL,
    connection_id                INT NOT NULL,
    engine                       VARCHAR(32) NOT NULL,
    visibility_fingerprint       CHAR(64) NOT NULL,
    is_active                    TINYINT NOT NULL DEFAULT 1,
    is_full_sync                 TINYINT NOT NULL DEFAULT 1,
    agent_eager_values           TINYINT NOT NULL DEFAULT 0,
    metadata_schedule_cron       VARCHAR(254) NULL,
    field_values_schedule_cron   VARCHAR(254) NULL,
    next_metadata_sync_at        DATETIME NULL,
    next_field_values_sync_at    DATETIME NULL,
    database_version_json        LONGTEXT NULL,
    database_timezone            VARCHAR(64) NULL,
    initial_sync_status          VARCHAR(32) NOT NULL DEFAULT 'pending',
    current_generation           BIGINT NOT NULL DEFAULT 0,
    completed_generation         BIGINT NOT NULL DEFAULT 0,
    sensitivity_policy_version   INT NOT NULL DEFAULT 1,
    last_metadata_sync_at        DATETIME NULL,
    last_analyze_at              DATETIME NULL,
    last_field_values_sync_at    DATETIME NULL,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_db_company_connection (company_code, connection_id),
    KEY ix_metakb_db_metadata_due (is_active, next_metadata_sync_at),
    KEY ix_metakb_db_field_values_due (is_active, next_field_values_sync_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7.2 Tables within a catalog.
CREATE TABLE IF NOT EXISTS metakb_tables (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    database_id                  BIGINT NOT NULL,
    schema_name                  VARCHAR(254) NOT NULL DEFAULT '',
    name                         VARCHAR(254) NOT NULL,
    display_name                 VARCHAR(254) NULL,
    database_description         TEXT NULL,
    description                  TEXT NULL,
    entity_type                  VARCHAR(254) NULL,
    database_position            INT NOT NULL DEFAULT 0,
    visibility_type              VARCHAR(32) NULL,
    initial_sync_status          VARCHAR(32) NOT NULL DEFAULT 'incomplete',
    active                       TINYINT NOT NULL DEFAULT 1,
    observed_generation          BIGINT NOT NULL DEFAULT 0,
    deactivated_at               DATETIME NULL,
    archived_at                  DATETIME NULL,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_table_identity (database_id, schema_name, name),
    KEY ix_metakb_table_active (database_id, active),
    KEY ix_metakb_table_generation (database_id, observed_generation)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7.3 Fields (flat columns only in Phase 1; no nested parent_id).
CREATE TABLE IF NOT EXISTS metakb_fields (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    table_id                     BIGINT NOT NULL,
    name                         VARCHAR(254) NOT NULL,
    display_name                 VARCHAR(254) NULL,
    database_description         TEXT NULL,
    description                  TEXT NULL,
    database_type                LONGTEXT NULL,
    base_type                    VARCHAR(255) NOT NULL,
    effective_type               VARCHAR(255) NULL,
    coercion_strategy            VARCHAR(255) NULL,
    semantic_type                VARCHAR(255) NULL,
    semantic_type_source         VARCHAR(16) NOT NULL DEFAULT 'database',
    position                     INT NOT NULL DEFAULT 0,
    database_position            INT NOT NULL DEFAULT 0,
    database_default             LONGTEXT NULL,
    database_is_pk               TINYINT NOT NULL DEFAULT 0,
    database_is_nullable         TINYINT NULL,
    database_is_generated        TINYINT NULL,
    database_required            TINYINT NOT NULL DEFAULT 0,
    active                       TINYINT NOT NULL DEFAULT 1,
    visibility_type              VARCHAR(32) NOT NULL DEFAULT 'normal',
    preview_display              TINYINT NOT NULL DEFAULT 1,
    has_field_values             VARCHAR(32) NOT NULL DEFAULT 'none',
    fingerprint_json             LONGTEXT NULL,
    fingerprint_version          INT NOT NULL DEFAULT 0,
    fingerprint_status           VARCHAR(32) NULL,
    last_analyzed_at             DATETIME NULL,
    data_sensitivity             VARCHAR(32) NULL,
    sensitivity_status           VARCHAR(16) NOT NULL DEFAULT 'unknown',
    sensitivity_classifier_version INT NULL,
    observed_generation          BIGINT NOT NULL DEFAULT 0,
    deactivated_at               DATETIME NULL,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_field_identity (table_id, name),
    KEY ix_metakb_field_active (table_id, active),
    KEY ix_metakb_field_generation (table_id, observed_generation),
    KEY ix_metakb_field_fingerprint (fingerprint_status, fingerprint_version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7.4 Foreign-key relationships (constraint-level; supports composite keys).
CREATE TABLE IF NOT EXISTS metakb_relationships (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    database_id                  BIGINT NOT NULL,
    constraint_name              VARCHAR(255) NOT NULL,
    source_table_id              BIGINT NOT NULL,
    target_table_id              BIGINT NOT NULL,
    active                       TINYINT NOT NULL DEFAULT 1,
    observed_generation          BIGINT NOT NULL DEFAULT 0,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_relationship_identity (
        database_id,
        constraint_name,
        source_table_id,
        target_table_id
    ),
    KEY ix_metakb_relationship_active (database_id, active),
    KEY ix_metakb_relationship_generation (database_id, observed_generation)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7.5 Ordered column pairs for composite foreign keys.
CREATE TABLE IF NOT EXISTS metakb_relationship_columns (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    relationship_id              BIGINT NOT NULL,
    source_field_id              BIGINT NOT NULL,
    target_field_id              BIGINT NOT NULL,
    ordinal_position             INT NOT NULL DEFAULT 0,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_relationship_column_order (relationship_id, ordinal_position),
    KEY ix_metakb_relationship_column_source (source_field_id),
    KEY ix_metakb_relationship_column_target (target_field_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7.6 Cached distinct field values (Phase 1: value_type = 'full' only).
CREATE TABLE IF NOT EXISTS metakb_field_values (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    field_id                     BIGINT NOT NULL,
    value_type                   VARCHAR(32) NOT NULL DEFAULT 'full',
    values_json                  LONGTEXT NOT NULL,
    human_readable_values_json   LONGTEXT NULL,
    has_more_values              TINYINT NOT NULL DEFAULT 0,
    last_used_at                 DATETIME NULL,
    values_hash                  CHAR(64) NULL,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_field_values_type (field_id, value_type),
    KEY ix_metakb_field_values_last_used (last_used_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7.7 Durable sync run ledger (generation fencing, recovery, counters).
CREATE TABLE IF NOT EXISTS metakb_sync_runs (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_key                      VARCHAR(128) NOT NULL,
    database_id                  BIGINT NOT NULL,
    company_code                 VARCHAR(100) NOT NULL,
    connection_id                INT NOT NULL,
    requested_mode               VARCHAR(32) NOT NULL,
    generation                   BIGINT NOT NULL,
    status                       VARCHAR(24) NOT NULL DEFAULT 'pending',
    current_phase                VARCHAR(32) NULL,
    attempt                      INT NOT NULL DEFAULT 0,
    worker_id                    VARCHAR(128) NULL,
    lock_token                   VARCHAR(64) NULL,
    heartbeat_at                 DATETIME NULL,
    started_at                   DATETIME NULL,
    finished_at                  DATETIME NULL,
    error_code                   VARCHAR(64) NULL,
    error_safe                   VARCHAR(512) NULL,
    counters_json                LONGTEXT NULL,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_sync_run_key (run_key),
    KEY ix_metakb_sync_run_database_status (database_id, status),
    KEY ix_metakb_sync_run_recovery (status, heartbeat_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7.8 Transactional lifecycle outbox (same commit as connection mutations).
CREATE TABLE IF NOT EXISTS metakb_event_outbox (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    idempotency_key              VARCHAR(128) NOT NULL,
    event_type                   VARCHAR(64) NOT NULL,
    company_code                 VARCHAR(100) NOT NULL,
    connection_id                INT NOT NULL,
    database_id                  BIGINT NULL,
    payload_json                 LONGTEXT NOT NULL,
    status                       VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts                     INT NOT NULL DEFAULT 0,
    locked_at                    DATETIME NULL,
    locked_by                    VARCHAR(128) NULL,
    next_attempt_at              DATETIME NULL,
    processed_at                 DATETIME NULL,
    last_error_safe              VARCHAR(512) NULL,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_metakb_outbox_idempotency (idempotency_key),
    KEY ix_metakb_outbox_claim (status, next_attempt_at, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
