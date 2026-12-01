-- =============================================================================
-- Migration: 20260721_001_kb_hitl_foundation.sql
-- Description: Extend kb_pipeline_artifacts and create kb_hitl_queue
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

-- 1. Extend existing kb_pipeline_artifacts table with run_id and current_gate
ALTER TABLE kb_pipeline_artifacts
    ADD COLUMN run_id       VARCHAR(64) NULL AFTER connection_id,
    ADD COLUMN current_gate VARCHAR(32) NULL AFTER pipeline_status;

-- 2. Create kb_hitl_queue table for Human-in-the-Loop questions and answers
CREATE TABLE IF NOT EXISTS kb_hitl_queue (
    id            BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code  VARCHAR(100) NOT NULL,
    connection_id INT NOT NULL DEFAULT 0,
    run_id        VARCHAR(64) NOT NULL,
    gate          VARCHAR(32) NOT NULL,           -- 'join_clarification' | 'approval_gate'
    question_id   VARCHAR(64) NOT NULL,
    payload_json  LONGTEXT NOT NULL,              -- Rendered question payload for UI
    status        VARCHAR(20) NOT NULL DEFAULT 'pending',  -- 'pending' | 'answered' | 'skipped' | 'expired'
    answer_json   LONGTEXT NULL,
    answered_by   INT NULL,
    created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    answered_at   DATETIME NULL,
    UNIQUE KEY uq_hitl_question (run_id, gate, question_id),
    INDEX idx_hitl_lookup (company_code, run_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
