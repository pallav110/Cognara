-- =============================================================================
-- Migration 063 -- Document intelligence ingest job tracking
-- Date: 2026-09-21
-- =============================================================================
--
-- Tracks async Docling parse → chunk → local ChunkIndex builds for Phase 3.
-- Artifacts live under DOC_INTEL_DATA_DIR (not KB Qdrant collections).
-- No DB-level FOREIGN KEYs (app-layer company/user checks).

CREATE TABLE IF NOT EXISTS doc_intel_ingest_jobs (
    id                  CHAR(36) NOT NULL PRIMARY KEY,
    company_code        VARCHAR(100) NOT NULL,
    created_by_user_id  INT NULL,
    filename            VARCHAR(255) NOT NULL DEFAULT '',
    s3_key              VARCHAR(512) NOT NULL DEFAULT '',
    s3_url              VARCHAR(1024) NULL,
    status              VARCHAR(20) NOT NULL DEFAULT 'queued',
    percent             INT NOT NULL DEFAULT 0,
    step                VARCHAR(50) NULL,
    error               TEXT NULL,
    artifact_dir        VARCHAR(1024) NULL,
    index_dir           VARCHAR(1024) NULL,
    chunk_count         INT NULL,
    pages_count         INT NULL,
    timing_json         JSON NULL,
    created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    completed_at        DATETIME NULL,
    INDEX idx_doc_intel_ingest_jobs_company_code (company_code),
    INDEX idx_doc_intel_ingest_jobs_status (status)
);
