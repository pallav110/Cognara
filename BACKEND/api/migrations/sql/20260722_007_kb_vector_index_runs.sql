-- =============================================================================
-- Migration: 20260722_007_kb_vector_index_runs.sql
-- Description: Add durable vector indexing checkpoint table.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

CREATE TABLE IF NOT EXISTS kb_vector_index_runs (
    id                 BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code       VARCHAR(100) NOT NULL,
    connection_id      INT NOT NULL,
    run_id             VARCHAR(64) NOT NULL,
    status             VARCHAR(32) NOT NULL DEFAULT 'vector_queued',
    phase              VARCHAR(32) NOT NULL DEFAULT 'vector_queued',
    total_items        INT NOT NULL DEFAULT 0,
    queued_items       INT NOT NULL DEFAULT 0,
    in_progress_items  INT NOT NULL DEFAULT 0,
    completed_items    INT NOT NULL DEFAULT 0,
    failed_items       INT NOT NULL DEFAULT 0,
    batches_completed  INT NOT NULL DEFAULT 0,
    batches_total      INT NOT NULL DEFAULT 0,
    last_progress_at   DATETIME NULL,
    started_at         DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at         DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    completed_at       DATETIME NULL,
    last_error_json    TEXT NULL,
    worker_id          VARCHAR(128) NULL,
    UNIQUE KEY uq_kb_vector_index_run (company_code, connection_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
