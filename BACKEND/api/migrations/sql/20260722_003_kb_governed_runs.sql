-- =============================================================================
-- Migration: 20260722_003_kb_governed_runs.sql
-- Description: Add governed KB pipeline runs and Gate 1 queue linkage fields.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

CREATE TABLE IF NOT EXISTS kb_pipeline_runs (
    id                     BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id                 VARCHAR(64) NOT NULL,
    company_code           VARCHAR(100) NOT NULL,
    connection_id          INT NOT NULL,
    created_by             INT NULL,
    workflow_state         VARCHAR(40) NOT NULL,
    current_gate           VARCHAR(40) NULL,
    current_round          INT NOT NULL DEFAULT 0,
    schema_fingerprint     CHAR(64) NOT NULL,
    schema_snapshot_json   LONGTEXT NOT NULL,
    document_manifest_json LONGTEXT NOT NULL,
    plan_json              LONGTEXT NULL,
    graph_version          VARCHAR(64) NULL,
    started_at             DATETIME NULL,
    completed_at           DATETIME NULL,
    failure_json           LONGTEXT NULL,
    created_at             DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at             DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_kb_pipeline_runs_run_id (run_id),
    KEY ix_kb_pipeline_runs_active (company_code, connection_id, workflow_state),
    KEY ix_kb_pipeline_runs_scope_updated (company_code, connection_id, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE kb_hitl_queue
    ADD COLUMN round INT NOT NULL DEFAULT 1 AFTER gate;

ALTER TABLE kb_hitl_queue
    ADD COLUMN question_type VARCHAR(40) NULL AFTER round;

ALTER TABLE kb_hitl_queue
    ADD COLUMN domain VARCHAR(40) NULL AFTER question_type;

ALTER TABLE kb_hitl_queue
    ADD COLUMN subject_key VARCHAR(512) NULL AFTER domain;

ALTER TABLE kb_hitl_queue
    ADD COLUMN claim_id VARCHAR(96) NULL AFTER subject_key;

ALTER TABLE kb_hitl_queue
    ADD COLUMN linked_kind VARCHAR(32) NULL AFTER claim_id;

ALTER TABLE kb_hitl_queue
    ADD COLUMN linked_id BIGINT NULL AFTER linked_kind;

ALTER TABLE kb_hitl_queue
    ADD COLUMN blocking TINYINT NOT NULL DEFAULT 1 AFTER linked_id;

ALTER TABLE kb_hitl_queue
    ADD COLUMN validation_error_json LONGTEXT NULL AFTER answer_json;

ALTER TABLE kb_hitl_queue
    ADD COLUMN supersedes_question_id VARCHAR(64) NULL AFTER validation_error_json;

CREATE INDEX ix_hitl_scope_gate_status
    ON kb_hitl_queue (company_code, connection_id, run_id, gate, status);

CREATE INDEX ix_hitl_scope_gate_round
    ON kb_hitl_queue (company_code, connection_id, run_id, gate, round, status);
