-- =============================================================================
-- Migration 065 — Document connections sidecar (no ALTER on connections)
-- Date: 2026-09-22
-- =============================================================================
--
-- connections is a large hot table. Document type reuses the existing row
-- (type='document', host/database = short file locator). Ingest progress,
-- long file URL/key, and job linkage live on a 1:1 sidecar table.

CREATE TABLE IF NOT EXISTS document_connections (
  connection_id INT NOT NULL,
  ingest_job_id VARCHAR(36) NULL,
  file_url VARCHAR(1024) NULL,
  file_key VARCHAR(512) NULL,
  filename VARCHAR(255) NULL,
  ingest_status VARCHAR(20) NULL,
  ingest_percent INT NULL,
  ingest_step VARCHAR(50) NULL,
  chunk_count INT NULL,
  ingest_error TEXT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (connection_id),
  INDEX idx_document_connections_ingest_job_id (ingest_job_id)
);

ALTER TABLE doc_intel_ingest_jobs
  ADD COLUMN connection_id INT NULL AFTER created_by_user_id;

CREATE INDEX idx_doc_intel_ingest_jobs_connection_id
  ON doc_intel_ingest_jobs (connection_id);
